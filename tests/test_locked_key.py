# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A key file kept encrypted, opened by a drive (faked)."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import cli, drive_key, locked_key
from kp_sync.boundvault import Boundvault
from kp_sync.config import load_config
from kp_sync.drive_setup import DriveSetupError, preview
from kp_sync.drives import Drive
from kp_sync.gui import commands
from kp_sync.integration import boundvault_checks
from kp_sync.locked_key import LockedKeyError
from kp_sync.setup_host import SetupError
from kp_sync.setup_host import setup as setup_host
from tests.test_drive_sealing import IDENTITY, PROGRAM, SealingCase

HAVE_TOMLKIT = importlib.util.find_spec("tomlkit") is not None
RECIPIENT = "age1keepass"
KEY = b"the synthetic key file"


class LockedCase(SealingCase):
    """A drive sealed with the unlocking key, and a disk for backups."""

    def setUp(self):
        super().setUp()
        self.runtime = self.home / "run"
        self.runtime.mkdir(mode=0o700)
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.runtime)},
            )
        )
        self.other = self.home / "OTHER"
        self.other.mkdir()
        self.backup = self.other / "pass.keyx"
        self.enterContext(
            patch.object(locked_key, "_same_device", self.same_device)
        )
        self.real_disks = locked_key._disks
        self.disks = {"other": {"sdc"}, "mount": {"sdb"}, "own": {"sda"}}
        self.enterContext(
            patch.object(
                locked_key, "_disks", lambda path: self.disks[self.disk(path)]
            )
        )
        # The tests' own folder may be in memory.
        self.real_in_memory = locked_key._in_memory
        self.memory = self.enterContext(
            patch.object(locked_key, "_in_memory", return_value=False)
        )
        self.vault.features += [
            "locked-files",
            "locked-write",
            "locked-check",
        ]
        self.vault.this = ("beta",)
        self.vault.bundles.append(self.key_bundle("keepass"))
        state = {"actions": ["kp-sync"], "bundles": ["keepass"]}
        self.vault.listed = {"key-daily": state}
        self.vault.sealed = json.loads(json.dumps(state))
        self.tool = Boundvault(self.vault)
        self.key = self.home / "pass.keyx"
        self.key.write_bytes(KEY)
        self.locked = self.home / ".config/kp-sync/beta.key.age"
        self.published = self.runtime / "boundvault/kp-sync-beta/pass.keyx"
        self.use_key(self.key)
        self.restarts = []

    @staticmethod
    def key_bundle(name, hosts=("beta",), recipient=RECIPIENT):
        return {
            "name": name,
            "hosts": list(hosts),
            "items": [
                {"type": "unlock-key", "name": name, "recipient": recipient}
            ],
            "problem": "",
        }

    def same_device(self, path, other):
        def disk(place):
            place = Path(place)
            return [
                place.is_relative_to(self.other),
                place.is_relative_to(self.mount),
            ]

        return disk(path) == disk(other)

    def disk(self, path):
        for name in ("other", "mount"):
            if Path(path).is_relative_to(getattr(self, name)):
                return name
        return "own"

    @property
    def source(self):
        return self.home / ".config/kp-sync/beta.toml"

    def use_key(self, path):
        text = self.source.read_text().splitlines(True)
        lines = [line for line in text if not line.startswith("key_file")]
        self.source.write_text(
            f"key_file = {json.dumps(str(path))}\n" + "".join(lines)
        )
        self.config = self.load()

    def load(self):
        return load_config(
            profile="beta",
            environ={
                "HOME": str(self.home),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
        )

    def restart(self, config, *, runner):
        self.restarts.append(config.profile)
        return "restarted", []

    def readable(self, content):
        """Files that hold ``content`` as it is."""
        return sorted(
            str(path.relative_to(self.home))
            for path in self.home.rglob("*")
            if path.is_file() and content in path.read_bytes()
        )

    def lock_it(self):
        """The profile already uses the encrypted file; drive away."""
        self.vault.locks["kp-sync-beta"] = {
            "key": "keepass",
            "recipient": RECIPIENT,
            "file": str(self.locked),
            "dest": "kp-sync-beta/pass.keyx",
        }
        self.locked.write_bytes(self.vault.encrypted(RECIPIENT, KEY))


class CreateTest(LockedCase):
    def create(self, **options):
        place = locked_key.find_place(self.tool, "beta", self.locked)
        return locked_key.create(
            self.tool,
            place,
            self.mount,
            options.get("backup", self.backup),
            out=self.lines.append,
        )

    def failed(self, text, **options):
        """It fails with ``text`` and leaves nothing."""
        with self.assertRaisesRegex(LockedKeyError, text):
            self.create(**options)
        self.assertEqual(self.vault.locks, {})
        self.assertFalse(self.locked.exists())
        self.assertEqual(list(self.other.iterdir()), [])

    def test_a_new_key_is_readable_only_in_the_backup_and_the_ram(self):
        self.assertEqual(self.create(), self.published)
        content = self.backup.read_bytes()
        self.assertIn(b"<KeyFile>", content)
        self.assertEqual(self.backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            self.readable(content),
            ["OTHER/pass.keyx", "run/boundvault/kp-sync-beta/pass.keyx"],
        )
        self.assertEqual(
            self.vault.changes, ["locked add", "locked write", "start"]
        )
        self.assertIn("losing them loses the database", self.shown())

    def test_no_step_can_fail_and_leave_something(self):
        for command in ("add", "write", "check", "start"):
            with self.subTest(command=command):
                self.vault.failing = {command: (1, "failed", f"no {command}")}
                self.failed(f"no {command}.*nothing was left behind")
        self.vault.failing = {}
        with patch.object(self.vault, "_opened", return_value=[]):
            self.failed("did not publish")
        with patch.object(self.vault, "_open", return_value=b"another"):
            with patch.object(locked_key, "_check", return_value=None):
                self.failed("is not the key file")
        real = self.vault._locked

        def interrupted(argv, words, given):
            done = real(argv, words, given)
            if words[0] == "write":
                raise KeyboardInterrupt
            return done

        with patch.object(self.vault, "_locked", interrupted):
            # Whose it is is not known then: named, not deleted.
            with self.assertRaisesRegex(LockedKeyError, "look whose it is"):
                self.create()
        self.assertEqual(self.vault.locks, {})
        self.locked.unlink()
        with patch.object(self.tool, "start", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.create()
        self.assertFalse(self.locked.exists() or self.backup.exists())
        # And it can be repeated then.
        self.create()

    def test_without_a_backup_that_reads_back_there_is_no_key(self):
        for backup, text in (
            (self.home / "pass-copy.keyx", "on this computer"),
            (self.mount / "pass.keyx", "on the key drive"),
            (self.other / "no/pass.keyx", "does not exist"),
        ):
            with self.subTest(backup=backup):
                self.failed(text, backup=backup)
        self.backup.write_bytes(b"mine")
        with self.assertRaisesRegex(LockedKeyError, "exists already"):
            self.create()
        self.assertEqual(self.backup.read_bytes(), b"mine")
        self.backup.unlink()
        real = os.posix_fadvise

        def differs(file, *arguments):
            self.backup.write_bytes(b"torn")
            return real(file, *arguments)

        with patch("kp_sync.keyfile.os.posix_fadvise", differs):
            self.failed("reads back differently")
        self.assertEqual(self.vault.changes, [])

    def test_a_backup_on_the_same_stick_or_in_memory_is_refused(self):
        self.disks["other"] = {"sdb"}  # another partition of it
        self.failed("on the key drive")
        self.disks["other"] = {"sda", "nvme0n1"}  # or of the computer's
        self.failed("same disk as this computer")
        self.disks["other"] = {"sdc"}
        self.memory.return_value = True
        self.failed("a restart empties it")

    def test_the_disk_of_a_folder(self):
        def disks(found, slaves=()):
            block = self.home / "sys" / found
            block.mkdir(parents=True)
            for name in slaves:
                (block / "slaves").mkdir(exist_ok=True)
                (block / "slaves" / name).symlink_to(self.home / "sys" / name)
            return block

        (disks("sdb/sdb1") / "partition").touch()
        disks("sdb1").rmdir()
        (self.home / "sys/sdb1").symlink_to(self.home / "sys/sdb/sdb1")
        dm = disks("dm-0", ["sdb1"])
        real = Path

        def path(*parts):
            if str(parts[0]) == "/sys/dev/block":
                return real(self.home / "blocks")
            return real(*parts)

        info = self.home.stat().st_dev
        blocks = self.home / "blocks"
        blocks.mkdir()
        link = blocks / f"{os.major(info)}:{os.minor(info)}"
        with patch.object(locked_key, "Path", path):
            self.assertIsNone(self.real_disks(self.home))
            for target in (dm, self.home / "sys/sdb1"):
                link.symlink_to(target)
                self.assertEqual(self.real_disks(self.home), {"sdb"})
                link.unlink()

    def test_a_folder_in_memory_is_recognised(self):
        real = self.real_in_memory
        self.assertTrue(real(Path("/dev/shm")))
        self.assertFalse(real(Path("/proc")))

    def test_what_is_taken_back_is_only_what_was_made(self):
        real = locked_key._fill

        def swapped(tool, place, content, mount, undo, held):
            self.backup.unlink()
            if self.leave:
                self.backup.write_bytes(b"someone else's key")
            real(tool, place, content, mount, undo, held)

        self.vault.failing = {"start": (1, "failed", "no start")}
        for self.leave, text in (
            (True, "another file now; it was left"),
            (False, "cannot be removed"),
        ):
            with self.subTest(text=text):
                with (
                    patch.object(locked_key, "_fill", swapped),
                    self.assertRaisesRegex(LockedKeyError, text),
                ):
                    self.create()
                self.assertFalse(self.locked.exists())
                if self.leave:
                    self.assertEqual(
                        self.backup.read_bytes(), b"someone else's key"
                    )
                    self.backup.unlink()

    def test_an_encrypted_file_that_cannot_be_read_is_not_forgotten(self):
        read = locked_key._read_in

        def unreadable(folder, name):
            if name == self.locked.name:
                raise OSError(5, "I/O error")
            return read(folder, name)

        with (
            patch.object(locked_key, "_read_in", unreadable),
            self.assertRaisesRegex(LockedKeyError, "cannot be removed"),
        ):
            self.create()
        self.assertFalse(self.backup.exists())

    def test_a_drive_that_left_is_explained(self):
        self.mount.rename(self.home / "GONE")
        with self.assertRaisesRegex(LockedKeyError, "cannot look at"):
            self.real_disks(self.mount)

    def swap(self, folder):
        """Another disk comes to ``folder``; returns the old one."""
        gone = folder.with_name(folder.name + "-GONE")
        folder.rename(gone)
        folder.mkdir()
        return gone

    def test_the_backup_s_disk_must_still_be_there(self):
        for name in ("check_backup_place", "save_key_file"):
            real = getattr(locked_key, name)
            gone = []

            def then_another(*args, **options):
                result = real(*args, **options)
                gone.append(self.swap(self.other))
                return result

            with (
                self.subTest(after=name),
                patch.object(locked_key, name, then_another),
            ):
                self.failed("another disk or drive is at")
                # Neither the new folder nor the old one has the key.
                self.assertEqual(list(gone[0].iterdir()), [])
                gone[0].rmdir()

    def test_another_disk_never_gets_the_readable_key(self):
        real, seen = locked_key._same_folder, []

        def then_another(*arguments):
            real(*arguments)
            if not seen:
                seen.append(self.swap(self.other))

        with patch.object(locked_key, "_same_folder", then_another):
            self.failed("another disk or drive is at")
        self.assertEqual(list(seen[0].iterdir()), [])
        seen[0].rmdir()

        # Swapped after the look at the place: nothing is written.
        look = locked_key.check_backup_place

        def swapped(*arguments):
            note = look(*arguments)
            self.swap(self.other)
            return note

        with (
            patch.object(locked_key, "check_backup_place", swapped),
            patch.object(locked_key, "save_key_file") as saved,
        ):
            self.failed("another disk or drive is at")
        saved.assert_not_called()

    def test_an_encrypted_file_on_another_disk_is_left(self):
        real = self.vault._locked
        theirs = b"the only way into something"

        def then_another(argv, words, data):
            done = real(argv, words, data)
            if words[0] == "write":
                self.gone = self.swap(self.locked.parent)
                (self.gone / "beta.toml").rename(self.source)
                self.locked.write_bytes(theirs)
                self.vault.failing = {"check": (1, "failed", "no check")}
            return done

        with (
            patch.object(self.vault, "_locked", then_another),
            self.assertRaisesRegex(LockedKeyError, "nothing was left behind"),
        ):
            self.create()
        self.assertEqual(self.locked.read_bytes(), theirs)
        self.assertFalse((self.gone / self.locked.name).exists())

    def test_disks_that_cannot_be_told_are_said_not_refused(self):
        for name in ("other", "mount", "own"):
            with (
                self.subTest(unknown=name),
                patch.dict(self.disks, {name: None}),
            ):
                self.assertIn(
                    "make sure of it",
                    locked_key.check_backup_place(
                        self.backup, self.mount, self.locked
                    ),
                )
        self.assertIsNone(
            locked_key.check_backup_place(self.backup, self.mount, self.locked)
        )
        self.disks["own"] = None
        self.create()
        self.assertIn("make sure of it", self.shown())

    def test_the_disks_of_a_zfs_pool_and_of_btrfs(self):
        blocks = self.home / "blocks"
        for disk, part in (("sda", "sda4"), ("sdb", "sdb1")):
            (self.home / "sys" / disk / part).mkdir(parents=True)
            (self.home / "sys" / disk / part / "partition").touch()
            blocks.mkdir(exist_ok=True)
            (blocks / part).symlink_to(self.home / "sys" / disk / part)
        devices = self.home / "btrfs/some-uuid/devices"
        devices.mkdir(parents=True)
        for part in ("sda4", "sdb1"):
            (devices / part).touch()
        real = Path
        places = {
            "/sys/dev/block": self.home / "none",
            "/sys/class/block": blocks,
            "/sys/fs/btrfs": self.home / "btrfs",
        }

        def path(*parts):
            return real(places.get(str(parts[0]), parts[0]), *parts[1:])

        listed = (
            "pool\t816G\n\tmirror-0\t816G\n" "\t/dev/sda4\t1\n\t/dev/sdb1\t1\n"
        )

        def disks(kind, source, output="", status=0):
            def runner(argv, **options):
                self.assertEqual(argv, ["zpool", "list", "-vHPL", "pool"])
                return subprocess.CompletedProcess(argv, status, output, "")

            with (
                patch.object(locked_key, "Path", path),
                patch.object(
                    locked_key, "_filesystem", return_value=(kind, source)
                ),
            ):
                return self.real_disks(self.home, runner)

        both = {"sda", "sdb"}
        self.assertEqual(disks("zfs", "pool/home", listed), both)
        self.assertEqual(disks("btrfs", "/dev/sdb1"), both)
        with patch.object(Path, "iterdir", side_effect=OSError(5, "gone")):
            self.assertIsNone(disks("btrfs", "/dev/sdb1"))
        (devices / "sdb1").unlink()  # no filesystem names it
        self.assertIsNone(disks("btrfs", "/dev/sdb1"))
        self.assertIsNone(disks("zfs", "pool/home", status=1))
        # One that cannot be found may be any.
        unknown = listed + "\t/dev/sdz1\t1\n"
        self.assertIsNone(disks("zfs", "pool/home", unknown))
        self.assertIsNone(disks("nfs4", "server:/x"))

    def test_a_drive_without_the_key_is_no_place_for_a_new_one(self):
        self.vault.sealed["bundles"] = []
        self.failed("does not bring the unlocking key keepass")

    def test_an_encrypted_file_that_is_there_is_never_replaced(self):
        self.locked.write_bytes(b"the only way into something")
        with self.assertRaisesRegex(LockedKeyError, "exists already"):
            self.create()
        self.locked.unlink()
        real = self.vault._locked

        def appears(argv, words, given):
            if words[0] == "write":
                self.locked.write_bytes(b"the only way into something")
            return real(argv, words, given)

        with patch.object(self.vault, "_locked", appears):
            with self.assertRaisesRegex(LockedKeyError, "look whose it is"):
                self.create()
        self.assertEqual(
            self.locked.read_bytes(), b"the only way into something"
        )
        self.assertFalse(self.backup.exists())

    def test_the_unlocking_key_is_never_guessed(self):
        self.vault.bundles.append(self.key_bundle("second", recipient="age1b"))
        with self.assertRaisesRegex(
            LockedKeyError, "several.*keepass, second"
        ):
            self.create()
        place = locked_key.find_place(
            self.tool, "beta", self.locked, unlocking_key="second"
        )
        self.assertEqual((place.key, place.recipient), ("second", "age1b"))
        for bundle in self.vault.bundles:
            bundle["hosts"] = ["alpha"]
        with self.assertRaisesRegex(LockedKeyError, "source new-key"):
            self.create()
        self.assertEqual(self.vault.changes, [])

    def test_the_window_uses_the_same_steps(self):
        self.assertTrue(commands.can_lock_key_file(runner=self.vault))
        path, text = commands.create_locked_key(
            "beta", str(self.mount), str(self.backup), "", runner=self.vault
        )
        self.assertEqual(path, self.published)
        self.assertIn("In KeePassXC, enter", text)
        with self.assertRaisesRegex(commands.CommandError, "needs a backup"):
            commands.create_locked_key(
                "beta", str(self.mount), " ", runner=self.vault
            )
        self.vault.features.remove("locked-write")
        self.assertFalse(commands.can_lock_key_file(runner=self.vault))


@unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
class EncryptTest(LockedCase):
    def encrypt(self, **options):
        self.lines.clear()
        return locked_key.encrypt(
            self.config,
            self.mount,
            **{
                "yes": True,
                "out": self.lines.append,
                "runner": self.vault,
                "restart": self.restart,
                **options,
            },
        )

    def test_the_key_file_moves_and_the_original_stays(self):
        before = self.source.read_text()
        self.assertEqual(self.encrypt(), 0)
        self.assertEqual(self.load().key_file, self.published)
        self.assertEqual(
            self.source.read_text().replace(
                str(self.published), str(self.key)
            ),
            before,
        )
        self.assertEqual(self.key.read_bytes(), KEY)
        self.assertIn(f"still at {self.key}", self.shown())
        self.assertIn(f"enter {self.published} once", self.shown())
        self.assertEqual(self.restarts, ["beta"])
        self.assertEqual(
            self.readable(KEY),
            ["pass.keyx", "run/boundvault/kp-sync-beta/pass.keyx"],
        )

    def test_a_changed_name_is_said_for_ssh_sessions(self):
        self.lock_it()
        self.vault.locks["kp-sync-beta"]["dest"] = "kp-sync-beta/other.key"
        self.assertEqual(self.encrypt(dry_run=True), 0)
        self.assertNotIn("SSH sessions", self.shown())  # disabled
        self.config.sessions["enabled"] = True
        self.assertEqual(self.encrypt(dry_run=True), 0)
        self.assertIn(
            "then called other.key, no longer pass.keyx", self.shown()
        )
        self.lines.clear()
        self.vault.locks["kp-sync-beta"]["dest"] = "kp-sync-beta/pass.keyx"
        self.assertEqual(self.encrypt(dry_run=True), 0)
        self.assertNotIn("SSH sessions", self.shown())

    def test_a_profile_changed_meanwhile_is_not_written(self):
        config = self.config
        other = self.home / "other.keyx"
        other.write_bytes(b"another database's")
        self.use_key(other)
        self.config = config
        with self.assertRaisesRegex(LockedKeyError, "changed meanwhile"):
            self.encrypt()
        self.assertEqual(self.load().key_file, other)
        self.assertFalse(self.locked.exists())

    def test_what_is_compared_is_what_is_edited(self):
        from kp_sync import config_edit

        other = self.home / "other.keyx"
        other.write_bytes(b"another database's")
        config, real = self.config, config_edit.edit_config

        def changed_first(*args, **options):
            self.use_key(other)
            return real(*args, **options)

        with (
            patch.object(config_edit, "edit_config", changed_first),
            self.assertRaisesRegex(ValueError, "changed meanwhile"),
        ):
            locked_key.use(config, self.published, out=self.lines.append)
        self.assertEqual(self.load().key_file, other)

    def test_nothing_happens_before_a_yes(self):
        self.assertEqual(self.encrypt(dry_run=True), 0)
        self.assertEqual(self.encrypt(yes=False, ask=lambda *_: None), 1)
        with self.assertRaisesRegex(LockedKeyError, "give --yes"):
            self.encrypt(yes=False)
        self.assertEqual(self.vault.changes, [])
        self.assertEqual(self.load().key_file, self.key)

    def test_a_failure_leaves_the_profile_on_the_original(self):
        for command in ("add", "write", "check", "start"):
            with self.subTest(command=command):
                self.vault.failing = {command: (1, "failed", f"no {command}")}
                with self.assertRaisesRegex(LockedKeyError, "still uses"):
                    self.encrypt()
                self.assertEqual(self.load().key_file, self.key)
                self.assertFalse(self.locked.exists())
                self.assertEqual(self.vault.locks, {})
        self.assertEqual(self.key.read_bytes(), KEY)

    def test_what_the_profile_needs_is_never_taken_back(self):
        def interrupted(config, *, runner):
            raise KeyboardInterrupt

        with self.assertRaisesRegex(LockedKeyError, "in place"):
            self.encrypt(restart=interrupted)
        self.assertEqual(self.load().key_file, self.published)
        self.assertTrue(self.locked.exists())
        self.assertIn("kp-sync-beta", self.vault.locks)

    def test_an_interrupted_move_is_completed(self):
        self.lock_it()
        written = self.locked.read_bytes()
        self.assertEqual(self.encrypt(), 0)
        self.assertEqual(self.locked.read_bytes(), written)
        self.assertEqual(self.load().key_file, self.published)

    def test_an_encrypted_file_of_another_key_is_refused_and_kept(self):
        self.lock_it()
        other = self.vault.encrypted(RECIPIENT, b"another key")
        self.locked.write_bytes(other)
        with self.assertRaisesRegex(LockedKeyError, "holds another key"):
            self.encrypt()
        self.assertEqual(self.locked.read_bytes(), other)
        self.assertEqual(self.load().key_file, self.key)

    def test_there_must_be_a_key_file_to_move(self):
        self.key.unlink()
        with self.assertRaisesRegex(LockedKeyError, "cannot read"):
            self.encrypt()
        self.use_key(self.published)
        with self.assertRaisesRegex(LockedKeyError, "already"):
            self.encrypt()

    def test_an_old_boundvault_changes_nothing(self):
        self.vault.features.remove("locked-files")
        with self.assertRaisesRegex(LockedKeyError, "locked-files"):
            self.encrypt()
        self.assertEqual(self.vault.changes, [])

    def test_the_command(self):
        errors = io.StringIO()
        with (
            patch.object(locked_key, "encrypt", return_value=0) as run,
            contextlib.redirect_stderr(errors),
        ):
            status = cli.main(
                ["--profile", "beta", "key-file", "encrypt", "/m", "--dry-run"]
            )
        self.assertEqual((status, errors.getvalue()), (0, ""))
        self.assertEqual(run.call_args.args[1], "/m")
        self.assertTrue(run.call_args.kwargs["dry_run"])


@unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
class DriveSetupTest(LockedCase):
    def setUp(self):
        super().setUp()
        self.answers = []
        self.asked = []

    def ask(self, question, count):
        self.asked.append(question)
        return self.answers.pop(0)

    def run_it(self, **options):
        return self.set_up(
            **{"ask": self.ask, "restart": self.restart, **options}
        )

    def test_the_bundle_is_offered_and_added_after_a_yes(self):
        self.lock_it()
        self.use_key(self.published)
        for answer, bundles in ((None, []), (0, ["keepass"])):
            with self.subTest(answer=answer):
                self.vault.listed["key-daily"]["bundles"] = []
                self.vault.sealed["bundles"] = []
                self.answers = [answer]
                self.assertEqual(self.run_it(), 0)
                self.assertEqual(
                    self.asked.pop(), "Add the bundle keepass to the drive?"
                )
                self.assertEqual(self.vault.sealed["bundles"], bundles)
        self.assertEqual(self.run_it(), 0)  # it has it: no question
        self.assertEqual(self.asked, [])

    def test_the_option_adds_it_and_a_preview_says_it(self):
        self.lock_it()
        self.use_key(self.published)
        self.vault.listed["key-daily"]["bundles"] = []
        self.vault.sealed["bundles"] = []
        options = self.options({})
        shown = preview(self.config, self.mount, "key-daily", **options)
        self.assertEqual(shown["boundvault"]["key_bundles"], ["keepass"])
        self.assertIn("--key-file", "\n".join(shown["lines"]))
        shown = preview(
            self.config, self.mount, "key-daily", key_file=True, **options
        )
        self.assertEqual(shown["boundvault"]["key_bundles"], [])
        self.assertEqual(self.vault.changes, [])
        self.assertEqual(self.run_it(ask=None, key_file=True), 0)
        self.assertEqual(self.vault.sealed["bundles"], ["keepass"])

    def test_a_drive_for_other_computers_may_bring_their_key(self):
        self.vault.bundles[1]["hosts"] = ["alpha"]
        self.vault.listed["key-daily"]["bundles"] = []
        self.assertEqual(self.run_it(seal_only=True, key_file=True), 0)
        self.assertEqual(self.vault.sealed["bundles"], ["keepass"])
        self.vault.bundles.append(self.key_bundle("second"))
        self.vault.listed["key-daily"]["bundles"] = []
        with self.assertRaisesRegex(DriveSetupError, "keepass, second"):
            self.run_it(seal_only=True, key_file=True)

    def test_the_profile_s_line_is_written_only_after_a_yes(self):
        self.lock_it()
        before = self.source.read_text()
        self.answers = [None]
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.source.read_text(), before)
        self.answers = [0]
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.load().key_file, self.published)
        self.assertEqual(self.restarts, ["beta"])
        self.assertIn(f"enter {self.published} once", self.shown())
        self.assertEqual(self.key.read_bytes(), KEY)

    def test_another_key_file_is_never_offered(self):
        self.lock_it()
        self.key.write_bytes(b"the key of another database")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.asked, [])
        self.key.unlink()
        self.answers = [None]
        self.assertEqual(self.run_it(), 0)
        self.assertIn("could not be compared", self.shown())

    def test_a_locked_host_key_is_said_not_taken_for_a_drive_without(self):
        self.vault.locked = "key not available"
        self.vault.key_problem = "it is locked: run 'boundvault unlock'"
        said = "opens a key file was not checked"
        self.assertEqual(self.run_it(), 0)
        self.assertNotIn(said, self.shown())  # no key file is kept here
        self.lock_it()
        self.assertEqual(self.run_it(), 0)
        self.assertIn(f"{said}: it is locked: run", self.shown())
        self.vault.key_problem = ""  # an older boundvault's status
        self.assertEqual(self.run_it(), 0)
        self.assertIn(f"{said}: bundle keepass: key not", self.shown())
        self.assertEqual(self.asked, [])

    def test_another_key_file_does_not_hide_a_bundle_not_opened(self):
        self.lock_it()
        self.key.write_bytes(b"the key of another database")
        self.vault.key_problem = "bundle second: damaged"
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.asked, [])
        self.assertIn(
            "opens a key file was not checked: bundle second: damaged",
            self.shown(),
        )

    def test_on_a_computer_that_does_not_seal(self):
        self.lock_it()
        self.use_key(self.published)
        self.vault.can_seal = False
        self.assertEqual(self.run_it(), 0)
        self.assertNotIn("does not open", self.shown())
        self.vault.sealed["bundles"] = []
        self.assertEqual(self.run_it(), 0)
        self.assertIn("does not bring the unlocking key", self.shown())
        with self.assertRaisesRegex(DriveSetupError, "does not seal"):
            self.run_it(key_file=True)

    def test_an_old_boundvault_is_not_asked(self):
        self.vault.features.remove("locked-files")
        self.assertEqual(self.run_it(), 0)
        self.assertEqual(self.asked, [])
        self.assertNotIn("key file", self.shown())
        self.assertFalse(
            [a for a, _ in self.udevmon.calls if a[1:2] == ["locked"]]
        )


