# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Credential parsing and the relay's approval and rate-limit state.

Rules: "Approval and credentials" in the relay chapter. The peer is the
address the intermediary reports, which it can forge, so every limit is
also global. The clock is injectable for tests.
"""

import base64
import binascii
import math
import threading
import time

BACKOFF_FIRST = 1.0
BACKOFF_MAX = 60.0
BACKOFF_RESET = 600.0
BUCKET_SIZE = 10
BUCKET_PERIOD = 60.0
DENIED_PEER = 10.0
DENIED_GLOBAL = 10.0
DIALOGS_MAX = 6
DIALOGS_PERIOD = 600.0


def parse_basic(header):
    """Return ``(user, password)`` from a Basic ``Authorization`` value.

    Returns:
        None when the header is not valid Basic credentials.
    """
    if not isinstance(header, str):
        return None
    scheme, _, value = header.strip().partition(" ")
    if scheme.lower() != "basic" or not value.strip():
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True)
        text = decoded.decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    user, separator, password = text.partition(":")
    if not separator or not user:
        return None
    return user, password


def user_name(header):
    """Return only the user name of a Basic header (for logs), or ""."""
    credentials = parse_basic(header)
    return credentials[0] if credentials else ""


class Limits:
    """Back-off per peer, a global bucket of credential checks, and the
    dialog, challenge and re-approval bookkeeping.

    All methods take the state lock briefly; none blocks.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.backoff = {}  # peer -> (failures, until, last failure)
        self.tokens = float(BUCKET_SIZE)
        self.refilled = clock()
        self.busy = set()
        self.denied = {}  # peer -> time of denial
        self.denied_any = None
        self.dialogs = []
        self.challenged = {}  # (peer, path) -> time
        self.approved = {}  # peer -> time of dialog approval

    # credential checks

    def _refill(self, now):
        elapsed = max(now - self.refilled, 0)
        self.tokens = min(
            BUCKET_SIZE, self.tokens + elapsed * BUCKET_SIZE / BUCKET_PERIOD
        )
        self.refilled = now

    def blocked(self, peer):
        """Seconds until ``peer`` may be served again, or 0.

        Applies to every request of a backed-off peer, and to all peers
        while the global bucket of failed checks is empty.
        """
        with self.lock:
            now = self.clock()
            self._refill(now)
            wait = 0.0
            entry = self.backoff.get(peer)
            if entry is not None:
                failures, until, last = entry
                if now - last >= BACKOFF_RESET:
                    del self.backoff[peer]
                elif until > now:
                    wait = until - now
            if self.tokens < 1:
                wait = max(
                    wait, (1 - self.tokens) * BUCKET_PERIOD / BUCKET_SIZE
                )
            return math.ceil(wait) if wait > 0 else 0

    def _forget_stale(self, now):
        # Peers are whatever the intermediary reports, so entries that
        # no longer count are dropped, never kept for ever.
        self.backoff = {
            peer: entry
            for peer, entry in self.backoff.items()
            if now - entry[2] < BACKOFF_RESET
        }
        self.denied = {
            peer: when
            for peer, when in self.denied.items()
            if now - when < DENIED_PEER
        }

    def failure(self, peer):
        """Record a failed credential check by ``peer``."""
        with self.lock:
            now = self.clock()
            self._refill(now)
            self._forget_stale(now)
            self.tokens = max(self.tokens - 1, 0.0)
            failures, _, last = self.backoff.get(peer, (0, 0.0, now))
            if now - last >= BACKOFF_RESET:
                failures = 0
            delay = min(BACKOFF_FIRST * 2**failures, BACKOFF_MAX)
            self.backoff[peer] = (failures + 1, now + delay, now)

    def success(self, peer):
        """A valid credential check resets ``peer``'s back-off."""
        with self.lock:
            self.backoff.pop(peer, None)

    # anonymous approval

    def reserve(self, peer):
        """Reserve ``peer``'s approval slot before the operation lock.

        Returns:
            None when reserved (call :meth:`release` afterwards), or the
            reason to refuse at once.
        """
        with self.lock:
            now = self.clock()
            if peer in self.busy:
                return "an approval for this address is already pending"
            denied = self.denied.get(peer)
            if denied is not None and now - denied < DENIED_PEER:
                return "approval was just denied for this address"
            reason = self._dialog_refusal(now)
            if reason:
                return reason
            self.busy.add(peer)
            return None

    def release(self, peer):
        """Release the slot taken by :meth:`reserve`."""
        with self.lock:
            self.busy.discard(peer)

    def _dialog_refusal(self, now):
        if self.denied_any is not None and now - self.denied_any < (
            DENIED_GLOBAL
        ):
            return "approval was just denied; try again shortly"
        self.dialogs = [t for t in self.dialogs if now - t < DIALOGS_PERIOD]
        if len(self.dialogs) >= DIALOGS_MAX:
            return "too many approval requests"
        return None

    def start_dialog(self):
        """Count a dialog to show; None, or why it is refused."""
        with self.lock:
            now = self.clock()
            reason = self._dialog_refusal(now)
            if reason is None:
                self.dialogs.append(now)
            return reason

    def finish_dialog(self, peer, approved):
        """Record a dialog's outcome (True, False or None for none)."""
        with self.lock:
            now = self.clock()
            self._forget_stale(now)
            if approved:
                self.approved[peer] = now
            else:
                self.denied[peer] = now
                self.denied_any = now

    def approved_within(self, peer, window):
        """Whether a dialog approved ``peer`` within ``window`` s."""
        if window <= 0:
            return False
        with self.lock:
            now = self.clock()
            self.approved = {
                p: t for p, t in self.approved.items() if now - t < window
            }
            return peer in self.approved

    def challenge(self, peer, path, window):
        """Whether to send ``peer`` a 401 for ``path`` now."""
        with self.lock:
            now = self.clock()
            last = self.challenged.get((peer, path))
            if last is not None and now - last < window:
                return False
            self.challenged = {
                k: t for k, t in self.challenged.items() if now - t < window
            }
            self.challenged[(peer, path)] = now
            return True
