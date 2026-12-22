# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Review findings: configuration, installed units and dialogs."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kp_sync.config import ConfigError, load_config, require_encrypted_hub
from kp_sync.integration import (
    InstallError,
    InstallPaths,
    _swap_encryption,
    integration_check,
    render_units,
    uninstall_files,
)
from kp_sync.ui.base import UIUnavailable
from kp_sync.ui.gui import CustomCommandUI, ZenityUI


class Temporary(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def load(self, text):
        path = self.root / "config.toml"
        path.write_text(text, encoding="utf-8")
        return load_config(
            path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.root),
            },
        )


class ConfigSafetyTest(Temporary):
    def test_relative_paths_are_refused(self):
        endpoint = '[[endpoints]]\nname = "a"\n'
        cases = {
            "hub": 'hub = "data/pass.kdbx"',
            "key_file": 'key_file = "pass.keyx"',
            r"endpoints\[0\].path": endpoint + 'type = "file"\npath = "c"',
            r"endpoints\[0\].rclone_config": endpoint
            + 'type = "rclone"\nremote = "D:"\nrclone_config = "r.conf"',
        }
        for name, text in cases.items():
            with (
                self.subTest(name),
                self.assertRaisesRegex(ConfigError, name + ".*absolute"),
            ):
                self.load(text)

    def test_unusable_paths_are_configuration_errors(self):
        for text in (
            'hub = "~no-such-user-here/pass.kdbx"',
            'hub = "/run/a\\u0000b"',
            'key_file = "/run/a\\nb"',
        ):
            with (
                self.subTest(text),
                self.assertRaisesRegex(ConfigError, "hub|key_file"),
            ):
                self.load(text)

    def test_zero_is_refused_where_it_means_never_or_at_once(self):
        # keyctl_set_timeout(0) removes the expiry.
        for section, key in (
            ("credentials", "cache_timeout"),
            ("ui", "dialog_timeout"),
            ("sessions", "session_key_ttl"),
            ("daemon", "access_lease_ttl"),
            ("daemon", "idle_sync_interval"),
        ):
            with (
                self.subTest(key),
                self.assertRaisesRegex(ConfigError, f"{key} must be at least"),
            ):
                self.load(f"[{section}]\n{key} = 0\n")
        config = self.load("[daemon]\npoll_interval = 0\nidle_exit = 0\n")
        self.assertEqual(config.daemon["poll_interval"], 0)

    def test_the_settings_page_has_the_same_minimums(self):
        from kp_sync.gui.settings import SCALARS

        for section, settings in SCALARS.items():
            for setting in settings:
                if setting.kind != "int" or setting.minimum is None:
                    continue
                with self.subTest(section=section, key=setting.key):
                    text = f"[{section}]\n{setting.key} = "
                    self.load(f"{text}{setting.minimum}\n")
                    with self.assertRaises(ConfigError):
                        self.load(f"{text}{setting.minimum - 1}\n")

    def file(self, name, extra=""):
        return (
            f'[[endpoints]]\nname = "{name}"\ntype = "file"\n'
            f'path = "/copies/{name}.kdbx"\n{extra}\n'
        )

    def test_two_endpoints_cannot_be_one_copy(self):
        same = 'identity = "file:x"'
        with self.assertRaisesRegex(ConfigError, "a and b are the same copy"):
            self.load(self.file("a", same) + self.file("b", same))
        with self.assertRaisesRegex(ConfigError, "'file:a'"):
            self.load(self.file("a") + self.file("b", 'identity = "file:a"'))
        cloud = '[[endpoints]]\nname = "{}"\ntype = "rclone"\nremote = "D:"\n'
        with self.assertRaisesRegex(ConfigError, "'cloud:D:'"):
            self.load(cloud.format("one") + cloud.format("two"))
        config = self.load(
            self.file("a", same) + self.file("b", same + "\nenabled = false")
        )
        self.assertEqual(len(config.endpoints), 2)

    def test_reserved_identities_and_the_hub_as_endpoint_are_refused(self):
        for prefix in ("hub", "session"):
            with self.assertRaisesRegex(ConfigError, "reserved"):
                self.load(self.file("a", f'identity = "{prefix}:x"'))
        with self.assertRaisesRegex(ConfigError, "the hub itself"):
            self.load('hub = "/copies/a.kdbx"\n' + self.file("a"))

    def test_idle_sync_belongs_to_the_daemon_table(self):
        config = self.load("hub_persistent = true\nrequire_encrypted = false")
        self.assertTrue(config.daemon["idle_sync"])
        self.assertNotIn("idle_sync", config.sessions)
        self.assertNotIn("idle_sync", config.credentials)


