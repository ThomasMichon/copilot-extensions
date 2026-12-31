"""Transient relay cache + render helpers for worktree-status board data.

The coordinator keeps this cache outside any task row: a rebuildable,
non-authoritative per-``(repo, worktree_id)`` relay of the owning machine's
`agent-worktrees worktree-status-bundle` projection. The board then reads the
relay over the coordinator HTTP API instead of probing agent-worktrees on the
render path.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping, SupportsFloat, SupportsIndex, cast

from .queue_common import worker_id_for
from .queue_writer_epoch import QueueWriterAccess, WriterEpochRefused
from .side_store_connection import open_side_store

log = logging.getLogger("agent-dispatch.worktree-status-relay")

_BUSY_TIMEOUT_MS = 5000
DEFAULT_STALE_AFTER_SECONDS = 40.0
DEFAULT_RETENTION_SECONDS = 3600.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktree_status_relay (
    repo TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    entry_json TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (repo, worktree_id)
)
"""


class WorktreeStatusRelayStore:
    """Small WAL-backed relay keyed by canonical ``(repo, worktree_id)``."""

    def __init__(self, db_path: str | Path, *, writer_epoch: QueueWriterAccess | None = None) -> None:
        self.db_path = Path(db_path)
        self._writer_epoch = writer_epoch
        self._migrate()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with open_side_store(self.db_path, self._writer_epoch, busy_timeout_ms=_BUSY_TIMEOUT_MS) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_SCHEMA)
            yield conn

    def _migrate(self) -> None:
        with self._connect():
            return

    def get(self, repo: str, worktree_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT entry_json FROM worktree_status_relay"
                    " WHERE repo = ? AND worktree_id = ?",
                    (repo, worktree_id),
                ).fetchone()
        except (sqlite3.Error, OSError):
            log.debug("relay read failed", exc_info=True)
            return None
        if row is None:
            return None
        try:
            entry = json.loads(row["entry_json"])
        except (TypeError, ValueError):
            return None
        return entry if isinstance(entry, dict) else None

    def get_many(
        self, refs: list[tuple[str, str]]
    ) -> dict[tuple[str, str], dict[str, Any] | None]:
        results: dict[tuple[str, str], dict[str, Any] | None] = {
            ref: None for ref in refs
        }
        if not refs:
            return results
        try:
            with self._connect() as conn:
                for repo, worktree_id in refs:
                    row = conn.execute(
                        "SELECT entry_json FROM worktree_status_relay"
                        " WHERE repo = ? AND worktree_id = ?",
                        (repo, worktree_id),
                    ).fetchone()
                    if row is None:
                        continue
                    try:
                        entry = json.loads(row["entry_json"])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(entry, dict):
                        results[(repo, worktree_id)] = entry
        except (sqlite3.Error, OSError):
            log.debug("relay batch read failed", exc_info=True)
        return results

    def put(
        self,
        repo: str,
        worktree_id: str,
        bundle: dict[str, Any],
        *,
        fetched_at: float,
        poll_interval_seconds: float,
    ) -> None:
        entry = {
            "repo": repo,
            "worktree_id": worktree_id,
            "bundle": bundle,
            "fetched_at": fetched_at,
            "poll_interval_seconds": poll_interval_seconds,
        }
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO worktree_status_relay (repo, worktree_id, entry_json, fetched_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(repo, worktree_id) DO UPDATE SET"
                    " entry_json = excluded.entry_json,"
                    " fetched_at = excluded.fetched_at"
                    " WHERE excluded.fetched_at >= worktree_status_relay.fetched_at",
                    (repo, worktree_id, json.dumps(entry), fetched_at),
                )
        except (sqlite3.Error, OSError):
            log.warning("relay write failed for %s/%s", repo, worktree_id, exc_info=True)

    def prune(
        self,
        *,
        keep: set[tuple[str, str]] | None = None,
        retention_seconds: float = DEFAULT_RETENTION_SECONDS,
        now: float | None = None,
    ) -> int:
        keep = keep or set()
        cutoff = (time.time() if now is None else now) - max(0.0, retention_seconds)
        removed = 0
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT repo, worktree_id, fetched_at"
                    " FROM worktree_status_relay WHERE fetched_at < ?",
                    (cutoff,),
                ).fetchall()
                for row in rows:
                    key = (row["repo"], row["worktree_id"])
                    if key in keep:
                        continue
                    deleted = conn.execute(
                        "DELETE FROM worktree_status_relay"
                        " WHERE repo = ? AND worktree_id = ? AND fetched_at = ?",
                        (row["repo"], row["worktree_id"], row["fetched_at"]),
                    )
                    if deleted.rowcount:
                        removed += 1
        except (sqlite3.Error, OSError, WriterEpochRefused):
            log.debug("relay prune failed", exc_info=True)
        return removed


