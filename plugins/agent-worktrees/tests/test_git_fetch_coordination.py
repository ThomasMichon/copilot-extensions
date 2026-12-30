"""Focused single-flight ``git fetch`` coordination tests (#17862)."""

from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    batch_classify,
    config as cfg,
    git_classification_memo,
    git_fetch_coordination,
    git_ops as go,
    push_timeout,
    tracking,
)
from agent_worktrees.git_state_types import WorktreeState, WorktreeStateInfo


def _make_linked_worktrees(
    tmp_path: Path, names: tuple[str, ...], *, branch: str = "worktree/x",
) -> tuple[Path, dict[str, Path], dict[str, Path]]:
    common = tmp_path / "repo" / ".git"
    (common / "refs" / "heads" / "worktree").mkdir(parents=True)
    (common / "refs" / "remotes" / "origin").mkdir(parents=True)
    commit_a = "a" * 40
    (common / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n", encoding="utf-8",
    )
    (common / "refs" / "heads" / branch).write_text(f"{commit_a}\n", encoding="utf-8")
    (common / "refs" / "remotes" / "origin" / "dev").write_text(
        f"{commit_a}\n", encoding="utf-8",
    )

    wt_paths: dict[str, Path] = {}
    wt_git_dirs: dict[str, Path] = {}
    for name in names:
        wt_git = common / "worktrees" / name
        wt_git.mkdir(parents=True)
        (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
        (wt_git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
        wt = tmp_path / name
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
        wt_paths[name] = wt
        wt_git_dirs[name] = wt_git
    return common, wt_paths, wt_git_dirs


def test_parallel_same_sweep_workers_run_single_git_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-1", "wt-2", "wt-3", "wt-4"))
    fetch_entered = threading.Event()
    release_fetch = threading.Event()
    fetch_lock = threading.Lock()
    fetch_calls = 0
    active_fetches = 0
    max_concurrent_fetches = 0

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls, active_fetches, max_concurrent_fetches
        if args and args[0] == "fetch":
            with fetch_lock:
                fetch_calls += 1
                active_fetches += 1
                max_concurrent_fetches = max(max_concurrent_fetches, active_fetches)
            fetch_entered.set()
            assert release_fetch.wait(timeout=5.0)
            with fetch_lock:
                active_fetches -= 1
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    records = [
        tracking.WorktreeRecord(
            worktree_id=name, branch="worktree/x", worktree_path=str(path),
            repo="example", machine="host", platform="windows",
            started_at="2026-12-30T00:00:00", last_resumed_at="2026-12-30T00:00:00",
            resume_count=0, title=None, status="active", completed_at=None,
        )
        for name, path in wts.items()
    ]
    repo = cfg.RepoConfig(
        anchor=str(tmp_path / "repo"),
        worktree_root=str(tmp_path),
        remote="origin",
        default_branch="dev",
    )

    def _release_soon() -> None:
        assert fetch_entered.wait(timeout=5.0)
        time.sleep(0.05)
        release_fetch.set()

    releaser = threading.Thread(target=_release_soon, daemon=True)
    releaser.start()
    try:
        with git_classification_memo.fetch_backoff_scope():
            result = batch_classify.classify_records_bounded(
                records, None, repo=repo, active_paths=set(), max_workers=4,
                classify_one=lambda rec, **_: go.classify_worktree(
                    rec.worktree_path, rec.branch, fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                ),
            )
    finally:
        release_fetch.set()
        releaser.join(timeout=5.0)
        git_classification_memo.clear()

    assert fetch_calls == 1
    assert max_concurrent_fetches == 1
    assert len(result) == 4
    for info in result.values():
        assert info.fetch_requested is True
        assert info.fetch_failed is False


def test_cross_scope_reuse_coalesces_and_zero_reuse_serializes_without_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b", "wt-c"))
    lock = threading.Lock()
    fetch_calls = 0
    active_fetches = 0
    max_concurrent = 0
    first_entered = threading.Event()
    release_first = threading.Event()

    def fake_git(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls, active_fetches, max_concurrent
        if args and args[0] == "fetch":
            with lock:
                fetch_calls += 1
                call_num = fetch_calls
                active_fetches += 1
                max_concurrent = max(max_concurrent, active_fetches)
            if call_num == 1:
                first_entered.set()
                assert release_first.wait(timeout=5.0)
            else:
                time.sleep(0.02)
            with lock:
                active_fetches -= 1
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Separate scopes with reuse_seconds > 0 coalesce onto one git fetch.
        def _run_reusable(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(_run_reusable, p) for p in wts.values()]
            assert first_entered.wait(timeout=5.0)
            time.sleep(0.05)
            release_first.set()
            infos = [f.result(timeout=5.0) for f in futs]

        assert fetch_calls == 1
        assert max_concurrent == 1
        assert all(i.fetch_requested and not i.fetch_failed for i in infos)

        # 2. Independent scopes with reuse_seconds=0 serialize writes without sharing success.
        git_classification_memo.clear()
        fetch_calls = 0
        max_concurrent = 0
        first_entered.clear()
        release_first.clear()

        def _run_isolated(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=0.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_isolated, wts["wt-a"])
            assert first_entered.wait(timeout=5.0)
            f2 = pool.submit(_run_isolated, wts["wt-b"])
            time.sleep(0.05)
            assert fetch_calls == 1
            release_first.set()
            r1 = f1.result(timeout=5.0)
            r2 = f2.result(timeout=5.0)

        assert fetch_calls == 2
        assert max_concurrent == 1
        assert not r1.fetch_failed and not r2.fetch_failed
    finally:
        release_first.set()
        git_classification_memo.clear()


def test_joined_waiters_share_timeout_and_nonzero_failure_without_refetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    mode = "nonzero"
    fetch_calls = 0
    entered = threading.Event()
    release = threading.Event()

    def fake_git(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        if args and args[0] == "fetch":
            fetch_calls += 1
            entered.set()
            assert release.wait(timeout=5.0)
            if mode == "timeout":
                err = subprocess.TimeoutExpired(["git", *args], 10.0)
                setattr(err, "observation_started", True)
                raise err
            return subprocess.CompletedProcess(["git", *args], 128, "", "offline")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Nonzero exit fails the joined wave without recording global timeout backoff.
        with git_classification_memo.fetch_backoff_scope():
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f1 = pool.submit(
                    c1.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert entered.wait(timeout=5.0)
                f2 = pool.submit(
                    c2.run, go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                time.sleep(0.05)
                release.set()
                r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)

        assert fetch_calls == 1
        assert r1.fetch_requested and r1.fetch_failed
        assert r2.fetch_requested and r2.fetch_failed
        assert not git_classification_memo.fetch_backed_off(
            git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev"),
        )

        # 2. Timeout records global backoff and fails joined waiter without another fetch.
        mode = "timeout"
        fetch_calls = 0
        entered.clear()
        release.clear()
        with git_classification_memo.fetch_backoff_scope():
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f1 = pool.submit(
                    c1.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert entered.wait(timeout=5.0)
                f2 = pool.submit(
                    c2.run, go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                time.sleep(0.05)
                release.set()
                r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)

        assert fetch_calls == 1
        assert r1.state == WorktreeState.UNKNOWN and r1.fetch_requested and r1.fetch_failed
        assert r2.fetch_requested and r2.fetch_failed
        assert git_classification_memo.fetch_backed_off(
            git_classification_memo.fetch_scope_key(wts["wt-b"], "origin", "dev"),
        )
    finally:
        release.set()
        git_classification_memo.clear()


def test_waiter_deadline_expiry_avoids_duplicate_fetch_and_global_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    entered = threading.Event()
    release = threading.Event()
    fetch_calls = 0

    def fake_git(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        if args and args[0] == "fetch":
            fetch_calls += 1
            entered.set()
            assert release.wait(timeout=5.0)
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    monkeypatch.setattr(go, "_windows_observation", lambda: True)
    git_classification_memo.clear()
    try:
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f_leader = pool.submit(
                    c1.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert entered.wait(timeout=5.0)
                # Tight deadline: only 50ms of command budget before 5s cleanup reserve.
                tight_deadline = time.monotonic() + push_timeout.OBSERVATION_CLEANUP_SECONDS + 0.05
                waiter_res = c2.run(
                    go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev",
                    active_paths=set(), observation_deadline=tight_deadline,
                )
                assert waiter_res.state == WorktreeState.UNKNOWN
                assert waiter_res.fetch_requested is True
                assert waiter_res.fetch_failed is True
                assert fetch_calls == 1
                assert not git_classification_memo.fetch_backed_off(
                    git_classification_memo.fetch_scope_key(wts["wt-b"], "origin", "dev"),
                )
                release.set()
                leader_res = f_leader.result(timeout=5.0)
                assert leader_res.fetch_requested and not leader_res.fetch_failed
    finally:
        release.set()
        git_classification_memo.clear()


def test_prespawn_abort_reelects_while_cleanup_error_does_not_spawn_second_writer(
    tmp_path: Path,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def aborting_fetch() -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        raise push_timeout.ObservationUnavailable("deadline expired before spawn")

    def succeeding_fetch() -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

    git_classification_memo.clear()
    try:
        # 1. Pre-spawn abort (fetch_started == False) allows waiter to re-elect and fetch.
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f1 = pool.submit(
                    c1.run, git_fetch_coordination.run_scoped_fetch,
                    wts["wt-a"], "origin", "dev",
                    run_fetch=aborting_fetch, fetch_started=lambda: False,
                )
                assert entered.wait(timeout=5.0)
                f2 = pool.submit(
                    c2.run, git_fetch_coordination.run_scoped_fetch,
                    wts["wt-b"], "origin", "dev",
                    run_fetch=succeeding_fetch, fetch_started=lambda: True,
                )
                time.sleep(0.05)
                release.set()
                with pytest.raises(push_timeout.ObservationUnavailable):
                    f1.result(timeout=5.0)
                out2 = f2.result(timeout=5.0)
                assert out2.fetch_failed is False and calls == 2

        # 2. ObservationCleanupError retains write reservation by WriteKey until settled:
        #    neither a joined conflicting-key sibling nor a later scoped caller may start
        #    another fetch until settlement is confirmed, and clear() preserves it.
        git_classification_memo.clear()
        entered.clear()
        release.clear()
        calls = 0
        _, wts2, wt_gits2 = _make_linked_worktrees(tmp_path / "cleanup", ("wt-a", "wt-b"))
        (wt_gits2["wt-b"] / "config.worktree").write_text(
            '[remote "origin"]\n\turl = https://example.invalid/custom.git\n',
            encoding="utf-8",
        )
        can_settle = [False]

        class _TrackedCleanupError(push_timeout.ObservationCleanupError):
            def __init__(self) -> None:
                super().__init__("unconfirmed git cleanup")
                self._settled = False

            def try_settle(self) -> bool:
                if can_settle[0]:
                    self._settled = True
                    return True
                return False

        tracked_err = _TrackedCleanupError()

        def cleanup_failing_fetch() -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            entered.set()
            assert release.wait(timeout=5.0)
            raise tracked_err

        try:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    import contextvars

                    c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                    f1 = pool.submit(
                        c1.run, git_fetch_coordination.run_scoped_fetch,
                        wts2["wt-a"], "origin", "dev",
                        run_fetch=cleanup_failing_fetch, fetch_started=lambda: False,
                    )
                    assert entered.wait(timeout=5.0)
                    # Conflicting-key sibling (custom config.worktree) shares the same WriteKey.
                    f2 = pool.submit(
                        c2.run, git_fetch_coordination.run_scoped_fetch,
                        wts2["wt-b"], "origin", "dev",
                        run_fetch=succeeding_fetch, fetch_started=lambda: True,
                    )
                    time.sleep(0.05)
                    release.set()
                    with pytest.raises(push_timeout.ObservationCleanupError):
                        f1.result(timeout=5.0)
                    out2 = f2.result(timeout=5.0)
                    assert out2.fetch_failed is True and out2.shared_attempt is True
                    assert calls == 1

                # clear() must not drop the unsettled WriteKey reservation.
                git_classification_memo.clear()

                # A later-arriving scoped caller is also blocked until cleanup settles.
                later_blocked = git_fetch_coordination.run_scoped_fetch(
                    wts2["wt-a"], "origin", "dev",
                    run_fetch=succeeding_fetch, fetch_started=lambda: True,
                )
                assert later_blocked.fetch_failed is True and later_blocked.shared_attempt is True
                assert calls == 1

                # Once cleanup confirms settlement, a subsequent caller can fetch again.
                can_settle[0] = True
                after_settled = git_fetch_coordination.run_scoped_fetch(
                    wts2["wt-a"], "origin", "dev",
                    run_fetch=succeeding_fetch, fetch_started=lambda: True,
                )
                assert after_settled.fetch_failed is False and calls == 2
        finally:
            can_settle[0] = True
            tracked_err._settled = True
    finally:
        release.set()
        git_classification_memo.clear()


def test_write_key_serializes_config_worktree_and_invalidates_across_buckets_and_forced_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    (wt_gits["wt-b"] / "config.worktree").write_text(
        '[remote "origin"]\n\turl = https://example.invalid/custom.git\n',
        encoding="utf-8",
    )
    remote_ref = common / "refs" / "remotes" / "origin" / "dev"
    commit_a, commit_b = "a" * 40, "b" * 40
    lock = threading.Lock()
    active = 0
    max_concurrent = 0
    calls: list[Path] = []
    first_entered = threading.Event()
    release_first = threading.Event()

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal active, max_concurrent
        if args and args[0] == "fetch":
            with lock:
                calls.append(Path(cwd))
                active += 1
                max_concurrent = max(max_concurrent, active)
                is_first = len(calls) == 1
            if is_first:
                first_entered.set()
                assert release_first.wait(timeout=5.0)
            remote_ref.write_text(
                f"{commit_b if Path(cwd) == wts['wt-b'] else commit_a}\n",
                encoding="utf-8",
            )
            with lock:
                active -= 1
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Sibling A and custom-config Sibling B serialize on shared common dir
        #    while running distinct fetches (distinct FetchKeys).
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f_a = pool.submit(
                    c1.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert first_entered.wait(timeout=5.0)
                f_b = pool.submit(
                    c2.run, go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                time.sleep(0.05)
                assert len(calls) == 1
                # Calling clear() while leader is in-flight must not drop its reservation.
                git_classification_memo.clear()
                time.sleep(0.02)
                assert len(calls) == 1
                release_first.set()
                f_a.result(timeout=5.0)
                f_b.result(timeout=5.0)

        assert max_concurrent == 1
        assert len(calls) == 2

        # 2. A forced fetch on custom-config Sibling B invalidates an active sweep bucket for A.
        git_classification_memo.clear()
        calls.clear()
        first_entered.clear()
        release_first.set()
        key_a = git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev")
        with git_classification_memo.fetch_backoff_scope():
            go.classify_worktree(
                str(wts["wt-a"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
            assert git_classification_memo.fetch_satisfied_in_scope(
                key_a, worktree_path=str(wts["wt-a"]),
            )
            # Run a forced fetch (outside fetch_backoff_scope) in another thread.
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(
                    go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                ).result(timeout=5.0)
            assert not git_classification_memo.fetch_satisfied_in_scope(
                key_a, worktree_path=str(wts["wt-a"]),
            )

        # 3. If config.worktree appears during a leader's fetch, it must not publish
        #    a reusable entry under the stale pre-change FetchKey.
        git_classification_memo.clear()
        calls.clear()

        def mutating_fetch() -> subprocess.CompletedProcess[str]:
            (wt_gits["wt-a"] / "config.worktree").write_text(
                '[remote "origin"]\n\turl = https://example.invalid/mutated.git\n',
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            out = git_fetch_coordination.run_scoped_fetch(
                wts["wt-a"], "origin", "dev",
                run_fetch=mutating_fetch, fetch_started=lambda: True,
            )
            assert out.fetch_failed is False
            new_key = git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev")
            assert not git_classification_memo.fetch_satisfied_in_scope(
                key_a, worktree_path=str(wts["wt-a"]),
            )
            assert not git_classification_memo.fetch_satisfied_in_scope(
                new_key, worktree_path=str(wts["wt-a"]),
            )
    finally:
        release_first.set()
        git_classification_memo.clear()


def test_waiter_subsequent_probe_timeout_preserves_fetch_requested_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    entered = threading.Event()
    release = threading.Event()

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            entered.set()
            assert release.wait(timeout=5.0)
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "status" and Path(cwd) == wts["wt-b"]:
            raise subprocess.TimeoutExpired(["git", *args], 5.0)
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    monkeypatch.setattr(go, "_windows_observation", lambda: True)
    git_classification_memo.clear()
    try:
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f_a = pool.submit(
                    c1.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert entered.wait(timeout=5.0)
                f_b = pool.submit(
                    c2.run, go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                time.sleep(0.05)
                release.set()
                res_a = f_a.result(timeout=5.0)
                res_b = f_b.result(timeout=5.0)
        assert res_a.fetch_requested and not res_a.fetch_failed
        assert res_b.state == WorktreeState.UNKNOWN
        assert res_b.fetch_requested is True
        assert res_b.fetch_failed is True
    finally:
        release.set()
        git_classification_memo.clear()


def test_write_key_canonicalizes_relative_main_checkout_and_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a",))
    main_repo = tmp_path / "repo"
    monkeypatch.chdir(tmp_path)
    rel_key = git_fetch_coordination.fetch_write_key(Path("repo"), "origin", "dev")
    abs_linked_key = git_fetch_coordination.fetch_write_key(wts["wt-a"], "origin", "dev")
    abs_main_key = git_fetch_coordination.fetch_write_key(main_repo, "origin", "dev")
    assert rel_key == abs_linked_key == abs_main_key


def test_already_satisfied_sweep_sibling_skips_fetch_context_io_when_reuse_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    context_calls = 0
    real_ctx = git_fetch_coordination._fetch_context

    def counting_ctx(*args: Any, **kwargs: Any) -> Any:
        nonlocal context_calls
        context_calls += 1
        return real_ctx(*args, **kwargs)

    def ok_fetch() -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

    monkeypatch.setattr(git_fetch_coordination, "_fetch_context", counting_ctx)
    git_classification_memo.clear()
    try:
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            first = git_fetch_coordination.run_scoped_fetch(
                wts["wt-a"], "origin", "dev",
                run_fetch=ok_fetch, fetch_started=lambda: True,
            )
            assert not first.fetch_failed
            calls_after_first = context_calls
            second = git_fetch_coordination.run_scoped_fetch(
                wts["wt-b"], "origin", "dev",
                run_fetch=ok_fetch, fetch_started=lambda: True,
            )
            assert not second.fetch_failed and second.shared_attempt
            assert context_calls == calls_after_first
    finally:
        git_classification_memo.clear()


def test_concurrent_try_settle_is_serialized_without_double_close() -> None:
    entered = threading.Event()
    release = threading.Event()
    active = 0
    max_active = 0
    close_calls = 0
    guard = threading.Lock()

    class _FakeStream:
        def close(self) -> None:
            nonlocal close_calls
            with guard:
                close_calls += 1

    class _FakeJob:
        def try_terminate_and_confirm_empty(self) -> bool:
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            entered.set()
            assert release.wait(timeout=5.0)
            with guard:
                active -= 1
            return True

    class _FakeProcess:
        native = object()
        stdin = _FakeStream()
        stdout = _FakeStream()
        stderr = _FakeStream()

        def communicate(self, *, timeout: float) -> tuple[str, str]:
            return ("", "")

        def wait(self, *, timeout: float) -> int:
            return 0

    err = push_timeout.ObservationCleanupError("pending")
    err.job = _FakeJob()
    err.process = _FakeProcess()
    err.cleanup_resources = ()
    err._job_empty_confirmed = False
    err._settled = False

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(err.try_settle)
        assert entered.wait(timeout=5.0)
        # Concurrent caller must return False immediately instead of racing native handles.
        assert err.try_settle() is False
        release.set()
        assert f1.result(timeout=5.0) is True
    assert max_active == 1
    assert close_calls == 3


def test_forced_refresh_serializes_through_write_key_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    (wt_gits["wt-b"] / "config.worktree").write_text(
        '[remote "origin"]\n\turl = https://example.invalid/custom.git\n',
        encoding="utf-8",
    )
    remote_ref = common / "refs" / "remotes" / "origin" / "dev"
    commit_a, commit_b = "a" * 40, "b" * 40
    lock = threading.Lock()
    active = 0
    max_active = 0
    order: list[str] = []
    leader_entered = threading.Event()
    release_leader = threading.Event()

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal active, max_active
        if args and args[0] == "fetch":
            label = "b" if Path(cwd) == wts["wt-b"] else "a"
            with lock:
                order.append(label)
                active += 1
                max_active = max(max_active, active)
            if label == "a":
                leader_entered.set()
                assert release_leader.wait(timeout=5.0)
            remote_ref.write_text(f"{commit_b if label == 'b' else commit_a}\n", encoding="utf-8")
            with lock:
                active -= 1
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            def _scoped_a() -> WorktreeStateInfo:
                with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                    return go.classify_worktree(
                        str(wts["wt-a"]), "worktree/x", fetch=True,
                        remote="origin", default_branch="dev", active_paths=set(),
                    )

            f_scoped = pool.submit(_scoped_a)
            assert leader_entered.wait(timeout=5.0)
            # Forced fetch (outside fetch_backoff_scope) on conflicting sibling B must wait
            # until A releases WriteKey, then run its own fetch and invalidate A's reuse.
            f_forced = pool.submit(
                go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                fetch=True, remote="origin", default_branch="dev", active_paths=set(),
            )
            time.sleep(0.05)
            assert order == ["a"]
            release_leader.set()
            res_a = f_scoped.result(timeout=5.0)
            res_b = f_forced.result(timeout=5.0)

        assert max_active == 1
        assert order == ["a", "b"]
        assert not res_a.fetch_failed and not res_b.fetch_failed
        assert remote_ref.read_text(encoding="utf-8").strip() == commit_b
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            assert not git_classification_memo.fetch_satisfied_in_scope(
                git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev"),
                worktree_path=str(wts["wt-a"]),
            )
    finally:
        release_leader.set()
        git_classification_memo.clear()


def test_interrupted_config_snapshot_releases_reservation_for_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    entered = threading.Event()
    release = threading.Event()
    real_snap = git_fetch_coordination._fetch_config_snapshot
    snap_calls = 0

    def flaky_snap(worktree_path: str | None) -> Any:
        nonlocal snap_calls
        snap_calls += 1
        if snap_calls == 1:
            entered.set()
            assert release.wait(timeout=5.0)
            raise OSError("transient stat failure")
        return real_snap(worktree_path)

    monkeypatch.setattr(git_fetch_coordination, "_fetch_config_snapshot", flaky_snap)
    git_classification_memo.clear()
    fetch_calls = 0

    def ok_fetch() -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        fetch_calls += 1
        return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

    try:
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c1, c2 = contextvars.copy_context(), contextvars.copy_context()
                f1 = pool.submit(
                    c1.run, git_fetch_coordination.run_scoped_fetch,
                    wts["wt-a"], "origin", "dev",
                    run_fetch=ok_fetch, fetch_started=lambda: False,
                )
                assert entered.wait(timeout=5.0)
                f2 = pool.submit(
                    c2.run, git_fetch_coordination.run_scoped_fetch,
                    wts["wt-b"], "origin", "dev",
                    run_fetch=ok_fetch, fetch_started=lambda: True,
                )
                time.sleep(0.05)
                release.set()
                with pytest.raises(OSError, match="transient stat failure"):
                    f1.result(timeout=5.0)
                out2 = f2.result(timeout=5.0)
                assert out2.fetch_failed is False and fetch_calls == 1
    finally:
        release.set()
        git_classification_memo.clear()


def test_reftable_repository_shares_joined_reusable_flight_without_include_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    (common / "reftable").mkdir()
    entered = threading.Event()
    release = threading.Event()
    fetch_calls = 0

    def fake_git(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        if args and args[0] == "fetch":
            fetch_calls += 1
            if fetch_calls == 1:
                entered.set()
                assert release.wait(timeout=5.0)
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        def _run_reusable(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        # 1. Reftable repo: concurrent reuse_seconds>0 scopes share the single flight.
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_reusable, wts["wt-a"])
            assert entered.wait(timeout=5.0)
            f2 = pool.submit(_run_reusable, wts["wt-b"])
            time.sleep(0.05)
            release.set()
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        assert fetch_calls == 1
        assert not r1.fetch_failed and not r2.fetch_failed

        # 2. Untracked [include] config still refuses cross-scope wave reuse.
        included = wt_gits["wt-a"] / "extra.conf"
        included.write_text('[remote "origin"]\n\turl = https://example.invalid/a.git\n', encoding="utf-8")
        (common / "config").write_text(f"[include]\n\tpath = {included}\n", encoding="utf-8")
        git_classification_memo.clear()
        fetch_calls = 0
        entered.clear()
        release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_reusable, wts["wt-a"])
            assert entered.wait(timeout=5.0)
            f2 = pool.submit(_run_reusable, wts["wt-b"])
            time.sleep(0.05)
            release.set()
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        assert fetch_calls == 2
        assert not r1.fetch_failed and not r2.fetch_failed
    finally:
        release.set()
        git_classification_memo.clear()


def test_write_key_resolves_effective_repo_under_inherited_git_env_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_repository_environment

    _, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    expected_key = git_fetch_coordination.fetch_write_key(wts["wt-a"], "origin", "dev")

    # 1. Non-ref selector (GIT_INDEX_FILE) disables memoization, but siblings still share WriteKey.
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "custom.index"))
    assert git_classification_memo._inherited_config() is None
    assert git_fetch_coordination.fetch_write_key(wts["wt-a"], "origin", "dev") == expected_key
    assert git_fetch_coordination.fetch_write_key(wts["wt-b"], "origin", "dev") == expected_key
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)

    # 2. Repository-redirection selectors (GIT_DIR / GIT_COMMON_DIR) direct even unrelated paths
    #    to the redirected repository's shared WriteKey, unless repository_identity_scope strips them.
    other_dir = tmp_path / "unrelated"
    other_dir.mkdir()
    monkeypatch.setenv("GIT_DIR", str(wt_gits["wt-a"]))
    assert git_fetch_coordination.fetch_write_key(other_dir, "origin", "dev") == expected_key
    with git_repository_environment.repository_identity_scope():
        assert git_fetch_coordination.fetch_write_key(other_dir, "origin", "dev") != expected_key

    alt_common = tmp_path / "alt-common"
    alt_common.mkdir()
    monkeypatch.setenv("GIT_COMMON_DIR", str(alt_common))
    alt_key = git_fetch_coordination.fetch_write_key(other_dir, "origin", "dev")
    assert alt_key == git_fetch_coordination.fetch_write_key(wts["wt-b"], "origin", "dev")
    assert alt_key != expected_key


def test_forced_fetch_rejects_reusable_publication_when_config_changes_mid_fetch(
    tmp_path: Path,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a",))
    git_classification_memo.clear()
    try:
        # 1. Editing common/config mid-forced-fetch keeps FetchKey identical, clears its backoff,
        #    evicts any already-active sweep bucket holding that key, and refuses to pair
        #    old-remote refs with the new config fingerprint.
        key_before = git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev")

        def mutating_common_config_fetch() -> subprocess.CompletedProcess[str]:
            (common / "config").write_text(
                '[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = https://example.invalid/new.git\n',
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            git_classification_memo.note_fetch_succeeded(
                key_before, worktree_path=str(wts["wt-a"]),
            )
            assert git_classification_memo.fetch_satisfied_in_scope(
                key_before, worktree_path=str(wts["wt-a"]),
            )
            git_classification_memo.note_fetch_timeout(key_before)
            with ThreadPoolExecutor(max_workers=1) as pool:
                out1 = pool.submit(
                    git_fetch_coordination.run_scoped_fetch,
                    wts["wt-a"], "origin", "dev",
                    run_fetch=mutating_common_config_fetch, fetch_started=lambda: True,
                ).result(timeout=5.0)
            assert out1.fetch_failed is False
            assert not git_classification_memo.fetch_backed_off(key_before)
            assert not git_classification_memo.fetch_satisfied_in_scope(
                key_before, worktree_path=str(wts["wt-a"]),
            )

        # 2. Adding config.worktree mid-forced-fetch also refuses reusable publication.
        def mutating_worktree_config_fetch() -> subprocess.CompletedProcess[str]:
            (wt_gits["wt-a"] / "config.worktree").write_text(
                '[remote "origin"]\n\turl = https://example.invalid/wt-remote.git\n',
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(["git", "fetch"], 0, "", "")

        out2 = git_fetch_coordination.run_scoped_fetch(
            wts["wt-a"], "origin", "dev",
            run_fetch=mutating_worktree_config_fetch, fetch_started=lambda: True,
        )
        assert out2.fetch_failed is False
        key_after = git_classification_memo.fetch_scope_key(wts["wt-a"], "origin", "dev")
        assert key_after != key_before
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            assert not git_classification_memo.fetch_satisfied_in_scope(
                key_after, worktree_path=str(wts["wt-a"]),
            )
    finally:
        git_classification_memo.clear()


def test_conflicting_writer_reservation_and_failure_invalidate_prior_cached_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    (wt_gits["wt-b"] / "config.worktree").write_text(
        '[remote "origin"]\n\turl = https://example.invalid/custom-b.git\n',
        encoding="utf-8",
    )
    remote_ref = common / "refs" / "remotes" / "origin" / "dev"
    b_entered = threading.Event()
    release_b = threading.Event()
    fetch_order: list[str] = []
    lock = threading.Lock()

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            label = "b" if Path(cwd) == wts["wt-b"] else "a"
            with lock:
                fetch_order.append(label)
            if label == "b":
                b_entered.set()
                assert release_b.wait(timeout=5.0)
                # Simulate B partially touching refs then exiting nonzero.
                remote_ref.write_text(("b" * 40) + "\n", encoding="utf-8")
                return subprocess.CompletedProcess(["git", *args], 128, "", "failed")
            remote_ref.write_text(("a" * 40) + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. A succeeds inside a sweep, then conflicting sibling B reserves WriteKey
        #    and exits nonzero. A must wait for B (not bypass active reservation via sweep
        #    fast path) and then re-fetch rather than trusting its invalidated cache.
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            r_a1 = go.classify_worktree(
                str(wts["wt-a"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
            assert not r_a1.fetch_failed and fetch_order == ["a"]

            with ThreadPoolExecutor(max_workers=2) as pool:
                import contextvars

                c_a = contextvars.copy_context()
                f_b = pool.submit(
                    go.classify_worktree, str(wts["wt-b"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                assert b_entered.wait(timeout=5.0)
                # While B holds the write reservation, A in the SAME sweep must NOT return
                # a cached sweep fast-path hit; it must wait for B and then re-fetch A.
                f_a2 = pool.submit(
                    c_a.run, go.classify_worktree, str(wts["wt-a"]), "worktree/x",
                    fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                )
                time.sleep(0.05)
                assert not f_a2.done()
                release_b.set()
                r_b = f_b.result(timeout=5.0)
                r_a2 = f_a2.result(timeout=5.0)

        assert r_b.fetch_failed is True
        assert r_a2.fetch_failed is False
        assert fetch_order == ["a", "b", "a"]
        assert remote_ref.read_text(encoding="utf-8").strip() == "a" * 40
    finally:
        release_b.set()
        git_classification_memo.clear()


def test_failure_sharing_respects_reuse_zero_and_include_config_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, wts, wt_gits = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    entered = threading.Event()
    release = threading.Event()
    calls: list[Path] = []
    lock = threading.Lock()

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            target = Path(cwd)
            with lock:
                calls.append(target)
                is_first = len(calls) == 1
            if is_first:
                entered.set()
                assert release.wait(timeout=5.0)
                return subprocess.CompletedProcess(["git", *args], 128, "", "first remote down")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Independent reuse_seconds=0 scopes: Scope 2 must NOT inherit Scope 1's nonzero failure.
        def _run_zero(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=0.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_zero, wts["wt-a"])
            assert entered.wait(timeout=5.0)
            f2 = pool.submit(_run_zero, wts["wt-b"])
            time.sleep(0.05)
            release.set()
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        assert r1.fetch_failed is True
        assert r2.fetch_failed is False
        assert len(calls) == 2

        # 2. Cross-scope reuse_seconds>0 with [includeIf] remote config:
        #    wt-b must NOT inherit wt-a's nonzero failure and must attempt its own healthy remote.
        included = wt_gits["wt-b"] / "cond.conf"
        included.write_text('[remote "origin"]\n\turl = https://example.invalid/healthy.git\n', encoding="utf-8")
        (common / "config").write_text(f'[includeIf "gitdir:{wts["wt-b"]}/"]\n\tpath = {included}\n', encoding="utf-8")
        git_classification_memo.clear()
        calls.clear()
        entered.clear()
        release.clear()

        def _run_reuse(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_reuse, wts["wt-a"])
            assert entered.wait(timeout=5.0)
            f2 = pool.submit(_run_reuse, wts["wt-b"])
            time.sleep(0.05)
            release.set()
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        assert r1.fetch_failed is True
        assert r2.fetch_failed is False
        assert len(calls) == 2

        # 3. Same-sweep conditional [includeIf] remote: wt-a succeeding must NOT publish
        #    sweep-local reuse that lets sibling wt-b skip fetching its own conditional remote.
        git_classification_memo.clear()
        calls.clear()
        entered.clear()
        release.set()

        def ok_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "fetch":
                with lock:
                    calls.append(Path(cwd))
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            if args and args[0] == "rev-list":
                return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        monkeypatch.setattr(go, "git", ok_git)
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            s1 = go.classify_worktree(
                str(wts["wt-a"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
            s2 = go.classify_worktree(
                str(wts["wt-b"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
        assert not s1.fetch_failed and not s2.fetch_failed
        assert calls == [wts["wt-a"], wts["wt-b"]]
    finally:
        release.set()
        git_classification_memo.clear()


def test_system_git_config_conditional_include_disables_fetch_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, wts, _ = _make_linked_worktrees(tmp_path, ("wt-a", "wt-b"))
    branch_inc = tmp_path / "branch-remote.conf"
    branch_inc.write_text(
        '[remote "origin"]\n\turl = https://example.invalid/branch-remote.git\n',
        encoding="utf-8",
    )
    sys_cfg = tmp_path / "system-gitconfig"
    sys_cfg.write_text(
        f'[includeIf "onbranch:worktree/"]\n\tpath = {branch_inc}\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sys_cfg))

    calls: list[Path] = []
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    fail_first = True

    def fake_git(*args: str, cwd: Any = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            with lock:
                calls.append(Path(cwd))
                is_first = len(calls) == 1
            if fail_first and is_first:
                entered.set()
                assert release.wait(timeout=5.0)
                return subprocess.CompletedProcess(["git", *args], 128, "", "first remote failed")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Failure on wt-a must NOT be inherited by wt-b under conditional system config.
        def _run_reuse(path: Path) -> WorktreeStateInfo:
            with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
                return go.classify_worktree(
                    str(path), "worktree/x", fetch=True,
                    remote="origin", default_branch="dev", active_paths=set(),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_reuse, wts["wt-a"])
            assert entered.wait(timeout=5.0)
            f2 = pool.submit(_run_reuse, wts["wt-b"])
            time.sleep(0.05)
            release.set()
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        assert r1.fetch_failed is True and r2.fetch_failed is False
        assert len(calls) == 2

        # 2. Same-sweep success on wt-a must NOT let wt-b skip its own fetch either.
        fail_first = False
        calls.clear()
        git_classification_memo.clear()
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            s1 = go.classify_worktree(
                str(wts["wt-a"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
            s2 = go.classify_worktree(
                str(wts["wt-b"]), "worktree/x", fetch=True,
                remote="origin", default_branch="dev", active_paths=set(),
            )
        assert not s1.fetch_failed and not s2.fetch_failed
        assert calls == [wts["wt-a"], wts["wt-b"]]
    finally:
        release.set()
        git_classification_memo.clear()
