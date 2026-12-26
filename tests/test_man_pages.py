# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The hand-written man pages keep in step with the code (PLAN 43).

The 0.14.0 documentation pass found ``retire-copy`` missing from
kp-sync(1); these checks catch the next command, option or setting, and
a heading of an old version.
"""

import argparse
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import kp_sync
from kp_sync import cli, config
from kp_sync.relay import settings

MAN = Path(__file__).resolve().parents[1] / "man"
COMMANDS = MAN / "man1" / "kp-sync.1"
CONFIG = MAN / "man5" / "kp-sync-config.5"
#: Tables whose keys are checked in the code, not in a constant.
TABLES = {
    **config._TABLE_KEYS,
    "[endpoints]": config._ENDPOINT_KEYS,
    "apps.NAME": {
        "command",
        "process",
        "reloads",
        "single_instance",
        "discover",
    },
    "ssh_sessions.NAME": {"target", "mode", "mount_dir", "unconfined"},
    "relays.NAME": settings.KEYS,
}


def plain(text):
    """A page's text without escapes and requests, one line per line."""
    text = re.sub(r"\\f[BIRP]", "", text).replace("\\-", "-")
    text = text.replace("\\(dq", '"').replace("\\e", "\\")
    return re.sub(r"^\.[A-Z]+ ?", "", text, flags=re.M)


def entries(page):
    """The text of each command's entries in the COMMANDS section.

    An entry begins with a ``.TP`` outside ``.RS``/``.RE``. A command
    may have several, as ``service`` has.
    """
    text = page[page.index("\n.SH COMMANDS") :]
    text = text[: text.index("\n.SH ", 1)]
    found, name, depth, heading = {}, None, 0, False
    for line in text.splitlines():
        depth += (line == ".RS") - (line == ".RE")
        if line.startswith(".SS"):
            name = None
        if heading:
            name, heading = plain(line).split()[0], False
        if line == ".TP" and depth == 0:
            name, heading = None, True
        elif name:
            found.setdefault(name, []).append(plain(line))
    return {name: "\n".join(lines) for name, lines in found.items()}


def options(parser, path=()):
    """Every ``(command words, option)`` of a parser."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from options(sub, (*path, name))
        elif action.help != argparse.SUPPRESS:
            for option in action.option_strings:
                if option != "--help" and option != "-h":
                    yield path, option


def named(word, text):
    """Whether ``word`` is in ``text``, not as a part of another."""
    return re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text)


def section(name):
    """What the configuration page says in the section of one table."""
    page = CONFIG.read_text(encoding="utf-8")
    if name == "[endpoints]":  # one section, with a part for each type
        start = page.index("\n.SH ENDPOINTS")
        return plain(page[start : page.index("\n.SH ", start + 1)])
    parts = re.split(r"^\.S[HS] (.*)$", page, flags=re.M)
    return "\n".join(
        plain(title + body)
        for title, body in zip(parts[1::2], parts[2::2])
        if f"[{name}" in title
    )


class ManualPageTest(unittest.TestCase):
    def setUp(self):
        self.page = COMMANDS.read_text(encoding="utf-8")
        self.commands = entries(self.page)

    def test_the_headings_name_this_version(self):
        for path in (COMMANDS, CONFIG):
            heading = path.read_text(encoding="utf-8").splitlines()[0]
            self.assertRegex(
                heading,
                r'^\.TH \S+ \d "\d{4}-\d\d-\d\d" '
                rf'"kp-sync {re.escape(kp_sync.__version__)}" ',
                "tools/releases.py release writes it",
            )

    def test_every_command_has_an_entry(self):
        names = {name for name, _ in cli.COMMANDS}
        self.assertEqual(names - set(self.commands), set())

    def test_every_option_is_in_its_command_s_entry(self):
        general = plain(self.page[: self.page.index("\n.SH COMMANDS")])
        found = list(options(cli._build_parser()))
        glob = {option for path, option in found if not path}
        missing = [
            " ".join([*path, option])
            for path, option in found
            # A global option's text says which commands take it too.
            if not (path and named(option, self.commands[path[0]]))
            and not (option in glob and named(option, general))
        ]
        self.assertEqual(missing, [])

    def test_every_setting_is_in_its_table_s_section(self):
        missing = [
            f"[{table}] {key}"
            for table, keys in TABLES.items()
            for key in sorted(keys)
            if not named(key, section(table))
        ]
        self.assertEqual(missing, [])

    @unittest.skipUnless(shutil.which("groff"), "groff is not installed")
    def test_the_pages_have_no_formatting_errors(self):
        for path in (COMMANDS, CONFIG):
            done = subprocess.run(
                ["groff", "-man", "-ww", "-z", "-Kutf8", str(path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual((done.returncode, done.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
