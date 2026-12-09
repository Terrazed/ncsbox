from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from conftest import FakeBackend, FakeSysfs

from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.models import AppSource, ContainerMeta, DeviceType, PpkConfig
from ncsbox.core.paths import ContainerDir
from ncsbox.core.usb import (
    DeviceRule,
    DeviceTable,
    HotplugMonitor,
    SysfsEnumerator,
    UsbManager,
    attach_script,
    build_nodes,
    classify,
    devices_json,
    holders_script,
    ppk_policy_json,
)
from ncsbox.core.util import NcsboxError

PPK = PpkConfig(ampere_vdd_mv=1800, measurement_setup="nRF54L15 DK P6")


def meta(name: str = "demo") -> ContainerMeta:
    return ContainerMeta(
        name=name, image_tag="i", app_source=AppSource(kind="empty"), sdk_active="v3.4.2", sdk_versions=["v3.4.2"]
    )


def mgr(backend: FakeBackend, sysfs: FakeSysfs, owners: dict[str, str] | None = None) -> UsbManager:
    backend.states["ncsbox-demo"] = "running"
    return UsbManager(backend, DeviceTable(), lambda: dict(owners or {}), SysfsEnumerator(sysfs.root))


def test_enumerate_reads_sysfs(sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sysfs.add_ppk()
    sysfs.add("1-2", "046d", "c52b", "XYZ", "Mouse", 1, 3)
    devs = {d.serial: d for d in SysfsEnumerator(sysfs.root).list()}
    dk = devs["001057700560"]
    assert (dk.major, dk.minor) == (189, 269)  # read from `dev`, matches phase-1 observation
    assert dk.usb_node == "/dev/bus/usb/003/014"
    assert [(t.name, t.minor, t.interface) for t in dk.ttys] == [("ttyACM2", 2, "00"), ("ttyACM3", 3, "02")]
    assert len(devs) == 3


def test_skips_devices_without_serial(sysfs: FakeSysfs) -> None:
    d = sysfs.add("1-1", "1d6b", "0002", "S", "hub", 1, 1)
    (d / "serial").unlink()
    assert SysfsEnumerator(sysfs.root).list() == []


def test_classify(sysfs: FakeSysfs) -> None:
    t = DeviceTable()
    sysfs.add_dk()
    sysfs.add_ppk()
    sysfs.add("1-3", "1915", "520f", "CDAP", "nRF DK", 1, 4, interfaces={"00": "CMSIS-DAP v2"})
    sysfs.add("1-4", "1915", "521f", "SER", "nRF USB CDC", 1, 5, interfaces={"00": "CDC ACM"})
    sysfs.add("1-5", "0483", "5740", "ST", "other", 1, 6)
    kinds = {d.serial: classify(d, t) for d in SysfsEnumerator(sysfs.root).list()}
    assert kinds == {
        "001057700560": DeviceType.DK,
        "C0B17C3EEC75": DeviceType.PPK2,
        "CDAP": DeviceType.DK,
        "SER": DeviceType.SERIAL,
        "ST": None,
    }


def test_table_roundtrip_and_editable(tmp_path: Path) -> None:
    p = tmp_path / "device_types.json"
    t = DeviceTable.load(p)
    assert p.exists() and t.match("1915", "C00A") is not None
    data = json.loads(p.read_text())
    data["rules"].insert(0, {"vid": "0483", "pid": None, "type": "serial", "note": "ST"})
    p.write_text(json.dumps(data))
    assert DeviceTable.load(p).match("0483", "5740") == DeviceRule(vid="0483", type=DeviceType.SERIAL, note="ST")


def test_build_nodes_links(sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sysfs.add_ppk()
    t = DeviceTable()
    e = SysfsEnumerator(sysfs.root)
    dk = build_nodes(e.find("001057700560"), DeviceType.DK, t)  # type: ignore[arg-type]
    assert [(n.path, n.link) for n in dk] == [
        ("/dev/bus/usb/003/014", None),
        ("/dev/ttyACM2", "/dev/dk/001057700560-0"),
        ("/dev/ttyACM3", "/dev/dk/001057700560-1"),
    ]
    ppk = build_nodes(e.find("C0B17C3EEC75"), DeviceType.PPK2, t)  # type: ignore[arg-type]
    # only the protocol port (interface 01) gets /dev/ppk/<serial>
    assert [(n.path, n.link) for n in ppk if n.kind == "tty"] == [
        ("/dev/ttyACM0", "/dev/ppk/C0B17C3EEC75"),
        ("/dev/ttyACM1", None),
    ]


def test_attach_script_uses_sysfs_numbers(sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    nodes = build_nodes(SysfsEnumerator(sysfs.root).find("001057700560"), DeviceType.DK, DeviceTable())  # type: ignore[arg-type]
    s = attach_script(nodes)
    assert "mknod -m 0660 /dev/bus/usb/003/014 c 189 269" in s
    assert "mknod -m 0660 /dev/ttyACM3 c 166 3" in s
    assert "chown agent /dev/ttyACM3" in s
    assert "ln -sfn /dev/ttyACM3 /dev/dk/001057700560-1" in s


def test_attach_runs_as_root_and_records_device(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    dev = mgr(backend, sysfs).attach(meta(), "001057700560")
    assert dev.type is DeviceType.DK and len(dev.nodes) == 3
    assert backend.execs[-1].user == "root" and backend.execs[-1].container == "ncsbox-demo"


def test_attach_exclusive(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    with pytest.raises(NcsboxError, match="attached to container 'other'"):
        mgr(backend, sysfs, {"001057700560": "other"}).attach(meta(), "001057700560")


def test_attach_errors(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_ppk()
    sysfs.add("1-5", "0483", "5740", "ST", "other", 1, 6)
    m = mgr(backend, sysfs)
    with pytest.raises(NcsboxError, match="No USB device"):
        m.attach(meta(), "NOPE")
    with pytest.raises(NcsboxError, match="PPK configuration"):
        m.attach(meta(), "C0B17C3EEC75")
    with pytest.raises(NcsboxError, match="not a known"):
        m.attach(meta(), "ST")
    assert m.attach(meta(), "ST", allow_unknown=True).type is DeviceType.SERIAL
    assert m.attach(meta(), "C0B17C3EEC75", PPK).ppk == PPK


def test_reconcile_after_reenumeration(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    """J-Link OB firmware update: 1069 dev14 → bootloader 0101 dev15 (no ttys) → 1069 dev16."""
    sysfs.add_dk(dev=14)
    m = mgr(backend, sysfs)
    dev = m.attach(meta(), "001057700560")
    sysfs.remove("3-1.3.3")
    sysfs.add_dk(dev=15, pid="0101", ttys=False)
    dev = m.reconcile(meta(), dev)
    assert dev.pid == "0101" and [n.path for n in dev.nodes] == ["/dev/bus/usb/003/015"]
    assert "rm -f /dev/bus/usb/003/014 /dev/ttyACM2 /dev/ttyACM3" in backend.execs[-2].script
    sysfs.remove("3-1.3.3")
    sysfs.add_dk(dev=16)
    dev = m.reconcile(meta(), dev)
    assert dev.connected and dev.pid == "1069" and dev.nodes[0].path == "/dev/bus/usb/003/016"
    assert dev.nodes[0].minor == 271


def test_reconcile_unplugged(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    m = mgr(backend, sysfs)
    dev = m.attach(meta(), "001057700560")
    sysfs.remove("3-1.3.3")
    dev = m.reconcile(meta(), dev)
    assert not dev.connected and dev.nodes == []


def test_detach_reports_holders(backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    m = mgr(backend, sysfs)
    dev = m.attach(meta(), "001057700560")

    def handler(call):  # type: ignore[no-untyped-def]
        if "stat -L" in call.script:
            assert call.user == "agent"
            return ExecResult(0, "4242\tpicocom -b 115200 /dev/ttyACM3 \n")
        return ExecResult(0, "")

    backend.exec_handler = handler
    holders = m.detach(meta(), dev)
    assert [(h.pid, h.cmdline) for h in holders] == [(4242, "picocom -b 115200 /dev/ttyACM3")]
    assert "rm -f /dev/bus/usb/003/014 /dev/ttyACM2 /dev/ttyACM3" in backend.execs[-1].script


def test_holders_script_matches_hex_majmin(sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    nodes = build_nodes(SysfsEnumerator(sysfs.root).find("001057700560"), DeviceType.DK, DeviceTable())  # type: ignore[arg-type]
    s = holders_script(nodes)
    assert 'want=" bd:10d a6:2 a6:3 "' in s  # 189:269 → bd:10d, 166:2 → a6:2


def test_device_files(backend: FakeBackend, sysfs: FakeSysfs, tmp_path: Path) -> None:
    sysfs.add_ppk()
    m = mgr(backend, sysfs)
    mt = meta()
    mt.devices.append(m.attach(mt, "C0B17C3EEC75", PPK))
    cdir = ContainerDir(tmp_path / "c")
    m.write_device_files(mt, cdir)
    dj = json.loads(cdir.devices_json.read_text())
    assert dj["devices"][0]["ppk"]["measurement_setup"] == "nRF54L15 DK P6"
    pol = json.loads(ppk_policy_json(mt))["devices"]["C0B17C3EEC75"]
    assert pol["data_port"] == "/dev/ttyACM0" and pol["source_allowed"] is False
    assert backend.execs[-1].user == "root" and "/etc/ncsbox/ppk-policy.json" in backend.execs[-1].script
    assert json.loads(devices_json(mt))["devices"][0]["nodes"][1]["link"] == "/dev/ppk/C0B17C3EEC75"


def test_hotplug_debounce_and_remove_resolution() -> None:
    fired: list[str] = []
    done = threading.Event()

    def on_change(s: str) -> None:
        fired.append(s)
        done.set()

    mon = HotplugMonitor(on_change, lambda: {"001057700560"}, debounce_s=0.05)
    mon._devpaths["/devices/pci/usb3/3-1/3-1.3/3-1.3.3"] = "001057700560"
    # remove events carry no serial: resolved via learned devpath prefix
    mon.handle("remove", "/devices/pci/usb3/3-1/3-1.3/3-1.3.3/3-1.3.3:1.0/tty/ttyACM2", None)
    for _ in range(10):
        mon.handle("add", "/devices/pci/usb3/3-1/3-1.3/3-1.3.3", "001057700560")
    mon.handle("add", "/devices/other", "UNWATCHED")
    assert done.wait(2)
    threading.Event().wait(0.15)
    assert fired == ["001057700560"]  # one reconcile for the whole burst
