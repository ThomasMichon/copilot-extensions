"""Regression tests for heartbeat token writeback and fencing-token mismatch diagnostics."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_codespaces import claim_return
from agent_codespaces import coordination as coord
from agent_codespaces import lease

NAME = "cs-mismatch"
OWNER = "/wt/owner"
HOLDER = "m/p/owner"
OTHER_HOLDER = "m/p/other"
T1 = "a" * 40
T2 = "b" * 40
T3 = "c" * 40
GEN = "0123456789abcdef0123456789abcdef"


def _make_lease(token: str, *, heartbeat_at: float | None = None) -> lease.Lease:
    now = time.time() if heartbeat_at is None else heartbeat_at
    return lease.Lease(
        codespace=NAME,
        effort="effort",
        pid=1,
        host=lease._this_host(),
        acquired_at=now,
        heartbeat_at=now,
        worktree=OWNER,
        lease_token=token,
    )


@pytest.fixture
def isolated_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(lease, "LEASE_FILE", tmp_path / "leases.json")
    monkeypatch.setattr(lease, "_LOCK_FILE", tmp_path / "leases.lock")
    monkeypatch.setattr(lease, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(coord, "owner_ref", lambda: HOLDER)
    monkeypatch.setattr(lease, "resolve_owner_worktree", lambda: OWNER)
    monkeypatch.setattr(
        "agent_codespaces.driving_worktrees._qualified_claim_states",
        lambda holder: {},
    )
    return tmp_path


def test_heartbeat_persists_rotated_token_even_if_local_ttl_elapses_during_renew(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    lease._write_leases({NAME: _make_lease(T1, heartbeat_at=1000.0)})

    def slow_renew(key: str, token: str, **kwargs: object) -> coord.L2Result:
        assert key == NAME and token == T1
        # Simulate slow renewal crossing the local TTL boundary.
        clock[0] = 1000.0 + lease.DEFAULT_TTL + 60.0
        return coord.L2Result("ok", token=T2)

    monkeypatch.setattr(coord, "renew", slow_renew)
    assert lease.heartbeat(NAME) is True
    updated = lease._read_leases()[NAME]
    assert updated.lease_token == T2
    assert updated.heartbeat_at == clock[0]


def test_heartbeat_does_not_overwrite_concurrently_rotated_local_token(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    lease._write_leases({NAME: _make_lease(T1)})

    def racing_renew(key: str, token: str, **kwargs: object) -> coord.L2Result:
        lease._write_leases({NAME: _make_lease(T3)})
        return coord.L2Result("ok", token=T2)

    monkeypatch.setattr(coord, "renew", racing_renew)
    assert lease.heartbeat(NAME) is False
    assert lease._read_leases()[NAME].lease_token == T3


@pytest.mark.parametrize(("live", "expected_state"), [(False, "expired"), (True, "live")])
def test_release_claim_same_holder_token_mismatch_reports_actionable_diagnostics_without_tokens(
    monkeypatch: pytest.MonkeyPatch,
    isolated_store: Path,
    live: bool,
    expected_state: str,
) -> None:
    lease._write_leases({NAME: _make_lease(T1)})
    monkeypatch.setattr(
        coord,
        "inspect",
        lambda name: {
            "state": "leased",
            "holder": HOLDER,
            "token": T2,
            "lease_id": GEN,
            "live": live,
        },
    )
    with pytest.raises(RuntimeError) as exc_info:
        claim_return.release_claim(NAME, OWNER)

    message = str(exc_info.value)
    assert message.startswith(f"Shared ownership of '{NAME}' changed; local claim is retained")
    assert f"same holder '{HOLDER}'" in message
    assert f"lease_id '{GEN}'" in message
    assert expected_state in message
    assert "fencing token diverged" in message
    assert f"agent-worktrees lease inspect codespace {NAME}'" in message
    assert "agent-codespaces list --json" in message
    assert "do not force-delete or hand-edit tokens" in message
    assert T1 not in message
    assert T2 not in message
    # Local claim must remain retained.
    assert lease._read_leases()[NAME].lease_token == T1


def test_release_claim_different_holder_via_real_owner_resolver_reports_diagnostics_without_tokens(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    import subprocess

    lease._write_leases({NAME: _make_lease(T1)})
    monkeypatch.setattr(
        coord,
        "inspect",
        lambda name: {
            "state": "leased",
            "holder": OTHER_HOLDER,
            "token": T2,
            "lease_id": GEN,
            "live": True,
        },
    )
    monkeypatch.setattr(
        coord,
        "_run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, '{"owners": []}', ""),
    )
    with pytest.raises(RuntimeError) as exc_info:
        claim_return.release_claim(NAME, OWNER)

    message = str(exc_info.value)
    assert message.startswith(f"Return of '{NAME}' is unconfirmed; original owner and local claim are retained")
    assert OTHER_HOLDER in message
    assert f"lease_id '{GEN}'" in message
    assert "do not interrupt the current owner" in message
    assert f"agent-worktrees lease inspect codespace {NAME}'" in message
    assert "agent-codespaces list --json" in message
    assert T1 not in message
    assert T2 not in message
    assert lease._read_leases()[NAME].lease_token == T1


def test_release_claim_absent_shared_record_via_real_owner_resolver_reports_diagnostics(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    lease._write_leases({NAME: _make_lease(T1)})
    monkeypatch.setattr(coord, "inspect", lambda name: None)
    with pytest.raises(RuntimeError) as exc_info:
        claim_return.release_claim(NAME, OWNER)

    message = str(exc_info.value)
    assert message.startswith(f"Return of '{NAME}' is unconfirmed; original owner and local claim are retained")
    assert "shared lease record is absent or unreadable" in message
    assert f"agent-worktrees lease inspect codespace {NAME}'" in message
    assert "agent-codespaces list --json" in message
    assert T1 not in message
    assert lease._read_leases()[NAME].lease_token == T1


def test_release_claim_shared_released_without_progress_explains_reconciliation(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    lease._write_leases({NAME: _make_lease(T1)})
    monkeypatch.setattr(
        coord,
        "inspect",
        lambda name: {
            "state": "released",
            "holder": HOLDER,
            "lease_id": GEN,
            "live": False,
        },
    )
    with pytest.raises(RuntimeError) as exc_info:
        claim_return.release_claim(NAME, OWNER)

    message = str(exc_info.value)
    assert message.startswith(f"Shared ownership of '{NAME}' changed; local claim is retained")
    assert "already released without local return progress" in message
    assert f"lease_id '{GEN}'" in message
    assert f"agent-worktrees lease inspect codespace {NAME}'" in message
    assert "agent-codespaces list --json" in message
    assert T1 not in message


def test_release_claim_prepared_return_retry_with_unconfirmed_released_record_reports_pending_return(
    monkeypatch: pytest.MonkeyPatch, isolated_store: Path,
) -> None:
    held = _make_lease(T1)
    claim_return.write_leases(
        {NAME: held},
        {
            NAME: {
                "holder": HOLDER,
                "lease": held.__dict__,
                "phase": "prepared",
                "lease_id": GEN,
            },
        },
    )
    monkeypatch.setattr(
        coord,
        "inspect",
        lambda name: {
            "state": "released",
            "holder": HOLDER,
            "lease_id": GEN,
            "live": False,
        },
    )
    with pytest.raises(RuntimeError) as exc_info:
        claim_return.release_claim(NAME, OWNER)

    message = str(exc_info.value)
    assert message.startswith(f"Shared ownership of '{NAME}' changed; local claim is retained")
    assert "already released without confirmed return proof for the pending local return" in message
    assert "without local return progress" not in message
    assert f"lease_id '{GEN}'" in message
    assert T1 not in message
    assert NAME in claim_return.pending_returns()
