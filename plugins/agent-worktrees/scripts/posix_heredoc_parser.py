"""POSIX heredoc parsing and unquoted-heredoc expansion extraction for shell guards."""

from __future__ import annotations

import os
import re
from collections.abc import Callable

_HEREDOC_LINE_CONT = re.compile(r"(\\+)\r?\n")


def _charge_budget(scan_budget: list[int] | None, amount: int = 1) -> None:
    if scan_budget is not None:
        scan_budget[0] -= amount
        if scan_budget[0] < 0:
            raise ValueError("shell substitution scan budget exhausted")


def parse_posix_heredoc_delim(text: str, index: int) -> tuple[str, bool, bool, int] | None:
    """Parse ``<<[-][ \\t]*<word>`` at ``index``; return ``(delim, strip_tabs, quoted, end)``."""
    if not text.startswith("<<", index):
        return None
    if index + 2 < len(text) and text[index + 2] in {"<", "="}:
        return None
    cursor = index + 2
    strip_tabs = False
    if cursor < len(text) and text[cursor] == "-":
        strip_tabs = True
        cursor += 1
    while cursor < len(text) and text[cursor] in {" ", "\t"}:
        cursor += 1
    if cursor >= len(text) or text[cursor] in {"\n", "\r", ";", "|", "&", "(", ")", "<", ">"}:
        return None
    delim_chars: list[str] = []
    quoted = False
    quote: str | None = None
    while cursor < len(text):
        ch = text[cursor]
        if quote is not None:
            if ch == quote:
                quote = None
            elif (
                quote == '"'
                and ch == "\\"
                and cursor + 1 < len(text)
                and text[cursor + 1] in {'"', "\\", "$", "`", "\n"}
            ):
                if text[cursor + 1] != "\n":
                    delim_chars.append(text[cursor + 1])
                cursor += 1
            else:
                delim_chars.append(ch)
            cursor += 1
            continue
        if ch in {" ", "\t", "\n", "\r", ";", "|", "&", "(", ")", "<", ">"}:
            break
        if ch in {"'", '"'}:
            quoted = True
            quote = ch
            cursor += 1
            continue
        if ch == "\\" and cursor + 1 < len(text):
            if text[cursor + 1] == "\n":
                cursor += 2
                continue
            if text[cursor + 1:cursor + 3] == "\r\n":
                cursor += 3
                continue
            quoted = True
            delim_chars.append(text[cursor + 1])
            cursor += 2
            continue
        delim_chars.append(ch)
        cursor += 1
    if quote is not None or not delim_chars:
        return None
    return "".join(delim_chars), strip_tabs, quoted, cursor


def _has_odd_trailing_backslashes(line: str) -> bool:
    count = 0
    idx = len(line) - 1
    while idx >= 0 and line[idx] == "\\":
        count += 1
        idx -= 1
    return count % 2 == 1


def consume_posix_heredoc_bodies(
    text: str,
    nl_index: int,
    pending: list[tuple[str, bool, bool]],
    *,
    scan_budget: list[int] | None = None,
) -> tuple[int, list[tuple[str, bool]], bool]:
    """Consume queued POSIX heredoc bodies starting after ``nl_index``."""
    cursor = nl_index + 1
    blocks: list[tuple[str, bool]] = []
    unterminated = False
    for delim, strip_tabs, quoted in pending:
        lines: list[str] = []
        matched = False
        while cursor < len(text):
            if not quoted:
                # For unquoted heredocs, Bash folds backslash-newline continuations
                # into logical lines before matching the terminator.
                logical_parts: list[str] = []
                raw_chunk: list[str] = []
                while cursor < len(text):
                    nl = text.find("\n", cursor)
                    line_end = len(text) if nl < 0 else nl
                    raw_line = text[cursor:line_end]
                    _charge_budget(
                        scan_budget, max(1, (line_end - cursor) + (1 if nl >= 0 else 0)),
                    )
                    cursor = len(text) if nl < 0 else nl + 1
                    raw_chunk.append(raw_line + ("\n" if nl >= 0 else ""))
                    stripped_cr = raw_line.rstrip("\r")
                    if nl >= 0 and _has_odd_trailing_backslashes(stripped_cr):
                        logical_parts.append(stripped_cr[:-1])
                        continue
                    logical_parts.append(stripped_cr)
                    break
                candidate = "".join(logical_parts)
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == delim:
                    matched = True
                    break
                lines.extend(raw_chunk)
                continue
            nl = text.find("\n", cursor)
            line_end = len(text) if nl < 0 else nl
            raw_line = text[cursor:line_end]
            _charge_budget(scan_budget, max(1, (line_end - cursor) + (1 if nl >= 0 else 0)))
            candidate = raw_line.rstrip("\r")
            if strip_tabs:
                candidate = candidate.lstrip("\t")
            cursor = len(text) if nl < 0 else nl + 1
            if candidate == delim:
                matched = True
                break
            lines.append(raw_line + ("\n" if nl >= 0 else ""))
        if not matched:
            unterminated = True
        blocks.append(("".join(lines), quoted))
    return cursor, blocks, unterminated


