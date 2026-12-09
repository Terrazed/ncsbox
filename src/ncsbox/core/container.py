"""ContainerManager: create / start / stop / recreate / delete sandboxes, device ownership, reconciliation."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import registry
from .agent import AgentController, AgentState, PromptQueue
from .audit import AuditLog
from .credentials import Credentials
from .docker_backend import Backend, ContainerSpec, Mount
from .models import (
    AgentSettings,
    AppSource,
    AttachedDevice,
    ContainerMeta,
    GlobalConfig,
    NetworkMode,
    PendingStart,
    PpkConfig,
    Resources,
    SandboxMode,
    SdkMode,
    TicketInfo,
)
from .network import LegacyNetworkError, NetworkManager, validate_domains
from .paths import LABEL_NAME, ContainerDir, DataRoot, DockerNames
from .sdk import SdkLibrary, rsync_copy
from .templates import (
    MANAGED_DIR,
    install_defaults,
    report_prompt,
    write_claude_config,
    write_instructions,
    write_ncs_state,
)
from .usb import DeviceTable, Holder, HotplugMonitor, UsbManager
from .util import CancelToken, NcsboxError, Progress, ProgressFn, load_model, no_progress, save_model

PPK_POWER_ATTEMPTS = 3  # auto power-on (attach/start/replug)
PPK_POWER_RETRY_S = 1.0

log = logging.getLogger("ncsbox.container")

CAPS = ["MKNOD", "CHOWN"]  # minimal set for the manager's root `docker exec` (phase 1, §3)
CGROUP_RULES = ["c 189:* rmw", "c 166:* rmw", "c 188:* rmw"]
GIT_ID = ["-c", "user.name=ncsbox", "-c", "user.email=ncsbox@localhost"]
BASELINE_TAG = "ncsbox-baseline"
BASELINE_BRANCH = "ncsbox/baseline"


@dataclass
class DeviceRequest:
    serial: str
    ppk: PpkConfig | None = None
    allow_unknown: bool = False


@dataclass
class CreateRequest:
    name: str
    app_source: AppSource
    sdk_versions: list[str]
    sdk_active: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    sdk_mode: SdkMode = SdkMode.READ_ONLY
    network_mode: NetworkMode | None = None
    allow_list: list[str] | None = None
    resources: Resources | None = None
    agent: AgentSettings | None = None
    devices: list[DeviceRequest] = field(default_factory=list)
    extra_env: dict[str, str] = field(default_factory=dict)
    initial_prompt: str | None = None
    mode: SandboxMode = SandboxMode.ANALYSIS
    ticket_text: str | None = None  # devzone: pasted ticket (question + thread)
    ticket_title: str = ""
    ticket_url: str = ""
    ticket_files: list[Path] = field(default_factory=list)  # devzone: attachments (files or folders), copied as-is
    mcp: list[str] | None = None  # MCP server names from the library; None = mode default
    wait_for_mcp: bool = True  # with MCP servers: hold the first task until all of them are logged in


@dataclass
class ReconcileReport:
    orphan_resources: list[str] = field(default_factory=list)
    orphan_folders: list[Path] = field(default_factory=list)
    missing_containers: list[str] = field(default_factory=list)
    released_devices: list[tuple[str, str]] = field(default_factory=list)
    reattached: list[tuple[str, str]] = field(default_factory=list)


def run_git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise NcsboxError(f"git {' '.join(args)} failed", details=r.stderr)
    return r.stdout


def build_container_spec(
    meta: ContainerMeta, cdir: ContainerDir, library: SdkLibrary, env: dict[str, str]
) -> ContainerSpec:
    """Pure function: everything about the agent container's isolation is decided here."""
    n = DockerNames(meta.name)
    versions = library.require(meta.sdk_versions)
    mounts = [Mount(cdir.workspace, "/workspace"), Mount(cdir.home, "/home/agent")]
    for v in meta.sdk_versions:
        if meta.sdk_mode is SdkMode.WRITABLE_COPY:
            mounts.append(Mount(cdir.sdk_rw / v, f"/opt/ncs/{v}"))
        else:
            mounts.append(Mount(library.ncs_path(v), f"/opt/ncs/{v}", read_only=True))
    for tid in sorted({versions[v].toolchain_id for v in meta.sdk_versions}):
        mounts.append(Mount(library.toolchain_path(tid), f"/opt/ncs/toolchains/{tid}", read_only=True))
    if cdir.ticket.is_dir():  # ticket and attachments stay pristine: read-only on top of the rw workspace
        mounts.append(Mount(cdir.ticket, "/workspace/Ticket", read_only=True))
    if meta.instructions_managed:  # a directory, not a file: atomic rewrites replace the file's inode
        mounts.append(Mount(cdir.instructions, MANAGED_DIR, read_only=True))
    return ContainerSpec(
        name=n.container,
        image=meta.image_tag,
        hostname=meta.name,
        labels=n.labels("agent"),
        network=n.network,
        user="agent",
        env={**meta.extra_env, **env, "NCSBOX_NAME": meta.name},
        mounts=mounts,
        cap_drop=["ALL"],
        cap_add=list(CAPS),
        security_opt=["no-new-privileges"],
        device_cgroup_rules=list(CGROUP_RULES),
        cpus=meta.resources.cpus,
        memory_bytes=int(meta.resources.memory_gb * 2**30),
        pids_limit=meta.resources.pids,
    )


