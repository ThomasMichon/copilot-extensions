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
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

HEAD_SEGMENT = "events.jsonl"
_MAX_SEGMENTS = 100_000
_MAX_PREFIX_LINE_CHARS = 1024 * 1024  # 1 MiB cap for bounded journal prefix probes

OpenSegment = Callable[[str], AbstractContextManager[Iterable[str] | None]]


@dataclass(frozen=True)
class JournalChainStatus:
    """Summary of a session's rotated journal chain without altering history order."""

    segments: tuple[str, ...]
    missing_predecessor: str | None = None
    invalid_predecessor: str | None = None
    limit_exceeded: bool = False
    declared_rotation: bool = False
    cutoff_pruned: bool = False
    prefix_oversized: bool = False

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def complete(self) -> bool | None:
        if (
            self.missing_predecessor is not None
            or self.invalid_predecessor is not None
            or self.limit_exceeded
        ):
            return False
        if self.segment_count == 0 or self.cutoff_pruned or self.prefix_oversized:
            return None
        return True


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
    if (
        link is None
        or link.get("type") != "session.journal_link"
        or link.get("checkpoint") is True
    ):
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


def iter_history_lines(open_segment: OpenSegment) -> Generator[str, None, None]:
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


class PrefixFilter:
    """Classify a head segment's lines as they are read, without a separate probe.

    ``state`` is ``"start"`` before the first non-blank line, ``"skip"`` inside
    a link-and-checkpoint prefix, and ``"done"`` once original history begins;
    it is a plain string so callers can persist it between bounded passes.
    """

    def __init__(self, state: str = "start") -> None:
        if state not in ("start", "skip", "done"):
            raise ValueError("invalid journal prefix state")
        self.state = state

    def accept(self, line: bytes | str) -> tuple[bool, str | None]:
        """Return whether ``line`` is original history, and a newly seen predecessor."""
        if self.state == "done":
            return True, None
        text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
        stripped = text.strip().strip("\0")
        if self.state == "start":
            if not stripped:
                return True, None
            link = _json_object(stripped) if '"session.journal_link"' in stripped else None
            data = link.get("data") if link is not None else None
            previous = data.get("previousFile") if isinstance(data, dict) else None
            if (
                link is None or link.get("type") != "session.journal_link"
                or link.get("checkpoint") is True
                or not isinstance(previous, str) or segment_number(previous) is None
            ):
                self.state = "done"
                return True, None
            self.state = "skip"
            return False, previous
        event = _json_object(stripped) if '"checkpoint"' in stripped else None
        if event is not None and event.get("checkpoint") is True:
            return False, None
        self.state = "done"
        return True, None


class _ByteLines(Protocol):
    def readline(self, size: int = -1, /) -> bytes: ...


def history_start(stream: _ByteLines, max_line_bytes: int) -> tuple[str | None, int]:
    """Return a byte segment's predecessor name and where its original history starts.

    Reads only the link-and-checkpoint prefix plus one line, each line bounded
    by ``max_line_bytes``; an oversized line ends the prefix. The caller
    repositions ``stream`` afterwards.
    """
    prefix = PrefixFilter()
    previous: str | None = None
    start = 0
    while prefix.state != "done":
        raw = stream.readline(max_line_bytes + 1)
        if not raw or len(raw) > max_line_bytes:
            break
        history, found = prefix.accept(raw)
        if history:
            break
        previous = previous or found
        start += len(raw)
    return previous, start


def predecessor_names(
    first: str | None, read_previous: Callable[[str], str | bool | None],
) -> list[str]:
    """Walk predecessor names oldest first, stopping at a missing segment.

    ``read_previous(name)`` returns that segment's own predecessor name,
    ``None`` when it has none, or ``False`` when the segment is absent.
    """
    chain: list[str] = []
    previous, current = first, None
    while previous is not None and len(chain) < _MAX_SEGMENTS:
        number = segment_number(previous)
        if number is None or (current is not None and number >= current):
            break
        found = read_previous(previous)
        if found is False:
            break
        chain.append(previous)
        current = number
        previous = found if isinstance(found, str) else None
    chain.reverse()
    return chain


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


class _TextLines(Protocol):
    def readline(self, size: int = -1, /) -> str: ...


