# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for drive-setup through boundvault (all commands are faked)."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from kp_sync import boundvault
from kp_sync.config import load_config
from kp_sync.drive_setup import DriveSetupError, preview, setup
from tests.udevmon_fake import FakeUdevmon, action

PROGRAM = "/opt/kp/bin/kp-sync"
IDENTITY = "SERIAL1:UUID-1"


class FakeBoundvault:
    """Answers as boundvault does; keeps the source folder in memory."""

    def __init__(self):
        self.features = list(boundvault.SETUP_FEATURES)
        self.can_seal = True
        self.serial, self.fs_uuid = "SERIAL1", "UUID-1"
        self.listed = {}  # name -> {"actions", "bundles"}: the plan
        self.sealed = None  # what the drive itself has
        self.seal_needed = False  # what source show says
        self.unsure = False  # whether the contents changed: not known
        self.bundles = [
            {
                "name": "cloud",
                "hosts": ["alpha", "beta"],
                "items": [{"type": "file", "env": "RCLONE_CONFIG"}],
                "problem": "",
            }
        ]
        self.registered = {}
        self.failing = {}  # first word -> (status, result, error)
        self.known = False
        self.target = True
        self.action_error = ""
        self.changes = []  # what really changed something, in order
        self.timeouts = {}

    def _done(self, argv, data, status=0):
        return subprocess.CompletedProcess(argv, status, json.dumps(data), "")

    def _state(self, carried):
        return carried and {
            "actions": list(carried["actions"]),
            "bundles": [
                {"name": b["name"], "hosts": b["hosts"], "other_keys": 0}
                for b in self.bundles
                if b["name"] in carried["bundles"]
            ],
        }

    def __call__(self, argv, **kwargs):
        words = argv[1:]
        self.timeouts[words[0]] = kwargs["timeout"]
        if words[0] in self.failing and "--dry-run" not in words:
            status, result, error = self.failing[words[0]]
            return self._done(argv, {"result": result, "error": error}, status)
        if words == ["version", "--json"]:
            return self._done(argv, {"features": self.features})
        if words == ["action", "list", "--json"]:
            return self._done(
                argv,
                [
                    {"name": name, "problem": "", **data}
                    for name, data in self.registered.items()
                ],
            )
        if words[:2] == ["action", "add"]:
            self.registered[words[2]] = json.loads(kwargs["input"])
            self.changes.append("register")
            return subprocess.CompletedProcess(argv, 0, "registered\n", "")
        if words[:2] == ["source", "show"]:
            return self._done(
                argv,
                {
                    "result": "ok",
                    "can_seal": self.can_seal,
                    "bundles": self.bundles,
                    "drives": [
                        {
                            "name": name,
                            "serial": self.serial,
                            "fs_uuid": self.fs_uuid,
                            "now": self._state(self.sealed),
                            "after": self._state(carried),
                            "problem": "",
                            "seal_needed": self.seal_needed,
                            "reasons": ["bundle cloud changed"],
                        }
                        for name, carried in self.listed.items()
                    ],
                    "drive": {
                        "serial": self.serial,
                        "fs_uuid": self.fs_uuid,
                        "name": next(iter(self.listed), None),
                    },
                },
            )
        if words[:2] == ["source", "apply"]:
            return self._apply(argv, json.loads(kwargs["input"]))
        if words[0] == "seal":
            [self.sealed] = self.listed.values()
            self.changes.append("seal")
            return self._done(argv, {"result": "ok"})
        if words[0] == "inspect":
            return self._done(
                argv,
                {
                    "result": "ok",
                    "signer": "owner",
                    "actions": [{"name": n} for n in self.sealed["actions"]],
                },
            )
        if words == ["status", "--json"]:
            drives = [{"id": f"{self.serial}:{self.fs_uuid}"}]
            drives = drives if self.known else []
            return self._done(argv, {"drives": drives, "target": self.target})
        assert words[0] == "start", words
        self.changes.append("start")
        names = self.sealed["actions"]
        return self._done(
            argv,
            {
                "result": "action-failed" if self.action_error else "ok",
                "target": True,
                "bundles": [],
                "actions": [
                    {
                        "name": name,
                        "registered": name in self.registered,
                        "error": self.action_error,
                    }
                    for name in names
                ],
            },
            1 if self.action_error else 0,
        )

    def _apply(self, argv, steps):
        listed = json.loads(json.dumps(self.listed))
        changes = []
        for step in steps:
            name, changed = step["name"], []
            if step["do"] == "drive-add":
                if name not in listed:
                    listed[name] = {"actions": [], "bundles": []}
                    changed.append("list it")
            else:
                for what in ("actions", "bundles"):
                    for new in step.get(f"add_{what}", ()):
                        if new not in listed[name][what]:
                            listed[name][what].append(new)
                            changed.append(f"add {what[:-1]} {new}")
                    for old in step.get(f"remove_{what}", ()):
                        if old in listed[name][what]:
                            listed[name][what].remove(old)
                            changed.append(f"remove {what[:-1]} {old}")
            text = ", ".join(changed) or "nothing to change"
            changes.append(
                {
                    "do": step["do"],
                    "name": name,
                    "changed": bool(changed),
                    "text": f"drive {name}: {text}",
                }
            )
        after = listed[steps[0]["name"]]
        needed = (
            True if after != self.sealed else None if self.unsure else False
        )
        if "--dry-run" not in argv:
            self.listed = listed
            self.changes.append("apply")
        return self._done(
            argv,
            {
                "result": "ok",
                "changes": changes,
                "drives": [
                    {
                        "name": steps[0]["name"],
                        "now": self._state(self.sealed),
                        "after": self._state(after),
                        "seal_needed": needed,
                        "reasons": ["not sealed yet"] if needed else [],
                    }
                ],
            },
        )


