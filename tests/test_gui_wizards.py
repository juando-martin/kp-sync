# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The window's wizards: the commands they run, the windows themselves.

Commands run for real against a synthetic profile where nothing is
changed (refusals, previews); applying is tested with stand-ins.
Windows run offscreen (``tests.test_gui``) and skip without PySide6.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.gui import commands
from kp_sync.gui.commands import CommandError, Outcome
from tests.test_gui import HAVE_QT, QtCase
from tests.test_upgrade import Base

PREVIEW = {
    "device": "key-daily",
    "identity": "SERIAL1:0000-0001",
    "lines": ["Drive key-daily (SERIAL1:0000-0001) at /media/key."],
    "steps": [["devices", "add", "key-daily"]],
    "udevmon": "would add device key-daily",
    "rclone": False,
}

RETIRE = {
    "identity": "SERIAL1:0000-0001",
    "record": {"version": "a" * 64},
    "marker": None,
    "shared_stores": {"cloud": "read"},
    "first_drive_marker": False,
    "blockers": [],
    "device": {"name": "key-daily"},
    "device_lines": ["udevmon device key-daily will be removed."],
}


def completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class CommandsTest(Base):
    def runner(self, returncode=0, stdout="", stderr=""):
        self.calls = []

        def run(argv, **kwargs):
            self.calls.append((argv, kwargs))
            return completed(argv, returncode, stdout, stderr)

        return run

    def test_this_installation_with_the_profile(self):
        self.assertEqual(
            commands.argv(self.config, "drive-setup"),
            [
                sys.executable,
                "-P",
                "-m",
                "kp_sync",
                "--profile",
                "t",
                "drive-setup",
            ],
        )

    def test_nothing_reaches_standard_input(self):
        run = self.runner(stdout=json.dumps(PREVIEW))
        commands.drive_setup_preview(
            self.config, "/media/key", "key-daily", runner=run
        )
        argv, kwargs = self.calls[0]
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotIn("input", kwargs)
        self.assertEqual(
            argv[-6:],
            [
                "drive-setup",
                "--dry-run",
                "--json",
                "--",
                "/media/key",
                "key-daily",
            ],
        )

    def test_a_name_like_an_option_stays_an_argument(self):
        run = self.runner()
        commands.drive_setup(self.config, "/media/key", "--rclone", runner=run)
        argv = self.calls[0][0]
        self.assertEqual(argv[-3:], ["--", "/media/key", "--rclone"])
        self.assertEqual(argv.count("--rclone"), 1)

    def test_previews_read_only_standard_output(self):
        run = self.runner(
            stdout=json.dumps(PREVIEW), stderr="INFO: WARNING: a note\n"
        )
        self.assertEqual(
            commands.drive_setup_preview(self.config, "/m", "key", runner=run),
            PREVIEW,
        )
        for stdout in ("", "[1]", "not json"):
            with self.subTest(stdout=stdout):
                with self.assertRaises(CommandError):
                    commands.drive_setup_preview(
                        self.config, "/m", "key", runner=self.runner(0, stdout)
                    )

    def test_a_refusal_carries_the_commands_words(self):
        run = self.runner(1, stderr="ERROR: not a mounted directory: /m\n")
        with self.assertRaises(CommandError) as raised:
            commands.drive_setup_preview(self.config, "/m", "k", runner=run)
        self.assertIn("not a mounted directory", str(raised.exception))

    def test_retire_preview_with_blockers_is_still_a_preview(self):
        blocked = dict(RETIRE, blockers=["it is the last key drive"])
        run = self.runner(1, stdout=json.dumps(blocked))
        self.assertEqual(
            commands.retire_preview(self.config, "S:1", runner=run), blocked
        )
        with self.assertRaises(CommandError):
            commands.retire_preview(
                self.config, "S:1", runner=self.runner(2, stderr="usage")
            )

    def test_retire_answers_for_every_bundle(self):
        run = self.runner(0)
        commands.retire(
            self.config,
            "k",
            "S:1",
            bundles={"a": True, "b": False},
            runner=run,
        )
        words = self.calls[0][0]
        self.assertEqual(
            words[words.index("--confirm") :],
            ["--confirm", "S:1", "--drop-bundle", "a", "--keep-bundle", "b"]
            + ["--", "k"],
        )

    def test_retire_confirms_the_previewed_identity(self):
        run = self.runner(0, stdout="decommissioned\n")
        outcome = commands.retire(
            self.config, "key-daily", "SERIAL1:0000-0001", runner=run
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.output, "decommissioned")
        self.assertEqual(
            self.calls[0][0][-5:],
            [
                "drive-retire",
                "--confirm",
                "SERIAL1:0000-0001",
                "--",
                "key-daily",
            ],
        )

    def test_retire_copy_previews_then_confirms_that_identity(self):
        # PLAN 32.
        blocked = {"identity": "hub:x", "blockers": ["busy"]}
        run = self.runner(1, stdout=json.dumps(blocked))
        self.assertEqual(
            commands.retire_copy_preview(self.config, "hub:x", runner=run),
            blocked,
        )
        self.assertEqual(
            self.calls[-1][0][-4:], ["retire-copy", "--json", "--", "hub:x"]
        )
        outcome = commands.retire_copy(
            self.config, "-hub:odd", runner=self.runner(3, stdout="done\n")
        )
        self.assertEqual(outcome.returncode, 3)
        self.assertEqual(
            self.calls[-1][0][-4:],
            ["retire-copy", "--confirm=-hub:odd", "--", "-hub:odd"],
        )

    def test_timeouts_and_missing_programs_are_command_errors(self):
        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        for runner in (slow, missing):
            with self.subTest(runner=runner.__name__):
                with self.assertRaises(CommandError):
                    commands.drive_setup_preview(
                        self.config, "/m", "k", runner=runner
                    )

    def test_the_real_command_refuses_and_changes_nothing(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [os.path.abspath("src"), env.get("PYTHONPATH")])
        )

        def run(argv, **kwargs):
            return subprocess.run(argv, env=env, **kwargs)

        before = sorted(p.name for p in self.home.rglob("*"))
        with self.assertRaises(CommandError) as raised:
            commands.drive_setup_preview(
                self.config, self.root / "absent", "key-x", runner=run
            )
        self.assertIn("not a mounted directory", str(raised.exception))
        self.assertEqual(sorted(p.name for p in self.home.rglob("*")), before)

    def test_removable_drives(self):
        from kp_sync.daemon.rescue import RescueError
        from kp_sync.drives import Drive

        with patch(
            "kp_sync.daemon.rescue.removable_mounts",
            return_value=[Drive("S:0000-0001", self.root, "now")],
        ):
            self.assertEqual(
                commands.removable_drives(),
                [{"identity": "S:0000-0001", "mountpoint": str(self.root)}],
            )
        with patch(
            "kp_sync.daemon.rescue.removable_mounts",
            side_effect=RescueError("lsblk failed"),
        ):
            with self.assertRaises(CommandError):
                commands.removable_drives()


class SessionCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        profile = self.home / ".config" / "kp-sync" / "t.toml"
        profile.write_text(
            "[sessions]\nenabled = true\n"
            '[ssh_sessions.work]\ntarget = "bob@server:~/kp"\nmode = "rw"\n'
            '[ssh_sessions.lab]\ntarget = "lab"\n'
        )
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_listing_reads_units_and_records_only(self):
        from kp_sync.sessions.records import SessionStore
        from tests.test_sessions import record

        store = SessionStore(self.run)
        store.save(record("aabbccdd", mode="rw"))
        store.save(record("11223344", alive=False, expires=time.time() - 5))
        (store.directory / "deadbeef.json").write_text("{broken")
        calls = []

        def systemctl(argv, **kwargs):
            calls.append(argv)
            if argv[-1].endswith("-lab.service"):
                return completed(argv, 4, "", "Failed to connect to bus")
            return completed(argv, 0, "active\n")

        data = commands.sessions(self.config, self.run, runner=systemctl)
        self.assertTrue(
            all(
                argv[:3] == ["systemctl", "--user", "is-active"]
                for argv in calls
            )
        )
        self.assertEqual(
            data["configured"],
            [
                {
                    "name": "lab",
                    "target": "lab",
                    "mode": "ro",
                    "state": "inactive",
                    "written": {"target": "lab"},
                },
                {
                    "name": "work",
                    "target": "bob@server:~/kp",
                    "mode": "rw",
                    "state": "active",
                    "written": {"target": "bob@server:~/kp", "mode": "rw"},
                },
            ],
        )
        live = {row["id"]: row for row in data["live"]}
        self.assertEqual(set(live), {"aabbccdd", "11223344"})
        self.assertTrue(live["aabbccdd"]["owner_alive"])
        self.assertFalse(live["aabbccdd"]["expired"])
        self.assertFalse(live["11223344"]["owner_alive"])
        self.assertTrue(live["11223344"]["expired"])

        def broken(argv, **kwargs):
            return completed(argv, 1, "", "systemd is gone")

        data = commands.sessions(self.config, self.run, runner=broken)
        self.assertEqual(
            {row["state"] for row in data["configured"]}, {"unknown"}
        )

    def test_ending_and_retiring_sessions(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return completed(argv, 0, json.dumps(RECORDS))

        commands.end_session(self.config, "-x", runner=run)
        self.assertEqual(calls[-1][-3:], ["end-session", "--", "-x"])
        self.assertEqual(
            commands.retire_session_preview(self.config, runner=run), RECORDS
        )
        self.assertEqual(calls[-1][-2:], ["retire-session", "--json"])
        commands.retire_session(self.config, "--all", runner=run)
        self.assertEqual(
            calls[-1][-3:],
            ["retire-session", "--identity=--all", "--confirm=--all"],
        )

    def test_self_test_uses_json_and_returns_failed_checks(self):
        calls = []
        report = {
            "ok": False,
            "checks": [
                {
                    "name": "session:self-test",
                    "level": "error",
                    "message": "bwrap missing",
                }
            ],
        }

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return completed(argv, 1, json.dumps(report))

        self.assertEqual(
            commands.session_self_test(self.config, runner=run), report
        )
        self.assertEqual(calls[0][0][-3:], ["doctor", "--self-test", "--json"])
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)

    def test_start_and_stop_name_the_session_after_the_separator(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return completed(argv, 0, "", "INFO: started\n")

        self.assertEqual(
            commands.start_session(self.config, "-x", runner=run).output,
            "INFO: started",
        )
        commands.stop_session(self.config, "work", runner=run)
        self.assertEqual(
            calls[0][0][-5:], ["service", "start", "ssh-session", "--", "-x"]
        )
        self.assertEqual(
            calls[1][0][-5:],
            ["service", "stop", "ssh-session", "--", "work"],
        )
        for argv, kwargs in calls:
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)


class DoctorCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        profile = self.home / ".config" / "kp-sync" / "t.toml"
        profile.write_text("")
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_doctor_json_accepts_a_failed_report_and_history(self):
        report = {
            "ok": False,
            "checks": [
                {
                    "name": "unit:socket unit",
                    "level": "error",
                    "message": "missing",
                }
            ],
        }
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return completed(argv, 1, json.dumps(report))

        self.assertEqual(
            commands.doctor(self.config, history=True, runner=run), report
        )
        self.assertEqual(calls[0][0][-3:], ["doctor", "--json", "--history"])
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)

    def test_only_known_unit_fixes_get_exact_commands(self):
        self.assertEqual(
            commands.doctor_fix_arguments("unit:daemon service"),
            ["service", "install", "daemon"],
        )
        self.assertEqual(
            commands.doctor_fix_arguments("unit-enabled:kp-sync.socket"),
            ["service", "enable", "daemon"],
        )
        self.assertIsNone(commands.doctor_fix_arguments("udevmon:config"))
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return completed(argv, 0, "", "INFO: installed\n")

        commands.doctor_fix(self.config, "unit:socket unit", runner=run)
        self.assertEqual(calls[0][-3:], ["service", "install", "daemon"])
        with self.assertRaisesRegex(CommandError, "refused"):
            commands.doctor_fix(
                self.config,
                "unit:socket unit",
                runner=lambda argv, **kwargs: completed(
                    argv, 1, "", "refused"
                ),
            )
        with self.assertRaisesRegex(CommandError, "no automatic fix"):
            commands.doctor_fix(self.config, "key-file", runner=run)


class HistoryCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        profile = self.home / ".config" / "kp-sync" / "t.toml"
        profile.write_text("")
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_history_and_restore_use_exact_arguments_and_gui_ui(self):
        calls = []
        report = {
            "versions": [],
            "backups": [],
            "foreign": [],
            "database": None,
        }

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if "history" in argv:
                return completed(argv, 0, json.dumps(report))
            return completed(argv, 0, "", "INFO: restore preview\n")

        self.assertEqual(commands.history(self.config, runner=run), report)
        preview = commands.restore_preview(
            self.config, "version", "a" * 64, "merge", runner=run
        )
        self.assertIn("restore preview", preview.output)
        self.assertEqual(calls[0][0][-2:], ["history", "--json"])
        self.assertEqual(
            calls[1][0][-5:],
            ["restore", "--version", "a" * 64, "--merge", "--dry-run"],
        )
        commands.restore(
            self.config, "backup", "pass-backup.kdbx", "replace", runner=run
        )
        self.assertEqual(
            calls[2][0][-6:],
            [
                "--ui",
                "gui",
                "restore",
                "--backup",
                "pass-backup.kdbx",
                "--replace",
            ],
        )
        # It may wait on a question: no time limit.
        self.assertIsNone(calls[2][1]["timeout"])
        self.assertTrue(
            all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)
        )

    def test_restore_rejects_unknown_sources_modes_and_failed_previews(self):
        with self.assertRaisesRegex(CommandError, "unknown restore source"):
            commands.restore_preview(self.config, "unknown", "x")
        with self.assertRaisesRegex(CommandError, "unknown restore mode"):
            commands.restore_preview(self.config, "version", "x", "all")
        with self.assertRaisesRegex(CommandError, "refused"):
            commands.restore_preview(
                self.config,
                "version",
                "x",
                runner=lambda argv, **kwargs: completed(
                    argv, 1, "", "refused"
                ),
            )


class MaintenanceCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        profile = self.home / ".config" / "kp-sync" / "t.toml"
        profile.write_text("")
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_previews_and_applies_use_explicit_json_scopes(self):
        cleanup = {
            "apply": False,
            "stores": {"runtime": {"candidates": [], "blocked": []}},
            "errors": [],
        }
        repair = {
            "apply": False,
            "versions": {},
            "blocked": [],
            "stores": {},
        }
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            report = cleanup if "cleanup" in argv else repair
            return completed(
                argv, 1 if report.get("errors") else 0, json.dumps(report)
            )

        self.assertEqual(
            commands.cleanup_preview(self.config, runner=run), cleanup
        )
        commands.cleanup_apply(self.config, "cloud", runner=run)
        commands.cleanup_apply(self.config, "runtime", runner=run)
        self.assertEqual(calls[0][0][-2:], ["cleanup", "--json"])
        self.assertEqual(
            calls[1][0][-6:],
            [
                "cleanup",
                "--json",
                "--store",
                "cloud",
                "--confirm-writers-paused",
                "--apply",
            ],
        )
        self.assertEqual(
            calls[2][0][-4:], ["cleanup", "--json", "--runtime", "--apply"]
        )
        commands.repair_history_preview(self.config, runner=run)
        commands.repair_history_apply(self.config, runner=run)
        self.assertEqual(
            calls[4][0][-4:],
            [
                "repair-history",
                "--json",
                "--apply",
                "--confirm-writers-paused",
            ],
        )
        self.assertTrue(
            all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)
        )

    def test_an_error_before_the_report_is_shown(self):
        def run(argv, **kwargs):
            return completed(argv, 1, "", "ERROR: cannot reach PyPI\n")

        for call in (
            commands.upgrade_check,
            commands.cleanup_preview,
            commands.repair_history_preview,
        ):
            with (
                self.subTest(call=call.__name__),
                self.assertRaisesRegex(CommandError, "cannot reach PyPI"),
            ):
                call(self.config, runner=run)

    def test_cleanup_refuses_an_implicit_scope(self):
        with self.assertRaisesRegex(CommandError, "explicit scope"):
            commands.cleanup_apply(self.config, "")
        from kp_sync.cli import _build_parser

        parser = _build_parser()
        self.assertTrue(parser.parse_args(["cleanup", "--json"]).json)
        self.assertTrue(parser.parse_args(["repair-history", "--json"]).json)


class UpgradeCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        profile = self.home / ".config" / "kp-sync" / "t.toml"
        profile.write_text("")
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_check_and_apply_commands_are_exact_and_accept_refusals(self):
        calls = []
        report = {
            "installed": "0.12.0",
            "newest": "0.13.0",
            "action": "upgrade",
            "can_upgrade": False,
            "refusals": ["pending decision"],
            "extras": ["gui"],
        }

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if "--check" in argv:
                return completed(argv, 1, json.dumps(report))
            return completed(argv, 0, "", "INFO: upgraded\n")

        self.assertEqual(
            commands.upgrade_check(self.config, runner=run), report
        )
        commands.upgrade_apply(self.config, "0.13.0", "a" * 64, runner=run)
        self.assertEqual(calls[0][0][-3:], ["upgrade", "--check", "--json"])
        # Exactly the confirmed release, never killed halfway.
        self.assertEqual(
            calls[1][0][-5:],
            ["upgrade", "--yes", "0.13.0", "--sha256", "a" * 64],
        )
        self.assertIsNone(calls[1][1]["timeout"])
        self.assertTrue(
            all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)
        )

    def test_restart_window_replaces_the_process_with_new_code(self):
        from unittest.mock import Mock

        replace = Mock()
        commands.restart_window(self.config, execve=replace)
        argv = replace.call_args.args[1]
        self.assertEqual(replace.call_args.args[0], argv[0])
        self.assertEqual(argv[-3:], ["--profile", "t", "gui"])


