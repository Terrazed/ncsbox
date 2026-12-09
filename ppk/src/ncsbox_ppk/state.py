"""Last known PPK2 power state (~/.ncsbox/ppk-state.json). The PPK2 cannot report its switch state, so `ppk`
records what it last commanded; the manager's auto power-on goes through `ppk` too, so it is recorded as well."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

STATE_PATH = Path(os.environ.get("NCSBOX_PPK_STATE", str(Path.home() / ".ncsbox" / "ppk-state.json")))


def _load() -> dict[str, Any]:
    try:
        data: dict[str, Any] = json.loads(STATE_PATH.read_text())
        return data
    except (OSError, json.JSONDecodeError):
        return {}


def get(serial: str) -> dict[str, Any] | None:
    v = _load().get(serial)
    return v if isinstance(v, dict) else None


def record(serial: str, **fields: Any) -> None:
    data = _load()
    data[serial] = {**fields, "when": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(STATE_PATH)
    except OSError:
        pass  # state is advisory; never fail a power command because of it
