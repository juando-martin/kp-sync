# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for kp-sync drive-setup (udevmon and lsblk are faked)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.config import load_config
import json

from kp_sync.drive_setup import DriveSetupError, preview, setup
from tests.udevmon_fake import FakeUdevmon, action, device

PROGRAM = "/opt/kp/bin/kp-sync"


def drive_sync(profile, event, mode, program="kp-sync"):
    return [program, "--profile", profile, "drive-sync", event, "--mode", mode]


class DriveSetupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.environ = {
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
        }
        self.mount = self.home / "media" / "KEY"
        self.mount.mkdir(parents=True)
        self.udevmon = FakeUdevmon()
        self.udevmon.identity[str(self.mount.resolve())] = (
            "SERIAL1",
            "UUID-1",
        )
        self.lsblk = "SERIAL1:UUID-1"

    def config(
        self, *, persistent=True, pendrive=True, name="beta", mode=None
    ):
        profiles = self.home / ".config" / "kp-sync"
        profiles.mkdir(parents=True, exist_ok=True)
        text = (
            f'hub = "{self.home}/hub/pass.kdbx"\n'
            f"hub_persistent = {'true' if persistent else 'false'}\n"
            "require_encrypted = false\n"
            '[[endpoints]]\nname = "cloud"\ntype = "rclone"\nremote = "gd"\n'
        )
        if pendrive:
            text += (
                '[[endpoints]]\nname = "pendrive"\ntype = "file"\n'
                'source = "runtime"\n'
            )
        text += '[drives]\ndirectory = "kp"\n'
        if mode:
            text += f'mode = "{mode}"\n'
        (profiles / f"{name}.toml").write_text(text)
        return load_config(profile=name, environ=self.environ)

    def test_the_profile_s_mode_wins_over_the_hub_s_kind(self):
        for persistent, mode in ((True, "main"), (False, "secondary")):
            with self.subTest(mode):
                self.udevmon.applied.clear()
                status, _ = self.run_setup(
                    self.config(persistent=persistent, mode=mode)
                )
                self.assertEqual(status, 0)
                runs = [step for step in self.steps() if "--mode" in step]
                self.assertEqual(
                    {step[step.index("--mode") + 1] for step in runs}, {mode}
                )

    def run_setup(self, config, name="key-daily", **kwargs):
        lines = []
        status = setup(
            config,
            self.mount,
            name,
            runner=self.udevmon,
            identify=lambda mount: self.lsblk,
            out=lines.append,
            executable=PROGRAM,
            **kwargs,
        )
        return status, lines

    def steps(self):
        """The steps of the one real (not dry-run) apply."""
        real = [steps for steps, dry in self.udevmon.applied if not dry]
        self.assertLessEqual(len(real), 1)
        return real[0] if real else []

    def test_new_drive_on_a_persistent_hub_is_one_apply_then_trigger(self):
        status, lines = self.run_setup(self.config())
        self.assertEqual(status, 0)
        steps = self.steps()
        self.assertEqual(
            steps[0],
            [
                "devices",
                "add",
                "key-daily",
                "--from-mountpoint",
                str(self.mount.resolve()),
                "--tag",
                "keepass",
                "--file",
                "50-kp-sync",
            ],
        )
        attach, detach = steps[1], steps[2]
        self.assertEqual(attach[:3], ["actions", "add", "startup,mounted"])
        self.assertIn("keepass-attach", attach)
        self.assertIn("--notify-on-failure", attach)
        self.assertEqual(
            attach[attach.index("--") + 1 :],
            drive_sync("beta", "up", "secondary", PROGRAM)
            + ["--drive-id", "{drive_serial}:{fs_uuid}", "{mountpoint}"],
        )
        self.assertIn("keepass-detach", detach)
        self.assertEqual(detach[2], "unmounted")
        self.assertEqual(detach[detach.index("--") + 1], PROGRAM)
        self.assertEqual(len(steps), 3)
        # The device changes only through apply, then one trigger.
        self.assertEqual(
            self.udevmon.edits(),
            [["apply"], ["trigger", "key-daily", "--wait", "--json"]],
        )
        self.assertTrue(
            any("writes the current database" in line for line in lines)
        )

    def test_dry_run_shows_udevmons_diff_and_changes_nothing(self):
        status, lines = self.run_setup(self.config(), dry_run=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual([dry for _, dry in self.udevmon.applied], [True])
        self.assertTrue(any("+++ b" in line for line in lines))
        self.assertIn("Dry run: nothing was changed.", lines)

    def test_the_json_preview_is_the_dry_run_as_data(self):
        config = self.config()
        _, lines = self.run_setup(config, dry_run=True)
        data = preview(
            config,
            self.mount,
            "key-daily",
            runner=self.udevmon,
            identify=lambda mount: self.lsblk,
            executable=PROGRAM,
        )
        self.assertEqual(json.loads(json.dumps(data)), data)
        self.assertEqual(data["device"], "key-daily")
        self.assertEqual(data["identity"], "SERIAL1:UUID-1")
        self.assertFalse(data["rclone"])
        self.assertEqual(data["lines"], lines[: len(data["lines"])])
        self.assertEqual(data["steps"][0][:3], ["devices", "add", "key-daily"])
        self.assertEqual(len(data["steps"]), 3)
        self.assertIn("+++ b", data["udevmon"])
        # Both previews applied only as dry runs; nothing was edited.
        self.assertEqual(
            [dry for _, dry in self.udevmon.applied], [True, True]
        )
        self.assertEqual(self.udevmon.edits(), [])

    def test_known_drive_with_actions_is_only_triggered(self):
        (self.mount / "kp").mkdir()
        (self.mount / "kp" / "pass.kdbx").write_bytes(b"existing")
        self.udevmon.devices = [device("old-key", "SERIAL1", "UUID-1")]
        self.udevmon.actions = [
            action(
                "keepass-attach",
                drive_sync("beta", "up", "secondary", PROGRAM),
            ),
            action(
                "keepass-detach",
                drive_sync("beta", "down", "secondary", PROGRAM),
                on=("unmounted",),
            ),
        ]
        status, lines = self.run_setup(self.config(persistent=False))
        self.assertEqual(
            self.udevmon.edits(),
            [["trigger", "old-key", "--wait", "--json"]],
        )
        self.assertIn("udevmon: nothing to change.", lines)
        self.assertFalse(any("not this kp-sync" in x for x in lines))
        # Its secondary actions attach only, whatever the hub's default.
        self.assertFalse(any("starts the application" in x for x in lines))
        self.assertTrue(any("never overwritten" in line for line in lines))

    def test_the_drop_in_is_marked_as_kp_syncs_when_udevmon_can(self):
        # udevmon's request (2026-12-11): feature dropin-owner.
        self.udevmon.devices = [device("old-key", "SERIAL1", "UUID-1")]
        self.udevmon.actions = [
            action(
                "keepass-attach",
                drive_sync("beta", "up", "secondary", PROGRAM),
            ),
            action(
                "keepass-detach",
                drive_sync("beta", "down", "secondary", PROGRAM),
                on=("unmounted",),
            ),
        ]
        config = self.config(persistent=False)
        self.run_setup(config)
        self.assertEqual(self.steps(), [], "an older udevmon: no step")
        self.udevmon.features.append("dropin-owner")
        self.udevmon.applied.clear()
        status, lines = self.run_setup(config)
        self.assertEqual(
            self.steps(), [["files", "own", "50-kp-sync", "kp-sync"]]
        )
        self.assertTrue(any("managed by kp-sync" in line for line in lines))
        self.udevmon.check["files"] = [
            {"dropin": "50-kp-sync", "owner": "kp-sync", "file": "x"}
        ]
        self.udevmon.applied.clear()
        status, lines = self.run_setup(config)
        self.assertEqual(self.steps(), [])
        self.assertIn("udevmon: nothing to change.", lines)

    def present(self, *, up=None, down=None, **options):
        """The drive and both actions exist already."""
        self.udevmon.devices = [device("old-key", "SERIAL1", "UUID-1")]
        self.udevmon.actions = [
            action(
                "keepass-attach",
                up or drive_sync("beta", "up", "secondary", PROGRAM),
                **options,
            ),
            action(
                "keepass-detach",
                down or drive_sync("beta", "down", "secondary", PROGRAM),
                on=("unmounted",),
            ),
        ]

    def test_a_disabled_action_is_enabled(self):
        # It counted as present, so the drive was never attached.
        self.present()
        self.udevmon.actions[0]["enabled"] = False
        _, lines = self.run_setup(self.config())
        self.assertEqual(
            self.steps(), [["actions", "enable", "keepass-attach"]]
        )
        self.assertTrue(any("disabled; enable it" in x for x in lines))
        self.udevmon.applied.clear()
        self.present(dropin=None)
        self.udevmon.actions[0]["enabled"] = False
        _, lines = self.run_setup(self.config())
        self.assertEqual(self.steps(), [], "not kp-sync's to change")
        self.assertTrue(any("is disabled" in line for line in lines))

    def test_the_default_profiles_own_actions_are_recognized(self):
        self.config(name="config")
        source = self.home / ".config" / "kp-sync" / "config.toml"
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            config = load_config(environ=self.environ)
            self.assertEqual(config.source, source)
            for selection in ([], ["--config", str(source)]):
                with self.subTest(selection=selection):
                    self.udevmon.applied.clear()
                    self.present(
                        **{
                            event: [PROGRAM, *selection, "drive-sync", event]
                            + ["--mode", "secondary"]
                            for event in ("up", "down")
                        }
                    )
                    self.run_setup(config)
                    self.assertEqual(self.steps(), [])

    def test_a_trigger_without_an_answer_says_what_was_saved(self):
        def runner(argv, **kwargs):
            if argv[1:2] == ["trigger"]:
                raise subprocess.TimeoutExpired(argv, 180)
            return self.udevmon(argv, **kwargs)

        with self.assertRaisesRegex(DriveSetupError, "configuration is saved"):
            setup(
                self.config(),
                self.mount,
                "key-daily",
                runner=runner,
                identify=lambda mount: self.lsblk,
                out=lambda line: None,
                executable=PROGRAM,
            )

    def test_known_drive_gets_missing_tags_and_is_enabled(self):
        self.udevmon.devices = [
            device("old-key", "SERIAL1", "UUID-1", tags=(), status="ignored")
        ]
        self.run_setup(self.config(), rclone=True)
        steps = self.steps()
        self.assertEqual(steps[0], ["devices", "enable", "old-key"])
        self.assertEqual(
            steps[1], ["devices", "tag", "old-key", "keepass", "rclone"]
        )

    def test_action_without_a_program_is_named_by_full_path(self):
        self.udevmon.actions = [
            action("keepass-attach", drive_sync("beta", "up", "secondary")),
            action(
                "keepass-detach",
                drive_sync("beta", "down", "secondary"),
                dropin=None,
            ),
            action(
                "keepass-x",
                drive_sync("beta", "up", "secondary", "/old/kp-sync"),
            ),
        ]
        _, lines = self.run_setup(self.config())
        steps = self.steps()
        self.assertIn(
            ["actions", "set", "keepass-attach", "--"]
            + drive_sync("beta", "up", "secondary", PROGRAM),
            steps,
        )
        # Only kp-sync's own drop-in is edited; another kp-sync is kept.
        self.assertFalse(any("keepass-detach" in step for step in steps))
        self.assertFalse(any("keepass-x" in step for step in steps))
        self.assertTrue(
            any(
                "'keepass-detach'" in x and "left as it is" in x for x in lines
            )
        )
        self.assertTrue(
            any("runs /old/kp-sync, not this kp-sync" in x for x in lines)
        )

    def test_second_profile_gets_its_own_tag_and_action_names(self):
        self.udevmon.actions = [
            action("keepass-up", drive_sync("other", "up", "main", PROGRAM))
        ]
        _, lines = self.run_setup(self.config(persistent=False, name="alpha"))
        device_step, up, down = self.steps()
        # The other profile's keepass actions must not see this drive,
        # nor these actions the other profile's drives.
        self.assertEqual(
            device_step[device_step.index("--tag") + 1], "keepass-alpha"
        )
        self.assertNotIn("keepass", device_step)
        for step, name in (
            (up, "keepass-up-alpha"),
            (down, "keepass-down-alpha"),
        ):
            self.assertEqual(step[step.index("--tag") + 1], "keepass-alpha")
            self.assertEqual(step[step.index("--name") + 1], name)
        self.assertEqual(up[up.index("--mode") + 1], "main")
        self.assertTrue(
            any("starts the application" in line for line in lines)
        )

    def test_profile_keeps_the_tag_its_actions_use(self):
        self.udevmon.actions = [
            action("keepass-up", drive_sync("other", "up", "main", PROGRAM)),
            action(
                "mine-up",
                drive_sync("alpha", "up", "main", PROGRAM),
                tags=("mine",),
            ),
        ]
        self.run_setup(self.config(persistent=False, name="alpha"))
        steps = self.steps()
        self.assertEqual(steps[0][steps[0].index("--tag") + 1], "mine")
        self.assertEqual(len(steps), 2)  # device and down action
        self.assertEqual(steps[1][steps[1].index("--tag") + 1], "mine")

    def test_refusals_change_nothing(self):
        with self.assertRaisesRegex(DriveSetupError, "no pendrive endpoint"):
            self.run_setup(self.config(pendrive=False))
        self.udevmon.json_version = False
        self.udevmon.version = "0.7.0"
        with self.assertRaisesRegex(DriveSetupError, "0.9.0.*found 0.7.0"):
            self.run_setup(self.config())
        self.udevmon.json_version = True
        self.udevmon.features.remove("apply")
        with self.assertRaisesRegex(DriveSetupError, "lacks feature.* apply"):
            self.run_setup(self.config())
        self.udevmon.features.append("apply")
        self.udevmon.installed = False
        with self.assertRaisesRegex(DriveSetupError, "not installed"):
            self.run_setup(self.config())
        self.udevmon.installed = True
        self.udevmon.devices = [device("key-daily", "SERIAL9", "OTHER")]
        with self.assertRaisesRegex(DriveSetupError, "another drive"):
            self.run_setup(self.config())
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual(self.udevmon.applied, [])

    def test_udevmon_and_lsblk_must_agree_on_the_identity(self):
        self.lsblk = "SERIAL1:UUID-2"
        with self.assertRaisesRegex(
            DriveSetupError, "SERIAL1:UUID-1, but lsblk as SERIAL1:UUID-2"
        ):
            self.run_setup(self.config())
        self.udevmon.identity.clear()
        with self.assertRaisesRegex(DriveSetupError, "cannot identify"):
            self.run_setup(self.config())
        self.assertEqual(self.udevmon.edits(), [])

    def test_drive_without_a_serial(self):
        # udev's stand-in for a missing serial holds a ':'.
        self.udevmon.identity[str(self.mount.resolve())] = (
            "_VENDOR_USB-0:0",
            "UUID-1",
        )
        self.lsblk = "_VENDOR_USB-0%3A0:UUID-1"
        self.udevmon.devices = [
            device("old-key", "_VENDOR_USB-0:0", "UUID-1", tags=())
        ]
        enrolled = []
        _, lines = self.run_setup(
            self.config(),
            enrol=lambda identity: enrolled.append(identity) or {},
        )
        self.assertEqual(enrolled, ["_VENDOR_USB-0%3A0:UUID-1"])
        self.assertIn("Drive _VENDOR_USB-0%3A0:UUID-1 at", lines[0])
        self.assertTrue(
            any(
                "has no serial number" in x and "do not clone" in x
                for x in lines
            )
        )
        # The device is found by udevmon's raw match, not added again.
        self.assertEqual(
            self.steps()[0], ["devices", "tag", "old-key", "keepass"]
        )
        self.assertFalse(any("no serial" in x for x in self.normal_lines()))

    def normal_lines(self):
        self.udevmon = FakeUdevmon()
        self.udevmon.identity[str(self.mount.resolve())] = (
            "SERIAL1",
            "UUID-1",
        )
        self.lsblk = "SERIAL1:UUID-1"
        return self.run_setup(self.config(), dry_run=True)[1]

    def test_a_failing_apply_changes_nothing_and_does_not_trigger(self):
        self.udevmon.apply_status = 1
        with self.assertRaisesRegex(DriveSetupError, "nothing was changed"):
            self.run_setup(self.config())
        self.assertEqual(self.udevmon.edits(), [["apply"]])

    def test_each_trigger_status_has_its_message(self):
        for status, message in (
            (3, "udevmon is not running"),
            (4, "has not loaded the device"),
            (5, "another configuration file"),
            (6, "refused"),
            (7, "older udevmon daemon is still running"),
        ):
            self.udevmon.trigger_status = status
            self.udevmon.applied.clear()
            with self.assertRaisesRegex(DriveSetupError, message) as caught:
                self.run_setup(self.config())
            self.assertIn("configuration is saved", str(caught.exception))
            self.assertIn("udevmon trigger key-daily", str(caught.exception))

    def test_a_failed_action_shows_its_output(self):
        self.udevmon.trigger_status = 1
        self.udevmon.trigger_reply = {
            "exit_status": 1,
            "ok": True,
            "statuses": [
                {"action": "other", "status": 0, "failure": None},
                {
                    "action": "keepass-attach",
                    "status": 2,
                    "failure": None,
                    "output": ["first", "ERROR: refused"],
                },
            ],
        }
        with self.assertRaises(DriveSetupError) as caught:
            self.run_setup(self.config())
        text = str(caught.exception)
        self.assertIn("'keepass-attach' exited with status 2", text)
        self.assertIn("first | ERROR: refused", text)
        self.assertNotIn("'other'", text)

    def test_decommissioned_drive_is_enrolled_before_apply(self):
        order = []
        real = self.udevmon.__call__

        def runner(argv, **kwargs):
            if argv[1:2] == ["apply"]:
                order.append("apply")
            return real(argv, **kwargs)

        self.udevmon_runner = runner
        lines = []
        setup(
            self.config(),
            self.mount,
            "key-daily",
            runner=runner,
            identify=lambda mount: self.lsblk,
            out=lines.append,
            executable=PROGRAM,
            enrol=lambda identity: order.append(identity) or {"changed": True},
        )
        self.assertEqual(order, ["SERIAL1:UUID-1", "apply"])
        self.assertTrue(any("enrolled again" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
