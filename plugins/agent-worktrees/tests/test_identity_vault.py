"""One owner key, cache-only retrieval, and fail-closed source selection."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import identity_marker, identity_vault, identity_vault_settings


def _save_file_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    argv: list[str] | None = None,
    entry: str = identity_vault.DEFAULT_ENTRY,
) -> dict[str, object]:
    install = tmp_path / ".agent-worktrees"
    install.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    doc: dict[str, object] = {
        "version": 1,
        "argv": argv or [sys.executable, "vault-adapter"],
        "entry": entry,
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str((tmp_path / "protected-cache").resolve()),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": str((tmp_path / "owner.kdbx").resolve()),
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    }
    identity_vault_settings.save_settings(doc)
    return doc


def test_common_vault_key_decodes_multiple_machine_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    key = b"s" * 32
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    _save_file_vault(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def cached(argv: list[str], **_kwargs: object) -> bytes:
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


@pytest.mark.parametrize("raw_doc", ["invalid", "{}", '{"version":1,"argv":["relative-vault"]}'])
def test_invalid_vault_file_config_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    raw_doc: str,
) -> None:
    install = tmp_path / ".agent-worktrees"
    install.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    identity_vault_settings.settings_path().write_text(raw_doc, encoding="utf-8")
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(
        identity_marker, "default_identity_key_path",
        lambda: pytest.fail("must not fall back to another identity"),
    )
    assert identity_marker.load_identity_key() is None
    assert "shared vault key unavailable" in caplog.text


def test_explicit_file_override_preserves_shared_key_compatibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _save_file_vault(tmp_path, monkeypatch)
    path = tmp_path / "shared.key"
    path.write_bytes(base64.b64encode(b"s" * 32))
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(path))
    assert identity_marker.load_identity_key() == b"s" * 32
    with pytest.raises(identity_marker.IdentityMarkerError, match="shared owner key"):
        identity_marker.generate_identity_key(tmp_path / "different.key")
    assert not (tmp_path / "different.key").exists()


def test_empty_file_override_still_uses_common_vault_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, "")
    _save_file_vault(tmp_path, monkeypatch, argv=[sys.executable])
    monkeypatch.setattr(
        identity_vault, "_read_key_output",
        lambda argv, **_kwargs: base64.b64encode(b"s" * 32),
    )
    assert identity_marker.load_identity_key() == b"s" * 32


def test_decode_reports_configured_vault_cache_miss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    _save_file_vault(tmp_path, monkeypatch, argv=[sys.executable])
    monkeypatch.setattr(identity_vault, "_read_key_output", lambda argv, **_kwargs: b"")
    with pytest.raises(
        identity_marker.IdentityMarkerError,
        match="identity-vault setup to refresh its selected protected cache",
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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    import os
    from types import SimpleNamespace
    from unittest.mock import Mock

    _save_file_vault(tmp_path, monkeypatch, argv=[sys.executable])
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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    _save_file_vault(tmp_path, monkeypatch, argv=[sys.executable])

    def failed(argv: list[str], **_kwargs: object) -> bytes:
        raise ValueError("secret-value-from-backend")

    monkeypatch.setattr(identity_vault, "_read_key_output", failed)
    assert identity_marker.load_identity_key() is None
    assert "secret-value-from-backend" not in caplog.text


def _make_fake_vault_home(tmp_path: Path, *, layout: str) -> tuple[Path, Path]:
    """Create a validated fake AGENT_VAULT_HOME with a real interpreter path."""
    vault_home = tmp_path / f"vault-home-{layout}"
    vault_home.mkdir(parents=True)
    bin_sub = "Scripts" if sys.platform == "win32" else "bin"
    exe_name = "python.exe" if sys.platform == "win32" else "python"
    if layout == "application":
        slot = "1.0.0"
        (vault_home / "current-version").write_text(f"{slot}\n", encoding="utf-8")
        slot_dir = vault_home / "versions" / slot
        py_dir = slot_dir / ".venv" / bin_sub
        py_dir.mkdir(parents=True)
        (slot_dir / ".install-complete.json").write_text(
            json.dumps({"version": slot, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
    elif layout == "legacy-versioned":
        slot = "0.9.0"
        (vault_home / "current-version").write_text(f"{slot}\n", encoding="utf-8")
        slot_dir = vault_home / "versions" / slot
        py_dir = slot_dir / bin_sub
        py_dir.mkdir(parents=True)
        (slot_dir / ".install-complete.json").write_text(
            json.dumps({"version": slot, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
    else:
        py_dir = vault_home / ".venv" / bin_sub
        py_dir.mkdir(parents=True)
    py_path = py_dir / exe_name
    py_path.write_bytes(b"fake-python")
    if sys.platform != "win32":
        py_path.chmod(0o755)
    return vault_home, py_path


@pytest.mark.parametrize("layout", ["application", "legacy-versioned", "legacy-venv"])
@pytest.mark.parametrize("wrapper_name", ["agent-vault.cmd", "agent-vault"])
def test_direct_vault_executable_resolved_from_pinned_home(
    tmp_path: Path, layout: str, wrapper_name: str,
) -> None:
    vault_home, expected_py = _make_fake_vault_home(tmp_path, layout=layout)
    wrapper = str((tmp_path / "payload" / "bin" / wrapper_name).resolve())
    kpdb = str((tmp_path / "owner.kdbx").resolve())
    expected_cache = identity_vault._expected_identity_cache_dir(kpdb, vault_home, "")
    settings = {
        "version": 1,
        "argv": [wrapper],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_HOME": str(vault_home),
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(expected_cache),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": kpdb,
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    }
    resolved, is_direct = identity_vault.resolve_cache_lookup_argv([wrapper], settings)
    assert is_direct is True
    assert resolved == [str(expected_py), "-I", "-X", "utf8", "-B", "-m", "agent_vault"]


def test_direct_vault_resolution_rejects_incomplete_slot_without_fallback_to_path(
    tmp_path: Path,
) -> None:
    vault_home, _ = _make_fake_vault_home(tmp_path, layout="application")
    (vault_home / "versions" / "1.0.0" / ".install-complete.json").unlink()
    wrapper = str((tmp_path / "payload" / "bin" / "agent-vault.cmd").resolve())
    kpdb = str((tmp_path / "owner.kdbx").resolve())
    expected_cache = identity_vault._expected_identity_cache_dir(kpdb, vault_home, "")
    settings = {
        "version": 1,
        "argv": [wrapper],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_HOME": str(vault_home),
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(expected_cache),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": kpdb,
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    }
    resolved, is_direct = identity_vault.resolve_cache_lookup_argv([wrapper], settings)
    assert is_direct is False
    assert resolved == [wrapper]


def test_direct_vault_lookup_rejects_mismatched_cache_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin pointing to another owner's cache directory must fail closed with context_invalid."""
    vault_home, _ = _make_fake_vault_home(tmp_path, layout="application")
    wrapper = str((tmp_path / "payload" / "bin" / "agent-vault.cmd").resolve())
    owner_kpdb = str((tmp_path / "owner-a.kdbx").resolve())
    foreign_kpdb = str((tmp_path / "owner-b.kdbx").resolve())
    foreign_cache = identity_vault._expected_identity_cache_dir(foreign_kpdb, vault_home, "")
    foreign_cache.mkdir(parents=True)
    source = {
        "version": 1,
        "argv": [wrapper],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_HOME": str(vault_home),
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(foreign_cache),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": owner_kpdb,
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    }
    monkeypatch.setattr(
        identity_vault, "_read_command_result",
        lambda *a, **k: pytest.fail("mismatched cache scope must fail closed before spawn"),
    )
    result = identity_vault.load_cached_vault_keys_result(source)
    assert result.keys == ()
    assert result.reason == "context_invalid"
    assert result.message is not None and "invalid" in result.message.lower()


