# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A key file that is there only while a key drive is plugged in."""

import builtins
import contextlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import create_autospec, patch

from pykeepass import PyKeePass

from kp_sync import drive_key
from kp_sync.config import load_config
from kp_sync.credentials import CredentialProvider, copy_slot
from kp_sync.endpoints import FileEndpoint
from kp_sync.engine import SyncEngine, SyncError
from kp_sync.history import sha256_file
from kp_sync.pending import PendingStore
from kp_sync.relay.service import RelayError, read_key_file
from kp_sync.state import HistoryState
from kp_sync.ui.base import UI
from kp_sync.ui.none import NoneUI
from tests.fixtures import create_database

PASSWORD = "synthetic"


class Keyring:
    """The keyctl operations over a dictionary of descriptions."""

    def __init__(self):
        self.keys = {}
        self.names = []

    def _id(self, name):
        if name not in self.names:
            self.names.append(name)
        return self.names.index(name)

    def link(self, *_):
        return 0

    def search(self, _ring, name):
        if name not in self.keys:
            raise OSError(126, "missing")
        return self._id(name)

    def read_key(self, key):
        return self.keys[self.names[key]]

    def add_key(self, name, value, *_):
        self.keys[name] = value
        return self._id(name)

    def update_key(self, key, value):
        self.keys[self.names[key]] = value

    def revoke(self, key):
        del self.keys[self.names[key]]

    def set_perm(self, *_):
        return 0

    set_timeout = set_perm


class PathTest(unittest.TestCase):
    def test_only_boundvaults_folder_comes_with_a_drive(self):
        with tempfile.TemporaryDirectory() as runtime:
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                for path, comes in (
                    (f"{runtime}/boundvault/kp-sync/pass.key", True),
                    (f"{runtime}/boundvault/../pass.key", False),
                    (f"{runtime}/boundvault-other/pass.key", False),
                    (f"{runtime}/boundvault", False),
                    ("/home/user/pass.key", False),
                    (None, False),
                ):
                    with self.subTest(path=path):
                        self.assertIs(drive_key.comes_with_drive(path), comes)
                        self.assertIs(drive_key.is_away(path), comes)
                        if not comes:
                            drive_key.require(path)
                key = Path(runtime, "boundvault/kp-sync/pass.key")
                key.parent.mkdir(parents=True)
                key.write_bytes(b"key")
                self.assertTrue(drive_key.comes_with_drive(key))
                self.assertFalse(drive_key.is_away(key))


class DriveKeyCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "runtime"
        self.run_dir = self.runtime / "kp-sync"
        self.run_dir.mkdir(parents=True, mode=0o700)
        self.runtime.chmod(0o700)
        self.enterContext(
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)})
        )
        self.keyring = Keyring()
        self.enterContext(
            patch.object(
                CredentialProvider, "_backend", return_value=self.keyring
            )
        )
        self.key = self.runtime / "boundvault/kp-sync/pass.key"
        self.key.parent.mkdir(parents=True)
        self.plug()
        self.hub = self.root / "hub.kdbx"
        self.a = self.root / "a.kdbx"
        self.b = self.root / "b.kdbx"
        self.config = self.profile(self.key)
        self.password = f"{CredentialProvider(self.config)._prefix()}password"

    def profile(self, key):
        path = self.root / "config.toml"
        path.write_text(
            f"hub = {json.dumps(str(self.hub))}\n"
            f"key_file = {json.dumps(str(key))}\n"
            "[ui]\nask_first = false\n"
            "[sync]\nlock_timeout = 1\nmax_restarts = 1\n"
        )
        return load_config(
            path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
            hostname="alpha",
        )

    def plug(self):
        self.key.write_bytes(b"synthetic key file contents")

    def pull(self):
        self.key.unlink(missing_ok=True)

    def engine(self, ui=None):
        return SyncEngine(
            self.config,
            (
                FileEndpoint("a", self.a, identity="file:a"),
                FileEndpoint("b", self.b, identity="file:b"),
            ),
            run_directory=self.run_dir,
            ui=ui or NoneUI(),
        )

    def open(self, path, password=PASSWORD):
        return PyKeePass(str(path), password=password, keyfile=str(self.key))

    def seed(self):
        """Hub, a and b in step, with one entry; the password cached."""
        create_database(
            str(self.hub), password=PASSWORD, keyfile=str(self.key)
        )
        database = self.open(self.hub)
        database.add_entry(database.root_group, "Example", "user", "initial")
        database.save()
        shutil.copy(self.hub, self.a)
        shutil.copy(self.hub, self.b)
        sha, size = sha256_file(str(self.hub))
        state = HistoryState()
        engine = self.engine()
        state.commit(
            sha,
            (),
            "alpha",
            (engine.hub_identity, "file:a", "file:b"),
            size=size,
        )
        state.save(self.run_dir / "state.json")
        engine._save_base(self.hub, sha)
        self.remember()

    def remember(self):
        self.keyring.keys = {self.password.encode(): PASSWORD.encode()}

    def change_both(self):
        left = self.open(self.a)
        left.entries[0].password = "left"
        left.save()
        right = self.open(self.b)
        right.entries[0].url = "https://right.example.test"
        right.save()

    def contents(self):
        return [path.read_bytes() for path in (self.hub, self.a, self.b)]

    def decisions(self):
        return set(PendingStore(self.run_dir).load()["decisions"])


