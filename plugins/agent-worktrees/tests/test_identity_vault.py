"""One owner key, cache-only retrieval, and fail-closed source selection."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

from agent_worktrees import identity_marker, identity_vault


def test_common_vault_key_decodes_multiple_machine_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    key = b"s" * 32
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable, "vault-adapter"]))
    calls: list[list[str]] = []

    def cached(argv: list[str]) -> bytes:
        calls.append(argv)
        return base64.b64encode(key) + b"\n"

    monkeypatch.setattr(identity_vault, "_read_key_output", cached)
    tokens = [
        identity_marker.identity_marker_field(worktree_id=f"tree-{machine}", machine=machine)
        for machine in ("source-a", "source-b")
    ]
    machines = []
    for token in tokens:
        assert token is not None
        machines.append(identity_marker.decrypt_identity_payload(token)["machine"])
    assert machines == ["source-a", "source-b"]
    assert all(call[-4:] == [
        "get", "Identity/PR-attribution", "password", "--cache-only",
    ] for call in calls)
    assert all("--prompt" not in call for call in calls)


@pytest.mark.parametrize("encoded", ["invalid", "[]", '["relative-vault"]', "{}", '[""]'])
def test_invalid_vault_command_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, encoded: str, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(identity_vault.ARGV_ENV, encoded)
    assert identity_marker.load_identity_key() is None
    assert "shared vault key unavailable" in caplog.text


def test_explicit_file_override_preserves_shared_key_compatibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    path = tmp_path / "shared.key"
    path.write_bytes(base64.b64encode(b"s" * 32))
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(path))
    monkeypatch.setenv(identity_vault.ARGV_ENV, "invalid")
    assert identity_marker.load_identity_key() == b"s" * 32
    with pytest.raises(identity_marker.IdentityMarkerError, match="shared owner key"):
        identity_marker.generate_identity_key(tmp_path / "different.key")
    assert not (tmp_path / "different.key").exists()


def test_empty_file_override_still_uses_common_vault_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, "")
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable]))
    monkeypatch.setattr(identity_vault, "_read_key_output", lambda argv: base64.b64encode(b"s"*32))
    assert identity_marker.load_identity_key() == b"s" * 32


def test_decode_reports_configured_vault_cache_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable]))
    monkeypatch.setattr(identity_vault, "_read_key_output", lambda argv: b"")
    with pytest.raises(
        identity_marker.IdentityMarkerError,
        match="cache-populate --entry .*AGENT_WORKTREES_IDENTITY_VAULT_ENTRY",
    ):
        identity_marker.decrypt_identity_payload("unused")


def test_real_cache_adapter_output_boundary(caplog: pytest.LogCaptureFixture) -> None:
    value = base64.b64encode(b"s" * 32)
    assert identity_vault._read_key_output([
        sys.executable, "-c", f"import sys;sys.stdout.buffer.write({value!r})",
    ]) == value
    assert "cleanup failed" not in caplog.text
    with pytest.raises(ValueError):
        identity_vault._read_key_output([
            sys.executable, "-c", "print('x'*1000)",
        ])


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_posix_cleanup_warns_only_on_actual_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: type[OSError],
) -> None:
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import Mock

    value = base64.b64encode(b"s" * 32)
    process = Mock(pid=123, stdout=BytesIO(value))
    process.wait.return_value = 0
    process.poll.return_value = 0
    fake_os = SimpleNamespace(name="posix", waitid=True, P_PID=1, WEXITED=2, WNOHANG=4, WNOWAIT=8)
    fake_signal = SimpleNamespace(SIGKILL=9)
    monkeypatch.setattr(identity_vault, "os", fake_os)
    monkeypatch.setattr(identity_vault, "signal", fake_signal)
    monkeypatch.setattr(identity_vault, "_wait_without_reaping", lambda pid: 0)
    monkeypatch.setattr(
        identity_vault, "spawn_sync_in_kill_on_close_job",
        lambda *args, **kwargs: (process, None),
    )
    def signal_group(*args: object) -> None:
        process.wait.assert_not_called()
        process.poll.assert_not_called()
        raise error()

    killpg = Mock(side_effect=signal_group)
    monkeypatch.setattr(fake_os, "killpg", killpg, raising=False)
    assert identity_vault._read_key_output(["fixture-vault"]) == value
    killpg.assert_called_once_with(process.pid, fake_signal.SIGKILL)
    assert ("cleanup failed" in caplog.text) == (error is PermissionError)
    assert process.kill.called == (error is PermissionError)


def test_reaped_posix_reader_identity_refuses_group_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import Mock

    process = Mock(pid=123, stdout=BytesIO(b"fixture"))
    process.wait.return_value = 0
    killpg = Mock()
    monkeypatch.setattr(
        identity_vault, "os",
        SimpleNamespace(name="posix", killpg=killpg, waitid=True, P_PID=1,
                        WEXITED=2, WNOHANG=4, WNOWAIT=8),
    )
    monkeypatch.setattr(
        identity_vault, "spawn_sync_in_kill_on_close_job",
        lambda *args, **kwargs: (process, None),
    )
    monkeypatch.setattr(identity_vault, "_wait_without_reaping", Mock(side_effect=ChildProcessError))
    with pytest.raises(ValueError, match="identity no longer owned"):
        identity_vault._read_key_output(["fixture"])
    killpg.assert_not_called()
    process.kill.assert_not_called()


def test_posix_exit_observation_reserves_leader_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    waitid = Mock(return_value=SimpleNamespace(si_status=0))
    monkeypatch.setattr(
        identity_vault, "os",
        SimpleNamespace(P_PID=1, WEXITED=2, WNOHANG=4, WNOWAIT=8, waitid=waitid),
    )
    assert identity_vault._wait_without_reaping(123) == 0
    waitid.assert_called_once_with(1, 123, 2 | 4 | 8)


def test_missing_posix_observer_fails_closed_before_spawn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import os
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable]))
    monkeypatch.setattr(
        identity_vault, "os", SimpleNamespace(name="posix", environ=os.environ, path=os.path),
    )
    spawn = Mock()
    monkeypatch.setattr(identity_vault, "spawn_sync_in_kill_on_close_job", spawn)
    with pytest.raises(RuntimeError, match="non-reaping POSIX exit observer"):
        identity_vault._read_key_output(["fixture"])
    assert identity_vault.load_cached_vault_key() is None
    assert "shared vault key unavailable" in caplog.text
    spawn.assert_not_called()


def test_timeout_reaps_adapter_and_stdout_holding_descendant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees.locks import pid_alive

    pid_file = tmp_path / "descendant.pid"
    script = (
        "import subprocess,sys,time,pathlib;"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid));"
        "time.sleep(60)"
    )
    monkeypatch.setattr(identity_vault, "_READ_TIMEOUT", 5)
    started = time.monotonic()
    with pytest.raises(ValueError, match="timed out"):
        identity_vault._read_key_output([sys.executable, "-c", script])
    assert time.monotonic() - started < 15
    assert pid_file.exists()
    child_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 3
    while pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not pid_alive(child_pid)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job breakaway contract")
def test_cache_adapter_cannot_launch_breakaway_descendant(tmp_path: Path) -> None:
    import subprocess

    from agent_worktrees.locks import pid_alive

    result_file = tmp_path / "breakaway-result"
    script = (
        "import subprocess,sys,pathlib\n"
        "try:\n"
        " child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
        "creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB)\n"
        " result=str(child.pid)\n"
        "except PermissionError:\n"
        " result='denied'\n"
        f"pathlib.Path({str(result_file)!r}).write_text(result)\n"
        "print('fixture-output')\n"
    )
    try:
        identity_vault._read_key_output([sys.executable, "-c", script])
    except ValueError:
        pass
    result = result_file.read_text()
    if result != "denied":
        pid = int(result)
        deadline = time.monotonic() + 3
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        alive = pid_alive(pid)
        if alive:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=True)
        assert not alive, "breakaway descendant survived reader cleanup"


def test_failed_cache_does_not_publish_secret_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(identity_vault.ARGV_ENV, json.dumps([sys.executable]))

    def failed(argv: list[str]) -> bytes:
        raise ValueError("secret-value-from-backend")

    monkeypatch.setattr(identity_vault, "_read_key_output", failed)
    assert identity_marker.load_identity_key() is None
    assert "secret-value-from-backend" not in caplog.text
