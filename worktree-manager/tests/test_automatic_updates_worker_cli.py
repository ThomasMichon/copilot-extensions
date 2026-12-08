"""Public startup admission precedes policy locks, process custody and listeners."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NoReturn

import pytest

from worktree_manager import __main__ as manager
from worktree_manager import automatic_updates_cli as enrollment
from worktree_manager import automatic_updates_observation_cli as observation
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_runtime as runtime
from worktree_manager import automatic_updates_worker_cli as cli


def forbidden(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("public worker admission reached an effectful owner")


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_capability_is_from_the_executing_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(observation, "sys", SimpleNamespace(platform=platform))
    names = observation.capabilities()["capabilities"]
    assert isinstance(names, list)
    assert (observation.WORKER_CAPABILITY in names) == (
        platform == "win32"
    )


@pytest.mark.parametrize("action", ["ensure", "run"])
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_unsupported_platform_refuses_before_binding_policy_or_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str, platform: str,
) -> None:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", forbidden)
    monkeypatch.setattr(cli, "load_policy", forbidden)
    root = tmp_path / "absent"
    assert manager.main(["automatic-updates", action, "--root", str(root), "--json"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["version"] == 1
    assert reply["state"] == "blocked" and "Windows" in reply["reason"]
    assert not root.exists()


@pytest.mark.parametrize("action", ["ensure", "run"])
def test_windows_root_binding_is_checked_before_policy_and_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "_os_account_home", lambda: tmp_path / "account")
    monkeypatch.setattr(cli, "load_policy", forbidden)
    monkeypatch.setattr(cli, "CutoverLock", forbidden)
    monkeypatch.setattr(runtime, "run_worker", forbidden)
    root = tmp_path / "alternate"
    assert manager.main(["automatic-updates", action, "--root", str(root), "--json"]) == 1
    assert "standard user-local" in json.loads(capsys.readouterr().out)["reason"]
    assert not root.exists()


@pytest.mark.parametrize("action", ["ensure", "run"])
@pytest.mark.parametrize("owner", ["missing", "disabled", "external"])
def test_inactive_policy_cannot_create_worker_state_or_enter_daemon_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str, owner: Literal["missing", "disabled", "external"],
) -> None:
    root = tmp_path / "manager"
    if owner != "missing":
        policy.configure(
            root, owner=owner, provenance="user",
            external_controller="example" if owner == "external" else None,
        )
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", lambda root: None)
    monkeypatch.setattr(enrollment, "_result", forbidden)
    monkeypatch.setattr(cli, "CutoverLock", forbidden)
    monkeypatch.setattr(runtime, "run_worker", forbidden)
    assert manager.main(["automatic-updates", action, "--root", str(root), "--json"]) == 0
    reply = json.loads(capsys.readouterr().out)
    expected = "disabled" if owner == "missing" else owner
    assert reply["worker"] == {"state": expected, "running": False}
    assert reply["policy"]["owner"] == expected
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


@pytest.mark.parametrize("action", ["ensure", "run"])
def test_invalid_policy_blocks_before_worker_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    (tmp_path / policy.POLICY_NAME).write_text("{", encoding="utf-8")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", lambda root: None)
    monkeypatch.setattr(cli, "CutoverLock", forbidden)
    monkeypatch.setattr(runtime, "run_worker", forbidden)
    assert manager.main(["automatic-updates", action, "--root", str(tmp_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "blocked"
    assert not policy.state_dir(tmp_path).exists()


@pytest.mark.parametrize("running", [True, False])
def test_active_ensure_uses_existing_custodian_and_versioned_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    running: bool,
) -> None:
    from worktree_manager import automatic_updates_process as process

    policy.configure(tmp_path, owner="manager", provenance="user", project="example")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", lambda root: None)
    calls = []

    def ensure(root: Path) -> dict[str, object]:
        assert (policy.state_dir(root) / "enrollment").exists()
        calls.append(root)
        return {"running": running, "activation": "running" if running else "blocked"}

    monkeypatch.setattr(process, "ensure_worker", ensure)
    assert manager.main(["automatic-updates", "ensure", "--root", str(tmp_path), "--json"]) == (
        0 if running else 1
    )
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["version"] == 1
    assert reply["worker"]["running"] is running
    assert calls == [tmp_path]


def test_active_run_preserves_standby_and_actual_worker_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy.configure(tmp_path, owner="manager", provenance="user", project="example")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", lambda root: None)
    calls = []

    def run(root: Path, *, standby: str | None = None) -> int:
        calls.append((root, standby))
        return 7

    monkeypatch.setattr(runtime, "run_worker", run)
    nonce = "ab" * 16
    assert manager.main([
        "automatic-updates", "run", "--root", str(tmp_path), "--standby", nonce,
    ]) == 7
    assert calls == [(tmp_path, nonce)]


@pytest.mark.parametrize("action", ["ensure", "run"])
def test_unsettled_cleanup_is_not_converted_to_a_retryable_json_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    policy.configure(tmp_path, owner="manager", provenance="user", project="example")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", lambda root: None)
    pending = OwnedCleanupError(None)

    def unsettled(*args: object, **kwargs: object) -> NoReturn:
        raise pending

    monkeypatch.setattr(enrollment, "_result", unsettled)
    monkeypatch.setattr(runtime, "run_worker", unsettled)
    with pytest.raises(OwnedCleanupError) as raised:
        manager.main(["automatic-updates", action, "--root", str(tmp_path), "--json"])
    assert raised.value is pending


def test_real_dispatcher_refuses_unqualified_startup_without_creating_root(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    result = subprocess.run(
        [sys.executable, "-m", "worktree_manager", "automatic-updates",
         "ensure", "--root", str(root), "--json"],
        capture_output=True, text=True, timeout=15, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["schema"] == cli.SCHEMA
    assert not root.exists()
