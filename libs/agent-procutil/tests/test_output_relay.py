"""Relay failure diagnostics must be preserved without exposing opaque stderr."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import agent_procutil as pu
from agent_procutil import _output_relay


def test_nonzero_relay_exit_preserves_the_first_recorded_failure() -> None:
    first = OSError("relay input failed")
    relay: Any = _output_relay.ByteRelay.__new__(_output_relay.ByteRelay)
    relay.process = SimpleNamespace(poll=lambda: 1)
    relay._closed = False
    relay._native_error = None
    relay._errors = [first, OSError("later reader failure")]
    relay._reported = threading.Event()
    relay._reported.set()

    with pytest.raises(OSError) as exc:
        relay.check()
    assert exc.value is first


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job and stderr relay contract")
@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        (b"RuntimeError: private diagnostic text\n", "RuntimeError"),
        (b"private diagnostic text" * 390, "overlong line"),
    ],
    ids=["exception", "overlong"],
)
def test_output_relay_preserves_redacted_child_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: bytes, kind: str,
) -> None:
    spawn = pu.spawn_sync_in_kill_on_close_job

    def spawn_failing_child(
        _argv: list[str], **kwargs: Any,
    ) -> tuple[subprocess.Popen[bytes], Any]:
        return spawn(
            [sys.executable, "-I", "-B", "-c",
             f"import sys; sys.stderr.buffer.write({stderr!r}); sys.exit(1)"],
            **kwargs,
        )

    monkeypatch.setattr(pu, "spawn_sync_in_kill_on_close_job", spawn_failing_child)
    with (tmp_path / "output").open("wb") as stream:
        relay = _output_relay.ByteRelay(stream.fileno())
        try:
            assert relay.process.wait(timeout=10) == 1
            assert relay._reported.wait(10)
            with pytest.raises(
                OSError, match=rf"non-JSON stderr: {kind}; contents redacted",
            ) as exc:
                relay.check()
            assert "private diagnostic text" not in str(exc.value)
            assert len(str(exc.value)) < 128
        finally:
            relay.abort(10)
