# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Setting up named SSH sessions from the window (no Qt here)."""

import subprocess
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import Mock

from kp_sync.config import load_config
from kp_sync.gui import session_setup as setup
from kp_sync.gui.session_setup import NamedSession, SessionSetupError
from tests.test_upgrade import Base

PROFILE = """\
# My profile: this comment stays.
[sessions]
mount_dir = "~/kp"   # and this one
"""

SETTINGS_PROFILE = """\
# Keep this comment.
hub = "/runtime/example/pass.kdbx"
key_file = "~/data/example.keyx"

[ui]
gui = "zenity"
dialog_timeout = 600

[access]
db_path = "/vault/pass.kdbx"

[[endpoints]]
name = "cloud"  # main remote
type = "rclone"
remote = "Drive:example"

# The second drive.
[[endpoints]]
name = "spare"
type = "file"
path = "/media/spare/pass.kdbx"

[apps.keepassxc]
command = ["keepassxc"]  # the launcher

[apps.other]
command = ["other"]

[drives.aliases]
"SERIAL:0000-0001" = "Daily"
"""


@unittest.skipUnless(
    __import__("importlib").util.find_spec("tomlkit") is not None,
    "tomlkit is not installed",
)
class SettingsEditTest(Base):
    def setUp(self):
        super().setUp()
        self.path = self.home / ".config" / "kp-sync" / "t.toml"
        self.path.write_text(SETTINGS_PROFILE)
        self.path.chmod(0o600)
        self.config = load_config(None, profile="t")

    def reload(self):
        return load_config(None, profile="t")

    def test_scalar_edit_keeps_comments_other_sections_and_mode(self):
        from kp_sync.gui import settings

        config = settings.save_scalars(
            self.config,
            {"ui": {"gui": "qt", "dialog_timeout": 30}},
        )
        self.assertEqual(config.ui["gui"], "qt")
        self.assertEqual(config.ui["dialog_timeout"], 30)
        text = self.path.read_text()
        self.assertIn("# Keep this comment.", text)
        self.assertIn("[access]", text)
        self.assertIn('db_path = "/vault/pass.kdbx"', text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_an_empty_key_file_means_none(self):
        from kp_sync.gui import settings

        config = settings.save_scalars(
            self.config, {"profile": {"key_file": " "}}
        )
        self.assertIsNone(config.key_file)
        self.assertIn("key_file = false", self.path.read_text())
        self.assertIsNone(self.reload().key_file)
        self.assertEqual(
            settings.scalar_values(config)["profile"]["key_file"], ""
        )
        config = settings.save_scalars(
            self.reload(), {"profile": {"key_file": "~/k.keyx"}}
        )
        self.assertEqual(config.key_file, Path("~/k.keyx").expanduser())

    def test_invalid_scalar_is_refused_without_writing(self):
        from kp_sync.gui import settings

        before = self.path.read_bytes()
        with self.assertRaises(Exception):
            settings.save_scalars(self.config, {"ui": {"dialog_timeout": -1}})
        self.assertEqual(self.path.read_bytes(), before)

    def test_endpoint_app_and_alias_edits_are_fully_validated(self):
        from kp_sync.gui import settings

        data = settings.table_data(self.config)
        self.assertEqual(data["aliases"], {"SERIAL:0000-0001": "Daily"})
        endpoint = dict(data["endpoints"][0], enabled=False)
        settings.save_table(self.config, "endpoints", [endpoint])
        self.assertFalse(self.reload().endpoints[0].enabled)
        settings.save_table(
            self.config,
            "apps",
            {"terminal": {"command": ["xterm", "-e"]}},
        )
        self.assertEqual(
            self.reload().apps["terminal"]["command"], ["xterm", "-e"]
        )
        settings.save_table(
            self.config,
            "aliases",
            {"SERIAL:0000-0002": "Weekly"},
        )
        self.assertEqual(
            self.reload().drives["aliases"],
            {"SERIAL:0000-0002": "Weekly"},
        )
        before = self.path.read_bytes()
        with self.assertRaises(Exception):
            settings.save_table(
                self.config,
                "aliases",
                {"bad identity": "Not valid"},
            )
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_record_is_edited_in_place_by_its_identity(self):
        from kp_sync.gui import settings

        data = settings.table_data(self.config)
        cloud, spare = data["endpoints"]
        settings.save_record(
            self.config, "endpoints", spare, None, dict(spare, enabled=False)
        )
        self.assertFalse(self.reload().endpoints[1].enabled)
        settings.save_record(
            self.config,
            "apps",
            ("other", {"command": ["other"]}),
            "other",
            {"command": ["other", "--x"]},
        )
        text = self.path.read_text()
        # Other records and unchanged keys keep their comments.
        for comment in (
            "# main remote",
            "# The second drive.",
            "# the launcher",
        ):
            self.assertIn(comment, text)
        self.assertEqual(
            self.reload().apps["other"]["command"], ["other", "--x"]
        )
        settings.save_record(
            self.config, "aliases", ("SERIAL:0000-0001", "Daily"),
            "SERIAL:0000-0002", {"name": "Weekly"},
        )  # fmt: skip
        self.assertEqual(
            self.reload().drives["aliases"], {"SERIAL:0000-0002": "Weekly"}
        )
        settings.save_record(
            self.config, "endpoints", None, None,
            {"name": "third", "type": "file", "path": "/media/x/pass.kdbx"},
        )  # fmt: skip
        self.assertEqual(
            [e.name for e in self.reload().endpoints],
            ["cloud", "spare", "third"],
        )
        settings.save_record(
            self.config,
            "apps",
            ("other", {"command": ["other", "--x"]}),
            None,
            None,
            remove=True,
        )
        self.assertNotIn("other", self.reload().apps)
        # The last alias: its table goes, the [drives] section stays.
        settings.save_record(
            self.config,
            "aliases",
            ("SERIAL:0000-0002", "Weekly"),
            None,
            None,
            remove=True,
        )
        self.assertEqual(self.reload().drives["aliases"], {})
        self.assertNotIn("SERIAL:0000-0002", self.path.read_text())
        self.assertNotIn("[drives.aliases]", self.path.read_text())

    def test_a_record_that_changed_meanwhile_is_refused(self):
        from kp_sync.gui import settings

        data = settings.table_data(self.config)
        cloud = data["endpoints"][0]
        # Another window removed "cloud" and changed nothing else.
        settings.save_record(
            self.config, "endpoints", cloud, None, None, remove=True
        )
        before = self.path.read_bytes()
        for kind, original, name, value in (
            ("endpoints", cloud, None, dict(cloud, enabled=False)),
            ("apps", ("gone", {}), "gone", {"command": ["x"]}),
            ("apps", ("other", {"command": ["other"]}), "keepassxc", {}),
            ("apps", None, "other", {"command": ["x"]}),
        ):
            with (
                self.subTest(kind=kind, original=original, name=name),
                self.assertRaises(settings.SettingsError),
            ):
                settings.save_record(self.config, kind, original, name, value)
        self.assertEqual(self.path.read_bytes(), before)
        # The spare endpoint was never touched.
        self.assertEqual([e.name for e in self.reload().endpoints], ["spare"])

    def test_an_edited_alias_keeps_its_line_and_comment(self):
        from kp_sync.gui import settings

        text = self.path.read_text().replace(
            '"SERIAL:0000-0001" = "Daily"',
            '"SERIAL:0000-0001" = "Daily"  # the daily drive\n'
            '"SERIAL:0000-0003" = "Spare"',
        )
        self.path.write_text(text)
        settings.save_record(
            self.config,
            "aliases",
            ("SERIAL:0000-0001", "Daily"),
            "SERIAL:0000-0001",
            {"name": "Daily edited"},
        )
        self.assertIn(
            '"SERIAL:0000-0001" = "Daily edited"  # the daily drive\n'
            '"SERIAL:0000-0003" = "Spare"',
            self.path.read_text(),
        )

    def test_an_edit_made_elsewhere_is_not_overwritten(self):
        from kp_sync.gui import settings

        opened = settings.table_data(self.config)
        app = ("other", opened["apps"]["other"])
        alias = ("SERIAL:0000-0001", opened["aliases"]["SERIAL:0000-0001"])
        # Another window (or an editor) changed both meanwhile.
        settings.save_record(
            self.config, "apps", app, "other", {"command": ["newer"]}
        )
        settings.save_record(
            self.config,
            "aliases",
            alias,
            "SERIAL:0000-0001",
            {"name": "Newer"},
        )
        before = self.path.read_bytes()
        for kind, original, name, value, remove in (
            ("apps", app, "other", {"command": ["stale"]}, False),
            ("apps", app, "renamed", {"command": ["stale"]}, False),
            ("apps", app, None, None, True),
            ("aliases", alias, alias[0], {"name": "Stale"}, False),
            ("aliases", alias, None, None, True),
        ):
            with (
                self.subTest(kind=kind, name=name, remove=remove),
                self.assertRaisesRegex(settings.SettingsError, "changed"),
            ):
                settings.save_record(
                    self.config, kind, original, name, value, remove=remove
                )
        self.assertEqual(self.path.read_bytes(), before)


@unittest.skipUnless(
    importlib.util.find_spec("tomlkit") is not None,
    "tomlkit (gui extra) is not installed",
)
class SessionSetupTest(Base):
    def setUp(self):
        super().setUp()
        self.path = self.home / ".config" / "kp-sync" / "t.toml"
        self.path.write_text(PROFILE)
        self.path.chmod(0o600)
        self.config = load_config(None, profile="t")

    def reload(self):
        return load_config(None, profile="t")

    def test_adding_turns_sessions_on_and_keeps_comments(self):
        setup.add_session(
            self.config, NamedSession("work", "bob@server:~/kp", "rw")
        )
        config = self.reload()
        self.assertEqual(
            config.ssh_sessions,
            {"work": {"target": "bob@server:~/kp", "mode": "rw"}},
        )
        self.assertTrue(config.sessions["enabled"])
        text = self.path.read_text()
        self.assertIn("# My profile: this comment stays.", text)
        self.assertIn("# and this one", text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        setup.add_session(
            config, NamedSession("lab", "lab", "ro", mount_dir="/srv/kp")
        )
        self.assertEqual(
            self.reload().ssh_sessions["lab"],
            {"target": "lab", "mode": "ro", "mount_dir": "/srv/kp"},
        )

    def test_refusals_leave_the_file_alone(self):
        setup.add_session(self.config, NamedSession("work", "server"))
        before = self.path.read_bytes()
        cases = [
            NamedSession("work", "other"),
            NamedSession("-x", "server"),
            NamedSession("a" * 49, "server"),
            NamedSession("ok", "bad host"),
            NamedSession("ok", "bad user@server"),
            NamedSession("ok", "server", "rx"),
            NamedSession("ok", "server", mount_dir="a\nb"),
        ]
        for session in cases:
            with self.subTest(session=session):
                with self.assertRaises(SessionSetupError):
                    setup.add_session(self.reload(), session)
                self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(SessionSetupError):
            setup.remove_session(self.reload(), "absent")
        self.assertEqual(self.path.read_bytes(), before)

    def test_removing_keeps_the_rest(self):
        setup.add_session(self.config, NamedSession("work", "server"))
        setup.add_session(self.reload(), NamedSession("lab", "lab"))
        setup.remove_session(self.reload(), "work")
        config = self.reload()
        self.assertEqual(set(config.ssh_sessions), {"lab"})
        self.assertTrue(config.sessions["enabled"])
        setup.remove_session(config, "lab")
        self.assertEqual(self.reload().ssh_sessions, {})
        self.assertNotIn("ssh_sessions", self.path.read_text())

    def test_editing_in_place_renaming_and_refusals(self):
        # PLAN 34.
        setup.add_session(self.config, NamedSession("work", "server", "rw"))
        text = self.path.read_text().replace(
            'target = "server"', 'target = "server"  # the office'
        )
        self.path.write_text(text)
        original = setup.written_sessions(self.reload())["work"]
        self.assertEqual(original, {"target": "server", "mode": "rw"})
        setup.edit_session(
            self.reload(),
            "work",
            original,
            NamedSession("work", "server", "ro", "/srv/kp", unconfined=True),
        )
        config = self.reload()
        self.assertEqual(
            config.ssh_sessions["work"],
            {
                "target": "server",
                "mode": "ro",
                "mount_dir": "/srv/kp",
                "unconfined": True,
            },
        )
        self.assertIn("# the office", self.path.read_text())
        # The window's copy is out of date: refused, nothing written.
        before = self.path.read_bytes()
        for name, session, refusal in (
            ("work", NamedSession("work", "other"), "changed"),
            ("gone", NamedSession("gone", "other"), "no session"),
        ):
            with self.assertRaisesRegex(SessionSetupError, refusal):
                setup.edit_session(self.reload(), name, original, session)
        self.assertEqual(self.path.read_bytes(), before)
        # Keys the window no longer sets go.
        setup.edit_session(
            self.reload(),
            "work",
            setup.written_sessions(self.reload())["work"],
            NamedSession("work", "server", "rw"),
        )
        self.assertEqual(
            self.reload().ssh_sessions["work"],
            {"target": "server", "mode": "rw"},
        )
        self.assertIn("# the office", self.path.read_text())
        current = setup.written_sessions(self.reload())["work"]
        setup.add_session(self.reload(), NamedSession("lab", "lab"))
        with self.assertRaisesRegex(SessionSetupError, "exists"):
            setup.edit_session(
                self.reload(), "work", current, NamedSession("lab", "server")
            )
        setup.edit_session(
            self.reload(), "work", current, NamedSession("home", "server")
        )
        self.assertEqual(set(self.reload().ssh_sessions), {"home", "lab"})
        self.assertNotIn("unconfined", self.path.read_text())

    def test_a_linked_profile_is_refused(self):
        real = self.root / "real.toml"
        real.write_text(PROFILE)
        self.path.unlink()
        self.path.symlink_to(real)
        with self.assertRaises(SessionSetupError):
            setup.add_session(self.reload(), NamedSession("work", "server"))
        self.assertEqual(real.read_text(), PROFILE)

    def test_login_check_never_types(self):
        calls = []

        def ssh(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "", "")

        ok, text = setup.check_login("bob@server:~/kp", runner=ssh)
        self.assertTrue(ok)
        argv, kwargs = calls[0]
        self.assertEqual(argv[:3], ["ssh", "-o", "BatchMode=yes"])
        self.assertEqual(argv[-3:], ["--", "bob@server", "true"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

        def refused(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv, 255, "", "bob@server: Permission denied (publickey).\n"
            )

        ok, text = setup.check_login("bob@server", runner=refused)
        self.assertFalse(ok)
        self.assertIn("Permission denied", text)
        ok, text = setup.check_login("-oProxyCommand=x", runner=ssh)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)

    def test_the_daemon_after_a_change(self):
        self.assertEqual(
            setup.daemon_after_change(self.config, refusals=lambda *a: None),
            setup.NOT_RUNNING,
        )
        self.assertIn(
            "a sync",
            setup.daemon_after_change(
                self.config, refusals=lambda *a: ["a sync"]
            ),
        )
        self.assertIsNone(
            setup.daemon_after_change(self.config, refusals=lambda *a: [])
        )
        restart = Mock(return_value=("restarted", []))
        self.assertIn(
            "restarted", setup.restart_daemon(self.config, restart=restart)
        )
        restart.assert_called_once()
        busy = Mock(return_value=("not now", ["a drive"]))
        self.assertIn(
            "a drive", setup.restart_daemon(self.config, restart=busy)
        )
        from kp_sync.services import ServiceError

        broken = Mock(side_effect=ServiceError("no unit"))
        self.assertIn(
            "no unit", setup.restart_daemon(self.config, restart=broken)
        )


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(
    importlib.util.find_spec("PySide6") is not None
    and importlib.util.find_spec("tomlkit") is not None,
    "PySide6 or tomlkit is not installed",
)
class EditSessionProviderTest(Base):
    def setUp(self):
        super().setUp()
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self.path = self.home / ".config" / "kp-sync" / "t.toml"
        self.path.write_text(PROFILE)
        self.path.chmod(0o600)
        setup.add_session(
            load_config(None, profile="t"), NamedSession("work", "server")
        )

    def test_a_running_session_is_not_renamed(self):
        # PLAN 34.
        from unittest.mock import patch

        from kp_sync.gui.wizards import Wizards

        wizards = Wizards(load_config(None, profile="t"))
        row = {"name": "work", "written": {"target": "server", "mode": "ro"}}
        dialog = wizards.edit_session_dialog(row)
        self.addCleanup(dialog.deleteLater)
        before = self.path.read_bytes()
        state = "kp_sync.services._systemctl"
        active = subprocess.CompletedProcess([], 0, "active\n", "")
        inactive = subprocess.CompletedProcess([], 3, "inactive\n", "")
        with patch(state, return_value=active):
            with self.assertRaisesRegex(SessionSetupError, "stop the session"):
                dialog._save(NamedSession("home", "server"))
            self.assertEqual(self.path.read_bytes(), before)
            # Its other settings can change while it runs.
            dialog._save(NamedSession("work", "server", "rw"))
        sessions = load_config(None, profile="t").ssh_sessions
        self.assertEqual(sessions["work"]["mode"], "rw")
        with patch(state, return_value=inactive):
            row["written"] = sessions["work"]
            renamed = wizards.edit_session_dialog(row)
            self.addCleanup(renamed.deleteLater)
            renamed._save(NamedSession("home", "server", "rw"))
        self.assertEqual(
            set(load_config(None, profile="t").ssh_sessions), {"home"}
        )
