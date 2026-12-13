"""Regression tests for `space` pipelines, CWD routing, and `$CE_JOB_ID` emergent hooks."""

from __future__ import annotations

import io
import json
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from agent_cli_core import JobLedger

from agent_worktrees import config as cfg
from agent_worktrees import (
    current_roster_entry,
    job_orchestration_cli,
    list_cache,
    space_pipeline_cli,
    tracking,
)


def _write_wt_record(
    t_dir: Path,
    wt_id: str,
    *,
    project: str = "demo-proj",
    machine: str = "host-alpha",
    branch: str = "worktree/wt",
    wt_path: Path | None = None,
    prs: list[tracking.PRRecord] | None = None,
    resources: list[tracking.ResourceClaim] | None = None,
    extra_yaml_lines: tuple[str, ...] = (),
) -> Path:
    t_dir.mkdir(parents=True, exist_ok=True)
    rec = tracking.create_new_record(
        worktree_id=wt_id,
        branch=branch,
        worktree_path=str(wt_path or (t_dir / wt_id)),
        repo=project,
        machine=machine,
        platform_name=cfg.detect_platform(),
        tracking_path=t_dir,
    )
    rec.prs = prs or []
    rec.resources = resources or []
    yaml_path = t_dir / f"{wt_id}.yaml"
    tracking.save_record(rec, yaml_path)
    txt = yaml_path.read_text(encoding="utf-8")
    prefix_lines = list(extra_yaml_lines)
    if not any(ln.startswith("machine:") for ln in txt.splitlines()):
        prefix_lines.append(f"machine: {machine}")
    if prefix_lines:
        yaml_path.write_text("\n".join((*prefix_lines, txt)), encoding="utf-8")
    return yaml_path


def test_probe_failures_are_unknown_and_excluded_from_auto_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing paths, timeouts, launch errors, and nonzero git exits report unknown (`None`)."""
    # 1. Missing path -> None
    assert space_pipeline_cli._probe_checkout_dirty(str(tmp_path / "missing-wt")) is None

    # Create a directory with `.git` marker for mocked subprocess outcomes:
    wt_dir = tmp_path / "wt-probe"
    wt_dir.mkdir()
    (wt_dir / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")

    # 2. Timeout -> None
    def _raise_timeout(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=0.5)

    monkeypatch.setattr("agent_worktrees.space_pipeline_cli.subprocess.run", _raise_timeout)
    assert space_pipeline_cli._probe_checkout_dirty(str(wt_dir)) is None

    # 3. Launch OSError -> None
    def _raise_oserror(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        raise OSError("git missing")

    monkeypatch.setattr("agent_worktrees.space_pipeline_cli.subprocess.run", _raise_oserror)
    assert space_pipeline_cli._probe_checkout_dirty(str(wt_dir)) is None

    # 4. Nonzero exit -> None
    monkeypatch.setattr(
        "agent_worktrees.space_pipeline_cli.subprocess.run",
        lambda *_a, **_k: subprocess.CompletedProcess(["git"], 128, "", "fatal: corrupt"),
    )
    assert space_pipeline_cli._probe_checkout_dirty(str(wt_dir)) is None

    # Unknown probe (`dirty=None`) classifies as `triage-dirty` with `probe_status='unknown'`
    # and is excluded from `finalize-batch`!
    t_dir = tmp_path / "tdir"
    _write_wt_record(t_dir, "wt-unverified", wt_path=wt_dir)
    classified = space_pipeline_cli._classify_at_rest(
        [{"worktree_id": "wt-unverified", "project": "p", "status": "active", "dirty": None}]
    )
    assert classified[0]["disposition"] == "triage-dirty"
    assert classified[0]["probe_status"] == "unknown"

    rc = space_pipeline_cli.cmd_space_dispatch(
        ["finalize-batch", "--tracking-dir", str(t_dir), "--json"]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["finalized"] == []
    assert summary["triage_dirty"] == ["wt-unverified"]
    assert tracking.load_record(t_dir / "wt-unverified.yaml").status == "active"


def test_execution_leg_and_legacy_session_backend_bindings_protected_from_finalize(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Active/unknown/opaque `execution_leg` and `session_backend` records are live."""
    t_dir = tmp_path / "tdir-bindings"
    cases = {
        "wt-leg-active": ("execution_leg:", "  kind: bridge", "  state: active"),
        "wt-leg-unknown": ("execution_leg:", "  kind: bridge", "  state: unknown"),
        "wt-leg-opaque": ("execution_leg: unparsed-future-shape",),
        "wt-sb-active": ("session_backend:", "  kind: acp", "  state: active"),
        "wt-sb-opaque": ("session_backend: unparsed-legacy-shape",),
    }
    for wid, lines in cases.items():
        _write_wt_record(t_dir, wid, extra_yaml_lines=lines)
        rec = tracking.load_record(t_dir / f"{wid}.yaml")
        live, _ = space_pipeline_cli._record_has_live_agent(rec)
        assert live is True, f"Expected {wid} to be protected as live"

    rc = space_pipeline_cli.cmd_space_dispatch(
        ["finalize-batch", "--tracking-dir", str(t_dir), "--json"]
    )
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["finalized"] == []
    assert sorted(res["skipped_active"]) == sorted(cases.keys())


