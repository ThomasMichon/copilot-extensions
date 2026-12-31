"""Pure translation from Copilot extension SDK events into bridge events."""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from .federation_wire import sanitize_represented_event
from .live_memory_bounds import (
    bound_raw_input as _bound_raw_input,
    bound_text as _text,
)

# Process-local salt for non-authorizing observation correlation keys.
# Cannot be inverted or replayed as a native requestId by any remote viewer.
_OBSERVATION_SALT = os.urandom(16)


def _permission_observation_key(request_id: Any) -> str | None:
    if not isinstance(request_id, str) or not request_id:
        return None
    digest = hashlib.blake2b(
        request_id.encode("utf-8"), key=_OBSERVATION_SALT, digest_size=12
    ).hexdigest()
    return f"obs:{digest}"

# The body is literal (only attribute values are escaped), so it can itself
# contain "</agent-message>": read through the *final* closing tag.
_ENVELOPE = re.compile(r"<agent-message\b([^>]*)>\s*(.*)\s*</agent-message>", re.S)
_ENVELOPE_ATTR = re.compile(r'([a-z][a-z-]*)="([^"]*)"')
#: Longest relayed message text carried on a represented ``user_message``.
_RELAY_BODY_MAX = 8000


def _unescape_attr(value: str) -> str:
    """Undo the extension's ``escAttr`` (``&``, ``"``, ``<``, ``>``)."""
    return (value.replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&amp;", "&"))


def _relayed(d: dict[str, Any]) -> dict[str, Any]:
    """What a message delivered through this bridge said, and who sent it.

    The live extension delivers an inbox message as an attributed turn: the
    Native visible ``content`` is an attributed preview (or only its header
    in older sessions). The full ``transformedContent`` envelope remains the
    source of relay text and metadata for viewers.
    Only bridge deliveries (``source == "agent-bridge"``) are read; anything
    else returns ``{}``.
    """
    if d.get("source") != "agent-bridge":
        return {}
    m = _ENVELOPE.search(str(d.get("transformedContent") or ""))
    if not m:
        return {}
    body = m.group(2).strip()
    out: dict[str, Any] = {
        "relay_body": body if len(body) <= _RELAY_BODY_MAX else body[:_RELAY_BODY_MAX] + "\u2026"
    }
    attrs = {k: _unescape_attr(v) for k, v in _ENVELOPE_ATTR.findall(m.group(1))}
    if attrs.get("from"):
        out["relay_from"] = attrs["from"]
    # The extension omits ``kind`` for an ordinary prompt.
    out["relay_kind"] = attrs.get("kind") or "prompt"
    if attrs.get("msg-id", "").isdigit():
        out["relay_message_id"] = int(attrs["msg-id"])
    return out


def translate_sdk_event(
    sdk_type: str, data: dict[str, Any] | None
) -> list[tuple[str, dict[str, Any]]]:
    """Map one Copilot extension SDK ``SessionEvent`` to bridge event(s).

    Returns a list of ``(event_type, data)`` pairs in the bridge's existing
    event vocabulary (the same one the ACP path emits, so NF's SSE consumer
    needs no new grammar). Unknown or intentionally-dropped SDK event types
    return ``[]``. Pure and side-effect free -- unit-testable in isolation.

    Reduced-fidelity by design: streaming deltas (``assistant.message_delta`` /
    ``assistant.streaming_delta``) are dropped in favor of the final
    ``assistant.message``; plan operations and most session-level events are
    omitted. Represented ``permission.requested`` and ``permission.completed``
    events carry **no** ``requestId`` -- the two-writer safety boundary.
    """
    d = data or {}
    raw_agent_id = d.get("agentId")
    agent_id = raw_agent_id if isinstance(raw_agent_id, str) and raw_agent_id else None
    raw_parent_id = d.get("parentToolCallId")
    parent_tool_call_id = (
        raw_parent_id if isinstance(raw_parent_id, str) and raw_parent_id else None
    )

    def _out(payload: dict[str, Any]) -> dict[str, Any]:
        if agent_id:
            payload = {**payload, "agent_id": agent_id}
        if parent_tool_call_id:
            payload = {**payload, "parent_tool_call_id": parent_tool_call_id}
        return payload

    if sdk_type == "user.message":
        content = _text(d.get("content"))
        if content is None:
            return []
        return [("user_message", _out({"content": content, **_relayed(d)}))]

    if sdk_type == "assistant.message":
        content = _text(d.get("content"))
        if content is None:
            return []
        return [("agent_message", _out({"text": content}))]

    if sdk_type == "assistant.reasoning":
        content = _text(d.get("content"))
        if content is None:
            return []
        return [("agent_thought", _out({"text": content}))]

    if sdk_type in {"elicitation.requested", "user_input.requested"}:
        request_id = _text(d.get("requestId"))
        if request_id is None:
            return []
        return [("ask_user_request", _out({
            "request_id": request_id,
            "request_family": sdk_type.split(".")[0],
            "tool_call_id": d.get("toolCallId"),
            "message": d.get("message") or d.get("question"),
            "requested_schema": d.get("requestedSchema"),
            "choices": d.get("choices"),
            "read_only": True,
        }))]

    if sdk_type in {"elicitation.completed", "user_input.completed"}:
        request_id = _text(d.get("requestId"))
        if request_id is None:
            return []
        return [("ask_user_resolved", _out({
            "request_id": request_id, "request_family": sdk_type.split(".")[0],
        }))]

    if sdk_type == "tool.execution_start":
        tool_call_id = d.get("toolCallId")
        if not tool_call_id:
            return []
        name = d.get("toolName") or "tool"
        if name == "ask_user":
            args = d.get("arguments")
            args = args if isinstance(args, dict) else {}
            return [(
                "ask_user_request",
                _out({
                    "tool_call_id": tool_call_id,
                    "message": _text(args.get("message")),
                    "requested_schema": args.get("requestedSchema"),
                    "read_only": True,
                }),
            )]
        return [(
            "tool_call_start",
            _out({
                "tool_call_id": tool_call_id,
                "title": name,
                "kind": name,
                "raw_input": _bound_raw_input(d.get("arguments")),
            }),
        )]

    if sdk_type == "tool.execution_complete":
        tool_call_id = d.get("toolCallId")
        if not tool_call_id:
            return []
        success = bool(d.get("success"))
        status = "completed" if success else "failed"
        tool_content: list[str] = []
        result = d.get("result")
        if isinstance(result, dict):
            text = _text(result.get("detailedContent")) or _text(
                result.get("content")
            )
            if text is not None:
                tool_content.append(text)
        if not success:
            err = d.get("error")
            if isinstance(err, dict):
                msg = _text(err.get("message"))
                if msg is not None:
                    tool_content.append(msg)
        return [(
            "tool_call_update",
            _out({
                "tool_call_id": tool_call_id,
                "status": status,
                "content": tool_content,
                "raw_output": None,
            }),
        )]

    if sdk_type == "assistant.usage":
        model = d.get("model")
        if not model:
            return []
        return [(
            "usage_update",
            _out({
                "input_tokens": d.get("inputTokens"),
                "output_tokens": d.get("outputTokens"),
                "model": model,
                "context_size": None,
                "context_used": None,
            }),
        )]

    if sdk_type == "session.usage_info":
        current = d.get("currentTokens")
        limit = d.get("tokenLimit")
        if current is None and limit is None:
            return []
        return [(
            "usage_update",
            _out({
                "input_tokens": None,
                "output_tokens": None,
                "model": None,
                "context_size": limit,
                "context_used": current,
            }),
        )]

    if sdk_type == "session.compaction_start":
        start = {
            "conversation_tokens": d.get("conversationTokens"),
            "system_tokens": d.get("systemTokens"),
        }
        for original, represented in (
            ("currentTokens", "current_tokens"),
            ("tokenLimit", "token_limit"),
            ("compactionAttemptId", "compaction_attempt_id"),
            ("model", "model"),
            ("switchTargetModel", "switch_target_model"),
            ("targetPromptTokenLimit", "target_prompt_token_limit"),
            ("execution", "execution"),
            ("trigger", "trigger"),
            ("toolDefinitionsTokens", "tool_definitions_tokens"),
        ):
            if original in d:
                start[represented] = d[original]
        return [("compaction_start", _out(start))]

    if sdk_type == "session.compaction_complete":
        return [(
            "compaction_complete",
            _out({
                "success": bool(d.get("success")),
                "tokens_removed": d.get("tokensRemoved"),
                "post_compaction_tokens": d.get("postCompactionTokens"),
            }),
        )]

    if sdk_type == "assistant.turn_end":
        return [("turn_complete", _out({"stop_reason": None}))]

    if sdk_type == "abort":
        abort_payload: dict[str, Any] = {"stop_reason": "cancelled"}
        reason = _text(d.get("reason"))
        if reason is not None:
            abort_payload["reason"] = reason
        return [("turn_complete", _out(abort_payload))]

    if sdk_type == "session.autopilot_stopped":
        stopped_payload: dict[str, Any] = {"stop_reason": "autopilot_stopped"}
        reason = _text(d.get("reason"))
        if reason is not None:
            stopped_payload["reason"] = reason
        return [("autopilot_stopped", _out(stopped_payload))]

    if sdk_type == "session.error":
        message = _text(d.get("message")) or _text(d.get("errorType")) or "session error"
        err_payload: dict[str, Any] = {"message": message}
        error_type = _text(d.get("errorType"))
        if error_type is not None:
            err_payload["error_type"] = error_type
        return [("error", _out(err_payload))]

    if sdk_type == "permission.requested":
        # READ-ONLY: deliberately omit ``requestId`` so a remote viewer cannot
        # respond -- approval stays with the human at the terminal. This is the
        # load-bearing two-writer safety line for the read path.
        req = d.get("permissionRequest")
        payload: dict[str, Any] = {"read_only": True}
        if isinstance(req, dict):
            for key in ("kind", "intention", "fullCommandText", "toolCallId"):
                if req.get(key) is not None:
                    payload[key] = req[key]
        obs_key = _permission_observation_key(d.get("requestId"))
        if obs_key is not None:
            payload["observation_key"] = obs_key
        return [("permission_request", sanitize_represented_event("permission_request", _out(payload)))]

    if sdk_type == "permission.completed":
        # READ-ONLY resolution signal: deliberately omit ``requestId`` while
        # allowing viewers and snapshots to clear the exact open permission prompt.
        resolved_payload: dict[str, Any] = {"read_only": True}
        result = d.get("result")
        if isinstance(result, dict):
            outcome = _text(result.get("kind"))
            if outcome is not None:
                resolved_payload["outcome"] = outcome
        req = d.get("permissionRequest")
        tool_call_id = d.get("toolCallId") or (
            req.get("toolCallId") if isinstance(req, dict) else None
        )
        if isinstance(tool_call_id, str) and tool_call_id:
            resolved_payload["tool_call_id"] = tool_call_id
        obs_key = _permission_observation_key(d.get("requestId"))
        if obs_key is not None:
            resolved_payload["observation_key"] = obs_key
        return [("permission_resolved", sanitize_represented_event("permission_resolved", _out(resolved_payload)))]

    # Everything else is intentionally not represented (reduced fidelity).
    return []
