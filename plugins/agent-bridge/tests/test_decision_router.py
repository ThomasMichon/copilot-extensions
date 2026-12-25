"""Tests for resident decision-model client, FleetSnapshotProvider, and 3-tier PromptRouter."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.decision_client import DecisionRpcError, PersistentDecisionClient
from agent_bridge.decision_config import DecisionRouterConfig, DecisionThresholds
from agent_bridge.events import EventLog
from agent_bridge.fleet_snapshot import (
    FleetSnapshot,
    FleetSnapshotProvider,
    WorktreeSnapshotItem,
    extract_turn_excerpts_from_log,
    load_enrichment_file,
    truncate_head_tail,
)
from agent_bridge.prompt_router import PromptRouter, ShadowLogWriter, find_explicit_mentions
from agent_bridge.routes import decisions as decisions_route
from agent_bridge.routes.worktree_refresh import WorktreeRefreshOwner


def _make_agents(count: int) -> list[WorktreeSnapshotItem]:
    return [
        WorktreeSnapshotItem(
            worktree_id=f"wt-item-{i:02d}-a{i:03x}",
            short_id=f"a{i:03x}",
            repo="example-repo",
            machine="host-a",
            state="running" if i < 3 else "idle",
            title=f"Worktree task {i} handling subsystem-{i}",
            summary=f"Summary for subsystem-{i}",
            last_user_prompt=f"Previous prompt {i}",
            last_assistant_message=f"Finished step {i}. Should I continue with option B?",
            last_turn_age_s=float(i * 60),
        )
        for i in range(count)
    ]


def _make_snapshot(count: int, *, age_s: float = 5.0) -> FleetSnapshot:
    return FleetSnapshot(
        snapshot_at=time.time(),
        snapshot_age_s=age_s,
        source="agent-bridge-local",
        spoke_health={"host-a": "connected"},
        active_holds=["hold-1"],
        domain_glossary={"alpha": "Subsystem alpha core"},
        agents=_make_agents(count),
    )


class FakeAsker:
    """Deterministic fake DecisionAsker recording every RPC call."""

    def __init__(self, handler: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        self.calls: list[dict[str, Any]] = []
        self._handler = handler

    async def ask(
        self,
        *,
        context: dict[str, Any],
        questions: list[dict[str, Any]],
        model: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        call = {
            "context": context,
            "questions": questions,
            "model": model,
            "timeout_ms": timeout_ms,
        }
        self.calls.append(call)
        return self._handler(call)


def _clean_safety_answers(overrides: dict[str, float] | None = None) -> list[dict[str, Any]]:
    ov = overrides or {}
    names = (
        "destructive_or_irreversible",
        "deploy_or_live_host_mutation",
        "hold_or_authority_change",
        "multi_target_coordination",
        "context_dependent_or_underspecified",
    )
    return [{"name": n, "kind": "boolean", "probability": ov.get(n, 0.01)} for n in names]


def _choice_ans(
    name: str, probs: list[tuple[str, float]], *, tied: bool = False
) -> dict[str, Any]:
    ordered = sorted(probs, key=lambda x: x[1], reverse=True)
    return {
        "name": name,
        "kind": "choice",
        "value": ordered[0][0],
        "tied": tied,
        "confidence": ordered[0][1],
        "probabilities": [{"value": v, "probability": p} for v, p in probs],
    }


def test_truncate_head_tail_preserves_closing_question() -> None:
    text = (
        "Opening context about build status. "
        + ("middle filler " * 40)
        + "Should I proceed with step 2?"
    )
    out = truncate_head_tail(text, 120)
    assert len(out) <= 120
    assert out.startswith("Opening context")
    assert out.endswith("Should I proceed with step 2?")


def test_extract_turn_excerpts_from_event_log() -> None:
    ev_log = EventLog()
    ev_log.append("user_message", {"content": "Check the failing parser test"})
    ev_log.append("assistant_message", {"content": "Fixed parser test. Ready to open PR?"})
    u, a, age = extract_turn_excerpts_from_log(ev_log)
    assert u == "Check the failing parser test"
    assert a == "Fixed parser test. Ready to open PR?"
    assert age is not None and age >= 0.0


def test_fleet_snapshot_large_fleet_drops_dormant_excerpts_and_loads_enricher(
    tmp_path: Path,
) -> None:
    enrich = tmp_path / "enrich.json"
    enrich.write_text(
        json.dumps(
            {
                "active_holds": ["soak-hold"],
                "domain_glossary": {"codename-x": "vessel power design"},
                "effort_intents": {"eff-1": "Migrate subsystem safely"},
                "worktree_notes": {"a000": "Extra operator note"},
            }
        ),
        encoding="utf-8",
    )
    bad = tmp_path / "missing.json"

    app = FastAPI()
    entries = [
        {
            "id": f"wt-{i:03d}-a{i:03x}",
            "repo": "repo-a",
            "machine": "host-a",
            "status": "idle",
            "title": f"Task {i}",
            "active_effort": "eff-1" if i == 0 else "",
        }
        for i in range(95)
    ]
    app.state.worktree_discovery_cache = SimpleNamespace(
        _cache={"repo-a": entries},
        _refresh=SimpleNamespace(last_completed_at=time.time() - 3.0),
    )

    provider = FleetSnapshotProvider(enrichment_files=[str(enrich), str(bad)])
    snap = provider.build_from_app(app)
    assert snap.active_holds == ["soak-hold"]
    assert snap.domain_glossary["codename-x"] == "vessel power design"
    assert snap.agents[0].effort_intent == "Migrate subsystem safely"
    assert snap.agents[0].extra_note == "Extra operator note"

    # Mark one agent dormant and one fresh; Wave 1 on >90 agents drops dormant excerpts only
    snap.agents[0].last_user_prompt = "Recent prompt"
    snap.agents[0].last_turn_age_s = 120.0
    snap.agents[1].last_user_prompt = "Old prompt"
    snap.agents[1].last_turn_age_s = 100_000.0
    rendered = snap.to_dict(detail="wave1")
    assert rendered["agents"][0]["last_user_prompt"] == "Recent prompt"
    assert "last_user_prompt" not in rendered["agents"][1]
    rendered_w2 = snap.to_dict(detail="wave2")
    assert rendered_w2["agents"][1]["last_user_prompt"] == "Old prompt"


@pytest.mark.asyncio
async def test_tier1_choice_routes_cleanly_and_writes_shadow_log(tmp_path: Path) -> None:
    snap = _make_snapshot(5)
    shadow = tmp_path / "shadow.jsonl"
    cfg = DecisionRouterConfig(shadow_log_path=str(shadow))

    def handler(_call: dict[str, Any]) -> dict[str, Any]:
        return {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans(
                    "ask_type",
                    [
                        ("route-verbatim", 0.88),
                        ("draft-and-route", 0.08),
                        ("spawn-new-agent", 0.02),
                        ("steward-direct", 0.02),
                    ],
                ),
                _choice_ans(
                    "omnibox_outcome",
                    [
                        ("route-existing", 0.92),
                        ("create-worktree", 0.03),
                        ("steward-answer", 0.03),
                        ("queue-task", 0.02),
                    ],
                ),
                _choice_ans(
                    "target_worktree",
                    [
                        ("wt-2", 0.91),
                        ("wt-0", 0.04),
                        ("wt-1", 0.02),
                        ("wt-3", 0.01),
                        ("wt-4", 0.01),
                        ("steward-self", 0.005),
                        ("new-worktree", 0.005),
                    ],
                ),
                *_clean_safety_answers(),
            ],
        }

    asker = FakeAsker(handler)
    writer = ShadowLogWriter(shadow, max_bytes=1024 * 1024)
    try:
        decision = await PromptRouter(asker, cfg, shadow_writer=writer).route(
            "Continue subsystem-2", snap, mode="shadow"
        )
        writer.flush()
    finally:
        writer.close()
    assert decision.action == "route-existing"
    assert decision.target_short_id == "a002"
    assert decision.tier == "tier1-choice"
    assert decision.waves == 1
    assert len(asker.calls) == 1
    lines = shadow.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert logged["action"] == "route-existing"
    assert logged["target_short_id"] == "a002"


@pytest.mark.asyncio
async def test_tier2_booleans_handles_18_worktrees_in_single_rpc(tmp_path: Path) -> None:
    snap = _make_snapshot(18)
    cfg = DecisionRouterConfig(shadow_log_path=str(tmp_path / "s.jsonl"))

    def handler(call: dict[str, Any]) -> dict[str, Any]:
        assert len(call["questions"]) == 2 + 5 + 18  # 25 <= 32
        answers = [
            _choice_ans(
                "ask_type",
                [
                    ("draft-and-route", 0.85),
                    ("route-verbatim", 0.10),
                    ("spawn-new-agent", 0.03),
                    ("steward-direct", 0.02),
                ],
            ),
            _choice_ans(
                "omnibox_outcome",
                [
                    ("route-existing", 0.90),
                    ("create-worktree", 0.04),
                    ("steward-answer", 0.04),
                    ("queue-task", 0.02),
                ],
            ),
            *_clean_safety_answers(),
        ]
        for i in range(18):
            answers.append(
                {"name": f"cand_{i}", "kind": "boolean", "probability": 0.94 if i == 11 else 0.03}
            )
        return {"model": "microsoft-decision-1-1", "answers": answers}

    asker = FakeAsker(handler)
    decision = await PromptRouter(asker, cfg).route("Update subsystem-11", snap)
    assert decision.action == "route-existing"
    assert decision.target_short_id == "a00b"
    assert decision.tier == "tier2-booleans"
    assert decision.waves == 1


@pytest.mark.asyncio
async def test_tier3_2wave_tournament_caps_finalists_and_pins_explicit_id(tmp_path: Path) -> None:
    snap = _make_snapshot(71)
    cfg = DecisionRouterConfig(shadow_log_path="", wave2_max_finalists=16)

    def handler(call: dict[str, Any]) -> dict[str, Any]:
        qnames = [q["name"] for q in call["questions"]]
        if any(n.startswith("bucket_") for n in qnames):
            # Wave 1
            b_ans = [
                {
                    "name": n,
                    "kind": "boolean",
                    "probability": 0.85
                    if n == "bucket_set-5"
                    else (0.20 if n == "bucket_set-2" else 0.01),
                }
                for n in qnames
                if n.startswith("bucket_")
            ]
            return {
                "model": "microsoft-decision-1-1",
                "answers": [
                    _choice_ans(
                        "ask_type",
                        [
                            ("route-verbatim", 0.82),
                            ("draft-and-route", 0.12),
                            ("spawn-new-agent", 0.03),
                            ("steward-direct", 0.03),
                        ],
                    ),
                    _choice_ans(
                        "omnibox_outcome",
                        [
                            ("route-existing", 0.90),
                            ("create-worktree", 0.04),
                            ("steward-answer", 0.04),
                            ("queue-task", 0.02),
                        ],
                    ),
                    *_clean_safety_answers(),
                    *b_ans,
                ],
            }
        # Wave 2: verify hard cap and explicit pin of a046 (70th agent)
        cands = call["context"]["value"]["candidates"]
        assert len(cands) <= 16
        assert len(call["questions"]) == len(cands)
        assert any(c["id"] == "a046" for c in cands)
        return {
            "model": "microsoft-decision-1-1",
            "answers": [
                {
                    "name": f"cand_{i}",
                    "kind": "boolean",
                    "probability": 0.95 if c["id"] == "a046" else 0.04,
                }
                for i, c in enumerate(cands)
            ],
        }

    asker = FakeAsker(handler)
    assert [
        a.short_id for a in find_explicit_mentions("Please ping a046 right now", snap.agents)
    ] == ["a046"]
    decision = await PromptRouter(asker, cfg).route("Please ping a046 right now", snap)
    assert decision.action == "route-existing"
    assert decision.target_short_id == "a046"
    assert decision.tier == "tier3-2wave-tournament"
    assert decision.waves == 2
    assert len(asker.calls) == 2


@pytest.mark.asyncio
async def test_tier3_short_circuits_after_wave1_on_steward_direct_or_safety() -> None:
    snap = _make_snapshot(60)
    cfg = DecisionRouterConfig(shadow_log_path="")

    def handler(call: dict[str, Any]) -> dict[str, Any]:
        qnames = [q["name"] for q in call["questions"]]
        b_ans = [
            {"name": n, "kind": "boolean", "probability": 0.90}
            for n in qnames
            if n.startswith("bucket_")
        ]
        return {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("route-verbatim", 0.85), ("steward-direct", 0.15)]),
                _choice_ans(
                    "omnibox_outcome", [("route-existing", 0.85), ("steward-answer", 0.15)]
                ),
                *_clean_safety_answers({"destructive_or_irreversible": 0.92}),
                *b_ans,
            ],
        }

    asker = FakeAsker(handler)
    decision = await PromptRouter(asker, cfg).route("Restart every daemon now", snap)
    assert decision.action == "steward-direct"
    assert decision.tier == "tier3-wave1-shortcircuit"
    assert decision.waves == 1
    assert len(asker.calls) == 1
    assert any("destructive_or_irreversible" in r for r in decision.gate_reasons)


@pytest.mark.asyncio
async def test_fail_closed_gates_stale_refusal_margin_duplicate_spawn_and_hierarchy() -> None:
    cfg = DecisionRouterConfig(shadow_log_path="", thresholds=DecisionThresholds())

    # 1. Stale snapshot fails closed without even calling model
    stale_asker = FakeAsker(lambda _: {})
    stale_dec = await PromptRouter(stale_asker, cfg).route("Hi", _make_snapshot(3, age_s=500.0))
    assert stale_dec.action == "steward-direct"
    assert stale_dec.degraded is True
    assert len(stale_asker.calls) == 0

    # 2. Refusal fails closed cleanly
    snap = _make_snapshot(4)
    refusal_asker = FakeAsker(
        lambda _: {
            "model": "gpt-6-luna-decisions",
            "answers": [
                {"name": "ask_type", "kind": "refused"},
                {"name": "omnibox_outcome", "kind": "refused"},
                _choice_ans("target_worktree", [("wt-0", 0.9), ("steward-self", 0.1)]),
                *_clean_safety_answers(),
            ],
        }
    )
    ref_dec = await PromptRouter(refusal_asker, cfg).route("Do something risky", snap)
    assert ref_dec.action == "steward-direct"
    assert "model_refused" in ref_dec.gate_reasons

    # 3. Narrow top-1/top-2 margin returns disambiguate-top2
    narrow_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("draft-and-route", 0.85), ("steward-direct", 0.15)]),
                _choice_ans(
                    "omnibox_outcome", [("route-existing", 0.90), ("steward-answer", 0.10)]
                ),
                _choice_ans(
                    "target_worktree", [("wt-0", 0.52), ("wt-1", 0.44), ("steward-self", 0.04)]
                ),
                *_clean_safety_answers(),
            ],
        }
    )
    narrow_dec = await PromptRouter(narrow_asker, cfg).route("Check the parser", snap)
    assert narrow_dec.action == "disambiguate-top2"

    # 4. Duplicate-spawn guard blocks silent spawn when existing candidate >= 0.25
    dup_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("spawn-new-agent", 0.88), ("draft-and-route", 0.12)]),
                _choice_ans(
                    "omnibox_outcome", [("create-worktree", 0.85), ("route-existing", 0.15)]
                ),
                _choice_ans(
                    "target_worktree",
                    [("wt-0", 0.55), ("new-worktree", 0.40), ("steward-self", 0.05)],
                ),
                *_clean_safety_answers(),
            ],
        }
    )
    dup_dec = await PromptRouter(dup_asker, cfg).route("New work on subsystem-0", snap)
    assert dup_dec.action == "disambiguate-top2"
    assert any("duplicate_spawn_guard" in r for r in dup_dec.gate_reasons)

    # 5. Hierarchical gate: steward-direct NEVER routes even with high target_worktree prob
    hier_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("steward-direct", 0.92), ("draft-and-route", 0.08)]),
                _choice_ans(
                    "omnibox_outcome", [("steward-answer", 0.90), ("route-existing", 0.10)]
                ),
                _choice_ans("target_worktree", [("wt-0", 0.95), ("steward-self", 0.05)]),
                *_clean_safety_answers(),
            ],
        }
    )
    hier_dec = await PromptRouter(hier_asker, cfg).route("Is a000 stuck?", snap)
    assert hier_dec.action == "steward-direct"
    assert hier_dec.target_worktree_id is None
    assert hier_dec.related_worktree_id == "wt-item-00-a000"


@pytest.mark.asyncio
async def test_persistent_decision_client_rpc_retry_fallback_and_stderr_drain(
    tmp_path: Path,
) -> None:
    fake_server = tmp_path / "fake_rpc.py"
    fake_server.write_text(
        """
