"""`ncsbox` command-line interface (Typer). Thin layer over ncsbox.core."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from ncsbox.core.agent import EventTail, derive_state
from ncsbox.core.audit import setup_logging
from ncsbox.core.container import CreateRequest, DeviceRequest, Sandbox
from ncsbox.core.credentials import CredentialKind, Credentials
from ncsbox.core.docker_backend import DockerBackend
from ncsbox.core.export import ExportOptions, export_container
from ncsbox.core.image import ImageBuilder, find_host_jlink_deb
from ncsbox.core.models import (
    MODEL_CHOICES,
    AgentSettings,
    AppSource,
    NetworkMode,
    PermissionMode,
    PpkConfig,
    PpkModePolicy,
    PpkSourceSettings,
    Resources,
    SandboxMode,
    SdkMode,
)
from ncsbox.core.paths import DataRoot, DockerNames, default_root
from ncsbox.core.render import export_transcripts, transcript_html, transcript_markdown
from ncsbox.core.templates import get_task, list_tasks
from ncsbox.core.transcript import load_sessions, summarize_costs
from ncsbox.core.util import CancelToken, NcsboxError, Progress

app = typer.Typer(no_args_is_help=True, help="Sandboxes for Claude Code agents on Nordic NCS projects.")
sdk_app = typer.Typer(no_args_is_help=True, help="NCS SDK library")
agent_app = typer.Typer(no_args_is_help=True, help="Control the agent in a sandbox")
image_app = typer.Typer(no_args_is_help=True, help="Agent/proxy images")
auth_app = typer.Typer(no_args_is_help=True, help="Claude credentials (system keyring)")
hw_app = typer.Typer(no_args_is_help=True, help="Hardware overview")
net_app = typer.Typer(no_args_is_help=True, help="Network mode and allow-list")
app.add_typer(sdk_app, name="sdk")
app.add_typer(agent_app, name="agent")
app.add_typer(image_app, name="image")
app.add_typer(auth_app, name="auth")
app.add_typer(hw_app, name="hw")
app.add_typer(net_app, name="net")
mcp_app = typer.Typer(no_args_is_help=True, help="MCP servers for sandboxed agents")
ticket_app = typer.Typer(no_args_is_help=True, help="DevZone ticket of a sandbox")
app.add_typer(mcp_app, name="mcp")
app.add_typer(ticket_app, name="ticket")

con = Console()
err = Console(stderr=True)
_state: dict[str, Any] = {}


def sb() -> Sandbox:
    if "sb" not in _state:
        _state["sb"] = Sandbox(DataRoot(_state.get("root") or default_root()), DockerBackend())
    s: Sandbox = _state["sb"]
    return s


def show_progress(p: Progress) -> None:
    pct = f"{p.fraction * 100:5.1f}%" if p.fraction is not None else "  ...  "
    con.print(f"[dim]{pct}[/] {p.step} [dim]{p.detail[:80]}[/]", highlight=False)


def kv(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        k, sep, v = it.partition("=")
        if not sep:
            raise typer.BadParameter(f"expected KEY=VALUE, got {it!r}")
        out[k] = v
    return out


@app.callback()
def main(
    root: Annotated[Path | None, typer.Option(help="Data root (default ~/NcsSandbox or $NCSBOX_ROOT)")] = None,
    verbose: bool = False,
) -> None:
    _state["root"] = root
    import logging

    setup_logging(logging.DEBUG if verbose else logging.INFO)


# ---------------------------------------------------------------------------------------------- sandboxes


def resolve_model(m: str) -> str:
    """Accept exact ids or the shorthands opus / sonnet / haiku (→ the current exact id)."""
    for mid, label in MODEL_CHOICES.items():
        if m.lower() in (mid, label.split()[0].lower()):
            return mid
    if m.startswith("claude-"):
        return m
    raise NcsboxError(f"Unknown model {m!r}", details="Use one of: " + ", ".join(MODEL_CHOICES))


def ppk_from_opts(
    vdd: int | None, setup: str | None, link: str | None, source_mv: str | None, confirm: bool, max_s: int
) -> PpkConfig:
    if vdd is None or not setup:
        raise NcsboxError("PPK2 needs --ppk-vdd (mV) and --ppk-setup (physical measurement setup)")
    source = None
    policy = PpkModePolicy.AMPERE_ONLY
    if source_mv:
        lo, val, hi = (int(x) for x in source_mv.split(":"))
        source = PpkSourceSettings(voltage_min_mv=lo, voltage_mv=val, voltage_max_mv=hi, wiring_confirmed=confirm)
        policy = PpkModePolicy.AMPERE_SOURCE
    return PpkConfig(
        mode_policy=policy,
        ampere_vdd_mv=vdd,
        source=source,
        linked_device=link,
        measurement_setup=setup,
        max_capture_duration_s=max_s,
    )


@app.command()
def create(
    name: str,
    app_path: Annotated[Path | None, typer.Option("--app", help="Application folder to copy")] = None,
    git: Annotated[str | None, typer.Option(help="Git URL to clone (on the host)")] = None,
    ncs: Annotated[list[str], typer.Option(help="NCS version(s) to mount; first is active unless --active")] = [],  # noqa: B006
    active: str | None = None,
    network: NetworkMode | None = None,
    allow: Annotated[list[str] | None, typer.Option(help="Allow-list domain (restricted mode)")] = None,
    dk: Annotated[list[str], typer.Option(help="DK serial to attach")] = [],  # noqa: B006
    ppk: Annotated[str | None, typer.Option(help="PPK2 serial to attach")] = None,
    ppk_vdd: Annotated[int | None, typer.Option(help="PPK2 VDD/logic reference in mV (required with --ppk)")] = None,
    ppk_setup: Annotated[str | None, typer.Option(help="Physical measurement setup description")] = None,
    ppk_link: Annotated[str | None, typer.Option(help="Serial of the DK the PPK2 measures")] = None,
    ppk_source: Annotated[str | None, typer.Option(help="Enable source mode: MIN:VALUE:MAX in mV")] = None,
    ppk_confirm_wiring: bool = False,
    model: str | None = None,
    thinking: bool = True,
    permission: PermissionMode = PermissionMode.BYPASS,
    task: Annotated[str | None, typer.Option(help="Task template name (templates/tasks/*.md)")] = None,
    task_var: Annotated[list[str], typer.Option(help="Task template variable KEY=VALUE")] = [],  # noqa: B006
    prompt: Annotated[str | None, typer.Option(help="Free-text initial task")] = None,
    start: Annotated[bool, typer.Option("--start", help="Start the agent immediately")] = False,
    cpus: float | None = None,
    memory_gb: float | None = None,
    env: Annotated[list[str], typer.Option(help="Extra env var KEY=VALUE")] = [],  # noqa: B006
    writable_sdk: bool = False,
    allow_destructive_hw: bool = False,
    description: str = "",
    mode: Annotated[
        SandboxMode, typer.Option(help="analysis (import an app) or devzone (work a DevZone ticket)")
    ] = SandboxMode.ANALYSIS,
    ticket: Annotated[
        Path | None, typer.Option(help="devzone: text file with the pasted ticket, or - for stdin")
    ] = None,
    ticket_title: str = "",
    ticket_url: str = "",
    attach_file: Annotated[
        list[Path], typer.Option("--attach", help="devzone: ticket attachment (file or folder)")
    ] = [],  # noqa: B006
    mcp: Annotated[list[str] | None, typer.Option(help="MCP server from the library (default: devzone → all)")] = None,
    wait_mcp: Annotated[
        bool, typer.Option(help="--start with MCP servers: start the agent only once they are all logged in")
    ] = True,
) -> None:
    """Create a sandbox (default mode: analysis; use --mode devzone --ticket FILE for a DevZone ticket)."""
    s = sb()
    ticket_text = None
    if mode is SandboxMode.DEVZONE:
        if ticket is None:
            raise NcsboxError("--mode devzone needs --ticket FILE (the pasted ticket text, or - for stdin)")
        ticket_text = sys.stdin.read() if str(ticket) == "-" else ticket.expanduser().read_text()
    if not ncs:
        raise NcsboxError("Give at least one --ncs version (see: ncsbox sdk list)")
    src = (
        AppSource(kind="folder", path=app_path.expanduser().resolve())
        if app_path
        else AppSource(kind="git", url=git)
        if git
        else AppSource(kind="empty")
    )
    initial = get_task(s.data, task).render(kv(task_var)) if task else prompt
    res = s.cfg.default_resources.model_copy(update={k: v for k, v in (("cpus", cpus), ("memory_gb", memory_gb)) if v})
    devices = [DeviceRequest(serial=d) for d in dk]
    if ppk:
        devices.append(
            DeviceRequest(
                serial=ppk, ppk=ppk_from_opts(ppk_vdd, ppk_setup, ppk_link, ppk_source, ppk_confirm_wiring, 120)
            )
        )
    req = CreateRequest(
        name=name,
        app_source=src,
        sdk_versions=ncs,
        sdk_active=active or ncs[0],
        description=description,
        sdk_mode=SdkMode.WRITABLE_COPY if writable_sdk else SdkMode.READ_ONLY,
        network_mode=network,
        allow_list=allow,
        resources=Resources.model_validate(res.model_dump()),
        agent=AgentSettings(
            model=resolve_model(model) if model else s.cfg.default_model,
            thinking=thinking,
            permission_mode=permission,
            initial_task=initial,
            start_immediately=start,
            allow_destructive_hw=allow_destructive_hw,
        ),
        devices=devices,
        extra_env=kv(env),
        initial_prompt=initial,
        mode=mode,
        ticket_text=ticket_text,
        ticket_title=ticket_title,
        ticket_url=ticket_url,
        ticket_files=[f.expanduser() for f in attach_file],
        mcp=mcp,
        wait_for_mcp=wait_mcp,
    )
    cancel = CancelToken()
    try:
        meta = s.create(req, show_progress, cancel)
    except KeyboardInterrupt:
        cancel.cancel()
        raise
    con.print(f"[green]Created[/] {meta.name}: {s.cdir(meta.name).path}")
    if meta.pending_start:
        con.print(
            f"The agent starts once these MCP servers are logged in: {', '.join(meta.pending_start.waiting_for)}\n"
            f"  log in:              ncsbox mcp login {meta.name}\n"
            f"  start without them:  ncsbox agent start {meta.name}"
        )


@app.command("list")
def list_cmd(as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """List sandboxes."""
    s = sb()
    rows = []
    for m in s.metas():
        st = s.status(m.name)
        agent = derive_state(
            EventTail(s.cdir(m.name).events).read_new(), st == "running" and s.agent.is_running(m)
        ).value
        rows.append(
            {
                "name": m.name,
                "container": st,
                "agent": agent,
                "network": m.network_mode.value,
                "ncs": m.sdk_active,
                "devices": len(m.devices),
                "created": m.created_at.strftime("%Y-%m-%d %H:%M"),
                "cost": _cost_str(s, m.name),
            }
        )
    if as_json:
        con.print_json(json.dumps(rows))
        return
    cols = ("name", "container", "agent", "network", "ncs", "devices", "cost", "created")
    t = Table(*cols)
    for r in rows:
        t.add_row(*(str(r[k]) for k in cols))
    con.print(t)


def _cost_str(s: Sandbox, name: str) -> str:
    c = summarize_costs(load_sessions(s.cdir(name).transcripts), s.cfg.pricing_overrides)
    return f"{'≈' if c.estimated and c.cost_usd else ''}${c.cost_usd:.2f}"


@app.command()
def info(name: str) -> None:
    """Show a sandbox's meta.json."""
    con.print_json(sb().load(name).model_dump_json())


