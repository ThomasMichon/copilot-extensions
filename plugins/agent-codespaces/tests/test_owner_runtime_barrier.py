"""A broken Connection Owner runtime barrier is visible, not a silent deadlock."""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

import pytest

from agent_codespaces import __main__ as cli
from agent_codespaces import connection_owner
from agent_codespaces import owner_identity as identity
from agent_codespaces.config import CodespacesConfig, ConnectionOwnerConfig
from agent_procutil import _daemon_instance_store as store

FOREIGN = "daemon instance path has a foreign owner"


@pytest.fixture(autouse=True)
def runtime_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Keep the barrier hermetic from the host's real owner runtime directory."""
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(connection_owner, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(identity, "_last_barrier", None)
    return runtime


def _empty_provider_reports(**_: object) -> SimpleNamespace:
    return SimpleNamespace(
        active_plugins=SimpleNamespace(active_configs=(), findings=()),
        config_d=SimpleNamespace(findings=()),
        active_configs=(),
    )


def _unconfigured_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_gh_auth_preflight", lambda: [])
    monkeypatch.setattr(cli, "scan_config_providers", _empty_provider_reports)
    monkeypatch.setattr(cli, "load_merged_config", lambda **_: CodespacesConfig())
    monkeypatch.setattr(cli, "load_adopted_repos", lambda: [])


def _foreign(path: Path, **_: bool) -> os.stat_result:
    raise OSError(FOREIGN)


def _corrupt_evidence(runtime_dir: Path) -> None:
    runtime_dir.mkdir(mode=0o700)
    evidence = runtime_dir / "connection-owner.predecessors.json"
    evidence.write_bytes(b"{")
    evidence.chmod(0o600)


def _readiness(capsys: pytest.CaptureFixture[str], code: int) -> dict[str, str]:
    assert cli._cmd_installer_readiness() == code
    result: dict[str, str] = json.loads(capsys.readouterr().out)
    return result


def test_missing_runtime_dir_is_not_a_barrier_and_is_not_created(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime_dir: Path,
) -> None:
    _unconfigured_cli(monkeypatch)

    assert identity.runtime_barrier_issue() is None
    assert _readiness(capsys, 0)["state"] == "configuration-empty"
    assert not os.path.lexists(runtime_dir)


def test_foreign_owned_runtime_dir_fails_readiness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime_dir: Path,
) -> None:
    runtime_dir.mkdir()
    monkeypatch.setattr(store, "_plain", _foreign)
    _unconfigured_cli(monkeypatch)

    result = _readiness(capsys, 1)
    assert result["state"] == "failed"
    assert str(runtime_dir) in result["detail"]
    assert FOREIGN in result["detail"]


def test_inaccessible_runtime_dir_probe_fails_readiness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime_dir: Path,
) -> None:
    lstat = os.lstat

    def denied(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, dir_fd: int | None = None,
    ) -> os.stat_result:
        if os.fspath(path) == str(runtime_dir):
            raise PermissionError(errno.EACCES, "Permission denied", str(runtime_dir))
        return lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", denied)
    _unconfigured_cli(monkeypatch)

    issue = identity.runtime_barrier_issue()
    assert issue is not None
    assert str(runtime_dir) in issue
    assert "Permission denied" in issue
    result = _readiness(capsys, 1)
    assert result["state"] == "failed"
    assert str(runtime_dir) in result["detail"]
    assert "Permission denied" in result["detail"]


def test_corrupt_legacy_exclusion_evidence_fails_readiness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime_dir: Path,
) -> None:
    _corrupt_evidence(runtime_dir)
    _unconfigured_cli(monkeypatch)

    result = _readiness(capsys, 1)
    assert result["state"] == "failed"
    assert str(runtime_dir) in result["detail"]
    assert "Expecting property name" in result["detail"]


def test_disabled_connection_owner_ignores_broken_runtime_barrier(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime_dir: Path,
) -> None:
    _corrupt_evidence(runtime_dir)
    _unconfigured_cli(monkeypatch)
    monkeypatch.setattr(
        cli,
        "load_merged_config",
        lambda **_: CodespacesConfig(connection_owner=ConnectionOwnerConfig(enabled=False)),
    )

    assert identity.runtime_barrier_issue() is not None
    assert _readiness(capsys, 0)["state"] == "configuration-empty"


def test_foreign_owned_runtime_barrier_stays_fail_closed_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, runtime_dir: Path,
) -> None:
    runtime_dir.mkdir(mode=0o700)
    plain, foreign = store._plain, [True]

    def checked(path: Path, **kwargs: bool) -> os.stat_result:
        if foreign[0]:
            raise OSError(FOREIGN)
        return plain(path, **kwargs)

    def warnings() -> list[str]:
        return [
            record.getMessage() for record in caplog.records
            if record.name == "agent-codespaces" and record.levelno == logging.WARNING
        ]

    monkeypatch.setattr(store, "_plain", checked)
    caplog.set_level(logging.WARNING, logger="agent-codespaces")
    assert identity.legacy_work_blocked()
    assert identity.legacy_work_blocked()
    assert len(warnings()) == 1
    assert str(runtime_dir) in warnings()[0]
    assert FOREIGN in warnings()[0]
    foreign[0] = False
    assert not identity.legacy_work_blocked()
    foreign[0] = True
    assert identity.legacy_work_blocked()
    assert len(warnings()) == 2


def test_failed_prune_with_random_temp_names_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, runtime_dir: Path,
) -> None:
    runtime_dir.mkdir(mode=0o700)
    identity._write_exclusions([identity.LegacyExclusion(999999, None)])
    calls = [0]

    def denied(*_: object, **__: object) -> tuple[int, str]:
        calls[0] += 1
        name = runtime_dir / f"connection-owner.predecessors.json.tmp{calls[0]}"
        raise PermissionError(errno.EACCES, "Permission denied", str(name))

    monkeypatch.setattr(identity, "predecessor_still_running", lambda _: False)
    monkeypatch.setattr(tempfile, "mkstemp", denied)
    caplog.set_level(logging.WARNING, logger="agent-codespaces")
    assert identity.legacy_work_blocked()
    assert identity.legacy_work_blocked()
    assert calls[0] == 2
    warnings = [
        record.getMessage() for record in caplog.records
        if record.name == "agent-codespaces" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert str(runtime_dir) in warnings[0]
    assert "Permission denied" in warnings[0]
    assert "tmp1" in warnings[0]
