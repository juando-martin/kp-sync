# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Names of the access core that never change.

Each value is persisted (shared history, the run directory) or on the
daemon's wire, and older releases and running daemons read it, so it
keeps its value for good: "Names that never change" in the relay
chapter. Several still say ``kp-access``, which the relay replaced.
Only the Python names may change; ``tests/test_access_ops.py`` pins
the values.
"""

import re

#: The legacy fixed copy and retirement identity of the staged copy
#: (shared history).
ACCESS_IDENTITY = "session:kp-access"
#: The start of each access lifecycle's unique identity.
ACCESS_IDENTITY_PREFIX = "session:kp-access:"
#: A lifecycle's unique identity in full.
ACCESS_IDENTITY_PATTERN = re.compile(r"session:kp-access:[0-9a-f]{32}")

#: The access lease's name in ``leases.json``.
ACCESS_LEASE = "access:kp-access"
#: The access lease's kind in ``leases.json``.
ACCESS_LEASE_KIND = "access"

#: ``owner_id`` of an access lifecycle in ``session-retirements/``.
ACCESS_OWNER_ID = "access"

#: The run-directory file naming the lifecycle's identity.
LIFECYCLE_FILE = "access-lifecycle.json"
#: The run-directory marker of a save between DELETE and MOVE.
TRANSIT_FILE = "access-in-transit.json"
#: The lock shared by uploads, END and maintenance commands.
ACCESS_LOCK_FILE = "access-op.lock"

#: The daemon request.
ACCESS_REQUEST = "access-op"
#: The start of the request's ``action`` result values.
ACCESS_RESULT_PREFIX = "access-"


def access_result(operation: str) -> str:
    """The ``action`` the daemon answers ``operation`` with."""
    return f"{ACCESS_RESULT_PREFIX}{operation.lower()}"