class DoctorTest(LockedCase):
    def check(self):
        found = boundvault_checks(
            self.config,
            self.udevmon.actions,
            self.udevmon,
            runtime_dir=str(self.runtime),
            executable=PROGRAM,
        )
        return {c.name: c for c in found}.get("boundvault:key-file")

    def setUp(self):
        super().setUp()
        from kp_sync import boundvault

        self.vault.registered = {
            "kp-sync": boundvault.registration(PROGRAM, ["--profile", "beta"])
        }

    def test_what_publishes_the_key_file(self):
        self.assertIsNone(self.check())  # an ordinary key file
        self.use_key(self.published)
        self.assertTrue(self.check().ok)  # a drive may carry the file
        self.vault.known = True
        self.vault.served = {"running": True, "ready": True, "files": []}
        self.assertFalse(self.check().ok)
        self.assertIn("does not carry it", self.check().message)
        self.vault.served["problem"] = "run 'boundvault unlock'"
        self.assertFalse(self.check().ok)
        self.assertIn("not known: run 'boundvault", self.check().message)
        self.lock_it()
        self.assertTrue(self.check().ok)
        self.assertNotIn("WARNING", self.check().message)
        self.locked.unlink()
        self.assertFalse(self.check().ok)
        self.assertIn("is missing", self.check().message)

    def test_a_drive_that_lacks_the_unlocking_key(self):
        self.use_key(self.published)
        self.lock_it()
        self.vault.listed["key-daily"]["bundles"] = ["cloud"]
        self.assertIn(
            "do not open the key file: key-daily", self.check().message
        )
        self.vault.listed["key-daily"]["actions"] = ["backup"]
        self.assertNotIn("WARNING", self.check().message)


