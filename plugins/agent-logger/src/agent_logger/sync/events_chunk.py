"""Offline bounded-chunk splitting for oversized ``events.jsonl`` logs.

Splits an idle session's monolithic ``events.jsonl`` into bounded archived
segments (``events.1.jsonl`` .. ``events.N.jsonl``, each ``<= max_chunk_bytes``)
chained with ``session.journal_link`` records, plus a compact standalone head
``events.jsonl`` retaining session state and the active context window.

Before mutating a live session directory, this module optionally writes and
verifies a lossless ZIP backup of the untouched pre-chunk ``events.jsonl``
outside ``session-state/`` (default: ``<home>/events-backups/<session-id>/``)
with a SHA-256 manifest, so any chunked session can be restored verbatim via
:func:`restore_events_backup`.

Segment framing conforms to both Copilot CLI's linked-journal contract and
:mod:`agent_logger.journal_chain`:
  - Every segment starting with ``session.journal_link`` (both ``events.jsonl``
    and archived ``events.2..N.jsonl``) is immediately followed by at least one
    ``"checkpoint": true`` record beginning with ``session.start`` (or
    ``session.resume``) for the same ``sessionId``.
  - Every ``"checkpoint": true`` record in the head passes the runtime's
    event classifier as ``Keep`` (excluding unknown/legacy ``Skip`` types,
    unrecognized ``abort`` reasons, and unknown nested discriminators), while
    100% of raw original lines remain verbatim in ``events.1..N.jsonl``.
  - Any ``skill.invoked_ref`` / ``skill.context_delivered_ref`` or
    ``session.binary_asset`` reference kept in the head has its inline body or
    asset definition anchored earlier in the same head file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_prune import session_is_idle
from agent_logger.sync.events_rotate import session_in_use

DEFAULT_THRESHOLD_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_CHUNK_BYTES = 100 * 1024 * 1024
DEFAULT_FALLBACK_TAIL_BYTES = 16 * 1024 * 1024
DEFAULT_MIN_IDLE_SECONDS = 1800.0
DEFAULT_BACKUP_SUBDIR = "events-backups"

_BACKUP_MANIFEST_MEMBER = "backup-manifest.json"
_BACKUP_EVENTS_MEMBER = "events.jsonl"
_BACKUP_SCHEMA_VERSION = 1
_COPY_CHUNK_BYTES = 1024 * 1024
_ASSET_ID_RE = re.compile(rb'"assetId"\s*:\s*"([^"]+)"')
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Known persisted session event types accepted as `Keep` by the runtime's
# journal classifier. Types outside this set classify as `Skip`, which is
# forbidden inside a `"checkpoint": true` prefix.
KNOWN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "session.sandbox_state_changed",
        "ide.connection_changed",
        "ide.selection_changed",
        "ide.add_file_reference",
        "ide.elicitation_complete",
        "session.journal_link",
        "session.start",
        "session.resume",
        "session.remote_steerable_changed",
        "session.error",
        "session.idle",
        "session.autopilot_stopped",
        "session.title_changed",
        "session.schedule_created",
        "session.schedule_cancelled",
        "session.schedule_rearmed",
        "session.autopilot_objective_changed",
        "session.info",
        "session.indexed_search",
        "session.warning",
        "session.model_change",
        "session.model_deselected",
        "session.auto_tier_recommendation",
        "session.feedback_nudge",
        "session.auto_tier_switch_failed",
        "session.mode_changed",
        "session.mode_notice_delivered",
        "session.session_limits_changed",
        "session.response_limits_changed",
        "session.permissions_changed",
        "session.plan_changed",
        "session.todos_changed",
        "session.memory_changed",
        "session.workspace_file_changed",
        "session.handoff",
        "session.truncation",
        "session.snapshot_rewind",
        "session.shutdown",
        "session.usage_checkpoint",
        "session.usage_record",
        "session.fusion_change_checkpoint",
        "session.request_body_compression_disabled",
        "session.context_changed",
        "session.context_cleared",
        "session.usage_info",
        "session.quota_observation",
        "session.sensitivity_label_observation",
        "session.compaction_start",
        "session.compaction_summarized",
        "session.compaction_complete",
        "session.task_complete",
        "session.completion_receipt",
        "session.fusion_route_started",
        "session.fusion_route_failed",
        "session.fusion_resolved",
        "session.fusion_handoff",
        "session.fusion_commit_started",
        "session.tool_outcomes_recorded",
        "session.fusion_completed",
        "session.permission_recovery",
        "user.message",
        "pending_messages.modified",
        "assistant.turn_start",
        "assistant.turn_retry",
        "agent.interrupted",
        "assistant.intent",
        "assistant.fusion_phase_started",
        "assistant.fusion_phase_activity",
        "assistant.fusion_phase_completed",
        "assistant.fusion_phase_failed",
        "assistant.server_tool_progress",
        "assistant.reasoning",
        "assistant.reasoning_delta",
        "assistant.tool_call_delta",
        "assistant.streaming_delta",
        "assistant.message",
        "assistant.message_start",
        "assistant.message_delta",
        "assistant.turn_end",
        "model.call_start",
        "assistant.idle",
        "assistant.usage",
        "prompt_cache_break",
        "prompt_cache_prefix_change",
        "prompt_cache_tool_update",
        "session.tool_baseline",
        "session.tool_update",
        "model.call_failure",
        "model.call_final_result",
        "model.call_finished",
        "abort",
        "tool.user_requested",
        "tool.execution_start",
        "program.tool_execution_start",
        "program.execution",
        "tool.shell_output",
        "tool.execution_progress",
        "tool.execution_complete",
        "program.tool_execution_complete",
        "tool_search.activated",
        "skill.invoked",
        "skill.invoked_ref",
        "skill.context_delivered",
        "skill.context_delivered_ref",
        "sandbox.decision",
        "subagent.started",
        "subagent.configured",
        "subagent.completed",
        "subagent.failed",
        "subagent.selected",
        "subagent.deselected",
        "hook.start",
        "hook.end",
        "hook.progress",
        "session.binary_asset",
        "system.message",
        "instruction.update",
        "instruction.update_delivery",
        "system.notification",
        "permission.requested",
        "program.permission_requested",
        "permission.completed",
        "session.permission_grants_recorded",
        "permission.carriedForward",
        "permission.messageAuthorization",
        "permission.messageAuthorizationRead",
        "permission.messageAuthorizationDegraded",
        "permission.assentDetected",
        "permission.contextualAuthorization",
        "user_input.requested",
        "user_input.completed",
        "elicitation.requested",
        "elicitation.completed",
        "sampling.requested",
        "sampling.completed",
        "mcp.oauth_required",
        "mcp.oauth_completed",
        "mcp.oauth_recovery_completed",
        "mcp.headers_refresh_required",
        "mcp.headers_refresh_completed",
        "session.custom_notification",
        "ui.ephemeral_query",
        "external_tool.requested",
        "external_tool.completed",
        "command.queued",
        "command.execute",
        "command.completed",
        "auto_mode_switch.requested",
        "auto_mode_switch.completed",
        "auto_mode_recovery_consent.requested",
        "auto_mode_recovery_consent.completed",
        "auto_mode_recovery.outcome",
        "session_limits_exhausted.requested",
        "session_limits_exhausted.completed",
        "session.auto_mode_resolved",
        "session.managed_plugin_progress",
        "session.managed_settings_resolved",
        "session.managed_settings_enforced",
        "commands.changed",
        "capabilities.changed",
        "exit_plan_mode.requested",
        "exit_plan_mode.completed",
        "human_response.recorded",
        "session.tools_updated",
        "session.background_tasks_changed",
    }
)

ABORT_REASONS: frozenset[str] = frozenset(
    {
        "user_initiated",
        "remote_command",
        "user_abort",
        "autopilot_credit_limit",
    }
)

ATTACHMENT_TYPES: frozenset[str] = frozenset(
    {
        "file",
        "directory",
        "blob",
        "selection",
        "github_reference",
        "github_commit",
        "github_release",
        "github_actions_job",
        "github_repository",
        "github_file_diff",
        "github_tree_comparison",
        "github_url",
        "github_file",
        "github_snippet",
        "extension_context",
        "session_reference",
    }
)

SYSTEM_NOTIFICATION_TYPES: frozenset[str] = frozenset(
    {
        "agent_completed",
        "agent_idle",
        "new_inbox_message",
        "shell_completed",
        "shell_detached_completed",
        "instruction_discovered",
        "workflow_completed",
        "unclassified",
    }
)

PERMISSION_REQUEST_KINDS: frozenset[str] = frozenset(
    {
        "shell",
        "write",
        "read",
        "mcp",
        "url",
        "memory",
        "custom-tool",
        "hook",
        "extension-management",
        "workflow",
        "extension-permission-access",
        "extension-launch",
        "extension-env-access",
    }
)

PERMISSION_PROMPT_KINDS: frozenset[str] = frozenset(
    {
        "commands",
        "write",
        "read",
        "mcp",
        "url",
        "memory",
        "custom-tool",
        "path",
        "hook",
        "extension-management",
        "workflow",
        "extension-permission-access",
        "extension-launch",
        "extension-env-access",
    }
)

PERMISSION_RESULT_KINDS: frozenset[str] = frozenset(
    {
        "approved",
        "approved-read-only-for-session",
        "approved-for-session",
        "approved-for-location",
        "cancelled",
        "denied-by-rules",
        "denied-no-approval-rule-and-could-not-request-from-user",
        "denied-interactively-by-user",
        "denied-by-content-exclusion-policy",
        "denied-by-permission-request-hook",
    }
)

USER_TOOL_SESSION_APPROVAL_KINDS: frozenset[str] = frozenset(
    {
        "commands",
        "read",
        "write",
        "mcp",
        "memory",
        "custom-tool",
        "extension-management",
        "workflow",
        "extension-permission-access",
        "extension-launch",
        "extension-env-access",
    }
)

# State-bearing event types where the latest pre-boundary occurrence is kept in
# the standalone checkpoint prefix.
LATEST_STATE_TYPES: frozenset[str] = frozenset(
    {
        "session.permissions_changed",
        "session.permission_grants_recorded",
        "session.model_change",
        "session.auto_mode_resolved",
        "session.mode_changed",
        "session.mode_notice_delivered",
        "session.title_changed",
        "session.workspace_file_changed",
        "session.custom_agents_updated",
        "session.mcp_servers_loaded",
        "session.skills_loaded",
        "session.plan_changed",
        "session.tool_baseline",
        "session.session_limits_changed",
        "session.sandbox_state_changed",
        "session.remote_steerable_changed",
        "session.autopilot_objective_changed",
        "session.managed_settings_resolved",
        "system.message",
    }
)

FALLBACK_ACCOUNTING_TYPES: frozenset[str] = frozenset(
    {
        "session.usage_checkpoint",
        "session.shutdown",
        "session.fusion_change_checkpoint",
    }
)

# Events dropped only from the head's `"checkpoint": true` replay (they remain
# preserved verbatim in events.1..N.jsonl).
HEAD_REPLAY_NOISE_TYPES: frozenset[str] = frozenset(
    {
        "hook.start",
        "hook.end",
        "hook.progress",
        "session.usage_record",
    }
)


class BackupError(RuntimeError):
    """Raised when creating, verifying, or restoring a pre-chunk ZIP backup fails."""


@dataclass
class BackupInfo:
    path: str
    compressed_bytes: int
    original_bytes: int
    original_sha256: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "compressed_bytes": self.compressed_bytes,
            "original_bytes": self.original_bytes,
            "original_sha256": self.original_sha256,
            "created_utc": self.created_utc,
        }


@dataclass
class SegmentInfo:
    name: str
    bytes: int
    original_lines: int
    total_lines: int
    previous_file: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "bytes": self.bytes,
            "original_lines": self.original_lines,
            "total_lines": self.total_lines,
            "previous_file": self.previous_file,
        }


@dataclass
class ChunkResult:
    session_id: str
    events_path: str
    original_bytes: int
    status: str
    reason: str = ""
    final_bytes: int | None = None
    original_history_lines: int = 0
    new_head_lines: int = 0
    anchored_skill_bodies: int = 0
    anchored_binary_assets: int = 0
    dropped_unknown_in_head: int = 0
    boundary_type: str = ""
    boundary_line: int = 0
    segments: list[SegmentInfo] = field(default_factory=list)
    backup: BackupInfo | None = None
    verified_conservation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "events_path": self.events_path,
            "original_bytes": self.original_bytes,
            "final_bytes": self.final_bytes,
            "status": self.status,
            "reason": self.reason,
            "original_history_lines": self.original_history_lines,
            "new_head_lines": self.new_head_lines,
            "anchored_skill_bodies": self.anchored_skill_bodies,
            "anchored_binary_assets": self.anchored_binary_assets,
            "dropped_unknown_in_head": self.dropped_unknown_in_head,
            "boundary_type": self.boundary_type,
            "boundary_line": self.boundary_line,
            "segments": [s.to_dict() for s in self.segments],
            "backup": self.backup.to_dict() if self.backup is not None else None,
            "verified_conservation": self.verified_conservation,
        }


@dataclass
class ChunkSummary:
    threshold_bytes: int
    max_chunk_bytes: int
    dry_run: bool
    backup_root: str | None = None
    scanned: int = 0
    skipped_small: int = 0
    skipped_active: int = 0
    candidates: int = 0
    chunked: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    backup_bytes: int = 0
    failed: list[str] = field(default_factory=list)
    results: list[ChunkResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold_bytes": self.threshold_bytes,
            "max_chunk_bytes": self.max_chunk_bytes,
            "dry_run": self.dry_run,
            "backup_root": self.backup_root,
            "scanned": self.scanned,
            "skipped_small": self.skipped_small,
            "skipped_active": self.skipped_active,
            "candidates": self.candidates,
            "chunked": self.chunked,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "backup_bytes": self.backup_bytes,
            "failed": self.failed,
            "results": [r.to_dict() for r in self.results],
        }


@dataclass
class RestoreResult:
    session_id: str
    session_dir: str
    backup_path: str
    status: str
    reason: str = ""
    restored_bytes: int = 0
    removed_segments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            "backup_path": self.backup_path,
            "status": self.status,
            "reason": self.reason,
            "restored_bytes": self.restored_bytes,
            "removed_segments": self.removed_segments,
        }


def resolve_backup_root(home: Path, override: Path | None = None) -> Path:
    """Return the pre-chunk ZIP backup root outside ``~/.copilot/session-state``."""
    if override is not None:
        return override.expanduser().resolve()
    return (home / DEFAULT_BACKUP_SUBDIR).resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _skill_content_id(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _make_journal_link_line(
    session_id: str,
    previous_file: str,
    parent_id: str | None,
    timestamp: str | None = None,
) -> bytes:
    rec = {
        "id": str(uuid.uuid4()),
        "timestamp": timestamp or _utc_now_iso(),
        "parentId": parent_id,
        "type": "session.journal_link",
        "data": {
            "version": 1,
            "sessionId": session_id,
            "previousFile": previous_file,
        },
    }
    return (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _mark_checkpoint(raw_line: bytes) -> bytes:
    obj = json.loads(raw_line)
    if not isinstance(obj, dict):
        return raw_line
    obj["checkpoint"] = True
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _parse_existing_prefix(events_path: Path) -> tuple[str | None, int]:
    """Return ``(previousFile, prefix_line_count)`` for ``events_path``."""
    prefix = journal_chain.PrefixFilter()
    previous: str | None = None
    skip = 0
    with open(events_path, "rb") as fh:
        while prefix.state != "done":
            raw = fh.readline()
            if not raw:
                break
            history, found = prefix.accept(raw)
            if history:
                break
            previous = previous or found
            skip += 1
    return previous, skip


def _read_last_event_id(path: Path) -> str | None:
    size = path.stat().st_size
    if size == 0:
        return None
    window = min(size, 256 * 1024)
    with open(path, "rb") as fh:
        fh.seek(size - window)
        data = fh.read()
    for raw in reversed(data.splitlines()):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            ev_id = obj.get("id")
            if isinstance(ev_id, str):
                return ev_id
    return None


def _obj_has_unknown_disc(value: Any, field_name: str, known: frozenset[str]) -> bool:
    if not isinstance(value, dict):
        return False
    v = value.get(field_name)
    return not (isinstance(v, str) and v in known)


def _has_unknown_nested_discriminator(event_type: str, data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if event_type == "permission.requested":
        if "permissionRequest" in data and _obj_has_unknown_disc(
            data["permissionRequest"], "kind", PERMISSION_REQUEST_KINDS
        ):
            return True
        if "promptRequest" in data and _obj_has_unknown_disc(
            data["promptRequest"], "kind", PERMISSION_PROMPT_KINDS
        ):
            return True
    elif event_type == "permission.completed":
        res = data.get("result")
        if isinstance(res, dict):
            if _obj_has_unknown_disc(res, "kind", PERMISSION_RESULT_KINDS):
                return True
            if res.get("kind") in ("approved-for-session", "approved-for-location"):
                if "approval" in res and _obj_has_unknown_disc(
                    res["approval"], "kind", USER_TOOL_SESSION_APPROVAL_KINDS
                ):
                    return True
    elif event_type == "system.notification":
        if "kind" in data and _obj_has_unknown_disc(
            data["kind"], "type", SYSTEM_NOTIFICATION_TYPES
        ):
            return True
    elif event_type in ("user.message", "session.extensions.attachments_pushed"):
        atts = data.get("attachments")
        if isinstance(atts, list):
            for item in atts:
                if _obj_has_unknown_disc(item, "type", ATTACHMENT_TYPES):
                    return True
    return False


def _is_checkpoint_eligible_event(ev: dict[str, Any], drop_noise: bool) -> bool:
    """Return ``True`` when ``ev`` is safe inside a standalone checkpoint prefix."""
    event_type = ev.get("type")
    if not isinstance(event_type, str):
        return False
    if event_type in ("session.journal_link", "session.import_legacy"):
        return False
    if event_type not in KNOWN_EVENT_TYPES:
        return False
    if drop_noise and event_type in HEAD_REPLAY_NOISE_TYPES:
        return False
    data = ev.get("data")
    if event_type == "abort" and isinstance(data, dict):
        reason = data.get("reason")
        if isinstance(reason, str) and reason not in ABORT_REASONS:
            return False
    if _has_unknown_nested_discriminator(event_type, data):
        return False
    return True


def _validate_session_id(session_id: str) -> None:
    if not session_id or session_id in (".", "..") or not _SAFE_SESSION_ID_RE.match(session_id):
        raise BackupError(f"unsafe session id: {session_id!r}")


def create_events_backup(
    events_path: Path,
    backup_root: Path,
    *,
    session_id: str,
    head_previous_file: str | None,
    max_chunk_bytes: int,
) -> BackupInfo:
    """Write and verify a lossless ZIP backup of ``events_path`` outside ``session-state``."""
    _validate_session_id(session_id)
    if not journal_chain.is_plain_segment(events_path) or not events_path.exists():
        raise BackupError(f"events file is missing or not a plain file: {events_path}")

    st_before = events_path.stat()
    session_backup_dir = backup_root / session_id
    session_backup_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    final_zip = session_backup_dir / f"events-{stamp}.zip"
    if final_zip.exists():
        final_zip = session_backup_dir / f"events-{stamp}-{secrets.token_hex(4)}.zip"
    tmp_zip = session_backup_dir / f".{final_zip.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"

    created_utc = _utc_now_iso()
    src_sha = hashlib.sha256()
    copied_bytes = 0

    try:
        with zipfile.ZipFile(
            tmp_zip,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            allowZip64=True,
        ) as zf:
            with (
                open(events_path, "rb") as src,
                zf.open(_BACKUP_EVENTS_MEMBER, "w", force_zip64=True) as dst,
            ):
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    src_sha.update(chunk)
                    dst.write(chunk)
                    copied_bytes += len(chunk)

            st_after = events_path.stat()
            if st_after.st_size != st_before.st_size or st_after.st_mtime_ns != st_before.st_mtime_ns:
                raise BackupError("events.jsonl changed while creating backup")
            if copied_bytes != st_before.st_size:
                raise BackupError(
                    f"backup read {copied_bytes} bytes, expected {st_before.st_size}"
                )

            manifest = {
                "schema_version": _BACKUP_SCHEMA_VERSION,
                "session_id": session_id,
                "created_utc": created_utc,
                "original_bytes": copied_bytes,
                "original_mtime_ns": st_before.st_mtime_ns,
                "original_sha256": src_sha.hexdigest(),
                "head_previous_file": head_previous_file,
                "max_chunk_bytes": max_chunk_bytes,
            }
            zf.writestr(
                _BACKUP_MANIFEST_MEMBER,
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            )

        with open(tmp_zip, "r+b") as fh:
            os.fsync(fh.fileno())

        # Verify ZIP integrity and streaming SHA-256 readback before committing.
        readback_sha = hashlib.sha256()
        readback_bytes = 0
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise BackupError(f"backup ZIP failed CRC check on {bad_member}")
            with zf.open(_BACKUP_EVENTS_MEMBER, "r") as zstream:
                while True:
                    chunk = zstream.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    readback_sha.update(chunk)
                    readback_bytes += len(chunk)

        if readback_bytes != copied_bytes or readback_sha.hexdigest() != src_sha.hexdigest():
            raise BackupError("backup ZIP SHA-256 readback mismatch")

        if final_zip.exists():
            final_zip = session_backup_dir / f"events-{stamp}-{secrets.token_hex(4)}.zip"
        os.replace(tmp_zip, final_zip)
    except BaseException:
        try:
            tmp_zip.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return BackupInfo(
        path=str(final_zip),
        compressed_bytes=final_zip.stat().st_size,
        original_bytes=copied_bytes,
        original_sha256=src_sha.hexdigest(),
        created_utc=created_utc,
    )


def restore_events_backup(
    backup_zip: Path,
    session_dir: Path,
    *,
    min_idle_seconds: float = 0.0,
) -> RestoreResult:
    """Restore ``session_dir/events.jsonl`` verbatim from a verified pre-chunk ZIP backup."""
    session_dir = session_dir.resolve()
    backup_zip = backup_zip.resolve()
    session_id = session_dir.name
    result = RestoreResult(
        session_id=session_id,
        session_dir=str(session_dir),
        backup_path=str(backup_zip),
        status="failed",
    )

    if not backup_zip.is_file():
        result.reason = f"backup archive not found: {backup_zip}"
        return result
    if not session_dir.is_dir():
        result.reason = f"session directory not found: {session_dir}"
        return result

    in_use = session_in_use(session_dir)
    if in_use:
        result.status = "skipped"
        result.reason = f"session in use ({in_use})"
        return result

    events_path = session_dir / journal_chain.HEAD_SEGMENT
    if events_path.exists():
        if not journal_chain.is_plain_segment(events_path):
            result.reason = "events.jsonl is not a plain regular file"
            return result
        if min_idle_seconds > 0 and not session_is_idle(
            events_path, min_idle_seconds=min_idle_seconds
        ):
            result.status = "skipped"
            result.reason = "recently-written"
            return result

    tmp_events = session_dir / f".events.jsonl.restore-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    try:
        with zipfile.ZipFile(backup_zip, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                result.reason = f"backup ZIP failed CRC check on {bad_member}"
                return result
            manifest = json.loads(zf.read(_BACKUP_MANIFEST_MEMBER).decode("utf-8"))
            if not isinstance(manifest, dict) or manifest.get("schema_version") != _BACKUP_SCHEMA_VERSION:
                result.reason = "unsupported backup manifest schema"
                return result
            if manifest.get("session_id") != session_id:
                result.reason = (
                    f"backup session_id {manifest.get('session_id')!r} does not match {session_id!r}"
                )
                return result
            expected_sha = manifest.get("original_sha256")
            expected_bytes = manifest.get("original_bytes")
            head_prev = manifest.get("head_previous_file")
            if not isinstance(expected_sha, str) or not isinstance(expected_bytes, int):
                result.reason = "backup manifest missing original digest or byte count"
                return result
            if head_prev is not None and (
                not isinstance(head_prev, str) or journal_chain.segment_number(head_prev) is None
            ):
                result.reason = f"invalid head_previous_file in manifest: {head_prev!r}"
                return result

            sha = hashlib.sha256()
            written = 0
            with zf.open(_BACKUP_EVENTS_MEMBER, "r") as src, open(tmp_events, "wb") as dst:
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    sha.update(chunk)
                    dst.write(chunk)
                    written += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())

        if written != expected_bytes or sha.hexdigest() != expected_sha:
            result.reason = "restored events.jsonl failed SHA-256 verification"
            return result

        in_use_now = session_in_use(session_dir)
        if in_use_now:
            result.status = "skipped"
            result.reason = f"session became active ({in_use_now})"
            return result

        os.replace(tmp_events, events_path)
        mtime_ns = manifest.get("original_mtime_ns")
        if isinstance(mtime_ns, int) and mtime_ns > 0:
            try:
                os.utime(events_path, ns=(mtime_ns, mtime_ns))
            except OSError:
                pass

        # Remove archived segments introduced after the backup's head_previous_file.
        prev_num = journal_chain.segment_number(head_prev) if isinstance(head_prev, str) else 0
        assert prev_num is not None
        removed: list[str] = []
        for child in sorted(session_dir.iterdir()):
            seg_num = journal_chain.segment_number(child.name)
            if seg_num is not None and seg_num > prev_num and journal_chain.is_plain_segment(child):
                child.unlink()
                removed.append(child.name)

        result.status = "restored"
        result.restored_bytes = written
        result.removed_segments = removed
        return result
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        result.reason = str(exc)
        return result
    finally:
        try:
            tmp_events.unlink(missing_ok=True)
        except OSError:
            pass


def chunk_session(
    session_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    fallback_tail_bytes: int = DEFAULT_FALLBACK_TAIL_BYTES,
    drop_noise_in_head: bool = True,
    backup_root: Path | None = None,
    dry_run: bool = False,
    verify: bool = True,
) -> ChunkResult:
    """Split one idle session's ``events.jsonl`` into bounded segments + compact head."""
    session_dir = session_dir.resolve()
    session_id = session_dir.name
    events_path = session_dir / journal_chain.HEAD_SEGMENT

    if not events_path.exists():
        return ChunkResult(session_id, str(events_path), 0, "skipped", "missing")
    if not journal_chain.is_plain_segment(events_path):
        return ChunkResult(session_id, str(events_path), 0, "skipped", "not-regular-file")

    try:
        st = events_path.stat()
    except OSError as exc:
        return ChunkResult(session_id, str(events_path), 0, "failed", str(exc))

    size = st.st_size
    if size < threshold_bytes:
        return ChunkResult(session_id, str(events_path), size, "skipped", "below-threshold")

    in_use = session_in_use(session_dir)
    if in_use:
        return ChunkResult(session_id, str(events_path), size, "skipped", in_use)

    if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
        return ChunkResult(session_id, str(events_path), size, "skipped", "recently-written")

    result = ChunkResult(
        session_id=session_id,
        events_path=str(events_path),
        original_bytes=size,
        status="failed",
    )

    prev_seg_name, prefix_lines = _parse_existing_prefix(events_path)
    base_seg_num = journal_chain.segment_number(prev_seg_name) if prev_seg_name else 0
    assert base_seg_num is not None
    if prev_seg_name is not None:
        prev_seg_path = session_dir / prev_seg_name
        if not prev_seg_path.exists() or not journal_chain.is_plain_segment(prev_seg_path):
            result.reason = f"existing predecessor segment missing or invalid: {prev_seg_name}"
            return result

    existing_nums = [
        num
        for p in session_dir.iterdir()
        if (num := journal_chain.segment_number(p.name)) is not None
    ]
    max_existing = max(existing_nums) if existing_nums else 0
    if max_existing > base_seg_num:
        result.reason = (
            f"higher-numbered segment events.{max_existing}.jsonl exists beyond head link {prev_seg_name}"
        )
        return result

    # ------------------------------------------------------------------
    # Pass 1: streaming scan (O(1) memory for large logs)
    # ------------------------------------------------------------------
    sha_before = hashlib.sha256()
    new_history_lines = 0
    new_history_bytes = 0

    session_start_idx: int | None = None
    session_start_raw: bytes | None = None
    last_context_cleared_idx: int | None = None
    last_compaction_idx: int | None = None

    turn_boundary_offsets: list[tuple[int, int]] = []
    state_events: list[tuple[int, str, str | None]] = []
    accounting_events: list[tuple[int, str]] = []
    schedule_events: list[tuple[int, str]] = []
    skill_body_defs: dict[str, int] = {}
    skill_refs: list[tuple[int, str]] = []
    binary_asset_defs: dict[str, int] = {}
    binary_asset_refs: list[tuple[int, str]] = []

    cum_bytes = 0
    last_raw_ends_newline = True
    with open(events_path, "rb") as fh:
        for idx, raw in enumerate(fh):
            last_raw_ends_newline = raw.endswith(b"\n")
            if idx >= prefix_lines:
                new_history_lines += 1
                new_history_bytes += len(raw)
                sha_before.update(raw)

            if idx == 0 and prev_seg_name is not None:
                cum_bytes += len(raw)
                continue

            if b'"assetId"' in raw and b'"session.binary_asset"' not in raw:
                for m in _ASSET_ID_RE.finditer(raw):
                    binary_asset_refs.append((idx, m.group(1).decode("utf-8", errors="ignore")))

            parsed: dict[str, Any] | None = None
            if (
                b'"session.' in raw
                or b'"system.message"' in raw
                or b'"instruction.update"' in raw
                or b'"user.message"' in raw
                or b'"skill.' in raw
            ):
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        parsed = obj
                except ValueError:
                    parsed = None

            if parsed is not None:
                t = parsed.get("type")
                raw_data = parsed.get("data")
                data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                if t == "session.start" and session_start_idx is None:
                    session_start_idx = idx
                    session_start_raw = raw
                elif t == "session.context_cleared":
                    if not parsed.get("agentId"):
                        last_context_cleared_idx = idx
                elif t == "session.compaction_complete":
                    if not parsed.get("agentId"):
                        last_compaction_idx = idx
                elif t == "instruction.update":
                    iname = data.get("name")
                    state_events.append((idx, t, iname if isinstance(iname, str) else None))
                elif t == "system.message":
                    role = data.get("role")
                    sname = data.get("name")
                    state_events.append((idx, t, f"{role or 'system'}:{sname or ''}"))
                elif t in LATEST_STATE_TYPES:
                    state_events.append((idx, t, None))
                elif t in FALLBACK_ACCOUNTING_TYPES:
                    accounting_events.append((idx, t))
                elif t in (
                    "session.schedule_created",
                    "session.schedule_cancelled",
                    "session.schedule_rearmed",
                ):
                    schedule_events.append((idx, t))
                elif t == "user.message":
                    turn_boundary_offsets.append((idx, cum_bytes))
                elif t in ("skill.invoked", "skill.context_delivered"):
                    content = data.get("content")
                    if isinstance(content, str):
                        cid = _skill_content_id(content)
                        if cid not in skill_body_defs:
                            skill_body_defs[cid] = idx
                elif t in ("skill.invoked_ref", "skill.context_delivered_ref"):
                    ref_cid = data.get("contentId")
                    if isinstance(ref_cid, str):
                        skill_refs.append((idx, ref_cid))
                elif t == "session.binary_asset":
                    aid = data.get("assetId")
                    if isinstance(aid, str) and aid not in binary_asset_defs:
                        binary_asset_defs[aid] = idx

            cum_bytes += len(raw)

    result.original_history_lines = new_history_lines
    if new_history_lines == 0:
        result.status = "skipped"
        result.reason = "no-new-history"
        return result

    if not last_raw_ends_newline:
        result.reason = "incomplete trailing record (missing newline)"
        return result

    if session_start_raw is None:
        result.reason = "session.start not found in events.jsonl"
        return result

    if last_context_cleared_idx is not None or last_compaction_idx is not None:
        cc = last_context_cleared_idx if last_context_cleared_idx is not None else -1
        cp = last_compaction_idx if last_compaction_idx is not None else -1
        if cc >= cp:
            boundary_idx = cc
            boundary_type = "session.context_cleared"
        else:
            boundary_idx = cp
            boundary_type = "session.compaction_complete"
    else:
        target_offset = max(0, cum_bytes - fallback_tail_bytes)
        boundary_idx = prefix_lines
        for tidx, toff in turn_boundary_offsets:
            if toff >= target_offset:
                boundary_idx = tidx
                break
        boundary_type = "fallback_tail_bytes"

    result.boundary_type = boundary_type
    result.boundary_line = boundary_idx

    selected_header_indices: set[int] = set()
    if session_start_idx is not None and session_start_idx < boundary_idx:
        selected_header_indices.add(session_start_idx)

    latest_by_key: dict[tuple[str, str | None], int] = {}
    for idx, t, subkey in state_events:
        if idx < boundary_idx:
            latest_by_key[(t, subkey)] = idx
    selected_header_indices.update(latest_by_key.values())

    tail_has_accounting = {t for idx, t in accounting_events if idx >= boundary_idx}
    latest_accounting: dict[str, int] = {}
    for idx, t in accounting_events:
        if idx < boundary_idx and t not in tail_has_accounting:
            latest_accounting[t] = idx
    selected_header_indices.update(latest_accounting.values())

    for idx, _ in schedule_events:
        if idx < boundary_idx:
            selected_header_indices.add(idx)

    anchored_skills = 0
    for ref_idx, cid in skill_refs:
        if ref_idx >= boundary_idx:
            def_idx = skill_body_defs.get(cid)
            if (
                def_idx is not None
                and def_idx < boundary_idx
                and def_idx not in selected_header_indices
            ):
                selected_header_indices.add(def_idx)
                anchored_skills += 1
    result.anchored_skill_bodies = anchored_skills

    anchored_assets = 0
    for ref_idx, aid in binary_asset_refs:
        if ref_idx >= boundary_idx:
            def_idx = binary_asset_defs.get(aid)
            if (
                def_idx is not None
                and def_idx < boundary_idx
                and def_idx not in selected_header_indices
            ):
                selected_header_indices.add(def_idx)
                anchored_assets += 1
    result.anchored_binary_assets = anchored_assets

    if dry_run:
        result.status = "dry-run"
        result.reason = (
            f"would archive {new_history_lines} lines ({new_history_bytes / (1024 * 1024):.1f} MiB) "
            f"into <= {max_chunk_bytes / (1024 * 1024):.1f} MiB segments; "
            f"head from {boundary_type}@{boundary_idx}"
        )
        return result

    # ------------------------------------------------------------------
    # Step 1 (apply): Create and verify pre-chunk ZIP backup FIRST
    # ------------------------------------------------------------------
    if backup_root is not None:
        resolved_backup_root = backup_root.expanduser().resolve()
        try:
            resolved_backup_root.relative_to(session_dir)
        except ValueError:
            pass
        else:
            result.reason = "backup directory must be outside session directory"
            return result
        try:
            result.backup = create_events_backup(
                events_path,
                resolved_backup_root,
                session_id=session_id,
                head_previous_file=prev_seg_name,
                max_chunk_bytes=max_chunk_bytes,
            )
        except (BackupError, OSError) as exc:
            result.reason = f"backup failed: {exc}"
            return result

    # Minimal 1-line checkpoint prefix required on archived segments >= 2 by
    # the runtime's linked-journal reader.
    seg_checkpoint_start_bytes = _mark_checkpoint(session_start_raw)

    # ------------------------------------------------------------------
    # Pass 2: stream bounded archived segments + compact live head
    # ------------------------------------------------------------------
    tmp_files: list[Path] = []
    moved_segments: list[Path] = []
    committed_segments: list[tuple[Path, Path, SegmentInfo]] = []
    head_replay_lines: list[bytes] = []
    dropped_unknown = 0

    current_seg_num = base_seg_num + 1
    prev_file_for_seg: str | None = prev_seg_name
    prev_last_id: str | None = (
        _read_last_event_id(session_dir / prev_seg_name) if prev_seg_name else None
    )

    seg_fh = None
    seg_tmp: Path | None = None
    seg_final: Path | None = None
    seg_bytes = 0
    seg_orig_lines = 0
    seg_total_lines = 0
    seg_last_id: str | None = prev_last_id
    last_raw_in_seg: bytes | None = None
    link_ts = _utc_now_iso()

    def _maybe_extract_id(raw: bytes | None) -> str | None:
        if not raw or b'"id"' not in raw:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        if isinstance(obj, dict):
            ev_id = obj.get("id")
            if isinstance(ev_id, str):
                return ev_id
        return None

    def _open_new_segment() -> None:
        nonlocal seg_fh, seg_tmp, seg_final, seg_bytes, seg_orig_lines, seg_total_lines
        nonlocal last_raw_in_seg
        seg_name = f"events.{current_seg_num}.jsonl"
        seg_final = session_dir / seg_name
        seg_tmp = session_dir / f".{seg_name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        tmp_files.append(seg_tmp)
        seg_fh = open(seg_tmp, "wb")
        seg_bytes = 0
        seg_orig_lines = 0
        seg_total_lines = 0
        last_raw_in_seg = None
        if current_seg_num >= 2:
            assert prev_file_for_seg is not None
            link_bytes = _make_journal_link_line(
                session_id=session_id,
                previous_file=prev_file_for_seg,
                parent_id=prev_last_id,
                timestamp=link_ts,
            )
            seg_fh.write(link_bytes)
            seg_fh.write(seg_checkpoint_start_bytes)
            seg_bytes += len(link_bytes) + len(seg_checkpoint_start_bytes)
            seg_total_lines += 2

    def _close_current_segment() -> None:
        nonlocal seg_fh, seg_tmp, seg_final, current_seg_num
        nonlocal prev_file_for_seg, prev_last_id, seg_last_id, last_raw_in_seg
        if seg_fh is None:
            return
        seg_fh.flush()
        os.fsync(seg_fh.fileno())
        seg_fh.close()
        assert seg_tmp is not None and seg_final is not None
        extracted = _maybe_extract_id(last_raw_in_seg)
        if extracted:
            seg_last_id = extracted
        info = SegmentInfo(
            name=seg_final.name,
            bytes=seg_bytes,
            original_lines=seg_orig_lines,
            total_lines=seg_total_lines,
            previous_file=prev_file_for_seg if current_seg_num >= 2 else None,
        )
        committed_segments.append((seg_tmp, seg_final, info))
        prev_file_for_seg = seg_final.name
        prev_last_id = seg_last_id
        current_seg_num += 1
        seg_fh = None
        seg_tmp = None
        seg_final = None
        last_raw_in_seg = None

    try:
        with open(events_path, "rb") as src:
            for idx, raw in enumerate(src):
                if idx >= prefix_lines:
                    if seg_fh is None:
                        _open_new_segment()
                    elif seg_orig_lines > 0 and (seg_bytes + len(raw)) > max_chunk_bytes:
                        _close_current_segment()
                        _open_new_segment()
                    assert seg_fh is not None
                    seg_fh.write(raw)
                    seg_bytes += len(raw)
                    seg_orig_lines += 1
                    seg_total_lines += 1
                    last_raw_in_seg = raw

                if idx in selected_header_indices or idx >= boundary_idx:
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    t = ev.get("type")
                    if not _is_checkpoint_eligible_event(ev, drop_noise=drop_noise_in_head):
                        if t not in HEAD_REPLAY_NOISE_TYPES and t != "session.journal_link":
                            dropped_unknown += 1
                        continue
                    ev["checkpoint"] = True
                    head_replay_lines.append(
                        (json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
                            "utf-8"
                        )
                    )

        _close_current_segment()
        result.dropped_unknown_in_head = dropped_unknown

        if not head_replay_lines or json.loads(head_replay_lines[0]).get("type") != "session.start":
            head_replay_lines.insert(0, seg_checkpoint_start_bytes)

        if not committed_segments:
            raise RuntimeError("no archived segments produced")
        last_seg_name = committed_segments[-1][2].name
        head_link_bytes = _make_journal_link_line(
            session_id=session_id,
            previous_file=last_seg_name,
            parent_id=prev_last_id,
            timestamp=_utc_now_iso(),
        )

        head_tmp = session_dir / f".events.jsonl.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        tmp_files.append(head_tmp)
        head_bytes = 0
        with open(head_tmp, "wb") as hfh:
            hfh.write(head_link_bytes)
            head_bytes += len(head_link_bytes)
            for rline in head_replay_lines:
                hfh.write(rline)
                head_bytes += len(rline)
            hfh.flush()
            os.fsync(hfh.fileno())

        # Re-check idle and unchanged source file right before commit.
        in_use_now = session_in_use(session_dir)
        if in_use_now:
            raise RuntimeError(f"session became active during chunking ({in_use_now})")
        st_now = events_path.stat()
        if st_now.st_size != st.st_size or st_now.st_mtime_ns != st.st_mtime_ns:
            raise RuntimeError("events.jsonl changed while chunking; aborting commit")

        for seg_tmp_path, seg_final_path, _ in committed_segments:
            if seg_final_path.exists():
                raise RuntimeError(f"refusing to overwrite existing segment {seg_final_path.name}")
            os.replace(seg_tmp_path, seg_final_path)
            moved_segments.append(seg_final_path)

        os.replace(head_tmp, events_path)
    except BaseException as exc:
        if seg_fh is not None:
            try:
                seg_fh.close()
            except OSError:
                pass
        for p in moved_segments:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        for p in tmp_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        result.reason = str(exc)
        return result

    result.segments = [info for _, _, info in committed_segments]
    result.final_bytes = head_bytes
    result.new_head_lines = 1 + len(head_replay_lines)

    if verify:
        sha_after = hashlib.sha256()
        count_after = 0
        for _, seg_final_path, info in committed_segments:
            skip = 2 if info.previous_file is not None else 0
            with open(seg_final_path, "rb") as sfh:
                for i, raw in enumerate(sfh):
                    if i < skip:
                        continue
                    sha_after.update(raw)
                    count_after += 1
        result.verified_conservation = (
            sha_after.hexdigest() == sha_before.hexdigest()
            and count_after == new_history_lines
        )
        if not result.verified_conservation:
            result.reason = (
                f"conservation mismatch: lines {count_after} vs {new_history_lines}"
            )
            return result

    result.status = "chunked"
    return result


