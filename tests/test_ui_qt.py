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
from kp_sync.ui.base import UIUnavailable
from kp_sync.ui.factory import create_ui
from kp_sync.ui.qt import QtUI, helper_command
from tests.test_gui import (
    CONFLICTS,
    HAVE_QT,
    HELPER,
    SECRET,
    helper_environ,
)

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
        for body in ("sys.exit(3)", "os.abort()", "print('{')"):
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

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_real_helper_through_the_backend(self):
        with helper_environ():
            ui = QtUI(timeout=1)
            self.assertIsNone(ui.review(CONFLICTS))
            self.assertIsNone(ui.password("Password"))
            self.assertIsNone(ui.choose("Which?", ["a", "b"]))
            self.assertIsNone(ui.warn("Careful"))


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
            # No tkinter review: no window, even on a fake display.
            patch("kp_sync.ui.gui._TkReviewMixin.review", return_value=None),
        ):
            for gui, spec, shown in (
                ("qt", "unpatched", True),
                ("kdialog", "unpatched", False),
                # The default, with and without PySide6.
                ("auto", object(), True),
                ("auto", None, True),
            ):
                controller.config.ui["gui"] = gui
                with (
                    contextlib.nullcontext()
                    if spec == "unpatched"
                    else patch(
                        "kp_sync.ui.factory.importlib.util.find_spec",
                        return_value=spec,
                    )
                ):
                    controller.sync({"ui": "gui"})
                self.assertIs(progress.call_args.kwargs["enabled"], shown)

    @unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
    def test_the_real_helper_times_out_and_the_daemon_defers(self):
        with helper_environ():
            os.environ["XDG_RUNTIME_DIR"] = str(self.root)
            self.serve()
            self.request_sync()
        self.assertEqual(self.answers, [None])


if __name__ == "__main__":
    unittest.main()
