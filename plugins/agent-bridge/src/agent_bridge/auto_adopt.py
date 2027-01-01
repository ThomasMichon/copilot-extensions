"""Bridge service-owned automatic graceful adoption watcher and launcher.

Install publication (writing a complete slot, ``install-success.json``, and
``current-version``) remains independent of live serving cutover. The active
primary Bridge daemon periodically checks whether a distinct, strictly valid
successor slot is selected and, when all fail-closed safety gates pass,
launches that selected slot's own Python detached to run Bridge's guarded
``deploy --reconcile-serving`` cutover pinned to the observed selection and
incumbent identity.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .auto_adopt_gates import (
    AutoAdoptEvaluation,
    AutoAdoptPlan,
    _pid_alive,
    check_auto_adopt_selection_fast,
    evaluate_auto_adopt_candidate,
    is_valid_request_path,
    peek_selected_version,
    read_auto_adopt_request,
    read_last_auto_adopt_outcome,
    revalidate_auto_adopt_request,
    sanitize_auto_adopt_reason,
    write_auto_adopt_outcome,
    write_auto_adopt_request,
)
from .elevated import is_subdaemon
from .install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .loop_governance import LoopGovernance

__all__ = [
    "AutoAdoptEvaluation",
    "AutoAdoptPlan",
    "AutoAdoptSettings",
    "PreSpawnError",
    "_pid_alive",
    "arm_auto_adopt",
    "auto_adopt_settings",
    "check_auto_adopt_selection_fast",
    "compute_backoff_delay",
    "default_auto_adopt_status",
    "evaluate_auto_adopt_candidate",
    "is_valid_request_path",
    "read_auto_adopt_request",
    "read_last_auto_adopt_outcome",
    "revalidate_auto_adopt_request",
    "run_auto_adopt_loop",
    "sanitize_auto_adopt_reason",
    "snapshot_auto_adopt_status",
    "spawn_auto_adopt_reconcile",
    "write_auto_adopt_outcome",
    "write_auto_adopt_request",
]

log = logging.getLogger("agent-bridge")

_AUTO_ADOPT_ENV = "AGENT_BRIDGE_AUTO_ADOPT"
_INITIAL_DELAY_ENV = "AGENT_BRIDGE_AUTO_ADOPT_INITIAL_DELAY_SECONDS"
_POLL_ENV = "AGENT_BRIDGE_AUTO_ADOPT_POLL_SECONDS"
_HEALTH_TIMEOUT_ENV = "AGENT_BRIDGE_AUTO_ADOPT_HEALTH_TIMEOUT_SECONDS"
_DRAIN_TIMEOUT_ENV = "AGENT_BRIDGE_AUTO_ADOPT_DRAIN_TIMEOUT_SECONDS"
_BACKOFF_BASE_ENV = "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_BASE_SECONDS"
_BACKOFF_MAX_ENV = "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_MAX_SECONDS"

_FALSY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SCRUBBED_PYTHON_ENV = frozenset({
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "__PYVENV_LAUNCHER__",
})
_MAX_BACKOFF_EXPONENT = 30


@dataclass(frozen=True)
class AutoAdoptSettings:
    enabled: bool
    initial_delay_seconds: float
    poll_seconds: float
    health_timeout_seconds: float
    drain_timeout_seconds: float
    backoff_base_seconds: float
    backoff_max_seconds: float


class PreSpawnError(RuntimeError):
    """Error raised before child process creation was attempted."""

    process_created = False


def _env_float(
    name: str, default: float, *, minimum: float, maximum: float | None = None,
) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def auto_adopt_settings() -> AutoAdoptSettings:
    raw_enabled = os.environ.get(_AUTO_ADOPT_ENV, "").strip().lower()
    if is_subdaemon():
        enabled = False
    elif raw_enabled in _FALSY:
        enabled = False
    elif raw_enabled in _TRUTHY:
        enabled = True
    else:
        # Default ON on Windows (where no user-systemd service manager owns
        # cutover); default OFF on POSIX unless explicitly opted in.
        enabled = sys.platform == "win32"
    backoff_base = _env_float(_BACKOFF_BASE_ENV, 30.0, minimum=0.2)
    backoff_max = _env_float(_BACKOFF_MAX_ENV, 900.0, minimum=backoff_base)
    return AutoAdoptSettings(
        enabled=enabled,
        initial_delay_seconds=_env_float(_INITIAL_DELAY_ENV, 15.0, minimum=0.1),
        poll_seconds=_env_float(_POLL_ENV, 30.0, minimum=0.2),
        health_timeout_seconds=_env_float(_HEALTH_TIMEOUT_ENV, 180.0, minimum=5.0),
        drain_timeout_seconds=_env_float(_DRAIN_TIMEOUT_ENV, 60.0, minimum=1.0),
        backoff_base_seconds=backoff_base,
        backoff_max_seconds=backoff_max,
    )


def compute_backoff_delay(base: float, maximum: float, failure_count: int) -> float:
    """Saturating exponential backoff that never overflows float on large failure counts."""
    safe_base = max(0.0, float(base))
    safe_max = max(safe_base, float(maximum))
    if failure_count <= 1:
        return min(safe_max, safe_base)
    exponent = min(_MAX_BACKOFF_EXPONENT, failure_count - 1)
    factor = 1 << exponent
    if safe_base > 0.0 and factor >= safe_max / safe_base:
        return safe_max
    return min(safe_max, safe_base * factor)


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def default_auto_adopt_status(
    *, enabled: bool = False, reason: str | None = None,
) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "state": "idle" if enabled else "disabled",
        "target_version": None,
        "attempt_count": 0,
        "last_attempt_at": None,
        "last_outcome": None,
        "last_reason": reason if reason is not None else (None if enabled else "disabled"),
        "next_attempt_at": None,
        "last_completed": None,
    }


def snapshot_auto_adopt_status(app_state: Any, config_root: Path) -> dict[str, Any]:
    raw = getattr(app_state, "auto_adopt_status", None)
    status = dict(raw) if isinstance(raw, dict) else default_auto_adopt_status()
    status["last_completed"] = read_last_auto_adopt_outcome(config_root)
    return status


def _build_child_env(plan: AutoAdoptPlan) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _SCRUBBED_PYTHON_ENV
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env[INSTALL_DIR_ENV] = str(plan.install_root)
    env[CONFIG_DIR_ENV] = str(plan.config_root)
    env["AGENT_RT_ROOT"] = str(plan.install_root)
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_error_is_settled_no_effect(exc: BaseException) -> bool:
    """True when a spawn error proves no detached helper survived past admission."""
    process_created = getattr(exc, "process_created", None)
    if process_created is False:
        return True
    return (
        process_created is True
        and getattr(exc, "cleanup_confirmed", None) is True
        and getattr(exc, "admission_sent", None) is False
    )


def spawn_auto_adopt_reconcile(
    plan: AutoAdoptPlan,
    *,
    attempt_id: str,
    settings: AutoAdoptSettings,
) -> Any:
    """Spawn the selected slot's Python detached to run guarded cutover."""
    try:
        request_path = write_auto_adopt_request(plan, attempt_id=attempt_id)
    except Exception as exc:
        raise PreSpawnError(f"failed to write auto-adopt request: {exc}") from exc
    argv = [
        str(plan.slot_python),
        "-I",
        "-S",
        "-B",
        "-X",
        "utf8",
        str(plan.runtime_launcher),
        "--runtime-identity",
        plan.runtime_identity,
        "-m",
        "agent_bridge",
        "deploy",
        "--reconcile-serving",
        "--json",
        "--health-timeout",
        str(int(settings.health_timeout_seconds)),
        "--drain-timeout",
        str(int(settings.drain_timeout_seconds)),
        "--auto-adopt-request",
        str(request_path),
    ]
    child_env = _build_child_env(plan)
    from .service_process_cli import _launch_bridge_daemon

    try:
        return _launch_bridge_daemon(
            argv,
            display="agent-bridge auto-adopt deploy",
            contained_last_resort=False,
            root_dir=plan.install_root,
            env=child_env,
            log_path=plan.install_root / "agent-bridge-auto-adopt.log",
            stderr_log_path=plan.install_root / "agent-bridge-auto-adopt-err.log",
        )
    except Exception as exc:
        # Retain the request file whenever a detached helper may still be alive
        # so it can read and clean up its own claimed request.
        if _spawn_error_is_settled_no_effect(exc):
            try:
                request_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def arm_auto_adopt(
    app: FastAPI, governance: LoopGovernance | None,
) -> asyncio.Task[None] | None:
    """Initialize `/health` status and schedule the watcher task if enabled."""
    cfg = auto_adopt_settings()
    app.state.auto_adopt_status = default_auto_adopt_status(
        enabled=cfg.enabled,
        reason=None if cfg.enabled else ("subdaemon" if is_subdaemon() else "disabled"),
    )
    if not cfg.enabled:
        return None
    task = asyncio.create_task(
        run_auto_adopt_loop(app, governance, settings=cfg),
        name="bridge-auto-adopt",
    )
    log.info(
        "Automatic slot adoption watcher armed (initial_delay=%.1fs, poll=%.1fs)",
        cfg.initial_delay_seconds,
        cfg.poll_seconds,
    )
    return task


