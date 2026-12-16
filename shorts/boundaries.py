"""Clean starts and endings for every part of a long video, plus captions locked to the real speech.

Before a chapter is rendered, a slightly bigger window around it is transcribed. Then:
1. never start or end in the middle of a spoken line;
2. the AI reads the lines and picks where the chapter should START (beginning of a thought) and END (a reaction or
   punchline, never filler like "ek minute hold karo bhai", "ruko", "wait", "chalo dekhte hai");
3. if the AI is not available, a simple filler-word check does the same job;
4. caption words are pulled onto the speech the voice detector actually hears (Whisper tends to put them early).
"""
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from . import subtitles
from .subtitles import Word

PRE, POST = 8.0, 12.0          # extra seconds transcribed before / after the planned chapter
LEAD, TAIL = 0.3, 0.6          # keep this much room before the first word / after the last word

# lines that make a bad last (or first) line: the streamer talking to chat / pausing, not part of the moment
FILLER = re.compile(
    r"\b(hold|ruk|ruko|rukk?o|rukiye|wait|ek\s*(min|minute|sec|second|sekand)|1\s*(min|minute|sec|second)|"
    r"chal(o)?\s*(dekhte|chalte)|let me|brb|aata\s*h(u|oo)n?|mute|chat\s*(me|mein)?|bolo|kya\s*bol|"
    r"subscribe|like\s*kar|thoda\s*ruk|ek\s*baar\s*dekh|"
    r"come\s*back|be\s*right\s*back|wait\s*guys|ruk\s*jao|aa(u|oo)ng[ai]|aa\s*rah[ai]\s*h(u|oo)n?|abhi\s*aaya|"
    r"one\s*(min|minute|sec|second))\b", re.IGNORECASE)


@dataclass
class Line:
    start: float
    end: float
    text: str
    heard: str = ""     # Whisper's own words in English letters (offline): checked too, in case the AI blanked a line

    def says_filler(self) -> bool:
        return bool(FILLER.search(self.text) or FILLER.search(self.heard))


class Cut(BaseModel):
    start_line: int     # -1 = keep the planned start
    end_after_line: int  # -1 = keep the planned ending
    why: str


def speech_regions(wav: Path) -> list[tuple[float, float]]:
    """Where someone is talking (Silero voice detector, ships with faster-whisper)."""
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    audio = decode_audio(str(wav), 16000)
    return [(s["start"] / 16000, s["end"] / 16000)
            for s in get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=200, speech_pad_ms=30))]


def lock_to_speech(words: list[Word], regions: list[tuple[float, float]], max_shift: float = 0.8) -> list[Word]:
    """Whisper often starts words a bit before the voice does. Move such words onto the next speech start."""
    if not regions:
        return words
    out, prev_start = [], -1.0
    for w in words:
        s, e = w.start, w.end
        if not any(a - 0.05 <= s <= b for a, b in regions):
            nxt = next((a for a, _ in regions if a > s), None)
            if nxt is not None and nxt - s <= max_shift:
                s = nxt
                e = max(e, s + 0.12)
        s = max(s, prev_start)
        # and a word ends when the voice stops (Whisper stretches words over the silence after a sentence)
        reg = next(((a, b) for a, b in regions if a - 0.05 <= s <= b), None)
        if reg:
            e = min(e, reg[1] + 0.25)
        out.append(Word(s, max(e, s + 0.05), w.text))
        prev_start = s
    return out


def _inside(t: float, lines: list[Line]) -> Line | None:
    return next((ln for ln in lines if ln.start + 0.05 < t < ln.end - 0.05), None)


def snap(a: float, b: float, lines: list[Line], win_len: float) -> tuple[float, float]:
    """Move cut points out of spoken lines: start before the line, end after it (or before it if that's far)."""
    ln = _inside(a, lines)
    if ln:
        a = ln.start - LEAD
    ln = _inside(b, lines)
    if ln:
        b = ln.end + TAIL if ln.end - b < 4.0 else ln.start - 0.1
    a = max(0.0, a)
    prev = [x for x in lines if x.end <= a + LEAD + 0.01]
    if prev:
        a = max(a, min(prev[-1].end + 0.05, a + LEAD))
    nxt = next((x for x in lines if x.start >= b - TAIL and x.start > a), None)
    if nxt and nxt.start < b:
        b = max(nxt.start - 0.05, a + 1)
    return a, min(b, win_len)


