"""The AI watches the whole stream (in parts) and lists every good moment.

A small 360p copy of the stream is made first, so uploads are fast and the free tier lasts.
Results are saved to moments.json, so a stream is only watched once.
"""
import json
from concurrent.futures import ThreadPoolExecutor
import re
import time
from pathlib import Path

from pydantic import BaseModel

from .config import ROOT
from .ffmpeg import duration, find_tool, run
from .judge import GeminiJudge


class Moment(BaseModel):
    start: str
    end: str
    score: int
    type: str
    title: str
    what_happens: str
    short_worthy: bool
    copyrighted_music: bool


def _sec(ts: str) -> float:
    parts = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", ts)]
    sec = 0.0
    for p in parts[-3:]:
        sec = sec * 60 + p
    return sec


def _hms(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def make_proxy(video: Path, dst: Path) -> Path:
    if dst.exists() and dst.stat().st_size > 0:
        return dst
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".part.mp4")
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-hwaccel", "auto", "-i", str(video),
         "-vf", "fps=2,scale=-2:360", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
         "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(tmp)])
    tmp.replace(dst)
    return dst


def watch_stream(video: Path | None, out_dir: Path, cfg: dict, part_min: int = 10,
                 proxy: Path | None = None, workers: int = 3) -> list[dict]:
    """AI watches the stream in 10-minute parts, `workers` parts at the same time.

    Give `proxy` (a small copy, e.g. the 360p YouTube download) to skip making one from `video`.
    """
    cache = out_dir / "moments.json"
    if cache.exists():
        print(f"    using saved {cache.name}")
        return json.loads(cache.read_text(encoding="utf-8"))

    judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)   # reuse client + model fallback
    template = (ROOT / "prompts" / "watch_prompt.md").read_text(encoding="utf-8")
    if proxy is None:
        print("   making a small 360p copy for the AI (once per stream)...", flush=True)
        proxy = make_proxy(video, ROOT / "work" / f"{video.stem}_proxy.mp4")
    total = duration(proxy)
    n_parts = max(1, int(-(-total // (part_min * 60))))
    parts_dir = out_dir / "_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)

    def one(k: int) -> list[dict]:
        t0, t1 = k * part_min * 60, min(total, (k + 1) * part_min * 60)
        done_file = parts_dir / f"part_{k + 1:02d}_{part_min}m.json"     # finished parts are never redone
        if done_file.exists():
            found = [Moment.model_validate(x) for x in json.loads(done_file.read_text(encoding="utf-8"))]
        else:
            print(f"   part {k + 1}/{n_parts} ({_hms(t0)} - {_hms(t1)}): AI is watching it...", flush=True)
            part = parts_dir / f"part_{k + 1:02d}.mp4"
            run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", str(t0),
                 "-t", str(t1 - t0), "-i", str(proxy), "-c", "copy", str(part)])
            prompt = template.format(part=k + 1, parts=n_parts, from_ts=_hms(t0), to_ts=_hms(t1),
                                     channel=cfg["channel"]["description"])
            found = _ask(judge, part, prompt)
            done_file.write_text(json.dumps([m.model_dump() for m in found], ensure_ascii=False), encoding="utf-8")
            part.unlink(missing_ok=True)
        print(f"   part {k + 1}/{n_parts} ({_hms(t0)} - {_hms(t1)}): {len(found)} moments", flush=True)
        out = []
        for m in found:
            s, e = t0 + _sec(m.start), t0 + _sec(m.end)
            if e - s >= 8 and s < t1 + 5:
                out.append({**m.model_dump(), "start_sec": round(s, 1), "end_sec": round(min(e, total), 1)})
        return out

    print(f"   AI watching {n_parts} parts, {workers} at a time...", flush=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, range(n_parts)))
    moments = sorted((m for r in results for m in r), key=lambda m: m["start_sec"])
    for i, m in enumerate(moments, 1):
        m["id"] = i
    cache.write_text(json.dumps(moments, indent=2, ensure_ascii=False), encoding="utf-8")
    return moments


def _ask(judge: GeminiJudge, clip: Path, prompt: str, tries: int = 4, schema=list[Moment]):
    """Upload a clip and ask about it (by default: its moments). Network drops are retried (Wi-Fi can be flaky)."""
    for attempt in range(1, tries + 1):
        f = None
        try:
            f = judge._upload(clip)
            return judge.ask([f, prompt], schema, media_low=True, temperature=0.3)
        except (SystemExit, KeyboardInterrupt):
            raise
        except Exception as e:
            if attempt == tries:
                raise
            print(f"     network/server problem ({type(e).__name__}), retrying in {20 * attempt}s...", flush=True)
            time.sleep(20 * attempt)
        finally:
            if f is not None:
                try:
                    judge.client.files.delete(name=f.name)
                except Exception:
                    pass
