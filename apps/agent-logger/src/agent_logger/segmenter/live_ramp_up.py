"""Bounded, cursor-neutral live session digest for remote/local ramp-up.

Reads a live or dormant session's event history (across rotated journal
segments via :mod:`agent_logger.journal_chain`) and checkpoint files read-only
without writing an ephemeral digest directory or mutating cursors.
Designed for supervising coordinators and bounded sub-agents that need to audit
an active session incrementally via::

    ramp-up-session --machine <host> --session <uuid> --live \\
        --since <cursor-or-timestamp> --max-chars <N> --json
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger.journal_chain import iter_session_history
from agent_logger.secret_patterns import redact
from agent_logger.segmenter.digest import read_workspace
from agent_logger.segmenter.turn_stream import SKIP_TOOL_NAMES, strip_system_tags

DEFAULT_LIVE_MAX_CHARS = 8000
MIN_LIVE_MAX_CHARS = 256
_MAX_WINDOW_TURNS = 32
_MAX_ASSISTANT_PER_TURN = 16
_MAX_TOOLS_PER_TURN = 32
_MAX_SEEN_TOOLS = 256

_PR_RE = re.compile(
    r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+))"
    r"|(?:pulls?/(\d+))"
    r"|(?:\bPR\s*#(\d+)\b)",
    re.IGNORECASE,
)


def _redact_value(value: Any) -> Any:
    """Recursively redact every string inside structured JSON-like data."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {
            (redact(k) if isinstance(k, str) else k): _redact_value(v)
            for k, v in value.items()
        }
    return value


def _extract_pr_refs(text: str, seen: set[str], out: list[str]) -> None:
    if len(out) >= 20:
        return
    for match in _PR_RE.finditer(text):
        repo, repo_num, url_num, bare_num = match.groups()
        if repo and repo_num:
            ref = f"{repo}#{repo_num}"
        elif url_num:
            ref = f"#{url_num}"
        elif bare_num:
            ref = f"#{bare_num}"
        else:
            continue
        key = ref.lower()
        if key not in seen:
            seen.add(key)
            out.append(ref)
            if len(out) >= 20:
                return


