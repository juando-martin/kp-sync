# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The window's wizards and dialogs that change something.

A new key drive and retiring one, a new or joined database, SSH
sessions, doctor fixes, restores, maintenance, upgrades and settings
records. Each shows what kp-sync's own command will do (its ``--json``
preview, or its ``--dry-run``) before running it, then runs it
(:mod:`kp_sync.gui.commands`) and shows what it printed; only **Create
it here...** works in process (``create_database_here``). Slow steps
run in a thread; while a change is being applied the window cannot be
closed, so its result is always shown. Text from commands, drives and
configuration is shown as plain text.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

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
    QWidget,
    QWizard,
    QWizardPage,
)

from kp_sync.gui.commands import CommandError
from kp_sync.gui.relay_setup import RelaySetupError
from kp_sync.gui.session_setup import SessionSetupError


def tr(text: str) -> str:
    return QCoreApplication.translate("Wizards", text)


class Task(QObject):
    """Runs one function in a thread; ``done(result, error)``.

    ``running`` is cleared on the GUI thread just before ``done`` is
    delivered there, so nothing sees it cleared while the result is
    still on its way (a new start, or a test waiting on it). Started
    again while running, only the last function's result is delivered:
    the earlier one answers a question no longer asked.
    """

    done = Signal(object, object)
    _finished = Signal(object, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.running = False
        self._current = None
        # Emitted by the worker thread: queued to this object's thread.
        self._finished.connect(self._finish)

    def _finish(self, started, result, error) -> None:
        if started is not self._current:
            return
        self.running = False
        self.done.emit(result, error)

    def start(self, function) -> None:
        self.running = True
        started = self._current = object()

        def work():
            result = error = None
            try:
                result = function()
            except (CommandError, SessionSetupError, RelaySetupError) as exc:
                error = str(exc)
            except Exception as exc:  # shown, never fatal to the window
                error = f"{type(exc).__name__}: {exc}"
            try:
                self._finished.emit(started, result, error)
            except RuntimeError:
                pass  # its window is gone, and this object with it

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


class KeyFileField(QWidget):
    """A key file path, or none: the password alone (PLAN 26).

    With ``creatable``, **Create key file...** writes a new one at a
    path the user chooses (``kp_sync.keyfile``); ``choose`` asks for
    that path (a save dialog; tests replace it).
    """

    changed = Signal()

    def __init__(
        self,
        placeholder: str,
        *,
        creatable: bool,
        suggest=None,
        lock=None,
        profile=None,
    ):
        super().__init__()
        self._lock = lock
        self._profile = profile or (lambda: "")
        self._suggest = suggest or (lambda: "~/data/kp-sync.keyx")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.setAccessibleName(tr("Key file"))
        self.edit.textChanged.connect(self.changed)
        row.addWidget(self.edit, 1)
        self.create = None
        if creatable:
            self.create = QPushButton(tr("Create key file..."))
            self.create.setAccessibleName(tr("Create a new key file"))
            self.create.clicked.connect(self.create_now)
            row.addWidget(self.create)
        self.locked = None
        if lock is not None:
            # Shown once boundvault says that it can.
            self.locked = QPushButton(tr("Create encrypted..."))
            self.locked.setAccessibleName(
                tr("Create a new key file, kept encrypted here")
            )
            self.locked.setToolTip(
                tr("Readable only while a key drive is plugged in")
            )
            self.locked.setVisible(False)
            self.locked.clicked.connect(self.create_locked)
            row.addWidget(self.locked)
            self.asking = Task(self)
            self.asking.done.connect(
                lambda can, error: self.locked.setVisible(can is True)
            )
        layout.addLayout(row)
        self.none = QCheckBox(tr("No key file (password only)"))
        self.none.toggled.connect(self._toggled)
        layout.addWidget(self.none)
        self.message = _label("")
        self.message.setVisible(False)
        layout.addWidget(self.message)

    def _toggled(self, checked: bool) -> None:
        self.edit.setEnabled(not checked)
        if self.create is not None:
            self.create.setEnabled(not checked)
        if self.locked is not None:
            self.locked.setEnabled(not checked)
        self.changed.emit()

    def ask_lockable(self) -> None:
        """Find out, without waiting, whether to offer it encrypted."""
        if self._lock is not None and not self.asking.running:
            self.asking.start(self._lock.available)

    def create_locked(self) -> None:
        profile = self._profile()
        if not profile:
            self._show(tr("Give the profile name first."))
            return
        dialog = LockedKeyDialog(self._lock, profile, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            path, text = dialog.created
            self.edit.setText(str(path))
            self._show(text)

    def value(self) -> str | None:
        """The path given, or ``None`` with no key file."""
        return None if self.none.isChecked() else self.edit.text().strip()

    def complete(self) -> bool:
        return self.value() != ""

    def choose(self, suggested: str) -> str:
        from PySide6.QtWidgets import QFileDialog

        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("Create a key file"),
            suggested,
            tr("KeePass key files (*.keyx);;All files (*)"),
        )
        return path

    def create_now(self) -> None:
        from kp_sync.keyfile import KeyFileError, create_key_file

        suggested = str(
            Path(self.edit.text().strip() or self._suggest()).expanduser()
        )
        path = self.choose(suggested)
        if not path:
            return
        try:
            created = create_key_file(path)
        except KeyFileError as exc:
            self._show(str(exc))
            return
        self.edit.setText(str(created))
        self._show(
            tr(
                "Created {path}. Keep a copy of it somewhere safe: "
                "without it the database cannot be opened."
            ).format(path=created)
        )

    def _show(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))


@dataclass(frozen=True)
class KeyLocking:
    """What an encrypted key file needs.

    ``available()`` says whether it can be offered, ``drives()`` lists
    the mounted drives and ``create(profile, mountpoint, backup,
    unlocking_key)`` returns its path and what to tell the user.
    """

    available: Callable
    drives: Callable
    create: Callable


