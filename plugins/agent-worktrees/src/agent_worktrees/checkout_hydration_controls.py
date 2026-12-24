"""Per-worktree holds, auto/manual policy controls and list projection (Phase 5).

Extends :mod:`checkout_hydration` with:

* A persisted per-worktree hold (``dehydration-hold.json`` in the external
  per-worktree state directory) protected by the same lifecycle/admission locks
  as dehydration. Manual and automatic dehydration both refuse a held worktree;
  an unreadable hold file fails closed.
* Read/write control for machine-local ``checkout_dehydration.mode``
  (``manual`` or ``automatic``), preserving unrelated ``config.yaml`` entries.
* Pure, read-only hydration projection for ``list --json`` so Worktree Manager
  can render ``(D)``, interrupted stages and hold reasons without hydrating.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import checkout_hydration as hydration
from . import checkout_hydration_auto as auto
from . import checkout_hydration_catalog as catalog
from . import config as cfg

HOLD_FILE = "dehydration-hold.json"
MAX_REASON_LENGTH = 500
_VALID_MODES = frozenset({auto.MODE_MANUAL, auto.MODE_AUTOMATIC})
_VALID_BASE_STATES = frozenset({"completed", "wip", "unused"})


def hold_path(ledger: Path) -> Path:
    """External hold-file path beside the worktree's launch/entry state."""
    return auto._state_dir(ledger) / HOLD_FILE


