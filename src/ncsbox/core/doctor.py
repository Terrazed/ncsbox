"""Host prerequisite checks (CLI `ncsbox doctor` and the GUI Doctor).

Every check returns a status and, when something is wrong, a copyable fix. Fixes that need root
(`needs_root`) are never run automatically; the GUI offers to run them through pkexec on request.
"""

from __future__ import annotations

import grp
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .credentials import Credentials

if TYPE_CHECKING:
    from .container import Sandbox

MM_RULE_PATH = "/etc/udev/rules.d/99-ncsbox-modemmanager.rules"
MM_RULE = (
    "# ncsbox: keep ModemManager away from Nordic/SEGGER serial ports (DKs, PPK2)\n"
    'ATTRS{idVendor}=="1915", ENV{ID_MM_DEVICE_IGNORE}="1"\n'
    'ATTRS{idVendor}=="1366", ENV{ID_MM_DEVICE_IGNORE}="1"\n'
)
UDEV_DIRS = (Path("/etc/udev/rules.d"), Path("/usr/lib/udev/rules.d"), Path("/lib/udev/rules.d"))
Status = Literal["ok", "warn", "fail"]


@dataclass
class Check:
    name: str
    status: Status
    detail: str
    fix: str = ""  # human-readable fix or a shell command
    needs_root: bool = False  # fix is a shell command that must run as root
    group: str = "Host"


def _rules_text() -> str:
    out = []
    for d in UDEV_DIRS:
        if d.is_dir():
            for f in sorted(d.glob("*.rules")):
                try:
                    out.append(f.read_text(errors="replace"))
                except OSError:
                    continue
    return "\n".join(out)


def mm_rule_command() -> str:
    return (
        f"printf '%s' {shlex.quote(MM_RULE)} > {MM_RULE_PATH} && udevadm control --reload-rules "
        "&& udevadm trigger --subsystem-match=tty"
    )


# ------------------------------------------------------------------------------------- docker


def check_docker() -> list[Check]:
    try:
        import docker

        c = docker.from_env()
        info = c.info()
        ver = c.version().get("Version", "?")
    except Exception as e:
        return [
            Check(
                "Docker daemon",
                "fail",
                f"not reachable: {e}",
                "Install Docker Engine, then: sudo gpasswd -a $USER docker  (log out and in again)",
                group="Docker",
            )
        ]
    out = [Check("Docker daemon", "ok", f"Docker {ver}, storage {info.get('Driver')}", group="Docker")]
    sec = " ".join(info.get("SecurityOptions") or [])
    if "rootless" in sec:
        out.append(
            Check(
                "Rootful Docker",
                "fail",
                "rootless Docker detected: device cgroup rules and mknod-based hot attach need the rootful daemon",
                "Use the system (rootful) Docker daemon",
                group="Docker",
            )
        )
    else:
        out.append(Check("Rootful Docker", "ok", "rootful daemon", group="Docker"))
    cg = str(info.get("CgroupVersion") or "")
    detail = f"cgroup v{cg or '?'}, driver {info.get('CgroupDriver')}"
    fix = "" if cg == "2" else "Boot with systemd.unified_cgroup_hierarchy=1"
    out.append(Check("cgroup v2", "ok" if cg == "2" else "fail", detail, fix, group="Docker"))
    return out


def check_groups() -> Check:
    names = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    if "docker" in names:
        return Check("docker group", "ok", "member (note: equivalent to root on this machine)")
    return Check(
        "docker group",
        "fail",
        "you are not in the docker group",
        "sudo gpasswd -a $USER docker   # then log out and in again",
    )


# ------------------------------------------------------------------------------------- host


def check_tools(terminal: str | None = None) -> list[Check]:
    out = []
    missing = [t for t in ("rsync", "git") if not shutil.which(t)]
    out.append(
        Check(
            "Required tools",
            "ok" if not missing else "fail",
            "rsync, git" if not missing else f"missing: {', '.join(missing)}",
            f"sudo apt install {' '.join(missing)}" if missing else "",
        )
    )
    opt = {
        "pandoc": "PDF report export",
        "notify-send": "desktop notifications from `ncsbox watch`",
        "xdg-open": "Open folder",
        "code": "Open in VS Code",
    }
    absent = [f"{t} ({why})" for t, why in opt.items() if not shutil.which(t)]
    out.append(
        Check(
            "Optional tools",
            "ok" if not absent else "warn",
            "all present" if not absent else "missing: " + ", ".join(absent),
            "sudo apt install pandoc libnotify-bin" if absent else "",
        )
    )
    if terminal:
        ok = bool(shutil.which(terminal))
        out.append(
            Check(
                "Terminal emulator",
                "ok" if ok else "warn",
                f"{terminal} {'found' if ok else 'not found'}",
                "" if ok else "Pick an installed terminal in Settings",
            )
        )
    return out


def check_disk(root: Path, warn_gb: float = 30, fail_gb: float = 5) -> Check:
    p = root
    while not p.exists() and p != p.parent:
        p = p.parent
    free = shutil.disk_usage(p).free / 1e9
    st: Status = "ok" if free >= warn_gb else ("warn" if free >= fail_gb else "fail")
    return Check(
        "Disk space",
        st,
        f"{free:.0f} GB free at {root}",
        "" if st == "ok" else "Each NCS version + toolchain takes ~10 GB; free space or move the data root",
    )


def check_udev_monitor() -> Check:
    try:
        import pyudev

        mon = pyudev.Monitor.from_netlink(pyudev.Context())
        mon.filter_by("usb")
        return Check("USB hotplug monitor", "ok", "udev netlink available")
    except Exception as e:
        return Check(
            "USB hotplug monitor",
            "fail",
            f"cannot open udev netlink: {e}",
            "Automatic re-attach after re-enumeration will not work",
        )


