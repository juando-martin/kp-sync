# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A fake KeePassXC browser-integration server, for protocol tests.

Adapted from the same author's sesscred test server. It follows
KeePassXC's ``BrowserAction.cpp``: JSON objects back to back on a Unix
socket, NaCl boxes after ``change-public-keys``, the action outside and
inside, reply nonces incremented little-endian (``sodium_increment``),
and the database ``hash`` in encrypted replies.
"""

import base64
import json
import os
import socket
import threading
import time

from nacl.public import Box, PrivateKey, PublicKey


def b64(data):
    return base64.b64encode(data).decode()


def unb64(text):
    return base64.b64decode(text)


def increment(nonce):
    value = (int.from_bytes(nonce, "little") + 1) % (1 << (8 * len(nonce)))
    return value.to_bytes(len(nonce), "little")


class FakeKeePassXC:
    """Serves on ``path`` in a thread; attributes change its answers."""

    def __init__(self, path):
        self.path = str(path)
        self.database = "database-identity"
        self.locked = False
        self.approve = True  # the user's answer to "associate?"
        self.allow = True  # the user's answer to "allow access?"
        self.associations = {}  # id -> base64 identification key
        self.entries = {}  # url -> [entry]
        self.chunk = None  # send replies in pieces of this size
        self.signal_first = False  # a lock signal before each reply
        self.delay = 0  # seconds before each reply
        self.silent = set()  # actions never answered
        self.wrong = {}  # action -> what to spoil in its reply
        self.requests = []  # (outer, decrypted inner) of each request
        self.replies = []  # the encrypted replies' bodies
        self.connections = 0
        self.closed = 0
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(8)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        # Wakes the accepting thread; closing alone does not.
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()
        self._thread.join(5)
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(
                target=self._handle, args=(conn,), daemon=True
            ).start()

    def _send(self, conn, message):
        data = (
            message
            if isinstance(message, bytes)
            else json.dumps(message, separators=(",", ":")).encode()
        )
        if self.chunk:
            for start in range(0, len(data), self.chunk):
                conn.sendall(data[start : start + self.chunk])
                time.sleep(0.001)
        else:
            conn.sendall(data)

    def _handle(self, conn):
        state = {"box": None, "associated": False}
        buffer = ""
        decoder = json.JSONDecoder()
        with conn:
            while True:
                try:
                    data = conn.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                buffer += data.decode()
                while buffer.strip():
                    try:
                        message, end = decoder.raw_decode(buffer.lstrip())
                    except json.JSONDecodeError:
                        break
                    buffer = buffer.lstrip()[end:]
                    self._process(conn, state, message)
        self.closed += 1

    def _error(self, conn, action, code):
        self._send(
            conn,
            {"action": action, "errorCode": str(code), "error": f"e{code}"},
        )

    def _process(self, conn, state, message):
        action = message.get("action")
        if self.delay:
            time.sleep(self.delay)
        if action in self.silent:
            return
        if self.signal_first:
            self._send(conn, {"action": "database-locked"})
        spoil = self.wrong.get(action)
        if action == "change-public-keys":
            self.requests.append((message, None))
            key = PrivateKey.generate()
            state["box"] = Box(key, PublicKey(unb64(message["publicKey"])))
            state["client_key"] = message["publicKey"]
            nonce = increment(unb64(message["nonce"]))
            if spoil == "nonce":
                nonce = increment(nonce)
            self._send(
                conn,
                {
                    "action": action,
                    "version": "2.7.10",
                    "publicKey": b64(bytes(key.public_key)),
                    "nonce": b64(nonce),
                    "success": "true",
                },
            )
            return
        nonce = unb64(message["nonce"])
        inner = json.loads(
            state["box"].decrypt(unb64(message["message"]), nonce)
        )
        self.requests.append((message, inner))
        if self.locked:
            return self._error(conn, action, 1)
        if inner.get("action") != action:
            return self._error(conn, action, 12)
        reply = {"hash": self.database}
        if action == "get-databasehash":
            pass
        elif action == "associate":
            if inner.get("key") != state["client_key"] or not self.approve:
                return self._error(conn, action, 6)
            identity = f"kp-sync-{len(self.associations) + 1}"
            self.associations[identity] = inner["idKey"]
            state["associated"] = True
            reply["id"] = identity
        elif action == "test-associate":
            if self.associations.get(inner.get("id")) != inner.get("key"):
                return self._error(conn, action, 8)
            state["associated"] = True
            reply["id"] = inner["id"]
        elif action == "get-logins":
            keys = inner.get("keys") or [{}]
            if not state["associated"] or any(
                self.associations.get(k.get("id")) != k.get("key")
                for k in keys
            ):
                return self._error(conn, action, 8)
            if not self.allow:
                return self._error(conn, action, 6)
            found = self.entries.get(inner.get("url"))
            if not found:
                return self._error(conn, action, 15)
            reply.update(count=len(found), entries=found)
        else:
            return self._error(conn, action, 12)
        out = increment(nonce)
        # As KeePassXC: no action inside, only outside.
        body = dict(reply, version="2.7.10", success="true", nonce=b64(out))
        self.replies.append(body)
        if spoil == "hash":
            body["hash"] = "another-database"
        elif spoil == "no-hash":
            body.pop("hash")
        elif spoil == "inner-nonce":
            body["nonce"] = b64(increment(out))
        elif spoil == "huge":
            body["padding"] = "x" * (2 * 1024 * 1024)
        outer_nonce = increment(out) if spoil == "nonce" else out
        encrypted = state["box"].encrypt(json.dumps(body).encode(), out)
        outer = {
            "action": "other" if spoil == "action" else action,
            "message": b64(encrypted.ciphertext),
            "nonce": b64(outer_nonce),
        }
        if spoil == "garbage":
            self._send(conn, b"[1, 2]")
            return
        self._send(conn, outer)
