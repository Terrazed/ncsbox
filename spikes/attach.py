#!/usr/bin/env python3
"""Spike: hot-attach a USB device (by serial) into a running container via mknod.

Usage:
  attach.py list
  attach.py attach <container> <serial> [--kind dk|ppk|serial]
  attach.py detach <container> <serial>

Reads major:minor from sysfs `dev` attributes (never computed) and recreates the
same /dev/bus/usb/BBB/DDD and /dev/ttyACMn paths inside the container, plus
stable symlinks. Prototype of what UsbManager will do in phase 2.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SYS_USB = Path("/sys/bus/usb/devices")
VIDS = {"1366": "dk", "1915": None}  # 1915: PPK2 if pid c00a, else dk/serial


def read(p: Path) -> str:
    return p.read_text().strip() if p.exists() else ""


def devices() -> list[dict]:
    out = []
    for d in sorted(SYS_USB.iterdir()):
        vid = read(d / "idVendor")
        if vid not in VIDS:
            continue
        pid = read(d / "idProduct")
        kind = "ppk" if (vid, pid) == ("1915", "c00a") else "dk"
        nodes = [{
            "path": f"/dev/bus/usb/{int(read(d / 'busnum')):03d}/{int(read(d / 'devnum')):03d}",
            "dev": read(d / "dev"),
        }]
        # child interfaces: <dev>:<cfg>.<iface>/tty/ttyACMn
        for iface in sorted(d.glob(f"{d.name}:*")):
            for tty in sorted((iface / "tty").glob("*")) if (iface / "tty").exists() else []:
                nodes.append({"path": f"/dev/{tty.name}", "dev": read(tty / "dev"),
                              "iface": read(iface / "bInterfaceNumber")})
        out.append({"type": kind, "serial": read(d / "serial"), "product": read(d / "product"),
                    "vidpid": f"{vid}:{pid}", "sysfs": str(d.resolve()), "nodes": nodes})
    return out


def sh(c: str, script: str, user: str = "root") -> str:
    r = subprocess.run(["docker", "exec", "-u", user, c, "sh", "-ec", script],
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"exec failed ({r.returncode}): {r.stderr.strip()}\n--- script:\n{script}")
    return r.stdout


def attach(c: str, serial: str) -> None:
    dev = next(d for d in devices() if d["serial"] == serial)
    attach_dev(c, dev)
    print(json.dumps(dev, indent=2))


def attach_dev(c: str, dev: dict) -> None:
    serial = dev["serial"]
    link_dir = {"dk": "/dev/dk", "ppk": "/dev/ppk", "serial": "/dev/serial-dev"}[dev["type"]]
    cmds = [f"mkdir -p {link_dir}"]
    n = 0
    for node in dev["nodes"]:
        major, minor = node["dev"].split(":")
        p = node["path"]
        cmds += [f"mkdir -p {Path(p).parent}", f"rm -f {p}",
                 f"mknod -m 0660 {p} c {major} {minor}", f"chown agent {p}"]
        if "tty" in p:
            name = f"{serial}-{n}" if dev["type"] != "ppk" else f"{serial}-{n}"
            cmds.append(f"ln -sfn {p} {link_dir}/{name}")
            n += 1
    sh(c, "\n".join(cmds))


def detach(c: str, serial: str) -> None:
    dev = next(d for d in devices() if d["serial"] == serial)
    paths = " ".join(n["path"] for n in dev["nodes"])
    sh(c, f"rm -f {paths}; find /dev/dk /dev/ppk /dev/serial-dev -xtype l -delete 2>/dev/null || true")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["list"]:
        print(json.dumps(devices(), indent=2))
    elif a[:1] == ["attach"]:
        attach(a[1], a[2])
    elif a[:1] == ["detach"]:
        detach(a[1], a[2])
    else:
        print(__doc__)
