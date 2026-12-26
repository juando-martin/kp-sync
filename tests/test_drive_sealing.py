# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for drive-setup through boundvault (all commands are faked)."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync import boundvault, cli
from kp_sync.config import load_config
from kp_sync.drive_setup import DriveSetupError, preview, setup
from kp_sync.services import ServiceError
from tests.udevmon_fake import FakeUdevmon, action

HAVE_TOMLKIT = importlib.util.find_spec("tomlkit") is not None
PROGRAM = "/opt/kp/bin/kp-sync"
IDENTITY = "SERIAL1:UUID-1"


class FakeBoundvault:
    """Answers as boundvault does; keeps the source folder in memory."""

    def __init__(self):
        self.features = [*boundvault.SETUP_FEATURES, "inspect-files"]
        self.this = ()  # this computer's names, if source show tells
        self.locked = ""  # why this computer cannot open the bundles
        self.key_problem = ""  # what inspect says of the host key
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
                "items": [{"type": "file", "dest": "kp-sync/rclone.conf"}],
                "problem": "",
            }
        ]
        self.registered = {}
        self.failing = {}  # first word -> (status, result, error)
        self.known = False
        self.served = {}  # what status says of the known drive
        self.target = True
        self.key = None  # what status says of the host key, if it does
        self.action_error = ""
        self.changes = []  # what really changed something, in order
        self.timeouts = {}
        self.locks = {}  # the registered locked files
        self.typed = []  # seals that may ask on the terminal
        self.typed_status = 0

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
        if words[0] == "seal" and "--json" not in words:
            # The user's terminal: nothing is captured, no time limit.
            assert kwargs == {"check": False}, kwargs
            self.typed.append(words)
            if not self.typed_status:
                [self.sealed] = self.listed.values()
            return subprocess.CompletedProcess(argv, self.typed_status)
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
                    "hosts": [
                        {"name": name, "self": name in self.this}
                        for name in ("alpha", "beta")
                    ],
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
        if words[0] == "locked":
            done = self._locked(argv, words[1:], kwargs.get("input"))
            if not kwargs.get("text"):
                done.stdout = done.stdout.encode()
                done.stderr = done.stderr.encode()
            return done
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
                    "error": self.key_problem,
                    "signer": "owner",
                    "bundles": [
                        {
                            "name": bundle["name"],
                            "state": "unusable" if self.locked else "ok",
                            "problem": self.locked,
                            "files": (
                                []
                                if self.locked
                                else [
                                    i["dest"]
                                    for i in bundle["items"]
                                    if "dest" in i
                                ]
                            ),
                        }
                        for bundle in self.bundles
                        if bundle["name"] in self.sealed["bundles"]
                    ],
                    "actions": [{"name": n} for n in self.sealed["actions"]],
                    "locked": self._opened(),
                },
            )
        if words == ["status", "--json"]:
            drives = [{"id": f"{self.serial}:{self.fs_uuid}", **self.served}]
            drives = drives if self.known else []
            told = {} if self.key is None else {"key": self.key}
            return self._done(
                argv, {"drives": drives, "target": self.target, **told}
            )
        assert words[0] == "start", words
        self.changes.append("start")
        for name in [item["name"] for item in self._opened()]:
            content = self._open(name)
            if content is not None:
                path = self._published(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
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

    # -- locked files, as boundvault's DESIGN section 15 has them ------
    @staticmethod
    def encrypted(recipient, content):
        """Unreadable enough to notice a readable copy."""
        return recipient.encode() + b"\n" + bytes(b ^ 0x55 for b in content)

    def _published(self, name):
        root = Path(os.environ["XDG_RUNTIME_DIR"], "boundvault")
        return root / self.locks[name]["dest"]

    def _brought(self):
        """The unlocking keys that the drive has for this computer."""
        carried = (self.sealed or {}).get("bundles", ())
        return {
            item["name"]: item["recipient"]
            for bundle in self.bundles
            if bundle["name"] in carried and not self.locked
            for item in bundle["items"]
            if item["type"] == "unlock-key"
        }

    def _open(self, name):
        table = self.locks[name]
        try:
            data = Path(table["file"]).read_bytes()
        except OSError:
            return None
        recipient, _, content = data.partition(b"\n")
        if recipient.decode() != self._brought().get(table["key"]):
            return None
        return bytes(b ^ 0x55 for b in content)

    def _opened(self):
        return [
            {
                "name": name,
                "dest": table["dest"],
                "state": "unusable" if self._open(name) is None else "ok",
                "problem": (
                    f"cannot open {table['file']}"
                    if self._open(name) is None
                    else ""
                ),
            }
            for name, table in self.locks.items()
            if table["key"] in self._brought()
        ]

    def _locked(self, argv, words, given):
        def refused(result, error):
            return self._done(argv, {"result": result, "error": error}, 1)

        if words[0] in self.failing:
            status, result, error = self.failing[words[0]]
            return self._done(argv, {"result": result, "error": error}, status)
        if words == ["list", "--json"]:
            entries = [
                {
                    "name": name,
                    **{k: table[k] for k in ("key", "recipient", "file")},
                    "path": str(self._published(name)),
                    "exists": os.path.exists(table["file"]),
                    "previous": False,
                    "problem": "",
                }
                for name, table in self.locks.items()
            ]
            return self._done(argv, entries)
        what, name = words[0], next(
            word
            for word in words[1:]
            if word not in ("--json", "--against", "-")
        )
        if what == "add":
            table = json.loads(given)
            assert set(table) == {"key", "recipient", "file", "dest"}, table
            if self.locks.get(name, table) != table:
                return refused("exists", "registered differently")
            self.locks[name] = table
        elif what == "remove":
            assert words == ["remove", name], words  # it has no --json
            del self.locks[name]
            self.changes.append("locked remove")
            return subprocess.CompletedProcess(argv, 0, "Forgotten.", "")
        elif what == "write":
            assert words == ["write", "--json", name], words
            assert isinstance(given, bytes) and given, given
            file = Path(self.locks[name]["file"])
            if file.exists():
                return refused("exists", f"{file} exists")
            file.parent.mkdir(parents=True, exist_ok=True)
            recipient = self.locks[name]["recipient"]
            file.write_bytes(self.encrypted(recipient, given))
        else:
            assert words[1:5] == ["--against", "-", "--json", name], words
            if self.locks[name]["key"] not in self._brought():
                return refused("key-not-on-drive", "no such key")
            content = self._open(name)
            if content is None:
                return refused("unusable", "cannot be opened")
            if content != given:
                return refused("different", "not the same")
            return self._done(argv, {"result": "ok"})
        self.changes.append(f"locked {what}")
        return self._done(argv, {"result": "ok"})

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
        # seal may wait 10 minutes for each of two passphrases.
        self.assertGreater(self.vault.timeouts["seal"], 2 * 600)
        # The time to type the host key's passphrase comes on top.
        self.assertGreater(self.vault.timeouts["start"], 180 + 600)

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

    def test_a_drive_that_needs_a_seal_after_all_is_not_served(self):
        self.set_up()
        self.vault.changes.clear()
        real = boundvault.Boundvault.source_apply

        def changed_meanwhile(tool, steps, *, dry_run):
            self.vault.unsure = not dry_run
            return real(tool, steps, dry_run=dry_run)

        with (
            patch.object(
                boundvault.Boundvault, "source_apply", changed_meanwhile
            ),
            self.assertRaisesRegex(DriveSetupError, "sealed after all"),
        ):
            self.set_up()
        self.assertEqual(self.vault.changes, ["apply"])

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

    def test_without_a_window_the_passphrase_is_typed(self):
        missing = "the program that asks for it is missing"
        self.vault.failing["seal"] = (9, "no-passphrase", missing)
        self.assertEqual(self.set_up(ask=lambda *_: None), 0)
        self.assertEqual(self.vault.typed, [["seal", str(self.mount)]])
        self.assertEqual(self.vault.sealed["actions"], ["kp-sync"])
        self.assertIn("start", self.vault.changes)

    def test_a_passphrase_not_typed_either_is_a_failed_seal(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "missing")
        self.vault.typed_status = 9
        with self.assertRaisesRegex(DriveSetupError, "status 9.*not sealed"):
            self.set_up(ask=lambda *_: None)
        self.assertNotIn("start", self.vault.changes)

    def test_nobody_at_a_terminal_is_told_where_to_type_it(self):
        self.vault.failing["seal"] = (9, "no-passphrase", "missing")
        with self.assertRaises(DriveSetupError) as caught:
            self.set_up()
        self.assertIn(
            f"in a terminal, run there boundvault seal {self.mount}",
            str(caught.exception),
        )
        self.assertEqual(self.vault.typed, [])

    def test_only_a_missing_passphrase_is_asked_for_again(self):
        self.vault.failing["seal"] = (1, "refused", "read-only drive")
        with self.assertRaisesRegex(DriveSetupError, "read-only drive"):
            self.set_up(ask=lambda *_: None)
        self.assertEqual(self.vault.typed, [])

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
        self.refused("runs something else", config=self.profile("c"))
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


class ActionNameTest(SealingCase):
    """Several profiles of one computer, each by its own name."""

    def setUp(self):
        super().setUp()
        home = patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)
        self.main = boundvault.registration(PROGRAM, ["--profile", "gamma"])
        self.mine = boundvault.registration(PROGRAM, ["--profile", "beta"])

    def write(self, name, **places):
        """A profile file with other places on the drive."""
        config = self.profile(name)
        text = Path(config.source).read_text()
        for key, value in places.items():
            text += f"[{key}]\n{value}\n"
        Path(config.source).write_text(text)
        return load_config(
            profile=name,
            environ={"HOME": str(self.home), "XDG_RUNTIME_DIR": "/run/x"},
        )

    def test_the_chosen_name_is_used_everywhere(self):
        self.vault.registered = {"kp-sync": self.main}
        self.assertEqual(self.set_up(action="kp-test"), 0)
        self.assertEqual(self.vault.sealed["actions"], ["kp-test"])
        self.assertEqual(
            self.vault.registered, {"kp-sync": self.main, "kp-test": self.mine}
        )
        self.assertIn("action kp-test: ", self.shown())
        self.assertNotIn("action kp-sync", self.shown())
        # From now on it is found by what it runs.
        self.vault.changes.clear()
        self.assertEqual(self.set_up(), 0)
        self.assertEqual(self.vault.sealed["actions"], ["kp-test"])
        self.assertNotIn("register", self.vault.changes)
        shown = preview(self.config, self.mount, "x", **self.options({}))
        self.assertEqual(shown["boundvault"]["action"], "kp-test")

    def test_a_name_that_is_taken_is_refused(self):
        for run in (self.main["arrived"], ["/usr/bin/backup", "{mountpoint}"]):
            for name in (None, "kp-sync"):
                with self.subTest(run=run, name=name):
                    self.vault.registered = {"kp-sync": {"arrived": run}}
                    text = self.refused("runs something else", action=name)
                    self.assertIn("--action NAME", text)
        self.refused("cannot use the action name", action="Not good")

    def test_a_second_name_for_the_profile_is_refused(self):
        self.vault.registered = {"kp-test": self.mine}
        text = self.refused("has the action kp-test", action="other")
        self.assertIn("boundvault action remove kp-test", text)
        self.assertEqual(self.set_up(action="kp-test"), 0)
        self.vault.changes.clear()
        self.vault.registered = {"one": self.mine, "two": self.mine}
        for name in (None, "one", "kp-sync"):
            self.refused("keep one: run .*remove one or .*two", action=name)

    def test_another_name_is_added_to_a_sealed_drive(self):
        self.vault.listed = {
            "key-daily": {"actions": ["backup"], "bundles": ["cloud"]}
        }
        self.vault.sealed = self.vault.listed["key-daily"]
        self.set_up(action="kp-test")
        self.assertEqual(self.vault.sealed["actions"], ["backup", "kp-test"])
        self.assertIn(
            "after sealing: action backup; action kp-test; bundle",
            self.shown(),
        )

    def test_seal_only_puts_any_name_on_the_drive(self):
        # Also one that means something else, or nothing, here.
        self.vault.registered = {"kp-sync": self.main, "kp-test": self.mine}
        before = dict(self.vault.registered)
        for name, sealed in (("kp-sync", "kp-sync"), (None, "kp-test")):
            with self.subTest(name=name):
                self.vault.listed, self.vault.sealed = {}, None
                self.assertEqual(self.set_up(action=name, seal_only=True), 0)
                self.assertEqual(self.vault.sealed["actions"], [sealed])
                self.assertEqual(self.vault.registered, before)

    def test_elsewhere_the_drive_must_have_the_name(self):
        self.vault.can_seal = False
        self.vault.sealed = {"actions": ["kp-sync"], "bundles": []}
        text = self.refused(
            "without the action kp-test .it names: kp-sync", action="kp-test"
        )
        self.assertIn("--seal-only --action kp-test MOUNTPOINT", text)
        self.vault.sealed["actions"].append("kp-test")
        self.assertEqual(self.set_up(action="kp-test"), 0)
        self.assertEqual(self.vault.registered, {"kp-test": self.mine})

    def test_only_with_boundvault(self):
        self.legacy()
        self.refused("--action is for boundvault", action="kp-test")

    def test_two_profiles_share_a_drive_but_no_files(self):
        self.vault.registered = {"kp-sync": self.main}
        self.vault.listed = {
            "key-daily": {"actions": ["kp-sync"], "bundles": []}
        }
        self.vault.sealed = self.vault.listed["key-daily"]
        own = {"drives": 'directory = "test"'}
        for places, problem in (
            ({}, "the database and the history folder at the same"),
            (own, "uses the history folder at the same"),
            ({"baseline": 'dir = "test-history"'}, "uses the database at"),
        ):
            with self.subTest(places=places):
                self.write("gamma", **places)
                self.refused(problem, action="kp-test")
        self.write("gamma", **own, baseline='dir = "test-history"')
        self.assertEqual(self.set_up(action="kp-test"), 0)
        self.assertIn(
            "also runs the action kp-sync here (profile gamma)", self.shown()
        )
        self.assertNotIn("both start and quit", self.shown())
        self.assertEqual(self.vault.sealed["actions"], ["kp-sync", "kp-test"])

    def test_two_profiles_that_both_start_applications_are_told(self):
        self.vault.registered = {"kp-sync": self.main}
        self.vault.can_seal = False
        self.vault.sealed = {"actions": ["kp-sync", "kp-test"], "bundles": []}
        main = 'mode = "main"\n'
        self.write(
            "gamma", drives=main + 'directory = "g"', baseline='dir = "h"'
        )
        config = self.write("beta", drives=main)
        self.assertEqual(self.set_up(config=config, action="kp-test"), 0)
        self.assertIn("both start and quit", self.shown())

    def test_a_profile_that_cannot_be_read_is_told(self):
        self.vault.registered = {
            "kp-sync": self.main,
            "backup": {"arrived": ["/usr/bin/backup"]},
        }
        self.vault.listed = {
            "key-daily": {"actions": ["kp-sync", "backup"], "bundles": []}
        }
        self.assertEqual(self.set_up(action="kp-test"), 0)
        self.assertIn("kp-sync here, whose profile cannot", self.shown())
        self.assertNotIn("action backup here", self.shown())

    def test_two_active_ways_name_the_real_action(self):
        self.vault.registered = {"kp-test": self.mine}
        self.legacy()
        self.refused("boundvault action remove kp-test")


@unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
class RcloneOfferTest(SealingCase):
    """``drive-setup`` offers the drive's rclone configuration."""

    def setUp(self):
        super().setUp()
        home = patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)
        self.asked = []
        self.restarts = []
        self.answer = 0
        self.outcome = ("restarted", [])
        self.path = (
            f"{os.environ['XDG_RUNTIME_DIR']}/boundvault/kp-sync/rclone.conf"
        )
        self.line = f'rclone_config = "{self.path}"'
        self.vault.listed = {
            "key-daily": {"actions": ["kp-sync"], "bundles": ["cloud"]}
        }
        self.vault.sealed = self.vault.listed["key-daily"]

    @property
    def file(self):
        return Path(self.config.source)

    def ask(self, question, count):
        # The drive is not served yet: that starts the daemon.
        self.assertNotIn("start", self.vault.changes)
        self.asked.append(count)
        return self.answer

    def restart(self, config, *, runner):
        self.assertNotIn("start", self.vault.changes)
        self.assertIn(self.line, self.file.read_text())
        self.restarts.append(config.profile)
        return self.outcome

    def offered(self, **options):
        """Run it; whether the profile now has the line."""
        options = {"ask": self.ask, "restart": self.restart, **options}
        self.assertEqual(self.set_up(**options), 0)
        return self.line in self.file.read_text()

    def edit(self, old, new):
        text = self.file.read_text()
        self.assertIn(old, text)
        self.file.write_text(text.replace(old, new))
        self.config = load_config(
            profile="beta",
            environ={"HOME": str(self.home), "XDG_RUNTIME_DIR": "/run/x"},
        )

    def test_a_yes_writes_the_line_and_makes_it_effective(self):
        for can_seal in (True, False):
            with self.subTest(can_seal=can_seal):
                self.config = self.profile("beta")
                self.vault.can_seal = can_seal
                self.vault.changes.clear()
                self.asked.clear()
                self.restarts.clear()
                before = self.file.read_text()
                self.assertTrue(self.offered())
                self.assertEqual(self.asked, [1])
                self.assertEqual(self.restarts, ["beta"])
                self.assertIn("start", self.vault.changes)
                self.assertIn(self.line, self.shown())
                self.assertIn("restarted and uses it", self.shown())
                # Nothing else changed, and it is the cloud's line.
                text = self.file.read_text()
                self.assertEqual(text.replace(self.line + "\n", ""), before)
                self.edit("", "")
                found = {
                    e.name: e.rclone_config for e in self.config.endpoints
                }
                self.assertEqual(
                    found, {"cloud": Path(self.path), "pendrive": None}
                )
                self.assertTrue(self.offered())  # not asked again
                self.assertEqual(self.asked, [1])

    def test_a_no_is_respected(self):
        self.answer = None
        self.assertFalse(self.offered())
        self.assertEqual((self.asked, self.restarts), ([1], []))
        self.assertIn("start", self.vault.changes)

    def test_with_nobody_to_ask_the_line_is_shown(self):
        self.assertFalse(self.offered(ask=None))
        self.assertEqual(self.restarts, [])
        self.assertIn(self.line, self.shown())
        self.assertIn("start", self.vault.changes)

    def test_a_busy_daemon_is_said_plainly(self):
        self.outcome = ("not now", ["in use: app:keepassxc"])
        self.assertTrue(self.offered())
        self.assertIn("Not finished", self.shown())
        self.assertIn("app:keepassxc", self.shown())
        self.assertIn(
            "kp-sync --profile beta service restart daemon", self.shown()
        )

    def test_a_failed_restart_does_not_stop_the_setup(self):
        def broken(config, *, runner):
            raise ServiceError("no systemd")

        self.assertTrue(self.offered(restart=broken))
        self.assertIn("no systemd", self.shown())
        self.assertIn("service restart daemon", self.shown())
        self.assertIn("start", self.vault.changes)

    def test_another_configuration_is_replaced_only_after_a_yes(self):
        self.edit('remote = "gd"', 'remote = "gd"\nrclone_config = "/my/own"')
        self.answer = None
        self.assertFalse(self.offered())
        self.assertIn("(now /my/own)", self.shown())
        self.answer = 0
        self.vault.changes.clear()
        self.assertTrue(self.offered())
        self.assertNotIn("/my/own", self.file.read_text())

    def test_several_are_never_guessed(self):
        self.edit(
            '[[endpoints]]\nname = "pendrive"',
            '[[endpoints]]\nname = "second"\ntype = "rclone"\n'
            'remote = "other"\n[[endpoints]]\nname = "pendrive"',
        )
        self.vault.bundles[0]["items"].append(
            {"type": "file", "dest": "other/rclone.conf"}
        )
        self.answer = 2  # second, with the first of the two files
        self.assertTrue(self.offered())
        self.assertEqual(self.asked, [4])
        self.assertIn(f"endpoint second: {self.line} [3]", self.shown())
        self.edit("", "")
        found = {e.name: e.rclone_config for e in self.config.endpoints}
        self.assertIsNone(found["cloud"])
        self.assertEqual(found["second"], Path(self.path))

    def test_no_offer_where_there_is_nothing_to_decide(self):
        self.vault.bundles[0]["items"] = [{"type": "file", "dest": "netrc"}]
        self.assertFalse(self.offered())
        self.vault.bundles[0]["items"][0]["dest"] = "kp-sync/rclone.conf"
        self.vault.changes.clear()
        self.edit('remote = "gd"', 'remote = "gd"\nenabled = false')
        self.assertFalse(self.offered())
        self.assertEqual(self.asked, [])
        self.assertNotIn("rclone_config", self.shown())

    def test_seal_only_leaves_the_profile_alone(self):
        self.assertFalse(self.offered(seal_only=True))
        self.assertFalse(self.offered(seal_only=True, dry_run=True))
        self.assertEqual(self.asked, [])
        self.assertNotIn("rclone_config", self.shown())

    def test_a_boundvault_that_cannot_tell_is_said(self):
        self.vault.features.remove("inspect-files")
        for dry_run in (True, False):
            self.assertFalse(self.offered(dry_run=dry_run))
            self.assertIn("cannot tell which files", self.shown())
        self.assertEqual(self.asked, [])
        self.assertIn("start", self.vault.changes)

    def test_a_bundle_that_cannot_be_opened_now_proves_nothing(self):
        self.vault.locked = "key not available"
        for dry_run in (True, False):
            self.assertFalse(self.offered(dry_run=dry_run))
            self.assertIn("not checked: bundle cloud: key", self.shown())
        self.vault.key_problem = "it is locked: run 'boundvault unlock'"
        self.assertFalse(self.offered())
        self.assertIn("not checked: it is locked: run", self.shown())
        self.assertEqual(self.asked, [])

    def test_a_profile_that_cannot_be_written_is_no_failure(self):
        with patch.dict(sys.modules, {"tomlkit": None}):
            self.assertFalse(self.offered())
        self.assertIn("add the line by hand", self.shown())
        self.assertEqual(self.restarts, [])
        self.assertIn("start", self.vault.changes)

    def test_a_dry_run_only_shows_the_line(self):
        def check(*expected):
            self.assertFalse(self.offered(dry_run=True))
            shown = preview(
                self.config, self.mount, "key-daily", **self.options({})
            )
            for text in expected:
                self.assertIn(text, self.shown())
                self.assertIn(text, "\n".join(shown["lines"]))
            return self.shown()

        check(self.line)
        self.vault.can_seal = False
        check(self.line)
        self.vault.can_seal = self.vault.unsure = True
        check(self.line, "if this computer may read it")
        self.vault.this = ("beta",)
        self.assertNotIn("may read it", check(self.line, "Once sealed"))
        self.vault.bundles[0]["hosts"] = ["alpha"]
        self.assertNotIn("rclone_config", check())
        self.assertEqual((self.asked, self.restarts), ([], []))
        self.assertEqual(self.vault.changes, [])

    def test_the_question_on_the_terminal(self):
        for typed, count, answer in (
            ("y", 1, 0),
            ("", 1, None),
            ("1", 1, None),
            ("2", 3, 1),
            ("0", 3, None),
            ("4", 3, None),
            ("y", 3, None),
            ("", 3, None),
        ):
            with patch("builtins.input", return_value=typed):
                self.assertEqual(cli._ask_which("Which?", count), answer)
        with patch("builtins.input", side_effect=EOFError):
            self.assertIsNone(cli._ask_which("Which?", 1))
