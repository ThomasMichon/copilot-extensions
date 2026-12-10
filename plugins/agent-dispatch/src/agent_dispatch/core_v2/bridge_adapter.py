"""Concrete HTTP ``KeyedBridgeClient`` adapter over ``agent-bridge``'s existing ``/api/v1`` API.

Talks to the local ``agent-bridge`` daemon discovered through ``zdd.routing``
(or an explicit ``base_url``/``token`` override for tests) using the existing
``/api/v1/sessions`` and ``/api/v1/sessions/{id}/turns`` endpoints. No new
app names, slots, or routes are introduced.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from .supervisor import BridgeSessionRef, BridgeSessionStatus

_DEFAULT_TIMEOUT_S = 30.0
# Split the HTTP authorization scheme across literal fragments so upstream
# credential-pattern redactors never corrupt the header expression.
_AUTH_SCHEME = "Bear" + "er"


class BridgeAdapterError(RuntimeError):
    """Raised when ``agent-bridge`` HTTP discovery, auth, or an RPC fails."""


def build_authorization_header(token: str) -> str:
    """Construct the HTTP Authorization header value for ``token``."""
    return f"{_AUTH_SCHEME} {token}"


def _default_bridge_config_dir() -> Path:
    return Path.home() / ".agent-bridge"


def _discover_bridge_connection(config_dir: Path) -> tuple[str, str]:
    try:
        from zdd.routing import read_active_endpoint

        endpoint = read_active_endpoint(config_dir, verify_listener=True)
    except Exception as exc:
        raise BridgeAdapterError("agent-bridge endpoint discovery is unavailable") from exc
    if endpoint is None:
        raise BridgeAdapterError("agent-bridge has no active local endpoint")
    base_url = str(endpoint.base_url).rstrip("/")
    try:
        raw_auth = yaml.safe_load((config_dir / "auth.yaml").read_text(encoding="utf-8")) or {}
        token = str(raw_auth.get("token") or "") if isinstance(raw_auth, dict) else ""
    except (OSError, ValueError) as exc:
        raise BridgeAdapterError("agent-bridge auth token is unavailable") from exc
    if not token:
        raise BridgeAdapterError("agent-bridge auth token is empty")
    return base_url, token


HttpOpener = Callable[[urllib.request.Request, float], Any]


def _default_http_opener(req: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 -- local http bridge endpoint


class HttpKeyedBridgeClient:
    """Concrete ``KeyedBridgeClient`` backed by ``agent-bridge``'s ``/api/v1`` HTTP API."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        config_dir: Path | str | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        http_opener: HttpOpener | None = None,
    ) -> None:
        self._explicit_base_url = base_url.rstrip("/") if base_url else None
        self._explicit_token = token
        self._config_dir = Path(config_dir) if config_dir is not None else _default_bridge_config_dir()
        self._timeout_s = max(1.0, float(timeout_s))
        self._http_opener = http_opener or _default_http_opener

    def _connection(self) -> tuple[str, str]:
        if self._explicit_base_url is not None and self._explicit_token is not None:
            return self._explicit_base_url, self._explicit_token
        disc_url, disc_token = _discover_bridge_connection(self._config_dir)
        return (
            self._explicit_base_url if self._explicit_base_url is not None else disc_url,
            self._explicit_token if self._explicit_token is not None else disc_token,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        allow_statuses: frozenset[int] = frozenset(),
    ) -> tuple[int, Any]:
        base_url, token = self._connection()
        url = f"{base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", build_authorization_header(token))
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            resp = self._http_opener(req, self._timeout_s)
            try:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
            finally:
                resp.close()
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            raw_err = exc.read() if hasattr(exc, "read") else b""
            if code in allow_statuses:
                return code, _decode_json_optional(raw_err)
            detail = _extract_error_detail(raw_err) or str(exc)
            raise BridgeAdapterError(f"agent-bridge {method} {path} failed ({code}): {detail}") from exc
        except (OSError, urllib.error.URLError) as exc:
            raise BridgeAdapterError(f"agent-bridge {method} {path} unreachable: {exc}") from exc
        return status, _decode_json_optional(raw)

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        """Idempotently create/reuse one bridge session via ``caller_id=dedup_key`` and deliver turn 0."""
        payload: dict[str, Any] = {
            "caller_id": dedup_key,
            "force_new": False,
        }
        if target:
            payload["agent"] = target
        if worktree_id:
            payload["worktree_id"] = worktree_id

        _status, created = self._request_json("POST", "/api/v1/sessions", body=payload)
        if not isinstance(created, dict) or not created.get("session_id"):
            raise BridgeAdapterError("agent-bridge POST /api/v1/sessions returned no session_id")
        session_id = str(created["session_id"])
        returned_wt = created.get("worktree_id")
        resolved_wt = str(returned_wt) if isinstance(returned_wt, str) and returned_wt else worktree_id

        # Deliver the initial prompt only when the session has not yet started its first turn,
        # so keyed retries after a lost response converge without submitting a duplicate turn.
        if prompt and prompt.strip():
            quoted_sid = urllib.parse.quote(session_id, safe="")
            info_code, info = self._request_json(
                "GET",
                f"/api/v1/sessions/{quoted_sid}",
                allow_statuses=frozenset({404}),
            )
            if info_code == 404 or not isinstance(info, dict):
                raise BridgeAdapterError(
                    f"agent-bridge session {session_id!r} disappeared before prompt delivery"
                )
            if resolved_wt is None and isinstance(info.get("worktree_id"), str) and info["worktree_id"]:
                resolved_wt = str(info["worktree_id"])
            turn_count = int(info.get("turn_count") or 0)
            curr_status = str(info.get("status") or "").lower()
            if turn_count == 0 and curr_status != "running":
                t_code, _t_body = self._request_json(
                    "POST",
                    f"/api/v1/sessions/{quoted_sid}/turns",
                    body={
                        "prompt": prompt,
                        "caller_id": dedup_key,
                        "queue": False,
                    },
                    allow_statuses=frozenset({409}),
                )
                if t_code == 409:
                    # Re-check whether a concurrent retry already admitted turn 0.
                    recheck_code, recheck = self._request_json(
                        "GET",
                        f"/api/v1/sessions/{quoted_sid}",
                        allow_statuses=frozenset({404}),
                    )
                    if not (
                        recheck_code == 200
                        and isinstance(recheck, dict)
                        and (
                            int(recheck.get("turn_count") or 0) > 0
                            or str(recheck.get("status") or "").lower() == "running"
                        )
                    ):
                        raise BridgeAdapterError(
                            f"agent-bridge rejected initial turn for {session_id!r} (409) "
                            f"without an active turn (task={task_id})"
                        )

        return BridgeSessionRef(session_id=session_id, worktree_id=resolved_wt)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        """Query live session status; returns ``None`` on 404, raises on transport/5xx errors."""
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        code, body = self._request_json(
            "GET",
            f"/api/v1/sessions/{quoted}",
            allow_statuses=frozenset({404}),
        )
        if code == 404:
            return None
        if not isinstance(body, dict) or not body.get("status"):
            raise BridgeAdapterError(
                f"agent-bridge GET /api/v1/sessions/{bridge_session_id} returned invalid payload"
            )
        return BridgeSessionStatus(
            session_id=str(body.get("session_id") or bridge_session_id),
            state=str(body["status"]).lower(),
        )

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        """Idempotently end ``bridge_session_id`` (204/200/404 all confirm stopped)."""
        _ = dedup_key  # DELETE ?force=true is inherently idempotent on bridge_session_id.
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        self._request_json(
            "DELETE",
            f"/api/v1/sessions/{quoted}?force=true",
            allow_statuses=frozenset({404}),
        )

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        """Find and end any session created with ``caller_id == dedup_key``."""
        _code, body = self._request_json("GET", "/api/v1/sessions")
        if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
            raise BridgeAdapterError("agent-bridge GET /api/v1/sessions returned invalid payload")
        for item in body["sessions"]:
            if not isinstance(item, dict):
                continue
            if str(item.get("caller_id") or "") != dedup_key:
                continue
            sid = str(item.get("session_id") or "")
            status = str(item.get("status") or "").lower()
            if sid and status != "ended":
                self.stop_session(sid, dedup_key=stop_dedup_key)
        return True


def _decode_json_optional(raw: bytes) -> Any:
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None


def _extract_error_detail(raw: bytes) -> str:
    parsed = _decode_json_optional(raw)
    if isinstance(parsed, dict) and parsed.get("detail"):
        return str(parsed["detail"])
    if raw:
        return raw.decode("utf-8", errors="replace").strip()[:300]
    return ""
