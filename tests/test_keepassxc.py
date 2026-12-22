# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import base64
import contextlib
import importlib.util
import io
import json
import os
import socket
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync import keepassxc_client
from kp_sync.config import load_config
from kp_sync.keepassxc import (
    association_directory,
    disconnect,
    pairing_status,
    retrieve,
    test_lookup,
)
from kp_sync.keepassxc_client import (
    Client,
    KeePassXCError,
    BrowserProtocolError,
    increment,
    socket_path,
)

HAS_NACL = importlib.util.find_spec("nacl") is not None
URL = "https://kp-sync-test.invalid"


def socket_file(root):
    return root / "org.keepassxc.KeePassXC.BrowserServer"


@unittest.skipUnless(HAS_NACL, "PyNaCl (keepassxc extra) not installed")
class Base(unittest.TestCase):
    def setUp(self):
        from tests.fakekeepassxc import FakeKeePassXC

        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.enterContext(
            patch.dict(
                os.environ,
                {"XDG_STATE_HOME": self.temp, "XDG_RUNTIME_DIR": self.temp},
            )
        )
        self.config = load_config(
            home=self.root,
            environ={"HOME": self.temp, "XDG_RUNTIME_DIR": self.temp},
            hostname="synthetic",
        )
        self.config.credentials["keepassxc"] = {"url": URL}
        self.config.ui["dialog_timeout"] = 5
        self.server = FakeKeePassXC(socket_file(self.root))
        self.addCleanup(self.server.close)
        self.server.entries[URL] = [{"login": "u", "password": "test-secret"}]
        self.warn = Mock()
        self.log = io.StringIO()

    def retrieve(self):
        with contextlib.redirect_stderr(self.log):
            return retrieve(self.config, self.warn)

    def warned(self, text):
        self.warn.assert_called()
        self.assertIn(text, self.warn.call_args.args[0])
        self.warn.reset_mock()

    def state_path(self):
        return association_directory(self.config) / "association.json"


