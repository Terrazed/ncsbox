"""Thin, mockable wrapper over the Docker SDK: only the calls ncsbox needs."""

from __future__ import annotations

import base64
import contextlib
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from .paths import LABEL
from .util import NcsboxError

Status = Literal["running", "exited", "created", "paused", "restarting", "removing", "dead", "missing"]


@dataclass
class Mount:
    source: Path
    target: str
    read_only: bool = False


@dataclass
class ContainerSpec:
    name: str
    image: str
    hostname: str
    labels: dict[str, str]
    network: str
    user: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    mounts: list[Mount] = field(default_factory=list)
    cap_add: list[str] = field(default_factory=list)
    cap_drop: list[str] = field(default_factory=list)
    security_opt: list[str] = field(default_factory=list)
    device_cgroup_rules: list[str] = field(default_factory=list)
    cpus: float | None = None
    memory_bytes: int | None = None
    pids_limit: int | None = None
    command: list[str] | None = None


@dataclass
class ExecResult:
    exit_code: int
    output: str


@dataclass
class Resource:
    kind: Literal["container", "network"]
    name: str
    labels: dict[str, str]
    status: str = ""


class Backend(Protocol):
    def ping(self) -> None: ...
    def image_exists(self, tag: str) -> bool: ...
    def build_image(
        self, context: Path, tag: str, buildargs: dict[str, str], on_log: Callable[[str], None]
    ) -> None: ...
    def network_exists(self, name: str) -> bool: ...
    def create_network(self, name: str, internal: bool, labels: dict[str, str]) -> None: ...
    def remove_network(self, name: str) -> None: ...
    def connect(self, network: str, container: str, aliases: list[str] | None = None) -> None: ...
    def disconnect(self, network: str, container: str) -> None: ...
    def create_container(self, spec: ContainerSpec) -> str: ...
    def start(self, name: str) -> None: ...
    def stop(self, name: str, timeout: int = 10) -> None: ...
    def remove(self, name: str) -> None: ...
    def status(self, name: str) -> Status: ...
    def exec(
        self,
        name: str,
        cmd: list[str],
        user: str = "agent",
        env: dict[str, str] | None = None,
        detach: bool = False,
        workdir: str | None = None,
    ) -> ExecResult: ...
    def logs(self, name: str, since: int | None = None, tail: int | None = None) -> str: ...
    def list_resources(self) -> list[Resource]: ...
    def follow_logs(self, name: str) -> Iterator[str]: ...
    def network_internal(self, name: str) -> bool | None: ...
    def labels(self, name: str) -> dict[str, str] | None: ...
    def image_of(self, name: str) -> str | None: ...
    def wait(self, name: str) -> int: ...


def sh_script(script: str) -> list[str]:
    return ["sh", "-ec", script]


def write_file_cmd(path: str, content: str, mode: str = "0644") -> str:
    """Shell snippet writing `content` to `path` without stdin (base64 in argv)."""
    b64 = base64.b64encode(content.encode()).decode()
    q = shlex.quote(path)
    return f"mkdir -p $(dirname {q}) && echo {b64} | base64 -d > {q}.tmp && chmod {mode} {q}.tmp && mv {q}.tmp {q}"


