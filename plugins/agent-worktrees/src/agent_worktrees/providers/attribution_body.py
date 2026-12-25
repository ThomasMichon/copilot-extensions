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


_SOURCE_COMMENT_HEAD_RE = re.compile(r"<!--\s*agent-worktrees:source\b")


def marker_snapshot(body: str) -> tuple[str, str]:
    """Return a comparable provenance snapshot without raising on malformed markers."""
    try:
        return ("valid", published_marker(body) or "")
    except ValueError:
        return ("malformed", body)


def _norm_to_raw_offsets(body: str) -> list[int]:
    """Map ``marko``'s newline-normalized character indices back to ``body`` offsets."""
    offsets: list[int] = []
    i = 0
    n = len(body)
    while i < n:
        offsets.append(i)
        if body[i] == "\r" and i + 1 < n and body[i + 1] == "\n":
            i += 2
        else:
            i += 1
    offsets.append(n)
    return offsets


def strip_unquoted_source_comments(body: str) -> str:
    """Remove non-literal source HTML comments using ``marko``'s CommonMark AST."""
    if _SOURCE not in body or "<!--" not in body:
        return body

    from marko.block import CodeBlock, FencedCode, HTMLBlock, Quote
    from marko.element import Element
    from marko.inline import CodeSpan, InlineHTML, RawText
    from marko.parser import Parser

    offsets = _norm_to_raw_offsets(body)
    document = Parser().parse(body)
    removals: list[tuple[int, int]] = []
    pending: list[Element] = [
        child for child in reversed(document.children) if isinstance(child, Element)
    ]
    while pending:
        node = pending.pop()
        if isinstance(node, (Quote, CodeBlock, FencedCode, CodeSpan)):
            continue
        if isinstance(node, HTMLBlock):
            if _SOURCE not in node.body:
                continue
            sp = getattr(node, "source_span", None)
            if not (
                isinstance(sp, tuple)
                and len(sp) == 2
                and isinstance(sp[0], int)
                and isinstance(sp[1], int)
            ):
                continue
            rs, re_ = offsets[sp[0]], offsets[sp[1]]
            chunk = body[rs:re_]
            pos = 0
            while True:
                idx = chunk.find("<!--", pos)
                if idx == -1:
                    break
                end_idx = chunk.find("-->", idx + 4)
                if end_idx == -1:
                    if _SOURCE_COMMENT_HEAD_RE.match(chunk[idx:]):
                        raise ValueError("Source attribution comment is unterminated")
                    break
                c_end = end_idx + 3
                if _SOURCE_COMMENT_HEAD_RE.match(chunk[idx:c_end]):
                    removals.append((rs + idx, rs + c_end))
                pos = c_end
            continue
        if isinstance(node, InlineHTML):
            lit = node.children
            if isinstance(lit, str) and _SOURCE_COMMENT_HEAD_RE.match(lit.strip()):
                sp = getattr(node, "source_span", None)
                if (
                    isinstance(sp, tuple)
                    and len(sp) == 2
                    and isinstance(sp[0], int)
                    and isinstance(sp[1], int)
                ):
                    removals.append((offsets[sp[0]], offsets[sp[1]]))
            continue
        if isinstance(node, RawText):
            txt = node.children
            if isinstance(txt, str) and _SOURCE_COMMENT_HEAD_RE.search(txt):
                raise ValueError("Source attribution comment is unterminated")
            continue
        children: object = getattr(node, "children", ())
        if isinstance(children, (list, tuple)):
            pending.extend(
                child for child in reversed(children) if isinstance(child, Element)
            )

    if not removals:
        return body

    removals.sort()
    coalesced: list[tuple[int, int]] = []
    for s, e in removals:
        if coalesced and body[coalesced[-1][1] : s].strip(" \t") == "":
            prev_s, _ = coalesced[-1]
            if "\n" not in body[coalesced[-1][1] : s] and "\r" not in body[coalesced[-1][1] : s]:
                coalesced[-1] = (prev_s, e)
                continue
        coalesced.append((s, e))

    expanded: list[tuple[int, int]] = []
    n = len(body)
    for s, e in coalesced:
        ls = body.rfind("\n", 0, s)
        line_start = 0 if ls == -1 else ls + 1
        te = e
        while te < n and body[te] in (" ", "\t"):
            te += 1
        at_line_start = body[line_start:s].strip(" \t") == ""
        at_line_end = te == n or body[te] in ("\r", "\n")
        if at_line_start and at_line_end:
            if te < n and body[te] == "\r":
                te += 1
            if te < n and body[te] == "\n":
                te += 1
            expanded.append((line_start, te))
        else:
            expanded.append((s, e))

    parts: list[str] = []
    cur = 0
    for s, e in expanded:
        if s > cur:
            parts.append(body[cur:s])
        cur = max(cur, e)
    if cur < n:
        parts.append(body[cur:])
    return "".join(parts)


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
