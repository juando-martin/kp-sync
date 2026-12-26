# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The window's Relays page and its dialogs (PLAN 31)."""

import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync.gui import commands
from kp_sync.gui.commands import Outcome
from kp_sync.integration import InstallPaths
from tests.test_gui import HAVE_QT, QtCase

ROWS = [
    {
        "name": "home",
        "host": "bob@nas",
        "https_port": 8443,
        "http_port": 0,
        "db_path": "/vault/pass.kdbx",
        "state": "inactive",
        "certificate": {"state": "missing"},
        "users_file": "/u",
        "users": 0,
        "users_error": None,
        "written": {"host": "bob@nas", "allowed_hosts": ["*"]},
    },
    {
        "name": "office",
        "host": "intermediary",
        "https_port": 9443,
        "http_port": 8080,
        "db_path": "/vault/pass.kdbx",
        "state": "active",
        "certificate": {
            "state": "ok",
            "subject": "CN = relay.example",
            "names": ["DNS:relay.example"],
            "expires": "Dec 13 10:00:00 2028 GMT",
        },
        "users_file": "/u",
        "users": None,
        "users_error": "group/other-writable",
        "written": {"host": "intermediary", "allowed_hosts": ["*"]},
    },
]


class FakeRelays:
    def __init__(self, rows):
        self.rows = rows
        self.actions = []
        self.reads = 0
        self.release = threading.Event()
        self.release.set()

    def read_relays(self):
        self.reads += 1
        return self.rows

    def relay_service(self, action, name):
        self.actions.append((action, name))
        self.release.wait(5)
        return Outcome(0, f"INFO: {action} {name}")

    def relay_check(self, name):
        self.actions.append(("check", name))
        return Outcome(1, "ERROR: port 9443: in use")

    def relay_log(self, name):
        self.actions.append(("journal", name))
        return "2026-12-11 relay office listening\n"

    def remove_relay(self, row):
        self.actions.append(("remove", row["name"]))
        return f"Removed {row['name']}."

    def allow_relay_host(self, row, peer):
        self.actions.append(("allow", row["name"], peer))
        return f"Allowed {peer} for {row['name']}."

    def _dialog(self, what, row, parent):
        from PySide6.QtWidgets import QDialog

        self.actions.append((what, row and row["name"]))
        return QDialog(parent)

    def relay_dialog(self, row, parent=None):
        return self._dialog("settings", row, parent)

    def relay_users_dialog(self, row, parent=None):
        return self._dialog("users", row, parent)

    def relay_certificate_dialog(self, row, parent=None):
        return self._dialog("certificate", row, parent)


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RelaysPageTest(QtCase):
    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            self.settle(None, 0.01)

    def page(self, rows=ROWS):
        from kp_sync.gui.app import RelaysPage

        self.fake = FakeRelays(rows)
        page = RelaysPage(self.fake)
        self.addCleanup(page.deleteLater)
        page.load()
        self.wait_for(lambda: page.table.rowCount() == len(rows))
        self.wait_for(lambda: not page.reading.running)
        return page

    def test_a_relay_that_waits_for_its_key_file(self):
        page = self.page([{**ROWS[1], "waiting": "plug it in"}])
        self.assertEqual(
            page.table.item(0, 4).text(), "waiting for the key file"
        )
        self.assertIn("plug it in", page.table.item(0, 4).toolTip())
        page.table.selectRow(0)
        self.assertTrue(page.stop.isEnabled())
        self.assertFalse(page.start.isEnabled())

    def test_rows(self):
        page = self.page()
        cells = [
            [page.table.item(row, column).text() for column in range(7)]
            for row in range(2)
        ]
        self.assertEqual(
            cells[0],
            [
                "home",
                "bob@nas",
                "HTTPS 8443",
                "/vault/pass.kdbx",
                "inactive",
                "missing",
                "0",
            ],
        )
        self.assertEqual(cells[1][4], "active")
        self.assertEqual(cells[1][2], "HTTPS 9443, HTTP 8080")
        self.assertIn("2028", cells[1][5])
        self.assertEqual(cells[1][6], "unreadable")
        self.assertIn("DNS:relay.example", page.table.item(1, 5).toolTip())

    def test_buttons_follow_the_selection_and_state(self):
        page = self.page()
        self.assertTrue(page.add.isEnabled())
        for button in (page.edit, page.remove, page.start, page.stop):
            self.assertFalse(button.isEnabled())
        page.table.selectRow(0)
        self.assertTrue(page.start.isEnabled() and page.remove.isEnabled())
        self.assertFalse(page.stop.isEnabled())
        page.table.selectRow(1)
        self.assertFalse(page.start.isEnabled() or page.remove.isEnabled())
        self.assertTrue(page.stop.isEnabled())
        for button in (page.edit, page.users, page.certificate, page.check):
            self.assertTrue(button.isEnabled())

    def test_one_action_at_a_time_then_read_again(self):
        page = self.page()
        page.table.selectRow(0)
        self.fake.release.clear()
        page.start.click()
        self.wait_for(lambda: self.fake.actions)
        self.assertFalse(page.start.isEnabled() or page.check.isEnabled())
        page.act("check")
        self.assertEqual(self.fake.actions, [("start", "home")])
        reads = self.fake.reads
        self.fake.release.set()
        self.wait_for(lambda: "start home" in page.output.toPlainText())
        self.wait_for(lambda: self.fake.reads > reads)

    def test_check_and_journal_fill_the_output(self):
        page = self.page()
        page.table.selectRow(1)
        page.check.click()
        self.wait_for(lambda: "in use" in page.output.toPlainText())
        self.assertIn("failed", page.message.text())
        self.wait_for(lambda: page.journal.isEnabled())
        page.journal.click()
        self.wait_for(lambda: "listening" in page.output.toPlainText())
        self.assertEqual(
            self.fake.actions, [("check", "office"), ("journal", "office")]
        )

    def test_dialogs_open_for_the_selected_relay(self):
        page = self.page()
        page.add.click()
        page.table.selectRow(1)
        page.edit.click()
        page.users.click()
        page.certificate.click()
        self.assertEqual(
            self.fake.actions,
            [
                ("settings", None),
                ("settings", "office"),
                ("users", "office"),
                ("certificate", "office"),
            ],
        )
        reads = self.fake.reads
        for dialog in list(page.dialogs):
            dialog.reject()
        self.assertEqual(page.dialogs, [])
        # Closing a dialog reads the relays again.
        self.wait_for(lambda: self.fake.reads > reads)

    def test_remove_asks_and_refuses_a_running_relay(self):
        page = self.page()
        page.table.selectRow(1)
        with patch.object(page, "confirm_remove", return_value=True) as ask:
            page.remove_selected()
        ask.assert_not_called()
        self.assertIn("Stop office", page.message.text())
        page.table.selectRow(0)
        with patch.object(page, "confirm_remove", return_value=False):
            page.remove.click()
        self.assertEqual(self.fake.actions, [])
        with patch.object(page, "confirm_remove", return_value=True):
            page.remove.click()
        self.wait_for(lambda: "Removed home." in page.message.text())

    def test_refused_addresses_can_be_allowed(self):
        rows = [dict(row) for row in ROWS]
        rows[0]["refused"] = [
            {
                "peer": "192.0.2.7",
                "last": "2026-12-15T10:00:00+00:00",
                "count": 3,
            }
        ]
        page = self.page(rows)
        page.table.selectRow(1)
        self.assertTrue(page.refused.isHidden())
        page.table.selectRow(0)
        self.assertFalse(page.refused.isHidden())
        self.assertEqual(
            page.refused.item(0).text(),
            "192.0.2.7, last 2026-12-15 10:00 (3 times)",
        )
        self.assertFalse(page.allow.isEnabled())
        page.refused.item(0).setSelected(True)
        self.assertTrue(page.allow.isEnabled())
        with patch.object(page, "confirm_allow", return_value=False) as ask:
            page.allow.click()
        ask.assert_called_once_with("192.0.2.7", "home")
        self.assertEqual(self.fake.actions, [])
        with patch.object(page, "confirm_allow", return_value=True):
            page.allow.click()
        self.wait_for(lambda: "Allowed 192.0.2.7" in page.message.text())
        self.assertEqual(self.fake.actions, [("allow", "home", "192.0.2.7")])

    def test_without_a_provider_it_stays_empty(self):
        from kp_sync.gui.app import RelaysPage

        page = RelaysPage(None)
        self.addCleanup(page.deleteLater)
        page.load()
        page.act("start")
        page.open_settings(None)
        self.assertEqual(page.table.rowCount(), 0)
        self.assertFalse(page.add.isEnabled())


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RelayDialogsTest(QtCase):
    wait_for = RelaysPageTest.wait_for

    def test_settings_form(self):
        from kp_sync.gui.wizards import RelayDialog

        saved = []
        dialog = RelayDialog(
            "office",
            {"host": "h", "challenge_basic_auth": "false"},
            "/vault/pass.kdbx",
            lambda *args: saved.append(args),
        )
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.fields["host"].text(), "h")
        self.assertEqual(dialog.fields["https_port"].text(), "")
        self.assertEqual(dialog.fields["https_port"].placeholderText(), "8443")
        self.assertEqual(
            dialog.fields["challenge_basic_auth"].currentData(), "false"
        )
        dialog.fields["anonymous_get"].setCurrentIndex(2)
        dialog.fields["key_wait"].setText("300")
        dialog.save.click()
        self.wait_for(lambda: dialog.saved)
        name, texts, db_path = saved[0]
        self.assertEqual((name, db_path), ("office", "/vault/pass.kdbx"))
        self.assertEqual(texts["anonymous_get"], "deny")
        self.assertEqual(texts["key_wait"], "300")
        self.assertEqual(texts["https_port"], "")
        self.assertFalse(dialog.save.isEnabled())

    def test_settings_refusal_is_shown(self):
        from kp_sync.gui.relay_setup import RelaySetupError
        from kp_sync.gui.wizards import RelayDialog

        def refuse(*_):
            raise RelaySetupError("allowed_hosts must be a non-empty list")

        dialog = RelayDialog("", {}, "", refuse)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.save.isEnabled())
        dialog.name.setText("home")
        dialog.save.click()
        self.wait_for(lambda: "allowed_hosts" in dialog.message.text())
        self.assertTrue(dialog.save.isEnabled())

    def test_user_password_typed_or_generated(self):
        from PySide6.QtWidgets import QApplication, QDialogButtonBox

        from kp_sync.gui.wizards import RelayUserDialog

        dialog = RelayUserDialog(lambda: "A" * 20)
        self.addCleanup(dialog.deleteLater)
        ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        dialog.name.setText("alice")
        dialog.password.setText("one")
        dialog.repeat.setText("two")
        self.assertFalse(ok.isEnabled())
        self.assertIn("differ", dialog.message.text())
        self.assertFalse(dialog.shown.isVisibleTo(dialog))
        dialog.generate.click()
        self.assertTrue(ok.isEnabled())
        self.assertTrue(dialog.shown.isVisibleTo(dialog))
        self.assertEqual(dialog.shown.text(), "A" * 20)
        dialog.copy.click()
        self.assertEqual(QApplication.clipboard().text(), "A" * 20)
        dialog.accept()
        self.assertEqual(dialog.result_answer, ("alice", "A" * 20))
        # Nothing of the password stays in the closed window.
        for field in (dialog.password, dialog.repeat, dialog.shown):
            self.assertEqual(field.text(), "")
        cancelled = RelayUserDialog(lambda: "x")
        self.addCleanup(cancelled.deleteLater)
        cancelled.name.setText("bob")
        cancelled.password.setText("p")
        cancelled.reject()
        self.assertIsNone(cancelled.result_answer)

    def test_users_add_replace_and_remove(self):
        from kp_sync.gui import wizards

        names = ["alice"]
        calls = []

        def add(name, password):
            calls.append(("add", name, password))
            names.append(name)

        def remove(name):
            calls.append(("remove", name))
            names.remove(name)

        dialog = wizards.RelayUsersDialog(
            "/u", lambda: sorted(names), add, remove, lambda: "g"
        )
        self.addCleanup(dialog.deleteLater)
        self.wait_for(lambda: dialog.list.count() == 1)
        with patch.object(dialog, "ask_user", return_value=("bob", "pw")):
            dialog.add.click()
        self.wait_for(lambda: dialog.list.count() == 2)
        self.assertEqual(calls, [("add", "bob", "pw")])
        # An existing user: replaced only after asking.
        with (
            patch.object(dialog, "ask_user", return_value=("bob", "new")),
            patch.object(wizards, "_ask", return_value=False) as ask,
        ):
            dialog.add.click()
        ask.assert_called_once()
        self.assertEqual(len(calls), 1)
        dialog.list.setCurrentRow(0)
        with patch.object(wizards, "_ask", return_value=True):
            dialog.remove.click()
        self.wait_for(lambda: dialog.list.count() == 1)
        self.assertEqual(calls[-1], ("remove", "alice"))

    def test_certificate_create_import_and_replace(self):
        from kp_sync.gui import wizards

        calls = []
        exists = [False]
        dialog = wizards.RelayCertificateDialog(
            "office",
            "nas",
            lambda: exists[0],
            lambda *args: calls.append(("create", *args)) or Outcome(0, "ok"),
            lambda *args: calls.append(("import", *args))
            or Outcome(1, "ERROR: not a matching pair"),
        )
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.host.text(), "nas")
        self.assertFalse(dialog.cert.isEnabled())
        dialog.apply.click()
        self.wait_for(lambda: calls)
        self.assertEqual(calls[0], ("create", "nas", 825, False))
        self.wait_for(lambda: not dialog.applying)
        dialog.take.setChecked(True)
        self.assertFalse(dialog.apply.isEnabled())
        dialog.cert.setText("/k/c.crt")
        dialog.key.setText("/k/c.key")
        exists[0] = True
        with patch.object(wizards, "_ask", return_value=False):
            dialog.apply.click()
        self.assertEqual(len(calls), 1)
        with patch.object(wizards, "_ask", return_value=True):
            dialog.apply.click()
        self.wait_for(lambda: len(calls) == 2)
        self.assertEqual(calls[1], ("import", "/k/c.crt", "/k/c.key", True))
        self.wait_for(
            lambda: "Nothing was changed" in dialog.output.toPlainText()
        )


