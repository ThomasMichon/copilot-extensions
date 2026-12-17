"""Shell segmentation helpers for :mod:`anchor_write_guard`."""

from __future__ import annotations

import re
from collections.abc import Callable

GIT_INTRINSIC_NONWRITE_COMMANDS = frozenset({
    "blame", "cat-file", "describe", "diff", "diff-files", "diff-index",
    "diff-tree", "fetch", "grep", "help", "log", "ls-files", "ls-remote",
    "ls-tree", "merge-base", "name-rev", "rev-list", "rev-parse", "show",
    "show-ref", "status", "version", "whatchanged",
})

_GIT_BRANCH_SAFE_LONG_FLAG = re.compile(
    r"""^(?:
        --list|--all|--remotes|--verbose|--show-current|
        --column(?:=\S+)?|--no-column|--ignore-case|--omit-empty|
        --no-abbrev|--no-color|--color(?:=\S+)?|--sort=\S+|--format=\S+|
        --abbrev=\S+|--points-at=\S+|--contains=\S+|--no-contains=\S+|
        --merged(?:=\S+)?|--no-merged(?:=\S+)?
    )$""",
    re.IGNORECASE | re.VERBOSE,
)
_GIT_BRANCH_SAFE_SHORT_CLUSTER = re.compile(r"^-[varil]+$", re.IGNORECASE)


def git_branch_invocation_is_readonly(args: list[str]) -> bool:
    """Whether every branch argument is a known read-only flag."""
    return all(
        not token
        or _GIT_BRANCH_SAFE_LONG_FLAG.match(token)
        or _GIT_BRANCH_SAFE_SHORT_CLUSTER.match(token)
        for token in args
    )


def _charge_budget(scan_budget: list[int] | None, amount: int = 1) -> None:
    if scan_budget is not None:
        scan_budget[0] -= amount
        if scan_budget[0] < 0:
            raise ValueError("shell substitution scan budget exhausted")


def _powershell_herestring_bounds(
    text: str, index: int, *, scan_budget: list[int] | None = None,
) -> tuple[int, int, int, str] | None:
    """Return ``(body_start, body_end, end, quote)`` for ``@'\\n...\\n'@`` or ``@"\\n...\\n"@``."""
    if index + 2 >= len(text) or text[index] != "@" or text[index + 1] not in {"'", '"'}:
        return None
    quote = text[index + 1]
    if text[index + 2] == "\n":
        body_start = index + 3
    elif text[index + 2:index + 4] == "\r\n":
        body_start = index + 4
    else:
        return None
    closer, cursor = quote + "@", body_start
    while cursor <= len(text):
        if text.startswith(closer, cursor):
            _charge_budget(scan_budget, 2)
            return body_start, cursor, cursor + 2, quote
        nl = text.find("\n", cursor)
        if nl < 0:
            _charge_budget(scan_budget, max(1, len(text) - cursor))
            return None
        _charge_budget(scan_budget, max(1, (nl + 1) - cursor))
        cursor = nl + 1
    return None


def _heredoc_spec(text: str, index: int) -> tuple[int, str, bool, bool] | None:
    """Parse ``<<[-]DELIM`` at ``index`` -> ``(after_word, delim, strip_tabs, quoted)``."""
    if not text.startswith("<<", index) or text.startswith("<<<", index) or (index > 0 and text[index - 1] == "<"):
        return None
    cursor = index + 2
    strip_tabs = cursor < len(text) and text[cursor] == "-"
    cursor += int(strip_tabs)
    while cursor < len(text) and text[cursor] in {" ", "\t"}:
        cursor += 1
    quoted, chars = False, []
    while cursor < len(text):
        ch = text[cursor]
        if ch in {" ", "\t", "\r", "\n", ";", "|", "&", "(", ")", "<", ">"}:
            break
        if ch == "\\":
            quoted = True
            if cursor + 1 >= len(text) or text[cursor + 1] in {"\r", "\n"}:
                cursor += 1
                break
            chars.append(text[cursor + 1])
            cursor += 2
        elif ch in {"'", '"'}:
            q, quoted, closed = ch, True, False
            cursor += 1
            while cursor < len(text):
                c = text[cursor]
                if (
                    q == '"'
                    and c == "\\"
                    and cursor + 1 < len(text)
                    and text[cursor + 1] in {'"', "\\", "$", "`"}
                ):
                    chars.append(text[cursor + 1])
                    cursor += 2
                    continue
                cursor += 1
                if c == q:
                    closed = True
                    break
                chars.append(c)
            if not closed:
                return None
        else:
            chars.append(ch)
            cursor += 1
    return (cursor, "".join(chars), strip_tabs, quoted) if chars else None


