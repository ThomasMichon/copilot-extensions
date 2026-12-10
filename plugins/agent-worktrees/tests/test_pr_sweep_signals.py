"""Tests for multi-signal PR sweep attribution, local git signals, and parallel fan-out."""

from __future__ import annotations

import base64
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    identity_marker,
    pr_sweep,
    pr_sweep_cli,
    pr_sweep_signals,
    pr_sweep_transport as transport,
    repos,
)
from agent_worktrees.providers import repository_inventory as inventory
from agent_worktrees.providers.github import GitHubProvider

REPO = "example/widgets"


def test_github_open_pulls_extracts_head_ref_and_source_attribution_without_raw_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {
        "number": 42,
        "url": f"https://github.com/{REPO}/pull/42",
        "state": "open",
        "title": "Tagged change",
        "created_at": "2026-12-01T00:00:00Z",
        "author": "alice",
        "head_sha": "b" * 40,
        "head_ref": "pr/tagged-change-1a2b",
        "body": "Summary\n\n<!-- agent-worktrees:source codename=brisk-anvil-1a2b root=steady-lever-9c8d -->\n",
        "base_repo": REPO,
    }
    monkeypatch.setattr(
        inventory, "run_cli",
        lambda argv, *, env: subprocess.CompletedProcess(argv, 0, json.dumps([row]), ""),
    )
    provider: Any = GitHubProvider
    records = provider().list_open_pull_records(REPO, token="tok")
    assert len(records) == 1
    assert records[0]["head_ref"] == "pr/tagged-change-1a2b"
    assert "body" not in records[0]
    assert records[0]["source_attribution"] == {
        "codename": "brisk-anvil-1a2b",
        "root": "steady-lever-9c8d",
        "has_enc": False,
    }


def test_correlate_decrypts_enc_marker_for_offline_external_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = b"\x33" * 32
    key_file = tmp_path / "identity.key"
    key_file.write_text(base64.b64encode(key).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))

    payload = identity_marker.build_identity_payload(
        worktree_id="external-wt-9999",
        machine="external-workstation",
        project="demo",
        session="sess-ext",
        origin={"machine": "external-workstation", "project": "control", "worktree_id": "root-1111"},
    )
    enc = identity_marker.encrypt_identity_payload(payload, key=key)
    pr_row = {
        "number": 7,
        "url": f"https://github.com/{REPO}/pull/7",
        "author": "alice",
        "head_sha": "c" * 40,
        "head_ref": "pr/external-9999",
        "created_at": "2026-12-01T00:00:00Z",
        "title": "External PR",
        "source_attribution": {"codename": "brisk-anvil-9999", "has_enc": True, "enc": enc},
    }
    provider_doc = {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": [pr_row],
    }
    # Zero reachable cells know about external-workstation!
    result = pr_sweep.join_inventory(REPO, provider_doc, [])
    pr_out = result["prs"][0]
    assert pr_out["attributed"] is True
    assert pr_out["decrypted_owner"]["machine"] == "external-workstation"
    assert pr_out["decrypted_owner"]["worktree_id"] == "external-wt-9999"
    assert any(s["evidence"] == "decrypted-identity" for s in pr_out["signals"])
    assert result["summary"]["attributed_open_count"] == 1
    assert result["summary"]["unattributed_open_count"] == 0


def test_correlate_distinguishes_exact_suffixed_codename_from_ambiguous_bare_collision() -> None:
    pr_exact = {
        "number": 10, "url": f"https://github.com/{REPO}/pull/10", "author": "alice",
        "head_sha": "1" * 40, "head_ref": "pr/fix-a-7390",
        "created_at": "2026-12-01T00:00:00Z", "title": "Exact",
        "source_attribution": {"codename": "weathered-satchel-7390", "has_enc": False},
    }
    pr_bare = {
        "number": 11, "url": f"https://github.com/{REPO}/pull/11", "author": "alice",
        "head_sha": "2" * 40, "head_ref": "pr/unrelated-branch",
        "created_at": "2026-12-01T00:00:00Z", "title": "Bare collision",
        "source_attribution": {"codename": "stubborn-pedal", "has_enc": False},
    }
    cells = [{
        "cell": "host-a/linux", "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
        "observation": {
            "claims": [], "errors": [],
            "roots": [
                {"project": "widgets", "worktree_id": "weathered-satchel-7390", "codename": "weathered-satchel", "status": "active"},
                {"project": "widgets", "worktree_id": "old-archived-1a2a", "codename": "stubborn-pedal", "status": "archived"},
            ],
        },
    }]
    provider_doc = {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": [pr_exact, pr_bare],
    }
    result = pr_sweep.join_inventory(REPO, provider_doc, cells)
    by_num = {p["number"]: p for p in result["prs"]}
    assert by_num[10]["attributed"] is True
    assert any(s["evidence"] == "codename-exact" for s in by_num[10]["signals"])
    assert by_num[10]["ambiguous_matches"] == []

    # Bare 2-word match without hex/session/git corroboration MUST NOT mark attributed!
    assert by_num[11]["attributed"] is False
    assert by_num[11]["signals"] == []
    assert len(by_num[11]["ambiguous_matches"]) == 1
    assert by_num[11]["ambiguous_matches"][0]["evidence"] == "codename-ambiguous"


