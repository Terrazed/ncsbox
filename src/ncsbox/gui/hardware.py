"""Hardware: PPK2 policy editor, per-sandbox Hardware tab, global Hardware overview."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncsbox.core.container import Sandbox
from ncsbox.core.launch import open_terminal, picocom_argv
from ncsbox.core.models import (
    PPK_MV_MAX,
    PPK_MV_MIN,
    AttachedDevice,
    DeviceType,
    PpkConfig,
    PpkModePolicy,
    PpkSourceSettings,
)
from ncsbox.core.paths import DockerNames
from ncsbox.core.usb import HostDevice
from ncsbox.core.util import NcsboxError

from .common import confirm, label, op, reads, run, show_error

SETUP_EXAMPLES = [
    "nRF54L15 DK, PPK2 in ampere-meter mode on the nRF current-measurement header <Pxx> (VDD), "
    "<solder bridge> cut, DK powered via USB",
    "nRF52840 DK, PPK2 in ampere-meter mode on the nRF current-measurement header <Pxx>, <solder bridge> cut, "
    "DK powered via USB",
    "nRF91x1 DK, PPK2 in ampere-meter mode on <Pxx> (VDD_nRF), modem active, DK powered via USB",
    "Custom board <name>, PPK2 in ampere-meter mode in series with <rail, e.g. VBAT>, board powered by <supply>",
    "Custom board <name>, PPK2 in SOURCE mode supplying <rail> directly; no other supply connected",
]


def _mv_spin(required: bool = True) -> QSpinBox:
    s = QSpinBox()
    s.setRange(PPK_MV_MIN - 1, PPK_MV_MAX)  # min-1 = "required" sentinel: no defaults on purpose
    s.setSuffix(" mV")
    s.setSingleStep(50)
    if required:
        s.setSpecialValueText("required")
        s.setValue(PPK_MV_MIN - 1)
    return s


class PpkConfigEditor(QWidget):
    """Edits a PpkConfig. `value()` raises NcsboxError with readable messages if invalid."""

    changed = Signal()

    def __init__(self, dk_serials: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        form = QFormLayout(self)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.policy = QComboBox()
        self.policy.addItem("Ampere-meter only (recommended)", PpkModePolicy.AMPERE_ONLY.value)
        self.policy.addItem("Ampere-meter + source-meter", PpkModePolicy.AMPERE_SOURCE.value)
        form.addRow("Mode policy", self.policy)
        self.vdd = _mv_spin()
        self.vdd.setToolTip("Logic-level/VDD reference the PPK2 needs even in ampere mode. Set it to the DUT's VDD.")
        form.addRow("VDD reference", self.vdd)

        self.source_box = QGroupBox("Source mode limits (enforced by the ppk CLI)")
        sf = QFormLayout(self.source_box)
        self.src_min, self.src_val, self.src_max = _mv_spin(), _mv_spin(), _mv_spin()
        sf.addRow("Minimum", self.src_min)
        sf.addRow("Voltage", self.src_val)
        sf.addRow("Maximum", self.src_max)
        self.confirm = QCheckBox("I confirm the wiring and voltage limits are correct for this board")
        sf.addRow(self.confirm)
        self.power_off = QCheckBox("Switch DUT power off on detach / stop / quit")
        self.power_off.setChecked(True)
        sf.addRow(self.power_off)
        form.addRow(self.source_box)

        self.linked = QComboBox()
        self.linked.addItem("(none)", None)
        for s in dk_serials:
            self.linked.addItem(s, s)
        form.addRow("Measures DK", self.linked)

        setup_row = QWidget()
        sl = QVBoxLayout(setup_row)
        sl.setContentsMargins(0, 0, 0, 0)
        self.setup = QPlainTextEdit()
        self.setup.setPlaceholderText("Required: describe the physical setup (board, header, solder bridges, supply)")
        self.setup.setFixedHeight(70)
        sl.addWidget(self.setup)
        ex = QComboBox()
        ex.addItem("Insert example…", None)
        for e in SETUP_EXAMPLES:
            ex.addItem(e[:70] + ("…" if len(e) > 70 else ""), e)
        ex.activated.connect(
            lambda i: (self.setup.setPlainText(ex.itemData(i)), ex.setCurrentIndex(0)) if ex.itemData(i) else None
        )
        sl.addWidget(ex)
        form.addRow("Measurement setup", setup_row)

        self.auto_power = QCheckBox("Power the DUT (close the ampere-mode pass-through) when attached or started")
        self.auto_power.setChecked(True)
        self.auto_power.setToolTip("Without it the measured DK has no power: J-Link cannot reach the chip.")
        form.addRow(self.auto_power)

        self.max_s = QSpinBox()
        self.max_s.setRange(1, 3600)
        self.max_s.setValue(120)
        self.max_s.setSuffix(" s")
        form.addRow("Max capture", self.max_s)
        self.error = label("", wrap=True)
        self.error.setStyleSheet("color: #b42318")
        form.addRow(self.error)

        self.policy.currentIndexChanged.connect(self._sync)
        for w in (self.vdd, self.src_min, self.src_val, self.src_max, self.max_s):
            w.valueChanged.connect(self.changed)
        self.setup.textChanged.connect(self.changed)
        self.confirm.toggled.connect(self.changed)
        self._sync()

    def _sync(self) -> None:
        self.source_box.setVisible(self.policy.currentData() == PpkModePolicy.AMPERE_SOURCE.value)
        self.changed.emit()

    def set_value(self, c: PpkConfig) -> None:
        self.policy.setCurrentIndex(self.policy.findData(c.mode_policy.value))
        self.vdd.setValue(c.ampere_vdd_mv)
        if c.source:
            self.src_min.setValue(c.source.voltage_min_mv)
            self.src_val.setValue(c.source.voltage_mv)
            self.src_max.setValue(c.source.voltage_max_mv)
            self.confirm.setChecked(c.source.wiring_confirmed)
        self.power_off.setChecked(c.power_off_on_detach)
        i = self.linked.findData(c.linked_device)
        self.linked.setCurrentIndex(max(0, i))
        self.setup.setPlainText(c.measurement_setup)
        self.max_s.setValue(c.max_capture_duration_s)
        self.auto_power.setChecked(c.auto_power_on)
        self._sync()

    def value(self) -> PpkConfig:
        try:
            src = None
            policy = PpkModePolicy(self.policy.currentData())
            if policy is PpkModePolicy.AMPERE_SOURCE:
                src = PpkSourceSettings(
                    voltage_min_mv=self.src_min.value(),
                    voltage_max_mv=self.src_max.value(),
                    voltage_mv=self.src_val.value(),
                    wiring_confirmed=self.confirm.isChecked(),
                )
            cfg = PpkConfig(
                mode_policy=policy,
                ampere_vdd_mv=self.vdd.value(),
                source=src,
                power_off_on_detach=self.power_off.isChecked(),
                linked_device=self.linked.currentData(),
                measurement_setup=self.setup.toPlainText().strip(),
                max_capture_duration_s=self.max_s.value(),
                auto_power_on=self.auto_power.isChecked(),
            )
        except ValidationError as e:
            msgs = []
            for err in e.errors():
                loc = ".".join(str(x) for x in err["loc"]) or "config"
                msgs.append(f"{loc.replace('_', ' ')}: {err['msg']}")
            text = "; ".join(msgs)
            self.error.setText(text)
            raise NcsboxError("PPK2 configuration is incomplete", details=text) from e
        self.error.setText("")
        return cfg


class PpkDialog(QDialog):
    def __init__(
        self, parent: QWidget | None, serial: str, dk_serials: list[str], cfg: PpkConfig | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"PPK2 {serial}")
        lay = QVBoxLayout(self)
        self.editor = PpkConfigEditor(dk_serials)
        if cfg:
            self.editor.set_value(cfg)
        lay.addWidget(self.editor)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.cfg: PpkConfig | None = None

    def _ok(self) -> None:
        try:
            self.cfg = self.editor.value()
        except NcsboxError:
            return
        self.accept()


def _tree(headers: list[str]) -> QTreeWidget:
    t = QTreeWidget()
    t.setHeaderLabels(headers)
    t.setRootIsDecorated(False)
    t.setAlternatingRowColors(True)
    t.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    return t


def device_row(d: AttachedDevice) -> list[str]:
    links = " ".join(n.link for n in d.nodes if n.link)
    state = "connected" if d.connected else "attached (disconnected)"
    return [d.type.value, d.serial, d.product, state, links or " ".join(n.path for n in d.nodes)]


class HardwareTab(QWidget):
    open_measurement = Signal(str)  # measurement dir name

    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("<b>Attached</b>"))
        self.attached = _tree(["type", "serial", "product", "state", "stable paths"])
        lay.addWidget(self.attached)
        row = QHBoxLayout()
        self.detach_btn = QPushButton("Detach")
        self.kill_btn = QPushButton("Kill processes using it && detach")
        self.picocom_btn = QPushButton("Open picocom in container terminal")
        for b in (self.detach_btn, self.kill_btn, self.picocom_btn):
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        lay.addWidget(
            label(
                "Detaching removes the device nodes. Processes that already have the device open keep "
                "access until they exit; use “Kill processes” to stop them.",
                muted=True,
            )
        )
        self.ppk_area = QVBoxLayout()
        lay.addLayout(self.ppk_area)
        lay.addWidget(QLabel("<b>Available on this host</b>"))
        self.free = _tree(["type", "serial", "product", "vid:pid", "ttys"])
        lay.addWidget(self.free)
        row2 = QHBoxLayout()
        self.attach_btn = QPushButton("Attach")
        self.advanced = QCheckBox("Advanced: show arbitrary USB serial devices")
        row2.addWidget(self.attach_btn)
        row2.addWidget(self.advanced)
        row2.addStretch()
        refresh = QPushButton("Refresh")
        row2.addWidget(refresh)
        lay.addLayout(row2)
        self.detach_btn.clicked.connect(lambda: self._detach(False))
        self.kill_btn.clicked.connect(lambda: self._detach(True))
        self.picocom_btn.clicked.connect(self._picocom)
        self.attach_btn.clicked.connect(self._attach)
        self.advanced.toggled.connect(self.refresh)
        refresh.clicked.connect(self.refresh)
        self._scan: list[HostDevice] = []
        self._ppk_widgets: list[QWidget] = []

    def refresh(self) -> None:
        def work() -> tuple[Any, list[HostDevice]]:
            return self.sb.load(self.name), self.sb.usb.scan()

        run(work, self._show, pool=reads(), parent=self)

    def _show(self, data: tuple[Any, list[HostDevice]]) -> None:
        meta, scan = data
        self._scan = scan
        self.attached.clear()
        for d in meta.devices:
            it = QTreeWidgetItem(device_row(d))
            it.setData(0, Qt.ItemDataRole.UserRole, d.serial)
            self.attached.addTopLevelItem(it)
        self.free.clear()
        for h in scan:
            if h.owner is not None or (h.type is None and not self.advanced.isChecked()):
                continue
            it = QTreeWidgetItem(
                [
                    h.type.value if h.type else "unknown",
                    h.info.serial,
                    h.info.product,
                    f"{h.info.vid}:{h.info.pid}",
                    " ".join(t.name for t in h.info.ttys),
                ]
            )
            it.setData(0, Qt.ItemDataRole.UserRole, h.info.serial)
            self.free.addTopLevelItem(it)
        self._rebuild_ppk(meta)

    def _rebuild_ppk(self, meta: Any) -> None:
        for w in self._ppk_widgets:
            w.setParent(None)
            w.deleteLater()
        self._ppk_widgets = []
        dks = [d.serial for d in meta.devices if d.type is DeviceType.DK]
        for d in meta.devices:
            if d.ppk is None:
                continue
            box = QGroupBox(f"PPK2 {d.serial}")
            bl = QVBoxLayout(box)
            ed = PpkConfigEditor(dks)
            ed.set_value(d.ppk)
            bl.addWidget(ed)
            row = QHBoxLayout()
            apply_btn = QPushButton("Apply configuration")
            last = QPushButton("Open last measurement")
            off = QPushButton("Power DUT off now")
            off.setVisible(d.ppk.source_allowed)
            row.addWidget(apply_btn)
            row.addWidget(last)
            row.addWidget(off)
            row.addStretch()
            bl.addLayout(row)
            serial = d.serial
            apply_btn.clicked.connect(lambda _=False, e=ed, s=serial: self._apply_ppk(s, e))
            last.clicked.connect(lambda _=False, s=serial: self._last(s))
            off.clicked.connect(lambda _=False, s=serial: self._power_off(s))
            self.ppk_area.addWidget(box)
            self._ppk_widgets.append(box)

    def _selected(self, tree: QTreeWidget) -> str | None:
        it = tree.currentItem()
        return it.data(0, Qt.ItemDataRole.UserRole) if it else None

    def _attach(self) -> None:
        serial = self._selected(self.free)
        if not serial:
            return
        dev = next((h for h in self._scan if h.info.serial == serial), None)
        ppk = None
        unknown = dev is not None and dev.type is None
        if unknown and not confirm(
            self,
            "Attach unknown device",
            f"{serial} is not a known Nordic/SEGGER device. The agent will get full access to it. Continue?",
            "Attach",
            danger=True,
        ):
            return
        if dev is not None and dev.type is DeviceType.PPK2:
            meta = self.sb.load(self.name)
            dlg = PpkDialog(self, serial, [d.serial for d in meta.devices if d.type is DeviceType.DK])
            if not dlg.exec() or dlg.cfg is None:
                return
            ppk = dlg.cfg
        op(
            self,
            lambda: self.sb.attach(self.name, serial, ppk, unknown),
            lambda _: self.refresh(),
            f"Attaching {serial}…",
        )

    def _detach(self, kill: bool) -> None:
        serial = self._selected(self.attached)
        if not serial:
            return
        if kill and not confirm(
            self,
            "Kill processes",
            f"Kill all processes in {self.name} that hold {serial} open?",
            "Kill and detach",
            danger=True,
        ):
            return

        def done(holders: Any) -> None:
            self.refresh()
            if holders:
                from PySide6.QtWidgets import QMessageBox

                QMessageBox.warning(
                    self,
                    "Device still open",
                    "Detached, but these processes still have it open and keep access until they "
                    "exit:\n\n"
                    + "\n".join(f"{h.pid}  {h.cmdline}" for h in holders)
                    + "\n\nUse “Kill processes using it & detach” to stop them.",
                )

        op(self, lambda: self.sb.detach(self.name, serial, kill), done, f"Detaching {serial}…")

    def _picocom(self) -> None:
        serial = self._selected(self.attached)
        if not serial:
            return
        meta = self.sb.load(self.name)
        d = meta.device(serial)
        links = [n.link for n in d.nodes if n.link and n.kind == "tty"] if d else []
        if not links:
            show_error(self, NcsboxError("This device has no serial port"))
            return
        from PySide6.QtWidgets import QInputDialog

        port, ok = QInputDialog.getItem(self, "Serial port", "Port:", links, len(links) - 1, False)
        if ok:
            try:
                open_terminal(self.sb.cfg.terminal, picocom_argv(self.name, port), f"{self.name}: {port}")
            except NcsboxError as e:
                show_error(self, e)

    def _apply_ppk(self, serial: str, editor: PpkConfigEditor) -> None:
        try:
            cfg = editor.value()
        except NcsboxError:
            return
        if cfg.source and not confirm(
            self,
            "Enable source mode",
            f"The agent will be allowed to power the DUT from PPK2 {serial} at "
            f"{cfg.source.voltage_min_mv}–{cfg.source.voltage_max_mv} mV. Continue?",
            "Apply",
            danger=True,
        ):
            return
        op(self, lambda: self.sb.update_ppk(self.name, serial, cfg), lambda _: self.refresh(), "Updating PPK2 policy…")

    def _last(self, serial: str) -> None:
        from ncsbox.core.measurements import latest

        m = latest(self.sb.cdir(self.name), serial)
        if m is None:
            show_error(self, NcsboxError("No measurement for this PPK2 yet"))
        else:
            self.open_measurement.emit(m.name)

    def _power_off(self, serial: str) -> None:
        def work() -> str:
            r = self.sb.b.exec(DockerNames(self.name).container, ["ppk", "power", "off", "--dev", serial, "--json"])
            self.sb.audit(self.name).write("ppk-power-off", serial=serial, reason="manual", ok=r.exit_code == 0)
            if r.exit_code:
                raise NcsboxError("Power off failed. Unplug the PPK2 manually!", details=r.output)
            return r.output

        op(self, work, None, "Switching DUT power off…")


class HardwareOverview(QDialog):
    """All connected Nordic/SEGGER devices and their owners (+ owned devices that are disconnected)."""

    def __init__(
        self, sb: Sandbox, parent: QWidget | None = None, on_open: Callable[[str], None] | None = None
    ) -> None:
        super().__init__(parent)
        self.sb = sb
        self.setWindowTitle("Hardware overview")
        self.resize(860, 380)
        lay = QVBoxLayout(self)
        self.tree = _tree(["type", "serial", "product", "vid:pid", "usb", "ttys", "owner"])
        lay.addWidget(self.tree)
        row = QHBoxLayout()
        self.all = QCheckBox("Show all USB devices")
        row.addWidget(self.all)
        row.addStretch()
        rb = QPushButton("Refresh")
        row.addWidget(rb)
        lay.addLayout(row)
        rb.clicked.connect(self.refresh)
        self.all.toggled.connect(self.refresh)
        if on_open:
            self.tree.itemDoubleClicked.connect(
                lambda it, _c: on_open(it.text(6).split(" ")[0]) if it.text(6) not in ("free", "") else None
            )
        self.refresh()

    def refresh(self) -> None:
        def work() -> tuple[list[HostDevice], dict[str, str]]:
            return self.sb.usb.scan(), self.sb.owners()

        def show(data: tuple[list[HostDevice], dict[str, str]]) -> None:
            scan, owners = data
            self.tree.clear()
            present = set()
            for h in scan:
                present.add(h.info.serial)
                if h.type is None and not self.all.isChecked():
                    continue
                self.tree.addTopLevelItem(
                    QTreeWidgetItem(
                        [
                            h.type.value if h.type else "-",
                            h.info.serial,
                            h.info.product,
                            f"{h.info.vid}:{h.info.pid}",
                            h.info.usb_node,
                            " ".join(t.name for t in h.info.ttys),
                            h.owner or "free",
                        ]
                    )
                )
            for serial, owner in owners.items():
                if serial not in present:
                    self.tree.addTopLevelItem(QTreeWidgetItem(["?", serial, "", "", "", "", f"{owner} (disconnected)"]))

        run(work, show, pool=reads(), parent=self)