class FakeSessions:
    def __init__(self, test, data):
        self.test = test
        self.data = data
        self.actions = []
        self.reads = 0
        self.release = threading.Event()
        self.release.set()

    def read_sessions(self):
        self.reads += 1
        return self.data

    def start_session(self, name):
        self.actions.append(("start", name))
        self.release.wait(5)
        return Outcome(0, f"INFO: started {name}")

    def stop_session(self, name):
        self.actions.append(("stop", name))
        self.release.wait(5)
        return Outcome(0, f"INFO: stopped {name}")

    def end_session(self, session_id):
        self.actions.append(("end", session_id))
        self.release.wait(5)
        return Outcome(0, f"INFO: ended {session_id}")

    def remove_session(self, name):
        self.actions.append(("remove", name))
        return f"Removed {name}."

    def add_session_dialog(self, parent=None):
        from PySide6.QtWidgets import QDialog

        self.actions.append(("add", None))
        return QDialog(parent)

    def edit_session_dialog(self, row, parent=None):
        from PySide6.QtWidgets import QDialog

        self.actions.append(("edit", row["name"]))
        return QDialog(parent)

    def retire_sessions_dialog(self, parent=None):
        from PySide6.QtWidgets import QDialog

        test = self

        class Fake(QDialog):
            def ask(self):
                test.actions.append(("records", None))

        return Fake(parent)

    def self_test_dialog(self, parent=None):
        from PySide6.QtWidgets import QDialog

        test = self

        class Fake(QDialog):
            def ask(self):
                test.actions.append(("self-test", None))

        return Fake(parent)


SESSIONS = {
    "configured": [
        {"name": "lab", "target": "lab", "mode": "ro", "state": "inactive"},
        {
            "name": "work",
            "target": "bob@server",
            "mode": "rw",
            "state": "active",
        },
    ],
    "live": [
        {
            "id": "aabbccdd",
            "host": "server",
            "user": "bob",
            "mode": "rw",
            "expires": time.time() + 3600,
            "owner_alive": True,
            "expired": False,
        },
        {
            "id": "11223344",
            "host": "old",
            "user": None,
            "mode": "ro",
            "expires": 0,
            "owner_alive": False,
            "expired": True,
        },
    ],
}


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class SessionsPageTest(QtCase):
    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)

    def page(self, data=SESSIONS):
        from kp_sync.gui.app import SessionsPage

        self.fake = FakeSessions(self, data)
        page = SessionsPage(self.fake)
        self.addCleanup(page.deleteLater)
        page.load()
        self.wait_for(
            lambda: page.configured.rowCount() == len(data["configured"])
        )
        self.wait_for(lambda: not page.reading.running)
        self.settle(None, 0.02)
        return page

    def test_rows_and_buttons_follow_the_service_state(self):
        page = self.page()
        self.assertEqual(page.live.rowCount(), 2)
        self.assertEqual(page.live.item(1, 3).text(), "expired")
        self.assertEqual(page.live.item(1, 4).text(), "gone")
        self.assertFalse(page.start.isEnabled() or page.stop.isEnabled())
        page.configured.selectRow(0)
        self.assertTrue(page.start.isEnabled())
        self.assertFalse(page.stop.isEnabled())
        page.configured.selectRow(1)
        self.assertFalse(page.start.isEnabled())
        self.assertTrue(page.stop.isEnabled())

    def test_edit_opens_the_selected_session(self):
        # PLAN 34.
        page = self.page()
        self.assertFalse(page.edit.isEnabled())
        page.configured.selectRow(1)
        self.assertTrue(page.edit.isEnabled())
        reads = self.fake.reads
        page.edit.click()
        self.assertEqual(self.fake.actions, [("edit", "work")])
        page.dialogs[-1].reject()
        self.wait_for(lambda: self.fake.reads > reads)

    def test_one_action_at_a_time_then_read_again(self):
        page = self.page()
        page.configured.selectRow(0)
        self.fake.release.clear()
        page.start.click()
        self.wait_for(lambda: self.fake.actions)
        self.assertFalse(page.start.isEnabled())
        page.act("start")
        self.assertEqual(self.fake.actions, [("start", "lab")])
        reads = self.fake.reads
        self.fake.release.set()
        self.wait_for(lambda: "started lab" in page.message.text())
        self.wait_for(lambda: self.fake.reads > reads)
        page.configured.selectRow(1)
        page.stop.click()
        self.wait_for(lambda: "stopped work" in page.message.text())
        self.assertEqual(
            self.fake.actions, [("start", "lab"), ("stop", "work")]
        )

    def test_end_now_asks_first(self):
        page = self.page()
        self.assertFalse(page.end.isEnabled())
        page.live.selectRow(0)
        self.assertTrue(page.end.isEnabled())
        with patch.object(page, "confirm_end", return_value=False):
            page.end.click()
        self.assertEqual(self.fake.actions, [])
        with patch.object(page, "confirm_end", return_value=True) as asked:
            page.end.click()
            self.wait_for(lambda: "ended aabbccdd" in page.message.text())
        self.assertEqual(asked.call_args[0][0]["id"], "aabbccdd")
        self.assertEqual(self.fake.actions, [("end", "aabbccdd")])

    def test_end_now_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        page = self.page()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_end(SESSIONS["live"][0]))
        self.assertIn("No", seen[0])

    def test_add_and_remove(self):
        page = self.page()
        self.assertTrue(page.add.isEnabled())
        page.add.click()
        self.assertEqual(self.fake.actions, [("add", None)])
        page.dialogs[0].reject()
        self.assertEqual(page.dialogs, [])
        page.configured.selectRow(1)  # active: stop it first
        self.assertFalse(page.remove.isEnabled())
        with patch.object(page, "confirm_remove", return_value=True) as ask:
            page.remove_selected()
        ask.assert_not_called()
        self.assertIn("Stop work", page.message.text())
        page.configured.selectRow(0)
        self.assertTrue(page.remove.isEnabled())
        with patch.object(page, "confirm_remove", return_value=False):
            page.remove.click()
        self.assertEqual(len(self.fake.actions), 1)
        with patch.object(page, "confirm_remove", return_value=True):
            page.remove.click()
        self.wait_for(lambda: "Removed lab." in page.message.text())
        self.assertEqual(self.fake.actions[-1], ("remove", "lab"))

    def test_old_records_open_their_dialog(self):
        page = self.page()
        page.old_records.click()
        self.assertEqual(self.fake.actions, [("records", None)])
        page.dialogs[0].reject()
        self.assertEqual(page.dialogs, [])

    def test_self_test_asks_before_it_runs(self):
        page = self.page()
        with patch.object(page, "confirm_self_test", return_value=False):
            page.self_test.click()
        self.assertEqual(self.fake.actions, [])
        with patch.object(page, "confirm_self_test", return_value=True) as ask:
            page.self_test.click()
        ask.assert_called_once_with()
        self.assertEqual(self.fake.actions, [("self-test", None)])
        page.dialogs[0].reject()
        self.assertEqual(page.dialogs, [])

    def test_self_test_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        page = self.page()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_self_test())
        self.assertIn("No", seen[0])

    def test_no_password_field(self):
        from PySide6.QtWidgets import QLineEdit

        page = self.page()
        self.assertEqual(page.findChildren(QLineEdit), [])

    def test_without_a_provider_it_stays_empty(self):
        from kp_sync.gui.app import SessionsPage

        page = SessionsPage(None)
        self.addCleanup(page.deleteLater)
        page.load()
        page.act("start")
        page.end_selected()
        page.open_old_records()
        page.open_self_test()
        self.assertEqual(page.configured.rowCount(), 0)
        self.assertFalse(page.start.isEnabled())
        self.assertFalse(page.old_records.isEnabled())
        self.assertFalse(page.self_test.isEnabled())
        self.assertFalse(page.end.isEnabled())


class FakeDoctor:
    def __init__(self, report):
        self.report = report
        self.reads = []
        self.dialog_checks = []

    def doctor_report(self, history=False):
        self.reads.append(history)
        return self.report

    def doctor_fix_dialog(self, check, parent=None):
        from PySide6.QtWidgets import QDialog

        self.dialog_checks.append(check["name"])
        return QDialog(parent)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DoctorPageTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_on_demand_check_sorts_and_offers_only_known_fixes(self):
        from kp_sync.gui.app import DoctorPage

        report = {
            "ok": False,
            "checks": [
                {
                    "name": "host",
                    "level": "ok",
                    "message": "identity ok",
                },
                {
                    "name": "unit:daemon service",
                    "level": "ok",
                    "message": "installed",
                },
                {
                    "name": "udevmon:config",
                    "level": "warning",
                    "message": "no actions",
                },
                {
                    "name": "unit:socket unit",
                    "level": "error",
                    "message": "missing",
                },
            ],
        }
        fake = FakeDoctor(report)
        page = DoctorPage(fake)
        self.addCleanup(page.deleteLater)
        page.show_snapshot(None)
        self.assertEqual(fake.reads, [])
        page.history.setChecked(True)
        page.check.click()
        self.wait_for(lambda: page.table.rowCount() == 4)
        self.assertEqual(fake.reads, [True])
        self.assertEqual(page.table.item(0, 0).text(), "unit:socket unit")
        self.assertEqual(page.table.item(1, 0).text(), "udevmon:config")
        self.assertEqual(page.table.item(2, 0).text(), "host")
        self.assertEqual(page.table.item(3, 0).text(), "unit:daemon service")
        self.assertIsInstance(
            page.table.cellWidget(0, 3),
            __import__(
                "PySide6.QtWidgets", fromlist=["QPushButton"]
            ).QPushButton,
        )
        self.assertIsNone(page.table.cellWidget(1, 3))
        self.assertIsNone(page.table.cellWidget(3, 3))
        page.table.cellWidget(0, 3).click()
        self.assertEqual(fake.dialog_checks, ["unit:socket unit"])
        page.dialogs[0].reject()
        self.assertEqual(page.dialogs, [])

    def test_without_provider_it_stays_read_only(self):
        from kp_sync.gui.app import DoctorPage

        page = DoctorPage(None)
        self.addCleanup(page.deleteLater)
        page.run()
        self.assertEqual(page.table.rowCount(), 0)
        self.assertFalse(page.check.isEnabled())

    def test_errors_from_doctor_are_shown(self):
        from kp_sync.gui.app import DoctorPage

        class Broken(FakeDoctor):
            def doctor_report(self, history=False):
                raise CommandError("cannot inspect system")

        page = DoctorPage(Broken({}))
        self.addCleanup(page.deleteLater)
        page.run()
        self.wait_for(lambda: "cannot inspect" in page.message.text())
        self.assertEqual(page.table.rowCount(), 0)


class FakeHistory:
    def __init__(self, report):
        self.report = report
        self.reads = 0
        self.previews = []
        self.restores = []

    def read_history(self):
        self.reads += 1
        return self.report

    def preview_restore(self, source, value, mode):
        self.previews.append((source, value, mode))
        return Outcome(0, f"preview {source} {value} {mode}")

    def restore_dialog(self, source, value, mode, label, parent=None):
        from PySide6.QtWidgets import QDialog

        fake = self

        class Fake(QDialog):
            def start(self):
                fake.restores.append((source, value, mode, label))

        return Fake(parent)


HISTORY = {
    "database": None,
    "foreign": [{"store": "other", "root_uuid": "x"}],
    "versions": [
        {
            "sha": "a" * 64,
            "time": "2026-12-03 02:00",
            "host": "alpha",
            "parents": ["b" * 64, "c" * 64],
            "entries": 12,
        },
        {
            "sha": "b" * 64,
            "time": "2026-12-03 01:00",
            "host": "beta",
            "parents": [],
            "entries": 10,
        },
    ],
    "backups": [
        {
            "name": "20261203-pass.kdbx",
            "sha256": "d" * 64,
            "entries": None,
        }
    ],
}


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class HistoryPageTest(QtCase):
    def test_the_versions_get_most_of_the_height(self):
        # Live check: in the window, two version rows showed and nothing
        # could be resized.
        from PySide6.QtWidgets import QSplitter

        from kp_sync.gui.app import HistoryPage

        page = HistoryPage(None)
        self.addCleanup(page.deleteLater)
        page.resize(800, 680)
        page.show()
        page.versions.fill(
            [(["*", f"{n:012x}", "time", "host", ""], None) for n in range(17)]
        )
        self.app.processEvents()
        shown = page.versions.viewport().height() // page.versions.rowHeight(0)
        self.assertGreaterEqual(shown, 6)
        self.assertIsInstance(page.versions.parent(), QSplitter)
        self.assertIs(page.output.parent().parent(), page.versions.parent())

    wait_for = SessionsPageTest.wait_for

    def page(self, history=None):
        from kp_sync.gui.app import HistoryPage

        fake = history or FakeHistory(HISTORY)
        page = HistoryPage(fake)
        self.addCleanup(page.deleteLater)
        return page, fake

    def test_history_is_read_only_on_button_and_shows_both_lists(self):
        page, fake = self.page()
        page.show_snapshot(None)
        self.assertEqual(fake.reads, 0)
        page.read_button.click()
        self.wait_for(lambda: page.versions.rowCount() == 2)
        self.assertEqual(fake.reads, 1)
        self.assertEqual(page.versions.item(0, 0).text(), "|*<")
        self.assertEqual(page.versions.item(1, 0).text(), "*")
        self.assertEqual(page.backups.rowCount(), 1)
        self.assertIn("other database", page.message.text())
        page.versions.selectRow(0)
        page.preview.click()
        self.wait_for(lambda: "preview version" in page.output.toPlainText())
        self.assertEqual(fake.previews[0][2], "merge")
        self.assertIn("preview version", page.output.toPlainText())

    def test_a_preview_shown_is_always_the_current_choice(self):
        page, fake = self.page()
        page.read_button.click()
        self.wait_for(lambda: page.versions.rowCount() == 2)
        page.versions.selectRow(0)
        page.preview.click()
        self.wait_for(lambda: "preview version" in page.output.toPlainText())
        page.versions.selectRow(1)
        self.assertEqual(page.output.toPlainText(), "")
        page.preview.click()
        self.wait_for(lambda: "preview version" in page.output.toPlainText())
        page.mode.setCurrentIndex(1)
        self.assertEqual(page.output.toPlainText(), "")
        # A preview finishing after the choice changed is dropped.
        page.preview_choice = ("version", "a" * 64, "merge")
        page.previewed(Outcome(0, "stale preview"), None)
        self.assertEqual(page.output.toPlainText(), "")
        self.assertIn("preview again", page.message.text())

    def test_file_selection_and_replace_need_both_confirmations(self):
        page, fake = self.page()
        with patch(
            "kp_sync.gui.app.QFileDialog.getOpenFileName",
            return_value=("/tmp/synthetic.kdbx", "kdbx"),
        ):
            page.from_file.click()
        page.mode.setCurrentIndex(1)
        with (
            patch.object(page, "confirm_restore", return_value=False),
            patch.object(page, "confirm_replace") as second,
        ):
            page.restore.click()
        second.assert_not_called()
        self.assertEqual(fake.restores, [])
        with (
            patch.object(page, "confirm_restore", return_value=True),
            patch.object(page, "confirm_replace", return_value=False),
        ):
            page.restore.click()
        self.assertEqual(fake.restores, [])
        with (
            patch.object(page, "confirm_restore", return_value=True) as first,
            patch.object(page, "confirm_replace", return_value=True) as second,
        ):
            page.restore.click()
        first.assert_called_once_with("file", "/tmp/synthetic.kdbx", "replace")
        second.assert_called_once_with()
        self.assertEqual(
            fake.restores[0][:3], ("file", "/tmp/synthetic.kdbx", "replace")
        )
        self.assertIn("credential or merge", fake.restores[0][3])

    def test_restore_confirmations_default_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        page, _fake = self.page()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(
            page.confirm_restore("version", "aaaaaaaaaaaa", "merge")
        )
        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_replace())
        self.assertEqual(len(seen), 2)
        self.assertTrue(all("No" in text for text in seen), seen)

    def test_without_provider_it_never_reads(self):
        from kp_sync.gui.app import HistoryPage

        page = HistoryPage(None)
        self.addCleanup(page.deleteLater)
        page.load()
        self.assertFalse(page.read_button.isEnabled())
        self.assertEqual(page.versions.rowCount(), 0)


