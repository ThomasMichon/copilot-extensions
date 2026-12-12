"""Structured per-worktree startup policy and crash-recovery candidate sidecar.

Stores explicit opt-in startup policy (``manual`` | ``reopen-tab`` |
``auto-embody``), evidence-only crash-recovery candidate flags, auth readiness
deferral state (``pending_auth``), and per-epoch reconciliation bookkeeping at
``<tracking_dir>/<worktree_id>.startup`` (outside the ``*.yaml`` tracking-record
namespace) so legacy tracking YAMLs remain byte-identical, tracking scanners
ignore sidecars, and list materialization can read every worktree's startup
state in O(1) via :func:`startup_batch_scope`.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from . import config_cache, tracking, worktree_notifications

StartupPolicy = Literal["manual", "reopen-tab", "auto-embody"]
VALID_STARTUP_POLICIES: tuple[StartupPolicy, ...] = (
    "manual",
    "reopen-tab",
    "auto-embody",
)
DEFAULT_STARTUP_POLICY: StartupPolicy = "manual"
MAX_STARTUP_TEXT = 256
_SAFE_WORKTREE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TERMINAL_MANAGED_STATUSES = frozenset({"complete", "completed", "finalized"})


def _resolve_dir(path: Path) -> Path:
    return path.resolve()


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _clean_text(value: str, *, field_name: str) -> str:
    cleaned = _CONTROL_CHARS.sub("", value).replace("\r\n", " ").replace("\n", " ").strip()
    if len(cleaned) > MAX_STARTUP_TEXT:
        raise ValueError(f"{field_name} exceeds {MAX_STARTUP_TEXT} characters")
    return cleaned


def validate_startup_policy(value: str) -> StartupPolicy:
    """Validate and normalize an explicit startup policy string."""
    cleaned = value.strip().lower()
    if cleaned not in VALID_STARTUP_POLICIES:
        raise ValueError(
            f"invalid startup_policy {value!r}; expected one of: {', '.join(VALID_STARTUP_POLICIES)}"
        )
    return cast(StartupPolicy, cleaned)


@dataclass(frozen=True)
class WorktreeStartupState:
    """Persisted startup policy and recovery-candidate evidence for one worktree."""

    startup_policy: StartupPolicy = DEFAULT_STARTUP_POLICY
    recovery_candidate: bool = False
    recovery_reason: str = ""
    recovery_observed_at: str = ""
    recovery_epoch: str = ""
    pending_auth: bool = False
    pending_auth_reason: str = ""
    last_reconciled_epoch: str = ""
    last_reconciled_at: str = ""
    updated_at: str = ""

    @property
    def is_default(self) -> bool:
        return (
            self.startup_policy == DEFAULT_STARTUP_POLICY
            and not self.recovery_candidate
            and not self.pending_auth
            and not self.last_reconciled_epoch
        )

    def to_storage_dict(self) -> dict[str, Any]:
        """Compact storage payload omitting empty/default fields."""
        out: dict[str, Any] = {}
        if self.startup_policy != DEFAULT_STARTUP_POLICY:
            out["startup_policy"] = self.startup_policy
        if self.recovery_candidate:
            out["recovery_candidate"] = True
            if self.recovery_reason:
                out["recovery_reason"] = self.recovery_reason
            if self.recovery_observed_at:
                out["recovery_observed_at"] = self.recovery_observed_at
            if self.recovery_epoch:
                out["recovery_epoch"] = self.recovery_epoch
        if self.pending_auth:
            out["pending_auth"] = True
            if self.pending_auth_reason:
                out["pending_auth_reason"] = self.pending_auth_reason
        if self.last_reconciled_epoch:
            out["last_reconciled_epoch"] = self.last_reconciled_epoch
            if self.last_reconciled_at:
                out["last_reconciled_at"] = self.last_reconciled_at
        if self.updated_at and out:
            out["updated_at"] = self.updated_at
        return out

    def to_public_dict(self) -> dict[str, Any]:
        """Structured API/CLI view with explicit defaults."""
        out: dict[str, Any] = {
            "startup_policy": self.startup_policy,
            "recovery_candidate": self.recovery_candidate,
            "pending_auth": self.pending_auth,
        }
        if self.recovery_reason:
            out["recovery_reason"] = self.recovery_reason
        if self.recovery_observed_at:
            out["recovery_observed_at"] = self.recovery_observed_at
        if self.recovery_epoch:
            out["recovery_epoch"] = self.recovery_epoch
        if self.pending_auth_reason:
            out["pending_auth_reason"] = self.pending_auth_reason
        if self.last_reconciled_epoch:
            out["last_reconciled_epoch"] = self.last_reconciled_epoch
        if self.last_reconciled_at:
            out["last_reconciled_at"] = self.last_reconciled_at
        if self.updated_at:
            out["updated_at"] = self.updated_at
        return out


def startup_path(tracking_dir: Path, worktree_id: str) -> Path:
    """Return the confined sidecar path for *worktree_id* under *tracking_dir*."""
    wid = worktree_id.strip()
    if (wid != tracking.ANCHOR_ID and not _SAFE_WORKTREE_ID.fullmatch(wid)) or wid in (".", ".."):
        raise ValueError(f"invalid worktree_id for startup sidecar: {worktree_id!r}")
    root = config_cache.memoize_in_scope(_resolve_dir, tracking_dir)
    raw = root / f"{wid}.startup"
    if os.path.islink(raw):
        raise ValueError(f"startup sidecar cannot be a symlink: {worktree_id!r}")
    if not os.path.lexists(raw):
        return raw
    candidate = raw.resolve()
    if candidate.parent != root:
        raise ValueError(f"startup sidecar path escaped tracking dir: {worktree_id!r}")
    return candidate


def _coerce_bounded_str(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return _CONTROL_CHARS.sub("", raw).replace("\r\n", " ").replace("\n", " ").strip()[:MAX_STARTUP_TEXT]


def parse_startup_state(raw: Any) -> WorktreeStartupState:
    """Parse a decoded YAML mapping into a safe :class:`WorktreeStartupState`."""
    if not isinstance(raw, dict):
        return WorktreeStartupState()
    raw_policy = raw.get("startup_policy")
    policy: StartupPolicy = DEFAULT_STARTUP_POLICY
    if isinstance(raw_policy, str):
        normalized = raw_policy.strip().lower()
        if normalized in VALID_STARTUP_POLICIES:
            policy = cast(StartupPolicy, normalized)
    recovery_candidate = raw.get("recovery_candidate") is True
    pending_auth = raw.get("pending_auth") is True
    last_epoch = _coerce_bounded_str(raw.get("last_reconciled_epoch"))
    return WorktreeStartupState(
        startup_policy=policy,
        recovery_candidate=recovery_candidate,
        recovery_reason=_coerce_bounded_str(raw.get("recovery_reason")) if recovery_candidate else "",
        recovery_observed_at=_coerce_bounded_str(raw.get("recovery_observed_at")) if recovery_candidate else "",
        recovery_epoch=_coerce_bounded_str(raw.get("recovery_epoch")) if recovery_candidate else "",
        pending_auth=pending_auth,
        pending_auth_reason=_coerce_bounded_str(raw.get("pending_auth_reason")) if pending_auth else "",
        last_reconciled_epoch=last_epoch,
        last_reconciled_at=_coerce_bounded_str(raw.get("last_reconciled_at")) if last_epoch else "",
        updated_at=_coerce_bounded_str(raw.get("updated_at")),
    )


_STARTUP_DIR_SCOPE: contextvars.ContextVar[
    dict[str, frozenset[str] | None] | None
] = contextvars.ContextVar("worktrees_startup_dir_scope", default=None)


@contextlib.contextmanager
def startup_batch_scope() -> Iterator[None]:
    """Scan each tracking dir's ``*.startup`` filenames once per materialization batch."""
    if _STARTUP_DIR_SCOPE.get() is not None:
        yield
        return
    token = _STARTUP_DIR_SCOPE.set({})
    try:
        yield
    finally:
        _STARTUP_DIR_SCOPE.reset(token)


