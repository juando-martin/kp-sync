# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A small client for KeePassXC's browser-integration protocol.

Adapted from the same author's sesscred client, without depending on
it; see "Own protocol client" in the interaction design chapter.
References: keepassxc-browser's ``keepassxc-protocol.md`` and
KeePassXC's ``src/browser/BrowserAction.cpp``.

- Transport: a Unix socket carrying JSON objects written back to back,
  with no delimiter; replies are split with ``raw_decode`` whatever the
  read sizes, and a pending reply over :data:`MAX_REPLY` is refused.
- Encryption: after ``change-public-keys`` every request and reply is a
  NaCl box. A reply's nonce must be the request's incremented as
  libsodium's ``sodium_increment`` does (little-endian).
- KeePassXC also sends unsolicited, unencrypted signals
  (``database-locked``, ``database-unlocked``); they are set aside.
- One deadline bounds the whole transaction. Unlocking is never
  requested. No message, key or reply content is logged.

PyNaCl is imported when a :class:`Client` is created, not with this
module.
"""

import base64
import json
import os
import socket
import stat
import struct
import time

#: File name of KeePassXC's browser-integration socket.
SOCKET_NAME = "org.keepassxc.KeePassXC.BrowserServer"
#: Unsolicited messages KeePassXC may send at any time.
SIGNALS = frozenset({"database-locked", "database-unlocked"})
#: Largest pending reply accepted, in bytes.
MAX_REPLY = 1024 * 1024
#: Longest wait for the connection itself, in seconds.
CONNECT_TIMEOUT = 5
#: KeePassXC's error code for an unknown or rejected association.
ERR_ASSOCIATION_FAILED = 8
#: KeePassXC's error code for a URL no entry matches.
ERR_NO_LOGINS_FOUND = 15


class BrowserProtocolError(Exception):
    """KeePassXC sent something unexpected; carries no reply content."""


class KeePassXCError(Exception):
    """KeePassXC answered the request with an error code.

    Attributes:
        code (int): KeePassXC's error code, 0 if missing or invalid.
    """

    def __init__(self, code: int):
        self.code = code
        super().__init__(f"KeePassXC error {code}")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text) -> bytes:
    if not isinstance(text, str):
        raise BrowserProtocolError("invalid base64 in reply")
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        raise BrowserProtocolError("invalid base64 in reply") from None


def increment(nonce: bytes) -> bytes:
    """Return ``nonce`` plus one as libsodium's ``sodium_increment``.

    Little-endian, wrapping around.
    """
    value = (int.from_bytes(nonce, "little") + 1) % (1 << (8 * len(nonce)))
    return value.to_bytes(len(nonce), "little")


def socket_path() -> str:
    """Return where KeePassXC's socket is expected.

    ``$XDG_RUNTIME_DIR/app/org.keepassxc.KeePassXC/`` (KeePassXC 2.7
    and Flatpak) when that exists, else ``$XDG_RUNTIME_DIR/``; without
    a runtime directory, ``/tmp/``.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return os.path.join("/tmp", SOCKET_NAME)
    application = os.path.join(
        runtime, "app", "org.keepassxc.KeePassXC", SOCKET_NAME
    )
    if os.path.exists(application):
        return application
    return os.path.join(runtime, SOCKET_NAME)


def peer_uid(sock: socket.socket) -> int:
    """Return the user ID at the other end of a Unix socket."""
    size = struct.calcsize("3i")
    credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    return struct.unpack("3i", credentials)[1]


