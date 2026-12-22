# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Retiring a machine's hub or a cloud copy (PLAN 32)."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from kp_sync.cli import main
from kp_sync.config import load_config
from kp_sync.credentials import CredentialProvider
from kp_sync.engine import SyncEngine, SyncError
from kp_sync.history import CopyRecord
from kp_sync.retire_copy import retire
from kp_sync.state import HistoryState, StateError, merge_states
from kp_sync.ui.none import NoneUI
from tests.test_credentials import FakeKeyring
from tests.test_drive_retire import NotifyingUI

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
OLD = "hub:0123456789abcdef"
CLOUD = "cloud:Old:kp"


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class CopyMarkerStateTest(unittest.TestCase):
    def history(self):
        state = HistoryState()
        state.commit(SHA_A, (), "h", (OLD, CLOUD, "drive:S:U"), size=1)
        return state

    def test_retiring_hides_older_records_from_any_store(self):
        stale = self.history()
        retired = self.history()
        self.assertTrue(retired.retire_copy(OLD, "h", name="old-laptop"))
        self.assertNotIn(OLD, retired.copies)
        self.assertEqual(retired.copy_markers[OLD].name, "old-laptop")
        for ordering in ((retired, stale), (stale, retired)):
            merged = merge_states(ordering)
            self.assertNotIn(OLD, merged.copies)
            self.assertIn(CLOUD, merged.copies)
        self.assertFalse(retired.retire_copy(OLD, "h"), "nothing left")

    def test_a_later_record_brings_it_back(self):
        # The machine is still in use: its next sync records it again,
        # with no enrolment (owner, 2026-12-12).
        retired = self.history()
        retired.retire_copy(OLD, "h")
        later = merge_states((retired,))
        later.record_copies(SHA_A, (OLD,), "old-laptop")
        for ordering in ((retired, later), (later, retired, self.history())):
            self.assertIn(OLD, merge_states(ordering).copies)

    def test_schema_four_only_while_markers_exist_and_they_expire(self):
        state = self.history()
        state.mark_drive("drive:S:U", "decommissioned", "h")
        self.assertEqual(state.to_dict()["schema_version"], 3)
        state.retire_copy(CLOUD, "h", at=ago(10))
        payload = state.to_dict()
        self.assertEqual(payload["schema_version"], 4)
        loaded = HistoryState.from_dict(json.loads(json.dumps(payload)))
        self.assertEqual(loaded.copy_markers, state.copy_markers)
        self.assertEqual(loaded.drive_markers, state.drive_markers)
        with self.assertRaises(StateError):
            HistoryState.from_dict(payload | {"schema_version": 5})
        loaded.prune(keep_days=30)
        self.assertIn(CLOUD, loaded.copy_markers)
        loaded.prune(keep_days=5)
        self.assertEqual(loaded.copy_markers, {})
        self.assertEqual(loaded.to_dict()["schema_version"], 3)

    def test_only_hub_and_cloud_copies(self):
        state = self.history()
        for identity in ("drive:S:U", "session:x", "hub:", "cloud", "x"):
            with self.assertRaises(StateError):
                state.retire_copy(identity, "h")
        with self.assertRaises(StateError):
            HistoryState.from_dict(
                state.to_dict()
                | {
                    "schema_version": 4,
                    "copy_markers": {
                        "drive:S:U": {
                            "generation": 1,
                            "at": ago(0),
                            "host": "h",
                        }
                    },
                }
            )


class RetireCopyEngineTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                CredentialProvider, "_backend", return_value=FakeKeyring()
            )
        )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        config_path = self.root / "config.toml"
        config_path.write_text(
            f'hub = {json.dumps(str(self.root / "hub.kdbx"))}\n'
            f'key_file = {json.dumps(str(self.root / "test.keyx"))}\n'
            "[sync]\nlock_timeout = 1\nmax_restarts = 1\n",
            encoding="utf-8",
        )
        self.config = load_config(
            config_path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
            hostname="test-host",
        )
        self.run_dir = self.runtime / "kp-sync"
        self.run_dir.mkdir(mode=0o700)
        self.enterContext(
            patch.dict("os.environ", {"XDG_RUNTIME_DIR": str(self.runtime)})
        )
        self.here = self.engine().hub_identity

    def engine(self, endpoints=(), ui=None):
        return SyncEngine(
            self.config,
            endpoints,
            run_directory=self.run_dir,
            baseline_stores=(),
            ui=ui or NoneUI(),
        )

    def seed(self, records):
        """``records``: identity -> (version, host, synced_at)."""
        state = HistoryState()
        state.commit(SHA_A, (), "test-host", (), size=1)
        state.commit(SHA_B, (SHA_A,), "test-host", (), size=1)
        state.commit(SHA_C, (SHA_A,), "test-host", (), size=1)
        for identity, (version, host, synced_at) in records.items():
            state.generation += 1
            state.copies[identity] = CopyRecord(
                version, state.generation, synced_at, host, version
            )
        state.save(self.run_dir / "state.json")
        return state

    def test_preview_changes_nothing_and_apply_commits(self):
        self.seed(
            {
                OLD: (SHA_A, "old-laptop", ago(60)),
                self.here: (SHA_B, "test-host", ago(0)),
            }
        )
        original = (self.run_dir / "state.json").read_bytes()
        engine = self.engine()
        preview = engine.copy_retire_preview("old-laptop")
        self.assertEqual(preview["identity"], OLD)
        self.assertEqual(preview["blockers"], [])
        self.assertTrue(preview["eligible"])
        self.assertEqual(preview["held_by"], [self.here])
        self.assertTrue(
            any("schema 4" in warning for warning in preview["warnings"])
        )
        self.assertTrue(
            any("revoke" in warning for warning in preview["warnings"])
        )
        self.assertFalse(
            any("day(s) ago" in warning for warning in preview["warnings"])
        )
        self.assertEqual((self.run_dir / "state.json").read_bytes(), original)
        with self.assertRaisesRegex(SyncError, "preview it again"):
            engine.retire_copy("old-laptop", confirm=CLOUD)
        self.assertEqual((self.run_dir / "state.json").read_bytes(), original)
        result = engine.retire_copy("old-laptop", confirm=OLD)
        self.assertTrue(result["changed"])
        state = HistoryState.load(self.run_dir / "state.json")
        self.assertNotIn(OLD, state.copies)
        self.assertEqual(state.copy_markers[OLD].name, "old-laptop")
        self.assertEqual(state.copy_markers[OLD].host, "test-host")
        again = engine.copy_retire_preview(OLD)
        self.assertFalse(again["eligible"])
        self.assertEqual(again["blockers"], [])
        self.assertEqual(again["marker"]["host"], "test-host")

    def test_blockers(self):
        self.seed(
            {
                OLD: (SHA_C, "old-laptop", ago(3)),
                CLOUD: (SHA_B, "test-host", ago(1)),
                self.here: (SHA_B, "test-host", ago(0)),
                "hub:fedcba9876543210": (SHA_C, "other", ago(0)),
            }
        )
        engine = self.engine()
        preview = engine.copy_retire_preview(OLD)
        # Only another hub holds its version: maybe this hub's earlier.
        self.assertIn("not held or merged", " ".join(preview["blockers"]))
        self.assertTrue(
            any("3 day(s) ago" in warning for warning in preview["warnings"])
        )
        with self.assertRaisesRegex(SyncError, "not held or merged"):
            engine.retire_copy(OLD, confirm=OLD)
        self.assertIn(
            "own hub",
            " ".join(engine.copy_retire_preview(self.here)["blockers"]),
        )
        (self.run_dir / "pending.json").write_text(
            json.dumps({"decisions": {f"x:{CLOUD}": {}}})
        )
        blocked = engine.copy_retire_preview(CLOUD)
        self.assertIn("pending decision", " ".join(blocked["blockers"]))
        self.assertNotIn("revoke", " ".join(blocked["warnings"]))

    def test_a_session_does_not_hold_the_version(self):
        state = HistoryState()
        state.commit(SHA_A, (), "h", (OLD, "session:r:aa"), size=1)
        state.save(self.run_dir / "state.json")
        preview = self.engine().copy_retire_preview(OLD)
        self.assertEqual(preview["held_by"], [])
        self.assertFalse(preview["eligible"])

    def test_an_enabled_cloud_endpoint_is_refused(self):
        class Endpoint:
            identity = CLOUD

            def forget_observations(self):
                pass

        self.seed(
            {
                CLOUD: (SHA_B, "test-host", ago(30)),
                self.here: (SHA_B, "test-host", ago(0)),
            }
        )
        engine = self.engine()
        engine.endpoints = (Endpoint(),)
        self.assertIn(
            "enabled endpoint",
            " ".join(engine.copy_retire_preview(CLOUD)["blockers"]),
        )

    def test_resolution(self):
        self.seed(
            {
                OLD: (SHA_B, "twin", ago(30)),
                "hub:1111111111111111": (SHA_B, "twin", ago(30)),
                "hub:old-laptop": (SHA_B, "old-laptop", ago(30)),
                self.here: (SHA_B, "test-host", ago(0)),
            }
        )
        engine = self.engine()
        for copy, refusal in (
            ("twin", "2 hub records are named twin"),
            ("nobody", "no machine named nobody"),
            ("session:x:1", "retire-session"),
            ("drive:S:U", "drive-retire"),
            ("weird:thing", "not a hub"),
        ):
            with self.subTest(copy=copy):
                with self.assertRaisesRegex(SyncError, refusal):
                    engine.copy_retire_preview(copy)
        self.assertEqual(
            engine.copy_retire_preview("old-laptop")["identity"],
            "hub:old-laptop",
        )

    def test_a_returning_machine_is_told_once(self):
        state = self.seed({self.here: (SHA_B, "test-host", ago(30))})
        state.retire_copy(
            self.here, "elsewhere", at="2026-12-01T00:00:00+00:00"
        )
        state.save(self.run_dir / "state.json")
        ui = NotifyingUI()
        engine = self.engine(ui=ui)
        loaded = HistoryState.load(self.run_dir / "state.json")
        engine._notify_retired(loaded, dry_run=False)
        engine._notify_retired(loaded, dry_run=False)
        notices = [event for event in ui.events if event[0] == "notify"]
        self.assertEqual(len(notices), 1)
        self.assertIn("2026-12-01 by elsewhere", notices[0][1])
        # Once recorded again, there is nothing to tell.
        (self.run_dir / "retired-notices.json").unlink()
        loaded.record_copies(SHA_B, (self.here,), "test-host")
        engine._notify_retired(loaded, dry_run=False)
        self.assertEqual(
            [event for event in ui.events if event[0] == "notify"], notices
        )

    def test_a_sync_records_a_retired_machine_again(self):
        from kp_sync.endpoints import FileEndpoint
        from kp_sync.history import sha256_file
        from tests.fixtures import kdbx4_bytes

        data = kdbx4_bytes(b"current" * 100)
        hub = self.root / "hub.kdbx"
        hub.write_bytes(data)
        other = self.root / "other.kdbx"
        other.write_bytes(data)
        sha, size = sha256_file(str(hub))
        state = HistoryState()
        state.commit(sha, (), "test-host", (self.here, "file:o"), size=size)
        state.retire_copy(self.here, "elsewhere")
        state.save(self.run_dir / "state.json")
        ui = NotifyingUI()
        endpoints = (FileEndpoint("o", other, identity="file:o"),)
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.engine(endpoints, ui).sync()
        self.assertNotEqual(result.action, "pending", result)
        state = HistoryState.load(self.run_dir / "state.json")
        self.assertEqual(state.copies[self.here].version, sha)
        self.assertIn(self.here, state.copy_markers)
        notices = [event for event in ui.events if event[0] == "notify"]
        self.assertEqual(len(notices), 1)
        self.assertIn("recorded again", notices[0][1])
        self.assertEqual(hub.read_bytes(), data)
        self.assertEqual(other.read_bytes(), data)


