# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``kp-sync gui``: the status model and the main window.

The model needs no Qt and runs everywhere; window tests run offscreen
(``tests.test_gui`` sets ``QT_QPA_PLATFORM``) and skip without PySide6.
Names and versions are made up.
"""

import contextlib
import io
import os
import threading
import time
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync import cli
from kp_sync.daemon.client import Client
from kp_sync.gui import model
from tests.test_gui import HAVE_QT, QtCase
from tests.test_upgrade import Base

CURRENT = "a" * 64
OLDER = "b" * 64

STATUS = {
    "action": "unchanged",
    "current": CURRENT,
    "copies": {
        "hub:alpha": {
            "kind": "hub",
            "name": "alpha",
            "state": "unchanged",
            "version": CURRENT,
            "versions_behind": 0,
            "synchronized_age": "2m ago",
        },
        "hub:beta": {
            "kind": "hub",
            "name": "beta",
            "state": "stale",
            "version": OLDER,
            "versions_behind": 1,
            "synchronized_age": "3d ago",
        },
        "cloud:remote:": {
            "kind": "cloud",
            "name": "cloud (remote:)",
            "state": "unchanged",
            "version": CURRENT,
            "versions_behind": 0,
            "synchronized_age": "2m ago",
        },
        "drive:SERIAL1:0000-0001": {
            "kind": "drive",
            "name": "<b>blue</b>",
            "state": "stale",
            "version": OLDER,
            "versions_behind": 1,
            "synchronized_age": "5d ago",
        },
        "session:host:1a2b3c4d": {
            "kind": "session",
            "name": "host (1a2b3c4d)",
            "state": "unchanged",
            "version": CURRENT,
        },
    },
    "summary": {
        "recorded_copies": 4,
        "unfinished_sessions": 0,
        "pending_decisions": 0,
    },
    "cloud": {"cloud:remote:": {"description": "last reached 2m ago"}},
    "leases": {
        "drive:SERIAL2:0000-0002": {"kind": "drive"},
        "drive:SERIAL1:0000-0001": {"kind": "drive"},
        "app:keepassxc": {"kind": "app"},
    },
    "decisions": {},
}


def status(**changes):
    result = {key: value for key, value in STATUS.items()}
    result.update(changes)
    return result


class ModelTest(unittest.TestCase):
    def state(self, sync=None, error=None, **changes):
        return model.tray_state(
            model.Snapshot(status(**changes), True, error), sync
        )

    def test_a_synchronized_profile(self):
        self.assertEqual(self.state(), model.SYNCED)

    def test_a_newer_history_is_a_problem(self):
        newer = {
            "schema_version": 5,
            "at": "2026-12-15T10:00:00+00:00",
            "message": "the history was written by a newer kp-sync",
        }
        self.assertEqual(self.state(newer_history=newer), model.ERROR)
        self.assertEqual(
            model.newer_history_text(status(newer_history=newer)),
            "The last synchronization stopped: the history was written by "
            "a newer kp-sync.",
        )
        self.assertEqual(model.newer_history_text(status()), "")

    def test_states_follow_their_urgency(self):
        decision = {
            "summary": {"pending_decisions": 1},
            "decisions": {"x": {"reason": "review"}},
        }
        cases = [
            # An unanswered question outranks the sync it holds up.
            ({"syncing": True, "waiting": True}, None, None, model.DECISION),
            ({"syncing": True}, {"waiting": True}, None, model.DECISION),
            ({"syncing": True, **decision}, None, None, model.SYNCING),
            ({}, {"syncing": True}, None, model.SYNCING),
            (decision, {"last": {"failed": True}}, None, model.ERROR),
            (decision, None, "unreadable", model.ERROR),
            (
                {"summary": {"hub_unsynced": 1, "pending_decisions": 1}},
                None,
                None,
                model.DECISION,
            ),
            (decision, None, None, model.DECISION),
            (
                {"summary": {"hub_unsynced": 1}, "missing": ["cloud:remote:"]},
                None,
                None,
                model.UNSYNCED,
            ),
            ({"missing": ["cloud:remote:"]}, None, None, model.OFFLINE),
            (
                {"missing": ["drive:SERIAL1:0000-0001"]},
                None,
                None,
                model.SYNCED,
            ),
        ]
        for changes, sync, error, expected in cases:
            with self.subTest(changes=changes, sync=sync, error=error):
                self.assertEqual(self.state(sync, error, **changes), expected)

    def test_copies_leave_sessions_out(self):
        identities = [row["identity"] for row in model.copies(STATUS)]
        self.assertNotIn("session:host:1a2b3c4d", identities)
        self.assertEqual(len(identities), 4)

    def test_machines_are_the_hubs(self):
        self.assertEqual(
            [row["name"] for row in model.machines(STATUS)], ["alpha", "beta"]
        )

    def test_drives_recorded_and_attached(self):
        rows = {row["identity"]: row for row in model.drives(STATUS)}
        self.assertEqual(
            set(rows), {"drive:SERIAL1:0000-0001", "drive:SERIAL2:0000-0002"}
        )
        self.assertTrue(rows["drive:SERIAL1:0000-0001"]["attached"])
        self.assertEqual(rows["drive:SERIAL1:0000-0001"]["state"], "stale")
        self.assertTrue(rows["drive:SERIAL2:0000-0002"]["attached"])
        detached = status(leases={})
        self.assertEqual(
            [row["attached"] for row in model.drives(detached)], [False]
        )

    def test_decisions_give_their_reasons(self):
        self.assertEqual(
            model.decisions(status(decisions={"k": {"reason": "review"}})),
            [("k", "review")],
        )


class EventTextTest(unittest.TestCase):
    def lines(self, previous, event):
        return model.describe_event(previous, event)

    def test_the_first_event_is_the_state_not_a_change(self):
        for event in (
            {"event": "sync", "syncing": True, "last": {"failed": True}},
            {"event": "leases", "leases": [{"name": "app:x", "kind": "app"}]},
            {"event": "decisions", "count": 2},
        ):
            with self.subTest(event=event):
                self.assertEqual(self.lines(None, event), [])

    def test_sync_lines(self):
        idle = {"event": "sync", "syncing": False, "runs": 1, "last": None}
        running = {**idle, "syncing": True}
        self.assertEqual(
            self.lines(idle, running), ["Synchronization started"]
        )
        done = {**idle, "runs": 2, "last": {"run": 2, "action": "committed"}}
        self.assertEqual(
            self.lines(running, done),
            ["Synchronization finished: committed"],
        )
        failed = {**idle, "last": {"run": 3, "failed": True, "dry_run": True}}
        self.assertEqual(
            self.lines(done, failed), ["Synchronization failed (dry run)"]
        )
        self.assertEqual(self.lines(done, done), [])
        waiting = {**running, "waiting": True}
        self.assertEqual(
            self.lines(running, waiting),
            [
                "Synchronization waits for an answer in a window on this "
                "desktop"
            ],
        )
        self.assertEqual(self.lines(waiting, waiting), [])

    def test_lease_lines_name_kind_and_name(self):
        before = {
            "event": "leases",
            "leases": [{"name": "app:keepassxc", "kind": "app"}],
        }
        after = {
            "event": "leases",
            "leases": [{"name": "drive:S:0000-0001", "kind": "drive"}],
        }
        self.assertEqual(
            self.lines(before, after),
            ["drive S:0000-0001 started", "application keepassxc ended"],
        )

    def test_decision_lines(self):
        cases = [
            (0, 1, "1 decision is waiting"),
            (1, 3, "3 decisions are waiting"),
        ]
        cases += [(3, 0, "No decision is waiting")]
        cases += [(0, None, "The pending decisions cannot be read")]
        for before, after, line in cases:
            with self.subTest(before=before, after=after):
                self.assertEqual(
                    self.lines(
                        {"event": "decisions", "count": before},
                        {"event": "decisions", "count": after},
                    ),
                    [line],
                )


def fake_credentials(config):
    from kp_sync.credentials import CredentialProvider
    from tests.test_credentials import FakeKeyring

    return CredentialProvider(config, keyring=FakeKeyring())


def wait_until_listening(test, seconds=5):
    """Wait until the test's daemon answers, never activating one.

    Its socket file appears just before it is private and listens: a
    request that may activate must not meet that moment.
    """
    from kp_sync.daemon.client import ClientError

    def refuse():
        raise AssertionError("a daemon was activated")

    client = Client(test.config, directory=test.run, starter=refuse)
    deadline = time.monotonic() + seconds
    while True:
        try:
            client.request("status", activate=False)
            return
        except ClientError:
            test.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)


class SnapshotTest(Base):
    """Reading the status never starts a daemon."""

    def read(self):
        return model.read_snapshot(
            self.config,
            self.run,
            client=self.client(),
            credentials=fake_credentials(self.config),
        )

    def client(self):
        def refuse():
            raise AssertionError("the GUI started a daemon")

        return Client(self.config, directory=self.run, starter=refuse)

    def test_without_a_daemon_the_cached_status(self):
        snapshot = self.read()
        self.assertFalse(snapshot.daemon)
        self.assertIsNone(snapshot.error)
        self.assertIn("copies", snapshot.status)
        self.assertFalse((self.run / "control.sock").exists())

    def test_a_socket_left_by_a_dead_daemon_starts_nothing(self):
        import socket

        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(self.run / "control.sock"))
        stale.close()
        os.chmod(self.run / "control.sock", 0o600)
        snapshot = self.read()
        self.assertFalse(snapshot.daemon)
        self.assertIsNone(snapshot.error)

    def test_a_socket_held_for_activation_is_not_touched(self):
        # As systemd holds it for socket activation: it accepts, and
        # accepting would start the daemon.
        import socket

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(self.run / "control.sock"))
        os.chmod(self.run / "control.sock", 0o600)
        listener.listen(4)
        listener.settimeout(0.1)
        accepted = []
        done = threading.Event()

        def accept():
            while not done.is_set():
                try:
                    connection, _ = listener.accept()
                except (socket.timeout, OSError):
                    continue
                accepted.append(True)
                connection.close()

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            snapshot = self.read()
            follow = model.only_when_running(
                self.run,
                lambda: Client(self.config, directory=self.run).subscribe(),
            )
            with self.assertRaises(ConnectionRefusedError):
                follow()
        finally:
            done.set()
            thread.join(5)
        self.assertEqual(accepted, [])
        self.assertFalse(snapshot.daemon)
        self.assertIsNone(snapshot.error)

    def test_the_running_daemon_answers(self):
        with self.real_daemon():
            wait_until_listening(self)
            snapshot = self.read()
        self.assertTrue(snapshot.daemon)
        self.assertIn("syncing", snapshot.status, snapshot.error)
        self.assertFalse(model.daemon_running(self.run))
        self.assertIn("leases", snapshot.status)

    def test_an_unreadable_status_is_shown_not_raised(self):
        (self.run / "last-sync.json").write_text("[]")
        os.chmod(self.run / "last-sync.json", 0o600)
        snapshot = self.read()
        self.assertIn("cannot read the cached status", snapshot.error)
        self.assertEqual(model.tray_state(snapshot), model.ERROR)


class PasswordCachedTest(Base):
    def test_whether_a_password_is_cached_without_reading_it(self):
        from unittest.mock import Mock

        credentials = fake_credentials(self.config)
        keyring = credentials.keyring
        self.assertFalse(credentials.is_cached())
        credentials.cache_password("made-up")
        keyring.read_key = Mock(side_effect=AssertionError("read"))
        self.assertTrue(credentials.is_cached())
        snapshot = model.read_snapshot(
            self.config, self.run, credentials=credentials
        )
        self.assertTrue(snapshot.password)
        credentials.forget()
        self.assertFalse(credentials.is_cached())

    def test_the_default_profile_sees_the_legacy_key(self):
        from kp_sync.credentials import LEGACY_DESCRIPTION, CredentialProvider
        from kp_sync.config import load_config
        from tests.test_credentials import FakeKeyring

        (self.home / ".config" / "kp-sync" / "config.toml").write_text("")
        config = load_config(None, environ=dict(os.environ))
        keyring = FakeKeyring()
        keyring.value = b"made-up"
        keyring.description = LEGACY_DESCRIPTION
        self.assertTrue(
            CredentialProvider(config, keyring=keyring).is_cached()
        )
        self.assertFalse(
            CredentialProvider(self.config, keyring=keyring).is_cached()
        )

    def test_an_unusable_keyring_is_unknown(self):
        from kp_sync.credentials import CredentialError

        credentials = fake_credentials(self.config)

        def broken(*args):
            raise CredentialError("no keyring")

        credentials.is_cached = broken
        snapshot = model.read_snapshot(
            self.config, self.run, credentials=credentials
        )
        self.assertIsNone(snapshot.password)


class CommandTest(Base):
    def test_without_pyside6_the_command_says_what_to_install(self):
        output = io.StringIO()
        real = __import__("importlib").util.find_spec

        def find_spec(name, *args, **kwargs):
            return None if name == "PySide6" else real(name, *args, **kwargs)

        with (
            patch("importlib.util.find_spec", find_spec),
            contextlib.redirect_stderr(output),
        ):
            code = cli.main(["--profile", "t", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("gui extra", output.getvalue())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class WindowTest(QtCase):
    def setUp(self):
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def window(self, snapshot=None, *, read=None, **options):
        from PySide6.QtCore import QSettings

        from kp_sync.gui.app import MainWindow

        snapshot = snapshot or model.Snapshot(status(), True)
        self.settings = QSettings(
            str(self.root / "gui.ini"), QSettings.Format.IniFormat
        )
        window = MainWindow(
            read or (lambda: snapshot),
            profile="t",
            settings=self.settings,
            **options,
        )
        self.addCleanup(window.deleteLater)
        window.show()
        self.wait_for(lambda: window.snapshot.status or window.snapshot.error)
        return window

    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)

    def texts(self, table):
        return [
            [
                table.item(row, column).text()
                for column in range(table.columnCount())
            ]
            for row in range(table.rowCount())
        ]

    def test_pages_show_the_snapshot(self):
        window = self.window()
        status_page, copies, machines = window.pages[:3]
        self.assertEqual(status_page.state.text(), "Synchronized")
        self.assertEqual(status_page.fields["version"].text(), "a" * 12)
        self.assertEqual(status_page.fields["daemon"].text(), "running")
        self.assertFalse(status_page.fields["error"].isVisible())
        self.assertTrue(status_page.fields["notes"].isHidden())
        # PLAN 42: why a status shows less than expected.
        status_page.show_snapshot(
            model.Snapshot(
                status(notes=["nothing is cached", "endpoint cloud: no"]),
                True,
            )
        )
        self.assertFalse(status_page.fields["notes"].isHidden())
        self.assertEqual(
            status_page.fields["notes"].text(),
            "Nothing is cached.\nEndpoint cloud: no.",
        )
        self.assertEqual(copies.table.rowCount(), 4)
        self.assertEqual(
            [row[:2] for row in self.texts(machines.table)],
            [["alpha", "alpha"], ["beta", "beta"]],
        )
        self.assertEqual(window.statusBar().currentMessage(), "Synchronized")

    def test_names_are_never_rich_text(self):
        from PySide6.QtCore import Qt

        window = self.window(
            model.Snapshot(
                status(cloud={"cloud:x": {"description": "<i>now</i>"}}),
                False,
            )
        )
        status_page, copies = window.pages[:2]
        for label in (status_page.state, *status_page.fields.values()):
            self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)
        self.assertIn("<i>now</i>", status_page.fields["cloud"].text())
        names = [row[1] for row in self.texts(copies.table)]
        self.assertIn("<b>blue</b>", names)

    def test_a_problem_is_shown(self):
        window = self.window(model.Snapshot({}, False, "cannot read it"))
        status_page = window.pages[0]
        self.assertEqual(status_page.fields["error"].text(), "cannot read it")
        self.assertTrue(status_page.fields["error"].isVisible())
        self.assertEqual(
            status_page.state.text(), "The last synchronization failed"
        )

    def test_a_failing_reader_is_a_problem_not_a_crash(self):
        def read():
            raise RuntimeError("broken")

        window = self.window(read=read)
        self.assertEqual(window.snapshot.error, "broken")

    def test_refresh_reads_again_one_at_a_time(self):
        calls = []
        release = threading.Event()

        def read():
            calls.append(threading.current_thread())
            release.wait(5)
            return model.Snapshot(status(), True)

        from PySide6.QtCore import QSettings

        from kp_sync.gui.app import MainWindow

        window = MainWindow(
            read,
            profile="t",
            settings=QSettings(
                str(self.root / "gui.ini"), QSettings.Format.IniFormat
            ),
        )
        self.addCleanup(window.deleteLater)
        for _ in range(5):
            window.refresh_action.trigger()
        self.wait_for(lambda: calls)
        self.assertEqual(len(calls), 1)
        release.set()
        self.wait_for(lambda: len(calls) == 2)
        self.settle(None, 0.2)
        # Five presses during one reading: one more reading, not five.
        self.assertEqual(len(calls), 2)

    def test_settings_keep_only_the_layout(self):
        window = self.window()
        window.categories.setCurrentRow(2)
        # PLAN 33: a moved divider is remembered.
        panes = window.daemon_page.panes
        panes.setSizes([100, 300])
        moved = panes.sizes()
        window.close()
        keys = set(self.settings.allKeys())
        self.assertEqual(
            {key for key in keys if not key.startswith("t/panes/")},
            {"t/size", "t/page"},
        )
        self.assertIn("t/panes/DaemonPage", keys)
        text = (self.root / "gui.ini").read_text()
        self.assertNotIn("a" * 12, text)
        again = self.window()
        self.assertEqual(again.categories.currentRow(), 2)
        self.assertEqual(again.daemon_page.panes.sizes(), moved)

    def test_help_menu(self):
        # PLAN 36: last in the menu bar; About says what this is.
        from PySide6.QtCore import Qt

        import kp_sync

        window = self.window()
        self.assertEqual(
            window.menuBar().actions()[-1].menu(), window.help_menu
        )
        self.assertEqual(
            window.help_menu.actions(),
            [
                window.documentation_action,
                window.about_action,
                window.about_qt_action,
            ],
        )
        box = window.about_box()
        self.addCleanup(box.deleteLater)
        text = box.text()
        self.assertIn(f"kp-sync {kp_sync.__version__}", text)
        self.assertIn("GPL-3.0-or-later", text)
        self.assertIn("Copyright (C) 2026", text)
        self.assertEqual(box.textFormat(), Qt.TextFormat.PlainText)
        # Live check: a checkout run looked like the installed release.
        with (
            patch("kp_sync.gui.about.checkout_root", return_value=Path("/r")),
            patch(
                "kp_sync.gui.about.checkout_revision",
                return_value="v0.13.0-5-gabc1234-dirty",
            ),
        ):
            checkout = self.window()
        self.assertIn(
            "checkout v0.13.0-5-gabc1234-dirty", checkout.windowTitle()
        )
        box = checkout.about_box()
        self.addCleanup(box.deleteLater)
        self.assertIn("v0.13.0-5-gabc1234-dirty", box.text())
        with patch("kp_sync.gui.about.checkout_root", return_value=None):
            installed = self.window()
        self.assertNotIn("checkout", installed.windowTitle())
        opened = []
        with (
            patch.object(
                type(window),
                "documentation_url",
                staticmethod(lambda: "https://docs.example/"),
            ),
            patch(
                "PySide6.QtGui.QDesktopServices.openUrl",
                side_effect=lambda url: opened.append(url.toString()),
            ),
        ):
            window.documentation_action.trigger()
        self.assertEqual(opened, ["https://docs.example/"])

    def test_pages_with_two_areas_have_dividers(self):
        # PLAN 33: every page with more than one area. Live check: the
        # Settings tables were missed when the pages were listed by
        # hand, so this looks at every page.
        from PySide6.QtWidgets import (
            QListWidget,
            QPlainTextEdit,
            QTableWidget,
        )

        window = self.window()
        checked = []
        for page in window.pages:
            areas = [
                widget
                for kind in (QTableWidget, QPlainTextEdit, QListWidget)
                for widget in page.findChildren(kind)
            ]
            if len(areas) < 2:
                continue
            checked.append(type(page).__name__)
            with self.subTest(page=type(page).__name__):
                self.assertIsNotNone(page.panes)
                self.assertGreaterEqual(page.panes.count(), 2)
                self.assertFalse(page.panes.childrenCollapsible())
                for widget in areas:
                    self.assertTrue(page.panes.isAncestorOf(widget))
        self.assertIn("SettingsPage", checked)

    def test_screenshots(self):
        target = os.environ.get("KP_SYNC_GUI_SHOTS")
        if not target:
            self.skipTest("KP_SYNC_GUI_SHOTS not set")
        from kp_sync.gui.style import apply_style

        apply_style(self.app, "light")
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        window = self.window(
            model.Snapshot(
                status(
                    decisions={
                        "conflict:1a2b": {
                            "reason": "field conflicts need review"
                        }
                    },
                    summary={
                        "recorded_copies": 4,
                        "unfinished_sessions": 0,
                        "pending_decisions": 1,
                    },
                ),
                True,
                None,
                True,
            ),
            request=lambda command, **fields: {"action": "done"},
            forget=lambda: True,
        )
        window.drives.table.selectRow(0)
        for line in (
            "Following the daemon",
            "application keepassxc started",
            "Synchronization started",
            "Synchronization finished: committed",
            "drive SERIAL1:0000-0001 started",
        ):
            window.activity.add(line)
        for row, name in enumerate(
            (
                "status",
                "copies",
                "machines",
                "drives",
                "decisions",
                "password",
                "activity",
            )
        ):
            window.categories.setCurrentRow(row)
            self.settle(window)
            window.grab().save(str(directory / f"main-{name}.png"))


def badge(icon):
    """The colour inside the sync mark's badge, below its arrows."""
    return icon.pixmap(64, 64).toImage().pixelColor(44, 55)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class SyncIconTest(QtCase):
    def test_every_state_has_its_colour_over_the_own_icon(self):
        from PySide6.QtGui import QColor

        from kp_sync.gui import style

        states = {
            model.SYNCED,
            model.SYNCING,
            model.UNSYNCED,
            model.DECISION,
            model.OFFLINE,
            model.ERROR,
        }
        self.assertEqual(set(style.STATE_COLOURS), states)
        plain = style.own_icon()
        self.assertIsNotNone(plain)  # shipped in the package (PLAN 38)
        for state in states:
            with self.subTest(state=state):
                icon = style.sync_icon(state)
                self.assertEqual(
                    badge(icon), QColor(style.STATE_COLOURS[state])
                )
                # Small sizes too, as a tray asks for.
                self.assertFalse(icon.pixmap(16, 16).isNull())
                self.assertNotEqual(badge(plain), badge(icon))
                # Outside the badge it is kp-sync's own icon.
                self.assertEqual(
                    icon.pixmap(64, 64).toImage().pixelColor(8, 32),
                    plain.pixmap(64, 64).toImage().pixelColor(8, 32),
                )
        # Without its file or KeePassXC's, Qt's drive icon carries it.
        with (
            patch.object(style, "own_icon", return_value=None),
            patch.object(style, "keepassxc_icon", return_value=None),
        ):
            self.assertEqual(
                badge(style.sync_icon("error")),
                QColor(style.STATE_COLOURS["error"]),
            )


