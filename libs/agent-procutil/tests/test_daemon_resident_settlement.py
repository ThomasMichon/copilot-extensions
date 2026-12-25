"""Collection settles only the control record of an exited finished resident."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import NoReturn
from unittest.mock import Mock

import pytest

from agent_procutil import _daemon_instance_store as store
from agent_procutil.daemon_instances import (
    DaemonInstanceReceipt,
    DaemonInstanceSpec,
    InstanceCleanupResult,
)


@pytest.fixture
def instance_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = tmp_path / "registry"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_INSTANCE", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(root))
    monkeypatch.setattr(store, "_ensure_monitor", lambda: None)
    monkeypatch.setattr(store, "_admitted", None)
    return root, runtime


def _process_state(state: str) -> object:
    return lambda *_args: state


def _finished_resident(
    runtime: Path, **fields: str,
) -> tuple[DaemonInstanceReceipt, Path]:
    receipt = store.reserve(DaemonInstanceSpec("resident", runtime, Path(__file__).resolve()))
    store.bind_process(receipt, os.getpid())
    artifact = runtime / "resident-artifact"
    artifact.write_text("retain")
    store.add_artifact(receipt, artifact)
    with store._locked(receipt) as path:
        row = store._read(path)
        row.update({"pid": "4321", "birth": "fixture", "state": "finished", **fields})
        store._write(path, row)
    return receipt, artifact


def test_reconcile_settles_only_control_record_of_exited_finished_resident(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_store
    receipt, artifact = _finished_resident(runtime)

    def refuse_stop(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("resident stop")

    monkeypatch.setattr(store, "stop_identity", refuse_stop)
    monkeypatch.setattr(store, "identity_state", _process_state("matching"))
    assert [(r.status, r.reason) for r in store.reconcile(root, 128, 5)] == [
        ("live", "resident-finished-running"),
    ]
    monkeypatch.setattr(store, "identity_state", _process_state("reused"))
    assert store.reconcile(root, 128, 5)[0].reason == "process-reused"
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    result = store.reconcile(root, 128, 5)[0]
    assert (result.status, result.reason, result.removed) == (
        "settled", "resident-finished-exit-observed", (),
    )
    assert not receipt.record_path.exists()
    assert artifact.read_text() == "retain"


@pytest.mark.parametrize("fields", [
    {"state": "running"}, {"protected": "1"}, {"spawn_failure": "exit-unconfirmed"},
])
def test_reconcile_keeps_other_resident_production_records(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fields: dict[str, str],
) -> None:
    root, runtime = instance_store
    receipt, _ = _finished_resident(runtime, **fields)
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    assert all(row.status != "settled" for row in store.reconcile(root, 128, 5))
    assert receipt.record_path.exists()


def test_reconcile_holds_finished_resident_until_supervised_tree_settles(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_store
    receipt, _ = _finished_resident(
        runtime, supervisor_pid="4322", supervisor_birth="supervisor",
    )
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    assert store.reconcile(root, 128, 5)[0].reason == "descendant-settlement-unconfirmed"
    witness = receipt.record_path.with_suffix(".settled")
    store._write(witness, {**store._read(receipt.record_path), "tree_settled": "1"})
    result = store.reconcile(root, 128, 5)[0]
    assert (result.status, result.removed) == ("settled", (str(witness),))
    assert not receipt.record_path.exists() and not witness.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows staging-file sharing")
def test_reconcile_deadline_bounds_tree_settlement_publication(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_io as record_io

    root, runtime = instance_store
    receipt, _ = _finished_resident(
        runtime, supervisor_pid="4322", supervisor_birth="supervisor",
    )
    witness = receipt.record_path.with_suffix(".settled")
    store._write(witness, {**store._read(receipt.record_path), "tree_settled": "1"})
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    replace = record_io._replace_snapshot

    def held(
        staging: Path, target: Path, *, remaining: Callable[[], float] | None = None,
    ) -> None:
        if target == receipt.record_path:
            with staging.open("rb"):
                replace(staging, target, remaining=remaining)
        else:
            replace(staging, target, remaining=remaining)

    monkeypatch.setattr(record_io, "_replace_snapshot", held)
    started = time.monotonic()
    result = store.reconcile(root, 128, .1)
    assert time.monotonic() - started < 1
    assert (result[0].status, result[0].reason) == ("held", "TimeoutError")
    assert receipt.record_path.exists() and witness.exists()
    assert store._read(receipt.record_path).get("tree_settled") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows staging-file sharing")
def test_reconcile_deadline_bounds_cleanup_record_publication(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_io as record_io

    root, runtime = instance_store
    receipt = store.reserve(DaemonInstanceSpec(
        "expired", runtime, Path(__file__).resolve(), purpose="unattended-test",
    ))
    with store._locked(receipt) as path:
        record = store._read(path)
        record.update(pid="4321", birth="fixture", state="running")
        store._write(path, record)
    wall_clock = store._wall_clock
    monkeypatch.setattr(store, "_wall_clock", lambda: wall_clock() + 20000)
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    replace = record_io._replace_snapshot

    def held(
        staging: Path, target: Path, *, remaining: Callable[[], float] | None = None,
    ) -> None:
        if target == receipt.record_path:
            with staging.open("rb"):
                replace(staging, target, remaining=remaining)
        else:
            replace(staging, target, remaining=remaining)

    monkeypatch.setattr(record_io, "_replace_snapshot", held)
    started = time.monotonic()
    result = store.reconcile(root, 128, .1)
    assert time.monotonic() - started < 1
    assert (result[0].status, result[0].reason) == ("held", "TimeoutError")
    assert store._read(receipt.record_path)["state"] == "running"


def test_reconcile_retries_after_interruption_following_witness_removal(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_store
    receipt, _ = _finished_resident(
        runtime, supervisor_pid="4322", supervisor_birth="supervisor",
    )
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    witness = receipt.record_path.with_suffix(".settled")
    store._write(witness, {**store._read(receipt.record_path), "tree_settled": "1"})
    original_unlink = Path.unlink

    def interrupted_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == receipt.record_path:
            raise OSError("interrupted")
        original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", interrupted_unlink)
    try:
        first = store.reconcile(root, 128, 5)
    except OSError:
        first = []
    assert all(row.status != "settled" for row in first)
    assert not witness.exists()
    assert store._read(receipt.record_path)["tree_settled"] == "1"
    monkeypatch.setattr(Path, "unlink", original_unlink)
    result = store.reconcile(root, 128, 5)[0]
    assert (result.status, result.reason) == ("settled", "resident-finished-exit-observed")
    assert not receipt.record_path.exists()


def test_reconcile_holds_finished_resident_with_incomplete_supervisor_identity(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_store
    receipt, _ = _finished_resident(runtime, supervisor_pid="4322")
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    result = store.reconcile(root, 128, 5)[0]
    assert (result.status, result.reason) == ("held", "supervisor-identity-incomplete")
    assert receipt.record_path.exists()


def test_explicit_resident_cleanup_is_not_restricted_to_collection(
    instance_store: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, runtime = instance_store
    receipt, _ = _finished_resident(runtime)
    monkeypatch.setattr(store, "identity_state", _process_state("dead"))
    assert store.cleanup(receipt, _collection=True).status == "settled"
    receipt, _ = _finished_resident(runtime, state="running")
    assert store.cleanup(receipt, _collection=True).reason == "resident-production"
    assert store.cleanup(receipt).status == "settled"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux CLI owner")
def test_cli_collection_cleanup_forwards_collection_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_cli as cli

    receipt = DaemonInstanceReceipt("a" * 32, tmp_path)
    cleanup = Mock(return_value=InstanceCleanupResult(receipt.instance_id, "settled", "collected"))
    monkeypatch.setattr(store, "cleanup", cleanup)
    assert cli.main([
        "cleanup", str(receipt.record_path), "5", "--no-terminate", "--collection",
    ]) == 0
    cleanup.assert_called_once_with(
        receipt, stop_timeout=5, terminate=False, runtime_root=None, _collection=True,
    )


@pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("COPILOT_EXTENSIONS_TEST_CONTAINED") != "1",
    reason="actual Bash collection requires canonical Linux containment",
)
def test_bash_collection_settles_only_exited_finished_resident_record(
    instance_store: tuple[Path, Path],
) -> None:
    import agent_procutil
    from agent_procutil._daemon_instance_identity import birth_identity

    root, runtime = instance_store
    interpreter = runtime.parent / "fixture-python"
    interpreter.write_text(
        f'#!/bin/bash\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8",
    )
    interpreter.chmod(0o700)
    exited = subprocess.Popen(["true"])
    exited.wait()
    finished, artifact = _finished_resident(runtime, pid=str(exited.pid), birth="exited")
    live, _ = _finished_resident(
        runtime, pid=str(os.getpid()), birth=birth_identity(os.getpid()),
    )
    live_row = live.record_path.read_bytes()
    helper = Path(agent_procutil.__file__).parent / "daemon_instances.sh"
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; reconcile_daemon_instances 128 5 "$2"',
         "collection-test", str(helper), str(root)],
        env={**os.environ, "COPILOT_EXTENSIONS_DAEMON_PYTHON": str(interpreter)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert f"settled\tresident-finished-exit-observed\t{finished.instance_id}" in result.stdout
    assert not finished.record_path.exists()
    assert artifact.read_text() == "retain"
    assert live.record_path.read_bytes() == live_row
