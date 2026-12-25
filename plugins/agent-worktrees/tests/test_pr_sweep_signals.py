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
        authority="github.com",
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
                "authority": "github.com",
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
    monkeypatch.setattr(pr_sweep, "collect_local", lambda repo, c, match_patch_id=False, base_refs=(): {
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


def test_bare_anchor_and_non_default_base_patch_id_and_empty_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    for args in (
        ("config", "user.email", "t@example.invalid"),
        ("config", "user.name", "Tester"),
    ):
        subprocess.run(["git", "-C", str(seed), *args], check=True, capture_output=True)
    (seed / "a.txt").write_text("main-base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "main base"], check=True, capture_output=True)

    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "release"], check=True, capture_output=True)
    (seed / "rel.txt").write_text("release-only\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "rel.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "rel base\n\nCopilot-Session: 99999999-1111-4111-8111-111111111111"],
        check=True, capture_output=True,
    )
    rel_base_sha = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()

    # Identical patch on a different commit off `release`
    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "pr/rel-copy", rel_base_sha], check=True, capture_output=True)
    (seed / "feat.txt").write_text("feature on release\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "feat.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "feat copy"], check=True, capture_output=True)
    pr_sha = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(seed), "checkout", "main"], check=True, capture_output=True)

    # Create direct bare anchor from seed, then add linked worktree off `release`
    bare = tmp_path / "widgets.git"
    subprocess.run(["git", "clone", "--bare", str(seed), str(bare)], check=True, capture_output=True)

    wt = tmp_path / "wt-rel"
    subprocess.run(
        ["git", "--git-dir", str(bare), "worktree", "add", "-b", "worktree/rel-wt", str(wt), "release"],
        check=True, capture_output=True,
    )
    for args in (
        ("config", "user.email", "t@example.invalid"),
        ("config", "user.name", "Tester"),
    ):
        subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True)
    (wt / "feat.txt").write_text("feature on release\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "feat.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "feat"], check=True, capture_output=True)

    fake_entry = SimpleNamespace(name="widgets", remote=f"https://github.com/{REPO}.git", default_branch="main")
    monkeypatch.setattr(repos, "list_repos", lambda: [fake_entry])
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: bare)

    conf = cfg.Config(srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets")
    git_sig = pr_sweep_signals.collect_local_git_signals(
        REPO, conf, match_patch_id=True, base_refs=("release",),
    )
    assert git_sig is not None
    pr_sweep_signals.validate_git_signals(git_sig)

    enriched = pr_sweep_signals.enrich_pr_rows_from_local_git(
        REPO,
        [
            {"number": 80, "head_sha": pr_sha, "base_ref": "release", "base_sha": rel_base_sha},
            # head == base_sha must NEVER scan shared ancestry for Copilot-Session!
            {"number": 81, "head_sha": rel_base_sha, "base_ref": "release", "base_sha": rel_base_sha},
        ],
        match_patch_id=True,
        has_root_sessions=True,
    )
    assert enriched[0].get("patch_id")
    assert "commit_sessions" not in enriched[1]

    sigs, _, _ = pr_sweep_signals.correlate_pr_signals(
        {**enriched[0], "url": f"https://github.com/{REPO}/pull/80", "author": "alice", "created_at": "2026-12-01T00:00:00Z"},
        [{"cell": "host-a/linux", "status": "ok", "observation": {"roots": [], "git_signals": git_sig}}],
        authority="github.com",
    )
    assert any(s["evidence"] == "local-git-worktree" and "patch-id" in s["matched_by"] for s in sigs)


def test_enrichment_skipped_when_local_cell_excluded_or_no_root_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def fail_anchor(_slug: str) -> tuple[Path, str] | None:
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(pr_sweep_signals, "_find_local_anchor_for_slug", fail_anchor)
    # Zero git calls when has_root_sessions=False and match_patch_id=False
    rows = [{"number": 1, "head_sha": "a" * 40}]
    assert pr_sweep_signals.enrich_pr_rows_from_local_git(
        REPO, rows, match_patch_id=False, has_root_sessions=False,
    ) == rows
    assert called is False

    # Excluded local cell in pr-sweep CLI never runs local enrichment
    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="host",
        repos={"host": cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path))},
    )
    monkeypatch.setattr(cfg, "load_config", lambda: conf)
    monkeypatch.setattr(pr_sweep, "provider_inventory", lambda repo, c: {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z", "prs": [{
            "number": 1, "url": f"https://github.com/{REPO}/pull/1", "author": "alice",
            "head_sha": "a" * 40, "created_at": "2026-12-01T00:00:00Z", "title": "T",
        }],
    })
    monkeypatch.setattr(transport, "targets", lambda c, fleet: [
        {"cell": "host-a/linux", "local": True, "available": True, "shell": "", "alias": ""},
    ])
    pr_sweep_cli.run_pr_sweep([REPO, "--exclude", "host-a/linux", "--match-patch-id", "--json"])
    assert called is False


