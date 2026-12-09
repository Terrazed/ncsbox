"""Run and drive the Claude Code agent inside a sandbox (tmux), track its state from hook events.

* tmux uses a dedicated socket (`tmux -L ncsbox`, session `agent`). A tmux *server* only
  inherits the environment of the process that starts it, so every (re)start kills that
  server and starts a new one from a `docker exec` that carries the credential env var.
* Prompts are delivered with load-buffer + bracketed paste-buffer + Enter, so embedded
  newlines don't submit early (verified in phase 1).
* State comes from home/.ncsbox/events.jsonl written by the ncsbox-hook script.
"""

from __future__ import annotations

import base64
import json
import shlex
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .docker_backend import Backend, check, sh_script
from .models import ContainerMeta, PermissionMode, PromptDelivery
from .paths import ContainerDir, DockerNames
from .util import NcsboxError, utcnow_iso

TMUX = "tmux -L ncsbox"
SESSION = "agent"


class AgentState(StrEnum):
    STOPPED = "stopped"
    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting-for-input"
    ERROR = "error"


_EVENT_STATE = {
    "SessionStart": AgentState.IDLE,
    "UserPromptSubmit": AgentState.WORKING,
    "PreToolUse": AgentState.WORKING,
    "PostToolUse": AgentState.WORKING,
    "PostToolUseFailure": AgentState.WORKING,
    "SubagentStart": AgentState.WORKING,
    "SubagentStop": AgentState.WORKING,
    "PreCompact": AgentState.WORKING,
    "Stop": AgentState.IDLE,
    "StopFailure": AgentState.ERROR,
    "PermissionRequest": AgentState.WAITING,
    "Notification": AgentState.WAITING,
    "SessionEnd": AgentState.STOPPED,
}

TURN_END = {"Stop", "StopFailure"}


def is_idle_reminder(e: dict[str, Any]) -> bool:
    """Claude Code nags after ~60 s of idleness; that is not a request for input."""
    return e.get("event") == "Notification" and (
        e.get("ntype") == "idle_prompt" or "waiting for your input" in str(e.get("summary", "")).lower()
    )


def derive_state(events: list[dict[str, Any]], session_alive: bool) -> AgentState:
    if not session_alive:
        return AgentState.STOPPED
    state = AgentState.IDLE
    for e in events:
        if is_idle_reminder(e):
            continue
        state = _EVENT_STATE.get(str(e.get("event")), state)
    return AgentState.IDLE if state is AgentState.STOPPED else state  # session alive → not stopped


class EventTail:
    """Incremental reader for events.jsonl (tolerates partial last lines and truncation)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self._partial = ""

    def read_new(self) -> list[dict[str, Any]]:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return []
        if size < self.offset:  # truncated/rotated
            self.offset, self._partial = 0, ""
        with self.path.open() as f:
            f.seek(self.offset)
            chunk = f.read()
            self.offset = f.tell()
        lines = (self._partial + chunk).split("\n")
        self._partial = lines.pop()
        out = []
        for line in lines:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out


class PromptQueue:
    """Prompts waiting for the agent to become idle (containers/<name>/prompt-queue.jsonl)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def items(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text().splitlines() if x.strip()]

    def push(self, text: str, kind: str = "prompt") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps({"ts": utcnow_iso(), "kind": kind, "text": text}) + "\n")

    def pop(self) -> dict[str, str] | None:
        items = self.items()
        if not items:
            return None
        first, rest = items[0], items[1:]
        self.path.write_text("".join(json.dumps(i) + "\n" for i in rest))
        return first

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def claude_command(meta: ContainerMeta, prompt: str | None, resume: bool, thinking_display: str) -> str:
    args = ["claude", "--model", meta.agent.model]
    if meta.agent.thinking:
        args += ["--thinking-display", thinking_display]
    if meta.agent.permission_mode is PermissionMode.BYPASS:
        args.append("--dangerously-skip-permissions")
    if resume:
        args.append("--continue")
    if prompt:
        args.append(prompt)
    return shlex.join(args)