class ExplainTest(LockedCase):
    def setUp(self):
        super().setUp()
        self.lock_it()
        self.vault.known = True
        self.item = {
            "name": "kp-sync-beta",
            "dest": "kp-sync-beta/pass.keyx",
            "state": "unusable",
            "problem": "beta.key.age is damaged",
        }

    def explain(self, *, attached=True):
        drives = [Drive(IDENTITY, self.mount, 0)] if attached else []
        with patch("kp_sync.drives.list_drives", return_value=drives):
            return drive_key.explain(
                self.published, self.runtime, runner=self.vault
            )

    def test_plugging_in_is_advised_only_without_a_drive(self):
        self.assertIn("plug it in", self.explain(attached=False))
        for locked, text in (
            ([self.item], "beta.key.age is damaged (see boundvault status)"),
            ([], "does not bring the key"),
            (None, "see boundvault status"),
        ):
            with self.subTest(locked=locked):
                self.vault.served = (
                    {} if locked is None else {"locked": locked}
                )
                self.assertIn(text, self.explain())
                self.assertNotIn("plug it in", self.explain())
        self.vault.failing = {"status": (1, "failed", "broken")}
        self.assertIn("see boundvault status", self.explain())

    def test_a_drive_that_was_not_opened_is_not_one_without_the_key(self):
        closed = {
            "name": "keepass",
            "state": "unusable",
            "problem": "key not available",
        }
        other = {**closed, "state": "other-computer"}
        for served, key, text in (
            (
                {"signer": "owner", "problem": "run 'boundvault unlock'"},
                "locked",
                "run 'boundvault unlock'",
            ),
            # The user is being asked for the passphrase.
            ({"signer": None}, "locked", "key is locked"),
            ({"signer": None}, "open", "still opening"),
            # An older boundvault has neither "problem" nor "key".
            (
                {"signer": "owner", "bundles": [closed]},
                None,
                "bundle keepass: key not available",
            ),
            ({"signer": "owner"}, "locked", "does not bring the key"),
            (
                {"signer": "owner", "bundles": [other]},
                None,
                "does not bring the key",
            ),
            (
                {"signer": None, "running": False},
                "locked",
                "does not bring the key",
            ),
        ):
            with self.subTest(served=served, key=key):
                self.vault.served = {"locked": [], **served}
                self.vault.key = key
                self.assertIn(text, self.explain())


