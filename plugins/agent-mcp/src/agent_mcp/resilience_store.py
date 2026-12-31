"""Persisted atomic snapshot store for resilient stdio MCP catalogs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .home import default_home_dir

if TYPE_CHECKING:
    from .config import BridgeConfig

log = logging.getLogger("agent-mcp.resilience")

_SNAPSHOT_SCHEMA_VERSION = 1


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_dynamic_auth(cfg: BridgeConfig) -> bool:
    """Whether any configured auth injector mints credentials dynamically."""
    return any(a.normalized_kind not in {"none", "env"} for a in cfg.auths)


def valid_tools_result(value: Any) -> bool:
    """Whether ``value`` is a well-formed ``tools/list`` result mapping."""
    if not isinstance(value, dict):
        return False
    tools = value.get("tools")
    if not isinstance(tools, list):
        return False
    return all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools)


def default_snapshot_path(cfg: BridgeConfig) -> Path:
    """Derive a secret-safe opaque cache path bound to effective launch context."""
    from . import execution_context

    effective_env = execution_context.semantic_environment(cfg)
    effective_env.update(cfg.server.env)
    env_hashes = [
        [k, _sha256_text(v)] for k, v in sorted(effective_env.items())
    ]
    auth_shapes = [
        {
            "kind": a.normalized_kind,
            "target_env": a.target_env or "",
            "source_env": a.source_env or "",
            "source_env_hash": (
                _sha256_text(os.environ.get(a.source_env, "")) if a.source_env else ""
            ),
            "resource": a.resource or "",
            "scope": a.scope or "",
            "tenant": a.tenant or "",
            "command": list(a.command),
            "request": sorted(a.request.items()),
            "parse": a.parse,
            "field_name": a.field_name or "",
            "cache_key": a.cache.key or "",
            "value_hash": _sha256_text(a.value) if a.value is not None else "",
        }
        for a in cfg.auths
    ]
    source_str = ""
    if cfg.source_path is not None:
        with contextlib.suppress(OSError):
            source_str = str(cfg.source_path.resolve())
    identity = {
        "name": cfg.name or "",
        "source_path": source_str,
        "cwd": os.getcwd(),
        "command": list(cfg.server.command),
        "npm": cfg.server.npm or "",
        "npm_args": list(cfg.server.npm_args),
        "env": env_hashes,
        "auths": auth_shapes,
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
    return default_home_dir() / "catalog-cache" / f"{digest}.json"


class CatalogSnapshotStore:
    """Best-effort atomic on-disk store for ``initialize`` and ``tools/list``."""

    def __init__(self, cfg: BridgeConfig) -> None:
        raw_path = cfg.server.catalog_cache.path
        if raw_path:
            p = Path(raw_path).expanduser()
            if not p.is_absolute() and cfg.source_path is not None:
                p = cfg.source_path.parent / p
            self.path = p
        else:
            self.path = default_snapshot_path(cfg)
        self.ttl = cfg.server.catalog_cache.ttl

    def load(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None, float | None]:
        """Return ``(initialize_result, tools_result, tools_updated_at)`` if valid."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None, None, None
        if not isinstance(raw, dict) or raw.get("schema_version") != _SNAPSHOT_SCHEMA_VERSION:
            return None, None, None
        updated_at = raw.get("updated_at")
        if not isinstance(updated_at, (int, float)) or not math.isfinite(updated_at):
            return None, None, None
        now = time.time()
        init_res = raw.get("initialize_result")
        expired_init = self.ttl > 0 and (now - float(updated_at)) > self.ttl
        if not isinstance(init_res, dict) or expired_init:
            init_res = None
        raw_tools_ts = raw.get("tools_updated_at", updated_at)
        tools_ts = (
            float(raw_tools_ts)
            if isinstance(raw_tools_ts, (int, float)) and math.isfinite(raw_tools_ts)
            else None
        )
        tools_res = raw.get("tools_result")
        if (
            not valid_tools_result(tools_res)
            or tools_ts is None
            or (self.ttl > 0 and (now - tools_ts) > self.ttl)
        ):
            tools_res = None
            tools_ts = None
        return init_res, tools_res, tools_ts

    def save(
        self,
        initialize_result: dict[str, Any] | None,
        tools_result: dict[str, Any] | None,
        *,
        tools_updated_at: float | None = None,
    ) -> None:
        """Atomically persist the latest cached snapshot (best-effort)."""
        if initialize_result is None and tools_result is None:
            return
        now = time.time()
        payload = {
            "schema_version": _SNAPSHOT_SCHEMA_VERSION,
            "updated_at": now,
            "tools_updated_at": tools_updated_at if tools_updated_at is not None else now,
            "initialize_result": initialize_result,
            "tools_result": tools_result,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".catalog-", suffix=".tmp", dir=str(self.path.parent)
            )
            try:
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, separators=(",", ":"))
                os.replace(tmp_name, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            log.warning("failed to persist catalog snapshot %s: %s", self.path, exc)