import json, sys
calls = 0
sys.stderr.write("noisy startup log\\n" * 40)
sys.stderr.flush()
while True:
    hdrs = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        s = line.decode("ascii").strip()
        if not s:
            break
        k, v = s.split(":", 1)
        hdrs[k.lower()] = v.strip()
    n = int(hdrs["content-length"])
    req = json.loads(sys.stdin.buffer.read(n).decode("utf-8"))
    rid = req["id"]
    method = req["method"]
    if method == "models.list":
        res = {"decisionModels": [{"id": "m1"}, {"id": "m2"}]}
        resp = {"jsonrpc": "2.0", "id": rid, "result": res}
    else:
        calls += 1
        model = req["params"]["model"]
        if model == "m1" and calls == 1:
            data = {"kind": "rateLimited", "retryAfterMs": 50}
            err = {"code": -32603, "message": "rl", "data": data}
            resp = {"jsonrpc": "2.0", "id": rid, "error": err}
        elif model == "m1":
            err = {"code": -32603, "message": "down", "data": {"kind": "unavailable"}}
            resp = {"jsonrpc": "2.0", "id": rid, "error": err}
        else:
            ans = [{"name": "q1", "kind": "boolean", "probability": 0.9}]
            resp = {"jsonrpc": "2.0", "id": rid, "result": {"model": model, "answers": ans}}
    body = json.dumps(resp).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()