class Sandbox:
    """Facade over all managers; one instance per app process (GUI or CLI)."""

    def __init__(self, data: DataRoot, backend: Backend, credentials: Credentials | None = None) -> None:
        self.data = data
        self.b = backend
        data.ensure()
        install_defaults(data)
        self.cfg = load_model(data.config, GlobalConfig) if data.config.exists() else GlobalConfig()
        if not data.config.exists():
            save_model(data.config, self.cfg)
        self.library = SdkLibrary(data)
        self.creds = credentials or Credentials()
        self.agent = AgentController(backend, self.cfg.thinking_display)
        self.usb = UsbManager(backend, DeviceTable.load(data.device_types), self.owners)
        self._hotplug: HotplugMonitor | None = None
        self.on_hotplug: Callable[[str, str, str], None] | None = None  # (container, serial, message)
        try:
            self.sync_registry()
        except OSError:
            log.warning("could not update the host device registry")

    # ------------------------------------------------------------------ config / metas
    def save_config(self) -> None:
        save_model(self.data.config, self.cfg)

    @property
    def network(self) -> NetworkManager:
        if not self.cfg.proxy_image_tag:
            raise NcsboxError("No proxy image built yet", details="Run: ncsbox image build")
        return NetworkManager(self.b, self.cfg.proxy_image_tag)

    def cdir(self, name: str) -> ContainerDir:
        return self.data.container(name)

    def audit(self, name: str) -> AuditLog:
        return AuditLog(self.cdir(name).audit_log, name)

    def exists(self, name: str) -> bool:
        return self.cdir(name).meta.exists()

    def load(self, name: str) -> ContainerMeta:
        p = self.cdir(name).meta
        if not p.exists():
            raise NcsboxError(f"No sandbox named {name!r}")
        return load_model(p, ContainerMeta)

    def save(self, meta: ContainerMeta) -> None:
        save_model(self.cdir(meta.name).meta, meta)

    def metas(self) -> list[ContainerMeta]:
        out = []
        for d in sorted(self.data.containers.iterdir()) if self.data.containers.exists() else []:
            if (d / "meta.json").exists():
                try:
                    out.append(load_model(d / "meta.json", ContainerMeta))
                except NcsboxError:
                    log.warning("skipping invalid meta.json in %s", d)
        return out

    def owners(self, include_foreign: bool = True) -> dict[str, str]:
        """serial -> owning sandbox. Includes devices owned by sandboxes in *other* data roots (host registry)."""
        own: dict[str, str] = {}
        for m in self.metas():
            for d in m.devices:
                own.setdefault(d.serial, m.name)
        if include_foreign:
            for serial, who in registry.foreign_owners(self.data.root).items():
                own.setdefault(serial, who)
        return own

    def sync_registry(self) -> None:
        """Record this root's device claims host-wide (also for metas written before the registry existed)."""
        for m in self.metas():
            for d in m.devices:
                registry.claim(d.serial, self.data.root, m.name)

    def status(self, name: str) -> str:
        return self.b.status(DockerNames(name).container)

    # ------------------------------------------------------------------ create
    def create(
        self, req: CreateRequest, progress: ProgressFn = no_progress, cancel: CancelToken | None = None
    ) -> ContainerMeta:
        cancel = cancel or CancelToken()
        if self.exists(req.name) or self.cdir(req.name).path.exists():
            raise NcsboxError(f"A sandbox named {req.name!r} already exists")
        if not self.cfg.image_tag or not self.b.image_exists(self.cfg.image_tag):
            raise NcsboxError("The agent image is not built", details="Run: ncsbox image build")
        versions = self.library.require(req.sdk_versions)
        owners = self.owners()
        for d in req.devices:
            if d.serial in owners:
                raise NcsboxError(f"Device {d.serial} is attached to '{owners[d.serial]}'")
        devzone = req.mode is SandboxMode.DEVZONE
        if devzone:
            if not (req.ticket_text or "").strip():
                raise NcsboxError("Paste the DevZone ticket text (question and thread) first")
            for f in req.ticket_files:
                if not f.exists():
                    raise NcsboxError(f"Attachment not found: {f}")
        try:
            mcp = self.cfg.mcp(req.mcp if req.mcp is not None else (self.cfg.devzone_mcp if devzone else []))
        except ValueError as e:
            raise NcsboxError(str(e)) from e
        if devzone:
            net_mode = req.network_mode or NetworkMode.RESTRICTED
            allow = req.allow_list if req.allow_list is not None else self.cfg.devzone_allow_list
        else:
            net_mode = req.network_mode or self.cfg.default_network_mode
            allow = req.allow_list if req.allow_list is not None else self.cfg.default_allow_list
        meta = ContainerMeta(
            name=req.name,
            description=req.description,
            tags=req.tags,
            image_tag=self.cfg.image_tag,
            app_source=AppSource(kind="empty") if devzone else req.app_source,
            sdk_active=req.sdk_active,
            sdk_versions=req.sdk_versions,
            sdk_mode=req.sdk_mode,
            network_mode=net_mode,
            allow_list=validate_domains(allow),
            resources=req.resources or self.cfg.default_resources.model_copy(),
            agent=req.agent or AgentSettings(model=self.cfg.default_model),
            extra_env=req.extra_env,
            mode=req.mode,
            mcp_servers=mcp,
            instructions_managed=True,
            ticket=TicketInfo(title=req.ticket_title.strip(), url=req.ticket_url.strip()) if devzone else None,
        )
        cdir = self.cdir(req.name)
        undo: list[Callable[[], None]] = []
        try:
            progress(Progress("Creating folders", 0.02))
            for p in (
                cdir.app,
                cdir.reports,
                cdir.notes,
                cdir.measurements,
                cdir.state,
                cdir.claude_dir,
                cdir.logs,
                cdir.proxy,
                cdir.instructions,
            ):
                p.mkdir(parents=True, exist_ok=True)
            undo.append(lambda: shutil.rmtree(cdir.path, ignore_errors=True))
            audit = self.audit(meta.name)
            audit.write(
                "create-started",
                request={
                    "app": req.app_source.model_dump(mode="json"),
                    "sdks": req.sdk_versions,
                    "network": meta.network_mode.value,
                },
            )
            progress(Progress("Importing application", 0.05))
            self._import_app(meta.app_source, cdir)
            if devzone:
                progress(Progress("Writing ticket", 0.08))
                assert meta.ticket is not None
                meta.ticket.files = write_ticket(cdir, req.ticket_text or "", meta.ticket, req.ticket_files)
                (cdir.workspace / "Ticket_extracted").mkdir(exist_ok=True)
            cancel.check()
            if meta.sdk_mode is SdkMode.WRITABLE_COPY:
                for v in meta.sdk_versions:

                    def copy_progress(p: Progress, v: str = v) -> None:
                        progress(Progress(f"Copying NCS {v}", 0.1 + 0.4 * (p.fraction or 0), p.detail))

                    rsync_copy(self.library.ncs_path(v), cdir.sdk_rw / v, copy_progress, cancel, f"NCS {v}")
            progress(Progress("Writing agent configuration", 0.55))
            write_ncs_state(meta, cdir, {v: versions[v].toolchain_id for v in meta.sdk_versions})
            write_claude_config(meta, cdir)
            self._write_gitconfig(cdir)
            self.save(meta)
            progress(Progress("Creating network", 0.6))
            net = self.network
            undo.append(lambda: net.teardown(meta.name))
            net.ensure(meta, cdir)
            cancel.check()
            progress(Progress("Creating container", 0.7))
            spec = build_container_spec(meta, cdir, self.library, net.container_env(meta))
            undo.append(lambda: self.b.remove(spec.name))
            meta.container_id = self.b.create_container(spec)
            self.b.start(spec.name)
            audit.write(
                "container-created",
                id=meta.container_id,
                image=meta.image_tag,
                caps=spec.cap_add,
                mounts=[f"{m.source}:{m.target}:{'ro' if m.read_only else 'rw'}" for m in spec.mounts],
            )
            progress(Progress("Attaching devices", 0.8))
            for d in req.devices:
                meta.devices.append(self.usb.attach(meta, d.serial, d.ppk, d.allow_unknown))
                registry.claim(d.serial, self.data.root, meta.name)

                def release(serial: str = d.serial) -> None:
                    registry.release(serial, self.data.root, meta.name)

                undo.append(release)
                audit.write(
                    "device-attached",
                    serial=d.serial,
                    type=meta.devices[-1].type.value,
                    nodes=[n.path for n in meta.devices[-1].nodes],
                    ppk=d.ppk.model_dump(mode="json") if d.ppk else None,
                )
                if d.ppk and d.ppk.source:
                    audit.write("ppk-source-mode-confirmed", serial=d.serial, limits=d.ppk.source.model_dump())
            write_instructions(self.data, meta, cdir)
            self._baseline_exclude(cdir)
            self.save(meta)
            self.usb.write_device_files(meta, cdir)
            for dev in meta.devices:
                self._ppk_auto_power(meta, dev, "attach")
            if meta.agent.start_immediately:
                prompt = req.initial_prompt
                if devzone and not prompt:
                    prompt = devzone_task(self.data)
                if meta.mcp_servers and req.wait_for_mcp:
                    # Claude Code connects to MCP servers when it starts: an agent started before the login
                    # works the whole first task without them.
                    names = [m.name for m in meta.mcp_servers]
                    meta.pending_start = PendingStart(prompt=prompt, waiting_for=names)
                    self.save(meta)
                    audit.write("agent-waiting-for-mcp-login", servers=names)
                else:
                    progress(Progress("Starting agent", 0.95))
                    self.start_agent(meta.name, prompt)
            audit.write("created")
            progress(Progress("Done", 1.0))
            return meta
        except BaseException as e:
            log.warning("create %s failed (%s); rolling back", req.name, e)
            for fn in reversed(undo):
                try:
                    fn()
                except Exception:
                    log.exception("rollback step failed")
            raise

    def _import_app(self, src: AppSource, cdir: ContainerDir) -> None:
        app = cdir.app
        if src.kind == "folder":
            assert src.path is not None
            if not src.path.is_dir():
                raise NcsboxError(f"Application folder not found: {src.path}")
            ignore = list(src.excludes or self.cfg.app_exclude)
            if not src.include_git:
                ignore.append(".git")
            shutil.rmtree(app)
            shutil.copytree(src.path, app, symlinks=True, ignore=shutil.ignore_patterns(*ignore))
        elif src.kind == "git":
            assert src.url is not None
            shutil.rmtree(app)
            r = subprocess.run(["git", "clone", "--", src.url, str(app)], capture_output=True, text=True)
            if r.returncode != 0:
                raise NcsboxError(f"git clone failed: {src.url}", details=r.stderr)
        self._make_baseline(app)

    @staticmethod
    def _make_baseline(app: Path) -> None:
        """Tag the imported state as `ncsbox-baseline` (+ branch ncsbox/baseline).

        Existing repo, clean: tag HEAD. Existing repo with uncommitted changes: commit the
        imported working tree on ncsbox/baseline so the baseline is exactly what was imported.
        No repo: git init + commit "baseline (imported)".
        """
        if (app / ".git").exists():
            dirty = bool(run_git(app, "status", "--porcelain").strip())
            run_git(app, "checkout", "-q", "-B", BASELINE_BRANCH)
            if dirty:
                run_git(app, "add", "-A")
                run_git(app, "commit", "-q", "-m", "baseline (imported, including uncommitted changes)")
        else:
            run_git(app, "init", "-q", "-b", BASELINE_BRANCH)
            run_git(app, "add", "-A")
            run_git(app, "commit", "-q", "--allow-empty", "-m", "baseline (imported)")
        run_git(app, "tag", "-f", BASELINE_TAG)

    @staticmethod
    def _baseline_exclude(cdir: ContainerDir) -> None:
        """Keep the generated app/CLAUDE.md out of git (it is not an agent modification)."""
        excl = cdir.app / ".git" / "info" / "exclude"
        if (cdir.app / ".git").exists():
            excl.parent.mkdir(parents=True, exist_ok=True)
            text = excl.read_text() if excl.exists() else ""
            app_md = cdir.app / "CLAUDE.md"
            if (
                app_md.exists()
                and app_md.read_text().startswith("<!-- ncsbox-generated -->")
                and "/CLAUDE.md" not in text.split()
            ):
                excl.write_text(text + "/CLAUDE.md\n")

    @staticmethod
    def _write_gitconfig(cdir: ContainerDir) -> None:
        gc = cdir.home / ".gitconfig"
        if not gc.exists():
            gc.write_text(
                "[user]\n\tname = ncsbox agent\n\temail = agent@ncsbox.local\n[init]\n\tdefaultBranch = main\n"
            )

    # ------------------------------------------------------------------ lifecycle
    def start(self, name: str) -> str | None:
        """Start the sandbox. Returns a warning if it still uses the legacy full-mode network (it keeps working
        as before until it is recreated; nothing is changed behind the user's back)."""
        meta = self.load(name)
        warning = None
        try:
            self.network.ensure(meta, self.cdir(name))
        except LegacyNetworkError as e:
            warning = f"{e} — {e.details}"
            log.warning(warning)
        if self.status(name) != "running":
            self.b.start(DockerNames(name).container)
        self._restore_devices(meta)
        for dev in meta.devices:
            self._ppk_auto_power(meta, dev, "start")
        self.audit(name).write("container-started", legacy_network=warning is not None)
        return warning

    def is_legacy_network(self, name: str) -> bool:
        return self.network.is_legacy(name)

    def stop(self, name: str) -> None:
        meta = self.load(name)
        self._ppk_power_off_all(meta, "container stop")
        self.b.stop(DockerNames(name).container)
        self.network.stop_proxy(name)
        for d in meta.devices:
            d.nodes = []  # /dev is a tmpfs: nodes are gone after a stop
        self.save(meta)
        self.audit(name).write("container-stopped")

    def restart(self, name: str) -> None:
        self.stop(name)
        self.start(name)

    def _restore_devices(self, meta: ContainerMeta) -> None:
        changed = False
        for i, d in enumerate(meta.devices):
            nd = self.usb.reconcile(meta, d)
            if nd != d:
                meta.devices[i] = nd
                changed = True
        if changed or meta.devices:
            self.save(meta)
            self.usb.write_device_files(meta, self.cdir(meta.name))

    def recreate(
        self,
        name: str,
        edit: Callable[[ContainerMeta], ContainerMeta] | None = None,
        progress: ProgressFn = no_progress,
    ) -> ContainerMeta:
        """Stop+remove the container and create it again from (edited) meta.json with the same folders.
        Re-attaches devices and resumes the agent with `claude --continue` if it was running."""
        meta = self.load(name)
        was_running = self.status(name) == "running" and self.agent.is_running(meta)
        if edit:
            meta = ContainerMeta.model_validate(edit(meta.model_copy(deep=True)).model_dump())
        versions = self.library.require(meta.sdk_versions)
        cdir = self.cdir(name)
        progress(Progress("Stopping container", 0.1))
        self._ppk_power_off_all(meta, "recreate")
        self.b.remove(DockerNames(name).container)
        net = self.network
        if net.is_legacy(name):
            net.teardown(name)  # old full-mode bridge: move the sandbox behind the proxy
        if meta.sdk_mode is SdkMode.WRITABLE_COPY:
            for v in meta.sdk_versions:
                if not (cdir.sdk_rw / v).exists():
                    rsync_copy(self.library.ncs_path(v), cdir.sdk_rw / v, progress, CancelToken(), f"NCS {v}")
        write_ncs_state(meta, cdir, {v: versions[v].toolchain_id for v in meta.sdk_versions})
        write_claude_config(meta, cdir, previous_mcp=[m.name for m in self.load(name).mcp_servers])
        if not meta.instructions_managed:  # upgrade: move the instructions out of the agent's reach
            meta.instructions_managed = True
            self.audit(name).write("instructions-made-read-only", path=MANAGED_DIR)
        write_instructions(self.data, meta, cdir)  # before the mount exists
        progress(Progress("Creating container", 0.5))
        net.ensure(meta, cdir)
        spec = build_container_spec(meta, cdir, self.library, net.container_env(meta))
        meta.container_id = self.b.create_container(spec)
        self.b.start(spec.name)
        for d in meta.devices:
            d.nodes = []
        self.save(meta)
        self._restore_devices(meta)
        for dev in meta.devices:
            self._ppk_auto_power(meta, dev, "recreate")
        write_instructions(self.data, meta, cdir)
        self.audit(name).write(
            "recreated",
            image=meta.image_tag,
            sdks=meta.sdk_versions,
            network=meta.network_mode.value,
            resources=meta.resources.model_dump(),
        )
        if was_running:
            progress(Progress("Resuming agent", 0.9))
            self.agent.start(meta, self.creds.auth_env(), resume=True)
            self.audit(name).write("agent-resumed")
        progress(Progress("Done", 1.0))
        return meta

    def delete(self, name: str, progress: ProgressFn = no_progress) -> None:
        """Detach devices, remove container/proxy/networks, remove the folder. Robust to missing pieces."""
        cdir = self.cdir(name)
        meta = None
        with contextlib.suppress(NcsboxError):
            meta = self.load(name)
        progress(Progress("Releasing devices", 0.1))
        if meta is not None and self.status(name) == "running":
            self._ppk_power_off_all(meta, "delete")
            for d in meta.devices:
                try:
                    self.usb.detach(meta, d)
                except NcsboxError:
                    log.warning("detach %s during delete failed", d.serial)
        progress(Progress("Removing container", 0.4))
        self.b.remove(DockerNames(name).container)
        try:
            NetworkManager(self.b, self.cfg.proxy_image_tag or "").teardown(name)
        except Exception:
            log.exception("network teardown failed")
        progress(Progress("Removing files", 0.7))
        for d in meta.devices if meta else []:
            registry.release(d.serial, self.data.root, name)
        if cdir.path.exists():
            shutil.rmtree(cdir.path)
        log.info("deleted sandbox %s", name)
        progress(Progress("Done", 1.0))

    # ------------------------------------------------------------------ agent
    def start_agent(self, name: str, prompt: str | None = None, resume: bool = False) -> bool:
        """Start the agent. A start held back for the MCP login uses its pending task (and clears it)."""
        meta = self.load(name)
        pending = meta.pending_start
        if pending is not None and prompt is None and not resume:
            prompt = pending.prompt
        started = self.agent.start(meta, self.creds.auth_env(), prompt, resume)
        if started:
            if pending is not None:
                meta.pending_start = None
                self.save(meta)
            self.audit(name).write("agent-started", resume=resume, prompt=prompt, after_mcp_wait=pending is not None)
        return started

    def check_pending_start(self, name: str) -> str:
        """'none' | 'waiting' | 'started': start the held-back agent once every awaited MCP server is connected."""
        meta = self.load(name)
        if meta.pending_start is None:
            return "none"
        if self.status(name) != "running":
            return "waiting"
        configured = {m.name for m in meta.mcp_servers}
        waiting = [s for s in meta.pending_start.waiting_for if s in configured]
        status = self.mcp_status(name) if waiting else {}
        if any(status.get(s) != "connected" for s in waiting):
            return "waiting"
        self.audit(name).write("mcp-login-complete", servers=waiting)
        return "started" if self.start_agent(name) else "waiting"

    def cancel_mcp_wait(self, name: str) -> bool:
        """Start the held-back agent now, without waiting for the MCP login ("Start without MCP")."""
        meta = self.load(name)
        if meta.pending_start is None:
            return False
        self.audit(name).write("mcp-wait-skipped", servers=meta.pending_start.waiting_for)
        return self.start_agent(name)

    def send_prompt(self, name: str, text: str, kind: str = "prompt") -> str:
        meta = self.load(name)
        r = self.agent.send(meta, self.cdir(name), text, self.cfg.prompt_delivery)
        self.audit(name).write(f"{kind}-{'queued' if r.queued else 'sent'}", text=text)
        return r.message

    def ask_report(self, name: str) -> str:
        return self.send_prompt(name, report_prompt(self.data), kind="report-request")

    # ------------------------------------------------------------------ devices
    def attach(self, name: str, serial: str, ppk: PpkConfig | None = None, allow_unknown: bool = False) -> None:
        meta = self.load(name)
        if self.status(name) != "running":
            raise NcsboxError("Start the container before attaching devices")
        if meta.device(serial):
            raise NcsboxError(f"{serial} is already attached to {name}")
        dev = self.usb.attach(meta, serial, ppk, allow_unknown)
        meta.devices.append(dev)
        self.save(meta)
        registry.claim(serial, self.data.root, name)
        self.usb.write_device_files(meta, self.cdir(name))
        self._ppk_auto_power(meta, dev, "attach")
        self.audit(name).write(
            "device-attached",
            serial=serial,
            type=dev.type.value,
            nodes=[n.path for n in dev.nodes],
            unknown=allow_unknown,
            ppk=ppk.model_dump(mode="json") if ppk else None,
        )
        if ppk and ppk.source:
            self.audit(name).write("ppk-source-mode-confirmed", serial=serial, limits=ppk.source.model_dump())
        self._notify_agent(name, f"Hardware attached: {dev.type.value} {serial}. Run `hw-info` for details.")

    def detach(self, name: str, serial: str, kill_holders: bool = False) -> list[Holder]:
        meta = self.load(name)
        dev = meta.device(serial)
        if dev is None:
            raise NcsboxError(f"{serial} is not attached to {name}")
        holders: list[Holder] = []
        if self.status(name) == "running":
            self._ppk_power_off(meta, serial, "detach")
            holders = self.usb.detach(meta, dev)
            if holders and kill_holders:
                self.usb.kill_holders(name, holders)
                self.audit(name).write("device-holders-killed", serial=serial, pids=[h.pid for h in holders])
                holders = []
        meta.devices = [d for d in meta.devices if d.serial != serial]
        self.save(meta)
        registry.release(serial, self.data.root, name)
        self.usb.write_device_files(meta, self.cdir(name))
        self.audit(name).write("device-detached", serial=serial, holders=[h.pid for h in holders])
        self._notify_agent(name, f"Hardware detached: {serial}.")
        return holders

    def update_ppk(self, name: str, serial: str, ppk: PpkConfig) -> None:
        meta = self.load(name)
        dev = meta.device(serial)
        if dev is None or dev.ppk is None:
            raise NcsboxError(f"No PPK2 {serial} attached to {name}")
        old = dev.ppk
        dev.ppk = ppk
        self.save(meta)
        self.usb.write_device_files(meta, self.cdir(name))
        self.audit(name).write(
            "ppk-config-changed", serial=serial, old=old.model_dump(mode="json"), new=ppk.model_dump(mode="json")
        )
        if ppk.source and (old.source != ppk.source):
            self.audit(name).write("ppk-source-mode-confirmed", serial=serial, limits=ppk.source.model_dump())
        write_instructions(self.data, meta, self.cdir(name))
        changes = ", ".join(
            f"{k}: {getattr(old, k)!r} → {v!r}"
            for k, v in ppk.model_dump().items()
            if getattr(old, k) != getattr(ppk, k) and k != "source"
        )
        if old.source != ppk.source:
            changes += ("; " if changes else "") + "source limits changed"
        self._notify_agent(
            name,
            f"PPK2 {serial} configuration changed: {changes or 'no field changes'}. "
            "Run `ppk info` before the next measurement.",
        )

    def _ppk_power_off(self, meta: ContainerMeta, serial: str, reason: str) -> None:
        dev = meta.device(serial)
        if dev is None or dev.ppk is None or not dev.ppk.source_allowed or not dev.ppk.power_off_on_detach:
            return
        r = self.b.exec(DockerNames(meta.name).container, ["ppk", "power", "off", "--dev", serial, "--json"])
        ok = r.exit_code == 0
        self.audit(meta.name).write("ppk-power-off", serial=serial, reason=reason, ok=ok, output=r.output[-500:])
        if not ok:
            raise NcsboxError(f"Could not switch off DUT power on PPK2 {serial}. Unplug it manually!", details=r.output)

    def _ppk_auto_power(self, meta: ContainerMeta, dev: AttachedDevice, reason: str) -> None:
        """Close the PPK2 pass-through (ampere mode) so the measured DK is powered. Never sources a voltage.
        Failure is logged, not fatal: the agent is told in CLAUDE.md to run `ppk power on` itself."""
        if dev.ppk is None or not dev.ppk.auto_power_on or not dev.connected:
            return
        # A freshly plugged PPK2 can bounce (enumerates twice): the first open then fails with an I/O error.
        for attempt in range(1, PPK_POWER_ATTEMPTS + 1):
            r = self.b.exec(DockerNames(meta.name).container, ["ppk", "--json", "power", "on", "--dev", dev.serial])
            if r.exit_code == 0 or attempt == PPK_POWER_ATTEMPTS:
                break
            time.sleep(PPK_POWER_RETRY_S)
        self.audit(meta.name).write(
            "ppk-auto-power-on",
            serial=dev.serial,
            reason=reason,
            ok=r.exit_code == 0,
            attempts=attempt,
            output=r.output[-300:],
        )

    def _ppk_power_off_all(self, meta: ContainerMeta, reason: str) -> None:
        if self.status(meta.name) != "running":
            return
        for d in meta.devices:
            try:
                self._ppk_power_off(meta, d.serial, reason)
            except NcsboxError:
                log.error("PPK2 power off failed for %s (%s)", d.serial, reason)

    def set_active_sdk(self, name: str, version: str) -> None:
        """Switch the active NCS version without restarting (ncs.sh re-reads active_ncs on every command)."""
        meta = self.load(name)
        if version not in meta.sdk_versions:
            raise NcsboxError(f"NCS {version} is not mounted in {name}; add it first (requires a recreate)")
        meta.sdk_active = version
        self.save(meta)
        versions = self.library.require(meta.sdk_versions)
        cdir = self.cdir(name)
        write_ncs_state(meta, cdir, {v: versions[v].toolchain_id for v in meta.sdk_versions})
        write_instructions(self.data, meta, cdir)
        self.audit(name).write("active-sdk-changed", version=version)
        self._notify_agent(name, f"The active NCS version is now {version} (ncs-use was run for you).")

    def power_off_all_ppk(self, reason: str) -> list[str]:
        """Switch DUT power off on every running sandbox's source-mode PPK2 (app quit). Returns failures."""
        failed = []
        for m in self.metas():
            if self.status(m.name) != "running":
                continue
            for d in m.devices:
                try:
                    self._ppk_power_off(m, d.serial, reason)
                except NcsboxError:
                    failed.append(f"{m.name}/{d.serial}")
        return failed

    def _notify_agent(self, name: str, text: str) -> None:
        """Queue a notice for the agent; delivered now if idle, else at the end of its turn."""
        meta = self.load(name)
        if self.status(name) != "running" or not self.agent.is_running(meta):
            return
        st = self.agent.state(meta, self.cdir(name))
        notice = f"[ncsbox notice] {text}"
        if st in (AgentState.IDLE, AgentState.WAITING):
            self.agent.paste(meta, notice)
        else:
            PromptQueue(self.cdir(name).prompt_queue).push(notice, kind="notice")

    # ------------------------------------------------------------------ network
    def set_network_mode(self, name: str, mode: NetworkMode) -> str:
        meta = self.load(name)
        change = self.network.change_mode(meta, mode)
        if change.needs_recreate:
            self.recreate(name, edit=lambda m: m.model_copy(update={"network_mode": mode}))
        else:
            meta.network_mode = mode
            self.save(meta)
            self.network.reload(meta, self.cdir(name))
            write_instructions(self.data, meta, self.cdir(name))
            self._notify_agent(name, f"Network mode is now {mode.value}. See the Network section of CLAUDE.md.")
        self.audit(name).write("network-mode-changed", new=mode.value, recreated=change.needs_recreate)
        return change.message

    def set_allow_list(self, name: str, domains: list[str]) -> list[str]:
        meta = self.load(name)
        meta.allow_list = validate_domains(domains)
        self.save(meta)
        active = self.network.reload(meta, self.cdir(name))
        self.audit(name).write("allow-list-changed", allow_list=meta.allow_list, active=active)
        return active

    def set_model(self, name: str, model: str) -> None:
        """Change the agent's model; restarts a running agent with --continue (thinking blocks from the other model
        are dropped by the API, unbilled)."""
        meta = self.load(name)
        old = meta.agent.model
        meta.agent.model = model
        self.save(meta)
        write_claude_config(meta, self.cdir(name))
        self.audit(name).write("model-changed", old=old, new=model)
        if self.status(name) == "running" and self.agent.is_running(meta):
            self.agent.restart(meta, self.creds.auth_env())

    # ------------------------------------------------------------------ MCP & ticket
    def set_mcp_servers(self, name: str, names: list[str]) -> None:
        """Change the sandbox's MCP servers: rewrites ~/.claude.json, reloads the proxy (their hosts), restarts the
        agent with --continue if it is running (MCP servers are connected at session start)."""
        meta = self.load(name)
        try:
            new = self.cfg.mcp(names)
        except ValueError as e:
            raise NcsboxError(str(e)) from e
        previous = [m.name for m in meta.mcp_servers]
        meta.mcp_servers = new
        self.save(meta)
        cdir = self.cdir(name)
        write_claude_config(meta, cdir, previous_mcp=previous)
        write_instructions(self.data, meta, cdir)
        if self.status(name) == "running" and not self.network.is_legacy(name):
            self.network.reload(meta, cdir)
        self.audit(name).write("mcp-servers-changed", old=previous, new=names)
        if self.status(name) == "running" and self.agent.is_running(meta):
            self.agent.restart(meta, self.creds.auth_env())
            self.audit(name).write("agent-restarted", reason="mcp change")

    def mcp_status(self, name: str) -> dict[str, str]:
        """{server: 'connected' | 'needs login' | 'failed' | raw text} from `claude mcp list` in the container."""
        # Hooks off: this short-lived claude process would otherwise log a SessionEnd in the activity feed.
        cmd = """timeout 60 claude --settings '{"disableAllHooks": true}' mcp list 2>&1"""
        r = self.b.exec(DockerNames(name).container, ["bash", "-lc", cmd])
        return parse_mcp_list(r.output)

    def add_ticket_files(self, name: str, files: list[Path]) -> list[str]:
        """Copy more attachments into the (read-only for the agent) Ticket folder and tell the agent."""
        meta = self.load(name)
        if meta.ticket is None:
            raise NcsboxError(f"{name} is not a DevZone ticket sandbox")
        added = copy_attachments(self.cdir(name).ticket, files)
        meta.ticket.files = [*meta.ticket.files, *added]
        self.save(meta)
        self.audit(name).write("ticket-files-added", files=added)
        self._notify_agent(name, "New ticket attachment(s) in /workspace/Ticket: " + ", ".join(added))
        return added

    # ------------------------------------------------------------------ hotplug & reconcile
    def start_hotplug(self) -> None:
        def watched() -> set[str]:
            return set(self.owners())

        self._hotplug = HotplugMonitor(self._on_hotplug, watched)
        self._hotplug.start()

    def stop_hotplug(self) -> None:
        if self._hotplug:
            self._hotplug.stop()

    def _on_hotplug(self, serial: str) -> None:
        owner = self.owners().get(serial)
        if owner is None or self.status(owner) != "running":
            return
        meta = self.load(owner)
        dev = meta.device(serial)
        assert dev is not None
        new = self.usb.reconcile(meta, dev)
        meta.devices = [new if d.serial == serial else d for d in meta.devices]
        self.save(meta)
        self.usb.write_device_files(meta, self.cdir(owner))
        if new.connected:
            self._ppk_auto_power(meta, new, "replug")  # a re-plugged PPK2 starts with the pass-through open
            msg = f"{serial} re-enumerated ({new.vid}:{new.pid}); nodes recreated: {[n.path for n in new.nodes]}"
            self.audit(owner).write(
                "device-reenumerated", serial=serial, vidpid=f"{new.vid}:{new.pid}", nodes=[n.path for n in new.nodes]
            )
        else:
            msg = f"{serial} disconnected (still owned by {owner})"
            self.audit(owner).write("device-disconnected", serial=serial)
        if self.on_hotplug:
            self.on_hotplug(owner, serial, msg)

    def reconcile(self, release_missing: bool = True) -> ReconcileReport:
        """Startup check: orphaned docker resources/folders, stale ownership, stale device nodes."""
        rep = ReconcileReport()
        metas = self.metas()
        names = {m.name for m in metas}
        for r in self.b.list_resources():
            if r.labels.get(LABEL_NAME) not in names:
                rep.orphan_resources.append(f"{r.kind}:{r.name}")
        for folder in self.data.containers.iterdir():
            if folder.is_dir() and not (folder / "meta.json").exists():
                rep.orphan_folders.append(folder)
        for m in metas:
            st = self.status(m.name)
            if st == "missing":
                rep.missing_containers.append(m.name)
                if release_missing and m.devices:
                    for d in m.devices:
                        rep.released_devices.append((m.name, d.serial))
                    self.audit(m.name).write(
                        "devices-released", reason="container missing at startup", serials=[d.serial for d in m.devices]
                    )
                    for d in m.devices:
                        registry.release(d.serial, self.data.root, m.name)
                    m.devices = []
                    self.save(m)
            elif st == "running" and m.devices:
                self._restore_devices(m)
                rep.reattached += [(m.name, d.serial) for d in m.devices if d.connected]
        return rep

    def cleanup_orphans(self, rep: ReconcileReport) -> None:
        for r in rep.orphan_resources:
            kind, _, n = r.partition(":")
            if kind == "container":
                self.b.remove(n)
        for r in rep.orphan_resources:
            kind, _, n = r.partition(":")
            if kind == "network":
                self.b.remove_network(n)
        for f in rep.orphan_folders:
            shutil.rmtree(f, ignore_errors=True)


