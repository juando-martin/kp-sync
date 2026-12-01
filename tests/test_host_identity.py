# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Two machines with one ``host`` (PLAN 19, the guard)."""

import contextlib
import hashlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync import host_identity
from kp_sync.cli import _print_result
from kp_sync.engine import (
    HUB_VERSION_FILE,
    InFlightCandidate,
    SyncEngine,
    SyncError,
)
from kp_sync.history import Version
from kp_sync.host_identity import HUB_ID, hub_identity
from kp_sync.integration import _host_identity_check
from kp_sync.state import HistoryState, StateError
from tests import test_cloud_sync

MACHINE = "0123456789abcdef0123456789abcdef"


class HostCase(unittest.TestCase):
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

    def give_machine_id(self, text=MACHINE):
        path = self.root / "machine-id"
        path.write_text(text + "\n")
        self.enterContext(patch.object(host_identity, "MACHINE_ID", path))


class SharedHostTest(HostCase):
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
        with self.assertRaisesRegex(StateError, "`host` or /etc/machine-id"):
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

    def interrupted(self, number, title):
        """Sync an edit, stopped at the numbered write of the file."""
        engine = self.engine("left", "one")
        self.sync(engine)
        self.add(engine.config.hub, title)
        save, calls = SyncEngine._save_hub_version, []

        def stop(*args, **kwargs):
            calls.append(args)
            if len(calls) == number:
                raise KeyboardInterrupt
            return save(*args, **kwargs)

        with patch.object(SyncEngine, "_save_hub_version", stop):
            with self.assertRaises(KeyboardInterrupt):
                self.sync(engine)
        return self.engine("left", "one")

    def test_an_interrupted_save_recovers(self):
        # An edit after an interruption before the history is saved
        # needs a merge: nothing recorded the hub's new version.
        for edited, number in ((False, 1), (False, 2), (True, 2)):
            with self.subTest(edited=edited, number=number):
                title = f"{edited} {number}"
                engine = self.interrupted(number, title)
                if edited:
                    self.add(engine.config.hub, f"Later {title}")
                result, errors = self.sync(engine)
                self.assertIsNone(result.pending)
                self.assertEqual(errors, [])
                self.assertEqual(self.own(engine)["version"], result.current)
                self.assertEqual(self.sync(engine)[1], [])

    def test_a_save_interrupted_before_the_history(self):
        # The file names the next version, the history does not.
        engine = self.engine("left", "one")
        self.sync(engine)
        self.add(engine.config.hub, "Edit")
        save = HistoryState.save

        def stop(state, path):
            if engine._own_hub_version(state) and "next" in self.own(engine):
                raise KeyboardInterrupt
            return save(state, path)

        with patch.object(HistoryState, "save", stop):
            with self.assertRaises(KeyboardInterrupt):
                self.sync(engine)
        engine = self.engine("left", "one")
        result, errors = self.sync(engine)
        self.assertIsNone(result.pending)
        self.assertEqual(errors, [])
        self.assertEqual(self.own(engine)["version"], result.current)

    def test_an_unchanged_run_writes_a_missing_file(self):
        engine = self.engine("left", "one")
        self.sync(engine)
        (engine.run_directory / HUB_VERSION_FILE).unlink()
        result, _ = self.sync(engine)
        self.assertEqual(result.action, "unchanged")
        self.assertEqual(self.own(engine)["version"], result.current)

    def test_a_version_an_unfinished_write_descends_from_is_kept(self):
        # Nothing but the unfinished write refers to the own version.
        engine = self.engine("left", "one")
        self.sync(engine)
        state = HistoryState.load(engine.run_directory / "state.json")
        own = self.own(engine)["version"]
        other = "e" * 64
        state.versions[other] = Version.create(
            other, (), "one", size=1, versions=state.versions
        )
        for identity, record in state.copies.items():
            state.copies[identity] = replace(record, version=other)
        child = Version.create(
            "c" * 64, (own,), "one", size=1, versions=state.versions
        )
        engine._inflight_candidates = [
            InFlightCandidate(child, engine.run_directory / "x", ())
        ]
        with patch("kp_sync.log.error"):
            engine._use_own_hub_version(state)
        self.assertIn(own, state.versions)
        self.assertNotIn(engine.hub_identity, state.copies)

    def test_an_unfinished_write_follows_the_hub(self):
        # Recorded under the hub's earlier identity.
        engine = self.engine("left", "one")
        self.sync(engine)
        state = HistoryState.load(engine.run_directory / "state.json")
        source = engine.run_directory / "source.kdbx"
        database = engine.config.hub.read_bytes()
        source.write_bytes(database)
        self.add(source, "Unfinished")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        engine._inflight_candidates = []
        engine._record_inflight_candidate(
            state,
            source,
            sha,
            (self.own(engine)["version"],),
            source.stat().st_size,
            ("cloud:fake", "hub:one"),
        )
        self.give_machine_id()
        engine = self.engine("left", "one")
        (candidate,) = engine._load_inflight_candidates(state)
        self.assertEqual(
            candidate.targets, ("cloud:fake", engine.hub_identity)
        )
        self.add(engine.config.hub, "Later")
        self.assertIsNone(self.sync(engine)[0].pending)
        self.assertFalse((engine.run_directory / "inflight.json").exists())

    def test_another_hub_path_and_a_dry_run(self):
        engine = self.engine("left", "one")
        self.sync(engine)
        path = engine.run_directory / HUB_VERSION_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text(
            json.dumps(
                self.own(engine) | {"hub": "other", "version": "0" * 64}
            )
        )
        state = HistoryState.load(engine.run_directory / "state.json")
        self.assertIsNone(engine._own_hub_version(state))
        self.assertEqual(self.sync(engine)[1], [])
        self.assertIsNotNone(engine._own_hub_version(state))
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


