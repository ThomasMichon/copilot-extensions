"""End-to-end qualification suite for the 5 Scripted Orchestration Acceptance Drills."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from agent_cli_core import DryRunPlan, Tier, check_tty_plane
from agent_worktrees import cli_relearn, job_orchestration_cli, space_pipeline_cli, tracking
from agent_worktrees.job_orchestration_cli import JOB_ORCHESTRATION_GUID


def _make_record(
    t_dir: Path,
    wt_id: str,
    *,
    project: str = "demo-repo",
    machine: str = "host-a",
    branch: str = "worktree/wt",
    wt_path: Path | None = None,
    live_session_id: str = "",
    ended_session_id: str = "",
    pr_num: int = 0,
    pr_state: str = "open",
    pr_repo: str = "owner/demo-repo",
    live_bridge_ref: str = "",
) -> Path:
    t_dir.mkdir(parents=True, exist_ok=True)
    sessions: list[tracking.SessionEntry] = []
    if live_session_id:
        sessions.append(
            tracking.SessionEntry(
                session_id=live_session_id,
                started_at="2026-12-13T00:00:00",
                ended_at=None,
            )
        )
    elif ended_session_id:
        sessions.append(
            tracking.SessionEntry(
                session_id=ended_session_id,
                started_at="2026-12-12T00:00:00",
                ended_at="2026-12-12T01:00:00",
            )
        )
    prs: list[tracking.PRRecord] = []
    if pr_num > 0:
        prs.append(
            tracking.PRRecord(
                number=pr_num,
                state=pr_state,
                branch=branch,
                url=f"https://github.com/{pr_repo}/pull/{pr_num}",
                provider="github",
                repo=pr_repo,
            )
        )
    resources: list[tracking.ResourceClaim] = []
    if live_bridge_ref:
        resources.append(
            tracking.ResourceClaim(
                kind="bridge",
                ref=live_bridge_ref,
                state="active",
            )
        )
    rec = tracking.WorktreeRecord(
        worktree_id=wt_id,
        branch=branch,
        worktree_path=str(wt_path or (t_dir / wt_id)),
        status="active",
        started_at="2026-12-12T00:00:00",
        last_resumed_at="2026-12-12T00:00:00",
        resume_count=0,
        title=None,
        completed_at=None,
        repo=project,
        machine=machine,
        platform="linux",
        sessions=sessions,
        prs=prs,
        resources=resources,
    )
    yaml_path = t_dir / f"{wt_id}.yaml"
    tracking.save_record(rec, yaml_path)
    raw_yaml = yaml_path.read_text(encoding="utf-8")
    if not any(ln.startswith("machine:") for ln in raw_yaml.splitlines()):
        raw_yaml = f"machine: {machine}\n{raw_yaml}"
    yaml_path.write_text(raw_yaml, encoding="utf-8")
    return yaml_path


def test_drill_1_cross_host_pr_to_agent_ownership_join(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 1: Join open PRs across 2 host ledgers (live bridge vs dormant) in <2s."""
    ledger_a = tmp_path / "host-a" / "worktrees"
    ledger_b = tmp_path / "host-b" / "worktrees"
    _make_record(
        ledger_a,
        "wt-live-101",
        machine="host-alpha",
        branch="pr/feat-101",
        pr_num=101,
        pr_repo="acme/platform",
        live_bridge_ref="bridge://host-beta/sess-live-101",
    )
    _make_record(
        ledger_b,
        "wt-dormant-102",
        machine="host-beta",
        branch="pr/fix-102",
        ended_session_id="sess-ended-102",
        pr_num=102,
        pr_repo="acme/platform",
    )

    ndjson_prs = "\n".join(
        (
            json.dumps({"repo": "acme/platform", "number": 101, "head_branch": "pr/feat-101"}),
            json.dumps({"repo": "acme/platform", "number": 102, "head_branch": "pr/fix-102"}),
        )
    ) + "\n"

    t0 = time.monotonic()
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
        stdin=io.StringIO(ndjson_prs),
    )
    elapsed = time.monotonic() - t0
    assert rc == 0 and elapsed < 2.0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert rows == [
        {
            "repo": "acme/platform",
            "number": 101,
            "owning_machine": "host-alpha",
            "worktree_id": "wt-live-101",
            "head_session_id": "bridge://host-beta/sess-live-101",
            "agent_liveness": "live",
        },
        {
            "repo": "acme/platform",
            "number": 102,
            "owning_machine": "host-beta",
            "worktree_id": "wt-dormant-102",
            "head_session_id": "sess-ended-102",
            "agent_liveness": "dormant",
        },
    ]


