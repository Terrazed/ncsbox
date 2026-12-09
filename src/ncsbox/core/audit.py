"""Audit trail: one JSON line per manager action in containers/<name>/logs/audit.log,
mirrored to the rotating global log ~/.local/state/ncsbox/ncsbox.log."""

from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path
from typing import Any

from .models import utcnow
from .paths import state_dir

log = logging.getLogger("ncsbox")


def setup_logging(level: int = logging.INFO, path: Path | None = None) -> None:
    """Configure the global rotating app log (idempotent)."""
    if any(getattr(h, "_ncsbox", False) for h in log.handlers):
        return
    path = path or state_dir() / "ncsbox.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h._ncsbox = True  # type: ignore[attr-defined]
    log.addHandler(h)
    log.setLevel(level)


class AuditLog:
    def __init__(self, path: Path, container: str) -> None:
        self.path = path
        self.container = container

    def write(self, action: str, **details: Any) -> None:
        rec = {"ts": utcnow().isoformat(), "action": action, **details}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        log.info("[%s] %s %s", self.container, action, json.dumps(details, default=str))

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
