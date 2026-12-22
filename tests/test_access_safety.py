# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Review findings: access operations, session keys and credentials."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kp_sync import access_ops
from kp_sync.access_ops import (
    AccessOperationError,
    access_paths,
    create_upload,
    in_transit,
    mark_transit,
    validate_operation,
)
from kp_sync.config import load_config
from kp_sync.credentials import CredentialError, CredentialProvider
from kp_sync.paths import ensure_run_dir
from kp_sync.sessions import authkeys
from tests.fixtures import kdbx4_bytes
from tests.test_credentials import FakeKeyring


class StagingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        path = self.root / "config.toml"
        path.write_text(
            f'hub = {json.dumps(str(self.root / "hub.kdbx"))}\n'
            '[access]\ndb_path = "/vault/pass.kdbx"\n'
        )
        self.config = load_config(
            path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.root),
            },
        )
        self.run_dir = ensure_run_dir(None, xdg_runtime_dir=self.root)
        self.staging, self.database, _ = access_paths(
            self.config, self.run_dir
        )
        self.database.write_bytes(kdbx4_bytes(b"staged"))

    def test_files_of_a_killed_relay_are_cleared_and_databases_kept(self):
        whole = kdbx4_bytes(b"a complete upload")
        create_upload(self.config, self.run_dir, whole)
        create_upload(self.config, self.run_dir, whole[:20])
        copying = self.staging / ".pass.kdbx.stage-0011223344556677"
        copying.write_bytes(b"half")
        sibling = self.staging / "pass.kdbx.tmp"
        sibling.write_bytes(whole)
        removed = access_ops.clear_abandoned(self.config, self.run_dir)
        self.assertEqual(len(removed), 3)
        self.assertEqual(set(self.staging.iterdir()), {self.database, sibling})
        saved = list((self.run_dir / "backups").glob("*.kdbx"))
        self.assertEqual([item.read_bytes() for item in saved], [whole])
        self.assertEqual(
            access_ops.clear_abandoned(self.config, self.run_dir), []
        )

    def test_a_clock_set_back_does_not_block_the_relay(self):
        mark_transit(self.run_dir, now=1000)
        self.assertTrue(in_transit(self.run_dir, now=990))
        self.assertFalse(in_transit(self.run_dir, now=900))
        self.assertFalse(access_ops.transit_path(self.run_dir).exists())

    def test_unusable_names_are_refused_as_operations(self):
        for name in ("x" * 300, "a\nERROR: forged", "a\x7f"):
            with self.subTest(name), self.assertRaises(AccessOperationError):
                validate_operation(
                    self.config,
                    self.run_dir,
                    "PUT",
                    f"/vault/pass.kdbx.{name}",
                )


class SessionKeyTest(unittest.TestCase):
    def test_expiry_is_in_the_system_zone_whatever_TZ_says(self):
        def restore(value=os.environ.get("TZ")):
            os.environ.pop("TZ", None)
            if value is not None:
                os.environ["TZ"] = value
            time.tzset()

        self.addCleanup(restore)
        zone = authkeys.ZoneInfo("Europe/Madrid")
        with patch.object(authkeys, "_system_zone", return_value=zone):
            for name in ("UTC", "Asia/Tokyo"):
                os.environ["TZ"] = name
                time.tzset()
                with self.subTest(name):
                    # 2026-01-15 12:00 UTC
                    text = authkeys.format_expiry(1768478400)
                    self.assertEqual(text, "202601151300")
                    self.assertEqual(authkeys.parse_expiry(text), 1768478400)
        with patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(authkeys._system_zone())

    def test_expiry_is_never_before_the_key_should_end(self):
        for second in (1, 30, 59):
            text = authkeys.format_expiry(1768478400 + second)
            self.assertEqual(authkeys.parse_expiry(text), 1768478460)

    def test_a_path_the_shell_would_interpret_is_refused(self):
        for path in ("/opt/a;b/kp-sync", "/opt/a&b/kp-sync", "/o(p)/kp-sync"):
            with (
                self.subTest(path),
                self.assertRaises(authkeys.AuthorizedKeysError),
            ):
                authkeys.forced_command(path, None, "deadbeef")
        self.assertIn(
            "/home/josé/.venvs/a-b_1.2/bin/kp-sync ",
            authkeys.forced_command(
                "/home/josé/.venvs/a-b_1.2/bin/kp-sync", None, "deadbeef"
            ),
        )


class CredentialTest(unittest.TestCase):
    def provider(self, profile, keyring):
        return CredentialProvider(
            SimpleNamespace(
                profile=profile, credentials={"cache_timeout": 900}
            ),
            keyring,
        )

    def test_a_profile_named_default_has_its_own_password(self):
        keyring = FakeKeyring()
        self.provider(None, keyring).cache_password("one")
        self.assertEqual(keyring.description, b"kp-sync:default:password")
        named = self.provider("default", keyring)
        self.assertIsNone(named.cached_password())
        named.cache_password("two")
        self.assertEqual(keyring.description, b"kp-sync:@default:password")
        self.assertEqual(
            self.provider("work", keyring)._description(),
            b"kp-sync:work:password",
        )

    def test_a_password_that_is_no_text_is_a_credential_error(self):
        with self.assertRaises(CredentialError) as caught:
            self.provider(None, FakeKeyring()).cache_password("a\udce9")
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
