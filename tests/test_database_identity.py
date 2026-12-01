# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""PLAN 17: a history belongs to one database (its root group UUID)."""

import json
import shutil
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync.baseline import _refuse_split_histories
from kp_sync.kdbx import inspect_kdbx
from kp_sync.pending import PendingStore
from kp_sync.state import (
    DatabaseIdentity,
    HistoryState,
    StateError,
    database_record,
    merge_states,
)
from kp_sync.ui.fake import FakeUI
from tests.fixtures import create_database
from tests import test_cloud_sync


def root_of(path, key):
    return str(
        PyKeePass(path, password="test-password", keyfile=key).root_group.uuid
    )


class DatabaseRecordTest(unittest.TestCase):
    def test_round_trip_and_old_payloads(self):
        state = HistoryState()
        self.assertNotIn("database", state.to_dict())
        state.database = database_record(
            "7A149038-DFA0-4168-85A9-84A4F2277EDF", "left"
        )
        payload = state.to_dict()
        self.assertEqual(
            payload["database"]["root_uuid"],
            "7a149038-dfa0-4168-85a9-84a4f2277edf",
        )
        self.assertEqual(HistoryState.from_dict(payload), state)
        # An old release's payload has no record.
        del payload["database"]
        self.assertIsNone(HistoryState.from_dict(payload).database)
        for bad in (
            {"root_uuid": "not-a-uuid", "recorded_at": "x", "host": "h"},
            {"root_uuid": str(uuid.uuid4())},
            "string",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(StateError):
                    HistoryState.from_dict(payload | {"database": bad})

    def test_merge_keeps_the_earliest_record_and_refuses_two_databases(self):
        root = str(uuid.uuid4())
        early = HistoryState(
            database=DatabaseIdentity(root, "2026-01-01T00:00:00+00:00", "a")
        )
        late = HistoryState(
            database=DatabaseIdentity(root, "2026-02-01T00:00:00+00:00", "b")
        )
        self.assertEqual(
            merge_states([late, HistoryState(), early]).database,
            early.database,
        )
        other = HistoryState(database=database_record(str(uuid.uuid4()), "c"))
        with self.assertRaises(StateError):
            merge_states([early, other])


class SplitHistoriesTest(unittest.TestCase):
    def history(self, root, *ages_in_days):
        state = HistoryState()
        now = datetime.now(timezone.utc)
        for days in ages_in_days:
            state.commit(
                uuid.uuid4().hex * 2,
                (),
                "host",
                (f"drive:{uuid.uuid4().hex}:x",),
                size=1,
                synced_at=(now - timedelta(days=days)).isoformat(),
            )
        state.database = database_record(root, "host")
        return state

    def refuse(self, *states):
        _refuse_split_histories(
            [(f"store {index}", state) for index, state in enumerate(states)],
            keep_days=180,
        )

    def test_a_pendrive_unused_longer_than_keep_days_is_only_pruned(self):
        root = str(uuid.uuid4())
        # Another copy still pins a version 400 days old; the pendrive
        # last synced 200 days ago, so its versions were pruned away.
        self.refuse(self.history(root, 400, 1), self.history(root, 300, 200))

    def test_recent_disjoint_histories_stop_the_run(self):
        root = str(uuid.uuid4())
        with self.assertRaisesRegex(StateError, "two separate histories"):
            self.refuse(
                self.history(root, 400, 1), self.history(root, 300, 10)
            )

    def test_every_history_reader_uses_the_configured_keep_days(self):
        # The split rule depends on keep_days: `history`,
        # `repair-history`, `cleanup` and the drive paths must judge
        # as `sync` does.
        import ast
        from pathlib import Path

        import kp_sync

        calls = []
        for path in Path(kp_sync.__file__).parent.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "BaselineManager"
                ):
                    calls.append(
                        (
                            f"{path.name}:{node.lineno}",
                            any(k.arg == "keep_days" for k in node.keywords),
                        )
                    )
        self.assertGreaterEqual(len(calls), 8)
        self.assertEqual([name for name, ok in calls if not ok], [])


