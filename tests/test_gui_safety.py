# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for the window's slow, late, odd or repeated operations.

They cover changes that must not be killed halfway, results that arrive
for a question no longer asked, requests with extreme values, and what
the window writes into the profile and the login entries.
"""

import json
import os
import shlex
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from kp_sync import desktop_entries as entries
from kp_sync.gui import commands, relay_setup, session_setup, settings
from kp_sync.gui.protocol import RequestError, parse_request
from kp_sync.retire_copy import retire
from tests.test_config_edit import HAVE_TOMLKIT
from tests.test_desktop_entries import PROFILE
from tests.test_desktop_entries import Base as EntriesBase
from tests.test_gui import HAVE_QT, QtCase
from tests.test_upgrade import Base

ANSWERS = commands.NewDatabase(
    profile="new",
    remote="Drive:new",
    key_file=None,
    drive_dir="kp",
    history_dir="kp-sync",
    hub=None,
    rclone_config=None,
    desktop=False,
)


class CommandLimitsTest(Base):
    def setUp(self):
        super().setUp()
        self.calls = []

    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    def test_what_changes_something_is_never_killed(self):
        config, run = self.config, {"runner": self.runner}
        for name, call in {
            "drive-setup": lambda: commands.drive_setup(
                config, "/m", "key", **run
            ),
            "drive-retire": lambda: commands.retire(config, "k", "S:U", **run),
            "retire-copy": lambda: commands.retire_copy(
                config, "hub:1", **run
            ),
            "retire-session": lambda: commands.retire_session(
                config, "session:h:1", **run
            ),
            "end-session": lambda: commands.end_session(config, "1", **run),
            "cleanup": lambda: commands.cleanup_apply(
                config, "runtime", **run
            ),
            "repair-history": lambda: commands.repair_history_apply(
                config, **run
            ),
        }.items():
            with self.subTest(name):
                self.calls.clear()
                call()
                ((argv, timeout),) = self.calls
                self.assertIn(name, argv)
                self.assertIsNone(timeout)

    def test_previews_keep_their_limit(self):
        commands.cleanup_preview(self.config, runner=self.runner)
        self.assertEqual(self.calls[0][1], commands.TIMEOUT)

    def test_a_new_database_is_set_up_without_a_limit(self):
        limits = []

        def run(*arguments, timeout=commands.TIMEOUT, **_kwargs):
            limits.append(timeout)
            return commands.Outcome(0, "", "")

        with (
            patch.object(commands, "run_kp_sync", run),
            patch.object(commands, "place_database", lambda *_: []),
        ):
            ok, _text = commands.new_database_apply(
                ANSWERS, self.root / "absent.kdbx", cleanup=False
            )
        self.assertTrue(ok)
        self.assertEqual(limits, [None, None])

    def test_output_that_is_not_utf8_is_still_shown(self):
        def runner(argv, **kwargs):
            return subprocess.run(["printf", r"done \377"], **kwargs)

        outcome = commands.drive_setup(self.config, "/m", "k", runner=runner)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.output, "done \N{REPLACEMENT CHARACTER}")


class RequestTest(unittest.TestCase):
    def test_odd_requests_are_refused_not_crashes(self):
        for text in (
            '{"operation": []}',
            '{"operation": {}}',
            '{"operation": "warn", "prompt": "x", "timeout": NaN}',
            "[" * 100_000,
        ):
            with self.subTest(text[:40]), self.assertRaises(RequestError):
                parse_request(text)


class ProfileEditTest(EntriesBase):
    """The forms check the profile they edit, not the default one."""

    def setUp(self):
        super().setUp()
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        patcher = patch.dict(
            os.environ,
            {"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.runtime)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = self.home / ".config" / "kp-sync" / "test.toml"

    @unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
    def test_an_endpoint_at_the_profiles_own_hub_is_refused(self):
        before = self.path.read_text()
        record = {
            "name": "disk",
            "type": "file",
            "path": str(self.runtime / "test" / "pass.kdbx"),
        }
        with self.assertRaisesRegex(Exception, "is the hub itself"):
            settings.save_record(self.config(), "endpoints", None, "", record)
        self.assertEqual(self.path.read_text(), before)

    @unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
    def test_every_form_names_the_profile(self):
        relay = {"host": "h", "allowed_hosts": ["*"]}
        session = session_setup.NamedSession(name="s", target="host")
        for name, edit in {
            "scalars": lambda c: settings.save_scalars(
                c, {"ui": {"progress": False}}
            ),
            "relay": lambda c: relay_setup.add_relay(c, "new", relay),
            "session": lambda c: session_setup.add_session(c, session),
        }.items():
            with self.subTest(name):
                self.assertEqual(edit(self.config()).profile, "test")

    @unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
    def test_an_endpoint_joins_an_inline_list(self):
        self.write('endpoints = [{name="x", type="file", path="/m/x.kdbx"}]\n')
        record = {"name": "y", "type": "file", "path": "/m/y.kdbx"}
        config = settings.save_record(
            self.config(), "endpoints", None, "", record
        )
        self.assertEqual([item.name for item in config.endpoints], ["x", "y"])
        self.assertEqual(
            [item.name for item in self.config().endpoints], ["x", "y"]
        )

    def relay_entry(self):
        return entries.relay_entry_path(self.config(), self.paths)

    def turn_off(self):
        path = self.relay_entry()
        text = path.read_text()
        path.write_text(
            text.replace(
                "X-GNOME-Autostart-enabled=true",
                "X-GNOME-Autostart-enabled=false",
            )
        )

    def saved(self, before):
        from kp_sync.gui.wizards import Wizards

        real = entries.sync_relay_entry

        def sync(config, **kwargs):
            return real(config, paths=self.paths, **kwargs)

        with (
            patch.object(entries, "sync_relay_entry", sync),
            patch(
                "kp_sync.sessions.session.kp_sync_executable",
                lambda: self.executable,
            ),
        ):
            return Wizards(self.config())._relay_entry(before)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_saving_a_relay_keeps_its_login_entry_turned_off(self):
        before = self.config()
        entries.sync_relay_entry(
            before, executable=self.executable, paths=self.paths
        )
        self.turn_off()
        self.write(PROFILE.replace('"nas"', '"other"'))
        text = self.saved(before)
        self.assertIn("enabled=false\n", self.relay_entry().read_text())
        self.assertIn("keep the relays from starting", text)
        # Marking another relay asks for it again.
        before = self.config()
        self.write(PROFILE + "autostart = true\n")
        text = self.saved(before)
        self.assertIn("enabled=true\n", self.relay_entry().read_text())
        self.assertIn("start with the desktop session", text)

    def test_a_foreign_icon_does_not_fail_a_removal(self):
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        icon = entries.icon_path(self.paths)
        icon.unlink()
        icon.symlink_to(self.root / "elsewhere.svg")
        (menu,) = entries.uninstall_gui(self.config(), paths=self.paths)
        self.assertFalse(menu.exists())
        self.assertTrue(icon.is_symlink())


class PreviewCommandTest(unittest.TestCase):
    def test_the_command_to_apply_can_be_pasted(self):
        copy = "cloud:Old Drive:kp $(x)"
        report = {
            "identity": copy,
            "kind": "cloud",
            "shared_stores": {},
            "warnings": [],
            "blockers": [],
            "eligible": True,
        }
        engine = SimpleNamespace(copy_retire_preview=lambda _copy: report)
        lines = []
        with patch("kp_sync.retire_copy._record_lines", lambda _r: []):
            self.assertEqual(retire(engine, copy, out=lines.append), 0)
        command = lines[-1].partition("To apply: ")[2]
        self.assertEqual(
            shlex.split(command),
            ["kp-sync", "retire-copy", copy, "--confirm", copy],
        )


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class LateResultsTest(QtCase):
    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)

    def test_a_superseded_result_is_dropped(self):
        from kp_sync.gui.wizards import Task

        task, seen = Task(), []
        task.done.connect(lambda result, error: seen.append((result, error)))
        first, second = threading.Event(), threading.Event()
        ended = threading.Event()

        def old():
            first.wait(5)
            ended.set()
            return "old"

        task.start(old)
        task.start(lambda: second.wait(5) and "new")
        first.set()
        self.assertTrue(ended.wait(5))
        self.settle(None, 0.1)
        self.assertEqual(seen, [])
        self.assertTrue(task.running)
        second.set()
        self.wait_for(lambda: seen)
        self.assertEqual(seen, [("new", None)])
        self.assertFalse(task.running)

    def test_a_preview_for_earlier_answers_is_never_accepted(self):
        from kp_sync.gui.wizards import NewPlanPage

        gates = {"a": threading.Event(), "b": threading.Event()}
        answers = iter("ab")

        def plan(answer):
            gates[answer].wait(5)
            return f"plan for {answer}"

        page = NewPlanPage(plan)
        self.addCleanup(page.deleteLater)
        page.wizard = lambda: SimpleNamespace(
            profile_page=SimpleNamespace(answers=lambda: next(answers))
        )
        page.initializePage()
        page.initializePage()  # Back, other answers, Next
        gates["a"].set()
        self.settle(None, 0.2)
        self.assertFalse(page.isComplete())
        self.assertNotIn("plan for a", page.view.toPlainText())
        gates["b"].set()
        self.wait_for(page.isComplete)
        self.assertEqual(page.view.toPlainText(), "plan for b")

    def test_a_result_after_the_window_is_gone_is_silent(self):
        import shiboken6

        from kp_sync.gui.wizards import Task

        task, gate, raised = Task(), threading.Event(), []
        with patch.object(threading, "excepthook", raised.append):
            before = set(threading.enumerate())
            task.start(lambda: gate.wait(5))
            (worker,) = set(threading.enumerate()) - before
            shiboken6.delete(task)
            gate.set()
            worker.join(5)
        self.assertEqual(raised, [])

    def test_a_very_long_timeout_still_shows_the_question(self):
        from kp_sync.gui.dialog import build_window

        rows = [{"id": "1", "local": "a", "remote": "b"}]
        for request in (
            {"operation": "warn", "prompt": "x"},
            {"operation": "choose", "prompt": "x", "options": ["a"]},
            {"operation": "review", "conflicts": rows},
        ):
            for timeout in (10**7, float("inf")):
                with self.subTest(request["operation"], timeout=timeout):
                    text = json.dumps({**request, "timeout": timeout})
                    window = build_window(parse_request(text))
                    self.addCleanup(window.deleteLater)
                    self.assertEqual(window.timer.interval(), 2**31 - 1)

    def test_a_password_typed_over_hides_the_generated_one(self):
        from kp_sync.gui.wizards import RelayUserDialog

        dialog = RelayUserDialog(lambda: "generated")
        self.addCleanup(dialog.deleteLater)
        dialog.generate_now()
        self.assertFalse(dialog.shown.isHidden())
        dialog.password.setText("mine")
        self.assertTrue(dialog.shown.isHidden())
        self.assertEqual(dialog.shown.text(), "")
        dialog.generate_now()
        self.assertEqual(dialog.shown.text(), "generated")
        self.assertFalse(dialog.copy.isHidden())


if __name__ == "__main__":
    unittest.main()
