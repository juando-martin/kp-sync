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
HELPER = [sys.executable, "-P", "-m", "kp_sync", "gui-dialog"]

CONFLICTS = [
    {
        "id": "entry:aa:Password",
        "label": "Mail: personal (aa) in Root/Mail: Password",
        "where": "Mail: personal (aa) in Root/Mail",
        "field": "Password",
        "base": "old-password",
        "hub": "hub-password",
        "other": "other-password",
        "secret": True,
    },
    {
        "id": "entry:aa:URL",
        "label": "Mail: personal (aa) in Root/Mail: URL",
        "where": "Mail: personal (aa) in Root/Mail",
        "field": "URL",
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

    def test_review_rows_keep_the_entry_and_field_when_both_are_text(self):
        row = {"id": "a", "label": "E: f", "where": "E", "field": "f"}
        (kept,) = conflict_rows([row])
        self.assertEqual((kept["where"], kept["field"]), ("E", "f"))
        for bad in ({"where": "E"}, {"where": 1, "field": "f"}, {"field": ""}):
            (dropped,) = conflict_rows([{"id": "a", "label": "E: f", **bad}])
            self.assertNotIn("where", dropped)
            self.assertNotIn("field", dropped)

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


class ReviewWindowTest(QtCase):
    def review(self, **kwargs):
        from kp_sync.gui.review import ReviewDialog

        return self.opened(ReviewDialog(conflict_rows(CONFLICTS), **kwargs))

    def test_protected_values_are_masked_until_shown_and_on_close(self):
        from kp_sync.gui.review import MASK

        window = self.review()
        password = "entry:aa:Password"
        for side in ("base", "hub", "other"):
            self.assertEqual(window.shown_value(password, side), MASK)
        self.assertFalse(window.show_protected.isChecked())
        self.assertIn("example.org", window.shown_value("entry:aa:URL", "hub"))
        window.show_protected.click()
        self.assertEqual(window.shown_value(password, "hub"), "hub-password")
        window.reject()
        self.assertFalse(window.show_protected.isChecked())
        self.assertEqual(window.shown_value(password, "hub"), MASK)

    def test_values_are_plain_text_and_grouped_by_entry(self):
        window = self.review()
        # "&" stays a character, not a keyboard shortcut.
        self.assertEqual(
            window.shown_value("entry:bb:Notes", "hub"),
            "Card ends 1234\nCall the branch",
        )
        self.assertEqual(
            window.shown_value("entry:bb:Notes", "base"), "(empty)"
        )
        groups = [
            window.tree.topLevelItem(index).text(0)
            for index in range(window.tree.topLevelItemCount())
        ]
        # The merge's entry and field, even with ": " in a title; a
        # conflict with only a label is split at its first ": ".
        self.assertEqual(
            groups,
            ["Mail: personal (aa) in Root/Mail", "entry Bank & cards"],
        )
        self.assertEqual(window.items["entry:aa:URL"].text(0), "URL")
        self.assertEqual(window.items["entry:bb:Notes"].text(0), "Notes")

    def test_choices_default_to_hub_and_follow_clicks(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        window = self.review()
        self.assertEqual(window.choices(), dict.fromkeys(window.radios, "hub"))
        QTest.mouseClick(
            window.radios["entry:aa:URL"]["other"], Qt.MouseButton.LeftButton
        )
        window.radios["entry:bb:Notes"]["base"].setChecked(True)
        QTest.mouseClick(window.apply_button, Qt.MouseButton.LeftButton)
        self.assertEqual(
            window.answer,
            {
                "entry:aa:Password": "hub",
                "entry:aa:URL": "other",
                "entry:bb:Notes": "base",
            },
        )

    def test_one_side_for_every_row(self):
        window = self.review()
        for side in ("other", "base", "hub"):
            window.keep_all[side].click()
            self.assertEqual(
                window.choices(), dict.fromkeys(window.radios, side)
            )
        window.keep_all["other"].click()
        window.apply_button.click()
        self.assertEqual(window.answer, dict.fromkeys(window.radios, "other"))

    def test_keyboard_moves_a_choice(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        window = self.review()
        radio = window.radios["entry:aa:URL"]["hub"]
        radio.setFocus()
        QTest.keyClick(radio, Qt.Key.Key_Right)
        self.assertEqual(window.choices()["entry:aa:URL"], "other")

    def test_close_escape_defer_and_enter_never_apply(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        for how in ("close", "escape", "defer", "enter"):
            with self.subTest(how=how):
                window = self.review()
                window.keep_all["other"].click()
                if how == "close":
                    window.close()
                elif how == "escape":
                    QTest.keyClick(window, Qt.Key.Key_Escape)
                elif how == "defer":
                    window.defer_button.click()
                else:
                    window.apply_button.clearFocus()
                    window.tree.setFocus()
                    QTest.keyClick(window, Qt.Key.Key_Return)
                    self.settle(window)
                    self.assertTrue(window.isVisible())
                    window.close()
                self.settle(window)
                self.assertFalse(window.isVisible())
                self.assertIsNone(window.answer)

    def test_timeout_defers(self):
        from kp_sync.gui.review import ReviewDialog

        window = ReviewDialog(conflict_rows(CONFLICTS), timeout=0.05)
        self.addCleanup(window.deleteLater)
        window.keep_all["other"].click()
        window.open()
        deadline = time.monotonic() + 5
        while window.isVisible():
            self.assertLess(time.monotonic(), deadline)
            self.settle(window, 0.02)
        self.assertIsNone(window.answer)

    def test_render_for_the_owner(self):
        """Save screenshots when KP_SYNC_GUI_SHOTS names a directory."""
        target = os.environ.get("KP_SYNC_GUI_SHOTS")
        if not target:
            self.skipTest("KP_SYNC_GUI_SHOTS not set")
        from kp_sync.gui.dialog import build_window
        from kp_sync.gui.style import apply_style

        apply_style(self.app, "light")
        self.addCleanup(self.app.setStyle, "Fusion")
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        window = self.review()
        window.grab().save(str(directory / "review-masked.png"))
        window.show_protected.click()
        window.radios["entry:aa:URL"]["other"].setChecked(True)
        window.grab().save(str(directory / "review-shown.png"))
        window.reject()
        for request in (
            {
                "operation": "confirm",
                "prompt": "pass.kdbx changed in the cloud and on this "
                "laptop: merge now?",
            },
            {
                "operation": "choose",
                "prompt": "Two files named pass.kdbx are in the cloud. "
                "Which one is the database?",
                "options": ["pass.kdbx (id 1a2b)", "pass.kdbx (id 3c4d)"],
            },
            {
                "operation": "password",
                "prompt": "Password for pass.kdbx (profile example)",
            },
            {
                "operation": "warn",
                "prompt": "The cloud copy could not be reached; KeePassXC "
                "opens the copy on this machine.",
            },
            {"operation": "file_path", "prompt": "Choose the key file"},
            {
                "operation": "progress",
                "prompt": "Synchronizing KeePass copies\nHiding this "
                "window will not stop Synchronization\nProfile: example | "
                "Database: /run/user/1000/example/pass.kdbx",
            },
        ):
            window = build_window(parse_request(json.dumps(request)))
            if request["operation"] == "file_path":
                folder = tempfile.TemporaryDirectory()
                self.addCleanup(folder.cleanup)
                for name in ("pass.keyx", "notes.txt"):
                    (Path(folder.name) / name).write_text("example")
                window.setDirectory(folder.name)
            self.opened(window)
            window.grab().save(
                str(directory / f"dialog-{request['operation']}.png")
            )
            window.reject()


class FormsTest(QtCase):
    def window(self, request):
        from kp_sync.gui.dialog import build_window

        return self.opened(build_window(parse_request(json.dumps(request))))

    def buttons(self, window):
        from PySide6.QtWidgets import QDialogButtonBox

        box = window.findChild(QDialogButtonBox)
        return {button.text(): button for button in box.buttons()}

    def test_progress_hide_or_close_only_closes_the_window(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QProgressBar

        request = {"operation": "progress", "prompt": "Synchronizing"}
        window = self.window(request)
        bar = window.findChild(QProgressBar)
        # Busy, not a percentage: the daemon knows no progress.
        self.assertEqual((bar.minimum(), bar.maximum()), (0, 0))
        hide = self.buttons(window)["Hide"]
        self.assertFalse(hide.isDefault())
        self.assertFalse(window.timer.isActive())
        hide.click()
        self.assertFalse(window.isVisible())
        self.assertIsNone(window.answer)
        window = self.window(request)
        QTest.keyClick(window, Qt.Key.Key_Escape)
        self.assertFalse(window.isVisible())
        self.assertIsNone(window.answer)

    def test_progress_closes_when_its_starter_is_gone(self):
        request = {
            "operation": "progress",
            "prompt": "Synchronizing",
            "parent": os.getppid(),
        }
        window = self.window(request)
        self.assertEqual(window.parent_pid, os.getppid())
        window.check_parent()
        self.assertTrue(window.isVisible())
        with patch(
            "kp_sync.gui.dialog.os.getppid",
            return_value=window.parent_pid + 1,
        ):
            window.check_parent()
        self.assertFalse(window.isVisible())
        self.assertFalse(window.watch.isActive())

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
            {"operation": "review", "conflicts": CONFLICTS},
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
