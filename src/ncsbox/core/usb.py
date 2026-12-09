"""USB device discovery, classification and mknod-based hot attach into containers.

Design notes (see docs/spikes.md §3, §7):
* Enumeration reads sysfs directly; major:minor always come from the `dev` attribute.
* Devices are identified by USB serial only: VID:PID and the bus device number change
  when a J-Link OB reboots into its bootloader for a firmware update.
* Attach = `mknod` (root exec, CAP_MKNOD) at the same /dev path as on the host, plus
  stable symlinks. Detach = remove nodes; open file descriptors keep working, so
  holders are found via /proc/*/fd (as the agent user) and can be killed.
* Hotplug: pyudev netlink monitor, debounced reconcile per serial.
"""

from __future__ import annotations

import json
import logging
import shlex
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .docker_backend import Backend, check, sh_script, write_file_cmd
from .models import AttachedDevice, ContainerMeta, DeviceNode, DeviceType, PpkConfig, utcnow
from .paths import ContainerDir, DockerNames
from .util import NcsboxError, atomic_write_text

log = logging.getLogger("ncsbox.usb")

LINK_DIRS = {DeviceType.DK: "/dev/dk", DeviceType.PPK2: "/dev/ppk", DeviceType.SERIAL: "/dev/serial-dev"}
POLICY_PATH = "/etc/ncsbox/ppk-policy.json"
DEBUG_INTERFACE_HINTS = ("cmsis-dap", "j-link", "jlink", "debug")


# --------------------------------------------------------------------------- device type table


class DeviceRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vid: str
    pid: str | None = None  # None = any PID of this vendor
    type: DeviceType | Literal["auto"]  # auto: dk if a debug interface exists, else serial
    note: str = ""
    data_interface: str | None = None  # PPK2: bInterfaceNumber of the protocol port


class DeviceTable(BaseModel):
    """Editable VID/PID → type table (~/NcsSandbox/device_types.json). First match wins."""

    model_config = ConfigDict(extra="forbid")
    rules: list[DeviceRule] = Field(
        default_factory=lambda: [
            DeviceRule(vid="1915", pid="c00a", type=DeviceType.PPK2, note="Power Profiler Kit II", data_interface="01"),
            DeviceRule(vid="1366", type=DeviceType.DK, note="SEGGER J-Link (incl. OB on Nordic DKs and bootloader)"),
            DeviceRule(vid="1915", type="auto", note="Nordic: DK if it exposes a debug interface, else serial"),
        ]
    )

    def match(self, vid: str, pid: str) -> DeviceRule | None:
        vid, pid = vid.lower(), pid.lower()
        return next((r for r in self.rules if r.vid.lower() == vid and r.pid in (None, pid)), None)

    @classmethod
    def load(cls, path: Path) -> DeviceTable:
        if not path.exists():
            t = cls()
            atomic_write_text(path, t.model_dump_json(indent=2) + "\n")
            return t
        return cls.model_validate_json(path.read_text())


# --------------------------------------------------------------------------- sysfs enumeration


@dataclass
class TtyInfo:
    name: str
    major: int
    minor: int
    interface: str  # bInterfaceNumber, e.g. "01"


@dataclass
class UsbDeviceInfo:
    sysfs_path: str
    vid: str
    pid: str
    serial: str
    product: str
    busnum: int
    devnum: int
    major: int
    minor: int
    ttys: list[TtyInfo] = field(default_factory=list)
    interface_names: list[str] = field(default_factory=list)

    @property
    def usb_node(self) -> str:
        return f"/dev/bus/usb/{self.busnum:03d}/{self.devnum:03d}"


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def _majmin(p: Path) -> tuple[int, int] | None:
    v = _read(p / "dev")
    if ":" not in v:
        return None
    a, b = v.split(":", 1)
    return int(a), int(b)


