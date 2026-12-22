"""Regression tests for single-hop post-update reconciliation handoff."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import (
    __main__ as wm_main,
    application_footprints,
    engine_client,
    footprint_migration_monitor,
    footprint_migration_shims,
    legacy_runtime_prune,
    manager_update_check,
    runtime_identity,
    runtime_source_update,
    self_install,
    update_orchestration,
)


class _FakeRun:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def child_environment(self, env: dict[str, str] | None) -> dict[str, str] | None:
        return env

    def self_update_phase(self) -> Any:
        class _Ctx:
            def __enter__(self) -> None:
                return None

            def __exit__(self, *_args: object) -> None:
                return None

        return _Ctx()

    def say(self, message: str, *, state: str | None = None) -> None:
        del state
        self.messages.append(message)

    def record_self_update(self, *_args: object, **_kwargs: object) -> None:
        return None

    def record_engine_error(self, *_args: object, **_kwargs: object) -> None:
        return None


class _FakePrepared:
    def __init__(self) -> None:
        self.arguments: list[str] = []
        self.promoted_footprint: Path | None = None
        self.payload_marketplace: Path | None = None
        self.engine_command: list[str] | None = None

    def __enter__(self) -> _FakePrepared:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _wire_update_steps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    action: str,
    new_version: str = "0.20.37-dev1",
    previous_version: str = "0.20.35-dev1",
) -> Path:
    root = tmp_path / "wm-root"
    slot = root / "versions" / new_version
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "runtime_launcher.py").write_text("# launcher\n", encoding="utf-8")
    (root / "current-version").write_text(new_version + "\n", encoding="utf-8")
    fake_py = Path(sys.executable)

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_k: True)
    monkeypatch.setattr(runtime_source_update, "prepare_suite", lambda *_a, **_k: _FakePrepared())
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **_k: self_install.SelfUpdateResult(
            action=action, version=new_version, previous=previous_version,
        ),
    )
    monkeypatch.setattr(self_install, "default_root", lambda: root)
    monkeypatch.setattr(self_install, "current_version", lambda _r: new_version)
    monkeypatch.setattr(
        self_install, "_runtime_installer",
        lambda: SimpleNamespace(runtime=SimpleNamespace(slot_python=lambda _r, _v: fake_py)),
    )
    monkeypatch.setattr(runtime_identity, "running_slot", lambda: root / "versions" / previous_version)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", lambda *_a, **_k: 0)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    monkeypatch.setattr(
        footprint_migration_monitor, "reconcile_post_update_legacy_daemons", lambda _h: {},
    )
    monkeypatch.setattr(
        legacy_runtime_prune, "prune_disposable_legacy_runtimes",
        lambda _h, **_k: SimpleNamespace(removed=[], errors=[], budget_exhausted=False),
    )
    return root


def test_run_update_steps_delegates_post_update_reconcile_to_updated_manager_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Manager self-updates, post-update reconciliation must execute in the
    newly installed Manager slot so newly shipped shim guards apply on the first hop."""
    root = _wire_update_steps(monkeypatch, tmp_path, action="updated")
    in_process_shims: list[Path] = []
    monkeypatch.setattr(
        footprint_migration_shims, "install",
        lambda home: in_process_shims.append(home),
    )

    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(
            argv, 0,
            json.dumps({
                "action": "post-update-reconcile",
                "ok": True,
                "messages": ["Pruned 1 disposable legacy runtime artifact(s)"],
            }),
            "",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = _FakeRun()
    env = {"PYTHONPATH": "/stale", "VIRTUAL_ENV": "/stale-venv", "KEEP_ME": "yes"}
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.35-dev1", environment=env,  # type: ignore[arg-type]
    )
    assert rc == 0
    assert in_process_shims == []
    assert len(seen) == 1
    argv, kwargs = seen[0]
    assert argv[-3:] == ["-m", "worktree_manager", "_post-update-reconcile"]
    assert str(root / "versions" / "0.20.37-dev1" / ".runtime-bootstrap" / "runtime_launcher.py") in argv
    child_env = kwargs["env"]
    assert "PYTHONPATH" not in child_env and "VIRTUAL_ENV" not in child_env
    assert child_env["KEEP_ME"] == "yes"
    assert child_env["PYTHONUTF8"] == "1"
    assert "Pruned 1 disposable legacy runtime artifact(s)" in run.messages


@pytest.mark.parametrize("failure_mode", ["intro-exit-0", "unsupported-exit-2", "oserror"])
def test_run_update_steps_falls_back_to_in_process_reconcile_when_updated_slot_lacks_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str,
) -> None:
    """An older target slot that confirms it does not support _post-update-reconcile
    (printing intro help with exit 0, exiting 2 with unknown-command stderr, or
    failing before process launch) must fall back to in-process reconciliation."""
    _wire_update_steps(monkeypatch, tmp_path, action="updated")
    in_process_shims: list[Path] = []
    monkeypatch.setattr(
        footprint_migration_shims, "install",
        lambda home: in_process_shims.append(home),
    )

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure_mode == "intro-exit-0":
            return subprocess.CompletedProcess(argv, 0, "Worktree Manager — intro\n", "")
        if failure_mode == "unsupported-exit-2":
            return subprocess.CompletedProcess(argv, 2, "", "unknown command: _post-update-reconcile")
        raise OSError("cannot launch interpreter")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.35-dev1",  # type: ignore[arg-type]
    )
    assert rc == 0
    assert len(in_process_shims) == 1


