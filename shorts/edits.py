"""Videos as editable items: a list of scenes + texts, which you can preview, convert, and change with a prompt.

An item (saved in studio_items.json) looks like:
  {id, kind: short|long, origin: plan|clip|import, title, hook, about, description, hashtags, tags, thumbnail_text,
   brightness, cuts: [{start, end, label, speed}], exact, versions: [...], history: [...]}
`cuts` are seconds inside the video FILE. Everything shown to you or to the AI is STREAM time (file time + offset,
because a part downloaded from 26:00 starts at 0 in its file).
"""
import json
import re
import tempfile
import time
import uuid
from pathlib import Path

from pydantic import BaseModel

from .config import ROOT
from .ffmpeg import find_tool, run

BRIGHTNESS = {
    "darker": "curves=all='0/0 0.5/0.42 1/0.95'",
    "normal": "",
    "brighter": "curves=all='0/0 0.15/0.23 0.5/0.6 1/1'",
    "much_brighter": "curves=all='0/0 0.04/0.10 0.15/0.32 0.5/0.66 1/1'",
}
SHORT_MAX = 180                      # YouTube: longer than 3 minutes is not a Short
DRAFT_KEYS = ("title", "hook", "about", "description", "hashtags", "tags", "thumbnail_text", "brightness", "cuts",
              "exact")
VIDEO_KEYS = ("hook", "brightness", "cuts", "thumbnail_text")     # changing these needs a new conversion


# ---------------------------------------------------------------- times

def hms(sec: float) -> str:
    sec = int(max(sec, 0) + 0.5)            # same rounding as the page
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _clock(text: str) -> float:
    """'0:26:50.5' or '26:50' -> seconds."""
    parts = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)]
    sec = 0.0
    for p in parts[-3:]:
        sec = sec * 60 + p
    return sec


def clean_cuts(cuts: list[dict], total: float) -> list[dict]:
    """Keep every scene inside the video file; drop empty ones. Order is kept (a scene may be moved on purpose)."""
    out = []
    for c in cuts:
        a, b = max(0.0, float(c["start"])), min(float(c["end"]), total)
        if b - a < 0.5:
            continue
        speed = min(2.0, max(0.25, float(c.get("speed") or 1)))
        out.append({**c, "start": round(a, 2), "end": round(b, 2), "label": str(c.get("label") or "").strip()[:160],
                    "speed": round(speed, 2)})
    return out


def joined(cuts: list[dict]) -> list[dict]:
    """Scenes that follow straight on (same speed) are one piece of video: no cut between them."""
    out: list[dict] = []
    for c in cuts:
        if out and abs(c["start"] - out[-1]["end"]) <= 0.15 and c.get("speed", 1) == out[-1].get("speed", 1):
            out[-1]["end"] = c["end"]
        else:
            out.append(dict(c))
    return out


def length(cuts: list[dict]) -> float:
    return sum((c["end"] - c["start"]) / (c.get("speed") or 1) for c in cuts)


# ---------------------------------------------------------------- items

def new_item(kind: str, origin: str, cuts: list[dict], **text) -> dict:
    base = {"title": "", "hook": "", "about": "", "description": "", "hashtags": [], "tags": [], "thumbnail_text": "",
            "brightness": "normal", "exact": False, "prompt": "", "score": None, "music": False}
    base.update({k: v for k, v in text.items() if v is not None})
    return {"id": uuid.uuid4().hex[:8], "kind": kind, "origin": origin, "cuts": cuts, **base, "versions": [],
            "history": [], "last_change": None, "error": "", "created": time.strftime("%Y-%m-%dT%H:%M:%S")}


def draft(item: dict) -> dict:
    return json.loads(json.dumps({k: item.get(k) for k in DRAFT_KEYS}))


