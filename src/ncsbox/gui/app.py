"""ncsbox desktop application: main window, live monitoring, tray notifications."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QSplitter,
    QStackedWidget,
    QSystemTrayIcon,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncsbox import __version__
from ncsbox.core.agent import AgentState
from ncsbox.core.audit import setup_logging
from ncsbox.core.container import Sandbox
from ncsbox.core.docker_backend import Backend, DockerBackend
from ncsbox.core.models import ContainerMeta, NetworkMode
from ncsbox.core.monitor import Monitor, MonitorEvent
from ncsbox.core.paths import DataRoot, default_root

from .common import ErrorDialog, label, poll_pool, reads, run, show_error
from .tabs import STATE_COLORS, SandboxView

log = logging.getLogger("ncsbox.gui")
NET_ICON = {NetworkMode.ANTHROPIC_ONLY: "🔒", NetworkMode.RESTRICTED: "🔐", NetworkMode.FULL: "🌐"}
POLL_MS = 2000


@dataclass
class Row:
    meta: ContainerMeta
    status: str
    state: AgentState
    cost: float
    estimated: bool
    events: list[dict[str, Any]]


class _Bridge(QObject):
    """Thread-safe hop for callbacks from non-Qt threads (pyudev hotplug)."""

    hotplug = Signal(str, str, str)


def app_icon() -> QIcon:
    from ncsbox.core.templates import package_data

    svg = package_data() / "ncsbox.svg"
    if svg.exists():
        icon = QIcon(str(svg))
        if not icon.isNull():
            return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#0b5fff"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 12, 12)
    p.setPen(QColor("white"))
    f = p.font()
    f.setBold(True)
    f.setPixelSize(30)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "nb")
    p.end()
    return QIcon(pm)


def _age(ts: datetime) -> str:
    s = (datetime.now(UTC) - ts).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit}"
    return "now"


class MainWindow(QMainWindow):
    def __init__(self, sb: Sandbox, start_background: bool = True) -> None:
        super().__init__()
        self.sb = sb
        self.setWindowTitle(f"ncsbox — {sb.data.root}")
        self.setWindowIcon(app_icon())
        self.resize(1360, 860)
        self.views: dict[str, SandboxView] = {}
        self.rows: dict[str, Row] = {}
        self._polling = False
        self.monitor = Monitor(sb, None)

        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))
        self.addToolBar(tb)

        def act(text: str, fn: Any, tip: str = "") -> QAction:
            a = QAction(text, self)
            a.setToolTip(tip or text)
            a.triggered.connect(fn)
            tb.addAction(a)
            return a

        act("＋ New sandbox", self.new_sandbox)
        tb.addSeparator()
        act("SDK library", self.sdk_library)
        act("Hardware", self.hardware_overview, "All connected Nordic/SEGGER devices and their owners")
        act("Images", self.image_builder)
        act("Settings", self.settings)
        act("Doctor", self.doctor)
        tb.addSeparator()
        act("Delete all stopped…", self.delete_stopped)

        split = QSplitter()
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(4, 4, 0, 4)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["sandbox", "container", "agent", "net", "HW", "NCS", "age", "cost", "mode"])
        self.list.setRootIsDecorated(False)
        self.list.setAlternatingRowColors(True)
        self.list.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context_menu)
        ll.addWidget(self.list)
        split.addWidget(left)
        self.stack = QStackedWidget()
        self.empty = QWidget()
        el = QVBoxLayout(self.empty)
        el.addStretch()
        self.empty_label = label("", muted=True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        el.addWidget(self.empty_label)
        el.addStretch()
        self.stack.addWidget(self.empty)
        split.addWidget(self.stack)
        split.setSizes([420, 940])
        self.setCentralWidget(split)
        self.list.currentItemChanged.connect(self._select)
        self.status_hw = QLabel("")
        self.statusBar().addPermanentWidget(self.status_hw)

        self.tray: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(app_icon(), self)
            m = QMenu()
            m.addAction("Show ncsbox", self.showNormal)
            m.addAction("Quit", QApplication.quit)
            self.tray.setContextMenu(m)
            self.tray.setToolTip("ncsbox")
            self.tray.show()

        self.bridge = _Bridge()
        self.bridge.hotplug.connect(self._hotplug_ui)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.reload_list()
        if start_background:
            self.timer.start(POLL_MS)
            self._start_background()

    # ------------------------------------------------------------------ background
    def _start_background(self) -> None:
        self.sb.on_hotplug = lambda c, s, m: self.bridge.hotplug.emit(c, s, m)
        try:
            self.sb.start_hotplug()
        except Exception as e:  # pyudev missing / no netlink: keep the app usable
            log.warning("hotplug monitor not started: %s", e)
            self.statusBar().showMessage(f"Hotplug monitor unavailable: {e}", 10000)

        def reconcile() -> Any:
            return self.sb.reconcile()

        def show(rep: Any) -> None:
            if rep.orphan_resources or rep.orphan_folders or rep.missing_containers or rep.released_devices:
                from .dialogs import ReconcileDialog

                ReconcileDialog(self.sb, rep, self).exec()
            self.reload_list()

        run(reconcile, show, pool=reads(), parent=self)

    def poll(self) -> None:
        if self._polling:
            return
        self._polling = True

        def work() -> tuple[list[MonitorEvent], dict[str, Row]]:
            events = self.monitor.poll()
            rows = {}
            for m in self.sb.metas():
                w = self.monitor.watch(m.name)
                rows[m.name] = Row(m, self.sb.status(m.name), w.state, w.cost_usd, w.cost_estimated, list(w.events))
            return events, rows

        def done(r: tuple[list[MonitorEvent], dict[str, Row]]) -> None:
            self._polling = False
            events, rows = r
            self._apply_rows(rows)
            for ev in events:
                self._notify(ev)

        def failed(e: BaseException, tb: str) -> None:
            self._polling = False
            self.statusBar().showMessage(f"Monitor error: {e}", 5000)
            log.warning("poll failed: %s\n%s", e, tb)

        run(work, done, failed, pool=poll_pool(), parent=self)

    def _notify(self, ev: MonitorEvent) -> None:
        if ev.kind in ("state", "queued-delivered"):
            if ev.kind == "queued-delivered":
                self.statusBar().showMessage(f"{ev.container}: {ev.message}", 6000)
            return
        self.statusBar().showMessage(f"{ev.container}: {ev.message}", 8000)
        if not self.sb.cfg.notifications:
            return
        title = f"ncsbox · {ev.container}"
        icon = (
            QSystemTrayIcon.MessageIcon.Warning
            if ev.kind in ("error", "cost-warning", "needs-input")
            else QSystemTrayIcon.MessageIcon.Information
        )
        if self.tray is not None:
            self.tray.showMessage(title, ev.message, icon, 8000)
        else:  # no system tray (e.g. GNOME without the AppIndicator extension): desktop notification
            from ncsbox.core.monitor import desktop_notify

            desktop_notify(ev)

    def _hotplug_ui(self, container: str, serial: str, msg: str) -> None:
        self.statusBar().showMessage(f"{container}: {msg}", 10000)
        if self.tray is not None:
            self.tray.showMessage(f"ncsbox · {container}", msg, QSystemTrayIcon.MessageIcon.Information, 6000)
        if container in self.views:
            self.views[container].hardware.refresh()

    # ------------------------------------------------------------------ list
    def reload_list(self) -> None:
        def work() -> dict[str, Row]:
            rows = {}
            for m in self.sb.metas():
                w = self.monitor.watch(m.name)
                rows[m.name] = Row(m, self.sb.status(m.name), w.state, w.cost_usd, w.cost_estimated, list(w.events))
            return rows

        run(work, self._apply_rows, pool=poll_pool(), parent=self)

    def _apply_rows(self, rows: dict[str, Row]) -> None:
        self.rows = rows
        current = self.list.currentItem().text(0) if self.list.currentItem() else None
        existing = {it.text(0): it for it in self._items()}
        for name in set(existing) - set(rows):
            self.list.takeTopLevelItem(self.list.indexOfTopLevelItem(existing[name]))
            self._drop_view(name)
        for name, r in rows.items():
            it = existing.get(name) or QTreeWidgetItem([name])
            if name not in existing:
                self.list.addTopLevelItem(it)
            dev_ok = sum(1 for d in r.meta.devices if d.connected)
            vals = [
                name,
                r.status,
                r.state.value,
                NET_ICON.get(r.meta.network_mode, "?"),
                f"{dev_ok}/{len(r.meta.devices)}" if r.meta.devices else "–",
                r.meta.sdk_active,
                _age(r.meta.created_at),
                f"{'≈' if r.estimated and r.cost else ''}${r.cost:.2f}",
                "DZ" if r.meta.mode.value == "devzone" else "App",
            ]
            for c, v in enumerate(vals):
                it.setText(c, v)
            it.setForeground(2, QColor(STATE_COLORS.get(r.state.value, "#667085")))
            it.setForeground(1, QColor("#079455" if r.status == "running" else "#667085"))
            it.setToolTip(3, r.meta.network_mode.value)
            it.setToolTip(8, "DevZone ticket" if r.meta.mode.value == "devzone" else "App analysis")
            if any(not d.connected for d in r.meta.devices):
                it.setForeground(4, QColor("#dc6803"))
                it.setToolTip(4, "a device is attached but disconnected")
            if name in self.views:
                self.views[name].update_live(r.state, r.events)
        self.list.sortItems(0, Qt.SortOrder.AscendingOrder)
        if not rows:
            self.empty_label.setText(
                "No sandboxes yet.\n\nImport an NCS version (SDK library), build the images "
                "(Images), then create a sandbox with “＋ New sandbox”."
            )
            self.stack.setCurrentWidget(self.empty)
        elif current is None and (items := self._items()):
            self.list.setCurrentItem(items[0])
        running = sum(1 for r in rows.values() if r.status == "running")
        self.status_hw.setText(f"{len(rows)} sandbox(es), {running} running")

    def _select(self, it: QTreeWidgetItem | None) -> None:
        if it is None:
            self.stack.setCurrentWidget(self.empty)
            return
        name = it.text(0)
        if name not in self.views:
            v = SandboxView(self.sb, name)
            v.deleted.connect(self._deleted)
            v.changed.connect(self.reload_list)
            self.views[name] = v
            self.stack.addWidget(v)
            if name in self.rows:
                v.update_live(self.rows[name].state, self.rows[name].events)
        else:
            self.views[name].refresh()
        self.stack.setCurrentWidget(self.views[name])

    def _items(self) -> list[QTreeWidgetItem]:
        return [it for i in range(self.list.topLevelItemCount()) if (it := self.list.topLevelItem(i)) is not None]

    def select(self, name: str) -> None:
        for it in self._items():
            if it.text(0) == name:
                self.list.setCurrentItem(it)

    def _drop_view(self, name: str) -> None:
        v = self.views.pop(name, None)
        if v is not None:
            self.stack.removeWidget(v)
            v.deleteLater()

    def _deleted(self, name: str) -> None:
        self._drop_view(name)
        self.reload_list()
        self.statusBar().showMessage(f"Deleted {name}", 6000)

    def _context_menu(self, pos: Any) -> None:
        it = self.list.itemAt(pos)
        if it is None:
            return
        self.list.setCurrentItem(it)
        v = self.views.get(it.text(0))
        if v is None:
            return
        m = QMenu(self)
        m.addAction("Start", v.overview._start)
        m.addAction("Stop", v.overview._stop)
        m.addAction("Watch agent", lambda: v.overview._terminal("watch"))
        m.addAction("Export…", v.overview._export)
        m.addSeparator()
        m.addAction("Delete…", v.overview._delete)
        m.exec(self.list.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------ global panels
    def new_sandbox(self) -> None:
        from .dialogs import CreateDialog

        dlg = CreateDialog(self.sb, self)
        if dlg.exec() and getattr(dlg, "created", None):
            self.reload_list()
            name: str = dlg.created  # type: ignore[assignment]
            QTimer.singleShot(600, lambda: self.select(name))
            if self.sb.load(name).pending_start is not None:
                # The agent waits for the MCP login: open it right away (the monitor starts the agent afterwards).
                QTimer.singleShot(900, lambda: self.views[name].overview._mcp_login() if name in self.views else None)
            elif getattr(dlg, "created_mcp", False):
                from .common import confirm

                if confirm(
                    self,
                    "MCP login",
                    f"{name} uses MCP servers that need a one-time browser login. Log in "
                    "now? (A terminal opens; follow its instructions.)",
                    "Log in now",
                ):
                    QTimer.singleShot(
                        900, lambda: self.views[name].overview._mcp_login() if name in self.views else None
                    )

    def sdk_library(self) -> None:
        from .dialogs import SdkLibraryDialog

        SdkLibraryDialog(self.sb, self).exec()

    def hardware_overview(self) -> None:
        from .hardware import HardwareOverview

        HardwareOverview(self.sb, self, on_open=self.select).exec()

    def image_builder(self) -> None:
        from .dialogs import ImageBuilderDialog

        ImageBuilderDialog(self.sb, self).exec()

    def settings(self) -> None:
        from .dialogs import SettingsDialog

        SettingsDialog(self.sb, self).exec()

    def doctor(self) -> None:
        from .dialogs import DoctorDialog

        DoctorDialog(self.sb, self).exec()

    def delete_stopped(self) -> None:
        from .common import confirm, run_with_progress

        names = [n for n, r in self.rows.items() if r.status != "running"]
        if not names:
            self.statusBar().showMessage("No stopped sandboxes", 4000)
            return
        if not confirm(
            self,
            "Delete all stopped",
            "Delete these sandboxes WITHOUT exporting?\n\n"
            + "\n".join(names)
            + "\n\nUse Export on each one first if you need its results.",
            "Delete all",
            danger=True,
        ):
            return

        def work(p: Any, c: Any) -> None:
            for n in names:
                self.sb.delete(n, p)

        run_with_progress(self, "Deleting stopped sandboxes", work, lambda _: self.reload_list(), cancellable=False)

    # ------------------------------------------------------------------ quit
    def closeEvent(self, e: QCloseEvent) -> None:
        self.timer.stop()
        failed = self.sb.power_off_all_ppk("app quit")
        if failed:
            ErrorDialog(
                self, "Could not switch DUT power off on: " + ", ".join(failed), "Unplug these PPK2s manually."
            ).exec()
        self.sb.stop_hotplug()
        super().closeEvent(e)


GUI_HELP = """usage: ncsbox-gui [--version] [-h]

