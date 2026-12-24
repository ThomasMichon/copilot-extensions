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


def read_hold(ledger: Path) -> dict[str, Any] | None:
    """Return ``{"reason", "set_at"}`` when held, ``None`` when absent.

    Any unreadable or malformed hold file fails closed by raising
    :class:`checkout_hydration.HydrationRefused` with code ``hold-unreadable``.
    """
    path = hold_path(ledger)
    try:
        raw = auto._shared(lambda: path.read_text(encoding="utf-8"))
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


def set_hold(worktree_id: str, reason: str, config: Any) -> dict[str, Any]:
    """Persist a per-worktree dehydration hold under the dehydration mutation locks."""
    cleaned = _normalize_reason(reason)
    ledger = hydration._ledger(worktree_id, config)
    _anchor, root = hydration._repo(config)
    with hydration._locked(ledger, root):
        hydration._load_admitted(ledger, config)
        now = hydration._now()
        payload: dict[str, Any] = {"version": 1, "reason": cleaned, "set_at": now}
        try:
            auto._write_json(hold_path(ledger), payload)
        except OSError as exc:
            raise hydration.HydrationRefused("hold-unwritable", f"cannot save dehydration hold: {exc}") from exc
        auto.withdraw_candidate(ledger)
    return {
        "schema": hydration.SCHEMA, "worktree_id": worktree_id,
        "held": True, "hold": {"reason": cleaned, "set_at": now}, "complete": True,
    }


def clear_hold(worktree_id: str, config: Any) -> dict[str, Any]:
    """Remove a per-worktree dehydration hold under the dehydration mutation locks."""
    ledger = hydration._ledger(worktree_id, config)
    _anchor, root = hydration._repo(config)
    with hydration._locked(ledger, root):
        hydration._load_admitted(ledger, config)
        path = hold_path(ledger)
        existed = path.exists()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise hydration.HydrationRefused("hold-unwritable", f"cannot clear dehydration hold: {exc}") from exc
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
                if raw_mode in _VALID_MODES:
                    mode = str(raw_mode)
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


def set_policy_mode(mode: str, config: Any) -> dict[str, Any]:
    """Persist ``checkout_dehydration.mode`` in the project's machine-local ``config.yaml``."""
    import yaml

    from . import tracking

    if mode not in _VALID_MODES:
        raise hydration.HydrationRefused(
            "invalid-mode", f"dehydration mode must be 'manual' or 'automatic', got {mode!r}",
        )
    path = _policy_config_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tracking._RecordLock(path):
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
        section["mode"] = mode
        data[auto.POLICY_KEY] = section
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        try:
            tracking._atomic_write(path, rendered)
        except OSError as exc:
            raise hydration.HydrationRefused("config-unwritable", f"cannot write {path}: {exc}") from exc
    return {
        "schema": hydration.SCHEMA, "key": f"{auto.POLICY_KEY}.mode",
        "mode": mode, "default": auto.MODE_MANUAL, "configured": True,
        "config_path": str(path), "complete": True,
    }


# -- prior-state capture & read-only list projection ----------------------


def snapshot_prior_state(record: Any, anchor: Path, branch: str, config: Any) -> dict[str, Any]:
    """Capture clean pre-dehydration classification from local refs (no fetch)."""
    prior: dict[str, Any] = {"status": record.status, "hydration": catalog.STATE_HYDRATED}
    default_repo = getattr(config, "default_repo", None)
    default_branch = getattr(default_repo, "default_branch", None)
    remote = getattr(default_repo, "remote", None)
    bases: list[str] = []
    if isinstance(remote, str) and remote and isinstance(default_branch, str) and default_branch:
        bases.append(f"refs/remotes/{remote}/{default_branch}")
    if isinstance(default_branch, str) and default_branch:
        bases.append(f"refs/heads/{default_branch}")
    for base in bases:
        probe = hydration._git(
            anchor, "rev-list", "--left-right", "--count", f"{base}...refs/heads/{branch}", check=False,
        )
        if probe.returncode != 0:
            continue
        parts = probe.stdout.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            behind, ahead = int(parts[0]), int(parts[1])
            if record.status in ("finalized", "complete", "completed") and ahead == 0:
                git_state = "completed"
            elif ahead > 0:
                git_state = "wip"
            else:
                git_state = "unused"
            prior["git_state"] = git_state
            prior["ahead"] = ahead
            prior["behind"] = behind
            return prior
    if record.status in ("finalized", "complete", "completed"):
        prior["git_state"] = "completed"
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
    if getattr(record, "status", None) in ("finalized", "complete", "completed"):
        return "completed"
    prior = entry.get("prior_state") if isinstance(entry, dict) else None
    if isinstance(prior, dict):
        recorded = prior.get("git_state")
        if isinstance(recorded, str) and recorded in _VALID_BASE_STATES:
            return recorded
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
            hold = read_hold(ledger)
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