def _dir_startup_names(tracking_dir: Path) -> frozenset[str] | None:
    scope = _STARTUP_DIR_SCOPE.get()
    if scope is None:
        return None
    key = os.path.normcase(str(tracking_dir))
    if key in scope:
        return scope[key]
    try:
        root = config_cache.memoize_in_scope(_resolve_dir, tracking_dir)
        with os.scandir(root) as entries:
            names: frozenset[str] | None = frozenset(
                folded for entry in entries
                if (folded := entry.name.casefold()).endswith(".startup")
            )
    except OSError:
        names = None
    scope[key] = names
    return names


def _update_dir_startup_cache(tracking_dir: Path, worktree_id: str, *, present: bool) -> None:
    scope = _STARTUP_DIR_SCOPE.get()
    if scope is None:
        return
    key = os.path.normcase(str(tracking_dir))
    names = scope.get(key)
    if names is None:
        return
    entry = f"{worktree_id.strip()}.startup".casefold()
    scope[key] = (names | {entry}) if present else (names - {entry})


def load_startup_state(
    tracking_dir: Path,
    worktree_id: str,
    *,
    use_batch_cache: bool = True,
) -> WorktreeStartupState:
    """Read one worktree's startup sidecar in O(1), degrading to defaults when absent/invalid."""
    if use_batch_cache:
        names = _dir_startup_names(tracking_dir)
        if names is not None and f"{worktree_id.strip()}.startup".casefold() not in names:
            return WorktreeStartupState()
    try:
        path = startup_path(tracking_dir, worktree_id)
    except ValueError:
        return WorktreeStartupState()
    if not path.is_file():
        return WorktreeStartupState()
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return WorktreeStartupState()
    return parse_startup_state(loaded)


