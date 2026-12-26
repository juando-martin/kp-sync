# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Model and query the immutable version DAG shared by copies."""

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from typing import Iterable

#: Hashes of pruned versions a history remembers, some 80 bytes each.
SUPERSEDED_LIMIT = 1000


class HistoryError(ValueError):
    """Raised when a version record or history graph is invalid."""

    pass


def _timestamp_key(value: str) -> float:
    if not isinstance(value, str):
        raise HistoryError(f"invalid timestamp: {value!r}")
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise HistoryError(f"invalid timestamp: {value!r}") from exc
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.timestamp()


@dataclass(frozen=True)
class Version:
    """Immutable database version and its ancestry metadata.

    The version identifier is the file's SHA-256. ``generation`` orders
    commits across parent branches, while ``content_hash`` can identify
    equivalent database content after a plain re-save.
    """

    sha: str
    parents: tuple[str, ...]
    generation: int
    host: str
    time: str
    content_hash: str | None = None
    size: int = 0

    def __post_init__(self) -> None:
        if not _is_sha256(self.sha):
            raise HistoryError(f"invalid SHA-256 version id: {self.sha!r}")
        if not isinstance(self.parents, tuple) or any(
            not _is_sha256(item) for item in self.parents
        ):
            raise HistoryError(f"invalid parent version id for {self.sha}")
        if self.sha in self.parents:
            raise HistoryError("a version cannot be its own parent")
        if len(set(self.parents)) != len(self.parents):
            raise HistoryError(f"duplicate parents for version {self.sha}")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or isinstance(self.size, bool)
            or not isinstance(self.size, int)
            or self.generation < 0
            or self.size < 0
        ):
            raise HistoryError(
                "version generation and size must not be negative"
            )
        if not isinstance(self.host, str) or not self.host:
            raise HistoryError("version host must be a non-empty string")
        if self.content_hash is not None and not _is_sha256(self.content_hash):
            raise HistoryError("content hash must be a SHA-256 hex string")
        _timestamp_key(self.time)

    @classmethod
    def create(
        cls,
        sha: str,
        parents: Iterable[str],
        host: str,
        *,
        time: str | None = None,
        content_hash: str | None = None,
        size: int = 0,
        versions: dict[str, "Version"] | None = None,
    ) -> "Version":
        """Create a version with generation derived from known parents.

        Raises:
            HistoryError: If a parent or record is invalid.
        """
        graph = versions or {}
        parent_tuple = tuple(sorted(set(parents)))
        missing = set(parent_tuple) - graph.keys()
        if missing:
            raise HistoryError(
                f"unknown parent version(s): {', '.join(sorted(missing))}"
            )
        generation = 1 + max(
            (graph[parent].generation for parent in parent_tuple), default=0
        )
        return cls(
            sha=sha,
            parents=parent_tuple,
            generation=generation,
            host=host,
            time=time or datetime.now(timezone.utc).isoformat(),
            content_hash=content_hash,
            size=size,
        )


@dataclass(frozen=True)
class CopyRecord:
    """Last synchronized version and observation data for one copy."""

    version: str
    generation: int
    synced_at: str
    host: str
    sha256: str | None = None
    remote_hashes: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _is_sha256(self.version):
            raise HistoryError("copy record version must be a SHA-256 hash")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise HistoryError("copy record generation must not be negative")
        if not isinstance(self.host, str) or not self.host:
            raise HistoryError("copy record host must be a non-empty string")
        if self.sha256 is not None and not _is_sha256(self.sha256):
            raise HistoryError(
                "copy record file hash must be a SHA-256 hex string"
            )
        if not isinstance(self.remote_hashes, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in self.remote_hashes.items()
        ):
            raise HistoryError(
                "copy record remote hashes must be string pairs"
            )
        _timestamp_key(self.synced_at)


def validate_graph(versions: dict[str, Version]) -> None:
    """Validate keys, parent links and generation order.

    Generations that grow from parent to child also rule out cycles.
    """
    for sha, version in versions.items():
        if sha != version.sha:
            raise HistoryError(
                f"version map key does not match its SHA: {sha}"
            )
        for parent in version.parents:
            if parent not in versions:
                raise HistoryError(
                    f"version {sha} has unknown parent {parent}"
                )
            if versions[parent].generation >= version.generation:
                raise HistoryError(
                    f"version {sha} has a parent with a newer generation"
                )


