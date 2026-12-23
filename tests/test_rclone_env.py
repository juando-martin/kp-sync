# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""With ``rclone_config``, no variable changes the configuration."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kp_sync.endpoints.rclone import RcloneEndpoint
from kp_sync.gui import commands
from kp_sync.integration import _run
from kp_sync.rclone_env import rclone_environment
from kp_sync.rclone_rcd import RcloneDaemon
from kp_sync.reach import ReachCheck

GONE = {
    "RCLONE_CONFIG": "/my/own.conf",
    "RCLONE_CONFIG_DIR": "/my",
    "RCLONE_CONFIG_GD_TYPE": "sftp",
    "RCLONE_CONFIG_GD_HOST": "elsewhere",
    # The remote called "pass", not the file's password.
    "RCLONE_CONFIG_PASS_TYPE": "sftp",
}
KEPT = {
    "RCLONE_CONFIG_PASS": "the file's password",
    "RCLONE_BWLIMIT": "1M",
    "RCLONE_HTTP_PROXY": "http://proxy:1",
    "RCLONE_CONFIGURED": "not one of them",
    "HOME": "/my",
}


class RcloneEnvironmentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.config = self.directory / "rclone.conf"
        self.config.write_text("[gd]\ntype = drive\n")
        patcher = patch.dict(os.environ, {**GONE, **KEPT})
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertStarted(self, options, config):
        if config is None:
            self.assertIsNone(options.get("env"))
            return
        self.assertFalse(GONE.keys() & options["env"].keys())
        self.assertEqual(KEPT.items() - options["env"].items(), set())

    def test_only_what_chooses_a_configuration_goes(self):
        self.assertEqual(rclone_environment("x", {**GONE, **KEPT}), KEPT)
        self.assertIsNone(rclone_environment(None, GONE))

    def test_each_way_of_starting_rclone(self):
        started = []

        def runner(argv, **options):
            started.append(options)
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        def popen(argv, **options):
            started.append(options)
            raise OSError("not started here")

        for config in (self.config, None):
            with self.subTest(config=config):
                started.clear()
                RcloneEndpoint(
                    "cloud", "gd:kp", rclone_config=config, runner=runner
                ).probe()
                RcloneDaemon(
                    "cloud",
                    self.directory,
                    owner=True,
                    rclone_config=config,
                    popen=popen,
                ).ready()
                _run(runner, ["rclone"], timeout=1, rclone_config=config)
                commands._rclone(
                    SimpleNamespace(rclone_config=config and str(config)),
                    "lsjson",
                    runner=runner,
                )
                self.assertGreaterEqual(len(started), 4)
                for options in started:
                    self.assertStarted(options, config)

    def test_the_reach_check_looks_where_rclone_does(self):
        check = ReachCheck("auto", 1, "gd:kp")
        target, _ = check.target(self.config)
        self.assertNotIn("elsewhere", str(target))
        with patch.dict(os.environ, {"RCLONE_HTTP_PROXY": ""}):
            target, _ = check.target(self.config)
            self.assertEqual(target.host, "www.googleapis.com")
            target, _ = check.target(None)
            self.assertEqual(target.host, "elsewhere")

    @unittest.skipUnless(shutil.which("rclone"), "rclone is not installed")
    def test_the_real_rclone_reads_the_named_file(self):
        for name in ("file", "variable"):
            (self.directory / name).mkdir()
            (self.directory / name / f"{name}.kdbx").touch()
        self.config.write_text(
            f"[gd]\ntype = alias\nremote = {self.directory}/file\n"
        )
        mine = {
            "RCLONE_CONFIG_GD_TYPE": "alias",
            "RCLONE_CONFIG_GD_REMOTE": f"{self.directory}/variable",
        }
        with patch.dict(os.environ, mine):
            os.environ.pop("RCLONE_CONFIG_PASS")
            os.environ.pop("RCLONE_HTTP_PROXY")
            endpoint = RcloneEndpoint(
                "cloud",
                "gd:",
                database_name="file.kdbx",
                rclone_config=self.config,
            )
            self.assertIsNotNone(endpoint.probe())


if __name__ == "__main__":
    unittest.main()
