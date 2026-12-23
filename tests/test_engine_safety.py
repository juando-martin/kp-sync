# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Engine rules found missing by the 2026-12 module review."""

import json
import shutil
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync.config import load_config
from kp_sync.credentials import CredentialProvider
from kp_sync.endpoints import EndpointUnavailable, FileEndpoint
from kp_sync.engine import SyncEngine, SyncError, _RestartSync
from kp_sync.history import sha256_file
from kp_sync.state import HistoryState
from kp_sync.ui.fake import FakeUI
from kp_sync.ui.none import NoneUI
from tests import test_cloud_sync
from tests.fixtures import kdbx4_bytes
from tests.test_baseline import FakeStore
from tests.test_credentials import FakeKeyring


def data(text):
    """Structurally valid KDBX bytes; no password opens them."""
    return kdbx4_bytes(text.encode() * 20)


class FailingEndpoint(FileEndpoint):
    """Cannot be written while ``failing``."""

    failing = True

    def store_if_unchanged(self, *args, **kwargs):
        if self.failing:
            raise EndpointUnavailable("synthetic write failure")
        return super().store_if_unchanged(*args, **kwargs)


class SafetyCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                CredentialProvider, "_backend", return_value=FakeKeyring()
            )
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        runtime = self.root / "runtime"
        runtime.mkdir()
        self.hub = self.root / "hub.kdbx"
        self.copy = self.root / "copy.kdbx"
        profile = self.root / "config.toml"
        profile.write_text(
            f"hub = {json.dumps(str(self.hub))}\nkey_file = false\n"
            "[sync]\nlock_timeout = 1\nmax_restarts = 1\n"
        )
        self.config = load_config(
            profile,
            environ={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(runtime)},
            hostname="alpha",
        )
        self.run_dir = runtime / "kp-sync"
        self.run_dir.mkdir(mode=0o700)
        self.store = FakeStore(self.root / "store")

    def engine(self, *extra, ui=None, stores=None, copy=FileEndpoint):
        return SyncEngine(
            self.config,
            (copy("a", self.copy, identity="file:a"), *extra),
            run_directory=self.run_dir,
            ui=ui or NoneUI(),
            baseline_stores=(self.store,) if stores is None else stores,
        )

    def write(self, text, *paths):
        for path in paths or (self.hub, self.copy):
            path.write_bytes(data(text))

    def commit(self, state, text, parents, copies):
        """Commit ``text``'s bytes as a version, with its base."""
        bases = self.run_dir / "bases"
        bases.mkdir(mode=0o700, exist_ok=True)
        staged = self.root / "staged"
        staged.write_bytes(data(text))
        sha, size = sha256_file(str(staged))
        state.commit(sha, parents, "alpha", copies, size=size)
        base = bases / f"{sha}.kdbx"
        base.write_bytes(data(text))
        base.chmod(0o600)
        return sha

    def seed(self, *copies):
        """Both copies hold "current", known here and in the store."""
        self.write("current")
        state = HistoryState()
        sha = self.commit(
            state,
            "current",
            (),
            (self.engine().hub_identity, "file:a", *copies),
        )
        state.save(self.run_dir / "state.json")
        return sha

    def state(self):
        return HistoryState.load(self.run_dir / "state.json")