def raise_generations(versions: dict[str, Version]) -> dict[str, Version]:
    """Return the graph with every generation above its parents'.

    A union of parents can give a version, committed by two hosts, a
    parent newer than its earliest record. Raising it, and then its
    descendants, keeps generations usable as an ancestry order. Unknown
    parents are left to :func:`validate_graph`.

    Raises:
        HistoryError: If the graph has a cycle.
    """
    try:
        order = tuple(
            TopologicalSorter(
                {sha: version.parents for sha, version in versions.items()}
            ).static_order()
        )
    except CycleError as exc:
        raise HistoryError(
            f"cycle in version history at {exc.args[1][0]}"
        ) from exc
    raised = dict(versions)
    for sha in order:
        version = raised.get(sha)
        if version is None:
            continue
        needed = 1 + max(
            (
                raised[parent].generation
                for parent in version.parents
                if parent in raised
            ),
            default=-1,
        )
        if version.generation < needed:
            raised[sha] = replace(version, generation=needed)
    return raised


def ancestors(
    version: str, versions: dict[str, Version], *, include_self: bool = True
) -> set[str]:
    """Return known ancestors, optionally including ``version``."""
    if version not in versions:
        return set()
    found: set[str] = {version} if include_self else set()
    pending = list(versions[version].parents)
    while pending:
        parent = pending.pop()
        if parent not in found:
            found.add(parent)
            pending.extend(versions[parent].parents)
    return found


def is_ancestor(
    ancestor: str, descendant: str, versions: dict[str, Version]
) -> bool:
    """Return whether ``ancestor`` is in ``descendant``'s lineage."""
    return ancestor in ancestors(descendant, versions)


def merge_base(
    left: str, right: str, versions: dict[str, Version]
) -> str | None:
    """Return the newest shared ancestor of two versions, if any."""
    common = ancestors(left, versions) & ancestors(right, versions)
    if not common:
        return None
    return max(common, key=lambda sha: _version_order(versions[sha]))


def _version_order(version: Version) -> tuple[int, float, str, str]:
    return (
        version.generation,
        _timestamp_key(version.time),
        version.host,
        version.sha,
    )


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def heads(versions: dict[str, Version], candidates: Iterable[str]) -> set[str]:
    """Return candidates that are not ancestors of another candidate."""
    known = {sha for sha in candidates if sha in versions}
    return {
        sha
        for sha in known
        if not any(
            sha != other and is_ancestor(sha, other, versions)
            for other in known
        )
    }


def current_version(
    versions: dict[str, Version], copies: dict[str, CopyRecord]
) -> str | None:
    """Choose the deterministic current head among recorded copies."""
    return newest_head(versions, (item.version for item in copies.values()))


def newest_head(
    versions: dict[str, Version], candidates: Iterable[str]
) -> str | None:
    """Return the head every host picks among ``candidates``, if any."""
    current_heads = heads(versions, candidates)
    if not current_heads:
        return None
    return max(current_heads, key=lambda sha: _version_order(versions[sha]))


def copy_record_order(record: CopyRecord) -> tuple[int, float, str]:
    """Return the ordering used to reconcile records for one copy."""
    return record.generation, _timestamp_key(record.synced_at), record.host


def prune_history(
    versions: dict[str, Version],
    copies: dict[str, CopyRecord],
    *,
    now: datetime | None = None,
    keep_days: int = 180,
) -> tuple[dict[str, Version], dict[str, CopyRecord]]:
    """Drop expired copies and contract unneeded history.

    Copy-held versions and merge bases remain pinned. The records of the
    last synchronization (the highest generation) never expire, so a
    history is never emptied. Input mappings are unchanged.
    """
    if keep_days < 0:
        raise ValueError("keep_days must not be negative")
    moment = now or datetime.now(timezone.utc)
    cutoff = moment.timestamp() - keep_days * 86400
    known = {
        key: record
        for key, record in copies.items()
        if record.version in versions
    }
    newest = max((record.generation for record in known.values()), default=0)
    retained_copies = {
        key: record
        for key, record in known.items()
        if record.generation == newest
        or _timestamp_key(record.synced_at) >= cutoff
    }
    copy_versions = {record.version for record in retained_copies.values()}
    pinned = set(copy_versions)
    for left in copy_versions:
        for right in copy_versions:
            base = merge_base(left, right, versions)
            if base is not None:
                pinned.add(base)

    contracted = contract_versions(versions, pinned)
    return contracted, retained_copies


