"""Explicit model and reasoning-effort overrides on ``agent-bridge resume``.

Preserves ``#15772`` default preference preservation whenever a resume request
omits ``model`` and ``effort``. When a caller explicitly supplies ``model`` and/or
``effort`` on resume, this module applies them through ACP
``session/set_config_option`` (model first so advertised effort choices refresh),
verifies every requested key (and preserved effort on model-only changes) against
the final readback before emitting success events or persisting overrides, and
fails closed via :class:`PreferenceApplicationError` on any mismatch or refusal.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from agent_remote_driver.session_preferences import PreferenceApplicationError, clean

from .acp_preferences import _ACP_EFFORT_CONFIG_ID, _ACP_MODEL_CONFIG_ID, _cfg_attr, _config_index
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .session_manager import Session

log = logging.getLogger("agent-bridge")

CAPABILITY = "resume_preferences"
CAPABILITY_VERSION = 1
_LIVE_RESUME_PREFERENCES_TIMEOUT_S = 30.0


def bound_resume_preferences_timeout(client: Any, outer_timeout: float) -> None:
    """Record an absolute deadline strictly inside the outer startup budget before native load."""
    budget = float(outer_timeout)
    reserve = min(1.0, max(0.02, budget * 0.2))
    setattr(
        client,
        "_resume_preferences_outer_deadline",
        time.monotonic() + max(0.02, budget - reserve),
    )

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_PREF_LEN = 200


async def _await_bounded(awaitable: Any, deadline: float | None) -> Any:
    if deadline is None:
        return await awaitable
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise TimeoutError("live resume preference deadline exceeded")
    return await asyncio.wait_for(awaitable, timeout=remaining)


def normalize_preference_value(value: Any, name: str) -> str | None:
    """Validate and trim an optional preference string, rejecting blank/control input."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError(f"{name} contains invalid control characters")
    trimmed = value.strip()
    if not trimmed:
        raise ValueError(f"{name} must be a non-empty string")
    if len(trimmed) > _MAX_PREF_LEN:
        raise ValueError(f"{name} exceeds maximum length")
    return trimmed


def normalize_resume_preferences(
    model: str | None = None,
    effort: str | None = None,
) -> dict[str, str]:
    """Return ACP-keyed explicit resume preferences (empty dict when none requested)."""
    requested: dict[str, str] = {}
    norm_model = normalize_preference_value(model, "model")
    norm_effort = normalize_preference_value(effort, "effort")
    if norm_model is not None:
        requested[_ACP_MODEL_CONFIG_ID] = norm_model
    if norm_effort is not None:
        requested[_ACP_EFFORT_CONFIG_ID] = norm_effort
    return requested


def _selected_from_index(advertised: Mapping[str, tuple[str | None, set[str]]]) -> dict[str, str]:
    selected: dict[str, str] = {}
    for key, (current, offered) in advertised.items():
        if key in {"model", "reasoning_effort", "context", "context_tier"}:
            if (value := clean(current)) and (not offered or value in offered):
                selected["context" if key == "context_tier" else key] = value
    return selected


def unwrap_preference_error(exc: BaseException) -> PreferenceApplicationError | None:
    """Extract a ``PreferenceApplicationError`` from a ``ConnectError`` cause chain.

    Preserves ``RemoteSpawnCleanupPendingError`` precedence when a pending-cleanup
    classification wraps or accompanies the failure.
    """
    from .session_host.spawner import RemoteSpawnCleanupPendingError

    seen: set[int] = set()
    cur: BaseException | None = exc
    found: PreferenceApplicationError | None = None
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, RemoteSpawnCleanupPendingError):
            return None
        if isinstance(cur, PreferenceApplicationError) and found is None:
            found = cur
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    return found


def _verify_option_set(
    advertised: Mapping[str, tuple[str | None, set[str]]],
    required: Mapping[str, str],
) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    for key, wanted in required.items():
        config_id = ("context" if "context" in advertised else "context_tier") if key == "context" else key
        entry = advertised.get(config_id)
        if entry is None:
            failures.append({"config": key, "requested": wanted, "reason": "not-advertised"})
            continue
        current, allowed = entry
        if allowed and wanted not in allowed:
            failures.append({
                "config": key, "requested": wanted, "reason": "not-offered",
                "offered": sorted(allowed), "actual": current,
            })
            continue
        if current != wanted:
            failures.append({
                "config": key, "requested": wanted, "reason": "not-confirmed",
                "actual": current,
            })
    return failures