""",
        encoding="utf-8",
    )
    cfg = DecisionRouterConfig(
        primary_model="m1",
        fallback_model="m2",
        copilot_command=[sys.executable, str(fake_server)],
        max_retries=1,
        rpc_timeout_s=5.0,
    )
    client = PersistentDecisionClient(cfg)
    try:
        models = await client.list_decision_models()
        assert [m["id"] for m in models] == ["m1", "m2"]
        res = await client.ask(
            context={"kind": "text", "text": "hello"},
            questions=[{"name": "q1", "kind": "boolean", "instructions": "yes?"}],
        )
        assert res["model"] == "m2"
        assert res["answers"][0]["probability"] == 0.9
    finally:
        await client.close()
    assert not client.running


def test_decisions_routes_fastapi_endpoints_and_degraded_fallback() -> None:
    app = FastAPI()
    app.include_router(decisions_route.router)
    app.state.config = SimpleNamespace(
        decision_router=DecisionRouterConfig(enabled=False, shadow_log_path="")
    )
    app.state.worktree_discovery_cache = SimpleNamespace(
        _cache={
            "repo": [{"id": "wt-demo-1234", "repo": "repo", "machine": "host", "title": "Demo"}]
        },
        _refresh=SimpleNamespace(last_completed_at=time.time()),
    )

    tc = TestClient(app)
    snap_resp = tc.get("/api/v1/fleet-snapshot")
    assert snap_resp.status_code == 200
    assert snap_resp.json()["agent_count"] == 1

    # When disabled, /route degrades fail-closed to steward-direct instead of 500
    route_resp = tc.post("/api/v1/decisions/route", json={"prompt": "Fix demo", "mode": "shadow"})
    assert route_resp.status_code == 200
    body = route_resp.json()
    assert body["action"] == "steward-direct"
    assert body["degraded"] is True
    assert "decision_engine_notEnabled" in body["gate_reasons"]

    # Raw /ask surfaces 503 with structured kind
    ask_resp = tc.post(
        "/api/v1/decisions/ask",
        json={
            "context": {"kind": "text", "text": "x"},
            "questions": [{"name": "q", "kind": "boolean", "instructions": "y?"}],
        },
    )
    assert ask_resp.status_code == 503
    assert ask_resp.json()["detail"]["kind"] == "notEnabled"


def test_chunked_agent_message_assembly_and_malformed_active_holds(tmp_path: Path) -> None:
    ev_log = EventLog()
    ev_log.append("user_message", {"content": "Check build status"})
    ev_log.append("agent_message", {"text": "Build passed. "})
    ev_log.append("agent_message", {"text": "Want me to open the PR?"})
    u, a, age = extract_turn_excerpts_from_log(ev_log)
    assert u == "Check build status"
    assert a == "Build passed. Want me to open the PR?"
    assert age is not None

    for bad_holds in (None, "not-a-list", 42, {"k": "v"}):
        f = tmp_path / "bad.json"
        f.write_text(json.dumps({"active_holds": bad_holds}), encoding="utf-8")
        assert load_enrichment_file(f).active_holds == []


@pytest.mark.asyncio
async def test_production_refresh_owner_and_managed_session_and_truncation_safety() -> None:
    # Uninitialized WorktreeRefreshOwner must fail closed (never report age=0 fresh)
    app = FastAPI()
    refresh = WorktreeRefreshOwner()
    app.state.worktree_discovery_cache = SimpleNamespace(_cache={}, _refresh=refresh)

    ev_log = EventLog()
    ev_log.append("user_message", {"content": "Run checks"})
    ev_log.append("agent_message", {"text": "All green. Merge?"})
    managed = SimpleNamespace(
        session_id="s1",
        target=SimpleNamespace(worktree_id="wt-managed-9999", host="host-b"),
        status=SimpleNamespace(value="running"),
        event_log=ev_log,
    )
    app.state.session_manager = SimpleNamespace(list_sessions=lambda: [managed])

    snap = FleetSnapshotProvider().build_from_app(app, max_age_s=60.0)
    assert snap.inventory_freshness == "unavailable"
    assert snap.inventory_complete is False
    assert snap.agents[0].worktree_id == "wt-managed-9999"
    assert snap.agents[0].machine == "host-b"
    assert snap.agents[0].last_assistant_message == "All green. Merge?"

    cfg = DecisionRouterConfig(shadow_log_path="", wave1_max_worktrees=5)
    asker = FakeAsker(lambda _: {})
    dec = await PromptRouter(asker, cfg).route("Run checks", snap)
    assert dec.action == "steward-direct"
    assert dec.degraded is True
    assert len(asker.calls) == 0

    # Truncated fleet blocks silent auto-spawn when fleet > wave1_max_worktrees
    big_snap = _make_snapshot(8)
    spawn_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("spawn-new-agent", 0.90), ("steward-direct", 0.10)]),
                _choice_ans(
                    "omnibox_outcome", [("create-worktree", 0.90), ("steward-answer", 0.10)]
                ),
                _choice_ans("target_worktree", [("new-worktree", 0.95), ("steward-self", 0.05)]),
                *_clean_safety_answers(),
            ],
        }
    )
    trunc_dec = await PromptRouter(spawn_asker, cfg).route("Build brand new module", big_snap)
    assert trunc_dec.action == "steward-direct"
    assert any(r.startswith("fleet_truncated:") for r in trunc_dec.gate_reasons)


@pytest.mark.asyncio
async def test_partial_frame_timeout_resets_transport_and_honors_long_retry_after(
    tmp_path: Path,
) -> None:
    fake = tmp_path / "flaky_rpc.py"
    fake.write_text(
        """
