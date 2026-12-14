"""Wave 4D CLI convergence for ``agent-dispatch`` onto ``agent-cli-core``.

Adds ``[DATA]`` ``--format {table,json,jsonl}`` streaming on task/event queries,
``[PROC]`` ``--dry-run`` plans across task mutations, scoped ``--key`` idempotency
with live-caller OS locks and coordinator ``lookup_dedup`` reconciliation,
``task <verb>`` noun-verb routing (including ``task bind --allocate`` for Drill 2),
``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding, and ``$CE_JOB_ID``
emergent-task artifact recording behind a single revertible KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ._dispatch_key_ledger import (
    DispatchKeyLedger as DispatchKeyLedger,
)
from ._dispatch_key_ledger import (
    ReconcileResult,
    canonicalize_exclusive_key,
    canonicalize_selector_list,
    compare_normalized_create_request,
    lookup_historical_or_live_dedup,
)

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat


class _CreateRaceConflictError(RuntimeError):
    """Raised when a concurrent create with the same ``--key`` won with differing parameters."""


AGENT_DISPATCH_CONVERGENCE_GUID = "3f7a1c84-5e29-4b10-9d63-8a4e2f7c1b50"

MIGRATION_MAP: dict[str, str] = {
    "enqueue": "create",
    "task-create": "create",
    "task-list": "list",
    "task-show": "show",
    "task-events": "events",
    "task-claim": "claim",
    "task-complete": "complete",
    "task-yield": "yield",
    "task-release": "release",
    "task-abandon": "abandon",
}

_TASK_NOUN_VERBS: frozenset[str] = frozenset(
    {
        "create",
        "propose",
        "list",
        "inbox",
        "find",
        "sweep",
        "show",
        "events",
        "claim",
        "bind",
        "start",
        "suspend",
        "resume",
        "complete",
        "yield",
        "release",
        "abandon",
    }
)

_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--url",
        "--token",
        "--control-token",
        "--task-token",
        "--task-token-file",
        "--task-scope",
        "--task-url",
        "--task-worker",
    }
)

DATA_EXAMPLES: tuple[str, ...] = (
    "list --repo <repo> --format jsonl",
    "events <task-id> --format jsonl",
    "show <task-id> --format json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "create <title> --prompt <p> [--dry-run] [--key <k>]",
    "bind <task-id> [--allocate] [--dry-run]",
    "claim [<task-id>] [--dry-run]",
    "complete <task-id> [--dry-run]",
)

_DRY_RUN_COMMANDS: frozenset[str] = frozenset(
    {"create", "propose", "claim", "bind", "complete", "yield", "release", "abandon"}
)


def convergence_enabled() -> bool:
    """Return True unless ``agent-dispatch`` subsystem or Wave 4D GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-dispatch") or tripped(AGENT_DISPATCH_CONVERGENCE_GUID))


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
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and ``task <verb>`` nouns."""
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
    if verb == "task" and (idx + 1) < len(tokens) and tokens[idx + 1] in _TASK_NOUN_VERBS:
        return [*tokens[:idx], tokens[idx + 1], *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(verb)
    if canonical is None:
        return tokens
    from agent_cli_core import format_relearn_card

    card, _ = format_relearn_card(
        "agent-dispatch",
        verb,
        known_verbs=tuple(sorted(_TASK_NOUN_VERBS)),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def add_format_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="[DATA] output format: json (default), jsonl (NDJSON), or table",
    )


def add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="[PROC] preview the mutation plan as JSON without modifying coordinator state",
    )


def emit_formatted(
    payload: Any,
    *,
    raw_fmt: str | None,
    default_emit: Callable[[Any], int],
    columns: Sequence[str] | None = None,
) -> int:
    if raw_fmt is None:
        return default_emit(payload)
    if not convergence_enabled():
        print("agent-dispatch: --format is disabled by killswitch", file=sys.stderr)
        return 2
    if raw_fmt == "json":
        return default_emit(payload)
    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    rows: list[Mapping[str, object]]
    if isinstance(payload, list):
        rows = [r for r in payload if isinstance(r, Mapping)]
    elif isinstance(payload, Mapping):
        rows = [payload]
    else:
        rows = [{"value": payload}]
    emit_records(rows, fmt=fmt, columns=columns)
    return 0


def maybe_handle_dry_run(args: argparse.Namespace, core: Any) -> int | None:
    if not bool(getattr(args, "dry_run", False)):
        return None
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _DRY_RUN_COMMANDS:
        return None
    if not convergence_enabled():
        print(
            f"agent-dispatch {cmd}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation",
            file=sys.stderr,
        )
        return 2
    if cmd == "propose" and (getattr(args, "claim", False) or getattr(args, "spawn", False)):
        print(
            "agent-dispatch propose: a proposed draft is not claimed or spawned",
            file=sys.stderr,
        )
        return 2
    if cmd == "create" and (
        getattr(args, "execution_mode", "legacy") == "coordination"
        and getattr(args, "spawn", False)
    ):
        print("agent-dispatch create: coordination tasks cannot use --spawn", file=sys.stderr)
        return 2
    if cmd == "abandon" and not (
        getattr(args, "permit", False) or getattr(args, "duplicate_of", None)
    ):
        print(
            "agent-dispatch abandon: requires --permit or --duplicate-of",
            file=sys.stderr,
        )
        return 2
    step: dict[str, object] = {"step": f"dispatch-{cmd}"}
    target = cmd
    if cmd in ("create", "propose"):
        repo = core._scope_repo(args)
        if not repo:
            print(core._REPO_UNRESOLVED, file=sys.stderr)
            return 2
        idem_err = _validate_create_key_flags(args)
        if idem_err is not None:
            print(idem_err, file=sys.stderr)
            return 2
        target = str(repo)
        step["repo"] = str(repo)
        step["title"] = str(getattr(args, "title", "") or "")
        step["proposed"] = True if cmd == "propose" else bool(getattr(args, "proposed", False))
        raw_key = str(getattr(args, "idem_key", None) or getattr(args, "dedup_key", None) or "")
        if raw_key.strip():
            step["key"] = raw_key.strip()
    elif cmd == "claim":
        if not getattr(args, "all_repos", False):
            repo = core._scope_repo(args)
            if not repo:
                print(core._REPO_UNRESOLVED, file=sys.stderr)
                return 2
            step["repo"] = str(repo)
        tid = getattr(args, "task_id", None) or getattr(args, "task", None)
        target = str(tid or step.get("repo") or "any-eligible")
        if tid:
            step["task_id"] = str(tid)
    else:
        tid = str(getattr(args, "task_id", "") or "")
        target = tid
        step["task_id"] = tid
        if cmd == "bind":
            step["allocate"] = bool(getattr(args, "allocate", False))
    from agent_cli_core import DryRunPlan, Tier

    tier = Tier.DESTRUCTIVE if cmd == "abandon" else Tier.MUTATE
    plan = DryRunPlan(
        action=f"agent-dispatch {cmd}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def _validate_create_key_flags(args: argparse.Namespace) -> str | None:
    raw_idem = getattr(args, "idem_key", None)
    if raw_idem is None:
        return None
    if not str(raw_idem).strip():
        return "agent-dispatch create: --key must be non-empty"
    dedup = getattr(args, "dedup_key", None)
    if dedup is not None and str(dedup).strip() != str(raw_idem).strip():
        return "agent-dispatch create: --key and --dedup-key cannot specify different keys"
    return None


def _resolve_coordinator_scope(args: argparse.Namespace, core: Any, repo: str) -> str:
    """Derive receipt scope from the exact coordinator/routing authority selected by CLI."""
    from . import remote_dispatch
    from .client_authority import client_authority
    from .task_worker_cli import task_worker

    authority = client_authority(args)
    if remote_dispatch.is_cross_machine(args):
        return f"create:cross-machine:{args.target_machine}:{repo}"
    is_worker = task_worker(args) is not None
    endpoint = ""
    client_fn = getattr(core, "_client", None)
    if callable(client_fn):
        with contextlib.suppress(Exception), client_fn(args) as probe_client:
            base = getattr(probe_client, "base_url", None) or getattr(probe_client, "_base", None)
            if isinstance(base, str) and base:
                endpoint = base.rstrip("/")
    if not endpoint:
        resolve_target = getattr(core, "_resolve_client_target", None)
        if callable(resolve_target):
            with contextlib.suppress(Exception):
                url, _tok = resolve_target(args)
                if isinstance(url, str) and url:
                    endpoint = url.rstrip("/")
    if not endpoint:
        endpoint = str(
            getattr(args, "url", None)
            or (
                os.environ.get("AGENT_DISPATCH_SHARED_URL", "")
                if getattr(args, "shared", False)
                else os.environ.get("AGENT_DISPATCH_URL", "local")
            )
            or "local"
        ).rstrip("/")
    return f"create:{authority}:{'worker' if is_worker else 'cli'}:{endpoint}:{repo}"


def _prepare_normalized_create_request(
    args: argparse.Namespace,
    core: Any,
    repo: str,
) -> tuple[dict[str, object] | None, int]:
    """Validate and normalize all creation inputs into one canonical request dictionary."""
    if getattr(args, "execution_mode", "legacy") == "coordination" and getattr(
        args, "spawn", False
    ):
        print("agent-dispatch create: coordination tasks cannot use --spawn", file=sys.stderr)
        return None, 2
    from . import remote_dispatch

    if remote_dispatch.is_cross_machine(args):
        print(
            "agent-dispatch create: --key is not supported with cross-machine --spawn; "
            "enqueue with --target-machine without --spawn or run on the target coordinator",
            file=sys.stderr,
        )
        return None, 2

    payload_inline = getattr(args, "payload_inline", None)
    producer_capability = getattr(args, "producer_capability", None)
    if getattr(args, "remote_create_envelope", None):
        if getattr(args, "payload_file", None) or payload_inline is not None:
            print(
                "agent-dispatch create: --remote-create-envelope cannot be "
                "combined with --payload-file/--payload-inline",
                file=sys.stderr,
            )
            return None, 2
        try:
            envelope = json.loads(core._read_payload_file(args.remote_create_envelope))
        except (OSError, ValueError) as exc:
            print(f"agent-dispatch create: invalid remote create envelope: {exc}", file=sys.stderr)
            return None, 2
        if (
            not isinstance(envelope, dict)
            or set(envelope) != {"payload", "producer_capability"}
            or (envelope["payload"] is not None and not isinstance(envelope["payload"], str))
            or not isinstance(envelope["producer_capability"], str)
            or not envelope["producer_capability"]
        ):
            print(
                "agent-dispatch create: remote create envelope must contain "
                "exactly payload (string or null) and producer_capability (non-empty string)",
                file=sys.stderr,
            )
            return None, 2
        payload_inline = envelope["payload"]
        producer_capability = envelope["producer_capability"]
        args.payload_inline = payload_inline
        args.producer_capability = producer_capability
        args.remote_create_envelope = None
    elif getattr(args, "payload_file", None):
        payload_inline = core._read_payload_file(args.payload_file)
        args.payload_inline = payload_inline
        args.payload_file = None

    claim_as: str | None = None
    if getattr(args, "claim", False):
        claim_as = core._owner_from_identity(args)
        if claim_as is None:
            print(
                "agent-dispatch create --claim: could not resolve this worktree's "
                "identity to claim as; run inside a worktree or pass --machine/--worktree.",
                file=sys.stderr,
            )
            return None, 2

    labels = list(getattr(args, "label", None) or [])
    if getattr(args, "criteria_json", None):
        try:
            criteria = json.loads(args.criteria_json)
        except ValueError as exc:
            print(
                f"agent-dispatch create: --criteria-json must be valid JSON: {exc}",
                file=sys.stderr,
            )
            return None, 2
        if not isinstance(criteria, list) or any(
            not isinstance(item, str) or not item for item in criteria
        ):
            print(
                "agent-dispatch create: --criteria-json must be a JSON array of non-empty strings",
                file=sys.stderr,
            )
            return None, 2
        labels.extend(criteria)

    parse_aff = getattr(core, "_parse_affinity", None)
    affinity = (
        parse_aff(getattr(args, "affinity", None))
        if callable(parse_aff)
        else list(getattr(args, "affinity", None) or [])
    )
    norm_exclusive = canonicalize_exclusive_key(getattr(args, "exclusive_key", None))
    if getattr(args, "supersede_exclusive_key", False) and norm_exclusive is None:
        print(
            "agent-dispatch create: --supersede-exclusive-key requires non-empty --exclusive-key",
            file=sys.stderr,
        )
        return None, 2

    normalized: dict[str, object] = {
        "repo": repo,
        "title": getattr(args, "title", None),
        "prompt": getattr(args, "prompt", None),
        "category": getattr(args, "category", "work") or "work",
        "execution_mode": getattr(args, "execution_mode", "legacy") or "legacy",
        "proposed": bool(getattr(args, "proposed", False)),
        "requires": canonicalize_selector_list(list(getattr(args, "require", None) or [])),
        "excludes": canonicalize_selector_list(list(getattr(args, "exclude", None) or [])),
        "affinity": affinity,
        "labels": labels,
        "payload_ref": getattr(args, "payload_ref", None),
        "payload_inline": payload_inline,
        "target_machine": getattr(args, "target_machine", None),
        "target_worktree": getattr(args, "target_worktree", None),
        "target_repo": getattr(args, "target_repo", None),
        "exclusive_key": norm_exclusive,
        "supersede_exclusive_key": bool(getattr(args, "supersede_exclusive_key", False)),
        "source": getattr(args, "source", None),
        "origin_ref": getattr(args, "origin_ref", None),
        "evaluator_ref": getattr(args, "evaluator_ref", None),
        "require_verification": bool(getattr(args, "require_verification", False)),
        "standing_parent_id": getattr(args, "standing_parent", None),
        "producer_id": getattr(args, "producer_id", None),
        "producer_generation": getattr(args, "producer_generation", None),
        "producer_capability": producer_capability,
        "producer_request_id": getattr(args, "producer_request_id", None),
        "goal": getattr(args, "goal", None),
        "done_criteria": getattr(args, "done_criteria", None),
        "not_before": float(getattr(args, "not_before", None) or 0.0),
        "claim": bool(getattr(args, "claim", False)),
        "claim_as": claim_as,
        "spawn": bool(getattr(args, "spawn", False) and not getattr(args, "proposed", False)),
    }
    return normalized, 0


def _task_spawn_satisfied(task: Mapping[str, Any]) -> bool:
    from .queue_records import SpawnState

    if str(task.get("status") or "queued") != "queued":
        return True
    res = task.get("spawn_reservation")
    return isinstance(res, Mapping) and str(res.get("state") or "") in SpawnState.ACTIVE


def run_keyed_or_tracked_create(
    args: argparse.Namespace,
    core: Any,
    legacy_create: Callable[[argparse.Namespace], int],
) -> int:
    raw_idem = getattr(args, "idem_key", None)
    if raw_idem is None:
        return legacy_create(args)
    if not convergence_enabled():
        print("agent-dispatch create: --key is disabled by killswitch", file=sys.stderr)
        return 2
    key_err = _validate_create_key_flags(args)
    if key_err is not None:
        print(key_err, file=sys.stderr)
        return 2
    clean_key = str(raw_idem).strip()
    repo = core._scope_repo(args)
    if not repo:
        print(core._REPO_UNRESOLVED, file=sys.stderr)
        return 2

    normalized_req, prep_rc = _prepare_normalized_create_request(args, core, str(repo))
    if normalized_req is None:
        return prep_rc
    args.dedup_key = clean_key

    scope = _resolve_coordinator_scope(args, core, str(repo))
    fp = DispatchKeyLedger.fingerprint(normalized_req)
    spawn_requested = bool(normalized_req.get("spawn", False))
    args._creation_intent = {
        "keyed": True,
        "proposed": bool(normalized_req.get("proposed", False)),
        "claim": bool(normalized_req.get("claim", False)),
        "claim_as": normalized_req.get("claim_as"),
        "supersede_exclusive_key": bool(normalized_req.get("supersede_exclusive_key", False)),
        "spawn": spawn_requested,
        "request_fingerprint": fp,
    }
    ledger = DispatchKeyLedger()
    title_hint = str(getattr(args, "title", "") or "")

    def _reconcile_coord() -> ReconcileResult:
        with contextlib.suppress(Exception), core._client(args) as client:
            state, found = lookup_historical_or_live_dedup(
                client, clean_key, repo=str(repo), title_hint=title_hint
            )
            if state == "found" and found is not None:
                cmp = compare_normalized_create_request(found, normalized_req, client=client)
                if cmp == "mismatch":
                    return (
                        "uncertain",
                        f"idempotency --key {clean_key!r} conflicts with existing task",
                    )
                if cmp == "unreadable":
                    return (
                        "uncertain",
                        f"could not read existing payload for --key {clean_key!r}",
                    )
                if spawn_requested and not _task_spawn_satisfied(found):
                    return ("not_applied", None)
                return ("applied", dict(core._enrich(found)))
            if state == "absent":
                return ("not_applied", None)
        return ("uncertain", f"could not reconcile --key {clean_key!r} with coordinator")

    try:
        token, replay = ledger.acquire_or_wait(scope, clean_key, fp, reconcile_fn=_reconcile_coord)
    except (ValueError, RuntimeError) as exc:
        print(f"agent-dispatch create: {exc}", file=sys.stderr)
        return 2
    if replay is not None:
        return int(core._emit(replay))

    matched_existing: dict[str, Any] | None = None
    try:
        with core._client(args) as client:
            health_fn = getattr(client, "health", None)
            if callable(health_fn) and health_fn().get("task_creation_intent") != 1:
                ledger.release_uncommitted(scope, clean_key, token)
                print(
                    "agent-dispatch create: coordinator must advertise "
                    "task_creation_intent=1 for --key",
                    file=sys.stderr,
                )
                return 2
            hist_state, existing_task = lookup_historical_or_live_dedup(
                client, clean_key, repo=str(repo), title_hint=title_hint
            )
            if hist_state == "found" and existing_task is not None:
                cmp = compare_normalized_create_request(
                    existing_task, normalized_req, client=client
                )
                if cmp != "match":
                    ledger.release_uncommitted(scope, clean_key, token)
                    msg = (
                        f"agent-dispatch create: idempotency --key {clean_key!r} was already "
                        "used with different parameters"
                        if cmp == "mismatch"
                        else (
                            f"agent-dispatch create: could not verify payload for "
                            f"--key {clean_key!r}"
                        )
                    )
                    print(msg, file=sys.stderr)
                    return 2
                matched_existing = existing_task
            elif hist_state != "absent":
                ledger.release_uncommitted(scope, clean_key, token)
                print(
                    f"agent-dispatch create: could not verify historical --key {clean_key!r} "
                    f"state on coordinator ({hist_state})",
                    file=sys.stderr,
                )
                return 2
    except Exception as exc:
        ledger.release_uncommitted(scope, clean_key, token)
        print(
            f"agent-dispatch create: failed to reconcile --key {clean_key!r} "
            f"before create ({exc})",
            file=sys.stderr,
        )
        return 2

    if matched_existing is not None:
        if spawn_requested and not _task_spawn_satisfied(matched_existing):
            args._spawn_phase_settled = True
            ledger.mark_dispatched(scope, clean_key, token)
            try:
                core._spawn_worker_for(args, matched_existing)
            except BaseException:
                ledger.release_uncommitted(scope, clean_key, token)
                raise
            with contextlib.suppress(Exception), core._client(args) as refresh_client:
                get_fn = getattr(refresh_client, "get", None)
                if callable(get_fn) and matched_existing.get("id"):
                    refreshed = get_fn(str(matched_existing["id"]))
                    if isinstance(refreshed, dict):
                        matched_existing = refreshed
            enriched_existing = dict(core._enrich(matched_existing))
            if bool(getattr(args, "_spawn_phase_settled", False)):
                ledger.complete(scope, clean_key, token, enriched_existing)
            else:
                ledger.release_uncommitted(scope, clean_key, token)
            return int(core._emit({**enriched_existing, "created": False, "replayed": True}))
        enriched_existing = dict(core._enrich(matched_existing))
        if normalized_req.get("claim_as") is not None:
            enriched_existing["claimed_by_me"] = (
                matched_existing.get("owner") == normalized_req["claim_as"]
                and matched_existing.get("status") == "claimed"
            )
        ledger.complete(scope, clean_key, token, enriched_existing)
        return int(core._emit({**enriched_existing, "created": False, "replayed": True}))

    settled = False
    dispatched = False
    pending_completion: dict[str, Any] | None = None
    args._spawn_phase_settled = True

    def _before_rpc() -> None:
        nonlocal dispatched
        dispatched = True
        ledger.mark_dispatched(scope, clean_key, token)

    def _on_created(
        created_task: dict[str, Any],
        disposition: str | None = None,
        rpc_client: Any = None,
    ) -> dict[str, Any]:
        nonlocal settled, pending_completion
        cmp = compare_normalized_create_request(created_task, normalized_req, client=rpc_client)
        if cmp != "match":
            ledger.release_uncommitted(scope, clean_key, token)
            settled = True
            raise _CreateRaceConflictError(
                f"idempotency --key {clean_key!r} collided with an existing conflicting task"
                if cmp == "mismatch"
                else f"could not verify returned task payload for --key {clean_key!r}"
            )
        if disposition == "created":
            record_created_task_artifact(str(repo), created_task)
            disposition_fields: dict[str, Any] = {"created": True, "replayed": False}
        elif disposition in ("deduplicated", "replayed"):
            disposition_fields = {"created": False, "replayed": True}
        else:
            disposition_fields = {
                "created": None,
                "replayed": None,
                "disposition_unavailable": True,
            }
        enriched = dict(core._enrich({**created_task, **disposition_fields}))
        if normalized_req.get("claim_as") is not None:
            enriched["claimed_by_me"] = (
                created_task.get("owner") == normalized_req["claim_as"]
                and created_task.get("status") == "claimed"
            )
        if spawn_requested:
            pending_completion = enriched
        else:
            ledger.complete(scope, clean_key, token, enriched)
            settled = True
        return {**created_task, **disposition_fields}

    args._before_create_rpc = _before_rpc
    args._on_task_created = _on_created
    try:
        rc = legacy_create(args)
    except _CreateRaceConflictError as exc:
        print(f"agent-dispatch create: {exc}", file=sys.stderr)
        return 2
    except BaseException as exc:
        err_status = getattr(exc, "status_code", getattr(exc, "status", None))
        if (
            not settled
            and pending_completion is None
            and err_status == 409
            and "idempotency_key_conflict" in str(exc)
        ):
            ledger.release_uncommitted(scope, clean_key, token)
            print(
                f"agent-dispatch create: idempotency --key {clean_key!r} was already "
                "used with different parameters",
                file=sys.stderr,
            )
            return 2
        if not settled:
            if pending_completion is not None or not dispatched or err_status in (
                400,
                403,
                404,
                409,
                422,
            ):
                ledger.release_uncommitted(scope, clean_key, token)
            else:
                ledger.mark_uncertain(scope, clean_key, token, str(exc))
        raise
    if not settled:
        if pending_completion is not None:
            if rc == 0 and bool(getattr(args, "_spawn_phase_settled", False)):
                ledger.complete(scope, clean_key, token, pending_completion)
            else:
                ledger.release_uncommitted(scope, clean_key, token)
        elif not dispatched or rc == 2:
            ledger.release_uncommitted(scope, clean_key, token)
        else:
            ledger.mark_uncertain(scope, clean_key, token, f"create exited {rc}")
    return rc


def record_created_task_artifact(repo: str, task: Mapping[str, Any]) -> None:
    if not convergence_enabled():
        return
    tid = str(task.get("id") or "").strip()
    if not tid:
        return
    from agent_cli_core import record_emergent_artifact

    record_emergent_artifact(
        "dispatch-task",
        f"{repo}:{tid}" if repo else tid,
        metadata={"task_id": tid, "repo": repo, "title": str(task.get("title") or "")},
    )


def _run_claims_subprocess(argv: list[str]) -> subprocess.CompletedProcess[str]:
    nw_kwargs: dict[str, Any] = {}
    with contextlib.suppress(ModuleNotFoundError):
        from agent_procutil import no_window_kwargs

        nw_kwargs = dict(no_window_kwargs())
    return subprocess.run(  # noqa: S603
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30.0,
        **nw_kwargs,
    )


def _journal_parent_claim(
    parent_ref: str,
    *,
    kind: str,
    ref: str,
    note: str,
    worktrees_cmd: str | None = None,
) -> tuple[bool, bool, str | None]:
    """Journal outbound parent claim via ``--owner-ref`` (qualified) or ``--worktree`` (bare)."""
    cleaned = parent_ref.strip()
    if not cleaned:
        return False, False, "empty CE_PARENT_CLAIM_REF"
    exe = worktrees_cmd or shutil.which("agent-worktrees")
    if not exe:
        return False, False, "agent-worktrees command not found on PATH"
    selector_flags = ["--owner-ref", cleaned] if "/" in cleaned else ["--worktree", cleaned]
    argv = [exe, "claims", "add", kind, ref, *selector_flags, "--note", note, "--json"]
    proc = _run_claims_subprocess(argv)
    if proc.returncode != 0:
        return False, False, (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(proc.stdout or "")
        if isinstance(parsed, Mapping) and bool(parsed.get("deferred", False)):
            reason = str(parsed.get("reason") or "deferred")
            return False, True, reason
    return True, False, None


def cmd_bind(args: argparse.Namespace) -> int:
    """Bind a queued/claimed task to a worker/worktree and record outbound parent claims."""
    from .loop_commands import _resolve_cli_module
    from .queue_common import worker_id_for

    core = _resolve_cli_module()
    if not convergence_enabled():
        print("agent-dispatch bind: disabled by killswitch", file=sys.stderr)
        return 2
    machine, worktree = core._identity(args)
    worker_id = getattr(args, "worker_id", None) or (
        worker_id_for(machine, worktree) if (machine and worktree) else None
    )
    if not worker_id:
        print(
            "agent-dispatch bind: could not resolve worker identity; pass --worker or "
            "--machine/--worktree",
            file=sys.stderr,
        )
        return 2
    resolved_repo = core._scope_repo(args) or None
    with core._client(args) as client:
        current = client.get(args.task_id)
        if current.get("status") == "queued":
            bound_task = client.claim(
                worker_id,
                task_id=args.task_id,
                machine=machine,
                worktree=worktree,
                repo=resolved_repo or current.get("repo"),
            )
            if bound_task is None:
                print(
                    f"agent-dispatch bind: task {args.task_id} was not eligible to bind",
                    file=sys.stderr,
                )
                return 1
        elif current.get("owner") == worker_id:
            bound_task = current
        else:
            print(
                f"agent-dispatch bind: task {args.task_id} is in status "
                f"{current.get('status')!r} (owner={current.get('owner')!r})",
                file=sys.stderr,
            )
            return 1

    from .client_authority import qualify_task

    qualified = qualify_task(args, bound_task)
    task_claim_ref = str(qualified.get("claim_ref") or f"dispatch-task:{args.task_id}")
    allocate = bool(getattr(args, "allocate", False))
    bridge_ref = getattr(args, "bridge_ref", None)
    parent_ref = os.environ.get("CE_PARENT_CLAIM_REF", "").strip()
    claim_recorded = False
    claim_deferred = False
    claim_warning: str | None = None
    if allocate:
        from agent_cli_core import record_emergent_artifact

        record_emergent_artifact(
            "dispatch-task",
            task_claim_ref,
            metadata={"owner": worker_id, "bridge_ref": bridge_ref, "task_id": str(args.task_id)},
        )
        if parent_ref:
            note = f"task:{args.task_id}" + (f" bridge:{bridge_ref}" if bridge_ref else "")
            claim_recorded, claim_deferred, detail = _journal_parent_claim(
                parent_ref,
                kind="task",
                ref=task_claim_ref,
                note=note,
                worktrees_cmd=getattr(args, "worktrees_command", None),
            )
            if claim_deferred:
                claim_warning = f"deferred ({detail})" if detail else "deferred"
            elif detail:
                claim_warning = detail
    result: dict[str, Any] = {
        **dict(core._enrich(qualified)),
        "bound": True,
        "allocated": allocate,
        "claim_ref": task_claim_ref,
        "parent_claim_ref": parent_ref or None,
        "claim_recorded": claim_recorded,
        "claim_deferred": claim_deferred,
    }
    if claim_warning:
        result["claim_warning"] = claim_warning
    return emit_formatted(
        result,
        raw_fmt=getattr(args, "out_format", None),
        default_emit=core._emit,
    )


def register_bind_command(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "bind",
        help="atomically bind a task to a worker/worktree and (with --allocate) "
        "record outbound claims under CE_PARENT_CLAIM_REF",
    )
    p.add_argument("task_id")
    p.add_argument("--allocate", action="store_true", help="allocate/record outbound claim")
    p.add_argument("--worker", dest="worker_id", help="explicit worker id")
    p.add_argument("--machine", help="override machine identity")
    p.add_argument("--worktree", help="override worktree identity")
    p.add_argument("--repo", help="repository lane")
    p.add_argument("--bridge-ref", help="optional allocated bridge:// session URI to claim")
    p.add_argument("--worktrees-command", default=None, help=argparse.SUPPRESS)
    add_dry_run_flag(p)
    add_format_flag(p)
    p.set_defaults(func=cmd_bind)


def augment_lifecycle_and_events_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    core: Any,
) -> None:
    """Attach ``--dry-run`` to lifecycle verbs and ``--format`` to ``events``."""
    for verb in ("claim", "release", "yield", "complete", "abandon"):
        target_p = sub.choices.get(verb)
        if target_p is not None:
            add_dry_run_flag(target_p)
    events_p = sub.choices.get("events")
    if events_p is not None:
        add_format_flag(events_p)

        def _cmd_events_converged(args: argparse.Namespace) -> int:
            with core._client(args) as client:
                rows = client.events(args.task_id)
            return emit_formatted(
                rows,
                raw_fmt=getattr(args, "out_format", None),
                default_emit=core._emit,
                columns=("id", "task_id", "type"),
            )

        events_p.set_defaults(func=_cmd_events_converged)
