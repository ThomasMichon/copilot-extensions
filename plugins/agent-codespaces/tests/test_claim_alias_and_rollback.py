"""Tests for same-holder alias verification, path normalization, and fresh-claim rollback."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_codespaces import __main__ as cli
from agent_codespaces import claim_admission
from agent_codespaces import coordination as coord
from agent_codespaces import copilot_venue
from agent_codespaces import lease as lease_mod


_TOK1 = "a" * 40
_TOK2 = "b" * 40
_TOK3 = "c" * 40


@pytest.fixture
def isolated_leases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(lease_mod, "LEASE_FILE", tmp_path / "leases.json")
    monkeypatch.setattr(lease_mod, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(lease_mod, "_LOCK_FILE", tmp_path / "leases.lock")
    monkeypatch.setattr(lease_mod, "_DEPLOY_HOLDS_FILE", tmp_path / "deploy-holds.json")
    monkeypatch.setattr(lease_mod, "ensure_runtime_dir", lambda: None)
    monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
    return tmp_path


def _seed_alias_claim(
    monkeypatch: pytest.MonkeyPatch,
    *,
    codespace: str = "cs-1",
    effort_label: str = "my-effort",
    holder_ref: str = "m/p/wt-1",
    token: str = _TOK1,
) -> lease_mod.Lease:
    lease_mod.borrow(effort_label, codespace)
    monkeypatch.setattr(
        coord, "preflight",
        lambda holder: coord.PreflightResult("ready"),
    )
    monkeypatch.setattr(
        coord, "acquire",
        lambda cs, holder, **kw: coord.L2Result("ok", token=token),
    )
    monkeypatch.setattr(coord, "journal_obligation", lambda cs, holder: True)
    return lease_mod.claim(
        codespace,
        effort_label,
        active={"/wt/wt-1"},
        holder_ref=holder_ref,
        journal=True,
    )


def _make_wt(tmp_path: Path, name: str = "wt-1") -> str:
    wt = tmp_path / name
    wt.mkdir(exist_ok=True)
    return str(wt)


def test_same_holder_verified_alias_continues_and_rotates_token(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Relocated / custom-path directory whose basename != worktree_id ("wt-1")
    # must still be accepted when authoritative owner_ref + owner_worktree_dir match.
    wt_path = _make_wt(isolated_leases, "custom-checkout-dir")
    requested_path = wt_path.swapcase() if sys.platform == "win32" else wt_path
    initial = _seed_alias_claim(monkeypatch)
    seen_timeouts: list[tuple[str, float | None]] = []

    def fake_owner_ref(explicit: str | None = None, session_id: str | None = None) -> str:
        assert coord._RUN_CWD.get() == requested_path
        seen_timeouts.append(("owner_ref", coord._RUN_TIMEOUT.get()))
        return "m/p/wt-1"

    def fake_owner_dir(*, session_id: str | None = None) -> str:
        assert coord._RUN_CWD.get() == requested_path
        seen_timeouts.append(("owner_worktree_dir", coord._RUN_TIMEOUT.get()))
        return wt_path

    def fake_inspect(name: str) -> dict[str, Any]:
        seen_timeouts.append(("inspect", coord._RUN_TIMEOUT.get()))
        return {
            "state": "leased",
            "live": True,
            "holder": "m/p/wt-1#sess-2",
            "token": _TOK1,
        }

    def fake_renew(name: str, token: str, **kw: Any) -> coord.L2Result:
        seen_timeouts.append(("renew", coord._RUN_TIMEOUT.get()))
        assert token == _TOK1
        return coord.L2Result("ok", token=_TOK2)

    monkeypatch.setattr(coord, "owner_ref", fake_owner_ref)
    monkeypatch.setattr(coord, "owner_worktree_dir", fake_owner_dir)
    monkeypatch.setattr(coord, "inspect", fake_inspect)
    monkeypatch.setattr(coord, "renew", fake_renew)
    monkeypatch.setattr(
        coord, "acquire",
        lambda *a, **k: pytest.fail("alias continuation must renew, not re-acquire"),
    )

    receipt = claim_admission.claim_with_receipt(
        "cs-1",
        requested_path,
        active={wt_path},
        holder_ref="m/p/wt-1",
    )
    assert receipt.lease.worktree == requested_path
    assert receipt.lease.lease_token == _TOK2
    assert receipt.lease.acquired_at == initial.acquired_at
    assert receipt.created_local is False
    assert receipt.acquired_l2 is False
    # Read-only checks are bounded; mutating CAS renew uses standard timeout.
    assert seen_timeouts == [
        ("owner_ref", claim_admission._ALIAS_VERIFY_TIMEOUT),
        ("owner_worktree_dir", claim_admission._ALIAS_VERIFY_TIMEOUT),
        ("inspect", claim_admission._ALIAS_VERIFY_TIMEOUT),
        ("renew", None),
    ]
    assert coord._RUN_TIMEOUT.get() is None

    stored = lease_mod.get_lease("cs-1")
    assert stored is not None
    assert stored.worktree == requested_path
    assert stored.lease_token == _TOK2


def test_alias_rejects_mismatched_local_owner_path_or_foreign_project(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_alias_claim(monkeypatch)
    before = lease_mod.LEASE_FILE.read_bytes()
    wt_root = _make_wt(isolated_leases, "wt-1")
    wt_subdir = isolated_leases / "wt-1" / "subdir"
    wt_subdir.mkdir(parents=True)
    other_wt = _make_wt(isolated_leases, "wt-victim")
    same_leaf = isolated_leases / "other-proj" / "wt-1"
    same_leaf.mkdir(parents=True)

    monkeypatch.setattr(
        coord, "inspect",
        lambda *a, **k: pytest.fail("must reject unbound owner before inspect"),
    )
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_root)

    # Different worktree path supplied via --effort must be rejected.
    with pytest.raises(lease_mod.ClaimConflict):
        lease_mod.claim("cs-1", other_wt, active={other_wt}, holder_ref="m/p/wt-1")

    # Subdirectory inside the worktree must be rejected (not authoritative root).
    with pytest.raises(lease_mod.ClaimConflict):
        lease_mod.claim("cs-1", str(wt_subdir), active={wt_root}, holder_ref="m/p/wt-1")

    # Non-existent path must be rejected even with matching leaf name.
    missing = str(isolated_leases / "missing" / "wt-1")
    with pytest.raises(lease_mod.ClaimConflict):
        lease_mod.claim("cs-1", missing, active={missing}, holder_ref="m/p/wt-1")

    # Same leaf directory in a DIFFERENT project must be rejected via cwd-scoped owner_ref.
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/other-proj/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: str(same_leaf))
    with pytest.raises(lease_mod.ClaimConflict):
        lease_mod.claim("cs-1", str(same_leaf), active={str(same_leaf)}, holder_ref="m/p/wt-1")

    assert lease_mod.LEASE_FILE.read_bytes() == before


def test_alias_persists_rotated_token_when_l1_ttl_crosses_during_renewal(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    _seed_alias_claim(monkeypatch)
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_path)
    monkeypatch.setattr(
        coord, "inspect",
        lambda name: {"state": "leased", "live": True, "holder": "m/p/wt-1", "token": _TOK1},
    )

    real_time = time.time
    clock = [real_time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def slow_renew(name: str, token: str, **kw: Any) -> coord.L2Result:
        # Advance clock past L1 TTL before the second lock block runs _prune().
        clock[0] += lease_mod.DEFAULT_TTL + 60.0
        return coord.L2Result("ok", token=_TOK2)

    monkeypatch.setattr(coord, "renew", slow_renew)

    claimed = lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    assert claimed.worktree == wt_path
    assert claimed.lease_token == _TOK2
    stored = lease_mod.get_lease("cs-1")
    assert stored is not None
    assert stored.worktree == wt_path
    assert stored.lease_token == _TOK2


@pytest.mark.parametrize(
    "shared",
    [
        None,
        {"state": "leased", "live": True, "holder": "m/p/wt-2", "token": _TOK1},
        {"state": "leased", "live": True, "holder": "other/p/wt-1", "token": _TOK1},
        {"state": "leased", "live": True, "holder": "m/other/wt-1", "token": _TOK1},
        {"state": "leased", "live": False, "holder": "m/p/wt-1", "token": _TOK1},
        {"state": "leased", "live": True, "holder": "m/p/wt-1", "token": _TOK3},
        {"state": "released", "live": False, "holder": "m/p/wt-1", "token": _TOK1},
    ],
)
def test_alias_verification_fails_closed_on_unconfirmed_shared_state(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared: dict[str, Any] | None,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    _seed_alias_claim(monkeypatch)
    before = lease_mod.LEASE_FILE.read_bytes()
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_path)
    monkeypatch.setattr(coord, "inspect", lambda name: shared)
    monkeypatch.setattr(
        coord, "renew",
        lambda *a, **k: pytest.fail("renew must not run when inspect does not confirm"),
    )

    with pytest.raises(lease_mod.ClaimConflict) as ei:
        lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    assert ei.value.holder == "my-effort"
    assert lease_mod.LEASE_FILE.read_bytes() == before


def test_legacy_tokenless_bare_label_never_auto_adopts(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    lease_mod.claim("cs-1", "my-effort", active={wt_path}, coordinate=False)
    monkeypatch.setattr(
        coord, "inspect",
        lambda *a, **k: pytest.fail("tokenless legacy claim must not consult inspect"),
    )
    with pytest.raises(lease_mod.ClaimConflict) as ei:
        lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    assert ei.value.holder == "my-effort"


@pytest.mark.parametrize(
    "renew_result",
    [
        coord.L2Result("unavailable", detail="timeout"),
        coord.L2Result("conflict", holder="m/p/wt-1", state="leased", live=True, token=_TOK3),
        coord.L2Result("ok", token="short-invalid"),
    ],
)
def test_alias_renewal_requires_confirmed_valid_cas_token(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
    renew_result: coord.L2Result,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    _seed_alias_claim(monkeypatch)
    before = lease_mod.LEASE_FILE.read_bytes()
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_path)
    monkeypatch.setattr(
        coord, "inspect",
        lambda name: {"state": "leased", "live": True, "holder": "m/p/wt-1", "token": _TOK1},
    )
    monkeypatch.setattr(coord, "renew", lambda name, tok, **kw: renew_result)

    with pytest.raises(lease_mod.ClaimAdmissionRejected):
        lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    assert lease_mod.LEASE_FILE.read_bytes() == before


def test_alias_aborts_without_releasing_preexisting_l2_if_local_row_mutated(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    _seed_alias_claim(monkeypatch)
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_path)
    monkeypatch.setattr(
        coord, "inspect",
        lambda name: {"state": "leased", "live": True, "holder": "m/p/wt-1", "token": _TOK1},
    )

    def mutating_renew(name: str, token: str, **kw: Any) -> coord.L2Result:
        with lease_mod._lease_lock():
            records = lease_mod._read_leases()
            records[name].worktree = "/wt/other"
            records[name].lease_token = _TOK3
            lease_mod._write_leases(records)
        return coord.L2Result("ok", token=_TOK2)

    monkeypatch.setattr(coord, "renew", mutating_renew)
    monkeypatch.setattr(
        coord, "release",
        lambda *a, **k: pytest.fail("must not release pre-existing L2 generation"),
    )

    with pytest.raises(lease_mod.ClaimAdmissionRejected, match="changed during claim verification"):
        lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    stored = lease_mod.get_lease("cs-1")
    assert stored is not None
    assert stored.worktree == "/wt/other"
    assert stored.lease_token == _TOK3


def test_alias_preserves_rotated_token_when_deploy_hold_races_in(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_path = _make_wt(isolated_leases, "wt-1")
    _seed_alias_claim(monkeypatch)
    monkeypatch.setattr(coord, "owner_ref", lambda *a, **k: "m/p/wt-1")
    monkeypatch.setattr(coord, "owner_worktree_dir", lambda **k: wt_path)
    monkeypatch.setattr(
        coord, "inspect",
        lambda name: {"state": "leased", "live": True, "holder": "m/p/wt-1", "token": _TOK1},
    )

    def racing_renew(name: str, token: str, **kw: Any) -> coord.L2Result:
        now = time.time()
        hold = lease_mod.DeployHold(
            codespace=name,
            operation="stop",
            token="hold-tok",
            pid=os.getpid(),
            host=lease_mod._this_host(),
            environment=lease_mod._this_environment(),
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + 60,
        )
        with lease_mod._lease_lock():
            lease_mod._write_records(lease_mod._DEPLOY_HOLDS_FILE, {name: hold})
        return coord.L2Result("ok", token=_TOK2)

    monkeypatch.setattr(coord, "renew", racing_renew)

    with pytest.raises(lease_mod.ProviderAdmissionError, match="provider stop is in progress"):
        lease_mod.claim("cs-1", wt_path, active={wt_path}, holder_ref="m/p/wt-1")
    stored = lease_mod.get_lease("cs-1")
    assert stored is not None
    assert stored.worktree == "my-effort"
    assert stored.lease_token == _TOK2


def test_same_owner_normalizes_absolute_paths_and_release_matches(
    isolated_leases: Path,
    tmp_path: Path,
) -> None:
    wt = tmp_path / "wt-norm"
    wt.mkdir()
    raw = str(wt)
    variant = raw.swapcase() + os.sep if sys.platform == "win32" else raw + os.sep

    first = lease_mod.claim("cs-norm", raw, active={raw}, coordinate=False)
    second = lease_mod.claim("cs-norm", variant, active={raw}, coordinate=False)
    assert second.acquired_at == first.acquired_at
    assert lease_mod._worktree_alive(variant, {raw}) is True
    assert lease_mod.release_claim("cs-norm", raw) is True
    assert lease_mod.get_lease("cs-norm") is None


def test_rollback_fresh_connect_claim_never_releases_adopted_l2_and_settles_tokenless(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Adopted L2 (created_local=True, acquired_l2=False, non-empty lease_token) must NOT roll back.
    adopted_lease = lease_mod.Lease(
        codespace="cs-adopted", effort="", pid=os.getpid(), host=lease_mod._this_host(),
        acquired_at=1.0, heartbeat_at=1.0, worktree="/wt/a", lease_token=_TOK1,
    )
    adopted_receipt = claim_admission.ClaimReceipt(
        lease=adopted_lease, created_local=True, acquired_l2=False, prior_lease=None,
    )
    monkeypatch.setattr(
        lease_mod, "release_claim",
        lambda *a, **k: pytest.fail("must not release adopted L2 claim"),
    )
    assert claim_admission.rollback_fresh_connect_claim("cs-adopted", adopted_receipt, "m/p/a") is False

    # Tokenless fresh claim settles BEFORE deleting local custody under claim_guard,
    # and retains local custody for retry when settlement is not confirmed.
    from agent_codespaces import claim_return

    settled: list[tuple[str, str, bool, bool]] = []
    guard_events: list[str] = []
    settle_ok = [False]

    from contextlib import contextmanager

    @contextmanager
    def spy_guard(name: str) -> Any:
        guard_events.append(f"enter:{name}")
        try:
            yield
        finally:
            guard_events.append(f"exit:{name}")

    def fake_settle(
        name: str, holder: str, *, released: bool = False, confirmed: bool = False,
    ) -> bool:
        guard_events.append("settle")
        settled.append((name, holder, released, confirmed))
        return settle_ok[0]

    def fake_release(name: str, owner: str, expected: Any) -> bool:
        guard_events.append("release")
        return True

    tokenless = lease_mod.claim("cs-tokless", "/wt/a", active={"/wt/a"}, coordinate=False)
    tokenless_receipt = claim_admission.ClaimReceipt(
        lease=tokenless, created_local=True, acquired_l2=False, prior_lease=None,
    )
    monkeypatch.setattr("agent_codespaces.claim_guard.claim_guard", spy_guard)
    monkeypatch.setattr(claim_return, "_release_claim", fake_release)
    monkeypatch.setattr(coord, "settle_obligation", fake_settle)

    # First attempt: settlement fails and ledger is unreadable -> local row retained.
    monkeypatch.setattr(
        "agent_codespaces.driving_worktrees._qualified_claim_states",
        lambda holder: (_ for _ in ()).throw(RuntimeError("ledger unreadable")),
    )
    assert claim_admission.rollback_fresh_connect_claim("cs-tokless", tokenless_receipt, "m/p/a") is False
    assert lease_mod.get_lease("cs-tokless") == tokenless
    assert guard_events == ["enter:cs-tokless", "settle", "exit:cs-tokless"]

    # Second attempt: settlement fails and ledger still shows active -> local row retained.
    guard_events.clear()
    monkeypatch.setattr(
        "agent_codespaces.driving_worktrees._qualified_claim_states",
        lambda holder: {"cs-tokless": "active"},
    )
    assert claim_admission.rollback_fresh_connect_claim("cs-tokless", tokenless_receipt, "m/p/a") is False
    assert lease_mod.get_lease("cs-tokless") == tokenless
    assert guard_events == ["enter:cs-tokless", "settle", "exit:cs-tokless"]

    # Third attempt: settlement fails (not_found after failed best-effort journaling),
    # but complete qualified ledger confirms absence -> local row cleaned up.
    guard_events.clear()
    monkeypatch.setattr(
        "agent_codespaces.driving_worktrees._qualified_claim_states",
        lambda holder: {},
    )
    assert claim_admission.rollback_fresh_connect_claim("cs-tokless", tokenless_receipt, "m/p/a") is True
    assert guard_events == ["enter:cs-tokless", "settle", "release", "exit:cs-tokless"]

    # Retry once settlement succeeds -> settle runs BEFORE release under claim_guard.
    guard_events.clear()
    settle_ok[0] = True
    assert claim_admission.rollback_fresh_connect_claim("cs-tokless", tokenless_receipt, "m/p/a") is True
    assert guard_events == ["enter:cs-tokless", "settle", "release", "exit:cs-tokless"]


def test_interrupted_journaling_unwinds_fresh_claim_without_reacquiring_guard(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When L2 degrades (tokenless) and Ctrl-C interrupts journal_obligation,
    # the fresh local claim is rolled back in-place without re-entering claim_guard,
    # while a pre-existing exclusive claim is preserved.
    monkeypatch.setattr(coord, "preflight", lambda holder: coord.PreflightResult("ready"))
    monkeypatch.setattr(coord, "acquire", lambda cs, holder, **kw: coord.L2Result("unavailable"))
    monkeypatch.setattr(coord, "settle_obligation", lambda *a, **k: False)
    monkeypatch.setattr("agent_codespaces.driving_worktrees._qualified_claim_states", lambda holder: {})

    def interrupt_journal(cs: str, holder: str) -> bool:
        raise KeyboardInterrupt()

    monkeypatch.setattr(coord, "journal_obligation", interrupt_journal)

    # Fresh claim is rolled back cleanly (and prior advisory borrow is restored).
    prior_borrow = lease_mod.borrow("effort-j", "cs-j")
    with pytest.raises(KeyboardInterrupt):
        claim_admission.claim_with_receipt(
            "cs-j", "effort-j", active={"/wt/a"}, holder_ref="m/p/a", journal=True,
        )
    assert lease_mod.get_lease("cs-j") == prior_borrow

    # Pre-existing exclusive claim is NOT removed if journaling is interrupted on refresh.
    existing = lease_mod.claim("cs-j2", "/wt/a", active={"/wt/a"}, coordinate=False)
    with pytest.raises(KeyboardInterrupt):
        claim_admission.claim_with_receipt(
            "cs-j2", "/wt/a", active={"/wt/a"}, holder_ref="m/p/a", journal=True,
        )
    retained = lease_mod.get_lease("cs-j2")
    assert retained is not None
    assert retained.worktree == "/wt/a"
    assert retained.acquired_at == existing.acquired_at

    # Pre-existing tokenless exclusive claim that was live at the initial snapshot
    # but crosses TTL while L2 acquisition is unavailable must STILL be treated as
    # pre-existing custody (not fresh), so interrupted journaling preserves it.
    real_time = time.time
    clock = [real_time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    existing_ttl = lease_mod.claim("cs-j3", "/wt/a", active={"/wt/a"}, coordinate=False)

    def slow_unavailable_acquire(cs: str, holder: str, **kw: Any) -> coord.L2Result:
        clock[0] += lease_mod.DEFAULT_TTL + 60.0
        return coord.L2Result("unavailable")

    monkeypatch.setattr(coord, "acquire", slow_unavailable_acquire)
    with pytest.raises(KeyboardInterrupt):
        claim_admission.claim_with_receipt(
            "cs-j3", "/wt/a", active={"/wt/a"}, holder_ref="m/p/a", journal=True,
        )
    retained_ttl = lease_mod.get_lease("cs-j3")
    assert retained_ttl is not None
    assert retained_ttl.worktree == "/wt/a"
    assert retained_ttl.acquired_at == existing_ttl.acquired_at


def test_ssh_target_lock_busy_rolls_back_fresh_claim_restores_borrow_and_preserves_preexisting(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import TargetBusyError, TargetLock
    from ssh_manager.locks import LockHolder

    monkeypatch.setattr(
        cli, "load_merged_config",
        lambda: SimpleNamespace(
            credentials=SimpleNamespace(relay_port=9857),
            connection_owner=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr("agent_codespaces.lifecycle.account_for_codespace", lambda name: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda explicit=None, session_id=None: explicit or "/wt/a")
    monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/a"})
    monkeypatch.setattr(coord, "owner_ref", lambda session_id=None: None)
    busy_holder = LockHolder(pid=99999, op="stdio", target="cs-busy", started_at=0.0)
    monkeypatch.setattr(
        TargetLock, "acquire",
        lambda self, force=False: (_ for _ in ()).throw(TargetBusyError("cs-busy", holder=busy_holder)),
    )

    # Fresh claim with no prior record is cleared on TargetBusyError.
    rc0 = cli.main(["ssh", "cs-busy", "--effort", "effort-a", "--no-relay"])
    assert rc0 == cli._BUSY_EXIT
    assert lease_mod.get_lease("cs-busy") is None

    # Upgrading an existing advisory borrow restores that borrow on TargetBusyError.
    prior_borrow = lease_mod.borrow("effort-a", "cs-busy")
    rc = cli.main(["ssh", "cs-busy", "--effort", "effort-a", "--no-relay"])
    assert rc == cli._BUSY_EXIT
    restored = lease_mod.get_lease("cs-busy")
    assert restored == prior_borrow
    assert restored is not None and restored.worktree == "" and restored.effort == "effort-a"

    # Pre-existing exclusive claim is preserved on TargetBusyError.
    existing = lease_mod.claim("cs-busy", "/wt/a", active={"/wt/a"}, coordinate=False, force=True)
    rc2 = cli.main(["ssh", "cs-busy", "--no-relay"])
    assert rc2 == cli._BUSY_EXIT
    retained = lease_mod.get_lease("cs-busy")
    assert retained is not None
    assert retained.worktree == "/wt/a"
    assert retained.acquired_at == existing.acquired_at


def test_ssh_pre_remote_failure_skips_disconnect_settle_so_rollback_succeeds(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import ConnectionManager, TargetLock

    monkeypatch.setattr(
        cli, "load_merged_config",
        lambda: SimpleNamespace(
            credentials=SimpleNamespace(relay_port=9857),
            connection_owner=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr("agent_codespaces.lifecycle.account_for_codespace", lambda name: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda explicit=None, session_id=None: explicit or "/wt/a")
    monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/a"})
    monkeypatch.setattr(coord, "owner_ref", lambda session_id=None: "m/p/a")
    monkeypatch.setattr(coord, "preflight", lambda holder: coord.PreflightResult("ready"))
    monkeypatch.setattr(coord, "acquire", lambda cs, holder, **kw: coord.L2Result("ok", token=_TOK1))
    monkeypatch.setattr(coord, "journal_obligation", lambda cs, holder: True)
    monkeypatch.setattr(coord, "inspect", lambda cs: {"state": "leased", "live": True, "holder": "m/p/a", "token": _TOK1})
    monkeypatch.setattr(coord, "release", lambda cs, tok, **kw: coord.L2Result("ok"))
    monkeypatch.setattr(
        coord, "_run",
        lambda args, **kw: subprocess.CompletedProcess(
            args, 0,
            json.dumps({
                "version": 1, "machine": "m", "repo": "p", "worktree_id": "a",
                "outbound": [{"kind": "codespace", "ref": "cs-relayfail", "state": "active"}],
            }) if args[:3] == ["--project", "p", "claims"]
            else json.dumps({"worktree_id": "a", "ref": "cs-relayfail", "disposition": "released"}),
            "",
        ),
    )
    monkeypatch.setattr(TargetLock, "acquire", lambda self, force=False: None)
    monkeypatch.setattr(TargetLock, "release", lambda self: None)

    async def ok_connect(self: Any, name: str, source: Any, port_forwards: Any) -> Any:
        return SimpleNamespace(config=SimpleNamespace())

    async def noop_disconnect(self: Any, name: str) -> None:
        return None

    async def fail_fence(*a: Any, **k: Any) -> bool:
        return False

    async def boom_settle(*a: Any, **k: Any) -> bool:
        pytest.fail("disconnect settlement must be skipped when pre-remote rollback is eligible")

    monkeypatch.setattr(ConnectionManager, "ensure_connected", ok_connect)
    monkeypatch.setattr(ConnectionManager, "disconnect", noop_disconnect)
    monkeypatch.setattr(cli, "_check_cross_harness_fence", fail_fence)
    monkeypatch.setattr(cli, "_settle_codespace_on_disconnect", boom_settle)

    rc = cli.main(["ssh", "cs-relayfail", "--effort", "effort-a", "--no-relay"])
    assert rc == cli._BUSY_EXIT
    assert lease_mod.get_lease("cs-relayfail") is None


def test_ssh_rolls_back_on_pre_remote_cancel_and_retains_after_remote_touch(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from ssh_manager import ConnectionManager, TargetLock

    monkeypatch.setattr(
        cli, "load_merged_config",
        lambda: SimpleNamespace(
            credentials=SimpleNamespace(relay_port=9857),
            connection_owner=SimpleNamespace(enabled=False),
        ),
    )
    monkeypatch.setattr("agent_codespaces.lifecycle.account_for_codespace", lambda name: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda explicit=None, session_id=None: explicit or "/wt/a")
    monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/a"})
    monkeypatch.setattr(coord, "owner_ref", lambda session_id=None: None)
    monkeypatch.setattr(TargetLock, "acquire", lambda self, force=False: None)
    monkeypatch.setattr(TargetLock, "release", lambda self: None)

    async def fail_connect(self: Any, name: str, source: Any, port_forwards: Any) -> Any:
        raise asyncio.CancelledError

    async def noop_disconnect(self: Any, name: str) -> None:
        return None

    monkeypatch.setattr(ConnectionManager, "ensure_connected", fail_connect)
    monkeypatch.setattr(ConnectionManager, "disconnect", noop_disconnect)

    with pytest.raises(asyncio.CancelledError):
        cli.main(["ssh", "cs-cancel", "--effort", "effort-a", "--no-relay"])
    assert lease_mod.get_lease("cs-cancel") is None

    # After _check_cross_harness_fence succeeds (remote state touched), failure retains custody.
    async def ok_connect(self: Any, name: str, source: Any, port_forwards: Any) -> Any:
        return SimpleNamespace(config=SimpleNamespace())

    async def ok_fence(*a: Any, **k: Any) -> bool:
        return True

    async def fail_provision(*a: Any, **k: Any) -> Any:
        raise asyncio.CancelledError

    # Cancellation inside _check_cross_harness_fence must retain custody (possible marker write).
    async def cancel_in_fence(*a: Any, **k: Any) -> bool:
        raise asyncio.CancelledError

    monkeypatch.setattr(ConnectionManager, "ensure_connected", ok_connect)
    monkeypatch.setattr(cli, "_check_cross_harness_fence", cancel_in_fence)

    with pytest.raises(asyncio.CancelledError):
        cli.main(["ssh", "cs-fence-cancel", "--effort", "effort-a", "--no-relay"])
    fence_retained = lease_mod.get_lease("cs-fence-cancel")
    assert fence_retained is not None
    assert fence_retained.worktree == "effort-a"

    monkeypatch.setattr(cli, "_check_cross_harness_fence", ok_fence)
    monkeypatch.setattr(cli, "_provision_repo_hooks", fail_provision)

    with pytest.raises(asyncio.CancelledError):
        cli.main(["ssh", "cs-touched", "--effort", "effort-a", "--no-relay"])
    retained = lease_mod.get_lease("cs-touched")
    assert retained is not None
    assert retained.worktree == "effort-a"


def test_copilot_rolls_back_pre_remote_interrupts_and_retains_after_remote_write(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import TargetLock

    monkeypatch.setattr(
        "agent_codespaces.config.load_merged_config",
        lambda: SimpleNamespace(
            credentials=SimpleNamespace(relay_port=9857),
            resolved_workspace_folder_for=lambda repo: "/workspaces/r",
        ),
    )
    monkeypatch.setattr("agent_codespaces.hosting_policy.require_codespace_hosting", lambda *a, **k: None)
    monkeypatch.setattr("agent_codespaces.launch_policy.refused_exit_code", lambda name: None)
    monkeypatch.setattr("agent_codespaces.copilot_detach.plan_for", lambda args, cfg: {"scope_id": "s", "workspace_folder": None})
    monkeypatch.setattr("venue_copilot.live_session_for", lambda scope_id: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda explicit=None, session_id=None: explicit or "/wt/a")
    monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/a"})
    monkeypatch.setattr(coord, "owner_ref", lambda session_id=None: None)
    monkeypatch.setattr(TargetLock, "acquire", lambda self, force=False: None)
    monkeypatch.setattr(TargetLock, "release", lambda self: None)

    ns = argparse.Namespace(
        name="cs-cop-int", worktree_id="wt-1", detach=False, stop=False,
        receiving_support=None, ref_files=None, reverse_forwards=None,
        local_forwards=None, ttl_seconds=None, keep_claim=False, dry_run=False,
        force=False, force_claim=False, effort="effort-a", no_relay=False,
        driver=None, ensure_mux=False,
    )

    # Ctrl-C during read_seed rolls back fresh claim.
    monkeypatch.setattr(
        "agent_codespaces.copilot_detach.read_seed",
        lambda a: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    with pytest.raises(KeyboardInterrupt):
        copilot_venue.cmd_copilot(ns, interactive_ssh=lambda *a, **k: 0)
    assert lease_mod.get_lease("cs-cop-int") is None

    # Ctrl-C during credential preflight rolls back fresh claim.
    monkeypatch.setattr("agent_codespaces.copilot_detach.read_seed", lambda a: None)
    monkeypatch.setattr(
        copilot_venue, "github_credential_preflight",
        lambda name: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    with pytest.raises(KeyboardInterrupt):
        copilot_venue.cmd_copilot(ns, interactive_ssh=lambda *a, **k: 0)
    assert lease_mod.get_lease("cs-cop-int") is None

    # Failure AFTER a remote write was signaled retains custody.
    monkeypatch.setattr(
        copilot_venue, "github_credential_preflight",
        lambda name: SimpleNamespace(ok=True, reason_code="", detail="", remedy=""),
    )

    def remote_writing_probe(name: str) -> None:
        claim_admission.note_remote_mutation()
        raise KeyboardInterrupt()

    monkeypatch.setattr(copilot_venue, "_ensure_agent_bridge_plugin", remote_writing_probe)
    with pytest.raises(KeyboardInterrupt):
        copilot_venue.cmd_copilot(ns, interactive_ssh=lambda *a, **k: 0)
    retained = lease_mod.get_lease("cs-cop-int")
    assert retained is not None
    assert retained.worktree == "effort-a"


def test_copilot_target_lock_busy_rolls_back_fresh_claim_and_keeps_preexisting(
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import TargetBusyError, TargetLock
    from ssh_manager.locks import LockHolder

    monkeypatch.setattr(
        "agent_codespaces.config.load_merged_config",
        lambda: SimpleNamespace(credentials=SimpleNamespace(relay_port=9857)),
    )
    monkeypatch.setattr("agent_codespaces.hosting_policy.require_codespace_hosting", lambda *a, **k: None)
    monkeypatch.setattr("agent_codespaces.launch_policy.refused_exit_code", lambda name: None)
    monkeypatch.setattr("agent_codespaces.copilot_detach.plan_for", lambda args, cfg: {"scope_id": "s", "workspace_folder": None})
    monkeypatch.setattr("venue_copilot.live_session_for", lambda scope_id: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda explicit=None, session_id=None: explicit or "/wt/a")
    monkeypatch.setattr(lease_mod, "active_worktree_ids", lambda: {"/wt/a"})
    monkeypatch.setattr(coord, "owner_ref", lambda session_id=None: None)
    busy_holder = LockHolder(pid=99999, op="copilot", target="cs-cop", started_at=0.0)
    monkeypatch.setattr(
        TargetLock, "acquire",
        lambda self, force=False: (_ for _ in ()).throw(TargetBusyError("cs-cop", holder=busy_holder)),
    )

    ns = argparse.Namespace(
        name="cs-cop", worktree_id="wt-1", detach=False, stop=False,
        receiving_support=None, ref_files=None, reverse_forwards=None,
        local_forwards=None, ttl_seconds=None, keep_claim=False, dry_run=False,
        force=False, force_claim=False, effort="effort-a", no_relay=True,
    )
    assert copilot_venue.cmd_copilot(ns, interactive_ssh=lambda *a, **k: 0) == copilot_venue._BUSY_EXIT
    assert lease_mod.get_lease("cs-cop") is None

    # Pre-existing exclusive claim must be preserved.
    lease_mod.claim("cs-cop", "effort-a", active={"/wt/a"}, coordinate=False)
    assert copilot_venue.cmd_copilot(ns, interactive_ssh=lambda *a, **k: 0) == copilot_venue._BUSY_EXIT
    retained = lease_mod.get_lease("cs-cop")
    assert retained is not None
    assert retained.worktree == "effort-a"
