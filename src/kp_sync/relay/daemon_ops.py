# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay's requests to the daemon's access operations.

It validates paths, stages uploads and sends the daemon's ``access-op``
requests, with the relay's ``ui`` field ("Daemon requests" in the relay
chapter).
"""

from pathlib import Path

from kp_sync.access_names import ACCESS_REQUEST
from kp_sync.access_ops import (
    AccessOperationError,
    create_upload,
    discard_upload,
    validate_operation,
)


def request_ui(config):
    """The ``ui`` of the relay's requests: ``none`` or ``gui``, never a
    terminal (the relay unit has none)."""
    return "none" if config.ui.get("mode") == "none" else "gui"


def perform(
    config,
    client,
    *,
    operation,
    file_path="",
    destination="",
    peer_address="",
    identified_user="",
    payload=None,
):
    """Validate an access operation and send it to the daemon.

    Args:
        config: The profile's configuration.
        client: A daemon ``Client``; its directory is the run directory.
        operation: ``BEGIN``, ``GET``, ``PUT``, ``DELETE``, ``MOVE`` or
            ``END``.
        file_path: The virtual path of the request.
        destination: MOVE's virtual destination path.
        peer_address: The client address, for the daemon's log.
        identified_user: The authenticated user name, if any.
        payload: PUT's body.

    Returns:
        The staged database path for GET, otherwise None.

    Raises:
        AccessOperationError: The request is invalid locally.
        ClientError: The daemon refused (``DaemonRefused``) or the
            request failed.
    """
    run_directory = client.directory
    if operation in {"PUT", "DELETE", "MOVE"} and not identified_user:
        raise AccessOperationError(
            "file operation requires an authenticated user"
        )
    validate_operation(
        config, run_directory, operation, file_path, destination
    )
    fields = {
        "operation": operation,
        "db_path": config.access["db_path"],
        "file_path": file_path,
        "destination": destination,
        "peer_address": peer_address,
        "identified_user": identified_user,
    }
    fields = {key: value for key, value in fields.items() if value}
    upload_id = None
    if operation == "PUT":
        if not isinstance(payload, bytes):
            raise AccessOperationError("PUT input must be binary")
        upload_id = create_upload(config, run_directory, payload)
        fields["upload_id"] = upload_id
    try:
        client.request(
            ACCESS_REQUEST, wait=True, ui=request_ui(config), **fields
        )
    except BaseException:
        if upload_id is not None:
            discard_upload(config, run_directory, upload_id)
        raise
    if operation == "GET":
        path, _ = validate_operation(config, run_directory, "GET", file_path)
        return Path(path)
    return None