@app.command("start")
def start_cmd(name: str) -> None:
    """Start a stopped sandbox container (re-attaches its devices)."""
    warning = sb().start(name)
    con.print(f"{name}: running")
    if warning:
        err.print(f"[yellow]warning:[/] {warning}")


@app.command("model")
def model_cmd(
    name: str, model: Annotated[str, typer.Argument(help="opus | sonnet | haiku or an exact model id")]
) -> None:
    """Change a sandbox's model (the agent is restarted and resumes the conversation)."""
    mid = resolve_model(model)
    sb().set_model(name, mid)
    con.print(f"{name}: model {mid}")


@app.command("stop")
def stop_cmd(name: str) -> None:
    """Stop a sandbox container."""
    sb().stop(name)
    con.print(f"{name}: stopped")


@app.command()
def recreate(
    name: str,
    image: Annotated[str | None, typer.Option(help="Use this image tag")] = None,
    ncs: Annotated[list[str] | None, typer.Option(help="New NCS version set")] = None,
    active: str | None = None,
    cpus: float | None = None,
    memory_gb: float | None = None,
) -> None:
    """Recreate the container from meta.json (restarts it; the conversation is resumed)."""
    s = sb()

    def edit(m: Any) -> Any:
        if image:
            m.image_tag = image
        if ncs:
            m.sdk_versions = ncs
            m.sdk_active = active or (m.sdk_active if m.sdk_active in ncs else ncs[0])
        elif active:
            m.sdk_active = active
        if cpus:
            m.resources.cpus = cpus
        if memory_gb:
            m.resources.memory_gb = memory_gb
        return m

    s.recreate(name, edit, show_progress)
    con.print(f"{name}: recreated")


