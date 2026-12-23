# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The qt UI backend and the daemon's gui path with it.

Helpers run offscreen (see ``tests.test_gui``); stand-in helpers are
small scripts speaking the protocol. Values are made up.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import log
from kp_sync.config import load_config
from kp_sync.daemon.client import Client
from kp_sync.daemon.server import Controller, Server
from kp_sync.engine import SyncResult
from kp_sync.integration import qt_checks
from kp_sync.ui.base import UIUnavailable
from kp_sync.ui.factory import create_ui
from kp_sync.ui.progress import TEXT, SyncProgress
from kp_sync.ui.qt import AutoQtUI, QtUI, failure_cause, helper_command
from tests.test_gui import (
    CONFLICTS,
    HAVE_QT,
    HELPER,
    SECRET,
    helper_environ,
    helper_environment,
)

NO_FILE = "cannot open shared object file: No such file or directory\n"
#: What Qt 6 prints without libxcb-cursor0, then with QT_DEBUG_PLUGINS.
NO_CURSOR = (
    "qt.qpa.plugin: From 6.5.0, xcb-cursor0 or libxcb-cursor0 is needed to "
    "load the Qt xcb platform plugin.\n"
)
NO_CURSOR_DEBUG = (
    "qt.core.library: cannot load: Cannot load library "
    f"/x/platforms/libqxcb.so: libxcb-cursor.so.0: {NO_FILE}{NO_CURSOR}"
)
NO_EGL = f"ERROR: PySide6 cannot be loaded: libEGL.so.1: {NO_FILE}"

_find_spec = importlib.util.find_spec


def pyside_present(test):
    """Make the backend see PySide6 for the rest of ``test``.

    Stand-in helpers need no Qt, so these tests also run where the gui
    extra is missing (CI). Only the name ``PySide6`` is answered; the
    missing-PySide6 test patches it away again.
    """

    def find_spec(name, *args, **kwargs):
        if name == "PySide6":
            return _find_spec(name, *args, **kwargs) or object()
        return _find_spec(name, *args, **kwargs)

    patcher = patch("kp_sync.ui.qt.importlib.util.find_spec", find_spec)
    patcher.start()
    test.addCleanup(patcher.stop)


#: End by SIGABRT as Qt does, but leave no crash report on the computer:
#: the kernel dumps nothing of a process that is not dumpable
#: (PR_SET_DUMPABLE is 4).
ABORT = "import ctypes, os; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); os.abort()"


