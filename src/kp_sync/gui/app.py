# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``kp-sync gui``: the main window of one profile.

One instance per profile: the first holds ``gui.lock`` in the profile's
runtime directory and listens on ``gui.sock`` beside it; a second start
asks it to show its window and exits. Pages show cached, local state
(:mod:`kp_sync.gui.model`) and never contact an endpoint by themselves.
The window's size and last page go to
``$XDG_CONFIG_HOME/kp-sync/gui.ini``, nothing else.
"""

from __future__ import annotations

import fcntl
import os
import threading
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QObject,
    QSettings,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMainWindow,
    QStackedWidget,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from kp_sync.gui import model
from kp_sync.gui.style import apply_style, icon

#: Milliseconds between two readings of the cached status.
REFRESH = 10_000


def tr(text: str) -> str:
    return QCoreApplication.translate("MainWindow", text)


def _short(version: object) -> str:
    return str(version)[:12] if version else ""


def _plain(text: object) -> QLabel:
    # Names come from configuration and history: never rich text.
    label = QLabel(str(text))
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def settings_path() -> Path:
    """``gui.ini`` under ``$XDG_CONFIG_HOME/kp-sync``."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "kp-sync" / "gui.ini"


class Reader(QObject):
    """Reads snapshots in a thread; ``done`` brings them to the window.

    One reading at a time: a request while one runs is remembered and
    served once it ends, so a slow daemon answer never piles up threads.
    """

    done = Signal(object)

    def __init__(self, read):
        super().__init__()
        self._read = read
        self._lock = threading.Lock()
        self._running = False
        self._again = False

    def request(self) -> None:
        with self._lock:
            if self._running:
                self._again = True
                return
            self._running = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                snapshot = self._read()
            except Exception as exc:  # shown, never fatal to the window
                snapshot = model.Snapshot({}, False, str(exc))
            self.done.emit(snapshot)
            with self._lock:
                if not self._again:
                    self._running = False
                    return
                self._again = False


class Table(QTableWidget):
    """A read-only table of plain-text cells."""

    def __init__(self, headers: list[str]):
        super().__init__(0, len(headers))
        self.setHorizontalHeaderLabels(headers)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)

    def fill(self, rows: list[tuple[list[object], str]]) -> None:
        """Replace the rows: each is (cells, tooltip)."""
        self.setRowCount(len(rows))
        for row, (cells, tip) in enumerate(rows):
            for column, value in enumerate(cells):
                item = QTableWidgetItem("" if value is None else str(value))
                item.setToolTip(tip)
                self.setItem(row, column, item)


class Page(QWidget):
    """A titled page; ``show_snapshot`` fills it."""

    title = ""

    def __init__(self):
        super().__init__()
        self.layout_ = QVBoxLayout(self)
        heading = QLabel(tr(self.title))
        font = heading.font()
        font.setPointSizeF(font.pointSizeF() * 1.3)
        font.setBold(True)
        heading.setFont(font)
        self.layout_.addWidget(heading)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        raise NotImplementedError


