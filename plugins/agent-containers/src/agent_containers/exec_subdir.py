"""Validated relative subdirectory targeting for ``agent-containers exec``."""

from __future__ import annotations

import os
import posixpath
import re
import shlex

AGENT_CONTAINERS_EXEC_SUBDIR_ENV = "AGENT_CONTAINERS_EXEC_SUBDIR"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _skip_shell_word(text: str, pos: int) -> int:
    """Advance *pos* past one POSIX shell word, honoring quotes, escapes, and $(...)/`...`."""
    n = len(text)
    in_single = False
    in_double = False
    in_backtick = False
    subst_depth = 0
    while pos < n:
        ch = text[pos]
        if in_single:
            if ch == "'":
                in_single = False
            pos += 1
        elif in_backtick:
            if ch == "\\" and pos + 1 < n:
                pos += 2
            elif ch == "`":
                in_backtick = False
                pos += 1
            else:
                pos += 1
        elif in_double:
            if ch == "\\" and pos + 1 < n:
                pos += 2
            elif ch == "$" and pos + 1 < n and text[pos + 1] == "(":
                subst_depth += 1
                pos += 2
            elif ch == ")" and subst_depth > 0:
                subst_depth -= 1
                pos += 1
            elif ch == "`":
                in_backtick = True
                pos += 1
            elif ch == '"' and subst_depth == 0:
                in_double = False
                pos += 1
            else:
                pos += 1
        elif subst_depth > 0:
            if ch == "'":
                in_single = True
                pos += 1
            elif ch == '"':
                in_double = True
                pos += 1
            elif ch == "\\" and pos + 1 < n:
                pos += 2
            elif ch == "(":
                subst_depth += 1
                pos += 1
            elif ch == ")":
                subst_depth -= 1
                pos += 1
            else:
                pos += 1
        else:
            if ch == "'":
                in_single = True
                pos += 1
            elif ch == '"':
                in_double = True
                pos += 1
            elif ch == "`":
                in_backtick = True
                pos += 1
            elif ch == "$" and pos + 1 < n and text[pos + 1] == "(":
                subst_depth += 1
                pos += 2
            elif ch == "\\" and pos + 1 < n:
                pos += 2
            elif ch in " \t\r\n;|&<>()":
                break
            else:
                pos += 1
    return pos


def _find_final_command_placement(command: str) -> tuple[int, int]:
    """Return ``(replace_start, replace_end)`` immediately before the final top-level command.

    If the immediately preceding top-level command is ``cd [--] <dir> (&&|;)``,
    the returned span covers that ``cd`` (replacing it). Otherwise it returns a
    zero-width insertion point right before the final top-level command so any
    earlier brace groups or setup commands cannot leave the final command in
    the wrong working directory.
    """
    n = len(command)
    pos = 0
    at_cmd_start = True
    paren_depth = 0
    brace_depth = 0
    prev_cd_span: tuple[int, int] | None = None
    final_cmd_start = 0
    while pos < n:
        while pos < n and command[pos] in " \t":
            pos += 1
        if pos >= n:
            break
        if command[pos] == "(":
            if paren_depth == 0 and brace_depth == 0 and at_cmd_start:
                final_cmd_start = pos
                prev_cd_span = None
            paren_depth += 1
            pos += 1
            at_cmd_start = True
            continue
        if command[pos] == ")":
            if paren_depth > 0:
                paren_depth -= 1
            pos += 1
            at_cmd_start = False
            continue
        if command[pos] in ";\n":
            pos += 1
            at_cmd_start = True
            continue
        if command[pos : pos + 2] == "&&":
            pos += 2
            at_cmd_start = True
            continue
        if command[pos : pos + 2] == "||" or command[pos] == "|":
            pos += 2 if command[pos : pos + 2] == "||" else 1
            at_cmd_start = True
            continue
        cmd_start = pos
        word_end = _skip_shell_word(command, pos)
        word = command[pos:word_end]
        pos = word_end
        if at_cmd_start and word == "{":
            if paren_depth == 0 and brace_depth == 0:
                final_cmd_start = cmd_start
                prev_cd_span = None
            brace_depth += 1
            at_cmd_start = True
            continue
        if at_cmd_start and word == "}":
            if brace_depth > 0:
                brace_depth -= 1
            at_cmd_start = False
            continue
        if paren_depth == 0 and brace_depth == 0 and at_cmd_start:
            if word == "cd":
                scan = pos
                while scan < n and command[scan] in " \t":
                    scan += 1
                arg_end = _skip_shell_word(command, scan)
                if command[scan:arg_end] == "--":
                    scan = arg_end
                    while scan < n and command[scan] in " \t":
                        scan += 1
                    arg_end = _skip_shell_word(command, scan)
                if arg_end > scan:
                    sep = arg_end
                    while sep < n and command[sep] in " \t":
                        sep += 1
                    if command[sep : sep + 2] == "&&":
                        sep += 2
                        while sep < n and command[sep] in " \t":
                            sep += 1
                        prev_cd_span = (cmd_start, sep)
                        final_cmd_start = sep
                        pos = sep
                        at_cmd_start = True
                        continue
                    if sep < n and command[sep] == ";":
                        sep += 1
                        while sep < n and command[sep] in " \t":
                            sep += 1
                        prev_cd_span = (cmd_start, sep)
                        final_cmd_start = sep
                        pos = sep
                        at_cmd_start = True
                        continue
            if prev_cd_span is None or prev_cd_span[1] != cmd_start:
                prev_cd_span = None
            final_cmd_start = cmd_start
        at_cmd_start = False
        if word_end == cmd_start:
            pos += 1
    if prev_cd_span is not None and prev_cd_span[1] == final_cmd_start:
        return prev_cd_span
    return (final_cmd_start, final_cmd_start)