class NewHistoryTest(SafetyCase):
    def test_a_question_pauses_the_endpoints_not_ends_them(self):
        # A departure keeps the credentials at a run's end, never while
        # a question is open.
        self.write("same")
        calls = []

        class Asked(FakeUI):
            def confirm(self, *args, **kwargs):
                calls.append("question")
                return super().confirm(*args, **kwargs)

        engine = self.engine(ui=Asked(confirmations=(True,)))
        for name in ("begin_run", "pause_run", "end_run"):
            setattr(
                engine.endpoints[0],
                name,
                lambda name=name: calls.append(name),
            )
        engine.sync()
        self.assertEqual(calls[:3], ["begin_run", "pause_run", "question"])
        self.assertEqual(calls.index("end_run"), len(calls) - 1)

    def test_identical_copies_need_a_reached_history(self):
        self.write("same")
        self.store.online = False
        result = self.engine(ui=FakeUI(confirmations=(True,))).sync()
        self.assertEqual(result.action, "pending")
        self.assertIn("cannot be reached", result.pending)
        self.assertEqual(self.state().versions, {})

    def test_differing_copies_need_a_reached_history(self):
        self.write("one", self.hub)
        self.write("two", self.copy)
        self.store.online = False
        result = self.engine(ui=FakeUI(confirmations=(True,))).sync()
        self.assertEqual(result.action, "pending")
        self.assertIn("cannot be reached", result.pending)

    def test_a_read_only_copy_never_starts_a_history(self):
        other = self.root / "readonly.kdbx"
        self.write("theirs", other)
        self.write("mine", self.copy)
        engine = SyncEngine(
            self.config,
            (
                FileEndpoint("r", other, identity="file:r", readonly=True),
                FileEndpoint("a", self.copy, identity="file:a"),
            ),
            run_directory=self.run_dir,
            ui=NoneUI(),
            baseline_stores=(self.store,),
        )
        waiting = (None, (), "waiting", "sync", None, None)
        with patch.object(
            engine, "_first_version", return_value=waiting
        ) as first:
            self.assertEqual(engine.sync().pending, "waiting")
        self.assertEqual(first.call_args.args[0].identity, "file:a")


class EarlierHubTest(SafetyCase):
    def reboot(self):
        """Lose the runtime files; the shared history stays."""
        self.assertEqual(self.engine().sync().action, "unchanged")
        shutil.rmtree(self.run_dir)
        self.run_dir.mkdir(mode=0o700)
        self.hub.unlink()

    def test_a_file_found_after_a_reboot_is_unknown(self):
        self.seed()
        self.reboot()
        self.write("an old file put there by hand", self.hub)
        # Every run: the first one has cached the shared history.
        for _ in range(2):
            result = self.engine().sync()
            self.assertEqual(result.action, "pending")
            identity = self.engine().hub_identity
            self.assertEqual(result.classifications[identity], "new")
            self.assertEqual(self.copy.read_bytes(), data("current"))

    def unknown_after(self, change, *copies):
        """Run a history command after the reboot, before a sync."""
        self.seed(*copies)
        self.reboot()
        engine = self.engine()
        change(engine)
        identity = engine.hub_identity
        self.assertNotIn(identity, self.state().copies)
        # Other machines still see this hub's record.
        shared = HistoryState.load(self.store.root / "state.json")
        self.assertIn(identity, shared.copies)
        self.write("an old file put there by hand", self.hub)
        result = self.engine().sync()
        self.assertEqual(result.action, "pending")
        self.assertEqual(result.classifications[identity], "new")
        self.assertEqual(self.copy.read_bytes(), data("current"))

    def test_unknown_after_retiring_a_copy(self):
        other = "hub:0123456789abcdef"
        self.unknown_after(
            lambda engine: engine.retire_copy(other, confirm=other), other
        )

    def test_unknown_after_decommissioning_a_drive(self):
        self.unknown_after(
            lambda engine: engine.decommission_drive("drive:S:U")
        )

    def test_unknown_after_retiring_a_session(self):
        session = "session:h:01234567"
        self.unknown_after(
            lambda engine: engine.retire_session(
                session, owner_confirmation=True
            ),
            session,
        )

    def test_a_persistent_hub_keeps_its_record(self):
        self.seed()
        self.assertEqual(self.engine().sync().action, "unchanged")
        shutil.rmtree(self.run_dir)
        self.run_dir.mkdir(mode=0o700)
        self.config = replace(self.config, hub_persistent=True)
        self.write("edited", self.hub)
        with patch("kp_sync.engine.validate_hub_encryption"):
            self.assertEqual(self.engine().sync().action, "committed")
        self.assertEqual(self.copy.read_bytes(), data("edited"))

    def test_a_hub_installed_before_a_failed_write_is_known(self):
        old = self.seed()
        state = self.state()
        new = self.commit(state, "newer", (old,), ())
        state.record_copies(new, ("file:b",), "beta")
        state.save(self.run_dir / "state.json")
        held = self.root / "b.kdbx"
        self.write("newer", held)
        other = FileEndpoint("b", held, identity="file:b")
        self.engine(other).sync()
        shutil.rmtree(self.run_dir)
        self.run_dir.mkdir(mode=0o700)
        self.hub.unlink()
        self.write("current", self.copy)
        state = HistoryState.load(self.store.root / "state.json")
        state.versions = self.pruned_back(state, old, new)
        state.record_copies(old, ("file:a",), "beta")
        state.save(self.store.root / "state.json")
        with self.assertRaisesRegex(SyncError, "synthetic"):
            self.engine(other, copy=FailingEndpoint).sync()
        self.assertEqual(self.hub.read_bytes(), data("newer"))
        self.write("an edit", self.hub)
        with patch("kp_sync.log.error") as error:
            result = self.engine(other).sync()
        error.assert_not_called()
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(self.copy.read_bytes(), data("an edit"))

    def pruned_back(self, state, old, new):
        """The store again as before ``old`` was pruned."""
        full = HistoryState()
        self.commit(full, "current", (), ())
        self.commit(full, "newer", (old,), ())
        bases = self.store.root / "bases"
        (bases / f"{old}.kdbx").write_bytes(data("current"))
        return {**full.versions}