def _heredoc_fd(command: str, lt_index: int) -> int:
    """Return the explicit numeric fd preceding ``<<`` (default 0 for stdin)."""
    end = lt_index
    start = end
    while start > 0 and command[start - 1].isdigit():
        start -= 1
    if start == end:
        return 0
    if start > 0 and not (command[start - 1].isspace() or command[start - 1] in ";|&({}"):
        return 0
    return int(command[start:end])


def posix_strip_heredocs(
    command: str,
    *,
    expr_end: Callable[..., int | None],
    scan_budget: list[int] | None = None,
) -> tuple[str, list[tuple[int, str, str, bool, int, int]], bool]:
    """Mask POSIX heredoc body payloads out of ``command`` and return extracted blocks.

    Each block tuple is ``(header_id, header_line, body, is_quoted, fd, header_offset)``.
    """
    out: list[str] = []
    blocks: list[tuple[int, str, str, bool, int, int]] = []
    pending: list[tuple[str, bool, bool]] = []
    pending_meta: list[tuple[int, int]] = []
    quote: str | None = None
    arith_depth = 0
    line_buf: list[str] = []
    header_id = 0
    cursor = 0
    unterminated = False
    while cursor < len(command):
        _charge_budget(scan_budget)
        ch = command[cursor]
        if quote in {"'", "ansi"}:
            if quote == "ansi" and ch == "\\" and cursor + 1 < len(command):
                chunk = command[cursor:cursor + 2]
                out.append(chunk)
                line_buf.append(chunk)
                cursor += 2
                continue
            out.append(ch)
            line_buf.append(ch)
            if ch == "'":
                quote = None
            cursor += 1
            continue
        if ch == "\\" and cursor + 1 < len(command):
            pair = command[cursor:cursor + 2]
            out.append(pair)
            line_buf.append(pair)
            cursor += 2
            continue
        if quote == '"':
            if command.startswith("$((", cursor):
                end = expr_end(command, cursor, "$((", "bash", scan_budget=scan_budget)
                if end is not None:
                    chunk = command[cursor:end]
                    out.append(chunk)
                    line_buf.append(chunk)
                    cursor = end
                    continue
            if command.startswith(("$(", "${"), cursor) or ch == "`":
                pref = "`" if ch == "`" else command[cursor:cursor + 2]
                end = expr_end(command, cursor, pref, "bash", scan_budget=scan_budget)
                if end is not None:
                    chunk = command[cursor:end]
                    out.append(chunk)
                    line_buf.append(chunk)
                    cursor = end
                    continue
            out.append(ch)
            line_buf.append(ch)
            if ch == '"':
                quote = None
            cursor += 1
            continue
        if ch == "#" and (
            cursor == 0 or command[cursor - 1].isspace() or command[cursor - 1] in ";|&({}`"
        ):
            nl = command.find("\n", cursor)
            end = len(command) if nl < 0 else nl
            chunk = command[cursor:end]
            out.append(chunk)
            line_buf.append(chunk)
            cursor = end
            continue
        if command.startswith("$'", cursor):
            quote = "ansi"
            out.append("$'")
            line_buf.append("$'")
            cursor += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            out.append(ch)
            line_buf.append(ch)
            cursor += 1
            continue
        if command.startswith("$((", cursor) or command.startswith("((", cursor):
            pref = "$((" if command.startswith("$((", cursor) else "(("
            end = expr_end(command, cursor, pref, "bash", scan_budget=scan_budget)
            if end is not None:
                chunk = command[cursor:end]
                out.append(chunk)
                line_buf.append(chunk)
                cursor = end
                continue
            arith_depth += 1
            out.append(pref)
            line_buf.append(pref)
            cursor += len(pref)
            continue
        if arith_depth and command.startswith("))", cursor):
            arith_depth -= 1
            out.append("))")
            line_buf.append("))")
            cursor += 2
            continue
        if command.startswith(("$(", "${", "<(", ">("), cursor) or ch == "`":
            pref = "`" if ch == "`" else command[cursor:cursor + 2]
            end = expr_end(command, cursor, pref, "bash", scan_budget=scan_budget)
            if end is not None:
                chunk = command[cursor:end]
                out.append(chunk)
                line_buf.append(chunk)
                cursor = end
                continue
        if not arith_depth and command.startswith("<<<", cursor):
            out.append("<<<")
            line_buf.append("<<<")
            cursor += 3
            continue
        if not arith_depth and command.startswith("<<", cursor):
            parsed = parse_posix_heredoc_delim(command, cursor)
            if parsed is not None:
                delim, strip_tabs, quoted, end_idx = parsed
                fd = _heredoc_fd(command, cursor)
                header_offset = sum(len(part) for part in line_buf)
                pending.append((delim, strip_tabs, quoted))
                pending_meta.append((fd, header_offset))
                chunk = command[cursor:end_idx]
                out.append(chunk)
                line_buf.append(chunk)
                cursor = end_idx
                continue
        if ch == "\n":
            out.append("\n")
            header = "".join(line_buf)
            line_buf = []
            if pending:
                header_id += 1
                new_cursor, consumed, body_unterm = consume_posix_heredoc_bodies(
                    command, cursor, pending, scan_budget=scan_budget,
                )
                unterminated = unterminated or body_unterm
                if body_unterm:
                    # Do not mask an unterminated heredoc body; leave trailing text visible.
                    out.append(command[cursor + 1:new_cursor])
                else:
                    for (body, is_quoted), (fd, h_off) in zip(consumed, pending_meta, strict=True):
                        blocks.append((header_id, header, body, is_quoted, fd, h_off))
                pending = []
                pending_meta = []
                cursor = new_cursor
                continue
            cursor += 1
            continue
        out.append(ch)
        line_buf.append(ch)
        cursor += 1
    if pending:
        unterminated = True
    return "".join(out), blocks, unterminated