class RetrieveTest(Base):
    def test_local_pairing_status_does_not_contact_keepassxc(self):
        self.assertEqual(
            pairing_status(self.config),
            {"configured": True, "paired": False, "error": None},
        )
        self.assertEqual(self.retrieve(), "test-secret")
        self.assertEqual(
            pairing_status(self.config),
            {"configured": True, "paired": True, "error": None},
        )
        self.assertNotIn("id", pairing_status(self.config))
        self.state_path().write_text("invalid")
        status = pairing_status(self.config)
        self.assertFalse(status["paired"])
        self.assertIn("Expecting value", status["error"])
        self.state_path().write_text(
            json.dumps(
                {
                    "version": 1,
                    "id": "bad",
                    "key": base64.b64encode(b"x").decode(),
                    "database": "database-identity",
                }
            )
        )
        status = pairing_status(self.config)
        self.assertFalse(status["paired"])
        self.assertIn("invalid pairing state", status["error"])

    def test_lookup_result_never_returns_or_caches_the_password(self):
        from tests.fixtures import create_database

        self.config.hub.parent.mkdir(parents=True, exist_ok=True)
        create_database(
            str(self.config.hub), password="test-secret", keyfile=None
        ).save()
        self.config = replace(self.config, key_file=self.root / "absent.keyx")
        result = test_lookup(
            self.config, retrieve_password=lambda config, warn: "test-secret"
        )
        self.assertEqual(
            result,
            {
                "matched": True,
                "opens_database": True,
                "message": "A matching entry opens the local hub.",
            },
        )
        self.assertNotIn("test-secret", repr(result))
        self.config.hub.unlink()
        result = test_lookup(
            self.config, retrieve_password=lambda config, warn: "test-secret"
        )
        self.assertTrue(result["matched"])
        self.assertIsNone(result["opens_database"])
        self.assertNotIn("test-secret", repr(result))

    def test_lookup_reports_a_damaged_hub(self):
        from tests.fixtures import create_database

        self.config.hub.parent.mkdir(parents=True, exist_ok=True)
        create_database(
            str(self.config.hub), password="test-secret", keyfile=None
        ).save()
        config = replace(self.config, key_file=None)
        good = self.config.hub.read_bytes()
        for content in (
            b"hello",
            good[:300],
            good[:-40] + bytes([good[-40] ^ 1]) + good[-39:],
        ):
            with self.subTest(size=len(content)):
                self.config.hub.write_bytes(content)
                result = test_lookup(
                    config,
                    retrieve_password=lambda config, warn: "test-secret",
                )
                self.assertTrue(result["matched"])
                self.assertFalse(result["opens_database"])
                self.assertIn("damaged", result["message"])

    def test_an_empty_state_home_counts_as_unset(self):
        with patch.dict(
            os.environ, {"XDG_STATE_HOME": "", "HOME": str(self.root)}
        ):
            self.assertTrue(
                association_directory(self.config).is_relative_to(
                    self.root / ".local/state/kp-sync"
                )
            )

    def test_lookup_does_not_validate_an_unusable_password(self):
        from tests.fixtures import create_database

        self.config.hub.parent.mkdir(parents=True, exist_ok=True)
        create_database(
            str(self.config.hub), password="correct", keyfile=None
        ).save()
        self.config = replace(self.config, key_file=self.root / "absent.keyx")
        result = test_lookup(
            self.config, retrieve_password=lambda config, warn: "wrong"
        )
        self.assertTrue(result["matched"])
        self.assertFalse(result["opens_database"])
        self.assertNotIn("wrong", repr(result))

    def test_pair_reconnect_profile_isolation_and_local_disconnect(self):
        self.assertEqual(self.retrieve(), "test-secret")
        directory = association_directory(self.config)
        path = directory / "association.json"
        saved = json.loads(path.read_text())
        self.assertEqual(saved["id"], "kp-sync-1")
        self.assertEqual(saved["database"], "database-identity")
        self.assertEqual(saved["key"], self.server.associations["kp-sync-1"])
        self.assertNotIn("test-secret", path.read_text())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.retrieve(), "test-secret")
        actions = [outer["action"] for outer, _ in self.server.requests]
        self.assertEqual(actions.count("associate"), 1)
        self.assertEqual(actions.count("test-associate"), 1)
        self.assertNotEqual(
            directory,
            association_directory(replace(self.config, profile="default")),
        )
        self.assertNotEqual(
            directory,
            association_directory(replace(self.config, host="another-host")),
        )
        disconnect(self.config)
        self.assertFalse(path.exists())
        self.warn.assert_not_called()

    def test_a_pairing_saved_by_the_earlier_adapter_keeps_working(self):
        # keepassxc-proxy-client's adapter saved the same file: the
        # identifier and the base64 public identification key.
        key = base64.b64encode(bytes(range(32))).decode()
        self.server.associations["earlier"] = key
        path = self.state_path()
        association_directory(self.config).mkdir(mode=0o700, parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "database": "database-identity",
                    "id": "earlier",
                    "key": key,
                }
            )
        )
        path.chmod(0o600)
        self.assertEqual(self.retrieve(), "test-secret")
        actions = [outer["action"] for outer, _ in self.server.requests]
        self.assertNotIn("associate", actions)

    def test_pairing_named_by_the_host_is_kept(self):
        self.assertEqual(self.retrieve(), "test-secret")
        earlier = association_directory(self.config)
        with patch(
            "kp_sync.host_identity.machine_id", return_value="0123abcd" * 4
        ):
            self.assertNotEqual(association_directory(self.config), earlier)
            # Still paired before a lookup moves it into place.
            self.assertTrue(pairing_status(self.config)["paired"])
            self.assertTrue(earlier.exists())
            self.assertEqual(self.retrieve(), "test-secret")
            self.assertTrue(self.state_path().exists())
            renamed = replace(self.config, host="another-host")
            self.assertEqual(
                association_directory(renamed),
                association_directory(self.config),
            )
            # Nor on the hub's path: the pairing is the machine's.
            self.assertEqual(
                association_directory(
                    replace(self.config, hub=self.root / "moved.kdbx")
                ),
                association_directory(self.config),
            )
        self.assertFalse(earlier.exists())
        self.assertEqual(len(self.server.associations), 1)

    def test_an_earlier_pairing_counts_only_where_a_lookup_moves_it(self):
        self.assertEqual(self.retrieve(), "test-secret")
        earlier = association_directory(self.config)
        with patch(
            "kp_sync.host_identity.machine_id", return_value="0123abcd" * 4
        ):
            # The current directory exists already (say a lock left by
            # an earlier disconnect): nothing moves the earlier one, so
            # it is not reported as paired, nor offered a disconnect
            # that could not remove it.
            current = association_directory(self.config)
            current.mkdir(mode=0o700, parents=True)
            self.assertFalse(pairing_status(self.config)["paired"])
            disconnect(self.config)
            self.assertFalse(pairing_status(self.config)["paired"])
        self.assertTrue((earlier / "association.json").exists())

    def test_ambiguity_warns_without_choosing_or_disclosing_credentials(self):
        self.server.entries[URL] = [
            {"password": "secret-a"},
            {"password": "secret-b"},
        ]
        self.assertIsNone(self.retrieve())
        self.assertNotIn("secret", self.warn.call_args.args[0])
        self.warned("Multiple KeePassXC entries")

    def test_revoked_pairing_is_not_silently_replaced(self):
        self.retrieve()
        self.server.associations.clear()
        self.assertIsNone(self.retrieve())
        self.warned("association rejected")
        self.assertEqual(self.server.associations, {})
        self.assertNotIn("e8", self.log.getvalue())

    def test_locked_denied_no_match_and_timeout_close_connection(self):
        self.retrieve()
        for prepare in (
            lambda s: setattr(s, "locked", True),
            lambda s: setattr(s, "allow", False),
            lambda s: s.entries.clear(),
        ):
            with self.subTest(prepare):
                self.server.locked, self.server.allow = False, True
                self.server.entries[URL] = [{"password": "test-secret"}]
                prepare(self.server)
                self.assertIsNone(self.retrieve())
                self.warn.assert_not_called()
        self.server.locked = False
        self.server.silent.add("get-logins")
        self.config.ui["dialog_timeout"] = 0.5
        self.assertIsNone(self.retrieve())
        self.warned("connection, timeout")
        # Every connection was closed, the failing ones included.
        deadline = time.monotonic() + 5
        while self.server.closed < self.server.connections:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_pairing_is_refused_when_the_user_declines(self):
        self.server.approve = False
        self.assertIsNone(self.retrieve())
        self.warn.assert_not_called()
        self.assertFalse(self.state_path().exists())

    def test_corrupt_or_symlink_state_is_preserved_and_warned(self):
        self.retrieve()
        path = self.state_path()
        for content in ("invalid json", '{"version": 1}'):
            path.write_text(content)
            self.assertIsNone(self.retrieve())
            self.assertEqual(path.read_text(), content)
        path.unlink()
        elsewhere = self.root / "elsewhere"
        elsewhere.write_text("untouched")
        path.symlink_to(elsewhere)
        self.assertIsNone(self.retrieve())
        self.assertTrue(path.is_symlink())
        self.assertEqual(elsewhere.read_text(), "untouched")
        with self.assertRaises(OSError):
            disconnect(self.config)

    def test_disconnect_can_remove_corrupt_private_regular_state(self):
        self.retrieve()
        path = self.state_path()
        path.write_text("invalid json")
        disconnect(self.config)
        self.assertFalse(path.exists())

    def test_other_database_and_changed_replies_are_rejected(self):
        self.retrieve()
        self.server.database = "another-database"
        self.assertIsNone(self.retrieve())
        self.warned("select the paired")
        self.server.database = "database-identity"
        for action in ("test-associate", "get-logins"):
            for spoil in ("hash", "no-hash"):
                with self.subTest(action=action, spoil=spoil):
                    self.server.wrong = {action: spoil}
                    self.assertIsNone(self.retrieve())
                    self.warned("invalid protocol")
        disconnect(self.config)
        self.server.wrong = {"associate": "hash"}
        self.assertIsNone(self.retrieve())
        self.warned("invalid protocol")
        self.assertFalse(self.state_path().exists())

    def test_duplicate_lookup_does_not_wait_or_open_second_dialog(self):
        from kp_sync.lock import file_lock

        self.retrieve()
        before = self.server.connections
        with file_lock(
            association_directory(self.config) / "association.lock"
        ):
            self.assertIsNone(self.retrieve())
        self.assertEqual(self.server.connections, before)

    def test_no_unlock_request_and_nothing_secret_logged(self):
        self.server.signal_first = True
        self.server.chunk = 7
        self.assertEqual(self.retrieve(), "test-secret")
        self.assertEqual(self.retrieve(), "test-secret")
        for outer, inner in self.server.requests:
            self.assertNotIn("triggerUnlock", outer)
            self.assertNotIn("triggerUnlock", inner or {})
        self.assertNotIn("test-secret", self.log.getvalue())

    def test_missing_extra_warns_and_disabled_lookup_does_not_import(self):
        with patch.dict("sys.modules", {"nacl.exceptions": None}):
            self.assertIsNone(self.retrieve())
            self.warned("install the keepassxc extra")
            self.config.credentials.pop("keepassxc")
            self.assertIsNone(self.retrieve())
            self.warn.assert_not_called()

    def test_no_keepassxc_is_only_informational(self):
        self.server.close()
        self.assertIsNone(self.retrieve())
        self.warn.assert_not_called()
        self.assertIn("not available", self.log.getvalue())


