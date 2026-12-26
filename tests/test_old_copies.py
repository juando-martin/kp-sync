# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""An old file put back must not undo what came after it.

A machine or its home folder restored from an image or backup, or an old
image of a stick written back. Synthetic databases only.
"""

import hashlib
import json
import os
import shutil
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pykeepass import PyKeePass

from kp_sync.classify import CopyState, classify_all
from kp_sync.config import load_config
from kp_sync.credentials import CredentialProvider
from kp_sync.endpoints.file import FileEndpoint
from kp_sync.engine import SyncEngine
from kp_sync.history import settle_superseded, sha256_file
from kp_sync.state import HistoryState, StateError, merge_states
from kp_sync.ui.none import NoneUI
from tests.fixtures import create_database, delete_entry
from tests.test_credentials import FakeKeyring

PASSWORD = "test-password"


class Credentials:
    """A password that is cached, or only typed when asked for."""

    def __init__(self, *, cached=False, typed=False):
        self.cached, self.typed, self.asked = cached, typed, 0

    def cached_password(self):
        return PASSWORD if self.cached else None

    def password(self, ui):
        self.asked += not self.cached
        return PASSWORD if self.cached or self.typed else None

    def key_file(self, ui):
        return None

    def cache_password(self, password):
        pass


class OldCopyCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                CredentialProvider, "_backend", return_value=FakeKeyring()
            )
        )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.hub = self.root / "hub.kdbx"
        self.drive = self.root / "drive.kdbx"
        self.cloud = self.root / "cloud.kdbx"
        path = self.root / "config.toml"
        path.write_text(
            f"hub = {json.dumps(str(self.hub))}\nkey_file = false\n"
        )
        runtime = self.root / "runtime"
        runtime.mkdir()
        self.config = load_config(
            path,
            environ={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(runtime)},
            hostname="test-host",
        )
        self.run_dir = runtime / "kp-sync"
        self.run_dir.mkdir(mode=0o700)
        create_database(str(self.hub), password=PASSWORD)
        for path in (self.drive, self.cloud):
            shutil.copy2(self.hub, path)
        sha, size = sha256_file(str(self.hub))
        state = HistoryState()
        state.commit(
            sha,
            (),
            "test-host",
            (self.engine().hub_identity, "file:drive", "file:cloud"),
            size=size,
        )
        state.save(self.run_dir / "state.json")
        shutil.copy2(self.hub, self.base(sha, create=True))

    def base(self, sha, *, create=False):
        folder = self.run_dir / "bases"
        if create:
            folder.mkdir(mode=0o700, exist_ok=True)
        return folder / f"{sha}.kdbx"

    def engine(self, credentials=None, ui=None):
        return SyncEngine(
            self.config,
            (
                FileEndpoint("drive", self.drive, identity="file:drive"),
                FileEndpoint("cloud", self.cloud, identity="file:cloud"),
            ),
            run_directory=self.run_dir,
            ui=ui or NoneUI(),
            credentials=credentials or Credentials(),
        )

    def edit(self, *titles, path=None):
        """Save new entries as an application would."""
        path = path or self.hub
        database = PyKeePass(str(path), password=PASSWORD)
        for title in titles:
            database.add_entry(database.root_group, title, "user", "secret")
        database.save()

    def saved(self, *titles):
        self.edit(*titles)
        result = self.engine().sync()
        self.assertEqual(result.action, "committed")
        return self.hub.read_bytes()

    def titles(self, path):
        database = PyKeePass(str(path), password=PASSWORD)
        return {entry.title for entry in database.entries}

    def put_back(self, path, content, *, hours=48):
        path.write_bytes(content)
        if hours is not None:
            old = time.time() - hours * 3600
            os.utime(path, (old, old))

    def state(self):
        return HistoryState.load(self.run_dir / "state.json")

    def forget_old_versions(self):
        """As written by a release that did not keep them."""
        path = self.run_dir / "state.json"
        payload = json.loads(path.read_text())
        payload.pop("superseded", None)
        path.write_text(json.dumps(payload))

    def assertEverywhere(self, titles):
        for path in (self.hub, self.drive, self.cloud):
            self.assertEqual(self.titles(path), set(titles), path.name)


class KnownOldFileTest(OldCopyCase):
    """The history remembers the hashes of the versions it pruned."""

    def test_an_old_file_is_overwritten_without_a_password(self):
        old = self.saved("one")
        self.saved("two")
        self.saved("three")
        self.assertEqual(len(self.state().versions), 1)
        for path in (self.hub, self.drive):
            for hours in (48, None):  # an image, or a plain copy
                with self.subTest(path=path.name, hours=hours):
                    self.put_back(path, old, hours=hours)
                    credentials = Credentials()
                    result = self.engine(credentials).sync()
                    self.assertIsNone(result.pending)
                    self.assertEqual(credentials.asked, 0)
                    self.assertEverywhere({"one", "two", "three"})

    def test_with_a_newer_edit_elsewhere(self):
        old = self.saved("one")
        self.saved("two")
        self.put_back(self.hub, old)
        self.edit("phone", path=self.cloud)
        self.engine(Credentials(cached=True)).sync()
        self.assertEverywhere({"one", "two", "phone"})


class UnknownOldFileTest(OldCopyCase):
    """An old file whose version nothing remembers."""

    def test_an_old_hub_or_drive_is_compared_first(self):
        old = self.saved("one")
        self.saved("two")
        self.saved("three")
        for path in (self.hub, self.drive):
            with self.subTest(path=path.name):
                self.forget_old_versions()
                self.put_back(path, old)
                # Nobody to ask: it waits, and nothing is written.
                before = self.cloud.read_bytes()
                result = self.engine().sync()
                self.assertIn("older file", result.pending)
                self.assertEqual(self.cloud.read_bytes(), before)
                self.assertEqual(path.read_bytes(), old)
                result = self.engine(Credentials(typed=True)).sync()
                self.assertIsNone(result.pending)
                self.assertEverywhere({"one", "two", "three"})

    def test_an_edit_made_in_the_old_file_is_kept(self):
        old = self.saved("one")
        self.saved("two")
        self.forget_old_versions()
        self.put_back(self.hub, old)
        self.edit("offline")  # the file itself is new now
        self.engine(Credentials(cached=True)).sync()
        self.assertEverywhere({"one", "two", "offline"})

    def test_a_merge_does_not_take_what_it_lacks_as_deletions(self):
        old = self.saved("one")
        self.saved("two")
        self.forget_old_versions()
        self.put_back(self.drive, old)
        self.edit("three")
        self.engine(Credentials(typed=True)).sync()
        self.assertEverywhere({"one", "two", "three"})

    def test_an_ordinary_save_is_promoted_as_it_is(self):
        self.saved("one")
        for credentials in (Credentials(), Credentials(cached=True)):
            self.edit("more" + str(credentials.cached))
            content = self.hub.read_bytes()
            result = self.engine(credentials).sync()
            self.assertEqual(result.action, "committed")
            self.assertEqual(credentials.asked, 0)
            for path in (self.hub, self.drive, self.cloud):
                self.assertEqual(path.read_bytes(), content)

    def test_a_deletion_with_its_record_is_no_old_file(self):
        self.saved("one", "two")
        database = PyKeePass(str(self.hub), password=PASSWORD)
        delete_entry(database, "one")
        database.save()
        self.engine(Credentials(cached=True)).sync()
        self.assertEverywhere({"two"})


class SupersededTest(unittest.TestCase):
    """Which pruned version is known to be an ancestor of which."""

    def sha(self, name):
        return hashlib.sha256(name.encode()).hexdigest()

    def commit(self, state, name, parents=(), copies=("file:a",)):
        state.commit(
            self.sha(name),
            [self.sha(parent) for parent in parents],
            "host",
            copies,
            size=1,
        )

    def state_of(self, state, name, copy="file:a"):
        _, found = classify_all(
            {copy: self.sha(name)},
            state.copies,
            state.versions,
            hub_identity="hub:x",
            superseded=state.superseded,
        )
        return found[copy].state

    def test_an_ancestor_stays_known_and_a_lost_branch_does_not(self):
        state = HistoryState()
        self.commit(state, "1", copies=("file:a", "file:b"))
        self.commit(state, "2", ("1",))
        self.commit(state, "side", ("1",), copies=("file:b",))
        self.commit(state, "3", ("2",))
        state.prune()
        self.assertEqual(self.state_of(state, "2"), CopyState.STALE)
        # "side" goes without a merge: its copy was retired.
        del state.copies["file:b"]
        self.commit(state, "4", ("3",))
        state.prune()
        self.assertEqual(set(state.versions), {self.sha("4")})
        for name in "123":
            self.assertEqual(self.state_of(state, name), CopyState.STALE)
        self.assertEqual(self.state_of(state, "side"), CopyState.CHANGED)

    def test_newer_than_the_current_version_is_not_old(self):
        state = HistoryState()
        self.commit(state, "1", copies=("file:a", "cloud:x"))
        self.commit(state, "2", ("1",), copies=("cloud:x",))
        self.commit(state, "3", ("2",), copies=("cloud:x",))
        state.prune()  # "2" lies between two kept versions
        self.assertEqual(self.state_of(state, "2"), CopyState.CHANGED)
        self.assertEqual(self.state_of(state, "2", "cloud:x"), CopyState.STALE)

    def test_it_is_kept_by_a_file_a_merge_and_an_older_release(self):
        left, right = HistoryState(), HistoryState()
        for state in (left, right):
            self.commit(state, "1")
            self.commit(state, "2", ("1",))
        left.prune()
        payload = json.loads(json.dumps(left.to_dict()))
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(HistoryState.from_dict(payload), left)
        # The other store went on and pruned what this one still has.
        self.commit(right, "3", ("2",))
        right.prune()
        merged = merge_states([left, right])
        self.assertEqual(set(merged.versions), {self.sha("2"), self.sha("3")})
        for _ in range(2):
            for name in "12":
                self.assertEqual(self.state_of(merged, name), CopyState.STALE)
            merged.prune()
        self.assertEqual(set(merged.versions), {self.sha("3")})
        # Even if only one store knows the first, the other the second.
        (known,) = right.superseded.values()
        del known[self.sha("1")]
        self.assertEqual(
            self.state_of(merge_states([left, right]), "1"), CopyState.STALE
        )
        # A release from before keeps none: compared instead.
        payload = {**merged.to_dict(), "superseded": {}}
        old = HistoryState.from_dict(payload)
        self.assertEqual(self.state_of(old, "2"), CopyState.CHANGED)
        for wrong in ([], {"x": {}}, {self.sha("1"): {self.sha("2"): "1"}}):
            with self.assertRaises(StateError):
                HistoryState.from_dict({**payload, "superseded": wrong})

    def test_only_the_newest_are_kept(self):
        state = HistoryState()
        self.commit(state, "0")
        for number in range(1, 8):
            self.commit(state, str(number), (str(number - 1),))
        with patch.object(settle_superseded, "__kwdefaults__", {"limit": 3}):
            state.prune()
        (group,) = state.superseded.values()
        self.assertEqual(set(group), {self.sha(name) for name in "456"})

    def test_what_nothing_replaced_takes_no_place(self):
        state = HistoryState()
        self.commit(state, "0")
        self.commit(state, "1", ("0",))
        kept = {self.sha("1"): state.versions[self.sha("1")]}
        lost = {
            self.sha(name): replace(
                state.versions[self.sha("0")], generation=90 + int(name)
            )
            for name in "789"
        }
        settled = settle_superseded(
            {}, kept, {**state.versions, **lost}, limit=1
        )
        self.assertEqual(set(settled[self.sha("1")]), {self.sha("0")})


if __name__ == "__main__":
    unittest.main()
