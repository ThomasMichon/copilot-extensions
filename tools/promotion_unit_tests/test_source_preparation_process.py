"""Tests for streaming stdout file-descriptor execution in source_preparation_process."""
from __future__ import annotations

import io
from pathlib import Path
import sys
import time
from typing import Any

import pytest

import source_preparation_process as spp


def test_run_streams_stdout_fd_via_run_owned_without_buffering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File-backed stdout must stream via run_owned(output_fds=...) instead of run_caller_owned."""
    owner = spp.procutil_module("owned_process")
    called_caller_owned = False

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called_caller_owned
        called_caller_owned = True
        raise AssertionError("file-backed stdout must not buffer through run_caller_owned")

    monkeypatch.setattr(owner, "run_caller_owned", forbidden)
    target = tmp_path / "archive.bin"
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'\\x00\\x01\\x02\\x03' * (512 * 1024)); "
        "sys.stderr.write('stream-stderr-ok\\n')"
    )
    with target.open("wb") as output:
        result = spp.run(
            [sys.executable, "-c", script],
            deadline=time.monotonic() + 30.0,
            stdout=output,
            text=True,
            errors="replace",
        )
    assert not called_caller_owned
    assert result.returncode == 0
    assert result.stdout is None
    assert result.stderr == "stream-stderr-ok\n"
    data = target.read_bytes()
    assert len(data) == 2 * 1024 * 1024
    assert data == b"\x00\x01\x02\x03" * (512 * 1024)


def test_run_streams_stdout_fd_preserves_nonzero_stderr_and_fallback_for_bytesio(
    tmp_path: Path,
) -> None:
    """Non-zero exit preserves stderr in streaming mode; non-fd BytesIO still works via fallback."""
    target = tmp_path / "failed.bin"
    with target.open("wb") as output:
        failed = spp.run(
            [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
            deadline=time.monotonic() + 30.0,
            stdout=output,
            text=True,
            errors="replace",
        )
    assert failed.returncode == 3
    assert failed.stdout is None
    assert failed.stderr == "boom\n"

    buf = io.BytesIO()
    fallback = spp.run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello-bytesio')"],
        deadline=time.monotonic() + 30.0,
        stdout=buf,
    )
    assert fallback.returncode == 0
    assert fallback.stdout is None
    assert buf.getvalue() == b"hello-bytesio"