def read_hold(ledger: Path, *, retry: bool = True) -> dict[str, Any] | None:
    """Return ``{"reason", "set_at"}`` when held, ``None`` when absent.

    Any unreadable or malformed hold file fails closed by raising
    :class:`checkout_hydration.HydrationRefused` with code ``hold-unreadable``.
    Pass ``retry=False`` on passive projection paths to avoid Windows sharing
    retry delays.
    """
    path = hold_path(ledger)
    try:
        if retry:
            raw = auto._shared(lambda: path.read_text(encoding="utf-8"))
        else:
            raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise hydration.HydrationRefused("hold-unreadable", f"cannot read dehydration hold: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise hydration.HydrationRefused("hold-unreadable", f"dehydration hold is malformed: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise hydration.HydrationRefused("hold-unreadable", "dehydration hold has unsupported schema or version")
    reason = data.get("reason")
    set_at = data.get("set_at")
    if not isinstance(reason, str) or not reason.strip():
        raise hydration.HydrationRefused("hold-unreadable", "dehydration hold lacks a non-empty reason")
    if set_at is not None and not isinstance(set_at, str):
        raise hydration.HydrationRefused("hold-unreadable", "dehydration hold timestamp is malformed")
    result: dict[str, Any] = {"reason": reason.strip()}
    if set_at:
        result["set_at"] = set_at
    return result


def require_not_held(ledger: Path) -> None:
    """Refuse dehydration when a persisted hold exists or cannot be read."""
    hold = read_hold(ledger)
    if hold is not None:
        raise hydration.HydrationRefused(
            "dehydration-hold", f"dehydration hold active: {hold['reason']}", hold=hold,
        )


def _normalize_reason(reason: object) -> str:
    if not isinstance(reason, str):
        raise hydration.HydrationRefused("invalid-reason", "dehydration hold requires a non-empty reason")
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise hydration.HydrationRefused("invalid-reason", "dehydration hold requires a non-empty reason")
    if len(cleaned) > MAX_REASON_LENGTH:
        raise hydration.HydrationRefused(
            "invalid-reason", f"dehydration hold reason exceeds {MAX_REASON_LENGTH} characters",
        )
    return cleaned


def _notify_change(worktree_path: str | None) -> None:
    from .worktree_notifications import notify_worktree_changed

    if worktree_path:
        notify_worktree_changed(worktree_path)


def set_hold(worktree_id: str, reason: str, config: Any, *, dry_run: bool = False) -> dict[str, Any]:
    """Persist a per-worktree dehydration hold under the dehydration mutation locks."""
    cleaned = _normalize_reason(reason)
    ledger = hydration._ledger(worktree_id, config)
    _anchor, root = hydration._repo(config)
    if dry_run:
        hydration._load_admitted(ledger, config)
        return {
            "schema": hydration.SCHEMA, "worktree_id": worktree_id,
            "dry_run": True, "would_hold": True, "hold": {"reason": cleaned}, "complete": True,
        }
    worktree_path: str | None = None
    with hydration._locked(ledger, root):
        record = hydration._load_admitted(ledger, config)
        worktree_path = getattr(record, "worktree_path", None)
        now = hydration._now()
        payload: dict[str, Any] = {"version": 1, "reason": cleaned, "set_at": now}
        try:
            auto._write_json(hold_path(ledger), payload)
        except OSError as exc:
            raise hydration.HydrationRefused("hold-unwritable", f"cannot save dehydration hold: {exc}") from exc
        auto.withdraw_candidate(ledger)
    _notify_change(worktree_path)
    return {
        "schema": hydration.SCHEMA, "worktree_id": worktree_id,
        "held": True, "hold": {"reason": cleaned, "set_at": now}, "complete": True,
    }


def clear_hold(worktree_id: str, config: Any, *, dry_run: bool = False) -> dict[str, Any]:
    """Remove a per-worktree dehydration hold under the dehydration mutation locks."""
    ledger = hydration._ledger(worktree_id, config)
    _anchor, root = hydration._repo(config)
    if dry_run:
        hydration._load_admitted(ledger, config)
        existed = hold_path(ledger).exists()
        return {
            "schema": hydration.SCHEMA, "worktree_id": worktree_id,
            "dry_run": True, "would_clear": existed, "held": existed, "complete": True,
        }
    worktree_path: str | None = None
    with hydration._locked(ledger, root):
        record = hydration._load_admitted(ledger, config)
        worktree_path = getattr(record, "worktree_path", None)
        path = hold_path(ledger)
        existed = path.exists()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise hydration.HydrationRefused("hold-unwritable", f"cannot clear dehydration hold: {exc}") from exc
    _notify_change(worktree_path)
    return {
        "schema": hydration.SCHEMA, "worktree_id": worktree_id,
        "held": False, "cleared": existed, "complete": True,
    }


# -- auto/manual policy ---------------------------------------------------


def _policy_config_path(config: Any) -> Path:
    return cfg.project_dir(getattr(config, "repo_name", None)) / "config.yaml"


def policy_status(config: Any) -> dict[str, Any]:
    """Read-only snapshot of machine-local ``checkout_dehydration.mode``."""
    import yaml

    path = _policy_config_path(config)
    configured = False
    malformed = False
    mode = auto.MODE_MANUAL
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = ""
    except (OSError, UnicodeDecodeError):
        malformed = True
        raw = ""
    if raw.strip():
        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError:
            malformed = True
            data = None
        if data is None and not malformed:
            data = {}
        if isinstance(data, dict):
            section = data.get(auto.POLICY_KEY)
            if isinstance(section, dict) and "mode" in section:
                raw_mode = section.get("mode")
                if isinstance(raw_mode, str) and raw_mode in _VALID_MODES:
                    mode = raw_mode
                    configured = True
                else:
                    malformed = True
            elif section is not None:
                malformed = True
        elif not malformed:
            malformed = True
    result: dict[str, Any] = {
        "schema": hydration.SCHEMA, "key": f"{auto.POLICY_KEY}.mode",
        "mode": mode, "default": auto.MODE_MANUAL, "configured": configured,
        "config_path": str(path), "complete": True,
    }
    if malformed:
        result["malformed"] = True
    return result


def _load_policy_mapping(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    import yaml

    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise hydration.HydrationRefused(
                "config-unreadable", f"cannot read project config {path}: {exc}",
            ) from exc
        if loaded is None:
            data = {}
        elif isinstance(loaded, dict):
            data = dict(loaded)
        else:
            raise hydration.HydrationRefused(
                "config-unreadable", f"project config {path} is not a YAML mapping",
            )
    existing_section = data.get(auto.POLICY_KEY)
    if existing_section is None:
        section: dict[str, Any] = {}
    elif isinstance(existing_section, dict):
        section = dict(existing_section)
    else:
        raise hydration.HydrationRefused(
            "config-unreadable", f"{auto.POLICY_KEY} in {path} is not a YAML mapping",
        )
    return data, section


def set_policy_mode(mode: str, config: Any, *, dry_run: bool = False) -> dict[str, Any]:
    """Persist ``checkout_dehydration.mode`` in the project's machine-local ``config.yaml``."""
    import yaml

    from . import tracking

    if not isinstance(mode, str) or mode not in _VALID_MODES:
        raise hydration.HydrationRefused(
            "invalid-mode", f"dehydration mode must be 'manual' or 'automatic', got {mode!r}",
        )
    path = _policy_config_path(config)
    if dry_run:
        _data, section = _load_policy_mapping(path)
        raw_current = section.get("mode")
        current_mode = raw_current if isinstance(raw_current, str) and raw_current in _VALID_MODES else auto.MODE_MANUAL
        configured = isinstance(raw_current, str) and raw_current in _VALID_MODES
        return {
            "schema": hydration.SCHEMA, "key": f"{auto.POLICY_KEY}.mode",
            "mode": mode, "current_mode": current_mode, "default": auto.MODE_MANUAL,
            "dry_run": True, "would_change": (not configured) or (current_mode != mode),
            "config_path": str(path), "complete": True,
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tracking._RecordLock(path, require_sidecar=True):
            data, section = _load_policy_mapping(path)
            section["mode"] = mode
            data[auto.POLICY_KEY] = section
            rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            try:
                tracking._atomic_write(path, rendered)
            except OSError as exc:
                raise hydration.HydrationRefused("config-unwritable", f"cannot write {path}: {exc}") from exc
    except TimeoutError as exc:
        raise hydration.HydrationRefused(
            "busy", f"project config {path} is locked by another process: {exc}",
        ) from exc
    return {
        "schema": hydration.SCHEMA, "key": f"{auto.POLICY_KEY}.mode",
        "mode": mode, "default": auto.MODE_MANUAL, "configured": True,
        "config_path": str(path), "complete": True,
    }


# -- prior-state capture & read-only list projection ----------------------


def snapshot_prior_state(record: Any, anchor: Path, branch: str, config: Any) -> dict[str, Any]:
    """Capture local-only, stamp-aware pre-dehydration classification (no fetch)."""
    from . import git_ops, worktree_git_facts

    prior: dict[str, Any] = {"status": record.status, "hydration": catalog.STATE_HYDRATED}
    default_repo = getattr(config, "default_repo", None)
    default_branch = getattr(default_repo, "default_branch", None)
    remote = getattr(default_repo, "remote", None)
    checkout = Path(record.worktree_path) if getattr(record, "worktree_path", None) else None
    info: git_ops.WorktreeStateInfo | None = None
    if default_repo is not None and isinstance(default_branch, str) and default_branch:
        remote_ref = f"refs/remotes/{remote}/{default_branch}" if isinstance(remote, str) and remote else None
        has_remote_ref = (
            remote_ref is not None
            and hydration._git(anchor, "rev-parse", "--verify", "--quiet", remote_ref, check=False).returncode == 0
        )
        if has_remote_ref:
            info = worktree_git_facts.compute(
                record, repo=default_repo, fetch=False, active_paths=None,
            )
        elif checkout is not None and checkout.is_dir():
            local_ref = f"refs/heads/{default_branch}"
            if hydration._git(anchor, "rev-parse", "--verify", "--quiet", local_ref, check=False).returncode == 0:
                def _local_git(*args: str, timeout_cap: float | None = None) -> Any:
                    limit = min(60.0, float(timeout_cap)) if timeout_cap is not None else 60.0
                    return hydration._git(checkout, *args, check=False, timeout=limit)

                raw_info = git_ops._classify_branch(
                    _local_git,
                    checkout, branch, local_ref, 0,
                    {
                        "current_branch": branch, "branch_drift": False,
                        "fetch_requested": False, "fetch_failed": False,
                    },
                )
                info = worktree_git_facts.apply_tracking_override(record, raw_info)
    if info is not None and info.state.value in _VALID_BASE_STATES:
        prior["git_state"] = info.state.value
        prior["ahead"] = info.ahead
        prior["behind"] = info.behind
    return prior


def _record_ledger_path(record: Any) -> Path | None:
    loaded = getattr(record, "yaml_path", None)
    if isinstance(loaded, Path):
        return loaded
    worktree_id = getattr(record, "worktree_id", None)
    repo = getattr(record, "repo", None)
    if isinstance(worktree_id, str) and worktree_id:
        return cfg.tracking_dir(repo if isinstance(repo, str) and repo else None) / f"{worktree_id}.yaml"
    return None


def _derive_base_state(record: Any, entry: dict[str, Any] | None, *, turn_count: int) -> str | None:
    # Prefer the stamp-aware pre-dehydration classification so finalized checkouts
    # with newer unlanded commits stay WIP rather than being masked as completed.
    prior = entry.get("prior_state") if isinstance(entry, dict) else None
    if isinstance(prior, dict):
        recorded = prior.get("git_state")
        if isinstance(recorded, str) and recorded in _VALID_BASE_STATES:
            return recorded
    if getattr(record, "status", None) in ("finalized", "complete", "completed"):
        return "completed"
    prs = getattr(record, "prs", None) or ()
    if any(getattr(pr, "state", None) == "merged" for pr in prs):
        return "completed"
    if turn_count > 0:
        return "unused"
    return None


def project_hydration(record: Any, *, turn_count: int = 0) -> dict[str, Any] | None:
    """Read-only hydration sub-state for ``list --json``; never hydrates or spawns Git."""
    entry: dict[str, Any] | None = None
    catalog_error: str | None = None
    entry_file = catalog.record_entry_path(record)
    if entry_file is not None:
        try:
            entry = catalog.read_entry(entry_file)
        except catalog.CatalogError as exc:
            catalog_error = str(exc)

    hold: dict[str, Any] | None = None
    hold_error: str | None = None
    ledger = _record_ledger_path(record)
    if ledger is not None:
        try:
            hold = read_hold(ledger, retry=False)
        except hydration.HydrationRefused as exc:
            hold_error = str(exc)

    if entry is None and catalog_error is None and hold is None and hold_error is None:
        return None

    result: dict[str, Any] = {}
    if catalog_error is not None:
        result["state"] = "hold"
        result["catalog_error"] = catalog_error
    elif entry is not None:
        recovery_hold = entry.get("recovery_hold")
        stage = str(entry["stage"])
        result["state"] = "hold" if recovery_hold else stage
        result["stage"] = stage
        if recovery_hold:
            result["recovery_hold"] = recovery_hold
        dehydrated_at = entry.get("dehydrated_at")
        if isinstance(dehydrated_at, str) and dehydrated_at:
            result["dehydrated_at"] = dehydrated_at
    else:
        result["state"] = catalog.STATE_HYDRATED

    if entry is not None or catalog_error is not None:
        base_state = _derive_base_state(record, entry, turn_count=turn_count)
        if base_state is not None:
            result["base_state"] = base_state
        prior = entry.get("prior_state") if isinstance(entry, dict) else None
        if isinstance(prior, dict):
            for key in ("ahead", "behind"):
                value = prior.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    result[key] = value

    if hold is not None:
        result["hold"] = hold
    if hold_error is not None:
        result["hold_error"] = hold_error
    return result