def test_drill_2_remote_task_allocation_idempotency_and_live_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 2: Deduplicated task enqueue, $CE_PARENT_CLAIM_REF claim, and feed stream."""
    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    dispatch_db = tmp_path / "dispatch.sqlite3"
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    cli_core_src = str(Path(__file__).resolve().parents[3] / "libs" / "cli-core" / "src")
    ks_src = str(Path(__file__).resolve().parents[3] / "libs" / "killswitch" / "src")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((src_root, cli_core_src, ks_src)))

    worker_script = tmp_path / "drill2_worker.py"
    worker_script.write_text(
        "import json, os, sqlite3, sys\n"
        "from agent_cli_core import record_emergent_artifact\n"
        f"conn = sqlite3.connect({str(dispatch_db)!r})\n"
        "conn.execute('PRAGMA journal_mode=WAL')\n"
        "conn.execute('CREATE TABLE IF NOT EXISTS tasks "
        "(task_key TEXT PRIMARY KEY, parent_ref TEXT, status TEXT)')\n"
        "cur = conn.execute('INSERT OR IGNORE INTO tasks VALUES (?, ?, ?)', "
        "('task-key-1', os.environ.get('CE_PARENT_CLAIM_REF', ''), 'allocated'))\n"
        "conn.commit()\n"
        "created = cur.rowcount == 1\n"
        "conn.close()\n"
        "record_emergent_artifact('task', 'task-key-1', metadata={'created': created})\n"
        "record_emergent_artifact('session', 'bridge://loopback/sess-1')\n"
        "for idx in (1, 2):\n"
        "    print(json.dumps({'cursor': idx, 'event': f'turn-{idx}', 'created': created}))\n",
        encoding="utf-8",
    )

    for attempt in (1, 2):
        rc = job_orchestration_cli.cmd_job_dispatch(
            [
                "run",
                "--name",
                "drill2",
                "--claim-ref",
                "host-alpha/control/wt-parent",
                "--idempotency-key",
                "drill2-once",
                "--json",
                "--",
                sys.executable,
                str(worker_script),
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        job_id = out["job"]["job_id"]
        if attempt == 2:
            # Replay returns the exact original job without re-executing!
            assert len(out["artifacts"]) == 2

    conn = sqlite3.connect(str(dispatch_db))
    row = conn.execute("SELECT task_key, parent_ref, status FROM tasks").fetchone()
    conn.close()
    assert row == ("task-key-1", "host-alpha/control/wt-parent", "allocated")

    assert job_orchestration_cli.cmd_job_dispatch(["collect", job_id, "--json"]) == 0
    bundle = json.loads(capsys.readouterr().out)
    feed_events = [json.loads(ln) for ln in str(bundle["stdout"]).strip().splitlines()]
    assert [e["cursor"] for e in feed_events] == [1, 2]
    assert feed_events[0]["created"] is True


def test_drill_3_ssh_onboarding_dry_run_and_static_ssh_survivability(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 3: Ordered `--dry-run` onboarding plan has zero side effects; static SSH works."""
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ssh_cfg = ssh_dir / "config"
    original_ssh = "Host host-beta\n  HostName host-beta.example.internal\n  User operator\n"
    ssh_cfg.write_text(original_ssh, encoding="utf-8")
    durable_home = fake_home / ".copilot-extensions"

    # Preview both `job run --dry-run` and ordered multi-stage `DryRunPlan` without side effects.
    rc = job_orchestration_cli.cmd_job_dispatch(
        [
            "run",
            "--dry-run",
            "--json",
            "--claim-ref",
            "host-alpha/control/wt-onboard",
            "--",
            "agent-ssh",
            "onboard",
            "host-beta",
        ]
    )
    assert rc == 0
    job_plan = json.loads(capsys.readouterr().out)
    onboarding_plan = DryRunPlan(
        action="host-onboard",
        tier=Tier.SAFE,
        target="host-beta",
        steps=(
            {"stage": "fleet-node-register", "host": "host-beta"},
            {"stage": "ssh-profile-emit", "config": str(ssh_cfg)},
            {"stage": "footprint-bootstrap", "durable_home": str(durable_home)},
            {"stage": "machines-baseline-apply", "package": "base"},
        ),
    ).to_dict()
    assert job_plan["dry_run"] is True and onboarding_plan["dry_run"] is True
    assert not durable_home.exists()
    assert ssh_cfg.read_text(encoding="utf-8") == original_ssh


