#!/usr/bin/env python3
"""Standalone, zero-install (<=5 min) runtime smoke-test for copilot-extensions hosts.

Run directly in-place from any local checkout with Python 3.9+ (stdlib-only; no
package installation, venv, or working ``worktree-manager`` required):

    python3 tools/runtime_smoke_test.py [--project NAME] [--ssh ALIAS] [--json]

With ``--ssh <alias>``, streams this script and its sibling probes module over
stdin to remote ``python3 -`` so no remote checkout or installation is needed.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import platform
import shlex
import shutil
import socket
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _runtime_smoke_test_probes as _probes  # noqa: E402
import _runtime_smoke_test_proc as _proc  # noqa: E402
from _runtime_smoke_test_probes import (  # noqa: E402
    SCHEMA,
    SUITE_COMMANDS,
    TRACEBACK_MARKERS,
    VERSION,
    CheckResult,
    _NO_MUX_SERVER_MARKERS,
    analyze_picker_captures,
    check_aliases_and_contexts,
    check_bridge_and_live_sessions,
    check_dispatch_and_handoff,
    check_promoted_overlay,
    check_services_and_convergence,
    check_vault_continuity,
    detect_version_drift,
    discover_default_project,
    discover_expected_suite_commands,
    extract_json,
    home_dir,
    is_project_knowledge_only,
    list_local_wt_mux_sessions,
    remaining_budget,
    resolve_anchor,
    run_cmd,
    validate_doctor_report,
)

__all__ = [
    "SCHEMA",
    "SUITE_COMMANDS",
    "VERSION",
    "CheckResult",
    "analyze_picker_captures",
    "build_parser",
    "build_remote_ssh_command",
    "build_remote_stream_bootstrap",
    "check_aliases_and_contexts",
    "check_bridge_and_live_sessions",
    "check_dispatch_and_handoff",
    "check_launch_and_resume_probe",
    "check_picker_tui_probe",
    "check_promoted_overlay",
    "check_services_and_convergence",
    "check_vault_continuity",
    "detect_version_drift",
    "discover_default_project",
    "discover_expected_suite_commands",
    "is_project_knowledge_only",
    "list_local_wt_mux_sessions",
    "main",
    "run_cmd",
    "run_smoke_test",
    "validate_doctor_report",
]

_CLEANUP_RESERVE_SECONDS = 3.0


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _inspect_pane_state(
    mux: str,
    socket_name: str,
    target: str,
    *,
    env: Mapping[str, str],
    deadline: float,
    win_job: _proc._WindowsProbeJob | None = None,
) -> tuple[bool | None, int | None, str | None]:
    """Query ``#{pane_dead} #{pane_dead_status}`` fail-closed."""
    budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
    if budget is None:
        return None, None, "budget exceeded inspecting pane state"
    rc, out, err, err_msg = run_cmd(
        [mux, "-L", socket_name, "display-message", "-t", target, "-p", "#{pane_dead} #{pane_dead_status}"],
        env=env,
        timeout=budget,
        win_job=win_job,
    )
    if err_msg is not None or rc != 0:
        return None, None, f"display-message failed: {err_msg or (err or out).strip()[:160]}"
    parts = out.strip().split()
    if not parts or parts[0] not in {"0", "1"}:
        return None, None, f"unparseable pane_dead observation: {out.strip()!r}"
    pane_dead = parts[0] == "1"
    if not pane_dead:
        return False, None, None
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        return True, None, f"pane exited with unparseable status: {out.strip()!r}"
    return True, int(parts[1]), None


def _cleanup_disposable_mux(
    mux: str,
    socket_name: str,
    session_name: str,
    *,
    env: Mapping[str, str],
    win_job: _proc._WindowsProbeJob | None = None,
) -> tuple[bool, str | None]:
    """Terminate only the probe-owned disposable mux session and confirm cleanup."""
    rc, out, err, err_msg = run_cmd(
        [mux, "-L", socket_name, "kill-session", "-t", session_name],
        env=env,
        timeout=5.0,
        win_job=win_job,
    )
    if err_msg is None and rc == 0:
        return True, None
    combined = f"{err}\n{out}".lower()
    if err_msg is None and any(marker in combined for marker in _NO_MUX_SERVER_MARKERS):
        return True, None
    detail = err_msg or (err or out).strip()[:160] or f"rc={rc}"
    return False, detail


