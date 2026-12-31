"""Pure status, vote, and payload reduction helpers for the standalone Azure DevOps driver."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def ado_error_detail(payload: Any) -> str:
    if isinstance(payload, dict):
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return str(payload)[:300]


def derive_ado_review_decision(reviewers: list[Any]) -> str:
    votes: list[int] = []
    for item in reviewers:
        if isinstance(item, dict):
            vote = item.get("vote")
            if isinstance(vote, int) and vote != 0:
                votes.append(vote)
    if any(v < 0 for v in votes):
        return "CHANGES_REQUESTED"
    if any(v > 0 for v in votes):
        return "APPROVED"
    return ""


def votes_observation(reviewers: list[Any]) -> dict[str, Any]:
    entries = sorted(
        (
            str(r.get("id") or r.get("uniqueName") or r.get("displayName") or ""),
            int(r.get("vote") or 0),
        )
        for r in reviewers
        if isinstance(r, dict)
    )
    digest = hashlib.sha256(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"fingerprints": {"votes": digest}}


def derive_ado_checks_state(
    statuses: list[Any],
    *,
    latest_iteration_id: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Reduce ADO PR statuses scoped to ``latest_iteration_id`` (plus unscoped) using latest per context."""
    latest_by_context: dict[tuple[str, str], tuple[tuple[str, int], dict[str, Any]]] = {}
    for idx, item in enumerate(statuses):
        if not isinstance(item, dict):
            continue
        raw_iter = item.get("iterationId")
        if latest_iteration_id is not None and isinstance(raw_iter, int) and raw_iter > 0:
            if raw_iter != latest_iteration_id:
                continue
        ctx = item.get("context") or {}
        genre = str(ctx.get("genre") or "") if isinstance(ctx, dict) else ""
        name_part = str(ctx.get("name") or "") if isinstance(ctx, dict) else ""
        ctx_key = (genre.casefold(), name_part.casefold())
        ts = str(item.get("updatedDate") or item.get("creationDate") or "")
        raw_id = item.get("id")
        item_id = raw_id if type(raw_id) is int else idx
        rank = (ts, item_id)
        prev = latest_by_context.get(ctx_key)
        if prev is None or rank >= prev[0]:
            latest_by_context[ctx_key] = (rank, item)

    checks: list[dict[str, Any]] = []
    states: set[str] = set()
    for _, item in latest_by_context.values():
        raw_state = str(item.get("state") or "").lower()
        ctx = item.get("context") or {}
        ctx_genre = str(ctx.get("genre") or "") if isinstance(ctx, dict) else ""
        ctx_name = str(ctx.get("name") or "") if isinstance(ctx, dict) else ""
        name = f"{ctx_genre}/{ctx_name}".strip("/")
        checks.append({
            "name": name,
            "context_genre": ctx_genre,
            "context_name": ctx_name,
            "status": raw_state,
            "conclusion": raw_state,
            "url": str(item.get("targetUrl") or ""),
            "description": str(item.get("description") or ""),
            "iteration_id": item.get("iterationId"),
            "kind": "ado_status",
        })
        if raw_state:
            states.add(raw_state)
    if not states:
        return "", checks
    if states & {"failed", "error"}:
        return "failure", checks
    if states & {"pending", "notset"}:
        return "pending", checks
    if states <= {"succeeded", "notapplicable"}:
        return "success", checks
    return "pending", checks


def normalize_branch_ref(branch: str) -> str:
    cleaned = branch.strip()
    if cleaned.startswith("refs/heads/"):
        return cleaned
    return f"refs/heads/{cleaned}"


def policy_evaluations_url(org_base: str, project: str, project_id: str, number: int) -> str:
    from urllib.parse import quote, urlencode

    artifact = f"vstfs:///CodeReview/CodeReviewId/{project_id}/{number}"
    query = urlencode({
        "artifactId": artifact,
        "includeNotApplicable": "true",
        "api-version": "7.1-preview.1",
    })
    return f"{org_base}/{quote(project, safe='')}/_apis/policy/evaluations?{query}"


def extract_unmet_blocking_policies(items: list[Any]) -> list[dict[str, str]]:
    unmet: list[dict[str, str]] = []
    for ev in items:
        if not isinstance(ev, dict):
            continue
        cfg = ev.get("configuration")
        if not isinstance(cfg, dict) or not cfg.get("isBlocking", False):
            continue
        if not cfg.get("isEnabled", True) or cfg.get("isDeleted", False):
            continue
        ev_status = str(ev.get("status") or "").strip().lower()
        if ev_status in {"approved", "notapplicable"}:
            continue
        ptype = cfg.get("type")
        name = (
            str(ptype.get("displayName") or "").strip() if isinstance(ptype, dict) else ""
        ) or f"policy-{cfg.get('id', 'unknown')}"
        unmet.append({"name": name, "status": ev_status or "unknown"})
    return unmet