def chunk_inactive_sessions(
    session_state_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    fallback_tail_bytes: int = DEFAULT_FALLBACK_TAIL_BYTES,
    drop_noise_in_head: bool = True,
    backup_root: Path | None = None,
    session_ids: list[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    verify: bool = True,
    verbose: bool = False,
) -> ChunkSummary:
    """Scan ``session_state_dir`` and chunk oversized idle ``events.jsonl`` logs."""
    summary = ChunkSummary(
        threshold_bytes=threshold_bytes,
        max_chunk_bytes=max_chunk_bytes,
        dry_run=dry_run,
        backup_root=str(backup_root) if backup_root is not None else None,
    )
    if not session_state_dir.is_dir():
        return summary

    wanted = set(session_ids) if session_ids else None
    entries: list[tuple[int, Path]] = []
    for child in session_state_dir.iterdir():
        if not child.is_dir():
            continue
        if wanted is not None and child.name not in wanted:
            continue
        events_path = child / journal_chain.HEAD_SEGMENT
        if not events_path.exists():
            continue
        summary.scanned += 1
        try:
            size = events_path.stat().st_size
        except OSError:
            continue
        if size < threshold_bytes:
            summary.skipped_small += 1
            continue
        entries.append((size, child))

    # Process largest oversized sessions first.
    entries.sort(key=lambda item: (-item[0], item[1].name))
    if limit is not None:
        entries = entries[:limit]

    for _, session_dir in entries:
        if verbose:
            print(f"session-sync chunk-events: processing {session_dir.name}...", file=sys.stderr)
        res = chunk_session(
            session_dir,
            threshold_bytes=threshold_bytes,
            max_chunk_bytes=max_chunk_bytes,
            min_idle_seconds=min_idle_seconds,
            fallback_tail_bytes=fallback_tail_bytes,
            drop_noise_in_head=drop_noise_in_head,
            backup_root=backup_root,
            dry_run=dry_run,
            verify=verify,
        )
        if res.status == "skipped" and res.reason != "below-threshold":
            summary.skipped_active += 1
        else:
            summary.candidates += 1
        summary.results.append(res)
        if res.status == "chunked":
            summary.chunked += 1
            summary.bytes_before += res.original_bytes
            summary.bytes_after += res.final_bytes or 0
            if res.backup is not None:
                summary.backup_bytes += res.backup.compressed_bytes
        elif res.status == "failed":
            summary.failed.append(f"{res.session_id}: {res.reason}")

    return summary
