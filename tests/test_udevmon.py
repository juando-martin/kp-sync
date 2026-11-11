# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""kp-sync reads udevmon's drop-ins exactly as udevmon does."""

import tempfile
import unittest
from pathlib import Path

from kp_sync import udevmon

ACCEPTED = ["10-a.toml", "50-kp-sync.toml", "Z_last.toml", "x.y-z.toml"]
REJECTED = [
    "my drop-in.toml",
    "-x.toml",
    ".hidden.toml",
    "backup.toml.bak",
    "notes.txt",
    "é.toml",
]


class DropInTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def populate(self):
        folder = self.dir / "config.d"
        folder.mkdir()
        for name in ACCEPTED + REJECTED:
            (folder / name).write_text("")
        (folder / "dir.toml").mkdir()  # a directory is not a drop-in
        return folder

    def test_only_names_udevmon_reads_in_its_order(self):
        folder = self.populate()
        self.assertEqual(
            udevmon.config_files(self.dir),
            [self.dir / "config.toml"]
            + [folder / name for name in sorted(ACCEPTED)],
        )

    def test_no_drop_in_folder(self):
        self.assertEqual(
            udevmon.config_files(self.dir), [self.dir / "config.toml"]
        )

    def test_same_files_as_udevmon_itself(self):
        try:
            from udevmon import config as real
        except ImportError:
            self.skipTest("udevmon is not installed")
        self.populate()
        mine = udevmon.config_files(self.dir)[1:]
        self.assertEqual(mine, real.dropin_files(self.dir / "config.toml"))


if __name__ == "__main__":
    unittest.main()
