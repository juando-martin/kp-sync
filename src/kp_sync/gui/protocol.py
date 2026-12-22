# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Requests and answers of the ``gui-dialog`` helper, without Qt.

The helper reads one JSON request on stdin and writes one JSON answer
on stdout. Both sides check what they receive here, so a malformed
request is refused before a window opens and a malformed answer
defers instead of choosing.
"""

import json

#: Largest request the helper reads, as the daemon's line limit.
MAX_REQUEST = 1024 * 1024

#: Sides a conflict can keep.
SIDES = ("hub", "other", "base")

OPERATIONS = frozenset(
    {
        "confirm",
        "choose",
        "password",
        "file_path",
        "warn",
        "review",
        "progress",
    }
)

#: Exit statuses of the helper besides 0 (answer on stdout).
EXIT_CANCEL = 1
EXIT_INVALID = 2
EXIT_UNAVAILABLE = 3


class RequestError(ValueError):
    """A request or answer does not follow the helper protocol."""


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise RequestError(f"{name} must be a string")
    return value


def conflict_rows(conflicts: object) -> list[dict[str, object]]:
    """Return the review rows of a conflicts list, checked.

    Each row keeps ``id``, ``label``, ``base``, ``hub``, ``other`` (as
    text) and ``secret``, plus ``where`` and ``field`` (the entry or
    group and its field, for grouping rows) when both are text; other
    fields are dropped.

    Raises:
        RequestError: If the list is empty, a row is malformed or an
            ID repeats.
    """
    if not isinstance(conflicts, list) or not conflicts:
        raise RequestError("conflicts must be a non-empty list")
    rows = []
    seen = set()
    for item in conflicts:
        if not isinstance(item, dict):
            raise RequestError("each conflict must be an object")
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise RequestError("each conflict needs a non-empty id")
        if identifier in seen:
            raise RequestError(f"conflict id repeated: {identifier}")
        seen.add(identifier)
        secret = item.get("secret", False)
        if not isinstance(secret, bool):
            raise RequestError("conflict secret must be a boolean")
        row: dict[str, object] = {
            "id": identifier,
            "label": str(item.get("label", identifier)),
            "secret": secret,
        }
        for side in SIDES:
            value = item.get(side)
            row[side] = "" if value is None else str(value)
        where, field = item.get("where"), item.get("field")
        if isinstance(where, str) and isinstance(field, str) and field:
            row["where"] = where
            row["field"] = field
        rows.append(row)
    return rows


def timer_milliseconds(timeout: float) -> int:
    """A request's ``timeout`` for a Qt timer, which holds 24 days."""
    return int(min(timeout * 1000, 2**31 - 1))


def parse_request(text: str) -> dict[str, object]:
    """Parse and check one helper request.

    Raises:
        RequestError: If it is not one JSON object of a known
            operation with fields of the right types.
    """
    if len(text) > MAX_REQUEST:
        raise RequestError("request too large")
    try:
        request = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise RequestError("request is not JSON") from exc
    if not isinstance(request, dict):
        raise RequestError("request must be an object")
    operation = request.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise RequestError("unknown operation")
    timeout = request.get("timeout")
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not timeout > 0  # NaN too
    ):
        raise RequestError("timeout must be a positive number")
    if operation == "review":
        request["conflicts"] = conflict_rows(request.get("conflicts"))
        return request
    _text(request.get("prompt"), "prompt")
    parent = request.get("parent")
    if parent is not None and (
        isinstance(parent, bool) or not isinstance(parent, int) or parent < 1
    ):
        raise RequestError("parent must be a process ID")
    if operation == "confirm" and not isinstance(
        request.get("default", False), bool
    ):
        raise RequestError("default must be a boolean")
    if operation == "choose":
        options = request.get("options")
        if (
            not isinstance(options, list)
            or not options
            or any(not isinstance(option, str) for option in options)
        ):
            raise RequestError("options must be a non-empty string list")
    return request


def check_review_answer(
    conflicts: list[dict[str, object]], answer: object
) -> dict[str, str] | None:
    """Check a review answer against the conflicts it answers.

    Returns:
        ``None`` for a deferral, else the mapping, which names every
        conflict exactly once with a side.

    Raises:
        RequestError: For anything else.
    """
    if answer is None:
        return None
    if not isinstance(answer, dict):
        raise RequestError("review answer must be an object or null")
    expected = {str(item["id"]) for item in conflicts}
    if set(answer) != expected:
        raise RequestError("review answer must name every conflict once")
    if any(value not in SIDES for value in answer.values()):
        raise RequestError("review answer has an unknown side")
    return dict(answer)
