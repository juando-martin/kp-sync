# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Which daemon a client starts: a checkout never activates the
installed release's unit."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import checkout
from kp_sync.daemon.client import Client
from tests.test_upgrade import Base


class ClientStartTest(Base):
    def start(self, root):
        calls = []

        def run(argv, **kwargs):
            calls.append(("run", argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        def popen(argv, **kwargs):
            calls.append(("popen", argv))

        with (
            patch("kp_sync.checkout.checkout_root", return_value=root),
            patch("kp_sync.daemon.client.subprocess.run", run),
            patch("kp_sync.daemon.client.subprocess.Popen", popen),
        ):
            Client(self.config, directory=self.run)._start()
        return calls

    def test_an_installed_release_activates_its_unit(self):
        calls = self.start(None)
        self.assertEqual(calls[0][0], "run")
        self.assertEqual(calls[0][1][:3], ["systemctl", "--user", "start"])
        self.assertEqual(len(calls), 1)

    def test_a_checkout_starts_its_own_daemon(self):
        # Live check: a checkout window activated the installed 0.13.0
        # daemon, which could not read the schema 4 history it had just
        # written, so the window showed no copies at all.
        calls = self.start(Path("/checkout"))
        self.assertEqual([kind for kind, _argv in calls], ["popen"])
        argv = calls[0][1]
        self.assertEqual(argv[:4], [sys.executable, "-P", "-m", "kp_sync"])
        self.assertEqual(argv[-2:], ["daemon", "--foreground"])

    def refuse(self, root, stdout, *, raises=None):
        from kp_sync.daemon import client

        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, 3, stdout, "")

        target = Client(self.config, directory=self.run)
        with (
            patch("kp_sync.checkout.checkout_root", return_value=root),
            patch("kp_sync.daemon.client.subprocess.run", run),
        ):
            client.REAL_REFUSE_RELEASE_DAEMON(target)
            client.REAL_REFUSE_RELEASE_DAEMON(target)
        return calls

    def test_a_checkout_refuses_the_releases_listening_daemon(self):
        # Review 2026-12-12: once the release's socket unit listens, a
        # checkout client connects to it and never starts its own.
        from kp_sync.daemon.client import ReleaseDaemon

        for states in ("active\ninactive\n", "inactive\nactive\n"):
            with self.assertRaises(ReleaseDaemon) as caught:
                self.refuse(Path("/checkout"), states)
            self.assertIn("systemctl --user stop", str(caught.exception))
        calls = self.refuse(Path("/checkout"), "inactive\ninactive\n")
        self.assertEqual(len(calls), 1, "checked once per client")
        self.assertEqual(calls[0][:3], ["systemctl", "--user", "is-active"])
        self.assertTrue(calls[0][3].endswith(".socket"))
        self.assertEqual(self.refuse(None, "active\n"), [], "a release")
        self.assertEqual(
            len(self.refuse(Path("/c"), "", raises=FileNotFoundError())), 1
        )

    def test_connecting_checks_before_starting_anything(self):
        from kp_sync.daemon.client import ReleaseDaemon

        started = []
        target = Client(
            self.config, directory=self.run, starter=lambda: started.append(1)
        )
        with patch.object(
            target, "_refuse_release_daemon", side_effect=ReleaseDaemon("x")
        ):
            with self.assertRaises(ReleaseDaemon):
                target.connect()
        self.assertEqual(started, [])

    def test_checkout_detection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "src" / "kp_sync").mkdir(parents=True)
            (root / "pyproject.toml").write_text("")
            package = str(root / "src" / "kp_sync" / "__init__.py")
            self.assertIsNone(checkout.checkout_root(package))
            (root / ".git").mkdir()
            self.assertEqual(checkout.checkout_root(package), root.resolve())
        self.assertIsNone(
            checkout.checkout_root("/usr/lib/python3/kp_sync/__init__.py")
        )


if __name__ == "__main__":
    unittest.main()