class FakeMaintenance:
    def __init__(self):
        self.cleanup_reads = 0
        self.repair_reads = 0
        self.applies = []
        self.cleanup_report = {
            "apply": False,
            # The real shape: keyed by identity, with the endpoint name.
            "stores": {
                "cloud": {
                    "endpoint": "main-cloud",
                    "candidates": ["a" * 64 + ".kdbx"],
                    "candidate_bytes": 123,
                    "blocked": [],
                },
                "runtime": {
                    "endpoint": None,
                    "candidates": ["b" * 64 + ".kdbx"],
                    "candidate_bytes": 456,
                    "blocked": [],
                },
                "blocked": {
                    "endpoint": "blocked",
                    "candidates": ["c" * 64 + ".kdbx"],
                    "candidate_bytes": 789,
                    "blocked": ["pending decision"],
                },
            },
            "errors": [],
        }
        self.repair_report = {
            "apply": False,
            "versions": {
                "d"
                * 64: {
                    "missing_from": ["cloud"],
                    "available_from": ["runtime cache"],
                    "recoverable": True,
                }
            },
            "blocked": [],
        }

    def cleanup_preview(self):
        self.cleanup_reads += 1
        return self.cleanup_report

    def repair_history_preview(self):
        self.repair_reads += 1
        return self.repair_report

    def cleanup_apply_dialog(self, scope, label, parent=None):
        from PySide6.QtWidgets import QDialog

        fake = self

        class Fake(QDialog):
            def start(self):
                fake.applies.append(("cleanup", scope, label))

        return Fake(parent)

    def repair_history_apply_dialog(self, label, parent=None):
        from PySide6.QtWidgets import QDialog

        fake = self

        class Fake(QDialog):
            def start(self):
                fake.applies.append(("repair", label))

        return Fake(parent)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class MaintenancePageTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def page(self):
        from kp_sync.gui.app import MaintenancePage

        fake = FakeMaintenance()
        page = MaintenancePage(fake)
        self.addCleanup(page.deleteLater)
        return page, fake

    def test_previews_run_only_on_buttons_and_scope_fix_is_safe(self):
        page, fake = self.page()
        page.show_snapshot(None)
        self.assertEqual((fake.cleanup_reads, fake.repair_reads), (0, 0))
        page.cleanup_read.click()
        self.wait_for(lambda: page.cleanup.rowCount() == 3)
        page.repair_read.click()
        self.wait_for(lambda: page.repair.rowCount() == 1)
        self.assertEqual((fake.cleanup_reads, fake.repair_reads), (1, 1))
        self.assertFalse(page.cleanup_apply.isEnabled())
        page.cleanup.selectRow(2)  # runtime is sorted after cloud and blocked
        self.assertTrue(page.cleanup_apply.isEnabled())
        self.assertFalse(page.writers_paused.isChecked())

    def test_shared_cleanup_needs_checkbox_and_no_default_confirmation(self):
        page, fake = self.page()
        page.preview_cleanup()
        self.wait_for(lambda: page.cleanup.rowCount() == 3)
        page.cleanup.selectRow(1)  # cloud: sorted after blocked
        self.assertFalse(page.cleanup_apply.isEnabled())
        page.writers_paused.setChecked(True)
        self.assertTrue(page.cleanup_apply.isEnabled())
        with patch.object(page, "confirm_cleanup", return_value=False):
            page.cleanup_apply.click()
        self.assertEqual(fake.applies, [])
        with patch.object(page, "confirm_cleanup", return_value=True):
            page.cleanup_apply.click()
        self.assertEqual(fake.applies[0][:2], ("cleanup", "main-cloud"))

    def test_repair_is_blocked_until_other_writers_are_paused(self):
        page, fake = self.page()
        page.preview_repair()
        self.wait_for(lambda: page.repair.rowCount() == 1)
        self.assertFalse(page.repair_apply.isEnabled())
        # The cleanup's confirmation is not the repair's.
        page.writers_paused.setChecked(True)
        self.assertFalse(page.repair_apply.isEnabled())
        page.repair_paused.setChecked(True)
        self.assertTrue(page.repair_apply.isEnabled())
        # Choosing a cleanup row leaves the repair's confirmation.
        page.preview_cleanup()
        self.wait_for(lambda: page.cleanup.rowCount() == 3)
        page.cleanup.selectRow(1)
        self.assertTrue(page.repair_paused.isChecked())
        with patch.object(page, "confirm_repair", return_value=False):
            page.repair_apply.click()
        self.assertEqual(fake.applies, [])
        with patch.object(page, "confirm_repair", return_value=True):
            page.repair_apply.click()
        self.assertEqual(fake.applies[0][0], "repair")

    def test_confirmations_default_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        page, _fake = self.page()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_cleanup("cloud"))
        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_repair())
        self.assertTrue(all("No" in text for text in seen))

    def test_without_provider_it_stays_read_only(self):
        from kp_sync.gui.app import MaintenancePage

        page = MaintenancePage(None)
        self.addCleanup(page.deleteLater)
        page.preview_cleanup()
        page.preview_repair()
        self.assertFalse(page.cleanup_read.isEnabled())
        self.assertFalse(page.repair_read.isEnabled())


class FakeUpgrade:
    def __init__(self, report=None):
        self.report = report or {
            "installed": "0.12.0",
            "newest": "0.13.0",
            "action": "upgrade",
            "can_upgrade": True,
            "refusals": [],
            "extras": ["gui"],
        }
        self.reads = 0
        self.applies = []

    def upgrade_check(self):
        self.reads += 1
        return self.report

    def upgrade_dialog(self, version, sha256, parent=None):
        from PySide6.QtWidgets import QDialog

        fake = self

        class Fake(QDialog):
            def start(self):
                fake.applies.append((version, sha256))

        return Fake(parent)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class UpgradePageTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def page(self, report=None):
        from kp_sync.gui.app import UpgradePage

        fake = FakeUpgrade(report)
        page = UpgradePage(fake)
        self.addCleanup(page.deleteLater)
        return page, fake

    def test_check_is_on_demand_and_refusals_disable_apply(self):
        page, fake = self.page()
        page.show_snapshot(None)
        self.assertEqual(fake.reads, 0)
        page.check.click()
        self.wait_for(lambda: fake.reads == 1)
        self.wait_for(lambda: page.apply.isEnabled())
        page.sha256.setText("bad")
        self.assertFalse(page.apply.isEnabled())
        page.sha256.clear()
        self.assertTrue(page.apply.isEnabled())
        fake.report = dict(
            fake.report,
            can_upgrade=True,
            refusals=["live session"],
        )
        page.check.click()
        self.wait_for(lambda: "live session" in page.refusals.toPlainText())
        self.assertFalse(page.apply.isEnabled())

    def test_upgrade_asks_with_no_as_default_before_apply(self):
        page, fake = self.page()
        page.check.click()
        self.wait_for(lambda: page.apply.isEnabled())
        with patch.object(page, "confirm_upgrade", return_value=False):
            page.apply.click()
        self.assertEqual(fake.applies, [])
        with patch.object(page, "confirm_upgrade", return_value=True) as ask:
            page.apply.click()
        ask.assert_called_once_with("0.13.0")
        self.assertEqual(fake.applies, [("0.13.0", None)])

    def test_confirmation_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        page, _fake = self.page()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_upgrade("0.13.0"))
        self.assertIn("No", seen[0])


class FakeKeePassXCCredentials:
    def __init__(self, status=None):
        self.status = status or {
            "configured": True,
            "paired": True,
            "error": None,
        }
        self.lookups = 0
        self.disconnects = 0

    def keepassxc_status(self):
        return self.status

    def keepassxc_test(self):
        self.lookups += 1
        return {
            "matched": True,
            "opens_database": True,
            "message": "The matching entry opens the local hub.",
        }

    def keepassxc_disconnect(self):
        self.disconnects += 1
        return Outcome(0, "Local pairing removed.")


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class PasswordPageKeePassXCTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def page(self, status=None):
        from kp_sync.gui.app import PasswordPage
        from kp_sync.gui.model import Snapshot

        fake = FakeKeePassXCCredentials(status)
        page = PasswordPage(fake)
        self.addCleanup(page.deleteLater)
        page.show_snapshot(Snapshot({}, False, password=False))
        self.wait_for(lambda: page.keepassxc.text())
        return page, fake

    def test_pairing_state_and_lookup_never_expose_a_password(self):
        page, fake = self.page()
        self.assertEqual(fake.lookups, 0)
        self.assertIn("paired", page.keepassxc.text())
        self.assertTrue(page.test_lookup.isEnabled())
        page.test_lookup.click()
        self.wait_for(lambda: fake.lookups == 1)
        self.wait_for(
            lambda: "opens the local hub" in page.lookup_message.text()
        )
        self.assertNotIn("password", page.lookup_message.text())

    def test_disconnect_asks_first_and_defaults_to_no(self):
        page, fake = self.page()
        with patch.object(page, "confirm_disconnect", return_value=False):
            page.disconnect.click()
        self.assertEqual(fake.disconnects, 0)
        with patch.object(page, "confirm_disconnect", return_value=True):
            page.disconnect.click()
        self.wait_for(lambda: fake.disconnects == 1)
        self.wait_for(lambda: "pairing removed" in page.lookup_message.text())

        seen = []
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm_disconnect())
        self.assertIn("No", seen[0])

    def test_unconfigured_and_corrupt_pairing_actions(self):
        page, _fake = self.page(
            {"configured": False, "paired": False, "error": None}
        )
        self.assertFalse(page.test_lookup.isEnabled())
        self.assertFalse(page.disconnect.isEnabled())
        # Lookup no longer configured, a pairing left: removable.
        page, _fake = self.page(
            {"configured": False, "paired": True, "error": None}
        )
        self.assertFalse(page.test_lookup.isEnabled())
        self.assertTrue(page.disconnect.isEnabled())
        self.assertIn("local pairing remains", page.keepassxc.text())
        page, _fake = self.page(
            {
                "configured": True,
                "paired": False,
                "error": "invalid pairing state",
            }
        )
        self.assertTrue(page.test_lookup.isEnabled())
        self.assertTrue(page.disconnect.isEnabled())


