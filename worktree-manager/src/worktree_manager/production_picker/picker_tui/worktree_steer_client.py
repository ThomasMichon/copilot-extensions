"""Stdlib-only client for agent-dispatch's worktree-level steering API (/worktree-steers*).

Used by the Worktree Manager TUI Worktree-Level Steering UX. Always fails
closed when ``agent-dispatch`` is offline, unreachable, or predates the
``worktree_steering`` capability (``/health`` -> ``worktree_steering >= 1``).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .omnibox_client import _open_direct, resolve_dispatch_endpoint

WorktreeSteerPosture = Literal["suspended_idle", "background_working"]

_VALID_POSTURES: frozenset[str] = frozenset({"suspended_idle", "background_working"})
_VALID_STATUSES: frozenset[str] = frozenset(
    {"awaiting_steer", "answered", "consumed", "withdrawn", "superseded"}
)


class WorktreeSteerError(RuntimeError):
    """Structured error from the coordinator's ``/worktree-steers*`` endpoints."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail or message

    @property
    def is_conflict(self) -> bool:
        """True when the coordinator rejected a stale CAS revision (HTTP 409)."""
        return self.status_code == 409


@dataclass(frozen=True)
class WorktreeSteerRecord:
    """One worktree-level steering card returned by ``/worktree-steers*``."""

    id: str
    worktree_id: str
    machine: str
    repo: str
    task_id: str | None
    sender: str
    posture: WorktreeSteerPosture
    status: str
    card: dict[str, Any]
    steering_revision: str
    card_draft: dict[str, Any] | None
    card_draft_revision: int
    created_at: float
    updated_at: float
    wake_status: str | None = None
    answered_at: float | None = None
    withdraw_reason: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        """Project-qualified unique identity ``(repo, machine, worktree_id)``."""
        return (self.repo, self.machine, self.worktree_id)

    @property
    def draft_key(self) -> tuple[str, str, str, str]:
        return (*self.key, self.id)

    @property
    def posture_badge(self) -> str:
        """Compact badge token for Picker rows."""
        return "IDLE" if self.posture == "suspended_idle" else "BG"

    @property
    def posture_label(self) -> str:
        """Full posture pill label for the Worktree Steer Card header."""
        return "SUSPENDED IDLE" if self.posture == "suspended_idle" else "BACKGROUND WORKING"

    @property
    def title(self) -> str:
        raw = self.card.get("title")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return f"Steer {self.worktree_id}"


def parse_worktree_steer(raw: Mapping[str, Any]) -> WorktreeSteerRecord | None:
    """Parse an untrusted JSON mapping into a validated :class:`WorktreeSteerRecord`."""
    def required_text(key: str) -> str:
        value = raw.get(key)
        return value if isinstance(value, str) and value.strip() == value else ""

    record_id = required_text("id")
    wid = required_text("worktree_id")
    machine = required_text("machine")
    repo = required_text("repo")
    rev = required_text("steering_revision")
    posture_raw = raw.get("posture")
    status_raw = str(raw.get("status") or "").strip()
    card_raw = raw.get("card")
    if (
        not all((record_id, wid, machine, repo, rev))
        or not isinstance(posture_raw, str)
        or posture_raw not in _VALID_POSTURES
        or status_raw not in _VALID_STATUSES
        or not isinstance(card_raw, Mapping)
    ):
        return None

    posture: WorktreeSteerPosture = posture_raw  # type: ignore[assignment]
    draft_raw = raw.get("card_draft")
    draft = dict(draft_raw) if isinstance(draft_raw, Mapping) else None
    draft_rev = raw.get("card_draft_revision")
    if type(draft_rev) is not int or draft_rev < 0:
        return None

    def _opt_str(key: str) -> str | None:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    def _num(key: str) -> float:
        val = raw.get(key, 0.0)
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0.0

    def _opt_num(key: str) -> float | None:
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return None

    return WorktreeSteerRecord(
        id=record_id,
        worktree_id=wid,
        machine=machine,
        repo=repo,
        task_id=_opt_str("task_id"),
        sender=str(raw.get("sender") or "").strip(),
        posture=posture,
        status=status_raw,
        card=dict(card_raw),
        steering_revision=rev,
        card_draft=draft,
        card_draft_revision=draft_rev,
        created_at=_num("created_at"),
        updated_at=_num("updated_at"),
        wake_status=_opt_str("wake_status"),
        answered_at=_opt_num("answered_at"),
        withdraw_reason=_opt_str("withdraw_reason"),
    )