def settle_superseded(
    superseded: dict[str, dict[str, int]],
    versions: dict[str, Version],
    removed: dict[str, Version] | None = None,
    *,
    limit: int = SUPERSEDED_LIMIT,
) -> dict[str, dict[str, int]]:
    """Name each pruned version under the kept ones that replaced it.

    Args:
        superseded: For a version, the hashes (with their generation)
            of pruned ancestors of it.
        versions: The versions kept.
        removed: The graph before pruning, whose versions missing from
            ``versions`` are pruned now.
        limit: How many hashes to keep, the newest generations first.

    Returns:
        The same relation with kept versions only as keys. What has no
        kept descendant is dropped: nothing replaced it.
    """
    before = removed or {}
    children: dict[str, set[str]] = {}
    for sha, version in before.items():
        for parent in version.parents:
            children.setdefault(parent, set()).add(sha)
    replaced: dict[str, set[str]] = {}
    for target, group in superseded.items():
        for sha in group:
            replaced.setdefault(sha, set()).add(target)

    def kept_descendants(sha: str) -> set[str]:
        found, seen, pending = set(), {sha}, [sha]
        while pending:
            item = pending.pop()
            following = set(replaced.get(item, ()))
            if item == sha or item not in versions:
                # Beyond a kept version its own graph tells.
                following |= children.get(item, set())
            for child in following:
                if child in versions:
                    found.add(child)
                if child not in seen:
                    seen.add(child)
                    pending.append(child)
        return found

    generations = {
        sha: version.generation
        for sha, version in before.items()
        if sha not in versions
    }
    for group in superseded.values():
        # Also one that another store still keeps, without its children.
        for sha, generation in group.items():
            generations[sha] = max(generation, generations.get(sha, 0))
    settled: dict[str, dict[str, int]] = {}
    newest = sorted(
        generations, key=lambda sha: (generations[sha], sha), reverse=True
    )
    kept = 0
    for sha in newest:
        if kept >= limit:
            break
        targets = kept_descendants(sha)
        # One that nothing replaced takes no other's place.
        kept += bool(targets)
        for target in targets:
            settled.setdefault(target, {})[sha] = generations[sha]
    return settled


def is_superseded(
    sha: str,
    current: str,
    superseded: dict[str, dict[str, int]],
    versions: dict[str, Version],
) -> bool:
    """Whether ``sha`` is a pruned ancestor of ``current``."""
    return any(
        sha in group and is_ancestor(target, current, versions)
        for target, group in superseded.items()
    )


def contract_versions(
    versions: dict[str, Version], keep: set[str]
) -> dict[str, Version]:
    """Remove versions not in ``keep`` while preserving ancestry.

    Each removed version's parents pass to its children, transitively,
    so retained versions keep their ancestors. The input is unchanged.
    """
    pinned = set(keep)
    # Contract each removed edge into its children.
    contracted = dict(versions)
    removed = set(contracted) - pinned
    while removed:
        for sha in removed:
            node = contracted.get(sha)
            if node is None:
                continue
            for child_sha, child in tuple(contracted.items()):
                if sha in child.parents:
                    parents = (set(child.parents) - {sha}) | set(node.parents)
                    contracted[child_sha] = Version(
                        sha=child.sha,
                        parents=tuple(sorted(parents)),
                        generation=child.generation,
                        host=child.host,
                        time=child.time,
                        content_hash=child.content_hash,
                        size=child.size,
                    )
            contracted.pop(sha, None)
        removed = set(contracted) - pinned

    # Contracted parents may include pruned nodes if a retained node had
    # Multiple paths through pruned ancestors are resolved transitively.
    for sha, version in tuple(contracted.items()):
        parents = set(version.parents)
        pending = list(parents - contracted.keys())
        parents -= set(pending)
        while pending:
            removed_parent = pending.pop()
            old = versions.get(removed_parent)
            if old is None:
                raise HistoryError(
                    f"cannot contract missing version {removed_parent}"
                )
            for parent in old.parents:
                if parent in contracted:
                    parents.add(parent)
                elif parent not in parents:
                    pending.append(parent)
        contracted[sha] = Version(
            sha=version.sha,
            parents=tuple(sorted(parents)),
            generation=version.generation,
            host=version.host,
            time=version.time,
            content_hash=version.content_hash,
            size=version.size,
        )

    validate_graph(contracted)
    return contracted


def sha256_file(
    path: str, *, chunk_size: int = 1024 * 1024
) -> tuple[str, int]:
    """Return a file's SHA-256 digest and size using bounded reads."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as source:
        while chunk := source.read(chunk_size):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size