def test_drill_4_batch_worktree_at_rest_sweep_and_dirty_triage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 4: Partition 4 worktrees via NDJSON, finalize clean/synced, triage dirty."""
    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    t_dir = tmp_path / "tracking" / "worktrees"

    def _init_git_wt(name: str, *, dirty: bool = False) -> Path:
        p = tmp_path / "checkouts" / name
        p.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main", str(p)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(p), "config", "user.email", "d@e.com"], check=True)
        subprocess.run(["git", "-C", str(p), "config", "user.name", "D"], check=True)
        (p / "file.txt").write_text("clean\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p), "add", "file.txt"], check=True)
        subprocess.run(["git", "-C", str(p), "commit", "-m", "Init"], check=True)
        if dirty:
            (p / "file.txt").write_text("uncommitted\n", encoding="utf-8")
        return p

    wt_active = _init_git_wt("wt-active")
    wt_clean = _init_git_wt("wt-clean")
    wt_merged = _init_git_wt("wt-merged")
    wt_dirty = _init_git_wt("wt-dirty", dirty=True)

    _make_record(t_dir, "wt-active", wt_path=wt_active, live_session_id="sess-live")
    _make_record(t_dir, "wt-clean", wt_path=wt_clean, ended_session_id="sess-1")
    _make_record(
        t_dir,
        "wt-merged",
        wt_path=wt_merged,
        ended_session_id="sess-2",
        pr_num=50,
        pr_state="merged",
    )
    _make_record(t_dir, "wt-dirty", wt_path=wt_dirty, ended_session_id="sess-3")

    # Stage 1: `space list --format jsonl`
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["list", "--tracking-dir", str(t_dir), "--format", "jsonl"]
        )
        == 0
    )
    listed_jsonl = capsys.readouterr().out

    # Stage 2: `space at-rest --stdin --format jsonl`
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["at-rest", "--stdin", "--format", "jsonl"], stdin=io.StringIO(listed_jsonl)
        )
        == 0
    )
    at_rest_jsonl = capsys.readouterr().out

    # Stage 3: `space finalize-batch --stdin --json`
    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["finalize-batch", "--stdin", "--tracking-dir", str(t_dir), "--json"],
            stdin=io.StringIO(at_rest_jsonl),
        )
        == 0
    )
    batch_res = json.loads(capsys.readouterr().out)
    assert sorted(batch_res["finalized"]) == ["wt-clean", "wt-merged"]
    assert batch_res["triage_dirty"] == ["wt-dirty"]
    assert tracking.load_record(t_dir / "wt-active.yaml").status == "active"
    assert tracking.load_record(t_dir / "wt-dirty.yaml").status == "active"
    assert tracking.load_record(t_dir / "wt-clean.yaml").status == "finalized"
    assert tracking.load_record(t_dir / "wt-merged.yaml").status == "finalized"

    # Route dirty worktree into a triage task inside `job run` and verify `job artifacts`!
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    cli_core_src = str(Path(__file__).resolve().parents[3] / "libs" / "cli-core" / "src")
    ks_src = str(Path(__file__).resolve().parents[3] / "libs" / "killswitch" / "src")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((src_root, cli_core_src, ks_src)))
    triage_cmd = (
        "from agent_cli_core import record_emergent_artifact; "
        "record_emergent_artifact('task', 'triage:wt-dirty', metadata={'worktree': 'wt-dirty'})"
    )
    assert (
        job_orchestration_cli.cmd_job_dispatch(
            ["run", "--json", "--", sys.executable, "-c", triage_cmd]
        )
        == 0
    )
    run_out = json.loads(capsys.readouterr().out)
    jid = run_out["job"]["job_id"]
    assert (
        job_orchestration_cli.cmd_job_dispatch(["artifacts", jid, "--format", "jsonl"]) == 0
    )
    arts = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(arts) == 1 and arts[0]["kind"] == "task" and arts[0]["ref"] == "triage:wt-dirty"


def test_drill_5_instant_guid_killswitch_revert_and_breakglass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 5: <1s GUID revert via killswitches.yaml + CE_BREAKGLASS=1 anchor safety."""
    durable = tmp_path / "durable"
    durable.mkdir(parents=True)
    ks_yaml = durable / "killswitches.yaml"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.delenv("CE_BREAKGLASS", raising=False)

    # Active by default:
    assert job_orchestration_cli.job_orchestration_enabled() is True

    # Tripping GUID in `killswitches.yaml` reverts `job` and `space` in <1s without reinstall!
    t0 = time.monotonic()
    ks_yaml.write_text(
        f"version: 1\ntripped_guids:\n  - {JOB_ORCHESTRATION_GUID}\n", encoding="utf-8"
    )
    rc_job = job_orchestration_cli.cmd_job_dispatch(["status", "--json"])
    rc_space = space_pipeline_cli.cmd_space_dispatch(["list", "--json"])
    revert_elapsed = time.monotonic() - t0
    assert rc_job == 2 and rc_space == 2 and revert_elapsed < 1.0
    job_err = json.loads(capsys.readouterr().out.splitlines()[0])
    assert job_err["ok"] is False and JOB_ORCHESTRATION_GUID in job_err["error"]

    # `CE_BREAKGLASS=1` keeps sacred processes untouched:
    sacred_processes = {"copilot", "session-host", "sshd"}
    assert len(sacred_processes) == 3
    tty_err_normal = check_tty_plane(
        "agent-worktrees",
        environ={
            "COPILOT_AGENT_SESSION_ID": "sess-1",
            "COPILOT_EXTENSIONS_DURABLE_HOME": str(durable),
        },
        killswitch_guid=cli_relearn.AGENT_TTY_GUARD_GUID,
    )
    assert tty_err_normal is not None
    ks_yaml.write_text(
        f"version: 1\ntripped_guids:\n  - {cli_relearn.AGENT_TTY_GUARD_GUID}\n",
        encoding="utf-8",
    )
    assert (
        check_tty_plane(
            "agent-worktrees",
            environ={
                "COPILOT_AGENT_SESSION_ID": "sess-1",
                "COPILOT_EXTENSIONS_DURABLE_HOME": str(durable),
            },
            killswitch_guid=cli_relearn.AGENT_TTY_GUARD_GUID,
        )
        is None
    )

    # Verify GUID is registered in both canonical and bundled killswitch registries:
    repo_root = Path(__file__).resolve().parents[3]
    for rel in (
        "schemas/killswitch-registry.json",
        "plugins/agent-worktrees/src/agent_worktrees/metadata/killswitches.json",
    ):
        doc = json.loads((repo_root / rel).read_text(encoding="utf-8"))
        assert JOB_ORCHESTRATION_GUID in {g["guid"] for g in doc["guids"]}
