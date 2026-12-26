# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``drive-sync --reason``: what a drive that may stay does, and that a
retired drive neither starts nor ends anything."""

import contextlib
import io
import os
import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, create_autospec, patch

from kp_sync.daemon.client import ClientError
from kp_sync.daemon.protocol import ProtocolError, validate_request
from kp_sync.daemon.systemd import SystemdUser, take_display
from kp_sync.drive_sync import drive_sync
from kp_sync.state import HistoryState
from tests.test_down_races import DRIVE, DepartureCase

LEASE = f"drive:{DRIVE}"


class ReasonTest(DepartureCase):
    def setUp(self):
        super().setUp()
        self.stop = self.controller.apps.stop_started
        self.start = self.controller.apps.start
        #: In order: syncs (with the drive or without) and stops.
        self.events = []
        self.stop.side_effect = lambda: self.events.append("stop")
        engine = self.engine

        def recorded():
            held = LEASE in self.controller.leases.leases
            self.events.append("sync with drive" if held else "sync")
            return engine()

        self.engine = recorded

    def send(self, command, **fields):
        self.events.clear()
        self.start.reset_mock()
        with patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=True
        ):
            request = {"command": command, "drive_id": DRIVE, "ui": "none"}
            return self.controller.handle(
                validate_request({**request, **fields})
            )

    def arrive(self, command="up", **fields):
        self.mounted = True
        self.hub.write_bytes(b"before")
        return self.send(command, mountpoint=str(self.mount), **fields)

    def retire(self):
        patcher = patch.object(
            HistoryState, "decommissioned", return_value={LEASE}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def attached(self):
        return LEASE in self.controller.leases.leases

    def test_a_logout_syncs_with_the_drive_before_and_after_closing(self):
        self.arrive()
        self.send("down", reason="logout")
        self.assertEqual(
            self.events, ["sync with drive", "stop", "sync with drive"]
        )
        self.assertFalse(self.attached())
        self.assertFalse(self.hub.exists())

    def test_a_repeated_arrival_after_the_release_starts_nothing(self):
        self.arrive()
        lease = self.controller.leases.leases[LEASE]
        self.send("down", reason="logout")
        self.arrive("attach")  # a later stay does not make it valid
        self.start.reset_mock()
        self.controller.accept(
            {
                "command": "up",
                "drive_id": DRIVE,
                "ui": "none",
                "mountpoint": str(self.mount),
                "repeated": lease,
            }
        ).result(5)
        self.assertEqual(self.controller.leases.leases[LEASE], lease)
        self.start.assert_not_called()

    def test_a_logout_that_leaves_changes_behind_keeps_the_drive(self):
        outcomes = (
            {"pending": "synthetic"},
            {"missing": (LEASE,)},
            {"missing": ("cloud:gd",)},
        )
        working = self.controller.engine_factory
        for changes in outcomes:
            for command, arrival in (("down", "up"), ("detach", "attach")):
                with self.subTest(changes, command=command):
                    self.controller.engine_factory = working
                    self.arrive(arrival)

                    def factory(ui):
                        engine = working(ui)
                        run = engine.sync
                        engine.sync = lambda **options: replace(
                            run(**options), **changes
                        )
                        return engine

                    self.controller.engine_factory = factory
                    self.send(command, reason="logout")
                    kept = changes != outcomes[-1]
                    self.assertEqual(self.attached(), kept)

    def test_a_drive_kept_by_the_logout_does_not_keep_applications(self):
        other = "drive:OTHER:5678"
        self.arrive()
        self.controller.leases.take(other, "drive")
        self.controller.leaving.add(other)
        self.send("down", reason="logout")
        self.assertIn("stop", self.events)
        # A logout itself says so, before its synchronization.
        self.arrive()
        self.controller.engine_factory = lambda ui: 1 / 0
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(ZeroDivisionError),
        ):
            self.send("down", reason="logout")
        self.assertIn(LEASE, self.controller.leaving)
        self.controller.engine_factory = lambda ui: self.engine()
        self.arrive()  # a new login
        self.assertNotIn(LEASE, self.controller.leaving)

    def repeat(self, lease):
        self.start.reset_mock()
        return self.controller.accept(
            {
                "command": "up",
                "drive_id": DRIVE,
                "ui": "none",
                "mountpoint": str(self.mount),
                "repeated": lease,
            }
        ).result(5)

    def test_a_repeated_arrival_of_a_kept_drive_starts_nothing(self):
        self.arrive()
        lease = self.controller.leases.leases[LEASE]
        self.controller.leaving.add(LEASE)
        self.repeat(lease)
        self.start.assert_not_called()
        self.assertIn(LEASE, self.controller.leaving)
        self.controller.leaving.clear()
        self.repeat(lease)
        self.start.assert_called_once()

    def test_a_drive_released_while_it_is_looked_at_stays_released(self):
        self.arrive()
        lease = self.controller.leases.leases[LEASE]
        resolve = self.controller.drive_resolver

        def released(mount):
            with self.controller.guard:
                self.controller.leases.release(LEASE)
            return resolve(mount)

        self.controller.drive_resolver = released
        self.repeat(lease)
        self.assertFalse(self.attached())
        self.start.assert_not_called()

    def test_a_logout_forgets_the_arrival_that_waits_for_the_key(self):
        self.arrive()
        for identity, left in ((DRIVE, False), ("OTHER:5678", True)):
            with self.subTest(identity):
                self.arrive()
                waiting = {"command": "up", "drive_id": identity}
                self.controller.unlaunched = waiting
                self.controller.engine_factory, working = (
                    lambda ui: 1 / 0
                ), self.controller.engine_factory
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(ZeroDivisionError),
                ):
                    self.send("down", reason="logout")
                self.controller.engine_factory = working
                self.assertTrue(self.attached())
                self.assertEqual(self.controller.unlaunched is not None, left)

    def test_a_logout_in_secondary_mode_closes_nothing(self):
        self.arrive("attach")
        self.send("detach", reason="logout")
        self.assertEqual(self.events, ["sync with drive"])
        self.assertFalse(self.attached())
        self.assertTrue(self.hub.exists())

    def test_a_logout_with_another_drive_left_only_detaches(self):
        self.arrive()
        self.controller.leases.take("drive:OTHER:5678", "drive")
        self.send("down", reason="logout")
        self.assertEqual(self.events, ["sync with drive"])
        self.assertFalse(self.attached())

    def test_a_logout_whose_sync_fails_keeps_the_drive_for_the_next(self):
        self.arrive()
        working = self.controller.engine_factory
        self.controller.engine_factory = lambda ui: 1 / 0
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(ZeroDivisionError),
        ):
            self.send("down", reason="logout")
        self.assertEqual(self.events, ["stop"])
        self.assertTrue(self.attached())
        self.assertTrue(self.hub.exists())
        # As the daemon's last sync does.
        self.controller.engine_factory = working
        self.controller.queue_sync({"ui": "none"}).result(5)
        self.assertEqual(self.events, ["stop", "sync with drive"])

    def test_a_logout_asks_nobody(self):
        self.arrive()
        asked = []
        queue = self.controller.queue_sync

        def queued(request=None, connection=None):
            asked.append(request["ui"])
            return queue(request, connection)

        with patch.object(self.controller, "queue_sync", queued):
            self.send("down", reason="logout", ui="gui")
        self.assertEqual(asked, ["none", "none"])

    def test_a_logout_after_the_drive_has_gone_is_a_departure(self):
        self.arrive()
        self.mounted = False
        self.send("down", reason="logout")
        self.assertEqual(self.events, ["stop", "sync"])
        self.assertFalse(self.hub.exists())

    def test_a_drive_that_stays_is_only_synchronized(self):
        for reason in ("stopped", "resealed", "recovered"):
            for arrival, departure in (("up", "down"), ("attach", "detach")):
                with self.subTest(reason=reason, departure=departure):
                    self.arrive(arrival)
                    self.send(departure, reason=reason)
                    self.assertEqual(self.events, ["sync with drive"])
                    self.assertTrue(self.attached())
                    self.assertTrue(self.hub.exists())

    def test_the_same_reasons_for_a_drive_that_went(self):
        for reason in ("stopped", "resealed", "recovered"):
            with self.subTest(reason):
                self.arrive()
                self.mounted = False
                self.send("down", reason=reason)
                self.assertEqual(self.events, ["stop", "sync"])
                self.assertFalse(self.attached())

    def test_a_drive_found_gone_is_not_ended_twice(self):
        self.arrive()
        self.mounted = False
        self.controller._depart(DRIVE)
        self.controller.requests.shutdown(wait=True)
        self.send("down", reason="stopped")
        self.assertEqual(self.events, ["sync"])

    def systemd(self, *, stopping):
        apps = self.controller.apps
        apps.systemd = create_autospec(SystemdUser, instance=True)
        apps.systemd.is_stopping.return_value = stopping
        apps.running_pids.return_value = set()

    def shut_down(self, command):
        """A logout while systemd stops, with a sync running; then the
        daemon's own stop, after a last save by the application."""
        controller = self.controller
        self.systemd(stopping=True)
        self.arrive("up" if command == "down" else "attach")
        self.runs.clear()
        started, withdrawn = threading.Event(), threading.Event()
        self.during_sync = lambda: (started.set(), withdrawn.wait(10))
        running = controller.queue_sync({"ui": "none"})
        self.assertTrue(started.wait(10))
        request = {"command": command, "drive_id": DRIVE, "ui": "none"}
        logout = controller.accept({**request, "reason": "logout"})
        # boundvault withdraws as soon as the request is accepted.
        self.external.unlink()
        withdrawn.set()
        running.result(10)
        with patch(
            "kp_sync.daemon.rescue.hub_is_safe_to_remove", return_value=False
        ):
            logout.result(10)
        controller._watch_credentials()
        self.hub.write_bytes(b"saved while closing")
        controller.close()
        self.assertEqual(self.runs[-1], (b"saved while closing", True))
        self.assertEqual({cloud for _, cloud in self.runs}, {True})
        self.assertFalse(self.handle.copy_exists())

    def test_a_logout_at_shutdown_keeps_the_cloud_in_main_mode(self):
        self.shut_down("down")

    def test_a_logout_at_shutdown_keeps_the_cloud_in_secondary_mode(self):
        self.shut_down("detach")

    def test_a_logout_that_ends_no_session_leaves_no_credentials(self):
        self.systemd(stopping=False)
        self.arrive("attach")
        self.external.unlink()
        self.send("detach", reason="logout")
        self.controller._watch_credentials()
        self.controller._watch_credentials()
        self.assertFalse(self.handle.copy_exists())

    def test_a_stopping_daemon_keeps_the_cloud_for_its_final_sync(self):
        self.systemd(stopping=True)
        self.arrive()
        self.external.unlink()
        self.controller.stopping = True
        self.controller.queue_sync({"ui": "none"}).result(10)
        self.controller.close()
        self.assertTrue(self.runs[-1][1])
        self.assertFalse(self.handle.copy_exists())

    def test_they_end_nothing_for_a_drive_that_is_not_attached(self):
        self.hub.write_bytes(b"before")
        self.send("down", reason="stopped")
        self.assertEqual(self.events, ["sync"])
        self.assertTrue(self.hub.exists())

    def test_publishing_again_attaches_without_starting(self):
        for reason in ("resealed", "recovered"):
            with self.subTest(reason):
                self.arrive(reason=reason)
                self.start.assert_not_called()
                self.assertTrue(self.attached())
                # Still a main drive: its departure ends the session.
                self.mounted = False
                self.send("down", drive_event=True)
                self.assertEqual(self.events, ["stop", "sync"])
        self.arrive()
        self.start.assert_called_once()

    def test_a_retired_drive_starts_and_ends_nothing(self):
        self.retire()
        self.assertEqual(self.arrive()["action"], "drive is retired")
        self.start.assert_not_called()
        self.send("down", reason="logout")
        self.assertNotIn("stop", self.events)
        self.arrive()
        self.mounted = False
        self.send("down", drive_event=True)
        self.assertEqual(self.events, ["sync"])
        self.assertTrue(self.hub.exists())

    def test_sealing_a_retired_drive_again_changes_nothing_here(self):
        # drive-retire: detached while plugged in, marked, sealed again;
        # boundvault then withdraws, and may publish what is left.
        self.arrive()
        self.send("detach")
        self.assertFalse(self.attached())
        path = self.controller.directory / "state.json"
        state = HistoryState.load(path) if path.exists() else HistoryState()
        state.mark_drive(LEASE, "decommissioned", "alpha")
        state.save(path)
        for command, reason in (
            ("down", "stopped"),
            ("down", "resealed"),
            ("detach", "resealed"),
        ):
            with self.subTest(command=command, reason=reason):
                self.send(command, reason=reason)
                self.assertEqual(self.events, ["sync"])
                self.assertFalse(self.attached())
                self.assertTrue(self.hub.exists())
                self.assertEqual(
                    HistoryState.load(path).decommissioned(), {LEASE}
                )
        # Named still, because the seal failed: it starts nothing.
        self.arrive(reason="resealed")
        self.start.assert_not_called()
        self.assertEqual(HistoryState.load(path).decommissioned(), {LEASE})

    def test_a_retired_drive_does_not_keep_the_session_open(self):
        self.arrive()
        with patch.object(
            HistoryState, "decommissioned", return_value={"drive:OLD:1"}
        ):
            self.controller.leases.take("drive:OLD:1", "drive")
            self.mounted = False
            self.send("down", drive_event=True)
        self.assertEqual(self.events, ["stop", "sync"])

    def test_an_unreadable_history_retires_nothing(self):
        self.arrive()
        with patch.object(
            HistoryState, "load", side_effect=ValueError("synthetic")
        ):
            self.assertEqual(self.controller._retired_drives(), set())