class SealingCase(unittest.TestCase):
    """A profile, a mounted drive, and both fakes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.mount = self.home / "KEY"
        self.mount.mkdir()
        self.udevmon = FakeUdevmon()
        self.udevmon.actions = [
            action("boundvault", ["/opt/bin/boundvault", "{mountpoint}"])
        ]
        self.vault = self.udevmon.boundvault = FakeBoundvault()
        self.config = self.profile("beta")
        self.lines = []
        self.identity = IDENTITY

    def profile(self, name):
        folder = self.home / ".config" / "kp-sync"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.toml").write_text(
            f'hub = "{self.home}/hub/pass.kdbx"\nhub_persistent = true\n'
            "require_encrypted = false\n"
            '[[endpoints]]\nname = "cloud"\ntype = "rclone"\nremote = "gd"\n'
            '[[endpoints]]\nname = "pendrive"\ntype = "file"\n'
            'source = "runtime"\n'
        )
        environ = {
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
        }
        return load_config(profile=name, environ=environ)

    def options(self, options):
        return {
            "runner": self.udevmon,
            "identify": lambda mount: self.identity,
            "executable": PROGRAM,
            **options,
        }

    def set_up(self, name="key-daily", config=None, **options):
        self.lines.clear()
        return setup(
            config or self.config,
            self.mount,
            name,
            out=self.lines.append,
            **self.options(options),
        )

    def shown(self):
        return "\n".join(self.lines)

    def refused(self, text, **options):
        """Refused with ``text`` before anything changed."""
        with self.assertRaisesRegex(DriveSetupError, text) as caught:
            self.set_up(**options)
        self.assertEqual(self.vault.changes, [])
        self.assertEqual(self.udevmon.edits(), [])
        return str(caught.exception)

    def ran(self):
        """The commands of kp-sync itself that setup ran."""
        return [argv for argv, _ in self.udevmon.calls if argv[0] == PROGRAM]

    def selection(self, event):
        return [PROGRAM, "--profile", "beta", "drive-sync", event]

    def legacy(self, **changes):
        run = self.selection("up") + ["--drive-id", "x", "{mountpoint}"]
        self.udevmon.actions.append({**action("keepass-up", run), **changes})


class SealingTest(SealingCase):
    # -- the computer that seals ---------------------------------------
    def test_a_new_drive_is_registered_listed_sealed_and_served(self):
        self.vault.enrolled = []

        def enrol(identity):
            self.vault.changes.append("enrol")
            return {"changed": identity == IDENTITY}

        self.assertEqual(self.set_up(rclone=True, enrol=enrol), 0)
        self.assertEqual(
            self.vault.changes,
            ["enrol", "register", "apply", "seal", "start"],
        )
        self.assertEqual(
            self.vault.sealed, {"actions": ["kp-sync"], "bundles": ["cloud"]}
        )
        self.assertEqual(
            self.vault.registered,
            {
                "kp-sync": {
                    "arrived": self.selection("up")
                    + ["--drive-id", "{drive_id}", "--reason", "{reason}"]
                    + ["{mountpoint}"],
                    "withdrawing": self.selection("down")
                    + ["--drive-id", "{drive_id}", "--reason", "{reason}"],
                    "timeout": 120,
                }
            },
        )
        self.assertIn("readable on alpha, beta", self.shown())
        self.assertIn("enrolled again", self.shown())
        # Only boundvault acts on the drive: nothing of udevmon's.
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual(self.ran(), [])
        # seal may wait 10 minutes for the passphrase.
        self.assertGreater(self.vault.timeouts["seal"], 600)
        self.assertGreater(self.vault.timeouts["start"], 180)

    def test_a_dry_run_and_a_preview_change_nothing(self):
        self.assertEqual(self.set_up(dry_run=True, enrol=self.fail), 0)
        self.assertIn("nothing was changed", self.shown())
        shown = preview(
            self.config, self.mount, "key-daily", **self.options({})
        )
        self.assertEqual(self.vault.changes, [])
        self.assertEqual(self.udevmon.edits(), [])
        self.assertTrue(shown["boundvault"]["seal"])
        self.assertTrue(shown["boundvault"]["register"])
        self.assertIsNone(shown["udevmon"])
        json.dumps(shown)

    def test_a_sealed_drive_is_not_sealed_again(self):
        self.set_up()
        self.vault.changes.clear()
        self.set_up()
        self.assertEqual(self.vault.changes, ["apply", "start"])
        self.assertIn("need not be sealed", self.shown())

    def test_not_known_is_not_up_to_date(self):
        self.set_up()
        self.vault.changes.clear()
        self.vault.unsure = True
        self.set_up()
        self.assertIn("seal", self.vault.changes)
        self.assertIn("cannot tell", self.shown())

    def test_a_listed_drive_keeps_its_name(self):
        self.vault.listed = {"old-name": {"actions": [], "bundles": []}}
        self.set_up("Not A Name")
        self.assertEqual(list(self.vault.listed), ["old-name"])
        self.assertIn("already listed as 'old-name'", self.shown())

    def test_a_name_is_refused_never_rewritten(self):
        for name in ("Key", "-a", "a-", "a_b", "a" * 33, "", "a\n"):
            with self.subTest(name):
                self.refused("cannot use the name", name=name)

    def test_only_existing_bundles_are_named(self):
        self.refused("no bundle other", bundles=("other",))
        self.vault.bundles.append({**self.vault.bundles[0], "name": "two"})
        self.refused("several .*cloud, two.*--bundle", rclone=True)
        self.set_up(rclone=True, bundles=("two",))
        self.assertEqual(self.vault.sealed["bundles"], ["two"])

    def test_without_an_rclone_bundle_rclone_is_refused(self):
        self.vault.bundles.clear()
        self.refused("no boundvault bundle holds an rclone", rclone=True)

    def test_another_drive_at_the_mount_point_is_refused(self):
        self.vault.fs_uuid = "UUID-2"
        self.refused("SERIAL1:UUID-2")

    def test_a_failed_seal_says_what_is_done_and_can_be_repeated(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "no passphrase")
        with self.assertRaisesRegex(
            DriveSetupError, "no passphrase.*not sealed with it.*again"
        ):
            self.set_up()
        self.assertNotIn("start", self.vault.changes)
        self.vault.failing.clear()
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(self.vault.sealed["actions"], ["kp-sync"])

    def test_a_failed_action_is_reported(self):
        self.vault.action_error = "exit status 1"
        with self.assertRaisesRegex(DriveSetupError, "not attached: exit"):
            self.set_up()

    def test_a_drive_already_served_is_attached_here(self):
        # boundvault repeats nothing, or says "resealed", which never
        # starts a daemon; an old error in its report is not the news.
        self.vault.known = True
        self.vault.action_error = "an old error"
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(
            self.ran(),
            [
                self.selection("up")
                + ["--drive-id", IDENTITY, "--reason", "mounted"]
                + [str(self.mount.resolve())]
            ],
        )

    def test_boundvault_is_given_and_compared_with_the_raw_serial(self):
        self.vault.known = True
        self.vault.serial = "A B:1"
        self.identity = "A B%3A1:UUID-1"
        self.assertEqual(self.set_up(), 0)
        [command] = self.ran()
        self.assertIn("A B:1:UUID-1", command)

    def test_a_drive_without_a_serial_is_refused(self):
        self.vault.serial = ""
        self.refused("no serial")

    # -- a computer that does not seal ---------------------------------
    def test_a_drive_sealed_elsewhere_is_registered_and_served(self):
        self.vault.can_seal = False
        self.vault.sealed = {"actions": ["kp-sync"], "bundles": []}
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(self.vault.changes, ["register", "start"])

    def test_elsewhere_an_unsuitable_drive_is_refused(self):
        self.vault.can_seal = False
        self.vault.sealed = {"actions": ["other"], "bundles": []}
        self.refused("without the action.*computer that seals")
        self.refused(
            "cannot choose what one carries.*computer that seals.*--udevmon",
            rclone=True,
        )
        self.vault.failing["inspect"] = (3, "not-sealed", "not sealed")
        self.refused("not sealed.*computer that seals.*--udevmon")

    # -- the registration ----------------------------------------------
    def test_another_profile_s_registration_is_left_alone(self):
        self.set_up()
        self.vault.changes.clear()
        before = json.dumps(self.vault.registered)
        self.refused("belongs to another profile", config=self.profile("c"))
        self.assertEqual(json.dumps(self.vault.registered), before)

    def test_an_outdated_registration_is_replaced(self):
        self.set_up()
        self.vault.registered["kp-sync"]["arrived"][0] = "/old/kp-sync"
        self.vault.changes.clear()
        self.set_up()
        self.assertIn("register", self.vault.changes)
        self.assertEqual(
            self.vault.registered["kp-sync"]["arrived"][0], PROGRAM
        )

    def test_the_program_s_path_must_be_known(self):
        self.refused("path is unknown", executable="kp-sync")

    def test_an_old_boundvault_is_refused_by_feature(self):
        self.vault.features.remove("seal-json")
        self.refused("lacks feature.*seal-json")

    # -- which way -----------------------------------------------------
    def test_a_profile_on_udevmon_s_actions_stays_there(self):
        self.legacy()
        self.udevmon.identity[str(self.mount.resolve())] = tuple(
            IDENTITY.split(":")
        )
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(self.vault.changes, [])
        self.assertTrue(self.udevmon.applied)
        self.assertIn("still uses udevmon", self.shown())
        self.refused_bundle()

    def test_seal_only_prepares_a_drive_for_other_computers(self):
        # The computer that seals moves last: it still uses udevmon.
        self.legacy()
        before = json.dumps(self.udevmon.actions)
        self.set_up(dry_run=True, seal_only=True, rclone=True)
        self.assertEqual(self.vault.changes, [])
        self.assertIn("readable on alpha, beta", self.shown())
        self.assertNotIn("enrols", self.shown())
        status = self.set_up(seal_only=True, rclone=True, enrol=self.fail)
        self.assertEqual(status, 0)
        self.assertEqual(self.vault.changes, ["apply", "seal"])
        self.assertEqual(
            self.vault.sealed, {"actions": ["kp-sync"], "bundles": ["cloud"]}
        )
        # Nothing of this computer's own way changed or ran.
        self.assertEqual(self.vault.registered, {})
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual(self.udevmon.applied, [])
        self.assertEqual(json.dumps(self.udevmon.actions), before)
        self.assertEqual(self.ran(), [])
        # Then the other computer takes the drive as it is.
        self.udevmon.actions.pop()
        self.vault.can_seal = False
        self.vault.changes.clear()
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(self.vault.changes, ["register", "start"])

    def test_seal_only_leaves_an_existing_registration_alone(self):
        self.vault.registered = {"kp-sync": {"arrived": ["/other"]}}
        self.assertEqual(self.set_up(seal_only=True), 0)
        self.assertEqual(
            self.vault.registered, {"kp-sync": {"arrived": ["/other"]}}
        )

    def test_seal_only_needs_a_computer_that_seals(self):
        self.vault.can_seal = False
        self.refused("does not seal drives", seal_only=True)
        self.refused("exclude", seal_only=True, force_udevmon=True)
        self.udevmon.boundvault = None
        self.refused("--seal-only: .*not installed", seal_only=True)

    def test_the_messages_name_the_command_that_prepares_a_drive(self):
        command = "kp-sync drive-setup --seal-only MOUNTPOINT NAME"
        self.vault.can_seal = False
        self.vault.sealed = {"actions": [], "bundles": []}
        self.assertIn(command, self.refused("without the action"))
        self.legacy()
        self.udevmon.identity[str(self.mount.resolve())] = tuple(
            IDENTITY.split(":")
        )
        self.set_up()
        self.assertIn(command, self.shown())

    def refused_bundle(self):
        with self.assertRaisesRegex(DriveSetupError, "--bundle is for"):
            self.set_up(bundles=("cloud",))

    def test_disabled_udevmon_actions_do_not_count(self):
        self.legacy(enabled=False)
        self.assertEqual(self.set_up(), 0)
        self.assertIn("seal", self.vault.changes)

    def test_both_ways_at_once_are_refused(self):
        self.set_up()
        self.vault.changes.clear()
        self.refused("first run boundvault action remove", force_udevmon=True)
        self.legacy()
        self.refused("twice")

    def test_udevmon_can_be_chosen_and_serves_without_boundvault(self):
        self.udevmon.identity[str(self.mount.resolve())] = tuple(
            IDENTITY.split(":")
        )
        self.assertEqual(self.set_up(force_udevmon=True), 0)
        self.assertEqual(self.vault.changes, [])
        self.udevmon.boundvault = None
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(len(self.udevmon.applied), 2)

    def test_a_broken_boundvault_is_not_a_missing_one(self):
        self.vault.failing["action"] = (1, "failed", "bad configuration")
        self.refused("bad configuration.*--udevmon")

    def test_a_missing_udevmon_action_is_a_warning(self):
        self.udevmon.actions.clear()
        self.assertEqual(self.set_up(), 0)
        self.assertIn("boundvault udevmon install", self.shown())
