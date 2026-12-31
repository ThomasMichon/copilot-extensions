"""Tests for tolerant UTF-8 decoding on run_installation_owned and run_caller_owned."""

from __future__ import annotations

import os
import sys
from typing import Any, cast

import pytest

from agent_procutil import _caller_owned as protocol
from agent_procutil import owned_process as ownership
from agent_procutil.owned_process import OutputLimitExceeded


def _native_supported() -> bool:
    try:
        ownership.require_caller_owned_support()
    except (OSError, RuntimeError):
        return False
    return True


native_execution = pytest.mark.skipif(
    not _native_supported(),
    reason="native caller-owned execution is unavailable in this environment",
)


def _python_cmd(code: str) -> list[str]:
    return [sys.executable, "-I", "-c", code]


@native_execution
@pytest.mark.parametrize("exit_code", [0, 7])
def test_installation_owned_tolerates_non_utf8_child_output_and_preserves_exit_code(
    exit_code: int,
) -> None:
    """run_installation_owned defaults to errors='replace' so localized non-UTF-8
    bytes (e.g. Windows cp936) never mask the installer's real exit status."""
    settled: list[bool] = []
    program = (
        "import sys; "
        "sys.stdout.buffer.write(b'cp936-out:\\xa1\\xfe\\r\\n'); "
        "sys.stderr.buffer.write(b'cp936-err:\\xff\\xa1\\n'); "
        f"sys.exit({exit_code})"
    )
    result = ownership.run_installation_owned(
        _python_cmd(program),
        timeout=10.0,
        max_stdout_bytes=4096,
        max_stderr_bytes=4096,
        on_settled=lambda: settled.append(True),
    )
    assert result.returncode == exit_code
    assert settled == [True]
    assert result.stdout == "cp936-out:\ufffd\ufffd\n"
    assert result.stderr == "cp936-err:\ufffd\ufffd\n"


@native_execution
def test_installation_owned_strict_override_rejects_invalid_utf8() -> None:
    """Callers needing strict UTF-8 on run_installation_owned can pass errors='strict'."""
    with pytest.raises(UnicodeError):
        ownership.run_installation_owned(
            _python_cmd("import sys; sys.stderr.buffer.write(b'bad:\\xff')"),
            timeout=10.0,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
            errors="strict",
        )


@native_execution
def test_caller_owned_keeps_strict_default_and_supports_explicit_replace() -> None:
    """run_caller_owned retains strict UTF-8 by default and supports opt-in errors='replace'."""
    program = (
        "import sys; "
        "sys.stdout.buffer.write(b'out:\\xa1'); "
        "sys.stderr.buffer.write(b'err:\\xff'); "
        "sys.exit(3)"
    )
    with pytest.raises(UnicodeError):
        ownership.run_caller_owned(
            _python_cmd(program),
            timeout=10.0,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
    result = ownership.run_caller_owned(
        _python_cmd(program),
        timeout=10.0,
        max_stdout_bytes=4096,
        max_stderr_bytes=4096,
        errors="replace",
    )
    assert result.returncode == 3
    assert result.stdout == "out:\ufffd"
    assert result.stderr == "err:\ufffd"


@pytest.mark.parametrize(
    "bad_errors",
    [
        "bogus",
        "xmlcharrefreplace",
        "namereplace",
        "surrogateescape",
        123,
        None,
    ],
)
def test_invalid_errors_handler_rejected_before_spawn_with_single_settlement(
    monkeypatch: pytest.MonkeyPatch,
    bad_errors: object,
) -> None:
    """Unsupported or encode-only error handlers fail before native launch and settle once."""
    settled: list[bool] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("invalid errors value reached native spawn")

    monkeypatch.setattr(protocol, "_run_owned", forbidden)
    with pytest.raises(ValueError, match="text error handler"):
        ownership.run_caller_owned(
            ["python", "-c", "pass"],
            timeout=5.0,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
            on_settled=lambda: settled.append(True),
            errors=cast(str, bad_errors),
        )
    assert settled == [True]


def test_binary_capture_rejects_non_default_errors_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """binary=True combined with non-default errors fails at preparation without spawning."""
    settled: list[bool] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("binary+errors reached native spawn")

    monkeypatch.setattr(protocol, "_run_owned", forbidden)
    with pytest.raises(ValueError, match="binary capture"):
        ownership.run_caller_owned(
            ["python", "-c", "pass"],
            timeout=5.0,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
            binary=True,
            on_settled=lambda: settled.append(True),
            errors="replace",
        )
    assert settled == [True]


def test_validate_accepts_allowed_errors_and_rejects_unknown_directly() -> None:
    """Wire-frame _validate accepts the four decode-safe handlers and rejects others."""
    base: dict[str, object] = {
        "argv": ["tool"],
        "timeout": 5.0,
        "input_text": None,
        "capture": True,
        "limits": [4096, 4096],
    }
    for handler in ("strict", "replace", "ignore", "backslashreplace"):
        validated = protocol._validate({**base, "errors": handler})
        assert validated.get("errors") == handler
    with pytest.raises(ValueError, match="text error handler"):
        protocol._validate({**base, "errors": "xmlcharrefreplace"})
    with pytest.raises(ValueError, match="binary capture"):
        protocol._validate({**base, "binary": True, "errors": "replace"})


@native_execution
def test_replace_decoding_exact_multikib_limit_and_overflow_bound() -> None:
    """Filling both stdout and stderr with multi-KiB invalid bytes fits within
    the capture/frame limits, while one extra raw byte still raises OutputLimitExceeded."""
    limit = 4096
    result = ownership.run_installation_owned(
        _python_cmd(
            f"import sys; sys.stdout.buffer.write(b'\\xff' * {limit}); "
            f"sys.stderr.buffer.write(b'\\xfe' * {limit})"
        ),
        timeout=10.0,
        max_stdout_bytes=limit,
        max_stderr_bytes=limit,
        errors="replace",
    )
    assert result.returncode == 0
    assert result.stdout == "\ufffd" * limit
    assert result.stderr == "\ufffd" * limit

    with pytest.raises(OutputLimitExceeded) as caught:
        ownership.run_installation_owned(
            _python_cmd(f"import sys; sys.stdout.buffer.write(b'\\xff' * {limit + 1})"),
            timeout=10.0,
            max_stdout_bytes=limit,
            max_stderr_bytes=limit,
            errors="replace",
        )
    assert caught.value.stream == "stdout"
    assert caught.value.limit == limit


@native_execution
def test_update_driver_executor_captures_non_utf8_output_and_drains_next_request(
    tmp_path: Any,
) -> None:
    """A child installer emitting non-UTF-8 bytes through run_installation_owned
    preserves its exit code and allows a subsequent queued request to run."""
    log_path = tmp_path / "installer.log"
    for idx, code in enumerate((1, 0)):
        result = ownership.run_installation_owned(
            _python_cmd(
                f"import sys; sys.stderr.buffer.write(b'step-{idx}:\\xa1\\xb0\\n'); sys.exit({code})"
            ),
            timeout=10.0,
            max_stdout_bytes=65536,
            max_stderr_bytes=65536,
        )
        assert result.returncode == code
        with log_path.open("ab") as fh:
            fh.write(((result.stdout or "") + (result.stderr or "")).encode("utf-8"))
    logged = log_path.read_text(encoding="utf-8")
    assert "step-0:\ufffd\ufffd\n" in logged
    assert "step-1:\ufffd\ufffd\n" in logged
    assert os.path.isfile(log_path)
