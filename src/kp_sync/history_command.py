# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Render retained baseline versions and runtime backups for the CLI."""

import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path

from pykeepass import PyKeePass
from pykeepass.exceptions import CredentialsError

from kp_sync.baseline import BaselineManager
from kp_sync.config import Config
from kp_sync.credentials import CredentialError, CredentialProvider
from kp_sync.engine import SyncEngine, endpoints_from_config
from kp_sync.kdbx import KdbxError, inspect_kdbx
from kp_sync.paths import ensure_private_directory, ensure_run_dir
from kp_sync.ui.none import NoneUI


def history_text(
    config: Config,
    *,
    run_directory: str | os.PathLike[str] | None = None,
    credentials: CredentialProvider | None = None,
) -> str:
    """Return formatted history and backup details for one profile.

    Baseline stores may be contacted to load history. Counts appear only
    if a cached password opens the base; no prompt is shown.
    """
    data = history_data(
        config, run_directory=run_directory, credentials=credentials
    )
    database = data["database"]
    lines = [
        (
            f"Database: root group {database['root_uuid']} (recorded "
            f"{database['recorded_at']} by {database['host']})"
            if database is not None
            else (
                "Database: not recorded yet (learned at the next commit "
                "made with the password, or with `kp-sync history "
                "--record-database`)"
            )
        )
    ]
    for foreign in data["foreign"]:
        lines.append(
            f"  {foreign['store']}: history of another database (root "
            f"group {foreign['root_uuid']}); not shown"
        )
    lines.append("Retained versions:")
    if not data["versions"]:
        lines.append("  (none)")
    for version in data["versions"]:
        parents = ", ".join(version["parents"]) or "(root)"
        lines.append(
            f"  {version['sha']}  {version['time']}  {version['host']}  "
            f"parents: {parents}  entries: {_count(version['entries'])}"
        )
    lines.append("Backups from this boot:")
    if not data["backups"]:
        lines.append("  (none)")
    for backup in data["backups"]:
        lines.append(
            f"  {backup['name']}  entries: {_count(backup['entries'])}"
        )
    return "\n".join(lines) + "\n"


def _count(entries: int | None) -> str:
    return "unavailable" if entries is None else str(entries)


