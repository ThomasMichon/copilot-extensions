"""Endpoint-scoped idempotent operation cache for automatic source attribution."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from . import auto_attribution as core
from . import config as cfg
from . import pr_config
from collections.abc import Callable


def prepare_native_metadata_current_and_fallback(
    raw_current: str,
    requested: str,
    target_repo_slug: str,
    pr_number: int,
    *,
    provider_name: str,
    raw_host: str,
    fallback_marker: str | None | Callable[[], str | None] = "",
    config: cfg.Config | None = None,
) -> tuple[str, str | None | Callable[[], str | None]]:
    """Sanitize ``raw_current`` against destination/PR policy for native metadata updates."""
    if not core.auto_attribution_enabled():
        return raw_current, fallback_marker
    host = core._canonicalize_host(raw_host, provider_name=provider_name)
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    source_rec, source_proj, _, _, matched_pr = core.resolve_source_and_agent_records(
        target_repo_slug, pr_number=pr_number, target_host=host, config=active_cfg
    )
    _, req_has_source = core._inspect_source_comments(requested)
    has_policy_binding = (
        config is not None
        or fallback_marker != ""
        or matched_pr is not None
        or core._project_for_slug(target_repo_slug, active_cfg, target_host=host) is not None
        or provider_name.strip().casefold() == "github"
        or req_has_source
    )
    if not has_policy_binding:
        return raw_current, fallback_marker
    sanitized = core.sanitize_unattributed_body(
        raw_current,
        target_repo_slug,
        pr_number=pr_number,
        target_host=host,
        config=active_cfg,
    )
    eff_mode, frozen_explicit = core._resolve_target_policy(
        target_repo_slug,
        active_cfg,
        matched_pr,
        target_host=host,
        source_rec=source_rec,
    )
    if eff_mode is False:
        return sanitized, None
    if frozen_explicit is None and source_rec is not None:
        src_cfg = core._load_project_cfg(source_proj, active_cfg)
        if src_cfg is not None and src_cfg.default_repo.pr.source_attribution is False:
            return sanitized, None
    return sanitized, fallback_marker


def resolve_operation_endpoint_scope(
    target_repo_slug: str, active_cfg: cfg.Config | None
) -> tuple[str, str]:
    """Return ``(provider_name, endpoint_host)`` for scoping operation attribution cache."""
    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                target_prcfg = res.repo_config.pr
        except Exception:
            target_prcfg = None
        if target_prcfg is None:
            target_prcfg = active_cfg.default_repo.pr
    if target_prcfg is None:
        target_proj = core._project_for_slug(target_repo_slug, active_cfg)
        target_cfg = core._load_project_cfg(target_proj)
        if target_cfg is not None:
            target_prcfg = target_cfg.default_repo.pr
    raw_prov = (target_prcfg.provider if target_prcfg else "") or "github"
    provider_name = raw_prov.strip().casefold()
    api_base = ((target_prcfg.api_base if target_prcfg else "") or "").strip()
    if api_base:
        host = core._canonicalize_host(api_base, provider_name=provider_name)
    elif provider_name == "github":
        host = core._canonicalize_host(
            os.environ.get("GH_HOST", "").strip() or "github.com", provider_name="github"
        )
    else:
        host = ""
    return provider_name, host


def _read_operation_cache(
    cache_file: Path, input_hash: str, expected_scope: str
) -> tuple[bool, str | None]:
    try:
        raw = cache_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        cached = json.loads(raw)
    except ValueError:
        return True, None
    if isinstance(cached, dict):
        if cached.get("scope") != expected_scope:
            return False, None
        if cached.get("input_sha256") == input_hash and isinstance(
            cached.get("stamped_body"), str
        ):
            return True, str(cached["stamped_body"])
        return True, None
    return True, None


def _atomic_retain_operation_cache(
    cache_dir: Path,
    cache_file: Path,
    payload_bytes: bytes,
    input_hash: str,
    expected_scope: str,
    candidate: str,
) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(dir=cache_dir, prefix=f".{cache_file.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
        try:
            os.link(tmp_path, cache_file)
            return candidate
        except FileExistsError:
            exists, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            if winner is not None:
                return winner
            if exists:
                return candidate
        except OSError:
            pass
        lock_path = cache_dir / f"{cache_file.stem}.lock"
        deadline = time.monotonic() + 2.0
        lock_fd: int | None = None
        while time.monotonic() < deadline:
            try:
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except FileExistsError:
                time.sleep(0.01)
        if lock_fd is None:
            _, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            return winner if winner is not None else candidate
        try:
            os.close(lock_fd)
            exists, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            if winner is not None:
                return winner
            if not exists:
                os.replace(tmp_path, cache_file)
            return candidate
        finally:
            lock_path.unlink(missing_ok=True)
    finally:
        tmp_path.unlink(missing_ok=True)


def stamp_body_for_operation(
    body: str,
    target_repo_slug: str,
    *,
    kind: str,
    operation_id: str,
    pr_number: int | None = None,
    head_sha: str = "",
    config: cfg.Config | None = None,
) -> str:
    """Stamp ``body`` idempotently per ``operation_id`` scoped to provider and endpoint."""
    if not core.auto_attribution_enabled():
        return body
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    provider_name, endpoint_host = resolve_operation_endpoint_scope(target_repo_slug, active_cfg)
    source_rec, _, _, _, matched_pr = core.resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        target_host=endpoint_host,
        config=active_cfg,
    )
    effective_mode, _ = core._resolve_target_policy(
        target_repo_slug,
        active_cfg,
        matched_pr,
        target_host=endpoint_host,
        source_rec=source_rec,
    )
    allows_raw = core._target_allows_raw_internal(
        target_repo_slug, effective_mode, None, target_host=endpoint_host, active_cfg=active_cfg
    )
    expected_scope = f"{provider_name}:{endpoint_host}:{effective_mode!r}:{allows_raw}"
    input_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    cache_key = hashlib.sha256(
        (
            f"{expected_scope}\0{target_repo_slug.casefold()}\0{pr_number}\0{head_sha}\0{kind}\0{operation_id}"
        ).encode()
    ).hexdigest()
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        cache_dir = Path(durable).expanduser() / "state" / "operation-attribution"
    else:
        agent_home = os.environ.get("AGENT_HOME", "").strip()
        base = Path(agent_home).expanduser() if agent_home else Path.home()
        cache_dir = base / ".copilot-extensions" / "state" / "operation-attribution"
    cache_file = cache_dir / f"{cache_key}.json"
    exists, hit = _read_operation_cache(cache_file, input_hash, expected_scope)
    if hit is not None:
        return core.sanitize_unattributed_body(
            hit,
            target_repo_slug,
            pr_number=pr_number,
            target_host=endpoint_host,
            config=active_cfg,
        )

    stamped = core.stamp_body(
        body,
        target_repo_slug,
        pr_number=pr_number,
        head_sha=head_sha,
        target_host=endpoint_host,
        config=active_cfg,
    )
    if exists:
        return stamped
    payload_bytes = json.dumps(
        {"scope": expected_scope, "input_sha256": input_hash, "stamped_body": stamped},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        return _atomic_retain_operation_cache(
            cache_dir, cache_file, payload_bytes, input_hash, expected_scope, stamped
        )
    except OSError:
        return stamped
