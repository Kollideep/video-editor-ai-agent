"""Hinglish subtitles in English letters, with word-by-word timing.

1. faster-whisper (free, runs on the CPU) finds what is said and when each word starts.
2. Gemini listens to the same audio, fixes mistakes and writes it in English letters
   ("bhai ye kya hua"), keeping one output line per Whisper segment.
"""
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .ffmpeg import find_tool, run


@dataclass
class Word:
    start: float
    end: float
    text: str


def extract_audio(src: Path, start: float, length: float, dst: Path) -> Path:
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.2f}",
         "-t", f"{length:.2f}", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", str(dst)])
    return dst


_MODELS: dict = {}
_LOCK = threading.Lock()


def transcribe(audio: Path, model_size: str) -> list[dict]:
    from faster_whisper import WhisperModel
    with _LOCK:                       # load the speech model once, not for every clip
        if model_size not in _MODELS:
            _MODELS[model_size] = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=4)
    model = _MODELS[model_size]

    def run(lang: str):
        segments, _ = model.transcribe(str(audio), language=lang, word_timestamps=True, vad_filter=True,
                                       condition_on_previous_text=False, beam_size=1,
                                       temperature=[0.0, 0.5])   # measured: all speech found, 5x faster than default
        good, bad = [], []
        for s in segments:
            # compression_ratio > 2.4 = Whisper stuck in a loop ("laga laga laga ..."): over music, or when it is
            # forced to hear English dialogue as Hindi. "No speech" needs BOTH signals (Whisper's own rule).
            silent = s.no_speech_prob > 0.6 and s.avg_logprob < -1.0
            if not s.text.strip() or silent:
                continue
            seg = {"start": s.start, "end": s.end, "text": s.text.strip(),
                   "words": [(w.start, w.end, w.word.strip()) for w in (s.words or []) if w.word.strip()]}
            (bad if s.avg_logprob < -1.5 or s.compression_ratio > 2.4 else good).append(seg)
        return good, bad

    out, failed = run("hi")
    # Game characters speak English. Forced to Hindi, Whisper loops on their lines and they got no captions at all
    # (the Mandy scene). Where the Hindi pass failed, transcribe in English and fill those gaps.
    if sum(s["end"] - s["start"] for s in failed) > 2.0:
        en, _ = run("en")
        taken = [(s["start"], s["end"]) for s in out]
        for s in en:
            mid = (s["start"] + s["end"]) / 2
            if not any(a - 0.3 <= mid <= b + 0.3 for a, b in taken):
                out.append(s)
        out.sort(key=lambda s: s["start"])
    return out


_DEAD: dict[str, float] = {}     # model -> when it failed. Tried again after 10 min (the studio runs for hours)


