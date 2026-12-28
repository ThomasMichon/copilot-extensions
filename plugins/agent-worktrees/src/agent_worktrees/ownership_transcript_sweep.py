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
_AGENT_WORKTREES_EXEC_RE = re.compile(
    r"^\s*(?:&\s+)?(?:"
    r"['\"][^'\"]*(?:[/\\]|^)agent-worktrees(?:\.(?:ps1|sh|exe|cmd|bat))?['\"]"
    r"|(?:\S*[/\\])?agent-worktrees(?:\.(?:ps1|sh|exe|cmd|bat))?"
    r")(?:\s+(?:--project|-p)\s+\S+|\s+--\S+(?:=\S+)?)*\s+create(?=$|\s|[;|&)])",
    re.IGNORECASE,
)
_NO_OWNER_OPT_RE = re.compile(r"(?:^|\s)--(?:no-owner|system)(?=$|\s|[;|&)])")
_EXPLICIT_OWNER_OPT_RE = re.compile(r"(?:^|\s)--owner-ref(?:=|\s+)(['\"]?)([^\s;|&)]+)\1")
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

    local_errors: list[str] = []
    ws_cwd: str | None = None
    ws_branch: str | None = None
    ws_path = session_dir / "workspace.yaml"
    if ws_path.exists():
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
    if bind_path.exists():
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


def _parse_create_invocation(
    tool_name: str,
    cmd_text: str,
    *,
    known_binstubs: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    """Quote-aware parse returning ``(is_create, opted_out)``.

    Uses ``shlex`` with POSIX quoting and punctuation tokens so quoted strings
    (e.g. ``printf 'agent-worktrees create'``) never register as executed
    commands, while quoted flags (e.g. ``"--no-owner"``) are still recognized
    as explicit opt-outs. Unparseable shell lines return ``(False, False)``
    so ambiguous scripts stay advisory-only.
    """
    if tool_name.strip().lower() not in _SHELL_TOOLS or not cmd_text:
        return False, False
    allowed_execs = {"agent-worktrees"} | {name.casefold() for name in known_binstubs if name}
    found_create = False
    opted_out = False
    for raw_line in cmd_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";|&")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        # Split token stream on unquoted shell operators
        segments: list[list[str]] = []
        current: list[str] = []
        for tok in tokens:
            if tok in (";", "&&", "||", "|", "&") and current:
                if tok == "&" and not segments and len(current) == 0:
                    continue
                segments.append(current)
                current = []
            elif tok == "&" and not current:
                # PowerShell call operator `& <exe> ...`
                continue
            else:
                current.append(tok)
        if current:
            segments.append(current)

        for seg in segments:
            if not seg:
                continue
            exe = seg[0]
            # Strip directory path and known script/executable suffixes
            base = Path(exe.replace("\\", "/")).name.casefold()
            for suffix in (".ps1", ".sh", ".exe", ".cmd", ".bat"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
                    break
            if base not in allowed_execs:
                continue
            # Walk leading flags before the subcommand verb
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
                    if arg in ("--no-owner", "--system", "--owner-ref") or arg.startswith("--owner-ref="):
                        opted_out = True
    return found_create, opted_out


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

        pending_creates: dict[str, tuple[str, bool, int, str]] = {}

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
                            cmd_text = _command_text_from_args(data.get("arguments"))
                            if isinstance(call_id, str) and call_id:
                                is_create, opted_out = _parse_create_invocation(
                                    tool_name, cmd_text, known_binstubs=known_binstubs,
                                )
                                if is_create:
                                    pending_creates[call_id] = (tool_name, opted_out, line_no, ef.name)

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
                                        tool_name, opted_out, start_line, start_file = start_info
                                        corr = _corroborates_creation_result(rec, result_txt)
                                        if opted_out:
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
                                        elif corr in ("nonce", "branch-path"):
                                            match_entry.corroborated_creation = True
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