class QtBackendTest(unittest.TestCase):
    def setUp(self):
        pyside_present(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.record = self.root / "record.json"

    def stub(self, body):
        """A stand-in helper that records what it was given."""
        script = self.root / "stub.py"
        script.write_text(textwrap.dedent("""
                import json, os, sys, time
                request = sys.stdin.read()
                with open(sys.argv[1], "w") as stream:
                    json.dump(
                        {"argv": sys.argv, "environ": dict(os.environ),
                         "request": request},
                        stream,
                    )
                request = json.loads(request)
                """) + textwrap.dedent(body))
        return [sys.executable, str(script), str(self.record)]

    def recorded(self):
        return json.loads(self.record.read_text())

    def test_factory_and_configuration_select_qt(self):
        self.assertIsInstance(create_ui("gui", gui="qt"), QtUI)
        home = self.root / "home"
        (home / ".config" / "kp-sync").mkdir(parents=True)
        (home / ".config" / "kp-sync" / "q.toml").write_text(
            '[ui]\ngui = "qt"\n'
        )
        environ = {"HOME": str(home), "XDG_RUNTIME_DIR": str(self.root)}
        config = load_config(None, profile="q", environ=environ, home=home)
        self.assertEqual(config.ui["gui"], "qt")
        self.assertEqual(QtUI().command, helper_command())
        self.assertEqual(helper_command(), HELPER)

    def test_review_payload_and_password_only_on_pipes_never_logged(self):
        command = self.stub("""
            if request["operation"] == "review":
                print(json.dumps({c["id"]: "other"
                                  for c in request["conflicts"]}))
            else:
                print(json.dumps(request["prompt"] + "!"))
            """)
        conflicts = [dict(CONFLICTS[0], other=SECRET), *CONFLICTS[1:]]
        stderr = io.StringIO()
        saved = log.settings()
        log.configure(debug=True, environ={})
        try:
            with contextlib.redirect_stderr(stderr):
                ui = QtUI(command=command, timeout=30)
                answer = ui.review(conflicts)
                record = self.recorded()
                typed = ui.password("Password for pass.kdbx")
        finally:
            log.restore_settings(saved)
        self.assertEqual(answer, dict.fromkeys(answer, "other"))
        self.assertEqual(len(answer), 3)
        self.assertEqual(typed, "Password for pass.kdbx!")
        self.assertIn(SECRET, record["request"])
        self.assertNotIn(SECRET, json.dumps(record["argv"]))
        self.assertNotIn(SECRET, json.dumps(record["environ"]))
        self.assertIn("stub.py", stderr.getvalue())
        self.assertNotIn(SECRET, stderr.getvalue())
        sent = json.loads(self.recorded()["request"])
        self.assertEqual(sent["operation"], "password")
        self.assertEqual(sent["timeout"], 30)

    def test_invalid_review_answers_are_refused_not_applied(self):
        for answer in (
            '{"entry:aa:Password": "other"}',
            '{"entry:aa:Password": "mine", "entry:aa:URL": "hub", '
            '"entry:bb:Notes": "hub"}',
            '{"entry:aa:Password": "hub", "entry:aa:URL": "hub", '
            '"entry:bb:Notes": "hub", "entry:cc:Title": "other"}',
            '"hub"',
            "not json",
        ):
            with self.subTest(answer=answer):
                command = self.stub(f"print({answer!r})")
                with self.assertRaises(UIUnavailable):
                    QtUI(command=command, timeout=30).review(CONFLICTS)

    def test_cancel_crash_and_hang_defer_or_fail_safely(self):
        ui = QtUI(command=self.stub("print('null')"), timeout=30)
        self.assertIsNone(ui.review(CONFLICTS))
        self.assertIsNone(ui.confirm("Merge?"))
        ui = QtUI(command=self.stub("sys.exit(1)"), timeout=30)
        self.assertIsNone(ui.review(CONFLICTS))
        for body in ("sys.exit(3)", ABORT, "print('{')"):
            with self.subTest(body=body):
                ui = QtUI(command=self.stub(body), timeout=30)
                with self.assertRaises(UIUnavailable):
                    ui.review(CONFLICTS)
        ui = QtUI(command=self.stub("time.sleep(60)"), timeout=1)
        started = time.monotonic()
        with patch("kp_sync.ui.qt.GRACE", 0):
            self.assertIsNone(ui.review(CONFLICTS))
        self.assertLess(time.monotonic() - started, 30)

    def test_missing_pyside_defers_with_install_hint(self):
        command = self.stub("print('{}')")
        with patch(
            "kp_sync.ui.qt.importlib.util.find_spec", return_value=None
        ):
            with self.assertRaisesRegex(UIUnavailable, "gui extra"):
                QtUI(command=command).review(CONFLICTS)
            with self.assertRaisesRegex(UIUnavailable, "gui extra"):
                QtUI(command=command).confirm("Merge?")
        self.assertFalse(self.record.exists())

    def crash(self, stderr, end=ABORT):
        return self.stub(f"sys.stderr.write({stderr!r}); {end}")

    @contextlib.contextmanager
    def programs(self, *names):
        """Stand-in zenity and kdialog; ``asked`` lists their calls."""
        asked = []

        def answer(argv, **options):
            if argv[0] in ("zenity", "kdialog"):
                asked.append(argv)
                if "--menu" in argv:  # kdialog's answer is an index
                    return subprocess.CompletedProcess(argv, 0, "0\n", "")
                return subprocess.CompletedProcess(argv, 0, "typed\n", "")
            return real(argv, **options)

        real = subprocess.run
        with (
            patch(
                "kp_sync.ui.qt.shutil.which",
                lambda name: f"/usr/bin/{name}" if name in names else None,
            ),
            patch("kp_sync.ui.gui.subprocess.run", answer),
        ):
            yield asked

    def test_auto_asks_with_another_program_when_qt_cannot_start(self):
        for stderr, end, names, used, cause in (
            (NO_CURSOR, ABORT, ("zenity", "kdialog"), "zenity", "xcb"),
            (NO_CURSOR, ABORT, ("kdialog",), "kdialog", "xcb"),
            (NO_EGL, "sys.exit(3)", ("zenity",), "zenity", "libEGL.so.1"),
        ):
            with self.subTest(names=names, end=end):
                output = io.StringIO()
                with self.programs(*names) as asked:
                    ui = AutoQtUI(command=self.crash(stderr, end), timeout=30)
                    with contextlib.redirect_stderr(output):
                        self.assertTrue(ui.confirm("Merge?"))
                        self.record.unlink()
                        self.assertEqual(ui.password("Password"), "typed")
                        ui.warn("Careful")
                        self.assertTrue(ui.file_path("Key file"))
                        ui.choose("Which?", iter(["typed", "b"]))
                self.assertEqual({argv[0] for argv in asked}, {used})
                self.assertEqual(len(asked), 5)
                self.assertFalse(self.record.exists())  # Qt tried once
                self.assertEqual(output.getvalue().count("INFO:"), 1)
                self.assertIn(f"using {used} instead", output.getvalue())
                self.assertIn(cause, output.getvalue())

    def test_auto_keeps_every_other_outcome_of_qt(self):
        kill = "import signal; os.kill(os.getpid(), signal.{})"
        with self.programs("zenity") as asked:
            for body in ("print('null')", "sys.exit(1)"):
                ui = AutoQtUI(command=self.stub(body), timeout=30)
                self.assertIsNone(ui.confirm("Merge?"))
            for body in (
                "sys.exit(2)",
                "print('{')",
                # Ended from outside, as at logout: not asked again.
                kill.format("SIGTERM"),
                kill.format("SIGHUP"),
                kill.format("SIGKILL"),
            ):
                with self.subTest(body=body):
                    ui = AutoQtUI(command=self.stub(body), timeout=30)
                    with self.assertRaises(UIUnavailable):
                        ui.confirm("Merge?")
            # An explicit choice of qt is kept, and the cause said.
            with self.assertRaisesRegex(UIUnavailable, "libxcb-cursor0"):
                QtUI(command=self.crash(NO_CURSOR)).confirm("Merge?")
            with self.assertRaisesRegex(UIUnavailable, "resolve in a term"):
                AutoQtUI(command=self.crash(NO_CURSOR)).review(CONFLICTS)
        self.assertEqual(asked, [])
        with self.programs(), self.assertRaisesRegex(UIUnavailable, "cursor"):
            AutoQtUI(command=self.crash(NO_CURSOR)).confirm("Merge?")

    def test_the_cause_quotes_only_a_library_name(self):
        for stderr, cause in (
            ("", "^$"),
            (f"boom {SECRET}", "^$"),
            (NO_CURSOR, "probably libxcb-cursor0"),
            (
                NO_CURSOR_DEBUG,
                "library libxcb-cursor.so.0 is missing .package",
            ),
            (NO_EGL, "library libEGL.so.1 is missing$"),
            # Qt suggests the library here too.
            (
                "qt.qpa.xcb: could not connect to display \n" + NO_CURSOR,
                "open",
            ),
            # Other plugins may miss what they like.
            ("/x/libqsqlodbc.so: libodbc.so.2: " + NO_FILE, "^$"),
        ):
            with self.subTest(stderr=stderr):
                found = failure_cause(stderr)
                self.assertRegex(found, cause)
                self.assertNotIn(SECRET, found)

    def test_the_waiting_window_becomes_zenitys_when_qt_cannot_start(self):
        for end, names, backend in (
            (ABORT, ("zenity",), "zenity"),
            (ABORT, (), "qt"),
            ("sys.exit(0)", ("zenity",), "qt"),  # hidden by the user
        ):
            command = self.crash(NO_CURSOR, end)
            started = []

            def popen(argv, **options):
                started.append(argv[0])
                if argv[0] == "zenity":
                    argv = [sys.executable, "-c", "import time; time.sleep(9)"]
                return real(argv, **options)

            real = subprocess.Popen
            with (
                self.subTest(backend=backend, names=names),
                self.programs(*names),
                patch("kp_sync.ui.qt.helper_command", lambda: command),
                patch("kp_sync.ui.progress.subprocess.Popen", popen),
                patch("kp_sync.ui.progress.error"),
                SyncProgress(enabled=True, delay=0, backend="qt") as progress,
            ):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not (
                    progress.process and progress.process.poll() is not None
                ):
                    time.sleep(0.05)
                # Checked every second.
                wait = 10 if backend == "zenity" else 1.5
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline and "zenity" not in started:
                    time.sleep(0.05)
                self.assertEqual(progress.backend, backend)
            self.assertEqual("zenity" in started, backend == "zenity")

    def test_doctor_says_whether_qt_can_start(self):
        display = {"DISPLAY": ":9"}

        self.assertEqual(qt_checks({}), [])
        script = self.root / "check.py"
        for body, good, text in (
            ("sys.exit(0)", True, "can start"),
            (
                f"sys.stderr.write({NO_CURSOR_DEBUG!r}); {ABORT}",
                False,
                "libxcb-cursor.so.0 is missing.*do not open",
            ),
        ):
            script.write_text(
                "import os, sys\n"
                "assert sys.argv[1:] == ['--check']\n"
                "assert os.environ['QT_DEBUG_PLUGINS'] == '1'\n" + body
            )
            command = [sys.executable, str(script)]
            with (
                self.subTest(good=good),
                patch("kp_sync.ui.qt.helper_command", lambda: command),
            ):
                (check,) = qt_checks({**os.environ, **display})
                self.assertEqual((check.name, check.ok), ("gui:qt", good))
                self.assertRegex(check.message, text)
        with patch(
            "kp_sync.ui.qt.importlib.util.find_spec", return_value=None
        ):
            self.assertEqual(qt_checks(display), [])

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_real_helper_check_starts_qt_without_a_request(self):
        environ = {**helper_environment(), "DISPLAY": ":none"}
        (check,) = qt_checks(environ)
        self.assertTrue(check.ok, check.message)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_real_helper_through_the_backend(self):
        with helper_environ():
            ui = QtUI(timeout=1)
            self.assertIsNone(ui.review(CONFLICTS))
            self.assertIsNone(ui.password("Password"))
            self.assertIsNone(ui.choose("Which?", ["a", "b"]))
            self.assertIsNone(ui.warn("Careful"))


def _gone(pid, seconds):
    """Whether process ``pid`` ends within ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class OtherBackendsReviewTest(unittest.TestCase):
    """zenity, kdialog and custom commands review in the Qt window."""

    setUp = QtBackendTest.setUp
    stub = QtBackendTest.stub
    recorded = QtBackendTest.recorded

    def backends(self):
        from kp_sync.ui.gui import CustomCommandUI, KDialogUI, ZenityUI

        return (
            ZenityUI(timeout=30),
            KDialogUI(timeout=30),
            CustomCommandUI(["made-up-command"], timeout=30),
        )

    def test_the_review_is_the_helpers_window(self):
        command = self.stub("""
            print(json.dumps({c["id"]: "other" for c in request["conflicts"]}))
            """)
        conflicts = [dict(CONFLICTS[0], other=SECRET), *CONFLICTS[1:]]
        for ui in self.backends():
            with self.subTest(backend=type(ui).__name__):
                with patch("kp_sync.ui.qt.helper_command", lambda: command):
                    answer = ui.review(conflicts)
                self.assertEqual(set(answer.values()), {"other"})
                record = self.recorded()
                request = json.loads(record["request"])
                self.assertEqual(request["operation"], "review")
                self.assertEqual(request["timeout"], 30)
                self.assertIn(SECRET, record["request"])
                self.assertNotIn(SECRET, json.dumps(record["argv"]))

    def test_without_pyside6_the_review_defers(self):
        real = importlib.util.find_spec

        def find_spec(name, *args, **kwargs):
            if name == "PySide6":
                return None
            return real(name, *args, **kwargs)

        for ui in self.backends():
            with self.subTest(backend=type(ui).__name__):
                with (
                    patch("importlib.util.find_spec", find_spec),
                    patch(
                        "kp_sync.ui.qt.helper_command",
                        lambda: self.fail("no helper without PySide6"),
                    ),
                    patch("subprocess.run") as run,
                    self.assertRaises(UIUnavailable) as raised,
                ):
                    ui.review(CONFLICTS)
                run.assert_not_called()
                self.assertIn("kp-sync resolve", str(raised.exception))

    def test_tkinter_is_never_imported(self):
        import builtins

        real = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name.split(".")[0] == "tkinter":
                raise AssertionError("tkinter imported")
            return real(name, *args, **kwargs)

        command = self.stub("print('null')")
        with (
            patch("builtins.__import__", guarded),
            patch("kp_sync.ui.qt.helper_command", lambda: command),
        ):
            for ui in self.backends():
                self.assertIsNone(ui.review(CONFLICTS))


class RescuePromptTest(unittest.TestCase):
    """The shutdown rescue question with the Qt dialogs."""

    setUp = QtBackendTest.setUp
    stub = QtBackendTest.stub
    recorded = QtBackendTest.recorded

    def coordinator(self, gui="qt"):
        from types import SimpleNamespace

        from kp_sync.daemon.rescue import RescueCoordinator

        config = SimpleNamespace(
            hub=self.root / "pass.kdbx",
            ui={"gui": gui},
            daemon={"rescue_wait": 60},
        )
        return RescueCoordinator(
            config,
            self.root,
            mounts_provider=lambda: [],
            notifier=lambda message, action: None,
            environ={"DISPLAY": ":1"},
        )

    def zenity(self, returncode=0):
        calls = []
        real = subprocess.run

        def run(argv, **kwargs):
            if argv[0] != "zenity":
                return real(argv, **kwargs)
            calls.append(argv)
            return subprocess.CompletedProcess(argv, returncode, "", "")

        patcher = patch("kp_sync.daemon.rescue.subprocess.run", run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_the_question_is_a_qt_window(self):
        command = self.stub("print(json.dumps(True))")
        zenity = self.zenity()
        with patch("kp_sync.ui.qt.helper_command", lambda: command):
            answer = self.coordinator()._desktop_prompt("Save it?", 30)
        self.assertIs(answer, True)
        self.assertEqual(zenity, [])
        request = json.loads(self.recorded()["request"])
        self.assertEqual(request["operation"], "confirm")
        self.assertEqual(request["prompt"], "Save it?")
        self.assertIs(request["default"], True)
        self.assertEqual(request["timeout"], 30)
        self.assertNotIn("Save it?", json.dumps(self.recorded()["argv"]))

    def test_no_and_closing_are_kept(self):
        for printed, expected in (("False", False), ("None", None)):
            with self.subTest(printed=printed):
                command = self.stub(f"print(json.dumps({printed}))")
                zenity = self.zenity()
                with patch("kp_sync.ui.qt.helper_command", lambda: command):
                    answer = self.coordinator()._desktop_prompt("Save?", 30)
                self.assertIs(answer, expected)
                self.assertEqual(zenity, [])

    def test_a_failing_helper_falls_back_to_zenity(self):
        command = self.stub("sys.exit(3)")
        zenity = self.zenity()
        with patch("kp_sync.ui.qt.helper_command", lambda: command):
            answer = self.coordinator()._desktop_prompt("Save it?", 30)
        self.assertIs(answer, True)
        self.assertEqual(zenity[0][:3], ["zenity", "--question", "--timeout"])
        # Within what the helper left of the budget.
        self.assertLess(int(zenity[0][3]), 30)

    def test_zenity_when_configured(self):
        zenity = self.zenity(returncode=1)
        with patch(
            "kp_sync.ui.qt.helper_command",
            lambda: self.fail("the helper must not run"),
        ):
            answer = self.coordinator("zenity")._desktop_prompt("Save?", 30)
        self.assertIs(answer, False)
        self.assertEqual(len(zenity), 1)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_the_real_window_defers_at_its_timeout(self):
        zenity = self.zenity()
        with helper_environ():
            started = time.monotonic()
            answer = self.coordinator()._desktop_prompt("Save it?", 1)
        self.assertIsNone(answer)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(zenity, [])


class QtProgressTest(unittest.TestCase):
    """The Qt waiting window, started and ended like zenity's."""

    INFO = "Profile: example | Database: /run/user/1000/example/pass.kdbx"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def stub(self, body="time.sleep(60)"):
        """A stand-in window that records each start."""
        script = self.root / "window.py"
        script.write_text(textwrap.dedent("""
                import json, os, sys, time
                request = sys.stdin.read()
                path = os.path.join(sys.argv[1], f"start-{os.getpid()}")
                with open(path + ".tmp", "w") as stream:
                    json.dump({"argv": sys.argv, "request": request}, stream)
                os.rename(path + ".tmp", path)
                """) + textwrap.dedent(body))
        command = [sys.executable, str(script), str(self.root)]
        patcher = patch("kp_sync.ui.qt.helper_command", lambda: command)
        patcher.start()
        self.addCleanup(patcher.stop)
        return command

    def starts(self, count, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = sorted(self.root.glob("start-*[0-9]"))
            if len(found) >= count:
                return [json.loads(path.read_text()) for path in found]
            time.sleep(0.02)
        self.fail(f"the window did not start {count} time(s)")

    def progress(self):
        return SyncProgress(
            enabled=True, delay=0, backend="qt", database_info=self.INFO
        )

    def test_the_request_goes_on_stdin_and_the_window_is_ended(self):
        command = self.stub()
        with self.progress() as progress:
            (start,) = self.starts(1)
            process = progress.process
            self.assertIsNone(process.poll())
        self.assertIsNotNone(process.poll())
        # Only the helper's own argv; the text travels on stdin.
        self.assertEqual(start["argv"], command[1:])
        request = json.loads(start["request"])
        self.assertEqual(request["operation"], "progress")
        self.assertEqual(request["parent"], os.getpid())
        self.assertEqual(
            request["prompt"].splitlines(), [*TEXT.splitlines(), self.INFO]
        )
        self.assertNotIn("timeout", request)

    def test_a_question_ends_the_window_and_rearms_it(self):
        self.stub()
        with self.progress() as progress:
            self.starts(1)
            first = progress.process
            with progress.paused():
                self.assertIsNotNone(first.poll())
                self.assertIsNone(progress.process)
            self.starts(2)
            self.assertIsNot(progress.process, first)

    def test_hiding_the_window_does_not_touch_the_sync(self):
        self.stub("sys.exit(0)")
        done = []
        with (
            patch("kp_sync.ui.progress.error") as log,
            self.progress() as progress,
        ):
            self.starts(1)
            progress.process.wait(timeout=10)
            done.append("synchronized after Hide")
        self.assertEqual(done, ["synchronized after Hide"])
        log.assert_not_called()
        self.assertEqual(len(self.starts(1)), 1)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_the_real_window_stays_until_the_sync_ends(self):
        with helper_environ(), self.progress() as progress:
            deadline = time.monotonic() + 10
            while progress.process is None and time.monotonic() < deadline:
                time.sleep(0.02)
            process = progress.process
            time.sleep(1.5)
            # Still open: a valid request, waiting for the daemon.
            self.assertIsNone(process.poll())
        self.assertTrue(_gone(process.pid, 5))

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_the_real_window_closes_when_its_starter_dies(self):
        starter = textwrap.dedent("""
            import json, os, subprocess, sys
            child = subprocess.Popen(
                sys.argv[1:], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            child.stdin.write(json.dumps(
                {"operation": "progress", "prompt": "Synchronizing",
                 "parent": os.getpid()}
            ).encode())
            child.stdin.close()
            print(child.pid, flush=True)
            """)
        result = subprocess.run(
            [sys.executable, "-c", starter, *HELPER],
            capture_output=True,
            text=True,
            timeout=30,
            env=helper_environment(),
            check=True,
        )
        pid = int(result.stdout)

        def kill():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)

        self.addCleanup(kill)
        self.assertTrue(_gone(pid, 15), "orphaned window still open")


class DaemonQtPathTest(unittest.TestCase):
    """The daemon's gui path with ``[ui].gui = "qt"``, a real server."""

    def setUp(self):
        pyside_present(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patcher = patch.dict(
            os.environ,
            {"XDG_RUNTIME_DIR": str(self.root)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("kp_sync.daemon.apps.notify_user")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("kp_sync.daemon.server.list_drives", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = load_config(
            environ={
                "XDG_RUNTIME_DIR": str(self.root),
                "HOME": str(self.root),
            },
            home=self.root,
            hostname="test",
        )
        self.config.ui["gui"] = "qt"
        self.config.ui["mode"] = "gui"
        self.config.ui["progress"] = False
        self.config.ui["dialog_timeout"] = 1
        self.answers = []

    def serve(self, command=None):
        test = self

        class Engine:
            def __init__(self, ui):
                self.ui = ui

            def sync(self, *, dry_run=False):
                answer = self.ui.review(CONFLICTS)
                test.answers.append(answer)
                return SyncResult(
                    current=None,
                    action="committed" if answer else "pending",
                    classifications={},
                )

        controller = Controller(self.config, engine_factory=Engine)
        self.addCleanup(controller.watch.close)
        self.addCleanup(lambda: controller.pool.shutdown(wait=True))
        self.addCleanup(lambda: controller.requests.shutdown(wait=True))
        server = Server(self.config, controller=controller)
        ready = threading.Event()
        original_listen = server.listen

        def listen():
            original_listen()
            ready.set()

        server.listen = listen
        thread = threading.Thread(
            target=lambda: server.serve(startup_sync=False)
        )
        thread.start()
        self.assertTrue(ready.wait(10))

        def stop():
            server.stop_event.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        if command is not None:
            patcher = patch("kp_sync.ui.qt.helper_command", lambda: command)
            patcher.start()
            self.addCleanup(patcher.stop)
        return controller

    def request_sync(self):
        return Client(self.config).request("sync", ui="gui", activate=False)

    def test_a_stub_helper_answer_reaches_the_engine(self):
        script = self.root / "answer.py"
        script.write_text(
            "import json, sys\n"
            "request = json.loads(sys.stdin.read())\n"
            "print(json.dumps({c['id']: 'other' "
            "for c in request['conflicts']}))\n"
        )
        self.serve([sys.executable, str(script)])
        reply = self.request_sync()
        self.assertEqual(
            self.answers,
            [dict.fromkeys((c["id"] for c in CONFLICTS), "other")],
        )
        self.assertEqual(reply["action"], "committed")

    def test_progress_stays_zenity_and_shows_with_qt(self):
        script = self.root / "defer.py"
        script.write_text("import sys\nsys.stdin.read()\nprint('null')\n")
        controller = self.serve([sys.executable, str(script)])
        controller.config.ui["progress"] = True
        with (
            patch.dict(os.environ, {"DISPLAY": ":kp-sync-test"}),
            patch("kp_sync.daemon.server.SyncProgress") as progress,
            # No review window, even on a fake display.
            patch("kp_sync.ui.gui._QtReviewMixin.review", return_value=None),
        ):
            # PySide6 is reported present except in the last row; the
            # patch reaches the backend's own check too.
            for gui, spec, shown, window in (
                ("qt", object(), True, "qt"),
                ("kdialog", object(), False, None),
                ("auto", object(), True, "qt"),
                ("auto", None, True, "zenity"),
            ):
                controller.config.ui["gui"] = gui
                with patch(
                    "kp_sync.ui.factory.importlib.util.find_spec",
                    return_value=spec,
                ):
                    controller.sync({"ui": "gui"})
                kwargs = progress.call_args.kwargs
                self.assertIs(kwargs["enabled"], shown)
                if window:
                    self.assertEqual(kwargs["backend"], window)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_the_real_helper_times_out_and_the_daemon_defers(self):
        with helper_environ():
            os.environ["XDG_RUNTIME_DIR"] = str(self.root)
            self.serve()
            self.request_sync()
        self.assertEqual(self.answers, [None])


if __name__ == "__main__":
    unittest.main()
