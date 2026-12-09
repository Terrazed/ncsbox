"""Per-sandbox tabs shown on the right of the main window."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncsbox.core.agent import AgentState, PromptQueue
from ncsbox.core.changes import changed_files, commits_since_baseline, file_diff
from ncsbox.core.container import Sandbox
from ncsbox.core.launch import open_folder, open_terminal, open_vscode, sandbox_shell_argv
from ncsbox.core.models import MODEL_CHOICES, ContainerMeta, NetworkMode, PromptDelivery
from ncsbox.core.monitor import format_event
from ncsbox.core.network import ProxyLogEntry
from ncsbox.core.render import report_html, transcript_html, transcript_markdown
from ncsbox.core.templates import list_tasks
from ncsbox.core.transcript import load_sessions
from ncsbox.core.util import NcsboxError

from .common import HtmlView, confirm, label, mono, op, reads, run, run_with_progress, show_error, status
from .hardware import HardwareTab
from .measure import MeasurementsTab

RECREATE_NOTE = "This restarts the container; the conversation will be resumed (claude --continue)."
STATE_COLORS = {
    "working": "#1570ef",
    "idle": "#079455",
    "waiting-for-input": "#dc6803",
    "error": "#d92d20",
    "stopped": "#667085",
}


def state_badge(state: str) -> str:
    return f'<span style="color:{STATE_COLORS.get(state, "#667085")}">●</span> {state}'


# ------------------------------------------------------------------------------------------------ Overview


class OverviewTab(QWidget):
    deleted = Signal(str)
    changed = Signal()

    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.status)
        self.legacy = QWidget()
        lg = QHBoxLayout(self.legacy)
        lg.setContentsMargins(8, 6, 8, 6)
        self.legacy.setStyleSheet("background:#fef0c7; color:#7a2e0e; border-radius:6px")
        lg.addWidget(
            label(
                "⚠ This sandbox still uses the old full-mode network, which can reach your LAN and is not "
                "logged. Recreate it to move it behind the proxy (the conversation is resumed)."
            ),
            1,
        )
        fixb = QPushButton("Recreate now")
        fixb.clicked.connect(self._fix_legacy)
        lg.addWidget(fixb)
        self.legacy.setVisible(False)
        lay.addWidget(self.legacy)
        self.waiting = QWidget()
        wl = QHBoxLayout(self.waiting)
        wl.setContentsMargins(8, 6, 8, 6)
        self.waiting.setStyleSheet("background:#e0f2fe; color:#0b4a6f; border-radius:6px")
        self.waiting_text = label("")
        wl.addWidget(self.waiting_text, 1)
        for text, fn in (("Log in…", self._mcp_login), ("Start without MCP", self._skip_mcp_wait)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            wl.addWidget(b)
        self.waiting.setVisible(False)
        lay.addWidget(self.waiting)

        def group(title: str, buttons: list[tuple[Any, Any]]) -> QGroupBox:
            g = QGroupBox(title)
            h = QHBoxLayout(g)
            for text, fn in buttons:
                if isinstance(text, QWidget):
                    h.addWidget(text)
                    continue
                b = QPushButton(text)
                b.clicked.connect(fn)
                h.addWidget(b)
            h.addStretch()
            return g

        term = QToolButton()
        term.setText("Open terminal ▾")
        term.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        m = QMenu(term)
        m.addAction("Watch / interact with agent (tmux)", lambda: self._terminal("watch"))
        m.addAction("New shell as agent", lambda: self._terminal("shell"))
        m.addAction("Root shell…", lambda: self._terminal("root"))
        term.setMenu(m)
        lay.addWidget(
            group(
                "Container",
                [
                    ("Start", self._start),
                    ("Stop", self._stop),
                    ("Restart", self._restart),
                    ("Recreate…", self._recreate),
                ],
            )
        )
        lay.addWidget(
            group(
                "Agent",
                [
                    ("Start agent…", self._start_agent),
                    ("Restart agent", self._restart_agent),
                    ("Interrupt (Esc)", lambda: self._interrupt(False)),
                    ("Ctrl-C", lambda: self._interrupt(True)),
                    ("Change model…", self._change_model),
                ],
            )
        )
        self.ticket_box = group(
            "DevZone ticket",
            [
                ("View ticket", self._view_ticket),
                ("Open Ticket folder", lambda: open_folder(self.sb.cdir(self.name).ticket)),
                ("Add attachments…", self._add_attachments),
            ],
        )
        self.ticket_info = label("", muted=True)
        self.ticket_box.layout().insertWidget(0, self.ticket_info)
        lay.addWidget(self.ticket_box)
        self.mcp_status = label("", muted=True)
        mcp_box = group(
            "MCP servers",
            [
                (self.mcp_status, None),
                ("Log in…", self._mcp_login),
                ("Check status", self._mcp_check),
                ("Configure…", self._mcp_configure),
            ],
        )
        lay.addWidget(mcp_box)
        lay.addWidget(
            group(
                "Open",
                [
                    (term, None),
                    ("Folder", lambda: open_folder(self.sb.cdir(self.name).path)),
                    ("VS Code", lambda: self._vscode()),
                ],
            )
        )
        lay.addWidget(group("Lifecycle", [("Export…", self._export), ("Delete…", self._delete)]))
        self.params = QTreeWidget()
        self.params.setHeaderLabels(["parameter", "value"])
        self.params.setRootIsDecorated(False)
        self.params.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.params, 1)

    def refresh(self) -> None:
        def work() -> tuple[ContainerMeta, str, bool]:
            try:
                legacy = self.sb.is_legacy_network(self.name)
            except Exception:
                legacy = False
            return self.sb.load(self.name), self.sb.status(self.name), legacy

        run(work, self._show, pool=reads(), parent=self)

    def _show(self, data: tuple[ContainerMeta, str, bool]) -> None:
        meta, st, legacy = data
        self.legacy.setVisible(legacy)
        self.waiting.setVisible(meta.pending_start is not None)
        if meta.pending_start is not None:
            self.waiting_text.setText(
                "⏳ The agent starts once these MCP servers are logged in: "
                + ", ".join(meta.pending_start.waiting_for)
                + ". ncsbox checks every few seconds while it is open."
            )
        self.ticket_box.setVisible(meta.ticket is not None)
        if meta.ticket is not None:
            self.ticket_info.setText(
                (meta.ticket.title or "(no title)")
                + (f" · {meta.ticket.url}" if meta.ticket.url else "")
                + f" · {len(meta.ticket.files)} attachment(s)"
            )
        if meta.mcp_servers:
            if not self.mcp_status.text():
                self.mcp_status.setText(", ".join(m.name for m in meta.mcp_servers) + " (status not checked)")
        else:
            self.mcp_status.setText("none configured")
        self.params.clear()
        rows = [
            ("mode", "DevZone ticket" if meta.mode.value == "devzone" else "App analysis"),
            ("description", meta.description or "–"),
            ("created", meta.created_at.astimezone().strftime("%Y-%m-%d %H:%M")),
            ("image", meta.image_tag),
            ("application", str(meta.app_source.path or meta.app_source.url or "empty")),
            ("NCS (active)", f"{meta.sdk_active}  of  {', '.join(meta.sdk_versions)}  [{meta.sdk_mode.value}]"),
            (
                "network",
                meta.network_mode.value
                + (f"  + {', '.join(meta.allow_list)}" if meta.network_mode is NetworkMode.RESTRICTED else ""),
            ),
            (
                "devices",
                ", ".join(f"{d.type.value}:{d.serial}{'' if d.connected else ' (disconnected)'}" for d in meta.devices)
                or "none",
            ),
            (
                "model",
                f"{meta.agent.model} · thinking {'on' if meta.agent.thinking else 'off'} · "
                f"permissions {meta.agent.permission_mode.value}",
            ),
            (
                "resources",
                f"{meta.resources.cpus:g} CPUs · {meta.resources.memory_gb:g} GB · {meta.resources.pids} pids",
            ),
            ("destructive HW ops", "allowed" if meta.agent.allow_destructive_hw else "not allowed"),
            ("MCP servers", ", ".join(m.name for m in meta.mcp_servers) or "none"),
            ("folder", str(self.sb.cdir(self.name).path)),
        ]
        for k, v in rows:
            self.params.addTopLevelItem(QTreeWidgetItem([k, v]))
        self.status.setText(f"<b>{self.name}</b> — container: {st}")

    # round-2 actions
    def _fix_legacy(self) -> None:
        if confirm(self, "Recreate", f"Recreate {self.name} behind the proxy? {RECREATE_NOTE}", "Recreate"):
            run_with_progress(
                self,
                f"Recreating {self.name}",
                lambda p, c: self.sb.recreate(self.name, None, p),
                self._after,
                cancellable=False,
            )

    def _change_model(self) -> None:
        meta = self.sb.load(self.name)
        items = [f"{t}  ({mid})" for mid, t in MODEL_CHOICES.items()]
        ids = list(MODEL_CHOICES)
        cur = ids.index(meta.agent.model) if meta.agent.model in ids else 0
        choice, ok = QInputDialog.getItem(
            self,
            "Change model",
            "Model (a running agent is restarted and resumes the conversation):",
            items,
            cur,
            False,
        )
        if ok and ids[items.index(choice)] != meta.agent.model:
            mid = ids[items.index(choice)]
            op(self, lambda: self.sb.set_model(self.name, mid), self._after, f"Switching to {choice}…")

    def _view_ticket(self) -> None:
        from PySide6.QtWidgets import QDialog

        from ncsbox.core.container import TICKET_FILE

        d = QDialog(self)
        d.setWindowTitle(f"Ticket — {self.name}")
        d.resize(760, 600)
        dl = QVBoxLayout(d)
        t = QPlainTextEdit((self.sb.cdir(self.name).ticket / TICKET_FILE).read_text(errors="replace"))
        t.setReadOnly(True)
        dl.addWidget(t)
        d.exec()

    def _add_attachments(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Add ticket attachments", str(Path.home() / "Downloads"))
        if files:
            op(
                self,
                lambda: self.sb.add_ticket_files(self.name, [Path(f) for f in files]),
                self._after,
                "Adding attachments…",
            )

    def _mcp_login(self) -> None:
        from ncsbox.core.launch import mcp_login_argv

        meta = self.sb.load(self.name)
        if not meta.mcp_servers:
            show_error(self, NcsboxError("No MCP servers configured", details="Use Configure… first."))
            return
        if self.sb.status(self.name) != "running":
            show_error(self, NcsboxError("Start the container first"))
            return
        self.sb.audit(self.name).write("mcp-login-started", servers=[m.name for m in meta.mcp_servers])
        try:
            open_terminal(
                self.sb.cfg.terminal,
                mcp_login_argv(self.name, [m.name for m in meta.mcp_servers]),
                f"ncsbox {self.name}: MCP login",
            )
        except NcsboxError as e:
            show_error(self, e)

    def _skip_mcp_wait(self) -> None:
        op(self, lambda: self.sb.cancel_mcp_wait(self.name), self._after, "Starting agent…")

    def _mcp_check(self) -> None:
        self.mcp_status.setText("checking…")

        def show(st: dict[str, str]) -> None:
            self.mcp_status.setText(", ".join(f"{k}: {v}" for k, v in st.items()) or "no MCP servers responded")

        run(lambda: self.sb.mcp_status(self.name), show, pool=reads(), parent=self)

    def _mcp_configure(self) -> None:
        from PySide6.QtWidgets import QDialog, QDialogButtonBox

        meta = self.sb.load(self.name)
        have = {m.name for m in meta.mcp_servers}
        d = QDialog(self)
        d.setWindowTitle(f"MCP servers — {self.name}")
        dl = QVBoxLayout(d)
        lst = QListWidget()
        for srv in self.sb.cfg.mcp_servers:
            it = QListWidgetItem(f"{srv.name} — {srv.description}")
            it.setData(Qt.ItemDataRole.UserRole, srv.name)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if srv.name in have else Qt.CheckState.Unchecked)
            lst.addItem(it)
        dl.addWidget(lst)
        dl.addWidget(
            label(
                "Applying restarts a running agent (it resumes the conversation). New servers need a login afterwards.",
                muted=True,
            )
        )
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        dl.addWidget(bb)
        if not d.exec():
            return
        names = [
            lst.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(lst.count())
            if lst.item(i).checkState() == Qt.CheckState.Checked
        ]
        self.mcp_status.setText("")
        op(self, lambda: self.sb.set_mcp_servers(self.name, names), self._after, "Updating MCP servers…")

    # actions
    def _after(self, _: Any = None) -> None:
        self.refresh()
        self.changed.emit()

    def _start(self) -> None:
        def done(warning: Any) -> None:
            self._after()
            if warning:
                status(self, warning, 12000)

        op(self, lambda: self.sb.start(self.name), done, f"Starting {self.name}…")

    def _stop(self) -> None:
        op(self, lambda: self.sb.stop(self.name), self._after, f"Stopping {self.name}…")

    def _restart(self) -> None:
        op(self, lambda: self.sb.restart(self.name), self._after, f"Restarting {self.name}…")

    def _recreate(self) -> None:
        from .dialogs import RecreateDialog

        dlg = RecreateDialog(self, self.sb, self.name)
        if dlg.exec() and dlg.edit is not None:
            edit = dlg.edit
            run_with_progress(
                self,
                f"Recreating {self.name}",
                lambda p, c: self.sb.recreate(self.name, edit, p),
                self._after,
                cancellable=False,
            )

    def _start_agent(self) -> None:
        tasks = list_tasks(self.sb.data)
        items = ["(no prompt — just start)", "(resume last conversation)"] + [t.title for t in tasks]
        choice, ok = QInputDialog.getItem(self, "Start agent", "Initial task:", items, 0, False)
        if not ok:
            return
        prompt, resume = None, False
        if choice == items[1]:
            resume = True
        elif choice != items[0]:
            t = tasks[items.index(choice) - 2]
            values = {}
            for var, desc in t.variables.items():
                v, ok = QInputDialog.getText(self, t.title, desc)
                if not ok:
                    return
                values[var] = v
            prompt = t.render(values)
        op(self, lambda: self.sb.start_agent(self.name, prompt, resume), self._after, "Starting agent…")

    def _restart_agent(self) -> None:
        def work() -> None:
            meta = self.sb.load(self.name)
            self.sb.agent.restart(meta, self.sb.creds.auth_env())
            self.sb.audit(self.name).write("agent-restarted")

        op(self, work, self._after, "Restarting agent…")

    def _interrupt(self, hard: bool) -> None:
        def work() -> None:
            self.sb.agent.interrupt(self.sb.load(self.name), hard)
            self.sb.audit(self.name).write("agent-interrupted", hard=hard)

        op(self, work, None, "Interrupting agent…")

    def _terminal(self, mode: str) -> None:
        if mode == "root":
            if not confirm(
                self,
                "Root shell",
                "Open a ROOT shell in the sandbox? Root inside the container can "
                "create device nodes and edit the PPK2 policy.",
                "Open",
                danger=True,
            ):
                return
            self.sb.audit(self.name).write("root-shell-opened")
        try:
            open_terminal(self.sb.cfg.terminal, sandbox_shell_argv(self.name, mode), f"ncsbox {self.name}")
        except NcsboxError as e:
            show_error(self, e)

    def _vscode(self) -> None:
        try:
            open_vscode(self.sb.cdir(self.name).workspace)
        except NcsboxError as e:
            show_error(self, e)

    def _export(self) -> None:
        from .dialogs import ExportDialog

        ExportDialog(self, self.sb, self.name).exec()

    def _delete(self) -> None:
        from .dialogs import ExportDialog

        dlg = ExportDialog(self, self.sb, self.name, before_delete=True)
        if not dlg.exec():
            return
        if not confirm(
            self,
            "Delete sandbox",
            f"Delete {self.name}? Devices are detached, the container, proxy and "
            f"network are removed, and the folder\n{self.sb.cdir(self.name).path}\n"
            "is deleted.",
            "Delete",
            danger=True,
        ):
            return
        run_with_progress(
            self,
            f"Deleting {self.name}",
            lambda p, c: self.sb.delete(self.name, p),
            lambda _: self.deleted.emit(self.name),
            cancellable=False,
        )


# ------------------------------------------------------------------------------------------------ Agent


class AgentTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        self.shown = 0
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.state = QLabel(state_badge("stopped"))
        self.state.setTextFormat(Qt.TextFormat.RichText)
        self.queue = label("", muted=True)
        top.addWidget(self.state)
        top.addWidget(self.queue)
        top.addStretch()
        report = QPushButton("Ask for report")
        report.clicked.connect(self._report)
        top.addWidget(report)
        lay.addLayout(top)
        self.feed = QPlainTextEdit()
        self.feed.setReadOnly(True)
        self.feed.setFont(mono())
        self.feed.setMaximumBlockCount(5000)
        lay.addWidget(self.feed, 1)
        tpl = QHBoxLayout()
        self.tasks = QComboBox()
        self.tasks.addItem("Task template…", None)
        tpl.addWidget(self.tasks)
        ins = QPushButton("Insert")
        ins.clicked.connect(self._insert_task)
        tpl.addWidget(ins)
        tpl.addStretch()
        tpl.addWidget(QLabel("When busy:"))
        self.delivery = QComboBox()
        self.delivery.addItem("queue until the turn ends", PromptDelivery.QUEUE.value)
        self.delivery.addItem("interrupt and send now", PromptDelivery.INTERRUPT.value)
        tpl.addWidget(self.delivery)
        lay.addLayout(tpl)
        row = QHBoxLayout()
        self.prompt = QPlainTextEdit()
        self.prompt.setPlaceholderText("Prompt for the agent (Ctrl+Enter to send)")
        self.prompt.setFixedHeight(90)
        row.addWidget(self.prompt, 1)
        send = QPushButton("Send")
        send.setDefault(True)
        send.clicked.connect(self._send)
        row.addWidget(send)
        lay.addLayout(row)
        QShortcut(QKeySequence("Ctrl+Return"), self.prompt, self._send)
        self._load_tasks()

    def _load_tasks(self) -> None:
        for t in list_tasks(self.sb.data):
            self.tasks.addItem(t.title, t)

    def update_live(self, state: str, events: list[dict[str, Any]]) -> None:
        self.state.setText(state_badge(state))
        if len(events) < self.shown:
            self.feed.clear()
            self.shown = 0
        for e in events[self.shown :]:
            self.feed.appendPlainText(format_event(e))
        self.shown = len(events)
        n = len(PromptQueue(self.sb.cdir(self.name).prompt_queue).items())
        self.queue.setText(f"· {n} queued prompt(s)" if n else "")

    def _insert_task(self) -> None:
        t = self.tasks.currentData()
        if t is None:
            return
        values = {}
        for var, desc in t.variables.items():
            v, ok = QInputDialog.getText(self, t.title, desc)
            if not ok:
                return
            values[var] = v
        self.prompt.setPlainText(t.render(values))

    def _send(self) -> None:
        text = self.prompt.toPlainText().strip()
        if not text:
            return
        delivery = PromptDelivery(self.delivery.currentData())

        def work() -> str:
            meta = self.sb.load(self.name)
            r = self.sb.agent.send(meta, self.sb.cdir(self.name), text, delivery)
            self.sb.audit(self.name).write("prompt-queued" if r.queued else "prompt-sent", text=text)
            return r.message

        def done(msg: str) -> None:
            self.prompt.clear()
            status(self, msg, 5000)

        op(self, work, done)

    def _report(self) -> None:
        op(self, lambda: self.sb.ask_report(self.name), lambda m: status(self, m, 5000))


# ------------------------------------------------------------------------------------------------ Transcript


class TranscriptTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        self.full = QCheckBox("Full tool outputs")
        reload_ = QPushButton("Reload")
        save = QPushButton("Export…")
        self.info = label("", muted=True)
        row.addWidget(self.info)
        row.addStretch()
        for w in (self.full, reload_, save):
            row.addWidget(w)
        lay.addLayout(row)
        self.view = HtmlView()
        lay.addWidget(self.view, 1)
        reload_.clicked.connect(self.refresh)
        self.full.toggled.connect(self.refresh)
        save.clicked.connect(self._save)

    def refresh(self) -> None:
        full = self.full.isChecked()

        def work() -> tuple[str, str]:
            sessions = load_sessions(self.sb.cdir(self.name).transcripts)
            unknown = sum(sum(s.stats.ignored_types.values()) for s in sessions)
            return transcript_html(sessions, self.name, full), f"{len(sessions)} session(s), {unknown} ignored records"

        run(work, lambda r: (self.view.set_html(r[0]), self.info.setText(r[1])), pool=reads(), parent=self)

    def _save(self) -> None:
        path, _filter = QFileDialog.getSaveFileName(
            self,
            "Export transcript",
            str(Path.home() / f"{self.name}-transcript.html"),
            "HTML (*.html);;Markdown (*.md)",
        )
        if not path:
            return
        full = self.full.isChecked()

        def work() -> None:
            sessions = load_sessions(self.sb.cdir(self.name).transcripts)
            text = (
                transcript_markdown(sessions, self.name, full)
                if path.endswith(".md")
                else transcript_html(sessions, self.name, full)
            )
            Path(path).write_text(text)

        op(self, work, None, f"Writing {path}…")


# ------------------------------------------------------------------------------------------------ Reports


class ReportsTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        split = QSplitter()
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        ll.addWidget(self.list)
        for text, fn in (
            ("Refresh", self.refresh),
            ("Open folder", lambda: open_folder(self.sb.cdir(self.name).reports)),
            ("Export…", self._export),
        ):
            b = QPushButton(text)
            b.clicked.connect(fn)
            ll.addWidget(b)
        split.addWidget(left)
        self.view = HtmlView()
        split.addWidget(self.view)
        split.setSizes([220, 700])
        lay.addWidget(split)
        self.list.currentItemChanged.connect(self._open)

    def refresh(self) -> None:
        d = self.sb.cdir(self.name).reports
        files = sorted(d.glob("*.md"), reverse=True) if d.is_dir() else []
        self.list.clear()
        for f in files:
            it = QListWidgetItem(f.name)
            it.setData(Qt.ItemDataRole.UserRole, str(f))
            self.list.addItem(it)
        if files:
            self.list.setCurrentRow(0)
        else:
            self.view.set_html(
                "<p style='font-family:sans-serif;color:#667085'>No reports yet. Use “Ask for report” "
                "in the Agent tab.</p>"
            )

    def _open(self, it: QListWidgetItem | None) -> None:
        if it is None:
            return
        p = Path(it.data(Qt.ItemDataRole.UserRole))
        self.view.set_html(report_html(p.read_text(errors="replace"), p.name), QUrl.fromLocalFile(str(p.parent) + "/"))

    def _export(self) -> None:
        from .dialogs import ExportDialog

        ExportDialog(self, self.sb, self.name).exec()


# ------------------------------------------------------------------------------------------------ Network


class NetworkTab(QWidget):
    changed = Signal()

    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        form = QFormLayout()
        mode_row = QHBoxLayout()
        self.mode = QComboBox()
        for m in NetworkMode:
            self.mode.addItem(m.value, m.value)
        apply_mode = QPushButton("Apply mode")
        apply_mode.clicked.connect(self._apply_mode)
        mode_row.addWidget(self.mode)
        mode_row.addWidget(apply_mode)
        mode_row.addStretch()
        form.addRow("Mode", mode_row)
        lay.addLayout(form)
        lay.addWidget(
            label(
                "anthropic-only: Claude API (+ MCP servers) · restricted: + the allow-list below · full: any "
                "public internet host and port. Every mode goes through the sandbox proxy and is logged; your "
                "LAN, this computer and other containers are never reachable. Switching mode is live.",
                muted=True,
            )
        )
        lay.addWidget(QLabel("<b>Allow-list</b> (restricted mode; one domain per line, *.example.com for subdomains)"))
        self.allow = QPlainTextEdit()
        self.allow.setFixedHeight(110)
        lay.addWidget(self.allow)
        ab = QHBoxLayout()
        apply_allow = QPushButton("Apply allow-list (live)")
        apply_allow.clicked.connect(self._apply_allow)
        ab.addWidget(apply_allow)
        ab.addStretch()
        lay.addLayout(ab)
        lr = QHBoxLayout()
        lr.addWidget(QLabel("<b>Proxy log</b>"))
        lr.addStretch()
        self.denied_only = QCheckBox("Denied/blocked only")
        self.denied_only.toggled.connect(self.refresh)
        lr.addWidget(self.denied_only)
        rb = QPushButton("Refresh")
        rb.clicked.connect(self.refresh)
        lr.addWidget(rb)
        lay.addLayout(lr)
        self.log = QTreeWidget()
        self.log.setHeaderLabels(["time", "decision", "host", "port", "method"])
        self.log.setRootIsDecorated(False)
        self.log.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.log, 1)

    def refresh(self) -> None:
        def work() -> tuple[ContainerMeta, list[ProxyLogEntry]]:
            meta = self.sb.load(self.name)
            log = [] if self.sb.is_legacy_network(self.name) else self.sb.network.proxy_log(self.name, 1000)
            return meta, log

        run(work, self._show, pool=reads(), parent=self)

    def _show(self, data: tuple[ContainerMeta, list[ProxyLogEntry]]) -> None:
        meta, log = data
        self.mode.setCurrentIndex(self.mode.findData(meta.network_mode.value))
        if not self.allow.hasFocus():
            self.allow.setPlainText("\n".join(meta.allow_list))
        self.log.clear()
        for e in reversed(log):
            if self.denied_only.isChecked() and e.allowed:
                continue
            it = QTreeWidgetItem([e.time, e.decision.upper(), e.host, str(e.port or ""), e.method])
            it.setForeground(1, QColor({"allow": "#079455", "deny": "#d92d20", "blocked": "#b54708"}[e.decision]))
            if e.decision == "blocked":
                it.setToolTip(1, "connection refused by the proxy firewall (private/LAN address) or unreachable")
            self.log.addTopLevelItem(it)
        if not log and self.sb.is_legacy_network(self.name):
            self.log.addTopLevelItem(QTreeWidgetItem(["", "", "old full-mode network: not logged (Recreate it)"]))

    def _apply_mode(self) -> None:
        mode = NetworkMode(self.mode.currentData())
        meta = self.sb.load(self.name)
        legacy = self.sb.is_legacy_network(self.name)
        if mode == meta.network_mode and not legacy:
            return
        if legacy and not confirm(
            self,
            "Change network mode",
            f"This sandbox still uses the old full-mode network. {RECREATE_NOTE}",
            "Recreate",
        ):
            return
        op(
            self,
            lambda: self.sb.set_network_mode(self.name, mode),
            lambda m: (self.refresh(), self.changed.emit(), status(self, m, 6000)),
            "Changing network mode…",
        )

    def _apply_allow(self) -> None:
        domains = [d.strip() for d in self.allow.toPlainText().splitlines() if d.strip()]
        op(
            self,
            lambda: self.sb.set_allow_list(self.name, domains),
            lambda active: (
                self.refresh(),
                status(self, f"active: {', '.join(active)}", 6000),
            ),
            "Reloading proxy…",
        )


# ------------------------------------------------------------------------------------------------ SDKs


class SdksTab(QWidget):
    changed = Signal()

    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("<b>Mounted NCS versions</b>"))
        self.list = QListWidget()
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        for text, fn in (("Make active", self._activate), ("Add version…", self._add), ("Remove", self._remove)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        lay.addWidget(
            label(
                "Making a version active takes effect on the agent's next command (no restart). Adding or "
                "removing versions changes the mounts: " + RECREATE_NOTE,
                muted=True,
            )
        )

    def refresh(self) -> None:
        meta = self.sb.load(self.name)
        idx = self.sb.library.index()
        self.list.clear()
        for v in meta.sdk_versions:
            tc = idx.versions[v].toolchain_id if v in idx.versions else "?"
            it = QListWidgetItem(
                f"{'★ ' if v == meta.sdk_active else '   '}{v}   (toolchain {tc}, {meta.sdk_mode.value})"
            )
            it.setData(Qt.ItemDataRole.UserRole, v)
            self.list.addItem(it)

    def _sel(self) -> str | None:
        it = self.list.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    def _activate(self) -> None:
        v = self._sel()
        if v:
            op(self, lambda: self.sb.set_active_sdk(self.name, v), lambda _: (self.refresh(), self.changed.emit()))

    def _recreate(self, versions: list[str], active: str) -> None:
        run_with_progress(
            self,
            f"Recreating {self.name}",
            lambda p, c: self.sb.recreate(
                self.name, lambda m: m.model_copy(update={"sdk_versions": versions, "sdk_active": active}), p
            ),
            lambda _: (self.refresh(), self.changed.emit()),
            cancellable=False,
        )

    def _add(self) -> None:
        meta = self.sb.load(self.name)
        avail = [v for v in self.sb.library.index().versions if v not in meta.sdk_versions]
        if not avail:
            show_error(
                self,
                NcsboxError(
                    "Every library version is already mounted", details="Import more versions in the SDK library."
                ),
            )
            return
        v, ok = QInputDialog.getItem(self, "Add NCS version", "Version:", avail, 0, False)
        if ok and confirm(self, "Add NCS version", f"Mount {v} in {self.name}?\n\n{RECREATE_NOTE}", "Recreate"):
            self._recreate([*meta.sdk_versions, v], meta.sdk_active)

    def _remove(self) -> None:
        v = self._sel()
        meta = self.sb.load(self.name)
        if not v:
            return
        if v == meta.sdk_active:
            show_error(self, NcsboxError("Make another version active before removing this one"))
            return
        if confirm(self, "Remove NCS version", f"Unmount {v} from {self.name}?\n\n{RECREATE_NOTE}", "Recreate"):
            self._recreate([x for x in meta.sdk_versions if x != v], meta.sdk_active)


# ------------------------------------------------------------------------------------------------ Changes


class DiffHighlighter(QSyntaxHighlighter):
    def highlightBlock(self, text: str) -> None:
        fmt = QTextCharFormat()
        if text.startswith("+") and not text.startswith("+++"):
            fmt.setForeground(QColor("#079455"))
        elif text.startswith("-") and not text.startswith("---"):
            fmt.setForeground(QColor("#d92d20"))
        elif text.startswith("@@"):
            fmt.setForeground(QColor("#6941c6"))
        elif text.startswith(("diff ", "index ", "+++", "---")):
            fmt.setFontWeight(700)
        else:
            return
        self.setFormat(0, len(text), fmt)


class ChangesTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.summary = label("", muted=True, wrap=False)
        top.addWidget(self.summary, 1)
        rb = QPushButton("Refresh")
        rb.clicked.connect(self.refresh)
        top.addWidget(rb)
        lay.addLayout(top)
        split = QSplitter()
        self.files = QTreeWidget()
        self.files.setHeaderLabels(["", "file", "+", "−"])
        self.files.setRootIsDecorated(False)
        self.files.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        split.addWidget(self.files)
        self.diff = QPlainTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setFont(mono())
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        DiffHighlighter(self.diff.document())
        split.addWidget(self.diff)
        split.setSizes([300, 700])
        lay.addWidget(split, 1)
        self.files.currentItemChanged.connect(self._show_file)

    def refresh(self) -> None:
        app = self.sb.cdir(self.name).app
        run(lambda: (changed_files(app), commits_since_baseline(app)), self._fill, pool=reads(), parent=self)

    def _fill(self, data: tuple[Any, list[str]]) -> None:
        files, commits = data
        self.files.clear()
        for f in files:
            self.files.addTopLevelItem(
                QTreeWidgetItem(
                    [
                        f.status,
                        f.path,
                        "bin" if f.added is None else str(f.added),
                        "" if f.removed is None else str(f.removed),
                    ]
                )
            )
        self.summary.setText(
            f"{len(files)} file(s) changed vs baseline · {len(commits)} commit(s): " + "; ".join(commits[:5])
        )
        if not files:
            self.diff.setPlainText("No changes compared to the imported baseline.")

    def _show_file(self, it: QTreeWidgetItem | None) -> None:
        if it is None:
            return
        app, path = self.sb.cdir(self.name).app, it.text(1)
        run(
            lambda: file_diff(app, path),
            lambda d: self.diff.setPlainText(d or "(no textual diff)"),
            pool=reads(),
            parent=self,
        )


# ------------------------------------------------------------------------------------------------ Audit


class AuditTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["time", "action", "details"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setWordWrap(False)
        lay.addWidget(self.table)
        row = QHBoxLayout()
        row.addStretch()
        rb = QPushButton("Refresh")
        rb.clicked.connect(self.refresh)
        row.addWidget(rb)
        lay.addLayout(row)

    def refresh(self) -> None:
        recs = list(reversed(self.sb.audit(self.name).read()))
        self.table.setRowCount(len(recs))
        for r, rec in enumerate(recs):
            ts = rec.get("ts", "")
            with contextlib.suppress(TypeError, ValueError):
                ts = datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            details = {k: v for k, v in rec.items() if k not in ("ts", "action")}
            self.table.setItem(r, 0, QTableWidgetItem(str(ts)))
            self.table.setItem(r, 1, QTableWidgetItem(str(rec.get("action", ""))))
            d = QTableWidgetItem(json.dumps(details, default=str)[:400])
            d.setToolTip(json.dumps(details, indent=2, default=str)[:4000])
            self.table.setItem(r, 2, d)


# ------------------------------------------------------------------------------------------------ container


class SandboxView(QWidget):
    """All tabs for one sandbox. Tabs refresh lazily when shown; Agent tab is live."""

    deleted = Signal(str)
    changed = Signal()

    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.name = name
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.overview = OverviewTab(sb, name)
        self.agent = AgentTab(sb, name)
        self.transcript = TranscriptTab(sb, name)
        self.reports = ReportsTab(sb, name)
        self.hardware = HardwareTab(sb, name)
        self.measurements = MeasurementsTab(sb, name)
        self.network = NetworkTab(sb, name)
        self.sdks = SdksTab(sb, name)
        self.changes = ChangesTab(sb, name)
        self.audit = AuditTab(sb, name)
        for w, t in (
            (self.overview, "Overview"),
            (self.agent, "Agent"),
            (self.transcript, "Transcript"),
            (self.reports, "Reports"),
            (self.hardware, "Hardware"),
            (self.measurements, "Measurements"),
            (self.network, "Network"),
            (self.sdks, "SDKs"),
            (self.changes, "Changes"),
            (self.audit, "Audit"),
        ):
            self.tabs.addTab(w, t)
        lay.addWidget(self.tabs)
        self.tabs.currentChanged.connect(self._refresh_current)
        self.overview.deleted.connect(self.deleted)
        for w in (self.overview, self.network, self.sdks):
            w.changed.connect(self.changed)
        self.hardware.open_measurement.connect(self._open_measurement)
        self._refresh_current(0)

    def _refresh_current(self, _i: int) -> None:
        w = self.tabs.currentWidget()
        if hasattr(w, "refresh"):
            w.refresh()

    def refresh(self) -> None:
        self._refresh_current(self.tabs.currentIndex())

    def update_live(self, state: AgentState, events: list[dict[str, Any]]) -> None:
        self.agent.update_live(state.value, events)

    def _open_measurement(self, name: str) -> None:
        self.tabs.setCurrentWidget(self.measurements)
        self.measurements.refresh(select=name)


__all__ = ["RECREATE_NOTE", "SandboxView", "state_badge"]