def history_data(
    config: Config,
    *,
    run_directory: str | os.PathLike[str] | None = None,
    credentials: CredentialProvider | None = None,
) -> dict:
    """Return the retained history and this boot's backups as data.

    Baseline stores may be contacted to load history. ``entries`` is
    the entry count when a cached password opens the base, else
    ``None``; no prompt is shown. Nothing secret is returned: hashes,
    times, hosts, file names and counts.

    Returns:
        ``database`` (``root_uuid``, ``recorded_at``, ``host``; ``None``
        when not recorded), ``foreign`` (``store``, ``root_uuid``),
        ``versions`` (newest first: ``sha``, ``time``, ``host``,
        ``generation``, ``parents``, ``entries``) and ``backups``
        (newest first: ``name``, ``sha256``, ``entries``).
    """
    runtime = (
        Path(run_directory)
        if run_directory is not None
        else ensure_run_dir(config.profile)
    )
    temporary_root = ensure_private_directory(runtime / "tmp")
    engine = SyncEngine(
        config,
        endpoints_from_config(config, runtime, remove_stale_drives=False),
        run_directory=runtime,
        ui=NoneUI(),
    )
    baseline = BaselineManager(
        runtime,
        engine.baseline_stores,
        keep_days=config.baseline["keep_days"],
    )
    with tempfile.TemporaryDirectory(
        dir=temporary_root, prefix="history-"
    ) as name:
        state = baseline.load(Path(name))

    provider = credentials or CredentialProvider(config)
    try:
        password = provider.cached_password()
    except CredentialError as exc:
        from kp_sync.log import info

        info(f"cached password is unavailable for history counts: {exc}")
        password = None
    key_file = (
        config.key_file
        if config.key_file is not None and config.key_file.is_file()
        else None
    )
    database = (
        {
            "root_uuid": str(state.database.root_uuid),
            "recorded_at": state.database.recorded_at,
            "host": state.database.host,
        }
        if state.database is not None
        else None
    )
    foreign = [
        {"store": name, "root_uuid": str(root)}
        for name, root in sorted(baseline.foreign.items())
    ]
    versions = []
    for version in sorted(
        state.versions.values(),
        key=lambda item: (item.generation, item.time, item.host, item.sha),
        reverse=True,
    ):
        base = runtime / "bases" / f"{version.sha}.kdbx"
        versions.append(
            {
                "sha": version.sha,
                "time": version.time,
                "host": version.host,
                "generation": version.generation,
                "parents": list(version.parents),
                "entries": _entry_count(base, version.sha, password, key_file),
            }
        )

    backups = []
    backup_dir = runtime / "backups"
    if os.path.lexists(backup_dir):
        metadata = backup_dir.lstat()
        if (
            backup_dir.is_symlink()
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise RuntimeError("backup path is not a real directory")
        for backup in sorted(
            backup_dir.glob("*.kdbx"), key=lambda item: item.name, reverse=True
        ):
            metadata = backup.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                raise RuntimeError(
                    f"backup is not a private regular user-owned file: "
                    f"{backup.name}"
                )
            try:
                digest = inspect_kdbx(backup).sha256
            except (OSError, KdbxError) as exc:
                raise RuntimeError(
                    f"invalid backup {backup.name}: {exc}"
                ) from exc
            backups.append(
                {
                    "name": backup.name,
                    "sha256": digest,
                    "entries": _entry_count(
                        backup, digest, password, key_file
                    ),
                }
            )
    return {
        "database": database,
        "foreign": foreign,
        "versions": versions,
        "backups": backups,
    }


def history_store_checks(
    config: Config,
    *,
    run_directory: str | os.PathLike[str] | None = None,
    stores=None,
) -> list[tuple[str, bool, str]]:
    """Read each history store and check which database it records.

    Returns ``(name, ok, message)`` triples for ``doctor --history``.
    Stores are read as ``history`` reads them (cloud and attached
    drives are contacted; the persistent history cache is not changed).
    No password is used, nothing is written to any store and stale
    drive records are left to the daemon. Each store is read on its
    own, so one unreadable store does not hide the others; all of them
    together are then checked as a sync loads them. ``stores``
    replaces the configured stores (tests).
    """
    try:
        return _history_store_checks(config, run_directory, stores)
    except Exception as exc:
        # One failed check: doctor's other results are still shown.
        return [("history", False, f"history stores cannot be set up: {exc}")]


def _history_store_checks(config, run_directory, stores):
    from kp_sync.baseline import store_location
    from kp_sync.config import baseline_store_problems
    from kp_sync.state import HistoryState, StateError

    read_errors = (StateError, OSError, RuntimeError, ValueError)
    runtime = (
        Path(run_directory)
        if run_directory is not None
        else ensure_run_dir(config.profile)
    )
    ensure_private_directory(runtime)
    temporary_root = ensure_private_directory(runtime / "tmp")
    if stores is None:
        stores = SyncEngine(
            config,
            endpoints_from_config(config, runtime, remove_stale_drives=False),
            run_directory=runtime,
            ui=NoneUI(),
        ).baseline_stores
    keep_days = config.baseline["keep_days"]
    cache_path = runtime / "state.json"
    failures = {}
    alone = {}
    together = BaselineManager(runtime, (), keep_days=keep_days)
    state = problem = None
    with tempfile.TemporaryDirectory(
        dir=temporary_root, prefix="doctor-"
    ) as name:
        temporary = Path(name)
        empty = ensure_private_directory(temporary / "runtime")
        for index, store in enumerate(stores):
            # Without the runtime cache, which is judged separately.
            manager = BaselineManager(empty, (store,), keep_days=keep_days)
            directory = ensure_private_directory(temporary / f"store-{index}")
            try:
                alone[store.name] = manager.load(
                    directory, read_only=True, report_foreign=False
                )
            except read_errors as exc:
                failures[store.name] = exc
                continue
            if manager.snapshots.get(store.name) is None:
                alone[store.name] = None
            if manager.publication_outcomes[store.name] == "unavailable":
                failures[store.name] = None
        try:
            HistoryState.load(cache_path)
        except read_errors as exc:
            problem = (
                f"the runtime history cache {cache_path} cannot be read: {exc}"
            )
        else:
            together = BaselineManager(
                runtime,
                tuple(item for item in stores if item.name not in failures),
                keep_days=keep_days,
            )
            try:
                state = together.load(
                    ensure_private_directory(temporary / "together"),
                    read_only=True,
                    report_foreign=False,
                )
            except read_errors as exc:
                # For example, two histories of one database.
                problem = f"history stores cannot be used: {exc}"
    if problem is not None:
        checks = [("history", False, problem)]
    elif state.database is None:
        checks = [
            (
                "history",
                True,
                "WARNING: no store records the database yet "
                "(learned at the next commit made with the password, or "
                "with `kp-sync history --record-database`)",
            )
        ]
    else:
        checks = [
            (
                "history",
                True,
                f"database root group {state.database.root_uuid}",
            )
        ]
    read = {store.endpoint.name for store in stores}
    for name in config.baseline["stores"]:
        if name not in read:
            problems = baseline_store_problems(config.endpoints, [name])
            reason = (
                problems[0]
                if problems
                else "no attached drive (or it is decommissioned)"
            )
            checks.append(
                (f"history:{name}", True, f"WARNING: {reason}; not checked")
            )
    for store in stores:
        location = store_location(store)
        ok = True
        if store.name in failures:
            exc = failures[store.name]
            ok = exc is None
            message = (
                f"WARNING: {location} is unavailable"
                if ok
                else f"{location} cannot be read: {exc}"
            )
        elif store.name in together.foreign:
            ok = False
            message = (
                f"{location} holds the history of another database "
                f"(root group {together.foreign[store.name]}, not "
                f"{state.database.root_uuid}): wrong `remote` or "
                "`[baseline] dir`? Syncs leave it out"
            )
        else:
            message = _store_summary(
                location,
                alone[store.name],
                compared=problem is None,
                recorded=state is not None and state.database is not None,
            )
        checks.append((f"history:{store.endpoint.name}", ok, message))
    return checks


def _store_summary(location, stored, *, compared: bool, recorded: bool) -> str:
    """Describe one readable store; ``compared`` with the others."""
    if stored is None:
        return (
            f"WARNING: {location} holds no history yet "
            "(the next sync publishes it)"
        )
    count = f"{len(stored.versions)} version(s)"
    if stored.database is None:
        return f"WARNING: {location}: {count}, no database record yet " + (
            "(the next sync publishes it)"
            if recorded
            else "(learned at the next commit made with the password, "
            "or with `kp-sync history --record-database`)"
        )
    if compared:
        return f"{location}: this database's history ({count})"
    # Not known to be this profile's database.
    return (
        f"{location}: {count}, database root group "
        f"{stored.database.root_uuid}"
    )


def _entry_count(
    path: Path,
    expected_sha: str,
    password: str | None,
    key_file: Path | None,
) -> int | None:
    if not os.path.lexists(path):
        return None
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
        raise RuntimeError(
            f"history file is not private and regular: {path.name}"
        )
    if password is None:
        return None
    try:
        info = inspect_kdbx(path)
        if info.sha256 != expected_sha:
            raise RuntimeError(f"history base has the wrong hash: {path.name}")
        database = PyKeePass(
            str(path),
            password,
            keyfile=str(key_file) if key_file is not None else None,
        )
    except CredentialsError:
        return None
    except (OSError, KdbxError) as exc:
        raise RuntimeError(
            f"cannot inspect history file {path.name}: {exc}"
        ) from exc
    return len(database.entries)
