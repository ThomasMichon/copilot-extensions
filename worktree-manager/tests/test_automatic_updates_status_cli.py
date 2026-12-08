"""Public Windows status composes observations without enrollment or startup."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest

from worktree_manager import __main__ as manager
from worktree_manager import automatic_updates_autostart as autostart
from worktree_manager import automatic_updates_cli as enrollment
from worktree_manager import automatic_updates_observation_cli as observation
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_process as process
from worktree_manager import automatic_updates_startup as startup
from worktree_manager import automatic_updates_worker_cli as cli


def forbidden(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("status reached an effectful or unqualified owner")


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(enrollment, "_os_account_home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(autostart, "_platform", lambda: "windows")
    monkeypatch.setattr(autostart, "_registry_read", lambda name: None)
    monkeypatch.setattr(cli, "CutoverLock", forbidden)
    monkeypatch.setattr(enrollment, "CutoverLock", forbidden)
    monkeypatch.setattr(policy, "configure", forbidden)
    monkeypatch.setattr(process, "ensure_worker", forbidden)
    monkeypatch.setattr(autostart, "register_autostart", forbidden)
    monkeypatch.setattr(autostart, "_systemctl", forbidden)
    return tmp_path / ".worktree-manager"


def status(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = manager.main(["automatic-updates", "status", "--root", str(root), "--json"])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_status_support_comes_from_the_executing_runtime(
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(observation, "sys", SimpleNamespace(platform=platform))
    names = observation.capabilities()["capabilities"]
    assert isinstance(names, list)
    assert (observation.STATUS_CAPABILITY in names) == (platform == "win32")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_refuse_before_native_or_policy_observation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], platform: str,
) -> None:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(enrollment, "require_legacy_root_binding", forbidden)
    monkeypatch.setattr(enrollment, "_result", forbidden)
    root = tmp_path / "absent"
    code, report = status(root, capsys)
    assert code == 1
    assert report["schema"] == cli.STATUS_SCHEMA and report["version"] == 1
    assert report["state"] == "blocked" and "Windows" in str(report["reason"])
    assert not root.exists()


def test_root_binding_precedes_any_observation(
    windows: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(enrollment, "_result", forbidden)
    root = windows.parent / "alternate"
    code, report = status(root, capsys)
    assert code == 1 and "standard user-local" in str(report["reason"])
    assert not root.exists()


def test_missing_root_is_observed_without_creating_it(
    windows: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    code, report = status(windows, capsys)
    assert code == 0
    assert report["schema"] == cli.STATUS_SCHEMA and report["version"] == 1
    assert report["policy"] == asdict(policy.Policy())
    assert report["worker"] == {
        "running": False, "state": "not-running", "last_observed": None,
    }
    startup = report["startup"]
    assert isinstance(startup, dict) and startup["activation"] == "blocked"
    assert startup["blockers"]
    assert not windows.exists()


@pytest.mark.parametrize("owner", ["missing", "disabled", "external", "manager"])
def test_status_observes_native_registration_and_residual_worker_for_every_owner(
    windows: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], owner: str,
) -> None:
    windows.mkdir()
    selected = {
        **asdict(policy.Policy()), "owner": "disabled" if owner == "missing" else owner,
        "provenance": "user", "project": "example" if owner == "manager" else None,
        "external_controller": "example" if owner == "external" else None,
        "user_disabled": owner == "disabled",
    }
    if owner != "missing":
        (windows / policy.POLICY_NAME).write_text(json.dumps(selected), encoding="utf-8")
    state = policy.state_dir(windows)
    state.mkdir()
    (state / process.STATUS_NAME).write_text('{"cookie":"private"}', encoding="utf-8")
    probes = []
    reads = []

    def probe(snapshot: dict[str, object] | None) -> dict[str, object]:
        probes.append(snapshot)
        return {"worker_id": "example", "state": "draining", "pending_update": True}

    monkeypatch.setattr(process, "probe", probe)
    monkeypatch.setattr(autostart, "_registry_read", lambda name: reads.append(name))
    before = {p: p.read_bytes() for p in windows.rglob("*") if p.is_file()}
    code, report = status(windows, capsys)
    assert code == 0
    assert report["policy"] == (asdict(policy.Policy()) if owner == "missing" else selected)
    assert report["worker"] == {
        "running": True, "worker_id": "example", "state": "draining", "pending_update": True,
    }
    assert probes == [{"cookie": "private"}] and len(reads) == 1
    startup = report["startup"]
    assert isinstance(startup, dict) and startup["platform"] == "windows"
    assert startup["registered"] is False and startup["activation"] == "not-registered"
    assert {p: p.read_bytes() for p in windows.rglob("*") if p.is_file()} == before
    assert not (state / "enrollment").exists()


def test_unknown_native_registration_is_visible_not_ready(
    windows: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    windows.mkdir()

    def unavailable(name: str) -> NoReturn:
        raise PermissionError("fixture registry observation unavailable")

    monkeypatch.setattr(autostart, "_registry_read", unavailable)
    code, report = status(windows, capsys)
    assert code == 0
    startup = report["startup"]
    assert isinstance(startup, dict) and startup["activation"] == "blocked"
    assert "registry observation unavailable" in str(startup["blockers"])
    assert not list(windows.iterdir())


def test_owned_native_registration_is_observed_without_activation(
    windows: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    directory = policy.state_dir(windows)
    directory.mkdir(parents=True)
    bootstrap = "fixture bootstrap\n"
    entry = "fixture startup"
    (directory / "startup.py").write_text(bootstrap, encoding="utf-8")
    (directory / "autostart.json").write_text(json.dumps({
        "schema": autostart._SCHEMA, "version": 1, "root": str(windows),
        "platform": "windows", "name": startup.installation_name(windows),
        "entry": entry, "bootstrap": autostart._digest(bootstrap),
    }), encoding="utf-8")
    monkeypatch.setattr(autostart, "_registry_read", lambda name: entry)
    monkeypatch.setattr(startup, "selected_command", lambda *a, **k: ["fixture"])
    before = {p: p.read_bytes() for p in directory.iterdir()}
    code, report = status(windows, capsys)
    assert code == 0
    registration = report["startup"]
    assert isinstance(registration, dict)
    assert registration["registered"] is True and registration["enabled"] is True
    assert registration["activation"] == "pending"
    assert registration["worker_readiness"] == "not-checked"
    assert {p: p.read_bytes() for p in directory.iterdir()} == before


def test_invalid_worker_observation_is_not_reported_as_stopped(
    windows: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    directory = policy.state_dir(windows)
    directory.mkdir(parents=True)
    path = directory / process.STATUS_NAME
    path.write_text('{"port":false}', encoding="utf-8")
    code, report = status(windows, capsys)
    assert code == 1 and report["state"] == "blocked"
    assert "liveness endpoint" in str(report["reason"]) and "worker" not in report
    assert list(directory.iterdir()) == [path]


@pytest.mark.parametrize("contents", [b"{", b"\xff", b'{"version":999}'])
def test_invalid_policy_is_a_read_failure_without_native_queries(
    windows: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], contents: bytes,
) -> None:
    windows.mkdir()
    path = windows / policy.POLICY_NAME
    path.write_bytes(contents)
    monkeypatch.setattr(process, "worker_status", forbidden)
    monkeypatch.setattr(autostart, "inspect_autostart", forbidden)
    code, report = status(windows, capsys)
    assert code == 1 and report["state"] == "blocked" and report["reason"]
    assert "policy" not in report and path.read_bytes() == contents
    assert list(windows.iterdir()) == [path]


@pytest.mark.parametrize("arguments", [
    ["--apply"], ["--project", "example"], ["--harness", "example"],
    ["--standby", "a" * 32], ["--jso"], ["--interval-seconds", "300"],
])
def test_status_parser_rejects_mutation_and_unknown_flags(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        manager.main(["automatic-updates", "status", *arguments])
    assert exc.value.code == 2
