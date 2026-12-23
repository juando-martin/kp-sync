# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A drive's departure: its own sync has the cloud, and it never undoes
a newer arrival. Real endpoint wiring, fake engine and applications."""

import contextlib
import io
import os
import socket
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import create_autospec, patch

from kp_sync.cli import main
from kp_sync.config import EndpointConfig, load_config
from kp_sync.daemon.apps import AppManager
from kp_sync.daemon.client import Client, DaemonRefused
from kp_sync.daemon.protocol import (
    Connection,
    ProtocolError,
    validate_request,
)
from kp_sync.daemon.server import Controller, Server
from kp_sync.engine import SyncResult
from kp_sync.ui.none import NoneUI

DRIVE = "SERIAL:1234-abcd"
APP_LEASE = "app:keepassxc"


class DepartureCase(unittest.TestCase):
    """A daemon with one cloud, whose drive and provider are fakes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for patcher in (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)}),
            patch("kp_sync.daemon.apps.notify_user"),
            # Building the endpoints must not ask about real mounts.
            patch(
                "kp_sync.engine.list_drives", autospec=True, return_value=[]
            ),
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
        config = replace(
            config,
            endpoints=(
                EndpointConfig(
                    "cloud",
                    "rclone",
                    remote="gd",
                    rclone_config=self.external,
                    rclone_transport="cli",
                ),
            ),
        )
        self.config = config
        self.mount = self.root / "drive"
        self.mount.mkdir()
        self.during_sync = lambda: None
        self.ended = threading.Event()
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
        (self.handle,) = controller.credentials
        self.handle.refresh()
        controller._watch_credentials()
        self.mounted = True
        controller.drive_resolver = lambda _: (
            DRIVE if self.mounted else "OTHER:1234-abcd"
        )
        controller.apps = create_autospec(AppManager, instance=True)
        controller.apps.refresh.return_value = set()
        self.hub = config.hub

    def cloud(self):
        """The cloud endpoint as the daemon builds it for a run."""
        (endpoint,) = (
            item
            for item in self.controller._engine(NoneUI()).endpoints
            if item.name == "cloud"
        )
        return endpoint

    def engine(self):
        """An engine that only uses the real endpoint's run hooks."""
        test = self

        class Engine:
            def sync(self, *, dry_run=False):
                endpoint = test.cloud()
                endpoint.begin_run()
                seen = test.hub.read_bytes()
                cloud = test.handle.copy_exists()
                action, test.during_sync = test.during_sync, lambda: None
                action()
                endpoint.end_run()
                test.runs.append((seen, cloud))
                test.ended.set()
                return SyncResult(
                    current=None, action="unchanged", classifications={}
                )

        return Engine()

    def attach(self):
        self.hub.write_bytes(b"before")
        self.controller.apps.reset_mock()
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

    def depart(self, command, **fields):
        with patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=True
        ):
            self.controller.handle(
                validate_request(
                    {
                        "command": command,
                        "drive_id": DRIVE,
                        "ui": "none",
                        **fields,
                    }
                )
            )


