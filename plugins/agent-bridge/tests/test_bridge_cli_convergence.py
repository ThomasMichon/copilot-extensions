"""Qualification tests for Wave 4D ``agent-bridge`` CLI convergence and Drill 2 feed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agent_cli_core import CE_JOB_ID, JobLedger, default_jobs_db_path

from agent_bridge import __main__ as cli
from agent_bridge import cli_convergence, session_targeting_cli


class _FakeBridgeClient:
    def __init__(self) -> None:
        self.sent_calls: list[tuple[str, str, str | None]] = []

    def list_sessions(self, status: str | None = None) -> list[dict[str, Any]]:
        rows = [
            {
                "session_id": "sess-101",
                "agent_name": "worker-alpha",
                "status": "idle",
                "turn_count": 2,
                "updated_at": "2026-12-13T20:00:00Z",
            },
            {
                "session_id": "sess-102",
                "agent_name": "worker-beta",
                "status": "running",
                "turn_count": 1,
                "updated_at": "2026-12-13T20:05:00Z",
            },
        ]
        if status:
            return [r for r in rows if r["status"] == status]
        return rows

    def read_range(
        self, _session_id: str, *, start: int = 1, end: int | None = None
    ) -> list[dict[str, Any]]:
        all_events: list[dict[str, Any]] = [
            {"id": 1, "event": "turn_started", "data": {"turn": 1}},
            {"id": 2, "event": "assistant_delta", "data": {"text": "ok"}},
            {"id": 3, "event": "turn_complete", "data": {"turn": 1}},
        ]
        return [
            e
            for e in all_events
            if int(e["id"]) >= start and (end is None or int(e["id"]) <= end)
        ]

    def stream_events(
        self, _session_id: str, *, after: int = 0, caller_id: str | None = None
    ) -> list[dict[str, Any]]:
        del caller_id
        events: list[dict[str, Any]] = [
            {"id": 0, "event": "_heartbeat", "data": {}},
            {"id": 1, "event": "turn_started", "data": {"turn": 1}},
            {"id": 2, "event": "turn_complete", "data": {"turn": 1}},
        ]
        return [e for e in events if e["id"] == 0 or int(e["id"]) > after]


def test_bridge_cli_convergence_drill2_feed_ndjson_dry_run_key_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    fake_client = _FakeBridgeClient()
    monkeypatch.setattr(cli, "_get_client", lambda **_k: fake_client)
    monkeypatch.setattr(cli, "_caller_id_for", lambda _a: "caller-test")

    # 1. `--dry-run` on `create`, `send`, `stop`, and `end` emits DryRunPlan without mutating:
    cli.main(["session", "create", "ssh:worker-1", "Run check", "--dry-run"])
    c_plan = json.loads(capsys.readouterr().out)
    assert c_plan["dry_run"] is True and c_plan["tier"] == "MUTATE"

    cli.main(["session", "send", "sess-101", "Ping worker", "--key", "b-k1", "--dry-run"])
    s_plan = json.loads(capsys.readouterr().out)
    assert s_plan["dry_run"] is True and s_plan["steps"][0]["key"] == "b-k1"

    cli.main(["session", "stop", "sess-101", "--dry-run"])
    st_plan = json.loads(capsys.readouterr().out)
    assert st_plan["tier"] == "SAFE"

    cli.main(["end", "sess-101", "--dry-run"])
    end_plan = json.loads(capsys.readouterr().out)
    assert end_plan["tier"] == "DESTRUCTIVE"

    # 2. Drill 2: `agent-bridge session feed <id>` streams structured NDJSON turn events:
    cli.main(["session", "feed", "sess-101", "--after", "1"])
    feed_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [(r["id"], r["event"]) for r in feed_rows] == [
        (2, "assistant_delta"),
        (3, "turn_complete"),
    ]

    cli.main(["session", "feed", "sess-101", "--follow"])
    follow_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["event"] for r in follow_rows] == ["turn_started", "turn_complete"]

    # 3. `MIGRATION_MAP` legacy alias (`list-sessions`) emits `[CLI-RELEARN]` and streams JSONL:
    cli.main(["list-sessions", "--format", "jsonl"])
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    sess_rows = [json.loads(ln) for ln in cap.out.strip().splitlines()]
    assert [r["session_id"] for r in sess_rows] == ["sess-101", "sess-102"]

    # 4. `send --key` replays idempotently and rejects conflicting prompt on same key:
    dispatched: list[tuple[str, str, str | None]] = []

    def fake_inner_send(args: Any) -> None:
        dispatched.append((args.target, args.prompt, args.idempotency_key))
        print(json.dumps({"target": args.target, "message_id": 42, "accepted": True}))

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", fake_inner_send)
    cli.main(["--json", "send", "sess-101", "Hello peer", "--key", "msg-k1"])
    first_send = json.loads(capsys.readouterr().out)
    assert first_send["message_id"] == 42
    assert len(dispatched) == 1

    cli.main(["--json", "send", "sess-101", "Hello peer", "--key", "msg-k1"])
    rep_send = json.loads(capsys.readouterr().out)
    assert rep_send["replayed"] is True and rep_send["message_id"] == 42
    assert len(dispatched) == 1

    with pytest.raises(SystemExit) as conflict_exc:
        cli.main(["--json", "send", "sess-101", "DIFFERENT PROMPT", "--key", "msg-k1"])
    assert conflict_exc.value.code == 2
    capsys.readouterr()

    # 5. `$CE_JOB_ID` emergent session artifact recording + `<1s` KillSwitch refusal:
    job_ledger = JobLedger(db_path=default_jobs_db_path())
    monkeypatch.setenv(CE_JOB_ID, "job-bridge-4d")
    cli_convergence.record_created_session_artifact("sess-999", target="ssh:worker-1")
    arts = job_ledger.list_artifacts(job_id="job-bridge-4d")
    assert any(a.kind == "bridge-session" and a.ref == "sess-999" for a in arts)

    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_BRIDGE_CONVERGENCE_GUID)
    with pytest.raises(SystemExit) as ks_dry:
        cli.main(["send", "sess-101", "Blocked", "--dry-run"])
    assert ks_dry.value.code == 2
    with pytest.raises(SystemExit) as ks_key:
        cli.main(["send", "sess-101", "Blocked", "--key", "k-ks"])
    assert ks_key.value.code == 2
    with pytest.raises(SystemExit) as ks_fmt:
        cli.main(["sessions", "--format", "jsonl"])
    assert ks_fmt.value.code == 2
