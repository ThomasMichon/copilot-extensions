"""Roster display memo: idle worktrees stop spawning Git on every sweep.

Policy cases drive the real classifier against a hand-written repository
layout, a fake ``git`` and a fake clock; one case checks the file stamps
against real Git.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import types
import typing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_worktrees import display_observation_memo as memo
from agent_worktrees import git_classification_memo
from agent_worktrees import git_ops as go
from agent_worktrees.git_state_types import WorktreeState
from agent_worktrees.sessions import MuxInfo, SessionContext

_REAL_GIT = go.git
_BASE = "1" * 40
_TIP = "2" * 40
_MOVED = "3" * 40
_BLOB = "4" * 40
_ID = "wt-x"


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch: pytest.MonkeyPatch) -> typing.Iterator[None]:
    for name in list(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    memo.clear()
    git_classification_memo.clear()
    yield
    memo.clear()
    git_classification_memo.clear()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(memo, "_clock", fake)
    return fake


def _ref(common: Path, name: str, oid: str) -> None:
    target = common / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{oid}\n", encoding="utf-8")


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``(common, git_dir, worktree)`` of a linked worktree on ``worktree/x``."""
    common = tmp_path / "repo.git"
    git_dir = common / "worktrees" / "x"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/worktree/x\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (git_dir / "index").write_bytes(b"DIRC")
    _ref(common, "refs/heads/worktree/x", _TIP)
    _ref(common, "refs/remotes/origin/main", _BASE)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    return common, git_dir, worktree


class _FakeGit:
    """Probe outputs for an idle branch one commit ahead of its upstream."""

    def __init__(self) -> None:
        self.status = ""
        self.branch = "worktree/x"
        self.overrides: dict[str, str] = {}
        self.failing: set[str] = set()
        self.calls: list[str] = []

    def __call__(self, *args: str, **_options: typing.Any) -> subprocess.CompletedProcess[str]:
        command = args[1] if args[0] == "--no-pager" else args[0]
        self.calls.append(command)
        stdout = {
            "rev-parse": f"{self.branch}\n",
            "status": self.status,
            "rev-list": "1\t0\n",
            "merge-base": f"{_BASE}\n",
            "log": "Add feature\n",
            "cherry": f"+ {_TIP}\n",
            "diff": f":100644 100644 {_BASE} {_BLOB} M\0feature.txt\0",
            "ls-tree": f"100644 blob {_MOVED}\tfeature.txt\0",
            "reflog": "",
        }[command]
        stdout = self.overrides.get(command, stdout)
        code = 1 if command in self.failing else 0
        return subprocess.CompletedProcess(["git", *args], code, stdout, "")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeGit:
    recorder = _FakeGit()
    monkeypatch.setattr(go, "git", recorder)
    monkeypatch.setattr(go, "_windows_observation", lambda: False)
    return recorder


def _classify(
    worktree: Path, *, tier: memo.Tier | None = memo.WARM, fetch: bool = False,
    active: bool = False, fresh: tuple[str, ...] = (),
) -> typing.Any:
    def run() -> typing.Any:
        return memo.classifier(_ID, fetch=fetch)(
            str(worktree), "worktree/x", fetch=fetch, remote="origin",
            default_branch="main", active_paths={str(worktree)} if active else set(),
        )

    if tier is None:
        return run()
    with memo.display_scope({_ID: tier}, fresh=fresh):
        return run()


def _calls(fake: _FakeGit, action: typing.Callable[[], object]) -> list[str]:
    fake.calls = []
    action()
    return list(fake.calls)


