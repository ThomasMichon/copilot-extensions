"""Generation-fenced optional projection cache owned by WorktreesRuntime."""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from . import agenda_contract as contract
from . import app_footprint, tracking
from .worktrees_projection_index import ProjectionUnavailable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_agenda_cache (
    project TEXT NOT NULL, worktree_id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (project, worktree_id)
);
"""
_SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_agenda_source (
    project TEXT NOT NULL, worktree_id TEXT NOT NULL, session_id TEXT NOT NULL,
    store_id TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY (project, worktree_id, session_id)
);
"""
# The optional display graph lives beside the cache, bound to the exact cached revision
# identity, so the cache itself stays readable by residents that predate the graph.
_GRAPH_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktrees_agenda_graph (
    project TEXT NOT NULL, worktree_id TEXT NOT NULL, digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (project, worktree_id)
);
"""
MAX_SOURCES_PER_WORKTREE = 256


def _identity_digest(body: dict[str, Any]) -> str:
    return hashlib.sha256(contract.revision_identity(body).encode("utf-8")).hexdigest()


class AgendaRuntime:
    def __init__(self, owner: Any) -> None:
        from .agenda_feed import AgendaFeed

        self.owner = owner
        self._lock = threading.RLock()
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._project_wids: dict[str, frozenset[str]] = {}
        self._generation: str | None = None
        self._sequence = 0
        self._activation_error: str | None = None
        self._project_errors: dict[str, str] = {}
        self._paths: dict[tuple[str, str], Path] = {}
        self._qualified: set[tuple[str, str]] = set()
        self._pending: set[tuple[str, str]] = set()
        self._pending_lock = threading.Lock()
        self._unsubscribe: Callable[[], None] | None = None
        self.feed = AgendaFeed(self)

    def _fence(
        self, conn: sqlite3.Connection | None = None, expected: str | None = None, *, read: bool = False
    ) -> None:
        owner = self.owner
        elected = owner._read_elected if read else owner._elected
        if elected is not None and not elected():
            raise contract.AgendaError("resident is no longer elected", "superseded")
        with owner._lock:
            if not owner._admitting:
                raise contract.AgendaError("agenda admission closed", owner._reason)
            if expected is not None and expected != owner.store.generation:
                raise contract.AgendaError("agenda generation changed", "superseded")
        if self._activation_error:
            raise contract.AgendaError(self._activation_error, "unavailable")
        if conn is not None:
            row = conn.execute(
                "SELECT generation, writer_id FROM worktrees_projection_owner WHERE singleton=1",
            ).fetchone()
            if row != (owner.store.generation, owner.store._writer_id):
                raise contract.AgendaError("agenda owner was replaced", "superseded")

    def activate(self) -> None:
        with self._lock:
            initialized = False
            self._activation_error = None
            try:
                if self._generation != self.owner.store.generation:
                    self._rows.clear()
                    self._project_wids.clear()
                    self._paths = {}
                    self._qualified.clear()
                    with self._pending_lock:
                        self._pending.clear()
                    self._sequence = 0
                    self._generation = self.owner.store.generation
                    self._project_errors.clear()
                with closing(sqlite3.connect(self.owner.store.db_path, timeout=0.2)) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._fence(conn)
                    conn.execute(_SCHEMA)
                    conn.execute(_SOURCE_SCHEMA)
                    conn.execute(_GRAPH_SCHEMA)
                if self._unsubscribe is None:
                    from . import record_cache

                    self._unsubscribe = record_cache.observe_writes(self.record_written)
                self._fresh_fence(self._generation)
                self.feed.activate()
                initialized = True
            except (contract.AgendaError, OSError, sqlite3.Error) as exc:
                self._activation_error = str(exc)[:1024]
            finally:
                if not initialized:
                    if self._activation_error is None:
                        self._activation_error = "agenda initialization did not complete"
                    self.feed.close("unavailable")

    def close(self, reason: str) -> None:
        self.feed.close(reason)
        if reason == "closed" and self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def record_written(self, path: Path, record: Any) -> None:
        key = record.repo, record.worktree_id
        # Never acquire agenda/owner locks from inside a canonical record writer.
        if self._paths.get(key) != path or key not in self._qualified:
            return
        with self._pending_lock:
            self._pending.add(key)
        self.feed.changed(key[0])

    def _refresh_pending(self) -> tuple[set[tuple[str, str]], dict[tuple[str, str], dict[str, Any]]]:
        with self._pending_lock:
            pending, self._pending = self._pending, set()
        return pending, {key: self._refresh_head(key) for key in pending if key in self._rows}

    def _restore_pending(self, pending: set[tuple[str, str]]) -> None:
        with self._pending_lock:
            self._pending.update(pending)

    def _refresh_head(self, key: tuple[str, str]) -> dict[str, Any]:
        try:
            head, error = self._head(key), None
        except (OSError, ValueError) as exc:
            head, error = None, str(exc)[:1024]
        return {**self._rows[key], "head": head, "error": error}

    def _expose(self, updates: dict[tuple[str, str], dict[str, Any]]) -> None:
        changed = {key: value for key, value in updates.items() if self._rows[key] != value}
        if changed:
            self._advance()
            self._rows.update(changed)
            for project in {key[0] for key in changed}:
                self.feed.changed(project)

    def _fresh_fence(self, expected: str | None, *, read: bool = False) -> None:
        if read:
            self._fence(expected=expected, read=True)
            return
        with closing(
            sqlite3.connect(
                app_footprint.sqlite_file_uri(self.owner.store.db_path, "mode=ro"),
                uri=True,
                timeout=0.2,
            )
        ) as conn:
            self._fence(conn, expected, read=read)

    def roster_changed(self, project: str) -> None:
        with self._lock:
            try:
                self.reconcile(project)
            except (OSError, sqlite3.Error, ValueError, ProjectionUnavailable) as exc:
                if isinstance(exc, contract.AgendaError) and exc.code == "superseded":
                    return
                if self._activation_error is None:
                    self._project_errors[project] = str(exc)[:1024]
                self.feed.changed(project)

    def _request_project(self, project: str, *, read: bool = False) -> None:
        published = project in self.owner.store.published_projects()
        if not read:
            self.owner.register_project_demand(project, unready=not published)
        if not published:
            self._fresh_fence(self._generation, read=read)
            raise contract.AgendaError("resident project roster is not published", "unready")
        if project in self._project_errors:
            self._fresh_fence(self._generation, read=read)
            raise contract.AgendaError(self._project_errors[project], "unavailable")

    def _advance(self) -> None:
        if self._sequence >= contract.MAX_SEQUENCE:
            raise contract.AgendaError("agenda sequence exhausted", "unavailable")
        self._sequence += 1

    def _head(self, key: tuple[str, str]) -> str | None:
        project, wid = key
        path = tracking._owning_tracking_dir(wid, repo=project) / f"{wid}.yaml"
        if path.is_symlink():
            raise contract.AgendaError("agenda tracking record is linked", "invalid-source")
        record = tracking.load_record(path)
        if record.worktree_id != wid or record.repo != project:
            raise contract.AgendaError("agenda tracking identity mismatch", "invalid-source")
        head = record.resolved_head_session
        if head is not None:
            contract.identity(head, "head session")
        return head

    def reconcile(self, project: str) -> None:
        """Called on roster publication; never scan agenda files or infer heads."""
        wids = self.owner.store.published_ids(project)
        with self._lock:
            old_wids = self._project_wids.get(project, frozenset())
            cached_bodies: dict[str, dict[str, Any]] = {}
            stale_wids: list[str] = []
            with closing(
                sqlite3.connect(
                    app_footprint.sqlite_file_uri(self.owner.store.db_path, "mode=ro"),
                    uri=True,
                    timeout=0.2,
                )
            ) as conn:
                conn.execute("BEGIN")
                self._fence(conn)
                for wid in wids:
                    contract.identity(wid, "roster worktree")
                cached_rows = conn.execute(
                    "SELECT worktree_id, payload FROM worktrees_agenda_cache WHERE project=?",
                    (project,),
                ).fetchall()
                v2_wids: list[str] = []
                for wid, raw_payload in cached_rows:
                    if wid not in wids:
                        stale_wids.append(wid)
                        continue
                    body = contract.decode(raw_payload.encode("utf-8"), contract.BODY_BYTES)
                    contract.observation(body)
                    if body["source"]["worktree"] != wid:
                        raise contract.AgendaError(
                            "durable agenda identity mismatch", "unavailable"
                        )
                    cached_bodies[wid] = body
                    if body["version"] == 2:
                        v2_wids.append(wid)
                if v2_wids:
                    graphs = {
                        wid: (digest, payload)
                        for wid, digest, payload in conn.execute(
                            "SELECT worktree_id, digest, payload FROM worktrees_agenda_graph "
                            "WHERE project=?",
                            (project,),
                        ).fetchall()
                    }
                    for wid in v2_wids:
                        graph_row = graphs.get(wid)
                        if graph_row is not None:
                            cached_bodies[wid] = self._join_graph(
                                cached_bodies[wid], graph_row[0], graph_row[1]
                            )
                self._fence(conn)
            if stale_wids:
                with closing(sqlite3.connect(self.owner.store.db_path, timeout=0.2)) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._fence(conn)
                    params = [(project, wid) for wid in stale_wids]
                    conn.executemany(
                        "DELETE FROM worktrees_agenda_cache WHERE project=? AND worktree_id=?",
                        params,
                    )
                    conn.executemany(
                        "DELETE FROM worktrees_agenda_source WHERE project=? AND worktree_id=?",
                        params,
                    )
                    conn.executemany(
                        "DELETE FROM worktrees_agenda_graph WHERE project=? AND worktree_id=?",
                        params,
                    )
                    self._fence(conn)
            added_wids = wids - old_wids
            removed_wids = old_wids - wids
            active_wids = cached_bodies.keys() | {
                wid for p, wid in self._qualified if p == project and wid in wids
            }
            updated_rows: dict[tuple[str, str], dict[str, Any]] = {}
            for wid in active_wids:
                key = (project, wid)
                body = cached_bodies.get(wid)
                head, error = None, None
                try:
                    head = self._head(key)
                except (OSError, ValueError) as exc:
                    error = str(exc)[:1024]
                new_val = {"head": head, "error": error, "body": body}
                if key in self._rows and self._rows[key] == new_val:
                    continue
                updated_rows[key] = new_val
            for wid in added_wids:
                if wid not in active_wids:
                    updated_rows[(project, wid)] = {"head": None, "error": None, "body": None}
            new_paths: dict[tuple[str, str], Path] | None = None
            if added_wids or removed_wids:
                new_paths = dict(self._paths)
                for wid in removed_wids:
                    new_paths.pop((project, wid), None)
                for wid in added_wids:
                    new_paths[(project, wid)] = (
                        tracking._owning_tracking_dir(wid, repo=project) / f"{wid}.yaml"
                    )
            changed = bool(
                added_wids or removed_wids or updated_rows or project in self._project_errors
            )
            self._fresh_fence(self._generation)
            if changed:
                self._advance()
                for wid in removed_wids:
                    self._rows.pop((project, wid), None)
                self._rows.update(updated_rows)
                if wids:
                    self._project_wids[project] = wids
                else:
                    self._project_wids.pop(project, None)
                self._qualified.intersection_update(self._rows)
                self._qualified.update((project, wid) for wid in cached_bodies)
                if new_paths is not None:
                    self._paths = new_paths
                self._project_errors.pop(project, None)
                self.feed.changed(project)

    def _reply(self, request: dict[str, Any]) -> dict[str, Any]:
        project, wid, session = contract.selection(request)
        value = self._rows.get((project, wid))
        if value is None:
            raise contract.AgendaError(
                "worktree is absent from the current owned roster", "not-found"
            )
        if value["error"]:
            raise contract.AgendaError(value["error"], "unavailable")
        body = value["body"]
        availability = "not-published"
        if session is None or value["head"] is None or session != value["head"]:
            availability = "head-changed"
        elif body is not None:
            availability = "observed" if body["source"]["session"] == session else "not-published"
        exposed = None
        if availability == "observed":
            contract.observation(body, version=request["contract_version"])
            exposed = copy.deepcopy(body)
            if not contract.graph_requested(request):
                exposed.pop("graph", None)
        return {
            "ok": True,
            "contract_version": request["contract_version"],
            "generation": self._generation,
            "sequence": self._sequence,
            "project": project,
            "worktree_id": wid,
            "session_id": session,
            "availability": availability,
            "observation": exposed,
        }

    @staticmethod
    def _join_graph(body: dict[str, Any], digest: str, payload: str) -> dict[str, Any]:
        """Rejoin the cached graph only when it belongs to exactly this cached revision."""
        if body["version"] != 2 or digest != _identity_digest(body):
            return body
        joined = {**body, "graph": contract.decode(payload.encode("utf-8"), contract.BODY_BYTES)}
        contract.observation(joined)
        return joined

    def _source_fence(self, conn: sqlite3.Connection, key: tuple[str, str], body: dict[str, Any]) -> None:
        source = body["source"]
        subject = (*key, source["session"])
        digest = _identity_digest(body)
        previous = conn.execute(
            "SELECT store_id, revision, digest FROM worktrees_agenda_source "
            "WHERE project=? AND worktree_id=? AND session_id=?",
            subject,
        ).fetchone()
        if previous is not None:
            store, revision, accepted_digest = previous
            if (
                not isinstance(store, str)
                or len(store) != 32
                or any(c not in "0123456789abcdef" for c in store)
                or type(revision) is not int
                or not 1 <= revision <= contract.MAX_SEQUENCE
                or not isinstance(accepted_digest, str)
                or len(accepted_digest) != 64
                or any(c not in "0123456789abcdef" for c in accepted_digest)
            ):
                raise contract.AgendaError("invalid durable agenda source fence", "unavailable")
            if store != source["store_id"]:
                raise contract.AgendaError(
                    "source store changed without registration", "source-changed"
                )
            if revision > body["revision"]:
                raise contract.AgendaError("stale committed revision", "stale-revision")
            if revision == body["revision"] and accepted_digest != digest:
                raise contract.AgendaError("conflicting committed revision", "revision-conflict")
        else:
            count = conn.execute(
                "SELECT count(*) FROM worktrees_agenda_source WHERE project=? AND worktree_id=?",
                key,
            ).fetchone()[0]
            if count >= MAX_SOURCES_PER_WORKTREE:
                raise contract.AgendaError("agenda source-session bound reached", "source-limit")
        conn.execute(
            "INSERT OR REPLACE INTO worktrees_agenda_source VALUES (?, ?, ?, ?, ?, ?)",
            (*subject, source["store_id"], body["revision"], digest),
        )

    def read(self, request: dict[str, Any], *, refresh: bool = True) -> dict[str, Any]:
        pending: set[tuple[str, str]] = set()
        try:
            project, wid, _session = contract.selection(request)
            with self.owner._activation_lock, self._lock:
                self._fence(expected=self._generation, read=True)
                if self.owner._elected is not None and not self.owner._elected():
                    self._request_project(project, read=True)
                    return self._reply(request)
                self._request_project(project)
                pending, updates = self._refresh_pending()
                key = project, wid
                if refresh and key in self._rows:
                    updates[key] = self._refresh_head(key)
                self._fresh_fence(self._generation)
                self._expose(updates)
                if refresh and key in self._rows:
                    self._qualified.add(key)
                return self._reply(request)
        except contract.AgendaError as exc:
            self._restore_pending(pending)
            if exc.code == "superseded":
                try:
                    with self.owner._activation_lock, self._lock:
                        project, _wid, _session = contract.selection(request)
                        self._fence(expected=self._generation, read=True)
                        self._request_project(project, read=True)
                        return self._reply(request)
                except contract.AgendaError as cached_error:
                    exc = cached_error
            return contract.failure(exc.code, str(exc), version=contract.error_version(request))
        except (OSError, sqlite3.Error, ProjectionUnavailable, ValueError) as exc:
            self._restore_pending(pending)
            return contract.failure(
                "unavailable", str(exc), version=contract.error_version(request)
            )

    def publish(self, payload: dict[str, Any]) -> dict[str, Any]:
        pending: set[tuple[str, str]] = set()
        try:
            contract.exact(
                payload, {"contract_version", "project", "expected_generation", "observation"}
            )
            body = payload["observation"]
            version = contract.contract_version(payload["contract_version"])
            encoded = contract.observation(body, version=version)
            body = json.loads(encoded)
            request = {
                "contract_version": payload["contract_version"],
                "project": payload["project"],
                "worktree_id": body["source"]["worktree"],
                "session_id": body["source"]["session"],
            }
            if "graph" in body:
                # Acknowledge exactly what was committed, including the optional graph.
                request["graph"] = body["graph"]["version"]
            project, wid, session = contract.selection(request)
            expected = contract.hex_id(payload["expected_generation"], "expected generation")
            key = project, wid
            with self.owner._activation_lock, self._lock:
                self._fence(expected=expected)
                self._request_project(project)
                pending, updates = self._refresh_pending()
                if key not in self._rows:
                    raise contract.AgendaError(
                        "worktree is absent from current owned roster", "not-found"
                    )
                path = tracking._owning_tracking_dir(wid, repo=project) / f"{wid}.yaml"
                with tracking._RecordLock(path, timeout=0.2, require_sidecar=True):
                    before = self._head(key)
                    if session is None or before != session:
                        raise contract.AgendaError(
                            "publisher is not the current canonical head", "head-changed"
                        )
                    candidate = {"head": before, "error": None, "body": body}
                    if self._rows[key] != candidate and self._sequence >= contract.MAX_SEQUENCE:
                        raise contract.AgendaError("agenda sequence exhausted", "unavailable")
                    with (
                        closing(sqlite3.connect(self.owner.store.db_path, timeout=0.2)) as conn,
                        conn,
                    ):
                        conn.execute("BEGIN IMMEDIATE")
                        self._fence(conn, expected)
                        old = conn.execute(
                            "SELECT payload FROM worktrees_agenda_cache "
                            "WHERE project=? AND worktree_id=?",
                            key,
                        ).fetchone()
                        previous = None if old is None else contract.decode(old[0].encode("utf-8"))
                        if previous is not None:
                            contract.observation(previous)
                            if previous["source"]["worktree"] != wid:
                                raise contract.AgendaError(
                                    "durable agenda source identity mismatch",
                                    "unavailable",
                                )
                        if previous is not None and previous["source"]["session"] == session:
                            if previous["source"]["store_id"] != body["source"]["store_id"]:
                                raise contract.AgendaError(
                                    "source store changed without registration", "source-changed"
                                )
                            if previous["revision"] > body["revision"]:
                                raise contract.AgendaError(
                                    "stale committed revision", "stale-revision"
                                )
                            if (
                                previous["revision"] == body["revision"]
                                and contract.revision_identity(previous)
                                != contract.revision_identity(body)
                            ):
                                raise contract.AgendaError(
                                    "conflicting committed revision", "revision-conflict"
                                )
                        self._source_fence(conn, key, body)
                        conn.execute(
                            "INSERT OR REPLACE INTO worktrees_agenda_cache VALUES (?, ?, ?)",
                            (*key, contract.revision_identity(body)),
                        )
                        if "graph" in body:
                            conn.execute(
                                "INSERT OR REPLACE INTO worktrees_agenda_graph "
                                "VALUES (?, ?, ?, ?)",
                                (*key, _identity_digest(body), contract.encode(body["graph"])),
                            )
                        else:
                            conn.execute(
                                "DELETE FROM worktrees_agenda_graph "
                                "WHERE project=? AND worktree_id=?",
                                key,
                            )
                        if self._head(key) != before:
                            raise contract.AgendaError(
                                "canonical head changed during publication", "head-changed"
                            )
                        self._fence(conn, expected)
                    # Persist before exposing this immutable publication or notifying readers.
                    self._fresh_fence(expected)
                    updates[key] = candidate
                    self._expose(updates)
                    self._qualified.add(key)
                    return self._reply(request)
        except contract.AgendaError as exc:
            self._restore_pending(pending)
            return contract.failure(exc.code, str(exc), version=contract.error_version(payload))
        except (OSError, sqlite3.Error, ProjectionUnavailable, ValueError) as exc:
            self._restore_pending(pending)
            return contract.failure(
                "unavailable", str(exc), version=contract.error_version(payload)
            )

    def stream(
        self, payload: dict[str, Any], disconnected: Callable[[], bool]
    ) -> Iterator[dict[str, Any]]:
        stream_fn: Callable[[dict[str, Any], Callable[[], bool]], Iterator[dict[str, Any]]] = (
            self.feed.stream
        )
        return stream_fn(payload, disconnected)