class Client:
    """One bounded connection to KeePassXC.

    Use: :meth:`connect`, :meth:`database_hash`, then
    :meth:`test_associate` or :meth:`associate`, then
    :meth:`get_logins`; :meth:`close` always. After
    :meth:`database_hash`, every encrypted reply must name the same
    database. Not thread-safe.

    Args:
        timeout: Seconds for the whole transaction, from creation.
        path: The socket; :func:`socket_path` by default.

    Raises:
        ImportError: PyNaCl is not installed.
    """

    def __init__(self, timeout: float, path: str | None = None):
        from nacl.public import Box, PrivateKey, PublicKey
        from nacl.utils import random

        self._box_type, self._private, self._public = (
            Box,
            PrivateKey,
            PublicKey,
        )
        self._random = random
        self.deadline = time.monotonic() + timeout
        self.path = path or socket_path()
        self.sock = None
        self.box = None
        self.database = None
        self._buffer = b""
        self._key = PrivateKey.generate()
        self.client_id = _b64(random(24))

    # Transport -------------------------------------------------------

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("KeePassXC did not answer in time")
        return remaining

    def connect(self) -> None:
        """Connect, check the peer and exchange keys.

        Raises:
            OSError: The socket cannot be reached.
            BrowserProtocolError: The socket or its peer is not the
                user's, or the key exchange failed.
            KeePassXCError: KeePassXC refused the exchange.
            TimeoutError: The deadline passed.
        """
        metadata = os.lstat(self.path)
        if not stat.S_ISSOCK(metadata.st_mode) or (
            metadata.st_uid != os.getuid()
        ):
            raise BrowserProtocolError("unsafe browser socket")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock = sock
        sock.settimeout(min(self._remaining(), CONNECT_TIMEOUT))
        sock.connect(self.path)
        if peer_uid(sock) != os.getuid():
            raise BrowserProtocolError("the browser socket is another user's")
        nonce = self._random(24)
        self._send(
            {
                "action": "change-public-keys",
                "publicKey": _b64(bytes(self._key.public_key)),
                "nonce": _b64(nonce),
                "clientID": self.client_id,
            }
        )
        reply = self._reply("change-public-keys")
        if reply.get("success") not in ("true", True) or _unb64(
            reply.get("nonce")
        ) != increment(nonce):
            raise BrowserProtocolError("key exchange failed")
        try:
            server = self._public(_unb64(reply.get("publicKey")))
        except (TypeError, ValueError) as exc:
            raise BrowserProtocolError("invalid key in reply") from exc
        self.box = self._box_type(self._key, server)

    def close(self) -> None:
        """Close the socket; harmless if not connected."""
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _send(self, message: dict) -> None:
        self.sock.settimeout(self._remaining())
        self.sock.sendall(json.dumps(message).encode("utf-8"))

    def _message(self) -> dict:
        """Return the next whole message, reading until the deadline."""
        while True:
            text = self._buffer.lstrip()
            if text:
                try:
                    message, end = json.JSONDecoder().raw_decode(
                        text.decode("utf-8")
                    )
                except (ValueError, UnicodeError):
                    pass  # not complete yet
                else:
                    self._buffer = text.decode("utf-8")[end:].encode("utf-8")
                    if not isinstance(message, dict):
                        raise BrowserProtocolError(
                            "reply is not a JSON object"
                        )
                    return message
            if len(self._buffer) >= MAX_REPLY:
                raise BrowserProtocolError("reply exceeds size limit")
            self.sock.settimeout(self._remaining())
            try:
                chunk = self.sock.recv(
                    min(65536, MAX_REPLY - len(self._buffer))
                )
            except socket.timeout:
                raise TimeoutError(
                    "KeePassXC did not answer in time"
                ) from None
            if not chunk:
                raise BrowserProtocolError("connection closed before reply")
            self._buffer += chunk

    def _reply(self, action: str) -> dict:
        """Return the reply to ``action``; raise on its error reply."""
        while True:
            message = self._message()
            name = message.get("action")
            if name in SIGNALS and "nonce" not in message:
                continue
            if name != action:
                raise BrowserProtocolError("unexpected reply")
            if "error" in message or "errorCode" in message:
                raise KeePassXCError(_code(message))
            return message

    # Requests --------------------------------------------------------

    def request(self, action: str, payload: dict) -> dict:
        """Send one encrypted request and return its decrypted reply.

        Raises:
            KeePassXCError: KeePassXC answered with an error code.
            BrowserProtocolError: Wrong action, nonce, database or
                content.
            TimeoutError: The deadline passed.
            OSError: The connection failed.
        """
        nonce = self._random(24)
        inner = dict(payload, action=action)
        self._send(
            {
                "action": action,
                "message": _b64(
                    self.box.encrypt(
                        json.dumps(inner).encode("utf-8"), nonce
                    ).ciphertext
                ),
                "nonce": _b64(nonce),
                "clientID": self.client_id,
            }
        )
        reply = self._reply(action)
        expected = increment(nonce)
        if _unb64(reply.get("nonce")) != expected:
            raise BrowserProtocolError("unexpected reply nonce")
        try:
            data = json.loads(
                self.box.decrypt(_unb64(reply.get("message")), expected)
            )
        except BrowserProtocolError:
            raise
        except Exception:
            raise BrowserProtocolError("cannot decrypt reply") from None
        if not isinstance(data, dict):
            raise BrowserProtocolError("reply is not a JSON object")
        if "errorCode" in data:
            raise KeePassXCError(_code(data))
        # The action is only outside: KeePassXC's encrypted body holds
        # version, success, nonce and the reply's fields.
        if _unb64(data.get("nonce")) != expected or data.get(
            "success"
        ) not in ("true", True):
            raise BrowserProtocolError("invalid encrypted reply")
        reported = data.get("hash")
        if not isinstance(reported, str) or not reported:
            raise BrowserProtocolError("reply names no database")
        if self.database is not None and reported != self.database:
            raise BrowserProtocolError("database changed during lookup")
        return data

    def database_hash(self) -> str:
        """Return the open database's identity; later replies must
        name the same one.

        Raises:
            KeePassXCError: Locked (code 1), and as :meth:`request`.
        """
        self.database = self.request("get-databasehash", {})["hash"]
        return self.database

    def associate(self) -> tuple[str, bytes]:
        """Ask the user, through KeePassXC, to approve a new pairing.

        Returns:
            The association identifier and the public identification
            key to save.
        """
        identification = bytes(self._private.generate().public_key)
        data = self.request(
            "associate",
            {
                "key": _b64(bytes(self._key.public_key)),
                "idKey": _b64(identification),
            },
        )
        identity = data.get("id")
        if not isinstance(identity, str) or not identity:
            raise BrowserProtocolError("invalid association reply")
        return identity, identification

    def test_associate(self, identity: str, key: bytes) -> None:
        """Present a saved pairing.

        Raises:
            KeePassXCError: Code 8 if KeePassXC rejects it.
        """
        self.request("test-associate", {"id": identity, "key": _b64(key)})

    def get_logins(self, url: str, identity: str, key: bytes) -> list:
        """Return the entries KeePassXC allows for ``url``.

        KeePassXC may ask the user first. No match is an empty list.

        Raises:
            BrowserProtocolError: The entries are not a list.
        """
        try:
            data = self.request(
                "get-logins",
                {"url": url, "keys": [{"id": identity, "key": _b64(key)}]},
            )
        except KeePassXCError as exc:
            if exc.code == ERR_NO_LOGINS_FOUND:
                return []
            raise
        entries = data.get("entries")
        if entries is None or not data.get("count"):
            return []
        if not isinstance(entries, list):
            raise BrowserProtocolError("invalid credential reply")
        return entries


def _code(message: dict) -> int:
    try:
        return int(message.get("errorCode", 0))
    except (TypeError, ValueError):
        return 0