@app.command()
def attach(
    name: str,
    serial: str,
    ppk_vdd: int | None = None,
    ppk_setup: str | None = None,
    ppk_link: str | None = None,
    ppk_source: Annotated[str | None, typer.Option(help="MIN:VALUE:MAX mV")] = None,
    ppk_confirm_wiring: bool = False,
    max_capture_s: int = 120,
    unknown: Annotated[bool, typer.Option(help="Advanced: attach an arbitrary USB serial device")] = False,
) -> None:
    """Attach a USB device (DK / PPK2 / serial) by serial number."""
    s = sb()
    dev = next((d for d in s.usb.scan() if d.info.serial == serial), None)
    if dev and dev.owner:
        raise NcsboxError(f"{serial} is already attached to '{dev.owner}'")
    ppk_cfg = None
    if dev and dev.type and dev.type.value == "ppk2":
        ppk_cfg = ppk_from_opts(ppk_vdd, ppk_setup, ppk_link, ppk_source, ppk_confirm_wiring, max_capture_s)
    if unknown:
        err.print("[yellow]Warning:[/] attaching an unclassified USB device gives the agent full access to it.")
    s.attach(name, serial, ppk_cfg, unknown)
    con.print(f"attached {serial} → {name}")


@app.command()
def detach(
    name: str, serial: str, kill: Annotated[bool, typer.Option(help="Kill processes holding it open")] = False
) -> None:
    """Detach a device. Processes that already have it open keep access until they exit (see --kill)."""
    holders = sb().detach(name, serial, kill)
    if holders:
        err.print("[yellow]Still open by:[/] " + "; ".join(f"{h.pid} {h.cmdline}" for h in holders))
        err.print("Re-run with --kill to terminate them.")
    con.print(f"detached {serial} from {name}")