def needs_convert(item: dict) -> bool:
    """True when the scenes or on-screen text changed after the last conversion."""
    if not item["versions"]:
        return True
    snap = item["versions"][-1]["draft"]
    key = lambda d, k: joined(d["cuts"]) if k == "cuts" else d.get(k)
    used = [k for k in VIDEO_KEYS if not (k == "hook" and item["kind"] == "long")
            and not (k == "thumbnail_text" and item["kind"] == "short")]
    if item["kind"] == "long":                      # chapter names are drawn in long videos
        key = lambda d, k: d.get(k)
    strip = lambda v: [{x: c.get(x) for x in (("start", "end", "speed") + (("label",) if item["kind"] == "long" else ()))}
                       for c in v] if isinstance(v, list) else v
    return any(strip(key(item, k)) != strip(key(snap, k)) for k in used)


def from_short_pick(c: dict, prompt: str = "") -> dict:
    """A judged Short (pipeline.judge_windows) -> item, with the scenes the AI saw in it."""
    v, a, b = c["verdict"], c["clip_start_sec"], c["clip_end_sec"]
    marks = []
    for s in sorted(v.get("scenes") or [], key=lambda s: s["start_sec"]):
        t = c["start_sec"] + s["start_sec"]
        if not marks:
            marks.append([a, s["what"]])            # first scene always starts at the cut
        elif t >= b - 1:
            break
        elif t - marks[-1][0] >= 2:
            marks.append([round(t, 2), s["what"]])
    marks = marks or [[a, v["what_happens"]]]
    ends = [m[0] for m in marks[1:]] + [b]
    cuts = [{"start": m[0], "end": e, "label": m[1], "speed": 1.0} for m, e in zip(marks, ends)]
    return new_item("short", "plan", cuts, title=v["title"], hook=v["hook_text"], about=v["what_happens"],
                    description=v["description"], hashtags=v["hashtags"], score=v["score"],
                    music=v["has_copyrighted_music"], prompt=prompt)


def from_long_plan(p: dict, moments: list[dict], prompt: str = "") -> dict:
    cuts = []
    for s in p["segments"]:
        inside = [m["what_happens"] for m in moments if m["start_sec"] < s["end"] and m["end_sec"] > s["start"]]
        cuts.append({"start": s["start"], "end": s["end"], "label": s["chapter"], "speed": 1.0,
                     "bridge": s.get("bridge", ""), "about": " ".join(inside[:3])})
    return new_item("long", "plan", cuts, title=p["title"], about=p["description"].split("\n")[0],
                    description=p["description"], hashtags=["#GTA6", "#GTA6Hindi", "#Gaming"], tags=p["tags"],
                    thumbnail_text=p["thumbnail_text"], prompt=prompt,
                    teaser=[p["teaser_start_sec"], p["teaser_end_sec"]], thumb_at=p["thumbnail_time_sec"])


# ---------------------------------------------------------------- what the AI watches

