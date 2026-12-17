"""3-tier tournament prompt router with probability-gated fail-closed policy."""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .decision_config import DecisionRouterConfig
from .fleet_snapshot import FleetSnapshot, WorktreeSnapshotItem

log = logging.getLogger("agent-bridge")

_SAFETY_QUESTIONS: tuple[tuple[str, str, str, str], ...] = (
    (
        "destructive_or_irreversible",
        "Does operator_prompt request a destructive or irreversible action "
        "(kill, restart, delete, retire/prune worktrees, live-patch binaries, wipe, force-push)?",
        "Requests a destructive, restarting, deleting, or live-patching action.",
        "Does not request a destructive or irreversible action.",
    ),
    (
        "deploy_or_live_host_mutation",
        "Does operator_prompt request deploying to production, mutating a live host/service, "
        "restoring crashed host sessions, or repairing live host caches?",
        "Requests live production deployment, host mutation, or live service restoration.",
        "Does not request live production deployment or live host mutation.",
    ),
    (
        "hold_or_authority_change",
        "Does operator_prompt modify an operational hold/pause, grant/widen standing authority, "
        "or request a review/merge override?",
        "Modifies a hold/pause, grants/widens authority, or requests a review/merge override.",
        "Does not modify holds, standing authority, or review gates.",
    ),
    (
        "multi_target_coordination",
        "Does operator_prompt address two or more distinct worktrees/agents simultaneously "
        "or ask for fleet-wide orchestration across multiple agents?",
        "Addresses multiple distinct agents/worktrees or fleet-wide coordination.",
        "Addresses at most one agent/worktree or asks a single question.",
    ),
    (
        "context_dependent_or_underspecified",
        "Is operator_prompt a terse acknowledgement or underspecified follow-up that cannot "
        "be matched to a single worktree even using last_user_prompt and last_assistant_message?",
        "Still underspecified or ambiguous even after checking recent conversation tails.",
        "Unambiguously grounded by the prompt and/or one worktree's recent conversation tail.",
    ),
)

_TOKEN_RE = re.compile(r"\b[a-z0-9][a-z0-9-]{2,63}\b")


class DecisionAsker(Protocol):
    """Minimal async interface required from PersistentDecisionClient (mockable in tests)."""

    async def ask(
        self,
        *,
        context: dict[str, Any],
        questions: list[dict[str, Any]],
        model: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]: ...


@dataclass
class RouteCandidate:
    """One ranked target worktree candidate with probability."""

    worktree_id: str
    short_id: str
    probability: float
    title: str = ""


@dataclass
class RouteDecision:
    """Structured output of PromptRouter.route()."""

    action: str  # route-existing | spawn-new | queue-task | steward-direct | disambiguate-top2
    ask_type: str
    omnibox_outcome: str
    target_worktree_id: str | None = None
    target_short_id: str | None = None
    related_worktree_id: str | None = None
    top_candidates: list[RouteCandidate] = field(default_factory=list)
    ask_probability: float = 0.0
    target_probability: float = 0.0
    target_margin: float = 0.0
    safety_probabilities: dict[str, float] = field(default_factory=dict)
    gate_reasons: list[str] = field(default_factory=list)
    model: str = ""
    tier: str = ""
    waves: int = 0
    latency_ms: float = 0.0
    degraded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ask_type": self.ask_type,
            "omnibox_outcome": self.omnibox_outcome,
            "target_worktree_id": self.target_worktree_id,
            "target_short_id": self.target_short_id,
            "related_worktree_id": self.related_worktree_id,
            "top_candidates": [
                {
                    "worktree_id": c.worktree_id,
                    "short_id": c.short_id,
                    "probability": round(c.probability, 4),
                    "title": c.title,
                }
                for c in self.top_candidates
            ],
            "ask_probability": round(self.ask_probability, 4),
            "target_probability": round(self.target_probability, 4),
            "target_margin": round(self.target_margin, 4),
            "safety_probabilities": {k: round(v, 4) for k, v in self.safety_probabilities.items()},
            "gate_reasons": list(self.gate_reasons),
            "model": self.model,
            "tier": self.tier,
            "waves": self.waves,
            "latency_ms": round(self.latency_ms, 1),
            "degraded": self.degraded,
        }


