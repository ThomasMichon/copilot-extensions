"""Bounded session-state and ``events*.jsonl`` sweeper for ownership stitching.

Strictly read-only: scans ``workspace.yaml``, ``worktree-binding.json``,
``events.jsonl``, and rotated ``events.<n>.jsonl`` segments under explicit
session, file, and byte caps, rejecting symlinks and reparse points. Any
truncation or read error sets :attr:`SweepStats.complete` to ``False`` so
callers fail closed and never auto-stitch from an incomplete scan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import stat
from typing import Any, Literal

import yaml

from . import sessions, tracking

DEFAULT_MAX_SESSIONS = 512
DEFAULT_MAX_FILES_PER_SESSION = 32
DEFAULT_MAX_BYTES_PER_FILE = 32 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 128 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_ROTATED_EVENTS_RE = re.compile(r"^events\.(\d+)\.jsonl$")
_SHELL_TOOLS = frozenset({"powershell", "pwsh", "bash", "sh", "shell", "cmd", "run_in_terminal"})
_CREATE_STATEMENT_RE = re.compile(
    r"^\s*(?:&\s+)?(?:['\"][^'\"]*(?:agent-worktrees|worktrees)[^'\"]*['\"]|agent-worktrees|[A-Za-z0-9._-]+)"
    r"(?:\s+(?:--project|-p)\s+\S+|\s+--\S+(?:=\S+)?)*\s+create(?:\s|$)",
    re.IGNORECASE,
)
_NO_OWNER_OPT_RE = re.compile(r"(?:^|\s)--(?:no-owner|system)(?:\s|$)")
_EXPLICIT_OWNER_OPT_RE = re.compile(r"(?:^|\s)--owner-ref(?:=|\s+)(['\"]?)(\S+)\1")
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class EvidenceCitation:
    """One structured coordinate pointing at session-state or ledger evidence."""

    session_id: str | None
    file: str
    line: int | None
    event_type: str
    tool_name: str | None
    match_kind: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "file": self.file,
            "line": self.line,
            "event_type": self.event_type,
            "tool_name": self.tool_name,
            "match_kind": self.match_kind,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SessionMetadata:
    """Validated local session-state binding metadata for one Copilot session."""

    session_id: str
    session_dir: Path
    workspace_cwd: str | None = None
    workspace_branch: str | None = None
    binding_worktree_id: str | None = None
    binding_project: str | None = None
    binding_worktree_dir: str | None = None


@dataclass
class SweepStats:
    """Bounded sweep accounting; ``complete`` is False on any cap or read error."""

    sessions_scanned: int = 0
    files_scanned: int = 0
    bytes_scanned: int = 0
    truncated: bool = False
    read_errors: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.truncated and not self.read_errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions_scanned": self.sessions_scanned,
            "files_scanned": self.files_scanned,
            "bytes_scanned": self.bytes_scanned,
            "truncated": self.truncated,
            "read_errors": list(self.read_errors),
            "complete": self.complete,
        }


@dataclass
class TranscriptMatch:
    """Aggregated transcript evidence for one ``(worktree_id, session_id)`` pair."""

    session_id: str
    corroborated_creation: bool = False
    disqualified_opt_out: bool = False
    citations: list[EvidenceCitation] = field(default_factory=list)


def is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return bool(
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def safe_session_id(session_id: str | None) -> bool:
    return bool(
        session_id
        and session_id not in {".", ".."}
        and _SAFE_SESSION_ID_RE.fullmatch(session_id)
    )


def event_files_in_order(
    session_dir: Path,
    *,
    read_errors: list[str] | None = None,
) -> list[Path]:
    """Return rotated ``events.<n>.jsonl`` segments before current ``events.jsonl``."""
    rotated: list[tuple[int, Path]] = []
    current: Path | None = None
    try:
        entries = list(session_dir.iterdir())
    except OSError as exc:
        if read_errors is not None:
            read_errors.append(f"{session_dir.name}: cannot enumerate session directory: {exc}")
        return []
    for entry in entries:
        if entry.name == "events.jsonl" or _ROTATED_EVENTS_RE.match(entry.name):
            if is_reparse_or_symlink(entry):
                if read_errors is not None:
                    read_errors.append(f"{session_dir.name}/{entry.name}: symlink/reparse refused")
                continue
            if not entry.is_file():
                continue
            if entry.name == "events.jsonl":
                current = entry
            else:
                match = _ROTATED_EVENTS_RE.match(entry.name)
                if match is not None:
                    rotated.append((int(match.group(1)), entry))
    rotated.sort(key=lambda item: item[0])
    ordered = [path for _, path in rotated]
    if current is not None:
        ordered.append(current)
    return ordered


def _read_bounded_text(path: Path, *, max_bytes: int = MAX_METADATA_BYTES) -> tuple[str | None, str | None]:
    if is_reparse_or_symlink(path):
        return None, f"{path.name}: symlink/reparse refused"
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        return None, f"{path.name}: read error: {exc}"
    if len(raw) > max_bytes:
        return None, f"{path.name}: exceeds {max_bytes} byte cap"
    return raw.decode("utf-8", errors="replace"), None


def read_session_metadata(
    session_id: str,
    *,
    session_state_dir: Path | None = None,
    cache: dict[str, SessionMetadata | None] | None = None,
    read_errors: list[str] | None = None,
) -> SessionMetadata | None:
    """Read bounded ``workspace.yaml`` and ``worktree-binding.json`` for one session."""
    if not safe_session_id(session_id):
        return None
    if cache is not None and session_id in cache:
        return cache[session_id]
    root = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    if not root.is_dir() or is_reparse_or_symlink(root):
        if cache is not None:
            cache[session_id] = None
        return None
    session_dir = root / session_id
    if not session_dir.is_dir() or is_reparse_or_symlink(session_dir):
        if cache is not None:
            cache[session_id] = None
        return None

    ws_cwd: str | None = None
    ws_branch: str | None = None
    ws_path = session_dir / "workspace.yaml"
    if ws_path.exists():
        ws_text, ws_err = _read_bounded_text(ws_path)
        if ws_err:
            if read_errors is not None:
                read_errors.append(f"{session_id}/{ws_err}")
        elif ws_text is not None:
            try:
                ws_data = yaml.safe_load(ws_text)
            except Exception as exc:
                ws_data = None
                if read_errors is not None:
                    read_errors.append(f"{session_id}/workspace.yaml: parse error: {exc}")
            if isinstance(ws_data, dict):
                raw_cwd = ws_data.get("cwd")
                if isinstance(raw_cwd, str) and raw_cwd.strip():
                    ws_cwd = raw_cwd.strip()
                raw_branch = ws_data.get("branch")
                if isinstance(raw_branch, str) and raw_branch.strip():
                    ws_branch = raw_branch.strip()

    bind_wt: str | None = None
    bind_proj: str | None = None
    bind_dir: str | None = None
    bind_path = session_dir / "worktree-binding.json"
    if bind_path.exists():
        bind_text, bind_err = _read_bounded_text(bind_path)
        if bind_err:
            if read_errors is not None:
                read_errors.append(f"{session_id}/{bind_err}")
        elif bind_text is not None:
            try:
                raw_bind = json.loads(bind_text)
            except Exception as exc:
                raw_bind = None
                if read_errors is not None:
                    read_errors.append(f"{session_id}/worktree-binding.json: parse error: {exc}")
            if isinstance(raw_bind, dict):
                bound_sid = raw_bind.get("sessionId")
                if isinstance(bound_sid, str) and bound_sid.strip() == session_id:
                    wt_id = raw_bind.get("worktreeId")
                    proj = raw_bind.get("project")
                    wt_dir = raw_bind.get("worktreeDir")
                    if isinstance(wt_id, str) and wt_id.strip():
                        bind_wt = wt_id.strip()
                    if isinstance(proj, str) and proj.strip():
                        bind_proj = proj.strip()
                    if isinstance(wt_dir, str) and wt_dir.strip():
                        bind_dir = wt_dir.strip()
                elif read_errors is not None:
                    read_errors.append(
                        f"{session_id}/worktree-binding.json: sessionId mismatch or absent"
                    )

    result = SessionMetadata(
        session_id=session_id,
        session_dir=session_dir,
        workspace_cwd=ws_cwd,
        workspace_branch=ws_branch,
        binding_worktree_id=bind_wt,
        binding_project=bind_proj,
        binding_worktree_dir=bind_dir,
    )
    if cache is not None:
        cache[session_id] = result
    return result


def _is_create_command(tool_name: str, cmd_text: str) -> bool:
    """Conservatively require a supported shell tool executing a worktree ``create`` command."""
    if tool_name.strip().lower() not in _SHELL_TOOLS or not cmd_text:
        return False
    for raw_line in cmd_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        for segment in re.split(r"(?:&&|\|\||;)", line):
            if _CREATE_STATEMENT_RE.search(segment.strip()):
                return True
    return False


def _corroborates_creation_result(
    rec: tracking.WorktreeRecord,
    result_txt: str,
) -> Literal["nonce", "branch-path", "none"]:
    """Require structured JSON creation output matching exact allocation identity."""
    if not result_txt or rec.worktree_id not in result_txt:
        return "none"
    # Extract the JSON object from command stdout (create --json may prefix stderr/progress lines).
    start = result_txt.find("{")
    end = result_txt.rfind("}")
    if start < 0 or end <= start:
        return "none"
    try:
        parsed = json.loads(result_txt[start : end + 1])
    except json.JSONDecodeError:
        return "none"
    if not isinstance(parsed, dict):
        return "none"
    wt_obj = parsed.get("worktree") if isinstance(parsed.get("worktree"), dict) else parsed
    if not isinstance(wt_obj, dict) or wt_obj.get("id") != rec.worktree_id:
        return "none"
    if rec.creation_nonce and wt_obj.get("creation_nonce") == rec.creation_nonce:
        return "nonce"
    if (
        rec.branch and wt_obj.get("branch") == rec.branch
        and rec.worktree_path and wt_obj.get("path") == rec.worktree_path
    ):
        return "branch-path"
    return "none"


def _command_text_from_args(args: Any) -> str:
    if isinstance(args, str):
        return args
    if isinstance(args, dict):
        for key in ("command", "cmd", "script"):
            value = args.get(key)
            if isinstance(value, str):
                return value
        return json.dumps(args, sort_keys=True)
    return ""


def _result_text(data: dict[str, Any]) -> str:
    res = data.get("result")
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        content = res.get("content")
        if isinstance(content, str):
            return content
        return json.dumps(res, sort_keys=True)
    return ""


def sweep_events_for_targets(
    targets: list[tracking.WorktreeRecord],
    *,
    session_state_dir: Path,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    max_files_per_session: int = DEFAULT_MAX_FILES_PER_SESSION,
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> tuple[dict[str, dict[str, TranscriptMatch]], SweepStats]:
    """Bounded sweep of ``session-state/*/events*.jsonl`` for unowned bare worktrees."""
    stats = SweepStats()
    matches: dict[str, dict[str, TranscriptMatch]] = {rec.worktree_id: {} for rec in targets}
    if not targets:
        return matches, stats
    if not session_state_dir.is_dir() or is_reparse_or_symlink(session_state_dir):
        stats.read_errors.append("session-state root unavailable or unsafe")
        return matches, stats

    target_by_id = {rec.worktree_id: rec for rec in targets}
    needles = tuple(target_by_id.keys())

    try:
        raw_entries = sorted(session_state_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        stats.read_errors.append(f"cannot list session-state root: {exc}")
        return matches, stats

    session_dirs = [
        entry for entry in raw_entries
        if entry.is_dir() and not is_reparse_or_symlink(entry) and safe_session_id(entry.name)
    ]
    if len(session_dirs) > max_sessions:
        stats.truncated = True
        session_dirs = session_dirs[:max_sessions]

    for sdir in session_dirs:
        if stats.bytes_scanned >= max_total_bytes:
            stats.truncated = True
            break
        sid = sdir.name
        stats.sessions_scanned += 1
        ev_files = event_files_in_order(sdir, read_errors=stats.read_errors)
        if len(ev_files) > max_files_per_session:
            stats.truncated = True
            ev_files = ev_files[:max_files_per_session]

        pending_creates: dict[str, tuple[str, str, int, str]] = {}

        for ef in ev_files:
            if stats.bytes_scanned >= max_total_bytes:
                stats.truncated = True
                break
            try:
                size = ef.stat().st_size
            except OSError as exc:
                stats.read_errors.append(f"{sid}/{ef.name}: {exc}")
                continue
            if size > max_bytes_per_file:
                stats.truncated = True
                continue
            if stats.bytes_scanned + size > max_total_bytes:
                stats.truncated = True
                break
            stats.files_scanned += 1
            stats.bytes_scanned += size

            try:
                with ef.open("r", encoding="utf-8", errors="replace") as handle:
                    for line_no, line in enumerate(handle, 1):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        is_start_hint = '"tool.execution_start"' in stripped and "create" in stripped
                        hit_ids = [wt_id for wt_id in needles if wt_id in stripped]
                        if not is_start_hint and not hit_ids:
                            # Still validate malformed non-JSON lines so partially written logs fail closed.
                            if not (stripped.startswith("{") and stripped.endswith("}")):
                                stats.read_errors.append(f"{sid}/{ef.name}:{line_no}: malformed JSONL record")
                            continue
                        try:
                            event = json.loads(stripped)
                        except json.JSONDecodeError:
                            stats.read_errors.append(f"{sid}/{ef.name}:{line_no}: malformed JSONL record")
                            continue
                        if not isinstance(event, dict):
                            stats.read_errors.append(f"{sid}/{ef.name}:{line_no}: non-object JSONL record")
                            continue
                        ev_type = str(event.get("type") or "")
                        data = event.get("data")
                        if not isinstance(data, dict):
                            if ev_type in ("tool.execution_start", "tool.execution_complete"):
                                stats.read_errors.append(f"{sid}/{ef.name}:{line_no}: malformed event data")
                            continue

                        if ev_type == "tool.execution_start":
                            call_id = data.get("toolCallId")
                            tool_name = str(data.get("toolName") or "")
                            cmd_text = _command_text_from_args(data.get("arguments"))
                            if isinstance(call_id, str) and call_id and _is_create_command(tool_name, cmd_text):
                                pending_creates[call_id] = (tool_name, cmd_text, line_no, ef.name)

                        if not hit_ids:
                            continue

                        for wt_id in hit_ids:
                            rec = target_by_id[wt_id]
                            entry = matches[wt_id].setdefault(sid, TranscriptMatch(session_id=sid))
                            if ev_type == "tool.execution_complete":
                                call_id = str(data.get("toolCallId") or "")
                                ok = data.get("success") is True
                                result_txt = _result_text(data)
                                start_info = pending_creates.get(call_id)
                                if start_info is not None and ok:
                                    tool_name, cmd_text, start_line, start_file = start_info
                                    opted_out = bool(
                                        _NO_OWNER_OPT_RE.search(cmd_text)
                                        or _EXPLICIT_OWNER_OPT_RE.search(cmd_text)
                                    )
                                    corr = _corroborates_creation_result(rec, result_txt)
                                    if opted_out:
                                        entry.disqualified_opt_out = True
                                        entry.citations.append(
                                            EvidenceCitation(
                                                session_id=sid,
                                                file=start_file,
                                                line=start_line,
                                                event_type="tool.execution_start",
                                                tool_name=tool_name or None,
                                                match_kind="creation-opt-out",
                                                detail="create invocation passed --no-owner, --system, or explicit --owner-ref",
                                            )
                                        )
                                    elif corr in ("nonce", "branch-path"):
                                        entry.corroborated_creation = True
                                        entry.citations.append(
                                            EvidenceCitation(
                                                session_id=sid,
                                                file=ef.name,
                                                line=line_no,
                                                event_type=ev_type,
                                                tool_name=tool_name or None,
                                                match_kind=(
                                                    "creation-nonce-corroborated"
                                                    if corr == "nonce"
                                                    else "creation-branch-path-corroborated"
                                                ),
                                                detail=f"correlated create start ({start_file}:{start_line}) and completion for {wt_id}",
                                            )
                                        )
                                    else:
                                        entry.citations.append(
                                            EvidenceCitation(
                                                session_id=sid,
                                                file=ef.name,
                                                line=line_no,
                                                event_type=ev_type,
                                                tool_name=tool_name or None,
                                                match_kind="creation-uncorroborated",
                                                detail=f"create completion mentioned {wt_id} without nonce or branch+path corroboration",
                                            )
                                        )
                                elif len(entry.citations) < 4:
                                    entry.citations.append(
                                        EvidenceCitation(
                                            session_id=sid,
                                            file=ef.name,
                                            line=line_no,
                                            event_type=ev_type,
                                            tool_name=None,
                                            match_kind="tool-result-mention",
                                            detail=f"tool result referenced {wt_id}",
                                        )
                                    )
                            elif ev_type == "tool.execution_start" and len(entry.citations) < 4:
                                entry.citations.append(
                                    EvidenceCitation(
                                        session_id=sid,
                                        file=ef.name,
                                        line=line_no,
                                        event_type=ev_type,
                                        tool_name=str(data.get("toolName") or "") or None,
                                        match_kind="path-activity",
                                        detail=f"tool invocation referenced {wt_id}",
                                    )
                                )
            except OSError as exc:
                stats.read_errors.append(f"{sid}/{ef.name}: {exc}")

    return matches, stats
