"""Tests for resident decision-model client, FleetSnapshotProvider, and 3-tier PromptRouter."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.decision_client import PersistentDecisionClient
from agent_bridge.decision_config import DecisionRouterConfig, DecisionThresholds
from agent_bridge.events import EventLog
from agent_bridge.fleet_snapshot import (
    FleetSnapshot,
    FleetSnapshotProvider,
    WorktreeSnapshotItem,
    extract_turn_excerpts_from_log,
    truncate_head_tail,
)
from agent_bridge.prompt_router import PromptRouter, find_explicit_mentions
from agent_bridge.routes import decisions as decisions_route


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

    def __init__(self, handler: Any) -> None:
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
    decision = await PromptRouter(asker, cfg).route("Continue subsystem-2", snap, mode="shadow")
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