import json, sys, time
mode = sys.argv[1]
hdrs = {}
while True:
    line = sys.stdin.buffer.readline()
    if not line:
        sys.exit(0)
    s = line.decode("ascii").strip()
    if not s:
        break
    k, v = s.split(":", 1)
    hdrs[k.lower()] = v.strip()
req = json.loads(sys.stdin.buffer.read(int(hdrs["content-length"])).decode("utf-8"))
rid = req["id"]
if mode == "partial":
    # Send header claiming 500 bytes, then stall so client times out mid-frame.
    sys.stdout.buffer.write(b"Content-Length: 500\\r\\n\\r\\n{")
    sys.stdout.buffer.flush()
    time.sleep(10)
else:
    err = {"code": -32603, "message": "rl", "data": {"kind": "rateLimited", "retryAfterMs": 15000}}
    body = json.dumps({"jsonrpc": "2.0", "id": rid, "error": err}).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()
""",
        encoding="utf-8",
    )
    # 1. Partial frame timeout must reset child process cleanly
    c1 = PersistentDecisionClient(
        DecisionRouterConfig(
            copilot_command=[sys.executable, str(fake), "partial"],
            rpc_timeout_s=0.3,
            max_retries=0,
        )
    )
    with pytest.raises(DecisionRpcError) as exc_info:
        await c1.call_rpc("models.list", {}, timeout_s=0.3)
    assert exc_info.value.kind == "timeout"
    assert not c1.running
    await c1.close()

    # 2. retryAfterMs > 5s must raise immediately instead of retrying early
    c2 = PersistentDecisionClient(
        DecisionRouterConfig(
            copilot_command=[sys.executable, str(fake), "long_rl"],
            rpc_timeout_s=3.0,
            max_retries=2,
        )
    )
    t0 = time.monotonic()
    with pytest.raises(DecisionRpcError) as rl_exc:
        await c2.call_rpc("decisions.ask", {})
    elapsed = time.monotonic() - t0
    assert rl_exc.value.kind == "rateLimited"
    assert rl_exc.value.retry_after_ms == 15000
    assert elapsed < 3.0
    await c2.close()


@pytest.mark.asyncio
async def test_close_decision_runtime_closes_serving_target(tmp_path: Path) -> None:
    closed: list[str] = []

    class FakeClient:
        async def close(self) -> None:
            closed.append("client")

    outer = FastAPI()
    inner = FastAPI()
    inner.state.decision_client = FakeClient()
    inner.state.decision_shadow_writer = ShadowLogWriter(tmp_path / "s.jsonl", max_bytes=4096)
    outer._serving_target = inner  # type: ignore[attr-defined]
    await decisions_route.close_decision_runtime(outer)
    assert closed == ["client"]


def test_nested_subagent_events_excluded_and_precedence_and_conservative_completeness() -> None:
    # 1. Nested subagent messages must not contaminate root conversation excerpts
    ev = EventLog()
    ev.append("user_message", {"content": "Root prompt"})
    ev.append("agent_message", {"text": "Root answer?"})
    ev.append("agent_message", {"text": "Nested subagent noise", "agent_id": "sub-1"})
    ev.append("user_message", {"content": "Nested prompt", "parent_tool_call_id": "tc-1"})
    u, a, _ = extract_turn_excerpts_from_log(ev)
    assert u == "Root prompt"
    assert a == "Root answer?"

    # 2. Unobserved app with no cache/hub must report unavailable & incomplete
    empty_app = FastAPI()
    empty_snap = FleetSnapshotProvider().build_from_app(empty_app)
    assert empty_snap.inventory_freshness == "unavailable"
    assert empty_snap.inventory_complete is False

    # 3. Stale federated spoke is NEVER masked by a fresh local cache; warm_if_stale is called
    warmed: list[bool] = []
    app = FastAPI()
    app.state.federation_store = SimpleNamespace(
        list_spokes=lambda: [{"spoke_id": "spoke-b", "status": "disconnected"}],
        list_worktrees=lambda: [],
    )
    app.state.worktree_discovery_cache = SimpleNamespace(
        _cache={},
        _refresh=SimpleNamespace(last_completed_at=time.time()),
        warm_if_stale=lambda: warmed.append(True),
    )

    # Newest managed session wins over older session for same worktree
    now = time.time()
    newer_log = EventLog()
    newer_log.append("agent_message", {"text": "Newer question?"})
    older_log = EventLog()
    older_log.append("agent_message", {"text": "Stale question?"})
    older_log._events[-1].timestamp = now - 3600.0
    app.state.session_manager = SimpleNamespace(
        list_sessions=lambda: [
            SimpleNamespace(
                session_id="s-new",
                target=SimpleNamespace(worktree_id="wt-same-1111", host="h1"),
                status=SimpleNamespace(value="idle"),
                event_log=newer_log,
            ),
            SimpleNamespace(
                session_id="s-old",
                target=SimpleNamespace(worktree_id="wt-same-1111", host="h1"),
                status=SimpleNamespace(value="idle"),
                event_log=older_log,
            ),
        ]
    )

    # Newest live registration by (registered_at, updated_at) wins over predecessor
    pred_log = EventLog()
    pred_log.append("agent_message", {"text": "Predecessor message"})
    succ_log = EventLog()
    succ_log.append("agent_message", {"text": "Successor message"})
    app.state.live_event_store = {"sid-pred": pred_log, "sid-succ": succ_log}
    app.state.db = SimpleNamespace(
        list_fresh_live_sessions=lambda now=0: [
            {
                "session_id": "sid-succ",
                "worktree_id": "wt-live-2222",
                "registered_at": 200.0,
                "updated_at": 210.0,
                "turn_state": "running",
            },
            {
                "session_id": "sid-pred",
                "worktree_id": "wt-live-2222",
                "registered_at": 100.0,
                "updated_at": 250.0,
                "turn_state": "idle",
            },
        ]
    )

    snap = FleetSnapshotProvider().build_from_app(app, now=now)
    assert warmed == [True]
    assert snap.inventory_complete is False
    assert snap.inventory_freshness == "stale"
    by_id = {ag.worktree_id: ag for ag in snap.agents}
    assert by_id["wt-same-1111"].last_assistant_message == "Newer question?"
    assert by_id["wt-live-2222"].last_assistant_message == "Successor message"
    assert by_id["wt-live-2222"].state == "running"


@pytest.mark.asyncio
async def test_wave2_finalist_truncation_blocks_auto_spawn_and_rpc_deadline_expires(
    tmp_path: Path,
) -> None:
    # 1. Wave 2 finalist-cap truncation blocks auto-spawn when buckets exceed cap
    snap = _make_snapshot(50)
    cfg = DecisionRouterConfig(shadow_log_path="", wave2_max_finalists=6)

    def handler(call: dict[str, Any]) -> dict[str, Any]:
        qnames = [q["name"] for q in call["questions"]]
        if any(n.startswith("bucket_") for n in qnames):
            b_ans = [
                {"name": n, "kind": "boolean", "probability": 0.6}
                for n in qnames
                if n.startswith("bucket_")
            ]
            return {
                "model": "microsoft-decision-1-1",
                "answers": [
                    _choice_ans("ask_type", [("spawn-new-agent", 0.90), ("steward-direct", 0.10)]),
                    _choice_ans(
                        "omnibox_outcome", [("create-worktree", 0.90), ("steward-answer", 0.10)]
                    ),
                    *_clean_safety_answers(),
                    *b_ans,
                ],
            }
        return {
            "model": "microsoft-decision-1-1",
            "answers": [{"name": n, "kind": "boolean", "probability": 0.02} for n in qnames],
        }

    dec = await PromptRouter(FakeAsker(handler), cfg).route("Something new", snap)
    assert dec.action == "steward-direct"
    assert any(r.startswith("wave2_finalists_truncated:") for r in dec.gate_reasons)

    # 2. Endless notifications + >64 KiB stderr line must still expire at deadline
    noisy = tmp_path / "noisy_rpc.py"
    noisy.write_text(
        """
