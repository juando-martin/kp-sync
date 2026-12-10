# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""File endpoint specialization for the relay's staged copy."""

from pathlib import Path

from kp_sync.access_names import ACCESS_IDENTITY
from kp_sync.endpoints.file import FileEndpoint


class AccessEndpoint(FileEndpoint):
    """The database copy staged for the relay."""

    def __init__(self, path: str | Path, identity: str = ACCESS_IDENTITY):
        """Bind the endpoint to the staged database path.

        Args:
            path: Local database path the relay serves.
            identity: The access lifecycle's copy identity.
        """
        super().__init__(
            "relay",
            path,
            identity=identity,
            optional=True,
            on_unavailable="skip",
            foreign_writers=True,
        )
