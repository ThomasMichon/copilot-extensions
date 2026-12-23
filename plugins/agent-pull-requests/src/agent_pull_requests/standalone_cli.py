"""Standalone read, inspection, and wait CLI verbs for ``agent-pull-requests``.

Executes directly against federated master (when configured and covering the
exact provider/endpoint), the local ``WatchDaemon`` cache + dynamic subscription
store, and standalone in-process ``PRProtocolDriver`` implementations (GitHub/GHE,
Gitea, Azure DevOps) — with zero fallback to ``agent-worktrees`` PR commands.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from agent_cli_core import emit_records

from .cli_convergence import emit_status_formatted, select_output_format
from .cli_output import render_status as _untyped_render_status
from .github_peer import validate_claimant_dir
from .protocol_base import ProtocolError
from .protocol_drivers import get_protocol_driver, resolve_driver_and_config
from .repo_config import ResolvedRepoConfig
from .standalone_subscriptions import (
    WatchRequest,
    _try_daemon,
    enroll_for_read,
    enroll_for_review_lifecycle,
    observe_snapshot,
    read_cached_snapshot,
    resolve_state_root,
)
from .standalone_subscriptions import (
    fetch_from_master_if_covered as _fetch_from_master_if_covered,
)
from .standalone_subscriptions import (
    refine_config_from_master as _refine_config_from_master,
)
from .standalone_worktree import (
    canonical_provider_authority,
    extract_tracked_pr_binding,
    list_tracked_prs,
    resolve_active_tracked_pr,
    resolve_active_tracked_pr_entry,
)
from .watch_contract import ALL_TRANSITIONS as _WATCH_CONTRACT_TRANSITIONS
from .watch_contract import Baseline, PRSnapshot, compute_transitions

_WAIT_TERMINAL_STATES = frozenset({"MERGED", "CLOSED"})
_PROJECT_ENV = "AGENT_PULL_REQUESTS_PROJECT"
_render_status = cast(Callable[[dict[str, Any]], str], _untyped_render_status)
_MASTER_FALLBACK_ERROR_CODES = frozenset({
    "master_unreachable",
    "master_timeout",
    "master_http_error",
    "master_inventory_incomplete",
    "master_inventory_stale",
    "master_pr_not_found",
    "master_pr_stale",
    "master_pr_observation_error",
    "master_pr_facts_unavailable",
    "master_credential_unavailable",
    "master_target_unconfigured",
})


def _master_fallback_code(exc: BaseException) -> str | None:
    """Return error code when a federated-master read failure permits direct forge fallback.

    Security and integrity errors (identity mismatch, refused redirect, invalid or
    oversize response) remain fail-closed and return ``None``.
    """
    from .master_federation import MasterUnavailableError

    if isinstance(exc, MasterUnavailableError) and exc.code in _MASTER_FALLBACK_ERROR_CODES:
        return exc.code
    return None


def resolve_project(args: argparse.Namespace) -> str | None:
    explicit = getattr(args, "project", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    ambient = os.environ.get(_PROJECT_ENV, "").strip()
    return ambient or None


def resolve_cwd(args: argparse.Namespace) -> Path:
    raw = getattr(args, "claimant_dir", None)
    if raw is not None:
        return validate_claimant_dir(str(raw))
    return Path.cwd()


def emit_error(
    message: str, *, json_mode: bool, repo: str | None = None,
    number: int | None = None, exc: BaseException | None = None,
) -> None:
    from . import consumer_telemetry, rotating_logs

    active_exc = exc if exc is not None else sys.exc_info()[1]
    consumer_telemetry.note_failure_reason(message, exc=active_exc)
    rotating_logs.note_cli_detail(message)
    if json_mode:
        payload: dict[str, object] = {"error": message}
        if repo:
            payload["repo"] = repo
        if number is not None:
            payload["number"] = number
        if active_exc is not None and hasattr(active_exc, "retryable"):
            payload["retryable"] = bool(getattr(active_exc, "retryable", False))
            if hasattr(active_exc, "refresh_hint_sent"):
                payload["refresh_hint_sent"] = bool(getattr(active_exc, "refresh_hint_sent", False))
        print(json.dumps(payload))
    else:
        print(f"agent-pull-requests: {message}", file=sys.stderr)


def resolve_target(
    args: argparse.Namespace,
    *,
    verb: str,
    require_number: bool = True,
    state_root: Path | None = None,
) -> tuple[str, int | None, ResolvedRepoConfig]:
    """Resolve ``(repo, number, config)`` directly from args, local tracking YAML, and repo config."""
    cwd = resolve_cwd(args)
    project = resolve_project(args)
    explicit_repo = getattr(args, "repo", None)
    explicit_number = getattr(args, "number", None)
    protocol = getattr(args, "protocol", None)
    perspective = getattr(args, "perspective", None)
    api_base = getattr(args, "api_base", None) or ""

    resolved_repo: str | None = str(explicit_repo).strip() if explicit_repo else None
    resolved_number: int | None = explicit_number

    if require_number:
        if resolved_number is not None and (type(resolved_number) is not int or resolved_number < 1):
            raise ValueError("--number must be positive")
        if (resolved_repo is None or resolved_number is None) and not (
            resolved_repo is None and resolved_number is not None and project
        ):
            active = resolve_active_tracked_pr(cwd, project=project)
            if active is None:
                raise ValueError(
                    "no active pull request recorded for this worktree; "
                    "pass --repo and --number explicitly"
                )
            active_repo, active_number = active
            if resolved_repo and resolved_repo.casefold() != active_repo.casefold():
                raise ValueError(
                    f"cannot infer --number for {resolved_repo!r}: active worktree PR belongs to "
                    f"{active_repo!r} (#{active_number}); pass --number explicitly"
                )
            resolved_repo = resolved_repo or active_repo
            resolved_number = resolved_number if resolved_number is not None else active_number
            if type(resolved_number) is not int or resolved_number < 1:
                raise ValueError("--number must be positive")
            tracked_entry = resolve_active_tracked_pr_entry(cwd, project=project)
            if isinstance(tracked_entry, dict):
                t_proto, t_api = extract_tracked_pr_binding(tracked_entry)
                if t_proto:
                    if protocol and protocol.strip().lower() != t_proto:
                        raise ValueError(
                            f"active tracked PR {active_repo}#{active_number} belongs to {t_proto!r}, "
                            f"not {protocol!r}; pass --repo and --number explicitly"
                        )
                    protocol = protocol or t_proto
                if t_api:
                    eff_p = protocol or t_proto or "github"
                    if api_base and canonical_provider_authority(eff_p, api_base) != canonical_provider_authority(eff_p, t_api):
                        raise ValueError(
                            f"active tracked PR {active_repo}#{active_number} belongs to {t_api!r}, "
                            f"not {api_base!r}; pass --repo and --number explicitly"
                        )
                    api_base = api_base or t_api

    _driver, config = resolve_driver_and_config(
        repo=resolved_repo,
        protocol=protocol,
        perspective=perspective,
        api_base=api_base,
        project=project,
        verb=verb,
        cwd=cwd,
    )
    if state_root is not None and not getattr(args, "local_only", False):
        config, _ = _refine_config_from_master(args, config.repo, config, state_root=state_root)
    return config.repo, resolved_number, config


def resolve_pr_target(
    args: argparse.Namespace,
    *,
    verb: str,
    state_root: Path | None = None,
) -> tuple[str, int, ResolvedRepoConfig]:
    """Resolve a required ``(repo, number, config)`` triple."""
    repo, number, config = resolve_target(
        args, verb=verb, require_number=True, state_root=state_root,
    )
    if number is None or number < 1:
        raise ValueError("--number must be positive")
    return repo, number, config


def snapshot_from_status(
    status: dict[str, Any],
    *,
    provider: str,
    fallback_checks_state: str = "",
) -> PRSnapshot:
    raw_state = str(status.get("state") or "OPEN").upper()
    merged = bool(status.get("merged", False)) or raw_state == "MERGED"
    pr_state = "closed" if merged or raw_state == "CLOSED" else "open"
    raw_checks = status.get("checks_state")
    if raw_checks is None:
        raw_checks = status.get("checksState")
    checks_state = (
        str(raw_checks).lower()
        if raw_checks is not None and str(raw_checks).strip()
        else fallback_checks_state.lower()
    )
    return PRSnapshot(
        pr_state=pr_state,
        merged=merged,
        head_sha=str(status.get("headRefOid") or status.get("headSha") or status.get("head_sha") or ""),
        mergeable=str(status.get("mergeable") or ""),
        review_decision=str(status.get("reviewDecision") or status.get("review_decision") or ""),
        checks_state=checks_state,
        updated_at=str(status.get("updatedAt") or status.get("updated_at") or ""),
        provider=str(status.get("provider") or provider),
    )


def snapshot_from_cached_dict(raw: dict[str, Any], *, provider: str) -> PRSnapshot:
    obs = raw.get("observation")
    return PRSnapshot(
        pr_state=str(raw.get("pr_state") or "open"),
        merged=bool(raw.get("merged", False)),
        head_sha=str(raw.get("head_sha") or ""),
        mergeable=str(raw.get("mergeable") or ""),
        review_decision=str(raw.get("review_decision") or ""),
        checks_state=str(raw.get("checks_state") or "").lower(),
        updated_at=str(raw.get("updated_at") or ""),
        provider=str(raw.get("provider") or provider),
        observation=obs if isinstance(obs, dict) else None,
    )


def status_from_snapshot(
    repo: str, number: int, snap: PRSnapshot, *, source: str = "watch-cache",
) -> dict[str, Any]:
    state = "MERGED" if snap.merged else ("CLOSED" if snap.pr_state == "closed" else "OPEN")
    return {
        "repo": repo,
        "number": number,
        "state": state,
        "merged": snap.merged,
        "headRefOid": snap.head_sha,
        "mergeable": snap.mergeable,
        "reviewDecision": snap.review_decision,
        "checks_state": snap.checks_state,
        "updatedAt": snap.updated_at,
        "provider": snap.provider,
        "transport": source,
    }


_ALL_TRANSITIONS = frozenset(_WATCH_CONTRACT_TRANSITIONS) | frozenset({
    "approved", "changes_requested", "commented", "conflict", "mergeable",
    "checks_failed", "checks_succeeded", "checks_passed", "approval_dismissed",
    "merged", "closed", "pushed", "review_changed", "updated", "any",
})
_OBSERVATION_TRANSITIONS = frozenset({
    "approved", "changes_requested", "commented", "review_changed", "votes_changed",
    "approvals_changed", "threads_changed", "policies_changed", "gates_changed", "ready_for_human",
})


def _cursor_fields(snap: PRSnapshot) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "pr_state": snap.pr_state,
        "merged": snap.merged,
        "head_sha": snap.head_sha,
        "mergeable": snap.mergeable,
        "review_decision": snap.review_decision,
        "checks_state": snap.checks_state,
        "updated_at": snap.updated_at,
    }
    if isinstance(snap.observation, dict):
        fields["observation"] = snap.observation
    return fields


def snapshot_cursor(snap: PRSnapshot) -> str:
    """Encode an acknowledged baseline ``PRSnapshot`` into an opaque cursor token."""
    canonical = json.dumps(
        _cursor_fields(snap),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(canonical).decode("ascii").rstrip("=")
    return "cur1." + encoded


def decode_cursor(token: str, *, provider: str = "") -> PRSnapshot | None:
    """Decode a ``cur1.<base64url>`` baseline cursor back into its ``PRSnapshot``."""
    stripped = token.strip()
    if not stripped.startswith("cur1."):
        return None
    body = stripped[5:]
    padding = "=" * ((4 - len(body) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(body + padding)
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    obs = parsed.get("observation")
    return PRSnapshot(
        pr_state=str(parsed.get("pr_state") or "open"),
        merged=bool(parsed.get("merged", False)),
        head_sha=str(parsed.get("head_sha") or ""),
        mergeable=str(parsed.get("mergeable") or ""),
        review_decision=str(parsed.get("review_decision") or ""),
        checks_state=str(parsed.get("checks_state") or "").lower(),
        updated_at=str(parsed.get("updated_at") or ""),
        provider=provider,
        observation=obs if isinstance(obs, dict) else None,
    )


def _validate_until_tokens(raw_until: object) -> set[str]:
    if not raw_until:
        return set()
    tokens = {tok.strip().lower() for tok in str(raw_until).split(",") if tok.strip()}
    unknown = sorted(tokens - _ALL_TRANSITIONS)
    if unknown:
        supported = ", ".join(sorted(_ALL_TRANSITIONS))
        raise ValueError(f"unknown --until transition(s) {unknown}; supported: {supported}")
    return tokens


def _matched_transitions(
    current: PRSnapshot,
    baseline: PRSnapshot | None,
    until_tokens: set[str],
    *,
    baseline_cursor: str = "",
) -> list[str]:
    """Return transitions that actually occurred relative to ``baseline``."""
    matched: list[str] = []
    cur_cursor = snapshot_cursor(current)
    # Compare ONLY the serialized cursor fields (never unserialized provider observations).
    changed = (baseline_cursor != "" and cur_cursor != baseline_cursor) or (
        baseline is not None and _cursor_fields(current) != _cursor_fields(baseline)
    )
    head_changed = baseline is not None and current.head_sha != baseline.head_sha
    base_review = baseline.review_decision.upper() if baseline is not None else ""
    cur_review = current.review_decision.upper()
    base_checks = baseline.checks_state.lower() if baseline is not None else ""
    cur_checks = current.checks_state.lower()
    base_mergeable = baseline.mergeable.upper() if baseline is not None else ""
    cur_mergeable = current.mergeable.upper()

    if ("merged" in until_tokens or "any" in until_tokens) and current.merged and (
        baseline is None or not baseline.merged
    ):
        matched.append("merged")
    if ("closed" in until_tokens or "any" in until_tokens) and (
        current.pr_state == "closed" and not current.merged
    ) and (baseline is None or baseline.pr_state != "closed"):
        matched.append("closed")
    if ("pushed" in until_tokens or "any" in until_tokens) and head_changed:
        matched.append("pushed")
    b_obs = baseline.observation if baseline is not None and isinstance(baseline.observation, dict) else None
    c_obs = current.observation if isinstance(current.observation, dict) else None
    b_app = b_obs.get("approved_review_ids") if b_obs is not None else None
    c_app = c_obs.get("approved_review_ids") if c_obs is not None else None
    if "approved" in until_tokens or "any" in until_tokens:
        if isinstance(b_app, list) and isinstance(c_app, list):
            if set(c_app) - set(b_app):
                matched.append("approved")
        elif cur_review == "APPROVED" and base_review != "APPROVED":
            matched.append("approved")
    b_chg = b_obs.get("changes_requested_review_ids") if b_obs is not None else None
    c_chg = c_obs.get("changes_requested_review_ids") if c_obs is not None else None
    if "changes_requested" in until_tokens or "any" in until_tokens:
        if isinstance(b_chg, list) and isinstance(c_chg, list):
            if set(c_chg) - set(b_chg):
                matched.append("changes_requested")
        elif cur_review == "CHANGES_REQUESTED" and base_review != "CHANGES_REQUESTED":
            matched.append("changes_requested")
    if ("approval_dismissed" in until_tokens or "any" in until_tokens) and (
        base_review == "APPROVED" and cur_review != "APPROVED"
    ):
        matched.append("approval_dismissed")
    if ("review_changed" in until_tokens or "any" in until_tokens) and (
        baseline is not None and cur_review != base_review
    ):
        matched.append("review_changed")
    want_checks_ok = "checks_succeeded" in until_tokens or "checks_passed" in until_tokens or "any" in until_tokens
    if want_checks_ok and cur_checks == "success" and (base_checks != "success" or head_changed):
        matched.append("checks_succeeded" if "checks_succeeded" in until_tokens or "any" in until_tokens else "checks_passed")
    if ("checks_failed" in until_tokens or "any" in until_tokens) and (
        cur_checks in {"failure", "error"}
    ) and (base_checks not in {"failure", "error"} or head_changed):
        matched.append("checks_failed")
    if ("conflict" in until_tokens or "any" in until_tokens) and (
        cur_mergeable in {"CONFLICTING", "DIRTY"}
    ) and base_mergeable not in {"CONFLICTING", "DIRTY"}:
        matched.append("conflict")
    if ("mergeable" in until_tokens or "any" in until_tokens) and (
        cur_mergeable == "MERGEABLE"
    ) and base_mergeable != "MERGEABLE":
        matched.append("mergeable")
    if baseline is not None:
        wc_wanted = (
            _WATCH_CONTRACT_TRANSITIONS
            if "any" in until_tokens
            else tuple(t for t in _WATCH_CONTRACT_TRANSITIONS if t in until_tokens)
        )
        for fired in compute_transitions(Baseline.from_snapshot(baseline), current, wc_wanted):
            if fired not in matched:
                matched.append(fired)
        if ("commented" in until_tokens or "any" in until_tokens) and (
            isinstance(baseline.observation, dict) and isinstance(current.observation, dict)
        ):
            base_fp = baseline.observation.get("fingerprints")
            cur_fp = current.observation.get("fingerprints")
            if (
                isinstance(base_fp, dict) and isinstance(cur_fp, dict)
                and "comments" in base_fp and "comments" in cur_fp
                and base_fp["comments"] != cur_fp["comments"]
                and "commented" not in matched
            ):
                matched.append("commented")
    if "updated" in until_tokens and changed:
        matched.append("updated")
    if "any" in until_tokens and changed and not matched:
        matched.append("updated")
    return matched


def normalize_list_row(repo: str, item: dict[str, Any]) -> dict[str, object]:
    return {
        "repo": str(item.get("repo") or repo),
        "number": int(item.get("number") or 0),
        "title": str(item.get("title") or ""),
        "state": str(item.get("state") or "").lower(),
        "draft": bool(item.get("draft", item.get("isDraft", False))),
        "mergeable": str(item.get("mergeable") or ""),
        "review_decision": str(item.get("review_decision") or item.get("reviewDecision") or ""),
        "head_branch": str(item.get("head_branch") or item.get("headRefName") or ""),
        "base_branch": str(item.get("base_branch") or item.get("baseRefName") or ""),
        "head_sha": str(item.get("head_sha") or item.get("headRefOid") or ""),
        "url": str(item.get("url") or ""),
        "author": str(item.get("author") or ""),
        "updated_at": str(item.get("updated_at") or item.get("updatedAt") or ""),
    }


def normalize_check_rows(repo: str, number: int, payload: dict[str, Any]) -> list[dict[str, object]]:
    head_sha = str(payload.get("head_sha") or "")
    rollup_state = str(payload.get("state") or payload.get("checks_state") or "").lower()
    checks = payload.get("checks")
    rows: list[dict[str, object]] = []
    if isinstance(checks, list) and checks:
        for item in checks:
            if not isinstance(item, dict):
                continue
            raw_kind = str(item.get("kind") or "check_run")
            kind = "status" if raw_kind == "status_context" else raw_kind
            rows.append({
                "repo": repo,
                "number": number,
                "head_sha": head_sha,
                "rollup_state": rollup_state,
                "name": str(item.get("name") or item.get("context") or ""),
                "kind": kind,
                "status": str(item.get("status") or "").upper(),
                "conclusion": str(item.get("conclusion") or "").upper(),
                "details_url": str(item.get("details_url") or item.get("url") or ""),
            })
        return rows
    rows.append({
        "repo": repo,
        "number": number,
        "head_sha": head_sha,
        "rollup_state": rollup_state,
        "name": "checks_rollup",
        "kind": "rollup",
        "status": "COMPLETED" if rollup_state in {"success", "failure", "error"} else "PENDING",
        "conclusion": rollup_state.upper() if rollup_state else "UNKNOWN",
        "details_url": "",
    })
    return rows


def _cached_checks_state(
    repo: str, number: int, *, expected_head_sha: str, config: ResolvedRepoConfig,
    watch_request: WatchRequest | None, state_root: Path,
) -> str:
    """Reuse cached ``checks_state`` ONLY when the cached head SHA matches ``expected_head_sha``."""
    target_sha = expected_head_sha.strip().lower()
    if not target_sha:
        return ""
    cached = read_cached_snapshot(
        repo, number, config=config, ensure_temp=False, fetch_on_miss=False,
        watch_request=watch_request, state_root=state_root,
    )
    if cached is not None and isinstance(cached.get("snapshot"), dict):
        cached_sha = str(cached["snapshot"].get("head_sha") or "").strip().lower()
        if cached_sha and cached_sha == target_sha:
            return str(cached["snapshot"].get("checks_state") or "").lower()
    return ""


def fetch_status_standalone(
    repo: str,
    number: int,
    *,
    protocol: str | None = None,
    perspective: str | None = None,
    api_base: str = "",
    project: str | None = None,
    cwd: Path | None = None,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Direct standalone status fetch via ``PRProtocolDriver`` + automatic subscription."""
    driver, config = resolve_driver_and_config(
        repo=repo,
        protocol=protocol,
        perspective=perspective,
        api_base=api_base,
        project=project,
        verb="status",
        cwd=cwd,
    )
    root = resolve_state_root(explicit=state_root)
    enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
    status = driver.get_status(repo, number, config=config)
    observed_head = str(status.get("headRefOid") or status.get("headSha") or status.get("head_sha") or "")
    prior_checks = _cached_checks_state(
        repo,
        number,
        expected_head_sha=observed_head,
        config=config,
        watch_request=watch_request,
        state_root=root,
    )
    observe_snapshot(
        repo,
        number,
        snapshot_from_status(status, provider=config.protocol, fallback_checks_state=prior_checks),
        config=config,
        watch_request=watch_request,
        state_root=root,
    )
    return status


