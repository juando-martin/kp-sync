# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A drive that goes without an event is handled as if it had come."""

import json
import unittest
from unittest.mock import call, patch

import kp_sync.engine
from kp_sync.daemon.protocol import ProtocolError, validate_request
from kp_sync.drives import DriveInspectionError, DriveUnidentified
from kp_sync.ui.none import NoneUI
from tests.test_down_races import DRIVE, DepartureCase

LEASE = f"drive:{DRIVE}"


class MissedDepartureTest(DepartureCase):
    def setUp(self):
        super().setUp()
        safe = patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=True
        )
        safe.start()
        self.addCleanup(safe.stop)
        self.stop = self.controller.apps.stop_started

    def arrive(self, command):
        self.mounted = True
        self.hub.write_bytes(b"before")
        self.controller.apps.reset_mock()
        with patch.object(
            self.controller, "_run", return_value={"action": "started"}
        ):
            self.controller.handle(
                {
                    "command": command,
                    "mountpoint": str(self.mount),
                    "drive_id": DRIVE,
                    "ui": "none",
                }
            )
        self.runs.clear()

    def scan(self):
        """One periodic check, and whatever it started."""
        accepted = []
        accept = self.controller.accept

        def noted(*args, **kwargs):
            accepted.append(accept(*args, **kwargs))
            return accepted[-1]

        self.controller.next_drive_scan = 0
        self.controller.tick_retry_at.pop("drives", None)
        with patch.object(self.controller, "accept", noted):
            self.controller.tick()
        for future in accepted:
            future.exception(timeout=10)
        return len(accepted)

    def test_the_check_undoes_what_the_arrival_did(self):
        for command, ends in (("up", True), ("attach", False)):
            with self.subTest(command):
                self.arrive(command)
                self.assertEqual(self.scan(), 0)
                self.mounted = False
                self.assertEqual(self.scan(), 1)
                self.assertNotIn(LEASE, self.controller.leases.leases)
                self.assertEqual(self.stop.called, ends)
                self.assertEqual(self.hub.exists(), not ends)
                self.assertGreaterEqual(len(self.runs), 1)
                self.assertEqual(self.scan(), 0)

    def test_a_record_without_a_mode_is_only_detached(self):
        self.arrive("up")
        path = self.controller.directory / "drives" / f"{DRIVE}.json"
        record = json.loads(path.read_text())
        self.assertEqual(record.pop("mode"), "main")
        path.write_text(json.dumps(record))
        self.mounted = False
        self.assertEqual(self.scan(), 1)
        self.stop.assert_not_called()
        self.assertEqual(self.controller.leases.leases, {})

    def test_the_real_event_is_not_handled_twice(self):
        for first in ("check", "event"):
            with self.subTest(first):
                self.arrive("up")
                self.mounted = False
                if first == "check":
                    self.scan()
                    self.stop.reset_mock()
                    self.depart("down", drive_event=True)
                    self.stop.assert_not_called()
                else:
                    self.depart("down", drive_event=True)
                    self.assertEqual(self.scan(), 0)
                    # A check that saw it before the event was handled.
                    self.runs.clear()
                    self.controller._depart(DRIVE)
                    self.controller.requests.shutdown(wait=True)
                    self.assertEqual(self.runs, [])

    def test_a_check_queued_behind_the_real_event_does_nothing(self):
        self.arrive("up")
        self.mounted = False
        self.depart("down", drive_event=True)
        self.stop.reset_mock()  # KeePassXC may be open again by now
        result = self.controller.handle(
            {
                "command": "down",
                "drive_id": DRIVE,
                "drive_event": True,
                "found_gone": True,
            }
        )
        self.assertEqual(result, {"action": "drive event ignored"})
        self.stop.assert_not_called()

    def test_a_different_real_event_and_one_by_hand_are_handled(self):
        for fields in ({"drive_event": True}, {}):
            with self.subTest(fields):
                # Attached by hand, so the check only detaches it.
                self.arrive("attach")
                self.mounted = False
                self.scan()
                self.stop.assert_not_called()
                self.depart("down", **fields)
                self.stop.assert_called_once()

    def test_the_next_departure_after_a_new_arrival_is_handled(self):
        self.arrive("up")
        self.mounted = False
        self.scan()
        self.arrive("up")
        self.mounted = False
        self.depart("down", drive_event=True)
        self.stop.assert_called_once()

    def test_a_drive_back_before_the_check_s_request_is_kept(self):
        self.arrive("up")
        self.mounted = False
        accept = self.controller.accept

        def back(request, owner=None):
            self.mounted = True
            return accept(request, owner)

        with patch.object(self.controller, "accept", back):
            self.scan()
        self.stop.assert_not_called()
        self.assertIn(LEASE, self.controller.leases.leases)
        self.mounted = False
        self.assertEqual(self.scan(), 1)
        self.stop.assert_called_once()

    def test_a_failed_check_leaves_the_real_event_to_be_handled(self):
        self.arrive("up")
        self.mounted = False
        self.stop.side_effect = RuntimeError("synthetic")
        marks = []
        gate = self.controller.lifecycle_gate

        class Gate:
            def __enter__(self):
                gate.acquire()

            def __exit__(gate_self, *_):
                marks.append(dict(self.controller.found_gone))
                gate.release()

        self.controller.lifecycle_gate = Gate()
        self.scan()
        self.controller.lifecycle_gate = gate
        # Forgotten before a waiting event can get the gate.
        self.assertEqual(marks[-1], {})
        self.stop.side_effect = None
        self.stop.reset_mock()
        self.depart("down", drive_event=True)
        self.stop.assert_called_once()

    def test_an_unknown_mount_table_means_nothing_is_gone(self):
        self.arrive("up")

        def broken(_):
            raise DriveInspectionError("synthetic lsblk failure")

        self.controller.drive_resolver = broken
        self.assertEqual(self.scan(), 0)
        self.assertIn(LEASE, self.controller.leases.leases)

    def test_a_drive_that_cannot_be_identified_is_not_gone(self):
        self.arrive("up")
        real = self.controller.drive_resolver

        def unidentified(_):
            raise DriveUnidentified("synthetic")

        self.controller.drive_resolver = unidentified
        self.assertEqual(self.scan(), 0)
        self.assertIn(LEASE, self.controller.leases.leases)
        self.stop.assert_not_called()
        # The same just after the check found it gone.
        self.controller.drive_resolver = real
        self.mounted = False
        accept = self.controller.accept

        def back(request, owner=None):
            self.controller.drive_resolver = unidentified
            return accept(request, owner)

        with patch.object(self.controller, "accept", back):
            self.scan()
        self.stop.assert_not_called()
        self.assertEqual(self.controller.found_gone, {})
        # The real event still counts.
        self.depart("down", drive_event=True)
        self.stop.assert_called_once()

    def test_another_drive_in_its_place_means_gone(self):
        self.arrive("up")
        self.controller.drive_resolver = lambda _: "OTHER:5678-ABCD"
        self.assertEqual(self.scan(), 1)
        self.stop.assert_called_once()

    def test_a_drive_gone_while_the_daemon_was_down_is_found(self):
        from kp_sync.daemon.server import Controller

        self.arrive("up")
        self.mounted = False
        again = Controller(
            self.config,
            engine_factory=lambda ui: self.engine(),
            drive_resolver=self.controller.drive_resolver,
        )
        self.addCleanup(again.watch.close)
        self.addCleanup(lambda: again.pool.shutdown(wait=True))
        self.addCleanup(lambda: again.requests.shutdown(wait=True))
        self.assertLessEqual(again.next_drive_scan, again.clock())
        again.apps = self.controller.apps
        self.controller = again
        again.tick()
        with again.lifecycle_gate:
            pass
        again.requests.shutdown(wait=True)
        self.stop.assert_called_once()

    def test_a_lease_or_a_record_alone_is_enough(self):
        record = self.controller.directory / "drives" / f"{DRIVE}.json"
        for left in ("lease", "record"):
            with self.subTest(left):
                self.arrive("up")
                self.mounted = False
                if left == "lease":
                    record.unlink()  # by a sync without the daemon
                else:
                    self.controller.leases.release(LEASE)
                self.assertEqual(self.scan(), 1)
                self.assertFalse(record.exists())
                self.assertEqual(self.controller.leases.leases, {})
                self.assertEqual(self.stop.called, left == "record")

    def test_a_waiting_check_is_not_repeated(self):
        self.arrive("up")
        self.mounted = False
        controller = self.controller
        with patch.object(
            controller, "accept", wraps=controller.accept
        ) as accept:
            with controller.lifecycle_gate:
                for _ in range(3):
                    controller.next_drive_scan = 0
                    controller.tick()
            controller.requests.shutdown(wait=True)
        accept.assert_called_once()
        self.stop.assert_called_once()

    def test_a_mounted_drive_without_a_lease_is_synchronized(self):
        self.arrive("attach")
        self.controller.leases.release(LEASE)
        self.controller.triggers.due = None
        self.controller.next_drive_scan = 0
        with patch.object(self.controller.triggers, "trigger") as trigger:
            self.controller.tick()
            trigger.assert_any_call(immediate=True)
            trigger.reset_mock()
            self.controller.next_drive_scan = 0
            self.controller.tick()
            self.assertNotIn(call(immediate=True), trigger.mock_calls)
        self.assertIn(LEASE, self.controller.leases.leases)

    def test_a_sync_leaves_stale_records_to_the_check(self):
        self.controller.next_drive_scan = float("inf")
        self.controller._engine(NoneUI())
        kwargs = kp_sync.engine.list_drives.call_args.kwargs
        self.assertIs(kwargs["remove_stale"], False)
        self.assertLessEqual(
            self.controller.next_drive_scan, self.controller.clock()
        )

    def test_clients_cannot_send_the_check_s_own_field(self):
        with self.assertRaises(ProtocolError):
            validate_request({"command": "down", "found_gone": True})


if __name__ == "__main__":
    unittest.main()
