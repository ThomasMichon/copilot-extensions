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

    def resolve_bridge(self, target: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "bridge": {
                "session_id": f"nat-{target}",
                "managed_session_id": str(target),
                "registered_session_id": None,
                "route": {"host": _kwargs["hosts"][0]} if _kwargs.get("hosts") else None,
            }
        }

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
            e for e in all_events if int(e["id"]) >= start and (end is None or int(e["id"]) <= end)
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

    # 3. `MIGRATION_MAP` legacy alias (`list-sessions --owned-only`) emits `[CLI-RELEARN]`:
    cli.main(["list-sessions", "--owned-only", "--format", "jsonl"])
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


def test_bridge_round2_routing_fingerprint_streaming_recovery_and_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers routing scope, intent fingerprinting, live streaming, recovery, and catalog."""
    import io

    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    fake_client: Any = _FakeBridgeClient()
    fake_client._base = "http://127.0.0.1:4770"
    fake_client.list_targets = lambda **_k: {
        "targets": [
            {"handle": "sess-101", "kind": "managed", "sources": ["managed"]},
            {"handle": "wt-live-1", "kind": "worktree", "sources": ["worktree"], "project": "p1"},
        ],
        "sources": {"managed": {"completeness": "complete"}},
    }
    monkeypatch.setattr(cli, "_get_client", lambda **_k: fake_client)
    monkeypatch.setattr(cli, "_caller_id_for", lambda _a: "caller-test")
    monkeypatch.setattr(cli, "_sender_repo", lambda: "repo-alpha")

    # 1. `feed --follow` rejects `--format json` / `--format table` before opening stream:
    with pytest.raises(SystemExit) as bad_follow_json:
        cli.main(["feed", "sess-101", "--follow", "--format", "json"])
    assert bad_follow_json.value.code == 2
    with pytest.raises(SystemExit) as bad_follow_tbl:
        cli.main(["feed", "sess-101", "--follow", "--format", "table"])
    assert bad_follow_tbl.value.code == 2
    capsys.readouterr()

    # 2. Ordinary `sessions --format jsonl` preserves the default multi-source catalog:
    from agent_bridge import local_session_catalog, workspace_creation_cli

    monkeypatch.setattr(local_session_catalog, "complete_catalog", lambda _c, res: res)
    cli.main(["sessions", "--format", "jsonl"])
    cat_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["handle"] for r in cat_rows] == ["sess-101", "wt-live-1"]

    # 2b. `create --creation-key` records `$CE_JOB_ID` emergent session artifact (fresh + retry):
    job_ledger = JobLedger(db_path=default_jobs_db_path())
    monkeypatch.setenv(CE_JOB_ID, "job-ck-1")
    fake_client.start_session = lambda **_k: {
        "session_id": "sess-ck-77",
        "creation": {
            "status": "complete",
            "native_session_id": "nat-ck-77",
            "worktree": {"id": "wt-ck", "path": str(tmp_path)},
        },
    }
    fake_client.get_session = lambda _sid: {"status": "idle", "turn_count": 0}
    monkeypatch.setattr(cli, "_get_caller_session_id", lambda: None)
    monkeypatch.setattr(cli, "_worktrees_get", lambda _f: None)
    monkeypatch.setattr(cli, "_startup_request_timeout", lambda **_k: 30.0)
    monkeypatch.setattr(cli, "_connection_identity", lambda *_a: {})
    monkeypatch.setattr(session_targeting_cli, "_hold_protocol_floor", lambda *_a: None)
    from agent_bridge import session_start_cli

    monkeypatch.setattr(session_start_cli, "_read_agent_inventory", lambda _c: {})
    monkeypatch.setattr(
        session_start_cli,
        "_prepare_sender_preference",
        lambda *_a, **_k: type("_Pref", (), {"project": "repo-alpha"})(),
    )
    ck_args = cli.build_parser().parse_args(
        ["--json", "create", "agent-a", "--creation-key", "ck-1", "--worktree-id", "wt-ck"]
    )
    workspace_creation_cli.create(ck_args, fake_client, caller_id="caller-test")
    workspace_creation_cli.create(ck_args, fake_client, caller_id="caller-test")
    capsys.readouterr()
    ck_arts = [a for a in job_ledger.list_artifacts(job_id="job-ck-1") if a.ref == "sess-ck-77"]
    assert len(ck_arts) == 1 and ck_arts[0].kind == "bridge-session"
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    # 3. Effective routing scope (`--host`) and intent (`--notify`, `--sender`) isolate keys:
    seen: list[tuple[str | None, str | None, bool, str | None]] = []

    def inspect_inner_send(args: Any) -> None:
        # Verify `--prompt-file -` is preserved for `--plugin-context-stdin` while stdin read once:
        resolved = session_targeting_cli._resolve_prompt(args, required=True)
        seen.append((getattr(args, "host", None), args.prompt_file, bool(args.notify), resolved))
        print(
            json.dumps(
                {"target": args.target, "host": getattr(args, "host", None), "outcome": "steered"}
            )
        )

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", inspect_inner_send)

    cli.main(["--json", "send", "wt-1", "Check", "--host", "host-a", "--key", "route-k1"])
    out_a = json.loads(capsys.readouterr().out)
    assert out_a["host"] == "host-a" and len(seen) == 1

    # Different `--host` with same `--key` must send to host-b rather than replaying host-a:
    cli.main(["--json", "send", "wt-1", "Check", "--host", "host-b", "--key", "route-k1"])
    out_b = json.loads(capsys.readouterr().out)
    assert out_b["host"] == "host-b" and len(seen) == 2

    # Changing `--notify` or `--sender` on same route + key must fail closed (exit 2):
    cli.main(["--json", "send", "live:m1:repo-alpha:wt-1", "Check", "--key", "intent-k1"])
    capsys.readouterr()
    with pytest.raises(SystemExit) as intent_mismatch:
        cli.main(
            [
                "--json",
                "send",
                "live:m1:repo-alpha:wt-1",
                "Check",
                "--notify",
                "--key",
                "intent-k1",
            ]
        )
    assert intent_mismatch.value.code == 2
    with pytest.raises(SystemExit) as sender_mismatch:
        cli.main(
            [
                "--json",
                "send",
                "live:m1:repo-alpha:wt-1",
                "Check",
                "--sender",
                "other",
                "--key",
                "intent-k1",
            ]
        )
    assert sender_mismatch.value.code == 2
    capsys.readouterr()

    # 4. `--plugin-context-stdin --prompt-file -` keeps `args.prompt_file == "-"` intact:
    envelope = json.dumps(
        {"plugin_context": {"version": 1, "cwd": str(tmp_path), "plugins": []}, "prompt": "Boot"}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(envelope))
    cli.main(
        [
            "--json",
            "send",
            "live:m1:repo-alpha:wt-1",
            "--plugin-context-stdin",
            "--prompt-file",
            "-",
            "--key",
            "ctx-k1",
        ]
    )
    capsys.readouterr()
    assert seen[-1][1] == "-" and seen[-1][3] == envelope

    # 5. Busy refusal (75) forwards structured JSON to stdout AND releases uncommitted receipt:
    busy_attempts = 0

    def busy_then_ok(args: Any) -> None:
        nonlocal busy_attempts
        busy_attempts += 1
        if busy_attempts == 1:
            print(
                json.dumps(
                    {
                        "outcome": "refused_busy",
                        "target": args.target,
                        "retryable": True,
                        "reason": "busy",
                    }
                )
            )
            raise SystemExit(75)
        print(json.dumps({"outcome": "delivered", "target": args.target}))

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", busy_then_ok)
    with pytest.raises(SystemExit) as busy_exc:
        cli.main(["--json", "send", "sess-101", "Work", "--key", "busy-k1"])
    assert busy_exc.value.code == 75
    busy_out = json.loads(capsys.readouterr().out)
    assert busy_out["outcome"] == "refused_busy"

    # Subsequent retry after 75 succeeds cleanly:
    cli.main(["--json", "send", "sess-101", "Work", "--key", "busy-k1"])
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["outcome"] == "delivered" and busy_attempts == 2

    # 6. Uncertain receipt on receiver-deduplicated `live:` target recovers via receiver retry:
    crash_attempts = 0

    def crash_then_dedup(args: Any) -> None:
        nonlocal crash_attempts
        crash_attempts += 1
        if crash_attempts == 1:
            raise RuntimeError("connection dropped mid-flight")
        assert args.idempotency_key == "unc-k1"
        print(json.dumps({"outcome": "duplicate", "target": args.target, "message_id": 88}))

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", crash_then_dedup)
    with pytest.raises(RuntimeError):
        cli.main(["--json", "send", "live:m1:repo-alpha:wt-1", "Ping", "--key", "unc-k1"])
    capsys.readouterr()

    cli.main(["--json", "send", "live:m1:repo-alpha:wt-1", "Ping", "--key", "unc-k1"])
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["outcome"] == "duplicate" and rec_out["message_id"] == 88

    # 7. Effective `--caller` is fingerprinted, and managed-bridge (`managed_session_id`)
    #    lost-response receipts recover via receiver-side deduplication:
    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", inspect_inner_send)
    monkeypatch.setattr(
        cli, "_caller_id_for", lambda a: getattr(a, "caller", None) or "caller-default"
    )
    cli.main(["--json", "send", "--caller", "caller-A", "wt-1", "Msg", "--key", "cal-k1"])
    capsys.readouterr()
    with pytest.raises(SystemExit) as caller_conflict:
        cli.main(["--json", "send", "--caller", "caller-B", "wt-1", "Msg", "--key", "cal-k1"])
    assert caller_conflict.value.code == 2
    capsys.readouterr()

    fake_client.resolve_bridge = lambda *_a, **_k: {
        "bridge": {
            "session_id": "nat-1",
            "managed_session_id": "mgd-1",
            "registered_session_id": None,
        }
    }
    mgd_attempts = 0

    def mgd_lost_then_dedup(args: Any) -> None:
        nonlocal mgd_attempts
        mgd_attempts += 1
        if mgd_attempts == 1:
            raise RuntimeError("lost HTTP response on managed bridge")
        print(json.dumps({"outcome": "duplicate", "target": args.target, "managed": "mgd-1"}))

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", mgd_lost_then_dedup)
    with pytest.raises(RuntimeError):
        cli.main(["--json", "send", "wt-managed", "Hello", "--key", "mgd-k1"])
    capsys.readouterr()

    cli.main(["--json", "send", "wt-managed", "Hello", "--key", "mgd-k1"])
    mgd_rec = json.loads(capsys.readouterr().out)
    assert mgd_rec["outcome"] == "duplicate" and mgd_rec["managed"] == "mgd-1"

    # 8. `--live-receipt-only --key` maps `idempotency_key` without caching null receipts:
    receipt_calls: list[tuple[bool, str | None]] = []

    def receipt_probe_then_real_send(args: Any) -> None:
        receipt_calls.append((bool(args.live_receipt_only), args.idempotency_key))
        if args.live_receipt_only:
            print(json.dumps({"receipt": None, "target": args.target}))
        else:
            print(json.dumps({"outcome": "delivered", "target": args.target}))

    monkeypatch.setattr(session_targeting_cli, "_cmd_send_inner", receipt_probe_then_real_send)
    cli.main(
        [
            "--json",
            "send",
            "live:m1:repo-alpha:wt-1",
            "Hello",
            "--live-receipt-only",
            "--key",
            "ro-k1",
        ]
    )
    probe_out = json.loads(capsys.readouterr().out)
    assert probe_out["receipt"] is None

    # Subsequent real send with the same `--key` must actually execute rather than replay null:
    cli.main(["--json", "send", "live:m1:repo-alpha:wt-1", "Hello", "--key", "ro-k1"])
    real_out = json.loads(capsys.readouterr().out)
    assert real_out["outcome"] == "delivered"
    assert receipt_calls == [(True, "ro-k1"), (False, "ro-k1")]


def test_bridge_round10_persisted_admission_identity_prevents_handle_retargeting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a lost response, workspace handle rollover to session B never retargets session B."""

    durable = tmp_path / "durable-r10"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home-r10"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    current_bridge = {
        "session_id": "nat-sess-A",
        "managed_session_id": "mgd-sess-A",
        "registered_session_id": None,
    }
    managed_deliveries: list[tuple[str, str, str]] = []
    managed_store: dict[tuple[str, str], dict[str, Any]] = {}
    drop_first_response = True

    class _RolloverBridgeClient(_FakeBridgeClient):
        _base = "http://127.0.0.1:4770"

        def resolve_bridge(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"bridge": dict(current_bridge)}

        def submit_managed_message(
            self,
            session_id: str,
            prompt: str,
            *,
            idempotency_key: str,
            expected_native_session_id: str,
            caller_id: str | None = None,
        ) -> dict[str, Any]:
            nonlocal drop_first_response
            del caller_id
            managed_deliveries.append((session_id, expected_native_session_id, idempotency_key))
            pair = (session_id, idempotency_key)
            is_dup = pair in managed_store
            if not is_dup:
                managed_store[pair] = {
                    "queue_id": f"q-{len(managed_store) + 1}",
                    "session_id": session_id,
                    "native_session_id": expected_native_session_id,
                    "idempotency_key": idempotency_key,
                    "prompt": prompt,
                    "state": "queued",
                }
            if drop_first_response:
                drop_first_response = False
                raise RuntimeError("simulated lost HTTP response after session A accepted")
            return {**managed_store[pair], "duplicate": is_dup}

    from agent_bridge import hosting_admission_cli, startup_observation

    roll_client = _RolloverBridgeClient()
    monkeypatch.setattr(cli, "_get_client", lambda **_k: roll_client)
    monkeypatch.setattr(cli, "_caller_id_for", lambda _a: "caller-r10")
    monkeypatch.setattr(cli, "_sender_repo", lambda: "repo-r10")
    monkeypatch.setattr(hosting_admission_cli, "configure_client", lambda *_a, **_k: None)
    monkeypatch.setattr(startup_observation, "configure_client", lambda *_a, **_k: None)

    # Attempt 1: resolves `wt-rollover` -> session A (`mgd-sess-A`), accepts, loses response:
    with pytest.raises(RuntimeError, match="lost HTTP response"):
        cli.main(["--json", "send", "wt-rollover", "Run migration", "--key", "pin-k1"])
    capsys.readouterr()
    assert managed_deliveries == [("mgd-sess-A", "nat-sess-A", "pin-k1")]

    # Workspace handle `wt-rollover` rolls over to session B before caller retries:
    current_bridge.update({"session_id": "nat-sess-B", "managed_session_id": "mgd-sess-B"})

    # Attempt 2: reuses persisted session A identity (`mgd-sess-A`), NEVER delivers to session B:
    cli.main(["--json", "send", "wt-rollover", "Run migration", "--key", "pin-k1"])
    retry_out = json.loads(capsys.readouterr().out)
    assert retry_out["duplicate"] is True
    assert retry_out["session_id"] == "mgd-sess-A"
    assert all(sid == "mgd-sess-A" for sid, _, _ in managed_deliveries)
    assert ("mgd-sess-B", "pin-k1") not in managed_store

    # Also verify non-bridge live inbox handle pinning (`--notify` bypasses `--bridge`):
    current_live = {"session_id": "live-sess-A"}
    live_targets_seen: list[tuple[str, str | None, bool]] = []
    live_attempts = 0

    class _RolloverLiveClient(_FakeBridgeClient):
        _base = "http://127.0.0.1:4770"

        def resolve_live_session(self, handle: str, **_k: Any) -> dict[str, Any] | None:
            if handle in ("live-sess-A", "live-sess-B"):
                return {"session_id": handle}
            return dict(current_live)

        def daemon_supports(self, _v: int) -> bool:
            return True

    live_client = _RolloverLiveClient()
    monkeypatch.setattr(cli, "_get_client", lambda **_k: live_client)

    def fake_deliver_live(_c: Any, a: Any, session_id: str, _prompt: str, **_kw: Any) -> None:
        nonlocal live_attempts
        live_attempts += 1
        live_targets_seen.append(
            (
                session_id,
                getattr(a, "expected_session_id", None),
                bool(getattr(a, "exact_session", False)),
            )
        )
        if live_attempts == 1:
            raise RuntimeError("lost live inbox HTTP response")
        from agent_bridge.send_outcome import emit

        emit({"outcome": "duplicate", "target": session_id, "accepted": True})

    monkeypatch.setattr(session_targeting_cli, "_deliver_to_live_session", fake_deliver_live)
    monkeypatch.setattr(startup_observation, "refuse_live_target", lambda *_a, **_k: None)

    with pytest.raises(RuntimeError, match="lost live inbox"):
        cli.main(
            ["--json", "send", "--notify", "wt-live-handle", "Heads up", "--key", "pin-live-1"]
        )
    capsys.readouterr()

    # Rollover `wt-live-handle` to `live-sess-B`:
    current_live["session_id"] = "live-sess-B"

    cli.main(["--json", "send", "--notify", "wt-live-handle", "Heads up", "--key", "pin-live-1"])
    live_retry_out = json.loads(capsys.readouterr().out)
    assert live_retry_out["target"] == "live-sess-A"
    assert live_targets_seen == [
        ("live-sess-A", "live-sess-A", True),
        ("live-sess-A", "live-sess-A", True),
    ]

    # Round 11a: Caller-supplied `--expected-session-id` is preserved and never overwritten
    # when `wt-live-handle` resolves to `live-sess-B`:
    from agent_bridge.send_outcome import SendRefused

    def enforce_expected_live(_c: Any, a: Any, session_id: str, _prompt: str, **_kw: Any) -> None:
        exp = getattr(a, "expected_session_id", None)
        if exp and exp != session_id:
            raise SendRefused(
                "refused_unavailable",
                reason="expected_mismatch",
                retryable=False,
                target=session_id,
                error=f"expected {exp}, got {session_id}",
            )
        from agent_bridge.send_outcome import emit

        emit({"outcome": "steered", "target": session_id, "accepted": True})

    monkeypatch.setattr(session_targeting_cli, "_deliver_to_live_session", enforce_expected_live)
    with pytest.raises(SystemExit) as exp_mismatch:
        cli.main(
            [
                "--json",
                "send",
                "--notify",
                "wt-live-handle",
                "Wrong session?",
                "--expected-session-id",
                "live-sess-A",
                "--key",
                "exp-mismatch-k1",
            ]
        )
    assert exp_mismatch.value.code == 69
    exp_err_out = json.loads(capsys.readouterr().out)
    assert exp_err_out["reason"] == "expected_mismatch"

    # Round 11b: Managed-session sends using `--legacy-selector` or `--queue` without a
    # receiver-deduplicated admission identity are rejected before `submit_prompt` and
    # release their reservation so the key is not poisoned:
    acp_submissions: list[str] = []

    class _ManagedOnlyNoLiveClient(_FakeBridgeClient):
        _base = "http://127.0.0.1:4770"

        def resolve_live_session(self, _handle: str, **_k: Any) -> dict[str, Any] | None:
            return None

        def submit_prompt(self, session_id: str, *_a: Any, **_k: Any) -> dict[str, Any]:
            acp_submissions.append(session_id)
            return {"turn_index": 1}

    monkeypatch.setattr(cli, "_get_client", lambda **_k: _ManagedOnlyNoLiveClient())
    for unsupported_flag in ("--legacy-selector", "--queue"):
        with pytest.raises(SystemExit) as unsup_exc:
            cli.main(
                [
                    "--json",
                    "send",
                    "wt-managed-only",
                    "Prompt",
                    unsupported_flag,
                    "--key",
                    "unkeyed-acp-k1",
                ]
            )
        assert unsup_exc.value.code == 2
        unsup_out = json.loads(capsys.readouterr().out)
        assert unsup_out["outcome"] == "refused_invalid"
        assert unsup_out["reason"] == "unkeyed_admission_target"
    assert acp_submissions == []

    # Because the reservation was released on refusal, a valid `--bridge` send with the
    # same `--key` on a different mode/scope or valid target is never left stuck in `uncertain`:
    from agent_bridge._bridge_key_ledger import BridgeKeyLedger

    assert BridgeKeyLedger().get_admission_identity("any", "unkeyed-acp-k1") is None

    # Round 12: Transient `resolve_bridge` failure during preliminary identity lookup
    # refuses with `bridge_selection_unavailable` (69) BEFORE invoking `legacy_send`,
    # never bypassing the ledger to deliver unpinned:
    transient_calls = 0
    unpinned_deliveries: list[str] = []

    class _TransientResolveClient(_FakeBridgeClient):
        _base = "http://127.0.0.1:4770"

        def resolve_bridge(self, target: str, **_kw: Any) -> dict[str, Any]:
            nonlocal transient_calls
            transient_calls += 1
            if transient_calls == 1:
                raise RuntimeError("transient lookup blip")
            return super().resolve_bridge(target, **_kw)

        def submit_managed_message(
            self,
            session_id: str,
            prompt: str,
            *,
            idempotency_key: str,
            expected_native_session_id: str,
            caller_id: str | None = None,
        ) -> dict[str, Any]:
            del prompt, caller_id
            unpinned_deliveries.append(session_id)
            return {
                "queue_id": "q-trans-1",
                "session_id": session_id,
                "native_session_id": expected_native_session_id,
                "idempotency_key": idempotency_key,
                "duplicate": False,
            }

    monkeypatch.setattr(cli, "_get_client", lambda **_k: _TransientResolveClient())
    with pytest.raises(SystemExit) as trans_refused:
        cli.main(["--json", "send", "wt-trans", "Hello", "--key", "trans-k1"])
    assert trans_refused.value.code == 69
    trans_err = json.loads(capsys.readouterr().out)
    assert trans_err["reason"] == "bridge_selection_unavailable"
    assert unpinned_deliveries == []

    # Subsequent retry once lookup recovers pins identity and delivers exactly once:
    cli.main(["--json", "send", "wt-trans", "Hello", "--key", "trans-k1"])
    trans_ok = json.loads(capsys.readouterr().out)
    assert trans_ok["session_id"] == "wt-trans"
    assert unpinned_deliveries == ["wt-trans"]

    # Round 13: Dynamic-port daemon restart / cutover (`_base` port changes) + handle rollover
    # retains the saved admission identity via stable `effective_config_dir()` service scope,
    # while explicit `AGENT_BRIDGE_BASE_URL` authorities remain isolated:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "bridge-cfg-r13"))
    cutover_bridge = {
        "session_id": "nat-cut-A",
        "managed_session_id": "mgd-cut-A",
        "registered_session_id": None,
    }
    cutover_deliveries: list[str] = []
    cutover_store: dict[tuple[str, str], dict[str, Any]] = {}
    cutover_drop_first = True

    class _DynamicPortBridgeClient(_FakeBridgeClient):
        def __init__(self, base: str) -> None:
            super().__init__()
            self._base = base

        def resolve_bridge(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"bridge": dict(cutover_bridge)}

        def submit_managed_message(
            self,
            session_id: str,
            prompt: str,
            *,
            idempotency_key: str,
            expected_native_session_id: str,
            caller_id: str | None = None,
        ) -> dict[str, Any]:
            nonlocal cutover_drop_first
            del prompt, caller_id
            cutover_deliveries.append(session_id)
            pair = (session_id, idempotency_key)
            is_dup = pair in cutover_store
            if not is_dup:
                cutover_store[pair] = {
                    "queue_id": "q-cut-1",
                    "session_id": session_id,
                    "native_session_id": expected_native_session_id,
                    "idempotency_key": idempotency_key,
                }
            if cutover_drop_first:
                cutover_drop_first = False
                raise RuntimeError("lost response right before ZDD port cutover")
            return {**cutover_store[pair], "duplicate": is_dup}

    active_port = ["http://127.0.0.1:51001"]
    monkeypatch.setattr(cli, "_get_client", lambda **_k: _DynamicPortBridgeClient(active_port[0]))
    with pytest.raises(RuntimeError, match="before ZDD port cutover"):
        cli.main(["--json", "send", "wt-cutover", "Ship", "--key", "cut-k1"])
    capsys.readouterr()

    # Simulate both dynamic-port daemon restart AND workspace handle rollover to session B:
    active_port[0] = "http://127.0.0.1:59002"
    cutover_bridge.update({"session_id": "nat-cut-B", "managed_session_id": "mgd-cut-B"})

    cli.main(["--json", "send", "wt-cutover", "Ship", "--key", "cut-k1"])
    cut_retry = json.loads(capsys.readouterr().out)
    assert cut_retry["duplicate"] is True and cut_retry["session_id"] == "mgd-cut-A"
    assert cutover_deliveries == ["mgd-cut-A", "mgd-cut-A"]

    # Explicit `AGENT_BRIDGE_BASE_URL` remains isolated from the discovered local service:
    monkeypatch.setenv("AGENT_BRIDGE_BASE_URL", "http://127.0.0.1:61999")
    cli.main(["--json", "send", "wt-cutover", "Ship", "--key", "cut-k1"])
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["session_id"] == "mgd-cut-B"
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
