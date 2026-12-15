# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""KeePassXC-like look: Fusion style, light or dark palette, icons.

Icons come from the installed KeePassXC at run time, when it has them
on disk, with Qt's standard icons as the fallback; none are bundled.
"""

from __future__ import annotations

import configparser
import os
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QApplication, QStyle


def _data_dirs() -> list[Path]:
    home = os.environ.get("XDG_DATA_HOME") or str(
        Path.home() / ".local" / "share"
    )
    system = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    return [Path(home), *(Path(part) for part in system.split(":") if part)]


def keepassxc_theme() -> str:
    """KeePassXC's ``ApplicationTheme`` setting, or ``auto``.

    Reads only that one setting; KeePassXC's file holds no secrets but
    is left untouched.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(Path(base) / "keepassxc" / "keepassxc.ini")
        value = parser.get("GUI", "ApplicationTheme", fallback="auto")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return "auto"
    value = value.strip().lower()
    return value if value in {"light", "dark", "classic"} else "auto"


def _dark_wanted(theme: str) -> bool:
    if theme == "dark":
        return True
    if theme in {"light", "classic"}:
        return False
    hints = QGuiApplication.styleHints()
    scheme = getattr(hints, "colorScheme", None)
    return scheme is not None and scheme() == Qt.ColorScheme.Dark


def _dark_palette() -> QPalette:
    palette = QPalette()
    window = QColor("#2f2f2f")
    base = QColor("#232323")
    text = QColor("#e6e6e6")
    for role, color in (
        (QPalette.ColorRole.Window, window),
        (QPalette.ColorRole.WindowText, text),
        (QPalette.ColorRole.Base, base),
        (QPalette.ColorRole.AlternateBase, QColor("#2a2a2a")),
        (QPalette.ColorRole.ToolTipBase, window),
        (QPalette.ColorRole.ToolTipText, text),
        (QPalette.ColorRole.Text, text),
        (QPalette.ColorRole.Button, QColor("#3a3a3a")),
        (QPalette.ColorRole.ButtonText, text),
        (QPalette.ColorRole.BrightText, QColor("#ff6b6b")),
        (QPalette.ColorRole.Highlight, QColor("#2f6db0")),
        (QPalette.ColorRole.HighlightedText, QColor("#ffffff")),
        (QPalette.ColorRole.Link, QColor("#7fb2ef")),
        (QPalette.ColorRole.PlaceholderText, QColor("#8a8a8a")),
    ):
        palette.setColor(role, color)
    for role in (
        QPalette.ColorRole.Text,
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#777"))
    return palette


def apply_style(app: QApplication, theme: str | None = None) -> None:
    """Give ``app`` the Fusion style and KeePassXC's light or dark look.

    Args:
        app: The application.
        theme: ``light``, ``dark`` or ``auto``; KeePassXC's own setting
            when omitted.
    """
    app.setStyle("Fusion")
    selected = keepassxc_theme() if theme is None else theme
    if _dark_wanted(selected):
        app.setPalette(_dark_palette())
    else:
        app.setPalette(app.style().standardPalette())
    # Not KeePassXC's own icon: kp-sync's must not be taken for it.
    app.setWindowIcon(sync_icon())


#: kp-sync's own icon (PLAN 38), shipped in the package.
ICON_FILE = Path(__file__).resolve().parent / "icons" / "kp-sync.svg"


def own_icon() -> QIcon | None:
    """kp-sync's icon, or None if the file is missing or unreadable."""
    if not ICON_FILE.is_file():
        return None
    icon = QIcon(str(ICON_FILE))
    return None if icon.isNull() else icon


def keepassxc_icon(name: str) -> QIcon | None:
    """An icon file of the installed KeePassXC, if it has one on disk.

    KeePassXC 2.6 installs its action icons under
    ``keepassxc/icons/application/scalable/actions``; later versions
    compile them in and install only the application icon.
    """
    for directory in _data_dirs():
        root = directory / "keepassxc" / "icons" / "application"
        candidates = [root / "scalable" / "actions" / f"{name}.svg"]
        if name == "keepassxc":
            candidates += sorted(root.glob("*/apps/keepassxc.png"))
            candidates += sorted(root.glob("*/apps/keepassxc.svg"))
        for path in candidates:
            if path.is_file():
                icon = QIcon(str(path))
                if not icon.isNull():
                    return icon
    return None


#: The sync mark's colour for each tray state (``gui.model``'s names).
STATE_COLOURS = {
    "synced": "#2e7d32",
    "syncing": "#1565c0",
    "unsynced": "#f9a825",
    "decision": "#ef6c00",
    "offline": "#757575",
    "error": "#c62828",
}

_SIZES = (16, 22, 24, 32, 48, 64, 128)


def sync_icon(state: str = "synced") -> QIcon:
    """kp-sync's icon marked with the synchronization state.

    kp-sync's own icon (:data:`ICON_FILE`; KeePassXC's, then Qt's drive
    icon, if it cannot be read) with a round badge in its lower right
    holding two arrows that point inwards, coloured by ``state``
    (``STATE_COLOURS``).
    """
    base = (
        own_icon()
        or keepassxc_icon("keepassxc")
        or QApplication.style().standardIcon(
            QStyle.StandardPixmap.SP_DriveHDIcon
        )
    )
    colour = QColor(STATE_COLOURS.get(state, STATE_COLOURS["error"]))
    result = QIcon()
    for size in _SIZES:
        result.addPixmap(_marked(base.pixmap(size, size), size, colour))
    return result


def _marked(base: QPixmap, size: int, colour: QColor) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(0, 0, base.scaled(size, size))
        diameter = size * 0.62
        badge = QRectF(size - diameter, size - diameter, diameter, diameter)
        painter.setPen(QPen(QColor("white"), max(size / 32, 1)))
        painter.setBrush(colour)
        painter.drawEllipse(badge)
        # Two arrows meeting in the middle: copies brought together.
        centre = badge.center()
        reach = diameter * 0.34
        gap = diameter * 0.06
        head = diameter * 0.16
        painter.setPen(
            QPen(
                QColor("white"),
                max(diameter * 0.09, 1),
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
        )
        painter.setBrush(QColor("white"))
        for side in (-1, 1):
            tip = QPointF(centre.x() + side * gap, centre.y())
            tail = QPointF(centre.x() + side * reach, centre.y())
            painter.drawLine(tail, tip)
            back = tip.x() + side * head
            painter.drawPolygon(
                QPolygonF(
                    [
                        tip,
                        QPointF(back, centre.y() - head * 0.8),
                        QPointF(back, centre.y() + head * 0.8),
                    ]
                )
            )
    finally:
        painter.end()
    return pixmap


def icon(name: str, fallback: QStyle.StandardPixmap) -> QIcon:
    """KeePassXC's icon ``name``, else the theme's, else Qt's own."""
    found = keepassxc_icon(name)
    if found is not None:
        return found
    themed = QIcon.fromTheme(name)
    if not themed.isNull():
        return themed
    return QApplication.style().standardIcon(fallback)