class SysfsEnumerator:
    """Lists USB devices with their tty children from /sys (root configurable for tests)."""

    def __init__(self, sys_root: Path = Path("/sys")) -> None:
        self.usb_root = sys_root / "bus" / "usb" / "devices"

    def list(self) -> list[UsbDeviceInfo]:
        out: list[UsbDeviceInfo] = []
        if not self.usb_root.exists():
            return out
        for d in sorted(self.usb_root.iterdir()):
            if ":" in d.name or not (d / "idVendor").exists():
                continue  # interfaces, not devices
            mm = _majmin(d)
            serial = _read(d / "serial")
            if mm is None or not serial:
                continue
            info = UsbDeviceInfo(
                sysfs_path=str(d.resolve()),
                vid=_read(d / "idVendor").lower(),
                pid=_read(d / "idProduct").lower(),
                serial=serial,
                product=_read(d / "product"),
                busnum=int(_read(d / "busnum") or 0),
                devnum=int(_read(d / "devnum") or 0),
                major=mm[0],
                minor=mm[1],
            )
            for iface in sorted(d.glob(f"{d.name}:*")):
                if name := _read(iface / "interface"):
                    info.interface_names.append(name)
                tty_dir = iface / "tty"
                for tty in sorted(tty_dir.iterdir()) if tty_dir.is_dir() else []:
                    if tmm := _majmin(tty):
                        info.ttys.append(TtyInfo(tty.name, tmm[0], tmm[1], _read(iface / "bInterfaceNumber")))
            info.ttys.sort(key=lambda t: t.interface)
            out.append(info)
        return out

    def find(self, serial: str) -> UsbDeviceInfo | None:
        return next((d for d in self.list() if d.serial == serial), None)


def classify(info: UsbDeviceInfo, table: DeviceTable) -> DeviceType | None:
    rule = table.match(info.vid, info.pid)
    if rule is None:
        return None
    if rule.type != "auto":
        return DeviceType(rule.type)
    names = " ".join(info.interface_names).lower()
    return DeviceType.DK if any(h in names for h in DEBUG_INTERFACE_HINTS) else DeviceType.SERIAL


def build_nodes(info: UsbDeviceInfo, dtype: DeviceType, table: DeviceTable) -> list[DeviceNode]:
    """Nodes to create in the container (same paths as host) and their stable links."""
    nodes = [DeviceNode(path=info.usb_node, major=info.major, minor=info.minor, kind="usb")]
    link_dir = LINK_DIRS[dtype]
    rule = table.match(info.vid, info.pid)
    data_if = rule.data_interface if rule else None
    for n, t in enumerate(info.ttys):
        if dtype is DeviceType.PPK2:
            link = f"{link_dir}/{info.serial}" if t.interface == data_if else None
        else:
            link = f"{link_dir}/{info.serial}-{n}"
        nodes.append(
            DeviceNode(
                path=f"/dev/{t.name}", major=t.major, minor=t.minor, kind="tty", interface=t.interface, link=link
            )
        )
    return nodes


def attach_script(nodes: list[DeviceNode]) -> str:
    lines = []
    for nd in nodes:
        p = shlex.quote(nd.path)
        lines += [
            f"mkdir -p $(dirname {p})",
            f"rm -f {p}",
            f"mknod -m 0660 {p} c {nd.major} {nd.minor}",
            f"chown agent {p}",
        ]
        if nd.link:
            lq = shlex.quote(nd.link)
            lines += [f"mkdir -p $(dirname {lq})", f"ln -sfn {p} {lq}"]
    return "\n".join(lines)


def detach_script(nodes: list[DeviceNode]) -> str:
    paths = " ".join(shlex.quote(n.path) for n in nodes)
    links = " ".join(shlex.quote(n.link) for n in nodes if n.link)
    return f"rm -f {paths} {links}".rstrip()


def holders_script(nodes: list[DeviceNode]) -> str:
    """Print 'pid<TAB>cmdline' for processes (visible to the caller) holding any of the nodes open.
    Works after the node was deleted: stat -L on /proc/PID/fd/N reaches the open inode."""
    want = " ".join(f"{n.major:x}:{n.minor:x}" for n in nodes)
    return (
        f'want=" {want} "\n'
        'for fd in /proc/[0-9]*/fd/*; do r=$(stat -L -c "%t:%T" "$fd" 2>/dev/null) || continue\n'
        '  case "$want" in *" $r "*) p=${fd#/proc/}; echo "${p%%/*}";; esac; done | sort -u |\n'
        'while read -r pid; do printf "%s\\t%s\\n" "$pid" "$(tr "\\0" " " < /proc/$pid/cmdline)"; done'
    )


