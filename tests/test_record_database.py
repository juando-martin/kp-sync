# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""PLAN 20: `kp-sync history --record-database`."""

import contextlib
import fcntl
import io
import shutil
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync import cli
from kp_sync.baseline import BaselineChanged, BaselineManager, CloudStore
from kp_sync.config import ConfigError
from kp_sync.endpoints.rclone import RcloneEndpoint
from kp_sync.engine import SyncEngine, SyncError
from kp_sync.history_command import history_store_checks
from kp_sync.kdbx import inspect_kdbx
from kp_sync.record_database import (
    _refuse_unrelated,
    incomplete,
    record_database,
    record_text,
)
from kp_sync.state import HistoryState, database_record
from kp_sync.ui.fake import FakeUI
from tests import test_cloud_sync, test_database_identity
from tests.test_database_identity import root_of


class RecordDatabaseTest(unittest.TestCase):
    setUp = test_cloud_sync.CloudSyncTest.setUp
    engine = test_cloud_sync.CloudSyncTest.engine
    other_database = test_database_identity.DatabaseIdentityTest.other_database

    def unrecorded(self, host="left", **options):
        """A synchronized machine whose commits used no password."""
        engine = self.engine(host, **options)
        with (
            patch.object(SyncEngine, "_cached_password", return_value=None),
            patch.object(
                SyncEngine, "_request_credentials", return_value=(None, None)
            ),
        ):
            self.assertIsNone(engine.sync().pending)
        self.assertIsNone(self.local(engine).database)
        return engine

    def local(self, engine):
        return HistoryState.load(engine.run_directory / "state.json")

    @property
    def shared(self):
        return HistoryState.load(self.remote / "kp-sync" / "state.json")

    def files(self, engine):
        paths = [
            engine.config.hub,
            self.cloud_db,
            engine.run_directory / "state.json",
            self.remote / "kp-sync" / "state.json",
        ]
        return [path.read_bytes() for path in paths]

    def save_hub(self, engine, title="New"):
        database = PyKeePass(
            engine.config.hub, password="test-password", keyfile=self.key
        )
        database.add_entry(database.root_group, title, "user", "secret")
        database.save()

    def test_the_hub_is_recorded_everywhere_and_not_modified(self):
        engine = self.unrecorded(drive=True)
        files = self.files(engine)
        report = record_database(engine)
        root = root_of(engine.config.hub, self.key)
        self.assertTrue(report["changed"])
        self.assertEqual(report["root_uuid"], root)
        self.assertFalse(incomplete(report))
        for state in (
            self.local(engine),
            self.shared,
            HistoryState.load(self.mount / "kp-sync" / "state.json"),
        ):
            self.assertEqual(state.database.root_uuid, root)
            self.assertEqual(state.database.host, "left")
        self.assertEqual(self.files(engine)[:2], files[:2])
        self.assertEqual(list((engine.run_directory / "tmp").iterdir()), [])
        self.assertEqual(engine.sync().action, "unchanged")
        # Another machine only needs a sync.
        right = self.engine("right")
        right.sync()
        self.assertEqual(
            self.local(right).database, self.local(engine).database
        )

    def test_a_recorded_history_is_only_reported(self):
        engine = self.unrecorded()
        record_database(engine)
        files = self.files(engine)
        with patch.object(
            SyncEngine, "_request_credentials", side_effect=AssertionError
        ):
            report = record_database(engine)
        self.assertFalse(report["changed"])
        self.assertIn("already recorded", record_text(report))
        self.assertFalse(incomplete(report))
        self.assertEqual(self.files(engine), files)

    def refused(self, engine, message):
        files = self.files(engine)
        with self.assertRaisesRegex(SyncError, message):
            record_database(engine)
        self.assertEqual(self.files(engine), files)

    def test_an_unsynchronized_hub_is_refused(self):
        engine = self.unrecorded()
        self.save_hub(engine)
        with patch.object(
            SyncEngine, "_request_credentials", side_effect=AssertionError
        ):
            self.refused(engine, "kp-sync sync` first")
        shutil.copyfile(self.other_database(), engine.config.hub)
        self.refused(engine, "kp-sync sync` first")

    def test_a_plain_resave_can_be_recorded_after_a_sync(self):
        engine = self.unrecorded()
        database = PyKeePass(
            engine.config.hub, password="test-password", keyfile=self.key
        )
        database.save()
        with (
            patch.object(
                SyncEngine, "_request_credentials", return_value=(None, None)
            ),
            patch.object(SyncEngine, "_cached_password", return_value=None),
        ):
            self.assertIsNone(engine.sync().pending)
        self.assertTrue(record_database(engine)["changed"])

    def test_a_missing_or_damaged_hub_is_refused(self):
        engine = self.unrecorded()
        hub = engine.config.hub.read_bytes()
        engine.config.hub.write_bytes(b"broken")
        self.refused(engine, "hub cannot be read")
        engine.config.hub.unlink()
        with self.assertRaisesRegex(SyncError, "hub cannot be read"):
            record_database(engine)
        engine.config.hub.write_bytes(hub)
        self.assertTrue(record_database(engine)["changed"])

    def test_no_or_wrong_credentials_change_nothing(self):
        engine = self.unrecorded()
        for credentials, message in (
            ((None, None), "needs a password"),
            (("test-password", None), "needs a password"),
            (("wrong", self.key), "do not open the hub"),
        ):
            with patch.object(
                SyncEngine, "_request_credentials", return_value=credentials
            ):
                self.refused(engine, message)

    def test_the_password_is_asked_without_a_lock(self):
        engine = self.unrecorded()
        asked = []

        def ask(this):
            for name in ("lock", "access-op.lock"):
                path = this.run_directory / name
                with path.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            asked.append(this._credential_probes[0].read_bytes())
            return "test-password", self.key

        with patch.object(SyncEngine, "_request_credentials", ask):
            record_database(engine)
        self.assertEqual(asked, [engine.config.hub.read_bytes()])

    def test_the_hubs_bytes_check_the_keepassxc_password(self):
        engine = self.unrecorded(ui=FakeUI())
        engine.config.credentials["keepassxc"] = {"url": "https://x.invalid"}
        with (
            patch("kp_sync.keepassxc.retrieve", return_value="test-password"),
            patch.object(
                engine.credentials, "password", side_effect=AssertionError
            ),
        ):
            self.assertTrue(record_database(engine)["changed"])

    def test_another_database_recorded_meanwhile_is_refused(self):
        engine = self.unrecorded()
        state = self.shared
        state.database = database_record(str(uuid.uuid4()), "elsewhere")
        state.save(self.remote / "kp-sync" / "state.json")
        self.refused(engine, "records another database")
        self.assertIsNone(self.local(engine).database)

    def test_the_same_database_recorded_meanwhile_is_kept(self):
        engine = self.unrecorded()
        state = self.shared
        state.database = database_record(
            root_of(self.cloud_db, self.key), "elsewhere"
        )
        state.save(self.remote / "kp-sync" / "state.json")
        report = record_database(engine)
        self.assertFalse(report["changed"])
        self.assertEqual(report["host"], "elsewhere")
        self.assertEqual(self.local(engine).database, state.database)

    def test_a_version_gone_meanwhile_is_refused(self):
        engine = self.unrecorded()
        load = BaselineManager.load

        def changed(this, *args, **kwargs):
            state = load(this, *args, **kwargs)
            state.versions = {}
            state.copies = {}
            return state

        with patch.object(BaselineManager, "load", changed):
            self.refused(engine, "run the command again")

    def test_offline_it_is_recorded_here_and_published_later(self):
        engine = self.unrecorded()
        self.runner.online = False
        report = record_database(engine)
        self.assertTrue(report["changed"])
        self.assertTrue(incomplete(report))
        self.assertIn("next sync", record_text(report))
        self.assertIsNone(self.shared.database)
        self.assertIsNotNone(self.local(engine).database)
        self.runner.online = True
        engine.sync()
        self.assertEqual(self.shared.database, self.local(engine).database)

    def test_a_failed_publication_is_reported(self):
        engine = self.unrecorded()
        with patch.object(
            BaselineManager, "save", side_effect=BaselineChanged("moved")
        ):
            report = record_database(engine)
        self.assertIn("moved", report["publication_error"])
        self.assertTrue(incomplete(report))
        self.assertIn("not published", record_text(report))
        self.assertIsNotNone(self.local(engine).database)

    def test_an_incomplete_publication(self):
        report = {
            "shared_stores": {"s": "published"},
            "publication_error": None,
        }
        self.assertFalse(incomplete(report))
        self.assertTrue(incomplete(report | {"shared_stores": {}}))
        self.assertTrue(incomplete(report | {"publication_error": "x"}))
        for outcome, expected in (
            ("published", False),
            ("already current", False),
            ("another database", False),
            ("recorded", False),
            ("not recorded yet", True),
            ("unavailable", True),
            ("awaiting publication", True),
            ("failed: x", True),
        ):
            self.assertIs(
                incomplete(report | {"shared_stores": {"s": outcome}}),
                expected,
                outcome,
            )

    def test_a_record_stops_another_databases_history(self):
        # What the record is for: the cloud of another database.
        engine = self.unrecorded()
        record_database(engine)
        state = self.shared
        state.database = database_record(str(uuid.uuid4()), "elsewhere")
        path = self.remote / "kp-sync" / "state.json"
        state.save(path)
        content = path.read_bytes()
        with patch("kp_sync.baseline.error") as error:
            engine.sync()
        self.assertIn("another database", error.call_args.args[0])
        self.assertEqual(path.read_bytes(), content)

    def command(self, engine):
        output = io.StringIO()
        with (
            patch("kp_sync.cli.load_config", return_value=engine.config),
            patch(
                "kp_sync.cli.ensure_run_dir", return_value=engine.run_directory
            ),
            patch("kp_sync.cli.SyncEngine", return_value=engine) as made,
            contextlib.redirect_stdout(output),
        ):
            status = cli.main(["--ui", "none", "history", "--record-database"])
        return status, output.getvalue(), made

    def test_the_command(self):
        engine = self.unrecorded()
        self.runner.online = False
        status, output, _ = self.command(engine)
        self.assertEqual(status, 3)
        self.assertIn("unavailable", output)
        # Still not published: offline, then reachable but not synced.
        status, output, made = self.command(engine)
        self.assertEqual(status, 3)
        self.assertIn("already recorded", output)
        self.assertEqual(type(made.call_args.kwargs["ui"]).__name__, "NoneUI")
        self.runner.online = True
        files = self.files(engine)
        status, output, _ = self.command(engine)
        self.assertEqual(status, 3)
        self.assertIn("not recorded yet", output)
        self.assertEqual(self.files(engine), files)
        engine.sync()
        status, output, _ = self.command(engine)
        self.assertEqual(status, 0)
        self.assertIn("recorded", output)

    def test_without_any_store_it_is_incomplete(self):
        engine = self.unrecorded()
        engine.baseline_stores = ()
        report = record_database(engine)
        self.assertTrue(report["changed"])
        self.assertTrue(incomplete(report))
        self.assertIn("No history store", record_text(report))

    def foreign_folder(self):
        """A cloud folder with another, unrecorded history."""
        other = self.remote / "other" / "kp-sync"
        (other / "bases").mkdir(parents=True)
        foreign = self.other_database("foreign.kdbx")
        sha = inspect_kdbx(foreign).sha256
        shutil.copyfile(foreign, other / "bases" / f"{sha}.kdbx")
        state = HistoryState()
        state.commit(
            sha,
            (),
            "seed",
            ("cloud:fake:other",),
            size=foreign.stat().st_size,
        )
        state.save(other / "state.json")
        return other / "state.json"

    def test_an_unrelated_store_never_receives_the_record(self):
        self.unrecorded()
        path = self.foreign_folder()
        content = path.read_bytes()
        engine = self.engine("left", remote="fake:other")
        self.refused(engine, "wrong `remote`")
        # Also after a sync merged its versions into the cache.
        with (
            patch.object(
                SyncEngine, "_request_credentials", return_value=(None, None)
            ),
            patch.object(SyncEngine, "_cached_password", return_value=None),
        ):
            engine.sync()
        self.refused(engine, "wrong `remote`")
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(
            [item.name for item in (self.remote / "other").iterdir()],
            ["kp-sync"],
        )

    def test_stores_that_count_as_related(self):
        old, hub, new, other = (letter * 64 for letter in "abcd")
        state = HistoryState()
        for sha, parents in (
            (old, ()),
            (hub, (old,)),
            (new, (hub,)),
            (other, ()),
        ):
            state.commit(sha, parents, "x", ("cloud:fake",), size=1)
        record = database_record(str(uuid.uuid4()), "x")
        for held, database, related in (
            ((), None, True),
            ((old,), None, True),
            ((hub,), None, True),
            ((new,), None, True),
            ((other, old), None, True),
            ((other,), None, False),
            ((other,), record, True),
        ):
            stored = SimpleNamespace(
                versions=dict.fromkeys(held), database=database
            )
            baseline = SimpleNamespace(
                available=[SimpleNamespace(name="s")], states={"s": stored}
            )
            with self.subTest(held=held, database=database):
                if related:
                    _refuse_unrelated(baseline, state, hub)
                else:
                    with self.assertRaisesRegex(SyncError, "unrelated"):
                        _refuse_unrelated(baseline, state, hub)

    def test_a_hub_changed_during_the_question_is_refused(self):
        for gone in (False, True):
            engine = self.unrecorded(f"host-{gone}")
            before = (engine.run_directory / "state.json").read_bytes()

            def ask(this):
                if gone:
                    engine.config.hub.unlink()
                else:
                    self.save_hub(engine)
                return "test-password", self.key

            with patch.object(SyncEngine, "_request_credentials", ask):
                with self.assertRaisesRegex(SyncError, "hub changed"):
                    record_database(engine)
            self.assertEqual(
                (engine.run_directory / "state.json").read_bytes(), before
            )

    def test_both_locks_are_held_and_the_hooks_run(self):
        engine = self.unrecorded()
        calls = []
        hook = engine._credentials_hook

        def record(name):
            calls.append(name)
            hook(name)

        save = BaselineManager.save

        def locked(this, *args, **kwargs):
            for name in ("lock", "access-op.lock"):
                with (engine.run_directory / name).open("a") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append("save")
            return save(this, *args, **kwargs)

        with (
            patch.object(engine, "_credentials_hook", record),
            patch.object(BaselineManager, "save", locked),
        ):
            record_database(engine)
        self.assertEqual(calls, ["begin_run", "save", "end_run"])
        with (
            patch.object(engine, "_credentials_hook", record),
            patch.object(BaselineManager, "load", side_effect=OSError),
        ):
            with self.assertRaises(OSError):
                record_database(engine)
        self.assertEqual(calls[-2:], ["begin_run", "end_run"])

    def test_an_unencrypted_hub_is_refused(self):
        engine = self.unrecorded()
        with patch(
            "kp_sync.record_database.validate_hub_encryption",
            side_effect=ConfigError("unencrypted"),
        ):
            with self.assertRaisesRegex(ConfigError, "unencrypted"):
                record_database(engine)
        self.assertIsNone(self.local(engine).database)

    def test_a_decommissioned_drive_is_not_published_to(self):
        engine = self.unrecorded(drive=True)
        state = self.shared
        state.mark_drive("drive:serial:uuid", "decommissioned", "elsewhere")
        state.save(self.remote / "kp-sync" / "state.json")
        path = self.mount / "kp-sync" / "state.json"
        content = path.read_bytes()
        report = record_database(engine)
        self.assertEqual(list(report["shared_stores"]), ["cloud:fake"])
        self.assertEqual(path.read_bytes(), content)

    def test_the_hub_restores_a_missing_base(self):
        engine = self.unrecorded(drive=True)
        self.runner.online = False
        name = f"{inspect_kdbx(engine.config.hub).sha256}.kdbx"
        base = self.mount / "kp-sync" / "bases" / name
        base.unlink()
        (engine.run_directory / "bases" / name).unlink(missing_ok=True)
        report = record_database(engine)
        self.assertIsNone(report["publication_error"])
        self.assertEqual(base.read_bytes(), engine.config.hub.read_bytes())

    def test_a_second_cloud_is_not_awaited(self):
        engine = self.unrecorded()
        second = RcloneEndpoint("second", "fake:second", runner=self.runner)
        (self.remote / "second").mkdir()
        engine.baseline_stores += (CloudStore(second, "kp-sync"),)
        report = record_database(engine)
        self.assertFalse(incomplete(report))
        self.assertIn("another cloud", record_text(report))

    def test_the_keepassxc_password_is_for_one_operation(self):
        engine = self.unrecorded(ui=FakeUI())
        engine.config.credentials["keepassxc"] = {"url": "https://x.invalid"}
        engine._browser_attempted = True
        with patch(
            "kp_sync.keepassxc.retrieve", return_value="test-password"
        ) as retrieve:
            record_database(engine)
        retrieve.assert_called_once()
        self.assertIsNone(engine._browser_credentials)
        self.assertEqual(engine._transient_passwords, set())
        self.assertEqual(engine._known_credentials, [])

    def test_doctor_suggests_the_command_only_without_a_record(self):
        engine = self.unrecorded()

        def messages():
            return " ".join(
                message
                for _, _, message in history_store_checks(
                    engine.config,
                    run_directory=engine.run_directory,
                    stores=engine.baseline_stores,
                )
            )

        self.assertIn("--record-database", messages())
        self.runner.online = False
        record_database(engine)
        self.runner.online = True
        self.assertNotIn("--record-database", messages())
        self.assertIn("the next sync publishes it", messages())

    def test_the_command_reports_a_refusal(self):
        engine = self.unrecorded()
        self.save_hub(engine)
        with patch("kp_sync.cli.error") as error:
            status, output, _ = self.command(engine)
        self.assertEqual((status, output), (1, ""))
        self.assertIn("sync` first", error.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