def _heredoc_body_end(
    text: str, start: int, delimiter: str, strip_tabs: bool,
    *, scan_budget: list[int] | None = None, folded: bool = False,
) -> tuple[int, int] | None:
    """Locate ``delimiter`` line starting at ``start`` -> ``(body_end, after_delim_line)``."""
    cursor = start
    while cursor <= len(text):
        line_start = cursor
        parts: list[str] = []
        while True:
            nl = text.find("\n", cursor)
            line_end, next_cursor = (len(text), len(text)) if nl < 0 else (nl, nl + 1)
            _charge_budget(scan_budget, max(1, next_cursor - cursor))
            raw = text[cursor:line_end].removesuffix("\r")
            if folded and raw.endswith("\\") and nl >= 0:
                parts.append(raw[:-1])
                cursor = next_cursor
                continue
            parts.append(raw)
            cursor = next_cursor
            break
        line = "".join(parts)
        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
            return line_start, cursor
        if nl < 0:
            return None
    return None


def _scan_expandable_body(
    text: str, body_start: int, body_end: int, tool: str,
    *, scan_budget: list[int] | None = None,
    substitutions: list[str] | None = None,
    spans: list[tuple[int, int]] | None = None,
) -> bool:
    """Scan an expandable heredoc or PowerShell ``@"..."@`` body for substitutions."""
    posix = tool.lower() in {"bash", "sh"}
    escape, cursor = ("\\" if posix else "`"), body_start
    while cursor < body_end:
        _charge_budget(scan_budget)
        ch = text[cursor]
        if ch == escape and cursor + 1 < body_end:
            cursor += 2
            continue
        if text.startswith("${", cursor):
            prefix: str | None = "${"
        elif text.startswith("$(", cursor):
            prefix = "$("
        elif posix and ch == "`":
            prefix = "`"
        else:
            prefix = None
        if prefix is not None:
            end = _shell_expression_end(text, cursor, prefix, tool, scan_budget=scan_budget)
            if end is None or end > body_end:
                return False
            if prefix == "${":
                if posix:
                    inner_spans: list[tuple[int, int]] = []
                    nested = shell_command_substitutions(text[cursor + 2:end - 1], tool, scan_budget=scan_budget, spans=inner_spans)
                    if substitutions is not None:
                        substitutions.extend(nested)
                    if spans is not None:
                        spans.extend((cursor + 2 + s, cursor + 2 + e) for s, e in inner_spans)
            else:
                if substitutions is not None:
                    substitutions.append(text[cursor + len(prefix):end - 1])
                if spans is not None:
                    spans.append((cursor, end))
            cursor = end
            continue
        cursor += 1
    return True


def strip_heredoc_bodies(
    seg: str, tool: str, *, bodies: list[str] | None = None,
) -> str:
    """Remove POSIX heredoc body lines from ``seg`` after substitutions were extracted."""
    if tool.lower() not in {"bash", "sh"} or "<<" not in seg:
        return seg
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []
    quote: str | None = None
    index = 0
    while index < len(seg):
        ch = seg[index]
        if quote:
            if quote == '"' and ch == "\\" and index + 1 < len(seg):
                out.append(seg[index:index + 2])
                index += 2
                continue
            out.append(ch)
            quote = None if ch == quote else quote
        elif ch == "\\" and index + 1 < len(seg):
            out.append(seg[index:index + 2])
            index += 2
            continue
        elif ch in {"'", '"'}:
            quote = ch
            out.append(ch)
        elif ch == "\n" and pending:
            out.append(ch)
            index += 1
            for delim, strip_tabs, is_quoted in pending:
                found = _heredoc_body_end(seg, index, delim, strip_tabs, folded=not is_quoted)
                if found is None:
                    if bodies is not None:
                        bodies.append(seg[index:])
                    return "".join(out)
                if bodies is not None:
                    bodies.append(seg[index:found[0]])
                index = found[1]
            pending.clear()
            continue
        elif (spec := _heredoc_spec(seg, index)) is not None:
            after, delim, strip_tabs, is_quoted = spec
            pending.append((delim, strip_tabs, is_quoted))
            out.append(seg[index:after])
            index = after
            continue
        else:
            out.append(ch)
        index += 1
    return "".join(out)


