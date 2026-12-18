"""Additive ordinary-embodiment receipts; native restart keeps its own contract."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from typing import Any

from yaml import YAMLError

from . import activity, checkout_hydration_auto, output, session_liveness, sessions, tracking
from . import config as cfg

_LAUNCH_LOG_TAIL_BYTES = 64 * 1024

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


def _launch_exit(worktree: str, launch_id: str) -> int | None:
    try:
        with activity.log_path().open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - _LAUNCH_LOG_TAIL_BYTES)
            stream.seek(start)
            data = stream.read(end - start)
    except (OSError, ValueError):
        return None
    if start:
        data = data.partition(b"\n")[2]
    key = launch_id.encode("ascii")
    exits = []
    for line in data.split(b"\n")[:-1]:
        if key not in line:
            continue
        try:
            row = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if isinstance(row, dict) and (
            row.get("event"), row.get("source"), row.get("worktree_id"), row.get("launch_id")
        ) == ("pane_exited", "launcher", worktree, launch_id):
            exits.append(row.get("exit_code"))
    if len(exits) != 1:
        return None
    raw = exits[0]
    if isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,10}", raw):
        raw = int(raw)
    if type(raw) is int and raw != 0 and -(2**31) <= raw < 2**32:
        return raw
    return None


def launch_environment(target: dict[str, Any], env: dict[str, str]) -> dict[str, str]:
    if not (launch_id := target.get("launch_exit_observation_id")):
        return env
    return {**env, "WORKTREE_LAUNCH_ID": launch_id}


def run(args: argparse.Namespace, operation: Callable[[dict[str, Any]], int]) -> int:
    timeout = getattr(args, "wait_session_timeout", 0.0) or 0.0
    if not math.isfinite(timeout) or timeout < 0:
        return output._json_error("--wait-session-timeout must be finite and nonnegative", 2)
    launch_id = uuid.uuid4().hex if timeout and not getattr(args, "anchor", False) else None
    target: dict[str, Any] = {"launch_exit_observation_id": launch_id} if launch_id else {}
    with output.capture_json_output() as captured, output.stdout_to_stderr():
        # Common entry: a dehydrated target is recreated before any policy or CWD use.
        if (refused := checkout_hydration_auto.embody_error(args)) is not None:
            rc = checkout_hydration_auto.json_refusal(refused)
        else:
            rc = operation(target)
    result = json.loads(captured.getvalue())
    target.pop("launch_exit_observation_id", None)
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
    receipt: dict[str, Any] = {"embody_receipt": {"schema": "agent-worktrees.embody", "version": 1,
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
        next_exit_read = 0.0
        while True:
            if not waiting or time.monotonic() < deadline:
                observation = _observe(result, bindings)
                if not waiting or time.monotonic() < deadline or not observation["session_verified"]:
                    receipt.update(observation)
                if receipt["session_verified"]:
                    if waiting:
                        receipt["session_wait"] = "confirmed"
                    break
            remaining = deadline - time.monotonic()
            if (
                waiting and action in {"resume", "create"}
                and launch_id and result.get("worktree_id") and not result.get("anchor")
                and (remaining <= 0 or time.monotonic() >= next_exit_read)
            ):
                code = _launch_exit(result["worktree_id"], launch_id)
                next_exit_read = time.monotonic() + 1.0
                if code is not None:
                    path = str(activity.log_path())
                    receipt.update(
                        state="launch-failed", session_wait="exited",
                        session_reason="launch-exited", exit_code=code, launch_log_path=path,
                    )
                    result.update(ok=False, error=f"Launch exited with code {code}. See {path}.")
                    rc = code if 1 <= code <= 255 else 4
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.3, remaining))
        if waiting and not rc and not receipt["session_verified"]:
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
