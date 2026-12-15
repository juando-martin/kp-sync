# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The Relays page's Qt-free side (PLAN 31): settings, users."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync.config import load_config
from kp_sync.gui import relay_setup as setup
from kp_sync.relay import users

try:
    import tomlkit  # noqa: F401

    HAVE_TOMLKIT = True
except ImportError:
    HAVE_TOMLKIT = False

PROFILE = """\
# my profile
key_file = false

[access]
db_path = "/vault/pass.kdbx"

[relays.office]
# the office PC
host = "intermediary"  # by ssh
allowed_hosts = ["10.0.0.0/8"]
https_port = 9443
"""


@unittest.skipUnless(HAVE_TOMLKIT, "tomlkit is not installed")
class RelaySettingsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "profile.toml"
        self.path.write_text(PROFILE)

    def config(self):
        return load_config(self.path)

    def test_form_texts_round_trip(self):
        written = setup.written_relays(self.config())["office"]
        texts = setup.option_texts(written)
        self.assertEqual(texts["allowed_hosts"], "10.0.0.0/8")
        self.assertEqual(setup.form_options(texts), written)
        options = setup.form_options(
            {
                "host": " h ",
                "https_port": "",
                "challenge_basic_auth": "false",
                "allowed_hosts": "a.example, 10.0.0.1 ,",
            }
        )
        self.assertEqual(
            options,
            {
                "host": "h",
                "challenge_basic_auth": False,
                "allowed_hosts": ["a.example", "10.0.0.1"],
            },
        )
        for texts in (
            {"https_port": "x"},
            {"challenge_basic_auth": "yes"},
            {"unknown": "1"},
        ):
            with self.assertRaises(setup.RelaySetupError):
                setup.form_options(texts)
        self.assertEqual(setup.default_text("https_port"), "8443")
        self.assertEqual(setup.default_text("challenge_basic_auth"), "true")
        self.assertIn("home.crt", setup.default_text("tls_cert", "home"))

    def test_add_keeps_comments_and_refuses_invalid_ones(self):
        before = self.path.read_text()
        with self.assertRaisesRegex(setup.RelaySetupError, "exists"):
            setup.add_relay(self.config(), "office", {"host": "x"})
        with self.assertRaisesRegex(setup.RelaySetupError, "name"):
            setup.add_relay(self.config(), "bad name", {"host": "x"})
        # The profile would not load: allowed_hosts is required.
        with self.assertRaisesRegex(setup.RelaySetupError, "allowed_hosts"):
            setup.add_relay(self.config(), "home", {"host": "x"})
        self.assertEqual(self.path.read_text(), before)
        config = setup.add_relay(
            self.config(),
            "home",
            {"host": "nas", "allowed_hosts": ["*"]},
            db_path="/kp/pass.kdbx",
        )
        self.assertEqual(config.relays["home"]["host"], "nas")
        self.assertEqual(config.access["db_path"], "/kp/pass.kdbx")
        text = self.path.read_text()
        for comment in ("# my profile", "# the office PC", "# by ssh"):
            self.assertIn(comment, text)
        # Defaults are not written.
        self.assertNotIn("https_port = 8443", text)

    def test_edit_in_place_rename_and_refuse_a_changed_table(self):
        original = setup.written_relays(self.config())["office"]
        changed = dict(original, https_port=9444)
        del changed["allowed_hosts"]
        with self.assertRaisesRegex(setup.RelaySetupError, "allowed_hosts"):
            setup.edit_relay(self.config(), "office", original, changed)
        changed["allowed_hosts"] = ["*"]
        config = setup.edit_relay(self.config(), "office", original, changed)
        self.assertEqual(config.relays["office"]["https_port"], 9444)
        text = self.path.read_text()
        self.assertIn('host = "intermediary"  # by ssh', text)
        self.assertIn("# the office PC", text)
        # The window's copy is now out of date: refused.
        before = self.path.read_text()
        with self.assertRaisesRegex(setup.RelaySetupError, "changed"):
            setup.edit_relay(self.config(), "office", original, changed)
        with self.assertRaisesRegex(setup.RelaySetupError, "changed"):
            setup.remove_relay(self.config(), "office", original)
        self.assertEqual(self.path.read_text(), before)
        current = setup.written_relays(self.config())["office"]
        config = setup.edit_relay(
            self.config(), "office", current, current, new_name="work"
        )
        self.assertEqual(list(config.relays), ["work"])
        self.assertEqual(config.relays["work"]["https_port"], 9444)

    def test_remove_keeps_the_access_path(self):
        original = setup.written_relays(self.config())["office"]
        with self.assertRaisesRegex(setup.RelaySetupError, "no relay"):
            setup.remove_relay(self.config(), "other", original)
        config = setup.remove_relay(self.config(), "office", original)
        self.assertEqual(config.relays, {})
        self.assertNotIn("relays", self.path.read_text())
        self.assertIn('db_path = "/vault/pass.kdbx"', self.path.read_text())

    def test_allow_host_appends_once_and_keeps_the_file(self):
        original = setup.written_relays(self.config())["office"]
        with self.assertRaisesRegex(setup.RelaySetupError, "not an IP"):
            setup.allow_host(self.config(), "office", original, "pc.example")
        config = setup.allow_host(
            self.config(), "office", original, "192.0.2.7"
        )
        self.assertEqual(
            config.relays["office"]["allowed_hosts"],
            ["10.0.0.0/8", "192.0.2.7"],
        )
        text = self.path.read_text()
        self.assertIn("# the office PC", text)
        self.assertIn("# by ssh", text)
        # A table changed since the page read it is refused.
        with self.assertRaisesRegex(setup.RelaySetupError, "changed"):
            setup.allow_host(self.config(), "office", original, "192.0.2.8")
        original = setup.written_relays(self.config())["office"]
        setup.allow_host(self.config(), "office", original, "192.0.2.7")
        self.assertEqual(self.path.read_text(), text)

    def test_page_rows_list_refusals_not_yet_allowed(self):
        from kp_sync.relay import refusals

        runner = Mock(
            return_value=subprocess.CompletedProcess([], 0, "active\n", "")
        )
        run_dir = self.root / "run"
        with patch("kp_sync.paths.ensure_run_dir", return_value=run_dir):
            refusals.record(run_dir, "office", "192.0.2.7")
            refusals.record(run_dir, "office", "10.1.2.3")  # in 10/8
            row = setup.relays(self.config(), runner=runner)[0]
        self.assertEqual(
            [item["peer"] for item in row["refused"]], ["192.0.2.7"]
        )

    def test_page_rows(self):
        users.add(self.root / "users", "alice", "pw")
        self.path.write_text(
            PROFILE + f'users_file = "{self.root / "users"}"\n'
        )
        runner = Mock(
            return_value=subprocess.CompletedProcess([], 0, "active\n", "")
        )
        rows = setup.relays(self.config(), runner=runner)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["users"], 1)
        self.assertEqual(row["db_path"], "/vault/pass.kdbx")
        self.assertEqual(row["certificate"], {"state": "missing"})
        self.assertEqual(row["written"]["https_port"], 9443)
        os.chmod(self.root / "users", 0o664)
        row = setup.relays(self.config(), runner=runner)[0]
        self.assertIsNone(row["users"])
        self.assertTrue(row["users_error"])


class UsersTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "relay" / "users"

    def test_add_replace_remove(self):
        setup.add_user(self.path, "bob", "one")
        setup.add_user(self.path, "DOMAIN\\amy", "two")
        self.assertEqual(setup.user_names(self.path), ["DOMAIN\\amy", "bob"])
        setup.add_user(self.path, "bob", "three")
        loaded = users.load(self.path)
        self.assertTrue(users.verify(loaded, "bob", "three"))
        self.assertNotIn("three", self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        for name, password in (("a:b", "x"), ("carl", "")):
            with self.assertRaises(setup.RelaySetupError):
                setup.add_user(self.path, name, password)
        setup.remove_user(self.path, "bob")
        self.assertEqual(setup.user_names(self.path), ["DOMAIN\\amy"])
        with self.assertRaisesRegex(setup.RelaySetupError, "no user"):
            setup.remove_user(self.path, "bob")

    def test_generated_passwords(self):
        seen = {setup.generate_password() for _ in range(50)}
        self.assertEqual(len(seen), 50)
        for password in seen:
            self.assertEqual(len(password), 20)
            self.assertRegex(password, r"\A[A-Za-z0-9_-]+\Z")


class CertificateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_missing_and_unreadable(self):
        self.assertEqual(
            setup.certificate(self.root / "none.crt"), {"state": "missing"}
        )
        bad = self.root / "bad.crt"
        bad.write_text("not a certificate")
        if shutil.which("openssl"):
            self.assertEqual(setup.certificate(bad)["state"], "unreadable")

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_names_and_expiry(self):
        cert, key = self.root / "c.crt", self.root / "c.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "2",
                "-subj",
                "/CN=relay.example",
                "-addext",
                "subjectAltName=DNS:relay.example,IP:10.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        info = setup.certificate(cert)
        self.assertEqual(info["state"], "ok")
        self.assertIn("relay.example", info["subject"])
        self.assertEqual(
            info["names"], ["DNS:relay.example", "IP Address:10.0.0.1"]
        )
        self.assertTrue(info["expires"])


if __name__ == "__main__":
    unittest.main()
