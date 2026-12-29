"""Replay-safe allocation intent, qualified by the owner's project state."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any

from . import app_footprint, config as cfg, creation_allocation, creation_replay, dispatch_cohort, tracking

SCHEMA_VERSION = 1
RECEIVING_IDENTITY_INDEX = "creations_receiving_identity"


class CreationRequestFailure(RuntimeError):
    def __init__(
        self, status: str, message: str, worktree: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.worktree = worktree
        super().__init__(message)

    def payload(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "creation": {
                "version": SCHEMA_VERSION, "status": self.status, "repeat_new": False,
            },
            **({"worktree": self.worktree} if self.worktree is not None else {}),
        }


def _canonical_path(value: str) -> str:
    return os.path.normcase(os.path.realpath(value))


def allocation_facts(config: cfg.Config, **options: Any) -> dict[str, Any]:
    repo = config.default_repo
    kind = options["kind"]
    owner_ref = options["owner_ref"]
    parsed_owner = tracking.parse_claim_ref(owner_ref) if owner_ref else None
    if parsed_owner is not None and parsed_owner.is_qualified:
        owner_ref = tracking.format_claim_ref(
            parsed_owner.machine, parsed_owner.project, parsed_owner.worktree_id,
        )
    return {
        "project": config.repo_name,
        "anchor": _canonical_path(repo.anchor),
        "worktree_root": _canonical_path(repo.worktree_root),
        "remote": repo.remote,
        "default_branch": repo.default_branch,
        "kind": kind,
        **({"caller_worktree": options["caller_worktree"]}
           if options.get("caller_worktree") is not None else {}),
        "interface": options["interface"] or ("acp" if kind == "bridge" else "cli"),
        "origin": options["origin"] or (
            "system" if kind == "system"
            else "delegate" if kind == "bridge" and options.get("caller_worktree")
            else "user"
        ),
        "owner": options["owner"],
        "owner_ref": owner_ref,
        "name": options["name"] if kind == "system" else None,
        "bound_agent": (options["bound_agent"] or "").strip() or None,
        **({"sparse_mode": options["sparse_mode"]} if options.get("sparse_mode") else {}),
        **({"sparse_paths": list(options["sparse_paths"])} if options.get("sparse_paths") else {}),
        "no_pair": (
            options["no_pair"] if options.get("receiving_allocation") is not None
            else options["no_pair"] or bool(os.environ.get("AGENT_WORKTREES_NO_PAIR"))
        ),
        "seed_sha256": hashlib.sha256((options["pending_seed"] or "").encode()).hexdigest(),
        "pending_seed_id": options.get("pending_seed_id"),
        "allocation": (
            options["admitted_allocation"].to_fields() if options.get("admitted_allocation") is not None
            else options.get("allocation")
        ),
        # Attempt provenance is evidence about the original allocation, not a
        # logical revision authorizing another one.
        "dispatch_task_id": (options["dispatch_attempt"] or {}).get("task_id"),
        **({"dispatch_cohort": options["dispatch_attempt"]["cohort"]}
           if options["dispatch_attempt"] is not None and "cohort" in options["dispatch_attempt"] else {}),
        **({"receiving_allocation": options["receiving_allocation"].to_fields()}
           if options.get("receiving_allocation") is not None else {}),
    }


def inspect(config: cfg.Config, key: str) -> dict[str, Any] | None:
    """Read retained original-operation evidence without creating a missing journal."""
    path = cfg.tracking_dir(config.repo_name).parent / "workspace-creation.sqlite3"
    return inspect_journal(path, key)


def inspect_journal(path: Path, key: str) -> dict[str, Any] | None:
    """Read the exact journal beside an already-resolved child ledger."""
    if not path.exists():
        return None
    digest = hashlib.sha256(key.encode()).hexdigest()
    connection = sqlite3.connect(
        app_footprint.sqlite_file_uri(path, "mode=ro", resolve=False), uri=True, timeout=5,
    )
    try:
        row = connection.execute(
            "SELECT version, facts, status, worktree FROM creations WHERE key_digest=?", (digest,),
        ).fetchone()
        if row is None:
            return None
        if row[0] != SCHEMA_VERSION:
            raise CreationRequestFailure("unsupported", "Unsupported creation journal version")
        facts = json.loads(row[1])
        if not isinstance(facts, dict):
            raise CreationRequestFailure("invalid", "Invalid retained creation facts")
        return {
            "facts": facts, "status": row[2],
            "worktree": json.loads(row[3]) if row[3] is not None else None,
        }
    except sqlite3.DatabaseError as exc:
        raise CreationRequestFailure("invalid", f"Cannot inspect creation journal: {exc}") from exc
    finally:
        connection.close()


def _connection(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS creations ("
        "key_digest TEXT PRIMARY KEY, version INTEGER NOT NULL, facts TEXT NOT NULL, "
        "status TEXT NOT NULL, worktree TEXT)"
    )
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS {RECEIVING_IDENTITY_INDEX} ON creations ("
        "json_extract(facts, '$.receiving_allocation.origin'), "
        "json_extract(worktree, '$.creation_nonce'))"
    )
    connection.commit()
    return connection


def _key_lock(records: Path, digest: str) -> tracking._RecordLock:
    """Non-blocking cross-process lock proving whether the original creator is still live."""
    lock_dir = records.parent / "creation-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return tracking._RecordLock(
        lock_dir / f"{digest}.yaml", blocking=False, require_sidecar=True,
    )


def _owner_record(
    worktree: dict[str, Any], records: Path, project: str,
) -> tracking.WorktreeRecord:
    identity_fields = ("id", "repo", "branch", "path")
    if (
        any(not isinstance(worktree.get(field), str) or not worktree[field] for field in identity_fields)
        or Path(worktree["id"]).name != worktree["id"]
        or "/" in worktree["id"] or "\\" in worktree["id"]
        or worktree["repo"] != project
    ):
        raise CreationRequestFailure("conflict", "Invalid owner-returned allocation identity", worktree)
    record_path = records / f"{worktree['id']}.yaml"
    if record_path.is_symlink() or record_path.resolve().parent != records.resolve():
        raise CreationRequestFailure("conflict", "The original allocation's ledger is redirected", worktree)
    try:
        record = tracking.load_record(record_path)
    except FileNotFoundError:
        raise CreationRequestFailure(
            "terminal", "The original allocation is no longer tracked", worktree,
        ) from None
    try:
        checkout = Path(record.worktree_path).stat()
    except FileNotFoundError:
        raise CreationRequestFailure(
            "terminal", "The original allocation was removed", worktree,
        ) from None
    if record.status in ("finalized", "archived") or not stat.S_ISDIR(checkout.st_mode):
        raise CreationRequestFailure("terminal", "The original allocation was removed or retired", worktree)
    if (
        record.worktree_id != worktree["id"]
        or record.repo != worktree["repo"]
        or record.branch != worktree["branch"]
        or _canonical_path(record.worktree_path) != _canonical_path(worktree["path"])
    ):
        raise CreationRequestFailure("conflict", "The original allocation's owner identity changed", worktree)
    if not record.creation_nonce:
        raise CreationRequestFailure("pending", "The allocation has no authoritative creation nonce", worktree)
    try:
        creation_allocation.require_result_identity(record, worktree)
    except ValueError as exc:
        raise CreationRequestFailure("conflict", str(exc), worktree) from exc
    return record


def _replay(
    row: tuple[Any, Any, Any, Any], facts: str, records: Path, project: str,
    validate_record: Callable[[tracking.WorktreeRecord], None] | None = None,
    validate_replay: Callable[[tracking.WorktreeRecord, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    version, saved_facts, status, saved_worktree = row
    if version != SCHEMA_VERSION:
        raise CreationRequestFailure("unsupported", "Unsupported creation journal version")
    try:
        original_facts, requested_facts = json.loads(saved_facts), json.loads(facts)
    except (ValueError, TypeError) as exc:
        raise CreationRequestFailure("invalid", "Invalid retained creation facts") from exc
    if not isinstance(original_facts, dict) or not isinstance(requested_facts, dict):
        raise CreationRequestFailure("invalid", "Invalid retained creation facts")
    changed = {
        key for key in original_facts.keys() | requested_facts.keys()
        if key not in original_facts or key not in requested_facts or original_facts[key] != requested_facts[key]
    }
    if saved_facts != facts and not (
        changed == {"worktree_root"} and validate_replay is not None
        and all(
            isinstance(value, str) and Path(value).is_absolute() and _canonical_path(value) == value
            for value in (original_facts.get("worktree_root"), requested_facts.get("worktree_root"))
        )
    ):
        raise CreationRequestFailure("conflict", "Creation key is already bound to different allocation facts")
    receipt = json.loads(saved_worktree) if saved_worktree is not None else None
    if status == "pending":
        raise CreationRequestFailure(
            "pending", "Creation is pending or interrupted; reconcile the original allocation, never create again",
            receipt,
        )
    if status == "terminal":
        raise CreationRequestFailure(
            "terminal", "The original allocation is permanently terminal",
            receipt.get("worktree") if isinstance(receipt, dict) else None,
        )
    if status != "complete" or not isinstance(receipt, dict):
        raise CreationRequestFailure("invalid", "Invalid creation journal state")
    worktree = receipt.get("worktree")
    if not isinstance(worktree, dict):
        raise CreationRequestFailure("invalid", "Invalid creation result")
    if changed == {"worktree_root"} and (
        not isinstance(original_facts.get("worktree_root"), str)
        or original_facts["worktree_root"] != _canonical_path(str(Path(worktree.get("path", "")).parent))
    ):
        raise CreationRequestFailure("conflict", "Original creation root has no retained allocation proof", worktree)
    record = _owner_record(worktree, records, project)
    current_facts = json.loads(facts)
    dispatch_cohort.require_record(record, current_facts)
    if (
        current_facts.get("kind") == "bridge"
        and record.caller_worktree != current_facts.get("caller_worktree")
    ):
        raise CreationRequestFailure("conflict", "The original allocation's caller worktree differs", worktree)
    if record.creation_nonce != receipt.get("creation_nonce"):
        raise CreationRequestFailure("conflict", "The original allocation was replaced", worktree)
    if "record_identity" in receipt:
        try:
            creation_allocation.require_record_evidence(record, receipt["record_identity"])
        except ValueError as exc:
            raise CreationRequestFailure("conflict", str(exc), worktree) from exc
    if validate_replay is not None:
        validate_replay(record, receipt)
    elif validate_record is not None:
        validate_record(record)
    return {
        "worktree": worktree,
        "creation": {"version": SCHEMA_VERSION, "status": "complete", "replayed": True},
    }


def create(
    config: cfg.Config,
    key: str,
    facts: dict[str, Any],
    allocate: Callable[
        [Callable[[dict[str, Any]], None]], dict[str, Any],
    ],
    *,
    validate_record: Callable[[tracking.WorktreeRecord], None] | None = None,
    validate_replay: Callable[[tracking.WorktreeRecord, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Persist intent before effects; only the insert winner may allocate."""
    if not isinstance(key, str) or not key.strip() or len(key) > 1024:
        raise CreationRequestFailure("invalid", "Creation key must be non-empty and at most 1024 characters")
    records = cfg.tracking_dir(config.repo_name)
    path = records.parent / "workspace-creation.sqlite3"
    digest = hashlib.sha256(key.encode()).hexdigest()
    encoded_facts = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    connection = _connection(path)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT version, facts, status, worktree FROM creations WHERE key_digest=?",
                (digest,),
            ).fetchone()
            retry_refused = (
                row is not None and row[0] == SCHEMA_VERSION and row[1] == encoded_facts
                and row[2] == "refused" and row[3] is None
            )
            if row is not None and not retry_refused:
                try:
                    return _replay(
                        row, encoded_facts, records, config.repo_name, validate_record, validate_replay,
                    )
                except CreationRequestFailure as exc:
                    if exc.status == "terminal":
                        connection.execute(
                            "UPDATE creations SET status='terminal' WHERE key_digest=?",
                            (digest,),
                        )
                        connection.commit()
                    raise
            if retry_refused:
                connection.execute(
                    "UPDATE creations SET status='pending' WHERE key_digest=?",
                    (digest,),
                )
            else:
                connection.execute(
                    "INSERT INTO creations "
                    "(key_digest, version, facts, status, worktree) "
                    "VALUES (?, ?, ?, 'pending', NULL)",
                    (digest, SCHEMA_VERSION, encoded_facts),
                )

        def reserve(worktree: dict[str, Any]) -> None:
            with connection:
                changed = connection.execute(
                    "UPDATE creations SET worktree=? WHERE key_digest=? AND status='pending' "
                    "AND worktree IS NULL",
                    (json.dumps(worktree, sort_keys=True), digest),
                ).rowcount
                if changed != 1:
                    raise CreationRequestFailure("conflict", "Creation intent already has an allocation identity")

        with _key_lock(records, digest) as live_lock:
            if not live_lock.acquired:
                raise CreationRequestFailure(
                    "pending",
                    "Creation is pending or interrupted; reconcile the original allocation, never create again",
                )
            try:
                result = allocate(reserve)
            except (RuntimeError, ValueError, OSError):
                with connection:
                    connection.execute(
                        "UPDATE creations SET status='refused' WHERE key_digest=? "
                        "AND status='pending' AND worktree IS NULL",
                        (digest,),
                    )
                raise
            worktree = result["worktree"]
            record = _owner_record(worktree, records, config.repo_name)
            dispatch_cohort.require_record(record, facts)
            if validate_record is not None:
                validate_record(record)
            with connection:
                saved_identity = connection.execute(
                    "SELECT worktree FROM creations WHERE key_digest=? AND status='pending'",
                    (digest,),
                ).fetchone()
                if saved_identity is None or saved_identity[0] is None:
                    raise CreationRequestFailure("conflict", "Creation completed without a reserved allocation identity")
                reserved = json.loads(saved_identity[0])
                if any(reserved.get(field) != worktree.get(field) for field in ("id", "repo", "branch", "path")):
                    raise CreationRequestFailure("conflict", "Creation returned a different allocation identity", reserved)
                changed = connection.execute(
                    "UPDATE creations SET status='complete', worktree=? "
                    "WHERE key_digest=? AND status='pending'",
                    (json.dumps({
                        "worktree": worktree, "creation_nonce": record.creation_nonce,
                        "record_identity": creation_allocation.record_evidence(record),
                        **({"execution_origin": creation_replay.execution_origin(config)}
                           if validate_replay is not None else {}),
                    }, sort_keys=True), digest),
                ).rowcount
                if changed != 1:
                    raise CreationRequestFailure("conflict", "Creation intent changed before completion")
            return {
                "worktree": worktree,
                "creation": {"version": SCHEMA_VERSION, "status": "complete", "replayed": False},
            }
    finally:
        connection.close()


