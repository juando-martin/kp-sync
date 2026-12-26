# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Key drives are shown by their names in boundvault and udevmon."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import drive_names
from kp_sync.cli import main
from kp_sync.state import HistoryState

SOURCE = ["boundvault", "source", "show", "--json"]
DEVICES = ["udevmon", "devices", "list", "--json"]


def sealed(name, serial, fs_uuid):
    return {"name": name, "serial": serial, "fs_uuid": fs_uuid}


def device(name, **match):
    return {"name": name, "match": match}


class FindTest(unittest.TestCase):
    def find(self, drives=(), devices=(), **failing):
        """``failing``: a program's exit status, or what it raises."""

        def runner(argv, **kwargs):
            self.assertIn(argv, (SOURCE, DEVICES))
            self.assertLessEqual(kwargs["timeout"], 2)
            wrong = failing.get(argv[0], 0)
            if isinstance(wrong, Exception):
                raise wrong
            answer = {"drives": drives} if argv == SOURCE else devices
            return subprocess.CompletedProcess(
                argv, wrong, json.dumps(answer), ""
            )

        return drive_names.find(runner=runner)

    def test_only_a_name_of_one_drive_is_used(self):
        for source in ("boundvault", "udevmon"):
            with self.subTest(source=source):
                pairs = [
                    ("key", "S1", "U1"),
                    ("twice-a", "S3", "U3"),
                    ("twice-b", "S3", "U3"),
                    ("both", "S4", "U4"),
                    ("both", "S5", "U5"),
                    ("odd\x1b[2J", "S6", "U6"),
                    ("no-serial", None, "U7"),
                    (None, "S8", "U8"),
                    ("encoded", "_USB-0:0", "U9"),
                ]
                found = (
                    self.find([*(sealed(*pair) for pair in pairs), "junk"])
                    if source == "boundvault"
                    else self.find(
                        devices=[
                            *(
                                device(name, drive_serial=serial, fs_uuid=uuid)
                                for name, serial, uuid in pairs
                            ),
                            device("usb-only", serial="S9"),
                            {"name": "no-match"},
                            "junk",
                        ]
                    )
                )
                self.assertEqual(
                    found, {"S1:U1": "key", "_USB-0%3A0:U9": "encoded"}
                )

    def test_boundvault_s_name_goes_before_udevmon_s(self):
        devices = [
            device("old", drive_serial="S1", fs_uuid="U1"),
            device("only-udevmon", drive_serial="S2", fs_uuid="U2"),
        ]
        self.assertEqual(
            self.find([sealed("daily", "S1", "U1")], devices),
            {"S1:U1": "daily", "S2:U2": "only-udevmon"},
        )
        # One name for two drives, each in another program.
        self.assertEqual(
            self.find([sealed("only-udevmon", "S1", "U1")], devices), {}
        )

    def test_a_program_that_fails_only_leaves_its_names_out(self):
        drives = [sealed("daily", "S1", "U1")]
        devices = [device("spare", drive_serial="S2", fs_uuid="U2")]
        for wrong in (
            2,  # an older one that does not know the command
            FileNotFoundError("not installed"),
            subprocess.TimeoutExpired("program", 2),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        ):
            with self.subTest(wrong=wrong):
                self.assertEqual(
                    self.find(drives, devices, boundvault=wrong),
                    {"S2:U2": "spare"},
                )
                self.assertEqual(
                    self.find(drives, devices, udevmon=wrong),
                    {"S1:U1": "daily"},
                )
        for odd in (None, 5, [1]):
            self.assertEqual(self.find(odd, odd), {})

    def test_both_programs_are_asked_at_the_same_time(self):
        both = threading.Barrier(2)

        def runner(argv, **kwargs):
            both.wait(10)  # broken, and so no names, if one waits
            drives = [sealed("daily", "S1", "U1")] if argv == SOURCE else []
            answer = {"drives": drives} if argv == SOURCE else drives
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")

        self.assertEqual(drive_names.find(runner=runner), {"S1:U1": "daily"})


class StatusNamesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)})
        )
        self.profile = self.root / "config.toml"
        self.profile.write_text(
            f'hub = "{self.root}/hub.kdbx"\n'
            '[drives.aliases]\n"S1:U1" = "Mine"\n'
        )

    def status(self, *drives, options=(), names=None):
        state = HistoryState()
        state.commit(
            "a" * 64, (), "alpha", [f"drive:{d}" for d in drives], size=1
        )
        run_dir = self.root / "kp-sync"
        run_dir.mkdir(mode=0o700, exist_ok=True)
        state.save(run_dir / "state.json")
        output = io.StringIO()
        with (
            patch.object(
                drive_names, "find", return_value=names or {}
            ) as self.asked,
            contextlib.redirect_stdout(output),
        ):
            main(
                ["--config", str(self.profile), "--no-daemon", "status"]
                + list(options)
            )
        return output.getvalue()

    def test_the_text_has_the_name_and_the_identity(self):
        names = {"S1:U1": "daily", "S2:U2": "spare"}
        text = self.status("S1:U1", "S2:U2", "S3:U3", names=names)
        self.assertIn("Drive: Mine - ", text)
        self.assertIn("Drive: spare - ", text)
        self.assertIn("Drive: S3:U3 - ", text)
        self.assertNotIn("daily", text)
        for identity in ("S1:U1", "S2:U2", "S3:U3"):
            self.assertIn(f"    Identity: drive:{identity}\n", text)

    def test_nothing_is_asked_without_need(self):
        self.status("S1:U1")
        self.asked.assert_not_called()
        shown = json.loads(self.status("S2:U2", options=["--json"]))
        self.asked.assert_not_called()
        self.assertEqual(shown["copies"]["drive:S2:U2"]["name"], "S2:U2")


if __name__ == "__main__":
    unittest.main()