def _touch(target: Path, seconds: int) -> None:
    stamp = target.stat().st_mtime_ns + seconds * 1_000_000_000
    os.utime(target, ns=(stamp, stamp))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_outside_display_scope_every_call_observes_git(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    _common, _git_dir, worktree = layout
    snapshots: list[str] = []

    def observe(path: str) -> dict[str, str]:
        snapshots.append(path)
        return {"head": _TIP}

    assert memo.classifier(_ID, fetch=False) is go.classify_worktree
    _classify(worktree, tier=None)
    assert _calls(fake, lambda: _classify(worktree, tier=None)) == ["rev-parse", "status"]
    for _ in range(2):
        memo.snapshot(str(worktree), _ID, observe)
    assert len(snapshots) == 2


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize(
    ("tier", "status", "max_after"),
    [(memo.HOT, "active", 120), (memo.WARM, "active", 16), (memo.DORMANT, "finalized", 10)],
)
def test_idle_sweeps_spawn_far_less_git(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
    tier: memo.Tier, status: str, max_after: int,
) -> None:
    """One hour of 30-second sweeps over one unchanged worktree."""
    _common, _git_dir, worktree = layout

    def observe(_path: str) -> dict[str, str]:
        fake("status", "--porcelain=v2")
        return {"head": _TIP}

    def sweeps(scoped: bool) -> int:
        memo.clear()
        git_classification_memo.clear()
        fake.calls = []
        for _ in range(120):
            def sweep() -> None:
                _classify(worktree, tier=None)
                if status == "finalized":
                    memo.snapshot(str(worktree), _ID, observe)

            if scoped:
                with memo.display_scope({_ID: tier}):
                    sweep()
            else:
                sweep()
            clock.now += 30.0
        return len(fake.calls)

    before, after = sweeps(scoped=False), sweeps(scoped=True)

    # Recorded for the change description: spawns per idle worktree-hour.
    print(f"{tier.name}/{status}: before={before} after={after}")
    assert before >= 240
    assert after <= max_after


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("change", ["commit", "index", "checkout", "root_entry", "exclude"])
def test_changed_stamp_recomputes(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock, change: str,
) -> None:
    common, git_dir, worktree = layout
    first = _classify(worktree)
    assert _calls(fake, lambda: _classify(worktree)) == []
    if change == "commit":
        _ref(common, "refs/heads/worktree/x", _MOVED)
    elif change == "index":
        _touch(git_dir / "index", 5)
    elif change == "checkout":
        _ref(common, "refs/heads/other", _TIP)
        (git_dir / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
        fake.branch = "other"
    elif change == "root_entry":
        (worktree / "new.txt").write_text("x\n", encoding="utf-8")
        _touch(worktree, 5)
    else:
        (common / "info").mkdir()
        (common / "info" / "exclude").write_text("*.log\n", encoding="utf-8")

    assert first.state == WorktreeState.WIP
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_dirty_backstop_rechecks_status_and_drops_on_change(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    _common, _git_dir, worktree = layout
    _classify(worktree)
    clock.now += memo.WARM.dirty_ttl - 1
    assert _calls(fake, lambda: _classify(worktree)) == []
    clock.now += 1
    assert _calls(fake, lambda: _classify(worktree)) == ["status"]
    assert _calls(fake, lambda: _classify(worktree)) == []

    clock.now += memo.WARM.dirty_ttl
    fake.status = " M tracked.txt\n"
    calls = _calls(fake, lambda: _classify(worktree))
    assert calls[:3] == ["status", "rev-parse", "status"]
    assert _classify(worktree).state == WorktreeState.DIRTY


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_upstream_move_is_tolerated_only_within_tier_grace(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, _git_dir, worktree = layout
    _classify(worktree, tier=memo.HOT)
    _ref(common, "refs/remotes/origin/main", _MOVED)
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.HOT))

    memo.clear()
    _classify(worktree, tier=memo.WARM)
    _ref(common, "refs/remotes/origin/main", _BLOB)
    clock.now += memo.WARM.upstream_grace - 1
    assert "rev-parse" not in _calls(fake, lambda: _classify(worktree, tier=memo.WARM))
    clock.now += 1
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.WARM))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("failed_reflog", WorktreeState.UNUSED),
        ("failed_status", WorktreeState.WIP),
    ],
)
def test_answers_the_branch_memo_refuses_are_not_stored(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
    shape: str, expected: WorktreeState,
) -> None:
    _common, _git_dir, worktree = layout
    if shape == "failed_reflog":
        fake.overrides["rev-list"] = "0\t0\n"
        fake.failing.add("reflog")
    else:
        fake.failing.add("status")
    assert _classify(worktree, tier=memo.DORMANT).state is expected
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_patch_equivalent_completed_is_provisionally_reused_only_in_display_scope(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, _git_dir, worktree = layout
    fake.overrides["cherry"] = f"- {_TIP}\n"

    assert _classify(worktree, tier=memo.DORMANT).state is WorktreeState.COMPLETED
    # Consecutive display sweeps reuse the bounded provisional entry without spawning Git.
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []
    # Authoritative classification outside display_scope still recomputes git cherry.
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=None))
    # Point refresh bypasses provisional reuse.
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT, fresh=(_ID,)))
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []
    # Provisional expiry forces recomputation at max(CHERRY_BACKOFF_SECONDS, tier.dirty_ttl).
    clock.now += memo.DORMANT.dirty_ttl
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))
    # Ref movement invalidates immediately even within the provisional window.
    _ref(common, "refs/heads/worktree/x", _MOVED)
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []
    # Upstream movement also invalidates provisional entries immediately, bypassing upstream_grace.
    _ref(common, "refs/remotes/origin/main", _MOVED)
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_same_scope_upstream_cache_observes_loose_override_and_competing_ref(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, _git_dir, worktree = layout
    _pack_upstream(common, _BASE)
    assert _classify(worktree, tier=memo.HOT).state is WorktreeState.WIP

    # 1. Consecutive packed-refs replacements within one scope invalidate every time.
    with memo.display_scope({_ID: memo.HOT}):
        assert _calls(fake, lambda: _classify(worktree, tier=None)) == []
        for idx, oid in enumerate((_MOVED, _BLOB, _BASE), start=1):
            packed_tmp = common / f"packed-refs.new.{idx}"
            packed_tmp.write_text(f"{oid} refs/remotes/origin/main\n", encoding="utf-8")
            packed_tmp.replace(common / "packed-refs")
            assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=None))
            assert _calls(fake, lambda: _classify(worktree, tier=None)) == []

        # 2. Packed-only upstream gains a loose override inside the same display_scope.
        _ref(common, "refs/remotes/origin/main", _MOVED)
        assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=None))
        assert _calls(fake, lambda: _classify(worktree, tier=None)) == []

        # 3. Competing ref makes origin/main ambiguous inside the same display_scope.
        _ref(common, "refs/heads/origin/main", _BLOB)
        assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=None))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_detached_head_with_modelable_branch_is_reused_and_invalidates(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, git_dir, worktree = layout
    (git_dir / "HEAD").write_text(f"{_TIP}\n", encoding="utf-8")
    fake.branch = "HEAD"
    fake.overrides["rev-list"] = "0\t5\n"

    first = _classify(worktree, tier=memo.DORMANT)
    assert first.state is WorktreeState.UNUSED
    assert first.current_branch is None
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []

    # Moving detached HEAD invalidates immediately.
    (git_dir / "HEAD").write_text(f"{_MOVED}\n", encoding="utf-8")
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []

    # Moving the recorded branch ref invalidates immediately.
    _ref(common, "refs/heads/worktree/x", _MOVED)
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))

    # Missing recorded branch ref makes detached HEAD unmodelable (never stored).
    (common / "refs" / "heads" / "worktree" / "x").unlink()
    _classify(worktree, tier=memo.DORMANT)
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_ambiguous_upstream_is_not_stored(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, _git_dir, worktree = layout
    # ``origin/main`` now names both a tag and a remote-tracking ref.
    _ref(common, "refs/tags/origin/main", _BASE)
    _classify(worktree, tier=memo.HOT)
    _ref(common, "refs/remotes/origin/main", _MOVED)
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.HOT))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_active_answers_track_head_only(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    common, git_dir, worktree = layout
    info = _classify(worktree, active=True)
    _touch(git_dir / "index", 5)
    _ref(common, "refs/remotes/origin/main", _MOVED)
    clock.now += memo.WARM.dirty_ttl

    assert info.state == WorktreeState.ACTIVE
    assert _calls(fake, lambda: _classify(worktree, active=True)) == []
    (git_dir / "HEAD").write_text(f"{_TIP}\n", encoding="utf-8")
    assert _calls(fake, lambda: _classify(worktree, active=True)) == ["rev-parse"]


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("shape", ["corrupt_head", "reported_branch", "symbolic_outside_heads", "reftable"])
def test_unmodelled_checkouts_are_not_stored(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock, shape: str,
) -> None:
    common, git_dir, worktree = layout
    if shape == "corrupt_head":
        (git_dir / "HEAD").write_text("not-a-valid-oid\n", encoding="utf-8")
        fake.branch = "HEAD"
    elif shape == "reported_branch":
        fake.branch = "heads/worktree/x"
    elif shape == "symbolic_outside_heads":
        (git_dir / "HEAD").write_text("ref: refs/remotes/origin/main\n", encoding="utf-8")
    else:
        (common / "reftable").mkdir()
    _classify(worktree)

    assert "rev-parse" in _calls(fake, lambda: _classify(worktree))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_fetch_and_point_refresh_bypass_reuse(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _common, _git_dir, worktree = layout
    _classify(worktree)

    # A point refresh observes Git and replaces the entry idle sweeps reuse.
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, fresh=(_ID,)))
    assert _calls(fake, lambda: _classify(worktree)) == []

    def fetching(*args: str, **options: typing.Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "fetch":
            fake.calls.append("fetch")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        return fake(*args, **options)

    monkeypatch.setattr(go, "git", fetching)
    assert _calls(fake, lambda: _classify(worktree, fetch=True))[:2] == ["rev-parse", "fetch"]


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_failed_point_refresh_leaves_no_stale_classification(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    _common, _git_dir, worktree = layout
    assert _classify(worktree, tier=memo.DORMANT).state is WorktreeState.WIP
    fake.failing.add("status")
    _classify(worktree, tier=memo.DORMANT, fresh=(_ID,))
    fake.failing.clear()
    # The next sweep observes Git instead of restoring the pre-refresh answer.
    assert "rev-parse" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_failed_point_refresh_leaves_no_stale_snapshot(
    layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    _common, _git_dir, worktree = layout
    computed: list[str] = []

    def observe(path: str) -> dict[str, str]:
        computed.append(path)
        return {"head": _TIP}

    def failing(path: str) -> dict[str, str]:
        computed.append(path)
        raise go.GitError(["git", "status"], 128, "transient")

    def snap(compute: typing.Callable[[str], dict[str, str]], fresh: tuple[str, ...] = ()) -> object:
        with memo.display_scope({_ID: memo.DORMANT}, fresh=fresh):
            try:
                return memo.snapshot(str(worktree), _ID, compute)
            except go.GitError as error:
                return type(error)

    assert snap(observe) == {"head": _TIP} and len(computed) == 1
    assert snap(failing, fresh=(_ID,)) is go.GitError and len(computed) == 2
    assert snap(observe) == {"head": _TIP} and len(computed) == 3


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_snapshot_reuse_is_bounded_and_skips_transient_failures(
    layout: tuple[Path, Path, Path], clock: _Clock,
) -> None:
    _common, git_dir, worktree = layout
    computed: list[str] = []

    def refuse(path: str) -> dict[str, str]:
        computed.append(path)
        raise ValueError("Cannot record finalized checkout: uncommitted content")

    def failing(path: str) -> dict[str, str]:
        computed.append(path)
        raise go.GitError(["git", "status"], 128, "transient")

    def snap(compute: typing.Callable[[str], dict[str, str]], tier: memo.Tier = memo.DORMANT) -> object:
        with memo.display_scope({_ID: tier}):
            try:
                return memo.snapshot(str(worktree), _ID, compute)
            except (ValueError, go.GitError) as error:
                return type(error)

    assert snap(refuse) is ValueError and snap(refuse) is ValueError
    assert len(computed) == 1
    clock.now += memo.DORMANT.dirty_ttl
    assert snap(refuse) is ValueError and len(computed) == 2
    _touch(git_dir / "index", 5)
    assert snap(refuse) is ValueError and len(computed) == 3

    memo.clear()
    assert snap(failing) is go.GitError and snap(failing) is go.GitError
    assert len(computed) == 5


@pytest.mark.portfolio_tier("T1")
def test_tiers_follow_demand() -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @dataclasses.dataclass
    class Record:
        worktree_id: str
        worktree_path: str
        status: str = "active"
        started_at: str = ""
        last_resumed_at: str = ""

    def iso(seconds: float) -> str:
        return (now - timedelta(seconds=seconds)).isoformat()

    records = [
        Record("live", "/w/live", started_at=iso(10 * 86400)),
        Record("attached", "/w/attached", started_at=iso(10 * 86400)),
        Record("unknown-clients", "/w/unknown", started_at=iso(10 * 86400)),
        Record("recent", "/w/recent", started_at=iso(60)),
        Record("idle", "/w/idle", started_at=iso(3600)),
        Record("old", "/w/old", last_resumed_at=iso(2 * 86400)),
        Record("finalized", "/w/finalized", status="finalized", started_at=iso(60)),
        Record("undated", "/w/undated"),
    ]
    ctx = SessionContext(active_sessions={"/w/live": ["s"]})
    mux = {
        "attached": MuxInfo(exists=True, clients=1),
        "unknown-clients": MuxInfo(exists=True, clients=None),
        "idle": MuxInfo(exists=True, clients=0),
    }

    assigned = memo.tiers(records, ctx, mux, now=now)
    assert {key: tier.name for key, tier in assigned.items()} == {
        "live": "hot", "attached": "hot", "unknown-clients": "hot", "recent": "hot",
        "idle": "warm", "old": "dormant", "finalized": "dormant", "undated": "hot",
    }
    assert {tier.name for tier in memo.tiers(records, ctx, None, now=now).values()} == {"hot"}


@pytest.mark.portfolio_tier("T1")
def test_tiers_keep_bridge_and_active_claimed_worktrees_hot_while_cold_stay_dormant() -> None:
    from agent_worktrees.tracking_claims import ResourceClaim

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=5)).isoformat()

    @dataclasses.dataclass
    class Record:
        worktree_id: str
        worktree_path: str
        status: str = "active"
        started_at: str = old_ts
        last_resumed_at: str = old_ts
        repo: str = "proj"
        execution_machine: str = "m"
        resources: tuple[ResourceClaim, ...] = ()

    records = [
        Record(
            "active-parent", "/w/parent",
            resources=(
                ResourceClaim(kind="worktree", ref="m/proj/claimed-child", state="active"),
                ResourceClaim(kind="worktree", ref="m/other-proj/same-id-local", state="active"),
                ResourceClaim(kind="worktree", ref="other-machine/proj/remote-id-local", state="active"),
                ResourceClaim(kind="worktree", ref="m/proj/settled-child", state="released"),
            ),
        ),
        Record("claimed-child", "/w/claimed"),
        Record("same-id-local", "/w/same-id-local"),
        Record("remote-id-local", "/w/remote-id-local"),
        Record("settled-child", "/w/settled"),
        Record("cross-claimed", "/w/cross"),
        Record("bridge-live", "/w/bridge"),
        Record("bare-orphan", "/w/bare"),
        Record(
            "cold-parent", "/w/cold-parent",
            resources=(ResourceClaim(kind="worktree", ref="m/proj/cold-child", state="active"),),
        ),
        Record("cold-child", "/w/cold-child"),
    ]
    ctx = SessionContext(active_sessions={"/w/parent": ["s"]})
    assigned = memo.tiers(
        records, ctx, {}, now=now,
        bridge_live_wts={"bridge-live"},
        bare_orphan_wts={"bare-orphan"},
        claimed_worktree_ids={"cross-claimed"},
    )
    assert {key: tier.name for key, tier in assigned.items()} == {
        "active-parent": "hot",
        "claimed-child": "hot",
        "same-id-local": "dormant",
        "remote-id-local": "dormant",
        "settled-child": "dormant",
        "cross-claimed": "hot",
        "bridge-live": "hot",
        "bare-orphan": "hot",
        "cold-parent": "dormant",
        "cold-child": "dormant",
    }

    # Passive (archived / finalized) records stay DORMANT even when claimed, unless directly live.
    passive_records = [
        Record("active-parent", "/w/parent", resources=(
            ResourceClaim(kind="worktree", ref="m/proj/claimed-archived", state="active"),
            ResourceClaim(kind="worktree", ref="m/proj/claimed-finalized", state="active"),
        )),
        Record("claimed-archived", "/w/arch", status="archived"),
        Record("claimed-finalized", "/w/fin", status="finalized"),
        Record("cross-claimed-archived", "/w/cross-arch", status="archived"),
        Record("finalized-with-live-session", "/w/fin-live", status="finalized"),
    ]
    passive_ctx = SessionContext(active_sessions={"/w/parent": ["s1"], "/w/fin-live": ["s2"]})
    passive_assigned = memo.tiers(
        passive_records, passive_ctx, {}, now=now,
        claimed_worktree_ids={"cross-claimed-archived"},
    )
    assert {key: tier.name for key, tier in passive_assigned.items()} == {
        "active-parent": "hot",
        "claimed-archived": "dormant",
        "claimed-finalized": "dormant",
        "cross-claimed-archived": "dormant",
        "finalized-with-live-session": "hot",
    }


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_cherry_timeout_backoff_skips_repeat_timeouts_in_display_sweeps_and_bypasses_on_fresh(
    fake: _FakeGit, layout: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _common, _git_dir, worktree = layout
    fake.overrides["rev-list"] = f"1\t{go._CHERRY_MAX_BEHIND + 50}\n"
    cherry_calls = 0

    def timeout_first(*args: str, **options: typing.Any) -> subprocess.CompletedProcess[str]:
        nonlocal cherry_calls
        if args and args[0] == "cherry":
            cherry_calls += 1
            if cherry_calls == 1:
                raise subprocess.TimeoutExpired(["git", *args], go._FAR_BEHIND_CHERRY_TIMEOUT)
            return subprocess.CompletedProcess(["git", *args], 0, f"- {_TIP}\n", "")
        return fake(*args, **options)

    monkeypatch.setattr(go, "git", timeout_first)
    assert _classify(worktree, tier=memo.DORMANT).state == WorktreeState.WIP
    assert cherry_calls == 1
    # Consecutive dormant sweep reuses the provisional display fallback with zero Git spawns.
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []
    assert cherry_calls == 1
    # Authoritative classification outside display_scope does not reuse the provisional fallback.
    assert _classify(worktree, tier=None).state == WorktreeState.COMPLETED
    assert cherry_calls == 2
    # Reset and verify explicit point refresh clears backoff and bypasses provisional reuse.
    memo.clear()
    git_classification_memo.clear()
    cherry_calls = 0
    assert _classify(worktree, tier=memo.DORMANT).state == WorktreeState.WIP
    assert _classify(worktree, tier=memo.DORMANT, fresh=(_ID,)).state == WorktreeState.COMPLETED
    assert cherry_calls == 2


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_provisional_fallback_outlives_cherry_backoff_until_the_tier_dirty_window(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _common, _git_dir, worktree = layout
    fake.overrides["rev-list"] = f"1\t{go._CHERRY_MAX_BEHIND + 50}\n"
    monkeypatch.setattr(git_classification_memo, "time", types.SimpleNamespace(monotonic=clock))

    def cherry_times_out(*args: str, **options: typing.Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "cherry":
            fake.calls.append("cherry")
            raise subprocess.TimeoutExpired(["git", *args], go._FAR_BEHIND_CHERRY_TIMEOUT)
        return fake(*args, **options)

    monkeypatch.setattr(go, "git", cherry_times_out)
    backoff = git_classification_memo.CHERRY_BACKOFF_SECONDS
    assert memo.DORMANT.dirty_ttl > backoff > memo.HOT.dirty_ttl
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))
    # A roster pass longer than the cherry backoff still reuses the dormant fallback.
    clock.now += backoff + 1
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []
    clock.now += memo.DORMANT.dirty_ttl - backoff - 1
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT))

    # Expiry follows the tier of each lookup, not the tier at store time.
    clock.now += backoff
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.HOT))
    clock.now += backoff - 1
    assert _calls(fake, lambda: _classify(worktree, tier=memo.HOT)) == ["status"]
    clock.now += 1
    assert "cherry" in _calls(fake, lambda: _classify(worktree, tier=memo.HOT))
    clock.now += backoff + 1
    assert _calls(fake, lambda: _classify(worktree, tier=memo.DORMANT)) == []