def reconcile_pending(
    config: cfg.Config,
    key: str,
    facts: dict[str, Any],
    *,
    validate_record: Callable[[tracking.WorktreeRecord], None] | None = None,
    validate_replay: Callable[[tracking.WorktreeRecord, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Inspect and, when proven durable and inactive, reconcile an interrupted keyed creation.

    Never allocates a replacement, resets a key, fabricates a nonce or receipt,
    infers terminal status from an absent path, or takes over a live creator.
    """
    if not isinstance(key, str) or not key.strip() or len(key) > 1024:
        raise CreationRequestFailure("invalid", "Creation key must be non-empty and at most 1024 characters")
    records = cfg.tracking_dir(config.repo_name)
    path = records.parent / "workspace-creation.sqlite3"
    digest = hashlib.sha256(key.encode()).hexdigest()
    encoded_facts = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    with _key_lock(records, digest) as live_lock:
        if not live_lock.acquired:
            existing = inspect_journal(path, key)
            saved = existing.get("worktree") if isinstance(existing, dict) else None
            raise CreationRequestFailure(
                "pending",
                "Original creation is still active; wait before reconciling",
                saved if isinstance(saved, dict) else None,
            )
        if not path.exists():
            raise CreationRequestFailure("not_found", "No creation record exists for this key")
        connection = _connection(path)
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT version, facts, status, worktree FROM creations WHERE key_digest=?",
                    (digest,),
                ).fetchone()
                if row is None:
                    raise CreationRequestFailure("not_found", "No creation record exists for this key")
                version, saved_facts, status, saved_worktree = row
                if version != SCHEMA_VERSION:
                    raise CreationRequestFailure("unsupported", "Unsupported creation journal version")
                if status == "refused":
                    raise CreationRequestFailure("refused", "The original creation was refused before allocation")
                if status in ("complete", "terminal"):
                    try:
                        return _replay(
                            row, encoded_facts, records, config.repo_name, validate_record, validate_replay,
                        )
                    except CreationRequestFailure as exc:
                        if exc.status == "terminal" and status != "terminal":
                            connection.execute(
                                "UPDATE creations SET status='terminal' WHERE key_digest=?",
                                (digest,),
                            )
                            connection.commit()
                        raise
                if status != "pending":
                    raise CreationRequestFailure("invalid", "Invalid creation journal state")
                try:
                    original_facts, requested_facts = json.loads(saved_facts), json.loads(encoded_facts)
                except (ValueError, TypeError) as exc:
                    raise CreationRequestFailure("invalid", "Invalid retained creation facts") from exc
                if not isinstance(original_facts, dict) or not isinstance(requested_facts, dict):
                    raise CreationRequestFailure("invalid", "Invalid retained creation facts")
                changed = {
                    k for k in original_facts.keys() | requested_facts.keys()
                    if k not in original_facts or k not in requested_facts or original_facts[k] != requested_facts[k]
                }
                if saved_facts != encoded_facts and not (
                    changed == {"worktree_root"} and validate_replay is not None
                    and all(
                        isinstance(v, str) and Path(v).is_absolute() and _canonical_path(v) == v
                        for v in (original_facts.get("worktree_root"), requested_facts.get("worktree_root"))
                    )
                ):
                    raise CreationRequestFailure("conflict", "Creation key is already bound to different allocation facts")
                reserved = json.loads(saved_worktree) if saved_worktree is not None else None
                if (
                    not isinstance(reserved, dict)
                    or any(
                        not isinstance(reserved.get(f), str) or not reserved[f]
                        for f in ("id", "repo", "branch", "path")
                    )
                    or Path(reserved["id"]).name != reserved["id"]
                    or "/" in reserved["id"] or "\\" in reserved["id"]
                    or reserved["repo"] != config.repo_name
                ):
                    raise CreationRequestFailure(
                        "pending",
                        "Original creation was interrupted before recording an allocation identity; inspect before retrying",
                        reserved if isinstance(reserved, dict) else None,
                    )
                record_path = records / f"{reserved['id']}.yaml"
                if record_path.is_symlink() or record_path.resolve().parent != records.resolve():
                    raise CreationRequestFailure("conflict", "The original allocation's ledger is redirected", reserved)
                if not record_path.exists():
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation has no durable tracking record; inspect before retrying",
                        reserved,
                    )
                record = tracking.load_record(record_path)
                if record.status in ("finalized", "archived"):
                    connection.execute(
                        "UPDATE creations SET status='terminal' WHERE key_digest=?",
                        (digest,),
                    )
                    connection.commit()
                    raise CreationRequestFailure(
                        "terminal", "The original allocation was removed or retired", reserved,
                    )
                if not Path(record.worktree_path).is_dir():
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation checkout is missing while tracking record is active; inspect before retrying",
                        reserved,
                    )
                if reserved.get("creation_nonce") and record.creation_nonce != reserved.get("creation_nonce"):
                    raise CreationRequestFailure("conflict", "The original allocation was replaced", reserved)
                if original_facts.get("no_pair") is False and record.pair_id and not record.pair_ref:
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation has incomplete paired companion setup; inspect before retrying",
                        reserved,
                    )
                verified = _owner_record(reserved, records, config.repo_name)
                dispatch_cohort.require_record(verified, requested_facts)
                if validate_record is not None:
                    validate_record(verified)
                canonical_wt = {
                    "id": verified.worktree_id,
                    "repo": verified.repo,
                    "branch": verified.branch,
                    "path": verified.worktree_path,
                }
                receipt = {
                    "worktree": canonical_wt,
                    "creation_nonce": verified.creation_nonce,
                    "record_identity": creation_allocation.record_evidence(verified),
                    **({"execution_origin": creation_replay.execution_origin(config)}
                       if validate_replay is not None else {}),
                }
                updated = connection.execute(
                    "UPDATE creations SET status='complete', worktree=? "
                    "WHERE key_digest=? AND status='pending'",
                    (json.dumps(receipt, sort_keys=True), digest),
                ).rowcount
                if updated != 1:
                    raise CreationRequestFailure("conflict", "Creation intent changed during reconciliation", reserved)
            return {
                "worktree": canonical_wt,
                "creation": {
                    "version": SCHEMA_VERSION,
                    "status": "complete",
                    "replayed": True,
                    "reconciled": True,
                },
            }
        finally:
            connection.close()
