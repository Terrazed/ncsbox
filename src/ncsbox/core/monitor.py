"""Live monitoring of all sandboxes: activity feed, agent state, notifications, prompt-queue flushing.

The GUI calls `Monitor.poll()` from a timer in a worker thread; `ncsbox watch` calls it in a loop.
Everything is derived from host-side files (home/.ncsbox/events.jsonl and transcripts), plus
one cheap `tmux has-session` check per running container per poll.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .agent import AgentState, EventTail, derive_state, is_idle_reminder
from .container import Sandbox
from .transcript import load_sessions, summarize_costs

log = logging.getLogger("ncsbox.monitor")

Kind = Literal[
    "state",
    "finished",
    "needs-input",
    "error",
    "queued-delivered",
    "cost-warning",
    "turns-warning",
    "agent-started",
]
MCP_CHECK_S = 10.0  # `claude mcp list` connects to every server: check a waiting sandbox at most this often


@dataclass
class MonitorEvent:
    container: str
    kind: Kind
    message: str
    ts: float = field(default_factory=time.time)


@dataclass
class ContainerWatch:
    tail: EventTail
    events: list[dict[str, Any]] = field(default_factory=list)  # bounded history for the activity feed
    state: AgentState = AgentState.STOPPED
    cost_usd: float = 0.0
    cost_estimated: bool = True
    human_prompts: int = 0
    warned_cost: bool = False
    warned_turns: bool = False


FEED_LIMIT = 2000


def format_event(e: dict[str, Any]) -> str:
    """One activity-feed line."""
    ts = time.strftime("%H:%M:%S", time.localtime(float(e.get("ts") or 0)))
    ev = str(e.get("event", ""))
    tool = e.get("tool") or ""
    summ = " ".join(str(e.get("summary") or "").split())[:140]
    if ev == "PostToolUseFailure":
        return f"{ts}  ✗ {tool}: {summ}  — {str(e.get('error', ''))[:80]}"
    if ev == "PreToolUse":
        return f"{ts}  → {tool}: {summ}"
    if ev == "PostToolUse":
        return f"{ts}  ✓ {tool}"
    if ev == "UserPromptSubmit":
        return f"{ts}  ▶ prompt: {summ}"
    if ev == "Stop":
        return f"{ts}  ■ turn finished"
    if ev == "StopFailure":
        return f"{ts}  ! turn failed: {str(e.get('error', ''))[:120]}"
    if ev in ("Notification", "PermissionRequest"):
        return f"{ts}  ? {ev}: {summ}"
    return f"{ts}  · {ev} {tool} {summ}".rstrip()


class Monitor:
    def __init__(
        self, sandbox: Sandbox, on_event: Callable[[MonitorEvent], None] | None = None, cost_refresh_s: float = 30.0
    ) -> None:
        self.sb = sandbox
        self.on_event = on_event
        self.watches: dict[str, ContainerWatch] = {}
        self.cost_refresh_s = cost_refresh_s
        self._last_cost: dict[str, float] = {}
        self._last_mcp_check: dict[str, float] = {}

    def watch(self, name: str) -> ContainerWatch:
        if name not in self.watches:
            w = ContainerWatch(EventTail(self.sb.cdir(name).events))
            w.events = w.tail.read_new()[-FEED_LIMIT:]  # history; no notifications for the past
            meta = self.sb.load(name)
            w.state = derive_state(w.events, self.sb.status(name) == "running" and self.sb.agent.is_running(meta))
            w.human_prompts = sum(
                1
                for e in w.events
                if e.get("event") == "UserPromptSubmit"
                and not str(e.get("summary", "")).startswith(("<task-notification>", "[ncsbox"))
            )
            self.watches[name] = w
            self._refresh_cost(name, w)
        return self.watches[name]

    def _emit(self, ev: MonitorEvent, out: list[MonitorEvent]) -> None:
        out.append(ev)
        if self.on_event:
            try:
                self.on_event(ev)
            except Exception:
                log.exception("monitor callback failed")

    def _refresh_cost(self, name: str, w: ContainerWatch) -> None:
        s = summarize_costs(load_sessions(self.sb.cdir(name).transcripts), self.sb.cfg.pricing_overrides)
        w.cost_usd, w.cost_estimated = s.cost_usd, s.estimated
        self._last_cost[name] = time.monotonic()

    def _check_pending(self, name: str, out: list[MonitorEvent]) -> None:
        now = time.monotonic()
        if now - self._last_mcp_check.get(name, -MCP_CHECK_S) < MCP_CHECK_S:
            return
        self._last_mcp_check[name] = now
        try:
            if self.sb.check_pending_start(name) == "started":
                self._emit(MonitorEvent(name, "agent-started", "MCP servers logged in: agent started"), out)
        except Exception as ex:
            log.warning("pending start check failed for %s: %s", name, ex)

    def poll(self) -> list[MonitorEvent]:
        out: list[MonitorEvent] = []
        names = {m.name: m for m in self.sb.metas()}
        for gone in set(self.watches) - set(names):
            del self.watches[gone]
        for name, meta in names.items():
            if meta.pending_start is not None:
                self._check_pending(name, out)
            w = self.watch(name)
            new = w.tail.read_new()
            w.events = (w.events + new)[-FEED_LIMIT:]
            running = self.sb.status(name) == "running" and self.sb.agent.is_running(meta)
            st = derive_state(w.events, running)
            for e in new:
                ev = e.get("event")
                summ = str(e.get("summary") or "")
                if ev == "UserPromptSubmit" and not summ.startswith(("<task-notification>", "[ncsbox")):
                    w.human_prompts += 1
                elif ev == "Stop":
                    self._emit(MonitorEvent(name, "finished", "Agent finished its turn"), out)
                elif ev == "StopFailure":
                    self._emit(MonitorEvent(name, "error", f"Agent turn failed: {e.get('error', '')}"[:200]), out)
                elif ev in ("Notification", "PermissionRequest") and not is_idle_reminder(e):
                    self._emit(MonitorEvent(name, "needs-input", summ[:200] or "Agent needs input"), out)
            if st != w.state:
                self._emit(MonitorEvent(name, "state", f"{w.state.value} → {st.value}"), out)
                w.state = st
            if new and running:
                try:
                    sent = self.sb.agent.on_events(meta, self.sb.cdir(name), new)
                except Exception as ex:
                    log.warning("queued prompt delivery failed for %s: %s", name, ex)
                    sent = None
                if sent:
                    self.sb.audit(name).write("queued-prompt-delivered", text=sent)
                    self._emit(MonitorEvent(name, "queued-delivered", f"Queued prompt sent: {sent[:80]}"), out)
            turn_ended = any(e.get("event") in ("Stop", "StopFailure") for e in new)
            if turn_ended or time.monotonic() - self._last_cost.get(name, 0) > self.cost_refresh_s:
                self._refresh_cost(name, w)
            lim = meta.agent.cost_warning_usd
            if lim is not None and w.cost_usd >= lim and not w.warned_cost:
                w.warned_cost = True
                self._emit(
                    MonitorEvent(
                        name,
                        "cost-warning",
                        f"Session cost {'≈' if w.cost_estimated else ''}${w.cost_usd:.2f} "
                        f"reached the warning threshold ${lim:.2f}",
                    ),
                    out,
                )
            tl = meta.agent.turns_warning
            if tl is not None and w.human_prompts >= tl and not w.warned_turns:
                w.warned_turns = True
                self._emit(MonitorEvent(name, "turns-warning", f"{w.human_prompts} prompts sent (threshold {tl})"), out)
        return out


def desktop_notify(ev: MonitorEvent) -> None:
    """notify-send for the CLI watcher (the GUI uses its tray icon instead)."""
    if ev.kind in ("state", "queued-delivered") or not shutil.which("notify-send"):
        return
    urgency = "critical" if ev.kind in ("error", "cost-warning") else "normal"
    subprocess.run(
        ["notify-send", "-a", "ncsbox", "-u", urgency, f"ncsbox: {ev.container}", ev.message],
        check=False,
        capture_output=True,
    )
