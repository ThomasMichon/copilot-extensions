"""Existing Bridge continuation syntax and invocation-scoped observation config."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from agent_procutil.startup import StartupTimeouts


def continuation_arguments(
    session_id: str, *, wait: bool, communication: float, process: float = 300.0,
    caller: str | None = None,
) -> list[str]:
    """Keep continuation explicit without requiring a new selector flag on peers."""
    argv = ["send", session_id, "--require-agent-hosting", "--prompt-file", "-"]
    if caller is not None:
        argv += ["--caller", caller]
    if not wait:
        argv.append("--no-wait")
    return [
        *argv,
        "--startup-communication-timeout", str(communication),
        "--startup-process-timeout", str(process),
    ]


def keyed_continuation_arguments(
    session_id: str, *, idempotency_key: str, caller: str = "agent-dispatch",
) -> list[str]:
    """Explicit durable keyed managed-message continuation arguments."""
    return [
        "--json", "send", session_id, "--bridge", "--all-projects",
        "--require-agent-hosting", "--caller", caller,
        "--idempotency-key", idempotency_key, "--prompt-file", "-",
    ]


def strict_resume_arguments(
    session_id: str, *, model: str | None = None, effort: str | None = None,
) -> list[str]:
    """Exact-session legacy strict resume arguments (no --all-projects without --bridge)."""
    argv = ["--json", "resume", session_id, "--require-agent-hosting", "--strict"]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    return argv


def observation_environment() -> dict[str, str]:
    """Retain the prior wait contract without new syntax on an older executable."""
    return {**os.environ, "AGENT_BRIDGE_LEGACY_OBSERVATION": "1"}


def is_dormant_resume_required(completed: subprocess.CompletedProcess[str]) -> bool:
    """Whether exit-69 ``send`` failed solely because the exact session is dormant."""
    diag = f"{completed.stderr or ''}\n{completed.stdout or ''}".casefold()
    return "resume_required" in diag or "explicitly resume" in diag


def _parse_keyed_send_receipt(
    completed: subprocess.CompletedProcess[str], *, idempotency_key: str
) -> dict[str, object] | None:
    """Verify durable managed-message acceptance and reject terminal non-delivery states."""
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout or "")
    except ValueError:
        return None
    if (
        isinstance(payload, dict)
        and payload.get("accepted") is True
        and payload.get("idempotency_key") == idempotency_key
        and payload.get("outcome") in {"queued", "duplicate"}
        and payload.get("delivery_state") in {"queued", "handoff_committed"}
    ):
        return payload
    return None


def is_keyed_send_accepted(
    completed: subprocess.CompletedProcess[str], *, idempotency_key: str
) -> bool:
    """Verify durable managed-message acceptance or deduplicated replay receipt."""
    return _parse_keyed_send_receipt(completed, idempotency_key=idempotency_key) is not None


def is_keyed_session_stopped(completed: subprocess.CompletedProcess[str]) -> bool:
    """Whether a keyed ``--bridge`` send was refused solely because the session is stopped."""
    if completed.returncode != 65:
        return False
    try:
        payload = json.loads(completed.stdout or "")
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("reason") == "session_stopped"


def _probe_session_status(
    exe: list[str], session_id: str, *, timeout: float
) -> dict[str, object] | None:
    """Read current Bridge session status payload without mutating it."""
    from .procutil import run_background_capture

    probed = run_background_capture(
        [*exe, "--json", "status", session_id],
        timeout=timeout,
    )
    if probed is None or probed.returncode != 0:
        return None
    try:
        payload = json.loads(probed.stdout or "")
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("session_id") == session_id:
        return payload
    return None


def _session_is_stopping(payload: dict[str, object]) -> bool:
    """Whether Bridge reports an in-progress stop (even when status projects as idle)."""
    if payload.get("stopping") is True:
        return True
    status = payload.get("status")
    if isinstance(status, str) and status.casefold() == "stopping":
        return True
    reasons = payload.get("busy_reasons")
    if isinstance(reasons, list):
        for reason in reasons:
            if isinstance(reason, str) and "stopping" in reason.casefold():
                return True
    return False


def _session_is_disconnected_idle(payload: dict[str, object]) -> bool:
    """Whether an IDLE session's inspection or liveness proves its client is disconnected/exited."""
    dead_states = {"exited", "disconnected", "dead", "stopped"}
    liveness = payload.get("liveness")
    if isinstance(liveness, str) and liveness.casefold() in dead_states:
        return True
    inspection = payload.get("inspection")
    if isinstance(inspection, dict):
        layers = inspection.get("layers")
        if isinstance(layers, dict):
            for layer_name in ("copilot_child", "session_host"):
                layer = layers.get(layer_name)
                if isinstance(layer, dict):
                    state = layer.get("state")
                    if isinstance(state, str) and state.casefold() in dead_states:
                        return True
    return False