def run_status(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    status_override: Callable[[str, int], dict[str, Any]] | None = None,
) -> int:
    raw_fmt = getattr(args, "out_format", None)
    want_json = bool(getattr(args, "json", False) or raw_fmt in {"json", "jsonl"})
    root = resolve_state_root(explicit=state_root)
    try:
        if getattr(args, "all", False):
            cwd = resolve_cwd(args)
            prs = list_tracked_prs(cwd, project=resolve_project(args))
            payload: dict[str, Any] = {"has_pr": bool(prs), "prs": prs}
            if raw_fmt == "jsonl":
                emit_records(prs if prs else [payload], fmt="jsonl")
            elif want_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                if not prs:
                    print("no tracked pull requests for this worktree")
                for item in prs:
                    print(f"#{item.get('number')} ({item.get('repo', '')}) [{item.get('state', 'open')}] {item.get('url', '')}")
            return 0

        repo, number, config = resolve_pr_target(args, verb="status")
        m_cfg = getattr(args, "master_config", None)
        want_threads = bool(getattr(args, "threads", False) or getattr(args, "resolve_threads", False))
        master_client: Any = None
        if not getattr(args, "no_live", False):
            config, master_client = _refine_config_from_master(args, repo, config, state_root=root)
        if getattr(args, "resolve_threads", False):
            enroll_for_review_lifecycle(
                repo, number, config=config, watch_request=watch_request, state_root=root,
                master_config=m_cfg, master_client=master_client,
            )
        else:
            enroll_for_read(
                repo, number, config=config, watch_request=watch_request, state_root=root,
                master_config=m_cfg, master_client=master_client,
            )

        if getattr(args, "no_live", False):
            cached = read_cached_snapshot(
                repo, number, config=config, ensure_temp=True, fetch_on_miss=False,
                watch_request=watch_request, state_root=root,
            )
            if cached is not None and isinstance(cached.get("snapshot"), dict):
                snap = snapshot_from_cached_dict(cached["snapshot"], provider=config.protocol)
                status = status_from_snapshot(repo, number, snap, source="watch-cache")
            else:
                cwd = resolve_cwd(args)
                tracked = [
                    p for p in list_tracked_prs(cwd, project=resolve_project(args))
                    if p.get("number") == number
                    and str(p.get("repo") or "").casefold() == repo.casefold()
                ]
                status = {
                    "repo": repo,
                    "number": number,
                    "has_pr": bool(tracked),
                    "state": str(tracked[0].get("state", "UNKNOWN")).upper() if tracked else "UNKNOWN",
                    "url": str(tracked[0].get("url", "")) if tracked else "",
                    "provider": config.protocol,
                    "transport": "local-tracking",
                }
        else:
            master_result = None
            master_fallback_reason: str | None = None
            if not want_threads:
                try:
                    master_result = _fetch_from_master_if_covered(
                        args, repo, number, config, state_root=root, client=master_client,
                    )
                except RuntimeError as master_exc:
                    code = _master_fallback_code(master_exc)
                    if code is None:
                        raise
                    master_fallback_reason = code
            if master_result is not None:
                master_snap, status = master_result
                observe_snapshot(
                    repo, number, master_snap,
                    config=config, watch_request=watch_request, state_root=root,
                    master_config=m_cfg, master_client=master_client,
                )
            else:
                if status_override is not None:
                    status = status_override(repo, number)
                else:
                    driver = get_protocol_driver(config.protocol)
                    status = driver.get_status(repo, number, config=config)
                    if want_threads:
                        thread_data = driver.get_threads(repo, number, config=config)
                        status["threads"] = thread_data.get("threads", [])
                        if getattr(args, "resolve_threads", False):
                            resolved_ids: list[str] = []
                            for thread in status["threads"]:
                                if isinstance(thread, dict) and not thread.get("is_resolved") and thread.get("id"):
                                    tid = str(thread["id"])
                                    driver.set_thread_resolved(
                                        repo, number, tid, resolved=True, config=config,
                                    )
                                    resolved_ids.append(tid)
                            status["resolved_thread_ids"] = resolved_ids
                if master_fallback_reason is not None:
                    status = dict(status)
                    status.setdefault("transport", f"direct-{config.protocol}")
                    status["master_fallback_reason"] = master_fallback_reason
                observed_head = str(status.get("headRefOid") or status.get("headSha") or status.get("head_sha") or "")
                prior_checks = _cached_checks_state(
                    repo,
                    number,
                    expected_head_sha=observed_head,
                    config=config,
                    watch_request=watch_request,
                    state_root=root,
                )
                observe_snapshot(
                    repo, number,
                    snapshot_from_status(status, provider=config.protocol, fallback_checks_state=prior_checks),
                    config=config, watch_request=watch_request, state_root=root,
                    master_config=m_cfg, master_client=master_client,
                )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=want_json, repo=getattr(args, "repo", None), number=getattr(args, "number", None), exc=exc)
        return 2 if isinstance(exc, ValueError) else 1

    emit_status_formatted(
        status, raw_fmt=raw_fmt, json_flag=bool(getattr(args, "json", False)), render_fn=_render_status,
    )
    return 0


