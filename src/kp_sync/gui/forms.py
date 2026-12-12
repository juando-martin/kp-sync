# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Settings records as forms (PLAN 34, 35); no Qt.

A form has one field per key of a record (an endpoint, an application,
a drive alias, a named SSH session), with its default shown and choices
offered, instead of JSON text. :func:`texts` turns a record as the file
has it into the form's texts and :func:`record` turns them back; an
empty text leaves the key out, so its default applies. The record is
then saved and validated as before (``settings.save_record``,
``session_setup``); this module only converts.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass


class FormError(ValueError):
    """A field's text is not a value of its kind; names the field."""


@dataclass(frozen=True)
class Field:
    """One key of a record.

    Kinds: ``text``; ``int`` and ``float``; ``bool`` and ``choice``
    (a list of choices, the first meaning "default"); ``words``, an
    argument list written as shell words (``rclone cat {remote}``);
    ``names``, a comma-separated list; ``reach``, ``auto``, ``false``
    or ``HOST:PORT``.
    """

    key: str
    label: str
    kind: str = "text"
    default: str = ""
    choices: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    required: bool = False
    hint: str = ""


ENDPOINT_TYPES = ("file", "rclone", "command")

ENDPOINT = (
    Field("name", "Name", required=True, hint="cloud"),
    Field("type", "Type", "choice", choices=ENDPOINT_TYPES, required=True),
    Field(
        "path", "Database file", types=("file",), hint="/media/key/pass.kdbx"
    ),
    Field(
        "source",
        "Location",
        "choice",
        default="the path above",
        choices=("runtime",),
        types=("file",),
    ),
    Field(
        "remote", "rclone remote", types=("rclone",), hint="Drive:kp/pass.kdbx"
    ),
    Field(
        "rclone_config",
        "rclone configuration file",
        types=("rclone",),
        default="rclone's own",
    ),
    Field(
        "rclone_transport",
        "rclone transport",
        "choice",
        default="auto",
        choices=("auto", "cli"),
        types=("rclone",),
    ),
    Field(
        "reach_check",
        "Reach check (auto, false or HOST:PORT)",
        "reach",
        default="auto",
        types=("rclone",),
    ),
    Field(
        "reach_timeout",
        "Reach check timeout (seconds)",
        "float",
        default="3",
        types=("rclone",),
    ),
    Field(
        "download",
        "Download command",
        "words",
        default="built in",
        types=("rclone",),
    ),
    Field(
        "upload",
        "Upload command",
        "words",
        default="built in",
        types=("rclone",),
    ),
    Field(
        "fetch",
        "Fetch command (with {file})",
        "words",
        types=("command",),
        required=True,
    ),
    Field(
        "store",
        "Store command (with {file})",
        "words",
        types=("command",),
        required=True,
    ),
    Field(
        "probe",
        "Probe command",
        "words",
        default="none",
        types=("rclone", "command"),
    ),
    Field(
        "probe_is_content_hash",
        "The probe prints a content hash",
        "bool",
        default="false",
        types=("command",),
    ),
    Field("identity", "Identity", default="from the type and location"),
    Field("enabled", "Enabled", "bool", default="true"),
    Field("readonly", "Read only", "bool", default="false"),
    Field("optional", "Optional", "bool", default="false"),
    Field(
        "on_unavailable",
        "When unavailable",
        "choice",
        default="warn",
        choices=("skip", "warn", "fail"),
    ),
    Field("timeout", "Timeout (seconds)", "float", default="30"),
    Field(
        "foreign_writers",
        "Other programs write it",
        "bool",
        default="true for rclone, else false",
    ),
)

APP = (
    Field(
        "command",
        "Command",
        "words",
        default="the predefined one",
        hint="keepassxc {file}",
    ),
    Field("process", "Process names (comma-separated)", "names"),
    Field("reloads", "Reloads the file by itself", "bool", default="false"),
    Field("single_instance", "Single instance", "bool", default="false"),
    Field(
        "discover",
        "Follow one started another way",
        "bool",
        default="true",
    ),
)

ALIAS = (Field("name", "Name shown for the drive", required=True),)

SESSION = (
    Field(
        "target",
        "Remote ([USER@]HOST[:PATH])",
        required=True,
        hint="user@host",
    ),
    Field(
        "mode",
        "Access",
        "choice",
        default="the sessions default",
        choices=("ro", "rw"),
    ),
    Field(
        "mount_dir",
        "Folder on the remote",
        default="the sessions default",
    ),
    Field(
        "unconfined",
        "Unconfined (no bwrap sandbox)",
        "bool",
        default="false",
    ),
)


def applies(field: Field, kind: str | None) -> bool:
    """Whether ``field`` belongs to a record of type ``kind``."""
    return not field.types or kind in field.types


def _text(field: Field, value) -> str:
    if field.kind == "bool" or (field.kind == "reach" and value is False):
        return "true" if value else "false"
    if field.kind == "words":
        return shlex.join(map(str, value))
    if field.kind == "names":
        return ", ".join(map(str, value))
    return str(value)


def texts(value: dict, fields) -> tuple[dict[str, str], dict]:
    """The form's texts for a record, and the keys it has no field for
    or no text for (kept as they are by :func:`record`)."""
    known = {field.key: field for field in fields}

    def empty_list(key, item) -> bool:
        # An empty field means the default; an empty list written in
        # the file (``process = []``: no process names) is not that,
        # so it is kept as it is unless the field is filled in.
        return known[key].kind == "names" and item == []

    shown = {
        key: _text(known[key], item)
        for key, item in value.items()
        if key in known and not empty_list(key, item)
    }
    other = {
        key: item
        for key, item in value.items()
        if key not in known or empty_list(key, item)
    }
    return shown, other


def _value(field: Field, text: str):
    if field.kind == "int":
        try:
            return int(text)
        except ValueError:
            raise FormError(f"{field.label}: a whole number") from None
    if field.kind == "float":
        try:
            number = float(text)
        except ValueError:
            raise FormError(f"{field.label}: a number") from None
        return int(number) if number.is_integer() else number
    if field.kind == "bool":
        if text not in {"true", "false"}:
            raise FormError(f"{field.label}: true or false")
        return text == "true"
    if field.kind == "choice":
        if text not in field.choices:
            raise FormError(
                f"{field.label}: one of {', '.join(field.choices)}"
            )
        return text
    if field.kind == "words":
        try:
            words = shlex.split(text)
        except ValueError as exc:
            raise FormError(f"{field.label}: {exc}") from None
        if not words:
            raise FormError(f"{field.label}: a command")
        return words
    if field.kind == "names":
        return [item.strip() for item in text.split(",") if item.strip()]
    if field.kind == "reach" and text == "false":
        return False
    return text


def record(shown: dict[str, str], other: dict, fields) -> dict:
    """The record for the form's texts; empty texts are left out.

    For an endpoint, only the fields of its ``type`` are kept, so
    changing the type drops the old type's keys. ``other`` (keys the
    form has no field for) is kept; the profile's validation decides.

    Raises:
        FormError: A required field is empty or a text is not a value
            of its field's kind.
    """
    kind = (shown.get("type") or "").strip() or None
    value = dict(other)
    for field in fields:
        text = (shown.get(field.key) or "").strip()
        if not applies(field, kind):
            continue
        if not text:
            if field.required:
                raise FormError(f"{field.label}: required")
            continue
        value[field.key] = _value(field, text)
    return value
