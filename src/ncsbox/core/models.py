"""Pydantic models for everything ncsbox persists (config.json, library.json, meta.json)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}[a-z0-9]$|^[a-z0-9]$")
PPK_MV_MIN = 800
PPK_MV_MAX = 5000
ANTHROPIC_DOMAINS: tuple[str, ...] = ("api.anthropic.com",)
MODEL_CHOICES: dict[str, str] = {  # exact model ids (reproducible), in dropdown order
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
}
DEVZONE_ALLOW_LIST: tuple[str, ...] = ("*.nordicsemi.com", "github.com", "*.github.com", "*.githubusercontent.com")
MCP_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,40}$")


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class NetworkMode(StrEnum):
    ANTHROPIC_ONLY = "anthropic-only"
    RESTRICTED = "restricted"
    FULL = "full"


class PermissionMode(StrEnum):
    BYPASS = "bypass"
    DEFAULT = "default"


class SdkMode(StrEnum):
    READ_ONLY = "ro"
    WRITABLE_COPY = "rw-copy"


class DeviceType(StrEnum):
    DK = "dk"
    PPK2 = "ppk2"
    SERIAL = "serial"


class PpkModePolicy(StrEnum):
    AMPERE_ONLY = "ampere-only"
    AMPERE_SOURCE = "ampere+source"


class SandboxMode(StrEnum):
    DEVZONE = "devzone"  # reproduce/answer a DevZone ticket (usually a minimal reproduction from scratch)
    ANALYSIS = "analysis"  # analyze/debug an imported application


class PromptDelivery(StrEnum):
    QUEUE = "queue"
    INTERRUPT = "interrupt"


# --------------------------------------------------------------------------- MCP servers


class McpServer(_Model):
    """A remote (HTTP) MCP server given to sandboxed agents. `hosts` must cover the endpoint and its OAuth server
    (token exchange/refresh happen inside the container, through the proxy)."""

    name: str
    url: str
    description: str = ""
    hosts: list[str] = Field(default_factory=list)
    login: Literal["oauth", "none"] = "oauth"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not MCP_NAME_RE.match(v):
            raise ValueError("MCP server name: letters, digits, '-' or '_' (max 41)")
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not re.match(r"^https://[^/\s]+", v):
            raise ValueError("MCP server URL must be https://…")
        return v

    @property
    def all_hosts(self) -> list[str]:
        host = re.sub(r"^https://([^/:]+).*$", r"\1", self.url).lower()
        return list(dict.fromkeys([host, *(h.lower() for h in self.hosts)]))


def default_mcp_servers() -> list[McpServer]:
    """Verified 2026-12 (docs/spikes.md, round 2): both are remote HTTP servers with browser OAuth."""
    return [
        McpServer(
            name="nordic-mcp",
            url="https://aidev.nordicsemi.com/mcp",
            login="oauth",
            description="Nordic MCP: docs, DevAcademy and DevZone search + NCS workflows (myNordic login)",
        ),
        McpServer(
            name="kapa-nordic",
            url="https://nordicsemi.mcp.kapa.ai",
            hosts=["mcp.kapa.ai"],
            login="oauth",
            description="Kapa.ai Nordic documentation assistant (Google login)",
        ),
    ]


# --------------------------------------------------------------------------- global config


class Resources(_Model):
    cpus: float = Field(4.0, gt=0)
    memory_gb: float = Field(8.0, gt=0)
    pids: int = Field(4096, ge=64)


class GlobalConfig(_Model):
    """~/NcsSandbox/config.json"""

    default_model: str = "claude-sonnet-5-5"
    default_network_mode: NetworkMode = NetworkMode.ANTHROPIC_ONLY
    default_allow_list: list[str] = Field(
        default_factory=lambda: ["github.com", "*.githubusercontent.com", "pypi.org", "files.pythonhosted.org"]
    )
    default_resources: Resources = Field(default_factory=lambda: Resources())
    terminal: str = "gnome-terminal"
    jlink_deb: Path | None = None
    claude_version: str = "stable"
    image_tag: str | None = None
    proxy_image_tag: str | None = None
    export_dir: Path | None = None
    app_exclude: list[str] = Field(default_factory=lambda: ["build", "build-*", "build_*", "__pycache__", ".cache"])
    prompt_delivery: PromptDelivery = PromptDelivery.QUEUE
    thinking_display: Literal["summarized", "omitted"] = "summarized"
    ncs_scan_roots: list[Path] = Field(default_factory=lambda: [Path.home() / "ncs"])
    # model id -> [input, output, cache_read, cache_write_5m, cache_write_1h] USD per MTok
    pricing_overrides: dict[str, list[float]] = Field(default_factory=dict)
    notifications: bool = True
    default_mode: SandboxMode = SandboxMode.DEVZONE
    devzone_allow_list: list[str] = Field(default_factory=lambda: list(DEVZONE_ALLOW_LIST))
    mcp_servers: list[McpServer] = Field(default_factory=default_mcp_servers)
    devzone_mcp: list[str] = Field(default_factory=lambda: ["nordic-mcp", "kapa-nordic"])

    def mcp(self, names: list[str]) -> list[McpServer]:
        by = {m.name: m for m in self.mcp_servers}
        missing = [n for n in names if n not in by]
        if missing:
            raise ValueError(f"unknown MCP server(s): {', '.join(missing)}")
        return [by[n] for n in names]


# --------------------------------------------------------------------------- SDK library


class ToolchainEntry(_Model):
    id: str
    size_bytes: int = 0
    imported_at: datetime = Field(default_factory=utcnow)
    source_path: Path


class SdkVersion(_Model):
    version: str
    toolchain_id: str
    size_bytes: int = 0
    imported_at: datetime = Field(default_factory=utcnow)
    source_path: Path
    toolchain_confirmed: bool = True


class LibraryIndex(_Model):
    """~/NcsSandbox/sdks/library.json"""

    versions: dict[str, SdkVersion] = Field(default_factory=dict)
    toolchains: dict[str, ToolchainEntry] = Field(default_factory=dict)


# --------------------------------------------------------------------------- devices


class DeviceNode(_Model):
    path: str  # path inside the container, identical to the host path
    major: int
    minor: int
    kind: Literal["usb", "tty"]
    interface: str | None = None  # bInterfaceNumber of the tty's interface, e.g. "01"
    link: str | None = None  # stable symlink created for it


class PpkSourceSettings(_Model):
    """Source-meter limits. No defaults on purpose: the user must enter them for their board."""

    voltage_min_mv: int = Field(ge=PPK_MV_MIN, le=PPK_MV_MAX)
    voltage_max_mv: int = Field(ge=PPK_MV_MIN, le=PPK_MV_MAX)
    voltage_mv: int = Field(ge=PPK_MV_MIN, le=PPK_MV_MAX)
    wiring_confirmed: bool

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.voltage_min_mv <= self.voltage_mv <= self.voltage_max_mv:
            raise ValueError("source voltage must satisfy min <= value <= max")
        if not self.wiring_confirmed:
            raise ValueError("source mode requires confirming the wiring and voltage limits")
        return self


class PpkConfig(_Model):
    mode_policy: PpkModePolicy = PpkModePolicy.AMPERE_ONLY
    ampere_vdd_mv: int = Field(ge=PPK_MV_MIN, le=PPK_MV_MAX)  # required, no default (ppk2-api needs it)
    source: PpkSourceSettings | None = None
    power_off_on_detach: bool = True
    linked_device: str | None = None
    measurement_setup: str = Field(min_length=1)
    max_capture_duration_s: int = Field(120, gt=0, le=3600)
    auto_power_on: bool = True  # ampere mode: close the pass-through when attached/started so the DUT is powered

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.mode_policy is PpkModePolicy.AMPERE_SOURCE and self.source is None:
            raise ValueError("ampere+source policy requires source settings")
        if self.mode_policy is PpkModePolicy.AMPERE_ONLY and self.source is not None:
            raise ValueError("source settings are only allowed with the ampere+source policy")
        return self

    @property
    def source_allowed(self) -> bool:
        return self.mode_policy is PpkModePolicy.AMPERE_SOURCE


class AttachedDevice(_Model):
    type: DeviceType
    serial: str
    product: str = ""
    vid: str
    pid: str
    sysfs_path: str = ""
    nodes: list[DeviceNode] = Field(default_factory=list)
    connected: bool = True
    ppk: PpkConfig | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.type is DeviceType.PPK2 and self.ppk is None:
            raise ValueError("a PPK2 needs a PPK configuration")
        if self.type is not DeviceType.PPK2 and self.ppk is not None:
            raise ValueError("only PPK2 devices take a PPK configuration")
        return self


# --------------------------------------------------------------------------- containers


class AppSource(_Model):
    kind: Literal["folder", "empty", "git"]
    path: Path | None = None
    url: str | None = None
    excludes: list[str] = Field(default_factory=list)
    include_git: bool = True

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.kind == "folder" and self.path is None:
            raise ValueError("folder source needs a path")
        if self.kind == "git" and not self.url:
            raise ValueError("git source needs a url")
        return self


class TicketInfo(_Model):
    """DevZone ticket: text in workspace/Ticket/DevZone_ticket.txt, attachments next to it (read-only for the agent)."""

    title: str = ""
    url: str = ""
    files: list[str] = Field(default_factory=list)  # names inside workspace/Ticket/
    created_at: datetime = Field(default_factory=utcnow)


class AgentSettings(_Model):
    model: str = "claude-sonnet-5-5"
    thinking: bool = True
    permission_mode: PermissionMode = PermissionMode.BYPASS
    initial_task: str | None = None
    start_immediately: bool = False
    allow_destructive_hw: bool = False
    cost_warning_usd: float | None = None
    turns_warning: int | None = None


class PendingStart(_Model):
    """The agent's first task, held back until the selected MCP servers are logged in."""

    prompt: str | None = None
    waiting_for: list[str] = Field(default_factory=list)  # MCP server names
    since: datetime = Field(default_factory=utcnow)


