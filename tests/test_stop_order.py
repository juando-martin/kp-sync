# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""At the end of a session applications stop before the final sync."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

from kp_sync.config import load_config
from kp_sync.daemon.apps import AppManager
from kp_sync.daemon.server import Controller
from kp_sync.daemon.systemd import SystemdUser
from kp_sync.engine import SyncResult
from kp_sync.integration import render_units
from tests.test_desktop import FakeDBus, FakeSystemd


class StopOrderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        environment = {
            "XDG_RUNTIME_DIR": str(self.root),
            "HOME": str(self.root),
        }
        for patcher in (
            patch.dict(os.environ, environment),
            patch("kp_sync.daemon.apps.notify_user"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = load_config(
            environ=environment, home=self.root, hostname="test"
        )
        self.events = []

    def controller(self, running, *, stopping=True):
        """A daemon whose application runs for the given answers."""
        test = self

        class Engine:
            def sync(self, *, dry_run=False):
                test.events.append("sync")
                return SyncResult(
                    current=None, action="unchanged", classifications={}
                )

        controller = Controller(
            self.config, engine_factory=lambda ui: Engine()
        )
        self.assertEqual(controller.directory.parent, self.root)
        apps = create_autospec(AppManager, instance=True)
        apps.systemd = create_autospec(SystemdUser, instance=True)
        apps.systemd.is_stopping.return_value = stopping
        answers = iter(running)

        def running_pids():
            alive = next(answers)
            self.events.append("running" if alive else "exited")
            return alive

        apps.running_pids.side_effect = running_pids
        controller.apps = apps
        return controller

    def test_the_final_sync_waits_for_an_application_to_save(self):
        self.controller([{42}, {42}, {42}, set()]).close()
        self.assertEqual(self.events, ["running"] * 3 + ["exited", "sync"])

    def test_a_daemon_restart_does_not_wait_for_open_applications(self):
        controller = self.controller([{42}, {42}, set()], stopping=False)
        controller.close()
        self.assertEqual(self.events, ["running", "sync"])

    def test_the_wait_is_bounded_and_failures_do_not_stop_the_sync(self):
        def forever():
            while True:
                yield {42}

        with patch("kp_sync.daemon.server.APPLICATION_WAIT", 0.3):
            started = time.monotonic()
            self.controller(forever()).close()
            self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.events[-1], "sync")
        self.events.clear()
        controller = self.controller([{42}])
        controller.apps.systemd.is_stopping.side_effect = RuntimeError("x")
        controller.close()
        self.assertEqual(self.events, ["running", "sync"])

    def test_a_stopping_daemon_starts_no_application(self):
        controller = self.controller([])
        self.addCleanup(controller.watch.close)
        self.addCleanup(controller.pool.shutdown)
        self.addCleanup(controller.requests.shutdown)
        controller.apps.activate_existing.return_value = None
        controller.apps.refresh.return_value = set()
        self.config.hub.write_bytes(b"synthetic")
        controller.stopping = True
        with self.assertRaisesRegex(RuntimeError, "is stopping"):
            controller.handle({"command": "run", "ui": "none"})
        controller.apps.start.assert_not_called()

    def test_running_pids_follow_real_processes_without_systemd(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "input()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.kill)
        manager = AppManager(
            self.config,
            systemd=FakeSystemd(),
            dbus=FakeDBus(),
            proc_root=self.root,
        )
        manager.proc_root = Path("/proc")
        self.addCleanup(manager.close)
        manager._known_pids["keepassxc"] = {child.pid, -1, -2}
        # Without a pidfd (an old kernel) /proc tells.
        self.assertEqual(manager.running_pids(), {child.pid})
        manager._refresh_pidfds({child.pid})
        self.assertEqual(manager.running_pids(), {child.pid})
        child.kill()
        # Seen before it is reaped, as for another parent's process.
        deadline = time.monotonic() + 10
        while manager.running_pids():
            self.assertLess(time.monotonic(), deadline)
        child.wait(10)
        manager._refresh_pidfds(set())
        self.assertEqual(manager.running_pids(), set())

    def test_an_application_is_ordered_after_its_profile_s_daemon(self):
        for profile, service in (
            (None, "kp-sync.service"),
            ("beta", "kp-sync@beta.service"),
        ):
            with self.subTest(profile):
                config = replace(self.config, profile=profile)
                systemd = FakeSystemd()
                manager = AppManager(
                    config,
                    systemd=systemd,
                    dbus=FakeDBus(),
                    proc_root=self.root,
                )
                self.addCleanup(manager.close)
                manager.start("keepassxc")
                self.assertEqual(list(systemd.after.values()), [(service,)])

    def test_systemd_run_gets_the_order(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        systemd = SystemdUser(runner=runner, environment={})
        systemd.start_transient("a.service", ("x",), after=("b@c.service",))
        argv = calls[0]
        self.assertIn("--property=After=b@c.service", argv[: argv.index("--")])
        with self.assertRaises(ValueError):
            systemd.start_transient("a.service", ("x",), after=("b c",))

    def test_only_a_stopping_manager_counts(self):
        for output, expected in (
            ("stopping\n", True),
            ("running\n", False),
            ("degraded\n", False),
            ("", False),
        ):
            systemd = SystemdUser(
                runner=lambda *args, **kwargs: SimpleNamespace(
                    returncode=1, stdout=output, stderr=""
                ),
                environment={},
            )
            self.assertEqual(systemd.is_stopping(), expected, output)

    def test_the_daemon_stops_before_the_credentials_provider(self):
        units = render_units(self.config)
        for name in ("kp-sync@.service", "kp-sync.service"):
            self.assertIn(
                "\nAfter=default.target boundvault.target\n", units[name]
            )


if __name__ == "__main__":
    unittest.main()