async def _governance_blocks_auto_adopt(governance: LoopGovernance | None) -> bool:
    if governance is None:
        return False
    result = await asyncio.to_thread(governance.recheck, "pre-mutation:auto-adopt")
    if result is None:
        return False
    return bool(result.get("status") != "ready")


@dataclass
class _UncertainAttempt:
    """Retained context for an ambiguous spawn error until settlement is confirmed."""

    error: BaseException
    attempt_id: str
    target_version: str
    config_root: Path
    process: Any | None
    instance_receipt: Any | None
    process_identity: tuple[int, str] | None
    admission_sent: bool | None


def _settle_uncertain_attempt(attempt: _UncertainAttempt) -> tuple[bool, str, str]:
    """Observe or safely settle an uncertain spawn attempt without losing handles."""
    from zdd import diagnostics

    request_path = attempt.config_root / f"auto-adopt-request-{attempt.attempt_id}.json"

    def _cleanup_request() -> None:
        try:
            request_path.unlink(missing_ok=True)
        except OSError:
            pass

    owned_proc_exited = False
    if attempt.process is not None:
        rc = attempt.process.poll()
        if rc is None and attempt.admission_sent is False:
            # Child was created but never admitted: settle the owned handle cleanly.
            for action in ("terminate", "kill"):
                fn = getattr(attempt.process, action, None)
                if callable(fn):
                    try:
                        fn()
                        wait_fn = getattr(attempt.process, "wait", None)
                        if callable(wait_fn):
                            wait_fn(timeout=5)
                    except Exception:
                        log.debug("Owned un-admitted child %s failed", action, exc_info=True)
                rc = attempt.process.poll()
                if rc is not None:
                    break
        if rc is None:
            return False, "spawn_uncertain", "spawn_outcome_uncertain"
        owned_proc_exited = True

    outcome_doc = read_last_auto_adopt_outcome(attempt.config_root)
    if (
        isinstance(outcome_doc, dict)
        and outcome_doc.get("attempt_id") == attempt.attempt_id
        and outcome_doc.get("outcome") in ("deferred", "degraded", "rolled_back", "failed")
    ):
        _cleanup_request()
        outcome_label = str(outcome_doc["outcome"])
        reason = sanitize_auto_adopt_reason(
            str(outcome_doc.get("reason") or ""),
            rolled_back=bool(outcome_doc.get("rolled_back", False)),
        )
        return True, outcome_label, reason

    if owned_proc_exited:
        _cleanup_request()
        return True, "spawn_failed", "spawn_recovered_after_exit"

    if attempt.process_identity is not None:
        pid, birth = attempt.process_identity
        try:
            current_birth = diagnostics.process_start_time(pid)
        except Exception:
            current_birth = None
        # Only treat as exited if a non-empty birth token proves PID reuse or a
        # safe liveness probe confirms exit. A None start-time on a live Windows
        # process must remain uncertain to preserve single-flight safety.
        if current_birth is not None and current_birth != birth:
            _cleanup_request()
            return True, "spawn_failed", "spawn_recovered_after_exit"
        if current_birth is None and not _pid_alive(pid):
            _cleanup_request()
            return True, "spawn_failed", "spawn_recovered_after_exit"

    return False, "spawn_uncertain", "spawn_outcome_uncertain"


