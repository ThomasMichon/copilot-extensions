"""Regression tests for expired shared-lease own-claim admission and diagnostics."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from agent_codespaces import coordination as coord
from agent_codespaces import lease as lease_mod

TOKEN_A = "a" * 40
TOKEN_B = "b" * 40
TOKEN_C = "c" * 40
REAL_INSPECT = coord.inspect
REAL_RENEW = coord.renew
REAL_ACQUIRE = coord.acquire


@pytest.fixture
def isolated_leases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(lease_mod, "LEASE_FILE", tmp_path / "leases.json")
    monkeypatch.setattr(lease_mod, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(lease_mod, "_LOCK_FILE", tmp_path / "leases.lock")
    monkeypatch.setattr(lease_mod, "_DEPLOY_HOLDS_FILE", tmp_path / "deploy-holds.json")
    monkeypatch.setattr(lease_mod, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda: "/wt/a")
    monkeypatch.setattr(coord, "owner_ref", lambda: "m/p/w")
    monkeypatch.setattr(coord, "preflight", lambda holder: coord.PreflightResult("ready"))
    monkeypatch.setattr(coord, "journal_obligation", lambda *a, **kw: None)
    return tmp_path


def _seed_local_claim(monkeypatch: pytest.MonkeyPatch, token: str = TOKEN_A) -> None:
    monkeypatch.setattr(
        coord, "acquire", lambda key, holder, **kw: coord.L2Result("ok", token=token),
    )
    claimed = lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert claimed.lease_token == token


def test_expired_same_owner_matching_token_reacquires_without_force(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)
    seen_commands: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        seen_commands.append(list(args))
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "state": "leased",
                    "holder": "m/p/w#session-1",
                    "token": TOKEN_A,
                    "live": False,
                }),
                "",
            )
        if args[:2] == ["lease", "acquire"]:
            return subprocess.CompletedProcess(args, 0, json.dumps({"token": TOKEN_B}), "")
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    reclaimed = lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w#session-2")
    assert reclaimed.worktree == "/wt/a"
    assert reclaimed.lease_token == TOKEN_B
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_B
    assert [cmd[:2] for cmd in seen_commands] == [
        ["lease", "renew"],
        ["lease", "inspect"],
        ["lease", "acquire"],
    ]


def test_expired_same_owner_mismatched_token_fails_closed_without_self_busy(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)
    acquire_called = False

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal acquire_called
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "state": "leased",
                    "holder": "m/p/w",
                    "token": TOKEN_C,
                    "live": False,
                }),
                "",
            )
        if args[:2] == ["lease", "acquire"]:
            acquire_called = True
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.ClaimAdmissionRejected) as exc_info:
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    message = str(exc_info.value)
    assert "expired under the same holder with a mismatched fencing token" in message
    assert "agent-worktrees lease inspect codespace cs-one" in message
    assert TOKEN_A not in message
    assert TOKEN_C not in message
    assert not acquire_called
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A


def test_expired_same_owner_reacquire_race_with_foreign_holder_reports_foreign_holder(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)
    inspect_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal inspect_calls
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            inspect_calls += 1
            if inspect_calls == 1:
                payload = {"state": "leased", "holder": "m/p/w", "token": TOKEN_A, "live": False}
            else:
                payload = {"state": "leased", "holder": "otherhost/p/other-wt", "token": TOKEN_C, "live": True}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        if args[:2] == ["lease", "acquire"]:
            return subprocess.CompletedProcess(args, 3, "", "lease held by otherhost/p/other-wt")
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.ClaimConflict) as exc_info:
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert exc_info.value.holder == "otherhost/p/other-wt"
    assert "/wt/a" not in str(exc_info.value)
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A


def test_expired_same_owner_reacquire_unavailable_fails_closed(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"state": "leased", "holder": "m/p/w", "token": TOKEN_A, "live": False}),
                "",
            )
        if args[:2] == ["lease", "acquire"]:
            return subprocess.CompletedProcess(args, 4, "", "git transport unreachable")
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.ClaimAdmissionRejected, match="re-acquisition could not be confirmed"):
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A


def test_released_shared_lease_conflict_does_not_report_own_worktree_busy(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"state": "released", "holder": "m/p/w", "token": TOKEN_A, "live": False}),
                "",
            )
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.ClaimAdmissionRejected, match="already released"):
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A


def test_expired_same_owner_reacquire_honors_preflight_rejection(
    isolated_leases: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)
    monkeypatch.setattr(
        coord,
        "preflight",
        lambda holder: coord.PreflightResult(
            "rejected", code="knowledge_binding_required", detail="repair binding",
        ),
    )

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"state": "leased", "holder": "m/p/w", "token": TOKEN_A, "live": False}),
                "",
            )
        raise AssertionError(f"acquire must not run when preflight is rejected: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.CoordinationRejected, match="knowledge_binding_required"):
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A


@pytest.mark.parametrize(
    "acquire_stdout",
    [
        "",
        "not-json",
        json.dumps({}),
        json.dumps({"token": ""}),
        json.dumps({"token": "not-a-valid-hex-token"}),
    ],
)
def test_expired_same_owner_reacquire_rejects_tokenless_or_malformed_success(
    acquire_stdout: str,
    isolated_leases: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del isolated_leases
    _seed_local_claim(monkeypatch, TOKEN_A)
    before = lease_mod.LEASE_FILE.read_bytes()

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if args[:2] == ["lease", "renew"]:
            return subprocess.CompletedProcess(args, 3, "", "cannot renew a released or expired lease")
        if args[:2] == ["lease", "inspect"]:
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"state": "leased", "holder": "m/p/w", "token": TOKEN_A, "live": False}),
                "",
            )
        if args[:2] == ["lease", "acquire"]:
            return subprocess.CompletedProcess(args, 0, acquire_stdout, "")
        raise AssertionError(f"unexpected coordination command: {args!r}")

    monkeypatch.setattr(coord, "inspect", REAL_INSPECT)
    monkeypatch.setattr(coord, "renew", REAL_RENEW)
    monkeypatch.setattr(coord, "acquire", REAL_ACQUIRE)
    monkeypatch.setattr(coord, "_run", fake_run)

    with pytest.raises(lease_mod.ClaimAdmissionRejected, match="did not confirm a valid fencing token"):
        lease_mod.claim("cs-one", "/wt/a", holder_ref="m/p/w")
    assert lease_mod.LEASE_FILE.read_bytes() == before
    assert lease_mod._read_leases()["cs-one"].lease_token == TOKEN_A