class EncryptionTest(Temporary):
    def runner(self, source, devices, calls=None):
        def run(argv, **kwargs):
            if calls is not None:
                calls.append(argv)
            if argv[0] == "findmnt":
                target = Path(argv[-1])
                if not target.exists():
                    raise subprocess.CalledProcessError(1, argv)
                return SimpleNamespace(stdout=source + "\n", returncode=0)
            if argv[0] == "zfs":
                return SimpleNamespace(
                    stdout="aes-256-gcm\navailable\n", returncode=0
                )
            return SimpleNamespace(
                stdout=json.dumps({"blockdevices": devices}), returncode=0
            )

        return run

    CRYPT = {"type": "crypt", "children": [{"type": "part"}]}
    PLAIN = {"type": "part", "children": [{"type": "disk"}]}

    def test_a_hub_not_yet_created_is_judged_by_its_folder(self):
        calls = []
        require_encrypted_hub(
            self.root / "new" / "pass.kdbx",
            runner=self.runner("ext4 /dev/dm-1", [self.CRYPT], calls),
        )
        self.assertEqual(calls[0][-1], str(self.root))

    def test_every_device_below_must_be_encrypted(self):
        volume = {"type": "lvm", "children": [self.CRYPT, self.CRYPT]}
        run = self.runner("ext4 /dev/dm-1", [volume])
        require_encrypted_hub(self.root, runner=run)
        for devices in (
            [{"type": "lvm", "children": [self.CRYPT, self.PLAIN]}],
            [self.PLAIN],
            [],
        ):
            with (
                self.subTest(devices),
                self.assertRaisesRegex(ConfigError, "not on a dm-crypt"),
            ):
                require_encrypted_hub(
                    self.root, runner=self.runner("ext4 /dev/dm-1", devices)
                )

    def test_mount_sources_are_unescaped_and_lose_their_subfolder(self):
        calls = []
        run = self.runner(r"zfs pool/my\x20home[/kp]", [], calls)
        require_encrypted_hub(self.root, runner=run)
        self.assertEqual(calls[1][-1], "pool/my home")

    def test_swap_partly_on_a_plain_disk_is_not_encrypted(self):
        swaps = "Filename Type\n/dev/dm-2 partition\n"
        with patch.object(Path, "read_text", return_value=swaps):
            for below, expected in (
                ([self.CRYPT], True),
                ([self.CRYPT, self.PLAIN], False),
            ):
                run = self.runner("", [{"type": "lvm", "children": below}])
                self.assertEqual(_swap_encryption(run)[0], expected)


class InstalledFilesTest(Temporary):
    def test_the_path_unit_names_the_hub_as_systemd_reads_it(self):
        # systemd undoes no escapes there: a "\x20" is four characters.
        config = self.load('hub = "/run/my kp/100%/a\\\\b.kdbx"')
        unit = render_units(config)["kp-sync-hub.path"]
        self.assertIn("\nPathChanged=/run/my kp/100%%/a\\b.kdbx\n", unit)

    def test_a_damaged_unit_is_an_install_error(self):
        config = self.load("")
        units = self.root / "units"
        units.mkdir(mode=0o700)
        paths = InstallPaths(units, self.root / "apps", self.root / "auto")
        unit = units / "kp-sync.service"
        for content in (b"ExecStart='kp-sync daemon\n", b"\xff\xfe"):
            unit.write_bytes(content)
            unit.chmod(0o600)
            with self.subTest(content), self.assertRaises(InstallError):
                uninstall_files(config, paths=paths)

    def test_any_kp_access_file_is_checked(self):
        folder = self.root / "kp-access"
        folder.mkdir()
        for content, expected in (
            (b"[owner]\nfile-op-cmd = kp-sync access-op %h\n", "was removed"),
            (b"[owner]\nfile-op-cmd = \xff\n", "cannot read"),
        ):
            (folder / "config.ini").write_bytes(content)
            check = integration_check(
                self.load(""),
                home=self.root,
                config_home=self.root,
                run_directory=self.root,
            )
            with self.subTest(expected):
                self.assertFalse(check.ok)
                self.assertIn(expected, check.message)


