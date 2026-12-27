"""Lease cleanup acts only on exact stale writer evidence in disposable profiles."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _footprint_migration_fixtures import isolate_home

from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_lease_cleanup as cleanup
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_copy as copying
from worktree_manager import footprint_migration_monitor as monitor
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_writers as writers

_SCRIPTS = Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "scripts"
_CHILD = (
    "import runpy, os, sys\n"
    "from pathlib import Path\n"
    "hook = runpy.run_path(sys.argv[1])\n"
    "lease, release = hook['_open_writer_lease'](Path(sys.argv[2]))\n"
    "print(lease.name, flush=True)\n"
    "sys.stdin.read()\n"
    "os._exit(0)\n"
)

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="native POSIX evidence")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    return isolate_home(tmp_path, monkeypatch)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")


def test_cleanup_after_exit_preserves_running_and_foreign_leases(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    domain = cleanup._domain()
    if domain is None:
        pytest.skip("boot-domain evidence unavailable")
    folder = follow.writers_folder(home)
    children: list[subprocess.Popen[str]] = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(_SCRIPTS / "hook_runtime.py"), str(folder.parent)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ))
        names = []
        for child in children:
            assert child.stdout is not None
            names.append(child.stdout.readline().strip())
        assert all(names)
        dead, live = (folder / name for name in names)
        assert live.read_text("ascii") == dead.read_text("ascii") == f"v1 {domain}\n"
        children[0].communicate("", timeout=15)
        assert children[0].returncode == 0 and dead.is_file()
        start = int(live.name.split(".", 1)[1])
        reused = folder / f"{children[1].pid}.{start + 13}"
        legacy = folder / f"{children[1].pid}.{start + 17}"
        foreign = folder / f"{children[1].pid}.{start + 19}"
        _write(reused, f"v1 {domain}\n")
        _write(legacy, "")
        _write(foreign, "v1 foreign-domain\n")
        assert migration.main(["leases"]) == 0
        preview = json.loads(capsys.readouterr().out)
        assert {item["name"] for item in preview["leases"]} == {dead.name, reused.name}
        assert dead.is_file() and reused.is_file()
        result = cleanup.cleanup(home, preview["fingerprint"], "fixture")
        assert result["outcome"] == "pruned", result
        assert set(result["removed"]) == {dead.name, reused.name}
        assert not dead.exists() and not reused.exists()
        assert live.is_file() and legacy.is_file() and foreign.is_file()
        assert json.loads(Path(result["receipt"]).read_text("utf-8"))["state"] == "pruned"
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.communicate(timeout=15)


def test_cleanup_refuses_a_replaced_or_unobservable_lease(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cleanup, "_domain", lambda: "fixture")
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: None)
    folder = follow.writers_folder(home)
    name = f"{os.getpid()}.42"
    lease = folder / name
    _write(lease, "v1 fixture\n")
    assert cleanup.cleanup(home, None, None)["reason"] == "no-proven-stale-leases"
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 12)
    preview = cleanup.cleanup(home, None, None)
    replacement = folder / "replacement"
    _write(replacement, "v1 fixture\n")
    replacement.replace(lease)
    result = cleanup.cleanup(home, preview["fingerprint"], "fixture")
    assert result["outcome"] == "refused" and result["reason"] == "lease-inventory-changed"
    assert lease.is_file()


def test_cleanup_receipt_reports_unlink_even_when_directory_sync_fails(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = follow.writers_folder(home)
    lease = directory / f"{os.getpid()}.42"
    monkeypatch.setattr(cleanup, "_domain", lambda: "fixture")
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 12)
    _write(lease, "v1 fixture\n")
    preview = cleanup.cleanup(home, None, None)
    sync_directory = copying._sync_directory

    def fail_lease_sync(path: Path) -> None:
        if path == directory:
            raise OSError("fixture: lease directory synchronization failed")
        sync_directory(path)

    monkeypatch.setattr(copying, "_sync_directory", fail_lease_sync)
    result = cleanup.cleanup(home, preview["fingerprint"], "fixture")
    assert result["outcome"] == "failed"
    assert not lease.exists() and result["removed"] == [lease.name]
    receipt = json.loads(Path(result["receipt"]).read_text("utf-8"))
    assert receipt["state"] == "interrupted" and receipt["removed"] == [lease.name]
    assert Path(receipt["progress"]).read_text("ascii").splitlines() == [lease.name]


def test_cleanup_journals_multiple_batches_without_rewriting_the_inventory(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = follow.writers_folder(home)
    monkeypatch.setattr(cleanup, "_domain", lambda: "fixture")
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 1)
    count = cleanup._SYNC_BATCH * 2 + 1
    names = {f"{os.getpid()}.{start}" for start in range(2, 2 + count)}
    for name in names:
        _write(directory / name, "v1 fixture\n")
    preview = cleanup.cleanup(home, None, None)
    writes: list[str] = []
    write_json = copying.write_json_private

    def observe_receipt(path: Path, payload: Any) -> None:
        if path.name == "receipt.json":
            writes.append(str(payload["state"]))
        write_json(path, payload)

    monkeypatch.setattr(copying, "write_json_private", observe_receipt)
    result = cleanup.cleanup(home, preview["fingerprint"], "fixture")
    assert result["outcome"] == "pruned" and set(result["removed"]) == names
    assert writes == ["prepared", "pruned"]
    receipt = json.loads(Path(result["receipt"]).read_text("utf-8"))
    entries = Path(receipt["progress"]).read_text("ascii").splitlines()
    assert len(entries) == count and set(entries) == names


def test_cleanup_result_keeps_progress_when_final_receipt_cannot_be_written(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease = follow.writers_folder(home) / f"{os.getpid()}.42"
    monkeypatch.setattr(cleanup, "_domain", lambda: "fixture")
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 12)
    _write(lease, "v1 fixture\n")
    preview = cleanup.cleanup(home, None, None)
    write_json = copying.write_json_private

    def fail_final_receipt(path: Path, payload: Any) -> None:
        if path.name == "receipt.json" and payload["state"] == "pruned":
            raise OSError("fixture: cannot persist final receipt")
        write_json(path, payload)

    monkeypatch.setattr(copying, "write_json_private", fail_final_receipt)
    result = cleanup.cleanup(home, preview["fingerprint"], "fixture")
    assert result["outcome"] == "failed" and "cannot persist final receipt" in result["receiptError"]
    assert not lease.exists() and result["removed"] == [lease.name]
    assert json.loads(Path(result["receipt"]).read_text("utf-8"))["state"] == "prepared"
    assert Path(result["progress"]).read_text("ascii").splitlines() == [lease.name]


def test_darwin_routing_identity_matches_census_without_enabling_retirement(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(writers, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="darwin"))
    root = home / ".agent-worktrees"
    routing = root / "status-monitor-routing" / "active.json"
    process = processes.ProcessInfo(
        35036, None, sys.executable, f'"{sys.executable}" -m agent_worktrees status-monitor',
        started=1678901112023000,
    )
    identify = services.state_writers([root])

    def write_route(birth: str) -> None:
        _write(routing, json.dumps({"active": {"pid": process.pid, "process_start_time": birth}}))

    write_route("1678901112:23000")
    census = processes.census([root], enumerator=lambda: [process], writers=identify)
    assert census.holders == (process,)
    write_route("1678901112:23001")
    assert not identify(process)
    write_route("unknown")
    assert identify(process)

    def no_native_effect(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("birth evidence must not authorize Darwin monitor retirement")

    assert monitor.retire([root], [process], terminate=no_native_effect, request=no_native_effect) == [
        {"pid": process.pid, "method": "native-retirement-unqualified", "exited": False},
    ]


def test_darwin_census_brackets_process_info_with_birth_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def ps(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        output = ("111\n222\n" if args[-1] == "pid=" else
                  " 111 1 python -m worktree_manager footprint migrate --plan\n 222 1 stable-command\n")
        return subprocess.CompletedProcess(args, 0, stdout=output)

    times = {111: iter([1000, 1001]), 222: iter([2000, 2000])}
    with monkeypatch.context() as native:
        native.setattr(sys, "platform", "darwin")
        native.setattr(subprocess, "run", ps)
        native.setattr(processes, "start_ticks", lambda pid: next(times[pid]))
        observed = processes._ps_processes()

    assert observed[0].started is None
    assert processes._holds_lease(observed[0], {111: {"1001"}})
    census = processes.census([], enumerator=lambda: observed, leased=lambda: [(111, "1001")])
    assert [holder.pid for holder in census.holders] == [111]
    assert observed[1].started == 2000
    assert not processes._holds_lease(observed[1], {222: {"1999"}})


def test_concurrent_first_hooks_are_visible_to_the_fenced_census(home: Path) -> None:
    folder = follow.writers_folder(home)
    children: list[subprocess.Popen[str]] = []
    try:
        for _ in range(8):
            children.append(subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(_SCRIPTS / "hook_runtime.py"), str(folder.parent)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ))
            follow.writer_leases(home, prune=True)
        pids = {child.pid for child in children}
        for child in children:
            assert child.stdout is not None and child.stdout.readline().split(".", 1)[0] == str(child.pid)
        follow.raise_fence(home, "fixture", 60)
        census = processes.census(
            [], self_pid=os.getpid(), enumerator=lambda: [
                processes.ProcessInfo(pid, None, None, None, processes.start_ticks(pid)) for pid in pids
            ], leased=lambda: follow.writer_leases(home, prune=True),
        )
        assert {process.pid for process in census.holders} == pids
        assert folder.stat().st_mode & 0o077 == 0
    finally:
        follow.lower_fence(home, "fixture")
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.communicate(timeout=15)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native Darwin process observation")
def test_darwin_hook_lease_matches_native_migration_birth_and_census(home: Path) -> None:
    folder = follow.writers_folder(home)
    with subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(_SCRIPTS / "hook_runtime.py"), str(folder.parent)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert child.stdout is not None
            pid, start = child.stdout.readline().strip().split(".")
            native = processes.start_ticks(child.pid)
            assert native is not None
            actual = next(process for process in processes.enumerate_processes() if process.pid == child.pid)
            assert (int(pid), int(start)) == (child.pid, native)
            assert actual.started == native
            assert follow.started_token(child.pid) == start
            assert not processes._holds_lease(actual, {child.pid: {str(native + 1)}})
        finally:
            child.terminate()
            child.communicate(timeout=15)
