"""Public enrollment preserves preview, admission, user disable and partial effects."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from worktree_manager import __main__ as manager
from worktree_manager import automatic_updates_autostart as startup
from worktree_manager import automatic_updates_cli as private
from worktree_manager import automatic_updates_enrollment_cli as cli
from worktree_manager import automatic_updates_legacy as legacy
from worktree_manager import automatic_updates_observation_cli as observation
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_process as process
from worktree_manager import automatic_updates_support as support
from worktree_manager.automatic_updates_support import hold_windows_selection


def forbidden(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("enrollment admission reached a forbidden effect")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(private, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(private, "_os_account_home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(private, "require_registered_project", lambda name: None)
    monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "selected")
    monkeypatch.setattr(support, "require_windows_worker", lambda root: None)
    monkeypatch.setattr(support, "hold_windows_selection", lambda root, expected: nullcontext())
    monkeypatch.setattr(legacy, "require_engine_admission", lambda project: None)
    monkeypatch.setattr(legacy, "require_legacy_retired", lambda: None)
    monkeypatch.setattr(process, "worker_status", lambda root: {"running": False})
    return tmp_path / ".worktree-manager"


def arguments(action: str, root: Path) -> list[str]:
    flags = [] if action == "disable" else ["--project", "example"]
    if action == "enroll":
        flags.extend(["--harness", "example"])
    return ["automatic-updates", action, *flags, "--root", str(root), "--json"]


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_enrollment_capability_tracks_executing_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(observation, "sys", SimpleNamespace(platform=platform))
    names = observation.capabilities()["capabilities"]
    assert isinstance(names, list)
    assert (observation.ENROLLMENT_CAPABILITY in names) == (platform == "win32")


@pytest.mark.parametrize("action", ["enable", "enroll", "disable"])
def test_unqualified_platform_refuses_before_private_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str,
) -> None:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(private, "main", forbidden)
    assert manager.main(arguments(action, tmp_path) + ["--apply"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["version"] == 1
    assert reply["state"] == "blocked" and "Windows" in reply["reason"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("action", ["enable", "enroll", "disable"])
def test_preview_never_calls_installed_peers_or_writes(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str,
) -> None:
    monkeypatch.setattr(support, "require_windows_worker", forbidden)
    monkeypatch.setattr(legacy, "require_engine_admission", forbidden)
    monkeypatch.setattr(legacy, "require_legacy_retired", forbidden)
    monkeypatch.setattr(startup, "register_autostart", forbidden)
    monkeypatch.setattr(process, "ensure_worker", forbidden)
    assert manager.main(arguments(action, root)) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["version"] == 1
    assert reply["state"] == "planned"
    assert reply["policy"]["owner"] == "disabled"
    assert not root.exists()


@pytest.mark.parametrize("action", ["enable", "enroll"])
def test_selected_receiver_admission_precedes_consent_under_existing_transaction(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str,
) -> None:
    def unsupported(selected: Path) -> NoReturn:
        assert selected == root and not (root / policy.POLICY_NAME).exists()
        with pytest.raises(CutoverLockedError):
            with CutoverLock(policy.state_dir(root) / "update-transaction"):
                pytest.fail("selected receiver observation escaped admission")
        raise policy.PolicyError("selected Manager lacks Windows worker receiver")

    monkeypatch.setattr(support, "require_windows_worker", unsupported)
    monkeypatch.setattr(legacy, "require_engine_admission", forbidden)
    monkeypatch.setattr(legacy, "require_legacy_retired", forbidden)
    monkeypatch.setattr(startup, "register_autostart", forbidden)
    assert manager.main(arguments(action, root) + ["--apply"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["state"] == "blocked"
    assert "receiver" in reply["reason"]
    assert not (root / policy.POLICY_NAME).exists()


@pytest.mark.parametrize("action", ["enable", "enroll"])
@pytest.mark.parametrize("running", [False, True])
def test_explicit_apply_retains_consent_and_truthful_activation(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str, running: bool,
) -> None:
    monkeypatch.setattr(startup, "register_autostart", lambda root: {
        "registered": True, "activation": "pending", "blockers": [],
    })
    monkeypatch.setattr(process, "ensure_worker", lambda root: {
        "running": running, "activation": "running" if running else "blocked",
    })
    assert manager.main(arguments(action, root) + ["--apply"]) == (0 if running else 1)
    reply = json.loads(capsys.readouterr().out)
    assert reply["schema"] == cli.SCHEMA and reply["version"] == 1
    assert reply["policy"]["owner"] == "manager"
    assert reply["worker"]["running"] is running
    assert policy.load_policy(root).owner == "manager"


def test_user_disable_precedes_trusted_setup_binding_and_peer_probes(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    policy.configure(root, owner="disabled", provenance="user")
    monkeypatch.setenv("AGENT_HOME", str(root.parent / "session-only"))
    monkeypatch.setattr(support, "require_windows_worker", forbidden)
    monkeypatch.setattr(legacy, "require_engine_admission", forbidden)
    monkeypatch.setattr(startup, "register_autostart", forbidden)
    assert manager.main(arguments("enroll", root) + ["--apply"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["state"] == "user-disabled" and reply["schema"] == cli.SCHEMA
    assert policy.load_policy(root).user_disabled


def test_disable_writes_preference_even_with_unverified_legacy_cleanup(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    policy.configure(root, owner="manager", provenance="user", project="example")
    monkeypatch.setattr(support, "require_windows_worker", forbidden)
    monkeypatch.setattr(legacy, "require_engine_admission", forbidden)
    monkeypatch.setattr(startup, "register_autostart", forbidden)

    def residual() -> NoReturn:
        raise policy.PolicyError("legacy inventory is unverified")

    monkeypatch.setattr(legacy, "require_legacy_retired", residual)
    assert manager.main(arguments("disable", root) + ["--apply"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["state"] == "blocked" and reply["schema"] == cli.SCHEMA
    assert reply["policy"]["user_disabled"] and policy.load_policy(root).user_disabled


def test_late_probe_selection_change_refuses_before_consent(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    selected = ["selected-python", "capabilities"]
    monkeypatch.setattr(support, "require_windows_worker", lambda root: list(selected))
    monkeypatch.setattr(support, "selected_command", lambda root, args: list(selected))
    monkeypatch.setattr(support, "hold_windows_selection", hold_windows_selection)

    def engine(project: str) -> None:
        selected[0] = "replacement-python"

    monkeypatch.setattr(legacy, "require_engine_admission", engine)
    monkeypatch.setattr(startup, "register_autostart", forbidden)
    assert manager.main(arguments("enable", root) + ["--apply"]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["state"] == "blocked" and "changed" in reply["reason"]
    assert "policy" not in reply
    assert not (root / policy.POLICY_NAME).exists()


def test_existing_publication_owner_is_held_from_consent_through_startup(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.self_install import _runtime_installer

    runtime = _runtime_installer().runtime
    selected = ["selected-python", "capabilities"]
    monkeypatch.setattr(support, "require_windows_worker", lambda root: list(selected))
    monkeypatch.setattr(support, "selected_command", lambda root, args: list(selected))
    monkeypatch.setattr(support, "hold_windows_selection", hold_windows_selection)
    configure = policy.configure
    checked = []

    def held(stage: str) -> None:
        with pytest.raises(TimeoutError):
            with runtime._publication_lease(root, timeout=0):
                pytest.fail("installation publication raced automatic enrollment")
        checked.append(stage)

    def commit(*args: Any, **kwargs: Any) -> policy.Policy:
        held("consent")
        return configure(*args, **kwargs)

    def register(root: Path) -> dict[str, object]:
        held("registration")
        return {"registered": True}

    def ensure(root: Path) -> dict[str, object]:
        held("worker")
        return {"running": True}

    monkeypatch.setattr(private, "configure", commit)
    monkeypatch.setattr(startup, "register_autostart", register)
    monkeypatch.setattr(process, "ensure_worker", ensure)
    assert manager.main(arguments("enable", root) + ["--apply"]) == 0
    assert checked == ["consent", "registration", "worker"]
    with runtime._publication_lease(root, timeout=0):
        pass


@pytest.mark.parametrize("public", [False, True])
def test_raising_worker_preserves_committed_progress_only_in_public_response(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], public: bool,
) -> None:
    completed = {"registered": True, "activation": "pending", "blockers": []}
    monkeypatch.setattr(startup, "register_autostart", lambda root: completed)

    def ensure(root: Path) -> NoReturn:
        raise policy.PolicyError("worker observation failed")

    monkeypatch.setattr(process, "ensure_worker", ensure)
    argv = arguments("enable", root) + ["--apply"]
    assert (manager.main(argv) if public else private.main(argv[1:])) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["state"] == "blocked" and policy.load_policy(root).owner == "manager"
    if public:
        assert reply["policy"]["owner"] == "manager"
        assert reply["startup"] == completed and reply["stage"] == "worker"
        assert "worker" not in reply
    else:
        assert set(reply) == {"state", "reason", "root"}


@pytest.mark.parametrize("argv", [
    ["enable"], ["enable", "--project", "example", "--harness", "example"],
    ["enroll", "--project", "example"], ["enroll", "--harness", "example"],
    ["disable", "--interval-seconds", "300"], ["disable", "--project", "example"],
    ["enable", "--project", "example", "--app"],
    ["enable", "--project", "example", "--controller", "example"],
])
def test_public_control_syntax_remains_strict(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        manager.main(["automatic-updates", *argv])
    assert raised.value.code == 2
