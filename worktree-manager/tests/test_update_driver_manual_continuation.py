"""Real worktree-manager CLI entrypoint coverage for bounded manual continuation."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import update_driver
from single_instance_lease.operation import OperationLock
from update_driver import (
    RequestSpec,
    TrustedRunner,
    boot,
    change_authority,
    core,
    drain,
    enqueue,
    foundation_state,
    foundation_status,
    status,
)
from update_driver import _continuation as continuation
from update_driver._directory import create_queue_directory

from worktree_manager import (
    project_update_controller,
    runtime_identity,
    self_install,
)
from worktree_manager import update_driver_cli as boundary

BOOT = "linux:11111111-1111-4111-8111-111111111111"
DIGEST = "a" * 64


def _prepare_manager_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "update-driver"
    create_queue_directory(root)
    manager_root = tmp_path / ".worktree-manager"
    manager_root.mkdir(parents=True)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(manager_root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(update_driver, "default_root", lambda: root)
    monkeypatch.setattr(update_driver.core, "default_root", lambda: root)
    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "participant_environment", dict)
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **kw: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(update_driver, "runtime_command", lambda module, args=(): (
        (str(tmp_path / "python.exe"), "-m", module, *args), {},
    ))
    monkeypatch.setattr(boundary, "_source_key", lambda: "selected:test")
    monkeypatch.setattr(boundary, "request_source_anchor", lambda: str(tmp_path))
    monkeypatch.setattr(project_update_controller, "handoff", lambda *a, **kw: None)
    return root


def test_worktree_manager_manual_update_recovers_corrupt_unguarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_manager_cli(monkeypatch, tmp_path)
    (root / "queue.sqlite3").write_bytes(b"corrupt manager queue bytes")

    assert boundary.cmd_update_request(["--auto", "--detach"]) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()

    assert boundary.cmd_update_request(["--detach"]) == 0
    retained = list((root / continuation.RETAINED_DIRECTORY).glob("queue-*"))
    assert len(retained) == 1
    assert (retained[0] / "queue.sqlite3").read_bytes() == b"corrupt manager queue bytes"
    rows = update_driver.status(root=root)
    assert len(rows) == 1 and rows[0].state == "pending" and rows[0].spec.repair is True


def test_worktree_manager_manual_update_refuses_corrupt_authority_guarded_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _prepare_manager_cli(monkeypatch, tmp_path)
    update_driver.change_authority(
        "project", project="example", root=root, timeout=1, verify_capabilities=lambda _d: True,
    )
    (root / "queue.sqlite3").write_bytes(b"corrupt guarded manager queue")

    assert boundary.cmd_update_request(["--detach"]) == 1
    assert not (root / continuation.RETAINED_DIRECTORY).exists()


def _prepare_caller_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    area = tmp_path.resolve()
    exec_root = area / "update-driver"
    manager_root = area / "manager"
    payload = area / "payload"
    create_queue_directory(exec_root)
    manager_root.mkdir(parents=True)
    payload.mkdir(parents=True)
    monkeypatch.setattr(update_driver, "default_root", lambda: exec_root)
    monkeypatch.setattr(core, "default_root", lambda: exec_root)
    monkeypatch.setattr(boot, "kernel_boot_identity", lambda: BOOT)
    monkeypatch.setattr(self_install, "default_root", lambda: manager_root)
    monkeypatch.setattr(self_install, "running_payload_dir", lambda: payload)
    monkeypatch.setattr(runtime_identity, "running_application_slot", lambda: None)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    return SimpleNamespace(area=area, exec_root=exec_root, manager_root=manager_root, payload=payload)


def _seed_hot_journal(db_path: Path, seed_id: str) -> tuple[bytes, bytes]:
    journal_path = db_path.with_name(db_path.name + "-journal")
    with closing(sqlite3.connect(db_path)) as seed_db, seed_db:
        seed_row = seed_db.execute(
            "SELECT identity,spec,runner,created_at,started_at,finished_at FROM requests WHERE id=?",
            (seed_id,),
        ).fetchone()
        seed_db.executemany(
            """INSERT INTO requests(id,identity,spec,runner,state,exit_code,error,created_at,started_at,finished_at)
            VALUES(?,?,?,?,'completed',0,?,?,?,?)""",
            [
                (f"{idx:032x}", seed_row[0], seed_row[1], seed_row[2], "x" * 1024,
                 seed_row[3], seed_row[4], seed_row[5])
                for idx in range(1, 41)
            ],
        )
    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("PRAGMA locking_mode=NORMAL")
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany(
            "UPDATE requests SET error=? WHERE id=?",
            [("y" * 1024, f"{idx:032x}") for idx in range(1, 41)],
        )
        crashed_db = db_path.read_bytes()
        crashed_journal = journal_path.read_bytes()
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    db_path.write_bytes(crashed_db)
    journal_path.write_bytes(crashed_journal)
    return crashed_db, crashed_journal


def _record_tx(executed: list[str], tx: core.Transaction) -> int:
    executed.append(tx.request.id)
    return 0


def _patch_self_install_driver(monkeypatch: pytest.MonkeyPatch, executed: list[str]) -> None:
    @contextmanager
    def no_custody() -> Iterator[None]:
        yield None

    monkeypatch.setattr(
        self_install, "_runtime_installer", lambda: SimpleNamespace(_installation_custody=no_custody),
    )
    monkeypatch.setattr(
        update_driver,
        "runtime_command",
        lambda module, args: ((sys.executable, "-m", module, *args), {}),
    )
    monkeypatch.setattr(
        update_driver,
        "drain",
        lambda: drain(executor=lambda tx: _record_tx(executed, tx)),
    )


@pytest.mark.parametrize(
    "condition", ["fenced_queue_and_foundation", "corrupt_unguarded", "hot_journal_standalone"],
)
def test_self_install_request_continues_past_stale_or_corrupt_unguarded_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    env = _prepare_caller_env(tmp_path, monkeypatch)
    runner = TrustedRunner((sys.executable, "-c", "pass"), str(env.area))
    prior_id: str | None = None
    if condition == "fenced_queue_and_foundation":
        prior = enqueue(RequestSpec("engine", cwd=str(env.area)), runner=runner)
        prior_id = prior.id
        with OperationLock(env.exec_root / "execution.lock") as owned:
            foundation_state.begin(env.exec_root, DIGEST, owned)
        with closing(sqlite3.connect(env.exec_root / "queue.sqlite3")) as db, db:
            db.execute(
                "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
                (prior.id,),
            )
    elif condition == "corrupt_unguarded":
        (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt self-install queue")
    else:
        change_authority(
            "standalone", root=env.exec_root, timeout=1, verify_capabilities=lambda _d: True,
        )
        prior = enqueue(
            RequestSpec("engine", cwd=str(env.area), authority="standalone", repair=True),
            runner=runner,
        )
        prior_id = prior.id
        assert drain(executor=lambda tx: 0) == 0
        with closing(sqlite3.connect(env.exec_root / "queue.sqlite3")) as db, db:
            db.execute(
                "UPDATE requests SET state='interrupted',exit_code=NULL,error='crash' WHERE id=?",
                (prior.id,),
            )
        _seed_hot_journal(env.exec_root / "queue.sqlite3", prior.id)

    executed: list[str] = []
    _patch_self_install_driver(monkeypatch, executed)
    assert boundary.self_install_request(lambda: pytest.fail("direct apply")) == 0
    assert len(executed) == 1
    if prior_id is not None:
        assert not status(prior_id).unresolved
        assert executed != [prior_id]
    if condition == "fenced_queue_and_foundation":
        current = foundation_status()
        assert current is not None and not current.fenced
    if condition == "corrupt_unguarded":
        assert len(list((env.exec_root / continuation.RETAINED_DIRECTORY).glob("queue-*"))) == 1


@pytest.mark.parametrize(
    "failure_mode", ["guarded_corrupt", "project_hot_journal", "live_lock", "wrong_slot", "nested_wrong_slot"],
)
def test_self_install_request_refuses_fail_closed_boundaries_without_mutating_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str,
) -> None:
    env = _prepare_caller_env(tmp_path, monkeypatch)
    runner = TrustedRunner((sys.executable, "-c", "pass"), str(env.area))
    executed: list[str] = []
    _patch_self_install_driver(monkeypatch, executed)
    prior_id: str | None = None

    if failure_mode == "guarded_corrupt":
        change_authority(
            "project", project="demo", root=env.exec_root, timeout=1,
            verify_capabilities=lambda _d: True,
        )
        (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt guarded queue")
    elif failure_mode == "project_hot_journal":
        change_authority(
            "project", project="demo", root=env.exec_root, timeout=1,
            verify_capabilities=lambda _d: True,
        )
        prior = enqueue(
            RequestSpec("engine", project="demo", cwd=str(env.area), authority="project", repair=True),
            runner=runner,
        )
        prior_id = prior.id
        assert drain(executor=lambda tx: 0) == 0
        with closing(sqlite3.connect(env.exec_root / "queue.sqlite3")) as db, db:
            db.execute(
                "UPDATE requests SET state='interrupted',exit_code=NULL,error='crash' WHERE id=?",
                (prior.id,),
            )
        _seed_hot_journal(env.exec_root / "queue.sqlite3", prior.id)
    elif failure_mode == "live_lock":
        prior = enqueue(RequestSpec("engine", cwd=str(env.area)), runner=runner)
        prior_id = prior.id
        with closing(sqlite3.connect(env.exec_root / "queue.sqlite3")) as db, db:
            db.execute(
                "UPDATE requests SET state='interrupted',started_at=1,finished_at=2,error='crash' WHERE id=?",
                (prior.id,),
            )
    elif failure_mode == "wrong_slot":
        (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt unguarded queue")
        other_slot = env.area / "other-manager" / "versions" / "1.2.3"
        other_slot.mkdir(parents=True)
        monkeypatch.setattr(runtime_identity, "running_application_slot", lambda: other_slot)
    else:
        (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt unguarded queue")
        nested_slot = env.manager_root / "other-manager" / "versions" / "1.2.3"
        nested_slot.mkdir(parents=True)
        monkeypatch.setattr(runtime_identity, "running_application_slot", lambda: nested_slot)

    if failure_mode == "live_lock":
        with OperationLock(env.exec_root / "execution.lock"):
            assert boundary.self_install_request(lambda: pytest.fail("direct apply")) == 1
    else:
        assert boundary.self_install_request(lambda: pytest.fail("direct apply")) == 1

    assert executed == []
    assert not (env.exec_root / continuation.RETAINED_DIRECTORY).exists()
    if prior_id is not None:
        assert status(prior_id).unresolved


def _bootstrap_args(env: SimpleNamespace, command: list[str], **extra: Any) -> argparse.Namespace:
    return argparse.Namespace(
        root=env.manager_root,
        payload=env.payload,
        command=["--", *command],
        repair_update=False,
        install_source=None,
        bootstrap_uv=None,
        recover_adopted=extra.get("recover_adopted"),
        wheel_profile=extra.get("wheel_profile"),
    )


def _patch_bootstrap_dependencies(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import bootstrap_inputs
    import bootstrap_update
    import runtime_install

    monkeypatch.setattr(runtime_install, "_bootstrap_hold_path", lambda: "")
    monkeypatch.setattr(runtime_install, "_source_digest", lambda _p: DIGEST)
    monkeypatch.setattr(runtime_install.engine, "_package_roots", lambda _p: ())
    monkeypatch.setattr(bootstrap_inputs, "_preparation_assets", lambda _p: {})
    monkeypatch.setattr(bootstrap_inputs, "retain", lambda _sel, _root, **_kw: (env.payload, True))
    monkeypatch.setattr(boundary, "_source_key", lambda: "selected:test")
    monkeypatch.setattr(boundary, "request_source_anchor", lambda: str(env.area))
    return bootstrap_update


@pytest.mark.parametrize("condition", ["corrupt_unguarded", "hot_journal_standalone"])
def test_bootstrap_update_manual_continues_while_auto_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    env = _prepare_caller_env(tmp_path, monkeypatch)
    bootstrap_update = _patch_bootstrap_dependencies(env, monkeypatch)
    runner = TrustedRunner((sys.executable, "-c", "pass"), str(env.area))
    snapshot: tuple[bytes, bytes] | None = None
    if condition == "corrupt_unguarded":
        (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt bootstrap queue")
    else:
        change_authority(
            "standalone", root=env.exec_root, timeout=1, verify_capabilities=lambda _d: True,
        )
        prior = enqueue(
            RequestSpec("engine", cwd=str(env.area), authority="standalone", repair=True),
            runner=runner,
        )
        assert drain(executor=lambda tx: 0) == 0
        snapshot = _seed_hot_journal(env.exec_root / "queue.sqlite3", prior.id)

    assert bootstrap_update.execute(
        _bootstrap_args(env, ["update", "--auto", "--detach"]),
        update_driver,
        source_digest=DIGEST,
    ) == 1
    assert not (env.exec_root / continuation.RETAINED_DIRECTORY).exists()

    if snapshot is not None:
        (env.exec_root / "queue.sqlite3").write_bytes(snapshot[0])
        (env.exec_root / "queue.sqlite3-journal").write_bytes(snapshot[1])
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *a, **kw: SimpleNamespace(pid=1))
    monkeypatch.setattr(
        sys.modules["runtime_install"].engine,
        "_package_roots",
        lambda _p: (env.area / "agent-procutil",),
    )
    monkeypatch.setattr(
        sys.modules["runtime_install"].engine,
        "_package_name",
        lambda _p: "agent-procutil",
    )
    assert bootstrap_update.execute(
        _bootstrap_args(env, ["update", "--detach"]),
        update_driver,
        source_digest=DIGEST,
    ) == 0
    if condition == "corrupt_unguarded":
        assert len(list((env.exec_root / continuation.RETAINED_DIRECTORY).glob("queue-*"))) == 1


def test_bootstrap_update_project_authority_and_disallowed_flags_refuse_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _prepare_caller_env(tmp_path, monkeypatch)
    bootstrap_update = _patch_bootstrap_dependencies(env, monkeypatch)

    (env.exec_root / "queue.sqlite3").write_bytes(b"corrupt queue")
    with pytest.raises(ValueError, match="Recovery adoption"):
        bootstrap_update.execute(
            _bootstrap_args(env, ["update", "--detach"], recover_adopted=env.area / "x"),
            update_driver,
            source_digest=DIGEST,
        )
    with pytest.raises(ValueError, match="wheel profile"):
        bootstrap_update.execute(
            _bootstrap_args(env, ["update", "--detach"], wheel_profile=env.area / "p.json"),
            update_driver,
            source_digest=DIGEST,
        )
    assert not (env.exec_root / continuation.RETAINED_DIRECTORY).exists()

    (env.exec_root / "queue.sqlite3").unlink()
    change_authority(
        "project", project="demo", root=env.exec_root, timeout=1,
        verify_capabilities=lambda _d: True,
    )
    prior = enqueue(
        RequestSpec("engine", project="demo", cwd=str(env.area), authority="project", repair=True),
        runner=TrustedRunner((sys.executable, "-c", "pass"), str(env.area)),
    )
    assert drain(executor=lambda tx: 0) == 0
    with closing(sqlite3.connect(env.exec_root / "queue.sqlite3")) as db, db:
        db.execute(
            "UPDATE requests SET state='interrupted',exit_code=NULL,error='crash' WHERE id=?",
            (prior.id,),
        )
    _seed_hot_journal(env.exec_root / "queue.sqlite3", prior.id)
    assert bootstrap_update.execute(
        _bootstrap_args(env, ["update", "--detach"]),
        update_driver,
        source_digest=DIGEST,
    ) == 1
    assert status(prior.id).unresolved
    assert not (env.exec_root / continuation.RETAINED_DIRECTORY).exists()
