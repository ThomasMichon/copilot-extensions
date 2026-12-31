"""The resident enrolls existing facts once, without admitting growing ledgers."""

from pathlib import Path
from collections.abc import Callable
from typing import Any, cast

import json
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import pytest
import yaml

from agent_worktrees import __main__ as core
from agent_worktrees import config as cfg, record_cache, push_timeout
from agent_worktrees import git_ops, list_cli, mux_link, reclaim, sessions, tracking
from agent_worktrees.mux_list_result import MuxObservationUnavailable
from agent_worktrees import worktrees_producer as producer
from agent_worktrees.record_io import read_record_mapping
from agent_worktrees.tracking_lifecycle import _next_lifecycle_revision
from agent_worktrees.worktrees_runtime import CONTRACT_VERSION, WorktreesRuntime
from agent_worktrees.hook_facts_publication import HookFactsPublisher


@pytest.mark.parametrize("change", ["reactivation", "closed"])
def test_collection_epoch_fences_closed_or_reactivated_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Any,
) -> None:
    from agent_worktrees.worktrees_projection_index import ProjectionUnavailable

    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    owner.publish("project", [{"id": "before"}], observed_at=1.0)
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: SimpleNamespace(
        default_repo=SimpleNamespace(anchor=str(tmp_path)),
    ))

    def records(*args: Any) -> Any:
        if change == "reactivation":
            owner.activate()
        elif change == "closed":
            owner.close_admission()
        return []

    monkeypatch.setattr(tracking, "list_records", records)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_many", lambda _: {})
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    try:
        with pytest.raises(ProjectionUnavailable, match="changed before publication|not admitted"):
            producer.publish_active_project(owner)
        assert owner.store.read("project")["worktrees"][0]["id"] == "before"
    finally:
        owner.shutdown()


@pytest.mark.parametrize("change", [
    "mutation", "push", "native-write",
    "refresh-other-record", "refresh-other-thread", "refresh-finished",
    "refresh-unverified", "refresh-after-verification",
])
def test_mid_sweep_change_publishes_and_queues_followup_instead_of_stunlocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Any,
) -> None:
    import threading

    wake = threading.Event()
    owner = WorktreesRuntime(tmp_path / "current.sqlite3", wake=wake)
    owner.activate()
    owner.publish("project", [{"id": "before"}], observed_at=1.0)
    wake.clear()
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: SimpleNamespace(
        default_repo=SimpleNamespace(anchor=str(tmp_path)),
    ))

    def records(*args: Any) -> Any:
        if change == "mutation":
            owner.invalidate_publication()
        elif change == "push":
            owner.note_changed(str(tmp_path))
        elif change.startswith("refresh-"):
            path = str(tmp_path)
            with owner.refreshing_record(path) as incorporated:
                if change == "refresh-other-record":
                    owner.note_changed(str(tmp_path / "other"))
                elif change == "refresh-other-thread":
                    worker = threading.Thread(target=owner.note_changed, args=(path,))
                    worker.start()
                    worker.join(1)
                    assert not worker.is_alive()
                elif change in {"refresh-unverified", "refresh-after-verification"}:
                    owner.note_changed(path)
                    if change == "refresh-after-verification":
                        incorporated()
                        owner.note_changed(path)
            if change == "refresh-finished":
                owner.note_changed(path)
        return []

    monkeypatch.setattr(tracking, "list_records", records)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_many", lambda _: {})
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    try:
        if change == "native-write":
            monkeypatch.setattr(
                owner.native_observations, "compute",
                lambda *a: producer.publish_active_project(owner),
            )
            owner.native_compute("trackingWrite", {})
        else:
            assert producer.publish_active_project(owner) == 0
        # Completed sweep publishes (no stun-lock) and notes the concurrent
        # update for the next throttled sweep.
        assert owner.store.read("project")["worktrees"] == []
        assert "project" in owner.take_changed_projects(lambda _p: None)
        assert wake.is_set()
    finally:
        owner.shutdown()


def test_publication_guard_covers_commit_not_json_serialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib


    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    held = False
    serialized, commits = [], []
    encode = json.dumps
    commit = owner.store._commit

    def serialize(*args: Any, **kwargs: Any) -> Any:
        assert not held, "roster serialization held mutation admission"
        serialized.append(True)
        return encode(*args, **kwargs)

    @contextlib.contextmanager
    def guard() -> Any:
        nonlocal held
        held = True
        try:
            yield
        finally:
            held = False

    def write(*args: Any, **kwargs: Any) -> Any:
        assert held, "publication escaped the final admission guard"
        commits.append(True)
        return commit(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", serialize)
    monkeypatch.setattr(owner.store, "_commit", write)
    try:
        owner.publish("project", [{"id": "one"}], observed_at=1.0, publication_guard=guard)
        assert serialized and commits == [True] and not held
        assert owner.store.read("project")["worktrees"][0]["id"] == "one"
    finally:
        owner.shutdown()


def test_reactivation_during_serialization_finishes_and_fences_old_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    import threading

    from agent_worktrees import worktrees_projection as projection
    from agent_worktrees.worktrees_projection_index import ProjectionUnavailable

    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    owner.publish("project", [{"id": "before"}], observed_at=1.0)
    state = threading.Lock()
    serializing, resume, reactivated = threading.Event(), threading.Event(), threading.Event()
    failures: list[Exception] = []
    encode = projection._encode_row

    def slow_encode(row: dict[str, Any]) -> tuple[str, str]:
        serializing.set()
        assert resume.wait(3), "test did not release serialization"
        return encode(row)

    @contextlib.contextmanager
    def guard() -> Any:
        assert state.acquire(timeout=3), "publication inverted state/activation lock order"
        try:
            yield
        finally:
            state.release()

    def publish() -> None:
        try:
            owner.publish(
                "project", [{"id": "late"}], observed_at=2.0, publication_guard=guard,
            )
        except Exception as error:
            failures.append(error)

    def reactivate() -> None:
        with state:
            owner.activate()
        reactivated.set()

    monkeypatch.setattr(projection, "_encode_row", slow_encode)
    publisher = threading.Thread(target=publish)
    controller = threading.Thread(target=reactivate)
    publisher.start()
    try:
        assert serializing.wait(3)
        controller.start()
        assert reactivated.wait(2), "reactivation waited for roster serialization"
    finally:
        resume.set()
        publisher.join(4)
        if controller.ident is not None:
            controller.join(4)
        assert not publisher.is_alive() and not controller.is_alive()
        owner.shutdown()
    assert len(failures) == 1 and isinstance(failures[0], ProjectionUnavailable)
    assert "changed before publication" in str(failures[0])
    assert owner._refreshed == {}
    assert projection.read_advisory(owner.store.db_path, "project")["worktrees"][0]["id"] == "before"


@pytest.mark.parametrize("change", ["publish", "close", "takeover"])
def test_prepared_publication_cannot_overwrite_a_changed_owner_or_roster(
    tmp_path: Path, change: str,
) -> None:
    from agent_worktrees.worktrees_projection import WorktreesProjection, read_advisory
    from agent_worktrees.worktrees_projection_index import ProjectionUnavailable

    store = WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [{"id": "before"}], observed_at=1.0)
    prepared = store.prepare("project", [{"id": "late"}], observed_at=2.0)
    expected = "before"
    if change == "close":
        store.close()
    elif change == "publish":
        store.publish("project", [{"id": "newer"}], observed_at=3.0)
        expected = "newer"
    else:
        replacement = WorktreesProjection(store.db_path)
        replacement.activate(expected_generation=store.generation)
        replacement.publish("project", [{"id": "replacement"}], observed_at=3.0)
        expected = "replacement"
    with pytest.raises(ProjectionUnavailable):
        store.publish_prepared(prepared)
    assert read_advisory(store.db_path, "project")["worktrees"][0]["id"] == expected


