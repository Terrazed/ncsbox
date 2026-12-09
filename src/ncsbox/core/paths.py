"""Host data layout under the data root (default ~/NcsSandbox) and Docker resource names."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path.home() / "NcsSandbox"
LABEL = "ncsbox"
LABEL_NAME = "ncsbox.name"
LABEL_ROLE = "ncsbox.role"


def root_pointer() -> Path:
    """~/.config/ncsbox/root: one line with the data root chosen in Settings (optional)."""
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "ncsbox" / "root"


def default_root() -> Path:
    """$NCSBOX_ROOT, else the root saved from Settings, else ~/NcsSandbox."""
    env = os.environ.get("NCSBOX_ROOT")
    if env:
        return Path(env).expanduser()
    try:
        saved = root_pointer().read_text().strip()
    except OSError:
        saved = ""
    return Path(saved).expanduser() if saved else DEFAULT_ROOT


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "ncsbox"


@dataclass(frozen=True)
class DataRoot:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config.json"

    @property
    def sdks(self) -> Path:
        return self.root / "sdks"

    @property
    def ncs(self) -> Path:
        return self.sdks / "ncs"

    @property
    def toolchains(self) -> Path:
        return self.sdks / "toolchains"

    @property
    def library_index(self) -> Path:
        return self.sdks / "library.json"

    @property
    def image(self) -> Path:
        return self.root / "image"

    @property
    def proxy_image(self) -> Path:
        return self.root / "proxy-image"

    @property
    def templates(self) -> Path:
        return self.root / "templates"

    @property
    def device_types(self) -> Path:
        return self.root / "device_types.json"

    @property
    def containers(self) -> Path:
        return self.root / "containers"

    @property
    def exports(self) -> Path:
        return self.root / "exports"

    def container(self, name: str) -> ContainerDir:
        return ContainerDir(self.containers / name)

    def ensure(self) -> None:
        for p in (self.ncs, self.toolchains, self.templates, self.containers, self.exports):
            p.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ContainerDir:
    path: Path

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def meta(self) -> Path:
        return self.path / "meta.json"

    @property
    def workspace(self) -> Path:
        return self.path / "workspace"

    @property
    def app(self) -> Path:
        return self.workspace / "app"

    @property
    def reports(self) -> Path:
        return self.workspace / "reports"

    @property
    def notes(self) -> Path:
        return self.workspace / "notes"

    @property
    def measurements(self) -> Path:
        return self.workspace / "measurements"

    @property
    def ticket(self) -> Path:
        """workspace/Ticket: DevZone_ticket.txt + attachments (mounted read-only into the container)."""
        return self.workspace / "Ticket"

    @property
    def instructions(self) -> Path:
        """CLAUDE.md + report prompt; outside every folder the agent can write, mounted read-only."""
        return self.path / "instructions"

    @property
    def home(self) -> Path:
        return self.path / "home"

    @property
    def state(self) -> Path:
        """home/.ncsbox — files shared with in-container helpers."""
        return self.home / ".ncsbox"

    @property
    def events(self) -> Path:
        return self.state / "events.jsonl"

    @property
    def devices_json(self) -> Path:
        return self.state / "devices.json"

    @property
    def claude_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def transcripts(self) -> Path:
        return self.claude_dir / "projects"

    @property
    def sdk_rw(self) -> Path:
        return self.path / "sdk-rw"

    @property
    def proxy(self) -> Path:
        return self.path / "proxy"

    @property
    def allow_list(self) -> Path:
        return self.proxy / "allow.txt"

    @property
    def logs(self) -> Path:
        return self.path / "logs"

    @property
    def audit_log(self) -> Path:
        return self.logs / "audit.log"

    @property
    def prompt_queue(self) -> Path:
        return self.path / "prompt-queue.jsonl"


@dataclass(frozen=True)
class DockerNames:
    """Docker resource names for one sandbox; all prefixed ncsbox-<name>."""

    name: str

    @property
    def container(self) -> str:
        return f"ncsbox-{self.name}"

    @property
    def network(self) -> str:
        return f"ncsbox-{self.name}"

    @property
    def egress_network(self) -> str:
        return f"ncsbox-{self.name}-egress"

    @property
    def proxy(self) -> str:
        return f"ncsbox-{self.name}-proxy"

    def labels(self, role: str) -> dict[str, str]:
        return {LABEL: "1", LABEL_NAME: self.name, LABEL_ROLE: role}
