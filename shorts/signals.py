"""Cheap per-second signals computed over the whole stream (no AI, low RAM).

Every function returns a numpy array with one value per second of video.
"""
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .ffmpeg import find_tool

SAMPLE_RATE = 8000          # plenty for loudness, keeps the data small
SUB = SAMPLE_RATE // 10     # 100 ms sub-windows


def audio_levels(path: Path, n_sec: int) -> tuple[np.ndarray, np.ndarray]:
    """Return (loudness_db, burst_db) per second.

    loudness = average level of the second; burst = loudest 100 ms inside it
    (catches screams, crashes and gunshots that average loudness smooths out).
    The audio is streamed second by second, so a 3-hour stream does not fill RAM.
    """
    proc = subprocess.Popen(
        [find_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        stdout=subprocess.PIPE)
    loud = np.full(n_sec, -90.0)
    burst = np.full(n_sec, -90.0)
    chunk = SAMPLE_RATE * 2
    i = 0
    while i < n_sec:
        raw = proc.stdout.read(chunk)
        if len(raw) < 2:
            break
        x = np.frombuffer(raw[: len(raw) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        loud[i] = 20 * np.log10(np.sqrt(np.mean(x * x)) + 1e-6)
        n = len(x) // SUB * SUB
        if n:
            sub_rms = np.sqrt(np.mean(x[:n].reshape(-1, SUB) ** 2, axis=1))
            burst[i] = 20 * np.log10(sub_rms.max() + 1e-6)
        i += 1
    proc.stdout.close()
    proc.wait()
    return loud, burst


def motion(path: Path, n_sec: int) -> np.ndarray:
    """How much the picture changes between keyframes (chases, crashes, explosions).

    Only keyframes are decoded (-skip_frame nokey), which makes this fast even for 3 hours.
    """
    out = np.zeros(n_sec)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [find_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-skip_frame", "nokey",
             "-i", str(Path(path).resolve()), "-an",
             "-vf", "scale=160:-2,scdet=threshold=100,metadata=mode=print:file=scd.txt",
             "-f", "null", "-"],
            cwd=tmp, check=True, capture_output=True)
        text = (Path(tmp) / "scd.txt").read_text(errors="ignore")
    t = None
    for line in text.splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if m:
            t = float(m.group(1))
            continue
        m = re.search(r"lavfi\.scd\.mafd=([\d.]+)", line)
        if m and t is not None:
            s = int(t)
            if 0 <= s < n_sec:
                out[s] = max(out[s], float(m.group(1)))
    # keyframes are a few seconds apart: carry each value forward until the next one
    last = 0.0
    for s in range(n_sec):
        if out[s] > 0:
            last = out[s]
        else:
            out[s] = last
    return out


def excitement(x: np.ndarray, baseline_sec: int = 120, smooth_sec: int = 3) -> np.ndarray:
    """How unusual each second is compared with the stream around it (0 = normal).

    Subtracting a rolling median means a loud stream overall does not count as exciting;
    only moments louder/busier than their surroundings do.
    """
    if len(x) == 0:
        return x
    half = baseline_sec // 2
    padded = np.pad(x, half, mode="edge")
    win = np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1)[: len(x)]
    base = np.median(win, axis=1)
    diff = x - base
    mad = np.median(np.abs(diff - np.median(diff))) * 1.4826 + 1e-6
    z = np.clip(diff / mad, 0, 8)
    if smooth_sec > 1:
        z = np.convolve(z, np.ones(smooth_sec) / smooth_sec, mode="same")
    return z
