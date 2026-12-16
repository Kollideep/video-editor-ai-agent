"""YOU choose what to make: exact clip times, or a plain-English request.

Exact times (your cut is kept; the AI only writes title/hook/description):
  make_custom.bat --url "<link>" --clips 12:30-13:10 45:00-45:40
  make_custom.bat --video stream.mp4 --clips 1:02:05-1:03:00 --type long --title "Best Police Chases | GTA 6"

A request (the AI finds the matching moments):
  make_custom.bat --url "<link>" --prompt "make shorts of every police chase"
  make_custom.bat --url "<link>" --prompt "5 minute video of only the funny fails" --type long
  make_custom.bat --url "<link>" --prompt "the alligator moment around 23 minutes"

--type short (default) = 9:16 Shorts, one per clip/moment;  --type long = one 16:9 video of all of them.
"""
import argparse
import datetime as dt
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


def long_plan_from_clips(judged: list[dict], title: str | None) -> dict:
    best = max(judged, key=lambda d: d["verdict"]["score"])
    segs = [{"moment_id": i, "start": d["clip_start_sec"], "end": d["clip_end_sec"],
             "chapter": d["verdict"]["title"].split("#")[0].strip(" -|") or f"Part {i}"}
            for i, d in enumerate(judged, 1)]
    bv = best["verdict"]
    return {"title": title or bv["title"].split("#")[0].strip() + " | GTA 6",
            "description": " ".join(d["verdict"]["what_happens"] for d in judged[:3])
                           + "\nSubscribe for more GTA 6 madness!",
            "tags": ["gta 6", "gta 6 hindi", "gta 6 funny moments", "gta 6 gameplay", "gta vi", "gta 6 hinglish"],
            "thumbnail_text": bv["hook_text"], "thumbnail_time_sec": best["peak_sec"],
            "teaser_start_sec": best["clip_start_sec"],
            "teaser_end_sec": min(best["clip_end_sec"], best["clip_start_sec"] + 10),
            "segments": segs, "content_sec": sum(s["end"] - s["start"] for s in segs)}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Make Shorts / a video from clips YOU choose.")
    ap.add_argument("--video", type=Path)
    ap.add_argument("--url")
    ap.add_argument("--clips", nargs="+", help="exact times, e.g. 12:30-13:10 1:02:05-1:03:00")
    ap.add_argument("--prompt", help="plain-English request, e.g. 'shorts of every police chase'")
    ap.add_argument("--type", choices=["short", "long"], default="short")
    ap.add_argument("--title", help="your own title (otherwise the AI writes one)")
    ap.add_argument("--no-subs", action="store_true")
    args = ap.parse_args()
    if not args.clips and not args.prompt:
        ap.error("give --clips and/or --prompt")
    load_dotenv(ROOT / ".env")
    cfg = load_config()
    subs = cfg["subtitles"]["enabled"] and not args.no_subs
    t_start = time.time()

    src = pl.Sources(args.video, args.url)
    stream_out = pl.stream_dir(src.name)
    out = stream_out / "custom" / f"{dt.datetime.now():%Y%m%d_%H%M}_{args.type}"
    out.mkdir(parents=True, exist_ok=True)

    if args.clips:
        windows = [(*pl.parse_clip(c), args.prompt or "") for c in args.clips]
        print(f"==> AI writing titles for your {len(windows)} clip(s)", flush=True)
        judged = pl.judge_windows(windows, src.ai_source(), out, cfg, exact=True)
        if args.title and args.type == "short":
            for d in judged:
                d["verdict"]["title"] = args.title
    else:
        print("==> AI watching the stream (saved, done once per stream)", flush=True)
        stream_out.mkdir(parents=True, exist_ok=True)
        moments = watch_stream(src.hd_path, stream_out, cfg, proxy=src.proxy)
        if args.type == "long":
            print("==> AI editor planning the video from your request", flush=True)
            judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)
            plans = lf.make_plan(judge, moments, duration(src.ai_source()), cfg["channel"]["description"],
                                 request=args.prompt)
            if not plans:
                sys.exit("The AI found nothing matching your request.")
            plan = plans[0]
            if args.title:
                plan["title"] = args.title
            (out / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
            build_video(1, plan, src.hd(), out, cfg, subs)
            print(f"\nDONE in {(time.time() - t_start) / 60:.0f} min -> {out / 'long_video_1'}")
            return
        sel = pl.select_moments(args.prompt, moments, cfg)
        if not sel:
            sys.exit("The AI found nothing matching your request.")
        print(f"==> {len(sel)} matching moment(s); judging the exact cuts", flush=True)
        windows = [(max(0, s.start_sec - 3), s.end_sec + 3, args.prompt) for s in sel]
        judged = pl.judge_windows(windows, src.ai_source(), out, cfg)

    (out / "clips.json").write_text(json.dumps(judged, indent=2, ensure_ascii=False), encoding="utf-8")
    hd = src.hd()
    if args.type == "short":
        for i, d in enumerate(judged, 1):
            build_short(i, d, hd, out / "shorts", cfg, subs)
        print(f"\nDONE in {(time.time() - t_start) / 60:.0f} min -> {out / 'shorts'}")
    else:
        plan = long_plan_from_clips(judged, args.title)
        build_video(1, plan, hd, out, cfg, subs)
        print(f"\nDONE in {(time.time() - t_start) / 60:.0f} min -> {out / 'long_video_1'}")


if __name__ == "__main__":
    main()