class LockedKeyDialog(QDialog):
    """A new key file, kept encrypted here and opened by a key drive."""

    def __init__(self, lock: KeyLocking, profile: str, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QComboBox, QFormLayout

        self.setWindowTitle(tr("Create an encrypted key file"))
        self._lock = lock
        self._profile_name = profile
        self.created = None
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "The key file is kept encrypted on this computer and is "
                    "readable only while the key drive is plugged in. "
                    "Before it is used, a readable backup is saved and read "
                    "back. Choose a place for it that is neither on this "
                    "computer nor on the key drive, and keep it safe: "
                    "without it, losing this computer or the drives loses "
                    "the database."
                )
            )
        )
        form = QFormLayout()
        self.drive = QComboBox()
        self.drive.setAccessibleName(tr("Key drive"))
        self.drive.currentIndexChanged.connect(self._changed)
        form.addRow(tr("Key drive"), self.drive)
        row = QHBoxLayout()
        self.backup = QLineEdit()
        self.backup.setAccessibleName(tr("Backup of the key file"))
        self.backup.textChanged.connect(self._changed)
        row.addWidget(self.backup, 1)
        browse = QPushButton(tr("Choose..."))
        browse.setAutoDefault(False)
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        self.browse = browse
        form.addRow(tr("Backup of the key file"), row)
        self.unlocking = QLineEdit()
        self.unlocking.setPlaceholderText(tr("only if there are several"))
        self.unlocking.setAccessibleName(tr("Unlocking key"))
        form.addRow(tr("Unlocking key"), self.unlocking)
        layout.addLayout(form)
        self.message = _label("")
        layout.addWidget(self.message)
        buttons = QDialogButtonBox()
        self.create_button = buttons.addButton(
            tr("Create"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.create_button.clicked.connect(self.create_now)
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Cancel
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.listing = Task(self)
        self.listing.done.connect(self._listed)
        self.acting = Task(self)
        self.acting.done.connect(self._done)
        self._changed()
        self.listing.start(lock.drives)
        self.resize(560, 320)

    def _listed(self, drives, error) -> None:
        for drive in drives or ():
            self.drive.addItem(drive["mountpoint"])
        if error or not drives:
            self.message.setText(error or tr("No key drive is mounted."))
        self._changed()

    def _browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        path, _ = QFileDialog.getSaveFileName(
            self, tr("Backup of the key file"), "pass.keyx"
        )
        if path:
            self.backup.setText(path)

    def _changed(self, *_ignored) -> None:
        self.create_button.setEnabled(
            not self.acting.running
            and bool(self.drive.currentText())
            and bool(self.backup.text().strip())
        )

    def create_now(self) -> None:
        if self.acting.running:
            return
        arguments = (
            self._profile_name,
            self.drive.currentText(),
            self.backup.text().strip(),
            self.unlocking.text().strip(),
        )
        self.message.setText(tr("Creating it..."))
        self.acting.start(lambda: self._lock.create(*arguments))
        self.create_button.setEnabled(False)
        self._set_inputs(False)

    def _set_inputs(self, enabled: bool) -> None:
        for widget in (
            self.drive,
            self.backup,
            self.browse,
            self.unlocking,
            self.close_button,
        ):
            widget.setEnabled(enabled)

    def _done(self, created, error) -> None:
        self._set_inputs(True)
        if error:
            self.message.setText(error)
            self._changed()
            return
        self.created = created
        self.accept()

    def reject(self):
        if self.acting.running:
            return  # it is taken back or completed first
        super().reject()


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
    elif not preview.get("steps") and not preview.get("boundvault"):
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
    sealed = preview.get("boundvault") or {}
    lines += [str(line) for line in sealed.get("lines") or ()]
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
    """The removable drives mounted now; one is chosen."""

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
    """The drive's alias, and whether it holds the rclone setup."""

    def __init__(self):
        super().__init__()
        self.setTitle(tr("Name the drive"))
        self.setSubTitle(
            tr(
                "udevmon or boundvault knows each key drive by a name, such "
                "as key-daily. It appears in its configuration and in "
                "kp-sync's messages."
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
    """``drive-setup --dry-run --json``, shown before any change."""

    def __init__(self, preview):
        super().__init__()
        self.setTitle(tr("What will be done"))
        self.setSubTitle(
            tr(
                "Nothing has changed yet. Set up registers the drive as "
                "shown and fills it; it is then synchronized whenever it "
                "is plugged in."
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
        # Only where a bundle would let the drive open the key file.
        self.key_file = QCheckBox(
            tr("Also let the drive open this profile's encrypted key file")
        )
        self.key_file.setVisible(False)
        self.key_file.clicked.connect(self.ask)
        layout.addWidget(self.key_file)
        self.task = Task(self)
        self.task.done.connect(self.shown)

    def initializePage(self):
        self.key_file.setChecked(False)
        self.key_file.setVisible(False)
        self.ask()

    def ask(self, *_ignored):
        self.ok = False
        self.key_file.setEnabled(False)
        key_file = self.key_file.isChecked()
        self.view.setPlainText(tr("Asking drive-setup for its plan..."))
        wizard = self.wizard()
        drive = wizard.choose.selected()
        name = wizard.naming.name.text().strip()
        rclone = wizard.naming.rclone.isChecked()
        self.task.start(
            lambda: self._preview(drive["mountpoint"], name, rclone, key_file)
        )
        self.completeChanged.emit()

    def shown(self, preview, error):
        self.key_file.setEnabled(True)
        if error:
            self.view.setPlainText(tr("It cannot be set up:") + "\n" + error)
        else:
            self.ok = True
            self.view.setPlainText(preview_text(preview))
            if (preview.get("boundvault") or {}).get("key_bundles"):
                self.key_file.setVisible(True)
        self.completeChanged.emit()

    def isComplete(self):
        return self.ok and not self.task.running

    def validatePage(self):
        # QWizard.next() ignores isComplete; a page that is not
        # complete never lets the wizard go on, by any route.
        return self.isComplete()


class ApplyPage(QWizardPage):
    """Runs ``drive-setup`` once; the wizard cannot close meanwhile."""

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
        key_file = wizard.preview_page.key_file.isChecked()
        self.task.start(
            lambda: self._apply(drive["mountpoint"], name, rclone, key_file)
        )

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
        preview: ``(mountpoint, name, rclone, key_file)`` -> its
            preview mapping (raises ``CommandError`` when refused).
        apply: ``(mountpoint, name, rclone, key_file)`` -> ``Outcome``.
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
        retire: ``(drive, identity, keep_device, bundles)`` ->
            ``Outcome``; ``bundles`` says of each boundvault bundle
            whether to take it off the drive.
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
                    "again, and udevmon stops reacting to it. A drive "
                    "sealed by boundvault is sealed again. The preview "
                    "reads the shared history (the cloud too)."
                )
            )
        )
        self.keep = QCheckBox(
            tr("Keep the drive in udevmon, set to be ignored")
        )
        self.keep.toggled.connect(self.ask)
        layout.addWidget(self.keep)
        self.bundles: dict[str, QCheckBox] = {}
        self.bundle_rows = QVBoxLayout()
        layout.addLayout(self.bundle_rows)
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
        self.offer_bundles(preview)
        if not preview.get("blockers") and preview.get("identity"):
            self.identity = str(preview["identity"])
            self.apply.setEnabled(True)

    def offer_bundles(self, preview) -> None:
        """One choice for each bundle; an earlier answer stays."""
        chosen = {n for n, box in self.bundles.items() if box.isChecked()}
        for box in self.bundles.values():
            self.bundle_rows.removeWidget(box)
            box.deleteLater()
        self.bundles = {}
        for bundle in (preview.get("boundvault") or {}).get("bundles") or ():
            name = str(bundle["name"])
            box = QCheckBox(
                tr(
                    "Also take bundle {name} off the drive (readable on "
                    "{hosts})"
                ).format(name=name, hosts=", ".join(bundle.get("hosts") or ()))
            )
            box.setChecked(name in chosen)
            self.bundle_rows.addWidget(box)
            self.bundles[name] = box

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
        bundles = {n: box.isChecked() for n, box in self.bundles.items()}
        for widget in (
            self.apply,
            self.keep,
            self.close_button,
            *self.bundles.values(),
        ):
            widget.setEnabled(False)
        self.view.setPlainText(tr("Decommissioning..."))
        self.apply_task.start(
            lambda: self._retire(self.drive, identity, keep, bundles)
        )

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


def retire_copy_text(preview: dict) -> str:
    """The retire-copy preview as text (PLAN 32)."""
    lines = [f"{tr('Copy')}: {preview.get('identity', '?')}"]
    if preview.get("version"):
        lines.append(
            tr(
                "{host}: holds version {version}, last recorded {when}."
            ).format(
                host=preview.get("host") or "?",
                version=str(preview["version"])[:12],
                when=preview.get("recorded_at") or "?",
            )
        )
    elif preview.get("marker"):
        marker = preview["marker"]
        lines.append(
            tr("Already retired on {date} by {host}.").format(
                date=str(marker.get("at", ""))[:10], host=marker.get("host")
            )
        )
    if preview.get("held_by"):
        lines.append(
            tr(
                "That version, or a later one, is also held by: {copies}."
            ).format(copies=", ".join(preview["held_by"]))
        )
    for name, outcome in sorted((preview.get("shared_stores") or {}).items()):
        lines.append(f"{tr('Shared store')} {name}: {outcome}")
    for warning in preview.get("warnings") or ():
        lines.append(f"{tr('Note')}: {warning}.")
    for reason in preview.get("blockers") or ():
        lines.append(f"{tr('Blocked')}: {reason}.")
    return "\n".join(lines)


class RetireCopyDialog(QDialog):
    """Retire a machine's hub or a cloud copy (PLAN 32): preview,
    confirm, apply.

    Args:
        identity: The copy (``hub:...`` or ``cloud:...``).
        preview: ``(identity)`` -> the retire-copy preview.
        retire: ``(identity)`` -> ``Outcome``.
    """

    def __init__(self, identity: str, preview, retire, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Retire a copy"))
        self.copy = identity
        self._preview = preview
        self._retire = retire
        self.identity: str | None = None
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Retiring removes this copy's record from the shared "
                    "history now instead of after keep_days: it stops "
                    "holding old versions and leaves the lists. Nothing "
                    "is deleted anywhere, and a machine or remote still in "
                    "use is recorded again at its next sync. The preview "
                    "reads the shared history (the cloud too)."
                )
            )
        )
        self.view = _text()
        self.view.setAccessibleName(tr("Preview"))
        layout.addWidget(self.view)
        self.buttons = QDialogButtonBox()
        self.apply = self.buttons.addButton(
            tr("Retire"), QDialogButtonBox.ButtonRole.DestructiveRole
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
        self.resize(640, 420)

    def ask(self) -> None:
        self.identity = None
        self.apply.setEnabled(False)
        self.view.setPlainText(tr("Asking retire-copy for its preview..."))
        self.task.start(lambda: self._preview(self.copy))

    def previewed(self, preview, error):
        if error:
            self.view.setPlainText(tr("No preview:") + "\n" + error)
            return
        self.view.setPlainText(retire_copy_text(preview))
        if preview.get("eligible") and preview.get("identity"):
            self.identity = str(preview["identity"])
            self.apply.setEnabled(True)

    def confirm(self) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Retire a copy"),
            tr(
                "Retire {identity} from the shared history? It comes back "
                "if it syncs again."
            ).format(identity=self.identity),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_and_apply(self) -> None:
        if self.identity is None or not self.confirm():
            return
        identity = self.identity
        self.applying = True
        for widget in (self.apply, self.close_button):
            widget.setEnabled(False)
        self.view.setPlainText(tr("Retiring..."))
        self.apply_task.start(lambda: self._retire(identity))

    def applied(self, outcome, error):
        self.applying = False
        self.close_button.setEnabled(True)
        self.identity = None
        if error:
            self.view.setPlainText(error)
            return
        text = outcome.output or tr("Done.")
        if outcome.returncode == 3:
            text += "\n" + tr(
                "Retired here; the shared stores not reached get it at a "
                "later sync."
            )
        self.view.setPlainText(text)

    def reject(self):
        if self.applying:
            return
        super().reject()


def retire_session_text(outcome) -> str:
    """``retire-session --confirm``'s JSON answer as sentences."""
    import json

    try:
        result = json.loads(outcome.stdout)
    except (TypeError, ValueError):
        result = None
    if not isinstance(result, dict) or "identity" not in result:
        return outcome.output or tr("Done.")
    lines = [
        (
            tr("Retired {identity}.")
            if result.get("retired")
            else tr("{identity} was not retired.")
        ).format(identity=result["identity"])
    ]
    for name, state in sorted((result.get("shared_stores") or {}).items()):
        lines.append(f"{name}: {state}")
    if result.get("publication_error"):
        lines.append(str(result["publication_error"]))
    return "\n".join(lines)


class RetireSessionsDialog(QDialog):
    """Old session records in the history: preview, retire one.

    Args:
        preview: ``()`` -> the ``retire-session --json`` preview.
        retire: ``(identity)`` -> ``Outcome`` of retiring exactly it.
    """

    def __init__(self, preview, retire, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Old session records"))
        self._preview = preview
        self._retire = retire
        self.applying = False
        self.result = ""
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Sessions that ended without cleaning up can leave "
                    "their copy recorded in the shared history. Retiring a "
                    "record removes it there; only records no running "
                    "session or staged copy still uses can be retired. The "
                    "list reads the shared history (the cloud too)."
                )
            )
        )
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Session records"))
        self.list.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.list)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox()
        self.retire = self.buttons.addButton(
            tr("Retire"), QDialogButtonBox.ButtonRole.DestructiveRole
        )
        self.retire.setAutoDefault(False)
        self.retire.clicked.connect(self.confirm_and_retire)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.task = Task(self)
        self.task.done.connect(self.previewed)
        self.apply_task = Task(self)
        self.apply_task.done.connect(self.retired)
        self.update_buttons()
        self.resize(640, 420)

    def ask(self) -> None:
        self.list.clear()
        self.message.setText(tr("Reading the shared history..."))
        self.update_buttons()
        preview = self._preview
        self.task.start(lambda: preview())

    def previewed(self, report, error) -> None:
        if error:
            self.message.setText(tr("No preview:") + "\n" + error)
            self.update_buttons()
            return
        unavailable = [
            name
            for name, outcome in (report.get("shared_stores") or {}).items()
            if outcome == "unavailable"
        ]
        for candidate in report.get("candidates") or ():
            identity = str(candidate.get("identity", ""))
            eligible = candidate.get("eligible") is True
            item = QListWidgetItem(
                f"{identity}: "
                + (tr("can be retired") if eligible else tr("blocked"))
                + f" ({candidate.get('reason', '')})"
            )
            item.setData(Qt.ItemDataRole.UserRole, identity)
            if not eligible:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self.list.addItem(item)
        text = (
            ""
            if self.list.count()
            else tr("No old session records in the shared history.")
        )
        if unavailable:
            text += (" " if text else "") + tr(
                "Not read: {stores}; records there are not listed."
            ).format(stores=", ".join(sorted(unavailable)))
        if self.result:
            text = self.result + ("\n" + text if text else "")
        self.message.setText(text)
        self.update_buttons()

    def selected(self) -> str | None:
        items = self.list.selectedItems()
        if len(items) != 1:
            return None
        if not items[0].flags() & Qt.ItemFlag.ItemIsSelectable:
            return None
        return items[0].data(Qt.ItemDataRole.UserRole)

    def update_buttons(self) -> None:
        busy = self.task.running or self.apply_task.running
        self.retire.setEnabled(not busy and self.selected() is not None)
        self.close_button.setEnabled(not self.applying)

    def confirm(self, identity: str) -> bool:
        """Last question; No is the default."""
        answer = QMessageBox.question(
            self,
            tr("Old session records"),
            tr(
                "Retire {identity} from the shared history? It cannot be "
                "undone."
            ).format(identity=identity),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_and_retire(self) -> None:
        identity = self.selected()
        if identity is None or self.applying or not self.confirm(identity):
            return
        self.applying = True
        self.message.setText(
            tr("Retiring {identity}...").format(identity=identity)
        )
        retire = self._retire
        self.apply_task.start(lambda: retire(identity))
        self.update_buttons()

    def retired(self, outcome, error) -> None:
        self.applying = False
        text = error if error else retire_session_text(outcome)
        if not error and outcome.returncode == 3:
            text += "\n" + tr(
                "Retired here; a shared store still has to receive it "
                "(the next synchronization publishes it)."
            )
        self.result = text
        self.ask()

    def reject(self):
        if self.applying:
            return
        super().reject()


class SessionSelfTestDialog(QDialog):
    """The confined localhost SFTP self-test and its diagnostic checks.

    Args:
        run: ``()`` -> the ``doctor --self-test --json`` report.
    """

    def __init__(self, run, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("SSH session self-test"))
        self._run = run
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "The test transfers one file through a confined "
                    "localhost SFTP server. It temporarily authorizes a "
                    "key for five minutes in ~/.ssh/authorized_keys and "
                    "removes the key and temporary files afterwards."
                )
            )
        )
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Self-test checks"))
        layout.addWidget(self.list)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox()
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.task = Task(self)
        self.task.done.connect(self.finished_test)
        self.resize(640, 420)

    def ask(self) -> None:
        self.applying = True
        self.list.clear()
        self.message.setText(tr("Testing localhost SFTP..."))
        self.close_button.setEnabled(False)
        run = self._run
        self.task.start(run)

    def finished_test(self, report, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        if error:
            self.message.setText(tr("Self-test failed:") + " " + error)
            return
        checks = list(report.get("checks") or ())
        checks.sort(
            key=lambda check: (
                str(check.get("name")) != "session:self-test",
                str(check.get("name")),
            )
        )
        for check in checks:
            level = str(check.get("level", "error")).upper()
            name = str(check.get("name", "?"))
            message = str(check.get("message", ""))
            self.list.addItem(f"{level}  {name}: {message}")
        self.message.setText(
            tr("All checks passed.")
            if report.get("ok")
            else tr("At least one check failed.")
        )

    def reject(self):
        if self.applying:
            return
        super().reject()


class DoctorFixDialog(QDialog):
    """One exact local doctor fix, confirmed and applied in a Task."""

    def __init__(self, check: dict, command: str, apply, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Fix a doctor check"))
        self._apply = apply
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Run this command to repair the check? No other "
                    "command or configuration is changed."
                )
            )
        )
        self.check = _text()
        self.check.setPlainText(
            f"{check.get('name', '?')}: {check.get('message', '')}"
        )
        self.check.setAccessibleName(tr("Doctor check"))
        self.check.setMaximumHeight(100)
        layout.addWidget(self.check)
        self.command = _text()
        self.command.setPlainText(command)
        self.command.setAccessibleName(tr("Command to run"))
        self.command.setMaximumHeight(80)
        layout.addWidget(self.command)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox()
        self.apply = self.buttons.addButton(
            tr("Fix"), QDialogButtonBox.ButtonRole.DestructiveRole
        )
        self.apply.setAutoDefault(False)
        self.apply.clicked.connect(self.apply_now)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Cancel
        )
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.task = Task(self)
        self.task.done.connect(self.applied)
        self.resize(680, 360)

    def apply_now(self) -> None:
        if self.applying:
            return
        self.applying = True
        self.apply.setEnabled(False)
        self.close_button.setEnabled(False)
        self.message.setText(tr("Repairing..."))
        apply = self._apply
        self.task.start(apply)

    def applied(self, outcome, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        self.message.setText(
            error
            if error
            else (outcome.output or tr("The command succeeded."))
        )

    def reject(self):
        if self.applying:
            return
        super().reject()


class RestoreDialog(QDialog):
    """One restore command, kept open until its result is shown."""

    def __init__(self, source: str, label: str, apply, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Restore {source}").format(source=source))
        self._apply = apply
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(_label(label))
        self.message = _label("")
        layout.addWidget(self.message)
        self.output = _text()
        self.output.setAccessibleName(tr("Restore result"))
        layout.addWidget(self.output)
        buttons = QDialogButtonBox()
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.applied)
        self.resize(700, 420)

    def start(self) -> None:
        if self.applying:
            return
        self.applying = True
        self.close_button.setEnabled(False)
        self.message.setText(tr("Restoring through the daemon..."))
        apply = self._apply
        self.task.start(apply)

    def applied(self, outcome, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        # Quiet output is not success: the exit status says (as sync).
        code = None if error else outcome.returncode
        self.succeeded = code == 0
        self.message.setText(
            {
                0: tr("Restore finished."),
                3: tr(
                    "Restore is waiting for a decision; kp-sync resolve "
                    "(or the daemon's dialog) continues it."
                ),
                4: tr("Restore did not reach every copy; see what it said."),
            }.get(code, tr("Restore could not finish."))
        )
        self.output.setPlainText(
            error if error else (outcome.output or tr("Done."))
        )

    def reject(self):
        if self.applying:
            return
        super().reject()


class MaintenanceApplyDialog(QDialog):
    """One maintenance command, held open through its JSON result."""

    def __init__(self, title: str, label: str, apply, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._apply = apply
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(_label(label))
        self.message = _label("")
        layout.addWidget(self.message)
        self.output = _text()
        self.output.setAccessibleName(tr("Maintenance result"))
        layout.addWidget(self.output)
        buttons = QDialogButtonBox()
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.applied)
        self.resize(720, 460)

    def start(self) -> None:
        if self.applying:
            return
        self.applying = True
        self.close_button.setEnabled(False)
        self.message.setText(tr("Applying the maintenance command..."))
        apply = self._apply
        self.task.start(apply)

    def applied(self, report, error) -> None:
        import json

        self.applying = False
        self.close_button.setEnabled(True)
        if error:
            self.message.setText(tr("Maintenance failed."))
            self.output.setPlainText(error)
            return
        # Refusals come back in the report with exit status 1: cleanup's
        # errors and per-store blockers, repair's blockers. An applied
        # store's blockers are also raised as its one error ("NAME:
        # ..."): such a store is counted once.
        errors = list(report.get("errors") or ()) + list(
            report.get("blocked") or ()
        )
        for name, entry in (report.get("stores") or {}).items():
            if isinstance(entry, dict) and not any(
                str(error).startswith(f"{name}: ") for error in errors
            ):
                errors += entry.get("blocked") or ()
        self.message.setText(
            tr("Maintenance did not finish: {count} error(s).").format(
                count=len(errors)
            )
            if errors
            else tr("Maintenance finished.")
        )
        self.output.setPlainText(json.dumps(report, indent=2, sort_keys=True))

    def reject(self):
        if self.applying:
            return
        super().reject()


class UpgradeDialog(QDialog):
    """Apply one release upgrade and optionally replace this process."""

    def __init__(self, version: str, apply, restart, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Upgrade to {version}").format(version=version))
        self._apply = apply
        self._restart = restart
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "The daemon is stopped for the installation and its "
                    "triggers are refreshed. The running window keeps its "
                    "old code until it is restarted."
                )
            )
        )
        self.message = _label("")
        layout.addWidget(self.message)
        self.output = _text()
        self.output.setAccessibleName(tr("Upgrade result"))
        layout.addWidget(self.output)
        buttons = QDialogButtonBox()
        self.restart = buttons.addButton(
            tr("Restart window"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.restart.setEnabled(False)
        self.restart.clicked.connect(self.restart_window)
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.applied)
        self.resize(720, 460)

    def start(self) -> None:
        if self.applying:
            return
        self.applying = True
        self.close_button.setEnabled(False)
        self.message.setText(tr("Upgrading..."))
        apply = self._apply
        self.task.start(apply)

    def applied(self, outcome, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        self.message.setText(
            tr("Upgrade finished.")
            if not error and outcome.returncode == 0
            else tr("Upgrade did not finish.")
        )
        self.output.setPlainText(
            error if error else (outcome.output or tr("Done."))
        )
        self.restart.setEnabled(not error and outcome.returncode == 0)

    def restart_window(self) -> None:
        """Replace the process, unless another change is still applying:
        its result must be seen (as when closing the window)."""
        parent = self.parentWidget()
        window = parent.window() if parent is not None else None
        busy = getattr(window, "busy_dialog", None)
        other = busy() if busy is not None else None
        if other is not None and other is not self:
            self.message.setText(
                tr(
                    "Another window is still applying a change ({title}); "
                    "restart when it has finished."
                ).format(
                    # The Settings page is no window: its page title.
                    title=other.windowTitle()
                    or tr(getattr(other, "title", ""))
                )
            )
            return
        self._restart()

    def reject(self):
        if self.applying:
            return
        super().reject()


class DebugSyncDialog(QDialog):
    """One daemon sync and its forwarded DEBUG lines."""

    def __init__(self, run, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Sync now with details"))
        self._run = run
        self.applying = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "The daemon runs one synchronization with per-request "
                    "debugging. Existing decisions still use kp-sync's "
                    "normal UI and safe answers."
                )
            )
        )
        self.output = _text()
        self.output.setAccessibleName(tr("Debug sync details"))
        layout.addWidget(self.output)
        self.message = _label("")
        layout.addWidget(self.message)
        buttons = QDialogButtonBox()
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.finished_sync)
        self.resize(760, 520)

    def start(self) -> None:
        if self.applying:
            return
        self.applying = True
        self.close_button.setEnabled(False)
        self.message.setText(tr("Synchronizing with details..."))
        run = self._run
        self.task.start(run)

    def finished_sync(self, report, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        if error:
            self.message.setText(tr("Detailed sync failed."))
            self.output.setPlainText(error)
            return
        result = report.get("result") or {}
        lines = list(report.get("lines") or ())
        lines.append(
            tr("Result: {action}").format(action=result.get("action", "?"))
        )
        self.message.setText(tr("Detailed sync finished."))
        self.output.setPlainText("\n".join(lines))

    def reject(self):
        if self.applying:
            return
        super().reject()


class RecordForm(QWidget):
    """One record's fields, from a :mod:`kp_sync.gui.forms` schema.

    Text fields show the default (or an example) in grey; true/false and
    choices are lists whose first item keeps the default. For an
    endpoint, only its type's fields are shown and kept.
    """

    changed = Signal()

    def __init__(self, fields, value: dict, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QComboBox, QFormLayout

        from kp_sync.gui import forms

        self.fields = tuple(fields)
        shown, self.other = forms.texts(value, self.fields)
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.widgets = {}
        for field in self.fields:
            text = shown.get(field.key, "")
            label = tr(field.label)
            if field.kind in {"bool", "choice"}:
                widget = QComboBox()
                if not field.required:
                    widget.addItem(
                        tr("Default ({value})").format(
                            value=tr(field.default) or tr("none")
                        ),
                        "",
                    )
                choices = (
                    ("true", "false")
                    if field.kind == "bool"
                    else field.choices
                )
                for choice in choices:
                    widget.addItem(choice, choice)
                index = widget.findData(text)
                if index < 0 and text:
                    # Kept, so saving shows why it is not accepted.
                    widget.addItem(text, text)
                    index = widget.count() - 1
                widget.setCurrentIndex(max(index, 0))
                widget.currentIndexChanged.connect(self._changed)
            else:
                widget = QLineEdit(text)
                example = field.hint or field.default
                if example:
                    widget.setPlaceholderText(
                        tr(example) if field.default else example
                    )
                widget.textChanged.connect(self._changed)
            widget.setAccessibleName(label)
            self.widgets[field.key] = widget
            self.form.addRow(label + (" *" if field.required else ""), widget)
        self._show_type()

    def _changed(self, *_args) -> None:
        self._show_type()
        self.changed.emit()

    def kind(self) -> str | None:
        return self.texts().get("type") or None

    def _show_type(self) -> None:
        from kp_sync.gui.forms import applies

        kind = self.kind() if "type" in self.widgets else None
        for field in self.fields:
            if field.types:
                self.form.setRowVisible(
                    self.widgets[field.key], applies(field, kind)
                )

    def texts(self) -> dict[str, str]:
        texts = {}
        for key, widget in self.widgets.items():
            if isinstance(widget, QLineEdit):
                texts[key] = widget.text()
            else:
                texts[key] = widget.currentData() or ""
        return texts

    def value(self) -> dict:
        """The record; raises ``forms.FormError`` naming a bad field."""
        from kp_sync.gui import forms

        return forms.record(self.texts(), self.other, self.fields)


class SettingsRecordDialog(QDialog):
    """One endpoint/application/drive-alias edit, validated on save."""

    def __init__(
        self,
        title: str,
        initial: dict,
        save,
        *,
        name: str | None = None,
        name_label: str | None = None,
        explained: str = "",
        restart=None,
        fields=None,
        parent=None,
    ):
        super().__init__(parent)
        from kp_sync.gui import forms

        self.setWindowTitle(title)
        self._save = save
        self._restart = restart
        self.applying = False
        layout = QVBoxLayout(self)
        if name is not None:
            label = tr(name_label or "Name")
            layout.addWidget(_label(label))
            self.name = QLineEdit(name)
            self.name.setAccessibleName(label)
            layout.addWidget(self.name)
        else:
            self.name = None
        if explained:
            layout.addWidget(_label(tr(explained)))
        from PySide6.QtWidgets import QScrollArea

        self.form = RecordForm(fields or forms.ENDPOINT, initial)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.form)
        layout.addWidget(scroll, 1)
        self.message = _label("")
        layout.addWidget(self.message)
        buttons = QDialogButtonBox()
        self.save_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Save
        )
        self.save_button.setAutoDefault(False)
        self.save_button.clicked.connect(self.save_now)
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Cancel
        )
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.saved)
        self.restarting = Task(self)
        self.restarting.done.connect(self.restarted)
        self.resize(640, 600 if len(self.form.fields) > 3 else 300)

    def save_now(self) -> None:
        if self.applying:
            return
        from kp_sync.gui.forms import FormError

        try:
            value = self.form.value()
        except FormError as exc:
            self.message.setText(tr("Not saved:") + " " + str(exc))
            return
        name = self.name.text().strip() if self.name is not None else None
        self.applying = True
        self.save_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.message.setText(tr("Saving..."))
        save = self._save
        self.task.start(lambda: save(name, value))

    def saved(self, sentence, error) -> None:
        if error:
            self.applying = False
            self.save_button.setEnabled(True)
            self.close_button.setEnabled(True)
            self.message.setText(tr("Not saved:") + " " + error)
            return
        if sentence is not None:
            self._finish(tr("Saved.") + " " + str(sentence))
            return
        if self._restart is None or not self.confirm_restart():
            from kp_sync.gui.session_setup import LATER

            self._finish(tr("Saved.") + " " + LATER)
            return
        self.message.setText(tr("Saved. Restarting the daemon..."))
        self.restarting.start(self._restart)

    def restarted(self, sentence, error) -> None:
        self._finish(tr("Saved.") + " " + (error or sentence))

    def confirm_restart(self) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(tr("Settings"))
        box.setText(
            tr("The daemon is idle. Restart it now with the changed table?")
        )
        now = box.addButton(
            tr("Restart now"), QMessageBox.ButtonRole.AcceptRole
        )
        later = box.addButton(tr("Later"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later)
        box.exec()
        return box.clickedButton() is now

    def _finish(self, text: str) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        self.message.setText(text)

    def reject(self):
        if self.applying:
            return
        super().reject()


class NewProfilePage(QWizardPage):
    """Profile name, cloud folder, folders, key file and hub."""

    def __init__(self, exists, lock=None):
        super().__init__()
        self.setTitle(tr("A new database"))
        self.setSubTitle(
            tr(
                "A new database gets its own profile and its own places: "
                "never the cloud, history or drive folder of another "
                "database. The database is created in a later step, here "
                "or with KeePassXC."
            )
        )
        self._exists = exists
        from PySide6.QtWidgets import QFormLayout, QRadioButton

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.profile = QLineEdit()
        self.profile.setPlaceholderText("work")
        self.remote = QLineEdit()
        self.remote.setPlaceholderText("GoogleDrive:kp-work")
        self.drive_dir = QLineEdit()
        self.drive_dir.setPlaceholderText("kp-work")
        self.history_dir = QLineEdit("kp-sync")
        self.key = KeyFileField(
            "~/data/work.keyx",
            creatable=True,
            suggest=lambda: (
                f"~/data/{self.profile.text().strip() or 'kp-sync'}.keyx"
            ),
            lock=lock,
            profile=lambda: self.profile.text().strip(),
        )
        self.key_file = self.key.edit
        self.key.changed.connect(self.completeChanged)
        self.rclone_config = QLineEdit()
        self.rclone_config.setPlaceholderText(tr("rclone's own (optional)"))
        for label, field in (
            (tr("Profile name"), self.profile),
            (tr("Cloud folder (rclone REMOTE:PATH)"), self.remote),
            (tr("Folder on key drives"), self.drive_dir),
            (tr("History folder"), self.history_dir),
            (tr("Key file"), self.key),
            (tr("rclone configuration"), self.rclone_config),
        ):
            if field is self.key:
                form.addRow(label, field)
                continue
            field.setAccessibleName(label)
            field.textChanged.connect(self.completeChanged)
            form.addRow(label, field)
        layout.addLayout(form)
        self.runtime_hub = QRadioButton(
            tr("Keep this machine's copy in RAM (the cloud holds it)")
        )
        self.persistent_hub = QRadioButton(
            tr("Keep it on an encrypted disk at:")
        )
        self.runtime_hub.setChecked(True)
        self.hub = QLineEdit()
        self.hub.setPlaceholderText("~/data/work.kdbx")
        self.hub.setAccessibleName(tr("Hub path"))
        self.hub.setEnabled(False)
        self.persistent_hub.toggled.connect(self.hub.setEnabled)
        self.persistent_hub.toggled.connect(self.completeChanged)
        self.hub.textChanged.connect(self.completeChanged)
        layout.addWidget(self.runtime_hub)
        row = QHBoxLayout()
        row.addWidget(self.persistent_hub)
        row.addWidget(self.hub, 1)
        layout.addLayout(row)
        self.desktop = QCheckBox(
            tr(
                "Install menu and autostart entries for this profile "
                "(they replace the KeePassXC entries kp-sync installed)"
            )
        )
        layout.addWidget(self.desktop)
        self.problem = _label("")
        layout.addWidget(self.problem)

    def initializePage(self):
        self.key.ask_lockable()

    def answers(self):
        from kp_sync.gui.commands import NewDatabase

        return NewDatabase(
            profile=self.profile.text().strip(),
            remote=self.remote.text().strip(),
            key_file=self.key.value(),
            drive_dir=self.drive_dir.text().strip(),
            history_dir=self.history_dir.text().strip(),
            hub=(
                self.hub.text().strip()
                if self.persistent_hub.isChecked()
                else None
            ),
            rclone_config=self.rclone_config.text().strip() or None,
            desktop=self.desktop.isChecked(),
        )

    def isComplete(self):
        answers = self.answers()
        filled = all(
            (
                answers.profile,
                answers.remote,
                answers.key_file != "",
                answers.drive_dir,
                answers.history_dir,
            )
        ) and (answers.hub is None or bool(answers.hub))
        if filled and self._exists(answers.profile):
            self.problem.setText(
                tr("The profile {name} exists already.").format(
                    name=answers.profile
                )
            )
            return False
        self.problem.setText("")
        return filled

    def validatePage(self):
        return self.isComplete()


class NewPlanPage(QWizardPage):
    """``setup --dry-run`` and the cloud folder check."""

    def __init__(self, plan):
        super().__init__()
        self.setTitle(tr("What will be done"))
        self.setSubTitle(
            tr(
                "Nothing has changed yet. After KeePassXC has created the "
                "database, Set up creates the cloud folder, places the "
                "database, writes the profile, installs and starts its "
                "daemon and runs the first sync."
            )
        )
        self._plan = plan
        layout = QVBoxLayout(self)
        self.view = _text()
        self.view.setAccessibleName(tr("Plan"))
        layout.addWidget(self.view)
        self.ok = False
        self.task = Task(self)
        self.task.done.connect(self.shown)

    def initializePage(self):
        self.ok = False
        self.view.setPlainText(tr("Asking setup for its plan..."))
        answers = self.wizard().profile_page.answers()
        plan = self._plan
        self.task.start(lambda: plan(answers))
        self.completeChanged.emit()

    def shown(self, text, error):
        if error:
            self.view.setPlainText(tr("It cannot be set up:") + "\n" + error)
        else:
            self.ok = True
            self.view.setPlainText(text)
        self.completeChanged.emit()

    def isComplete(self):
        return self.ok and not self.task.running

    def validatePage(self):
        return self.isComplete()


class NewPasswordDialog(QDialog):
    """The new database's password, typed twice (PLAN 28).

    Read only by ``password()``; the fields are cleared when the dialog
    closes, and nothing caches it.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Password of the new database"))
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "The password that opens the new database. kp-sync "
                    "does not keep it: the first sync asks for it again."
                )
            )
        )
        self.first = QLineEdit()
        self.second = QLineEdit()
        for edit, name in (
            (self.first, tr("Password")),
            (self.second, tr("Repeat the password")),
        ):
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setAccessibleName(name)
            edit.setPlaceholderText(name)
            edit.textChanged.connect(self._check)
            layout.addWidget(edit)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.finished.connect(self._forget)
        self._value = None
        self._check()

    def _check(self):
        first, second = self.first.text(), self.second.text()
        ok = bool(first) and first == second
        if not first:
            text = tr("Type the password twice.")
        elif "\n" in first or "\r" in first:
            ok, text = False, tr("A password cannot contain a line break.")
        elif first != second:
            text = tr("The two passwords differ.")
        else:
            text = ""
        self.message.setText(text)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(ok)

    def accept(self):
        self._value = self.first.text()
        super().accept()

    def _forget(self, _result):
        self.first.clear()
        self.second.clear()

    def password(self) -> str | None:
        """The accepted password, once; ``None`` when cancelled."""
        value, self._value = self._value, None
        return value


def ask_new_password(parent=None) -> str | None:
    """Ask for a new database's password twice; None if cancelled."""
    dialog = NewPasswordDialog(parent)
    try:
        dialog.exec()
        return dialog.password()
    finally:
        dialog.deleteLater()


class NewDatabasePage(QWizardPage):
    """The new database is made here or in KeePassXC; the page waits.

    **Create it here...** (``create``, PLAN 28) asks for the password
    and creates it in a thread: the page is not complete and Cancel
    waits until that ends, and its result keeps a line of its own,
    naming the file it made even after Back changed the path. Otherwise
    **Open KeePassXC**; either way the page looks for a complete KDBX
    file at the path every ``interval`` milliseconds.
    """

    def __init__(
        self,
        open_keepassxc,
        is_database,
        *,
        interval=1000,
        create=None,
        ask_password=ask_new_password,
    ):
        super().__init__()
        self.setTitle(tr("Create the database"))
        self._open = open_keepassxc
        self._is_database = is_database
        self._create = create
        self._ask_password = ask_password
        from PySide6.QtCore import QTimer

        layout = QVBoxLayout(self)
        self.steps = _label("")
        layout.addWidget(self.steps)
        row = QHBoxLayout()
        self.create = None
        if create is not None:
            self.create = QPushButton(tr("Create it here..."))
            self.create.setAccessibleName(
                tr("Create the database here, with a password")
            )
            self.create.clicked.connect(self.create_here)
            row.addWidget(self.create)
            self.creating = Task(self)
            self.creating.done.connect(self.created)
        self.open = QPushButton(tr("Open KeePassXC"))
        self.open.clicked.connect(self.start_keepassxc)
        row.addWidget(self.open)
        self.copy = QPushButton(tr("Copy the file name"))
        self.copy.clicked.connect(self.copy_path)
        row.addWidget(self.copy)
        row.addStretch(1)
        layout.addLayout(row)
        # Creation's own line: the file check rewrites ``state`` each
        # time it looks, which would hide a creation error.
        self.create_state = _label("")
        layout.addWidget(self.create_state)
        self.state = _label("")
        layout.addWidget(self.state)
        layout.addStretch(1)
        self.path = None
        self.creating_path = None
        self.created_path = None
        self.found = False
        self.timer = QTimer(self)
        self.timer.setInterval(interval)
        self.timer.timeout.connect(self.look)

    def initializePage(self):
        wizard = self.wizard()
        answers = wizard.profile_page.answers()
        try:
            self.path = answers.save_path()
        except CommandError as exc:
            self.path = None
            self.state.setText(str(exc))
            self.show_created()
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.answers = answers
        here = (
            tr(
                "Create it here (Create it here...): kp-sync asks for its "
                "password twice and writes an empty database, which "
                "KeePassXC must open before it is taken. Otherwise:\n\n"
            )
            if self._create is not None
            else ""
        )
        self.steps.setText(
            here
            + tr(
                "In KeePassXC choose Database, New database. Give it a "
                "password, {key}. Save it as:\n\n{path}\n\nThen close it in "
                "KeePassXC (Database, Close database): once set up, it "
                "is opened through kp-sync. The password is not kept: "
                "the first sync asks for it in kp-sync's own password "
                "window, to check the database."
            ).format(
                key=(
                    tr("and add the key file {key}").format(
                        key=answers.key_file
                    )
                    if answers.key_file is not None
                    else tr("and no key file")
                ),
                path=self.path,
            )
        )
        self.found = False
        # Back and Next may have changed the path since a creation.
        self.show_created()
        self.look()
        self.timer.start()

    def cleanupPage(self):
        self.timer.stop()

    def start_keepassxc(self):
        try:
            self._open()
        except CommandError as exc:
            self.state.setText(str(exc))

    def create_here(self):
        """Ask for the password, then create the database there."""
        if self.path is None or self.creating.running or self.found:
            return
        password = self._ask_password(self)
        if password is None:
            return
        path, create = self.path, self._create
        key_file = self.answers.key_file
        name = self.answers.profile
        self.create.setEnabled(False)
        self.creating_path = path
        # Its result must be seen (as setup's): Cancel waits for it.
        self.wizard().busy(True)
        self.create_state.setText(tr("Creating the database..."))
        self.creating.start(
            lambda: create(path, password, key_file, name=name)
        )

    def created(self, _result, error):
        self.create.setEnabled(True)
        # Balances create_here's: the apply page's own stays.
        self.wizard().busy(False)
        path, self.creating_path = self.creating_path, None
        if error:
            self.create_state.setText(error)
        else:
            self.created_path = path
            self.show_created()
        self.completeChanged.emit()
        self.look()

    def show_created(self):
        """Name the database created here, wherever the page now is.

        Back may have changed the path meanwhile: the file is named
        then, never left behind unseen.
        """
        path = self.created_path
        if self.creating_path is not None or path is None:
            return
        if path == self.path:
            text = tr("Created {path}.").format(path=path)
        elif self.path is None:
            text = tr("Created {path}; remove it if it is not needed.").format(
                path=path
            )
        else:
            text = tr(
                "Created {path}, but this page now waits for {new}; "
                "remove {path} if it is not needed."
            ).format(path=path, new=self.path)
        self.create_state.setText(text)

    def copy_path(self):
        from PySide6.QtWidgets import QApplication

        if self.path is not None:
            QApplication.clipboard().setText(str(self.path))

    def look(self):
        found = self.path is not None and self._is_database(self.path)
        if found != self.found:
            self.found = found
            self.completeChanged.emit()
        if found:
            self.timer.stop()
            self.state.setText(tr("The database is saved; continue."))
        elif self.path is not None:
            self.state.setText(tr("Waiting for the database to be saved..."))

    def isComplete(self):
        # Not while creating: the file is visible before its folder is
        # synced and the result is shown.
        return self.found and self.creating_path is None

    def validatePage(self):
        # Checked again: the file may have changed since it was found.
        self.found = self.path is not None and self._is_database(self.path)
        return self.found and self.creating_path is None


class NewApplyPage(QWizardPage):
    """Place the database, run setup, record the database."""

    def __init__(self, apply):
        super().__init__()
        self.setTitle(tr("Setting up the new database"))
        self._apply = apply
        layout = QVBoxLayout(self)
        self.view = _text()
        self.view.setAccessibleName(tr("Output"))
        layout.addWidget(self.view)
        self.started = self.finished = self.succeeded = False
        self.task = Task(self)
        self.task.done.connect(self.applied)

    def initializePage(self):
        if self.started:
            return
        self.started = True
        self.setSubTitle(
            tr(
                "This takes a while; kp-sync asks for the password in its "
                "own window, and whether to record the new database as the "
                "first version."
            )
        )
        # Not a blank page while it runs; the output replaces this.
        self.view.setPlainText(
            tr(
                "Placing the database, then running kp-sync setup and "
                "recording the database. Their output appears here when "
                "they end; if the daemon cannot start, setup stops with "
                "an error rather than waiting."
            )
        )
        wizard = self.wizard()
        wizard.busy(True)
        answers = wizard.profile_page.answers()
        saved = wizard.database_page.path
        apply = self._apply
        self.task.start(lambda: apply(answers, saved))

    def applied(self, result, error):
        self.finished = True
        if error:
            self.succeeded = False
            text = error
        else:
            self.succeeded, text = result
        self.view.setPlainText(text)
        self.setSubTitle(
            tr("The new database is set up.")
            if self.succeeded
            else tr("It is not finished; see what was said.")
        )
        self.wizard().busy(False)
        self.completeChanged.emit()

    def isComplete(self):
        return self.finished


class NewDatabaseWizard(QWizard):
    """A new database and its profile: answers, plan, database, set up.

    Args:
        exists: ``(profile)`` -> whether that profile exists.
        plan: ``(answers)`` -> the plan as text (``CommandError`` when
            it cannot be set up).
        open_keepassxc: Starts KeePassXC.
        is_database: ``(path)`` -> whether a complete database is there.
        apply: ``(answers, saved_path)`` -> ``(succeeded, text)``.
        create: ``(path, password, key_file, name=)`` creates the
            database here (PLAN 28); ``None`` leaves only KeePassXC.
        lock: How to make a key file that is kept encrypted here;
            ``None`` never offers it.
    """

    def __init__(
        self,
        exists,
        plan,
        open_keepassxc,
        is_database,
        apply,
        parent=None,
        *,
        create=None,
        lock: KeyLocking | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("New database"))
        self.setWizardStyle(QWizard.WizardStyle.ClassicStyle)
        self.profile_page = NewProfilePage(exists, lock)
        self.plan_page = NewPlanPage(plan)
        self.database_page = NewDatabasePage(
            open_keepassxc, is_database, create=create
        )
        self.database_page.setCommitPage(True)
        self.database_page.setButtonText(
            QWizard.WizardButton.CommitButton, tr("Set up")
        )
        self.apply_page = NewApplyPage(apply)
        for page in (
            self.profile_page,
            self.plan_page,
            self.database_page,
            self.apply_page,
        ):
            self.addPage(page)
        self._busy = 0
        self.resize(720, 560)

    def back(self):
        if self.currentPage() is self.apply_page:
            return
        super().back()

    def busy(self, busy: bool) -> None:
        # Counted: a creation ending while setup runs must not let
        # Cancel back in (each busy(True) has its own busy(False)).
        self._busy = max(0, self._busy + (1 if busy else -1))
        self.button(QWizard.WizardButton.CancelButton).setEnabled(
            not self._busy
        )

    def reject(self):
        if self._busy:
            return
        self.database_page.timer.stop()
        super().reject()


class AddSessionDialog(QDialog):
    """A named SSH session for this profile: answers, login, save.

    Args:
        defaults: ``mode`` and ``mount_dir`` from ``[sessions]``, and
            ``enabled`` (whether sessions are on).
        check_login: ``(target)`` -> ``(ok, text)``.
        save: ``(NamedSession)`` -> None (``SessionSetupError``).
        daemon_after: ``()`` -> ``None`` when the daemon is idle (then
            **Restart now** is asked), else the sentence to show.
        restart: ``()`` -> the sentence after restarting.
        initial: To edit a session (PLAN 34): its table as the file has
            it; ``name`` is its name.
    """

    def __init__(
        self,
        defaults,
        check_login,
        save,
        daemon_after,
        restart,
        parent=None,
        *,
        initial: dict | None = None,
        name: str = "",
    ):
        super().__init__(parent)
        self.editing = initial is not None
        initial = initial or {}
        self.setWindowTitle(
            tr("Edit the SSH session {name}").format(name=name)
            if self.editing
            else tr("Add an SSH session")
        )
        from PySide6.QtWidgets import QComboBox, QFormLayout

        self._check_login = check_login
        self._save = save
        self._daemon_after = daemon_after
        self._restart = restart
        self.applying = False
        self.saved = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "A named session shares this profile's database with "
                    "another machine over ssh: that machine mounts a "
                    "confined folder holding only a staged copy, through "
                    "a key made for the session. Start and stop it on the "
                    "sessions page. Its ssh runs without a terminal, so "
                    "the login must work without typing: check it here."
                )
            )
        )
        form = QFormLayout()
        self.name = QLineEdit(name)
        self.name.setPlaceholderText("work")
        self.target = QLineEdit(str(initial.get("target", "")))
        self.target.setPlaceholderText("user@host")
        self.mode = QComboBox()
        self.mode.addItem(tr("Read only"), "ro")
        self.mode.addItem(tr("Read and write"), "rw")
        if initial.get("mode", defaults.get("mode")) == "rw":
            self.mode.setCurrentIndex(1)
        self.mount_dir = QLineEdit(str(initial.get("mount_dir", "")))
        self.mount_dir.setPlaceholderText(str(defaults.get("mount_dir") or ""))
        self.unconfined = QCheckBox(
            tr("Unconfined: no bwrap sandbox around its sftp-server")
        )
        self.unconfined.setChecked(initial.get("unconfined") is True)
        for label, field in (
            (tr("Name"), self.name),
            (tr("Remote ([USER@]HOST)"), self.target),
            (tr("Access"), self.mode),
            (tr("Folder on the remote (optional)"), self.mount_dir),
            (tr("Sandbox"), self.unconfined),
        ):
            field.setAccessibleName(label)
            form.addRow(label, field)
        layout.addLayout(form)
        if not defaults.get("enabled"):
            layout.addWidget(
                _label(
                    tr(
                        "Sessions are off for this profile; saving turns "
                        "them on ([sessions] enabled = true)."
                    )
                )
            )
        row = QHBoxLayout()
        self.check = QPushButton(tr("Check login"))
        self.check.clicked.connect(self.check_now)
        row.addWidget(self.check)
        row.addStretch(1)
        layout.addLayout(row)
        self.message = _label("")
        layout.addWidget(self.message)
        layout.addStretch(1)
        self.buttons = QDialogButtonBox()
        self.save = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Save
        )
        self.save.clicked.connect(self.save_now)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        for field in (self.name, self.target):
            field.textChanged.connect(self.update_buttons)
        self.checking = Task(self)
        self.checking.done.connect(self.checked)
        self.saving = Task(self)
        self.saving.done.connect(self.saved_now)
        self.after = Task(self)
        self.after.done.connect(self.daemon_told)
        self.restarting = Task(self)
        self.restarting.done.connect(self.restarted)
        self.update_buttons()
        self.resize(600, 420)

    def session(self):
        from kp_sync.gui.session_setup import NamedSession

        return NamedSession(
            name=self.name.text().strip(),
            target=self.target.text().strip(),
            mode=self.mode.currentData(),
            mount_dir=self.mount_dir.text().strip() or None,
            unconfined=self.unconfined.isChecked(),
        )

    def update_buttons(self) -> None:
        busy = self.applying or self.checking.running
        filled = bool(self.name.text().strip() and self.target.text().strip())
        self.save.setEnabled(filled and not busy and not self.saved)
        self.check.setEnabled(bool(self.target.text().strip()) and not busy)
        self.close_button.setEnabled(not self.applying)
        for field in (
            self.name,
            self.target,
            self.mode,
            self.mount_dir,
            self.unconfined,
        ):
            field.setEnabled(not self.applying and not self.saved)

    def check_now(self) -> None:
        target = self.target.text().strip()
        self.message.setText(tr("Trying ssh..."))
        check = self._check_login
        self.checking.start(lambda: check(target))
        self.update_buttons()

    def checked(self, result, error) -> None:
        self.message.setText(error if error else result[1])
        self.update_buttons()

    def save_now(self) -> None:
        if self.applying or self.saved:
            return
        session = self.session()
        self.applying = True
        self.message.setText(tr("Saving..."))
        save = self._save
        self.saving.start(lambda: save(session))
        self.update_buttons()

    def saved_now(self, _result, error) -> None:
        if error:
            self.applying = False
            self.message.setText(tr("Not saved:") + " " + error)
            self.update_buttons()
            return
        self.saved = True
        self.message.setText(tr("Saved."))
        self.after.start(self._daemon_after)

    def daemon_told(self, sentence, error) -> None:
        if error:
            self._finish(tr("Saved.") + " " + error)
            return
        if sentence is not None:
            self._finish(tr("Saved.") + " " + sentence)
            return
        if not self.confirm_restart():
            from kp_sync.gui.session_setup import LATER

            self._finish(tr("Saved.") + " " + LATER)
            return
        self.message.setText(tr("Saved. Restarting the daemon..."))
        self.restarting.start(self._restart)

    def restarted(self, sentence, error) -> None:
        self._finish(tr("Saved.") + " " + (error or sentence))

    def _finish(self, text: str) -> None:
        self.applying = False
        self.message.setText(text)
        self.update_buttons()

    def confirm_restart(self) -> bool:
        """**Restart now** or later; later is the default."""
        box = QMessageBox(self)
        box.setWindowTitle(self.windowTitle())
        box.setText(
            tr(
                "The daemon is idle. Restart it now so that it uses the "
                "change?"
            )
        )
        now = box.addButton(
            tr("Restart now"), QMessageBox.ButtonRole.AcceptRole
        )
        later = box.addButton(tr("Later"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(later)
        box.exec()
        return box.clickedButton() is now

    def reject(self):
        if self.applying:
            return
        super().reject()


ACTIVE = {"active", "activating", "reloading", "deactivating"}


def _ask(parent, title: str, text: str) -> bool:
    """A question whose default is No."""
    answer = QMessageBox.question(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


class RelayDialog(QDialog):
    """Add or edit one ``[relays.NAME]`` (PLAN 31).

    Args:
        name: The relay's name, or ``""`` for a new one.
        texts: The form's texts for the keys the file sets.
        db_path: ``[access] db_path`` (shared by every relay).
        save: ``(name, texts, db_path)`` -> None or a sentence to add
            to "Saved." (``RelaySetupError``).
    """

    def __init__(self, name, texts, db_path, save, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QComboBox, QFormLayout, QScrollArea

        from kp_sync.gui.relay_setup import FIELDS, default_text

        self.setWindowTitle(
            tr("Edit relay {name}").format(name=name)
            if name
            else tr("Add a relay")
        )
        self._save = save
        self.applying = False
        self.saved = False
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "A relay gives a Windows KeePass the database over HTTPS "
                    "through an intermediary reached by ssh. Empty fields "
                    "keep their default, shown in grey. A running relay "
                    "uses the change after Stop and Start."
                )
            )
        )
        form = QFormLayout()
        self.name = QLineEdit(name)
        self.name.setPlaceholderText("office")
        self.db_path = QLineEdit(db_path or "")
        self.db_path.setPlaceholderText("/vault/pass.kdbx")
        rows = [
            (tr("Name"), self.name),
            (tr("Database URL path (every relay)"), self.db_path),
        ]
        self.fields = {}
        for key, label, kind in FIELDS:
            value = texts.get(key, "")
            if kind in {"bool", "anonymous"}:
                field = QComboBox()
                default = default_text(key)
                field.addItem(
                    tr("Default ({value})").format(value=default), ""
                )
                choices = (
                    ("true", "false") if kind == "bool" else ("ask", "deny")
                )
                for choice in choices:
                    field.addItem(choice, choice)
                index = field.findData(value)
                field.setCurrentIndex(max(index, 0))
            else:
                field = QLineEdit(value)
                field.setPlaceholderText(default_text(key, name or "NAME"))
            self.fields[key] = field
            rows.append((tr(label), field))
        inner = QWidget()
        inner.setLayout(form)
        for label, field in rows:
            field.setAccessibleName(label)
            form.addRow(label, field)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        layout.addWidget(scroll, 1)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox()
        self.save = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Save
        )
        self.save.clicked.connect(self.save_now)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.name.textChanged.connect(self.update_buttons)
        self.saving = Task(self)
        self.saving.done.connect(self.saved_now)
        self.update_buttons()
        self.resize(640, 620)

    def texts(self) -> dict[str, str]:
        texts = {}
        for key, field in self.fields.items():
            if isinstance(field, QLineEdit):
                texts[key] = field.text()
            else:
                texts[key] = field.currentData() or ""
        return texts

    def update_buttons(self) -> None:
        self.save.setEnabled(
            bool(self.name.text().strip())
            and not self.applying
            and not self.saved
        )
        self.close_button.setEnabled(not self.applying)

    def save_now(self) -> None:
        if self.applying or self.saved:
            return
        name = self.name.text().strip()
        texts = self.texts()
        db_path = self.db_path.text().strip()
        self.applying = True
        self.message.setText(tr("Saving..."))
        save = self._save
        self.saving.start(lambda: save(name, texts, db_path))
        self.update_buttons()

    def saved_now(self, _result, error) -> None:
        self.applying = False
        if error:
            self.message.setText(tr("Not saved:") + " " + error)
        else:
            self.saved = True
            text = tr(
                "Saved. A running relay uses the change after Stop and "
                "Start."
            )
            if isinstance(_result, str) and _result:
                text += " " + _result
            self.message.setText(text)
        self.update_buttons()

    def reject(self):
        if self.applying:
            return
        super().reject()