def _shell_expression_end(
    text: str, index: int, prefix: str, tool: str, *, scan_budget: list[int] | None = None,
) -> int | None:
    posix = tool.lower() in {"bash", "sh"}
    powershell = tool.lower() in {"powershell", "pwsh"}
    kind = "parameter" if prefix == "${" else "backtick" if prefix == "`" else "paren"
    frames: list[tuple[str, str | None]] = [(kind, None)]
    pending_heredocs: list[tuple[str, bool, bool]] = []
    cursor = index + len(prefix)
    escape = "\\" if posix else "`"
    while cursor < len(text):
        _charge_budget(scan_budget)
        kind, quote = frames[-1]
        char = text[cursor]
        if posix and pending_heredocs and char == "\n":
            cursor += 1
            for delim, strip_tabs, is_quoted in pending_heredocs:
                found = _heredoc_body_end(text, cursor, delim, strip_tabs, scan_budget=scan_budget, folded=not is_quoted)
                if found is None:
                    return None
                body_end, next_cursor = found
                if not is_quoted and not _scan_expandable_body(
                    text, cursor, body_end, tool, scan_budget=scan_budget,
                ):
                    return None
                cursor = next_cursor
            pending_heredocs.clear()
            continue
        if char == escape and cursor + 1 < len(text) and (
            quote != "'" or kind == "backtick" or powershell and kind == "parameter"
        ):
            cursor += 2
            continue
        if powershell and kind == "parameter":
            if text.startswith("${", cursor):
                frames.append(("parameter", None))
                cursor += 2
                continue
            if char == "}":
                frames.pop()
                if not frames:
                    return cursor + 1
            cursor += 1
            continue
        if kind == "backtick":
            if char == "`":
                frames.pop()
                if not frames:
                    return cursor + 1
            cursor += 1
            continue
        if quote in {"'", "ansi"}:
            if powershell and char == "'" and text.startswith("''", cursor):
                cursor += 2
                continue
            if char == "'":
                frames[-1] = (kind, None)
            cursor += 1
            continue
        if powershell and quote is None and char == "@":
            bounds = _powershell_herestring_bounds(text, cursor, scan_budget=scan_budget)
            if bounds is not None:
                body_start, body_end, end_pos, hs_quote = bounds
                if hs_quote == '"' and not _scan_expandable_body(
                    text, body_start, body_end, tool, scan_budget=scan_budget,
                ):
                    return None
                cursor = end_pos
                continue
        if posix and quote is None and kind == "paren" and text.startswith("<<", cursor):
            spec = _heredoc_spec(text, cursor)
            if spec is not None:
                after_word, delim, strip_tabs, is_quoted = spec
                pending_heredocs.append((delim, strip_tabs, is_quoted))
                cursor = after_word
                continue
        if posix and quote is None and text.startswith("$'", cursor):
            frames[-1] = (kind, "ansi")
            cursor += 2
            continue
        if char == "'" and quote is None:
            frames[-1] = (kind, "'")
            cursor += 1
            continue
        if char == '"':
            frames[-1] = (kind, None if quote == '"' else '"')
            cursor += 1
            continue
        if quote is None and kind == "paren" and (
            char == "#" and (
                cursor == 0 or text[cursor - 1].isspace()
                or text[cursor - 1] in ";|&({}`"
            )
        ):
            end = text.find("\n", cursor)
            if end < 0:
                return None
            _charge_budget(scan_budget, end - cursor)
            cursor = end if (posix and pending_heredocs) else end + 1
            continue
        if text.startswith("${", cursor):
            frames.append(("parameter", None))
            cursor += 2
            continue
        if text.startswith("$(", cursor) or (
            powershell and quote is None and text.startswith("@(", cursor)
        ) or posix and quote is None and text[cursor:cursor + 2] in {"<(", ">("}:
            frames.append(("paren", None))
            cursor += 2
            continue
        if posix and char == "`":
            frames.append(("backtick", None))
            cursor += 1
            continue
        if quote is None:
            if kind == "paren" and char == "(":
                frames.append(("paren", None))
            elif kind == "paren" and char == ")" or kind == "parameter" and char == "}":
                frames.pop()
                if not frames:
                    return cursor + 1
        cursor += 1
    return None