class DockerBackend:
    """Backend implementation on the official `docker` SDK."""

    def __init__(self, client: Any | None = None) -> None:
        import docker  # imported lazily so headless tests don't need a daemon
        import docker.errors

        self._errors = docker.errors
        try:
            self.client = client or docker.from_env()
        except docker.errors.DockerException as e:
            raise NcsboxError(
                "Docker is not reachable",
                details=f"{e}\nIs the daemon running and is your user in the 'docker' group?",
            ) from e

    # -- general
    def ping(self) -> None:
        self.client.ping()

    def image_exists(self, tag: str) -> bool:
        try:
            self.client.images.get(tag)
            return True
        except self._errors.ImageNotFound:
            return False

    def build_image(self, context: Path, tag: str, buildargs: dict[str, str], on_log: Callable[[str], None]) -> None:
        stream: Iterator[dict[str, Any]] = self.client.api.build(
            path=str(context), tag=tag, buildargs=buildargs, rm=True, decode=True, labels={LABEL: "1"}
        )
        for chunk in stream:
            if "stream" in chunk:
                on_log(chunk["stream"].rstrip("\n"))
            elif "status" in chunk:
                on_log(chunk["status"])
            elif "error" in chunk:
                raise NcsboxError(f"Image build failed: {tag}", details=chunk["error"])

    # -- networks
    def network_exists(self, name: str) -> bool:
        try:
            self.client.networks.get(name)
            return True
        except self._errors.NotFound:
            return False

    def create_network(self, name: str, internal: bool, labels: dict[str, str]) -> None:
        self.client.networks.create(name, driver="bridge", internal=internal, labels=labels)

    def remove_network(self, name: str) -> None:
        with contextlib.suppress(self._errors.NotFound):
            self.client.networks.get(name).remove()

    def connect(self, network: str, container: str, aliases: list[str] | None = None) -> None:
        self.client.networks.get(network).connect(container, aliases=aliases)

    def disconnect(self, network: str, container: str) -> None:
        try:
            self.client.networks.get(network).disconnect(container, force=True)
        except self._errors.NotFound:
            pass
        except self._errors.APIError as e:
            if "is not connected" not in str(e):
                raise

    # -- containers
    def create_container(self, spec: ContainerSpec) -> str:
        from docker.types import Mount as DMount

        kwargs: dict[str, Any] = dict(
            image=spec.image,
            name=spec.name,
            hostname=spec.hostname,
            labels=spec.labels,
            network=spec.network,
            environment=spec.env,
            mounts=[DMount(m.target, str(m.source), type="bind", read_only=m.read_only) for m in spec.mounts],
            cap_add=spec.cap_add or None,
            cap_drop=spec.cap_drop or None,
            security_opt=spec.security_opt or None,
            device_cgroup_rules=spec.device_cgroup_rules or None,
            detach=True,
        )
        if spec.user:
            kwargs["user"] = spec.user
        if spec.cpus:
            kwargs["nano_cpus"] = int(spec.cpus * 1e9)
        if spec.memory_bytes:
            kwargs["mem_limit"] = spec.memory_bytes
        if spec.pids_limit:
            kwargs["pids_limit"] = spec.pids_limit
        if spec.command:
            kwargs["command"] = spec.command
        c = self.client.containers.create(**kwargs)
        return str(c.id)

    def start(self, name: str) -> None:
        self.client.containers.get(name).start()

    def stop(self, name: str, timeout: int = 10) -> None:
        with contextlib.suppress(self._errors.NotFound):
            self.client.containers.get(name).stop(timeout=timeout)

    def remove(self, name: str) -> None:
        with contextlib.suppress(self._errors.NotFound):
            self.client.containers.get(name).remove(force=True)

    def status(self, name: str) -> Status:
        try:
            return cast(Status, self.client.containers.get(name).status)
        except self._errors.NotFound:
            return "missing"

    def exec(
        self,
        name: str,
        cmd: list[str],
        user: str = "agent",
        env: dict[str, str] | None = None,
        detach: bool = False,
        workdir: str | None = None,
    ) -> ExecResult:
        try:
            c = self.client.containers.get(name)
        except self._errors.NotFound as e:
            raise NcsboxError(f"Container {name} does not exist") from e
        r = c.exec_run(cmd, user=user, environment=env, detach=detach, workdir=workdir, demux=False)
        out = r.output.decode(errors="replace") if isinstance(r.output, bytes) else ""
        return ExecResult(exit_code=r.exit_code if r.exit_code is not None else 0, output=out)

    def logs(self, name: str, since: int | None = None, tail: int | None = None) -> str:
        try:
            c = self.client.containers.get(name)
        except self._errors.NotFound:
            return ""
        kw: dict[str, Any] = {"stdout": True, "stderr": True}
        if since:
            kw["since"] = since
        if tail:
            kw["tail"] = tail
        data: bytes = c.logs(**kw)
        return data.decode(errors="replace")

    def network_internal(self, name: str) -> bool | None:
        """None if the network does not exist."""
        try:
            return bool(self.client.networks.get(name).attrs.get("Internal"))
        except self._errors.NotFound:
            return None

    def labels(self, name: str) -> dict[str, str] | None:
        """Container labels, None if the container does not exist."""
        try:
            return dict(self.client.containers.get(name).labels)
        except self._errors.NotFound:
            return None

    def image_of(self, name: str) -> str | None:
        try:
            return str(self.client.containers.get(name).attrs["Config"]["Image"])
        except self._errors.NotFound:
            return None

    def follow_logs(self, name: str) -> Iterator[str]:
        """Yield output lines of a running container until it exits."""
        c = self.client.containers.get(name)
        buf = b""
        for chunk in c.logs(stream=True, follow=True, stdout=True, stderr=True):
            buf += chunk
            *lines, buf = buf.replace(b"\r", b"\n").split(b"\n")
            for line in lines:
                if line.strip():
                    yield line.decode(errors="replace")
        if buf.strip():
            yield buf.decode(errors="replace")

    def wait(self, name: str) -> int:
        try:
            return int(self.client.containers.get(name).wait().get("StatusCode", 1))
        except self._errors.NotFound:
            return 1

    def list_resources(self) -> list[Resource]:
        flt: dict[str, str | list[str] | bool] = {"label": f"{LABEL}=1"}
        res = [
            Resource("container", str(c.name), dict(c.labels), str(c.status))
            for c in self.client.containers.list(all=True, filters=flt)
        ]
        res += [
            Resource("network", str(n.name), dict(n.attrs.get("Labels") or {}))
            for n in self.client.networks.list(filters=flt)
        ]
        return res


def check(r: ExecResult, what: str) -> ExecResult:
    if r.exit_code != 0:
        raise NcsboxError(f"{what} failed (exit {r.exit_code})", details=r.output)
    return r
