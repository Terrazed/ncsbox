from __future__ import annotations

import base64
import json
import re
from pathlib import Path

from conftest import FakeBackend, events_file

from ncsbox.core.agent import (
    AgentController,
    AgentState,
    EventTail,
    PromptQueue,
    claude_command,
    derive_state,
)
from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.models import AgentSettings, AppSource, ContainerMeta, PermissionMode, PromptDelivery
from ncsbox.core.paths import ContainerDir


def meta(**agent: object) -> ContainerMeta:
    return ContainerMeta(
        name="demo",
        image_tag="i",
        app_source=AppSource(kind="empty"),
        sdk_active="v",
        sdk_versions=["v"],
        agent=AgentSettings.model_validate(agent),
    )


def ev(*names: str) -> list[dict[str, object]]:
    return [{"event": n} for n in names]


def test_derive_state() -> None:
    assert derive_state(ev("SessionStart"), True) is AgentState.IDLE
    assert derive_state(ev("SessionStart", "UserPromptSubmit", "PreToolUse"), True) is AgentState.WORKING
    assert derive_state(ev("UserPromptSubmit", "PostToolUseFailure", "Stop"), True) is AgentState.IDLE
    assert derive_state(ev("UserPromptSubmit", "PermissionRequest"), True) is AgentState.WAITING
    assert derive_state(ev("UserPromptSubmit", "StopFailure"), True) is AgentState.ERROR
    assert derive_state(ev("UserPromptSubmit"), False) is AgentState.STOPPED
    assert derive_state(ev("Stop", "SessionEnd"), True) is AgentState.IDLE  # new session already up
    assert derive_state(ev("Stop", "UnknownFutureEvent"), True) is AgentState.IDLE
    idle_nag = {"event": "Notification", "ntype": "idle_prompt", "summary": "Claude is waiting for your input"}
    assert derive_state([*ev("Stop"), idle_nag], True) is AgentState.IDLE
    assert (
        derive_state([*ev("Stop"), {"event": "Notification", "summary": "Claude is waiting for your input"}], True)
        is AgentState.IDLE
    )  # older payloads without notification_type
    assert (
        derive_state(
            [
                *ev("Stop"),
                {
                    "event": "Notification",
                    "ntype": "permission_prompt",
                    "summary": "Claude needs your permission to use Bash",
                },
            ],
            True,
        )
        is AgentState.WAITING
    )


def test_event_tail_incremental_and_partial(tmp_path: Path) -> None:
    p = tmp_path / "events.jsonl"
    t = EventTail(p)
    assert t.read_new() == []
    p.write_text('{"event": "A"}\n{"event": "B"')  # partial line
    assert [e["event"] for e in t.read_new()] == ["A"]
    with p.open("a") as f:
        f.write('}\nnot json\n{"event": "C"}\n')
    assert [e["event"] for e in t.read_new()] == ["B", "C"]
    p.write_text('{"event": "D"}\n')  # truncated / rotated
    assert [e["event"] for e in t.read_new()] == ["D"]


def test_prompt_queue(tmp_path: Path) -> None:
    q = PromptQueue(tmp_path / "q.jsonl")
    assert q.pop() is None
    q.push("one")
    q.push("two\nlines", kind="notice")
    assert [i["text"] for i in q.items()] == ["one", "two\nlines"]
    assert q.pop()["text"] == "one"  # type: ignore[index]
    assert q.pop()["kind"] == "notice"  # type: ignore[index]
    assert q.items() == []


def test_claude_command_flags() -> None:
    cmd = claude_command(meta(model="claude-sonnet-5-5"), "do it", resume=False, thinking_display="summarized")
    assert cmd == (
        "claude --model claude-sonnet-5-5 --thinking-display summarized --dangerously-skip-permissions 'do it'"
    )
    cmd = claude_command(meta(permission_mode=PermissionMode.DEFAULT, thinking=False), None, True, "summarized")
    assert "--dangerously-skip-permissions" not in cmd and "--thinking-display" not in cmd
    assert cmd.endswith("--continue")