async def _revert_model_best_effort(
    client: AcpClient,
    previous_model: str | None,
    *,
    deadline: float | None = None,
) -> None:
    if not previous_model or not client._connection or not client._acp_session_id:
        return
    with contextlib.suppress(Exception):
        result = await _await_bounded(
            client._connection.set_config_option(
                config_id=_ACP_MODEL_CONFIG_ID,
                session_id=client._acp_session_id,
                value=previous_model,
            ),
            deadline,
        )
        readback = _cfg_attr(result, "config_options", "configOptions")
        if isinstance(readback, (list, tuple)):
            client._verified_options = readback


async def apply_verified_resume_preferences(
    client: AcpClient,
    config_options: Any,
    *,
    requested: Mapping[str, str],
    target_mode: bool,
    before_effect: Callable[[], None] | None = None,
    deadline: float | None = None,
) -> dict[str, str]:
    """Apply explicit resume preferences (model first, then effort) and verify final readback.

    Stages all success events and confirmed state until every required key is
    verified against the final advertised option set. Raises
    :class:`PreferenceApplicationError` on any refusal or readback mismatch.
    """
    if not client._connection or not client._acp_session_id:
        raise PreferenceApplicationError("resume preference override requires an active ACP session")
    if config_options is None:
        raise PreferenceApplicationError("resume preference override failed: config options unavailable")

    advertised = _config_index(config_options, grouped=True)
    latest_options: Any = config_options
    previous_model = (advertised.get(_ACP_MODEL_CONFIG_ID) or (None, set()))[0]
    model_mutated = False

    # Seed preservation from the live advertised selection overlaid with
    # confirmed_preferences so older/imported sessions retain advertised effort,
    # model (on effort-only requests), and context/context_tier.
    initial_selected = _selected_from_index(advertised)
    baseline: dict[str, str] = {**initial_selected, **dict(client.confirmed_preferences)}
    desired: dict[str, str] = {**baseline, **dict(requested)}
    required: dict[str, str] = dict(requested)
    if (
        _ACP_MODEL_CONFIG_ID in requested
        and _ACP_EFFORT_CONFIG_ID not in requested
        and baseline.get(_ACP_EFFORT_CONFIG_ID)
    ):
        required[_ACP_EFFORT_CONFIG_ID] = baseline[_ACP_EFFORT_CONFIG_ID]
    if (
        _ACP_EFFORT_CONFIG_ID in requested
        and _ACP_MODEL_CONFIG_ID not in requested
        and baseline.get(_ACP_MODEL_CONFIG_ID)
    ):
        required[_ACP_MODEL_CONFIG_ID] = baseline[_ACP_MODEL_CONFIG_ID]
    if "context" in baseline and ("context" in advertised or "context_tier" in advertised):
        required["context"] = baseline["context"]

    order = [_ACP_MODEL_CONFIG_ID, _ACP_EFFORT_CONFIG_ID]
    if "context" in desired:
        order.append("context")

    failures: list[dict[str, Any]] = []
    timed_out = False
    setattr(client, "_applying_resume_preferences", True)
    if target_mode:
        client._preferences_ready = False
    try:
        for key in order:
            wanted = desired.get(key)
            if not wanted:
                continue
            config_id = ("context" if "context" in advertised else "context_tier") if key == "context" else key
            entry = advertised.get(config_id)
            if entry is None:
                if key in required:
                    failures.append({"config": key, "requested": wanted, "reason": "not-advertised"})
                    break
                continue
            current, allowed = entry
            if allowed and wanted not in allowed:
                if key in required:
                    failures.append({
                        "config": key, "requested": wanted, "reason": "not-offered",
                        "offered": sorted(allowed), "actual": current,
                    })
                    break
                continue
            if current == wanted:
                continue
            if before_effect is not None:
                before_effect()
            # Invalidate cached options BEFORE mutating so any exception or
            # missing readback forces a fresh load on a subsequent attempt.
            client._verified_options = None
            try:
                result = await _await_bounded(
                    client._connection.set_config_option(
                        config_id=config_id,
                        session_id=client._acp_session_id,
                        value=wanted,
                    ),
                    deadline,
                )
                readback = _cfg_attr(result, "config_options", "configOptions")
                if not isinstance(readback, (list, tuple)):
                    # Any mutation without readback invalidates our prior snapshot.
                    failures.append({
                        "config": key, "requested": wanted, "reason": "readback-unavailable",
                    })
                    break
                latest_options = readback
                advertised = _config_index(readback, grouped=True)
                if key == _ACP_MODEL_CONFIG_ID and (advertised.get(_ACP_MODEL_CONFIG_ID) or (None, set()))[0] != previous_model:
                    model_mutated = True
            except TimeoutError:
                timed_out = True
                log.warning("ACP resume set_config_option %s=%s timed out", config_id, wanted)
                failures.append({
                    "config": key, "requested": wanted, "reason": "rpc-timeout",
                    "error": "timed out awaiting set_config_option; live state unknown",
                })
                break
            except Exception as exc:
                log.warning("ACP resume set_config_option %s=%s failed: %s", config_id, wanted, exc)
                # Any failed mutation may have altered earlier options; fail closed.
                failures.append({
                    "config": key, "requested": wanted, "reason": "rpc-failed", "error": str(exc),
                })
                break

        if not failures:
            failures.extend(_verify_option_set(advertised, required))

        if failures:
            client._verified_options = None
            # Do not replay/revert mutations automatically against a timed-out
            # unresponsive Host; report timeout/unknown effects instead.
            if (
                not timed_out
                and model_mutated
                and previous_model
                and previous_model != (advertised.get(_ACP_MODEL_CONFIG_ID) or (None, set()))[0]
            ):
                await _revert_model_best_effort(client, previous_model, deadline=deadline)
            client._emit("model_fallback", {
                "requested": dict(required),
                "applied": {},
                "fallbacks": failures,
            })
            if target_mode:
                status = "error" if any(
                    item["reason"] in {"rpc-failed", "rpc-timeout", "readback-unavailable", "not-confirmed"}
                    for item in failures
                ) else "unsupported"
                client._emit("preference_application", {
                    "status": status, "requested": dict(required),
                    "effective": _selected_from_index(advertised), "failures": failures,
                })
            reasons = ", ".join(f"{f['config']}={f['requested']} ({f['reason']})" for f in failures)
            if timed_out:
                raise PreferenceApplicationError(
                    f"resume preference override timed out with unknown live effects: {reasons}"
                )
            raise PreferenceApplicationError(
                f"resume preference override not verified: {reasons}"
            )
    finally:
        setattr(client, "_applying_resume_preferences", False)

    effective = _selected_from_index(advertised)
    for key, wanted in required.items():
        effective[key] = wanted
    client._verified_options = latest_options
    client.confirmed_preferences = effective
    if target_mode:
        client._preferences_ready = True
    applied = {key: effective[key] for key in required if key in effective}
    if applied.get(_ACP_MODEL_CONFIG_ID):
        client._emit("usage_update", {"model": applied[_ACP_MODEL_CONFIG_ID]})
    if applied:
        client._emit("model_applied", dict(applied))
    if effective.get(_ACP_MODEL_CONFIG_ID):
        client._emit("preference_selected", dict(effective))
    if target_mode:
        client._emit("preference_application", {
            "status": "applied", "requested": dict(required),
            "effective": dict(effective), "context_failures": [],
        })
    return effective


