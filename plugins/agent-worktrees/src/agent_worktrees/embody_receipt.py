"""Additive ordinary-embodiment receipts; native restart keeps its own contract."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import time
from collections.abc import Callable
from typing import Any

from yaml import YAMLError

from . import checkout_hydration_auto, config as cfg, output, session_liveness, sessions, tracking

_BINDING_RETRY_SECONDS = 2.0


def wait_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be finite, nonnegative seconds") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("must be finite, nonnegative seconds")
    return seconds


def _observe(result: dict[str, Any], bindings: dict[Any, Any]) -> dict[str, Any]:
    observation = {"state": "unknown", "session_id": None, "session_verified": False,
                   "session_reason": "registration-unavailable", "native_process": None}
    wt_id = result.get("worktree_id")
    if not wt_id or result.get("anchor"):
        return observation
    try:
        record = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml")
        sid = record.resolved_head_session
        if not sid:
            return {**observation, "state": "starting", "session_reason": "unregistered"}
        if not isinstance(sid, str) or sid in (".", "..") or "/" in sid or "\\" in sid:
            return observation
        entry = record.session_entry(sid)
        expected_resume = result.get("resume_session")
        pane = result.get("new_pane")
        if result.get("created") and (
            (expected_resume and sid != expected_resume)
            or not pane or entry is None or entry.pane_id != pane
        ):
            return {**observation, "state": "starting", "session_reason": "head-not-launch"}
        observation["session_id"] = sid
        live = session_liveness.session_liveness(sid)
        if live != "live":
            return {**observation, "session_reason": f"native-{live}"}
        # A missing binding is not durable negative evidence. Rate-limit the
        # census without ignoring a binding that appears later in the wait.
        key = (sid, entry.pane_id if entry else None)
        cached = bindings.get(key)
        if key not in bindings or (isinstance(cached, float) and time.monotonic() >= cached):
            bindings[key] = time.monotonic() + _BINDING_RETRY_SECONDS
            binding = sessions.mux_binding_for_session(
                sid, expected_session_name=result.get("session"),
            )
            if binding:
                bindings[key] = binding
        else:
            binding = cached if isinstance(cached, dict) else None
        if not binding:
            return {**observation, "session_reason": "mux-binding-unconfirmed"}
        if (
            binding.get("session_name") != sessions.mux_session_name(wt_id)
            or binding.get("session_name") != result.get("session")
            or (result.get("created") and binding.get("pane_id") != pane)
        ):
            return {**observation, "session_reason": "mux-binding-mismatch"}
        # Re-read the head after the process observation; don't confirm an owner
        # replaced while the census was running.
        if tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml").resolved_head_session != sid:
            bindings[key] = None
            return {**observation, "session_reason": "head-changed"}
        return {**observation, "state": "live", "session_verified": True,
                "session_reason": "native-mux-binding",
                "native_process": {**binding, "worktree_id": wt_id}}
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RuntimeError,
            subprocess.SubprocessError, YAMLError):
        for key, candidate in bindings.items():
            if isinstance(candidate, dict):
                bindings[key] = time.monotonic() + _BINDING_RETRY_SECONDS
        return observation


def run(args: argparse.Namespace, operation: Callable[[dict[str, Any]], int]) -> int:
    timeout = getattr(args, "wait_session_timeout", 0.0) or 0.0
    if not math.isfinite(timeout) or timeout < 0:
        return output._json_error("--wait-session-timeout must be finite and nonnegative", 2)
    target: dict[str, Any] = {}
    with output.capture_json_output() as captured, output.stdout_to_stderr():
        # Common entry: a dehydrated target is recreated before any policy or CWD use.
        if (refused := checkout_hydration_auto.embody_error(args)) is not None:
            rc = checkout_hydration_auto.json_refusal(refused)
        else:
            rc = operation(target)
    result = json.loads(captured.getvalue())
    result = {**target, **result}
    result.setdefault("ok", rc == 0)
    if isinstance(result.get("worktree"), dict):
        result.setdefault("worktree_id", result["worktree"].get("id"))
        result.setdefault("work_dir", result["worktree"].get("path"))
    action = (
        "dry-run" if result.get("dry_run") else
        "reuse" if result.get("created") is False else
        ("resume" if result.get("resume_session") else "create") if (
            result.get("created") and result.get("session")
        ) else
        "attempted" if result.get("launch_attempted") else "not-started"
    )
    state = "not-started" if action == "not-started" else "launch-failed" if rc else "dry-run"
    receipt = {"embody_receipt": {"schema": "agent-worktrees.embody", "version": 1,
                                 "supports_wait_session": True},
               "launch_action": action, "state": state,
               "session_id": None, "session_verified": False,
               "session_reason": state,
               "native_process": None, "session_wait": "not-requested"}
    if action in ("reuse", "resume", "create"):
        receipt.update(state="unknown", session_reason="registration-unavailable")
        deadline = time.monotonic() + (timeout if not rc else 0)
        bindings: dict[Any, Any] = {}
        waiting = bool(timeout and not rc)
        while True:
            if waiting and time.monotonic() >= deadline:
                break
            observation = _observe(result, bindings)
            remaining = deadline - time.monotonic()
            if waiting and remaining <= 0:
                if not observation["session_verified"]:
                    receipt.update(observation)
                break
            receipt.update(observation)
            if receipt["session_verified"]:
                if waiting:
                    receipt["session_wait"] = "confirmed"
                break
            if remaining <= 0:
                break
            time.sleep(min(0.3, remaining))
        if waiting and not receipt["session_verified"]:
            receipt["session_wait"] = "timeout"
            result["ok"] = False
            result["error"] = (
                "Native session was not confirmed before the observation deadline; "
                "launch may have occurred. Inspect this target before retrying; "
                "do not create another process or resend an unconfirmed prompt."
            )
            rc = 3
    output._json_output({**result, **receipt})
    return rc
