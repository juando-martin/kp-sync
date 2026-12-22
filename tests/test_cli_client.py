# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""What the command line hands the daemon, and how it reports errors."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import cli
from kp_sync.config import load_config
from kp_sync.daemon.client import Client
from kp_sync.daemon.protocol import ProtocolError
from kp_sync.verify import VerificationError


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        patcher = patch.dict(
            os.environ,
            {"HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.runtime)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        (self.root / "c.toml").write_text(
            f'hub = "{self.root}/hub.kdbx"\n[ui]\nmode = "none"\n'
        )

    def command(self, *argv):
        errors = io.StringIO()
        with (
            contextlib.redirect_stderr(errors),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            status = cli.main(["--config", "c.toml", *argv])
        return status, errors.getvalue()

    def sent(self, *argv):
        requests = []

        def request(client, command, **fields):
            requests.append(fields)
            return {"action": "unchanged"}

        with patch.object(Client, "request", request):
            self.assertEqual(self.command(*argv)[0], 0)
        return requests[0]

    def test_the_daemon_gets_absolute_paths(self):
        # It runs in another directory than the caller.
        fields = self.sent("restore", "--file", "old/rescue.kdbx")
        self.assertEqual(
            fields["source_value"], str(self.root / "old/rescue.kdbx")
        )
        fields = self.sent("restore", "--file", "~/rescue.kdbx")
        self.assertEqual(
            fields["source_value"], str(self.root / "rescue.kdbx")
        )
        for command in ("attach", "up", "detach", "down", "eject"):
            with self.subTest(command=command):
                fields = self.sent(command, "drive")
                self.assertEqual(
                    fields["mountpoint"], str(self.root / "drive")
                )

    def test_other_restore_sources_and_no_mountpoint_stay_as_given(self):
        fields = self.sent("restore", "--backup", "b.kdbx")
        self.assertEqual(fields["source_value"], "b.kdbx")
        self.assertNotIn(
            "mountpoint", self.sent("detach", "--drive-id", "S:U")
        )

    def test_a_relative_configuration_file_is_recorded_absolute(self):
        # Units and udevmon actions name it and run elsewhere.
        self.assertEqual(load_config("c.toml").source, self.root / "c.toml")

    def test_operational_errors_are_reported_not_raised(self):
        directory = self.runtime / "kp-sync"
        directory.mkdir(mode=0o700)
        (directory / "control.sock").touch()
        with patch.object(
            Client, "request", side_effect=ProtocolError("other version")
        ):
            self.assertEqual(
                self.command("status"), (1, "ERROR: other version\n")
            )
        with patch(
            "kp_sync.engine.SyncEngine.sync",
            side_effect=VerificationError("damaged"),
        ):
            self.assertEqual(
                self.command("sync", "--no-daemon"), (1, "ERROR: damaged\n")
            )

    def test_a_missing_runtime_directory_is_reported(self):
        del os.environ["XDG_RUNTIME_DIR"]
        for argv in (["gui"], ["end-session", "0123abcd"], ["status"]):
            with self.subTest(command=argv[0]):
                status, errors = self.command(*argv)
                self.assertEqual(status, 1)
                self.assertIn("XDG_RUNTIME_DIR is not set", errors)

    def test_interrupting_a_command_shows_no_traceback(self):
        with patch.object(Client, "request", side_effect=KeyboardInterrupt):
            self.assertEqual(
                self.command("sync"), (130, "ERROR: interrupted\n")
            )


if __name__ == "__main__":
    unittest.main()