PROFILE = """\
key_file = false

[access]
db_path = "/vault/pass.kdbx"

[relays.office]
host = "intermediary"
allowed_hosts = ["*"]
"""


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RelayProviderTest(QtCase):
    wait_for = RelaysPageTest.wait_for

    def setUp(self):
        from kp_sync.config import load_config
        from kp_sync.gui.wizards import Wizards

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "profile.toml"
        self.path.write_text(PROFILE)
        self.wizards = Wizards(load_config(self.path))
        patcher = patch(
            "kp_sync.services._systemctl",
            return_value=subprocess.CompletedProcess([], 3, "inactive\n", ""),
        )
        self.systemctl = patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, name="office"):
        rows = {row["name"]: row for row in self.wizards.read_relays()}
        return rows[name]

    def save(self, row, name, texts, db_path="/vault/pass.kdbx"):
        dialog = self.wizards.relay_dialog(row)
        self.addCleanup(dialog.deleteLater)
        return dialog._save(name, texts, db_path)

    def test_add_edit_rename_and_remove(self):
        self.save(None, "home", {"host": "nas", "allowed_hosts": "*"})
        self.assertIn("[relays.home]", self.path.read_text())
        row = self.row()
        self.save(
            row,
            "office",
            {
                "host": "intermediary",
                "allowed_hosts": "*",
                "https_port": "9443",
            },
        )
        self.assertEqual(self.row()["https_port"], 9443)
        # A running relay is not renamed or removed.
        self.systemctl.return_value = subprocess.CompletedProcess(
            [], 0, "active\n", ""
        )
        row = self.row()
        before = self.path.read_text()
        from kp_sync.gui.relay_setup import RelaySetupError

        with self.assertRaisesRegex(RelaySetupError, "stop the relay"):
            self.save(
                row, "work", {"host": "intermediary", "allowed_hosts": "*"}
            )
        with self.assertRaisesRegex(RelaySetupError, "stop the relay"):
            self.wizards.remove_relay(row)
        self.assertEqual(self.path.read_text(), before)
        self.systemctl.return_value = subprocess.CompletedProcess(
            [], 3, "inactive\n", ""
        )
        self.save(row, "work", {"host": "intermediary", "allowed_hosts": "*"})
        self.assertIn("[relays.work]", self.path.read_text())
        self.assertIn("kept", self.wizards.remove_relay(self.row("work")))
        self.assertNotIn("[relays.work]", self.path.read_text())

    def test_allowing_an_address_says_when_to_restart(self):
        row = self.row()
        self.assertEqual(
            self.wizards.allow_relay_host(row, "192.0.2.7"),
            "Allowed 192.0.2.7 for office.",
        )
        self.systemctl.return_value = subprocess.CompletedProcess(
            [], 0, "active\n", ""
        )
        row = self.row()
        self.assertIn("192.0.2.7", row["written"]["allowed_hosts"])
        self.assertIn(
            "stop and start the relay",
            self.wizards.allow_relay_host(row, "192.0.2.8"),
        )
        self.assertIn("192.0.2.8", self.row()["written"]["allowed_hosts"])

    def test_the_login_entry_follows_saves_and_removal(self):
        # PLAN 39, under the tests' private HOME.
        from kp_sync.desktop_entries import relay_entry_path

        home = Path(tempfile.mkdtemp(dir=self.path.parent))
        home.chmod(0o755)
        self.path.parent.chmod(0o755)
        paths = InstallPaths(
            home / "units", home / "applications", home / "autostart"
        )
        executable = str(home / "kp-sync")
        with (
            patch(
                "kp_sync.desktop_entries.default_install_paths",
                return_value=paths,
            ),
            patch(
                "kp_sync.sessions.session.kp_sync_executable",
                return_value=executable,
            ),
        ):
            row = self.row()
            message = self.save(
                row,
                "office",
                {
                    "host": "intermediary",
                    "allowed_hosts": "*",
                    "autostart": "true",
                },
            )
            entry = relay_entry_path(self.wizards.current_config(), paths)
            self.assertIn("start with the desktop session", message)
            self.assertIn("relay autostart", entry.read_text())
            message = self.wizards.remove_relay(self.row())
            self.assertIn("No relay starts at login", message)
            self.assertFalse(entry.exists())
            # A foreign file there: saved anyway, and said.
            entry.write_text("[Desktop Entry]\n")
            message = self.save(
                None,
                "home",
                {"host": "nas", "allowed_hosts": "*", "autostart": "true"},
            )
            self.assertIn("service install relays", message)
            self.assertTrue(self.row("home")["written"]["autostart"])

    def test_an_unchanged_database_path_is_not_written_back(self):
        # Two relay windows show the shared db_path; one changes it,
        # the other's save must not put the old one back.
        first = self.wizards.relay_dialog(self.row())
        self.addCleanup(first.deleteLater)
        second = self.wizards.relay_dialog(self.row())
        self.addCleanup(second.deleteLater)
        texts = {"host": "intermediary", "allowed_hosts": "*"}
        first._save("office", texts, "/vault/new.kdbx")
        second._save(
            "office", dict(texts, https_port="9443"), "/vault/pass.kdbx"
        )
        text = self.path.read_text()
        self.assertIn('db_path = "/vault/new.kdbx"', text)
        self.assertIn("https_port = 9443", text)

    def test_certificate_dialog_runs_the_command(self):
        run = Mock(return_value=Outcome(0, ""))
        with patch.object(commands, "run", run):
            dialog = self.wizards.relay_certificate_dialog(
                {"name": "office", "host": "bob@relay.example"}
            )
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog.host.text(), "relay.example")
            self.assertFalse(dialog._exists())
            dialog._import("/c", "/k", True)
        self.assertEqual(
            run.call_args[0][1:],
            (
                "relay",
                "cert",
                "--import",
                "/c",
                "/k",
                "--force",
                "--",
                "office",
            ),
        )


class RelayCommandsTest(unittest.TestCase):
    def test_arguments(self):
        from types import SimpleNamespace

        config = SimpleNamespace(profile="t", source=None)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        commands.relay_service(config, "start", "office", runner=runner)
        commands.relay_check(config, "office", runner=runner)
        commands.relay_cert(
            config, "office", hostname="h", days=5, runner=runner
        )
        tails = [call[0][0] for call in runner.call_args_list]
        self.assertEqual(
            [tail[tail.index("--profile") + 2 :] for tail in tails],
            [
                ["service", "start", "relay", "--", "office"],
                ["relay", "check", "--", "office"],
                [
                    "relay",
                    "cert",
                    "--hostname",
                    "h",
                    "--days",
                    "5",
                    "--",
                    "office",
                ],
            ],
        )
        with self.assertRaises(ValueError):
            commands.relay_service(config, "restart", "office", runner=runner)
        with self.assertRaises(ValueError):
            commands.relay_cert(config, "office", runner=runner)


if __name__ == "__main__":
    unittest.main()
