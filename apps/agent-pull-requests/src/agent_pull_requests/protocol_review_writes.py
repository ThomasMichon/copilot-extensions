"""Provider-neutral validation and payload builders for PR reviewer writes.

Supports inline review comments (single- and multi-line, RIGHT/LEFT diff side),
thread replies, bounded ``--comments-file`` batch inline comments, all five
native Azure DevOps review votes (+10, +5, 0, -5, -10) plus ``COMMENTED``
(no vote change), and Azure DevOps thread resolution statuses
(``fixed``, ``closed``, ``wontfix``, ``bydesign``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .cli_convergence import sanitize_outbound_mentions
from .protocol_base import (
    ADO_VERDICT_VOTE_CODES,
    ProtocolError,
    normalize_review_event,
    reject_disallowed_mention,
)
from .protocol_file_helpers import normalize_file_path

MAX_COMMENTS_FILE_BYTES = 1_048_576
MAX_REVIEW_INLINE_COMMENTS = 200

_VALID_SIDES = frozenset({"RIGHT", "LEFT"})
_GITHUB_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_+/=-]{2,128}$")

# Canonical ADO review states mapped to their wire vote code (None = no vote PUT).
_ADO_REVIEW_EVENT_MAP: dict[str, tuple[str, int | None]] = {
    "approve": ("APPROVED", 10),
    "approved": ("APPROVED", 10),
    "approve_with_suggestions": ("APPROVED_WITH_SUGGESTIONS", 5),
    "approved_with_suggestions": ("APPROVED_WITH_SUGGESTIONS", 5),
    "no_vote": ("NO_VOTE", 0),
    "reset_vote": ("NO_VOTE", 0),
    "wait_for_author": ("WAITING_FOR_AUTHOR", -5),
    "waiting_for_author": ("WAITING_FOR_AUTHOR", -5),
    "request_changes": ("CHANGES_REQUESTED", -5),
    "changes_requested": ("CHANGES_REQUESTED", -5),
    "reject": ("REJECTED", -10),
    "rejected": ("REJECTED", -10),
    "comment": ("COMMENTED", None),
    "commented": ("COMMENTED", None),
}

_ADO_ONLY_EVENT_KEYS = frozenset({
    "approve_with_suggestions",
    "approved_with_suggestions",
    "no_vote",
    "reset_vote",
    "wait_for_author",
    "waiting_for_author",
    "reject",
    "rejected",
})

_ADO_THREAD_RESOLUTION_STATUSES: dict[str, str] = {
    "fixed": "fixed",
    "closed": "closed",
    "wontfix": "wontFix",
    "bydesign": "byDesign",
}


def lookup_ado_vote_code(event: Any) -> int | None:
    """Return the ADO native vote code for ``event`` (for fail-closed shadow_only checks)."""
    if not isinstance(event, str):
        return None
    key = event.strip().upper().replace("-", "_")
    if key in ADO_VERDICT_VOTE_CODES:
        return ADO_VERDICT_VOTE_CODES[key]
    entry = _ADO_REVIEW_EVENT_MAP.get(key.lower())
    if entry is not None:
        return 0 if entry[1] is None else entry[1]
    return None


def normalize_ado_review_event(event: str) -> tuple[str, int | None]:
    """Normalize an Azure DevOps review event to ``(canonical_state, vote_or_none)``.

    ``COMMENTED`` returns ``vote=None`` so callers never PUT ``vote=0`` and
    accidentally erase an existing approval or rejection vote; ``NO_VOTE``
    returns ``vote=0`` to explicitly clear a vote.
    """
    if not isinstance(event, str) or not event.strip():
        raise ProtocolError(
            "invalid Azure DevOps review event ''; expected APPROVED, "
            "APPROVED_WITH_SUGGESTIONS, NO_VOTE, WAITING_FOR_AUTHOR, "
            "CHANGES_REQUESTED, REJECTED, or COMMENTED"
        )
    key = event.strip().lower().replace("-", "_")
    entry = _ADO_REVIEW_EVENT_MAP.get(key)
    if entry is None:
        raise ProtocolError(
            f"invalid Azure DevOps review event {event!r}; expected APPROVED, "
            "APPROVED_WITH_SUGGESTIONS, NO_VOTE, WAITING_FOR_AUTHOR, "
            "CHANGES_REQUESTED, REJECTED, or COMMENTED"
        )
    return entry


def normalize_provider_review_event(
    event: str, *, protocol: str,
) -> tuple[str, int | None]:
    """Normalize a review event for ``protocol`` (strict 3-state on GitHub/Gitea, 5-vote+COMMENTED on ADO)."""
    if protocol == "azure-devops":
        try:
            return normalize_ado_review_event(event)
        except ProtocolError as exc:
            raise ValueError(str(exc)) from None
    key = event.strip().lower().replace("-", "_") if isinstance(event, str) else ""
    if key in _ADO_ONLY_EVENT_KEYS:
        raise ValueError(
            f"review event {event!r} is an Azure DevOps native vote and is not supported "
            f"on {protocol!r}; use APPROVED, CHANGES_REQUESTED, or COMMENTED"
        )
    try:
        return normalize_review_event(event), None
    except ProtocolError as exc:
        raise ValueError(str(exc)) from None


def normalize_ado_thread_status(status: str | None, *, resolved: bool) -> str:
    """Validate and return the Azure DevOps REST 7.1 wire thread status."""
    if not resolved:
        if status is not None and status.strip().lower() not in {"", "active"}:
            raise ProtocolError(
                f"reopen-thread only supports active status, got {status!r}"
            )
        return "active"
    if status is None or not str(status).strip():
        return "fixed"
    key = str(status).strip().lower().replace("-", "").replace("_", "")
    wire = _ADO_THREAD_RESOLUTION_STATUSES.get(key)
    if wire is None:
        raise ProtocolError(
            f"invalid Azure DevOps thread resolution status {status!r}; "
            "expected fixed, closed, wontfix, or bydesign"
        )
    return wire


def validate_inline_comment_anchor(
    path: Any,
    line: Any,
    *,
    end_line: Any = None,
    side: Any = None,
) -> dict[str, Any]:
    """Validate and normalize an inline comment anchor ``{path, line, end_line, side}``."""
    rel_path = normalize_file_path(path)
    if type(line) is not int or line < 1:
        raise ValueError("--line must be a positive integer (>= 1)")
    eff_end = line if end_line is None else end_line
    if type(eff_end) is not int or eff_end < 1:
        raise ValueError("--end-line must be a positive integer (>= 1)")
    if eff_end < line:
        raise ValueError("--end-line must be greater than or equal to --line")
    eff_side = "RIGHT" if side is None else str(side).strip().upper()
    if eff_side not in _VALID_SIDES:
        raise ValueError(f"--side must be RIGHT or LEFT, got {side!r}")
    return {
        "path": rel_path,
        "line": line,
        "end_line": eff_end,
        "side": eff_side,
    }


def validate_comment_target(
    *,
    path: Any = None,
    line: Any = None,
    end_line: Any = None,
    side: Any = None,
    thread_id: Any = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Classify a ``comment`` invocation as ``top_level``, ``reply``, or ``inline``."""
    has_inline = any(val is not None for val in (path, line, end_line, side))
    if thread_id is not None:
        tid = str(thread_id).strip()
        if not tid:
            raise ValueError("--thread must not be empty")
        if has_inline:
            raise ValueError(
                "--thread cannot be combined with --path, --line, --end-line, or --side"
            )
        return "reply", None, tid
    if has_inline:
        if path is None or line is None:
            raise ValueError(
                "inline comments require both --path and --line "
                "(--end-line and --side cannot be used without them)"
            )
        anchor = validate_inline_comment_anchor(path, line, end_line=end_line, side=side)
        return "inline", anchor, None
    return "top_level", None, None


