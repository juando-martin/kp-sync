# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""doctor's checks of key drives that go through boundvault (faked)."""

import dataclasses
from pathlib import Path

from kp_sync import boundvault
from kp_sync.integration import _retired_drives, boundvault_checks
from kp_sync.state import HistoryState
from tests.test_drive_sealing import IDENTITY, PROGRAM, SealingCase


class DoctorTest(SealingCase):
    def setUp(self):
        super().setUp()
        self.vault.can_seal = False
        self.vault.registered = {
            "kp-sync": boundvault.registration(PROGRAM, ["--profile", "beta"])
        }

    def checks(self, config=None, retired=()):
        found = boundvault_checks(
            config or self.config,
            self.udevmon.actions,
            self.udevmon,
            retired=frozenset(retired),
            runtime_dir="/run/user/1",
            executable=PROGRAM,
        )
        self.assertEqual(self.vault.changes, [])
        # Only reading: no seal, no service, nothing registered.
        for argv, _ in self.udevmon.calls:
            self.assertIn(
                argv[:3],
                [
                    ["boundvault", "action", "list"],
                    ["boundvault", "version", "--json"],
                    ["boundvault", "status", "--json"],
                    ["boundvault", "source", "show"],
                ],
            )
        return {check.name: check for check in found}

    def failed(self):
        """The names of the failed checks and their messages."""
        found = [check for check in self.checks().values() if not check.ok]
        return [check.name for check in found], " ".join(
            check.message for check in found
        )

    def test_a_complete_installation_passes(self):
        self.assertEqual(self.failed(), ([], ""))
        self.assertEqual(len(self.checks()), 3)

    def test_without_boundvault_nothing_is_wrong(self):
        self.udevmon.boundvault = None
        self.assertEqual(self.checks(), {})

    def test_a_profile_on_udevmon_is_not_asked_for_more(self):
        self.vault.registered = {}
        self.legacy()
        self.vault.features = []
        self.vault.target = False
        self.vault.can_seal = True
        self.assertEqual(self.failed(), ([], ""))
        found = self.checks()
        self.assertEqual(list(found), ["boundvault"])
        self.assertIn("WARNING", found["boundvault"].message)

    def test_both_ways_at_once_fail(self):
        self.legacy()
        names, text = self.failed()
        self.assertEqual(names, ["boundvault:one-way"])
        self.assertIn("keepass-up", text)
        self.udevmon.actions.pop()
        self.legacy(enabled=False)
        self.assertEqual(self.failed()[0], [])

    def test_what_is_registered_must_be_this_kp_sync(self):
        action = self.vault.registered["kp-sync"]
        action["arrived"][0] = "/old/kp-sync"
        self.assertIn("/old/kp-sync, not this", self.failed()[1])
        action["arrived"][0] = PROGRAM
        action["withdrawing"].remove("{reason}")
        self.assertIn("not what this kp-sync registers", self.failed()[1])
        action["problem"] = "it is no list"
        self.assertIn("it is no list", self.failed()[1])

    def test_a_registration_that_boundvault_refuses_is_replaced(self):
        wanted = boundvault.registration(PROGRAM, [])
        self.assertIsNone(boundvault.update(wanted, wanted))
        spoiled = {**wanted, "problem": "bad"}
        self.assertEqual(boundvault.update(spoiled, wanted), wanted)

    def test_udevmon_must_call_boundvault(self):
        self.udevmon.actions[0]["enabled"] = False
        self.assertEqual(self.failed()[0], ["boundvault:udevmon"])
        self.udevmon.actions[0]["enabled"] = True
        self.vault.target = False
        self.assertIn("at shutdown", self.failed()[1])
        self.vault.target = True
        self.udevmon.actions = []  # also without udevmon
        self.assertIn("does not call", self.failed()[1])

    def test_actions_that_cannot_be_listed_are_not_known(self):
        self.udevmon.actions = None
        self.assertEqual(self.failed(), ([], ""))
        found = self.checks()
        for name in ("boundvault:one-way", "boundvault:udevmon"):
            self.assertRegex(found[name].message, "^WARNING: .*not known")
        # What is known is still said.
        self.vault.target = False
        self.assertIn("at shutdown", self.failed()[1])

    def test_an_old_or_broken_boundvault_fails(self):
        self.vault.features.remove("source-show")
        self.assertIn("source-show", self.failed()[1])
        self.vault.failing["action"] = (1, "failed", "it is broken")
        self.assertIn("it is broken", self.failed()[1])

    def test_credentials_from_elsewhere_are_a_warning(self):
        def configured(path):
            endpoints = [
                (
                    dataclasses.replace(e, rclone_config=Path(path))
                    if e.type == "rclone"
                    else e
                )
                for e in self.config.endpoints
            ]
            config = dataclasses.replace(self.config, endpoints=endpoints)
            return self.checks(config)

        published = "/run/user/1/boundvault/rclone.conf"
        self.assertNotIn("boundvault:cloud", configured(published))
        found = configured("/run/user/1/rclone/rclone.conf")
        self.assertTrue(found["boundvault:cloud"].ok)
        self.assertIn("WARNING", found["boundvault:cloud"].message)

    def test_the_action_is_found_by_what_it_runs(self):
        mine = self.vault.registered.pop("kp-sync")
        other = boundvault.registration(PROGRAM, ["--profile", "gamma"])
        self.vault.registered = {"kp-sync": other, "kp-test": mine}
        self.assertEqual(self.failed(), ([], ""))
        self.assertIn("(action kp-test)", self.checks()["boundvault"].message)
        mine["arrived"][0] = "/old/kp-sync"
        self.assertIn("kp-test: it runs /old", self.failed()[1])
        del self.vault.registered["kp-test"]
        self.assertIn("does not run", self.checks()["boundvault"].message)

    def test_two_actions_for_one_profile_are_a_warning(self):
        mine = self.vault.registered["kp-sync"]
        self.vault.registered["kp-test"] = mine
        self.assertEqual(self.failed(), ([], ""))
        text = self.checks()["boundvault"].message
        self.assertRegex(text, "WARNING.*kp-sync, kp-test all run")

    def test_another_profile_s_name_is_not_this_one_s_to_retire(self):
        self.vault.can_seal = True
        carried = {"actions": ["kp-sync"], "bundles": []}
        self.vault.listed = {"key-daily": carried}
        self.vault.sealed = carried
        mine = self.vault.registered["kp-sync"]
        other = boundvault.registration(PROGRAM, ["--profile", "gamma"])
        for registered in (
            {"kp-sync": other, "kp-test": mine},
            {"kp-sync": other},
        ):
            self.vault.registered = registered
            found = self.checks(retired=[IDENTITY])["boundvault:sealing"]
            self.assertNotIn("drive-retire", found.message)

    def rclone_warnings(self, path, files, **served):
        """What doctor says with ``files`` served to this profile."""
        self.vault.known = True
        self.vault.served = {
            "running": True,
            "ready": True,
            "files": files,
            **served,
        }
        endpoints = tuple(
            (
                dataclasses.replace(e, rclone_config=path and Path(path))
                if e.type == "rclone"
                else e
            )
            for e in self.config.endpoints
        )
        found = self.checks(
            dataclasses.replace(self.config, endpoints=endpoints)
        )
        self.assertTrue(all(check.ok for check in found.values()))
        return [
            name
            for name in ("boundvault:rclone", "boundvault:cloud")
            if name in found and "WARNING" in found[name].message
        ]

    def test_drive_and_profile_should_agree_on_the_rclone_config(self):
        folder = "/run/user/1/boundvault"
        ours = "kp-sync/rclone.conf"
        unused, missing = ["boundvault:rclone"], ["boundvault:cloud"]
        for path, files, warned in (
            (f"{folder}/{ours}", [ours], []),
            (f"{folder}/rclone.conf", ["rclone.conf"], []),  # as before
            (f"{folder}/cloud.conf", ["cloud.conf"], []),
            (None, [ours], unused),
            ("/home/me/rclone.conf", [ours], unused),
            (f"{folder}/rclone.conf", [ours], unused),
            (f"{folder}/{ours}", ["other"], missing),
            (f"{folder}/{ours}", [], missing),
            (None, ["other"], []),
        ):
            with self.subTest(path=path, files=files):
                self.assertEqual(self.rclone_warnings(path, files), warned)

    def test_a_drive_not_yet_or_no_longer_served_proves_nothing(self):
        path = "/run/user/1/boundvault/kp-sync/rclone.conf"
        self.assertEqual(self.rclone_warnings(path, [], ready=False), [])
        for file in ([], ["rclone.conf"]):
            self.assertEqual(
                self.rclone_warnings(path, file, running=False), []
            )

    def test_a_locked_host_key_is_the_reason_given(self):
        path = "/run/user/1/boundvault/kp-sync/rclone.conf"
        problem = "run 'boundvault unlock'"
        warned = self.rclone_warnings(path, [], problem=problem)
        self.assertEqual(warned, ["boundvault:cloud"])
        config = dataclasses.replace(
            self.config,
            endpoints=tuple(
                (
                    dataclasses.replace(e, rclone_config=Path(path))
                    if e.type == "rclone"
                    else e
                )
                for e in self.config.endpoints
            ),
        )
        text = self.checks(config)["boundvault:cloud"].message
        self.assertTrue(text.endswith(f"does not publish: {problem}"), text)

    def test_a_retired_drive_that_still_names_the_action_is_told(self):
        self.vault.can_seal = True
        for listed, sealed, told in (
            (["kp-sync"], ["kp-sync"], True),  # retired on another computer
            ([], ["kp-sync"], True),  # not plugged in since
            (["kp-sync"], None, True),  # what it has is not known
            ([], [], False),
        ):
            with self.subTest(listed=listed, sealed=sealed):
                self.vault.listed = {
                    "key-daily": {"actions": listed, "bundles": []}
                }
                self.vault.sealed = sealed and {
                    "actions": sealed,
                    "bundles": [],
                }
                found = self.checks(retired=[IDENTITY])["boundvault:sealing"]
                self.assertEqual("drive-retire" in found.message, told)
                self.assertEqual("WARNING" in found.message, told)
                found = self.checks()["boundvault:sealing"]
                self.assertNotIn("drive-retire", found.message)

    def test_retired_drives_come_from_the_cached_history(self):
        directory = self.home / "run"
        self.assertEqual(_retired_drives(directory), frozenset())
        state = HistoryState()
        state.mark_drive(f"drive:{IDENTITY}", "decommissioned", "alpha")
        directory.mkdir(exist_ok=True)
        state.save(directory / "state.json")
        self.assertEqual(_retired_drives(directory), {IDENTITY})

    def test_drives_to_seal_again_are_told_on_the_sealing_computer(self):
        self.vault.can_seal = True
        self.vault.listed = {"key-daily": {"actions": [], "bundles": []}}
        for registered in (self.vault.registered, {}):
            self.vault.registered = registered
            for needed, text in (
                (True, "WARNING: to be sealed again: key-daily (bundle cloud"),
                (None, "not known whether"),
                (False, "every drive is sealed"),
            ):
                with self.subTest(needed=needed, registered=bool(registered)):
                    self.vault.seal_needed = needed
                    check = self.checks()["boundvault:sealing"]
                    self.assertTrue(check.ok)
                    self.assertIn(text, check.message)