def test_codename_reverse_lookup_parallel_workers_never_reload_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import claimant, codename_reverse_lookup as crl, machine_identity

    load_calls = 0
    fake_conf = SimpleNamespace(machine="host-a")

    def counting_load() -> Any:
        nonlocal load_calls
        load_calls += 1
        return fake_conf

    monkeypatch.setattr(cfg, "load_config", counting_load)
    monkeypatch.setattr(crl, "_known_machine_keys", lambda exclude=None, strict=False: ["host-b", "host-c"])
    monkeypatch.setattr(machine_identity, "is_local_machine", lambda key, conf: False)
    monkeypatch.setattr(claimant, "resolve_machine_ssh", lambda key: (f"{key}-ssh", "bash"))

    barrier = threading.Barrier(2, timeout=5)

    def fake_run(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        host = argv[-2]
        wid = "wt-b-1234" if host == "host-b-ssh" else ""
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"found": bool(wid), "worktree_id": wid}), "",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    matches = crl.resolve_codename_cross_machine("brisk-anvil", project="demo")
    assert len(matches) == 1 and matches[0].machine == "host-b"
    assert load_calls == 1


def test_historical_root_sessions_are_validated_and_match_after_handoff() -> None:
    old_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    obs = {
        "schema": pr_sweep.SCHEMA, "version": 1, "repo": REPO,
        "cell": "host-a/linux", "checked_utc": "2026-12-01T00:00:00Z",
        "roots": [{
            "project": "widgets", "worktree_id": "brisk-anvil-1234", "codename": "brisk-anvil",
            "status": "active", "sessions": [old_sid, "ffffffff-1111-4222-8333-444444444444"],
        }],
        "claims": [], "errors": [],
    }
    transport.validate_observation(obs, repo=REPO)
    sigs, _, _ = pr_sweep_signals.correlate_pr_signals(
        {
            "number": 90, "url": f"https://github.com/{REPO}/pull/90", "author": "alice",
            "head_sha": "e" * 40, "commit_sessions": [old_sid],
            "created_at": "2026-12-01T00:00:00Z",
        },
        [{"cell": "host-a/linux", "status": "ok", "observation": obs}],
    )
    assert any(s["evidence"] == "session-binding" and old_sid in s["sessions"] for s in sigs)