# --------------------------------------------------------------------------- manager


@dataclass
class HostDevice:
    info: UsbDeviceInfo
    type: DeviceType | None
    owner: str | None


@dataclass
class Holder:
    pid: int
    cmdline: str


OwnerLookup = Callable[[], dict[str, str]]  # serial -> owning container name


class UsbManager:
    def __init__(
        self, backend: Backend, table: DeviceTable, owners: OwnerLookup, enumerator: SysfsEnumerator | None = None
    ) -> None:
        self.b = backend
        self.table = table
        self.owners = owners
        self.enum = enumerator or SysfsEnumerator()

    def scan(self) -> list[HostDevice]:
        own = self.owners()
        return [HostDevice(i, classify(i, self.table), own.get(i.serial)) for i in self.enum.list()]

    # -- attach / detach
    def attach(
        self, meta: ContainerMeta, serial: str, ppk: PpkConfig | None = None, allow_unknown: bool = False
    ) -> AttachedDevice:
        """Create nodes in the (running) container and return the device record. Caller persists meta."""
        owner = self.owners().get(serial)
        if owner and owner != meta.name:
            raise NcsboxError(f"Device {serial} is attached to container '{owner}'")
        info = self.enum.find(serial)
        if info is None:
            raise NcsboxError(f"No USB device with serial {serial} is connected")
        dtype = classify(info, self.table)
        if dtype is None:
            if not allow_unknown:
                raise NcsboxError(
                    f"{info.vid}:{info.pid} ({info.product}) is not a known Nordic/SEGGER device",
                    details="Use the advanced option to attach an arbitrary USB serial device.",
                )
            dtype = DeviceType.SERIAL
        if dtype is DeviceType.PPK2 and ppk is None:
            raise NcsboxError("Attaching a PPK2 requires a PPK configuration (policy, VDD, measurement setup)")
        nodes = build_nodes(info, dtype, self.table)
        self._exec_root(meta.name, attach_script(nodes), f"attach {serial}")
        return AttachedDevice(
            type=dtype,
            serial=serial,
            product=info.product,
            vid=info.vid,
            pid=info.pid,
            sysfs_path=info.sysfs_path,
            nodes=nodes,
            connected=True,
            ppk=ppk if dtype is DeviceType.PPK2 else None,
        )

    def detach(self, meta: ContainerMeta, dev: AttachedDevice) -> list[Holder]:
        """Remove nodes; return processes still holding the device open (they keep access)."""
        holders = self.holders(meta.name, dev.nodes)
        if dev.nodes:
            self._exec_root(meta.name, detach_script(dev.nodes), f"detach {dev.serial}")
        return holders

    def holders(self, container: str, nodes: list[DeviceNode]) -> list[Holder]:
        if not nodes:
            return []
        r = self.b.exec(DockerNames(container).container, sh_script(holders_script(nodes)), user="agent")
        out = []
        for line in r.output.splitlines():
            pid, _, cmd = line.partition("\t")
            if pid.isdigit():
                out.append(Holder(int(pid), cmd.strip()))
        return out

    def kill_holders(self, container: str, holders: list[Holder]) -> None:
        if holders:
            pids = " ".join(str(h.pid) for h in holders)
            self.b.exec(
                DockerNames(container).container,
                sh_script(f"kill {pids} 2>/dev/null; sleep 1; kill -9 {pids} 2>/dev/null; true"),
                user="agent",
            )

    def reconcile(self, meta: ContainerMeta, dev: AttachedDevice) -> AttachedDevice:
        """Bring container nodes in line with the host after (re)enumeration or unplug."""
        old = dev.nodes
        info = self.enum.find(dev.serial)
        if old:
            self._exec_root(meta.name, detach_script(old), f"reconcile-remove {dev.serial}")
        if info is None:
            return dev.model_copy(update={"connected": False, "nodes": []})
        dtype = classify(info, self.table) or dev.type
        nodes = build_nodes(info, dtype, self.table)
        self._exec_root(meta.name, attach_script(nodes), f"reconcile-attach {dev.serial}")
        return dev.model_copy(
            update={
                "connected": True,
                "nodes": nodes,
                "vid": info.vid,
                "pid": info.pid,
                "product": info.product,
                "sysfs_path": info.sysfs_path,
            }
        )

    def _exec_root(self, container: str, script: str, what: str) -> None:
        check(self.b.exec(DockerNames(container).container, sh_script(script), user="root"), what)

    # -- files the in-container helpers read
    def write_device_files(self, meta: ContainerMeta, cdir: ContainerDir) -> None:
        """home/.ncsbox/devices.json (host write) + /etc/ncsbox/ppk-policy.json (root exec, agent can't edit)."""
        atomic_write_text(cdir.devices_json, devices_json(meta) + "\n")
        if self.b.status(DockerNames(meta.name).container) == "running":
            self._exec_root(meta.name, write_file_cmd(POLICY_PATH, ppk_policy_json(meta)), "write ppk policy")