class FakeSubscription:
    """Events from a queue; ``None`` ends the stream as a stop does."""

    def __init__(self):
        import queue

        self.queue = queue.Queue()
        self.closed = threading.Event()

    def __iter__(self):
        while not self.closed.is_set():
            item = self.queue.get()
            if item is None:
                return
            yield item

    def close(self):
        self.closed.set()
        self.queue.put(None)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class EventWindowTest(QtCase):
    setUp = WindowTest.setUp
    wait_for = WindowTest.wait_for

    def events_window(self, subscriptions):
        from PySide6.QtCore import QSettings

        from kp_sync.gui import app

        given = []

        def subscribe():
            if not subscriptions:
                raise ConnectionRefusedError("no daemon")
            given.append(subscriptions.pop(0))
            return given[-1]

        patcher = patch.object(app, "RESUBSCRIBE", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = QSettings(
            str(self.root / "gui.ini"), QSettings.Format.IniFormat
        )
        window = app.MainWindow(
            lambda: model.Snapshot(status(), True),
            profile="t",
            settings=self.settings,
            subscribe=subscribe,
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)
        return window, given

    def activity(self, window):
        items = window.activity.list
        return [items.item(row).text()[10:] for row in range(items.count())]

    def test_events_become_activity_and_tray_state(self):
        stream = FakeSubscription()
        window, _ = self.events_window([stream])
        self.wait_for(lambda: "Following the daemon" in self.activity(window))
        idle = {"event": "sync", "syncing": False, "runs": 0, "last": None}
        stream.queue.put(idle)
        stream.queue.put({**idle, "syncing": True})
        self.wait_for(lambda: window.state == model.SYNCING)
        self.assertIn("Synchronization started", self.activity(window))
        self.assertEqual(
            window.tray.toolTip(), "KeePass sync (t): Synchronizing"
        )
        stream.queue.put(
            {**idle, "runs": 1, "last": {"run": 1, "failed": True}}
        )
        self.wait_for(lambda: window.state == model.ERROR)
        self.assertIn("Synchronization failed", self.activity(window))

    def test_the_tray_has_a_grey_mark_before_the_first_reading(self):
        # Live check: Qt warned "QSystemTrayIcon::setVisible: No Icon
        # set" as the tray was shown before the first status reading.
        import threading

        from PySide6.QtCore import QSettings
        from PySide6.QtGui import QColor

        from kp_sync.gui.app import MainWindow
        from kp_sync.gui.style import STATE_COLOURS

        release = threading.Event()
        self.addCleanup(release.set)

        def read():
            release.wait(5)
            return model.Snapshot(status(), True)

        window = MainWindow(
            read,
            profile="t",
            settings=QSettings(
                str(self.root / "gui.ini"), QSettings.Format.IniFormat
            ),
        )
        self.addCleanup(window.deleteLater)
        self.assertFalse(window.tray.icon().isNull())
        self.assertEqual(
            badge(window.tray.icon()), QColor(STATE_COLOURS["offline"])
        )
        self.assertIn("reading the status", window.tray.toolTip())
        release.set()
        window.show()
        self.wait_for(lambda: window.snapshot.status)
        self.wait_for(lambda: "reading" not in window.tray.toolTip())
        self.assertEqual(
            badge(window.tray.icon()), QColor(STATE_COLOURS["synced"])
        )

    def test_the_tray_shows_the_sync_mark_in_the_state_colour(self):
        from PySide6.QtGui import QColor

        from kp_sync.gui.style import STATE_COLOURS

        stream = FakeSubscription()
        window, _ = self.events_window([stream])
        self.wait_for(lambda: "Following the daemon" in self.activity(window))
        idle = {"event": "sync", "syncing": False, "runs": 0, "last": None}
        stream.queue.put({**idle, "syncing": True})
        self.wait_for(lambda: window.state == model.SYNCING)
        self.assertEqual(
            badge(window.tray.icon()), QColor(STATE_COLOURS["syncing"])
        )

    def test_a_stopped_daemon_is_followed_again_when_it_returns(self):
        first, second = FakeSubscription(), FakeSubscription()
        window, given = self.events_window([first, second])
        self.wait_for(lambda: given == [first])
        first.queue.put({"event": "sync", "syncing": True, "last": None})
        self.wait_for(lambda: window.state == model.SYNCING)
        first.queue.put(None)
        self.wait_for(lambda: "The daemon stopped" in self.activity(window))
        # A stopped daemon's last sync state is forgotten.
        self.wait_for(lambda: window.state == model.SYNCED)
        self.wait_for(lambda: given == [first, second])

    def test_no_daemon_is_retried_quietly(self):
        window, given = self.events_window([])
        self.settle(None, 0.3)
        self.assertEqual(self.activity(window), [])
        self.assertEqual(window.state, model.SYNCED)

    def test_quit_stops_following(self):
        stream = FakeSubscription()
        window, _ = self.events_window([stream])
        self.wait_for(lambda: "Following the daemon" in self.activity(window))
        with patch.object(self.app, "quit") as quit_:
            window.quit_action.trigger()
        quit_.assert_called_once()
        self.assertTrue(stream.closed.is_set())
        self.assertFalse(window.watcher._thread.is_alive())

    def test_closing_without_a_tray_stops_following(self):
        stream = FakeSubscription()
        window, _ = self.events_window([stream])
        window.show()
        self.wait_for(lambda: "Following the daemon" in self.activity(window))
        window.close()
        self.assertTrue(stream.closed.is_set())

    def test_a_broken_stream_ends_like_a_stopped_daemon(self):
        class Broken(FakeSubscription):
            def __iter__(self):
                raise ValueError("unexpected daemon reply")
                yield

        broken, second = Broken(), FakeSubscription()
        window, given = self.events_window([broken, second])
        self.wait_for(lambda: given == [broken, second])
        self.assertTrue(broken.closed.is_set())
        self.assertIn("The daemon stopped", self.activity(window))

    def test_activity_is_bounded(self):
        from kp_sync.gui import app

        window, _ = self.events_window([])
        with patch.object(app, "ACTIVITY_LINES", 3):
            for number in range(5):
                window.activity.add(f"line {number}")
        self.assertEqual(self.activity(window), ["line 2", "line 3", "line 4"])

    def test_the_tray_menu(self):
        window, _ = self.events_window([])
        texts = [action.text() for action in window.tray_menu.actions()]
        self.assertEqual(
            texts,
            [
                "Sync now",
                "Open KeePassXC",
                "Safely remove drive",
                "Open window",
                "Keep running in the tray when the window is closed",
                "",
                "&Quit",
            ],
        )

    def test_closing_quits_unless_kept_in_the_tray(self):
        window, _ = self.events_window([])
        window.show()
        with patch.object(window.tray, "isVisible", return_value=True):
            with patch.object(self.app, "quit") as quit_:
                window.close()
            quit_.assert_called_once()
            self.assertFalse(window.isVisible())
            self.assertFalse(window.watcher._thread.is_alive())

            again, _ = self.events_window([])
            again.show()
            self.assertFalse(again.status_page.keep_in_tray.isChecked())
            again.status_page.keep_in_tray.setChecked(True)
            self.assertTrue(again.keep_in_tray.isChecked())
            self.assertEqual(self.settings.value("t/tray"), "true")
            with patch.object(again.tray, "isVisible", return_value=True):
                with patch.object(self.app, "quit") as quit_:
                    again.close()
                quit_.assert_not_called()
                self.assertTrue(again.watcher._thread.is_alive())
            again.keep_in_tray.setChecked(False)
            self.assertFalse(again.status_page.keep_in_tray.isChecked())
            third, _ = self.events_window([])
            self.assertFalse(third.keep_in_tray.isChecked())
            again._shutdown()

    def test_a_change_being_applied_keeps_the_gui(self):
        from PySide6.QtWidgets import QDialog

        window, _ = self.events_window([])
        window.show()
        busy = QDialog(window)
        busy.applying = True
        idle = QDialog(window)
        window.dialogs[:] = [idle, busy]
        with patch.object(self.app, "quit") as quit_:
            window.close()
            window.quit_action.trigger()
        quit_.assert_not_called()
        self.assertTrue(window.isVisible())
        self.assertTrue(busy.isVisible())
        busy.applying = False
        idle.show()
        with patch.object(self.app, "quit") as quit_:
            window.close()
        quit_.assert_called_once()
        self.assertFalse(idle.isVisible())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RequestTest(QtCase):
    setUp = WindowTest.setUp
    wait_for = WindowTest.wait_for

    def request_window(self, request, snapshot=None):
        from PySide6.QtCore import QSettings

        from kp_sync.gui.app import MainWindow

        snapshot = snapshot or model.Snapshot(status(), True)
        self.reads = 0

        def read():
            self.reads += 1
            return snapshot

        window = MainWindow(
            read,
            profile="t",
            settings=QSettings(
                str(self.root / "gui.ini"), QSettings.Format.IniFormat
            ),
            request=request,
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)
        self.wait_for(lambda: window.snapshot.status)
        return window

    def activity(self, window):
        return EventWindowTest.activity(self, window)

    def test_sync_now_runs_once_and_reports(self):
        calls = []
        release = threading.Event()

        def request(command):
            calls.append(command)
            release.wait(5)
            return {"action": "committed", "missing": ["drive:S:1"]}

        window = self.request_window(request)
        self.assertTrue(window.sync_action.isEnabled())
        window.sync_action.trigger()
        self.wait_for(lambda: calls)
        self.assertFalse(window.sync_action.isEnabled())
        window.send("sync")
        reads = self.reads
        release.set()
        self.wait_for(lambda: window.sync_action.isEnabled())
        self.assertEqual(calls, ["sync"])
        self.assertEqual(
            self.activity(window),
            [
                "Sync now started",
                "Sync now: committed (not reached: drive:S:1)",
            ],
        )
        self.wait_for(lambda: self.reads > reads)

    def test_a_failed_request_is_reported(self):
        def request(command):
            raise RuntimeError("daemon is not running")

        window = self.request_window(request)
        window.sync_action.trigger()
        self.wait_for(lambda: len(self.activity(window)) == 2)
        self.assertEqual(
            self.activity(window)[1],
            "Sync now failed: daemon is not running",
        )
        self.assertTrue(window.sync_action.isEnabled())

    def test_resolve_only_with_decisions(self):
        calls = []

        def request(command):
            calls.append(command)
            return {"action": "pending", "pending": "review"}

        window = self.request_window(request)
        self.assertFalse(window.decisions.resolve.isEnabled())
        waiting = model.Snapshot(
            status(
                decisions={"conflict:1": {"reason": "<b>review</b>"}},
                summary={"pending_decisions": 1},
            ),
            True,
        )
        window = self.request_window(request, waiting)
        table = window.decisions.table
        self.assertEqual(table.item(0, 1).text(), "<b>review</b>")
        self.assertTrue(window.decisions.resolve.isEnabled())
        window.decisions.resolve.click()
        self.wait_for(lambda: len(self.activity(window)) == 2)
        self.assertEqual(calls, ["resolve"])
        self.assertEqual(
            self.activity(window)[1],
            "Resolve: pending (a decision is waiting)",
        )

    def test_without_a_daemon_request_nothing_is_offered(self):
        window = self.request_window(None)
        self.assertFalse(window.sync_action.isEnabled())
        window.sync_action.trigger()
        self.settle(None, 0.1)
        self.assertEqual(self.activity(window), [])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DrivesAndPasswordTest(QtCase):
    setUp = WindowTest.setUp
    wait_for = WindowTest.wait_for
    activity = EventWindowTest.activity

    def make(self, snapshot=None, *, forget=None):
        self.calls = []

        def request(command, **fields):
            self.calls.append((command, fields))
            return {"action": "done"}

        window = RequestTest.request_window(
            self,
            request,
            snapshot or model.Snapshot(status(), True, None, True),
        )
        window._forget = forget
        window.update_actions()
        return window

    def test_drives_list_and_removal_needs_an_attached_selected_drive(self):
        window = self.make()
        drives = window.drives
        names = [row[0] for row in WindowTest.texts(self, drives.table)]
        self.assertEqual(names, ["<b>blue</b>", "SERIAL2:0000-0002"])
        self.assertFalse(drives.remove.isEnabled())
        drives.table.selectRow(0)
        self.assertTrue(drives.remove.isEnabled())
        detached = self.make(
            model.Snapshot(status(leases={}), True, None, True)
        )
        detached.drives.table.selectRow(0)
        self.assertFalse(detached.drives.remove.isEnabled())
        with patch.object(detached, "confirm_removal", lambda name: True):
            detached.remove_drive(detached.drives.rows[0])
        self.settle(None, 0.1)
        self.assertEqual(self.calls, [])

    def test_removal_is_confirmed_first(self):
        window = self.make()
        window.drives.table.selectRow(0)
        asked = []
        with patch.object(
            window, "confirm_removal", lambda name: asked.append(name)
        ):
            window.drives.remove.click()
        self.assertEqual(asked, ["<b>blue</b>"])
        self.settle(None, 0.1)
        self.assertEqual(self.calls, [])
        with patch.object(window, "confirm_removal", lambda name: True):
            window.drives.remove.click()
        self.wait_for(lambda: self.calls)
        self.assertEqual(
            self.calls, [("eject", {"drive_id": "SERIAL1:0000-0001"})]
        )

    def test_the_confirmation_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        window = self.make()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            # Enter takes the default button.
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(window.confirm_removal("blue"))
        self.assertEqual(len(seen), 1)
        self.assertIn("No", seen[0])

    def test_tray_removal(self):
        one = self.make(
            model.Snapshot(
                status(leases={"drive:SERIAL1:0000-0001": {"kind": "drive"}}),
                True,
            )
        )
        self.assertTrue(one.remove_action.isEnabled())
        with patch.object(one, "confirm_removal", lambda name: True):
            one.remove_action.trigger()
        self.wait_for(lambda: self.calls)
        self.assertEqual(self.calls[0][0], "eject")
        self.calls.clear()
        two = self.make()
        with (
            patch.object(two, "raise_window"),
            patch.object(two, "confirm_removal", lambda name: True),
        ):
            two.remove_action.trigger()
        self.assertIs(two.stack.currentWidget(), two.drives)
        self.settle(None, 0.1)
        self.assertEqual(self.calls, [])
        none = self.make(model.Snapshot(status(leases={}), True))
        self.assertFalse(none.remove_action.isEnabled())

    def test_open_keepassxc_raises_or_starts_it(self):
        window = self.make()
        window.open_keepassxc.trigger()
        self.wait_for(lambda: self.calls)
        self.assertEqual(
            self.calls, [("run", {"args": [], "interactive": True})]
        )
        self.wait_for(lambda: "Open KeePassXC: done" in self.activity(window))

    def test_password_page(self):
        forgotten = []
        window = self.make(forget=lambda: forgotten.append(1) or True)
        page = window.password
        self.assertEqual(
            page.state.text(), "A password is cached for this profile."
        )
        self.assertTrue(page.forget.isEnabled())
        page.forget.click()
        self.assertEqual(forgotten, [1])
        self.assertIn("Cached passwords forgotten", self.activity(window))
        none = self.make(
            model.Snapshot(status(), True, None, False), forget=lambda: False
        )
        self.assertEqual(
            none.password.state.text(),
            "No password is cached for this profile.",
        )
        self.assertFalse(none.password.forget.isEnabled())
        unknown = self.make(model.Snapshot(status(), True), forget=None)
        self.assertEqual(
            unknown.password.state.text(), "The keyring could not be checked."
        )
        self.assertFalse(unknown.password.forget.isEnabled())

    def test_a_failed_forget_is_reported(self):
        def forget():
            raise RuntimeError("cannot revoke cached password")

        window = self.make(forget=forget)
        window.password.forget.click()
        self.assertIn(
            "Forget failed: cannot revoke cached password",
            self.activity(window),
        )


class DaemonRequestTest(Base):
    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_sync_and_resolve_through_a_real_daemon(self):
        from kp_sync.gui.app import daemon_request

        request = daemon_request(self.config, self.run)
        with self.real_daemon() as controller:
            wait_until_listening(self)
            sent = []
            queue_sync = controller.queue_sync

            def record(request, *args, **kwargs):
                sent.append((request or {}).get("command", "?"))
                sent.append((request or {}).get("ui"))
                return queue_sync(request, *args, **kwargs)

            with patch.object(controller, "queue_sync", record):
                result = request("resolve")
                self.assertIn("action", result)
                result = request("sync")
                self.assertIn("action", result)
            # Fields reach the daemon: an unknown drive is refused,
            # with nothing unmounted.
            from kp_sync.daemon.client import ClientError

            with patch("subprocess.run") as run:
                with self.assertRaises(ClientError):
                    request("eject", drive_id="S:0000-0009")
            run.assert_not_called()
        # The daemon asks in its own dialogs: never questions over the
        # socket to this process, which has no terminal.
        self.assertEqual(sent, ["resolve", "gui", "sync", "gui"])


class DaemonEventsTest(Base):
    """The window follows a real daemon and never starts one."""

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_a_real_daemon_drives_the_activity_page(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication

        from kp_sync.daemon.server import Server
        from kp_sync.gui import app

        QApplication.instance() or QApplication(["kp-sync-test"])
        for target, name, value in (
            (app, "RESUBSCRIBE", 0.05),
            (Server, "EVENT_POLL", 0.02),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def refuse():
            raise AssertionError("the GUI started a daemon")

        settings = QSettings(
            str(self.root / "gui.ini"), QSettings.Format.IniFormat
        )
        window = app.MainWindow(
            lambda: model.read_snapshot(
                self.config,
                self.run,
                credentials=fake_credentials(self.config),
            ),
            profile="t",
            settings=settings,
            subscribe=lambda: Client(
                self.config, directory=self.run, starter=refuse
            ).subscribe(),
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)

        def lines():
            items = window.activity.list
            return [
                items.item(row).text()[10:] for row in range(items.count())
            ]

        def wait_for(condition):
            deadline = time.monotonic() + 10
            while not condition():
                self.assertLess(time.monotonic(), deadline, lines())
                QApplication.processEvents()
                time.sleep(0.01)

        time.sleep(0.2)
        QApplication.processEvents()
        self.assertEqual(lines(), [])
        with self.real_daemon() as controller:
            wait_for(lambda: "Following the daemon" in lines())
            wait_for(lambda: "leases" in window.last_events)
            with controller.guard:
                controller.leases.take("drive:S:0000-0001", "drive")
            wait_for(lambda: "drive S:0000-0001 started" in lines())
        wait_for(lambda: "The daemon stopped" in lines())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class TrayStartTest(QtCase):
    """``gui --tray`` (PLAN 38): only the tray, unless there is none."""

    def start(self, *, tray, available):
        from unittest.mock import MagicMock

        from kp_sync.config import load_config
        from kp_sync.gui import app

        window = MagicMock()
        qapp = MagicMock()
        qapp.exec.return_value = 0
        waits = []

        def tray_available(wait=0):
            waits.append(wait)
            return available

        with tempfile.TemporaryDirectory() as name:
            config = load_config(
                environ={"HOME": name, "XDG_RUNTIME_DIR": name}
            )
            with (
                patch.object(app, "application", return_value=qapp),
                patch.object(app, "Instance") as instance,
                patch.object(app, "MainWindow", return_value=window),
                patch.object(
                    app, "tray_available", side_effect=tray_available
                ),
            ):
                instance.return_value.acquire.return_value = True
                self.assertEqual(app.run(config, Path(name), tray=tray), 0)
        return window, qapp, waits

    def test_only_the_tray_shows_and_it_waits_for_it(self):
        window, qapp, waits = self.start(tray=True, available=True)
        window.tray.show.assert_called_once()
        window.show.assert_not_called()
        qapp.setQuitOnLastWindowClosed.assert_called_once_with(False)
        self.assertEqual(waits, [15])

    def test_without_a_tray_the_window_shows(self):
        window, _, _ = self.start(tray=True, available=False)
        window.show.assert_called_once()
        window.tray.show.assert_not_called()

    def test_waiting_for_the_tray(self):
        from kp_sync.gui import app

        answers = iter([False, False, True])
        with (
            patch.object(
                app.QSystemTrayIcon,
                "isSystemTrayAvailable",
                side_effect=lambda: next(answers),
            ),
            patch("time.sleep"),
        ):
            self.assertTrue(app.tray_available(15))
        with (
            patch.object(
                app.QSystemTrayIcon,
                "isSystemTrayAvailable",
                return_value=False,
            ),
            patch("time.sleep"),
        ):
            self.assertFalse(app.tray_available(0))

    def test_a_plain_start_shows_both_without_waiting(self):
        window, _, waits = self.start(tray=False, available=True)
        window.show.assert_called_once()
        window.tray.show.assert_called_once()
        self.assertEqual(waits, [0])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class InstanceTest(QtCase):
    def setUp(self):
        import tempfile

        temp = tempfile.TemporaryDirectory(dir=os.environ["XDG_RUNTIME_DIR"])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_one_instance_per_profile_and_the_second_shows_the_first(self):
        from kp_sync.gui.app import Instance

        first = Instance(self.root)
        self.addCleanup(first.release)
        self.assertTrue(first.acquire())
        shown = []
        first.listen(lambda: shown.append(True))
        self.assertEqual(os.stat(first.socket_path).st_mode & 0o777, 0o600)
        second = Instance(self.root)
        self.addCleanup(second.release)
        self.assertFalse(second.acquire())
        self.assertTrue(second.notify_first())
        deadline = time.monotonic() + 5
        while not shown:
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)
        first.release()
        third = Instance(self.root)
        self.addCleanup(third.release)
        self.assertTrue(third.acquire())

    def test_a_socket_left_behind_is_replaced(self):
        from kp_sync.gui.app import Instance

        (self.root / "gui.sock").write_text("")
        instance = Instance(self.root)
        self.addCleanup(instance.release)
        self.assertTrue(instance.acquire())
        instance.listen(lambda: None)
        self.assertTrue(Instance(self.root).notify_first())


if __name__ == "__main__":
    unittest.main()


class DriveNamesTest(unittest.TestCase):
    def test_udevmon_names_only_for_bare_identities(self):
        copies = dict(STATUS["copies"])
        copies["drive:SERIAL3:0000-0003"] = {
            "kind": "drive",
            "name": "SERIAL3:0000-0003",
            "state": "unchanged",
        }
        names = {
            "SERIAL1:0000-0001": "key-blue",
            "SERIAL2:0000-0002": "key-new",
            "SERIAL3:0000-0003": "key-daily",
        }
        rows = {
            row["technical"]: row
            for row in model.drives(status(copies=copies), names)
        }
        # An alias from the configuration wins over udevmon's name.
        self.assertEqual(rows["SERIAL1:0000-0001"]["name"], "<b>blue</b>")
        self.assertEqual(rows["SERIAL3:0000-0003"]["name"], "key-daily")
        self.assertEqual(rows["SERIAL2:0000-0002"]["name"], "key-new")
        self.assertEqual(
            model.drives(status(copies=copies))[0]["technical"],
            "SERIAL1:0000-0001",
        )

    def run_udevmon(self, devices, returncode=0):
        import json

        def runner(argv, **kwargs):
            self.assertEqual(argv, ["udevmon", "devices", "list", "--json"])
            return subprocess.CompletedProcess(
                argv, returncode, json.dumps(devices), ""
            )

        return model.udevmon_drive_names(runner=runner)

    def test_names_from_udevmon(self):
        def device(name, **match):
            return {"name": name, "match": match}

        self.assertEqual(
            self.run_udevmon(
                [
                    device("key", drive_serial="S1", fs_uuid="U1"),
                    device("usb-only", serial="S9"),
                    device("fs-only", fs_uuid="U2"),
                    device("twice-a", drive_serial="S3", fs_uuid="U3"),
                    device("twice-b", drive_serial="S3", fs_uuid="U3"),
                    device("both", drive_serial="S4", fs_uuid="U4"),
                    device("both", drive_serial="S5", fs_uuid="U5"),
                    "junk",
                ]
            ),
            {"S1:U1": "key"},
        )
        self.assertEqual(self.run_udevmon([], returncode=2), {})

        def missing(argv, **kwargs):
            raise FileNotFoundError("udevmon")

        self.assertEqual(model.udevmon_drive_names(runner=missing), {})

    def test_a_failing_name_reader_leaves_the_status(self):
        read = model.Snapshot(status(), True)
        with patch.object(model, "_read_status", return_value=read):
            snapshot = model.read_snapshot(
                Mock(),
                "/nonexistent",
                credentials=Mock(is_cached=Mock(return_value=None)),
                drive_names=Mock(side_effect=RuntimeError("boom")),
            )
            self.assertEqual(snapshot.status, status())
            self.assertEqual(snapshot.drive_names, {})
            named = model.read_snapshot(
                Mock(),
                "/nonexistent",
                credentials=Mock(is_cached=Mock(return_value=None)),
                drive_names=lambda: {"S:U": "key"},
            )
            self.assertEqual(named.drive_names, {"S:U": "key"})

    def test_cached_for_a_while(self):
        now = [0.0]
        calls = []

        def read():
            calls.append(now[0])
            return {"n": len(calls)}

        cached = model.Cached(read, 60, clock=lambda: now[0])
        self.assertEqual(cached(), {"n": 1})
        now[0] = 59
        self.assertEqual(cached(), {"n": 1})
        now[0] = 60
        self.assertEqual(cached(), {"n": 2})
