"""Preserve an existing PR's source without adopting the updating caller."""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Iterator

from ..codename import is_valid_handle

_SOURCE = "agent-worktrees:source"
_MARKER = re.compile(r"<!--\s*agent-worktrees:source\s+([^\r\n]*?)\s*-->")


def _html_literals(body: str) -> Iterator[tuple[str, bool]]:
    from marko.block import HTMLBlock, Quote
    from marko.element import Element
    from marko.inline import InlineHTML
    from marko.parser import Parser

    document = Parser().parse(body)
    pending: list[tuple[Element, bool]] = [
        (node, True) for node in reversed(document.children)
    ]
    while pending:
        node, standalone = pending.pop()
        if isinstance(node, Quote):
            continue
        if isinstance(node, HTMLBlock):
            yield node.body, standalone
        elif isinstance(node, InlineHTML):
            if not isinstance(node.children, str):
                raise ValueError("Source attribution HTML literal is unavailable")
            yield node.children, False
        else:
            children: object = getattr(node, "children", ())
            if isinstance(children, (list, tuple)):
                pending.extend(
                    (child, False) for child in reversed(children)
                    if isinstance(child, Element)
                )


def published_marker(body: str) -> str | None:
    """Select one standalone source comment, excluding Markdown examples."""
    markers: list[str] = []
    for literal, standalone in _html_literals(body):
        if _SOURCE not in literal:
            continue
        marker = literal.strip()
        match = _MARKER.fullmatch(marker)
        if not standalone or match is None:
            raise ValueError("Source attribution is not a standalone supported comment")
        fields: dict[str, str] = {}
        for token in match[1].split():
            key, separator, value = token.partition("=")
            if not separator or not value or key in fields:
                raise ValueError("Source attribution has malformed or duplicate fields")
            fields[key] = value
        if "codename" in fields:
            if (
                set(fields) - {"codename", "root", "enc"}
                or not is_valid_handle(fields["codename"])
                or ("root" in fields and not is_valid_handle(fields["root"]))
            ):
                raise ValueError("Source attribution has unsupported public fields")
            if "enc" in fields:
                try:
                    raw = base64.b64decode(fields["enc"], validate=True)
                except ValueError:
                    raise ValueError("Source attribution envelope is malformed") from None
                if (
                    len(fields["enc"]) > 16384
                    or len(raw) < 32
                    or not raw.startswith(b"AWI1")
                    or base64.b64encode(raw).decode("ascii") != fields["enc"]
                ):
                    raise ValueError("Source attribution envelope is malformed")
        elif "worktree" in fields:
            if set(fields) - {"worktree", "agent_worktree", "machine", "session", "head"}:
                raise ValueError("Source attribution has unsupported internal fields")
        else:
            raise ValueError("Source attribution provenance is unsupported")
        markers.append(marker)
    if len(markers) > 1:
        raise ValueError("Source attribution is ambiguous; retain one original marker")
    return markers[0] if markers else None


_SOURCE_COMMENT_HEAD_RE = re.compile(r"^<!--\s*agent-worktrees:source\b")
_LIST_PREFIX_RE = re.compile(r"^[ \t]*(?:(?:[-+*]|[0-9]+[.)])[ \t]+)+")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t\r\n]|$)")
_THEMATIC_BREAK_RE = re.compile(
    r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})[ \t\r\n]*$"
)
_HTML_COMMENT_BLOCK_START_RE = re.compile(r"^ {0,3}<!--")


def marker_snapshot(body: str) -> tuple[str, str]:
    """Return a comparable provenance snapshot without raising on malformed markers."""
    try:
        return ("valid", published_marker(body) or "")
    except ValueError:
        return ("malformed", body)