class RelayUserDialog(QDialog):
    """A relay user's name and password: typed twice, or generated.

    A generated password is shown once, with **Copy**, to type in
    KeePass's Open URL dialog. The password is only kept in memory.
    """

    def __init__(self, generate, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QFormLayout

        self.setWindowTitle(tr("Add a relay user"))
        self._generate = generate
        self.result_answer = None
        self.generated = None
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "KeePass for Windows types this user and password in its "
                    "Open URL dialog; it is not the database's password. "
                    "An existing user's password is replaced."
                )
            )
        )
        form = QFormLayout()
        self.name = QLineEdit()
        self.password = QLineEdit()
        self.repeat = QLineEdit()
        for field in (self.password, self.repeat):
            field.setEchoMode(QLineEdit.EchoMode.Password)
        for label, field in (
            (tr("User"), self.name),
            (tr("Password"), self.password),
            (tr("Repeat the password"), self.repeat),
        ):
            field.setAccessibleName(label)
            form.addRow(label, field)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.generate = QPushButton(tr("Generate"))
        self.generate.setAccessibleName(tr("Generate a password"))
        self.generate.clicked.connect(self.generate_now)
        row.addWidget(self.generate)
        self.shown = QLineEdit()
        self.shown.setReadOnly(True)
        self.shown.setAccessibleName(tr("Generated password"))
        self.shown.setVisible(False)
        row.addWidget(self.shown, 1)
        self.copy = QPushButton(tr("Copy"))
        self.copy.setAccessibleName(tr("Copy the generated password"))
        self.copy.setVisible(False)
        self.copy.clicked.connect(self.copy_now)
        row.addWidget(self.copy)
        layout.addLayout(row)
        self.message = _label("")
        layout.addWidget(self.message)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for field in (self.name, self.password, self.repeat):
            field.textChanged.connect(self.update_buttons)
        self.shown.setMinimumWidth(
            self.fontMetrics().horizontalAdvance("M" * 22)
        )
        self.update_buttons()
        self.resize(520, 300)

    def generate_now(self) -> None:
        password = self._generate()
        self.password.setText(password)
        self.repeat.setText(password)
        self.shown.setText(password)
        self.shown.setVisible(True)
        self.copy.setVisible(True)
        self.generated = password
        self.message.setText(
            tr(
                "Copy it now: it is shown only in this window and kp-sync "
                "keeps only its hash."
            )
        )

    def copy_now(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self.shown.text())

    def update_buttons(self) -> None:
        typed = self.password.text()
        if self.generated is not None and typed != self.generated:
            # Typed over: what is shown would not be the password.
            self.generated = None
            self.shown.clear()
            self.shown.setVisible(False)
            self.copy.setVisible(False)
            self.message.setText("")
        same = typed == self.repeat.text()
        ok = bool(self.name.text().strip()) and bool(typed) and same
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(ok)
        if typed and self.repeat.text() and not same:
            self.message.setText(tr("The passwords differ."))
        elif self.message.text() == tr("The passwords differ."):
            self.message.setText("")

    def answer(self) -> tuple[str, str]:
        return self.name.text().strip(), self.password.text()

    def done(self, result):
        # Nothing of the password stays in the widgets once closed.
        answer = self.answer()
        self.generated = None
        super().done(result)
        self.result_answer = answer if result else None
        for field in (self.password, self.repeat, self.shown):
            field.clear()


