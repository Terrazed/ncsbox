"""Shared fixtures: a recording fake Docker backend, a fake sysfs tree, fake credentials."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ncsbox.core.container import Sandbox
from ncsbox.core.credentials import CredentialKind, Credentials
from ncsbox.core.docker_backend import ContainerSpec, ExecResult, Resource
from ncsbox.core.models import LibraryIndex, SdkVersion, ToolchainEntry
from ncsbox.core.paths import DataRoot
from ncsbox.core.util import save_model


@dataclass
class ExecCall:
    container: str
    cmd: list[str]
    user: str
    env: dict[str, str] | None

    @property
    def script(self) -> str:
        return self.cmd[-1] if self.cmd[:2] == ["sh", "-ec"] else " ".join(self.cmd)


@dataclass
class FakeBackend:
    images: set[str] = field(default_factory=lambda: {"ncsbox-agent:test", "ncsbox-proxy:test"})
    networks: dict[str, dict[str, Any]] = field(default_factory=dict)
    containers: dict[str, ContainerSpec] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    connections: list[tuple[str, str]] = field(default_factory=list)
    execs: list[ExecCall] = field(default_factory=list)
    exec_handler: Callable[[ExecCall], ExecResult] | None = None
    fail_on: set[str] = field(default_factory=set)
    log_text: dict[str, str] = field(default_factory=dict)
    builds: list[tuple[Path, str, dict[str, str]]] = field(default_factory=list)

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail_on:
            raise RuntimeError(f"injected failure: {op}")

    def ping(self) -> None: ...

    def image_exists(self, tag: str) -> bool:
        return tag in self.images

    def build_image(self, context: Path, tag: str, buildargs: dict[str, str], on_log: Callable[[str], None]) -> None:
        self.builds.append((context, tag, buildargs))
        self.images.add(tag)
        on_log("built")

    def network_exists(self, name: str) -> bool:
        return name in self.networks

    def create_network(self, name: str, internal: bool, labels: dict[str, str]) -> None:
        self._maybe_fail("create_network")
        self.networks[name] = {"internal": internal, "labels": labels}

    def remove_network(self, name: str) -> None:
        self.networks.pop(name, None)

    def connect(self, network: str, container: str, aliases: list[str] | None = None) -> None:
        self.connections.append((network, container))

    def disconnect(self, network: str, container: str) -> None:
        self.connections = [c for c in self.connections if c != (network, container)]

    def create_container(self, spec: ContainerSpec) -> str:
        self._maybe_fail("create_container")
        self.containers[spec.name] = spec
        self.states[spec.name] = "created"
        return f"id-{spec.name}"

    def start(self, name: str) -> None:
        self._maybe_fail("start")
        self.states[name] = "running"

    def stop(self, name: str, timeout: int = 10) -> None:
        if name in self.states:
            self.states[name] = "exited"

    def remove(self, name: str) -> None:
        self.containers.pop(name, None)
        self.states.pop(name, None)

    def status(self, name: str) -> str:
        return self.states.get(name, "missing")

    def exec(
        self,
        name: str,
        cmd: list[str],
        user: str = "agent",
        env: dict[str, str] | None = None,
        detach: bool = False,
        workdir: str | None = None,
    ) -> ExecResult:
        call = ExecCall(name, cmd, user, env)
        self.execs.append(call)
        if self.exec_handler:
            return self.exec_handler(call)
        if "has-session" in call.script:
            return ExecResult(1, "")
        return ExecResult(0, "")

    def logs(self, name: str, since: int | None = None, tail: int | None = None) -> str:
        return self.log_text.get(name, "")

    def list_resources(self) -> list[Resource]:
        out = [Resource("container", n, s.labels, self.states.get(n, "")) for n, s in self.containers.items()]
        out += [Resource("network", n, d["labels"]) for n, d in self.networks.items()]
        return out

    run_output: dict[str, list[str]] = field(default_factory=dict)  # container -> log lines
    run_exit: dict[str, int] = field(default_factory=dict)
    on_run: Callable[[ContainerSpec], None] | None = None

    def network_internal(self, name: str) -> bool | None:
        return self.networks[name]["internal"] if name in self.networks else None

    def labels(self, name: str) -> dict[str, str] | None:
        return dict(self.containers[name].labels) if name in self.containers else None

    def image_of(self, name: str) -> str | None:
        return self.containers[name].image if name in self.containers else None

    def follow_logs(self, name: str) -> Iterator[str]:
        if self.on_run and name in self.containers:
            self.on_run(self.containers[name])
        yield from self.run_output.get(name, [])

    def wait(self, name: str) -> int:
        return self.run_exit.get(name, 0)

    def scripts(self, user: str | None = None) -> list[str]:
        return [e.script for e in self.execs if user is None or e.user == user]


class FakeCredentials(Credentials):
    def __init__(self, values: dict[CredentialKind, str] | None = None) -> None:
        super().__init__("ncsbox-test")
        self.values = values if values is not None else {CredentialKind.OAUTH_TOKEN: "sk-ant-oat01-test"}

    def get(self, kind: CredentialKind) -> str | None:
        return self.values.get(kind)

    def set(self, kind: CredentialKind, value: str) -> None:
        self.values[kind] = value


# ------------------------------------------------------------------------------------- fake sysfs


class FakeSysfs:
    """Builds /sys/bus/usb/devices/<port>[:<cfg>.<if>/tty/<ttyX>] trees like the real kernel layout."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.devices = root / "bus" / "usb" / "devices"
        self.devices.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        port: str,
        vid: str,
        pid: str,
        serial: str,
        product: str,
        bus: int,
        dev: int,
        ttys: list[tuple[str, int, str]] = (),
        interfaces: dict[str, str] | None = None,
    ) -> Path:
        """ttys: (name, minor, bInterfaceNumber); usb minor = (bus-1)*128 + dev-1 like the kernel."""
        d = self.devices / port
        d.mkdir(parents=True, exist_ok=True)
        for k, v in dict(
            idVendor=vid,
            idProduct=pid,
            serial=serial,
            product=product,
            busnum=str(bus),
            devnum=str(dev),
            dev=f"189:{(bus - 1) * 128 + dev - 1}",
        ).items():
            (d / k).write_text(v + "\n")
        for name, minor, iface in ttys:
            i = d / f"{port}:1.{int(iface)}"
            (i / "tty" / name).mkdir(parents=True, exist_ok=True)
            (i / "bInterfaceNumber").write_text(iface + "\n")
            (i / "tty" / name / "dev").write_text(f"166:{minor}\n")
        for iface, name in (interfaces or {}).items():
            i = d / f"{port}:1.{int(iface)}"
            i.mkdir(parents=True, exist_ok=True)
            (i / "bInterfaceNumber").write_text(iface + "\n")
            (i / "interface").write_text(name + "\n")
        return d

    def remove(self, port: str) -> None:
        import shutil

        shutil.rmtree(self.devices / port)

    def add_dk(self, dev: int = 14, pid: str = "1069", ttys: bool = True) -> Path:
        return self.add(
            "3-1.3.3",
            "1366",
            pid,
            "001057700560",
            "J-Link",
            3,
            dev,
            [("ttyACM2", 2, "00"), ("ttyACM3", 3, "02")] if ttys else [],
        )

    def add_ppk(self) -> Path:
        return self.add(
            "3-1.3.2", "1915", "c00a", "C0B17C3EEC75", "PPK2", 3, 13, [("ttyACM0", 0, "01"), ("ttyACM1", 1, "03")]
        )


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real ~/.local/state/ncsbox (host-wide device registry, logs) from tests."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture
def sysfs(tmp_path: Path) -> FakeSysfs:
    return FakeSysfs(tmp_path / "sys")


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