class StatusPage(Page):
    title = "Status"

    def __init__(self):
        super().__init__()
        self.state = QLabel()
        self.state.setTextFormat(Qt.TextFormat.PlainText)
        self.state.setAccessibleName(tr("State"))
        font = self.state.font()
        font.setBold(True)
        self.state.setFont(font)
        self.layout_.addWidget(self.state)
        self.form = QFormLayout()
        self.layout_.addLayout(self.form)
        self.layout_.addStretch(1)
        self.fields: dict[str, QLabel] = {}
        for key, label in (
            ("version", tr("Current version")),
            ("action", tr("Last result")),
            ("daemon", tr("Daemon")),
            ("summary", tr("Summary")),
            ("database", tr("Database")),
            ("cloud", tr("Cloud")),
            ("error", tr("Problem")),
        ):
            value = _plain("")
            self.fields[key] = value
            self.form.addRow(label, value)
        note = _plain(
            tr(
                "Cached state only: nothing was contacted to show this "
                "page."
            )
        )
        note.setEnabled(False)
        self.layout_.addWidget(note)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        status = snapshot.status
        state = model.tray_state(snapshot)
        self.state.setText(tr(model.STATE_TEXT[state]))
        summary = status.get("summary") or {}
        database = status.get("database") or {}
        values = {
            "version": _short(status.get("current")) or tr("no known version"),
            "action": str(status.get("action", "")),
            "daemon": tr("running") if snapshot.daemon else tr("not running"),
            "summary": tr(
                "{copies} recorded copies, {sessions} unfinished sessions, "
                "{decisions} pending decisions"
            ).format(
                copies=summary.get("recorded_copies", 0),
                sessions=summary.get("unfinished_sessions", 0),
                decisions=summary.get("pending_decisions", 0),
            ),
            "database": (
                tr("root group {uuid}").format(uuid=database["root_uuid"])
                if database.get("root_uuid")
                else tr("not recorded yet")
            ),
            "cloud": "; ".join(
                f"{identity}: {contact.get('description', '')}"
                for identity, contact in sorted(
                    (status.get("cloud") or {}).items()
                )
                if isinstance(contact, dict)
            )
            or tr("none configured"),
            "error": snapshot.error or "",
        }
        for key, text in values.items():
            self.fields[key].setText(text)
        problem = self.form.labelForField(self.fields["error"])
        for widget in (problem, self.fields["error"]):
            widget.setVisible(bool(snapshot.error))


class CopiesPage(Page):
    title = "Copies"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "Every copy the shared history records, with the version "
                    "it held when last synchronized. Stale: an older version, "
                    "overwritten at the next sync. Diverged: another branch, "
                    "merged at the next sync."
                )
            )
        )
        self.table = Table(
            [
                tr("Kind"),
                tr("Name"),
                tr("State"),
                tr("Versions behind"),
                tr("Last synchronized"),
                tr("Version"),
            ]
        )
        self.layout_.addWidget(self.table)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.table.fill(
            [
                (
                    [
                        row.get("kind"),
                        row.get("name"),
                        row.get("state"),
                        row.get("versions_behind"),
                        row.get("synchronized_age"),
                        _short(row.get("version")),
                    ],
                    row["identity"],
                )
                for row in model.copies(snapshot.status)
            ]
        )


class MachinesPage(Page):
    title = "Machines"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "Each machine's own copy (its hub), as the shared "
                    "history last recorded it."
                )
            )
        )
        self.table = Table(
            [
                tr("Machine"),
                tr("State"),
                tr("Last synchronized"),
                tr("Version"),
            ]
        )
        self.layout_.addWidget(self.table)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.table.fill(
            [
                (
                    [
                        row.get("name"),
                        row.get("state"),
                        row.get("synchronized_age"),
                        _short(row.get("version")),
                    ],
                    row["identity"],
                )
                for row in model.machines(snapshot.status)
            ]
        )


