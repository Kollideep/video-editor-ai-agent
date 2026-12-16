"""Long "best moments" videos (16:9): AI editor plan + rendering.

Video structure: teaser ("coming up") -> chapters with title cards -> end screen (20 s, room for
YouTube's end-screen elements). Each part is rendered separately and joined without re-encoding.
"""
import json
import tempfile
from pathlib import Path

from pydantic import BaseModel

from .config import ROOT
from .ffmpeg import duration, encoder_args, find_tool, run
from .render import YELLOW, _clean, _pill, _t, caption_events, last_frame, round_photo_filter
from .subtitles import Word

W, H, FPS = 1920, 1080, 30
END_SCREEN_SEC = 20
END_X = 960         # end screen: channel photo + name in the centre


# ---------------------------------------------------------------- planning

class Segment(BaseModel):
    moment_id: int
    start_sec: float
    end_sec: float
    chapter_title: str
    bridge_text: str = ""


class VideoPlan(BaseModel):
    title: str
    description: str
    tags: list[str]
    thumbnail_text: str
    thumbnail_time_sec: float
    teaser_start_sec: float
    teaser_end_sec: float
    segments: list[Segment]


class Plan(BaseModel):
    videos: list[VideoPlan]


MERGE_GAP = 20      # segments closer than this are joined into one: no cut at all, the story just flows on
SCENE_GAP = 90      # a bigger jump is a new scene: flash + whoosh + a "what changed" card. Smaller: a plain cut
MIN_SEG = 15        # shorter chapters feel random (and YouTube ignores chapters under 10 s)


def exact_segments(segs: list[dict]) -> list[dict]:
    """You edited the scenes: keep every one exactly as it is. A scene with the same name as the one before it, close
    by in the stream, is the same chapter going on (`cont`: no new title card)."""
    out, prev, num = [], None, 0
    for s in segs:
        s = dict(s)
        gap = 0.0 if prev is None else s["start"] - prev["end"]
        s["cont"] = prev is not None and s["chapter"] == prev["chapter"] and abs(gap) <= SCENE_GAP
        num += not s["cont"]
        s.update(num=num, jump=prev is None or (not s["cont"] and not -1 <= gap <= SCENE_GAP), gap_sec=round(gap, 1))
        s.setdefault("bridge", "")
        out.append(s)
        prev = s
    return out


def finalize_segments(segs: list[dict]) -> list[dict]:
    """Join segments that (almost) touch, drop tiny ones, and mark where a new scene starts (`jump`)."""
    out: list[dict] = []
    for s in sorted((dict(x) for x in segs), key=lambda x: x["start"]):
        if out and s["start"] - out[-1]["end"] <= MERGE_GAP:
            out[-1]["end"] = max(out[-1]["end"], s["end"])
            continue
        out.append(s)
    out = [s for s in out if s["end"] - s["start"] >= MIN_SEG]
    prev = None
    for s in out:
        s["jump"] = prev is None or s["start"] - prev > SCENE_GAP
        s["gap_sec"] = 0.0 if prev is None else round(s["start"] - prev, 1)
        s.setdefault("bridge", "")
        prev = s["end"]
    return out