class FakeSettings:
    def __init__(self):
        from kp_sync.gui.settings import SCALARS

        self.values = {
            section: {
                setting.key: (
                    30
                    if setting.kind == "int"
                    else (
                        0.1
                        if setting.kind == "float"
                        else (
                            True
                            if setting.kind == "bool"
                            else (
                                setting.choices[0]
                                if setting.choices
                                else "value"
                            )
                        )
                    )
                )
                for setting in settings
            }
            for section, settings in SCALARS.items()
        }
        self.values["profile"]["key_file"] = "~/data/key.keyx"
        self.values["ui"]["gui"] = "auto"
        self.values["verify"]["max_entry_drop"] = 0.1
        self.tables = {
            "endpoints": [
                {"name": "cloud", "type": "rclone", "remote": "Drive:kp"}
            ],
            "apps": {"keepassxc": {"command": ["keepassxc"]}},
            "aliases": {"SERIAL:0000-0001": "Daily"},
        }
        self.saved = []
        self.table_saves = []
        self.refuse = None
        self.restarts = 0

    def settings_values(self):
        return self.values, self.tables

    def save_settings_scalars(self, values):
        self.saved.append(values)
        return "The daemon is not running."

    def save_settings_record(self, kind, original, name, value, remove=False):
        if self.refuse:
            raise self.refuse
        self.table_saves.append((kind, original, name, value, remove))
        return "The daemon is not running."

    def restart_settings_daemon(self):
        self.restarts += 1
        return "The daemon restarted."


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class SettingsPageTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def page(self):
        from kp_sync.gui.app import SettingsPage

        fake = FakeSettings()
        page = SettingsPage(fake)
        self.addCleanup(page.deleteLater)
        page.load()
        self.wait_for(lambda: page.loaded)
        return page, fake

    def test_each_record_window_says_what_to_type(self):
        # Live check: the alias window's "Name" field took the drive
        # identity, and nothing said what it should hold. PLAN 35:
        # each record is a form with a field per key.
        page, _fake = self.page()
        page.edit_record("aliases")
        dialog = page.dialogs[-1]
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.windowTitle(), "Add drive alias")
        self.assertIn("Drive identity", dialog.name.accessibleName())
        self.assertEqual(list(dialog.form.widgets), ["name"])
        self.assertEqual(dialog.form.texts(), {"name": ""})
        page.alias_table.selectRow(0)
        page.edit_record("aliases", selected=True)
        edited = page.dialogs[-1]
        self.addCleanup(edited.deleteLater)
        self.assertEqual(edited.windowTitle(), "Edit drive alias")
        self.assertEqual(edited.name.text(), "SERIAL:0000-0001")
        self.assertTrue(edited.form.texts()["name"])
        for kind, title, key in (
            ("apps", "Add application", "command"),
            ("endpoints", "Add endpoint", "remote"),
        ):
            page.edit_record(kind)
            other = page.dialogs[-1]
            self.addCleanup(other.deleteLater)
            self.assertEqual(other.windowTitle(), title)
            self.assertIn(key, other.form.widgets)

    def test_loads_scalars_and_tables_but_saves_only_changes(self):
        page, fake = self.page()
        self.assertEqual(page.endpoint_table.rowCount(), 1)
        self.assertEqual(page.app_table.rowCount(), 1)
        self.assertEqual(page.alias_table.rowCount(), 1)
        page.controls[("ui", "dialog_timeout")].setValue(42)
        page.save.click()
        self.wait_for(lambda: fake.saved)
        self.assertEqual(fake.saved[0]["ui"], {"dialog_timeout": 42})
        self.assertEqual(fake.saved[0]["profile"], {})
        self.wait_for(lambda: not page.applying)

    def test_the_outcome_of_a_save_stays_shown_after_reading_again(self):
        from kp_sync.gui import model

        page, fake = self.page()
        page.controls[("ui", "dialog_timeout")].setValue(42)
        page.save.click()
        self.wait_for(lambda: not page.applying and not page.loaded)
        outcome = page.message.text()
        self.assertIn("The daemon is not running.", outcome)
        # The next snapshot reads the file again: the outcome stays.
        page.show_snapshot(model.Snapshot({}, False))
        self.wait_for(lambda: page.loaded)
        self.assertEqual(page.message.text(), outcome)
        # A later plain reading says so again.
        page.loaded = False
        page.show_snapshot(model.Snapshot({}, False))
        self.wait_for(lambda: page.loaded)
        self.assertEqual(page.message.text(), "Settings loaded.")

    def test_save_with_no_changes_does_not_write(self):
        page, fake = self.page()
        page.save.click()
        self.assertEqual(fake.saved, [])
        self.assertIn("No settings changed", page.message.text())

    def test_table_edit_uses_a_form_and_preserves_the_rest(self):
        page, fake = self.page()
        page.endpoint_table.selectRow(0)
        release = threading.Event()

        def save_record(*args):
            release.wait(5)
            return "The daemon is not running."

        with patch.object(
            page, "save_record", side_effect=save_record
        ) as save:
            page.endpoints_edit.click()
            dialog = page.dialogs[0]
            self.assertTrue(dialog.close_button.isDefault())
            dialog.form.widgets["remote"].setText("Drive:new")
            dialog.save_button.click()
            self.wait_for(lambda: save.called)
            self.assertFalse(dialog.close_button.isEnabled())
            dialog.reject()
            self.assertTrue(dialog.isVisible())
            release.set()
            self.wait_for(lambda: dialog.close_button.isEnabled())
        self.assertEqual(save.call_args.args[0], "endpoints")
        # Found by what it was, not by its row.
        self.assertEqual(save.call_args.args[1], fake.tables["endpoints"][0])
        self.assertEqual(save.call_args.args[3]["remote"], "Drive:new")

    def test_a_save_during_a_table_read_is_read_again(self):
        page, fake = self.page()
        gate = threading.Event()
        reads = []
        read = fake.settings_values

        def slow():
            reads.append(len(reads))
            if len(reads) == 1:
                gate.wait(5)  # read before the second save wrote
                return read()
            values, tables = read()
            tables = dict(tables, aliases={"SERIAL:0000-0002": "Weekly"})
            return values, tables

        fake.settings_values = slow
        page.reload_tables()  # after one save
        page.reload_tables()  # after another, while the first reads
        gate.set()
        self.wait_for(lambda: "SERIAL:0000-0002" in page.tables["aliases"])
        self.assertEqual(len(reads), 2)
        self.assertEqual(page.alias_table.rowCount(), 1)

    def test_tables_are_redrawn_only_on_the_gui_thread(self):
        page, fake = self.page()
        threads = []
        fill = page.fill_tables

        def recorded():
            threads.append(threading.current_thread())
            fill()

        page.fill_tables = recorded
        page.app_table.selectRow(0)
        page.apps_edit.click()
        dialog = page.dialogs[0]
        dialog.save_button.click()
        self.wait_for(lambda: fake.table_saves and threads)
        self.assertEqual(
            fake.table_saves[0][:3],
            ("apps", ("keepassxc", {"command": ["keepassxc"]}), "keepassxc"),
        )
        self.assertEqual(threads, [threading.main_thread()])

    def test_a_failed_remove_still_shows_the_row(self):
        from PySide6.QtWidgets import QMessageBox

        from kp_sync.gui.settings import SettingsError

        page, fake = self.page()
        fake.refuse = SettingsError("synthetic refusal")
        page.alias_table.selectRow(0)
        with patch.object(
            QMessageBox,
            "question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            page.aliases_remove.click()
        self.wait_for(lambda: not page.applying)
        self.assertIn("synthetic refusal", page.message.text())
        self.assertEqual(page.alias_table.rowCount(), 1)
        self.assertIn("SERIAL:0000-0001", page.tables["aliases"])

    def test_removing_a_row_asks_with_no_as_default(self):
        page, fake = self.page()
        page.alias_table.selectRow(0)
        from PySide6.QtWidgets import QMessageBox

        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ):
            page.aliases_remove.click()
        self.assertEqual(fake.table_saves, [])
        with patch.object(
            QMessageBox,
            "question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            page.aliases_remove.click()
        self.wait_for(lambda: fake.table_saves)
        self.assertEqual(
            fake.table_saves[0],
            ("aliases", ("SERIAL:0000-0001", "Daily"), None, None, True),
        )

    def test_without_provider_does_not_load_or_save(self):
        from kp_sync.gui.app import SettingsPage

        page = SettingsPage(None)
        self.addCleanup(page.deleteLater)
        page.load()
        page.save_now()
        self.assertFalse(page.save.isEnabled())


class ProfileCommandsTest(Base):
    def setUp(self):
        super().setUp()
        profiles = self.home / ".config" / "kp-sync"
        profiles.mkdir(parents=True, exist_ok=True)
        for name in ("work.toml", "lab.toml", "config.toml"):
            (profiles / name).write_text("")

    def test_profiles_are_names_and_start_detached_without_a_shell(self):
        # config.toml is the default profile, never one named "config".
        found = commands.profiles(home=self.home)
        self.assertIsNone(found[0])
        self.assertNotIn("config", found)
        self.assertTrue({"lab", "work"}.issubset(found))
        calls = []

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))

        commands.open_profile("lab", popen=popen, environment={"X": "Y"})
        self.assertEqual(calls[0][0][-3:], ["--profile", "lab", "gui"])
        self.assertTrue(calls[0][1]["start_new_session"])
        self.assertNotIn("shell", calls[0][1])
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)
        self.assertEqual(calls[0][1]["env"], {"X": "Y"})
        commands.open_profile(None, popen=popen)
        self.assertEqual(calls[1][0][-2:], ["kp_sync", "gui"])
        self.assertNotIn("--profile", calls[1][0])
        for bad in ("-bad", "config"):
            with self.assertRaisesRegex(CommandError, "invalid profile"):
                commands.open_profile(bad, popen=popen)

    def test_join_previews_and_applies_without_creating_a_database(self):
        from kp_sync.gui.commands import NewDatabase

        answers = NewDatabase(
            profile="work",
            remote="Drive:kp",
            key_file="~/key.keyx",
            drive_dir="kp",
            desktop=False,
        )
        calls = []
        timeouts = []

        def run(*args, **kwargs):
            calls.append(args)
            timeouts.append(kwargs.get("timeout", "default"))
            return Outcome(0, "planned")

        with (
            patch.object(commands, "profile_exists", return_value=False),
            patch.object(commands, "run_kp_sync", side_effect=run),
        ):
            self.assertEqual(
                commands.join_database_plan(
                    answers, folder=lambda answers: "used"
                ),
                "planned",
            )
            # Nothing to join: refused before any setup.
            for state in ("missing", "empty"):
                with (
                    self.subTest(state=state),
                    self.assertRaisesRegex(CommandError, "no database"),
                ):
                    commands.join_database_plan(
                        answers, folder=lambda answers: state
                    )
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                commands.join_database_apply(answers).output, "planned"
            )
        # Its first sync may wait on a question: never killed.
        self.assertIsNone(timeouts[1])
        self.assertIn("--dry-run", calls[0])
        self.assertIn("--yes", calls[1])
        self.assertIn("--no-desktop", calls[0])
        self.assertNotIn("history", calls[0])
        self.assertNotIn("KeePassXC", " ".join(calls[0]))

    def test_join_refuses_an_existing_profile_before_setup(self):
        answers = commands.NewDatabase(
            profile="work",
            remote="Drive:kp",
            key_file="~/key.keyx",
            drive_dir="kp",
        )
        with patch.object(commands, "profile_exists", return_value=True):
            for call in (
                commands.join_database_plan,
                commands.join_database_apply,
            ):
                with self.assertRaisesRegex(
                    CommandError, "exists already"
                ) as caught:
                    call(answers)
                # How to finish a setup that stopped partway.
                self.assertIn(
                    "kp-sync setup --yes --runtime-hub", str(caught.exception)
                )
                self.assertIn("-- work", str(caught.exception))


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class JoinDatabaseDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def dialog(self):
        from kp_sync.gui.wizards import JoinDatabaseDialog

        self.plans = []
        self.applies = []
        release = threading.Event()
        release.set()

        def plan(answers):
            self.plans.append(answers)
            return "write profile\ninstall units\nfirst sync"

        def apply(answers):
            self.applies.append(answers)
            release.wait(5)
            return Outcome(0, "INFO: joined\n")

        dialog = JoinDatabaseDialog(plan, apply)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.profile.setText("work")
        dialog.remote.setText("Drive:kp")
        dialog.key_file.setText("~/key.keyx")
        self.wait_for(lambda: dialog.preview.isEnabled())
        return dialog, release

    def test_a_database_without_a_key_file_joins(self):
        dialog, _release = self.dialog()
        self.assertIsNone(dialog.key.create)
        dialog.key_file.setText("")
        self.assertFalse(dialog.preview.isEnabled())
        dialog.key.none.setChecked(True)
        self.assertTrue(dialog.preview.isEnabled())
        dialog.preview.click()
        self.wait_for(lambda: dialog.apply_button.isEnabled())
        self.assertIsNone(self.plans[0].key_file)

    def test_preview_is_required_and_apply_defaults_to_no(self):
        dialog, _release = self.dialog()
        self.assertFalse(dialog.apply_button.isEnabled())
        with patch.object(dialog, "confirm", return_value=True):
            dialog.confirm_and_apply()
        self.assertEqual(self.applies, [])
        dialog.preview.click()
        self.wait_for(lambda: dialog.apply_button.isEnabled())
        self.assertEqual(len(self.plans), 1)
        self.assertFalse(self.plans[0].desktop)
        with patch.object(dialog, "confirm", return_value=False):
            dialog.apply_button.click()
        self.assertEqual(self.applies, [])
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply_button.click()
        self.wait_for(lambda: self.applies)
        self.wait_for(lambda: "joined" in dialog.output.toPlainText())

    def test_a_preview_finishing_after_an_edit_enables_nothing(self):
        dialog, _release = self.dialog()
        gate = threading.Event()
        plan = dialog._plan

        def slow(answers):
            gate.wait(5)
            return plan(answers)

        dialog._plan = slow
        dialog.preview.click()
        dialog.remote.setText("")  # while it runs: required, cleared
        gate.set()
        self.wait_for(lambda: "preview again" in dialog.output.toPlainText())
        self.assertFalse(dialog.preview.isEnabled())
        dialog.remote.setText("Drive:kp2")
        self.assertTrue(dialog.preview.isEnabled())
        self.assertFalse(dialog.apply_button.isEnabled())
        with patch.object(dialog, "confirm", return_value=True):
            dialog.confirm_and_apply()
        self.assertEqual(self.applies, [])
        # Previewed again, Set up applies exactly what was previewed.
        dialog._plan = plan
        dialog.preview.click()
        self.wait_for(lambda: dialog.apply_button.isEnabled())
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply_button.click()
        self.wait_for(lambda: self.applies)
        self.assertEqual(self.applies[0].remote, "Drive:kp2")

    def test_apply_cannot_close_in_flight(self):
        dialog, release = self.dialog()
        release.clear()
        dialog.preview.click()
        self.wait_for(lambda: dialog.apply_button.isEnabled())
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply_button.click()
        self.wait_for(lambda: self.applies)
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: dialog.close_button.isEnabled())

    def test_confirmation_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        dialog, _release = self.dialog()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(dialog.confirm())
        self.assertIn("No", seen[0])


