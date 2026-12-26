# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import errno
import os
import io
import contextlib
import runpy
import subprocess
import sys
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from tests.udevmon_fake import FakeUdevmon
from tests.udevmon_fake import action as udevmon_action
from tests.udevmon_fake import device as udevmon_device
from kp_sync.lock import LockTimeout, file_lock
from kp_sync.config import ConfigError, EndpointConfig, load_config
from kp_sync.credentials import CredentialError
from kp_sync.paths import run_dir
from kp_sync.integration import (
    _rclone_checks,
    InstallError,
    InstallPaths,
    doctor,
    install_units,
    render_desktop_entries,
    render_units,
    _diagnostic_keyring_probe,
)
from tests.fixtures import private_tempdir
from tests.test_credentials import FakeKeyring


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        # Installation checks reject group-writable fixture dirs;
        # do not inherit a permissive user umask.
        self.addCleanup(os.umask, os.umask(0o022))
        self.temp = private_tempdir()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.config = load_config(
            environ={
                "HOME": str(self.home),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
            hostname="workstation",
        )

    def tearDown(self):
        self.temp.cleanup()

    def _drive_sync(self, event, mode="main", profile=None, status=0, **kw):
        from kp_sync.cli import main

        argv = ["--profile", profile] if profile else []
        argv += ["drive-sync", event]
        if mode:
            argv += ["--mode", mode]
        argv += [
            "--drive-id",
            kw.get("drive_id", "SERIAL:fs-123"),
            str(self.root / "drive"),
        ]
        submitted = []
        error = io.StringIO()
        with (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}),
            patch(
                "kp_sync.drive_sync.identify_drive",
                return_value=kw.get("actual", "SERIAL:fs-123"),
            ),
            patch(
                "kp_sync.cli.main",
                side_effect=lambda args: submitted.append(args) or status,
            ),
            contextlib.redirect_stderr(error),
        ):
            result = main(argv)
        return result, submitted, error.getvalue()

    def _markers(self):
        return list((self.runtime / "kp-sync").glob("keydisk-up-*.pending"))

    def test_drive_sync_modes_submit_matching_commands_without_rclone(self):
        (self.root / "drive").mkdir()
        for mode, event, command in (
            ("main", "up", "up"),
            ("main", "down", "down"),
            ("secondary", "up", "attach"),
            ("secondary", "down", "detach"),
        ):
            with self.subTest(mode=mode, event=event):
                result, submitted, _ = self._drive_sync(
                    event, mode, profile="p"
                )
                self.assertEqual(result, 0)
                expected = [
                    "--profile",
                    "p",
                    "--no-wait",
                    command,
                    "--drive-id",
                    "SERIAL:fs-123",
                ]
                if event == "up":
                    expected.append(str((self.root / "drive").resolve()))
                else:
                    expected.append("--drive-event")
                self.assertEqual(submitted, [expected])
        self.assertFalse((self.runtime / "rclone").exists())
        self.assertFalse((self.home / ".dynamic_config").exists())

    def test_drive_sync_encodes_udevmons_raw_identity(self):
        # A stick without a serial: udev reports VENDOR_MODEL-0:0.
        from kp_sync.drives import pending_attach_path

        (self.root / "drive").mkdir()
        encoded = "_VENDOR_USB-0%3A0:fs-123"
        result, submitted, error = self._drive_sync(
            "up",
            "secondary",
            profile="p",
            drive_id="_VENDOR_USB-0:0:fs-123",
            actual=encoded,
        )
        self.assertEqual(result, 0, error)
        self.assertEqual(submitted[0][3:6], ["attach", "--drive-id", encoded])
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}):
            marker = pending_attach_path("p", encoded)
        self.assertEqual(self._markers(), [marker])
        result, submitted, _ = self._drive_sync(
            "down", "secondary", profile="p", drive_id="_VENDOR_USB-0:0:fs-123"
        )
        self.assertEqual(submitted[0][3:6], ["detach", "--drive-id", encoded])
        result, submitted, error = self._drive_sync(
            "up", "secondary", profile="p", drive_id="no-colon"
        )
        self.assertEqual((result, submitted), (1, []))
        self.assertIn("SERIAL:FS_UUID", error)

    def test_drive_sync_up_needs_no_rclone_config_and_keeps_marker(self):
        (self.root / "drive").mkdir()
        result, _, error = self._drive_sync("up", status=7)
        self.assertEqual(result, 7)
        self.assertIn("ERROR: kp-sync up failed (7)", error)
        self.assertEqual(len(self._markers()), 1)

    def test_drive_sync_refuses_wrong_identity_before_any_write(self):
        (self.root / "drive").mkdir()
        result, submitted, error = self._drive_sync("up", actual="OTHER:fs-9")
        self.assertEqual(result, 1)
        self.assertIn("does not match", error)
        self.assertEqual((submitted, self._markers()), ([], []))

    def test_drive_sync_down_keeps_hub_and_marker_untouched(self):
        hub = self.runtime / "pass.kdbx"
        hub.write_bytes(b"unsynced hub")
        result, submitted, _ = self._drive_sync("down")
        self.assertEqual((result, len(submitted)), (0, 1))
        self.assertEqual(hub.read_bytes(), b"unsynced hub")
        self.assertEqual(self._markers(), [])

    def test_drive_sync_takes_the_mode_from_the_profile(self):
        (self.root / "drive").mkdir()
        for text, given, expected in (
            ("hub_persistent = false\n", None, "up"),
            ("hub_persistent = true\n", None, "attach"),
            ('[drives]\nmode = "secondary"\n', None, "attach"),
            ('hub_persistent = true\n[drives]\nmode = "main"\n', None, "up"),
            ('[drives]\nmode = "secondary"\n', "main", "up"),
        ):
            with self.subTest(text=text, given=given):
                profile = self.home / ".config" / "kp-sync" / "p.toml"
                profile.parent.mkdir(parents=True, exist_ok=True)
                profile.write_text(text)
                with patch.dict(os.environ, {"HOME": str(self.home)}):
                    result, submitted, message = self._drive_sync(
                        "up", mode=given, profile="p"
                    )
                self.assertEqual(result, 0, message)
                self.assertEqual(submitted[0][3], expected)

    def test_drive_sync_with_a_mode_needs_no_readable_profile(self):
        (self.root / "drive").mkdir()
        with patch(
            "kp_sync.cli.load_config", side_effect=ConfigError("synthetic")
        ):
            for given, status in (("main", 0), (None, 1)):
                result, submitted, _ = self._drive_sync(
                    "down", mode=given, profile="p"
                )
                self.assertEqual(
                    (result, len(submitted)), (status, 1 - status)
                )

    def test_a_daemon_with_an_unreadable_profile_is_not_restarted(self):
        # Live check: a profile the daemon could not load restarted it
        # every two seconds, without end.
        from kp_sync import cli

        profile = self.root / "broken.toml"
        profile.write_text("key_file = 3\n")
        service = render_units(self.config)["kp-sync.service"]
        self.assertIn(f"RestartPreventExitStatus={cli.EXIT_CONFIG}\n", service)
        self.assertIn("Restart=on-failure\n", service)
        for command, status in (("daemon", cli.EXIT_CONFIG), ("sync", 1)):
            with self.subTest(command=command):
                error = io.StringIO()
                with (
                    patch.dict(
                        os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}
                    ),
                    patch("kp_sync.daemon.server.run") as run,
                    contextlib.redirect_stderr(error),
                ):
                    result = cli.main(["--config", str(profile), command])
                self.assertEqual(result, status)
                run.assert_not_called()
                self.assertIn("key_file", error.getvalue())

    def test_default_units_have_socket_activation_safety_and_idle_timer(self):
        units = render_units(self.config)
        service = units["kp-sync.service"]
        socket = units["kp-sync.socket"]
        path = units["kp-sync-hub.path"]
        timer = units["kp-sync-sync.timer"]
        self.assertIn("KeyringMode=shared", service)
        self.assertIn("Restart=on-failure", service)
        self.assertIn("TimeoutStopSec=90", service)
        self.assertIn("PassEnvironment=DISPLAY WAYLAND_DISPLAY", service)
        self.assertIn("SocketMode=0600", socket)
        self.assertIn("DirectoryMode=0700", socket)
        self.assertIn("PathChanged=", path)
        self.assertIn("OnUnitActiveSec=3600s", timer)
        self.assertIn("kp-sync@.service", units)
        self.assertIn("kp-sync@.socket", units)

    def test_named_profile_units_use_profile_safe_paths_and_commands(self):
        profile_file = self.home / ".config/kp-sync/work.toml"
        profile_file.parent.mkdir(parents=True)
        profile_file.write_text("hub_persistent = false\n", encoding="utf-8")
        named = load_config(
            profile="work",
            home=self.home,
            environ={
                "HOME": str(self.home),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
            hostname="workstation",
        )
        units = render_units(named)
        self.assertIn(
            "ExecStart=kp-sync --profile work daemon",
            units["kp-sync@work.service"],
        )
        self.assertIn(
            "ListenStream=%t/kp-sync-work/control.sock",
            units["kp-sync@work.socket"],
        )
        self.assertIn(
            f"PathChanged={self.runtime}/work/pass.kdbx",
            units["kp-sync-hub@work.path"],
        )
        desktop = render_desktop_entries(named)
        self.assertIn(
            "Exec=kp-sync --profile work run --raise-existing "
            "--app keepassxc -- %f",
            desktop["org.keepassxc.KeePassXC.desktop"],
        )
        self.assertIn(
            "Exec=kp-sync --profile work run --app keepassxc",
            desktop["kp-sync-keepassxc.desktop"],
        )

    def test_install_writes_templates_to_explicit_locations(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        installed = install_units(
            self.config, home=self.home, paths=paths, enable=False
        )
        self.assertIn(paths.unit_dir / "kp-sync.service", installed)
        self.assertIn(
            paths.applications_dir / "org.keepassxc.KeePassXC.desktop",
            installed,
        )
        self.assertIn(
            paths.autostart_dir / "kp-sync-keepassxc.desktop", installed
        )
        self.assertTrue((paths.unit_dir / "kp-sync@.service").is_file())
        self.assertTrue((paths.unit_dir / "kp-sync-hub.path").is_file())
        for path in installed:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_install_under_a_002_umask_creates_safe_parents(self):
        # REVIEW (2026-12-15): mkdir(parents=True) gave missing parents
        # the umask's mode, group-writable under 002, which the next
        # install then refused.
        os.umask(0o002)
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        for _ in range(2):
            install_units(
                self.config, home=self.home, paths=paths, enable=False
            )
        for directory in (
            self.home / ".config",
            self.home / ".config/systemd",
            self.home / ".local",
            self.home / ".local/share",
        ):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o755)
        for directory in (paths.unit_dir, paths.applications_dir):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_install_enables_only_socket_and_configured_triggers(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        install_units(self.config, paths=paths, runner=runner)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0],
            [
                "systemctl",
                "--user",
                "enable",
                "kp-sync.socket",
                "kp-sync-hub.path",
            ],
        )

    def test_install_refuses_symlink_in_directory_tree_and_destination(self):
        target = self.root / "real"
        target.mkdir()
        symlinked = self.root / "linked"
        symlinked.symlink_to(target, target_is_directory=True)
        paths = InstallPaths(
            symlinked / "units",
            self.home / "apps",
            self.home / "autostart",
        )
        with self.assertRaisesRegex(InstallError, "symlink"):
            install_units(self.config, paths=paths)

        normal = InstallPaths(
            self.home / "units",
            self.home / "apps",
            self.home / "autostart",
        )
        normal.applications_dir.mkdir(parents=True)
        outside = self.root / "outside.desktop"
        outside.write_text("untouched", encoding="utf-8")
        (
            normal.applications_dir / "org.keepassxc.KeePassXC.desktop"
        ).symlink_to(outside)
        with self.assertRaisesRegex(InstallError, "unsafe existing"):
            install_units(self.config, paths=normal)
        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")

    def test_doctor_returns_explicit_results_and_uses_injected_probes(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        program = self.home / "bin/kp-sync"
        program.parent.mkdir()
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        install_units(
            self.config,
            home=self.home,
            paths=paths,
            enable=False,
            executable=str(program),
        )
        key_file = self.home / "data/key.keyx"
        key_file.parent.mkdir()
        key_file.write_bytes(b"fixture")
        config = replace(self.config, key_file=key_file)
        ini = self.home / ".config/keepassxc/keepassxc.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text("[General]\n", encoding="utf-8")
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[0] in {"udevmon", "boundvault"}:
                raise FileNotFoundError(argv[0])
            if argv[0] == "systemctl":
                return subprocess.CompletedProcess(argv, 0, "enabled\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        checks = doctor(
            config,
            home=self.home,
            paths=paths,
            runtime_dir=self.runtime,
            runner=runner,
            socket_probe=lambda path: (True, "protocol version 1"),
            keyring_probe=lambda: (True, "test key"),
            swap_probe=lambda: (True, "no swap"),
        )
        self.assertTrue(all(item.ok for item in checks), checks)
        self.assertIn("socket-protocol", {item.name for item in checks})
        by_name = {item.name: item for item in checks}
        self.assertTrue(by_name["unit:daemon-safety"].ok)
        self.assertTrue(by_name["unit:socket-safety"].ok)
        self.assertIn("keyring-possession", {item.name for item in checks})
        self.assertEqual(sum(call[0] == "systemctl" for call in calls), 2)

    def test_doctor_reports_unusable_baseline_store_names(self):
        config = replace(
            self.config,
            endpoints=(
                EndpointConfig(name="cloud", type="rclone", remote="Drive:"),
            ),
            baseline=self.config.baseline | {"stores": ["cloud", "pendrive"]},
        )
        checks = doctor(
            config,
            home=self.home,
            runtime_dir=self.runtime,
            runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                argv, 0, "", ""
            ),
            socket_probe=lambda path: (True, "protocol version 1"),
            keyring_probe=lambda: (True, "test key"),
            swap_probe=lambda: (True, "no swap"),
        )
        warnings = [
            item for item in checks if item.name.startswith("baseline:")
        ]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].ok)
        self.assertIn(
            "WARNING: baseline store 'pendrive'", warnings[0].message
        )

    def test_doctor_reports_corrupt_pending_state(self):
        from kp_sync.paths import run_dir

        runtime = run_dir(xdg_runtime_dir=self.runtime)
        runtime.mkdir(mode=0o700)
        pending = runtime / "pending.json"
        pending.write_text("{invalid", encoding="utf-8")
        pending.chmod(0o600)
        checks = doctor(
            self.config,
            home=self.home,
            runtime_dir=self.runtime,
            runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                argv, 0, "", ""
            ),
            socket_probe=lambda path: (True, "protocol version 1"),
            keyring_probe=lambda: (True, "test key"),
            swap_probe=lambda: (True, "no swap"),
        )
        check = next(item for item in checks if item.name == "pending-state")
        self.assertFalse(check.ok)
        self.assertIn("pending decisions need repair", check.message)

    def test_doctor_session_self_test_reports_failures_and_is_opt_in(self):
        options = dict(
            home=self.home,
            runtime_dir=self.runtime,
            runner=lambda *args, **kwargs: subprocess.CompletedProcess(
                [], 0, "", ""
            ),
            socket_probe=lambda _: (True, "ok"),
            keyring_probe=lambda: (True, "ok"),
            swap_probe=lambda: (True, "ok"),
        )
        with patch("kp_sync.sessions.diagnostic.self_test") as probe:
            checks = doctor(self.config, **options)
            probe.assert_not_called()
            self.assertNotIn(
                "session:self-test", {item.name for item in checks}
            )
            checks = doctor(self.config, self_test=True, **options)
            self.assertTrue(
                next(
                    item for item in checks if item.name == "session:self-test"
                ).ok
            )
            probe.side_effect = RuntimeError("synthetic round trip failure")
            checks = doctor(self.config, self_test=True, **options)
            failed = next(
                item for item in checks if item.name == "session:self-test"
            )
            self.assertFalse(failed.ok)
            self.assertIn("synthetic round trip failure", failed.message)

    def test_doctor_reads_history_stores_only_when_asked(self):
        options = dict(
            home=self.home,
            runtime_dir=self.runtime,
            runner=lambda *args, **kwargs: subprocess.CompletedProcess(
                [], 0, "", ""
            ),
            socket_probe=lambda _: (True, "ok"),
            keyring_probe=lambda: (True, "ok"),
            swap_probe=lambda: (True, "ok"),
        )
        with patch(
            "kp_sync.history_command.history_store_checks",
            return_value=[("history:cloud", False, "another database")],
        ) as stores:
            checks = doctor(self.config, **options)
            stores.assert_not_called()
            checks = doctor(self.config, history=True, **options)
            stores.assert_called_once()
            failed = next(
                item for item in checks if item.name == "history:cloud"
            )
            self.assertFalse(failed.ok)

    def test_doctor_rejects_service_without_shared_keyring_mode(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        install_units(self.config, home=self.home, paths=paths, enable=False)
        service = paths.unit_dir / "kp-sync.service"
        service.write_text(
            service.read_text(encoding="utf-8").replace(
                "KeyringMode=shared\n", ""
            ),
            encoding="utf-8",
        )
        checks = doctor(
            self.config,
            home=self.home,
            paths=paths,
            runtime_dir=self.runtime,
            runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                argv, 0, "enabled\n", ""
            ),
            socket_probe=lambda path: (True, "protocol version 1"),
            keyring_probe=lambda: (True, "test key"),
            swap_probe=lambda: (True, "no swap"),
        )
        by_name = {item.name: item for item in checks}
        self.assertFalse(by_name["unit:daemon-safety"].ok)
        self.assertIn(
            "KeyringMode=shared", by_name["unit:daemon-safety"].message
        )

    def test_doctor_reports_bad_reload_key_and_unencrypted_hub(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        install_units(self.config, home=self.home, paths=paths, enable=False)
        ini = self.home / ".config/keepassxc/keepassxc.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text(
            "[General]\nAutoReloadOnChange=false\n", encoding="utf-8"
        )
        checks = doctor(
            replace(self.config, require_encrypted=True),
            home=self.home,
            paths=paths,
            runtime_dir=self.runtime,
            runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                argv, 0, "enabled\n", ""
            ),
            socket_probe=lambda path: (False, "no response"),
            keyring_probe=lambda: (False, "EACCES"),
            swap_probe=lambda: (False, "/dev/sda2"),
            encrypted_hub_probe=lambda config: (False, "not dm-crypt"),
        )
        by_name = {item.name: item for item in checks}
        self.assertFalse(by_name["keepassxc-reload"].ok)
        self.assertIn("reload", by_name["keepassxc-reload"].message)
        self.assertFalse(by_name["encrypted-hub"].ok)
        self.assertFalse(by_name["encrypted-swap"].ok)
        self.assertFalse(by_name["keyring-possession"].ok)
        self.assertFalse(by_name["socket-protocol"].ok)

    def test_doctor_key_file_check_without_a_key_file(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )

        def key_check(config):
            checks = doctor(
                config,
                home=self.home,
                paths=paths,
                runtime_dir=self.runtime,
                runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                    argv, 0, "enabled\n", ""
                ),
                socket_probe=lambda path: (False, "no response"),
                keyring_probe=lambda: (False, "EACCES"),
                swap_probe=lambda: (True, ""),
                encrypted_hub_probe=lambda config: (True, ""),
            )
            return {item.name: item for item in checks}["key-file"]

        missing = key_check(
            replace(self.config, key_file=self.home / "absent.keyx")
        )
        self.assertFalse(missing.ok)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}):
            away = key_check(
                replace(
                    self.config,
                    key_file=Path(self.runtime, "boundvault/kp/pass.key"),
                )
            )
        self.assertTrue(away.ok)
        self.assertIn("comes with a key drive; plug it in", away.message)
        # With a drive in, its absence is a fault.
        with (
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}),
            patch("kp_sync.drives.list_drives", return_value=["a drive"]),
        ):
            absent = key_check(
                replace(
                    self.config,
                    key_file=Path(self.runtime, "boundvault/kp/pass.key"),
                )
            )
        self.assertFalse(absent.ok)
        self.assertIn("see boundvault status", absent.message)
        none = key_check(replace(self.config, key_file=None))
        self.assertTrue(none.ok)
        self.assertIn("password alone", none.message)

    def test_doctor_reads_keepassxc_setting_under_xdg_config_home(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        install_units(self.config, home=self.home, paths=paths, enable=False)
        config_home = self.home / "custom-config"
        ini = config_home / "keepassxc/keepassxc.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text("[General]\nAutoReloadOnChange=true\n")

        def run(environ):
            checks = doctor(
                self.config,
                home=self.home,
                paths=paths,
                runtime_dir=self.runtime,
                runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                    argv, 0, "enabled\n", ""
                ),
                socket_probe=lambda path: (True, "protocol version 1"),
                keyring_probe=lambda: (True, "ok"),
                swap_probe=lambda: (True, "none"),
                environ=environ,
            )
            return {item.name: item for item in checks}["keepassxc-reload"]

        self.assertTrue(run({"XDG_CONFIG_HOME": str(config_home)}).ok)
        # Without it the native file is missing, so nothing is verified.
        self.assertFalse(run({}).ok)

    def test_doctor_checks_rclone_remote_and_its_database_probe(self):
        config = replace(
            self.config,
            endpoints=(
                self.config.endpoints
                + (EndpointConfig("cloud", "rclone", remote="Drive"),)
            ),
        )
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        install_units(config, home=self.home, paths=paths, enable=False)
        (self.home / ".config/keepassxc").mkdir(parents=True)
        (self.home / ".config/keepassxc/keepassxc.ini").write_text(
            "[General]\nAutoReloadOnChange=true\n", encoding="utf-8"
        )

        calls = []
        locked = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "systemctl":
                return subprocess.CompletedProcess(argv, 0, "enabled\n", "")
            if argv[0] == "rclone":
                # An import or drain must not get in while rclone runs.
                try:
                    with file_lock(
                        run_dir(None, xdg_runtime_dir=self.runtime)
                        / "rclone-credentials.lock",
                        0,
                    ):
                        locked.append(False)
                except LockTimeout:
                    locked.append(True)
            if argv[1:2] == ["listremotes"]:
                return subprocess.CompletedProcess(argv, 0, "Drive:\n", "")
            if "lsjson" in argv:
                return subprocess.CompletedProcess(argv, 0, "[]\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        external = self.root / "rclone.conf"
        external.write_text("[Drive]\n", encoding="utf-8")
        for remote in ("Drive", "Drive:", "Drive:kp", "Drive:kp/"):
            with self.subTest(remote=remote):
                calls.clear()
                configured = replace(
                    config,
                    db_name="vault.kdbx",
                    endpoints=(
                        EndpointConfig(
                            "cloud",
                            "rclone",
                            remote=remote,
                            rclone_config=self.root / "rclone.conf",
                        ),
                    ),
                )
                checks = doctor(
                    configured,
                    home=self.home,
                    paths=paths,
                    runtime_dir=self.runtime,
                    runner=runner,
                    socket_probe=lambda path: (True, "protocol version 1"),
                    keyring_probe=lambda: (True, "ok"),
                    swap_probe=lambda: (True, "none"),
                )
                self.assertTrue(
                    next(
                        item for item in checks if item.name == "rclone:cloud"
                    ).ok
                )
                # The reach check runs after a working probe; this
                # remote has no type, so it is reported as skipped.
                self.assertIn(
                    "reach check skipped",
                    next(
                        item for item in checks if item.name == "reach:cloud"
                    ).message,
                )
                # An empty listing: installed by the next sync.
                self.assertIn(
                    "WARNING: no vault.kdbx in",
                    next(
                        item for item in checks if item.name == "rclone:cloud"
                    ).message,
                )
                root = "Drive:kp" if "kp" in remote else "Drive:"
                self.assertIn(
                    [
                        "rclone",
                        "lsjson",
                        "--hash",
                        "-R",
                        "--files-only",
                        "--max-depth",
                        "1",
                        "--include",
                        "/vault.kdbx",
                        root,
                        "--config",
                        str(
                            run_dir(None, xdg_runtime_dir=self.runtime)
                            / "rclone/cloud.conf"
                        ),
                    ],
                    calls,
                )
        self.assertEqual(external.read_text(encoding="utf-8"), "[Drive]\n")
        self.assertTrue(locked)
        self.assertTrue(all(locked))

    def test_doctor_tells_a_missing_remote_folder_from_an_empty_one(self):
        paths = InstallPaths(
            self.home / ".config/systemd/user",
            self.home / ".local/share/applications",
            self.home / ".config/autostart",
        )
        listing = {}

        def runner(argv, **kwargs):
            if argv[0] == "systemctl":
                return subprocess.CompletedProcess(argv, 0, "enabled\n", "")
            if argv[1:2] == ["listremotes"]:
                return subprocess.CompletedProcess(argv, 0, "Drive:\n", "")
            if "lsjson" in argv:
                return subprocess.CompletedProcess(
                    argv, listing["status"], listing["output"], ""
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        database = json.dumps(
            [{"Path": "pass.kdbx", "Name": "pass.kdbx", "Size": 1}]
        )
        for status, output, ok, text in (
            (0, database, True, "its database probe work"),
            (0, "[]", True, "a sync installs the current version there once"),
            (3, "", False, "`rclone mkdir Drive:kp-wrok`"),
            (5, "", False, "remote probe failed"),
        ):
            with self.subTest(status=status, output=output):
                listing.update(status=status, output=output)
                configured = replace(
                    self.config,
                    endpoints=(
                        EndpointConfig(
                            "cloud", "rclone", remote="Drive:kp-wrok"
                        ),
                    ),
                )
                checks = doctor(
                    configured,
                    home=self.home,
                    paths=paths,
                    runtime_dir=self.runtime,
                    runner=runner,
                    socket_probe=lambda path: (True, "protocol version 1"),
                    keyring_probe=lambda: (True, "ok"),
                    swap_probe=lambda: (True, "none"),
                )
                check = next(
                    item for item in checks if item.name == "rclone:cloud"
                )
                self.assertEqual(check.ok, ok, check.message)
                self.assertIn(text, check.message)
                # No reach check after a failed probe.
                self.assertEqual(
                    any(item.name == "reach:cloud" for item in checks), ok
                )

    def test_doctor_warns_of_access_to_the_whole_google_drive(self):
        external = self.root / "scope.conf"
        plain = self.root / "xdg/rclone/rclone.conf"
        plain.parent.mkdir(parents=True)

        def runner(argv, **kwargs):
            output = "Drive:\n" if argv[1:2] == ["listremotes"] else "[]"
            return subprocess.CompletedProcess(argv, 0, output, "")

        secret = "client_secret = 100%hidden\ntoken = {hidden}\n"
        remote = "[other]\ntype = drive\nscope = drive\n[Drive]\n" + secret
        for text, whole in (
            (remote + "type = drive\nscope = drive\n", True),
            (remote + "type = drive\n", True),  # rclone's default
            (remote + "type = drive\nscope =\n", True),
            (remote + "type = drive\nscope = drive.file,drive\n", True),
            (remote + "type = drive\nscope = drive.file\n", False),
            (remote + "type = drive\nscope = drive.readonly\n", False),
            (remote + "type = dropbox\nscope = drive\n", False),
            ("# Encrypted rclone\n\nRCLONE_ENCRYPT_V0:\nhidden\n", False),
        ):
            for path, usual in (
                (external, plain),
                (None, plain),
                (None, self.root / ".rclone.conf"),
            ):
                with self.subTest(text=text, path=path, usual=usual):
                    plain.unlink(missing_ok=True)
                    (path or usual).write_text(text)
                    configured = replace(
                        self.config,
                        endpoints=(
                            EndpointConfig(
                                "cloud",
                                "rclone",
                                remote="Drive:kp",
                                rclone_config=path,
                                reach_check=False,
                            ),
                        ),
                    )
                    errors = io.StringIO()
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "XDG_CONFIG_HOME": str(self.root / "xdg"),
                                "HOME": str(self.root),
                            },
                        ),
                        contextlib.redirect_stderr(errors),
                    ):
                        os.environ.pop("RCLONE_CONFIG", None)
                        checks = _rclone_checks(
                            configured, runner, self.runtime
                        )
                    found = [c for c in checks if c.name.endswith(":scope")]
                    self.assertEqual(bool(found), whole)
                    self.assertTrue(all(c.ok for c in checks), checks)
                    if whole:
                        self.assertIn("WARNING", found[0].message)
                    self.assertNotIn("hidden", f"{checks}{errors.getvalue()}")

    def test_doctor_reports_unpublished_rclone_credentials(self):
        configured = replace(
            self.config,
            endpoints=(
                EndpointConfig(
                    "cloud",
                    "rclone",
                    remote="Drive",
                    rclone_config=self.root / "missing.conf",
                ),
            ),
        )
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        checks = _rclone_checks(configured, runner, self.runtime)
        self.assertIn("unavailable", checks[0].message)
        self.assertEqual(calls, [])

    def test_doctor_diagnostic_key_can_be_revoked_and_expires_if_interrupted(
        self,
    ):
        from linux_keyctl import (
            KEY_POS_SETATTR,
            KEY_SPEC_SESSION_KEYRING,
            KEY_SPEC_USER_KEYRING,
        )

        keyring = FakeKeyring()
        keyring.permissions = KEY_POS_SETATTR
        calls = []

        def possessed(name):
            def call(*args):
                calls.append(name)
                if name != "link" and "link" not in calls:
                    # As the kernel, where nothing else made the link.
                    raise PermissionError(errno.EACCES, "Permission denied")
                return getattr(keyring, name)(*args)

            return call

        def runner(argv, **kwargs):
            self.assertIn("--property=KeyringMode=shared", argv)
            return subprocess.CompletedProcess(argv, 0, keyring.value, b"")

        with contextlib.ExitStack() as stack:
            for name in (
                "link",
                "add_key",
                "set_perm",
                "set_timeout",
                "revoke",
            ):
                stack.enter_context(
                    patch(f"linux_keyctl.{name}", possessed(name))
                )
            ok, detail = _diagnostic_keyring_probe(runner)()
        self.assertTrue(ok, detail)
        self.assertEqual(
            keyring.linked, (KEY_SPEC_USER_KEYRING, KEY_SPEC_SESSION_KEYRING)
        )
        self.assertEqual(calls[:2], ["link", "add_key"])
        self.assertTrue(keyring.revoked)
        self.assertEqual(keyring.timeout, 60)

    def test_doctor_adds_no_diagnostic_key_without_the_keyring_link(self):
        keyring = FakeKeyring()
        keyring.link_error = errno.EACCES
        runner = Mock()
        with (
            patch("linux_keyctl.link", keyring.link),
            patch("linux_keyctl.add_key") as add_key,
            self.assertRaisesRegex(CredentialError, "cannot link"),
        ):
            _diagnostic_keyring_probe(runner)()
        add_key.assert_not_called()
        runner.assert_not_called()


class IntegrationProfileCheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.profiles = self.home / ".config/kp-sync"
        self.profiles.mkdir(parents=True)
        (self.profiles / "alpha.toml").write_text("")
        self.run_directory = self.home / "run/kp-sync-alpha"
        self.config = replace(
            load_config(
                profile="alpha",
                environ={"HOME": str(self.home), "XDG_RUNTIME_DIR": "/run"},
            ),
            access={"db_path": "/kp/pass.kdbx"},
        )
        self.actions = []

    def check(self):
        from kp_sync.integration import integration_check

        return integration_check(
            self.config,
            home=self.home,
            config_home=self.home / ".config",
            run_directory=self.run_directory,
            udevmon_actions=self.actions,
        )

    def udevmon(self, *runs, dropin=None):
        self.actions = [
            udevmon_action(f"a{index}", run, dropin=dropin)
            for index, run in enumerate(runs)
        ]

    def kp_access(self, command, db_path):
        path = self.home / ".config/kp-access/config.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"[owner]\nfile-op-cmd = {command}\ndb-path = {db_path}\n"
        )

    def test_nothing_configured_is_fine(self):
        check = self.check()
        self.assertTrue(check.ok, check.message)

    def test_udevmon_calls_must_select_an_existing_profile(self):
        self.udevmon(
            ["kp-sync", "--profile", "alpha", "drive-sync", "up"],
            ["rclone-config", "up"],
        )
        self.assertTrue(self.check().ok)
        self.udevmon(
            ["kp-sync", "drive-sync", "up"],
            ["/opt/bin/kp-sync", "--profile", "laptop", "drive-sync", "down"],
        )
        check = self.check()
        self.assertFalse(check.ok)
        self.assertIn("'a0' runs kp-sync without --profile", check.message)
        self.assertIn("names profile 'laptop'", check.message)
        (self.profiles / "config.toml").write_text("")
        self.assertNotIn("without --profile", self.check().message)

    def test_udevmon_actions_name_their_drop_in(self):
        self.udevmon(
            ["kp-sync", "--profile", "old", "drive-sync", "up"],
            dropin="50-kp-sync",
        )
        check = self.check()
        self.assertFalse(check.ok)
        self.assertIn("'a0' (50-kp-sync) names profile 'old'", check.message)
        self.udevmon(
            ["kp-sync", "--profile", "alpha", "drive-sync", "up"],
            ["kp-sync", "--profile", "alpha", "drive-sync", "down"],
        )
        check = self.check()
        self.assertTrue(check.ok, check.message)
        self.assertIn("2 kp-sync call(s)", check.message)
        self.actions = None  # udevmon could not list them
        self.assertTrue(self.check().ok)

    def test_kp_access_still_in_use_is_reported_with_the_migration(self):
        self.kp_access("echo unrelated", "/x")
        self.assertTrue(self.check().ok)
        self.kp_access(
            "kp-sync --profile alpha access-op",
            self.run_directory / "staging/pass.kdbx",
        )
        check = self.check()
        self.assertFalse(check.ok)
        self.assertIn("access-op command was removed", check.message)
        self.assertIn("Migration from kp-access", check.message)
        self.kp_access("echo unrelated", "/x")
        self.config = replace(self.config, ignored_access_owners=True)
        check = self.check()
        self.assertFalse(check.ok)
        self.assertIn("[access_owners] is ignored", check.message)