def test_local_git_signals_matches_local_worktree_and_excludes_remote_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = tmp_path / "widgets"
    anchor.mkdir()

    def run_git(*args: str, cwd: Path = anchor) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        )
        return proc.stdout.strip()

    run_git("init", "-b", "main")
    run_git("config", "user.email", "test@example.invalid")
    run_git("config", "user.name", "Tester")
    (anchor / "file.txt").write_text("base\n", encoding="utf-8")
    run_git("add", "file.txt")
    run_git("commit", "-m", "base")

    # Create a real local worktree with a commit
    wt_dir = tmp_path / "wt-local"
    run_git("worktree", "add", "-b", "worktree/brisk-anvil-1234", str(wt_dir))
    (wt_dir / "file.txt").write_text("base\nlocal change\n", encoding="utf-8")
    run_git("add", "file.txt", cwd=wt_dir)
    run_git("commit", "-m", "local commit", cwd=wt_dir)
    local_head = run_git("rev-parse", "HEAD", cwd=wt_dir)

    # Simulate a fetched remote PR ref pointing at another commit (must NOT appear in local_refs)
    run_git("update-ref", "refs/remotes/origin/pr/other-machine", local_head)

    fake_entry = SimpleNamespace(
        name="widgets",
        remote=f"https://github.com/{REPO}.git",
        default_branch="main",
    )
    monkeypatch.setattr(repos, "list_repos", lambda: [fake_entry])
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: anchor)
    conf = cfg.Config(srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets")
    signals = pr_sweep_signals.collect_local_git_signals(REPO, conf, match_patch_id=True)
    assert signals is not None
    assert all(not r["ref"].startswith("refs/remotes/") for r in signals["local_refs"])
    pr_sweep_signals.validate_git_signals(signals)

    wt_matches = [w for w in signals["worktrees"] if w["head"] == local_head]
    assert len(wt_matches) == 1
    assert wt_matches[0].get("patch_id")

    # Correlating with matching head_sha attributes the PR via local-git-worktree
    pr_row = {
        "number": 55, "url": f"https://github.com/{REPO}/pull/55", "author": "alice",
        "head_sha": local_head, "head_ref": "pr/some-branch",
        "created_at": "2026-12-01T00:00:00Z", "title": "Local worktree PR",
    }
    sigs, amb, dec = pr_sweep_signals.correlate_pr_signals(
        pr_row,
        [{"cell": "host-a/linux", "status": "ok", "observation": {"roots": [], "git_signals": signals}}],
    )
    assert dec is None and amb == []
    assert any(s["evidence"] == "local-git-worktree" and "head-sha" in s["matched_by"] for s in sigs)


def test_pr_sweep_cli_observes_remote_cells_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="host",
        repos={"host": cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path / "trees"))},
    )
    monkeypatch.setattr(cfg, "load_config", lambda: conf)
    monkeypatch.setattr(pr_sweep, "provider_inventory", lambda repo, c: {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": [],
    })
    monkeypatch.setattr(pr_sweep, "collect_local", lambda repo, c, **_k: {
        "schema": pr_sweep.SCHEMA, "version": 1, "repo": repo,
        "cell": "host-a/linux", "checked_utc": "2026-12-01T00:00:00Z",
        "roots": [], "claims": [], "errors": [],
    })
    monkeypatch.setattr(transport, "targets", lambda c, fleet: [
        {"cell": "host-a/linux", "local": True, "available": True, "shell": "", "alias": ""},
        {"cell": "host-b/linux", "local": False, "available": True, "shell": "bash", "alias": "host-b"},
        {"cell": "host-c/linux", "local": False, "available": True, "shell": "bash", "alias": "host-c"},
    ])
    cmd_file = tmp_path / "commands.json"
    cmd_file.write_text(json.dumps({
        "host-b/linux": {"command": "/bin/aw", "project": "host"},
        "host-c/linux": {"command": "/bin/aw", "project": "host"},
    }), encoding="utf-8")

    barrier = threading.Barrier(2, timeout=5)
    concurrent_proved: list[str] = []

    def fake_observe(
        cell: dict[str, Any], command: str, *, project: str, repo: str, timeout: float,
    ) -> dict[str, Any]:
        # If execution were sequential, the first call would hang until barrier timeout!
        barrier.wait()
        concurrent_proved.append(cell["cell"])
        return {
            "cell": cell["cell"], "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
            "observation": {"roots": [], "claims": [], "errors": []},
        }

    monkeypatch.setattr(transport, "observe_remote", fake_observe)
    rc = pr_sweep_cli.run_pr_sweep([REPO, "--fleet", "--commands", str(cmd_file), "--json"])
    assert rc == 0
    assert sorted(concurrent_proved) == ["host-b/linux", "host-c/linux"]
    out = json.loads(capsys.readouterr().out)
    assert [c["cell"] for c in out["cells"]] == ["host-a/linux", "host-b/linux", "host-c/linux"]