RECORDS = {
    "candidates": [
        {
            "identity": "session:old:aabbccdd",
            "eligible": True,
            "reason": "requires explicit owner confirmation",
        },
        {
            "identity": "session:live:11223344",
            "eligible": False,
            "reason": "a runtime session record still exists",
        },
    ],
    "shared_stores": {"cloud": "read", "pendrive": "unavailable"},
}


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class AddSessionDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def dialog(self, *, enabled=True, save_error=None, after=None):
        from kp_sync.gui.session_setup import SessionSetupError
        from kp_sync.gui.wizards import AddSessionDialog

        self.saved = []
        self.restarts = []
        self.release = threading.Event()
        self.release.set()

        def save(session):
            self.saved.append(session)
            self.release.wait(5)
            if save_error:
                raise SessionSetupError(save_error)

        def restart():
            self.restarts.append(True)
            return "The daemon restarted with the change."

        dialog = AddSessionDialog(
            {"mode": "ro", "mount_dir": "~/kp", "enabled": enabled},
            lambda target: (False, f"cannot log in to {target}"),
            save,
            lambda: after,
            restart,
        )
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        return dialog

    def test_editing_starts_from_the_written_table(self):
        # PLAN 34: what the file has, not the defaults.
        from kp_sync.gui.wizards import AddSessionDialog

        saved = []
        dialog = AddSessionDialog(
            {"mode": "ro", "mount_dir": "~/kp", "enabled": True},
            lambda target: (True, ""),
            saved.append,
            lambda: "The daemon is not running.",
            None,
            initial={"target": "lab", "mode": "rw", "unconfined": True},
            name="lab",
        )
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.windowTitle(), "Edit the SSH session lab")
        self.assertEqual(dialog.mode.currentData(), "rw")
        self.assertTrue(dialog.unconfined.isChecked())
        self.assertEqual(dialog.mount_dir.text(), "")
        self.assertTrue(dialog.save.isEnabled())
        dialog.save.click()
        self.wait_for(lambda: saved and not dialog.applying)
        self.assertEqual(
            (saved[0].name, saved[0].target, saved[0].unconfined),
            ("lab", "lab", True),
        )

    def fill(self, dialog):
        dialog.name.setText("work")
        dialog.target.setText("bob@server")
        dialog.mode.setCurrentIndex(1)

    def test_saved_once_then_restart_asked(self):
        dialog = self.dialog()
        self.assertFalse(dialog.save.isEnabled())
        self.fill(dialog)
        self.release.clear()
        with patch.object(dialog, "confirm_restart", return_value=True):
            dialog.save.click()
            self.wait_for(lambda: self.saved)
            self.assertFalse(dialog.close_button.isEnabled())
            dialog.reject()
            self.assertTrue(dialog.isVisible())
            self.release.set()
            self.wait_for(lambda: not dialog.applying)
        session = self.saved[0]
        self.assertEqual(
            (session.name, session.target, session.mode, session.mount_dir),
            ("work", "bob@server", "rw", None),
        )
        self.assertEqual(self.restarts, [True])
        self.assertIn("restarted", dialog.message.text())
        self.assertFalse(dialog.save.isEnabled())
        self.assertFalse(dialog.name.isEnabled())
        dialog.save_now()
        self.assertEqual(len(self.saved), 1)

    def test_later_or_busy_means_no_restart(self):
        dialog = self.dialog()
        self.fill(dialog)
        with patch.object(dialog, "confirm_restart", return_value=False):
            dialog.save.click()
            self.wait_for(lambda: dialog.saved and not dialog.applying)
        self.assertEqual(self.restarts, [])
        self.assertIn("keeps the old settings", dialog.message.text())
        busy = self.dialog(after="The daemon is busy (a drive).")
        self.fill(busy)
        with patch.object(busy, "confirm_restart") as asked:
            busy.save.click()
            self.wait_for(lambda: busy.saved and not busy.applying)
        asked.assert_not_called()
        self.assertIn("busy", busy.message.text())

    def test_a_refusal_is_shown_and_can_be_corrected(self):
        dialog = self.dialog(save_error="a session named work exists")
        self.fill(dialog)
        dialog.save.click()
        self.wait_for(lambda: not dialog.applying and self.saved)
        self.settle(None, 0.02)
        self.assertIn("exists", dialog.message.text())
        self.assertEqual(dialog.message.text().count("SessionSetupError"), 0)
        self.assertTrue(dialog.save.isEnabled())
        self.assertTrue(dialog.name.isEnabled())

    def test_login_check_and_no_password_field(self):
        from PySide6.QtWidgets import QLineEdit

        dialog = self.dialog(enabled=False)
        dialog.target.setText("bob@server")
        dialog.check.click()
        self.wait_for(lambda: "cannot log in" in dialog.message.text())
        for field in dialog.findChildren(QLineEdit):
            self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Normal)

    def test_restart_defaults_to_later(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        dialog = self.dialog()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(dialog.confirm_restart())
        self.assertEqual(seen, ["Later"])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RetireSessionsDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def dialog(self, report=RECORDS, outcome=None):
        from kp_sync.gui.wizards import RetireSessionsDialog

        self.asked = 0
        self.retired = []
        self.release = threading.Event()
        self.release.set()

        def preview():
            self.asked += 1
            if isinstance(report, Exception):
                raise report
            return report

        def retire(identity):
            self.retired.append(identity)
            self.release.wait(5)
            return outcome or Outcome(0, "retired")

        dialog = RetireSessionsDialog(preview, retire)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.ask()
        self.wait_for(lambda: self.asked and not dialog.task.running)
        self.settle(None, 0.05)
        return dialog

    def test_only_eligible_records_can_be_retired(self):
        dialog = self.dialog()
        self.assertEqual(dialog.list.count(), 2)
        self.assertIn("pendrive", dialog.message.text())
        dialog.list.setCurrentRow(1)
        self.assertIsNone(dialog.selected())
        self.assertFalse(dialog.retire.isEnabled())
        dialog.list.setCurrentRow(0)
        self.assertEqual(dialog.selected(), "session:old:aabbccdd")
        self.assertTrue(dialog.retire.isEnabled())

    def test_confirmed_then_listed_again(self):
        dialog = self.dialog(outcome=Outcome(3, "retired locally"))
        dialog.list.setCurrentRow(0)
        with patch.object(dialog, "confirm", return_value=False):
            dialog.retire.click()
        self.assertEqual(self.retired, [])
        self.release.clear()
        with patch.object(dialog, "confirm", return_value=True) as asked:
            dialog.retire.click()
        asked.assert_called_once_with("session:old:aabbccdd")
        self.wait_for(lambda: self.retired)
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.release.set()
        self.wait_for(lambda: self.asked == 2 and not dialog.task.running)
        self.settle(None, 0.05)
        self.assertEqual(self.retired, ["session:old:aabbccdd"])
        self.assertIn("retired locally", dialog.message.text())
        self.assertIn("still has to receive it", dialog.message.text())
        self.assertTrue(dialog.close_button.isEnabled())

    def test_the_answer_in_sentences(self):
        from kp_sync.gui.wizards import retire_session_text

        answer = {
            "identity": "session:old:aabbccdd",
            "retired": True,
            "publication_error": None,
            "shared_stores": {"cloud": "published"},
        }
        self.assertEqual(
            retire_session_text(Outcome(0, "x", json.dumps(answer))),
            "Retired session:old:aabbccdd.\ncloud: published",
        )
        answer.update(retired=False, publication_error="cloud refused")
        text = retire_session_text(Outcome(3, "x", json.dumps(answer)))
        self.assertIn("was not retired", text)
        self.assertIn("cloud refused", text)
        self.assertEqual(
            retire_session_text(Outcome(1, "ERROR: no")), "ERROR: no"
        )

    def test_a_failed_preview_offers_nothing(self):
        dialog = self.dialog(CommandError("ERROR: history unreadable"))
        self.assertEqual(dialog.list.count(), 0)
        self.assertIn("history unreadable", dialog.message.text())
        self.assertFalse(dialog.retire.isEnabled())

    def test_the_confirmation_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        dialog = self.dialog()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(dialog.confirm("session:old:aabbccdd"))
        self.assertIn("No", seen[0])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DoctorFixDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_exact_command_defaults_to_cancel_and_cannot_close_in_flight(self):
        from kp_sync.gui.wizards import DoctorFixDialog

        release = threading.Event()
        applied = []

        def apply():
            applied.append(True)
            release.wait(5)
            return Outcome(0, "INFO: repaired\n")

        dialog = DoctorFixDialog(
            {"name": "unit:socket unit", "message": "missing"},
            "python -m kp_sync service install daemon",
            apply,
        )
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self.assertTrue(dialog.close_button.isDefault())
        self.assertFalse(dialog.apply.isDefault())
        dialog.apply.click()
        self.wait_for(lambda: applied)
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: "repaired" in dialog.message.text())
        self.assertTrue(dialog.close_button.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RestoreDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_restore_dialog_cannot_close_until_result_is_seen(self):
        from kp_sync.gui.wizards import RestoreDialog

        release = threading.Event()

        def apply():
            release.wait(5)
            return Outcome(0, "INFO: restored\n")

        dialog = RestoreDialog("version", "Restore aaaa using merge.", apply)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: "restored" in dialog.output.toPlainText())
        self.assertTrue(dialog.close_button.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class MaintenanceApplyDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_apply_dialog_cannot_close_until_json_result_is_seen(self):
        from kp_sync.gui.wizards import MaintenanceApplyDialog

        release = threading.Event()

        def apply():
            release.wait(5)
            return {"deleted": ["a.kdbx"]}

        dialog = MaintenanceApplyDialog(
            "Cleanup", "Deleting one previewed file.", apply
        )
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: '"deleted"' in dialog.output.toPlainText())
        self.assertTrue(dialog.close_button.isEnabled())
        self.assertEqual(dialog.message.text(), "Maintenance finished.")

    def test_refusals_in_the_report_are_not_finished(self):
        from kp_sync.gui.wizards import MaintenanceApplyDialog

        for report in (
            {"errors": ["runtime history/recovery changed"], "stores": {}},
            {"errors": [], "stores": {"cloud": {"blocked": ["pending"]}}},
            {"blocked": ["unavailable history: cloud"], "stores": {}},
        ):
            with self.subTest(report=report):
                dialog = MaintenanceApplyDialog("Cleanup", "x", lambda: None)
                self.addCleanup(dialog.deleteLater)
                dialog.applied(report, None)
                self.assertIn("did not finish", dialog.message.text())

    def test_a_blocked_store_is_one_error(self):
        from kp_sync.gui.wizards import MaintenanceApplyDialog

        # Applied, its blocker is also raised as the store's error.
        dialog = MaintenanceApplyDialog("Cleanup", "x", lambda: None)
        self.addCleanup(dialog.deleteLater)
        dialog.applied(
            {
                "errors": ["cloud: ValueError: store history is absent"],
                "stores": {
                    "cloud": {"blocked": ["store history is absent"]},
                    "runtime": {"blocked": []},
                },
            },
            None,
        )
        self.assertIn("1 error(s)", dialog.message.text())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RestoreDialogTest(QtCase):
    def test_the_exit_status_decides_what_it_says(self):
        from kp_sync.gui.wizards import RestoreDialog

        for code, text in (
            (0, "Restore finished."),
            (1, "could not finish"),
            (3, "waiting for a decision"),
            (4, "did not reach every copy"),
        ):
            with self.subTest(code=code):
                dialog = RestoreDialog("version", "x", lambda: None)
                self.addCleanup(dialog.deleteLater)
                dialog.applied(Outcome(code, ""), None)
                self.assertIn(text, dialog.message.text())
                self.assertEqual(dialog.succeeded, code == 0)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class UpgradeDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_restart_waits_for_a_change_still_applying(self):
        from PySide6.QtWidgets import QDialog, QWidget

        from kp_sync.gui.wizards import UpgradeDialog

        other = QDialog()
        other.setWindowTitle("Restore version")
        self.addCleanup(other.deleteLater)
        busy = [other]

        class Window(QWidget):
            def busy_dialog(self):
                return busy[0]

        window = Window()
        self.addCleanup(window.deleteLater)
        restarted = []
        dialog = UpgradeDialog(
            "0.13.0", lambda: None, lambda: restarted.append(True), window
        )
        dialog.applied(Outcome(0, ""), None)
        dialog.restart.click()
        self.assertEqual(restarted, [])
        self.assertIn("Restore version", dialog.message.text())
        # The Settings page is no window: it is named by its title.
        page = QWidget(window)
        page.title = "Settings"
        busy[0] = page
        dialog.restart.click()
        self.assertEqual(restarted, [])
        self.assertIn("(Settings)", dialog.message.text())
        busy[0] = dialog  # only itself, finished: nothing else applies
        dialog.restart.click()
        self.assertEqual(restarted, [True])

    def test_upgrade_result_enables_restart_and_cannot_close_in_flight(self):
        from kp_sync.gui.wizards import UpgradeDialog

        release = threading.Event()
        restarted = []

        def apply():
            release.wait(5)
            return Outcome(0, "INFO: upgraded\n")

        dialog = UpgradeDialog("0.13.0", apply, lambda: restarted.append(True))
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: dialog.restart.isEnabled())
        self.assertIn("upgraded", dialog.output.toPlainText())
        dialog.restart.click()
        self.assertEqual(restarted, [True])

    def test_failed_upgrade_does_not_offer_restart(self):
        from kp_sync.gui.wizards import UpgradeDialog

        dialog = UpgradeDialog(
            "0.13.0", lambda: Outcome(1, "ERROR: refused"), lambda: None
        )
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.wait_for(lambda: "refused" in dialog.output.toPlainText())
        self.assertFalse(dialog.restart.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DebugSyncDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_debug_lines_and_result_are_shown_before_close(self):
        from kp_sync.gui.wizards import DebugSyncDialog

        release = threading.Event()

        def run():
            release.wait(5)
            return {
                "result": {"action": "unchanged"},
                "lines": ["DEBUG: classified", "DEBUG: verified"],
            }

        dialog = DebugSyncDialog(run)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(
            lambda: "Result: unchanged" in dialog.output.toPlainText()
        )
        self.assertIn("DEBUG: verified", dialog.output.toPlainText())
        self.assertTrue(dialog.close_button.isEnabled())

    def test_failed_sync_never_reports_success(self):
        from kp_sync.gui.wizards import DebugSyncDialog

        def run():
            raise CommandError("daemon refused")

        dialog = DebugSyncDialog(run)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.start()
        self.wait_for(lambda: "refused" in dialog.output.toPlainText())
        self.assertIn("failed", dialog.message.text())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class SessionSelfTestDialogTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def test_shows_checks_with_the_self_test_first_and_cannot_close(self):
        from kp_sync.gui.wizards import SessionSelfTestDialog

        release = threading.Event()
        report = {
            "ok": True,
            "checks": [
                {"name": "z", "level": "ok", "message": "ordinary"},
                {
                    "name": "session:self-test",
                    "level": "ok",
                    "message": "put/get passed",
                },
            ],
        }

        def run():
            release.wait(5)
            return report

        dialog = SessionSelfTestDialog(run)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.ask()
        self.assertFalse(dialog.close_button.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        release.set()
        self.wait_for(lambda: not dialog.task.running)
        self.settle(None, 0.05)
        self.assertTrue(dialog.close_button.isEnabled())
        self.assertEqual(dialog.list.count(), 2)
        self.assertIn("session:self-test", dialog.list.item(0).text())
        self.assertIn("put/get passed", dialog.list.item(0).text())
        self.assertIn("All checks passed", dialog.message.text())

    def test_a_failed_command_is_reported(self):
        from kp_sync.gui.wizards import SessionSelfTestDialog

        def run():
            raise CommandError("ERROR: cannot run bwrap")

        dialog = SessionSelfTestDialog(run)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.ask()
        self.wait_for(lambda: not dialog.task.running)
        self.settle(None, 0.05)
        self.assertIn("cannot run bwrap", dialog.message.text())
        self.assertTrue(dialog.close_button.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DriveWizardTest(QtCase):
    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)

    def wizard(self, *, preview=None, apply=None, drives=None):
        from kp_sync.gui.wizards import DriveWizard

        self.previews = []
        self.applied = []
        self.release = threading.Event()
        self.release.set()

        def default_preview(mount, name, rclone, key_file):
            self.previews.append((mount, name, rclone, key_file))
            return dict(PREVIEW, rclone=rclone)

        def default_apply(mount, name, rclone, key_file):
            self.applied.append((mount, name, rclone, key_file))
            self.release.wait(5)
            return Outcome(0, "Drive key-daily is set up.")

        wizard = DriveWizard(
            lambda: (
                drives
                if drives is not None
                else [{"identity": "SERIAL1:0000-0001", "mountpoint": "/m"}]
            ),
            preview or default_preview,
            apply or default_apply,
        )
        self.addCleanup(wizard.deleteLater)
        wizard.show()
        return wizard

    def to_preview(self, wizard, name="key-daily"):
        from PySide6.QtWidgets import QWizard

        self.wait_for(lambda: wizard.choose.list.count())
        self.assertFalse(
            wizard.button(QWizard.WizardButton.NextButton).isEnabled()
        )
        wizard.choose.list.setCurrentRow(0)
        wizard.next()
        self.assertIs(wizard.currentPage(), wizard.naming)
        self.assertFalse(wizard.naming.isComplete())
        wizard.naming.name.setText(name)
        wizard.next()
        self.assertIs(wizard.currentPage(), wizard.preview_page)

    def test_preview_then_set_up(self):
        from PySide6.QtWidgets import QWizard

        wizard = self.wizard()
        self.to_preview(wizard)
        self.wait_for(wizard.preview_page.isComplete)
        self.assertEqual(self.previews, [("/m", "key-daily", False, False)])
        self.assertIn(
            "would add device key-daily",
            wizard.preview_page.view.toPlainText(),
        )
        self.assertEqual(self.applied, [])
        self.release.clear()
        commit = wizard.button(QWizard.WizardButton.CommitButton)
        self.assertEqual(commit.text(), "Set up")
        wizard.next()
        self.wait_for(lambda: self.applied)
        self.assertEqual(self.applied, [("/m", "key-daily", False, False)])
        cancel = wizard.button(QWizard.WizardButton.CancelButton)
        self.assertFalse(cancel.isEnabled())
        wizard.reject()
        self.assertTrue(wizard.isVisible())
        self.release.set()
        self.wait_for(lambda: wizard.apply_page.finished)
        self.assertTrue(wizard.apply_page.succeeded)
        self.assertIn("is set up", wizard.apply_page.view.toPlainText())
        self.assertTrue(cancel.isEnabled())
        # Applied once: no way back to apply it again.
        back = wizard.button(QWizard.WizardButton.BackButton)
        self.assertFalse(back.isVisible() and back.isEnabled())
        wizard.back()
        self.assertIs(wizard.currentPage(), wizard.apply_page)
        wizard.apply_page.initializePage()
        self.settle(None, 0.1)
        self.assertEqual(len(self.applied), 1)

    def test_the_key_file_s_bundle_is_offered_where_it_is_missing(self):
        def ask(mount, name, rclone, key_file):
            self.previews.append(key_file)
            missing = [] if key_file else ["keepass"]
            return dict(PREVIEW, boundvault={"key_bundles": missing})

        wizard = self.wizard(preview=ask)
        self.to_preview(wizard)
        page = wizard.preview_page
        self.wait_for(page.isComplete)
        self.assertTrue(page.key_file.isVisible())
        self.assertFalse(page.key_file.isChecked())
        page.key_file.click()
        # What is set up was shown first.
        self.assertFalse(page.isComplete())
        self.wait_for(page.isComplete)
        self.assertEqual(self.previews, [False, True])
        self.assertTrue(page.key_file.isVisible())
        wizard.next()
        self.wait_for(lambda: wizard.apply_page.finished)
        self.assertEqual(self.applied, [("/m", "key-daily", False, True)])

    def test_a_refused_preview_cannot_be_applied(self):
        def refuse(mount, name, rclone, key_file):
            raise CommandError("ERROR: not a mounted directory: /m")

        wizard = self.wizard(preview=refuse)
        self.to_preview(wizard)
        self.wait_for(lambda: not wizard.preview_page.task.running)
        self.settle(None, 0.05)
        self.assertFalse(wizard.preview_page.isComplete())
        self.assertIn(
            "not a mounted directory", wizard.preview_page.view.toPlainText()
        )
        wizard.next()
        self.assertIs(wizard.currentPage(), wizard.preview_page)
        self.assertEqual(self.applied, [])

    def test_a_failed_setup_is_shown(self):
        wizard = self.wizard(
            apply=lambda mount, name, rclone, key_file: Outcome(
                1, "ERROR: udevmon failed"
            )
        )
        self.to_preview(wizard)
        self.wait_for(wizard.preview_page.isComplete)
        wizard.next()
        self.wait_for(lambda: wizard.apply_page.finished)
        self.assertFalse(wizard.apply_page.succeeded)
        self.assertIn("udevmon failed", wizard.apply_page.view.toPlainText())

    def test_no_drive_says_so(self):
        wizard = self.wizard(drives=[])
        self.wait_for(
            lambda: wizard.choose.problem.text() != "Looking for drives..."
        )
        self.assertIn(
            "No writable removable drive", wizard.choose.problem.text()
        )
        self.assertFalse(wizard.choose.isComplete())

    def test_names_and_output_are_plain_text(self):
        from PySide6.QtCore import Qt

        wizard = self.wizard(
            drives=[{"identity": "S:1", "mountpoint": "/m/<b>x</b>"}]
        )
        self.wait_for(lambda: wizard.choose.list.count())
        self.assertIn("<b>x</b>", wizard.choose.list.item(0).text())
        self.assertEqual(
            wizard.choose.problem.textFormat(), Qt.TextFormat.PlainText
        )


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class LockedKeyDialogTest(QtCase):
    wait_for = DriveWizardTest.wait_for

    def lock(self, available=True, error=None):
        from kp_sync.gui.wizards import KeyLocking

        self.created = []

        def create(*arguments):
            self.created.append(arguments)
            if error:
                raise CommandError(error)
            return "/run/x/pass.keyx", "Saved. In KeePassXC, enter it once."

        return KeyLocking(
            lambda: available,
            lambda: [{"identity": "S:1", "mountpoint": "/m"}],
            create,
        )

    def field(self, **options):
        from kp_sync.gui.wizards import KeyFileField

        profile = options.pop("profile", "work")
        field = KeyFileField(
            "",
            creatable=True,
            lock=self.lock(**options),
            profile=lambda: profile,
        )
        self.addCleanup(field.deleteLater)
        field.show()
        field.ask_lockable()
        self.wait_for(lambda: not field.asking.running)
        return field

    def test_it_is_offered_only_where_boundvault_can(self):
        self.assertTrue(self.field().locked.isVisible())
        self.assertFalse(self.field(available=False).locked.isVisible())
        field = self.field(profile="")
        field.locked.click()
        self.assertIn("profile name first", field.message.text())

    def dialog(self, **options):
        from kp_sync.gui.wizards import LockedKeyDialog

        dialog = LockedKeyDialog(self.lock(**options), "work")
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self.wait_for(lambda: dialog.drive.count())
        # No key file without a backup.
        self.assertFalse(dialog.create_button.isEnabled())
        dialog.backup.setText("/other/pass.keyx")
        self.assertTrue(dialog.create_button.isEnabled())
        dialog.create_button.click()
        self.assertFalse(dialog.create_button.isEnabled())
        inputs = (dialog.drive, dialog.backup, dialog.browse, dialog.unlocking)
        self.assertFalse(any(widget.isEnabled() for widget in inputs))
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.wait_for(lambda: not dialog.acting.running)
        self.assertEqual(
            self.created, [("work", "/m", "/other/pass.keyx", "")]
        )
        return dialog

    def test_the_new_key_file_is_the_answer(self):
        from PySide6.QtWidgets import QDialog

        dialog = self.dialog()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        with patch("kp_sync.gui.wizards.LockedKeyDialog") as opened:
            opened.return_value = dialog
            dialog.exec = lambda: QDialog.DialogCode.Accepted
            field = self.field()
            field.locked.click()
        self.assertEqual(field.value(), "/run/x/pass.keyx")
        self.assertIn("KeePassXC", field.message.text())

    def test_a_refusal_is_shown_and_can_be_repeated(self):
        dialog = self.dialog(error="no backup there; nothing was left behind")
        self.assertTrue(dialog.isVisible())
        self.assertIsNone(dialog.created)
        self.assertIn("nothing was left", dialog.message.text())
        self.assertTrue(dialog.create_button.isEnabled())
        self.assertTrue(dialog.backup.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class TaskTest(QtCase):
    def test_running_ends_only_when_the_result_is_delivered(self):
        from kp_sync.gui.wizards import Task

        task = Task()
        self.addCleanup(task.deleteLater)
        finished = threading.Event()
        seen = []
        task.done.connect(
            lambda result, error: seen.append((result, task.running))
        )
        task.start(lambda: finished.set() or "result")
        self.assertTrue(finished.wait(5))
        time.sleep(0.05)  # the worker has ended; no event processed yet
        self.assertTrue(task.running)
        self.assertEqual(seen, [])
        self.settle(None)
        self.assertEqual(seen, [("result", False)])
        self.assertFalse(task.running)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RetireDialogTest(QtCase):
    wait_for = DriveWizardTest.wait_for

    def dialog(self, preview=None, outcome=None):
        from kp_sync.gui.wizards import RetireDialog

        self.asked = []
        self.retired = []
        self.release = threading.Event()
        self.release.set()

        def ask(drive, keep):
            self.asked.append((drive, keep))
            return preview if preview is not None else RETIRE

        def retire(drive, identity, keep, bundles):
            self.retired.append((drive, identity, keep, bundles))
            self.release.wait(5)
            return outcome or Outcome(0, "decommissioned")

        dialog = RetireDialog("key-daily", ask, retire)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.ask()
        self.wait_for(lambda: not dialog.task.running and self.asked)
        self.settle(None, 0.05)
        return dialog

    def test_blockers_keep_it_from_being_applied(self):
        dialog = self.dialog(dict(RETIRE, blockers=["it is the last drive"]))
        self.assertFalse(dialog.apply.isEnabled())
        self.assertIn(
            "Blocked: it is the last drive.", dialog.view.toPlainText()
        )

    def test_confirmed_with_the_previewed_identity(self):
        dialog = self.dialog()
        self.assertTrue(dialog.apply.isEnabled())
        with patch.object(dialog, "confirm", return_value=False):
            dialog.apply.click()
        self.assertEqual(self.retired, [])
        self.release.clear()
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: self.retired)
        self.assertEqual(
            self.retired, [("key-daily", "SERIAL1:0000-0001", False, {})]
        )
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.release.set()
        self.wait_for(lambda: not dialog.applying)
        self.assertIn("decommissioned", dialog.view.toPlainText())
        self.assertFalse(dialog.apply.isEnabled())

    def test_keeping_the_device_asks_again(self):
        dialog = self.dialog()
        dialog.keep.setChecked(True)
        self.wait_for(lambda: len(self.asked) == 2 and not dialog.task.running)
        self.assertEqual(self.asked[1], ("key-daily", True))
        self.settle(None, 0.05)
        self.release.clear()
        self.release.set()
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: self.retired)
        self.assertEqual(self.retired[0][2], True)

    def test_each_bundle_is_a_choice_that_defaults_to_keeping_it(self):
        sealed = {
            "lines": ["boundvault: seal the drive"],
            "bundles": [
                {"name": "cloud", "hosts": ["alpha"]},
                {"name": "other", "hosts": ["beta"]},
            ],
        }
        dialog = self.dialog(dict(RETIRE, boundvault=sealed))
        self.assertIn("seal the drive", dialog.view.toPlainText())
        self.assertIn("alpha", dialog.bundles["cloud"].text())
        dialog.bundles["cloud"].setChecked(True)
        dialog.keep.setChecked(True)  # asks again; the choice stays
        self.wait_for(lambda: len(self.asked) == 2 and not dialog.task.running)
        self.settle(None, 0.05)
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: self.retired)
        self.assertEqual(
            self.retired[0][2:], (True, {"cloud": True, "other": False})
        )

    def test_no_preview_no_apply(self):
        from kp_sync.gui.wizards import RetireDialog

        def refuse(drive, keep):
            raise CommandError("ERROR: unknown drive")

        dialog = RetireDialog("x", refuse, lambda *args: self.fail("applied"))
        self.addCleanup(dialog.deleteLater)
        dialog.ask()
        self.wait_for(lambda: not dialog.task.running)
        self.settle(None, 0.05)
        self.assertFalse(dialog.apply.isEnabled())
        self.assertIn("unknown drive", dialog.view.toPlainText())

    def test_the_confirmation_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        dialog = self.dialog()
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(box.defaultButton().text())
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(dialog.confirm())
        self.assertIn("No", seen[0])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DrivesPageWizardsTest(QtCase):
    def test_the_drives_page_opens_them(self):
        import tempfile
        from pathlib import Path

        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QDialog

        from kp_sync.gui import model
        from kp_sync.gui.app import MainWindow
        from tests.test_gui_app import status

        opened = []

        class Fake(QDialog):
            def ask(self):
                opened.append("asked")

        class Wizards:
            def drive_wizard(self, parent=None):
                opened.append("wizard")
                return Fake(parent)

            def retire_dialog(self, drive, parent=None):
                opened.append(("retire", drive))
                return Fake(parent)

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        snapshot = model.Snapshot(status(), True)
        window = MainWindow(
            lambda: snapshot,
            profile="t",
            settings=QSettings(
                str(Path(temp.name) / "gui.ini"), QSettings.Format.IniFormat
            ),
            wizards=Wizards(),
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)
        deadline = time.monotonic() + 5
        while not window.snapshot.status:
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)
        drives = window.drives
        self.assertTrue(drives.new_drive.isEnabled())
        self.assertFalse(drives.retire.isEnabled())
        drives.new_drive.click()
        drives.table.selectRow(0)
        self.assertTrue(drives.retire.isEnabled())
        drives.retire.click()
        self.assertEqual(
            opened, ["wizard", ("retire", "SERIAL1:0000-0001"), "asked"]
        )
        from kp_sync.gui.wizards import AnotherMachineDialog

        window.machines.another.click()
        self.assertIsInstance(window.dialogs[-1], AnotherMachineDialog)
        for dialog in list(window.dialogs):
            dialog.reject()
        self.assertEqual(window.dialogs, [])