class SharedIdentityTest(SafetyCase):
    def test_a_failed_publication_leaves_mergeable_records(self):
        state = HistoryState()
        hub = self.engine().hub_identity
        old = self.commit(state, "old", (), (hub, "drive:away:0"))
        self.write("current")
        self.commit(state, "current", (old,), (hub, "file:a"))
        state.save(self.run_dir / "state.json")
        self.assertEqual(self.engine().sync().action, "unchanged")
        shared = HistoryState.load(self.store.root / "state.json")
        shared.record_copies(old, (hub,), "twin")
        shared.save(self.store.root / "state.json")
        with (
            patch.object(
                self.store, "put", side_effect=EndpointUnavailable("offline")
            ),
            self.assertRaises(EndpointUnavailable),
        ):
            self.engine().sync()
        self.assertEqual(self.engine().sync().action, "unchanged")
        record = self.state().copies[hub]
        self.assertEqual((record.host, record.version == old), ("alpha", 0))


class ReadOnlyTest(SafetyCase):
    def setUp(self):
        super().setUp()
        self.other = self.root / "readonly.kdbx"
        self.write("current", self.other)
        self.seed("file:r")

    def sync(self, **options):
        told = []
        ui = FakeUI()
        ui.notify = told.append
        result = self.engine(
            FileEndpoint("r", self.other, identity="file:r", readonly=True),
            ui=ui,
        ).sync(**options)
        return result, told

    def backups(self):
        return [
            path.read_bytes() for path in (self.run_dir / "backups").iterdir()
        ]

    def test_a_changed_read_only_copy_does_not_stop_the_others(self):
        self.write("changed there", self.other)
        self.write("edited", self.hub)
        result, told = self.sync(dry_run=True)
        self.assertEqual((told, self.backups()), ([], []))
        result, told = self.sync()
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(self.copy.read_bytes(), data("edited"))
        self.assertEqual(self.other.read_bytes(), data("changed there"))
        self.assertEqual(len(told), 1, told)
        self.assertIn("restore --backup", told[0])
        self.assertIn(data("changed there"), self.backups())
        # Once for the same content.
        self.assertEqual(self.sync()[1], [])
        self.write("changed again", self.other)
        self.assertEqual(len(self.sync()[1]), 1)
        self.assertEqual(self.sync()[0].action, "unchanged")


