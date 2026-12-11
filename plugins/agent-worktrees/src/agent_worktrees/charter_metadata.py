"""Structured, owner-authored per-worktree charter metadata sidecar.

Stores optional supervisor-friendly charter fields alongside each worktree
record at ``<tracking_dir>/<worktree_id>.charter`` (intentionally outside the
``*.yaml`` tracking-record namespace) so legacy tracking YAMLs remain
byte-identical until annotated, tracking scanners ignore sidecars, and cached
fleet snapshots can surface every worktree's charter in O(1).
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
from typing import Any

import yaml

from . import config_cache, tracking

VALID_CHARTER_KINDS: tuple[str, ...] = ("completion", "standing", "exploratory")
MAX_CHARTER_TEXT = 512
_SAFE_WORKTREE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _resolve_dir(path: Path) -> Path:
    return path.resolve()


@dataclass(frozen=True)
class WorktreeCharter:
    """Owner-authored charter metadata for one worktree."""

    charter_kind: str = ""
    root_goal: str = ""
    effort_ref: str = ""
    delivery_bar: str = ""
    updated_at: str = ""

    @property
    def is_empty(self) -> bool:
        return not any((self.charter_kind, self.root_goal, self.effort_ref, self.delivery_bar))

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.charter_kind:
            out["charter_kind"] = self.charter_kind
        if self.root_goal:
            out["root_goal"] = self.root_goal
        if self.effort_ref:
            out["effort_ref"] = self.effort_ref
        if self.delivery_bar:
            out["delivery_bar"] = self.delivery_bar
        if self.updated_at:
            out["updated_at"] = self.updated_at
        return out


def _clean_text(value: str, *, field_name: str) -> str:
    cleaned = _CONTROL_CHARS.sub("", value).replace("\r\n", " ").replace("\n", " ").strip()
    if len(cleaned) > MAX_CHARTER_TEXT:
        raise ValueError(f"{field_name} exceeds {MAX_CHARTER_TEXT} characters")
    return cleaned


def _validate_kind(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned and cleaned not in VALID_CHARTER_KINDS:
        raise ValueError(
            f"invalid charter_kind {value!r}; expected one of: {', '.join(VALID_CHARTER_KINDS)}"
        )
    return cleaned


def charter_path(tracking_dir: Path, worktree_id: str) -> Path:
    """Return the confined sidecar path for *worktree_id* under *tracking_dir*."""
    wid = worktree_id.strip()
    if (wid != tracking.ANCHOR_ID and not _SAFE_WORKTREE_ID.fullmatch(wid)) or wid in (".", ".."):
        raise ValueError(f"invalid worktree_id for charter sidecar: {worktree_id!r}")
    root = config_cache.memoize_in_scope(_resolve_dir, tracking_dir)
    raw = root / f"{wid}.charter"
    if not os.path.lexists(raw):
        return raw
    candidate = raw.resolve()
    if candidate.parent != root:
        raise ValueError(f"charter path escaped tracking dir: {worktree_id!r}")
    return candidate


def parse_charter(raw: Any) -> WorktreeCharter | None:
    if not isinstance(raw, dict):
        return None
    kind_raw = str(raw.get("charter_kind", "") or "").strip().lower()
    if kind_raw and kind_raw not in VALID_CHARTER_KINDS:
        kind_raw = ""
    charter = WorktreeCharter(
        charter_kind=kind_raw,
        root_goal=_CONTROL_CHARS.sub("", str(raw.get("root_goal", "") or "")).strip()[:MAX_CHARTER_TEXT],
        effort_ref=_CONTROL_CHARS.sub("", str(raw.get("effort_ref", "") or "")).strip()[:MAX_CHARTER_TEXT],
        delivery_bar=_CONTROL_CHARS.sub("", str(raw.get("delivery_bar", "") or "")).strip()[:MAX_CHARTER_TEXT],
        updated_at=str(raw.get("updated_at", "") or "").strip(),
    )
    return None if charter.is_empty else charter


_CHARTER_DIR_SCOPE: contextvars.ContextVar[
    dict[str, frozenset[str] | None] | None
] = contextvars.ContextVar("worktrees_charter_dir_scope", default=None)


@contextlib.contextmanager
def charter_batch_scope() -> Iterator[None]:
    """Scan each tracking dir's ``*.charter`` filenames once per materialization batch."""
    if _CHARTER_DIR_SCOPE.get() is not None:
        yield
        return
    token = _CHARTER_DIR_SCOPE.set({})
    try:
        yield
    finally:
        _CHARTER_DIR_SCOPE.reset(token)


