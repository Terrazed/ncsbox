"""Measurements tab: captures table, plot preview, overlay comparison of two captures (host-side)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncsbox.core.container import Sandbox
from ncsbox.core.launch import open_folder
from ncsbox.core.measurements import Measurement, list_measurements, load_envelope

from .common import label, reads, run, show_error

COLS = ["name", "mode", "duration", "avg µA", "peak µA", "sleep µA", "charge µC", "dropped"]


def _fmt(v: Any, nd: int = 2) -> str:
    return f"{v:.{nd}f}" if isinstance(v, int | float) else "–"


def row_values(m: Measurement) -> list[str]:
    s = m.summary
    return [
        m.name,
        str(s.get("mode", "?")),
        _fmt(s.get("duration_s"), 1) + " s",
        _fmt(s.get("avg_ua")),
        _fmt(s.get("max_ua")),
        _fmt(m.sleep_ua),
        _fmt(s.get("charge_uc")),
        f"{s.get('dropped_samples', '–')} ({_fmt(s.get('dropped_pct'), 3)}%)",
    ]


class MeasurementsTab(QWidget):
    def __init__(self, sb: Sandbox, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sb, self.name = sb, name
        self.items: list[Measurement] = []
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        hint = label(
            "Captures made with `ppk measure` in /workspace/measurements. Select two rows to compare.",
            muted=True,
            wrap=False,
        )
        top.addWidget(hint, 1)
        self.compare_btn = QPushButton("Compare selected")
        self.folder_btn = QPushButton("Open folder")
        refresh = QPushButton("Refresh")
        for b in (self.compare_btn, self.folder_btn, refresh):
            top.addWidget(b)
        lay.addLayout(top)
        split = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        split.addWidget(self.table)
        self.stack = QStackedWidget()
        self.preview = QLabel("Select a capture")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(240)
        self.stack.addWidget(self.preview)
        self.canvas_holder = QWidget()
        QVBoxLayout(self.canvas_holder)
        self.stack.addWidget(self.canvas_holder)
        split.addWidget(self.stack)
        split.setSizes([200, 420])
        lay.addWidget(split)
        self.table.itemSelectionChanged.connect(self._selected)
        self.compare_btn.clicked.connect(self._compare)
        self.folder_btn.clicked.connect(lambda: open_folder(self.sb.cdir(self.name).measurements))
        refresh.clicked.connect(self.refresh)
        self._pix: QPixmap | None = None

    def refresh(self, select: str | None = None) -> None:
        run(
            lambda: list_measurements(self.sb.cdir(self.name)),
            lambda ms: self._fill(ms, select),
            pool=reads(),
            parent=self,
        )

    def _fill(self, ms: list[Measurement], select: str | None) -> None:
        self.items = ms
        self.table.setRowCount(len(ms))
        for r, m in enumerate(ms):
            for c, v in enumerate(row_values(m)):
                it = QTableWidgetItem(v)
                if c:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r, c, it)
            if m.name == select:
                self.table.selectRow(r)
        if not ms:
            self.preview.setText("No measurements yet.")

    def _rows(self) -> list[int]:
        return sorted({i.row() for i in self.table.selectedIndexes()})

    def _selected(self) -> None:
        rows = self._rows()
        self.compare_btn.setEnabled(len(rows) == 2)
        if len(rows) != 1:
            return
        m = self.items[rows[0]]
        self.stack.setCurrentWidget(self.preview)
        if m.plot:
            self._pix = QPixmap(str(m.plot))
            self._scale()
        else:
            self.preview.setText("No plot.png for this capture")

    def _scale(self) -> None:
        if self._pix is not None and not self._pix.isNull():
            self.preview.setPixmap(
                self._pix.scaled(
                    self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

    def resizeEvent(self, e: Any) -> None:
        super().resizeEvent(e)
        self._scale()

    def _compare(self) -> None:
        rows = self._rows()
        if len(rows) != 2:
            return
        a, b = self.items[rows[0]], self.items[rows[1]]
        if not (a.raw and b.raw):
            show_error(self, ValueError("Both captures need raw.npz for an overlay"))
            return

        def work() -> tuple[Any, Any]:
            return load_envelope(a.raw), load_envelope(b.raw)  # type: ignore[arg-type]

        run(work, lambda env: self._plot(a, b, env), pool=reads(), parent=self)

    def _plot(self, a: Measurement, b: Measurement, env: tuple[Any, Any]) -> None:
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        lay = self.canvas_holder.layout()
        while lay.count():
            w = lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        fig = Figure(figsize=(9, 4.5), layout="constrained")
        ax = fig.add_subplot(111)
        for m, (t, lo, hi), color in ((a, env[0], "#1f77b4"), (b, env[1], "#d62728")):
            ax.fill_between(
                t,
                lo,
                hi,
                step="mid",
                alpha=0.45,
                color=color,
                linewidth=0,
                label=f"{m.name}  (avg {_fmt(m.summary.get('avg_ua'))} µA)",
            )
        ax.set_xlabel("time [s]")
        ax.set_ylabel("current [µA]")
        ax.set_yscale("symlog", linthresh=1.0)
        ax.legend(loc="upper right", fontsize=8)
        sa, sb_ = a.summary.get("avg_ua"), b.summary.get("avg_ua")
        if isinstance(sa, int | float) and isinstance(sb_, int | float) and sa:
            ax.set_title(f"average: {sb_:.2f} vs {sa:.2f} µA ({(sb_ - sa) / sa * 100:+.1f}%)", fontsize=10)
        lay.addWidget(FigureCanvasQTAgg(fig))  # type: ignore[no-untyped-call]
        self.stack.setCurrentWidget(self.canvas_holder)