def make_plan(judge, moments: list[dict], stream_len: float, channel: str, request: str = "") -> list[dict]:
    rows = [{k: m[k] for k in ("id", "start_sec", "end_sec", "score", "type", "title", "what_happens",
                               "copyrighted_music")} for m in moments]
    prompt = (ROOT / "prompts" / "editor_prompt.md").read_text(encoding="utf-8").format(
        channel=channel, stream_len=f"{stream_len / 60:.0f} minutes",
        moments=json.dumps(rows, ensure_ascii=False))
    prompt += "\n\n" + (ROOT / "prompts" / "title_style.md").read_text(encoding="utf-8")
    if request:
        prompt += ("\nREQUEST FROM THE STREAMER (highest priority: follow it, even if it changes the rules above "
                   f"about which moments, how many videos or how long):\n{request}\n")
    plan: Plan = judge.ask([prompt], Plan, temperature=0.3)
    by_id = {m["id"]: m for m in moments}
    videos = []
    for v in plan.videos[:2]:
        segs = []
        for s in v.segments:
            m = by_id.get(s.moment_id)
            if not m:
                continue
            a = max(s.start_sec, m["start_sec"] - 10, 0)        # room for setup before the action
            # a segment may run on through the next moments (joined scene), up to 5 s after the last one it covers
            last_end = max((x["end_sec"] for x in moments if x["start_sec"] < s.end_sec and x["end_sec"] > a),
                           default=m["end_sec"])
            b = min(s.end_sec, last_end + 5, a + 360, stream_len)
            if b - a >= 8:
                segs.append({"moment_id": m["id"], "start": round(a, 1), "end": round(b, 1),
                             "chapter": s.chapter_title, "bridge": s.bridge_text})
        clean = finalize_segments(segs)
        if not clean:
            continue
        ts, te = v.teaser_start_sec, v.teaser_end_sec
        if not (6 <= te - ts <= 15) or not any(s["start"] <= ts and te <= s["end"] + 1 for s in clean):
            best = max(clean, key=lambda s: by_id[s["moment_id"]]["score"])     # fallback teaser
            ts, te = best["start"], min(best["end"], best["start"] + 10)
        videos.append({**v.model_dump(exclude={"segments"}), "teaser_start_sec": ts, "teaser_end_sec": te,
                       "segments": clean, "content_sec": round(sum(s["end"] - s["start"] for s in clean), 1)})
    return videos


# ---------------------------------------------------------------- ASS overlays (1920x1080)

STYLES = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Arial Black,62,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,6,3,2,120,120,70,1
Style: Tag,Impact,64,&H00FFFFFF,&H00FFFFFF,&H001E1EE6,&H00000000,0,0,0,0,100,100,2,0,3,14,0,7,0,0,0,1
Style: ChapNum,Impact,58,&H00FFFFFF,&H00FFFFFF,&H001E1EE6,&H00000000,0,0,0,0,100,100,2,0,3,12,0,4,0,0,0,1
Style: ChapTitle,Arial Black,50,&H00FFFFFF,&H00FFFFFF,&HB0101010,&H00000000,0,0,0,0,100,100,1,0,3,14,0,4,0,0,0,1
Style: Shape,Arial,20,&H000000FF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1
Style: Btn,Arial Black,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,1,0,1,0,0,5,0,0,0,1
Style: Icon,Segoe UI Emoji,64,&H0000F2FF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,4,2,5,0,0,0,1
Style: Big,Impact,110,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,3,0,1,8,5,5,0,0,0,1
Style: Mid,Arial Black,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,1,0,1,5,3,5,0,0,0,1
Style: Small,Arial Black,40,&H0000F2FF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,1,0,1,4,2,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _d(layer, t0, t1, style, text):
    return f"Dialogue: {layer},{_t(t0)},{_t(t1)},{style},,0,0,0,,{text}"


def chapter_card(num: int, total: int, title: str) -> list[str]:
    """Lower-third: red 'PART 3/10' + dark title bar, slides in from the left, fades out."""
    a, b = 0.35, 4.0
    return [
        _d(2, a, b, "ChapNum", rf"{{\move(-400,840,80,840,0,280)\fad(0,300)}}PART {num}/{total}"),
        _d(2, a + 0.15, b, "ChapTitle", rf"{{\move(-900,930,80,930,0,320)\fad(0,300)}}{_clean(title).upper()}"),
    ]


def bridge_card(text: str, gap_sec: float) -> list[str]:
    """Top-left card at a scene change: the editor's 'what changed' line, or how much time was skipped."""
    text = _clean(text).strip()
    if not text:
        mins = round(gap_sec / 60)
        text = f"{mins} MINUTE BAAD..." if mins >= 2 else "THODI DER BAAD..."
    return [_d(3, 0.2, 3.6, "Tag", rf"{{\pos(50,50)\fad(200,300)}}{text.upper()}")]