def _apply_cleanup_status(
    result: CheckResult,
    *,
    started: bool,
    mux: str,
    socket_name: str,
    session_name: str,
    env: Mapping[str, str],
    win_job: _proc._WindowsProbeJob | None = None,
) -> CheckResult:
    if not started:
        return result
    ok, err = _cleanup_disposable_mux(mux, socket_name, session_name, env=env, win_job=win_job)
    details = dict(result.details)
    details["cleanup_ok"] = ok
    details["cleanup_socket"] = socket_name
    details["cleanup_session"] = session_name
    if not ok:
        details["cleanup_error"] = err
        msg = (
            f"disposable mux cleanup unconfirmed for socket={socket_name} "
            f"session={session_name}: {err}"
        )
        summary = msg if result.status == "pass" else f"{result.summary}; {msg}"
        return CheckResult(result.name, "fail", result.duration_seconds, summary, details)
    return CheckResult(result.name, result.status, result.duration_seconds, result.summary, details)


def _is_pending_seed_plan(
    plan: Mapping[str, Any],
    launch_spec: Mapping[str, Any],
    raw_cmd: Sequence[str],
) -> tuple[bool, str | None]:
    """Return True when a resolve plan would deliver/consume a staged prompt seed."""
    seed_id = launch_spec.get("seed_id") or plan.get("seed_id")
    seed_label = str(seed_id) if seed_id else None
    if bool(launch_spec.get("seed_pending")) or bool(plan.get("seed_pending")):
        return True, seed_label
    if any("launch_seed_exec" in tok for tok in raw_cmd):
        wrapper_args = list(raw_cmd)
        if "--" in wrapper_args:
            wrapper_args = wrapper_args[: wrapper_args.index("--")]
        has_admission_only = "--admission-only" in wrapper_args
        has_seed_delivery = any(
            tok in {"--seed-id", "--seed-file"} or tok.startswith(("--seed-id=", "--seed-file="))
            for tok in wrapper_args
        )
        if has_seed_delivery or not has_admission_only:
            return True, seed_label or "launch_seed_exec"
    return False, None


