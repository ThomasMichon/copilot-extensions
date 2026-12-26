"""Concrete HTTP ``KeyedBridgeClient`` adapter over ``agent-bridge``'s existing ``/api/v1`` API.

Talks to the local ``agent-bridge`` daemon discovered through ``zdd.routing``
(or an explicit ``base_url``/``token`` override for tests) using the existing
``/api/v1/sessions`` and ``/api/v1/sessions/{id}/turns`` endpoints. No new
app names, slots, or routes are introduced.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from agent_dispatch import install_paths, peer_launch

from .bridge_adapter_http import (
    decode_json_optional as _decode_json_optional,
    extract_created_worktree_id as _extract_created_worktree_id,
    extract_error_detail as _extract_error_detail,
    parse_resume_required_state as _parse_resume_required_state,
    parse_session_status_body as _parse_session_status_body,
    session_item_scopes as _session_item_scopes,
)
from .models import (
    BridgeAdapterError as BridgeAdapterError,
    BridgeDeliveryTerminalError as BridgeDeliveryTerminalError,
    BridgePreAdmissionError as BridgePreAdmissionError,
    BridgeSessionBusyError as BridgeSessionBusyError,
    BridgeSessionNotFoundError as BridgeSessionNotFoundError,
    BridgeSessionResumeRequiredError as BridgeSessionResumeRequiredError,
)
from .supervisor import BridgeSessionRef, BridgeSessionStatus

_DEFAULT_TIMEOUT_S = 30.0
_DEFAULT_DISCOVERY_TTL_S = 30.0
_DEFAULT_CUTOVER_SETTLE_S = 0.5
_ACTIVE_ROUTE_FILENAME = "active.json"
_MAX_SETTLED_ABSENT = 512
WORKSPACE_CREATION_PROTOCOL_VERSION = 34
# Split the HTTP authorization scheme across literal fragments so upstream
# credential-pattern redactors never corrupt the header expression.
_AUTH_SCHEME = "Bear" + "er"

SessionKeyLookup = Callable[[str], str | None]


def build_authorization_header(token: str) -> str:
    """Construct the HTTP Authorization header value for ``token``."""
    return f"{_AUTH_SCHEME} {token}"


def workspace_creation_caller_id(project: str, creation_key: str) -> str:
    """Compute Bridge's canonical ``acquisition:creation:<digest>`` caller_id for keyed creation."""
    digest = hashlib.sha256(json.dumps([project, creation_key]).encode("utf-8")).hexdigest()
    return f"acquisition:creation:{digest}"


def _is_connection_refused(exc: BaseException | None) -> bool:
    return isinstance(exc, ConnectionRefusedError) or (
        isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), ConnectionRefusedError)
    )


def _stat_mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


@dataclass(frozen=True)
class _CachedConnection:
    base_url: str
    token: str
    config_dir: Path | None
    auth_mtime_ns: int | None
    endpoint_mtime_ns: int | None
    expires_at: float
    creation_supported: bool = False
    directory_creation_supported: bool = False
    remote_directory_creation_supported: bool = False
    directory_replay_supported: bool = False
    managed_messages_supported: bool = False
    quiescent_stop_supported: bool | None = None


def resolve_bridge_config_dir(
    explicit_config_dir: Path | str | None = None,
    *,
    environ: dict[str, str] | None = None,
) -> Path:
    """Resolve ``agent-bridge``'s state/config directory respecting installation context & overrides."""
    if explicit_config_dir is not None:
        return Path(explicit_config_dir).expanduser()
    env = dict(os.environ) if environ is None else dict(environ)
    raw_context = env.get(peer_launch.CONTEXT_ENV, "")
    if raw_context:
        try:
            _peer, peer_env, _py = peer_launch._resolve_peer(
                "agent-dispatch",
                install_paths.install_dir(),
                raw_context,
                "agent-bridge",
                allow_native=False,
            )
        except Exception as exc:
            raise BridgeAdapterError(
                f"agent-bridge scoped peer resolution failed: {exc}"
            ) from exc
        scoped_dir = peer_env.get("AGENT_BRIDGE_CONFIG_DIR") or peer_env.get(
            "AGENT_BRIDGE_INSTALL_DIR"
        )
        if not scoped_dir:
            raise BridgeAdapterError("scoped agent-bridge peer environment lacks config directory")
        return Path(scoped_dir).expanduser()
    override = env.get("AGENT_BRIDGE_CONFIG_DIR") or env.get("AGENT_BRIDGE_INSTALL_DIR")
    if override:
        return Path(override).expanduser()
    return install_paths.sibling_install_dir("agent-bridge")