def normalize_ado_policy_evaluations(
    items: list[Any], *, org_base: str, project: str,
) -> tuple[str, list[dict[str, Any]]]:
    """Normalize Azure DevOps branch-policy evaluations into ``(policy_state, check_rows)``."""
    from urllib.parse import quote

    rows: list[dict[str, Any]] = []
    blocking_states: set[str] = set()
    for ev in items:
        if not isinstance(ev, dict):
            continue
        cfg = ev.get("configuration")
        if not isinstance(cfg, dict):
            continue
        if not cfg.get("isEnabled", True) or cfg.get("isDeleted", False):
            continue
        ptype = cfg.get("type")
        type_name = str(ptype.get("displayName") or "").strip() if isinstance(ptype, dict) else ""
        type_id = str(ptype.get("id") or "").strip() if isinstance(ptype, dict) else ""
        raw_policy_id = cfg.get("id")
        policy_id = str(raw_policy_id).strip() if raw_policy_id is not None else ""
        raw_settings = cfg.get("settings")
        settings: dict[str, Any] = raw_settings if isinstance(raw_settings, dict) else {}
        settings_name = str(settings.get("displayName") or "").strip()
        context_name = str(settings.get("statusName") or "").strip()
        context_genre = str(settings.get("statusGenre") or "").strip()
        raw_ctx = ev.get("context")
        ctx: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else {}
        build_def_name = str(ctx.get("buildDefinitionName") or "").strip()
        if settings_name:
            name = (
                f"{type_name}: {settings_name}"
                if type_name and settings_name.casefold() != type_name.casefold()
                else settings_name
            )
        elif build_def_name:
            name = f"{type_name}: {build_def_name}" if type_name else build_def_name
        else:
            name = type_name or f"policy-{cfg.get('id', 'unknown')}"
        ev_status = str(ev.get("status") or "").strip().lower() or "unknown"
        is_blocking = bool(cfg.get("isBlocking", False))
        raw_build_id = ctx.get("buildId")
        build_id = raw_build_id if type(raw_build_id) is int and raw_build_id > 0 else None
        build_url = (
            f"{org_base}/{quote(project, safe='')}/_build/results?buildId={build_id}"
            if build_id is not None and org_base and project
            else ""
        )
        is_expired = bool(ctx.get("isExpired", False))
        rows.append({
            "name": name,
            "policy_id": policy_id,
            "settings_name": settings_name,
            "context_name": context_name,
            "context_genre": context_genre,
            "status": ev_status,
            "conclusion": ev_status,
            "url": build_url,
            "description": "expired" if is_expired else "",
            "is_blocking": is_blocking,
            "evaluation_id": str(ev.get("evaluationId") or ""),
            "policy_type": type_name or type_id,
            "policy_type_id": type_id,
            "build_id": build_id,
            "kind": "ado_policy",
        })
        if is_blocking:
            blocking_states.add(ev_status)

    if not blocking_states:
        policy_state = ""
    elif blocking_states & {"rejected", "broken"}:
        policy_state = "failure"
    elif blocking_states <= {"approved", "notapplicable"}:
        policy_state = "success"
    else:
        policy_state = "pending"
    return policy_state, rows


def combine_ado_checks_and_policy_state(status_state: str, policy_state: str) -> str:
    """Combine PR status state and blocking branch-policy state using worst-case precedence."""
    states = {s.strip().lower() for s in (status_state, policy_state) if s and s.strip()}
    if not states:
        return ""
    if states & {"failure", "failed", "error"}:
        return "failure"
    if states & {"pending", "queued", "running"}:
        return "pending"
    if states <= {"success"}:
        return "success"
    return "pending"


def fetch_policy_evaluations(
    driver: Any, repo: str, number: int, *, project_id: str,
    config: Any, token: Any,
) -> dict[str, Any]:
    """Read current Azure DevOps PR branch-policy evaluations (read-only)."""
    from .github_contract import parse_repo_slug
    from .protocol_base import ProtocolError, is_transient_status

    tok = driver._token(config, token)
    pid = project_id.strip()
    if not pid:
        pr = driver._fetch_pr_raw(repo, number, config=config, token=tok)
        repo_obj = pr.get("repository") or {}
        proj_obj = repo_obj.get("project") if isinstance(repo_obj, dict) else {}
        pid = str(proj_obj.get("id") or "").strip() if isinstance(proj_obj, dict) else ""
    if not pid:
        raise ProtocolError(
            f"Azure DevOps PR #{number} omitted repository.project.id; cannot verify blocking branch policies"
        )
    project, _ = parse_repo_slug(repo)
    org_base = driver._org_base(config)
    url = policy_evaluations_url(org_base, project, pid, number)
    status, data = driver._request("GET", url, token=tok)
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("value"), list):
        raise ProtocolError(
            f"Azure DevOps PR #{number} policy evaluations failed (HTTP {status}): {ado_error_detail(data)}",
            transient=is_transient_status(status),
            http_status=status,
        )
    items = data["value"]
    policy_state, evaluations = normalize_ado_policy_evaluations(
        items, org_base=org_base, project=project,
    )
    return {
        "supported": True,
        "blocking_unmet": extract_unmet_blocking_policies(items),
        "evaluated_count": len(items),
        "policy_state": policy_state,
        "evaluations": evaluations,
    }


__all__ = [
    "ado_error_detail",
    "combine_ado_checks_and_policy_state",
    "derive_ado_checks_state",
    "derive_ado_review_decision",
    "extract_unmet_blocking_policies",
    "fetch_policy_evaluations",
    "normalize_ado_policy_evaluations",
    "normalize_branch_ref",
    "policy_evaluations_url",
    "votes_observation",
]
