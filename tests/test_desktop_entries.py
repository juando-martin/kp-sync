# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Login entries for relays (PLAN 39): entry, command and doctor."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync import desktop_entries as entries
from kp_sync.config import ConfigError, load_config
from kp_sync.integration import InstallError, InstallPaths
from kp_sync.relay import commands

PROFILE = """\
key_file = false

[access]
db_path = "/vault/pass.kdbx"

[relays.office]
host = "intermediary"
allowed_hosts = ["*"]
autostart = true

[relays.home]
host = "nas"
allowed_hosts = ["*"]
"""


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        (self.home / ".config" / "kp-sync").mkdir(parents=True)
        self.paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        self.paths.autostart_dir.mkdir(parents=True)
        for directory in (self.root, *self.home.rglob("*"), self.home):
            if directory.is_dir():
                directory.chmod(0o755)
        self.executable = str(self.root / "bin" / "kp-sync")
        Path(self.executable).parent.mkdir()
        Path(self.executable).write_text("#!/bin/sh\n")
        Path(self.executable).chmod(0o755)
        self.write(PROFILE)

    def write(self, text):
        (self.home / ".config" / "kp-sync" / "test.toml").write_text(text)

    def config(self):
        return load_config(profile="test", home=self.home)


class EntryTest(Base):
    def test_written_while_a_relay_has_autostart_then_removed(self):
        path = self.paths.autostart_dir / "kp-sync-relays-test.desktop"
        self.assertEqual(
            entries.relay_entry_path(self.config(), self.paths), path
        )
        self.assertEqual(
            entries.sync_relay_entry(
                self.config(), executable=self.executable, paths=self.paths
            ),
            "written",
        )
        text = path.read_text()
        self.assertIn(
            f"Exec={self.executable} --profile test relay autostart\n", text
        )
        self.assertIn("X-kp-sync-Profile=test\n", text)
        self.assertIn("X-GNOME-Autostart-enabled=true\n", text)
        self.assertIsNone(
            entries.relay_entry_problem(self.config(), self.paths)
        )
        self.write(PROFILE.replace("autostart = true\n", ""))
        self.assertIn(
            "starts no relay",
            entries.relay_entry_problem(self.config(), self.paths),
        )
        self.assertEqual(
            entries.sync_relay_entry(
                self.config(), executable=self.executable, paths=self.paths
            ),
            "removed",
        )
        self.assertFalse(path.exists())
        self.assertEqual(
            entries.sync_relay_entry(
                self.config(), executable=self.executable, paths=self.paths
            ),
            "absent",
        )
        self.assertIsNone(
            entries.relay_entry_problem(self.config(), self.paths)
        )

    def test_problems_doctor_reports(self):
        self.assertIn(
            "office should start at login",
            entries.relay_entry_problem(self.config(), self.paths),
        )
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        os.unlink(self.executable)
        self.assertIn(
            "missing program",
            entries.relay_entry_problem(self.config(), self.paths),
        )

    def test_a_file_kp_sync_did_not_write_is_left_alone(self):
        path = self.paths.autostart_dir / "kp-sync-relays-test.desktop"
        path.write_text("[Desktop Entry]\nExec=something\n")
        path.chmod(0o644)
        for config in (
            self.config(),
            load_config(profile="test", home=self.home),
        ):
            with self.assertRaisesRegex(InstallError, "did not write"):
                entries.sync_relay_entry(
                    config, executable=self.executable, paths=self.paths
                )
        self.assertEqual(path.read_text(), "[Desktop Entry]\nExec=something\n")
        self.assertIn(
            "did not write",
            entries.relay_entry_problem(self.config(), self.paths),
        )
        # Another profile's entry is not this one's either.
        path.write_text("[Desktop Entry]\nX-kp-sync-Profile=other\n")
        with self.assertRaises(InstallError):
            entries.sync_relay_entry(
                self.config(), executable=self.executable, paths=self.paths
            )

    def test_default_and_config_file_selection(self):
        default = self.home / ".config" / "kp-sync" / "config.toml"
        default.write_text(PROFILE)
        with patch("pathlib.Path.home", return_value=self.home):
            config = load_config(home=self.home)
            self.assertEqual(entries.selector(config), [])
            self.assertEqual(entries.profile_key(config), "default")
            self.assertEqual(
                entries.relay_entry_path(config, self.paths).name,
                "kp-sync-relays.desktop",
            )
            other = self.root / "other.toml"
            other.write_text(PROFILE)
            config = load_config(other, home=self.home)
            self.assertEqual(
                entries.selector(config), ["--config", str(other)]
            )
            self.assertEqual(entries.profile_key(config), str(other))
            self.assertEqual(
                entries.relay_entry_path(config, self.paths).name,
                "kp-sync-relays-other.desktop",
            )
        with self.assertRaisesRegex(InstallError, "Exec"):
            entries.render_relay_entry(
                self.config(), "/path with space/kp-sync"
            )

    def test_autostart_must_be_a_boolean(self):
        self.write(PROFILE.replace("autostart = true", 'autostart = "yes"'))
        with self.assertRaisesRegex(ConfigError, "autostart must be true"):
            self.config()


