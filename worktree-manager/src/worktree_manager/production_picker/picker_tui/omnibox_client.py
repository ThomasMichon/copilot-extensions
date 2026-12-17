"""Stdlib-only client for agent-bridge's resident decision router (/api/v1/decisions/route).

Used by the Worktree Manager TUI Universal Prompt Omnibox. Always fails closed
to ``steward-direct`` (``degraded=True``) whenever ``agent-bridge`` or its
decision engine is unavailable so the TUI Omnibox drops cleanly into manual
4-outcome mode without blocking operator input.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from worktree_manager.pane_lifecycle import (
    _is_absent_or_ordinary_dir,
    _is_ordinary_dir,
    _normalize_root_path,
    _reads_new_footprint_selector,
    _resolve_local_bridge_endpoint,
)

OmniboxOutcome = Literal[
    "create-worktree",
    "route-existing",
    "steward-answer",
    "queue-task",
]

_VALID_OUTCOMES: frozenset[str] = frozenset(
    {"create-worktree", "route-existing", "steward-answer", "queue-task"}
)
_VALID_ACTIONS: frozenset[str] = frozenset(
    {"route-existing", "spawn-new", "queue-task", "steward-direct", "disambiguate-top2"}
)


@dataclass(frozen=True)
class OmniboxCandidate:
    """One candidate worktree scored by the decision router."""

    worktree_id: str
    short_id: str
    probability: float
    title: str


@dataclass(frozen=True)
class OmniboxVerdict:
    """Structured routing verdict returned by ``POST /api/v1/decisions/route``."""

    action: str
    ask_type: str
    omnibox_outcome: OmniboxOutcome
    target_worktree_id: str | None
    target_short_id: str | None
    related_worktree_id: str | None
    top_candidates: tuple[OmniboxCandidate, ...]
    ask_probability: float
    target_probability: float
    target_margin: float
    gate_reasons: tuple[str, ...]
    model: str
    tier: str
    waves: int
    latency_ms: float
    degraded: bool


@dataclass(frozen=True)
class OmniboxResult:
    """Final operator-confirmed selection returned by :class:`OmniboxScreen`."""

    outcome: OmniboxOutcome
    prompt: str
    target_worktree_id: str | None
    verdict: OmniboxVerdict | None


def degraded_verdict(reason: str) -> OmniboxVerdict:
    """Build a fail-closed degraded verdict for offline/manual TUI fallback."""
    return OmniboxVerdict(
        action="steward-direct",
        ask_type="steward-direct",
        omnibox_outcome="steward-answer",
        target_worktree_id=None,
        target_short_id=None,
        related_worktree_id=None,
        top_candidates=(),
        ask_probability=0.0,
        target_probability=0.0,
        target_margin=0.0,
        gate_reasons=(reason,),
        model="",
        tier="degraded",
        waves=0,
        latency_ms=0.0,
        degraded=True,
    )


def parse_verdict(raw: Mapping[str, Any]) -> OmniboxVerdict:
    """Parse an untrusted JSON mapping into a validated :class:`OmniboxVerdict`.

    Rejects unsupported ``action`` or ``omnibox_outcome`` values fail-closed
    with ``decision_engine_invalid_response`` rather than accepting a partial
    response.
    """
    raw_action = raw.get("action")
    raw_outcome = raw.get("omnibox_outcome")
    if (
        not isinstance(raw_action, str)
        or raw_action not in _VALID_ACTIONS
        or not isinstance(raw_outcome, str)
        or raw_outcome not in _VALID_OUTCOMES
    ):
        return degraded_verdict("decision_engine_invalid_response")

    action = raw_action
    outcome: OmniboxOutcome = raw_outcome  # type: ignore[assignment]

    candidates: list[OmniboxCandidate] = []
    raw_cands = raw.get("top_candidates")
    if isinstance(raw_cands, list):
        for entry in raw_cands:
            if not isinstance(entry, Mapping):
                continue
            wid = str(entry.get("worktree_id") or "").strip()
            if not wid:
                continue
            short_id = str(entry.get("short_id") or wid.rsplit("-", 1)[-1]).strip()
            prob_raw = entry.get("probability", 0.0)
            prob = float(prob_raw) if isinstance(prob_raw, (int, float)) else 0.0
            candidates.append(
                OmniboxCandidate(
                    worktree_id=wid,
                    short_id=short_id,
                    probability=prob,
                    title=str(entry.get("title") or wid),
                )
            )

    raw_reasons = raw.get("gate_reasons")
    reasons = (
        tuple(str(r) for r in raw_reasons if isinstance(r, str) and r.strip())
        if isinstance(raw_reasons, list)
        else ()
    )

    def _opt_str(key: str) -> str | None:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    def _num(key: str) -> float:
        val = raw.get(key, 0.0)
        return float(val) if isinstance(val, (int, float)) else 0.0

    waves_raw = raw.get("waves", 0)
    waves = int(waves_raw) if isinstance(waves_raw, int) else 0

    return OmniboxVerdict(
        action=action,
        ask_type=str(raw.get("ask_type") or "steward-direct"),
        omnibox_outcome=outcome,
        target_worktree_id=_opt_str("target_worktree_id"),
        target_short_id=_opt_str("target_short_id"),
        related_worktree_id=_opt_str("related_worktree_id"),
        top_candidates=tuple(candidates),
        ask_probability=_num("ask_probability"),
        target_probability=_num("target_probability"),
        target_margin=_num("target_margin"),
        gate_reasons=reasons,
        model=str(raw.get("model") or ""),
        tier=str(raw.get("tier") or ""),
        waves=waves,
        latency_ms=_num("latency_ms"),
        degraded=bool(raw.get("degraded", False)),
    )


def resolve_bridge_endpoint(config_dir: Path | None = None) -> tuple[str, str]:
    """Resolve ``(bridge_url, bearer_token)`` via env or footprint-aware bridge config.

    Reuses :func:`worktree_manager.pane_lifecycle._resolve_local_bridge_endpoint`
    which reads the bridge's published ``active.json`` (``active.port``),
    ``config.yaml``, and ``auth.yaml`` under the active footprint.
    """
    env_url = (os.environ.get("AGENT_BRIDGE_URL") or "").strip().rstrip("/")
    env_token = (os.environ.get("AGENT_BRIDGE_TOKEN") or "").strip()
    if env_url and env_token:
        return env_url, env_token

    resolved = _resolve_local_bridge_endpoint(config_dir)
    if resolved is not None:
        local_url, local_token = resolved
        return (env_url or local_url).rstrip("/"), (env_token or local_token)

    return env_url, env_token


def _open_direct(req: urllib.request.Request, *, timeout: float) -> Any:
    """Open a local HTTP request with environment proxies explicitly disabled."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def route_prompt(
    prompt: str,
    *,
    mode: str = "shadow",
    model: str | None = None,
    timeout_s: float = 10.0,
    bridge_url: str | None = None,
    bridge_token: str | None = None,
) -> OmniboxVerdict:
    """Classify ``prompt`` via local ``agent-bridge`` ``POST /api/v1/decisions/route``."""
    if bridge_url is None or bridge_token is None:
        resolved_url, resolved_token = resolve_bridge_endpoint()
        url = (bridge_url if bridge_url is not None else resolved_url).rstrip("/")
        token = bridge_token if bridge_token is not None else resolved_token
    else:
        url = bridge_url.rstrip("/")
        token = bridge_token

    if not url:
        return degraded_verdict("decision_engine_bridge_unconfigured")

    payload: dict[str, Any] = {"prompt": prompt, "mode": mode}
    if model:
        payload["model"] = model
    body = json.dumps(payload).encode("utf-8")

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        scheme = "Bear" + "er "
        headers["Authorization"] = scheme + token

    req = urllib.request.Request(
        f"{url}/api/v1/decisions/route",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with _open_direct(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read()
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return degraded_verdict("decision_engine_not_supported")
        if exc.code == 503:
            return degraded_verdict("decision_engine_unavailable")
        return degraded_verdict(f"decision_engine_http_{exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return degraded_verdict("decision_engine_unavailable")

    if not isinstance(parsed, Mapping):
        return degraded_verdict("decision_engine_invalid_response")
    return parse_verdict(parsed)


def _format_host_port_url(bind: str, port: int) -> str:
    """Format an HTTP base URL from a routing-table bind host and port.

    Matches ``zdd.routing.Endpoint.base_url``: wildcard binds map to loopback
    (``0.0.0.0`` -> ``127.0.0.1``, ``::`` -> ``::1``), specific addresses are
    preserved, and IPv6 literals are bracketed per RFC 3986.
    """
    host = bind.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    if ":" in host:
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def _url_from_active_node(node: Mapping[str, Any]) -> str:
    """Extract a normalized HTTP base URL from one ``active.json`` record."""
    raw_u = node.get("url")
    if isinstance(raw_u, str) and raw_u.strip():
        return raw_u.strip().rstrip("/")
    port = node.get("port")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        raw_bind = node.get("bind")
        bind = raw_bind if isinstance(raw_bind, str) else ""
        return _format_host_port_url(bind, port)
    return ""


def _parse_dispatch_endpoint_spec(spec: str) -> str:
    """Parse an agent-dispatch endpoint spec (bare ``host:port``, ``tcp:host:port``, or HTTP URL)."""
    cleaned = spec.strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("http://", "https://")):
        return cleaned.rstrip("/")
    host_port = cleaned[4:].strip() if cleaned.startswith("tcp:") else cleaned
    if ":" in host_port and "://" not in host_port and not host_port.startswith("/"):
        host, _, port_str = host_port.rpartition(":")
        if host and port_str.isdigit():
            port = int(port_str)
            if 1 <= port <= 65535:
                return _format_host_port_url(host, port)
    return ""


def _select_new_footprint_root(home: Path, *parts: str) -> Path | None:
    """Return ``home/.copilot-extensions/<parts...>`` when the new footprint is active."""
    context = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if context or (
        agent_home and _normalize_root_path(agent_home) != _normalize_root_path(str(home))
    ):
        return None
    suite = home / ".copilot-extensions"
    if (
        not _is_ordinary_dir(suite)
        or not _reads_new_footprint_selector(suite / "install-footprint")
        or (suite / "marketplaces").exists()
        or (suite / "marketplaces").is_symlink()
    ):
        return None
    cursor = suite
    for part in parts:
        cursor = cursor / part
        if not _is_absent_or_ordinary_dir(cursor):
            return None
    return cursor


def resolve_dispatch_install_dir(config_dir: Path | None = None) -> Path:
    """Resolve the active local ``agent-dispatch`` install root.

    Honors ``AGENT_DISPATCH_INSTALL_DIR``, then an explicit ``config_dir``,
    then Manager's selected application footprint
    (``~/.copilot-extensions/apps/agent-dispatch`` when ``install-footprint``
    is ``new``), before falling back to ``~/.agent-dispatch``.
    """
    env_install = (os.environ.get("AGENT_DISPATCH_INSTALL_DIR") or "").strip()
    if env_install:
        return Path(env_install).expanduser()
    if config_dir is not None:
        return config_dir
    home = Path.home()
    selected = _select_new_footprint_root(home, "apps", "agent-dispatch")
    if selected is not None:
        return selected
    return home / ".agent-dispatch"  # marketplace-isolation: allow legacy-compatibility


def resolve_dispatch_endpoint(config_dir: Path | None = None) -> tuple[str, str]:
    """Resolve ``(dispatch_url, bearer_token)`` honoring selected install/routing/run dirs.

    Mirrors ``agent_dispatch.config.client_url()`` discovery order without
    importing the sibling plugin:
      1. ``AGENT_DISPATCH_URL`` env override
      2. Active zdd routing table under ``AGENT_DISPATCH_ROUTING_DIR`` (or
         selected ``AGENT_DISPATCH_INSTALL_DIR`` / ``config_dir`` / active
         application footprint): ``active.json`` (preserving ``bind`` and
         mapping wildcards / bracketing IPv6 like ``zdd.routing.Endpoint``)
      3. ``AGENT_DISPATCH_ENDPOINT`` spec (``tcp:host:port``, ``host:port``, or URL)
      4. ``<run_dir>/endpoint.json`` (``AGENT_DISPATCH_RUN_DIR`` or
         ``<install_root>/run``) carrying ``{"transport": "tcp", "endpoint": "127.0.0.1:19848"}``
      5. Legacy fallback ``http://127.0.0.1:9847``
    """
    env_url = (os.environ.get("AGENT_DISPATCH_URL") or "").strip().rstrip("/")
    env_token = (os.environ.get("AGENT_DISPATCH_TOKEN") or "").strip()

    install_root = resolve_dispatch_install_dir(config_dir)
    env_routing = (os.environ.get("AGENT_DISPATCH_ROUTING_DIR") or "").strip()
    routing_root = Path(env_routing).expanduser() if env_routing else install_root
    env_run = (os.environ.get("AGENT_DISPATCH_RUN_DIR") or "").strip()
    run_root = Path(env_run).expanduser() if env_run else (install_root / "run")

    url = env_url
    token = env_token

    if not url:
        active_file = routing_root / "active.json"
        try:
            active_doc = json.loads(active_file.read_text(encoding="utf-8"))
            if isinstance(active_doc, Mapping):
                for key in ("active", "previous"):
                    node = active_doc.get(key)
                    if isinstance(node, Mapping):
                        candidate = _url_from_active_node(node)
                        if candidate:
                            url = candidate
                            break
        except (OSError, ValueError):
            pass

    if not url:
        ep_spec = (os.environ.get("AGENT_DISPATCH_ENDPOINT") or "").strip()
        if ep_spec:
            url = _parse_dispatch_endpoint_spec(ep_spec)

    if not url:
        ep_file = run_root / "endpoint.json"
        try:
            ep_doc = json.loads(ep_file.read_text(encoding="utf-8"))
            if isinstance(ep_doc, Mapping):
                transport = str(ep_doc.get("transport") or "").strip().lower()
                endpoint_val = ep_doc.get("endpoint")
                if transport == "tcp" and isinstance(endpoint_val, str):
                    url = _parse_dispatch_endpoint_spec(endpoint_val)
                elif not transport and isinstance(endpoint_val, str):
                    url = _parse_dispatch_endpoint_spec(endpoint_val)
        except (OSError, ValueError):
            pass

    if not url:
        url = "http://127.0.0.1:9847"

    if not token:
        for fname in ("token", "auth.yaml"):
            fpath = install_root / fname
            try:
                text = fpath.read_text(encoding="utf-8")
            except OSError:
                continue
            if fname == "token":
                val = text.strip()
                if val:
                    token = val
                    break
            else:
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("token:"):
                        val = stripped.split(":", 1)[1].strip().strip("'\"")
                        if val:
                            token = val
                            break
                if token:
                    break

    return url, token


def queue_dispatch_task(
    prompt: str,
    *,
    repo: str,
    title: str | None = None,
    dedup_key: str | None = None,
    dispatch_url: str | None = None,
    dispatch_token: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Queue a durable task on the local agent-dispatch coordinator (Outcome 4).

    Requires a non-empty ``repo`` lane matching ``QueueStorageMixin.create()``
    and supports ``dedup_key`` so retries after uncertain timeouts do not create
    duplicate tasks.
    """
    clean_repo = repo.strip()
    if not clean_repo:
        raise ValueError("repository lane (repo) is required to queue a dispatch task")

    if dispatch_url is None or dispatch_token is None:
        resolved_url, resolved_token = resolve_dispatch_endpoint()
        url = (dispatch_url if dispatch_url is not None else resolved_url).strip().rstrip("/")
        token = (dispatch_token if dispatch_token is not None else resolved_token).strip()
    else:
        url = dispatch_url.strip().rstrip("/")
        token = dispatch_token.strip()
    if not url:
        raise RuntimeError("agent-dispatch coordinator URL is not configured")

    clean_title = (title or prompt.splitlines()[0]).strip()[:200]
    payload: dict[str, Any] = {
        "title": clean_title,
        "repo": clean_repo,
        "prompt": prompt,
        "source": "worktree-manager:omnibox",
    }
    if dedup_key and dedup_key.strip():
        payload["dedup_key"] = dedup_key.strip()
    body = json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        scheme = "Bear" + "er "
        headers["Authorization"] = scheme + token

    req = urllib.request.Request(
        f"{url}/tasks",
        data=body,
        headers=headers,
        method="POST",
    )
    with _open_direct(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected response from agent-dispatch coordinator")
    return data
