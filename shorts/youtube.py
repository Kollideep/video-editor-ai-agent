"""Download a stream VOD and its live-chat replay from YouTube (yt-dlp, free)."""
import json
import re
import subprocess
from pathlib import Path

import numpy as np
import yt_dlp

from .ffmpeg import ffmpeg_dir, find_tool

# Chat reactions that usually mean "something great just happened".
HYPE = re.compile(
    r"[😂🤣💀😭🔥😱]|\b(lol|lmao|lmfao|rofl|ha(ha)+|he(he)+|omg|wtf|no way|bruh|"
    r"op|gg|insane|crazy|kya|mast|w+|l+)\b", re.IGNORECASE)
CLIP = re.compile(r"\bclip\b|clip it|clip that", re.IGNORECASE)

# Used by every download:
# - js_runtimes: YouTube needs JavaScript to unlock video formats. yt-dlp only looks for "deno" by default;
#   Node.js is on this PC, so allow both (no "No supported JavaScript runtime" warning, no missing formats).
# - slow / flaky Wi-Fi: wait longer before a "Read timed out" and retry many times, resuming where it stopped.
BASE = {
    "js_runtimes": {"deno": {}, "node": {}},
    "socket_timeout": 60,
    "retries": 30,
    "fragment_retries": 30,
    "file_access_retries": 5,
    "retry_sleep_functions": {"http": lambda n: min(5 * (n + 1), 60), "fragment": lambda n: min(5 * (n + 1), 60)},
    "continuedl": True,
}


def download_small(url: str, workdir: Path) -> Path:
    """360p copy (fast to download): the AI can start watching while the HD video downloads."""
    workdir.mkdir(parents=True, exist_ok=True)
    opts = {
        **BASE,
        "format": "bv*[height<=360][vcodec^=avc1]+ba/bv*[height<=360]+ba/b[height<=360]/worst",
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / "%(id)s_proxy.%(ext)s"),
        "ffmpeg_location": ffmpeg_dir(),
        "quiet": True, "noprogress": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return workdir / f"{info['id']}_proxy.mp4"


def info(url: str) -> dict:
    """{id, title, duration} of a YouTube link, without downloading anything."""
    with yt_dlp.YoutubeDL({**BASE, "quiet": True, "no_warnings": True}) as ydl:
        d = ydl.extract_info(url, download=False, process=False)
    return {"id": d["id"], "title": d.get("title") or d["id"], "duration": d.get("duration")}


def video_id(url: str) -> str:
    m = re.search(r"(?:youtu\.be/|[?&]v=|/live/|/shorts/|/embed/)([\w-]{11})(?![\w-])", url)
    if m:
        return m.group(1)
    with yt_dlp.YoutubeDL({**BASE, "quiet": True, "no_warnings": True}) as ydl:
        return ydl.extract_info(url, download=False)["id"]


def download_video(url: str, workdir: Path, quiet: bool = False) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    done = list(workdir.glob(f"{video_id(url)}.mp4"))
    if done:
        return done[0]
    opts = {
        **BASE,
        "format": "bv*[height<=1080][vcodec^=avc1]+ba/bv*[height<=1080]+ba/b[height<=1080]",
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "ffmpeg_location": ffmpeg_dir(),
        "quiet": quiet,
        "noprogress": quiet,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return workdir / f"{info['id']}.mp4"


def _stamp(sec: float) -> str:
    sec = int(sec)
    return (f"{sec // 3600}h" if sec >= 3600 else "") + f"{sec % 3600 // 60:02d}m{sec % 60:02d}s"


def download_part(url: str, workdir: Path, start: float, end: float | None) -> Path:
    """Only start..end (seconds) of the HD video; end=None means until the end of the stream.

    Times inside the new file start at 0.
    """
    workdir.mkdir(parents=True, exist_ok=True)

    def ranges(info, _ydl):
        total = info.get("duration")
        if total and start >= total:
            raise SystemExit(f"The part starts at {_stamp(start)}, but the video is only {_stamp(total)} long.")
        return [{"start_time": start, "end_time": end if end is not None else float("inf")}]

    opts = {
        **BASE,
        "format": "bv*[height<=1080][vcodec^=avc1]+ba/bv*[height<=1080]+ba/b[height<=1080]",
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / f"%(id)s_{_stamp(start)}-{_stamp(end) if end is not None else 'end'}.%(ext)s"),
        "ffmpeg_location": ffmpeg_dir(),
        "download_ranges": ranges,
        "quiet": True, "noprogress": True,
    }
    # YouTube slows down one long request. Asking in 10 MB pieces is ~5x faster (measured on a 10-min part:
    # 92 s instead of 505 s). Older ffmpeg versions don't have this option.
    http_help = subprocess.run([find_tool("ffmpeg"), "-hide_banner", "-h", "protocol=http"],
                               capture_output=True, text=True).stdout
    if "-request_size" in http_help:
        opts["external_downloader_args"] = {"ffmpeg_i": ["-request_size", "10000000", "-multiple_requests", "1"]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return Path(info["requested_downloads"][0]["filepath"])


def download_chat(url: str, workdir: Path) -> Path | None:
    """Saves the live-chat replay. Returns None if the stream has no chat replay."""
    workdir.mkdir(parents=True, exist_ok=True)
    opts = {
        **BASE,
        "skip_download": True,
        "writesubtitles": True,
        "subtitleslangs": ["live_chat"],
        "outtmpl": str(workdir / "chat"),
        "quiet": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    hits = list(workdir.glob("chat*.live_chat.json"))
    return hits[0] if hits else None


def parse_chat(path: Path) -> list[tuple[float, str]]:
    """[(seconds_into_video, message_text), ...]"""
    msgs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                replay = d["replayChatItemAction"]
                t = int(replay["videoOffsetTimeMsec"]) / 1000.0
            except (ValueError, KeyError):
                continue
            for action in replay.get("actions", []):
                item = action.get("addChatItemAction", {}).get("item", {})
                r = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer")
                if not r:
                    continue
                parts = []
                for run in r.get("message", {}).get("runs", []):
                    if "text" in run:
                        parts.append(run["text"])
                    elif "emoji" in run:
                        parts.append(run["emoji"].get("emojiId", ""))
                msgs.append((t, "".join(parts)))
    return msgs


def chat_activity(msgs: list[tuple[float, str]], n_sec: int, delay_sec: float) -> np.ndarray:
    """Per-second chat score: every message counts, hype reactions and "clip it" count more."""
    score = np.zeros(n_sec)
    for t, text in msgs:
        s = int(t - delay_sec)
        if 0 <= s < n_sec:
            score[s] += 1 + 2 * bool(HYPE.search(text)) + 4 * bool(CLIP.search(text))
    return score


def chat_near(msgs: list[tuple[float, str]], start: float, end: float, limit: int = 25) -> list[str]:
    """Sample of chat messages around a moment, to show the AI how viewers reacted."""
    near = [m for t, m in msgs if start <= t <= end and m.strip()]
    if len(near) > limit:
        step = len(near) / limit
        near = [near[int(i * step)] for i in range(limit)]
    return near
