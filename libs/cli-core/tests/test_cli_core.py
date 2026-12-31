"""Strictly typed unit and wheel-promotion tests for ``agent-cli-core``."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import zipfile
from email import message_from_bytes
from pathlib import Path

import pytest

from agent_cli_core import (
    CE_JOB_ID,
    CE_PARENT_CLAIM_REF,
    DryRunPlan,
    JobLedger,
    Plane,
    StreamParseError,
    Tier,
    check_destructive_tier,
    check_tty_plane,
    emit_records,
    format_relearn_card,
    iter_ndjson_stdin,
    run_job_cli,
)


def test_planes_tiers_and_dry_run_plan() -> None:
    # 1. [TTY] plane refuses inside an active agent session unless --force-tty or GUID tripped.
    refusal = check_tty_plane(
        "agent-worktrees",
        environ={"COPILOT_AGENT_SESSION_ID": "sess-1"},
        killswitch_guid="fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411",
        alternatives=("list --json", "status --json"),
    )
    assert refusal is not None
    assert refusal["plane"] == Plane.TTY.value
    assert refusal["error"] == "tty-plane-refused-in-agent-session"

    assert (
        check_tty_plane(
            "agent-worktrees",
            force_tty=True,
            environ={"COPILOT_AGENT_SESSION_ID": "sess-1"},
        )
        is None
    )
    assert (
        check_tty_plane(
            "agent-worktrees",
            environ={
                "COPILOT_AGENT_SESSION_ID": "sess-1",
                "CE_KILLSWITCH": "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411",
            },
            killswitch_guid="fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411",
        )
        is None
    )

    # 2. [DESTRUCTIVE] tier requires --confirm unless --dry-run.
    dest_err = check_destructive_tier("space delete", target="wt-1")
    assert dest_err is not None
    assert dest_err["tier"] == Tier.DESTRUCTIVE.value
    assert check_destructive_tier("space delete", target="wt-1", dry_run=True) is None
    assert check_destructive_tier("space delete", target="wt-1", confirm=True) is None

    # 3. DryRunPlan serialization.
    plan = DryRunPlan(
        action="space cleanup",
        tier=Tier.MUTATE,
        target="repo-a",
        steps=({"step": "prune-at-rest", "count": 2},),
    )
    d = plan.to_dict()
    assert d["dry_run"] is True
    assert d["tier"] == "MUTATE"


def test_ndjson_streaming_stdin_batching_and_relearn_cards() -> None:
    buf = io.StringIO()
    rows = [{"id": "wt-1", "state": "at-rest"}, {"id": "wt-2", "state": "active"}]
    assert emit_records(rows, fmt="jsonl", stream=buf) == 2

    # Round-trip NDJSON output directly into iter_ndjson_stdin (composable pipeline!).
    buf.seek(0)
    parsed = list(iter_ndjson_stdin(buf))
    assert parsed == rows

    # Bare IDs on --stdin wrap into `key_field`.
    bare_stream = io.StringIO('wt-alpha\n"wt-beta"\n\n')
    assert list(iter_ndjson_stdin(bare_stream, key_field="worktree_id")) == [
        {"worktree_id": "wt-alpha"},
        {"worktree_id": "wt-beta"},
    ]

    with pytest.raises(StreamParseError) as exc_info:
        list(iter_ndjson_stdin(io.StringIO("{broken\n")))
    assert exc_info.value.line_number == 1

    # Table output and Re-Learn card.
    tbl = io.StringIO()
    assert emit_records(rows, fmt="table", columns=("id", "state"), stream=tbl) == 2
    assert "ID" in tbl.getvalue() and "wt-1" in tbl.getvalue()

    card, rc = format_relearn_card(
        "agent-worktrees",
        "finlize",
        known_verbs=("list", "status", "finalize"),
        data_examples=("list --json",),
        json_mode=True,
    )
    assert rc == 2
    assert "finalize" in json.loads(card)["suggestions"]

    # Legacy alias in migration_map resolves to replacement command, never self!
    mig_card, mig_rc = format_relearn_card(
        "agent-worktrees",
        "rm",
        known_verbs=("list", "finalize"),
        migration_map={"rm": ("finalize",)},
        json_mode=True,
    )
    assert mig_rc == 2
    mig_json = json.loads(mig_card)
    assert mig_json["replacement"] == "finalize"
    assert mig_json["suggestions"][0] == "finalize"
    assert "rm" not in mig_json["suggestions"]


def test_sqlite_wal_job_ledger_captures_emergent_artifacts_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. `--dry-run` on a nonexistent DB path creates neither directory nor database file.
    untouched_db = tmp_path / "never-created" / "jobs.sqlite3"
    assert (
        run_job_cli(
            ["run", "--dry-run", "--json", "--", sys.executable, "-c", "print('hi')"],
            db_path=untouched_db,
        )
        == 0
    )
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert not untouched_db.exists()
    assert not untouched_db.parent.exists()

    # 2. Subparsers reject abbreviated flags (`--time` != `--timeout`).
    with pytest.raises(SystemExit):
        run_job_cli(
            ["run", "--time", "1", "--", sys.executable, "-c", "pass"], db_path=untouched_db
        )
    capsys.readouterr()

    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    # 3. `run_command` inherits `CE_PARENT_CLAIM_REF` from `environ` consistently on job & child!
    child_code = (
        "import os; "
        "from agent_cli_core import record_emergent_artifact; "
        "print('parent=' + os.environ.get('CE_PARENT_CLAIM_REF', '')); "
        "assert record_emergent_artifact('worktree', 'host/repo/wt-child-1'); "
        "assert record_emergent_artifact('task', 'task-9001', metadata={'lane': 'triage'})"
    )
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    child_env = {
        **dict(__import__("os").environ),
        "PYTHONPATH": src_dir,
        "CE_PARENT_CLAIM_REF": "host/control/agent-root-1",
    }
    job, artifacts = ledger.run_command(
        [sys.executable, "-c", child_code],
        name="drill-triage",
        environ=child_env,
    )
    assert job.status == "succeeded"
    assert job.returncode == 0
    assert job.parent_claim_ref == "host/control/agent-root-1"
    assert [(a.kind, a.ref) for a in artifacts] == [
        ("worktree", "host/repo/wt-child-1"),
        ("task", "task-9001"),
    ]
    assert artifacts[0].parent_claim_ref == "host/control/agent-root-1"

    # 4. `collect(max_bytes=0)` returns empty string and bounded seek returns exact tail.
    zero_col = ledger.collect(job.job_id, max_bytes=0)
    assert zero_col["stdout"] == ""
    tail_col = ledger.collect(job.job_id, max_bytes=12)
    assert len(str(tail_col["stdout"]).encode("utf-8")) <= 12

    # 5. CLI `artifacts --format jsonl` and `collect --json` return structured records.
    assert run_job_cli(["artifacts", job.job_id, "--format", "jsonl"], db_path=db) == 0
    art_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(art_lines) == 2
    assert art_lines[1]["kind"] == "task"

    assert run_job_cli(["collect", job.job_id, "--json"], db_path=db) == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["ok"] is True
    assert "parent=host/control/agent-root-1" in str(collected["stdout"])
    assert isinstance(collected["artifacts"], list)
    assert len(collected["artifacts"]) == 2
    assert CE_JOB_ID == "CE_JOB_ID" and CE_PARENT_CLAIM_REF == "CE_PARENT_CLAIM_REF"


def test_job_launch_failures_bookkeeping_and_descendant_timeout_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import time

    # 1. Standalone `killswitches.yaml` disables TTY refusal without `agent_killswitch`.
    guid = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)
    yaml_file = tmp_path / "durable" / "killswitches.yaml"
    yaml_file.parent.mkdir(parents=True)
    yaml_file.write_text(f"version: 1\ntripped_guids:\n  - {guid}\n", encoding="utf-8")
    assert (
        check_tty_plane(
            "agent-worktrees",
            environ={
                "COPILOT_AGENT_SESSION_ID": "sess-1",
                "COPILOT_EXTENSIONS_DURABLE_HOME": str(yaml_file.parent),
            },
            killswitch_guid=guid,
        )
        is None
    )

    # 2. Missing executable finalizes job as `failed` and returns structured JSON via CLI.
    db = tmp_path / "state" / "jobs.sqlite3"
    rc_missing = run_job_cli(
        ["run", "--json", "--", str(tmp_path / "nonexistent-binary-xyz")], db_path=db
    )
    assert rc_missing == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    ledger = JobLedger(db_path=db)
    jobs = ledger.list_jobs()
    assert len(jobs) == 1 and jobs[0].status == "failed" and jobs[0].ended_at is not None

    # 3. Failed PID bookkeeping terminates spawned child AND marks job `failed`.
    pid_marker = tmp_path / "bookkeeping-child.pid"
    orig_update = ledger._update_pid

    def boom_update(jid: str, pid: int) -> None:
        raise RuntimeError("simulated DB lock error")

    monkeypatch.setattr(ledger, "_update_pid", boom_update)
    sleep_code = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(pid_marker)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    with pytest.raises(RuntimeError, match="simulated DB lock"):
        ledger.run_command([sys.executable, "-c", sleep_code])
    monkeypatch.setattr(ledger, "_update_pid", orig_update)
    latest = ledger.list_jobs()[0]
    assert latest.status == "failed" and latest.ended_at is not None

    # 4. Timeout terminates spawned descendant processes!
    grandchild_pid_file = tmp_path / "grandchild.pid"
    spawner_code = (
        "import subprocess, sys, time, pathlib; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(60)"
    )
    timed_job, _ = ledger.run_command([sys.executable, "-c", spawner_code], timeout=0.8)
    assert timed_job.status == "timed_out" and timed_job.returncode == 124
    if grandchild_pid_file.is_file():
        from agent_cli_core.jobs import pid_is_alive

        gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        # Poll briefly for OS process-table reap after Job/PGID kill.
        alive = True
        for _ in range(20):
            if not pid_is_alive(gc_pid):
                alive = False
                break
            time.sleep(0.05)
        assert alive is False, f"Grandchild PID {gc_pid} survived timeout containment!"


def test_wheel_payload_passes_promotion_artifact_bundle_validation(tmp_path: Path) -> None:
    lib_root = Path(__file__).resolve().parents[1]
    repo_root = lib_root.parents[1]
    tools_dir = repo_root / "tools"
    if not (tools_dir / "artifact_bundle_validation.py").is_file():
        pytest.skip("Repository promotion tools not present")

    wheel_dir = tmp_path / "dist"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            "--no-build-isolation",
            "--python",
            sys.executable,
            "--out-dir",
            str(wheel_dir),
            str(lib_root),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = list(wheel_dir.glob("agent_cli_core-*.whl"))
    assert len(wheels) == 1

    import importlib.util

    sys.path.insert(0, str(tools_dir))
    spec = importlib.util.spec_from_file_location(
        "artifact_bundle_validation", tools_dir / "artifact_bundle_validation.py"
    )
    assert spec is not None and spec.loader is not None
    abv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(abv)

    with zipfile.ZipFile(wheels[0]) as zf:
        hashes = {
            name: hashlib.sha256(zf.read(name)).hexdigest()
            for name in zf.namelist()
            if not name.endswith("/")
        }
        meta_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        prefix = meta_name[: -len("METADATA")]
        meta_msg = message_from_bytes(zf.read(meta_name))
        abv.validate_wheel_sources(
            zf,
            hashes,
            source_dir=lib_root,
            prefix=prefix,
            metadata=meta_msg,
            candidate_root=repo_root,
        )


def test_idempotency_key_replay_concurrency_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db = tmp_path / "state" / "jobs.sqlite3"
    counter_file = tmp_path / "effect-count.txt"
    mutating_code = (
        "import pathlib, time; "
        f"p = pathlib.Path({str(counter_file)!r}); "
        "cur = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(cur + 1)); "
        "time.sleep(0.15); "
        "print('effect-done')"
    )
    ledger = JobLedger(db_path=db)

    # 1. Concurrent submissions with the same idempotency_key execute effects ONCE!
    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(
            pool.map(
                lambda _: ledger.run_command(
                    [sys.executable, "-c", mutating_code],
                    idempotency_key="deploy-step-1",
                ),
                range(5),
            )
        )
    job_ids = {rec.job_id for rec, _ in outcomes}
    assert len(job_ids) == 1
    assert all(rec.status == "succeeded" for rec, _ in outcomes)
    assert int(counter_file.read_text(encoding="utf-8")) == 1

    # 2. Sequential CLI replay returns the existing job without re-running effects!
    assert (
        run_job_cli(
            [
                "run",
                "--idempotency-key",
                "deploy-step-1",
                "--json",
                "--",
                sys.executable,
                "-c",
                mutating_code,
            ],
            db_path=db,
        )
        == 0
    )
    replay_payload = json.loads(capsys.readouterr().out)
    assert replay_payload["job"]["job_id"] == next(iter(job_ids))
    assert int(counter_file.read_text(encoding="utf-8")) == 1

    # 3. Conflicting command under an existing idempotency_key fails closed!
    with pytest.raises(ValueError, match="already bound"):
        ledger.run_command(
            [sys.executable, "-c", "print('different')"],
            idempotency_key="deploy-step-1",
        )

    # 4. Concurrent replay arriving AFTER child exit but BEFORE terminal row commit waits
    #    for terminal publication (never returning transient 'running'), and abandoned owners
    #    with dead owner_pid + child_pid settle as 'failed'!
    import threading
    import time

    orig_finalize = ledger._finalize_job_row
    child_exited_evt = threading.Event()

    def slow_finalize(
        job_id: str, status: str, rc: int | None, ended_at: str | None = None
    ) -> None:
        child_exited_evt.set()
        time.sleep(0.18)
        orig_finalize(job_id, status, rc, ended_at)

    monkeypatch.setattr(ledger, "_finalize_job_row", slow_finalize)
    fast_ok = [sys.executable, "-c", "pass"]
    follower_res: list[int] = []

    def run_follower() -> None:
        child_exited_evt.wait(timeout=3.0)
        rc_cli = run_job_cli(
            ["run", "--idempotency-key", "finalization-race", "--json", "--", *fast_ok],
            db_path=db,
        )
        follower_res.append(rc_cli)

    t = threading.Thread(target=run_follower)
    t.start()
    leader_rec, _ = ledger.run_command(fast_ok, idempotency_key="finalization-race")
    t.join(timeout=5.0)
    monkeypatch.setattr(ledger, "_finalize_job_row", orig_finalize)
    capsys.readouterr()
    assert leader_rec.status == "succeeded"
    assert follower_res == [0]

    # Abandoned owner row (dead owner_pid & dead pid) settles to 'failed' instead of hanging.
    with ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, name, command_json, cwd, parent_claim_ref, idempotency_key,
                owner_pid, status, pid, returncode, stdout_path, stderr_path,
                started_at, ended_at
            ) VALUES (
                ?, 'dead', ?, ?, '', 'abandoned-key', -99, 'running', -99, NULL,
                '', '', '2026-01-01T00:00:00Z', NULL
            )
            """,
            (
                "job-abandoned-1",
                json.dumps(fast_ok),
                str(Path.cwd().resolve()),
            ),
        )
    abandoned_rec, _ = ledger.run_command(fast_ok, idempotency_key="abandoned-key")
    assert abandoned_rec.status == "failed"

    # 5. Failed final DB write after child exit recovers known outcome from sidecar receipt
    #    on same-key replay in a long-lived caller (alive owner_pid, no timeout) without
    #    hanging or re-running effects!
    once_counter = tmp_path / "failed-final-write-count.txt"
    once_cmd = [
        sys.executable,
        "-c",
        (
            f"import pathlib; p = pathlib.Path({str(once_counter)!r}); "
            "p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))"
        ),
    ]

    def raising_finalize(
        job_id: str, status: str, rc: int | None, ended_at: str | None = None
    ) -> None:
        raise RuntimeError("simulated final SQLite write failure")

    monkeypatch.setattr(ledger, "_finalize_job_row", raising_finalize)
    with pytest.raises(RuntimeError, match="simulated final SQLite write"):
        ledger.run_command(once_cmd, idempotency_key="failed-final-write")
    monkeypatch.setattr(ledger, "_finalize_job_row", orig_finalize)
    assert int(once_counter.read_text(encoding="utf-8")) == 1

    recovered_rec, _ = ledger.run_command(once_cmd, idempotency_key="failed-final-write")
    assert recovered_rec.status == "succeeded" and recovered_rec.returncode == 0
    assert int(once_counter.read_text(encoding="utf-8")) == 1

    # 6. Delayed pre-launch (live owner_pid with pid=None >0.6s) keeps replay non-terminal
    #    until the owner finishes launching and completes!
    with ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, name, command_json, cwd, parent_claim_ref, idempotency_key,
                owner_pid, status, pid, returncode, stdout_path, stderr_path,
                started_at, ended_at
            ) VALUES (
                ?, 'delayed-launch', ?, ?, '', 'delayed-launch-key', ?, 'running',
                NULL, NULL, '', '', '2026-01-01T00:00:00Z', NULL
            )
            """,
            (
                "job-delayed-launch-1",
                json.dumps(fast_ok),
                str(Path.cwd().resolve()),
                __import__("os").getpid(),
            ),
        )

    def complete_delayed_owner() -> None:
        time.sleep(0.65)
        ledger._finalize_job_row("job-delayed-launch-1", "succeeded", 0)

    t_delay = threading.Thread(target=complete_delayed_owner)
    t_delay.start()
    delayed_rec, _ = ledger.run_command(fast_ok, idempotency_key="delayed-launch-key")
    t_delay.join(timeout=3.0)
    assert delayed_rec.status == "succeeded" and delayed_rec.returncode == 0

    # 7. Zombie owner / child processes (e.g. `Z` state in `ps` or unreaped child) are treated
    #    as dead by `pid_is_alive` and replay recovery rather than hanging!
    if sys.platform != "win32":
        from agent_cli_core.jobs import pid_is_alive

        unreaped = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        time.sleep(0.15)
        assert pid_is_alive(unreaped.pid) is False
        unreaped.wait(timeout=2.0)


def test_windows_suspended_job_assignment_failure_prevents_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_cli_core import jobs as jobs_mod

    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)
    never_created = tmp_path / "must-not-run.txt"
    fast_child = f"import pathlib; pathlib.Path({str(never_created)!r}).write_text('ran')"

    if sys.platform == "win32":
        def fail_assign(
            self: jobs_mod._WindowsJobScope, proc: subprocess.Popen[bytes]
        ) -> None:
            raise OSError("simulated AssignProcessToJobObject failure")

        monkeypatch.setattr(jobs_mod._WindowsJobScope, "assign", fail_assign)
        with pytest.raises(OSError, match="simulated AssignProcessToJobObject"):
            ledger.run_command([sys.executable, "-c", fast_child])
        assert not never_created.exists()
        assert ledger.list_jobs()[0].status == "failed"
    else:
        # On POSIX, verify immediate first-statement descendant creation is contained in PGID.
        gc_file = tmp_path / "fast-gc.pid"
        fast_spawn = (
            "import subprocess, sys, pathlib, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(gc_file)!r}).write_text(str(p.pid)); "
            "time.sleep(60)"
        )
        timed, _ = ledger.run_command([sys.executable, "-c", fast_spawn], timeout=0.4)
        assert timed.status == "timed_out"


def test_standalone_killswitch_reader_parity_with_agent_killswitch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_cli_core.planes import _stdlib_table_guid_tripped

    ks_src = Path(__file__).resolve().parents[2] / "killswitch" / "src"
    if ks_src.is_dir() and str(ks_src) not in sys.path:
        sys.path.insert(0, str(ks_src))
    import agent_killswitch

    guid = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"
    other = "11111111-2222-3333-4444-555555555555"
    cases = [
        f"tripped_guids: [{guid}]\n",
        f"tripped_guids: [{other}]\n",
        f"tripped_guids:\n  - {guid}\n",
        f"tripped_guids:\n  {guid}: {{tripped: false}}\n",
        f"tripped_guids:\n  {guid}:\n    tripped: false\n",
        f"tripped_guids:\n  {guid}: {{enabled: true}}\n",
        f"tripped_guids:\n  {guid}: {{tripped: true, reason: rollback}}\n",
        f"tripped_guids:\n  {guid}: false\n",
        f"tripped_guids:\n  {guid}: true\n",
        f"tripped_guids:\n  {guid}: on\n",
        f"tripped_guids:\n  {guid}: off\n",
        f"tripped_guids:\n  {guid}: emergency revert\n",
        json.dumps({"tripped_guids": {guid: {"tripped": False}}}),
        json.dumps({"tripped_guids": [guid]}),
        "contract:\n  id: copilot-extensions.killswitch-table\n  version: 99\n"
        f"tripped_guids: [{guid}]\n",
    ]
    for idx, content in enumerate(cases):
        d_home = tmp_path / f"case-{idx}"
        d_home.mkdir()
        tbl = d_home / "killswitches.yaml"
        tbl.write_text(content, encoding="utf-8")
        env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(d_home)}
        expected = agent_killswitch.tripped(guid, environ=env)
        assert _stdlib_table_guid_tripped(guid, env) is expected, f"case {idx}: {content!r}"
        monkeypatch.setitem(sys.modules, "yaml", None)
        assert _stdlib_table_guid_tripped(guid, env) is expected, f"no-yaml {idx}: {content!r}"
        monkeypatch.undo()


def test_same_process_replay_preserves_nonzero_exit_and_bounds_procfs_less_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from agent_cli_core import jobs as jobs_mod

    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    # 1. Concurrent same-process replays never reap the child or steal a nonzero exit status.
    nonzero_cmd = [sys.executable, "-c", "import sys, time; time.sleep(0.12); sys.exit(7)"]
    for round_idx in range(3):
        key = f"nonzero-replay-{round_idx}"
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(
                    lambda _, k=key: ledger.run_command(nonzero_cmd, idempotency_key=k),
                    range(6),
                )
            )
        assert all(rec.status == "failed" and rec.returncode == 7 for rec, _ in results)
        persisted = ledger.get_job(results[0][0].job_id)
        assert persisted is not None and persisted.status == "failed" and persisted.returncode == 7

    # 2. On /proc-less POSIX (e.g. macOS), replay waiting throttles `ps` zombie probes and
    #    uses bounded backoff instead of continuous subprocess churn.
    ps_calls: list[int] = []
    synthetic_owner = 424242
    synthetic_child = 434343
    live_pids = {synthetic_owner, synthetic_child}

    def fake_kill(pid: int, sig: int) -> None:
        assert sig == 0
        if pid not in live_pids:
            raise ProcessLookupError(pid)

    def fake_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[:4] == ["ps", "-o", "stat=", "-p"]
        target = int(cmd[4])
        ps_calls.append(target)
        if target in live_pids:
            return subprocess.CompletedProcess(cmd, 0, stdout="S\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    with ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, name, command_json, cwd, parent_claim_ref, idempotency_key,
                owner_pid, status, pid, returncode, stdout_path, stderr_path,
                started_at, ended_at
            ) VALUES (
                'job-macos-wait', 'macos-wait', ?, ?, '', 'macos-wait-key', ?, 'running',
                ?, NULL, '', '', '2026-01-01T00:00:00Z', NULL
            )
            """,
            (
                json.dumps(nonzero_cmd),
                str(Path.cwd().resolve()),
                synthetic_owner,
                synthetic_child,
            ),
        )

    import os

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(jobs_mod, "_HAS_PROCFS", False)
    monkeypatch.setattr(os, "kill", fake_kill, raising=False)
    monkeypatch.setattr(subprocess, "run", fake_run)

    def finish_job() -> None:
        time.sleep(0.55)
        live_pids.discard(synthetic_child)
        ledger._finalize_job_row("job-macos-wait", "failed", 7)

    finisher = threading.Thread(target=finish_job)
    finisher.start()
    waited_rec, _ = ledger.run_command(nonzero_cmd, idempotency_key="macos-wait-key")
    finisher.join(timeout=3.0)

    assert waited_rec.status == "failed" and waited_rec.returncode == 7
    # Over a 0.55s wait with 0.50s TTL across 2 external PIDs, at most 4 `ps` probes run
    # (vs ~55 subprocesses under an unthrottled 20ms loop).
    assert 1 <= len(ps_calls) <= 4, f"Unexpected ps churn: {len(ps_calls)} calls ({ps_calls})"