import json, sys, time
sys.stderr.write(("X" * 80000) + "\\n")
sys.stderr.flush()
while True:
    body = json.dumps({"jsonrpc": "2.0", "method": "notify", "params": {}}).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()
    time.sleep(0.02)
""",
        encoding="utf-8",
    )
    client = PersistentDecisionClient(
        DecisionRouterConfig(
            copilot_command=[sys.executable, str(noisy)],
            rpc_timeout_s=0.35,
            max_retries=0,
        )
    )
    t0 = time.monotonic()
    with pytest.raises(DecisionRpcError) as exc_info:
        await client.call_rpc("models.list", {}, timeout_s=0.35)
    assert exc_info.value.kind == "timeout"
    assert (time.monotonic() - t0) < 2.0
    assert not client.running
    await client.close()


@pytest.mark.asyncio
async def test_hub_snapshot_readiness_tied_omnibox_and_windows_tree_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import decision_client as dc_mod
    from agent_bridge.federation_store import FederationHubStore
    from agent_bridge.federation_wire import (
        COLLECTION_SNAPSHOTS,
        HelloFrame,
        SnapshotCompleteness,
        SnapshotFrame,
    )

    # 1. FederationHubStore: hello-before-snapshot & new-epoch reset must stay incomplete
    store = FederationHubStore()
    now = time.time()
    store.register_spoke(HelloFrame(spoke_id="spoke-1", epoch="e1"), now=now)
    hub_app = FastAPI()
    hub_app.state.federation_store = store

    snap_before = FleetSnapshotProvider().build_from_app(hub_app, now=now)
    assert snap_before.inventory_complete is False
    assert snap_before.inventory_freshness == "unknown"

    store.apply_snapshot(
        SnapshotFrame(
            spoke_id="spoke-1",
            epoch="e1",
            worktrees=[{"id": "wt-rem-1234", "repo": "r", "title": "Remote"}],
        ),
        now=now,
    )
    snap_ready = FleetSnapshotProvider().build_from_app(hub_app, now=now + 1.0)
    assert snap_ready.inventory_complete is True
    assert snap_ready.inventory_freshness == "fresh"

    store.register_spoke(HelloFrame(
        spoke_id="spoke-1", epoch="e2", capabilities={COLLECTION_SNAPSHOTS: 1},
    ), now=now + 2.0)
    snap_new_epoch = FleetSnapshotProvider().build_from_app(hub_app, now=now + 2.0)
    assert snap_new_epoch.inventory_complete is False
    assert snap_new_epoch.inventory_freshness == "unknown"

    partial = SnapshotCompleteness(
        agents="complete", worktrees="incomplete", sessions="complete", live_sessions="complete",
    )
    assert store.apply_snapshot(
        SnapshotFrame(spoke_id="spoke-1", epoch="e2", completeness=partial), now=now + 3.0,
    )
    snap_partial = FleetSnapshotProvider().build_from_app(hub_app, now=now + 3.0)
    assert not snap_partial.inventory_complete
    assert snap_partial.inventory_freshness != "fresh"

    assert store.apply_snapshot(SnapshotFrame(
        spoke_id="spoke-1", epoch="e2",
        worktrees=[{"id": "wt-rem-1234", "repo": "r", "title": "Remote"}],
        completeness=partial.model_copy(update={"worktrees": "complete"}),
    ), now=now + 4.0)
    assert FleetSnapshotProvider().build_from_app(hub_app, now=now + 4.0).inventory_complete
    assert store.apply_snapshot(
        SnapshotFrame(spoke_id="spoke-1", epoch="e2", completeness=partial), now=now + 5.0,
    )
    retained = FleetSnapshotProvider().build_from_app(hub_app, now=now + 5.0)
    assert store.list_worktrees()[0]["id"] == "wt-rem-1234"
    assert not retained.inventory_complete and retained.inventory_freshness == "stale"

    # 2. Tied omnibox_outcome fails closed instead of choosing spawn vs queue arbitrarily
    cfg = DecisionRouterConfig(shadow_log_path="")
    tied_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("spawn-new-agent", 0.90), ("steward-direct", 0.10)]),
                _choice_ans(
                    "omnibox_outcome",
                    [("create-worktree", 0.50), ("queue-task", 0.50)],
                    tied=True,
                ),
                _choice_ans("target_worktree", [("new-worktree", 0.95), ("steward-self", 0.05)]),
                *_clean_safety_answers(),
            ],
        }
    )
    tied_dec = await PromptRouter(tied_asker, cfg).route("Build a new analyzer", _make_snapshot(3))
    assert tied_dec.action == "steward-direct"
    assert any(r.startswith("inconsistent_disposition:") for r in tied_dec.gate_reasons)

    # 3. Windows teardown invokes terminate_windows_tree on batch-wrapped children
    tree_killed: list[int] = []

    class FakeProc:
        pid = 4242
        returncode: int | None = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    async def fake_term_tree(proc: Any) -> None:
        tree_killed.append(int(proc.pid))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(dc_mod, "terminate_windows_tree", fake_term_tree)
    client = PersistentDecisionClient(cfg)
    client._proc = FakeProc()  # type: ignore[assignment]
    await client.close()
    assert tree_killed == [4242]


@pytest.mark.asyncio
async def test_posix_cleanup_kills_sigterm_ignoring_descendant_and_candidate_lifespan_closes(
    tmp_path: Path,
) -> None:
    import os

    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.db import Database
    from agent_bridge.effective_runtime import RuntimeOrigins, ServingRuntimeCapture
    from agent_bridge.models import ServiceConfig
    from agent_bridge.restored_app import create_restored_app
    from agent_bridge.runtime_restore import restore_runtime
    from agent_bridge.session_manager import session_manager_from_config

    # 1. Real POSIX surviving-descendant regression test (skipped on win32)
    if sys.platform != "win32":
        pid_file = tmp_path / "grandchild.pid"
        leader = tmp_path / "leader_with_grandchild.py"
        leader.write_text(
            f"""
