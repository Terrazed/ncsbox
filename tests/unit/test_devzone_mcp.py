"""Round-2 features: DevZone ticket mode, MCP servers, host-wide device registry, PPK2 auto power, model change."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeBackend, FakeSysfs

from ncsbox.core import registry
from ncsbox.core.container import TICKET_FILE, CreateRequest, DeviceRequest, Sandbox, parse_mcp_list
from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.models import (
    DEVZONE_ALLOW_LIST,
    AgentSettings,
    AppSource,
    NetworkMode,
    PpkConfig,
    SandboxMode,
)
from ncsbox.core.paths import DataRoot
from ncsbox.core.util import NcsboxError

TICKET = "Customer: BLE peripheral disconnects after ~30 s on nRF54L15 with NCS v3.4.2.\nLog attached."


def devzone(name: str = "dz1", **kw: object) -> CreateRequest:
    base: dict[str, object] = dict(
        name=name,
        app_source=AppSource(kind="empty"),
        sdk_versions=["v3.4.2"],
        sdk_active="v3.4.2",
        mode=SandboxMode.DEVZONE,
        ticket_text=TICKET,
        ticket_title="BLE disconnect",
        ticket_url="https://devzone.nordicsemi.com/f/x/1",
    )
    base.update(kw)
    return CreateRequest(**base)  # type: ignore[arg-type]


@pytest.fixture
def attachments(tmp_path: Path) -> list[Path]:
    log = tmp_path / "att" / "log.txt"
    log.parent.mkdir()
    log.write_text("<err> bt_conn: timeout")
    proj = tmp_path / "att" / "customer_project"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "main.c").write_text("int main(void) {}")
    archive = tmp_path / "att" / "project.zip"
    archive.write_bytes(b"PK\x03\x04 not unpacked")
    return [log, proj, archive]


def test_devzone_create_layout(sandbox: Sandbox, backend: FakeBackend, attachments: list[Path]) -> None:
    meta = sandbox.create(devzone(ticket_files=attachments))
    c = sandbox.cdir("dz1")
    ticket = (c.ticket / TICKET_FILE).read_text()
    assert ticket.startswith("Title: BLE disconnect\n\n") and "disconnects after ~30 s" in ticket
    assert "devzone.nordicsemi.com" not in ticket  # the agent never gets a link to the live thread
    assert meta.ticket and meta.ticket.url == "https://devzone.nordicsemi.com/f/x/1"  # kept for the engineer
    assert meta.ticket.files == ["log.txt", "customer_project", "project.zip"]
    assert (c.ticket / "customer_project" / "src" / "main.c").exists()
    assert (c.ticket / "project.zip").read_bytes().startswith(b"PK")  # copied as-is, never unpacked
    assert (c.workspace / "Ticket_extracted").is_dir()
    assert [p.name for p in c.app.iterdir()] in (
        [".git"],
        [".git", "CLAUDE.md"],
        ["CLAUDE.md", ".git"],
    )  # empty app (git baseline only)
    mounts = {m.target: m for m in backend.containers["ncsbox-dz1"].mounts}
    assert mounts["/workspace/Ticket"].read_only and not mounts["/workspace"].read_only
    # DevZone defaults: restricted network with nordicsemi + GitHub, both MCP servers (hosts always allowed)
    assert meta.network_mode is NetworkMode.RESTRICTED and meta.allow_list == list(DEVZONE_ALLOW_LIST)
    allow = c.allow_list.read_text()
    for host in ("*.nordicsemi.com", "github.com", "aidev.nordicsemi.com", "mcp.kapa.ai", "nordicsemi.mcp.kapa.ai"):
        assert host in allow
    st = json.loads((c.home / ".claude.json").read_text())
    assert st["mcpServers"] == {
        "nordic-mcp": {"type": "http", "url": "https://aidev.nordicsemi.com/mcp"},
        "kapa-nordic": {"type": "http", "url": "https://nordicsemi.mcp.kapa.ai"},
    }
    md = (c.instructions / "CLAUDE.md").read_text()
    assert "## The ticket" in md and "`log.txt`" in md and "devzone-findings" in md and "## MCP servers" in md


MCP_OK = "nordic-mcp: https://aidev.nordicsemi.com/mcp (HTTP) - ✓ Connected\n"
KAPA_OK = "kapa-nordic: https://nordicsemi.mcp.kapa.ai (HTTP) - ✓ Connected\n"
KAPA_AUTH = "kapa-nordic: https://nordicsemi.mcp.kapa.ai (HTTP) - ! Needs authentication\n"


def mcp_backend(backend: FakeBackend, listing: dict[str, str]) -> None:
    def handler(c):  # type: ignore[no-untyped-def]
        if "mcp list" in c.script:
            return ExecResult(0, listing["text"])
        return ExecResult(1 if "has-session" in c.script else 0, "")

    backend.exec_handler = handler


def starts(backend: FakeBackend) -> list[str]:
    return [e.script for e in backend.execs if "new-session" in e.script]


def test_devzone_agent_waits_for_every_mcp_login(sandbox: Sandbox, backend: FakeBackend) -> None:
    listing = {"text": MCP_OK + KAPA_AUTH}
    mcp_backend(backend, listing)
    meta = sandbox.create(devzone(agent=AgentSettings(start_immediately=True)))
    assert starts(backend) == [] and meta.pending_start is not None
    assert meta.pending_start.waiting_for == ["nordic-mcp", "kapa-nordic"]
    assert sandbox.check_pending_start("dz1") == "waiting"  # only one of two logged in
    check = [e.script for e in backend.execs if "mcp list" in e.script][-1]
    assert "disableAllHooks" in check  # the status check must not show up in the activity feed
    assert starts(backend) == []
    listing["text"] = MCP_OK + KAPA_OK
    assert sandbox.check_pending_start("dz1") == "started"
    (start,) = starts(backend)
    assert "DevZone_ticket.txt" in start and "devzone-findings" in start  # the held-back ticket task
    assert sandbox.load("dz1").pending_start is None and sandbox.check_pending_start("dz1") == "none"
    actions = [r["action"] for r in sandbox.audit("dz1").read()]
    assert actions.index("agent-waiting-for-mcp-login") < actions.index("mcp-login-complete")


def test_start_without_mcp_and_no_wait(sandbox: Sandbox, backend: FakeBackend) -> None:
    mcp_backend(backend, {"text": KAPA_AUTH})
    sandbox.create(devzone(agent=AgentSettings(start_immediately=True)))
    assert sandbox.cancel_mcp_wait("dz1") and "DevZone_ticket.txt" in starts(backend)[0]
    assert any(r["action"] == "mcp-wait-skipped" for r in sandbox.audit("dz1").read())
    assert not sandbox.cancel_mcp_wait("dz1")  # nothing pending anymore
    sandbox.create(devzone("dz2", agent=AgentSettings(start_immediately=True), wait_for_mcp=False))
    assert len(starts(backend)) == 2 and sandbox.load("dz2").pending_start is None
    sandbox.create(devzone("dz3", agent=AgentSettings(start_immediately=True), mcp=[]))  # no MCP: no wait
    assert len(starts(backend)) == 3


def test_monitor_starts_waiting_agent(sandbox: Sandbox, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    from ncsbox.core import monitor as mon

    listing = {"text": KAPA_AUTH}
    mcp_backend(backend, listing)
    sandbox.create(devzone(agent=AgentSettings(start_immediately=True), mcp=["kapa-nordic"]))
    m = mon.Monitor(sandbox)
    assert not [e for e in m.poll() if e.kind == "agent-started"]
    listing["text"] = KAPA_OK
    assert not [e for e in m.poll() if e.kind == "agent-started"]  # throttled: checked at most every 10 s
    monkeypatch.setattr(mon, "MCP_CHECK_S", 0.0)
    assert [e.kind for e in m.poll() if e.kind == "agent-started"] == ["agent-started"]
    assert len(starts(backend)) == 1


def test_redact_ticket_url() -> None:
    from ncsbox.core.container import redact_ticket_url

    url = "https://devzone.nordicsemi.com/f/nordic-q-a/123456/ble-disconnect"
    text = (
        "see https://devzone.nordicsemi.com/f/nordic-q-a/123456/ble-disconnect/ and "
        "devzone.nordicsemi.com/f/nordic-q-a/123456/ble-disconnect?pi=2#c1, but "
        "https://devzone.nordicsemi.com/f/nordic-q-a/99999/other stays"
    )
    out = redact_ticket_url(text, url)
    assert "123456" not in out and out.count("[link to this ticket removed by ncsbox]") == 2
    assert ", but https://devzone.nordicsemi.com/f/nordic-q-a/99999/other stays" in out
    assert redact_ticket_url("x", "") == "x"


def test_instructions_rules(sandbox: Sandbox) -> None:
    """The rules the agent must follow, in both modes (rendered from the packaged template)."""
    sandbox.create(devzone())
    sandbox.create(
        CreateRequest(name="plain", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    dz = (sandbox.cdir("dz1").instructions / "CLAUDE.md").read_text()
    an = (sandbox.cdir("plain").instructions / "CLAUDE.md").read_text()
    for md in (dz, an):
        assert "## Trust and prompt injection" in md and "## Stay inside the sandbox" in md
        assert "/etc/claude-code/CLAUDE.md" in md and "CLAUDE_CODE_OAUTH_TOKEN" in md
        assert "prompt-injection-<YYYYmmdd-HHMM>.md" in md and "Verify on hardware" in md
    assert "malicious ticket" in dz and "malicious" not in an
    assert "Never open, search for or try to find this ticket" in dz
    assert 'including "how do I…" questions' in dz and "Use them first and often" in dz
    assert "https://devzone.nordicsemi.com/f/x/1" not in dz  # no URL in the instructions either
    assert "/etc/claude-code/report_prompt.md" in an


def test_devzone_validation(sandbox: Sandbox, tmp_path: Path) -> None:
    with pytest.raises(NcsboxError, match="Paste the DevZone ticket"):
        sandbox.create(devzone(ticket_text="  "))
    with pytest.raises(NcsboxError, match="Attachment not found"):
        sandbox.create(devzone(ticket_files=[tmp_path / "nope.txt"]))
    with pytest.raises(NcsboxError, match="unknown MCP"):
        sandbox.create(devzone(mcp=["does-not-exist"]))
    assert not sandbox.cdir("dz1").path.exists()


def test_add_ticket_files_never_overwrites(sandbox: Sandbox, attachments: list[Path], tmp_path: Path) -> None:
    sandbox.create(devzone(ticket_files=attachments[:1]))
    again = tmp_path / "again" / "log.txt"
    again.parent.mkdir()
    again.write_text("second log")
    sneaky = tmp_path / "again" / TICKET_FILE
    sneaky.write_text("fake ticket")
    added = sandbox.add_ticket_files("dz1", [again, sneaky])
    t = sandbox.cdir("dz1").ticket
    assert added == ["log-1.txt", "DevZone_ticket-1.txt"]
    assert (t / "log.txt").read_text().startswith("<err>") and "disconnects" in (t / TICKET_FILE).read_text()
    assert sandbox.load("dz1").ticket.files[-2:] == added  # type: ignore[union-attr]
    with pytest.raises(NcsboxError, match="not a DevZone"):
        sandbox.create(
            CreateRequest(
                name="plain", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2"
            )
        )
        sandbox.add_ticket_files("plain", [again])


def test_analysis_mode_unchanged(sandbox: Sandbox) -> None:
    meta = sandbox.create(
        CreateRequest(name="plain", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    assert meta.mode is SandboxMode.ANALYSIS and meta.mcp_servers == [] and meta.ticket is None
    assert not sandbox.cdir("plain").ticket.exists()
    assert "mcpServers" not in json.loads((sandbox.cdir("plain").home / ".claude.json").read_text())


def test_set_mcp_servers_keeps_agent_added(sandbox: Sandbox, backend: FakeBackend) -> None:
    sandbox.create(devzone())
    p = sandbox.cdir("dz1").home / ".claude.json"
    st = json.loads(p.read_text())
    st["mcpServers"]["agent-added"] = {"type": "http", "url": "https://example.org/mcp"}
    p.write_text(json.dumps(st))
    sandbox.set_mcp_servers("dz1", ["kapa-nordic"])
    servers = json.loads(p.read_text())["mcpServers"]
    assert set(servers) == {"kapa-nordic", "agent-added"}  # nordic-mcp removed, the agent's own kept
    assert "aidev.nordicsemi.com" not in sandbox.cdir("dz1").allow_list.read_text()
    assert any(r["action"] == "mcp-servers-changed" for r in sandbox.audit("dz1").read())


def test_parse_mcp_list_real_output() -> None:
    text = """Checking MCP server health…

