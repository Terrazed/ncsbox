"""Offscreen smoke tests for the GUI against the fake Docker backend (skipped without PySide6)."""

from __future__ import annotations

import gc
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("NCSBOX_NO_WEBENGINE", "1")

from conftest import FakeBackend, FakeSysfs, events_file, git
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QDialog

from ncsbox.core.container import CreateRequest, DeviceRequest, Sandbox
from ncsbox.core.docker_backend import ExecResult
from ncsbox.core.models import AppSource, PpkConfig, PpkModePolicy
from ncsbox.gui import common

FIX = Path(__file__).parents[1] / "fixtures" / "transcripts"
PPK = PpkConfig(ampere_vdd_mv=1800, measurement_setup="nRF54L15 DK P6", linked_device="001057700560")


@pytest.fixture(scope="module")
def qapp() -> Iterator[QApplication]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    yield app
    # Destroy every widget while the QApplication still exists; widgets that outlive it are freed at
    # interpreter exit in arbitrary order, which corrupted the heap ("malloc_consolidate" at exit).
    for w in app.topLevelWidgets():
        w.close()
        w.deleteLater()
    pump(timeout=0.3)
    gc.collect()
    app.processEvents()


def pump(pred: Callable[[], bool] = lambda: False, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        common.wait_all(20)
        QThreadPool.globalInstance().waitForDone(20)
        QApplication.processEvents()
        if pred():
            return True
    return pred()


@pytest.fixture
def populated(sandbox: Sandbox, backend: FakeBackend, sysfs: FakeSysfs, app_dir: Path) -> Sandbox:
    import numpy as np

    sysfs.add_dk()
    sysfs.add_ppk()
    backend.exec_handler = lambda c: ExecResult(0, "")
    sandbox.create(
        CreateRequest(
            name="demo",
            app_source=AppSource(kind="folder", path=app_dir),
            sdk_versions=["v3.4.2", "v3.4.1"],
            sdk_active="v3.4.2",
            devices=[DeviceRequest("001057700560"), DeviceRequest("C0B17C3EEC75", PPK)],
        )
    )
    c = sandbox.cdir("demo")
    shutil.copytree(FIX, c.transcripts, dirs_exist_ok=True)
    events_file(c.events, "SessionStart", "UserPromptSubmit", "PreToolUse", "Stop")
    (c.reports / "report-20261127-1200.md").write_text(
        "# Report\n\n![plot](../measurements/m1/plot.png)\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    )
    (c.app / "src" / "main.c").write_text("int main(void) { return 2; }\n")
    git(c.app, "checkout", "-q", "-b", "agent/work")
    git(c.app, "commit", "-qam", "fix")
    for i, avg in enumerate((5.0, 3.0)):
        m = c.measurements / f"20261127-12000{i}-m{i}"
        m.mkdir(parents=True)
        cur = np.full(20_000, avg, np.float32)
        cur[100:300] = 3000
        np.savez_compressed(
            m / "raw.npz",
            current_ua=cur,
            sample_index=np.arange(cur.size, dtype=np.uint32),
            sample_rate_hz=np.int64(100_000),
            started_at=np.float64(0),
        )
        (m / "summary.json").write_text(
            json.dumps(
                {
                    "mode": "ampere",
                    "duration_s": 0.2,
                    "avg_ua": avg,
                    "max_ua": 3000.0,
                    "charge_uc": 1.0,
                    "dropped_samples": 0,
                    "dropped_pct": 0.0,
                    "serial": "C0B17C3EEC75",
                }
            )
        )
    sandbox.create(
        CreateRequest(name="other", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    backend.stop("ncsbox-other")
    return sandbox


def test_main_window_all_tabs(qapp: QApplication, populated: Sandbox, tmp_path: Path) -> None:
    from ncsbox.gui.app import MainWindow

    win = MainWindow(populated, start_background=False)
    win.show()
    assert pump(lambda: win.list.topLevelItemCount() == 2)
    win.poll()
    assert pump(lambda: "demo" in win.views and win.rows["demo"].cost > 0)
    row = next(it for it in win._items() if it.text(0) == "demo")
    assert row.text(1) == "running" and row.text(4) == "2/2" and row.text(7).startswith("≈$")
    view = win.views["demo"]
    for i in range(view.tabs.count()):
        view.tabs.setCurrentIndex(i)
        pump(timeout=0.3)
        view.grab().save(str(tmp_path / f"tab-{i}.png"))
    assert "turn finished" in view.agent.feed.toPlainText()
    assert view.hardware.attached.topLevelItemCount() == 2 and len(view.hardware._ppk_widgets) == 1
    assert view.measurements.table.rowCount() == 2
    assert view.changes.files.topLevelItemCount() == 1
    assert view.sdks.list.count() == 2 and view.audit.table.rowCount() > 3
    assert view.reports.list.count() == 1
    assert "Session" in view.transcript.view.text.toHtml() or view.transcript.info.text().startswith("2 session")
    view.measurements.table.selectAll()
    view.measurements._compare()
    assert pump(lambda: view.measurements.stack.currentWidget() is view.measurements.canvas_holder)
    win.close()


def test_dialogs_construct(qapp: QApplication, populated: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    from ncsbox.gui import dialogs
    from ncsbox.gui.hardware import HardwareOverview

    monkeypatch.setattr(QDialog, "exec", lambda self: 0)
    for d in (
        dialogs.CreateDialog(populated),
        dialogs.SettingsDialog(populated),
        dialogs.SdkLibraryDialog(populated),
        dialogs.ImageBuilderDialog(populated),
        dialogs.DoctorDialog(populated),
        dialogs.ExportDialog(None, populated, "demo", before_delete=True),
        dialogs.RecreateDialog(None, populated, "demo"),
        HardwareOverview(populated),
    ):
        d.show()
        pump(timeout=0.3)
        d.close()


def test_create_dialog_builds_request(qapp: QApplication, populated: Sandbox, sysfs: FakeSysfs) -> None:
    from PySide6.QtCore import Qt

    from ncsbox.gui.dialogs import CreateDialog

    populated.detach("demo", "C0B17C3EEC75")
    d = CreateDialog(populated)
    assert pump(lambda: d.devs.count() == 1)
    d.r_analysis.setChecked(True)
    d.name.setText("fresh")
    d.r_empty.setChecked(True)
    d.versions.item(0).setCheckState(Qt.CheckState.Checked)
    d.devs.item(0).setCheckState(Qt.CheckState.Checked)
    assert list(d.ppk_editors) == ["C0B17C3EEC75"]
    with pytest.raises(Exception, match="PPK2 configuration"):
        d._request()  # VDD and setup are required, no defaults
    ed = d.ppk_editors["C0B17C3EEC75"]
    ed.vdd.setValue(1800)
    ed.setup.setPlainText("bench setup")
    req = d._request()
    assert req.name == "fresh" and req.devices[0].ppk is not None and req.devices[0].ppk.ampere_vdd_mv == 1800
    assert req.sdk_versions == [req.sdk_active]


def test_create_dialog_devzone_defaults(qapp: QApplication, populated: Sandbox, tmp_path: Path) -> None:
    from ncsbox.core.models import DEVZONE_ALLOW_LIST, SandboxMode
    from ncsbox.gui.dialogs import CreateDialog

    d = CreateDialog(populated)
    assert d.mode is SandboxMode.DEVZONE and d.r_devzone.isChecked()  # default mode
    assert d.tabs.isTabVisible(0) and not d.src_box.isVisibleTo(d)
    assert d.net.currentData() == "restricted" and d.allow.toPlainText().splitlines() == list(DEVZONE_ALLOW_LIST)
    assert d._checked_mcp() == ["nordic-mcp", "kapa-nordic"] and d.start_now.isChecked()
    assert d.model.currentData() == "claude-sonnet-5-5" and d.model.count() >= 3
    d.ticket_url.setText("https://devzone.nordicsemi.com/f/nordic-q-a/362999/ble-disconnects")
    assert d.name.text() == "362999"  # name from the ticket number
    att = tmp_path / "log.txt"
    att.write_text("x")
    d.attach_list.addItem(str(att))
    d.ticket_text.setPlainText("My device disconnects.")
    d.model.setCurrentIndex(d.model.findData("claude-opus-5-5"))
    req = d._request()
    assert req.mode is SandboxMode.DEVZONE and req.app_source.kind == "empty" and req.ticket_files == [att]
    assert req.agent and req.agent.model == "claude-opus-5-5" and req.agent.start_immediately
    assert req.initial_prompt and "DevZone_ticket.txt" in req.initial_prompt
    d.r_analysis.setChecked(True)  # switching mode applies that mode's defaults
    assert d._checked_mcp() == [] and not d.start_now.isChecked() and d.src_box.isVisibleTo(d)


def test_ppk_editor_source_rules(qapp: QApplication) -> None:
    from ncsbox.core.util import NcsboxError
    from ncsbox.gui.hardware import PpkConfigEditor

    ed = PpkConfigEditor(["001057700560"])
    ed.set_value(PPK)
    assert ed.value() == PPK
    assert not ed.source_box.isVisibleTo(ed)
    ed.policy.setCurrentIndex(1)
    assert ed.source_box.isVisibleTo(ed)
    with pytest.raises(NcsboxError):
        ed.value()  # source limits have no defaults
    for w, v in ((ed.src_min, 1700), (ed.src_val, 1800), (ed.src_max, 1900)):
        w.setValue(v)
    with pytest.raises(NcsboxError):
        ed.value()  # wiring not confirmed
    ed.confirm.setChecked(True)
    cfg = ed.value()
    assert cfg.mode_policy is PpkModePolicy.AMPERE_SOURCE and cfg.source and cfg.source.voltage_mv == 1800
