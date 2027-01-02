"""Shell segmentation helpers for :mod:`anchor_write_guard`."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _load_posix_heredoc_parser() -> Any:
    existing = sys.modules.get("posix_heredoc_parser")
    if existing is not None:
        return existing
    sibling = Path(__file__).resolve().with_name("posix_heredoc_parser.py")
    spec = importlib.util.spec_from_file_location("posix_heredoc_parser", sibling)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load posix_heredoc_parser from {sibling}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["posix_heredoc_parser"] = mod
    spec.loader.exec_module(mod)
    return mod


_php = _load_posix_heredoc_parser()
_consume_posix_heredoc_bodies = _php.consume_posix_heredoc_bodies
_parse_posix_heredoc_delim = _php.parse_posix_heredoc_delim
_strip_posix_heredocs = _php.posix_strip_heredocs
_scan_posix_heredoc_expansions = _php.scan_posix_heredoc_expansions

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


_GIT_STASH_LIST_SAFE_FLAG = re.compile(
    r"^(?:--oneline|--stat|--shortstat|--numstat|--summary|--name-only|--name-status|"
    r"--abbrev-commit|--no-abbrev-commit|--decorate|--no-decorate|--no-color|--color(?:=\S+)?|"
    r"--reverse|--no-patch|-s|-p|--patch|--no-ext-diff|--no-textconv|-\d+|-n\d+|"
    r"--max-count=\d+|--skip=\d+|--abbrev=\d+|--(?:date|format|pretty|grep|since|until|after|before)=.+)$",
    re.IGNORECASE,
)
_GIT_STASH_SHOW_SAFE_FLAG = re.compile(
    r"^(?:-p|--patch|--stat|--shortstat|--numstat|--summary|--name-only|--name-status|"
    r"--no-color|--color(?:=\S+)?|-u|--include-untracked|--only-untracked|--no-patch|-s|"
    r"-w|--ignore-all-space|-b|--ignore-space-change|--no-ext-diff|--no-textconv|--abbrev(?:=\d+)?)$",
    re.IGNORECASE,
)
_GIT_STASH_REF = re.compile(r"^(?:stash@\{\d+\}|\d+)$")


def git_stash_invocation_is_readonly(args: list[str]) -> bool:
    """Whether a ``git stash`` invocation is an allowlisted read-only form."""
    if not args:
        return False
    action, rest = args[0], [t for t in args[1:] if t]
    if action == "list":
        i = 0
        while i < len(rest):
            if rest[i] == "-n" and i + 1 < len(rest) and rest[i + 1].isdigit():
                i += 2
            elif _GIT_STASH_LIST_SAFE_FLAG.match(rest[i]):
                i += 1
            else:
                return False
        return True
    if action == "show":
        refs = [t for t in rest if not _GIT_STASH_SHOW_SAFE_FLAG.match(t)]
        return len(refs) <= 1 and all(_GIT_STASH_REF.match(t) for t in refs)
    return False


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
            body_end = cursor
            if body_end >= body_start + 2 and text[body_end - 2:body_end] == "\r\n":
                body_end -= 2
            elif body_end >= body_start + 1 and text[body_end - 1] == "\n":
                body_end -= 1
            return body_start, body_end, cursor + 2, quote
        nl = text.find("\n", cursor)
        if nl < 0:
            _charge_budget(scan_budget, max(1, len(text) - cursor))
            return None
        _charge_budget(scan_budget, max(1, (nl + 1) - cursor))
        cursor = nl + 1
    return None


def posix_strip_heredocs(
    command: str, *, scan_budget: list[int] | None = None,
) -> tuple[str, list[tuple[int, str, str, bool, int, int]], bool]:
    """Mask POSIX heredoc body payloads out of ``command`` and return extracted blocks."""
    result: tuple[str, list[tuple[int, str, str, bool, int, int]], bool] = _strip_posix_heredocs(
        command, expr_end=_shell_expression_end, scan_budget=scan_budget,
    )
    return result


def scan_posix_heredoc_expansions(
    body: str, *, scan_budget: list[int] | None = None,
) -> list[str]:
    """Extract executable command substitutions from an unquoted POSIX heredoc body."""
    result: list[str] = _scan_posix_heredoc_expansions(
        body, expr_end=_shell_expression_end, scan_budget=scan_budget,
    )
    return result


def _scan_expandable_ps_herestring(
    text: str, body_start: int, body_end: int, tool: str,
    *, scan_budget: list[int] | None = None,
    substitutions: list[str] | None = None,
    spans: list[tuple[int, int]] | None = None,
) -> bool:
    """Scan an expandable PowerShell ``@"..."@`` body for ``$(...)`` / ``${...}``."""
    cursor = body_start
    while cursor < body_end:
        _charge_budget(scan_budget)
        if text[cursor] == "`" and cursor + 1 < body_end:
            cursor += 2
            continue
        prefix = (
            "${" if text.startswith("${", cursor)
            else "$(" if text.startswith("$(", cursor)
            else None
        )
        if prefix is not None:
            end = _shell_expression_end(text, cursor, prefix, tool, scan_budget=scan_budget)
            if end is None or end > body_end:
                return False
            if prefix == "$(":
                if substitutions is not None:
                    substitutions.append(text[cursor + 2:end - 1])
                if spans is not None:
                    spans.append((cursor, end))
            cursor = end
            continue
        cursor += 1
    return True


def _shell_expression_end(
    text: str, index: int, prefix: str, tool: str, *, scan_budget: list[int] | None = None,
) -> int | None:
    posix = tool.lower() in {"bash", "sh"}
    powershell = tool.lower() in {"powershell", "pwsh"}
    if prefix in {"$((", "(("}:
        kind = "arith"
    elif prefix == "${":
        kind = "parameter"
    elif prefix == "`":
        kind = "backtick"
    else:
        kind = "paren"
    frames: list[tuple[str, str | None]] = [(kind, None)]
    frame_heredocs: list[list[tuple[str, bool, bool]]] = [[]]
    cursor = index + len(prefix)
    escape = "\\" if posix else "`"
    while cursor < len(text):
        if scan_budget is not None:
            scan_budget[0] -= 1
            if scan_budget[0] < 0:
                raise ValueError("shell substitution scan budget exhausted")
        kind, quote = frames[-1]
        char = text[cursor]
        if char == escape and cursor + 1 < len(text) and (
            quote != "'" or kind == "backtick" or powershell and kind == "parameter"
        ):
            cursor += 2
            continue
        if powershell and kind == "parameter":
            if text.startswith("${", cursor):
                frames.append(("parameter", None))
                frame_heredocs.append([])
                cursor += 2
                continue
            if char == "}":
                frames.pop()
                frame_heredocs.pop()
                if not frames:
                    return cursor + 1
            cursor += 1
            continue
        if kind == "backtick":
            if char == "`":
                frames.pop()
                frame_heredocs.pop()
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
                if hs_quote == '"' and not _scan_expandable_ps_herestring(
                    text, body_start, body_end, tool, scan_budget=scan_budget,
                ):
                    return None
                cursor = end_pos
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
            if scan_budget is not None:
                scan_budget[0] -= end - cursor
                if scan_budget[0] < 0:
                    raise ValueError("shell substitution scan budget exhausted")
            cursor = end
            continue
        if posix and quote is None and kind == "paren":
            if text.startswith("<<<", cursor):
                cursor += 3
                continue
            if text.startswith("<<", cursor):
                parsed = _parse_posix_heredoc_delim(text, cursor)
                if parsed is not None:
                    delim, strip_tabs, h_quoted, end_idx = parsed
                    frame_heredocs[-1].append((delim, strip_tabs, h_quoted))
                    cursor = end_idx
                    continue
            if char == "\n" and frame_heredocs[-1]:
                new_cursor, _, body_unterm = _consume_posix_heredoc_bodies(
                    text, cursor, frame_heredocs[-1], scan_budget=scan_budget,
                )
                frame_heredocs[-1] = []
                if body_unterm:
                    return None
                cursor = new_cursor
                continue
        if posix and quote is None and (
            text.startswith("$((", cursor) or text.startswith("((", cursor)
        ):
            pref = "$((" if text.startswith("$((", cursor) else "(("
            frames.append(("arith", None))
            frame_heredocs.append([])
            cursor += len(pref)
            continue
        if text.startswith("${", cursor):
            frames.append(("parameter", None))
            frame_heredocs.append([])
            cursor += 2
            continue
        if text.startswith("$(", cursor) or (
            powershell and quote is None and text.startswith("@(", cursor)
        ) or posix and quote is None and text[cursor:cursor + 2] in {"<(", ">("}:
            frames.append(("paren", None))
            frame_heredocs.append([])
            cursor += 2
            continue
        if posix and char == "`":
            frames.append(("backtick", None))
            frame_heredocs.append([])
            cursor += 1
            continue
        if quote is None:
            if kind == "arith" and text.startswith("))", cursor):
                frames.pop()
                frame_heredocs.pop()
                cursor += 2
                if not frames:
                    return cursor
                continue
            if kind in {"paren", "arith"} and char == "(":
                frames.append(("paren", None))
                frame_heredocs.append([])
            elif kind == "paren" and char == ")" or kind == "parameter" and char == "}":
                if frame_heredocs[-1]:
                    return None
                frames.pop()
                frame_heredocs.pop()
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


_ANSI_SIMPLE = {"a": b"\a", "b": b"\b", "e": b"\x1b", "E": b"\x1b", "f": b"\f", "n": b"\n", "r": b"\r", "t": b"\t", "v": b"\v", "\\": b"\\", "'": b"'", '"': b'"', "?": b"?"}


def _ansi_char_bytes(ch: str) -> bytes:
    code = ord(ch)
    return bytes([code - 0xDC00]) if 0xDC80 <= code <= 0xDCFF else ch.encode("utf-8", "surrogatepass")


def _decode_ansi_bytes(raw: bytes) -> str:
    return os.fsdecode(raw) if os.name != "nt" else raw.decode("utf-8", "surrogateescape")


def _decode_ansi_escape(seg: str, index: int) -> tuple[bytes, int]:
    """Decode one Bash ANSI-C escape starting at ``seg[index] == '\\\\'`` to raw bytes."""
    esc = seg[index + 1]
    if esc in _ANSI_SIMPLE: return _ANSI_SIMPLE[esc], index + 2
    if esc == "x" and (m := re.match(r"[0-9A-Fa-f]{1,2}", seg[index + 2:])):
        return bytes([int(m.group(0), 16)]), index + 2 + len(m.group(0))
    if esc in {"u", "U"} and (m := re.match(rf"[0-9A-Fa-f]{{1,{4 if esc == 'u' else 8}}}", seg[index + 2:])):
        code = int(m.group(0), 16)
        raw = chr(code).encode("utf-8") if 0 <= code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF) else ("\\" + esc + m.group(0)).encode("utf-8")
        return raw, index + 2 + len(m.group(0))
    if "0" <= esc <= "7" and (m := re.match(r"[0-7]{1,3}", seg[index + 1:])):
        return bytes([int(m.group(0), 8) & 0xFF]), index + 1 + len(m.group(0))
    if esc == "c" and index + 2 < len(seg) and seg[index + 2] != "'":
        nxt = seg[index + 2]
        if nxt == "\\" and index + 3 < len(seg) and seg[index + 3] in {"\\", "'"}:
            return (b"\x1c" if seg[index + 3] == "\\" else b"\x1c'"), index + 4
        raw = _ansi_char_bytes(nxt)
        return bytes([0x7F if raw[0] == 0x3F else (raw[0] & 0x1F)]) + raw[1:], index + 3
    return b"\\" + _ansi_char_bytes(esc), index + 2


def git_tokens(
    seg: str, tool: str, *, split_redirects: bool = False,
    strip_redirects: bool = False, syntax: set[str] | None = None,
    token_meta: dict[str, set[int]] | None = None,
) -> list[str]:
    """Tokenize literal arguments with the selected shell's quoting rules."""
    posix_escapes = tool.lower() in {"bash", "sh"}
    powershell_escapes = tool.lower() in {"powershell", "pwsh"}
    split_ops = split_redirects or strip_redirects
    tokens: list[str] = []
    redirect_indices = token_meta.setdefault("redirects", set()) if token_meta is not None else set()
    quoted_indices = token_meta.setdefault("quoted", set()) if token_meta is not None else set()
    expansion_indices = token_meta.setdefault("expansions", set()) if token_meta is not None else set()
    attached_fd_indices: set[int] = set()
    current: list[str] = []
    ansi_buf = bytearray()
    token_started = token_quoted = token_expandable = ansi_truncated = False
    quote: str | None = None

    def _flush() -> None:
        nonlocal current, token_started, token_quoted, token_expandable
        if not token_started: return
        if ansi_buf:
            current.append(_decode_ansi_bytes(bytes(ansi_buf)))
            ansi_buf.clear()
        word = "".join(current)
        if any(0xDC80 <= ord(c) <= 0xDCFF for c in word):
            word = _decode_ansi_bytes(b"".join(_ansi_char_bytes(c) for c in word))
        idx = len(tokens)
        tokens.append(word)
        if token_quoted: quoted_indices.add(idx)
        if token_expandable: expansion_indices.add(idx)
        current, token_started, token_quoted, token_expandable = [], False, False, False

    index = 0
    while index < len(seg):
        char = seg[index]
        if quote == "ansi":
            if char == "'":
                if ansi_buf:
                    current.append(_decode_ansi_bytes(bytes(ansi_buf)))
                    ansi_buf.clear()
                quote = None
            elif char == "\\" and index + 1 < len(seg):
                decoded, index = _decode_ansi_escape(seg, index)
                if b"\x00" in decoded:
                    if not ansi_truncated: ansi_buf.extend(decoded.split(b"\x00", 1)[0])
                    ansi_truncated = True
                elif not ansi_truncated:
                    ansi_buf.extend(decoded)
                continue
            elif char == "\x00":
                ansi_truncated = True
            elif not ansi_truncated:
                ansi_buf.extend(_ansi_char_bytes(char))
        elif quote:
            if powershell_escapes and quote == "'" and char == "'" and index + 1 < len(seg) and seg[index + 1] == "'":
                current.append("'")
                index += 1
            elif char == quote:
                quote = None
            elif posix_escapes and char == "\\" and quote == '"' and index + 1 < len(seg) and seg[index + 1] in {'"', "\\", "$", "`"}:
                current.append(seg[index + 1])
                index += 1
            elif powershell_escapes and quote == '"' and char == "`" and index + 1 < len(seg):
                current.append(seg[index + 1])
                index += 1
            else:
                if not current and quote == '"' and ((char == "$" and (posix_escapes or powershell_escapes)) or (char == "%" and tool.lower() == "cmd")):
                    token_expandable = True
                current.append(char)
        elif powershell_escapes and char == "@":
            bounds = _powershell_herestring_bounds(seg, index)
            if bounds is not None:
                body_start, body_end, end_pos, hs_quote = bounds
                body_text = re.sub(r"`(.)", r"\1", seg[body_start:body_end]) if hs_quote == '"' else seg[body_start:body_end]
                current.append(body_text)
                token_started = token_quoted = True
                index = end_pos
                continue
            current.append(char)
            token_started = True
        elif posix_escapes and seg.startswith("$'", index):
            token_started = token_quoted = True
            ansi_truncated = False
            quote = "ansi"
            index += 2
            continue
        elif char in {"'", '"'}:
            token_started = token_quoted = True
            quote = char
        elif char.isspace():
            _flush()
        elif (posix_escapes or powershell_escapes) and seg.startswith("${", index):
            if not current:
                token_expandable = True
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
        elif split_ops and (char == ">" or (char == "&" and seg.startswith("&>", index))):
            if token_started:
                prefix_tok = "".join(current)
                if strip_redirects and not token_quoted and (prefix_tok.isdigit() or prefix_tok == "&"):
                    attached_fd_indices.add(len(tokens))
                _flush()
            redirect_indices.add(len(tokens))
            op = ("&>>" if seg.startswith("&>>", index) else "&>") if char == "&" else (
                ">" + seg[index + 1] if index + 1 < len(seg) and seg[index + 1] in {">", "|", "&"} else ">"
            )
            tokens.append(op)
            index += len(op) - 1
        elif posix_escapes and char == "\\" and index + 1 < len(seg) and (
            seg[index + 1].isspace() or seg[index + 1] in {"'", '"', "\\", "$", "~", "%"}
            or (split_ops and seg[index + 1] in {">", "<", "|", "&"})
            or not (sys.platform == "win32" and "/" not in current and ((len(current) >= 2 and current[1] == ":") or (len(current) >= 4 and current[0] == "-" and current[1] == "C" and current[3] == ":")))
        ):
            current.append(seg[index + 1])
            token_started = token_quoted = True
            index += 1
        elif powershell_escapes and char == "`" and index + 1 < len(seg):
            current.append(seg[index + 1])
            token_started = token_quoted = True
            index += 1
        elif syntax is not None and char in "{[=(":
            syntax.add(char)
            current.append(char)
            token_started = True
        else:
            if not current and (
                (char in {"$", "~"} and (posix_escapes or powershell_escapes))
                or (char == "%" and tool.lower() == "cmd")
            ):
                token_expandable = True
            current.append(char)
            token_started = True
        index += 1
    _flush()
    if not strip_redirects or not redirect_indices: return tokens
    skip = redirect_indices | attached_fd_indices | {i + 1 for i in redirect_indices}
    return [tok for idx, tok in enumerate(tokens) if idx not in skip]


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


