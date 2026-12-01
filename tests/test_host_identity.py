# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Two machines with one ``host`` (PLAN 19, the guard)."""

import contextlib
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync.engine import HUB_VERSION_FILE, SyncEngine, SyncError
from kp_sync.state import HistoryState, StateError
from tests import test_cloud_sync


class SharedHostTest(unittest.TestCase):
    # The cloud-sync fixtures, without running that module's tests.
    setUp = test_cloud_sync.CloudSyncTest.setUp
    base_engine = test_cloud_sync.CloudSyncTest.engine

    def engine(self, machine, host="shared"):
        """An engine of one machine (its own hub and runtime)."""
        base = self.base_engine(machine)
        return SyncEngine(
            replace(base.config, host=host),
            [item for item in base.endpoints if item is not base.hub],
            run_directory=base.run_directory,
            credentials=base.credentials,
            ui=base.ui,
            baseline_stores=base.baseline_stores,
        )

    @contextlib.contextmanager
    def no_password(self):
        with (
            patch.object(SyncEngine, "_cached_password", return_value=None),
            patch.object(
                SyncEngine, "_request_credentials", return_value=(None, None)
            ),
        ):
            yield

    def sync(self, engine):
        """Sync without a password; return the result and its errors."""
        with self.no_password(), patch("kp_sync.log.error") as error:
            result = engine.sync()
        return result, [
            call.args[0]
            for call in error.call_args_list
            if "same name" in call.args[0]
        ]

    def add(self, path, title):
        database = PyKeePass(path, password="test-password", keyfile=self.key)
        database.add_entry(database.root_group, title, "user", "secret")
        database.save()

    def titles(self, path):
        database = PyKeePass(path, password="test-password", keyfile=self.key)
        return {entry.title for entry in database.entries}

    def own(self, engine):
        return json.loads(
            (engine.run_directory / HUB_VERSION_FILE).read_text()
        )

    def conflict(self):
        """Both machines edit the version they last had."""
        left, right = self.engine("left"), self.engine("right")
        for engine in (left, right):
            self.assertEqual(self.sync(engine)[0].action, "committed")
        self.add(left.config.hub, "From left")
        self.assertEqual(self.sync(left)[0].action, "committed")
        self.add(right.config.hub, "From right")
        return left, right

    def test_a_save_never_replaces_another_machines(self):
        left, right = self.conflict()
        # Every run: the first one has cached the other's record.
        for _ in range(3):
            result, errors = self.sync(right)
            self.assertEqual(result.action, "pending")
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("hub:shared", errors[0])
            self.assertIn("From left", self.titles(self.cloud_db))
            self.assertIn("From right", self.titles(right.config.hub))

    def test_the_password_and_the_review_merge_both(self):
        left, right = self.conflict()
        self.assertEqual(self.sync(right)[0].action, "pending")
        # With the password only: a question, not a dead end.
        result = right.sync()
        self.assertIn("awaiting review", result.pending)
        right.config = replace(
            right.config, merge=right.config.merge | {"review": "auto-other"}
        )
        result = right.sync()
        self.assertEqual(result.action, "committed", result.pending)
        both = {"From left", "From right"}
        self.assertLessEqual(both, self.titles(self.cloud_db))
        left.sync()
        self.assertLessEqual(both, self.titles(left.config.hub))
        self.assertLessEqual(both, self.titles(self.cloud_db))

    def test_an_unedited_hub_is_never_promoted(self):
        left, right = self.engine("left"), self.engine("right")
        for engine in (left, right):
            self.sync(engine)
        self.add(left.config.hub, "From left")
        self.sync(left)
        for _ in range(2):
            self.sync(right)
            self.assertIn("From left", self.titles(self.cloud_db))

    def test_the_split_history_message_names_the_host(self):
        left, right = self.engine("left"), self.engine("right")
        left.sync()
        right.sync()
        self.add(left.config.hub, "From left")
        left.sync()
        with self.assertRaisesRegex(StateError, "uses this machine's `host`"):
            right.sync()

    def test_a_pruned_version_makes_the_hub_unknown(self):
        left, right = self.conflict()
        own = self.own(right)
        path = right.run_directory / HUB_VERSION_FILE
        path.write_text(json.dumps(own | {"version": "0" * 64}))
        result, errors = self.sync(right)
        self.assertEqual(result.action, "pending")
        self.assertEqual(result.classifications["hub:shared"], "new")
        self.assertEqual(len(errors), 1, errors)

    def test_distinct_hosts_never_conflict(self):
        left, right = self.engine("left", "one"), self.engine("right", "two")
        for number in range(3):
            for engine in (left, right):
                result, errors = self.sync(engine)
                self.assertIsNone(result.pending)
                self.assertEqual(errors, [])
                self.assertEqual(
                    self.own(engine)["version"],
                    HistoryState.load(engine.run_directory / "state.json")
                    .copies[engine.hub_identity]
                    .version,
                )
                self.add(
                    engine.config.hub, f"Edit {number} {engine.hub_identity}"
                )
                result, errors = self.sync(engine)
                self.assertEqual(result.action, "committed", result.pending)
                self.assertEqual(errors, [])

    def test_an_interrupted_save_recovers(self):
        # The history was saved, the file not: an older version.
        engine = self.engine("left", "one")
        self.sync(engine)
        before = self.own(engine)
        self.add(engine.config.hub, "Edit")
        self.sync(engine)
        (engine.run_directory / HUB_VERSION_FILE).write_text(
            json.dumps(before)
        )
        result, errors = self.sync(engine)
        self.assertIsNone(result.pending)
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.sync(engine)[1], [])

    def test_another_name_or_hub_and_a_dry_run(self):
        engine = self.engine("left", "one")
        self.sync(engine)
        path = engine.run_directory / HUB_VERSION_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for key in ("identity", "hub"):
            path.write_text(
                json.dumps(
                    self.own(engine) | {key: "other", "version": "0" * 64}
                )
            )
            self.assertIsNone(engine._own_hub_version())
            self.assertEqual(self.sync(engine)[1], [])
            self.assertIsNotNone(engine._own_hub_version())
        content = path.read_bytes()
        self.add(engine.config.hub, "Edit")
        with self.no_password():
            engine.sync(dry_run=True)
        self.assertEqual(path.read_bytes(), content)

    def test_a_missing_runtime_hub_forgets_the_version(self):
        engine = self.engine("left", "one")
        self.sync(engine)
        engine.config.hub.unlink()
        with (
            patch.object(SyncEngine, "_save_hub_version"),
            patch.object(SyncEngine, "_publish"),
        ):
            self.sync(engine)
        self.assertFalse((engine.run_directory / HUB_VERSION_FILE).exists())

    def test_a_damaged_file_stops_the_run(self):
        engine = self.engine("left", "one")
        self.sync(engine)
        path = engine.run_directory / HUB_VERSION_FILE
        for text in ("{broken", "[]", '{"identity": 1}'):
            path.write_text(text)
            with self.assertRaisesRegex(SyncError, HUB_VERSION_FILE):
                engine.sync()


if __name__ == "__main__":
    unittest.main()
