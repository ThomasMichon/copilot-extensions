"""Conservative last-page evidence from bounded GitHub response headers."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

_FIELD = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_LINK = re.compile(r'<([^<>\s]+)>;\s*rel="(first|prev|next|last)"')


class LinkedResponse(tuple[int, str]):
    """Preserve status/body unpacking while carrying optional pagination proof."""

    last_page: bool | None

    def __new__(cls, status: int, body: str, last_page: bool | None) -> LinkedResponse:
        selected = super().__new__(cls, (status, body))
        selected.last_page = last_page
        return selected


def _last_page(value: str, url: str) -> bool | None:
    current = urlsplit(url)
    query = parse_qs(current.query, strict_parsing=True)
    query.pop("page", None)
    relations: set[str] = set()
    for item in value.split(","):
        match = _LINK.fullmatch(item.strip())
        if match is None or match[2] in relations:
            return None
        try:
            target = urlsplit(match[1])
            target_query = parse_qs(target.query, strict_parsing=True)
            page = target_query.pop("page", [])
            if (
                (target.scheme, target.netloc, target.path)
                != (current.scheme, current.netloc, current.path)
                or target.fragment or target_query != query or len(page) != 1
                or re.fullmatch(r"[1-9][0-9]*", page[0]) is None
            ):
                return None
        except ValueError:
            return None
        relations.add(match[2])
    return "next" not in relations


def linked_response(status: int, raw: str, url: str) -> LinkedResponse:
    """Read final headers; absent framing in legacy doubles supplies no proof."""
    if not raw.startswith("HTTP/"):
        return LinkedResponse(status, raw, None)
    while raw.startswith("HTTP/"):
        headers, separator, body = raw.partition("\r\n\r\n")
        if not separator:
            headers, separator, body = raw.partition("\n\n")
        if not separator or len(headers.encode("utf-8")) > 32768:
            raise ValueError("invalid inventory response headers")
        lines = headers.splitlines()
        match = re.fullmatch(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", lines[0])
        if match is None:
            raise ValueError("invalid inventory response status")
        code = int(match[1])
        if code < 200:
            raw = body
            continue
        if code != status:
            raise ValueError("inconsistent inventory response status")
        links: list[str] = []
        valid = True
        for line in lines[1:]:
            key, colon, value = line.partition(":")
            if (
                not colon or _FIELD.fullmatch(key) is None
                or any(ord(char) < 32 and char != "\t" or ord(char) == 127 for char in value)
            ):
                valid = False
            if key.lower() == "link":
                links.append(value.strip())
        last_page = None
        if valid and not links:
            last_page = True
        elif valid and len(links) == 1:
            last_page = _last_page(links[0], url)
        return LinkedResponse(status, body, last_page)
    raise ValueError("missing final inventory response headers")