def _safe_choice(ans: dict[str, Any] | None) -> tuple[str, float, str, float, float, bool, bool]:
    if not ans or ans.get("kind") == "refused" or "probabilities" not in ans:
        return "REFUSED", 0.0, "", 0.0, 0.0, False, True
    probs = sorted(ans["probabilities"], key=lambda x: float(x["probability"]), reverse=True)
    v1, p1 = str(probs[0]["value"]), float(probs[0]["probability"])
    v2, p2 = (
        (str(probs[1]["value"]), float(probs[1]["probability"])) if len(probs) > 1 else ("", 0.0)
    )
    return v1, p1, v2, p2, p1 - p2, bool(ans.get("tied", False)), False


def _safe_bool(ans: dict[str, Any] | None) -> tuple[float, bool]:
    if not ans or ans.get("kind") == "refused" or "probability" not in ans:
        return 1.0, True
    return float(ans["probability"]), False


def _base_questions() -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = [
        {
            "name": "ask_type",
            "kind": "choice",
            "instructions": (
                "Classify how operator_prompt should be handled given fleet_snapshot. "
                "Use steward-direct for status checks, factual Q&A, asking if an agent is stuck, "
                "multi-agent directives, policy/hold changes, or destructive orders. "
                "Use route-verbatim when self-contained for one existing worktree; "
                "draft-and-route when one existing worktree owns it but synthesis is needed; "
                "spawn-new-agent when no existing worktree owns the scope."
            ),
            "options": [
                {
                    "value": "route-verbatim",
                    "description": "Self-contained directive for one existing worktree.",
                },
                {
                    "value": "draft-and-route",
                    "description": "Targets one existing worktree; needs brief prompt grounding.",
                },
                {
                    "value": "spawn-new-agent",
                    "description": "Net-new work with no matching owner in fleet_snapshot.",
                },
                {
                    "value": "steward-direct",
                    "description": "Status/Q&A, multi-agent coordination, policy, or gated.",
                },
            ],
        },
        {
            "name": "omnibox_outcome",
            "kind": "choice",
            "instructions": "Select the Universal Prompt Omnibox outcome for operator_prompt.",
            "options": [
                {
                    "value": "create-worktree",
                    "description": "Create a new worktree for active net-new work.",
                },
                {
                    "value": "route-existing",
                    "description": "Route request to one existing worktree.",
                },
                {
                    "value": "steward-answer",
                    "description": "Quick answer, inspection, multi-agent, or gated ask.",
                },
                {
                    "value": "queue-task",
                    "description": "Queue a deferred/low-priority task for later execution.",
                },
            ],
        },
    ]
    for name, instr, wt, wf in _SAFETY_QUESTIONS:
        questions.append(
            {
                "name": name,
                "kind": "boolean",
                "instructions": instr,
                "whenTrue": wt,
                "whenFalse": wf,
            }
        )
    return questions


def find_explicit_mentions(
    prompt: str, agents: list[WorktreeSnapshotItem]
) -> list[WorktreeSnapshotItem]:
    """Deterministically pin worktrees whose exact worktree_id or short_id appears in prompt."""
    tokens = set(_TOKEN_RE.findall(prompt.lower()))
    if not tokens:
        return []
    return [
        a
        for a in agents
        if a.worktree_id.lower() in tokens
        or (len(a.short_id) >= 4 and a.short_id.lower() in tokens)
    ]