def _braced_variable_end(
    text: str, index: int, tool: str, *, scan_budget: list[int] | None = None,
) -> int | None:
    return _shell_expression_end(text, index, "${", tool, scan_budget=scan_budget)


def _variable_end(text: str, tool: str) -> int | None:
    if text.startswith("${"):
        return _braced_variable_end(text, 0, tool)
    match = re.match(r"\$(?:[\w:]+|[?$^])", text)
    return match.end() if match else None


def normalize_post_command(
    seg: str, tool: str, *, normalize: Callable[[str], str],
    scan_budget: list[int] | None = None,
) -> tuple[str | None, bool]:
    """Return command position and data-assignment evidence, or explicit uncertainty."""
    if tool.lower() not in {"powershell", "pwsh"}:
        return seg, False
    text = seg.lstrip()
    typed = re.match(r"\[[^=\r\n]+\]\s*(?=\$)", text)
    if typed:
        text = text[typed.end():]
    if text.startswith("$"):
        end = _variable_end(text, tool)
        if end is None:
            return (None, False) if text.startswith("${") else (seg, False)
        rest = text[end:].lstrip()
        assignment = re.match(r"(?:\?\?=|[+\-*/%]?=)\s*(.*)$", rest, re.DOTALL)
        if assignment:
            rhs = assignment[1]
            variable_end = _variable_end(rhs, tool) if rhs.startswith("$") else None
            data_variable = variable_end is not None and re.fullmatch(
                r"(?:\.[A-Za-z_]\w*|\[\d+\])*", rhs[variable_end:].strip(),
            )
            if rhs.startswith(("'", '"')) or data_variable:
                return seg, True
            value = normalize(rhs)
            if value.lstrip().startswith(("$(", "@(", "(")):
                spans: list[tuple[int, int]] = []
                shell_command_substitutions(value, tool, scan_budget=scan_budget, spans=spans)
                if (len(value) - len(value.lstrip()), len(value.rstrip())) in spans:
                    return value, True
            if value.lstrip().startswith("$"):
                syntax: set[str] = set()
                git_tokens(value, tool, syntax=syntax)
                if syntax & {"(", "{"}:
                    return None, False
            return re.sub(r"^\s*\.\s+", "", value, count=1), False
        if rest.startswith((".", "[")):
            syntax = set()
            git_tokens(seg, tool, syntax=syntax)
            if "=" in syntax:
                return None, False
    return re.sub(r"^\s*\.\s+", "", seg, count=1), False