def claimed_identity(task: Mapping[str, object]) -> tuple[str | None, str | None]:
    """The task's actual claimant identity, preferring ``owner`` over pins."""
    owner = str(task.get("owner") or "")
    if owner:
        owner_machine, _sep, owner_worktree = owner.partition("/")
        if owner_machine and owner_worktree:
            return owner_machine, owner_worktree
    machine = str(task.get("target_machine") or "").strip() or None
    worktree = str(task.get("target_worktree") or "").strip() or None
    return machine, worktree


def claimed_worker_id(task: Mapping[str, object]) -> str | None:
    machine, worktree = claimed_identity(task)
    if not machine or not worktree:
        return None
    return worker_id_for(machine, worktree)


def _wire_float(value: object) -> float:
    return float(cast(str | bytes | bytearray | SupportsFloat | SupportsIndex, value))


def entry_is_fresh(entry: Mapping[str, object] | None, *, now: float) -> bool:
    if not entry:
        return False
    try:
        fetched_at = _wire_float(entry.get("fetched_at") or 0.0)
    except (TypeError, ValueError):
        return False
    try:
        poll_interval = _wire_float(entry.get("poll_interval_seconds") or 0.0)
    except (TypeError, ValueError):
        poll_interval = 0.0
    stale_after = max(DEFAULT_STALE_AFTER_SECONDS, poll_interval * 2.0)
    return now - fetched_at <= stale_after


def _repo_display_name(repo: object) -> str:
    text = str(repo or "").rstrip("/")
    return text.rsplit("/", 1)[-1].removesuffix(".git") if text else "repo"


def _render_json_block(value: object) -> str:
    if value is None:
        return "_unknown_"
    rendered = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False)
    return f"```json\n{rendered}\n```"


def _fact_body(name: str, fact: Mapping[str, object] | None, *, stale: bool) -> str:
    if stale:
        return f"## {name}\n_unknown (relay stale or cold)_"
    if not fact:
        return f"## {name}\n_unknown_"
    confirmed = bool(fact.get("confirmed"))
    status = "confirmed" if confirmed else "unconfirmed"
    observed_at = fact.get("observed_at")
    observed = ""
    try:
        observed = f" — observed {int(max(0.0, time.time() - _wire_float(observed_at)))}s ago"
    except (TypeError, ValueError):
        observed = ""
    return (
        f"## {name}\n"
        f"_fact status: {status}{observed}_\n\n"
        f"{_render_json_block(fact.get('value'))}"
    )


def _claims_summary(claims_fact: Mapping[str, object] | None, *, stale: bool) -> str | None:
    if stale:
        return "stale/unknown"
    if not claims_fact:
        return None
    if not bool(claims_fact.get("confirmed")):
        return "unconfirmed"
    value = claims_fact.get("value")
    if not isinstance(value, Mapping):
        return None
    resources = value.get("resources")
    resource_count = len(resources) if isinstance(resources, list) else 0
    owner_ref = value.get("owner_ref")
    parts: list[str] = []
    if resource_count:
        noun = "claim" if resource_count == 1 else "claims"
        parts.append(f"{resource_count} {noun}")
    if owner_ref:
        parts.append("owner ref")
    return ", ".join(parts) if parts else "none"


