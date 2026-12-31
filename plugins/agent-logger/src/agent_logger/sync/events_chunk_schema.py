"""Schema classification and framing helpers for offline ``events.jsonl`` chunking.

Mirrors the runtime's persisted session-event classifier (``Keep`` vs ``Skip``)
so every record written into a standalone ``"checkpoint": true`` prefix is
accepted on resume, while 100% of original lines remain verbatim in archived
``events.<n>.jsonl`` segments.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_prune import _event_is_child_owned

_ASSET_ID_RE = re.compile(rb'"assetId"\s*:\s*"([^"]+)"')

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

# Root state-bearing event types where the latest pre-boundary occurrence is
# retained in the standalone checkpoint prefix.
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
        "session.todos_changed",
        "session.memory_changed",
        "session.tool_baseline",
        "session.session_limits_changed",
        "session.response_limits_changed",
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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def skill_content_id(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def make_journal_link_line(
    session_id: str,
    previous_file: str,
    parent_id: str | None,
    timestamp: str | None = None,
) -> bytes:
    rec = {
        "id": str(uuid.uuid4()),
        "timestamp": timestamp or utc_now_iso(),
        "parentId": parent_id,
        "type": "session.journal_link",
        "data": {
            "version": 1,
            "sessionId": session_id,
            "previousFile": previous_file,
        },
    }
    return (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def mark_checkpoint(raw_line: bytes) -> bytes:
    obj = json.loads(raw_line)
    if not isinstance(obj, dict):
        return raw_line
    obj["checkpoint"] = True
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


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


def is_checkpoint_eligible_event(ev: dict[str, Any], *, drop_noise: bool) -> bool:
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


def parse_existing_prefix(events_path: Path) -> tuple[str | None, int]:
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


def read_last_event_id(path: Path) -> str | None:
    size = path.stat().st_size
    if size == 0:
        return None
    window = min(size, 256 * 1024)
    while True:
        with open(path, "rb") as fh:
            fh.seek(size - window)
            data = fh.read()
        lines = data.splitlines()
        # If we started mid-file, line 0 may be a truncated fragment unless window == size.
        candidates = lines if window >= size else lines[1:]
        for raw in reversed(candidates):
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
        if window >= size:
            return None
        window = min(size, window * 4)


def extract_event_id(raw: bytes | None) -> str | None:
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


def scan_fallback_tail_metadata(
    events_path: Path,
    boundary_idx: int,
    prefix_lines: int,
) -> tuple[
    dict[tuple[str, str | None], int],
    dict[str, int],
    set[str],
    set[str],
    set[str],
    list[int],
]:
    """Bounded helper used only when ``fallback_tail_bytes`` selects the boundary."""
    latest_state: dict[tuple[str, str | None], int] = {}
    latest_accounting: dict[str, int] = {}
    active_schedules: dict[str, int] = {}
    tail_has_accounting: set[str] = set()
    tail_skill_refs: set[str] = set()
    tail_asset_refs: set[str] = set()

    with open(events_path, "rb") as fh:
        for idx, raw in enumerate(fh):
            if idx == 0 and prefix_lines > 0:
                continue
            if idx < boundary_idx:
                if (
                    b'"session.' not in raw
                    and b'"system.message"' not in raw
                    and b'"instruction.update"' not in raw
                ):
                    continue
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(parsed, dict) or _event_is_child_owned(parsed):
                    continue
                t = parsed.get("type")
                raw_data = parsed.get("data")
                data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                if t == "instruction.update":
                    iname = data.get("name")
                    latest_state[(t, iname if isinstance(iname, str) else None)] = idx
                elif t == "system.message":
                    role = data.get("role")
                    sname = data.get("name")
                    latest_state[(t, f"{role or 'system'}:{sname or ''}")] = idx
                elif t in LATEST_STATE_TYPES:
                    latest_state[(t, None)] = idx
                elif t in FALLBACK_ACCOUNTING_TYPES:
                    latest_accounting[t] = idx
                elif t in (
                    "session.schedule_created",
                    "session.schedule_cancelled",
                    "session.schedule_rearmed",
                ):
                    sched_key = str(data.get("scheduleId") or data.get("id") or idx)
                    if t == "session.schedule_cancelled":
                        active_schedules.pop(sched_key, None)
                    else:
                        active_schedules[sched_key] = idx
            else:
                if b'"assetId"' in raw and b'"session.binary_asset"' not in raw:
                    for m in _ASSET_ID_RE.finditer(raw):
                        tail_asset_refs.add(m.group(1).decode("utf-8", errors="ignore"))
                if b'"session.' in raw or b'"skill.' in raw:
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    t = parsed.get("type")
                    raw_data = parsed.get("data")
                    data = raw_data if isinstance(raw_data, dict) else {}
                    if t in FALLBACK_ACCOUNTING_TYPES and not _event_is_child_owned(parsed):
                        tail_has_accounting.add(t)
                    elif t in ("skill.invoked_ref", "skill.context_delivered_ref"):
                        ref_cid = data.get("contentId")
                        if isinstance(ref_cid, str):
                            tail_skill_refs.add(ref_cid)

    return (
        latest_state,
        latest_accounting,
        tail_has_accounting,
        tail_skill_refs,
        tail_asset_refs,
        list(active_schedules.values()),
    )


def resolve_prior_chunk_anchors(
    session_dir: Path,
    missing_skills: set[str],
    missing_assets: set[str],
) -> tuple[list[bytes], set[str], set[str]]:
    """Locate missing inline skill bodies and binary assets from prior archived chunks.

    Returns ``(checkpoint_anchor_lines, still_missing_skills, still_missing_assets)``
    in chronological order so they can be inserted right after ``session.start`` in
    the new standalone head.
    """
    remaining_skills = set(missing_skills)
    remaining_assets = set(missing_assets)
    anchors: list[bytes] = []
    if not remaining_skills and not remaining_assets:
        return anchors, remaining_skills, remaining_assets

    for line in journal_chain.iter_session_history(session_dir):
        if not remaining_skills and not remaining_assets:
            break
        if '"skill.' not in line and '"session.binary_asset"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        t = obj.get("type")
        raw_data = obj.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        matched = False
        if remaining_skills and t in ("skill.invoked", "skill.context_delivered"):
            content = data.get("content")
            if isinstance(content, str):
                cid = skill_content_id(content)
                if cid in remaining_skills:
                    remaining_skills.remove(cid)
                    matched = True
        elif remaining_assets and t == "session.binary_asset":
            aid = data.get("assetId")
            if isinstance(aid, str) and aid in remaining_assets:
                remaining_assets.remove(aid)
                matched = True
        if matched and is_checkpoint_eligible_event(obj, drop_noise=False):
            obj["checkpoint"] = True
            anchors.append(
                (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
            )

    return anchors, remaining_skills, remaining_assets
