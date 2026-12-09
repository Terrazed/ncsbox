"""GUI plumbing: background jobs, error/progress dialogs, small widget helpers.

Threading model: the UI thread never touches Docker or the disk for anything slow.
* `OPS` (1 thread): every mutating operation (create, start, attach, recreate, delete...),
  serialized so two clicks can never race on the same sandbox.
* `READS` (4 threads): read-only work (transcripts, scans, logs, diffs).
* `POLL` (1 thread): the periodic Monitor.poll(); never overlaps itself.
Results come back through Qt signals, which are queued onto the UI thread.
"""

from __future__ import annotations

import os
import traceback
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ncsbox.core.util import CancelToken, NcsboxError, Progress

_pools: dict[str, QThreadPool] = {}
_POOL_SIZES = {"ops": 1, "reads": 4, "poll": 1}


def _pool(kind: str) -> QThreadPool:
    """Pools are created lazily as children of the QApplication, so Qt destroys them (after their
    threads finish) before the application object. Module-level parentless pools crashed at exit."""
    p = _pools.get(kind)
    if p is None:
        from PySide6.QtCore import QCoreApplication

        p = QThreadPool(QCoreApplication.instance())
        p.setMaxThreadCount(_POOL_SIZES[kind])
        _pools[kind] = p
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(lambda: [x.waitForDone(5000) for x in _pools.values()])
    return p


def ops() -> QThreadPool:
    return _pool("ops")


def reads() -> QThreadPool:
    return _pool("reads")


def poll_pool() -> QThreadPool:
    return _pool("poll")


def wait_all(ms: int = 20) -> None:
    for p in _pools.values():
        p.waitForDone(ms)


_inflight: set[QObject] = set()  # keep signal objects alive until the job reports back


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(object, str)
    progress = Signal(object)


class _Job(QRunnable):
    def __init__(self, fn: Callable[..., Any], sig: _Signals, cancel: CancelToken, with_progress: bool) -> None:
        super().__init__()
        self.fn, self.sig, self.cancel, self.with_progress = fn, sig, cancel, with_progress

    def run(self) -> None:
        try:
            res = self.fn(self.sig.progress.emit, self.cancel) if self.with_progress else self.fn()
        except BaseException as e:  # report everything to the UI thread
            self.sig.failed.emit(e, traceback.format_exc())
        else:
            self.sig.done.emit(res)


def run(
    fn: Callable[..., Any],
    on_done: Callable[[Any], object] | None = None,
    on_error: Callable[[BaseException, str], None] | None = None,
    on_progress: Callable[[Progress], None] | None = None,
    pool: QThreadPool | None = None,
    cancel: CancelToken | None = None,
    parent: QWidget | None = None,
) -> CancelToken:
    """Run fn in a worker. If on_progress is given, fn is called as fn(progress_cb, cancel_token)."""
    cancel = cancel or CancelToken()
    sig = _Signals()
    _inflight.add(sig)

    def finish() -> None:
        _inflight.discard(sig)

    sig.done.connect(lambda r: (finish(), on_done(r) if on_done else None))
    sig.failed.connect(lambda e, tb: (finish(), (on_error or (lambda ex, t: show_error(parent, ex, t)))(e, tb)))
    if on_progress:
        sig.progress.connect(on_progress)
    (pool or reads()).start(_Job(fn, sig, cancel, on_progress is not None))
    return cancel


def op(
    parent: QWidget | None,
    fn: Callable[[], Any],
    on_done: Callable[[Any], object] | None = None,
    busy: str | None = None,
) -> None:
    """Mutating operation on the OPS pool; errors shown in a dialog; optional status-bar text."""
    win = parent.window() if parent else None
    if busy and win is not None and hasattr(win, "statusBar"):
        win.statusBar().showMessage(busy)

    def done(r: Any) -> None:
        if busy and win is not None and hasattr(win, "statusBar"):
            win.statusBar().showMessage(f"{busy.rstrip('.…')} — done", 4000)
        if on_done:
            on_done(r)

    def failed(e: BaseException, tb: str) -> None:
        if busy and win is not None and hasattr(win, "statusBar"):
            win.statusBar().clearMessage()
        show_error(parent, e, tb)

    run(fn, done, failed, pool=ops(), parent=parent)


# ------------------------------------------------------------------------------------------- dialogs


class ErrorDialog(QDialog):
    def __init__(self, parent: QWidget | None, message: str, details: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("ncsbox — error")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        msg = QLabel(message)
        msg.setWordWrap(True)
        msg.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        f = msg.font()
        f.setBold(True)
        msg.setFont(f)
        lay.addWidget(msg)
        det = QPlainTextEdit(details)
        det.setReadOnly(True)
        det.setFont(mono())
        det.setVisible(bool(details))
        det.setMinimumHeight(160)
        lay.addWidget(det)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy = QPushButton("Copy details")
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(f"{message}\n\n{details}"))
        btns.addButton(copy, QDialogButtonBox.ButtonRole.ActionRole)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)


def show_error(parent: QWidget | None, e: BaseException, tb: str = "") -> None:
    if isinstance(e, NcsboxError):
        msg, details = str(e), e.details
        if os.environ.get("NCSBOX_DEBUG"):
            details = f"{details}\n\n{tb}".strip()
    else:
        msg, details = f"{type(e).__name__}: {e}", tb
    ErrorDialog(parent, msg, details).exec()