def test_public_entrypoint_space_list_resolves_cwd_project_without_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`agent-worktrees space list` inside a managed checkout resolves CWD project."""
    agent_home = tmp_path / "agent-home"
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    cfg.set_active_project(None)

    anchor = tmp_path / "src" / "cwd-proj"
    anchor.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(anchor)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.name", "D"], check=True)
    (anchor / "readme.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(anchor), "add", "readme.md"], check=True)
    subprocess.run(["git", "-C", str(anchor), "commit", "-m", "Init"], check=True)

    plat = cfg.detect_platform()
    aw_dir = agent_home / ".agent-worktrees"
    aw_dir.mkdir(parents=True)
    (aw_dir / "projects.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "projects": {
                    "cwd-proj": {
                        "anchor": str(anchor),
                        "config_dir": str(agent_home / ".cwd-proj"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (aw_dir / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "repos": {
                    "cwd-proj": {
                        "class": "worktree",
                        "local_paths": {plat: str(anchor)},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    proj_tdir = agent_home / ".cwd-proj" / "worktrees"
    _write_wt_record(proj_tdir, "wt-cwd-1", project="cwd-proj", wt_path=anchor)

    monkeypatch.chdir(anchor)
    runner = current_roster_entry.select_job_or_space(["space", "list", "--format", "jsonl"])
    assert runner is not None
    assert runner() == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(rows) == 1 and rows[0]["worktree_id"] == "wt-cwd-1"


def test_cached_published_facts_avoid_per_checkout_git_scans_at_scale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """100 listed checkouts reuse published cache facts with zero Git subprocess spawns."""
    agent_home = tmp_path / "agent-home"
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    monkeypatch.setenv("AGENT_WORKTREES_LIST_CACHE_TTL", "60")
    t_dir = tmp_path / "scale" / "worktrees"

    cached_rows: list[dict[str, object]] = []
    for idx in range(100):
        wid = f"wt-scale-{idx:03d}"
        _write_wt_record(t_dir, wid, project="scale-proj")
        cached_rows.append(
            {
                "id": wid,
                "repo": "scale-proj",
                "state": "DIRTY" if idx % 10 == 0 else "WIP",
                "dirty": 1 if idx % 10 == 0 else 0,
                "checkout_present": True,
            }
        )
    list_cache.write("scale-cache", {"worktrees": cached_rows}, fresh_for=60.0)

    git_calls: list[object] = []

    def _record_git(*a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        git_calls.append(a)
        return subprocess.CompletedProcess(["git"], 0, "", "")

    monkeypatch.setattr("agent_worktrees.space_pipeline_cli.subprocess.run", _record_git)

    t0 = time.monotonic()
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["list", "--tracking-dir", str(t_dir), "--format", "jsonl"]
        )
        == 0
    )
    listed = capsys.readouterr().out
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["at-rest", "--stdin", "--format", "jsonl"], stdin=io.StringIO(listed)
        )
        == 0
    )
    elapsed = time.monotonic() - t0
    partitioned = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(partitioned) == 100
    assert git_calls == []
    assert elapsed < 1.0
    assert sum(1 for r in partitioned if r["disposition"] == "triage-dirty") == 10
    assert sum(1 for r in partitioned if r["disposition"] == "finalize-clean") == 90


def test_join_prs_prevents_cross_repository_and_ambiguous_branch_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Branch fallback requires verified matching repository identity and rejects collisions."""
    ledger_a = tmp_path / "a" / "worktrees"
    ledger_b = tmp_path / "b" / "worktrees"
    _write_wt_record(
        ledger_a,
        "wt-repo-a",
        project="repo-a",
        machine="host-alpha",
        branch="pr/shared-branch",
        prs=[
            tracking.PRRecord(
                number=10,
                state="closed",
                branch="pr/shared-branch",
                repo="acme/repo-a",
                provider="github",
            )
        ],
    )
    # Ambiguous duplicate branch within `acme/repo-b`:
    for idx, wid in enumerate(("wt-dup-1", "wt-dup-2"), 1):
        _write_wt_record(
            ledger_b,
            wid,
            project="repo-b",
            machine="host-beta",
            branch="pr/dup-branch",
            prs=[
                tracking.PRRecord(
                    number=idx,
                    state="closed",
                    branch="pr/dup-branch",
                    repo="acme/repo-b",
                    provider="github",
                )
            ],
        )

    ndjson_in = (
        "\n".join(
            (
                # Different repo (`acme/other-repo`) with same branch -> unattributed!
                json.dumps(
                    {"repo": "acme/other-repo", "number": 99, "head_branch": "pr/shared-branch"}
                ),
                # Same verified repo (`acme/repo-a`) on `pr/shared-branch` -> matched!
                json.dumps(
                    {"repo": "acme/repo-a", "number": 11, "head_branch": "pr/shared-branch"}
                ),
                # Ambiguous branch (`acme/repo-b`, `pr/dup-branch`) -> unattributed!
                json.dumps({"repo": "acme/repo-b", "number": 99, "head_branch": "pr/dup-branch"}),
            )
        )
        + "\n"
    )
    rc = space_pipeline_cli.cmd_space_dispatch(
        [
            "join-prs",
            "--stdin",
            "--tracking-dir",
            str(ledger_a),
            "--extra-tracking-dir",
            str(ledger_b),
            "--format",
            "jsonl",
        ],
        stdin=io.StringIO(ndjson_in),
    )
    assert rc == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert rows[0]["agent_liveness"] == "unattributed" and rows[0]["worktree_id"] == ""
    assert rows[1]["worktree_id"] == "wt-repo-a" and rows[1]["owning_machine"] == "host-alpha"
    assert rows[2]["agent_liveness"] == "unattributed" and rows[2]["worktree_id"] == ""