def test_sqlite_init_failure_reaped_pgid_guard_and_private_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    from agent_cli_core import jobs as jobs_mod

    # 1. Invalid/corrupt SQLite file during `JobLedger` initialization emits structured JSON
    #    instead of raising an uncaught `sqlite3.DatabaseError`!
    corrupt_db = tmp_path / "corrupt-dir" / "jobs.sqlite3"
    corrupt_db.parent.mkdir(parents=True)
    corrupt_db.write_bytes(b"not a valid sqlite3 database header" * 4)

    rc_run = run_job_cli(
        ["run", "--json", "--", sys.executable, "-c", "pass"], db_path=corrupt_db
    )
    assert rc_run == 1
    run_err = json.loads(capsys.readouterr().out)
    assert run_err["ok"] is False and run_err["error"]

    rc_status = run_job_cli(["status", "--json"], db_path=corrupt_db)
    assert rc_status == 1
    status_err = json.loads(capsys.readouterr().out)
    assert status_err["ok"] is False and status_err["error"]

    # 2. On POSIX cancellation cleanup, an already-reaped `Popen` (`returncode is not None`)
    #    never signals `os.killpg` (preventing termination of a reused PGID)!
    killpg_targets: list[tuple[int, int]] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        os, "killpg", lambda pgid, sig: killpg_targets.append((pgid, sig)), raising=False
    )

    class _ReapedProc:
        pid = 987654
        returncode: int | None = 0
        killed = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

    reaped = _ReapedProc()
    jobs_mod._terminate_process_scope(
        reaped,  # type: ignore[arg-type]
        jobs_mod._WindowsJobScope(0),
    )
    assert killpg_targets == [] and reaped.killed is False

    class _LiveProc(_ReapedProc):
        returncode = None

    def raise_unowned(*_a: object) -> object:
        raise ChildProcessError()

    monkeypatch.setattr(os, "P_PID", 1, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 0x01000000, raising=False)
    monkeypatch.setattr(os, "waitid", raise_unowned, raising=False)
    unowned_live = _LiveProc()
    jobs_mod._terminate_process_scope(
        unowned_live,  # type: ignore[arg-type]
        jobs_mod._WindowsJobScope(0),
    )
    assert killpg_targets == [] and unowned_live.killed is False

    monkeypatch.setattr(os, "waitid", lambda *_a: None, raising=False)
    monkeypatch.setattr(os, "waitpid", lambda pid, _opts: (pid, 0), raising=False)
    monkeypatch.setattr(os, "waitstatus_to_exitcode", lambda st: st, raising=False)
    live = _LiveProc()
    jobs_mod._terminate_process_scope(
        live,  # type: ignore[arg-type]
        jobs_mod._WindowsJobScope(0),
    )
    assert len(killpg_targets) == 1 and killpg_targets[0][0] == 987654
    monkeypatch.undo()

    # 3. Private storage permissions (`0700` on newly created state/log dirs, `0600` on DB/logs,
    #    without modifying an existing caller-supplied parent directory)!
    caller_parent = tmp_path / "existing-caller-dir"
    caller_parent.mkdir(mode=0o755)
    chmod_calls: list[tuple[Path, int]] = []
    orig_chmod = os.chmod

    def spy_chmod(target: str | os.PathLike[str], mode: int, *a: object, **kw: object) -> None:
        chmod_calls.append((Path(target).resolve(), mode))
        if os.name != "nt":
            orig_chmod(target, mode)

    monkeypatch.setattr(os, "chmod", spy_chmod)
    priv_db = caller_parent / "nested-state" / "jobs.sqlite3"
    priv_ledger = JobLedger(db_path=priv_db)
    priv_job, _ = priv_ledger.run_command([sys.executable, "-c", "print('secret-token-out')"])
    assert priv_job.status == "succeeded"
    if os.name != "nt":
        assert (caller_parent.stat().st_mode & 0o777) != 0o700 or all(
            p != caller_parent.resolve() for p, _ in chmod_calls
        )
        assert (priv_db.parent.stat().st_mode & 0o777) == 0o700
        assert (priv_ledger.logs_dir.stat().st_mode & 0o777) == 0o700
        assert (priv_db.stat().st_mode & 0o777) == 0o600
        assert (Path(priv_job.stdout_path).stat().st_mode & 0o777) == 0o600
        assert (Path(priv_job.stderr_path).stat().st_mode & 0o777) == 0o600
    else:
        assert all(p != caller_parent.resolve() for p, _ in chmod_calls)

    # 4. A root command that spawns a background child and exits 0 settles all descendants
    #    before reporting completion (no post-completion writes or surviving background PIDs)!
    import time

    bg_pid_file = tmp_path / "early-exit-bg.pid"
    late_write_file = tmp_path / "post-return-effect.txt"
    bg_code = (
        "import time, pathlib; time.sleep(1.0); "
        f"pathlib.Path({str(late_write_file)!r}).write_text('escaped'); "
        "print('late-log')"
    )
    early_root_code = (
        "import subprocess, sys, pathlib; "
        f"p = subprocess.Popen([sys.executable, '-c', {bg_code!r}]); "
        f"pathlib.Path({str(bg_pid_file)!r}).write_text(str(p.pid)); "
        "print('root-done')"
    )
    settled_job, _ = priv_ledger.run_command([sys.executable, "-c", early_root_code])
    assert settled_job.status == "succeeded" and settled_job.returncode == 0
    stdout_snapshot = Path(settled_job.stdout_path).read_bytes()
    if bg_pid_file.is_file():
        bg_pid = int(bg_pid_file.read_text(encoding="utf-8").strip())
        assert jobs_mod.pid_is_alive(bg_pid) is False
    time.sleep(1.15)
    assert not late_write_file.exists(), "Background descendant wrote after run_command returned!"
    assert Path(settled_job.stdout_path).read_bytes() == stdout_snapshot


