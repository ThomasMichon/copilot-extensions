"""End-to-end qualification suite for the 5 Scripted Orchestration Acceptance Drills."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from agent_cli_core import check_tty_plane
from agent_killswitch import breakglass_active, tripped

from agent_worktrees import (
    cli_relearn,
    hooks,
    job_orchestration_cli,
    local_cache_refresh,
    procs,
    resolve_cli,
    space_pipeline_cli,
    tracking,
)
from agent_worktrees import config as cfg
from agent_worktrees.job_orchestration_cli import JOB_ORCHESTRATION_GUID


def _repo_pythonpath_entries() -> list[str]:
    repo_root = Path(__file__).resolve().parents[3]
    entries = [
        str(repo_root / "plugins" / name / "src")
        for name in (
            "agent-worktrees",
            "agent-dispatch",
            "agent-bridge",
            "agent-ssh",
            "agent-machines",
        )
    ]
    entries.append(str(repo_root / "plugins" / "agent-ssh" / "libs" / "dropin-registry" / "src"))
    for lib_dir in sorted((repo_root / "libs").iterdir()):
        src_dir = lib_dir / "src"
        if src_dir.is_dir():
            entries.append(str(src_dir))
    return entries


def _ensure_sibling_src_on_sys_path(monkeypatch: pytest.MonkeyPatch) -> str:
    entries = _repo_pythonpath_entries()
    for p in reversed(entries):
        if p not in sys.path:
            sys.path.insert(0, p)
    joined = os.pathsep.join(entries)
    monkeypatch.setenv("PYTHONPATH", joined)
    return joined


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
    pr_head_sha: str = "",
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
                head_sha=pr_head_sha,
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
    rec = tracking.create_new_record(
        worktree_id=wt_id,
        branch=branch,
        worktree_path=str(wt_path or (t_dir / wt_id)),
        repo=project,
        machine=machine,
        platform_name=cfg.detect_platform(),
        tracking_path=t_dir,
    )
    rec.sessions = sessions
    rec.prs = prs
    rec.resources = resources
    yaml_path = t_dir / f"{wt_id}.yaml"
    tracking.save_record(rec, yaml_path)
    if machine != cfg.detect_machine():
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

    ndjson_prs = (
        "\n".join(
            (
                json.dumps({"repo": "acme/platform", "number": 101, "head_branch": "pr/feat-101"}),
                json.dumps({"repo": "acme/platform", "number": 102, "head_branch": "pr/fix-102"}),
            )
        )
        + "\n"
    )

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
    """Drill 2: Production TaskQueue dedup across distinct jobs, outbound claim, and EventLog."""
    _ensure_sibling_src_on_sys_path(monkeypatch)
    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))

    parent_tdir = tmp_path / "control" / "worktrees"
    parent_yaml = _make_record(
        parent_tdir,
        "wt-parent",
        project="control",
        machine="host-alpha",
        live_session_id="sess-parent",
    )
    dispatch_db = tmp_path / "dispatch" / "queue.sqlite3"
    dispatch_db.parent.mkdir(parents=True, exist_ok=True)
    feed_file = tmp_path / "bridge_events.jsonl"

    worker_script = tmp_path / "drill2_prod_worker.py"
    worker_script.write_text(
        "import asyncio, json, os\n"
        "from pathlib import Path\n"
        "from agent_cli_core import record_emergent_artifact\n"
        "from agent_dispatch.events import EventBus, sse_format\n"
        "from agent_dispatch.queue import TaskQueue\n"
        "from agent_worktrees import tracking\n"
        f"q = TaskQueue(Path({str(dispatch_db)!r}))\n"
        "parent_ref = os.environ['CE_PARENT_CLAIM_REF']\n"
        "outcome = q.create(\n"
        "    'Execute remote verification slice',\n"
        "    repo='https://github.com/acme/control.git',\n"
        "    dedup_key='drill2-task-dedup-key',\n"
        "    origin_ref=parent_ref,\n"
        "    _with_outcome=True,\n"
        ")\n"
        "task = outcome.task\n"
        "is_created = outcome.disposition == 'created'\n"
        "session_ref = 'bridge://host-beta/sess-worker-1'\n"
        "if is_created:\n"
        "    claimed = q.claim_one('worker-beta', machine='host-beta', worktree='wt-worker-1')\n"
        "    assert claimed is not None and claimed.id == task.id\n"
        f"    parent_rec = tracking.load_record(Path({str(parent_yaml)!r}))\n"
        "    parent_rec.resources.append(\n"
        "        tracking.ResourceClaim(kind='bridge', ref=session_ref, state='active')\n"
        "    )\n"
        f"    tracking.save_record(parent_rec, Path({str(parent_yaml)!r}))\n"
        "    async def _stream() -> list[dict[str, object]]:\n"
        "        bus = EventBus()\n"
        "        bus.bind_loop(asyncio.get_running_loop())\n"
        "        agen = bus.subscribe(ready_frame={'cursor': 0, 'type': 'ready'})\n"
        "        first = await anext(agen)\n"
        "        assert first['cursor'] == 0\n"
        "        bus.publish({'cursor': 1, 'type': 'turn.started', 'task_id': task.id})\n"
        "        bus.publish({'cursor': 2, 'type': 'turn.completed', 'task_id': task.id})\n"
        "        ev1 = await anext(agen)\n"
        "        ev2 = await anext(agen)\n"
        "        await agen.aclose()\n"
        "        assert 'event: turn.completed' in sse_format(ev2)\n"
        "        return [ev1, ev2]\n"
        "    frames = asyncio.run(_stream())\n"
        f"    Path({str(feed_file)!r}).write_text(\n"
        "        '\\n'.join(json.dumps(f) for f in frames) + '\\n', encoding='utf-8'\n"
        "    )\n"
        "q.close()\n"
        "record_emergent_artifact('task', task.id, metadata={'created': is_created})\n"
        "record_emergent_artifact('session', session_ref)\n"
        "print(json.dumps({'task_id': task.id, 'created': is_created}))\n",
        encoding="utf-8",
    )

    # Run TWO distinct outer jobs (different job IDs, NO outer `--idempotency-key`) to prove
    # production `TaskQueue.create(..., dedup_key=...)` deduplicates the task itself!
    job_ids: list[str] = []
    task_results: list[dict[str, object]] = []
    for attempt in (1, 2):
        rc = job_orchestration_cli.cmd_job_dispatch(
            [
                "run",
                "--name",
                f"drill2-attempt-{attempt}",
                "--claim-ref",
                "host-alpha/control/wt-parent",
                "--json",
                "--",
                sys.executable,
                str(worker_script),
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        job_ids.append(str(out["job"]["job_id"]))

        assert job_orchestration_cli.cmd_job_dispatch(["collect", job_ids[-1], "--json"]) == 0
        collected = json.loads(capsys.readouterr().out)
        task_results.append(json.loads(str(collected["stdout"]).strip()))

    assert job_ids[0] != job_ids[1]
    assert task_results[0]["created"] is True
    assert task_results[1]["created"] is False
    assert task_results[0]["task_id"] == task_results[1]["task_id"]

    from agent_dispatch.queue import TaskQueue

    q = TaskQueue(dispatch_db)
    try:
        stored_task = q.get(str(task_results[0]["task_id"]))
        assert stored_task is not None
        assert stored_task.origin_ref == "host-alpha/control/wt-parent"
        assert stored_task.status == "claimed"
    finally:
        q.close()

    # Verify outbound claim registration on the parent worktree:
    reloaded_parent = tracking.load_record(parent_yaml)
    assert any(
        c.kind == "bridge" and c.ref == "bridge://host-beta/sess-worker-1" and c.is_live
        for c in reloaded_parent.resources
    )

    # Verify cursor-resumable SSE feed frames (`cursor > 1` skips already-seen frame 1):
    raw_events = [json.loads(ln) for ln in feed_file.read_text(encoding="utf-8").splitlines()]
    resumed_events = [ev for ev in raw_events if int(ev["cursor"]) > 1]
    assert [int(ev["cursor"]) for ev in raw_events] == [1, 2]
    assert len(resumed_events) == 1 and resumed_events[0]["type"] == "turn.completed"


def test_drill_3_ssh_onboarding_dry_run_and_static_ssh_survivability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 3: Production `agent-ssh` + `agent-machines` dry-run plans + static SSH fallback."""
    _ensure_sibling_src_on_sys_path(monkeypatch)
    from agent_machines import __main__ as am_main
    from agent_ssh import ssh_profile
    from machine_transport import parse_machines_yaml, resolve_machine_selection

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ssh_cfg = ssh_dir / "config"
    original_ssh = (
        "Host host-beta\n"
        "    HostName host-beta.example.internal\n"
        "    User operator\n"
        "    Port 2222\n"
    )
    ssh_cfg.write_text(original_ssh, encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_HOME", str(fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(fake_home / ".copilot-extensions"))

    onboard_repo = tmp_path / "onboard-repo"
    onboard_repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(onboard_repo)], check=True, capture_output=True
    )
    pkg_dir = onboard_repo / ".copilot-extensions" / "agent-machines" / "all"
    pkg_dir.mkdir(parents=True)
    managed_target = fake_home / "managed-greeting.txt"
    (pkg_dir / "baseline.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 4,
                "package": "acme/baseline",
                "gate": ["*"],
                "manage": {},
                "resources": [
                    {
                        "type": "file",
                        "path": str(managed_target),
                        "disposition": "enforce",
                        "content": "provisioned\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    machines_yaml = onboard_repo / "machines.yaml"
    machines_yaml.write_text(
        yaml.safe_dump(
            {
                "machines": {
                    "host-alpha": {
                        "os": "linux",
                        "ssh": {"environments": [{"name": "linux", "alias": "host-alpha"}]},
                    },
                    "host-beta": {
                        "os": "linux",
                        "ssh": {"environments": [{"name": "linux", "alias": "host-beta"}]},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    ssh_registry = {
        "transport": "direct",
        "topology": "per-machine",
        "machines": [
            {"name": "host-beta", "hostname": "host-beta.example.internal", "user": "operator"}
        ],
    }
    ssh_module = {"module": "direct"}
    rendered_fragment = ssh_profile.render_fragment(ssh_registry, ssh_module)
    assert "Host host-beta" in rendered_fragment
    assert "HostName host-beta.example.internal" in rendered_fragment
    assert not (ssh_dir / "config.d").exists()

    rc_am = am_main.main(
        ["restore", "--repo", str(onboard_repo), "--machine", "host-beta", "--json"]
    )
    assert rc_am == 0
    am_plan = json.loads(capsys.readouterr().out)
    assert am_plan["ok"] is True
    assert any(
        r["id"] == str(managed_target) and r["dry_run"] is True for r in am_plan["resources"]
    )
    assert not managed_target.exists()

    rc_job = job_orchestration_cli.cmd_job_dispatch(
        [
            "run",
            "--dry-run",
            "--json",
            "--claim-ref",
            "host-alpha/control/wt-onboard",
            "--",
            "agent-machines",
            "restore",
            "--machine",
            "host-beta",
        ]
    )
    assert rc_job == 0
    job_plan = json.loads(capsys.readouterr().out)
    assert job_plan["dry_run"] is True

    assert not (fake_home / ".copilot-extensions").exists()
    assert ssh_cfg.read_text(encoding="utf-8") == original_ssh
    entries = parse_machines_yaml(yaml.safe_load(machines_yaml.read_text(encoding="utf-8")))
    sel = resolve_machine_selection(entries, "host-beta", "linux")
    assert sel.entry is not None and sel.entry.ssh_environments[0].alias == "host-beta"
    if shutil.which("ssh"):
        assert ssh_profile.openssh_syntax_error(ssh_cfg, ("host-beta",)) is None
        ssh_eval = subprocess.run(
            ["ssh", "-G", "-F", str(ssh_cfg), "host-beta"],
            capture_output=True,
            text=True,
            check=True,
        )
        cfg_lines = {
            ln.split(None, 1)[0]: ln.split(None, 1)[1].strip()
            for ln in ssh_eval.stdout.splitlines()
            if len(ln.split(None, 1)) == 2
        }
        assert cfg_lines["hostname"] == "host-beta.example.internal"
        assert cfg_lines["user"] == "operator"
        assert cfg_lines["port"] == "2222"


def test_drill_4_batch_worktree_at_rest_sweep_and_dirty_triage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 4: Partition checkouts via NDJSON, finalize clean/merged, triage unpushed/dirty."""
    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    t_dir = tmp_path / "tracking" / "worktrees"

    origin_bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_bare)], check=True)
    anchor = tmp_path / "anchor"
    subprocess.run(
        ["git", "clone", str(origin_bare), str(anchor)], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(anchor), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(anchor), "config", "user.name", "D"], check=True)
    (anchor / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(anchor), "add", "file.txt"], check=True)
    subprocess.run(["git", "-C", str(anchor), "commit", "-m", "Base"], check=True)
    subprocess.run(["git", "-C", str(anchor), "push", "-u", "origin", "main"], check=True)
    base_sha = subprocess.run(
        ["git", "-C", str(anchor), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    wt_root = tmp_path / "checkouts"
    wt_root.mkdir()
    aw_reg = tmp_path / "agent-home" / ".agent-worktrees"
    aw_reg.mkdir(parents=True, exist_ok=True)
    plat = cfg.detect_platform()
    (aw_reg / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "repos": {
                    "demo-repo": {
                        "class": "worktree",
                        plat: str(anchor),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (t_dir.parent).mkdir(parents=True, exist_ok=True)
    (t_dir.parent / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "anchor": str(anchor),
                "worktree_root": str(wt_root),
                "default_branch": "main",
            }
        ),
        encoding="utf-8",
    )

    def _carve_linked(wt_id: str) -> Path:
        p = wt_root / wt_id
        subprocess.run(
            [
                "git",
                "-C",
                str(anchor),
                "worktree",
                "add",
                "-b",
                f"worktree/{wt_id}",
                str(p),
                "main",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(p), "config", "user.email", "d@e.com"], check=True)
        subprocess.run(["git", "-C", str(p), "config", "user.name", "D"], check=True)
        return p

    wt_active = _carve_linked("wt-active")
    wt_clean = _carve_linked("wt-clean")
    wt_merged = _carve_linked("wt-merged")
    wt_dirty = _carve_linked("wt-dirty")
    (wt_dirty / "file.txt").write_text("uncommitted\n", encoding="utf-8")
    wt_unpushed = _carve_linked("wt-unpushed")
    (wt_unpushed / "unpushed.txt").write_text("ahead of origin\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_unpushed), "add", "unpushed.txt"], check=True)
    subprocess.run(["git", "-C", str(wt_unpushed), "commit", "-m", "Unpushed WIP"], check=True)

    cur_machine = cfg.detect_machine()
    _make_record(
        t_dir,
        "wt-active",
        machine=cur_machine,
        branch="worktree/wt-active",
        wt_path=wt_active,
        live_session_id="sess-live",
    )
    _make_record(
        t_dir,
        "wt-clean",
        machine=cur_machine,
        branch="worktree/wt-clean",
        wt_path=wt_clean,
        ended_session_id="sess-1",
    )
    _make_record(
        t_dir,
        "wt-merged",
        machine=cur_machine,
        branch="worktree/wt-merged",
        wt_path=wt_merged,
        ended_session_id="sess-2",
        pr_num=50,
        pr_state="merged",
        pr_head_sha=base_sha,
    )
    _make_record(
        t_dir,
        "wt-dirty",
        machine=cur_machine,
        branch="worktree/wt-dirty",
        wt_path=wt_dirty,
        ended_session_id="sess-3",
    )
    _make_record(
        t_dir,
        "wt-unpushed",
        machine=cur_machine,
        branch="worktree/wt-unpushed",
        wt_path=wt_unpushed,
        ended_session_id="sess-4",
    )

    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["list", "--tracking-dir", str(t_dir), "--format", "jsonl"]
        )
        == 0
    )
    listed_jsonl = capsys.readouterr().out

    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["at-rest", "--stdin", "--format", "jsonl"], stdin=io.StringIO(listed_jsonl)
        )
        == 0
    )
    at_rest_jsonl = capsys.readouterr().out

    assert (
        space_pipeline_cli.cmd_space_dispatch(
            ["finalize-batch", "--stdin", "--tracking-dir", str(t_dir), "--json"],
            stdin=io.StringIO(at_rest_jsonl),
        )
        == 0
    )
    batch_res = json.loads(capsys.readouterr().out)
    assert sorted(batch_res["finalized"]) == ["wt-clean", "wt-merged"], repr(batch_res["refused"])
    assert sorted(batch_res["triage_dirty"]) == ["wt-dirty", "wt-unpushed"]
    assert any(r["worktree_id"] == "wt-unpushed" for r in batch_res["refused"])
    assert wt_clean.is_dir() and wt_merged.is_dir()
    assert tracking.load_record(t_dir / "wt-active.yaml").status == "active"
    assert tracking.load_record(t_dir / "wt-dirty.yaml").status == "active"
    assert tracking.load_record(t_dir / "wt-unpushed.yaml").status == "active"
    assert tracking.load_record(t_dir / "wt-clean.yaml").status == "finalized"
    assert tracking.load_record(t_dir / "wt-merged.yaml").status == "finalized"

    _ensure_sibling_src_on_sys_path(monkeypatch)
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
    assert job_orchestration_cli.cmd_job_dispatch(["artifacts", jid, "--format", "jsonl"]) == 0
    arts = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(arts) == 1 and arts[0]["kind"] == "task" and arts[0]["ref"] == "triage:wt-dirty"


def test_drill_5_instant_guid_killswitch_revert_and_breakglass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 5: <1s GUID revert + public `CE_BREAKGLASS=1` anchor recovery + zero sacred kills."""
    durable = tmp_path / "durable"
    durable.mkdir(parents=True)
    ks_yaml = durable / "killswitches.yaml"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.delenv("CE_BREAKGLASS", raising=False)

    assert job_orchestration_cli.job_orchestration_enabled() is True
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

    assert (
        check_tty_plane(
            "agent-worktrees",
            environ={
                "COPILOT_AGENT_SESSION_ID": "sess-1",
                "COPILOT_EXTENSIONS_DURABLE_HOME": str(durable),
            },
            killswitch_guid=cli_relearn.AGENT_TTY_GUARD_GUID,
        )
        is not None
    )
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

    monkeypatch.setenv("CE_BREAKGLASS", "1")
    assert breakglass_active() is True
    assert tripped("hooks.anchor_guard") is True
    assert hooks._anchor_guard_off() is True

    anchor_repo = tmp_path / "anchor-repo"
    anchor_repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(anchor_repo)], check=True, capture_output=True
    )
    recovery_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine=cfg.detect_machine(),
        platform=cfg.detect_platform(),
        repo_name="anchor-repo",
        repos={
            "anchor-repo": cfg.RepoConfig(
                anchor=str(anchor_repo),
                worktree_root=str(tmp_path / "wts"),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: recovery_cfg)
    cfg.set_active_project("anchor-repo")
    from agent_worktrees import agent_policy, output

    captured_plans: list[object] = []
    monkeypatch.setattr(output, "_json_output", lambda obj: captured_plans.append(obj))
    monkeypatch.setattr(agent_policy, "require", lambda *_a, **_k: None)
    monkeypatch.setattr(
        local_cache_refresh,
        "prepare_admitted_launch",
        lambda *_a, **_k: (_ for _ in ()).throw(
            local_cache_refresh.ToolRosterAdmissionError("simulated dependency failure")
        ),
    )
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    resolve_cli.add_parsers(sub)
    parsed_args = parser.parse_args(["resolve", "--base", "--json"])
    rc_recover = resolve_cli.cmd_resolve(parsed_args)
    assert rc_recover == 0 and len(captured_plans) == 1
    recover_plan = captured_plans[0]
    assert isinstance(recover_plan, dict) and recover_plan["action"] == "exec"
    assert Path(str(recover_plan["work_dir"])).resolve() == anchor_repo.resolve()

    signaled_pids: list[int] = []
    sacred_pids = {9101, 9102, 9103}
    monkeypatch.setattr(
        procs,
        "processes_with_cwd_under",
        lambda *_a, **_k: [
            {"pid": 9101, "name": "copilot.exe"},
            {"pid": 9102, "name": "session-host"},
            {"pid": 9103, "name": "sshd"},
            {"pid": 9200, "name": "stale-helper"},
        ],
    )
    monkeypatch.setattr(
        procs, "_terminate_windows", lambda _k32, pid: signaled_pids.append(pid) or True
    )
    monkeypatch.setattr(procs, "_terminate_posix", lambda pid: signaled_pids.append(pid) or True)
    term_results = procs.terminate_processes_under(str(anchor_repo))
    assert sacred_pids.isdisjoint(signaled_pids)
    assert signaled_pids == [9200]
    assert {r["pid"] for r in term_results if r.get("sacred_skipped")} == sacred_pids

    repo_root = Path(__file__).resolve().parents[3]
    for rel in (
        "schemas/killswitch-registry.json",
        "plugins/agent-worktrees/src/agent_worktrees/metadata/killswitches.json",
    ):
        doc = json.loads((repo_root / rel).read_text(encoding="utf-8"))
        assert JOB_ORCHESTRATION_GUID in {g["guid"] for g in doc["guids"]}
