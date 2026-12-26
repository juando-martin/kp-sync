# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``kp-sync gui``: the main window of one profile.

One instance per profile: the first holds ``gui.lock`` in the profile's
runtime directory and listens on ``gui.sock`` beside it; a second start
asks it to show its window and exits. Pages show cached, local state
(:mod:`kp_sync.gui.model`) and never contact an endpoint by themselves.
The window's own state, its size and last page, goes to
``$XDG_CONFIG_HOME/kp-sync/gui.ini`` and nowhere else; a page changes
something only on a button press (a command, a daemon request, or a
Settings save).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
import time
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
from PySide6.QtGui import QAction, QFontDatabase, QIcon, QKeySequence
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QDoubleSpinBox,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStyle,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from kp_sync.gui import model
from kp_sync.gui.style import apply_style, icon, sync_icon
from kp_sync.gui.wizards import Task

#: Milliseconds between two readings of the cached status.
REFRESH = 10_000
#: Seconds between attempts to subscribe while no daemon runs.
RESUBSCRIBE = 5.0
#: Activity lines kept (in memory only).
ACTIVITY_LINES = 500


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


class EventWatcher(QObject):
    """Follows the daemon's events in a thread.

    ``subscribe`` returns an iterable subscription with ``close`` (a
    ``kp_sync.daemon.client.Subscription``); it must never start a
    daemon. While none runs, it is tried again every ``RESUBSCRIBE``
    seconds. ``event`` brings each event to the window; ``connected``
    says when the stream starts or ends.
    """

    event = Signal(object)
    connected = Signal(bool)

    def __init__(self, subscribe, *, retry: float | None = None):
        super().__init__()
        self._subscribe = subscribe
        self._retry = RESUBSCRIBE if retry is None else retry
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._current = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                subscription = self._subscribe()
            except Exception:  # no daemon, or one that predates events
                self._stop.wait(self._retry)
                continue
            with self._lock:
                if self._stop.is_set():
                    subscription.close()
                    return
                self._current = subscription
            self.connected.emit(True)
            try:
                for item in subscription:
                    self.event.emit(item)
            except Exception:  # a broken stream ends like a stopped one
                pass
            finally:
                with self._lock:
                    self._current = None
                subscription.close()
            self.connected.emit(False)
            self._stop.wait(self._retry)

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        with self._lock:
            if self._current is not None:
                self._current.close()
        if self._thread is not None:
            self._thread.join(timeout)


class Runner(QObject):
    """Runs one daemon request at a time in a thread.

    ``request(command)`` sends it and waits (the daemon shows its own
    dialogs; closing one defers, as from the command line). ``done``
    brings (command, result, error) back to the window; a request while
    one runs is refused, never queued.
    """

    done = Signal(str, object, object)

    def __init__(self, request):
        super().__init__()
        self._request = request
        self._lock = threading.Lock()
        self.busy = False

    def start(self, command: str, **fields) -> bool:
        with self._lock:
            if self.busy:
                return False
            self.busy = True
        threading.Thread(
            target=self._run, args=(command, fields), daemon=True
        ).start()
        return True

    def _run(self, command: str, fields: dict) -> None:
        result = error = None
        try:
            result = self._request(command, **fields)
        except Exception as exc:  # reported, never fatal to the window
            error = str(exc) or type(exc).__name__
        with self._lock:
            self.busy = False
        self.done.emit(command, result, error)


def result_text(command: str, result, error) -> str:
    """One activity line for a finished request."""
    name = {
        "sync": "Sync now",
        "resolve": "Resolve",
        "run": "Open KeePassXC",
        "eject": "Safely remove",
    }.get(command, command)
    if error is not None:
        return tr("{name} failed: {error}").format(name=name, error=error)
    result = result if isinstance(result, dict) else {}
    text = tr("{name}: {action}").format(
        name=name, action=result.get("action", "done")
    )
    if result.get("pending"):
        text += tr(" (a decision is waiting)")
    if result.get("missing"):
        text += tr(" (not reached: {copies})").format(
            copies=", ".join(map(str, result["missing"]))
        )
    return text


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

    #: The page's resizable panes, when it has several (PLAN 33).
    panes: QSplitter | None = None

    def pane(self) -> QVBoxLayout:
        """Start a pane below the previous one, with a divider the user
        can drag; the widgets added to the returned layout go in it."""
        if self.panes is None:
            self.panes = QSplitter(Qt.Orientation.Vertical)
            self.panes.setChildrenCollapsible(False)
            self.panes.setAccessibleName(
                tr("{page} panes").format(page=tr(self.title))
            )
            self.layout_.addWidget(self.panes, 1)
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self.panes.addWidget(widget)
        return layout

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        raise NotImplementedError


class StatusPage(Page):
    """The synchronization state, the last result and any problem."""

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
            ("notes", tr("Note")),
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
        self.keep_in_tray = QCheckBox(
            tr("Keep running in the tray when the window is closed")
        )
        self.keep_in_tray.setEnabled(False)
        self.layout_.addWidget(self.keep_in_tray)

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
            "notes": "\n".join(
                f"{str(note)[:1].upper()}{str(note)[1:]}."
                for note in status.get("notes") or ()
            ),
            "error": snapshot.error or model.newer_history_text(status),
        }
        for key, text in values.items():
            self.fields[key].setText(text)
        for key in ("notes", "error"):
            label = self.form.labelForField(self.fields[key])
            for widget in (label, self.fields[key]):
                widget.setVisible(bool(values[key]))


class CopiesPage(Page):
    """Every persistent copy and the version it last held."""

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
        self.table.setAccessibleName(tr("Copies"))
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.layout_.addWidget(self.table)
        row = QHBoxLayout()
        row.addStretch(1)
        # PLAN 32: a cloud copy no longer used. Machines retire on the
        # Machines page, drives and sessions on theirs.
        self.retire = QPushButton(tr("Retire..."))
        self.retire.setAccessibleName(tr("Retire the cloud copy"))
        self.retire.setEnabled(False)
        row.addWidget(self.retire)
        self.layout_.addLayout(row)
        self.rows: list[dict] = []

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        selected = self.selected()
        self.rows = model.copies(snapshot.status)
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
                for row in self.rows
            ]
        )
        self._reselect(selected)

    def selected(self) -> dict | None:
        rows = {index.row() for index in self.table.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def _reselect(self, selected: dict | None) -> None:
        # By identity: a selection left on a row whose record went
        # would name another copy.
        self.table.clearSelection()
        for index, row in enumerate(self.rows):
            if (
                selected is not None
                and row["identity"] == selected["identity"]
            ):
                self.table.selectRow(index)


class MachinesPage(Page):
    """Hubs in the shared history; a new, joined or other machine."""

    title = "Machines"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "Each machine's own copy (its hub), as the shared "
                    "history last recorded it. A machine can be listed "
                    "more than once when it had another hub ID before "
                    "(an older record, or the host name before a machine "
                    "ID was used)."
                )
            )
        )
        self.table = Table(
            [
                tr("Machine"),
                tr("Hub ID"),
                tr("State"),
                tr("Last synchronized"),
                tr("Version"),
            ]
        )
        self.table.setAccessibleName(tr("Machines"))
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.layout_.addWidget(self.table)
        self.rows: list[dict] = []
        row = QHBoxLayout()
        self.new_database = QPushButton(tr("New database..."))
        self.new_database.setEnabled(False)
        row.addWidget(self.new_database)
        self.join_database = QPushButton(tr("Join existing database..."))
        self.join_database.setEnabled(False)
        row.addWidget(self.join_database)
        row.addStretch(1)
        self.another = QPushButton(tr("Set up another machine..."))
        row.addWidget(self.another)
        # PLAN 32: a machine no longer used (not this one).
        self.retire = QPushButton(tr("Retire..."))
        self.retire.setAccessibleName(tr("Retire the machine"))
        self.retire.setEnabled(False)
        row.addWidget(self.retire)
        self.layout_.addLayout(row)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        selected = self.selected()
        self.rows = model.machines(snapshot.status)
        self.table.fill(
            [
                (
                    [
                        row.get("name"),
                        str(row["identity"]).removeprefix("hub:"),
                        row.get("state"),
                        row.get("synchronized_age"),
                        _short(row.get("version")),
                    ],
                    row["identity"],
                )
                for row in self.rows
            ]
        )
        self._reselect(selected)

    def selected(self) -> dict | None:
        rows = {index.row() for index in self.table.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def _reselect(self, selected: dict | None) -> None:
        # By identity: a selection left on a row whose record went
        # would name another copy.
        self.table.clearSelection()
        for index, row in enumerate(self.rows):
            if (
                selected is not None
                and row["identity"] == selected["identity"]
            ):
                self.table.selectRow(index)


class DecisionsPage(Page):
    """Pending decisions; **Resolve now** asks them again."""

    title = "Pending decisions"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "Questions that could not be answered when they came "
                    "up. Nothing was overwritten meanwhile. Resolve now "
                    "asks them again; closing a question defers it again."
                )
            )
        )
        self.table = Table([tr("Decision"), tr("Reason")])
        self.table.setAccessibleName(tr("Pending decisions"))
        self.layout_.addWidget(self.table)
        row = QHBoxLayout()
        row.addStretch(1)
        self.resolve = QPushButton(tr("Resolve now"))
        self.resolve.setEnabled(False)
        row.addWidget(self.resolve)
        self.layout_.addLayout(row)
        self.count = 0

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        rows = model.decisions(snapshot.status)
        self.count = len(rows)
        self.table.fill([([key, reason], key) for key, reason in rows])