def _resolve_endpoint(
    dispatch_url: str | None,
    dispatch_token: str | None,
    config_dir: Path | None = None,
) -> tuple[str, str]:
    if dispatch_url is None or dispatch_token is None:
        resolved_url, resolved_token = resolve_dispatch_endpoint(config_dir=config_dir)
        url = (dispatch_url if dispatch_url is not None else resolved_url).strip().rstrip("/")
        token = (dispatch_token if dispatch_token is not None else resolved_token).strip()
        return url, token
    return dispatch_url.strip().rstrip("/"), dispatch_token.strip()


def _extract_http_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read()
        if raw:
            decoded = json.loads(raw.decode("utf-8"))
            if isinstance(decoded, Mapping):
                detail = decoded.get("detail")
                if isinstance(detail, str) and detail.strip():
                    return detail.strip()
            return raw.decode("utf-8", errors="replace").strip()
    except (OSError, ValueError):
        return str(exc.reason or f"HTTP {exc.code}")
    return str(exc.reason or f"HTTP {exc.code}")


def _request_json(
    method: str,
    path: str,
    *,
    query: Mapping[str, Any] | None = None,
    body: Mapping[str, Any] | None = None,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 5.0,
) -> Any:
    url, token = _resolve_endpoint(dispatch_url, dispatch_token, config_dir=config_dir)
    if not url:
        raise WorktreeSteerError("agent-dispatch coordinator URL is not configured")

    full_url = f"{url}{path}"
    if query:
        clean_params = {k: str(v) for k, v in query.items() if v is not None and str(v) != ""}
        if clean_params:
            full_url = f"{full_url}?{urllib.parse.urlencode(clean_params)}"

    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    if token:
        scheme = "Bear" + "er "
        req.add_unredirected_header("Authorization", scheme + token)

    try:
        with _open_direct(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read()
        return json.loads(raw_bytes.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _extract_http_detail(exc)
        raise WorktreeSteerError(
            f"HTTP {exc.code}: {detail}",
            status_code=exc.code,
            detail=detail,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise WorktreeSteerError(
            f"agent-dispatch unreachable: {exc}",
            detail=str(exc) or type(exc).__name__,
        ) from exc


def check_worktree_steering_supported(
    *,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 3.0,
) -> bool:
    """Return True iff the local coordinator advertises ``worktree_steering >= 1``."""
    try:
        doc = _request_json(
            "GET",
            "/health",
            dispatch_url=dispatch_url,
            dispatch_token=dispatch_token,
            config_dir=config_dir,
            timeout_s=timeout_s,
        )
    except WorktreeSteerError:
        return False
    if not isinstance(doc, Mapping):
        return False
    raw_ver = doc.get("worktree_steering")
    if isinstance(raw_ver, bool):
        return False
    try:
        return int(raw_ver or 0) >= 1
    except (TypeError, ValueError):
        return False


def list_worktree_steers(
    *,
    status: str | None = "awaiting_steer",
    repo: str | None = None,
    machine: str | None = None,
    worktree_id: str | None = None,
    limit: int = 200,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 5.0,
) -> list[WorktreeSteerRecord]:
    """List worktree-level steering cards matching the given filters."""
    payload = _request_json(
        "GET",
        "/worktree-steers",
        query={
            "status": "all" if status is None else status,
            "repo": repo,
            "machine": machine,
            "worktree_id": worktree_id,
            "limit": limit,
        },
        dispatch_url=dispatch_url,
        dispatch_token=dispatch_token,
        config_dir=config_dir,
        timeout_s=timeout_s,
    )
    if not isinstance(payload, list):
        raise WorktreeSteerError("unexpected response from /worktree-steers")
    out: list[WorktreeSteerRecord] = []
    for item in payload:
        if isinstance(item, Mapping):
            parsed = parse_worktree_steer(item)
            if parsed is not None:
                out.append(parsed)
    return out


def get_worktree_steer(
    worktree_id: str,
    *,
    repo: str,
    machine: str,
    steer_id: str | None = None,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 5.0,
) -> WorktreeSteerRecord | None:
    """Fetch one worktree's active/latest steering card, or ``None`` on 404."""
    quoted = urllib.parse.quote(worktree_id, safe="")
    try:
        payload = _request_json(
            "GET",
            f"/worktree-steers/{quoted}",
            query={"repo": repo, "machine": machine, "steer_id": steer_id},
            dispatch_url=dispatch_url,
            dispatch_token=dispatch_token,
            config_dir=config_dir,
            timeout_s=timeout_s,
        )
    except WorktreeSteerError as exc:
        if exc.status_code == 404:
            return None
        raise
    if not isinstance(payload, Mapping):
        raise WorktreeSteerError("unexpected response from /worktree-steers/{worktree_id}")
    return parse_worktree_steer(payload)


def _require_record(payload: Any, endpoint: str) -> WorktreeSteerRecord:
    if isinstance(payload, Mapping):
        rec = parse_worktree_steer(payload)
        if rec is not None:
            return rec
    raise WorktreeSteerError(f"invalid worktree-steer record from {endpoint}")


def save_worktree_steer_draft(
    worktree_id: str,
    *,
    repo: str,
    machine: str,
    fields: Mapping[str, Any],
    expected_revision: str,
    expected_draft_revision: int,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 5.0,
) -> WorktreeSteerRecord:
    """Persist a CAS-fenced draft on ``PUT /worktree-steers/{worktree_id}/draft``."""
    quoted = urllib.parse.quote(worktree_id, safe="")
    payload = _request_json(
        "PUT",
        f"/worktree-steers/{quoted}/draft",
        body={
            "repo": repo,
            "machine": machine,
            "fields": dict(fields),
            "expected_revision": expected_revision,
            "expected_draft_revision": expected_draft_revision,
        },
        dispatch_url=dispatch_url,
        dispatch_token=dispatch_token,
        config_dir=config_dir,
        timeout_s=timeout_s,
    )
    return _require_record(payload, "PUT /worktree-steers/draft")


def clear_worktree_steer_draft(
    worktree_id: str,
    *,
    repo: str,
    machine: str,
    expected_revision: str,
    expected_draft_revision: int,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 5.0,
) -> WorktreeSteerRecord:
    """Clear a CAS-fenced draft on ``POST /worktree-steers/{worktree_id}/draft/clear``."""
    quoted = urllib.parse.quote(worktree_id, safe="")
    payload = _request_json(
        "POST",
        f"/worktree-steers/{quoted}/draft/clear",
        body={
            "repo": repo,
            "machine": machine,
            "expected_revision": expected_revision,
            "expected_draft_revision": expected_draft_revision,
        },
        dispatch_url=dispatch_url,
        dispatch_token=dispatch_token,
        config_dir=config_dir,
        timeout_s=timeout_s,
    )
    return _require_record(payload, "POST /worktree-steers/draft/clear")


def submit_worktree_steer(
    worktree_id: str,
    *,
    repo: str,
    machine: str,
    fields: Mapping[str, Any],
    expected_revision: str,
    sender: str = "worktree-manager",
    request_id: str | None = None,
    wake: bool = True,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 10.0,
) -> WorktreeSteerRecord:
    """Submit a CAS-fenced answer on ``POST /worktree-steers/{worktree_id}/submit``."""
    quoted = urllib.parse.quote(worktree_id, safe="")
    body: dict[str, Any] = {
        "repo": repo,
        "machine": machine,
        "fields": dict(fields),
        "expected_revision": expected_revision,
        "sender": sender,
        "wake": wake,
    }
    if request_id:
        body["request_id"] = request_id
    payload = _request_json(
        "POST",
        f"/worktree-steers/{quoted}/submit",
        body=body,
        dispatch_url=dispatch_url,
        dispatch_token=dispatch_token,
        config_dir=config_dir,
        timeout_s=timeout_s,
    )
    return _require_record(payload, "POST /worktree-steers/submit")


def withdraw_worktree_steer(
    worktree_id: str,
    *,
    repo: str,
    machine: str,
    expected_revision: str,
    reason: str = "",
    request_id: str | None = None,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    config_dir: Path | None = None,
    timeout_s: float = 10.0,
) -> WorktreeSteerRecord:
    """Withdraw an active steering card on ``POST /worktree-steers/{worktree_id}/withdraw``."""
    quoted = urllib.parse.quote(worktree_id, safe="")
    body: dict[str, Any] = {
        "repo": repo,
        "machine": machine,
        "expected_revision": expected_revision,
        "reason": reason,
    }
    if request_id:
        body["request_id"] = request_id
    payload = _request_json(
        "POST",
        f"/worktree-steers/{quoted}/withdraw",
        body=body,
        dispatch_url=dispatch_url,
        dispatch_token=dispatch_token,
        config_dir=config_dir,
        timeout_s=timeout_s,
    )
    return _require_record(payload, "POST /worktree-steers/withdraw")