def validate_provider_thread_id(thread_id: str, *, protocol: str) -> str:
    """Validate a thread identifier format for ``protocol``."""
    tid = str(thread_id).strip()
    if not tid:
        raise ValueError("thread ID must not be empty")
    if protocol == "azure-devops":
        if not tid.isdigit() or int(tid) < 1:
            raise ValueError(
                f"Azure DevOps thread ID must be a positive integer, got {thread_id!r}"
            )
        return tid
    if protocol == "github":
        if tid.isdigit() or _GITHUB_NODE_ID_RE.fullmatch(tid) is None:
            raise ValueError(
                f"GitHub thread ID must be an opaque GraphQL node ID (e.g. PRRT_...), got {thread_id!r}"
            )
        return tid
    raise ProtocolError(
        f"{protocol!r} does not support per-thread operations via API"
    )


def build_ado_thread_context(anchor: dict[str, Any]) -> dict[str, Any]:
    """Build an Azure DevOps REST 7.1 ``threadContext`` for single- or multi-line comments."""
    rel = str(anchor["path"]).lstrip("/")
    line = int(anchor["line"])
    end_line = int(anchor.get("end_line") or line)
    side = str(anchor.get("side") or "RIGHT").upper()
    if side == "LEFT":
        return {
            "filePath": f"/{rel}",
            "leftFileStart": {"line": line, "offset": 1},
            "leftFileEnd": {"line": end_line, "offset": 1},
        }
    return {
        "filePath": f"/{rel}",
        "rightFileStart": {"line": line, "offset": 1},
        "rightFileEnd": {"line": end_line, "offset": 1},
    }


