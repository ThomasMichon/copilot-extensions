"""Shared output helpers -- colored status lines and ANSI formatting."""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from update_telemetry.human import HumanOperation as _HumanOperationType

    HumanOperation: type[_HumanOperationType] | None
    current_operation: Callable[[], _HumanOperationType | None]
    _native_output: Callable[[], AbstractContextManager[None]]


def _load_human_adapter() -> None:
    if "HumanOperation" in globals():
        return
    try:
        from update_telemetry import human

        globals().update(
            HumanOperation=human.HumanOperation,
            current_operation=human.current_operation,
            _native_output=human.native_output,
        )
    except ImportError:
        globals().update(HumanOperation=None, current_operation=lambda: None)


def __getattr__(name: str) -> Any:
    if name in {"HumanOperation", "current_operation", "_native_output"}:
        _load_human_adapter()
        if name in globals():
            return globals()[name]
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | {"HumanOperation", "current_operation", "_native_output"})


def human_operation(label: str, *, enabled: bool = True) -> AbstractContextManager[Any]:
    """Return the optional human-progress scope without eager adapter imports."""
    _load_human_adapter()
    factory = globals()["HumanOperation"]
    return cast(AbstractContextManager[Any], factory(label)) if factory is not None and enabled else contextlib.nullcontext()


def native_output() -> AbstractContextManager[None]:
    """Temporarily use the adapter's native-output scope when it is available."""
    _load_human_adapter()
    if globals()["HumanOperation"] is None:
        return contextlib.nullcontext()
    return cast(Callable[[], AbstractContextManager[None]], globals()["_native_output"])()


def _human(message: str, state: str | None = None) -> bool:
    _load_human_adapter()
    operation = cast("Callable[[], _HumanOperationType | None]", globals()["current_operation"])()
    if operation is None:
        return False
    operation.progress(message, state=state)
    return True


#: Envelope schema version for :func:`_json_output`'s versioned JSON mode.
_JSON_SCHEMA_VERSION = 1

#: Maximum bytes passed to a single ``os.write(1, ...)`` call.
#: Staying at or below 16 KiB avoids Windows console/ConPTY/CRT single-write
#: buffer ceilings (which can surface as ``OSError: [Errno 22]`` on large
#: payloads) while keeping syscall overhead negligible for big JSON envelopes.
_STDOUT_WRITE_CHUNK_BYTES = 16384


def _utf8_chunk_end(data: bytes, start: int, max_bytes: int) -> int:
    """Return an end index in ``(start, len(data)]`` that avoids splitting a
    UTF-8 codepoint across ``os.write`` chunks whenever possible."""
    total = len(data)
    limit = min(start + max(1, max_bytes), total)
    if limit >= total:
        return total
    end = limit
    while end > start and (data[end] & 0xC0) == 0x80:
        end -= 1
    return end if end > start else limit


