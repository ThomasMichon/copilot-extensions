"""Typed ``agent-bridge send`` outcomes and their refusal exit codes.

Every ``send --json`` result carries one ``outcome``. Successful operations keep the
path's existing keys and exit 0:

- ``delivered``: a prompt started a turn on a bridge-managed session.
- ``queued``: durably queued -- a ``--queue`` prompt behind a busy turn, or a
  live-session message with ``--delivery queue``.
- ``steered`` / ``interrupted``: a live-session message with that delivery.
- ``duplicate``: an identical ``--idempotency-key`` retry; ``message_id`` is the
  original message's, and nothing new was enqueued.
- ``accepted``: a keyed live message taken by an older daemon whose response
  has no ``duplicate`` field, so it can't say whether it matched an earlier
  request (``duplicate: null``); or an ordinary native ``--receipt-only`` read
  or explicit settlement proving historical admission only, without new delivery
  or completion.
- ``not_admitted``: explicit native-send settlement proved non-admission and
  durably excluded that original key. This is not a new prompt or retry permit.
- ``admitted`` / ``sdk_accepted`` / ``consumed``: current live receipt evidence,
  independent of requested urgency or whether a bounded reply wait settled.
- ``rejected``: terminal receiver refusal with original correlation and reason;
  neither SDK delivery nor consumption.

Refusals print ``{"outcome", "target", "retryable", "reason", "error"}`` and
exit with a distinct code, so a caller never parses text:

- ``refused_busy`` (75): the target is running a turn (no ``--force``/``--queue``).
- ``refused_unavailable`` (69): the target isn't a fresh, current live session
  (``not_found``, ``stale``, ``superseded``, ``expected_mismatch``), or its daemon
  lacks the requested capability (``unsupported_protocol``).
- ``refused_conflict`` (65): the idempotency key is bound to a different request.
- ``refused_invalid`` (2): invalid input or an incompatible requested mode; no
  message is submitted by that invocation.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
import json
import sys
from typing import Any, Callable, Iterator, cast

SEND_BUSY_EXIT = 75
SEND_UNAVAILABLE_EXIT = 69
SEND_CONFLICT_EXIT = 65

_EXIT_CODES = {
    "refused_invalid": 2,
    "refused_busy": SEND_BUSY_EXIT,
    "refused_unavailable": SEND_UNAVAILABLE_EXIT,
    "refused_conflict": SEND_CONFLICT_EXIT,
}
_LIVE_DELIVERY_OUTCOMES = {"queue": "queued", "steer": "steered", "interrupt": "interrupted"}

#: The real stdout while a ``--json`` send runs (progress text goes to stderr).
_json_stdout: Any = None
_send_target: ContextVar[str | None] = ContextVar("bridge_send_target", default=None)


def current_send_target() -> str | None:
    """Return the active ``send`` target when executing inside a send command."""
    return _send_target.get()


@contextlib.contextmanager
def send_context(target: str | None) -> Iterator[None]:
    """Bind the active ``send`` target so custody timeouts emit typed refusals."""
    token = _send_target.set("" if target is None else str(target))
    try:
        yield
    finally:
        _send_target.reset(token)


class SendRefused(Exception):
    """A send the bridge refused; carries its typed outcome."""

    def __init__(self, outcome: str, *, reason: str, error: str, retryable: bool,
                 target: str | None = None) -> None:
        super().__init__(error)
        self.outcome = outcome
        self.reason = reason
        self.error = error
        self.retryable = retryable
        self.target = target

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.outcome]

    def payload(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "target": self.target, "retryable": self.retryable,
                "reason": self.reason, "error": self.error}


def live_outcome(result: dict[str, Any], delivery: str, *, duplicate_known: bool = True) -> str:
    """``duplicate_known`` is False for a keyed send to a daemon too old to say
    whether it matched an earlier request: then the outcome is ``accepted``."""
    if result.get("duplicate"):
        return "duplicate"
    if not duplicate_known:
        return "accepted"
    receipt = result.get("receipt") or {}
    if receipt.get("stage") in {
        "admitted", "sdk_accepted", "consumed", "rejected",
        "control_started", "control_completed", "unknown",
    }:
        return cast(str, receipt["stage"])
    return _LIVE_DELIVERY_OUTCOMES.get(delivery, "queued")


def prompt_outcome(result: dict[str, Any]) -> str:
    return "queued" if result.get("queued") else "delivered"


def refusal_from_live_error(exc: Any, target: str) -> SendRefused | None:
    """Map live-message availability/capability refusals; ``None`` otherwise."""
    status, detail = getattr(exc, "status", None), str(getattr(exc, "detail", "") or exc)
    if status == 404:
        return SendRefused("refused_unavailable", reason="not_found", error=detail,
                           retryable=False, target=target)
    if status == 426:
        return SendRefused("refused_unavailable", reason="unsupported_protocol", error=detail,
                           retryable=False, target=target)
    if status != 409:
        return None
    raw_detail = getattr(exc, "detail", None)
    if isinstance(raw_detail, dict) and raw_detail.get("code") == "retained_inbox_refused":
        return SendRefused("refused_unavailable", reason="retained_inbox_refused", error=detail,
                           retryable=False, target=target)
    if "idempotency key" in detail:
        return SendRefused("refused_conflict", reason="idempotency_conflict", error=detail,
                           retryable=False, target=target)
    if "superseded" in detail:
        return SendRefused("refused_unavailable", reason="superseded", error=detail,
                           retryable=True, target=target)
    if "no longer fresh" in detail:
        return SendRefused("refused_unavailable", reason="stale", error=detail,
                           retryable=True, target=target)
    if "expected live session" in detail:
        return SendRefused("refused_unavailable", reason="expected_mismatch", error=detail,
                           retryable=False, target=target)
    return None


def emit(payload: dict[str, Any]) -> None:
    """Print one ``send --json`` result to the real stdout."""
    print(json.dumps(payload, indent=2, default=str), file=_json_stdout or sys.stdout)


def run_send(args: Any, send: Callable[[Any], None]) -> None:
    """Run ``send`` and turn a refusal into its exit code (and, with ``--json``,
    its typed payload). Under ``--json`` progress text goes to stderr, so stdout
    is exactly one JSON document."""
    global _json_stdout
    from .client import BridgeClientError
    from .startup_observation import StartupObservationError

    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", None)
    previous = _json_stdout
    if as_json:
        _json_stdout = sys.stdout
    try:
        try:
            with (
                send_context(target),
                contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext(),
            ):
                send(args)
        except BridgeClientError as exc:
            if (
                getattr(args, "plugin_context_stdin", False) and as_json
                and exc.status == 409 and isinstance(exc.detail, dict)
                and exc.detail.get("code") == "plugins_not_ready"
            ):
                raise SendRefused(
                    "refused_unavailable", reason="plugins_not_ready", error=str(exc.detail),
                    retryable=True, target=target,
                ) from exc
            if exc.status != 404:
                raise
            # The target vanished after it was resolved (e.g. while resuming it).
            raise SendRefused("refused_unavailable", reason="not_found", retryable=False,
                              target=target, error=str(exc.detail)) from exc
    except StartupObservationError as exc:
        print(f"[UNKNOWN] {exc}", file=sys.stderr, flush=True)
        bridge = getattr(args, "_bridge_send_identity", None)
        if not as_json and isinstance(bridge, dict):
            print(
                f"    host: {bridge.get('host') or 'local'}; managed owner: {bridge.get('managed_session_id')}; "
                f"registered inbox: {bridge.get('registered_session_id')}; "
                f"sender: {bridge.get('sender')}; "
                f"native: {bridge.get('session_id')}; invocation key: "
                f"{getattr(args, 'idempotency_key', None)}",
                file=sys.stderr,
                flush=True,
            )
        if as_json:
            payload = {
                "outcome": "unknown", "target": target, "retryable": False,
                "clock": exc.clock,
                "reason": exc.reason or f"startup_{exc.clock}_timeout", "phase": exc.phase,
                "elapsed_s": round(exc.elapsed, 3),
            }
            if (
                (getattr(args, "expected_native_session_id", None) is not None
                 or getattr(args, "_bridge_send_identity", None) is not None)
                and getattr(args, "idempotency_key", None) is not None
            ):
                payload["idempotency_key"] = args.idempotency_key
            if getattr(args, "_bridge_send_identity", None) is not None:
                payload["bridge"] = args._bridge_send_identity
            emit(payload)
        sys.exit(70)
    except SendRefused as refused:
        refused.target = refused.target or target
        print(f"[FAIL] {refused.error}", file=sys.stderr)
        if as_json:
            payload = refused.payload()
            bridge = getattr(args, "_bridge_send_identity", None)
            if isinstance(bridge, dict) and bridge.get("host"):
                payload["bridge"] = bridge
                payload["idempotency_key"] = args.idempotency_key
            if getattr(args, "plugin_context_stdin", False) and refused.reason in {
                "startup_input", "startup_target", "startup_protocol", "unsupported_protocol",
                "plugins_not_ready",
            }:
                payload.update(owned_delivery_version=1, admission_status="not_admitted")
            emit(payload)
        sys.exit(refused.exit_code)
    except SystemExit as exc:
        if as_json and exc.code == SEND_BUSY_EXIT:
            emit(SendRefused("refused_busy", reason="busy", retryable=True, target=target,
                             error=f"target {target!r} is running a turn").payload())
        elif as_json and exc.code == SEND_UNAVAILABLE_EXIT:
            emit(SendRefused("refused_unavailable", reason="not_found", retryable=False, target=target,
                             error=f"{target!r} is not a known agent name or session").payload())
        raise
    finally:
        _json_stdout = previous