def check_jlink_rules(rules: str) -> Check:
    ok = "1366" in rules
    return Check(
        "J-Link udev rules",
        "ok" if ok else "warn",
        "found" if ok else "no rule for VID 1366 (only matters for J-Link use on the host itself)",
        "" if ok else "Install the SEGGER J-Link package on the host",
        group="Hardware",
    )


def nordic_tty_mm_flags() -> dict[str, bool] | None:
    """{'/dev/ttyACM0 (1915:c00a)': ignored_by_modemmanager} for connected Nordic/SEGGER ports, from the
    udev database (ground truth, whatever rule set it: nrf-udev, J-Link, or ours). None if pyudev fails."""
    try:
        import pyudev

        out = {}
        for d in pyudev.Context().list_devices(subsystem="tty"):
            usb = d.find_parent("usb", "usb_device")
            if usb is None:
                continue
            vid = (usb.properties.get("ID_VENDOR_ID") or "").lower()
            if vid not in ("1915", "1366"):
                continue
            props = d.properties
            ignored = props.get("ID_MM_DEVICE_IGNORE") == "1" or props.get("ID_MM_CANDIDATE") == "0"
            out[f"{d.device_node} ({vid}:{(usb.properties.get('ID_MODEL_ID') or '').lower()})"] = ignored
        return out
    except Exception:
        return None


def check_modemmanager(rules: str) -> Check:
    active = subprocess.run(["systemctl", "is-active", "--quiet", "ModemManager"]).returncode == 0
    if not active:
        return Check("ModemManager", "ok", "not running", group="Hardware")
    ports = nordic_tty_mm_flags()
    if ports:
        bad = [p for p, ok in ports.items() if not ok]
        if not bad:
            return Check(
                "ModemManager",
                "ok",
                f"running; ignores all {len(ports)} connected Nordic/SEGGER port(s)",
                group="Hardware",
            )
        return Check(
            "ModemManager",
            "warn",
            "running and may probe: " + ", ".join(bad),
            mm_rule_command(),
            needs_root=True,
            group="Hardware",
        )
    # nothing connected: best effort from rule text
    likely = "ID_MM_DEVICE_IGNORE" in rules and ("NRF_CDC_ACM" in rules or '"1915"' in rules)
    return Check(
        "ModemManager",
        "ok" if likely else "warn",
        "running; no device connected to verify" + (" (ignore rules found)" if likely else ""),
        "" if likely else mm_rule_command(),
        needs_root=not likely,
        group="Hardware",
    )


def check_credentials(creds: Credentials | None = None) -> Check:
    try:
        import keyring

        backend = type(keyring.get_keyring()).__name__
        kinds = (creds or Credentials()).configured()
    except Exception as e:
        return Check(
            "Claude credentials",
            "fail",
            f"keyring error: {e}",
            "Install/unlock a Secret Service keyring (GNOME Keyring)",
            group="Claude",
        )
    if "fail" in backend.lower() or "null" in backend.lower():
        return Check(
            "Claude credentials",
            "fail",
            f"no usable keyring backend ({backend})",
            "Install gnome-keyring or another Secret Service provider",
            group="Claude",
        )
    if kinds:
        return Check("Claude credentials", "ok", f"{', '.join(k.value for k in kinds)} in {backend}", group="Claude")
    return Check(
        "Claude credentials",
        "fail",
        "none stored",
        "docker run --rm -it <agent image> claude setup-token   then: ncsbox auth set-token "
        "(or Settings → Claude credentials)",
        group="Claude",
    )


# ------------------------------------------------------------------------------------- ncsbox state


def check_sandbox_state(sb: Sandbox) -> list[Check]:
    out = []
    cfg = sb.cfg
    for label, tag in (("Agent image", cfg.image_tag), ("Proxy image", cfg.proxy_image_tag)):
        if not tag:
            out.append(Check(label, "fail", "not built", "ncsbox image build  (or Images → Rebuild)", group="ncsbox"))
        else:
            try:
                ok = sb.b.image_exists(tag)
            except Exception:
                ok = False
            out.append(
                Check(
                    label,
                    "ok" if ok else "fail",
                    tag + ("" if ok else " (missing in Docker)"),
                    "" if ok else "ncsbox image build",
                    group="ncsbox",
                )
            )
    deb = cfg.jlink_deb
    out.append(
        Check(
            "J-Link package",
            "ok" if deb and deb.is_file() else "warn",
            str(deb) if deb and deb.is_file() else "not set (needed to build the agent image)",
            "" if deb and deb.is_file() else "Settings → J-Link .deb (download from segger.com)",
            group="ncsbox",
        )
    )
    n = len(sb.library.index().versions)
    out.append(
        Check(
            "SDK library",
            "ok" if n else "warn",
            f"{n} NCS version(s)",
            "" if n else "SDK library → Scan and import (or Download)",
            group="ncsbox",
        )
    )
    out.append(check_disk(sb.data.root))
    return out


def run_all(creds: Credentials | None = None, sb: Sandbox | None = None) -> list[Check]:
    rules = _rules_text()
    out = [
        *check_docker(),
        check_groups(),
        *check_tools(sb.cfg.terminal if sb else None),
        check_udev_monitor(),
        check_jlink_rules(rules),
        check_modemmanager(rules),
        check_credentials(creds),
    ]
    if sb is not None:
        out += check_sandbox_state(sb)
    return out


def pkexec_argv(cmd: str) -> list[str]:
    return ["pkexec", "sh", "-c", cmd]