def _strip_comments_outside_inline_code(chunk: str) -> str:
    """Strip ``agent-worktrees:source`` HTML comments outside inline backtick spans."""
    if "agent-worktrees:source" not in chunk:
        return chunk
    parts: list[str] = []
    pos = 0
    n = len(chunk)
    while pos < n:
        next_tick = chunk.find("`", pos)
        next_comment = chunk.find("<!--", pos)
        if next_tick == -1 and next_comment == -1:
            parts.append(chunk[pos:])
            break
        if next_tick != -1 and (next_comment == -1 or next_tick < next_comment):
            parts.append(chunk[pos:next_tick])
            end = next_tick
            while end < n and chunk[end] == "`":
                end += 1
            width = end - next_tick
            close = -1
            search_pos = end
            while search_pos < n:
                cand = chunk.find("`", search_pos)
                if cand == -1:
                    break
                cand_end = cand
                while cand_end < n and chunk[cand_end] == "`":
                    cand_end += 1
                if cand_end - cand == width:
                    close = cand
                    break
                search_pos = cand_end
            if close == -1:
                parts.append(chunk[next_tick:end])
                pos = end
            else:
                after = close + width
                parts.append(chunk[next_tick:after])
                pos = after
            continue
        close_c = chunk.find("-->", next_comment + 4)
        if close_c == -1:
            if _SOURCE_COMMENT_HEAD_RE.match(chunk[next_comment:]):
                raise ValueError("Source attribution comment is unterminated")
            parts.append(chunk[pos:])
            break
        c_end = close_c + 3
        if not _SOURCE_COMMENT_HEAD_RE.match(chunk[next_comment:c_end]):
            parts.append(chunk[pos:c_end])
            pos = c_end
            continue
        line_start = chunk.rfind("\n", pos, next_comment)
        prefix_start = pos if line_start == -1 else line_start + 1
        leading = chunk[prefix_start:next_comment]
        trailing_pos = c_end
        while trailing_pos < n and chunk[trailing_pos] in (" ", "\t"):
            trailing_pos += 1
        at_line_start = (line_start != -1 or pos == 0) and leading.strip(" \t") == ""
        at_line_end = trailing_pos == n or chunk[trailing_pos] in ("\r", "\n")
        if at_line_start and at_line_end:
            parts.append(chunk[pos:prefix_start])
            if trailing_pos < n and chunk[trailing_pos] == "\r":
                trailing_pos += 1
            if trailing_pos < n and chunk[trailing_pos] == "\n":
                trailing_pos += 1
            pos = trailing_pos
        else:
            parts.append(chunk[pos:next_comment])
            pos = c_end
    return "".join(parts)


def _has_unclosed_html_comment(prose_buf: list[str]) -> bool:
    if not prose_buf:
        return False
    joined = "".join(prose_buf)
    last_open = joined.rfind("<!--")
    return last_open != -1 and last_open > joined.rfind("-->")