class DatabaseIdentityTest(unittest.TestCase):
    # The cloud-sync fixtures, without running that module's tests.
    setUp = test_cloud_sync.CloudSyncTest.setUp
    engine = test_cloud_sync.CloudSyncTest.engine
    edit = test_cloud_sync.CloudSyncTest.edit
    cloud = test_cloud_sync.CloudSyncTest.cloud
    hub_first = test_cloud_sync.CloudSyncTest.hub_first

    def other_database(self, name="other.kdbx"):
        """A database created anew: same password, another root UUID."""
        path = self.root / name
        create_database(
            path,
            password="test-password",
            keyfile=self.key,
            another_database=True,
        )
        database = PyKeePass(path, password="test-password", keyfile=self.key)
        database.add_entry(database.root_group, "Other", "someone", "else")
        database.save()
        return path

    def learned(self, host="left"):
        """Sync until this history has recorded its database."""
        engine = self.engine(host)
        self.assertEqual(engine.sync().action, "committed")
        self.edit(engine.config.hub, username="learned")
        self.assertEqual(engine.sync().action, "committed")
        return engine

    def recorded(self, path):
        return (
            json.loads(path.read_text()).get("database", {}).get("root_uuid")
        )

    def test_an_old_history_learns_its_database_at_a_commit(self):
        root = root_of(self.cloud_db, self.key)
        self.assertIsNone(
            self.recorded(self.remote / "kp-sync" / "state.json")
        )
        engine = self.engine("left")
        # The first commit (installing the hub) verifies the candidate
        # against a known version: both are opened, the record is set.
        self.assertEqual(engine.sync().action, "committed")
        for path in (
            engine.run_directory / "state.json",
            self.remote / "kp-sync" / "state.json",
        ):
            self.assertEqual(self.recorded(path), root, path)
        result = engine.status()
        self.assertEqual(result.database["root_uuid"], root)

    def test_a_commit_without_the_password_does_not_learn(self):
        engine = self.engine("left")
        with patch.object(engine, "_cached_password", return_value=None):
            self.assertEqual(engine.sync().action, "committed")
            self.edit(engine.config.hub, username="no password")
            self.assertEqual(engine.sync().action, "committed")
        state_path = engine.run_directory / "state.json"
        self.assertIsNone(self.recorded(state_path))
        # So the hint must not promise it for just any commit.
        for message in (
            self.doctor_checks(engine)["history"][1],
            self.doctor_checks(engine)["history:cloud"][1],
        ):
            self.assertIn("next commit made with the password", message)
        self.edit(engine.config.hub, username="password")
        self.assertEqual(engine.sync().action, "committed")
        self.assertIsNotNone(self.recorded(state_path))

    def test_a_store_written_by_an_old_release_gets_the_record_again(self):
        engine = self.learned()
        state_path = self.remote / "kp-sync" / "state.json"
        payload = json.loads(state_path.read_text())
        del payload["database"]
        state_path.write_text(json.dumps(payload))
        self.edit(engine.config.hub, username="again")
        self.assertEqual(engine.sync().action, "committed")
        self.assertEqual(
            self.recorded(state_path), root_of(self.cloud_db, self.key)
        )

    def test_first_version_records_the_copy_and_names_it(self):
        (self.remote / "new").mkdir()
        ui = FakeUI(confirmations=[True])
        engine = self.hub_first("left", "new", ui=ui)
        self.assertEqual(engine.sync().action, "committed")
        root = root_of(engine.config.hub, self.key)
        self.assertEqual(
            self.recorded(self.remote / "new" / "kp-sync" / "state.json"),
            root,
        )
        prompts = [value for kind, value in ui.events if kind == "confirm"]
        self.assertTrue(any(root in prompt for prompt in prompts), prompts)

    def foreign_drive_history(self, root=None):
        """A drive holding another database and its own history."""
        other = self.other_database()
        sha = inspect_kdbx(other).sha256
        (self.mount / "pass.kdbx").write_bytes(other.read_bytes())
        bases = self.mount / "kp-sync" / "bases"
        bases.mkdir(parents=True)
        shutil.copyfile(other, bases / f"{sha}.kdbx")
        state = HistoryState()
        state.commit(
            sha,
            (),
            "elsewhere",
            ("drive:serial:uuid",),
            size=other.stat().st_size,
        )
        state.database = database_record(
            root or root_of(other, self.key), "elsewhere"
        )
        state.save(self.mount / "kp-sync" / "state.json")
        return sha

    def test_store_of_another_database_is_not_merged_published_or_filled(
        self,
    ):
        self.learned()
        foreign_sha = self.foreign_drive_history()
        before = {
            path: path.read_bytes()
            for path in self.mount.rglob("*")
            if path.is_file()
        }
        engine = self.engine("left", drive=True)
        messages = []
        with patch("kp_sync.baseline.error", side_effect=messages.append):
            result = engine.sync()
        self.assertIn("drive:serial:uuid", result.missing)
        self.assertTrue(
            any("history of another database" in m for m in messages),
            messages,
        )
        self.assertEqual(
            {
                path: path.read_bytes()
                for path in self.mount.rglob("*")
                if path.is_file()
            },
            before,
        )
        state = HistoryState.load(engine.run_directory / "state.json")
        self.assertNotIn(foreign_sha, state.versions)
        cloud = HistoryState.load(self.remote / "kp-sync" / "state.json")
        self.assertNotIn(foreign_sha, cloud.versions)
        # Reported, not a pending decision.
        self.assertFalse(
            PendingStore(engine.run_directory).load()["decisions"]
        )

    def doctor_checks(self, engine):
        from kp_sync.history_command import history_store_checks

        return {
            name: (ok, message)
            for name, ok, message in history_store_checks(
                engine.config,
                run_directory=engine.run_directory,
                stores=engine.baseline_stores,
            )
        }

    def test_doctor_history_names_the_database_of_each_store(self):
        engine = self.learned()
        root = root_of(self.cloud_db, self.key)
        cloud = HistoryState.load(self.remote / "kp-sync" / "state.json")
        before = (self.remote / "kp-sync" / "state.json").read_bytes()
        checks = self.doctor_checks(engine)
        self.assertEqual(
            checks["history"], (True, f"database root group {root}")
        )
        ok, message = checks["history:cloud"]
        self.assertTrue(ok)
        self.assertIn("this database's history", message)
        self.assertIn(f"{len(cloud.versions)} version", message)
        # Configured but not attached: reported, not read.
        ok, message = checks["history:pendrive"]
        self.assertTrue(ok)
        self.assertIn("not checked", message)
        self.assertEqual(
            (self.remote / "kp-sync" / "state.json").read_bytes(), before
        )

    def test_doctor_history_fails_a_store_of_another_database(self):
        engine = self.learned()
        self.foreign_drive_history()
        before = (self.mount / "kp-sync" / "state.json").read_bytes()
        engine = self.engine("left", drive=True)
        checks = self.doctor_checks(engine)
        ok, message = checks["history:pendrive"]
        self.assertFalse(ok)
        self.assertIn("history of another database", message)
        self.assertTrue(checks["history:cloud"][0])
        self.assertEqual(
            (self.mount / "kp-sync" / "state.json").read_bytes(), before
        )

    def test_doctor_history_fails_two_histories_of_one_database(self):
        self.learned()
        self.foreign_drive_history(root=root_of(self.cloud_db, self.key))
        engine = self.engine("left", drive=True)
        ok, message = self.doctor_checks(engine)["history"]
        self.assertFalse(ok)
        self.assertIn("two separate histories", message)
        ok, message = self.doctor_checks(engine)["history:cloud"]
        self.assertNotIn("this database's", message)

    def test_doctor_history_warns_before_the_record_is_learned(self):
        engine = self.engine("left")
        self.assertEqual(engine.sync().action, "committed")
        payload = json.loads(
            (self.remote / "kp-sync" / "state.json").read_text()
        )
        payload.pop("database", None)
        (self.remote / "kp-sync" / "state.json").write_text(
            json.dumps(payload)
        )
        state = HistoryState.load(engine.run_directory / "state.json")
        state.database = None
        state.save(engine.run_directory / "state.json")
        checks = self.doctor_checks(engine)
        ok, message = checks["history"]
        self.assertTrue(ok)
        self.assertIn("no store records the database yet", message)
        ok, message = checks["history:cloud"]
        self.assertTrue(ok)
        self.assertIn("no database record yet", message)

    def test_doctor_history_names_a_damaged_runtime_cache(self):
        engine = self.learned()
        (engine.run_directory / "state.json").write_text("{not json")
        checks = self.doctor_checks(engine)
        ok, message = checks["history"]
        self.assertFalse(ok)
        self.assertIn("runtime history cache", message)
        # The stores are still reported, but compared with nothing.
        ok, message = checks["history:cloud"]
        self.assertTrue(ok)
        self.assertIn("database root group", message)
        self.assertNotIn("this database's", message)

    def test_doctor_history_setup_error_is_one_failed_check(self):
        from kp_sync.history_command import history_store_checks

        engine = self.learned()
        with patch(
            "kp_sync.history_command.endpoints_from_config",
            side_effect=ValueError("duplicate endpoint"),
        ):
            checks = history_store_checks(
                engine.config, run_directory=engine.run_directory
            )
        self.assertEqual(len(checks), 1)
        self.assertFalse(checks[0][1])
        self.assertIn("duplicate endpoint", checks[0][2])

    def test_doctor_history_keeps_stale_drive_records(self):
        from kp_sync.drives import register_drive
        from kp_sync.history_command import history_store_checks, history_text

        engine = self.learned()
        gone = self.root / "gone"
        gone.mkdir()
        register_drive(engine.run_directory, gone, "serial:stale")
        gone.rmdir()
        records = list((engine.run_directory / "drives").glob("*.json"))
        self.assertEqual(len(records), 1)
        history_store_checks(engine.config, run_directory=engine.run_directory)
        self.assertTrue(records[0].exists())
        history_text(
            engine.config,
            run_directory=engine.run_directory,
            credentials=engine.credentials,
        )
        self.assertTrue(records[0].exists())

    def test_doctor_history_says_why_a_store_is_not_read(self):
        from dataclasses import replace
        from types import SimpleNamespace

        engine = self.learned()
        for changes, reason in (
            ({"readonly": True}, "is read-only"),
            ({"enabled": False}, "is disabled"),
            ({}, "no attached drive"),
        ):
            item = {
                "name": "pendrive",
                "enabled": True,
                "readonly": False,
                "type": "file",
                "source": "runtime",
            } | changes
            engine.config = replace(
                engine.config, endpoints=(SimpleNamespace(**item),)
            )
            ok, message = self.doctor_checks(engine)["history:pendrive"]
            self.assertTrue(ok)
            self.assertIn(reason, message)
            self.assertIn("not checked", message)

    def test_doctor_history_reports_another_database_once(self):
        self.learned()
        self.foreign_drive_history()
        engine = self.engine("left", drive=True)
        with patch("kp_sync.baseline.error") as error:
            ok, _ = self.doctor_checks(engine)["history:pendrive"]
        self.assertFalse(ok)
        error.assert_not_called()

    def test_doctor_history_unreadable_store_does_not_hide_others(self):
        self.learned()
        engine = self.engine("left", drive=True)
        (self.mount / "kp-sync").mkdir(exist_ok=True)
        (self.mount / "kp-sync" / "state.json").write_text("{not json")
        checks = self.doctor_checks(engine)
        ok, message = checks["history:pendrive"]
        self.assertFalse(ok)
        self.assertIn("cannot be read", message)
        self.assertIn("this database's history", checks["history:cloud"][1])
        self.assertIn("database root group", checks["history"][1])

    def test_doctor_history_of_two_drives_with_one_endpoint_name(self):
        from kp_sync.baseline import DriveStore
        from kp_sync.drives import DriveEndpoint
        from kp_sync.history_command import history_store_checks

        self.learned()
        self.foreign_drive_history()
        engine = self.engine("left", drive=True)
        other = self.root / "other-mount"
        other.mkdir()
        stores = (
            *engine.baseline_stores,
            DriveStore(
                DriveEndpoint(
                    "pendrive",
                    other,
                    "pass.kdbx",
                    "serial:other",
                    identity_resolver=lambda mount: "serial:other",
                ),
                "kp-sync",
            ),
        )
        messages = [
            message
            for name, _, message in history_store_checks(
                engine.config,
                run_directory=engine.run_directory,
                stores=stores,
            )
            if name == "history:pendrive"
        ]
        self.assertEqual(len(messages), 2)
        self.assertIn("another database", messages[0])
        self.assertIn("no history yet", messages[1])

    def test_left_out_store_does_not_stop_a_commit(self):
        # Its copy is left out unread; the check before the write must
        # not take that copy for one that changed during the run.
        self.learned()
        self.foreign_drive_history()
        drive = (self.mount / "pass.kdbx").read_bytes()
        engine = self.engine("left", drive=True)
        self.edit(engine.config.hub, username="left out")
        result = engine.sync()
        self.assertEqual(result.action, "committed")
        self.assertEqual(result.restarted, 0)
        self.assertIn("drive:serial:uuid", result.missing)
        self.assertEqual(
            self.cloud_db.read_bytes(), engine.config.hub.read_bytes()
        )
        self.assertEqual((self.mount / "pass.kdbx").read_bytes(), drive)

    def test_store_of_another_database_fails_a_required_endpoint(self):
        from kp_sync.engine import SyncError

        self.learned()
        self.foreign_drive_history()
        drive = (self.mount / "pass.kdbx").read_bytes()
        engine = self.engine(
            "left", drive=True, drive_options={"on_unavailable": "fail"}
        )
        self.edit(engine.config.hub, username="required")
        cloud = self.cloud_db.read_bytes()
        with self.assertRaisesRegex(SyncError, "another database"):
            engine.sync()
        self.assertEqual(self.cloud_db.read_bytes(), cloud)
        self.assertEqual((self.mount / "pass.kdbx").read_bytes(), drive)

    def test_foreign_copy_fails_a_required_endpoint_and_stays_pending(self):
        from kp_sync.engine import SyncError

        self.learned()
        shutil.copyfile(self.other_database(), self.cloud_db)
        foreign = self.cloud_db.read_bytes()
        engine = self.engine("left", cloud_options={"on_unavailable": "fail"})
        with self.assertRaisesRegex(SyncError, "another database"):
            engine.sync()
        self.assertEqual(self.cloud_db.read_bytes(), foreign)
        self.assertIn(
            "foreign:cloud:fake",
            PendingStore(engine.run_directory).load()["decisions"],
        )

    def test_left_out_foreign_copy_does_not_stop_a_commit(self):
        engine = self.learned()
        shutil.copyfile(self.other_database(), self.cloud_db)
        foreign = self.cloud_db.read_bytes()
        self.assertIn("another database", engine.sync().pending or "")
        self.edit(engine.config.hub, username="left out")
        result = engine.sync()
        self.assertEqual(result.action, "committed")
        self.assertEqual(result.restarted, 0)
        self.assertIn("another database", result.pending or "")
        self.assertEqual(self.cloud_db.read_bytes(), foreign)

    def test_changed_cloud_copy_of_another_database_is_skipped_pending(self):
        engine = self.learned()
        hub = engine.config.hub.read_bytes()
        other = self.other_database()
        shutil.copyfile(other, self.cloud_db)
        foreign = self.cloud_db.read_bytes()
        result = engine.sync()
        self.assertIn("another database", result.pending or "")
        self.assertIn("cloud:fake", result.missing)
        self.assertEqual(self.cloud_db.read_bytes(), foreign)
        self.assertEqual(engine.config.hub.read_bytes(), hub)
        decisions = PendingStore(engine.run_directory).load()["decisions"]
        self.assertIn("foreign:cloud:fake", decisions)
        # Remembered by its bytes: not opened again.
        with (
            patch(
                "kp_sync.engine.check_foreign_descent",
                side_effect=AssertionError("opened again"),
            ),
            patch(
                "kp_sync.engine.merge_databases",
                side_effect=AssertionError("opened again"),
            ),
        ):
            result = engine.sync()
        self.assertIn("another database", result.pending or "")
        self.assertEqual(self.cloud_db.read_bytes(), foreign)
        # Once the cloud holds this database again, it syncs as before.
        self.cloud_db.write_bytes(hub)
        result = engine.sync()
        self.assertIsNone(result.pending)
        self.assertNotIn("cloud:fake", result.missing)
        self.assertFalse(
            (engine.run_directory / "foreign-copies.json").exists()
        )
        self.assertNotIn(
            "foreign:cloud:fake",
            PendingStore(engine.run_directory).load()["decisions"],
        )

    def test_dry_run_keeps_the_pending_decision_of_a_foreign_copy(self):
        engine = self.learned()
        shutil.copyfile(self.other_database(), self.cloud_db)
        self.assertIn("another database", engine.sync().pending or "")
        # Its bytes change again: a dry run re-judges it without
        # resolving the decision or forgetting the record.
        shutil.copyfile(self.other_database("third.kdbx"), self.cloud_db)
        engine.sync(dry_run=True)
        self.assertIn(
            "foreign:cloud:fake",
            PendingStore(engine.run_directory).load()["decisions"],
        )
        self.assertTrue(
            (engine.run_directory / "foreign-copies.json").exists()
        )

    def test_damaged_foreign_record_leaves_the_engine_as_it_was(self):
        from kp_sync.engine import SyncError

        engine = self.learned()
        (engine.run_directory / "foreign-copies.json").write_text("{broken")
        ui = engine.ui
        with patch.object(engine, "_credentials_hook") as hook:
            with self.assertRaisesRegex(SyncError, "foreign-copies.json"):
                engine.sync()
        self.assertIs(engine.ui, ui)
        hook.assert_not_called()
        (engine.run_directory / "foreign-copies.json").unlink()
        self.assertIsNone(engine.sync().pending)

    def test_optional_cloud_of_another_database_is_not_missing(self):
        self.learned()
        other = self.remote / "other" / "kp-sync"
        other.mkdir(parents=True)
        state = HistoryState()
        state.database = database_record(str(uuid.uuid4()), "elsewhere")
        state.save(other / "state.json")
        engine = self.engine(
            "left", remote="fake:other", cloud_options={"optional": True}
        )
        result = engine.sync()
        self.assertNotIn("cloud:fake:other", result.missing)
        self.assertFalse((self.remote / "other" / "pass.kdbx").exists())

    def test_hub_holding_another_database_stops_the_run(self):
        engine = self.learned()
        cloud = self.cloud_db.read_bytes()
        other = self.other_database()
        shutil.copyfile(other, engine.config.hub)
        foreign = engine.config.hub.read_bytes()
        result = engine.sync()
        self.assertEqual(result.action, "pending")
        self.assertIn("another database", result.pending)
        self.assertEqual(engine.config.hub.read_bytes(), foreign)
        self.assertEqual(self.cloud_db.read_bytes(), cloud)
        self.assertIn(
            "foreign:hub:left",
            PendingStore(engine.run_directory).load()["decisions"],
        )

    def test_unknown_drive_copy_of_another_database_is_never_merged(self):
        self.learned()
        other = self.other_database()
        (self.mount / "pass.kdbx").write_bytes(other.read_bytes())
        engine = self.engine("left", drive=True)
        cloud = self.cloud_db.read_bytes()
        hub = engine.config.hub.read_bytes()
        result = engine.sync()
        self.assertIn("another database", result.pending or "")
        self.assertIn("drive:serial:uuid", result.missing)
        self.assertEqual(
            (self.mount / "pass.kdbx").read_bytes(), other.read_bytes()
        )
        self.assertEqual(self.cloud_db.read_bytes(), cloud)
        self.assertEqual(engine.config.hub.read_bytes(), hub)

    def split_drive_history(self, age):
        """The drive: another history of this same database."""
        copy = self.root / "twin.kdbx"
        copy.write_bytes(self.initial)
        self.edit(copy, username="twin")
        sha = inspect_kdbx(copy).sha256
        bases = self.mount / "kp-sync" / "bases"
        bases.mkdir(parents=True)
        shutil.copyfile(copy, bases / f"{sha}.kdbx")
        (self.mount / "pass.kdbx").write_bytes(copy.read_bytes())
        when = (datetime.now(timezone.utc) - age).isoformat()
        state = HistoryState()
        state.commit(
            sha,
            (),
            "elsewhere",
            ("drive:serial:uuid",),
            size=copy.stat().st_size,
            synced_at=when,
        )
        state.database = database_record(
            root_of(self.cloud_db, self.key), "elsewhere", at=when
        )
        state.save(self.mount / "kp-sync" / "state.json")

    def test_two_histories_of_one_database_stop_the_run(self):
        self.learned()
        self.split_drive_history(timedelta(0))
        engine = self.engine("left", drive=True)
        cloud_state = (self.remote / "kp-sync" / "state.json").read_bytes()
        with self.assertRaisesRegex(StateError, "two separate histories"):
            engine.sync()
        self.assertEqual(
            (self.remote / "kp-sync" / "state.json").read_bytes(),
            cloud_state,
        )

    def test_a_history_older_than_the_other_is_only_pruned(self):
        self.learned()
        # Entirely before the cloud history's first version.
        self.split_drive_history(timedelta(days=400))
        engine = self.engine("left", drive=True)
        engine.sync()


if __name__ == "__main__":
    unittest.main()