@app.command()
def prompt(
    name: str,
    text: Annotated[str, typer.Argument(help="Prompt text, or - for stdin")],
    wait: Annotated[bool, typer.Option(help="Wait until the agent is idle, then send")] = False,
) -> None:
    """Send a prompt to the agent (queued if it is busy)."""
    s = sb()
    if text == "-":
        text = sys.stdin.read()
    if wait:
        _wait_idle(s, name)
    con.print(s.send_prompt(name, text))


def _wait_idle(s: Sandbox, name: str, timeout: float = 3600) -> None:
    meta = s.load(name)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if s.agent.state(meta, s.cdir(name)).value in ("idle", "waiting-for-input"):
            return
        time.sleep(2)
    raise NcsboxError("Timed out waiting for the agent to become idle")


@app.command()
def report(name: str) -> None:
    """Ask the agent to write a report (templates/report_prompt.md)."""
    con.print(sb().ask_report(name))


@app.command()
def export(
    name: str,
    dest: Path | None = None,
    source: bool = False,
    pdf: bool = False,
    measurements_raw: bool = False,
    no_patch: bool = False,
    no_transcript: bool = False,
) -> None:
    """Export reports, patches, transcript, logs and measurements."""
    s = sb()
    opts = ExportOptions(
        source=source,
        reports_pdf=pdf,
        measurements_raw=measurements_raw,
        patch=not no_patch,
        transcript=not no_transcript,
        destination=dest,
    )
    res = export_container(
        s.cdir(name),
        opts,
        s.cfg.export_dir or s.data.exports,
        transcript_exporter=export_transcripts,
        progress=show_progress,
    )
    s.audit(name).write("exported", path=str(res.path), files=len(res.files))
    con.print(f"[green]Exported[/] {len(res.files)} files → {res.path}")
    for sk in res.skipped:
        err.print(f"[yellow]skipped:[/] {sk}")


@app.command()
def delete(
    name: str,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    export_first: Annotated[bool, typer.Option("--export/--no-export")] = True,
) -> None:
    """Delete a sandbox (exports first unless --no-export)."""
    s = sb()
    if export_first and s.exists(name):
        export(name)
    elif not yes:
        typer.confirm(f"Delete {name} WITHOUT exporting?", abort=True)
    if not yes:
        typer.confirm(f"Delete sandbox {name} and its folder?", abort=True)
    s.delete(name, show_progress)
    con.print(f"[red]Deleted[/] {name}")


@app.command("delete-stopped")
def delete_stopped(
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    export_first: Annotated[bool, typer.Option("--export/--no-export")] = True,
) -> None:
    """Delete all sandboxes whose container is not running."""
    s = sb()
    names = [m.name for m in s.metas() if s.status(m.name) != "running"]
    if not names:
        con.print("nothing to delete")
        return
    if not yes:
        typer.confirm(f"Delete {', '.join(names)}?", abort=True)
    for n in names:
        if export_first:
            export(n)
        s.delete(n)
        con.print(f"[red]Deleted[/] {n}")


@app.command()
def shell(
    name: str,
    root: Annotated[bool, typer.Option(help="Root shell (confirmation required)")] = False,
    watch: Annotated[bool, typer.Option(help="Attach to the agent's tmux session")] = False,
) -> None:
    """Open a shell in the sandbox (or attach to the agent with --watch)."""
    s = sb()
    meta = s.load(name)
    if watch:
        cmd = s.agent.attach_command(meta)
    else:
        if root:
            typer.confirm("Open a ROOT shell in the sandbox?", abort=True)
            s.audit(name).write("root-shell-opened")
        cmd = [
            "docker",
            "exec",
            "-it",
            "-u",
            "root" if root else "agent",
            "-w",
            "/workspace",
            DockerNames(name).container,
            "bash",
            "-l",
        ]
    os.execvp(cmd[0], cmd)