def test_foreign_create_pr_and_non_create_worktree_entrypoints_register_job_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Foreign `create-pr --from-branch` and `_create_worktree_core` register artifacts."""
    import os
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    py_entries = [str(repo_root / "plugins" / "agent-worktrees" / "src")]
    for lib_dir in sorted((repo_root / "libs").iterdir()):
        s_dir = lib_dir / "src"
        if s_dir.is_dir():
            py_entries.append(str(s_dir))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(py_entries))

    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))

    anchor = tmp_path / "src" / "active-proj"
    anchor.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(anchor)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.name", "D"], check=True)
    (anchor / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(anchor), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(anchor), "commit", "-m", "Init"], check=True)

    # Also create a paired knowledge repo (`worktree`-class) so `_create_worktree_core` registers
    # BOTH the primary worktree and its newly carved `-k` companion!
    k_anchor = tmp_path / "src" / "knowledge-proj"
    k_anchor.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(k_anchor)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(k_anchor), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(k_anchor), "config", "user.name", "D"], check=True)
    (k_anchor / "k.txt").write_text("k1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(k_anchor), "add", "k.txt"], check=True)
    subprocess.run(["git", "-C", str(k_anchor), "commit", "-m", "Init K"], check=True)

    hook_worker = tmp_path / "run_live_hooks.py"
    hook_worker.write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "from agent_worktrees import config as cfg\n"
        "from agent_worktrees import (\n"
        "    finalize_cli, job_orchestration_cli, output, pr_author_cli,\n"
        "    pr_config, pr_foreign_create, worktree_creation\n"
        ")\n"
        f"base = Path({str(tmp_path)!r})\n"
        f"anchor = Path({str(anchor)!r})\n"
        "test_cfg = cfg.Config(\n"
        "    srcroot=str(base / 'src'),\n"
        "    machine=cfg.detect_machine(),\n"
        "    platform=cfg.detect_platform(),\n"
        "    repo_name='active-proj',\n"
        "    repos={\n"
        "        'active-proj': cfg.RepoConfig(\n"
        "            anchor=str(anchor),\n"
        "            worktree_root=str(base / 'wts'),\n"
        "            default_branch='main',\n"
        "            pr=cfg.PRConfig(enabled=True, provider='github', repository='acme/active'),\n"
        "        ),\n"
        "        'foreign-proj': cfg.RepoConfig(\n"
        "            anchor=str(base / 'foreign-anchor'),\n"
        "            worktree_root=str(base / 'foreign-wts'),\n"
        "            pr=cfg.PRConfig(\n"
        "                enabled=True, provider='github', repository='acme/foreign'\n"
        "            ),\n"
        "        ),\n"
        "    },\n"
        ")\n"
        "cfg.set_active_project('active-proj')\n"
        "cfg.load_config = lambda *_a, **_k: test_cfg\n"
        "pr_author_cli.load_author_config = lambda *_a, **_k: test_cfg\n"
        "pr_config.resolve_repo_config_for_slug = (\n"
        "    lambda _c, _s: pr_config.ForeignRepoResolution(\n"
        "        repo_config=test_cfg.repos['foreign-proj'],\n"
        "        repo_name='foreign-proj',\n"
        "        same_as_active=False,\n"
        "    )\n"
        ")\n"
        "pr_foreign_create.create_foreign_pr_from_branch = lambda *_a, **_k: {\n"
        "    'repo': 'acme/foreign',\n"
        "    'url': 'https://github.com/acme/foreign/pull/77',\n"
        "    'number': 77,\n"
        "    'state': 'open',\n"
        "    'head': 'feat/x',\n"
        "    'base': 'main',\n"
        "    'pr_opened': True,\n"
        "    'reused': False,\n"
        "    'claimed': True,\n"
        "}\n"
        "output._json_output = lambda _o: None\n"
        "p = argparse.ArgumentParser()\n"
        "finalize_cli.add_parsers(p.add_subparsers(dest='command'))\n"
        "f_args = p.parse_args([\n"
        "    'create-pr', 'wt-caller', '--json', '--repo', 'acme/foreign',\n"
        "    '--from-branch', 'feat/x', '--title', 'Foreign PR', '--body', 'Body',\n"
        "])\n"
        "assert finalize_cli.cmd_create_pr(f_args) == 0\n"
        "created = worktree_creation._create_worktree_core(\n"
        "    test_cfg, kind='system', name='probe', no_pair=True, build_launch_plan=False\n"
        ")\n"
        "wt_dict = created['worktree']\n"
        "print(json.dumps({'wt_id': wt_dict['id']}))\n",
        encoding="utf-8",
    )

    assert (
        job_orchestration_cli.cmd_job_dispatch(
            [
                "run",
                "--name",
                "artifact-hooks",
                "--claim-ref",
                "host-alpha/p/wt-parent",
                "--json",
                "--",
                sys.executable,
                str(hook_worker),
            ]
        )
        == 0
    )
    run_payload = json.loads(capsys.readouterr().out)
    job_id = str(run_payload["job"]["job_id"])
    assert job_orchestration_cli.cmd_job_dispatch(["collect", job_id, "--json"]) == 0
    wt_id = str(json.loads(str(json.loads(capsys.readouterr().out)["stdout"]).strip())["wt_id"])

    ledger = JobLedger()
    arts = ledger.list_artifacts(job_id=job_id)
    pr_refs = [a.ref for a in arts if a.kind == "pr"]
    wt_refs = [a.ref for a in arts if a.kind == "worktree"]
    assert pr_refs == ["acme/foreign#77"]
    assert len(wt_refs) == 1 and wt_id in wt_refs[0]


def test_concluded_sessions_asserted_head_stale_advisory_and_locked_finalize_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover concluded-session liveness, asserted head pointer, advisory TTL, and lock guard."""
    from agent_worktrees import app_footprint, finalize, tracking_lifecycle

    durable = tmp_path / "durable"
    agent_home = tmp_path / "agent-home"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    monkeypatch.setenv("AGENT_WORKTREES_LIST_CACHE_TTL", "15")

    # 1. Concluded session (`ended_at=None`, `state='concluded'`) is NOT treated as live;
    #    asserted head session (`s1` ahead of later `s2`) is reported by `space join-prs`:
    t_dir = tmp_path / "proj" / "worktrees"
    y_concluded = _write_wt_record(t_dir, "wt-concluded", project="proj", machine="host-a")
    rec_c = tracking.load_record(y_concluded)
    rec_c.sessions = [
        tracking.SessionEntry(
            session_id="sess-done", started_at="2026-12-13T00:00:00Z", state="active"
        )
    ]
    tracking_lifecycle.conclude_session(rec_c, "sess-done", save=False)
    assert rec_c.sessions[0].ended_at is None and rec_c.sessions[0].state == "concluded"
    tracking.save_record(rec_c, y_concluded)
    is_live, _ = space_pipeline_cli._record_has_live_agent(tracking.load_record(y_concluded))
    assert is_live is False

    y_head = _write_wt_record(
        t_dir,
        "wt-head",
        project="proj",
        machine="host-a",
        prs=[
            tracking.PRRecord(
                number=55, state="open", branch="pr/h", repo="acme/proj", provider="github"
            )
        ],
    )
    rec_h = tracking.load_record(y_head)
    rec_h.sessions = [
        tracking.SessionEntry(session_id="s1", started_at="2026-12-13T00:00:00Z"),
        tracking.SessionEntry(session_id="s2", started_at="2026-12-13T00:01:00Z"),
    ]
    tracking_lifecycle._append_head_transition(rec_h, "s1", reason="explicit-adopt")
    tracking.save_record(rec_h, y_head)
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["join-prs", "--stdin", "--tracking-dir", str(t_dir), "--format", "jsonl"],
            stdin=io.StringIO(json.dumps({"repo": "acme/proj", "number": 55}) + "\n"),
        )
        == 0
    )
    joined_row = json.loads(capsys.readouterr().out.strip())
    assert joined_row["head_session_id"] == "s1"

    # 2. Expired `read_advisory` dirty snapshot (`observed_at` 10 minutes old) is ignored and
    #    falls back to fresh checkout probing:
    origin_bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True)
    anchor = tmp_path / "anchor"
    subprocess.run(
        ["git", "clone", str(origin_bare), str(anchor)], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(anchor), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.name", "D"], check=True)
    (anchor / "f.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(anchor), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(anchor), "commit", "-m", "Base"], check=True)
    subprocess.run(["git", "-C", str(anchor), "push", "-u", "origin", "main"], check=True)

    wt_clean = tmp_path / "checkouts" / "wt-cleaned"
    wt_clean.parent.mkdir(parents=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(anchor),
            "worktree",
            "add",
            "-b",
            "worktree/wt-cleaned",
            str(wt_clean),
            "main",
        ],
        check=True,
        capture_output=True,
    )
    t_race = tmp_path / "race" / "worktrees"
    t_race.mkdir(parents=True, exist_ok=True)
    (t_race.parent / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "race-proj": {
                        "anchor": str(anchor),
                        "worktree_root": str(wt_clean.parent),
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    y_cleaned = _write_wt_record(
        t_race,
        "wt-cleaned",
        project="race-proj",
        machine=cfg.detect_machine(),
        branch="worktree/wt-cleaned",
        wt_path=wt_clean,
    )
    fake_proj_db = app_footprint.projection_path(cfg.install_dir())
    fake_proj_db.parent.mkdir(parents=True, exist_ok=True)
    fake_proj_db.write_bytes(b"sqlite")
    monkeypatch.setattr(
        space_pipeline_cli,
        "read_advisory",
        lambda *_a, **_k: {
            "projection": {"observed_at": time.time() - 600.0},
            "worktrees": [{"id": "wt-cleaned", "state": "DIRTY", "dirty": True}],
        },
    )
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["list", "--tracking-dir", str(t_race), "--format", "jsonl"]
        )
        == 0
    )
    listed_clean = capsys.readouterr().out
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["at-rest", "--stdin", "--format", "jsonl"], stdin=io.StringIO(listed_clean)
        )
        == 0
    )
    at_rest_row = json.loads(capsys.readouterr().out.strip())
    assert at_rest_row["disposition"] == "finalize-clean"

    # 3. Concurrent session registration during `validate_and_finalize`'s pre-lock validation
    #    is rejected by `record_guard` under `_RecordLock`, leaving `status == 'active'`:
    orig_validate = finalize.validate_and_finalize

    def _racing_validate(
        wid: str, proj_cfg: cfg.Config, **kwargs: object
    ) -> bool:
        # Simulate a session registering AFTER `_finalize_clean_candidate`'s initial check
        # and BEFORE `validate_and_finalize` acquires `_RecordLock`!
        r_race = tracking.load_record(y_cleaned)
        r_race.sessions = [
            tracking.SessionEntry(
                session_id="sess-raced-in", started_at="2026-12-13T01:00:00Z", state="active"
            )
        ]
        tracking.save_record(r_race, y_cleaned)
        return orig_validate(wid, proj_cfg, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(finalize, "validate_and_finalize", _racing_validate)
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["finalize-batch", "--stdin", "--json"],
            stdin=io.StringIO(json.dumps(at_rest_row) + "\n"),
        )
        == 0
    )
    batch_res = json.loads(capsys.readouterr().out)
    assert batch_res["finalized"] == []
    assert batch_res["skipped_active"] == ["wt-cleaned"]
    assert tracking.load_record(y_cleaned).status == "active"

    # 4. Missing tracking record in `finalize-batch` is reported in `refused` (not dropped):
    missing_row = {
        "worktree_id": "wt-vanished",
        "project": "race-proj",
        "tracking_dir": str(t_race),
        "disposition": "finalize-clean",
    }
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["finalize-batch", "--stdin", "--json"],
            stdin=io.StringIO(json.dumps(missing_row) + "\n"),
        )
        == 0
    )
    missing_res = json.loads(capsys.readouterr().out)
    assert missing_res["refused"] == [
        {"worktree_id": "wt-vanished", "reason": "tracking record missing"}
    ]

    # 5. Inherited `GIT_DIR`/`GIT_WORK_TREE` pointing at a dirty repository do not pollute
    #    `_probe_checkout_dirty` on a clean checkout:
    dirty_caller = tmp_path / "dirty-caller"
    dirty_caller.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(dirty_caller)], check=True, capture_output=True
    )
    (dirty_caller / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(dirty_caller / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(dirty_caller))
    assert space_pipeline_cli._probe_checkout_dirty(str(wt_clean)) is False
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")

    # 6. Older `worktree_root` checkout still matches loaded config by `anchor`, preserving PR
    #    policy; and `select_job_or_space` normalizes `spaces`/`jobs` via `apply_migration_map`
    #    (falling through when `CLI_RELEARN_GUID` is tripped):
    from agent_worktrees import cli_relearn, current_roster_entry

    older_root_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine=cfg.detect_machine(),
        platform=cfg.detect_platform(),
        repo_name="race-proj",
        repos={
            "race-proj": cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(tmp_path / "newer-checkouts-root"),
                remote="custom-upstream",
                default_branch="develop",
                pr=cfg.PRConfig(enabled=True, provider="github", repository="acme/preserved"),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: older_root_cfg)
    resolved_fcfg = space_pipeline_cli._resolve_finalize_config(
        "race-proj", tracking.load_record(y_cleaned), t_race
    )
    assert resolved_fcfg.default_repo.remote == "custom-upstream"
    assert resolved_fcfg.default_repo.default_branch == "develop"
    assert resolved_fcfg.default_repo.pr.repository == "acme/preserved"

    # Configured `default_branch='master'` is preserved even when `master` refs do not exist
    # locally, and unconfigured fallback refuses when `origin/HEAD` is unset instead of using
    # the anchor's checked-out branch:
    import dataclasses

    master_cfg = dataclasses.replace(
        older_root_cfg,
        repos={
            "race-proj": dataclasses.replace(
                older_root_cfg.default_repo, default_branch="master"
            )
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: master_cfg)
    assert (
        space_pipeline_cli._resolve_finalize_config(
            "race-proj", tracking.load_record(y_cleaned), t_race
        ).default_repo.default_branch
        == "master"
    )
    subprocess.run(
        ["git", "-C", str(anchor), "remote", "set-head", "origin", "-d"],
        check=False,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(anchor), "checkout", "-b", "feat/unfinished-anchor"],
        check=True,
        capture_output=True,
    )
    monkeypatch.setattr(
        cfg, "load_config", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("unconfigured"))
    )
    with pytest.raises(RuntimeError, match="cannot resolve repository default branch"):
        space_pipeline_cli._resolve_finalize_config(
            "race-proj", tracking.load_record(y_cleaned), t_race
        )

    sel_fn = current_roster_entry.select_job_or_space(["spaces", "list", "--help"])
    assert sel_fn is not None
    assert "[CLI-UPDATED]" in capsys.readouterr().err
    monkeypatch.setenv("CE_KILLSWITCH", cli_relearn.CLI_RELEARN_GUID)
    assert current_roster_entry.select_job_or_space(["spaces", "list"]) is None
    assert current_roster_entry.select_job_or_space(["jobs", "status"]) is None


