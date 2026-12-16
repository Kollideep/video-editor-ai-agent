"""Shared steps for process_stream.py (automatic) and make_custom.py (you choose the clips)."""
import json
import re
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel

from . import youtube
from .config import ROOT
from .ffmpeg import make_preview
from .judge import GeminiJudge, Verdict

WORK = ROOT / "work"
_bg = ThreadPoolExecutor(max_workers=1)      # background HD download


class Sources:
    """The HD video (for rendering) and a small 360p copy (for the AI)."""

    def __init__(self, video: Path | None, url: str | None, part: tuple[float, float | None] | None = None):
        """part=(start, end) in seconds: download only that part of the YouTube video."""
        if url and part and not video:
            print("==> Downloading only the part you chose (HD)...", flush=True)
            # no separate 360p download here: the two copies would start on different keyframes, so the AI's
            # times would be off in the HD file. The small copy is made from this file instead.
            video = youtube.download_part(url, WORK, *part)
            print(f"    downloaded {video.name}", flush=True)
        self._hd: Future | None = None
        self.hd_path: Path | None = video.resolve() if video else None
        self.proxy: Path | None = None
        if video:
            self.name = video.stem
            p = WORK / f"{video.stem}_proxy.mp4"
            self.proxy = p if p.exists() else None         # watch_stream makes it if missing
        elif url:
            vid = youtube.video_id(url)
            self.name = vid
            p = WORK / f"{vid}_proxy.mp4"
            if not p.exists():
                print("==> Downloading a small 360p copy for the AI (fast)...", flush=True)
                p = youtube.download_small(url, WORK)
            self.proxy = p
            hd = WORK / f"{vid}.mp4"
            if hd.exists():
                self.hd_path = hd
            else:
                print("==> HD video downloading in the background while the AI works...", flush=True)
                self._hd = _bg.submit(youtube.download_video, url, WORK, True)
        else:
            raise SystemExit("give --video or --url")

    def hd(self) -> Path:
        if self.hd_path is None:
            print("==> Waiting for the HD download to finish...", flush=True)
            self.hd_path = Path(self._hd.result()).resolve()
        return self.hd_path

    def ai_source(self) -> Path:
        """What the AI judge previews are cut from: the small copy if there is one."""
        if self.proxy is None:
            p = WORK / f"{self.name}_proxy.mp4"
            if p.exists():
                self.proxy = p
        return self.proxy or self.hd()


def stream_dir(name: str) -> Path:
    import datetime as dt
    slug = re.sub(r"[^\w-]+", "_", name)[:40]
    existing = sorted((ROOT / "output").glob(f"*_{slug}"))
    return existing[-1] if existing else ROOT / "output" / f"{dt.date.today():%Y-%m-%d}_{slug}"


def judge_windows(windows: list[tuple[float, float, str]], src: Path, out: Path, cfg: dict,
                  exact: bool = False) -> list[dict]:
    """AI judge (3 at a time) watches each window and writes title/hook/description.

    exact=False: the AI picks the best 15-60 s cut inside the window.
    exact=True : your exact start/end are kept (custom clips); the AI only writes the text.
    """
    hl = cfg["highlights"]
    max_len = 180 if exact else hl["max_clip_sec"]
    judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], hl["min_clip_sec"], max_len)

    def one(i_w):
        i, (a, b, note) = i_w
        prev = make_preview(src, a, b - a, out / "candidates" / f"clip_{i:02d}_{int(a)}s.mp4")
        try:
            v = judge.judge(prev, b - a, note or "the streamer picked this moment", [])
        except (Exception, SystemExit) as e:
            if "API key" in str(e):
                raise
            print(f"   clip {i}: AI judge failed ({str(e)[:80]}); using a default title", flush=True)
            v = Verdict(score=5, category="clip", what_happens=note or "", why_it_works="", works_without_context=True,
                        has_copyrighted_music=False, best_start_sec=0, best_end_sec=b - a,
                        title="GTA 6 Moment 😂 #GTA6", hook_text="WAIT FOR IT...",
                        description="Subscribe for more GTA 6 madness!", hashtags=["#GTA6", "#Shorts", "#gaming"], scenes=[])
        cs, ce = (a, b) if exact else (round(a + v.best_start_sec, 2), round(a + v.best_end_sec, 2))
        print(f"   clip {i}: score {v.score}/10  {v.title}", flush=True)
        return {"rank": i, "start_sec": a, "end_sec": b, "peak_sec": (cs + ce) / 2, "signal_score": 0,
                "breakdown": {}, "preview": str(prev), "verdict": v.model_dump(),
                "clip_start_sec": cs, "clip_end_sec": ce}

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(one, enumerate(windows, 1)))


