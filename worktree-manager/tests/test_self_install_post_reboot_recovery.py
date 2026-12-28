"""Regression tests for post-reboot same-incumbent rollback and failed-path participant settlement."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
import update_driver
from update_driver import (
    ParticipantError,
    RequestSpec,
    TrustedRunner,
    borrowed_custody,
    drain,
    enqueue,
    participant,
    participant_environment,
)
from update_driver.participant import ENVIRONMENT_KEY

from worktree_manager import (
    engine_client as ec,
)
from worktree_manager import (
    mux_daemon_cutover,
    mux_serving_observation,
    update_events,
    update_orchestration,
)
from worktree_manager import (
    self_install as si,
)
from worktree_manager import (
    self_install_recovery as recovery,
)
from worktree_manager.self_install_selector_recovery import (
    UnsettledInstallationCustodyError,
    is_settled_custody_error,
)

si._runtime_installer()
import versioned_runtime as runtime

_INCUMBENT = "0.20.73+incumbent"
_INCOMING = "0.20.73+incoming"
_OTHER = "0.20.73+other"


def _write_route(root: Path, table: dict[str, Any]) -> Path:
    directory = mux_daemon_cutover.routing_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "active.json"
    path.write_text(json.dumps(table, sort_keys=True), encoding="utf-8")
    return path


def _endpoint(
    version: str, *, pid: int, port: int, generation: int, bind: str = "127.0.0.1",
) -> dict[str, Any]:
    return {
        "bind": bind,
        "port": port,
        "pid": pid,
        "version": version,
        "generation": generation,
        "process_start_time": f"10000{generation}",
    }


def _setup_interrupted_rollback(
    tmp_path: Path,
    *,
    before_table: dict[str, Any] | None = None,
    include_selectors: bool = True,
    null_current_selector: bool = False,
) -> tuple[Path, Path, Path, Any, dict[str, Any]]:
    publication = runtime._runtime_component("versioned_runtime_publication")
    root = tmp_path / "apps" / "worktree-manager"
    bin_dir = tmp_path / "local-bin"
    root.mkdir(parents=True)
    bin_dir.mkdir(parents=True)

    (root / "current-version").write_bytes((_INCUMBENT + "\n").encode("utf-8"))
    (root / "last-known-good").write_bytes((_INCUMBENT + "\n").encode("utf-8"))
    selectors_before: dict[str, Any] = {
        name: asdict(publication.state_path(root / name))
        for name in ("current-version", "last-known-good")
    }
    if null_current_selector:
        selectors_before["current-version"] = None

    before_route_state = None
    if before_table is not None:
        _write_route(root, before_table)
        before_route_state = recovery._route_state(root, publication)
        assert before_route_state is not None

    launcher = bin_dir / "worktree-manager.cmd"
    launcher.write_bytes(b"@echo incumbent\r\n")
    original = publication.state_path(launcher)
    assert original is not None
    backup = bin_dir / f".{launcher.name}.{'a' * 32}.rollback"
    os.link(launcher, backup)

    launcher.unlink()
    launcher.write_bytes(b"@echo incoming\r\n")
    replacement = publication.state_path(launcher)
    assert replacement is not None

    record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": str(launcher),
        "backup": backup.name,
        "original": asdict(original),
        "replacement": asdict(replacement),
        "root": str(root),
        "generation": _INCOMING,
        "cutover_route": asdict(before_route_state) if before_route_state is not None else None,
    }
    if include_selectors:
        record["selectors"] = selectors_before
    recovery._write_journal(launcher, record, publication)
    return root, launcher, backup, publication, record


def test_post_reboot_same_incumbent_refreshed_route_allows_native_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre_reboot = {
        "active": _endpoint(_INCUMBENT, pid=1001, port=51001, generation=1),
        "epoch": "2026-12-27T01:00:00Z",
    }
    root, launcher, backup, publication, _record = _setup_interrupted_rollback(
        tmp_path, before_table=pre_reboot,
    )
    post_reboot = {
        "active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2),
        "previous": _endpoint(_INCUMBENT, pid=1001, port=51001, generation=1),
        "epoch": "2026-12-28T02:00:00Z",
    }
    _write_route(root, post_reboot)
    monkeypatch.setattr(
        mux_serving_observation,
        "observe",
        lambda observed_root: {"state": "ready", "generation": _INCUMBENT}
        if observed_root == root
        else pytest.fail(f"unexpected root {observed_root}"),
    )

    recovery._retire_backup(launcher, publication, root=root, settled=False)

    assert launcher.read_bytes() == b"@echo incumbent\r\n"
    assert not recovery._journal(launcher).exists()
    assert not backup.exists()


def test_post_reboot_same_incumbent_route_without_previous_allows_native_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, launcher, backup, publication, _record = _setup_interrupted_rollback(
        tmp_path, before_table=None,
    )
    post_reboot = {
        "active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=1),
        "epoch": "2026-12-28T02:00:00Z",
    }
    _write_route(root, post_reboot)
    monkeypatch.setattr(
        mux_serving_observation,
        "observe",
        lambda _root: {"state": "ready", "generation": _INCUMBENT},
    )

    recovery._retire_backup(launcher, publication, root=root, settled=False)

    assert launcher.read_bytes() == b"@echo incumbent\r\n"
    assert not recovery._journal(launcher).exists()
    assert not backup.exists()


def test_post_reboot_same_incumbent_proven_from_selector_context_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre_reboot = {
        "active": _endpoint(_INCUMBENT, pid=1001, port=51001, generation=1),
        "epoch": "2026-12-27T01:00:00Z",
    }
    root, _launcher, _backup, publication, record = _setup_interrupted_rollback(
        tmp_path, before_table=pre_reboot,
    )
    context_name = "manager-selection-rebootctx"
    workspace = root / ".installer-inputs" / context_name
    workspace.mkdir(parents=True)
    shutil.copyfile(root / "current-version", workspace / "before.0")
    record["context"] = context_name
    # Simulate partial forward write to current-version while before.0 preserves the incumbent proof.
    (root / "current-version").write_bytes((_INCOMING + "\n").encode("utf-8"))
    post_reboot = {
        "active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2),
        "previous": _endpoint(_INCUMBENT, pid=1001, port=51001, generation=1),
        "epoch": "2026-12-28T02:00:00Z",
    }
    _write_route(root, post_reboot)
    monkeypatch.setattr(
        mux_serving_observation,
        "observe",
        lambda _root: {"state": "ready", "generation": _INCUMBENT},
    )

    assert recovery._resume_cutover(root, _INCOMING, record, publication) is False


@pytest.mark.parametrize(
    "case",
    [
        "different_generation",
        "previous_was_incoming",
        "previous_was_other",
        "missing_selectors",
        "null_current_selector",
        "mismatched_current_version_hash",
        "unconfirmed_serving_ownership",
        "observed_wrong_generation",
        "pending_cutover_breadcrumb",
        "invalid_json_route",
        "deleted_route_table",
        "invalid_bind_address",
        "route_mutated_during_observation",
    ],
)
def test_refreshed_route_fails_closed_and_retains_rollback_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    pre_reboot = {
        "active": _endpoint(_INCUMBENT, pid=1001, port=51001, generation=1),
        "epoch": "2026-12-27T01:00:00Z",
    }
    root, launcher, backup, publication, record = _setup_interrupted_rollback(
        tmp_path,
        before_table=pre_reboot,
        include_selectors=case != "missing_selectors",
        null_current_selector=case == "null_current_selector",
    )
    route_path = mux_daemon_cutover.routing_dir(root) / "active.json"
    observed_result: dict[str, Any] | None = {"state": "ready", "generation": _INCUMBENT}

    if case == "different_generation":
        _write_route(root, {"active": _endpoint(_OTHER, pid=2002, port=52002, generation=2)})
        observed_result = {"state": "ready", "generation": _OTHER}
    elif case == "previous_was_incoming":
        _write_route(
            root,
            {
                "active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=3),
                "previous": _endpoint(_INCOMING, pid=1500, port=51500, generation=2),
            },
        )
    elif case == "previous_was_other":
        _write_route(
            root,
            {
                "active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=3),
                "previous": _endpoint(_OTHER, pid=1500, port=51500, generation=2),
            },
        )
    elif case in {"missing_selectors", "null_current_selector"}:
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})
    elif case == "mismatched_current_version_hash":
        (root / "current-version").write_bytes((_OTHER + "\n").encode("utf-8"))
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})
    elif case == "unconfirmed_serving_ownership":
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})
        observed_result = None
    elif case == "observed_wrong_generation":
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})
        observed_result = {"state": "ready", "generation": _OTHER}
    elif case == "pending_cutover_breadcrumb":
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})
        (mux_daemon_cutover.routing_dir(root) / "cutover.json").write_text("{}", encoding="utf-8")
    elif case == "invalid_json_route":
        route_path.write_text("{not valid json", encoding="utf-8")
    elif case == "deleted_route_table":
        route_path.unlink()
    elif case == "invalid_bind_address":
        _write_route(
            root,
            {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2, bind="0.0.0.0")},
        )
    elif case == "route_mutated_during_observation":
        _write_route(root, {"active": _endpoint(_INCUMBENT, pid=2002, port=52002, generation=2)})

    def fake_observe(_root: Path) -> dict[str, Any]:
        if case == "route_mutated_during_observation":
            _write_route(root, {"active": _endpoint(_INCUMBENT, pid=3003, port=53003, generation=3)})
        if observed_result is None:
            raise mux_serving_observation.ServingObservationError("routed Manager ownership is unconfirmed")
        return observed_result

    monkeypatch.setattr(mux_serving_observation, "observe", fake_observe)

    with pytest.raises(ValueError):
        recovery._resume_cutover(root, _INCOMING, record, publication)

    # Rollback evidence stays completely intact on every refusal.
    assert recovery._journal(launcher).exists()
    assert backup.exists()
    assert launcher.read_bytes() == b"@echo incoming\r\n"


def test_is_settled_custody_error_allows_only_proven_settled_types() -> None:
    assert is_settled_custody_error(ValueError("Manager cutover routing changed; rollback evidence preserved"))
    assert is_settled_custody_error(ImportError("missing dependency"))
    assert is_settled_custody_error(subprocess.CalledProcessError(1, ["setup"]))

    # Plain RuntimeError (including _retained_windows guardian settlement failures),
    # OSError, timeouts, and custody errors must all fail closed.
    assert not is_settled_custody_error(
        RuntimeError("installer retention guardian did not confirm settlement (exit 1): "),
    )
    assert not is_settled_custody_error(
        RuntimeError("installer retention guardian returned invalid completion"),
    )
    assert not is_settled_custody_error(OSError("broken pipe during settlement"))
    assert not is_settled_custody_error(TimeoutError("deadline expired"))
    assert not is_settled_custody_error(subprocess.TimeoutExpired(["setup"], 30))
    assert not is_settled_custody_error(subprocess.SubprocessError("unconfirmed child"))
    assert not is_settled_custody_error(ParticipantError("participant owner refused custody"))


def _prepare_driver_queue(tmp_path: Path) -> Path:
    queue_root = tmp_path / "update-driver"
    enqueue(
        RequestSpec("manager"),
        runner=TrustedRunner((sys.executable,), str(tmp_path)),
        root=queue_root,
    )
    return queue_root


def _make_scoped_custody_factory(
    queue_root: Path,
) -> Callable[[], AbstractContextManager[Any]]:
    @contextmanager
    def _installation_custody() -> Iterator[Any]:
        inherited = participant_environment()
        assert inherited
        custody = participant(root=queue_root, witness=inherited[ENVIRONMENT_KEY])
        with custody, custody.execution_scope():
            yield custody

    return _installation_custody


class _PreparedSuite:
    def __init__(self) -> None:
        self.arguments: list[str] = []
        self.promoted_footprint: Path | None = None
        self.payload_marketplace: Path | None = None
        self.engine_command: list[str] | None = None

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_exc: object) -> Literal[False]:
        return False


@pytest.mark.skipif(os.name != "nt", reason="Windows self_install installation-custody boundary")
def test_settled_self_install_failure_closes_participant_and_allows_update_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_root = _prepare_driver_queue(tmp_path)
    root = tmp_path / "manager-root"
    payload = tmp_path / "payload"
    (payload / "src" / "worktree_manager").mkdir(parents=True)
    (payload / "src" / "worktree_manager" / "__init__.py").write_text('__version__ = "0.20.80"\n', encoding="utf-8")
    root.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.setattr(si, "needs_install", lambda *args, **kwargs: True)
    monkeypatch.setattr(si, "current_version", lambda *args, **kwargs: _INCUMBENT)

    def _refused_candidate(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("Manager cutover routing changed; rollback evidence preserved")

    installer = SimpleNamespace(
        _installation_custody=_make_scoped_custody_factory(queue_root),
        candidate=_refused_candidate,
    )
    monkeypatch.setattr(si, "_runtime_installer", lambda: installer)

    engine_saw_live_custody: list[bool] = []
    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *a, **kw: True)
    monkeypatch.setattr(
        "worktree_manager.runtime_source_update.prepare_suite",
        lambda *_a, **_kw: _PreparedSuite(),
    )

    def _self_update(**_kwargs: Any) -> si.SelfUpdateResult:
        res = si.self_install(payload, root=root, dry_run=False, _reconcile_instances=False)
        assert res.action == "error"
        return si.SelfUpdateResult(action="error", previous=_INCUMBENT, reason=res.reason)

    def _engine_passthrough(_project: Any, _args: Any, **_kwargs: Any) -> int:
        # Proves the outer participant custody is still live and accepted by Witness.
        assert ENVIRONMENT_KEY in participant_environment()
        engine_saw_live_custody.append(True)
        return 0

    monkeypatch.setattr(si, "self_update", _self_update)
    monkeypatch.setattr(ec, "run_engine_passthrough", _engine_passthrough)
    monkeypatch.setattr(update_orchestration, "_is_context_bound", lambda _env=None: True)

    def execute(tx: Any) -> int:
        outer = borrowed_custody(root=queue_root, environ=tx.participant_env())
        assert outer is not None
        with outer:
            run = update_events.UpdateRun()
            try:
                rc = update_orchestration.run_update_steps([], run, version=_INCUMBENT)
            except BaseException as error:
                run.abort(error)
                raise
            return run.finish(rc)

    assert drain(root=queue_root, executor=execute) == 0
    (request,) = update_driver.status(root=queue_root)
    # Manager self-update failure still maps to completed exit 1 without fencing the queue.
    assert request.state == "completed"
    assert not request.unresolved
    assert request.exit_code == 1
    assert engine_saw_live_custody == [True]


@pytest.mark.skipif(os.name != "nt", reason="Windows self_install installation-custody boundary")
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(subprocess.TimeoutExpired(["uv", "sync"], 30), id="timeout_expired"),
        pytest.param(
            RuntimeError("installer retention guardian did not confirm settlement (exit 1): "),
            id="guardian_unconfirmed_exit",
        ),
        pytest.param(
            RuntimeError("installer retention guardian returned invalid completion"),
            id="guardian_invalid_completion",
        ),
        pytest.param(OSError("broken pipe during settlement"), id="oserror_settlement"),
    ],
)
def test_unsettled_self_install_failure_preserves_participant_custody_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    queue_root = _prepare_driver_queue(tmp_path)
    root = tmp_path / "manager-root"
    payload = tmp_path / "payload"
    (payload / "src" / "worktree_manager").mkdir(parents=True)
    (payload / "src" / "worktree_manager" / "__init__.py").write_text('__version__ = "0.20.80"\n', encoding="utf-8")
    root.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.setattr(si, "needs_install", lambda *args, **kwargs: True)
    monkeypatch.setattr(si, "current_version", lambda *args, **kwargs: _INCUMBENT)

    def _failing_candidate(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    installer = SimpleNamespace(
        _installation_custody=_make_scoped_custody_factory(queue_root),
        candidate=_failing_candidate,
    )
    monkeypatch.setattr(si, "_runtime_installer", lambda: installer)

    engine_called: list[bool] = []
    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *a, **kw: True)
    monkeypatch.setattr(
        "worktree_manager.runtime_source_update.prepare_suite",
        lambda *_a, **_kw: _PreparedSuite(),
    )

    def _self_update(**_kwargs: Any) -> si.SelfUpdateResult:
        res = si.self_install(payload, root=root, dry_run=False, _reconcile_instances=False)
        return si.SelfUpdateResult(action="error", previous=_INCUMBENT, reason=res.reason)

    def _record_engine(*_args: Any, **_kwargs: Any) -> int:
        engine_called.append(True)
        return 0

    monkeypatch.setattr(si, "self_update", _self_update)
    monkeypatch.setattr(ec, "run_engine_passthrough", _record_engine)

    observed_unsettled: list[str] = []

    def execute(tx: Any) -> int:
        outer = borrowed_custody(root=queue_root, environ=tx.participant_env())
        assert outer is not None
        with outer:
            run = update_events.UpdateRun()
            try:
                update_orchestration.run_update_steps([], run, version=_INCUMBENT)
            except UnsettledInstallationCustodyError as error:
                run.abort(error)
                observed_unsettled.append(str(error))
                return 1
            except BaseException as error:
                run.abort(error)
                raise
            return run.finish(0)

    with pytest.raises(ParticipantError, match="unclosed participants"):
        drain(root=queue_root, executor=execute)

    (request,) = update_driver.status(root=queue_root)
    assert request.state == "interrupted"
    assert request.unresolved
    assert engine_called == []
    assert observed_unsettled


@pytest.mark.skipif(os.name != "nt", reason="Windows self_install installation-custody boundary")
def test_delayed_inner_disconnect_still_blocks_engine_update_on_unsettled_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if Witness._serve has not yet processed the inner disconnect, an unsettled
    self_install failure must propagate through run_update/run_update_steps without
    starting the engine update."""
    from worktree_manager import runtime_source_self_update

    participant_mod = importlib.import_module("update_driver.participant")

    queue_root = _prepare_driver_queue(tmp_path)
    root = tmp_path / "manager-root"
    payload = tmp_path / "payload"
    (payload / "src" / "worktree_manager").mkdir(parents=True)
    (payload / "src" / "worktree_manager" / "__init__.py").write_text('__version__ = "0.20.80"\n', encoding="utf-8")
    root.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.setattr(si, "needs_install", lambda *args, **kwargs: True)
    monkeypatch.setattr(si, "current_version", lambda *args, **kwargs: _INCUMBENT)

    def _guardian_failure(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("installer retention guardian did not confirm settlement (exit 1): ")

    installer = SimpleNamespace(
        _installation_custody=_make_scoped_custody_factory(queue_root),
        candidate=_guardian_failure,
    )
    monkeypatch.setattr(si, "_runtime_installer", lambda: installer)

    # Delay Witness._serve's EOF handling on the inner connection so Witness.unconfirmed_execution
    # remains False until after run_update_steps unwinds.
    release_disconnect = threading.Event()
    disconnect_delayed = threading.Event()
    real_receive = participant_mod._receive

    def _delayed_eof_receive(connection: Any) -> Any:
        try:
            return real_receive(connection)
        except (EOFError, OSError):
            disconnect_delayed.set()
            release_disconnect.wait(timeout=5.0)
            raise

    monkeypatch.setattr(participant_mod, "_receive", _delayed_eof_receive)

    engine_called: list[bool] = []
    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *a, **kw: True)
    monkeypatch.setattr(
        "worktree_manager.runtime_source_update.prepare_suite",
        lambda *_a, **_kw: _PreparedSuite(),
    )

    def _fake_update(**_kwargs: Any) -> si.SelfUpdateResult:
        res = si.self_install(payload, root=root, dry_run=False, _reconcile_instances=False)
        return si.SelfUpdateResult(action="error", previous=_INCUMBENT, reason=res.reason)

    monkeypatch.setattr(runtime_source_self_update, "_update", _fake_update)
    monkeypatch.setattr(si, "self_update", lambda **kw: runtime_source_self_update.run_update(**kw))

    def _record_engine(*_args: Any, **_kwargs: Any) -> int:
        engine_called.append(True)
        return 0

    monkeypatch.setattr(ec, "run_engine_passthrough", _record_engine)

    observed_unsettled: list[str] = []

    def execute(tx: Any) -> int:
        outer = borrowed_custody(root=queue_root, environ=tx.participant_env())
        assert outer is not None
        try:
            with outer:
                run = update_events.UpdateRun()
                try:
                    update_orchestration.run_update_steps([], run, version=_INCUMBENT)
                except UnsettledInstallationCustodyError as error:
                    run.abort(error)
                    observed_unsettled.append(str(error))
                    # Verify Witness has not yet processed the inner disconnect, proving
                    # propagation (not polling timing) prevented engine execution.
                    assert engine_called == []
                    return 1
                except BaseException as error:
                    run.abort(error)
                    raise
                return run.finish(0)
        finally:
            release_disconnect.set()

    with pytest.raises(ParticipantError, match="unclosed participants"):
        drain(root=queue_root, executor=execute)

    assert disconnect_delayed.is_set()
    (request,) = update_driver.status(root=queue_root)
    assert request.state == "interrupted"
    assert request.unresolved
    assert engine_called == []
    assert observed_unsettled and "guardian did not confirm settlement" in observed_unsettled[0]