class DoctorLineTest(unittest.TestCase):
    def test_a_warning_is_labelled_once(self):
        from kp_sync.cli import _doctor_line
        from kp_sync.integration import Check

        self.assertEqual(
            _doctor_line(Check("apps:x", True, "WARNING: two profiles")),
            "apps:x: WARNING: two profiles",
        )
        self.assertEqual(_doctor_line(Check("a", True, "fine")), "a: OK: fine")
        self.assertEqual(
            _doctor_line(Check("a", False, "broken")), "a: ERROR: broken"
        )


class AppDiscoveryDoctorTest(unittest.TestCase):
    def test_two_profiles_following_one_keepassxc_are_warned(self):
        from kp_sync.integration import app_discovery_checks

        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            profiles = home / ".config/kp-sync"
            profiles.mkdir(parents=True)
            self.assertEqual(app_discovery_checks(home), [])
            (profiles / "alpha.toml").write_text("")
            (profiles / "test.toml").write_text("")
            (profiles / "broken.toml").write_text("not = [toml")
            (check,) = app_discovery_checks(home)
            self.assertTrue(check.ok)
            self.assertEqual(check.name, "apps:keepassxc")
            self.assertIn("profiles alpha, test", check.message)
            self.assertIn("discover = false", check.message)
            (profiles / "test.toml").write_text(
                "[apps.keepassxc]\ndiscover = false\n"
            )
            self.assertEqual(app_discovery_checks(home), [])


