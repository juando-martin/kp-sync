# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for kp-sync setup HOST (every command it runs is faked)."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.boundvault import Boundvault
from kp_sync.config import load_config
from kp_sync.setup_host import SetupError, _write_new, setup


class SetupHostTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        runtime = self.home / "run"
        runtime.mkdir(mode=0o700)
        self.environ = {
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(runtime),
        }
        self.profile = self.home / ".config" / "kp-sync" / "beta.toml"
        self.ran = []
        self.failing = None

    def no_boundvault(self, argv, **_):
        raise FileNotFoundError(argv[0])

    def run_command(self, argv):
        self.ran.append(argv)
        return 1 if self.failing and self.failing in argv else 0

    def setup(self, **options):
        lines = []
        options.setdefault("environ", self.environ)
        options.setdefault("run", self.run_command)
        options.setdefault("out", lines.append)
        options.setdefault("tool", Boundvault(self.no_boundvault))
        status = setup("beta", **options)
        return status, "\n".join(lines)

    def full(self, **options):
        return self.setup(
            hub="~/data/pass.kdbx",
            key_file="~/data/pass.keyx",
            remote="Drive:kp",
            yes=True,
            **options,
        )

    def test_dry_run_shows_plan_and_profile_and_changes_nothing(self):
        status, text = self.full(dry_run=True, alias="kps")
        self.assertEqual(status, 0)
        self.assertIn("1. write ~/.config/kp-sync/beta.toml", text)
        self.assertIn("kp-sync --profile beta service install daemon", text)
        self.assertIn('    hub = "~/data/pass.kdbx"', text)
        self.assertIn("alias kps='kp-sync --profile beta'", text)
        self.assertIn("Dry run: nothing was changed.", text)
        self.assertEqual(self.ran, [])
        self.assertFalse(self.profile.exists())

    def test_full_run_writes_the_profile_and_runs_each_step_in_order(self):
        status, text = self.full(
            drives=["/media/u/KEY DRIVE=key-daily"], alias="kps"
        )
        self.assertEqual(status, 0, text)
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o600)
        config = load_config(
            profile="beta", environ=self.environ, hostname="other"
        )
        self.assertEqual(config.host, "beta")
        self.assertTrue(config.hub_persistent)
        self.assertEqual(config.drives["directory"], "kp")
        self.assertEqual(config.baseline["dir"], "kp-sync")
        self.assertEqual(
            [endpoint.name for endpoint in config.endpoints],
            ["cloud", "pendrive"],
        )
        profile = ["--profile", "beta"]
        self.assertEqual(
            self.ran,
            [
                profile + ["service", "install", "daemon", "--desktop"],
                profile + ["service", "enable", "daemon", "--now"],
                profile + ["sync", "--dry-run"],
                profile + ["sync"],
                profile + ["drive-setup", "/media/u/KEY DRIVE", "key-daily"],
                ["completion", "install", "--alias", "kps"],
                profile + ["doctor"],
            ],
        )
        self.assertIn("Done: this machine is set up for profile beta", text)

    def test_runtime_hub_and_rclone_config(self):
        self.setup(
            runtime_hub=True,
            key_file="~/k.keyx",
            remote="Drive:kp",
            rclone_config="/run/user/1000/rclone/rclone.conf",
            desktop=False,
            yes=True,
        )
        config = load_config(profile="beta", environ=self.environ)
        self.assertFalse(config.hub_persistent)
        self.assertEqual(
            str(config.endpoints[0].rclone_config),
            "/run/user/1000/rclone/rclone.conf",
        )
        self.assertNotIn("--desktop", self.ran[0])

    def test_a_key_file_that_comes_with_a_drive(self):
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000"}):
            _, text = self.setup(
                runtime_hub=True,
                key_file="/run/user/1000/boundvault/kp-sync/pass.key",
                remote="Drive:kp",
                desktop=False,
                yes=True,
            )
        self.assertIn("plug it in for the first sync", text)
        self.assertNotIn("does not exist yet", text)

    def test_a_password_only_database(self):
        status, text = self.setup(
            runtime_hub=True,
            no_key_file=True,
            remote="Drive:kp",
            desktop=False,
            yes=True,
        )
        self.assertEqual(status, 0, text)
        self.assertNotIn("does not exist yet", text)
        config = load_config(profile="beta", environ=self.environ)
        self.assertIsNone(config.key_file)
        with self.assertRaisesRegex(SetupError, "not both"):
            self.setup(key_file="k", no_key_file=True)

    def test_none_on_a_terminal_means_no_key_file(self):
        answers = iter(["", "none", "Drive:kp", "n"])
        status, text = self.setup(
            interactive=True, ask=lambda prompt: next(answers)
        )
        self.assertIn("key_file = false", text)
        self.assertFalse(self.profile.exists())

    def test_an_existing_profile_is_kept_and_its_options_ignored(self):
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text("# mine\n")
        status, text = self.setup(remote="Other:kp", yes=True)
        self.assertEqual(status, 0)
        self.assertEqual(self.profile.read_text(), "# mine\n")
        self.assertIn("Ignored, since the profile exists: --remote", text)
        self.assertNotIn("write ~/.config", text)

    def test_a_failing_step_stops_and_says_what_remains(self):
        self.failing = "sync"
        status, text = self.full()
        self.assertEqual(status, 1)
        self.assertEqual(self.ran[-1][-2:], ["sync", "--dry-run"])
        self.assertIn("Step 4 (preview the first sync) failed", text)
        self.assertIn("Not done yet: run the first sync", text)
        self.assertIn("run kp-sync setup beta again", text)
        # Running again keeps the profile and repeats the steps.
        self.failing = None
        self.ran.clear()
        status, text = self.full()
        self.assertEqual(status, 0)
        self.assertNotIn("write ~/.config", text)
        self.assertEqual(len(self.ran), 5)

    def test_unreachable_copies_go_on_and_a_pending_decision_stops(self):
        statuses = {}

        def run(argv):
            self.ran.append(argv)
            return statuses.get(tuple(argv[2:]), 0)

        # A fresh cloud folder: copies not reachable, the setup goes on.
        statuses = {("sync", "--dry-run"): 4, ("sync",): 4}
        status, text = self.full(run=run)
        self.assertEqual(status, 0, text)
        self.assertIn("Note: some copies are not reachable now (", text)
        self.assertIn("`rclone mkdir REMOTE:PATH` first", text)
        self.assertEqual(self.ran[-1][-1], "doctor")
        # The preview may foresee a decision; the real sync stops on it.
        self.ran.clear()
        statuses = {("sync", "--dry-run"): 3, ("sync",): 3}
        status, text = self.full(run=run)
        self.assertEqual(status, 3)
        self.assertIn("Note: the sync will need a decision.", text)
        self.assertIn("kp-sync --profile beta resolve", text)
        self.assertNotIn(["--profile", "beta", "doctor"], self.ran)

    def test_a_command_exiting_is_a_failed_step(self):
        def exits(argv):
            raise SystemExit(2)

        status, _ = self.full(run=exits)
        self.assertEqual(status, 2)

    def test_questions_and_confirmation_on_a_terminal(self):
        answers = iter(["", "", "Drive:kp", "n"])
        status, text = self.setup(
            interactive=True, ask=lambda prompt: next(answers)
        )
        # The hub defaults to RAM, the key file to the usual path.
        self.assertEqual(status, 1)
        self.assertIn("# The hub is in RAM", text)
        self.assertIn('key_file = "~/data/Personal/pass.keyx"', text)
        self.assertIn("Nothing was changed.", text)
        self.assertFalse(self.profile.exists())
        self.assertEqual(self.ran, [])

    def test_ending_the_input_changes_nothing(self):
        def closed(prompt):
            raise EOFError

        with self.assertRaisesRegex(SetupError, "no answer"):
            self.setup(interactive=True, ask=closed)
        with self.assertRaisesRegex(SetupError, "no answer"):
            self.setup(
                runtime_hub=True,
                no_key_file=True,
                remote="D:kp",
                interactive=True,
                ask=closed,
            )
        self.assertFalse(self.profile.exists())
        self.assertEqual(self.ran, [])

    def test_relative_paths_are_written_absolute(self):
        # The daemon reads the profile from another directory.
        _, text = self.setup(
            hub="data/pass.kdbx",
            key_file="pass.keyx",
            remote="D:kp",
            rclone_config="~/rclone.conf",
            dry_run=True,
        )
        here = Path.cwd()
        self.assertIn(f'hub = "{here}/data/pass.kdbx"', text)
        self.assertIn(f'key_file = "{here}/pass.keyx"', text)
        self.assertIn('rclone_config = "~/rclone.conf"', text)

    def test_the_plan_quotes_its_commands(self):
        _, text = self.full(dry_run=True, drives=["/media/MY KEY=key"])
        self.assertIn("drive-setup '/media/MY KEY' key", text)

    def test_refusals_change_nothing(self):
        cases = [
            (dict(key_file="k", remote="Drive:kp"), "without a terminal"),
            (
                dict(hub="/h.kdbx", key_file="k", remote="Drive:kp"),
                "give --yes",
            ),
            (
                dict(hub="/h.kdbx", runtime_hub=True, key_file="k"),
                "not both",
            ),
            (dict(runtime_hub=True, key_file="k", remote="nocolon"), "rclone"),
            (
                dict(
                    runtime_hub=True,
                    key_file="k",
                    remote="D:kp",
                    drive_dir="a/b",
                ),
                "folder name",
            ),
            (dict(drives=["no-equals"]), "MOUNT=NAME"),
            (dict(alias="bad alias"), "alias"),
            (dict(alias="kp-sync"), "alias"),
            (dict(hub="/h.txt", key_file="k", remote="D:kp"), ".kdbx"),
        ]
        for options, message in cases:
            with self.subTest(options=options):
                with self.assertRaisesRegex(SetupError, message):
                    self.setup(**options)
        with self.assertRaisesRegex(SetupError, "invalid profile"):
            setup("../x", environ=self.environ, out=lambda line: None)
        self.assertEqual(self.ran, [])
        self.assertFalse(self.profile.exists())

    def test_the_profile_is_never_replaced(self):
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text("theirs")
        with self.assertRaisesRegex(SetupError, "appeared meanwhile"):
            _write_new(self.profile, "mine")
        self.assertEqual(self.profile.read_text(), "theirs")
        self.assertEqual(
            sorted(os.listdir(self.profile.parent)), ["beta.toml"]
        )

    def test_cli_takes_the_profile_as_host_only(self):
        from kp_sync.cli import main

        self.assertEqual(
            main(["--profile", "x", "setup", "beta", "--dry-run"]), 2
        )


if __name__ == "__main__":
    unittest.main()
