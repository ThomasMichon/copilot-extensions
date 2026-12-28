"""Target-verified local machine-alias and cross-project locality helpers.

Separated from :mod:`closeout_reconcile` so both ``closeout_reconcile`` and
``prune`` share target-project registry checks and a bounded, explicitly
invalidatable locality cache without repeating committed-config Git probes
across ``cleanup_disposition`` and ``cross_machine_claim_count``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from . import config as cfg
from . import (
    execution_spaces,
    record_reporting,
    tracking,
    tracking_claims,
)

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_LOCALITY_CACHE_TTL_SECONDS = 5.0
_MAX_CACHE_ENTRIES = 512

_PROJECT_REGISTRY_CACHE: dict[tuple[Any, ...], tuple[float, Any, dict[str, Any]]] = {}
_TARGET_LOCALITY_CACHE: dict[tuple[Any, ...], tuple[float, bool]] = {}


def clear_locality_cache() -> None:
    """Explicitly invalidate all cached project-registry and target-locality entries."""
    _PROJECT_REGISTRY_CACHE.clear()
    _TARGET_LOCALITY_CACHE.clear()


def is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return bool(
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def safe_token(value: str | None) -> bool:
    return bool(value and value not in {".", ".."} and _SAFE_TOKEN_RE.fullmatch(value))


def local_record_path(project: str | None, worktree_id: str | None) -> Path | None:
    if not project or not worktree_id:
        return None
    if not cfg._PROJECT_NAME_RE.fullmatch(project) or not safe_token(worktree_id):
        return None
    try:
        tdir = cfg.project_dir(project) / "worktrees"
        candidate = tdir / f"{worktree_id}.yaml"
        if candidate.parent != tdir:
            return None
        return candidate
    except Exception:
        return None


def _project_registry_cached(
    record: tracking.WorktreeRecord,
    *,
    use_cache: bool = True,
) -> tuple[Any, dict[str, Any]] | None:
    now = time.monotonic()
    try:
        proj_dir = str(cfg.project_dir(record.repo)) if record.repo else ""
    except Exception:
        proj_dir = ""
    key = (
        record.repo or "",
        proj_dir,
        id(execution_spaces.project_record_config),
        id(execution_spaces.registry_for_config),
    )
    if use_cache:
        cached = _PROJECT_REGISTRY_CACHE.get(key)
        if cached is not None and (now - cached[0]) <= _LOCALITY_CACHE_TTL_SECONDS:
            return cached[1], cached[2]
    try:
        receiving = execution_spaces.project_record_config(record)
        entries = execution_spaces.registry_for_config(receiving)
    except Exception:
        return None
    if len(_PROJECT_REGISTRY_CACHE) >= _MAX_CACHE_ENTRIES:
        _PROJECT_REGISTRY_CACHE.clear()
    _PROJECT_REGISTRY_CACHE[key] = (now, receiving, entries)
    return receiving, entries


def is_proven_local_machine_alias(
    machine: str | None,
    record: tracking.WorktreeRecord,
    *,
    use_cache: bool = True,
) -> bool:
    """True iff ``machine`` is proven to name this local execution space for ``record``.

    Checks registered machine identities in ``record``'s project registry first
    so a physical hostname or ``record.machine`` matching a distinct registered
    execution space (e.g. a Windows host key observed from WSL) never bypasses
    registry boundaries. Unregistered foreign hostnames always return False.
    """
    if not machine:
        return False
    norm = machine.strip().casefold()
    if not norm:
        return False
    reg_info = _project_registry_cached(record, use_cache=use_cache)
    if reg_info is None:
        return False
    receiving, entries = reg_info
    if entries:
        try:
            from machine_transport import find_machine_entry

            matched = find_machine_entry(entries, machine, reject_ambiguous=True)
        except ValueError:
            return False
        except Exception:
            return False
        if matched is not None:
            try:
                return bool(
                    execution_spaces.require_owner_identity(
                        machine, receiving, canonical_ref=False,
                    )
                )
            except (execution_spaces.ExecutionSpaceError, ValueError):
                return False
    if record.execution_machine and norm == record.execution_machine.casefold():
        return True
    if record.machine and norm == record.machine.casefold():
        return True
    try:
        ctx = record_reporting.current_context(record.repo)
        if not getattr(ctx, "unavailable", False):
            local_names = {
                name.casefold()
                for name in (ctx.machine, ctx.execution_machine, ctx.hostname)
                if isinstance(name, str) and name.strip()
            }
            if norm in local_names:
                return True
    except Exception:
        pass
    return False


def target_worktree_is_proven_local(
    parsed: tracking_claims.ClaimRef,
    holding_record: tracking.WorktreeRecord,
    *,
    use_cache: bool = True,
) -> bool:
    """True iff ``parsed`` names an existing local target record whose machine alias
    resolves in the TARGET project's registry and shares execution locality with
    ``holding_record``.
    """
    if not parsed.is_qualified or not parsed.machine or not parsed.project:
        return False
    path = local_record_path(parsed.project, parsed.worktree_id)
    if path is None or not path.is_file() or is_reparse_or_symlink(path):
        return False
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return False
    now = time.monotonic()
    cache_key = (
        holding_record.repo or "",
        holding_record.execution_machine or holding_record.machine or "",
        parsed.project,
        parsed.worktree_id,
        parsed.machine.strip().casefold(),
        str(path),
        mtime_ns,
        id(execution_spaces.project_record_config),
        id(execution_spaces.registry_for_config),
        id(execution_spaces.require_owner_identity),
        id(record_reporting.current_context),
        id(record_reporting.require_current_subject),
    )
    if use_cache:
        cached = _TARGET_LOCALITY_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) <= _LOCALITY_CACHE_TTL_SECONDS:
            return cached[1]
    try:
        target = tracking.load_record(path, copy_result=False)
    except Exception:
        return False
    subject_ok = False
    reg_info = _project_registry_cached(target, use_cache=use_cache)
    if reg_info is not None:
        receiving, _entries = reg_info
        try:
            record_reporting.require_current_subject(target, receiving)
            subject_ok = True
        except (execution_spaces.ExecutionSpaceError, ValueError, OSError, RuntimeError):
            subject_ok = False
    result = bool(
        subject_ok
        and target.worktree_id == parsed.worktree_id
        and target.repo == parsed.project
        and is_proven_local_machine_alias(parsed.machine, target, use_cache=use_cache)
        and record_reporting.same_reporter(holding_record, target)
    )
    if len(_TARGET_LOCALITY_CACHE) >= _MAX_CACHE_ENTRIES:
        _TARGET_LOCALITY_CACHE.clear()
    _TARGET_LOCALITY_CACHE[cache_key] = (now, result)
    return result


def is_proven_local_self_session_claim(
    record: tracking.WorktreeRecord,
    claim: tracking_claims.ResourceClaim,
    *,
    is_reserved: Any = None,
) -> bool:
    """True iff ``claim`` is an unprotected, non-reserved local self-session claim on ``record``."""
    if claim.kind != "session" or claim.metadata_opaque or claim.has_producer:
        return False
    if callable(is_reserved) and is_reserved(record, claim):
        return False
    parsed = tracking.parse_claim_ref(claim.ref)
    if (
        parsed is None or not parsed.is_qualified or not parsed.machine or not parsed.session
        or parsed.project != record.repo or parsed.worktree_id != record.worktree_id
    ):
        return False
    if record.session_entry(parsed.session) is None:
        return False
    return is_proven_local_machine_alias(parsed.machine, record)


def paired_claim_clearable(record: tracking.WorktreeRecord, claim_ref: str) -> tuple[bool, str]:
    """Check whether ``claim_ref`` satisfies ``paired_claims.require_clearable``.

    Compares by target ``(project, worktree_id)`` as well as exact raw ref so
    legacy-hostname aliases for the paired sibling cannot bypass clearability.
    """
    from . import paired_claims

    pair_ref = paired_claims.paired_ref(record)
    if not pair_ref:
        return True, ""
    same_target = claim_ref == pair_ref
    if not same_target:
        p_claim = tracking.parse_claim_ref(claim_ref)
        p_pair = tracking.parse_claim_ref(pair_ref)
        if (
            p_claim is not None
            and p_pair is not None
            and p_claim.project == p_pair.project
            and p_claim.worktree_id == p_pair.worktree_id
        ):
            same_target = True
    if not same_target:
        return True, ""
    if not paired_claims.sibling_finalized(record):
        return (
            False,
            f"paired knowledge worktree {pair_ref} must be finalized before its "
            "worktree claim can be settled, released, removed, or transferred",
        )
    return True, ""


def load_all_local_records(project_hint: str | None) -> list[tracking.WorktreeRecord]:
    """Load non-duplicate tracking records across all registered local projects."""
    from . import installer as inst

    seen: set[str] = set()
    records: list[tracking.WorktreeRecord] = []
    project_names: list[str] = []
    if project_hint:
        project_names.append(project_hint)
    try:
        reg = inst.read_projects_registry()
        for name in sorted((reg.get("projects") or {}).keys()):
            if isinstance(name, str) and cfg._PROJECT_NAME_RE.fullmatch(name) and name not in project_names:
                project_names.append(name)
    except Exception:
        pass
    for proj in project_names:
        try:
            tdir = cfg.project_dir(proj) / "worktrees"
        except Exception:
            continue
        if not tdir.is_dir():
            continue
        key = str(tdir.resolve())
        if key in seen:
            continue
        seen.add(key)
        try:
            records.extend(tracking.list_records(tdir))
        except Exception:
            continue
    return records


def write_backup_and_audit(
    yaml_path: Path,
    original_bytes: bytes,
    *,
    schema: str,
    action: str,
    detail: str,
    worktree_id: str,
) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256(original_bytes).hexdigest()[:12]
    audit_dir = yaml_path.parent / worktree_id / "closeout-reconcile-audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    backup_path = audit_dir / f"{stamp}-{digest}.yaml.bak"
    tracking._atomic_write(backup_path, original_bytes)
    entry = {
        "schema": schema,
        "at": now.isoformat(),
        "worktree_id": worktree_id,
        "action": action,
        "detail": detail,
        "backup": str(backup_path),
        "original_sha256": hashlib.sha256(original_bytes).hexdigest(),
    }
    audit_log = audit_dir / "audit.jsonl"
    fd = os.open(audit_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return {"backup": str(backup_path), "audit_log": str(audit_log)}


_MAX_LIVE_SCAN_SESSIONS = 1024


def _norm_checkout_path(raw: str) -> str:
    from . import sessions

    return os.path.normcase(sessions._normalize_path(raw)).replace("\\", "/").rstrip("/")


def scan_live_session_bindings(
    session_state_dir: Path,
) -> tuple[bool, set[str], set[str]]:
    """Bounded single-pass scan of active ``inuse.*.lock`` sessions in ``session_state_dir``.

    Returns ``(complete, live_normalized_cwds, live_worktree_ids)``. Only reads
    metadata for directories that actually carry an ``inuse.*.lock`` file, and
    returns ``complete=False`` if the root is unreadable/unsafe or exceeds the
    bounded session cap so callers fail closed.
    """
    import yaml

    from . import session_liveness

    if not session_state_dir.is_dir() or is_reparse_or_symlink(session_state_dir):
        return False, set(), set()
    live_cwds: set[str] = set()
    live_wt_ids: set[str] = set()
    count = 0
    try:
        with os.scandir(session_state_dir) as root_it:
            for entry in root_it:
                count += 1
                if count > _MAX_LIVE_SCAN_SESSIONS:
                    return False, live_cwds, live_wt_ids
                sid = entry.name
                if not safe_token(sid):
                    continue
                sdir = Path(entry.path)
                if is_reparse_or_symlink(sdir):
                    return False, live_cwds, live_wt_ids
                if not sdir.is_dir():
                    continue
                try:
                    has_lock = any(
                        child.name.startswith("inuse.") and child.name.endswith(".lock")
                        for child in os.scandir(sdir)
                    )
                except OSError:
                    return False, live_cwds, live_wt_ids
                if not has_lock:
                    continue
                try:
                    lv = session_liveness.session_liveness(sid)
                except Exception:
                    return False, live_cwds, live_wt_ids
                lv_str = str(lv if isinstance(lv, str) else getattr(lv, "state", "") or "").strip().lower()
                if lv_str == "dead":
                    continue
                identified = False
                ws = sdir / "workspace.yaml"
                if ws.exists() or ws.is_symlink():
                    if is_reparse_or_symlink(ws):
                        return False, live_cwds, live_wt_ids
                    try:
                        data = yaml.safe_load(ws.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        return False, live_cwds, live_wt_ids
                    if isinstance(data, dict) and isinstance(data.get("cwd"), str) and data["cwd"].strip():
                        live_cwds.add(_norm_checkout_path(data["cwd"].strip()))
                        identified = True
                bind = sdir / "worktree-binding.json"
                if bind.exists() or bind.is_symlink():
                    if is_reparse_or_symlink(bind):
                        return False, live_cwds, live_wt_ids
                    try:
                        bdata = json.loads(bind.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        return False, live_cwds, live_wt_ids
                    if isinstance(bdata, dict):
                        wt_id = bdata.get("worktreeId")
                        if isinstance(wt_id, str) and wt_id.strip():
                            live_wt_ids.add(wt_id.strip())
                            identified = True
                        wt_dir = bdata.get("worktreeDir")
                        if isinstance(wt_dir, str) and wt_dir.strip():
                            live_cwds.add(_norm_checkout_path(wt_dir.strip()))
                            identified = True
                if not identified:
                    return False, live_cwds, live_wt_ids
    except OSError:
        return False, live_cwds, live_wt_ids
    return True, live_cwds, live_wt_ids


def has_unregistered_live_session(
    record: tracking.WorktreeRecord,
    *,
    session_state_dir: Path,
    scan_cache: dict[Path, tuple[bool, set[str], set[str]]] | None = None,
) -> tuple[bool, str]:
    """True iff an unregistered live session may be running in ``record``."""
    cached = scan_cache.get(session_state_dir) if scan_cache is not None else None
    if cached is None:
        cached = scan_live_session_bindings(session_state_dir)
        if scan_cache is not None:
            scan_cache[session_state_dir] = cached
    complete, live_cwds, live_wt_ids = cached
    if not complete:
        return True, "cannot verify absence of unregistered live sessions"
    if record.worktree_id in live_wt_ids:
        return True, f"unregistered live session bound to worktree {record.worktree_id}"
    if record.worktree_path:
        norm_wt = _norm_checkout_path(record.worktree_path)
        for cwd in live_cwds:
            if cwd == norm_wt or cwd.startswith(norm_wt + "/"):
                return True, f"unregistered live session active in checkout {record.worktree_path}"
    return False, ""


def checkout_strictly_clean(cwd: str) -> tuple[bool, str]:
    """Verify checkout cleanliness overriding ``status.showUntrackedFiles`` and submodule ignores."""
    from . import git_ops, git_repository_environment

    try:
        with git_repository_environment.repository_identity_scope():
            top = git_ops.git("rev-parse", "--show-toplevel", cwd=cwd, check=False)
            if top.returncode != 0 or not (top.stdout or "").strip():
                return False, "cannot verify child checkout git root"
            if _norm_checkout_path(top.stdout.strip()) != _norm_checkout_path(cwd):
                return False, "child checkout is not its own git worktree root"
            res = git_ops.git(
                "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none",
                cwd=cwd, check=False,
            )
    except Exception as exc:
        return False, f"cannot verify child checkout cleanliness: {exc}"
    if res.returncode != 0:
        return False, "cannot verify child checkout cleanliness"
    if (res.stdout or "").strip():
        return False, "child checkout has uncommitted/untracked changes"
    return True, ""
