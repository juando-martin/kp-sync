# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""kp-sync's use of udevmon's command line and ``--json`` output.

``UdevmonTest`` uses the fake command. ``ContractTest`` runs the
installed ``udevmon`` (skipped without it) against a private
configuration and runtime folder, so kp-sync's expectations are
checked against the real program; it never starts a udevmon daemon.
"""

import functools
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from kp_sync import udevmon
from kp_sync.config import load_config
from kp_sync.drive_setup import plan
from tests.udevmon_fake import FakeUdevmon


class UdevmonTest(unittest.TestCase):
    def test_features_are_read_once(self):
        fake = FakeUdevmon()
        tool = udevmon.Udevmon(fake)
        tool.require(*udevmon.SETUP_FEATURES)
        tool.require(*udevmon.DOCTOR_FEATURES)
        self.assertEqual(tool.version, "0.9.0")
        self.assertEqual(fake.udevmon_calls(), [["version", "--json"]])

    def test_old_or_missing_udevmon(self):
        fake = FakeUdevmon()
        fake.json_version = False
        fake.version = "0.7.0"
        with self.assertRaisesRegex(
            udevmon.UdevmonError, r"0\.9\.0 or later is needed \(found 0\.7"
        ):
            udevmon.Udevmon(fake).features()
        fake.installed = False
        with self.assertRaises(udevmon.NotInstalled):
            udevmon.Udevmon(fake).features()

    def test_missing_features_are_named(self):
        fake = FakeUdevmon()
        fake.features = [
            name for name in fake.features if name not in {"apply", "identify"}
        ]
        with self.assertRaisesRegex(
            udevmon.UdevmonError, "lacks feature.*identify, apply"
        ):
            udevmon.Udevmon(fake).require(*udevmon.SETUP_FEATURES)

    def test_apply_sends_the_steps_on_stdin(self):
        fake = FakeUdevmon()
        steps = [["devices", "tag", "key", "keepass"]]
        udevmon.Udevmon(fake).apply(steps)
        argv, kwargs = fake.calls[-1]
        self.assertEqual(argv, ["udevmon", "apply"])
        self.assertEqual(fake.applied, [(steps, False)])
        fake.apply_status = 1
        with self.assertRaisesRegex(udevmon.UdevmonError, "nothing was"):
            udevmon.Udevmon(fake).apply(steps)

    def test_trigger_problems(self):
        self.assertIsNone(udevmon.trigger_problem({"exit_status": 0}))
        for status in (3, 4, 5, 6, 7):
            self.assertEqual(
                udevmon.trigger_problem({"exit_status": status}),
                udevmon.TRIGGER_MESSAGES[status],
            )
        # udevmon's message for 3 and 7 would only repeat kp-sync's.
        self.assertEqual(
            udevmon.trigger_problem({"exit_status": 3, "message": "down"}),
            udevmon.TRIGGER_MESSAGES[3],
        )
        self.assertIn(
            "; udevmon says: device 'x' is not present",
            udevmon.trigger_problem(
                {"exit_status": 6, "message": "device 'x' is not present"}
            ),
        )
        self.assertIn("status 9", udevmon.trigger_problem({"exit_status": 9}))
        text = udevmon.trigger_problem(
            {
                "exit_status": 1,
                "statuses": [
                    {
                        "action": "a",
                        "status": None,
                        "failure": "timed out after 120 s",
                        "output": [""] + [f"l{n}" for n in range(12)],
                    }
                ],
            }
        )
        self.assertIn("'a' timed out after 120 s", text)
        self.assertIn("l2 | l3", text)
        self.assertNotIn("l1 |", text)

    def test_unreadable_json_is_an_error(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "not json", "")

        with self.assertRaisesRegex(udevmon.UdevmonError, "devices list"):
            udevmon.Udevmon(runner).devices()


@unittest.skipUnless(shutil.which("udevmon"), "udevmon is not installed")
class ContractTest(unittest.TestCase):
    """The installed udevmon answers as kp-sync expects."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config_home = self.root / "config"
        self.drop_ins = self.config_home / "udevmon" / "config.d"
        self.drop_ins.mkdir(parents=True)
        # udevmon refuses group- or world-writable configuration.
        for folder in (self.root, self.config_home, self.drop_ins.parent):
            folder.chmod(0o700)
        self.drop_ins.chmod(0o700)
        runtime = self.root / "run"
        runtime.mkdir(mode=0o700)
        env = dict(os.environ)
        env.update(
            XDG_CONFIG_HOME=str(self.config_home),
            XDG_RUNTIME_DIR=str(runtime),
            HOME=str(self.root),
        )
        self.runner = functools.partial(subprocess.run, env=env)
        self.tool = udevmon.Udevmon(self.runner)
        missing = [
            name
            for name in set(
                udevmon.SETUP_FEATURES
                + udevmon.RETIRE_FEATURES
                + udevmon.DOCTOR_FEATURES
            )
            if name not in self.tool.features()
        ]
        if missing:
            self.skipTest(f"installed udevmon lacks {', '.join(missing)}")
        self.program = self.root / "bin" / "kp-sync"
        self.program.parent.mkdir()
        self.program.write_text("#!/bin/sh\n")
        self.program.chmod(0o755)
        self.drop_in = self.drop_ins / "50-kp-sync.toml"
        self.drop_in.write_text(
            "[devices.key-daily]\n"
            'match = { fs_uuid = "AB12-CD34", drive_serial = "S1" }\n'
            "[[actions]]\n"
            'name = "keepass-attach"\ntag = "keepass"\n'
            'on = ["startup", "mounted"]\n'
            'run = ["kp-sync", "--profile", "beta", "drive-sync", "up", '
            '"--mode", "secondary", "--drive-id", '
            '"{drive_serial}:{fs_uuid}", "{mountpoint}"]\n'
        )
        self.drop_in.chmod(0o600)

    def profile(self):
        profiles = self.root / ".config" / "kp-sync"
        profiles.mkdir(parents=True)
        (profiles / "beta.toml").write_text(
            f'hub = "{self.root}/hub/pass.kdbx"\nhub_persistent = true\n'
            "require_encrypted = false\n"
            '[[endpoints]]\nname = "pendrive"\ntype = "file"\n'
            'source = "runtime"\n'
        )
        return load_config(profile="beta", environ={"HOME": str(self.root)})

    def test_listings(self):
        (device,) = self.tool.devices()
        self.assertEqual(device["name"], "key-daily")
        self.assertEqual(device["dropin"], udevmon.DROP_IN)
        self.assertEqual(
            device["match"], {"fs_uuid": "AB12-CD34", "drive_serial": "S1"}
        )
        self.assertEqual(device["status"], "active")
        self.assertEqual(device["tags"], [])
        (action,) = self.tool.actions()
        self.assertEqual(action["dropin"], udevmon.DROP_IN)
        self.assertEqual(action["tags"], ["keepass"])
        self.assertEqual(action["run"][0], "kp-sync")
        # A bare name without script_dir is left to the daemon's PATH.
        self.assertIsNone(action["program"])
        self.assertEqual(action["program_lookup"], "PATH")
        report = self.tool.check()
        self.assertTrue(report["ok"])
        self.assertIsInstance(report["warnings"], list)
        if "check-json-findings" in self.tool.features():
            # udevmon 0.10.0+: the shape doctor relies on.
            for finding in report["findings"]:
                self.assertIn(finding["level"], {"error", "warning", "note"})
                self.assertIsInstance(finding["message"], str)
                for subject in finding["subjects"]:
                    self.assertIn("dropin", subject)

    def test_no_daemon(self):
        status = self.tool.status()
        self.assertFalse(status["running"])
        result = self.tool.trigger("key-daily")
        self.assertEqual(result["exit_status"], 3)
        self.assertEqual(
            udevmon.trigger_problem(result), udevmon.TRIGGER_MESSAGES[3]
        )

    def test_drive_setup_steps_apply_and_then_nothing_is_left(self):
        config = self.profile()
        mount = self.root / "media"
        mount.mkdir()

        def runner(argv, **kwargs):
            # udisks knows no drive here: answer only identify.
            if argv[1:3] == ["devices", "identify"]:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    '{"fs_uuid": "AB12-CD34", "drive_serial": "S1", '
                    '"match": {}}',
                    "",
                )
            return self.runner(argv, **kwargs)

        def planned():
            return plan(
                config,
                mount,
                "key-daily",
                rclone=True,
                runner=runner,
                identify=lambda _: "S1:AB12-CD34",
                executable=str(self.program),
            )

        first = planned()
        # The owner line (udevmon's dropin-owner, optional) comes last.
        owned = "dropin-owner" in self.tool.features()
        self.assertEqual(
            [step[:2] for step in first.steps],
            [
                ["devices", "tag"],
                ["actions", "set"],
                ["actions", "add"],
            ]
            + ([["files", "own"]] if owned else []),
        )
        before = self.drop_in.read_text()
        diff = self.tool.apply(first.steps, dry_run=True)
        self.assertIn(f'+run = ["{self.program}"', diff)
        self.assertEqual(self.drop_in.read_text(), before)
        self.tool.apply(first.steps)
        actions = {a["name"]: a for a in self.tool.actions()}
        for name in ("keepass-attach", "keepass-detach"):
            self.assertEqual(actions[name]["program"], str(self.program))
            self.assertEqual(actions[name]["program_lookup"], "path")
        (device,) = self.tool.devices()
        self.assertEqual(device["tags"], ["keepass", "rclone"])
        self.assertEqual(planned().steps, [])
        self.assertTrue(self.tool.check()["ok"])
        if owned:
            self.assertEqual(
                self.drop_in.read_text().splitlines()[0],
                "# udevmon: managed by kp-sync",
            )
            from kp_sync import udevmon

            self.assertEqual(
                udevmon.dropin_owner(self.tool.check()), "kp-sync"
            )

    def test_retire_preview_and_remove(self):
        before = self.drop_in.read_text()
        diff = self.tool.dry_run("devices", "remove", "key-daily")
        self.assertIn("-[devices.key-daily]", diff)
        self.assertEqual(self.drop_in.read_text(), before)
        result = self.tool.run("devices", "remove", "key-daily")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tool.devices(), [])


if __name__ == "__main__":
    unittest.main()