def _session_has_proven_live_client(payload: dict[str, object]) -> bool:
    """Whether status affirmatively proves a running client even on older Bridges without client_running."""
    if payload.get("client_running") is True:
        return True
    pid = payload.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return True
    inspection = payload.get("inspection")
    if isinstance(inspection, dict):
        layers = inspection.get("layers")
        if isinstance(layers, dict):
            child = layers.get("copilot_child")
            if isinstance(child, dict) and isinstance(child.get("state"), str):
                if child["state"].casefold() == "alive":
                    return True
    return False


def strict_resume_dormant_session(
    exe: list[str],
    session_id: str,
    *,
    timeout: float,
    model: str | None = None,
    effort: str | None = None,
) -> Literal["resumed", "ambiguous", "refused"]:
    """Wake an exact dormant ACP session in place without permitting replacement."""
    from .procutil import run_background_capture

    resumed = run_background_capture(
        [*exe, *strict_resume_arguments(session_id, model=model, effort=effort)],
        timeout=timeout,
    )
    if resumed is None:
        return "ambiguous"
    if resumed.returncode != 0:
        return "refused"
    try:
        payload = json.loads(resumed.stdout or "")
    except ValueError:
        return "ambiguous"
    if isinstance(payload, dict) and payload.get("session_id") == session_id:
        if payload.get("resume_queued") is True or _session_is_stopping(payload):
            return "ambiguous"
        raw_status = payload.get("status")
        status = raw_status.casefold() if isinstance(raw_status, str) else None
        if status == "stopped" or payload.get("client_running") is False:
            return "ambiguous"
        return "resumed"
    return "refused"


def _ensure_continuation_recipient_awake(
    exe: list[str],
    session_id: str,
    *,
    policy: StartupTimeouts,
    unavailable_exc: type[Exception],
    model: str | None = None,
    effort: str | None = None,
) -> None:
    """Ensure a session holding an accepted continuation receipt has a running client and is not stopping."""
    payload = _probe_session_status(
        exe, session_id, timeout=min(policy.communication, policy.process),
    )
    if payload is None:
        raise unavailable_exc(
            f"Bridge session {session_id} status unproven for continuation receipt; "
            "replacement is not authorized"
        )
    if _session_is_stopping(payload) or payload.get("resume_queued") is True:
        raise unavailable_exc(
            f"Bridge session {session_id} is stopping or has a queued resume; "
            "refusing to finalize continuation receipt"
        )
    raw_status = payload.get("status")
    status = raw_status.casefold() if isinstance(raw_status, str) else None
    client_running = payload.get("client_running")
    if status == "stopped" or (
        status == "idle" and (client_running is False or _session_is_disconnected_idle(payload))
    ):
        wake = strict_resume_dormant_session(
            exe, session_id, timeout=min(policy.process, 180.0), model=model, effort=effort,
        )
        if wake == "resumed":
            return
        raise unavailable_exc(
            f"Bridge continuation receipt on {status} session {session_id} could not be "
            "woken; replacement is not authorized"
        )
    if status == "idle":
        if _session_has_proven_live_client(payload):
            return
        raise unavailable_exc(
            f"Bridge session {session_id} idle client-running state unproven; "
            "replacement is not authorized"
        )
    if status in {"busy", "running", "starting"}:
        if client_running is False or _session_is_disconnected_idle(payload):
            raise unavailable_exc(
                f"Bridge session {session_id} ({status}) has no running client; "
                "replacement is not authorized"
            )
        return
    raise unavailable_exc(
        f"Bridge session {session_id} status ({status!r}) unproven for continuation "
        "receipt; replacement is not authorized"
    )