def subscribe_reminder(t0: float) -> list[str]:
    """Small animated SUBSCRIBE pill in the bottom-right corner: pops in, gets 'clicked', bell rings."""
    x, y, click = 1640, 960, t0 + 1.3
    pill = _pill(380, 96)
    pop = r"\fscx0\fscy0\t(0,180,\fscx112\fscy112)\t(180,320,\fscx100\fscy100)"
    shake = "".join(rf"\t({i * 90},{(i + 1) * 90},\frz{a})" for i, a in enumerate([20, -20, 14, -14, 0]))
    end = t0 + 5.0
    return [
        _d(3, t0, click, "Shape", rf"{{\pos({x},{y}){pop}\p1}}{pill}"),
        _d(4, t0, click, "Btn", rf"{{\pos({x},{y}){pop}}}SUBSCRIBE"),
        _d(3, click, end, "Shape", rf"{{\pos({x},{y})\1c&H00404040&\fad(0,300)\p1}}{pill}"),
        _d(4, click, end, "Btn", rf"{{\pos({x},{y})\1c&H00DDDDDD&\fad(0,300)}}SUBSCRIBED"),
        _d(4, click + 0.1, end, "Icon", rf"{{\pos({x - 250},{y})\fad(100,300){shake}}}" + "\U0001F514"),
        _d(5, t0 + 0.6, click + 0.5, "Icon",
           rf"{{\move({x + 160},{y + 140},{x + 60},{y + 40},0,650)\c&H00FFFFFF&\fs80\fad(100,200)}}" + "\U0001F446"),
    ]


def end_screen_events(cfg: dict, has_photo: bool) -> list[str]:
    e = END_SCREEN_SEC
    ev = [
        _d(1, 0.2, e, "Big", r"{\pos(960,150)\fad(300,0)}THANKS FOR WATCHING!"),
        _d(1, 0.5, e, "Small", r"{\pos(960,245)\fad(300,0)}" + _clean(cfg.get("line_bottom", ""))),
        # centre: channel photo + name (no empty "watch this next" box: it looked blank)
        _d(1, 0.8, e, "Mid", rf"{{\pos({END_X},390)\fad(300,0)}}" + _clean(cfg.get("channel_name", ""))),
        _d(1, 1.0, e, "Small", rf"{{\pos({END_X},890)\fad(300,0)}}" + _clean(cfg.get("channel_handle", ""))),
    ]
    if has_photo:
        ring = _pill(352, 352)
        ev.append(_d(1, 0.8, e, "Shape", rf"{{\pos({END_X},640)\1a&HFF&\bord12\3c&H000000FF&\blur14\fad(300,0)\p1}}" + ring))
        ev.append(_d(2, 0.8, e, "Shape", rf"{{\pos({END_X},640)\1a&HFF&\bord5\3c&H004040FF&\blur2\fad(300,0)\p1}}" + ring))
    return ev


# ---------------------------------------------------------------- rendering

WHOOSH = ("aevalsrc='0.9*(random(0)*2-1)*exp(-7*t)*(1-exp(-35*t))':s=48000:d=0.7,"
          "bandpass=f=1800:width_type=h:w=2600,pan=stereo|c0=c0|c1=c0")
ENHANCE = "unsharp=5:5:0.6:5:5:0,eq=contrast=1.05:saturation=1.15"


def render_clip(src: Path, start: float, length: float, ass: str, dst: Path, flash: bool = True,
                look: str = "", speed: float = 1.0):
    """One part of the long video: gameplay + overlays, white flash + whoosh at the start.

    `length` is the finished length; with speed 0.5 it uses half as much of the stream.
    """
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "o.ass").write_text(ass, encoding="utf-8")
        pre = (f"setpts=PTS/{speed}," if speed != 1 else "") + (look + "," if look else "")
        vf = (f"[0:v]{pre}scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},{ENHANCE}"
              + (",fade=t=in:st=0:d=0.25:color=white" if flash else "") + ",subtitles=o.ass[v];")
        tempo = ("" if speed == 1 else f"atempo=0.5,atempo={speed / 0.5:.3f}," if speed < 0.5 else f"atempo={speed:.3f},")
        af = (f"[0:a]{tempo}aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
              f"afade=t=in:d=0.15,afade=t=out:st={max(length - 0.25, 0):.2f}:d=0.25[ga];"
              + ("[1:a]volume=0.5[wh];[ga][wh]amix=inputs=2:duration=first:normalize=0[mx];" if flash else
                 "[ga]anull[mx];")
              + "[mx]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
             "-ss", f"{start:.2f}", "-t", f"{length * speed:.2f}", "-i", str(src),
             *(["-f", "lavfi", "-i", WHOOSH] if flash else []),
             "-filter_complex", vf + af, "-map", "[v]", "-map", "[a]", *encoder_args(),
             "-t", f"{length:.2f}", str(dst.resolve())], cwd=tmp)


