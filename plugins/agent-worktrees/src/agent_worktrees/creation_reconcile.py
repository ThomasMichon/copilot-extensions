"""Owner-native pending creation reconciliation, pairing/seed verification, and CLI capabilities."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from . import config as cfg, creation_allocation, creation_replay, dispatch_cohort, tracking

LOCK_PROTOCOL_VERSION = 1
_EMPTY_SEED_SHA256 = hashlib.sha256(b"").hexdigest()


def capabilities() -> dict[str, Any]:
    """Advertise create/reconcile CLI contract capabilities without side effects."""
    from . import creation_requests as cr

    return {
        "schema": "agent-worktrees.create-capabilities.v1",
        "version": 1,
        "creation_journal_version": cr.SCHEMA_VERSION,
        "creator_lock_protocol": LOCK_PROTOCOL_VERSION,
        "reconcile_pending": True,
        "reconcile_pending_scopes": ["local"],
    }


def validate_create_cli_args(args: Any) -> dict[str, Any] | None:
    """Validate --capabilities / --reconcile-pending preconditions before any routing or effects."""
    from . import creation_requests as cr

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
            raise cr.CreationRequestFailure(
                "invalid", "--reconcile-pending requires a non-empty --creation-key",
            )
        if getattr(args, "creation_request_id", None) is not None:
            raise cr.CreationRequestFailure(
                "invalid", "--reconcile-pending cannot be combined with --creation-request-id",
            )
    return None


def _normalized_owner_ref(owner_ref: str | None) -> str | None:
    if not owner_ref:
        return None
    parsed = tracking.parse_claim_ref(owner_ref)
    if parsed is not None and parsed.is_qualified:
        return tracking.format_claim_ref(parsed.machine, parsed.project, parsed.worktree_id)
    return owner_ref


def _worktree_projection(record: tracking.WorktreeRecord) -> dict[str, Any]:
    """Build a worktree dict carrying machine identity and pairing fields expected by callers."""
    return {
        "id": record.worktree_id,
        "repo": record.repo,
        "branch": record.branch,
        "path": record.worktree_path,
        **({"machine": record.machine} if record.machine else {}),
        **({"platform": record.platform} if record.platform else {}),
        **({"pair_id": record.pair_id} if record.pair_id else {}),
        **({"pair_role": record.pair_role} if record.pair_role else {}),
        **({"pair_ref": record.pair_ref} if record.pair_ref else {}),
        **({"pair_kind": record.pair_kind} if record.pair_kind else {}),
        **(record.machine_identity.to_record_fields() if record.machine_identity is not None else {}),
    }


def _capture_pairing_intent(config: cfg.Config, facts: dict[str, Any]) -> dict[str, Any]:
    """Snapshot original pairing requirement and destination (worktree or anchor) before effects."""
    from . import creation_requests as cr, paired_allocation_location, repos as repos_mod, state_root

    kind = facts.get("kind") or "session"
    no_pair = facts.get("no_pair")
    if no_pair is True or kind not in paired_allocation_location.PAIRABLE_KINDS:
        return {"required": False}
    try:
        resolved = state_root.resolve_state_root(config)
    except Exception:
        if no_pair is False:
            return {"required": True, "pair_kind": "unknown", "repo": None, "anchor": None, "anchor_name": None}
        return {"required": False}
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
        "anchor": cr._canonical_path(resolved.path),
        "anchor_name": anchor_name,
    }


def _verify_pending_pair_ready(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    original_facts: dict[str, Any],
    reserved: dict[str, Any],
    retained_pairing: dict[str, Any] | None = None,
) -> None:
    from . import creation_requests as cr, paired_allocation_location, paired_claims, repos as repos_mod, state_root

    if record.pair_id and not record.pair_ref:
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation has incomplete paired companion setup; inspect before retrying",
            reserved,
        )
    kind = original_facts.get("kind") or record.kind
    no_pair = original_facts.get("no_pair")
    if no_pair is True or kind not in paired_allocation_location.PAIRABLE_KINDS:
        return
    sidecar_exists = paired_allocation_location._path(config.repo_name, record.worktree_id).exists()
    if (
        isinstance(retained_pairing, dict)
        and retained_pairing.get("required") is False
        and not sidecar_exists
        and not record.pair_id
        and not record.pair_ref
    ):
        return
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
                raise cr.CreationRequestFailure(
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
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation pairing destination could not be proven; inspect before retrying",
            reserved,
        )
    if not record.pair_id or not record.pair_ref or record.pair_role != "harness" or record.pair_kind != expected_kind:
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation was interrupted before paired companion setup completed; inspect before retrying",
            reserved,
        )
    if expected_kind == "anchor":
        parsed_ref = record.pair_claim_ref
        if (
            parsed_ref is None or not parsed_ref.is_qualified
            or (expected_repo is not None and parsed_ref.project != expected_repo)
            or (expected_anchor_name is not None and parsed_ref.worktree_id != expected_anchor_name)
        ):
            raise cr.CreationRequestFailure(
                "pending",
                "Original allocation anchor pairing destination does not match retained intent; inspect before retrying",
                reserved,
            )
        return
    sibling = paired_claims.reciprocal_sibling(record)
    if (
        sibling is None
        or sibling.status in ("finalizing", "finalized", "archived")
        or (expected_repo is not None and sibling.repo != expected_repo)
    ):
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation lacks durable active reciprocal companion record; inspect before retrying",
            reserved,
        )
    sib_checkout: os.stat_result | None = None
    try:
        sib_checkout = Path(sibling.worktree_path).stat()
    except FileNotFoundError:
        sib_checkout = None
    if sib_checkout is None or not stat.S_ISDIR(sib_checkout.st_mode):
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation companion checkout directory is missing; inspect before retrying",
            reserved,
        )


def _verify_pending_seed_ready(
    record_path: Path, original_facts: dict[str, Any], reserved: dict[str, Any],
) -> None:
    from . import creation_requests as cr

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
        raise cr.CreationRequestFailure(
            "pending", f"Cannot verify staged launch seed for pending allocation: {exc}", reserved,
        ) from exc
    if staged is None or staged.kind != "new":
        raise cr.CreationRequestFailure(
            "pending",
            "Original allocation was interrupted before staging the requested launch seed; inspect before retrying",
            reserved,
        )
    if isinstance(requested_sha, str) and hashlib.sha256(staged.text.encode()).hexdigest() != requested_sha:
        raise cr.CreationRequestFailure(
            "pending", "Staged launch seed does not match original creation intent; inspect before retrying", reserved,
        )
    if isinstance(requested_id, str) and requested_id and staged.seed_id != requested_id:
        raise cr.CreationRequestFailure(
            "pending", "Staged launch seed identity does not match original creation intent; inspect before retrying", reserved,
        )


def _verify_record_identity(
    record: tracking.WorktreeRecord,
    worktree: dict[str, Any],
    expected_nonce: str,
    original_facts: dict[str, Any],
    requested_facts: dict[str, Any],
) -> None:
    from . import creation_requests as cr

    if (
        record.worktree_id != worktree["id"]
        or record.repo != worktree["repo"]
        or record.branch != worktree["branch"]
        or cr._canonical_path(record.worktree_path) != cr._canonical_path(worktree["path"])
    ):
        raise cr.CreationRequestFailure("conflict", "The original allocation's owner identity changed", worktree)
    if not record.creation_nonce:
        raise cr.CreationRequestFailure("pending", "The allocation has no authoritative creation nonce", worktree)
    if record.creation_nonce != expected_nonce:
        raise cr.CreationRequestFailure("conflict", "The original allocation was replaced", worktree)
    if "owner_ref" in original_facts and (
        _normalized_owner_ref(record.owner_ref) != _normalized_owner_ref(original_facts.get("owner_ref"))
    ):
        raise cr.CreationRequestFailure("conflict", "The original allocation's owner_ref changed", worktree)
    try:
        creation_allocation.require_result_identity(record, worktree)
    except ValueError as exc:
        raise cr.CreationRequestFailure("conflict", str(exc), worktree) from exc
    dispatch_cohort.require_record(record, requested_facts)
    if (
        requested_facts.get("kind") == "bridge"
        and record.caller_worktree != requested_facts.get("caller_worktree")
    ):
        raise cr.CreationRequestFailure("conflict", "The original allocation's caller worktree differs", worktree)


def _verify_checkout_git_family(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    original_facts: dict[str, Any],
    worktree: dict[str, Any],
) -> None:
    """Verify a checkout directory still belongs to its anchor's Git family and worktree registry."""
    from . import creation_requests as cr, git_ops

    repo_cfg = config.repos.get(config.repo_name) if isinstance(config.repos, dict) else None
    raw_anchor = (
        repo_cfg.anchor
        if repo_cfg is not None and isinstance(repo_cfg.anchor, str) and repo_cfg.anchor
        else (original_facts.get("anchor") if isinstance(original_facts.get("anchor"), str) else None)
    )
    if not raw_anchor:
        return
    anchor_path = Path(raw_anchor)
    has_dot_git = (anchor_path / ".git").exists()
    is_bare_anchor = not has_dot_git and (anchor_path / "HEAD").is_file() and (anchor_path / "objects").is_dir()
    if not has_dot_git and not is_bare_anchor:
        return
    checkout_path = Path(record.worktree_path)
    if not (checkout_path / ".git").exists():
        raise cr.CreationRequestFailure(
            "conflict",
            "Original allocation checkout is not a registered Git worktree of its anchor",
            worktree,
        )
    try:
        anchor_prefix = ("--git-dir", str(anchor_path)) if is_bare_anchor else ()
        anchor_res = git_ops.git(
            *anchor_prefix, "rev-parse", "--path-format=absolute", "--git-common-dir",
            cwd=anchor_path, isolated_repository=True, input_data=b"", timeout=10.0, kill_tree=True,
        )
        checkout_res = git_ops.git(
            "rev-parse", "--path-format=absolute", "--git-common-dir",
            cwd=checkout_path, isolated_repository=True, input_data=b"", timeout=10.0, kill_tree=True,
        )
        if is_bare_anchor:
            wt_res = git_ops.git(
                "--git-dir", str(anchor_path), "worktree", "list", "--porcelain", "-z",
                cwd=anchor_path, isolated_repository=True, input_data=b"", timeout=10.0, kill_tree=True,
            )
            registered = [
                Path(line[len("worktree "):])
                for line in os.fsdecode(wt_res.stdout or b"").split("\0")
                if line.startswith("worktree ")
            ]
        else:
            registered = git_ops.list_worktree_paths(
                cwd=anchor_path, fail_on_error=True, isolated_repository=True,
            )
    except (git_ops.GitError, TimeoutError, OSError, RuntimeError) as exc:
        raise cr.CreationRequestFailure(
            "pending",
            f"Cannot verify original allocation Git checkout registration: {exc}",
            worktree,
        ) from exc
    anchor_common = cr._canonical_path(os.fsdecode(anchor_res.stdout).strip())
    checkout_common = cr._canonical_path(os.fsdecode(checkout_res.stdout).strip())
    if checkout_common != anchor_common:
        raise cr.CreationRequestFailure(
            "conflict",
            "Original allocation checkout belongs to a different Git repository family",
            worktree,
        )
    registered_paths = {cr._canonical_path(str(p)) for p in registered}
    if cr._canonical_path(str(checkout_path)) not in registered_paths:
        raise cr.CreationRequestFailure(
            "conflict",
            "Original allocation checkout is not registered with its Git anchor",
            worktree,
        )


