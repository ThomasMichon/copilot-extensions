"""Dependency-free YAML tokens for the configuration bootstrap reader."""
from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import re
from typing import cast


def unquoted(
    text: str, error_type: type[ValueError], *, flow: bool = False,
) -> Iterator[tuple[int, str]]:
    quote = ""
    escaped = False
    scalar_start = True
    depth = int(flow)
    for index, character in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif quote == '"' and character == "\\":
                escaped = True
            elif character == quote:
                if quote == "'" and text[index + 1:index + 2] == "'":
                    escaped = True
                else:
                    quote = ""
            continue
        if character in {"'", '"'} and scalar_start:
            quote = character
            scalar_start = False
            continue
        yield index, character
        if character == "#" and (index == 0 or text[index - 1].isspace()):
            return
        if character.isspace():
            continue
        following = text[index + 1:index + 2]
        if character in "[{":
            depth += 1
            scalar_start = True
        elif character in "]}":
            depth -= 1
            scalar_start = False
        elif (character == ":" and (depth > 0 or not following or following.isspace())) or (
            character == "," and depth > 0
        ) or (character == "-" and scalar_start and following.isspace()):
            scalar_start = True
        else:
            scalar_start = False
    if quote:
        raise error_type("unterminated quoted scalar")


def split_flow(text: str, error_type: type[ValueError]) -> list[str]:
    depth = 0
    start = 0
    parts: list[str] = []
    for index, character in unquoted(text, error_type, flow=True):
        if character in "[{":
            depth += 1
        elif character in "]}":
            depth -= 1
        elif character == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def double_quoted(text: str) -> str:
    escapes = {
        "0": "\0", "a": "\a", "v": "\v", "e": "\x1b", " ": " ",
        "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
    }

    def replace(match: re.Match[str]) -> str:
        token = match[1]
        if token in escapes:
            return json.dumps(escapes[token])[1:-1]
        if token.startswith(("x", "U")) and len(token) in {3, 9}:
            return json.dumps(chr(int(token[1:], 16)))[1:-1]
        return match[0]

    normalized = re.sub(r"\\(x[0-9a-fA-F]{2}|U[0-9a-fA-F]{8}|.)", replace, text)
    return cast(str, json.loads(normalized))


def mapping_key(
    text: str, decode_quoted: Callable[[str], object], error_type: type[ValueError],
) -> str:
    key_text = text.strip()
    if not key_text:
        raise error_type("unsupported mapping key")
    if key_text.startswith(("'", '"')):
        key = decode_quoted(key_text)
    else:
        if key_text.startswith(("&", "*", "!")) or any(char in key_text for char in "[]{}"):
            raise error_type("unsupported mapping key")
        # Names such as nan, inf and true must not undergo value coercion.
        key = key_text
    if not isinstance(key, str) or not key:
        raise error_type("unsupported mapping key")
    return key


def tokenize(
    text: str, strip_comment: Callable[[str], str], error_type: type[ValueError],
) -> list[tuple[int, str]]:
    tokens: list[tuple[int, str]] = []
    lines = text.removeprefix("\ufeff").splitlines()
    line_index = 0
    while line_index < len(lines):
        raw = lines[line_index]
        line_index += 1
        if "\t" in raw:
            raise error_type("tabs are not supported in YAML indentation")
        content = strip_comment(raw).rstrip()
        if not content.strip():
            continue
        stripped = content.lstrip(" ")
        if stripped.startswith(("%", "---", "...")):
            raise error_type("YAML directives and document markers are unsupported")
        indent = len(content) - len(stripped)
        block = re.fullmatch(r"(.*:\s+|-\s+)([|>])([1-9][-+]?|[-+][1-9]?|)", stripped)
        if block:
            prefix = re.match(r"- +", stripped)
            boundary = indent + (prefix.end() if prefix and block[1].strip() != "-" else 0)
            body: list[str] = []
            indicator = next((int(char) for char in block[3] if char.isdigit()), 0)
            body_indent: int | None = boundary + indicator if indicator else None
            while line_index < len(lines):
                following = lines[line_index]
                following_indent = len(following) - len(following.lstrip(" "))
                if following.lstrip(" "):
                    if following_indent <= boundary:
                        break
                    if body_indent is None:
                        body_indent = following_indent
                    if following_indent < body_indent:
                        if following.lstrip(" ").startswith("#"):
                            break
                        raise error_type("invalid block scalar indentation")
                body.append(following)
                line_index += 1
            if body_indent is None:
                body_indent = max((len(line) for line in body), default=0)
            body = [line[body_indent:] for line in body]
            pieces: list[str] = []
            for index, line in enumerate(body):
                pieces.append(line)
                if index + 1 == len(body):
                    if line_index < len(lines) or text.endswith(("\n", "\r")):
                        pieces.append("\n")
                elif block[2] == "|" or line.startswith((" ", "\t")) or body[index + 1].startswith((" ", "\t")):
                    pieces.append("\n")
                elif not line:
                    pieces.append("\n")
                elif body[index + 1]:
                    pieces.append(" ")
                else:
                    following_text = next((body[i] for i in range(index + 2, len(body)) if body[i]), "")
                    if not following_text or following_text.startswith((" ", "\t")):
                        pieces.append("\n")
            value = "".join(pieces)
            if "-" in block[3]:
                value = value.rstrip("\n")
            elif "+" not in block[3]:
                ended = value.endswith("\n")
                value = value.rstrip("\n")
                if value and ended:
                    value += "\n"
            stripped = block[1] + json.dumps(value)
        tokens.append((indent, stripped))
    return tokens