def check_picker_tui_probe(
    *,
    env: Mapping[str, str],
    project: str | None,
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if expected_commands is not None and "worktree-manager" not in expected_commands:
        return CheckResult(
            "picker_tui_probe",
            "skip",
            time.monotonic() - t0,
            "worktree-manager not installed in this footprint",
        )
    if remaining_budget(deadline, cap=1.0, reserve=_CLEANUP_RESERVE_SECONDS) is None:
        return CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded")
    wm = shutil.which("worktree-manager", path=env.get("PATH"))
    if not wm:
        return CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "worktree-manager not on PATH")
    mux = shutil.which("psmux" if os.name == "nt" else "tmux", path=env.get("PATH"))
    if not mux:
        return CheckResult("picker_tui_probe", "skip", time.monotonic() - t0, "tmux/psmux not installed")

    socket_name = f"ce-smoke-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    keepalive_session = "picker-keepalive"
    picker_window = "picker"
    picker_target = f"{keepalive_session}:{picker_window}"
    launch_argv = [wm, "--project", project] if project else [wm]
    captures: list[str] = []
    started = False
    probe_env = dict(env)
    # Strip agent-session marker so worktree-manager's interactive TUI guard
    # allows the disposable probe mux even when invoked from an agent session.
    probe_env.pop("COPILOT_AGENT_SESSION_ID", None)

    with contextlib.ExitStack() as stack:
        probe_job: _proc._WindowsProbeJob | None = None
        if os.name == "nt":
            probe_env["PSMUX_DATA_DIR"] = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="ce-smoke-psmux-")
            )
            probe_env["COPILOT_DRIVER_PSMUX_NAMESPACE"] = socket_name
            probe_job = _proc._WindowsProbeJob()
            stack.callback(probe_job.close)

        result: CheckResult | None = None
        try:
            start_budget = remaining_budget(deadline, cap=10.0, reserve=_CLEANUP_RESERVE_SECONDS)
            if start_budget is None:
                result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded")
            else:
                # Mark cleanup-eligible before invoking new-session so a client timeout after
                # cold-starting a detached server still triggers scoped kill-session cleanup.
                started = True
                rc_k, _ok, err_k, err_msg_k = run_cmd(
                    [mux, "-L", socket_name, "new-session", "-d", "-s", keepalive_session, "-x", "140", "-y", "40", "sleep", "60"],
                    env=probe_env,
                    timeout=start_budget,
                    win_job=probe_job,
                )
                if err_msg_k is not None or rc_k != 0:
                    result = CheckResult(
                        "picker_tui_probe",
                        "fail",
                        time.monotonic() - t0,
                        f"failed to start disposable mux for Picker: {err_msg_k or err_k.strip()[:160]}",
                    )

            if result is None:
                opt_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                if opt_budget is None:
                    result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded")
                else:
                    run_cmd(
                        [mux, "-L", socket_name, "set-option", "-g", "remain-on-exit", "on"],
                        env=probe_env,
                        timeout=opt_budget,
                        win_job=probe_job,
                    )

            if result is None:
                win_budget = remaining_budget(deadline, cap=10.0, reserve=_CLEANUP_RESERVE_SECONDS)
                if win_budget is None:
                    result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded")
                else:
                    rc, _out, err, err_msg = run_cmd(
                        [mux, "-L", socket_name, "new-window", "-t", keepalive_session, "-n", picker_window, *launch_argv],
                        env=probe_env,
                        timeout=win_budget,
                        win_job=probe_job,
                    )
                    if err_msg is not None or rc != 0:
                        result = CheckResult(
                            "picker_tui_probe",
                            "fail",
                            time.monotonic() - t0,
                            f"failed to launch Picker in disposable mux: {err_msg or err.strip()[:160]}",
                        )

            if result is None:
                initial = ""
                wait_end = min(deadline - _CLEANUP_RESERVE_SECONDS, time.monotonic() + 8.0)
                while time.monotonic() < wait_end:
                    time.sleep(min(0.75, max(0.1, wait_end - time.monotonic())))
                    cap_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                    if cap_budget is None:
                        result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded")
                        break
                    rc_c, out_c, _e, err_c = run_cmd(
                        [mux, "-L", socket_name, "capture-pane", "-t", picker_target, "-p"],
                        env=probe_env,
                        timeout=cap_budget,
                        win_job=probe_job,
                    )
                    if err_c is None and rc_c == 0 and out_c.strip():
                        initial = out_c
                        if len(out_c.strip().splitlines()) >= 4:
                            break
                if result is None and not initial:
                    result = CheckResult(
                        "picker_tui_probe", "fail", time.monotonic() - t0, "Picker produced no initial screen",
                    )
                elif result is None:
                    captures.append(initial)

            if result is None:
                dead, dead_rc, state_err = _inspect_pane_state(
                    mux, socket_name, picker_target, env=probe_env, deadline=deadline, win_job=probe_job,
                )
                if state_err is not None:
                    result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, state_err)
                elif dead:
                    result = CheckResult(
                        "picker_tui_probe",
                        "fail",
                        time.monotonic() - t0,
                        f"Picker exited prematurely before pivot navigation (rc={dead_rc})",
                    )

            if result is None:
                for key in ("Right", "Right", "Down", "Left"):
                    send_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                    if send_budget is None:
                        result = CheckResult(
                            "picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded during pivots",
                        )
                        break
                    rc_s, _os, err_s, err_msg_s = run_cmd(
                        [mux, "-L", socket_name, "send-keys", "-t", picker_target, key],
                        env=probe_env,
                        timeout=send_budget,
                        win_job=probe_job,
                    )
                    if err_msg_s is not None or rc_s != 0:
                        result = CheckResult(
                            "picker_tui_probe",
                            "fail",
                            time.monotonic() - t0,
                            f"Picker send-keys {key!r} failed: {err_msg_s or err_s.strip()[:160]}",
                        )
                        break
                    pause = remaining_budget(deadline, cap=0.8, reserve=_CLEANUP_RESERVE_SECONDS)
                    if pause is None:
                        result = CheckResult(
                            "picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded during pivots",
                        )
                        break
                    time.sleep(pause)
                    dead, dead_rc, state_err = _inspect_pane_state(
                        mux, socket_name, picker_target, env=probe_env, deadline=deadline, win_job=probe_job,
                    )
                    if state_err is not None:
                        result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, state_err)
                        break
                    if dead:
                        result = CheckResult(
                            "picker_tui_probe",
                            "fail",
                            time.monotonic() - t0,
                            f"Picker crashed during pivot {key!r} (rc={dead_rc})",
                        )
                        break
                    cap_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                    if cap_budget is None:
                        result = CheckResult(
                            "picker_tui_probe", "fail", time.monotonic() - t0, "budget exceeded during pivots",
                        )
                        break
                    rc_c, out_c, err_c_text, err_c = run_cmd(
                        [mux, "-L", socket_name, "capture-pane", "-t", picker_target, "-p"],
                        env=probe_env,
                        timeout=cap_budget,
                        win_job=probe_job,
                    )
                    if err_c is not None or rc_c != 0 or not out_c.strip():
                        result = CheckResult(
                            "picker_tui_probe",
                            "fail",
                            time.monotonic() - t0,
                            f"Picker capture-pane failed after {key!r}: {err_c or err_c_text.strip()[:160] or 'empty screen'}",
                        )
                        break
                    captures.append(out_c)

            if result is None:
                quit_budget = remaining_budget(deadline, cap=3.0)
                if quit_budget is not None:
                    run_cmd(
                        [mux, "-L", socket_name, "send-keys", "-t", picker_target, "q"],
                        env=probe_env,
                        timeout=quit_budget,
                        win_job=probe_job,
                    )
                status, summary, details = analyze_picker_captures(captures)
                result = CheckResult("picker_tui_probe", status, time.monotonic() - t0, summary, details)
        finally:
            if result is None:
                result = CheckResult("picker_tui_probe", "fail", time.monotonic() - t0, "picker probe aborted")
            result = _apply_cleanup_status(
                result,
                started=started,
                mux=mux,
                socket_name=socket_name,
                session_name=keepalive_session,
                env=probe_env,
                win_job=probe_job,
            )
        return result