@app.command()
def events(name: str, follow: Annotated[bool, typer.Option("--follow", "-f")] = False) -> None:
    """Print the agent's activity events."""
    s = sb()
    tail = EventTail(s.cdir(name).events)
    while True:
        for e in tail.read_new():
            ts = time.strftime("%H:%M:%S", time.localtime(e.get("ts", 0)))
            con.print(
                f"[dim]{ts}[/] {e.get('event', ''):<18} {e.get('tool') or '':<10} {e.get('summary', '')[:100]}",
                highlight=False,
            )
        if not follow:
            return
        time.sleep(1)


@app.command()
def reconcile(cleanup: Annotated[bool, typer.Option(help="Remove orphaned resources/folders")] = False) -> None:
    """Startup reconciliation: orphans, stale device ownership, stale device nodes."""
    s = sb()
    rep = s.reconcile()
    con.print_json(json.dumps(rep.__dict__, default=str))
    if cleanup and (rep.orphan_resources or rep.orphan_folders):
        s.cleanup_orphans(rep)
        con.print("orphans removed")


@app.command()
def gui() -> None:
    """Open the desktop application."""
    from ncsbox.gui.app import main as gui_main

    raise SystemExit(gui_main([sys.argv[0]]))


@app.command()
def doctor() -> None:
    """Check host prerequisites and ncsbox state; prints a fix for every problem."""
    from ncsbox.core.doctor import run_all

    try:
        s: Sandbox | None = sb()
    except NcsboxError:
        s = None  # Docker unreachable: still run the host checks
    worst = "ok"
    group = ""
    for c in run_all(sb=s):
        if c.group != group:
            group = c.group
            con.print(f"[bold]{group}[/]")
        color = {"ok": "green", "warn": "yellow", "fail": "red"}[c.status]
        con.print(f"  [{color}]{c.status.upper():4}[/] {c.name}: {c.detail}", highlight=False)
        if c.fix:
            prefix = "sudo sh -c " if c.needs_root else ""
            fix = f"{prefix}{shlex.quote(c.fix)}" if c.needs_root else c.fix
            con.print(f"       fix: {fix}", highlight=False)
        if c.status == "fail" or (c.status == "warn" and worst == "ok"):
            worst = c.status
    raise typer.Exit(1 if worst == "fail" else 0)


@app.command()
def watch(
    notify: Annotated[bool, typer.Option(help="Desktop notifications (notify-send)")] = True,
    feed: Annotated[bool, typer.Option(help="Print the live activity feed")] = True,
) -> None:
    """Foreground monitor: activity feed, state changes, notifications, queued prompts, hotplug re-attach."""
    from ncsbox.core.monitor import Monitor, MonitorEvent, desktop_notify, format_event

    s = sb()
    s.on_hotplug = lambda c, ser, msg: con.print(f"[cyan]{c}[/] [magenta]hotplug[/] {msg}", highlight=False)
    s.start_hotplug()

    def on_event(ev: MonitorEvent) -> None:
        color = {"error": "red", "cost-warning": "red", "needs-input": "yellow", "finished": "green"}.get(
            ev.kind, "dim"
        )
        con.print(f"[cyan]{ev.container}[/] [{color}]{ev.kind}[/] {ev.message}", highlight=False)
        if notify:
            desktop_notify(ev)

    mon = Monitor(s, on_event)
    for m in s.metas():
        mon.watch(m.name)
    seen = {n: len(w.events) for n, w in mon.watches.items()}
    con.print("watching (Ctrl-C to stop)")
    try:
        while True:
            mon.poll()
            if feed:
                for n, w in mon.watches.items():
                    for e in w.events[seen.get(n, 0) :]:
                        con.print(f"[cyan]{n}[/] {format_event(e)}", highlight=False)
                    seen[n] = len(w.events)
            time.sleep(1)
    except KeyboardInterrupt:
        s.stop_hotplug()


@app.command()
def transcript(
    name: str,
    fmt: Annotated[str, typer.Option("--format", help="md | html")] = "md",
    out: Annotated[Path | None, typer.Option(help="Write to file instead of stdout")] = None,
    full: Annotated[bool, typer.Option(help="Do not truncate tool outputs")] = False,
) -> None:
    """Render the agent's conversation (thinking, tool calls, results) as Markdown or HTML."""
    s = sb()
    sessions = load_sessions(s.cdir(name).transcripts)
    text = transcript_html(sessions, name, full) if fmt == "html" else transcript_markdown(sessions, name, full)
    if out:
        out.write_text(text)
        con.print(f"wrote {out}")
    else:
        sys.stdout.write(text)