class AutostartCommandTest(Base):
    def test_starts_only_marked_relays_not_yet_running(self):
        calls = []

        def manage(config, action, resource, name, *, runner):
            calls.append((action, resource, name))
            return 0

        with patch("kp_sync.services.manage_service", side_effect=manage):
            self.assertEqual(commands.autostart_command(self.config()), 0)
        self.assertEqual(calls, [("start", "relay", "office")])

    def test_a_failed_start_is_logged_and_reported(self):
        from kp_sync.services import ServiceError

        with (
            patch(
                "kp_sync.services.manage_service",
                side_effect=ServiceError("no systemd"),
            ),
            patch("kp_sync.relay.commands.log.error") as error,
        ):
            self.assertEqual(commands.autostart_command(self.config()), 1)
        self.assertIn("office", error.call_args[0][0])
        with patch("kp_sync.services.manage_service", return_value=1):
            self.assertEqual(commands.autostart_command(self.config()), 1)

    def test_a_running_relay_is_not_started_twice(self):
        runner = Mock(
            return_value=subprocess.CompletedProcess([], 0, "active\n", "")
        )
        with patch("kp_sync.services._systemctl", runner):
            self.assertEqual(
                commands.autostart_command(self.config(), runner=runner), 0
            )
        self.assertTrue(
            all(
                call.args[0][0] == "is-active"
                for call in runner.call_args_list
            )
        )


class CommandLineTest(Base):
    def main(self, *argv):
        from kp_sync.cli import main

        output = io.StringIO()
        with (
            patch("kp_sync.cli.load_config", return_value=self.config()),
            patch(
                "kp_sync.desktop_entries.default_install_paths",
                return_value=self.paths,
            ),
            patch(
                "kp_sync.sessions.session.kp_sync_executable",
                return_value=self.executable,
            ),
            contextlib.redirect_stderr(output),
        ):
            return main(list(argv)), output.getvalue()

    def test_service_install_and_uninstall_relays(self):
        path = self.paths.autostart_dir / "kp-sync-relays-test.desktop"
        status, output = self.main("service", "install", "relays")
        self.assertEqual(status, 0)
        self.assertIn("wrote", output)
        self.assertTrue(path.exists())
        status, output = self.main("service", "uninstall", "relays")
        self.assertEqual(status, 0)
        self.assertIn("removed", output)
        self.assertFalse(path.exists())
        status, output = self.main("service", "install", "relays", "x")
        self.assertEqual(status, 1)
        self.assertIn("takes no NAME", output)

    def test_relay_autostart_runs_the_command(self):
        with patch(
            "kp_sync.relay.commands.autostart_command", return_value=0
        ) as command:
            status, _ = self.main("relay", "autostart")
        self.assertEqual(status, 0)
        command.assert_called_once()


class DoctorTest(Base):
    def checks(self):
        from kp_sync.integration import doctor

        def runner(argv, **kwargs):
            if argv[0] == "udevmon":
                raise FileNotFoundError("udevmon")
            return subprocess.CompletedProcess(argv, 0, "", "")

        runtime = self.root / "run"
        runtime.mkdir(mode=0o700, exist_ok=True)
        with patch("kp_sync.relay.doctor.relay_checks", return_value=[]):
            found = doctor(
                self.config(),
                home=self.home,
                paths=self.paths,
                runtime_dir=runtime,
                runner=runner,
                socket_probe=lambda path: (True, "protocol version 1"),
                keyring_probe=lambda: (True, "test key"),
                swap_probe=lambda: (True, "no swap"),
            )
        return [check for check in found if check.name == "relay:autostart"]

    def test_doctor_follows_the_entry(self):
        (check,) = self.checks()
        self.assertFalse(check.ok)
        self.assertIn("service install relays", check.message)
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        (check,) = self.checks()
        self.assertTrue(check.ok, check.message)
        # No relays and no entry: nothing to say.
        self.write("key_file = false\n")
        entries.relay_entry_path(self.config(), self.paths).unlink()
        self.assertEqual(self.checks(), [])


if __name__ == "__main__":
    unittest.main()