RETIRE_COPY = {
    "identity": "hub:beta",
    "kind": "hub",
    "host": "beta",
    "recorded_at": "2026-10-01T00:00:00+00:00",
    "version": "b" * 64,
    "held_by": ["cloud:remote:"],
    "marker": None,
    "eligible": True,
    "blockers": [],
    "warnings": ["retiring does not revoke access"],
    "shared_stores": {"cloud": "available"},
}


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RetireCopyDialogTest(QtCase):
    wait_for = DriveWizardTest.wait_for

    def dialog(self, preview=None, outcome=None):
        from kp_sync.gui.wizards import RetireCopyDialog

        self.asked = []
        self.retired = []

        def ask(identity):
            self.asked.append(identity)
            return preview if preview is not None else RETIRE_COPY

        def retire(identity):
            self.retired.append(identity)
            return outcome or Outcome(0, "Retired in runtime history.")

        dialog = RetireCopyDialog("hub:beta", ask, retire)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.ask()
        self.wait_for(lambda: not dialog.task.running and self.asked)
        self.settle(None, 0.05)
        return dialog

    def test_preview_then_confirmed_apply(self):
        dialog = self.dialog()
        text = dialog.view.toPlainText()
        self.assertIn("beta: holds version bbbbbbbbbbbb", text)
        self.assertIn("also held by: cloud:remote:", text)
        self.assertIn("Note: retiring does not revoke access.", text)
        with patch.object(dialog, "confirm", return_value=False):
            dialog.apply.click()
        self.assertEqual(self.retired, [])
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: self.retired and not dialog.applying)
        self.assertEqual(self.retired, ["hub:beta"])
        self.assertIn("Retired", dialog.view.toPlainText())
        self.assertFalse(dialog.apply.isEnabled())

    def test_blocked_or_ineligible_is_not_applied(self):
        blocked = self.dialog(
            dict(RETIRE_COPY, eligible=False, blockers=["it is busy"])
        )
        self.assertFalse(blocked.apply.isEnabled())
        self.assertIn("Blocked: it is busy.", blocked.view.toPlainText())
        gone = self.dialog(
            dict(
                RETIRE_COPY,
                eligible=False,
                version=None,
                marker={"at": "2026-12-01T00:00:00+00:00", "host": "alpha"},
            )
        )
        self.assertFalse(gone.apply.isEnabled())
        self.assertIn("Already retired on 2026-12-01", gone.view.toPlainText())

    def test_not_yet_published_is_said(self):
        dialog = self.dialog(outcome=Outcome(3, "Retired in runtime history."))
        with patch.object(dialog, "confirm", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: self.retired and not dialog.applying)
        self.assertIn("later sync", dialog.view.toPlainText())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RetireCopyPagesTest(QtCase):
    def test_machines_and_copies_pages_open_it(self):
        import tempfile
        from pathlib import Path

        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QDialog

        from kp_sync.gui import model
        from kp_sync.gui.app import MainWindow
        from tests.test_gui_app import status

        opened = []

        class Fake(QDialog):
            def ask(self):
                opened.append("asked")

        class Wizards:
            def this_hub(self):
                return "hub:alpha"

            def retire_copy_dialog(self, identity, parent=None):
                opened.append(identity)
                return Fake(parent)

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        snapshot = model.Snapshot(status(), True)
        window = MainWindow(
            lambda: snapshot,
            profile="t",
            settings=QSettings(
                str(Path(temp.name) / "gui.ini"), QSettings.Format.IniFormat
            ),
            wizards=Wizards(),
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)
        deadline = time.monotonic() + 5
        while not window.snapshot.status:
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)
        machines, copies = window.machines, window.copies
        self.assertFalse(machines.retire.isEnabled())
        machines.table.selectRow(0)  # alpha: this machine
        self.assertFalse(machines.retire.isEnabled())
        machines.table.selectRow(1)
        self.assertTrue(machines.retire.isEnabled())
        machines.retire.click()
        rows = [row["identity"] for row in copies.rows]
        copies.table.selectRow(rows.index("drive:SERIAL1:0000-0001"))
        self.assertFalse(copies.retire.isEnabled())
        copies.table.selectRow(rows.index("cloud:remote:"))
        self.assertTrue(copies.retire.isEnabled())
        copies.retire.click()
        self.assertEqual(
            opened, ["hub:beta", "asked", "cloud:remote:", "asked"]
        )
        # A new snapshot keeps the selection.
        window.show_snapshot(snapshot)
        self.assertEqual(machines.selected()["identity"], "hub:beta")
        for dialog in list(window.dialogs):
            dialog.reject()


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class WizardScreenshotTest(QtCase):
    wait_for = DriveWizardTest.wait_for

    def test_screenshots(self):
        target = os.environ.get("KP_SYNC_GUI_SHOTS")
        if not target:
            self.skipTest("KP_SYNC_GUI_SHOTS not set")
        from pathlib import Path

        from kp_sync.gui.style import apply_style

        apply_style(self.app, "light")
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        case = DriveWizardTest()
        case.app = self.app
        case.addCleanup = self.addCleanup
        wizard = DriveWizardTest.wizard(case)
        self.wait_for(lambda: wizard.choose.list.count())
        wizard.choose.list.setCurrentRow(0)
        wizard.grab().save(str(directory / "wizard-drive-1-choose.png"))
        wizard.next()
        wizard.naming.name.setText("key-daily")
        wizard.grab().save(str(directory / "wizard-drive-2-name.png"))
        wizard.next()
        self.wait_for(wizard.preview_page.isComplete)
        wizard.grab().save(str(directory / "wizard-drive-3-preview.png"))
        wizard.next()
        self.wait_for(lambda: wizard.apply_page.finished)
        wizard.grab().save(str(directory / "wizard-drive-4-done.png"))
        retire = RetireDialogTest.dialog(case)
        retire.grab().save(str(directory / "retire-preview.png"))


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class ProfileWindowTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def window(self, profile="work", **kwargs):
        import tempfile
        from pathlib import Path

        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QDialog

        from kp_sync.gui import model
        from kp_sync.gui.app import MainWindow
        from tests.test_gui_app import status

        test = self

        class Wizards:
            def profile_names(self):
                return [None, "lab", "work"]

            def open_profile(self, profile):
                test.opened = profile

            def join_database_dialog(self, parent=None):
                return QDialog(parent)

            def gui_entries(self):
                if test.entries is None:
                    raise RuntimeError("a foreign file")
                return dict(test.entries)

            def set_gui_entry(self, kind, on):
                if test.refuse:
                    raise RuntimeError("refused")
                test.entries[kind] = on
                return f"{kind} {on}"

        self.opened = None
        self.entries = {"menu": True, "autostart": False}
        self.refuse = False
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        window = MainWindow(
            lambda: model.Snapshot(status(), False),
            profile=profile,
            settings=QSettings(
                str(Path(temp.name) / "gui.ini"), QSettings.Format.IniFormat
            ),
            wizards=Wizards(),
            **kwargs,
        )
        self.addCleanup(window.deleteLater)
        self.addCleanup(window._shutdown)
        return window

    def test_closing_while_settings_saves_selects_that_page(self):
        window = self.window()
        window.categories.setCurrentRow(0)
        window.settings_page.applying = True
        try:
            self.assertIs(window.busy_dialog(), window.settings_page)
            self.assertFalse(window._may_end())
        finally:
            window.settings_page.applying = False
        self.assertEqual(
            window.categories.currentRow(),
            window.pages.index(window.settings_page),
        )
        # Still embedded, not shown as a window of its own.
        self.assertFalse(window.settings_page.isWindow())
        self.assertNotIn(window.settings_page, window.all_dialogs())

    def test_profile_menu_starts_the_selected_profile(self):
        window = self.window()
        window.fill_profiles()
        actions = window.profile_menu.actions()
        self.assertEqual(
            [action.text() for action in actions],
            [
                "Default profile",
                "lab",
                "work",
                "",
                "New profile with a new database...",
                "New profile for an existing database...",
                "",
                "Show in the applications menu",
                "Start with the desktop session",
            ],
        )
        self.assertTrue(actions[2].isChecked())
        self.assertFalse(actions[0].isChecked())
        actions[1].trigger()
        self.assertEqual(self.opened, "lab")
        actions[0].trigger()
        self.assertIsNone(self.opened)

    def test_profile_menu_writes_this_users_entries(self):
        # PLAN 38.
        window = self.window()
        window.fill_profiles()
        menu = window.entry_actions["menu"]
        login = window.entry_actions["autostart"]
        self.assertTrue(menu.isChecked())
        self.assertFalse(login.isChecked())
        login.trigger()
        self.assertEqual(self.entries, {"menu": True, "autostart": True})
        self.assertEqual(window.statusBar().currentMessage(), "autostart True")
        menu.trigger()
        self.assertFalse(self.entries["menu"])
        self.refuse = True
        menu.trigger()
        self.assertIn(
            "not changed: refused", window.statusBar().currentMessage()
        )
        # A foreign file: no tick boxes, the reason in the activity.
        self.entries = None
        window.fill_profiles()
        self.assertNotIn(
            "Start with the desktop session",
            [action.text() for action in window.profile_menu.actions()],
        )

    def test_only_the_default_profile_window_checks_default(self):
        default = self.window(profile=None)
        default.fill_profiles()
        self.assertTrue(default.profile_menu.actions()[0].isChecked())
        # A --config window has no profile either, but is not it.
        custom = self.window(profile=None, default_profile=False)
        custom.fill_profiles()
        self.assertEqual(
            [a.isChecked() for a in custom.profile_menu.actions()[:3]],
            [False, False, False],
        )

    def test_profile_menu_creates_a_profile_with_its_database(self):
        window = self.window()
        window.fill_profiles()
        with (
            patch.object(window, "open_new_database") as new,
            patch.object(window, "open_join_database") as join,
        ):
            # Connected at fill time: refill so the patches are used.
            window.fill_profiles()
            window.new_profile_action.trigger()
            new.assert_called_once()
            join.assert_not_called()
            window.join_profile_action.trigger()
            join.assert_called_once()

    def test_a_config_file_is_the_default_profile_only_as_config_toml(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock

        from kp_sync.gui.app import is_default_profile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        directory = home / ".config" / "kp-sync"
        directory.mkdir(parents=True)
        (directory / "config.toml").write_text("")
        (home / "private.toml").write_text("")
        config = Mock(profile=None, source=directory / "config.toml")
        self.assertTrue(is_default_profile(config, home=home))
        config = Mock(profile=None, source=None)
        self.assertTrue(is_default_profile(config, home=home))
        config = Mock(profile=None, source=home / "private.toml")
        self.assertFalse(is_default_profile(config, home=home))
        config = Mock(profile="work", source=directory / "work.toml")
        self.assertFalse(is_default_profile(config, home=home))

    def test_machines_page_opens_join_without_new_database_flow(self):
        window = self.window()
        self.wait_for(lambda: window.machines.join_database.isEnabled())
        window.machines.join_database.click()
        self.assertTrue(window.dialogs)
        window.dialogs[0].reject()
        self.assertEqual(window.dialogs, [])


class AnotherMachineTextTest(unittest.TestCase):
    def test_steps_and_guide(self):
        from email.message import Message

        from kp_sync.gui import model as wizards_text

        text = wizards_text.another_machine_text("alpha", "https://x/guide")
        self.assertIn("kp-sync setup HOST --dry-run", text)
        self.assertIn("this one is alpha", text)
        self.assertIn("The full guide: https://x/guide", text)
        self.assertNotIn(
            "guide:", wizards_text.another_machine_text(None, None)
        )
        metadata = Message()
        metadata["Project-URL"] = "Homepage, https://example.org/kp"
        metadata["Project-URL"] = "Source, https://example.org/src/"
        with patch("importlib.metadata.metadata", return_value=metadata):
            self.assertEqual(
                wizards_text.guide_url(),
                "https://example.org/src/blob/main/examples/README.md"
                "#setting-up-another-machine",
            )
        metadata = Message()
        metadata["Project-URL"] = "Source, http://plain.example/src"
        with patch("importlib.metadata.metadata", return_value=metadata):
            self.assertIsNone(wizards_text.guide_url())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class AnotherMachineDialogTest(QtCase):
    def test_read_and_copy_only(self):
        from PySide6.QtWidgets import QApplication

        from kp_sync.gui.wizards import AnotherMachineDialog

        with patch("subprocess.run", side_effect=AssertionError("ran")):
            dialog = AnotherMachineDialog("alpha")
            self.addCleanup(dialog.deleteLater)
            self.assertTrue(dialog.view.isReadOnly())
            dialog.copy.click()
        self.assertIn("kp-sync setup HOST", QApplication.clipboard().text())


def new_answers(**changes):
    from kp_sync.gui.commands import NewDatabase

    values = dict(
        profile="work",
        remote="Drive:kp-work",
        key_file="~/work.keyx",
        drive_dir="kp-work",
    )
    values.update(changes)
    return NewDatabase(**values)


class NewDatabaseCommandsTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def database(self, name="pass.kdbx", folder=""):
        from tests.fixtures import create_database

        (self.root / folder).mkdir(exist_ok=True)
        path = self.root / folder / name
        create_database(str(path), password="test", keyfile=None).save()
        return path

    def test_setup_arguments(self):
        self.assertEqual(
            new_answers().setup_arguments(dry_run=True),
            [
                "setup",
                "--dry-run",
                "--runtime-hub",
                "--key-file",
                "~/work.keyx",
                "--remote",
                "Drive:kp-work",
                "--drive-dir",
                "kp-work",
                "--history-dir",
                "kp-sync",
                "--no-desktop",
                "--",
                "work",
            ],
        )
        applied = new_answers(
            hub="~/w.kdbx",
            desktop=True,
            rclone_config="~/r.conf",
            profile="-p",
        ).setup_arguments(dry_run=False)
        self.assertEqual(applied[:4], ["setup", "--yes", "--hub", "~/w.kdbx"])
        self.assertIn("--rclone-config", applied)
        self.assertNotIn("--no-desktop", applied)
        self.assertEqual(applied[-2:], ["--", "-p"])

    def test_no_key_file(self):
        arguments = new_answers(key_file=None).setup_arguments(dry_run=True)
        self.assertIn("--no-key-file", arguments)
        self.assertNotIn("--key-file", arguments)

    def test_where_keepassxc_saves(self):
        from pathlib import Path

        self.assertEqual(
            new_answers().save_path({"XDG_RUNTIME_DIR": "/run/u"}),
            Path("/run/u/kp-sync-new-work/pass.kdbx"),
        )
        self.assertEqual(
            new_answers(hub="/data/w.kdbx").save_path({}),
            Path("/data/w.kdbx"),
        )
        with self.assertRaises(CommandError):
            new_answers().save_path({})

    def test_profile_exists(self):
        profiles = self.root / ".config" / "kp-sync"
        profiles.mkdir(parents=True)
        (profiles / "work.toml").write_text("")
        self.assertTrue(commands.profile_exists("work", home=self.root))
        self.assertFalse(commands.profile_exists("home", home=self.root))

    def rclone(self, listing=None, returncode=0, fail=()):
        self.calls = []

        def run(argv, **kwargs):
            self.calls.append(argv)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            word = argv[argv.index("rclone") + 1 :][0]
            if word == "--config":
                word = argv[3]
            if word in fail:
                return completed(argv, 1, "", f"{word} failed")
            if word == "lsjson":
                return completed(argv, returncode, json.dumps(listing))
            return completed(argv, 0)

        return run

    def test_cloud_folder_state(self):
        cases = [
            (None, 3, "missing"),
            ([], 0, "empty"),
            ([{"Name": "pass.kdbx"}], 0, "used"),
        ]
        for listing, returncode, state in cases:
            with self.subTest(state=state):
                self.assertEqual(
                    commands.cloud_folder_state(
                        new_answers(rclone_config="/r.conf"),
                        runner=self.rclone(listing, returncode),
                    ),
                    state,
                )
                self.assertEqual(
                    self.calls[0][:3], ["rclone", "--config", "/r.conf"]
                )
                self.assertEqual(self.calls[0][-2:], ["--", "Drive:kp-work"])
        with self.assertRaises(CommandError):
            commands.cloud_folder_state(
                new_answers(), runner=self.rclone(None, 1)
            )

    def test_a_used_folder_is_left_alone(self):
        saved = self.database()
        with self.assertRaises(CommandError):
            commands.place_database(
                new_answers(), saved, runner=self.rclone([{"Name": "x"}])
            )
        self.assertEqual([argv[1] for argv in self.calls], ["lsjson"])

    def test_placing_a_new_database(self):
        saved = self.database()
        done = commands.place_database(
            new_answers(), saved, runner=self.rclone(None, 3)
        )
        self.assertEqual(
            [argv[1] for argv in self.calls], ["lsjson", "mkdir", "copyto"]
        )
        self.assertEqual(
            self.calls[2][-3:],
            ["--", str(saved), "Drive:kp-work/pass.kdbx"],
        )
        self.assertEqual(len(done), 2)
        # A persistent hub keeps the file; the sync uploads it.
        commands.place_database(
            new_answers(hub=str(saved)), saved, runner=self.rclone([])
        )
        self.assertEqual([argv[1] for argv in self.calls], ["lsjson"])
        with self.assertRaises(CommandError):
            commands.place_database(
                new_answers(),
                saved,
                runner=self.rclone(None, 3, fail=("mkdir",)),
            )
        self.assertNotIn("copyto", [argv[1] for argv in self.calls])

    def test_an_unfinished_file_is_never_uploaded(self):
        saved = self.database()
        partial = self.root / "partial.kdbx"
        partial.write_bytes(saved.read_bytes()[:-100])
        with self.assertRaises(CommandError):
            commands.place_database(
                new_answers(), partial, runner=self.rclone([])
            )
        self.assertNotIn("copyto", [argv[1] for argv in self.calls])
        self.assertTrue(commands.is_database(saved))
        self.assertFalse(commands.is_database(partial))
        self.assertFalse(commands.is_database(self.root / "absent.kdbx"))

    def test_keepassxc_is_started_detached(self):
        calls = []
        commands.open_keepassxc(
            popen=lambda argv, **kwargs: calls.append((argv, kwargs))
        )
        self.assertEqual(calls[0][0], ["keepassxc"])
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)
        self.assertTrue(calls[0][1]["start_new_session"])

        def missing(argv, **kwargs):
            raise FileNotFoundError("keepassxc")

        with self.assertRaises(CommandError):
            commands.open_keepassxc(popen=missing)

    def test_plan_and_apply(self):
        core = commands
        saved = self.database(folder="kp-sync-new-work")
        ran = []

        def run_kp_sync(*arguments, timeout=commands.TIMEOUT):
            ran.append(arguments)
            return Outcome(0 if "fail" not in arguments else 1, "said")

        with (
            patch.object(commands, "cloud_folder_state", return_value="used"),
            patch.object(commands, "run_kp_sync", run_kp_sync),
        ):
            with self.assertRaises(CommandError):
                core.new_database_plan(new_answers())
        self.assertEqual(ran, [])
        with (
            patch.object(
                commands, "cloud_folder_state", return_value="missing"
            ),
            patch.object(commands, "run_kp_sync", run_kp_sync),
        ):
            self.assertIn("is created", core.new_database_plan(new_answers()))
        self.assertIn("--dry-run", ran[-1])
        ran.clear()
        with (
            patch.object(commands, "place_database", return_value=["placed"]),
            patch.object(commands, "run_kp_sync", run_kp_sync),
        ):
            ok, text = core.new_database_apply(new_answers(), saved)
        self.assertTrue(ok)
        self.assertEqual(ran[0][:2], ("setup", "--yes"))
        self.assertEqual(
            ran[1], ("--profile", "work", "history", "--record-database")
        )
        self.assertFalse(saved.exists())
        self.assertFalse(saved.parent.exists())
        self.assertTrue(self.root.is_dir())
        # Only the wizard's own folder is removed.
        saved = self.database(folder="other")
        with (
            patch.object(commands, "place_database", return_value=[]),
            patch.object(commands, "run_kp_sync", run_kp_sync),
        ):
            core.new_database_apply(new_answers(), saved)
        self.assertTrue(saved.parent.is_dir())
        # A failed setup records nothing and keeps the file.
        saved = self.database()
        ran.clear()

        def failing(*arguments, timeout=commands.TIMEOUT):
            ran.append(arguments)
            return Outcome(1, "ERROR: setup failed")

        with (
            patch.object(commands, "place_database", return_value=[]),
            patch.object(commands, "run_kp_sync", failing),
        ):
            ok, text = core.new_database_apply(new_answers(), saved)
        self.assertFalse(ok)
        self.assertEqual(len(ran), 1)
        self.assertTrue(saved.exists())
        # A persistent hub is the database itself: never removed.
        with (
            patch.object(commands, "place_database", return_value=[]),
            patch.object(commands, "run_kp_sync", run_kp_sync),
        ):
            core.new_database_apply(new_answers(hub=str(saved)), saved)
        self.assertTrue(saved.exists())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
