# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from kp_sync.backups import backup_file


class BackupTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "pass.kdbx"
        self.directory = Path(temporary.name) / "backups"
        self.now = datetime(2026, 1, 2, tzinfo=timezone.utc)

    def backup(self, content: bytes, now=None, identity="cloud:a") -> Path:
        self.source.write_bytes(content)
        return backup_file(
            self.source,
            self.directory,
            identity=identity,
            keep=2,
            now=now or self.now,
        )

    def test_the_oldest_of_one_identity_are_pruned(self) -> None:
        other = self.backup(b"other", identity="cloud:b")
        made = [
            self.backup(b"%d" % n, self.now + timedelta(hours=n))
            for n in range(4)
        ]
        self.assertEqual(
            {path for path in self.directory.iterdir()}, {other, *made[2:]}
        )

    def test_a_clock_set_back_never_prunes_the_new_backup(self) -> None:
        for number in range(2):
            self.backup(b"old", self.now + timedelta(hours=number))
        made = self.backup(b"new", self.now - timedelta(hours=1))
        self.assertEqual(made.read_bytes(), b"new")
        self.assertEqual(len(list(self.directory.iterdir())), 2)
        # The same moment twice: a suffix, sorted before the first name.
        again = self.backup(b"again", self.now - timedelta(hours=1))
        self.assertEqual(again.read_bytes(), b"again")

    def test_a_failed_backup_leaves_no_partial_file(self) -> None:
        def full(source, target):
            target.write(b"part")
            raise OSError(28, "No space left on device")

        with patch("kp_sync.backups.shutil.copyfileobj", side_effect=full):
            with self.assertRaises(OSError):
                self.backup(b"content")
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
