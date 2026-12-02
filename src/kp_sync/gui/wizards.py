# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Guided setup windows: a new key drive, retiring a drive.

Each wizard shows what kp-sync's own command will do (its ``--json``
preview) before running it, then runs it (:mod:`kp_sync.gui.commands`)
and shows what it printed. Slow steps run in a thread; while a change
is being applied the window cannot be closed, so its result is always
shown. Text from commands, drives and configuration is shown as plain
text.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

from kp_sync.gui.commands import CommandError


def tr(text: str) -> str:
    return QCoreApplication.translate("Wizards", text)


class Task(QObject):
    """Runs one function in a thread; ``done(result, error)``."""

    done = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.running = False

    def start(self, function) -> None:
        self.running = True

        def work():
            result = error = None
            try:
                result = function()
            except CommandError as exc:
                error = str(exc)
            except Exception as exc:  # shown, never fatal to the window
                error = f"{type(exc).__name__}: {exc}"
            self.running = False
            self.done.emit(result, error)

        threading.Thread(target=work, daemon=True).start()


def _text(read_only: bool = True) -> QPlainTextEdit:
    # Plain text: command output and names are never markup.
    view = QPlainTextEdit()
    view.setReadOnly(read_only)
    view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    return view


def _label(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def preview_text(preview: dict) -> str:
    """The drive-setup preview as the dry run prints it."""
    lines = [str(line) for line in preview.get("lines") or ()]
    if preview.get("rclone"):
        lines.append(
            "Drives tagged rclone also need udevmon's rclone-config "
            "drop-in (contrib/rclone-config in udevmon)."
        )
    if preview.get("udevmon"):
        lines += ["", "udevmon will change:", str(preview["udevmon"])]
    elif not preview.get("steps"):
        lines += ["", "udevmon's configuration is already complete."]
    return "\n".join(lines)


def retire_text(preview: dict) -> str:
    """The drive-retire preview as text."""
    lines = [f"Drive identity: {preview.get('identity', '?')}"]
    record = preview.get("record")
    lines.append(
        "The history records a copy on it."
        if record
        else "The history records no copy on it."
    )
    if preview.get("marker"):
        lines.append("It is already decommissioned in the history.")
    for name, outcome in sorted((preview.get("shared_stores") or {}).items()):
        lines.append(f"Shared store {name}: {outcome}")
    lines += [str(line) for line in preview.get("device_lines") or ()]
    if preview.get("first_drive_marker"):
        lines.append(
            "This is the first drive marker: the shared history moves to "
            "schema 3, which kp-sync before 0.5.0 cannot read. Upgrade "
            "every machine that shares this history first."
        )
    for reason in preview.get("blockers") or ():
        lines.append(f"Blocked: {reason}.")
    return "\n".join(lines)


class ChooseDrivePage(QWizardPage):
    def __init__(self, list_drives):
        super().__init__()
        self.setTitle(tr("Insert the key drive"))
        self.setSubTitle(
            tr(
                "Plug in the drive and wait until it is mounted, then pick "
                "it. Only writable removable drives are listed."
            )
        )
        self._list_drives = list_drives
        layout = QVBoxLayout(self)
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Drives"))
        self.list.itemSelectionChanged.connect(self.completeChanged)
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.problem = _label("")
        row.addWidget(self.problem, 1)
        self.refresh = QPushButton(tr("Look again"))
        self.refresh.clicked.connect(self.fill)
        row.addWidget(self.refresh)
        layout.addLayout(row)
        self.task = Task(self)
        self.task.done.connect(self.filled)

    def initializePage(self):
        self.fill()

    def fill(self):
        self.refresh.setEnabled(False)
        self.problem.setText(tr("Looking for drives..."))
        self.task.start(self._list_drives)

    def filled(self, drives, error):
        self.refresh.setEnabled(True)
        self.list.clear()
        for drive in drives or ():
            item = QListWidgetItem(
                f"{drive['mountpoint']}  ({drive['identity']})"
            )
            item.setData(Qt.ItemDataRole.UserRole, drive)
            self.list.addItem(item)
        if error:
            self.problem.setText(error)
        elif not drives:
            self.problem.setText(tr("No writable removable drive is mounted."))
        else:
            self.problem.setText("")
        self.completeChanged.emit()

    def selected(self) -> dict | None:
        items = self.list.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else None

    def isComplete(self):
        return self.selected() is not None

    def validatePage(self):
        # QWizard.next() ignores isComplete; a page that is not
        # complete never lets the wizard go on, by any route.
        return self.isComplete()


class NamePage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle(tr("Name the drive"))
        self.setSubTitle(
            tr(
                "udevmon knows each key drive by a name, such as key-daily. "
                "It appears in udevmon's configuration and in kp-sync's "
                "messages."
            )
        )
        layout = QVBoxLayout(self)
        self.name = QLineEdit()
        self.name.setPlaceholderText("key-daily")
        self.name.setAccessibleName(tr("Drive name"))
        self.name.textChanged.connect(self.completeChanged)
        layout.addWidget(self.name)
        self.rclone = QCheckBox(
            tr("The drive also carries rclone credentials")
        )
        layout.addWidget(self.rclone)
        layout.addStretch(1)

    def isComplete(self):
        return bool(self.name.text().strip())

    def validatePage(self):
        # QWizard.next() ignores isComplete; a page that is not
        # complete never lets the wizard go on, by any route.
        return self.isComplete()


class PreviewPage(QWizardPage):
    def __init__(self, preview):
        super().__init__()
        self.setTitle(tr("What will be done"))
        self.setSubTitle(
            tr(
                "Nothing has changed yet. Set up registers the drive with "
                "udevmon as shown and fills it; it is then synchronized "
                "whenever it is plugged in."
            )
        )
        self.setCommitPage(True)
        self.setButtonText(QWizard.WizardButton.CommitButton, tr("Set up"))
        self._preview = preview
        layout = QVBoxLayout(self)
        self.view = _text()
        self.view.setAccessibleName(tr("Preview"))
        layout.addWidget(self.view)
        self.ok = False
        self.task = Task(self)
        self.task.done.connect(self.shown)

    def initializePage(self):
        self.ok = False
        self.view.setPlainText(tr("Asking drive-setup for its plan..."))
        wizard = self.wizard()
        drive = wizard.choose.selected()
        name = wizard.naming.name.text().strip()
        rclone = wizard.naming.rclone.isChecked()
        self.task.start(
            lambda: self._preview(drive["mountpoint"], name, rclone)
        )
        self.completeChanged.emit()

    def shown(self, preview, error):
        if error:
            self.view.setPlainText(tr("It cannot be set up:") + "\n" + error)
        else:
            self.ok = True
            self.view.setPlainText(preview_text(preview))
        self.completeChanged.emit()

    def isComplete(self):
        return self.ok and not self.task.running

    def validatePage(self):
        # QWizard.next() ignores isComplete; a page that is not
        # complete never lets the wizard go on, by any route.
        return self.isComplete()


class ApplyPage(QWizardPage):
    def __init__(self, apply):
        super().__init__()
        self.setTitle(tr("Setting up the drive"))
        self._apply = apply
        layout = QVBoxLayout(self)
        self.view = _text()
        self.view.setAccessibleName(tr("Output"))
        layout.addWidget(self.view)
        self.finished = False
        self.succeeded = False
        self.started = False
        self.task = Task(self)
        self.task.done.connect(self.applied)

    def initializePage(self):
        # Applied at most once per wizard, whatever route led here.
        if self.started:
            return
        self.started = True
        self.finished = self.succeeded = False
        self.setSubTitle(tr("Running drive-setup; this can take a minute."))
        self.view.setPlainText("")
        wizard = self.wizard()
        wizard.busy(True)
        drive = wizard.choose.selected()
        name = wizard.naming.name.text().strip()
        rclone = wizard.naming.rclone.isChecked()
        self.task.start(lambda: self._apply(drive["mountpoint"], name, rclone))

    def applied(self, outcome, error):
        self.finished = True
        self.succeeded = error is None and outcome is not None and outcome.ok
        if error:
            text = error
        else:
            text = outcome.output or ""
        self.view.setPlainText(text)
        self.setSubTitle(
            tr("The drive is set up.")
            if self.succeeded
            else tr("drive-setup did not finish; see what it said.")
        )
        self.wizard().busy(False)
        self.completeChanged.emit()

    def isComplete(self):
        return self.finished


class DriveWizard(QWizard):
    """New key drive: pick, name, preview, set up.

    Args:
        list_drives: Returns the mounted removable drives.
        preview: ``(mountpoint, name, rclone)`` -> the drive-setup
            preview mapping (raises ``CommandError`` when refused).
        apply: ``(mountpoint, name, rclone)`` -> ``Outcome``.
    """

    def __init__(self, list_drives, preview, apply, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("New key drive"))
        self.setWizardStyle(QWizard.WizardStyle.ClassicStyle)
        self.choose = ChooseDrivePage(list_drives)
        self.naming = NamePage()
        self.preview_page = PreviewPage(preview)
        self.apply_page = ApplyPage(apply)
        for page in (
            self.choose,
            self.naming,
            self.preview_page,
            self.apply_page,
        ):
            self.addPage(page)
        self._busy = False
        self.resize(640, 480)

    def back(self):
        # Once set up, nothing goes back to set it up again (QWizard's
        # own back() ignores the commit page).
        if self.currentPage() is self.apply_page:
            return
        super().back()

    def busy(self, busy: bool) -> None:
        self._busy = busy
        self.button(QWizard.WizardButton.CancelButton).setEnabled(not busy)

    def reject(self):
        # While a change is applied its result must be seen.
        if self._busy:
            return
        super().reject()


class RetireDialog(QDialog):
    """Decommission a drive: preview, confirm, apply.

    Args:
        drive: The drive as drive-retire takes it (``SERIAL:FS_UUID``).
        preview: ``(drive, keep_device)`` -> the drive-retire preview.
        retire: ``(drive, identity, keep_device)`` -> ``Outcome``.
    """

    def __init__(self, drive: str, preview, retire, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Retire a key drive"))
        self.drive = drive
        self._preview = preview
        self._retire = retire
        self.identity: str | None = None
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Decommissioning records in the shared history that "
                    "this drive is no longer used: no machine syncs with it "
                    "again, and udevmon stops reacting to it. The preview "
                    "reads the shared history (the cloud too)."
                )
            )
        )
        self.keep = QCheckBox(
            tr("Keep the drive in udevmon, set to be ignored")
        )
        self.keep.toggled.connect(self.ask)
        layout.addWidget(self.keep)
        self.view = _text()
        self.view.setAccessibleName(tr("Preview"))
        layout.addWidget(self.view)
        self.buttons = QDialogButtonBox()
        self.apply = self.buttons.addButton(
            tr("Decommission"), QDialogButtonBox.ButtonRole.DestructiveRole
        )
        self.apply.setAutoDefault(False)
        self.apply.setEnabled(False)
        self.apply.clicked.connect(self.confirm_and_apply)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.task = Task(self)
        self.task.done.connect(self.previewed)
        self.apply_task = Task(self)
        self.apply_task.done.connect(self.applied)
        self.resize(640, 460)

    def ask(self) -> None:
        self.identity = None
        self.apply.setEnabled(False)
        self.keep.setEnabled(False)
        self.view.setPlainText(tr("Asking drive-retire for its preview..."))
        keep = self.keep.isChecked()
        self.task.start(lambda: self._preview(self.drive, keep))

    def previewed(self, preview, error):
        self.keep.setEnabled(True)
        if error:
            self.view.setPlainText(tr("No preview:") + "\n" + error)
            return
        self.view.setPlainText(retire_text(preview))
        if not preview.get("blockers") and preview.get("identity"):
            self.identity = str(preview["identity"])
            self.apply.setEnabled(True)

    def confirm(self) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Retire a key drive"),
            tr(
                "Decommission the drive {identity}? Machines stop syncing "
                "with it; set it up again to use it later."
            ).format(identity=self.identity),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_and_apply(self) -> None:
        if self.identity is None or not self.confirm():
            return
        identity, keep = self.identity, self.keep.isChecked()
        self.applying = True
        for widget in (self.apply, self.keep, self.close_button):
            widget.setEnabled(False)
        self.view.setPlainText(tr("Decommissioning..."))
        self.apply_task.start(lambda: self._retire(self.drive, identity, keep))

    def applied(self, outcome, error):
        self.applying = False
        self.close_button.setEnabled(True)
        self.identity = None
        self.view.setPlainText(
            error if error else (outcome.output or tr("Done."))
        )

    def reject(self):
        if self.applying:
            return
        super().reject()


