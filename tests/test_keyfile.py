# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Creating a key file at a chosen path (PLAN 26)."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync.keyfile import KeyFileError, create_key_file, key_file_text
from tests.fixtures import create_database


class KeyFileTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_a_private_new_file_that_opens_a_database(self):
        path = create_key_file(self.root / "new.keyx")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        database = self.root / "pass.kdbx"
        create_database(str(database), password="pw", keyfile=str(path))
        PyKeePass(str(database), password="pw", keyfile=str(path))
        # Random: a second one differs.
        other = create_key_file(self.root / "other.keyx")
        self.assertNotEqual(path.read_bytes(), other.read_bytes())

    def test_never_overwrites_follows_links_or_makes_folders(self):
        existing = self.root / "existing.keyx"
        existing.write_bytes(b"keep me")
        link = self.root / "link.keyx"
        link.symlink_to(self.root / "target.keyx")
        for path, message in (
            (existing, "exists already"),
            (link, "exists already"),
            (self.root / "missing" / "new.keyx", "does not exist"),
        ):
            with self.subTest(path=path):
                with self.assertRaisesRegex(KeyFileError, message):
                    create_key_file(path)
        self.assertEqual(existing.read_bytes(), b"keep me")
        self.assertFalse((self.root / "target.keyx").exists())
        self.assertFalse((self.root / "missing").exists())

    def test_a_failed_write_leaves_nothing(self):
        path = self.root / "new.keyx"
        with patch("kp_sync.keyfile.os.fsync", side_effect=OSError("full")):
            with self.assertRaisesRegex(KeyFileError, "cannot write"):
                create_key_file(path)
        self.assertFalse(path.exists())

    def test_a_folder_that_cannot_be_synced_leaves_nothing(self):
        # Review: the folder's fsync escaped as a plain OSError after
        # the file was written; the window then showed nothing.
        path = self.root / "new.keyx"
        real = os.fsync
        calls = []

        def second_fails(descriptor):
            calls.append(descriptor)
            if len(calls) == 2:
                raise OSError("folder not synced")
            return real(descriptor)

        with patch("kp_sync.keyfile.os.fsync", second_fails):
            with self.assertRaisesRegex(KeyFileError, "cannot save"):
                create_key_file(path)
        self.assertFalse(path.exists())

    @unittest.skipUnless(
        shutil.which("keepassxc-cli"), "keepassxc-cli is not installed"
    )
    def test_keepassxc_accepts_it_and_checks_its_hash(self):
        key = os.urandom(32)
        good = self.root / "good.keyx"
        good.write_bytes(key_file_text(key))
        database = self.root / "pass.kdbx"
        create_database(str(database), password="pw", keyfile=str(good))

        def opens(key_file):
            return subprocess.run(
                ["keepassxc-cli", "ls", "-q", "--key-file", str(key_file)]
                + [str(database)],
                input=b"pw\n",
                capture_output=True,
            ).returncode

        self.assertEqual(opens(good), 0)
        # A wrong Hash: KeePassXC refuses the file, so ours is checked.
        bad = self.root / "bad.keyx"
        text = key_file_text(key).decode()
        check = text.split('Hash="')[1][:8]
        wrong = "%08x" % (int(check, 16) ^ 1)
        bad.write_text(text.replace(check, wrong))
        self.assertNotEqual(opens(bad), 0)


if __name__ == "__main__":
    unittest.main()
