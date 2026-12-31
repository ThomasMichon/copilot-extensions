"""Standalone pre-tool guard evaluation; transport stays caller-owned."""

from __future__ import annotations

import os
import json
from collections.abc import Callable
from pathlib import Path
import time
from types import ModuleType
from typing import Any, cast

Payload = dict[str, Any]
Loader = Callable[[str], ModuleType | None]
Merger = Callable[[Payload, Payload], Payload]


def valid_decision(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or set(value) - {
        "permissionDecision",
        "permissionDecisionReason",
        "additionalContext",
    }:
        return False
    if "permissionDecision" in value:
        decision = value["permissionDecision"]
        if not isinstance(decision, str) or decision not in {"allow", "ask", "deny"}:
            return False
    return all(
        isinstance(value[name], str)
        for name in ("permissionDecisionReason", "additionalContext")
        if name in value
    )


class _ObservationUnavailable(RuntimeError):
    """Live PR state cannot be observed without the supersede SDK."""


def _unobservable(*_args: object, **_kwargs: object) -> str | None:
    raise _ObservationUnavailable


def unavailable(boundary: str) -> Payload:
    return {"additionalContext": (
        f"[agent-worktrees pre-tool] Boundary: {boundary}. "
        "Effect: this component could not evaluate policy; missing evidence is not authorization. This hook did not execute the tool; independent policy decisions remain in force. Next: inspect the selected installation pre-tool files and existing repairing-worktrees guidance; use its catalog command read-only doctor only if available. Retry: do not repeat the tool solely for this warning; inspect its result first, and retry evaluation only after this boundary changes."
    )}


def deferred_frame(payload: Payload) -> tuple[Payload, Payload]:
    initial = payload.get("initial")
    if set(payload) != {"event", "initial"} or not isinstance(initial, dict) or not valid_decision(initial) or not isinstance(payload["event"], dict):
        raise ValueError("invalid deferred policy frame")
    return payload["event"], initial


def hold_pending(error: BaseException) -> None:
    pending = getattr(error, "pretool_decision", None)
    if isinstance(pending, dict) and valid_decision(pending):
        import sys
        from threading import Event

        sys.stdout.write(json.dumps({"_ownedCleanupPending": pending}, separators=(",", ":")))
        sys.stdout.flush()
        Event().wait()


def execute_owned_observations(
    payload: Payload, raw: str, load_sibling: Loader, merge_decisions: Merger,
) -> int | None:
    """Give legacy PR observations the same enclosing settlement owner."""
    guard = load_sibling("pr_supersede_guard.py")
    needs = getattr(guard, "needs_observations", None)
    if not callable(needs):
        return None
    try:
        forms = load_sibling("tool_call_forms.py")
        if forms is None:
            return None
        events = forms.tool_events(payload) if "toolCalls" in payload else [payload]
        if not any(needs(event) for event in events):
            return None
    except Exception:
        # Ordinary evaluation isolates the failed component from intact guards.
        return None
    deadline = time.monotonic() + 23.0
    initial = decide(
        payload, home=Path.home(), load_sibling=load_sibling, merge_decisions=merge_decisions,
        budget_seconds=25, observe_pr=False, settlement_deadline=deadline,
    )
    if initial.get("permissionDecision") == "deny":
        print(json.dumps(initial, separators=(",", ":")), end="")
        return 0
    try:
        __import__("agent_procutil.owned_budget", fromlist=["OwnedExecutionBudget"])
    except Exception:
        import sys

        # Deterministic closure decisions need no live observation dependency.
        sys.stdout.write(json.dumps(decide(
            payload, home=Path.home(), load_sibling=load_sibling, merge_decisions=merge_decisions,
            budget_seconds=25, only_observations=True, initial_decision=initial,
            settlement_deadline=deadline,
        )))
        return 0
    worker = load_sibling("hook_policy_process.py")
    if worker is not None and callable(getattr(worker, "execute", None)):
        return cast(int, worker.execute(
            raw.encode("utf-8"), legacy=True, initial_decision=initial, settlement_deadline=deadline,
        ))
    print(json.dumps(merge_decisions(initial, unavailable("supersede worker unavailable"))), end="")
    return 0


def decide(
    payload: Payload,
    *,
    home: Path,
    load_sibling: Loader,
    merge_decisions: Merger,
    budget_seconds: float,
    require_policy: bool = False,
    observe_pr: bool = True,
    only_observations: bool = False,
    initial_decision: Payload | None = None,
    settlement_deadline: float | None = None,
    observation_events: list[Payload] | None = None,
) -> Payload:
    combined: Payload = dict(initial_decision or {})
    if "toolCalls" in payload:
        deadline = min(
            time.monotonic() + budget_seconds - 2.0,
            settlement_deadline if settlement_deadline is not None else float("inf"),
        )
        try:
            forms = load_sibling("tool_call_forms.py")
            if forms is None:
                raise AttributeError("tool call forms unavailable")
            events = forms.tool_events(payload)
        except (AttributeError, ValueError):
            return merge_decisions(combined, unavailable("native tool batch is invalid"))
        for event in events:
            combined = decide(
                event, home=home, load_sibling=load_sibling,
                merge_decisions=merge_decisions, budget_seconds=budget_seconds,
                require_policy=require_policy, observe_pr=False,
                only_observations=only_observations, initial_decision=combined,
                settlement_deadline=deadline,
            )
            if combined.get("permissionDecision") == "deny":
                break
        if observe_pr and events and combined.get("permissionDecision") != "deny":
            combined = decide(
                events[0], home=home, load_sibling=load_sibling,
                merge_decisions=merge_decisions, budget_seconds=budget_seconds,
                require_policy=require_policy, only_observations=True,
                initial_decision=combined, settlement_deadline=deadline,
                observation_events=events,
            )
        return combined
    contextual = bool(os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip())
    if contextual:
        helper = load_sibling("registry_root.py")
        if helper is None:
            return merge_decisions(combined, unavailable("installation-context helper unavailable"))
        try:
            helper.resolve_registry_root(
                legacy_root=home / ".agent-worktrees", environment=os.environ,
            )
        except Exception:
            return merge_decisions(combined, unavailable("installation-context validation failed"))
    deadline = time.monotonic() + budget_seconds - 2.0
    if settlement_deadline is not None:
        deadline = min(deadline, settlement_deadline)
    inherited = os.environ.get("AGENT_WORKTREES_PRE_SETTLEMENT_DEADLINE")
    if inherited:
        try:
            import math

            value = float(inherited)
            if math.isfinite(value):
                deadline = min(deadline, value)
        except ValueError:
            pass
    execution_deadline = deadline - 3.0
    for name in (
        "statelessness_guard.py", "cross_repo_guard.py",
        "anchor_write_guard.py", "pr_supersede_guard.py",
    ):
        if (only_observations and name != "pr_supersede_guard.py") or (
            not observe_pr and name == "pr_supersede_guard.py"
        ):
            continue
        module = load_sibling(name)
        if module is None or not callable(getattr(module, "decide", None)):
            combined = merge_decisions(combined, unavailable(f"{name} unavailable"))
            continue
        try:
            kwargs: dict[str, Any] = {"deadline": execution_deadline} if name == "cross_repo_guard.py" else {}
            if name == "pr_supersede_guard.py":
                needs = getattr(module, "needs_observations", None)
                if callable(needs) and not any(needs(event) for event in (
                    observation_events if observation_events is not None else [payload]
                )):
                    continue
                try:
                    from agent_procutil.owned_budget import OwnedExecutionBudget
                except Exception:
                    kwargs = {
                        "deadline": execution_deadline,
                        "current_login": _unobservable, "pr_lookup": _unobservable,
                    }
                else:
                    kwargs = {"deadline": execution_deadline, "budget": OwnedExecutionBudget(deadline, 3.0)}
                if observation_events is not None:
                    kwargs["events"] = observation_events
            decision = module.decide(payload, home=home, **kwargs)
        except BaseException as error:
            pending = getattr(error, "pretool_decision", None)
            if isinstance(pending, dict) and valid_decision(pending):
                combined = merge_decisions(combined, pending)
            if getattr(module, "owned_cleanup_failure", lambda value: False)(error):
                setattr(error, "pretool_decision", merge_decisions(
                    combined,
                    unavailable("PR observation cleanup requires enclosing settlement"),
                ))
                raise
            if not isinstance(error, Exception):
                raise
            combined = merge_decisions(combined, unavailable(
                "supersede SDK unavailable" if isinstance(error, _ObservationUnavailable)
                else f"{name} evaluation failed"
            ))
            continue
        if not valid_decision(decision):
            combined = merge_decisions(combined, unavailable(f"{name} response invalid"))
            continue
        if isinstance(decision, dict) and decision:
            combined = merge_decisions(combined, decision)
            if combined.get("permissionDecision") == "deny":
                break
    return combined