def devices_json(meta: ContainerMeta) -> str:
    return json.dumps(
        {
            "updated": utcnow().isoformat(),
            "devices": [
                {
                    "type": d.type.value,
                    "serial": d.serial,
                    "product": d.product,
                    "connected": d.connected,
                    "nodes": [
                        {"path": n.path, "link": n.link, "kind": n.kind, "interface": n.interface} for n in d.nodes
                    ],
                    **({"ppk": d.ppk.model_dump(mode="json")} if d.ppk else {}),
                }
                for d in meta.devices
            ],
        },
        indent=2,
    )


def ppk_policy_json(meta: ContainerMeta) -> str:
    pol = {}
    for d in meta.devices:
        if d.ppk is None:
            continue
        data_port = next((n.path for n in d.nodes if n.kind == "tty" and n.link), None)
        pol[d.serial] = {
            **d.ppk.model_dump(mode="json"),
            "data_port": data_port,
            "link": f"/dev/ppk/{d.serial}",
            "source_allowed": d.ppk.source_allowed,
        }
    return json.dumps({"version": 1, "devices": pol}, indent=2) + "\n"


# --------------------------------------------------------------------------- hotplug


HotplugAction = Literal["changed", "removed"]


class HotplugMonitor:
    """Watches udev and calls `on_change(serial)` once per burst (debounced) for watched serials."""

    def __init__(
        self, on_change: Callable[[str], None], watched: Callable[[], set[str]], debounce_s: float = 0.3
    ) -> None:
        self.on_change = on_change
        self.watched = watched
        self.debounce_s = debounce_s
        self._timers: dict[str, threading.Timer] = {}
        self._devpaths: dict[str, str] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        import pyudev

        ctx = pyudev.Context()
        for d in ctx.list_devices(subsystem="usb", DEVTYPE="usb_device"):
            self._learn(d)
        mon = pyudev.Monitor.from_netlink(ctx)
        mon.filter_by("usb")
        mon.filter_by("tty")
        mon.start()

        def run() -> None:
            while not self._stop.is_set():
                dev = mon.poll(timeout=0.5)
                if dev is not None:
                    serial = self._learn(dev) if dev.action != "remove" else None
                    self.handle(dev.action or "", dev.device_path, serial)

        self._thread = threading.Thread(target=run, name="ncsbox-hotplug", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for t in self._timers.values():
            t.cancel()

    def _learn(self, dev: Any) -> str | None:
        d = dev if getattr(dev, "device_type", None) == "usb_device" else dev.find_parent("usb", "usb_device")
        if d is None:
            return None
        try:
            s: str = d.attributes.asstring("serial")
        except KeyError:
            return None
        self._devpaths[d.device_path] = s
        return s

    def handle(self, action: str, devpath: str, serial: str | None) -> None:
        """Entry point for one udev event (also used by tests)."""
        if serial is None:  # remove events: sysfs gone, resolve from learned devpaths
            serial = next((v for k, v in self._devpaths.items() if devpath.startswith(k)), None)
        if serial is None or serial not in self.watched():
            return
        if t := self._timers.get(serial):
            t.cancel()

        def fire(s: str = serial) -> None:
            self._timers.pop(s, None)
            try:
                self.on_change(s)
            except Exception:
                log.exception("hotplug reconcile failed for %s", s)

        self._timers[serial] = threading.Timer(self.debounce_s, fire)
        self._timers[serial].daemon = True
        self._timers[serial].start()


def wait_for(pred: Callable[[], bool], timeout: float, interval: float = 0.05) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return pred()