async def run_auto_adopt_loop(
    app: FastAPI,
    governance: LoopGovernance | None,
    *,
    settings: AutoAdoptSettings | None = None,
) -> None:
    """Background watcher inside the active primary Bridge daemon."""
    cfg = auto_adopt_settings() if settings is None else settings
    status = getattr(app.state, "auto_adopt_status", None)
    if not isinstance(status, dict):
        status = default_auto_adopt_status(enabled=cfg.enabled)
        app.state.auto_adopt_status = status
    if not cfg.enabled:
        status.update(enabled=False, state="disabled", last_reason="disabled")
        return

    active_proc: Any | None = None
    active_attempt_id: str | None = None
    active_target_version: str | None = None
    active_config_root: Path | None = None
    backoff_target: str | None = None
    failure_count = 0
    next_allowed_monotonic = 0.0
    uncertain_attempt: _UncertainAttempt | None = None

    try:
        await asyncio.sleep(cfg.initial_delay_seconds)
        while not getattr(app.state, "shutting_down", False):
            try:
                server = getattr(app.state, "uvicorn_server", None)
                if getattr(server, "should_exit", False):
                    return

                if uncertain_attempt is not None:
                    settled, outcome_label, reason = await asyncio.to_thread(
                        _settle_uncertain_attempt, uncertain_attempt,
                    )
                    if not settled:
                        status.update(
                            state="blocked",
                            target_version=uncertain_attempt.target_version,
                            last_outcome="spawn_uncertain",
                            last_reason="spawn_outcome_uncertain",
                            next_attempt_at=None,
                        )
                        await asyncio.sleep(cfg.poll_seconds)
                        continue
                    settled_target = uncertain_attempt.target_version
                    uncertain_attempt = None
                    if settled_target == backoff_target:
                        failure_count += 1
                    else:
                        backoff_target = settled_target
                        failure_count = 1
                    delay = compute_backoff_delay(
                        cfg.backoff_base_seconds, cfg.backoff_max_seconds, failure_count,
                    )
                    next_allowed_monotonic = time.monotonic() + delay
                    status.update(
                        state="backoff",
                        target_version=settled_target,
                        last_outcome=outcome_label,
                        last_reason=reason,
                        next_attempt_at=_utc_iso(time.time() + delay),
                    )
                    log.info(
                        "Settled uncertain auto-adopt attempt for %s (outcome=%s reason=%s); "
                        "backing off %.1fs",
                        settled_target, outcome_label, reason, delay,
                    )
                    await asyncio.sleep(min(cfg.poll_seconds, delay))
                    continue

                if active_proc is not None:
                    rc = await asyncio.to_thread(active_proc.poll)
                    if rc is None:
                        status.update(
                            state="in_progress",
                            target_version=active_target_version,
                            last_reason="cutover_in_progress",
                            next_attempt_at=None,
                        )
                        await asyncio.sleep(min(0.5, cfg.poll_seconds))
                        continue
                    completed_outcome = (
                        await asyncio.to_thread(read_last_auto_adopt_outcome, active_config_root)
                        if active_config_root is not None
                        else None
                    )
                    matched_outcome = (
                        completed_outcome
                        if isinstance(completed_outcome, dict)
                        and completed_outcome.get("attempt_id") == active_attempt_id
                        else None
                    )
                    target = active_target_version
                    if active_config_root is not None and active_attempt_id is not None:
                        orphan_req = (
                            active_config_root / f"auto-adopt-request-{active_attempt_id}.json"
                        )
                        try:
                            await asyncio.to_thread(orphan_req.unlink, missing_ok=True)
                        except OSError:
                            pass
                    active_proc = None
                    active_attempt_id = None
                    active_target_version = None
                    active_config_root = None

                    if matched_outcome is not None and matched_outcome.get("outcome") == "degraded":
                        outcome_label = "degraded"
                        reason = str(matched_outcome.get("reason") or "credential_relay_unavailable")
                    elif (
                        matched_outcome is not None
                        and matched_outcome.get("outcome") == "deferred"
                    ):
                        outcome_label = "deferred"
                        reason = str(matched_outcome.get("reason") or "helper_deferred")
                    elif rc == 0:
                        outcome_label = "not_adopted"
                        reason = "helper_exited_without_replacing_incumbent"
                    else:
                        rolled_back = (
                            isinstance(matched_outcome, dict)
                            and bool(matched_outcome.get("rolled_back"))
                        )
                        outcome_label = "rolled_back" if rolled_back else "failed"
                        reason = (
                            str(matched_outcome.get("reason"))
                            if isinstance(matched_outcome, dict) and matched_outcome.get("reason")
                            else f"helper_exit_{rc}"
                        )
                    if target == backoff_target:
                        failure_count += 1
                    else:
                        backoff_target = target
                        failure_count = 1
                    delay = compute_backoff_delay(
                        cfg.backoff_base_seconds, cfg.backoff_max_seconds, failure_count,
                    )
                    next_allowed_monotonic = time.monotonic() + delay
                    status.update(
                        state="backoff",
                        target_version=target,
                        last_outcome=outcome_label,
                        last_reason=reason,
                        next_attempt_at=_utc_iso(time.time() + delay),
                    )
                    log.warning(
                        "Auto-adopt attempt for %s settled without replacing incumbent "
                        "(rc=%s outcome=%s reason=%s); backing off %.1fs",
                        target, rc, outcome_label, reason, delay,
                    )
                    await asyncio.sleep(min(cfg.poll_seconds, delay))
                    continue

                mgr = getattr(app.state, "session_manager", None)
                if not getattr(app.state, "ready", False):
                    status.update(
                        state="idle", last_reason="daemon_not_ready", next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue
                if mgr is not None and bool(getattr(mgr, "is_draining", False)):
                    status.update(
                        state="deferred", last_reason="daemon_draining", next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                # Avoid full candidate scans during active retry backoff unless
                # the lightweight selector check shows the target changed.
                now_mono = time.monotonic()
                if backoff_target is not None and now_mono < next_allowed_monotonic:
                    has_root, peeked_target = await asyncio.to_thread(peek_selected_version)
                    if has_root and peeked_target == backoff_target:
                        remaining = next_allowed_monotonic - now_mono
                        status.update(
                            state="backoff",
                            target_version=backoff_target,
                            next_attempt_at=_utc_iso(time.time() + remaining),
                        )
                        await asyncio.sleep(min(cfg.poll_seconds, remaining))
                        continue

                evaluation = await asyncio.to_thread(evaluate_auto_adopt_candidate)
                if evaluation.state != "ready" or evaluation.plan is None:
                    if evaluation.reason in (
                        "current",
                        "no_selected_version",
                        "executing_in_selected_slot",
                    ):
                        backoff_target = None
                        failure_count = 0
                        next_allowed_monotonic = 0.0
                    status.update(
                        state=evaluation.state,
                        target_version=evaluation.target_version,
                        last_reason=evaluation.reason,
                        next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                plan = evaluation.plan
                if await _governance_blocks_auto_adopt(governance):
                    status.update(
                        state="deferred",
                        target_version=plan.target_version,
                        last_reason="governance_backoff",
                        next_attempt_at=None,
                    )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                if backoff_target != plan.target_version:
                    backoff_target = plan.target_version
                    failure_count = 0
                    next_allowed_monotonic = 0.0
                now_mono = time.monotonic()
                if now_mono < next_allowed_monotonic:
                    remaining = next_allowed_monotonic - now_mono
                    status.update(
                        state="backoff",
                        target_version=plan.target_version,
                        next_attempt_at=_utc_iso(time.time() + remaining),
                    )
                    await asyncio.sleep(min(cfg.poll_seconds, remaining))
                    continue

                attempt_id = uuid.uuid4().hex
                attempt_at = _utc_iso()
                status["attempt_count"] = int(status.get("attempt_count", 0)) + 1
                status.update(
                    state="in_progress",
                    target_version=plan.target_version,
                    last_attempt_at=attempt_at,
                    last_outcome="initiated",
                    last_reason="cutover_initiated",
                    next_attempt_at=None,
                )
                log.info(
                    "Initiating automatic graceful adoption: %s -> %s "
                    "(attempt=%d attempt_id=%s slot=%s)",
                    plan.incumbent_version,
                    plan.target_version,
                    status["attempt_count"],
                    attempt_id,
                    plan.slot_dir,
                )
                try:
                    proc = await asyncio.to_thread(
                        spawn_auto_adopt_reconcile,
                        plan,
                        attempt_id=attempt_id,
                        settings=cfg,
                    )
                except Exception as exc:
                    if not _spawn_error_is_settled_no_effect(exc):
                        raw_identity = getattr(exc, "process_identity", None)
                        proc_identity = (
                            (int(raw_identity[0]), str(raw_identity[1]))
                            if isinstance(raw_identity, tuple)
                            and len(raw_identity) == 2
                            and isinstance(raw_identity[0], int)
                            and isinstance(raw_identity[1], str)
                            else None
                        )
                        uncertain_attempt = _UncertainAttempt(
                            error=exc,
                            attempt_id=attempt_id,
                            target_version=plan.target_version,
                            config_root=plan.config_root,
                            process=getattr(exc, "process", None),
                            instance_receipt=getattr(exc, "instance_receipt", None),
                            process_identity=proc_identity,
                            admission_sent=getattr(exc, "admission_sent", None),
                        )
                        status.update(
                            state="blocked",
                            target_version=plan.target_version,
                            last_outcome="spawn_uncertain",
                            last_reason="spawn_outcome_uncertain",
                            next_attempt_at=None,
                        )
                        log.error(
                            "Auto-adopt spawn outcome uncertain for %s (attempt_id=%s); "
                            "holding single-flight until settled: %s",
                            plan.target_version, attempt_id, exc,
                        )
                    else:
                        failure_count += 1
                        delay = compute_backoff_delay(
                            cfg.backoff_base_seconds, cfg.backoff_max_seconds, failure_count,
                        )
                        next_allowed_monotonic = time.monotonic() + delay
                        status.update(
                            state="backoff",
                            target_version=plan.target_version,
                            last_outcome="spawn_failed",
                            last_reason=f"spawn_failed:{type(exc).__name__}",
                            next_attempt_at=_utc_iso(time.time() + delay),
                        )
                        log.warning(
                            "Auto-adopt spawn refused for %s (%s); backing off %.1fs",
                            plan.target_version, exc, delay,
                        )
                    await asyncio.sleep(cfg.poll_seconds)
                    continue

                active_proc = proc
                active_attempt_id = attempt_id
                active_target_version = plan.target_version
                active_config_root = plan.config_root
                await asyncio.sleep(min(0.5, cfg.poll_seconds))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Auto-adopt tick failed; retrying later", exc_info=True)
                status.update(
                    state="deferred",
                    last_reason=f"tick_error:{type(exc).__name__}",
                )
                await asyncio.sleep(cfg.poll_seconds)
    except asyncio.CancelledError:
        return