@pytest.mark.parametrize("failure_mode", ["timeout", "runtime-exit-1"])
def test_run_update_steps_preserves_updated_slot_shims_after_partial_child_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str,
) -> None:
    """If the newly installed slot updates shims and then times out or fails
    during daemon reconciliation/pruning, the outgoing Manager must NOT run its
    stale shim installer (which would overwrite newer templates)."""
    _wire_update_steps(monkeypatch, tmp_path, action="updated")
    shim_file = tmp_path / "runtime_launcher.py"
    shim_file.write_text("# old-template\n", encoding="utf-8")

    in_process_shims: list[Path] = []

    def stale_in_process_install(home: Path) -> None:
        in_process_shims.append(home)
        shim_file.write_text("# stale-outgoing-template\n", encoding="utf-8")

    monkeypatch.setattr(footprint_migration_shims, "install", stale_in_process_install)

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Child applies the newer slot's shim before stalling or failing later.
        shim_file.write_text("# newer-slot-guarded-template\n", encoding="utf-8")
        if failure_mode == "timeout":
            raise subprocess.TimeoutExpired(argv, 60.0)
        return subprocess.CompletedProcess(argv, 1, "", "daemon reconciliation error")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.35-dev1",  # type: ignore[arg-type]
    )
    assert rc == 0
    assert in_process_shims == []
    assert shim_file.read_text(encoding="utf-8") == "# newer-slot-guarded-template\n"
    assert any("preserving newly installed shims" in msg for msg in run.messages)


def test_run_update_steps_runs_in_process_reconcile_when_manager_already_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_update_steps(
        monkeypatch, tmp_path, action="already-current",
        new_version="0.20.37-dev1", previous_version="0.20.37-dev1",
    )
    in_process_shims: list[Path] = []
    monkeypatch.setattr(
        footprint_migration_shims, "install",
        lambda home: in_process_shims.append(home),
    )

    def fail_subprocess(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("subprocess handoff must not run when running slot already matches selected slot")

    monkeypatch.setattr(subprocess, "run", fail_subprocess)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.37-dev1",  # type: ignore[arg-type]
    )
    assert rc == 0
    assert len(in_process_shims) == 1


def test_run_update_steps_delegates_already_current_when_running_slot_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued update submitted under slot A running after another request
    already activated slot B sees already-current, and must still delegate
    post-update reconciliation to B rather than running A's stale shim templates."""
    root = _wire_update_steps(
        monkeypatch, tmp_path, action="already-current",
        new_version="0.20.37-dev1", previous_version="0.20.35-dev1",
    )
    in_process_shims: list[Path] = []
    monkeypatch.setattr(
        footprint_migration_shims, "install",
        lambda home: in_process_shims.append(home),
    )
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0,
            json.dumps({"action": "post-update-reconcile", "ok": True, "messages": []}),
            "",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.35-dev1",  # type: ignore[arg-type]
    )
    assert rc == 0
    assert in_process_shims == []
    assert len(seen) == 1
    assert str(root / "versions" / "0.20.37-dev1" / ".runtime-bootstrap" / "runtime_launcher.py") in seen[0]


def test_run_update_steps_skips_reconcile_and_handoff_when_context_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_update_steps(monkeypatch, tmp_path, action="updated")
    in_process_shims: list[Path] = []
    monkeypatch.setattr(
        footprint_migration_shims, "install",
        lambda home: in_process_shims.append(home),
    )

    def fail_subprocess(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("context-bound update must not delegate legacy shim reconciliation")

    monkeypatch.setattr(subprocess, "run", fail_subprocess)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps(
        [], run, version="0.20.35-dev1",  # type: ignore[arg-type]
        environment={"COPILOT_EXTENSIONS_CONTEXT": "/tmp/context.json"},
    )
    assert rc == 0
    assert in_process_shims == []


def test_cli_post_update_reconcile_emits_contract_and_rejects_extra_args(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import footprint_follow

    monkeypatch.setattr(footprint_follow, "admit_command", lambda *_a, **_k: None)
    monkeypatch.setattr(wm_main, "accept_inherited_engine_command", lambda: None)

    called: list[bool] = []

    def fake_reconcile(say: Any, *, environment: dict[str, str] | None = None) -> None:
        del environment
        called.append(True)
        say("shim refreshed")

    monkeypatch.setattr(update_orchestration, "reconcile_post_update", fake_reconcile)

    assert wm_main.main(["_post-update-reconcile"]) == 0
    assert called == [True]
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "action": "post-update-reconcile",
        "ok": True,
        "messages": ["shim refreshed"],
    }

    assert wm_main.main(["_post-update-reconcile", "--unexpected"]) == 2
    assert called == [True]
    assert "takes no arguments" in capsys.readouterr().err


def test_slot_command_rejects_invalid_version_name(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="invalid"):
        update_orchestration._slot_command(tmp_path, "../escape", ["_post-update-reconcile"])
