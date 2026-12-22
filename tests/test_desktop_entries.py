# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Desktop entries: relays (PLAN 39) and the window (PLAN 38)."""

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
from kp_sync.services import service_unit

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
        # Another profile's entry is not this one's either, and is
        # named as such.
        path.write_text("[Desktop Entry]\nX-kp-sync-Profile=other\n")
        with self.assertRaisesRegex(
            InstallError, r"another kp-sync configuration \(other\)"
        ):
            entries.sync_relay_entry(
                self.config(), executable=self.executable, paths=self.paths
            )
        self.assertEqual(
            path.read_text(), "[Desktop Entry]\nX-kp-sync-Profile=other\n"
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
            name = entries.relay_entry_path(config, self.paths).name
            self.assertRegex(
                name, r"\Akp-sync-relays-other-[0-9a-f]{8}\.desktop\Z"
            )
            # Tagged like the configuration's units.
            self.assertEqual(
                service_unit(config, "relay", "office"),
                "kp-sync-relay-"
                + name[len("kp-sync-relays-") : -len(".desktop")]
                + "-office.service",
            )
            # Neither the profile "other" nor another other.toml shares
            # the entry.
            self.assertNotEqual(name, "kp-sync-relays-other.desktop")
            (self.root / "elsewhere").mkdir()
            twin = self.root / "elsewhere" / "other.toml"
            twin.write_text(PROFILE)
            self.assertNotEqual(
                name,
                entries.relay_entry_path(
                    load_config(twin, home=self.home), self.paths
                ).name,
            )
            # A relative path is written as an absolute one: the entry
            # runs from the home directory.
            cwd = os.getcwd()
            os.chdir(self.root)
            try:
                relative = load_config(Path("other.toml"), home=self.home)
                self.assertEqual(
                    entries.selector(relative), ["--config", str(other)]
                )
                self.assertEqual(entries.profile_key(relative), str(other))
                self.assertEqual(
                    entries.relay_entry_path(relative, self.paths).name, name
                )
                os.chdir(self.home)
                config = load_config(
                    Path(".config/kp-sync/config.toml"), home=self.home
                )
                self.assertEqual(entries.selector(config), [])
                self.assertEqual(entries.profile_key(config), "default")
            finally:
                os.chdir(cwd)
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

        with patch(
            "kp_sync.services.manage_service",
            autospec=True,
            side_effect=manage,
        ):
            self.assertEqual(commands.autostart_command(self.config()), 0)
        self.assertEqual(calls, [("start", "relay", "office")])

    def test_a_failed_start_is_logged_and_reported(self):
        from kp_sync.services import ServiceError

        with (
            patch(
                "kp_sync.services.manage_service",
                autospec=True,
                side_effect=ServiceError("no systemd"),
            ),
            patch("kp_sync.relay.commands.log.error") as error,
        ):
            self.assertEqual(commands.autostart_command(self.config()), 1)
        self.assertIn("office", error.call_args[0][0])
        with patch(
            "kp_sync.services.manage_service",
            autospec=True,
            return_value=1,
        ):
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
            patch(
                "kp_sync.cli.load_config",
                autospec=True,
                return_value=self.config(),
            ),
            # Not autospec: a test may have patched it already.
            patch(
                "kp_sync.desktop_entries.default_install_paths",
                return_value=self.paths,
            ),
            patch(
                "kp_sync.sessions.session.kp_sync_executable",
                autospec=True,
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
        return [
            check
            for check in found
            if check.name in {"relay:autostart", "gui:entry"}
        ]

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


class GuiEntryTest(Base):
    def test_menu_and_login_entries_with_the_icon(self):
        menu = self.paths.applications_dir / "kp-sync-gui-test.desktop"
        login = self.paths.autostart_dir / "kp-sync-gui-test.desktop"
        icon = entries.icon_path(self.paths)
        self.assertEqual(
            icon,
            self.home / ".local/share/icons/hicolor/scalable/apps/kp-sync.svg",
        )
        self.assertEqual(
            entries.gui_entries(self.config(), self.paths),
            {"menu": False, "autostart": False},
        )
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        self.assertIn(
            f"Exec={self.executable} --profile test gui\n", menu.read_text()
        )
        self.assertIn("Name=KeePass sync (test)\n", menu.read_text())
        self.assertIn("Icon=kp-sync\n", menu.read_text())
        self.assertFalse(login.exists())
        self.assertEqual(
            icon.read_text(), entries.ICON_SOURCE.read_text(encoding="utf-8")
        )
        entries.install_gui(
            self.config(),
            executable=self.executable,
            kinds=("autostart",),
            paths=self.paths,
        )
        self.assertIn(" gui --tray\n", login.read_text())
        self.assertIn("X-GNOME-Autostart-enabled=true", login.read_text())
        self.assertEqual(
            entries.gui_entries(self.config(), self.paths),
            {"menu": True, "autostart": True},
        )
        self.assertIsNone(entries.gui_entry_problem(self.config(), self.paths))
        # The icon stays while any entry of kp-sync's remains.
        entries.uninstall_gui(self.config(), kinds=("menu",), paths=self.paths)
        self.assertFalse(menu.exists())
        self.assertTrue(icon.exists())
        self.assertEqual(
            entries.uninstall_gui(self.config(), paths=self.paths), [login]
        )
        self.assertFalse(icon.exists())
        self.assertEqual(
            entries.uninstall_gui(self.config(), paths=self.paths), []
        )

    def test_the_relay_entry_keeps_the_icon(self):
        icon = entries.icon_path(self.paths)
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        self.assertTrue(icon.exists())
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        entries.uninstall_gui(self.config(), paths=self.paths)
        self.assertTrue(icon.exists())
        self.write(PROFILE.replace("autostart = true\n", ""))
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        self.assertFalse(icon.exists())

    def test_foreign_files_are_left_alone(self):
        menu = self.paths.applications_dir / "kp-sync-gui-test.desktop"
        for directory in (
            self.home / ".local",
            menu.parent.parent,
            menu.parent,
        ):
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
        menu.write_text("[Desktop Entry]\nName=mine\n")
        menu.chmod(0o644)
        with self.assertRaisesRegex(InstallError, "did not write"):
            entries.install_gui(
                self.config(), executable=self.executable, paths=self.paths
            )
        with self.assertRaisesRegex(InstallError, "did not write"):
            entries.uninstall_gui(self.config(), paths=self.paths)
        self.assertIn(
            "did not write",
            entries.gui_entry_problem(self.config(), self.paths),
        )
        self.assertEqual(menu.read_text(), "[Desktop Entry]\nName=mine\n")
        menu.unlink()
        # Someone else's kp-sync.svg is neither replaced nor removed.
        icon = entries.icon_path(self.paths)
        icon.parent.mkdir(parents=True)
        for directory in icon.parents:
            if directory == self.home:
                break
            directory.chmod(0o755)
        icon.write_text("<svg/>")
        icon.chmod(0o644)
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        entries.uninstall_gui(self.config(), paths=self.paths)
        self.assertEqual(icon.read_text(), "<svg/>")

    def test_refresh_rewrites_only_existing_entries(self):
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        other = str(self.root / "bin" / "kp-sync-new")
        entries.icon_path(self.paths).unlink()  # restored with them
        refreshed = entries.refresh_executable(
            self.config(), other, self.paths
        )
        self.assertEqual(
            sorted(path.name for path in refreshed),
            ["kp-sync-gui-test.desktop", "kp-sync-relays-test.desktop"],
        )
        for path in refreshed:
            self.assertIn(f"Exec={other} ", path.read_text())
        self.assertFalse(
            (self.paths.autostart_dir / "kp-sync-gui-test.desktop").exists()
        )
        self.assertTrue(entries.icon_path(self.paths).exists())
        self.assertIn(
            "missing program",
            entries.gui_entry_problem(self.config(), self.paths),
        )

    def test_refresh_keeps_a_login_entry_the_desktop_turned_off(self):
        entries.install_gui(
            self.config(),
            executable=self.executable,
            kinds=("autostart",),
            paths=self.paths,
        )
        entries.sync_relay_entry(
            self.config(), executable=self.executable, paths=self.paths
        )
        paths = [
            self.paths.autostart_dir / "kp-sync-gui-test.desktop",
            entries.relay_entry_path(self.config(), self.paths),
        ]
        for path in paths:
            path.write_text(
                path.read_text().replace(
                    "X-GNOME-Autostart-enabled=true",
                    "X-GNOME-Autostart-enabled=false\nHidden=true",
                )
            )
        other = str(self.root / "bin" / "kp-sync-new")
        entries.refresh_executable(self.config(), other, self.paths)
        for path in paths:
            text = path.read_text()
            self.assertIn(f"Exec={other} ", text)
            self.assertIn("X-GNOME-Autostart-enabled=false\n", text)
            self.assertIn("Hidden=true\n", text)
            self.assertNotIn("X-GNOME-Autostart-enabled=true", text)
            self.assertTrue(text.endswith("X-kp-sync-Profile=test\n"))

    def test_an_icon_that_cannot_be_installed_leaves_the_entries(self):
        target = entries.icon_path(self.paths)
        entries._make_directories(target.parent.parent)
        target.parent.mkdir()
        target.parent.chmod(0o775)  # refused: group-writable
        with patch.object(entries, "error", autospec=True) as error:
            written = entries.install_gui(
                self.config(), executable=self.executable, paths=self.paths
            )
        self.assertTrue(written[0].exists())
        self.assertFalse(target.exists())
        self.assertIn("icon not installed", error.call_args[0][0])

    def test_refresh_restores_the_icon_of_the_windows_entry(self):
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        entries.icon_path(self.paths).unlink()
        entries.refresh_executable(self.config(), self.executable, self.paths)
        self.assertTrue(entries.icon_path(self.paths).exists())
        # Nothing installed: nothing added.
        entries.uninstall_gui(self.config(), paths=self.paths)
        self.assertEqual(
            entries.refresh_executable(
                self.config(), self.executable, self.paths
            ),
            [],
        )
        self.assertFalse(entries.icon_path(self.paths).exists())

    def test_service_install_and_uninstall_gui(self):
        menu = self.paths.applications_dir / "kp-sync-gui-test.desktop"
        login = self.paths.autostart_dir / "kp-sync-gui-test.desktop"
        cli = CommandLineTest.main
        with patch(
            "kp_sync.desktop_entries.default_install_paths",
            return_value=self.paths,
        ):
            status, output = cli(
                self, "service", "install", "gui", "--autostart"
            )
            self.assertEqual(status, 0, output)
            self.assertTrue(menu.exists() and login.exists())
            status, _ = cli(
                self, "service", "uninstall", "gui", "--autostart-only"
            )
            self.assertTrue(menu.exists())
            self.assertFalse(login.exists())
            status, output = cli(self, "service", "uninstall", "gui")
            self.assertIn("removed", output)
            self.assertFalse(menu.exists())
            status, output = cli(self, "service", "uninstall", "gui")
            self.assertIn("no entry", output)
            status, output = cli(
                self, "service", "install", "relays", "--autostart"
            )
            self.assertEqual(status, 1)
            self.assertIn("only to gui", output)


class GuiDoctorAndRefreshTest(DoctorTest):
    def test_doctor_checks_the_windows_entries(self):
        self.write("key_file = false\n")
        self.assertEqual(self.checks(), [])
        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        (check,) = self.checks()
        self.assertEqual(check.name, "gui:entry")
        self.assertTrue(check.ok, check.message)
        os.unlink(self.executable)
        (check,) = self.checks()
        self.assertFalse(check.ok)
        self.assertIn("service install gui", check.message)

    def test_post_install_refreshes_them(self):
        from kp_sync import upgrade

        entries.install_gui(
            self.config(), executable=self.executable, paths=self.paths
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            upgrade._refresh_desktop(self.config(), self.paths, "/new/kp-sync")
        self.assertIn("refreshed", output.getvalue())
        menu = self.paths.applications_dir / "kp-sync-gui-test.desktop"
        self.assertIn(
            "Exec=/new/kp-sync --profile test gui\n", menu.read_text()
        )
        # A foreign file is reported, never fatal to post-install.
        menu.write_text("[Desktop Entry]\n")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            upgrade._refresh_desktop(self.config(), self.paths, "/new/kp-sync")
        self.assertIn("not refreshed", errors.getvalue())


class WizardsProviderTest(Base):
    def test_set_gui_entry_writes_only_its_kind(self):
        try:
            from kp_sync.gui.wizards import Wizards

            wizards = Wizards(self.config())
        except ImportError:
            self.skipTest("PySide6 is not installed")
        with (
            patch(
                "kp_sync.desktop_entries.default_install_paths",
                autospec=True,
                return_value=self.paths,
            ),
            patch(
                "kp_sync.sessions.session.kp_sync_executable",
                autospec=True,
                return_value=self.executable,
            ),
        ):
            self.assertIn(
                "starts in the tray",
                wizards.set_gui_entry("autostart", True),
            )
            self.assertEqual(
                wizards.gui_entries(), {"menu": False, "autostart": True}
            )
            self.assertIn(
                "no longer", wizards.set_gui_entry("autostart", False)
            )
            self.assertEqual(
                wizards.gui_entries(), {"menu": False, "autostart": False}
            )


if __name__ == "__main__":
    unittest.main()