def _scan_heredoc_region(
    text: str,
    start: int,
    *,
    stop_at_brace: bool,
    expr_end: Callable[..., int | None],
    scan_budget: list[int] | None,
    out: list[str],
) -> int:
    """Scan an unquoted POSIX heredoc body (or nested ``${...}``) under heredoc quoting rules."""
    cursor = start
    while cursor < len(text):
        _charge_budget(scan_budget)
        ch = text[cursor]
        if ch == "\\" and cursor + 1 < len(text):
            nxt = text[cursor + 1]
            if nxt in {"$", "`", "\\"} or (stop_at_brace and nxt == "}"):
                cursor += 2
                continue
        if stop_at_brace and ch == "}":
            return cursor + 1
        if text.startswith("$((", cursor):
            end = expr_end(text, cursor, "$((", "bash", scan_budget=scan_budget)
            if end is None:
                raise ValueError("unterminated shell arithmetic expansion")
            _scan_heredoc_region(
                text[cursor + 3:end - 2], 0,
                stop_at_brace=False, expr_end=expr_end, scan_budget=scan_budget, out=out,
            )
            cursor = end
            continue
        if text.startswith("$(", cursor):
            end = expr_end(text, cursor, "$(", "bash", scan_budget=scan_budget)
            if end is None:
                raise ValueError("unterminated shell substitution")
            out.append(text[cursor + 2:end - 1])
            cursor = end
            continue
        if text.startswith("${", cursor):
            cursor = _scan_heredoc_region(
                text, cursor + 2, stop_at_brace=True,
                expr_end=expr_end, scan_budget=scan_budget, out=out,
            )
            continue
        if ch == "`":
            end = expr_end(text, cursor, "`", "bash", scan_budget=scan_budget)
            if end is None:
                raise ValueError("unterminated backtick substitution")
            inner = text[cursor + 1:end - 1]
            out.append(re.sub(r'\\([$"`\\])', r"\1", inner))
            cursor = end
            continue
        cursor += 1
    if stop_at_brace:
        raise ValueError("unterminated parameter expansion in heredoc")
    return cursor


