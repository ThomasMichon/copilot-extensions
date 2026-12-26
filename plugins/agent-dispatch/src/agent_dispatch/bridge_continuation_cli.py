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


def strict_resume_arguments(session_id: str) -> list[str]:
    """Exact-session legacy strict resume arguments (no --all-projects without --bridge)."""
    return ["--json", "resume", session_id, "--require-agent-hosting", "--strict"]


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
) -> str | None:
    """Read current Bridge session status without mutating it."""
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
        status = payload.get("status")
        if isinstance(status, str) and status:
            return status.casefold()
    return None


def strict_resume_dormant_session(
    exe: list[str], session_id: str, *, timeout: float
) -> Literal["resumed", "ambiguous", "refused"]:
    """Wake an exact dormant ACP session in place without permitting replacement."""
    from .procutil import run_background_capture

    resumed = run_background_capture(
        [*exe, *strict_resume_arguments(session_id)],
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
        return "resumed"
    return "refused"


def _ensure_queued_duplicate_awake(
    exe: list[str],
    session_id: str,
    *,
    policy: StartupTimeouts,
    unavailable_exc: type[Exception],
) -> None:
    """Ensure a session holding a queued duplicate receipt is actually running, not stopped."""
    status = _probe_session_status(
        exe, session_id, timeout=min(policy.communication, policy.process),
    )
    if status in {"idle", "busy", "running", "starting"}:
        return
    if status == "stopped":
        wake = strict_resume_dormant_session(
            exe, session_id, timeout=min(policy.process, 180.0),
        )
        if wake == "resumed":
            return
        raise unavailable_exc(
            f"Bridge queued duplicate receipt on stopped session {session_id} could not be "
            "woken; replacement is not authorized"
        )
    raise unavailable_exc(
        f"Bridge session {session_id} status ({status!r}) unproven for queued duplicate "
        "receipt; replacement is not authorized"
    )


def resume_worker_keyed(
    exe: list[str],
    session_id: str,
    prompt: str,
    *,
    idempotency_key: str,
    policy: StartupTimeouts,
    run_startup_fn: Callable[..., subprocess.CompletedProcess[str]],
    unavailable_exc: type[Exception],
) -> bool:
    """Deliver a continuation prompt via Bridge's durable keyed managed-message queue."""
    from .launch_debug import begin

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
        if (
            receipt.get("outcome") == "duplicate"
            and receipt.get("delivery_state") == "queued"
        ):
            _ensure_queued_duplicate_awake(
                exe, session_id, policy=policy, unavailable_exc=unavailable_exc,
            )
        return True

    completed = _send_once()
    if _accept(completed):
        return True
    if is_keyed_session_stopped(completed):
        wake = strict_resume_dormant_session(
            exe, session_id, timeout=min(policy.process, 180.0),
        )
        if wake in {"resumed", "ambiguous"}:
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
