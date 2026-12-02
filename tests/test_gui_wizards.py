# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The window's wizards: the commands they run, the windows themselves.

Commands run for real against a synthetic profile where nothing is
changed (refusals, previews); applying is tested with stand-ins.
Windows run offscreen (``tests.test_gui``) and skip without PySide6.
"""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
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
            [sys.executable, "-m", "kp_sync", "--profile", "t", "drive-setup"],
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

    def test_timeouts_and_missing_programs_are_command_errors(self):
        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        for runner in (slow, missing):
            with self.subTest(runner=runner.__name__):
                with self.assertRaises(CommandError):
                    commands.drive_setup(self.config, "/m", "k", runner=runner)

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

        def default_preview(mount, name, rclone):
            self.previews.append((mount, name, rclone))
            return dict(PREVIEW, rclone=rclone)

        def default_apply(mount, name, rclone):
            self.applied.append((mount, name, rclone))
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
        self.assertEqual(self.previews, [("/m", "key-daily", False)])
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
        self.assertEqual(self.applied, [("/m", "key-daily", False)])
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

    def test_a_refused_preview_cannot_be_applied(self):
        def refuse(mount, name, rclone):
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
            apply=lambda mount, name, rclone: Outcome(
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

        def retire(drive, identity, keep):
            self.retired.append((drive, identity, keep))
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
            self.retired, [("key-daily", "SERIAL1:0000-0001", False)]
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
        for dialog in list(window.dialogs):
            dialog.reject()
        self.assertEqual(window.dialogs, [])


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
