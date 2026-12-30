"""Use the actual registrar reader, not its eventually mirrored registration rows."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from dropin_registry import ScanAuthority
from fastapi.testclient import TestClient
from plugin_activation import ActivationReport

from agent_dispatch.coordinator import create_app
from agent_dispatch.overrides import set_override
from agent_dispatch.queue_records import Status
from agent_dispatch.registrar_discovery import RegistrarSources, add_pointer
from tests.test_pool_catalog_transport import _headers
from tests.test_task_relevance_registration import SPEC, emitted, emitter, q as q
from tests.test_task_relevance_transport import body


@pytest.mark.parametrize("source_state", ["empty", "superseded", "ambiguous", "incomplete"])
def test_actual_configured_registrar_is_consulted_before_relevance_effect(
    q: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_state: str,
) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    document = trusted / "source.json"
    if source_state in {"superseded", "ambiguous"}:
        document.write_text(json.dumps({
            "name": "review-source", "owner": "example", "kind": "emitter",
            "spec": {
                **SPEC,
                **({"command": ["different-source-reader", "tick"]} if source_state == "ambiguous" else {}),
            },
        }), encoding="utf-8")
    elif source_state == "incomplete":
        document.write_text("{invalid", encoding="utf-8")
    base = tmp_path / "registrar"
    add_pointer("trusted", trusted, base=base)
    sources = RegistrarSources(
        base=base,
        dropins=tmp_path / "absent-dropins",
        activation_source=lambda: ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    override_path = tmp_path / "overrides.json"
    set_override(override_path, "declared:example:review-source", reason="source held")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.local_machine", lambda: "host-a")
    monkeypatch.setenv("AGENT_DISPATCH_ENV", "default")
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(override_path))
    emitter(q)
    t = emitted(q)
    api = TestClient(create_app(
        q, token="data", control_token="control", enable_mcp=False,
        verification_interval=0, cohort_sources=sources, wake_is_active=lambda: True,
    ))
    assert q.get_registration("declared:example:review-source") is None
    response = api.post(f"/task-relevance/tasks/{t.id}", headers=_headers(), json=body(q, t.id))
    assert sources.last_report is not None
    if source_state == "empty":
        assert response.status_code == 200, response.text
        assert q.get(t.id).status == Status.ABANDONED
    else:
        assert response.status_code == 409, response.text
        assert source_state in response.json()["detail"]
        assert q.get(t.id).status == Status.QUEUED
        assert q.relevance_receipt(t.id, "closed-object") is None


def test_relevance_source_prepare_coalesces_concurrent_refreshes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Concurrent RelevanceSource.prepare() calls coalesce onto one in-flight refresh."""
    import threading
    import time
    from agent_dispatch.pool_source_snapshot import DeclarationRead
    from agent_dispatch.relevance_source import RelevanceSource

    calls = 0
    started = threading.Event()
    release = threading.Event()

    def _slow_read(_sources: RegistrarSources, *, legacy: bool = False) -> DeclarationRead:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        return DeclarationRead(declarations=(), complete=True)

    monkeypatch.setattr("agent_dispatch.relevance_source.read_supervisor_declarations", _slow_read)
    src = RelevanceSource(RegistrarSources(base=tmp_path / "reg", dropins=tmp_path / "dropins"))
    outcomes: list[object] = []

    def _worker() -> None:
        outcomes.append(src.prepare())

    first = threading.Thread(target=_worker)
    first.start()
    assert started.wait(timeout=2.0)
    followers = [threading.Thread(target=_worker) for _ in range(5)]
    for th in followers:
        th.start()
    time.sleep(0.05)
    release.set()
    first.join(timeout=5.0)
    for th in followers:
        th.join(timeout=5.0)
    assert len(outcomes) == 6
    assert calls == 1


