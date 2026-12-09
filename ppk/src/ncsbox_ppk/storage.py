"""Measurement directory layout: /workspace/measurements/<timestamp>-<name>/{raw.npz,summary.json,plot.png}."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import numpy as np

from .analysis import downsample_envelope
from .capture import SAMPLE_RATE_HZ, Capture

MEAS_ROOT = Path(os.environ.get("NCSBOX_MEASUREMENTS", "/workspace/measurements"))


def new_dir(name: str | None, root: Path | None = None) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "capture").strip("-") or "capture"
    d = (root or MEAS_ROOT) / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
    d.mkdir(parents=True, exist_ok=False)
    return d


def save_raw(d: Path, cap: Capture) -> Path:
    p = d / "raw.npz"
    np.savez_compressed(
        p,
        current_ua=cap.current_ua,
        sample_index=cap.sample_index,
        sample_rate_hz=np.int64(SAMPLE_RATE_HZ),
        started_at=np.float64(cap.started_at),
    )
    return p


def load_raw(d: Path) -> tuple[np.ndarray, np.ndarray, int]:
    with np.load(d / "raw.npz") as z:
        return z["current_ua"], z["sample_index"], int(z["sample_rate_hz"])


def save_summary(d: Path, summary: dict[str, Any]) -> Path:
    p = d / "summary.json"
    p.write_text(json.dumps(summary, indent=2) + "\n")
    return p


def load_summary(d: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((d / "summary.json").read_text())
    return data


def plot(d: Path, cur: np.ndarray, idx: np.ndarray, rate: int, title: str) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 6.5), constrained_layout=True)
    x, lo, hi = downsample_envelope(cur)
    t = idx[x] / rate if idx.size else x / rate
    ax1.fill_between(t, lo, hi, step="mid", linewidth=0, alpha=0.8)
    ax1.set_title(title)
    ax1.set_xlabel("time [s]")
    ax1.set_ylabel("current [µA]")
    if cur.size and cur.max() > 0 and cur.max() / max(cur.mean(), 1e-3) > 50:
        ax1.set_yscale("symlog", linthresh=max(1.0, float(np.percentile(cur, 50))))
    if cur.size:
        peak = int(np.argmax(cur))
        w = int(0.005 * rate)  # ±5 ms around the peak
        s, e = max(0, peak - w), min(cur.size, peak + w)
        ax2.plot((idx[s:e] if idx.size else np.arange(s, e)) / rate * 1000, cur[s:e], linewidth=0.8)
        ax2.set_title(f"zoom on peak ({cur[peak]:.1f} µA)")
        ax2.set_xlabel("time [ms]")
        ax2.set_ylabel("current [µA]")
    p = d / "plot.png"
    fig.savefig(p, dpi=110)
    plt.close(fig)
    return p