class DownRaceTest(DepartureCase):
    def test_down_syncs_the_last_save_with_the_cloud(self):
        # A run that read the hub before the save ends while KeePassXC
        # closes. (No run can start then: it needs the ``app_gate``.)
        self.attach()
        controller = self.controller
        controller.leases.take(APP_LEASE, "app")
        started, finish = threading.Event(), threading.Event()

        def wait():
            started.set()
            self.assertTrue(finish.wait(10))

        self.during_sync = wait
        running = controller.queue_sync({"ui": "none"})
        self.assertTrue(started.wait(10))

        def stop_started():
            # ``down`` was accepted, so the provider's action ran.
            self.pull()
            self.hub.write_bytes(b"saved on closing")
            finish.set()
            self.assertTrue(self.ended.wait(10))

        controller.apps.stop_started.side_effect = stop_started
        self.ended.clear()
        self.depart("down")
        running.result(timeout=10)
        self.assertEqual(self.runs[0], (b"before", True))
        self.assertEqual(self.runs[-1], (b"saved on closing", True))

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

    def test_an_old_down_does_not_detach_a_drive_plugged_again(self):
        # Both were accepted, and the newer one got the gate first.
        for command in ("down", "detach"):
            with self.subTest(command):
                self.attach()
                self.depart(command, drive_event=True)
                self.controller._reconcile_drives()
                self.assertTrue(self.hub.exists())
                self.controller.apps.stop_started.assert_not_called()
                self.assertIn(f"drive:{DRIVE}", self.controller.leases.leases)

    def test_a_drive_event_releases_a_drive_that_is_gone(self):
        for command in ("down", "detach"):
            with self.subTest(command):
                self.mounted = True
                self.attach()
                self.mounted = False
                self.depart(command, drive_event=True)
                self.assertEqual(self.controller.leases.leases, {})

    def test_a_mounted_drive_can_be_released_by_hand(self):
        for command in ("down", "detach"):
            with self.subTest(command):
                self.attach()
                self.depart(command)
                self.controller._reconcile_drives()
                self.assertEqual(self.controller.leases.leases, {})

    def test_the_copy_goes_after_a_departure_that_failed(self):
        self.attach()

        def fail():
            self.pull()
            raise RuntimeError("synthetic")

        self.during_sync = fail
        with self.assertRaisesRegex(RuntimeError, "synthetic"):
            self.depart("detach")
        self.assertFalse(self.controller._credentials_held())
        self.controller._watch_credentials()
        self.assertFalse(self.handle.copy_exists())

    def test_the_copy_goes_after_a_departure_with_leases_left(self):
        self.attach()
        controller = self.controller
        controller.leases.take(APP_LEASE, "app")
        self.pull()
        self.depart("detach")
        self.assertTrue(self.handle.copy_exists())
        controller._watch_credentials()
        self.assertTrue(controller.triggers.ready())
        controller.triggers.start()
        controller.queue_sync().result(timeout=10)
        self.assertFalse(self.handle.copy_exists())

    def test_a_question_drops_the_copy_also_during_a_departure(self):
        endpoint = self.cloud()
        release = self.controller.hold_credentials({"command": "detach"})
        self.external.unlink()
        endpoint.end_run()
        self.assertTrue(self.handle.copy_exists())
        endpoint.pause_run()
        self.assertFalse(self.handle.copy_exists())
        release()
        release()
        self.assertEqual(self.controller.departures, 0)

    def test_the_copy_is_held_from_acceptance(self):
        # The provider withdraws its file once the client has returned,
        # while the request may still wait behind another one.
        self.attach()
        controller = self.controller
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        server = Server(self.config, controller=controller)
        client = Connection(ours)
        client.socket.settimeout(10)
        thread = threading.Thread(target=server._client, args=(theirs,))
        server.slots.acquire()
        # Every worker is busy, so the request is not even looked at.
        free = threading.Event()
        self.addCleanup(free.set)
        for _ in range(4):
            controller.requests.submit(free.wait, 30)
        with controller.lifecycle_gate:
            thread.start()
            client.send(
                {
                    "command": "detach",
                    "drive_id": DRIVE,
                    "drive_event": True,
                    "wait": False,
                    "ui": "none",
                }
            )
            self.assertEqual(client.receive()["type"], "accepted")
            self.pull()
            controller.queue_sync({"ui": "none"}).result(timeout=10)
            controller.leases.release(f"drive:{DRIVE}")
            controller._watch_credentials()  # with no lease left either
            self.assertTrue(self.handle.copy_exists())
        free.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        deadline = time.monotonic() + 10
        while controller._credentials_held():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual([cloud for _, cloud in self.runs], [True, True])
        controller._watch_credentials()
        self.assertFalse(self.handle.copy_exists())

    def test_a_daemon_without_the_field_still_gets_the_departure(self):
        refusal = DaemonRefused("unknown request field")
        argv = ["--no-wait", "down", "--drive-id", DRIVE, "--drive-event"]
        for replies, status in (
            ([refusal, {"action": "accepted"}], 0),
            ([DaemonRefused("synthetic")], 1),
        ):
            with (
                self.subTest(status=status),
                patch("kp_sync.cli.load_config", return_value=self.config),
                patch.object(
                    Client, "request", autospec=True, side_effect=replies
                ) as request,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(argv), status)
            sent = [call.kwargs for call in request.call_args_list]
            self.assertTrue(sent[0]["drive_event"])
            self.assertEqual(len(sent), len(replies))
            for fields in sent[1:]:
                self.assertNotIn("drive_event", fields)
                self.assertEqual(fields["drive_id"], DRIVE)

    def test_drive_event_is_only_a_departure_s_field(self):
        for command, value in (("up", True), ("sync", True), ("down", "x")):
            with self.subTest(command), self.assertRaises(ProtocolError):
                validate_request({"command": command, "drive_event": value})


if __name__ == "__main__":
    unittest.main()
