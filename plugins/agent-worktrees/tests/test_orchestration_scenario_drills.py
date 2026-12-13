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
    entries.append(str(repo_root / "worktree-manager" / "src"))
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
    """Drill 2: Production TaskQueue dedup, apply_claim_add, and Bridge cursor feed."""
    _ensure_sibling_src_on_sys_path(monkeypatch)
    durable = tmp_path / "durable"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))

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
        "from agent_worktrees import config as cfg\n"
        "from agent_worktrees import execution_spaces, tracking_claim_write\n"
        f"q = TaskQueue(Path({str(dispatch_db)!r}))\n"
        "parent_ref = os.environ['CE_PARENT_CLAIM_REF']\n"
        "owner_machine, owner_proj, owner_wt = parent_ref.split('/', 2)\n"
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
        "    # Production outbound claim write transaction (`apply_claim_add`):\n"
        "    execution_spaces.require_project_record_mutation = lambda _r: None\n"
        "    tracking_claim_write.require_project_record_mutation = lambda _r: None\n"
        "    cfg.set_active_project(owner_proj)\n"
        "    claim_res = tracking_claim_write.apply_claim_add({\n"
        "        'worktree_id': owner_wt,\n"
        f"        'yaml_path': {str(parent_yaml)!r},\n"
        "        'kind': 'bridge',\n"
        "        'ref': session_ref,\n"
        "        'note': f'task:{task.id}',\n"
        "    })\n"
        "    assert 'error' not in claim_res, claim_res\n"
        "    async def _stream() -> list[dict[str, object]]:\n"
        "        bus = EventBus()\n"
        "        bus.bind_loop(asyncio.get_running_loop())\n"
        "        agen = bus.subscribe(ready_frame={'id': 0, 'event': 'ready'})\n"
        "        first = await anext(agen)\n"
        "        assert first['id'] == 0\n"
        "        bus.publish({'id': 1, 'event': 'turn.started', 'data': {'task_id': task.id}})\n"
        "        bus.publish({'id': 2, 'event': 'turn.completed', 'data': {'task_id': task.id}})\n"
        "        ev1 = await anext(agen)\n"
        "        ev2 = await anext(agen)\n"
        "        await agen.aclose()\n"
        "        assert 'turn.completed' in sse_format(ev2)\n"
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

    # Verify outbound claim registration on the parent worktree via `apply_claim_add`:
    reloaded_parent = tracking.load_record(parent_yaml)
    assert any(
        c.kind == "bridge" and c.ref == "bridge://host-beta/sess-worker-1" and c.is_live
        for c in reloaded_parent.resources
    )

    # Verify production `agent_bridge.session_streaming_cli._stream_feed` cursor-resume loop:
    import types

    from agent_bridge import session_streaming_cli

    monkeypatch.setattr(
        session_streaming_cli, "_core", lambda: types.SimpleNamespace(_PROGRESS_INTERVAL=15.0)
    )
    _stream_feed = session_streaming_cli._stream_feed

    persisted_frames = [
        json.loads(raw_ln) for raw_ln in feed_file.read_text(encoding="utf-8").splitlines()
    ]
    assert [int(f["id"]) for f in persisted_frames] == [1, 2]

    cursors: dict[str, int] = {"orchestrator": 1}
    delivered_ids: list[int] = []

    class _LoopbackClient:
        def get_cursor(self, _sid: str, *, caller_id: str | None = None) -> int:
            return cursors.get(caller_id or "default", 0)

        def ack_cursor(self, _sid: str, up_to: int, *, caller_id: str | None = None) -> None:
            key = caller_id or "default"
            cursors[key] = max(cursors.get(key, 0), up_to)

        def get_session(self, _sid: str) -> dict[str, object]:
            return {"status": "idle"}

        def read_range(self, _sid: str, *, start: int) -> list[dict[str, object]]:
            return [f for f in persisted_frames if int(f["id"]) >= start]

        def stream_events(
            self, _sid: str, *, after: int = 0, caller_id: str | None = None
        ) -> list[dict[str, object]]:
            del caller_id
            frames: list[dict[str, object]] = []
            for f in persisted_frames:
                eid = int(f["id"])
                if eid > after:
                    delivered_ids.append(eid)
                    frames.append(f)
            frames.append({"event": "_heartbeat", "data": {}})
            return frames

    class _NullRenderer:
        def render_event(self, _etype: str, _data: object) -> str:
            return ""

        def heartbeat_line(self, _elapsed: float) -> str:
            return ""

    res_feed = _stream_feed(
        _LoopbackClient(),
        "sess-worker-1",
        caller_id="orchestrator",
        renderer=_NullRenderer(),
        command_timeout=2.0,
    )
    assert res_feed == "complete"
    assert delivered_ids == [2]
    assert cursors["orchestrator"] == 2


