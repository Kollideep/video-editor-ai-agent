"""Build the 9:16 Short: gaming layout, quality boost, captions, hook text, end screen."""
import re
import tempfile
from pathlib import Path

from .config import ROOT
from .ffmpeg import encoder_args, find_tool, run
from .subtitles import Word

W, H = 1080, 1920
FG_W, FG_H = 1080, 810            # gameplay box (4:3 crop of the 16:9 stream, zoomed on the centre)
FG_Y = (H - FG_H) // 2 - 60       # a bit above the middle: hook text above it, captions below

YELLOW = "&H0000F2FF&"


def _clean(text: str) -> str:
    text = re.sub(r"[{}\\]", "", text)
    return "".join(ch for ch in text if ord(ch) < 0x2000 or ch in "•").strip()   # ASS can't draw emoji


def _t(sec: float) -> str:
    cs = int(round(max(sec, 0) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def build_ass(words: list[Word], hook: str, main_len: float, outro_len: float, outro_cfg: dict) -> str:
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,Impact,92,&H00FFFFFF,&H00FFFFFF,&H001E1EE6,&H00000000,0,0,0,0,100,100,1,0,3,16,0,8,70,70,250,1
Style: Cap,Arial Black,80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,7,4,2,70,70,430,1
Style: Big,Impact,130,&H00FFFFFF,&H00FFFFFF,&H001E1EE6,&H00000000,0,0,0,0,100,100,2,0,3,26,0,5,40,40,0,1
Style: Mid,Arial Black,64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,6,3,5,40,40,0,1
Style: Small,Arial Black,46,&H0000F2FF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,5,2,5,40,40,0,1
Style: Name,Impact,128,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,3,0,1,8,5,5,40,40,0,1
Style: Handle,Arial,46,&H00E6E6E6,&H00FFFFFF,&H00000000,&H99000000,1,0,0,0,100,100,1,0,1,3,2,5,40,40,0,1
Style: Shape,Arial,20,&H000000FF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1
Style: Btn,Arial Black,80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,2,0,1,0,0,5,0,0,0,1
Style: Icon,Segoe UI Emoji,110,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,0,0,1,5,3,5,0,0,0,1
Style: Label,Arial Black,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H99000000,0,0,0,0,100,100,1,0,1,4,2,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    hook = _clean(hook).upper()
    if hook:
        ev.append(f"Dialogue: 1,{_t(0)},{_t(main_len)},Hook,,0,0,0,,{{\\fad(150,0)}}{hook}")

    ev += caption_events(words, main_len)
    if outro_cfg.get("overlay_text", True) and outro_len > 0:
        ev += outro_events(main_len, main_len + outro_len, outro_cfg)
    return head + "\n".join(ev) + "\n"


def caption_events(words: list[Word], end_at: float, style: str = "Cap", per_group: int = 3) -> list[str]:
    """Captions in small groups of words; the word being spoken is yellow and slightly bigger."""
    ev, groups, cur = [], [], []
    for w in words:
        if cur and (len(cur) == per_group or w.start - cur[-1].end > 0.6):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    for gi, g in enumerate(groups):
        next_start = groups[gi + 1][0].start if gi + 1 < len(groups) else end_at
        for i, w in enumerate(g):
            start = w.start
            end = g[i + 1].start if i + 1 < len(g) else min(w.end + 0.4, next_start)
            if start >= end_at or end <= start:
                continue
            parts = []
            for j, x in enumerate(g):
                txt = _clean(x.text).upper()
                parts.append(f"{{\\c{YELLOW}\\fscx112\\fscy112}}{txt}{{\\r}}" if j == i else txt)
            ev.append(f"Dialogue: 0,{_t(start)},{_t(min(end, end_at))},{style},,0,0,0,,{' '.join(parts)}")
    return ev


def round_photo_filter(in_label: str, size: int, out_label: str) -> str:
    """ffmpeg filter: crop an image to a circle with a soft edge."""
    return (f"[{in_label}]scale={size}:{size},format=rgba,"
            "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*clip((W*0.49-hypot(X-W/2,Y-H/2))*1.5,0,1)'"
            f"[{out_label}]")


def _pill(w: int, h: int) -> str:
    """ASS vector drawing of a rounded 'pill' button, like YouTube's."""
    r, k = h // 2, int(h / 2 * 0.552)
    return (f"m {r} 0 l {w - r} 0 b {w - r + k} 0 {w} {r - k} {w} {r} b {w} {r + k} {w - r + k} {h} {w - r} {h} "
            f"l {r} {h} b {r - k} {h} 0 {r + k} 0 {r} b 0 {r - k} {r - k} 0 {r} 0")


# Outro timeline, in seconds after the end screen starts (outro_sound uses the same times).
POP_AT, CURSOR_AT, CLICK_AT = 0.35, 1.15, 1.75
PHOTO, PHOTO_Y = 300, 400          # channel photo: diameter and centre height (px)


def outro_events(s: float, e: float, cfg: dict) -> list[str]:
    """Animated end screen: channel name, Subscribe button that gets clicked, bell, like/comment/share."""
    def d(layer, t0, style, text, t1=None):
        return f"Dialogue: {layer},{_t(s + t0)},{_t(t1 if t1 is not None else e)},{style},,0,0,0,,{text}"

    def ms(x):
        return int(x * 1000)

    pill = _pill(700, 175)
    pop = r"\fscx0\fscy0\t(0,200,\fscx115\fscy115)\t(200,360,\fscx100\fscy100)"
    press = r"\t(0,90,\fscx92\fscy92)\t(90,220,\fscx100\fscy100)"
    shake = "".join(rf"\t({i * 90},{(i + 1) * 90},\frz{a})" for i, a in enumerate([20, -20, 15, -15, 8, 0]))
    y = 960
    travel = CLICK_AT - CURSOR_AT          # cursor arrives exactly when the click happens
    ev = [
        d(1, 0.0, "Mid", rf"{{\move(540,120,540,180,0,250)\fad(200,0)\c{YELLOW}}}" + _clean(cfg.get("line_top", ""))),
        d(1, 0.1, "Name", r"{\pos(540,680)\fad(250,0)\fscx80\fscy80\t(0,250,\fscx100\fscy100)}"
          + _clean(cfg.get("channel_name", ""))),
        d(1, 0.2, "Handle", r"{\pos(540,785)\fad(250,0)}" + _clean(cfg.get("channel_handle", ""))),
        # red SUBSCRIBE button with a soft glow, pops in, disappears at the click
        d(2, POP_AT, "Shape", rf"{{\pos(540,{y})\blur14\alpha&H70&{pop}\p1}}{pill}", s + CLICK_AT),
        d(3, POP_AT, "Shape", rf"{{\pos(540,{y}){pop}\p1}}{pill}", s + CLICK_AT),
        d(4, POP_AT, "Btn", rf"{{\pos(540,{y}){pop}}}SUBSCRIBE", s + CLICK_AT),
        # after the click: grey SUBSCRIBED button + shaking bell
        d(3, CLICK_AT, "Shape", rf"{{\pos(540,{y})\1c&H00404040&{press}\p1}}{pill}"),
        d(4, CLICK_AT, "Btn", rf"{{\pos(540,{y})\fs68\1c&H00DDDDDD&{press}}}SUBSCRIBED {{\fnSegoe UI Symbol}}" + "✓"),
        d(4, CLICK_AT + 0.1, "Icon", rf"{{\pos(985,{y})\fs96\c{YELLOW}\fad(100,0){shake}}}" + "\U0001F514"),
        # hand cursor slides in and taps the button
        d(5, CURSOR_AT, "Icon",
          rf"{{\move(900,1350,640,{y + 75},0,{ms(travel)})\fad(120,250)\fs130"
          rf"\t({ms(travel - 0.05)},{ms(travel + 0.05)},\fscx80\fscy80)"
          rf"\t({ms(travel + 0.05)},{ms(travel + 0.2)},\fscx100\fscy100)}}" + "\U0001F446",
          s + CLICK_AT + 0.6),
    ]
    # neon red ring around the channel photo (the photo itself is overlaid by ffmpeg in render_short)
    if _photo_path(cfg):
        r = PHOTO // 2 + 6
        ring = _pill(2 * r, 2 * r)
        ev.append(d(1, 0.05, "Shape", rf"{{\pos(540,{PHOTO_Y})\1a&HFF&\bord14\3c&H000000FF&\blur18\fad(350,0)\p1}}{ring}"))
        ev.append(d(2, 0.05, "Shape", rf"{{\pos(540,{PHOTO_Y})\1a&HFF&\bord6\3c&H004040FF&\blur2\fad(350,0)\p1}}{ring}"))
    # like / comment / share pop in one after another
    for i, (x, icon, label) in enumerate([(230, "\U0001F44D", "LIKE"), (540, "\U0001F4AC", "COMMENT"),
                                          (850, "➦", "SHARE")]):
        t0 = CLICK_AT + 0.35 + i * 0.18
        ev.append(d(1, t0, "Icon", rf"{{\pos({x},1215){pop}}}" + icon))
        ev.append(d(1, t0, "Label", rf"{{\pos({x},1315){pop}}}" + label))
    ev.append(d(1, CLICK_AT + 1.0, "Small", r"{\pos(540,1455)\fad(250,0)}" + _clean(cfg.get("line_bottom", ""))))
    return ev


def outro_sound(seconds: float) -> str:
    """Pop when the button appears, click when pressed, a 'ding' for the bell. Generated, no sound files."""
    b = CLICK_AT + 0.1
    expr = (f"0.35*sin(2*PI*600*t)*exp(-30*(t-{POP_AT}))*gte(t,{POP_AT})"
            f"+0.6*sin(2*PI*2000*t)*exp(-90*(t-{CLICK_AT}))*gte(t,{CLICK_AT})"
            f"+0.25*(sin(2*PI*1320*t)+sin(2*PI*1760*t))*exp(-5*(t-{b}))*gte(t,{b})")
    return f"aevalsrc='{expr}':s=48000:d={seconds}"


def _photo_path(cfg: dict) -> Path | None:
    p = cfg.get("channel_photo") or ""
    if not p:
        return None
    p = Path(p) if Path(p).is_absolute() else ROOT / p
    return p if p.exists() else None


def last_frame(src: Path, at: float, dst: Path) -> Path:
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(at, 0):.2f}",
         "-i", str(src), "-frames:v", "1", str(dst)])
    return dst


