"""Safety, election, deadline, ID-parsing, and restart regression tests for terminal-control-v1."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any


def _make_mock_sock(path: Path) -> None:
    if os.path.lexists(path):
        path.unlink()
    if os.name == "nt":
        path.write_text("", encoding="utf-8")
        return
    af_unix = int(getattr(socket, "AF_UNIX"))
    srv = socket.socket(af_unix, socket.SOCK_STREAM)
    prev = os.getcwd()
    try:
        os.chdir(path.parent)
        srv.bind(path.name)
    finally:
        os.chdir(prev)
        srv.close()

import pytest

from agent_worktrees import __main__ as main_mod
from agent_worktrees import terminal_control
from agent_worktrees.terminal_control_state import (
    ReceiptStoreUnavailable,
    TerminalControlStateStore,
)
from agent_worktrees.worktrees_runtime import WorktreesRuntime


class _BlockingFakeBackend:
    def __init__(self, *, entered: threading.Event, release: threading.Event) -> None:
        self._entered = entered
        self._release = release
        self.panes: list[terminal_control.TerminalPane] = [
            terminal_control.TerminalPane(
                pane_id=10, tab_id=1, window_id=0, title="p10", tab_title="p10",
                cwd="/tmp", is_active=True, workspace="default", worktree_id="wt-one-1111",
            ),
            terminal_control.TerminalPane(
                pane_id=20, tab_id=2, window_id=0, title="p20", tab_title="p20",
                cwd="/tmp", is_active=False, workspace="default", worktree_id="wt-two-2222",
            ),
        ]
        self.opened: list[dict[str, Any]] = []
        self.closed: list[int] = []

    @property
    def name(self) -> str:
        return "fake"

    def is_available(self) -> bool:
        return True

    def executable_path(self) -> str | None:
        return "/usr/bin/fake"

    def incarnation(self) -> str | None:
        return "fake-inc-1"

    def list_panes(self, *, timeout_s: float | None = None) -> list[terminal_control.TerminalPane]:
        return list(self.panes)

    def open_pane(self, **kwargs: Any) -> dict[str, Any]:
        self._entered.set()
        self._release.wait(timeout=5.0)
        pid = 100 + len(self.opened)
        self.opened.append(dict(kwargs))
        self.panes.append(
            terminal_control.TerminalPane(
                pane_id=pid, tab_id=pid, window_id=0, title="open", tab_title=str(kwargs.get("tab_title") or "open"),
                cwd=str(kwargs.get("cwd") or "/tmp"), is_active=False, workspace="default",
            )
        )
        return {"pane_id": pid, "tab_id": pid, "window_id": 0, "title_applied": True, "_incarnation": "fake-inc-1"}

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        pass

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        self._entered.set()
        self._release.wait(timeout=5.0)
        self.closed.append(pane_id)
        self.panes = [p for p in self.panes if p.pane_id != pane_id]

    def set_tab_title(self, pane_id: int, title: str, *, expected_incarnation: str | None = None) -> None:
        pass


def test_terminal_cold_entry_skips_cluster_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cluster_calls: list[str] = []
    monkeypatch.setattr(main_mod, "_ensure_cluster_loaded", lambda: cluster_calls.append("loaded"))
    monkeypatch.setattr(main_mod, "_safe_cwd", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "_resolve_active_project", lambda _override: (None, None))
    monkeypatch.setattr(
        terminal_control,
        "call_terminal_control",
        lambda payload, **kw: {"ok": True, "contract_version": 1, "backend": "wezterm", "panes": []},
    )
    rc = main_mod.main(["terminal", "--json", "list"])
    assert rc == 0
    assert cluster_calls == []


def test_displaced_writer_election_blocks_terminal_control(tmp_path: Path) -> None:
    read_ok = {"val": True}
    writer_elected = {"val": True}
    wt_rt = WorktreesRuntime(
        tmp_path / "worktrees.sqlite3",
        admitted=lambda: read_ok["val"],
        elected=lambda: writer_elected["val"],
    )
    wt_rt.terminal_control.activate()
    ok = wt_rt.terminal_control.handle({"contract_version": 1, "op": "capabilities"})
    assert ok["ok"] is True

    # Handover keeps read_admitted() True after route replacement while writer election becomes False
    writer_elected["val"] = False
    refused = wt_rt.terminal_control.handle({"contract_version": 1, "op": "capabilities"})
    assert refused["ok"] is False
    assert refused["error"]["code"] == "unavailable"


def test_canonical_worktree_id_formats_and_mux_prefix() -> None:
    cases = [
        ("[WIN] widget-abcd", "widget-abcd"),
        ("[WIN] widget-abcd-k", "widget-abcd-k"),
        ("[WIN] gentle-silver-fox-abcd", "gentle-silver-fox-abcd"),
        ("[WIN] gentle-silver-fox-abcd-k", "gentle-silver-fox-abcd-k"),
        ("[LIN] host-linux-20261211-120000-abcd", "host-linux-20261211-120000-abcd"),
        ("[LIN] host-linux-20261211-120000-abcd-k", "host-linux-20261211-120000-abcd-k"),
        ("wt-gentle-silver-fox-abcd", "gentle-silver-fox-abcd"),
        ("wt-calm-otter-1a2b-k", "calm-otter-1a2b-k"),
    ]
    for title, expected in cases:
        assert terminal_control.infer_worktree_id(tab_title=title) == expected


def test_wezterm_refreshes_stale_unix_socket_across_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    old_sock = wez_dir / "gui-sock-1001"
    new_sock = wez_dir / "gui-sock-2002"
    _make_mock_sock(old_sock)
    _make_mock_sock(new_sock)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    seen_socks: list[str | None] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None
        seen_socks.append(sock)
        if sock is None or Path(sock).name == "gui-sock-1001":
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        return subprocess.CompletedProcess(
            argv, 0, json.dumps([{"pane_id": 7, "tab_id": 1, "window_id": 0, "title": "sh", "tab_title": "sh"}]), "",
        )

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(old_sock))
    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=runner)

    # First call hits dead inherited socket, marks it dead, discovers new_sock, and succeeds
    panes = backend.list_panes()
    assert [p.pane_id for p in panes] == [7]
    assert seen_socks[-1] == str(new_sock.resolve())
    assert backend.incarnation() is not None
    assert str(new_sock.resolve()) in str(backend.incarnation())

    # Unlinked inherited socket refreshes immediately on the first attempt
    old_sock.unlink()
    backend2 = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=runner)
    panes2 = backend2.list_panes()
    assert [p.pane_id for p in panes2] == [7]
    assert backend2.incarnation() == backend.incarnation()


def test_sqlite_receipt_lock_respects_operation_deadline(tmp_path: Path) -> None:
    db_path = tmp_path / "terminal-control-state.sqlite3"
    store = TerminalControlStateStore(db_path)
    won, _ = store.claim_key("open:init", request_fingerprint={"a": 1})
    assert won is True
    store.finalize_key("open:init", status="resolved", payload={"result": {"ok": True}})

    # Hold an exclusive write lock from a second connection
    locker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        start = time.monotonic()
        with pytest.raises(ReceiptStoreUnavailable):
            store.claim_key(
                "open:contended",
                request_fingerprint={"a": 2},
                deadline=time.monotonic() + 0.15,
            )
        elapsed = time.monotonic() - start
        assert elapsed < 1.5
    finally:
        locker.rollback()
        locker.close()


def test_close_tombstones_never_expire_or_evict_in_sqlite_or_memory(tmp_path: Path) -> None:
    # SQLite store: close tombstone survives TTL expiry and max_receipts cap
    store = TerminalControlStateStore(tmp_path / "state.sqlite3", receipt_ttl_s=1.0, max_receipts=1)
    assert store.claim_key("close:ck-1", request_fingerprint={"pane_id": None, "worktree_id": "wt-a"}, now_wall=10.0) == (True, None)
    store.finalize_key(
        "close:ck-1",
        status="resolved",
        payload={"result": {"ok": True, "pane_id": 10}, "request_fingerprint": {"pane_id": None, "worktree_id": "wt-a"}},
        now_wall=10.0,
    )
    # Trigger TTL cleanup and cap eviction via later open keys far in the future
    for idx in range(3):
        key = f"open:ok-{idx}"
        assert store.claim_key(key, request_fingerprint={"i": idx}, now_wall=1000.0 + idx) == (True, None)
        store.finalize_key(key, status="resolved", payload={"result": {"ok": True}}, now_wall=1000.0 + idx)

    won_again, rec = store.claim_key(
        "close:ck-1",
        request_fingerprint={"pane_id": None, "worktree_id": "wt-a"},
        now_wall=5000.0,
    )
    assert won_again is False
    assert rec is not None
    assert rec["status"] == "resolved"
    assert rec["result"]["pane_id"] == 10

    # In-memory pruning also preserves close tombstones
    rt = terminal_control.TerminalControlRuntime(backend=_BlockingFakeBackend(entered=threading.Event(), release=threading.Event()))
    rt._receipts["close:mem-1"] = {"ts": 1.0, "status": "resolved", "result": {"ok": True, "pane_id": 10}}
    rt._receipts["open:mem-1"] = {"ts": 1.0, "status": "resolved", "result": {"ok": True, "pane_id": 11}}
    rt._prune_memory_receipts_locked(now_wall=10000.0)
    assert "close:mem-1" in rt._receipts
    assert "open:mem-1" not in rt._receipts


def test_operation_key_request_mismatch_rejected_inflight_and_persisted(tmp_path: Path) -> None:
    # 1. Concurrent close with mismatched pane_id is rejected immediately without coalescing
    entered = threading.Event()
    release = threading.Event()
    backend = _BlockingFakeBackend(entered=entered, release=release)
    rt = terminal_control.TerminalControlRuntime(backend=backend, state_path=tmp_path / "state.sqlite3")
    rt.activate()

    first_res: dict[str, Any] = {}
    t = threading.Thread(
        target=lambda: first_res.update(
            rt.handle({"contract_version": 1, "op": "close", "pane_id": 10, "operation_key": "shared-close"})
        )
    )
    t.start()
    assert entered.wait(timeout=2.0)

    mismatch_close = rt.handle({"contract_version": 1, "op": "close", "pane_id": 20, "operation_key": "shared-close"})
    assert mismatch_close["ok"] is False
    assert mismatch_close["error"]["code"] == "invalid-request"

    release.set()
    t.join(timeout=2.0)
    assert first_res["ok"] is True
    assert [p.pane_id for p in backend.list_panes()] == [20]

    # 2. Concurrent open AND persisted open replay both reject changed argv/destination
    open_entered = threading.Event()
    open_release = threading.Event()
    open_backend = _BlockingFakeBackend(entered=open_entered, release=open_release)
    rt_open = terminal_control.TerminalControlRuntime(backend=open_backend, state_path=tmp_path / "open.sqlite3")
    rt_open.activate()

    open_first: dict[str, Any] = {}
    t2 = threading.Thread(
        target=lambda: open_first.update(
            rt_open.handle({
                "contract_version": 1, "op": "open", "argv": ["echo", "a"], "operation_key": "shared-open",
            })
        )
    )
    t2.start()
    assert open_entered.wait(timeout=2.0)

    mismatch_inflight_open = rt_open.handle({
        "contract_version": 1, "op": "open", "argv": ["echo", "b"], "operation_key": "shared-open",
    })
    assert mismatch_inflight_open["ok"] is False
    assert mismatch_inflight_open["error"]["code"] == "invalid-request"

    open_release.set()
    t2.join(timeout=2.0)
    assert open_first["ok"] is True

    # Persisted replay on a second runtime also rejects changed argv
    rt_open2 = terminal_control.TerminalControlRuntime(backend=open_backend, state_path=tmp_path / "open.sqlite3")
    rt_open2.activate()
    mismatch_persisted_open = rt_open2.handle({
        "contract_version": 1, "op": "open", "argv": ["echo", "b"], "operation_key": "shared-open",
    })
    assert mismatch_persisted_open["ok"] is False
    assert mismatch_persisted_open["error"]["code"] == "invalid-request"


def test_close_budget_exhaustion_refuses_mutation_after_slow_lookup() -> None:
    class _SlowLookupBackend(_BlockingFakeBackend):
        def list_panes(self, *, timeout_s: float | None = None) -> list[terminal_control.TerminalPane]:
            time.sleep(0.22)
            return list(self.panes)

        def close_pane(
            self,
            pane_id: int,
            *,
            timeout_s: float | None = None,
            expected_incarnation: str | None = None,
        ) -> None:
            self.closed.append(pane_id)

    backend = _SlowLookupBackend(entered=threading.Event(), release=threading.Event())
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()
    res = rt.handle({
        "contract_version": 1,
        "op": "close",
        "worktree_id": "wt-one-1111",
        "timeout_s": 0.25,
    })
    assert res["ok"] is False
    assert res["error"]["code"] == "timeout"
    assert backend.closed == []


def test_two_mux_pane_not_found_never_blacklists_or_replays_kill_on_other_mux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    mux1 = wez_dir / "gui-sock-1111"
    mux2 = wez_dir / "gui-sock-2222"
    _make_mock_sock(mux1)
    _make_mock_sock(mux2)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    kill_targets: list[tuple[str | None, list[str]]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else os.environ.get("WEZTERM_UNIX_SOCKET")
        if "kill-pane" in argv:
            kill_targets.append((sock, list(argv)))
            return subprocess.CompletedProcess(argv, 1, "", "pane id 42 is not valid")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    import os

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(mux1))
    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=runner)
    inc_before = backend.incarnation()
    with pytest.raises(terminal_control.TerminalControlError) as exc_info:
        backend.close_pane(42)
    assert exc_info.value.code == "command-failed"
    assert len(kill_targets) == 1
    assert kill_targets[0][0] == str(mux1)
    assert backend.incarnation() == inc_before


def test_finalize_persistence_failure_reports_error_and_preserves_pane_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FastBackend(_BlockingFakeBackend):
        def open_pane(self, **kwargs: Any) -> dict[str, Any]:
            pid = 77
            self.opened.append(dict(kwargs))
            return {"pane_id": pid, "tab_id": 7, "window_id": 0, "title_applied": True}

        def close_pane(
            self,
            pane_id: int,
            *,
            timeout_s: float | None = None,
            expected_incarnation: str | None = None,
        ) -> None:
            self.closed.append(pane_id)

    backend = _FastBackend(entered=threading.Event(), release=threading.Event())
    rt = terminal_control.TerminalControlRuntime(backend=backend, state_path=tmp_path / "state.sqlite3")
    rt.activate()

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise ReceiptStoreUnavailable("simulated sqlite write error")

    monkeypatch.setattr(rt._state_store, "finalize_key", _boom)

    open_res = rt.handle({
        "contract_version": 1,
        "op": "open",
        "argv": ["echo", "hi"],
        "operation_key": "persist-fail-open",
    })
    assert open_res["ok"] is False
    assert open_res["error"]["code"] == "receipt-persistence-failed"
    assert open_res["pane_id"] == 77
    assert open_res["operation_key"] == "persist-fail-open"

    close_res = rt.handle({
        "contract_version": 1,
        "op": "close",
        "pane_id": 10,
        "operation_key": "persist-fail-close",
    })
    assert close_res["ok"] is False
    assert close_res["error"]["code"] == "receipt-persistence-failed"
    assert close_res["pane_id"] == 10
    assert close_res["operation_key"] == "persist-fail-close"


def test_open_replay_rejects_mux_switch_during_list_and_pins_post_spawn_and_retry_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    mux_a = wez_dir / "gui-sock-a"
    mux_b = wez_dir / "gui-sock-b"
    _make_mock_sock(mux_a)
    _make_mock_sock(mux_b)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    # 1. Spawn never auto-replays on broken pipe (prevents duplicate pane on mux B)
    spawn_calls: list[str | None] = []

    def broken_spawn_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None
        spawn_calls.append(sock)
        return subprocess.CompletedProcess(argv, 1, "", "broken pipe")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(mux_a))
    b_spawn = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=broken_spawn_runner)
    with pytest.raises(terminal_control.TerminalControlError):
        b_spawn.open_pane(argv=["echo", "hi"], window_id=1)
    assert len(spawn_calls) == 1

    # 2. Post-spawn set-tab-title & list stay pinned to mux A even if mux A dies after spawn
    seen_post_spawn: list[tuple[list[str], str | None]] = []

    def post_spawn_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None
        seen_post_spawn.append((list(argv), sock))
        if "spawn" in argv:
            return subprocess.CompletedProcess(argv, 0, "42\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "connection refused")

    b_pin = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=post_spawn_runner)
    inc_a = b_pin.incarnation()
    rt_pin = terminal_control.TerminalControlRuntime(backend=b_pin, state_path=tmp_path / "pin.sqlite3")
    rt_pin.activate()
    opened_a = rt_pin.handle({
        "contract_version": 1, "op": "open", "argv": ["echo"], "tab_title": "title-a", "operation_key": "pin-1",
    })
    assert opened_a["ok"] is True
    assert opened_a["pane_id"] == 42
    assert opened_a["title_applied"] is False
    # Every call (spawn, set-tab-title, list) stayed pinned to mux A and never touched mux B
    assert all(sock == str(mux_a.resolve()) for _, sock in seen_post_spawn)

    # 3. Replay detects mux switch during list_panes() and returns stale-receipt even if mux B has pane 42
    def switch_on_list_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None
        if sock is None or Path(sock).name == "gui-sock-a":
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        return subprocess.CompletedProcess(
            argv, 0, json.dumps([{"pane_id": 42, "tab_id": 1, "window_id": 0, "title": "other", "tab_title": "other"}]), "",
        )

    b_switch = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=switch_on_list_runner)
    assert b_switch.incarnation() == inc_a
    rt_switch = terminal_control.TerminalControlRuntime(backend=b_switch, state_path=tmp_path / "pin.sqlite3")
    rt_switch.activate()
    replay_switched = rt_switch.handle({
        "contract_version": 1, "op": "open", "argv": ["echo"], "tab_title": "title-a", "operation_key": "pin-1",
    })
    assert replay_switched["ok"] is False
    assert replay_switched["error"]["code"] == "stale-receipt"

    # 4. Read-only list retry uses only remaining budget (never full original timeout)
    seen_timeouts: list[float] = []

    def slow_fail_then_ok_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(float(kwargs["timeout"]))
        if len(seen_timeouts) == 1:
            time.sleep(0.12)
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    b_budget = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=slow_fail_then_ok_runner)
    b_budget.list_panes(timeout_s=0.35)
    assert len(seen_timeouts) == 2
    assert seen_timeouts[1] < seen_timeouts[0] - 0.08


def test_pane_mutations_fail_closed_if_lookup_mux_disappears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    mux_a = wez_dir / "gui-sock-a"
    mux_b = wez_dir / "gui-sock-b"
    _make_mock_sock(mux_a)
    _make_mock_sock(mux_b)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    mutated: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "list" in argv:
            # Simulate mux A disappearing immediately after target lookup returns pane 42
            if mux_a.exists():
                mux_a.unlink()
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps([{"pane_id": 42, "tab_id": 1, "window_id": 0, "title": "sh", "tab_title": "[WIN] calm-otter-1a2b"}]),
                "",
            )
        mutated.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(mux_a))
    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=runner)
    inc_a = backend.incarnation()
    assert inc_a is not None

    # After mux A disappears, direct close/focus/set_tab_title bound to inc_a fail closed without touching mux B
    mux_a.unlink()
    with pytest.raises(terminal_control.TerminalControlError) as exc1:
        backend.close_pane(42, expected_incarnation=inc_a)
    assert exc1.value.code == "unavailable"
    with pytest.raises(terminal_control.TerminalControlError) as exc2:
        backend.focus_pane(42, expected_incarnation=inc_a)
    assert exc2.value.code == "unavailable"
    with pytest.raises(terminal_control.TerminalControlError) as exc3:
        backend.set_tab_title(42, "new", expected_incarnation=inc_a)
    assert exc3.value.code == "unavailable"
    # End-to-end through TerminalControlRuntime.handle(): mux A disappears during/after list_panes(),
    # so close/focus/set_title refuse instead of killing/focusing/renaming pane 42 on mux B!
    _make_mock_sock(mux_a)
    rt = terminal_control.TerminalControlRuntime(backend=backend)
    rt.activate()
    for req in (
        {"contract_version": 1, "op": "close", "worktree_id": "calm-otter-1a2b"},
        {"contract_version": 1, "op": "focus", "worktree_id": "calm-otter-1a2b"},
        {"contract_version": 1, "op": "set_title", "worktree_id": "calm-otter-1a2b", "title": "new"},
    ):
        _make_mock_sock(mux_a)
        res = rt.handle(req)
        assert res["ok"] is False
        assert res["error"]["code"] == "unavailable"
    assert mutated == []

    # With multiple sockets and no WEZTERM_UNIX_SOCKET, open_pane skips unpinned post-spawn follow-ups
    _make_mock_sock(mux_a)
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    follow_calls: list[list[str]] = []

    def multi_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        follow_calls.append(list(argv))
        if "spawn" in argv:
            return subprocess.CompletedProcess(argv, 0, "77\n", "")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    b_multi = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=multi_runner)
    opened_unpinned = b_multi.open_pane(argv=["echo"], tab_title="unpinned-title")
    assert opened_unpinned["pane_id"] == 77
    assert opened_unpinned["title_applied"] is False
    assert "unpinned" in str(opened_unpinned.get("title_error") or "")
    assert len(follow_calls) == 1

    # Unpinned keyed open preserves incarnation=None even if another mux becomes discoverable afterward
    rt_unpinned = terminal_control.TerminalControlRuntime(backend=b_multi, state_path=tmp_path / "unpinned.sqlite3")
    rt_unpinned.activate()
    unpinned_open = rt_unpinned.handle({
        "contract_version": 1, "op": "open", "argv": ["echo"], "operation_key": "unpinned-k1",
    })
    assert unpinned_open["ok"] is True
    # Remove mux_a so only mux_b is discoverable, then replay: must fail closed with stale-receipt
    mux_a.unlink()
    replay_after_unpinned = rt_unpinned.handle({
        "contract_version": 1, "op": "open", "argv": ["echo"], "operation_key": "unpinned-k1",
    })
    assert replay_after_unpinned["ok"] is False
    assert replay_after_unpinned["error"]["code"] == "stale-receipt"

    # With multiple sockets and no WEZTERM_UNIX_SOCKET, worktree_id mutations fail closed (unbound lookup_inc=None)
    _make_mock_sock(mux_a)
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    multi_mutated: list[list[str]] = []

    def multi_lookup_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "list" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps([{"pane_id": 42, "tab_id": 1, "window_id": 0, "title": "sh", "tab_title": "[WIN] calm-otter-1a2b"}]),
                "",
            )
        multi_mutated.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    rt_multi = terminal_control.TerminalControlRuntime(
        backend=terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=multi_lookup_runner),
    )
    rt_multi.activate()
    for req in (
        {"contract_version": 1, "op": "close", "worktree_id": "calm-otter-1a2b"},
        {"contract_version": 1, "op": "focus", "worktree_id": "calm-otter-1a2b"},
        {"contract_version": 1, "op": "set_title", "worktree_id": "calm-otter-1a2b", "title": "new"},
    ):
        res_multi = rt_multi.handle(req)
        assert res_multi["ok"] is False
        assert res_multi["error"]["code"] == "unavailable"
    assert multi_mutated == []

    # Resident backend strips inherited WEZTERM_PANE while --direct (strip_pane_hint=False) preserves it
    import os as _os_env

    monkeypatch.setenv("WEZTERM_PANE", "99")
    seen_pane_envs: list[str | None] = []

    def pane_env_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        seen_pane_envs.append(env.get("WEZTERM_PANE") if isinstance(env, dict) else _os_env.environ.get("WEZTERM_PANE"))
        return subprocess.CompletedProcess(argv, 0, "88\n", "")

    b_res = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=pane_env_runner, strip_pane_hint=True)
    b_res.open_pane(argv=["echo"])
    b_dir = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=pane_env_runner, strip_pane_hint=False)
    b_dir.open_pane(argv=["echo"])
    assert _os_env.environ.get("WEZTERM_PANE") == "99"
    assert seen_pane_envs == [None, "99"]


def test_wezterm_open_pane_cold_starts_past_dead_leftover_gui_sock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wez_dir = tmp_path / "xdg" / "wezterm"
    wez_dir.mkdir(parents=True)
    dead_sock = wez_dir / "gui-sock-47632"
    live_sock = wez_dir / "gui-sock-51234"
    _make_mock_sock(dead_sock)
    fake_bin = tmp_path / "wezterm"
    fake_bin.write_text("stub", encoding="utf-8")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)

    calls: list[tuple[list[str], str | None]] = []

    def cold_start_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        sock = env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None
        calls.append((list(argv), sock))
        if sock == str(dead_sock.resolve()):
            return subprocess.CompletedProcess(argv, 1, "", "failed to connect to Socket")
        if "spawn" in argv:
            _make_mock_sock(live_sock)
            return subprocess.CompletedProcess(argv, 0, "12\n", "")
        if "set-tab-title" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "list" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps([{"pane_id": 12, "tab_id": 3, "window_id": 1, "title": "sh", "tab_title": "[win] wt-1"}]),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    backend = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=cold_start_runner)
    res = backend.open_pane(argv=["echo", "hi"], tab_title="[win] wt-1")
    assert res["pane_id"] == 12
    # Unpinned cold-start spawn must stay unpinned (never post-pinned to a concurrently appearing GUI socket).
    assert res["title_applied"] is False
    assert res.get("_incarnation") is None
    # First spawn hit dead_sock; retry ran with WEZTERM_UNIX_SOCKET unset; no unpinned set-tab-title ran.
    spawn_socks = [sock for argv, sock in calls if "spawn" in argv]
    assert spawn_socks == [str(dead_sock.resolve()), None]
    assert [argv for argv, _ in calls if "set-tab-title" in argv] == []
    # Because live_sock appeared as a replacement, dead_sock stays excluded and subsequent calls pin to live_sock.
    live_inc = backend.incarnation()
    assert live_inc is not None and "gui-sock-51234" in live_inc

    # Native/domain fallback spawn with an unrelated GUI socket appearing concurrently stays unpinned
    # and never renames panes on the concurrent GUI.
    live_sock.unlink()
    dead_sock.unlink()
    concurrent_sock = wez_dir / "gui-sock-99900"
    native_calls: list[list[str]] = []

    def native_fallback_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        native_calls.append(list(argv))
        if "spawn" in argv:
            _make_mock_sock(concurrent_sock)
            return subprocess.CompletedProcess(argv, 0, "5\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    b_native = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=native_fallback_runner)
    res_native = b_native.open_pane(argv=["echo", "native"], tab_title="should-not-touch-concurrent-gui")
    assert res_native["pane_id"] == 5
    assert res_native.get("_incarnation") is None
    assert res_native["title_applied"] is False
    assert len(native_calls) == 1
    concurrent_sock.unlink()

    # Transient pre-connect refusal where unpinned retry succeeds on the SAME unchanged socket
    # (no replacement socket appears): clears dead exclusion while keeping that spawn receipt unpinned.
    _make_mock_sock(dead_sock)
    same_sock_attempts = 0

    def same_sock_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal same_sock_attempts
        same_sock_attempts += 1
        if same_sock_attempts == 1:
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        return subprocess.CompletedProcess(argv, 0, "19\n", "")

    b_same = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=same_sock_runner)
    orig_inc = b_same.incarnation()
    assert orig_inc is not None
    res_same = b_same.open_pane(argv=["echo", "recover"], tab_title="recover-title")
    assert res_same["pane_id"] == 19
    assert res_same.get("_incarnation") is None
    assert res_same["title_applied"] is False
    assert b_same.incarnation() == orig_inc

    # Broken pipe, wrapped pipe, Windows os error 232, and spawn ENOENT must NEVER replay spawn.
    for err_text in (
        "broken pipe",
        "failed to connect: broken pipe",
        "write error: os error 232",
        "cannot spawn 'missing-exe': no such file or directory (os error 2)",
        "spawn failed: cannot find the file specified",
    ):
        bp_calls: list[str | None] = []

        def bp_runner(argv: list[str], _err: str = err_text, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            env = kwargs.get("env")
            bp_calls.append(env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None)
            return subprocess.CompletedProcess(argv, 1, "", _err)

        b_bp = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=bp_runner)
        with pytest.raises(terminal_control.TerminalControlError):
            b_bp.open_pane(argv=["echo", "hi"])
        assert len(bp_calls) == 1, f"unexpected replay for {err_text!r}"

    # Read-only rediscovery retry timeout/exception must clear dead mark so live mux recovers.
    _make_mock_sock(live_sock)
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(dead_sock))
    attempt_no = 0

    def timeout_then_recover_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attempt_no
        attempt_no += 1
        if attempt_no == 1:
            return subprocess.CompletedProcess(argv, 1, "", "connection refused")
        if attempt_no == 2:
            raise subprocess.TimeoutExpired(argv, 0.2)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    b_to = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=timeout_then_recover_runner)
    inc_before = b_to.incarnation()
    with pytest.raises(terminal_control.TerminalControlError) as exc_to:
        b_to.list_panes(timeout_s=1.0)
    assert exc_to.value.code == "timeout"
    assert b_to.incarnation() == inc_before
    assert b_to.list_panes(timeout_s=1.0) == []

    # Single auto-discovered socket hitting transient broken pipe must NOT run an unpinned retry
    # or permanently blacklist its own incarnation.
    live_sock.unlink()
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    single_calls: list[str | None] = []

    def single_transient_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        single_calls.append(env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None)
        if len(single_calls) == 1:
            return subprocess.CompletedProcess(argv, 1, "", "broken pipe")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    b_single = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=single_transient_runner)
    single_inc = b_single.incarnation()
    assert single_inc is not None
    with pytest.raises(terminal_control.TerminalControlError):
        b_single.list_panes(timeout_s=1.0)
    assert len(single_calls) == 1
    assert b_single.incarnation() == single_inc
    assert b_single.list_panes(timeout_s=1.0) == []

    # Explicit caller-pinned WEZTERM_UNIX_SOCKET must NOT replay spawn on connection refused.
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(dead_sock))
    env_calls: list[str | None] = []

    def env_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        env_calls.append(env.get("WEZTERM_UNIX_SOCKET") if isinstance(env, dict) else None)
        return subprocess.CompletedProcess(argv, 1, "", "connection refused")

    b_env = terminal_control.WezTermCliBackend(executable=str(fake_bin), runner=env_runner)
    with pytest.raises(terminal_control.TerminalControlError):
        b_env.open_pane(argv=["echo", "hi"])
    assert len(env_calls) == 1





