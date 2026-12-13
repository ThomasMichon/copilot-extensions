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


def test_sqlite_wal_job_ledger_captures_emergent_artifacts_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "state" / "jobs.sqlite3"
    ledger = JobLedger(db_path=db)

    # Dry-run emits preview without creating child processes.
    assert (
        run_job_cli(
            ["run", "--dry-run", "--json", "--", sys.executable, "-c", "print('hi')"],
            db_path=db,
        )
        == 0
    )
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True

    # Real `job run` propagates $CE_JOB_ID and $CE_PARENT_CLAIM_REF to child script,
    # which records two emergent artifacts (a worktree and a task) into SQLite WAL!
    child_code = (
        "import os; "
        "from agent_cli_core import record_emergent_artifact; "
        "print('parent=' + os.environ.get('CE_PARENT_CLAIM_REF', '')); "
        "assert record_emergent_artifact('worktree', 'host/repo/wt-child-1'); "
        "assert record_emergent_artifact('task', 'task-9001', metadata={'lane': 'triage'})"
    )
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    child_env = {**dict(__import__("os").environ), "PYTHONPATH": src_dir}
    job, artifacts = ledger.run_command(
        [sys.executable, "-c", child_code],
        name="drill-triage",
        parent_claim_ref="host/control/agent-root-1",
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

    # CLI `artifacts --format jsonl` and `collect --json` return exact structured records.
    assert run_job_cli(["artifacts", job.job_id, "--format", "jsonl"], db_path=db) == 0
    art_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(art_lines) == 2
    assert art_lines[1]["kind"] == "task"

    assert run_job_cli(["collect", job.job_id, "--json"], db_path=db) == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["ok"] is True
    assert "parent=host/control/agent-root-1" in collected["stdout"]
    assert len(collected["artifacts"]) == 2
    assert CE_JOB_ID == "CE_JOB_ID" and CE_PARENT_CLAIM_REF == "CE_PARENT_CLAIM_REF"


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
