"""PPK2 policy written by the ncsbox manager (root-owned, the agent cannot edit it).

This is *soft* enforcement: it stops the agent from accidentally sourcing a wrong voltage
through the supported tool. A process that opens the serial port directly bypasses it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

POLICY_PATH = Path(os.environ.get("NCSBOX_PPK_POLICY", "/etc/ncsbox/ppk-policy.json"))
DEVICES_PATH = Path(os.environ.get("NCSBOX_DEVICES", str(Path.home() / ".ncsbox" / "devices.json")))
MV_MIN, MV_MAX = 800, 5000


class PolicyError(Exception):
    pass


@dataclass
class PpkPolicy:
    serial: str
    mode_policy: str
    ampere_vdd_mv: int
    source: dict[str, Any] | None
    measurement_setup: str
    max_capture_duration_s: int
    linked_device: str | None
    port: str
    power_off_on_detach: bool = True

    @property
    def source_allowed(self) -> bool:
        return self.mode_policy == "ampere+source" and self.source is not None

    def check_source_voltage(self, mv: int) -> None:
        if not self.source_allowed or self.source is None:
            raise PolicyError(
                f"Source mode is not allowed for PPK2 {self.serial} (policy: {self.mode_policy}). "
                "Ask the user to enable it in the ncsbox Hardware tab."
            )
        lo, hi = int(self.source["voltage_min_mv"]), int(self.source["voltage_max_mv"])
        if not (MV_MIN <= mv <= MV_MAX) or not (lo <= mv <= hi):
            raise PolicyError(f"{mv} mV is outside the configured limits {lo}–{hi} mV for PPK2 {self.serial}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "mode_policy": self.mode_policy,
            "ampere_vdd_mv": self.ampere_vdd_mv,
            "source_allowed": self.source_allowed,
            "source_limits_mv": (
                {
                    "min": self.source["voltage_min_mv"],
                    "max": self.source["voltage_max_mv"],
                    "configured": self.source["voltage_mv"],
                }
                if self.source
                else None
            ),
            "linked_device": self.linked_device,
            "measurement_setup": self.measurement_setup,
            "max_capture_duration_s": self.max_capture_duration_s,
            "port": self.port,
        }


def load_policies(path: Path | None = None) -> dict[str, PpkPolicy]:
    p = path or POLICY_PATH
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        raise PolicyError(f"Corrupt policy file {p}: {e}") from e
    out = {}
    for serial, d in (data.get("devices") or {}).items():
        port = d.get("link") if d.get("link") and Path(d["link"]).exists() else d.get("data_port")
        out[serial] = PpkPolicy(
            serial=serial,
            mode_policy=d["mode_policy"],
            ampere_vdd_mv=int(d["ampere_vdd_mv"]),
            source=d.get("source"),
            measurement_setup=d.get("measurement_setup", ""),
            max_capture_duration_s=int(d.get("max_capture_duration_s", 120)),
            linked_device=d.get("linked_device"),
            port=port or f"/dev/ppk/{serial}",
            power_off_on_detach=bool(d.get("power_off_on_detach", True)),
        )
    return out


def select(serial: str | None, path: Path | None = None) -> PpkPolicy:
    pols = load_policies(path)
    if not pols:
        raise PolicyError("No PPK2 is attached to this sandbox (see `hw-info`).")
    if serial:
        if serial not in pols:
            raise PolicyError(f"PPK2 {serial} is not attached. Attached: {', '.join(pols)}")
        return pols[serial]
    if len(pols) > 1:
        raise PolicyError(f"Several PPK2s attached ({', '.join(pols)}); choose one with --dev SERIAL")
    return next(iter(pols.values()))
