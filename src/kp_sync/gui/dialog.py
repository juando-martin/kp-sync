# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The hidden ``kp-sync gui-dialog`` helper: one question, then exit.

Reads one JSON request on stdin (see :mod:`kp_sync.gui.protocol`),
shows one Qt window and writes one JSON answer on stdout. It reads no
profile, configuration, keyring or socket. Closing a window, Escape and
the request's timeout answer ``null``, which the caller treats as
"defer". Exit statuses: 0 answer written, 2 invalid request, 3 Qt
unavailable. Nothing it receives is logged.
"""

import json
import os
import sys
from typing import TextIO

from kp_sync.gui.protocol import (
    EXIT_INVALID,
    EXIT_UNAVAILABLE,
    MAX_REQUEST,
    RequestError,
    parse_request,
    timer_milliseconds,
)


def _forms():
    """Build the dialog classes; Qt is imported only here."""
    from PySide6.QtCore import QCoreApplication, Qt, QTimer
    from PySide6.QtWidgets import (
        QDialog,
        QDialogButtonBox,
        QFileDialog,
        QLabel,
        QLineEdit,
        QListWidget,
        QProgressBar,
        QStyle,
        QVBoxLayout,
    )

    from kp_sync.gui.style import icon

    def tr(text):
        return QCoreApplication.translate("Dialog", text)

    class Question(QDialog):
        """A prompt and buttons; any rejection answers ``None``."""

        def __init__(self, request, title):
            super().__init__()
            self.answer = None
            self.setWindowTitle(title)
            self.setMinimumWidth(420)
            self.layout_ = QVBoxLayout(self)
            label = QLabel(str(request.get("prompt", "")))
            # Prompts quote database content: never rich text or links.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            self.layout_.addWidget(label)
            self.timer = QTimer(self)
            self.timer.setSingleShot(True)
            self.timer.timeout.connect(self.reject)
            timeout = request.get("timeout")
            if timeout:
                self.timer.start(timer_milliseconds(timeout))

        def buttons(self, *pairs):
            box = QDialogButtonBox()
            for text, role, value in pairs:
                button = box.addButton(text, role)
                button.clicked.connect(
                    lambda _checked=False, value=value: self.finish(value)
                )
            self.layout_.addWidget(box)
            return box

        def finish(self, value):
            self.answer = value
            self.accept()

        def reject(self):
            self.answer = None
            super().reject()

        def done(self, result):
            self.timer.stop()
            super().done(result)

    class Confirm(Question):
        def __init__(self, request):
            super().__init__(request, tr("KeePass sync"))
            box = self.buttons(
                (tr("Yes"), QDialogButtonBox.ButtonRole.YesRole, True),
                (tr("No"), QDialogButtonBox.ButtonRole.NoRole, False),
            )
            default = bool(request.get("default", False))
            for button in box.buttons():
                button.setDefault(
                    box.buttonRole(button)
                    == (
                        QDialogButtonBox.ButtonRole.YesRole
                        if default
                        else QDialogButtonBox.ButtonRole.NoRole
                    )
                )

    class Warn(Question):
        def __init__(self, request):
            super().__init__(request, tr("KeePass sync: warning"))
            self.setWindowIcon(
                icon(
                    "dialog-warning",
                    QStyle.StandardPixmap.SP_MessageBoxWarning,
                )
            )
            self.buttons(
                (tr("OK"), QDialogButtonBox.ButtonRole.AcceptRole, None)
            )

    class Choose(Question):
        def __init__(self, request):
            super().__init__(request, tr("KeePass sync: choose"))
            self.options = list(request["options"])
            self.list = QListWidget()
            self.list.addItems(self.options)
            self.list.setCurrentRow(0)
            self.list.itemDoubleClicked.connect(lambda _item: self.pick())
            self.layout_.insertWidget(1, self.list)
            box = QDialogButtonBox()
            ok = box.addButton(QDialogButtonBox.StandardButton.Ok)
            cancel = box.addButton(QDialogButtonBox.StandardButton.Cancel)
            ok.clicked.connect(self.pick)
            cancel.clicked.connect(self.reject)
            self.layout_.addWidget(box)

        def pick(self):
            row = self.list.currentRow()
            if 0 <= row < len(self.options):
                self.finish(self.options[row])

    class Password(Question):
        def __init__(self, request):
            super().__init__(request, tr("KeePass sync: password"))
            self.field = QLineEdit()
            self.field.setEchoMode(QLineEdit.EchoMode.Password)
            self.field.setAccessibleName(tr("Password"))
            self.layout_.insertWidget(1, self.field)
            box = QDialogButtonBox()
            ok = box.addButton(QDialogButtonBox.StandardButton.Ok)
            cancel = box.addButton(QDialogButtonBox.StandardButton.Cancel)
            ok.setDefault(True)
            ok.clicked.connect(lambda: self.finish(self.field.text() or None))
            cancel.clicked.connect(self.reject)
            self.layout_.addWidget(box)

        def done(self, result):
            # The typed text leaves only through the answer.
            super().done(result)
            self.field.clear()

    class FilePath(QFileDialog):
        def __init__(self, request):
            super().__init__(None, str(request.get("prompt", "")))
            self.answer = None
            self.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            self.setFileMode(QFileDialog.FileMode.ExistingFile)
            self.timer = QTimer(self)
            self.timer.setSingleShot(True)
            self.timer.timeout.connect(self.reject)
            timeout = request.get("timeout")
            if timeout:
                self.timer.start(timer_milliseconds(timeout))

        def accept(self):
            files = self.selectedFiles()
            self.answer = files[0] if files else None
            super().accept()

        def reject(self):
            self.answer = None
            super().reject()

        def done(self, result):
            self.timer.stop()
            super().done(result)

    class Progress(Question):
        """Synchronization is running; **Hide** closes only this window.

        It asks nothing and answers ``None``. The daemon ends it when
        the sync ends; it also closes when the process that started it
        (the request's ``parent``) is no longer its parent, so a killed
        daemon leaves no window behind, however early it died.
        """

        #: Milliseconds between checks of the starting process.
        WATCH = 1000

        def __init__(self, request):
            super().__init__(request, tr("KeePass synchronization"))
            bar = QProgressBar()
            bar.setRange(0, 0)
            bar.setTextVisible(False)
            bar.setAccessibleName(tr("Synchronizing"))
            self.layout_.addWidget(bar)
            box = QDialogButtonBox()
            hide = box.addButton(
                tr("Hide"), QDialogButtonBox.ButtonRole.RejectRole
            )
            hide.setAutoDefault(False)
            hide.clicked.connect(self.reject)
            self.layout_.addWidget(box)
            self.parent_pid = request.get("parent") or os.getppid()
            self.watch = QTimer(self)
            self.watch.timeout.connect(self.check_parent)
            self.watch.start(self.WATCH)

        def check_parent(self):
            if os.getppid() != self.parent_pid:
                self.reject()

        def done(self, result):
            self.watch.stop()
            super().done(result)

    return {
        "progress": Progress,
        "confirm": Confirm,
        "warn": Warn,
        "choose": Choose,
        "password": Password,
        "file_path": FilePath,
    }


def build_window(request: dict):
    """The window for a parsed request; its ``answer`` is the result.

    Needs a ``QApplication``.
    """
    if request["operation"] == "review":
        from kp_sync.gui.review import ReviewDialog

        return ReviewDialog(
            request["conflicts"], timeout=request.get("timeout")
        )
    return _forms()[request["operation"]](request)


def _application():
    from PySide6.QtWidgets import QApplication

    from kp_sync.gui.style import apply_style

    app = QApplication.instance()
    if app is None:
        app = QApplication(["kp-sync"])
        app.setApplicationName("kp-sync")
        app.setDesktopFileName("kp-sync")
        apply_style(app)
    return app


def _start() -> int:
    """Start Qt; the exit status is not 0 when it cannot be loaded."""
    try:
        _application()
    except ImportError as exc:
        # Also a system library that PySide6 needs; the text names it.
        print(f"ERROR: PySide6 cannot be loaded: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    return 0


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Answer one request; see the module documentation.

    Args:
        argv: Arguments after ``gui-dialog``: none, or ``--check``,
            which only starts Qt, without a request or a window.
        stdin: Request stream (default ``sys.stdin``).
        stdout: Answer stream (default ``sys.stdout``).
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    check = argv == ["--check"]
    if argv and not check:
        print("ERROR: gui-dialog takes no arguments", file=sys.stderr)
        return EXIT_INVALID
    if check:
        return _start()
    try:
        request = parse_request(stdin.read(MAX_REQUEST + 1))
    except RequestError as exc:
        # The message names the problem, never the request's content.
        print(f"ERROR: invalid dialog request: {exc}", file=sys.stderr)
        return EXIT_INVALID
    status = _start()
    if status:
        return status
    window = build_window(request)
    window.exec()
    answer = window.answer
    stdout.write(json.dumps(answer, ensure_ascii=True) + "\n")
    stdout.flush()
    return 0