def normalize_exec_subdir(raw: str | None) -> str | None:
    """Validate and normalize a repository-relative POSIX subdirectory path."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be a string")
    if _CONTROL_RE.search(raw):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} contains control characters")
    value = raw.strip()
    if not value:
        return None
    if _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(
            f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be relative, not drive-qualified"
        )
    if value.startswith("/") or value.startswith("\\"):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be relative, not rooted")
    normalized = value.replace("\\", "/").rstrip("/")
    if not normalized:
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must name a subdirectory")
    segments = [segment for segment in normalized.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(
            f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} cannot contain '.' or '..' traversal"
        )
    return "/".join(segments)


def resolve_exec_subdir() -> str | None:
    """Read and validate ``AGENT_CONTAINERS_EXEC_SUBDIR`` from the environment."""
    return normalize_exec_subdir(os.environ.get(AGENT_CONTAINERS_EXEC_SUBDIR_ENV))


def resolve_exec_target_cwd(workspace_folder: str, subdir: str | None) -> str:
    """Resolve validated POSIX *subdir* beneath *workspace_folder* without escaping it."""
    if (
        not isinstance(workspace_folder, str)
        or not workspace_folder.startswith("/")
        or "\0" in workspace_folder
    ):
        raise ValueError("exec subdir targeting requires an absolute POSIX workspace_folder")
    base = posixpath.normpath(workspace_folder)
    rel = normalize_exec_subdir(subdir)
    if not rel:
        return base
    target_cwd = posixpath.normpath(posixpath.join(base, rel))
    prefix = base.rstrip("/") + "/"
    if not target_cwd.startswith(prefix):
        raise ValueError(f"subdir '{rel}' escapes workspace root '{workspace_folder}'")
    return target_cwd


def subdir_containment_check(workspace_folder: str, target_cwd: str) -> str:
    """Return a POSIX shell guard checking *target_cwd* stays in *workspace_folder*."""
    base = posixpath.normpath(workspace_folder)
    root_q = shlex.quote(base)
    sub_q = shlex.quote(target_cwd)
    return (
        f"(_ab_root=$(cd -P -- {root_q} && pwd -P) && "
        f"_ab_sub=$(cd -P -- {sub_q} && pwd -P) && "
        'case "$_ab_sub" in "$_ab_root"/*) ;; '
        '*) echo "subdir escapes workspace root" >&2; exit 1 ;; esac) '
        '|| { echo "subdir resolution failed" >&2; exit 1; }'
    )


def retarget_exec_subdir(acp_command: str, workspace_folder: str, subdir: str | None) -> str:
    """Retarget *acp_command* into *subdir* under *workspace_folder* with symlink guarding."""
    rel = normalize_exec_subdir(subdir)
    if not rel:
        return acp_command
    target_cwd = resolve_exec_target_cwd(workspace_folder, rel)
    sub_q = shlex.quote(target_cwd)
    guard = f"{subdir_containment_check(workspace_folder, target_cwd)} && cd -- {sub_q} && "
    start, end = _find_final_command_placement(acp_command)
    return acp_command[:start] + guard + acp_command[end:]
