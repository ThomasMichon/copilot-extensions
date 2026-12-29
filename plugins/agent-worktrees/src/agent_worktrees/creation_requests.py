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
LOCK_PROTOCOL_VERSION = 1
RECEIVING_IDENTITY_INDEX = "creations_receiving_identity"
_EMPTY_SEED_SHA256 = hashlib.sha256(b"").hexdigest()


def capabilities() -> dict[str, Any]:
    """Advertise create/reconcile CLI contract capabilities without side effects."""
    return {
        "schema": "agent-worktrees.create-capabilities.v1",
        "version": 1,
        "creation_journal_version": SCHEMA_VERSION,
        "creator_lock_protocol": LOCK_PROTOCOL_VERSION,
        "reconcile_pending": True,
        "reconcile_pending_scopes": ["local"],
    }


def validate_create_cli_args(args: Any) -> dict[str, Any] | None:
    """Validate --capabilities / --reconcile-pending preconditions before any routing or effects."""
    if getattr(args, "capabilities", False):
        forbidden = (
            "creation_key", "reconcile_pending", "machine", "repo",
            "creation_request_id", "bridge", "system", "no_owner",
            "owner_ref", "seed", "no_pair", "bound_agent", "caller_worktree",
        )
        if any(getattr(args, field, None) for field in forbidden):
            raise ValueError("create --capabilities accepts no target or effects")
        return capabilities()
    if getattr(args, "reconcile_pending", False):
        key = getattr(args, "creation_key", None)
        if not isinstance(key, str) or not key.strip():
            raise CreationRequestFailure(
                "invalid", "--reconcile-pending requires a non-empty --creation-key",
            )
        if getattr(args, "creation_request_id", None) is not None:
            raise CreationRequestFailure(
                "invalid", "--reconcile-pending cannot be combined with --creation-request-id",
            )
    return None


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
    connection.execute(
        "CREATE TABLE IF NOT EXISTS creation_leases ("
        "key_digest TEXT PRIMARY KEY, lock_protocol INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS creation_pairing_intents ("
        "key_digest TEXT PRIMARY KEY, intent TEXT NOT NULL)"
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


def _check_facts_compatible(
    original_facts: dict[str, Any],
    requested_facts: dict[str, Any],
    *,
    validate_replay: Callable[[tracking.WorktreeRecord, dict[str, Any]], None] | None = None,
) -> set[str]:
    changed = {
        key for key in original_facts.keys() | requested_facts.keys()
        if key not in original_facts or key not in requested_facts or original_facts[key] != requested_facts[key]
    }
    if changed and not (
        changed == {"worktree_root"} and validate_replay is not None
        and all(
            isinstance(value, str) and Path(value).is_absolute() and _canonical_path(value) == value
            for value in (original_facts.get("worktree_root"), requested_facts.get("worktree_root"))
        )
    ):
        raise CreationRequestFailure("conflict", "Creation key is already bound to different allocation facts")
    return changed


def _normalized_owner_ref(owner_ref: str | None) -> str | None:
    if not owner_ref:
        return None
    parsed = tracking.parse_claim_ref(owner_ref)
    if parsed is not None and parsed.is_qualified:
        return tracking.format_claim_ref(parsed.machine, parsed.project, parsed.worktree_id)
    return owner_ref


def _capture_pairing_intent(config: cfg.Config, facts: dict[str, Any]) -> dict[str, Any]:
    """Snapshot original pairing requirement and destination (worktree or anchor) before effects."""
    from . import paired_allocation_location, repos as repos_mod, state_root

    kind = facts.get("kind") or "session"
    no_pair = facts.get("no_pair")
    if no_pair is True or kind not in paired_allocation_location.PAIRABLE_KINDS:
        return {"required": False}
    try:
        resolved = state_root.resolve_state_root(config)
    except Exception:
        return {"required": True, "pair_kind": "unknown", "repo": None, "anchor": None, "anchor_name": None} if no_pair is False else {"required": False}
    if not resolved.requires_external:
        return {"required": False}
    if not (resolved.bound and resolved.path and resolved.repo):
        return {"required": True, "pair_kind": "unknown", "repo": resolved.repo, "anchor": None, "anchor_name": None}
    entry = repos_mod.find_repo(resolved.repo)
    worktree_class = entry is not None and repos_mod.normalize_class(entry.repo_class) in ("worktree", "knowledge")
    anchor_name = os.path.basename(resolved.path.rstrip("/\\")) or "anchor"
    return {
        "required": True,
        "pair_kind": "worktree" if worktree_class else "anchor",
        "repo": resolved.repo,
        "anchor": _canonical_path(resolved.path),
        "anchor_name": anchor_name,
    }


def _verify_pending_pair_ready(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    original_facts: dict[str, Any],
    reserved: dict[str, Any],
    retained_pairing: dict[str, Any] | None = None,
) -> None:
    from . import paired_allocation_location, paired_claims, repos as repos_mod, state_root

    if record.pair_id and not record.pair_ref:
        raise CreationRequestFailure(
            "pending",
            "Original allocation has incomplete paired companion setup; inspect before retrying",
            reserved,
        )
    kind = original_facts.get("kind") or record.kind
    no_pair = original_facts.get("no_pair")
    if no_pair is True or kind not in paired_allocation_location.PAIRABLE_KINDS:
        return
    sidecar_exists = paired_allocation_location._path(config.repo_name, record.worktree_id).exists()
    expected_kind: str | None = None
    expected_repo: str | None = None
    expected_anchor_name: str | None = None
    pair_required = False
    if isinstance(retained_pairing, dict) and retained_pairing.get("required") is True:
        pair_required = True
        raw_kind = retained_pairing.get("pair_kind")
        expected_kind = raw_kind if isinstance(raw_kind, str) else "unknown"
        expected_repo = retained_pairing.get("repo") if isinstance(retained_pairing.get("repo"), str) else None
        expected_anchor_name = (
            retained_pairing.get("anchor_name") if isinstance(retained_pairing.get("anchor_name"), str) else None
        )
    if not pair_required:
        try:
            resolved_root = state_root.resolve_state_root(config)
        except Exception as exc:
            if no_pair is False or sidecar_exists:
                raise CreationRequestFailure(
                    "pending",
                    f"Cannot prove paired companion setup for pending allocation: {exc}",
                    reserved,
                ) from exc
            return
        pair_required = sidecar_exists or bool(
            resolved_root.requires_external and resolved_root.bound and resolved_root.path
        )
        if not pair_required:
            return
        entry = repos_mod.find_repo(resolved_root.repo) if resolved_root.repo else None
        worktree_class = sidecar_exists or (
            entry is not None and repos_mod.normalize_class(entry.repo_class) in ("worktree", "knowledge")
        )
        expected_kind = "worktree" if worktree_class else "anchor"
        expected_repo = resolved_root.repo
        expected_anchor_name = (
            os.path.basename(resolved_root.path.rstrip("/\\")) or "anchor"
            if resolved_root.path else None
        )
    if expected_kind not in ("worktree", "anchor"):
        raise CreationRequestFailure("pending", "Original allocation pairing destination could not be proven; inspect before retrying", reserved)
    if not record.pair_id or not record.pair_ref or record.pair_role != "harness" or record.pair_kind != expected_kind:
        raise CreationRequestFailure("pending", "Original allocation was interrupted before paired companion setup completed; inspect before retrying", reserved)
    if expected_kind == "anchor":
        parsed_ref = record.pair_claim_ref
        if (
            parsed_ref is None or not parsed_ref.is_qualified
            or (expected_repo is not None and parsed_ref.project != expected_repo)
            or (expected_anchor_name is not None and parsed_ref.worktree_id != expected_anchor_name)
        ):
            raise CreationRequestFailure("pending", "Original allocation anchor pairing destination does not match retained intent; inspect before retrying", reserved)
        return
    sibling = paired_claims.reciprocal_sibling(record)
    if sibling is None or sibling.status in ("finalizing", "finalized", "archived") or (expected_repo is not None and sibling.repo != expected_repo):
        raise CreationRequestFailure("pending", "Original allocation lacks durable active reciprocal companion record; inspect before retrying", reserved)


def _verify_pending_seed_ready(
    record_path: Path, original_facts: dict[str, Any], reserved: dict[str, Any],
) -> None:
    requested_sha, requested_id = original_facts.get("seed_sha256"), original_facts.get("pending_seed_id")
    seed_requested = (
        (isinstance(requested_sha, str) and requested_sha != _EMPTY_SEED_SHA256)
        or (isinstance(requested_id, str) and bool(requested_id))
    )
    if not seed_requested:
        return
    from . import launch_seed_state

    try:
        staged = launch_seed_state.peek(record_path, read_only=True)
    except (OSError, ValueError) as exc:
        raise CreationRequestFailure("pending", f"Cannot verify staged launch seed for pending allocation: {exc}", reserved) from exc
    if staged is None or staged.kind != "new":
        raise CreationRequestFailure("pending", "Original allocation was interrupted before staging the requested launch seed; inspect before retrying", reserved)
    if isinstance(requested_sha, str) and hashlib.sha256(staged.text.encode()).hexdigest() != requested_sha:
        raise CreationRequestFailure("pending", "Staged launch seed does not match original creation intent; inspect before retrying", reserved)
    if isinstance(requested_id, str) and requested_id and staged.seed_id != requested_id:
        raise CreationRequestFailure("pending", "Staged launch seed identity does not match original creation intent; inspect before retrying", reserved)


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
    with _key_lock(records, digest) as live_lock:
        if not live_lock.acquired:
            existing = inspect_journal(path, key)
            if existing is not None:
                _check_facts_compatible(
                    existing["facts"], json.loads(encoded_facts), validate_replay=validate_replay,
                )
                saved_wt = existing["worktree"]
                if existing["status"] == "complete":
                    saved_row = (
                        SCHEMA_VERSION,
                        json.dumps(existing["facts"], sort_keys=True, separators=(",", ":")),
                        existing["status"],
                        json.dumps(saved_wt, sort_keys=True) if saved_wt is not None else None,
                    )
                    return _replay(
                        saved_row, encoded_facts, records, config.repo_name,
                        validate_record, validate_replay,
                    )
                if existing["status"] == "terminal":
                    raise CreationRequestFailure(
                        "terminal", "The original allocation is permanently terminal",
                        saved_wt.get("worktree") if isinstance(saved_wt, dict) else None,
                    )
                raise CreationRequestFailure(
                    "pending",
                    "Creation is pending or interrupted; reconcile the original allocation, never create again",
                    saved_wt if isinstance(saved_wt, dict) else None,
                )
            raise CreationRequestFailure(
                "pending",
                "Creation is pending or interrupted; reconcile the original allocation, never create again",
            )
        pairing_snapshot = _capture_pairing_intent(config, facts)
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
                            connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                            connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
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
                connection.execute(
                    "INSERT OR REPLACE INTO creation_leases (key_digest, lock_protocol) VALUES (?, ?)",
                    (digest, LOCK_PROTOCOL_VERSION),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO creation_pairing_intents (key_digest, intent) VALUES (?, ?)",
                    (digest, json.dumps(pairing_snapshot, sort_keys=True, separators=(",", ":"))),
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

            try:
                result = allocate(reserve)
            except (RuntimeError, ValueError, OSError):
                with connection:
                    changed = connection.execute(
                        "UPDATE creations SET status='refused' WHERE key_digest=? "
                        "AND status='pending' AND worktree IS NULL",
                        (digest,),
                    ).rowcount
                    if changed == 1:
                        connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                        connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
                raise
            worktree = result["worktree"]
            record = _owner_record(worktree, records, config.repo_name)
            dispatch_cohort.require_record(record, facts)
            if validate_record is not None:
                validate_record(record)
            record_path = records / f"{worktree['id']}.yaml"
            with tracking._RecordLock(record_path, require_sidecar=True):
                fresh = _owner_record(worktree, records, config.repo_name)
                if fresh.status in ("finalizing", "finalized", "archived"):
                    raise CreationRequestFailure(
                        "pending", "Original allocation entered finalization before completion", worktree,
                    )
                dispatch_cohort.require_record(fresh, facts)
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
                            "worktree": worktree, "creation_nonce": fresh.creation_nonce,
                            "record_identity": creation_allocation.record_evidence(fresh),
                            **({"execution_origin": creation_replay.execution_origin(config)}
                               if validate_replay is not None else {}),
                        }, sort_keys=True), digest),
                    ).rowcount
                    if changed != 1:
                        raise CreationRequestFailure("conflict", "Creation intent changed before completion")
                    connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                    connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
            return {
                "worktree": worktree,
                "creation": {"version": SCHEMA_VERSION, "status": "complete", "replayed": False},
            }
        finally:
            connection.close()