class RelayUsersDialog(QDialog):
    """The users of a relay's users file: names only; add, remove."""

    def __init__(self, path, read, add, remove, generate, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Relay users"))
        self._read = read
        self._add = add
        self._remove = remove
        self._generate = generate
        self.names: list[str] = []
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Users of {path}. Users with a password can open and "
                    "save from KeePass; a running relay sees changes at once."
                ).format(path=path)
            )
        )
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Relay users"))
        self.list.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.add = QPushButton(tr("Add user..."))
        self.add.clicked.connect(self.add_now)
        row.addWidget(self.add)
        self.remove = QPushButton(tr("Remove user"))
        self.remove.clicked.connect(self.remove_now)
        row.addWidget(self.remove)
        row.addStretch(1)
        layout.addLayout(row)
        self.message = _label("")
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        self.close_button = buttons.button(
            QDialogButtonBox.StandardButton.Close
        )
        layout.addWidget(buttons)
        self.task = Task(self)
        self.task.done.connect(self.finished_task)
        self.reading = Task(self)
        self.reading.done.connect(self.filled)
        self.update_buttons()
        self.resize(480, 400)
        self.load()

    def load(self) -> None:
        if not self.reading.running:
            self.reading.start(self._read)

    def filled(self, names, error) -> None:
        if error:
            self.message.setText(error)
            names = []
        self.names = list(names or ())
        self.list.clear()
        for name in self.names:
            item = QListWidgetItem(name)
            self.list.addItem(item)
        self.update_buttons()

    def selected(self) -> str | None:
        items = self.list.selectedItems()
        return items[0].text() if len(items) == 1 else None

    def update_buttons(self) -> None:
        busy = self.task.running
        self.add.setEnabled(not busy)
        self.remove.setEnabled(not busy and self.selected() is not None)
        self.close_button.setEnabled(not busy)

    def ask_user(self):
        """The new user's name and password, or None."""
        dialog = RelayUserDialog(self._generate, self)
        dialog.exec()
        return dialog.result_answer

    def add_now(self) -> None:
        if self.task.running:
            return
        answer = self.ask_user()
        if answer is None:
            return
        name, password = answer
        if name in self.names and not _ask(
            self,
            tr("Relay users"),
            tr("Replace the password of {name}?").format(name=name),
        ):
            return
        add = self._add
        self.message.setText(tr("Saving {name}...").format(name=name))
        self.task.start(
            lambda: add(name, password)
            or tr("Saved {name}.").format(name=name)
        )
        self.update_buttons()

    def remove_now(self) -> None:
        name = self.selected()
        if name is None or self.task.running:
            return
        if not _ask(
            self,
            tr("Relay users"),
            tr(
                "Remove the user {name}? KeePass can no longer save with it."
            ).format(name=name),
        ):
            return
        remove = self._remove
        self.task.start(
            lambda: remove(name) or tr("Removed {name}.").format(name=name)
        )
        self.update_buttons()

    def finished_task(self, text, error) -> None:
        self.message.setText(error or text)
        self.update_buttons()
        self.load()

    def reject(self):
        if self.task.running:
            return
        super().reject()


