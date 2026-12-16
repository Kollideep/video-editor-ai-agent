"""Combine the signals and pick the top candidate moments."""
from dataclasses import asdict, dataclass, field

import numpy as np

from .signals import excitement


@dataclass
class Candidate:
    rank: int
    peak_sec: float
    start_sec: float
    end_sec: float
    signal_score: float
    breakdown: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def find_candidates(series: dict[str, np.ndarray], weights: dict[str, float], duration: float,
                    cfg: dict) -> tuple[list[Candidate], np.ndarray]:
    n = int(duration)
    parts = {name: excitement(x[:n]) for name, x in series.items() if x is not None and x.any()}
    total_w = sum(weights.get(k, 0) for k in parts) or 1.0
    combined = np.zeros(n)
    for name, z in parts.items():
        combined += weights.get(name, 0) / total_w * z
    # a moment is usually a few seconds long: reward sustained excitement, not a single blip
    combined = np.convolve(combined, np.ones(5) / 5, mode="same")

    lo, hi = cfg["skip_start_sec"], n - cfg["skip_end_sec"]
    order = np.argsort(combined)[::-1]
    picked: list[int] = []
    for s in order:
        if len(picked) >= cfg["candidates"] or combined[s] <= 0:
            break
        if not lo <= s < hi or any(abs(s - p) < cfg["min_gap_sec"] for p in picked):
            continue
        picked.append(int(s))

    out = []
    for i, s in enumerate(picked, 1):
        out.append(Candidate(
            rank=i, peak_sec=float(s),
            start_sec=float(max(0, s - cfg["pre_roll_sec"])),
            end_sec=float(min(duration, s + cfg["post_roll_sec"])),
            signal_score=round(float(combined[s]), 3),
            breakdown={k: round(float(v[s]), 2) for k, v in parts.items()},
        ))
    return out, combined
