"""ONE command: stream in -> best Shorts + long best-moments video out.

  process_stream.bat --video "D:\\OBS\\stream.mp4"          (fastest: no download)
  process_stream.bat --url "https://www.youtube.com/live/XXXX"
  options: --shorts 3   --no-long   --no-shorts   --replan   --no-subs

The AI watches the stream ONCE (3 parts at a time); Shorts and the long video both come from that.
With a YouTube link, a small 360p copy is downloaded first so the AI can start right away,
while the HD video downloads in the background.
"""
import argparse
import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from make_long import build_video
from make_shorts import build_short
from shorts import longform as lf
from shorts import pipeline as pl
from shorts.config import ROOT, load_config
from shorts.ffmpeg import duration
from shorts.judge import GeminiJudge
from shorts.watch import watch_stream


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Stream -> Shorts + long video, in one go.")
    ap.add_argument("--video", type=Path, help="local recording (OBS file) - fastest")
    ap.add_argument("--url", help="YouTube stream link")
    ap.add_argument("--shorts", type=int, help="how many Shorts (default from config.toml)")
    ap.add_argument("--no-shorts", action="store_true")
    ap.add_argument("--no-long", action="store_true")
    ap.add_argument("--replan", action="store_true", help="ask the AI again for picks/plan (uses saved watch results)")
    ap.add_argument("--no-subs", action="store_true")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    cfg = load_config()
    subs = cfg["subtitles"]["enabled"] and not args.no_subs
    n_shorts = args.shorts or cfg["highlights"]["final_picks"]
    t_start = time.time()

    src = pl.Sources(args.video, args.url)
    out = pl.stream_dir(src.name)
    out.mkdir(parents=True, exist_ok=True)

    # 1. AI watches the whole stream (saved: never done twice for the same stream)
    t0 = time.time()
    print("==> AI watching the stream", flush=True)
    moments = watch_stream(src.hd_path, out, cfg, proxy=src.proxy)
    print(f"    {len(moments)} moments ({time.time() - t0:.0f}s)", flush=True)
    if not moments:
        sys.exit("The AI found nothing worth clipping in this stream.")

    # 2. Shorts picks (judged closely, 3 at a time) - uses the small copy, no need to wait for HD
    shorts_file = out / "shorts_picks.json"
    rep = None
    if not args.no_shorts:
        if shorts_file.exists() and not args.replan:
            rep = json.loads(shorts_file.read_text(encoding="utf-8"))
        else:
            t0 = time.time()
            print(f"==> Picking the best {n_shorts} Shorts", flush=True)
            rep = pl.shorts_from_moments(moments, src.ai_source(), out, cfg, n_shorts)
            pl.save_picks(rep, src.ai_source(), shorts_file)
            print(f"    done ({time.time() - t0:.0f}s)", flush=True)

    # 3. Long video plan
    plans = []
    if not args.no_long:
        plan_file = out / "long_plan.json"
        if plan_file.exists() and not args.replan:
            plans = json.loads(plan_file.read_text(encoding="utf-8"))
        else:
            print("==> AI editor planning the long video", flush=True)
            judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)
            plans = lf.make_plan(judge, moments, duration(src.ai_source()), cfg["channel"]["description"])
            plan_file.write_text(json.dumps(plans, indent=2, ensure_ascii=False), encoding="utf-8")
        for i, p in enumerate(plans, 1):
            print(f"    video {i}: {p['title']}  ({p['content_sec'] / 60:.1f} min, {len(p['segments'])} chapters)")

    # 4. Render (needs the HD video)
    hd = src.hd()
    if rep:
        for i, p in enumerate(rep["picks"], 1):
            build_short(i, p, hd, out / "shorts", cfg, subs)
    for i, p in enumerate(plans, 1):
        build_video(i, p, hd, out, cfg, subs)

    print(f"\nALL DONE in {(time.time() - t_start) / 60:.0f} min. Everything is in:\n  {out}")
    if rep:
        print(f"  Shorts: {out / 'shorts'}")
    for i in range(1, len(plans) + 1):
        print(f"  Long video: {out / f'long_video_{i}'}")


if __name__ == "__main__":
    main()