def check_launch_and_resume_probe(
    *,
    env: Mapping[str, str],
    project: str | None,
    include_resume: bool,
    resume_worktree: str | None,
    deadline: float,
    expected_commands: Sequence[str] | None = None,
) -> CheckResult:
    t0 = time.monotonic()
    if expected_commands is not None and "agent-worktrees" not in expected_commands:
        return CheckResult(
            "launch_and_resume_probe",
            "skip",
            time.monotonic() - t0,
            "agent-worktrees not installed in this footprint",
        )
    reserve = _CLEANUP_RESERVE_SECONDS if include_resume else 0.0
    if remaining_budget(deadline, cap=1.0, reserve=reserve) is None:
        return CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded")
    aw = shutil.which("agent-worktrees", path=env.get("PATH"))
    if not aw:
        return CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "agent-worktrees not on PATH")
    anchor = resolve_anchor(env, project, deadline=deadline)
    if anchor is None and not resume_worktree:
        return CheckResult(
            "launch_and_resume_probe",
            "skip",
            time.monotonic() - t0,
            "no adopted project anchor resolved (pass --project <name> to verify launch-plan resolution)",
        )
    target_cwd = anchor if anchor is not None else Path.cwd()

    resolve_argv = [aw, "resolve", "--dry-run", "--json", "--no-mux"]
    if resume_worktree:
        resolve_argv.extend(["--worktree-id", resume_worktree])
    else:
        resolve_argv.append("--base")

    res_budget = remaining_budget(deadline, cap=25.0, reserve=reserve)
    if res_budget is None:
        return CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded")
    rc, out, err, err_msg = run_cmd(resolve_argv, cwd=target_cwd, env=env, timeout=res_budget)
    plan = extract_json(out) if err_msg is None and rc == 0 else None
    if not isinstance(plan, dict):
        return CheckResult(
            "launch_and_resume_probe",
            "fail",
            time.monotonic() - t0,
            f"agent-worktrees resolve --dry-run failed: {(err_msg or err or out).strip()[:180]}",
        )

    raw_launch = plan.get("launch")
    launch_spec: dict[str, Any] = raw_launch if isinstance(raw_launch, dict) else plan
    details: dict[str, Any] = {
        "resolve_ok": True,
        "resolved_keys": sorted(launch_spec.keys())[:15],
        "resume_probe_ran": False,
    }
    if not include_resume:
        return CheckResult(
            "launch_and_resume_probe",
            "pass",
            time.monotonic() - t0,
            "launch-plan dry-run resolved cleanly (pass --include-resume for live prompt-free resume probe)",
            details,
        )

    mux = shutil.which("psmux" if os.name == "nt" else "tmux", path=env.get("PATH"))
    copilot_bin = shutil.which("copilot", path=env.get("PATH"))
    if not mux or not copilot_bin:
        return CheckResult(
            "launch_and_resume_probe",
            "warn",
            time.monotonic() - t0,
            "launch-plan ok, but tmux/psmux or copilot unavailable for live resume probe",
            details,
        )

    probe_env = dict(env)
    probe_cwd = target_cwd
    if resume_worktree:
        raw_cmd = launch_spec.get("cmd")
        if not isinstance(raw_cmd, list) or not raw_cmd or not all(isinstance(p, str) for p in raw_cmd):
            return CheckResult(
                "launch_and_resume_probe",
                "fail",
                time.monotonic() - t0,
                "agent-worktrees resolve did not return a valid 'cmd' list for --resume-worktree",
                details,
            )
        has_pending_seed, seed_id = _is_pending_seed_plan(plan, launch_spec, raw_cmd)
        if has_pending_seed:
            details["refused_seed_pending"] = True
            details["seed_id"] = seed_id
            return CheckResult(
                "launch_and_resume_probe",
                "warn",
                time.monotonic() - t0,
                "refused live resume probe: target worktree has a pending staged seed (seed_pending=true); staged intent left untouched",
                details,
            )
        probe_cmd = list(raw_cmd)
        raw_dir = launch_spec.get("work_dir")
        if isinstance(raw_dir, str) and Path(raw_dir).is_dir():
            probe_cwd = Path(raw_dir)
        raw_env = launch_spec.get("env")
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                if isinstance(k, str) and isinstance(v, str):
                    probe_env[k] = v
    else:
        probe_cmd = [copilot_bin, "--version"]

    socket_name = f"ce-smoke-resume-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    keepalive_session = "smoke-keepalive"
    probe_window = "probe"
    probe_target = f"{keepalive_session}:{probe_window}"
    started = False

    with contextlib.ExitStack() as stack:
        probe_job: _proc._WindowsProbeJob | None = None
        if os.name == "nt":
            probe_env["PSMUX_DATA_DIR"] = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="ce-smoke-psmux-")
            )
            probe_env["COPILOT_DRIVER_PSMUX_NAMESPACE"] = socket_name
            probe_job = _proc._WindowsProbeJob()
            stack.callback(probe_job.close)

        result: CheckResult | None = None
        try:
            start_budget = remaining_budget(deadline, cap=10.0, reserve=_CLEANUP_RESERVE_SECONDS)
            if start_budget is None:
                result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded", details)
            else:
                started = True
                rc_k, _ok, err_k, err_msg_k = run_cmd(
                    [mux, "-L", socket_name, "new-session", "-d", "-s", keepalive_session, "sleep", "60"],
                    env=probe_env,
                    timeout=start_budget,
                    win_job=probe_job,
                )
                if err_msg_k is not None or rc_k != 0:
                    result = CheckResult(
                        "launch_and_resume_probe",
                        "fail",
                        time.monotonic() - t0,
                        f"disposable resume mux server failed to start: {err_msg_k or err_k.strip()[:160]}",
                        details,
                    )

            if result is None:
                opt_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                if opt_budget is None:
                    result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded", details)
                else:
                    run_cmd(
                        [mux, "-L", socket_name, "set-option", "-g", "remain-on-exit", "on"],
                        env=probe_env,
                        timeout=opt_budget,
                        win_job=probe_job,
                    )

            if result is None:
                win_budget = remaining_budget(deadline, cap=10.0, reserve=_CLEANUP_RESERVE_SECONDS)
                if win_budget is None:
                    result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded", details)
                else:
                    rc_m, _o, err_m, err_msg_m = run_cmd(
                        [mux, "-L", socket_name, "new-window", "-t", keepalive_session, "-n", probe_window, "-c", str(probe_cwd), *probe_cmd],
                        env=probe_env,
                        timeout=win_budget,
                        win_job=probe_job,
                    )
                    if err_msg_m is not None or rc_m != 0:
                        result = CheckResult(
                            "launch_and_resume_probe",
                            "fail",
                            time.monotonic() - t0,
                            f"disposable resume mux probe window failed to start: {err_msg_m or err_m.strip()[:160]}",
                            details,
                        )

            if result is None:
                wait_budget = remaining_budget(deadline, cap=4.0, reserve=_CLEANUP_RESERVE_SECONDS)
                if wait_budget is None:
                    result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded", details)
                else:
                    time.sleep(wait_budget)

            if result is None:
                pane_dead, pane_exit_code, state_err = _inspect_pane_state(
                    mux, socket_name, probe_target, env=probe_env, deadline=deadline, win_job=probe_job,
                )
                details["resume_probe_ran"] = True
                if state_err is not None or pane_dead is None:
                    result = CheckResult(
                        "launch_and_resume_probe",
                        "fail",
                        time.monotonic() - t0,
                        state_err or "resume probe pane state unavailable",
                        details,
                    )
                else:
                    cap_budget = remaining_budget(deadline, cap=5.0, reserve=_CLEANUP_RESERVE_SECONDS)
                    if cap_budget is None:
                        result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "budget exceeded", details)
                    else:
                        rc_c, out_c, err_c_text, err_c = run_cmd(
                            [mux, "-L", socket_name, "capture-pane", "-t", probe_target, "-p"],
                            env=probe_env,
                            timeout=cap_budget,
                            win_job=probe_job,
                        )
                        if err_c is not None or rc_c != 0:
                            result = CheckResult(
                                "launch_and_resume_probe",
                                "fail",
                                time.monotonic() - t0,
                                f"resume probe capture-pane failed: {err_c or err_c_text.strip()[:160]}",
                                details,
                            )
                        else:
                            details["pane_dead"] = pane_dead
                            details["pane_exit_code"] = pane_exit_code
                            lines = [line for line in out_c.splitlines() if line.strip()]
                            details["capture_lines"] = len(lines)
                            if pane_dead and pane_exit_code != 0:
                                result = CheckResult(
                                    "launch_and_resume_probe",
                                    "fail",
                                    time.monotonic() - t0,
                                    f"resume probe exited non-zero (rc={pane_exit_code})",
                                    details,
                                )
                            else:
                                hit_marker = next((m for m in TRACEBACK_MARKERS if m in out_c), None)
                                if hit_marker is not None:
                                    result = CheckResult(
                                        "launch_and_resume_probe",
                                        "fail",
                                        time.monotonic() - t0,
                                        f"resume probe hit crash marker: {hit_marker}",
                                        details,
                                    )
                                elif not lines:
                                    result = CheckResult(
                                        "launch_and_resume_probe",
                                        "fail",
                                        time.monotonic() - t0,
                                        "resume probe produced empty output",
                                        details,
                                    )
                                else:
                                    result = CheckResult(
                                        "launch_and_resume_probe",
                                        "pass",
                                        time.monotonic() - t0,
                                        f"launch-plan and prompt-free disposable mux probe passed ({len(lines)} line(s))",
                                        details,
                                    )
        finally:
            if result is None:
                result = CheckResult("launch_and_resume_probe", "fail", time.monotonic() - t0, "resume probe aborted", details)
            result = _apply_cleanup_status(
                result,
                started=started,
                mux=mux,
                socket_name=socket_name,
                session_name=keepalive_session,
                env=probe_env,
                win_job=probe_job,
            )
        return result


