"""Durable roster schema and writer-built Worktrees selectors."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

PROJECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_projection_owner (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    generation TEXT NOT NULL,
    writer_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worktrees_projection_head (
    project TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    generation TEXT NOT NULL,
    revision INTEGER NOT NULL,
    observed_at REAL NOT NULL,
    row_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS worktrees_projection_row (
    project TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (project, worktree_id)
);
"""
INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_projection_scope (
    project TEXT NOT NULL,
    scope TEXT NOT NULL,
    ready INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    PRIMARY KEY (project, scope)
);
CREATE TABLE IF NOT EXISTS worktrees_projection_member (
    project TEXT NOT NULL,
    scope TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    PRIMARY KEY (project, scope, worktree_id)
);
CREATE TABLE IF NOT EXISTS worktrees_projection_selector (
    project TEXT NOT NULL,
    scope TEXT NOT NULL,
    selector TEXT NOT NULL,
    worktree_id TEXT,
    match_count INTEGER NOT NULL,
    preview TEXT NOT NULL,
    PRIMARY KEY (project, scope, selector)
);
"""
_CODENAME_SCOPE = "codename"
_PREVIEW_LIMIT = 8


class ProjectionError(ValueError):
    """A publication, selector or durable value violates the row contract."""


class ProjectionUnavailable(RuntimeError):
    """No complete, usable projection exists for the requested selection."""


class ProjectionOwnershipChanged(ProjectionUnavailable):
    """The expected owner changed before the activation transaction."""


@dataclass(frozen=True)
class Selection:
    status_filter: str | None = None
    platform_filter: str | None = None
    include_missing: bool = True
    worktree_id: str | None = None
    codename: str | None = None
    empty: bool = False

    def __post_init__(self) -> None:
        for name, value, bound in (
            ("status filter", self.status_filter, 4096),
            ("platform filter", self.platform_filter, 4096),
            ("worktree id", self.worktree_id, 256),
            ("codename", self.codename, 4096),
        ):
            if value is not None and (
                not isinstance(value, str) or not value
                or len(value.encode("utf-8")) > bound or "\x00" in value
            ):
                raise ProjectionError(f"invalid {name}")
        if type(self.include_missing) is not bool:
            raise ProjectionError("invalid checkout selection")
        if type(self.empty) is not bool:
            raise ProjectionError("invalid empty selection")
        if self.worktree_id is not None and (
            self.worktree_id in {".", ".."} or "/" in self.worktree_id or "\\" in self.worktree_id
        ):
            raise ProjectionError("invalid worktree id")

    @property
    def scope(self) -> str:
        return json.dumps(
            (self.status_filter, self.platform_filter, self.include_missing),
            ensure_ascii=False, separators=(",", ":"),
        )


@dataclass(frozen=True)
class _Alias:
    worktree_id: str | None
    count: int
    preview: str

    def resolve(self, selector: str, *, codename: bool = False) -> str:
        if self.count > 1:
            label = "codename" if codename else "short ID"
            raise ProjectionError(
                f"Ambiguous {label} '{selector}' matches {self.count} worktrees: {self.preview}"
            )
        if self.count != 1 or not isinstance(self.worktree_id, str):
            raise ProjectionError("invalid durable worktree selector")
        return self.worktree_id


def _aliases(groups: dict[str, list[str]], *, short: bool) -> dict[str, _Alias]:
    result: dict[str, _Alias] = {}
    for selector, ids in groups.items():
        if len(ids) == 1:
            wid = ids[0]
            result[selector] = _Alias(wid, 1, wid[-12:] if short else wid)
            continue
        shown = sorted(wid[-12:] if short else wid for wid in ids)[:_PREVIEW_LIMIT]
        preview = ", ".join(shown)
        if len(ids) > _PREVIEW_LIMIT:
            preview += f", ... ({len(ids) - _PREVIEW_LIMIT} more)"
        result[selector] = _Alias(None, len(ids), preview)
    return result


@dataclass(frozen=True)
class _Scope:
    ids: tuple[str, ...]
    aliases: dict[str, _Alias]
    ready: bool


@dataclass(frozen=True)
class IndexDiff:
    """Precomputed SQLite delta between two ``SelectionIndex`` snapshots."""

    removed_scopes: tuple[str, ...]
    changed_scopes: tuple[tuple[str, int, int], ...]
    removed_members: tuple[tuple[str, str], ...]
    upserted_members: tuple[tuple[str, str, int], ...]
    removed_selectors: tuple[tuple[str, str], ...]
    upserted_selectors: tuple[tuple[str, str, str | None, int, str], ...]

    @property
    def deleted_any(self) -> bool:
        return bool(self.removed_scopes or self.removed_members or self.removed_selectors)


class SelectionIndex:
    """Immutable after construction; costs of alias/filter assembly are writes."""

    def __init__(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        previous: SelectionIndex | None = None,
    ) -> None:
        memberships: dict[str, list[str]] = defaultdict(list)
        unready: set[str] = set()
        codenames: dict[str, list[str]] = defaultdict(list)
        scope_keys: dict[tuple[str | None, str | None, bool], str] = {}

        def _scope_key(
            status: str | None, platform: str | None, include_missing: bool,
        ) -> str:
            cache_key = (status, platform, include_missing)
            cached = scope_keys.get(cache_key)
            if cached is None:
                cached = Selection(status, platform, include_missing).scope
                scope_keys[cache_key] = cached
            return cached

        all_scope = _scope_key(None, None, True)
        memberships[all_scope] = []
        memberships[_scope_key(None, None, False)] = []
        for row in rows:
            wid = row["id"]
            if row.get("codename"):
                codenames[row["codename"]].append(wid)
            statuses = {None, row.get("status")}
            platforms = {None, row.get("platform")}
            for status in statuses:
                for platform in platforms:
                    scope = _scope_key(status, platform, True)
                    memberships[scope].append(wid)
                    scope = _scope_key(status, platform, False)
                    memberships.setdefault(scope, [])
                    if row.get("status") == "archived":
                        continue
                    if type(row.get("checkout_present")) is not bool:
                        unready.add(scope)
                    elif row["checkout_present"]:
                        memberships[scope].append(wid)
        self.scopes: dict[str, _Scope] = {}
        prev_scopes = previous.scopes if previous is not None else None
        for scope, ids in memberships.items():
            ids_tuple = tuple(ids)
            prev_scope = prev_scopes.get(scope) if prev_scopes is not None else None
            if prev_scope is not None and prev_scope.ids == ids_tuple:
                self.scopes[scope] = _Scope(ids_tuple, prev_scope.aliases, scope not in unready)
                continue
            groups: dict[str, list[str]] = defaultdict(list)
            for wid in ids:
                for offset in range(len(wid)):
                    groups[wid[offset:]].append(wid)
            aliases = _aliases(groups, short=True)
            # Exact identity has precedence over even an ambiguous suffix.
            for wid in ids:
                aliases[wid] = _Alias(wid, 1, wid[-12:])
            self.scopes[scope] = _Scope(ids_tuple, aliases, scope not in unready)
        self.codenames = _aliases(codenames, short=False)

    def select(self, selection: Selection) -> tuple[str, ...]:
        if selection.empty:
            return ()
        wid = selection.worktree_id
        if wid is None and selection.codename is not None:
            alias = self.codenames.get(selection.codename)
            if alias is None:
                return ()
            wid = alias.resolve(selection.codename, codename=True)
        scope = self.scopes.get(selection.scope)
        if scope is None:
            return ()
        if not scope.ready:
            raise ProjectionUnavailable("checkout presence is not published for this selection")
        if wid is None:
            return scope.ids
        alias = scope.aliases.get(wid)
        return () if alias is None else (alias.resolve(wid),)

    def diff(self, previous: SelectionIndex) -> IndexDiff:
        """Compute the exact SQLite row delta from ``previous`` off any lock."""
        removed_scopes = tuple(key for key in previous.scopes if key not in self.scopes)
        changed_scopes = tuple(
            (key, int(scope.ready), len(scope.ids))
            for key, scope in self.scopes.items()
            if (prev_s := previous.scopes.get(key)) is None
            or prev_s.ready != scope.ready
            or len(prev_s.ids) != len(scope.ids)
        )
        removed_members: list[tuple[str, str]] = []
        upserted_members: list[tuple[str, str, int]] = []
        for key, scope in self.scopes.items():
            prev_scope = previous.scopes.get(key)
            if prev_scope is not None and prev_scope.ids == scope.ids:
                continue
            if prev_scope is None:
                upserted_members.extend((key, wid, ordinal) for ordinal, wid in enumerate(scope.ids))
                continue
            prev_ord = {wid: idx for idx, wid in enumerate(prev_scope.ids)}
            new_ids = set(scope.ids)
            removed_members.extend((key, wid) for wid in prev_ord if wid not in new_ids)
            upserted_members.extend(
                (key, wid, ordinal)
                for ordinal, wid in enumerate(scope.ids)
                if prev_ord.get(wid) != ordinal
            )

        removed_selectors: list[tuple[str, str]] = []
        upserted_selectors: list[tuple[str, str, str | None, int, str]] = []

        def _collect_aliases(
            scope_key: str,
            prev_aliases: dict[str, _Alias] | None,
            new_aliases: dict[str, _Alias],
        ) -> None:
            if prev_aliases is new_aliases:
                return
            if prev_aliases is None:
                upserted_selectors.extend(
                    (scope_key, selector, alias.worktree_id, alias.count, alias.preview)
                    for selector, alias in new_aliases.items()
                )
                return
            removed_selectors.extend(
                (scope_key, selector) for selector in prev_aliases if selector not in new_aliases
            )
            upserted_selectors.extend(
                (scope_key, selector, alias.worktree_id, alias.count, alias.preview)
                for selector, alias in new_aliases.items()
                if prev_aliases.get(selector) != alias
            )

        for key, scope in self.scopes.items():
            prev_scope = previous.scopes.get(key)
            _collect_aliases(key, None if prev_scope is None else prev_scope.aliases, scope.aliases)
        _collect_aliases(_CODENAME_SCOPE, previous.codenames, self.codenames)
        return IndexDiff(
            removed_scopes=removed_scopes,
            changed_scopes=changed_scopes,
            removed_members=tuple(removed_members),
            upserted_members=tuple(upserted_members),
            removed_selectors=tuple(removed_selectors),
            upserted_selectors=tuple(upserted_selectors),
        )

    def persist(
        self,
        conn: sqlite3.Connection,
        project: str,
        *,
        previous: SelectionIndex | None = None,
        diff: IndexDiff | None = None,
    ) -> bool:
        """Persist selector/member/scope tables; returns True when rows were deleted."""
        delta = diff if diff is not None else (self.diff(previous) if previous is not None else None)
        if delta is None:
            for table in ("scope", "member", "selector"):
                conn.execute(f"DELETE FROM worktrees_projection_{table} WHERE project=?", (project,))
            conn.executemany(
                "INSERT INTO worktrees_projection_scope VALUES (?, ?, ?, ?)",
                ((project, key, int(scope.ready), len(scope.ids))
                 for key, scope in self.scopes.items()),
            )
            conn.executemany(
                "INSERT INTO worktrees_projection_member VALUES (?, ?, ?, ?)",
                ((project, key, wid, ordinal) for key, scope in self.scopes.items()
                 for ordinal, wid in enumerate(scope.ids)),
            )
            conn.executemany(
                "INSERT INTO worktrees_projection_selector VALUES (?, ?, ?, ?, ?, ?)",
                ((project, key, selector, alias.worktree_id, alias.count, alias.preview)
                 for key, aliases in (
                     *((key, scope.aliases) for key, scope in self.scopes.items()),
                     (_CODENAME_SCOPE, self.codenames),
                 ) for selector, alias in aliases.items()),
            )
            return True

        if delta.removed_scopes:
            scope_params = [(project, key) for key in delta.removed_scopes]
            for table in ("scope", "member", "selector"):
                conn.executemany(
                    f"DELETE FROM worktrees_projection_{table} WHERE project=? AND scope=?",
                    scope_params,
                )
        if delta.changed_scopes:
            conn.executemany(
                "INSERT OR REPLACE INTO worktrees_projection_scope VALUES (?, ?, ?, ?)",
                ((project, key, ready, count) for key, ready, count in delta.changed_scopes),
            )
        if delta.removed_members:
            conn.executemany(
                "DELETE FROM worktrees_projection_member "
                "WHERE project=? AND scope=? AND worktree_id=?",
                ((project, key, wid) for key, wid in delta.removed_members),
            )
        if delta.upserted_members:
            conn.executemany(
                "INSERT OR REPLACE INTO worktrees_projection_member VALUES (?, ?, ?, ?)",
                ((project, key, wid, ordinal) for key, wid, ordinal in delta.upserted_members),
            )
        if delta.removed_selectors:
            conn.executemany(
                "DELETE FROM worktrees_projection_selector "
                "WHERE project=? AND scope=? AND selector=?",
                ((project, key, selector) for key, selector in delta.removed_selectors),
            )
        if delta.upserted_selectors:
            conn.executemany(
                "INSERT OR REPLACE INTO worktrees_projection_selector VALUES (?, ?, ?, ?, ?, ?)",
                (
                    (project, key, selector, wid, count, preview)
                    for key, selector, wid, count, preview in delta.upserted_selectors
                ),
            )
        return delta.deleted_any


def _durable_alias(
    conn: sqlite3.Connection, project: str, scope: str, selector: str,
) -> _Alias | None:
    found = conn.execute(
        "SELECT CASE WHEN length(CAST(worktree_id AS BLOB))<=256 THEN worktree_id END, "
        "CASE WHEN typeof(match_count)='integer' THEN match_count END, "
        "CASE WHEN length(CAST(preview AS BLOB))<=4096 THEN preview END "
        "FROM worktrees_projection_selector WHERE project=? AND scope=? AND selector=?",
        (project, scope, selector),
    ).fetchone()
    if found is None:
        return None
    wid, count, preview = found
    if type(count) is not int or count < 1 or not isinstance(preview, str):
        raise ProjectionError("invalid durable worktree selector")
    return _Alias(wid, count, preview)


def durable_selection(
    conn: sqlite3.Connection, project: str, selection: Selection,
) -> tuple[str | None, int]:
    """Return one indexed identity or a full selection and its expected count."""
    if selection.empty:
        return None, 0
    wid = selection.worktree_id
    if wid is None and selection.codename is not None:
        alias = _durable_alias(conn, project, _CODENAME_SCOPE, selection.codename)
        if alias is None:
            return None, 0
        wid = alias.resolve(selection.codename, codename=True)
    found = conn.execute(
        "SELECT CASE WHEN typeof(ready)='integer' THEN ready END, "
        "CASE WHEN typeof(row_count)='integer' THEN row_count END "
        "FROM worktrees_projection_scope WHERE project=? AND scope=?",
        (project, selection.scope),
    ).fetchone()
    if found is None:
        return None, 0
    ready, count = found
    if ready not in (0, 1) or type(count) is not int or count < 0:
        raise ProjectionError("invalid durable selection metadata")
    if not ready:
        raise ProjectionUnavailable("checkout presence is not published for this selection")
    if wid is None:
        return None, count
    alias = _durable_alias(conn, project, selection.scope, wid)
    return (None, 0) if alias is None else (alias.resolve(wid), 1)