def _verify_pending_record_identity(
    record: tracking.WorktreeRecord,
    reserved: dict[str, Any],
    reserved_nonce: str,
    original_facts: dict[str, Any],
    requested_facts: dict[str, Any],
) -> None:
    if (
        record.worktree_id != reserved["id"]
        or record.repo != reserved["repo"]
        or record.branch != reserved["branch"]
        or _canonical_path(record.worktree_path) != _canonical_path(reserved["path"])
    ):
        raise CreationRequestFailure("conflict", "The original allocation's owner identity changed", reserved)
    if not record.creation_nonce:
        raise CreationRequestFailure("pending", "The allocation has no authoritative creation nonce", reserved)
    if record.creation_nonce != reserved_nonce:
        raise CreationRequestFailure("conflict", "The original allocation was replaced", reserved)
    if "owner_ref" in original_facts and (
        _normalized_owner_ref(record.owner_ref) != _normalized_owner_ref(original_facts.get("owner_ref"))
    ):
        raise CreationRequestFailure("conflict", "The original allocation's owner_ref changed", reserved)
    try:
        creation_allocation.require_result_identity(record, reserved)
    except ValueError as exc:
        raise CreationRequestFailure("conflict", str(exc), reserved) from exc
    dispatch_cohort.require_record(record, requested_facts)
    if (
        requested_facts.get("kind") == "bridge"
        and record.caller_worktree != requested_facts.get("caller_worktree")
    ):
        raise CreationRequestFailure("conflict", "The original allocation's caller worktree differs", reserved)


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
            if existing is not None:
                _check_facts_compatible(
                    existing["facts"], json.loads(encoded_facts),
                    validate_replay=validate_replay,
                )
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
            # Phase 1: short read-only snapshot (no SQLite writer lock held during filesystem,
            # git, pairing, replay, or mutation-authority checks).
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
                        with connection:
                            connection.execute("BEGIN IMMEDIATE")
                            connection.execute(
                                "UPDATE creations SET status='terminal' "
                                "WHERE key_digest=? AND status=?",
                                (digest, status),
                            )
                            connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                    raise
            if status != "pending":
                raise CreationRequestFailure("invalid", "Invalid creation journal state")
            try:
                original_facts, requested_facts = json.loads(saved_facts), json.loads(encoded_facts)
            except (ValueError, TypeError) as exc:
                raise CreationRequestFailure("invalid", "Invalid retained creation facts") from exc
            if not isinstance(original_facts, dict) or not isinstance(requested_facts, dict):
                raise CreationRequestFailure("invalid", "Invalid retained creation facts")
            changed = _check_facts_compatible(
                original_facts, requested_facts, validate_replay=validate_replay,
            )
            reserved = json.loads(saved_worktree) if saved_worktree is not None else None
            lease_row = connection.execute(
                "SELECT lock_protocol FROM creation_leases WHERE key_digest=?",
                (digest,),
            ).fetchone()
            if lease_row is None or lease_row[0] != LOCK_PROTOCOL_VERSION:
                raise CreationRequestFailure(
                    "pending",
                    "Original creation predates creator-lease locking; cannot prove creator inactivity safely",
                    reserved if isinstance(reserved, dict) else None,
                )
            pair_row = connection.execute(
                "SELECT intent FROM creation_pairing_intents WHERE key_digest=?",
                (digest,),
            ).fetchone()
            retained_pairing = json.loads(pair_row[0]) if pair_row is not None else None

            # Phase 2: verify identity, lifecycle, pairing, seeding, and mutation authority
            # OUTSIDE any SQLite writer transaction while still holding the per-key creator lease.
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
            if changed == {"worktree_root"} and (
                not isinstance(original_facts.get("worktree_root"), str)
                or original_facts["worktree_root"] != _canonical_path(str(Path(reserved["path"]).parent))
            ):
                raise CreationRequestFailure("conflict", "Original creation root has no retained allocation proof", reserved)
            reserved_nonce = reserved.get("creation_nonce")
            if not isinstance(reserved_nonce, str) or not reserved_nonce:
                raise CreationRequestFailure(
                    "pending",
                    "Original creation lacks a retained creation nonce; cannot verify allocation identity safely",
                    reserved,
                )
            record_path = records / f"{reserved['id']}.yaml"
            if record_path.is_symlink() or record_path.resolve().parent != records.resolve():
                raise CreationRequestFailure("conflict", "The original allocation's ledger is redirected", reserved)
            try:
                record = tracking.load_record(record_path)
            except FileNotFoundError:
                raise CreationRequestFailure(
                    "pending",
                    "Original allocation has no durable tracking record; inspect before retrying",
                    reserved,
                ) from None
            _verify_pending_record_identity(
                record, reserved, reserved_nonce, original_facts, requested_facts,
            )
            canonical_wt = {
                "id": record.worktree_id,
                "repo": record.repo,
                "branch": record.branch,
                "path": record.worktree_path,
            }
            if record.status in ("finalized", "archived"):
                if validate_record is not None:
                    validate_record(record)
                with tracking._RecordLock(record_path, require_sidecar=True):
                    try:
                        locked_term = tracking.load_record(record_path)
                    except FileNotFoundError:
                        raise CreationRequestFailure(
                            "pending",
                            "Original allocation ledger disappeared during terminal publication; inspect before retrying",
                            reserved,
                        ) from None
                    _verify_pending_record_identity(
                        locked_term, reserved, reserved_nonce, original_facts, requested_facts,
                    )
                    if locked_term.status not in ("finalized", "archived"):
                        raise CreationRequestFailure(
                            "pending",
                            "Original allocation left terminal state during reconciliation; inspect before retrying",
                            reserved,
                        )
                    terminal_receipt = {
                        "worktree": canonical_wt,
                        "creation_nonce": locked_term.creation_nonce,
                        "record_identity": creation_allocation.record_evidence(locked_term),
                        **({"execution_origin": creation_replay.execution_origin(config)}
                           if validate_replay is not None else {}),
                    }
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        connection.execute(
                            "UPDATE creations SET status='terminal', worktree=? "
                            "WHERE key_digest=? AND status='pending' AND worktree=?",
                            (json.dumps(terminal_receipt, sort_keys=True), digest, saved_worktree),
                        )
                        connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                        connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
                raise CreationRequestFailure(
                    "terminal", "The original allocation was removed or retired", canonical_wt,
                )
            if record.status == "finalizing":
                raise CreationRequestFailure(
                    "pending",
                    "Original allocation is currently finalizing; wait for finalization to settle",
                    reserved,
                )
            try:
                checkout = Path(record.worktree_path).stat()
            except FileNotFoundError:
                checkout = None
            if checkout is None or not stat.S_ISDIR(checkout.st_mode):
                raise CreationRequestFailure(
                    "pending",
                    "Original allocation checkout is missing while tracking record is active; inspect before retrying",
                    reserved,
                )
            if original_facts.get("receiving_allocation") is not None and not isinstance(
                reserved.get("receiving_ready"), dict
            ):
                raise CreationRequestFailure(
                    "pending",
                    "Original receiving allocation has not checkpointed tail readiness; inspect before retrying",
                    reserved,
                )
            _verify_pending_pair_ready(config, record, original_facts, reserved, retained_pairing)
            _verify_pending_seed_ready(record_path, original_facts, reserved)
            try:
                verified = _owner_record(reserved, records, config.repo_name)
            except CreationRequestFailure as exc:
                if exc.status == "terminal":
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation changed during reconciliation; inspect before retrying",
                        reserved,
                    ) from exc
                raise
            if verified.status in ("finalizing", "finalized", "archived"):
                raise CreationRequestFailure(
                    "pending",
                    "Original allocation entered finalization during reconciliation; inspect before retrying",
                    reserved,
                )
            _verify_pending_record_identity(
                verified, reserved, reserved_nonce, original_facts, requested_facts,
            )
            if validate_record is not None:
                validate_record(verified)
            receipt = {
                "worktree": canonical_wt,
                "creation_nonce": verified.creation_nonce,
                "record_identity": creation_allocation.record_evidence(verified),
                **({"execution_origin": creation_replay.execution_origin(config)}
                   if validate_replay is not None else {}),
            }
            if validate_replay is not None:
                validate_replay(verified, receipt)

            # Phase 3: serialize final status/identity check and publication under _RecordLock
            # so concurrent finalization cannot interleave with publishing complete.
            with tracking._RecordLock(record_path, require_sidecar=True):
                try:
                    locked = _owner_record(reserved, records, config.repo_name)
                except CreationRequestFailure as exc:
                    if exc.status == "terminal":
                        raise CreationRequestFailure(
                            "pending",
                            "Original allocation changed before publication; inspect before retrying",
                            reserved,
                        ) from exc
                    raise
                if locked.status in ("finalizing", "finalized", "archived"):
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation entered finalization before publication; inspect before retrying",
                        reserved,
                    )
                _verify_pending_record_identity(
                    locked, reserved, reserved_nonce, original_facts, requested_facts,
                )
                if creation_allocation.record_evidence(locked) != receipt["record_identity"]:
                    raise CreationRequestFailure(
                        "pending",
                        "Original allocation metadata changed before publication; inspect before retrying",
                        reserved,
                    )
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    updated = connection.execute(
                        "UPDATE creations SET status='complete', worktree=? "
                        "WHERE key_digest=? AND status='pending' AND worktree=?",
                        (json.dumps(receipt, sort_keys=True), digest, saved_worktree),
                    ).rowcount
                    if updated != 1:
                        raise CreationRequestFailure("conflict", "Creation intent changed during reconciliation", reserved)
                    connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                    connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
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