class ZenityTest(unittest.TestCase):
    PROMPT = "Merge a_b & <c> of C:\\new?"
    MARKUP = "Merge a_b &amp; &lt;c&gt; of C:\\\\new?"

    def ask(self, method, *args, returncode=0, stdout="x\n", stderr=""):
        result = SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )
        with patch(
            "kp_sync.ui.gui.subprocess.run", return_value=result
        ) as run:
            answer = getattr(ZenityUI(), method)(self.PROMPT, *args)
        return answer, run.call_args.args[0]

    def test_text_is_quoted_as_markup(self):
        for method, args in (
            ("confirm", ()),
            ("warn", ()),
            ("choose", (("x", "y"),)),
        ):
            _, argv = self.ask(method, *args)
            with self.subTest(method):
                self.assertEqual(argv[argv.index("--text") + 1], self.MARKUP)

    def test_the_password_window_shows_its_prompt(self):
        answer, argv = self.ask("password", stdout="a|b\\c \n")
        self.assertEqual(answer, "a|b\\c ")
        self.assertIn("--hide-text", argv)
        self.assertNotIn("--password", argv)
        self.assertEqual(
            argv[argv.index("--text") + 1],
            "Merge a__b & <c> of C:\\\\new?",
        )

    def test_the_other_zenity_windows_quote_their_text(self):
        from kp_sync.daemon.rescue import RescueCoordinator
        from kp_sync.ui.progress import SyncProgress

        argv, _ = SyncProgress(enabled=True)._command(self.PROMPT)
        self.assertIn("--text=" + self.MARKUP, argv)
        rescue = RescueCoordinator.__new__(RescueCoordinator)
        rescue.config = SimpleNamespace(ui={"gui": "zenity"})
        rescue.environ = {"DISPLAY": ":0"}
        with patch("kp_sync.daemon.rescue.subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertTrue(rescue._desktop_prompt(self.PROMPT, 5))
        self.assertIn(self.MARKUP, run.call_args.args[0])

    def test_no_display_is_not_the_answer_no(self):
        with self.assertRaisesRegex(UIUnavailable, "display"):
            self.ask(
                "confirm",
                returncode=1,
                stderr="Gtk-WARNING **: Failed to open display\n",
            )
        answer, _ = self.ask(
            "confirm", returncode=1, stderr="Gtk-WARNING **: a theme\n"
        )
        self.assertIs(answer, False)

    def test_an_undecodable_answer_is_a_failed_dialog(self):
        ui = CustomCommandUI(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'\"\\xe9\"')",
            ]
        )
        with self.assertRaises(UIUnavailable) as caught:
            ui.file_path("Key file")
        self.assertIsNone(caught.exception.__cause__)


class HelperImportTest(Temporary):
    def test_helpers_ignore_modules_in_the_current_directory(self):
        from kp_sync.ui.qt import helper_command

        (self.root / "json.py").write_text("raise SystemExit('planted')\n")
        package = self.root / "kp_sync"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text("raise SystemExit('planted')\n")
        source = Path(__file__).resolve().parent.parent / "src"
        result = subprocess.run(
            [*helper_command()[:-1], "--version"],
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kp-sync ", result.stdout)


if __name__ == "__main__":
    unittest.main()