def test_git_dir_isolation_unresolved_base_ref_bare_refs_and_no_bare_codename_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Build two separate repos; point inherited GIT_DIR at the OTHER repo
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(other)], check=True, capture_output=True)
    for args in (("config", "user.email", "t@e"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(other), *args], check=True, capture_output=True)
    (other / "o.txt").write_text("other\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "o.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(other), "commit", "-m", "other"], check=True, capture_output=True)
    other_head = subprocess.run(
        ["git", "-C", str(other), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()

    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    for args in (("config", "user.email", "t@e"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(seed), *args], check=True, capture_output=True)
    (seed / "s.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "s.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "seed"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "pr/upstream-other"], check=True, capture_output=True)
    (seed / "u.txt").write_text("upstream\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "u.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "upstream"], check=True, capture_output=True)
    upstream_pr_sha = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(seed), "checkout", "main"], check=True, capture_output=True)

    bare = tmp_path / "target.git"
    subprocess.run(["git", "clone", "--bare", str(seed), str(bare)], check=True, capture_output=True)

    fake_entry = SimpleNamespace(name="widgets", remote=f"https://github.com/{REPO}.git", default_branch="main")
    monkeypatch.setattr(repos, "list_repos", lambda: [fake_entry])
    monkeypatch.setattr(repos, "registered_entry_root", lambda entry: bare)
    # Conflicting inherited GIT_DIR must be ignored by isolated collection!
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    conf = cfg.Config(srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets")
    sig = pr_sweep_signals.collect_local_git_signals(REPO, conf)
    assert sig is not None
    # Neither other_head (from inherited GIT_DIR) nor mirrored pr/upstream-other may appear!
    assert all(r["sha"] != other_head for r in sig["local_refs"])
    assert all(r["ref"] != "refs/heads/pr/upstream-other" for r in sig["local_refs"])

    # Unresolved explicit base_ref must NOT fall back to main
    enriched = pr_sweep_signals.enrich_pr_rows_from_local_git(
        REPO,
        [{"number": 95, "head_sha": upstream_pr_sha, "base_ref": "nonexistent-release"}],
        match_patch_id=True,
        has_root_sessions=True,
    )
    assert "patch_id" not in enriched[0] and "commit_sessions" not in enriched[0]

    # Bare custom codename ending in 4 hex chars (`quiet-dead`) on a legacy 32-hex worktree
    # must NOT be promoted to codename-exact!
    assert pr_sweep_signals._matches_suffixed_handle(
        "quiet-dead", "host-a-20260101-000000-" + "a" * 32, "quiet-dead",
    ) is False


def test_authority_qualified_anchor_selection_and_failed_probe_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_anchor = tmp_path / "gh-widgets"
    ghe_anchor = tmp_path / "ghe-widgets"
    for p in (gh_anchor, ghe_anchor):
        p.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(p)], check=True, capture_output=True)

    entries = [
        SimpleNamespace(name="ghe-w", remote=f"https://ghe.example/{REPO}.git", default_branch="main"),
        SimpleNamespace(name="gh-w", remote=f"https://github.com/{REPO}.git", default_branch="main"),
    ]
    monkeypatch.setattr(repos, "list_repos", lambda: entries)
    monkeypatch.setattr(
        repos, "registered_entry_root",
        lambda entry: ghe_anchor if entry.name == "ghe-w" else gh_anchor,
    )
    resolved_gh = pr_sweep_signals._find_local_anchor_for_slug(REPO, authority="github.com")
    resolved_ghe = pr_sweep_signals._find_local_anchor_for_slug(REPO, authority="ghe.example")
    assert resolved_gh is not None and resolved_gh[0] == gh_anchor
    assert resolved_ghe is not None and resolved_ghe[0] == ghe_anchor

    # Nonzero git worktree probe exit must raise so collect_local records a coverage error
    from agent_worktrees import git_ops

    monkeypatch.setattr(
        git_ops, "git",
        lambda *args, **kwargs: subprocess.CompletedProcess(list(args), 128, "", "fatal: corrupt"),
    )
    conf = cfg.Config(srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="gh-w")
    import pytest as _pt
    with _pt.raises(RuntimeError, match="git worktree list failed"):
        pr_sweep_signals.collect_local_git_signals(REPO, conf, authority="github.com")