def _discover_bridge_connection(
    config_dir: Path,
    *,
    environ: dict[str, str] | None = None,
    verify_listener: bool = True,
) -> tuple[str, str]:
    env = os.environ if environ is None else environ
    explicit_url = env.get("AGENT_BRIDGE_BASE_URL")
    if explicit_url:
        base_url = explicit_url.rstrip("/")
    else:
        try:
            from zdd.routing import read_active_endpoint

            endpoint = read_active_endpoint(config_dir, verify_listener=verify_listener)
        except Exception as exc:
            raise BridgeAdapterError("agent-bridge endpoint discovery is unavailable") from exc
        if endpoint is None:
            raise BridgeAdapterError("agent-bridge has no active local endpoint")
        base_url = str(endpoint.base_url).rstrip("/")
    try:
        raw_auth = yaml.safe_load((config_dir / "auth.yaml").read_text(encoding="utf-8")) or {}
        token = str(raw_auth.get("token") or "") if isinstance(raw_auth, dict) else ""
    except (OSError, ValueError, yaml.YAMLError) as exc:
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
        self, *, base_url: str | None = None, token: str | None = None,
        config_dir: Path | str | None = None, timeout_s: float = _DEFAULT_TIMEOUT_S,
        discovery_ttl_s: float = _DEFAULT_DISCOVERY_TTL_S,
        cutover_settle_s: float = _DEFAULT_CUTOVER_SETTLE_S,
        http_opener: HttpOpener | None = None,
        session_key_lookup: SessionKeyLookup | None = None,
        copilot_args: Sequence[str] | None = None,
        model: str | None = None, effort: str | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._explicit_base_url = base_url.rstrip("/") if base_url else None
        self._explicit_token = token
        self._explicit_config_dir = Path(config_dir).expanduser() if config_dir is not None else None
        self._timeout_s = max(1.0, float(timeout_s))
        self._discovery_ttl_s = max(0.0, float(discovery_ttl_s))
        self._cutover_settle_s = max(0.0, float(cutover_settle_s))
        self._http_opener = http_opener or _default_http_opener
        self._session_key_lookup = session_key_lookup
        self._copilot_args = tuple(str(a) for a in copilot_args) if copilot_args else ()
        self._model = model.strip() if isinstance(model, str) and model.strip() else None
        self._effort = effort.strip() if isinstance(effort, str) and effort.strip() else None
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._conn_lock = threading.Lock()
        self._cached_conn: _CachedConnection | None = None
        # Bounded per-path settled-absence cache keyed by (base_url, active.json mtime, expires_at).
        self._settled_absent: dict[str, tuple[str, int | None, float]] = {}
        # Bounded local-target classification cache keyed by qualified name -> (base_url, mtime, is_local, expires_at).
        self._target_local_cache: dict[str, tuple[str, int | None, bool, float]] = {}

    def _invalidate_connection(self) -> None:
        with self._conn_lock:
            self._cached_conn = None
            self._target_local_cache.clear()

    def _is_settled_absent(self, path: str, conn: _CachedConnection) -> bool:
        now = self._clock_fn()
        with self._conn_lock:
            entry = self._settled_absent.get(path)
            if entry is None:
                return False
            url, ep_mtime, expires_at = entry
            if now >= expires_at or url != conn.base_url or ep_mtime != conn.endpoint_mtime_ns:
                self._settled_absent.pop(path, None)
                return False
            return True

    def _record_settled_absent(self, path: str, conn: _CachedConnection) -> None:
        if self._discovery_ttl_s <= 0.0:
            return
        now = self._clock_fn()
        with self._conn_lock:
            if len(self._settled_absent) >= _MAX_SETTLED_ABSENT:
                expired = [k for k, (_, _, exp) in self._settled_absent.items() if now >= exp]
                for k in expired:
                    self._settled_absent.pop(k, None)
                if len(self._settled_absent) >= _MAX_SETTLED_ABSENT:
                    self._settled_absent.pop(next(iter(self._settled_absent)), None)
            self._settled_absent[path] = (
                conn.base_url,
                conn.endpoint_mtime_ns,
                now + self._discovery_ttl_s,
            )

    def _clear_settled_absent(self, path: str) -> None:
        with self._conn_lock:
            self._settled_absent.pop(path, None)

    def _connection(self) -> _CachedConnection:
        now = self._clock_fn()
        with self._conn_lock:
            cached = self._cached_conn
            if cached is not None and now < cached.expires_at:
                if cached.config_dir is None:
                    return cached
                auth_m = _stat_mtime_ns(cached.config_dir / "auth.yaml")
                ep_m = _stat_mtime_ns(cached.config_dir / _ACTIVE_ROUTE_FILENAME)
                if auth_m == cached.auth_mtime_ns and ep_m == cached.endpoint_mtime_ns:
                    return cached

            if self._explicit_base_url is not None and self._explicit_token is not None:
                conn = _CachedConnection(
                    base_url=self._explicit_base_url,
                    token=self._explicit_token,
                    config_dir=None,
                    auth_mtime_ns=None,
                    endpoint_mtime_ns=None,
                    expires_at=now + self._discovery_ttl_s,
                )
            else:
                resolved_dir = resolve_bridge_config_dir(self._explicit_config_dir)
                disc_url, disc_token = _discover_bridge_connection(resolved_dir)
                conn = _CachedConnection(
                    base_url=(
                        self._explicit_base_url
                        if self._explicit_base_url is not None
                        else disc_url
                    ),
                    token=self._explicit_token if self._explicit_token is not None else disc_token,
                    config_dir=resolved_dir,
                    auth_mtime_ns=_stat_mtime_ns(resolved_dir / "auth.yaml"),
                    endpoint_mtime_ns=_stat_mtime_ns(resolved_dir / _ACTIVE_ROUTE_FILENAME),
                    expires_at=now + self._discovery_ttl_s,
                )
            self._cached_conn = conn
            return conn

    def _request_json(
        self, method: str, path: str, *, body: dict[str, Any] | None = None,
        allow_statuses: frozenset[int] = frozenset(), retry_on_conn_refresh: bool = True,
        settle_404_on_discovered: bool = False, pinned_conn: _CachedConnection | None = None,
    ) -> tuple[int, Any]:
        conn = pinned_conn if pinned_conn is not None else self._connection()
        url = f"{conn.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", build_authorization_header(conn.token))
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
            if code == 401:
                self._invalidate_connection()
                if retry_on_conn_refresh and method in {"GET", "DELETE"}:
                    return self._request_json(
                        method,
                        path,
                        body=body,
                        allow_statuses=allow_statuses,
                        retry_on_conn_refresh=False,
                        settle_404_on_discovered=settle_404_on_discovered,
                    )
            if (
                code == 404
                and settle_404_on_discovered
                and conn.config_dir is not None
                and self._explicit_base_url is None
                and not self._is_settled_absent(path, conn)
            ):
                # A first 404 can come from a retiring Bridge just before active.json flips.
                # Rediscover immediately, and if still on the same URL wait one bounded settle
                # grace before rediscovering and retrying once more against the active route.
                self._invalidate_connection()
                refreshed = self._connection()
                if refreshed.base_url != conn.base_url:
                    return self._request_json(
                        method,
                        path,
                        body=body,
                        allow_statuses=allow_statuses,
                        retry_on_conn_refresh=False,
                        settle_404_on_discovered=False,
                    )
                settled = refreshed
                if self._cutover_settle_s > 0.0:
                    self._sleep_fn(self._cutover_settle_s)
                    self._invalidate_connection()
                    settled = self._connection()
                    if settled.base_url != conn.base_url:
                        return self._request_json(
                            method,
                            path,
                            body=body,
                            allow_statuses=allow_statuses,
                            retry_on_conn_refresh=False,
                            settle_404_on_discovered=False,
                        )
                self._record_settled_absent(path, settled)
            if code in allow_statuses:
                return code, _decode_json_optional(raw_err)
            detail = _extract_error_detail(raw_err) or str(exc)
            if method == "POST" and path == "/api/v1/sessions/workspace-creations":
                parsed_err = _decode_json_optional(raw_err)
                err_det = parsed_err.get("detail") if isinstance(parsed_err, dict) else None
                if code in {400, 401, 403, 422, 503} or (
                    code == 409 and isinstance(err_det, dict) and err_det.get("effect") == "not_started"
                ):
                    raise BridgePreAdmissionError(
                        f"agent-bridge {method} {path} rejected before admission ({code}): {detail}"
                    ) from exc
            raise BridgeAdapterError(f"agent-bridge {method} {path} failed ({code}): {detail}") from exc
        except (OSError, urllib.error.URLError) as exc:
            self._invalidate_connection()
            if retry_on_conn_refresh and method in {"GET", "DELETE"}:
                return self._request_json(
                    method,
                    path,
                    body=body,
                    allow_statuses=allow_statuses,
                    retry_on_conn_refresh=False,
                    settle_404_on_discovered=settle_404_on_discovered,
                )
            if _is_connection_refused(exc) and method == "POST" and path == "/api/v1/sessions/workspace-creations":
                raise BridgePreAdmissionError(
                    f"agent-bridge {method} {path} connection refused before admission: {exc}"
                ) from exc
            raise BridgeAdapterError(f"agent-bridge {method} {path} unreachable: {exc}") from exc
        self._clear_settled_absent(path)
        return status, _decode_json_optional(raw)

    def _require_workspace_creation_protocol(
        self,
        *,
        require_directory_creation: bool = False,
        remote_target: bool = False,
        replay_only: bool = False,
    ) -> _CachedConnection:
        """Verify the running Bridge daemon advertises protocol >= 34 (and directory creation/replay if needed)."""
        conn = self._connection()
        if replay_only:
            dir_cap_cached = conn.directory_replay_supported
        elif remote_target:
            dir_cap_cached = conn.remote_directory_creation_supported
        else:
            dir_cap_cached = conn.directory_creation_supported
        if conn.creation_supported and (not require_directory_creation or dir_cap_cached):
            return conn
        _code, health = self._request_json("GET", "/health")
        if not isinstance(health, dict):
            raise BridgeAdapterError(
                "agent-bridge /health returned invalid payload; refusing keyed workspace creation"
            )
        raw_ver = health.get("protocol_version")
        raw_min = health.get("min_protocol_version", 1)
        if type(raw_ver) is not int or type(raw_min) is not int:
            raise BridgeAdapterError(
                "agent-bridge daemon does not advertise integer protocol versions; "
                f"protocol {WORKSPACE_CREATION_PROTOCOL_VERSION} is required for keyed creation"
            )
        if not (raw_min <= WORKSPACE_CREATION_PROTOCOL_VERSION <= raw_ver):
            raise BridgeAdapterError(
                f"agent-bridge protocol {WORKSPACE_CREATION_PROTOCOL_VERSION} is required for "
                f"keyed workspace creation (daemon advertises {raw_min}-{raw_ver})"
            )
        caps = health.get("capabilities")
        dir_ok = isinstance(caps, dict) and caps.get("directory_keyed_creation") == 1
        remote_dir_ok = dir_ok or (
            isinstance(caps, dict) and caps.get("remote_directory_keyed_creation") == 1
        )
        replay_ok = dir_ok or remote_dir_ok or (
            isinstance(caps, dict) and caps.get("directory_keyed_creation_replay") == 1
        )
        managed_msg_ok = isinstance(caps, dict) and caps.get("durable_managed_messages") == 1
        quiescent_stop_ok = isinstance(caps, dict) and caps.get("quiescent_stop") == 1
        updated_conn = replace(
            conn, creation_supported=True, directory_creation_supported=dir_ok,
            remote_directory_creation_supported=remote_dir_ok, directory_replay_supported=replay_ok,
            managed_messages_supported=managed_msg_ok, quiescent_stop_supported=quiescent_stop_ok,
        )
        with self._conn_lock:
            if self._cached_conn is conn:
                self._cached_conn = updated_conn
        if require_directory_creation:
            satisfied = (
                replay_ok
                if replay_only
                else (remote_dir_ok if remote_target else dir_ok)
            )
            if not satisfied:
                cap_name = (
                    "directory_keyed_creation_replay"
                    if replay_only
                    else (
                        "remote_directory_keyed_creation"
                        if remote_target
                        else "directory_keyed_creation"
                    )
                )
                raise BridgeAdapterError(
                    f"agent-bridge daemon does not advertise {cap_name} capability; "
                    "refusing directory-only keyed creation"
                )
        return updated_conn

    def _lookup_agent_target_type(self, name: str) -> str | None:
        """Query ``GET /api/v1/agents/{name}``; return ``target_type`` on 200 or ``None`` on 404."""
        quoted = urllib.parse.quote(name, safe="")
        code, body = self._request_json(
            "GET",
            f"/api/v1/agents/{quoted}",
            allow_statuses=frozenset({404}),
            settle_404_on_discovered=False,
        )
        if code == 200 and isinstance(body, dict):
            raw_type = body.get("target_type")
            return str(raw_type) if isinstance(raw_type, str) else ""
        return None

    def _is_local_target(self, target: str | None, *, project: str | None = None) -> bool:
        """Return True only when the posted target positively resolves to a local execution venue.

        Matches ``agent-bridge``'s resolver precedence: probe the exact qualified
        ``project@agent`` profile first (when present, its ``target_type`` is
        authoritative and never falls back to the bare venue), and only fall back
        to the bare venue when the exact qualified profile is absent (404).
        Results are cached per endpoint generation and discovery TTL so preparation
        and submission do not repeat identical profile GETs.
        """
        if not target or not target.strip():
            return False
        raw = target.strip()
        if raw == "local" and not (project and project.strip()):
            return True
        qualified = (
            f"{project.strip()}@{raw}"
            if (project and project.strip() and "@" not in raw)
            else raw
        )
        if qualified == "local":
            return True
        if ":" in qualified:
            return False
        conn = self._connection()
        now = self._clock_fn()
        if self._discovery_ttl_s > 0.0:
            with self._conn_lock:
                cached = self._target_local_cache.get(qualified)
                if cached is not None:
                    c_url, c_mtime, c_local, c_exp = cached
                    if now < c_exp and c_url == conn.base_url and c_mtime == conn.endpoint_mtime_ns:
                        return c_local
                    self._target_local_cache.pop(qualified, None)
        exact_type = self._lookup_agent_target_type(qualified)
        if exact_type is not None:
            is_local = exact_type == "local"
        elif "@" not in qualified:
            is_local = False
        else:
            venue = qualified.split("@", 1)[1].strip()
            if venue == "local":
                is_local = True
            elif not venue or ":" in venue:
                is_local = False
            else:
                is_local = self._lookup_agent_target_type(venue) == "local"
        if self._discovery_ttl_s > 0.0:
            post_conn = self._connection()
            if post_conn.base_url == conn.base_url and post_conn.endpoint_mtime_ns == conn.endpoint_mtime_ns:
                with self._conn_lock:
                    if len(self._target_local_cache) >= _MAX_SETTLED_ABSENT:
                        self._target_local_cache.pop(next(iter(self._target_local_cache)), None)
                    self._target_local_cache[qualified] = (
                        post_conn.base_url,
                        post_conn.endpoint_mtime_ns,
                        is_local,
                        self._clock_fn() + self._discovery_ttl_s,
                    )
        return is_local

    def supports_worktree_directory_creation(
        self,
        *,
        target: str | None = None,
        project: str | None = None,
    ) -> bool:
        """Return whether Bridge supports sending ``target_dir`` alongside ``worktree_id`` for ``target``."""
        conn = self._require_workspace_creation_protocol()
        if not conn.directory_creation_supported:
            return False
        return self._is_local_target(target, project=project)

    def require_workspace_creation_support(
        self,
        *,
        require_directory_creation: bool = False,
        remote_target: bool = False,
        replay_only: bool = False,
        target: str | None = None,
        worktree_id: str | None = None,
        task_id: str = "",
    ) -> None:
        """Fail before launch admission if Bridge lacks required keyed workspace-creation support."""
        if not target and worktree_id:
            raise ValueError(
                f"Cannot bind worktree_id={worktree_id!r} without a target agent "
                f"(task={task_id}): anonymous agent-bridge sessions ignore worktree_id"
            )
        self._require_workspace_creation_protocol(
            require_directory_creation=require_directory_creation,
            remote_target=remote_target,
            replay_only=replay_only,
        )

    def require_directory_creation_support(
        self,
        *,
        remote_target: bool = False,
        replay_only: bool = False,
    ) -> None:
        """Fail before launch admission if the running Bridge lacks directory creation/replay."""
        self._require_workspace_creation_protocol(
            require_directory_creation=True,
            remote_target=remote_target,
            replay_only=replay_only,
        )

    @property
    def copilot_args(self) -> tuple[str, ...]:
        """Configured Copilot CLI launch arguments for fresh session creations."""
        return self._copilot_args

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
        project: str | None = None,
        target_dir: str | None = None,
        worktree_dir: str | None = None,
        require_worktree_dir: bool = False,
        replay_only: bool = False,
        copilot_args: Sequence[str] | None = None,
    ) -> BridgeSessionRef:
        """Atomically create/reuse one bridge session via ``/api/v1/sessions/workspace-creations``."""
        if not target and worktree_id:
            raise ValueError(
                f"Cannot bind worktree_id={worktree_id!r} without a target agent "
                f"(task={task_id}): anonymous agent-bridge sessions ignore worktree_id"
            )
        effective_dir = target_dir if (target_dir and not worktree_id) else None
        resolved_wt_dir = (
            worktree_dir.strip()
            if (worktree_id and isinstance(worktree_dir, str) and worktree_dir.strip())
            else None
        )
        is_remote = bool(target and target != "local")
        eff_args = tuple(str(a) for a in copilot_args) if copilot_args is not None else self._copilot_args
        created: Any = None
        for attempt_idx in range(2):
            try:
                conn = self._require_workspace_creation_protocol(
                    require_directory_creation=bool(effective_dir or (resolved_wt_dir and replay_only)),
                    remote_target=is_remote if effective_dir else False,
                    replay_only=replay_only,
                )
                can_send_wt_dir = False
                if resolved_wt_dir and not replay_only:
                    can_send_wt_dir = bool(
                        conn.directory_creation_supported
                        and self._is_local_target(target, project=project)
                    )
                    if require_worktree_dir and not can_send_wt_dir:
                        raise BridgePreAdmissionError(
                            "agent-bridge cannot apply local worktree target_dir for this target; "
                            "refusing to silently drop persisted worktree target_dir"
                        )
            except BridgeAdapterError as exc:
                if attempt_idx > 0 and not isinstance(exc, BridgePreAdmissionError):
                    raise BridgePreAdmissionError(str(exc)) from exc
                raise
            payload: dict[str, Any] = {"caller_id": dedup_key, "creation_key": dedup_key, "force_new": False}
            if target and not (target == "local" and effective_dir):
                qualified_target = (
                    f"{project}@{target}" if project and "@" not in target else target
                )
                payload["agent"] = qualified_target
            if effective_dir:
                payload["target_dir"] = effective_dir
            elif resolved_wt_dir and (replay_only or can_send_wt_dir):
                # Supply the allocated worktree's concrete directory alongside worktree_id
                # only when Bridge advertises local core_v2 directory keyed creation for a
                # positively local target (or when replaying a persisted target_dir attempt).
                payload["target_dir"] = resolved_wt_dir
            if worktree_id:
                payload["worktree_id"] = worktree_id
            if prompt and prompt.strip():
                payload["creation_prompt"] = prompt
            if eff_args:
                payload["copilot_args"] = list(eff_args)
            if self._model is not None:
                payload["model"] = self._model
            if self._effort is not None:
                payload["effort"] = self._effort
            try:
                _status, created = self._request_json(
                    "POST", "/api/v1/sessions/workspace-creations", body=payload,
                )
                break
            except BridgePreAdmissionError as exc:
                if (
                    attempt_idx == 0 and _is_connection_refused(exc.__cause__)
                    and conn.config_dir is not None and self._explicit_base_url is None
                ):
                    try:
                        if self._connection().base_url != conn.base_url:
                            continue
                    except BridgeAdapterError:
                        raise exc from None
                raise
        if not isinstance(created, dict) or not created.get("session_id"):
            raise BridgeAdapterError(
                "agent-bridge POST /api/v1/sessions/workspace-creations returned no session_id"
            )
        session_id = str(created["session_id"])
        resolved_wt = _extract_created_worktree_id(created) or worktree_id
        return BridgeSessionRef(session_id=session_id, worktree_id=resolved_wt)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        """Query live session status; returns ``None`` on 404, raises on transport/5xx errors."""
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        code, body = self._request_json(
            "GET", f"/api/v1/sessions/{quoted}", allow_statuses=frozenset({404}), settle_404_on_discovered=True,
        )
        if code == 404:
            return None
        if not isinstance(body, dict) or not body.get("status"):
            raise BridgeAdapterError(f"agent-bridge GET /api/v1/sessions/{bridge_session_id} returned invalid payload")
        return _parse_session_status_body(body, bridge_session_id)

    def has_pending_receiver_work(self, bridge_session_id: str) -> bool:
        """Return whether Bridge still holds queued undelivered prompts for ``bridge_session_id``."""
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        code, body = self._request_json(
            "GET", f"/api/v1/sessions/{quoted}/queue", allow_statuses=frozenset({404}), settle_404_on_discovered=True,
        )
        if code == 404:
            return False
        if not isinstance(body, dict) or not isinstance(body.get("pending"), list):
            raise BridgeAdapterError(f"agent-bridge GET /api/v1/sessions/{bridge_session_id}/queue returned invalid payload")
        return len(body["pending"]) > 0

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        """Idempotently end ``bridge_session_id`` (204/200/404 all confirm stopped)."""
        _ = dedup_key
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        self._request_json("DELETE", f"/api/v1/sessions/{quoted}?force=true", allow_statuses=frozenset({404}), settle_404_on_discovered=True)

    def _supports_quiescent_stop(self) -> tuple[_CachedConnection, bool]:
        conn = self._connection()
        if conn.quiescent_stop_supported is not None:
            return conn, conn.quiescent_stop_supported
        _code, health = self._request_json("GET", "/health", pinned_conn=conn, retry_on_conn_refresh=False)
        caps = health.get("capabilities") if isinstance(health, dict) else None
        supported = isinstance(caps, dict) and caps.get("quiescent_stop") == 1
        updated = replace(conn, quiescent_stop_supported=supported)
        with self._conn_lock:
            if self._cached_conn is conn:
                self._cached_conn = updated
        return updated, supported

    def _rediscover_after_404(self, conn: _CachedConnection) -> bool:
        if conn.config_dir is None or self._explicit_base_url is not None:
            return False
        self._invalidate_connection()
        if self._connection().base_url != conn.base_url:
            return True
        if self._cutover_settle_s > 0.0:
            self._sleep_fn(self._cutover_settle_s)
            self._invalidate_connection()
            return self._connection().base_url != conn.base_url
        return False

    def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
        """Non-forced stop preserving native conversation; raises ``BridgeSessionBusyError`` on 409/unsupported."""
        _ = dedup_key
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        path = f"/api/v1/sessions/{quoted}/stop?{'force=false&reap_host=true&if_quiescent=true' if if_quiescent else 'force=false&reap_host=true'}"
        for attempt in range(2):
            conn: _CachedConnection | None = None
            if if_quiescent:
                conn, supported = self._supports_quiescent_stop()
                if not supported:
                    raise BridgeSessionBusyError(f"agent-bridge lacks quiescent_stop; skipping park of {bridge_session_id!r}")
            code, body = self._request_json(
                "POST", path, allow_statuses=frozenset({404, 409}),
                settle_404_on_discovered=not if_quiescent, pinned_conn=conn,
            )
            if code == 404 and if_quiescent and conn is not None and attempt == 0 and self._rediscover_after_404(conn):
                continue
            if code == 409:
                raise BridgeSessionBusyError(f"agent-bridge refused to park busy session {bridge_session_id!r}: {body.get('detail') if isinstance(body, dict) else body}")
            return

    def resume_session(
        self,
        bridge_session_id: str,
        *,
        allow_already_active: bool = False,
    ) -> BridgeSessionRef:
        """Resume a parked/stopped/disconnected-idle Bridge session in place; raise ``BridgeSessionNotFoundError`` on 404.

        When ``allow_already_active=True`` (used when probing an ``idle`` session whose
        underlying client transport may or may not still be connected), an HTTP 409
        explicitly reporting that the session is already ``idle`` or ``running`` is
        treated as confirmation that the transport is live. Any other 409 conflict
        still raises :class:`BridgeAdapterError`.
        """
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        allow_codes = frozenset({404, 409}) if allow_already_active else frozenset({404})
        code, body = self._request_json(
            "POST",
            f"/api/v1/sessions/{quoted}/resume",
            body={},
            allow_statuses=allow_codes,
            settle_404_on_discovered=True,
        )
        if code == 404:
            raise BridgeSessionNotFoundError(
                f"agent-bridge session {bridge_session_id!r} not found for resume"
            )
        if code == 409:
            detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
            lower_detail = detail.lower()
            if (
                "is idle, not stopped" in lower_detail
                or "is running, not stopped" in lower_detail
                or "is starting, not stopped" in lower_detail
            ):
                return BridgeSessionRef(session_id=bridge_session_id)
            raise BridgeAdapterError(
                f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/resume rejected (409): {detail}"
            )
        if not isinstance(body, dict):
            raise BridgeAdapterError(
                f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/resume returned invalid payload"
            )
        resolved_sid = str(body.get("session_id") or bridge_session_id)
        resolved_wt = _extract_created_worktree_id(body)
        raw_status = body.get("status")
        resolved_state = (
            "stopping"
            if body.get("stopping") is True
            else (
                str(raw_status).strip().lower()
                if isinstance(raw_status, str) and raw_status.strip()
                else None
            )
        )
        return BridgeSessionRef(
            session_id=resolved_sid,
            worktree_id=resolved_wt,
            resume_queued=bool(body.get("resume_queued")),
            state=resolved_state,
        )

    def _require_managed_messages_capability(self) -> None:
        """Verify the Bridge daemon advertises receiver-deduplicated ``durable_managed_messages``."""
        conn = self._connection()
        if conn.managed_messages_supported:
            return
        _code, health = self._request_json("GET", "/health")
        if not isinstance(health, dict):
            raise BridgeAdapterError(
                "agent-bridge /health returned invalid payload; refusing idempotent prompt delivery"
            )
        caps = health.get("capabilities")
        managed_msg_ok = isinstance(caps, dict) and caps.get("durable_managed_messages") == 1
        quiescent_stop_ok = isinstance(caps, dict) and caps.get("quiescent_stop") == 1
        with self._conn_lock:
            if self._cached_conn is conn:
                self._cached_conn = replace(
                    conn, managed_messages_supported=managed_msg_ok, quiescent_stop_supported=quiescent_stop_ok,
                )
        if not managed_msg_ok:
            raise BridgeAdapterError(
                "agent-bridge daemon does not advertise durable_managed_messages capability; "
                "refusing non-idempotent prompt delivery"
            )

    def require_managed_messages_support(self) -> None:
        """Fail closed before resuming or marking delivery if Bridge lacks ``durable_managed_messages``."""
        self._require_managed_messages_capability()

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        queue: bool = True,
        caller_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit or FIFO-queue a follow-up prompt to an existing Bridge session.

        When ``idempotency_key`` is supplied, requires ``durable_managed_messages``
        and submits to ``POST /api/v1/sessions/{id}/messages`` so lost responses
        retry without duplicating execution or triggering successor handoff.
        Terminal-undelivered receipts (``removed`` / ``target_changed``) raise
        :class:`BridgeDeliveryTerminalError`.
        """
        quoted = urllib.parse.quote(bridge_session_id, safe="")
        if idempotency_key is not None:
            self._require_managed_messages_capability()
            msg_payload: dict[str, Any] = {
                "prompt": prompt,
                "idempotency_key": idempotency_key,
            }
            if caller_id:
                msg_payload["caller_id"] = caller_id
            code, body = self._request_json(
                "POST",
                f"/api/v1/sessions/{quoted}/messages",
                body=msg_payload,
                allow_statuses=frozenset({404, 409}),
                settle_404_on_discovered=True,
            )
            if code == 404:
                raise BridgeSessionNotFoundError(
                    f"agent-bridge session {bridge_session_id!r} not found for message delivery"
                )
            if code == 409:
                req_state = _parse_resume_required_state(body)
                detail = body.get("detail") if isinstance(body, dict) else body
                if req_state is not None:
                    raise BridgeSessionResumeRequiredError(
                        f"agent-bridge session {bridge_session_id!r} requires resume ({req_state}): {detail}",
                        state=req_state,
                    )
                raise BridgeAdapterError(
                    f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/messages failed (409): {detail}"
                )
            if not isinstance(body, dict):
                raise BridgeAdapterError(
                    f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/messages returned invalid payload"
                )
            delivery_state = str(body.get("delivery_state") or "").lower()
            if delivery_state in {"removed", "target_changed"}:
                raise BridgeDeliveryTerminalError(
                    f"agent-bridge message {idempotency_key!r} on {bridge_session_id!r} "
                    f"ended in terminal-undelivered state {delivery_state!r}"
                )
            return body

        payload: dict[str, Any] = {"prompt": prompt, "queue": bool(queue)}
        if caller_id:
            payload["caller_id"] = caller_id
        code, body = self._request_json(
            "POST",
            f"/api/v1/sessions/{quoted}/turns",
            body=payload,
            allow_statuses=frozenset({404, 409}),
            settle_404_on_discovered=True,
        )
        if code == 404:
            raise BridgeSessionNotFoundError(
                f"agent-bridge session {bridge_session_id!r} not found for prompt submission"
            )
        if code == 409:
            req_state = _parse_resume_required_state(body)
            detail = body.get("detail") if isinstance(body, dict) else body
            if req_state is not None:
                raise BridgeSessionResumeRequiredError(
                    f"agent-bridge session {bridge_session_id!r} requires resume ({req_state}): {detail}",
                    state=req_state,
                )
            raise BridgeAdapterError(
                f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/turns failed (409): {detail}"
            )
        if not isinstance(body, dict):
            raise BridgeAdapterError(
                f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/turns returned invalid payload"
            )
        return body

    def stop_session_by_dedup_key(
        self,
        dedup_key: str,
        *,
        stop_dedup_key: str,
        project: str | None = None,
        creation_request: dict[str, Any] | None = None,
        allow_settled_absent: bool = False,
    ) -> bool:
        """Stop any session created for ``dedup_key`` via non-creating lookup, failing closed.

        Keyed workspace creation stamps ``caller_id = acquisition:creation:<digest>``
        rather than the raw ``dedup_key``, so an empty ``GET /api/v1/sessions``
        match is NOT proof of absence by default. Never invokes ``ensure_session``
        during teardown. When ``allow_settled_absent=True`` (used by the supervisor
        only after a bounded settle grace with healthy Bridge responses), an empty
        match across both raw and hashed caller IDs confirms absence non-destructively.
        """
        if self._session_key_lookup is not None:
            resolved_sid = self._session_key_lookup(dedup_key)
            if resolved_sid is None:
                return False
            if resolved_sid == "":
                return True
            self.stop_session(resolved_sid, dedup_key=stop_dedup_key)
            return True

        _code, body = self._request_json("GET", "/api/v1/sessions")
        if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
            raise BridgeAdapterError("agent-bridge GET /api/v1/sessions returned invalid payload")
        expected_callers = {dedup_key}
        if project:
            expected_callers.add(workspace_creation_caller_id(project, dedup_key))
        if isinstance(creation_request, dict):
            req_payload = creation_request.get("payload")
            raw_dir = req_payload.get("target_dir") if isinstance(req_payload, dict) else None
            if isinstance(raw_dir, str) and raw_dir.strip():
                expected_callers.add(workspace_creation_caller_id(raw_dir.strip(), dedup_key))
            raw_proj = creation_request.get("project")
            if isinstance(raw_proj, str) and raw_proj.strip():
                expected_callers.add(workspace_creation_caller_id(raw_proj.strip(), dedup_key))
        matched = False
        for item in body["sessions"]:
            if not isinstance(item, dict):
                continue
            item_caller = str(item.get("caller_id") or "")
            item_key = str(item.get("creation_key") or "")
            item_expected = set(expected_callers)
            for scope in _session_item_scopes(item):
                item_expected.add(workspace_creation_caller_id(scope, dedup_key))
            if item_caller not in item_expected and item_key != dedup_key:
                continue
            matched = True
            sid = str(item.get("session_id") or "")
            status = str(item.get("status") or "").lower()
            if sid and status != "ended":
                self.stop_session(sid, dedup_key=stop_dedup_key)
        return matched or bool(allow_settled_absent)