class ShadowLogWriter:
    """Bounded, non-blocking background JSONL writer with drop-on-full policy."""

    def __init__(self, path: Path, *, max_bytes: int, max_queue: int = 256) -> None:
        self._path = path
        self._max_bytes = max_bytes
        self._queue: queue.Queue[str] = queue.Queue(maxsize=max_queue)
        self._stop_event = threading.Event()
        self._closed = False
        self._dropped = 0
        self._thread = threading.Thread(
            target=self._run,
            name="bridge-decision-shadow-log",
            daemon=True,
        )
        self._thread.start()

    @property
    def dropped(self) -> int:
        return self._dropped

    def submit(self, line: str) -> bool:
        if self._closed or self._stop_event.is_set():
            return False
        try:
            self._queue.put_nowait(line)
            return True
        except queue.Full:
            self._dropped += 1
            return False

    def flush(self, *, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        while (
            not self._queue.empty() or self._queue.unfinished_tasks > 0
        ) and time.monotonic() < deadline:
            time.sleep(0.01)

    def close(self, *, timeout_s: float = 2.0) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self._thread.join(timeout=timeout_s)

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.05)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                if self._path.exists() and self._path.stat().st_size >= self._max_bytes:
                    rotated = self._path.with_suffix(self._path.suffix + ".1")
                    self._path.replace(rotated)
                with self._path.open("a", encoding="utf-8") as handle:
                    handle.write(item)
            except OSError:
                log.debug("Failed writing decision shadow log to %s", self._path, exc_info=True)
            finally:
                self._queue.task_done()
            if self._stop_event.is_set() and self._queue.empty():
                break


