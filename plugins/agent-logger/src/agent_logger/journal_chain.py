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
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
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


def _read_prefix(lines: Iterator[str]) -> tuple[str | None, int, list[str]]:
    """Return the predecessor name, the prefix line count, and read-ahead lines.

    The read-ahead lines were consumed from ``lines`` but belong to the history,
    so a caller replaying the same stream yields them before the rest.
    """
    count = 0
    consumed: list[str] = []
    first = ""
    for line in lines:
        count += 1
        consumed.append(line)
        first = line.strip().strip("\0")
        if first:
            break
    if not first:
        return None, 0, consumed
    link = _json_object(first)
    if link is None or link.get("type") != "session.journal_link" or link.get("checkpoint") is True:
        return None, 0, consumed
    data = link.get("data")
    previous = data.get("previousFile") if isinstance(data, dict) else None
    if not isinstance(previous, str) or segment_number(previous) is None:
        return None, 0, consumed
    skip = count
    for line in lines:
        event = _json_object(line.strip())
        if event is None or event.get("checkpoint") is not True:
            return previous, skip, [line]
        skip += 1
    return previous, skip, []


def iter_history_lines(open_segment: OpenSegment) -> Iterator[str]:
    """Yield the original history lines of a possibly rotated journal.

    ``open_segment(name)`` returns a context manager yielding that segment's
    text lines, or ``None`` when the segment does not exist. The head stays
    open from discovery through replay, so a rotation that replaces
    ``events.jsonl`` meanwhile cannot pair this chain with a different head.
    """
    with ExitStack() as stack:
        head = stack.enter_context(open_segment(HEAD_SEGMENT))
        if head is None:
            return
        head_lines = iter(head)
        previous, _, pending = _read_prefix(head_lines)
        plan: list[tuple[str, int]] = []
        current: int | None = None
        while previous is not None and len(plan) < _MAX_SEGMENTS:
            number = segment_number(previous)
            if number is None or (current is not None and number >= current):
                break
            current, name = number, previous
            with open_segment(name) as lines:
                if lines is None:
                    break
                previous, skip, _ = _read_prefix(iter(lines))
            plan.append((name, skip))
        for name, skip in reversed(plan):
            with open_segment(name) as lines:
                if lines is None:
                    continue
                for index, line in enumerate(lines):
                    if index >= skip:
                        yield line
        yield from pending
        yield from head_lines


def is_plain_segment(path: Path) -> bool:
    """Whether ``path`` is a regular file, or absent, rather than a link or reparse point."""
    from agent_logger.sync.provenance import is_link_or_reparse

    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(mode) and not is_link_or_reparse(path, mode)


def live_segment_opener(session_dir: Path) -> OpenSegment:
    """Open segments of a live session directory as UTF-8 text.

    A rotated segment that is a symlink or reparse point reads as absent, so a
    journal link can never redirect the reader outside the session directory.
    """

    @contextmanager
    def opener(name: str) -> Iterator[Iterable[str] | None]:
        path = session_dir / name
        if name != HEAD_SEGMENT and not is_plain_segment(path):
            yield None
            return
        try:
            fh = open(path, encoding="utf-8", errors="replace", newline="\n")
        except FileNotFoundError:
            yield None
            return
        with fh:
            yield fh

    return opener


def iter_session_history(session_dir: Path) -> Iterator[str]:
    """Yield the original history lines of a live session directory."""
    return iter_history_lines(live_segment_opener(session_dir))