def _dir_charter_names(tracking_dir: Path) -> frozenset[str] | None:
    scope = _CHARTER_DIR_SCOPE.get()
    if scope is None:
        return None
    key = os.path.normcase(str(tracking_dir))
    if key in scope:
        return scope[key]
    try:
        root = config_cache.memoize_in_scope(_resolve_dir, tracking_dir)
        with os.scandir(root) as entries:
            names: frozenset[str] | None = frozenset(
                norm for entry in entries
                if (norm := os.path.normcase(entry.name)).endswith(".charter")
            )
    except OSError:
        names = None
    scope[key] = names
    return names


def load_charter(tracking_dir: Path, worktree_id: str) -> WorktreeCharter | None:
    """Read one worktree's charter sidecar in O(1), or None when absent/invalid."""
    names = _dir_charter_names(tracking_dir)
    if names is not None and os.path.normcase(f"{worktree_id.strip()}.charter") not in names:
        return None
    try:
        path = charter_path(tracking_dir, worktree_id)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return parse_charter(loaded)


def load_charter_for_record(record: tracking.WorktreeRecord) -> WorktreeCharter | None:
    """Load the charter sidecar sitting beside *record*'s tracking YAML."""
    loaded_from = getattr(record, "_loaded_from", None)
    if isinstance(loaded_from, Path):
        return load_charter(loaded_from.parent, record.worktree_id)
    yaml_path = getattr(record, "yaml_path", None)
    if isinstance(yaml_path, Path):
        return load_charter(yaml_path.parent, record.worktree_id)
    return None


def attach_charter(target: dict[str, Any], record: tracking.WorktreeRecord) -> None:
    """Attach the record's charter dictionary to *target* when present."""
    charter = load_charter_for_record(record)
    if charter is not None:
        target["charter"] = charter.to_dict()


def update_charter(
    tracking_dir: Path,
    worktree_id: str,
    *,
    charter_kind: str | None = None,
    root_goal: str | None = None,
    effort_ref: str | None = None,
    delivery_bar: str | None = None,
) -> WorktreeCharter | None:
    """Atomically merge owner-authored charter fields under the record lock."""
    sidecar = charter_path(tracking_dir, worktree_id)
    record_yaml = tracking_dir / f"{worktree_id}.yaml"
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    validated_kind = _validate_kind(charter_kind) if charter_kind is not None else None
    validated_goal = _clean_text(root_goal, field_name="root_goal") if root_goal is not None else None
    validated_effort = _clean_text(effort_ref, field_name="effort_ref") if effort_ref is not None else None
    validated_bar = _clean_text(delivery_bar, field_name="delivery_bar") if delivery_bar is not None else None

    with tracking._RecordLock(record_yaml, require_sidecar=True):
        existing = load_charter(tracking_dir, worktree_id) or WorktreeCharter()
        merged = WorktreeCharter(
            charter_kind=validated_kind if validated_kind is not None else existing.charter_kind,
            root_goal=validated_goal if validated_goal is not None else existing.root_goal,
            effort_ref=validated_effort if validated_effort is not None else existing.effort_ref,
            delivery_bar=validated_bar if validated_bar is not None else existing.delivery_bar,
            updated_at=now,
        )
        if merged.is_empty:
            try:
                sidecar.unlink()
            except FileNotFoundError:
                pass
            return None
        tracking_dir.mkdir(parents=True, exist_ok=True)
        body = yaml.safe_dump(merged.to_dict(), sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".charter-", suffix=".tmp", dir=str(tracking_dir))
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
        return merged
