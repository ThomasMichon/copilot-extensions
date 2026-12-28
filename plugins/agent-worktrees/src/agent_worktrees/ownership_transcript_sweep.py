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
import shlex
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
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CWD_ARG_KEYS = ("cwd", "workdir", "working_directory", "workingDirectory", "directory")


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
    binding_creation_nonce: str | None = None
    had_read_errors: bool = False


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
    ambiguous_creation: bool = False
    disqualified_opt_out: bool = False
    corroborated_cwds: list[str] = field(default_factory=list)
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
            try:
                einfo = entry.lstat()
            except OSError as exc:
                if read_errors is not None:
                    read_errors.append(f"{session_dir.name}/{entry.name}: stat error: {exc}")
                continue
            if (
                stat.S_ISLNK(einfo.st_mode)
                or getattr(einfo, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                if read_errors is not None:
                    read_errors.append(f"{session_dir.name}/{entry.name}: symlink/reparse refused")
                continue
            if not stat.S_ISREG(einfo.st_mode):
                if read_errors is not None:
                    read_errors.append(f"{session_dir.name}/{entry.name}: non-regular file refused")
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
    try:
        info = path.lstat()
    except OSError as exc:
        return None, f"{path.name}: stat error: {exc}"
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None, f"{path.name}: symlink/reparse refused"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{path.name}: non-regular file refused"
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
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        if cache is not None:
            cache[session_id] = None
        return None
    except OSError as exc:
        if read_errors is not None:
            read_errors.append(f"session-state root unreadable: {exc}")
        err_meta = SessionMetadata(session_id=session_id, session_dir=root / session_id, had_read_errors=True)
        if cache is not None:
            cache[session_id] = err_meta
        return err_meta
    if (
        stat.S_ISLNK(root_info.st_mode)
        or getattr(root_info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or not stat.S_ISDIR(root_info.st_mode)
    ):
        if read_errors is not None:
            read_errors.append("session-state root is symlink/reparse or non-directory")
        err_meta = SessionMetadata(session_id=session_id, session_dir=root / session_id, had_read_errors=True)
        if cache is not None:
            cache[session_id] = err_meta
        return err_meta
    session_dir = root / session_id
    try:
        sdir_info = session_dir.lstat()
    except FileNotFoundError:
        if cache is not None:
            cache[session_id] = None
        return None
    except OSError as exc:
        if read_errors is not None:
            read_errors.append(f"{session_id}: session directory unreadable: {exc}")
        err_meta = SessionMetadata(session_id=session_id, session_dir=session_dir, had_read_errors=True)
        if cache is not None:
            cache[session_id] = err_meta
        return err_meta
    if (
        stat.S_ISLNK(sdir_info.st_mode)
        or getattr(sdir_info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or not stat.S_ISDIR(sdir_info.st_mode)
    ):
        if read_errors is not None:
            read_errors.append(f"{session_id}: symlink/reparse or non-directory session path refused")
        err_meta = SessionMetadata(session_id=session_id, session_dir=session_dir, had_read_errors=True)
        if cache is not None:
            cache[session_id] = err_meta
        return err_meta

    local_errors: list[str] = []
    ws_cwd: str | None = None
    ws_branch: str | None = None
    ws_path = session_dir / "workspace.yaml"
    if ws_path.exists() or ws_path.is_symlink():
        ws_text, ws_err = _read_bounded_text(ws_path)
        if ws_err:
            local_errors.append(f"{session_id}/{ws_err}")
        elif ws_text is not None:
            try:
                ws_data = yaml.safe_load(ws_text)
            except Exception as exc:
                ws_data = None
                local_errors.append(f"{session_id}/workspace.yaml: parse error: {exc}")
            if isinstance(ws_data, dict):
                raw_cwd = ws_data.get("cwd")
                if isinstance(raw_cwd, str) and raw_cwd.strip():
                    ws_cwd = raw_cwd.strip()
                raw_branch = ws_data.get("branch")
                if isinstance(raw_branch, str) and raw_branch.strip():
                    ws_branch = raw_branch.strip()
            elif ws_data is not None:
                local_errors.append(f"{session_id}/workspace.yaml: non-mapping root")

    bind_wt: str | None = None
    bind_proj: str | None = None
    bind_dir: str | None = None
    bind_nonce: str | None = None
    bind_path = session_dir / "worktree-binding.json"
    if bind_path.exists() or bind_path.is_symlink():
        bind_text, bind_err = _read_bounded_text(bind_path)
        if bind_err:
            local_errors.append(f"{session_id}/{bind_err}")
        elif bind_text is not None:
            try:
                raw_bind = json.loads(bind_text)
            except Exception as exc:
                raw_bind = None
                local_errors.append(f"{session_id}/worktree-binding.json: parse error: {exc}")
            if isinstance(raw_bind, dict):
                bound_sid = raw_bind.get("sessionId")
                if isinstance(bound_sid, str) and bound_sid.strip() == session_id:
                    wt_id = raw_bind.get("worktreeId")
                    proj = raw_bind.get("project")
                    wt_dir = raw_bind.get("worktreeDir")
                    nonce = raw_bind.get("creationNonce")
                    if isinstance(wt_id, str) and wt_id.strip():
                        bind_wt = wt_id.strip()
                    if isinstance(proj, str) and proj.strip():
                        bind_proj = proj.strip()
                    if isinstance(wt_dir, str) and wt_dir.strip():
                        bind_dir = wt_dir.strip()
                    if isinstance(nonce, str) and nonce.strip():
                        bind_nonce = nonce.strip()
                else:
                    local_errors.append(
                        f"{session_id}/worktree-binding.json: sessionId mismatch or absent"
                    )
            elif raw_bind is not None:
                local_errors.append(f"{session_id}/worktree-binding.json: non-object root")

    if local_errors and read_errors is not None:
        read_errors.extend(local_errors)

    result = SessionMetadata(
        session_id=session_id,
        session_dir=session_dir,
        workspace_cwd=ws_cwd,
        workspace_branch=ws_branch,
        binding_worktree_id=bind_wt,
        binding_project=bind_proj,
        binding_worktree_dir=bind_dir,
        binding_creation_nonce=bind_nonce,
        had_read_errors=bool(local_errors),
    )
    if cache is not None:
        cache[session_id] = result
    return result


_UNQUOTED_EXPANSION_CHARS = frozenset({"\\", "*", "?", "[", "]", "{", "}", "^"})


def _unquote_shell_word(token: str) -> tuple[str, bool, bool, bool]:
    """Normalize POSIX quotes in one shell word.

    Returns ``(value, was_quoted, was_pure_single_quoted, has_ambiguous_syntax)``.
    Embedded quotes such as ``--no-'owner'`` normalize to ``--no-owner`` while
    unmatched quotes, unquoted backslash/CMD caret escapes, or unquoted glob /
    brace expansions (``*``, ``?``, ``[...]``, ``{...}``, ``^``) mark
    ``has_ambiguous_syntax`` so callers keep the invocation strictly report-only.
    """
    if not token:
        return "", False, False, False
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'" and "'" not in token[1:-1]:
        return token[1:-1], True, True, False
    if "'" not in token and '"' not in token:
        has_ambig = any(ch in _UNQUOTED_EXPANSION_CHARS for ch in token) or token.startswith("~")
        return token, False, False, has_ambig

    out: list[str] = []
    quote: str | None = None
    saw_quote = False
    ambiguous = False
    for idx, ch in enumerate(token):
        if quote is None:
            if ch in ("'", '"'):
                quote = ch
                saw_quote = True
            elif ch in _UNQUOTED_EXPANSION_CHARS or (idx == 0 and ch == "~"):
                ambiguous = True
                out.append(ch)
            else:
                out.append(ch)
        elif ch == quote:
            quote = None
        else:
            out.append(ch)
    if quote is not None:
        ambiguous = True
    return "".join(out), saw_quote, False, ambiguous


def _invocation_cwd_from_args(args: Any) -> str | None:
    if isinstance(args, dict):
        for key in _CWD_ARG_KEYS:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _parse_create_invocation(
    tool_name: str,
    cmd_text: str,
    *,
    known_binstubs: frozenset[str] = frozenset(),
) -> tuple[Literal["none", "clean", "ambiguous"], bool]:
    """Quote-preserving parse returning ``(parse_kind, opted_out)``.

    Uses non-POSIX ``shlex`` so quoted literals (e.g. ``';'`` in
    ``printf '%s\\n' ';' 'agent-worktrees' 'create'``) retain their quotes and
    are never mistaken for shell operators or executed commands, while embedded
    quoted options (e.g. ``--no-'owner'``) still normalize to ``--no-owner``.
    Only a single, unchained ``agent-worktrees``/binstub ``create`` command
    with no directory changes, multi-line scripting, ambiguous quoting, or
    command substitution qualifies as ``"clean"``; ambiguous scripts containing
    ``create`` return ``"ambiguous"`` so callers keep them strictly report-only.
    """
    tool_lower = tool_name.strip().lower()
    if tool_lower not in _SHELL_TOOLS or not cmd_text:
        return "none", False
    allowed_execs = {"agent-worktrees"} | {name.casefold() for name in known_binstubs if name}
    active_lines = [
        raw.strip()
        for raw in cmd_text.splitlines()
        if raw.strip() and not raw.strip().startswith("#") and not raw.strip().startswith("//")
    ]
    if not active_lines:
        return "none", False

    found_create = False
    opted_out = False
    multi_command = len(active_lines) > 1
    has_subshell = False

    for line in active_lines:
        try:
            lexer = shlex.shlex(line, posix=False, punctuation_chars=";|&")
            lexer.whitespace_split = True
            raw_tokens = list(lexer)
        except ValueError:
            multi_command = True
            continue
        segments: list[list[str]] = []
        current: list[str] = []
        for raw_tok in raw_tokens:
            val, was_quoted, was_single, has_ambiguous = _unquote_shell_word(raw_tok)
            if (tool_lower == "cmd" and "!" in raw_tok) or (
                not was_single
                and (
                    "$(" in raw_tok
                    or "`" in raw_tok
                    or "$" in raw_tok
                    or (raw_tok.count("%") >= 2)
                    or (not was_quoted and raw_tok.startswith("@"))
                )
            ):
                has_subshell = True
            is_unquoted_op = (not was_quoted) and bool(raw_tok) and raw_tok[0] in ";|&"
            if is_unquoted_op:
                if raw_tok == "&" and not current:
                    # PowerShell call operator `& <exe> ...` at start of segment
                    continue
                multi_command = True
                if current:
                    segments.append(current)
                    current = []
                continue
            # Windows paths in the executable position (index 0) legitimately use backslashes;
            # backslash escapes inside later arguments remain ambiguous.
            if has_ambiguous and len(current) > 0:
                has_subshell = True
            current.append(val)
        if current:
            segments.append(current)
        if len(segments) > 1:
            multi_command = True

        for seg in segments:
            if not seg:
                continue
            exe = seg[0]
            base = Path(exe.replace("\\", "/")).name.casefold()
            for suffix in (".ps1", ".sh", ".exe", ".cmd", ".bat"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
                    break
            if base not in allowed_execs:
                continue
            idx = 1
            while idx < len(seg):
                tok = seg[idx]
                if tok in ("-p", "--project") and idx + 1 < len(seg):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            if idx < len(seg) and seg[idx].casefold() == "create":
                found_create = True
                for arg in seg[idx + 1 :]:
                    flag_name, _, _ = arg.partition("=")
                    if (
                        (len(flag_name) >= 6 and "--no-owner".startswith(flag_name))
                        or (len(flag_name) >= 4 and "--system".startswith(flag_name))
                        or (len(flag_name) >= 4 and "--owner-ref".startswith(flag_name))
                    ):
                        opted_out = True

    if not found_create:
        return "none", False
    if multi_command or has_subshell:
        return "ambiguous", opted_out
    return "clean", opted_out


def _corroborates_creation_result(
    rec: tracking.WorktreeRecord,
    result_txt: str,
) -> Literal["nonce", "branch-path", "none"]:
    """Require structured JSON creation output matching exact allocation identity."""
    if not result_txt or rec.worktree_id not in result_txt:
        return "none"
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
    if (
        parsed.get("replayed") is True
        or parsed.get("error")
        or parsed.get("ok") is False
        or parsed.get("success") is False
    ):
        return "none"
    top_status = parsed.get("status")
    if isinstance(top_status, str) and top_status.strip().lower() not in (
        "", "ok", "created", "complete", "completed", "succeeded", "active",
    ):
        return "none"
    for section_key in ("creation", "allocation", "worktree"):
        section = parsed.get(section_key)
        if isinstance(section, dict):
            if section.get("replayed") is True or section.get("error"):
                return "none"
            if section_key in ("creation", "allocation"):
                sec_status = section.get("status")
                if isinstance(sec_status, str) and sec_status.strip().lower() not in (
                    "", "ok", "created", "complete", "completed", "succeeded",
                ):
                    return "none"
    wt_obj = parsed.get("worktree") if isinstance(parsed.get("worktree"), dict) else parsed
    if not isinstance(wt_obj, dict) or wt_obj.get("id") != rec.worktree_id:
        return "none"
    res_repo = wt_obj.get("repo")
    if isinstance(res_repo, str) and res_repo.strip() and rec.repo and res_repo.strip() != rec.repo:
        return "none"
    res_nonce = wt_obj.get("creation_nonce")
    if isinstance(res_nonce, str) and res_nonce.strip() and rec.creation_nonce:
        if res_nonce.strip() != rec.creation_nonce:
            return "none"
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
) -> tuple[dict[tuple[str, str], dict[str, TranscriptMatch]], SweepStats]:
    """Bounded sweep of ``session-state/*/events*.jsonl`` for unowned bare worktrees."""
    stats = SweepStats()
    matches: dict[tuple[str, str], dict[str, TranscriptMatch]] = {
        (rec.repo, rec.worktree_id): {} for rec in targets
    }
    if not targets:
        return matches, stats
    if not session_state_dir.is_dir() or is_reparse_or_symlink(session_state_dir):
        stats.read_errors.append("session-state root unavailable or unsafe")
        return matches, stats

    targets_by_id: dict[str, list[tracking.WorktreeRecord]] = {}
    for rec in targets:
        targets_by_id.setdefault(rec.worktree_id, []).append(rec)
    needles = tuple(targets_by_id.keys())
    known_binstubs = frozenset(rec.repo for rec in targets if rec.repo)

    try:
        raw_entries = sorted(session_state_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        stats.read_errors.append(f"cannot list session-state root: {exc}")
        return matches, stats

    session_dirs: list[Path] = []
    for entry in raw_entries:
        if not safe_session_id(entry.name):
            continue
        if is_reparse_or_symlink(entry):
            stats.read_errors.append(f"{entry.name}: symlink/reparse session directory refused")
            continue
        if entry.is_dir():
            session_dirs.append(entry)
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

        pending_creates: dict[str, tuple[str, Literal["clean", "ambiguous"], bool, str | None, int, str]] = {}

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

            file_bytes = 0
            try:
                with ef.open("rb") as handle:
                    line_no = 0
                    while True:
                        remaining_total = max_total_bytes - stats.bytes_scanned
                        remaining_file = max_bytes_per_file - file_bytes
                        allowance = min(remaining_total, remaining_file)
                        raw_line = handle.readline(allowance + 1)
                        if not raw_line:
                            break
                        if len(raw_line) > allowance:
                            stats.bytes_scanned += allowance
                            stats.truncated = True
                            break
                        file_bytes += len(raw_line)
                        stats.bytes_scanned += len(raw_line)
                        line_no += 1
                        stripped = raw_line.decode("utf-8", errors="replace").strip()
                        if not stripped:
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
                            raw_args = data.get("arguments")
                            cmd_text = _command_text_from_args(raw_args)
                            if isinstance(call_id, str) and call_id:
                                parse_kind, opted_out = _parse_create_invocation(
                                    tool_name, cmd_text, known_binstubs=known_binstubs,
                                )
                                if parse_kind != "none":
                                    pending_creates[call_id] = (
                                        tool_name,
                                        parse_kind,
                                        opted_out,
                                        _invocation_cwd_from_args(raw_args),
                                        line_no,
                                        ef.name,
                                    )

                        hit_ids = [wt_id for wt_id in needles if wt_id in stripped]
                        if not hit_ids:
                            continue

                        for wt_id in hit_ids:
                            for rec in targets_by_id[wt_id]:
                                key = (rec.repo, rec.worktree_id)
                                match_entry = matches[key].setdefault(sid, TranscriptMatch(session_id=sid))
                                if ev_type == "tool.execution_complete":
                                    call_id = str(data.get("toolCallId") or "")
                                    ok = data.get("success") is True
                                    result_txt = _result_text(data)
                                    start_info = pending_creates.get(call_id)
                                    if start_info is not None and ok:
                                        tool_name, parse_kind, opted_out, inv_cwd, start_line, start_file = start_info
                                        corr = _corroborates_creation_result(rec, result_txt)
                                        if opted_out and corr in ("nonce", "branch-path"):
                                            match_entry.disqualified_opt_out = True
                                            match_entry.citations.append(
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
                                        elif parse_kind == "ambiguous" and corr in ("nonce", "branch-path"):
                                            match_entry.ambiguous_creation = True
                                            match_entry.citations.append(
                                                EvidenceCitation(
                                                    session_id=sid,
                                                    file=start_file,
                                                    line=start_line,
                                                    event_type="tool.execution_start",
                                                    tool_name=tool_name or None,
                                                    match_kind="creation-context-ambiguous",
                                                    detail=f"create invocation ran inside a chained/multi-command script for {rec.repo}/{wt_id} (report-only)",
                                                )
                                            )
                                        elif parse_kind == "clean" and corr in ("nonce", "branch-path"):
                                            match_entry.corroborated_creation = True
                                            if inv_cwd:
                                                match_entry.corroborated_cwds.append(inv_cwd)
                                            match_entry.citations.append(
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
                                                    detail=f"correlated create start ({start_file}:{start_line}) and completion for {rec.repo}/{wt_id}",
                                                )
                                            )
                                        else:
                                            match_entry.citations.append(
                                                EvidenceCitation(
                                                    session_id=sid,
                                                    file=ef.name,
                                                    line=line_no,
                                                    event_type=ev_type,
                                                    tool_name=tool_name or None,
                                                    match_kind="creation-uncorroborated",
                                                    detail=f"create completion mentioned {wt_id} without matching allocation proof",
                                                )
                                            )
                                    elif len(match_entry.citations) < 4:
                                        match_entry.citations.append(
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
                                elif ev_type == "tool.execution_start" and len(match_entry.citations) < 4:
                                    match_entry.citations.append(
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