def strip_unquoted_source_comments(body: str) -> str:
    """Remove non-literal source HTML comments using ``marko``'s literal boundary rules."""
    if _SOURCE not in body or "<!--" not in body:
        return body

    lines = body.splitlines(keepends=True)
    out: list[str] = []
    prose_buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    in_indented_code = False
    prev_blank = True

    def flush_prose() -> None:
        if prose_buf:
            out.append(_strip_comments_outside_inline_code("".join(prose_buf)))
            prose_buf.clear()

    for line in lines:
        if not in_fence and _has_unclosed_html_comment(prose_buf):
            prose_buf.append(line)
            if not _has_unclosed_html_comment(prose_buf):
                flush_prose()
            prev_blank = False
            continue
        after_list = _LIST_PREFIX_RE.sub("", line)
        stripped_leading = after_list.lstrip(" ")
        if not in_fence and stripped_leading.startswith(("```", "~~~")):
            flush_prose()
            in_indented_code = False
            prev_blank = False
            ch = stripped_leading[0]
            run = len(stripped_leading) - len(stripped_leading.lstrip(ch))
            in_fence = True
            fence_char = ch
            fence_len = run
            out.append(line)
            continue
        if in_fence:
            close_cand = line.lstrip(" \t")
            if close_cand.startswith(fence_char * fence_len) and not close_cand.lstrip(
                fence_char
            ).strip():
                in_fence = False
                prev_blank = True
            out.append(line)
            continue
        if not line.strip():
            if not in_indented_code:
                flush_prose()
            out.append(line)
            prev_blank = True
            continue
        if line.startswith(("\t", "    ")):
            if in_indented_code or (not prose_buf and prev_blank):
                in_indented_code = True
                out.append(line)
                prev_blank = False
                continue
        else:
            in_indented_code = False
        if (
            line.lstrip(" \t").startswith(">")
            or stripped_leading.startswith(">")
            or _THEMATIC_BREAK_RE.match(line) is not None
        ):
            flush_prose()
            out.append(line)
            prev_blank = True
            continue
        if _ATX_HEADING_RE.match(after_list) is not None:
            flush_prose()
            prose_buf.append(line)
            flush_prose()
            prev_blank = True
            continue
        if _LIST_PREFIX_RE.match(line) is not None:
            flush_prose()
            prose_buf.append(line)
            prev_blank = False
            continue
        if _HTML_COMMENT_BLOCK_START_RE.match(line) is not None:
            flush_prose()
            prose_buf.append(line)
            if not _has_unclosed_html_comment(prose_buf):
                flush_prose()
                prev_blank = True
            else:
                prev_blank = False
            continue
        prose_buf.append(line)
        prev_blank = False

    flush_prose()
    return "".join(out)


def restore_or_preserve_description(
    current: str,
    requested: str,
    *,
    fallback_marker: str | None | Callable[[], str | None] = "",
) -> str:
    """Ensure rewritten descriptions retain or restore valid source attribution."""
    from .. import auto_attribution

    if not auto_attribution.auto_attribution_enabled():
        return preserve_description(current, requested)
    try:
        original = published_marker(current)
    except ValueError:
        original = None
    if original is not None:
        effective = original
    else:
        resolved_fb = fallback_marker() if callable(fallback_marker) else fallback_marker
        if resolved_fb is None:
            cleaned_anon = strip_unquoted_source_comments(requested)
            return cleaned_anon.rstrip(" \t\r\n") if cleaned_anon != requested else requested
        effective = resolved_fb.strip()
    if not effective:
        return preserve_description(current, requested)
    if published_marker(effective) != effective:
        raise ValueError("Fallback source attribution marker is malformed")
    try:
        supplied = published_marker(requested)
    except ValueError:
        supplied = None
    if supplied == effective:
        return requested
    if supplied is not None and original is not None and supplied != original:
        raise ValueError("Requested description conflicts with the original source attribution")
    cleaned = strip_unquoted_source_comments(requested).rstrip(" \t\r\n")
    newline = "\r\n" if requested.endswith("\r\n") else "\n"
    composed = (cleaned + newline * 2 + effective + newline) if cleaned else (effective + newline)
    if published_marker(composed) != effective:
        raise ValueError(
            "Description has an open literal boundary; source attribution cannot be retained"
        )
    return composed


def preserve_description(current: str, requested: str) -> str:
    """Keep authored bytes and original source; unavailable recovery refuses."""
    original = published_marker(current)
    if original is None:
        raise ValueError(
            "Original source attribution is unavailable; reconcile through the PR's "
            "source owner before editing its description. Title-only updates remain available"
        )
    supplied = published_marker(requested)
    if supplied is not None:
        if supplied != original:
            raise ValueError(
                "Requested description conflicts with the original source attribution"
            )
        return requested
    newline = "\r\n" if requested.endswith("\r\n") else "\n"
    separator = (
        ""
        if not requested or requested.endswith(newline * 2)
        else (newline if requested.endswith(newline) else newline * 2)
    )
    composed = requested + separator + original + newline
    if published_marker(composed) != original:
        raise ValueError(
            "Description has an open literal boundary; source attribution cannot be retained"
        )
    return composed
