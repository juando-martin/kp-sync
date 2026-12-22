# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The daemon's event stream for the GUI (``subscribe``)."""

import queue
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from kp_sync.daemon.client import (
    Client,
    ClientError,
    DaemonUnavailable,
    Subscription,
)
from kp_sync.daemon.protocol import ProtocolError, validate_request
from kp_sync.daemon.server import Server
from kp_sync.pending import PendingStore
from tests.test_upgrade import Base


class EventStreamTest(Base):
    def setUp(self):
        super().setUp()
        patcher = patch.object(Server, "EVENT_POLL", 0.02)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, **kwargs):
        return Client(self.config, directory=self.run, **kwargs)

    def listen(self, subscription):
        """Collect events in a thread; returns the queue and thread."""
        events = queue.Queue()

        def read():
            try:
                for event in subscription:
                    events.put(event)
            except Exception as exc:
                events.put(exc)
            events.put(None)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(subscription.close)
        return events

    def next_event(self, events, kind, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                event = events.get(timeout=0.1)
            except queue.Empty:
                continue
            self.assertNotIsInstance(event, Exception)
            self.assertIsNotNone(event, "the stream ended")
            if event["event"] == kind:
                return event
        self.fail(f"no {kind} event")

    def finished_sync(self, events, seconds=5):
        """The next ``sync`` event of a finished run: the start of that
        run (``last`` not yet set) may or may not reach the stream
        first, depending on timing."""
        deadline = time.monotonic() + seconds
        while True:
            event = self.next_event(
                events, "sync", max(deadline - time.monotonic(), 0.1)
            )
            if not event["syncing"] and event["last"] is not None:
                return event

    def assert_ends(self, events, seconds=5):
        """The stream ends, without an error, within ``seconds``."""
        deadline = time.monotonic() + seconds
        while True:
            event = events.get(timeout=max(deadline - time.monotonic(), 0))
            self.assertNotIsInstance(event, Exception)
            if event is None:
                return

    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_the_first_events_give_the_current_state(self):
        with self.real_daemon():
            events = self.listen(self.client().subscribe())
            sync = self.next_event(events, "sync")
            self.assertEqual(
                (sync["type"], sync["syncing"], sync["runs"], sync["last"]),
                ("event", False, 0, None),
            )
            self.assertEqual(self.next_event(events, "leases")["leases"], [])
            self.assertEqual(self.next_event(events, "decisions")["count"], 0)

    def test_lease_changes_are_sent(self):
        with self.real_daemon() as controller:
            events = self.listen(self.client().subscribe())
            self.next_event(events, "leases")
            with controller.guard:
                controller.leases.take("drive:X", "drive")
            self.assertEqual(
                self.next_event(events, "leases")["leases"],
                [{"name": "drive:X", "kind": "drive"}],
            )
            with controller.guard:
                controller.leases.release("drive:X")
            self.assertEqual(self.next_event(events, "leases")["leases"], [])

    def test_a_sync_is_sent_while_running_and_when_it_ends(self):
        with self.real_daemon() as controller:
            events = self.listen(self.client().subscribe())
            self.next_event(events, "sync")
            with controller.sync_gate:
                self.assertTrue(self.next_event(events, "sync")["syncing"])
            self.assertFalse(self.next_event(events, "sync")["syncing"])
            controller.sync({"ui": "none"})
            ended = self.finished_sync(events)
            self.assertEqual(ended["runs"], 1)
            self.assertEqual(ended["last"]["run"], 1)
            self.assertIsInstance(ended["last"]["action"], str)
            self.assertNotEqual(ended["last"]["action"], "failed")
            self.assertFalse(ended["last"]["dry_run"])

    def test_a_failed_sync_is_reported_as_failed(self):
        with self.real_daemon() as controller:
            events = self.listen(self.client().subscribe())
            self.next_event(events, "sync")
            with (
                patch.object(
                    controller,
                    "engine_factory",
                    Mock(side_effect=RuntimeError("broken")),
                ),
                self.assertRaises(RuntimeError),
            ):
                controller.sync({"ui": "none"})
            last = self.finished_sync(events)["last"]
            self.assertEqual(last["action"], "failed")

    def test_decisions_are_counted_without_their_content(self):
        with self.real_daemon():
            events = self.listen(self.client().subscribe())
            self.next_event(events, "decisions")
            PendingStore(self.run).save("Bank: personal", "Secret Title")
            event = self.next_event(events, "decisions")
            self.assertEqual(event["count"], 1)
            self.assertNotIn("Secret", repr(event))
            self.assertNotIn("Bank", repr(event))

    def test_a_subscriber_holds_no_lease_and_ends_with_the_daemon(self):
        with self.real_daemon() as controller:
            events = self.listen(self.client().subscribe())
            self.next_event(events, "decisions")
            self.assertEqual(controller.leases.leases, {})
        # The daemon stopped: the stream ends without an error.
        self.assert_ends(events)

    def test_closing_ends_the_stream_and_frees_the_place(self):
        with self.real_daemon():
            subscriptions = [
                self.client().subscribe()
                for _ in range(Server.MAX_SUBSCRIBERS)
            ]
            for subscription in subscriptions[1:]:
                self.addCleanup(subscription.__exit__)
            events = self.listen(subscriptions[0])
            self.next_event(events, "decisions")
            subscriptions[0].close()
            self.assert_ends(events)

            def free():
                try:
                    self.client().subscribe().__exit__()
                except ClientError:
                    return False
                return True

            self.wait_for(free)

    def test_subscribers_are_limited(self):
        with self.real_daemon():
            subscriptions = [
                self.client().subscribe()
                for _ in range(Server.MAX_SUBSCRIBERS)
            ]
            for subscription in subscriptions:
                self.addCleanup(subscription.__exit__)
            with self.assertRaisesRegex(ClientError, "too many"):
                self.client().subscribe()
            # Requests still get their places.
            self.assertIn("leases", self.client().request("status"))

    def test_subscribing_never_starts_a_daemon(self):
        starter = Mock()
        with self.assertRaises(DaemonUnavailable):
            self.client(starter=starter).subscribe()
        starter.assert_not_called()


class SubscribeRequestTest(unittest.TestCase):
    def test_subscribe_carries_nothing_but_itself(self):
        validate_request({"version": 1, "command": "subscribe", "wait": True})
        for extra in (
            {"environment": {"DISPLAY": ":0"}},
            {"debug": True},
            {"wait": False},
            {"ui": "gui"},
            {"dry_run": False},
        ):
            with self.subTest(extra), self.assertRaises(ProtocolError):
                validate_request({"command": "subscribe", **extra})

    def test_a_malformed_event_is_an_error_not_an_end(self):
        connection = Mock()
        connection.receive.side_effect = [
            {"type": "accepted"},
            {"type": "result", "result": {}},
        ]
        with self.assertRaises(ProtocolError):
            list(Subscription(connection))
        connection.close.assert_called()

    def test_an_unreadable_line_is_an_error_not_an_end(self):
        connection = Mock()
        connection.receive.side_effect = [
            {"type": "accepted"},
            ProtocolError("invalid protocol JSON"),
        ]
        with self.assertRaisesRegex(ProtocolError, "invalid protocol JSON"):
            list(Subscription(connection))
        connection.close.assert_called()

    def test_a_refusal_closes_the_connection(self):
        connection = Mock()
        connection.receive.return_value = {
            "type": "error",
            "message": "unknown daemon request",
        }
        with self.assertRaisesRegex(ClientError, "unknown daemon request"):
            Subscription(connection)
        connection.close.assert_called_once()
        connection.send.assert_called_once_with(
            {"command": "subscribe", "wait": True}
        )


if __name__ == "__main__":
    unittest.main()