@app.command()
def cost(name: str) -> None:
    """Token usage and cost per session (estimated from usage unless Claude Code reported it)."""
    s = sb()
    sessions = load_sessions(s.cdir(name).transcripts)
    t = Table("session", "started", "models", "prompts", "tools", "in+cache", "output", "cost")
    for x in sessions:
        u = x.usage()
        c, est = x.cost(s.cfg.pricing_overrides)
        t.add_row(
            x.id[:8],
            x.started.astimezone().strftime("%m-%d %H:%M") if x.started else "",
            ", ".join(x.models),
            str(sum(1 for p in x.prompts if p.origin == "human")),
            str(len(x.tool_calls)),
            f"{u.total_input:,}",
            f"{u.output_tokens:,}",
            f"{'≈' if est else ''}${c:.4f}",
        )
    tot = summarize_costs(sessions, s.cfg.pricing_overrides)
    con.print(t)
    con.print(
        f"total {'≈' if tot.estimated else ''}${tot.cost_usd:.4f} over {tot.sessions} session(s)"
        + (f"; no price for: {', '.join(tot.unknown_models)}" if tot.unknown_models else "")
    )
    if tot.estimated:
        con.print("[dim]≈ = estimated from token usage at API list prices (subscriptions are not billed per token)[/]")


# ---------------------------------------------------------------------------------------------- agent


@agent_app.command("start")
def agent_start(
    name: str,
    prompt: str | None = None,
    task: str | None = None,
    task_var: Annotated[list[str], typer.Option()] = [],  # noqa: B006
    resume: Annotated[bool, typer.Option("--continue", help="Resume the last conversation")] = False,
) -> None:
    s = sb()
    text = get_task(s.data, task).render(kv(task_var)) if task else prompt
    if text is None and not resume and s.load(name).pending_start:
        con.print("started without waiting for the MCP login" if s.cancel_mcp_wait(name) else "already running")
        return
    con.print("started" if s.start_agent(name, text, resume) else "already running")


@agent_app.command("stop")
def agent_stop(name: str) -> None:
    s = sb()
    s.agent.stop(s.load(name))
    s.audit(name).write("agent-stopped")


@agent_app.command("restart")
def agent_restart(name: str) -> None:
    s = sb()
    s.agent.restart(s.load(name), s.creds.auth_env())
    s.audit(name).write("agent-restarted")


@agent_app.command("interrupt")
def agent_interrupt(name: str, hard: bool = False) -> None:
    s = sb()
    s.agent.interrupt(s.load(name), hard)
    s.audit(name).write("agent-interrupted", hard=hard)


@agent_app.command("status")
def agent_status(name: str) -> None:
    s = sb()
    con.print(s.agent.state(s.load(name), s.cdir(name)).value)


@agent_app.command("tasks")
def agent_tasks() -> None:
    for t in list_tasks(sb().data):
        extra = f" (vars: {', '.join(t.variables)})" if t.variables else ""
        con.print(f"{t.name:<20} {t.title}{extra}")


# ---------------------------------------------------------------------------------------------- hardware / network


@hw_app.command("list")
def hw_list(
    show_all: Annotated[bool, typer.Option("--all", help="Include non-Nordic/SEGGER USB devices")] = False,
) -> None:
    """Hardware overview: connected Nordic/SEGGER devices and their owners."""
    t = Table("serial", "type", "product", "vid:pid", "usb", "ttys", "owner")
    s = sb()
    scan = s.usb.scan()
    for d in scan:
        if d.type is None and not show_all:
            continue
        t.add_row(
            d.info.serial,
            d.type.value if d.type else "-",
            d.info.product,
            f"{d.info.vid}:{d.info.pid}",
            d.info.usb_node,
            " ".join(x.name for x in d.info.ttys),
            d.owner or "free",
        )
    present = {d.info.serial for d in scan}
    for ser, owner in s.owners().items():
        if ser not in present:
            t.add_row(ser, "?", "", "", "", "", f"{owner} (disconnected)")
    con.print(t)


@net_app.command("mode")
def net_mode(name: str, mode: NetworkMode) -> None:
    con.print(sb().set_network_mode(name, mode))


@net_app.command("allow")
def net_allow(name: str, domains: list[str]) -> None:
    """Replace the restricted-mode allow-list (live reload)."""
    con.print("active allow-list: " + ", ".join(sb().set_allow_list(name, domains)))