def test_drill_3_ssh_onboarding_dry_run_and_static_ssh_survivability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drill 3: Node registration, SSH emit preview, footprint `--plan`, and `agent-machines`."""
    _ensure_sibling_src_on_sys_path(monkeypatch)
    from agent_machines import __main__ as am_main
    from agent_ssh import __main__ as ssh_main
    from agent_ssh import ssh_profile
    from machine_transport import parse_machines_yaml, resolve_machine_selection
    from worktree_manager import footprint_migration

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

    # 1. Node registration into `machines.yaml` + SSH transport registry preview (`--print`):
    machines_doc = {
        "machines": {
            "host-alpha": {
                "os": "linux",
                "ssh": {"environments": [{"name": "linux", "alias": "host-alpha"}]},
            }
        }
    }
    machines_doc["machines"]["host-beta"] = {
        "os": "linux",
        "ssh": {"environments": [{"name": "linux", "alias": "host-beta"}]},
    }
    machines_yaml = onboard_repo / "machines.yaml"
    machines_yaml.write_text(yaml.safe_dump(machines_doc), encoding="utf-8")

    ssh_reg_file = onboard_repo / "ssh-registry.yaml"
    ssh_mod_file = onboard_repo / "module.yaml"
    ssh_reg_file.write_text(
        yaml.safe_dump(
            {
                "transport": "direct",
                "topology": "per-machine",
                "machines": [
                    {
                        "name": "host-beta",
                        "hostname": "host-beta.example.internal",
                        "user": "operator",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ssh_mod_file.write_text(yaml.safe_dump({"module": "direct"}), encoding="utf-8")

    p_ssh = argparse.ArgumentParser()
    sub_ssh = p_ssh.add_subparsers(dest="command")
    emit_p = sub_ssh.add_parser("emit-profile")
    emit_p.add_argument("--config", type=Path, required=True)
    emit_p.add_argument("--module", type=Path, required=True)
    emit_p.add_argument("--print", action="store_true")
    emit_p.add_argument("--config-d", type=Path)
    emit_p.add_argument("--ssh-config", type=Path)
    emit_p.add_argument("--target")
    emit_p.add_argument("--previous-registry", type=Path)
    rc_ssh = ssh_main._cmd_emit_profile(
        p_ssh.parse_args(
            [
                "emit-profile",
                "--config",
                str(ssh_reg_file),
                "--module",
                str(ssh_mod_file),
                "--print",
            ]
        )
    )
    assert rc_ssh == 0
    rendered_fragment = capsys.readouterr().out
    assert "Host host-beta" in rendered_fragment
    assert "HostName host-beta.example.internal" in rendered_fragment
    assert not (ssh_dir / "config.d").exists()

    # 2. Footprint-bootstrap preview (`worktree-manager footprint migrate --plan`):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    rc_fp = footprint_migration.main(["migrate", "--plan"])
    assert rc_fp == 0
    fp_plan = json.loads(capsys.readouterr().out)
    assert fp_plan["mode"] == "plan" and fp_plan["action"] == "footprint-migrate"
    assert fp_plan["direction"] == "legacy-to-new" and "refusals" in fp_plan
    assert not (fake_home / ".copilot-extensions").exists()

    # 3. `agent-machines` baseline package dry-run:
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
                        "default_branch": "main",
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

    from agent_procutil import no_window_kwargs
    from agent_procutil.daemon_instances import (
        REGISTRY_ENV,
        DaemonInstanceSpec,
        DaemonLeasePolicy,
        bind_instance,
        reserve_instance,
    )

    daemon_reg = tmp_path / "daemon-instances"
    daemon_reg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(REGISTRY_ENV, str(daemon_reg))

    # Launch a real Python-interpreter-backed Session Host (`name="python*"`, NOT `"session-host"`)
    # and bind it in `daemon-instances`:
    host_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **no_window_kwargs(),
    )
    try:
        receipt = reserve_instance(
            DaemonInstanceSpec(
                "agent-bridge-session-host",
                tmp_path / "host-rt",
                Path(__file__).resolve(),
                purpose="unattended-test",
                registry_root=daemon_reg,
                lease=DaemonLeasePolicy(ttl_seconds=60, max_lifetime_seconds=120),
            )
        )
        bind_instance(receipt, host_proc.pid)

        signaled_pids: list[int] = []
        sacred_pids = {9101, 9103, host_proc.pid}
        monkeypatch.setattr(
            procs,
            "processes_with_cwd_under",
            lambda *_a, **_k: [
                {"pid": 9101, "name": "copilot.exe"},
                {"pid": host_proc.pid, "name": Path(sys.executable).name},
                {"pid": 9103, "name": "sshd"},
                {"pid": 9200, "name": "stale-helper"},
            ],
        )

        def _fake_kill_win(_k32: object, pid: int) -> bool:
            signaled_pids.append(pid)
            return True

        def _fake_kill_posix(pid: int) -> bool:
            signaled_pids.append(pid)
            return True

        monkeypatch.setattr(procs, "_terminate_windows", _fake_kill_win)
        monkeypatch.setattr(procs, "_terminate_posix", _fake_kill_posix)
        from agent_worktrees.procs_sacred import is_sacred_process_name

        term_results = procs.terminate_processes_under(str(anchor_repo))
        assert not is_sacred_process_name(Path(sys.executable).name)
        assert sacred_pids.isdisjoint(signaled_pids)
        assert signaled_pids == [9200]
        assert {r["pid"] for r in term_results if r.get("sacred_skipped")} == sacred_pids

        # Executable-based teardown (`terminate_processes_under_executable`) also protects
        # `copilot`, `sshd`, and registered interpreter-backed Session Host PIDs:
        signaled_pids.clear()
        monkeypatch.setattr(
            procs,
            "processes_with_executable_under",
            lambda *_a, **_k: [
                {"pid": 9101, "name": "copilot.exe", "executable": "/slot/copilot.exe"},
                {
                    "pid": host_proc.pid,
                    "name": Path(sys.executable).name,
                    "executable": sys.executable,
                },
                {"pid": 9103, "name": "sshd", "executable": "/usr/sbin/sshd"},
                {"pid": 9300, "name": "stale-slot-worker", "executable": "/slot/python"},
            ],
        )
        exe_results = procs.terminate_processes_under_executable("/slot")
        assert sacred_pids.isdisjoint(signaled_pids)
        assert signaled_pids == [9300]
        assert {r["pid"] for r in exe_results if r.get("sacred_skipped")} == sacred_pids
    finally:
        host_proc.terminate()
        host_proc.wait(timeout=5)

    repo_root = Path(__file__).resolve().parents[3]
    for rel in (
        "schemas/killswitch-registry.json",
        "plugins/agent-worktrees/src/agent_worktrees/metadata/killswitches.json",
    ):
        doc = json.loads((repo_root / rel).read_text(encoding="utf-8"))
        assert JOB_ORCHESTRATION_GUID in {g["guid"] for g in doc["guids"]}