def summarize_overall(checks: Sequence[CheckResult]) -> str:
    statuses = {c.status for c in checks}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "pass"


def run_smoke_test(args: argparse.Namespace, *, env: Mapping[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    run_env = dict(os.environ if env is None else env)
    started_at = _utc_now()
    t0 = time.monotonic()
    budget_seconds = min(300.0, float(args.timeout))
    deadline = t0 + budget_seconds
    home = home_dir(run_env)
    project: str | None = args.project if args.project else discover_default_project(home)
    worktree_cwd = Path(args.worktree_cwd) if args.worktree_cwd else Path.cwd()

    expected_suite = discover_expected_suite_commands(home, run_env)
    anchor = resolve_anchor(run_env, project, deadline=deadline)
    knowledge_only = is_project_knowledge_only(anchor)

    commands = list(expected_suite) if expected_suite else list(SUITE_COMMANDS)
    if project and project not in commands and not knowledge_only:
        commands.append(project)
    for extra in args.extra_commands:
        if extra and extra not in commands:
            commands.append(extra)

    checks: list[CheckResult] = [
        check_aliases_and_contexts(
            env=run_env,
            project=project,
            commands=commands,
            worktree_cwd=worktree_cwd,
            deadline=deadline,
            knowledge_only_project=knowledge_only,
        ),
        check_services_and_convergence(
            env=run_env,
            drift_grace_seconds=float(args.drift_grace_seconds),
            deadline=deadline,
            expected_commands=expected_suite,
        ),
        check_vault_continuity(env=run_env, deadline=deadline, expected_commands=expected_suite),
        check_dispatch_and_handoff(
            env=run_env,
            project=project,
            deadline=deadline,
            expected_commands=expected_suite,
        ),
        check_bridge_and_live_sessions(
            env=run_env,
            project=project,
            deadline=deadline,
            expected_commands=expected_suite,
        ),
    ]
    if args.skip_tui:
        checks.append(CheckResult("picker_tui_probe", "skip", 0.0, "skipped via --skip-tui"))
    else:
        checks.append(
            check_picker_tui_probe(
                env=run_env,
                project=project,
                deadline=deadline,
                expected_commands=expected_suite,
            )
        )

    checks.append(
        check_launch_and_resume_probe(
            env=run_env,
            project=project,
            include_resume=bool(args.include_resume),
            resume_worktree=args.resume_worktree,
            deadline=deadline,
            expected_commands=expected_suite,
        )
    )

    elapsed = time.monotonic() - t0
    if time.monotonic() > deadline:
        checks.append(
            CheckResult(
                "overall_deadline",
                "fail",
                elapsed,
                f"overall budget exceeded ({elapsed:.1f}s > {budget_seconds:.1f}s)",
            )
        )

    overall = summarize_overall(checks)
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "version": VERSION,
        "host": socket.gethostname(),
        "platform": platform.system().lower(),
        "project": project,
        "started_at": started_at,
        "finished_at": _utc_now(),
        "duration_seconds": round(elapsed, 3),
        "overall": overall,
        "checks": [c.to_dict() for c in checks],
    }
    if overall == "fail" or (overall == "warn" and args.strict_warnings):
        return 1, payload
    return 0, payload


def build_remote_ssh_command(args: argparse.Namespace) -> tuple[list[str], str]:
    """Build safe ``ssh`` argv and shell-quoted remote ``python3 -`` streaming command."""
    target = str(args.ssh or "").strip()
    if not target or target.startswith("-"):
        raise ValueError(f"Invalid SSH alias (must not be empty or start with '-'): {target!r}")
    remote_args = [
        "--json",
        "--timeout", str(args.timeout),
        "--drift-grace-seconds", str(args.drift_grace_seconds),
    ]
    if args.project:
        remote_args.extend(["--project", args.project])
    if args.worktree_cwd:
        remote_args.extend(["--worktree-cwd", args.worktree_cwd])
    for extra in args.extra_commands:
        remote_args.extend(["--extra-command", extra])
    if args.skip_tui:
        remote_args.append("--skip-tui")
    if args.include_resume:
        remote_args.append("--include-resume")
    if args.resume_worktree:
        remote_args.extend(["--resume-worktree", args.resume_worktree])
    if args.strict_warnings:
        remote_args.append("--strict-warnings")

    remote_cmd = (
        'export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin${PATH:+:$PATH}"; '
        + shlex.join(["python3", "-", *remote_args])
    )
    ssh_argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--", target, remote_cmd]
    return ssh_argv, remote_cmd


def build_remote_stream_bootstrap() -> str:
    """Bundle all stdlib smoke-test modules into a self-contained script for ``python3 -`` over SSH."""
    proc_path = Path(_proc.__file__ or (_TOOLS_DIR / "_runtime_smoke_test_proc.py"))
    probes_path = Path(_probes.__file__ or (_TOOLS_DIR / "_runtime_smoke_test_probes.py"))
    proc_b64 = base64.b64encode(proc_path.read_bytes()).decode("ascii")
    probes_b64 = base64.b64encode(probes_path.read_bytes()).decode("ascii")
    cli_b64 = base64.b64encode(Path(__file__).read_bytes()).decode("ascii")
    return (
        "import base64, pathlib, sys, tempfile\n"
        f"_u = base64.b64decode({proc_b64!r})\n"
        f"_p = base64.b64decode({probes_b64!r})\n"
        f"_c = base64.b64decode({cli_b64!r})\n"
        "with tempfile.TemporaryDirectory(prefix='ce-smoke-remote-') as _d:\n"
        "    _root = pathlib.Path(_d)\n"
        "    (_root / '_runtime_smoke_test_proc.py').write_bytes(_u)\n"
        "    (_root / '_runtime_smoke_test_probes.py').write_bytes(_p)\n"
        "    (_root / 'runtime_smoke_test.py').write_bytes(_c)\n"
        "    sys.path.insert(0, str(_root))\n"
        "    import runtime_smoke_test as _m\n"
        "    raise SystemExit(_m.main(sys.argv[1:]))\n"
    )


def _run_remote_ssh(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    try:
        ssh_argv, _ = build_remote_ssh_command(args)
    except ValueError as exc:
        return 1, {
            "schema": SCHEMA,
            "version": VERSION,
            "ssh_target": args.ssh,
            "overall": "fail",
            "error": str(exc),
            "checks": [],
        }
    bootstrap = build_remote_stream_bootstrap()
    rc, out, err, err_msg = run_cmd(
        ssh_argv,
        timeout=min(320.0, float(args.timeout) + 20.0),
        stdin_text=bootstrap,
    )
    parsed = extract_json(out) if err_msg is None else None
    if isinstance(parsed, dict) and parsed.get("schema") == SCHEMA:
        parsed["ssh_target"] = args.ssh
        return (rc if rc is not None else 1), parsed
    return 1, {
        "schema": SCHEMA,
        "version": VERSION,
        "ssh_target": args.ssh,
        "overall": "fail",
        "error": err_msg or (err or out).strip()[:400],
        "checks": [],
    }


def _print_human(payload: dict[str, Any]) -> None:
    target = payload.get("ssh_target") or payload.get("host", "local")
    print(f"Runtime Smoke-Test [{target}] -- overall={payload.get('overall')} ({payload.get('duration_seconds', 0)}s)")
    if payload.get("error"):
        print(f"  ERROR: {payload['error']}")
    for check in payload.get("checks", []):
        tag = str(check.get("status", "")).upper().ljust(4)
        print(f"  [{tag}] {check.get('name'):<26} ({check.get('duration_seconds')}s) {check.get('summary')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", help="Adopted project name (default: first registered project, if any)")
    parser.add_argument(
        "--extra-command",
        action="append",
        dest="extra_commands",
        default=[],
        metavar="CMD",
        help="Additional CLI alias to verify across contexts (repeatable)",
    )
    parser.add_argument("--ssh", help="Stream and execute remotely over an SSH alias (no remote install required)")
    parser.add_argument("--worktree-cwd", help="Optional worktree path for alias context checks")
    parser.add_argument("--timeout", type=float, default=240.0, help="Overall wall-time budget in seconds (max 300)")
    parser.add_argument(
        "--drift-grace-seconds",
        type=float,
        default=900.0,
        help="Grace period after current-version update before flagging stale daemons (default: 900s)",
    )
    parser.add_argument("--skip-tui", action="store_true", help="Skip the disposable-Mux Picker TUI probe")
    parser.add_argument(
        "--include-resume",
        action="store_true",
        help="Run a prompt-free disposable-Mux launch/resume probe in addition to dry-run launch-plan resolution",
    )
    parser.add_argument("--resume-worktree", help="Explicit idle worktree ID for launch/resume probe")
    parser.add_argument("--strict-warnings", action="store_true", help="Exit 1 when overall status is warn")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON only")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.ssh:
        rc, payload = _run_remote_ssh(args)
    else:
        rc, payload = run_smoke_test(args)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        _print_human(payload)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
