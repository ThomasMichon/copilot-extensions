"""Checkout deletion runs outside the host-wide finalize lock."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import checkout_hydration as hydration
from agent_worktrees import checkout_hydration_catalog as catalog
from agent_worktrees import checkout_trash
from agent_worktrees import locks, tracking
from test_checkout_hydration import WT_ID, _git, env  # noqa: F401  (pytest fixture)

SECOND_ID = "fixture-win-20261121-100001-ef01"


def _second_worktree(env: SimpleNamespace) -> SimpleNamespace:  # noqa: F811
    checkout = env.root / SECOND_ID
    branch = f"worktree/{SECOND_ID}"
    _git(env.anchor, "worktree", "add", "-q", "-b", branch, str(checkout))
    ledger = env.ledger.with_name(f"{SECOND_ID}.yaml")
    tracking.save_record(tracking.WorktreeRecord(
        worktree_id=SECOND_ID, branch=branch, worktree_path=str(checkout), repo="sample",
        machine="fixture", platform="windows", started_at="2026-11-21T10:00:00Z",
        last_resumed_at="2026-11-21T10:00:00Z", resume_count=0, title="t", status="active",
        completed_at=None,
    ), ledger)
    return SimpleNamespace(checkout=checkout, branch=branch)


def _trash(env: SimpleNamespace) -> list[Path]:  # noqa: F811
    root = env.root / catalog.TRASH_DIRNAME
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []


def test_second_release_is_not_blocked_while_the_first_is_deleting(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    second = _second_worktree(env)
    real_purge = checkout_trash.purge
    deleting = threading.Event()
    finish = threading.Event()

    def slow_purge(trash: Path) -> None:
        if not deleting.is_set():
            deleting.set()
            assert finish.wait(30)
        real_purge(trash)

    monkeypatch.setattr(checkout_trash, "purge", slow_purge)
    first: list[object] = []
    worker = threading.Thread(target=lambda: first.append(hydration.dehydrate(WT_ID, env.config)))
    worker.start()
    try:
        assert deleting.wait(30)
        # The first release is still deleting; its checkout is already unregistered.
        assert not env.checkout.exists() and len(_trash(env)) == 1
        assert hydration.dehydrate(SECOND_ID, env.config)["state"] == catalog.STATE_DEHYDRATED
        assert not second.checkout.exists()
    finally:
        finish.set()
        worker.join(30)
    assert first and isinstance(first[0], dict) and first[0]["state"] == catalog.STATE_DEHYDRATED
    assert _trash(env) == []
    assert _git(env.anchor, "rev-parse", env.branch) == env.head
    assert hydration.rehydrate(WT_ID, env.config)["state"] == catalog.STATE_HYDRATED


def test_trash_left_by_a_crash_is_cleaned_by_the_next_release(env: SimpleNamespace) -> None:  # noqa: F811
    second = _second_worktree(env)
    # A crash right after the move: still registered, no live owner.
    leftover = env.root / catalog.TRASH_DIRNAME / "deadbeef"
    leftover.parent.mkdir()
    _git(env.anchor, "worktree", "move", str(second.checkout), str(leftover))

    hydration.dehydrate(WT_ID, env.config)

    assert _trash(env) == []
    assert "deadbeef" not in _git(env.anchor, "worktree", "list")
    # Its branch is free again.
    _git(env.anchor, "worktree", "add", "-q", str(second.checkout), second.branch)


def test_trash_with_a_live_owner_is_left_to_it(env: SimpleNamespace) -> None:  # noqa: F811
    live = env.root / catalog.TRASH_DIRNAME / "cafef00d"
    live.mkdir(parents=True)
    (live / "file").write_text("x", encoding="utf-8")
    assert locks.write_lock(checkout_trash.owner_path(live))

    checkout_trash.sweep(live.parent)

    assert (live / "file").exists()


def test_rehydrate_releases_a_stale_trash_registration(env: SimpleNamespace) -> None:  # noqa: F811
    hydration.dehydrate(WT_ID, env.config)
    # The same branch registered from trash, as a crash before unregistration leaves it.
    leftover = env.root / catalog.TRASH_DIRNAME / "0badc0de"
    leftover.parent.mkdir(exist_ok=True)
    _git(env.anchor, "worktree", "add", "-q", str(leftover), env.branch)

    assert hydration.rehydrate(WT_ID, env.config)["state"] == catalog.STATE_HYDRATED
    assert _git(env.checkout, "symbolic-ref", "HEAD") == f"refs/heads/{env.branch}"