def _extract_ask_user_payload(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {"message": redact(str(arguments)), "options": [], "defaults": {}}
    raw_msg = arguments.get("message")
    if raw_msg is None:
        raw_msg = arguments.get("question", "")
    message = redact(str(raw_msg))
    schema = arguments.get("requestedSchema")
    options: list[dict[str, Any]] = []
    defaults: dict[str, Any] = {}
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            for field_name, spec in props.items():
                if not isinstance(spec, dict):
                    continue
                safe_name = redact(str(field_name))
                if "default" in spec:
                    defaults[safe_name] = _redact_value(spec["default"])
                field_opts: list[Any] = []
                if isinstance(spec.get("enum"), list):
                    field_opts = [_redact_value(x) for x in spec["enum"]]
                elif isinstance(spec.get("oneOf"), list):
                    field_opts = [
                        {
                            "value": _redact_value(item.get("const")),
                            "title": _redact_value(item.get("title")),
                        }
                        for item in spec["oneOf"]
                        if isinstance(item, dict)
                    ]
                options.append(
                    {
                        "field": safe_name,
                        "title": _redact_value(spec.get("title", safe_name)),
                        "type": _redact_value(spec.get("type", "string")),
                        "choices": field_opts,
                    }
                )
    elif isinstance(arguments.get("choices"), list):
        options.append(
            {
                "field": "choice",
                "title": "Choice",
                "type": "string",
                "choices": [_redact_value(c) for c in arguments["choices"]],
            }
        )
        if "default" in arguments:
            defaults["choice"] = _redact_value(arguments["default"])
    return {
        "message": message,
        "options": options,
        "defaults": defaults,
    }


def _parse_iso_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_since(since: str | None) -> tuple[int, datetime | None]:
    """Parse a cursor token (``line:<N>``) or ISO-8601 timestamp."""
    if not since:
        return 0, None
    raw = since.strip()
    if raw.startswith("line:"):
        try:
            line_num = int(raw.split(":", 1)[1])
        except ValueError as exc:
            raise ValueError(f"invalid line cursor: {since!r}") from exc
        if line_num < 0:
            raise ValueError(f"line cursor must be >= 0: {since!r}")
        return line_num, None
    ts_str = raw.split(":", 1)[1].strip() if raw.startswith("ts:") else raw
    parsed = _parse_iso_dt(ts_str)
    if parsed is None:
        raise ValueError(f"invalid ISO-8601 timestamp cursor: {since!r}")
    return 0, parsed


def _read_checkpoint_delta(session_dir: Path, max_chars: int) -> dict[str, Any] | None:
    direct = session_dir / "checkpoint.md"
    if direct.is_file():
        try:
            content = redact(direct.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            content = ""
        if content:
            trimmed = len(content) > max_chars
            return {
                "source": "checkpoint.md",
                "truncated": trimmed,
                "content": content[:max_chars],
            }
    cp_dir = session_dir / "checkpoints"
    if cp_dir.is_dir():
        candidates = sorted(
            f for f in cp_dir.iterdir() if f.is_file() and f.suffix == ".md" and f.name != "index.md"
        )
        if candidates:
            latest_file = candidates[-1]
            try:
                content = redact(latest_file.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                content = ""
            if content:
                trimmed = len(content) > max_chars
                return {
                    "source": f"checkpoints/{latest_file.name}",
                    "truncated": trimmed,
                    "content": content[:max_chars],
                }
    return None


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 16:
        return text[:limit]
    return text[: limit - 15] + "...[truncated]"


class _PendingPromptTracker:
    """Correlate ask_user tool requests and elicitation events to one prompt."""

    def __init__(self) -> None:
        self._prompts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._alias_to_key: dict[str, str] = {}

    def record_tool_ask(self, tool_call_id: str, payload: dict[str, Any], timestamp: str) -> None:
        key = self._alias_to_key.get(tool_call_id, tool_call_id)
        entry = {
            **payload,
            "tool_call_id": tool_call_id,
            "request_id": self._prompts.get(key, {}).get("request_id"),
            "timestamp": timestamp,
        }
        self._prompts[key] = entry
        self._alias_to_key[tool_call_id] = key

    def record_elicitation(
        self,
        request_id: str,
        tool_call_id: str | None,
        payload: dict[str, Any],
        timestamp: str,
    ) -> None:
        key: str | None = None
        if tool_call_id:
            # Explicit tool IDs must stay isolated from unrelated open prompts.
            key = self._alias_to_key.get(tool_call_id)
        elif request_id in self._alias_to_key:
            key = self._alias_to_key[request_id]
        else:
            # Heuristic correlation applies only when no explicit tool ID was given.
            unbound = [
                k for k, v in self._prompts.items() if not v.get("request_id")
            ]
            for cand in unbound:
                if self._prompts[cand].get("message") == payload.get("message"):
                    key = cand
                    break
            if key is None and len(unbound) == 1:
                key = unbound[0]

        if key is None:
            key = tool_call_id or request_id
            entry = {
                **payload,
                "tool_call_id": tool_call_id or request_id,
                "request_id": request_id,
                "timestamp": timestamp,
            }
            self._prompts[key] = entry
        else:
            existing = self._prompts[key]
            old_rid = existing.get("request_id")
            if isinstance(old_rid, str) and old_rid and old_rid != request_id:
                self._alias_to_key.pop(old_rid, None)
            existing["request_id"] = request_id
            if payload.get("message"):
                existing["message"] = payload["message"]
            if payload.get("options"):
                existing["options"] = payload["options"]
            if payload.get("defaults"):
                existing["defaults"] = payload["defaults"]
        self._alias_to_key[request_id] = key
        if tool_call_id:
            self._alias_to_key[tool_call_id] = key

    def complete(self, ref_id: str) -> None:
        key = self._alias_to_key.get(ref_id)
        if key is None:
            return
        self._prompts.pop(key, None)
        for alias in [a for a, k in self._alias_to_key.items() if k == key]:
            self._alias_to_key.pop(alias, None)

    def clear_all(self) -> None:
        self._prompts.clear()
        self._alias_to_key.clear()

    def pending(self) -> list[dict[str, Any]]:
        return list(self._prompts.values())


def _is_subagent(evt: dict[str, Any], data: dict[str, Any]) -> bool:
    return bool(evt.get("agentId") or data.get("agentId") or data.get("parentToolCallId"))


def _finalize_turn(turn: dict[str, Any]) -> dict[str, Any]:
    out = dict(turn)
    if isinstance(out.get("assistant"), deque):
        out["assistant"] = list(out["assistant"])
    if isinstance(out.get("tools"), deque):
        out["tools"] = list(out["tools"])
    return out


def _append_turn(
    window: deque[dict[str, Any]],
    turn: dict[str, Any],
    evicted_counter: list[int],
) -> None:
    if len(window) == window.maxlen:
        evicted_counter[0] += 1
    window.append(_finalize_turn(turn))


def build_live_digest(
    session_dir: Path,
    *,
    machine: str,
    since: str | None = None,
    max_chars: int = DEFAULT_LIVE_MAX_CHARS,
) -> dict[str, Any]:
    """Read a live session incrementally without mutating state or writing files."""
    if max_chars < MIN_LIVE_MAX_CHARS:
        raise ValueError(f"--max-chars must be >= {MIN_LIVE_MAX_CHARS}")

    since_line, since_dt = _parse_since(since)
    workspace = read_workspace(session_dir)

    turns_window: deque[dict[str, Any]] = deque(maxlen=_MAX_WINDOW_TURNS)
    evicted_during_scan = [0]
    current_turn: dict[str, Any] | None = None
    prompts = _PendingPromptTracker()
    seen_tools: OrderedDict[str, str] = OrderedDict()
    pr_seen: set[str] = set()
    active_prs: list[str] = []

    last_complete_line = 0
    last_timestamp = ""
    skipped_partial_tail = False
    malformed_lines = 0
    intra_turn_omitted = 0
    events_after_cursor = 0

    for line_no, raw_line in enumerate(iter_session_history(session_dir), start=1):
        stripped = raw_line.strip()
        if not stripped:
            last_complete_line = line_no
            continue
        try:
            evt = json.loads(stripped)
        except json.JSONDecodeError:
            if not raw_line.endswith("\n"):
                # Unterminated trailing line: live session may still be flushing.
                skipped_partial_tail = True
                break
            # Complete malformed line: skip so cursor and later events still advance.
            malformed_lines += 1
            last_complete_line = line_no
            continue
        if not isinstance(evt, dict):
            last_complete_line = line_no
            continue
        last_complete_line = line_no
        evt_type = str(evt.get("type", "") or "")
        data = evt.get("data", {}) if isinstance(evt.get("data"), dict) else {}
        timestamp = str(evt.get("timestamp", "") or "")
        evt_dt = _parse_iso_dt(timestamp) if timestamp else None
        if timestamp:
            last_timestamp = timestamp

        # Always track pending prompts and tool IDs across the whole stream so
        # post-cursor completions and already-open questions remain accurate.
        if evt_type == "assistant.message":
            for tr in data.get("toolRequests") or []:
                if not isinstance(tr, dict):
                    continue
                tname = str(tr.get("name", ""))
                cid = str(tr.get("toolCallId", "") or f"line-{line_no}")
                if tname and tname not in SKIP_TOOL_NAMES:
                    seen_tools[cid] = tname
                    if len(seen_tools) > _MAX_SEEN_TOOLS:
                        seen_tools.popitem(last=False)
                if tname == "ask_user":
                    prompts.record_tool_ask(
                        cid, _extract_ask_user_payload(tr.get("arguments")), timestamp
                    )
        elif evt_type == "tool.execution_start":
            tname = str(data.get("toolName", ""))
            cid = str(data.get("toolCallId", "") or f"line-{line_no}")
            if tname and tname not in SKIP_TOOL_NAMES:
                seen_tools[cid] = tname
                if len(seen_tools) > _MAX_SEEN_TOOLS:
                    seen_tools.popitem(last=False)
            if tname == "ask_user":
                prompts.record_tool_ask(
                    cid, _extract_ask_user_payload(data.get("arguments")), timestamp
                )
        elif evt_type == "tool.execution_complete":
            cid = str(data.get("toolCallId", ""))
            if cid:
                prompts.complete(cid)
        elif evt_type in ("elicitation.requested", "user_input.requested"):
            rid = str(data.get("requestId", "") or f"elicit-{line_no}")
            tcid_raw = data.get("toolCallId")
            tcid = str(tcid_raw) if tcid_raw else None
            prompts.record_elicitation(
                rid, tcid, _extract_ask_user_payload(data), timestamp
            )
        elif evt_type in ("elicitation.completed", "user_input.completed"):
            rid = str(data.get("requestId", ""))
            tcid_raw = data.get("toolCallId")
            if rid:
                prompts.complete(rid)
            if isinstance(tcid_raw, str) and tcid_raw:
                prompts.complete(tcid_raw)
        elif evt_type in ("abort", "session.idle", "assistant.idle"):
            if not _is_subagent(evt, data):
                prompts.clear_all()

        # Apply incremental cursor filter for turns/PRs.
        if since_line and line_no <= since_line:
            continue
        if since_dt is not None and evt_dt is not None and evt_dt <= since_dt:
            continue

        events_after_cursor += 1

        if evt_type == "user.message":
            if current_turn is not None:
                _append_turn(turns_window, current_turn, evicted_during_scan)
            text = redact(strip_system_tags(str(data.get("content", ""))))
            _extract_pr_refs(text, pr_seen, active_prs)
            current_turn = {
                "timestamp": timestamp,
                "user": _clip(text, 600),
                "assistant": deque(maxlen=_MAX_ASSISTANT_PER_TURN),
                "tools": deque(maxlen=_MAX_TOOLS_PER_TURN),
            }
        elif evt_type == "assistant.turn_start":
            if current_turn is None:
                current_turn = {
                    "timestamp": timestamp,
                    "user": "",
                    "assistant": deque(maxlen=_MAX_ASSISTANT_PER_TURN),
                    "tools": deque(maxlen=_MAX_TOOLS_PER_TURN),
                }
        elif evt_type == "assistant.message":
            if current_turn is None:
                current_turn = {
                    "timestamp": timestamp,
                    "user": "",
                    "assistant": deque(maxlen=_MAX_ASSISTANT_PER_TURN),
                    "tools": deque(maxlen=_MAX_TOOLS_PER_TURN),
                }
            content = str(data.get("content", "") or "").strip()
            if content:
                clean = redact(content)
                _extract_pr_refs(clean, pr_seen, active_prs)
                asst_q: deque[str] = current_turn["assistant"]
                if len(asst_q) == asst_q.maxlen:
                    intra_turn_omitted += 1
                asst_q.append(_clip(clean, 800))
            for tr in data.get("toolRequests") or []:
                if not isinstance(tr, dict):
                    continue
                tname = str(tr.get("name", ""))
                if not tname or tname in SKIP_TOOL_NAMES:
                    continue
                tools_q: deque[dict[str, Any]] = current_turn["tools"]
                if len(tools_q) == tools_q.maxlen:
                    intra_turn_omitted += 1
                tools_q.append(
                    {
                        "id": str(tr.get("toolCallId", "")),
                        "tool": tname,
                        "success": None,
                        "result": "",
                    }
                )
        elif evt_type == "tool.execution_complete":
            cid = str(data.get("toolCallId", ""))
            success = data.get("success", True)
            res_obj = data.get("result", {})
            res_text = (
                str(res_obj.get("content", ""))
                if isinstance(res_obj, dict)
                else str(res_obj)
            )
            clean_res = redact(res_text)
            _extract_pr_refs(clean_res, pr_seen, active_prs)
            if current_turn is None:
                current_turn = {
                    "timestamp": timestamp,
                    "user": "",
                    "assistant": deque(maxlen=_MAX_ASSISTANT_PER_TURN),
                    "tools": deque(maxlen=_MAX_TOOLS_PER_TURN),
                }
            tools_q2: deque[dict[str, Any]] = current_turn["tools"]
            matched = False
            for tc in tools_q2:
                if tc["id"] == cid:
                    tc["success"] = success
                    tc["result"] = _clip(clean_res, 300)
                    matched = True
                    break
            if not matched:
                # Preserve completions whose tool request preceded the cursor or was evicted.
                if len(tools_q2) == tools_q2.maxlen:
                    intra_turn_omitted += 1
                tools_q2.append(
                    {
                        "id": cid,
                        "tool": seen_tools.get(cid, str(data.get("toolName", "unknown"))),
                        "success": success,
                        "result": _clip(clean_res, 300),
                    }
                )

    if current_turn is not None:
        _append_turn(turns_window, current_turn, evicted_during_scan)

    cursor_reset = bool(since_line and since_line > last_complete_line)
    checkpoint_budget = min(1500, max(120, max_chars // 4))
    checkpoint_delta = _read_checkpoint_delta(session_dir, checkpoint_budget)

    return {
        "mode": "live",
        "machine": machine,
        "session_id": session_dir.name,
        "worktree": workspace.get("cwd", ""),
        "branch": workspace.get("branch", ""),
        "since": since,
        "cursor": f"line:{last_complete_line}",
        "cursor_reset": cursor_reset,
        "last_timestamp": last_timestamp,
        "events_after_cursor": events_after_cursor,
        "skipped_partial_tail": skipped_partial_tail,
        "malformed_lines": malformed_lines,
        "pending_input": prompts.pending(),
        "active_prs": active_prs,
        "checkpoint_delta": checkpoint_delta,
        "turns": list(turns_window),
        "truncated": bool(
            evicted_during_scan[0] > 0
            or intra_turn_omitted > 0
            or (checkpoint_delta and checkpoint_delta.get("truncated"))
        ),
        "omitted_turns": evicted_during_scan[0],
        "omitted_turn_items": intra_turn_omitted,
        "max_chars": max_chars,
    }


def render_live_digest_md(digest: dict[str, Any]) -> str:
    """Render a compact Markdown summary of a live digest."""
    lines = [
        f"# Live Session Digest (`{digest['session_id']}` on `{digest['machine']}`)",
        f"- **Cursor:** `{digest['cursor']}` (last_timestamp: {digest['last_timestamp'] or 'none'})",
        f"- **Worktree:** `{digest['worktree'] or 'unknown'}` (branch: `{digest['branch'] or 'unknown'}`)",
        f"- **Events since cursor:** {digest['events_after_cursor']} | **Turns returned:** {len(digest['turns'])} (omitted: {digest['omitted_turns']})",
    ]
    if digest.get("cursor_reset"):
        lines.append("- **Warning:** cursor exceeded available journal history (cursor reset).")
    if digest["active_prs"]:
        lines.append(f"- **Active PRs:** {', '.join(digest['active_prs'])}")
    if digest["pending_input"]:
        lines.append("\n## Pending Input")
        for item in digest["pending_input"]:
            lines.append(f"- **Message:** {item['message']}")
            if item.get("defaults"):
                lines.append(f"  - Defaults: `{json.dumps(item['defaults'])}`")
            if item.get("options"):
                lines.append(f"  - Options: `{json.dumps(item['options'])}`")
    if digest["checkpoint_delta"]:
        cp = digest["checkpoint_delta"]
        lines.append(f"\n## Checkpoint ({cp['source']})")
        lines.append(cp["content"])
    if digest["turns"]:
        lines.append("\n## Recent Turns")
        for idx, turn in enumerate(digest["turns"], start=1):
            lines.append(f"### Turn {idx} ({turn.get('timestamp') or 'unknown'})")
            if turn.get("user"):
                lines.append(f"- **User:** {turn['user']}")
            for msg in turn.get("assistant") or []:
                lines.append(f"- **Assistant:** {msg}")
            for tc in turn.get("tools") or []:
                status = (
                    "ok"
                    if tc.get("success") is True
                    else ("fail" if tc.get("success") is False else "running")
                )
                lines.append(f"- **Tool `{tc['tool']}`** ({status}): {tc.get('result', '')}")
    return "\n".join(lines)


def format_live_output(digest: dict[str, Any], *, as_json: bool) -> str:
    """Fit *digest* into ``digest['max_chars']`` against the exact emitted format."""
    max_chars = int(digest["max_chars"])
    payload = dict(digest)
    all_turns = list(payload.get("turns") or [])
    base_omitted = int(payload.get("omitted_turns", 0))

    def _render(candidate: dict[str, Any]) -> str:
        if as_json:
            return json.dumps(candidate, indent=2)
        return render_live_digest_md(candidate)

    # First keep as many newest turns as fit; then trim checkpoint and PR list
    # if needed so the final serialized string is strictly <= max_chars.
    kept_turns = list(all_turns)
    while kept_turns:
        payload["turns"] = kept_turns
        payload["omitted_turns"] = base_omitted + (len(all_turns) - len(kept_turns))
        payload["truncated"] = bool(
            digest.get("truncated") or payload["omitted_turns"] > base_omitted
        )
        rendered = _render(payload)
        if len(rendered) <= max_chars:
            return rendered
        kept_turns.pop(0)

    payload["turns"] = []
    payload["omitted_turns"] = base_omitted + len(all_turns)
    payload["truncated"] = bool(digest.get("truncated") or len(all_turns) > 0)
    rendered = _render(payload)
    if len(rendered) <= max_chars:
        return rendered

    if payload.get("checkpoint_delta") is not None:
        payload["checkpoint_delta"] = None
        payload["truncated"] = True
        rendered = _render(payload)
        if len(rendered) <= max_chars:
            return rendered

    if payload.get("active_prs"):
        payload["active_prs"] = []
        payload["truncated"] = True
        rendered = _render(payload)
        if len(rendered) <= max_chars:
            return rendered

    raise ValueError(
        f"required live digest envelope and verbatim pending_input ({len(rendered)} chars) "
        f"exceed --max-chars {max_chars}"
    )
