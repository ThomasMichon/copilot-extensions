"""Prompt submission and target-resolution commands for ``agent-bridge``."""

from __future__ import annotations
import json

import argparse
import os
import re
import shutil as shutil
import socket
import subprocess as subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from . import session_start_cli, workspace_creation_cli
from .cli_mode_provider import _cmd_create_cli, _portable_provider_run as _portable_provider_run
from .client_protocol_floor import connection_refused, hold_protocol_floor

_connection_refused = connection_refused
_hold_protocol_floor = hold_protocol_floor

_COMPANION_SEED_HEADS_UP = (
    "Heads-up: you are an agent-bridge companion agent, not an agent-dispatch "
    "worker. Ordinary end-of-turn prose is fine here: the controlling agent "
    "reads it. Use dispatch-style lifecycle/tool calls only when your actual "
    "task explicitly asks for them."
)


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _read_prompt_from_file(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        print(f"[FAIL] --prompt-file: cannot read {path}: {exc}", file=sys.stderr)
        sys.exit(2)


def _resolve_prompt(args: argparse.Namespace, *, required: bool) -> str | None:
    if hasattr(args, "_resolved_prompt"):
        cached = getattr(args, "_resolved_prompt")
        if cached is not None or not required:
            return cast(str | None, cached)
    positional = getattr(args, "prompt", None)
    prompt_file = getattr(args, "prompt_file", None)
    if positional is not None and prompt_file:
        print(
            "[FAIL] Pass the prompt either as the positional argument or via "
            "--prompt-file, not both.",
            file=sys.stderr,
        )
        sys.exit(2)
    resolved: str | None = None
    if prompt_file:
        resolved = _read_prompt_from_file(prompt_file)
    elif positional == "-":
        # `send <target> -` is the conventional "read stdin"; sending a literal
        # "-" as the message is never what the caller meant.
        resolved = _read_prompt_from_file("-")
    elif positional is not None:
        resolved = cast(str, positional)
    elif required:
        print(
            "[FAIL] No prompt given. Provide it as the positional argument or "
            "via --prompt-file <path> (or --prompt-file - to read stdin).",
            file=sys.stderr,
        )
        sys.exit(2)
    setattr(args, "_resolved_prompt", resolved)
    return resolved


def _companion_seed_prompt(prompt: str | None) -> str | None:
    text = (prompt or "").strip()
    if not text:
        return prompt
    return f"{_COMPANION_SEED_HEADS_UP}\n\n{text}"


def _cmd_send(args: argparse.Namespace) -> None:
    if getattr(args, "idem_key", None) is not None:
        from .cli_convergence import run_converged_send

        run_converged_send(args, _cmd_send_inner)
        return
    _cmd_send_inner(args)


def _cmd_send_inner(args: argparse.Namespace) -> None:
    from .send_outcome import run_send
    from .startup_observation import observing_send

    with observing_send(args):
        run_send(args, _send)


def _send(args: argparse.Namespace) -> None:
    from .send_outcome import SendRefused
    from .startup_observation import configure_client, validate_options

    validate_options(args)
    from .bridge_send_cli import selected as bridge_selected, send as send_bridge

    if bridge_selected(args):
        send_bridge(args)
        return
    if getattr(args, "settle_native_send", False):
        from .native_send_settlement_cli import send as settle_native_send
        settle_native_send(args)
        return
    core = _core()
    if getattr(args, "wait_delivery", False):
        from .live_message_models import validate_live_reply_timeout

        try:
            validate_live_reply_timeout(args.wait_timeout)
        except ValueError as exc:
            raise SendRefused("refused_invalid", reason="invalid_wait_timeout", retryable=False,
                              target=args.target, error=f"--wait-timeout {exc}") from exc
        if any(getattr(args, field, False) for field in (
            "live_exact_notify", "live_receipt_only", "live_exact", "native_invocation_file",
            "receipt_only", "expected_native_session_id",
            "plugin_context_stdin",
        )):
            raise SendRefused("refused_invalid", reason="delivery_wait_target", retryable=False,
                              target=args.target, error="--wait requires an ordinary live-session send")
    if getattr(args, "no_resume", False) and (
        not getattr(args, "expected_native_session_id", None)
        or not getattr(args, "idempotency_key", None)
        or getattr(args, "native_invocation_file", None) is not None
        or any(getattr(args, field, False) for field in (
            "live_exact_notify", "live_receipt_only", "live_exact",
        ))
    ):
        raise SendRefused("refused_invalid", reason="invalid_no_resume_options", retryable=False,
                          target=args.target, error="--no-resume requires a keyed ordinary native send")
    if getattr(args, "live_exact_notify", False):
        from .live_exact_notify import send
        send(args)
        return
    if getattr(args, "live_receipt_only", False) or getattr(args, "live_exact", False):
        from .live_keyed_receipt import send
        send(args)
        return
    if getattr(args, "native_invocation_file", None) is not None:
        from .native_keyed_client import send as send_keyed_native, validate_options
        from .hosting_admission_cli import configure_client as configure_hosting
        validate_options(args)
        client = core._get_client(ensure=False) if getattr(args, "receipt_only", False) else core._get_client()
        configure_hosting(client, args)
        send_keyed_native(args, client)
        return
    if getattr(args, "receipt_only", False):
        from .native_send_receipt import send as observe_receipt
        observe_receipt(args)
        return
    if getattr(args, "new", False):
        print(
            "[FAIL] `agent-bridge send --new` has been removed. `send` always "
            "reuses (and resumes) this caller's existing session.\n"
            "       For a brand-new session, use:\n"
            f"         agent-bridge create {args.target} \"<prompt>\"",
            file=sys.stderr,
        )
        sys.exit(2)
    native = getattr(args, "expected_native_session_id", None)
    key = getattr(args, "idempotency_key", None)
    if native is not None and key is not None:
        from .client import BridgeConnectionError
        from .native_bound_prompt import NativeSendNotAttempted

        try:
            client = core._get_client(require_available=True)
        except BridgeConnectionError as exc:
            raise NativeSendNotAttempted(args.target, native, key, str(exc)) from exc
    else:
        client = core._get_client()
    configure_client(client, args)
    from .hosting_admission_cli import configure_client as configure_hosting
    configure_hosting(client, args)
    min_protocol = getattr(args, "min_daemon_protocol", None)
    if min_protocol and not client.daemon_supports(min_protocol):
        if getattr(args, "plugin_context_stdin", False):
            raise SendRefused(
                "refused_unavailable", reason="unsupported_protocol", retryable=False,
                target=args.target, error="prepared startup requires daemon protocol 41",
            )
        print(f"[FAIL] The running bridge daemon predates protocol {min_protocol}; "
              "update agent-bridge, restart its daemon, then send again.", file=sys.stderr)
        sys.exit(3)
    if min_protocol:
        _hold_protocol_floor(client, min_protocol)
    target = args.target
    prompt = _resolve_prompt(args, required=True)
    assert prompt is not None
    if getattr(args, "plugin_context_stdin", False):
        from .plugin_readiness import PluginReadinessRequest
        from .protocol import PLUGIN_READINESS_PROTOCOL_VERSION
        if getattr(args, "expected_native_session_id", None) is not None:
            raise SendRefused("refused_invalid", reason="startup_target", retryable=False,
                              target=target, error="prepared startup is a live CLI message, not an ACP turn")

        if getattr(args, "prompt_file", None) != "-" or not getattr(args, "idempotency_key", None):
            raise SendRefused("refused_invalid", reason="startup_input", retryable=False,
                              target=target, error="plugin context requires stdin and an operation key")
        try:
            envelope = json.loads(prompt)
            context = envelope["plugin_context"]
            prompt = envelope["prompt"]
            if (
                type(context.get("version")) is not int or context["version"] != 1
                or context.get("acp_only_sources") or not isinstance(prompt, str)
            ):
                raise ValueError("invalid native CLI context")
            args.plugin_readiness = PluginReadinessRequest(
                owner="bridge", cwd=context["cwd"], plugins=context["plugins"],
            ).model_dump()
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SendRefused("refused_invalid", reason="startup_input", retryable=False,
                              target=target, error="invalid prepared plugin context") from exc
        if not client.daemon_supports(PLUGIN_READINESS_PROTOCOL_VERSION):
            raise SendRefused("refused_unavailable", reason="startup_protocol", retryable=False,
                              target=target, error="prepared startup requires daemon protocol 41")
        _hold_protocol_floor(client, PLUGIN_READINESS_PROTOCOL_VERSION)
        args.delivery = "queue"

    if getattr(args, "expected_native_session_id", None) is not None:
        if any(getattr(args, option, False) for option in ("force", "queue", "new")):
            raise SendRefused(
                "refused_unavailable", reason="invalid_native_fence_options", retryable=False,
                target=target, error="native-bound send cannot force, queue, or create a session",
            )
        core._submit_and_stream(client, args, target, prompt, caller_id=core._caller_id_for(args))
        return

    from .bridge_uuid_resolution import is_bare_uuid
    from .client import BridgeClientError
    from .live_peer_address import peer_target_after_lookup

    bare_uuid = is_bare_uuid(target)
    if bare_uuid:
        if getattr(args, "force", False) or getattr(args, "queue", False):
            raise SendRefused(
                "refused_invalid",
                reason="bridge_send_options",
                retryable=False,
                target=target,
                error="bare session UUID targets do not support --force replacement or --queue fallback",
            )
        verify_custody = getattr(core, "_verify_caller_custody", None)
        if callable(verify_custody):
            verify_custody()

    try:
        live = client.resolve_live_session(target)
    except BridgeClientError as exc:
        if not (
            target.startswith("live:") and exc.status == 503
            and exc.detail == "owner_source_unavailable"
        ):
            raise
        # This read is local. The qualified address names the admission owner.
        live = None
    if bare_uuid and live:
        live_sid = live.get("session_id")
        if not isinstance(live_sid, str) or live_sid.lower() != target.lower():
            live = None
    address = peer_target_after_lookup(target, prompt, live=bool(live))
    from .startup_observation import refuse_live_target
    refuse_live_target(live, address, target)
    if live:
        expected_session_id = getattr(args, "expected_session_id", None)
        # The delivery carries expected_session_id, which an alias-aware daemon checks
        # atomically when enqueuing. Two lookups here could straddle a rollover that
        # moves both handles, and refuse a send to the very session expected, so
        # this client-side precheck is only for older daemons.
        from .protocol import LIVE_SESSION_ALIAS_PROTOCOL_VERSION

        precheck = expected_session_id and not client.daemon_supports(LIVE_SESSION_ALIAS_PROTOCOL_VERSION)
        expected = (client.resolve_live_session(expected_session_id) or {}).get(
            "session_id") if precheck else None
        if precheck and live["session_id"] not in (expected_session_id, expected):
            raise SendRefused(
                "refused_unavailable", reason="expected_mismatch", retryable=False, target=target,
                error=(f"Target {target!r} now resolves to session {live['session_id']!r}, "
                       f"not expected session {expected_session_id!r}."),
            )
        if not prompt.strip():
            # An empty envelope still costs the receiver a whole model turn.
            print(
                "[FAIL] Refusing to deliver an empty message to a live session "
                "(did the --prompt-file input arrive?).",
                file=sys.stderr,
            )
            sys.exit(2)
        target_session_id = (
            str(expected_session_id)
            if getattr(args, "exact_session", False) and expected_session_id
            else live["session_id"]
        )
        _deliver_to_live_session(client, args, target_session_id, prompt)
        return
    if address is not None:
        if getattr(args, "wait_delivery", False):
            raise SendRefused("refused_unavailable", reason="delivery_wait_remote", retryable=False,
                              target=target, error="remote delivery waiting is not supported; no message sent")
        if getattr(args, "plugin_context_stdin", False):
            raise SendRefused("refused_unavailable", reason="startup_target", retryable=False,
                              target=target, error="prepared startup requires the registered native session")
        _deliver_to_live_session(client, args, target, prompt, remote_address=address)
        return
    if getattr(args, "expected_session_id", None):
        raise SendRefused(
            "refused_unavailable", reason="not_found", retryable=False, target=target,
            error=f"Target {target!r} has no live session matching {args.expected_session_id!r}.",
        )

    if getattr(args, "wait_delivery", False):
        raise SendRefused("refused_unavailable", reason="delivery_wait_target", retryable=False,
                          target=target, error="--wait requires a registered live session; no message sent")
    if getattr(args, "plugin_context_stdin", False):
        raise SendRefused("refused_unavailable", reason="startup_target", retryable=False,
                          target=target, error="prepared startup cannot fall back to ACP or create a session")
    if bare_uuid:
        from .bridge_send_cli import resolve_send_target

        row, effective_host = resolve_send_target(client, args, core=core)
        native = row.get("session_id")
        if not isinstance(native, str) or not native:
            raise SendRefused(
                "refused_unavailable",
                reason="bridge_send_unavailable",
                retryable=False,
                target=target,
                error="selected bridge has no existing conversation",
            )
        if effective_host:
            if any(
                getattr(args, name, None)
                for name in ("wait_reply", "wait_delivery", "notify", "status_check", "interrupt")
            ) or getattr(args, "kind", None) not in (None, "prompt") or getattr(args, "delivery", None) not in (None, "steer"):
                raise SendRefused(
                    "refused_invalid",
                    reason="bridge_send_options",
                    retryable=False,
                    target=target,
                    error="remote bare-UUID sends support ordinary prompts only; omit specialized live-delivery flags",
                )
            from .bridge_remote_send_cli import send as send_remote

            if row.get("status") != "running":
                raise SendRefused(
                    "refused_unavailable",
                    reason="bridge_send_unavailable",
                    retryable=False,
                    target=target,
                    error="selected bridge has no running conversation",
                )
            if (row.get("route") or {}).get("host") != effective_host:
                raise SendRefused(
                    "refused_unavailable",
                    reason="bridge_selection_unavailable",
                    retryable=False,
                    target=target,
                    error="selected Bridge host changed",
                )
            remote_args = argparse.Namespace(**vars(args))
            remote_args.host = effective_host
            try:
                send_remote(client, remote_args, row, prompt)
            finally:
                if hasattr(remote_args, "_bridge_send_identity"):
                    args._bridge_send_identity = remote_args._bridge_send_identity
                if getattr(remote_args, "idempotency_key", None) is not None:
                    args.idempotency_key = remote_args.idempotency_key
            return
        registered = row.get("registered_session_id")
        if isinstance(registered, str) and registered == native:
            _deliver_to_live_session(client, args, registered, prompt)
            return
        managed = row.get("managed_session_id")
        if isinstance(managed, str) and managed:
            if any(
                getattr(args, name, None)
                for name in ("wait_reply", "wait_delivery", "notify", "status_check", "interrupt")
            ) or getattr(args, "kind", None) not in (None, "prompt") or getattr(args, "delivery", None) not in (None, "steer"):
                raise SendRefused(
                    "refused_invalid",
                    reason="bridge_send_options",
                    retryable=False,
                    target=target,
                    error="managed bare-UUID targets do not support live-inbox delivery flags",
                )
            core._submit_and_stream(
                client, args, managed, prompt, caller_id=core._caller_id_for(args),
            )
            return
        raise SendRefused(
            "refused_unavailable",
            reason="bridge_send_unavailable",
            retryable=False,
            target=target,
            error="selected bridge has no running admission owner; bare UUID resolution does not launch or resume sessions",
        )
    caller_id = core._caller_id_for(args)
    session_id = core._resolve_target(
        client, target, force=getattr(args, "force", False), caller_id=caller_id,
    )
    if not getattr(args, "full_history", False):
        _mark_resume_if_behind(client, session_id, caller_id=caller_id)
    core._submit_and_stream(client, args, session_id, prompt, caller_id=caller_id)


_SAFE_SENDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")
_DISALLOWED_SENDER_CHARS = re.compile(r"[^A-Za-z0-9._:@-]+")
_MAX_SENDER_LABEL_LENGTH = 128
_FALLBACK_SENDER_LABEL = "unknown-sender"
_UNSET = object()


def _sanitize_sender_label(value: object) -> str | None:
    """Return a deterministic valid ASCII display label, or None if unusable."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if (
        len(candidate) <= _MAX_SENDER_LABEL_LENGTH
        and candidate != "__default__"
        and _SAFE_SENDER_ID.fullmatch(candidate) is not None
    ):
        return candidate
    sanitized = _DISALLOWED_SENDER_CHARS.sub("-", candidate)
    sanitized = sanitized.lstrip("._:@-").rstrip("-")
    if len(sanitized) > _MAX_SENDER_LABEL_LENGTH:
        sanitized = sanitized[:_MAX_SENDER_LABEL_LENGTH].rstrip("-")
    if (
        not sanitized
        or sanitized == "__default__"
        or _SAFE_SENDER_ID.fullmatch(sanitized) is None
    ):
        return None
    return sanitized


def _caller_worktree_handle() -> str | None:
    wt_dir = _core()._worktrees_get("worktree-dir")
    if not wt_dir:
        return None
    cleaned = wt_dir.strip().rstrip("/\\")
    if not cleaned or (len(cleaned) == 2 and cleaned[1] == ":"):
        return None
    return re.split(r"[/\\]", cleaned)[-1] or None


def _cached_caller_worktree_handle(args: argparse.Namespace) -> str | None:
    cached = getattr(args, "_cached_caller_worktree_handle", _UNSET)
    if cached is not _UNSET:
        return cast(str | None, cached)
    try:
        handle = _caller_worktree_handle()
    except (OSError, subprocess.SubprocessError, TimeoutError, UnicodeError, RuntimeError):
        handle = None
    try:
        args._cached_caller_worktree_handle = handle
    except (AttributeError, TypeError):
        pass
    return handle


def _live_reply_to(args: argparse.Namespace) -> str | None:
    pinned = getattr(args, "_pinned_reply_to", _UNSET)
    if pinned is not _UNSET:
        return cast(str | None, pinned)
    from .live_peer_address import caller_reply_address
    return caller_reply_address(
        args,
        lambda: _core()._get_client(),
        lambda: _cached_caller_worktree_handle(args),
    )


def _live_sender_label(args: argparse.Namespace) -> str:
    explicit = getattr(args, "sender", None)
    if explicit:
        return cast(str, explicit)
    pinned = getattr(args, "_pinned_sender", None)
    if isinstance(pinned, str) and pinned:
        return pinned
    # Reuse the SAME worktree-handle resolution as _live_reply_to(), not
    # _get_caller_id() (which returns the raw `agent-worktrees get
    # worktree-dir` path). A mismatch here is exactly the bug this guards
    # against: the receiver's rendered envelope shows `from="<this value>"`,
    # and without explicit reply-to guidance an agent naturally tries
    # `send <from> ...` first. A raw directory path is never a valid send
    # target (the bridge resolves handles against the short worktree_id,
    # i.e. the basename) -- so sender and reply-to must agree.
    # Automatic lookup failures or unsupported characters fall back to a
    # deterministic valid ASCII display label (legibility only; never replaces
    # sender authentication or worktree custody checks).
    candidates: list[object] = [_cached_caller_worktree_handle(args), os.environ.get("USER")]
    try:
        candidates.append(socket.gethostname())
    except OSError:
        pass
    candidates.append(os.environ.get("USERNAME"))
    for raw in candidates:
        label = _sanitize_sender_label(raw)
        if label is not None:
            return label
    return _FALLBACK_SENDER_LABEL


def _live_message_kind(args: argparse.Namespace) -> str:
    if getattr(args, "notify", False):
        return "notify"
    if getattr(args, "status_check", False):
        return "status-check"
    return getattr(args, "kind", None) or "prompt"


def _live_message_delivery(args: argparse.Namespace) -> str:
    if getattr(args, "steer", False):
        return "steer"
    if getattr(args, "interrupt", False):
        return "interrupt"
    # "steer" (not "queue") is the fallback for a caller that omits the
    # `--delivery` attribute entirely (e.g. a namespace built by hand rather
    # than argparse) -- a queued message against a busy agent can sit for a
    # long turn before the receiver ever sees it, which defeats the point of
    # live inter-agent messaging (ACP interop, agent-to-agent sends). Pass
    # `--delivery queue` explicitly to opt back into queueing.
    return getattr(args, "delivery", None) or "steer"


def _deliver_to_live_session(client: Any, args: argparse.Namespace, session_id: str, prompt: str,
                             *, remote_address: Any = None) -> None:
    from .live_message_cli import deliver_to_live_session

    return deliver_to_live_session(
        client, args, session_id, prompt, core=_core(), remote_address=remote_address,
    )


def _handed_off_unnamed(client: Any, session_id: str) -> bool:
    """Whether a successful submit to an older daemon (one that doesn't name the
    session that took the prompt) was taken by a successor: the target then
    already reads stopped. A current daemon always names it, so it's not asked."""
    from .client import BridgeClientError
    from .protocol import COOPERATIVE_STOP_PROTOCOL_VERSION

    if client.daemon_supports(COOPERATIVE_STOP_PROTOCOL_VERSION):
        return False
    try:
        return (client.get_session(session_id) or {}).get("status") == "stopped"
    except BridgeClientError:
        return False


def _submit_and_stream(
    client: Any,
    args: argparse.Namespace,
    session_id: str,
    prompt: str,
    *,
    caller_id: str | None,
    submitted_result: dict[str, Any] | None = None,
) -> None:
    core = _core()
    from .send_outcome import emit, prompt_outcome

    queue = getattr(args, "queue", False)
    from .client import BridgeClientError

    try:
        expected_native = getattr(args, "expected_native_session_id", None)
        if submitted_result is not None:
            result = submitted_result
        elif expected_native is not None:
            from .native_bound_prompt import submit_native_bound_prompt
            native_options: dict[str, Any] = {}
            if getattr(args, "idempotency_key", None) is not None:
                native_options["idempotency_key"] = args.idempotency_key
            if getattr(args, "no_resume", False):
                native_options["no_resume"] = True
            result = submit_native_bound_prompt(
                client, session_id, prompt, caller_id=caller_id,
                expected_native_session_id=expected_native,
                **native_options,
            )
        else:
            result = client.submit_prompt(
                session_id,
                prompt,
                queue=queue,
                caller_id=caller_id,
                request_timeout=core._startup_request_timeout(resume=True, fresh_fallback=True),
            )
    except BridgeClientError as exc:
        if exc.status == 404:
            # The session vanished between resolving it and this submit.
            from .send_outcome import SendRefused

            raise SendRefused("refused_unavailable", reason="not_found", retryable=False,
                              target=session_id, error=str(exc.detail)) from exc
        if exc.status != 409:
            raise
        # A turn started between the busy check and this submit: the same
        # refusal as a busy target, not a generic HTTP failure.
        print(f"[BUSY] Session {session_id} started a turn before this prompt arrived: {exc.detail}",
              file=sys.stderr)
        sys.exit(core._SEND_BUSY_EXIT)

    # A prompt-triggered handoff delivers to a successor: report, and follow, the
    # session that actually took the prompt. A daemon older than generation 25
    # doesn't name it; if the target reads stopped right after a successful
    # submit, a handoff took the prompt elsewhere, so say so rather than report
    # (or stream) the retired predecessor as if it had run it.
    if "session_id" not in result and _handed_off_unnamed(client, session_id):
        print(f"[!] Session {session_id} handed this prompt to a successor this agent-bridge "
              "daemon doesn't name (update the daemon to follow it)", file=sys.stderr)
        if args.json:
            emit({**result, "session_id": None, "handed_off_from": session_id, "connection": None,
                  "outcome": prompt_outcome(result)})
        return
    session_id = result.get("session_id") or session_id
    if result.get("queued"):
        ident = core._connection_identity(client, session_id)
        if args.json:
            emit({"session_id": session_id, "connection": ident, **result,
                  "outcome": prompt_outcome(result)})
            return
        pos = result.get("position")
        qid = result.get("queue_id")
        print(
            f"[~] Session {session_id} busy -- prompt queued durably "
            f"(id {qid}, position {pos}). It sends when the current turn settles."
        )
        core._print_connection_identity(ident)
        return

    turn_index = result.get("turn_index", 0)
    ident = core._connection_identity(client, session_id)

    if args.json:
        emit({"session_id": session_id, "connection": ident, **result,
              "outcome": prompt_outcome(result)})
        return

    print(f"[>] Session {session_id} -- turn {turn_index}")
    core._print_connection_identity(ident)

    if args.no_wait:
        print("[>] Prompt submitted (--no-wait)")
        return

    timeouts = core._phased_timeouts()
    renderer = core._make_renderer(args)
    core._stream_feed(
        client,
        session_id,
        caller_id=caller_id,
        renderer=renderer,
        command_timeout=timeouts.command,
    )


class _AgentSessionConflict(Exception):
    def __init__(self, agent_name: str, existing_session_id: str) -> None:
        self.agent_name = agent_name
        self.existing_session_id = existing_session_id
        super().__init__(f"Agent '{agent_name}' already has an active session {existing_session_id}")


def _busy_session_message(
    client: Any, session_id: str, agent_name: str, caller_id: str | None,
) -> str:
    st: dict[str, Any] = {}
    try:
        st = client.get_session_status(session_id, caller_id=caller_id)
    except Exception:
        pass
    name = st.get("name", "")
    turns = st.get("turn_count", 0)
    behind = st.get("behind", 0)
    active = st.get("active_tool") or {}
    lines = [
        f"[BUSY] Agent '{agent_name}' session {session_id}"
        f"{f' ({name})' if name else ''} is running a turn -- the bridge cannot "
        "deliver a second prompt mid-turn.",
    ]
    if active:
        el = active.get("elapsed_s")
        elapsed = f" ({round(el)}s)" if el is not None else ""
        lines.append(f"  in flight: {active.get('title') or 'a tool call'}{elapsed}")
        if active.get("command"):
            lines.append(f"             {active['command']}")
    else:
        lines.append("  in flight: (between tool calls)")
    tail = f", {behind} new event(s) for you" if behind else ""
    lines.append(f"  turns so far: {turns}{tail}")
    lines.append("  Decide -- it may already be doing what you need:")
    lines.append(f"    - WAIT / OBSERVE:  agent-bridge wait {session_id}     (block until the turn settles, then re-send)")
    lines.append(f"                       agent-bridge read {session_id} --tail 30   (peek without consuming)")
    lines.append(
        f"    - TAKE OVER:       agent-bridge end {session_id}, then re-send -- or re-run with --force (discards the in-flight turn's work)"
    )
    return "\n".join(lines)


def _resolve_known_session(
    client: Any, session_id: str, session: dict[str, Any], *,
    force: bool, caller_id: str | None = None,
) -> str:
    """Given an already-fetched session record, apply the shared idle/stopped/
    busy dispatch and return the session id to operate on (which the caller
    delivers to). Exits on an unrecoverable busy-without-force conflict."""
    core = _core()
    canonical_id = session.get("session_id")
    if isinstance(canonical_id, str) and canonical_id:
        session_id = canonical_id
    status = session.get("status", "")
    if status == "idle":
        from .startup_observation import ready
        ready()
        return session_id
    if status == "stopped":
        from .send_outcome import SendRefused

        raise SendRefused(
            "refused_unavailable", reason="resume_required", retryable=False,
            target=session_id,
            error=f"Session {session_id} is dormant; explicitly resume it before sending",
        )
    agent = session.get("agent_name") or ""
    if not force:
        print(
            _busy_session_message(client, session_id, agent or session_id, session.get("caller_id")),
            file=sys.stderr,
        )
        sys.exit(core._SEND_BUSY_EXIT)
    if not agent:
        print(
            f"[FAIL] Session {session_id} has no agent recorded; cannot create a "
            "replacement. The existing session is retained.",
            file=sys.stderr,
        )
        sys.exit(1)
    from .session_start_cli import _prepare_caller_context, _prepare_sender_preference

    sender_preference = _prepare_sender_preference(client, agent)
    caller_context = _prepare_caller_context(client, agent, caller_id)
    print(f"[>] --force: ending busy session {session_id} to take over...")
    try:
        client.end_session(session_id)
    except Exception:
        pass
    return cast(str, core._start_agent_session(
        client, agent, force=False, sender_preference=sender_preference,
        caller_id=caller_context.caller_id, caller_context=caller_context,
    ))


def _resolve_target(
    client: Any,
    target: str,
    *,
    force_new: bool = False,
    refuse_on_conflict: bool = False,
    force: bool = False,
    model: str | None = None,
    effort: str | None = None,
    charter: str | None = None, target_dir: str | None = None,
    subdir: str | None = None, plugin_policy: str | None = None,
    worktree_id: str | None = None, project: str | None = None,
    caller_id: str | None = None,
    anchor_direct: bool = False, anchor_break_glass: str | None = None,
) -> str:
    core = _core()
    from .client import BridgeClientError

    try:
        session = client.get_session(target)
        if session:
            return _resolve_known_session(client, target, session, force=force, caller_id=caller_id)
    except BridgeClientError as exc:
        if exc.status != 404:
            raise

    from .startup_observation import refuse_missing
    refuse_missing(target)

    # Resolve worktree handles before agent-name matching (copilot-extensions#2247),
    # scoping completeness checks when the caller targets a specific project/agent.
    scope, preloaded_agents = session_start_cli._resolve_target_scope(
        client, target, force_new=force_new, project=project,
        target_dir=target_dir, worktree_id=worktree_id,
    )
    worktree_session_id = (
        core._resolve_read_worktree_session(client, target, **scope)
        if scope else core._resolve_read_worktree_session(client, target)
    )
    if worktree_session_id:
        try:
            session = client.get_session(worktree_session_id)
        except BridgeClientError as exc:
            if exc.status != 404:
                raise
            session = None
        if session:
            return _resolve_known_session(
                client, worktree_session_id, session, force=force, caller_id=caller_id,
            )

    agents = preloaded_agents if preloaded_agents is not None else session_start_cli._read_agent_inventory(client)

    matches = _match_agents(target, agents)
    if len(matches) > 1:
        print(
            f"[FAIL] Agent name '{target}' is ambiguous -- it matches "
            f"{len(matches)} agents: {', '.join(matches)}.\n"
            "       Qualify it with a namespace (e.g. 'codespace:<name>') or "
            "use the exact name to disambiguate.",
            file=sys.stderr,
        )
        sys.exit(1)
    from . import subtree_targeting
    subtree_kw = subtree_targeting.subtree_kwargs(subdir, plugin_policy)
    if len(matches) == 1:
        return cast(str, core._start_agent_session(
            client, matches[0], force_new=force_new, refuse_on_conflict=refuse_on_conflict,
            force=force, model=model, effort=effort, charter=charter,
            target_dir=target_dir, worktree_id=worktree_id, agent_inventory=agents,
            caller_id=caller_id, **subtree_kw,
            **({"anchor_direct": anchor_direct, "anchor_break_glass": anchor_break_glass}
               if anchor_direct or anchor_break_glass is not None else {}),
        ))

    try:
        return cast(str, core._start_agent_session(
            client, target, force_new=force_new, refuse_on_conflict=refuse_on_conflict,
            force=force, model=model, effort=effort, charter=charter,
            target_dir=target_dir, worktree_id=worktree_id, agent_inventory=agents,
            caller_id=caller_id, **subtree_kw,
            **({"anchor_direct": anchor_direct, "anchor_break_glass": anchor_break_glass}
               if anchor_direct or anchor_break_glass is not None else {}),
        ))
    except BridgeClientError as exc:
        if exc.status != 404:
            print(f"[FAIL] {exc.detail}", file=sys.stderr)
            sys.exit(1)

    print(f"[FAIL] '{target}' is not a known agent name or session ID", file=sys.stderr)
    sys.exit(core._SEND_UNAVAILABLE_EXIT)


def _match_agents(target: str, agents: list[dict[str, Any]]) -> list[str]:
    matches: list[str] = []
    bare = ":" not in target
    target_key = target.casefold()
    for a in agents:
        name = a.get("name", "")
        if not name:
            continue
        forms = {name, *(a.get("aliases") or [])}
        if target_key in {form.casefold() for form in forms}:
            if name not in matches:
                matches.append(name)
            continue
        if bare:
            if a.get("bare_addressable", True) is False:
                continue
            bare_forms = {f.split(":", 1)[1].casefold() for f in forms if ":" in f}
            if target_key in bare_forms and name not in matches:
                matches.append(name)
    return matches


def _cmd_create(args: argparse.Namespace) -> None:
    anchor_direct, anchor_break_glass = session_start_cli.validate_anchor_create_args(args)
    dispatch_origin = workspace_creation_cli.validate_origin_arguments(args)
    worktree_writer = workspace_creation_cli.validate_arguments(args)
    if getattr(args, "detach", False) and not getattr(args, "cli", False):
        print("[FAIL] --detach requires --cli", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "receiving_support", None) and not getattr(args, "cli", False):
        print("[FAIL] --receiving-support requires --cli --detach", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "cli", False):
        if getattr(args, "require_agent_hosting", False):
            print("[FAIL] --require-agent-hosting is not supported with --cli", file=sys.stderr)
            sys.exit(2)
        if getattr(args, "subdir", None) or getattr(args, "plugin_policy", None):
            print("[FAIL] --subdir and --plugin-policy are not supported with --cli", file=sys.stderr)
            sys.exit(2)
        if getattr(args, "charter", None):
            print(
                "[FAIL] --charter is not supported with --cli: the CLI-mode "
                "venue verbs (agent-codespaces/agent-containers copilot) have "
                "no charter-binding flag -- drop --cli, or drop --charter.",
                file=sys.stderr,
            )
            sys.exit(2)
        _cmd_create_cli(
            args.target, _resolve_prompt(args, required=False),
            getattr(args, "driver", None),
            detach=getattr(args, "detach", False),
            worktree_id=getattr(args, "worktree_id", None),
            **({"receiving_support": args.receiving_support} if getattr(args, "receiving_support", None) else {}),
        )
        return
    core = _core()
    client = core._get_client()
    from .hosting_admission_cli import configure_client as configure_hosting
    configure_hosting(client, args)
    target = args.target
    caller_id = core._caller_id_for(args)

    from .client import BridgeClientError

    creation_key = getattr(args, "creation_key", None)
    if creation_key is not None:
        workspace_creation_cli.create(
            args, client, caller_id=caller_id, worktree_writer=worktree_writer,
            **({"dispatch_origin": dispatch_origin} if dispatch_origin is not None else {}),
        )
        return

    try:
        existing = client.get_session(target)
    except BridgeClientError as exc:
        if exc.status != 404:
            raise
        existing = None
    if existing:
        print(
            f"[FAIL] '{target}' is an existing session, not an agent. "
            f"`create` starts a fresh session.\n"
            f"       Continue it with:  agent-bridge send {target} \"<prompt>\"",
            file=sys.stderr,
        )
        sys.exit(2)
    if not anchor_direct:
        from .resume_handoff_cli import reject_singleton_create

        reject_singleton_create(client=client, target=target, match_agents=core._match_agents)

    from . import subtree_targeting
    try:
        session_id = core._resolve_target(
            client,
            target,
            force_new=True,
            refuse_on_conflict=True,
            model=getattr(args, "model", None),
            effort=getattr(args, "effort", None),
            charter=getattr(args, "charter", None),
            target_dir=getattr(args, "target_dir", None),
            **subtree_targeting.cli_kwargs(args),
            worktree_id=getattr(args, "worktree_id", None),
            project=getattr(args, "project", None),
            caller_id=caller_id,
            **({"anchor_direct": True, "anchor_break_glass": anchor_break_glass}
               if anchor_direct else {}),
        )
    except _AgentSessionConflict as conflict:
        sid = conflict.existing_session_id
        print(
            f"[FAIL] Agent '{conflict.agent_name}' already has an active "
            f"session {sid}. Only one session per CodeSpace is allowed.\n"
            f"       End it first:   agent-bridge end {sid}\n"
            f"       Then re-create: agent-bridge create {target} ...\n"
            f"       Or continue it: agent-bridge send {sid} \"<prompt>\"",
            file=sys.stderr,
        )
        sys.exit(1)

    session_id_file = getattr(args, "session_id_file", None)
    if session_id_file:
        try:
            _write_session_id_file(session_id_file, session_id)
        except OSError as exc:
            try:
                client.end_session(session_id, force=True)
            except Exception:
                pass
            print(f"[FAIL] Could not write --session-id-file {session_id_file!r}: {exc}", file=sys.stderr)
            sys.exit(1)
    if os.environ.get("CE_JOB_ID", "").strip():
        from .cli_convergence import record_created_session_artifact

        record_created_session_artifact(session_id, target=str(target))

    prompt = _resolve_prompt(args, required=False)
    if not prompt:
        ident = core._connection_identity(client, session_id)
        if args.json:
            session = client.get_session(session_id)
            ident["native_session_id"] = session.get("acp_session_id")
            ident["target_dir"] = session.get("target_dir")
            ready = session.get("status") == "idle" and session.get("turn_count") == 0
            core._json_out({"session_id": session_id, "connection": ident,
                            "ready": ready,
                            "status": "awaiting_first_prompt" if ready else session.get("status")})
        else:
            core._print_connection_identity(ident)
            print(f"[OK] Session {session_id} created -- send work with: agent-bridge send {session_id} \"<prompt>\"")
        return

    from .send_outcome import SendRefused

    try:
        core._submit_and_stream(
            client,
            args,
            session_id,
            _companion_seed_prompt(prompt),
            caller_id=caller_id,
        )
    except SendRefused as refused:
        print(f"[FAIL] {refused.error}", file=sys.stderr)
        sys.exit(refused.exit_code)


def _write_session_id_file(path_value: str, session_id: str) -> None:
    path = Path(path_value).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(session_id + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _mark_resume_if_behind(client: Any, session_id: str, *, caller_id: str | None) -> bool:
    try:
        info = client.get_cursor_info(session_id, caller_id=caller_id)
    except Exception:
        return False
    if info.get("last_acked_id", 0) != 0:
        return False

    try:
        session = client.get_session(session_id)
    except Exception:
        return False
    turn_count = session.get("turn_count", 0) or 0
    head = info.get("head_id", 0) or 0
    if turn_count <= 0 or head <= 0:
        return False

    try:
        client.ack_cursor(session_id, head, caller_id=caller_id)
    except Exception:
        return False
    print(
        f"[>] Resuming existing session {session_id} ({turn_count} prior turn(s)) -- earlier conversation hidden. "
        f"Run `agent-bridge read {session_id} --range 1-{head}` to view it, or "
        "`agent-bridge send --full-history` to replay it. For a clean session, "
        "end this one and use `agent-bridge create`."
    )
    return True


def register_session_targeting_commands(sub: argparse._SubParsersAction[Any]) -> None:
    core = _core()
    send_p = sub.add_parser("send", help="Send an ordinary prompt to an exact project bridge; specialized modes retain their existing selectors")
    from .hosting_admission_cli import add_argument as add_hosting_argument
    add_hosting_argument(send_p)
    send_p.add_argument("target", help="Exact workspace/native/managed identity; use --legacy-selector for prior agent/profile matching and implicit resume")
    send_p.add_argument("prompt", nargs="?", default=None, help="Prompt text to send (omit and use --prompt-file for multi-line prompts that shouldn't transit the shell's argv)")
    send_p.add_argument("--prompt-file", dest="prompt_file", default=None, metavar="PATH", help="Read the prompt from PATH (or '-' for stdin) instead of the positional argument. Use this for multi-line prompts to avoid shell argv mangling (e.g. PowerShell word-splitting a prompt at the first embedded double-quote). Mutually exclusive with the positional prompt.")
    send_p.add_argument("--sender", "--from", dest="sender", default=None, help="Attribution label when the target is a live interactive session (default: this caller's worktree/user). Legibility only, not routing.")
    send_p.add_argument("--reply-to", dest="reply_to", default=None, help="Routable peer reply address: live:<machine>:<project>:<worktree>, a legacy local worktree handle, or an exact session id. Defaults to the caller's registered qualified worktree address. Rendered as the envelope's reply-to.")
    send_p.add_argument("--kind", choices=["prompt", "notify", "status-check"], default="prompt", help="Typed intent when delivering to a live session: 'prompt' (a work directive, default) vs 'notify'/'status-check' (asks only for a terse out-of-band ack, never treated as new work).")
    send_p.add_argument("--notify", action="store_true", help="Shorthand for --kind notify (informational; no work expected).")
    send_p.add_argument("--status-check", dest="status_check", action="store_true", help="Shorthand for --kind status-check (asks for a terse status ack).")
    delivery_group = send_p.add_mutually_exclusive_group()
    delivery_group.add_argument("--delivery", choices=["queue", "steer", "interrupt"], default="steer", help="Delivery urgency when targeting a live session: steer (default) injects at the running turn's next step, queue sends after the current turn finishes (can take a long time against a busy agent), interrupt aborts the current turn first.")
    delivery_group.add_argument("--steer", action="store_true", help="Shorthand for --delivery steer when targeting a live session.")
    delivery_group.add_argument("--interrupt", action="store_true", help="Shorthand for --delivery interrupt when targeting a live session.")
    reply_group = send_p.add_mutually_exclusive_group()
    reply_group.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for response")
    reply_group.add_argument("--wait-reply", action="store_true", help="For live sessions, opt into a bounded post-consumption reply wait (default: return the send receipt immediately)")
    reply_group.add_argument("--wait", dest="wait_delivery", action="store_true",
                             help="Wait finitely for exact model-facing consumption or observed pending input, not turn completion (live sessions only)")
    from .live_delivery_client import wait_seconds

    send_p.add_argument("--wait-timeout", type=wait_seconds, default=120.0, metavar="SECONDS",
                        help="With --wait, maximum delivery wait (0..600 seconds; default 120). Accepted timeout/blocked is not failed send.")
    send_p.add_argument("--reply-timeout", type=float, default=120.0, metavar="SECONDS", help="With --wait-reply, maximum reply wait (0..600 seconds; default 120). A timeout is not a failed send.")
    from .startup_observation import add_arguments as add_startup_arguments
    add_startup_arguments(send_p)
    send_p.add_argument("--new", action="store_true", help=argparse.SUPPRESS)
    send_p.add_argument("--full-history", action="store_true", help="When resuming an existing session, replay its prior conversation instead of fast-forwarding past it (default hides the backlog and prints a marker)")
    send_p.add_argument("--force", action="store_true", help="If the target's session is busy running a turn, terminate that in-flight turn and start a fresh session to deliver this prompt (discards the in-flight turn's work). Without --force, a busy target is rejected with guidance to wait/observe or end it.")
    send_p.add_argument("--queue", action="store_true", help="If the target's session is busy, durably queue this prompt server-side (in the bridge's pending_prompts table) for FIFO delivery when the current turn settles -- surviving a caller remount and a bridge/host restart -- instead of rejecting it. The opposite of --force: it preserves the in-flight turn.")
    send_p.add_argument("--idempotency-key", help="stable producer key; retries return the original live-message id instead of enqueuing a duplicate")
    send_p.add_argument("--plugin-context-stdin", action="store_true",
                        help="Read a Bridge-owned prompt/prepared-context JSON envelope from --prompt-file -")
    send_p.add_argument("--expected-session-id", help="deliver only if the target still resolves to this exact live session id (checked again atomically when enqueuing)")
    send_p.add_argument("--min-daemon-protocol", type=int, default=None, metavar="N", help="send nothing (exit 3) unless the running daemon advertises HTTP protocol N or newer")
    send_p.add_argument("--expected-native-session-id", default=None, metavar="UUID", help="Admit an immediate prompt only to this exact running native conversation; never resume, recreate, queue, or hand off")
    from .native_keyed_client import add_arguments as add_native_keyed_arguments
    add_native_keyed_arguments(send_p)
    core._add_stream_args(send_p)
    from .bridge_send_cli import register as register_bridge_send
    register_bridge_send(send_p)
    send_p.set_defaults(func=_cmd_send)
    from .live_delivery_client import command as delivery_receipt

    receipt_p = sub.add_parser("delivery-receipt", help="Observe an existing message without resending")
    receipt_p.add_argument("target", help="Original live session id")
    receipt_p.add_argument("message_id", type=int)
    receipt_p.add_argument("--timeout", type=wait_seconds, default=0.0, help="Finite wait, 0..600 seconds")
    receipt_p.set_defaults(func=delivery_receipt)

    create_p = sub.add_parser("create", help="Create a fresh session for an agent (optionally send a first prompt). Refuses if a one-session-per-CodeSpace agent is busy.")
    add_hosting_argument(create_p)
    create_p.add_argument("target", help="Agent name (not a session ID)")
    create_p.add_argument("prompt", nargs="?", default=None, help="Optional first prompt to send to the new session")
    create_p.add_argument("--prompt-file", dest="prompt_file", default=None, metavar="PATH", help="Read the first prompt from PATH (or '-' for stdin) instead of the positional argument. Use this for multi-line prompts to avoid shell argv mangling (e.g. PowerShell word-splitting a prompt at the first embedded double-quote). Mutually exclusive with the positional prompt.")
    create_p.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for response")
    create_p.add_argument("--model", dest="model", default=None, metavar="MODEL", help="Run THIS session on MODEL (e.g. gpt-5.6-sol). Copilot ignores --model in ACP mode, so the bridge applies it per-session via session/set_config_option, at highest precedence over the daemon default model. Omit to keep the daemon's default model.")
    create_p.add_argument("--session-id-file", dest="session_id_file", default=None, metavar="PATH", help="Atomically write this process's exact created session id before streaming the first turn.")
    create_p.add_argument("--effort", dest="effort", default=None, metavar="EFFORT", help="Reasoning-effort override for THIS session (e.g. low|medium|high), applied the same per-session way as --model.")
    create_p.add_argument("--charter", dest="charter", default=None, metavar="AGENT", help="Optional .github/agents/<charter>.agent.md behavior overlay -- passed as Copilot's own --agent flag on the launched session, independent of TARGET (the venue this session spawns onto).")
    create_p.add_argument("--target-dir", dest="target_dir", default=None, metavar="PATH", help="Run this agent session in an existing checkout directory.")
    from . import subtree_targeting
    subtree_targeting.add_subtree_args(create_p)
    create_p.add_argument("--worktree-id", dest="worktree_id", default=None, metavar="ID", help="Bind the created session to an existing agent-worktrees worktree id.")
    create_p.add_argument("--anchor", dest="anchor_direct", action="store_true", default=False, help="Explicitly target a repository anchor root instead of allocating a managed worktree (requires --break-glass).")
    create_p.add_argument("--break-glass", dest="anchor_break_glass", choices=["direct-anchor", "additional-anchor"], default=None, help="Scoped break-glass for direct or additional anchor creation (requires --anchor).")
    workspace_creation_cli.add_arguments(create_p)
    create_p.add_argument("--cli", action="store_true", help="Deliver a live, human-attachable CLI-mode Copilot session on the venue TARGET names (codespace:<name>, container:<name>, or ssh:<name>) instead of an ordinary headless ACP session -- hands off entirely to that provider's own `copilot` verb, optionally seeded with the positional prompt as its first turn (agent-bridge-cli-mode-sessions Phase 4). Defaults to anchor mode on the venue (no worktree required). Refused for a bare/unprefixed TARGET -- use `agent-worktrees copilot` directly for a local session.")
    create_p.add_argument("--driver", default=None, metavar="LABEL", help="With --cli: forwarded to the remote `agent-worktrees copilot --driver` (stamps the 'driven by' banner).")
    create_p.add_argument("--detach", action="store_true", help="With --cli on a codespace:<name>, container:<name>, or ssh:<name> target: start the CLI-mode session in the background (seeded with the prompt) and print a JSON handle (session id plus attach/observe/nudge/stop commands) instead of taking over this terminal -- for an orchestrating agent that must not hand its TTY away.")
    create_p.add_argument("--receiving-support", choices=["portable"], default=None,
                         help="With --cli --detach on a CodeSpace: select portable Bridge receiving support.")
    core._add_stream_args(create_p)
    create_p.set_defaults(func=_cmd_create)
