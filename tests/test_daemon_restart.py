# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Restarting an idle daemon to apply a changed configuration."""

import unittest
from unittest.mock import Mock, patch

from kp_sync import daemon_restart as dr
from kp_sync.pending import PendingStore
from kp_sync.services import ServiceError
from tests.test_upgrade import Base


class RestartWhenIdleTest(Base):
    def restart(self):
        self.restarts = Mock()
        return dr.restart_when_idle(
            self.config, self.run, runner=self.system, restart=self.restarts
        )

    def test_no_running_daemon_is_left_for_its_next_start(self):
        self.assertIsNone(dr.restart_refusals(self.config, self.run))
        self.assertEqual(self.restart(), ("not running", []))
        self.restarts.assert_not_called()
        # Nothing started one: no socket connection, no systemctl.
        self.assertEqual(self.system.calls, [])

    def test_an_idle_real_daemon_is_restarted(self):
        with self.real_daemon():
            self.assertEqual(self.restart(), ("restarted", []))
        self.restarts.assert_called_once_with(
            self.config, "restart", runner=self.system
        )

    def test_a_lease_keeps_the_daemon_running(self):
        with self.real_daemon() as controller:
            with controller.guard:
                controller.leases.take("session:remote", "session")
            outcome, reasons = self.restart()
        self.assertEqual(outcome, "not now")
        self.assertEqual(
            reasons, ["in use: session:remote (end or recover the session)"]
        )
        self.restarts.assert_not_called()

    def test_a_running_application_keeps_the_daemon_running(self):
        with (
            self.real_daemon(),
            patch.object(dr, "use_refusals", wraps=dr.use_refusals) as used,
            patch(
                "kp_sync.upgrade.running_apps", return_value={"app:keepassxc"}
            ),
        ):
            outcome, reasons = self.restart()
        self.assertEqual(outcome, "not now")
        self.assertIn("in use: app:keepassxc (quit the application)", reasons)
        used.assert_called_once()
        self.restarts.assert_not_called()

    def test_a_running_sync_keeps_the_daemon_running(self):
        with self.real_daemon() as controller:
            controller.inflight += 1
            try:
                outcome, reasons = self.restart()
            finally:
                controller.inflight -= 1
            self.assertEqual(self.restart(), ("restarted", []))
        self.assertEqual(outcome, "not now")
        self.assertEqual(reasons, ["a synchronization is running"])

    def test_a_held_sync_slot_counts_as_syncing(self):
        with self.real_daemon() as controller:
            with controller.sync_gate:
                self.assertEqual(
                    self.restart(),
                    ("not now", ["a synchronization is running"]),
                )

    def test_a_pending_decision_keeps_the_daemon_running(self):
        PendingStore(self.run).save("k", "reason")
        with self.daemon(
            {
                "decisions": {"k": {}},
                "leases": {"pending": {"kind": "pending"}},
            }
        ):
            outcome, reasons = self.restart()
        self.assertEqual(outcome, "not now")
        self.assertEqual(
            reasons, ["1 pending decision(s): run 'kp-sync resolve'"]
        )
        self.restarts.assert_not_called()

    def test_an_unreadable_status_is_a_reason_not_a_restart(self):
        with self.daemon({}) as client:
            client.return_value.request.side_effect = RuntimeError("gone")
            outcome, reasons = self.restart()
        self.assertEqual(outcome, "not now")
        self.assertEqual(reasons, ["cannot read the daemon's status: gone"])
        self.restarts.assert_not_called()

    def test_a_failed_restart_is_raised(self):
        with self.real_daemon():
            with self.assertRaisesRegex(ServiceError, "could not"):
                dr.restart_when_idle(
                    self.config,
                    self.run,
                    runner=self.system,
                    restart=Mock(side_effect=ServiceError("could not stop")),
                )


if __name__ == "__main__":
    unittest.main()