def scan_posix_heredoc_expansions(
    body: str,
    *,
    expr_end: Callable[..., int | None],
    scan_budget: list[int] | None = None,
) -> list[str]:
    """Extract executable command substitutions from an unquoted POSIX heredoc body."""
    # Fold line continuations ONLY for odd runs of trailing backslashes.
    folded = _HEREDOC_LINE_CONT.sub(
        lambda m: m.group(1)[:-1] if len(m.group(1)) % 2 == 1 else m.group(0),
        body,
    )
    out: list[str] = []
    _scan_heredoc_region(
        folded, 0, stop_at_brace=False, expr_end=expr_end, scan_budget=scan_budget, out=out,
    )
    return out


_FD_OPERAND_RE = re.compile(r"^/(?:dev|proc/self)/fd/(\d+)$")
_STDIN_OPERANDS = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "-"})


def posix_shell_script_fd(tokens: list[str]) -> tuple[str, int] | None:
    """Return ``(shell, fd)`` iff ``tokens`` runs bash/sh executing commands from ``fd``."""
    if not tokens:
        return None
    idx = 0
    while idx < len(tokens) and os.path.basename(tokens[idx]).lower() in {"env", "command"}:
        idx += 1
        while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
            if tokens[idx] == "--":
                idx += 1
                break
            idx += 1
    if idx >= len(tokens):
        return None
    exe = os.path.basename(tokens[idx]).lower()
    if exe not in {"bash", "sh"}:
        return None
    force_stdin = False
    noexec = False
    script_operand: str | None = None
    i = idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"--help", "--version", "-c", "--command"}:
            return None
        if tok in {"-n", "--noexec"}:
            noexec = True
            i += 1
            continue
        if tok == "+n":
            noexec = False
            i += 1
            continue
        if tok == "--":
            if not force_stdin and i + 1 < len(tokens):
                script_operand = tokens[i + 1]
            break
        if tok in {"-o", "+o"}:
            if i + 1 < len(tokens) and tokens[i + 1].lower() == "noexec":
                noexec = tok == "-o"
            i += 2
            continue
        if tok in {"--rcfile", "--init-file"}:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if len(tok) > 1 and tok[0] in {"-", "+"}:
            flags = tok[1:]
            if tok[0] == "-" and "c" in flags:
                return None
            if "n" in flags:
                noexec = tok[0] == "-"
            if tok[0] == "-" and "s" in flags:
                force_stdin = True
            i += 1
            continue
        if not force_stdin:
            script_operand = tok
        break
    if noexec:
        return None
    if script_operand is None or script_operand in _STDIN_OPERANDS:
        return exe, 0
    if (m := _FD_OPERAND_RE.fullmatch(script_operand)) is not None:
        return exe, int(m.group(1))
    return None


def posix_shell_reads_stdin(tokens: list[str]) -> str | None:
    """Return ``'bash'``/``'sh'`` iff ``tokens`` runs a POSIX shell reading commands from stdin."""
    res = posix_shell_script_fd(tokens)
    return res[0] if res is not None and res[1] == 0 else None


