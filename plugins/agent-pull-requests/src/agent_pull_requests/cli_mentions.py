"""CommonMark-aware outbound ``@mention`` neutralization for ``agent-pull-requests``."""

from __future__ import annotations

import argparse
import os
import re
import tempfile
from pathlib import Path

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_AUTOLINK_AT_RE = re.compile(r"<(?:https?://|mailto:)[^<>\s]+>")
_URL_AT_RE = re.compile(r"https?://[^\s<>\"\]]+")
_MENTION_AT_RE = re.compile(
    r"@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9_.-]+)?)"
)
_NON_MENTION_PREFIX = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_/.-+"
)
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n")


def _find_code_span_close(chunk: str, start: int, tick_len: int, limit: int) -> int:
    """Find matching exact-length closing backtick run before ``limit`` per CommonMark."""
    pos = start
    while pos < limit:
        nxt = chunk.find("`", pos, limit)
        if nxt == -1:
            return -1
        run_end = nxt
        while run_end < limit and chunk[run_end] == "`":
            run_end += 1
        if (run_end - nxt) == tick_len:
            return run_end
        pos = run_end
    return -1


def _consume_url_end(paragraph: str, start: int, raw_end: int) -> int:
    end = raw_end
    while end > start and paragraph[end - 1] in ".,;:!?" and paragraph[end - 1] != "/":
        end -= 1
    while end > start and paragraph[end - 1] == ")":
        span = paragraph[start : end - 1]
        if span.count("(") < span.count(")") + 1:
            end -= 1
        else:
            break
    return end


def _sanitize_unfenced_chunk(chunk: str) -> str:
    """Scan escapes, HTML comments, code spans, URLs, and ``@mentions`` in one pass."""
    if not chunk or "@" not in chunk:
        return chunk
    out: list[str] = []
    n = len(chunk)
    idx = 0
    prev_unescaped_tick = False
    while idx < n:
        ch = chunk[idx]
        if ch == "\\" and (idx + 1) < n and chunk[idx + 1] in _ASCII_PUNCT:
            out.append(chunk[idx : idx + 2])
            idx += 2
            prev_unescaped_tick = False
            continue
        if chunk.startswith("<!--", idx):
            comment_end = chunk.find("-->", idx + 4)
            if comment_end != -1:
                out.append(chunk[idx : comment_end + 3])
                idx = comment_end + 3
                prev_unescaped_tick = False
                continue
        if ch == "`":
            run_end = idx
            while run_end < n and chunk[run_end] == "`":
                run_end += 1
            blank_m = _BLANK_LINE_RE.search(chunk, run_end)
            para_limit = blank_m.start() if blank_m is not None else n
            span_close = _find_code_span_close(
                chunk, run_end, run_end - idx, para_limit
            )
            if span_close != -1:
                out.append(chunk[idx:span_close])
                idx = span_close
            else:
                out.append(chunk[idx:run_end])
                idx = run_end
            prev_unescaped_tick = True
            continue
        if ch == "<":
            auto_m = _AUTOLINK_AT_RE.match(chunk, idx)
            if auto_m is not None:
                out.append(auto_m.group(0))
                idx = auto_m.end()
                prev_unescaped_tick = False
                continue
        if ch == "h" and (
            chunk.startswith("https://", idx) or chunk.startswith("http://", idx)
        ):
            url_m = _URL_AT_RE.match(chunk, idx)
            if url_m is not None:
                url_end = _consume_url_end(chunk, idx, url_m.end())
                out.append(chunk[idx:url_end])
                idx = url_end
                prev_unescaped_tick = False
                continue
        if ch == "@":
            prev_ch = chunk[idx - 1] if idx > 0 else ""
            if not prev_ch or prev_ch not in _NON_MENTION_PREFIX:
                men_m = _MENTION_AT_RE.match(chunk, idx)
                if men_m is not None:
                    men_end = men_m.end()
                    next_is_unescaped_tick = men_end < n and chunk[men_end] == "`"
                    prefix_pad = " " if prev_unescaped_tick else ""
                    suffix_pad = " " if next_is_unescaped_tick else ""
                    out.append(f"{prefix_pad}`@{men_m.group(1)}`{suffix_pad}")
                    idx = men_end
                    prev_unescaped_tick = False
                    continue
        out.append(ch)
        idx += 1
        prev_unescaped_tick = False
    return "".join(out)


def sanitize_outbound_mentions(text: str) -> str:
    """Wrap bare ``@user`` / ``@org/team`` mentions in inline code outside code/URLs/emails."""
    from .cli_convergence import convergence_enabled

    if not text or "@" not in text or not convergence_enabled():
        return text
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    unfenced: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        stripped_nl = line.rstrip("\r\n")
        if fence_char:
            result.append(line)
            close_re = re.compile(
                rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
            )
            if close_re.match(stripped_nl):
                fence_char = ""
                fence_len = 0
            continue
        open_m = _FENCE_OPEN_RE.match(stripped_nl)
        if open_m is not None:
            marker, info = open_m.group(1), open_m.group(2)
            if marker[0] == "~" or "`" not in info:
                if unfenced:
                    result.append(_sanitize_unfenced_chunk("".join(unfenced)))
                    unfenced.clear()
                fence_char = marker[0]
                fence_len = len(marker)
                result.append(line)
                continue
        unfenced.append(line)
    if unfenced:
        result.append(_sanitize_unfenced_chunk("".join(unfenced)))
    return "".join(result)


def prepare_sanitized_namespace(
    args: argparse.Namespace,
) -> tuple[argparse.Namespace, list[Path]]:
    """Sanitize outbound text and file-backed body/comment inputs unless opted out."""
    from .cli_convergence import convergence_enabled

    copied = argparse.Namespace(**vars(args))
    if not convergence_enabled() or bool(getattr(args, "allow_mentions", False)):
        return copied, []
    cleanup: list[Path] = []
    for attr_name in ("title", "body", "comment"):
        raw_val = getattr(copied, attr_name, None)
        if isinstance(raw_val, str) and raw_val:
            setattr(copied, attr_name, sanitize_outbound_mentions(raw_val))
    has_claimant_dir = getattr(copied, "claimant_dir", None) is not None
    from .native_author import anchor_caller_path

    for file_attr in ("body_file", "comment_file"):
        raw_path = getattr(copied, file_attr, None)
        if not isinstance(raw_path, str) or not raw_path:
            continue
        anchored = Path(anchor_caller_path(raw_path, has_claimant_dir=has_claimant_dir))
        original_text = anchored.read_text(encoding="utf-8")
        sanitized_text = sanitize_outbound_mentions(original_text)
        if sanitized_text == original_text:
            continue
        fd, tmp_name = tempfile.mkstemp(prefix="apr-sanitized-", suffix=".md")
        tmp_path = Path(tmp_name)
        cleanup.append(tmp_path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(sanitized_text)
        setattr(copied, file_attr, str(tmp_path))
    return copied, cleanup
