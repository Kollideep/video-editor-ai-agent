"""Small wrappers around ffmpeg / ffprobe."""
import functools
import glob
import json
import os
import shutil
import subprocess
from pathlib import Path


@functools.cache
def find_tool(name: str) -> str:
    """Find ffmpeg/ffprobe on PATH, or where winget installs it."""
    found = shutil.which(name)
    if found:
        return found
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    hits = sorted(glob.glob(os.path.join(base, "Gyan.FFmpeg*", "*", "bin", f"{name}.exe")))
    if hits:
        return hits[-1]
    raise FileNotFoundError(f"{name} not found. Install it with:  winget install Gyan.FFmpeg")


def ffmpeg_dir() -> str:
    return str(Path(find_tool("ffmpeg")).parent)


def run(args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, capture_output=True, **kw)


def duration(path: Path) -> float:
    out = run([find_tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
               "-of", "json", str(path)]).stdout
    return float(json.loads(out)["format"]["duration"])


def make_preview(src: Path, start: float, length: float, dst: Path) -> Path:
    """Small 480p copy of part of the stream, for the AI judge and for you to watch."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    run([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
         "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", str(src),
         "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
         "-c:a", "aac", "-b:a", "96k", "-ac", "1", "-movflags", "+faststart", str(dst)])
    return dst


_ENCODER: list[str] | None = None


def encoder_args(fps: int = 30) -> list[str]:
    """Intel Quick Sync if it works on this PC (about 2.4x faster here), otherwise x264."""
    global _ENCODER
    if _ENCODER is None:
        test = subprocess.run([find_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                               "-i", "testsrc2=s=1280x720:d=1", "-c:v", "h264_qsv", "-f", "null", "-"],
                              capture_output=True)
        _ENCODER = (["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "20"] if test.returncode == 0
                    else ["-c:v", "libx264", "-preset", "faster", "-crf", "18"])
    return _ENCODER + ["-pix_fmt", "yuv420p", "-r", str(fps), "-g", str(fps * 2),
                       "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
