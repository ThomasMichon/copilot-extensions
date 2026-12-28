"""Tests for ``output.write_real_stdout``'s resilience to a broken stdout
handle, used by both ``_emit_plan`` (resolve's launch-plan handoff) and
``_json_output`` (the shared ``--json`` envelope writer).

Reproduces a live crash: these writers used to go straight to
``sys.__stdout__.write()`` + ``.flush()`` with no error handling. When the
hosting terminal/console has already torn down the real stdout handle
(observed on Windows as ``OSError: [Errno 22] Invalid argument`` from
``flush()``), that propagated as an unhandled traceback, crashing the whole
resume with no useful plan delivered and no actionable message.

The fix writes directly to the real OS fd (bypassing the buffered
TextIOWrapper and its separate flush step) so a fault can never leave an
indeterminate amount already delivered -- the first naive fix (try the
buffered write, catch OSError, replay through a raw fd) could duplicate
already-flushed bytes and was caught in review; these tests guard against
that regression too.
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import output


@pytest.fixture(autouse=True)
def _no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep _emit_plan's payload minimal/hermetic regardless of host state.
    monkeypatch.setattr(cfg, "active_project", lambda: None)


def test_emit_plan_writes_to_real_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    plan = {"action": "noop"}
    m._emit_plan(plan)
    out, _err = capfd.readouterr()
    assert json.loads(out.strip()) == plan


def test_write_real_stdout_uses_swapped_stringio_for_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``capture_json_output`` swaps ``sys.__stdout__`` for a StringIO; that
    in-memory case must go through the Python-level stream, not fd 1, or the
    capture would always come back empty."""
    buf = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", buf)
    output.write_real_stdout('{"ok": true}\n')
    assert buf.getvalue() == '{"ok": true}\n'


def test_write_real_stdout_never_replays_on_a_broken_real_handle(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A broken real console handle must report a single clear failure, not
    attempt a buffered write that could partially succeed and then be
    duplicated by a raw-fd replay."""
    def _boom(_fd: int, _data: bytes) -> int:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(os, "write", _boom)
    with pytest.raises(SystemExit) as excinfo:
        output.write_real_stdout('{"action": "noop"}\n')
    assert excinfo.value.code == 1
    out, err = capfd.readouterr()
    assert out == ""  # nothing was ever written/duplicated
    assert "broken" in err.lower()


def test_write_real_stdout_chunks_large_utf8_payload_without_splitting_codepoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large payloads must be written in bounded chunks that respect multi-byte
    UTF-8 boundaries so Windows console/SSH single-write limits do not trigger
    Errno 22 or split glyphs."""
    chunk_limit = 64
    monkeypatch.setattr(output, "_STDOUT_WRITE_CHUNK_BYTES", chunk_limit)
    # 3-byte euro signs and 4-byte emoji ensure multi-byte sequences straddle
    # every 64-byte boundary.
    payload = ("a" * 62 + "€" + "b" * 61 + "😀") * 6

    observed_chunks: list[bytes] = []

    def _capture_write(fd: int, data: bytes) -> int:
        assert fd == 1
        assert 0 < len(data) <= chunk_limit
        # Every chunk must be valid standalone UTF-8.
        data.decode("utf-8")
        observed_chunks.append(bytes(data))
        return len(data)

    monkeypatch.setattr(os, "write", _capture_write)
    output.write_real_stdout(payload)
    assert len(observed_chunks) > 1
    assert b"".join(observed_chunks).decode("utf-8") == payload


def test_write_real_stdout_resumes_after_short_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short writes from ``os.write`` must advance cleanly without duplicating
    or dropping trailing bytes."""
    monkeypatch.setattr(output, "_STDOUT_WRITE_CHUNK_BYTES", 32)
    payload = json.dumps({"items": list(range(50))}) + "\n"
    delivered = bytearray()

    def _short_write(fd: int, data: bytes) -> int:
        assert fd == 1
        take = min(7, len(data))
        delivered.extend(data[:take])
        return take

    monkeypatch.setattr(os, "write", _short_write)
    output.write_real_stdout(payload)
    assert delivered.decode("utf-8") == payload


def test_write_real_stdout_mid_stream_failure_reports_incomplete_without_replay(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """If ``os.write`` fails after delivering an earlier chunk, fail closed with
    an incomplete-output diagnostic and never replay already-written bytes."""
    monkeypatch.setattr(output, "_STDOUT_WRITE_CHUNK_BYTES", 16)
    payload = "0123456789abcdef" * 4
    calls: list[bytes] = []

    def _fail_on_third(fd: int, data: bytes) -> int:
        assert fd == 1
        calls.append(bytes(data))
        if len(calls) == 3:
            raise OSError(22, "Invalid argument")
        return len(data)

    monkeypatch.setattr(os, "write", _fail_on_third)
    with pytest.raises(SystemExit) as excinfo:
        output.write_real_stdout(payload)
    assert excinfo.value.code == 1
    assert len(calls) == 3
    _out, err = capfd.readouterr()
    assert "32 of 64 bytes" in err
    assert "incomplete" in err.lower()
    assert "broken" in err.lower()


@pytest.mark.parametrize("bad_count", [0, -1, 999])
def test_write_real_stdout_rejects_invalid_write_count(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    bad_count: int,
) -> None:
    """A zero, negative, or out-of-range write return count must terminate
    instead of spinning or corrupting the offset."""
    monkeypatch.setattr(os, "write", lambda _fd, _data: bad_count)
    with pytest.raises(SystemExit) as excinfo:
        output.write_real_stdout('{"ok": true}\n')
    assert excinfo.value.code == 1
    _out, err = capfd.readouterr()
    assert "invalid stdout write byte count" in err.lower()