def drop_filler(a: float, b: float, lines: list[Line], min_len: float) -> tuple[float, float, list[str]]:
    """Don't end on 'ek minute hold karo' (or start on 'chalo dekhte hai'): cut those lines off."""
    dropped = []
    for _ in range(3):
        inside = [x for x in lines if x.start >= a - 0.05 and x.end <= b + 0.05 and (x.text.strip() or x.heard)]
        if not inside:
            break
        last = inside[-1]
        if b - last.end < 6 and last.says_filler() and last.start - 0.1 - a >= min_len:
            dropped.append(f"end '{last.text}'")
            b = last.start - 0.1
            continue
        first = inside[0]
        if first.start - a < 4 and first.says_filler() and b - (first.end + 0.05) >= min_len:
            dropped.append(f"start '{first.text}'")
            a = first.end + 0.05
            continue
        break
    return a, b, dropped


def ai_cut(judge, lines: list[Line], pa: float, pb: float, about: str) -> tuple[float, float, str] | None:
    """The AI reads what the streamer says at the start and end of the chapter and fixes bad starts/endings.

    It only decides which spoken lines to skip: the gameplay between lines is always kept (it can't see the video).
    Returns (start, end) in window seconds, or None to keep the plan.
    """
    zone_a = [(i, ln) for i, ln in enumerate(lines) if ln.text.strip() and pa - 8 <= ln.start <= pa + 10]
    zone_b = [(i, ln) for i, ln in enumerate(lines) if ln.text.strip() and pb - 25 <= ln.end and ln.start <= pb + 12]
    if not zone_a and not zone_b:
        return None
    fmt = lambda rows: "\n".join(f"{i}: [{ln.start:.1f}-{ln.end:.1f}s] {ln.text}" for i, ln in rows) or "(no talking)"
    prompt = (
        "You are editing one chapter of a Hindi-English (Hinglish) GTA gaming YouTube video.\n"
        f"Chapter: {about}\nPlanned start {pa:.1f}s, planned end {pb:.1f}s. What the streamer says:\n\n"
        f"AROUND THE START:\n{fmt(zone_a)}\n\nAROUND THE END:\n{fmt(zone_b)}\n\n"
        "Decide:\n"
        "- start_line: if the planned start would open in the middle of a thought, the line number the chapter should "
        "start with (from AROUND THE START). Don't start on filler (\"chalo\", \"ek minute\", talk to chat). "
        "-1 if the planned start is fine.\n"
        "- end_after_line: the line (from AROUND THE END) after which the chapter should end. Use it to END ON A "
        "REACTION OR PUNCHLINE and to CUT OFF filler or lines that start something new, e.g. \"ek minute hold karo "
        "bhai\", \"ruko\", \"wait\", \"chalo ab ...\", \"let me check\", \"wait guys, I'll come back\", "
        "\"1 minute ruk jao bhai, main aaungi\", talking to chat, asking to subscribe. "
        "You may also pick a reaction line that comes just after the planned end, to include it. -1 if the planned "
        "ending is already good.\n"
        "why: one short sentence.")
    try:
        cut: Cut = judge.ask([prompt], Cut, temperature=0.2)
    except (Exception, SystemExit) as e:
        print(f"     ending check: AI not available ({str(e)[:60]}), using the filler-word check", flush=True)
        return None
    s, e = pa, pb
    if cut.start_line >= 0:
        if cut.start_line in {i for i, _ in zone_a}:
            s = lines[cut.start_line].start - LEAD
        else:
            print(f"     ending check: AI start line {cut.start_line} is not near the start, ignoring it", flush=True)
    if cut.end_after_line >= 0:
        if cut.end_after_line in {i for i, _ in zone_b}:
            k = cut.end_after_line
            nxt = next((ln for ln in lines[k + 1:] if ln.text.strip()), None)
            if lines[k].end + TAIL >= pb or nxt is None or nxt.start > pb:
                e = max(pb, lines[k].end + TAIL)          # ending is after this line anyway: maybe include it
            else:
                e = max(lines[k].end + TAIL, min(nxt.start - 0.1, pb))   # stop before the bad line, keep the action
                e = min(e, nxt.start - 0.05)
        else:
            print(f"     ending check: AI end line {cut.end_after_line} is not near the end, ignoring it", flush=True)
    if (s, e) == (pa, pb):
        return None
    return s, e, cut.why