def render_short(src: Path, start: float, length: float, words: list[Word], hook: str,
                 outro_cfg: dict, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    outro_len = float(outro_cfg.get("seconds", 4))
    custom = outro_cfg.get("image") or ""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        bg_img = Path(custom) if custom and Path(custom).exists() else last_frame(src, start + length - 0.2, tmp / "last.png")
        outro_blur = "" if custom else ",boxblur=20:2,eq=brightness=-0.28:saturation=1.1"
        (tmp / "subs.ass").write_text(build_ass(words, hook, length, outro_len, outro_cfg), encoding="utf-8")

        fc = (
            "[0:v]split=2[a][b];"
            # background: the same gameplay, blurred and darker, filling the whole 9:16 frame
            "[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,"
            f"eq=brightness=-0.18:saturation=1.25,scale={W}:{H}:flags=bicubic[bg];"
            # foreground: 4:3 centre crop, upscaled with lanczos, denoised, sharpened, punchier colours
            f"[b]crop=ih*4/3:ih,scale={FG_W}:{FG_H}:flags=lanczos,hqdn3d=1.5:1.5:6:6,"
            "unsharp=5:5:0.9:5:5:0,eq=contrast=1.06:saturation=1.18[fg];"
            f"[bg][fg]overlay=0:{FG_Y},setsar=1,fps=30,format=yuv420p[mv];"
            "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,highpass=f=60,"
            f"afade=t=out:st={max(length - 0.35, 0):.2f}:d=0.35[ma];"
            # end screen background: blurred last frame, slow zoom-in, dark edges
            f"[1:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}{outro_blur},"
            f"zoompan=z='1+0.0016*on':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={W}x{H}:fps=30,"
            "vignette=PI/4,setsar=1,format=yuv420p[ov];"
            "[2:a]pan=stereo|c0=c0|c1=c0,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[oa];"
            "[mv][ma][ov][oa]concat=n=2:v=1:a=1[cv][ca];"
        )
        photo = _photo_path(outro_cfg)
        if photo:
            # round crop with a soft edge, fades in when the end screen starts
            top = PHOTO_Y - PHOTO // 2
            fc += (
                f"[3:v]scale={PHOTO}:{PHOTO},format=rgba,"
                "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*clip((W*0.49-hypot(X-W/2,Y-H/2))*1.5,0,1)',"
                f"setpts=PTS-STARTPTS+{length:.3f}/TB,fade=t=in:st={length:.3f}:d=0.35:alpha=1[ph];"
                f"[cv][ph]overlay=x=(W-w)/2:y={top}:"
                f"enable='gte(t,{length:.3f})'[cv2];"
            )
        else:
            fc += "[cv]null[cv2];"
        fc += (
            "[cv2]subtitles=subs.ass[v];"
            "[ca]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"   # YouTube loudness standard
        )
        run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
             "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", str(src),
             "-loop", "1", "-framerate", "30", "-t", f"{outro_len}", "-i", str(bg_img.resolve()),
             "-f", "lavfi", "-i", outro_sound(outro_len),
             *(["-loop", "1", "-framerate", "30", "-t", f"{outro_len}", "-i", str(photo)] if photo else []),
             "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
             *encoder_args(), "-movflags", "+faststart", str(dst.resolve())],
            cwd=tmp)
    return dst


def cover(short: Path, at: float, dst: Path) -> Path:
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(at, 0):.2f}",
         "-i", str(short), "-frames:v", "1", "-q:v", "2", str(dst)])
    return dst