class RelayCertificateDialog(QDialog):
    """Create a relay's certificate, or import an existing pair.

    Args:
        name: The relay.
        host: The default host name for a new certificate.
        exists: ``()`` -> whether its certificate or key file exists.
        create: ``(host, days, force)`` -> ``Outcome``.
        import_files: ``(cert, key, force)`` -> ``Outcome``.
    """

    def __init__(self, name, host, exists, create, import_files, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QFormLayout, QRadioButton, QSpinBox

        self.setWindowTitle(tr("Certificate of {name}").format(name=name))
        self._exists = exists
        self._create = create
        self._import = import_files
        self.applying = False
        layout = QVBoxLayout(self)
        self.make = QRadioButton(tr("Create a self-signed certificate"))
        self.make.setChecked(True)
        self.take = QRadioButton(
            tr("Import an existing certificate and key (kp-access's, say)")
        )
        layout.addWidget(self.make)
        form = QFormLayout()
        self.host = QLineEdit(host)
        self.days = QSpinBox()
        self.days.setRange(1, 3650)
        self.days.setValue(825)
        for label, field in (
            (tr("Host name"), self.host),
            (tr("Valid for (days)"), self.days),
        ):
            field.setAccessibleName(label)
            form.addRow(label, field)
        layout.addLayout(form)
        layout.addWidget(self.take)
        form = QFormLayout()
        self.cert = QLineEdit()
        self.key = QLineEdit()
        self.browse = {}
        for label, field in (
            (tr("Certificate (PEM)"), self.cert),
            (tr("Key (PEM, unencrypted)"), self.key),
        ):
            field.setAccessibleName(label)
            row = QHBoxLayout()
            row.addWidget(field, 1)
            button = QPushButton(tr("Browse..."))
            button.setAccessibleName(
                tr("Choose the file: {label}").format(label=label)
            )
            button.clicked.connect(
                lambda _=False, target=field: self.choose(target)
            )
            self.browse[field] = button
            row.addWidget(button)
            form.addRow(label, row)
        layout.addLayout(form)
        layout.addWidget(
            _label(
                tr(
                    "The files are copied, 0600; the originals are left "
                    "alone. A running relay uses the new certificate after "
                    "Stop and Start."
                )
            )
        )
        self.output = _text()
        self.output.setAccessibleName(tr("Certificate result"))
        layout.addWidget(self.output, 1)
        self.buttons = QDialogButtonBox()
        self.apply = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Apply
        )
        self.apply.clicked.connect(self.apply_now)
        self.close_button = self.buttons.addButton(
            QDialogButtonBox.StandardButton.Close
        )
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        for field in (self.host, self.cert, self.key):
            field.textChanged.connect(self.update_buttons)
        self.make.toggled.connect(self.update_buttons)
        self.task = Task(self)
        self.task.done.connect(self.applied)
        self.update_buttons()
        self.resize(600, 480)

    def choose(self, target: QLineEdit) -> None:
        from PySide6.QtWidgets import QFileDialog

        path, _ = QFileDialog.getOpenFileName(
            self, target.accessibleName(), target.text() or str(Path.home())
        )
        if path:
            target.setText(path)

    def update_buttons(self) -> None:
        creating = self.make.isChecked()
        for field in (self.host, self.days):
            field.setEnabled(creating and not self.applying)
        for field in (self.cert, self.key, *self.browse.values()):
            field.setEnabled(not creating and not self.applying)
        filled = (
            bool(self.host.text().strip())
            if creating
            else bool(self.cert.text().strip() and self.key.text().strip())
        )
        self.apply.setEnabled(filled and not self.applying)
        self.close_button.setEnabled(not self.applying)

    def apply_now(self) -> None:
        if self.applying:
            return
        force = False
        if self._exists():
            if not _ask(
                self,
                self.windowTitle(),
                tr(
                    "This relay has a certificate or key already. Replace "
                    "them? Windows then has to trust the new certificate."
                ),
            ):
                return
            force = True
        creating = self.make.isChecked()
        host, days = self.host.text().strip(), self.days.value()
        cert, key = self.cert.text().strip(), self.key.text().strip()
        create, take = self._create, self._import

        def work():
            if creating:
                return create(host, days, force)
            return take(cert, key, force)

        self.applying = True
        self.output.setPlainText(tr("Working..."))
        self.task.start(work)
        self.update_buttons()

    def applied(self, outcome, error) -> None:
        self.applying = False
        if error:
            self.output.setPlainText(error)
        else:
            self.output.setPlainText(
                (outcome.output or "")
                + ("" if outcome.ok else "\n" + tr("Nothing was changed."))
            )
        self.update_buttons()

    def reject(self):
        if self.applying:
            return
        super().reject()