def test_ssh_remote_authority_normalization_and_cross_host_git_signals_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default SSH port and GitHub's SSH-over-443 alias normalize to github.com;
    # non-default SSH ports on other hosts remain distinct.
    assert pr_sweep_signals._remote_authority(f"ssh://git@github.com:22/{REPO}.git") == "github.com"
    assert pr_sweep_signals._remote_authority(f"ssh://git@ssh.github.com:443/{REPO}.git") == "github.com"
    assert pr_sweep_signals._remote_authority(f"ssh://git@ghe.example:22/{REPO}.git") == "ghe.example"
    assert pr_sweep_signals._remote_authority(f"ssh://git@ghe.example:2222/{REPO}.git") == "ghe.example:2222"
    assert pr_sweep_signals._remote_authority(f"ssh://git@gitea.example:443/{REPO}.git") == "gitea.example:443"

    # Both supported GitHub SSH remote forms resolve when authority="github.com"
    anchor = tmp_path / "gh-ssh"
    anchor.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(anchor)], check=True, capture_output=True)
    for url in (
        f"ssh://git@github.com:22/{REPO}.git",
        f"ssh://git@ssh.github.com:443/{REPO}.git",
    ):
        entry = SimpleNamespace(name="widgets", remote=url, default_branch="main")
        monkeypatch.setattr(repos, "list_repos", lambda e=entry: [e])
        monkeypatch.setattr(repos, "registered_entry_root", lambda _e: anchor)
        resolved = pr_sweep_signals._find_local_anchor_for_slug(REPO, authority="github.com")
        assert resolved is not None and resolved[0] == anchor and resolved[2] == "github.com"

    # validate_git_signals rejects malformed authority values
    for bad_auth in ("", "   ", 123, "https://github.com"):
        with pytest.raises(ValueError, match="authority"):
            pr_sweep_signals.validate_git_signals({
                "anchor": "/tmp/a", "authority": bad_auth, "worktrees": [], "local_refs": [],
            })
    pr_sweep_signals.validate_git_signals({
        "anchor": "/tmp/a", "authority": "github.com", "worktrees": [], "local_refs": [],
    })
    pr_sweep_signals.validate_git_signals({
        "anchor": "/tmp/a", "authority": None, "worktrees": [], "local_refs": [],
    })

    # Cross-host fleet regression: remote cells bound to ghe.example or missing
    # authority MUST NOT attribute a github.com PR even with identical commit SHAs.
    sha = "a" * 40
    provider_doc = {
        "status": "ok", "complete": True, "authority": "github.com",
        "checked_utc": "2026-12-01T00:00:00Z",
        "prs": [{
            "number": 77, "url": f"https://github.com/{REPO}/pull/77", "author": "alice",
            "head_sha": sha, "head_ref": "pr/feature",
            "created_at": "2026-12-01T00:00:00Z", "title": "Cross-host collision test",
        }],
    }
    foreign_cells = [
        {
            "cell": "host-ghe/linux", "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
            "observation": {
                "roots": [], "claims": [], "errors": [],
                "git_signals": {
                    "anchor": "/srv/ghe/widgets",
                    "authority": "ghe.example",
                    "worktrees": [{"path": "/srv/ghe/wt-1", "head": sha, "branch": "pr/feature"}],
                    "local_refs": [{"ref": "refs/heads/pr/feature", "sha": sha}],
                },
            },
        },
        {
            "cell": "host-unknown/linux", "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
            "observation": {
                "roots": [], "claims": [], "errors": [],
                "git_signals": {
                    "anchor": "/srv/unknown/widgets",
                    "worktrees": [{"path": "/srv/unknown/wt-2", "head": sha, "branch": "pr/feature"}],
                    "local_refs": [{"ref": "refs/heads/pr/feature", "sha": sha}],
                },
            },
        },
    ]
    unmatched = pr_sweep.join_inventory(REPO, provider_doc, foreign_cells)
    assert unmatched["prs"][0]["attributed"] is False
    assert unmatched["prs"][0]["signals"] == []

    # Adding a matching github.com cell attributes ONLY from that cell.
    matching_cell = {
        "cell": "host-gh/linux", "status": "ok", "checked_utc": "2026-12-01T00:00:00Z",
        "observation": {
            "roots": [], "claims": [], "errors": [],
            "git_signals": {
                "anchor": "/srv/gh/widgets",
                "authority": "github.com",
                "worktrees": [{"path": "/srv/gh/wt-3", "head": sha, "branch": "pr/feature"}],
                "local_refs": [{"ref": "refs/heads/pr/feature", "sha": sha}],
            },
        },
    }
    matched = pr_sweep.join_inventory(REPO, provider_doc, [*foreign_cells, matching_cell])
    assert matched["prs"][0]["attributed"] is True
    assert {s["cell"] for s in matched["prs"][0]["signals"]} == {"host-gh/linux"}


def test_dot_git_bare_anchor_excludes_mirrored_upstream_pr_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    (seed / "f.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "base"], check=True, capture_output=True)

    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "pr/upstream-other"], check=True, capture_output=True)
    (seed / "f.txt").write_text("upstream\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "commit", "-am", "upstream"], check=True, capture_output=True)
    upstream_sha = subprocess.check_output(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], text=True,
    ).strip()

    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "worktree/local-one", "main"], check=True, capture_output=True)
    (seed / "f.txt").write_text("local\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "commit", "-am", "local"], check=True, capture_output=True)
    local_sha = subprocess.check_output(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], text=True,
    ).strip()
    subprocess.run(["git", "-C", str(seed), "checkout", "main"], check=True, capture_output=True)

    # Supported `<anchor>/.git` bare-anchor layout (see test_bare_anchor_files.py)
    anchor = tmp_path / "dotgit-bare"
    anchor.mkdir()
    subprocess.run(["git", "clone", "--bare", str(seed), str(anchor / ".git")], check=True, capture_output=True)

    fake_entry = SimpleNamespace(name="widgets", remote=f"https://github.com/{REPO}.git", default_branch="main")
    monkeypatch.setattr(repos, "list_repos", lambda: [fake_entry])
    monkeypatch.setattr(repos, "registered_entry_root", lambda _e: anchor)

    conf = cfg.Config(srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="widgets")
    sig = pr_sweep_signals.collect_local_git_signals(REPO, conf, authority="github.com")
    assert sig is not None
    refs_by_name = {r["ref"]: r["sha"] for r in sig["local_refs"]}
    assert "refs/heads/pr/upstream-other" not in refs_by_name
    assert all(r["sha"] != upstream_sha for r in sig["local_refs"])
    assert refs_by_name.get("refs/heads/worktree/local-one") == local_sha