Desktop application for ncsbox sandboxes. Environment: NCSBOX_ROOT (data root),
NCSBOX_DEBUG=1 (tracebacks in error dialogs), NCSBOX_NO_WEBENGINE=1 (plain HTML views).
The command-line interface is `ncsbox --help`."""


def main(argv: list[str] | None = None, backend: Backend | None = None) -> int:
    args = (argv if argv is not None else sys.argv)[1:]
    if any(a in ("-h", "--help") for a in args):
        print(GUI_HELP)
        return 0
    if "--version" in args:
        print(f"ncsbox {__version__}")
        return 0
    setup_logging(logging.DEBUG if os.environ.get("NCSBOX_DEBUG") else logging.INFO)
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
    inst = QApplication.instance()
    app = inst if isinstance(inst, QApplication) else QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("ncsbox")
    app.setApplicationVersion(__version__)
    app.setDesktopFileName("ncsbox")
    app.setWindowIcon(app_icon())
    try:
        sb = Sandbox(DataRoot(default_root()), backend or DockerBackend())
    except Exception as e:
        show_error(None, e)
        return 1
    win = MainWindow(sb)
    win.show()
    rc = app.exec()
    # Ordered shutdown: widgets and worker pools must go before the QApplication object.
    from .common import wait_all

    wait_all(5000)
    win.deleteLater()
    app.processEvents()
    del win
    return rc


if __name__ == "__main__":
    sys.exit(main())
