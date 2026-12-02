# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Setting up named SSH sessions from the window (no Qt here)."""

import subprocess
import unittest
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