def _next_bounded_line(
    stream: _TextLines | Iterator[str], max_chars: int
) -> tuple[str | None, bool]:
    """Read at most ``max_chars + 1`` characters from *stream* without unbounded allocation."""
    readline = getattr(stream, "readline", None)
    if callable(readline):
        chunk = readline(max_chars + 1)
        if not isinstance(chunk, str) or not chunk:
            return None, False
        if len(chunk) > max_chars:
            return chunk, True
        return chunk, False
    line = next(stream, None)  # type: ignore[arg-type]
    if line is None:
        return None, False
    if len(line) > max_chars:
        return line, True
    return line, False


def _finish_line_for_replay(stream: _TextLines | Iterator[str], chunk: str) -> str:
    """Reassemble a line that exceeded the prefix bound only when replaying history."""
    if chunk.endswith("\n"):
        return chunk
    readline = getattr(stream, "readline", None)
    if callable(readline):
        rest = readline()
        if isinstance(rest, str):
            return chunk + rest
    return chunk


def _read_prefix_status(
    lines: Iterable[str],
    *,
    capture_pending: bool = False,
    full_checkpoint_filter: bool = False,
    max_line_chars: int = _MAX_PREFIX_LINE_CHARS,
) -> tuple[str | None, str | None, bool, int, bool, list[str]]:
    """Return ``(valid_prev, invalid_prev, declared_link, skip_count, oversized, pending)``.

    During read-only inspection (``full_checkpoint_filter=False``), both the
    initial journal-link probe and subsequent checkpoint probe read at most
    ``max_line_chars`` per line at the stream (matching :func:`history_start`)
    and stop immediately on an oversized line, reporting ``oversized=True``.
    During history replay (``full_checkpoint_filter=True``), oversized lines
    are reassembled so oversized ``checkpoint: true`` records and any following
    checkpoints continue to be filtered from original history.
    """
    stream: _TextLines | Iterator[str]
    if callable(getattr(lines, "readline", None)):
        stream = lines  # type: ignore[assignment]
    else:
        stream = iter(lines)
    count = 0
    first_raw = ""
    first = ""
    while True:
        line, oversized = _next_bounded_line(stream, max_line_chars)
        if line is None:
            return None, None, False, 0, False, []
        count += 1
        if oversized:
            if not full_checkpoint_filter:
                pending = [_finish_line_for_replay(stream, line)] if capture_pending else []
                return None, None, False, 0, True, pending
            line = _finish_line_for_replay(stream, line)
        stripped = line.strip().strip("\0")
        if stripped:
            first_raw = line
            first = stripped
            break
    pending_first = [first_raw] if capture_pending else []
    link = _json_object(first)
    if (
        link is None
        or link.get("type") != "session.journal_link"
        or link.get("checkpoint") is True
    ):
        return None, None, False, 0, False, pending_first
    data = link.get("data")
    previous = data.get("previousFile") if isinstance(data, dict) else None
    if not isinstance(previous, str) or segment_number(previous) is None:
        # Fixed content-free diagnostic: never copy raw/arbitrary previousFile values.
        return None, "invalid-journal-link", True, 0, False, pending_first
    skip = count
    while True:
        line, oversized = _next_bounded_line(stream, max_line_chars)
        if line is None:
            return previous, None, True, skip, False, []
        if oversized:
            if not full_checkpoint_filter:
                pending = [_finish_line_for_replay(stream, line)] if capture_pending else []
                return previous, None, True, skip, True, pending
            line = _finish_line_for_replay(stream, line)
        event = _json_object(line.strip())
        if event is None or event.get("checkpoint") is not True:
            return previous, None, True, skip, False, ([line] if capture_pending else [])
        skip += 1


