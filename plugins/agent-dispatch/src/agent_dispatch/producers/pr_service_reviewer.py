"""Built-in ``agent-dispatch`` PR-service reviewer emitter and evaluator combo.

Subscribes directly to an ``agent-pull-requests`` HTTP master endpoint
(``agent-pull-requests.repository-cache/v1``) and owns all ``agent-dispatch``
task creation, retained-task steering, retained relevance observation, and
whole-goal verification — keeping ``agent-pull-requests`` completely unaware of
``agent-dispatch``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from ..pr_service_client import (
    REVIEWER_ACTIONS_PROTOCOL,
    PRServiceClient,
    PRServiceHttpError,
    PRServiceScope,
    PRServiceUnavailableError,
    load_connection_config,
    target_repo_for_identity,
    validate_identity,
    validate_inventory,
    validate_service_url,
)

MAX_PAGES = 50
_SHA_RE = re.compile(r"^[a-f0-9]{40,64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CANONICAL_LANE_RE = re.compile(
    r"^[A-Za-z0-9.-]+\.[A-Za-z0-9-]+(?::\d+)?(?:/[A-Za-z0-9_.-]+){2,}$"
)
_ACTIVE_STATUSES = frozenset(
    {"proposed", "approved", "queued", "started", "suspended", "submitted"}
)
_STEERABLE_STATUSES = frozenset({"started", "suspended"})

_COMMON_KEYS = frozenset(
    {
        "target",
        "reviewer",
        "url",
        "credential_command",
        "ca_file",
        "master_config",
        "provider",
        "endpoint",
        "expected_repo",
        "account",
        "namespace",
        "max_age_seconds",
        "timeout_seconds",
    }
)
_EMITTER_KEYS = _COMMON_KEYS | frozenset(
    {
        "task_label",
        "dispatch_repo",
        "evaluator_ref",
        "steer_retained",
        "subscription_ttl_seconds",
        "require_subscription",
        "baseline_interval_seconds",
    }
)


def _req_str(cfg: Mapping[str, Any], key: str) -> str:
    val = cfg.get(key)
    if not isinstance(val, str) or not val.strip() or "\0" in val:
        raise ValueError(f"pr_service_reviewer.{key} must be a non-empty string")
    return val.strip()


def _opt_str(cfg: Mapping[str, Any], key: str) -> str | None:
    val = cfg.get(key)
    if val is None:
        return None
    return _req_str(cfg, key)


def _opt_int(
    cfg: Mapping[str, Any], key: str, *, default: int, minimum: int, maximum: int,
) -> int:
    val = cfg.get(key)
    if val is None:
        return default
    if type(val) is not int or not minimum <= val <= maximum:
        raise ValueError(f"pr_service_reviewer.{key} must be an integer in {minimum}..{maximum}")
    return val


def _validate_common(cfg: object) -> dict[str, Any]:
    if not isinstance(cfg, Mapping):
        raise ValueError("pr_service_reviewer config must be an object")
    _req_str(cfg, "target")
    _req_str(cfg, "reviewer")
    url = _opt_str(cfg, "url")
    if url is not None:
        validate_service_url(url)
    cred = cfg.get("credential_command")
    if cred is not None and (
        not isinstance(cred, list)
        or not cred
        or any(not isinstance(item, str) or not item or "\0" in item for item in cred)
    ):
        raise ValueError("pr_service_reviewer.credential_command must be a non-empty string list")
    _opt_str(cfg, "ca_file")
    _opt_str(cfg, "master_config")
    provider = _opt_str(cfg, "provider")
    if provider is not None and provider not in {"github", "gitea"}:
        raise ValueError("pr_service_reviewer.provider must be 'github' or 'gitea'")
    endpoint = _opt_str(cfg, "endpoint")
    if endpoint is not None:
        parsed = urlsplit(endpoint)
        if (
            endpoint.endswith("/")
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("pr_service_reviewer.endpoint must be a clean https:// base URL")
    expected_repo = _opt_str(cfg, "expected_repo")
    if expected_repo is not None and not _REPO_RE.fullmatch(expected_repo):
        raise ValueError("pr_service_reviewer.expected_repo must be 'owner/repo'")
    _opt_str(cfg, "account")
    _opt_str(cfg, "namespace")
    _opt_int(cfg, "max_age_seconds", default=1800, minimum=1, maximum=86400)
    timeout = cfg.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("pr_service_reviewer.timeout_seconds must be a number")
        if not math.isfinite(float(timeout)) or not 0.5 <= float(timeout) <= 120.0:
            raise ValueError("pr_service_reviewer.timeout_seconds must be in 0.5..120")
    return dict(cfg)


def validate_emitter_config(cfg: object) -> dict[str, Any]:
    data = _validate_common(cfg)
    extra = sorted(set(data) - _EMITTER_KEYS)
    if extra:
        raise ValueError(f"unknown pr_service_reviewer emitter key(s): {extra}")
    _req_str(data, "task_label")
    lane = _req_str(data, "dispatch_repo")
    if (
        not _CANONICAL_LANE_RE.fullmatch(lane)
        or lane.endswith(".git")
        or any(part in (".", "..") for part in lane.split("/"))
    ):
        raise ValueError("pr_service_reviewer.dispatch_repo must be a canonical host/owner/repo lane")
    _opt_str(data, "evaluator_ref")
    for flag in ("steer_retained", "require_subscription"):
        if flag in data and not isinstance(data[flag], bool):
            raise ValueError(f"pr_service_reviewer.{flag} must be true/false")
    _opt_int(data, "subscription_ttl_seconds", default=3600, minimum=60, maximum=86400)
    _opt_int(data, "baseline_interval_seconds", default=300, minimum=30, maximum=86400)
    return data


def validate_evaluator_config(cfg: object) -> dict[str, Any]:
    data = _validate_common(cfg)
    extra = sorted(set(data) - _COMMON_KEYS)
    if extra:
        raise ValueError(f"unknown pr_service_reviewer evaluator key(s): {extra}")
    return data


def _scope_from_config(cfg: Mapping[str, Any]) -> PRServiceScope:
    return PRServiceScope(
        expected_provider=_opt_str(cfg, "provider"),
        expected_endpoint=_opt_str(cfg, "endpoint"),
        expected_repo=_opt_str(cfg, "expected_repo"),
        expected_account=_opt_str(cfg, "account"),
        expected_namespace=_opt_str(cfg, "namespace"),
    )


def _client_from_config(
    cfg: Mapping[str, Any], *, clock: Callable[[], float] = time.time,
) -> PRServiceClient:
    conn = load_connection_config(
        url=_opt_str(cfg, "url"),
        credential_command=cfg.get("credential_command"),
        ca_file=_opt_str(cfg, "ca_file"),
        master_config=_opt_str(cfg, "master_config"),
        timeout_seconds=cfg.get("timeout_seconds"),
    )
    return PRServiceClient(conn, clock=clock)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _dedup_key(identity: Mapping[str, str], reviewer: str, pr_number: int) -> str:
    return "pr-review:" + _digest({**identity, "reviewer": reviewer.casefold(), "pr": pr_number})


def _parse_change_ref(change_ref: str, repo: str) -> int:
    ref_repo, sep, number = change_ref.rpartition("#")
    if (
        not sep
        or ref_repo.casefold() != repo.casefold()
        or not number.isascii()
        or not number.isdecimal()
        or not 0 < int(number) <= 2**63 - 1
    ):
        raise PRServiceUnavailableError("change_ref_outside_emitter_scope")
    return int(number)


def _load_state(path: Any) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "steered": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "steered": {}}
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return {"version": 1, "steered": {}}
    if not isinstance(doc.get("steered"), dict):
        doc["steered"] = {}
    return doc


def _save_state(path: Any, state: Mapping[str, Any]) -> None:
    from . import emitter

    emitter._write_receipt_lines(path, [json.dumps(state, sort_keys=True, allow_nan=False)])


def _collect_actions(
    pr_client: PRServiceClient,
    cfg: Mapping[str, Any],
    *,
    scope: PRServiceScope,
    now: int,
    filter_pr: int | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    target = _req_str(cfg, "target")
    reviewer = _req_str(cfg, "reviewer")
    max_age = _opt_int(cfg, "max_age_seconds", default=1800, minimum=1, maximum=86400)
    caps = pr_client.capabilities(target)
    expected_identity = validate_identity(caps.identity, scope)

    actions: list[dict[str, Any]] = []
    unavailable_total = 0
    cursor: str | None = None
    after: int | None = None
    for _ in range(MAX_PAGES):
        page = pr_client.next_actions(
            target, reviewer=reviewer, max_age_seconds=max_age, after=after, cursor=cursor,
        )
        if page.get("protocol") != REVIEWER_ACTIONS_PROTOCOL:
            raise PRServiceUnavailableError("unexpected_reviewer_actions_protocol")
        identity = validate_identity(page.get("identity"), scope)
        if identity != expected_identity:
            raise PRServiceUnavailableError("feed_identity_changed")
        validate_inventory(page.get("inventory"), now=now, max_age_seconds=max_age)
        page_cursor = page.get("cursor")
        if not isinstance(page_cursor, str) or not page_cursor:
            raise PRServiceUnavailableError("missing_page_cursor")
        if cursor is None:
            cursor = page_cursor
        elif page_cursor != cursor:
            raise PRServiceUnavailableError("page_cursor_changed")
        raw_unavail = page.get("unavailable")
        if isinstance(raw_unavail, list):
            unavailable_total += len(raw_unavail)
        raw_actions = page.get("next_actions")
        if not isinstance(raw_actions, list):
            raise PRServiceUnavailableError("invalid_next_actions_list")
        for item in raw_actions:
            if not isinstance(item, Mapping):
                raise PRServiceUnavailableError("invalid_next_action_item")
            if item.get("action") == "rebase" and item.get("actor_role") == "author":
                continue
            pr_num = item.get("pr")
            if type(pr_num) is not int or not 0 < pr_num <= 2**63 - 1:
                raise PRServiceUnavailableError("invalid_feed_pr")
            if filter_pr is not None and pr_num != filter_pr:
                continue
            if (
                item.get("action") not in {"initial_verdict", "new_verdict"}
                or item.get("actor_role") != "reviewer"
                or str(item.get("actor") or "").casefold() != reviewer.casefold()
                or item.get("reason") not in {"author_create", "author_update"}
            ):
                raise PRServiceUnavailableError("unsupported_reviewer_action")
            cand = item.get("candidate")
            cause = item.get("cause")
            exp = item.get("expires_at")
            if (
                not isinstance(cand, Mapping)
                or set(cand) != {"head", "base"}
                or any(not isinstance(v, str) or not _SHA_RE.fullmatch(v) for v in cand.values())
                or not isinstance(cause, Mapping)
                or not isinstance(cause.get("event_id"), str)
                or not cause["event_id"]
                or type(exp) is not int
                or exp <= now
            ):
                raise PRServiceUnavailableError("invalid_or_expired_action")
            actions.append(dict(item))
        if not page.get("more"):
            break
        next_after = page.get("next_after")
        if type(next_after) is not int or (after is not None and next_after <= after):
            raise PRServiceUnavailableError("invalid_next_after_cursor")
        after = next_after
    else:
        raise PRServiceUnavailableError("next_actions_page_limit_exceeded")

    if not actions and unavailable_total > 0 and filter_pr is None:
        raise PRServiceUnavailableError("all_reviewer_actions_unavailable")
    return expected_identity, actions


def _build_task_fields(
    identity: Mapping[str, str],
    cfg: Mapping[str, Any],
    action: Mapping[str, Any],
    *,
    emitter_id: str,
    evaluator_ref: str | None = None,
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    reviewer = _req_str(cfg, "reviewer")
    task_label = _req_str(cfg, "task_label")
    dispatch_repo = _req_str(cfg, "dispatch_repo")
    eff_evaluator_ref = evaluator_ref or _opt_str(cfg, "evaluator_ref")
    pr_num = int(action["pr"])
    cand = action["candidate"]
    cause = action["cause"]
    target_repo = target_repo_for_identity(identity)
    dedup = _dedup_key(identity, reviewer, pr_num)
    payload: dict[str, Any] = {
        "kind": "pr-reviewer-action",
        "version": 1,
        "target": _req_str(cfg, "target"),
        "provider": identity["provider"],
        "endpoint": identity["endpoint"],
        "repo": identity["repo"],
        "target_repo": target_repo,
        "pr_number": pr_num,
        "reviewer": reviewer,
        "action": action["action"],
        "reason": action["reason"],
        "candidate_head": cand["head"],
        "candidate_base": cand["base"],
        "event_id": cause["event_id"],
        "observed_at": action.get("observed_at"),
        "expires_at": action.get("expires_at"),
    }
    title = f"Review {identity['repo']}#{pr_num} ({reviewer})"
    prompt = (
        f"Review pull request #{pr_num} in {target_repo} as {reviewer} "
        f"(action={action['action']}, head={cand['head'][:12]}, base={cand['base'][:12]}). "
        "Retain this task while the pull request remains open and address follow-up steers."
    )
    fields: dict[str, Any] = {
        "prompt": prompt,
        "labels": [task_label, "recipe:reviewer"],
        "repo": dispatch_repo,
        "dedup_key": dedup,
        "exclusive_key": dedup,
        "payload_inline": json.dumps(payload, sort_keys=True, separators=(",", ":")),
        "payload_ref": f"{target_repo}#{pr_num}",
        "source": "pr-service",
        "origin_ref": emitter_id,
        "evaluator_ref": eff_evaluator_ref,
        "require_verification": True,
    }
    return dedup, title, fields, payload


def _steer_existing_task(
    client: Any,
    task: Mapping[str, Any],
    *,
    dedup: str,
    payload: Mapping[str, Any],
    emitter_id: str,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    status = str(task.get("status") or "")
    if status not in _STEERABLE_STATUSES:
        return None
    if task.get("hold_reason") or task.get("awaiting_steer"):
        return None
    task_id = str(task.get("id") or "")
    if not task_id:
        return None
    head = str(payload["candidate_head"])
    base = str(payload["candidate_base"])
    event_id = str(payload["event_id"])
    prev = state["steered"].get(dedup)
    if (
        isinstance(prev, Mapping)
        and prev.get("task_id") == task_id
        and prev.get("head") == head
        and prev.get("base") == base
        and prev.get("event_id") == event_id
    ):
        return None
    # Compare against original task creation payload to avoid steering the initial head.
    raw_inline = task.get("payload_inline")
    if prev is None and isinstance(raw_inline, str) and raw_inline.strip():
        try:
            orig = json.loads(raw_inline)
        except ValueError:
            orig = None
        if (
            isinstance(orig, Mapping)
            and orig.get("candidate_head") == head
            and orig.get("candidate_base") == base
            and orig.get("event_id") == event_id
        ):
            return None
    revision = task.get("steering_revision")
    steer_fields = {
        "kind": "pr-reviewer-action",
        "version": 1,
        "action": payload["action"],
        "reason": payload["reason"],
        "pr_number": payload["pr_number"],
        "candidate_head": head,
        "candidate_base": base,
        "event_id": event_id,
    }
    idem_key = "pr-steer:" + _digest(
        {
            "task_id": task_id,
            "revision": revision or "",
            "head": head,
            "base": base,
            "event_id": event_id,
        }
    )
    message = (
        f"PR #{payload['pr_number']} updated to head {head[:12]} "
        f"(base {base[:12]}, event {event_id}); re-review."
    )
    steered = client.steer(
        task_id,
        fields=steer_fields,
        sender=f"emitter:{emitter_id}",
        wake=True,
        message=message,
        expected_status=status,
        expected_revision=revision if isinstance(revision, str) and revision else None,
        idempotency_key=idem_key,
    )
    state["steered"][dedup] = {
        "task_id": task_id,
        "event_id": event_id,
        "head": head,
        "base": base,
    }
    return {"task_id": task_id, "pr_number": payload["pr_number"], "head": head, "result": steered}


def _apply_actions(
    client: Any,
    identity: Mapping[str, str],
    cfg: Mapping[str, Any],
    actions: list[dict[str, Any]],
    *,
    emitter_id: str,
    evaluator_ref: str | None,
    state: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    dispatch_repo = _req_str(cfg, "dispatch_repo")
    steer_enabled = bool(cfg.get("steer_retained", True))
    created: list[dict[str, Any]] = []
    steered: list[dict[str, Any]] = []

    for action in actions:
        dedup, title, fields, payload = _build_task_fields(
            identity, cfg, action, emitter_id=emitter_id, evaluator_ref=evaluator_ref,
        )
        existing_rows = client.lookup_dedup(dedup, repo=dispatch_repo)
        active = next(
            (
                row
                for row in (existing_rows if isinstance(existing_rows, list) else [])
                if isinstance(row, Mapping) and row.get("status") in _ACTIVE_STATUSES
            ),
            None,
        )
        if active is not None:
            if steer_enabled:
                task_detail = (
                    client.get(active["id"])
                    if hasattr(client, "get") and isinstance(active.get("id"), str)
                    else active
                )
                steer_out = _steer_existing_task(
                    client,
                    task_detail,
                    dedup=dedup,
                    payload=payload,
                    emitter_id=emitter_id,
                    state=state,
                )
                if steer_out is not None:
                    steered.append(steer_out)
            continue
        task = client.create(title, **fields)
        created.append(task)
    return created, steered


def _extract_subscription(sub: Mapping[str, Any], *, now: int, ttl: int) -> tuple[str, int, int | None]:
    inner = sub.get("subscription")
    row = inner if isinstance(inner, Mapping) else sub
    reg_id = row.get("registration_id")
    if not isinstance(reg_id, str) or not reg_id:
        raise PRServiceUnavailableError("invalid_subscription_response")
    expires_at = row.get("expires_at")
    exp_int = int(expires_at) if type(expires_at) is int else (now + ttl)
    cursor: int | None = None
    if type(row.get("acknowledged")) is int:
        cursor = int(row["acknowledged"])
    elif isinstance(sub.get("baseline"), Mapping) and type(sub["baseline"].get("cursor")) is int:
        cursor = int(sub["baseline"]["cursor"])
    elif type(sub.get("cursor")) is int:
        cursor = int(sub["cursor"])
    return reg_id, exp_int, cursor


def run_tick(
    client: Any,
    config: Mapping[str, Any],
    *,
    emitter_id: str,
    evaluator_ref: str | None = None,
    clock: Callable[[], float] = time.time,
    pr_client: PRServiceClient | None = None,
) -> dict[str, Any]:
    """Subscribe to the PR service endpoint, receive updates, create & steer tasks."""
    from . import emitter

    cfg = validate_emitter_config(config)
    target = _req_str(cfg, "target")
    ttl = _opt_int(cfg, "subscription_ttl_seconds", default=3600, minimum=60, maximum=86400)
    baseline_interval = _opt_int(
        cfg, "baseline_interval_seconds", default=300, minimum=30, maximum=86400,
    )
    require_sub = bool(cfg.get("require_subscription", False))
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())

    caps = svc.capabilities(target)
    validate_identity(caps.identity, scope)

    with emitter.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
        state = _load_state(state_path)
        sub_mode = "subscription" if caps.subscriptions_supported else "poll-fallback"
        events_received: list[dict[str, Any]] = []
        ack_event_id: str | None = None
        next_cursor = state.get("cursor")
        needs_reconcile = False

        if caps.subscriptions_supported:
            reg_id = state.get("registration_id")
            expires_at = int(state.get("expires_at") or 0)
            renew_margin = min(60, max(10, ttl // 4))
            if not isinstance(reg_id, str) or not reg_id or now >= expires_at - renew_margin:
                req_id = f"dispatch:{emitter_id}:{uuid.uuid4().hex[:12]}"
                after_arg = next_cursor if type(next_cursor) is int else None
                try:
                    sub = svc.subscribe(target, request_id=req_id, ttl=ttl, after=after_arg)
                except PRServiceHttpError as exc:
                    if exc.code == "repository_history_gap":
                        sub = svc.subscribe(target, request_id=req_id, ttl=ttl, after=None)
                        next_cursor = None
                        needs_reconcile = True
                    else:
                        raise
                reg_id, exp_int, sub_cursor = _extract_subscription(sub, now=now, ttl=ttl)
                state["registration_id"] = reg_id
                state["request_id"] = req_id
                state["expires_at"] = exp_int
                if sub_cursor is not None and next_cursor is None:
                    next_cursor = sub_cursor
                needs_reconcile = True

            try:
                page_cursor = next_cursor if type(next_cursor) is int else None
                for _ in range(MAX_PAGES):
                    ev_page = svc.events(
                        target,
                        registration_id=reg_id,
                        after=page_cursor,
                        limit=16,
                    )
                    if ev_page.get("status") in {"cancelled", "expired"}:
                        raise PRServiceHttpError(404, "repository_registration_not_found")
                    raw_events = ev_page.get("events")
                    if isinstance(raw_events, list):
                        batch = [e for e in raw_events if isinstance(e, dict)]
                        events_received.extend(batch)
                        if batch and type(batch[-1].get("sequence")) is int:
                            page_cursor = int(batch[-1]["sequence"])
                    if not ev_page.get("more"):
                        break
            except PRServiceHttpError as exc:
                if exc.code in {"repository_history_gap", "repository_registration_not_found"}:
                    req_id = f"dispatch:{emitter_id}:{uuid.uuid4().hex[:12]}"
                    sub = svc.subscribe(target, request_id=req_id, ttl=ttl, after=None)
                    reg_id, exp_int, sub_cursor = _extract_subscription(sub, now=now, ttl=ttl)
                    state["registration_id"] = reg_id
                    state["request_id"] = req_id
                    state["expires_at"] = exp_int
                    next_cursor = sub_cursor
                    needs_reconcile = True
                    events_received = []
                else:
                    raise

            if events_received:
                last_ev = events_received[-1]
                if isinstance(last_ev.get("event_id"), str) and last_ev["event_id"]:
                    ack_event_id = last_ev["event_id"]
                if type(last_ev.get("sequence")) is int:
                    next_cursor = int(last_ev["sequence"])
            last_baseline = int(state.get("last_baseline_at") or 0)
            should_reconcile = (
                needs_reconcile
                or bool(events_received)
                or (now - last_baseline >= baseline_interval)
            )
        else:
            if require_sub:
                raise PRServiceUnavailableError("pr_service_subscriptions_unsupported")
            should_reconcile = True

        created: list[dict[str, Any]] = []
        steered: list[dict[str, Any]] = []
        if should_reconcile:
            identity, actions = _collect_actions(svc, cfg, scope=scope, now=now)
            created, steered = _apply_actions(
                client,
                identity,
                cfg,
                actions,
                emitter_id=emitter_id,
                evaluator_ref=evaluator_ref,
                state=state,
            )
            state["last_baseline_at"] = now

        if caps.subscriptions_supported and ack_event_id is not None and state.get("registration_id"):
            svc.acknowledge(
                target, registration_id=str(state["registration_id"]), event_id=ack_event_id,
            )
        if type(next_cursor) is int:
            state["cursor"] = next_cursor
        _save_state(state_path, state)

    return {
        "subscription_mode": sub_mode,
        "events_received": len(events_received),
        "reconciled": should_reconcile,
        "created": created,
        "steered": steered,
    }


def run_side_load(
    client: Any,
    config: Mapping[str, Any],
    change_ref: str,
    *,
    emitter_id: str,
    evaluator_ref: str | None = None,
    clock: Callable[[], float] = time.time,
    pr_client: PRServiceClient | None = None,
) -> dict[str, Any]:
    """On-demand reconcile for a single ``owner/repo#number`` PR."""
    from . import emitter

    cfg = validate_emitter_config(config)
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())
    caps = svc.capabilities(_req_str(cfg, "target"))
    identity = validate_identity(caps.identity, scope)
    pr_num = _parse_change_ref(change_ref, identity["repo"])
    identity, actions = _collect_actions(svc, cfg, scope=scope, now=now, filter_pr=pr_num)
    with emitter.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
        state = _load_state(state_path)
        created, steered = _apply_actions(
            client,
            identity,
            cfg,
            actions,
            emitter_id=emitter_id,
            evaluator_ref=evaluator_ref,
            state=state,
        )
        _save_state(state_path, state)
    return {"created": created, "steered": steered}