nordic-mcp: https://aidev.nordicsemi.com/mcp (HTTP) - ! Needs authentication
kapa-nordic: https://nordicsemi.mcp.kapa.ai (HTTP) - ✓ Connected
other: https://x.example/mcp (HTTP) - ✗ Failed to connect
"""
    assert parse_mcp_list(text) == {"nordic-mcp": "needs login", "kapa-nordic": "connected", "other": "failed"}


def test_set_model_restarts_running_agent(sandbox: Sandbox, backend: FakeBackend) -> None:
    sandbox.create(devzone())
    alive = {"tmux": True}

    def handler(c):  # type: ignore[no-untyped-def]
        if "kill-server" in c.script:
            alive["tmux"] = False
        if "new-session" in c.script:
            alive["tmux"] = True
        return ExecResult(0 if alive["tmux"] or "has-session" not in c.script else 1, "")

    backend.exec_handler = handler
    sandbox.set_model("dz1", "claude-opus-5-5")
    assert sandbox.load("dz1").agent.model == "claude-opus-5-5"
    settings = json.loads((sandbox.cdir("dz1").claude_dir / "settings.json").read_text())
    assert settings["model"] == "claude-opus-5-5"
    restart = [e for e in backend.execs if "new-session" in e.script][-1]
    assert "--model claude-opus-5-5" in restart.script and "--continue" in restart.script


# ---------------------------------------------------------------------------------------- PPK2 + registry

PPK = PpkConfig(ampere_vdd_mv=1800, measurement_setup="nRF54L15 DK P6", linked_device="001057700560")


def test_ppk_auto_power_on_attach_start_and_replug(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sysfs.add_ppk()
    sandbox.create(devzone(devices=[DeviceRequest("001057700560"), DeviceRequest("C0B17C3EEC75", PPK)]))
    power = [e for e in backend.execs if e.cmd[:4] == ["ppk", "--json", "power", "on"]]
    assert len(power) == 1 and power[0].user == "agent" and "C0B17C3EEC75" in power[0].cmd
    backend.stop("ncsbox-dz1")
    sandbox.start("dz1")
    sandbox._on_hotplug("C0B17C3EEC75")  # re-plugged PPK2 starts with the switch open
    reasons = [r["reason"] for r in sandbox.audit("dz1").read() if r["action"] == "ppk-auto-power-on"]
    assert reasons == ["attach", "start", "replug"]


def test_ppk_auto_power_can_be_disabled(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_ppk()
    sandbox.create(devzone(devices=[DeviceRequest("C0B17C3EEC75", PPK.model_copy(update={"auto_power_on": False}))]))
    assert not any(e.cmd[:4] == ["ppk", "--json", "power", "on"] for e in backend.execs)


def test_registry_blocks_devices_owned_by_another_data_root(
    sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs, tmp_path: Path
) -> None:
    sysfs.add_dk()
    sandbox.create(devzone(devices=[DeviceRequest("001057700560")]))
    other = Sandbox(DataRoot(tmp_path / "OtherRoot"), backend, sandbox.creds)
    other.cfg = sandbox.cfg
    other.usb.enum = sandbox.usb.enum
    from conftest import make_library

    make_library(other.data, {"v3.4.2": "197d1ad490"})
    assert "001057700560" in other.owners() and "dz1 (in" in other.owners()["001057700560"]
    with pytest.raises(NcsboxError, match="attached to"):
        other.create(devzone("dz2", devices=[DeviceRequest("001057700560")]))
    sandbox.delete("dz1")  # release → the other root may now use it
    assert "001057700560" not in other.owners()
    other.create(devzone("dz2", devices=[DeviceRequest("001057700560")]))


def test_registry_stale_claims_heal(tmp_path: Path) -> None:
    gone = tmp_path / "GoneRoot"
    registry.claim("SER1", gone, "x")
    assert registry.foreign_owners(tmp_path / "Me") == {}  # claimant's meta does not exist → ignored


def test_sync_registry_on_startup(sandbox: Sandbox, sysfs: FakeSysfs, tmp_path: Path) -> None:
    sysfs.add_dk()
    sandbox.create(devzone(devices=[DeviceRequest("001057700560")]))
    for f in (Path(str(registry._dir()))).glob("*.json"):
        f.unlink()  # as if created by a version without the registry
    Sandbox(sandbox.data, sandbox.b, sandbox.creds)  # init re-syncs
    assert "001057700560" in registry.foreign_owners(tmp_path / "SomeOtherRoot")


def test_ppk_auto_power_retries_a_bouncing_port(
    sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ncsbox.core.container as container

    monkeypatch.setattr(container, "PPK_POWER_RETRY_S", 0)
    sysfs.add_ppk()
    tries = {"n": 0}

    def handler(c):  # type: ignore[no-untyped-def]
        if c.cmd[:4] == ["ppk", "--json", "power", "on"]:
            tries["n"] += 1
            if tries["n"] == 1:  # observed on hardware: the PPK2 enumerates twice after a replug
                return ExecResult(1, '{"error": "Could not configure port: (5, \'Input/output error\')"}')
        return ExecResult(0, "")

    backend.exec_handler = handler
    sandbox.create(devzone(devices=[DeviceRequest("C0B17C3EEC75", PPK)]))
    rec = [r for r in sandbox.audit("dz1").read() if r["action"] == "ppk-auto-power-on"]
    assert tries["n"] == 2 and rec[-1]["ok"] is True and rec[-1]["attempts"] == 2


def test_recreate_moves_old_instructions_out_of_reach(sandbox: Sandbox, backend: FakeBackend) -> None:
    from ncsbox.core.templates import write_instructions

    sandbox.create(
        CreateRequest(name="old", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    meta = sandbox.load("old")
    meta.instructions_managed = False  # as created before the read-only instructions existed
    sandbox.save(meta)
    c = sandbox.cdir("old")
    write_instructions(sandbox.data, meta, c)
    assert (c.workspace / "CLAUDE.md").exists() and (c.app / "CLAUDE.md").exists()
    (c.workspace / "notes" / "CLAUDE.md").write_text("the agent's own notes")  # never touched
    sandbox.recreate("old")
    assert sandbox.load("old").instructions_managed
    assert not (c.workspace / "CLAUDE.md").exists() and not (c.app / "CLAUDE.md").exists()
    assert (c.workspace / "notes" / "CLAUDE.md").read_text() == "the agent's own notes"
    assert "/etc/claude-code" in {m.target for m in backend.containers["ncsbox-old"].mounts}
    assert any(r["action"] == "instructions-made-read-only" for r in sandbox.audit("old").read())
