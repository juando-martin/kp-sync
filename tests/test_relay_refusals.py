# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Clients a relay refused, kept for the Relays page (PLAN 40)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.relay import hosts, refusals
from kp_sync.relay.channel import Channel


class RefusalsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name)

    def test_recorded_counted_newest_first_and_private(self):
        refusals.record(self.run_dir, "win", "10.1.2.3", now=1000)
        refusals.record(self.run_dir, "win", "10.1.2.4", now=2000)
        refusals.record(self.run_dir, "win", "10.1.2.3", now=3000)
        refusals.record(self.run_dir, "win", "not an address", now=3500)
        refusals.record(self.run_dir, "other", "10.9.9.9", now=3000)
        found = refusals.recent(self.run_dir, "win", now=4000)
        self.assertEqual(
            [(item["peer"], item["count"]) for item in found],
            [("10.1.2.3", 2), ("10.1.2.4", 1)],
        )
        self.assertEqual(found[0]["last"], "1970-01-01T00:50:00+00:00")
        path = self.run_dir / "relay" / "refusals-win.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        # Older than a week: gone.
        later = 2000 + refusals.MAX_AGE
        self.assertEqual(
            [
                item["peer"]
                for item in refusals.recent(self.run_dir, "win", now=later)
            ],
            ["10.1.2.3"],
        )
        # Not this program's file, or not addresses: ignored.
        path.chmod(0o644)
        self.assertEqual(refusals.recent(self.run_dir, "win", now=4000), [])
        path.chmod(0o600)
        path.write_text(json.dumps({"<b>x</b>": {"last": 4000, "count": 1}}))
        self.assertEqual(refusals.recent(self.run_dir, "win", now=4000), [])

    def test_only_the_newest_are_kept(self):
        for number in range(refusals.KEEP + 5):
            refusals.record(
                self.run_dir, "win", f"10.0.0.{number}", now=1000 + number
            )
        found = refusals.recent(self.run_dir, "win", now=2000)
        self.assertEqual(len(found), refusals.KEEP)
        self.assertEqual(found[0]["peer"], f"10.0.0.{refusals.KEEP + 4}")

    def test_the_channel_reports_refusals(self):
        seen = []
        channel = Channel("win", {}, "/sock", on_refused=seen.append)
        channel._handle({"ev": "rejected", "peer": "10.1.2.3"})
        channel._handle({"ev": "key-removed", "reason": "exit"})
        self.assertEqual(seen, ["10.1.2.3"])

        def broken(peer):
            raise OSError("no space")

        # A failure to record is logged, never stops the channel.
        channel = Channel("win", {}, "/sock", on_refused=broken)
        with patch("kp_sync.relay.channel.log.error") as error:
            channel._handle({"ev": "rejected", "peer": "10.1.2.3"})
        self.assertIn("cannot record", error.call_args[0][0])
        Channel("win", {}, "/sock")._handle({"ev": "rejected", "peer": "x"})


class CoversTest(unittest.TestCase):
    def test_entries_without_lookups(self):
        cases = [
            (["*"], "10.1.2.3", True),
            (["10.1.2.3"], "10.1.2.3", True),
            (["10.1.2.3"], "10.1.2.4", False),
            (["10.0.0.0/8"], "10.1.2.3", True),
            (["192.168.0.0/16"], "10.1.2.3", False),
            (["10.1.*.*"], "10.1.2.3", True),
            (["10.2.*.*"], "10.1.2.3", False),
            (["pc.example"], "10.1.2.3", False),
            (["bad entry"], "10.1.2.3", False),
            (["10.1.2.3"], "::ffff:10.1.2.3", True),
            (["*"], "not an address", False),
        ]
        for entries, peer, expected in cases:
            with self.subTest(entries=entries, peer=peer):
                self.assertEqual(hosts.covers(entries, peer), expected)


if __name__ == "__main__":
    unittest.main()
