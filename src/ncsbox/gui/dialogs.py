"""Global dialogs: create, export, recreate, settings, SDK library, image builder, doctor, reconcile."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncsbox.core.container import CreateRequest, DeviceRequest, Sandbox
from ncsbox.core.credentials import CredentialKind
from ncsbox.core.export import ExportOptions, export_container, measurements_raw_size
from ncsbox.core.image import ImageBuilder, find_host_jlink_deb
from ncsbox.core.launch import available_terminals, open_folder
from ncsbox.core.models import (
    MODEL_CHOICES,
    SLUG_RE,
    AgentSettings,
    AppSource,
    ContainerMeta,
    DeviceType,
    McpServer,
    NetworkMode,
    PermissionMode,
    PromptDelivery,
    Resources,
    SandboxMode,
    SdkMode,
)
from ncsbox.core.network import validate_domains
from ncsbox.core.paths import root_pointer
from ncsbox.core.render import export_transcripts
from ncsbox.core.sdk import DetectedSdk, read_toolchains
from ncsbox.core.templates import list_tasks
from ncsbox.core.usb import HostDevice
from ncsbox.core.util import NcsboxError, atomic_write_text

from .common import ProgressDialog, confirm, label, mono, op, ops, reads, run, run_with_progress, show_error
from .hardware import PpkConfigEditor
from .tabs import RECREATE_NOTE


def _buttons(dlg: QDialog, ok: str = "OK", on_ok: Callable[[], None] | None = None) -> QDialogButtonBox:
    bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    bb.button(QDialogButtonBox.StandardButton.Ok).setText(ok)
    bb.accepted.connect(on_ok or dlg.accept)
    bb.rejected.connect(dlg.reject)
    return bb


def _gb(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e8 else f"{size / 1e6:.1f} MB"


# ------------------------------------------------------------------------------------------------ create


class CreateDialog(QDialog):
    def __init__(self, sb: Sandbox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("New sandbox")
        self.resize(820, 860)
        outer = QVBoxLayout(self)

        # --- mode
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("<b>Mode</b>"))
        self.r_devzone = QRadioButton("DevZone ticket (reproduce and analyze a customer issue)")
        self.r_analysis = QRadioButton("App analysis (import an application)")
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.r_devzone)
        self.mode_group.addButton(self.r_analysis)
        mode_row.addWidget(self.r_devzone)
        mode_row.addWidget(self.r_analysis)
        mode_row.addStretch()
        outer.addLayout(mode_row)
        self.tabs = tabs = QTabWidget()
        outer.addWidget(tabs)

        # --- ticket
        tk = QWidget()
        tf = QFormLayout(tk)
        self.ticket_title = QLineEdit()
        self.ticket_title.setPlaceholderText("Ticket title (optional)")
        tf.addRow("Title", self.ticket_title)
        self.ticket_url = QLineEdit()
        self.ticket_url.setPlaceholderText("https://devzone.nordicsemi.com/… (optional; also fills in the name)")
        self.ticket_url.textChanged.connect(self._name_from_url)
        tf.addRow("URL", self.ticket_url)
        self.ticket_text = QPlainTextEdit()
        self.ticket_text.setPlaceholderText("Paste the ticket here: the question and the relevant replies.")
        self.ticket_text.setMinimumHeight(260)
        tf.addRow("Ticket", self.ticket_text)
        att = QWidget()
        al = QVBoxLayout(att)
        al.setContentsMargins(0, 0, 0, 0)
        self.attach_list = QListWidget()
        self.attach_list.setFixedHeight(110)
        al.addWidget(self.attach_list)
        ar = QHBoxLayout()
        for text, fn in (
            ("Add files…", self._add_files),
            ("Add folder…", self._add_folder),
            ("Remove", self._remove_attachment),
        ):
            bt = QPushButton(text)
            bt.clicked.connect(fn)
            ar.addWidget(bt)
        ar.addStretch()
        al.addLayout(ar)
        tf.addRow("Attachments", att)
        tf.addRow(
            label(
                "Attachments are copied as-is into /workspace/Ticket (read-only for the agent; archives are "
                "not unpacked). The ticket is sent to the Claude API like everything the agent reads, and "
                "the agent is told not to put customer details into web searches or MCP queries.",
                muted=True,
            )
        )
        tabs.addTab(tk, "Ticket")

        # --- general
        g = QWidget()
        f = QFormLayout(g)
        self.name = QLineEdit()
        self.name.setPlaceholderText("lowercase-slug (e.g. the ticket number)")
        f.addRow("Name", self.name)
        self.desc = QLineEdit()
        f.addRow("Description", self.desc)
        self.tags = QLineEdit()
        self.tags.setPlaceholderText("comma,separated")
        f.addRow("Tags", self.tags)
        self.src_box = src_box = QGroupBox("Application source")
        sl = QVBoxLayout(src_box)
        self.src_group = QButtonGroup(self)
        self.r_folder, self.r_git, self.r_empty = QRadioButton("Folder"), QRadioButton("Git URL"), QRadioButton("Empty")
        self.r_folder.setChecked(True)
        for i, r in enumerate((self.r_folder, self.r_git, self.r_empty)):
            self.src_group.addButton(r, i)
        fr = QHBoxLayout()
        fr.addWidget(self.r_folder)
        self.folder = QLineEdit()
        fr.addWidget(self.folder, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        fr.addWidget(browse)
        sl.addLayout(fr)
        self.excludes = QLineEdit(", ".join(sb.cfg.app_exclude))
        self.include_git = QCheckBox("Copy the app's .git (keeps history)")
        self.include_git.setChecked(True)
        ex = QFormLayout()
        ex.addRow("Exclude", self.excludes)
        ex.addRow(self.include_git)
        sl.addLayout(ex)
        gr = QHBoxLayout()
        gr.addWidget(self.r_git)
        self.git_url = QLineEdit()
        self.git_url.setPlaceholderText("https://… (cloned on the host)")
        gr.addWidget(self.git_url, 1)
        sl.addLayout(gr)
        sl.addWidget(self.r_empty)
        f.addRow(src_box)
        self.devzone_app_note = label(
            "DevZone mode starts with an empty /workspace/app: the agent builds its own minimal reproduction there.",
            muted=True,
        )
        f.addRow(self.devzone_app_note)
        tabs.addTab(g, "General")

        # --- SDK
        s = QWidget()
        sf = QVBoxLayout(s)
        sf.addWidget(QLabel("NCS versions to mount (check one or more):"))
        self.versions = QListWidget()
        idx = sb.library.index()
        for v, info in sorted(idx.versions.items(), reverse=True):
            it = QListWidgetItem(f"{v}   (toolchain {info.toolchain_id})")
            it.setData(Qt.ItemDataRole.UserRole, v)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.versions.addItem(it)
        if not idx.versions:
            sf.addWidget(
                label("The SDK library is empty. Import an NCS version first (toolbar → SDK library).", muted=True)
            )
        sf.addWidget(self.versions)
        af = QFormLayout()
        self.active = QComboBox()
        af.addRow("Active version", self.active)
        self.sdk_rw = QCheckBox("Writable SDK copy (copies ~5 GB per version into the sandbox; slow)")
        af.addRow(self.sdk_rw)
        sf.addLayout(af)
        self.versions.itemChanged.connect(self._sync_active)
        tabs.addTab(s, "SDK")

        # --- network
        n = QWidget()
        nf = QFormLayout(n)
        self.net = QComboBox()
        for m in NetworkMode:
            self.net.addItem(m.value, m.value)
        nf.addRow("Network mode", self.net)
        self.allow = QPlainTextEdit()
        self.allow.setFixedHeight(120)
        nf.addRow("Allow-list (restricted)", self.allow)
        nf.addRow(
            label(
                "All modes go through the sandbox proxy and are logged. full = any public internet host. "
                "Your LAN, this computer and other containers are never reachable. MCP server hosts are "
                "always allowed.",
                muted=True,
            )
        )
        self.net.currentIndexChanged.connect(lambda _: self.allow.setEnabled(self.net.currentData() == "restricted"))
        tabs.addTab(n, "Network")

        # --- hardware
        h = QWidget()
        hl = QVBoxLayout(h)
        hl.addWidget(QLabel("Devices to attach at start (only free devices are listed):"))
        self.devs = QListWidget()
        hl.addWidget(self.devs)
        self.ppk_scroll = QScrollArea()
        self.ppk_scroll.setWidgetResizable(True)
        self.ppk_holder = QWidget()
        self.ppk_layout = QVBoxLayout(self.ppk_holder)
        self.ppk_layout.addStretch()
        self.ppk_scroll.setWidget(self.ppk_holder)
        hl.addWidget(self.ppk_scroll, 1)
        self.ppk_editors: dict[str, PpkConfigEditor] = {}
        self.devs.itemChanged.connect(self._sync_ppk)
        tabs.addTab(h, "Hardware")
        self._scan: list[HostDevice] = []
        run(sb.usb.scan, self._fill_devices, pool=reads(), parent=self)

        # --- MCP
        mc = QWidget()
        ml = QVBoxLayout(mc)
        ml.addWidget(QLabel("MCP servers for the agent (edit the library in Settings):"))
        self.mcp = QListWidget()
        for srv in sb.cfg.mcp_servers:
            it = QListWidgetItem(f"{srv.name} — {srv.description}\n      {srv.url}")
            it.setData(Qt.ItemDataRole.UserRole, srv.name)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.mcp.addItem(it)
        ml.addWidget(self.mcp, 1)
        ml.addWidget(
            label(
                "These servers need a one-time browser login per sandbox: after creating it, use "
                "Overview → MCP servers → Log in.",
                muted=True,
            )
        )
        tabs.addTab(mc, "MCP")

        # --- agent
        a = QWidget()
        af2 = QFormLayout(a)
        self.model = QComboBox()
        for mid, title in MODEL_CHOICES.items():
            self.model.addItem(f"{title}  ({mid})", mid)
        if self.model.findData(sb.cfg.default_model) < 0:
            self.model.addItem(sb.cfg.default_model, sb.cfg.default_model)
        self.model.setCurrentIndex(self.model.findData(sb.cfg.default_model))
        af2.addRow("Model", self.model)
        self.thinking = QCheckBox("Thinking (summaries recorded in the transcript)")
        self.thinking.setChecked(True)
        af2.addRow(self.thinking)
        self.perm = QComboBox()
        self.perm.addItem("bypass (--dangerously-skip-permissions, sandboxed)", PermissionMode.BYPASS.value)
        self.perm.addItem("default (agent asks before tools)", PermissionMode.DEFAULT.value)
        af2.addRow("Permissions", self.perm)
        self.task = QComboBox()
        self.task.addItem("(free text below)", None)
        for t in list_tasks(sb.data):
            self.task.addItem(t.title, t)
        af2.addRow("Initial task", self.task)
        self.task_vars = QLineEdit()
        self.task_vars.setPlaceholderText("template variables: key=value, key2=value2")
        af2.addRow("", self.task_vars)
        self.prompt = QPlainTextEdit()
        self.prompt.setFixedHeight(110)
        af2.addRow("Free-text task", self.prompt)
        self.start_now = QCheckBox("Start the agent immediately")
        self.start_now.setToolTip(
            "With MCP servers selected, the MCP login opens right after creation and the agent starts "
            'once every server is logged in (or when you click "Start without MCP").'
        )
        af2.addRow(self.start_now)
        self.destructive = QCheckBox("Allow destructive hardware operations (recover/erase, UICR/APPROTECT)")
        af2.addRow(self.destructive)
        res = sb.cfg.default_resources
        self.cpus = QDoubleSpinBox()
        self.cpus.setRange(0.5, os.cpu_count() or 64)
        self.cpus.setValue(res.cpus)
        self.mem = QDoubleSpinBox()
        self.mem.setRange(1, 512)
        self.mem.setValue(res.memory_gb)
        self.mem.setSuffix(" GB")
        rr = QHBoxLayout()
        rr.addWidget(QLabel("CPUs"))
        rr.addWidget(self.cpus)
        rr.addWidget(QLabel("Memory"))
        rr.addWidget(self.mem)
        rr.addStretch()
        af2.addRow("Resources", rr)
        self.cost_warn = QDoubleSpinBox()
        self.cost_warn.setRange(0, 10_000)
        self.cost_warn.setPrefix("$ ")
        self.cost_warn.setSpecialValueText("off")
        self.turn_warn = QSpinBox()
        self.turn_warn.setRange(0, 10_000)
        self.turn_warn.setSpecialValueText("off")
        wr = QHBoxLayout()
        wr.addWidget(QLabel("Cost"))
        wr.addWidget(self.cost_warn)
        wr.addWidget(QLabel("Prompts"))
        wr.addWidget(self.turn_warn)
        wr.addStretch()
        af2.addRow("Warn at", wr)
        self.env = QPlainTextEdit()
        self.env.setPlaceholderText("KEY=value, one per line")
        self.env.setFixedHeight(70)
        af2.addRow("Extra env", self.env)
        tabs.addTab(a, "Agent")
        outer.addWidget(_buttons(self, "Create", self._create))

        self.r_devzone.toggled.connect(lambda on: self._apply_mode(SandboxMode.DEVZONE if on else SandboxMode.ANALYSIS))
        start_mode = sb.cfg.default_mode
        (self.r_devzone if start_mode is SandboxMode.DEVZONE else self.r_analysis).setChecked(True)
        self._apply_mode(start_mode)
        if self.versions.count():  # newest library version preselected
            self.versions.item(0).setCheckState(Qt.CheckState.Checked)

    # ---- mode defaults
    @property
    def mode(self) -> SandboxMode:
        return SandboxMode.DEVZONE if self.r_devzone.isChecked() else SandboxMode.ANALYSIS

    def _apply_mode(self, mode: SandboxMode) -> None:
        dz = mode is SandboxMode.DEVZONE
        cfg = self.sb.cfg
        self.tabs.setTabVisible(0, dz)
        self.tabs.setCurrentIndex(0 if dz else 1)
        self.src_box.setVisible(not dz)
        self.devzone_app_note.setVisible(dz)
        net = NetworkMode.RESTRICTED if dz else cfg.default_network_mode
        self.net.setCurrentIndex(self.net.findData(net.value))
        self.allow.setPlainText("\n".join(cfg.devzone_allow_list if dz else cfg.default_allow_list))
        self.allow.setEnabled(self.net.currentData() == "restricted")
        wanted = set(cfg.devzone_mcp) if dz else set()
        for i in range(self.mcp.count()):
            it = self.mcp.item(i)
            it.setCheckState(
                Qt.CheckState.Checked if it.data(Qt.ItemDataRole.UserRole) in wanted else Qt.CheckState.Unchecked
            )
        ti = next(
            (
                i
                for i in range(self.task.count())
                if getattr(self.task.itemData(i), "name", "") == ("devzone-ticket" if dz else "")
            ),
            0,
        )
        self.task.setCurrentIndex(ti)
        self.start_now.setChecked(dz)

    def _name_from_url(self, url: str) -> None:
        m = re.search(r"/(\d{4,})(?:/|$)", url)
        if m and not self.name.text().strip():
            self.name.setText(m.group(1))

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Ticket attachments", str(Path.home() / "Downloads"))
        for fpath in files:
            self.attach_list.addItem(fpath)

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Ticket attachment folder", str(Path.home() / "Downloads"))
        if d:
            self.attach_list.addItem(d)

    def _remove_attachment(self) -> None:
        for it in self.attach_list.selectedItems():
            self.attach_list.takeItem(self.attach_list.row(it))

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Application folder", str(Path.home()))
        if d:
            self.folder.setText(d)
            if not self.name.text():
                self.name.setText(re.sub(r"[^a-z0-9-]+", "-", Path(d).name.lower()).strip("-")[:42])

    def _sync_active(self, _: Any = None) -> None:
        cur = self.active.currentText()
        self.active.clear()
        for i in range(self.versions.count()):
            it = self.versions.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                self.active.addItem(it.data(Qt.ItemDataRole.UserRole))
        if (j := self.active.findText(cur)) >= 0:
            self.active.setCurrentIndex(j)

    def _fill_devices(self, scan: list[HostDevice]) -> None:
        self._scan = scan
        for d in scan:
            if d.type is None or d.owner:
                continue
            it = QListWidgetItem(
                f"{d.type.value.upper():<6} {d.info.serial}  {d.info.product}  "
                f"({' '.join(t.name for t in d.info.ttys)})"
            )
            it.setData(Qt.ItemDataRole.UserRole, d.info.serial)
            it.setData(Qt.ItemDataRole.UserRole + 1, d.type.value)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.devs.addItem(it)

    def _checked_devices(self) -> list[tuple[str, str]]:
        out = []
        for i in range(self.devs.count()):
            it = self.devs.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                out.append((it.data(Qt.ItemDataRole.UserRole), it.data(Qt.ItemDataRole.UserRole + 1)))
        return out

    def _sync_ppk(self, _: Any = None) -> None:
        checked = self._checked_devices()
        dks = [s for s, t in checked if t == DeviceType.DK.value]
        want = {s for s, t in checked if t == DeviceType.PPK2.value}
        for s in list(self.ppk_editors):
            if s not in want:
                self.ppk_editors.pop(s).parentWidget().deleteLater()
        for s in want - set(self.ppk_editors):
            box = QGroupBox(f"PPK2 {s} — policy and measurement setup")
            bl = QVBoxLayout(box)
            ed = PpkConfigEditor(dks)
            bl.addWidget(ed)
            self.ppk_layout.insertWidget(self.ppk_layout.count() - 1, box)
            self.ppk_editors[s] = ed

    def _checked_mcp(self) -> list[str]:
        return [
            self.mcp.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.mcp.count())
            if self.mcp.item(i).checkState() == Qt.CheckState.Checked
        ]

    def _request(self) -> CreateRequest:
        name = self.name.text().strip()
        if not SLUG_RE.match(name):
            raise NcsboxError("Name must be a lowercase slug (a-z, 0-9, '-')")
        dz = self.mode is SandboxMode.DEVZONE
        if dz:
            if not self.ticket_text.toPlainText().strip():
                raise NcsboxError("Paste the DevZone ticket (Ticket tab)")
            src = AppSource(kind="empty")
        elif self.r_folder.isChecked():
            if not self.folder.text().strip():
                raise NcsboxError("Choose the application folder (or select Empty)")
            src = AppSource(
                kind="folder",
                path=Path(self.folder.text()).expanduser(),
                excludes=[x.strip() for x in self.excludes.text().split(",") if x.strip()],
                include_git=self.include_git.isChecked(),
            )
        elif self.r_git.isChecked():
            src = AppSource(kind="git", url=self.git_url.text().strip())
        else:
            src = AppSource(kind="empty")
        versions = [self.active.itemText(i) for i in range(self.active.count())]
        if not versions:
            raise NcsboxError("Select at least one NCS version (SDK tab)")
        t = self.task.currentData()
        if t is not None:
            vals = dict(kv.split("=", 1) for kv in re.split(r"\s*,\s*", self.task_vars.text().strip()) if "=" in kv)
            initial: str | None = t.render(vals)
        else:
            initial = self.prompt.toPlainText().strip() or None
        devices = []
        for serial, typ in self._checked_devices():
            ppk = self.ppk_editors[serial].value() if typ == DeviceType.PPK2.value else None
            devices.append(DeviceRequest(serial, ppk))
        env = dict(line.split("=", 1) for line in self.env.toPlainText().splitlines() if "=" in line)
        return CreateRequest(
            name=name,
            app_source=src,
            sdk_versions=versions,
            sdk_active=self.active.currentText(),
            description=self.desc.text().strip() or (self.ticket_title.text().strip() if dz else ""),
            tags=[x.strip() for x in self.tags.text().split(",") if x.strip()],
            sdk_mode=SdkMode.WRITABLE_COPY if self.sdk_rw.isChecked() else SdkMode.READ_ONLY,
            network_mode=NetworkMode(self.net.currentData()),
            allow_list=[x.strip() for x in self.allow.toPlainText().splitlines() if x.strip()],
            resources=Resources(
                cpus=self.cpus.value(), memory_gb=self.mem.value(), pids=self.sb.cfg.default_resources.pids
            ),
            agent=AgentSettings(
                model=self.model.currentData() or self.sb.cfg.default_model,
                thinking=self.thinking.isChecked(),
                permission_mode=PermissionMode(self.perm.currentData()),
                initial_task=initial,
                start_immediately=self.start_now.isChecked(),
                allow_destructive_hw=self.destructive.isChecked(),
                cost_warning_usd=self.cost_warn.value() or None,
                turns_warning=self.turn_warn.value() or None,
            ),
            devices=devices,
            extra_env={k.strip(): v.strip() for k, v in env.items()},
            initial_prompt=initial,
            mode=self.mode,
            ticket_text=self.ticket_text.toPlainText() if dz else None,
            ticket_title=self.ticket_title.text(),
            ticket_url=self.ticket_url.text(),
            ticket_files=[Path(self.attach_list.item(i).text()) for i in range(self.attach_list.count())] if dz else [],
            mcp=self._checked_mcp(),
        )

    def _create(self) -> None:
        try:
            req = self._request()
        except Exception as e:
            show_error(self, e)
            return
        if req.sdk_mode is SdkMode.WRITABLE_COPY and not confirm(
            self,
            "Writable SDK copy",
            f"Copy {len(req.sdk_versions)} NCS version(s) into the sandbox? This "
            "takes several GB and minutes per version.",
            "Copy",
        ):
            return
        if req.network_mode is NetworkMode.FULL and not confirm(
            self,
            "Full network",
            "In full mode the agent can reach any public internet host (your LAN stays blocked). Continue?",
            "Create",
        ):
            return
        self.created: str | None = None
        self.created_mcp = bool(req.mcp)
        dlg = run_with_progress(
            self,
            f"Creating {req.name}",
            lambda p, c: self.sb.create(req, p, c),
            lambda meta: (setattr(self, "created", meta.name), self.accept()),
        )
        dlg.setWindowModality(Qt.WindowModality.WindowModal)


# ------------------------------------------------------------------------------------------------ export


class ExportDialog(QDialog):
    def __init__(self, parent: QWidget | None, sb: Sandbox, name: str, before_delete: bool = False) -> None:
        super().__init__(parent)
        self.sb, self.name, self.before_delete = sb, name, before_delete
        self.setWindowTitle(f"Export {name}" + (" before deleting" if before_delete else ""))
        lay = QVBoxLayout(self)
        cdir = sb.cdir(name)
        raw = measurements_raw_size(cdir)
        self.c = {
            "reports": QCheckBox("Reports (Markdown)"),
            "reports_pdf": QCheckBox("…also as PDF (pandoc)"),
            "patch": QCheckBox("Modifications as patches (baseline..agent/work + uncommitted)"),
            "source": QCheckBox("Full source (tar.gz of workspace/app without build dirs)"),
            "transcript": QCheckBox("Transcript (Markdown + self-contained HTML)"),
            "transcript_full_outputs": QCheckBox("…with full (untruncated) tool outputs"),
            "raw_logs": QCheckBox("Raw transcript JSONL + events.jsonl + audit.log (zip)"),
            "meta": QCheckBox("meta.json"),
            "measurements": QCheckBox("Measurements (summaries + plots)"),
            "measurements_raw": QCheckBox(f"…include raw.npz ({_gb(raw)})"),
        }
        defaults = ExportOptions()
        for k, cb in self.c.items():
            cb.setChecked(bool(getattr(defaults, k)))
            if k in ("reports_pdf", "transcript_full_outputs", "measurements_raw"):
                cb.setContentsMargins(20, 0, 0, 0)
                cb.setStyleSheet("margin-left: 20px")
            lay.addWidget(cb)
        self.c["measurements_raw"].setEnabled(raw > 0)
        dr = QHBoxLayout()
        self.dest = QLineEdit(str(sb.cfg.export_dir or sb.data.exports))
        dr.addWidget(QLabel("Destination"))
        dr.addWidget(self.dest, 1)
        b = QPushButton("…")
        b.clicked.connect(
            lambda: self.dest.setText(
                QFileDialog.getExistingDirectory(self, "Export to", self.dest.text()) or self.dest.text()
            )
        )
        dr.addWidget(b)
        lay.addLayout(dr)
        bb = _buttons(self, "Export" + (" and continue" if before_delete else ""), self._export)
        if before_delete:
            skip = QPushButton("Delete without exporting…")
            skip.clicked.connect(self._skip)
            bb.addButton(skip, QDialogButtonBox.ButtonRole.DestructiveRole)
        lay.addWidget(bb)

    def _skip(self) -> None:
        if confirm(
            self,
            "Skip export",
            "Delete without exporting? Reports, changes and the transcript will be lost.",
            "Skip export",
            danger=True,
        ):
            self.accept()

    def _export(self) -> None:
        opts = ExportOptions(**{k: cb.isChecked() for k, cb in self.c.items()}, destination=Path(self.dest.text()))

        def work(p: Any, c: Any) -> Any:
            res = export_container(self.sb.cdir(self.name), opts, self.sb.data.exports, export_transcripts, p)
            self.sb.audit(self.name).write("exported", path=str(res.path), files=len(res.files), skipped=res.skipped)
            return res

        def done(res: Any) -> None:
            msg = f"Exported {len(res.files)} files to {res.path}"
            if res.skipped:
                msg += "\n\nSkipped:\n" + "\n".join(res.skipped)
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(QMessageBox.Icon.Information, "Export finished", msg, parent=self)
            openb = box.addButton("Open folder", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Ok)
            box.exec()
            if box.clickedButton() is openb:
                open_folder(res.path)
            self.accept()

        run_with_progress(self, "Exporting", work, done, cancellable=False)


# ------------------------------------------------------------------------------------------------ recreate


class RecreateDialog(QDialog):
    def __init__(self, parent: QWidget | None, sb: Sandbox, name: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Recreate {name}")
        meta = sb.load(name)
        lay = QVBoxLayout(self)
        lay.addWidget(label(RECREATE_NOTE + " Device nodes are re-created; files in the sandbox folder are kept."))
        f = QFormLayout()
        self.image = QComboBox()
        self.image.addItem(f"keep {meta.image_tag}", meta.image_tag)
        if sb.cfg.image_tag and sb.cfg.image_tag != meta.image_tag:
            self.image.addItem(f"update to {sb.cfg.image_tag}", sb.cfg.image_tag)
        f.addRow("Image", self.image)
        self.cpus = QDoubleSpinBox()
        self.cpus.setRange(0.5, os.cpu_count() or 64)
        self.cpus.setValue(meta.resources.cpus)
        self.mem = QDoubleSpinBox()
        self.mem.setRange(1, 512)
        self.mem.setValue(meta.resources.memory_gb)
        self.mem.setSuffix(" GB")
        f.addRow("CPUs", self.cpus)
        f.addRow("Memory", self.mem)
        lay.addLayout(f)
        lay.addWidget(_buttons(self, "Recreate", self._ok))
        self.edit: Callable[[ContainerMeta], ContainerMeta] | None = None

    def _ok(self) -> None:
        image, cpus, mem = self.image.currentData(), self.cpus.value(), self.mem.value()

        def edit(m: ContainerMeta) -> ContainerMeta:
            m.image_tag = image
            m.resources = m.resources.model_copy(update={"cpus": cpus, "memory_gb": mem})
            return m

        self.edit = edit
        self.accept()


# ------------------------------------------------------------------------------------------------ settings


class SettingsDialog(QDialog):
    def __init__(self, sb: Sandbox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("Settings")
        self.resize(700, 820)
        cfg = sb.cfg
        lay = QVBoxLayout(self)
        f = QFormLayout()
        self.root = QLineEdit(str(sb.data.root))
        f.addRow("Data root", self.root)
        f.addRow(label("Changing the data root takes effect after restarting ncsbox.", muted=True))
        self.model = QComboBox()
        for mid, title in MODEL_CHOICES.items():
            self.model.addItem(f"{title}  ({mid})", mid)
        if self.model.findData(cfg.default_model) < 0:
            self.model.addItem(cfg.default_model, cfg.default_model)
        self.model.setCurrentIndex(self.model.findData(cfg.default_model))
        f.addRow("Default model", self.model)
        self.default_mode = QComboBox()
        self.default_mode.addItem("DevZone ticket", SandboxMode.DEVZONE.value)
        self.default_mode.addItem("App analysis", SandboxMode.ANALYSIS.value)
        self.default_mode.setCurrentIndex(self.default_mode.findData(cfg.default_mode.value))
        f.addRow("New sandbox mode", self.default_mode)
        self.net = QComboBox()
        for m in NetworkMode:
            self.net.addItem(m.value, m.value)
        self.net.setCurrentIndex(self.net.findData(cfg.default_network_mode.value))
        f.addRow("Default network mode", self.net)
        self.allow = QPlainTextEdit("\n".join(cfg.default_allow_list))
        self.allow.setFixedHeight(80)
        f.addRow("Default allow-list", self.allow)
        self.dz_allow = QPlainTextEdit("\n".join(cfg.devzone_allow_list))
        self.dz_allow.setFixedHeight(80)
        f.addRow("DevZone allow-list", self.dz_allow)
        self.cpus = QDoubleSpinBox()
        self.cpus.setRange(0.5, os.cpu_count() or 64)
        self.cpus.setValue(cfg.default_resources.cpus)
        self.mem = QDoubleSpinBox()
        self.mem.setRange(1, 512)
        self.mem.setValue(cfg.default_resources.memory_gb)
        self.mem.setSuffix(" GB")
        rr = QHBoxLayout()
        rr.addWidget(self.cpus)
        rr.addWidget(QLabel("CPUs"))
        rr.addWidget(self.mem)
        rr.addStretch()
        f.addRow("Default resources", rr)
        self.term = QComboBox()
        for t in available_terminals() or [cfg.terminal]:
            self.term.addItem(t)
        self.term.setCurrentText(cfg.terminal)
        f.addRow("Terminal emulator", self.term)
        self.delivery = QComboBox()
        self.delivery.addItem("queue until the turn ends", PromptDelivery.QUEUE.value)
        self.delivery.addItem("interrupt", PromptDelivery.INTERRUPT.value)
        self.delivery.setCurrentIndex(self.delivery.findData(cfg.prompt_delivery.value))
        f.addRow("Prompt while busy", self.delivery)
        self.notify = QCheckBox("Notify when an agent finishes, needs input or fails")
        self.notify.setChecked(cfg.notifications)
        f.addRow("Notifications", self.notify)
        jr = QHBoxLayout()
        self.jlink = QLineEdit(str(cfg.jlink_deb or ""))
        jr.addWidget(self.jlink, 1)
        jb = QPushButton("…")
        jb.clicked.connect(
            lambda: self.jlink.setText(
                QFileDialog.getOpenFileName(
                    self, "SEGGER J-Link .deb", str(Path.home() / "Downloads"), "Debian package (*.deb)"
                )[0]
                or self.jlink.text()
            )
        )
        jr.addWidget(jb)
        hb = QPushButton("Match host")
        hb.setToolTip("Use the .deb in ~/Downloads matching /opt/SEGGER/JLink")
        hb.clicked.connect(lambda: self.jlink.setText(str(next(iter(find_host_jlink_deb()), self.jlink.text()))))
        jr.addWidget(hb)
        f.addRow("J-Link .deb", jr)
        self.claude = QLineEdit(cfg.claude_version)
        f.addRow("Claude Code version", self.claude)
        f.addRow(label("“stable”, “latest” or an exact version; applies at the next image build.", muted=True))
        tb = QPushButton("Open templates folder")
        tb.clicked.connect(lambda: open_folder(sb.data.templates))
        f.addRow("Templates", tb)
        lay.addLayout(f)
        cred = QGroupBox("Claude credentials (system keyring)")
        cl = QFormLayout(cred)
        self.cred_status = label("", muted=True)
        cl.addRow(self.cred_status)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("paste the output of `claude setup-token`")
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("sk-ant-api…")
        cl.addRow("OAuth token", self.token)
        cl.addRow("API key", self.key)
        cl.addRow(
            label(
                "Leave empty to keep what is stored. Credentials are passed to the agent at launch and never "
                "written to the sandbox folder.",
                muted=True,
            )
        )
        lay.addWidget(cred)
        mcp_box = QGroupBox("MCP server library (remote HTTP servers)")
        ml = QVBoxLayout(mcp_box)
        self.mcp_tree = QTreeWidget()
        self.mcp_tree.setHeaderLabels(["name", "URL", "extra hosts", "DevZone default", "description"])
        self.mcp_tree.setRootIsDecorated(False)
        self.mcp_tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.mcp_tree.setFixedHeight(120)
        for srv in cfg.mcp_servers:
            self._mcp_row(srv.name, srv.url, ", ".join(srv.hosts), srv.name in cfg.devzone_mcp, srv.description)
        ml.addWidget(self.mcp_tree)
        mr = QHBoxLayout()
        add = QPushButton("Add")
        add.clicked.connect(lambda: self._mcp_row("new-server", "https://", "", False, "", edit=True))
        rem = QPushButton("Remove")
        rem.clicked.connect(
            lambda: [
                self.mcp_tree.takeTopLevelItem(self.mcp_tree.indexOfTopLevelItem(i))
                for i in self.mcp_tree.selectedItems()
            ]
        )
        reset = QPushButton("Restore Nordic defaults")
        reset.clicked.connect(self._mcp_defaults)
        for b in (add, rem, reset):
            mr.addWidget(b)
        mr.addStretch()
        ml.addLayout(mr)
        ml.addWidget(
            label(
                "Double-click a cell to edit. Extra hosts: OAuth/token hosts the server needs besides its "
                "own (they are allowed through the proxy in every mode).",
                muted=True,
            )
        )
        lay.addWidget(mcp_box)
        lay.addWidget(_buttons(self, "Save", self._save))
        run(
            sb.creds.configured,
            lambda ks: self.cred_status.setText("Stored: " + (", ".join(k.value for k in ks) or "nothing")),
            pool=reads(),
            parent=self,
        )

    def _mcp_row(self, name: str, url: str, hosts: str, dz: bool, desc: str, edit: bool = False) -> None:
        it = QTreeWidgetItem([name, url, hosts, "", desc])
        it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsUserCheckable)
        it.setCheckState(3, Qt.CheckState.Checked if dz else Qt.CheckState.Unchecked)
        self.mcp_tree.addTopLevelItem(it)
        if edit:
            self.mcp_tree.editItem(it, 0)

    def _mcp_defaults(self) -> None:
        from ncsbox.core.models import default_mcp_servers

        have = {self.mcp_tree.topLevelItem(i).text(0) for i in range(self.mcp_tree.topLevelItemCount())}
        for m in default_mcp_servers():
            if m.name not in have:
                self._mcp_row(m.name, m.url, ", ".join(m.hosts), True, m.description)

    def _save(self) -> None:
        cfg = self.sb.cfg
        try:
            cfg.default_model = self.model.currentData() or cfg.default_model
            cfg.default_mode = SandboxMode(self.default_mode.currentData())
            cfg.devzone_allow_list = validate_domains(self.dz_allow.toPlainText().splitlines())
            servers, dz = [], []
            for i in range(self.mcp_tree.topLevelItemCount()):
                it = self.mcp_tree.topLevelItem(i)
                if it is None:
                    continue
                hosts = validate_domains([h for h in it.text(2).replace(",", " ").split() if h])
                servers.append(
                    McpServer(
                        name=it.text(0).strip(), url=it.text(1).strip(), hosts=hosts, description=it.text(4).strip()
                    )
                )
                if it.checkState(3) == Qt.CheckState.Checked:
                    dz.append(it.text(0).strip())
            cfg.mcp_servers = servers
            cfg.devzone_mcp = dz
            cfg.default_network_mode = NetworkMode(self.net.currentData())
            cfg.default_allow_list = [x.strip() for x in self.allow.toPlainText().splitlines() if x.strip()]
            cfg.default_resources = cfg.default_resources.model_copy(
                update={"cpus": self.cpus.value(), "memory_gb": self.mem.value()}
            )
            cfg.terminal = self.term.currentText()
            cfg.prompt_delivery = PromptDelivery(self.delivery.currentData())
            cfg.notifications = self.notify.isChecked()
            cfg.jlink_deb = Path(self.jlink.text()).expanduser() if self.jlink.text().strip() else None
            cfg.claude_version = self.claude.text().strip() or "stable"
            self.sb.save_config()
            if self.token.text().strip():
                self.sb.creds.set(CredentialKind.OAUTH_TOKEN, self.token.text())
            if self.key.text().strip():
                self.sb.creds.set(CredentialKind.API_KEY, self.key.text())
            new_root = Path(self.root.text()).expanduser()
            if new_root != self.sb.data.root:
                atomic_write_text(root_pointer(), str(new_root) + "\n")
        except Exception as e:
            show_error(self, e)
            return
        self.accept()


# ------------------------------------------------------------------------------------------------ SDK library


class SdkLibraryDialog(QDialog):
    def __init__(self, sb: Sandbox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("SDK library")
        self.resize(900, 640)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(f"<b>Library</b> ({sb.data.sdks})"))
        self.lib = QTreeWidget()
        self.lib.setHeaderLabels(["version", "toolchain", "size", "imported", "source", "used by"])
        self.lib.setRootIsDecorated(False)
        self.lib.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.lib, 1)
        r = QHBoxLayout()
        self.del_btn = QPushButton("Delete selected (unused only)")
        self.del_btn.clicked.connect(self._delete)
        r.addWidget(self.del_btn)
        dl = QPushButton("Download new version…")
        dl.setToolTip("Download an NCS version + toolchain in a temporary container with internet access")
        dl.clicked.connect(self._download)
        r.addWidget(dl)
        r.addStretch()
        self.usage = label("", muted=True)
        r.addWidget(self.usage)
        lay.addLayout(r)
        lay.addWidget(QLabel("<b>Import from existing installs</b> (the source is only read, never modified)"))
        rr = QHBoxLayout()
        self.roots = QLineEdit(", ".join(str(p) for p in sb.cfg.ncs_scan_roots))
        rr.addWidget(QLabel("Scan roots"))
        rr.addWidget(self.roots, 1)
        scan = QPushButton("Scan")
        scan.clicked.connect(self._scan)
        rr.addWidget(scan)
        lay.addLayout(rr)
        self.found = QTreeWidget()
        self.found.setHeaderLabels(["import", "version", "nrf/VERSION", "toolchain", "match", "path"])
        self.found.setRootIsDecorated(False)
        self.found.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.found, 1)
        ib = QHBoxLayout()
        ib.addWidget(
            label("Guessed toolchains (yellow) must be confirmed: pick the right one in the combo box.", muted=True)
        )
        ib.addStretch()
        imp = QPushButton("Import selected")
        imp.clicked.connect(self._import)
        ib.addWidget(imp)
        lay.addLayout(ib)
        self._detected: list[DetectedSdk] = []
        self.refresh()

    def refresh(self) -> None:
        idx = self.sb.library.index()
        usage = self.sb.library.usage(self.sb.metas())
        self.lib.clear()
        total = 0
        for v in sorted(idx.versions.values(), key=lambda x: x.version, reverse=True):
            tc = idx.toolchains.get(v.toolchain_id)
            size = v.size_bytes + (tc.size_bytes if tc else 0)
            total += v.size_bytes
            it = QTreeWidgetItem(
                [
                    v.version,
                    v.toolchain_id,
                    _gb(size),
                    v.imported_at.strftime("%Y-%m-%d"),
                    str(v.source_path),
                    ", ".join(usage.get(v.version, [])) or "–",
                ]
            )
            it.setData(0, Qt.ItemDataRole.UserRole, v.version)
            self.lib.addTopLevelItem(it)
        total += sum(t.size_bytes for t in idx.toolchains.values())
        self.usage.setText(f"{len(idx.versions)} version(s), {len(idx.toolchains)} toolchain(s), {_gb(total)} on disk")

    def _delete(self) -> None:
        it = self.lib.currentItem()
        if not it:
            return
        v = it.data(0, Qt.ItemDataRole.UserRole)
        if confirm(
            self,
            "Delete SDK",
            f"Delete NCS {v} from the library (and its toolchain if nothing else uses it)?",
            "Delete",
            danger=True,
        ):
            op(self, lambda: self.sb.library.delete(v, self.sb.metas()), lambda _: self.refresh(), f"Deleting {v}…")

    def _download(self) -> None:
        from PySide6.QtWidgets import QInputDialog, QMessageBox

        from ncsbox.core.download import available_versions, download_ncs

        image = self.sb.cfg.image_tag
        if not image:
            show_error(self, NcsboxError("Build the agent image first (Images)"))
            return

        def choose(versions: list[str]) -> None:
            have = set(self.sb.library.index().versions)
            avail = [v for v in versions if v not in have]
            if not avail:
                show_error(self, NcsboxError("Every available version is already in the library"))
                return
            v, ok = QInputDialog.getItem(self, "Download NCS", "Version:", avail, 0, False)
            if not ok:
                return
            box = QMessageBox(
                QMessageBox.Icon.Question,
                "Download NCS",
                f"Download NCS {v} and its toolchain (about 6-10 GB)?\n\n"
                "Shallow clones are smaller and faster but have no git history.",
                parent=self,
            )
            full = box.addButton("Full history", QMessageBox.ButtonRole.AcceptRole)
            shallow = box.addButton("Shallow", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() not in (full, shallow):
                return
            is_shallow = box.clickedButton() is shallow
            run_with_progress(
                self,
                f"Downloading NCS {v}",
                lambda p, c: download_ncs(self.sb.library, self.sb.b, image, v, is_shallow, p, c),
                lambda _: self.refresh(),
            )

        self.usage.setText("Fetching the list of available versions…")
        run(lambda: available_versions(self.sb.b, image), choose, pool=reads(), parent=self)

    def _scan(self) -> None:
        roots = [Path(x.strip()).expanduser() for x in self.roots.text().split(",") if x.strip()]
        self.sb.cfg.ncs_scan_roots = roots
        self.sb.save_config()
        run(lambda: self.sb.library.scan(roots), self._fill, pool=reads(), parent=self)

    def _fill(self, found: list[DetectedSdk]) -> None:
        self._detected = found
        self.found.clear()
        for i, d in enumerate(found):
            it = QTreeWidgetItem(
                ["", d.name, d.nrf_version or "?", "", "exact" if d.toolchain_exact else "guess", str(d.path)]
            )
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(0, Qt.CheckState.Unchecked)
            if d.in_library:
                it.setText(0, "in library")
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable & ~Qt.ItemFlag.ItemIsEnabled)
            it.setData(0, Qt.ItemDataRole.UserRole, i)
            self.found.addTopLevelItem(it)
            combo = QComboBox()
            for t in read_toolchains(d.path.parent):
                combo.addItem(f"{t.id}  ({', '.join(t.ncs_versions)})", t.id)
            if d.toolchain:
                combo.setCurrentIndex(max(0, combo.findData(d.toolchain.id)))
            if not d.toolchain_exact:
                combo.setStyleSheet("background: #fef0c7; color: #000")
            self.found.setItemWidget(it, 3, combo)

    def _import(self) -> None:
        jobs = []
        for i in range(self.found.topLevelItemCount()):
            it = self.found.topLevelItem(i)
            if it is None or it.checkState(0) != Qt.CheckState.Checked:
                continue
            d = self._detected[it.data(0, Qt.ItemDataRole.UserRole)]
            combo = self.found.itemWidget(it, 3)
            tid = combo.currentData() if isinstance(combo, QComboBox) else None
            tc = next((t for t in read_toolchains(d.path.parent) if t.id == tid), None)
            if tc is None:
                show_error(self, NcsboxError(f"No toolchain selected for {d.name}"))
                return
            confirmed = d.toolchain_exact and d.toolchain is not None and d.toolchain.id == tid
            if not confirmed and not confirm(
                self,
                "Confirm toolchain",
                f"{d.name} is not listed in toolchains.json. Use toolchain {tid} "
                f"(made for {', '.join(tc.ncs_versions)})?",
                "Use it",
            ):
                return
            jobs.append((d, tc))
        if not jobs:
            return

        def work(p: Any, cancel: Any) -> int:
            for d, tc in jobs:
                self.sb.library.import_sdk(d, tc, True, p, cancel)
            return len(jobs)

        run_with_progress(self, "Importing NCS", work, lambda n: (self.refresh(), self._scan()))


# ------------------------------------------------------------------------------------------------ image builder


class ImageBuilderDialog(QDialog):
    def __init__(self, sb: Sandbox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("Image builder")
        self.resize(820, 560)
        lay = QVBoxLayout(self)
        f = QFormLayout()
        self.cur = label("")
        f.addRow("Current images", self.cur)
        f.addRow("J-Link .deb", label(str(sb.cfg.jlink_deb or "not set (Settings)")))
        f.addRow("Claude Code", label(sb.cfg.claude_version))
        f.addRow("Build context", label(str(sb.data.image)))
        lay.addLayout(f)
        r = QHBoxLayout()
        self.agent_btn = QPushButton("Rebuild agent image")
        self.proxy_btn = QPushButton("Rebuild proxy image")
        ctx = QPushButton("Open build context")
        ctx.clicked.connect(lambda: open_folder(sb.data.image))
        for b in (self.agent_btn, self.proxy_btn, ctx):
            r.addWidget(b)
        r.addStretch()
        lay.addLayout(r)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(mono())
        self.log.setMaximumBlockCount(20000)
        lay.addWidget(self.log, 1)
        lay.addWidget(
            label("Existing sandboxes keep their image; use Recreate to move one to the new image.", muted=True)
        )
        self.agent_btn.clicked.connect(lambda: self._build("agent"))
        self.proxy_btn.clicked.connect(lambda: self._build("proxy"))
        self._show()

    def _show(self) -> None:
        self.cur.setText(f"agent {self.sb.cfg.image_tag or '–'} · proxy {self.sb.cfg.proxy_image_tag or '–'}")

    def _build(self, which: str) -> None:
        b = ImageBuilder(self.sb.b, self.sb.data)
        for x in (self.agent_btn, self.proxy_btn):
            x.setEnabled(False)
        self.log.clear()

        def work(p: Any, cancel: Any) -> str:
            def line(s: str) -> None:
                if s.strip():
                    p(_LogLine(s))

            tag = b.build_agent(self.sb.cfg, line) if which == "agent" else b.build_proxy(line)
            if which == "agent":
                self.sb.cfg.image_tag = tag
            else:
                self.sb.cfg.proxy_image_tag = tag
            self.sb.save_config()
            return tag

        def progress(p: Any) -> None:
            if isinstance(p, _LogLine):
                self.log.appendPlainText(p.text)

        def done(tag: str) -> None:
            self.log.appendPlainText(f"\n✓ built {tag}")
            self._show()
            for x in (self.agent_btn, self.proxy_btn):
                x.setEnabled(True)

        def failed(e: BaseException, tb: str) -> None:
            for x in (self.agent_btn, self.proxy_btn):
                x.setEnabled(True)
            show_error(self, e, tb)

        run(work, done, failed, on_progress=progress, pool=ops(), parent=self)


class _LogLine:
    def __init__(self, text: str) -> None:
        self.text = text


# ------------------------------------------------------------------------------------------------ doctor / reconcile


class DoctorDialog(QDialog):
    def __init__(self, sb: Sandbox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("Doctor")
        self.resize(920, 520)
        lay = QVBoxLayout(self)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["", "area", "check", "result"])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.tree, 1)
        self.fix = QPlainTextEdit()
        self.fix.setReadOnly(True)
        self.fix.setFont(mono())
        self.fix.setFixedHeight(120)
        self.fix.setPlaceholderText("Select a check to see how to fix it")
        lay.addWidget(self.fix)
        r = QHBoxLayout()
        copy = QPushButton("Copy fix")
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.fix.toPlainText()))
        self.root_btn = QPushButton("Run fix as root (pkexec)…")
        self.root_btn.setEnabled(False)
        self.root_btn.clicked.connect(self._run_root)
        again = QPushButton("Run again")
        again.clicked.connect(self.refresh)
        r.addWidget(copy)
        r.addWidget(self.root_btn)
        r.addStretch()
        r.addWidget(again)
        lay.addLayout(r)
        self.tree.currentItemChanged.connect(self._selected)
        self.checks: list[Any] = []
        self.refresh()

    def _selected(self, it: QTreeWidgetItem | None, _prev: Any = None) -> None:
        c = self.checks[it.data(0, Qt.ItemDataRole.UserRole)] if it else None
        self.fix.setPlainText(c.fix if c else "")
        self.root_btn.setEnabled(bool(c and c.needs_root and c.fix and c.status != "ok"))

    def _run_root(self) -> None:
        import shutil
        import subprocess

        from ncsbox.core.doctor import pkexec_argv

        it = self.tree.currentItem()
        if it is None:
            return
        c = self.checks[it.data(0, Qt.ItemDataRole.UserRole)]
        if not shutil.which("pkexec"):
            show_error(self, NcsboxError("pkexec is not installed", details="Run the fix in a terminal with sudo."))
            return
        if not confirm(self, "Run as root", f"Run this command as root?\n\n{c.fix}", "Run", danger=True):
            return

        def work() -> str:
            r = subprocess.run(pkexec_argv(c.fix), capture_output=True, text=True)
            if r.returncode != 0:
                raise NcsboxError(f"The fix failed (exit {r.returncode})", details=r.stderr or r.stdout)
            return r.stdout

        op(self, work, lambda _: self.refresh(), "Running fix…")

    def refresh(self) -> None:
        from PySide6.QtGui import QColor

        from ncsbox.core.doctor import run_all

        def show(checks: Any) -> None:
            self.checks = checks
            self.tree.clear()
            icons = {"ok": "✓", "warn": "!", "fail": "✗"}
            colors = {"ok": "#079455", "warn": "#dc6803", "fail": "#d92d20"}
            for i, c in enumerate(checks):
                it = QTreeWidgetItem([icons[c.status], c.group, c.name, c.detail])
                it.setData(0, Qt.ItemDataRole.UserRole, i)
                it.setForeground(0, QColor(colors[c.status]))
                self.tree.addTopLevelItem(it)

        run(lambda: run_all(self.sb.creds, self.sb), show, pool=reads(), parent=self)


class ReconcileDialog(QDialog):
    def __init__(self, sb: Sandbox, rep: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Startup check")
        lay = QVBoxLayout(self)
        lines = []
        if rep.orphan_resources:
            lines.append("Docker resources labelled ncsbox without a sandbox:\n  " + "\n  ".join(rep.orphan_resources))
        if rep.orphan_folders:
            lines.append("Folders without meta.json:\n  " + "\n  ".join(str(p) for p in rep.orphan_folders))
        if rep.missing_containers:
            lines.append(
                "Sandboxes whose container is gone (Recreate them from the Overview tab):\n  "
                + "\n  ".join(rep.missing_containers)
            )
        if rep.released_devices:
            lines.append(
                "Devices released from missing containers:\n  "
                + "\n  ".join(f"{c}: {s}" for c, s in rep.released_devices)
            )
        t = QPlainTextEdit("\n\n".join(lines))
        t.setReadOnly(True)
        t.setFont(mono())
        lay.addWidget(t)
        bb = QDialogButtonBox()
        if rep.orphan_resources or rep.orphan_folders:
            clean = bb.addButton("Remove orphans", QDialogButtonBox.ButtonRole.DestructiveRole)
            clean.clicked.connect(lambda: (op(self, lambda: sb.cleanup_orphans(rep)), self.accept()))
        bb.addButton(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(720, 360)


__all__ = [
    "CreateDialog",
    "DoctorDialog",
    "ExportDialog",
    "ImageBuilderDialog",
    "ProgressDialog",
    "ReconcileDialog",
    "RecreateDialog",
    "SdkLibraryDialog",
    "SettingsDialog",
]
