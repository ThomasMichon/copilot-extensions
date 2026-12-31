"""Strict-typed tests verifying claim and release-claim scope coordination to owner cwd."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_codespaces import coordination as coord
from agent_codespaces import lease as lease_mod
from agent_codespaces import worktrees as wt_mod

_REAL_INSPECT = coord.inspect
_REAL_RUN = coord._run
_REAL_OWNER_REF = coord.owner_ref
_REAL_PREFLIGHT = coord.preflight
_REAL_ACQUIRE = coord.acquire
_REAL_RELEASE = coord.release


def test_claim_and_release_scope_coordination_to_owner_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(lease_mod, "LEASE_FILE", tmp_path / "leases.json")
    monkeypatch.setattr(lease_mod, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(lease_mod, "_LOCK_FILE", tmp_path / "leases.lock")
    monkeypatch.setattr(lease_mod, "_DEPLOY_HOLDS_FILE", tmp_path / "deploy-holds.json")
    monkeypatch.setattr(lease_mod, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(lease_mod, "resolve_owner_worktree", lambda: "daemon-cwd")

    monkeypatch.setattr(coord, "_run", _REAL_RUN)
    monkeypatch.setattr(coord, "inspect", _REAL_INSPECT)
    monkeypatch.setattr(coord, "owner_ref", _REAL_OWNER_REF)
    monkeypatch.setattr(coord, "preflight", _REAL_PREFLIGHT)
    monkeypatch.setattr(coord, "acquire", _REAL_ACQUIRE)
    monkeypatch.setattr(coord, "release", _REAL_RELEASE)
    monkeypatch.setattr(wt_mod, "explicit_context", lambda: False)
    monkeypatch.setattr(coord, "_aw", lambda: "agent-worktrees")

    owner_dir = tmp_path / "owner-wt"
    owner_dir.mkdir()
    owner = str(owner_dir)
    token = "a" * 40
    seen_cwds: list[tuple[list[str], str | None]] = []

    def fake_subprocess_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = argv[1:]
        seen_cwds.append((args, kwargs.get("cwd")))
        payload: dict[str, Any]
        if args == ["--project", "p", "coordination-readiness"]:
            payload = {"version": 1, "ready": True, "code": "ready", "capabilities": []}
        elif args[:3] == ["lease", "acquire", "codespace"]:
            payload = {"token": token}
        elif args[:3] == ["lease", "inspect", "codespace"]:
            payload = {"state": "leased", "live": True, "holder": "m/p/w", "token": token}
        elif args == ["get", "owner-ref"]:
            return subprocess.CompletedProcess(argv, 0, "m/p/w\n", "")
        elif args[:3] == ["claims", "owner", "codespace"]:
            payload = {"owners": [{"worktree_path": owner, "qualified_ref": "m/p/w"}]}
        elif args == ["--project", "p", "claims", "w", "--json"]:
            payload = {
                "version": 1, "worktree_id": "w", "repo": "p", "machine": "m",
                "outbound": [{"kind": "codespace", "ref": "cs-one", "state": "active"}],
            }
        elif args[:3] == ["lease", "release", "codespace"]:
            payload = {"state": "released"}
        elif args[:2] == ["claims", "settle"]:
            payload = {"worktree_id": "w", "ref": "cs-one", "disposition": "released"}
        else:
            raise AssertionError(f"unexpected args: {args}")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    lease_mod.claim("cs-one", owner, holder_ref="m/p/w")
    assert coord._RUN_CWD.get() is None
    assert lease_mod.release_claim("cs-one", owner) is True
    assert coord._RUN_CWD.get() is None
    assert seen_cwds
    assert all(cwd == owner for _args, cwd in seen_cwds)
    assert any(args[:3] == ["lease", "acquire", "codespace"] for args, _ in seen_cwds)
    assert any(args[:3] == ["lease", "inspect", "codespace"] for args, _ in seen_cwds)
    assert any(args[:3] == ["lease", "release", "codespace"] for args, _ in seen_cwds)