def test_registrar_sources_refresh_reuses_repository_root_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Repeated lookups of the same registered repo within and across refreshes invoke lookup once."""
    from agent_dispatch import repository_resources

    repo_root = tmp_path / "exec-repo"
    (repo_root / ".copilot-extensions" / "agent-dispatch" / "registrar").mkdir(parents=True)
    for idx in range(3):
        (repo_root / ".copilot-extensions" / "agent-dispatch" / "registrar" / f"source-{idx}.json").write_text(
            json.dumps({
                "name": f"emit-{idx}",
                "owner": "example",
                "kind": "emitter",
                "spec": {
                    **SPEC,
                    "cwd": "repo:demo-repo:.",
                },
            }),
            encoding="utf-8",
        )
    base = tmp_path / "registrar"
    lookups: list[str] = []

    def _fake_lookup(name: str, *, timeout: float) -> tuple[Path, str]:
        _ = timeout
        lookups.append(name)
        return repo_root, "worktree"

    monkeypatch.setattr(repository_resources, "_registered_repository", _fake_lookup)
    add_pointer("demo", repository="demo-repo", kind="repo", base=base)
    lookups.clear()
    sources = RegistrarSources(
        base=base,
        dropins=tmp_path / "absent-dropins",
        activation_source=lambda: ActivationReport(ScanAuthority.COMPLETE, {}),
    )
    rep1 = sources.refresh(emit_warnings=False)
    rep2 = sources.refresh(emit_warnings=False)
    assert len(rep1.combined.declarations) == 3
    assert len(rep2.combined.declarations) == 3
    assert lookups == ["demo-repo"]

    # Repeated refreshes must NOT extend expiry indefinitely, even when a refresh crosses the deadline.
    now_box = [1000.0]
    monkeypatch.setattr("agent_dispatch.registrar_discovery.time.monotonic", lambda: now_box[0])
    sources._repo_root_cache.clear()
    lookups.clear()
    sources.refresh(emit_warnings=False)
    # Simulate discovery starting at t=1029 (valid) and finishing at t=1031 (past 1030 expiry).
    orig_discover = __import__("agent_dispatch.registrar_discovery", fromlist=["discover_trusted"]).discover_trusted

    def _crossing_discover(*args: Any, **kwargs: Any) -> Any:
        res = orig_discover(*args, **kwargs)
        now_box[0] = 1031.0
        return res

    monkeypatch.setattr("agent_dispatch.registrar_discovery.discover_trusted", _crossing_discover)
    now_box[0] = 1029.0
    sources.refresh(emit_warnings=False)
    assert lookups == ["demo-repo"]
    # Next refresh at t=1031 must NOT have been renewed to 1061: it MUST perform a fresh lookup.
    monkeypatch.setattr("agent_dispatch.registrar_discovery.discover_trusted", orig_discover)
    sources.refresh(emit_warnings=False)
    assert lookups == ["demo-repo", "demo-repo"]


def test_relevance_source_prepare_wakes_waiters_on_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected exception (e.g. TypeError) in discovery must still notify coalesced waiters."""
    import sqlite3
    import threading

    from agent_dispatch import relevance_source
    from agent_dispatch.queue_records import TaskError
    from agent_dispatch.queue_relevance_registration import RelevanceRegistration

    entered = threading.Event()
    release = threading.Event()

    def _boom(_sources: Any, *, legacy: bool = True) -> Any:
        _ = legacy
        entered.set()
        assert release.wait(timeout=5.0)
        raise TypeError("unexpected discovery bug")

    monkeypatch.setattr(relevance_source, "read_supervisor_declarations", _boom)
    src = relevance_source.RelevanceSource()
    leader_exc: list[BaseException] = []
    waiter_result: list[Any] = []
    waiter_done = threading.Event()

    def _leader() -> None:
        try:
            src.prepare()
        except BaseException as exc:
            leader_exc.append(exc)

    def _waiter() -> None:
        try:
            waiter_result.append(src.prepare())
        except BaseException as exc:
            waiter_result.append(exc)
        finally:
            waiter_done.set()

    t1 = threading.Thread(target=_leader, daemon=True)
    t1.start()
    assert entered.wait(timeout=5.0)
    t2 = threading.Thread(target=_waiter, daemon=True)
    t2.start()
    # Give waiter a moment to enter _cond.wait(), then trigger the leader's TypeError.
    threading.Event().wait(0.05)
    release.set()
    t1.join(timeout=5.0)
    assert waiter_done.wait(timeout=5.0), "waiter hung indefinitely after leader raised TypeError"
    assert len(leader_exc) == 1 and isinstance(leader_exc[0], TypeError)
    assert len(waiter_result) == 1 and callable(waiter_result[0])
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(TaskError, match="failed unexpectedly"):
            waiter_result[0](conn, RelevanceRegistration("reg-1", "host", "default"))
    finally:
        conn.close()