def build_github_review_comment(anchor: dict[str, Any], body: str) -> dict[str, Any]:
    """Build a GitHub REST v3 pull-request review comment dict."""
    line = int(anchor["line"])
    end_line = int(anchor.get("end_line") or line)
    side = str(anchor.get("side") or "RIGHT").upper()
    payload: dict[str, Any] = {
        "path": str(anchor["path"]),
        "body": body,
        "line": end_line,
        "side": side,
    }
    if end_line > line:
        payload["start_line"] = line
        payload["start_side"] = side
    return payload


def build_gitea_review_comment(anchor: dict[str, Any], body: str) -> dict[str, Any]:
    """Build a Gitea REST v1 pull-request review comment dict."""
    line = int(anchor["line"])
    end_line = int(anchor.get("end_line") or line)
    side = str(anchor.get("side") or "RIGHT").upper()
    if end_line > line:
        raise ProtocolError(
            "Gitea REST v1 does not support multi-line inline review comments (--end-line)"
        )
    pos_key = "old_position" if side == "LEFT" else "new_position"
    return {
        "path": str(anchor["path"]),
        "body": body,
        pos_key: line,
    }


def normalize_github_review_comments(
    comments: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    """Validate and translate inline review comments into GitHub REST v3 shape."""
    out: list[dict[str, Any]] = []
    for item in comments:
        if not isinstance(item, dict):
            raise ProtocolError("GitHub inline review comment must be an object")
        text = str(item.get("body") or "")
        if not text.strip():
            raise ProtocolError("GitHub inline review comment requires non-empty body")
        reject_disallowed_mention(text, what="review comment")
        if "position" in item or "start_line" in item:
            out.append(dict(item))
            continue
        if "path" in item and "line" in item:
            try:
                anchor = validate_inline_comment_anchor(
                    item.get("path"),
                    item.get("line"),
                    end_line=item.get("end_line"),
                    side=item.get("side"),
                )
            except ValueError as exc:
                raise ProtocolError(f"GitHub inline review comment invalid: {exc}") from None
            out.append(build_github_review_comment(anchor, text))
        else:
            out.append(dict(item))
    return out


def normalize_gitea_review_comments(
    comments: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    """Validate and translate inline review comments into Gitea REST v1 shape."""
    out: list[dict[str, Any]] = []
    for item in comments:
        if not isinstance(item, dict):
            raise ProtocolError("Gitea inline review comment must be an object")
        text = str(item.get("body") or "")
        if not text.strip():
            raise ProtocolError("Gitea inline review comment requires non-empty body")
        reject_disallowed_mention(text, what="review comment")
        if "new_position" in item or "old_position" in item:
            out.append(dict(item))
            continue
        if "path" in item and "line" in item:
            try:
                anchor = validate_inline_comment_anchor(
                    item.get("path"),
                    item.get("line"),
                    end_line=item.get("end_line"),
                    side=item.get("side"),
                )
            except ValueError as exc:
                raise ProtocolError(f"Gitea inline review comment invalid: {exc}") from None
            out.append(build_gitea_review_comment(anchor, text))
        else:
            out.append(dict(item))
    return out


def normalize_ado_review_comments(
    comments: tuple[dict[str, Any], ...],
) -> list[tuple[dict[str, Any], str]]:
    """Validate inline review comments for Azure DevOps; returns ``[(anchor, body), ...]``."""
    out: list[tuple[dict[str, Any], str]] = []
    for item in comments:
        if not isinstance(item, dict):
            raise ProtocolError("Azure DevOps inline review comment must be an object")
        text = str(item.get("body") or "").strip()
        if not text:
            raise ProtocolError("Azure DevOps inline review comment requires non-empty body")
        reject_disallowed_mention(text, what="review comment")
        try:
            anchor = validate_inline_comment_anchor(
                item.get("path"),
                item.get("line"),
                end_line=item.get("end_line"),
                side=item.get("side"),
            )
        except ValueError as exc:
            raise ProtocolError(f"Azure DevOps inline review comment invalid: {exc}") from None
        out.append((anchor, text))
    return out


def load_review_comments_file(
    file_path: str,
    *,
    allow_mentions: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Read and validate a bounded JSON array of inline review comments."""
    if not file_path or "\0" in file_path:
        raise ValueError("--comments-file must be a valid file path")
    path = Path(str(file_path))
    if not path.is_file():
        raise ValueError(f"--comments-file does not exist or is not a file: {file_path!r}")
    size = path.stat().st_size
    if size > MAX_COMMENTS_FILE_BYTES:
        raise ValueError(
            f"--comments-file exceeds maximum size ({size} > {MAX_COMMENTS_FILE_BYTES} bytes)"
        )
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"failed to read --comments-file {file_path!r}: {exc}") from None
    if len(raw_bytes) > MAX_COMMENTS_FILE_BYTES:
        raise ValueError(
            f"--comments-file exceeds maximum size ({len(raw_bytes)} > {MAX_COMMENTS_FILE_BYTES} bytes)"
        )
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"--comments-file must be valid UTF-8 JSON: {exc}") from None
    if not isinstance(parsed, list):
        raise ValueError("--comments-file must contain a JSON array of comment objects")
    if len(parsed) > MAX_REVIEW_INLINE_COMMENTS:
        raise ValueError(
            f"--comments-file exceeds maximum comment count ({len(parsed)} > {MAX_REVIEW_INLINE_COMMENTS})"
        )
    allowed_keys = frozenset({"path", "line", "end_line", "side", "body"})
    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            raise ValueError(f"--comments-file[{idx}] must be a JSON object")
        unknown = sorted(set(entry) - allowed_keys)
        if unknown:
            raise ValueError(
                f"--comments-file[{idx}] has unsupported key(s): {', '.join(unknown)}"
            )
        raw_body = entry.get("body")
        if not isinstance(raw_body, str) or not raw_body.strip():
            raise ValueError(f"--comments-file[{idx}] requires a non-empty string 'body'")
        if "\0" in raw_body:
            raise ValueError(f"--comments-file[{idx}] body must not contain NUL bytes")
        clean_body = raw_body if allow_mentions else sanitize_outbound_mentions(raw_body)
        try:
            reject_disallowed_mention(clean_body, what="review comment")
        except ProtocolError as exc:
            raise ValueError(f"--comments-file[{idx}]: {exc}") from None
        try:
            anchor = validate_inline_comment_anchor(
                entry.get("path"),
                entry.get("line"),
                end_line=entry.get("end_line"),
                side=entry.get("side"),
            )
        except ValueError as exc:
            raise ValueError(f"--comments-file[{idx}]: {exc}") from None
        result.append({**anchor, "body": clean_body})
    return tuple(result)


__all__ = [
    "MAX_COMMENTS_FILE_BYTES",
    "MAX_REVIEW_INLINE_COMMENTS",
    "build_ado_thread_context",
    "build_github_review_comment",
    "build_gitea_review_comment",
    "load_review_comments_file",
    "lookup_ado_vote_code",
    "normalize_ado_review_comments",
    "normalize_ado_review_event",
    "normalize_ado_thread_status",
    "normalize_github_review_comments",
    "normalize_gitea_review_comments",
    "normalize_provider_review_event",
    "validate_comment_target",
    "validate_inline_comment_anchor",
    "validate_provider_thread_id",
]