def _managed_message_request_digest(
    prompt: str,
    *,
    caller_id: str | None = "agent-dispatch",
    expected_native_session_id: str | None = None,
) -> str:
    import hashlib

    payload = {
        "caller_id": caller_id,
        "expected_native_session_id": expected_native_session_id,
        "prompt": prompt,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


def _probe_managed_message_receipt(
    exe: list[str],
    session_id: str,
    *,
    idempotency_key: str,
    timeout: float,
) -> dict[str, object] | None:
    """Read an existing durable managed-message receipt without enqueueing new input."""
    from .procutil import run_background_capture

    probed = run_background_capture(
        [*exe, "--json", "status", session_id, "--managed-message-receipt", idempotency_key],
        timeout=timeout,
    )
    if probed is None or probed.returncode != 0:
        return None
    try:
        payload = json.loads(probed.stdout or "")
    except ValueError:
        return None
    if (
        isinstance(payload, dict)
        and payload.get("found") is True
        and payload.get("session_id") == session_id
        and payload.get("idempotency_key") == idempotency_key
    ):
        return payload
    return None


def resume_worker_keyed(
    exe: list[str],
    session_id: str,
    prompt: str,
    *,
    idempotency_key: str,
    policy: StartupTimeouts,
    run_startup_fn: Callable[..., subprocess.CompletedProcess[str]],
    unavailable_exc: type[Exception],
    model: str | None = None,
    effort: str | None = None,
) -> bool:
    """Deliver a continuation prompt via Bridge's durable keyed managed-message queue."""
    from .launch_debug import begin

    has_pref_override = bool(model or effort)
    if has_pref_override:
        existing = _probe_managed_message_receipt(
            exe,
            session_id,
            idempotency_key=idempotency_key,
            timeout=min(policy.communication, policy.process),
        )
        if existing is not None:
            actual_digest = existing.get("request_digest")
            native_sid = existing.get("native_session_id")
            expected_digests = {
                _managed_message_request_digest(
                    prompt,
                    caller_id="agent-dispatch",
                    expected_native_session_id=native_sid if isinstance(native_sid, str) else None,
                ),
                _managed_message_request_digest(
                    prompt,
                    caller_id="agent-dispatch",
                    expected_native_session_id=None,
                ),
            }
            if not isinstance(actual_digest, str) or actual_digest not in expected_digests:
                raise unavailable_exc(
                    f"Bridge continuation receipt {idempotency_key!r} on {session_id} has a "
                    "mismatched payload digest (managed_message_key_conflict); "
                    "replacement is not authorized"
                )
            delivery_state = existing.get("delivery_state")
            if delivery_state in {"queued", "handoff_committed"}:
                _ensure_continuation_recipient_awake(
                    exe, session_id, policy=policy, unavailable_exc=unavailable_exc,
                    model=model, effort=effort,
                )
                return True
            raise unavailable_exc(
                f"Bridge continuation receipt {idempotency_key!r} on {session_id} ended in "
                f"terminal state {delivery_state!r}; replacement is not authorized"
            )
        wake = strict_resume_dormant_session(
            exe, session_id, timeout=min(policy.process, 180.0), model=model, effort=effort,
        )
        if wake != "resumed":
            raise unavailable_exc(
                f"Bridge resume preference verification ({wake}) failed before keyed send "
                f"for session {session_id}; replacement is not authorized"
            )

    argv = keyed_continuation_arguments(session_id, idempotency_key=idempotency_key)

    def _send_once() -> subprocess.CompletedProcess[str]:
        trace = begin(
            exe, argv, prompt_input=prompt, input_reference=session_id,
            timeout=policy.communication, input_source="continuation_prompt",
            startup_policy=policy,
        )
        try:
            result = run_startup_fn([*exe, *argv], input_text=prompt, policy=policy)
        except (subprocess.SubprocessError, OSError) as exc:
            if trace:
                trace.finish(error=exc)
            raise
        if trace:
            trace.finish(result=result)
        return result

    def _accept(result: subprocess.CompletedProcess[str]) -> bool:
        receipt = _parse_keyed_send_receipt(result, idempotency_key=idempotency_key)
        if receipt is None:
            return False
        _ensure_continuation_recipient_awake(
            exe, session_id, policy=policy, unavailable_exc=unavailable_exc,
            model=model, effort=effort,
        )
        return True

    completed = _send_once()
    if _accept(completed):
        return True
    if is_keyed_session_stopped(completed):
        wake = strict_resume_dormant_session(
            exe, session_id, timeout=min(policy.process, 180.0), model=model, effort=effort,
        )
        allowed_wakes = {"resumed"} if has_pref_override else {"resumed", "ambiguous"}
        if wake in allowed_wakes:
            completed = _send_once()
            if _accept(completed):
                return True
        raise unavailable_exc(
            f"Bridge keyed continuation failed (exit {completed.returncode}) for dormant "
            f"session {session_id}; replacement is not authorized"
        )
    raise unavailable_exc(
        f"Bridge keyed continuation refused or unconfirmed (exit {completed.returncode}) "
        f"for {session_id}; replacement is not authorized"
    )