def _check_quiescent_idle(
    session: Session,
    manager: Any = None,
    *,
    check_lock: bool = True,
) -> tuple[bool, str]:
    from .session_activity import evaluate_session_quiescence

    client = session.client
    if session.status != SessionStatus.IDLE or client is None or not client.is_running:
        return False, f"status={session.status.value}"
    if session._prompt_task is not None and not session._prompt_task.done():
        return False, "prompt_task_running"
    if getattr(client, "_loading_session", False) or getattr(client, "_out_of_turn_open", False):
        return False, "client_transitioning"
    if check_lock:
        prompt_lock = getattr(client, "_prompt_lock", None)
        if prompt_lock is not None and prompt_lock.locked():
            return False, "prompt_lock_held"
    if hasattr(session, "public_state"):
        quiescence = evaluate_session_quiescence(session, manager)
        if not quiescence.quiescent:
            return False, ",".join(quiescence.busy_reasons) or "not_quiescent"
    else:
        if getattr(client, "_prompt_in_flight", False):
            return False, "prompt_in_flight"
        subagent_attr = getattr(client, "_subagent_attr", None)
        if subagent_attr is not None and getattr(subagent_attr, "native_turn_active", False):
            return False, "native_turn_active"
    return True, ""


async def _refresh_adopted_host_options(
    session: Session,
    client: AcpClient,
    *,
    deadline: float | None = None,
) -> Any:
    """Obtain fresh advertised config options on an adopted live transport without respawning."""
    from .acp_client import build_mcp_servers

    conn = getattr(client, "_connection", None)
    acp_sid = getattr(session, "acp_session_id", None) or getattr(client, "_acp_session_id", None)
    if conn is None or not acp_sid or not callable(getattr(conn, "load_session", None)):
        return None
    target = getattr(session, "target", None)
    cwd = getattr(target, "cwd", None) or "."
    if target is not None:
        with contextlib.suppress(Exception):
            from .session_manager import _default_cwd, _venue_workspace_cwd
            from .subtree_targeting import effective_session_cwd

            base_cwd = _venue_workspace_cwd(target) or getattr(target, "cwd", None) or _default_cwd(target)
            cwd = effective_session_cwd(target, base_cwd) or base_cwd
    mcp_servers = build_mcp_servers(getattr(session, "mcp_servers", None))
    prev_loading = getattr(client, "_loading_session", False)
    prev_suppress = getattr(client, "_suppress_replay", True)
    prev_applying = getattr(client, "_applying_resume_preferences", False)
    client._loading_session = True
    client._suppress_replay = True
    setattr(client, "_applying_resume_preferences", True)
    try:
        try:
            result = await _await_bounded(
                conn.load_session(cwd=cwd, session_id=acp_sid, mcp_servers=mcp_servers),
                deadline,
            )
        except TimeoutError as exc:
            client._verified_options = None
            raise PreferenceApplicationError(
                f"Live session {session.session_id} timed out refreshing config options; "
                "live state unknown"
            ) from exc
    finally:
        client._loading_session = prev_loading
        client._suppress_replay = prev_suppress
        setattr(client, "_applying_resume_preferences", prev_applying)
    options = getattr(result, "config_options", None)
    if isinstance(options, (list, tuple)):
        client._verified_options = options
        return options
    return None


