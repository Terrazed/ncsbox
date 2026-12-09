from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeBackend

from ncsbox.core import doctor
from ncsbox.core.container import Sandbox
from ncsbox.core.docker_backend import ContainerSpec
from ncsbox.core.download import available_versions, download_ncs, download_script
from ncsbox.core.util import NcsboxError

# ---------------------------------------------------------------------------------------- download


def test_available_versions_parses_real_format(backend: FakeBackend) -> None:
    out = '{"type":"info","data":{"ncs_versions":["v3.4.2","v3.4.1","v3.3.5","main"]}}'
    backend.run_output["ncsbox-download-search"] = [out]
    assert available_versions(backend, "img") == ["v3.4.2", "v3.4.1", "v3.3.5"]
    spec_names = [e for e in backend.containers]
    assert spec_names == []  # temporary container removed


def test_download_script_uses_toolchain_west() -> None:
    s = download_script("v3.3.5", shallow=True)
    assert "toolchain-manager install --ncs-version v3.3.5 --install-dir /dl" in s
    assert "toolchain-manager launch --ncs-version v3.3.5" in s and "--depth=1" in s
    assert "--depth" not in download_script("v3.3.5", shallow=False)


def fake_download(staging_writer: str = "ok"):  # type: ignore[no-untyped-def]
    def on_run(spec: ContainerSpec) -> None:
        dl = next(m.source for m in spec.mounts if m.target == "/dl")
        if staging_writer == "ok":
            (dl / "toolchains" / "911f4c5c26").mkdir(parents=True)
            (dl / "toolchains" / "911f4c5c26" / "environment.json").write_text('{"env_vars": []}')
            (dl / "toolchains" / "toolchains.json").write_text(
                json.dumps([{"toolchains": [{"identifier": {"bundle_id": "911f4c5c26"}, "ncs_versions": ["v3.3.5"]}]}])
            )
            (dl / "v3.3.5" / ".west").mkdir(parents=True)
            (dl / "v3.3.5" / ".west" / "config").write_text("[manifest]\npath = nrf\n")
            (dl / "v3.3.5" / "zephyr").mkdir()

    return on_run


def test_download_moves_into_library(sandbox: Sandbox, backend: FakeBackend) -> None:
    backend.on_run = fake_download()
    name = "ncsbox-download-v3-3-5"
    backend.run_output[name] = [
        "[ncsbox] installing toolchain for v3.3.5",
        "[ncsbox] fetching the west workspace",
        "=== updating zephyr",
        "[ncsbox] done",
    ]
    seen = []
    v = download_ncs(sandbox.library, backend, "img", "v3.3.5", shallow=True, progress=seen.append)
    assert v.toolchain_id == "911f4c5c26" and str(v.source_path).startswith("download:")
    assert (sandbox.library.ncs_path("v3.3.5") / ".west" / "config").exists()
    assert (sandbox.library.toolchain_path("911f4c5c26") / "environment.json").exists()
    assert not list(sandbox.data.sdks.glob(".download-*"))  # staging cleaned up
    assert name not in backend.containers
    assert seen[-1].fraction == 1.0 and any("Fetching" in p.step for p in seen)


def test_download_failures(sandbox: Sandbox, backend: FakeBackend) -> None:
    with pytest.raises(NcsboxError, match="Not an NCS version"):
        download_ncs(sandbox.library, backend, "img", "latest; rm -rf /")
    with pytest.raises(NcsboxError, match="already in the library"):
        download_ncs(sandbox.library, backend, "img", "v3.4.2")
    backend.run_exit["ncsbox-download-v3-3-5"] = 1
    backend.run_output["ncsbox-download-v3-3-5"] = ["error: 404 not found"]
    with pytest.raises(NcsboxError, match="failed") as e:
        download_ncs(sandbox.library, backend, "img", "v3.3.5")
    assert "404" in e.value.details
    backend.run_exit.clear()
    backend.on_run = fake_download("nothing")
    with pytest.raises(NcsboxError, match="no west workspace"):
        download_ncs(sandbox.library, backend, "img", "v3.3.5")
    assert "v3.3.5" not in sandbox.library.index().versions


# ---------------------------------------------------------------------------------------- doctor


def test_modemmanager_uses_device_truth(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))  # MM active
    monkeypatch.setattr(
        doctor, "nordic_tty_mm_flags", lambda: {"/dev/ttyACM0 (1915:c00a)": True, "/dev/ttyACM2 (1366:1069)": False}
    )
    c = doctor.check_modemmanager(rules="whatever")
    assert c.status == "warn" and "ttyACM2" in c.detail and c.needs_root and MM_RULE_IN(c.fix)
    monkeypatch.setattr(doctor, "nordic_tty_mm_flags", lambda: {"/dev/ttyACM0 (1915:c00a)": True})
    assert doctor.check_modemmanager("").status == "ok"
    monkeypatch.setattr(doctor, "nordic_tty_mm_flags", lambda: {})
    nrf_udev = 'ENV{NRF_CDC_ACM}=="1", ENV{ID_MM_CANDIDATE}="0", ENV{ID_MM_DEVICE_IGNORE}="1"'
    c = doctor.check_modemmanager(nrf_udev)
    assert c.status == "ok" and "no device connected" in c.detail


def MM_RULE_IN(fix: str) -> bool:
    return doctor.MM_RULE_PATH in fix and "ID_MM_DEVICE_IGNORE" in fix and "udevadm control --reload-rules" in fix


def test_disk_and_state_checks(sandbox: Sandbox, tmp_path: Path) -> None:
    assert doctor.check_disk(tmp_path / "does" / "not" / "exist", warn_gb=0, fail_gb=0).status == "ok"
    assert doctor.check_disk(tmp_path, warn_gb=1e9, fail_gb=0).status == "warn"
    checks = {c.name: c for c in doctor.check_sandbox_state(sandbox)}
    assert checks["Agent image"].status == "ok" and checks["SDK library"].detail == "2 NCS version(s)"
    sandbox.cfg.image_tag = "gone:tag"
    assert doctor.check_sandbox_state(sandbox)[0].status == "fail"
    assert checks["J-Link package"].status == "warn"


def test_pkexec_argv_is_not_shell_injected() -> None:
    argv = doctor.pkexec_argv(doctor.mm_rule_command())
    assert argv[:3] == ["pkexec", "sh", "-c"] and len(argv) == 4