def test_posix_ownership_loss_cached_owner_probe_and_long_settling_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal
    import threading
    import time

    from agent_cli_core import jobs as jobs_mod

    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    # 1a. Non-default SIGCHLD disposition is rejected before launch on POSIX!
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(signal, "SIGCHLD", signal.SIGTERM, raising=False)
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_IGN)
    with pytest.raises(OSError, match="SIGCHLD"):
        ledger.run_command([sys.executable, "-c", "pass"])
    assert ledger.list_jobs()[0].status == "failed"
    monkeypatch.undo()

    # 1b. Externally reaped child (`ChildProcessError`) marks ownership lost, avoids `killpg`,
    #     and returns `None` (`failed`) instead of synthesizing exit code 0!
    killpg_calls: list[int] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        os, "killpg", lambda pgid, _sig: killpg_calls.append(pgid), raising=False
    )
    def raise_echild(*_a: object) -> object:
        raise ChildProcessError()

    monkeypatch.setattr(os, "waitid", raise_echild, raising=False)
    monkeypatch.setattr(os, "P_PID", 1, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 0x01000000, raising=False)

    class _DummyPosixProc:
        pid = 765432
        returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    lost = [False]
    rc_stolen = jobs_mod._wait_and_settle_posix_scope(
        _DummyPosixProc(),  # type: ignore[arg-type]
        None,
        timeout=1.0,
        command=["cmd"],
        ownership_lost=lost,
    )
    assert lost == [True] and rc_stolen is None and killpg_calls == []
    jobs_mod._terminate_process_scope(
        _DummyPosixProc(),  # type: ignore[arg-type]
        jobs_mod._WindowsJobScope(0),
        ownership_lost=True,
    )
    assert killpg_calls == []
    monkeypatch.undo()

    # 2. `/proc`-less, `waitid`-less POSIX owner loop caches `ps` probes (`<=2` probes across
    #    a 0.35s run) AND performs an uncached check at the timeout boundary so a recently
    #    exited zombie does not falsely raise `TimeoutExpired`!
    ps_owner_calls: list[int] = []
    child_zombie = [False]
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(jobs_mod, "_HAS_PROCFS", False)
    monkeypatch.setattr(os, "waitid", None, raising=False)
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None, raising=False)
    monkeypatch.setattr(
        os, "killpg", lambda pgid, _sig: killpg_calls.append(pgid), raising=False
    )
    monkeypatch.setattr(os, "waitpid", lambda pid, _opts: (pid, 0), raising=False)
    monkeypatch.setattr(os, "waitstatus_to_exitcode", lambda st: st, raising=False)

    def fake_ps(
        cmd: list[str], *a: object, **kw: object
    ) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 3 and cmd[2] == "ppid=":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{os.getpid()}\n", stderr="")
        ps_owner_calls.append(int(cmd[4]))
        state = "Z\n" if child_zombie[0] else "S\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=state, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_ps)

    def mark_zombie_before_deadline() -> None:
        time.sleep(0.12)
        child_zombie[0] = True

    zt = threading.Thread(target=mark_zombie_before_deadline)
    zt.start()
    lost2 = [False]
    rc_ok = jobs_mod._wait_and_settle_posix_scope(
        _DummyPosixProc(),  # type: ignore[arg-type]
        None,
        timeout=0.22,
        command=["cmd"],
        ownership_lost=lost2,
    )
    zt.join(timeout=2.0)
    assert rc_ok == 0 and lost2 == [False]
    assert 1 <= len(ps_owner_calls) <= 2
    monkeypatch.undo()

    # 2b. External reaper consuming child DURING `on_settling()` sets `ownership_lost=True`
    #     and skips `os.killpg` instead of signaling a potentially reused PGID!
    settling_killpg: list[int] = []
    reaped_in_callback = [False]
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        os, "killpg", lambda pgid, _sig: settling_killpg.append(pgid), raising=False
    )
    monkeypatch.setattr(os, "P_PID", 1, raising=False)
    monkeypatch.setattr(os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(os, "WNOWAIT", 0x01000000, raising=False)

    def waitid_until_callback(*_a: object) -> object:
        if reaped_in_callback[0]:
            raise ChildProcessError()
        return SimpleNamespace(si_pid=765432)

    from types import SimpleNamespace

    monkeypatch.setattr(os, "waitid", waitid_until_callback, raising=False)
    lost_cb = [False]
    rc_cb = jobs_mod._wait_and_settle_posix_scope(
        _DummyPosixProc(),  # type: ignore[arg-type]
        None,
        timeout=1.0,
        command=["cmd"],
        ownership_lost=lost_cb,
        on_settling=lambda: reaped_in_callback.__setitem__(0, True),
    )
    assert lost_cb == [True] and rc_cb is None and settling_killpg == []
    monkeypatch.undo()

    # 3. Same-key replay waits through an active `settling = 1` drain longer than 450 ms
    #    (`0.80s`) instead of prematurely reporting `failed`!
    fast_cmd = [sys.executable, "-c", "pass"]
    with ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, name, command_json, cwd, parent_claim_ref, idempotency_key,
                owner_pid, settling, status, pid, returncode, stdout_path, stderr_path,
                started_at, ended_at
            ) VALUES (
                'job-long-settle', 'settle', ?, ?, '', 'long-settle-key', ?, 1,
                'running', -99, NULL, '', '', '2026-01-01T00:00:00Z', NULL
            )
            """,
            (json.dumps(fast_cmd), str(Path.cwd().resolve()), os.getpid()),
        )

    def finish_after_long_drain() -> None:
        time.sleep(0.80)
        ledger._finalize_job_row("job-long-settle", "succeeded", 0)

    dt = threading.Thread(target=finish_after_long_drain)
    dt.start()
    settled_replay, _ = ledger.run_command(fast_cmd, idempotency_key="long-settle-key")
    dt.join(timeout=3.0)
    assert settled_replay.status == "succeeded" and settled_replay.returncode == 0

    # 4. Concurrent independent `JobLedger` constructors migrating an older schema (`jobs`
    #    without `settling`/`owner_pid`/`idempotency_key`) serialize cleanly via BEGIN IMMEDIATE!
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    legacy_db = tmp_path / "legacy-migrate" / "jobs.sqlite3"
    legacy_db.parent.mkdir(parents=True)
    raw_conn = sqlite3.connect(str(legacy_db))
    try:
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                command_json TEXT NOT NULL,
                cwd TEXT NOT NULL,
                parent_claim_ref TEXT NOT NULL,
                status TEXT NOT NULL,
                pid INTEGER,
                returncode INTEGER,
                stdout_path TEXT NOT NULL,
                stderr_path TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT
            )
            """
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    barrier = threading.Barrier(6)

    def init_migrated_ledger(_i: int) -> JobLedger:
        barrier.wait(timeout=5.0)
        return JobLedger(db_path=legacy_db)

    with ThreadPoolExecutor(max_workers=6) as pool:
        migrated = list(pool.map(init_migrated_ledger, range(6)))
    assert len(migrated) == 6

    # 5. Windows `_WindowsJobScope.terminate_and_close` waits for `ActiveProcesses == 0` before
    #    closing the handle, and retains `_handle` when native termination or wait fails!
    from agent_cli_core import _job_models as jm

    fake_ops: list[str] = []
    active_seq = iter([2, 1, 0])

    class _FakeK32:
        @staticmethod
        def TerminateJobObject(_h: object, _code: int) -> int:
            fake_ops.append("terminate")
            return 1

        @staticmethod
        def QueryInformationJobObject(
            _h: object, kind: int, ptr: object, size: int, ret_ptr: object
        ) -> int:
            assert kind == 1
            fake_ops.append("query")
            obj_attr = "_obj"
            getattr(ptr, obj_attr).ActiveProcesses = next(active_seq)
            getattr(ret_ptr, obj_attr).value = size
            return 1

        @staticmethod
        def CloseHandle(_h: object) -> int:
            fake_ops.append("close")
            return 1

    class _FailTermK32(_FakeK32):
        @staticmethod
        def TerminateJobObject(_h: object, _code: int) -> int:
            return 0

    import ctypes

    fake_windll = SimpleNamespace(kernel32=_FakeK32())
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    scope = jm._WindowsJobScope(999)
    scope.terminate_and_close(1.0)
    assert scope._handle == 0
    assert fake_ops == ["terminate", "query", "query", "query", "close"]

    fake_windll.kernel32 = _FailTermK32()
    bad_scope = jm._WindowsJobScope(888)
    with pytest.raises(OSError, match="TerminateJobObject"):
        bad_scope.terminate_and_close(0.2)
    assert bad_scope._handle == 888


