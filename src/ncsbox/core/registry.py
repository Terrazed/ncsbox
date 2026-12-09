"""Host-wide device ownership, across data roots.

Ownership is recorded in each sandbox's meta.json. That is enough inside one data root, but a second data root
(another $NCSBOX_ROOT, a test root) would not see those devices as taken. Every claim is therefore also written
to ~/.local/state/ncsbox/devices/<serial>.json. A claim from another data root counts only while that root's
meta.json still lists the device, so stale claims (deleted roots, crashes) heal themselves.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .paths import state_dir
from .util import atomic_write_text


def _dir() -> Path:
    return state_dir() / "devices"


def _safe(serial: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in serial)


def _valid(claim: dict[str, str], serial: str) -> bool:
    meta = Path(claim.get("root", "")) / "containers" / claim.get("name", "") / "meta.json"
    try:
        devices = json.loads(meta.read_text()).get("devices", [])
    except (OSError, json.JSONDecodeError):
        return False
    return any(d.get("serial") == serial for d in devices)


def claim(serial: str, root: Path, name: str) -> None:
    atomic_write_text(
        _dir() / f"{_safe(serial)}.json",
        json.dumps({"serial": serial, "root": str(root.resolve()), "name": name, "pid": os.getpid()}),
    )


def release(serial: str, root: Path, name: str) -> None:
    p = _dir() / f"{_safe(serial)}.json"
    try:
        c = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return
    if c.get("root") == str(root.resolve()) and c.get("name") == name:
        p.unlink(missing_ok=True)


def foreign_owners(root: Path) -> dict[str, str]:
    """serial -> 'name (other data root)' for valid claims made by *other* data roots."""
    me = str(root.resolve())
    out: dict[str, str] = {}
    d = _dir()
    for p in d.glob("*.json") if d.is_dir() else []:
        try:
            c = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        serial = c.get("serial", "")
        if c.get("root") != me and serial and _valid(c, serial):
            out[serial] = f"{c.get('name')} (in {c.get('root')})"
    return out