class Wizards:
    """The window's wizards for one profile, running its commands."""

    def __init__(self, config, run_directory=None):
        self.config = config
        self.run_directory = run_directory

    def current_config(self):
        """The profile as its file is now (sessions may have changed);
        the one the window started with when it cannot be read."""
        from kp_sync.config import ConfigError, load_config

        try:
            if self.config.profile:
                return load_config(None, profile=self.config.profile)
            if self.config.source is not None:
                return load_config(self.config.source)
        except (ConfigError, OSError):
            pass
        return self.config

    def read_sessions(self) -> dict:
        from kp_sync.gui import commands

        return commands.sessions(self.current_config(), self.run_directory)

    def start_session(self, name: str):
        from kp_sync.gui import commands

        return commands.start_session(self.config, name)

    def stop_session(self, name: str):
        from kp_sync.gui import commands

        return commands.stop_session(self.config, name)

    def daemon_state(self) -> dict:
        from kp_sync.gui import commands

        return commands.daemon_state(self.config, self.run_directory)

    def daemon_service(self, action: str):
        from kp_sync.gui import commands

        outcome = commands.daemon_service(self.config, action)
        if outcome.returncode:
            raise CommandError(
                outcome.output
                or f"kp-sync service {action} daemon failed "
                f"({outcome.returncode})"
            )
        return outcome

    def daemon_refusals(self):
        from kp_sync.daemon_restart import restart_refusals

        return restart_refusals(self.config, self.run_directory)

    def daemon_log(self) -> str:
        from kp_sync.gui import commands

        return commands.daemon_log(self.config)

    def debug_sync_dialog(self, parent=None) -> DebugSyncDialog:
        from kp_sync.gui import commands

        config = self.config
        directory = self.run_directory
        return DebugSyncDialog(
            lambda: commands.debug_sync(config, directory), parent
        )

    def keepassxc_status(self):
        from kp_sync.gui import commands

        return commands.keepassxc_status(self.current_config())

    def keepassxc_test(self):
        from kp_sync.gui import commands

        return commands.keepassxc_test(self.current_config())

    def keepassxc_disconnect(self):
        from kp_sync.gui import commands

        return commands.keepassxc_disconnect(self.current_config())

    def settings_values(self):
        from kp_sync.gui import settings

        config = self.current_config()
        return settings.scalar_values(config), settings.table_data(config)

    def save_settings_scalars(self, values):
        from kp_sync.gui import settings

        config = self.current_config()
        settings.save_scalars(config, values)
        return settings.after_change(config, self.run_directory)

    def save_settings_record(self, kind, original, name, value, remove=False):
        from kp_sync.gui import settings

        config = self.current_config()
        settings.save_record(
            config, kind, original, name, value, remove=remove
        )
        return settings.after_change(config, self.run_directory)

    def restart_settings_daemon(self):
        from kp_sync.gui import settings

        return settings.restart(self.current_config(), self.run_directory)

    def doctor_report(self, history=False):
        from kp_sync.gui import commands

        return commands.doctor(self.config, history=history)

    def doctor_fix_dialog(self, check: dict, parent=None):
        import shlex

        from kp_sync.gui import commands
        from kp_sync.gui.commands import doctor_fix_arguments

        name = str(check.get("name", ""))
        arguments = doctor_fix_arguments(name)
        if arguments is None:
            raise CommandError(f"no automatic fix is available for {name}")
        command = shlex.join(commands.argv(self.config, *arguments))
        config = self.config
        return DoctorFixDialog(
            check, command, lambda: commands.doctor_fix(config, name), parent
        )

    def read_history(self):
        from kp_sync.gui import commands

        return commands.history(self.config)

    def preview_restore(self, source: str, value: str, mode: str = "merge"):
        from kp_sync.gui import commands

        return commands.restore_preview(self.config, source, value, mode)

    def restore_dialog(
        self, source: str, value: str, mode: str, label: str, parent=None
    ) -> RestoreDialog:
        from kp_sync.gui import commands

        config = self.config
        return RestoreDialog(
            source,
            label,
            lambda: commands.restore(config, source, value, mode),
            parent,
        )

    def cleanup_preview(self):
        from kp_sync.gui import commands

        return commands.cleanup_preview(self.config)

    def cleanup_apply_dialog(
        self, scope: str, label: str, parent=None
    ) -> MaintenanceApplyDialog:
        from kp_sync.gui import commands

        config = self.config
        return MaintenanceApplyDialog(
            tr("Clean up {scope}").format(scope=scope),
            label,
            lambda: commands.cleanup_apply(config, scope),
            parent,
        )

    def repair_history_preview(self):
        from kp_sync.gui import commands

        return commands.repair_history_preview(self.config)

    def repair_history_apply_dialog(
        self, label: str, parent=None
    ) -> MaintenanceApplyDialog:
        from kp_sync.gui import commands

        config = self.config
        return MaintenanceApplyDialog(
            tr("Repair history"),
            label,
            lambda: commands.repair_history_apply(config),
            parent,
        )

    def upgrade_check(self):
        from kp_sync.gui import commands

        return commands.upgrade_check(self.config)

    def upgrade_dialog(
        self, version: str, sha256: str | None, parent=None
    ) -> UpgradeDialog:
        from kp_sync.gui import commands

        config = self.config
        return UpgradeDialog(
            version,
            lambda: commands.upgrade_apply(config, version, sha256),
            self.restart_window,
            parent,
        )

    def restart_window(self) -> None:
        from kp_sync.gui import commands

        commands.restart_window(self.config)

    def session_defaults(self) -> dict:
        settings = self.current_config().sessions
        return {
            "mode": settings.get("default_mode", "ro"),
            "mount_dir": settings.get("mount_dir"),
            "enabled": bool(settings.get("enabled")),
        }

    def add_session_dialog(self, parent=None) -> AddSessionDialog:
        from kp_sync.gui import session_setup as setup

        def save(session):
            setup.add_session(self.current_config(), session)

        return AddSessionDialog(
            self.session_defaults(),
            setup.check_login,
            save,
            lambda: setup.daemon_after_change(self.config, self.run_directory),
            lambda: setup.restart_daemon(self.config, self.run_directory),
            parent,
        )

    def edit_session_dialog(self, row, parent=None) -> AddSessionDialog:
        """PLAN 34: change a named session; renaming one that runs is
        refused."""
        from kp_sync.gui import session_setup as setup
        from kp_sync.services import ServiceError, _state, service_unit

        original = dict(row.get("written") or {})
        name = row["name"]

        def save(session):
            config = self.current_config()
            if session.name != name:
                try:
                    state = _state(service_unit(config, "ssh-session", name))
                except ServiceError as exc:
                    raise SessionSetupError(str(exc)) from exc
                if state in ACTIVE:
                    raise SessionSetupError(f"stop the session {name} first")
            setup.edit_session(config, name, original, session)

        return AddSessionDialog(
            self.session_defaults(),
            setup.check_login,
            save,
            lambda: setup.daemon_after_change(self.config, self.run_directory),
            lambda: setup.restart_daemon(self.config, self.run_directory),
            parent,
            initial=original,
            name=name,
        )

    def remove_session(self, name: str) -> str:
        from kp_sync.gui import session_setup as setup

        setup.remove_session(self.current_config(), name)
        after = setup.daemon_after_change(self.config, self.run_directory)
        # Removing needs no restart now: the daemon never starts a
        # named session by itself.
        return f"Removed {name}. " + (
            after
            if after is not None
            else "The daemon forgets it when it next restarts."
        )

    def read_relays(self) -> list[dict]:
        from kp_sync.gui import relay_setup

        return relay_setup.relays(self.current_config())

    def relay_service(self, action: str, name: str):
        from kp_sync.gui import commands

        return commands.relay_service(self.config, action, name)

    def relay_check(self, name: str):
        from kp_sync.gui import commands

        return commands.relay_check(self.config, name)

    def relay_log(self, name: str) -> str:
        from kp_sync.gui import commands

        return commands.relay_log(self.current_config(), name)

    def _relay_stopped(self, config, name: str) -> None:
        """Refuse while the relay's unit runs (asked again now)."""
        from kp_sync.services import ServiceError, _state, service_unit

        try:
            state = _state(service_unit(config, "relay", name))
        except ServiceError as exc:
            raise RelaySetupError(str(exc)) from exc
        if state in ACTIVE:
            raise RelaySetupError(f"stop the relay {name} first")

    def relay_dialog(self, row=None, parent=None) -> RelayDialog:
        """Add a relay (``row`` None) or edit the one ``row`` shows."""
        from kp_sync.gui import relay_setup as setup

        config = self.current_config()
        written = dict(row["written"]) if row else {}
        shown_db_path = config.access.get("db_path") or ""

        def save(name, texts, db_path):
            options = setup.form_options(texts)
            current = self.current_config()
            if db_path == shown_db_path:
                # Unchanged here: never write back what this window
                # showed over a change made elsewhere meanwhile.
                db_path = None
            if row is None:
                setup.add_relay(current, name, options, db_path)
                return self._relay_entry(current)
            if name != row["name"]:
                self._relay_stopped(current, row["name"])
            setup.edit_relay(
                current,
                row["name"],
                written,
                options,
                new_name=name,
                db_path=db_path,
            )
            return self._relay_entry(current)

        return RelayDialog(
            row["name"] if row else "",
            setup.option_texts(written),
            config.access.get("db_path") or "",
            save,
            parent,
        )

    def gui_entries(self) -> dict:
        """Which of this profile's window entries exist (PLAN 38)."""
        from kp_sync.desktop_entries import gui_entries

        return gui_entries(self.config)

    def set_gui_entry(self, kind: str, on: bool) -> str:
        """Write or remove the window's ``menu`` or ``autostart`` entry
        for this user and profile."""
        from kp_sync import desktop_entries
        from kp_sync.sessions.session import kp_sync_executable

        if on:
            desktop_entries.install_gui(
                self.config, executable=kp_sync_executable(), kinds=(kind,)
            )
        else:
            desktop_entries.uninstall_gui(self.config, kinds=(kind,))
        return {
            ("menu", True): "The applications menu shows this profile's "
            "window.",
            ("menu", False): "The applications menu no longer shows this "
            "profile's window.",
            ("autostart", True): "This profile's window starts in the tray "
            "with the desktop session.",
            ("autostart", False): "This profile's window no longer starts "
            "with the desktop session.",
        }[(kind, bool(on))]

    def _relay_entry(self, before) -> str | None:
        """Keep the relays' login entry in step with the profile just
        saved (PLAN 39); a sentence when it changed or failed.

        ``before`` is the profile before the change: an entry turned
        off in the desktop's settings stays off, unless a relay was
        now marked to start at login.
        """
        from kp_sync.desktop_entries import autostart_relays, sync_relay_entry
        from kp_sync.integration import InstallError
        from kp_sync.sessions.session import SessionError, kp_sync_executable

        try:
            config = self.current_config()
            outcome = sync_relay_entry(
                config,
                executable=kp_sync_executable(),
                keep_switches=len(autostart_relays(config))
                <= len(autostart_relays(before)),
            )
        except (InstallError, SessionError, OSError) as exc:
            return (
                f"The login entry was not updated ({exc}); run kp-sync "
                "service install relays."
            )
        return {
            "written": "Relays marked to start at login start with the "
            "desktop session.",
            "off": "The desktop's settings keep the relays from starting "
            "at login.",
            "removed": "No relay starts at login any more.",
        }.get(outcome)

    def remove_relay(self, row) -> str:
        from kp_sync.gui import relay_setup as setup

        config = self.current_config()
        self._relay_stopped(config, row["name"])
        setup.remove_relay(config, row["name"], dict(row["written"]))
        text = (
            f"Removed {row['name']}. Its certificate, key and users file "
            "are kept."
        )
        entry = self._relay_entry(config)
        return f"{text} {entry}" if entry else text

    def allow_relay_host(self, row, peer: str) -> str:
        """Add ``peer`` to the relay's ``allowed_hosts`` (PLAN 40)."""
        from kp_sync.gui import relay_setup as setup

        config = self.current_config()
        setup.allow_host(config, row["name"], dict(row["written"]), peer)
        if row.get("state") in ACTIVE:
            return (
                f"Allowed {peer} for {row['name']}; stop and start the relay "
                "to apply it."
            )
        return f"Allowed {peer} for {row['name']}."

    def relay_users_dialog(self, row, parent=None) -> RelayUsersDialog:
        from kp_sync.gui import relay_setup as setup

        path = row["users_file"]
        return RelayUsersDialog(
            path,
            lambda: setup.user_names(path),
            lambda name, password: setup.add_user(path, name, password),
            lambda name: setup.remove_user(path, name),
            setup.generate_password,
            parent,
        )

    def relay_certificate_dialog(
        self, row, parent=None
    ) -> RelayCertificateDialog:
        import os

        from kp_sync.gui import commands

        config = self.config
        name = row["name"]

        def exists():
            settings = self.current_config().relays.get(name) or {}
            return any(
                os.path.lexists(settings[key])
                for key in ("tls_cert", "tls_key")
                if key in settings
            )

        host = row["host"].rpartition("@")[2]
        return RelayCertificateDialog(
            name,
            host,
            exists,
            lambda host, days, force: commands.relay_cert(
                config, name, hostname=host, days=days, force=force
            ),
            lambda cert, key, force: commands.relay_cert(
                config, name, files=(cert, key), force=force
            ),
            parent,
        )

    def end_session(self, session_id: str):
        from kp_sync.gui import commands

        return commands.end_session(self.config, session_id)

    def self_test_dialog(self, parent=None) -> SessionSelfTestDialog:
        from kp_sync.gui import commands

        config = self.config
        return SessionSelfTestDialog(
            lambda: commands.session_self_test(config), parent
        )

    def new_database_wizard(self, parent=None) -> NewDatabaseWizard:
        from kp_sync.gui import commands

        return NewDatabaseWizard(
            commands.profile_exists,
            commands.new_database_plan,
            commands.open_keepassxc,
            commands.is_database,
            commands.new_database_apply,
            parent,
            create=commands.create_database_here,
            lock=KeyLocking(
                commands.can_lock_key_file,
                commands.removable_drives,
                commands.create_locked_key,
            ),
        )

    def join_database_dialog(self, parent=None) -> JoinDatabaseDialog:
        from kp_sync.gui import commands

        return JoinDatabaseDialog(
            commands.join_database_plan, commands.join_database_apply, parent
        )

    def profile_names(self) -> list[str | None]:
        from kp_sync.gui import commands

        return commands.profiles()

    def open_profile(self, profile: str | None) -> None:
        from kp_sync.gui import commands

        commands.open_profile(profile)

    def retire_sessions_dialog(self, parent=None) -> RetireSessionsDialog:
        from kp_sync.gui import commands

        config = self.config
        return RetireSessionsDialog(
            lambda: commands.retire_session_preview(config),
            lambda identity: commands.retire_session(config, identity),
            parent,
        )

    def drive_wizard(self, parent=None) -> DriveWizard:
        from kp_sync.gui import commands

        config = self.config
        return DriveWizard(
            commands.removable_drives,
            lambda mount, name, rclone, key: commands.drive_setup_preview(
                config, mount, name, rclone=rclone, key_file=key
            ),
            lambda mount, name, rclone, key: commands.drive_setup(
                config, mount, name, rclone=rclone, key_file=key
            ),
            parent,
        )

    def this_hub(self) -> str:
        """This machine's hub identity: never retired from here."""
        from kp_sync.host_identity import hub_identity

        return hub_identity(self.config)

    def retire_copy_dialog(
        self, identity: str, parent=None
    ) -> RetireCopyDialog:
        from kp_sync.gui import commands

        config = self.config
        return RetireCopyDialog(
            identity,
            lambda identity: commands.retire_copy_preview(config, identity),
            lambda identity: commands.retire_copy(config, identity),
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
            lambda drive, identity, keep, bundles: commands.retire(
                config, drive, identity, keep_device=keep, bundles=bundles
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


class JoinDatabaseDialog(QDialog):
    """Set up a profile for a database that already exists elsewhere."""

    def __init__(self, plan, apply, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Join an existing database"))
        self._plan = plan
        self._apply = apply
        self.applying = False
        self.ready = False
        # The answers the preview shown is for; Set up applies them.
        self.planned = None
        self.previewed_answers = None
        layout = QVBoxLayout(self)
        layout.addWidget(
            _label(
                tr(
                    "Create this machine's profile and run its first sync. "
                    "The database and cloud folder must already exist; "
                    "KeePassXC is not opened and no database is created."
                )
            )
        )
        from PySide6.QtWidgets import QFormLayout

        form = QFormLayout()
        self.profile = QLineEdit()
        self.remote = QLineEdit()
        self.remote.setPlaceholderText("GoogleDrive:kp")
        self.key = KeyFileField("~/data/Personal/pass.keyx", creatable=False)
        self.key_file = self.key.edit
        self.key.changed.connect(self.changed)
        self.drive_dir = QLineEdit("kp")
        self.history_dir = QLineEdit("kp-sync")
        self.hub = QLineEdit()
        self.hub.setPlaceholderText(tr("blank: keep the hub in RAM"))
        self.rclone_config = QLineEdit()
        self.rclone_config.setPlaceholderText(tr("rclone's own (optional)"))
        for label, field in (
            (tr("Profile name"), self.profile),
            (tr("Existing cloud folder"), self.remote),
            (tr("Key file"), self.key),
            (tr("Persistent hub (.kdbx, optional)"), self.hub),
            (tr("Folder on key drives"), self.drive_dir),
            (tr("History folder"), self.history_dir),
            (tr("rclone configuration"), self.rclone_config),
        ):
            if field is self.key:
                form.addRow(label, field)
                continue
            field.setAccessibleName(label)
            field.textChanged.connect(self.changed)
            form.addRow(label, field)
        layout.addLayout(form)
        self.output = _text()
        self.output.setAccessibleName(tr("Join setup plan"))
        layout.addWidget(self.output)
        buttons = QDialogButtonBox()
        self.preview = buttons.addButton(
            tr("Preview"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.preview.clicked.connect(self.preview_now)
        self.apply_button = buttons.addButton(
            tr("Set up"), QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.apply_button.setAutoDefault(False)
        self.apply_button.clicked.connect(self.confirm_and_apply)
        self.close_button = buttons.addButton(
            QDialogButtonBox.StandardButton.Cancel
        )
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.planning = Task(self)
        self.planning.done.connect(self.previewed)
        self.acting = Task(self)
        self.acting.done.connect(self.applied)
        self.changed()
        self.resize(720, 620)

    def answers(self):
        from kp_sync.gui.commands import NewDatabase

        return NewDatabase(
            profile=self.profile.text().strip(),
            remote=self.remote.text().strip(),
            key_file=self.key.value(),
            drive_dir=self.drive_dir.text().strip(),
            history_dir=self.history_dir.text().strip(),
            hub=self.hub.text().strip() or None,
            rclone_config=self.rclone_config.text().strip() or None,
            desktop=False,
        )

    def can_preview(self) -> bool:
        """Not applying, and every required field filled."""
        return (
            not self.applying
            and bool(self.profile.text().strip())
            and bool(self.remote.text().strip())
            and self.key.complete()
            and bool(self.drive_dir.text().strip())
            and bool(self.history_dir.text().strip())
        )

    def changed(self) -> None:
        self.ready = False
        self.output.clear()
        self.preview.setEnabled(self.can_preview())
        self.apply_button.setEnabled(False)

    def preview_now(self) -> None:
        if self.applying or self.planning.running:
            return
        plan = self._plan
        answers = self.answers()
        self.planned = answers
        self.output.setPlainText(tr("Building the setup preview..."))
        self.planning.start(lambda: plan(answers))
        self.preview.setEnabled(False)

    def previewed(self, text, error) -> None:
        # A required field may have been cleared while it ran.
        self.preview.setEnabled(self.can_preview())
        if self.planned != self.answers():
            # A field changed while it ran: not a preview of these.
            self.ready = False
            self.previewed_answers = None
            self.output.setPlainText(
                tr("The answers changed during the preview; preview again.")
            )
            self.apply_button.setEnabled(False)
            return
        self.output.setPlainText(error if error else str(text))
        self.ready = error is None
        self.previewed_answers = self.planned if self.ready else None
        self.apply_button.setEnabled(self.ready)

    def confirm(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("Join an existing database"),
            tr(
                "Create this profile, install and start its daemon units, "
                "and run the first sync? Desktop entries are left alone."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_and_apply(self) -> None:
        if (
            not self.ready
            or self.applying
            or self.previewed_answers != self.answers()
            or not self.confirm()
        ):
            return
        self.applying = True
        for widget in (
            self.preview,
            self.apply_button,
            self.close_button,
            self.profile,
            self.remote,
            self.key,
            self.drive_dir,
            self.history_dir,
            self.hub,
            self.rclone_config,
        ):
            widget.setEnabled(False)
        apply = self._apply
        answers = self.previewed_answers
        self.output.setPlainText(tr("Setting up the profile..."))
        self.acting.start(lambda: apply(answers))

    def applied(self, outcome, error) -> None:
        self.applying = False
        self.close_button.setEnabled(True)
        self.output.setPlainText(
            error if error else (outcome.output or tr("Done."))
        )

    def reject(self):
        if self.applying:
            return
        super().reject()