def test_correlate_matches_paired_and_multiword_handles_and_rejects_fork_branch_collision() -> None:
    cells = [{
        "cell": "host-a/linux", "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
        "observation": {
            "claims": [], "errors": [],
            "roots": [
                {"project": "widgets", "worktree_id": "quiet-widget-a1b2-k", "codename": "quiet-widget", "status": "active"},
                {"project": "widgets", "worktree_id": "very-brisk-anvil-c3d4", "codename": "very-brisk-anvil", "status": "active"},
            ],
            "git_signals": {
                "anchor": "/tmp/widgets",
                "worktrees": [{"path": "/tmp/widgets", "head": "1" * 40, "branch": "main"}],
                "local_refs": [{"ref": "refs/heads/main", "sha": "1" * 40}],
            },
        },
    }]
    pr_paired = {
        "number": 60, "url": f"https://github.com/{REPO}/pull/60", "author": "alice",
        "head_sha": "9" * 40, "head_ref": "pr/paired-a1b2",
        "created_at": "2026-12-01T00:00:00Z", "title": "Paired",
        "source_attribution": {"codename": "quiet-widget-a1b2", "has_enc": False},
    }
    pr_multi = {
        "number": 61, "url": f"https://github.com/{REPO}/pull/61", "author": "alice",
        "head_sha": "8" * 40, "head_ref": "pr/multi-c3d4",
        "created_at": "2026-12-01T00:00:00Z", "title": "Multiword",
        "source_attribution": {"codename": "very-brisk-anvil-c3d4", "has_enc": False},
    }
    # Fork PR using branch name `main` with a DIFFERENT commit must NOT match local `main`!
    pr_fork_main = {
        "number": 62, "url": f"https://github.com/{REPO}/pull/62", "author": "bob",
        "head_sha": "7" * 40, "head_ref": "main",
        "created_at": "2026-12-01T00:00:00Z", "title": "Fork PR on main",
    }
    provider_doc = {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": [pr_paired, pr_multi, pr_fork_main],
    }
    result = pr_sweep.join_inventory(REPO, provider_doc, cells)
    by_num = {p["number"]: p for p in result["prs"]}
    assert by_num[60]["attributed"] is True
    assert any(s["evidence"] == "codename-exact" for s in by_num[60]["signals"])
    assert by_num[61]["attributed"] is True
    assert any(s["evidence"] == "codename-exact" for s in by_num[61]["signals"])
    assert by_num[62]["attributed"] is False
    assert by_num[62]["signals"] == []


def test_identity_key_is_loaded_once_per_sweep_across_multiple_encrypted_prs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = b"\x77" * 32
    loads = 0

    def counting_loader() -> bytes:
        nonlocal loads
        loads += 1
        return key

    monkeypatch.setattr(pr_sweep_signals, "load_sweep_identity_key", counting_loader)
    rows = []
    for n in (1, 2, 3):
        p = identity_marker.build_identity_payload(worktree_id=f"wt-{n}", machine="box-a")
        enc = identity_marker.encrypt_identity_payload(p, key=key)
        rows.append({
            "number": n, "url": f"https://github.com/{REPO}/pull/{n}", "author": "alice",
            "head_sha": f"{n}" * 40, "head_ref": f"pr/p-{n}",
            "created_at": "2026-12-01T00:00:00Z", "title": f"PR {n}",
            "source_attribution": {"codename": f"brisk-anvil-000{n}", "has_enc": True, "enc": enc},
        })
    provider_doc = {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": rows,
    }
    result = pr_sweep.join_inventory(REPO, provider_doc, [])
    assert loads == 1
    assert result["summary"]["attributed_open_count"] == 3