async def apply_live_session_preferences(
    session: Session,
    requested: Mapping[str, str],
    *,
    manager: Any = None,
    timeout: float = _LIVE_RESUME_PREFERENCES_TIMEOUT_S,
) -> dict[str, str]:
    """Verify and apply explicit resume preferences on a provably quiescent live idle session."""
    from . import adopted_turn

    deadline = time.monotonic() + timeout
    client = session.client
    if client is not None and adopted_turn.is_adopted(client):
        hc = getattr(client, "session_host_client", None)
        if hc is not None:
            try:
                turn_state = await _await_bounded(adopted_turn.hosted_turn_state(hc), deadline)
            except TimeoutError as exc:
                raise PreferenceApplicationError(
                    f"Live session {session.session_id} timed out verifying hosted turn state; "
                    "live state unknown"
                ) from exc
            adopted_turn.record_turn_state(client, turn_state)
            if turn_state is False and manager is not None:
                adopted_hosts = getattr(manager, "_adopted_hosts", None)
                if isinstance(adopted_hosts, set):
                    adopted_hosts.discard(session.session_id)

    ok, reason = _check_quiescent_idle(session, manager, check_lock=True)
    if not ok:
        raise ValueError(
            f"Session {session.session_id} is busy or not quiescent idle ({reason}); "
            "retry resume with preference override once idle"
        )
    assert client is not None
    prompt_lock = getattr(client, "_prompt_lock", None)
    if prompt_lock is not None:
        try:
            await _await_bounded(prompt_lock.acquire(), deadline)
        except TimeoutError as exc:
            raise ValueError(
                f"Session {session.session_id} became busy before preferences could be verified (prompt_lock_timeout)"
            ) from exc
    try:
        ok, reason = _check_quiescent_idle(session, manager, check_lock=False)
        if not ok:
            raise ValueError(
                f"Session {session.session_id} became busy before preferences could be verified ({reason})"
            )
        options = getattr(client, "_verified_options", None)
        if not isinstance(options, (list, tuple)):
            options = await _refresh_adopted_host_options(session, client, deadline=deadline)
        if not isinstance(options, (list, tuple)):
            raise PreferenceApplicationError(
                f"Live session {session.session_id} lacks verifiable advertised config options; "
                "stop and resume the session to apply preference overrides"
            )
        target_mode = getattr(client, "preference_source", "caller-settings") == "target-settings"
        return await apply_verified_resume_preferences(
            client,
            options,
            requested=requested,
            target_mode=target_mode,
            deadline=deadline,
        )
    finally:
        if prompt_lock is not None:
            prompt_lock.release()


def persist_session_overrides(
    db: Any,
    session: Session,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> None:
    """Update in-memory overrides and persist ``model_override``/``effort_override`` to ``config_json``."""
    if model is None and effort is None:
        return
    if model is not None:
        session.model_override = model
    if effort is not None:
        session.effort_override = effort
    row = db.get_session(session.session_id)
    cfg: dict[str, Any] = {}
    if row and isinstance(row.get("config_json"), str) and row["config_json"]:
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(row["config_json"])
            if isinstance(parsed, dict):
                cfg = parsed
    if model is not None:
        cfg["model_override"] = model
    if effort is not None:
        cfg["effort_override"] = effort
    db.execute_write(
        "UPDATE sessions SET config_json=?, updated_at=? WHERE id=?",
        (json.dumps(cfg), time.time(), session.session_id),
    )