def load_startup_state_for_record(record: tracking.WorktreeRecord) -> WorktreeStartupState:
    """Load the startup sidecar sitting beside *record*'s tracking YAML."""
    loaded_from = getattr(record, "_loaded_from", None)
    if isinstance(loaded_from, Path):
        return load_startup_state(loaded_from.parent, record.worktree_id)
    yaml_path = getattr(record, "yaml_path", None)
    if isinstance(yaml_path, Path):
        return load_startup_state(yaml_path.parent, record.worktree_id)
    return WorktreeStartupState()


def attach_startup_state(target: dict[str, Any], record: tracking.WorktreeRecord) -> None:
    """Attach non-default startup policy / recovery fields to a serialized row."""
    state = load_startup_state_for_record(record)
    if state.startup_policy != DEFAULT_STARTUP_POLICY:
        target["startup_policy"] = state.startup_policy
    if state.recovery_candidate:
        target["recovery_candidate"] = True
    if state.pending_auth:
        target["startup_pending_auth"] = True


def _write_sidecar_atomic(tracking_dir: Path, sidecar: Path, state: WorktreeStartupState) -> None:
    if state.is_default:
        try:
            sidecar.unlink()
        except FileNotFoundError:
            pass
        return
    tracking_dir.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(state.to_storage_dict(), sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".startup-", suffix=".tmp", dir=str(tracking_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
        os.replace(tmp_name, sidecar)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def update_startup_state(
    tracking_dir: Path,
    worktree_id: str,
    *,
    startup_policy: str | None = None,
    recovery_candidate: bool | None = None,
    recovery_reason: str | None = None,
    recovery_epoch: str | None = None,
    pending_auth: bool | None = None,
    pending_auth_reason: str | None = None,
    last_reconciled_epoch: str | None = None,
    reject_terminal_managed: bool = True,
) -> WorktreeStartupState:
    """Atomically merge startup policy / recovery fields under the worktree record lock."""
    sidecar = startup_path(tracking_dir, worktree_id)
    record_yaml = tracking_dir / f"{worktree_id}.yaml"
    now = _now_utc_iso()

    validated_policy = (
        validate_startup_policy(startup_policy) if startup_policy is not None else None
    )
    cleaned_recovery_reason = (
        _clean_text(recovery_reason, field_name="recovery_reason")
        if recovery_reason is not None
        else None
    )
    cleaned_recovery_epoch = (
        _clean_text(recovery_epoch, field_name="recovery_epoch")
        if recovery_epoch is not None
        else None
    )
    cleaned_pending_reason = (
        _clean_text(pending_auth_reason, field_name="pending_auth_reason")
        if pending_auth_reason is not None
        else None
    )
    cleaned_reconciled_epoch = (
        _clean_text(last_reconciled_epoch, field_name="last_reconciled_epoch")
        if last_reconciled_epoch is not None
        else None
    )

    notify_path: str | None = None
    with tracking._RecordLock(record_yaml, require_sidecar=True):
        if record_yaml.is_file():
            record = tracking.load_record(record_yaml)
            notify_path = record.worktree_path
            if (
                reject_terminal_managed
                and validated_policy is not None
                and record.kind in tracking.MANAGED_KINDS
                and record.status in _TERMINAL_MANAGED_STATUSES
            ):
                raise ValueError(
                    f"Worktree {worktree_id} is terminal and managed; cannot change startup policy."
                )

        existing = load_startup_state(tracking_dir, worktree_id, use_batch_cache=False)
        next_policy = validated_policy if validated_policy is not None else existing.startup_policy

        if recovery_candidate is True:
            next_recovery = True
            next_rec_reason = (
                cleaned_recovery_reason if cleaned_recovery_reason is not None else existing.recovery_reason
            )
            next_rec_epoch = (
                cleaned_recovery_epoch if cleaned_recovery_epoch is not None else existing.recovery_epoch
            )
            next_rec_at = (
                existing.recovery_observed_at
                if (existing.recovery_candidate and existing.recovery_epoch == next_rec_epoch and existing.recovery_observed_at)
                else now
            )
        elif recovery_candidate is False:
            next_recovery = False
            next_rec_reason = ""
            next_rec_epoch = ""
            next_rec_at = ""
        else:
            next_recovery = existing.recovery_candidate
            next_rec_reason = existing.recovery_reason
            next_rec_epoch = existing.recovery_epoch
            next_rec_at = existing.recovery_observed_at

        if pending_auth is True:
            next_pending = True
            next_pending_reason = (
                cleaned_pending_reason if cleaned_pending_reason is not None else existing.pending_auth_reason
            )
        elif pending_auth is False:
            next_pending = False
            next_pending_reason = ""
        else:
            next_pending = existing.pending_auth
            next_pending_reason = existing.pending_auth_reason

        if cleaned_reconciled_epoch is not None:
            next_last_epoch = cleaned_reconciled_epoch
            next_last_at = now if cleaned_reconciled_epoch else ""
        else:
            next_last_epoch = existing.last_reconciled_epoch
            next_last_at = existing.last_reconciled_at

        merged = WorktreeStartupState(
            startup_policy=next_policy,
            recovery_candidate=next_recovery,
            recovery_reason=next_rec_reason,
            recovery_observed_at=next_rec_at,
            recovery_epoch=next_rec_epoch,
            pending_auth=next_pending,
            pending_auth_reason=next_pending_reason,
            last_reconciled_epoch=next_last_epoch,
            last_reconciled_at=next_last_at,
            updated_at=now,
        )
        _write_sidecar_atomic(tracking_dir, sidecar, merged)
        _update_dir_startup_cache(tracking_dir, worktree_id, present=not merged.is_default)

    if notify_path:
        worktree_notifications.notify_worktree_changed(notify_path)
    return merged


def flag_recovery_candidate(
    tracking_dir: Path,
    worktree_id: str,
    *,
    reason: str,
    epoch: str = "",
) -> WorktreeStartupState:
    """Mark a worktree as an evidence-only crash-recovery candidate (never changes startup_policy)."""
    return update_startup_state(
        tracking_dir,
        worktree_id,
        recovery_candidate=True,
        recovery_reason=reason,
        recovery_epoch=epoch,
        reject_terminal_managed=False,
    )


def clear_recovery_candidate(
    tracking_dir: Path,
    worktree_id: str,
) -> WorktreeStartupState:
    """Clear the evidence-only recovery_candidate flag while preserving startup_policy."""
    return update_startup_state(
        tracking_dir,
        worktree_id,
        recovery_candidate=False,
        reject_terminal_managed=False,
    )


def record_reconcile_outcome(
    tracking_dir: Path,
    worktree_id: str,
    *,
    epoch: str = "",
    pending_auth: bool = False,
    pending_auth_reason: str = "",
    clear_recovery: bool = False,
) -> WorktreeStartupState:
    """Record the outcome of a local login startup reconciliation pass."""
    return update_startup_state(
        tracking_dir,
        worktree_id,
        recovery_candidate=False if clear_recovery else None,
        pending_auth=pending_auth,
        pending_auth_reason=pending_auth_reason if pending_auth else "",
        last_reconciled_epoch=epoch if (epoch and not pending_auth) else None,
        reject_terminal_managed=False,
    )