@pytest.mark.parametrize("change", ["mutation", "replacement", "rejection"])
def test_refresh_receipt_encoding_releases_admission_and_preserves_request_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    import threading

    from agent_worktrees.worktrees_refresh import record_identity

    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    row = {"id": "one", "path": str(tmp_path), "creation_nonce": "fixture"}
    owner.publish("project", [row], observed_at=1.0)
    query = {
        "contract_version": 1, "project": "project", "worktree_id": "one",
        "refresh_id": "a" * 32,
    }
    assert owner.handle(query)["error"]["code"] == "unready"
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    failures: list[Exception] = []
    responses: list[dict[str, Any]] = []
    settled: dict[str, Any] = {}
    read = owner.read_publication

    def encoding(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(3), "test did not release receipt encoding"
        return read(*args, **kwargs)

    def publish() -> None:
        try:
            owner.publish(
                "project", [row], observed_at=2.0,
                refresh_requests=(("a" * 32, record_identity(row)),),
            )
        except Exception as error:
            failures.append(error)

    def change_request() -> None:
        try:
            if change == "replacement":
                owner.refreshes.clear()
            elif change == "rejection":
                owner.refreshes.reject("a" * 32, "fixture rejection", code="refresh-unavailable")
            owner.invalidate_publication()
            responses.append(owner.handle(query))
            completed.set()
        except Exception as error:
            failures.append(error)

    monkeypatch.setattr(owner, "read_publication", encoding)
    publisher, caller = threading.Thread(target=publish), threading.Thread(target=change_request)
    publisher.start()
    try:
        assert entered.wait(2)
        caller.start()
        assert completed.wait(0.5), "receipt encoding held request or mutation admission"
        assert responses[0]["error"]["code"] == (
            "refresh-unavailable" if change == "rejection" else "unready"
        )
    finally:
        release.set()
        publisher.join(4)
        if caller.ident is not None:
            caller.join(4)
        assert not publisher.is_alive() and not caller.is_alive()
        monkeypatch.setattr(owner, "read_publication", read)
        try:
            settled = owner.handle(query)
        finally:
            owner.shutdown()
    assert failures == []
    if change == "mutation":
        assert settled["point_refresh"]["request_id"] == "a" * 32
    elif change == "replacement":
        assert settled["error"]["code"] == "unready"
        assert "point_refresh" not in settled
    else:
        assert settled["error"]["code"] == "refresh-unavailable"
        assert "point_refresh" not in settled


def test_unavailable_windows_mux_does_not_hide_real_git_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_procutil import no_window_kwargs

    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args: Any) -> Any:
        subprocess.run(
            ["git", "-C", str(checkout), "-c", "user.name=Example",
             "-c", "user.email=example@example.invalid", *args],
            check=True, capture_output=True, **no_window_kwargs(),
        )

    git("init", "--initial-branch=worktree/one")
    git("commit", "--allow-empty", "-m", "Base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (checkout / "change.txt").write_text("committed")
    git("add", "change.txt")
    git("commit", "-m", "Ahead")
    (checkout / "change.txt").write_text("dirty")
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(checkout),
        repo="project", machine="host", platform="windows", title="Task",
        started_at="", last_resumed_at="", resume_count=0,
        status="active", completed_at=None, sessions=[],
        mux_live=False, mux_live_at="2020-01-01T00:00:00",
    )
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    config_path = cfg.project_dir("project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({
        "repos": {"project": {"anchor": str(checkout), "default_branch": "main"}},
    }))
    monkeypatch.setattr(tracking, "list_records", lambda *a, **kw: [record])
    monkeypatch.setattr(sessions, "platform", SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "has_mux_session", lambda *a, **kw: pytest.fail("PSMux probe"))
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    try:
        assert producer.publish_active_project(owner) == 1
        row = owner.handle({"contract_version": 1, "project": "project"})["worktrees"][0]
        assert row["state"] != git_ops.WorktreeState.ACTIVE.value
        assert row["dirty"] == 1 and row["ahead"] == 1 and row["behind"] == 0
        assert row["fact_provenance"]["mux"]["quality"] == "unavailable"
    finally:
        owner.shutdown()


