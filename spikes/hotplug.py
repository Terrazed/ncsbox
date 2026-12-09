#!/usr/bin/env python3
"""Spike: keep owned USB devices attached to a container across re-enumeration.

Usage: uv run --with pyudev spikes/hotplug.py <container> <serial> [<serial>...]

Listens to udev (usb + tty subsystems). Any event touching an owned serial
schedules a debounced reconcile (300 ms): remove the container nodes created
last time, then create nodes for what sysfs shows now. Logs timings.
Remove events carry no sysfs attributes, so the serial is resolved from a
devpath -> serial map learned from earlier events.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pyudev

sys.path.insert(0, str(Path(__file__).parent))
import attach  # noqa: E402  (spike helper: sysfs enumeration + mknod)

container, owned = sys.argv[1], set(sys.argv[2:])
state: dict[str, list[str]] = {}       # serial -> node paths currently in container
timers: dict[str, threading.Timer] = {}
first_event: dict[str, float] = {}
devpaths: dict[str, str] = {}          # usb_device devpath -> serial
lock = threading.Lock()


def log(msg: str) -> None:
    now = time.time()
    print(f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int(now * 1000) % 1000:03d} {msg}", flush=True)


def serial_of(dev: pyudev.Device) -> str | None:
    d = dev if dev.device_type == "usb_device" else dev.find_parent("usb", "usb_device")
    if d is None:
        return None
    try:
        s = d.attributes.asstring("serial")
    except KeyError:
        return None
    devpaths[d.device_path] = s
    return s


def reconcile(serial: str) -> None:
    with lock:
        dev = next((d for d in attach.devices() if d["serial"] == serial), None)
        old = state.get(serial, [])
        if old:
            attach.sh(container, "rm -f " + " ".join(old)
                      + "; find /dev/dk /dev/ppk /dev/serial-dev -xtype l -delete 2>/dev/null || true")
        dt = (time.monotonic() - first_event.pop(serial, time.monotonic())) * 1000
        if dev is None:
            state[serial] = []
            log(f"{serial}: DISCONNECTED, removed {len(old)} nodes ({dt:.0f} ms after first event)")
            return
        attach.attach_dev(container, dev)
        state[serial] = [n["path"] for n in dev["nodes"]]
        log(f"{serial}: ATTACHED {dev['vidpid']} {state[serial]} ({dt:.0f} ms after first event)")


def schedule(serial: str) -> None:
    if serial in timers:
        timers[serial].cancel()
    else:
        first_event[serial] = time.monotonic()

    def fire() -> None:
        timers.pop(serial, None)
        reconcile(serial)

    timers[serial] = threading.Timer(0.3, fire)
    timers[serial].start()


def main() -> None:
    ctx = pyudev.Context()
    for d in ctx.list_devices(subsystem="usb", DEVTYPE="usb_device"):
        serial_of(d)
    for s in owned:
        reconcile(s)
    mon = pyudev.Monitor.from_netlink(ctx)
    mon.filter_by("usb")
    mon.filter_by("tty")
    log(f"watching {sorted(owned)} for container {container}")
    for dev in iter(mon.poll, None):
        if dev.action == "remove":
            s = next((v for k, v in devpaths.items() if dev.device_path.startswith(k)), None)
        else:
            s = serial_of(dev)
        if s in owned:
            log(f"udev {dev.action:6} {dev.subsystem:4} {dev.sys_name}")
            schedule(s)


if __name__ == "__main__":
    main()