def literal_write_targets(
    seg: str, tool: str, *, syntax: set[str] | None = None, skip_expansions: bool = False,
) -> list[str]:
    """Extract literal redirect operands and target-bearing shell arguments."""
    meta: dict[str, set[int]] = {}
    tokens = git_tokens(seg, tool, split_redirects=True, syntax=syntax, token_meta=meta)
    redir_pos = meta.get("redirects", set())
    quoted_pos = meta.get("quoted", set())
    exp_pos = meta.get("expansions", set()) if skip_expansions else set()
    targets: list[str] = []
    arguments: list[tuple[int, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if index in redir_pos:
            if index + 1 < len(tokens):
                nxt = tokens[index + 1]
                is_fd_dup = token == ">&" and (index + 1) not in quoted_pos and (nxt.isdigit() or nxt == "-")
                if not is_fd_dup and (index + 1) not in exp_pos:
                    targets.append(nxt)
            index += 2
        else:
            arguments.append((index, token))
            index += 1
    if not arguments:
        return targets
    verb = arguments[0][1].lower().replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
    args = [tok for idx, tok in arguments[1:] if idx not in exp_pos]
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
    after_redirect_gt = False
    index = 0
    while index < len(cmd):
        prev_redirect_gt, after_redirect_gt = after_redirect_gt, False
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
                if substitution_depth or backtick_substitution:
                    current.append(char)
                else:
                    segment = "".join(current)
                    if segment.strip():
                        segments.append(segment)
                    current = []
            index += 1
            continue
        continuation_escape = (
            (posix_escapes and char == "\\")
            or (powershell_escapes and char == "`")
            or (cmd_escapes and char == "^")
        )
        if quote != "'" and continuation_escape and index + 1 < len(cmd) and cmd[index + 1] in {"\r", "\n"}:
            index += 2 + int(index + 2 < len(cmd) and cmd[index + 1] == "\r" and cmd[index + 2] == "\n")
            after_redirect_gt = prev_redirect_gt
            continue
        if quote:
            if posix_escapes and quote == '"' and cmd.startswith("$(", index) and (end := _shell_expression_end(cmd, index, "$(", tool)) is not None:
                current.append(cmd[index:end])
                index = end
                continue
            current.append(char)
            if (
                (powershell_escapes and quote == "'" and char == "'" and index + 1 < len(cmd) and cmd[index + 1] == "'")
                or (posix_escapes and quote in {'"', "ansi"} and char == "\\" and index + 1 < len(cmd))
                or (powershell_escapes and quote == '"' and char == "`" and index + 1 < len(cmd))
            ):
                current.append(cmd[index + 1])
                index += 1
            elif char == ("'" if quote == "ansi" else quote):
                quote = None
        elif posix_escapes and cmd.startswith("$'", index):
            quote, index = "ansi", index + 2
            current.extend(("$", "'"))
            continue
        elif powershell_escapes and char == "@" and (bounds := _powershell_herestring_bounds(cmd, index)) is not None:
            current.append(cmd[index:bounds[2]])
            index = bounds[2]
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
            posix_escapes
            and cmd.startswith("$(", index)
            and (end := _shell_expression_end(cmd, index, "$(", tool)) is not None
        ):
            current.append(cmd[index:end])
            index = end
            continue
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
            and not (char in {"|", "&"} and prev_redirect_gt)
            and not (char == "&" and index + 1 < len(cmd) and cmd[index + 1] == ">")
        ):
            segment = "".join(current)
            if segment.strip():
                segments.append(segment)
            current = []
            if (
                index + 1 < len(cmd)
                and cmd[index + 1] == char
                and char in {"|", "&"}
            ):
                index += 1
        else:
            after_redirect_gt = not substitution_depth and not backtick_substitution and char == ">"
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
    escape = "\\" if lower_tool in {"bash", "sh"} else "`"
    substitutions: list[str] = []
    quote = None
    index = 0
    while index < len(seg):
        if scan_budget is not None:
            scan_budget[0] -= 1
            if scan_budget[0] < 0:
                raise ValueError("shell substitution scan budget exhausted")
        char = seg[index]
        if char == escape and quote != "'" and index + 1 < len(seg):
            index += 2
            continue
        if (
            lower_tool in {"powershell", "pwsh"}
            and quote == "'"
            and char == "'"
            and index + 1 < len(seg)
            and seg[index + 1] == "'"
        ):
            index += 2
            continue
        if lower_tool in {"powershell", "pwsh"} and quote is None and char == "@":
            bounds = _powershell_herestring_bounds(seg, index, scan_budget=scan_budget)
            if bounds is not None:
                body_start, body_end, end_pos, hs_quote = bounds
                if hs_quote == '"' and not _scan_expandable_ps_herestring(
                    seg, body_start, body_end, tool,
                    scan_budget=scan_budget, substitutions=substitutions, spans=spans,
                ):
                    if scan_budget is not None:
                        raise ValueError("unterminated shell substitution")
                    return substitutions
                index = end_pos
                continue
        if lower_tool in {"bash", "sh"} and quote is None and seg.startswith("$'", index):
            quote, index = "ansi", index + 2
            continue
        if char == "'" and quote != '"':
            quote, index = (None if quote in {"'", "ansi"} else "'"), index + 1
            continue
        if char == '"' and quote not in {"'", "ansi"}:
            quote, index = (None if quote == '"' else '"'), index + 1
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
        if quote not in {"'", "ansi"}:
            if lower_tool in {"bash", "sh"} and seg.startswith("$((", index):
                end = _shell_expression_end(seg, index, "$((", tool, scan_budget=scan_budget)
                if end is None:
                    if scan_budget is not None:
                        raise ValueError("unterminated shell arithmetic expansion")
                    return substitutions
                inner_subs = shell_command_substitutions(
                    seg[index + 3:end - 2], tool, scan_budget=scan_budget,
                )
                substitutions.extend(inner_subs)
                if spans is not None and inner_subs:
                    spans.append((index, end))
                index = end
                continue
            if seg.startswith("$(", index):
                substitution_prefix = "$("
            elif lower_tool in {"powershell", "pwsh"} and quote is None and seg.startswith("@(", index):
                substitution_prefix = "@("
            elif lower_tool in {"powershell", "pwsh"} and quote is None and char == "(":
                substitution_prefix = "("
            elif lower_tool in {"bash", "sh"} and seg.startswith(("<(", ">("), index):
                substitution_prefix = seg[index:index + 2]
        if substitution_prefix:
            start = index + len(substitution_prefix)
            end = _shell_expression_end(seg, index, substitution_prefix, tool, scan_budget=scan_budget)
            if end is None:
                if scan_budget is not None: raise ValueError("unterminated shell substitution")
                return substitutions
            substitutions.append(seg[start:end - 1])
            if spans is not None: spans.append((index, end))
            index = end
            continue
        if quote not in {"'", "ansi"} and lower_tool in {"bash", "sh"} and char == "`":
            start = index + 1
            end = _shell_expression_end(seg, index, "`", tool, scan_budget=scan_budget)
            if end is None:
                if scan_budget is not None: raise ValueError("unterminated shell substitution")
                return substitutions
            substitutions.append(seg[start:end - 1])
            if spans is not None: spans.append((index, end))
            index = end
            continue
        index += 1
    return substitutions