class SetupTest(LockedCase):
    def set_up_host(self, **options):
        self.lines.clear()
        self.source.unlink(missing_ok=True)
        self.ran = []
        return setup_host(
            "beta",
            **{
                "runtime_hub": True,
                "remote": "Drive:kp",
                "desktop": False,
                "yes": True,
                "out": self.lines.append,
                "run": lambda argv: self.ran.append(argv) or 0,
                "environ": dict(os.environ),
                "tool": Boundvault(self.vault),
                **options,
            },
        )

    def test_a_new_key_file_is_made_before_the_profile(self):
        options = {
            "new_key_file": str(self.mount),
            "key_backup": str(self.backup),
        }
        self.assertEqual(self.set_up_host(dry_run=True, **options), 0)
        self.assertEqual(self.vault.changes, [])
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.set_up_host(**options), 0)
        self.assertTrue(self.backup.exists())
        self.assertEqual(self.load().key_file, self.published)
        self.assertIn("once in the key file field", self.shown())

    def test_a_failure_leaves_no_profile(self):
        self.vault.failing = {"check": (1, "unusable", "no check")}
        with self.assertRaisesRegex(SetupError, "nothing else was changed"):
            self.set_up_host(
                new_key_file=str(self.mount), key_backup=str(self.backup)
            )
        self.assertFalse(self.source.exists() or self.backup.exists())
        self.assertEqual(self.ran, [])

    def test_the_backup_is_asked_for_before_anything(self):
        with self.assertRaisesRegex(SetupError, "--key-backup"):
            self.set_up_host(new_key_file=str(self.mount))
        with self.assertRaisesRegex(SetupError, "excludes"):
            self.set_up_host(new_key_file="/m", no_key_file=True)
        self.assertEqual(self.vault.changes, [])

    def test_it_is_asked_only_where_boundvault_can(self):
        def ask(prompt):
            questions.append(prompt)
            for text, answer in answers.items():
                if text in prompt:
                    return answer
            return ""

        for feature in (True, False):
            questions = []
            answers = {
                "drive mounted": str(self.mount),
                "backup be saved": str(self.backup),
                "Key file, or none": "none",
            }
            if not feature:
                self.vault.locks.clear()
                self.locked.unlink()
                self.backup.unlink()
                self.vault.features.remove("locked-files")
            with self.subTest(feature=feature):
                self.set_up_host(interactive=True, ask=ask)
                expected = self.published if feature else None
                self.assertEqual(self.load().key_file, expected)
                self.assertEqual(len(questions), 2 if feature else 1)