@pytest.mark.parametrize(
    ("stderr_msg", "expected_reason", "expected_fragment"),
    [
        (
            "Error: cache_missing; selected entry is not available in the protected cache\n",
            "cache_empty",
            "identity cache is empty",
        ),
        (
            "Error: Identity/PR-attribution [password] not in cache\n",
            "cache_empty",
            "identity cache is empty",
        ),
        (
            "Error: cache_decryption_unavailable; selected protected cache is unreadable\n",
            "cache_locked",
            "identity cache is locked or unreadable",
        ),
        (
            "Error: cache_read_failed; selected protected cache could not be read\n",
            "cache_locked",
            "identity cache is locked or unreadable",
        ),
        (
            "Error: cache_unavailable; selected entry is not available in the protected cache\n",
            "cache_unavailable",
            "protected cache is unavailable",
        ),
    ],
)
def test_cache_failure_returns_prompt_secret_free_diagnostic_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr_msg: str,
    expected_reason: str,
    expected_fragment: str,
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import identity_vault_settings as vs

    install = tmp_path / ".agent-worktrees"
    install.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.delenv(identity_vault.ARGV_ENV, raising=False)
    monkeypatch.delenv(identity_vault.ENTRY_ENV, raising=False)
    monkeypatch.setattr(
        identity_marker, "default_identity_key_path",
        lambda: pytest.fail("must not fall back to another identity source"),
    )

    secret_canary = "TOP-SECRET-KEY-MATERIAL-DO-NOT-LOG"
    adapter = tmp_path / "vault-fail.py"
    adapter.write_text(
        "import sys\n"
        f"assert '--cache-only' in sys.argv and '--prompt' not in sys.argv\n"
        f"sys.stderr.write({(stderr_msg + secret_canary)!r})\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    vs.save_settings({
        "version": 1,
        "argv": [sys.executable, str(adapter)],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(tmp_path / "cache"),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": str(tmp_path / "owner.kdbx"),
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    })
    vs.save_policy(require_encrypted=True)

    result = identity_vault.load_cached_vault_keys_result()
    assert result.keys == ()
    assert result.reason == expected_reason
    assert result.message is not None and expected_fragment in result.message
    assert secret_canary not in result.message

    with pytest.raises(identity_marker.IdentityMarkerError) as exc_info:
        identity_marker.encrypt_identity_payload(
            {"v": 1, "worktree_id": "wt-1", "ts": "2026-01-01T00:00:00Z"}
        )
    assert expected_fragment in str(exc_info.value)
    assert secret_canary not in str(exc_info.value)


