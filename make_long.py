"""Long "best moments" videos (16:9, ~8-12 min) from a live stream.

Examples:
  python make_long.py --video "D:\\OBS\\stream.mp4"
  python make_long.py --url "https://www.youtube.com/live/XXXX"
  python make_long.py --video work\\a5_VWawpOkY.mp4 --replan      (ask the AI editor for a new plan)
"""
import argparse
import datetime as dt
import json
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import load_dotenv

from shorts import boundaries
from shorts import longform as lf
from shorts import subtitles, youtube
from shorts.config import ROOT, load_config
from shorts.ffmpeg import duration
from shorts.judge import GeminiJudge
from shorts.render import _photo_path
from shorts.subtitles import Word
from shorts.watch import watch_stream


def stream_dir(video: Path) -> Path:
    slug = re.sub(r"[^\w-]+", "_", video.stem)[:40]
    existing = sorted((ROOT / "output").glob(f"*_{slug}"))
    return existing[-1] if existing else ROOT / "output" / f"{dt.date.today():%Y-%m-%d}_{slug}"


def add_short_moments(moments: list[dict], out: Path) -> list[dict]:
    """Also use moments the Shorts judge (find_highlights) scored 6+, if they're not already in the list."""
    hl = out / "highlights.json"
    if not hl.exists():
        return moments
    extra = []
    for c in json.loads(hl.read_text(encoding="utf-8")).get("candidates", []):
        v = c.get("verdict")
        if not v or v["score"] < 6:
            continue
        a, b = c["start_sec"], c["end_sec"]          # the full preview window: gives the editor room to trim
        if any(a < m["end_sec"] and m["start_sec"] < b for m in moments):
            continue
        extra.append({"start": "", "end": "", "score": v["score"], "type": v["category"], "title": v["title"],
                      "what_happens": v["what_happens"], "short_worthy": True,
                      "copyrighted_music": v["has_copyrighted_music"], "start_sec": a, "end_sec": b})
    if extra:
        print(f"    + {len(extra)} extra moments from the Shorts judge", flush=True)
    merged = sorted(moments + extra, key=lambda m: m["start_sec"])
    for i, m in enumerate(merged, 1):
        m["id"] = i
    return merged


def exact_part(src: Path, a: float, b: float, cfg: dict, subs: bool):
    """Same answer as boundaries.prepare_part, but the times stay exactly as given."""
    words = []
    if subs:
        with tempfile.TemporaryDirectory() as tmp:
            audio = subtitles.extract_audio(src, a, b - a, Path(tmp) / "a.wav")
            found = subtitles.transcribe(audio, cfg["subtitles"]["whisper_model"])
            if found:
                words = subtitles.to_words(found, subtitles.romanize(
                    audio, found, [cfg["ai"]["model"], *cfg["ai"].get("fallback_models", [])]))
    return a, b, words, ""


