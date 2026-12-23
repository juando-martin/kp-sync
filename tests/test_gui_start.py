# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The main window says why it cannot open."""

import contextlib
import io
import os
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import Mock, patch

from kp_sync import cli
from kp_sync.daemon.apps import NotificationError
from kp_sync.gui.start import show_failure
from kp_sync.ui.base import UIUnavailable
from tests.test_gui import HAVE_QT, helper_environment


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ShowFailureTest(unittest.TestCase):
    def show(self, *, found=None, stderr=None, environ=None, notify=None):
        notify = notify or Mock(return_value=True)
        stderr = stderr or io.StringIO()
        display = {"DISPLAY": ":9"} if environ is None else environ
        with (
            patch.dict(os.environ, display, clear=True),
            patch("kp_sync.gui.start.other_ui", return_value=found),
            patch("kp_sync.daemon.apps.notify_user", notify),
            contextlib.redirect_stderr(stderr),
        ):
            show_failure("Some library is missing")
        self.assertIn("cannot open. Some library", stderr.getvalue())
        return notify, stderr.getvalue()

    def test_a_dialog_else_a_notification(self):
        ui = Mock()
        notify, _ = self.show(found=("zenity", ui))
        self.assertIn("Some library", ui.warn.call_args.args[0])
        notify.assert_not_called()
        self.show()[0].assert_called_once()
        ui.warn.side_effect = UIUnavailable("no dialog")
        self.show(found=("zenity", ui))[0].assert_called_once()
        _, text = self.show(notify=Mock(side_effect=NotificationError("no")))
        self.assertIn("ERROR: no", text)

    def test_only_text_in_a_terminal_or_without_a_display(self):
        ui = Mock()
        for options in ({"stderr": Terminal()}, {"environ": {}}):
            with self.subTest(options=options):
                notify, _ = self.show(found=("zenity", ui), **options)
                notify.assert_not_called()
        ui.warn.assert_not_called()

    def test_pyside6_that_cannot_be_loaded(self):
        with (
            patch("importlib.util.find_spec", return_value=object()),
            patch("kp_sync.cli.load_config"),
            patch("kp_sync.cli.ensure_run_dir"),
            patch.dict(sys.modules, {"kp_sync.gui.app": None}),
            patch("kp_sync.gui.start.show_failure") as show,
        ):
            self.assertEqual(cli.main(["gui"]), 1)
            self.assertIn("cannot be loaded", show.call_args.args[0])


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class FatalTest(unittest.TestCase):
    def run_qt(self, body, **environ):
        script = textwrap.dedent("""
            import resource
            import sys
            from unittest.mock import patch
            # The check that explains it makes the real Qt abort. With a
            # limit of 1 the kernel writes no crash report for it.
            resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
            from PySide6.QtCore import qInstallMessageHandler, qWarning
            from kp_sync.gui import start
            from kp_sync.gui.app import application
            shown = lambda text: print("SHOWN", text, flush=True)
            before = lambda kind, context, text: print("BEFORE", text)
            qInstallMessageHandler(before)
            with patch.object(start, "show_failure", shown):
                with start.explained():
                    application()
            """) + textwrap.dedent(body)
        return subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env=helper_environment(**environ),
        )

    def test_a_qt_that_cannot_start_is_explained(self):
        result = self.run_qt("print('after')", QT_QPA_PLATFORM="made-up")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stdout, r"^SHOWN Qt cannot start \(signal 6\)")
        self.assertNotIn("after", result.stdout)
        self.assertIn("no Qt platform plugin", result.stderr)

    def test_one_that_starts_is_left_as_it_was(self):
        result = self.run_qt("qWarning('later'); print('after')")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Qt's messages go again where they went before.
        self.assertEqual(result.stdout, "BEFORE later\nafter\n")
        self.assertNotIn("later", result.stderr)


if __name__ == "__main__":
    unittest.main()
