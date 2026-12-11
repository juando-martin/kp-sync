# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""What the window's Help menu says about kp-sync (PLAN 36); no Qt.

Read from the installed package's metadata, so nothing is contacted;
a checkout run without an installation shows no links.
"""

from __future__ import annotations

import importlib.metadata
import platform

import kp_sync

COPYRIGHT = "Copyright (C) 2026 Juan Domingo Martín"


def project_info() -> dict:
    """Version, summary, license and links (``urls``: label -> URL)."""
    info = {
        "version": kp_sync.__version__,
        "summary": "Synchronize a KeePass database across trusted copies",
        "license": "GPL-3.0-or-later",
        "urls": {},
    }
    try:
        metadata = importlib.metadata.metadata("kp-sync")
    except importlib.metadata.PackageNotFoundError:
        return info
    info["summary"] = metadata.get("Summary") or info["summary"]
    info["license"] = metadata.get("License-Expression") or info["license"]
    for entry in metadata.get_all("Project-URL") or ():
        label, _, url = entry.partition(",")
        url = url.strip()
        if url.startswith("https://"):
            info["urls"][label.strip()] = url
    return info


def about_text(info: dict, qt_version: str = "") -> str:
    """The About box's plain text."""
    lines = [
        f"kp-sync {info['version']}",
        info["summary"],
        "",
        COPYRIGHT,
        f"License: {info['license']}. This program comes with ABSOLUTELY "
        "NO WARRANTY; it is free software, and you may redistribute it "
        "under the terms of the GNU General Public License, version 3 or "
        "later.",
        "",
        f"Python {platform.python_version()}"
        + (f", Qt {qt_version}" if qt_version else ""),
    ]
    urls = info.get("urls") or {}
    if urls:
        lines.append("")
        lines.extend(f"{label}: {url}" for label, url in urls.items())
    return "\n".join(lines)
