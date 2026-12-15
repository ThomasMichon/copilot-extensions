"""Constrained single-command Windows ``cmd.exe /c`` batch-launcher unwrapping."""

from __future__ import annotations

import re

from .footprint_migration_processes import ProcessInfo, _Launch, _stem

_CMD_FLAGS = frozenset({
    "/d", "/s", "/q", "/a", "/u",
    "/e:on", "/e:off", "/f:on", "/f:off", "/v:on", "/v:off",
})
_CMD_UNSAFE = re.compile(r"[&|<>()%!^;\r\n]")
_CMD_HEAD = re.compile(r'\s*(?:"[^"]*"|\S+)')
_CMD_FLAG_TOKEN = re.compile(r"\s*(\S+)")


def _strip_cmd_outer_quotes(payload: str) -> str | None:
    """Strip one ``cmd.exe /c`` outer quote pair while preserving inner quoted tokens."""
    if len(payload) < 2 or payload[0] != '"' or payload[-1] != '"':
        return payload
    inner = payload[1:-1]
    if '\\"' in inner:
        if '"' in inner.replace('\\"', ""):
            return None
        return inner.replace('\\"', '"')
    if '"' not in inner:
        return inner
    if inner.startswith('"') and inner.count('"') % 2 == 0:
        return inner
    return payload


def _tokenize_quoted(text: str) -> list[str] | None:
    """Split a single command string on whitespace, honoring ``"..."``; ``None`` if unbalanced."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    started = False
    for char in text:
        if char == '"':
            in_quotes = not in_quotes
            started = True
        elif char.isspace() and not in_quotes:
            if started:
                tokens.append("".join(current))
                current = []
                started = False
        else:
            current.append(char)
            started = True
    if in_quotes:
        return None
    if started:
        tokens.append("".join(current))
    return tokens


def _split_cmd_payload(payload: str) -> list[str] | None:
    stripped = payload.strip()
    if not stripped or _CMD_UNSAFE.search(stripped) is not None:
        return None
    unwrapped = _strip_cmd_outer_quotes(stripped)
    if unwrapped is None:
        return None
    tokens = _tokenize_quoted(unwrapped)
    return tokens if tokens else None


def unwrap_cmd_launcher(
    process: ProcessInfo, launch: _Launch,
) -> tuple[str | None, tuple[str, ...]]:
    """Unwrap a single-command ``cmd.exe /c <launcher> ...`` invocation, rejecting compounds."""
    if _stem(launch.argv0) != "cmd" or launch.module is not None or launch.script is not None:
        return None, ()
    if process.argv:
        args = process.argv[1:]
        index = 0
        while index < len(args):
            lowered = args[index].casefold()
            if lowered == "/c":
                rest = args[index + 1 :]
                if not rest or any(_CMD_UNSAFE.search(token) is not None for token in rest):
                    return None, ()
                if len(rest) == 1:
                    tokens = _split_cmd_payload(rest[0])
                    if not tokens:
                        return None, ()
                    return tokens[0], tuple(tokens[1:])
                return rest[0], tuple(rest[1:])
            if lowered in _CMD_FLAGS:
                index += 1
                continue
            return None, ()
        return None, ()
    cmdline = process.cmdline or ""
    head = _CMD_HEAD.match(cmdline)
    if head is None:
        return None, ()
    position = head.end()
    while position < len(cmdline):
        match = _CMD_FLAG_TOKEN.match(cmdline, position)
        if match is None:
            return None, ()
        flag = match.group(1).casefold()
        position = match.end()
        if flag == "/c":
            tokens = _split_cmd_payload(cmdline[position:])
            if not tokens:
                return None, ()
            return tokens[0], tuple(tokens[1:])
        if flag in _CMD_FLAGS:
            continue
        return None, ()
    return None, ()
