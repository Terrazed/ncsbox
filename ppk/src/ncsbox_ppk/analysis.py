"""Pure-numpy analysis of PPK2 captures: summary, active/idle states, wakeups, battery life."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np

from .capture import SAMPLE_RATE_HZ


def summarize(cur: np.ndarray, duration_s: float, dropped: int, rate: int = SAMPLE_RATE_HZ) -> dict[str, Any]:
    if cur.size == 0:
        return {"samples": 0, "duration_s": duration_s, "dropped_samples": dropped}
    expected = cur.size + dropped
    return {
        "samples": int(cur.size),
        "duration_s": round(float(duration_s), 4),
        "sample_rate_hz": rate,
        "effective_rate_hz": round(cur.size / duration_s, 1) if duration_s else None,
        "dropped_samples": int(dropped),
        "dropped_pct": round(100 * dropped / expected, 4) if expected else 0.0,
        "avg_ua": round(float(cur.mean()), 4),
        "min_ua": round(float(cur.min()), 4),
        "max_ua": round(float(cur.max()), 4),
        "p99_ua": round(float(np.percentile(cur, 99)), 4),
        "charge_uc": round(float(cur.sum(dtype=np.float64) / rate), 4),  # µA·s = µC
    }


@dataclass
class StateStats:
    name: str
    time_s: float
    fraction: float
    avg_ua: float
    charge_uc: float


@dataclass
class Analysis:
    threshold_ua: float
    threshold_auto: bool
    avg_ua: float
    sleep_ua: float | None
    active_events: int
    wakeups_per_s: float
    mean_active_ms: float | None
    states: list[StateStats]
    battery: dict[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["states"] = [asdict(s) for s in self.states]
        return d


def auto_threshold(cur: np.ndarray) -> float:
    """Geometric midpoint between the idle floor (p5) and the activity level (p99.9), >= 1 µA."""
    lo = max(float(np.percentile(cur, 5)), 0.05)
    hi = max(float(np.percentile(cur, 99.9)), lo * 1.01)
    return max(float(np.sqrt(lo * hi)), 1.0)


def active_segments(mask: np.ndarray, merge_gap: int, min_len: int) -> list[tuple[int, int]]:
    """[start, end) runs where mask is True; gaps shorter than merge_gap are bridged."""
    if not mask.any():
        return []
    d = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
    segs: list[list[int]] = []
    for s, e in zip(starts, ends, strict=True):
        if segs and s - segs[-1][1] < merge_gap:
            segs[-1][1] = int(e)
        else:
            segs.append([int(s), int(e)])
    return [(s, e) for s, e in segs if e - s >= min_len]


def analyze(
    cur: np.ndarray,
    rate: int = SAMPLE_RATE_HZ,
    threshold_ua: float | None = None,
    battery_mah: float | None = None,
    voltage_mv: float | None = None,
    merge_gap_ms: float = 1.0,
    min_active_us: float = 50.0,
) -> Analysis:
    if cur.size == 0:
        raise ValueError("empty capture")
    auto = threshold_ua is None
    thr = auto_threshold(cur) if threshold_ua is None else float(threshold_ua)
    segs = active_segments(cur > thr, int(merge_gap_ms * rate / 1000), max(1, int(min_active_us * rate / 1e6)))
    active = np.zeros(cur.size, bool)
    for s, e in segs:
        active[s:e] = True
    dur = cur.size / rate
    states = []
    for name, m in (("active", active), ("idle", ~active)):
        n = int(m.sum())
        if n:
            states.append(
                StateStats(
                    name,
                    round(n / rate, 6),
                    round(n / cur.size, 6),
                    round(float(cur[m].mean()), 4),
                    round(float(cur[m].sum(dtype=np.float64) / rate), 4),
                )
            )
    idle = cur[~active]
    avg = float(cur.mean())
    battery = None
    if battery_mah:
        hours = battery_mah * 1000.0 / avg if avg > 0 else float("inf")
        battery = {
            "capacity_mah": battery_mah,
            "avg_ua": round(avg, 4),
            "hours": round(hours, 1),
            "days": round(hours / 24, 1),
            "years": round(hours / 24 / 365.25, 2),
            "assumptions": "ideal capacity at constant average current; no self-discharge, "
            "temperature or pulse-load derating",
        }
        if voltage_mv:
            battery["avg_power_uw"] = round(avg * voltage_mv / 1000.0, 3)
    return Analysis(
        threshold_ua=round(thr, 4),
        threshold_auto=auto,
        avg_ua=round(avg, 4),
        sleep_ua=round(float(idle.mean()), 4) if idle.size else None,
        active_events=len(segs),
        wakeups_per_s=round(len(segs) / dur, 4) if dur else 0.0,
        mean_active_ms=round(float(np.mean([(e - s) / rate * 1000 for s, e in segs])), 4) if segs else None,
        states=states,
        battery=battery,
    )


def downsample_envelope(cur: np.ndarray, points: int = 4000) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(x index, min, max) per bucket: keeps spikes visible at any zoom."""
    if cur.size <= points:
        x = np.arange(cur.size)
        return x, cur, cur
    n = cur.size // points
    c = cur[: n * points].reshape(points, n)
    return np.arange(points) * n, c.min(axis=1), c.max(axis=1)
