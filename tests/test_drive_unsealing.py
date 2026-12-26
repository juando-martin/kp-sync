# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for drive-retire where boundvault is installed (faked)."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from kp_sync import boundvault, cli, drive_unsealing
from kp_sync.drive_retire import DriveRetireError, retire, retire_preview
from kp_sync.drives import register_drive
from kp_sync.engine import SyncError
from tests.test_drive_sealing import IDENTITY, PROGRAM, SealingCase
from tests.udevmon_fake import device


class FakeEngine:
    """The history part, noting what happens in order."""

    def __init__(self, directory, events):
        self.run_directory = directory
        self.events = events
        self.blockers = []
        self.refuses = None

    def report(self):
        return {
            "identity": f"drive:{IDENTITY}",
            "record": None,
            "marker": None,
            "first_drive_marker": False,
            "blockers": list(self.blockers),
            "shared_stores": {},
        }

    def drive_decommission_preview(self, identity, *, detaching=False):
        attached = (
            self.run_directory / "drives" / f"{identity}.json"
        ).exists()
        report = self.report()
        if attached and not detaching:
            report["blockers"].append("the drive is attached")
        return report

    def decommission_drive(self, identity, *, name, last_history_drive):
        if self.refuses:
            raise self.refuses
        self.events.append("marker")
        return self.report() | {"changed": True, "publication_error": None}


