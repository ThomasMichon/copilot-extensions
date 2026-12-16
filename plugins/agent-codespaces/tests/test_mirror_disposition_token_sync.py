"""The disposition mirror keeps the local L2 fencing token in step with the shared lease.

``lease renew --disposition`` rotates the shared fencing token. Unless the new
token is written back to ``leases.json``, a later confirmed return sees a
different shared token and refuses with "Shared ownership ... changed".
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import NoReturn

import pytest

from agent_codespaces import claim_return
from agent_codespaces import coordination as coord
from agent_codespaces import lease
from agent_codespaces._peer_launch import ContextRefused

# Captured before the package conftest neutralizes ``coordination.renew``.
REAL_RENEW = coord.renew

NAME = "cs-one"
OWNER = "/wt/a"
HOLDER = "m/p/w"
T1, T2, T3 = "a" * 40, "b" * 40, "c" * 40


def _record(token: str) -> lease.Lease:
    now = time.time()
    return lease.Lease(
        codespace=NAME, effort="effort", pid=1, host=lease._this_host(),
        acquired_at=now, heartbeat_at=now, worktree=OWNER, lease_token=token,
    )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(lease, "LEASE_FILE", tmp_path / "leases.json")
    monkeypatch.setattr(lease, "_LOCK_FILE", tmp_path / "leases.lock")
    monkeypatch.setattr(lease, "ensure_runtime_dir", lambda: None)
    return tmp_path


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch, store: Path) -> list[list[str]]:
    """A shared lease whose ``renew`` rotates the fencing token to ``T2``."""
    lease._write_leases({NAME: _record(T1)})
    state = {"state": "leased", "holder": HOLDER, "token": T1}
    calls: list[list[str]] = []

    def run(args: list[str], *, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        state["token"] = T2
        return subprocess.CompletedProcess(args, 0, json.dumps({"token": T2}), "")

    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "_run", run)
    monkeypatch.setattr(coord, "inspect", lambda name: dict(state))
    monkeypatch.setattr(coord, "owner_ref", lambda: HOLDER)
    monkeypatch.setattr(lease, "resolve_owner_worktree", lambda: OWNER)
    monkeypatch.setattr(
        "agent_codespaces.driving_worktrees._qualified_claim_states", lambda holder: {},
    )
    return calls


def _released(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    tokens: list[str] = []

    def release(name: str, token: str, **kwargs: object) -> coord.L2Result:
        tokens.append(token)
        return coord.L2Result("ok")

    monkeypatch.setattr(coord, "release", release)
    return tokens


def test_rotated_token_is_persisted_so_release_succeeds(
    monkeypatch: pytest.MonkeyPatch, shared: list[list[str]],
) -> None:
    assert lease.mirror_disposition(NAME, "at-rest") is True
    assert shared == [
        ["lease", "renew", "codespace", NAME, "--token", T1, "--disposition", "at-rest"],
    ]
    assert lease.lease_token_for(NAME) == T2
    released = _released(monkeypatch)
    assert claim_return.release_claim(NAME, OWNER) is True
    assert released == [T2]
    assert NAME not in lease._read_leases()


def test_discarded_rotated_token_retains_claim(
    monkeypatch: pytest.MonkeyPatch, shared: list[list[str]],
) -> None:
    """Control: the token-discarding mirror reproduces the release deadlock."""
    assert coord.mirror_disposition(NAME, "at-rest", T1) is True
    assert lease.lease_token_for(NAME) == T1
    _released(monkeypatch)
    with pytest.raises(RuntimeError, match="Shared ownership"):
        claim_return.release_claim(NAME, OWNER)


def test_concurrent_local_change_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch, store: Path,
) -> None:
    lease._write_leases({NAME: _record(T1)})

    def renew(key: str, token: str, **kwargs: object) -> coord.L2Result:
        lease._write_leases({NAME: _record(T3)})
        return coord.L2Result("ok", token=T2)

    monkeypatch.setattr(coord, "renew", renew)
    assert lease.mirror_disposition(NAME, "at-rest") is True
    assert lease.lease_token_for(NAME) == T3


def test_ttl_elapsing_during_renew_still_persists_token(
    monkeypatch: pytest.MonkeyPatch, store: Path,
) -> None:
    lease._write_leases({NAME: _record(T1)})
    later = time.time() + lease.DEFAULT_TTL + 1

    def renew(key: str, token: str, **kwargs: object) -> coord.L2Result:
        monkeypatch.setattr(time, "time", lambda: later)
        return coord.L2Result("ok", token=T2)

    monkeypatch.setattr(coord, "renew", renew)
    assert lease.mirror_disposition(NAME, "at-rest") is True
    assert lease._read_leases()[NAME].lease_token == T2


def _no_renew(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("renew must not run")


def test_pending_return_skips_mirror(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    lease._write_leases({NAME: _record(T1)})
    monkeypatch.setattr(claim_return, "pending_returns", lambda: {NAME: {}})
    monkeypatch.setattr(coord, "renew", _no_renew)
    assert lease.mirror_disposition(NAME, "at-rest") is False


def test_busy_claim_guard_degrades(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    lease._write_leases({NAME: _record(T1)})

    def busy(name: str) -> NoReturn:
        raise lease.CoordinationRejected("busy")

    monkeypatch.setattr(lease, "claim_guard", busy)
    monkeypatch.setattr(coord, "renew", _no_renew)
    assert lease.mirror_disposition(NAME, "at-rest") is False
    assert lease.lease_token_for(NAME) == T1


@pytest.mark.parametrize("status", ["conflict", "unavailable"])
def test_failed_renew_keeps_token(
    monkeypatch: pytest.MonkeyPatch, store: Path, status: str,
) -> None:
    lease._write_leases({NAME: _record(T1)})
    monkeypatch.setattr(coord, "renew", lambda *a, **k: coord.L2Result(status, token=T2))
    assert lease.mirror_disposition(NAME, "at-rest") is False
    assert lease.lease_token_for(NAME) == T1


def test_renew_conflict_skips_holder_lookup(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    lease._write_leases({NAME: _record(T1)})
    calls: list[list[str]] = []

    def run(args: list[str], *, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 3, "", "lease lost")

    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "_run", run)
    assert lease.mirror_disposition(NAME, "at-rest") is False
    assert [args[:2] for args in calls] == [["lease", "renew"]]
    assert lease.lease_token_for(NAME) == T1


def test_context_refusal_degrades(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    lease._write_leases({NAME: _record(T1)})

    def refused(args: list[str], *, timeout: float = 45.0) -> NoReturn:
        raise ContextRefused("generation changed")

    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "_run", refused)
    assert lease.mirror_disposition(NAME, "at-rest") is False
    assert lease.lease_token_for(NAME) == T1


@pytest.mark.parametrize("token", [None, ""])
def test_unheld_or_tokenless_is_noop(
    monkeypatch: pytest.MonkeyPatch, store: Path, token: str | None,
) -> None:
    if token is not None:
        lease._write_leases({NAME: _record(token)})
    monkeypatch.setattr(coord, "renew", _no_renew)
    assert lease.mirror_disposition(NAME, "at-rest") is False
    assert not (store / "claim-locks").exists()