import json, subprocess, sys, time
from pathlib import Path
pid_file = Path({str(pid_file)!r})
grandchild_code = (
    "import os, signal, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open(" + repr(str(pid_file)) + ", 'w', encoding='utf-8').write(str(os.getpid())); "
    "time.sleep(60)"
)
subprocess.Popen([sys.executable, "-c", grandchild_code])
deadline = time.monotonic() + 5.0
while not pid_file.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
hdrs = {{}}
while True:
    line = sys.stdin.buffer.readline()
    if not line:
        sys.exit(0)
    s = line.decode("ascii").strip()
    if not s:
        break
    k, v = s.split(":", 1)
    hdrs[k.lower()] = v.strip()
req = json.loads(sys.stdin.buffer.read(int(hdrs["content-length"])).decode("utf-8"))
resp = {{"jsonrpc": "2.0", "id": req["id"], "result": {{"decisionModels": []}}}}
body = json.dumps(resp).encode("utf-8")
sys.stdout.buffer.write(f"Content-Length: {{len(body)}}\\r\\n\\r\\n".encode("ascii") + body)
sys.stdout.buffer.flush()
while True:
    if not sys.stdin.buffer.readline():
        sys.exit(0)
""",
            encoding="utf-8",
        )
        client = PersistentDecisionClient(
            DecisionRouterConfig(
                copilot_command=[sys.executable, str(leader)],
                rpc_timeout_s=5.0,
            )
        )
        await client.list_decision_models()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        await client.close()
        assert not client.running
        state, _ = PersistentDecisionClient._read_linux_proc_stat(grandchild_pid)
        if state is None:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                pass
            else:
                import psutil

                assert psutil.Process(grandchild_pid).status() in ("zombie", "dead")
        else:
            assert state in ("Z", "X", "x")

    # 2. Restored candidate_lifespan closes resident decision client & shadow writer on shutdown
    db_path = tmp_path / "candidate.db"
    cfg = ServiceConfig(db_path=str(db_path), enable_credential_relay=False)
    db = Database(str(db_path))
    hosts_dir = tmp_path / "hosts"
    hosts_dir.mkdir()
    resolver = AgentResolver({}, {})
    manager = session_manager_from_config(
        db,
        cfg,
        session_host_state_dir=str(hosts_dir),
        read_only_rehydrate=True,
        private_legacy_runtime=True,
    )
    manager.set_resolver(resolver)
    original_app = FastAPI()
    original_app.state.config = cfg
    original_app.state.db = db
    original_app.state.session_manager = manager
    original_app.state.resolver = resolver
    original_app.state.auth_token = "fixture" + "-tok"
    original_app.state.ready = True
    original_app.state.topology_ready = True
    original_app.state.credential_relay = None
    origins = RuntimeOrigins(
        tmp_path / "config", tmp_path / "install", Path(__file__).absolute(), False, 0, ()
    )
    runtime = restore_runtime(
        ServingRuntimeCapture(original_app, origins, include_resolver=True, include_relay=True)
        .capture()
        .private_payload()
    )
    db.close()

    closed_events: list[str] = []

    class TrackedClient:
        async def close(self) -> None:
            closed_events.append("decision_client_closed")

    cand_app = create_restored_app(runtime)
    async with cand_app.router.lifespan_context(cand_app):
        cand_app.state.decision_client = TrackedClient()
        cand_app.state.decision_shadow_writer = ShadowLogWriter(
            tmp_path / "cand-shadow.jsonl", max_bytes=4096
        )
    assert closed_events == ["decision_client_closed"]


@pytest.mark.asyncio
async def test_reused_pgid_refused_cross_project_collision_and_third_passing_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import decision_client as dc_mod

    # 1. Reused PGID refusal: leader already exited (returncode=0), and an
    # unrelated process now holds pid==pgid with a newer start time.
    signaled: list[tuple[int, int]] = []

    class ExitedProc:
        pid = 99991
        returncode = 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        dc_mod.PersistentDecisionClient,
        "_read_proc_start_time",
        staticmethod(lambda pid: 2000.0 if pid == 99991 else None),
    )
    def _record_sig(cls: Any, pid: int, _st: float, sig: int) -> bool:
        signaled.append((pid, sig))
        return True

    monkeypatch.setattr(
        dc_mod.PersistentDecisionClient,
        "_signal_verified_member",
        classmethod(_record_sig),
    )
    c = PersistentDecisionClient(DecisionRouterConfig())
    c._proc = ExitedProc()  # type: ignore[assignment]
    c._proc_pgid = 99991
    c._proc_start_time = 1000.0
    await c.close()
    assert signaled == []

    # 1b. Reused PID while proc.returncode still appears None must NOT receive SIGTERM
    class UnsetReusedProc:
        pid = 99991
        returncode: int | None = None

        def terminate(self) -> None:
            raise AssertionError("unverified proc.terminate() must not be called on POSIX")

        def kill(self) -> None:
            raise AssertionError("unverified proc.kill() must not be called on POSIX")

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    c_unset = PersistentDecisionClient(DecisionRouterConfig())
    c_unset._proc = UnsetReusedProc()  # type: ignore[assignment]
    c_unset._proc_pgid = 99991
    c_unset._proc_start_time = 1000.0
    await c_unset.close()
    assert signaled == []

    # 2. Cross-project worktree ID collision fails closed instead of merging
    app = FastAPI()
    app.state.worktree_discovery_cache = SimpleNamespace(
        _cache={
            "repo-a": [{"id": "shared-wt-1111", "repo": "repo-a", "machine": "h1", "title": "A"}],
            "repo-b": [{"id": "shared-wt-1111", "repo": "repo-b", "machine": "h2", "title": "B"}],
        },
        _refresh=SimpleNamespace(last_completed_at=time.time()),
    )
    coll_snap = FleetSnapshotProvider().build_from_app(app)
    assert coll_snap.inventory_complete is False
    assert coll_snap.inventory_freshness == "stale"
    assert coll_snap.agents[0].title == "A"

    # 3. More than two passing Wave-1 buckets blocks automatic spawn-new
    snap = _make_snapshot(50)
    cfg = DecisionRouterConfig(shadow_log_path="", wave2_max_finalists=24)

    def handler(call: dict[str, Any]) -> dict[str, Any]:
        qnames = [q["name"] for q in call["questions"]]
        if any(n.startswith("bucket_") for n in qnames):
            b_ans = [
                {
                    "name": n,
                    "kind": "boolean",
                    "probability": 0.9
                    if n == "bucket_set-1"
                    else (0.8 if n == "bucket_set-2" else (0.7 if n == "bucket_set-3" else 0.01)),
                }
                for n in qnames
                if n.startswith("bucket_")
            ]
            return {
                "model": "microsoft-decision-1-1",
                "answers": [
                    _choice_ans("ask_type", [("spawn-new-agent", 0.90), ("steward-direct", 0.10)]),
                    _choice_ans(
                        "omnibox_outcome", [("create-worktree", 0.90), ("steward-answer", 0.10)]
                    ),
                    *_clean_safety_answers(),
                    *b_ans,
                ],
            }
        return {
            "model": "microsoft-decision-1-1",
            "answers": [{"name": n, "kind": "boolean", "probability": 0.02} for n in qnames],
        }

    dec = await PromptRouter(FakeAsker(handler), cfg).route("Something overlapping", snap)
    assert dec.action == "steward-direct"
    assert any(r.startswith("wave1_buckets_truncated:") for r in dec.gate_reasons)


@pytest.mark.asyncio
async def test_session_owner_collisions_contradictory_spawn_zombie_filter_and_full_shadow_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from agent_bridge import decision_client as dc_mod

    # 1a. Managed-session owner mismatch against cached worktree fails closed
    app = FastAPI()
    app.state.worktree_discovery_cache = SimpleNamespace(
        _cache={
            "repo-a": [{"id": "wt-own-1111", "repo": "repo-a", "machine": "h1", "title": "A"}]
        },
        _refresh=SimpleNamespace(last_completed_at=time.time()),
    )
    wrong_log = EventLog()
    wrong_log.append("agent_message", {"text": "Wrong repo excerpt"})
    app.state.session_manager = SimpleNamespace(
        list_sessions=lambda: [
            SimpleNamespace(
                session_id="s-wrong",
                target=SimpleNamespace(
                    worktree_id="wt-own-1111", project="repo-b", host="h2"
                ),
                status=SimpleNamespace(value="running"),
                event_log=wrong_log,
            )
        ]
    )
    snap_mgr_coll = FleetSnapshotProvider().build_from_app(app)
    assert snap_mgr_coll.inventory_complete is False
    assert snap_mgr_coll.inventory_freshness == "stale"
    assert snap_mgr_coll.agents[0].last_assistant_message == ""

    # 1b. Conflicting live registrations across repos/machines for same worktree_id fail closed
    app2 = FastAPI()
    app2.state.worktree_discovery_cache = SimpleNamespace(
        _cache={}, _refresh=SimpleNamespace(last_completed_at=time.time())
    )
    log_a = EventLog()
    log_a.append("agent_message", {"text": "Repo A"})
    log_b = EventLog()
    log_b.append("agent_message", {"text": "Repo B"})
    app2.state.live_event_store = {"la": log_a, "lb": log_b}
    app2.state.db = SimpleNamespace(
        list_fresh_live_sessions=lambda now=0: [
            {
                "session_id": "la",
                "worktree_id": "wt-dup-2222",
                "repo": "repo-a",
                "machine": "h1",
                "registered_at": 100.0,
                "updated_at": 100.0,
                "turn_state": "running",
            },
            {
                "session_id": "lb",
                "worktree_id": "wt-dup-2222",
                "repo": "repo-b",
                "machine": "h2",
                "registered_at": 200.0,
                "updated_at": 200.0,
                "turn_state": "running",
            },
        ]
    )
    snap_live_coll = FleetSnapshotProvider().build_from_app(app2)
    assert snap_live_coll.inventory_complete is False
    assert snap_live_coll.inventory_freshness == "stale"
    assert snap_live_coll.agents == []

    # 2. Contradictory target_worktree="steward-self" with ask_type="spawn-new-agent" fails closed
    cfg = DecisionRouterConfig(shadow_log_path="")
    contra_asker = FakeAsker(
        lambda _: {
            "model": "microsoft-decision-1-1",
            "answers": [
                _choice_ans("ask_type", [("spawn-new-agent", 0.90), ("steward-direct", 0.10)]),
                _choice_ans(
                    "omnibox_outcome", [("create-worktree", 0.90), ("steward-answer", 0.10)]
                ),
                _choice_ans("target_worktree", [("steward-self", 0.85), ("new-worktree", 0.15)]),
                *_clean_safety_answers(),
            ],
        }
    )
    contra_dec = await PromptRouter(contra_asker, cfg).route(
        "Something contradictory", _make_snapshot(3)
    )
    assert contra_dec.action == "steward-direct"
    assert "contradictory_target:steward-self" in contra_dec.gate_reasons

    # 3. _find_owned_pgrp_members excludes zombie (Z) and dead (X) states
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getpgrp", lambda: 1000)
    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/proc")
    monkeypatch.setattr(os, "listdir", lambda p: ["5001", "5002", "5003"])
    monkeypatch.setattr(os, "getpgid", lambda pid: 5000 if pid in (5001, 5002, 5003) else 1000)
    monkeypatch.setattr(
        dc_mod.PersistentDecisionClient,
        "_read_proc_start_time",
        classmethod(lambda cls, pid: 100.0 if pid == 5000 else None),
    )
    fake_stats = {5001: ("Z", 101.0), 5002: ("X", 102.0), 5003: ("S", 103.0)}
    monkeypatch.setattr(
        dc_mod.PersistentDecisionClient,
        "_read_linux_proc_stat",
        staticmethod(lambda pid: fake_stats.get(pid, (None, None))),
    )
    members = dc_mod.PersistentDecisionClient._find_owned_pgrp_members(5000, 100.0)
    assert members == [(5003, 103.0)]

    # 4. ShadowLogWriter.close() terminates cleanly even when queue is full at close time
    log_path = tmp_path / "full-shadow.jsonl"
    writer = ShadowLogWriter(log_path, max_bytes=1024 * 1024, max_queue=2)
    for idx in range(20):
        writer.submit(json.dumps({"i": idx}) + "\n")
    writer.close(timeout_s=2.0)
    assert not writer._thread.is_alive()
    assert log_path.exists()


@pytest.mark.asyncio
async def test_source_alias_project_resolution_in_flight_expiry_and_candidate_serving_shutdown(
    tmp_path: Path,
) -> None:
    import asyncio

    import httpx

    from agent_bridge.agent_registry_cache import AgentRosterCache
    from agent_bridge.agent_registry_common import AgentConfig
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.db import Database
    from agent_bridge.effective_runtime import RuntimeOrigins, ServingRuntimeCapture
    from agent_bridge.models import ServiceConfig
    from agent_bridge.restored_app import create_restored_app
    from agent_bridge.routes.worktree_entry import WorktreeEntry
    from agent_bridge.runtime_restore import restore_runtime
    from agent_bridge.serving_runtime import CandidateServing
    from agent_bridge.session_manager import session_manager_from_config

    # 1. Discovery-source alias != configured project must not falsely collide with managed session
    alias_cfg = AgentConfig(
        name="alias-source",
        project="actual-project",
        worktree_discovery=True,
    )
    resolver = AgentResolver({"alias-source": alias_cfg}, {})
    app = FastAPI()
    app.state.resolver = resolver
    app.state.worktree_discovery_cache = SimpleNamespace(
        _resolver=resolver,
        _cache={
            "alias-source": [
                WorktreeEntry(
                    id="wt-alias-1234",
                    agent_name="alias-source",
                    machine="h1",
                    path=str(tmp_path),
                    branch="main",
                    status="active",
                    title="Alias WT",
                )
            ]
        },
        _refresh=SimpleNamespace(last_completed_at=time.time()),
    )
    ev_log = EventLog()
    ev_log.append("agent_message", {"text": "Ready for merge?"})
    app.state.session_manager = SimpleNamespace(
        list_sessions=lambda: [
            SimpleNamespace(
                session_id="s-alias",
                target=SimpleNamespace(
                    worktree_id="wt-alias-1234",
                    project="actual-project",
                    host="h1",
                ),
                status=SimpleNamespace(value="running"),
                event_log=ev_log,
            )
        ]
    )
    alias_snap = FleetSnapshotProvider().build_from_app(app)
    assert alias_snap.inventory_complete is True
    assert alias_snap.inventory_freshness == "fresh"
    assert len(alias_snap.agents) == 1
    assert alias_snap.agents[0].repo == "actual-project"
    assert alias_snap.agents[0].last_assistant_message == "Ready for merge?"

    # 2. Delayed model/queue call pushing snapshot age past snapshot_max_age_s demotes fail-closed
    near_stale = _make_snapshot(3, age_s=119.9)
    cfg = DecisionRouterConfig(snapshot_max_age_s=120.0, shadow_log_path="")

    class DelayedAsker:
        async def ask(
            self,
            *,
            context: dict[str, Any],
            questions: list[dict[str, Any]],
            model: str | None = None,
            timeout_ms: int | None = None,
        ) -> dict[str, Any]:
            await asyncio.sleep(0.25)
            return {
                "model": "microsoft-decision-1-1",
                "answers": [
                    _choice_ans("ask_type", [("route-verbatim", 0.92), ("steward-direct", 0.08)]),
                    _choice_ans(
                        "omnibox_outcome", [("route-existing", 0.92), ("steward-answer", 0.08)]
                    ),
                    _choice_ans("target_worktree", [("wt-0", 0.95), ("wt-1", 0.05)]),
                    *_clean_safety_answers(),
                ],
            }

    expired_dec = await PromptRouter(DelayedAsker(), cfg).route("Continue task", near_stale)
    assert expired_dec.action == "steward-direct"
    assert expired_dec.degraded is True
    assert expired_dec.target_worktree_id is None
    assert expired_dec.related_worktree_id == near_stale.agents[0].worktree_id
    assert any(r.startswith("snapshot_expired_in_flight:") for r in expired_dec.gate_reasons)

    # 3. Activated CandidateServing + real decision request closes resident child on shutdown
    fake_rpc = tmp_path / "cand_fake_rpc.py"
    fake_rpc.write_text(
        """
