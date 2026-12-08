"""The public observation boundary cannot reach enrollment or update effects."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn

import pytest
from update_driver import QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY

from worktree_manager import __main__ as manager
from worktree_manager import automatic_updates_observation_cli as cli
from worktree_manager import automatic_updates_policy as policy


@pytest.fixture(autouse=True)
def forbid_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    from worktree_manager import automatic_updates_cli as enrollment
    from worktree_manager import automatic_updates_process as worker
    from worktree_manager import update_driver_cli as receiver

    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("read-only public command reached an effectful owner")

    monkeypatch.setattr(enrollment, "main", forbidden)
    monkeypatch.setattr(enrollment, "_result", forbidden)
    monkeypatch.setattr(policy, "configure", forbidden)
    monkeypatch.setattr(worker, "ensure_worker", forbidden)
    monkeypatch.setattr(receiver, "cmd_update_request", forbidden)


def test_capability_discovery_does_not_resolve_or_read_policy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("capability discovery consulted installation state")

    monkeypatch.setattr(cli, "default_root", forbidden)
    monkeypatch.setattr(cli, "load_policy", forbidden)
    assert manager.main(["automatic-updates", "capabilities", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == cli.SCHEMA and report["version"] == 1
    assert "automatic-trigger-receiver-v1" in report["capabilities"]
    assert QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY in report["capabilities"]
    assert set(report["automatic_triggers"]) == {"manager", "external", "legacy-agent-machines"}


def test_missing_policy_is_default_off_without_creating_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "absent"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    assert manager.main(["automatic-updates", "ownership", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["root"] == str(root)
    assert report["policy"] == asdict(policy.Policy())
    assert not root.exists()


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_ownership_preserves_selected_policy_without_locks_or_worker_queries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], owner: str,
) -> None:
    selected = {
        **asdict(policy.Policy()), "owner": owner, "provenance": "user",
        "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
        "user_disabled": owner == "disabled",
    }
    path = tmp_path / policy.POLICY_NAME
    path.write_text(json.dumps(selected), encoding="utf-8")
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert manager.main([
        "automatic-updates", "ownership", "--root", str(tmp_path), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["policy"] == selected
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("contents", [
    b"{", b'{"version":999}', b"\xff",
    b'{"owner":"manager","owner":"disabled"}',
])
def test_invalid_policy_is_not_reported_as_disabled_or_capable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: bytes,
) -> None:
    path = tmp_path / policy.POLICY_NAME
    path.write_bytes(contents)
    assert manager.main([
        "automatic-updates", "ownership", "--root", str(tmp_path), "--json",
    ]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "blocked" and report["reason"]
    assert "policy" not in report and "capabilities" not in report
    assert path.read_bytes() == contents
    assert list(tmp_path.iterdir()) == [path]


def test_unreadable_policy_remains_a_visible_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def unavailable(root: Path) -> NoReturn:
        raise PermissionError("fixture policy is unreadable")

    monkeypatch.setattr(cli, "load_policy", unavailable)
    assert manager.main([
        "automatic-updates", "ownership", "--root", str(tmp_path), "--json",
    ]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "blocked" and "unreadable" in report["reason"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("arguments", [
    [], ["status", "--apply"], ["enable", "--apply"], ["enroll"],
    ["disable", "--project", "example"], ["external"],
    ["ensure", "--apply"], ["run", "--standby", "invalid"],
    ["run", "--controller", "example"], ["ensure", "--standby", "a" * 32],
    ["ownership", "--apply"], ["ownership", "--roo", "/example"],
    ["ownership", "--controller", "example"], ["capabilities", "--root", "/example"],
    ["capabilities", "--jso"], ["ownership", "--interval-seconds", "300"],
])
def test_public_parser_rejects_mutation_and_unknown_syntax(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        manager.main(["automatic-updates", *arguments])
    assert exc.value.code == 2


def test_real_dispatcher_reports_selected_receiver_without_creating_installation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "absent"
    result = subprocess.run(
        [sys.executable, "-m", "worktree_manager",
         "automatic-updates", "ownership", "--root", str(root), "--json"],
        capture_output=True, text=True, timeout=15, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema"] == cli.SCHEMA and report["version"] == 1
    assert report["policy"]["owner"] == "disabled"
    assert "automatic-trigger-receiver-v1" in report["capabilities"]
    assert "unattended-receiver-v1" in report["capabilities"]
    assert QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY in report["capabilities"]
    assert report["root"] == str(root) and not root.exists()