@unittest.skipUnless(
    shutil.which("keepassxc-cli"), "keepassxc-cli is not installed"
)
class CreateDatabaseHereTest(unittest.TestCase):
    """PLAN 28: the New database window creates the database itself."""

    def setUp(self):
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "new" / "pass.kdbx"
        self.path.parent.mkdir()

    def create(self, password="new-password", key_file=None, path=None):
        from kp_sync.gui.commands import create_database_here

        create_database_here(
            path or self.path, password, key_file, name="work"
        )

    def leftovers(self):
        return [p.name for p in self.path.parent.iterdir() if p != self.path]

    def test_a_kdbx4_database_keepassxc_opens(self):
        from pykeepass import PyKeePass

        from kp_sync.kdbx import inspect_kdbx
        from kp_sync.verify import _verify_with_keepassxc

        self.create()
        self.assertEqual(inspect_kdbx(self.path).major, 4)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        database = PyKeePass(str(self.path), password="new-password")
        self.assertEqual(database.database_name, "work")
        self.assertEqual(database.entries, [])
        _verify_with_keepassxc(self.path, "new-password", None)
        self.assertEqual(self.leftovers(), [])

    def test_every_database_has_its_own_identity(self):
        # Review: pykeepass's blank template gave every created database
        # the root group UUID 17af68b3-..., kp-sync's database identity.
        from pykeepass import PyKeePass

        other = self.root / "new" / "other.kdbx"
        self.create()
        self.create(path=other)
        roots = {
            PyKeePass(str(path), password="new-password").root_group.uuid
            for path in (self.path, other)
        }
        self.assertEqual(len(roots), 2)
        self.assertNotIn(
            "17af68b3-8f78-4c32-ba76-8ba88caeb9bd", {str(r) for r in roots}
        )

    def test_its_dates_are_the_creation_time(self):
        # Live check: KeePassXC showed "Database created: 12/01/2020",
        # pykeepass's template date.
        import datetime

        from pykeepass import PyKeePass

        before = datetime.datetime.now(datetime.timezone.utc)
        self.create()
        database = PyKeePass(str(self.path), password="new-password")
        root = database.root_group
        for when in (root.ctime, root.mtime, root.atime):
            self.assertGreaterEqual(
                when, before - datetime.timedelta(seconds=1)
            )
        meta = database.kdbx.body.payload.xml.find("Meta")
        changed = [e for e in meta if e.tag.endswith("Changed")]
        self.assertTrue(changed)
        for element in changed:
            self.assertGreaterEqual(
                database._decode_time(element.text),
                before - datetime.timedelta(seconds=1),
            )

    def test_with_a_key_file_it_needs_both(self):
        from kp_sync.keyfile import create_key_file
        from kp_sync.verify import VerificationError, _verify_with_keepassxc

        key = self.root / "work.keyx"
        create_key_file(key)
        self.create(key_file=key)
        _verify_with_keepassxc(self.path, "new-password", key)
        with self.assertRaises(VerificationError):
            _verify_with_keepassxc(self.path, "new-password", None)

    def test_refusals_leave_nothing_behind(self):
        from kp_sync.gui.commands import CommandError

        self.path.write_bytes(b"someone else's file")
        for kwargs, message in (
            ({}, "exists already"),
            ({"path": self.root / "new" / "b.kdbx", "password": ""}, "needs"),
            (
                {"path": self.root / "new" / "b.kdbx", "password": "a\nb"},
                "line break",
            ),
            (
                {
                    "path": self.root / "new" / "b.kdbx",
                    "key_file": self.root / "missing.keyx",
                },
                "does not exist",
            ),
            ({"path": self.root / "gone" / "b.kdbx"}, "does not exist"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(CommandError, message):
                    self.create(**kwargs)
        self.assertEqual(self.path.read_bytes(), b"someone else's file")
        self.assertEqual(self.leftovers(), [])

    def test_a_database_keepassxc_rejects_is_not_taken(self):
        from kp_sync.gui.commands import CommandError
        from kp_sync.verify import VerificationError

        with patch(
            "kp_sync.verify.verify_candidate",
            side_effect=VerificationError("rejected"),
        ):
            with self.assertRaisesRegex(CommandError, "could not open"):
                self.create()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.leftovers(), [])

    def test_a_filesystem_without_no_replace_renames_is_refused(self):
        # Review: the unsupported-rename error escaped as a raw one.
        from kp_sync.endpoints import file as endpoint_file
        from kp_sync.gui.commands import CommandError

        def unsupported(first, second):
            raise endpoint_file._RenameUnsupported(
                "filesystem does not support no-replace file installation"
            )

        with patch.object(endpoint_file, "_rename_noreplace", unsupported):
            with self.assertRaisesRegex(
                CommandError, "cannot create .* there"
            ):
                self.create()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.leftovers(), [])

    def test_a_file_appearing_meanwhile_is_never_replaced(self):
        from kp_sync.endpoints import file as endpoint_file
        from kp_sync.gui.commands import CommandError

        real = endpoint_file._rename_noreplace

        def racing(first, second):
            Path(second).write_bytes(b"saved meanwhile")
            real(first, second)

        with patch.object(endpoint_file, "_rename_noreplace", racing):
            with self.assertRaisesRegex(CommandError, "appeared meanwhile"):
                self.create()
        self.assertEqual(self.path.read_bytes(), b"saved meanwhile")
        self.assertEqual(self.leftovers(), [])

    def test_a_vanished_temporary_file_is_not_called_a_new_file(self):
        # Review: ENOENT from the rename was reported as the database
        # file appearing.
        from kp_sync.endpoints import file as endpoint_file
        from kp_sync.gui.commands import CommandError

        real = endpoint_file._rename_noreplace

        def vanished(first, second):
            Path(first).unlink()
            real(first, second)

        with patch.object(endpoint_file, "_rename_noreplace", vanished):
            with self.assertRaisesRegex(CommandError, "nothing was created"):
                self.create()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.leftovers(), [])

    def test_an_unsynced_folder_says_the_database_was_created(self):
        # Review: the file was in place while the error said "cannot
        # create".
        from kp_sync.endpoints import file as endpoint_file
        from kp_sync.gui.commands import CommandError

        with patch.object(
            endpoint_file, "_fsync_directory", side_effect=OSError("EIO")
        ):
            with self.assertRaisesRegex(
                CommandError, "^Created .*could not be synced"
            ):
                self.create()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.leftovers(), [])


class NewDatabaseWizardTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def wizard(
        self, *, exists=(), plan=None, database=None, apply=None, create=None
    ):
        from kp_sync.gui.wizards import NewDatabaseWizard

        self.opened = []
        self.applied = []
        self.present = False
        self.release = threading.Event()
        self.release.set()

        def default_apply(answers, saved):
            self.applied.append((answers, saved))
            self.release.wait(5)
            return True, "Done: set up."

        wizard = NewDatabaseWizard(
            lambda name: name in exists,
            plan or (lambda answers: "the plan"),
            lambda: self.opened.append(True),
            database or (lambda path: self.present),
            apply or default_apply,
            create=create,
        )
        wizard.database_page.timer.setInterval(10)
        self.addCleanup(wizard.deleteLater)
        wizard.show()
        return wizard

    def fill(self, wizard, profile="work"):
        page = wizard.profile_page
        page.profile.setText(profile)
        page.remote.setText("Drive:kp-work")
        page.drive_dir.setText("kp-work")
        page.key_file.setText("~/work.keyx")

    def test_create_it_here_asks_twice_and_continues(self):
        created = []

        def create(path, password, key_file, *, name):
            created.append((path, password, key_file, name))
            self.present = True

        wizard = self.wizard(create=create)
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        self.assertIn("Create it here", page.steps.text())
        self.assertIn("In KeePassXC", page.steps.text())
        # Cancelled: nothing is created.
        page._ask_password = lambda parent: None
        page.create.click()
        self.settle(None, 0.05)
        self.assertEqual(created, [])
        page._ask_password = lambda parent: "new-password"
        page.create.click()
        self.wait_for(page.isComplete)
        self.assertEqual(
            created,
            [(page.path, "new-password", "~/work.keyx", "work")],
        )
        self.assertIn("saved; continue", page.state.text())

    def test_a_failed_creation_is_shown_and_can_be_retried(self):
        from kp_sync.gui.commands import CommandError

        def create(path, password, key_file, *, name):
            raise CommandError("the key file ~/work.keyx does not exist")

        wizard = self.wizard(create=create)
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        page._ask_password = lambda parent: "new-password"
        page.create.click()
        self.wait_for(lambda: "does not exist" in page.create_state.text())
        # The file check, which rewrites its own line, keeps it shown.
        self.settle(None, 0.1)
        self.assertIn("does not exist", page.create_state.text())
        self.assertTrue(page.create.isEnabled())
        self.assertFalse(page.isComplete())

    def test_a_database_created_for_an_earlier_path_is_named(self):
        # Review: going Back during creation left the database at the
        # old path unseen.
        from pathlib import Path

        release = threading.Event()
        self.addCleanup(release.set)

        def create(path, password, key_file, *, name):
            release.wait(5)

        wizard = self.wizard(create=create)
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        first = page.path
        page._ask_password = lambda parent: "new-password"
        page.create.click()
        self.assertFalse(
            wizard.button(wizard.WizardButton.CancelButton).isEnabled()
        )
        page.path = Path("/elsewhere/pass.kdbx")
        release.set()
        self.wait_for(lambda: page.creating_path is None)
        self.assertIn(f"Created {first}", page.create_state.text())
        self.assertIn("remove", page.create_state.text())
        self.assertTrue(
            wizard.button(wizard.WizardButton.CancelButton).isEnabled()
        )

    def test_back_during_creation_names_the_database_on_return(self):
        # Review: creation ending while the user was on an earlier page
        # said plainly "Created"; the page then waited for another
        # profile's path without a word about the first database.
        release = threading.Event()
        self.addCleanup(release.set)

        def create(path, password, key_file, *, name):
            release.wait(5)

        wizard = self.wizard(create=create)
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        first = page.path
        page._ask_password = lambda parent: "new-password"
        page.create.click()
        wizard.back()
        wizard.back()
        release.set()
        self.wait_for(lambda: page.creating_path is None)
        self.fill(wizard, profile="other")
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        self.assertIs(wizard.currentPage(), page)
        self.assertNotEqual(page.path, first)
        self.assertIn(f"Created {first}", page.create_state.text())
        self.assertIn(f"now waits for {page.path}", page.create_state.text())
        # Back on the first profile, the database is the page's own.
        wizard.back()
        wizard.back()
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        self.assertEqual(page.create_state.text(), f"Created {first}.")
        # A path that cannot be worked out is not named "None".
        page.path = None
        page.show_created()
        self.assertNotIn("None", page.create_state.text())
        self.assertIn("remove it if", page.create_state.text())

    def test_a_creation_ending_during_setup_keeps_cancel_off(self):
        # Review: the file is visible before creation ends; Set up could
        # start, and creation's end then let Cancel back in.
        release = threading.Event()
        self.addCleanup(release.set)

        def create(path, password, key_file, *, name):
            self.present = True
            release.wait(5)

        wizard = self.wizard(create=create)
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        page._ask_password = lambda parent: "new-password"
        page.create.click()
        self.wait_for(lambda: page.found)
        self.assertFalse(page.isComplete())
        self.assertFalse(page.validatePage())
        cancel = wizard.button(wizard.WizardButton.CancelButton)
        wizard.busy(True)  # as the apply page does
        release.set()
        self.wait_for(lambda: page.creating_path is None)
        self.assertTrue(page.isComplete())
        self.assertFalse(cancel.isEnabled())
        wizard.busy(False)
        self.assertTrue(cancel.isEnabled())

    def test_without_create_only_keepassxc_is_offered(self):
        wizard = self.wizard()
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        self.assertIsNone(page.create)
        self.assertTrue(page.steps.text().startswith("In KeePassXC"))

    def test_the_password_dialog_wants_the_same_password_twice(self):
        from PySide6.QtWidgets import QDialogButtonBox

        from kp_sync.gui.wizards import NewPasswordDialog

        dialog = NewPasswordDialog()
        self.addCleanup(dialog.deleteLater)
        ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(ok.isEnabled())
        dialog.first.setText("one")
        dialog.second.setText("two")
        self.assertFalse(ok.isEnabled())
        self.assertIn("differ", dialog.message.text())
        dialog.second.setText("one")
        self.assertTrue(ok.isEnabled())
        dialog.accept()
        self.assertEqual(dialog.password(), "one")
        # Given once, and the fields are cleared.
        self.assertIsNone(dialog.password())
        self.assertEqual(dialog.first.text(), "")
        self.assertEqual(dialog.second.text(), "")
        dialog.first.setText("a\nb")
        dialog.second.setText("a\nb")
        self.assertFalse(ok.isEnabled())

    def test_no_key_file_or_a_created_one(self):
        from pathlib import Path

        wizard = self.wizard()
        page = wizard.profile_page
        self.fill(wizard)
        page.key_file.setText("")
        self.assertFalse(page.isComplete())
        page.key.none.setChecked(True)
        self.assertTrue(page.isComplete())
        self.assertIsNone(page.answers().key_file)
        self.assertFalse(page.key_file.isEnabled())
        self.assertFalse(page.key.create.isEnabled())
        page.key.none.setChecked(False)
        self.assertFalse(page.isComplete())
        # Create key file...: the suggestion follows the profile name.
        import tempfile

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        asked = []

        def choose(suggested):
            asked.append(suggested)
            return str(folder / "work.keyx")

        page.key.choose = choose
        page.key.create.click()
        self.assertEqual(asked, [str(Path("~/data/work.keyx").expanduser())])
        created = folder / "work.keyx"
        self.assertTrue(created.is_file())
        self.assertEqual(created.stat().st_mode & 0o777, 0o600)
        self.assertEqual(page.answers().key_file, str(created))
        self.assertIn("Keep a copy", page.key.message.text())
        self.assertTrue(page.isComplete())
        # Never over an existing file; a cancelled choice does nothing.
        before = created.read_bytes()
        page.key.create.click()
        self.assertEqual(created.read_bytes(), before)
        self.assertIn("exists already", page.key.message.text())
        page.key.choose = lambda suggested: ""
        page.key.create.click()
        self.assertEqual(page.answers().key_file, str(created))

    def test_answers_are_needed_and_the_profile_new(self):
        wizard = self.wizard(exists={"work"})
        page = wizard.profile_page
        self.assertFalse(page.isComplete())
        self.fill(wizard)
        self.assertFalse(page.isComplete())
        self.assertIn("exists", page.problem.text())
        wizard.next()
        self.assertIs(wizard.currentPage(), page)
        page.profile.setText("home")
        self.assertTrue(page.isComplete())
        page.persistent_hub.setChecked(True)
        self.assertFalse(page.isComplete())
        page.hub.setText("~/home.kdbx")
        self.assertEqual(page.answers().hub, "~/home.kdbx")
        self.assertFalse(page.answers().desktop)

    def test_a_refused_plan_stops_there(self):
        def refuse(answers):
            raise CommandError("the cloud folder Drive:kp-work is not empty")

        wizard = self.wizard(plan=refuse)
        self.fill(wizard)
        wizard.next()
        self.wait_for(lambda: not wizard.plan_page.task.running)
        self.settle(None, 0.05)
        self.assertIn("not empty", wizard.plan_page.view.toPlainText())
        wizard.next()
        self.assertIs(wizard.currentPage(), wizard.plan_page)

    def test_waits_for_the_database_then_sets_up_once(self):
        from PySide6.QtWidgets import QWizard

        wizard = self.wizard()
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        page = wizard.database_page
        self.assertIs(wizard.currentPage(), page)
        self.assertIn("kp-sync-new-work", page.steps.text())
        page.open.click()
        self.assertEqual(self.opened, [True])
        self.settle(None, 0.05)
        self.assertFalse(page.isComplete())
        wizard.next()
        self.assertIs(wizard.currentPage(), page)
        self.present = True
        self.wait_for(page.isComplete)
        self.release.clear()
        wizard.next()
        self.wait_for(lambda: self.applied)
        self.assertEqual(self.applied[0][1], page.path)
        self.assertFalse(
            wizard.button(QWizard.WizardButton.CancelButton).isEnabled()
        )
        # Live check: the page stayed blank while setup ran.
        self.assertIn(
            "running kp-sync setup", wizard.apply_page.view.toPlainText()
        )
        wizard.reject()
        self.assertTrue(wizard.isVisible())
        self.release.set()
        self.wait_for(lambda: wizard.apply_page.finished)
        self.assertTrue(wizard.apply_page.succeeded)
        wizard.back()
        wizard.apply_page.initializePage()
        self.settle(None, 0.05)
        self.assertEqual(len(self.applied), 1)

    def test_the_file_is_checked_again_before_setting_up(self):
        wizard = self.wizard()
        self.fill(wizard)
        wizard.next()
        self.wait_for(wizard.plan_page.isComplete)
        wizard.next()
        self.present = True
        self.wait_for(wizard.database_page.isComplete)
        self.present = False
        wizard.next()
        self.assertIs(wizard.currentPage(), wizard.database_page)
        self.assertEqual(self.applied, [])


class DaemonCommandsTest(Base):
    def setUp(self):
        super().setUp()
        from kp_sync.config import load_config

        (self.home / ".config" / "kp-sync" / "t.toml").write_text("")
        self.config = load_config(None, profile="t", environ=dict(os.environ))

    def test_state_asks_systemd_and_never_the_socket(self):
        calls = []

        def systemctl(argv, **kwargs):
            calls.append(argv)
            out = "inactive" if "is-active" in argv else "enabled"
            return subprocess.CompletedProcess(argv, 3, out + "\n", "")

        with patch.object(
            commands, "run", side_effect=AssertionError("kp-sync ran")
        ):
            state = commands.daemon_state(
                self.config, self.run, runner=systemctl
            )
        self.assertEqual(
            (state["running"], state["state"], state["activation"]),
            (False, "inactive", "enabled"),
        )
        self.assertEqual(
            calls,
            [
                [
                    "systemctl",
                    "--user",
                    "is-active",
                    "--",
                    "kp-sync@t.service",
                ],
                [
                    "systemctl",
                    "--user",
                    "is-enabled",
                    "--",
                    "kp-sync@t.socket",
                ],
            ],
        )

    def test_actions_are_the_cli_service_commands(self):
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv[argv.index("service") :])
            return subprocess.CompletedProcess(argv, 0, "", "")

        for action in (
            "start",
            "stop",
            "restart",
            "enable",
            "disable",
            "install",
            "uninstall",
        ):
            commands.daemon_service(self.config, action, runner=runner)
        self.assertEqual(
            seen,
            [
                ["service", "start", "daemon"],
                ["service", "stop", "daemon"],
                ["service", "restart", "daemon"],
                ["service", "enable", "daemon", "--now"],
                ["service", "disable", "daemon", "--now"],
                ["service", "install", "daemon"],
                ["service", "uninstall", "daemon"],
            ],
        )
        with self.assertRaises(ValueError):
            commands.daemon_service(self.config, "unknown", runner=runner)
        with self.assertRaisesRegex(CommandError, "refused"):
            commands.daemon_service(
                self.config,
                "install",
                runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                    argv, 1, "", "refused"
                ),
            )

    def test_debug_sync_captures_each_forwarded_line(self):
        # The real client over a socket, answered as a daemon does.
        import socket

        from kp_sync.daemon.client import Client
        from kp_sync.daemon.protocol import Connection, validate_request

        a, b = socket.socketpair()
        server, connection = Connection(a), Connection(b)
        seen = []

        def serve():
            seen.append(validate_request(server.receive()))
            for message in ("DEBUG: first", "DEBUG: second"):
                server.send({"type": "log", "message": message})
            server.send({"type": "result", "result": {"action": "unchanged"}})
            server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = Client(self.config, directory=self.run)
        with patch.object(client, "connect", return_value=connection):
            self.assertEqual(
                commands.debug_sync(self.config, self.run, client=client),
                {
                    "result": {"action": "unchanged"},
                    "lines": ["DEBUG: first", "DEBUG: second"],
                },
            )
        thread.join(5)
        self.assertEqual(
            {key: seen[0][key] for key in ("command", "wait", "ui", "debug")},
            {"command": "sync", "wait": True, "ui": "gui", "debug": True},
        )

    def test_keepassxc_commands_keep_passwords_out_of_results(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return completed(argv, 0, "", "INFO: disconnected\n")

        outcome = commands.keepassxc_disconnect(self.config, runner=runner)
        self.assertIn("disconnected", outcome.output)
        self.assertEqual(calls[0][-1], "keepassxc-disconnect")
        with patch("kp_sync.keepassxc.pairing_status") as status:
            status.return_value = {
                "configured": True,
                "paired": True,
                "error": None,
            }
            self.assertEqual(
                commands.keepassxc_status(self.config), status.return_value
            )
        with patch(
            "kp_sync.keepassxc.test_lookup",
            return_value={
                "matched": True,
                "opens_database": True,
                "message": "opens",
            },
        ) as lookup:
            result = commands.keepassxc_test(self.config)
        lookup.assert_called_once_with(self.config)
        self.assertNotIn("password", result)

    def test_the_journal_of_both_units(self):
        seen = []

        def journal(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "INFO: synced\n", "")

        self.assertEqual(
            commands.daemon_log(self.config, runner=journal), "INFO: synced\n"
        )
        self.assertEqual(seen[0][:2], ["journalctl", "--user"])
        self.assertIn("--unit=kp-sync@t.service", seen[0])
        self.assertIn("--unit=kp-sync-sync@t.service", seen[0])

        def broken(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "no journal")

        with self.assertRaises(CommandError):
            commands.daemon_log(self.config, runner=broken)


class FakeDaemon:
    def __init__(self, state, refusals=None):
        self.state = state
        self.refusals = refusals or []
        self.actions = []

    def daemon_state(self):
        return dict(self.state)

    def daemon_service(self, action):
        self.actions.append(action)
        return Outcome(0, f"did {action}", "")

    def daemon_refusals(self):
        return self.refusals

    def daemon_log(self):
        return "INFO: line one\nERROR: line two\n"

    def debug_sync_dialog(self, parent=None):
        from PySide6.QtWidgets import QDialog

        fake = self

        class Fake(QDialog):
            def start(self):
                fake.actions.append("debug")

        return Fake(parent)


RUNNING = {
    "running": True,
    "service": "kp-sync@t.service",
    "socket": "kp-sync@t.socket",
    "state": "active",
    "activation": "enabled",
    "error": None,
}


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class DaemonPageTest(QtCase):
    wait_for = SessionsPageTest.wait_for

    def page(self, state, refusals=None):
        from kp_sync.gui.app import DaemonPage

        self.fake = FakeDaemon(state, refusals)
        page = DaemonPage(self.fake)
        self.addCleanup(page.deleteLater)
        page.show()
        page.load()
        self.wait_for(lambda: page.info)
        self.wait_for(lambda: "line two" in page.log.toPlainText())
        return page

    def buttons(self, page):
        return [
            button.isEnabled()
            for button in (
                page.start,
                page.stop,
                page.restart,
                page.turn_on,
                page.turn_off,
            )
        ]

    def test_buttons_follow_the_state(self):
        page = self.page(RUNNING)
        self.assertEqual(page.state.text(), "Running")
        self.assertTrue(page.install.isEnabled())
        self.assertTrue(page.remove.isEnabled())
        self.assertTrue(page.debug.isEnabled())
        self.assertEqual(self.buttons(page), [False, True, True, False, True])
        stopped = self.page(dict(RUNNING, running=False, state="inactive"))
        self.assertFalse(stopped.debug.isEnabled())
        self.assertEqual(stopped.state.text(), "Not running")
        self.assertIn("A request starts it", stopped.details.text())
        self.assertEqual(
            self.buttons(stopped), [True, False, False, False, True]
        )
        off = self.page(
            dict(
                RUNNING, running=False, state="inactive", activation="disabled"
            )
        )
        self.assertIn("Nothing starts it", off.details.text())
        self.assertEqual(self.buttons(off), [True, False, False, True, False])
        by_hand = self.page(dict(RUNNING, state="inactive"))
        self.assertEqual(by_hand.state.text(), "Running outside systemd")
        self.assertFalse(by_hand.stop.isEnabled())
        unusable = self.page(dict(RUNNING, error="no units for --config"))
        self.assertEqual(self.buttons(unusable), [False] * 5)

    def test_stopping_and_turning_off_are_confirmed(self):
        page = self.page(RUNNING, refusals=["application KeePassXC"])
        asked = []

        def no(action, reasons):
            asked.append((action, reasons))
            return False

        with patch.object(page, "confirm", side_effect=no):
            for button in (page.stop, page.restart, page.turn_off):
                button.click()
                self.wait_for(lambda: not page.asking.running)
                self.settle(None, 0.02)
        self.assertEqual(self.fake.actions, [])
        self.assertEqual(
            asked,
            [
                (action, ["application KeePassXC"])
                for action in ("stop", "restart", "disable")
            ],
        )
        with patch.object(page, "confirm", return_value=True):
            page.turn_off.click()
            self.wait_for(lambda: self.fake.actions)
        self.wait_for(lambda: "did disable" in page.message.text())
        self.assertEqual(self.fake.actions, ["disable"])

    def test_starting_needs_no_question(self):
        page = self.page(dict(RUNNING, running=False, state="inactive"))
        with patch.object(page, "confirm") as confirm:
            page.start.click()
            self.wait_for(lambda: "did start" in page.message.text())
        confirm.assert_not_called()
        self.assertEqual(self.fake.actions, ["start"])

    def test_install_remove_and_debug_are_explicit_actions(self):
        page = self.page(RUNNING, refusals=["application KeePassXC"])
        with patch.object(page, "confirm", return_value=False):
            page.install.click()
            page.remove.click()
            self.wait_for(lambda: not page.asking.running)
        self.assertEqual(self.fake.actions, [])
        with patch.object(page, "confirm", return_value=True):
            page.remove.click()
            # Its result shown: Debug waits for a unit action.
            self.wait_for(
                lambda: self.fake.actions and not page.acting.running
            )
        self.assertEqual(self.fake.actions, ["uninstall"])
        page.debug.click()
        self.assertEqual(self.fake.actions[-1], "debug")

    def test_the_question_defaults_to_no(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox

        page = self.page(RUNNING)
        seen = []

        def answer():
            box = QApplication.activeModalWidget()
            if box is None:
                QTimer.singleShot(20, answer)
                return
            seen.append(
                box.defaultButton()
                is box.button(QMessageBox.StandardButton.No)
            )
            box.defaultButton().click()

        QTimer.singleShot(20, answer)
        self.assertFalse(page.confirm("disable", ["a drive"]))
        self.assertEqual(seen, [True])