# ---------------------------------------------------------------------- DevZone tickets

TICKET_FILE = "DevZone_ticket.txt"


def copy_attachments(ticket_dir: Path, files: list[Path]) -> list[str]:
    """Copy files/folders as-is (no unpacking) into ticket_dir; never overwrite (name collisions get a suffix)."""
    ticket_dir.mkdir(parents=True, exist_ok=True)
    added = []
    for src in files:
        src = src.expanduser()
        if not src.exists():
            raise NcsboxError(f"Attachment not found: {src}")
        base = src.name or "attachment"
        dst = ticket_dir / base
        n = 1
        while dst.exists() or dst.name == TICKET_FILE:
            stem, dot, ext = base.partition(".")
            dst = ticket_dir / f"{stem}-{n}{dot}{ext}"
            n += 1
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=False)
        else:
            shutil.copy2(src, dst)
        added.append(dst.name)
    return added


def write_ticket(cdir: ContainerDir, text: str, info: TicketInfo, files: list[Path]) -> list[str]:
    """The agent works from the pasted text only: the ticket URL stays in meta.json and is removed from the text,
    so it has no direct link to the live thread (the engineer may have edited or hidden parts on purpose)."""
    head = [f"Title: {info.title}"] if info.title else []
    body = ("\n".join(head) + "\n\n" if head else "") + redact_ticket_url(text.strip(), info.url) + "\n"
    cdir.ticket.mkdir(parents=True, exist_ok=True)
    (cdir.ticket / TICKET_FILE).write_text(body)
    return copy_attachments(cdir.ticket, files)


def redact_ticket_url(text: str, url: str) -> str:
    """Remove links to this ticket's own thread (any scheme, trailing slash, query or anchor)."""
    url = url.strip()
    if not url:
        return text
    core = re.sub(r"^https?://", "", url).rstrip("/").split("?")[0].split("#")[0]
    pattern = r"(?:https?://)?" + re.escape(core) + r"/?(?:[?#][^\s)\]>,]*)?"
    return re.sub(pattern, "[link to this ticket removed by ncsbox]", text)


def devzone_task(data: DataRoot) -> str:
    from .templates import get_task

    return get_task(data, "devzone-ticket").render()


def parse_mcp_list(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9][\w-]*): .*? - (.+)$", line.strip())
        if not m:
            continue
        status = m.group(2).strip().lower()
        if "connected" in status and "not" not in status:
            out[m.group(1)] = "connected"
        elif "auth" in status:
            out[m.group(1)] = "needs login"
        elif "fail" in status or "error" in status:
            out[m.group(1)] = "failed"
        else:
            out[m.group(1)] = m.group(2).strip()
    return out
