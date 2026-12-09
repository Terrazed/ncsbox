from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from conftest import FakeBackend, events_file

from ncsbox.core.agent import PromptQueue
from ncsbox.core.container import CreateRequest, Sandbox
from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.export import ExportOptions, export_container
from ncsbox.core.models import AgentSettings, AppSource
from ncsbox.core.monitor import Monitor, MonitorEvent, format_event
from ncsbox.core.render import export_transcripts, safe_markdown, transcript_html, transcript_markdown
from ncsbox.core.transcript import load_sessions, parse_file

FIX = Path(__file__).parents[1] / "fixtures" / "transcripts"


def evil_session(tmp_path: Path) -> Path:
    recs = [
        {"type": "user", "uuid": "u1", "message": {"content": "<script>alert('prompt')</script> **bold**"}},
        {
            "type": "assistant",
            "uuid": "a1",
            "message": {
                "id": "m1",
                "model": "claude-sonnet-5-5",
                "content": [
                    {
                        "type": "text",
                        "text": "See [here](javascript:alert(1)) and ![x](http://evil.example/t.png)\n\n"
                        "<iframe src=//evil></iframe>",
                    },
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": "echo '</pre><script>x</script>'"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "A" * 10_000 + "</details><img src=x onerror=1>",
                    }
                ]
            },
        },
    ]
    p = tmp_path / "projects" / "-workspace" / "s.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    return p


def test_html_escapes_untrusted_content(tmp_path: Path) -> None:
    s = parse_file(evil_session(tmp_path))
    page = transcript_html([s], "evil <b>name</b>")
    body = page.split("<main>", 1)[1].split("</main>", 1)[0]
    assert "<script" not in body and "<iframe" not in body and "<img" not in body
    assert "javascript:" not in body.split("href=")[1] if "href=" in body else True
    assert "&lt;script&gt;alert(&#x27;prompt&#x27;)&lt;/script&gt;" in body and "<strong>bold</strong>" in body
    assert "evil &lt;b&gt;name&lt;/b&gt;" in page
    assert "default-src 'none'" in page  # CSP: no network loads even if something slipped through
    assert page.count("<script>") == 1  # only our own inline search script


def test_truncation_and_full(tmp_path: Path) -> None:
    s = parse_file(evil_session(tmp_path))
    short = transcript_markdown([s], "t")
    assert "characters truncated" in short and "Result (truncated)" in short
    full = transcript_markdown([s], "t", full_outputs=True)
    assert "A" * 10_000 in full


def test_markdown_from_real_fixture() -> None:
    md = transcript_markdown(load_sessions(FIX), "demo")
    assert md.startswith("# Transcript: demo")
    assert "Tool: Agent — Summarize main.c" in md and "Tool: Bash — cat /nonexistent — **error**" in md
    assert "#### Session agent-af2de43d91afb010b" in md  # subagent nested under its Agent call
    assert "> **" not in md.split("Background task finished")[0][-5:]
    assert "≈ $" in md and "(estimate)" in md
    fences = re.findall(r"^`{3,}", md, flags=re.M)
    assert len(fences) % 2 == 0


def test_safe_markdown_cases() -> None:
    assert 'href="#"' in safe_markdown("[a](data:text/html,x)")
    assert 'href="https://x.org"' in safe_markdown("[a](https://x.org)")
    assert "<img" not in safe_markdown("![a](https://x.org/a.png)")
    assert "&lt;b&gt;" in safe_markdown("<b>raw</b>")


def test_export_wiring(sandbox: Sandbox, tmp_path: Path) -> None:
    sandbox.create(
        CreateRequest(name="demo", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    import shutil

    shutil.copytree(FIX, sandbox.cdir("demo").transcripts, dirs_exist_ok=True)
    res = export_container(
        sandbox.cdir("demo"), ExportOptions(), tmp_path / "out", transcript_exporter=export_transcripts
    )
    names = {p.name for p in res.files}
    assert {"transcript.md", "transcript.html"} <= names and not res.skipped
    assert "Transcript: demo" in (res.path / "transcript" / "transcript.md").read_text()


# ------------------------------------------------------------------------------ monitor


@pytest.fixture
def live(sandbox: Sandbox, backend: FakeBackend) -> Sandbox:
    sandbox.create(
        CreateRequest(
            name="demo",
            app_source=AppSource(kind="empty"),
            sdk_versions=["v3.4.2"],
            sdk_active="v3.4.2",
            agent=AgentSettings(cost_warning_usd=0.05, turns_warning=2),
        )
    )
    backend.exec_handler = lambda c: ExecResult(0, "")  # tmux has-session succeeds: agent alive
    return sandbox


def test_monitor_notifications_and_queue(live: Sandbox, backend: FakeBackend) -> None:
    got: list[MonitorEvent] = []
    mon = Monitor(live, got.append)
    cdir = live.cdir("demo")
    events_file(cdir.events, "SessionStart")
    mon.poll()
    assert [e.kind for e in got] == []  # history at first watch is not notified
    events_file(cdir.events, "UserPromptSubmit", "PreToolUse")
    mon.poll()
    assert got[-1].kind == "state" and got[-1].message == "idle → working"
    PromptQueue(cdir.prompt_queue).push("next task")
    events_file(cdir.events, "Stop")
    mon.poll()
    kinds = [e.kind for e in got]
    assert "finished" in kinds and "queued-delivered" in kinds
    assert any("next task" in s for s in backend.scripts()) is False  # base64-encoded, not plain
    assert PromptQueue(cdir.prompt_queue).items() == []
    assert any(r["action"] == "queued-prompt-delivered" for r in live.audit("demo").read())
    n = len(got)
    with cdir.events.open("a") as f:
        f.write(
            json.dumps({"event": "Notification", "ntype": "idle_prompt", "summary": "Claude is waiting for your input"})
            + "\n"
        )
    mon.poll()
    assert got[n:] == []  # idle reminder: no alert, no state change
    events_file(cdir.events, "PermissionRequest")
    mon.poll()
    assert got[-1].kind == "state" and any(e.kind == "needs-input" for e in got)


def test_monitor_cost_and_turn_warnings(live: Sandbox) -> None:
    import shutil

    got: list[MonitorEvent] = []
    mon = Monitor(live, got.append, cost_refresh_s=0)
    cdir = live.cdir("demo")
    shutil.copytree(FIX, cdir.transcripts, dirs_exist_ok=True)  # ≈ $0.10 of usage
    mon.poll()
    warns = [e for e in got if e.kind == "cost-warning"]
    assert len(warns) == 1 and "≈$0.1" in warns[0].message
    with cdir.events.open("a") as f:
        for i in range(3):
            f.write(json.dumps({"event": "UserPromptSubmit", "summary": f"prompt {i}"}) + "\n")
        f.write(json.dumps({"event": "UserPromptSubmit", "summary": "<task-notification>x"}) + "\n")
    mon.poll()
    mon.poll()
    assert [e.kind for e in got].count("turns-warning") == 1 and [e.kind for e in got].count("cost-warning") == 1
    assert mon.watches["demo"].human_prompts == 3


def test_format_event() -> None:
    assert format_event({"ts": 0, "event": "PreToolUse", "tool": "Bash", "summary": "west  build\n-p"}).endswith(
        "→ Bash: west build -p"
    )
    assert "✗ Bash" in format_event({"ts": 0, "event": "PostToolUseFailure", "tool": "Bash", "error": "Exit 1"})
    assert "turn finished" in format_event({"ts": 0, "event": "Stop"})
    assert format_event({"event": "FutureEvent"}).endswith("· FutureEvent")
