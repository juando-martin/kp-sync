# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""What the window's Help menu says about kp-sync (PLAN 36); no Qt.

Read from the installed package's metadata, or, run from a source
checkout, from its ``pyproject.toml`` and Git (the window then names
the checkout's revision, so it is not mistaken for the installed
release). Nothing is contacted.
"""

from __future__ import annotations

import importlib.metadata
import platform
import subprocess
from pathlib import Path

import kp_sync

COPYRIGHT = "Copyright (C) 2026 Juan Domingo Martín"


def checkout_root(package_file: str | None = None) -> Path | None:
    """The source checkout this ``kp_sync`` is imported from (``src/``
    layout, with ``.git``), or ``None`` for an installed package."""
    package = Path(package_file or kp_sync.__file__).resolve().parent
    root = package.parent.parent
    if (
        package.parent.name == "src"
        and (root / "pyproject.toml").is_file()
        and (root / ".git").exists()
    ):
        return root
    return None


def checkout_revision(root: Path, runner=subprocess.run) -> str:
    """``git describe`` of the checkout (``-dirty`` with uncommitted
    changes), or ``unknown revision`` when Git cannot say."""
    from kp_sync.log import logged

    try:
        result = logged(runner)(
            ["git", "-C", str(root), "describe", "--tags", "--always"]
            + ["--dirty"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown revision"
    return (result.stdout or "").strip() or "unknown revision"


def _installed_metadata():
    # Only the distribution this kp_sync was imported from: a checkout
    # run on a machine with a release installed must not show the
    # release's metadata as its own.
    try:
        distribution = importlib.metadata.distribution("kp-sync")
    except importlib.metadata.PackageNotFoundError:
        return None
    located = Path(distribution.locate_file("kp_sync/__init__.py"))
    try:
        same = located.resolve() == Path(kp_sync.__file__).resolve()
    except OSError:
        same = False
    return distribution.metadata if same else None


def _checkout_metadata(root: Path) -> dict:
    import tomllib

    try:
        with open(root / "pyproject.toml", "rb") as stream:
            project = tomllib.load(stream).get("project") or {}
    except (OSError, ValueError):
        return {}
    return project


_DETECT = object()


def project_info(*, root=_DETECT, revision=None) -> dict:
    """Version, summary, license, links (``urls``: label -> URL) and
    ``checkout``: ``None``, or the checkout's revision and folder.

    ``root`` (a checkout folder, or ``None`` for an installed
    package) defaults to :func:`checkout_root`; ``revision`` to
    :func:`checkout_revision`.
    """
    info = {
        "version": kp_sync.__version__,
        "summary": "Synchronize a KeePass database across trusted copies",
        "license": "GPL-3.0-or-later",
        "urls": {},
        "checkout": None,
    }
    root = checkout_root() if root is _DETECT else root
    urls = {}
    if root:
        project = _checkout_metadata(root)
        info["checkout"] = {
            "revision": (revision or checkout_revision)(root),
            "folder": str(root),
        }
        info["summary"] = project.get("description") or info["summary"]
        if isinstance(project.get("license"), str):
            info["license"] = project["license"]
        urls = dict(project.get("urls") or {})
    else:
        metadata = _installed_metadata()
        if metadata is None:
            return info
        info["summary"] = metadata.get("Summary") or info["summary"]
        info["license"] = metadata.get("License-Expression") or info["license"]
        for entry in metadata.get_all("Project-URL") or ():
            label, _, url = entry.partition(",")
            urls[label.strip()] = url.strip()
    for label, url in urls.items():
        if isinstance(url, str) and url.startswith("https://"):
            info["urls"][str(label)] = url
    return info


def about_text(info: dict, qt_version: str = "") -> str:
    """The About box's plain text."""
    lines = [f"kp-sync {info['version']}", info["summary"]]
    checkout = info.get("checkout")
    if checkout:
        lines.append(
            f"Running from a source checkout, not an installed release: "
            f"{checkout['revision']} in {checkout['folder']}"
        )
    lines += [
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