class FakeEngine:
    def __init__(self, blockers=(), outcome="published"):
        self.blockers = list(blockers)
        self.outcome = outcome
        self.applied = []

    def report(self):
        return {
            "identity": OLD,
            "kind": "hub",
            "host": "old-laptop",
            "recorded_at": "2026-10-01T00:00:00+00:00",
            "version": SHA_A,
            "held_by": ["cloud:Drive:kp"],
            "marker": None,
            "eligible": not self.blockers,
            "blockers": self.blockers,
            "warnings": ["retiring does not revoke access"],
        }

    def copy_retire_preview(self, copy):
        return self.report() | {"shared_stores": {"cloud": "unavailable"}}

    def retire_copy(self, copy, *, confirm):
        self.applied.append((copy, confirm))
        return self.report() | {
            "changed": True,
            "shared_stores": {"cloud": self.outcome},
            "publication_error": None,
        }


class RetireCopyCommandTest(unittest.TestCase):
    def lines(self, engine, **kwargs):
        lines = []
        status = retire(engine, "old-laptop", out=lines.append, **kwargs)
        return status, "\n".join(lines)

    def test_preview_and_apply(self):
        engine = FakeEngine()
        status, text = self.lines(engine)
        self.assertEqual(status, 0)
        self.assertIn("aaaaaaaaaaaa", text)
        self.assertIn("unavailable; the preview may miss", text)
        self.assertIn("Note: retiring does not revoke access.", text)
        self.assertIn(f"--confirm {OLD}", text)
        self.assertEqual(engine.applied, [])
        status, text = self.lines(engine, confirm=OLD)
        self.assertEqual(status, 0)
        self.assertEqual(engine.applied, [("old-laptop", OLD)])
        self.assertIn("recorded again", text)
        status, text = self.lines(
            FakeEngine(outcome="unavailable"), confirm=OLD
        )
        self.assertEqual(status, 3)
        self.assertIn("next sync that reaches", text)

    def test_blocked(self):
        status, text = self.lines(FakeEngine(blockers=["it is busy"]))
        self.assertEqual(status, 1)
        self.assertIn("Blocked: it is busy.", text)
        self.assertNotIn("--confirm", text)

    def test_json_with_confirm_is_refused_before_loading(self):
        errors = io.StringIO()
        with (
            patch("kp_sync.cli.load_config") as load,
            contextlib.redirect_stderr(errors),
        ):
            status = main(["retire-copy", "x", "--json", "--confirm", OLD])
        self.assertEqual(status, 2)
        load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