def git_tokens(
    seg: str, tool: str, *, split_redirects: bool = False, syntax: set[str] | None = None,
) -> list[str]:
    """Tokenize literal arguments with the selected shell's quoting rules."""
    posix_escapes = tool.lower() in {"bash", "sh"}
    powershell_escapes = tool.lower() in {"powershell", "pwsh"}
    tokens: list[str] = []
    current: list[str] = []
    token_started = False
    quote = None
    index = 0
    while index < len(seg):
        char = seg[index]
        if quote:
            if (
                powershell_escapes
                and quote == "'"
                and char == "'"
                and index + 1 < len(seg)
                and seg[index + 1] == "'"
            ):
                current.append("'")
                index += 1
            elif char == quote:
                quote = None
            elif (
                posix_escapes
                and char == "\\"
                and quote == '"'
                and index + 1 < len(seg)
                and seg[index + 1] in {'"', "\\", "$", "`"}
            ):
                current.append(seg[index + 1])
                index += 1
            elif (
                powershell_escapes
                and quote == '"'
                and char == "`"
                and index + 1 < len(seg)
            ):
                current.append(seg[index + 1])
                index += 1
            else:
                current.append(char)
        elif powershell_escapes and char == "@":
            bounds = _powershell_herestring_bounds(seg, index)
            if bounds is not None:
                body_start, body_end, end_pos, _ = bounds
                current.append(seg[body_start:body_end])
                token_started = True
                index = end_pos
                continue
            current.append(char)
            token_started = True
        elif char in {"'", '"'}:
            token_started = True
            quote = char
        elif char.isspace():
            if token_started:
                tokens.append("".join(current))
                current = []
                token_started = False
        elif (posix_escapes or powershell_escapes) and seg.startswith("${", index):
            end = _braced_variable_end(seg, index, tool)
            if end is None:
                if syntax is not None:
                    syntax.add("unknown")
                current.append(seg[index:])
                token_started = True
                break
            current.append(seg[index:end])
            token_started = True
            index = end
            continue
        elif split_redirects and char == ">":
            if token_started:
                tokens.append("".join(current))
                current = []
                token_started = False
            if index + 1 < len(seg) and seg[index + 1] == ">":
                tokens.append(">>")
                index += 1
            else:
                tokens.append(">")
        elif (
            posix_escapes
            and char == "\\"
            and index + 1 < len(seg)
            and (
                seg[index + 1].isspace() or seg[index + 1] in {"'", '"', "\\"}
                or split_redirects and seg[index + 1] in {">", "<", "|", "&"}
            )
        ):
            current.append(seg[index + 1])
            token_started = True
            index += 1
        elif powershell_escapes and char == "`" and index + 1 < len(seg):
            current.append(seg[index + 1])
            token_started = True
            index += 1
        elif syntax is not None and char in "{[=(":
            syntax.add(char)
            current.append(char)
            token_started = True
        else:
            current.append(char)
            token_started = True
        index += 1
    if token_started:
        tokens.append("".join(current))
    return tokens


def _sed_in_place(args: list[str]) -> bool:
    takes_value = False
    for arg in args:
        if takes_value:
            takes_value = False
            continue
        if arg == "--":
            break
        if arg in {"--expression", "--file", "--line-length"}:
            takes_value = True
            continue
        if arg == "--in-place" or arg.startswith("--in-place="):
            return True
        if not arg.startswith("-") or arg.startswith("--"):
            continue
        for index, option in enumerate(arg[1:], 1):
            if option == "i":
                return True
            if option in "efl":
                takes_value = index == len(arg) - 1
                break
    return False


def literal_write_targets(seg: str, tool: str, *, syntax: set[str] | None = None) -> list[str]:
    """Extract literal redirect operands and target-bearing shell arguments."""
    tokens = git_tokens(seg, tool, split_redirects=True, syntax=syntax)
    targets = []
    arguments = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {">", ">>"}:
            if index + 1 < len(tokens) and not tokens[index + 1].startswith("&"):
                targets.append(tokens[index + 1])
            index += 2
        else:
            arguments.append(token)
            index += 1
    if not arguments:
        return targets
    verb = arguments[0].lower().replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
    args = arguments[1:]
    if syntax is not None and verb in {"invoke-expression", "iex", "eval"}:
        syntax.add("evaluation")
    if syntax is not None and (
        re.match(
            r"^\s*(?:[({]|(?:if|elseif|else|foreach|for|while|until|switch|try|catch|finally|do|trap|function|filter|begin|process|end|then|case)(?=\s|[({]|$))",
            seg, re.IGNORECASE,
        ) and not (
            tool.lower() in {"powershell", "pwsh"} and "read" in syntax and seg.lstrip().startswith("(")
        ) or tool.lower() in {"bash", "sh"} and re.match(r"^\s*select(?=\s|[({]|$)", seg)
    ):
        syntax.add("control")
    if syntax is not None and tool.lower() in {"bash", "sh", "powershell", "pwsh", "cmd"}:
        if verb in {
            "write-output", "write-host", "echo", "printf", "get-content", "cat", "type",
            "head", "tail", "get-item", "get-childitem", "ls", "dir", "pwd", "get-location",
            "select-string", "grep", "rg", "select-object", "format-list", "format-table",
            "out-string", "get-command", "get-date", "select", "sls", "gci", "gc",
        }:
            syntax.add("read")
    if verb == "sed" and not _sed_in_place(args):
        return targets
    if verb == "dd":
        if syntax is not None:
            syntax.add("write")
        return targets + [arg[3:] for arg in args if arg.lower().startswith("of=")]
    positional, named = [], {}
    index = 0
    while index < len(args):
        arg = args[index]
        option, separator, value = arg.partition(":")
        option = option.lower()
        if option in {
            "-path", "-literalpath", "-filepath", "-destination", "-value", "-inputobject",
            "-encoding", "-filter", "-include", "-exclude", "-stream", "-delimiter",
            "-width", "-newname", "-name", "-itemtype", "-type", "-property", "-credential",
            "-erroraction", "-warningaction", "-informationaction", "-progressaction",
            "-errorvariable", "-warningvariable", "-informationvariable",
            "-outvariable", "-outbuffer", "-pipelinevariable",
        }:
            if not separator and index + 1 < len(args):
                index += 1
                value = args[index]
            named[option] = value
        elif arg in {"-t", "--target-directory"} and index + 1 < len(args):
            index += 1
            named["-destination"] = args[index]
        elif arg.startswith("--target-directory="):
            named["-destination"] = arg.partition("=")[2]
        elif not arg.startswith("-"):
            positional.append(arg)
        index += 1
    paths = [named[key] for key in ("-path", "-literalpath", "-filepath") if key in named]
    destination = named.get("-destination")
    if verb in {"cp", "copy-item"}:
        if syntax is not None:
            syntax.add("write")
        return targets + ([destination] if destination is not None else positional[-1:])
    if verb in {"mv", "move-item"}:
        if syntax is not None:
            syntax.add("write")
        return targets + paths + positional + ([destination] if destination is not None else [])
    if verb in {
        "set-content", "add-content", "out-file", "new-item", "remove-item",
        "clear-content", "rename-item", "set-itemproperty", "tee-object",
    }:
        if syntax is not None:
            syntax.add("write")
        return targets + (paths or positional[:1])
    if verb in {"tee", "sed", "rm", "touch", "mkdir", "truncate", "patch"}:
        if syntax is not None:
            syntax.add("write")
        return targets + positional
    return targets