class DrivesPage(Page):
    """Key drives recorded or attached; set up, retire or remove one."""

    title = "Drives"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "Key drives the history records, and those attached "
                    "now. Safely remove synchronizes, then unmounts the "
                    "drive, as kp-sync eject does; nothing is unmounted "
                    "when the sync leaves a decision or a copy unreached."
                )
            )
        )
        self.table = Table(
            [
                tr("Drive"),
                tr("Identity"),
                tr("Attached"),
                tr("State"),
                tr("Last synchronized"),
            ]
        )
        self.table.setAccessibleName(tr("Drives"))
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.layout_.addWidget(self.table)
        row = QHBoxLayout()
        self.new_drive = QPushButton(tr("Set up a new drive..."))
        self.new_drive.setEnabled(False)
        row.addWidget(self.new_drive)
        self.retire = QPushButton(tr("Retire..."))
        self.retire.setEnabled(False)
        row.addWidget(self.retire)
        row.addStretch(1)
        self.remove = QPushButton(tr("Safely remove"))
        self.remove.setEnabled(False)
        row.addWidget(self.remove)
        self.layout_.addLayout(row)
        self.rows: list[dict] = []

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        selected = self.selected()
        self.rows = model.drives(snapshot.status, snapshot.drive_names)
        self.table.fill(
            [
                (
                    [
                        row.get("name"),
                        row.get("technical", ""),
                        tr("yes") if row.get("attached") else tr("no"),
                        row.get("state"),
                        row.get("synchronized_age", ""),
                    ],
                    row["identity"],
                )
                for row in self.rows
            ]
        )
        for index, row in enumerate(self.rows):
            if (
                selected is not None
                and row["identity"] == selected["identity"]
            ):
                self.table.selectRow(index)

    def selected(self) -> dict | None:
        rows = {index.row() for index in self.table.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def attached(self) -> list[dict]:
        return [row for row in self.rows if row.get("attached")]


class SessionsPage(Page):
    """Named SSH sessions: start, stop, and the sessions running now.

    ``sessions`` provides ``read_sessions()``, ``start_session(name)``
    and ``stop_session(name)`` (``None`` leaves the page read-only and
    empty). Reading runs systemctl and reads session records, in a
    thread, whenever the window refreshes.
    """

    title = "SSH sessions"

    def __init__(self, sessions=None):
        super().__init__()
        self.sessions = sessions
        self.layout_.addWidget(
            _plain(
                tr(
                    "Sessions named in [ssh_sessions.NAME] run as user "
                    "services. Their ssh login cannot ask in a terminal: it "
                    "uses your keys, agent or the desktop's askpass helper. "
                    "This window never asks for a password; to type one, "
                    "run kp-sync session TARGET in a terminal."
                )
            )
        )
        pane = self.pane()
        self.configured = Table(
            [tr("Session"), tr("Target"), tr("Mode"), tr("Service")]
        )
        self.configured.setAccessibleName(tr("Configured sessions"))
        self.configured.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.configured.itemSelectionChanged.connect(self.update_buttons)
        pane.addWidget(self.configured)
        row = QHBoxLayout()
        self.add = QPushButton(tr("Add..."))
        self.add.clicked.connect(self.open_add)
        row.addWidget(self.add)
        self.edit = QPushButton(tr("Edit..."))
        self.edit.setAccessibleName(tr("Edit the session"))
        self.edit.clicked.connect(self.open_edit)
        row.addWidget(self.edit)
        self.remove = QPushButton(tr("Remove"))
        self.remove.clicked.connect(self.remove_selected)
        row.addWidget(self.remove)
        row.addStretch(1)
        self.start = QPushButton(tr("Start"))
        self.stop = QPushButton(tr("Stop"))
        for button in (self.start, self.stop):
            button.setEnabled(False)
            row.addWidget(button)
        self.start.clicked.connect(lambda: self.act("start"))
        self.stop.clicked.connect(lambda: self.act("stop"))
        pane.addLayout(row)
        pane = self.pane()
        pane.addWidget(_plain(tr("Running now")))
        self.live = Table(
            [
                tr("Host"),
                tr("Account"),
                tr("Mode"),
                tr("Key expires"),
                tr("Owner"),
            ]
        )
        self.live.setAccessibleName(tr("Running sessions"))
        self.live.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.live.itemSelectionChanged.connect(self.update_buttons)
        pane.addWidget(self.live)
        row = QHBoxLayout()
        self.self_test = QPushButton(tr("Self-test..."))
        self.self_test.clicked.connect(self.open_self_test)
        row.addWidget(self.self_test)
        self.old_records = QPushButton(tr("Old session records..."))
        self.old_records.clicked.connect(self.open_old_records)
        row.addWidget(self.old_records)
        row.addStretch(1)
        self.end = QPushButton(tr("End now"))
        self.end.setEnabled(False)
        self.end.clicked.connect(self.end_selected)
        row.addWidget(self.end)
        pane.addLayout(row)
        self.message = _plain("")
        self.message.setWordWrap(True)
        self.layout_.addWidget(self.message)
        self.rows: list[dict] = []
        self.live_rows: list[dict] = []
        self.dialogs: list = []
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.acting = Task(self)
        self.acting.done.connect(self.acted)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.load()

    def load(self) -> None:
        if self.sessions is None or self.reading.running:
            return
        sessions = self.sessions
        self.reading.start(lambda: sessions.read_sessions())

    def filled(self, data, error) -> None:
        if error:
            self.message.setText(error)
            return
        selected = self.selected()
        self.rows = list(data.get("configured") or ())
        self.configured.fill(
            [
                (
                    [row["name"], row["target"], row["mode"], row["state"]],
                    row["name"],
                )
                for row in self.rows
            ]
        )
        for index, row in enumerate(self.rows):
            if selected is not None and row["name"] == selected["name"]:
                self.configured.selectRow(index)
        chosen = self.selected_live()
        self.live_rows = list(data.get("live") or ())
        self.live.fill(
            [
                (
                    [
                        row["host"],
                        row.get("user") or "",
                        row["mode"],
                        (
                            tr("expired")
                            if row.get("expired")
                            else time.strftime(
                                "%Y-%m-%d %H:%M",
                                time.localtime(row["expires"]),
                            )
                        ),
                        (
                            tr("running")
                            if row.get("owner_alive")
                            else tr("gone")
                        ),
                    ],
                    row["id"],
                )
                for row in self.live_rows
            ]
        )
        for index, row in enumerate(self.live_rows):
            if chosen is not None and row["id"] == chosen["id"]:
                self.live.selectRow(index)
        self.update_buttons()

    def selected(self) -> dict | None:
        rows = {index.row() for index in self.configured.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def selected_live(self) -> dict | None:
        rows = {index.row() for index in self.live.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.live_rows[row] if 0 <= row < len(self.live_rows) else None

    def confirm_end(self, row: dict) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("End a session"),
            tr(
                "End the session on {host} now? Its key stops working at "
                "once; anything the remote side has not saved is lost."
            ).format(host=row["host"]),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def end_selected(self) -> None:
        row = self.selected_live()
        if row is None or self.sessions is None or self.acting.running:
            return
        if not self.confirm_end(row):
            return
        session_id = row["id"]
        sessions = self.sessions
        self.message.setText(
            tr("Ending the session on {host}...").format(host=row["host"])
        )
        self.acting.start(lambda: sessions.end_session(session_id))
        self.update_buttons()

    def open_add(self) -> None:
        if self.sessions is None:
            return
        dialog = self.sessions.add_session_dialog(self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.load()

        dialog.finished.connect(closed)
        dialog.show()

    def open_edit(self) -> None:
        row = self.selected()
        if row is None or self.sessions is None:
            return
        dialog = self.sessions.edit_session_dialog(row, self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.load()

        dialog.finished.connect(closed)
        dialog.show()

    def confirm_remove(self, name: str) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Remove an SSH session"),
            tr(
                "Remove the session {name} from this profile? Its settings "
                "are deleted from the configuration file."
            ).format(name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def remove_selected(self) -> None:
        row = self.selected()
        if row is None or self.sessions is None or self.acting.running:
            return
        if row["state"] not in {"inactive", "failed"}:
            self.message.setText(
                tr("Stop {name} before removing it.").format(name=row["name"])
            )
            return
        if not self.confirm_remove(row["name"]):
            return
        name = row["name"]
        sessions = self.sessions
        self.message.setText(tr("Removing {name}...").format(name=name))
        self.acting.start(lambda: sessions.remove_session(name))
        self.update_buttons()

    def open_old_records(self) -> None:
        if self.sessions is None:
            return
        dialog = self.sessions.retire_sessions_dialog(self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)

        dialog.finished.connect(closed)
        dialog.show()
        dialog.ask()

    def confirm_self_test(self) -> bool:
        """Confirm the authorized_keys change; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("SSH session self-test"),
            tr(
                "Run the localhost SFTP self-test? It temporarily writes a "
                "five-minute key to ~/.ssh/authorized_keys and removes the "
                "key and temporary files afterwards."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def open_self_test(self) -> None:
        if self.sessions is None or not self.confirm_self_test():
            return
        dialog = self.sessions.self_test_dialog(self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)

        dialog.finished.connect(closed)
        dialog.show()
        dialog.ask()

    def update_buttons(self) -> None:
        self.old_records.setEnabled(self.sessions is not None)
        self.self_test.setEnabled(self.sessions is not None)
        self.add.setEnabled(self.sessions is not None)
        chosen = self.selected()
        self.edit.setEnabled(self.sessions is not None and chosen is not None)
        self.remove.setEnabled(
            self.sessions is not None
            and not self.acting.running
            and chosen is not None
            and chosen["state"] in {"inactive", "failed"}
        )
        self.end.setEnabled(
            self.sessions is not None
            and not self.acting.running
            and self.selected_live() is not None
        )
        row = self.selected()
        idle = self.sessions is not None and not self.acting.running
        active = row is not None and row["state"] in {
            "active",
            "activating",
            "reloading",
        }
        self.start.setEnabled(idle and row is not None and not active)
        self.stop.setEnabled(idle and active)

    def act(self, action: str) -> None:
        row = self.selected()
        if row is None or self.sessions is None or self.acting.running:
            return
        name = row["name"]
        function = (
            self.sessions.start_session
            if action == "start"
            else self.sessions.stop_session
        )
        self.message.setText(
            (
                tr("Starting {name}...")
                if action == "start"
                else tr("Stopping {name}...")
            ).format(name=name)
        )
        self.acting.start(lambda: function(name))
        self.update_buttons()

    def acted(self, outcome, error) -> None:
        if error:
            text = error
        elif isinstance(outcome, str):
            text = outcome
        else:
            text = outcome.output or tr("Done.")
        self.message.setText(text)
        self.update_buttons()
        self.load()


RUNNING = {"active", "activating", "reloading", "deactivating"}


class RelaysPage(Page):
    """Relays to a Windows KeePass: settings, users, certificate, and
    the relay's service (PLAN 31).

    ``relays`` provides ``read_relays()``, ``relay_service(action,
    name)``, ``relay_check(name)``, ``relay_log(name)``,
    ``relay_dialog(row, parent)``, ``remove_relay(row)``,
    ``allow_relay_host(row, peer)``, ``relay_users_dialog(row, parent)``
    and ``relay_certificate_dialog(row, parent)`` (``None`` leaves the
    page read-only and empty). Reading contacts nothing: only **Check**
    reaches the intermediary.
    """

    title = "Relays"

    def __init__(self, relays=None):
        super().__init__()
        self.relays = relays
        self.layout_.addWidget(
            _plain(
                tr(
                    "A relay gives a Windows KeePass the database over HTTPS "
                    "and the key file through a share on an intermediary "
                    "reached by ssh. KeePass types a relay user and password "
                    "in its Open URL dialog to save."
                )
            )
        )
        pane = self.pane()
        self.table = Table(
            [
                tr("Relay"),
                tr("Intermediary"),
                tr("Ports"),
                tr("URL path"),
                tr("Service"),
                tr("Certificate"),
                tr("Users"),
            ]
        )
        self.table.setAccessibleName(tr("Configured relays"))
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.itemSelectionChanged.connect(self.update_buttons)
        pane.addWidget(self.table)
        row = QHBoxLayout()
        self.add = QPushButton(tr("Add..."))
        self.add.setAccessibleName(tr("Add a relay"))
        self.add.clicked.connect(lambda: self.open_settings(None))
        self.edit = QPushButton(tr("Edit..."))
        self.edit.setAccessibleName(tr("Edit the relay"))
        self.edit.clicked.connect(lambda: self.open_settings(self.selected()))
        self.remove = QPushButton(tr("Remove"))
        self.remove.setAccessibleName(tr("Remove the relay"))
        self.remove.clicked.connect(self.remove_selected)
        for button in (self.add, self.edit, self.remove):
            row.addWidget(button)
        row.addStretch(1)
        self.start = QPushButton(tr("Start"))
        self.start.setAccessibleName(tr("Start the relay"))
        self.stop = QPushButton(tr("Stop"))
        self.stop.setAccessibleName(tr("Stop the relay"))
        self.start.clicked.connect(lambda: self.act("start"))
        self.stop.clicked.connect(lambda: self.act("stop"))
        row.addWidget(self.start)
        row.addWidget(self.stop)
        pane.addLayout(row)
        row = QHBoxLayout()
        self.users = QPushButton(tr("Users..."))
        self.users.setAccessibleName(tr("The relay's users"))
        self.users.clicked.connect(self.open_users)
        self.certificate = QPushButton(tr("Certificate..."))
        self.certificate.setAccessibleName(tr("The relay's certificate"))
        self.certificate.clicked.connect(self.open_certificate)
        self.check = QPushButton(tr("Check"))
        self.check.setAccessibleName(
            tr("Check the intermediary (contacts it over ssh)")
        )
        self.check.clicked.connect(lambda: self.act("check"))
        self.journal = QPushButton(tr("Journal"))
        self.journal.setAccessibleName(tr("Show the relay's journal"))
        self.journal.clicked.connect(lambda: self.act("journal"))
        for button in (self.users, self.certificate, self.check):
            row.addWidget(button)
        row.addStretch(1)
        row.addWidget(self.journal)
        pane.addLayout(row)
        # PLAN 40: clients the relay refused (not in allowed_hosts),
        # which Windows only reports as a closed connection.
        self.refused_label = _plain(
            tr("Recently refused (not in the allowed clients):")
        )
        pane.addWidget(self.refused_label)
        self.refused = QListWidget()
        self.refused.setAccessibleName(tr("Addresses the relay refused"))
        self.refused.setMaximumHeight(90)
        self.refused.itemSelectionChanged.connect(self.update_buttons)
        pane.addWidget(self.refused)
        row = QHBoxLayout()
        self.allow = QPushButton(tr("Allow this address..."))
        self.allow.setAccessibleName(
            tr("Add the selected address to the relay's allowed clients")
        )
        self.allow.clicked.connect(self.allow_selected)
        row.addWidget(self.allow)
        row.addStretch(1)
        pane.addLayout(row)
        self.message = _plain("")
        self.message.setWordWrap(True)
        pane.addWidget(self.message)
        pane = self.pane()
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName(tr("Relay output"))
        pane.addWidget(self.output, 1)
        self.rows: list[dict] = []
        self.dialogs: list = []
        self.action = ""
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.acting = Task(self)
        self.acting.done.connect(self.acted)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.load()

    def load(self) -> None:
        if self.relays is None or self.reading.running:
            return
        relays = self.relays
        self.reading.start(lambda: relays.read_relays())

    @staticmethod
    def cells(row: dict) -> tuple[list[object], str]:
        ports = []
        if row.get("https_port"):
            ports.append(f"HTTPS {row['https_port']}")
        if row.get("http_port"):
            ports.append(f"HTTP {row['http_port']}")
        cert = row.get("certificate") or {}
        if cert.get("state") == "ok":
            shown = tr("until {date}").format(date=cert.get("expires", "?"))
            tip = "\n".join(
                [cert.get("subject", ""), *cert.get("names", ())]
            ).strip()
        elif cert.get("state") == "missing":
            shown, tip = tr("missing"), ""
        else:
            shown, tip = tr("unreadable"), cert.get("error", "")
        users = row.get("users")
        state, waits = row.get("state", ""), row.get("waiting")
        if waits:
            state = tr("waiting for the key file")
            tip = "\n".join(filter(None, [waits, tip]))
        return (
            [
                row["name"],
                row.get("host", ""),
                ", ".join(ports),
                row.get("db_path") or "",
                state,
                shown,
                tr("unreadable") if users is None else users,
            ],
            tip or row["name"],
        )

    def filled(self, data, error) -> None:
        if error:
            self.message.setText(error)
            return
        chosen = self.selected()
        self.rows = list(data or ())
        self.table.fill([self.cells(row) for row in self.rows])
        self.table.clearSelection()
        for index, row in enumerate(self.rows):
            if chosen is not None and row["name"] == chosen["name"]:
                self.table.selectRow(index)
        self.update_buttons()

    def selected(self) -> dict | None:
        rows = {index.row() for index in self.table.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def show_refused(self) -> None:
        """The selected relay's recent refusals."""
        row = self.selected()
        chosen = self.refused_peer()
        self.refused.clear()
        for item in (row or {}).get("refused") or ():
            entry = QListWidgetItem(
                tr("{peer}, last {time} ({count} times)").format(
                    peer=item["peer"],
                    time=item["last"].replace("T", " ")[:16],
                    count=item["count"],
                )
            )
            entry.setData(Qt.ItemDataRole.UserRole, item["peer"])
            self.refused.addItem(entry)
            if item["peer"] == chosen:
                entry.setSelected(True)
        shown = self.refused.count() > 0
        for widget in (self.refused_label, self.refused, self.allow):
            widget.setVisible(shown)

    def refused_peer(self) -> str | None:
        items = self.refused.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else None

    def confirm_allow(self, peer: str, name: str) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Allow an address"),
            tr(
                "Add {peer} to the allowed clients of {name}? A client at "
                "that address can then reach the relay; it still needs your "
                "approval or a relay user. A running relay applies it when "
                "restarted."
            ).format(peer=peer, name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def allow_selected(self) -> None:
        row, peer = self.selected(), self.refused_peer()
        if (
            row is None
            or peer is None
            or self.relays is None
            or self.acting.running
            or not self.confirm_allow(peer, row["name"])
        ):
            return
        relays = self.relays
        self.action = "allow"
        self.message.setText(tr("Allowing {peer}...").format(peer=peer))
        self.acting.start(lambda: relays.allow_relay_host(row, peer))
        self.update_buttons()

    def update_buttons(self) -> None:
        present = self.relays is not None
        idle = present and not self.acting.running
        row = self.selected()
        running = row is not None and row.get("state") in RUNNING
        if self.sender() is not self.refused:
            self.show_refused()
        self.allow.setEnabled(idle and self.refused_peer() is not None)
        self.add.setEnabled(present)
        for button in (self.edit, self.users, self.certificate):
            button.setEnabled(present and row is not None)
        self.remove.setEnabled(idle and row is not None and not running)
        self.start.setEnabled(idle and row is not None and not running)
        self.stop.setEnabled(idle and running)
        self.check.setEnabled(idle and row is not None)
        self.journal.setEnabled(idle and row is not None)

    def act(self, action: str) -> None:
        row = self.selected()
        if row is None or self.relays is None or self.acting.running:
            return
        name = row["name"]
        relays = self.relays
        texts = {
            "start": tr("Starting {name}..."),
            "stop": tr("Stopping {name}..."),
            "check": tr("Checking {name}'s intermediary over ssh..."),
            "journal": tr("Reading {name}'s journal..."),
        }

        def work():
            if action == "check":
                return relays.relay_check(name)
            if action == "journal":
                return relays.relay_log(name)
            return relays.relay_service(action, name)

        self.action = action
        self.message.setText(texts[action].format(name=name))
        self.acting.start(work)
        self.update_buttons()

    def acted(self, outcome, error) -> None:
        if error:
            self.message.setText(error)
        elif self.action == "journal":
            self.output.setPlainText(outcome or tr("No messages."))
            self.message.setText(tr("The relay's latest messages."))
        elif isinstance(outcome, str):
            self.message.setText(outcome)
        else:
            self.output.setPlainText(outcome.output or "")
            self.message.setText(
                tr("Done.") if outcome.ok else tr("It failed; see below.")
            )
        self.update_buttons()
        self.load()

    def keep(self, dialog) -> None:
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.load()

        dialog.finished.connect(closed)
        dialog.show()

    def open_settings(self, row) -> None:
        if self.relays is None:
            return
        self.keep(self.relays.relay_dialog(row, self))

    def open_users(self) -> None:
        row = self.selected()
        if row is None or self.relays is None:
            return
        self.keep(self.relays.relay_users_dialog(row, self))

    def open_certificate(self) -> None:
        row = self.selected()
        if row is None or self.relays is None:
            return
        self.keep(self.relays.relay_certificate_dialog(row, self))

    def confirm_remove(self, name: str) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Remove a relay"),
            tr(
                "Remove the relay {name} from this profile? Its settings are "
                "deleted from the configuration file; its certificate, key "
                "and users file stay."
            ).format(name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def remove_selected(self) -> None:
        row = self.selected()
        if row is None or self.relays is None or self.acting.running:
            return
        if row.get("state") in RUNNING:
            self.message.setText(
                tr("Stop {name} before removing it.").format(name=row["name"])
            )
            return
        if not self.confirm_remove(row["name"]):
            return
        relays = self.relays
        self.action = "remove"
        self.message.setText(tr("Removing {name}...").format(name=row["name"]))
        self.acting.start(lambda: relays.remove_relay(row))
        self.update_buttons()


class DoctorPage(Page):
    """On-demand diagnostics and confirmed local repairs."""

    title = "Doctor"

    def __init__(self, doctor=None):
        super().__init__()
        self.doctor = doctor
        self.layout_.addWidget(
            _plain(
                tr(
                    "Run the same diagnostics as kp-sync doctor. Nothing "
                    "is contacted by this page until Check is pressed; "
                    "reading the shared history stores is a separate opt-in."
                )
            )
        )
        row = QHBoxLayout()
        self.history = QCheckBox(tr("Also read the history stores"))
        row.addWidget(self.history)
        row.addStretch(1)
        self.check = QPushButton(tr("Check"))
        self.check.clicked.connect(self.run)
        row.addWidget(self.check)
        self.layout_.addLayout(row)
        self.table = Table(
            [tr("Check"), tr("Level"), tr("Message"), tr("Fix")]
        )
        self.table.setAccessibleName(tr("Doctor checks"))
        self.layout_.addWidget(self.table, 1)
        self.message = _plain("")
        self.layout_.addWidget(self.message)
        self.rows: list[dict] = []
        self.dialogs: list = []
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        pass

    def run(self) -> None:
        if self.doctor is None or self.reading.running:
            return
        doctor = self.doctor
        history = self.history.isChecked()
        self.message.setText(tr("Checking..."))
        self.reading.start(lambda: doctor.doctor_report(history))
        self.update_buttons()

    def filled(self, report, error) -> None:
        self.rows = []
        self.table.setRowCount(0)
        if error:
            self.message.setText(error)
            self.update_buttons()
            return
        order = {"error": 0, "warning": 1, "ok": 2}
        self.rows = sorted(
            (
                dict(check)
                for check in report.get("checks") or ()
                if isinstance(check, dict)
            ),
            key=lambda check: (
                order.get(str(check.get("level")), 3),
                str(check.get("name", "")),
            ),
        )
        self.table.fill(
            [
                (
                    [
                        check.get("name", "?"),
                        check.get("level", "error"),
                        check.get("message", ""),
                        "",
                    ],
                    str(check.get("message", "")),
                )
                for check in self.rows
            ]
        )
        for index, check in enumerate(self.rows):
            if check.get("level") == "ok":
                continue
            arguments = None
            if self.doctor is not None:
                from kp_sync.gui.commands import doctor_fix_arguments

                arguments = doctor_fix_arguments(str(check.get("name", "")))
            if arguments is None:
                continue
            fix = QPushButton(tr("Fix..."))
            fix.clicked.connect(
                lambda _=False, row=dict(check): self.open_fix(row)
            )
            self.table.setCellWidget(index, 3, fix)
        self.message.setText(
            tr("All checks passed.")
            if report.get("ok")
            else tr("Some checks need attention.")
        )
        self.update_buttons()

    def open_fix(self, check: dict) -> None:
        if self.doctor is None:
            return
        dialog = self.doctor.doctor_fix_dialog(check, self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.run()

        dialog.finished.connect(closed)
        dialog.show()

    def update_buttons(self) -> None:
        self.check.setEnabled(
            self.doctor is not None and not self.reading.running
        )
        self.history.setEnabled(
            self.doctor is not None and not self.reading.running
        )


class HistoryPage(Page):
    """Read history and restore only after explicit confirmation."""

    title = "History"

    def __init__(self, history=None):
        super().__init__()
        self.history = history
        self.layout_.addWidget(
            _plain(
                tr(
                    "Read the shared version history and this boot's backups "
                    "only when requested. There is no difference column; "
                    "the command line remains the reference for inspecting "
                    "content changes."
                )
            )
        )
        row = QHBoxLayout()
        # The label takes the row's width: beside a stretch it was
        # squeezed into three lines (live check).
        row.addWidget(
            _plain(
                tr("Versions (newest first: * root, |* one parent, |*< merge)")
            ),
            1,
        )
        self.read_button = QPushButton(tr("Read history"))
        self.read_button.clicked.connect(self.load)
        row.addWidget(self.read_button)
        self.layout_.addLayout(row)
        self.versions = Table(
            [tr("Lane"), tr("Version"), tr("Time"), tr("Host"), tr("Parents")]
        )
        self.versions.setAccessibleName(tr("Retained versions"))
        self.versions.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.versions.itemSelectionChanged.connect(self.version_chosen)
        # Versions, backups and the preview share the height through a
        # splitter the user can drag; the versions get most of it (live
        # check: two rows showed and nothing could be resized).
        self.panes = QSplitter(Qt.Orientation.Vertical)
        self.panes.setChildrenCollapsible(False)
        self.panes.addWidget(self.versions)
        backups_pane = QWidget()
        backups_layout = QVBoxLayout(backups_pane)
        backups_layout.setContentsMargins(0, 0, 0, 0)
        backups_layout.addWidget(_plain(tr("Runtime backups from this boot")))
        self.backups = Table([tr("Backup"), tr("Hash"), tr("Entries")])
        self.backups.setAccessibleName(tr("Runtime backups"))
        self.backups.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.backups.itemSelectionChanged.connect(self.backup_chosen)
        backups_layout.addWidget(self.backups)
        self.panes.addWidget(backups_pane)
        self.layout_.addWidget(self.panes, 1)
        restore_pane = QWidget()
        restore_layout = QVBoxLayout(restore_pane)
        restore_layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem(tr("Merge into the current database"), "merge")
        self.mode.addItem(tr("Replace current content"), "replace")
        self.mode.currentIndexChanged.connect(self.choice_changed)
        row.addWidget(self.mode)
        self.preview = QPushButton(tr("Preview"))
        self.preview.clicked.connect(self.preview_selected)
        row.addWidget(self.preview)
        self.restore = QPushButton(tr("Restore..."))
        self.restore.clicked.connect(self.restore_selected)
        row.addWidget(self.restore)
        self.from_file = QPushButton(tr("Restore from a file..."))
        self.from_file.clicked.connect(self.choose_file)
        row.addWidget(self.from_file)
        restore_layout.addLayout(row)
        self.message = _plain("")
        restore_layout.addWidget(self.message)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName(tr("Restore preview"))
        self.output.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        restore_layout.addWidget(self.output)
        self.panes.addWidget(restore_pane)
        self.panes.setStretchFactor(0, 3)
        self.panes.setStretchFactor(1, 1)
        self.panes.setStretchFactor(2, 1)
        self.version_rows: list[dict] = []
        self.backup_rows: list[dict] = []
        self.file_source: str | None = None
        self.preview_choice: tuple[str, str, str] | None = None
        self.dialogs: list = []
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.previewing = Task(self)
        self.previewing.done.connect(self.previewed)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        pass

    def load(self) -> None:
        if self.history is None or self.reading.running:
            return
        history = self.history
        self.message.setText(tr("Reading history..."))
        self.reading.start(lambda: history.read_history())
        self.update_buttons()

    def filled(self, report, error) -> None:
        self.version_rows = []
        self.backup_rows = []
        self.versions.setRowCount(0)
        self.backups.setRowCount(0)
        if error:
            self.message.setText(error)
            self.update_buttons()
            return
        self.version_rows = list(report.get("versions") or ())
        self.backup_rows = list(report.get("backups") or ())
        self.versions.fill(
            [
                (
                    [
                        (
                            "*"
                            if not row.get("parents")
                            else (
                                "|*<"
                                if len(row.get("parents") or ()) > 1
                                else "|*"
                            )
                        ),
                        _short(row.get("sha")),
                        row.get("time", ""),
                        row.get("host", ""),
                        ", ".join(
                            _short(parent)
                            for parent in row.get("parents") or ()
                        ),
                    ],
                    str(row.get("sha", "")),
                )
                for row in self.version_rows
            ]
        )
        self.backups.fill(
            [
                (
                    [
                        row.get("name", ""),
                        _short(row.get("sha256")),
                        (
                            row.get("entries")
                            if row.get("entries") is not None
                            else tr("unavailable")
                        ),
                    ],
                    str(row.get("name", "")),
                )
                for row in self.backup_rows
            ]
        )
        foreign = list(report.get("foreign") or ())
        self.message.setText(
            tr(
                "{versions} version(s), {backups} backup(s). "
                "{foreign} other database store(s) left out."
            ).format(
                versions=len(self.version_rows),
                backups=len(self.backup_rows),
                foreign=len(foreign),
            )
        )
        self.update_buttons()

    def version_chosen(self) -> None:
        if self.versions.selectedIndexes():
            self.backups.blockSignals(True)
            self.backups.clearSelection()
            self.backups.blockSignals(False)
            self.file_source = None
        self.choice_changed()

    def backup_chosen(self) -> None:
        if self.backups.selectedIndexes():
            self.versions.blockSignals(True)
            self.versions.clearSelection()
            self.versions.blockSignals(False)
            self.file_source = None
        self.choice_changed()

    def choice(self) -> tuple[str, str, str] | None:
        """The source, value and mode Restore would use now."""
        selected = self.selected()
        if selected is None:
            return None
        return selected[0], selected[1], str(self.mode.currentData())

    def choice_changed(self) -> None:
        # A preview shown is always the current choice's.
        self.output.clear()
        self.update_buttons()

    def selected(self) -> tuple[str, str, str] | None:
        if self.file_source is not None:
            return ("file", self.file_source, self.file_source)
        rows = {index.row() for index in self.versions.selectedIndexes()}
        if len(rows) == 1:
            row = rows.pop()
            if 0 <= row < len(self.version_rows):
                value = str(self.version_rows[row]["sha"])
                return ("version", value, _short(value))
        rows = {index.row() for index in self.backups.selectedIndexes()}
        if len(rows) == 1:
            row = rows.pop()
            if 0 <= row < len(self.backup_rows):
                value = str(self.backup_rows[row]["name"])
                return ("backup", value, value)
        return None

    def choose_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            tr("Restore from a file"),
            "",
            tr("KeePass databases (*.kdbx)"),
        )
        if not path:
            return
        self.versions.clearSelection()
        self.backups.clearSelection()
        self.file_source = path
        self.message.setText(tr("Selected file: {path}").format(path=path))
        self.output.clear()
        self.update_buttons()

    def preview_selected(self) -> None:
        selected = self.selected()
        if selected is None or self.history is None or self.previewing.running:
            return
        source, value, _label = selected
        mode = str(self.mode.currentData())
        history = self.history
        self.preview_choice = (source, value, mode)
        self.message.setText(tr("Building the restore preview..."))
        self.previewing.start(
            lambda: history.preview_restore(source, value, mode)
        )
        self.update_buttons()

    def previewed(self, outcome, error) -> None:
        if self.preview_choice != self.choice():
            self.output.clear()
            self.message.setText(
                tr("The choice changed during the preview; preview again.")
            )
            self.update_buttons()
            return
        self.output.setPlainText(
            error if error else (outcome.output or tr("Nothing to change."))
        )
        self.message.setText(
            tr("Preview failed.")
            if error
            else tr("Preview ready. Nothing has been restored.")
        )
        self.update_buttons()

    def confirm_restore(self, source: str, label: str, mode: str) -> bool:
        """First restore question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Restore"),
            tr(
                "Restore {label} from {source} using {mode}? The command "
                "rechecks its inputs and may ask for a safe decision."
            ).format(label=label, source=source, mode=mode),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_replace(self) -> bool:
        """Second confirmation for replacement; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Replace current content"),
            tr(
                "Replacement drops current entries and groups that are not "
                "present in the selected old version or file. Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def restore_selected(self) -> None:
        selected = self.selected()
        if selected is None or self.history is None:
            return
        source, value, label = selected
        mode = str(self.mode.currentData())
        if not self.confirm_restore(source, label, mode):
            return
        if mode == "replace" and not self.confirm_replace():
            return
        text = tr(
            "Restore {label} from {source} using {mode}. Any credential or "
            "merge question is shown by kp-sync and closing it defers."
        ).format(label=label, source=source, mode=mode)
        dialog = self.history.restore_dialog(source, value, mode, text, self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.load()

        dialog.finished.connect(closed)
        dialog.show()
        dialog.start()

    def update_buttons(self) -> None:
        busy = self.reading.running or self.previewing.running
        self.read_button.setEnabled(self.history is not None and not busy)
        usable = (
            self.history is not None
            and not busy
            and self.selected() is not None
        )
        self.preview.setEnabled(usable)
        self.restore.setEnabled(usable)
        self.from_file.setEnabled(self.history is not None and not busy)


class MaintenancePage(Page):
    """Explicit cleanup and history-repair previews and applies."""

    title = "Maintenance"

    def __init__(self, maintenance=None):
        super().__init__()
        self.maintenance = maintenance
        self.layout_.addWidget(
            _plain(
                tr(
                    "Maintenance contacts the configured history stores "
                    "only when a Preview button is pressed. Apply is always "
                    "limited to the selected preview and can refuse if the "
                    "history changed."
                )
            )
        )
        pane = self.pane()
        row = QHBoxLayout()
        row.addWidget(_plain(tr("Obsolete base cleanup")))
        row.addStretch(1)
        self.cleanup_read = QPushButton(tr("Preview cleanup"))
        self.cleanup_read.clicked.connect(self.preview_cleanup)
        row.addWidget(self.cleanup_read)
        pane.addLayout(row)
        self.cleanup = Table(
            [
                tr("Scope"),
                tr("Candidates"),
                tr("Bytes"),
                tr("Blocked"),
                tr("Errors"),
            ]
        )
        self.cleanup.setAccessibleName(tr("Cleanup scopes"))
        self.cleanup.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.cleanup.itemSelectionChanged.connect(self.selection_changed)
        pane.addWidget(self.cleanup)
        row = QHBoxLayout()
        self.writers_paused = QCheckBox(
            tr("Other machines' kp-sync is paused for this operation")
        )
        self.writers_paused.setAccessibleName(tr("Paused for the cleanup"))
        self.writers_paused.stateChanged.connect(self.update_buttons)
        row.addWidget(self.writers_paused)
        row.addStretch(1)
        self.cleanup_apply = QPushButton(tr("Apply cleanup..."))
        self.cleanup_apply.clicked.connect(self.apply_cleanup)
        row.addWidget(self.cleanup_apply)
        pane.addLayout(row)
        pane = self.pane()
        row = QHBoxLayout()
        row.addWidget(_plain(tr("Missing-base history repair")))
        row.addStretch(1)
        self.repair_read = QPushButton(tr("Preview repair"))
        self.repair_read.clicked.connect(self.preview_repair)
        row.addWidget(self.repair_read)
        pane.addLayout(row)
        self.repair = Table(
            [
                tr("Version"),
                tr("Missing from"),
                tr("Available from"),
                tr("Recoverable"),
            ]
        )
        self.repair.setAccessibleName(tr("Versions needing repair"))
        pane.addWidget(self.repair)
        row = QHBoxLayout()
        # Its own confirmation: one for cleanup must not enable repair.
        self.repair_paused = QCheckBox(
            tr("Other machines' kp-sync is paused for this operation")
        )
        self.repair_paused.setAccessibleName(tr("Paused for the repair"))
        self.repair_paused.stateChanged.connect(self.update_buttons)
        row.addWidget(self.repair_paused)
        row.addStretch(1)
        self.repair_apply = QPushButton(tr("Apply repair..."))
        self.repair_apply.clicked.connect(self.apply_repair)
        row.addWidget(self.repair_apply)
        pane.addLayout(row)
        self.message = _plain("")
        self.layout_.addWidget(self.message)
        self.cleanup_rows: list[tuple[str, dict]] = []
        self.repair_report: dict | None = None
        self.dialogs: list = []
        self.cleanup_task = Task(self)
        self.cleanup_task.done.connect(self.cleanup_previewed)
        self.repair_task = Task(self)
        self.repair_task.done.connect(self.repair_previewed)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        pass

    def preview_cleanup(self) -> None:
        if self.maintenance is None or self.cleanup_task.running:
            return
        maintenance = self.maintenance
        self.message.setText(tr("Previewing cleanup..."))
        self.cleanup_task.start(maintenance.cleanup_preview)
        self.update_buttons()

    def cleanup_previewed(self, report, error) -> None:
        self.cleanup_rows = []
        self.cleanup.setRowCount(0)
        if error:
            self.message.setText(error)
            self.update_buttons()
            return
        errors = list(report.get("errors") or ())
        stores = report.get("stores") or {}
        self.cleanup_rows = []
        for name, item in sorted(stores.items()):
            row = dict(item)
            row["_errors"] = [
                str(reason)
                for reason in errors
                if str(reason).startswith(f"{name}:")
            ]
            self.cleanup_rows.append((name, row))
        self.cleanup.fill(
            [
                (
                    [
                        name,
                        len(item.get("candidates") or ()),
                        item.get("candidate_bytes", 0),
                        "; ".join(
                            str(reason) for reason in item.get("blocked") or ()
                        ),
                        "; ".join(
                            str(reason) for reason in item.get("_errors") or ()
                        ),
                    ],
                    "; ".join(item.get("candidates") or ()),
                )
                for name, item in self.cleanup_rows
            ]
        )
        self.writers_paused.setChecked(False)
        self.message.setText(
            tr(
                "{scopes} cleanup scope(s); {errors} reported error(s)."
            ).format(scopes=len(self.cleanup_rows), errors=len(errors))
        )
        self.update_buttons()

    def preview_repair(self) -> None:
        if self.maintenance is None or self.repair_task.running:
            return
        maintenance = self.maintenance
        self.message.setText(tr("Previewing history repair..."))
        self.repair_task.start(maintenance.repair_history_preview)
        self.update_buttons()

    def repair_previewed(self, report, error) -> None:
        self.repair_report = None
        self.repair.setRowCount(0)
        if error:
            self.message.setText(error)
            self.update_buttons()
            return
        self.repair_report = report
        versions = report.get("versions") or {}
        self.repair.fill(
            [
                (
                    [
                        _short(sha),
                        ", ".join(map(str, item.get("missing_from") or ())),
                        ", ".join(map(str, item.get("available_from") or ())),
                        tr("yes") if item.get("recoverable") else tr("no"),
                    ],
                    str(sha),
                )
                for sha, item in sorted(versions.items())
            ]
        )
        self.repair_paused.setChecked(False)
        self.message.setText(
            tr(
                "{versions} version(s) need attention; "
                "{blocked} blocker(s)."
            ).format(
                versions=len(versions),
                blocked=len(report.get("blocked") or ()),
            )
        )
        self.update_buttons()

    def cleanup_selected(self) -> tuple[str, dict] | None:
        rows = {index.row() for index in self.cleanup.selectedIndexes()}
        if len(rows) != 1:
            return None
        row = rows.pop()
        return (
            self.cleanup_rows[row]
            if 0 <= row < len(self.cleanup_rows)
            else None
        )

    def selection_changed(self) -> None:
        self.writers_paused.setChecked(False)
        self.update_buttons()

    def confirm_cleanup(self, scope: str) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Apply cleanup"),
            tr(
                "Delete the previewed obsolete bases in {scope}? The "
                "command rechecks the history immediately before each "
                "deletion."
            ).format(scope=scope),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_repair(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Repair history"),
            tr(
                "Repair recoverable bases and remove versions whose base "
                "exists nowhere? Other machines' kp-sync must remain "
                "paused throughout."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def apply_cleanup(self) -> None:
        selected = self.cleanup_selected()
        if (
            selected is None
            or not self.maintenance
            or not self.cleanup_apply.isEnabled()
            or not self.confirm_cleanup(selected[0])
        ):
            return
        scope, item = selected
        # Rows are keyed by identity; --store takes the configured name.
        target = "runtime" if scope == "runtime" else item.get("endpoint")
        if not target:
            self.message.setText(
                tr("{scope} has no configured endpoint name.").format(
                    scope=scope
                )
            )
            return
        label = tr("Apply cleanup to {scope} ({count} candidate(s)).").format(
            scope=scope, count=len(item.get("candidates") or ())
        )
        dialog = self.maintenance.cleanup_apply_dialog(target, label, self)
        self._show_apply(dialog, self.preview_cleanup)

    def apply_repair(self) -> None:
        if (
            not self.maintenance
            or not self.repair_apply.isEnabled()
            or not self.confirm_repair()
        ):
            return
        label = tr(
            "Repair {count} version(s). Other machines' kp-sync is confirmed "
            "paused."
        ).format(count=len((self.repair_report or {}).get("versions") or {}))
        dialog = self.maintenance.repair_history_apply_dialog(label, self)
        self._show_apply(dialog, self.preview_repair)

    def _show_apply(self, dialog, refresh) -> None:
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            refresh()

        dialog.finished.connect(closed)
        dialog.show()
        dialog.start()

    def update_buttons(self) -> None:
        busy = self.cleanup_task.running or self.repair_task.running
        self.cleanup_read.setEnabled(self.maintenance is not None and not busy)
        self.repair_read.setEnabled(self.maintenance is not None and not busy)
        selected = self.cleanup_selected()
        cleanup_ready = bool(selected)
        if selected is not None:
            scope, item = selected
            cleanup_ready = (
                bool(item.get("candidates"))
                and not item.get("blocked")
                and not item.get("_errors")
                and (scope == "runtime" or self.writers_paused.isChecked())
            )
        self.cleanup_apply.setEnabled(
            self.maintenance is not None and not busy and cleanup_ready
        )
        repair = self.repair_report or {}
        self.repair_apply.setEnabled(
            self.maintenance is not None
            and not busy
            and bool(repair.get("versions"))
            and not repair.get("blocked")
            and self.repair_paused.isChecked()
        )


class UpgradePage(Page):
    """Preview a PyPI upgrade and confirm the production deployment."""

    title = "Upgrade"

    def __init__(self, upgrade=None):
        super().__init__()
        self.upgrade = upgrade
        self.layout_.addWidget(
            _plain(
                tr(
                    "Check contacts PyPI only when pressed. Upgrade stops "
                    "the daemon, installs the selected release, refreshes "
                    "the units and restarts the daemon after all kp-sync "
                    "refusals have cleared."
                )
            )
        )
        form = QFormLayout()
        self.installed = _plain("")
        self.newest = _plain("")
        self.extras = _plain("")
        for label, field in (
            (tr("Installed"), self.installed),
            (tr("Available"), self.newest),
            (tr("Optional extras to keep"), self.extras),
        ):
            form.addRow(label, field)
        self.sha256 = QLineEdit()
        self.sha256.setAccessibleName(tr("Optional expected SHA-256"))
        self.sha256.setPlaceholderText(tr("optional 64-hex checksum"))
        self.sha256.textChanged.connect(self.update_buttons)
        form.addRow(tr("SHA-256 from another source (optional)"), self.sha256)
        self.layout_.addLayout(form)
        row = QHBoxLayout()
        self.check = QPushButton(tr("Check"))
        self.check.clicked.connect(self.check_now)
        row.addWidget(self.check)
        row.addStretch(1)
        self.apply = QPushButton(tr("Upgrade..."))
        self.apply.clicked.connect(self.apply_now)
        row.addWidget(self.apply)
        self.layout_.addLayout(row)
        self.refusals = QPlainTextEdit()
        self.refusals.setReadOnly(True)
        self.refusals.setAccessibleName(tr("Upgrade refusals"))
        self.layout_.addWidget(self.refusals, 1)
        self.message = _plain("")
        self.layout_.addWidget(self.message)
        self.report: dict | None = None
        self.dialogs: list = []
        self.reading = Task(self)
        self.reading.done.connect(self.checked)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        pass

    def check_now(self) -> None:
        if self.upgrade is None or self.reading.running:
            return
        upgrade = self.upgrade
        self.message.setText(tr("Checking PyPI and current use..."))
        self.reading.start(upgrade.upgrade_check)
        self.update_buttons()

    def checked(self, report, error) -> None:
        self.report = None if error else report
        if error:
            self.message.setText(error)
            self.refusals.setPlainText("")
            self.update_buttons()
            return
        self.installed.setText(str(report.get("installed", "?")))
        self.newest.setText(str(report.get("newest", "?")))
        self.extras.setText(
            ", ".join(report.get("extras") or ()) or tr("none")
        )
        reasons = list(report.get("refusals") or ())
        self.refusals.setPlainText(
            "\n".join(f"- {reason}" for reason in reasons)
            if reasons
            else tr("No current refusal.")
        )
        action = report.get("action")
        self.message.setText(
            {
                "upgrade": tr("The release can be installed."),
                "current": tr("This installation is current."),
                "newer-installed": tr("The installed release is newer."),
                "unsupported": tr(
                    "The requested release needs manual update."
                ),
            }.get(action, tr("The upgrade decision is available."))
        )
        self.update_buttons()

    def valid_hash(self) -> bool:
        value = self.sha256.text().strip()
        return not value or re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None

    def confirm_upgrade(self, version: str) -> bool:
        """Production-deployment confirmation; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Upgrade"),
            tr(
                "Install kp-sync {version} with the current extras? This "
                "stops and restarts this profile's daemon and refreshes "
                "its units."
            ).format(version=version),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def apply_now(self) -> None:
        report = self.report
        if (
            report is None
            or not report.get("can_upgrade")
            or report.get("refusals")
            or not self.valid_hash()
        ):
            return
        version = str(report.get("newest", "?"))
        if not self.confirm_upgrade(version):
            return
        checksum = self.sha256.text().strip() or None
        dialog = self.upgrade.upgrade_dialog(version, checksum, self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)

        dialog.finished.connect(closed)
        dialog.show()
        dialog.start()

    def update_buttons(self) -> None:
        busy = self.reading.running
        self.check.setEnabled(self.upgrade is not None and not busy)
        report = self.report or {}
        self.apply.setEnabled(
            self.upgrade is not None
            and not busy
            and bool(report.get("can_upgrade"))
            and not report.get("refusals")
            and self.valid_hash()
        )


#: Per record kind: what it is called, the label of its key (None: it
#: has none) and what the JSON holds, with an example.
_RECORD_TEXT = {
    "endpoints": (
        "endpoint",
        None,
        "A copy of the database kp-sync keeps in step: a file, an rclone "
        "remote or a pair of commands. Fields left empty keep their "
        "default, shown in grey; * marks the required ones "
        "(kp-sync-config(5), ENDPOINTS).",
    ),
    "apps": (
        "application",
        "Application name (its [apps.NAME] table)",
        "An application kp-sync run starts. keepassxc and keepass-legacy "
        "are predefined: fields left empty keep their values "
        "(kp-sync-config(5), [apps.NAME]).",
    ),
    "aliases": (
        "drive alias",
        "Drive identity (SERIAL:FS_UUID, as the Drives page shows it)",
        "The name shown for that drive.",
    ),
}


def _record_fields(kind: str):
    from kp_sync.gui import forms

    return {
        "endpoints": forms.ENDPOINT,
        "apps": forms.APP,
        "aliases": forms.ALIAS,
    }[kind]


class SettingsPage(Page):
    """Validated scalar and table configuration editing."""

    title = "Settings"

    def __init__(self, settings=None):
        super().__init__()
        self.settings = (
            settings if hasattr(settings, "settings_values") else None
        )
        self.layout_.addWidget(
            _plain(
                tr(
                    "Unknown TOML keys and comments stay as they are. "
                    "Changes are validated as a whole before the profile "
                    "file is replaced. [access], [relays] and "
                    "[ssh_sessions] are not editable here."
                )
            )
        )
        self.tabs = QTabWidget()
        self.layout_.addWidget(self.tabs, 1)
        self.controls: dict[tuple[str, str], QWidget] = {}
        from kp_sync.gui.settings import SCALARS

        for section, fields in SCALARS.items():
            page = QWidget()
            form = QFormLayout(page)
            for setting in fields:
                control = self._control(setting)
                self.controls[(section, setting.key)] = control
                form.addRow(setting.label, control)
            self.tabs.addTab(page, section.capitalize())
        # The three tables share the tab with dividers between them,
        # remembered as this page's panes (PLAN 33).
        self.panes = QSplitter(Qt.Orientation.Vertical)
        self.panes.setChildrenCollapsible(False)
        self.panes.setAccessibleName(tr("Settings tables"))

        def table_pane():
            widget = QWidget()
            layout = QVBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            self.panes.addWidget(widget)
            return layout

        self.endpoint_table = self._add_table(
            table_pane(),
            "Endpoints",
            ("Name", "Type", "Enabled", "Destination"),
            "endpoints",
        )
        self.app_table = self._add_table(
            table_pane(), "Applications", ("Name", "Command"), "apps"
        )
        self.alias_table = self._add_table(
            table_pane(), "Drive aliases", ("Identity", "Name"), "aliases"
        )
        self.tabs.addTab(self.panes, tr("Tables"))
        row = QHBoxLayout()
        row.addStretch(1)
        self.save = QPushButton(tr("Save settings"))
        self.save.clicked.connect(self.save_now)
        row.addWidget(self.save)
        self.layout_.addLayout(row)
        self.message = _plain("")
        self.layout_.addWidget(self.message)
        self.values: dict = {}
        self.tables: dict = {}
        self.dialogs: list = []
        self.applying = False
        self.loaded = False
        self.reading = Task(self)
        self.reading.done.connect(self.loaded_now)
        self.saving = Task(self)
        self.saving.done.connect(self.saved)
        self.after = Task(self)
        self.after.done.connect(self.after_saved)
        self.restarting = Task(self)
        self.restarting.done.connect(self.restarted)
        self.table_reading = Task(self)
        self.table_reading.done.connect(self.tables_loaded)
        # A save that finished while a read ran: read once more.
        self.read_tables_again = False
        # A save's outcome stays shown when the page reads the file
        # again.
        self.keep_message = False
        self.update_buttons()

    def _control(self, setting):
        if setting.kind == "bool":
            control = QCheckBox()
        elif setting.kind == "choice":
            control = QComboBox()
            for value in setting.choices:
                control.addItem(value, value)
        elif setting.kind == "int":
            control = QSpinBox()
            control.setRange(
                int(setting.minimum or 0),
                int(setting.maximum or 2_147_483_647),
            )
        elif setting.kind == "float":
            control = QDoubleSpinBox()
            control.setDecimals(4)
            control.setRange(
                float(setting.minimum or 0),
                float(setting.maximum or 1_000_000_000),
            )
        else:
            control = QLineEdit()
            if setting.key == "key_file":
                control.setPlaceholderText(
                    tr("empty: no key file, the password alone opens it")
                )
        control.setAccessibleName(setting.label)
        return control

    def _add_table(self, layout, title, columns, kind):
        row = QHBoxLayout()
        row.addWidget(_plain(tr(title)))
        row.addStretch(1)
        add = QPushButton(tr("Add..."))
        edit = QPushButton(tr("Edit..."))
        remove = QPushButton(tr("Remove"))
        add.clicked.connect(lambda: self.edit_record(kind))
        edit.clicked.connect(lambda: self.edit_record(kind, selected=True))
        remove.clicked.connect(lambda: self.remove_record(kind))
        row.addWidget(add)
        row.addWidget(edit)
        row.addWidget(remove)
        layout.addLayout(row)
        table = Table([tr(column) for column in columns])
        table.setAccessibleName(tr(title))
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(table)
        setattr(self, f"{kind}_add", add)
        setattr(self, f"{kind}_edit", edit)
        setattr(self, f"{kind}_remove", remove)
        return table

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        if not self.loaded and self.settings is not None:
            self.load()

    def load(self) -> None:
        if self.settings is None or self.reading.running:
            return
        settings = self.settings
        self.reading.start(settings.settings_values)
        self.update_buttons()

    def loaded_now(self, data, error) -> None:
        if error:
            self.keep_message = False
            self.message.setText(error)
            self.update_buttons()
            return
        self.values, self.tables = data
        self.loaded = True
        from kp_sync.gui.settings import SCALARS

        for section, fields in SCALARS.items():
            for setting in fields:
                control = self.controls[(section, setting.key)]
                value = self.values[section][setting.key]
                if setting.kind == "bool":
                    control.setChecked(bool(value))
                elif setting.kind == "choice":
                    control.setCurrentText(str(value))
                elif setting.kind in {"int", "float"}:
                    control.setValue(value)
                elif setting.kind == "text_or_json" and isinstance(
                    value, list
                ):
                    control.setText(json.dumps(value))
                else:
                    control.setText(str(value))
        self.fill_tables()
        if self.keep_message:
            self.keep_message = False
        else:
            self.message.setText(tr("Settings loaded."))
        self.update_buttons()

    def reload_tables(self) -> None:
        """Show the tables as the file is now; scalar controls (maybe
        edited, not saved) are left alone."""
        if self.settings is None:
            return
        if self.table_reading.running:
            # It may have read the file before this save wrote it.
            self.read_tables_again = True
            return
        self.table_reading.start(self.settings.settings_values)

    def tables_loaded(self, data, error) -> None:
        if self.read_tables_again:
            self.read_tables_again = False
            self.reload_tables()
        if error:
            self.message.setText(error)
            return
        self.tables = data[1]
        self.fill_tables()

    def fill_tables(self) -> None:
        endpoints = self.tables.get("endpoints") or []
        self.endpoint_table.fill(
            [
                (
                    [
                        item.get("name", ""),
                        item.get("type", ""),
                        item.get("enabled", True),
                        item.get("remote")
                        or item.get("path")
                        or item.get("source")
                        or "",
                    ],
                    json.dumps(item, sort_keys=True),
                )
                for item in endpoints
            ]
        )
        apps = self.tables.get("apps") or {}
        self.app_table.fill(
            [
                (
                    [name, " ".join(value.get("command") or ())],
                    json.dumps(value),
                )
                for name, value in sorted(apps.items())
            ]
        )
        aliases = self.tables.get("aliases") or {}
        self.alias_table.fill(
            [
                ([identity, name], identity)
                for identity, name in sorted(aliases.items())
            ]
        )

    def scalar_updates(self) -> dict:
        from kp_sync.gui.settings import SCALARS

        result: dict[str, dict] = {}
        for section, fields in SCALARS.items():
            result[section] = {}
            for setting in fields:
                control = self.controls[(section, setting.key)]
                if setting.kind == "bool":
                    value = control.isChecked()
                elif setting.kind == "choice":
                    value = control.currentData()
                elif setting.kind == "int":
                    value = int(control.value())
                elif setting.kind == "float":
                    value = float(control.value())
                elif setting.kind == "text_or_json":
                    text = control.text()
                    if text.lstrip().startswith("["):
                        try:
                            value = json.loads(text)
                        except ValueError as exc:
                            self.message.setText(
                                tr("Invalid GUI command JSON: {error}").format(
                                    error=exc
                                )
                            )
                            return None
                    else:
                        value = text
                else:
                    value = control.text()
                if value != self.values.get(section, {}).get(setting.key):
                    result[section][setting.key] = value
        return result

    def save_now(self) -> None:
        if self.settings is None or self.applying:
            return
        self.applying = True
        self.message.setText(tr("Validating and saving..."))
        settings = self.settings
        values = self.scalar_updates()
        if values is None:
            self.applying = False
            self.update_buttons()
            return
        if not any(values.values()):
            self.applying = False
            self.message.setText(tr("No settings changed."))
            self.update_buttons()
            return
        self.saving.start(lambda: settings.save_settings_scalars(values))
        self.update_buttons()

    def saved(self, sentence, error) -> None:
        if error:
            self.applying = False
            self.message.setText(tr("Not saved:") + " " + error)
            self.update_buttons()
            return
        self.reload_tables()
        self.message.setText(tr("Saved."))
        self.after.start(lambda: sentence)

    def after_saved(self, sentence, error) -> None:
        if error:
            self._finish_saved(tr("Saved.") + " " + error)
            return
        if sentence is not None:
            self._finish_saved(tr("Saved.") + " " + sentence)
            return
        if not self.confirm_restart():
            from kp_sync.gui.session_setup import LATER

            self._finish_saved(tr("Saved.") + " " + LATER)
            return
        self.message.setText(tr("Saved. Restarting the daemon..."))
        self.restarting.start(self.settings.restart_settings_daemon)

    def restarted(self, sentence, error) -> None:
        self._finish_saved(tr("Saved.") + " " + (error or sentence))

    def _finish_saved(self, text: str) -> None:
        self.applying = False
        self.message.setText(text)
        # Read again (the next snapshot), keeping this outcome shown.
        self.keep_message = True
        self.loaded = False
        self.update_buttons()

    def confirm_restart(self) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(tr("Settings"))
        box.setText(
            tr("The daemon is idle. Restart it now with the new settings?")
        )
        now = box.addButton(
            tr("Restart now"), QMessageBox.ButtonRole.AcceptRole
        )
        later = box.addButton(tr("Later"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later)
        box.exec()
        return box.clickedButton() is now

    def edit_record(self, kind: str, selected=False) -> None:
        if self.settings is None:
            return
        from kp_sync.gui.wizards import SettingsRecordDialog

        name = None
        initial = {}
        # What the record is now: the save finds it by this in the file,
        # never by its row, which can move while the window is open.
        original = None
        if selected:
            original = self._selected_record(kind)
            if original is None:
                return
            if kind == "endpoints":
                initial = dict(original)
            elif kind == "apps":
                name, content = original
                initial = dict(content)
            else:
                name, content = original
                initial = {"name": content}
        if kind in {"apps", "aliases"}:
            name = name or ""
        if not selected and kind == "aliases":
            initial = {"name": ""}
        # Live check: a bare JSON editor whose "Name" field took a drive
        # identity could not be used without being told how.
        record, name_label, explained = _RECORD_TEXT[kind]
        dialog = SettingsRecordDialog(
            (tr("Edit {record}") if selected else tr("Add {record}")).format(
                record=record
            ),
            initial,
            lambda new_name, value: self.save_record(
                kind, original, new_name, value
            ),
            restart=self.settings.restart_settings_daemon,
            name=name,
            name_label=name_label,
            explained=explained,
            fields=_record_fields(kind),
            parent=self,
        )
        self.dialogs.append(dialog)
        # A bound method: Qt delivers it on this (the GUI) thread.
        dialog.task.done.connect(self.record_saved)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.loaded = False

        dialog.finished.connect(closed)
        dialog.show()

    def record_saved(self, _sentence, error) -> None:
        if not error:
            self.reload_tables()

    def _selected_record(self, kind: str):
        """The selected row's endpoint table, or application's or
        alias's ``(name, content)``; ``None`` unless exactly one row is
        selected."""
        selected = self._table_selected(kind)
        if len(selected) != 1:
            return None
        index = selected[0]
        if kind == "endpoints":
            rows = list(self.tables.get("endpoints") or ())
            return dict(rows[index]) if index < len(rows) else None
        rows = self.tables.get(kind) or {}
        names = sorted(rows)
        if index >= len(names):
            return None
        content = rows[names[index]]
        return names[index], dict(content) if kind == "apps" else content

    def _table_selected(self, kind: str) -> list[int]:
        table = {
            "endpoints": self.endpoint_table,
            "apps": self.app_table,
            "aliases": self.alias_table,
        }[kind]
        return sorted({index.row() for index in table.selectedIndexes()})

    def save_record(self, kind, original, name, value) -> str:
        """Runs in the record window's worker thread: no widget here."""
        return self.settings.save_settings_record(kind, original, name, value)

    def remove_record(self, kind: str) -> None:
        original = self._selected_record(kind)
        if original is None:
            return
        answer = QMessageBox.question(
            self,
            tr("Remove setting"),
            tr("Remove the selected {kind} row?").format(kind=kind),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # The table shows the row until the file no longer has it.
        self.applying = True
        self.message.setText(tr("Removing..."))
        settings = self.settings
        self.saving.start(
            lambda: settings.save_settings_record(
                kind, original, None, None, remove=True
            )
        )

    def update_buttons(self) -> None:
        busy = (
            self.reading.running
            or self.saving.running
            or self.applying
            or self.after.running
            or self.restarting.running
        )
        self.save.setEnabled(
            self.settings is not None and self.loaded and not busy
        )
        for kind in ("endpoints", "apps", "aliases"):
            selected = bool(self._table_selected(kind))
            getattr(self, f"{kind}_add").setEnabled(
                self.settings is not None and self.loaded and not busy
            )
            getattr(self, f"{kind}_edit").setEnabled(
                self.settings is not None
                and self.loaded
                and not busy
                and selected
            )
            getattr(self, f"{kind}_remove").setEnabled(
                self.settings is not None
                and self.loaded
                and not busy
                and selected
            )


class PasswordPage(Page):
    """The password cache and KeePassXC pairing; never the password."""

    title = "Password"

    def __init__(self, credentials=None):
        super().__init__()
        self.credentials = (
            credentials if hasattr(credentials, "keepassxc_status") else None
        )
        self.state = _plain("")
        self.layout_.addWidget(self.state)
        self.layout_.addWidget(
            _plain(
                tr(
                    "The database password is kept in the kernel keyring "
                    "for a while after it is typed, so synchronizations do "
                    "not ask again. This window never reads it. Forget "
                    "removes it and any other copy's password, as kp-sync "
                    "forget does; the next synchronization that needs it "
                    "asks again."
                )
            )
        )
        row = QHBoxLayout()
        row.addStretch(1)
        self.forget = QPushButton(tr("Forget cached passwords"))
        row.addWidget(self.forget)
        self.layout_.addLayout(row)
        self.keepassxc = _plain("")
        self.layout_.addWidget(self.keepassxc)
        row = QHBoxLayout()
        row.addStretch(1)
        self.test_lookup = QPushButton(tr("Test lookup"))
        self.test_lookup.clicked.connect(self.lookup)
        row.addWidget(self.test_lookup)
        self.disconnect = QPushButton(tr("Disconnect KeePassXC"))
        self.disconnect.clicked.connect(self.disconnect_now)
        row.addWidget(self.disconnect)
        self.layout_.addLayout(row)
        self.lookup_message = _plain("")
        self.layout_.addWidget(self.lookup_message)
        self.reading = Task(self)
        self.reading.done.connect(self.status_read)
        self.testing = Task(self)
        self.testing.done.connect(self.lookup_tested)
        self.disconnecting = Task(self)
        self.disconnecting.done.connect(self.disconnected)
        self.status: dict = {
            "configured": False,
            "paired": False,
            "error": None,
        }
        self.layout_.addStretch(1)
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.state.setText(
            {
                True: tr("A password is cached for this profile."),
                False: tr("No password is cached for this profile."),
                None: tr("The keyring could not be checked."),
            }[snapshot.password]
        )
        if self.credentials is not None and not self.reading.running:
            credentials = self.credentials
            self.reading.start(credentials.keepassxc_status)
            self.update_buttons()

    def status_read(self, status, error) -> None:
        if error:
            self.status = {
                "configured": True,
                "paired": False,
                "error": error,
            }
        else:
            self.status = status
        error_text = self.status.get("error")
        if not self.status.get("configured") and self.status.get("paired"):
            text = tr(
                "KeePassXC lookup is not configured, but a local pairing "
                "remains; Disconnect removes it."
            )
        elif not self.status.get("configured"):
            text = tr("KeePassXC lookup is not configured.")
        elif error_text:
            text = tr("KeePassXC pairing state is unreadable: {error}").format(
                error=error_text
            )
        elif self.status.get("paired"):
            text = tr("KeePassXC is paired for this profile and database.")
        else:
            text = tr("KeePassXC is not paired; Test lookup may ask to pair.")
        self.keepassxc.setText(text)
        self.update_buttons()

    def lookup(self) -> None:
        if self.credentials is None or self.testing.running:
            return
        credentials = self.credentials
        self.lookup_message.setText(tr("Checking KeePassXC..."))
        self.testing.start(credentials.keepassxc_test)
        self.update_buttons()

    def lookup_tested(self, report, error) -> None:
        if error:
            self.lookup_message.setText(error)
        else:
            self.lookup_message.setText(
                str(report.get("message", tr("Lookup finished.")))
            )
        self.update_buttons()
        if self.credentials is not None and not self.reading.running:
            self.reading.start(self.credentials.keepassxc_status)

    def confirm_disconnect(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Disconnect KeePassXC"),
            tr(
                "Remove this profile's local KeePassXC pairing? Its browser "
                "authorization must still be revoked inside KeePassXC."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def disconnect_now(self) -> None:
        if (
            self.credentials is None
            or self.disconnecting.running
            or not self.confirm_disconnect()
        ):
            return
        credentials = self.credentials
        self.lookup_message.setText(tr("Removing local pairing..."))
        self.disconnecting.start(credentials.keepassxc_disconnect)
        self.update_buttons()

    def disconnected(self, outcome, error) -> None:
        self.lookup_message.setText(
            error
            if error
            else (outcome.output or tr("Local pairing removed."))
        )
        self.update_buttons()
        if self.credentials is not None and not self.reading.running:
            self.reading.start(self.credentials.keepassxc_status)

    def update_buttons(self) -> None:
        usable = (
            self.credentials is not None
            and not self.testing.running
            and not self.disconnecting.running
        )
        configured = bool(self.status.get("configured"))
        self.test_lookup.setEnabled(usable and configured)
        # A pairing is removable whether or not lookup is configured.
        self.disconnect.setEnabled(
            usable
            and (
                bool(self.status.get("paired"))
                or bool(self.status.get("error"))
            )
        )


class ActivityPage(Page):
    """Lines for the daemon's events and the window's own requests."""

    title = "Activity"

    def __init__(self):
        super().__init__()
        self.layout_.addWidget(
            _plain(
                tr(
                    "What the daemon did while this window was open. Kept "
                    "in memory only; the journal has the full record."
                )
            )
        )
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Activity"))
        self.layout_.addWidget(self.list)

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        pass

    def add(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        # QListWidgetItem text is plain: no markup is interpreted.
        self.list.addItem(f"{stamp}  {line}")
        while self.list.count() > ACTIVITY_LINES:
            self.list.takeItem(0)
        self.list.scrollToBottom()


class DaemonPage(Page):
    """The daemon: running or not, start/stop/restart, its messages.

    ``daemon`` provides ``daemon_state()``, ``daemon_service(action)``,
    ``daemon_refusals()`` (what is in use now, or ``None`` when it is
    not running) and ``daemon_log()`` (``None`` leaves the page empty).
    The journal is read while the page shows and on **Refresh**.
    """

    title = "Daemon"

    def __init__(self, daemon=None):
        super().__init__()
        self.daemon = daemon
        self.layout_.addWidget(
            _plain(
                tr(
                    "The daemon synchronizes in the background and exits "
                    "when idle. Requests, drives, the hub watch and the "
                    "timer start it when their units are enabled; this "
                    "window only shows it and starts it when you ask. "
                    "Stop ends it with a short final sync and leaves "
                    "those triggers on, so it may start again soon; Turn "
                    "off also disables them (kp-sync commands, drive "
                    "hooks and launchers still start it when they need "
                    "it), and Turn on enables them again."
                )
            )
        )
        pane = self.pane()
        self.state = _plain("")
        font = self.state.font()
        font.setBold(True)
        self.state.setFont(font)
        self.state.setAccessibleName(tr("Daemon state"))
        pane.addWidget(self.state)
        self.details = _plain("")
        pane.addWidget(self.details)
        row = QHBoxLayout()
        self.start = QPushButton(tr("Start"))
        self.stop = QPushButton(tr("Stop"))
        self.restart = QPushButton(tr("Restart"))
        self.turn_on = QPushButton(tr("Turn on"))
        self.turn_on.setToolTip(
            tr("Enable its triggers: requests, hub saves and the timer")
        )
        self.turn_off = QPushButton(tr("Turn off"))
        self.turn_off.setToolTip(tr("Disable its triggers and stop it"))
        self.install = QPushButton(tr("Install units"))
        self.remove = QPushButton(tr("Remove units"))
        for button, action in (
            (self.start, "start"),
            (self.stop, "stop"),
            (self.restart, "restart"),
            (self.turn_on, "enable"),
            (self.turn_off, "disable"),
            (self.install, "install"),
            (self.remove, "uninstall"),
        ):
            button.setEnabled(False)
            button.clicked.connect(lambda _=False, a=action: self.act(a))
            row.addWidget(button)
        row.addStretch(1)
        pane.addLayout(row)
        self.debug = QPushButton(tr("Sync now with details"))
        self.debug.clicked.connect(self.debug_sync)
        pane.addWidget(self.debug)
        self.message = _plain("")
        self.message.setWordWrap(True)
        pane.addWidget(self.message)
        pane = self.pane()
        row = QHBoxLayout()
        row.addWidget(_plain(tr("Messages (daemon and sync service)")))
        row.addStretch(1)
        self.refresh = QPushButton(tr("Refresh"))
        self.refresh.clicked.connect(self.load_log)
        row.addWidget(self.refresh)
        pane.addLayout(row)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.log.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        self.log.setAccessibleName(tr("Daemon messages"))
        pane.addWidget(self.log, 1)
        self.info: dict = {}
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.logging = Task(self)
        self.logging.done.connect(self.logged)
        self.asking = Task(self)
        self.asking.done.connect(self.asked)
        self.acting = Task(self)
        self.acting.done.connect(self.acted)
        self.pending: str | None = None
        self.dialogs: list = []
        self.update_buttons()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.load()
        if self.isVisible():
            self.load_log()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.load_log()

    def load(self) -> None:
        if self.daemon is None or self.reading.running:
            return
        daemon = self.daemon
        self.reading.start(lambda: daemon.daemon_state())

    def load_log(self) -> None:
        if self.daemon is None or self.logging.running:
            return
        daemon = self.daemon
        self.logging.start(lambda: daemon.daemon_log())

    def filled(self, info, error) -> None:
        if error:
            self.state.setText(tr("Unknown"))
            self.details.setText(error)
            self.info = {}
            self.update_buttons()
            return
        self.info = info
        running = info.get("running")
        state = info.get("state")
        if running and state not in _SERVICE_UP:
            text = tr("Running outside systemd")
            more = tr(
                "Started by hand (kp-sync daemon): stop it where it runs."
            )
        elif running:
            text = tr("Running")
            more = tr("{unit} is {state}.").format(
                unit=info.get("service"), state=state
            )
        else:
            text = tr("Not running")
            more = (
                tr("A request starts it ({unit} is {state}).")
                if info.get("activation") == "enabled"
                else tr(
                    "Nothing starts it by itself ({unit} is {state}); "
                    "Start does, or kp-sync service enable daemon."
                )
            ).format(unit=info.get("socket"), state=info.get("activation"))
        if info.get("error"):
            more = info["error"]
        self.state.setText(text)
        self.details.setText(more)
        self.update_buttons()

    def logged(self, text, error) -> None:
        bar = self.log.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 2
        keep = bar.value()
        self.log.setPlainText(
            error if error else (text or tr("No messages yet."))
        )
        bar.setValue(bar.maximum() if at_end else keep)

    def update_buttons(self) -> None:
        busy = self.acting.running or self.asking.running
        info = self.info
        usable = (
            self.daemon is not None
            and bool(info)
            and not info.get("error")
            and not busy
        )
        managed = info.get("state") in _SERVICE_UP
        self.start.setEnabled(usable and not info.get("running"))
        self.stop.setEnabled(usable and managed)
        self.restart.setEnabled(usable and managed)
        enabled = info.get("activation") == "enabled"
        self.turn_on.setEnabled(usable and not enabled)
        self.turn_off.setEnabled(usable and (enabled or managed))
        self.install.setEnabled(
            usable and self.info.get("service") is not None
        )
        self.remove.setEnabled(usable and self.info.get("service") is not None)
        self.debug.setEnabled(
            self.daemon is not None and bool(info.get("running"))
        )

    def act(self, action: str) -> None:
        if self.daemon is None or self.acting.running or self.asking.running:
            return
        if action in {"start", "enable"}:
            self._run(action)
            return
        # What is in use now, read outside the window's thread.
        self.pending = action
        daemon = self.daemon
        self.asking.start(lambda: daemon.daemon_refusals())
        self.update_buttons()

    def asked(self, reasons, error) -> None:
        action, self.pending = self.pending, None
        if action is None:
            return
        if error:
            reasons = [error]
        if not self.confirm(action, reasons or []):
            self.update_buttons()
            return
        self._run(action)

    def confirm(self, action: str, reasons: list) -> bool:
        """Last question; No is the default."""
        text = {
            "install": tr("Install the daemon unit files?"),
            "uninstall": tr("Remove the daemon unit files?"),
            "stop": tr("Stop the daemon?"),
            "restart": tr("Restart the daemon?"),
            "disable": tr("Turn the daemon off?"),
        }[action]
        text += (
            " " + tr("This writes only this profile's unit files.")
            if action == "install"
            else ""
        )
        text += (
            " "
            + tr(
                "This removes only this profile's unit files and leaves "
                "desktop entries, configuration and data alone."
            )
            if action == "uninstall"
            else ""
        )
        if action not in {"install", "uninstall"}:
            text += " " + tr("It first finishes with a short final sync.")
        text += " " + (
            tr(
                "Saving the database and the timer no longer start a sync; "
                "kp-sync commands, drive hooks and launchers still start "
                "it when they need it. Turn on undoes this."
            )
            if action == "disable"
            else (
                ""
                if action in {"install", "uninstall"}
                else tr(
                    "Its triggers stay on, so a request can start it again."
                )
            )
        )
        if reasons:
            text += "\n\n" + tr("In use now:") + "\n- " + "\n- ".join(reasons)
        answer = QMessageBox.question(
            self,
            tr("Daemon"),
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _run(self, action: str) -> None:
        daemon = self.daemon
        self.message.setText(
            {
                "start": tr("Starting the daemon..."),
                "stop": tr("Stopping the daemon..."),
                "restart": tr("Restarting the daemon..."),
                "enable": tr("Turning the daemon's triggers on..."),
                "disable": tr("Turning the daemon off..."),
                "install": tr("Installing the daemon units..."),
                "uninstall": tr("Removing the daemon units..."),
            }[action]
        )
        self.acting.start(lambda: daemon.daemon_service(action))
        self.update_buttons()

    def acted(self, outcome, error) -> None:
        if error:
            self.message.setText(error)
        else:
            self.message.setText(outcome.output or tr("Done."))
        self.update_buttons()
        self.load()
        self.load_log()

    def debug_sync(self) -> None:
        if self.daemon is None or self.acting.running:
            return
        dialog = self.daemon.debug_sync_dialog(self)
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)

        dialog.finished.connect(closed)
        dialog.show()
        dialog.start()


#: The service states in which systemd runs the daemon.
_SERVICE_UP = {"active", "activating", "reloading", "deactivating"}


class MainWindow(QMainWindow):
    """Category list on the left, one page per category."""

    def __init__(
        self,
        read,
        *,
        profile: str | None,
        settings: QSettings,
        default_profile: bool | None = None,
        subscribe=None,
        request=None,
        forget=None,
        wizards=None,
        tray: bool = True,
    ):
        super().__init__()
        self.settings = settings
        self.profile = profile
        # Whether this window is the default profile's (config.toml):
        # without --profile, a --config window is not.
        self.default_profile = (
            profile is None if default_profile is None else default_profile
        )
        from kp_sync.gui.about import checkout_revision, checkout_root

        # A checkout says so: not to be taken for the installed release.
        root = checkout_root()
        self.checkout = checkout_revision(root) if root else None
        self.setWindowTitle(
            tr("KeePass sync")
            + (f" ({profile})" if profile else "")  # profile names are plain
            + (
                " - "
                + tr("checkout {revision}").format(revision=self.checkout)
                if self.checkout
                else ""
            )
        )
        self.snapshot = model.Snapshot({}, False)
        self.sync_event: dict | None = None
        self.last_events: dict[str, dict] = {}
        self.state = model.SYNCED
        self.activity = ActivityPage()
        self.decisions = DecisionsPage()
        self.drives = DrivesPage()
        self.password = PasswordPage(wizards)
        self.sessions = SessionsPage(wizards)
        self.relays_page = RelaysPage(wizards)
        self.doctor = DoctorPage(wizards)
        self.history = HistoryPage(wizards)
        self.maintenance = MaintenancePage(wizards)
        self.upgrade_page = UpgradePage(wizards)
        self.settings_page = SettingsPage(wizards)
        self.daemon_page = DaemonPage(wizards)
        self._forget = forget
        self.wizards = wizards
        self.dialogs: list = []
        self.machines = MachinesPage()
        self.copies = CopiesPage()
        self.profile_menu = self.menuBar().addMenu(tr("&Profile"))
        self.profile_menu.aboutToShow.connect(self.fill_profiles)
        self.status_page = StatusPage()
        self.pages: list[Page] = [
            self.status_page,
            self.copies,
            self.machines,
            self.history,
            self.maintenance,
            self.drives,
            self.upgrade_page,
            self.settings_page,
            self.sessions,
            self.relays_page,
            self.daemon_page,
            self.doctor,
            self.decisions,
            self.password,
            self.activity,
        ]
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
            icon(
                "view-refresh", QStyle.StandardPixmap.SP_FileDialogDetailedView
            ),
            tr("Refresh"),
            self,
        )
        self.refresh_action.setShortcut(QKeySequence.StandardKey.Refresh)
        self.refresh_action.setToolTip(
            tr("Read the cached state again (contacts nothing)")
        )
        self.toolbar.addAction(self.refresh_action)
        self.sync_action = QAction(
            icon(
                "emblem-synchronizing", QStyle.StandardPixmap.SP_BrowserReload
            ),
            tr("Sync now"),
            self,
        )
        self.sync_action.setToolTip(tr("Synchronize every reachable copy now"))
        self.toolbar.addAction(self.sync_action)
        self.toolbar.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.runner = Runner(request) if request is not None else None
        if self.runner is not None:
            self.runner.done.connect(self.on_done)
        self.open_keepassxc = QAction(
            icon("keepassxc", QStyle.StandardPixmap.SP_DialogOpenButton),
            tr("Open KeePassXC"),
            self,
        )
        self.open_keepassxc.setToolTip(
            tr("Synchronize, then start KeePassXC as kp-sync run does")
        )
        self.toolbar.addAction(self.open_keepassxc)
        # Toolbar buttons take no keyboard focus: the menu bar (Alt)
        # reaches the same actions from the keyboard.
        self.actions_menu = self.menuBar().addMenu(tr("&Actions"))
        for action in (
            self.refresh_action,
            self.sync_action,
            self.open_keepassxc,
        ):
            self.actions_menu.addAction(action)
        # PLAN 36: last, as desktops place it.
        self.help_menu = self.menuBar().addMenu(tr("&Help"))
        self.documentation_action = QAction(tr("&Documentation"), self)
        self.documentation_action.setShortcut(
            QKeySequence.StandardKey.HelpContents
        )
        self.documentation_action.setToolTip(
            tr("Open kp-sync's documentation in the web browser")
        )
        self.documentation_action.triggered.connect(self.open_documentation)
        self.about_action = QAction(tr("&About kp-sync"), self)
        self.about_action.triggered.connect(self.show_about)
        self.about_qt_action = QAction(tr("About &Qt"), self)
        self.about_qt_action.triggered.connect(
            lambda: QMessageBox.aboutQt(self, tr("About Qt"))
        )
        for action in (
            self.documentation_action,
            self.about_action,
            self.about_qt_action,
        ):
            self.help_menu.addAction(action)
        self.documentation_action.setEnabled(bool(self.documentation_url()))
        self.remove_action = QAction(tr("Safely remove drive"), self)
        self.sync_action.triggered.connect(lambda: self.send("sync"))
        self.decisions.resolve.clicked.connect(lambda: self.send("resolve"))
        # As kp-sync run from a desktop: an open window is raised.
        self.open_keepassxc.triggered.connect(
            lambda: self.send("run", args=[], interactive=True)
        )
        self.drives.remove.clicked.connect(
            lambda: self.remove_drive(self.drives.selected())
        )
        self.drives.table.itemSelectionChanged.connect(self.update_actions)
        self.machines.table.itemSelectionChanged.connect(self.update_actions)
        self.copies.table.itemSelectionChanged.connect(self.update_actions)
        self.machines.retire.clicked.connect(
            lambda: self.open_retire_copy(self.machines.selected())
        )
        self.copies.retire.clicked.connect(
            lambda: self.open_retire_copy(self.copies.selected())
        )
        self.remove_action.triggered.connect(self.remove_from_tray)
        self.password.forget.clicked.connect(self.forget_passwords)
        self.drives.new_drive.clicked.connect(self.open_drive_wizard)
        self.machines.another.clicked.connect(self.open_another_machine)
        self.machines.new_database.clicked.connect(self.open_new_database)
        self.machines.join_database.clicked.connect(self.open_join_database)
        self.drives.retire.clicked.connect(
            lambda: self.open_retire(self.drives.selected())
        )

        self.reader = Reader(read)
        self.reader.done.connect(self.show_snapshot)
        self.refresh_action.triggered.connect(self.reader.request)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.reader.request)
        self.timer.start(REFRESH)

        self.quit_action = QAction(tr("&Quit"), self)
        self.quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.quit_action.triggered.connect(self.quit)
        self.addAction(self.quit_action)
        self.keep_in_tray = QAction(
            tr("Keep running in the tray when the window is closed"), self
        )
        self.keep_in_tray.setCheckable(True)
        self.keep_in_tray.setChecked(
            str(settings.value(self._key("tray"), "false")).lower() == "true"
        )
        self.keep_in_tray.toggled.connect(self._keep_in_tray_changed)
        box = self.status_page.keep_in_tray
        box.setChecked(self.keep_in_tray.isChecked())
        box.setEnabled(tray)
        box.toggled.connect(self.keep_in_tray.setChecked)
        self.keep_in_tray.toggled.connect(box.setChecked)
        self.tray = self._tray() if tray else None

        self.watcher = None
        if subscribe is not None:
            self.watcher = EventWatcher(subscribe)
            self.watcher.event.connect(self.on_event)
            self.watcher.connected.connect(self.on_connected)
            self.watcher.start()

        self.resize(settings.value(self._key("size"), QSize(820, 520)))
        for page in self.pages:
            state = settings.value(self._pane_key(page))
            if page.panes is not None and state is not None:
                # A state from another layout is refused, not applied.
                page.panes.restoreState(state)
        last = settings.value(self._key("page"), 0)
        try:
            last = int(last)
        except (TypeError, ValueError):
            last = 0
        self.categories.setCurrentRow(
            last if 0 <= last < len(self.pages) else 0
        )
        self.reader.request()

    @staticmethod
    def documentation_url() -> str:
        from kp_sync.gui.about import project_info

        # The links only: no need to ask Git for the revision.
        urls = project_info(revision=lambda _root: "")["urls"]
        return urls.get("Documentation") or urls.get("Homepage") or ""

    def open_documentation(self) -> None:
        """Opens the browser only when chosen; nothing else is sent."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        url = self.documentation_url()
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def about_box(self) -> QMessageBox:
        from PySide6 import __version__ as pyside_version

        from kp_sync.gui.about import about_text, project_info

        box = QMessageBox(self)
        box.setWindowTitle(tr("About kp-sync"))
        box.setIconPixmap(self.windowIcon().pixmap(64, 64))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            about_text(
                project_info(
                    revision=(
                        (lambda _root: self.checkout)
                        if self.checkout
                        else None
                    )
                ),
                pyside_version,
            )
        )
        box.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        box.setStandardButtons(QMessageBox.StandardButton.Close)
        return box

    def show_about(self) -> None:
        self.about_box().exec()

    def _key(self, name: str) -> str:
        return f"{self.profile or 'default'}/{name}"

    def _pane_key(self, page) -> str:
        return self._key(f"panes/{type(page).__name__}")

    def _tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(self)
        # Shown before the first status reading: never without an icon
        # (Qt warns, and the tray shows an empty slot), and grey, not a
        # state it does not know yet.
        tray.setIcon(sync_icon(model.OFFLINE))
        tray.setToolTip(
            tr("KeePass sync")
            + (f" ({self.profile})" if self.profile else "")
            + ": "
            + tr("reading the status")
        )
        menu = QMenu(self)
        menu.addAction(self.sync_action)
        menu.addAction(self.open_keepassxc)
        menu.addAction(self.remove_action)
        self.open_action = menu.addAction(tr("Open window"))
        self.open_action.triggered.connect(self.raise_window)
        menu.addAction(self.keep_in_tray)
        menu.addSeparator()
        menu.addAction(self.quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        self.tray_menu = menu
        return tray

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.raise_window()

    def show_snapshot(self, snapshot: model.Snapshot) -> None:
        self.snapshot = snapshot
        for page in self.pages:
            page.show_snapshot(snapshot)
        self.update_state()
        self.update_actions()

    def update_actions(self) -> None:
        idle = self.runner is not None and not self.runner.busy
        self.sync_action.setEnabled(idle)
        self.open_keepassxc.setEnabled(idle)
        self.decisions.resolve.setEnabled(idle and self.decisions.count > 0)
        selected = self.drives.selected()
        self.drives.remove.setEnabled(
            idle and selected is not None and bool(selected.get("attached"))
        )
        self.remove_action.setEnabled(idle and bool(self.drives.attached()))
        self.drives.new_drive.setEnabled(self.wizards is not None)
        self.machines.new_database.setEnabled(self.wizards is not None)
        self.machines.join_database.setEnabled(self.wizards is not None)
        self.drives.retire.setEnabled(
            self.wizards is not None and selected is not None
        )
        machine = self.machines.selected()
        self.machines.retire.setEnabled(
            self.wizards is not None
            and machine is not None
            and machine["identity"] != self.this_hub()
        )
        copy = self.copies.selected()
        self.copies.retire.setEnabled(
            self.wizards is not None
            and copy is not None
            and str(copy["identity"]).startswith("cloud:")
        )
        self.password.forget.setEnabled(
            self._forget is not None and self.snapshot.password is not False
        )

    def send(self, command: str, **fields) -> None:
        """Send a request to the daemon, in a thread, one at a time."""
        if self.runner is None or not self.runner.start(command, **fields):
            return
        self.update_actions()
        self.activity.add(
            {
                "sync": tr("Sync now started"),
                "resolve": tr("Resolving the pending decisions"),
                "run": tr("Opening KeePassXC"),
                "eject": tr("Safely removing a drive"),
            }.get(command, command)
        )

    def confirm_removal(self, name: str) -> bool:
        """Ask before removing a drive; No is the default."""
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self,
            tr("Safely remove drive"),
            tr(
                "Synchronize, then unmount {name}? If the sync leaves a "
                "decision or an unreached copy, nothing is unmounted. "
                "Removing the last key drive also does what unplugging "
                "it does (kp-sync eject)."
            ).format(name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def remove_drive(self, row: dict | None) -> None:
        if row is None or not row.get("attached"):
            return
        if not self.confirm_removal(str(row.get("name"))):
            return
        self.send(
            "eject", drive_id=str(row["identity"]).removeprefix("drive:")
        )

    def remove_from_tray(self) -> None:
        attached = self.drives.attached()
        if len(attached) == 1:
            self.remove_drive(attached[0])
        else:
            self.categories.setCurrentRow(self.pages.index(self.drives))
            self.raise_window()

    def _keep(self, dialog) -> None:
        # Wizards are modeless: the window stays usable; each is kept
        # until it closes, then the pages are read again.
        self.dialogs.append(dialog)

        def closed(_result=None):
            if dialog in self.dialogs:
                self.dialogs.remove(dialog)
            self.reader.request()

        dialog.finished.connect(closed)
        dialog.show()

    def open_another_machine(self) -> None:
        from kp_sync.gui.wizards import AnotherMachineDialog

        self._keep(AnotherMachineDialog(self.profile, self))

    def open_new_database(self) -> None:
        if self.wizards is None:
            return
        self._keep(self.wizards.new_database_wizard(self))

    def open_join_database(self) -> None:
        if self.wizards is None:
            return
        dialog = self.wizards.join_database_dialog(self)
        self._keep(dialog)

    def fill_profiles(self) -> None:
        self.profile_menu.clear()
        if self.wizards is None or not hasattr(self.wizards, "profile_names"):
            self.profile_menu.setEnabled(False)
            return
        self.profile_menu.setEnabled(True)
        try:
            profiles = self.wizards.profile_names()
        except Exception as exc:  # shown in Activity, menu remains usable
            self.activity.add(
                tr("Cannot list profiles: {error}").format(error=exc)
            )
            return
        for name in profiles:
            # None is the default profile (config.toml, no --profile).
            action = self.profile_menu.addAction(
                tr("Default profile") if name is None else name
            )
            action.setCheckable(True)
            action.setChecked(
                self.default_profile if name is None else name == self.profile
            )
            action.triggered.connect(
                lambda _=False, profile=name: self.open_profile(profile)
            )
        if not profiles:
            self.profile_menu.addAction(tr("No profiles found")).setEnabled(
                False
            )
        # A new profile comes with its database: a new one, or one that
        # is in the cloud already (the Machines page's same wizards).
        self.profile_menu.addSeparator()
        self.new_profile_action = self.profile_menu.addAction(
            tr("New profile with a new database...")
        )
        self.new_profile_action.triggered.connect(self.open_new_database)
        self.join_profile_action = self.profile_menu.addAction(
            tr("New profile for an existing database...")
        )
        self.join_profile_action.triggered.connect(self.open_join_database)
        self.fill_entries()

    def fill_entries(self) -> None:
        """This profile's desktop entries (PLAN 38), per user."""
        if not hasattr(self.wizards, "gui_entries"):
            return
        try:
            present = self.wizards.gui_entries()
        except Exception as exc:  # a foreign file: say so, keep the menu
            self.activity.add(
                tr("Cannot read the desktop entries: {error}").format(
                    error=exc
                )
            )
            return
        self.profile_menu.addSeparator()
        self.entry_actions = {}
        for kind, text in (
            ("menu", tr("Show in the applications menu")),
            ("autostart", tr("Start with the desktop session")),
        ):
            action = self.profile_menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(bool(present.get(kind)))
            action.toggled.connect(
                lambda on, kind=kind: self.set_entry(kind, on)
            )
            self.entry_actions[kind] = action

    def set_entry(self, kind: str, on: bool) -> None:
        try:
            text = self.wizards.set_gui_entry(kind, on)
        except Exception as exc:
            text = tr("Desktop entry not changed: {error}").format(error=exc)
        self.activity.add(text)
        self.statusBar().showMessage(text)

    def open_profile(self, profile: str | None) -> None:
        try:
            self.wizards.open_profile(profile)
        except Exception as exc:
            self.activity.add(
                tr("Cannot open profile: {error}").format(error=exc)
            )
            self.statusBar().showMessage(
                tr("Cannot open profile {profile}: {error}").format(
                    profile=profile or tr("Default profile"), error=exc
                )
            )

    def open_drive_wizard(self) -> None:
        if self.wizards is None:
            return
        self._keep(self.wizards.drive_wizard(self))

    def this_hub(self) -> str | None:
        """This machine's hub identity, once (it never changes while
        the window runs)."""
        if not hasattr(self, "_this_hub"):
            try:
                self._this_hub = (
                    self.wizards.this_hub() if self.wizards else None
                )
            except Exception:  # unknown: the preview still refuses it
                self._this_hub = None
        return self._this_hub

    def open_retire_copy(self, row: dict | None) -> None:
        if self.wizards is None or row is None:
            return
        dialog = self.wizards.retire_copy_dialog(str(row["identity"]), self)
        self._keep(dialog)
        dialog.ask()

    def open_retire(self, row: dict | None) -> None:
        if self.wizards is None or row is None:
            return
        dialog = self.wizards.retire_dialog(
            str(row["identity"]).removeprefix("drive:"), self
        )
        self._keep(dialog)
        dialog.ask()

    def forget_passwords(self) -> None:
        if self._forget is None:
            return
        try:
            forgotten = self._forget()
        except Exception as exc:  # reported, never fatal to the window
            text = tr("Forget failed: {error}").format(error=exc)
        else:
            text = (
                tr("Cached passwords forgotten")
                if forgotten
                else tr("No cached password")
            )
        self.activity.add(text)
        self.statusBar().showMessage(text, 10_000)
        self.reader.request()

    def on_done(self, command: str, result, error) -> None:
        text = result_text(command, result, error)
        self.activity.add(text)
        self.statusBar().showMessage(text, 10_000)
        self.update_actions()
        self.reader.request()

    def update_state(self) -> None:
        self.state = model.tray_state(self.snapshot, self.sync_event)
        text = tr(model.STATE_TEXT[self.state])
        self.statusBar().showMessage(text)
        if self.tray is not None:
            # kp-sync's own mark, coloured by state: never KeePassXC's
            # icon alone, which it would be taken for.
            self.tray.setIcon(sync_icon(self.state))
            self.tray.setToolTip(
                tr("KeePass sync")
                + (f" ({self.profile})" if self.profile else "")
                + f": {text}"
            )

    def on_event(self, event: dict) -> None:
        kind = event.get("event")
        for line in model.describe_event(self.last_events.get(kind), event):
            self.activity.add(tr(line))
        self.last_events[kind] = event
        if kind == "sync":
            self.sync_event = event
            self.update_state()
        # Leases, decisions and results change what the pages show.
        self.reader.request()

    def on_connected(self, connected: bool) -> None:
        if connected:
            self.activity.add(tr("Following the daemon"))
        else:
            self.activity.add(tr("The daemon stopped"))
            self.sync_event = None
            self.last_events.clear()
            self.reader.request()

    def raise_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _save(self) -> None:
        self.settings.setValue(self._key("size"), self.size())
        for page in self.pages:
            if page.panes is not None:
                self.settings.setValue(
                    self._pane_key(page), page.panes.saveState()
                )
        self.settings.setValue(self._key("page"), self.categories.currentRow())
        self.settings.sync()

    def _keep_in_tray_changed(self, keep: bool) -> None:
        self.settings.setValue(self._key("tray"), "true" if keep else "false")
        self.settings.sync()

    def all_dialogs(self) -> list:
        return (
            list(self.dialogs)
            + list(self.sessions.dialogs)
            + list(self.doctor.dialogs)
            + list(self.history.dialogs)
            + list(self.maintenance.dialogs)
            + list(self.upgrade_page.dialogs)
            + list(self.daemon_page.dialogs)
            + list(self.settings_page.dialogs)
        )

    def busy_dialog(self):
        """A dialog still applying a change; its result must be seen.

        The Settings page saving counts too (a page, not a dialog).
        """
        for dialog in self.all_dialogs() + [self.settings_page]:
            if getattr(dialog, "_busy", False) or getattr(
                dialog, "applying", False
            ):
                return dialog
        return None

    def closeEvent(self, event) -> None:
        self._save()
        if (
            self.keep_in_tray.isChecked()
            and self.tray is not None
            and self.tray.isVisible()
        ):
            # Asked for: the tray icon stays, closing only hides.
            event.ignore()
            self.hide()
            return
        if not self._may_end():
            event.ignore()
            return
        self._end()
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _may_end(self) -> bool:
        busy = self.busy_dialog()
        if busy is None:
            return True
        # A change is being applied: its window stays, with its result.
        if busy in self.pages:
            # An embedded page: select it, never show() it over another.
            self.categories.setCurrentRow(self.pages.index(busy))
            self.show()
            self.raise_()
            self.activateWindow()
            return False
        busy.show()
        busy.raise_()
        busy.activateWindow()
        return False

    def _end(self) -> None:
        for dialog in self.all_dialogs():
            dialog.close()
        self._shutdown()

    def _shutdown(self) -> None:
        self.timer.stop()
        if self.watcher is not None:
            self.watcher.stop()
        if self.tray is not None:
            self.tray.hide()

    def quit(self) -> None:
        """Save, stop following the daemon and end the GUI.

        Not while a dialog applies a change: that dialog comes forward.
        """
        self._save()
        if not self._may_end():
            return
        self._end()
        self.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()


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


def is_default_profile(config, *, home: Path | None = None) -> bool:
    """Whether ``config`` is the default profile's, ``config.toml``
    (or built-in defaults), not another file given with ``--config``."""
    if config.profile is not None:
        return False
    if config.source is None:
        return True
    home = home or Path(os.environ.get("HOME", "~")).expanduser()
    default = home / ".config" / "kp-sync" / "config.toml"
    return Path(config.source).resolve() == default.resolve()


def daemon_request(config, run_directory):
    """The window's ``request``: one daemon request, waited for.

    A button press, so, like the command line, it may start the daemon.
    ``ui = "gui"``: the daemon asks its questions (passwords included)
    in its own dialogs; nothing secret passes through this process.
    """
    from kp_sync.daemon.client import Client

    def request(command, **fields):
        return Client(config, directory=run_directory).request(
            command, wait=True, ui="gui", **fields
        )

    return request


def application() -> QApplication:
    """The one ``QApplication``, with kp-sync's name and look."""
    app = QApplication.instance()
    if app is None:
        app = QApplication(["kp-sync"])
        app.setApplicationName("kp-sync")
        app.setDesktopFileName("kp-sync-gui")
        apply_style(app)
    return app


#: Seconds ``--tray`` waits for the desktop's tray at login.
TRAY_WAIT = 15


def tray_available(wait: float = 0) -> bool:
    """Whether a system tray exists, waiting up to ``wait`` seconds (at
    login the panel may start after the autostart entries)."""
    import time

    deadline = time.monotonic() + wait
    while not QSystemTrayIcon.isSystemTrayAvailable():
        if time.monotonic() >= deadline:
            return False
        QApplication.processEvents()
        time.sleep(0.25)
    return True


def run(config, run_directory, *, tray: bool = False) -> int:
    """Show the profile's window until it is closed.

    With ``tray`` (``gui --tray``, PLAN 38) only the tray icon shows;
    without a tray the window shows, as a hidden one could not be
    reached.

    Returns:
        0, or 1 when another instance holds the lock and cannot be
        reached.
    """
    import sys

    from kp_sync.gui.start import explained

    with explained():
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
        from kp_sync import drive_names
        from kp_sync.credentials import CredentialProvider
        from kp_sync.daemon.client import Client
        from kp_sync.gui.wizards import Wizards

        names = model.Cached(drive_names.find, model.NAMES_FOR)

        window = MainWindow(
            lambda: model.read_snapshot(
                config, run_directory, drive_names=names
            ),
            profile=config.profile,
            settings=settings,
            default_profile=is_default_profile(config),
            # Only a running daemon: with socket activation, even
            # connecting would start one.
            subscribe=model.only_when_running(
                run_directory,
                lambda: Client(config, directory=run_directory).subscribe(),
            ),
            request=daemon_request(config, run_directory),
            forget=CredentialProvider(config).forget_all,
            wizards=Wizards(config, run_directory),
        )
        instance.listen(window.raise_window)
        in_tray = window.tray is not None and tray_available(
            TRAY_WAIT if tray else 0
        )
        if in_tray:
            window.tray.show()
            app.setQuitOnLastWindowClosed(False)
        if not (tray and in_tray):
            window.show()
        return app.exec()
    finally:
        instance.release()
