# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Allow-list entries of a relay, parsed for configuration checks.

The relay program (``remote.py``, which cannot import kp-sync) matches
peers against the same entries; a test checks that both classify a
table of entries alike. Matching itself, with forward-confirmed reverse
DNS, happens only in the relay program.
"""

import ipaddress
import re

#: The entry kinds, in the order they are tried.
KINDS = ("any", "address", "network", "glob", "one-label", "labels", "name")

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_OCTET = re.compile(r"(?:\*|0|[1-9][0-9]{0,2})\Z")


def _is_name(name):
    return bool(name) and all(_LABEL.match(x) for x in name.split("."))


def parse_entry(text):
    """Classify one ``allowed_hosts`` entry.

    Args:
        text: The entry as configured.

    Returns:
        ``(kind, value)``: kind is one of :data:`KINDS`; value is the
        normalized address, network, glob or lower-case name (suffix).

    Raises:
        ValueError: The entry is not valid.
    """
    if not isinstance(text, str) or not text or text != text.strip():
        raise ValueError(f"invalid allow-list entry: {text!r}")
    if text == "*":
        return "any", "*"
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return "address", str(address)
    if "/" in text:
        try:
            return "network", str(ipaddress.ip_network(text, strict=False))
        except ValueError:
            raise ValueError(f"invalid network: {text!r}") from None
    parts = text.split(".")
    if len(parts) == 4 and "*" in parts:
        if not all(
            _OCTET.match(p) and (p == "*" or int(p) <= 255) for p in parts
        ):
            raise ValueError(f"invalid address pattern: {text!r}")
        return "glob", text
    lower = text.lower()
    if lower.startswith("**."):
        kind, name = "labels", lower[3:]
    elif lower.startswith("*."):
        kind, name = "one-label", lower[2:]
    else:
        kind, name = "name", lower
    if not _is_name(name):
        raise ValueError(f"invalid host name: {text!r}")
    return kind, name


def parse_entries(entries):
    """Validate a non-empty list; return its ``(kind, value)`` pairs.

    Raises:
        ValueError: The list is empty or an entry is invalid.
    """
    if not isinstance(entries, list) or not entries:
        raise ValueError("allowed_hosts must be a non-empty list")
    return [parse_entry(entry) for entry in entries]


def covers(entries, peer):
    """Whether ``entries`` admit the IP address ``peer`` without a name
    lookup (any, address, network or address pattern); host-name entries
    are not resolved, so they never count. For display only (PLAN 40):
    the relay program decides."""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    for entry in entries:
        try:
            kind, value = parse_entry(entry)
        except ValueError:
            continue
        if kind == "any" or (kind == "address" and value == str(address)):
            return True
        if kind == "network" and address in ipaddress.ip_network(value):
            return True
        if kind == "glob" and address.version == 4:
            octets = str(address).split(".")
            if all(p in ("*", o) for p, o in zip(value.split("."), octets)):
                return True
    return False