def _verify_tool_roster_ready(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    reserved: dict[str, Any],
) -> None:
    """When copilot_plugin_profile is configured, prove or resume owner-authorized roster preparation."""
    from . import creation_requests as cr, local_cache_refresh

    repo_cfg = config.repos.get(config.repo_name) if isinstance(config.repos, dict) else None
    if repo_cfg is None or getattr(repo_cfg, "copilot_plugin_profile", None) is None:
        return
    try:
        local_cache_refresh.prepare_tool_roster(record.worktree_path, config=config)
    except (local_cache_refresh.ToolRosterAdmissionError, OSError, RuntimeError, ValueError) as exc:
        raise cr.CreationRequestFailure(
            "pending",
            f"Original allocation tool roster preparation is incomplete: {exc}",
            reserved,
        ) from exc


def _reconcile_completed_row(
    config: cfg.Config,
    connection: Any,
    digest: str,
    row: tuple[Any, Any, Any, Any],
    encoded_facts: str,
    records: Path,
    project: str,
    validate_record: Callable[[tracking.WorktreeRecord], None] | None,
    validate_replay: Callable[[tracking.WorktreeRecord, dict[str, Any]], None] | None,
) -> dict[str, Any]:
    """Identity-first, explicit-lifecycle reconciliation for already-completed journal rows."""
    from . import creation_requests as cr

    _version, saved_facts, _status, saved_worktree = row
    try:
        original_facts, requested_facts = json.loads(saved_facts), json.loads(encoded_facts)
    except (ValueError, TypeError) as exc:
        raise cr.CreationRequestFailure("invalid", "Invalid retained creation facts") from exc
    if not isinstance(original_facts, dict) or not isinstance(requested_facts, dict):
        raise cr.CreationRequestFailure("invalid", "Invalid retained creation facts")
    changed = cr._check_facts_compatible(original_facts, requested_facts, validate_replay=validate_replay)
    receipt = json.loads(saved_worktree) if saved_worktree is not None else None
    if not isinstance(receipt, dict) or not isinstance(receipt.get("worktree"), dict):
        raise cr.CreationRequestFailure("invalid", "Invalid creation result")
    worktree = receipt["worktree"]
    if changed == {"worktree_root"} and (
        not isinstance(original_facts.get("worktree_root"), str)
        or original_facts["worktree_root"] != cr._canonical_path(str(Path(worktree.get("path", "")).parent))
    ):
        raise cr.CreationRequestFailure("conflict", "Original creation root has no retained allocation proof", worktree)
    if (
        any(not isinstance(worktree.get(f), str) or not worktree[f] for f in ("id", "repo", "branch", "path"))
        or Path(worktree["id"]).name != worktree["id"]
        or "/" in worktree["id"] or "\\" in worktree["id"]
        or worktree["repo"] != project
    ):
        raise cr.CreationRequestFailure("conflict", "Invalid owner-returned allocation identity", worktree)
    receipt_nonce = receipt.get("creation_nonce")
    if not isinstance(receipt_nonce, str) or not receipt_nonce:
        raise cr.CreationRequestFailure(
            "pending", "Completed receipt lacks a retained creation nonce; cannot verify identity safely", worktree,
        )
    record_path = records / f"{worktree['id']}.yaml"
    if record_path.is_symlink() or record_path.resolve().parent != records.resolve():
        raise cr.CreationRequestFailure("conflict", "The original allocation's ledger is redirected", worktree)
    try:
        record = tracking.load_record(record_path)
    except FileNotFoundError:
        raise cr.CreationRequestFailure(
            "pending", "Completed allocation's tracking record is missing; inspect before retrying", worktree,
        ) from None
    _verify_record_identity(record, worktree, receipt_nonce, original_facts, requested_facts)
    if "record_identity" in receipt:
        try:
            creation_allocation.require_record_evidence(record, receipt["record_identity"])
        except ValueError as exc:
            raise cr.CreationRequestFailure("conflict", str(exc), worktree) from exc
    if record.status in ("finalized", "archived"):
        if validate_record is not None:
            validate_record(record)
        with tracking._RecordLock(record_path, require_sidecar=True):
            try:
                locked_term = tracking.load_record(record_path)
            except FileNotFoundError:
                raise cr.CreationRequestFailure(
                    "pending", "Completed allocation ledger disappeared during terminalization; inspect before retrying", worktree,
                ) from None
            _verify_record_identity(locked_term, worktree, receipt_nonce, original_facts, requested_facts)
            if "record_identity" in receipt:
                try:
                    creation_allocation.require_record_evidence(locked_term, receipt["record_identity"])
                except ValueError as exc:
                    raise cr.CreationRequestFailure("conflict", str(exc), worktree) from exc
            if locked_term.status not in ("finalized", "archived"):
                raise cr.CreationRequestFailure(
                    "pending", "Completed allocation left terminal state during reconciliation; inspect before retrying", worktree,
                )
            receipt_term = {**receipt, "lifecycle_verified": True}
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE creations SET status='terminal', worktree=? WHERE key_digest=? AND status='complete'",
                    (json.dumps(receipt_term, sort_keys=True), digest),
                )
                connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
        raise cr.CreationRequestFailure(
            "terminal", "The original allocation was removed or retired", worktree,
            lifecycle_verified=True,
        )
    if record.status == "finalizing":
        raise cr.CreationRequestFailure(
            "pending", "Completed allocation is currently finalizing; wait for finalization to settle", worktree,
        )
    checkout: os.stat_result | None = None
    try:
        checkout = Path(record.worktree_path).stat()
    except FileNotFoundError:
        checkout = None
    if checkout is None or not stat.S_ISDIR(checkout.st_mode):
        raise cr.CreationRequestFailure(
            "pending", "Completed allocation checkout is missing while tracking record is active; inspect before retrying", worktree,
        )
    _verify_checkout_git_family(config, record, original_facts, worktree)
    if validate_replay is not None:
        validate_replay(record, receipt)
    elif validate_record is not None:
        validate_record(record)
    return {
        "worktree": worktree,
        "creation": {"version": cr.SCHEMA_VERSION, "status": "complete", "replayed": True},
    }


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
    from . import creation_requests as cr

    if not isinstance(key, str) or not key.strip() or len(key) > 1024:
        raise cr.CreationRequestFailure("invalid", "Creation key must be non-empty and at most 1024 characters")
    records = cfg.tracking_dir(config.repo_name)
    path = records.parent / "workspace-creation.sqlite3"
    digest = hashlib.sha256(key.encode()).hexdigest()
    encoded_facts = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    with cr._key_lock(records, digest) as live_lock:
        if not live_lock.acquired:
            existing = cr.inspect_journal(path, key)
            if existing is not None:
                cr._check_facts_compatible(
                    existing["facts"], json.loads(encoded_facts),
                    validate_replay=validate_replay,
                )
            saved = existing.get("worktree") if isinstance(existing, dict) else None
            raise cr.CreationRequestFailure(
                "pending",
                "Original creation is still active; wait before reconciling",
                saved if isinstance(saved, dict) else None,
            )
        if not path.exists():
            raise cr.CreationRequestFailure("not_found", "No creation record exists for this key")
        connection = cr._connection(path)
        try:
            # Phase 1: short read-only snapshot (no SQLite writer lock held during filesystem,
            # git, pairing, replay, or mutation-authority checks).
            row = connection.execute(
                "SELECT version, facts, status, worktree FROM creations WHERE key_digest=?",
                (digest,),
            ).fetchone()
            if row is None:
                raise cr.CreationRequestFailure("not_found", "No creation record exists for this key")
            version, saved_facts, status, saved_worktree = row
            if version != cr.SCHEMA_VERSION:
                raise cr.CreationRequestFailure("unsupported", "Unsupported creation journal version")
            if status == "refused":
                raise cr.CreationRequestFailure("refused", "The original creation was refused before allocation")
            if status == "terminal":
                return cr._replay(
                    row, encoded_facts, records, config.repo_name, validate_record, validate_replay,
                )
            if status == "complete":
                return _reconcile_completed_row(
                    config, connection, digest, row, encoded_facts, records, config.repo_name,
                    validate_record, validate_replay,
                )
            if status != "pending":
                raise cr.CreationRequestFailure("invalid", "Invalid creation journal state")
            try:
                original_facts, requested_facts = json.loads(saved_facts), json.loads(encoded_facts)
            except (ValueError, TypeError) as exc:
                raise cr.CreationRequestFailure("invalid", "Invalid retained creation facts") from exc
            if not isinstance(original_facts, dict) or not isinstance(requested_facts, dict):
                raise cr.CreationRequestFailure("invalid", "Invalid retained creation facts")
            changed = cr._check_facts_compatible(
                original_facts, requested_facts, validate_replay=validate_replay,
            )
            reserved = json.loads(saved_worktree) if saved_worktree is not None else None
            lease_row = connection.execute(
                "SELECT lock_protocol FROM creation_leases WHERE key_digest=?",
                (digest,),
            ).fetchone()
            if lease_row is None or lease_row[0] != LOCK_PROTOCOL_VERSION:
                raise cr.CreationRequestFailure(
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
                or any(not isinstance(reserved.get(f), str) or not reserved[f] for f in ("id", "repo", "branch", "path"))
                or Path(reserved["id"]).name != reserved["id"]
                or "/" in reserved["id"] or "\\" in reserved["id"]
                or reserved["repo"] != config.repo_name
            ):
                raise cr.CreationRequestFailure(
                    "pending",
                    "Original creation was interrupted before recording an allocation identity; inspect before retrying",
                    reserved if isinstance(reserved, dict) else None,
                )
            if changed == {"worktree_root"} and (
                not isinstance(original_facts.get("worktree_root"), str)
                or original_facts["worktree_root"] != cr._canonical_path(str(Path(reserved["path"]).parent))
            ):
                raise cr.CreationRequestFailure("conflict", "Original creation root has no retained allocation proof", reserved)
            reserved_nonce = reserved.get("creation_nonce")
            if not isinstance(reserved_nonce, str) or not reserved_nonce:
                raise cr.CreationRequestFailure(
                    "pending",
                    "Original creation lacks a retained creation nonce; cannot verify allocation identity safely",
                    reserved,
                )
            record_path = records / f"{reserved['id']}.yaml"
            if record_path.is_symlink() or record_path.resolve().parent != records.resolve():
                raise cr.CreationRequestFailure("conflict", "The original allocation's ledger is redirected", reserved)
            try:
                record = tracking.load_record(record_path)
            except FileNotFoundError:
                raise cr.CreationRequestFailure(
                    "pending",
                    "Original allocation has no durable tracking record; inspect before retrying",
                    reserved,
                ) from None
            _verify_record_identity(record, reserved, reserved_nonce, original_facts, requested_facts)
            canonical_wt = _worktree_projection(record)
            if record.status in ("finalized", "archived"):
                if validate_record is not None:
                    validate_record(record)
                with tracking._RecordLock(record_path, require_sidecar=True):
                    try:
                        locked_term = tracking.load_record(record_path)
                    except FileNotFoundError:
                        raise cr.CreationRequestFailure(
                            "pending",
                            "Original allocation ledger disappeared during terminal publication; inspect before retrying",
                            reserved,
                        ) from None
                    _verify_record_identity(locked_term, reserved, reserved_nonce, original_facts, requested_facts)
                    if locked_term.status not in ("finalized", "archived"):
                        raise cr.CreationRequestFailure(
                            "pending",
                            "Original allocation left terminal state during reconciliation; inspect before retrying",
                            reserved,
                        )
                    canonical_term = _worktree_projection(locked_term)
                    terminal_receipt = {
                        "worktree": canonical_term,
                        "creation_nonce": locked_term.creation_nonce,
                        "record_identity": creation_allocation.record_evidence(locked_term),
                        "lifecycle_verified": True,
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
                raise cr.CreationRequestFailure(
                    "terminal", "The original allocation was removed or retired", canonical_term,
                    lifecycle_verified=True,
                )
            if record.status == "finalizing":
                raise cr.CreationRequestFailure(
                    "pending", "Original allocation is currently finalizing; wait for finalization to settle", reserved,
                )
            checkout: os.stat_result | None = None
            try:
                checkout = Path(record.worktree_path).stat()
            except FileNotFoundError:
                checkout = None
            if checkout is None or not stat.S_ISDIR(checkout.st_mode):
                raise cr.CreationRequestFailure(
                    "pending",
                    "Original allocation checkout is missing while tracking record is active; inspect before retrying",
                    reserved,
                )
            _verify_checkout_git_family(config, record, original_facts, reserved)
            if original_facts.get("receiving_allocation") is not None and not isinstance(
                reserved.get("receiving_ready"), dict
            ):
                raise cr.CreationRequestFailure(
                    "pending",
                    "Original receiving allocation has not checkpointed tail readiness; inspect before retrying",
                    reserved,
                )
            _verify_pending_pair_ready(config, record, original_facts, reserved, retained_pairing)
            cr._verify_pending_seed_ready(record_path, original_facts, reserved)
            try:
                verified = cr._owner_record(reserved, records, config.repo_name)
            except cr.CreationRequestFailure as exc:
                if exc.status == "terminal":
                    raise cr.CreationRequestFailure(
                        "pending", "Original allocation changed during reconciliation; inspect before retrying", reserved,
                    ) from exc
                raise
            if verified.status in ("finalizing", "finalized", "archived"):
                raise cr.CreationRequestFailure(
                    "pending", "Original allocation entered finalization during reconciliation; inspect before retrying", reserved,
                )
            _verify_record_identity(verified, reserved, reserved_nonce, original_facts, requested_facts)
            if validate_record is not None:
                validate_record(verified)
            _verify_tool_roster_ready(config, verified, reserved)
            canonical_wt = _worktree_projection(verified)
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
                    locked = cr._owner_record(reserved, records, config.repo_name)
                except cr.CreationRequestFailure as exc:
                    if exc.status == "terminal":
                        raise cr.CreationRequestFailure(
                            "pending", "Original allocation changed before publication; inspect before retrying", reserved,
                        ) from exc
                    raise
                if locked.status in ("finalizing", "finalized", "archived"):
                    raise cr.CreationRequestFailure(
                        "pending", "Original allocation entered finalization before publication; inspect before retrying", reserved,
                    )
                _verify_record_identity(locked, reserved, reserved_nonce, original_facts, requested_facts)
                if creation_allocation.record_evidence(locked) != receipt["record_identity"]:
                    raise cr.CreationRequestFailure(
                        "pending", "Original allocation metadata changed before publication; inspect before retrying", reserved,
                    )
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    updated = connection.execute(
                        "UPDATE creations SET status='complete', worktree=? "
                        "WHERE key_digest=? AND status='pending' AND worktree=?",
                        (json.dumps(receipt, sort_keys=True), digest, saved_worktree),
                    ).rowcount
                    if updated != 1:
                        raise cr.CreationRequestFailure("conflict", "Creation intent changed during reconciliation", reserved)
                    connection.execute("DELETE FROM creation_leases WHERE key_digest=?", (digest,))
                    connection.execute("DELETE FROM creation_pairing_intents WHERE key_digest=?", (digest,))
            return {
                "worktree": canonical_wt,
                "creation": {
                    "version": cr.SCHEMA_VERSION,
                    "status": "complete",
                    "replayed": True,
                    "reconciled": True,
                },
            }
        finally:
            connection.close()