@net_app.command("log")
def net_log(name: str, tail: int = 100) -> None:
    """Proxy log: ALLOW, DENY (policy) or BLOCKED (firewall: private/LAN address, or unreachable)."""
    colors = {"allow": "green", "deny": "red", "blocked": "yellow"}
    for e in sb().network.proxy_log(name, tail):
        con.print(
            f"[{colors[e.decision]}]{e.decision.upper():<7}[/] {e.time} {e.method:<7} {e.host}:{e.port or ''}",
            highlight=False,
        )


@mcp_app.command("list")
def mcp_list() -> None:
    """MCP servers in the library (Settings) and the hosts each needs."""
    for m in sb().cfg.mcp_servers:
        con.print(
            f"[bold]{m.name}[/]  {m.url}  ({m.login})\n   {m.description}\n   hosts: {', '.join(m.all_hosts)}",
            highlight=False,
        )


@mcp_app.command("set")
def mcp_set(name: str, servers: Annotated[list[str] | None, typer.Argument()] = None) -> None:
    """Set the sandbox's MCP servers (none = remove all). Restarts a running agent."""
    sb().set_mcp_servers(name, servers or [])
    con.print(f"{name}: MCP servers {', '.join(servers or []) or 'none'}")


@mcp_app.command("status")
def mcp_status(name: str) -> None:
    for server, st in sb().mcp_status(name).items():
        color = {"connected": "green", "needs login": "yellow", "failed": "red"}.get(st, "white")
        con.print(f"{server:<20} [{color}]{st}[/]")


@mcp_app.command("login")
def mcp_login(name: str, server: Annotated[list[str] | None, typer.Argument()] = None) -> None:
    """Interactive OAuth login for the sandbox's MCP servers (paste-back flow, runs in this terminal)."""
    from ncsbox.core.launch import mcp_login_argv

    s = sb()
    names = server or [m.name for m in s.load(name).mcp_servers]
    if not names:
        raise NcsboxError(f"{name} has no MCP servers")
    s.audit(name).write("mcp-login-started", servers=names)
    subprocess.run(mcp_login_argv(name, names), check=False)
    if s.load(name).pending_start:
        result = s.check_pending_start(name)
        if result == "started":
            con.print("[green]All MCP servers are logged in: agent started[/]")
        else:
            st = s.mcp_status(name)
            missing = [n for n in s.load(name).pending_start.waiting_for if st.get(n) != "connected"]  # type: ignore[union-attr]
            con.print(
                f"[yellow]Agent still waiting[/] for: {', '.join(missing)}. "
                f"Run `ncsbox mcp login {name}` again, or `ncsbox agent start {name}` to start without them."
            )


@ticket_app.command("add")
def ticket_add(name: str, files: list[Path]) -> None:
    """Add attachments to a DevZone sandbox's Ticket folder (the agent is notified)."""
    added = sb().add_ticket_files(name, [f.expanduser() for f in files])
    con.print(f"added to /workspace/Ticket: {', '.join(added)}")


@ticket_app.command("show")
def ticket_show(name: str) -> None:
    from ncsbox.core.container import TICKET_FILE

    s = sb()
    sys.stdout.write((s.cdir(name).ticket / TICKET_FILE).read_text())


# ---------------------------------------------------------------------------------------------- sdk / image / auth


@sdk_app.command("scan")
def sdk_scan(root: Annotated[list[Path] | None, typer.Option()] = None) -> None:
    """Detect NCS installs (default roots from config)."""
    s = sb()
    t = Table("version", "nrf/VERSION", "toolchain", "match", "in library", "path")
    for d in s.library.scan(root or s.cfg.ncs_scan_roots):
        t.add_row(
            d.name,
            d.nrf_version or "?",
            d.toolchain.id if d.toolchain else "-",
            "exact" if d.toolchain_exact else "[yellow]guess[/]",
            "yes" if d.in_library else "",
            str(d.path),
        )
    con.print(t)


@sdk_app.command("import")
def sdk_import(
    version: str,
    root: Path | None = None,
    toolchain: Annotated[str | None, typer.Option(help="Override toolchain id")] = None,
    confirm: Annotated[bool, typer.Option(help="Confirm a guessed toolchain")] = False,
) -> None:
    """Copy an NCS workspace + its toolchain into the library (rsync, resumable, Ctrl-C to cancel)."""
    s = sb()
    found = next((d for d in s.library.scan([root] if root else s.cfg.ncs_scan_roots) if d.name == version), None)
    if found is None:
        raise NcsboxError(f"NCS {version} not found in {root or s.cfg.ncs_scan_roots}")
    tc = found.toolchain
    if toolchain:
        from ncsbox.core.sdk import read_toolchains

        tc = next((t for t in read_toolchains(found.path.parent) if t.id == toolchain), None)
        confirm = True
    if tc is None:
        raise NcsboxError(f"No toolchain found for {version}")
    if not found.toolchain_exact and not confirm:
        raise NcsboxError(
            f"{version} is not in toolchains.json; suggested toolchain {tc.id} "
            f"(serves {', '.join(tc.ncs_versions)}). Re-run with --confirm or --toolchain ID."
        )
    cancel = CancelToken()
    try:
        v = s.library.import_sdk(found, tc, confirm, show_progress, cancel)
    except KeyboardInterrupt:
        cancel.cancel()
        raise
    con.print(f"[green]Imported[/] {v.version} ({v.size_bytes / 1e9:.1f} GB) with toolchain {v.toolchain_id}")