def run_list(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    fmt = select_output_format(getattr(args, "out_format", None), bool(getattr(args, "json", False)))
    want_json = fmt in {"json", "jsonl"}
    root = resolve_state_root(explicit=state_root)
    try:
        repo, _, config = resolve_target(args, verb="list", require_number=False, state_root=root)
        enroll_for_read(repo, None, config=config, watch_request=watch_request, state_root=root)
        driver = get_protocol_driver(config.protocol)
        raw_items = driver.list_pulls(repo, state=args.state, limit=args.limit, config=config)
        rows = [normalize_list_row(repo, item) for item in raw_items]
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=want_json, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    emit_records(
        rows,
        fmt=fmt,
        columns=("number", "state", "head_branch", "review_decision", "title"),
    )
    return 0


def run_checks(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    fmt = select_output_format(getattr(args, "out_format", None), bool(getattr(args, "json", False)))
    want_json = fmt in {"json", "jsonl"}
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config = resolve_pr_target(args, verb="checks", state_root=root)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        driver = get_protocol_driver(config.protocol)
        payload = driver.get_checks(repo, number, config=config)
        rows = normalize_check_rows(repo, number, payload)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=want_json, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    emit_records(
        rows,
        fmt=fmt,
        columns=("name", "kind", "status", "conclusion", "rollup_state"),
    )
    return 0


def run_wait(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    status_override: Callable[[str, int], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        interval = float(getattr(args, "interval", 15.0))
        timeout = float(getattr(args, "timeout", 600.0))
        if not math.isfinite(interval) or interval < 0 or not math.isfinite(timeout) or timeout < 0:
            raise ValueError("wait --interval and --timeout must be finite and non-negative")
        repo, number, config = resolve_pr_target(args, verb="wait")
        m_cfg = getattr(args, "master_config", None)
        config, master_client = _refine_config_from_master(args, repo, config, state_root=root)
        enroll_for_read(
            repo, number, config=config, watch_request=watch_request, state_root=root,
            master_config=m_cfg, master_client=master_client,
        )

        raw_until = getattr(args, "until", None)
        until_tokens = _validate_until_tokens(raw_until)
        unsupported_direct = sorted(until_tokens & {"threads_changed", "policies_changed", "gates_changed", "ready_for_human"})
        if unsupported_direct:
            raise ValueError(f"--until transition(s) {unsupported_direct} require rich observation streams unavailable in standalone wait")
        if config.protocol == "azure-devops" and (until_tokens & {"approvals_changed", "commented"}):
            raise ValueError(f"--until transition(s) {sorted(until_tokens & {'approvals_changed', 'commented'})} are unsupported for azure-devops (use votes_changed or review_changed)")
        if config.protocol in {"github", "gitea"} and "votes_changed" in until_tokens:
            raise ValueError(f"--until 'votes_changed' is unsupported for {config.protocol} (use approvals_changed or review_changed)")
        since_cursor = str(getattr(args, "since", None) or "").strip()

        driver = get_protocol_driver(config.protocol)
        deadline = time.monotonic() + timeout
        baseline_snap: PRSnapshot | None = (
            decode_cursor(since_cursor, provider=config.protocol) if since_cursor else None
        )
        baseline_cursor = since_cursor
        last_status: dict[str, Any] | None = None
        last_snap: PRSnapshot | None = None
        matched: list[str] = []
        timed_out = False

        while True:
            master_result = None
            wait_fallback_reason: str | None = None
            if master_client is not None:
                try:
                    master_result = _fetch_from_master_if_covered(
                        args, repo, number, config, state_root=root, client=master_client,
                    )
                except RuntimeError as master_exc:
                    code = _master_fallback_code(master_exc)
                    if code is None:
                        raise
                    wait_fallback_reason = code
            if master_result is not None:
                snap, status = master_result
                if "commented" in until_tokens:
                    raise ValueError("--until 'commented' is not exposed by federated master snapshots")
            elif status_override is not None:
                status = status_override(repo, number)
                snap = snapshot_from_status(status, provider=config.protocol)
            else:
                needs_obs = bool(until_tokens & _OBSERVATION_TRANSITIONS) or "any" in until_tokens
                daemon_cached = None if needs_obs else _try_daemon(
                    watch_request,
                    "cached_snapshot",
                    {
                        "repo": repo,
                        "number": number,
                        "protocol": config.protocol,
                        "api_base": config.api_base,
                        "perspective": config.perspective,
                        "ensure_temp": True,
                        "fetch_on_miss": True,
                    },
                )
                if daemon_cached is not None and isinstance(daemon_cached.get("snapshot"), dict):
                    snap = snapshot_from_cached_dict(
                        daemon_cached["snapshot"], provider=config.protocol,
                    )
                    status = status_from_snapshot(repo, number, snap, source="watch-daemon")
                else:
                    snap = driver.get_snapshot(repo, number, config=config)
                    status = status_from_snapshot(
                        repo, number, snap, source=f"direct-{config.protocol}",
                    )
            if wait_fallback_reason is not None:
                status = dict(status)
                status["master_fallback_reason"] = wait_fallback_reason
            observe_snapshot(
                repo, number, snap, config=config, watch_request=watch_request, state_root=root,
                master_config=m_cfg, master_client=master_client,
            )
            last_status = status
            last_snap = snap

            if until_tokens:
                if baseline_snap is None and not baseline_cursor:
                    if snap.merged and ("merged" in until_tokens or "any" in until_tokens):
                        matched = ["merged"]
                        break
                    if snap.pr_state == "closed" and not snap.merged and ("closed" in until_tokens or "any" in until_tokens):
                        matched = ["closed"]
                        break
                    baseline_snap = snap
                    baseline_cursor = snapshot_cursor(snap)
                matched = _matched_transitions(
                    snap, baseline_snap, until_tokens, baseline_cursor=baseline_cursor,
                )
                if matched:
                    break
                # Lazily adopt concrete fields that were unknown in the initial baseline
                # (e.g. mergeability "" -> MERGEABLE -> CONFLICTING) plus pending checks.
                if baseline_snap is not None:
                    updates: dict[str, Any] = {}
                    if not baseline_snap.mergeable and snap.mergeable:
                        updates["mergeable"] = snap.mergeable
                    if not baseline_snap.head_sha and snap.head_sha:
                        updates["head_sha"] = snap.head_sha
                    if not baseline_snap.review_decision and snap.review_decision:
                        updates["review_decision"] = snap.review_decision
                    if (not baseline_snap.checks_state and snap.checks_state) or (
                        snap.checks_state.lower() in {"pending", "in_progress", "queued"}
                        and baseline_snap.checks_state.lower() != snap.checks_state.lower()
                    ):
                        updates["checks_state"] = snap.checks_state.lower()
                    if updates:
                        baseline_snap = replace(baseline_snap, **updates)
            else:
                if str(status.get("state") or "").upper() in _WAIT_TERMINAL_STATES or snap.merged:
                    break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            sleep_fn(min(interval, remaining))
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None), exc=exc)
        return 2 if isinstance(exc, ValueError) else 1

    if last_status is None or last_snap is None:
        emit_error("wait ended without a snapshot", json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 1
    out_payload: dict[str, Any] = {
        **last_status,
        "cursor": snapshot_cursor(last_snap),
        "timedOut": timed_out,
        "timed_out": timed_out,
    }
    if until_tokens:
        out_payload["transitions"] = matched
    if json_mode:
        print(json.dumps(out_payload, indent=2, sort_keys=True))
    else:
        print(_render_status(last_status))
        print(f"timed out:       {'yes' if timed_out else 'no'}")
    if timed_out:
        return 3
    if until_tokens:
        return 0
    return 0 if str(last_status.get("state") or "").upper() == "MERGED" or last_snap.merged else 1


def run_cursor(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config = resolve_pr_target(args, verb="cursor", state_root=root)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        cached = read_cached_snapshot(
            repo, number, config=config, ensure_temp=True, fetch_on_miss=False,
            watch_request=watch_request, state_root=root,
        )
        cached_snap = cached.get("snapshot") if isinstance(cached, dict) else None
        cached_obs = cached_snap.get("observation") if isinstance(cached_snap, dict) else None
        if isinstance(cached_snap, dict) and isinstance(cached_obs, dict) and cached_obs.get("fingerprints"):
            snap = snapshot_from_cached_dict(cached_snap, provider=config.protocol)
        else:
            driver = get_protocol_driver(config.protocol)
            snap = driver.get_snapshot(repo, number, config=config)
            observe_snapshot(
                repo, number, snap, config=config, watch_request=watch_request, state_root=root,
            )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=False, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    print(snapshot_cursor(snap))
    return 0


def run_diff(
    args: argparse.Namespace, *, watch_request: WatchRequest | None = None, state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config = resolve_pr_target(args, verb="diff", state_root=root)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        payload = get_protocol_driver(config.protocol).get_diff(repo, number, config=config)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    unsupported = payload.get("supported") is False or bool(payload.get("error"))
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif unsupported:
        print(f"agent-pull-requests: {payload.get('error') or f'diff acquisition is not supported for {config.protocol}'}", file=sys.stderr)
    else:
        print(str(payload.get("diff") or ""))
    return 1 if unsupported else 0


def run_threads(
    args: argparse.Namespace, *, watch_request: WatchRequest | None = None, state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config = resolve_pr_target(args, verb="threads", state_root=root)
        enroll_for_review_lifecycle(repo, number, config=config, watch_request=watch_request, state_root=root)
        payload = get_protocol_driver(config.protocol).get_threads(repo, number, config=config)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"{len(payload.get('threads') or [])} thread(s) on {repo}#{number}")
    return 0


def run_bar(
    args: argparse.Namespace, *, watch_request: WatchRequest | None = None, state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting a partial readiness check without current-head reviewer clauses."""
    del watch_request, state_root
    emit_error(
        "standalone merge-bar evaluation requires current-head reviewer-evidence and finding clauses "
        "(--worktrees-command); refusing to report a partial check as PASS",
        json_mode=bool(getattr(args, "json", False)), repo=getattr(args, "repo", None), number=getattr(args, "number", None),
    )
    return 2


def run_rounds(
    args: argparse.Namespace, *, watch_request: WatchRequest | None = None, state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting thread counts for review-round convergence telemetry."""
    del watch_request, state_root
    emit_error(
        "standalone rounds convergence evaluation is not supported without --worktrees-command; "
        "refusing to report unrelated thread counts as round convergence",
        json_mode=bool(getattr(args, "json", False)), repo=getattr(args, "repo", None), number=getattr(args, "number", None),
    )
    return 2


def run_research(args: argparse.Namespace) -> int:
    """Fail closed rather than presenting static local config defaults as live provider research."""
    emit_error(
        "standalone live provider branch-protection research is not supported without --worktrees-command; "
        "use `agent-pull-requests subscriptions resolve-config` to inspect resolved local PR configuration",
        json_mode=bool(getattr(args, "json", False)), repo=getattr(args, "repo", None),
    )
    return 2


def run_author_capabilities(args: argparse.Namespace, *, state_root: Path | None = None) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, _, config = resolve_target(
            args, verb="author-capabilities", require_number=False, state_root=root,
        )
        payload = {
            "schema": "agent-pull-requests.standalone-capabilities", "version": 1, "standalone": True,
            "repo": repo, "provider": config.protocol, "api_base": config.api_base, "perspective": config.perspective,
            "operations": {
                "qualified-create": True, "metadata-update": True, "draft-ready": True, "reviewer-request": True,
                "comment-post": True, "review-submit": True,
                "thread-resolve": config.protocol in {"github", "azure-devops"},
                "thread-reopen": config.protocol in {"github", "azure-devops"},
                "pr-close": True, "source-push": True,
            },
        }
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0