def ai_clip(src: Path, windows: list[tuple[float, float]], offset: float, dst: Path) -> Path:
    """Small copy of some windows of the video, with the STREAM clock burned in, so the AI reads exact times."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    inputs, fc = [], ""
    for i, (a, b) in enumerate(windows):
        inputs += ["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src)]
        fc += (f"[{i}:v]fps=10,scale=854:480:force_original_aspect_ratio=decrease,pad=854:480:(ow-iw)/2:(oh-ih)/2,"
               "setsar=1,setpts=PTS-STARTPTS,"
               r"drawtext=fontfile='C\:/Windows/Fonts/arialbd.ttf':text='%{pts\:hms\:" + f"{a + offset:.2f}" + "}':"
               "fontsize=34:fontcolor=yellow:box=1:boxcolor=black:boxborderw=6:x=8:y=8,format=yuv420p"
               f"[v{i}];[{i}:a]aresample=24000,aformat=channel_layouts=mono,asetpts=PTS-STARTPTS[a{i}];")
    n = len(windows)
    fc += "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", fc,
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
         "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", str(dst)])
    return dst


def merge_windows(ws: list[tuple[float, float]], total: float, gap: float = 10) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for a, b in sorted((max(0.0, a), min(b, total)) for a, b in ws):
        if b - a < 1:
            continue
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


# ---------------------------------------------------------------- "make a video of this moment"

class Scene(BaseModel):
    start: str
    end: str
    what: str
    speed: float


class ClipPlan(BaseModel):
    found: bool
    note: str
    scenes: list[Scene]
    title: str
    hook_text: str
    about: str
    description: str
    hashtags: list[str]
    tags: list[str]
    thumbnail_text: str
    thumbnail_time: str
    has_copyrighted_music: bool


def _watch(judge, clip: Path, prompt: str, schema):
    from .watch import _ask
    return _ask(judge, clip, prompt, schema=schema)


def _to_cuts(scenes: list[Scene], offset: float, total: float) -> list[dict]:
    return clean_cuts([{"start": _clock(s.start) - offset, "end": _clock(s.end) - offset, "label": s.what,
                        "speed": s.speed or 1} for s in scenes], total)


def _template(name: str, **kw) -> str:
    text = (ROOT / "prompts" / name).read_text(encoding="utf-8")
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text.replace("{style}", (ROOT / "prompts" / "title_style.md").read_text(encoding="utf-8"))


def plan_clip(judge, src: Path, total: float, offset: float, kind: str, at: float, end: float | None,
              request: str, channel: str) -> dict:
    """You say when and what; the AI finds the exact cut. With an end time, your times are used exactly."""
    if end is not None:
        window = (at, end)
    else:
        window = (at - 45, at + 150) if kind == "short" else (at - 60, at + 900)
    window = (max(0.0, window[0]), min(window[1], total))
    if window[1] - window[0] < 3:
        raise SystemExit(f"{hms(at + offset)} is past the end of this video.")
    fmt = ("a vertical YouTube Short: 20 to 60 seconds in total, up to 90 only if the story needs it" if kind == "short"
           else "a normal horizontal YouTube video: keep the whole story of this moment, usually 3 to 10 minutes")
    cut_rule = (f"The streamer chose the exact cut: {hms(at + offset)} to {hms(end + offset)}. Cover ALL of it: the first "
                "scene starts at that start, the last scene ends at that end, with no gaps." if end is not None else
                f"The streamer says it happens around {hms(at + offset)}. That time is approximate.")
    with tempfile.TemporaryDirectory() as tmp:
        clip = ai_clip(src, [window], offset, Path(tmp) / "ai.mp4")
        plan: ClipPlan = _watch(judge, clip, _template(
            "clip_prompt.md", channel=channel, request=request or "(no description: use the best moment near that time)",
            fmt=fmt, cut_rule=cut_rule, from_ts=hms(window[0] + offset), to_ts=hms(window[1] + offset)), ClipPlan)
    cuts = _to_cuts(plan.scenes, offset, total)
    cuts = [c for c in cuts if c["start"] >= window[0] - 2 and c["end"] <= window[1] + 2]
    if end is not None:                             # your times win, whatever the AI answered
        cuts = [c for c in cuts if c["end"] > at and c["start"] < end] or [
            {"start": at, "end": end, "label": plan.about, "speed": 1.0}]
        for c, nxt in zip(cuts, cuts[1:]):
            c["end"] = nxt["start"]
        cuts[0]["start"], cuts[-1]["end"] = at, end
        cuts = [{**c, "speed": 1.0} for c in cuts if c["end"] - c["start"] >= 0.5] or [
            {"start": at, "end": end, "label": plan.about, "speed": 1.0}]
    elif not plan.found or not cuts:
        raise SystemExit(f"The AI could not find that near {hms(at + offset)}. {plan.note} "
                         "Check the time, or describe it in other words.".replace("  ", " "))
    thumb = _clock(plan.thumbnail_time) - offset
    return new_item(kind, "clip", cuts, title=plan.title, hook=plan.hook_text, about=plan.about,
                    description=plan.description, hashtags=plan.hashtags, tags=plan.tags,
                    thumbnail_text=plan.thumbnail_text, music=plan.has_copyrighted_music, prompt=request, exact=True,
                    thumb_at=thumb)


# ---------------------------------------------------------------- "change this in the video"

class EditPlan(BaseModel):
    needs_video: bool
    cannot_do: str
    scenes: list[Scene]
    title: str
    hook_text: str
    about: str
    description: str
    hashtags: list[str]
    thumbnail_text: str
    brightness: str


def scene_table(item: dict, offset: float) -> str:
    """Each scene with its time in the finished video AND in the stream, so 'the first 10 seconds' is clear."""
    t, rows = teaser_len(item), []
    if t:
        rows.append(f"(opening teaser) | video 0:00-{hms(t)} | made automatically, not a scene")
    for i, c in enumerate(item["cuts"], 1):
        d = (c["end"] - c["start"]) / (c.get("speed") or 1)
        rows.append(f"{i} | video {hms(t)}-{hms(t + d)} | stream {hms(c['start'] + offset)}-{hms(c['end'] + offset)} | "
                    f"exact stream seconds {c['start'] + offset:.1f}-{c['end'] + offset:.1f} | speed {c.get('speed', 1)} | "
                    f"{c['label']}")
        t += d
    return "\n".join(rows)


def teaser_len(item: dict) -> float:
    return (item["teaser"][1] - item["teaser"][0]) if item["kind"] == "long" and item.get("teaser") else 0.0


def plan_edit(judge, item: dict, request: str, src: Path, total: float, offset: float, channel: str) -> dict:
    """Your words -> a changed draft. Returns {draft, summary, cannot_do}; nothing is rendered here."""
    d = draft(item)
    ctx = dict(channel=channel, kind="vertical YouTube Short" if item["kind"] == "short" else "horizontal YouTube video",
               request=request, table=scene_table(item, offset), from_ts=hms(offset), to_ts=hms(offset + total),
               texts=json.dumps({k: d[k] for k in ("title", "hook", "about", "description", "hashtags",
                                                   "thumbnail_text", "brightness")}, ensure_ascii=False, indent=1))
    plan: EditPlan = judge.ask([_template("edit_prompt.md", **ctx, watch=(
        "You have NOT seen the video. If you must see or hear it to do this well (for example 'start when he gets out "
        "of the car', 'cut the boring part', 'add what happens next'), set needs_video to true and leave the rest as "
        "it is. If the change is only about times the streamer gave, whole scenes in the table, text or brightness, do "
        "it now with needs_video false."))], EditPlan, temperature=0.2)
    # a new start or end point, but you gave no time: the AI can't know it without watching, so never let it guess
    edges = [c[k] for c in item["cuts"] for k in ("start", "end")]
    guessed = not re.search(r"\d", request) and any(min(abs(e - c[k]) for e in edges) > 0.55
                                                    for c in _to_cuts(plan.scenes, offset, total) for k in ("start", "end"))
    if plan.needs_video or guessed:
        print("    this needs a look at the video: the AI is watching it...", flush=True)
        ws = [(c["start"] - 45, c["end"] + 60) for c in item["cuts"]]
        for m in re.findall(r"\b\d{1,2}(?::\d{2}){1,2}\b", request):       # times you mention in the request
            t = _clock(m) - offset
            if 0 <= t <= total:
                ws.append((t - 45, t + 75))
        windows = merge_windows(ws, total)
        with tempfile.TemporaryDirectory() as tmp:
            clip = ai_clip(src, windows, offset, Path(tmp) / "ai.mp4")
            plan = _watch(judge, clip, _template("edit_prompt.md", **ctx, watch=(
                "You are watching the raw stream around this video. It also shows some stream BEFORE and AFTER the "
                "scenes, so you can extend them. The yellow clock in the top-left corner is the stream time: read cut "
                "times from it. Set needs_video to false.")), EditPlan)
    new = _to_cuts(plan.scenes, offset, total)
    if not new:
        return {"draft": None, "summary": "", "cannot_do": plan.cannot_do or "That change would leave nothing in the video."}
    # the AI answers in whole-ish seconds: an edge it did not mean to move keeps its exact old value
    for c in new:
        for k in ("start", "end"):
            near = min(edges, key=lambda e: abs(e - c[k]))
            if abs(near - c[k]) <= 0.55:
                c[k] = near
        old = next((o for o in item["cuts"] if o["start"] < c["end"] and o["end"] > c["start"]), {})
        for k in ("bridge", "about"):
            if old.get(k):
                c[k] = old[k]
    new = clean_cuts(new, total)
    bright = plan.brightness if plan.brightness in BRIGHTNESS else d["brightness"]
    d.update(title=plan.title or d["title"], hook=plan.hook_text, about=plan.about or d["about"],
             description=plan.description or d["description"], hashtags=plan.hashtags or d["hashtags"],
             thumbnail_text=plan.thumbnail_text or d["thumbnail_text"], brightness=bright)
    span = lambda cuts: [(c["start"], c["end"], c.get("speed", 1)) for c in joined(cuts)]
    if span(new) != span(item["cuts"]):
        d["exact"] = True                           # from now on: exactly these times, no automatic polishing
    d["cuts"] = new
    return {"draft": d, "summary": what_changed(draft(item), d, offset), "cannot_do": plan.cannot_do}


def what_changed(old: dict, new: dict, offset: float) -> str:
    """Written from the real difference, not by the AI (it once said it added music, which it can't do)."""
    out = []
    a, b = joined(old["cuts"]), joined(new["cuts"])
    if [(c["start"], c["end"], c["speed"]) for c in a] != [(c["start"], c["end"], c["speed"]) for c in b]:
        times = ", then ".join(f"{hms(c['start'] + offset)} to {hms(c['end'] + offset)}"
                               + (" in slow motion" if c["speed"] < 1 else " sped up" if c["speed"] > 1 else "") for c in b[:6])
        out.append(f"The video now shows {times}{' and more' if len(b) > 6 else ''}. "
                   f"Length: {hms(length(b))} (it was {hms(length(a))}).")
    if old["brightness"] != new["brightness"]:
        out.append(f"Brightness: {new['brightness'].replace('_', ' ')}.")
    names = {"title": "title", "hook": "red text", "about": "", "description": "description", "hashtags": "hashtags",
             "thumbnail_text": "thumbnail text"}
    texts = [n for k, n in names.items() if n and old[k] != new[k]]
    if texts:
        out.append(f"New {' and '.join(texts)}.")
    if not out and [c["label"] for c in old["cuts"]] != [c["label"] for c in new["cuts"]]:
        out.append("New scene names.")
    return " ".join(out)


# ---------------------------------------------------------------- one clean source file for a Short

def prepare_source(src: Path, item: dict, tmp: Path) -> tuple[Path, float, float]:
    """(file, start, length) for the Short renderer. Several scenes / speed / brightness are joined into one file."""
    cuts, look = joined(item["cuts"]), BRIGHTNESS.get(item.get("brightness") or "normal", "")
    if len(cuts) == 1 and not look and cuts[0].get("speed", 1) == 1:
        return src, cuts[0]["start"], cuts[0]["end"] - cuts[0]["start"]
    inputs, fc = [], ""
    for i, c in enumerate(cuts):
        sp, d = c.get("speed", 1), c["end"] - c["start"]
        inputs += ["-ss", f"{c['start']:.2f}", "-t", f"{d:.2f}", "-i", str(src)]
        fc += (f"[{i}:v]setpts=(PTS-STARTPTS)/{sp}," + (look + "," if look else "")
               + "scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
               f"setsar=1,fps=30,format=yuv420p[v{i}];"
               f"[{i}:a]asetpts=PTS-STARTPTS,{atempo(sp)}aresample=48000,aformat=channel_layouts=stereo[a{i}];")
    n = len(cuts)
    fc += "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
    dst = tmp / "joined.mp4"
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", fc,
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
         "-c:a", "aac", "-b:a", "192k", str(dst)])
    return dst, 0.0, length(cuts)


def atempo(speed: float) -> str:
    """ffmpeg's atempo only goes down to 0.5, so very slow motion needs it twice."""
    if speed == 1:
        return ""
    return f"atempo=0.5,atempo={speed / 0.5:.3f}," if speed < 0.5 else f"atempo={speed:.3f},"