class ContainerMeta(_Model):
    """~/NcsSandbox/containers/<name>/meta.json — creation parameters + runtime state."""

    schema_version: int = 3
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
    image_tag: str
    app_source: AppSource
    sdk_active: str
    sdk_versions: list[str]
    sdk_mode: SdkMode = SdkMode.READ_ONLY
    network_mode: NetworkMode = NetworkMode.ANTHROPIC_ONLY
    allow_list: list[str] = Field(default_factory=list)
    resources: Resources = Field(default_factory=lambda: Resources())
    agent: AgentSettings = Field(default_factory=AgentSettings)
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_apt: list[str] = Field(default_factory=list)
    devices: list[AttachedDevice] = Field(default_factory=list)
    container_id: str | None = None
    mode: SandboxMode = SandboxMode.ANALYSIS  # default for metas written before modes existed
    ticket: TicketInfo | None = None
    mcp_servers: list[McpServer] = Field(default_factory=list)
    # True: CLAUDE.md is in <sandbox>/instructions, mounted read-only at /etc/claude-code (Claude Code's managed
    # memory). False: sandboxes created before that keep /workspace/CLAUDE.md until they are recreated.
    instructions_managed: bool = False
    pending_start: PendingStart | None = None

    @field_validator("name")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not SLUG_RE.match(v):
            raise ValueError("name must be a lowercase slug (a-z, 0-9, '-'), max 42 chars")
        return v

    @field_validator("extra_env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        reserved = {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}
        for k in v:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                raise ValueError(f"invalid env var name {k!r}")
            if k.upper() in reserved:
                raise ValueError(f"{k} is managed by ncsbox")
        return v

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.sdk_active not in self.sdk_versions:
            raise ValueError("active NCS version must be one of the mounted versions")
        serials = [d.serial for d in self.devices]
        if len(serials) != len(set(serials)):
            raise ValueError("duplicate device serial")
        return self

    def device(self, serial: str) -> AttachedDevice | None:
        return next((d for d in self.devices if d.serial == serial), None)

    def proxy_mode(self) -> Literal["all", "allowlist"]:
        """full = any public host/port; private and LAN ranges are blocked by the proxy firewall in every mode."""
        return "all" if self.network_mode is NetworkMode.FULL else "allowlist"

    def effective_allow_list(self) -> list[str]:
        """Hosts the proxy allows in allowlist mode. MCP hosts are always included (they must work in every mode)."""
        extra = self.allow_list if self.network_mode is NetworkMode.RESTRICTED else []
        mcp = [h for m in self.mcp_servers for h in m.all_hosts]
        return list(dict.fromkeys([*ANTHROPIC_DOMAINS, *mcp, *extra]))