def running(backend: FakeBackend, alive: bool = True) -> None:
    backend.states["ncsbox-demo"] = "running"
    backend.exec_handler = lambda c: ExecResult(0 if alive or "has-session" not in c.script else 1, "")


def test_start_uses_dedicated_tmux_server_and_exec_env(backend: FakeBackend) -> None:
    running(backend, alive=False)
    ac = AgentController(backend)
    assert ac.start(meta(), {"CLAUDE_CODE_OAUTH_TOKEN": "secret"}, "hello world")
    call = backend.execs[-1]
    assert call.env == {"CLAUDE_CODE_OAUTH_TOKEN": "secret"}
    assert "secret" not in " ".join(call.cmd)  # token never in argv
    assert "tmux -L ncsbox kill-server" in call.script and "new-session -d -s agent" in call.script


def test_start_noop_when_running(backend: FakeBackend) -> None:
    running(backend)
    assert not AgentController(backend).start(meta(), {})


def test_paste_is_bracketed_and_base64(backend: FakeBackend) -> None:
    running(backend)
    text = "line 1\nline 2 with 'quotes' and $VARS"
    AgentController(backend).paste(meta(), text)
    s = backend.execs[-1].script
    b64 = re.search(r"echo (\S+) \| base64 -d", s).group(1)  # type: ignore[union-attr]
    assert base64.b64decode(b64).decode() == text
    assert "paste-buffer -p -d" in s and s.strip().endswith("send-keys -t agent Enter")


def test_send_queues_when_busy_and_flushes_on_stop(backend: FakeBackend, tmp_path: Path) -> None:
    running(backend)
    cdir = ContainerDir(tmp_path / "demo")
    events_file(cdir.events, "SessionStart", "UserPromptSubmit", "PreToolUse")
    ac = AgentController(backend)
    r = ac.send(meta(), cdir, "next task", PromptDelivery.QUEUE)
    assert r.queued and not r.delivered
    n = len(backend.execs)
    assert ac.on_events(meta(), cdir, ev("PostToolUse")) is None and len(backend.execs) == n
    assert ac.on_events(meta(), cdir, ev("Stop")) == "next task"
    assert PromptQueue(cdir.prompt_queue).items() == []


def test_send_interrupt_mode(backend: FakeBackend, tmp_path: Path) -> None:
    running(backend)
    cdir = ContainerDir(tmp_path / "demo")
    events_file(cdir.events, "UserPromptSubmit")
    r = AgentController(backend).send(meta(), cdir, "stop that", PromptDelivery.INTERRUPT)
    assert r.delivered
    assert any("send-keys -t agent Escape" in s for s in backend.scripts())


def test_hook_script_records_failures(tmp_path: Path) -> None:
    """Run the in-image hook script against real payload shapes from phase 1."""
    import os
    import subprocess

    hook = Path(__file__).parents[2] / "src/ncsbox/data/image/rootfs/usr/local/bin/ncsbox-hook"
    env = {**os.environ, "HOME": str(tmp_path)}
    payloads = [
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s",
            "tool_name": "Bash",
            "tool_input": {"command": "ls /nonexistent"},
        },
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s",
            "tool_name": "Bash",
            "tool_input": {"command": "ls /nonexistent"},
            "error": "Exit code 2\nls: cannot access",
        },
        {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "x" * 1000},
    ]
    for p in payloads:
        r = subprocess.run(["python3", str(hook)], input=json.dumps(p), text=True, env=env)
        assert r.returncode == 0
    subprocess.run(["python3", str(hook)], input="not json", text=True, env=env, check=True)  # never fails
    recs = [json.loads(x) for x in (tmp_path / ".ncsbox/events.jsonl").read_text().splitlines()]
    assert [r["event"] for r in recs] == ["PreToolUse", "PostToolUseFailure", "UserPromptSubmit"]
    assert recs[1]["ok"] is False and recs[1]["error"].startswith("Exit code 2")
    assert len(recs[2]["summary"]) == 300