class ProgressDialog(QDialog):
    """Modal progress for long operations; Cancel sets the CancelToken (if the operation supports it)."""

    def __init__(self, parent: QWidget | None, title: str, cancellable: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(560)
        self.cancel_token = CancelToken()
        lay = QVBoxLayout(self)
        self.step = QLabel("Starting…")
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.detail = QLabel("")
        self.detail.setStyleSheet("color: palette(placeholder-text)")
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(mono())
        self.log.setMaximumBlockCount(5000)
        self.log.setVisible(False)
        for w in (self.step, self.bar, self.detail, self.log):
            lay.addWidget(w)
        row = QHBoxLayout()
        row.addStretch()
        self.cancel_btn = QPushButton("Cancel" if cancellable else "Close")
        self.cancel_btn.setEnabled(cancellable)
        self.cancel_btn.clicked.connect(self._cancel)
        row.addWidget(self.cancel_btn)
        lay.addLayout(row)
        self.finished_ok = False

    def _cancel(self) -> None:
        if self.finished_ok:
            self.accept()
            return
        self.cancel_token.cancel()
        self.step.setText("Cancelling…")
        self.cancel_btn.setEnabled(False)

    def update_progress(self, p: Progress) -> None:
        self.step.setText(p.step)
        self.detail.setText(p.detail[:120])
        if p.fraction is None:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(p.fraction * 1000))

    def append_log(self, line: str) -> None:
        self.log.setVisible(True)
        self.log.appendPlainText(line)

    def done_ok(self, text: str = "Done", close: bool = True) -> None:
        self.finished_ok = True
        self.step.setText(text)
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.cancel_btn.setText("Close")
        self.cancel_btn.setEnabled(True)
        if close:
            self.accept()

    def reject(self) -> None:  # Esc / window close behaves like Cancel while running
        if self.finished_ok:
            super().reject()
        else:
            self._cancel()


def run_with_progress(
    parent: QWidget | None,
    title: str,
    fn: Callable[[Callable[[Progress], None], CancelToken], Any],
    on_done: Callable[[Any], object] | None = None,
    cancellable: bool = True,
    keep_open: bool = False,
) -> ProgressDialog:
    dlg = ProgressDialog(parent, title, cancellable)

    def done(r: Any) -> None:
        dlg.done_ok(close=not keep_open)
        if on_done:
            on_done(r)

    def failed(e: BaseException, tb: str) -> None:
        dlg.finished_ok = True
        dlg.accept()
        show_error(parent, e, tb)

    run(fn, done, failed, on_progress=dlg.update_progress, pool=ops(), cancel=dlg.cancel_token, parent=parent)
    dlg.open()
    return dlg


def status(widget: QWidget | None, text: str, ms: int = 5000) -> None:
    """Show text in the main window's status bar (no-op if the widget has no main window)."""
    win = widget.window() if widget is not None else None
    bar = getattr(win, "statusBar", None)
    if callable(bar):
        bar().showMessage(text, ms)


def confirm(parent: QWidget | None, title: str, text: str, ok: str = "OK", danger: bool = False) -> bool:
    box = QMessageBox(QMessageBox.Icon.Warning if danger else QMessageBox.Icon.Question, title, text, parent=parent)
    yes = box.addButton(ok, QMessageBox.ButtonRole.DestructiveRole if danger else QMessageBox.ButtonRole.AcceptRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.exec()
    return box.clickedButton() is yes


# ------------------------------------------------------------------------------------------- widgets


def mono() -> QFont:
    f = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    f.setPointSizeF(max(9.0, f.pointSizeF()))
    return f


def label(text: str, muted: bool = False, wrap: bool = True) -> QLabel:
    lb = QLabel(text)
    lb.setWordWrap(wrap)
    lb.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if muted:
        lb.setStyleSheet("color: palette(placeholder-text)")
    return lb


def webengine_available() -> bool:
    if os.environ.get("NCSBOX_NO_WEBENGINE"):
        return False
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
    except ImportError:
        return False
    return True


class HtmlView(QWidget):
    """QWebEngineView when available (JS search/expand in transcripts), else QTextBrowser."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.web: Any = None
        if webengine_available():
            from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
            from PySide6.QtWebEngineWidgets import QWebEngineView

            class _Page(QWebEnginePage):
                def acceptNavigationRequest(self, url: Any, nav_type: Any, is_main: bool) -> bool:
                    # links open in the user's browser, never inside the app
                    if nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
                        from PySide6.QtGui import QDesktopServices

                        u = url if isinstance(url, QUrl) else QUrl(str(url))
                        if u.scheme() in ("http", "https"):
                            QDesktopServices.openUrl(u)
                        return False
                    return True

            self.web = QWebEngineView(self)
            self.web.setPage(_Page(self.web))
            s = self.web.settings()
            s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
            s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
            lay.addWidget(self.web)
        else:
            self.text = QTextBrowser(self)
            self.text.setOpenExternalLinks(True)
            lay.addWidget(self.text)

    def set_html(self, html: str, base: QUrl | None = None) -> None:
        if self.web is not None:
            self.web.setHtml(html, base or QUrl("about:blank"))
        else:
            self.text.document().setBaseUrl(base or QUrl())
            self.text.setHtml(html)
