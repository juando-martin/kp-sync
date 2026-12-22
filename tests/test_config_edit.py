# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Configuration editing for the GUI: validated, comment-preserving."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.config import ConfigError, load_config
from kp_sync.config_edit import ConfigEditError, edit_config, profile_path

HAVE_TOMLKIT = importlib.util.find_spec("tomlkit") is not None

ORIGINAL = """\
# Laptop profile: comments and layout must survive an edit.
host = "alpha"   # this machine

[ui]
# Which dialogs.
gui = "zenity"
progress = true

[daemon]
idle_exit = 300
"""


@unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
class EditConfigTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "config.toml"
        self.path.write_text(ORIGINAL)
        self.path.chmod(0o644)

    def files(self):
        return sorted(path.name for path in self.root.iterdir())

    def unchanged(self):
        self.assertEqual(self.path.read_text(), ORIGINAL)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.files(), ["config.toml"])

    def test_a_valid_change_keeps_comments_layout_and_mode(self):
        def use_qt(document):
            document["ui"]["gui"] = "qt"

        config = edit_config(self.path, use_qt)
        self.assertEqual(config.ui["gui"], "qt")
        self.assertEqual(
            self.path.read_text(), ORIGINAL.replace('"zenity"', '"qt"')
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.files(), ["config.toml"])

    def test_the_file_is_replaced_atomically(self):
        from kp_sync import config_edit

        with patch.object(
            config_edit, "atomic_write", wraps=config_edit.atomic_write
        ) as write:
            edit_config(self.path, lambda d: d["ui"].__setitem__("gui", "qt"))
        write.assert_called_once()
        self.assertEqual(write.call_args.args[0], self.path)

    def test_an_invalid_result_is_refused_and_nothing_written(self):
        for name, change in (
            ("unknown key", lambda d: d.add("colour", "blue")),
            (
                "wrong type",
                lambda d: d["daemon"].__setitem__("idle_exit", "x"),
            ),
            ("bad value", lambda d: d["ui"].__setitem__("mode", "loud")),
        ):
            with self.subTest(name), self.assertRaises(ConfigError):
                edit_config(self.path, change)
            self.unchanged()

    def test_a_failing_change_writes_nothing(self):
        def broken(document):
            document["ui"]["gui"] = "qt"
            raise RuntimeError("form error")

        with self.assertRaisesRegex(RuntimeError, "form error"):
            edit_config(self.path, broken)
        self.unchanged()

    def test_a_file_changed_meanwhile_is_kept(self):
        theirs = ORIGINAL.replace("300", "600")

        def edited_elsewhere(document):
            document["ui"]["gui"] = "qt"
            self.path.write_text(theirs)

        with self.assertRaisesRegex(ConfigEditError, "changed while"):
            edit_config(self.path, edited_elsewhere)
        self.assertEqual(self.path.read_text(), theirs)

    def test_a_replaced_file_with_the_same_bytes_is_kept(self):
        def replaced(document):
            document["ui"]["gui"] = "qt"
            other = self.root / "other"
            other.write_text(ORIGINAL)
            os.replace(other, self.path)

        with self.assertRaisesRegex(ConfigEditError, "changed while"):
            edit_config(self.path, replaced)
        self.assertEqual(self.path.read_text(), ORIGINAL)

    def test_a_symbolic_link_is_not_replaced(self):
        link = self.root / "link.toml"
        link.symlink_to(self.path)
        with self.assertRaisesRegex(ConfigEditError, "not a regular file"):
            edit_config(link, lambda d: d["ui"].__setitem__("gui", "qt"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.path.read_text(), ORIGINAL)

    def test_no_change_does_not_rewrite(self):
        before = self.path.stat().st_ino
        config = edit_config(self.path, lambda document: None)
        self.assertEqual(config.ui["gui"], "zenity")
        self.assertEqual(self.path.stat().st_ino, before)

    def test_validation_writes_no_copy(self):
        # A profile may name hosts and folders: checked in memory.
        with patch("tempfile.mkdtemp", side_effect=AssertionError):
            edit_config(self.path, lambda d: d["ui"].__setitem__("gui", "qt"))
        self.assertIn('"qt"', self.path.read_text())

    def test_a_named_profile_is_checked_with_its_own_defaults(self):
        folder = self.root / ".config" / "kp-sync"
        folder.mkdir(parents=True)
        path = folder / "work.toml"
        run = self.root / "run"
        environ = {"HOME": str(self.root), "XDG_RUNTIME_DIR": str(run)}

        def endpoint_at(hub):
            def change(document):
                document["endpoints"] = [
                    {"name": "disk", "type": "file", "path": str(hub)}
                ]

            return change

        def edit(hub):
            path.write_text("[ui]\n")
            return edit_config(
                path, endpoint_at(hub), profile="work", environ=environ
            )

        with self.assertRaisesRegex(ConfigError, "is the hub itself"):
            edit(run / "work" / "pass.kdbx")
        self.assertEqual(path.read_text(), "[ui]\n")
        # The default profile's hub is another file for this one.
        config = edit(run / "pass.kdbx")
        self.assertEqual((config.profile, config.source), ("work", path))
        self.assertEqual(config.hub, run / "work" / "pass.kdbx")

    def test_line_endings_and_bad_bytes(self):
        self.path.write_bytes(ORIGINAL.replace("\n", "\r\n").encode())
        config = edit_config(
            self.path, lambda d: d["ui"].__setitem__("gui", "qt")
        )
        self.assertEqual(config.host, "alpha")
        self.path.write_bytes(b'host = "\xff"\n')
        with self.assertRaisesRegex(ConfigError, "cannot read"):
            load_config(self.path)

    def test_an_unparsable_file_is_refused(self):
        self.path.write_text("host = \n")
        with self.assertRaisesRegex(ConfigEditError, "cannot parse"):
            edit_config(self.path, lambda document: None)
        self.assertEqual(self.path.read_text(), "host = \n")


class WithoutTomlkitTest(unittest.TestCase):
    def test_a_missing_tomlkit_names_the_extra(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "config.toml"
            path.write_text(ORIGINAL)
            with (
                patch.dict(sys.modules, {"tomlkit": None}),
                self.assertRaisesRegex(ConfigEditError, "gui extra"),
            ):
                edit_config(path, lambda document: None)
            self.assertEqual(path.read_text(), ORIGINAL)

    def test_profile_path_is_where_profiles_are_read(self):
        self.assertEqual(
            profile_path("work", home="/home/someone"),
            Path("/home/someone/.config/kp-sync/work.toml"),
        )


if __name__ == "__main__":
    unittest.main()
