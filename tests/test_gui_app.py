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
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_states_follow_their_urgency(self):
        decision = {
            "summary": {"pending_decisions": 1},
            "decisions": {"x": {"reason": "review"}},
        }
        cases = [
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


class SnapshotTest(Base):
    """Reading the status never starts a daemon."""

    def client(self):
        def refuse():
            raise AssertionError("the GUI started a daemon")

        return Client(self.config, directory=self.run, starter=refuse)

    def test_without_a_daemon_the_cached_status(self):
        snapshot = model.read_snapshot(
            self.config, self.run, client=self.client()
        )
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
        snapshot = model.read_snapshot(
            self.config, self.run, client=self.client()
        )
        self.assertFalse(snapshot.daemon)
        self.assertIsNone(snapshot.error)

    def test_the_running_daemon_answers(self):
        with self.real_daemon():
            snapshot = model.read_snapshot(
                self.config, self.run, client=self.client()
            )
        self.assertTrue(snapshot.daemon)
        self.assertIn("syncing", snapshot.status)
        self.assertIn("leases", snapshot.status)

    def test_an_unreadable_status_is_shown_not_raised(self):
        (self.run / "last-sync.json").write_text("[]")
        os.chmod(self.run / "last-sync.json", 0o600)
        snapshot = model.read_snapshot(
            self.config, self.run, client=self.client()
        )
        self.assertIn("cannot read the cached status", snapshot.error)
        self.assertEqual(model.tray_state(snapshot), model.ERROR)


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

    def window(self, snapshot=None, *, read=None):
        from PySide6.QtCore import QSettings

        from kp_sync.gui.app import MainWindow

        snapshot = snapshot or model.Snapshot(status(), True)
        self.settings = QSettings(
            str(self.root / "gui.ini"), QSettings.Format.IniFormat
        )
        window = MainWindow(
            read or (lambda: snapshot), profile="t", settings=self.settings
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
        status_page, copies, machines = window.pages
        self.assertEqual(status_page.state.text(), "Synchronized")
        self.assertEqual(status_page.fields["version"].text(), "a" * 12)
        self.assertEqual(status_page.fields["daemon"].text(), "running")
        self.assertFalse(status_page.fields["error"].isVisible())
        self.assertEqual(copies.table.rowCount(), 4)
        self.assertEqual(
            [row[0] for row in self.texts(machines.table)], ["alpha", "beta"]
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
        status_page, copies, _ = window.pages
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

    def test_settings_keep_only_size_and_page(self):
        window = self.window()
        window.categories.setCurrentRow(2)
        window.close()
        keys = set(self.settings.allKeys())
        self.assertEqual(keys, {"t/size", "t/page"})
        text = (self.root / "gui.ini").read_text()
        self.assertNotIn("a" * 12, text)
        again = self.window()
        self.assertEqual(again.categories.currentRow(), 2)

    def test_screenshots(self):
        target = os.environ.get("KP_SYNC_GUI_SHOTS")
        if not target:
            self.skipTest("KP_SYNC_GUI_SHOTS not set")
        from kp_sync.gui.style import apply_style

        apply_style(self.app, "light")
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        window = self.window()
        for row, name in enumerate(("status", "copies", "machines")):
            window.categories.setCurrentRow(row)
            self.settle(window)
            window.grab().save(str(directory / f"main-{name}.png"))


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