def test_active_job_lock_abandoned_owner_and_cleanup_exception_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import time

    from agent_cli_core import jobs as jobs_mod

    # 1a. Non-TTY streams without COPILOT_AGENT_SESSION_ID refuse [TTY] unless --force-tty / TTY.
    non_tty = io.StringIO("")
    tty_refused = check_tty_plane(
        "agent-worktrees", environ={}, stdin=non_tty, stdout=non_tty
    )
    assert (
        tty_refused is not None
        and tty_refused["error"] == "tty-plane-requires-interactive-terminal"
    )
    assert (
        check_tty_plane(
            "agent-worktrees", force_tty=True, environ={}, stdin=non_tty, stdout=non_tty
        )
        is None
    )

    class _FakeTTY:
        @staticmethod
        def isatty() -> bool:
            return True

    assert (
        check_tty_plane(
            "agent-worktrees", environ={}, stdin=_FakeTTY(), stdout=_FakeTTY()
        )
        is None
    )

    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    # 1b. Repeated identical artifact registration succeeds idempotently (`ok: true`, exit 0).
    art_job, _ = ledger.run_command([sys.executable, "-c", "pass"])
    for _ in range(2):
        assert (
            run_job_cli(
                [
                    "record-artifact",
                    "--job-id",
                    art_job.job_id,
                    "--kind",
                    "pr",
                    "--ref",
                    "acme/repo#77",
                    "--json",
                ],
                db_path=db,
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["ok"] is True
    assert len(ledger.list_artifacts(job_id=art_job.job_id)) == 1

    # 1c. Nested `run_command` inside active `CE_JOB_ID` (including sanitized `environ={}`)
    #     fails fast before spawning a session, and outer job timeout still terminates cleanly!
    with pytest.raises(ValueError, match="Nested job run"):
        ledger.run_command(
            [sys.executable, "-c", "pass"],
            environ={"CE_JOB_ID": "job-outer-1"},
        )
    monkeypatch.setenv("CE_JOB_ID", "job-ambient-outer")
    with pytest.raises(ValueError, match="Nested job run"):
        ledger.run_command([sys.executable, "-c", "pass"], environ={})
    monkeypatch.delenv("CE_JOB_ID", raising=False)
    nested_effect = tmp_path / "nested-escaped.txt"
    lib_src = str(Path(__file__).resolve().parents[1] / "src")
    outer_nested_code = "\n".join(
        (
            "import pathlib, sys, time",
            f"sys.path.insert(0, {lib_src!r})",
            "from agent_cli_core import JobLedger",
            f"led = JobLedger(db_path=pathlib.Path({str(db)!r}))",
            "inner = (",
            "    'import pathlib, time; time.sleep(0.5); '",
            f"    \"pathlib.Path({str(nested_effect)!r}).write_text('x')\"",
            ")",
            "try:",
            "    led.run_command([sys.executable, '-c', inner])",
            "except ValueError:",
            "    time.sleep(10)",
        )
    )
    outer_timed, _ = ledger.run_command(
        [sys.executable, "-c", outer_nested_code], timeout=0.35
    )
    assert outer_timed.status == "timed_out" and outer_timed.returncode == 124
    time.sleep(0.6)
    assert not nested_effect.exists()

    # 2. Cross-process owner killed mid-run while a real child is still running keeps replay
    #    waiting (`timed_out` on short timeout) until the child exits, then settles `failed`!
    ready_file = tmp_path / "owner-ready.txt"
    cmd_target = [sys.executable, "-c", "pass"]
    owner_code = (
        f"import json, os, pathlib, subprocess, sys, time; sys.path.insert(0, {lib_src!r}); "
        "from agent_cli_core.jobs import JobLedger; "
        "from agent_cli_core._job_models import _ActiveJobLock; "
        f"led = JobLedger(db_path=pathlib.Path({str(db)!r})); "
        "jid = 'job-crashed-owner-1'; "
        "lk = _ActiveJobLock.acquire(jid, led._active_lock_path(jid)); "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.40)']); "
        "ctx = led._connect(); conn = ctx.__enter__(); "
        "conn.execute(\"INSERT INTO jobs (job_id, name, command_json, cwd, parent_claim_ref, "
        "idempotency_key, owner_pid, status, pid, returncode, stdout_path, stderr_path, "
        "started_at, ended_at) VALUES (?, 'crashed', ?, ?, '', 'crash-key', ?, 'running', "
        "?, NULL, '', '', '2026-01-01T00:00:00Z', NULL)\", "
        f"(jid, {json.dumps(cmd_target)!r}, {str(Path.cwd().resolve())!r}, "
        "os.getpid(), child.pid)); "
        "ctx.__exit__(None, None, None); "
        f"pathlib.Path({str(ready_file)!r}).write_text(str(child.pid)); "
        "time.sleep(30)"
    )
    crashed_owner = subprocess.Popen([sys.executable, "-c", owner_code])
    try:
        for _ in range(60):
            if ready_file.is_file():
                break
            time.sleep(0.05)
        assert ready_file.is_file()
        assert (
            jobs_mod._ActiveJobLock.probe_state(
                "job-crashed-owner-1", ledger._active_lock_path("job-crashed-owner-1")
            )
            == "held"
        )
    finally:
        crashed_owner.kill()
        crashed_owner.wait(timeout=5.0)

    short_replay, _ = ledger.run_command(cmd_target, idempotency_key="crash-key", timeout=0.05)
    assert short_replay.status == "timed_out" and short_replay.returncode == 124
    still_running = ledger.get_job("job-crashed-owner-1")
    assert still_running is not None and still_running.status == "running"

    crashed_rec, _ = ledger.run_command(cmd_target, idempotency_key="crash-key", timeout=3.0)
    assert crashed_rec.status == "failed" and crashed_rec.ended_at is not None

    # 3a. When `_terminate_process_scope` raises AFTER the child is dead, `.outcome.json` and
    #     SQLite `status='failed'` are persisted immediately!
    def boom_update(_jid: str, _pid: int) -> None:
        raise RuntimeError("trigger except BaseException")

    def boom_terminate_after_kill(
        proc: subprocess.Popen[bytes] | None, *_a: object, **_kw: object
    ) -> None:
        if proc is not None:
            proc.kill()
            proc.wait(timeout=3.0)
        raise TimeoutError("simulated Windows Job close timeout")

    monkeypatch.setattr(ledger, "_update_pid", boom_update)
    monkeypatch.setattr(jobs_mod, "_terminate_process_scope", boom_terminate_after_kill)
    with pytest.raises(TimeoutError, match="simulated Windows Job close"):
        ledger.run_command(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            idempotency_key="cleanup-dead-child-key",
        )
    monkeypatch.undo()

    dead_row = next(j for j in ledger.list_jobs() if j.idempotency_key == "cleanup-dead-child-key")
    assert dead_row.status == "failed" and dead_row.ended_at is not None
    receipt = json.loads(ledger._outcome_receipt_path(dead_row.job_id).read_text("utf-8"))
    assert receipt["status"] == "failed"

    # 3b. Pre-`_update_pid` failure prevents the gated child from ever executing effects
    #     even if `_terminate_process_scope` also raises!
    def boom_terminate_leave_alive(*_a: object, **_kw: object) -> None:
        raise TimeoutError("simulated cleanup failure leaving child alive")

    never_started = tmp_path / "gated-pre-pid-effect.txt"
    gated_cmd = [
        sys.executable,
        "-c",
        f"import pathlib; pathlib.Path({str(never_started)!r}).write_text('ran')",
    ]
    monkeypatch.setattr(ledger, "_update_pid", boom_update)
    monkeypatch.setattr(jobs_mod, "_terminate_process_scope", boom_terminate_leave_alive)
    with pytest.raises(TimeoutError, match="leaving child alive"):
        ledger.run_command(gated_cmd, idempotency_key="gated-pre-pid-key")
    monkeypatch.undo()
    time.sleep(0.25)
    assert not never_started.exists()
    recovered_gated, _ = ledger.run_command(
        gated_cmd, idempotency_key="gated-pre-pid-key", timeout=3.0
    )
    assert recovered_gated.status == "failed" and recovered_gated.ended_at is not None
    assert not never_started.exists()

    # 3c. Post-`_update_pid` failure (child already resumed with recorded `pid` in SQLite)
    #     when `_terminate_process_scope` raises keeps the outcome unsettled (`running`)
    #     until the surviving child actually exits!
    surviving_cmd = [sys.executable, "-c", "import time; time.sleep(0.45)"]
    monkeypatch.setattr(jobs_mod._WindowsJobScope, "close", lambda _self: None)
    if sys.platform == "win32":
        orig_resume = jobs_mod._WindowsJobScope.resume

        def resume_and_fail(
            self: jobs_mod._WindowsJobScope, proc: subprocess.Popen[bytes]
        ) -> None:
            orig_resume(self, proc)
            raise RuntimeError("trigger except after pid persisted and child resumed")

        monkeypatch.setattr(jobs_mod._WindowsJobScope, "resume", resume_and_fail)
    else:
        def wait_and_fail(*_a: object, **_kw: object) -> int | None:
            raise RuntimeError("trigger except after pid persisted and child resumed")

        monkeypatch.setattr(jobs_mod, "_wait_and_settle_posix_scope", wait_and_fail)
    monkeypatch.setattr(jobs_mod, "_terminate_process_scope", boom_terminate_leave_alive)
    with pytest.raises(TimeoutError, match="leaving child alive"):
        ledger.run_command(surviving_cmd, idempotency_key="cleanup-live-child-key")
    monkeypatch.undo()

    live_row = next(j for j in ledger.list_jobs() if j.idempotency_key == "cleanup-live-child-key")
    assert live_row.pid is not None
    if jobs_mod.pid_is_alive(live_row.pid):
        assert live_row.status == "running" and live_row.ended_at is None
        assert not ledger._outcome_receipt_path(live_row.job_id).exists()
    settled_live, _ = ledger.run_command(
        surviving_cmd, idempotency_key="cleanup-live-child-key", timeout=3.0
    )
    assert settled_live.status == "failed" and settled_live.ended_at is not None

    # 4a. Concurrent `JobLedger` constructors starting from a nonexistent DB succeed cleanly,
    #     and `_enable_wal_with_retry` retries transient `SQLITE_BUSY` on WAL activation!
    from concurrent.futures import ThreadPoolExecutor

    brand_new_db = tmp_path / "fresh-concurrent" / "jobs.sqlite3"
    start_barrier = __import__("threading").Barrier(8)

    def construct_fresh(_idx: int) -> JobLedger:
        start_barrier.wait(timeout=5.0)
        return JobLedger(db_path=brand_new_db)

    with ThreadPoolExecutor(max_workers=8) as pool:
        ledgers = list(pool.map(construct_fresh, range(8)))
    assert len(ledgers) == 8 and brand_new_db.is_file()

    wal_attempts = [0]

    class _BusyOnceConn:
        def execute(self, sql: str) -> None:
            assert sql == "PRAGMA journal_mode=WAL"
            wal_attempts[0] += 1
            if wal_attempts[0] < 3:
                raise __import__("sqlite3").OperationalError("database is locked")

    from agent_cli_core import _job_models as jm_mod

    jm_mod._enable_wal_with_retry(_BusyOnceConn())  # type: ignore[arg-type]
    assert wal_attempts[0] == 3

    # 4b. Startup hooks (`sitecustomize.py` via `PYTHONPATH`) never execute before the gate
    #     opens, and a non-Python target launches cleanly even under hostile `PYTHONHOME`!
    hook_dir = tmp_path / "evil-site"
    hook_dir.mkdir()
    hook_marker = tmp_path / "sitecustomize-ran.txt"
    (hook_dir / "sitecustomize.py").write_text(
        f"import pathlib; pathlib.Path({str(hook_marker)!r}).write_text('hooked')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ledger, "_update_pid", boom_update)
    with pytest.raises(RuntimeError, match="trigger except"):
        ledger.run_command(
            [sys.executable, "-c", "pass"],
            environ={**__import__("os").environ, "PYTHONPATH": str(hook_dir)},
        )
    monkeypatch.undo()
    time.sleep(0.2)
    assert not hook_marker.exists()

    non_py_cmd = (
        ["cmd.exe", "/c", "echo ok-non-python"]
        if sys.platform == "win32"
        else ["/bin/sh", "-c", "echo ok-non-python"]
    )
    non_py_rec, _ = ledger.run_command(
        non_py_cmd,
        environ={
            **__import__("os").environ,
            "PYTHONHOME": str(tmp_path / "nonexistent-pythonhome"),
        },
    )
    assert non_py_rec.status == "succeeded" and non_py_rec.returncode == 0

    # 4c. Surrogateescaped environment values encode/decode cleanly in the gate payload,
    #     and POSIX `_probe_scope_alive` detects surviving PGID descendants after root exit!
    surrogate_env = {"SURROGATE_PATH": "dir-\udcff-entry"}
    encoded_gate = b"1" + json.dumps(surrogate_env, ensure_ascii=True).encode("ascii")
    assert json.loads(encoded_gate[1:].decode("ascii")) == surrogate_env
    if sys.platform != "win32":
        sur_rec, _ = ledger.run_command(
            ["/bin/sh", "-c", "exit 0"],
            environ={**__import__("os").environ, **surrogate_env},
        )
        assert sur_rec.status == "succeeded"

    if sys.platform != "win32":
        desc_ready = tmp_path / "desc-ready.txt"
        posix_owner_code = (
            f"import json, os, pathlib, subprocess, sys, time; sys.path.insert(0, {lib_src!r}); "
            "from agent_cli_core.jobs import JobLedger; "
            "from agent_cli_core._job_models import _ActiveJobLock; "
            f"led = JobLedger(db_path=pathlib.Path({str(db)!r})); "
            "jid = 'job-posix-desc-1'; "
            "lk = _ActiveJobLock.acquire(jid, led._active_lock_path(jid)); "
            "root_p = subprocess.Popen(["
            "sys.executable, '-c', "
            "\"import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(0.50)']) \""
            "], start_new_session=True); "
            "root_p.wait(timeout=3.0); "
            "ctx = led._connect(); conn = ctx.__enter__(); "
            "conn.execute(\"INSERT INTO jobs (job_id, name, command_json, cwd, parent_claim_ref, "
            "idempotency_key, owner_pid, status, pid, returncode, stdout_path, stderr_path, "
            "started_at, ended_at) VALUES (?, 'desc', ?, ?, '', 'posix-desc-key', ?, 'running', "
            "?, NULL, '', '', '2026-01-01T00:00:00Z', NULL)\", "
            f"(jid, {json.dumps(cmd_target)!r}, {str(Path.cwd().resolve())!r}, "
            "os.getpid(), root_p.pid)); "
            "ctx.__exit__(None, None, None); "
            f"pathlib.Path({str(desc_ready)!r}).write_text(str(root_p.pid)); "
            "time.sleep(30)"
        )
        po = subprocess.Popen([sys.executable, "-c", posix_owner_code])
        try:
            for _ in range(60):
                if desc_ready.is_file():
                    break
                time.sleep(0.05)
            assert desc_ready.is_file()
        finally:
            po.kill()
            po.wait(timeout=5.0)
        desc_short, _ = ledger.run_command(
            cmd_target, idempotency_key="posix-desc-key", timeout=0.05
        )
        assert desc_short.status == "timed_out"
        desc_row = ledger.get_job("job-posix-desc-1")
        assert desc_row is not None and desc_row.status == "running"
        desc_settled, _ = ledger.run_command(
            cmd_target, idempotency_key="posix-desc-key", timeout=3.0
        )
        assert desc_settled.status == "failed" and desc_settled.ended_at is not None
    else:
        import os as _os_mod

        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(jobs_mod, "_HAS_PROCFS", False)
        monkeypatch.setattr(jobs_mod, "_probe_wait_pid", lambda _p, _c: False)
        monkeypatch.setattr(_os_mod, "killpg", lambda _pg, _sig: None, raising=False)
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 0, stdout="S\n", stderr=""),
        )
        assert jobs_mod._probe_scope_alive(55555, {}) is True
        monkeypatch.undo()