def render_end_screen(src: Path, at: float, cfg: dict, photo: Path | None, dst: Path):
    music = next(iter(sorted((ROOT / "assets" / "music").glob("*.mp3"))), None) if (ROOT / "assets" / "music").exists() else None
    e = END_SCREEN_SEC
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # blur + round photo are prepared ONCE as still images (doing them per frame took ~3 min)
        raw = last_frame(src, at, tmp / "raw.png")
        bg = tmp / "bg.png"
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw), "-vf",
             f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=20:2,"
             "eq=brightness=-0.3:saturation=1.1,vignette=PI/4", str(bg)])
        (tmp / "o.ass").write_text(STYLES + "\n".join(end_screen_events(cfg, bool(photo))) + "\n", encoding="utf-8")
        inputs = ["-loop", "1", "-framerate", str(FPS), "-t", str(e), "-i", str(bg)]
        fc = (f"[0:v]scale={W + 96}:{H + 54},crop={W}:{H}:x='48-48*t/{e}':y='27-27*t/{e}',"   # slow drift
              "setsar=1[bg];")
        n = 1
        if photo:
            ph = tmp / "photo.png"
            run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-i", str(photo),
                 "-filter_complex", round_photo_filter("0:v", 340, "p"), "-map", "[p]", "-frames:v", "1", str(ph)])
            inputs += ["-loop", "1", "-framerate", str(FPS), "-t", str(e), "-i", str(ph)]
            fc += f"[{n}:v]format=rgba,fade=t=in:st=0.8:d=0.3:alpha=1[ph];"
            fc += f"[bg][ph]overlay=x={END_X}-170:y=640-170[bg2];"
            n += 1
        else:
            fc += "[bg]null[bg2];"
        fc += "[bg2]subtitles=o.ass,format=yuv420p[v];"
        if music:
            inputs += ["-i", str(music)]
            fc += (f"[{n}:a]atrim=0:{e},asetpts=PTS-STARTPTS,aformat=sample_fmts=fltp:sample_rates=48000:"
                   f"channel_layouts=stereo,afade=t=in:d=1,afade=t=out:st={e - 2}:d=2,loudnorm=I=-18[a]")
        else:
            inputs += ["-f", "lavfi", "-t", str(e), "-i", "anullsrc=r=48000:cl=stereo"]
            fc += f"[{n}:a]anull[a]"
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *inputs,
             "-filter_complex", fc, "-map", "[v]", "-map", "[a]", *encoder_args(), "-t", str(e),
             str(dst.resolve())], cwd=tmp)


def render_thumbnail(src: Path, at: float, text: str, photo: Path | None, dst: Path):
    ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: T,Impact,138,&H0000F2FF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,1,0,1,10,8,7,40,470,40,1
Style: G,Impact,60,&H00FFFFFF,&H00FFFFFF,&H001E1EE6,&H00000000,0,0,0,0,100,100,2,0,3,12,0,1,40,0,40,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ass += _d(1, 0, 10, "T", r"{\frz3}" + _clean(text).upper()) + "\n" + _d(1, 0, 10, "G", "GTA 6") + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "t.ass").write_text(ass, encoding="utf-8")
        inputs = ["-ss", f"{max(at, 0):.2f}", "-i", str(src)]
        fc = "[0:v]scale=1280:720:flags=lanczos,eq=saturation=1.35:contrast=1.12,unsharp=5:5:1.0[bg];"
        if photo:
            inputs += ["-i", str(photo)]
            fc += round_photo_filter("1:v", 330, "ph") + ";[bg][ph]overlay=x=1280-330-40:y=720-330-50[bg2];"
        else:
            fc += "[bg]null[bg2];"
        fc += "[bg2]subtitles=t.ass[v]"
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", fc,
             "-map", "[v]", "-frames:v", "1", "-q:v", "2", str(dst.resolve())], cwd=tmp)


def concat(parts: list[Path], dst: Path):
    with tempfile.TemporaryDirectory() as tmp:
        lst = Path(tmp) / "list.txt"
        lst.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts), encoding="utf-8")
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(dst.resolve())])


def clip_ass(words: list[Word], length: float, extra: list[str]) -> str:
    return STYLES + "\n".join(caption_events(words, length, per_group=4) + extra) + "\n"


def hms(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def part_durations(parts: list[Path]) -> list[float]:
    return [duration(p) for p in parts]
