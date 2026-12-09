"""Host-side access to PPK2 measurement directories written by the in-container `ppk` CLI.

Layout: workspace/measurements/<timestamp>-<name>/{summary.json, plot.png, raw.npz[, analysis.json]}.
numpy is imported lazily (it is part of the `gui` extra, not of the core install).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import ContainerDir


@dataclass
class Measurement:
    path: Path
    summary: dict[str, Any] = field(default_factory=dict)
    analysis: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def plot(self) -> Path | None:
        p = self.path / "plot.png"
        return p if p.exists() else None

    @property
    def raw(self) -> Path | None:
        p = self.path / "raw.npz"
        return p if p.exists() else None

    @property
    def sleep_ua(self) -> float | None:
        v = (self.analysis or {}).get("sleep_ua")
        return float(v) if isinstance(v, int | float) else None


def list_measurements(cdir: ContainerDir) -> list[Measurement]:
    out = []
    root = cdir.measurements
    for d in sorted(root.iterdir(), reverse=True) if root.is_dir() else []:
        if not d.is_dir() or not (d / "summary.json").exists():
            continue
        try:
            summ = json.loads((d / "summary.json").read_text())
        except (OSError, json.JSONDecodeError):
            summ = {}
        ana = None
        if (d / "analysis.json").exists():
            try:
                ana = json.loads((d / "analysis.json").read_text())
            except (OSError, json.JSONDecodeError):
                ana = None
        out.append(Measurement(d, summ if isinstance(summ, dict) else {}, ana))
    return out


def latest(cdir: ContainerDir, serial: str | None = None) -> Measurement | None:
    for m in list_measurements(cdir):
        if serial is None or m.summary.get("serial") == serial:
            return m
    return None


def load_envelope(raw: Path, points: int = 3000) -> tuple[Any, Any, Any]:
    """(t_seconds, min_ua, max_ua) downsampled for plotting/comparison."""
    import numpy as np

    with np.load(raw) as z:
        cur = z["current_ua"]
        idx = z["sample_index"]
        rate = int(z["sample_rate_hz"])
    if cur.size == 0:
        e = np.zeros(0)
        return e, e, e
    n = max(1, cur.size // points)
    m = (cur.size // n) * n
    c = cur[:m].reshape(-1, n)
    t = idx[:m:n] / rate
    return t, c.min(axis=1), c.max(axis=1)
