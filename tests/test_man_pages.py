# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The hand-written man pages name every command and setting (PLAN 43).

The 0.14.0 documentation pass found ``retire-copy`` missing from
kp-sync(1); these checks catch the next one.
"""

import re
import unittest
from pathlib import Path

from kp_sync import cli
from kp_sync import config
from kp_sync.relay import settings as relay_settings

ROOT = Path(__file__).resolve().parent.parent
COMMANDS_PAGE = ROOT / "man" / "man1" / "kp-sync.1"
CONFIG_PAGE = ROOT / "man" / "man5" / "kp-sync-config.5"


def _plain(path: Path) -> str:
    """The roff source with escaped hyphens as plain ones."""
    return path.read_text(encoding="utf-8").replace("\\-", "-")


def _defined(text: str) -> set[str]:
    """Words the page sets in bold: a ``.B``/``.BR`` line's words, or
    ``\\fB...\\fR`` runs (where an option or setting is defined)."""
    words = set()
    for line in text.splitlines():
        if line.startswith((".B ", ".BR ", ".BI ")):
            words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", line))
    for run in re.findall(r"\\fB(.*?)\\f[RPI]", text):
        words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", run))
    return words


class ManPagesTest(unittest.TestCase):
    def test_every_command_is_in_kp_sync_1(self):
        text = _plain(COMMANDS_PAGE)
        missing = [
            name
            for name, _help in cli.COMMANDS
            if f"fB{name}" not in text and f".B {name}" not in text
        ]
        self.assertEqual(missing, [], "commands missing from kp-sync(1)")

    def test_every_setting_is_in_kp_sync_config_5(self):
        text = _defined(_plain(CONFIG_PAGE))
        missing = [
            f"[{table}] {key}"
            for table, keys in config._TABLE_KEYS.items()
            for key in sorted(keys)
            if key not in text
        ]
        missing += [
            f"[[endpoints]] {key}"
            for key in sorted(config._ENDPOINT_KEYS)
            if key not in text
        ]
        missing += [
            f"[relays.NAME] {key}"
            for key in sorted(relay_settings.KEYS)
            if key not in text
        ]
        self.assertEqual(
            missing, [], "settings missing from kp-sync-config(5)"
        )


if __name__ == "__main__":
    unittest.main()
