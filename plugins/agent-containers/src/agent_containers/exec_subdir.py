"""Validated relative subdirectory targeting for ``agent-containers exec``."""

from __future__ import annotations

import os
import posixpath
import re
import shlex

AGENT_CONTAINERS_EXEC_SUBDIR_ENV = "AGENT_CONTAINERS_EXEC_SUBDIR"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _split_top_level_statements(command: str) -> list[tuple[str, str]]:
    """Split *command* on unquoted ``;`` and ``&&`` while rejecting unsupported compound syntax.

    Returns a list of ``(statement_text, separator)`` pairs where ``separator``
    is ``";"``, ``"&&"``, or ``""`` (for the final statement). Raises
    ``ValueError`` on newlines, subshells ``(...)``, brace groups ``{ ...; }``,
    pipelines ``|``, fallback chains ``||``, or background ``&``.
    """
    if "\n" in command or "\r" in command:
        raise ValueError("exec subdir targeting does not support multiline acp_command")
    n = len(command)
    pos = 0
    stmt_start = 0
    statements: list[tuple[str, str]] = []
    in_single = False
    in_double = False
    in_backtick = False
    subst_depth = 0
    while pos < n:
        ch = command[pos]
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
            elif ch == "$" and pos + 1 < n and command[pos + 1] == "(":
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
            elif ch == "$" and pos + 1 < n and command[pos + 1] == "(":
                subst_depth += 1
                pos += 2
            elif ch == "\\" and pos + 1 < n:
                pos += 2
            elif ch in "()|":
                raise ValueError(
                    "exec subdir targeting does not support compound shell forms"
                )
            elif command[pos : pos + 2] == "&&":
                statements.append((command[stmt_start:pos].strip(), "&&"))
                pos += 2
                stmt_start = pos
            elif ch == "&":
                raise ValueError(
                    "exec subdir targeting does not support compound shell forms"
                )
            elif ch == ";":
                statements.append((command[stmt_start:pos].strip(), ";"))
                pos += 1
                stmt_start = pos
            else:
                pos += 1
    if in_single or in_double or in_backtick or subst_depth != 0:
        raise ValueError("exec subdir targeting received an unterminated shell expression")
    tail = command[stmt_start:].strip()
    if tail:
        statements.append((tail, ""))
    if not statements:
        raise ValueError("exec subdir targeting requires a non-empty acp_command")
    for text, _sep in statements:
        if not text:
            raise ValueError("exec subdir targeting does not support empty shell statements")
        first = shlex.split(text, posix=True)[:1]
        if first in (["{"], ["}"]):
            raise ValueError("exec subdir targeting does not support brace-group shell forms")
    return statements


def _is_cd_statement(text: str) -> bool:
    words = shlex.split(text, posix=True)
    if not words or words[0] != "cd":
        return False
    rest = words[2:] if len(words) >= 2 and words[1] == "--" else words[1:]
    return len(rest) == 1


def _is_env_prefix_statement(text: str) -> bool:
    words = shlex.split(text, posix=True)
    return bool(words) and words[0] in {"unset", "export"}


def _retarget_simple_command(acp_command: str, guard: str) -> str:
    """Place *guard* directly before the single launch command, rejecting compound forms."""
    statements = _split_top_level_statements(acp_command)
    prefix_parts: list[str] = []
    idx = 0
    while idx < len(statements) - 1 and _is_env_prefix_statement(statements[idx][0]):
        text, sep = statements[idx]
        prefix_parts.append(f"{text}{sep} ")
        idx += 1
    if idx < len(statements) - 1 and _is_cd_statement(statements[idx][0]):
        idx += 1
    if idx != len(statements) - 1:
        raise ValueError(
            "exec subdir targeting requires a simple launch command, "
            "not a compound shell expression"
        )
    launch_text, trailing_sep = statements[idx]
    if trailing_sep or _is_cd_statement(launch_text):
        raise ValueError(
            "exec subdir targeting requires a simple launch command, "
            "not a compound shell expression"
        )
    return "".join(prefix_parts) + guard + launch_text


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
    return _retarget_simple_command(acp_command, guard)
