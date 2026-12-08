"""Read a session's original event history across rotated journal segments.

When Copilot rotates ``events.jsonl`` it moves the earlier history to
``events.<n>.jsonl`` and starts the new head with a ``session.journal_link``
record naming that predecessor, followed by ``"checkpoint": true`` replay
copies of the state needed to resume. The copies duplicate earlier events, so
the original history is every segment without its link-and-checkpoint
prefix, oldest segment first. A missing predecessor ends the history at the
oldest surviving segment, as in the runtime's own journal reader.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

HEAD_SEGMENT = "events.jsonl"
_MAX_SEGMENTS = 100_000

OpenSegment = Callable[[str], AbstractContextManager[Iterable[str] | None]]


def segment_number(name: str) -> int | None:
    """Return ``n`` for a canonical ``events.<n>.jsonl`` name, else ``None``."""
    if not (name.startswith("events.") and name.endswith(".jsonl")):
        return None
    digits = name[len("events.") : -len(".jsonl")]
    if not digits.isascii() or not digits.isdigit() or digits.startswith("0"):
        return None
    return int(digits)


def _json_object(line: str) -> dict[str, object] | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _read_prefix(lines: Iterator[str]) -> tuple[str | None, int]:
    """Return the predecessor name and the number of prefix lines to skip."""
    count = 0
    first = ""
    for line in lines:
        count += 1
        first = line.strip().strip("\0")
        if first:
            break
    if not first:
        return None, 0
    link = _json_object(first)
    if link is None or link.get("type") != "session.journal_link" or link.get("checkpoint") is True:
        return None, 0
    data = link.get("data")
    previous = data.get("previousFile") if isinstance(data, dict) else None
    if not isinstance(previous, str) or segment_number(previous) is None:
        return None, 0
    skip = count
    for line in lines:
        event = _json_object(line.strip())
        if event is None or event.get("checkpoint") is not True:
            break
        skip += 1
    return previous, skip


def iter_history_lines(open_segment: OpenSegment) -> Iterator[str]:
    """Yield the original history lines of a possibly rotated journal.

    ``open_segment(name)`` returns a context manager yielding that segment's
    text lines, or ``None`` when the segment does not exist.
    """
    plan: list[tuple[str, int]] = []
    name = HEAD_SEGMENT
    current: int | None = None
    while len(plan) < _MAX_SEGMENTS:
        with open_segment(name) as lines:
            if lines is None:
                break
            previous, skip = _read_prefix(iter(lines))
        plan.append((name, skip))
        number = segment_number(previous) if previous else None
        if previous is None or number is None or (current is not None and number >= current):
            break
        current, name = number, previous
    for name, skip in reversed(plan):
        with open_segment(name) as lines:
            if lines is None:
                continue
            for index, line in enumerate(lines):
                if index >= skip:
                    yield line


def live_segment_opener(session_dir: Path) -> OpenSegment:
    """Open segments of a live session directory as UTF-8 text."""

    @contextmanager
    def opener(name: str) -> Iterator[Iterable[str] | None]:
        try:
            fh = open(session_dir / name, encoding="utf-8", errors="replace", newline="\n")
        except FileNotFoundError:
            yield None
            return
        with fh:
            yield fh

    return opener


def iter_session_history(session_dir: Path) -> Iterator[str]:
    """Yield the original history lines of a live session directory."""
    return iter_history_lines(live_segment_opener(session_dir))
