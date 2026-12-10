"""Bounded, cursor-neutral live session digest for remote/local ramp-up.

Reads a live or dormant session's ``events.jsonl`` and checkpoint files
read-only without writing an ephemeral digest directory or mutating cursors.
Designed for supervising coordinators and bounded sub-agents that need to audit
an active session incrementally via::

    ramp-up-session --machine <host> --session <uuid> --live \\
        --since <cursor-or-timestamp> --max-chars <N> --json
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from agent_logger.secret_patterns import redact
from agent_logger.segmenter.digest import read_checkpoints, read_workspace
from agent_logger.segmenter.turn_stream import SKIP_TOOL_NAMES, strip_system_tags

DEFAULT_LIVE_MAX_CHARS = 8000
MIN_LIVE_MAX_CHARS = 256

_PR_RE = re.compile(
    r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+))"
    r"|(?:pulls?/(\d+))"
    r"|(?:\bPR\s*#(\d+)\b)",
    re.IGNORECASE,
)


def _extract_pr_refs(text: str, seen: set[str], out: list[str]) -> None:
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


def _extract_ask_user_payload(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {"message": redact(str(arguments)), "options": [], "defaults": {}}
    message = redact(str(arguments.get("message", "")))
    schema = arguments.get("requestedSchema")
    options: list[dict[str, Any]] = []
    defaults: dict[str, Any] = {}
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            for field_name, spec in props.items():
                if not isinstance(spec, dict):
                    continue
                if "default" in spec:
                    defaults[field_name] = spec["default"]
                field_opts: list[Any] = []
                if isinstance(spec.get("enum"), list):
                    field_opts = list(spec["enum"])
                elif isinstance(spec.get("oneOf"), list):
                    field_opts = [
                        {
                            "value": item.get("const"),
                            "title": item.get("title"),
                        }
                        for item in spec["oneOf"]
                        if isinstance(item, dict)
                    ]
                options.append(
                    {
                        "field": field_name,
                        "title": spec.get("title", field_name),
                        "type": spec.get("type", "string"),
                        "choices": field_opts,
                    }
                )
    return {
        "message": message,
        "options": options,
        "defaults": defaults,
    }


def _parse_since(since: str | None) -> tuple[int, str | None]:
    """Parse a cursor token (``line:<N>``) or ISO timestamp (``ts:<iso>`` / bare ISO)."""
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
    if raw.startswith("ts:"):
        return 0, raw.split(":", 1)[1].strip() or None
    return 0, raw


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
    cps = read_checkpoints(session_dir)
    if cps:
        latest = cps[-1]
        content = redact(latest.get("content", ""))
        trimmed = len(content) > max_chars
        return {
            "source": f"checkpoints/{latest.get('filename', 'latest.md')}",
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

    since_line, since_ts = _parse_since(since)
    workspace = read_workspace(session_dir)
    events_path = session_dir / "events.jsonl"

    turns: list[dict[str, Any]] = []
    current_turn: dict[str, Any] | None = None
    pending_ask: dict[str, dict[str, Any]] = {}
    pr_seen: set[str] = set()
    active_prs: list[str] = []

    last_complete_line = 0
    last_timestamp = ""
    skipped_partial_tail = False
    events_after_cursor = 0

    if events_path.is_file():
        with events_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    last_complete_line = line_no
                    continue
                try:
                    evt = json.loads(stripped)
                except json.JSONDecodeError:
                    # A live session may still be flushing the trailing line.
                    skipped_partial_tail = True
                    break
                last_complete_line = line_no
                evt_type = evt.get("type", "")
                data = evt.get("data", {}) if isinstance(evt.get("data"), dict) else {}
                timestamp = str(evt.get("timestamp", "") or "")
                if timestamp:
                    last_timestamp = timestamp

                # Always track pending ask_user / elicitation across the whole
                # stream so an already-pending prompt stays visible even when
                # reading incrementally after a cursor.
                if evt_type == "assistant.message":
                    for tr in data.get("toolRequests") or []:
                        if isinstance(tr, dict) and tr.get("name") == "ask_user":
                            cid = str(tr.get("toolCallId", "") or f"line-{line_no}")
                            payload = _extract_ask_user_payload(tr.get("arguments"))
                            payload["tool_call_id"] = cid
                            payload["timestamp"] = timestamp
                            pending_ask[cid] = payload
                elif evt_type == "tool.execution_start":
                    if data.get("toolName") == "ask_user":
                        cid = str(data.get("toolCallId", "") or f"line-{line_no}")
                        if cid not in pending_ask:
                            payload = _extract_ask_user_payload(data.get("arguments"))
                            payload["tool_call_id"] = cid
                            payload["timestamp"] = timestamp
                            pending_ask[cid] = payload
                elif evt_type == "tool.execution_complete":
                    cid = str(data.get("toolCallId", ""))
                    if cid in pending_ask:
                        pending_ask.pop(cid, None)
                elif evt_type == "elicitation.requested":
                    rid = str(data.get("requestId", "") or f"elicit-{line_no}")
                    payload = _extract_ask_user_payload(data)
                    payload["tool_call_id"] = rid
                    payload["timestamp"] = timestamp
                    pending_ask[rid] = payload
                elif evt_type == "elicitation.completed":
                    rid = str(data.get("requestId", ""))
                    pending_ask.pop(rid, None)

                # Apply incremental cursor filter for turns/PRs.
                if since_line and line_no <= since_line:
                    continue
                if since_ts and timestamp and timestamp <= since_ts:
                    continue

                events_after_cursor += 1

                if evt_type == "user.message":
                    if current_turn is not None:
                        turns.append(current_turn)
                    text = redact(strip_system_tags(str(data.get("content", ""))))
                    _extract_pr_refs(text, pr_seen, active_prs)
                    current_turn = {
                        "timestamp": timestamp,
                        "user": _clip(text, 600),
                        "assistant": [],
                        "tools": [],
                    }
                elif evt_type == "assistant.turn_start":
                    if current_turn is None:
                        current_turn = {
                            "timestamp": timestamp,
                            "user": "",
                            "assistant": [],
                            "tools": [],
                        }
                elif evt_type == "assistant.message":
                    if current_turn is None:
                        current_turn = {
                            "timestamp": timestamp,
                            "user": "",
                            "assistant": [],
                            "tools": [],
                        }
                    content = str(data.get("content", "") or "").strip()
                    if content:
                        clean = redact(content)
                        _extract_pr_refs(clean, pr_seen, active_prs)
                        current_turn["assistant"].append(_clip(clean, 800))
                    for tr in data.get("toolRequests") or []:
                        if not isinstance(tr, dict):
                            continue
                        tname = str(tr.get("name", ""))
                        if not tname or tname in SKIP_TOOL_NAMES:
                            continue
                        current_turn["tools"].append(
                            {
                                "id": str(tr.get("toolCallId", "")),
                                "tool": tname,
                                "success": None,
                                "result": "",
                            }
                        )
                elif evt_type == "tool.execution_complete":
                    if current_turn is None:
                        continue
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
                    for tc in current_turn["tools"]:
                        if tc["id"] == cid:
                            tc["success"] = success
                            tc["result"] = _clip(clean_res, 300)
                            break

    if current_turn is not None:
        turns.append(current_turn)

    checkpoint_budget = min(1500, max(200, max_chars // 4))
    checkpoint_delta = _read_checkpoint_delta(session_dir, checkpoint_budget)

    # Fit turns (newest first) into the overall max_chars budget.
    pending_list = list(pending_ask.values())
    base_payload: dict[str, Any] = {
        "mode": "live",
        "machine": machine,
        "session_id": session_dir.name,
        "worktree": workspace.get("cwd", ""),
        "branch": workspace.get("branch", ""),
        "since": since,
        "cursor": f"line:{last_complete_line}",
        "last_timestamp": last_timestamp,
        "events_after_cursor": events_after_cursor,
        "skipped_partial_tail": skipped_partial_tail,
        "pending_input": pending_list,
        "active_prs": active_prs[:20],
        "checkpoint_delta": checkpoint_delta,
        "turns": [],
        "truncated": False,
        "omitted_turns": 0,
        "max_chars": max_chars,
    }

    kept_rev: list[dict[str, Any]] = []
    omitted_turns = 0
    truncated = bool(checkpoint_delta and checkpoint_delta.get("truncated"))

    for turn in reversed(turns):
        candidate = dict(base_payload)
        candidate["turns"] = list(reversed([*kept_rev, turn]))
        if len(json.dumps(candidate)) <= max_chars:
            kept_rev.append(turn)
        else:
            omitted_turns += 1
            truncated = True

    base_payload["turns"] = list(reversed(kept_rev))
    base_payload["omitted_turns"] = omitted_turns
    base_payload["truncated"] = truncated
    base_payload["used_chars"] = len(json.dumps(base_payload))
    return base_payload


def render_live_digest_md(digest: dict[str, Any]) -> str:
    """Render a compact Markdown summary of a live digest."""
    lines = [
        f"# Live Session Digest (`{digest['session_id']}` on `{digest['machine']}`)",
        f"- **Cursor:** `{digest['cursor']}` (last_timestamp: {digest['last_timestamp'] or 'none'})",
        f"- **Worktree:** `{digest['worktree'] or 'unknown'}` (branch: `{digest['branch'] or 'unknown'}`)",
        f"- **Events since cursor:** {digest['events_after_cursor']} | **Turns returned:** {len(digest['turns'])} (omitted: {digest['omitted_turns']})",
    ]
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
                status = "ok" if tc.get("success") is True else ("fail" if tc.get("success") is False else "running")
                lines.append(f"- **Tool `{tc['tool']}`** ({status}): {tc.get('result', '')}")
    return "\n".join(lines)
