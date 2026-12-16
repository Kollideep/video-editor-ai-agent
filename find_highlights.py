"""Step 1: find the best Short-worthy moments in a live stream.

Examples:
  python find_highlights.py --video "D:\\OBS\\stream.mp4" --url "https://youtube.com/live/XXXX"
  python find_highlights.py --url "https://youtube.com/live/XXXX"          (downloads the video too)
  python find_highlights.py --video stream.mp4 --no-ai                     (signals only, no Gemini)
"""
import argparse
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from shorts import signals, youtube
from shorts.candidates import find_candidates
from shorts.config import ROOT, load_config
from shorts.ffmpeg import duration, make_preview

SIGNAL_TEXT = {
    "loudness": "the streamer got much louder than usual",
    "burst": "a sudden loud spike (scream / crash / explosion)",
    "motion": "fast on-screen action",
    "chat": "live chat suddenly exploded",
}


def hms(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def step(msg: str):
    print(f"\n==> {msg}", flush=True)
    return time.time()


def done(t0: float):
    print(f"    done in {time.time() - t0:.0f}s", flush=True)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Find the best Shorts moments in a live stream.")
    ap.add_argument("--video", type=Path, help="local stream recording (best quality: your OBS file)")
    ap.add_argument("--url", help="YouTube stream link (for chat replay; downloads the video if --video is not given)")
    ap.add_argument("--chat-file", type=Path, help="already downloaded *.live_chat.json")
    ap.add_argument("--no-ai", action="store_true", help="only find candidates, skip the Gemini judge")
    ap.add_argument("--top", type=int, help="how many Shorts to pick (default from config.toml)")
    ap.add_argument("--candidates", type=int, help="how many moments to send to the AI judge")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    cfg = load_config()
    hl = cfg["highlights"]
    if args.top:
        hl["final_picks"] = args.top
    if args.candidates:
        hl["candidates"] = args.candidates
    if not args.video and not args.url:
        ap.error("give --video and/or --url")

    work = ROOT / "work"
    video = args.video
    if video is None:
        t0 = step("Downloading stream video from YouTube (can take a while for long streams)")
        video = youtube.download_video(args.url, work)
        done(t0)
    video = video.resolve()
    if not video.exists():
        sys.exit(f"Video not found: {video}")

    msgs = []
    chat_file = args.chat_file
    if chat_file is None and args.url:
        t0 = step("Downloading live chat replay")
        try:
            chat_file = youtube.download_chat(args.url, work)
        except Exception as e:  # a stream without chat replay is fine
            print(f"    could not get chat ({e}); continuing without it")
        done(t0)
    if chat_file:
        msgs = youtube.parse_chat(chat_file)
        print(f"    {len(msgs)} chat messages")

    dur = duration(video)
    n = int(dur)
    print(f"\nStream: {video.name}  ({hms(dur)})")

    t0 = step("Measuring audio (screams, shouting, explosions)")
    loud, burst = signals.audio_levels(video, n)
    done(t0)
    t0 = step("Measuring on-screen action")
    try:
        motion = signals.motion(video, n)
    except Exception as e:
        print(f"    skipped motion ({e})")
        motion = None
    done(t0)
    chat = youtube.chat_activity(msgs, n, cfg["chat"]["delay_sec"]) if msgs else None

    series = {"loudness": loud, "burst": burst, "motion": motion, "chat": chat}
    cands, _ = find_candidates(series, hl["weights"], dur, hl)
    if not cands:
        sys.exit("No exciting moments found. Is the video silent?")

    slug = re.sub(r"[^\w-]+", "_", video.stem)[:40]
    out = ROOT / "output" / f"{dt.date.today():%Y-%m-%d}_{slug}"
    t0 = step(f"Cutting {len(cands)} candidate previews -> {out / 'candidates'}")
    for c in cands:
        c.preview = out / "candidates" / f"cand_{c.rank:02d}_{hms(c.peak_sec).replace(':', '-')}.mp4"
        if not c.preview.exists():   # reuse previews from an earlier run of the same stream
            make_preview(video, c.start_sec, c.end_sec - c.start_sec, c.preview)
    done(t0)

    report = {"source_video": str(video), "duration_sec": dur, "created": dt.datetime.now().isoformat(timespec="seconds"),
              "candidates": [], "picks": []}
    for c in cands:
        d = c.to_dict()
        d["preview"] = str(c.preview)
        report["candidates"].append(d)

    if not args.no_ai:
        from shorts.judge import GeminiJudge
        judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], hl["min_clip_sec"], hl["max_clip_sec"])
        t0 = step(f"AI judge watching {len(cands)} moments (free tier, ~{cfg['ai']['seconds_between_calls']}s pause each)")
        for c, d in zip(cands, report["candidates"]):
            top = sorted(c.breakdown.items(), key=lambda kv: -kv[1])[:2]
            why = ", ".join(SIGNAL_TEXT[k] for k, v in top if v > 0.5) or "it stood out from the rest of the stream"
            near = youtube.chat_near(msgs, c.start_sec + cfg["chat"]["delay_sec"], c.end_sec + cfg["chat"]["delay_sec"])
            try:
                v = judge.judge(c.preview, c.end_sec - c.start_sec, why, near)
            except Exception as e:
                print(f"   #{c.rank} {hms(c.peak_sec)}  judge failed: {e}")
                continue
            d["verdict"] = v.model_dump()
            d["clip_start_sec"] = round(c.start_sec + v.best_start_sec, 2)
            d["clip_end_sec"] = round(c.start_sec + v.best_end_sec, 2)
            print(f"   #{c.rank} {hms(c.peak_sec)}  score {v.score}/10  {v.category:7s} {v.what_happens[:70]}")
        done(t0)

        judged = [d for d in report["candidates"] if "verdict" in d]
        judged.sort(key=lambda d: (d["verdict"]["score"], not d["verdict"]["has_copyrighted_music"],
                                   d["signal_score"]), reverse=True)
        report["picks"] = judged[: hl["final_picks"]]
        report["runner_ups"] = judged[hl["final_picks"]:]

    out.mkdir(parents=True, exist_ok=True)
    (out / "highlights.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "highlights.md").write_text(render_md(report, video), encoding="utf-8")
    print(f"\nSaved: {out / 'highlights.md'}")


def render_md(r: dict, video: Path) -> str:
    lines = [f"# Highlights: {video.name}", ""]
    if not r["picks"]:
        lines += ["AI judge not run (--no-ai). Candidates by signal strength:", ""]
        for c in r["candidates"]:
            lines.append(f"- #{c['rank']} peak {hms(c['peak_sec'])}  ({hms(c['start_sec'])}-{hms(c['end_sec'])})  "
                         f"score {c['signal_score']}  {c['breakdown']}  -> {Path(c['preview']).name}")
        return "\n".join(lines) + "\n"

    def block(i, c):
        v = c["verdict"]
        warn = "  ⚠️ COPYRIGHTED MUSIC - may get blocked" if v["has_copyrighted_music"] else ""
        return [f"## {i}. {v['title']}  ({v['score']}/10){warn}",
                f"- **Clip:** {hms(c['clip_start_sec'])} -> {hms(c['clip_end_sec'])} "
                f"({c['clip_end_sec'] - c['clip_start_sec']:.0f}s)   preview: `{Path(c['preview']).name}`",
                f"- **What happens:** {v['what_happens']}",
                f"- **Why it works:** {v['why_it_works']}",
                f"- **Hook text:** {v['hook_text']}",
                f"- **Description:** {v['description']}",
                f"- **Hashtags:** {' '.join(v['hashtags'])}", ""]

    lines += ["# Top picks", ""]
    for i, c in enumerate(r["picks"], 1):
        lines += block(i, c)
    if r.get("runner_ups"):
        lines += ["# Runner-ups", ""]
        for i, c in enumerate(r["runner_ups"], len(r["picks"]) + 1):
            lines += block(i, c)
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