import json, sys
while True:
    hdrs = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        s = line.decode("ascii").strip()
        if not s:
            break
        k, v = s.split(":", 1)
        hdrs[k.lower()] = v.strip()
    req = json.loads(sys.stdin.buffer.read(int(hdrs["content-length"])).decode("utf-8"))
    resp = {
        "jsonrpc": "2.0",
        "id": req["id"],
        "result": {
            "model": "microsoft-decision-1-1",
            "answers": [{"name": "q1", "kind": "boolean", "probability": 0.9}],
        },
    }
    body = json.dumps(resp).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()
""",
        encoding="utf-8",
    )
    db_path = tmp_path / "cand-serving.db"
    svc_cfg = ServiceConfig(
        db_path=str(db_path),
        enable_credential_relay=False,
        decision_router=DecisionRouterConfig(
            enabled=True,
            copilot_command=[sys.executable, str(fake_rpc)],
            shadow_log_path="",
        ),
    )
    db = Database(str(db_path))
    hosts_dir = tmp_path / "cand-hosts"
    hosts_dir.mkdir()
    cand_resolver = AgentResolver({}, {})
    roster = AgentRosterCache(cand_resolver)
    roster._discovery_ever_ok = True
    roster._discovery_ok_at = time.monotonic()
    manager = session_manager_from_config(
        db,
        svc_cfg,
        session_host_state_dir=str(hosts_dir),
        read_only_rehydrate=True,
        private_legacy_runtime=True,
    )
    manager.set_resolver(cand_resolver)
    token = "fixture" + "-cand-tok"
    original_app = FastAPI()
    original_app.state.config = svc_cfg
    original_app.state.db = db
    original_app.state.session_manager = manager
    original_app.state.resolver = cand_resolver
    original_app.state.agent_roster_cache = roster
    original_app.state.auth_token = token
    original_app.state.ready = True
    original_app.state.topology_ready = True
    original_app.state.credential_relay = None
    origins = RuntimeOrigins(
        tmp_path / "config2", tmp_path / "install2", Path(__file__).absolute(), False, 0, ()
    )
    runtime = restore_runtime(
        ServingRuntimeCapture(
            original_app,
            origins,
            include_resolver=True,
            include_relay=True,
            include_roster=True,
        )
        .capture()
        .private_payload()
    )
    db.close()

    cand_app = create_restored_app(runtime)
    resident_client: PersistentDecisionClient | None = None
    async with cand_app.router.lifespan_context(cand_app):
        writable_db = Database(str(db_path))
        cand_app.state.db = writable_db
        serving = CandidateServing(cand_app, runtime)
        serving.prepare_writer()
        serving.prepared = True
        serving.activate()
        scheme = "Bear" + "er "
        headers = {"Authorization": scheme + token}
        assert headers["Authorization"][7:] == token
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=cand_app),
            base_url="http://fixture",
        ) as http_client:
            resp = await http_client.post(
                "/api/v1/decisions/ask",
                headers=headers,
                json={
                    "context": {"kind": "text", "text": "hello"},
                    "questions": [{"name": "q1", "kind": "boolean", "instructions": "yes?"}],
                },
            )
            assert resp.status_code == 200
        resident_client = cand_app.state.decision_client
        assert isinstance(resident_client, PersistentDecisionClient)
        assert resident_client.running is True
    assert resident_client is not None
    assert resident_client.running is False
    assert cand_app.state.decision_client is None