def test_slow_fact_collection_counts_against_the_published_roster_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Facts collected before a stall are already that old when published: a
    stalled collection must not publish an empty roster as freshly current."""
    clock: list[Any] = [100.0]
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    config_path = cfg.project_dir("project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({
        "repos": {"project": {"anchor": str(tmp_path), "default_branch": "main"}},
    }))

    def _stalled_records(*_args: Any, **_kwargs: Any) -> Any:
        clock[0] += 120.0
        return []

    monkeypatch.setattr(tracking, "list_records", _stalled_records)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_many", lambda _ids: {})
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    owner = WorktreesRuntime(
        tmp_path / "current.sqlite3", now=lambda: clock[0], freshness_bound=90.0,
    )
    owner.activate()
    try:
        assert producer.publish_active_project(owner) == 0
        reply = owner.handle({"contract_version": CONTRACT_VERSION, "project": "project", "passive": True})
        assert reply["worktrees"] == []
        assert reply["projection"]["freshness"]["refreshed_age_s"] == 120.0
        assert reply["availability"]["status"] == "stale"
    finally:
        owner.shutdown()


@pytest.mark.parametrize(("failure", "managed"), [
    (None, False), (None, True), ("registered", False), ("unindexed", False),
    ("legacy-no-nonce", False), ("legacy-unindexed", False),
    ("bound", False), ("mux", False),
    ("later-mux", False), ("publication", False), ("ambiguous", False), ("cleanup", False),
    ("unreadable-workspace", False), ("contended", False), ("unpersisted", False),
    ("unreadable-record", False), ("malformed-record", False),
    ("status-collision", False), ("platform-collision", False), ("checkout-collision", False),
    ("malformed-registry", False), ("malformed-entry", False), ("malformed-id", False),
    ("partial-registry", False), ("numeric-id", False),
    ("malformed-during-observation", False),
    ("lifecycle-changed", False),
    ("verification-read", False), ("subscriber-write", False), ("subscriber-other-record", False),
    ("subscriber-opaque", False),
    *[(f"parse-{kind}-{phase}", False)
      for kind in ("yaml", "type", "key", "overflow")
      for phase in ("selection", "observation")],
])
def test_requested_point_refresh_reconciles_bound_hint_before_acknowledgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Any, managed: Any,
) -> None:
    from datetime import datetime
    from dataclasses import replace
    import threading

    collision = failure is not None and failure.endswith("-collision")
    parse_failure = failure is not None and failure.startswith("parse-")
    selected_id = "two-one" if collision else "one"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(checkout),
        repo="project", machine="host", platform="windows", title="Task",
        started_at="", last_resumed_at="", resume_count=0, status="active",
        completed_at=None, sessions=None if failure == "unreadable-workspace" else [],
        creation_nonce="" if failure in {"legacy-no-nonce", "legacy-unindexed"} else "fixture-incarnation",
        bound_live=True,
        bound_live_at=datetime.now().isoformat(),
    )
    if failure == "registered":
        record.sessions = [tracking.SessionEntry(session_id="registered-session", started_at="")]
    elif failure in {"unindexed", "legacy-unindexed"}:
        record.sessions = None
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    config_path = cfg.project_dir("project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"repos": {"project": {"anchor": str(checkout)}}}))
    records: list[Any] = [record]
    if failure == "subscriber-other-record":
        records.append(replace(record, worktree_id="two", creation_nonce="other-incarnation"))
    if failure == "ambiguous":
        records.append(replace(record, worktree_id="two-one", creation_nonce="second-incarnation"))
    elif collision:
        second_checkout = tmp_path / "second-checkout"
        second_checkout.mkdir()
        (second_checkout / ".git").write_text("gitdir: fixture")
        records.append(replace(
            record, worktree_id=selected_id, creation_nonce="second-incarnation",
            worktree_path=str(second_checkout),
        ))
        if failure == "status-collision":
            record.status = "archived"
        elif failure == "platform-collision":
            record.platform = "linux" if cfg.detect_platform() != "linux" else "windows"
            # Canonical writes replace this obsolete label with current reporting.
            selected_id = "one"
    tracking_dir = cfg.tracking_dir("project")
    tracking_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Any] = []
    for item in records:
        path = tracking_dir / (item.worktree_id + ".yaml")
        tracking.save_record(item, path)
        paths.append(path)
    initial_bytes = paths[0].read_bytes()
    initial_record_bytes = {path: path.read_bytes() for path in paths}
    selected_path = next(path for path in paths if path.stem == selected_id)
    selected_record = next(item for item in records if item.worktree_id == selected_id)
    malformed: dict[Any, Any] = {
        "malformed-registry": {"session_id": "unobserved"},
        "malformed-entry": ["unobserved"],
        "malformed-id": [{"session_id": None}],
        "partial-registry": [{"session_id": "unobserved"}, {}],
        "numeric-id": [{"session_id": 17}],
    }

    def corrupt_sessions(value: Any) -> Any:
        nonlocal initial_bytes

        data = read_record_mapping(paths[0])
        data["sessions"] = value
        paths[0].write_text(json.dumps(data, default=str), encoding="utf-8")
        initial_bytes = paths[0].read_bytes()

    def corrupt_record() -> Any:
        nonlocal initial_bytes

        data = read_record_mapping(paths[0])
        kind = failure.split("-")[1]
        if kind == "yaml":
            content = "sessions: ["
        else:
            if kind == "key":
                del data["worktree_id"]
            else:
                data["sessions"] = [{
                    "session_id": "legacy", "pid": [1] if kind == "type" else float("inf"),
                }]
            content = yaml.safe_dump(data)
        paths[0].write_text(content, encoding="utf-8")
        initial_bytes = paths[0].read_bytes()

    if failure in malformed:
        corrupt_sessions(malformed[failure])
    if failure == "malformed-record":
        paths[0].write_text("[invalid: yaml")
    elif failure == "unreadable-record":
        import builtins

        with record_cache._cache_lock:
            record_cache._cache.pop(str(paths[0]), None)
        original_open = builtins.open
        denied_reads: list[Any] = []

        def unavailable_record(file: Any, *args: Any, **kwargs: Any) -> Any:
            if str(file) == str(paths[0]):
                denied_reads.append(file)
                raise PermissionError("tracking record is unreadable")
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", unavailable_record)
    monkeypatch.setattr(tracking, "stamp_bound_live", lambda *a, **kw: None)
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *a, **kw: None)
    bound_reads: list[Any] = []

    def bound(**kwargs: Any) -> Any:
        nonlocal initial_bytes

        bound_reads.append(kwargs)
        if failure == "malformed-during-observation":
            corrupt_sessions(malformed["malformed-registry"])
        elif parse_failure and failure.endswith("-observation"):
            corrupt_record()
        elif failure == "lifecycle-changed":
            changed = tracking.load_record(paths[0])
            _next_lifecycle_revision(changed)
            tracking.save_record(changed, paths[0])
            initial_bytes = paths[0].read_bytes()
        if failure == "bound":
            raise OSError("bound observation failed")
        if failure == "cleanup":
            raise push_timeout.ObservationCleanupError("owned process is not settled")
        return []

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", bound)
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda **_: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    mux_reads: list[Any] = []

    def mux(ids: Any) -> Any:
        mux_reads.append(ids)
        if failure == "later-mux" and len(mux_reads) > 1:
            raise MuxObservationUnavailable("publication mux observation failed")
        return {} if failure == "mux" else {
            selected_id: sessions.MuxInfo(exists=False, clients=0),
        }

    monkeypatch.setattr(sessions, "mux_status_many", mux)
    monkeypatch.setattr(core, "_classify_records_live", lambda *a, **kw: {
        "one": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP),
    })
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    from agent_worktrees import hook_ipc, resident_push

    monkeypatch.setattr(resident_push, "_changed", owner.note_changed)
    monkeypatch.setattr(hook_ipc, "send_best_effort", lambda *a, **k: pytest.fail(
        "resident point refresh sent its own change notification over loopback",
    ))
    options: dict[Any, Any] = {}
    if parse_failure and failure.endswith("-selection"):
        def corrupt_after_selection(_project: Any, selected: Any) -> Any:
            if selected:
                corrupt_record()

        options["observe_records"] = corrupt_after_selection
    if managed:
        cache = mux_link.ManagedMuxCache()
        cache.apply_observation({
            "project": "project", "worktree_id": "one", "mux_session": "managed-one",
            "mapping_revision": 1, "live": True, "attached_clients": 2,
            "panes": [], "worktree_path": str(checkout),
        })
        options["managed_mux_cache"] = cache
    query: dict[Any, Any] = {"contract_version": 1, "project": "project", "worktree_id": "one", "refresh_id": "a" * 32}
    if failure == "ambiguous":
        query["worktree_id"] = "ne"
    elif collision:
        query.update(cast(dict[str, Any], {
            "status-collision": {"status_filter": "active"},
            "platform-collision": {"platform_filter": cfg.detect_platform()},
            "checkout-collision": {"include_missing": False},
        }[failure]))
    release, entered = threading.Event(), threading.Event()
    contender, contention_errors = None, []
    original_save = tracking.save_record
    unsubscribe: Callable[[], None] = lambda: None
    try:
        owner.publish("project", [{"id": "one", "session_bound_live": True}], observed_at=1)
        assert owner.handle(query)["error"]["code"] == "unready"
        if failure == "verification-read":
            from agent_worktrees import record_liveness_refresh

            read: Callable[[Path], tracking.WorktreeRecord] = record_liveness_refresh._read
            reads = 0

            def fail_verification(path: Any) -> Any:
                nonlocal reads
                reads += 1
                if reads == 3:
                    raise OSError("verification read failed after save")
                return read(path)

            monkeypatch.setattr(record_liveness_refresh, "_read", fail_verification)
        elif failure in {"subscriber-write", "subscriber-other-record", "subscriber-opaque"}:
            from agent_worktrees import tracking_save_notifications

            saved = False

            def reentrant(path: Any, _snapshot: Any) -> None:
                nonlocal saved
                if saved:
                    return
                saved = True
                if failure == "subscriber-other-record":
                    path = paths[1]
                current = tracking.load_record(path)
                if failure == "subscriber-opaque":
                    current.execution_leg_opaque = True
                    current.execution_leg_raw = {"version": 999, "state": "live"}
                else:
                    current.title = "Reentrant subscriber update"
                tracking.save_record(current, path)

            unsubscribe = tracking_save_notifications.observe_writes(reentrant)
        if failure == "unreadable-workspace":
            import builtins

            state = tmp_path / "session-state"
            legacy = state / "legacy"
            legacy.mkdir(parents=True)
            workspace = legacy / "workspace.yaml"
            workspace.write_text(json.dumps({"cwd": str(checkout)}), encoding="utf-8")
            (legacy / "events.jsonl").write_text("fixture", encoding="utf-8")
            monkeypatch.setattr(sessions, "_session_state_dir", lambda: state)
            original_open = builtins.open

            def unavailable(file: Any, *args: Any, **kwargs: Any) -> Any:
                if str(file) == str(workspace):
                    raise PermissionError("workspace is unreadable")
                return original_open(file, *args, **kwargs)

            monkeypatch.setattr(builtins, "open", unavailable)
        elif failure == "contended":
            def occupy() -> Any:
                try:
                    with tracking._RecordLock(paths[0], require_sidecar=True):
                        entered.set()
                        assert release.wait(10)
                except BaseException as error:
                    contention_errors.append(error)

            contender = threading.Thread(target=occupy)
            contender.start()
            assert entered.wait(3)
        elif failure == "unpersisted":
            monkeypatch.setattr(tracking, "save_record", lambda *a, **kw: None)
        if failure == "publication":
            def failed_publish(*a: Any, **kw: Any) -> Any:
                raise OSError("publication failed")

            monkeypatch.setattr(owner, "publish", failed_publish)
        if failure in {
            "verification-read", "subscriber-write", "subscriber-other-record", "subscriber-opaque",
            "lifecycle-changed",
        }:
            # Mid-sweep changes publish the roster (never stun-lock), queue a
            # follow-up sweep, and still refuse/defer the point-refresh receipt.
            assert producer.publish_active_project(owner, **options) == len(paths)
            assert "project" in owner.take_changed_projects(lambda _p: None)
            rejected = owner.handle(query)
            assert rejected["error"]["code"] == (
                "unready" if failure == "subscriber-other-record" else "refresh-unavailable"
            )
            assert "point_refresh" not in rejected
            assert bool(owner.refreshes.pending("project")) is (failure == "subscriber-other-record")
            current = tracking.load_record(selected_path)
            assert current.bound_live is (failure == "lifecycle-changed")
            if failure == "lifecycle-changed":
                assert selected_path.read_bytes() == initial_bytes
            if failure == "subscriber-write":
                assert current.title == "Reentrant subscriber update"
            elif failure == "subscriber-other-record":
                assert current.title == record.title
                assert tracking.load_record(paths[1]).title == "Reentrant subscriber update"
            elif failure == "subscriber-opaque":
                assert current.title == record.title
                assert current.execution_leg_opaque is True
                assert current.execution_leg_raw == {"version": 999, "state": "live"}
        elif failure == "ambiguous":
            assert producer.publish_active_project(owner, **options) == 2
            assert owner.handle(query)["error"]["code"] == "invalid-request"
            assert owner.handle({"contract_version": 1, "project": "project"})["ok"] is True
            assert owner.refreshes.pending("project") == ()
        elif failure in {"publication", "cleanup"}:
            with pytest.raises((OSError, push_timeout.ObservationCleanupError)):
                producer.publish_active_project(owner, **options)
            assert owner.handle(query)["error"]["code"] == "unready"
            assert owner.refreshes.pending("project")
        elif failure and not collision and failure not in {
            "registered", "unindexed", "legacy-no-nonce", "legacy-unindexed",
        }:
            count = 0 if failure in {"unreadable-record", "malformed-record"} else 1
            assert producer.publish_active_project(owner, **options) == count
            rejected = owner.handle(query)
            assert rejected["error"]["code"] == "refresh-unavailable"
            assert "point_refresh" not in rejected
            assert owner.handle({"contract_version": 1, "project": "project"})["ok"] is True
            assert owner.refreshes.pending("project") == ()
            assert producer.publish_active_project(owner, **options) == (0 if parse_failure else count)
            assert owner.handle(query) == rejected
            if failure == "unreadable-record":
                assert denied_reads
                assert paths[0].read_bytes() == initial_bytes
            if failure in {"unreadable-workspace", "contended", "unpersisted", "lifecycle-changed"}:
                assert paths[0].read_bytes() == initial_bytes
            if failure in malformed or failure == "malformed-during-observation" or parse_failure:
                assert paths[0].read_bytes() == initial_bytes
            if failure in {"contended", "unpersisted"}:
                release.set()
                if contender is not None:
                    contender.join(3)
                    assert not contender.is_alive() and not contention_errors
                monkeypatch.setattr(tracking, "save_record", original_save)
                retry: dict[Any, Any] = {**query, "refresh_id": "b" * 32}
                assert owner.handle(retry)["error"]["code"] == "unready"
                assert producer.publish_active_project(owner, **options) == len(records)
                assert owner.handle(retry)["point_refresh"]["request_id"] == "b" * 32
                assert tracking.load_record(paths[-1]).bound_live is False
        else:
            assert producer.publish_active_project(owner, **options) == len(records)
            result = owner.handle(query)
            assert result["ok"] is True and result["point_refresh"]["request_id"] == "a" * 32, result
            assert tracking.load_record(selected_path).bound_live is False
            assert result["point_refresh"]["worktree_id"] == selected_id
            assert result["point_refresh"]["creation_nonce"] == (selected_record.creation_nonce or None)
            if failure in {"legacy-no-nonce", "legacy-unindexed"}:
                assert "creation_nonce" not in result["worktrees"][0]
                assert tracking.load_record(paths[-1]).creation_nonce == ""
            assert result["point_refresh"]["path"] == selected_record.worktree_path
            assert result["worktrees"][0]["id"] == selected_id
            if collision:
                unselected = next(path for path in paths if path != selected_path)
                assert tracking.load_record(unselected).bound_live is True
                assert unselected.read_bytes() == initial_record_bytes[unselected]
            assert result["worktrees"][0].get("session_bound_live") is not True
            assert result["worktrees"][0]["mux_session"] is False
            if managed:
                assert producer.publish_active_project(owner, **options) == 1
                assert owner.handle(query)["worktrees"][0]["mux_session"] is False
                cache.apply_observation({
                    "project": "project", "worktree_id": "one", "mux_session": "managed-one",
                    "mapping_revision": 2, "live": True, "attached_clients": 2,
                    "panes": [], "worktree_path": str(checkout),
                })
                assert producer.publish_active_project(owner, **options) == 1
                assert owner.handle(query)["worktrees"][0]["mux_session"] is True
        calls = 0 if failure in malformed or failure in {
            "ambiguous", "unreadable-workspace", "unreadable-record", "malformed-record",
        } or parse_failure and failure.endswith("-selection") else (
            2 if failure in {"contended", "unpersisted"} else 1
        )
        assert bound_reads == [
            {"worktree_id": selected_id,
             "session_ids": [entry.session_id for entry in record.sessions or []],
             "strict": True},
        ] * calls
    finally:
        unsubscribe()
        release.set()
        if contender is not None:
            contender.join(3)
            assert not contender.is_alive() and not contention_errors
        owner.shutdown()


@pytest.fixture
def legacy_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    config_path = cfg.project_dir("project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"repos": {"project": {"anchor": str(checkout)}}}))
    path = cfg.tracking_dir("project") / "one.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(checkout),
        repo="project", machine="host", platform="windows", title="Original",
        started_at="", last_resumed_at="", resume_count=0, status="active",
        completed_at=None, sessions=None, creation_nonce="fixture-incarnation",
    )
    tracking.save_record(record, path)
    state = tmp_path / "session-state"
    entry = state / "discovered"
    entry.mkdir(parents=True)
    (entry / "workspace.yaml").write_text(json.dumps({"cwd": str(checkout)}), encoding="utf-8")
    (entry / "events.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state)
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda **_: set())
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_: [])
    monkeypatch.setattr(sessions, "mux_status_many", lambda _: {
        "one": sessions.MuxInfo(exists=False, clients=0),
    })
    stamps: list[Any] = []
    monkeypatch.setattr(tracking, "stamp_bound_live", lambda *a, **kw: stamps.append(("bound", a)))
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *a, **kw: stamps.append(("mux", a)))
    return path, state, stamps


@pytest.mark.parametrize("strict", [False, True])
def test_legacy_backfill_ledger_survives_an_unrelated_stale_writer(legacy_registry: Any, strict: Any) -> None:
    path, _state, _stamps = legacy_registry
    stale = tracking.load_record(path)
    original_revision = stale.lifecycle_revision

    list_cli._refresh_list_record(tracking.load_record(path), strict=strict)
    indexed = tracking.load_record(path)
    assert indexed.sessions is not None
    assert [entry.session_id for entry in indexed.sessions] == ["discovered"]
    stale.title = "Unrelated edit"
    tracking.save_record(stale, path)
    preserved = tracking.load_record(path)
    assert preserved.title == "Unrelated edit"
    assert [entry.session_id for entry in preserved.sessions or []] == ["discovered"]
    assert preserved.resolved_head_session == "discovered"
    assert preserved.lifecycle_revision == indexed.lifecycle_revision > original_revision
    assert preserved.sessions is not None
    assert preserved.sessions[0].relation_revision == preserved.lifecycle_revision
    list_cli._refresh_list_record(preserved, strict=strict)
    assert tracking.load_record(path).lifecycle_revision == preserved.lifecycle_revision


@pytest.mark.parametrize("winner", ["registration", "refresh", "incarnation"])
def test_legacy_backfill_cannot_overwrite_interleaved_initialization(
    legacy_registry: Any, monkeypatch: pytest.MonkeyPatch, winner: Any,
) -> None:
    path, state, stamps = legacy_registry
    stale = tracking.load_record(path)
    discover = sessions.backfill_sessions
    committed: list[Any] = []

    def interleave(records: Any) -> Any:
        found = discover(records)
        if winner != "incarnation":
            entry = state / "winner"
            entry.mkdir()
            (entry / "workspace.yaml").write_text(
                json.dumps({"cwd": stale.worktree_path}), encoding="utf-8",
            )
            (entry / "events.jsonl").write_text("{}\n", encoding="utf-8")
        with tracking._RecordLock(path, require_sidecar=True):
            if winner == "incarnation":
                data = read_record_mapping(path)
                data["creation_nonce"] = "replacement"
                path.write_text(json.dumps(data, default=str), encoding="utf-8")
            else:
                current = tracking.load_record(path)
                ids = ["winner"] if winner == "registration" else ["discovered", "winner"]
                current.sessions = [
                    tracking.SessionEntry(session_id=session_id, started_at="")
                    for session_id in ids
                ]
                current.title = "Concurrent title"
                _next_lifecycle_revision(current, *ids)
                tracking.save_record(current, path)
            committed.append(path.read_bytes())
        return found

    monkeypatch.setattr(sessions, "backfill_sessions", interleave)
    list_cli._refresh_list_record(stale)
    current = tracking.load_record(path)
    assert path.read_bytes() == committed[0]
    if winner == "incarnation":
        assert current.creation_nonce == "replacement" and current.sessions is None
        assert not stamps
    else:
        expected = ["winner"] if winner == "registration" else ["discovered", "winner"]
        assert current.sessions is not None and stale.sessions is not None
        assert [entry.session_id for entry in current.sessions] == expected
        assert [entry.session_id for entry in stale.sessions] == expected
        assert current.resolved_head_session == "winner"
        assert current.lifecycle_revision == 1
        assert current.title == "Concurrent title"


@pytest.mark.parametrize(("failure", "managed_state"), [
    (None, None), (sqlite3.OperationalError, None), (KeyError, None),
    (None, "live"), (None, "stale"), (None, "other-project"),
    (None, "live-cleanup"),
    ("mux-unavailable", None), ("mux-unavailable", "live"),
], ids=["direct", "sqlite-failure", "key-failure", "managed-live",
        "managed-stale", "other-project", "managed-cleanup",
        "mux-unavailable", "managed-mux-unavailable"])
def test_worktrees_producer_real_serialization_keeps_counts_and_owner_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Any, managed_state: Any,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: fixture")
    config_path = cfg.project_dir("project") / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"repos": {"project": {"anchor": str(checkout)}}}),
        encoding="utf-8",
    )
    record = tracking.WorktreeRecord(
        worktree_id="one",
        branch="worktree/one",
        worktree_path=str(checkout),
        repo="project",
        machine="host",
        platform="windows",
        title="Current task",
        started_at="2026-10-13T00:00:00",
        last_resumed_at="2026-10-13T00:00:00",
        resume_count=0,
        status="active",
        completed_at=None,
        resources=[tracking.ResourceClaim(kind="worktree", ref=f"child-{i}") for i in range(1000)],
        creation_nonce="producer-incarnation",
        head_session="canonical-head",
        sessions=[tracking.SessionEntry("canonical-head", "2026-10-13T00:00:00")],
    )
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(tracking, "list_records", lambda *a, **kw: [record])
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext(
        active_sessions={sessions._normalize_path(str(checkout)): ["canonical-head"]},
    ))
    monkeypatch.setattr(
        sessions,
        "mux_status_many",
        lambda _: {
            "one": sessions.MuxInfo(
                exists=managed_state is None, clients=1 if managed_state is None else 0,
            ),
        },
    )
    if failure == "mux-unavailable":
        from agent_worktrees.mux_list_result import MuxObservationUnavailable

        record.mux_live = True
        record.mux_live_at = "2026-10-13T00:00:00"

        def unavailable(_: Any) -> Any:
            raise MuxObservationUnavailable("passive observation unsupported")

        monkeypatch.setattr(sessions, "mux_status_many", unavailable)
    monkeypatch.setattr(
        core,
        "_classify_records_live",
        lambda *a, **kw: {
            "one": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP, dirty=4),
        },
    )
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    project = cfg.project_dir("project")
    (project / "worktrees").mkdir(exist_ok=True)
    publisher = HookFactsPublisher(tmp_path / "runtime", None, project_root=lambda _: project)
    owner = WorktreesRuntime(tmp_path / "current.sqlite3", hook_facts=publisher)
    owner.activate()
    options: dict[Any, Any] = {}
    if managed_state is not None:
        cache = mux_link.ManagedMuxCache()
        if managed_state == "stale":
            monkeypatch.setattr(time, "time", lambda: 1.0)
        cache.apply_observation({
            "project": "other" if managed_state == "other-project" else "project",
            "worktree_id": "one", "mux_session": "managed-one",
            "mapping_revision": 1, "live": True, "attached_clients": 2,
            "panes": [], "worktree_path": str(checkout),
        })
        if managed_state == "stale":
            monkeypatch.setattr(
                time, "time", lambda: 2.0 + mux_link.MAPPING_STALE_AFTER_SECONDS,
            )
        options["managed_mux_cache"] = cache
        if managed_state == "live-cleanup":
            monkeypatch.setattr(git_ops, "_windows_observation", lambda: True)
            options["cleanup_owner"] = SimpleNamespace(
                observation_blocked=lambda _: False,
                run_observation=lambda _project, _anchor, _session, observe: observe(),
            )
    observed: list[Any] = []
    assert producer.publish_active_project(
        owner, observe_records=lambda project, records: observed.append((project, records)),
        **options,
    ) == 1
    assert observed == [("project", [record])]
    result = owner.handle({"contract_version": 1, "project": "project", "worktree_id": "one"})
    row = result["worktrees"][0]
    assert row["dirty"] == 4
    if failure == "mux-unavailable":
        assert "mux_session" not in row and "mux_clients" not in row
        assert row["fact_provenance"]["mux"] == {
            "quality": "unavailable", "observed_at": None,
        }
        assert row["mux_last_known"] == {
            "present": True, "observed_at": record.mux_live_at,
        }
        v2 = owner.handle({"contract_version": 2, "project": "project"})
        assert v2["worktrees"][0]["mux_last_known"] == row["mux_last_known"]
        assert v2["worktrees"][0]["fact_provenance"]["mux"] == {"quality": "unavailable"}
    else:
        assert row["mux_session"] is (managed_state in (None, "live", "live-cleanup"))
        if managed_state in ("live", "live-cleanup"):
            assert row["mux_clients"] == 2 and row["mux_attached"] is True
    assert row["claims_assets"]["held_count"] == 1000
    assert len(row["claims_links"]) <= 8 and "resources" not in row
    assert row["checkout_present"] is True
    assert row["fact_provenance"]["git"]["quality"] == "current"
    assert "record_head_session" not in row
    hook_path = project / "worktrees" / "one" / "hook-facts" / f"{publisher.generation}.json"
    assert json.loads(hook_path.read_bytes())["facts"]["record_head_session"] == "canonical-head"
    if failure is not None and failure != "mux-unavailable":
        error = failure("fixture producer publication failure")
        stream = owner.feed.stream({"contract_version": 1, "project": "project"}, lambda: False)
        try:
            for frame in stream:
                if frame["type"] == "done":
                    break

            def fail_publish(*args: Any, **kwargs: Any) -> Any:
                raise error

            monkeypatch.setattr(owner.store, "publish_prepared", fail_publish)
            with pytest.raises(failure) as raised:
                producer.publish_active_project(owner)
            assert raised.value is error
            stale = owner.handle({"contract_version": 1, "project": "project"})
            assert stale["worktrees"] == [row]
            def unchanged(head: dict[str, Any]) -> dict[str, Any]:
                return {k: v for k, v in head.items() if k != "freshness"}

            assert unchanged(stale["projection"]) == unchanged(result["projection"])
            assert stale["availability"] == {"status": "stale", "reason": str(error)}
            notice = next(stream)
            assert notice["type"] == "availability"
            assert notice["availability"] == stale["availability"]
        finally:
            stream.close()
    owner.shutdown()


@pytest.mark.parametrize("change", ["other-save", "unverified-exit"])
def test_refreshing_record_invalidation_is_scoped_to_record_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from agent_worktrees import tracking_save_notifications

    observers: list[Any] = []

    def observe(callback: Any) -> Any:
        observers.append(callback)
        return lambda: observers.remove(callback)

    monkeypatch.setattr(tracking_save_notifications, "observe_writes", observe)
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    def resolve(path: str) -> str | None:
        name = Path(path).name
        return None if name == "unknown" else ("other-project" if name == "other" else "project")

    owner.set_project_resolver(resolve)
    record_path = tmp_path / "record.json"
    try:
        for name, isolated in (("other", True), ("unknown", False)):
            path = str(tmp_path / name)
            before = owner.publication_epoch("project")
            registered = len(observers)
            with owner.refreshing_record(path, record_path=record_path):
                assert len(observers) == registered + 1
                saved = observers[-1]
                record = SimpleNamespace(worktree_path=path)
                if change == "other-save":
                    saved(tmp_path / "elsewhere.json", record)
                else:
                    saved(record_path, record)
                    owner.note_changed(path)
            after = owner.publication_epoch("project")
            if isolated:
                assert after == before
                assert owner.snapshot_project_epochs().get("other-project", 0) > 0
            else:
                assert after[1] == before[1] + 1
    finally:
        owner.shutdown()


def test_per_project_epoch_isolates_unrelated_project_and_retries_transient_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    owner.set_project_resolver(lambda path: "other-project" if "other" in path else "project")
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: SimpleNamespace(
        default_repo=SimpleNamespace(anchor=str(tmp_path)),
    ))
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_many", lambda _: {})
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())

    def unrelated_change(*_a: Any, **_k: Any) -> list[Any]:
        owner.note_changed(str(tmp_path / "other"))
        owner.invalidate_publication(project="other-project")
        return []

    monkeypatch.setattr(tracking, "list_records", unrelated_change)
    try:
        assert producer.publish_active_project(owner) == 0
        reply = owner.handle({"contract_version": 1, "project": "project"})
        assert reply["ok"] is True and "availability" not in reply

        calls = 0

        def transient_same_project_change(*_a: Any, **_k: Any) -> list[Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                owner.invalidate_publication(project="project")
            return []

        monkeypatch.setattr(tracking, "list_records", transient_same_project_change)
        assert producer.publish_active_project(owner, retry_epoch_conflicts=2) == 0
        assert calls == 1
        assert "project" in owner.take_changed_projects(lambda _p: None)
        reply = owner.handle({"contract_version": 1, "project": "project"})
        assert reply["ok"] is True and "availability" not in reply

        # Cross-project target invalidates the target project too, and targets=None invalidates globally.
        epoch_before = owner.publication_epoch("project")
        owner.invalidate_targets([str(tmp_path / "project" / "file.py")], fallback_cwd=str(tmp_path / "other"))
        assert owner.publication_epoch("project") != epoch_before
        epoch_before = owner.publication_epoch("project")
        owner.invalidate_targets(None, fallback_cwd=str(tmp_path / "other"))
        assert owner.publication_epoch("project") != epoch_before

        # An active writer during a sweep publishes and queues a follow-up sweep without aborting.
        writer_calls = 0

        def transient_writer(*_a: Any, **_k: Any) -> list[Any]:
            nonlocal writer_calls
            writer_calls += 1
            if writer_calls == 1:
                owner._project_writers["project"] = 1
            else:
                owner._project_writers.pop("project", None)
            return []

        monkeypatch.setattr(tracking, "list_records", transient_writer)
        try:
            assert producer.publish_active_project(owner, retry_epoch_conflicts=2) == 0
            assert writer_calls == 1
            assert "project" in owner.take_changed_projects(lambda _p: None)
        finally:
            owner._project_writers.pop("project", None)
        reply = owner.handle({"contract_version": 1, "project": "project"})
        assert reply["ok"] is True and "availability" not in reply

        # Cross-project descendant claims invalidate the parent project while leaving unrelated
        # projects isolated, and active claims schedule the target project without adding demand.
        owner.publish(
            "parent", [{"id": "p1"}], observed_at=1.0,
            active_claimed={("child", "c1")},
            claim_dependencies={"child"},
        )
        assert owner.active_claimed_projects() == {"parent", "child"}
        assert owner.active_claimed_worktrees("child") == {"c1"}
        assert "child" not in owner.demand_projects()
        parent_before = owner.publication_epoch("parent")
        unrelated_before = owner.publication_epoch("unrelated")
        owner.invalidate_publication(project="child")
        assert owner.publication_epoch("parent") != parent_before
        assert owner.publication_epoch("unrelated") == unrelated_before

        # Single-project tracking writes passing yaml_path (follow_up_add / session_conclude)
        # scope to their target project instead of globally invalidating unrelated projects.
        child_dir = tmp_path / "projects" / "child" / "worktrees"
        child_dir.mkdir(parents=True)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / str(name))
        owner.set_project_resolver(None)
        for verb in ("follow_up_add", "session_conclude"):
            child_before = owner.publication_epoch("child")
            unrelated_before = owner.publication_epoch("unrelated")
            monkeypatch.setattr(owner.native_observations, "compute", lambda *a: {"ok": True})
            owner.native_compute(
                "tracking_write",
                {"verb": verb, "args": {"yaml_path": str(child_dir / "c1.yaml")}},
            )
            assert owner.publication_epoch("child") != child_before
            assert owner.publication_epoch("unrelated") == unrelated_before

        # Cell-backed / legacy layouts where project_dir raises ValueError fall back safely to global invalidation.
        def failing_project_dir(name: Any = None) -> Path:
            if name == "agent-worktrees":
                raise ValueError("unregistered repository")
            return tmp_path / "projects" / str(name)

        monkeypatch.setattr(cfg, "project_dir", failing_project_dir)
        owner.set_project_resolver(None)
        unrelated_before = owner.publication_epoch("unrelated")
        owner.native_compute(
            "tracking_write",
            {"verb": "follow_up_add", "args": {"yaml_path": str(tmp_path / "cell" / "agent-worktrees" / "worktrees" / "x.yaml")}},
        )
        assert owner.publication_epoch("unrelated") != unrelated_before
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / str(name))

        # Child note_changed queues its published parent in take_changed_projects without adding demand.
        owner.set_project_resolver(lambda path: "child" if "child" in path else "parent")
        owner.note_changed(str(tmp_path / "child" / "wt"))
        queued = owner.take_changed_projects(lambda path: "child" if "child" in path else None)
        assert {"child", "parent"} <= queued
        assert "parent" not in owner.demand_projects()

        # Brand-new A -> B -> C claim validates descendant C's epoch before commit and retries.
        from agent_worktrees import record_reporting
        from agent_worktrees.tracking_claims import ResourceClaim
        local_machine = record_reporting.current_context("proj-b").execution_machine
        b_dir = tmp_path / "projects" / "proj-b" / "worktrees"
        b_dir.mkdir(parents=True)
        b_rec = tracking.WorktreeRecord(
            worktree_id="b1", branch="worktree/b1", worktree_path=str(tmp_path / "b1"),
            repo="proj-b", machine=local_machine, platform="windows", status="active",
            started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
            resume_count=0, title=None, completed_at=None,
            resources=[ResourceClaim(kind="worktree", ref=f"{local_machine}/proj-c/c1", state="active")],
        )
        tracking.save_record(b_rec, b_dir / "b1.yaml")
        a_rec = tracking.WorktreeRecord(
            worktree_id="a1", branch="worktree/a1", worktree_path=str(tmp_path / "a1"),
            repo="proj-a", machine=local_machine, platform="windows", status="active",
            started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
            resume_count=0, title=None, completed_at=None,
            resources=[ResourceClaim(kind="worktree", ref=f"{local_machine}/proj-b/b1", state="active")],
        )
        (tmp_path / "a1" / ".git").mkdir(parents=True)
        monkeypatch.setattr(cfg, "project_name", lambda: "proj-a")
        monkeypatch.setattr(core, "_classify_records_live", lambda *a, **k: {
            "a1": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
        })
        c_calls = 0

        def records_with_c_change(*_a: Any, **_k: Any) -> list[Any]:
            nonlocal c_calls
            c_calls += 1
            if c_calls == 1:
                owner.invalidate_publication(project="proj-c")
            return [a_rec]

        monkeypatch.setattr(tracking, "list_records", records_with_c_change)
        assert producer.publish_active_project(owner, retry_epoch_conflicts=2) == 1
        assert c_calls == 1
        assert "proj-a" in owner.take_changed_projects(lambda _p: None)
        assert "proj-a" in owner._dependent_projects.get("proj-c", set())

        # Unsafe separator-bearing IDs, cross-machine claims, and unavailable descendant state roots
        # must be rejected/tolerated without reading outside the tracking dir or aborting publication.
        unsafe_rec = tracking.WorktreeRecord(
            worktree_id="a2", branch="worktree/a2", worktree_path=str(tmp_path / "a1"),
            repo="proj-a", machine="m", platform="windows", status="active",
            started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
            resume_count=0, title=None, completed_at=None,
            resources=[
                ResourceClaim(kind="worktree", ref="m/proj-b/../../escape/c1", state="active"),
                ResourceClaim(kind="worktree", ref="other-machine/proj-remote/r1", state="active"),
                ResourceClaim(kind="worktree", ref="m/proj-unavail/u1", state="active"),
            ],
        )
        orig_tracking_dir = cfg.tracking_dir

        def guarded_tracking_dir(proj: Any = None) -> Path:
            if proj == "proj-unavail":
                raise RuntimeError("descendant state root unavailable")
            return orig_tracking_dir(proj)

        monkeypatch.setattr(cfg, "tracking_dir", guarded_tracking_dir)
        deps = producer._collect_transitive_claim_projects("proj-a", [unsafe_rec])
        assert deps == {"proj-unavail"}
    finally:
        owner.shutdown()


def test_cached_project_resolver_caches_by_stat_and_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import installer, repos, resident_push

    reg = tmp_path / "projects.yaml"
    repos_file = tmp_path / "repos.yaml"
    reg.write_text("projects: {}\n", encoding="utf-8")
    repos_file.write_text("repos: {}\n", encoding="utf-8")
    anchor = tmp_path / "myrepo"
    lean_anchor = tmp_path / "leanrepo"
    shared_anchor = tmp_path / "shared"
    for d in (anchor, lean_anchor, shared_anchor):
        d.mkdir()
    reads = 0
    fail_reads = False

    def fake_projects(*, strict: bool = False) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if fail_reads:
            raise ValueError("corrupt projects.yaml")
        return {
            "projects": {
                "myrepo": {"anchor": str(anchor)},
                "leanrepo": {},
                "dup-a": {"anchor": str(shared_anchor)},
                "dup-b": {"anchor": str(shared_anchor)},
            },
        }

    fake_repo_reg = SimpleNamespace(
        repos={"leanrepo": SimpleNamespace(local_path=lambda _plat: str(lean_anchor))},
    )

    monkeypatch.setattr(installer, "projects_yaml_path", lambda: reg)
    monkeypatch.setattr(installer, "read_projects_registry", fake_projects)
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: repos_file)
    monkeypatch.setattr(repos, "read_registry", lambda *, strict=False: fake_repo_reg)
    custom_wt = tmp_path / "custom-root" / "wt1"
    obs_wt = tmp_path / "observed-root" / "wt2"
    fake_seg_cache = SimpleNamespace(
        _entry_projects={str(obs_wt): "obsproj"},
        _project_scopes={},
    )
    sess_projects = {resident_push.CachedProjectResolver._norm(str(custom_wt)): "customproj"}
    resolver = resident_push.CachedProjectResolver(
        sess_projects, fake_seg_cache, ttl=60.0, retry_backoff=15.0,
    )
    resolver.refresh()
    resolver.refresh()
    assert reads == 1
    assert resolver(str(anchor / "file.py")) == "myrepo"
    assert resolver(str(lean_anchor / "file.py")) == "leanrepo"
    assert resolver(str(custom_wt / "sub" / "file.py")) == "customproj"
    assert resolver(str(obs_wt / "nested" / "file.py")) == "obsproj"
    assert resolver(str(shared_anchor / "file.py")) is None
    assert resolver(str(tmp_path / "unrelated" / "file.py")) is None

    # Hot-path lookups read an immutable session snapshot until refresh_sessions().
    later_wt = tmp_path / "later-root" / "wt3"
    sess_projects[resident_push.CachedProjectResolver._norm(str(later_wt))] = "laterproj"
    assert resolver(str(later_wt / "file.py")) is None
    resolver.refresh_sessions()
    assert resolver(str(later_wt / "file.py")) == "laterproj"

    # Failed refresh after stat change retains prior snapshot and backs off.
    fail_reads = True
    reg.write_text("projects: {changed: true}\n", encoding="utf-8")
    resolver.refresh()
    assert reads == 2
    assert resolver(str(anchor / "file.py")) == "myrepo"
    assert resolver(str(lean_anchor / "file.py")) == "leanrepo"
    resolver.refresh()
    assert reads == 2


def test_control_read_caches_reporting_context_per_project_with_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config_cache, record_reporting

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    sessions_by_project: dict[str, config_cache.ConfigCacheSession] = {}

    def cache_for(project: str) -> config_cache.ConfigCacheSession:
        session = sessions_by_project.get(project)
        if session is None:
            session = config_cache.ConfigCacheSession(ttl=30.0)
            sessions_by_project[project] = session
        return session

    lookups: list[str] = []
    real_uncached = record_reporting._current_context_uncached

    def counting_context(project: str) -> Any:
        lookups.append(project)
        return real_uncached(project)

    monkeypatch.setattr(record_reporting, "_current_context_uncached", counting_context)
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    owner.set_project_resolver(None, config_cache_for_project=cache_for)
    owner.publish("proj-a", [{"id": "a1"}], observed_at=1.0)
    owner.publish("proj-b", [{"id": "b1"}], observed_at=1.0)
    try:
        assert owner.handle({"contract_version": 1, "project": "proj-a"})["ok"] is True
        assert owner.handle({"contract_version": 1, "project": "proj-a"})["ok"] is True
        assert lookups == ["proj-a"]
        assert owner.handle({"contract_version": 1, "project": "proj-b"})["ok"] is True
        assert lookups == ["proj-a", "proj-b"]
        clock[0] += 31.0
        assert owner.handle({"contract_version": 1, "project": "proj-a"})["ok"] is True
        assert lookups == ["proj-a", "proj-b", "proj-a"]
    finally:
        owner.shutdown()


def test_partial_mux_observation_preserves_confirmed_cold_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = WorktreesRuntime(tmp_path / "current.sqlite3")
    owner.activate()
    project = tmp_path / "project"
    cold_path = tmp_path / "cold"
    broken_path = tmp_path / "broken"
    for p in (cold_path, broken_path):
        (p / ".git").mkdir(parents=True)
    cold = tracking.WorktreeRecord(
        worktree_id="cold", branch="worktree/cold", worktree_path=str(cold_path),
        repo="project", machine="m", platform="windows", status="active",
        started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
        resume_count=0, title=None, completed_at=None,
        mux_live=True, mux_live_at="2026-10-13T00:00:00",
    )
    broken = tracking.WorktreeRecord(
        worktree_id="broken", branch="worktree/broken", worktree_path=str(broken_path),
        repo="project", machine="m", platform="windows", status="active",
        started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
        resume_count=0, title=None, completed_at=None,
        mux_live=True, mux_live_at="2026-10-13T00:00:00",
    )
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: project)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: SimpleNamespace(
        default_repo=SimpleNamespace(anchor=str(tmp_path), remote="origin", default_branch="main"),
    ))
    monkeypatch.setattr(tracking, "list_records", lambda *a, **k: [cold, broken])
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _: sessions.SessionContext())
    monkeypatch.setattr(sessions, "mux_status_many", lambda _: {
        "cold": sessions.MuxInfo(exists=False, clients=0),
        "broken": sessions.MuxInfo(observed=False),
    })
    monkeypatch.setattr(core, "_classify_records_live", lambda *a, **k: {
        "cold": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
        "broken": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
    })
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: set())
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    cache = mux_link.ManagedMuxCache()
    cache.apply_observation({
        "project": "project", "worktree_id": "broken", "worktree_path": str(broken_path),
        "mux_session": "wt-broken", "session_incarnation": "$1:100",
        "panes": [{"pane_id": "%1", "role": "copilot", "live": True}],
        "live": True, "attached_clients": 2, "mapping_revision": 1, "observed_at": time.time(),
    })
    from agent_worktrees import display_observation_memo

    captured_tiers: dict[str, Any] = {}
    orig_tiers = display_observation_memo.tiers

    def spy_tiers(*a: Any, **k: Any) -> Any:
        result = orig_tiers(*a, **k)
        captured_tiers.update(result)
        return result

    monkeypatch.setattr(display_observation_memo, "tiers", spy_tiers)
    try:
        assert producer.publish_active_project(owner, managed_mux_cache=cache) == 2
        assert captured_tiers["cold"].name == "dormant"
        assert captured_tiers["broken"].name == "hot"
        rows = {
            row["id"]: row
            for row in owner.handle({"contract_version": 1, "project": "project"})["worktrees"]
        }
        assert rows["cold"]["mux_session"] is False
        assert rows["cold"]["fact_provenance"]["mux"]["quality"] == "current"
        assert "mux_last_known" not in rows["cold"]
        # Unobserved row must NOT be reinstated as current by a fresh managed-mux cache entry.
        assert "mux_session" not in rows["broken"]
        assert rows["broken"]["fact_provenance"]["mux"] == {
            "quality": "unavailable", "observed_at": None,
        }
        assert rows["broken"]["mux_last_known"]["present"] is True
    finally:
        owner.shutdown()
