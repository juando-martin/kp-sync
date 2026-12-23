# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Reproductions of two races around ``down``; neither is fixed yet.

Each test states the wanted result and is an expected failure: when a
fix makes it pass, unittest reports an unexpected success and the
decorator goes.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import create_autospec, patch

from kp_sync.config import load_config
from kp_sync.daemon.apps import AppManager
from kp_sync.daemon.server import Controller
from kp_sync.endpoints.rclone import RcloneEndpoint
from kp_sync.engine import SyncResult
from kp_sync.rclone_credentials import RcloneCredentials

DRIVE = "SERIAL:1234-abcd"
APP_LEASE = "app:keepassxc"


class DownRaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for patcher in (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)}),
            patch("kp_sync.daemon.apps.notify_user"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        config = load_config(
            environ={
                "XDG_RUNTIME_DIR": str(self.root),
                "HOME": str(self.root),
            },
            home=self.root,
            hostname="test",
        )
        self.external = self.root / "provider" / "rclone.conf"
        self.external.parent.mkdir()
        self.external.write_text("synthetic")
        self.mount = self.root / "drive"
        self.mount.mkdir()
        self.during_sync = lambda: None
        #: For each run: the hub it saw and whether it had the cloud.
        self.runs = []
        self.controller = Controller(
            config, engine_factory=lambda ui: self.engine()
        )
        controller = self.controller
        self.assertEqual(controller.directory.parent, self.root)
        self.addCleanup(controller.watch.close)
        self.addCleanup(lambda: controller.pool.shutdown(wait=True))
        self.addCleanup(lambda: controller.requests.shutdown(wait=True))
        self.handle = RcloneCredentials(
            "cloud", self.external, controller.directory
        )
        controller.credentials = [self.handle]
        self.handle.refresh()
        controller._watch_credentials()
        self.mounted = True
        controller.drive_resolver = lambda _: (
            DRIVE if self.mounted else "OTHER:1234-abcd"
        )
        controller.apps = create_autospec(AppManager, instance=True)
        controller.apps.refresh.return_value = set()
        self.hub = config.hub
        self.hub.write_bytes(b"before")

    def engine(self):
        """An engine that only uses the real endpoint's run hooks."""
        test = self

        class Engine:
            def sync(self, *, dry_run=False):
                endpoint = RcloneEndpoint(
                    "cloud", "remote", credentials=test.handle
                )
                endpoint.begin_run()
                seen = test.hub.read_bytes()
                cloud = test.handle.copy_exists()
                action, test.during_sync = test.during_sync, lambda: None
                action()
                endpoint.end_run()
                test.runs.append((seen, cloud))
                return SyncResult(
                    current=None, action="unchanged", classifications={}
                )

        return Engine()

    def attach(self):
        self.controller.handle(
            {
                "command": "attach",
                "mountpoint": str(self.mount),
                "drive_id": DRIVE,
                "ui": "none",
            }
        )
        self.runs.clear()

    def pull(self):
        """The drive goes; the provider withdraws the credentials."""
        self.mounted = False
        self.external.unlink()

    @unittest.expectedFailure
    def test_down_syncs_the_last_save_with_the_cloud(self):
        self.attach()
        controller = self.controller
        controller.leases.take(APP_LEASE, "app")

        def stop_started():
            # ``down`` was accepted, so the provider's action ran; the
            # main loop goes on while KeePassXC saves and exits.
            self.pull()
            controller._watch_credentials()
            self.assertTrue(controller.triggers.ready())
            controller.triggers.start()
            controller.queue_sync().result(timeout=10)
            self.hub.write_bytes(b"saved on closing")

        controller.apps.stop_started.side_effect = stop_started
        with patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=False
        ):
            controller.handle(
                {"command": "down", "drive_id": DRIVE, "ui": "none"}
            )
        self.assertEqual(self.runs[0], (b"before", True))
        self.assertEqual(self.runs[-1], (b"saved on closing", True))

    @unittest.expectedFailure
    def test_detach_during_a_sync_keeps_the_cloud_for_its_own(self):
        self.attach()
        controller = self.controller
        queued = threading.Event()
        started = threading.Event()

        def save_and_pull():
            started.set()
            self.hub.write_bytes(b"saved during the sync")
            self.assertTrue(queued.wait(10))
            self.pull()

        self.during_sync = save_and_pull
        running = controller.queue_sync({"ui": "none"})
        self.assertTrue(started.wait(10))
        queue_sync = controller.queue_sync

        def noted(*args, **kwargs):
            future = queue_sync(*args, **kwargs)
            queued.set()
            return future

        with patch.object(controller, "queue_sync", noted):
            controller.handle(
                {"command": "detach", "drive_id": DRIVE, "ui": "none"}
            )
        running.result(timeout=10)
        self.assertEqual(self.runs[0], (b"before", True))
        self.assertEqual(self.runs[-1], (b"saved during the sync", True))

    @unittest.expectedFailure
    def test_an_old_down_does_not_detach_a_drive_plugged_again(self):
        # Both were accepted, and the newer one got the gate first.
        self.attach()
        controller = self.controller
        with patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=True
        ):
            controller.handle(
                {"command": "down", "drive_id": DRIVE, "ui": "none"}
            )
        controller._reconcile_drives()
        self.assertTrue(self.hub.exists())
        controller.apps.stop_started.assert_not_called()
        self.assertIn(f"drive:{DRIVE}", controller.leases.leases)


if __name__ == "__main__":
    unittest.main()