class SubmitTest(unittest.TestCase):
    def submit(
        self,
        action,
        reason,
        *,
        running=True,
        stopping=False,
        answer=0,
        result=0,
    ):
        sent = []
        with (
            patch("kp_sync.drive_sync._keydisk_lock", contextlib.nullcontext),
            patch("kp_sync.drive_sync.atomic_write"),
        ):
            status = drive_sync(
                action,
                "main",
                "S:F-1",
                "/drive",
                profile="p",
                config=None,
                submit=lambda argv: sent.append(list(argv)) or answer,
                identify=lambda _: "S:F-1",
                reason=reason,
                running=lambda: running,
                stopping=stopping if callable(stopping) else lambda: stopping,
            )
        self.assertEqual(status, result)
        return sent[0] if sent else None

    def test_the_daemon_is_told_only_reasons_that_change_something(self):
        for action, reason, expected in (
            ("up", None, None),
            ("up", "mounted", None),
            ("up", "login", None),
            ("up", "resealed", "resealed"),
            ("up", "recovered", "recovered"),
            ("down", None, None),
            ("down", "unmounted", None),
            ("down", "logout", "logout"),
            ("down", "stopped", "stopped"),
            ("down", "resealed", "resealed"),
            ("down", "recovered", "recovered"),
        ):
            with self.subTest(action=action, reason=reason):
                argv = self.submit(action, reason)
                told = (
                    argv[argv.index("--reason") + 1]
                    if "--reason" in argv
                    else None
                )
                self.assertEqual(told, expected)
                self.assertEqual(
                    "--drive-event" in argv,
                    action == "down" and expected is None,
                )

    def test_no_daemon_is_started_to_hear_that_a_drive_stays(self):
        for reason in ("stopped", "resealed", "recovered"):
            self.assertIsNone(self.submit("down", reason, running=False))
        # The last changes must reach the drive.
        self.assertIsNotNone(self.submit("down", "logout", running=False))
        self.assertIsNotNone(self.submit("up", "resealed", running=False))

    def test_a_stopping_user_manager_is_left_alone(self):
        for reason in ("logout", "stopped"):
            self.assertIsNone(
                self.submit("down", reason, running=False, stopping=True)
            )
        self.assertIsNone(self.submit("down", "stopped", stopping=True))
        # A running daemon must hold the credentials from now on. It may
        # also end before it can be asked.
        for answer in (0, 1):
            argv = self.submit("down", "logout", stopping=True, answer=answer)
            self.assertIn("logout", argv)
        self.assertIsNotNone(self.submit("down", None, stopping=True))

    def test_a_shutdown_that_begins_meanwhile_is_no_failure(self):
        for reason in ("logout", "stopped"):
            self.submit(
                "down",
                reason,
                stopping=Mock(side_effect=[False, True]),
                answer=1,
            )
            # Otherwise the failure is reported.
            self.submit("down", reason, answer=1, result=1)
        # An unplugged drive is another matter.
        for reason in (None, "unmounted", "resealed"):
            self.submit("down", reason, stopping=True, answer=1, result=1)

    def test_a_reason_must_fit_the_event(self):
        for action, reason in (("up", "logout"), ("down", "login")):
            with self.assertRaises(ValueError):
                self.submit(action, reason)

    def test_the_protocol_refuses_what_it_does_not_know(self):
        for request in (
            {"command": "down", "reason": "ejecting"},
            {"command": "up", "reason": "logout"},
            {"command": "up", "reason": "stopped"},
            {"command": "sync", "reason": "logout"},
        ):
            with self.subTest(request), self.assertRaises(ProtocolError):
                validate_request(request)

    def test_a_daemon_from_before_reasons(self):
        """It must not take a drive that stays for one that goes."""
        from kp_sync.cli import main
        from kp_sync.daemon.client import Client

        for command, reason, tries in (
            ("down", "logout", 2),
            ("down", "stopped", 1),
            ("detach", "resealed", 1),
            ("up", "recovered", 2),
        ):
            seen = []

            def request(client, command, **fields):
                seen.append(fields)
                if "reason" in fields:
                    raise ClientError("unknown request field")
                return {"action": "accepted"}

            argv = ["--no-wait", command, "--drive-id", "S:F-1"]
            argv += ["--reason", reason] + (
                ["/drive"] if command == "up" else []
            )
            with (
                self.subTest(command=command, reason=reason),
                patch.object(Client, "request", request),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(argv), 0)
                self.assertEqual(len(seen), tries)


class DisplayTest(unittest.TestCase):
    def test_a_new_login_replaces_the_whole_display(self):
        old = {"WAYLAND_DISPLAY": "wayland-0", "XAUTHORITY": "/old", "A": "1"}
        for offered, expected in (
            ({"DISPLAY": ":1"}, {"DISPLAY": ":1", "A": "1"}),
            ({}, old),
            ({"DBUS_SESSION_BUS_ADDRESS": "x"}, None),
        ):
            environment = dict(old)
            take_display(environment, offered)
            self.assertEqual(
                environment,
                {**old, **offered} if expected is None else expected,
            )

    def test_the_daemon_takes_it(self):
        from kp_sync.daemon.server import adopt_display

        with patch.dict(
            os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True
        ):
            adopt_display({"DISPLAY": ":1"})
            self.assertEqual(dict(os.environ), {"DISPLAY": ":1"})


if __name__ == "__main__":
    unittest.main()