class Wizards:
    """The window's wizards for one profile, running its commands."""

    def __init__(self, config, run_directory=None):
        self.config = config
        self.run_directory = run_directory

    def read_sessions(self) -> dict:
        from kp_sync.gui import commands

        return commands.sessions(self.config, self.run_directory)

    def start_session(self, name: str):
        from kp_sync.gui import commands

        return commands.start_session(self.config, name)

    def stop_session(self, name: str):
        from kp_sync.gui import commands

        return commands.stop_session(self.config, name)

    def drive_wizard(self, parent=None) -> DriveWizard:
        from kp_sync.gui import commands

        config = self.config
        return DriveWizard(
            commands.removable_drives,
            lambda mount, name, rclone: commands.drive_setup_preview(
                config, mount, name, rclone=rclone
            ),
            lambda mount, name, rclone: commands.drive_setup(
                config, mount, name, rclone=rclone
            ),
            parent,
        )

    def retire_dialog(self, drive: str, parent=None) -> RetireDialog:
        from kp_sync.gui import commands

        config = self.config
        return RetireDialog(
            drive,
            lambda drive, keep: commands.retire_preview(
                config, drive, keep_device=keep
            ),
            lambda drive, identity, keep: commands.retire(
                config, drive, identity, keep_device=keep
            ),
            parent,
        )


class AnotherMachineDialog(QDialog):
    """The steps to set up another machine; read and copy only."""

    def __init__(self, profile: str | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Set up another machine"))
        layout = QVBoxLayout(self)
        self.view = _text()
        self.view.setAccessibleName(tr("Steps"))
        from kp_sync.gui.model import another_machine_text, guide_url

        self.view.setPlainText(another_machine_text(profile, guide_url()))
        layout.addWidget(self.view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.copy = buttons.addButton(
            tr("Copy"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.copy.clicked.connect(self.copy_text)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(640, 420)

    def copy_text(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self.view.toPlainText())
