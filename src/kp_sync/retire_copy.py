# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Retire a machine's hub or a cloud copy (``kp-sync retire-copy``).

Brings ``keep_days`` expiry forward for one ``hub:`` or ``cloud:``
record: a copy marker in the shared history hides it and its older
records from any store; a machine or remote still in use records itself
again at its next sync. It touches no database copy, base, endpoint or
file. See "Retired machines and cloud copies" in the history design
chapter (PLAN 32).
"""

from __future__ import annotations

import shlex
from typing import Callable


def _record_lines(report: dict) -> list[str]:
    identity = report["identity"]
    if report["version"] is None:
        marker = report["marker"]
        if marker is not None:
            return [
                f"{identity} was retired on {marker['at'][:10]} by "
                f"{marker['host']}; it has no record now."
            ]
        return [f"{identity}: no record in the history."]
    lines = [
        f"{identity} ({report['host']}): holds version "
        f"{report['version'][:12]}, last recorded {report['recorded_at']}."
    ]
    if report["held_by"]:
        lines.append(
            "That version, or a later one, is also held by: "
            + ", ".join(report["held_by"])
            + "."
        )
    return lines


def _store_lines(stores: dict, *, applied: bool) -> list[str]:
    lines = []
    for name, outcome in sorted(stores.items()):
        if applied:
            lines.append(f"Shared store {name}: {outcome}.")
        elif outcome == "unavailable":
            lines.append(
                f"Shared store {name}: unavailable; the preview may miss "
                "records from it."
            )
    return lines


def retire(
    engine,
    copy: str,
    *,
    confirm: str | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Preview (no ``confirm``) or apply a copy retirement.

    Returns 0 on success, 3 when shared publication is incomplete and
    1 when blocked.
    """
    if confirm is None:
        report = engine.copy_retire_preview(copy)
        for line in _record_lines(report):
            out(line)
        for line in _store_lines(report["shared_stores"], applied=False):
            out(line)
        for warning in report["warnings"]:
            out(f"Note: {warning}.")
        if report["blockers"]:
            for reason in report["blockers"]:
                out(f"Blocked: {reason}.")
            return 1
        if not report["eligible"]:
            out("Nothing to retire.")
            return 0
        out(
            "Preview only. To apply: "
            + shlex.join(
                [
                    "kp-sync",
                    "retire-copy",
                    copy,
                    "--confirm",
                    report["identity"],
                ]
            )
        )
        return 0
    result = engine.retire_copy(copy, confirm=confirm)
    for line in _record_lines(result):
        out(line)
    out(
        "Retired in runtime history."
        if result["changed"]
        else "The history had no record of it any more."
    )
    incomplete = bool(result["publication_error"])
    for line in _store_lines(result["shared_stores"], applied=True):
        out(line)
    for outcome in result["shared_stores"].values():
        if (
            outcome in {"unavailable", "awaiting publication"}
            or outcome.startswith("failed:")
        ) and result["changed"]:
            incomplete = True
    if result["publication_error"]:
        out(f"Publication failed: {result['publication_error']}.")
    if incomplete:
        out(
            "The marker is published by the next sync that reaches those "
            "stores."
        )
    if result["changed"] and result["kind"] == "hub":
        out(
            "If that machine syncs again, it is recorded again. Retiring "
            "does not revoke its access."
        )
    return 3 if incomplete else 0