def shorts_from_moments(moments: list[dict], src: Path, out: Path, cfg: dict, n: int,
                        ids: list[int] | None = None) -> dict:
    """Best Shorts from what the AI saw while watching; each is then judged closely for the exact cut."""
    if ids:
        pool = [m for m in moments if m["id"] in ids]
    else:
        pool = [m for m in moments if m.get("short_worthy") and not m.get("copyrighted_music")]
        pool = sorted(pool, key=lambda m: -m["score"])[: n + 2] or sorted(moments, key=lambda m: -m["score"])[: n + 2]
    windows = []
    for m in pool:
        a = max(0.0, m["start_sec"] - 3)
        windows.append((a, min(m["end_sec"] + 3, a + 120), f"{m['title']}: {m['what_happens']}"))
    judged = judge_windows(windows, src, out, cfg)
    if not ids:
        judged.sort(key=lambda d: (d["verdict"]["score"], not d["verdict"]["has_copyrighted_music"]), reverse=True)
    keep = len(judged) if ids else n
    return {"candidates": judged, "picks": judged[:keep], "runner_ups": judged[keep:]}


class Selection(BaseModel):
    moment_id: int
    start_sec: float
    end_sec: float


def select_moments(request: str, moments: list[dict], cfg: dict) -> list[Selection]:
    """Your plain-English request ('all the police chases') -> matching moments."""
    judge = GeminiJudge(cfg["ai"], cfg["channel"]["description"], 15, 60)
    rows = [{k: m[k] for k in ("id", "start_sec", "end_sec", "score", "type", "title", "what_happens")} for m in moments]
    prompt = ("You help a GTA 6 YouTuber make Shorts. Here are the moments an AI found in their stream "
              "(times in seconds from the start):\n" + json.dumps(rows, ensure_ascii=False) +
              f"\n\nTheir request: {request}\n\n"
              "Return the moments that match the request (best first). You may narrow start/end inside a moment. "
              "If they mention a time (e.g. 'around 23 minutes'), pick moments near it. Return an empty list if nothing matches.")
    return judge.ask([prompt], list[Selection], temperature=0.2)


def parse_time(text: str) -> float:
    """'1:02:05', '12:30' or '90' (seconds) -> seconds."""
    if not re.fullmatch(r"\d+(:[0-5]?\d){0,2}", text.strip()):
        raise ValueError(f"'{text}' is not a time. Write it like 12:30 or 1:02:05.")
    v = 0.0
    for p in text.strip().split(":"):
        v = v * 60 + int(p)
    return v


def parse_clip(text: str) -> tuple[float, float]:
    """'12:30-13:10' or '1:02:05-1:03:00' -> (750.0, 790.0)."""
    def sec(t):
        v = 0.0
        for p in t.strip().split(":"):
            v = v * 60 + float(p)
        return v
    a, b = re.split(r"\s*[-–to]+\s*", text.strip(), maxsplit=1)
    a, b = sec(a), sec(b)
    if b <= a:
        raise SystemExit(f"clip '{text}': end must be after start")
    return a, b


def save_picks(rep: dict, src: Path, path: Path) -> None:
    rep = {**rep, "source_video": str(src)}
    path.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
