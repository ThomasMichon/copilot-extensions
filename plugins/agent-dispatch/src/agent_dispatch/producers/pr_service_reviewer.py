"""Built-in ``agent-dispatch`` PR-service reviewer emitter and evaluator combo.

Subscribes directly to an ``agent-pull-requests`` HTTP master endpoint
(``agent-pull-requests.repository-cache/v1``) and owns all ``agent-dispatch``
task creation, retained-task steering, retained relevance observation, and
whole-goal verification — keeping ``agent-pull-requests`` completely unaware of
``agent-dispatch``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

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
from .pr_service_subscription import (
    MAX_PAGES as MAX_PAGES,
)
from .pr_service_subscription import (
    load_state as _load_state,
)
from .pr_service_subscription import (
    save_state as _save_state,
)
from .pr_service_subscription import (
    settle_unsettled_predecessors as _settle_unsettled_predecessors,
)
from .pr_service_subscription import (
    subscribe_durable as _subscribe_durable,
)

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
        clean_url = validate_service_url(url)
        if not clean_url.startswith("http://127.0.0.1:"):
            raise ValueError(
                "pr_service_reviewer.url only accepts loopback http://127.0.0.1:<port>; "
                "configure authenticated https:// endpoints in host-local master.json"
            )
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
    _opt_int(data, "subscription_ttl_seconds", default=86400, minimum=14400, maximum=86400)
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


def _validate_emitter_identity(
    raw_identity: object,
    scope: PRServiceScope,
    dispatch_repo: str,
) -> dict[str, str]:
    identity = validate_identity(raw_identity, scope)
    if target_repo_for_identity(identity).casefold() != dispatch_repo.casefold():
        raise PRServiceUnavailableError("pr_service_identity_mismatch")
    return identity


def _collect_actions(
    pr_client: PRServiceClient,
    cfg: Mapping[str, Any],
    *,
    scope: PRServiceScope,
    now: int,
    filter_pr: int | None = None,
    deadline: float | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    target = _req_str(cfg, "target")
    reviewer = _req_str(cfg, "reviewer")
    dispatch_repo = _req_str(cfg, "dispatch_repo")
    max_age = _opt_int(cfg, "max_age_seconds", default=1800, minimum=1, maximum=86400)
    caps = pr_client.capabilities(target, deadline=deadline)
    expected_identity = _validate_emitter_identity(caps.identity, scope, dispatch_repo)

    actions: list[dict[str, Any]] = []
    unavailable_total = 0
    cursor: str | None = None
    after: int | None = None
    for _ in range(MAX_PAGES):
        page = pr_client.next_actions(
            target,
            reviewer=reviewer,
            max_age_seconds=max_age,
            after=after,
            cursor=cursor,
            deadline=deadline,
        )
        if page.get("protocol") != REVIEWER_ACTIONS_PROTOCOL:
            raise PRServiceUnavailableError("unexpected_reviewer_actions_protocol")
        identity = _validate_emitter_identity(page.get("identity"), scope, dispatch_repo)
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


def _recorded_receipt_task_ids(emitter_id: str) -> set[str]:
    from . import emitter

    data = emitter.read_receipts(emitter_id)
    return {
        str(row["task_id"])
        for row in data.get("receipts", [])
        if isinstance(row, Mapping) and isinstance(row.get("task_id"), str) and row["task_id"]
    }


def _record_receipt_if_missing(
    emitter_id: str,
    task: Mapping[str, Any],
    recorded_ids: set[str],
    *,
    tick_id: str | None,
    clock: Callable[[], float],
) -> None:
    from . import emitter

    task_id = task.get("id")
    if not isinstance(task_id, str) or not task_id or task_id in recorded_ids:
        return
    emitter._append_receipts(emitter_id, [dict(task)], tick_id=tick_id, clock=clock)
    recorded_ids.add(task_id)


def _steer_existing_task(
    client: Any,
    task: Mapping[str, Any],
    *,
    dedup: str,
    payload: Mapping[str, Any],
    emitter_id: str,
    state: dict[str, Any],
    state_path: Any,
) -> dict[str, Any] | None:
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

    pending_map: dict[str, Any] = state.setdefault("pending_steers", {})
    pending = pending_map.get(dedup)
    if (
        isinstance(pending, Mapping)
        and pending.get("task_id") == task_id
        and pending.get("head") == head
        and pending.get("base") == base
        and pending.get("event_id") == event_id
        and isinstance(pending.get("idempotency_key"), str)
    ):
        # First check whether the previously persisted steer was already accepted remotely.
        receipt_fn = getattr(client, "steer_receipt", None)
        if callable(receipt_fn):
            try:
                existing_receipt = receipt_fn(task_id, pending["idempotency_key"])
            except Exception:
                existing_receipt = None
            if isinstance(existing_receipt, Mapping) and existing_receipt:
                state["steered"][dedup] = {
                    "task_id": task_id,
                    "event_id": event_id,
                    "head": head,
                    "base": base,
                }
                pending_map.pop(dedup, None)
                _save_state(state_path, state)
                return None
        # Reuse the exact original request parameters across retries.
        expected_status = str(pending.get("expected_status") or "")
        expected_revision = (
            str(pending["expected_revision"])
            if isinstance(pending.get("expected_revision"), str) and pending["expected_revision"]
            else None
        )
        idem_key = str(pending["idempotency_key"])
        steer_fields = dict(pending["fields"])
        message = str(pending["message"])
    else:
        status = str(task.get("status") or "")
        if status not in _STEERABLE_STATUSES:
            return None
        if task.get("hold_reason") or task.get("awaiting_steer"):
            return None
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
        expected_status = status
        expected_revision = revision if isinstance(revision, str) and revision else None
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
                "revision": expected_revision or "",
                "head": head,
                "base": base,
                "event_id": event_id,
            }
        )
        message = (
            f"PR #{payload['pr_number']} updated to head {head[:12]} "
            f"(base {base[:12]}, event {event_id}); re-review."
        )
        # Persist the exact steer intent BEFORE sending so retries reuse the same key/CAS.
        pending_map[dedup] = {
            "task_id": task_id,
            "event_id": event_id,
            "head": head,
            "base": base,
            "expected_status": expected_status,
            "expected_revision": expected_revision,
            "idempotency_key": idem_key,
            "fields": steer_fields,
            "message": message,
        }
        _save_state(state_path, state)

    try:
        steered = client.steer(
            task_id,
            fields=steer_fields,
            sender=f"emitter:{emitter_id}",
            wake=True,
            message=message,
            expected_status=expected_status,
            expected_revision=expected_revision,
            idempotency_key=idem_key,
        )
    except Exception as exc:
        # Clear pending intent on explicit pre-acceptance CAS/state rejection (4xx)
        # so the next tick rebuilds from fresh task state; retain it on ambiguous
        # transport/5xx failures so retry reuses the exact original request.
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int) and status_code in {400, 404, 409, 422}:
            pending_map.pop(dedup, None)
            _save_state(state_path, state)
        raise
    # Checkpoint acceptance immediately, independent of later actions or acknowledgement.
    state["steered"][dedup] = {
        "task_id": task_id,
        "event_id": event_id,
        "head": head,
        "base": base,
    }
    pending_map.pop(dedup, None)
    _save_state(state_path, state)
    return {"task_id": task_id, "pr_number": payload["pr_number"], "head": head, "result": steered}


def _action_fingerprint(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "action": payload.get("action"),
        "head": payload.get("candidate_head"),
        "base": payload.get("candidate_base"),
        "event_id": payload.get("event_id"),
    }


def _require_budget(deadline: float | None, monotonic: Callable[[], float]) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0.0:
        raise PRServiceUnavailableError("pr_service_deadline_exceeded")
    return remaining


@contextlib.contextmanager
def _client_deadline(
    client: Any,
    deadline: float | None,
    *,
    monotonic: Callable[[], float],
) -> Iterator[None]:
    if deadline is None:
        yield
        return
    http = getattr(client, "_http", None)
    scope = getattr(http, "deadline_scope", None)
    if callable(scope):
        with scope(deadline, monotonic=monotonic):
            yield
        return
    client_scope = getattr(client, "deadline_scope", None)
    if callable(client_scope):
        with client_scope(deadline, monotonic=monotonic):
            yield
        return
    yield


def _apply_actions(
    client: Any,
    identity: Mapping[str, str],
    cfg: Mapping[str, Any],
    actions: list[dict[str, Any]],
    *,
    emitter_id: str,
    evaluator_ref: str | None,
    tick_id: str | None,
    clock: Callable[[], float],
    state: dict[str, Any],
    state_path: Any,
    deadline: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    use_progress: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    dispatch_repo = _req_str(cfg, "dispatch_repo")
    steer_enabled = bool(cfg.get("steer_retained", True))
    recorded_ids = _recorded_receipt_task_ids(emitter_id)
    created: list[dict[str, Any]] = []
    steered: list[dict[str, Any]] = []
    raw_progress = state.get("reconcile_progress") if use_progress else None
    progress: dict[str, Any] = dict(raw_progress) if isinstance(raw_progress, Mapping) else {}

    with _client_deadline(client, deadline, monotonic=monotonic):
        try:
            for action in actions:
                dedup, title, fields, payload = _build_task_fields(
                    identity, cfg, action, emitter_id=emitter_id, evaluator_ref=evaluator_ref,
                )
                fp = _action_fingerprint(payload)
                if use_progress and progress.get(dedup) == fp:
                    continue
                _require_budget(deadline, monotonic)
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
                    # Recover missing durable receipt for deduplicated tasks owned by this emitter.
                    if (
                        active.get("origin_ref") == emitter_id
                        and active.get("source") == "pr-service"
                    ):
                        _record_receipt_if_missing(
                            emitter_id, active, recorded_ids, tick_id=tick_id, clock=clock,
                        )
                    if steer_enabled:
                        _require_budget(deadline, monotonic)
                        task_detail = (
                            client.get(active["id"])
                            if hasattr(client, "get") and isinstance(active.get("id"), str)
                            else active
                        )
                        _require_budget(deadline, monotonic)
                        steer_out = _steer_existing_task(
                            client,
                            task_detail,
                            dedup=dedup,
                            payload=payload,
                            emitter_id=emitter_id,
                            state=state,
                            state_path=state_path,
                        )
                        if steer_out is not None:
                            steered.append(steer_out)
                    if use_progress:
                        progress[dedup] = fp
                        state["reconcile_pending"] = True
                        state["reconcile_progress"] = progress
                        _save_state(state_path, state)
                    continue
                _require_budget(deadline, monotonic)
                task = client.create(title, **fields)
                # Persist the receipt immediately on confirmation so later errors cannot drop it.
                _record_receipt_if_missing(
                    emitter_id, task, recorded_ids, tick_id=tick_id, clock=clock,
                )
                created.append(task)
                if use_progress:
                    progress[dedup] = fp
                    state["reconcile_pending"] = True
                    state["reconcile_progress"] = progress
                    _save_state(state_path, state)
        except (PRServiceUnavailableError, TimeoutError, httpx.TimeoutException) as exc:
            if (
                isinstance(exc, PRServiceUnavailableError)
                and exc.code != "pr_service_deadline_exceeded"
            ):
                raise
            if use_progress:
                state["reconcile_pending"] = True
                state["reconcile_progress"] = progress
                _save_state(state_path, state)
            if isinstance(exc, PRServiceUnavailableError):
                raise
            raise PRServiceUnavailableError("pr_service_deadline_exceeded") from exc
    return created, steered


@contextlib.contextmanager
def _locked_state_path(
    emitter_id: str,
    *,
    deadline: float | None,
    monotonic: Callable[[], float],
) -> Iterator[Any]:
    from . import emitter

    lock_budget = _require_budget(deadline, monotonic)
    lock_timeout = min(5.0, lock_budget) if lock_budget is not None else 5.0
    try:
        with emitter.locked_receipts_path(
            emitter_id, name="pr-service-state.json", timeout=lock_timeout,
        ) as state_path:
            yield state_path
    except TimeoutError as exc:
        raise PRServiceUnavailableError("pr_service_deadline_exceeded") from exc


def run_tick(
    client: Any,
    config: Mapping[str, Any],
    *,
    emitter_id: str,
    evaluator_ref: str | None = None,
    tick_id: str | None = None,
    clock: Callable[[], float] = time.time,
    pr_client: PRServiceClient | None = None,
) -> dict[str, Any]:
    """Subscribe to the PR service endpoint, receive updates, create & steer tasks."""
    cfg = validate_emitter_config(config)
    target = _req_str(cfg, "target")
    ttl = _opt_int(cfg, "subscription_ttl_seconds", default=86400, minimum=14400, maximum=86400)
    baseline_interval = _opt_int(
        cfg, "baseline_interval_seconds", default=300, minimum=30, maximum=86400,
    )
    require_sub = bool(cfg.get("require_subscription", False))
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())
    tick_budget = float(cfg.get("timeout_seconds") or svc.config.timeout_seconds)
    deadline = svc._monotonic() + tick_budget

    caps = svc.capabilities(target, deadline=deadline)
    _validate_emitter_identity(caps.identity, scope, _req_str(cfg, "dispatch_repo"))

    with _locked_state_path(
        emitter_id, deadline=deadline, monotonic=svc._monotonic,
    ) as state_path:
        state = _load_state(state_path)
        sub_mode = "subscription" if caps.subscriptions_supported else "poll-fallback"
        events_received: list[dict[str, Any]] = []
        ack_event_id: str | None = (
            str(state["unacked_event_id"])
            if isinstance(state.get("unacked_event_id"), str) and state["unacked_event_id"]
            else None
        )
        next_cursor = state.get("cursor")
        needs_reconcile = (
            bool(ack_event_id)
            or bool(state.get("unsettled_predecessors"))
            or bool(state.get("reconcile_pending"))
        )

        if caps.subscriptions_supported:
            reg_id = state.get("registration_id")
            expires_at = int(state.get("expires_at") or 0)
            renew_margin = min(600, max(60, ttl // 12))
            has_pending_sub = isinstance(state.get("pending_subscribe"), Mapping)
            more_events = False
            if (
                has_pending_sub
                or not isinstance(reg_id, str)
                or not reg_id
                or now >= expires_at - renew_margin
            ):
                after_arg = next_cursor if type(next_cursor) is int else None
                reg_id, _exp, sub_cursor, _gap = _subscribe_durable(
                    svc,
                    target,
                    emitter_id=emitter_id,
                    ttl=ttl,
                    after=after_arg,
                    now=now,
                    state=state,
                    state_path=state_path,
                    deadline=deadline,
                )
                ack_event_id = None
                state.pop("events_cursor", None)
                if sub_cursor is not None and next_cursor is None:
                    next_cursor = sub_cursor
                needs_reconcile = True

            try:
                page_cursor: int | None = (
                    int(state["events_cursor"])
                    if type(state.get("events_cursor")) is int
                    else None
                )
                for _ in range(MAX_PAGES):
                    ev_page = svc.events(
                        target,
                        registration_id=reg_id,
                        after=page_cursor,
                        limit=16,
                        deadline=deadline,
                    )
                    if ev_page.get("status") in {"cancelled", "expired"}:
                        raise PRServiceHttpError(404, "repository_registration_not_found")
                    raw_events = ev_page.get("events")
                    if isinstance(raw_events, list):
                        batch = [e for e in raw_events if isinstance(e, dict)]
                        events_received.extend(batch)
                        if batch:
                            last_page_ev = batch[-1]
                            if isinstance(last_page_ev.get("event_id"), str) and last_page_ev["event_id"]:
                                ack_event_id = last_page_ev["event_id"]
                                state["unacked_event_id"] = ack_event_id
                            if type(last_page_ev.get("sequence")) is int:
                                page_cursor = int(last_page_ev["sequence"])
                                state["events_cursor"] = page_cursor
                                next_cursor = page_cursor
                            _save_state(state_path, state)
                    if not ev_page.get("more"):
                        more_events = False
                        break
                    more_events = True
                    # Reserve half the tick budget for reconciliation + prefix acknowledgement
                    # so a deep backlog reconciles and advances in bounded prefixes instead of
                    # exhausting the deadline before acknowledging anything.
                    if events_received and (deadline - svc._monotonic()) <= tick_budget * 0.5:
                        break
            except PRServiceHttpError as exc:
                if exc.code in {"repository_history_gap", "repository_registration_not_found"}:
                    if events_received:
                        last_ev = events_received[-1]
                        if isinstance(last_ev.get("event_id"), str) and last_ev["event_id"]:
                            state["unacked_event_id"] = last_ev["event_id"]
                            _save_state(state_path, state)
                    state.pop("pending_subscribe", None)
                    state.pop("events_cursor", None)
                    reg_id, _exp, sub_cursor, _gap = _subscribe_durable(
                        svc,
                        target,
                        emitter_id=emitter_id,
                        ttl=ttl,
                        after=None,
                        now=now,
                        state=state,
                        state_path=state_path,
                        deadline=deadline,
                    )
                    ack_event_id = None
                    next_cursor = sub_cursor
                    needs_reconcile = True
                    more_events = False
                    events_received = []
                else:
                    raise

            if events_received:
                last_ev = events_received[-1]
                if isinstance(last_ev.get("event_id"), str) and last_ev["event_id"]:
                    ack_event_id = last_ev["event_id"]
                    state["unacked_event_id"] = ack_event_id
                    _save_state(state_path, state)
                if type(last_ev.get("sequence")) is int:
                    next_cursor = int(last_ev["sequence"])
            last_baseline = int(state.get("last_baseline_at") or 0)
            should_reconcile = (
                needs_reconcile
                or bool(events_received)
                or (now - last_baseline >= baseline_interval)
            )
        else:
            more_events = False
            if require_sub:
                raise PRServiceUnavailableError("pr_service_subscriptions_unsupported")
            should_reconcile = True

        created: list[dict[str, Any]] = []
        steered: list[dict[str, Any]] = []
        if should_reconcile:
            identity, actions = _collect_actions(
                svc, cfg, scope=scope, now=now, deadline=deadline,
            )
            created, steered = _apply_actions(
                client,
                identity,
                cfg,
                actions,
                emitter_id=emitter_id,
                evaluator_ref=evaluator_ref,
                tick_id=tick_id,
                clock=clock,
                state=state,
                state_path=state_path,
                deadline=deadline,
                monotonic=svc._monotonic,
                use_progress=True,
            )
            if not more_events:
                state["last_baseline_at"] = now
            state.pop("reconcile_pending", None)
            state.pop("reconcile_progress", None)
            _save_state(state_path, state)

        if caps.subscriptions_supported:
            _settle_unsettled_predecessors(svc, target, state, state_path, deadline=deadline)
            if ack_event_id is not None and state.get("registration_id"):
                svc.acknowledge(
                    target,
                    registration_id=str(state["registration_id"]),
                    event_id=ack_event_id,
                    deadline=deadline,
                )
                state.pop("unacked_event_id", None)
                if not more_events:
                    state.pop("events_cursor", None)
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
    tick_id: str | None = None,
    clock: Callable[[], float] = time.time,
    pr_client: PRServiceClient | None = None,
) -> dict[str, Any]:
    """On-demand reconcile for a single ``owner/repo#number`` PR."""
    cfg = validate_emitter_config(config)
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())
    deadline = svc._monotonic() + float(cfg.get("timeout_seconds") or svc.config.timeout_seconds)
    caps = svc.capabilities(_req_str(cfg, "target"), deadline=deadline)
    identity = _validate_emitter_identity(caps.identity, scope, _req_str(cfg, "dispatch_repo"))
    pr_num = _parse_change_ref(change_ref, identity["repo"])
    identity, actions = _collect_actions(
        svc, cfg, scope=scope, now=now, filter_pr=pr_num, deadline=deadline,
    )
    with _locked_state_path(
        emitter_id, deadline=deadline, monotonic=svc._monotonic,
    ) as state_path:
        state = _load_state(state_path)
        created, steered = _apply_actions(
            client,
            identity,
            cfg,
            actions,
            emitter_id=emitter_id,
            evaluator_ref=evaluator_ref,
            tick_id=tick_id or f"side-load:{change_ref}",
            clock=clock,
            state=state,
            state_path=state_path,
            deadline=deadline,
            monotonic=svc._monotonic,
            use_progress=False,
        )
        _save_state(state_path, state)
    return {"created": created, "steered": steered}