@sdk_app.command("available")
def sdk_available(limit: int = 20) -> None:
    """NCS versions that can be downloaded (needs the agent image and internet)."""
    from ncsbox.core.download import available_versions

    s = sb()
    if not s.cfg.image_tag:
        raise NcsboxError("Build the agent image first: ncsbox image build")
    have = set(s.library.index().versions)
    for v in available_versions(s.b, s.cfg.image_tag)[:limit]:
        con.print(f"{v:<12} {'in library' if v in have else ''}")


@sdk_app.command("download")
def sdk_download(
    version: str, shallow: Annotated[bool, typer.Option(help="Shallow git clones (smaller, no history)")] = False
) -> None:
    """Download an NCS version + toolchain into the library (temporary container with internet)."""
    from ncsbox.core.download import download_ncs

    s = sb()
    if not s.cfg.image_tag:
        raise NcsboxError("Build the agent image first: ncsbox image build")
    cancel = CancelToken()
    try:
        v = download_ncs(s.library, s.b, s.cfg.image_tag, version, shallow, show_progress, cancel)
    except KeyboardInterrupt:
        cancel.cancel()
        raise
    con.print(f"[green]Downloaded[/] {v.version} ({v.size_bytes / 1e9:.1f} GB) with toolchain {v.toolchain_id}")


@sdk_app.command("list")
def sdk_list() -> None:
    s = sb()
    usage = s.library.usage(s.metas())
    idx = s.library.index()
    t = Table("version", "toolchain", "size", "imported", "used by")
    for v in idx.versions.values():
        tc = idx.toolchains.get(v.toolchain_id)
        size = (v.size_bytes + (tc.size_bytes if tc else 0)) / 1e9
        t.add_row(
            v.version,
            v.toolchain_id,
            f"{size:.1f} GB",
            v.imported_at.strftime("%Y-%m-%d"),
            ", ".join(usage.get(v.version, [])) or "-",
        )
    con.print(t)


@sdk_app.command("delete")
def sdk_delete(version: str) -> None:
    s = sb()
    s.library.delete(version, s.metas())
    con.print(f"deleted {version}")


@image_app.command("build")
def image_build(
    jlink_deb: Annotated[Path | None, typer.Option(help="SEGGER J-Link .deb (saved in config)")] = None,
    proxy_only: bool = False,
    agent_only: bool = False,
) -> None:
    """Build the agent and proxy images and make them the defaults for new sandboxes."""
    s = sb()
    if jlink_deb:
        s.cfg.jlink_deb = jlink_deb.expanduser().resolve()
    if s.cfg.jlink_deb is None and (cands := find_host_jlink_deb()):
        s.cfg.jlink_deb = cands[0]
        con.print(f"using J-Link package {cands[0]}")
    b = ImageBuilder(s.b, s.data)

    def logline(line: str) -> None:
        if line.strip():
            con.print(f"[dim]{line}[/]", highlight=False)

    if not agent_only:
        s.cfg.proxy_image_tag = b.build_proxy(logline)
        con.print(f"[green]proxy image[/] {s.cfg.proxy_image_tag}")
    if not proxy_only:
        s.cfg.image_tag = b.build_agent(s.cfg, logline)
        con.print(f"[green]agent image[/] {s.cfg.image_tag}")
    s.save_config()


@auth_app.command("set-token")
def auth_set_token() -> None:
    """Store a CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`)."""
    Credentials().set(CredentialKind.OAUTH_TOKEN, typer.prompt("OAuth token", hide_input=True))
    con.print("stored")


@auth_app.command("set-api-key")
def auth_set_api_key() -> None:
    """Store an ANTHROPIC_API_KEY."""
    Credentials().set(CredentialKind.API_KEY, typer.prompt("API key", hide_input=True))
    con.print("stored")


@auth_app.command("status")
def auth_status() -> None:
    kinds = Credentials().configured()
    con.print(", ".join(k.value for k in kinds) if kinds else "no credentials stored")


def run() -> None:
    try:
        app()
    except NcsboxError as e:
        err.print(f"[red]error:[/] {e}")
        if e.details:
            err.print(e.details, highlight=False)
        raise SystemExit(1) from e


if __name__ == "__main__":
    run()