def romanize(audio: Path, segments: list[dict], models: list[str] | str) -> list[str]:
    """Correct + transliterate each segment: OpenAI from the text (fast, if set up), else Gemini listening to the audio,
    else the offline converter."""
    from . import llm
    if llm.available():
        try:
            return llm.romanize_text(segments)
        except Exception as e:
            print(f"   captions: OpenAI failed ({str(e)[:80]}), using Gemini", flush=True)
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                          http_options=types.HttpOptions(timeout=180_000))     # never hang forever
    items = [{"i": i, "start": round(s["start"], 1), "end": round(s["end"], 1), "text": s["text"]}
             for i, s in enumerate(segments)]
    prompt = (
        "This is audio from a Hindi-English (Hinglish) GTA gaming stream, plus an automatic transcript "
        "split into numbered segments with times. The transcript may have mistakes and may be in Devanagari.\n"
        f"Listen to the audio and return a JSON list of EXACTLY {len(segments)} strings, one per segment, in the "
        "same order (never merge or split segments):\n"
        "- the corrected words actually spoken in that time range\n"
        "- Hindi written in English letters the way Indian youth type it (bhai, kya hua, chal, arre yaar)\n"
        "- English words stay English. Never use Devanagari. No emojis.\n"
        "- caption BOTH the streamer and the game characters' spoken dialogue (viewers follow the story with it)\n"
        "- empty string only if nobody actually speaks in that time range (music lyrics, noise, explosions)\n\n"
        + json.dumps(items, ensure_ascii=False))
    f = None
    for attempt in range(4):                     # uploads fail too when Gemini is overloaded / Wi-Fi drops
        try:
            f = client.files.upload(file=str(audio))
            break
        except Exception as e:
            print(f"   romanize upload failed ({type(e).__name__}), retrying in {10 * (attempt + 1)}s", flush=True)
            time.sleep(10 * (attempt + 1))
    if f is None:
        print("   Gemini unreachable for subtitles: using the offline Hindi -> English letters converter", flush=True)
        return [offline_roman(sg["text"]) for sg in segments]
    try:
        while f.state and f.state.name == "PROCESSING":
            time.sleep(1)
            try:
                f = client.files.get(name=f.name)
            except Exception:
                pass
        models = [models] if isinstance(models, str) else list(models)
        near = None                                  # an answer with 1-2 lines too many/few, used if nothing better
        waits = 0
        for attempt in range(12):
            live = [m for m in models if time.time() - _DEAD.get(m, 0) > 600]
            if not live:
                # every model busy at once ("high demand" spikes pass in a minute or two): wait rather than fall
                # back to the offline converter, whose captions are much worse
                if waits >= 3 or near is not None:
                    break
                waits += 1
                print(f"   romanize: all Gemini models busy, waiting 60s and trying again ({waits}/3)", flush=True)
                time.sleep(60)
                for m in models:
                    _DEAD.pop(m, None)
                continue
            model = live[0]
            try:
                resp = client.models.generate_content(
                    model=model, contents=[f, prompt],
                    config=types.GenerateContentConfig(response_mime_type="application/json",
                                                       response_schema=list[str], temperature=0.2))
                lines = resp.parsed if resp.parsed is not None else json.loads(resp.text)
                if len(lines) == len(segments):
                    # sometimes Gemini calls ALL of the streamer's lines "game voices" and blanks them: ask again
                    if len(segments) >= 3 and not any(str(x).strip() for x in lines) and attempt == 0:
                        print("   romanize: every line came back empty, asking again", flush=True)
                        continue
                    return [str(x) for x in lines]
                if abs(len(lines) - len(segments)) <= 2 and near is None:
                    near = [str(x) for x in lines]
                if near is not None and attempt >= 1:
                    break
                print(f"   romanize: got {len(lines)} lines for {len(segments)} segments, retrying")
            except Exception as e:
                msg = str(e)
                if "exceeded your current quota" in msg or "404" in msg[:5] or ("503" in msg[:5] and attempt >= 1):
                    _DEAD[model] = time.time()
                    print(f"   romanize: '{model}' unavailable, trying next model", flush=True)
                    continue
                print(f"   romanize attempt {attempt + 1} failed: {msg[:120]}", flush=True)
                time.sleep(15 * (attempt + 1))
    finally:
        try:
            client.files.delete(name=f.name)
        except Exception:
            pass
    if near is not None:                             # much better than the offline converter
        print(f"   romanize: using the answer with {len(near)} lines for {len(segments)} segments", flush=True)
        if len(near) > len(segments):
            near = near[:len(segments) - 1] + [" ".join(near[len(segments) - 1:])]
        return near + [offline_roman(sg["text"]) for sg in segments[len(near):]]
    print("   Gemini unavailable for subtitles: using the offline Hindi -> English letters converter", flush=True)
    return [offline_roman(sg["text"]) for sg in segments]


def _roman_word(w: str) -> str:
    """ITRANS spelling -> how people type Hinglish (bhAI -> bhai, chala -> chal, gayA -> gaya)."""
    if not re.search(r"[A-Za-z]", w):
        return w
    w = w.replace(".N", "n").replace("M", "n").replace("~N", "n").replace("~n", "n").replace(".D", "d")
    w = w.replace("Ch", "chh").replace("Sh", "sh").replace("shh", "sh").replace("RRi", "ri").replace("R^i", "ri")
    w = w.replace("x", "ksh").replace("GY", "gy").replace(".", "").replace("^", "")
    if len(w) > 2 and w.endswith("a") and w[-2] not in "aeiouAEIOU":
        w = w[:-1]                                     # Hindi drops the final 'a': chala -> chal
    w = w.replace("AI", "ai").replace("aI", "ai").replace("AU", "au")
    w = re.sub(r"A$", "a", w).replace("A", "aa")
    w = re.sub(r"I$", "i", w).replace("I", "ee")
    w = re.sub(r"U$", "u", w).replace("U", "oo")
    return w.lower()