class UnfinishedWriteTest(SafetyCase):
    def unfinished(self, *targets):
        """History whose oldest version only the write needs."""
        state = HistoryState()
        engine = self.engine(stores=())
        oldest = self.commit(state, "oldest", (), ())
        self.write("current")
        current = self.commit(
            state,
            "current",
            (oldest,),
            (
                engine.hub_identity,
                "file:a",
                "session:host:00000001",
                "hub:gone",
                "drive:S:0000-0001",
                "drive:S:0000-0002",
            ),
        )
        state.save(self.run_dir / "state.json")
        engine._ensure_runtime_dirs()
        engine._inflight_candidates = []
        candidate = self.root / "candidate"
        self.write("candidate", candidate)
        sha, size = sha256_file(str(candidate))
        engine._record_inflight_candidate(
            state, candidate, sha, (oldest, current), size, targets
        )
        return oldest

    def test_retiring_a_copy_keeps_its_parents(self):
        for name, retire in (
            (
                "session",
                lambda engine: engine.retire_session(
                    "session:host:00000001", owner_confirmation=True
                ),
            ),
            (
                "copy",
                lambda engine: engine.retire_copy(
                    "hub:gone", confirm="hub:gone"
                ),
            ),
            (
                "drive",
                lambda engine: engine.decommission_drive("S:0000-0001"),
            ),
        ):
            with self.subTest(name):
                oldest = self.unfinished("file:unreachable")
                retire(self.engine(stores=()))
                self.assertIn(oldest, self.state().versions)
                result = self.engine(stores=()).sync()
                self.assertEqual(result.action, "unchanged")

    def test_an_ended_session_does_not_keep_it(self):
        hub = self.engine().hub_identity
        self.unfinished(hub, "session:host:00000009")
        self.engine(stores=()).sync()
        self.assertFalse((self.run_dir / "inflight.json").exists())
        self.unfinished(hub, "file:unreachable")
        self.engine(stores=()).sync()
        self.assertTrue((self.run_dir / "inflight.json").exists())

    def test_an_installed_copy_completes_the_write(self):
        self.seed()
        self.engine().sync()
        self.hub.unlink()
        self.write("edited", self.copy)
        self.assertEqual(self.engine().sync().action, "committed")
        self.assertEqual(self.hub.read_bytes(), data("edited"))
        self.assertFalse((self.run_dir / "inflight.json").exists())


class LockReleaseTest(SafetyCase):
    def test_a_save_during_a_notification_is_kept(self):
        self.seed()
        state = self.state()
        hub = self.engine().hub_identity
        state.retire_copy(hub, "beta")
        state.save(self.run_dir / "state.json")
        ui = FakeUI()

        def notify(message):
            other = self.state()
            other.record_copies(
                next(iter(other.versions)), ("file:other",), "beta"
            )
            other.save(self.run_dir / "state.json")

        ui.notify = notify
        self.engine(ui=ui).sync()
        self.assertIn("file:other", self.state().copies)


class RaceTest(SafetyCase):
    def test_a_preserved_race_outlives_ordinary_backups(self):
        self.config = replace(
            self.config, backups=self.config.backups | {"keep": 1}
        )
        self.seed()
        self.write("edited", self.hub)
        exchange = __import__(
            "kp_sync.endpoints.file", fromlist=["_rename_exchange"]
        )._rename_exchange

        def raced(staged, target):
            Path(target).write_bytes(data("saved meanwhile"))
            return exchange(staged, target)

        with patch("kp_sync.endpoints.file._rename_exchange", raced):
            self.assertEqual(self.engine().sync().action, "pending")
        marker = json.loads((self.run_dir / "write-race.json").read_text())
        backup = self.run_dir / "backups" / marker["backup"]
        self.assertEqual(backup.read_bytes(), data("saved meanwhile"))
        from kp_sync.backups import backup_file

        backup_file(
            self.copy, self.run_dir / "backups", identity="file:a", keep=1
        )
        self.assertTrue(backup.exists())

    def test_the_newest_resolved_races_are_remembered(self):
        engine = self.engine()
        for number in range(70):
            engine._recovered = ()
            digest = f"{999 - number:064d}"
            engine._resolved_race = ("file:a", (digest,))
            engine._finish_write_race()
            self.assertIn(digest, engine._resolved_displaced())
        self.assertEqual(len(engine._resolved_displaced()), 64)


