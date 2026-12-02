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
from pathlib import Path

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


class NewProfilePage(QWizardPage):
    """Profile name, cloud folder, folders, key file and hub."""

    def __init__(self, exists):
        super().__init__()
        self.setTitle(tr("A new database"))
        self.setSubTitle(
            tr(
                "A new database gets its own profile and its own places: "
                "never the cloud, history or drive folder of another "
                "database. KeePassXC creates the database in a later step."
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
        self.key_file = QLineEdit()
        self.key_file.setPlaceholderText("~/data/work.keyx")
        self.rclone_config = QLineEdit()
        self.rclone_config.setPlaceholderText(tr("rclone's own (optional)"))
        for label, field in (
            (tr("Profile name"), self.profile),
            (tr("Cloud folder (rclone REMOTE:PATH)"), self.remote),
            (tr("Folder on key drives"), self.drive_dir),
            (tr("History folder"), self.history_dir),
            (tr("Key file"), self.key_file),
            (tr("rclone configuration"), self.rclone_config),
        ):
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

    def answers(self):
        from kp_sync.gui.commands import NewDatabase

        return NewDatabase(
            profile=self.profile.text().strip(),
            remote=self.remote.text().strip(),
            key_file=self.key_file.text().strip(),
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
                answers.key_file,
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


class NewDatabasePage(QWizardPage):
    """KeePassXC creates the database; the page waits for the file."""

    def __init__(self, open_keepassxc, is_database, *, interval=1000):
        super().__init__()
        self.setTitle(tr("Create the database in KeePassXC"))
        self._open = open_keepassxc
        self._is_database = is_database
        from PySide6.QtCore import QTimer

        layout = QVBoxLayout(self)
        self.steps = _label("")
        layout.addWidget(self.steps)
        row = QHBoxLayout()
        self.open = QPushButton(tr("Open KeePassXC"))
        self.open.clicked.connect(self.start_keepassxc)
        row.addWidget(self.open)
        self.copy = QPushButton(tr("Copy the file name"))
        self.copy.clicked.connect(self.copy_path)
        row.addWidget(self.copy)
        row.addStretch(1)
        layout.addLayout(row)
        self.state = _label("")
        layout.addWidget(self.state)
        layout.addStretch(1)
        self.path = None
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
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.steps.setText(
            tr(
                "In KeePassXC choose Database, New database. Give it a "
                "password, and add the key file {key} (KeePassXC can "
                "create it). Save it as:\n\n{path}\n\nThen close it in "
                "KeePassXC (Database, Close database): once set up, it "
                "is opened through kp-sync. This window never asks for "
                "the password; the first sync asks in kp-sync's own "
                "password window, to check the database."
            ).format(key=answers.key_file, path=self.path)
        )
        self.found = False
        self.look()
        self.timer.start()

    def cleanupPage(self):
        self.timer.stop()

    def start_keepassxc(self):
        try:
            self._open()
        except CommandError as exc:
            self.state.setText(str(exc))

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
        return self.found

    def validatePage(self):
        # Checked again: the file may have changed since it was found.
        self.found = self.path is not None and self._is_database(self.path)
        return self.found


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
    """A new database and its profile: answers, plan, KeePassXC, set up.

    Args:
        exists: ``(profile)`` -> whether that profile exists.
        plan: ``(answers)`` -> the plan as text (``CommandError`` when
            it cannot be set up).
        open_keepassxc: Starts KeePassXC.
        is_database: ``(path)`` -> whether a complete database is there.
        apply: ``(answers, saved_path)`` -> ``(succeeded, text)``.
    """

    def __init__(
        self, exists, plan, open_keepassxc, is_database, apply, parent=None
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("New database"))
        self.setWizardStyle(QWizard.WizardStyle.ClassicStyle)
        self.profile_page = NewProfilePage(exists)
        self.plan_page = NewPlanPage(plan)
        self.database_page = NewDatabasePage(open_keepassxc, is_database)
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
        self._busy = False
        self.resize(720, 560)

    def back(self):
        if self.currentPage() is self.apply_page:
            return
        super().back()

    def busy(self, busy: bool) -> None:
        self._busy = busy
        self.button(QWizard.WizardButton.CancelButton).setEnabled(not busy)

    def reject(self):
        if self._busy:
            return
        self.database_page.timer.stop()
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

    def end_session(self, session_id: str):
        from kp_sync.gui import commands

        return commands.end_session(self.config, session_id)

    def new_database_wizard(self, parent=None) -> NewDatabaseWizard:
        from kp_sync.gui import commands

        return NewDatabaseWizard(
            commands.profile_exists,
            commands.new_database_plan,
            commands.open_keepassxc,
            commands.is_database,
            commands.new_database_apply,
            parent,
        )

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