class UdevmonDoctorTest(unittest.TestCase):
    PROGRAM = "/opt/kp/bin/kp-sync"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".config/kp-sync").mkdir(parents=True)
        (self.home / ".config/kp-sync/alpha.toml").write_text("")
        self.config = load_config(
            profile="alpha",
            environ={"HOME": str(self.home), "XDG_RUNTIME_DIR": "/run"},
        )
        self.udevmon = FakeUdevmon()
        run = [self.PROGRAM, "--profile", "alpha", "drive-sync"]
        self.udevmon.devices = [udevmon_device("key-daily", "S1", "U-1")]
        self.udevmon.actions = [
            udevmon_action("keepass-up", run + ["up"]),
            udevmon_action("keepass-down", run + ["down"]),
            udevmon_action("other", ["/usr/bin/true"], tags=("x",)),
        ]

    def checks(self):
        from kp_sync.integration import udevmon_checks

        found, actions = udevmon_checks(
            self.config, self.udevmon, executable=self.PROGRAM
        )
        return {check.name: check for check in found}, actions

    def test_everything_fine(self):
        checks, actions = self.checks()
        self.assertTrue(all(c.ok for c in checks.values()), checks)
        self.assertEqual(
            set(checks),
            {
                "udevmon",
                "udevmon:config",
                "udevmon:programs",
                "udevmon:daemon",
                "udevmon:results",
            },
        )
        self.assertEqual(len(actions), 3)
        self.assertEqual(self.udevmon.edits(), [])

    def test_an_unmarked_drop_in_is_reported(self):
        # udevmon's request (2026-12-11): its editor leaves kp-sync's
        # drop-in alone only when its first line names kp-sync.
        drop_in = {
            "file": "/c/config.d/50-kp-sync.toml",
            "dropin": "50-kp-sync",
        }
        self.udevmon.check["files"] = [dict(drop_in, owner=None)]
        checks, _ = self.checks()
        self.assertNotIn("udevmon:owner", checks, "udevmon cannot say")
        self.udevmon.features.append("dropin-owner")
        checks, _ = self.checks()
        self.assertFalse(checks["udevmon:owner"].ok)
        self.assertIn(
            "run udevmon files own 50-kp-sync kp-sync",
            checks["udevmon:owner"].message,
        )
        # With boundvault, drive-setup would not mark udevmon's file.
        self.assertNotIn("drive-setup", checks["udevmon:owner"].message)
        self.udevmon.check["files"] = [dict(drop_in, owner="kp-sync")]
        checks, _ = self.checks()
        self.assertNotIn("udevmon:owner", checks)
        self.udevmon.check["files"] = []  # no drop-in: nothing to mark
        checks, _ = self.checks()
        self.assertNotIn("udevmon:owner", checks)
        self.assertEqual(self.udevmon.edits(), [])

    def test_not_installed_is_fine_and_too_old_fails(self):
        self.udevmon.installed = False
        checks, actions = self.checks()
        self.assertEqual(list(checks), ["udevmon"])
        self.assertTrue(checks["udevmon"].ok)
        self.assertEqual(actions, [])  # known: there are none
        self.udevmon.installed = True
        self.udevmon.json_version = False
        self.udevmon.version = "0.7.0"
        checks, actions = self.checks()
        self.assertFalse(checks["udevmon"].ok)
        self.assertIn("found 0.7.0", checks["udevmon"].message)
        self.assertIn("upgrade udevmon", checks["udevmon"].message)
        self.assertIsNone(actions)

    def test_configuration_errors_and_kp_sync_warnings(self):
        self.udevmon.check = {
            "ok": True,
            "errors": [],
            "warnings": [
                "action 'keepass-up' has a weak match",
                "device 'unrelated' is weak",
            ],
        }
        checks, _ = self.checks()
        self.assertTrue(checks["udevmon:config"].ok)
        self.assertIn("'keepass-up'", checks["udevmon:config"].message)
        self.assertNotIn("unrelated", checks["udevmon:config"].message)
        self.udevmon.check = {"ok": False, "errors": ["bad TOML"]}
        checks, _ = self.checks()
        self.assertFalse(checks["udevmon:config"].ok)
        self.assertIn("bad TOML", checks["udevmon:config"].message)

    def test_warnings_by_source_with_check_json_findings(self):
        # udevmon 0.10.0: each finding names its entries and files.
        self.udevmon.features.append("check-json-findings")

        def subject(name, dropin):
            return {"kind": "device", "name": name, "dropin": dropin}

        self.udevmon.check = {
            "ok": True,
            "errors": [],
            "warnings": ["mine", "theirs", "both"],
            "findings": [
                {
                    "level": "warning",
                    "message": "device 'x' is weak",
                    "subjects": [subject("x", "50-kp-sync")],
                },
                {
                    # Names a kp-sync action, but is about another file.
                    "level": "warning",
                    "message": "device 'other' overlaps 'keepass-up'",
                    "subjects": [subject("other", "60-other")],
                },
                {
                    "level": "warning",
                    "message": "devices 'a' and 'x' overlap",
                    "subjects": [
                        subject("a", None),
                        subject("x", "50-kp-sync"),
                    ],
                },
                {
                    "level": "note",
                    "message": "note about 'x'",
                    "subjects": [subject("x", "50-kp-sync")],
                },
            ],
        }
        checks, _ = self.checks()
        message = checks["udevmon:config"].message
        self.assertIn("device 'x' is weak", message)
        self.assertIn("devices 'a' and 'x' overlap", message)
        self.assertNotIn("'other'", message)
        self.assertNotIn("note about", message)

    def test_programs(self):
        self.udevmon.actions[0]["program"] = None
        self.udevmon.actions[0]["program_lookup"] = "PATH"
        self.udevmon.actions[1]["program"] = "/old/kp-sync"
        checks, _ = self.checks()
        message = checks["udevmon:programs"].message
        self.assertFalse(checks["udevmon:programs"].ok)
        self.assertIn("'keepass-up': udevmon cannot find", message)
        self.assertIn("'keepass-down' runs /old/kp-sync", message)

    def test_daemon_not_running_or_old(self):
        self.udevmon.running = False
        checks, _ = self.checks()
        self.assertFalse(checks["udevmon:daemon"].ok)
        self.assertIn("not running", checks["udevmon:daemon"].message)
        self.udevmon.running = True
        self.udevmon.daemon_version = "0.8.0"
        checks, _ = self.checks()
        self.assertFalse(checks["udevmon:daemon"].ok)
        self.assertIn("restart udevmon", checks["udevmon:daemon"].message)

    def test_last_results(self):
        self.udevmon.results = [
            {
                "action": "keepass-up",
                "status": 1,
                "failure": None,
                "output": ["ERROR: drive refused"],
                "time": 1700000000,
            },
            {"action": "other", "status": 1, "failure": None},
            {"action": "keepass-down", "status": 0, "failure": None},
        ]
        checks, _ = self.checks()
        message = checks["udevmon:results"].message
        self.assertFalse(checks["udevmon:results"].ok)
        self.assertIn("'keepass-up' exited with status 1", message)
        self.assertIn("ERROR: drive refused", message)
        self.assertNotIn("'other'", message)

    def test_no_actions_for_this_profile(self):
        self.udevmon.actions = self.udevmon.actions[2:]
        self.udevmon.running = False
        checks, _ = self.checks()
        self.assertEqual(set(checks), {"udevmon", "udevmon:config"})


if __name__ == "__main__":
    unittest.main()