def shell_segments(cmd: str, tool: str) -> list[str]:
    lower_tool = tool.lower()
    posix_escapes = lower_tool in {"bash", "sh"}
    powershell_escapes = lower_tool in {"powershell", "pwsh"}
    cmd_escapes = lower_tool == "cmd"
    quote_chars = {'"'} if cmd_escapes else {"'", '"'}
    segments: list[str] = []
    current: list[str] = []
    quote = None
    substitution_depth = 0
    backtick_substitution = False
    line_comment = False
    block_comment = False
    pending_heredocs: list[tuple[int | None, str, bool, bool]] = []
    index = 0
    while index < len(cmd):
        char = cmd[index]
        if block_comment:
            if cmd.startswith("#>", index):
                block_comment = False
                index += 2
            else:
                index += 1
            continue
        if line_comment:
            if char in {"\r", "\n"}:
                line_comment = False
                if not (char == "\n" and posix_escapes and pending_heredocs):
                    if substitution_depth or backtick_substitution:
                        current.append(char)
                    else:
                        segment = "".join(current)
                        if segment.strip():
                            segments.append(segment)
                        current = []
                    index += 1
                    continue
            else:
                index += 1
                continue
        if posix_escapes and pending_heredocs and char == "\n":
            index += 1
            for owner_idx, delim, strip_tabs, is_quoted in pending_heredocs:
                found = _heredoc_body_end(cmd, index, delim, strip_tabs, folded=not is_quoted)
                body_end_idx = len(cmd) if found is None else found[1]
                chunk = "\n" + cmd[index:body_end_idx]
                if owner_idx is None:
                    current.append(chunk)
                else:
                    segments[owner_idx] += chunk
                index = body_end_idx
            pending_heredocs.clear()
            if not substitution_depth and not backtick_substitution:
                segment = "".join(current)
                if segment.strip():
                    segments.append(segment)
                current = []
            continue
        continuation_escape = (
            (posix_escapes and char == "\\")
            or (powershell_escapes and char == "`")
            or (cmd_escapes and char == "^")
        )
        if (
            quote != "'"
            and continuation_escape
            and index + 1 < len(cmd)
            and cmd[index + 1] in {"\r", "\n"}
        ):
            index += 2
            if (
                index < len(cmd)
                and cmd[index - 1] == "\r"
                and cmd[index] == "\n"
            ):
                index += 1
            continue
        if quote:
            qprefix = (
                "$(" if quote == '"' and (posix_escapes or powershell_escapes) and cmd.startswith("$(", index)
                else "`" if quote == '"' and posix_escapes and char == "`" else None
            )
            if qprefix is not None and (end := _shell_expression_end(cmd, index, qprefix, tool)) is not None:
                current.append(cmd[index:end])
                index = end
                continue
            current.append(char)
            if (
                (powershell_escapes and quote == "'" and char == "'" and cmd[index + 1:index + 2] == "'")
                or (posix_escapes and quote == '"' and char == "\\" and index + 1 < len(cmd))
                or (powershell_escapes and quote == '"' and char == "`" and index + 1 < len(cmd))
            ):
                current.append(cmd[index + 1])
                index += 1
            elif char == quote:
                quote = None
        elif powershell_escapes and char == "@" and (bounds := _powershell_herestring_bounds(cmd, index)) is not None:
            current.append(cmd[index:bounds[2]])
            index = bounds[2]
            continue
        elif posix_escapes and (spec := _heredoc_spec(cmd, index)) is not None:
            pending_heredocs.append((None, spec[1], spec[2], spec[3]))
            current.append(cmd[index:spec[0]])
            index = spec[0]
            continue
        elif lower_tool in {"bash", "sh", "powershell", "pwsh"} and cmd.startswith("${", index):
            end = _braced_variable_end(cmd, index, tool)
            if end is None:
                current.append(cmd[index:])
                index = len(cmd)
            else:
                current.append(cmd[index:end])
                index = end
            continue
        elif powershell_escapes and cmd.startswith("<#", index):
            block_comment = True
            index += 1
        elif (
            char == "#"
            and (
                powershell_escapes or posix_escapes
            )
            and (
                index == 0
                or cmd[index - 1].isspace()
                or cmd[index - 1] in {";", "|", "&", "(", ")", "{", "}"}
            )
        ):
            line_comment = True
        elif (
            (
                lower_tool in {"bash", "sh", "powershell", "pwsh"}
                and cmd.startswith("$(", index)
            )
            or (
                powershell_escapes
                and cmd.startswith("@(", index)
            )
            or (
                posix_escapes
                and (
                    cmd.startswith("<(", index)
                    or cmd.startswith(">(", index)
                )
            )
        ):
            prefix = cmd[index:index + 2]
            end = _shell_expression_end(cmd, index, prefix, tool)
            if end is not None:
                current.append(cmd[index:end])
                index = end
                continue
            substitution_depth += 1
            current.extend((char, "("))
            index += 1
        elif substitution_depth and char == "(":
            substitution_depth += 1
            current.append(char)
        elif powershell_escapes and char == "(":
            substitution_depth += 1
            current.append(char)
        elif substitution_depth and char == ")":
            substitution_depth -= 1
            current.append(char)
        elif posix_escapes and char == "`":
            backtick_substitution = not backtick_substitution
            current.append(char)
        elif char in quote_chars:
            quote = char
            current.append(char)
        elif (
            (posix_escapes and char == "\\")
            or (powershell_escapes and char == "`")
            or (cmd_escapes and char == "^")
        ) and index + 1 < len(cmd):
            current.extend((char, cmd[index + 1]))
            index += 1
        elif (
            not substitution_depth
            and not backtick_substitution
            and char in {";", "|", "&", "\n", "\r"}
        ):
            segment = "".join(current)
            if segment.strip():
                segments.append(segment)
                if pending_heredocs:
                    flushed_idx = len(segments) - 1
                    pending_heredocs = [
                        (flushed_idx if owner is None else owner, d, st, iq)
                        for owner, d, st, iq in pending_heredocs
                    ]
            current = []
            if (
                index + 1 < len(cmd)
                and cmd[index + 1] == char
                and char in {"|", "&"}
            ):
                index += 1
        else:
            current.append(char)
        index += 1
    segment = "".join(current)
    if segment.strip():
        segments.append(segment)
    return segments


