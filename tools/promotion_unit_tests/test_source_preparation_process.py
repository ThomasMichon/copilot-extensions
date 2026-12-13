"""Pure unit tests for file-backed stdout_fd routing in source_preparation_process."""
from __future__ import annotations

import io
from pathlib import Path
import subprocess
import time
from typing import Any

import pytest

import source_preparation_process as spp


def test_run_routes_file_backed_stdout_via_stdout_fd_to_run_caller_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File-backed stdout must pass stdout_fd directly to run_caller_owned without buffering."""
    owner = spp.procutil_module("owned_process")
    seen: list[dict[str, Any]] = []

    def fake_run_caller_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0, None, b"stream-stderr-ok\n")

    monkeypatch.setattr(owner, "run_caller_owned", fake_run_caller_owned)
    target = tmp_path / "archive.bin"
    with target.open("wb") as output:
        expected_fd = output.fileno()
        result = spp.run(
            ["git", "archive", "--format=tar", "HEAD"],
            deadline=time.monotonic() + 30.0,
            stdout=output,
            text=True,
            errors="replace",
        )
    assert len(seen) == 1
    assert seen[0]["stdout_fd"] == expected_fd
    assert seen[0]["max_stdout_bytes"] == 1
    assert seen[0]["max_stderr_bytes"] == 16 << 20
    assert result.returncode == 0
    assert result.stdout is None
    assert result.stderr == "stream-stderr-ok\n"


def test_run_preserves_bytesio_fallback_when_stdout_has_no_fileno(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-fd binary sinks (e.g. BytesIO) keep the buffered fallback with stdout_fd=None."""
    owner = spp.procutil_module("owned_process")
    seen: list[dict[str, Any]] = []

    def fake_run_caller_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0, b"hello-bytesio", b"")

    monkeypatch.setattr(owner, "run_caller_owned", fake_run_caller_owned)
    buf = io.BytesIO()
    result = spp.run(
        ["git", "archive", "--format=tar", "HEAD"],
        deadline=time.monotonic() + 30.0,
        stdout=buf,
    )
    assert len(seen) == 1
    assert seen[0]["stdout_fd"] is None
    assert seen[0]["max_stdout_bytes"] == 1 << 30
    assert result.returncode == 0
    assert result.stdout is None
    assert buf.getvalue() == b"hello-bytesio"


def test_run_does_not_bypass_transforming_wrapper_like_gzipfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transforming binary wrappers exposing fileno() (e.g. GzipFile) must keep buffered write()."""
    import gzip

    owner = spp.procutil_module("owned_process")
    seen: list[dict[str, Any]] = []

    def fake_run_caller_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0, b"compress-me", b"")

    monkeypatch.setattr(owner, "run_caller_owned", fake_run_caller_owned)
    gz_path = tmp_path / "archive.tar.gz"
    with gzip.open(gz_path, "wb") as gz_out:
        result = spp.run(
            ["git", "archive", "--format=tar", "HEAD"],
            deadline=time.monotonic() + 30.0,
            stdout=gz_out,  # type: ignore[arg-type]
        )
    assert len(seen) == 1
    assert seen[0]["stdout_fd"] is None
    assert seen[0]["max_stdout_bytes"] == 1 << 30
    assert result.returncode == 0
    assert result.stdout is None
    assert gzip.decompress(gz_path.read_bytes()) == b"compress-me"