def write_real_stdout(payload: str, *, read_only: bool = False) -> None:
    """Write *payload* once to the real stdout, never replaying on failure.

    :func:`capture_json_output` swaps ``sys.__stdout__`` for an in-memory
    :class:`io.StringIO`; write straight to that (no OS handle involved, so
    nothing can be partially delivered). Otherwise write directly to the
    real OS fd 1 in bounded UTF-8-aligned chunks -- bypassing
    ``sys.__stdout__``'s buffered TextIOWrapper (and its separate ``flush()``
    step) while handling POSIX/Windows short writes and avoiding oversized
    single writes that fail with ``OSError`` 22 on Windows console/SSH
    handles. Already-delivered bytes are never replayed; any write error
    reports clearly to stderr (including incomplete-output status when bytes
    were already emitted) and exits non-zero. The failure does not establish
    the operation's outcome; opt in to direct retry guidance only for a
    proven read-only command.
    """
    stream = sys.__stdout__
    if isinstance(stream, io.StringIO):
        stream.write(payload)
        return
    raw = payload.encode("utf-8", errors="replace")
    total = len(raw)
    written = 0
    try:
        while written < total:
            end = _utf8_chunk_end(raw, written, _STDOUT_WRITE_CHUNK_BYTES)
            chunk = raw[written:end]
            count = os.write(1, chunk)
            if count <= 0 or count > len(chunk):
                raise OSError(
                    errno.EIO,
                    f"invalid stdout write byte count ({count} for {len(chunk)} bytes)",
                )
            written += count
    except OSError as exc:
        detail = "; emitted output is incomplete" if written else ""
        recovery = (
            "Retry this read-only command in a fresh terminal."
            if read_only else
            "A known read-only command can be retried in a fresh terminal. "
            "Otherwise, the operation may already have taken effect: inspect "
            "or reconcile the original result or receipt before any retry."
        )
        print(
            f"agent-worktrees: stdout write failed after {written} of {total} bytes "
            f"({exc}){detail}. The stdout handle appears to be broken. {recovery}",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def json_output_text(data: dict[str, Any]) -> str:
    """Serialize the exact versioned, indented stdout envelope."""
    envelope = {"version": _JSON_SCHEMA_VERSION, **data}
    return json.dumps(envelope, indent=2) + "\n"


def with_launch_trace_support(data: dict[str, Any]) -> dict[str, Any]:
    """Attach optional native support from the already selected interpreter."""
    nested = data.get("launch")
    launch = nested if isinstance(nested, dict) else data
    if launch.get("action") not in {"exec", "refresh"}:
        return data
    try:
        from process_telemetry.command_errors_assets import native_powershell_support

        support = native_powershell_support()
    except Exception:
        support = {"version": 1, "available": False}
    decorated = {**launch, "command_trace_support": support}
    return {**data, "launch": decorated} if isinstance(nested, dict) else decorated


def _json_output(data: dict[str, Any], *, read_only: bool = False) -> None:
    """Write a versioned JSON envelope to the real stdout.

    Always writes to ``sys.__stdout__`` so it works inside
    :func:`stdout_to_stderr` blocks.
    """
    text = json_output_text(with_launch_trace_support(data))
    if read_only:
        write_real_stdout(text, read_only=True)
    else:
        write_real_stdout(text)


def _json_error(message: str, exit_code: int = 1) -> int:
    """Emit a JSON error envelope and return the exit code."""
    _json_output({"error": message})
    return exit_code


@contextlib.contextmanager
def capture_json_output() -> Iterator[io.StringIO]:
    """Capture a nested command's :func:`_json_output` result in-process.

    ``_json_output`` deliberately writes to ``sys.__stdout__`` (not
    ``sys.stdout``) so its envelope still reaches the real terminal from
    inside a :func:`stdout_to_stderr` block -- which means a plain
    ``contextlib.redirect_stdout`` (which only swaps ``sys.stdout``) never
    sees it: ``buf.getvalue()`` comes back empty every time, confirmed live
    (agent-bridge-cli-mode-sessions Phase 4 validation) both locally and over
    a remote venue SSH session. A caller that needs to inspect a nested JSON
    CLI command's result in-process (e.g. `` `copilot` `` reusing ``embody``'s
    create-or-resume result) must swap ``sys.__stdout__`` itself for the
    duration, exactly the level ``_json_output`` actually writes to.
    """
    buf = io.StringIO()
    saved = sys.__stdout__
    setattr(sys, "__stdout__", buf)
    try:
        yield buf
    finally:
        setattr(sys, "__stdout__", saved)



def ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 if the console uses a lossy codec.

    Windows consoles default to cp1252 which cannot encode the Unicode
    glyphs used by the status helpers below (checkmarks, arrows, box
    drawing).  Calling this early in main() avoids UnicodeEncodeError
    regardless of how the process was launched.
    """
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        enc = getattr(stream, "encoding", "utf-8") or "utf-8"
        if enc.lower().replace("-", "") not in ("utf8", "utf_8"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _supports_color() -> bool:
    """Check if the terminal supports ANSI colors."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


_COLOR = _supports_color()


@contextlib.contextmanager
def stdout_to_stderr() -> Iterator[None]:
    """Redirect sys.stdout to sys.stderr so all print/write goes to the terminal.

    Callers can still write to the real stdout via sys.__stdout__.
    Re-evaluates color support after the swap since stderr may be a TTY
    even when stdout is a pipe.
    """
    global _COLOR
    saved = sys.stdout
    saved_color = _COLOR
    sys.stdout = sys.stderr
    _COLOR = _supports_color()
    try:
        yield
    finally:
        sys.stdout = saved
        _COLOR = saved_color

# ANSI color codes
_COLORS: dict[str, str] = {
    "reset": "\033[0m",
    "red": "\033[0;31m",
    "green": "\033[0;32m",
    "yellow": "\033[0;33m",
    "cyan": "\033[0;36m",
    "magenta": "\033[0;35m",
    "dim": "\033[2m",
    "bold": "\033[1m",
}


def _c(color: str, text: str) -> str:
    if not _COLOR:
        return text
    return f"{_COLORS.get(color, '')}{text}{_COLORS['reset']}"


def ok(msg: str) -> None:
    if _human(msg, "done"):
        return
    print(f"  {_c('green', '✓')} {msg}")


def changed(msg: str) -> None:
    if _human(msg, "done"):
        return
    print(f"  {_c('yellow', '→')} {msg}")


def skipped(msg: str) -> None:
    if _human(msg, "skipped"):
        return
    print(f"  {_c('cyan', '○')} {msg}")


def err(msg: str) -> None:
    if _human(msg, "failed"):
        return
    print(f"  {_c('red', '✗')} {msg}")


def header(name: str) -> None:
    if _human(name):
        return
    bar = "═" * max(0, 56 - len(name))
    print()
    print(f"{_c('cyan', f'═══ {name} ')}{_c('dim', bar)}")


def dry_run(msg: str) -> None:
    if _human(f"(dry-run) {msg}", "skipped"):
        return
    print(f"  {_c('magenta', '▷')} (dry-run) {msg}")


def warn(msg: str) -> None:
    if _human(msg, "warning"):
        return
    print(f"  {_c('yellow', '⚠️')}  {msg}")


def info(msg: str) -> None:
    if _human(msg):
        return
    print(f"  {msg}")


def _emit_register_session_result(args: argparse.Namespace, result: dict[str, Any]) -> None:
    text = json.dumps(result, separators=(",", ":"))
    holder = getattr(args, "result_holder", None)
    if isinstance(holder, list):
        holder.append(text)
    else:
        print(text)