class MainWindow(QMainWindow):
    """Category list on the left, one page per category."""

    def __init__(self, read, *, profile: str | None, settings: QSettings):
        super().__init__()
        self.settings = settings
        self.profile = profile
        self.setWindowTitle(
            tr("KeePass sync")
            + (f" ({profile})" if profile else "")  # profile names are plain
        )
        self.snapshot = model.Snapshot({}, False)
        self.pages: list[Page] = [StatusPage(), CopiesPage(), MachinesPage()]
        self.categories = QListWidget()
        self.categories.setAccessibleName(tr("Categories"))
        self.categories.setMaximumWidth(180)
        self.stack = QStackedWidget()
        for page in self.pages:
            self.categories.addItem(tr(page.title))
            self.stack.addWidget(page)
        self.categories.currentRowChanged.connect(self.stack.setCurrentIndex)
        central = QWidget()
        row = QHBoxLayout(central)
        row.addWidget(self.categories)
        row.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.toolbar = QToolBar(tr("Actions"))
        self.toolbar.setObjectName("actions")
        self.toolbar.setMovable(False)
        self.addToolBar(self.toolbar)
        self.refresh_action = QAction(
            icon("view-refresh", QStyle.StandardPixmap.SP_BrowserReload),
            tr("Refresh"),
            self,
        )
        self.refresh_action.setShortcut(QKeySequence.StandardKey.Refresh)
        self.refresh_action.setToolTip(
            tr("Read the cached state again (contacts nothing)")
        )
        self.toolbar.addAction(self.refresh_action)

        self.reader = Reader(read)
        self.reader.done.connect(self.show_snapshot)
        self.refresh_action.triggered.connect(self.reader.request)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.reader.request)
        self.timer.start(REFRESH)

        self.resize(settings.value(self._key("size"), QSize(820, 520)))
        last = settings.value(self._key("page"), 0)
        try:
            last = int(last)
        except (TypeError, ValueError):
            last = 0
        self.categories.setCurrentRow(
            last if 0 <= last < len(self.pages) else 0
        )
        self.reader.request()

    def _key(self, name: str) -> str:
        return f"{self.profile or 'default'}/{name}"

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.snapshot = snapshot
        for page in self.pages:
            page.show_snapshot(snapshot)
        self.statusBar().showMessage(
            tr(model.STATE_TEXT[model.tray_state(snapshot)])
        )

    def raise_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event) -> None:
        self.settings.setValue(self._key("size"), self.size())
        self.settings.setValue(self._key("page"), self.categories.currentRow())
        self.settings.sync()
        self.timer.stop()
        super().closeEvent(event)


class Instance:
    """The one GUI of a profile: a lock and a local socket.

    ``acquire`` returns True for the first instance; a later one asks
    the first to show its window (``already_running`` then says so).
    """

    def __init__(self, run_directory: str | os.PathLike[str]):
        self.directory = Path(run_directory)
        self.lock_file = None
        self.server: QLocalServer | None = None

    @property
    def socket_path(self) -> str:
        return str(self.directory / "gui.sock")

    def acquire(self) -> bool:
        descriptor = os.open(
            self.directory / "gui.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return False
        self.lock_file = descriptor
        return True

    def listen(self, on_show) -> None:
        # The lock is ours: a socket left there is from a dead instance.
        QLocalServer.removeServer(self.socket_path)
        server = QLocalServer()
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.socket_path):
            raise OSError(server.errorString())
        os.chmod(self.socket_path, 0o600)

        def accept():
            while server.hasPendingConnections():
                connection = server.nextPendingConnection()
                connection.disconnected.connect(connection.deleteLater)
                connection.close()
                on_show()

        server.newConnection.connect(accept)
        self.server = server

    def notify_first(self, timeout: int = 2000) -> bool:
        """Ask the running instance to show its window."""
        socket = QLocalSocket()
        socket.connectToServer(self.socket_path)
        connected = socket.waitForConnected(timeout)
        socket.abort()
        return connected

    def release(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None
        if self.lock_file is not None:
            os.close(self.lock_file)
            self.lock_file = None


def application() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["kp-sync"])
        app.setApplicationName("kp-sync")
        app.setDesktopFileName("kp-sync-gui")
        apply_style(app)
    return app


def run(config, run_directory) -> int:
    """Show the profile's window until it is closed.

    Returns:
        0, or 1 when another instance holds the lock and cannot be
        reached.
    """
    import sys

    app = application()
    instance = Instance(run_directory)
    if not instance.acquire():
        if instance.notify_first():
            return 0
        print(
            "ERROR: another kp-sync gui runs for this profile",
            file=sys.stderr,
        )
        return 1
    try:
        settings = QSettings(str(settings_path()), QSettings.Format.IniFormat)
        window = MainWindow(
            lambda: model.read_snapshot(config, run_directory),
            profile=config.profile,
            settings=settings,
        )
        instance.listen(window.raise_window)
        window.show()
        return app.exec()
    finally:
        instance.release()
