"""Step 2: turn the picks from step 1 into finished 9:16 Shorts.

Examples:
  python make_shorts.py                       (newest highlights.json, all top picks)
  python make_shorts.py --only 1              (just pick #1)
  python make_shorts.py --highlights output\\2026-12-08_xxx\\highlights.json
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

from shorts import subtitles
from shorts.config import ROOT, load_config
from shorts.render import cover, render_short


def newest_highlights() -> Path:
    files = sorted((ROOT / "output").glob("*/highlights.json"), key=lambda p: p.stat().st_mtime)
    if not files:
        sys.exit("No highlights.json found. Run find_highlights first.")
    return files[-1]


def slug(text: str) -> str:
    text = re.sub(r"#\w+", "", text)
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()[:40] or "short"


def build_short(num: int, p: dict, src: Path, out_root: Path, cfg: dict, use_subs: bool = True) -> Path:
    """One finished Short (video, cover, upload info) from a pick: verdict + clip_start_sec/clip_end_sec."""
    v = p["verdict"]
    start, end = p["clip_start_sec"], p["clip_end_sec"]
    length = end - start
    folder = out_root / f"{num}_{slug(v['title'])}"
    folder.mkdir(parents=True, exist_ok=True)
    print(f"\n==> Short {num}: {v['title']}  ({length:.0f}s)", flush=True)

    words = []
    if use_subs:
        t0 = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            audio = subtitles.extract_audio(src, start, length, Path(tmp) / "a.wav")
            segs = subtitles.transcribe(audio, cfg["subtitles"]["whisper_model"])
            if segs:
                lines = subtitles.romanize(audio, segs, [cfg["ai"]["model"], *cfg["ai"].get("fallback_models", [])])
                words = subtitles.to_words(segs, lines)
        print(f"    subtitles: {len(words)} words ({time.time() - t0:.0f}s)", flush=True)

    t0 = time.time()
    video = render_short(src, start, length, words, v["hook_text"], cfg["outro"], folder / "short.mp4")
    print(f"    rendered in {time.time() - t0:.0f}s -> {video}", flush=True)
    cover(video, min(max(p.get("peak_sec", start + 1) - start, 0.5), length - 0.5), folder / "cover.jpg")
    (folder / "subtitles.txt").write_text(" ".join(w.text for w in words), encoding="utf-8")

    warn = ("\n⚠️ WARNING: copyrighted music may be audible. YouTube may block or claim this Short.\n"
            if v["has_copyrighted_music"] else "")
    (folder / "upload_info.txt").write_text(
        f"TITLE:\n{v['title']}\n\nDESCRIPTION:\n{v['description']}\n\n{' '.join(v['hashtags'])}\n\n"
        f"HASHTAGS:\n{' '.join(v['hashtags'])}\n{warn}\n"
        f"---\nAI score: {v['score']}/10 ({v['category']})\nWhat happens: {v['what_happens']}\n"
        f"Source: {src.name} {start:.1f}s - {end:.1f}s\n", encoding="utf-8")
    return video


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Make 9:16 Shorts from highlights.json")
    ap.add_argument("--highlights", type=Path)
    ap.add_argument("--only", type=int, nargs="*", help="pick numbers to make, e.g. --only 1 3")
    ap.add_argument("--runner-up", type=int, nargs="*", default=[], help="also make these runner-ups (numbering as in highlights.md)")
    ap.add_argument("--no-subs", action="store_true")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = load_config()
    hfile = args.highlights or newest_highlights()
    rep = json.loads(hfile.read_text(encoding="utf-8"))
    src = Path(rep["source_video"])
    picks = rep["picks"]
    if not picks:
        sys.exit("highlights.json has no AI picks (was it run with --no-ai?)")

    jobs = [(i, p) for i, p in enumerate(picks, 1) if not args.only or i in args.only]
    for n in args.runner_up:
        idx = n - len(picks) - 1
        if 0 <= idx < len(rep.get("runner_ups", [])):
            jobs.append((n, rep["runner_ups"][idx]))

    out_root = hfile.parent / "shorts"
    use_subs = cfg["subtitles"]["enabled"] and not args.no_subs
    for num, p in jobs:
        build_short(num, p, src, out_root, cfg, use_subs)
    print(f"\nDone. Shorts are in: {out_root}")


if __name__ == "__main__":
    main()
