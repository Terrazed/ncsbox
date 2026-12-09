from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeBackend, FakeSysfs, git

from ncsbox.core.container import BASELINE_TAG, CreateRequest, DeviceRequest, Sandbox, build_container_spec
from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.models import (
    AgentSettings,
    AppSource,
    NetworkMode,
    PpkConfig,
    PpkModePolicy,
    PpkSourceSettings,
    SdkMode,
)
from ncsbox.core.util import NcsboxError

PPK = PpkConfig(
    ampere_vdd_mv=1800, measurement_setup="nRF54L15 DK, PPK2 ampere-meter on P6 (VDD)", linked_device="001057700560"
)


def req(app: Path | None, **kw: object) -> CreateRequest:
    base: dict[str, object] = dict(
        name="demo",
        app_source=AppSource(kind="folder", path=app) if app else AppSource(kind="empty"),
        sdk_versions=["v3.4.2"],
        sdk_active="v3.4.2",
    )
    base.update(kw)
    return CreateRequest(**base)  # type: ignore[arg-type]


def test_create_layout_and_isolation(sandbox: Sandbox, backend: FakeBackend, app_dir: Path) -> None:
    meta = sandbox.create(req(app_dir, sdk_versions=["v3.4.2", "v3.4.1"]))
    c = sandbox.cdir("demo")
    # app copied without build dirs, baseline tagged
    assert (c.app / "src" / "main.c").exists() and not (c.app / "build").exists()
    assert git(c.app, "rev-parse", BASELINE_TAG).strip() == git(c.app, "rev-parse", "HEAD").strip()
    assert git(c.app, "status", "--porcelain").strip() == ""  # generated CLAUDE.md is git-excluded
    # claude config: onboarding skipped, hooks registered, telemetry off
    st = json.loads((c.home / ".claude.json").read_text())
    assert st["hasCompletedOnboarding"] and st["projects"]["/workspace"]["hasTrustDialogAccepted"]
    settings = json.loads((c.claude_dir / "settings.json").read_text())
    assert {"PreToolUse", "PostToolUseFailure", "Stop", "StopFailure"} <= set(settings["hooks"])
    assert settings["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert (c.state / "active_ncs").read_text().strip() == "v3.4.2"
    assert (c.state / "toolchains" / "v3.4.1").read_text().strip() == "8285d8ad56"
    assert (c.home / ".cache").is_dir()
    # container spec: hardened
    spec = backend.containers["ncsbox-demo"]
    assert spec.user == "agent" and spec.cap_drop == ["ALL"] and spec.cap_add == ["MKNOD", "CHOWN"]
    assert spec.security_opt == ["no-new-privileges"] and "c 189:* rmw" in spec.device_cgroup_rules
    mounts = {m.target: m for m in spec.mounts}
    assert set(mounts) == {
        "/workspace",
        "/home/agent",
        "/opt/ncs/v3.4.2",
        "/opt/ncs/v3.4.1",
        "/opt/ncs/toolchains/197d1ad490",
        "/opt/ncs/toolchains/8285d8ad56",
        "/etc/claude-code",
    }
    assert all(mounts[t].read_only for t in mounts if t.startswith(("/opt/", "/etc/")))
    # instructions: outside every folder the agent can write, mounted read-only (Claude Code managed memory)
    assert mounts["/etc/claude-code"].source == c.instructions and meta.instructions_managed
    assert (c.instructions / "CLAUDE.md").exists() and (c.instructions / "report_prompt.md").exists()
    assert not (c.workspace / "CLAUDE.md").exists() and not (c.app / "CLAUDE.md").exists()
    assert not any(str(m.source).startswith(str(c.instructions)) for m in spec.mounts if not m.read_only)
    assert not any("docker.sock" in str(m.source) for m in spec.mounts)
    assert spec.env["HTTPS_PROXY"] == "http://ncsbox-demo-proxy:3128"
    assert not any(k in spec.env for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"))
    assert spec.labels["ncsbox"] == "1" and spec.hostname == "demo"
    assert meta.network_mode is NetworkMode.ANTHROPIC_ONLY
    audit = [r["action"] for r in sandbox.audit("demo").read()]
    assert audit[0] == "create-started" and audit[-1] == "created"


def test_create_with_existing_dirty_repo(sandbox: Sandbox, app_dir: Path) -> None:
    git(app_dir, "init", "-q", "-b", "main")
    git(app_dir, "add", "src")
    git(app_dir, "commit", "-q", "-m", "init")
    (app_dir / "src" / "main.c").write_text("int main(void) { return 1; }\n")  # uncommitted
    sandbox.create(req(app_dir))
    app = sandbox.cdir("demo").app
    assert git(app, "branch", "--show-current").strip() == "ncsbox/baseline"
    assert "return 1" in git(app, "show", f"{BASELINE_TAG}:src/main.c")  # baseline = what was imported
    assert git(app, "log", "--format=%s", "main").strip() == "init"  # original history untouched
    assert git(app_dir, "status", "--porcelain").strip()  # source folder untouched


def test_create_with_devices_and_ppk(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sysfs.add_ppk()
    meta = sandbox.create(req(None, devices=[DeviceRequest("001057700560"), DeviceRequest("C0B17C3EEC75", PPK)]))
    assert [d.serial for d in meta.devices] == ["001057700560", "C0B17C3EEC75"]
    c = sandbox.cdir("demo")
    md = (c.instructions / "CLAUDE.md").read_text()
    assert "## Power measurements" in md and "PPK2 ampere-meter on P6 (VDD)" in md
    assert "Source mode allowed" not in md
    assert "/dev/dk/001057700560-0" in md and "Do NOT" in md
    assert json.loads(c.devices_json.read_text())["devices"][1]["type"] == "ppk2"
    assert any("/etc/ncsbox/ppk-policy.json" in s for s in backend.scripts("root"))
    assert sandbox.owners() == {"001057700560": "demo", "C0B17C3EEC75": "demo"}


def test_create_refuses_owned_device(sandbox: Sandbox, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sandbox.create(req(None, devices=[DeviceRequest("001057700560")]))
    with pytest.raises(NcsboxError, match="attached to 'demo'"):
        sandbox.create(req(None, name="other", devices=[DeviceRequest("001057700560")]))


def test_create_rolls_back_on_failure(sandbox: Sandbox, backend: FakeBackend, app_dir: Path) -> None:
    backend.fail_on.add("start")
    with pytest.raises(RuntimeError, match="injected"):
        sandbox.create(req(app_dir))
    assert not sandbox.cdir("demo").path.exists()
    assert "ncsbox-demo" not in backend.containers
    assert backend.networks == {} and "ncsbox-demo-proxy" not in backend.containers


def test_create_validations(sandbox: Sandbox, backend: FakeBackend) -> None:
    with pytest.raises(NcsboxError, match="not in the library"):
        sandbox.create(req(None, sdk_versions=["v9.9.9"], sdk_active="v9.9.9"))
    sandbox.cfg.image_tag = "missing:tag"
    with pytest.raises(NcsboxError, match="image is not built"):
        sandbox.create(req(None))


def test_start_immediately_launches_agent_with_task(sandbox: Sandbox, backend: FakeBackend) -> None:
    def handler(call):  # type: ignore[no-untyped-def]
        return ExecResult(1 if "has-session" in call.script else 0, "")

    backend.exec_handler = handler
    sandbox.create(req(None, agent=AgentSettings(start_immediately=True), initial_prompt="Analyze it"))
    start = next(e for e in backend.execs if "new-session" in e.script)
    assert start.env == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-test"} and "'Analyze it'" in start.script


def test_full_network_mode_goes_through_proxy(sandbox: Sandbox, backend: FakeBackend) -> None:
    """Full mode = same internal network + proxy (logged, LAN blocked by the proxy firewall), policy 'all'."""
    sandbox.create(req(None, network_mode=NetworkMode.FULL))
    assert backend.networks["ncsbox-demo"]["internal"] is True
    assert backend.containers["ncsbox-demo"].env["HTTPS_PROXY"] == "http://ncsbox-demo-proxy:3128"
    assert "NET_ADMIN" in backend.containers["ncsbox-demo-proxy"].cap_add
    assert (sandbox.cdir("demo").proxy / "mode").read_text().strip() == "all"


def test_network_mode_switch_is_always_live(sandbox: Sandbox, backend: FakeBackend) -> None:
    sandbox.create(req(None))
    agent = backend.containers["ncsbox-demo"]
    for mode, policy in (
        (NetworkMode.RESTRICTED, "allowlist"),
        (NetworkMode.FULL, "all"),
        (NetworkMode.ANTHROPIC_ONLY, "allowlist"),
    ):
        assert "live" in sandbox.set_network_mode("demo", mode)
        assert (sandbox.cdir("demo").proxy / "mode").read_text().strip() == policy
    assert backend.containers["ncsbox-demo"] is agent  # never recreated
    assert any(e.cmd == ["/entrypoint.sh", "reload"] for e in backend.execs)


def test_legacy_full_network_keeps_working_until_recreated(sandbox: Sandbox, backend: FakeBackend) -> None:
    """Sandboxes created before round 2 in full mode sit on a normal bridge (LAN reachable)."""
    sandbox.create(req(None, network_mode=NetworkMode.FULL))
    backend.remove("ncsbox-demo-proxy")
    backend.networks["ncsbox-demo"]["internal"] = False  # what the old version created
    backend.stop("ncsbox-demo")
    warning = sandbox.start("demo")
    assert warning and "LAN" in warning and backend.states["ncsbox-demo"] == "running"
    msg = sandbox.set_network_mode("demo", NetworkMode.FULL)
    assert "recreated" in msg
    assert backend.networks["ncsbox-demo"]["internal"] is True and "ncsbox-demo-proxy" in backend.containers
    assert sandbox.start("demo") is None


def test_recreate_changes_sdks_and_keeps_devices(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sandbox.create(req(None, devices=[DeviceRequest("001057700560")]))
    first = backend.containers["ncsbox-demo"]
    meta = sandbox.recreate("demo", lambda m: m.model_copy(update={"sdk_versions": ["v3.4.1"], "sdk_active": "v3.4.1"}))
    second = backend.containers["ncsbox-demo"]
    assert second is not first and "/opt/ncs/v3.4.1" in {m.target for m in second.mounts}
    assert meta.devices[0].connected and len(meta.devices[0].nodes) == 3
    assert (sandbox.cdir("demo").state / "active_ncs").read_text().strip() == "v3.4.1"
    assert not (sandbox.cdir("demo").state / "toolchains" / "v3.4.2").exists()


def test_writable_sdk_copy(sandbox: Sandbox, backend: FakeBackend) -> None:
    sandbox.create(req(None, sdk_mode=SdkMode.WRITABLE_COPY))
    c = sandbox.cdir("demo")
    assert (c.sdk_rw / "v3.4.2" / "zephyr").is_dir()
    m = {x.target: x for x in backend.containers["ncsbox-demo"].mounts}
    assert m["/opt/ncs/v3.4.2"].source == c.sdk_rw / "v3.4.2" and not m["/opt/ncs/v3.4.2"].read_only
    assert m["/opt/ncs/toolchains/197d1ad490"].read_only


def test_attach_detach_ppk_update(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_ppk()
    sandbox.create(req(None))
    sandbox.attach("demo", "C0B17C3EEC75", PPK)
    src = PpkSourceSettings(voltage_min_mv=1700, voltage_max_mv=1900, voltage_mv=1800, wiring_confirmed=True)
    new = PPK.model_copy(update={"mode_policy": PpkModePolicy.AMPERE_SOURCE, "source": src})
    sandbox.update_ppk("demo", "C0B17C3EEC75", new)
    assert "Source mode allowed: 1700–1900 mV" in (sandbox.cdir("demo").instructions / "CLAUDE.md").read_text()
    actions = [r["action"] for r in sandbox.audit("demo").read()]
    assert "ppk-config-changed" in actions and "ppk-source-mode-confirmed" in actions
    sandbox.detach("demo", "C0B17C3EEC75")
    assert any(e.cmd[:3] == ["ppk", "power", "off"] for e in backend.execs)  # source mode → power off first
    assert sandbox.load("demo").devices == []


def test_ppk_power_off_failure_is_loud(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_ppk()
    src = PpkSourceSettings(voltage_min_mv=1700, voltage_max_mv=1900, voltage_mv=1800, wiring_confirmed=True)
    sandbox.create(
        req(
            None,
            devices=[
                DeviceRequest(
                    "C0B17C3EEC75", PPK.model_copy(update={"mode_policy": PpkModePolicy.AMPERE_SOURCE, "source": src})
                )
            ],
        )
    )
    backend.exec_handler = lambda c: ExecResult(1 if c.cmd[:1] == ["ppk"] else 0, "serial timeout")
    with pytest.raises(NcsboxError, match="Unplug it manually"):
        sandbox.detach("demo", "C0B17C3EEC75")


def test_hotplug_reconciles_owned_device(sandbox: Sandbox, sysfs: FakeSysfs) -> None:
    sysfs.add_dk(dev=14)
    sandbox.create(req(None, devices=[DeviceRequest("001057700560")]))
    msgs: list[str] = []
    sandbox.on_hotplug = lambda c, s, m: msgs.append(m)
    sysfs.remove("3-1.3.3")
    sandbox._on_hotplug("001057700560")
    assert not sandbox.load("demo").devices[0].connected and "disconnected" in msgs[-1]
    sysfs.add_dk(dev=17)
    sandbox._on_hotplug("001057700560")
    d = sandbox.load("demo").devices[0]
    assert d.connected and d.nodes[0].path == "/dev/bus/usb/003/017" and "re-enumerated" in msgs[-1]
    assert [r["action"] for r in sandbox.audit("demo").read()][-2:] == ["device-disconnected", "device-reenumerated"]


def test_delete_is_robust(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sandbox.create(req(None, devices=[DeviceRequest("001057700560")]))
    backend.remove("ncsbox-demo-proxy")  # pieces already gone
    backend.remove_network("ncsbox-demo-egress")
    sandbox.delete("demo")
    assert not sandbox.cdir("demo").path.exists() and backend.containers == {} and backend.networks == {}
    sandbox.delete("demo")  # idempotent


def test_reconcile(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs) -> None:
    sysfs.add_dk()
    sandbox.create(req(None, devices=[DeviceRequest("001057700560")]))
    sandbox.create(req(None, name="gone"))
    backend.remove("ncsbox-gone")
    backend.create_network("ncsbox-zombie", True, {"ncsbox": "1", "ncsbox.name": "zombie"})
    (sandbox.data.containers / "stray").mkdir()
    rep = sandbox.reconcile()
    assert rep.orphan_resources == ["network:ncsbox-zombie"]
    assert rep.orphan_folders == [sandbox.data.containers / "stray"]
    assert rep.missing_containers == ["gone"] and rep.reattached == [("demo", "001057700560")]
    sandbox.cleanup_orphans(rep)
    assert "ncsbox-zombie" not in backend.networks and not (sandbox.data.containers / "stray").exists()


def test_spec_is_pure(sandbox: Sandbox) -> None:
    meta = sandbox.create(req(None))
    a = build_container_spec(meta, sandbox.cdir("demo"), sandbox.library, {})
    b = build_container_spec(meta, sandbox.cdir("demo"), sandbox.library, {})
    assert a == b and a.memory_bytes == 8 * 2**30 and a.pids_limit == 4096