def make_library(data: DataRoot, versions: dict[str, str]) -> None:
    """versions: {ncs version: toolchain id}; creates minimal dirs + library.json."""
    idx = LibraryIndex()
    for v, tid in versions.items():
        (data.ncs / v / "zephyr").mkdir(parents=True, exist_ok=True)
        (data.toolchains / tid).mkdir(parents=True, exist_ok=True)
        (data.toolchains / tid / "environment.json").write_text('{"env_vars": []}')
        idx.versions[v] = SdkVersion(version=v, toolchain_id=tid, source_path=Path("/src") / v)
        idx.toolchains[tid] = ToolchainEntry(id=tid, source_path=Path("/src/tc") / tid)
    save_model(data.library_index, idx)


@pytest.fixture
def sandbox(tmp_path: Path, backend: FakeBackend, sysfs: FakeSysfs) -> Sandbox:
    data = DataRoot(tmp_path / "NcsSandbox")
    sb = Sandbox(data, backend, FakeCredentials())
    sb.cfg.image_tag = "ncsbox-agent:test"
    sb.cfg.proxy_image_tag = "ncsbox-proxy:test"
    sb.save_config()
    from ncsbox.core.usb import SysfsEnumerator

    sb.usb.enum = SysfsEnumerator(sysfs.root)
    make_library(data, {"v3.4.2": "197d1ad490", "v3.4.1": "8285d8ad56"})
    return sb


@pytest.fixture
def app_dir(tmp_path: Path) -> Path:
    a = tmp_path / "myapp"
    (a / "src").mkdir(parents=True)
    (a / "src" / "main.c").write_text("int main(void) { return 0; }\n")
    (a / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n")
    (a / "build" / "zephyr").mkdir(parents=True)
    (a / "build" / "zephyr" / "zephyr.elf").write_text("junk")
    return a


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def events_file(path: Path, *names: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for i, n in enumerate(names):
            f.write(json.dumps({"ts": i, "event": n}) + "\n")


def find(pattern: str, scripts: list[str]) -> list[str]:
    return [s for s in scripts if re.search(pattern, s)]