class AnsweringUI(FakeUI):
    """Takes the other side of every conflict, counting the reviews."""

    reviews_shown = 0

    def review(self, conflicts):
        self.reviews_shown += 1
        return {item["id"]: "other" for item in conflicts}


class OpenedCopiesTest(unittest.TestCase):
    """With databases a password opens."""

    setUp = test_cloud_sync.CloudSyncTest.setUp
    engine = test_cloud_sync.CloudSyncTest.engine
    edit = test_cloud_sync.CloudSyncTest.edit

    def test_a_restore_asks_for_the_current_password(self):
        # The cached one opens only the version to restore.
        self.engine("alpha").sync()
        database = PyKeePass(
            self.cloud_db, password="test-password", keyfile=self.key
        )
        database.password = "changed-password"
        database.save()
        engine = self.engine("alpha")
        engine.config = replace(
            engine.config,
            verify=engine.config.verify | {"foreign_check": "merge-only"},
        )
        ui = FakeUI(
            passwords=("changed-password",) * 4,
            choices=("configured key file",) * 4,
            confirmations=(True,) * 4,
        )
        engine.ui = ui
        self.assertEqual(engine.sync().action, "committed")
        engine = self.engine("alpha", ui=ui)
        (backup,) = (engine.run_directory / "backups").glob("*.kdbx")
        result = engine.restore("backup", backup.name, mode="replace")
        self.assertEqual(result.action, "committed", result.pending)

    def test_answers_survive_a_restart(self):
        # A stale-cache save is filtered into a new file every run.
        first = self.engine("alpha")
        first.sync()
        stale = self.cloud_db.read_bytes()
        hub = first.config.hub
        database = PyKeePass(hub, password="test-password", keyfile=self.key)
        database.add_entry(database.root_group, "Second", "u", "p")
        database.save()
        self.engine("alpha").sync()
        self.cloud_db.write_bytes(stale)
        # Clearly later than the entry's recorded change (KDBX: 1 s).
        time.sleep(1.1)
        self.edit(self.cloud_db, username="phone")
        self.edit(hub, username="laptop")

        ui = AnsweringUI()
        engine = self.engine("alpha", ui=ui)
        result = self.sync_restarted_once(engine)
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(ui.reviews_shown, 1)
        merged = PyKeePass(hub, password="test-password", keyfile=self.key)
        self.assertEqual(
            {entry.title: entry.username for entry in merged.entries},
            {"Example": "phone", "Second": "u"},
        )

    def test_answers_about_several_unknown_copies_survive_a_restart(self):
        self.engine("alpha").sync()
        extra = []
        time.sleep(1.1)
        for name in ("one", "two"):
            path = self.root / f"{name}.kdbx"
            shutil.copyfile(self.cloud_db, path)
            self.edit(path, username=name)
            time.sleep(1.1)
            extra.append(FileEndpoint(name, path, identity=f"file:{name}"))
        ui = AnsweringUI()
        result = self.sync_restarted_once(
            self.engine("alpha", ui=ui, extra=extra)
        )
        self.assertEqual(result.action, "committed", result.pending)
        self.assertEqual(ui.reviews_shown, 2)

    def sync_restarted_once(self, engine):
        """Sync; the run restarts once, after the answers."""
        check, calls = engine._check_candidate_database, []

        def restart_once(*args):
            calls.append(args)
            if len(calls) == 1:
                raise _RestartSync
            return check(*args)

        with patch.object(engine, "_check_candidate_database", restart_once):
            result = engine.sync()
        self.assertEqual(len(calls), 2)
        return result
