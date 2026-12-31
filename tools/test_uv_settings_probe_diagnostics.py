"""Regression tests for UV seasoning configuration probe hardening and diagnostics."""
from __future__ import annotations

import errno
import importlib.util
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
CANONICAL = REPO / "libs" / "installer-engine"
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _settings_projection() -> str:
    return (
        "PipInstallSettings {\n"
        "  settings: PipSettings {\n"
        "    index_options: IndexLocations {\n"
        "      indexes: [],\n"
        "      flat_index: [],\n"
        "    },\n"
        "    exclude_newer: ExcludeNewer {\n"
        "      global: None,\n"
        "      package: ExcludeNewerPackage({}),\n"
        "    },\n"
        "  },\n"
        "}\n"
    )


def test_probe_closes_stdin_and_uses_utf8_decoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    policy = _load_module("_probe_policy_stdin", CANONICAL / "installer_dependency_policy.py")
    calls: list[dict[str, Any]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs)
        return subprocess.CompletedProcess(command, 0, _settings_projection(), "")

    monkeypatch.setattr(policy.subprocess, "run", fake_run)
    policy.prepare_uv_install("uv", ["demo>=1"], env={"UV_NO_CACHE": "0"}, cwd=tmp_path, now=NOW)
    assert len(calls) == 1
    assert calls[0]["stdin"] is subprocess.DEVNULL
    assert calls[0]["encoding"] == "utf-8"
    assert calls[0]["errors"] == "replace"
    assert calls[0]["timeout"] == 30


def test_require_system_config_provider_closes_stdin_and_uses_utf8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    config = _load_module("_probe_config_sys", CANONICAL / "installer_dependency_config.py")
    calls: list[dict[str, Any]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs)
        return subprocess.CompletedProcess(command, 0, "uv 0.13.13\n", "")

    monkeypatch.setattr(config.subprocess, "run", fake_run)
    monkeypatch.setattr(config, "select_uv_executable", lambda uv, *, error_type: uv)
    monkeypatch.setattr(config._arguments, "uv_launch_path", lambda uv, *a, **kw: str(tmp_path / "uv.exe"))

    selected = config.require_system_config_provider(
        "uv", {"UV_NO_SYSTEM_CONFIG": "1"}, cwd=tmp_path, error_type=RuntimeError,
    )
    assert selected
    assert len(calls) == 1
    assert calls[0]["stdin"] is subprocess.DEVNULL
    assert calls[0]["encoding"] == "utf-8"
    assert calls[0]["errors"] == "replace"


def test_probe_timeout_reports_diagnostics_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    policy = _load_module("_probe_policy_timeout", CANONICAL / "installer_dependency_policy.py")
    secret_env_value = "super-secret-feed-token-xyz"
    secret_stderr = "https://user:topsecret@private.example/simple"
    ticks = iter([100.0, 130.05])

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            command,
            kwargs["timeout"],
            output=b"partial-secret-out",
            stderr=secret_stderr.encode("utf-8"),
        )

    monkeypatch.setattr(policy.subprocess, "run", fake_run)
    monkeypatch.setattr(policy._configuration.clock, "monotonic", lambda: next(ticks))

    env = {
        "UV_NO_CACHE": "0",
        "UV_CACHE_DIR": secret_env_value,
        "UV_INDEX_INTERNALFEED_PASSWORD": secret_env_value,
        "HTTPS_PROXY": f"https://u:{secret_env_value}@proxy.example",
        "UNRELATED_SECRET_VAR": secret_env_value,
    }
    with pytest.raises(policy.DependencyPolicyError) as exc_info:
        policy.prepare_uv_install("uv", ["demo>=1"], env=env, cwd=tmp_path, now=NOW)

    message = str(exc_info.value)
    assert message.startswith("UV seasoning configuration probe failed: timed out (")
    assert "operation=install" in message
    assert "elapsed=30.05s" in message
    assert "timeout=30.00s" in message
    assert f"stdout_bytes={len(b'partial-secret-out')}" in message
    assert f"stderr_bytes={len(secret_stderr.encode('utf-8'))}" in message
    assert "cwd_relocated=false" in message
    assert "HTTPS_PROXY" in message
    assert "UV_CACHE_DIR" in message
    assert "UV_NO_CACHE" in message
    assert "UV_INDEX_*_PASSWORD" in message
    assert "INTERNALFEED" not in message
    assert "UNRELATED_SECRET_VAR" not in message
    assert secret_env_value not in message
    assert secret_stderr not in message
    assert "partial-secret-out" not in message