class AwayTest(DriveKeyCase):
    def silent(self):
        """An interface that may not be asked anything."""
        return create_autospec(UI, instance=True)

    def assert_waits(self, result):
        self.assertEqual(result.action, "pending")
        self.assertIn("comes with a key drive", result.pending)
        self.assertEqual(self.decisions(), {drive_key.DECISION})

    def test_a_merge_waits_without_asking_and_goes_on_later(self):
        self.seed()
        self.change_both()
        self.pull()
        before = self.contents()
        for cached in (True, False):
            with self.subTest(cached=cached):
                if not cached:
                    self.keyring.keys = {}
                ui = self.silent()
                self.assert_waits(self.engine(ui).sync())
                self.assertEqual(ui.mock_calls, [])
                self.assertEqual(self.contents(), before)
                self.assertEqual(bool(self.keyring.keys), cached)
        self.plug()
        self.remember()
        self.assertEqual(self.engine().sync().action, "committed")
        self.assertEqual(self.decisions(), set())
        merged = self.open(self.hub).entries[0]
        self.assertEqual(merged.password, "left")
        self.assertEqual(merged.url, "https://right.example.test")

    @contextlib.contextmanager
    def useless_drive(self):
        """A drive is in, but it does not open the key file."""
        with (
            patch("kp_sync.drives.list_drives", return_value=["a drive"]),
            patch.object(
                drive_key, "_problem", return_value="pass.key.age is damaged"
            ),
        ):
            yield

    def test_with_a_drive_in_nobody_is_told_to_plug_it_in(self):
        self.seed()
        self.change_both()
        self.pull()
        before = self.contents()
        cached = dict(self.keyring.keys)
        ui = self.silent()
        with self.useless_drive():
            result = self.engine(ui).sync()
            with self.assertRaisesRegex(RelayError, "is damaged"):
                read_key_file(self.config, self.run_dir)
        # It still waits, asks nothing and judges no password.
        self.assertEqual(result.action, "pending")
        self.assertIn("although a key drive is plugged in", result.pending)
        self.assertIn("pass.key.age is damaged", result.pending)
        self.assertNotIn("plug it in", result.pending)
        self.assertEqual(self.decisions(), {drive_key.DECISION})
        self.assertEqual(ui.mock_calls, [])
        self.assertEqual(self.contents(), before)
        self.assertEqual(self.keyring.keys, cached)

    def test_one_change_needs_no_key_and_its_password_is_kept(self):
        # As without a cached password: checked by structure alone.
        self.seed()
        database = self.open(self.a)
        database.entries[0].password = "changed"
        database.save()
        self.pull()
        ui = self.silent()
        self.assertEqual(self.engine(ui).sync().action, "committed")
        self.assertEqual(ui.mock_calls, [])
        self.assertTrue(self.keyring.keys)
        self.plug()
        self.assertEqual(self.open(self.hub).entries[0].password, "changed")

    def test_an_ordinary_missing_key_file_is_still_asked_for(self):
        self.seed()
        self.change_both()
        chosen = self.root / "chosen.key"
        shutil.copy(self.key, chosen)
        self.config = self.profile(self.root / "elsewhere.key")
        self.keyring.keys = {}
        ui = self.silent()
        ui.password.return_value = PASSWORD
        ui.file_path.return_value = chosen
        self.assertEqual(self.engine(ui).sync().action, "committed")
        ui.file_path.assert_called()

    def test_a_drive_pulled_while_the_password_is_asked(self):
        # Never tried, so it is neither wrong nor worth keeping.
        self.seed()
        self.change_both()
        self.keyring.keys = {}
        ui = self.silent()

        def typed(_prompt):
            self.pull()
            return "never tried"

        ui.password.side_effect = typed
        self.assert_waits(self.engine(ui).sync())
        self.assertEqual(ui.password.call_count, 1)
        ui.file_path.assert_not_called()
        ui.notify.assert_not_called()
        self.assertEqual(self.keyring.keys, {})

    def test_a_drive_pulled_before_the_answer_to_review_now(self):
        self.seed()
        self.change_both()
        self.keyring.keys = {}
        self.config.ui["ask_first"] = True
        ui = self.silent()

        def yes(_prompt, *, default=False):
            self.pull()
            return True

        ui.confirm.side_effect = yes
        self.assert_waits(self.engine(ui).sync())
        self.assertEqual(ui.confirm.call_count, 1)
        ui.password.assert_not_called()
        ui.credential_lookup.assert_not_called()

    def test_keepassxc_is_not_asked_once_the_drive_left_either(self):
        self.seed()
        self.change_both()
        self.keyring.keys = {}
        self.config.ui["ask_first"] = True
        self.config.credentials["keepassxc"] = {"url": "kp-sync://test"}
        ui = self.silent()

        def yes(_prompt, *, default=False):
            self.pull()
            return True

        ui.confirm.side_effect = yes
        ui.credential_lookup.return_value = None
        self.assert_waits(self.engine(ui).sync())
        ui.credential_lookup.assert_not_called()
        ui.password.assert_not_called()

    def test_a_copys_own_password_is_kept_until_the_key_is_back(self):
        self.seed()
        engine = self.engine(self.silent())
        slot = copy_slot("file:b")
        name = f"kp-sync:default:copy:{slot}".encode()
        self.keyring.keys[name] = b"other"
        engine._path_identities[self.b] = "file:b"
        self.pull()
        with self.assertRaises(drive_key.KeyFileAway):
            engine._resolve_alternate_credentials(self.b)
        self.assertIn(name, self.keyring.keys)
        self.assertEqual(engine.ui.mock_calls, [])

    def test_the_key_leaves_just_before_a_copys_password_is_tried(self):
        self.seed()
        engine = self.engine(self.silent())
        name = f"kp-sync:default:copy:{copy_slot('file:b')}".encode()
        self.keyring.keys[name] = b"other"
        engine._path_identities[self.b] = "file:b"
        cached = engine._copy_credential

        def leaving(method, *args):
            answer = cached(method, *args)
            if method == "cached_copy_password":
                self.pull()
            return answer

        with (
            patch.object(engine, "_copy_credential", leaving),
            self.assertRaises(drive_key.KeyFileAway),
        ):
            engine._resolve_alternate_credentials(self.b)
        self.assertIn(name, self.keyring.keys)

    def test_the_wait_ends_even_if_another_question_follows(self):
        self.seed()
        self.change_both()
        self.pull()
        self.assert_waits(self.engine().sync())
        self.plug()
        self.keyring.keys = {}  # now the password is missing
        self.assertEqual(self.engine().sync().action, "pending")
        self.assertTrue(self.decisions())
        self.assertNotIn(drive_key.DECISION, self.decisions())

    def test_a_restore_says_what_to_do(self):
        self.seed()
        old = self.root / "old.kdbx"
        shutil.copy(self.hub, old)
        self.change_both()
        self.engine().sync()
        self.pull()
        with self.assertRaisesRegex(SyncError, "plug it in and repeat"):
            self.engine().restore("file", str(old))
        with (
            self.useless_drive(),
            self.assertRaisesRegex(SyncError, "damaged; repeat the restore"),
        ):
            self.engine().restore("file", str(old))
        self.assertEqual(self.decisions(), set())

    def test_the_drive_may_leave_at_any_moment(self):
        """Pull it before and after each time the key file is read."""
        real = builtins.open
        reads = []

        def run(leave):
            """Synchronize; ``leave`` is (read number, before)."""
            reads.clear()

            def reading(path, *args, **kwargs):
                if str(path) != str(self.key):
                    return real(path, *args, **kwargs)
                reads.append(path)
                if leave == (len(reads), True):
                    self.pull()
                opened = real(path, *args, **kwargs)
                if leave == (len(reads), False):
                    self.pull()  # an open file is still read
                return opened

            with patch(
                "pykeepass.kdbx_parsing.common.open", reading, create=True
            ):
                return self.engine().sync()

        self.seed()
        self.change_both()
        start = {
            path: path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }
        self.assertEqual(run(None).action, "committed")
        count = len(reads)
        self.assertGreater(count, 4)
        waited = 0
        for number in range(1, count + 1):
            for before in (True, False):
                with self.subTest(read=number, before=before):
                    for path in list(self.root.rglob("*")):
                        if path.is_file() and path not in start:
                            path.unlink()
                    for path, content in start.items():
                        path.write_bytes(content)
                    self.remember()
                    changed = self.contents()
                    result = run((number, before))
                    self.assertTrue(self.keyring.keys)
                    if result.action == "pending":
                        waited += 1
                        self.assert_waits(result)
                        self.assertEqual(self.contents(), changed)
                    else:
                        self.assertEqual(result.action, "committed")
                    self.plug()
                    again = self.engine().sync().action
                    self.assertIn(again, {"committed", "unchanged"})
                    self.assertEqual(self.decisions(), set())
                    for path in (self.hub, self.a, self.b):
                        entry = self.open(path).entries[0]
                        self.assertEqual(entry.password, "left")
                        self.assertEqual(
                            entry.url, "https://right.example.test"
                        )
        self.assertGreater(waited, count)


class ReportTest(DriveKeyCase):
    def test_doctor_waits_only_for_a_key_file_that_comes_with_a_drive(self):
        from kp_sync.relay.doctor import relay_checks

        def relay(config):
            return {name: ok for name, ok, _ in relay_checks(config)}

        self.pull()
        self.assertTrue(relay(self.config)["relay:key-file"])
        with self.assertRaisesRegex(RelayError, "plug it in"):
            read_key_file(self.config)
        elsewhere = self.profile(self.root / "elsewhere.key")
        self.assertFalse(relay(elsewhere)["relay:key-file"])
        with self.assertRaisesRegex(RelayError, "cannot read"):
            read_key_file(elsewhere)

    def test_the_keepassxc_test_does_not_judge_the_password(self):
        from kp_sync import keepassxc

        self.seed()
        self.pull()
        with patch("kp_sync.verify._open_database") as opened:
            result = keepassxc.test_lookup(
                self.config, retrieve_password=lambda *_: PASSWORD
            )
        opened.assert_not_called()
        self.assertIsNone(result["opens_database"])
        self.assertIn("comes with a key drive", result["message"])


if __name__ == "__main__":
    unittest.main()