@dataclass
class SendResult:
    delivered: bool
    queued: bool
    message: str


class AgentController:
    def __init__(self, backend: Backend, thinking_display: str = "summarized") -> None:
        self.b = backend
        self.thinking_display = thinking_display

    def _c(self, meta: ContainerMeta) -> str:
        return DockerNames(meta.name).container

    def is_running(self, meta: ContainerMeta) -> bool:
        if self.b.status(self._c(meta)) != "running":
            return False
        return self.b.exec(self._c(meta), sh_script(f"{TMUX} has-session -t {SESSION} 2>/dev/null")).exit_code == 0

    def start(
        self, meta: ContainerMeta, auth_env: dict[str, str], prompt: str | None = None, resume: bool = False
    ) -> bool:
        """Start the agent unless already running. Returns False if it was already running."""
        if self.is_running(meta):
            return False
        cmd = claude_command(meta, prompt, resume, self.thinking_display)
        script = (
            f"{TMUX} kill-server 2>/dev/null || true\n"
            f"{TMUX} new-session -d -s {SESSION} -x 200 -y 50 -c /workspace {shlex.quote(cmd)}"
        )
        check(self.b.exec(self._c(meta), sh_script(script), env=auth_env), "start agent")
        return True

    def stop(self, meta: ContainerMeta) -> None:
        self.b.exec(self._c(meta), sh_script(f"{TMUX} kill-server 2>/dev/null || true"))

    def restart(self, meta: ContainerMeta, auth_env: dict[str, str]) -> None:
        self.stop(meta)
        self.start(meta, auth_env, resume=True)

    def interrupt(self, meta: ContainerMeta, hard: bool = False) -> None:
        key = "C-c" if hard else "Escape"
        self.b.exec(self._c(meta), sh_script(f"{TMUX} send-keys -t {SESSION} {key}"))

    def paste(self, meta: ContainerMeta, text: str) -> None:
        """Deliver text as one prompt (bracketed paste) and submit it."""
        if not self.is_running(meta):
            raise NcsboxError("The agent is not running")
        b64 = base64.b64encode(text.encode()).decode()
        script = (
            f"echo {b64} | base64 -d | {TMUX} load-buffer -b ncsbox -\n"
            f"{TMUX} paste-buffer -p -d -b ncsbox -t {SESSION}\n"
            f"sleep 0.3\n{TMUX} send-keys -t {SESSION} Enter"
        )
        check(self.b.exec(self._c(meta), sh_script(script)), "send prompt")

    def state(self, meta: ContainerMeta, cdir: ContainerDir) -> AgentState:
        return derive_state(read_events(cdir.events), self.is_running(meta))

    def send(
        self, meta: ContainerMeta, cdir: ContainerDir, text: str, delivery: PromptDelivery = PromptDelivery.QUEUE
    ) -> SendResult:
        st = self.state(meta, cdir)
        if st is AgentState.STOPPED:
            raise NcsboxError("The agent is not running; start it first")
        if st is AgentState.WORKING:
            if delivery is PromptDelivery.QUEUE:
                PromptQueue(cdir.prompt_queue).push(text)
                return SendResult(False, True, "agent is busy: prompt queued until the current turn ends")
            self.interrupt(meta)
        self.paste(meta, text)
        return SendResult(True, False, "prompt sent")

    def on_events(self, meta: ContainerMeta, cdir: ContainerDir, new_events: list[dict[str, Any]]) -> str | None:
        """Call with newly tailed events; flushes one queued prompt when a turn ends."""
        if any(e.get("event") in TURN_END for e in new_events):
            item = PromptQueue(cdir.prompt_queue).pop()
            if item:
                self.paste(meta, item["text"])
                return item["text"]
        return None

    def attach_command(self, meta: ContainerMeta) -> list[str]:
        return ["docker", "exec", "-it", "-u", "agent", self._c(meta), "tmux", "-L", "ncsbox", "attach", "-t", SESSION]


def read_events(path: Path) -> list[dict[str, Any]]:
    return EventTail(path).read_new()