def shell_command_substitutions(
    seg: str, tool: str, *, scan_budget: list[int] | None = None,
    spans: list[tuple[int, int]] | None = None,
) -> list[str]:
    """Extract executable substitutions, optionally sharing a finite scan budget."""
    lower_tool = tool.lower()
    if lower_tool not in {"bash", "sh", "powershell", "pwsh"}:
        return []
    posix = lower_tool in {"bash", "sh"}
    powershell = lower_tool in {"powershell", "pwsh"}
    escape = "\\" if posix else "`"
    substitutions: list[str] = []
    pending_heredocs: list[tuple[str, bool, bool]] = []
    quote = None
    index = 0
    while index < len(seg):
        _charge_budget(scan_budget)
        char = seg[index]
        if posix and pending_heredocs and char == "\n":
            index += 1
            for delim, strip_tabs, is_quoted in pending_heredocs:
                found = _heredoc_body_end(seg, index, delim, strip_tabs, scan_budget=scan_budget, folded=not is_quoted)
                body_end, next_index = (len(seg), len(seg)) if found is None else found
                if not is_quoted and not _scan_expandable_body(
                    seg, index, body_end, tool,
                    scan_budget=scan_budget, substitutions=substitutions, spans=spans,
                ):
                    if scan_budget is not None:
                        raise ValueError("unterminated shell substitution")
                    return substitutions
                index = next_index
            pending_heredocs.clear()
            continue
        if char == escape and quote != "'" and index + 1 < len(seg):
            index += 2
            continue
        if (
            powershell
            and quote == "'"
            and char == "'"
            and index + 1 < len(seg)
            and seg[index + 1] == "'"
        ):
            index += 2
            continue
        if powershell and quote is None and char == "@":
            bounds = _powershell_herestring_bounds(seg, index, scan_budget=scan_budget)
            if bounds is not None:
                body_start, body_end, end_pos, hs_quote = bounds
                if hs_quote == '"' and not _scan_expandable_body(
                    seg, body_start, body_end, tool,
                    scan_budget=scan_budget, substitutions=substitutions, spans=spans,
                ):
                    if scan_budget is not None:
                        raise ValueError("unterminated shell substitution")
                    return substitutions
                index = end_pos
                continue
        if posix and quote is None and seg.startswith("<<", index):
            spec = _heredoc_spec(seg, index)
            if spec is not None:
                after_word, delim, strip_tabs, is_quoted = spec
                pending_heredocs.append((delim, strip_tabs, is_quoted))
                index = after_word
                continue
        if char == "'" and quote != '"':
            quote = None if quote == "'" else "'"
            index += 1
            continue
        if char == '"' and quote != "'":
            quote = None if quote == '"' else '"'
            index += 1
            continue
        if lower_tool in {"powershell", "pwsh"} and quote != "'" and seg.startswith("${", index):
            end = _braced_variable_end(seg, index, tool, scan_budget=scan_budget)
            if end is None:
                if scan_budget is not None:
                    raise ValueError("unterminated shell variable")
                return substitutions
            index = end
            continue
        substitution_prefix = None
        if quote != "'":
            if seg.startswith("$(", index):
                substitution_prefix = "$("
            elif (
                lower_tool in {"powershell", "pwsh"}
                and quote is None
                and seg.startswith("@(", index)
            ):
                substitution_prefix = "@("
            elif lower_tool in {"powershell", "pwsh"} and quote is None and char == "(":
                substitution_prefix = "("
            elif (
                lower_tool in {"bash", "sh"}
                and (
                    seg.startswith("<(", index)
                    or seg.startswith(">(", index)
                )
            ):
                substitution_prefix = seg[index:index + 2]
        if substitution_prefix:
            start = index + len(substitution_prefix)
            end = _shell_expression_end(seg, index, substitution_prefix, tool, scan_budget=scan_budget)
            if end is None:
                if scan_budget is not None:
                    raise ValueError("unterminated shell substitution")
                return substitutions
            substitutions.append(seg[start:end - 1])
            if spans is not None:
                spans.append((index, end))
            index = end
            continue
        if quote != "'" and lower_tool in {"bash", "sh"} and char == "`":
            start = index + 1
            end = _shell_expression_end(seg, index, "`", tool, scan_budget=scan_budget)
            if end is None:
                if scan_budget is not None:
                    raise ValueError("unterminated shell substitution")
                return substitutions
            substitutions.append(seg[start:end - 1])
            if spans is not None:
                spans.append((index, end))
            index = end
            continue
        index += 1
    return substitutions
