# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Accessibility of the GUI (GUI-PLAN G6.3).

Every control that takes keyboard focus has a name for screen readers,
and Tab reaches every enabled one, on every page and in every dialog.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_gui import HAVE_QT, QtCase

if HAVE_QT:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QAccessible
    from PySide6.QtWidgets import (
        QAbstractButton,
        QAbstractItemView,
        QAbstractSpinBox,
        QComboBox,
        QLineEdit,
        QPlainTextEdit,
        QTextEdit,
        QWidget,
    )

    CONTROLS = (
        QAbstractButton,
        QAbstractItemView,
        QAbstractSpinBox,
        QComboBox,
        QLineEdit,
        QPlainTextEdit,
        QTextEdit,
    )


def accessible_name(widget) -> str:
    """The name a screen reader announces (own, label or text)."""
    interface = QAccessible.queryAccessibleInterface(widget)
    return interface.text(QAccessible.Text.Name) if interface else ""


def internal(widget) -> bool:
    """Qt's own parts of a named control: a spin box's line edit, a
    combo box's popup list."""
    parent = widget.parent()
    while parent is not None:
        if isinstance(parent, (QAbstractSpinBox, QComboBox)):
            return True
        parent = parent.parent()
    return widget.objectName().startswith("qt_")


def controls(root):
    return [
        widget
        for widget in [root, *root.findChildren(QWidget)]
        if isinstance(widget, CONTROLS)
        and widget.focusPolicy() & Qt.FocusPolicy.TabFocus
        and not internal(widget)
    ]


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class AccessibilityTest(QtCase):
    def check(self, root, title):
        unnamed = [
            f"{type(widget).__name__} {widget.objectName()!r}"
            for widget in controls(root)
            if not accessible_name(widget).strip()
        ]
        self.assertEqual(unnamed, [], f"unnamed controls in {title}")

    def focus_chain(self, root):
        """The widgets Tab visits from ``root``, once round."""
        seen = []
        start = root.nextInFocusChain()
        widget = start
        while True:
            seen.append(widget)
            widget = widget.nextInFocusChain()
            if widget is start or len(seen) > 2000:
                return seen

    def reachable(self, root, title, widgets=None):
        """Every shown, enabled control is in the Tab chain."""
        chain = set(map(id, self.focus_chain(root)))
        missed = [
            f"{type(widget).__name__} {accessible_name(widget)!r}"
            for widget in (widgets or controls(root))
            if widget.isVisibleTo(root)
            and widget.isEnabled()
            and id(widget) not in chain
        ]
        self.assertEqual(missed, [], f"Tab cannot reach these in {title}")

    def test_every_page_of_the_main_window(self):
        from tests.test_gui_app import WindowTest

        helper = WindowTest("test_pages_show_the_snapshot")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        window = helper.window()
        self.check(window, "the main window")
        for index, page in enumerate(window.pages):
            with self.subTest(page=type(page).__name__):
                window.categories.setCurrentRow(index)
                self.settle(window)
                self.assertTrue(page.isVisible())
                self.check(page, type(page).__name__)
                self.reachable(window, type(page).__name__, controls(page))

    def test_toolbar_actions_are_in_the_menu_bar(self):
        from tests.test_gui_app import WindowTest

        helper = WindowTest("test_pages_show_the_snapshot")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        window = helper.window()
        menus = [
            action
            for menu in window.menuBar().findChildren(
                type(window.profile_menu)
            )
            for action in menu.actions()
        ]
        for action in window.toolbar.actions():
            with self.subTest(action=action.text()):
                self.assertIn(action, menus)
        # Every menu opens with Alt and its letter.
        for action in window.menuBar().actions():
            self.assertIn("&", action.text())

    def test_every_dialog_and_wizard(self):
        from kp_sync.gui import wizards
        from kp_sync.gui.review import ReviewDialog
        from tests.test_gui import CONFLICTS, conflict_rows

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)

        def none(*args, **kwargs):
            return None

        dialogs = {
            "drive wizard": lambda: wizards.DriveWizard(
                lambda: [{"identity": "S1:0000-0001", "mountpoint": "/m"}],
                none,
                none,
            ),
            "retire drive": lambda: wizards.RetireDialog(
                "key-daily", none, none
            ),
            "retire copy": lambda: wizards.RetireCopyDialog(
                "hub:beta", none, none
            ),
            "retire sessions": lambda: wizards.RetireSessionsDialog(
                none, none
            ),
            "session self-test": lambda: wizards.SessionSelfTestDialog(none),
            "doctor fix": lambda: wizards.DoctorFixDialog(
                {"name": "unit:socket", "message": "missing"},
                "kp-sync service install daemon",
                none,
            ),
            "restore": lambda: wizards.RestoreDialog("a" * 64, "v", none),
            "maintenance": lambda: wizards.MaintenanceApplyDialog(
                "Clean up", "cloud", none
            ),
            "upgrade": lambda: wizards.UpgradeDialog("9.9.9", none, none),
            "sync with details": lambda: wizards.DebugSyncDialog(none),
            "settings record": lambda: wizards.SettingsRecordDialog(
                "Edit endpoint",
                {"name": "cloud", "type": "rclone", "remote": "D:kp"},
                none,
                name="cloud",
            ),
            "new database": lambda: wizards.NewDatabaseWizard(
                lambda profile: False, none, none, lambda path: False, none
            ),
            "add session": lambda: wizards.AddSessionDialog(
                {"mode": "ro", "mount_dir": "~/kp", "enabled": True},
                none,
                none,
                none,
                none,
            ),
            "edit session": lambda: wizards.AddSessionDialog(
                {"mode": "ro", "mount_dir": "~/kp", "enabled": True},
                none,
                none,
                none,
                none,
                initial={"target": "lab"},
                name="lab",
            ),
            "another machine": lambda: wizards.AnotherMachineDialog("t"),
            "join database": lambda: wizards.JoinDatabaseDialog(none, none),
            "new database password": lambda: wizards.NewPasswordDialog(),
            "relay settings": lambda: wizards.RelayDialog(
                "office", {"host": "h"}, "/vault/pass.kdbx", none
            ),
            "relay user": lambda: wizards.RelayUserDialog(lambda: "x" * 20),
            "relay users": lambda: wizards.RelayUsersDialog(
                "/u", lambda: [], none, none, lambda: "x"
            ),
            "relay certificate": lambda: wizards.RelayCertificateDialog(
                "office", "h", lambda: False, none, none
            ),
            "review": lambda: ReviewDialog(conflict_rows(CONFLICTS)),
        }
        for title, make in dialogs.items():
            with self.subTest(dialog=title):
                with patch.object(wizards.Task, "start"):
                    dialog = make()
                self.addCleanup(dialog.deleteLater)
                dialog.show()
                self.settle(dialog)
                self.check(dialog, title)
                self.reachable(dialog, title)
                for page_id in getattr(dialog, "pageIds", lambda: [])():
                    page = dialog.page(page_id)
                    self.check(page, f"{title}: {type(page).__name__}")
                dialog.close()


if __name__ == "__main__":
    unittest.main()