def split_top_level_pipelines_with_spans(line: str) -> list[tuple[int, int, str]]:
    """Split a POSIX header line on top-level ``;``, ``&&``, ``||``, ``&`` with offsets."""
    pipelines: list[tuple[int, int, str]] = []
    start = 0
    quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < len(line):
            i += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if line[i:i + 2] in {"&&", "||"}:
            pipelines.append((start, i, line[start:i]))
            i += 2
            start = i
            continue
        if ch in {";", "&"} and not (i > 0 and line[i - 1] in {"<", ">"}):
            pipelines.append((start, i, line[start:i]))
            i += 1
            start = i
            continue
        i += 1
    if start <= len(line):
        pipelines.append((start, len(line), line[start:]))
    return pipelines


def _split_pipe_stages_with_spans(pipeline: str, base_offset: int) -> list[tuple[int, int, str]]:
    """Split a pipeline on top-level single ``|`` into ``(start, end, text)`` spans."""
    stages: list[tuple[int, int, str]] = []
    start = 0
    quote: str | None = None
    i = 0
    while i < len(pipeline):
        ch = pipeline[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(pipeline):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < len(pipeline):
            i += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if ch == "|" and pipeline[i:i + 2] != "||":
            stages.append((base_offset + start, base_offset + i, pipeline[start:i]))
            i += 1
            start = i
            continue
        i += 1
    stages.append((base_offset + start, base_offset + len(pipeline), pipeline[start:]))
    return stages


_SAFE_NON_INTERPRETER_DATA_EXES = frozenset({
    "cat", "tee", "gh", "agent-pull-requests", "agent-worktrees",
    "printf", "echo", "head", "tail", "wc", "grep", "rg", "sed", "tr", "sort", "uniq",
    "cut", "paste", "jq", "base64", "sha256sum", "md5sum", "git", "curl", "http",
    "cp", "mv", "diff", "patch", "true", "false", ":",
})
_INPUT_REDIR_RE = re.compile(
    r"(?:(?P<fd>\d+))?(?P<op><<<|<<|<&|<>|<)[ \t]*(?P<dup>\d+|-)?",
)


def _strip_unquoted_comment(line: str) -> str:
    """Strip a trailing unquoted POSIX ``# ...`` comment from ``line``, preserving offsets."""
    quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < len(line):
            i += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1].isspace() or line[i - 1] in ";|&({}"):
            return line[:i]
        i += 1
    return line


def _stage_effective_fds(
    stage_text: str,
    stage_start: int,
    heredocs_by_offset: dict[int, int],
) -> tuple[dict[int, int | None], bool]:
    """Simulate left-to-right input redirections on one simple command stage.

    Returns ``(fd_source_map, stdin_redirected)``.
    """
    fd_source: dict[int, int | None] = {}
    stdin_redirected = False
    clean_stage = _strip_unquoted_comment(stage_text)
    masked = list(clean_stage)
    quote: str | None = None
    i = 0
    while i < len(masked):
        ch = masked[i]
        if quote:
            masked[i] = " "
            if ch == "\\" and quote == '"' and i + 1 < len(masked):
                masked[i + 1] = " "
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < len(masked):
            masked[i] = " "
            masked[i + 1] = " "
            i += 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            masked[i] = " "
            i += 1
            continue
        i += 1
    scan_text = "".join(masked)
    for m in _INPUT_REDIR_RE.finditer(scan_text):
        fd_raw = m.group("fd")
        fd_start = m.start("fd") if fd_raw is not None else m.start("op")
        if fd_raw is not None and fd_start > 0 and not (
            scan_text[fd_start - 1].isspace() or scan_text[fd_start - 1] in ";|&({}"
        ):
            fd = 0
        else:
            fd = int(fd_raw) if fd_raw is not None else 0
        op = m.group("op")
        op_abs = stage_start + m.start("op")
        if fd == 0:
            stdin_redirected = True
        if op == "<<":
            fd_source[fd] = heredocs_by_offset.get(op_abs)
        elif op == "<&":
            dup = m.group("dup")
            if dup is not None and dup.isdigit():
                fd_source[fd] = fd_source.get(int(dup))
            else:
                fd_source[fd] = None
        else:
            fd_source[fd] = None
    return fd_source, stdin_redirected