def _counted_packed_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    reads: list[Path] = []
    original = git_classification_memo._packed_refs

    def counting(common: Path) -> dict[str, str] | None:
        reads.append(common)
        return original(common)

    monkeypatch.setattr(git_classification_memo, "_packed_refs", counting)
    return reads


def _pack_upstream(common: Path, oid: str) -> None:
    (common / "refs" / "remotes" / "origin" / "main").unlink(missing_ok=True)
    (common / "packed-refs").write_text(f"{oid} refs/remotes/origin/main\n", encoding="utf-8")


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_reuse_validation_reads_packed_refs_once_per_scope_across_linked_worktrees(
    layout: tuple[Path, Path, Path], clock: _Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, _git_dir, first = layout
    _pack_upstream(common, _BASE)
    other_dir = common / "worktrees" / "y"
    other_dir.mkdir()
    (other_dir / "HEAD").write_text("ref: refs/heads/worktree/x\n", encoding="utf-8")
    (other_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (other_dir / "index").write_bytes(b"DIRC")
    second = first.parent / "wt-y"
    second.mkdir()
    (second / ".git").write_text(f"gitdir: {other_dir}\n", encoding="utf-8")
    tiers = {"x": memo.DORMANT, "y": memo.DORMANT}
    computed: list[str] = []

    def observe(path: str) -> dict[str, str]:
        computed.append(path)
        return {"head": _TIP}

    def sweep() -> None:
        memo.snapshot(str(first), "x", observe)
        memo.snapshot(str(second), "y", observe)

    with memo.display_scope(tiers):
        sweep()
    assert len(computed) == 2
    reads = _counted_packed_reads(monkeypatch)
    for _ in range(2):
        reads.clear()
        with memo.display_scope(tiers):
            for _ in range(3):
                sweep()
        # Both checkouts name the shared directory through their own ``../..``.
        assert len(reads) == 1
    assert len(computed) == 2
    reads.clear()
    sweep()
    assert len(computed) == 4 and reads == []


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("change", ["replaced", "rewritten_same_size", "rewritten_longer"])
def test_packed_refs_change_within_one_scope_is_observed(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock, change: str,
) -> None:
    common, _git_dir, worktree = layout
    _pack_upstream(common, _BASE)
    packed = common / "packed-refs"

    def classify() -> typing.Any:
        return memo.classifier(_ID, fetch=False)(
            str(worktree), "worktree/x", fetch=False, remote="origin",
            default_branch="main", active_paths=set(),
        )

    with memo.display_scope({_ID: memo.HOT}):
        classify()
        assert _calls(fake, classify) == [] and _calls(fake, classify) == []
        content = f"{_MOVED} refs/remotes/origin/main\n"
        if change == "replaced":
            staged = common / "packed-refs.lock"
            staged.write_text(content, encoding="utf-8")
            os.replace(staged, packed)
        else:
            if change == "rewritten_longer":
                content += f"{_BLOB} refs/tags/v1\n"
            with packed.open("r+", encoding="utf-8") as handle:
                handle.write(content)
            _touch(packed, 5)
        assert "rev-parse" in _calls(fake, classify)


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_point_refresh_reads_packed_refs_directly(
    fake: _FakeGit, layout: tuple[Path, Path, Path], clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common, _git_dir, worktree = layout
    _pack_upstream(common, _BASE)
    _classify(worktree)
    reads = _counted_packed_reads(monkeypatch)
    with memo.display_scope({_ID: memo.WARM}, fresh=(_ID,)):
        def classify() -> None:
            memo.classifier(_ID, fetch=False)(
                str(worktree), "worktree/x", fetch=False, remote="origin",
                default_branch="main", active_paths=set(),
            )

        classify()
        once = len(reads)
        classify()
    assert once >= 2 and len(reads) == 2 * once


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_shared_packed_reads_admit_only_stable_successful_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packed = tmp_path / "packed-refs"
    reads = _counted_packed_reads(monkeypatch)
    shared = memo._PackedReads()

    # Missing stays an empty, modelable map and unreadable stays unmodelable.
    assert shared.get(tmp_path) == {} and shared.get(tmp_path) == {}
    packed.write_bytes(b"\xff\xfe")
    assert shared.get(tmp_path) is None and shared.get(tmp_path) is None
    assert len(reads) == 4

    expected = {"refs/tags/v1": _BASE}
    packed.write_text(f"{_BASE} refs/tags/v1\n", encoding="utf-8")
    real_identity, counted = memo._file_identity, git_classification_memo._packed_refs
    identity = [(1,)]

    def changed_during_read(common: Path) -> dict[str, str] | None:
        identity[0] = (2,)
        return counted(common)

    monkeypatch.setattr(memo, "_file_identity", lambda _target: identity[0])
    monkeypatch.setattr(git_classification_memo, "_packed_refs", changed_during_read)
    assert shared.get(tmp_path) == expected
    # Even when the file reports its earlier identity again, that read is not reused.
    identity[0] = (1,)
    monkeypatch.setattr(git_classification_memo, "_packed_refs", counted)
    reads.clear()
    assert shared.get(tmp_path) == expected and len(reads) == 1
    monkeypatch.setattr(memo, "_file_identity", real_identity)
    reads.clear()
    shared = memo._PackedReads()

    owned = shared.get(tmp_path)
    assert owned == expected and len(reads) == 1
    owned["refs/tags/v1"] = _MOVED
    assert shared.get(tmp_path) == expected and len(reads) == 1
    shared.close()
    assert shared.get(tmp_path) == expected and shared.get(tmp_path) == expected
    assert len(reads) == 3


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_shared_packed_reads_scan_replace_refs_once_per_stable_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packed = tmp_path / "packed-refs"
    packed.write_text(f"{_BASE} refs/tags/v1\n", encoding="utf-8")
    scans: list[int] = []
    real_scan = memo._has_replace_refs

    def counting_scan(refs: dict[str, str]) -> bool:
        scans.append(len(refs))
        return real_scan(refs)

    monkeypatch.setattr(memo, "_has_replace_refs", counting_scan)
    shared = memo._PackedReads()

    assert shared.shared(tmp_path) == ({"refs/tags/v1": _BASE}, False)
    assert shared.shared(tmp_path) == ({"refs/tags/v1": _BASE}, False)
    assert scans == [1]

    packed.write_text(f"{_BASE} refs/tags/v1\n{_MOVED} refs/replace/{_BASE}\n", encoding="utf-8")
    _touch(packed, 5)
    rewritten = shared.shared(tmp_path)
    assert rewritten is not None and rewritten[1] is True
    assert scans == [1, 2]


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("shared", [True, False])
def test_packed_replace_refs_leave_the_layout_unmodelled(
    layout: tuple[Path, Path, Path], shared: bool,
) -> None:
    common, _git_dir, worktree = layout
    reads = memo._PackedReads() if shared else None
    assert memo._layout(worktree, reads) is not None
    (common / "packed-refs").write_text(f"{_MOVED} refs/replace/{_BASE}\n", encoding="utf-8")
    assert memo._layout(worktree, reads) is None


def _git(cwd: Path, *args: str) -> None:
    result = _REAL_GIT(*args, cwd=str(cwd), check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def _commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text(f"{name}\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", f"Add {name}")


def _settle(worktree: Path) -> None:
    """Age working files so ``git status`` stops rewriting a racily clean index.

    Without this, every status in the same second as the last write rewrites
    the index, which correctly changes the stamp and prevents reuse.
    """
    past = (os.stat(worktree).st_mtime_ns // 1_000_000_000 - 10) * 1_000_000_000
    for entry in worktree.rglob("*"):
        if entry.is_file() and entry.name != ".git":
            os.utime(entry, ns=(past, past))
    _git(worktree, "update-index", "-q", "--refresh")


@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_stamps_track_real_repository_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: _Clock,
) -> None:
    environment = go.repository_identity_env()
    for name in set(os.environ) - set(environment):
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo, worktree = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-q", "-b", "main")
    _commit(repo, "base.txt")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "worktree", "add", "-q", "-b", "worktree/x", str(worktree), "origin/main")
    _commit(worktree, "feature.txt")
    _settle(worktree)
    calls: list[str] = []

    def counting_git(*args: str, **options: typing.Any) -> typing.Any:
        calls.append(args[1] if args[0] == "--no-pager" else args[0])
        return _REAL_GIT(*args, **options)

    def classify() -> tuple[WorktreeState, list[str]]:
        calls.clear()
        monkeypatch.setattr(go, "git", counting_git)
        info = _classify(worktree)
        monkeypatch.setattr(go, "git", _REAL_GIT)
        return info.state, list(calls)

    cold, warm = classify(), classify()
    _commit(worktree, "more.txt")
    _settle(worktree)
    committed, settled = classify(), classify()
    (worktree / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    untracked = classify()
    staged_root = worktree / "scratch.txt"
    _git(worktree, "add", staged_root.name)
    staged = classify()

    assert cold[0] == warm[0] == committed[0] == WorktreeState.WIP
    assert "rev-list" in cold[1] and warm[1] == []
    assert "rev-list" in committed[1] and settled[1] == []
    assert untracked[0] == WorktreeState.DIRTY and "status" in untracked[1]
    assert staged[0] == WorktreeState.DIRTY and "status" in staged[1]