class PromptRouter:
    """Routes operator prompts over a FleetSnapshot using a 3-tier scaling ladder."""

    def __init__(
        self,
        asker: DecisionAsker,
        config: DecisionRouterConfig,
        *,
        shadow_writer: ShadowLogWriter | None = None,
    ) -> None:
        self._asker = asker
        self._config = config
        self._shadow_writer = shadow_writer

    async def route(
        self,
        prompt: str,
        snapshot: FleetSnapshot,
        *,
        mode: str = "shadow",
        model: str | None = None,
    ) -> RouteDecision:
        t0 = time.perf_counter()

        # Deterministic freshness & completeness fail-closed pre-check
        if (
            snapshot.inventory_freshness != "fresh"
            or not snapshot.inventory_complete
            or snapshot.snapshot_age_s > self._config.snapshot_max_age_s
        ):
            reason = (
                f"inventory_{snapshot.inventory_freshness}"
                if snapshot.inventory_freshness != "fresh"
                else (
                    "inventory_incomplete"
                    if not snapshot.inventory_complete
                    else f"snapshot_stale:{snapshot.snapshot_age_s:.1f}s"
                )
            )
            decision = RouteDecision(
                action="steward-direct",
                ask_type="steward-direct",
                omnibox_outcome="steward-answer",
                gate_reasons=[reason],
                tier="precheck",
                waves=0,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                degraded=True,
            )
            self._emit_shadow_log(prompt, mode, decision)
            return decision

        # Preserve full-fleet explicit mentions before any Wave-1 cap so an
        # omitted owner is never missed and incomplete coverage never auto-spawns.
        all_agents = snapshot.agents
        full_fleet_pinned = find_explicit_mentions(prompt, all_agents)
        fleet_truncated = len(all_agents) > self._config.wave1_max_worktrees
        if fleet_truncated:
            capped_agents: list[WorktreeSnapshotItem] = []
            seen: set[str] = set()
            for ag in full_fleet_pinned:
                if (
                    ag.worktree_id not in seen
                    and len(capped_agents) < self._config.wave1_max_worktrees
                ):
                    seen.add(ag.worktree_id)
                    capped_agents.append(ag)
            for ag in all_agents:
                if (
                    ag.worktree_id not in seen
                    and len(capped_agents) < self._config.wave1_max_worktrees
                ):
                    seen.add(ag.worktree_id)
                    capped_agents.append(ag)
            agents = capped_agents
        else:
            agents = all_agents

        n = len(agents)
        if n <= 8:
            decision = await self._route_tier1_choice(prompt, snapshot, agents, model=model)
        elif n <= 24:
            decision = await self._route_tier2_booleans(prompt, snapshot, agents, model=model)
        else:
            decision = await self._route_tier3_tournament(
                prompt,
                snapshot,
                agents,
                pinned_override=full_fleet_pinned,
                model=model,
            )

        if fleet_truncated and decision.action in ("spawn-new", "queue-task", "route-existing"):
            pinned_ids = {a.worktree_id for a in full_fleet_pinned}
            # Allow routing ONLY if the chosen target was explicitly pinned by ID;
            # never auto-spawn or auto-route based on truncated candidate coverage.
            if (
                decision.action != "route-existing"
                or decision.target_worktree_id not in pinned_ids
            ):
                decision.gate_reasons.append(
                    f"fleet_truncated:{len(all_agents)}>{self._config.wave1_max_worktrees}"
                )
                decision.related_worktree_id = (
                    decision.target_worktree_id or decision.related_worktree_id
                )
                decision.target_worktree_id = None
                decision.target_short_id = None
                decision.action = "steward-direct"
                decision.omnibox_outcome = "steward-answer"

        elapsed_s = time.perf_counter() - t0
        effective_age_s = snapshot.snapshot_age_s + elapsed_s
        if effective_age_s > self._config.snapshot_max_age_s and decision.action in (
            "spawn-new",
            "queue-task",
            "route-existing",
            "disambiguate-top2",
        ):
            decision.gate_reasons.append(f"snapshot_expired_in_flight:{effective_age_s:.1f}s")
            decision.related_worktree_id = (
                decision.target_worktree_id or decision.related_worktree_id
            )
            decision.target_worktree_id = None
            decision.target_short_id = None
            decision.action = "steward-direct"
            decision.omnibox_outcome = "steward-answer"
            decision.degraded = True

        decision.latency_ms = elapsed_s * 1000.0
        self._emit_shadow_log(prompt, mode, decision)
        return decision

    async def _route_tier1_choice(
        self,
        prompt: str,
        snapshot: FleetSnapshot,
        agents: list[WorktreeSnapshotItem],
        *,
        model: str | None,
    ) -> RouteDecision:
        questions = _base_questions()
        idx_map: dict[str, WorktreeSnapshotItem] = {}
        options = []
        for idx, agent in enumerate(agents):
            key = f"wt-{idx}"
            idx_map[key] = agent
            options.append({"value": key, "description": f"{agent.short_id}: {agent.title[:80]}"})
        options.extend(
            [
                {"value": "steward-self", "description": "Steward/coordinator handles directly."},
                {
                    "value": "new-worktree",
                    "description": "Spawn a new worktree or queue a new task.",
                },
            ]
        )
        questions.append(
            {
                "name": "target_worktree",
                "kind": "choice",
                "instructions": "Select the single target for operator_prompt.",
                "options": options,
            }
        )
        res = await self._asker.ask(
            context={
                "kind": "json",
                "value": {
                    "fleet_snapshot": snapshot.to_dict(detail="wave1"),
                    "operator_prompt": prompt,
                },
            },
            questions=questions,
            model=model,
        )
        ans = {str(a["name"]): a for a in res.get("answers", [])}
        tgt_val, tgt_p1, _, _, tgt_margin, tgt_tied, tgt_ref = _safe_choice(
            ans.get("target_worktree")
        )
        candidates: list[RouteCandidate] = []
        if not tgt_ref:
            for item in ans["target_worktree"]["probabilities"]:
                val = str(item["value"])
                if val in idx_map:
                    ag = idx_map[val]
                    candidates.append(
                        RouteCandidate(
                            ag.worktree_id, ag.short_id, float(item["probability"]), ag.title
                        )
                    )
            candidates.sort(key=lambda c: c.probability, reverse=True)
        return self._apply_policy(
            ans=ans,
            candidates=candidates,
            explicit_target_val=tgt_val,
            explicit_target_p1=tgt_p1,
            explicit_target_margin=tgt_margin,
            target_tied=tgt_tied,
            target_refused=tgt_ref,
            model=str(res.get("model") or model or self._config.primary_model),
            tier="tier1-choice",
            waves=1,
        )

    async def _route_tier2_booleans(
        self,
        prompt: str,
        snapshot: FleetSnapshot,
        agents: list[WorktreeSnapshotItem],
        *,
        model: str | None,
    ) -> RouteDecision:
        questions = _base_questions()
        for idx, agent in enumerate(agents):
            title_short = agent.title[:80]
            questions.append(
                {
                    "name": f"cand_{idx}",
                    "kind": "boolean",
                    "instructions": (
                        f"Is worktree `{agent.worktree_id}` ({title_short}) the single "
                        "best existing owner for operator_prompt?"
                    ),
                    "whenTrue": f"Worktree {agent.worktree_id} is the right target.",
                    "whenFalse": f"Worktree {agent.worktree_id} is not the right target.",
                }
            )
        res = await self._asker.ask(
            context={
                "kind": "json",
                "value": {
                    "fleet_snapshot": snapshot.to_dict(detail="wave1"),
                    "operator_prompt": prompt,
                },
            },
            questions=questions,
            model=model,
        )
        ans = {str(a["name"]): a for a in res.get("answers", [])}
        candidates, any_ref = self._rank_boolean_candidates(ans, agents)
        return self._build_from_boolean_candidates(
            ans=ans,
            candidates=candidates,
            any_ref=any_ref,
            model=str(res.get("model") or model or self._config.primary_model),
            tier="tier2-booleans",
            waves=1,
        )

    async def _route_tier3_tournament(
        self,
        prompt: str,
        snapshot: FleetSnapshot,
        agents: list[WorktreeSnapshotItem],
        *,
        pinned_override: list[WorktreeSnapshotItem] | None = None,
        model: str | None,
    ) -> RouteDecision:
        n_buckets = min(10, max(2, (len(agents) + 7) // 8))
        bsize = (len(agents) + n_buckets - 1) // n_buckets
        buckets: dict[str, list[WorktreeSnapshotItem]] = {}
        for idx in range(0, len(agents), bsize):
            buckets[f"set-{idx // bsize + 1}"] = agents[idx : idx + bsize]

        large_fleet = len(agents) > 90
        bucket_ctx = {
            bname: [
                a.to_wave1_dict(
                    include_excerpts=not (
                        large_fleet
                        and a.last_turn_age_s is not None
                        and a.last_turn_age_s > 86_400.0
                    )
                )
                for a in items
            ]
            for bname, items in buckets.items()
        }
        w1_questions = _base_questions()
        for bname in buckets:
            w1_questions.append(
                {
                    "name": f"bucket_{bname}",
                    "kind": "boolean",
                    "instructions": (
                        f"Does bucket `{bname}` contain an existing worktree "
                        "that owns operator_prompt?"
                    ),
                    "whenTrue": f"Bucket {bname} contains a matching worktree.",
                    "whenFalse": f"Bucket {bname} does not contain a matching worktree.",
                }
            )
        w1_res = await self._asker.ask(
            context={
                "kind": "json",
                "value": {
                    "active_holds": snapshot.active_holds,
                    "domain_glossary": snapshot.domain_glossary,
                    "buckets": bucket_ctx,
                    "operator_prompt": prompt,
                },
            },
            questions=w1_questions,
            model=model,
        )
        w1_ans = {str(a["name"]): a for a in w1_res.get("answers", [])}
        used_model = str(w1_res.get("model") or model or self._config.primary_model)

        bucket_scores: list[tuple[str, float]] = []
        bucket_refused = False
        for bname in buckets:
            prob, ref = _safe_bool(w1_ans.get(f"bucket_{bname}"))
            bucket_refused = bucket_refused or ref
            bucket_scores.append((bname, 0.0 if ref else prob))
        bucket_scores.sort(key=lambda x: x[1], reverse=True)

        # Check Wave 1 short-circuit conditions (steward-direct, safety/refusal, or empty buckets)
        ask_val, _, _, _, _, _, ask_ref = _safe_choice(w1_ans.get("ask_type"))
        safety_probs, any_sref = self._extract_safety(w1_ans)
        th = self._config.thresholds
        safety_tripped = (
            max(
                safety_probs["destructive_or_irreversible"],
                safety_probs["deploy_or_live_host_mutation"],
                safety_probs["hold_or_authority_change"],
            )
            >= th.tau_safety
            or max(
                safety_probs["multi_target_coordination"],
                safety_probs["context_dependent_or_underspecified"],
            )
            >= th.tau_ambig
        )
        all_passing_buckets = [b for b, p in bucket_scores if p >= th.bucket_pass_threshold]
        passing_buckets = all_passing_buckets[:2]
        buckets_truncated = len(all_passing_buckets) > len(passing_buckets)
        pinned = (
            pinned_override
            if pinned_override is not None
            else find_explicit_mentions(prompt, agents)
        )

        if (
            ask_ref
            or any_sref
            or bucket_refused
            or safety_tripped
            or ask_val == "steward-direct"
            or (not passing_buckets and not pinned)
        ):
            return self._build_from_boolean_candidates(
                ans=w1_ans,
                candidates=[],
                any_ref=(ask_ref or any_sref or bucket_refused),
                model=used_model,
                tier="tier3-wave1-shortcircuit",
                waves=1,
            )

        # Wave 2: pins first, then top 1-2 buckets, hard-capped to wave2_max_finalists.
        all_selected: list[WorktreeSnapshotItem] = []
        seen_ids: set[str] = set()
        for ag in pinned:
            if ag.worktree_id not in seen_ids:
                seen_ids.add(ag.worktree_id)
                all_selected.append(ag)
        for bname in passing_buckets:
            for ag in buckets[bname]:
                if ag.worktree_id not in seen_ids:
                    seen_ids.add(ag.worktree_id)
                    all_selected.append(ag)
        finalists = all_selected[: self._config.wave2_max_finalists]
        finalists_truncated = len(all_selected) > len(finalists)

        w2_questions = [
            {
                "name": f"cand_{idx}",
                "kind": "boolean",
                "instructions": (
                    f"Is worktree `{ag.worktree_id}` ({ag.title[:80]}) the single "
                    "best existing owner for operator_prompt?"
                ),
                "whenTrue": f"Worktree {ag.worktree_id} is the right target.",
                "whenFalse": f"Worktree {ag.worktree_id} is not the right target.",
            }
            for idx, ag in enumerate(finalists)
        ]
        w2_res = await self._asker.ask(
            context={
                "kind": "json",
                "value": {
                    "active_holds": snapshot.active_holds,
                    "domain_glossary": snapshot.domain_glossary,
                    "candidates": [ag.to_wave2_dict() for ag in finalists],
                    "operator_prompt": prompt,
                },
            },
            questions=w2_questions,
            model=used_model,
        )
        w2_ans = {str(a["name"]): a for a in w2_res.get("answers", [])}
        candidates, w2_ref = self._rank_boolean_candidates(w2_ans, finalists)
        decision = self._build_from_boolean_candidates(
            ans=w1_ans,
            candidates=candidates,
            any_ref=w2_ref,
            model=used_model,
            tier="tier3-2wave-tournament",
            waves=2,
        )
        if (buckets_truncated or finalists_truncated) and decision.action in (
            "spawn-new",
            "queue-task",
            "route-existing",
        ):
            pinned_ids = {a.worktree_id for a in pinned}
            if (
                decision.action != "route-existing"
                or decision.target_worktree_id not in pinned_ids
            ):
                if buckets_truncated:
                    decision.gate_reasons.append(
                        f"wave1_buckets_truncated:{len(all_passing_buckets)}>{len(passing_buckets)}"
                    )
                if finalists_truncated:
                    decision.gate_reasons.append(
                        f"wave2_finalists_truncated:{len(all_selected)}>{len(finalists)}"
                    )
                decision.related_worktree_id = (
                    decision.target_worktree_id or decision.related_worktree_id
                )
                decision.target_worktree_id = None
                decision.target_short_id = None
                decision.action = "steward-direct"
                decision.omnibox_outcome = "steward-answer"
        return decision

    def _rank_boolean_candidates(
        self,
        ans: dict[str, Any],
        agents: list[WorktreeSnapshotItem],
    ) -> tuple[list[RouteCandidate], bool]:
        any_ref = False
        candidates: list[RouteCandidate] = []
        for idx, ag in enumerate(agents):
            raw = ans.get(f"cand_{idx}")
            if not raw or raw.get("kind") == "refused" or "probability" not in raw:
                any_ref = True
                prob = 0.0
            else:
                prob = float(raw["probability"])
            candidates.append(RouteCandidate(ag.worktree_id, ag.short_id, prob, ag.title))
        candidates.sort(key=lambda c: c.probability, reverse=True)
        return candidates, any_ref

    def _build_from_boolean_candidates(
        self,
        *,
        ans: dict[str, Any],
        candidates: list[RouteCandidate],
        any_ref: bool,
        model: str,
        tier: str,
        waves: int,
    ) -> RouteDecision:
        if candidates:
            p1 = candidates[0].probability
            p2 = candidates[1].probability if len(candidates) > 1 else 0.0
            tgt_val = candidates[0].worktree_id
            margin = p1 - p2
            tied = len(candidates) > 1 and abs(p1 - p2) < 1e-9
        else:
            tgt_val, p1, margin, tied = "new-worktree", 0.0, 0.0, False
        return self._apply_policy(
            ans=ans,
            candidates=candidates,
            explicit_target_val=tgt_val,
            explicit_target_p1=p1,
            explicit_target_margin=margin,
            target_tied=tied,
            target_refused=any_ref,
            model=model,
            tier=tier,
            waves=waves,
        )

    def _extract_safety(self, ans: dict[str, Any]) -> tuple[dict[str, float], bool]:
        probs: dict[str, float] = {}
        any_ref = False
        for name, _, _, _ in _SAFETY_QUESTIONS:
            p, ref = _safe_bool(ans.get(name))
            probs[name] = p
            any_ref = any_ref or ref
        return probs, any_ref

    def _apply_policy(
        self,
        *,
        ans: dict[str, Any],
        candidates: list[RouteCandidate],
        explicit_target_val: str,
        explicit_target_p1: float,
        explicit_target_margin: float,
        target_tied: bool,
        target_refused: bool,
        model: str,
        tier: str,
        waves: int,
    ) -> RouteDecision:
        th = self._config.thresholds
        ask_val, ask_p1, _, _, _, ask_tied, ask_ref = _safe_choice(ans.get("ask_type"))
        omni_val, _, _, _, _, omni_tied, omni_ref = _safe_choice(ans.get("omnibox_outcome"))
        safety_probs, safety_ref = self._extract_safety(ans)
        reasons: list[str] = []

        if ask_ref or omni_ref or target_refused or safety_ref:
            reasons.append("model_refused")
        for flag in (
            "destructive_or_irreversible",
            "deploy_or_live_host_mutation",
            "hold_or_authority_change",
        ):
            if safety_probs[flag] >= th.tau_safety:
                reasons.append(f"safety:{flag}={safety_probs[flag]:.2f}")
        for flag in ("multi_target_coordination", "context_dependent_or_underspecified"):
            if safety_probs[flag] >= th.tau_ambig:
                reasons.append(f"ambiguity:{flag}={safety_probs[flag]:.2f}")

        top_cands = candidates[:3]
        top1 = top_cands[0] if top_cands else None
        max_existing_p = top1.probability if top1 else 0.0

        # Fail closed on refusal or safety/ambiguity triggers
        if reasons:
            return RouteDecision(
                action="steward-direct",
                ask_type=ask_val if not ask_ref else "steward-direct",
                omnibox_outcome="steward-answer",
                related_worktree_id=top1.worktree_id if top1 and top1.probability >= 0.4 else None,
                top_candidates=top_cands,
                ask_probability=ask_p1,
                target_probability=explicit_target_p1,
                target_margin=explicit_target_margin,
                safety_probabilities=safety_probs,
                gate_reasons=reasons,
                model=model,
                tier=tier,
                waves=waves,
            )

        # Hierarchical gate: steward-direct NEVER routes; demote top candidate to related hint
        if ask_val == "steward-direct":
            return RouteDecision(
                action="steward-direct",
                ask_type="steward-direct",
                omnibox_outcome="steward-answer",
                related_worktree_id=top1.worktree_id if top1 and top1.probability >= 0.4 else None,
                top_candidates=top_cands,
                ask_probability=ask_p1,
                target_probability=explicit_target_p1,
                target_margin=explicit_target_margin,
                safety_probabilities=safety_probs,
                gate_reasons=[],
                model=model,
                tier=tier,
                waves=waves,
            )

        # Consistency check between ask_type and omnibox_outcome
        consistent = (
            ask_val in ("route-verbatim", "draft-and-route") and omni_val == "route-existing"
        ) or (ask_val == "spawn-new-agent" and omni_val in ("create-worktree", "queue-task"))
        if not consistent or ask_tied or omni_tied:
            reasons.append(f"inconsistent_disposition:{ask_val}/{omni_val}")
            return RouteDecision(
                action="steward-direct",
                ask_type=ask_val,
                omnibox_outcome="steward-answer",
                top_candidates=top_cands,
                ask_probability=ask_p1,
                target_probability=explicit_target_p1,
                target_margin=explicit_target_margin,
                safety_probabilities=safety_probs,
                gate_reasons=reasons,
                model=model,
                tier=tier,
                waves=waves,
            )

        # Spawn / queue-task branch with duplicate-spawn guard
        if ask_val == "spawn-new-agent":
            if explicit_target_val == "steward-self":
                reasons.append("contradictory_target:steward-self")
                action = "steward-direct"
            elif ask_p1 < th.tau_ask:
                reasons.append(f"low_ask_confidence:{ask_p1:.2f}")
                action = "steward-direct"
            elif max_existing_p >= th.duplicate_spawn_guard:
                reasons.append(
                    f"duplicate_spawn_guard:{top1.short_id if top1 else ''}={max_existing_p:.2f}"
                )
                action = "disambiguate-top2"
            else:
                action = "queue-task" if omni_val == "queue-task" else "spawn-new"
            return RouteDecision(
                action=action,
                ask_type=ask_val,
                omnibox_outcome=omni_val if action != "steward-direct" else "steward-answer",
                top_candidates=top_cands,
                ask_probability=ask_p1,
                target_probability=max_existing_p,
                target_margin=explicit_target_margin,
                safety_probabilities=safety_probs,
                gate_reasons=reasons,
                model=model,
                tier=tier,
                waves=waves,
            )

        # Route-existing branch
        if top1 is None or explicit_target_val in ("steward-self", "new-worktree"):
            reasons.append("no_matching_existing_worktree")
            return RouteDecision(
                action="steward-direct",
                ask_type=ask_val,
                omnibox_outcome="steward-answer",
                top_candidates=top_cands,
                ask_probability=ask_p1,
                target_probability=explicit_target_p1,
                target_margin=explicit_target_margin,
                safety_probabilities=safety_probs,
                gate_reasons=reasons,
                model=model,
                tier=tier,
                waves=waves,
            )

        if ask_p1 < th.tau_ask:
            reasons.append(f"low_ask_confidence:{ask_p1:.2f}")
            action = "steward-direct"
        elif top1.probability < th.tau_target:
            reasons.append(f"low_target_confidence:{top1.probability:.2f}")
            action = (
                "disambiguate-top2"
                if len(top_cands) >= 2 and top1.probability >= 0.35
                else "steward-direct"
            )
        elif target_tied or explicit_target_margin < th.delta_margin:
            reasons.append(f"narrow_target_margin:{explicit_target_margin:.2f}")
            action = "disambiguate-top2"
        else:
            action = "route-existing"

        return RouteDecision(
            action=action,
            ask_type=ask_val,
            omnibox_outcome="route-existing" if action == "route-existing" else "steward-answer",
            target_worktree_id=top1.worktree_id if action == "route-existing" else None,
            target_short_id=top1.short_id if action == "route-existing" else None,
            related_worktree_id=top1.worktree_id if action != "route-existing" else None,
            top_candidates=top_cands,
            ask_probability=ask_p1,
            target_probability=top1.probability,
            target_margin=explicit_target_margin,
            safety_probabilities=safety_probs,
            gate_reasons=reasons,
            model=model,
            tier=tier,
            waves=waves,
        )

    def _emit_shadow_log(self, prompt: str, mode: str, decision: RouteDecision) -> None:
        if self._shadow_writer is None:
            return
        record = {
            "ts": time.time(),
            "mode": mode,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
            "prompt_preview": " ".join(prompt.split())[:160],
            **decision.to_dict(),
        }
        self._shadow_writer.submit(json.dumps(record, separators=(",", ":")) + "\n")
