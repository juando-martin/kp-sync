# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Record a history's database explicitly (PLAN 20).

See "Database identity" in the history design chapter.
"""

import tempfile
from pathlib import Path

from pykeepass import PyKeePass
from pykeepass.exceptions import CredentialsError

from kp_sync import drive_key
from kp_sync.access_names import ACCESS_LOCK_FILE
from kp_sync.baseline import BaselineManager, store_location
from kp_sync.config import validate_hub_encryption
from kp_sync.endpoints.base import EndpointFingerprint, EndpointUnavailable
from kp_sync.engine import SyncEngine, SyncError
from kp_sync.history import ancestors
from kp_sync.kdbx import KdbxError, inspect_kdbx
from kp_sync.lock import file_lock
from kp_sync.state import HistoryState, database_record
from kp_sync.verify import root_group_uuid

NOT_RECORDED = "not recorded yet"


def record_database(engine: SyncEngine) -> dict[str, object]:
    """Record the database of this machine's hub in its history.

    The hub's bytes must be a version of the history, so the record is
    provably both the user's database and the history's. The password
    is asked for without holding any lock; the hub and the history are
    checked again before anything is written. The database is not
    modified. A history already recorded here is only compared with
    its stores.

    Args:
        engine: Engine of the profile, with its endpoints, stores,
            credentials and UI.

    Returns:
        ``root_uuid``, ``recorded_at``, ``host``, ``changed``,
        ``shared_stores`` and ``publication_error``.

    Raises:
        SyncError: If the hub is not a known version or cannot be
            opened, or the history records another database or a store
            holds an unrelated history.
    """
    config = engine.config
    validate_hub_encryption(config)
    engine._ensure_runtime_dirs()
    state_path = engine.run_directory / "state.json"
    known = HistoryState.load(state_path).database is not None
    with tempfile.TemporaryDirectory(
        dir=engine.run_directory / "tmp", prefix="database-"
    ) as name:
        temporary = Path(name)
        copy = temporary / "hub.kdbx"
        opened = None if known else _open_hub(engine, state_path, copy)
        with (
            file_lock(
                engine.run_directory / ACCESS_LOCK_FILE,
                config.sync["lock_timeout"],
            ),
            file_lock(
                engine.run_directory / "lock", config.sync["lock_timeout"]
            ),
        ):
            engine._credentials_hook("begin_run")
            try:
                if opened is None:
                    return _compare(engine, temporary)
                return _write(engine, temporary, copy, *opened)
            finally:
                engine._credentials_hook("end_run")


def _load(engine: SyncEngine, temporary: Path, *, read_only: bool):
    baseline = BaselineManager(
        engine.run_directory,
        engine.baseline_stores,
        keep_days=engine.config.baseline["keep_days"],
    )
    state = baseline.load(temporary, read_only=read_only)
    # Never publish to an attached decommissioned drive.
    engine._baseline = baseline
    engine._exclude_decommissioned(state.decommissioned())
    return baseline, state


def _compare(engine: SyncEngine, temporary: Path) -> dict[str, object]:
    """Report which stores have the record; write nothing."""
    baseline, state = _load(engine, temporary, read_only=True)
    for store in baseline.available:
        baseline.publication_outcomes[store.name] = (
            "recorded"
            if baseline.states[store.name].database is not None
            else NOT_RECORDED
        )
    return _report(state.database, baseline, changed=False)


def _write(
    engine: SyncEngine,
    temporary: Path,
    copy: Path,
    sha: str,
    root_uuid: str,
) -> dict[str, object]:
    # Nothing was locked while the password was asked for.
    try:
        unchanged = (
            EndpointFingerprint.from_file(engine.config.hub).sha256 == sha
        )
    except OSError:
        unchanged = False
    if not unchanged:
        raise SyncError("the hub changed meanwhile; run the command again")
    baseline, state = _load(engine, temporary, read_only=False)
    recorded = state.database
    if recorded is not None and recorded.root_uuid != root_uuid:
        raise SyncError(
            f"the history records another database (root group "
            f"{recorded.root_uuid}, by {recorded.host}) than this "
            f"machine's hub ({root_uuid}); nothing was changed"
        )
    if sha not in state.versions:
        raise SyncError("the history changed meanwhile; run the command again")
    _refuse_unrelated(baseline, state, sha)
    if recorded is None:
        state.database = database_record(root_uuid, engine.config.host)
    engine.save_runtime_history(state)
    problem = None
    try:
        baseline.save(state, temporary, sources={sha: copy})
    except Exception as exc:
        problem = f"{type(exc).__name__}: {exc}"
    return _report(
        state.database, baseline, changed=recorded is None, problem=problem
    )


def _refuse_unrelated(
    baseline: BaselineManager, state: HistoryState, sha: str
) -> None:
    """Never give a store of unrelated versions this database's record.

    The next sync would trust it, install the database there and take
    the two histories for one (see the empty cloud folder rule). A
    pendrive unused for so long that every version it knew was pruned
    is refused as well, until a sync has updated it.
    """
    lineage = ancestors(sha, state.versions)
    for store in baseline.available:
        stored = baseline.states[store.name]
        if (
            stored.versions
            and stored.database is None
            and not (stored.versions.keys() & lineage)
            and not any(
                sha in ancestors(item, state.versions)
                for item in stored.versions
            )
        ):
            raise SyncError(
                f"{store_location(store)} holds only versions unrelated to "
                "this machine's hub, and no database record: the folder of "
                "another database (wrong `remote` or `[baseline] dir`)? "
                "Nothing was changed"
            )


def _open_hub(
    engine: SyncEngine, state_path: Path, copy: Path
) -> tuple[str, str]:
    """Return the version and root group UUID of the hub, via a copy."""
    try:
        engine.hub.fetch(copy)
        sha = inspect_kdbx(copy).sha256
    except (EndpointUnavailable, KdbxError) as exc:
        raise SyncError(f"the hub cannot be read: {exc}") from exc
    if sha not in HistoryState.load(state_path).versions:
        raise SyncError(
            "this machine's hub is not a version of the history; run "
            "`kp-sync sync` first"
        )
    engine._credential_probes = (copy,)
    engine._browser_attempted = False
    try:
        password, key_file = engine._request_credentials()
    except drive_key.KeyFileAway as exc:
        raise SyncError(engine._key_file_absent(exc)) from exc
    finally:
        # A password from KeePassXC is for this operation only.
        engine._browser_credentials = None
        engine._transient_passwords.clear()
        engine._known_credentials.clear()
    if password is None or (key_file is None and engine.config.key_file):
        raise SyncError(
            "recording the database needs a password"
            + (
                ""
                if engine.config.key_file is None
                else " and readable key file"
            )
        )
    try:
        database = PyKeePass(
            str(copy),
            password=password,
            keyfile=str(key_file) if key_file is not None else None,
        )
    except CredentialsError as exc:
        if drive_key.is_away(key_file):
            raise SyncError(str(drive_key.KeyFileAway(key_file))) from exc
        raise SyncError(
            "the password and key file do not open the hub; `kp-sync "
            "forget` drops a cached password"
        ) from exc
    except Exception as exc:
        if drive_key.is_away(key_file):
            raise SyncError(str(drive_key.KeyFileAway(key_file))) from exc
        # pykeepass raises assorted parser errors.
        raise SyncError(
            f"the hub cannot be opened: {type(exc).__name__}"
        ) from exc
    root_uuid = root_group_uuid(database)
    if root_uuid is None:
        raise SyncError("the hub's root group has no valid UUID")
    return sha, root_uuid


def _report(record, baseline, *, changed, problem=None):
    outcomes = dict(baseline.publication_outcomes)
    # Only the first reachable cloud is published to.
    for store in [item for item in baseline.available if item.cloud][1:]:
        outcomes[store.name] = "not published to (another cloud comes first)"
    return {
        "root_uuid": record.root_uuid,
        "recorded_at": record.recorded_at,
        "host": record.host,
        "changed": changed,
        "shared_stores": outcomes,
        "publication_error": problem,
    }


def record_text(report: dict[str, object]) -> str:
    """Describe a report of :func:`record_database`."""
    lines = [
        (
            f"Database recorded: root group {report['root_uuid']}"
            if report["changed"]
            else (
                f"Database already recorded: root group "
                f"{report['root_uuid']} ({report['recorded_at']} by "
                f"{report['host']})"
            )
        )
    ]
    lines += [
        f"  {name}: {outcome}"
        for name, outcome in sorted(report["shared_stores"].items())
    ]
    if report["publication_error"]:
        lines.append(f"  not published: {report['publication_error']}")
    if not report["shared_stores"]:
        lines.append("  No history store is reachable: only in this session.")
    if incomplete(report):
        lines.append(
            "  The next sync that reaches the stores publishes it; after a "
            "reboot before that, run this command again."
        )
    return "\n".join(lines) + "\n"


def incomplete(report: dict[str, object]) -> bool:
    """Return whether some shared store lacks the record."""
    outcomes = report["shared_stores"].values()
    return (
        bool(report["publication_error"])
        or not outcomes
        or any(
            outcome in {"unavailable", "awaiting publication", NOT_RECORDED}
            or outcome.startswith("failed:")
            for outcome in outcomes
        )
    )
