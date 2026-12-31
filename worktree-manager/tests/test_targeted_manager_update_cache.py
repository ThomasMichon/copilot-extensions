"""Regression tests for manager_update_check cache invalidation in targeted updates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import update_telemetry as ut

from worktree_manager import engine_client, installation_updates, manager_update_check as muc
from worktree_manager import runtime_source_update, self_install, update_events, update_orchestration


@pytest.fixture(autouse=True)
def _isolate_host_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandbox profile paths and UpdateRun telemetry even under --allow-host-state."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    telemetry = tmp_path / "telemetry"
    telemetry.mkdir(parents=True, exist_ok=True)
    for key in (
        ut.ENV_RUN_ID,
        ut.ENV_EVENTS,
        ut.ENV_OWNER,
        "AGENT_HOME",
        "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR",
        "WORKTREE_NO_UPDATE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv(ut.ENV_HOME, str(telemetry))
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))


def _seed_stale_update_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    old_version: str = "0.6.256-dev2",
    new_version: str = "0.6.258-dev1",
) -> Path:
    manager_root = tmp_path / "manager"
    manager_root.mkdir(parents=True, exist_ok=True)
    telemetry = tmp_path / "telemetry"
    telemetry.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(manager_root))
    monkeypatch.setenv(ut.ENV_HOME, str(telemetry))
    monkeypatch.delenv("WORKTREE_NO_UPDATE", raising=False)
    monkeypatch.setattr(self_install, "current_version", lambda root=None: old_version)
    monkeypatch.setattr(self_install, "fetch_remote_version", lambda root=None: new_version)
    data = muc.check_now()
    assert data["available"] is True
    assert data["local_version"] == old_version
    assert data["remote_version"] == new_version
    assert muc.indicator_state() == "available"
    assert muc.should_check() is False
    return manager_root


@pytest.mark.parametrize("action", ["updated", "already-current"])
def test_targeted_manager_update_invalidates_cache_and_recheck_converges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Successful target-scoped Manager update clears stale update-check.json
    and allows a subsequent owner recheck to converge on the installed version."""
    _seed_stale_update_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(
        self_install,
        "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action=action,
            version="0.6.258-dev1",
            previous="0.6.256-dev2",
        ),
    )

    rc = installation_updates.run_targeted_update(["--target", "worktree-manager"])

    assert rc == 0
    assert muc.read_status() == {}
    assert muc.indicator_state() == "idle"
    assert muc.should_check() is True

    # Subsequent owner recheck against the newly selected version clears the
    # availability verdict without manual cache edits.
    monkeypatch.setattr(self_install, "current_version", lambda root=None: "0.6.258-dev1")
    rechecked = muc.check_now()
    assert rechecked["local_version"] == "0.6.258-dev1"
    assert rechecked["remote_version"] == "0.6.258-dev1"
    assert rechecked["available"] is False
    assert muc.indicator_state() == "current"


@pytest.mark.parametrize(
    "result",
    [
        self_install.SelfUpdateResult(action="error", reason="synthetic self-update error"),
        self_install.SelfUpdateResult(
            action="updated",
            version="0.6.258-dev1",
            previous="0.6.256-dev2",
            cutover={"action": "error", "reason": "synthetic mux cutover failure"},
        ),
    ],
)
def test_failed_targeted_manager_update_preserves_exit_code_and_invalidates_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: self_install.SelfUpdateResult,
) -> None:
    """Matches full update_orchestration parity: failed self-update or cutover
    still returns exit 1 and discards the pre-update release-check cache."""
    _seed_stale_update_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(self_install, "self_update", lambda **kw: result)

    rc = installation_updates.run_targeted_update(["--target", "worktree-manager"])

    assert rc == 1
    assert muc.read_status() == {}
    assert muc.indicator_state() == "idle"


def test_targeted_manager_update_tolerates_invalidation_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Best-effort cache invalidation failure never turns a successful targeted
    update into a failure."""
    _seed_stale_update_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(
        self_install,
        "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action="updated",
            version="0.6.258-dev1",
            previous="0.6.256-dev2",
        ),
    )

    def fail_invalidate(root: Path | None = None) -> None:
        raise PermissionError("locked update-check.json")

    monkeypatch.setattr(muc, "invalidate", fail_invalidate)

    rc = installation_updates.run_targeted_update(["--target", "worktree-manager"])
    assert rc == 0


def test_targeted_manager_update_honors_worktree_no_update_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under WORKTREE_NO_UPDATE=1, targeted Manager update still discards the
    stale local cache file without performing any network check."""
    _seed_stale_update_cache(tmp_path, monkeypatch)
    monkeypatch.setenv("WORKTREE_NO_UPDATE", "1")
    monkeypatch.setattr(
        self_install,
        "fetch_remote_version",
        lambda root=None: pytest.fail("network fetch must not run during targeted update or opt-out"),
    )
    monkeypatch.setattr(
        self_install,
        "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action="updated",
            version="0.6.258-dev1",
            previous="0.6.256-dev2",
        ),
    )

    rc = installation_updates.run_targeted_update(["--target", "worktree-manager"])

    assert rc == 0
    assert muc.read_status() == {}
    assert muc.indicator_state() == "idle"
    assert muc.should_check() is False
    assert muc.check_now() == {}


def test_non_manager_targeted_update_leaves_manager_cache_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_stale_update_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda _run: True)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", lambda _project, _args: 0)

    rc = installation_updates.run_targeted_update(["--target", "agent-bridge"])

    assert rc == 0
    assert muc.indicator_state() == "available"


def test_targeted_and_full_update_have_cache_invalidation_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both full update_orchestration and --target worktree-manager leave
    identical cleared cache and idle indicator state while stubbing unrelated
    suite preparation, reconciliation, and supplementary convergence."""
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)

    class _FakePrepared:
        arguments: list[str] = []
        engine_command: list[str] | None = None
        promoted_footprint: Path | None = None
        payload_marketplace: Path | None = None
        runtime_source: Any = None

        def __enter__(self) -> _FakePrepared:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def fake_prepare_suite(*_a: Any, **_kw: Any) -> _FakePrepared:
        return _FakePrepared()

    monkeypatch.setattr(runtime_source_update, "prepare_suite", fake_prepare_suite)
    monkeypatch.setattr(
        update_orchestration,
        "_run_updated_manager_post_update_reconcile",
        lambda *_a, **_kw: "completed",
    )
    monkeypatch.setattr(update_orchestration, "reconcile_post_update", lambda *_a, **_kw: None)
    monkeypatch.setattr(update_orchestration, "_converge_supplementary", lambda *_a, **_kw: None)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", lambda *_a, **_kw: 0)

    for mode in ("targeted", "full"):
        case_dir = tmp_path / mode
        _seed_stale_update_cache(case_dir, monkeypatch)
        monkeypatch.setattr(
            self_install,
            "self_update",
            lambda **kw: self_install.SelfUpdateResult(
                action="updated",
                version="0.6.258-dev1",
                previous="0.6.256-dev2",
            ),
        )
        if mode == "targeted":
            rc = installation_updates.run_targeted_update(["--target", "worktree-manager"])
        else:
            run = update_events.UpdateRun()
            rc = run.finish(
                update_orchestration.run_update_steps([], run, version="0.6.256-dev2")
            )
        assert rc == 0
        assert muc.read_status() == {}
        assert muc.indicator_state() == "idle"