def inspect_journal_chain(
    open_segment: OpenSegment,
    *,
    max_line_chars: int = _MAX_PREFIX_LINE_CHARS,
) -> JournalChainStatus:
    """Inspect a session's journal chain and detect missing, cyclic, or invalid links.

    Reads only the bounded link-and-checkpoint prefix of each segment in the
    chain (oldest-first order in ``segments``). When ``events.jsonl`` is absent,
    returns an empty status with ``complete=None``. An oversized prefix line is
    reported as unknown (``prefix_oversized=True``, ``complete=None``) without
    allocating unbounded line memory.
    """
    with open_segment(HEAD_SEGMENT) as head:
        if head is None:
            return JournalChainStatus(segments=())
        previous, invalid_prev, declared, _, prefix_oversized, _ = _read_prefix_status(
            head, max_line_chars=max_line_chars
        )

    predecessors: list[str] = []
    missing: str | None = None
    invalid: str | None = invalid_prev
    limit_exceeded = False
    current: int | None = None
    while previous is not None:
        if len(predecessors) >= _MAX_SEGMENTS:
            limit_exceeded = True
            break
        number = segment_number(previous)
        if number is None or (current is not None and number >= current):
            invalid = previous
            break
        with open_segment(previous) as lines:
            if lines is None:
                missing = previous
                break
            next_prev, next_invalid, _, _, seg_oversized, _ = _read_prefix_status(
                lines, max_line_chars=max_line_chars
            )
            if seg_oversized:
                prefix_oversized = True
        predecessors.append(previous)
        current = number
        if next_invalid is not None:
            invalid = next_invalid
            break
        previous = next_prev
    predecessors.reverse()
    predecessors.append(HEAD_SEGMENT)
    return JournalChainStatus(
        segments=tuple(predecessors),
        missing_predecessor=missing,
        invalid_predecessor=invalid,
        limit_exceeded=limit_exceeded,
        declared_rotation=declared,
        prefix_oversized=prefix_oversized,
    )


def iter_history_lines_with_status(
    open_segment: OpenSegment,
    status_sink: list[JournalChainStatus],
    *,
    is_cutoff_pruned: Callable[[str], bool] | None = None,
    max_line_chars: int = _MAX_PREFIX_LINE_CHARS,
) -> Generator[str, None, None]:
    """Yield original history lines and append one :class:`JournalChainStatus` to *status_sink*.

    Uses the same single head-open traversal as :func:`iter_history_lines` so
    analytics captures journal provenance without reopening segments. When
    ``is_cutoff_pruned(name)`` returns ``True`` for a segment omitted due to a
    caller time cutoff, sets ``cutoff_pruned=True`` instead of treating the
    existing file as missing.
    """
    with ExitStack() as stack:
        head = stack.enter_context(open_segment(HEAD_SEGMENT))
        if head is None:
            status_sink.append(JournalChainStatus(segments=()))
            return
        head_lines = head if hasattr(head, "readline") else iter(head)
        previous, invalid_prev, declared, _, prefix_oversized, pending = _read_prefix_status(
            head_lines,
            capture_pending=True,
            full_checkpoint_filter=True,
            max_line_chars=max_line_chars,
        )
        plan: list[tuple[str, int]] = []
        missing: str | None = None
        invalid: str | None = invalid_prev
        limit_exceeded = False
        cutoff_pruned = False
        current: int | None = None
        while previous is not None:
            if len(plan) >= _MAX_SEGMENTS:
                limit_exceeded = True
                break
            number = segment_number(previous)
            if number is None or (current is not None and number >= current):
                invalid = previous if number is not None else "invalid-journal-link"
                break
            with open_segment(previous) as lines:
                if lines is None:
                    if is_cutoff_pruned is not None and is_cutoff_pruned(previous):
                        cutoff_pruned = True
                    else:
                        missing = previous
                    break
                next_prev, next_invalid, _, skip, seg_oversized, _ = _read_prefix_status(
                    lines,
                    full_checkpoint_filter=True,
                    max_line_chars=max_line_chars,
                )
                if seg_oversized:
                    prefix_oversized = True
            plan.append((previous, skip))
            current = number
            if next_invalid is not None:
                invalid = next_invalid
                break
            previous = next_prev
        replayed: list[str] = []
        try:
            for name, skip in reversed(plan):
                with open_segment(name) as lines:
                    if lines is None:
                        if missing is None:
                            missing = name
                        continue
                    replayed.append(name)
                    for index, line in enumerate(lines):
                        if index >= skip:
                            yield line
            yield from pending
            yield from head_lines
        finally:
            status_sink.append(
                JournalChainStatus(
                    segments=(*replayed, HEAD_SEGMENT),
                    missing_predecessor=missing,
                    invalid_predecessor=invalid,
                    limit_exceeded=limit_exceeded,
                    declared_rotation=declared,
                    cutoff_pruned=cutoff_pruned,
                    prefix_oversized=prefix_oversized,
                )
            )


def iter_session_history(session_dir: Path) -> Iterator[str]:
    """Yield the original history lines of a live session directory."""
    return iter_history_lines(live_segment_opener(session_dir))