class HubIdentityTest(HostCase):
    def test_identity_depends_on_the_machine_and_the_path_only(self):
        config = self.engine("left", "one").config
        self.assertEqual(hub_identity(config), "hub:one")
        self.give_machine_id()
        identity = hub_identity(config)
        self.assertRegex(identity, HUB_ID)
        self.assertNotIn(MACHINE[:8], identity)
        self.assertEqual(hub_identity(replace(config, host="two")), identity)
        self.assertNotEqual(
            hub_identity(replace(config, hub=config.hub.with_name("b"))),
            identity,
        )
        self.give_machine_id("f" * 32)
        self.assertNotEqual(hub_identity(config), identity)
        for text in ("", "uninitialized", "0" * 32, MACHINE[:-1], "é"):
            self.give_machine_id(text)
            self.assertEqual(hub_identity(config), "hub:one", text)

    def test_a_renamed_machine_with_unsynced_edits_syncs(self):
        self.give_machine_id()
        self.sync(self.engine("left", "one"))
        engine = self.engine("left", "two")
        self.add(engine.config.hub, "Edit")
        result, errors = self.sync(engine)
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(errors, [])
        details = engine.status().copies[engine.hub_identity]
        self.assertEqual((details["kind"], details["name"]), ("hub", "two"))

    def test_machines_with_one_alias_are_told_apart(self):
        self.give_machine_id()
        left, right = self.engine("left"), self.engine("right")
        self.assertNotEqual(left.hub_identity, right.hub_identity)
        for engine in (left, right):
            self.sync(engine)
        self.add(left.config.hub, "From left")
        self.sync(left)
        self.add(right.config.hub, "From right")
        result, errors = self.sync(right)
        self.assertIn("merge needs a password", result.pending)
        self.assertEqual(errors, [])
        self.assertEqual(right.sync().action, "committed")
        self.assertLessEqual(
            {"From left", "From right"}, self.titles(self.cloud_db)
        )
        check = _host_identity_check(right.config, right.run_directory)
        self.assertTrue(check.ok)
        self.assertIn("WARNING", check.message)
        self.assertIn(left.hub_identity, check.message)

    def test_doctor_names_the_alias_and_the_identity(self):
        engine = self.engine("left", "one")
        check = _host_identity_check(engine.config, engine.run_directory)
        self.assertIn("no valid /etc/machine-id", check.message)
        self.sync(engine)
        self.give_machine_id()
        engine = self.engine("left", "one")
        self.sync(engine)
        # The record under the host's name is not another machine.
        check = _host_identity_check(engine.config, engine.run_directory)
        self.assertEqual(check.message, f"one ({engine.hub_identity})")
        (engine.run_directory / "state.json").write_text("{broken")
        check = _host_identity_check(engine.config, engine.run_directory)
        self.assertTrue(check.ok)
        self.assertIn("WARNING", check.message)

    def test_a_cloned_disk_is_reported(self):
        self.give_machine_id()
        with patch(
            "kp_sync.engine.hub_identity", return_value="hub:" + "a" * 16
        ):
            left, right = self.engine("left"), self.engine("right")
        for engine in (left, right):
            self.sync(engine)
        self.add(left.config.hub, "From left")
        self.sync(left)
        self.add(right.config.hub, "From right")
        with self.no_password(), patch("kp_sync.log.error") as error:
            result = right.sync()
        self.assertEqual(result.action, "pending")
        self.assertIn("a cloned disk", error.call_args_list[0].args[0])
        self.assertIn("From left", self.titles(self.cloud_db))

    def test_an_update_keeps_unsynced_edits_comparable(self):
        self.sync(self.engine("left", "one"))
        self.give_machine_id()
        engine = self.engine("left", "one")
        self.add(engine.config.hub, "Edit")
        result, errors = self.sync(engine)
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(
            result.classifications[engine.hub_identity], "changed"
        )
        self.assertEqual(errors, [])

    def test_an_update_from_a_release_without_the_file(self):
        for edited in (False, True):
            with self.subTest(edited=edited):
                engine = self.engine(f"host-{edited}", f"one-{edited}")
                self.sync(engine)
                (engine.run_directory / HUB_VERSION_FILE).unlink()
                with patch.object(
                    host_identity, "machine_id", return_value=MACHINE
                ):
                    engine = self.engine(f"host-{edited}", f"one-{edited}")
                if edited:
                    self.add(engine.config.hub, "Edit")
                before = self.cloud_db.read_bytes()
                result, errors = self.sync(engine)
                self.assertEqual(errors, [])
                # Unsynced edits wait for a review; nothing is written.
                self.assertEqual(
                    result.classifications[engine.hub_identity],
                    "new" if edited else "unchanged",
                )
                self.assertEqual(bool(result.pending), edited)
                self.assertEqual(self.cloud_db.read_bytes(), before)
                if edited:
                    self.assertIn("Edit", self.titles(engine.config.hub))

    def test_messages_name_the_hub_by_its_alias(self):
        self.give_machine_id()
        engine = self.engine("left", "one")
        self.assertEqual(engine._label(engine.hub_identity), "hub:one")
        self.assertEqual(engine._label("cloud:fake"), "cloud:fake")
        result = {
            "action": "committed",
            "classifications": {
                engine.hub_identity: "changed",
                "cloud:fake": "current",
            },
        }
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_result(result, engine.config)
        self.assertIn("  hub:one: changed\n", output.getvalue())
        self.assertIn("  cloud:fake: current\n", output.getvalue())


if __name__ == "__main__":
    unittest.main()