class RetireTest(SealingCase):
    def setUp(self):
        super().setUp()
        self.vault.listed = {
            "key-daily": {"actions": ["kp-sync"], "bundles": ["cloud"]}
        }
        self.vault.sealed = json.loads(
            json.dumps(self.vault.listed["key-daily"])
        )
        self.vault.known = True
        self.events = self.vault.changes
        self.run_directory = self.home / "run" / "kp-sync-beta"
        self.engine = FakeEngine(self.run_directory, self.events)
        self.mounted = self.mount
        self.enterContext(
            patch.object(
                drive_unsealing,
                "mountpoint_of",
                side_effect=lambda *args: self.mounted,
            )
        )
        self.daemon_fails = {}

    def attach(self, mode="secondary"):
        self.run_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        register_drive(self.run_directory, self.mount, IDENTITY, mode=mode)

    def daemon(self, what, drive):
        self.assertEqual(drive.identity, IDENTITY)
        self.events.append(what)
        if what in self.daemon_fails:
            raise self.daemon_fails[what]
        if what == "detach":
            path = self.run_directory / "drives" / f"{IDENTITY}.json"
            path.unlink()
        else:
            self.attach(drive.mode)

    def retire(self, drive="key-daily", confirm=IDENTITY, **options):
        self.lines.clear()
        return retire(
            self.config,
            self.engine,
            drive,
            confirm=confirm,
            daemon=self.daemon,
            runner=self.udevmon,
            out=self.lines.append,
            **options,
        )

    def test_detached_marked_and_then_sealed_without_the_action(self):
        self.attach()
        self.assertEqual(self.retire(), 0)
        self.assertEqual(
            self.events, ["detach", "marker", "apply", "seal", "start"]
        )
        # The bundle stays, nobody was asked, and it says so.
        self.assertEqual(
            self.vault.sealed, {"actions": [], "bundles": ["cloud"]}
        )
        self.assertIn(
            "bundle cloud (readable on alpha, beta) stays on the drive",
            self.shown(),
        )
        self.assertIn("revoke the rclone token", self.shown())
        # It stays listed, or it could not be sealed again.
        self.assertIn("key-daily", self.vault.listed)

    def test_only_this_profile_s_name_is_taken_off(self):
        mine = boundvault.registration(PROGRAM, ["--profile", "beta"])
        other = boundvault.registration(PROGRAM, ["--profile", "gamma"])
        both = ["kp-sync", "kp-test"]
        for registered, action, left in (
            ({"kp-sync": other, "kp-test": mine}, None, ["kp-sync"]),
            ({"kp-test": other, "kp-sync": mine}, None, ["kp-test"]),
            ({}, None, ["kp-test"]),  # the usual name
            ({}, "kp-test", ["kp-sync"]),
            ({"kp-sync": other}, None, both),  # not known: none
        ):
            with self.subTest(registered=list(registered), action=action):
                self.vault.registered = registered
                for carried in ("listed", "sealed"):
                    state = {"actions": list(both), "bundles": []}
                    setattr(
                        self.vault,
                        carried,
                        state if carried == "sealed" else {"key-daily": state},
                    )
                self.assertEqual(self.retire(confirm=None, action=action), 0)
                shown = self.shown()
                self.assertIn("still names the action", shown)
                self.assertEqual(
                    "add --action NAME" in shown, left == both, shown
                )
                self.assertEqual(self.retire(action=action), 0)
                self.assertEqual(self.vault.sealed["actions"], left)

    def test_an_action_of_another_profile_cannot_be_named(self):
        self.vault.registered = {
            "kp-sync": boundvault.registration(PROGRAM, ["--profile", "g"])
        }
        with self.assertRaisesRegex(ValueError, "not this profile's action"):
            self.retire(action="kp-sync")
        self.assertEqual(self.events, [])

    def test_the_repeated_command_names_the_action_again(self):
        self.vault.registered = {}
        self.mounted = None
        self.retire(confirm=None, action="kp-test")
        again = f"--confirm {IDENTITY} --action kp-test"
        self.assertEqual(self.shown().count(again), 2)

    def test_each_bundle_is_asked_for_before_anything_changes(self):
        self.vault.bundles.append(
            {"name": "other", "hosts": ["beta"], "items": [], "problem": ""}
        )
        self.vault.listed["key-daily"]["bundles"].append("other")
        self.attach()
        asked = []

        def ask(bundle):
            asked.append((bundle["name"], bundle["hosts"]))
            self.assertEqual(self.events, [])
            return bundle["name"] == "cloud"

        self.retire(ask=ask)
        self.assertEqual(
            asked, [("cloud", ["alpha", "beta"]), ("other", ["beta"])]
        )
        self.assertEqual(self.vault.sealed["bundles"], ["other"])

    def test_the_options_answer_instead(self):
        self.retire(keep_bundles=("cloud",), ask=self.fail)
        self.assertEqual(self.vault.sealed["bundles"], ["cloud"])
        self.assertNotIn("taken off", self.shown())
        self.retire(drop_bundles=("cloud",), ask=self.fail)
        self.assertIn("taken off the drive: cloud", self.shown())
        self.assertEqual(self.vault.sealed["bundles"], [])
        self.retire(ask=self.fail)  # none is left to ask about

    def test_a_bundle_no_longer_listed_is_said_before_it_goes(self):
        self.vault.listed["key-daily"]["bundles"] = []
        self.retire(confirm=None)
        self.assertIn("bundle cloud is still on it", self.shown())

    def test_a_wrong_bundle_is_refused_before_anything_changes(self):
        for options in (
            {"drop_bundles": ("nope",)},
            {"drop_bundles": ("cloud",), "keep_bundles": ("cloud",)},
        ):
            with self.subTest(options), self.assertRaises(ValueError):
                self.retire(**options)
        self.assertEqual(self.events, [])

    def test_another_blocker_is_seen_before_the_detach(self):
        self.attach()
        self.engine.blockers = ["it is the last key drive"]
        with self.assertRaisesRegex(DriveRetireError, "last key drive"):
            self.retire()
        self.assertEqual(self.events, [])

    def test_a_refused_marker_attaches_the_drive_again(self):
        self.attach("main")
        self.engine.refuses = SyncError("attached again meanwhile")
        with self.assertRaisesRegex(SyncError, "meanwhile"):
            self.retire()
        self.assertEqual(self.events, ["detach", "attach"])
        self.assertIn("attached again", self.shown())
        self.daemon_fails["attach"] = RuntimeError("no daemon")
        self.events.clear()
        with self.assertRaises(SyncError):
            self.retire()
        self.assertIn(f"kp-sync attach {self.mount}", self.shown())
        self.assertIn("misses every change", self.shown())

    def test_a_drive_that_stays_attached_is_not_retired(self):
        self.attach()
        self.daemon_fails["detach"] = RuntimeError("daemon gone")
        with self.assertRaisesRegex(DriveRetireError, "nothing was changed"):
            self.retire()
        self.assertEqual(self.events, ["detach"])

    def test_a_failed_seal_leaves_it_retired_and_can_be_finished(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "no passphrase")
        with self.assertRaisesRegex(
            DriveRetireError,
            "no passphrase; to type it .*; to seal it, plug it in and "
            "run kp-sync "
            f"drive-retire key-daily --confirm {IDENTITY}.*committed",
        ):
            self.retire()
        self.assertEqual(self.events, ["marker", "apply"])
        self.assertIn("still carries its credentials", self.shown())
        self.vault.failing.clear()
        self.assertEqual(self.retire(), 0)
        self.assertEqual(self.vault.sealed["actions"], [])

    def test_without_a_window_the_passphrase_is_typed(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "missing")
        self.assertEqual(self.retire(ask=lambda _: False), 0)
        self.assertEqual(self.vault.typed, [["seal", str(self.mount)]])
        self.assertEqual(self.vault.sealed["actions"], [])

    def test_the_same_command_finishes_a_failed_seal(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "no passphrase")
        with self.assertRaises(DriveRetireError):
            self.retire(drop_bundles=("cloud",))
        self.vault.failing.clear()
        # The source has it no more, the drive still does.
        self.assertEqual(self.retire(drop_bundles=("cloud",)), 0)
        self.assertEqual(self.vault.sealed, {"actions": [], "bundles": []})

    def test_a_drive_that_is_not_plugged_in(self):
        self.mounted = None
        self.assertEqual(self.retire(), 0)
        self.assertEqual(self.events, ["marker", "apply"])
        self.assertEqual(self.vault.listed["key-daily"]["actions"], [])
        for text in (
            "not plugged in",
            "still carries its credentials",
            "revoke its rclone token",
            f"drive-retire key-daily --confirm {IDENTITY}",
        ):
            self.assertIn(text, self.shown())

    def test_a_computer_that_does_not_seal_only_marks(self):
        self.vault.can_seal = False
        self.vault.listed.clear()
        self.vault.registered = {"kp-sync": {"arrived": self.selection("up")}}
        self.assertEqual(self.retire(IDENTITY), 0)
        self.assertEqual(self.events, ["marker"])
        self.assertIn("run drive-retire on the one that does", self.shown())

    def test_boundvault_s_trouble_never_stops_the_marker(self):
        for word in ("action", "version", "source"):
            with self.subTest(word):
                self.events.clear()
                self.vault.failing = {word: (1, "failed", "it is broken")}
                self.assertEqual(self.retire(IDENTITY), 0)
                self.assertEqual(self.events, ["marker"])
                self.assertIn("it is broken", self.shown())

    def test_udevmon_s_device_and_the_source_are_both_handled(self):
        self.legacy()
        self.udevmon.devices = [device("key-u", "SERIAL1", "UUID-1")]
        self.assertEqual(self.retire("key-u"), 0)
        self.assertEqual(
            self.udevmon.edits(), [["devices", "remove", "key-u"]]
        )
        self.assertEqual(self.vault.sealed["actions"], [])
        # A failure of the one does not keep the other from being done.
        self.vault.listed["key-daily"]["actions"] = ["kp-sync"]
        self.udevmon.edit_status = 1
        with self.assertRaisesRegex(DriveRetireError, "udevmon devices"):
            self.retire("key-u")
        self.assertEqual(self.vault.listed["key-daily"]["actions"], [])

    def test_the_preview_changes_nothing(self):
        self.attach()
        self.assertEqual(self.retire(confirm=None, ask=self.fail), 0)
        self.assertIn("--drop-bundle cloud", self.shown())
        data = retire_preview(
            self.config, self.engine, "key-daily", runner=self.udevmon
        )
        self.assertEqual(data["blockers"], [])
        self.assertEqual(
            data["boundvault"]["bundles"],
            [{"name": "cloud", "hosts": ["alpha", "beta"]}],
        )
        self.assertTrue(data["boundvault"]["plugged_in"])
        json.dumps(data)
        self.assertEqual(self.events, [])

    def test_without_boundvault_an_attached_drive_still_blocks(self):
        self.udevmon.boundvault = None
        self.attach()
        self.assertEqual(self.retire(IDENTITY, confirm=None), 1)
        self.assertIn("Blocked: the drive is attached", self.shown())
        self.retire(IDENTITY)
        self.assertNotIn("detach", self.events)

    def test_the_command_asks_the_daemon(self):
        sent = []

        class Client:
            def __init__(self, config):
                pass

            def request(self, command, **fields):
                sent.append((command, fields))

        drive = SimpleNamespace(
            identity=IDENTITY, mountpoint=self.mount, mode="main"
        )
        with patch("kp_sync.daemon.client.Client", Client):
            cli._move_drive(self.config, "detach", drive)
            cli._move_drive(self.config, "attach", drive)
            drive.mode = "secondary"
            cli._move_drive(self.config, "attach", drive)
        there = {
            "wait": True,
            "drive_id": IDENTITY,
            "mountpoint": str(self.mount),
        }
        self.assertEqual(
            sent,
            [
                ("detach", {"wait": True, "drive_id": IDENTITY}),
                ("up", {**there, "reason": "recovered"}),
                ("attach", there),
            ],
        )

    def test_only_yes_takes_a_bundle_off(self):
        bundle = {"name": "cloud", "hosts": ["alpha"]}
        for answer, drop in (("y", True), ("YES", True), ("", False)):
            with patch("builtins.input", return_value=answer) as asked:
                self.assertEqual(cli._ask_bundle(bundle), drop)
            self.assertIn("readable on alpha", asked.call_args[0][0])
        with patch("builtins.input", side_effect=EOFError):
            self.assertFalse(cli._ask_bundle(bundle))


class MountTest(SealingCase):
    def test_an_attached_or_a_removable_drive_is_found(self):
        run = self.home / "run" / "kp-sync-beta"
        run.mkdir(parents=True, mode=0o700)

        def runner(argv, **kwargs):
            tree = {
                "blockdevices": [
                    {
                        "type": "disk",
                        "rm": False,
                        "serial": "SERIAL1",
                        "children": [
                            {
                                "uuid": "UUID-1",
                                "mountpoints": [str(self.mount)],
                            }
                        ],
                    }
                ]
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(tree), "")

        def found():
            return drive_unsealing.mountpoint_of(IDENTITY, run, runner)

        self.assertIsNone(found())  # not removable, not attached
        register_drive(run, self.mount, IDENTITY)
        self.assertEqual(found(), self.mount.resolve())
        self.assertIsNone(
            drive_unsealing.mountpoint_of("OTHER:UUID-1", run, runner)
        )