def test_probe_os_error_reports_error_metadata_without_leaking_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    policy = _load_module("_probe_policy_oserror", CANONICAL / "installer_dependency_policy.py")
    secret_path = "private-token-in-os-message"
    ticks = iter([50.0, 50.02])

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(errno.ENOENT, secret_path)

    monkeypatch.setattr(policy.subprocess, "run", fake_run)
    monkeypatch.setattr(policy._configuration.clock, "monotonic", lambda: next(ticks))

    with pytest.raises(policy.DependencyPolicyError) as exc_info:
        policy.prepare_uv_install("uv", ["demo>=1"], env={}, cwd=tmp_path, now=NOW)

    message = str(exc_info.value)
    assert message.startswith("UV seasoning configuration probe failed: OSError (")
    assert "error_type=FileNotFoundError" in message
    assert f"errno={errno.ENOENT}" in message
    assert "elapsed=0.02s" in message
    assert "timeout=30.00s" in message
    assert "env_keys=none" in message
    assert secret_path not in message


def test_probe_nonzero_exit_reports_returncode_and_sizes_without_leaking_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    policy = _load_module("_probe_policy_rc", CANONICAL / "installer_dependency_policy.py")
    ticks = iter([10.0, 10.15])

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 2, "secret-stdout", "secret-stderr")

    monkeypatch.setattr(policy.subprocess, "run", fake_run)
    monkeypatch.setattr(policy._configuration.clock, "monotonic", lambda: next(ticks))
    (tmp_path / "probe.toml").write_text("", encoding="utf-8")

    with pytest.raises(policy.DependencyPolicyError) as exc_info:
        policy.prepare_uv_install("uv", ["demo>=1"], env={"UV_CONFIG_FILE": "probe.toml"}, cwd=tmp_path, now=NOW)

    message = str(exc_info.value)
    assert message.startswith("UV seasoning configuration probe failed (")
    assert "returncode=2" in message
    assert "elapsed=0.15s" in message
    assert "timeout=30.00s" in message
    assert "stdout_bytes=13" in message
    assert "stderr_bytes=13" in message
    assert "UV_CONFIG_FILE" in message
    assert "secret-stdout" not in message
    assert "secret-stderr" not in message


def test_diagnostic_environment_keys_masks_private_index_names_and_caps_count() -> None:
    arguments = _load_module("_probe_args", CANONICAL / "installer_dependency_arguments.py")
    env = {
        "UV_INDEX_URL": "https://example.invalid/simple",
        "UV_INDEX_STRATEGY": "first-index",
        "UV_INDEX_PRIVATECORP_USERNAME": "u",
        "UV_INDEX_PRIVATECORP_PASSWORD": "p",
        "UV_INDEX_PRIVATECORP_TOKEN": "t",
        "UV_INDEX_PRIVATECORP_CUSTOM": "c",
        **{f"UV_FLAG_{i:02d}": "1" for i in range(30)},
    }
    keys = arguments.diagnostic_environment_keys(env)
    assert len(keys) == 25
    assert keys[-1] == "+12more"
    assert all("PRIVATECORP" not in key for key in keys)

    small_keys = arguments.diagnostic_environment_keys({
        "UV_INDEX_URL": "a",
        "UV_INDEX_STRATEGY": "b",
        "UV_INDEX_SECRETFEED_USERNAME": "c",
        "UV_INDEX_SECRETFEED_PASSWORD": "d",
        "UV_INDEX_SECRETFEED_TOKEN": "e",
        "UV_INDEX_SECRETFEED_EXTRA": "f",
    })
    assert small_keys == (
        "UV_INDEX_*",
        "UV_INDEX_*_PASSWORD",
        "UV_INDEX_*_TOKEN",
        "UV_INDEX_*_USERNAME",
        "UV_INDEX_STRATEGY",
        "UV_INDEX_URL",
    )


def test_synchronized_runtime_copies_match_canonical_probe_modules() -> None:
    for name in ("installer_dependency_arguments.py", "installer_dependency_config.py"):
        canonical_bytes = (CANONICAL / name).read_bytes()
        copies = [
            path for path in sorted(REPO.rglob(name))
            if path != CANONICAL / name and "_runtime_admission" not in path.parts
        ]
        assert len(copies) >= 14
        for copy_path in copies:
            assert copy_path.read_bytes() == canonical_bytes, f"drift in {copy_path.relative_to(REPO)}"