_HEAD_TAIL_VALUE_OPTS = frozenset({"-n", "-c", "--lines", "--bytes"})
_NON_FORWARDING_SINKS = frozenset({"true", "false", ":"})


def _filter_reads_stdin(exe: str, tokens: list[str]) -> bool:
    """Return True iff a filter (e.g. cat/head/tail) reads stdin rather than file operands."""
    if exe in _NON_FORWARDING_SINKS:
        return False
    if exe not in {"cat", "head", "tail"}:
        # Fail closed for general filters (`sort`, `grep`, `uniq`, `sed`, `tee`, `tr`, `cut`, ...).
        return True
    i = 1
    after_dd = False
    has_file = False
    while i < len(tokens):
        tok = tokens[i]
        if not after_dd and tok == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and exe in {"head", "tail"} and tok in _HEAD_TAIL_VALUE_OPTS:
            i += 2
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            i += 1
            continue
        if tok == "-":
            return True
        has_file = True
        i += 1
    return not has_file


def _stage_invocation(
    stage_text: str,
    shell: str,
    scan_budget: list[int],
    inherited: dict[str, str],
    *,
    command_groups: Callable[[str, str], list[str]],
    literal_invocation: Callable[[str, str, list[int], dict[str, str]], list[str]],
) -> tuple[tuple[str, int] | None, list[str], dict[str, str]]:
    """Return ``((shell, fd)_or_None, tokens, effective_assignments)`` for one pipe stage."""
    # Strip trailing comments and normalize continuations + compact redirections.
    cleaned = _strip_unquoted_comment(stage_text)
    cleaned = re.sub(r"\\\r?\n", "", cleaned)
    # Remove redirections like `3<<'EOF'`, `<<'EOF'`, `<& 3`, `</dev/null` from argv tokens.
    _word = r"""(?:'[^']*'|"[^"]*"|\\.|[^\s;|&()<>]+)"""
    arg_text = re.sub(
        rf"""(?:(?<=^)|(?<=[\s;|&({{}}]))\d*(?:<<<\s*{_word}|<<-?\s*{_word}|<&\s*(?:\d+|-)|<>\s*{_word}|<\s*{_word})""",
        " ",
        cleaned,
    )
    arg_text = re.sub(rf"(?<=\S)<<-?\s*{_word}", " ", arg_text)
    all_tokens: list[str] = []
    assignments = dict(inherited)
    for group in command_groups(arg_text, shell):
        local_env = dict(inherited)
        tokens = literal_invocation(group, shell, scan_budget, local_env)
        if tokens:
            # Capture inline `env KEY=VAL ...` assignments as well.
            idx = 0
            while idx < len(tokens) and os.path.basename(tokens[idx]).lower() == "env":
                idx += 1
                while idx < len(tokens):
                    t = tokens[idx]
                    if t == "--":
                        idx += 1
                        break
                    if t in {"-u", "--unset"} and idx + 1 < len(tokens):
                        local_env[tokens[idx + 1].upper()] = ""
                        idx += 2
                        continue
                    if t.startswith("--unset="):
                        local_env[t.split("=", 1)[1].upper()] = ""
                        idx += 1
                        continue
                    if t in {"-i", "--ignore-environment"}:
                        local_env = {k: "" for k in local_env}
                        idx += 1
                        continue
                    if t.startswith("-"):
                        idx += 1
                        continue
                    if "=" in t and not t.startswith("="):
                        k, v = t.split("=", 1)
                        local_env[k] = v
                        idx += 1
                        continue
                    break
            if not all_tokens:
                all_tokens = tokens
                assignments = local_env
            target = posix_shell_script_fd(tokens)
            if target is not None:
                return target, tokens, local_env
    return None, all_tokens, assignments