class ClientTest(Base):
    def client(self, timeout=5):
        client = Client(timeout, str(socket_file(self.root)))
        self.addCleanup(client.close)
        return client

    def paired(self, client):
        client.connect()
        client.database_hash()
        return client.associate()

    def test_encrypted_exchange_follows_keepassxcs_format(self):
        client = self.client()
        identity, key = self.paired(client)
        self.assertEqual(len(key), 32)
        self.assertEqual(
            client.get_logins(URL, identity, key),
            [{"login": "u", "password": "test-secret"}],
        )
        for outer, inner in self.server.requests[1:]:
            self.assertEqual(inner["action"], outer["action"])
            self.assertEqual(outer["clientID"], client.client_id)
        nonces = [outer["nonce"] for outer, _ in self.server.requests]
        self.assertEqual(len(set(nonces)), len(nonces))

    def test_replies_without_an_inner_action_are_accepted(self):
        # KeePassXC 2.6.6 and 2.7.10 (BrowserAction.cpp,
        # BrowserMessageBuilder.cpp) put the action only outside.
        client = self.client()
        identity, key = self.paired(client)
        self.assertEqual(len(client.get_logins(URL, identity, key)), 1)
        self.assertEqual(len(self.server.replies), 3)
        for body in self.server.replies:
            self.assertNotIn("action", body)
            self.assertIn("hash", body)

    def test_nonce_increment_is_little_endian_and_wraps(self):
        self.assertEqual(increment(b"\xff\x00"), b"\x00\x01")
        self.assertEqual(increment(b"\xff" * 24), b"\x00" * 24)

    def test_fragments_and_signals_are_read_whole(self):
        self.server.chunk = 3
        self.server.signal_first = True
        client = self.client()
        self.paired(client)

    def test_spoiled_replies_are_refused(self):
        for action in ("change-public-keys", "get-databasehash"):
            for spoil in (
                "nonce",
                "inner-nonce",
                "action",
                "no-hash",
            ):
                if action == "change-public-keys" and spoil != "nonce":
                    continue
                with self.subTest(action=action, spoil=spoil):
                    self.server.wrong = {action: spoil}
                    client = self.client()
                    with self.assertRaises(BrowserProtocolError):
                        client.connect()
                        client.database_hash()
        self.server.wrong = {"get-databasehash": "garbage"}
        with self.assertRaisesRegex(BrowserProtocolError, "not a JSON object"):
            client = self.client()
            client.connect()
            client.database_hash()

    def test_a_reply_over_one_mebibyte_is_refused(self):
        self.server.wrong = {"get-databasehash": "huge"}
        client = self.client()
        client.connect()
        with self.assertRaisesRegex(BrowserProtocolError, "size limit"):
            client.database_hash()

    def test_one_deadline_for_the_whole_transaction(self):
        # Each reply comes in time; all of them together do not.
        self.server.delay = 0.3
        client = self.client(timeout=0.8)
        with self.assertRaises(TimeoutError):
            self.paired(client)

    def test_error_codes_are_raised(self):
        self.server.locked = True
        client = self.client()
        client.connect()
        with self.assertRaises(KeePassXCError) as raised:
            client.database_hash()
        self.assertEqual(raised.exception.code, 1)

    def test_the_socket_and_its_peer_must_be_the_users(self):
        link = self.root / "link"
        link.symlink_to(socket_file(self.root))
        with self.assertRaisesRegex(BrowserProtocolError, "unsafe"):
            Client(5, str(link)).connect()
        plain = self.root / "plain"
        plain.write_text("")
        with self.assertRaisesRegex(BrowserProtocolError, "unsafe"):
            Client(5, str(plain)).connect()
        with patch.object(
            keepassxc_client, "peer_uid", return_value=os.getuid() + 1
        ):
            with self.assertRaisesRegex(BrowserProtocolError, "another user"):
                self.client().connect()
        self.assertEqual(
            keepassxc_client.peer_uid(self.connected()), os.getuid()
        )

    def connected(self):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.connect(str(socket_file(self.root)))
        return sock

    def test_socket_places(self):
        application = (
            self.root
            / "app"
            / "org.keepassxc.KeePassXC"
            / "org.keepassxc.KeePassXC.BrowserServer"
        )
        self.assertEqual(socket_path(), str(socket_file(self.root)))
        application.parent.mkdir(parents=True)
        application.write_text("")
        self.assertEqual(socket_path(), str(application))
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}):
            self.assertEqual(
                socket_path(), "/tmp/org.keepassxc.KeePassXC.BrowserServer"
            )


if __name__ == "__main__":
    unittest.main()
