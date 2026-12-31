"""Wave 4D CLI convergence for ``agent-bridge`` onto ``agent-cli-core``.

Adds ``[DATA]`` ``--format {table,json,jsonl}`` streaming on ``sessions`` and the
new ``feed`` subcommand, ``[PROC]`` ``--dry-run`` plans across ``create``/``send``/
``stop``/``end``, scoped ``--key`` idempotency on ``send``, ``session <verb>``
noun-verb routing, ``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding, and
``$CE_JOB_ID`` emergent-session artifact recording behind a single KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ._bridge_key_ledger import (
    NON_ADMISSION_EXIT_CODES,
    NON_ADMISSION_OUTCOMES,
    BridgeReconcileResult,
    LiveStdoutObserver,
)
from ._bridge_key_ledger import (
    BridgeKeyLedger as BridgeKeyLedger,
)

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat

AGENT_BRIDGE_CONVERGENCE_GUID = "6c2e94b1-8d37-4f52-a190-3e7b5c8d2a14"

MIGRATION_MAP: dict[str, str] = {
    "list-sessions": "sessions",
    "session-list": "sessions",
    "session-peek": "peek",
    "session-send": "send",
    "session-stop": "stop",
}

_SESSION_NOUN_MAP: dict[str, str] = {
    "list": "sessions",
    "sessions": "sessions",
    "status": "session-status",
    "peek": "peek",
    "feed": "feed",
    "read": "read",
    "wait": "wait",
    "send": "send",
    "create": "create",
    "stop": "stop",
    "end": "end",
    "resume": "resume",
}

_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--project", "-p"})

DATA_EXAMPLES: tuple[str, ...] = (
    "sessions --format jsonl",
    "feed <session-id> --format jsonl",
    "peek <target> --json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "create <target> [prompt] [--dry-run]",
    "send <target> <prompt> [--dry-run] [--key <k>]",
    "stop <session-id> [--dry-run]",
)

_DRY_RUN_COMMANDS: frozenset[str] = frozenset({"create", "send", "stop", "end"})


def convergence_enabled() -> bool:
    """Return True unless ``agent-bridge`` subsystem or Wave 4D GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-bridge") or tripped(AGENT_BRIDGE_CONVERGENCE_GUID))


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok in _GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return n


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and ``session <verb>``."""
    if argv is None:
        raw = list(sys.argv[1:])
        rewritten = _rewrite_tokens(raw)
        if rewritten != raw:
            sys.argv[1:] = rewritten
        return None
    return _rewrite_tokens(list(argv))


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    idx = _find_verb_index(tokens)
    if idx >= len(tokens):
        return tokens
    verb = tokens[idx]
    if verb == "session" and (idx + 1) < len(tokens):
        mapped_sub = _SESSION_NOUN_MAP.get(tokens[idx + 1])
        if mapped_sub is not None:
            return [*tokens[:idx], mapped_sub, *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(verb)
    if canonical is None:
        return tokens
    from agent_cli_core import format_relearn_card

    card, _ = format_relearn_card(
        "agent-bridge",
        verb,
        known_verbs=("sessions", "feed", "peek", "read", "wait", "create", "send", "stop", "end"),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def add_format_flag(parser: argparse.ArgumentParser, *, default: str | None = None) -> None:
    parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=default,
        help="[DATA] output format: table, json, or jsonl (NDJSON)",
    )


def add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="[PROC] preview the mutation plan as JSON without modifying bridge sessions",
    )


def emit_sessions_formatted(sessions: Sequence[Mapping[str, Any]], raw_fmt: str) -> None:
    if not convergence_enabled():
        print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    from agent_cli_core import emit_records

    fmt: OutputFormat = (
        "jsonl" if raw_fmt == "jsonl" else ("json" if raw_fmt == "json" else "table")
    )
    emit_records(
        sessions,
        fmt=fmt,
        columns=("session_id", "agent_name", "status", "turn_count", "updated_at"),
    )


def emit_catalog_formatted(catalog: Mapping[str, Any], raw_fmt: str) -> None:
    if not convergence_enabled():
        print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    if raw_fmt == "json":
        print(json.dumps(dict(catalog), indent=2, sort_keys=True))
        return
    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    raw_targets = catalog.get("targets")
    rows: list[Mapping[str, object]] = [
        item
        for item in (raw_targets if isinstance(raw_targets, list) else [])
        if isinstance(item, Mapping)
    ]
    emit_records(
        rows,
        fmt=fmt,
        columns=("handle", "kind", "sources", "project", "owner"),
    )


def maybe_handle_dry_run(args: argparse.Namespace) -> bool:
    if not bool(getattr(args, "dry_run", False)):
        return False
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _DRY_RUN_COMMANDS:
        return False
    if cmd in ("end", "stop") and bool(getattr(args, "bridge", False)):
        return False
    if not convergence_enabled():
        print(
            f"[FAIL] --dry-run on {cmd} is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        sys.exit(2)
    from agent_cli_core import DryRunPlan, Tier

    step: dict[str, object] = {"step": f"bridge-{cmd}"}
    if cmd in ("create", "send"):
        target = str(getattr(args, "target", "") or "")
        step["target"] = target
        if cmd == "create":
            if getattr(args, "detach", False) and not getattr(args, "cli", False):
                print("[FAIL] --detach requires --cli", file=sys.stderr)
                sys.exit(2)
            step["cli_mode"] = bool(getattr(args, "cli", False))
            if getattr(args, "worktree_id", None):
                step["worktree_id"] = str(args.worktree_id)
        else:
            key_err = validate_send_key_flags(args)
            if key_err is not None:
                print(f"[FAIL] {key_err}", file=sys.stderr)
                sys.exit(2)
            from .session_targeting_cli import _resolve_prompt

            prompt = _resolve_prompt(args, required=True)
            step["prompt_chars"] = len(prompt or "")
            eff_key = effective_send_key(args)
            if eff_key:
                step["key"] = eff_key
    else:
        target = str(getattr(args, "session_id", "") or "")
        step["session_id"] = target
        step["force"] = bool(getattr(args, "force", False))
    tier = Tier.DESTRUCTIVE if cmd == "end" else (Tier.SAFE if cmd == "stop" else Tier.MUTATE)
    plan = DryRunPlan(
        action=f"agent-bridge {cmd}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return True


def validate_send_key_flags(args: argparse.Namespace) -> str | None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is None:
        return None
    if not str(raw_key).strip():
        return "--key must be non-empty"
    existing = getattr(args, "idempotency_key", None)
    if existing is not None and str(existing).strip() != str(raw_key).strip():
        return "--key and --idempotency-key cannot specify different keys"
    return None


def effective_send_key(args: argparse.Namespace) -> str | None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is not None:
        return str(raw_key).strip()
    existing = getattr(args, "idempotency_key", None)
    return str(existing).strip() if existing else None


def _effective_send_routing(args: argparse.Namespace, core: Any) -> dict[str, object]:
    from .bridge_send_cli import selected as bridge_selected
    from .bridge_uuid_resolution import is_bare_uuid
    from .install_paths import effective_config_dir, normalized_path

    bridge_enabled = bridge_selected(args)
    target_str = str(getattr(args, "target", "") or "")
    explicit_proj = getattr(args, "project", None) or getattr(core, "_PROJECT_OVERRIDE", None)
    all_projects = bool(
        getattr(args, "all_projects", False)
        or (getattr(args, "fleet", False) and not explicit_proj)
        or (is_bare_uuid(target_str) and not explicit_proj)
    )
    inferred_project: str | None = None
    if not all_projects:
        if explicit_proj:
            inferred_project = str(explicit_proj)
        else:
            from .send_outcome import SendRefused

            sender_repo = getattr(core, "_sender_repo", None)
            if callable(sender_repo):
                try:
                    resolved_proj = sender_repo()
                    if resolved_proj:
                        inferred_project = str(resolved_proj)
                except SendRefused:
                    raise
                except Exception:
                    pass
    explicit_url = (
        str(getattr(args, "url", None) or "").strip()
        or os.environ.get("AGENT_BRIDGE_BASE_URL", "").strip()
        or os.environ.get("AGENT_BRIDGE_URL", "").strip()
    )
    if explicit_url:
        endpoint = f"url:{explicit_url.rstrip('/')}"
    else:
        endpoint = f"service:{normalized_path(effective_config_dir())}"
        if os.environ.get("AGENT_BRIDGE_NO_ROUTING_TABLE", "").strip().lower() in {
            "1",
            "true",
        }:
            get_client = getattr(core, "_get_client", None)
            if callable(get_client):
                with contextlib.suppress(Exception):
                    probe_client = get_client(ensure=False)
                    base = getattr(probe_client, "_base", None)
                    if isinstance(base, str) and base:
                        endpoint = f"url:{base.rstrip('/')}"
    return {
        "bridge_enabled": bridge_enabled,
        "endpoint": endpoint,
        "project": inferred_project,
        "all_projects": all_projects,
        "host": getattr(args, "host", None),
        "machine": getattr(args, "machine", None),
        "namespace": getattr(args, "namespace", None),
        "target": str(getattr(args, "target", "") or ""),
        "expected_session_id": getattr(args, "expected_session_id", None),
        "expected_native_session_id": getattr(args, "expected_native_session_id", None),
    }


def _normalized_send_request(
    args: argparse.Namespace,
    core: Any,
    routing: Mapping[str, object],
    prompt: str,
) -> dict[str, object]:
    from .bridge_uuid_resolution import is_bare_uuid
    from .session_targeting_cli import _live_message_delivery, _live_message_kind

    target_str = str(getattr(args, "target", "") or "")
    if is_bare_uuid(target_str):
        effective_caller = getattr(args, "caller", None)
    else:
        caller_fn = getattr(core, "_caller_id_for", None)
        effective_caller = caller_fn(args) if callable(caller_fn) else getattr(args, "caller", None)
    effective_kind = _live_message_kind(args)
    effective_delivery = (
        "queue"
        if bool(getattr(args, "plugin_context_stdin", False))
        else _live_message_delivery(args)
    )
    return {
        "routing": dict(routing),
        "caller_id": effective_caller,
        "prompt": prompt,
        "kind": effective_kind,
        "delivery": effective_delivery,
        "sender": getattr(args, "sender", None),
        "reply_to": getattr(args, "reply_to", None),
        "plugin_context_stdin": bool(getattr(args, "plugin_context_stdin", False)),
        "queue": bool(getattr(args, "queue", False)),
        "force": bool(getattr(args, "force", False)),
        "no_resume": bool(getattr(args, "no_resume", False)),
        "live_exact": bool(getattr(args, "live_exact", False)),
        "live_exact_notify": bool(getattr(args, "live_exact_notify", False)),
        "min_daemon_protocol": getattr(args, "min_daemon_protocol", None),
        "require_agent_hosting": bool(getattr(args, "require_agent_hosting", False)),
        "full_history": bool(getattr(args, "full_history", False)),
    }


def _pin_live_inbox_fields(
    identity: dict[str, Any],
    args: argparse.Namespace,
    core: Any,
    client: Any | None,
    *,
    include_reply_to: bool,
) -> None:
    sender_fn = getattr(core, "_live_sender_label", None)
    if callable(sender_fn):
        identity["effective_sender"] = sender_fn(args)
    if include_reply_to and client is not None:
        from .live_peer_address import caller_reply_address
        from .session_targeting_cli import _cached_caller_worktree_handle

        identity["effective_reply_to"] = caller_reply_address(
            args, lambda: client, lambda: _cached_caller_worktree_handle(args),
        )


def _select_send_admission_identity(
    args: argparse.Namespace,
    core: Any,
    routing: Mapping[str, object],
) -> dict[str, Any] | None:
    from .bridge_send_cli import resolve_send_target
    from .bridge_uuid_resolution import is_bare_uuid
    from .send_outcome import SendRefused

    expected_native = getattr(args, "expected_native_session_id", None)
    target_str = str(getattr(args, "target", "") or "")
    if expected_native is not None:
        return {
            "kind": "native_bound",
            "target": target_str,
            "expected_native_session_id": str(expected_native),
        }
    if bool(getattr(args, "live_exact", False)) or bool(getattr(args, "live_exact_notify", False)):
        return {
            "kind": "live_exact",
            "target": target_str,
            "expected_session_id": getattr(args, "expected_session_id", None),
        }
    get_client = getattr(core, "_get_client", None)
    if callable(get_client):
        if is_bare_uuid(target_str):
            try:
                client = get_client(ensure=False)
                bridge_info, resolved_host = resolve_send_target(client, args, core=core)
            except SendRefused:
                raise
            except Exception:
                return None
            if (
                isinstance(bridge_info, Mapping)
                and isinstance(bridge_info.get("session_id"), str)
                and bridge_info["session_id"]
                and any(
                    bridge_info.get(field)
                    for field in (
                        "registered_session_id",
                        "managed_session_id",
                        "retained_managed_session_id",
                    )
                )
            ):
                identity: dict[str, Any] = {
                    "kind": "bridge",
                    "bridge_row": dict(bridge_info),
                    "resolved_host": resolved_host,
                }
                uses_registered_inbox = (
                    bridge_info.get("registered_session_id") == bridge_info["session_id"]
                    and (
                        not bridge_info.get("managed_session_id")
                        or (not bool(routing.get("bridge_enabled")) and not resolved_host)
                    )
                )
                if uses_registered_inbox:
                    _pin_live_inbox_fields(
                        identity, args, core, client, include_reply_to=not resolved_host,
                    )
                else:
                    caller_fn = getattr(core, "_caller_id_for", None)
                    identity["effective_caller_id"] = (
                        caller_fn(args) if callable(caller_fn) else getattr(args, "caller", None)
                    )
                return identity
            return None
        try:
            client = get_client(ensure=False)
            if bool(routing.get("bridge_enabled")):
                if callable(getattr(client, "resolve_bridge", None)):
                    from .bridge_cli_resolution import project_is_explicit, resolve_cli_bridge
                    from .bridge_send_cli import _refuse_selection_error
                    from .client import BridgeClientError

                    host_val = routing.get("host")
                    host = str(host_val) if isinstance(host_val, str) and host_val else None
                    all_projects = bool(routing.get("all_projects", False))
                    try:
                        resolved = resolve_cli_bridge(
                            client,
                            target_str,
                            scope={
                                "project": routing.get("project"),
                                "machine": routing.get("machine"),
                                "namespace": routing.get("namespace"),
                                "all_projects": all_projects,
                            },
                            hosts=[host] if host else None,
                            local_only=not host,
                            project_inferred=not all_projects and not project_is_explicit(args, core),
                        )
                    except BridgeClientError as exc:
                        detail = exc.detail if isinstance(exc.detail, dict) else {}
                        if detail.get("reason") in (
                            "bridge_not_found",
                            "ambiguous_bridge_selector",
                            "bridge_inventory_incomplete",
                        ):
                            _refuse_selection_error(args, exc)
                        raise
                    resolved_bridge: Any = (
                        resolved.get("bridge") if isinstance(resolved, Mapping) else None
                    )
                    if (
                        isinstance(resolved_bridge, Mapping)
                        and isinstance(resolved_bridge.get("session_id"), str)
                        and resolved_bridge["session_id"]
                        and any(
                            resolved_bridge.get(field)
                            for field in (
                                "registered_session_id",
                                "managed_session_id",
                                "retained_managed_session_id",
                            )
                        )
                    ):
                        ws_identity: dict[str, Any] = {
                            "kind": "bridge",
                            "bridge_row": dict(resolved_bridge),
                        }
                        if (
                            not all_projects
                            and not project_is_explicit(args, core)
                            and resolved_bridge.get("project") is None
                        ):
                            ws_identity["projectless_managed_fallback"] = True
                        if (
                            not resolved_bridge.get("managed_session_id")
                            and resolved_bridge.get("registered_session_id")
                            == resolved_bridge["session_id"]
                        ):
                            _pin_live_inbox_fields(
                                ws_identity, args, core, client, include_reply_to=not host,
                            )
                        return ws_identity
            else:
                resolve_live = getattr(client, "resolve_live_session", None)
                if callable(resolve_live):
                    live = resolve_live(target_str)
                    if isinstance(live, Mapping) and isinstance(live.get("session_id"), str):
                        caller_exp = getattr(args, "expected_session_id", None)
                        live_identity: dict[str, Any] = {
                            "kind": "live_session",
                            "session_id": live["session_id"],
                            "expected_session_id": (
                                str(caller_exp)
                                if isinstance(caller_exp, str) and caller_exp
                                else None
                            ),
                        }
                        _pin_live_inbox_fields(
                            live_identity, args, core, client, include_reply_to=True,
                        )
                        return live_identity
        except SendRefused:
            raise
        except Exception:
            pass
    if target_str.startswith("live:"):
        peer_identity: dict[str, Any] = {"kind": "live_peer", "target": target_str}
        _pin_live_inbox_fields(peer_identity, args, core, None, include_reply_to=False)
        return peer_identity
    return None


def _bind_args_to_admission_identity(
    args: argparse.Namespace,
    identity: Mapping[str, Any] | None,
) -> argparse.Namespace:
    if identity is None:
        return args
    bound = argparse.Namespace(**vars(args))
    kind = identity.get("kind")
    if kind == "bridge" and isinstance(identity.get("bridge_row"), Mapping):
        bound._pinned_bridge_row = dict(identity["bridge_row"])
        if "resolved_host" in identity:
            bound._pinned_resolved_host = identity.get("resolved_host")
        if "effective_caller_id" in identity:
            bound._pinned_caller_id = identity.get("effective_caller_id")
    elif kind == "live_session" and isinstance(identity.get("session_id"), str):
        sid = identity["session_id"]
        caller_exp = identity.get("expected_session_id")
        bound.target = sid
        if isinstance(caller_exp, str) and caller_exp:
            bound.expected_session_id = caller_exp
            if caller_exp == sid:
                bound.exact_session = True
        else:
            bound.expected_session_id = sid
            bound.exact_session = True
    elif kind == "live_exact":
        if isinstance(identity.get("target"), str) and identity["target"]:
            bound.target = identity["target"]
        if (
            isinstance(identity.get("expected_session_id"), str)
            and identity["expected_session_id"]
        ):
            bound.expected_session_id = identity["expected_session_id"]
    elif kind == "native_bound" and isinstance(identity.get("expected_native_session_id"), str):
        bound.target = str(identity.get("target") or args.target)
        bound.expected_native_session_id = identity["expected_native_session_id"]
    if kind in ("bridge", "live_session", "live_peer"):
        if isinstance(identity.get("effective_sender"), str) and identity["effective_sender"]:
            bound._pinned_sender = identity["effective_sender"]
        if "effective_reply_to" in identity:
            bound._pinned_reply_to = identity.get("effective_reply_to")
    return bound


def _reconcile_bridge_send(
    args: argparse.Namespace,
    core: Any,
    routing: Mapping[str, object],
    prompt: str,
    clean_key: str,
    persisted_identity: Mapping[str, Any] | None = None,
) -> BridgeReconcileResult:
    del routing
    expected_native = getattr(args, "expected_native_session_id", None)
    observe_target = str(getattr(args, "target", "") or "")
    if (
        isinstance(persisted_identity, Mapping)
        and persisted_identity.get("kind") == "native_bound"
    ):
        expected_native = persisted_identity.get("expected_native_session_id") or expected_native
        observe_target = str(persisted_identity.get("target") or observe_target)
    get_client = getattr(core, "_get_client", None)
    if expected_native is not None:
        if callable(get_client):
            with contextlib.suppress(Exception):
                from .client import BridgeClientError
                from .native_send_receipt import observe as observe_native_receipt

                client = get_client(ensure=False)
                caller_fn = getattr(core, "_caller_id_for", None)
                caller_id = caller_fn(args) if callable(caller_fn) else None
                try:
                    obs = observe_native_receipt(
                        client,
                        observe_target,
                        prompt,
                        expected_native_session_id=str(expected_native),
                        idempotency_key=clean_key,
                        caller_id=caller_id,
                        min_protocol=int(getattr(args, "min_daemon_protocol", None) or 0),
                        no_resume=bool(getattr(args, "no_resume", False)),
                    )
                    if isinstance(obs, dict):
                        return ("applied", {**obs, "outcome": "accepted"})
                except BridgeClientError as exc:
                    if exc.status == 404:
                        return ("not_applied", None)
        return ("retry_via_receiver", None)

    if isinstance(persisted_identity, Mapping) and persisted_identity.get("kind") in {
        "bridge",
        "live_session",
        "live_exact",
        "live_peer",
    }:
        return ("retry_via_receiver", None)

    return (
        "uncertain",
        f"previous send with --key {clean_key!r} left an unconfirmed outcome; "
        "inspect delivery-receipt before retrying",
    )


def run_converged_send(
    args: argparse.Namespace,
    legacy_send: Callable[[argparse.Namespace], None],
) -> None:
    raw_key = getattr(args, "idem_key", None)
    if raw_key is None:
        legacy_send(args)
        return
    if not convergence_enabled():
        print("[FAIL] --key on send is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "new", False):
        legacy_send(args)
        return
    key_err = validate_send_key_flags(args)
    if key_err is not None:
        print(f"[FAIL] {key_err}", file=sys.stderr)
        sys.exit(2)
    clean_key = str(raw_key).strip()
    if bool(getattr(args, "live_receipt_only", False)) or bool(
        getattr(args, "receipt_only", False)
    ):
        args.idempotency_key = clean_key
        legacy_send(args)
        return
    from . import __main__ as core
    from .bridge_uuid_resolution import is_bare_uuid
    from .send_outcome import SendRefused, send_context
    from .session_targeting_cli import _resolve_prompt

    target_str = str(getattr(args, "target", "") or "")
    try:
        with send_context(target_str):
            if is_bare_uuid(target_str):
                if not getattr(args, "_custody_verified", False):
                    verify_custody = getattr(core, "_verify_caller_custody", None)
                    if callable(verify_custody):
                        verify_custody()
                    args._custody_verified = True

            routing = _effective_send_routing(args, core)
    except SendRefused as refused:
        refused.target = refused.target or target_str
        print(f"[FAIL] {refused.error}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps(refused.payload()))
        sys.exit(refused.exit_code)
    prompt = _resolve_prompt(args, required=True)
    args.idempotency_key = clean_key

    scope = f"send:{BridgeKeyLedger.fingerprint(routing)}"
    fp = BridgeKeyLedger.fingerprint(_normalized_send_request(args, core, routing, prompt or ""))
    ledger = BridgeKeyLedger()

    from .bridge_cli_resolution import reject_explicit_project_fallback_replay

    reject_explicit_project_fallback_replay(
        ledger, scope, clean_key, args, core, routing, _select_send_admission_identity,
    )

    def _reconcile() -> BridgeReconcileResult:
        persisted_now = ledger.get_admission_identity(scope, clean_key)
        return _reconcile_bridge_send(args, core, routing, prompt or "", clean_key, persisted_now)

    try:
        token, replay = ledger.acquire_or_wait(scope, clean_key, fp, reconcile_fn=_reconcile)
    except (ValueError, RuntimeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(2)
    reject_explicit_project_fallback_replay(
        ledger,
        scope,
        clean_key,
        args,
        core,
        routing,
        _select_send_admission_identity,
        release_token=token if replay is None else None,
    )
    if replay is not None:
        if getattr(args, "json", False):
            print(json.dumps(replay, indent=2, sort_keys=True))
        else:
            print(f"[replayed] Session {replay.get('target', args.target)} -- key {clean_key}")
        return

    persisted_identity = ledger.get_admission_identity(scope, clean_key)
    had_persisted = persisted_identity is not None
    try:
        active_identity = (
            persisted_identity
            if had_persisted
            else _select_send_admission_identity(args, core, routing)
        )
    except SendRefused as refused:
        ledger.release_uncommitted(scope, clean_key, token)
        refused.target = refused.target or str(getattr(args, "target", "") or "")
        print(f"[FAIL] {refused.error}", file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps(refused.payload()))
        sys.exit(refused.exit_code)
    except SystemExit:
        ledger.release_uncommitted(scope, clean_key, token)
        raise
    if active_identity is None:
        ledger.release_uncommitted(scope, clean_key, token)
        if bool(routing.get("bridge_enabled")):
            outcome = "refused_unavailable"
            reason = "bridge_selection_unavailable"
            retryable = True
            exit_code = 69
            err_msg = (
                f"send --key {clean_key!r} could not pin a bridge admission identity "
                f"for target {getattr(args, 'target', '')!r}; refusing before delivery"
            )
        else:
            outcome = "refused_invalid"
            reason = "unkeyed_admission_target"
            retryable = False
            exit_code = 2
            err_msg = (
                f"send --key {clean_key!r} requires a receiver-deduplicated target "
                "(exact --bridge conversation, registered live inbox, live: peer address, or "
                "--expected-native-session-id); legacy ACP fallback does not forward --key -- "
                "for a managed/elevated Bridge session, omit --legacy-selector and address its exact Bridge ID with --project"
            )
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "outcome": outcome,
                        "target": str(getattr(args, "target", "") or ""),
                        "retryable": retryable,
                        "reason": reason,
                        "error": err_msg,
                    }
                )
            )
        else:
            print(f"[FAIL] {err_msg}", file=sys.stderr)
        sys.exit(exit_code)
    if not had_persisted:
        ledger.record_admission_identity(scope, clean_key, token, active_identity)
    exec_args = _bind_args_to_admission_identity(args, active_identity)

    observer = LiveStdoutObserver(sys.stdout)
    ledger.mark_dispatched(scope, clean_key, token)
    try:
        with contextlib.redirect_stdout(observer):  # type: ignore[type-var]
            legacy_send(exec_args)
    except SystemExit as exc:
        parsed_err = observer.parsed_json_dict()
        err_outcome = str(parsed_err.get("outcome") or "") if isinstance(parsed_err, dict) else ""
        if exc.code in (0, None):
            pass
        elif exc.code in NON_ADMISSION_EXIT_CODES or err_outcome in NON_ADMISSION_OUTCOMES:
            if had_persisted and err_outcome != "refused_busy":
                ledger.mark_uncertain(
                    scope, clean_key, token, f"pinned target refused ({err_outcome or exc.code})"
                )
            else:
                ledger.release_uncommitted(
                    scope, clean_key, token, preserve_identity=had_persisted
                )
            raise
        else:
            ledger.mark_uncertain(scope, clean_key, token, f"send exited {exc.code}")
            raise
    except BaseException as exc:
        ledger.mark_uncertain(scope, clean_key, token, str(exc))
        raise

    parsed_out = observer.parsed_json_dict()
    if (
        isinstance(parsed_out, dict)
        and str(parsed_out.get("outcome") or "") in NON_ADMISSION_OUTCOMES
    ):
        out_outcome = str(parsed_out.get("outcome") or "")
        if had_persisted and out_outcome != "refused_busy":
            ledger.mark_uncertain(
                scope, clean_key, token, f"pinned target refused ({out_outcome})"
            )
        else:
            ledger.release_uncommitted(scope, clean_key, token, preserve_identity=had_persisted)
        return
    receipt: dict[str, Any] = (
        dict(parsed_out)
        if isinstance(parsed_out, dict)
        else {"target": args.target, "key": clean_key, "accepted": True}
    )
    ledger.complete(scope, clean_key, token, receipt)


def record_created_session_artifact(session_id: str, *, target: str) -> None:
    if not convergence_enabled() or not session_id:
        return
    from agent_cli_core import record_emergent_artifact

    record_emergent_artifact("bridge-session", session_id, metadata={"target": target})


def cmd_feed(args: argparse.Namespace) -> None:
    """Stream structured turn/session events as NDJSON, JSON, or table (Drill 2)."""
    from agent_cli_core import emit_records

    from . import __main__ as core
    from .client import BridgeClientError

    if not convergence_enabled():
        print("[FAIL] feed is disabled by killswitch.", file=sys.stderr)
        sys.exit(2)
    raw_fmt = getattr(args, "out_format", None)
    if getattr(args, "follow", False) and (
        raw_fmt in ("json", "table") or (raw_fmt is None and getattr(args, "json", False))
    ):
        print(
            "[FAIL] feed --follow streams incremental events and only supports --format jsonl.",
            file=sys.stderr,
        )
        sys.exit(2)
    fmt: OutputFormat = (
        "json"
        if (raw_fmt == "json" or (raw_fmt is None and getattr(args, "json", False)))
        else ("table" if raw_fmt == "table" else "jsonl")
    )
    from .cli_ensure import resolve_ensure

    client = core._get_client(ensure=resolve_ensure(args, default=False))
    caller_id = core._caller_id_for(args)
    session_id = str(args.session_id)
    after = int(getattr(args, "after", 0) or 0)
    limit = getattr(args, "limit", None)
    end_id = (after + int(limit)) if isinstance(limit, int) and limit > 0 else None

    if getattr(args, "follow", False):
        emitted = 0
        for evt in client.stream_events(session_id, after=after, caller_id=caller_id):
            etype = str(evt.get("event") or "")
            if etype == "_heartbeat":
                continue
            row: dict[str, object] = {
                "id": evt.get("id"),
                "session_id": session_id,
                "event": etype,
                "data": evt.get("data", {}),
            }
            emit_records([row], fmt="jsonl")
            emitted += 1
            if isinstance(limit, int) and limit > 0 and emitted >= limit:
                break
            if etype in ("turn_complete", "error"):
                break
        return

    try:
        events = client.read_range(session_id, start=after + 1, end=end_id)
    except BridgeClientError as exc:
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)
    rows: list[dict[str, object]] = [
        {
            "id": e.get("id"),
            "session_id": session_id,
            "event": str(e.get("event") or e.get("type") or ""),
            "data": e.get("data", {}),
        }
        for e in events
        if isinstance(e, Mapping)
    ]
    emit_records(rows, fmt=fmt, columns=("id", "session_id", "event"))


def register_feed_command(sub: argparse._SubParsersAction[Any]) -> None:
    feed_p = sub.add_parser(
        "feed",
        help="Read or stream structured session turn events as NDJSON/JSON (Drill 2)",
    )
    feed_p.add_argument("session_id", help="Session ID")
    feed_p.add_argument(
        "--after",
        type=int,
        default=0,
        help="Read events strictly after event id AFTER (default: 0)",
    )
    feed_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of events to emit",
    )
    feed_p.add_argument(
        "--follow",
        action="store_true",
        default=False,
        help="Follow live SSE stream until turn_complete or --limit",
    )
    add_format_flag(feed_p, default=None)
    feed_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    feed_p.set_defaults(func=cmd_feed)


def augment_bridge_parser(sub: argparse._SubParsersAction[Any]) -> None:
    """Attach Wave 4D ``--format``, ``--dry-run``, ``--key``, and ``feed`` to ``sub``."""
    sessions_p = sub.choices.get("sessions")
    if sessions_p is not None:
        add_format_flag(sessions_p)
    send_p = sub.choices.get("send")
    if send_p is not None:
        send_p.add_argument(
            "--key", dest="idem_key", default=None, help="[PROC] scoped idempotency key"
        )
    for verb in ("create", "send", "stop", "end"):
        target_p = sub.choices.get(verb)
        if target_p is not None:
            add_dry_run_flag(target_p)
    register_feed_command(sub)