def test_scoped_identity_key_cache_performs_single_vault_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import identity_vault_settings as vs

    install = tmp_path / ".agent-worktrees"
    install.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: install)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.delenv(identity_vault.ARGV_ENV, raising=False)
    vs.save_settings({
        "version": 1,
        "argv": [sys.executable, str(tmp_path / "vault.py")],
        "entry": "Identity/PR-attribution",
        "env": {
            "COPILOT_EXTENSIONS_CONTEXT": "",
            "AGENT_VAULT_CACHE": "1",
            "AGENT_VAULT_CACHE_DIR": str(tmp_path / "cache"),
            "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
                "version": 1,
                "kpdb": str(tmp_path / "owner.kdbx"),
                "group": "",
                "vault_name": "",
                "port": 19999,
            }),
        },
    })
    calls = 0

    def read_once(
        argv: list[str], *, env: dict[str, str] | None = None, timeout: float | None = None,
    ) -> bytes:
        nonlocal calls
        calls += 1
        return base64.b64encode(b"k" * 32)

    monkeypatch.setattr(identity_vault, "_read_key_output", read_once)
    with identity_marker.scoped_identity_key_cache():
        assert identity_marker.load_identity_key() == b"k" * 32
        assert identity_marker.load_identity_key() == b"k" * 32
        payload = identity_marker.build_identity_payload(worktree_id="wt-1", machine="m")
        assert identity_marker.encrypt_identity_payload(payload) is not None
    assert calls == 1

