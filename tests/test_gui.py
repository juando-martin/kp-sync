# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Qt dialogs, the review window and the gui-dialog helper.

Qt runs offscreen only: this module sets ``QT_QPA_PLATFORM`` before any
window exists and removes the display variables from every helper it
starts. Values are made up; no database is opened.
"""

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import kp_sync  # noqa: E402
from kp_sync.gui.protocol import (  # noqa: E402
    RequestError,
    check_review_answer,
    conflict_rows,
    parse_request,
)

HAVE_QT = importlib.util.find_spec("PySide6") is not None
SOURCE = str(Path(kp_sync.__file__).resolve().parents[1])
SECRET = "s3cret-Value-Only-On-Pipes"
HELPER = [sys.executable, "-m", "kp_sync", "gui-dialog"]

CONFLICTS = [
    {
        "id": "entry:aa:Password",
        "label": "entry Mail account: Password",
        "base": "old-password",
        "hub": "hub-password",
        "other": "other-password",
        "secret": True,
    },
    {
        "id": "entry:aa:URL",
        "label": "entry Mail account: URL",
        "base": "https://mail.example.org",
        "hub": "https://mail.example.org/login",
        "other": "https://webmail.example.org",
        "secret": False,
    },
    {
        "id": "entry:bb:Notes",
        "label": "entry Bank & cards: Notes",
        "base": "",
        "hub": "Card ends 1234\nCall the branch",
        "other": "Card ends 9876",
        "secret": False,
        "extra": "ignored",
    },
]


def helper_environment(**extra):
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DISPLAY", "WAYLAND_DISPLAY"}
    }
    environment["QT_QPA_PLATFORM"] = "offscreen"
    environment["PYTHONPATH"] = SOURCE
    environment.update(extra)
    return environment


@contextlib.contextmanager
def helper_environ():
    """Run helpers offscreen, never on the real display."""
    with patch.dict(os.environ, helper_environment(), clear=True):
        yield


def run_helper(request, *, timeout=30):
    return subprocess.run(
        HELPER,
        input=request if isinstance(request, str) else json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=helper_environment(),
        check=False,
    )


class ProtocolTest(unittest.TestCase):
    def test_review_rows_keep_only_known_fields_as_text(self):
        rows = conflict_rows(
            [{"id": "a", "label": "x", "base": None, "hub": 3, "other": "o"}]
        )
        self.assertEqual(
            rows,
            [
                {
                    "id": "a",
                    "label": "x",
                    "secret": False,
                    "base": "",
                    "hub": "3",
                    "other": "o",
                }
            ],
        )

    def test_malformed_requests_are_refused(self):
        for text in (
            "not json",
            "[]",
            '{"operation": "format-disk"}',
            '{"operation": "confirm"}',
            '{"operation": "confirm", "prompt": "x", "default": "yes"}',
            '{"operation": "choose", "prompt": "x", "options": []}',
            '{"operation": "choose", "prompt": "x", "options": [1]}',
            '{"operation": "warn", "prompt": "x", "timeout": 0}',
            '{"operation": "warn", "prompt": "x", "timeout": true}',
            '{"operation": "review", "conflicts": []}',
            '{"operation": "review", "conflicts": [{"id": ""}]}',
            '{"operation": "review", "conflicts": [{"id": "a"}, {"id": "a"}]}',
            '{"operation": "review", "conflicts": [{"id": "a", '
            '"secret": "no"}]}',
        ):
            with self.subTest(text=text):
                with self.assertRaises(RequestError):
                    parse_request(text)
        with self.assertRaises(RequestError):
            parse_request(" " * (1024 * 1024 + 1))

    def test_review_answer_must_name_each_conflict_with_a_side(self):
        rows = conflict_rows(CONFLICTS)
        ids = [row["id"] for row in rows]
        good = dict.fromkeys(ids, "other")
        self.assertEqual(check_review_answer(rows, good), good)
        self.assertIsNone(check_review_answer(rows, None))
        for answer in (
            {ids[0]: "hub"},
            {**good, "entry:zz:Title": "hub"},
            {**good, ids[1]: "theirs"},
            {**good, ids[1]: None},
            ["hub"],
            "hub",
        ):
            with self.subTest(answer=answer):
                with self.assertRaises(RequestError):
                    check_review_answer(rows, answer)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class QtCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["kp-sync-test"])

    def settle(self, window, seconds=0.05):
        from PySide6.QtCore import QCoreApplication

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.005)

    def opened(self, window):
        window.open()
        self.addCleanup(window.deleteLater)
        self.settle(window)
        self.assertTrue(window.isVisible())
        return window


class FormsTest(QtCase):
    def window(self, request):
        from kp_sync.gui.dialog import build_window

        return self.opened(build_window(parse_request(json.dumps(request))))

    def buttons(self, window):
        from PySide6.QtWidgets import QDialogButtonBox

        box = window.findChild(QDialogButtonBox)
        return {button.text(): button for button in box.buttons()}

    def test_confirm_answers_yes_no_and_defers_otherwise(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        request = {"operation": "confirm", "prompt": "Merge <b>now</b>?"}
        for button, expected in (("Yes", True), ("No", False)):
            window = self.window(request)
            self.buttons(window)[button].click()
            self.assertIs(window.answer, expected)
        window = self.window(request)
        QTest.keyClick(window, Qt.Key.Key_Escape)
        self.assertIsNone(window.answer)
        window = self.window(request)
        window.close()
        self.assertIsNone(window.answer)

    def test_prompt_is_plain_text(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel

        window = self.window(
            {"operation": "confirm", "prompt": "<a href='x'>link</a>"}
        )
        label = window.findChild(QLabel)
        self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(label.text(), "<a href='x'>link</a>")
        window.reject()

    def test_choose_and_password_and_their_cancel(self):
        window = self.window(
            {"operation": "choose", "prompt": "Which?", "options": ["a", "b"]}
        )
        window.list.setCurrentRow(1)
        window.pick()
        self.assertEqual(window.answer, "b")
        window = self.window(
            {"operation": "choose", "prompt": "Which?", "options": ["a", "b"]}
        )
        window.reject()
        self.assertIsNone(window.answer)
        window = self.window({"operation": "password", "prompt": "Password"})
        from PySide6.QtWidgets import QLineEdit

        self.assertEqual(window.field.echoMode(), QLineEdit.EchoMode.Password)
        window.field.setText(SECRET)
        from PySide6.QtWidgets import QDialogButtonBox

        box = window.findChild(QDialogButtonBox)
        box.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertEqual(window.answer, SECRET)
        self.assertEqual(window.field.text(), "")
        window = self.window({"operation": "password", "prompt": "Password"})
        window.field.setText(SECRET)
        window.close()
        self.assertIsNone(window.answer)

    def test_every_form_defers_on_its_timeout(self):
        for request in (
            {"operation": "confirm", "prompt": "x", "default": True},
            {"operation": "choose", "prompt": "x", "options": ["a"]},
            {"operation": "password", "prompt": "x"},
            {"operation": "warn", "prompt": "x"},
            {"operation": "file_path", "prompt": "x"},
        ):
            with self.subTest(operation=request["operation"]):
                from kp_sync.gui.dialog import build_window

                window = build_window(
                    parse_request(json.dumps({**request, "timeout": 0.05}))
                )
                self.addCleanup(window.deleteLater)
                window.open()
                deadline = time.monotonic() + 5
                while window.isVisible():
                    self.assertLess(time.monotonic(), deadline)
                    self.settle(window, 0.02)
                self.assertIsNone(window.answer)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class HelperProcessTest(unittest.TestCase):
    def test_real_helper_defers_on_timeout(self):
        for request in (
            {"operation": "confirm", "prompt": "Merge?", "default": True},
        ):
            with self.subTest(operation=request["operation"]):
                result = run_helper({**request, "timeout": 0.5})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), None)
                self.assertNotIn(SECRET, result.stderr)

    def test_real_helper_refuses_bad_requests_without_echoing_them(self):
        result = run_helper(
            '{"operation": "review", "conflicts": "%s"}' % SECRET
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(SECRET, result.stderr)
        result = subprocess.run(
            [*HELPER, "extra"],
            input="{}",
            capture_output=True,
            text=True,
            timeout=30,
            env=helper_environment(),
            check=False,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