def offline_roman(text: str) -> str:
    from indic_transliteration import sanscript
    from indic_transliteration.sanscript import transliterate
    itrans = transliterate(text, sanscript.DEVANAGARI, sanscript.ITRANS)
    common = {"naheen": "nahi", "nahin": "nahi", "hain": "hai", "main": "main", "a": "aa", "kyaa": "kya",
              "haan": "haan", "aur": "aur", "mujhe": "mujhe", "kuchh": "kuch", "achchha": "accha", "yaar": "yaar"}
    out = []
    for w in itrans.split():
        r = _roman_word(w)
        out.append(common.get(r, r))
    return " ".join(out)


def _key(tok: str) -> str:
    """Loose spelling key so 'kyaa'/'kya' or 'nahin'/'nahi' match: lowercase, no doubled letters, no inner vowels."""
    t = re.sub(r"[^a-z0-9]", "", tok.lower())
    t = re.sub(r"(.)\1+", r"\1", t)
    return t[:1] + re.sub(r"[aeiouy]", "", t[1:]) if t else ""


def _time_at(ws: list[tuple], f: float) -> float:
    """Time at a fractional Whisper word index (2.5 = halfway through word 2). Pauses between words are skipped."""
    i = min(int(f), len(ws) - 1)
    s, e, _ = ws[i]
    return s + (e - s) * min(max(f - i, 0.0), 1.0)


def _align(seg: dict, toks: list[str]) -> list[Word]:
    """Map the corrected words onto Whisper's real word timings.

    Whisper's words are converted to English letters and matched with the corrected words; matched words get
    Whisper's exact time, unmatched runs share the time of the Whisper words they replace. (The old way spread
    words evenly over the whole segment, which drifts badly when the segment has pauses in it.)
    """
    from difflib import SequenceMatcher
    ws = seg["words"]
    if not ws:
        step = (seg["end"] - seg["start"]) / len(toks)
        return [Word(seg["start"] + i * step, seg["start"] + (i + 1) * step, t) for i, t in enumerate(toks)]
    if len(toks) == len(ws):
        return [Word(s, e, t) for (s, e, _), t in zip(ws, toks)]
    try:
        heard = [_key(offline_roman(w)) for _, _, w in ws]
    except Exception:                                      # transliteration lib missing: match on raw text
        heard = [_key(w) for _, _, w in ws]
    out: list[Word] = []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, heard, [_key(t) for t in toks], autojunk=False).get_opcodes():
        if op == "equal":
            out += [Word(ws[i1 + k][0], ws[i1 + k][1], toks[j1 + k]) for k in range(j2 - j1)]
        elif op == "replace":
            n, m = i2 - i1, j2 - j1
            for k in range(m):
                a, b = _time_at(ws, i1 + k * n / m), _time_at(ws, i1 + (k + 1) * n / m - 1e-6)
                out.append(Word(a, max(b, a + 0.05), toks[j1 + k]))
        elif op == "insert":                               # words Whisper missed: squeeze in at that spot
            a = ws[i1 - 1][1] if i1 > 0 else ws[0][0] - 0.1 * (j2 - j1)
            b = ws[i1][0] if i1 < len(ws) else a + 0.25 * (j2 - j1)
            if b - a < 0.08 * (j2 - j1):                   # no gap: share the neighbouring word's time
                a = (ws[i1 - 1][0] + ws[i1 - 1][1]) / 2 if i1 > 0 else a
                b = max(b, a + 0.08 * (j2 - j1))
            step = (b - a) / (j2 - j1)
            out += [Word(a + k * step, a + (k + 1) * step, toks[j1 + k]) for k in range(j2 - j1)]
        # "delete": Whisper heard words the corrected line dropped (noise) -> nothing to show
    for k in range(1, len(out)):                           # keep times in order
        if out[k].start < out[k - 1].start:
            out[k].start = out[k - 1].start
        out[k].end = max(out[k].end, out[k].start + 0.05)
    return out


def to_words(segments: list[dict], lines: list[str]) -> list[Word]:
    """Give every romanized word a start/end time, aligned to Whisper's per-word timing."""
    words: list[Word] = []
    for seg, line in zip(segments, lines):
        # captions are in English letters only: a word still in Hindi script is Whisper noise the AI could not fix
        # (e.g. "तर रस" over road noise), so it is dropped rather than shown
        toks = [t for t in re.sub(r"[^\w\s'?!.,]", "", line).split() if t and not re.search(r"[ऀ-ॿ]", t)]
        if toks:
            words += _align(seg, toks)
    # Whisper stretches a sentence's last word over the silence after it, so the caption stayed on screen after
    # the speaker had finished. No single word is spoken for more than ~1.2 s.
    for w in words:
        w.end = min(w.end, w.start + 1.2)
    return words