def _length_display(
    session_length_fact: Mapping[str, object] | None, *, stale: bool
) -> str | None:
    """The Tasks board's ``LENGTH`` column: ``"<session_count>s <turn_count>t"``
    (e.g. ``"3s 25t"``) -- the SAME unit-suffixed format the
    ``worktrees-pivot-ux-overhaul`` effort's own planned Worktrees `LENGTH`
    column rename uses (see that effort's 2026-09-29 Journal entry), sourced
    from the claiming worktree's relayed ``session_length`` fact
    (``agent_worktrees.worktree_status_compute.compute``) rather than a
    second, Tasks-specific computation. ``None`` (blank cell) when the relay
    is stale/cold, the fact is missing or unconfirmed, or there simply is no
    claiming worktree -- never a fabricated ``0s 0t``.
    """
    if stale or not session_length_fact:
        return None
    if not bool(session_length_fact.get("confirmed")):
        return None
    value = session_length_fact.get("value")
    if not isinstance(value, Mapping):
        return None
    session_count = value.get("session_count")
    turn_count = value.get("turn_count")
    if not isinstance(session_count, int) or turn_count is None:
        return None
    return f"{session_count}s {turn_count}t"


def board_fields_for_task(
    task: Mapping[str, object],
    relay_entry: Mapping[str, object] | None,
    *,
    now: float,
) -> dict[str, object]:
    """Render ``worktree_status`` + ``artifacts_summary`` for one board row."""
    repo = str(task.get("repo") or "")
    repo_name = str(task.get("repo_name") or _repo_display_name(repo))
    _machine, worktree_id = claimed_identity(task)
    if not worktree_id:
        return {
            "artifacts_summary": None,
            "length_display": None,
            "worktree_status": {
                "title": "Worktree status unavailable",
                "status": "unknown",
                "link": None,
                "body": "No claiming worktree is recorded for this task.",
            },
        }
    stale = not entry_is_fresh(relay_entry, now=now)
    bundle = relay_entry.get("bundle") if isinstance(relay_entry, Mapping) else None
    facts = bundle.get("facts") if isinstance(bundle, Mapping) else None
    if not isinstance(facts, Mapping):
        facts = {}
    claims_fact = facts.get("claims") if isinstance(facts, Mapping) else None
    any_unconfirmed = any(
        isinstance(fact, Mapping) and not bool(fact.get("confirmed"))
        for fact in facts.values()
    )
    status = "stale" if stale else ("partially unconfirmed" if any_unconfirmed else "fresh")
    age_note = ""
    if relay_entry and relay_entry.get("fetched_at") is not None:
        try:
            age_note = (
                f"\n- Relay fetched {int(max(0.0, now - _wire_float(relay_entry['fetched_at'])))}s ago"
            )
        except (TypeError, ValueError):
            age_note = ""
    body = "\n\n".join(
        [
            f"- Repo: `{repo_name}`\n- Worktree: `{worktree_id}`{age_note}",
            _fact_body("Git state", facts.get("git_state"), stale=stale),
            *(
                [_fact_body("Owned source and PR obligations", facts["downstream_obligations"], stale=stale)]
                if "downstream_obligations" in facts else []
            ),
            _fact_body("Liveness", facts.get("liveness"), stale=stale),
            _fact_body("Session lineage", facts.get("lineage"), stale=stale),
            _fact_body("Session length", facts.get("session_length"), stale=stale),
            _fact_body("Claims", claims_fact, stale=stale),
            _fact_body("Disposition", facts.get("disposition"), stale=stale),
        ]
    )
    return {
        "artifacts_summary": _claims_summary(claims_fact, stale=stale),
        "length_display": _length_display(facts.get("session_length"), stale=stale),
        "worktree_status": {
            "title": f"Worktree {worktree_id} ({repo_name})",
            "status": status,
            "link": None,
            "body": body,
        },
    }