def process_posix_heredocs(
    command: str,
    shell: str,
    inherited: dict[str, str],
    *,
    expr_end: Callable[..., int | None],
    shell_segments: Callable[[str, str], list[str]],
    command_groups: Callable[[str, str], list[str]],
    literal_invocation: Callable[[str, str, list[int], dict[str, str]], list[str]],
    scan_budget: list[int],
    pending: list[tuple[str, str, dict[str, str]]],
    substitutions: list[bool],
) -> str:
    """Strip POSIX heredoc payloads from ``command`` and queue executable expansions/stdin."""
    _ = shell_segments
    stripped, heredocs, unterminated = posix_strip_heredocs(
        command, expr_end=expr_end, scan_budget=scan_budget,
    )
    if unterminated:
        substitutions[0] = True
    by_header: dict[int, tuple[str, dict[int, int]]] = {}
    for idx, (hid, header_line, body, is_quoted, _fd, h_off) in enumerate(heredocs):
        if not is_quoted:
            expansions = scan_posix_heredoc_expansions(
                body, expr_end=expr_end, scan_budget=scan_budget,
            )
            substitutions[0] |= bool(expansions)
            pending.extend((expr, shell, dict(inherited)) for expr in expansions)
        if hid not in by_header:
            by_header[hid] = (header_line, {})
        by_header[hid][1][h_off] = idx

    # For each distinct header occurrence, resolve each pipeline and pipe stage independently.
    queued: set[tuple[int, str]] = set()
    for _hid, (header_line, offset_map) in by_header.items():
        clean_header = _strip_unquoted_comment(header_line)
        trimmed = clean_header.rstrip()
        trailing_pipe = trimmed.endswith("|") and not trimmed.endswith("||")
        for p_start, _p_end, p_text in split_top_level_pipelines_with_spans(clean_header):
            if "<<" not in p_text:
                continue
            stages = _split_pipe_stages_with_spans(p_text, p_start)
            pipe_carry: int | None = None
            pipe_env: dict[str, str] = dict(inherited)
            for s_start, _s_end, s_text in stages:
                fd_map, stdin_redir = _stage_effective_fds(s_text, s_start, offset_map)
                effective_in = fd_map.get(0) if stdin_redir else pipe_carry
                target_info, tokens, stage_env = _stage_invocation(
                    s_text, shell, scan_budget, inherited,
                    command_groups=command_groups, literal_invocation=literal_invocation,
                )
                exe = os.path.basename(tokens[0]).lower() if tokens else ""
                if target_info is not None:
                    target_shell, script_fd = target_info
                    src_idx = effective_in if script_fd == 0 else fd_map.get(script_fd)
                    if src_idx is not None:
                        key = (src_idx, target_shell)
                        if key not in queued:
                            queued.add(key)
                            substitutions[0] = True
                            pending.append((heredocs[src_idx][2], target_shell, dict(stage_env)))
                elif (
                    effective_in is not None
                    and exe not in _SAFE_NON_INTERPRETER_DATA_EXES
                    and exe not in {"bash", "sh"}
                ):
                    # Fail closed for unknown/obfuscated commands (e.g. `eval`).
                    key = (effective_in, shell)
                    if key not in queued:
                        queued.add(key)
                        substitutions[0] = True
                        pending.append((heredocs[effective_in][2], shell, dict(stage_env)))
                pipe_carry = effective_in if _filter_reads_stdin(exe, tokens) else None
                pipe_env = dict(stage_env)
            # If the pipeline continues across a newline (`cat <<'EOF' |\n...\nEOF\nbash`),
            # fail closed by queueing any carried stdin heredoc as shell source.
            if trailing_pipe and pipe_carry is not None:
                key = (pipe_carry, shell)
                if key not in queued:
                    queued.add(key)
                    substitutions[0] = True
                    pending.append((heredocs[pipe_carry][2], shell, dict(pipe_env)))
    return stripped


def requote_shell_tokens(tokens: list[str], shell: str) -> str | None:
    """Rebuild decoded arguments for ``shell``; ``None`` when ``cmd`` cannot quote one."""
    import shlex

    parts = []
    for token in tokens:
        if token and re.fullmatch(r"[\w./:@%+=,-]+", token):
            parts.append(token)
        elif shell == "cmd":
            if '"' in token:
                return None
            parts.append(f'"{token}"')
        elif shell in {"bash", "sh"}:
            parts.append(shlex.quote(token))
        else:
            parts.append("'" + token.replace("'", "''") + "'")
    return " ".join(parts)