def test_full_sweep_matches_identical_patch_id_and_commit_session_across_different_shas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    anchor = tmp_path / "widgets"
    anchor.mkdir()

    def run_git(*args: str, cwd: Path = anchor) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        )
        return proc.stdout.strip()

    run_git("init", "-b", "main")
    run_git("config", "user.email", "test@example.invalid")
    run_git("config", "user.name", "Tester")
    (anchor / "file.txt").write_text("base\n", encoding="utf-8")
    run_git("add", "file.txt")
    run_git("commit", "-m", "base")
    base_sha = run_git("rev-parse", "HEAD")

    # Local worktree with one commit
    wt_dir = tmp_path / "wt-patch"
    run_git("worktree", "add", "-b", "worktree/local-branch", str(wt_dir))
    (wt_dir / "file.txt").write_text("base\nidentical diff\n", encoding="utf-8")
    run_git("add", "file.txt", cwd=wt_dir)
    run_git("commit", "-m", "local commit", cwd=wt_dir)

    # Separate PR commit with DIFFERENT SHA, DIFFERENT branch, IDENTICAL diff + Copilot-Session trailer
    run_git("checkout", "-b", "pr/rebased-copy", base_sha)
    (anchor / "file.txt").write_text("base\nidentical diff\n", encoding="utf-8")
    run_git("add", "file.txt")
    sid = "12345678-1234-4234-8234-1234567890ab"
    run_git("commit", "-m", f"rebased commit\n\nCopilot-Session: {sid}")
    pr_sha = run_git("rev-parse", "HEAD")
    run_git("checkout", "main")

    # Separate PR whose ONLY attribution evidence is a Copilot-Session trailer
    run_git("checkout", "-b", "pr/session-only", base_sha)
    (anchor / "other.txt").write_text("session only\n", encoding="utf-8")
    run_git("add", "other.txt")
    run_git("commit", "-m", f"session only\n\nCopilot-Session: {sid}")
    session_pr_sha = run_git("rev-parse", "HEAD")
    run_git("checkout", "main")

    fake_entry = SimpleNamespace(name="widgets", remote=f"https://github.com/{REPO}.git", default_branch="main")
    monkeypatch.setattr(repos, "list_repos", lambda: [fake_entry])
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: anchor)

    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets",
        repos={"widgets": cfg.RepoConfig(anchor=str(anchor), worktree_root=str(tmp_path))},
    )
    monkeypatch.setattr(cfg, "load_config", lambda: conf)
    git_sig = pr_sweep_signals.collect_local_git_signals(REPO, conf, match_patch_id=True)
    assert git_sig is not None
    monkeypatch.setattr(pr_sweep, "collect_local", lambda repo, c, match_patch_id=False: {
        "schema": pr_sweep.SCHEMA, "version": 1, "repo": repo,
        "cell": "host-a/linux", "checked_utc": "2026-12-01T00:00:00Z",
        "roots": [{
            "project": "widgets", "worktree_id": "owner-wt-0001", "codename": "brisk-anvil",
            "status": "active", "ownership": {"bound_session_id": sid},
        }],
        "claims": [], "errors": [], "git_signals": git_sig,
    })
    monkeypatch.setattr(pr_sweep, "provider_inventory", lambda repo, c: {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z",
        "prs": [
            {
                "number": 70, "url": f"https://github.com/{REPO}/pull/70", "author": "alice",
                "head_sha": pr_sha, "base_sha": base_sha, "head_ref": "pr/different-name",
                "created_at": "2026-12-01T00:00:00Z", "title": "Rebased identical patch",
            },
            {
                "number": 71, "url": f"https://github.com/{REPO}/pull/71", "author": "alice",
                "head_sha": session_pr_sha, "base_sha": base_sha, "head_ref": "pr/session-only",
                "created_at": "2026-12-01T00:00:00Z", "title": "Session only PR",
            },
        ],
    })
    rc = pr_sweep_cli.run_pr_sweep([REPO, "--match-patch-id", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    by_num = {p["number"]: p for p in out["prs"]}
    assert any(
        s["evidence"] == "local-git-worktree" and "patch-id" in s["matched_by"]
        for s in by_num[70]["signals"]
    )
    assert any(
        s["evidence"] == "session-binding" and sid in s["sessions"]
        for s in by_num[71]["signals"]
    )


def test_remote_match_patch_id_forwarding_and_unsupported_peer_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = transport.remote_command("bash", "/bin/aw", "host", REPO, match_patch_id=True)
    assert "--match-patch-id" in cmd
    monkeypatch.setattr(
        transport, "run_owned",
        lambda argv, **_k: subprocess.CompletedProcess(
            argv, 2, "", "unrecognized arguments: --match-patch-id",
        ),
    )
    res = transport.observe_remote(
        {"cell": "host-b/linux", "alias": "host-b", "shell": "bash"},
        "/bin/aw", project="host", repo=REPO, timeout=10, match_patch_id=True,
    )
    assert res["status"] == "unsupported"