def test_repo_root_cache_handles_concurrent_snapshot_and_record_fresh(tmp_path: Path) -> None:
    """Concurrent build_snapshot / record_fresh / clear calls never raise RuntimeError."""
    import threading

    from agent_dispatch.repository_resources import RepoRootCache

    pointers = tmp_path / "pointers.json"
    pointers.write_text("{}", encoding="utf-8")
    root_dir = tmp_path / "repo-a"
    root_dir.mkdir()
    cache = RepoRootCache(ttl_seconds=30.0)
    errors: list[BaseException] = []

    def _reader() -> None:
        try:
            for idx in range(200):
                cache.build_snapshot(pointers, now=100.0 + (idx % 40))
        except BaseException as exc:
            errors.append(exc)

    def _writer() -> None:
        try:
            for idx in range(200):
                snap = cache.build_snapshot(pointers, now=100.0 + (idx % 40))
                snap._roots[f"repo-{idx % 10}"] = (root_dir, "worktree")
                cache.record_fresh(snap, now=100.0 + (idx % 40))
                if idx % 25 == 0:
                    cache.clear()
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_reader),
        threading.Thread(target=_reader),
        threading.Thread(target=_writer),
        threading.Thread(target=_writer),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)
    assert errors == []


def test_repo_root_cache_rejects_stale_refresh_after_invalidation(tmp_path: Path) -> None:
    """An older refresh cannot repopulate superseded roots after cache invalidation."""
    from agent_dispatch.repository_resources import RepoRootCache

    pointers = tmp_path / "pointers.json"
    pointers.write_text('{"v": 1}', encoding="utf-8")
    old_root = tmp_path / "repo-old"
    old_root.mkdir()
    new_root = tmp_path / "repo-new"
    new_root.mkdir()
    cache = RepoRootCache(ttl_seconds=30.0)

    # 1. Refresh 1 starts on generation A and resolves the old root.
    snap_old = cache.build_snapshot(pointers, now=100.0)
    snap_old._roots["repo-a"] = (old_root, "worktree")

    # 2. Pointers change and Refresh 2 starts on generation B (invalidating generation A).
    pointers.write_text('{"v": 2, "changed": true}', encoding="utf-8")
    snap_new = cache.build_snapshot(pointers, now=101.0)
    snap_new._roots["repo-a"] = (new_root, "worktree")

    # 3. Stale Refresh 1 finishes late -> MUST NOT repopulate old_root!
    cache.record_fresh(snap_old, now=102.0)
    check_after_stale = cache.build_snapshot(pointers, now=103.0)
    assert check_after_stale.resolved_roots() == {}

    # 4. Current Refresh 2 finishes -> publishes new_root cleanly.
    cache.record_fresh(snap_new, now=104.0)
    check_after_new = cache.build_snapshot(pointers, now=105.0)
    assert check_after_new.resolved_roots() == {"repo-a": (new_root, "worktree")}

    # 5. Explicit clear() also invalidates any in-flight snapshot from publishing.
    snap_before_clear = cache.build_snapshot(pointers, now=106.0)
    snap_before_clear._roots["repo-b"] = (old_root, "worktree")
    cache.clear()
    cache.record_fresh(snap_before_clear, now=107.0)
    assert cache.build_snapshot(pointers, now=108.0).resolved_roots() == {}

    # 6. Pointers mutating on disk before any second refresh also rejects stale publication.
    snap_before_disk_change = cache.build_snapshot(pointers, now=110.0)
    snap_before_disk_change._roots["repo-c"] = (old_root, "worktree")
    pointers.write_text('{"v": 3, "updated": "again"}', encoding="utf-8")
    cache.record_fresh(snap_before_disk_change, now=111.0)
    assert cache.build_snapshot(pointers, now=112.0).resolved_roots() == {}