def build_video(n: int, plan: dict, src: Path, out: Path, cfg: dict, subs: bool) -> list[str]:
    """Renders the video, thumbnail and upload_info.txt. Returns the chapter lines for the description."""
    folder = out / f"long_video_{n}"
    work = folder / "_parts"
    work.mkdir(parents=True, exist_ok=True)
    photo = _photo_path(cfg["outro"])
    exact = bool(plan.get("exact"))         # scenes you chose yourself: no merging, no automatic start/end changes
    segs = plan["segments"] = (lf.exact_segments if exact else lf.finalize_segments)(plan["segments"])
    look = plan.get("look", "")             # extra ffmpeg colour filter (brighter / darker)
    n_chapters = max((s.get("num", i + 1) for i, s in enumerate(segs)), default=0)
    total_content = sum(s["end"] - s["start"] for s in segs)
    print(f"\n==> Video {n}: {plan['title']}\n    {len(segs)} chapters, {total_content / 60:.1f} min of content", flush=True)

    # where to show the subscribe reminder: the chapter running at ~30% of the video
    remind_at, acc = 0.3 * total_content, 0.0
    remind_seg = 0
    for i, s in enumerate(segs):
        if acc + (s["end"] - s["start"]) > remind_at:
            remind_seg = i
            break
        acc += s["end"] - s["start"]

    # the AI checks every chapter's first and last spoken line (no "ek minute hold karo" endings)
    try:
        editor = None if exact else GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)
    except (Exception, SystemExit):
        editor = None

    parts: list[Path] = []
    jobs = [("teaser", plan["teaser_start_sec"], plan["teaser_end_sec"], None)] +            [(f"ch{i + 1:02d}", s["start"], s["end"], i) for i, s in enumerate(segs)]

    def one(job):
        name, a, b, idx = job
        dst = work / f"{name}.mp4"
        if dst.exists():            # resume: parts already rendered are reused
            return
        t0 = time.time()
        # clean start + ending (never mid-sentence, no filler lines) and captions locked to the real speech
        about = "teaser" if idx is None else segs[idx]["chapter"]
        speed = 1.0 if idx is None else segs[idx].get("speed") or 1.0
        a2, b2, words, note = exact_part(src, a, b, cfg, subs and speed == 1) if exact else boundaries.prepare_part(
            src, a, b, cfg, judge=None if idx is None else editor, about=about, subs=subs,
            min_len=5 if idx is None else 12,
            lo=0.0 if not idx else segs[idx - 1]["end"],
            hi=(1e9 if idx is None or idx + 1 >= len(segs) else segs[idx + 1]["start"]) if idx is None
            or not segs[idx].get("hard_end") else segs[idx]["end"])   # hard_end: never go past the planned end
        if not subs:
            words = []
        if subs:
            cap_dir = folder / "captions"        # every caption word with its time, to check / correct them
            cap_dir.mkdir(exist_ok=True)
            (cap_dir / f"{name}.txt").write_text(
                "".join(f"{w.start:7.2f}-{w.end:7.2f}  {w.text}\n" for w in words), encoding="utf-8")
        print(f"    {name}: start {lf.hms(a)}->{a2:.1f}s ({a2 - a:+.1f}), end {lf.hms(b)}->{b2:.1f}s ({b2 - b:+.1f})"
              + (f"  [{note}]" if note else ""), flush=True)
        if words:                       # so the start / ending can be checked from the log
            print(f"      starts: \"{' '.join(w.text for w in words[:7])}\"  |  ends: \"{' '.join(w.text for w in words[-7:])}\""
                  f"  (last word {b2 - a2 - words[-1].end:.1f}s before the cut)", flush=True)
        a, length = a2, (b2 - a2) / speed
        flash = True
        if idx is None:
            extra = [lf._d(3, 0, length, "Tag", r"{\pos(50,50)\fad(200,0)}COMING UP...")]
        else:
            seg = segs[idx]
            extra = [] if seg.get("cont") else lf.chapter_card(seg.get("num", idx + 1), n_chapters, seg["chapter"])
            if idx > 0 and seg["jump"]:          # new scene: tell the viewer what changed, so it isn't random
                extra += lf.bridge_card(seg.get("bridge", ""), seg.get("gap_sec", 0))
            flash = seg["jump"]                  # same scene: plain cut, no flash/whoosh breaking the flow
            if idx == remind_seg and length > 12:
                extra += lf.subscribe_reminder(min(6.0, length - 6))
        tmp = dst.with_suffix(".tmp.mp4")
        lf.render_clip(src, a, length, lf.clip_ass(words, length, extra), tmp, flash=flash, look=look, speed=speed)
        tmp.replace(dst)
        print(f"    {name}: {length:.0f}s, {len(words)} caption words, rendered in {time.time() - t0:.0f}s", flush=True)

    # two parts at a time: while one is being transcribed (CPU), the other is encoded (Quick Sync)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(one, jobs))
    parts = [work / f"{name}.mp4" for name, *_ in jobs]

    end = work / "endscreen.mp4"
    if not end.exists():
        lf.render_end_screen(src, segs[-1]["end"] - 0.5, cfg["outro"], photo, end)
    parts.append(end)

    video = folder / "video.mp4"
    lf.concat(parts, video)
    lf.render_thumbnail(src, plan["thumbnail_time_sec"], plan["thumbnail_text"], photo, folder / "thumbnail.jpg")

    # chapters for the description (YouTube needs 0:00 first, 3+ chapters, each 10s+)
    durs = lf.part_durations(parts)
    t, lines = 0.0, []
    for (name, *_), dur in zip(jobs, durs):
        seg = {"chapter": "Coming up"} if name == "teaser" else segs[int(name[2:]) - 1]
        if not seg.get("cont"):
            lines.append(f"{lf.hms(t)} {seg['chapter']}")
        t += dur
    lines.append(f"{lf.hms(t)} Thanks for watching")
    tags = ", ".join(plan["tags"])
    (folder / "upload_info.txt").write_text(
        f"TITLE:\n{plan['title']}\n\nDESCRIPTION:\n{plan['description']}\n\nChapters:\n" + "\n".join(lines)
        + "\n\n#GTA6 #GTA6Hindi #Gaming\n\n"
        f"TAGS (paste in YouTube Studio > Tags):\n{tags}\n\n"
        "END SCREEN (optional): in YouTube Studio add a 'Subscribe' element on the channel photo.\n",
        encoding="utf-8")
    print(f"    done: {video}  ({duration(video) / 60:.1f} min)", flush=True)
    shutil.rmtree(work, ignore_errors=True)
    return lines


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Make long best-moments videos from a stream.")
    ap.add_argument("--video", type=Path)
    ap.add_argument("--url")
    ap.add_argument("--replan", action="store_true", help="ignore the saved plan and ask the AI editor again")
    ap.add_argument("--no-subs", action="store_true")
    ap.add_argument("--only", type=int, help="make only video 1 or 2 from the plan")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    cfg = load_config()

    video = args.video
    if video is None:
        if not args.url:
            ap.error("give --video or --url")
        print("==> Downloading stream")
        video = youtube.download_video(args.url, ROOT / "work")
    video = video.resolve()
    out = stream_dir(video)
    out.mkdir(parents=True, exist_ok=True)

    print("==> AI watching the whole stream (saved, done once per stream)", flush=True)
    moments = add_short_moments(watch_stream(video, out, cfg), out)
    print(f"    {len(moments)} moments found", flush=True)

    plan_file = out / "long_plan.json"
    if plan_file.exists() and not args.replan:
        plans = json.loads(plan_file.read_text(encoding="utf-8"))
    else:
        print("==> AI editor planning the video(s)", flush=True)
        judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)
        plans = lf.make_plan(judge, moments, duration(video), cfg["channel"]["description"])
        plan_file.write_text(json.dumps(plans, indent=2, ensure_ascii=False), encoding="utf-8")
    if not plans:
        sys.exit("The AI editor found nothing good enough for a long video in this stream.")
    for i, p in enumerate(plans, 1):
        print(f"    video {i}: {p['title']}  ({p['content_sec'] / 60:.1f} min, {len(p['segments'])} chapters)")

    for i, p in enumerate(plans, 1):
        if args.only and i != args.only:
            continue
        build_video(i, p, video, out, cfg, subs=cfg["subtitles"]["enabled"] and not args.no_subs)
    print(f"\nDone. Long videos are in: {out}")


if __name__ == "__main__":
    main()
