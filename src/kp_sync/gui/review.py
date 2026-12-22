# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The conflict review window.

One row per conflicting field, grouped by entry or group, with the base,
hub and other values side by side; each value is a radio button that
keeps it. Protected values show as dots until **Show protected values**
is checked. Only **Apply** answers; closing, Escape, **Defer** and the
timeout leave the dialog's ``answer`` as ``None`` (defer).
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QRadioButton,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from kp_sync.gui.protocol import SIDES, timer_milliseconds
from kp_sync.gui.style import icon

MASK = "•" * 8
MAX_LINES = 20
MAX_CHARACTERS = 2000


def tr(text: str) -> str:
    """Translate ``text`` in the review's context (English only)."""
    return QCoreApplication.translate("ReviewDialog", text)


def _split_label(row: dict[str, object]) -> tuple[str, str]:
    """The row's entry or group and its field.

    The merge sends them apart; older conflicts only have a label.
    """
    if "field" in row:
        return str(row.get("where", "")), str(row["field"])
    label = str(row["label"])
    group, separator, field = label.partition(": ")
    return (group, field) if separator else ("", label)


def _clip(value: str) -> str:
    if not value:
        return tr("(empty)")
    lines = value[:MAX_CHARACTERS].splitlines() or [""]
    clipped = "\n".join(lines[:MAX_LINES])
    if len(lines) > MAX_LINES or len(value) > MAX_CHARACTERS:
        clipped += "\n…"
    return clipped


class ReviewDialog(QDialog):
    """Ask which value to keep for each conflicting field.

    Args:
        conflicts: Rows from :func:`kp_sync.gui.protocol.conflict_rows`.
        timeout: Seconds before the window defers by itself, if any.
    """

    def __init__(self, conflicts, *, timeout=None, parent=None) -> None:
        super().__init__(parent)
        self.conflicts = list(conflicts)
        self.answer: dict[str, str] | None = None
        self.radios: dict[str, dict[str, QRadioButton]] = {}
        self.groups: dict[str, QButtonGroup] = {}
        self.items: dict[str, QTreeWidgetItem] = {}
        self.setWindowTitle(tr("KeePass sync: review conflicts"))
        self.resize(960, 560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            tr(
                "The same fields were changed differently on this machine "
                "(hub) and in another copy. Choose the value to keep for "
                "each one. Nothing is written until you press Apply; "
                "Defer leaves every copy as it is and asks again later."
            )
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(intro)

        self.tree = QTreeWidget()
        self.tree.setAccessibleName(tr("Conflicting fields"))
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(
            [
                tr("Field"),
                tr("Base (common ancestor)"),
                tr("This machine (hub)"),
                tr("Other copy"),
            ]
        )
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(0, 200)
        parents: dict[str, QTreeWidgetItem] = {}
        for row in self.conflicts:
            group, field = _split_label(row)
            parent = parents.get(group)
            if parent is None:
                parent = QTreeWidgetItem(self.tree, [group or tr("Fields")])
                parent.setFirstColumnSpanned(True)
                font = parent.font(0)
                font.setBold(True)
                parent.setFont(0, font)
                parents[group] = parent
            item = QTreeWidgetItem(parent, [field])
            identifier = str(row["id"])
            self.items[identifier] = item
            buttons = QButtonGroup(self)
            buttons.setExclusive(True)
            self.groups[identifier] = buttons
            self.radios[identifier] = {}
            for column, side in enumerate(("base", "hub", "other"), 1):
                radio = QRadioButton()
                radio.setAccessibleName(f"{field}: {side}")
                buttons.addButton(radio)
                self.radios[identifier][side] = radio
                self.tree.setItemWidget(item, column, radio)
            self.radios[identifier]["hub"].setChecked(True)
        self.tree.expandAll()
        layout.addWidget(self.tree, 1)

        options = QHBoxLayout()
        self.show_protected = QCheckBox(tr("Show protected values"))
        self.show_protected.setChecked(False)
        self.show_protected.toggled.connect(self._refresh_values)
        options.addWidget(self.show_protected)
        options.addStretch(1)
        self.keep_all: dict[str, QPushButton] = {}
        for side, text in (
            ("base", tr("Keep all base")),
            ("hub", tr("Keep all hub")),
            ("other", tr("Keep all other")),
        ):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(
                lambda _checked=False, side=side: self.choose_all(side)
            )
            self.keep_all[side] = button
            options.addWidget(button)
        layout.addLayout(options)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.defer_button = QPushButton(
            icon("dialog-cancel", QStyle.StandardPixmap.SP_DialogCancelButton),
            tr("Defer"),
        )
        self.apply_button = QPushButton(
            icon("dialog-ok", QStyle.StandardPixmap.SP_DialogApplyButton),
            tr("Apply"),
        )
        for button in (self.defer_button, self.apply_button):
            # Enter must never apply by accident.
            button.setAutoDefault(False)
            button.setDefault(False)
            actions.addWidget(button)
        self.defer_button.clicked.connect(self.reject)
        self.apply_button.clicked.connect(self.apply)
        layout.addLayout(actions)
        self._refresh_values()

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.reject)
        if timeout:
            self.timer.start(timer_milliseconds(timeout))

    def shown_value(self, identifier: str, side: str) -> str:
        """The text the window shows for one value now."""
        return self.radios[identifier][side].text()

    def _refresh_values(self) -> None:
        reveal = self.show_protected.isChecked()
        for row in self.conflicts:
            identifier = str(row["id"])
            for side in SIDES:
                value = str(row[side])
                if row["secret"] and not reveal and value:
                    text = MASK
                else:
                    text = _clip(value)
                # A plain "&" would become a keyboard shortcut.
                self.radios[identifier][side].setText(text.replace("&", "&&"))
            # Item widgets do not size their rows: fit multi-line text.
            height = max(
                radio.sizeHint().height()
                for radio in self.radios[identifier].values()
            )
            self.items[identifier].setSizeHint(0, QSize(-1, height + 4))

    def choices(self) -> dict[str, str]:
        """The side checked in every row."""
        result = {}
        for identifier, radios in self.radios.items():
            for side, radio in radios.items():
                if radio.isChecked():
                    result[identifier] = side
        return result

    def choose_all(self, side: str) -> None:
        """Check ``side`` in every row."""
        for radios in self.radios.values():
            radios[side].setChecked(True)

    def apply(self) -> None:
        """Answer with the choices and close."""
        self.answer = self.choices()
        self.accept()

    def reject(self) -> None:
        """Defer: no answer."""
        self.answer = None
        super().reject()

    def done(self, result: int) -> None:
        """Close, forgetting a shown protected value."""
        self.timer.stop()
        self.show_protected.setChecked(False)
        super().done(result)