def prepare_part(src: Path, a: float, b: float, cfg: dict, judge=None, about: str = "", subs: bool = True,
                 min_len: float = 12.0, lo: float = 0.0, hi: float = 1e9) -> tuple[float, float, list[Word], str]:
    """-> (start, end, caption words relative to the new start, note). Times in stream seconds."""
    w0 = max(0.0, a - PRE)
    win = (b + POST) - w0
    pa, pb = a - w0, b - w0
    with tempfile.TemporaryDirectory() as tmp:
        wav = subtitles.extract_audio(src, w0, win, Path(tmp) / "a.wav")
        win = min(win, subtitles_duration(wav))
        segs = subtitles.transcribe(wav, cfg["subtitles"]["whisper_model"])
        regions = speech_regions(wav)
        lines_txt = []
        if segs and subs:          # captions off: skip the slow AI caption step, the ending checks use Whisper's own text
            lines_txt = subtitles.romanize(wav, segs, [cfg["ai"]["model"], *cfg["ai"].get("fallback_models", [])])
        words = lock_to_speech(subtitles.to_words(segs, lines_txt), regions) if segs and lines_txt else []
    # a line runs from its first spoken word to its last one (Whisper's segment times can start long before the
    # words: a 27 s chapter with "ek min hold karna bhai log" only at the end looked like one long line)
    lines = [Line(s["words"][0][0] if s["words"] else s["start"], s["words"][-1][1] if s["words"] else s["end"],
                  (lines_txt[i] if i < len(lines_txt) else s["text"]), _heard(s["text"]))
             for i, s in enumerate(segs)]

    note = ""
    pick = ai_cut(judge, lines, pa, pb, about) if judge is not None else None
    if pick:
        s, e, why = pick
        if e - s >= min_len:
            note = f"AI: {why}"
            pa, pb = s, e
    pa, pb = snap(pa, pb, lines, win)
    pa, pb, dropped = drop_filler(pa, pb, lines, min_len)
    if dropped:
        note += ("; " if note else "") + "cut filler " + ", ".join(dropped)
    if pb - pa < min_len:                       # never make a chapter too short: fall back to the plan, snapped
        pa, pb = snap(a - w0, b - w0, lines, win)
    if not note.startswith("AI"):               # without the AI, don't wander far from the plan
        pa = max(pa, a - w0 - 5)
    pa = max(pa, lo - w0)                       # never overlap the previous / next chapter (no repeated footage)
    pb = min(pb, hi - w0)
    if pb - pa < min_len:                       # the snapping made it too short (or end before start): use the plan
        pa, pb, note = max(a, lo) - w0, min(b, hi) - w0, "kept the planned cut"
    if pb <= pa:
        raise ValueError(f"bad cut {w0 + pa:.1f}-{w0 + pb:.1f}s for '{about}'")
    rel = [Word(w.start - pa, w.end - pa, w.text) for w in words if w.start >= pa - 0.05 and w.end <= pb + 0.3]
    return round(w0 + pa, 2), round(w0 + pb, 2), rel, note


def _heard(text: str) -> str:
    try:
        return subtitles.offline_roman(text)
    except Exception:
        return ""


def subtitles_duration(wav: Path) -> float:
    import wave
    with wave.open(str(wav)) as f:
        return f.getnframes() / f.getframerate()
