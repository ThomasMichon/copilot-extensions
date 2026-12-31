"""Opt-in post-push daily analytics hook for ``session-sync``."""

from __future__ import annotations

import json
import os
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_daily import _atomic_write_json, _stat_token, compile_daily_analytics
from agent_logger.analytics_io import read_workspace_and_origin_compat
from agent_logger.analytics_pricing import load_rate_card
from agent_logger.sync.origin import resolve_repo_opt_in
from agent_logger.sync.timing import timed_call

_POLICY_META_CACHE_VERSION = 2
_POLICY_META_CACHE_FILENAME = "analytics-policy-cache.json"
_POLICY_CACHE_RELIABLE_CTIME = os.name != "nt"
_POLICY_WS_FIELDS: tuple[str, ...] = ("git_root", "cwd", "repository")
_POLICY_ORIGIN_FIELDS: tuple[str, ...] = ("source_repo", "repo")


def _extract_policy_selectors(
    ws: dict[str, Any], origin: dict[str, Any]
) -> dict[str, str]:
    """Keep ONLY the minimal repository selector fields needed to recheck policy."""
    out: dict[str, str] = {}
    for k in _POLICY_WS_FIELDS:
        if (v := ws.get(k)) and str(v).strip():
            out[k] = str(v).strip()
    for k in _POLICY_ORIGIN_FIELDS:
        if (v := origin.get(k)) and str(v).strip():
            out[k] = str(v).strip()
    return out


def _policy_meta_stamp(ref: sessions.SessionRef) -> str | None:
    """Identity stamp covering the archive/live source and both selector sidecars.

    Returns ``None`` on Windows where ``st_ctime_ns`` is creation time and
    cannot detect same-size in-place edits that preserve ``mtime``.
    """
    if not _POLICY_CACHE_RELIABLE_CTIME:
        return None
    if ref.kind == "live":
        return "|".join((
            f"ws={_stat_token(ref.path / 'workspace.yaml')}",
            f"org={_stat_token(ref.path / 'origin.json')}",
        ))
    ws_sc = ref._sidecar("workspace.yaml")
    org_sc = ref._sidecar("origin.json")
    return "|".join((
        f"arc={_stat_token(ref.path)}",
        f"ws={_stat_token(ws_sc) if ws_sc is not None else 'absent'}",
        f"org={_stat_token(org_sc) if org_sc is not None else 'absent'}",
    ))


def _load_policy_meta_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _POLICY_META_CACHE_VERSION:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(k): v for k, v in entries.items() if isinstance(v, dict)}


def _save_policy_meta_cache(cache_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    _atomic_write_json(
        cache_path,
        {"version": _POLICY_META_CACHE_VERSION, "entries": entries},
    )


def _repo_tokens(value: str) -> set[str]:
    norm = value.strip().replace("\\", "/").rstrip("/").lower()
    if not norm:
        return set()
    tokens = {norm}
    leaf = norm.rsplit("/", 1)[-1]
    if leaf:
        tokens.add(leaf)
        if leaf.endswith(".worktrees"):
            tokens.add(leaf[: -len(".worktrees")])
    parts = [p for p in norm.split("/") if p]
    for p in parts:
        if p.endswith(".worktrees"):
            tokens.add(p[: -len(".worktrees")])
        tokens.add(p)
    return tokens


def _hub_ref_admitted(
    ref: sessions.SessionRef,
    cfg: Any,
    *,
    errors: list[str] | None = None,
    meta_cache: dict[str, dict[str, Any]] | None = None,
    meta_cache_dirty: list[bool] | None = None,
) -> bool:
    """Re-verify a hub session/archive against the current sync policy.

    Reuses validated parsed ``(workspace, origin)`` metadata from *meta_cache*
    when the archive and sidecar file identities still match, then applies the
    *current* policy rules without re-decompressing unchanged TAR archives.
    """
    allowlist = [p.lower() for p in (cfg.sync_repo_allowlist or [])]
    denylist = [p.lower() for p in (cfg.sync_repo_denylist or [])]
    fail_closed = bool(cfg.sync_repo_allowlist_fail_closed)
    require_opt_in = bool(cfg.sync_require_repo_opt_in)
    if not allowlist and not denylist and not require_opt_in:
        return True

    cache_key = str(ref.path)
    stamp = _policy_meta_stamp(ref) if meta_cache is not None else None
    cached = meta_cache.get(cache_key) if (meta_cache is not None and stamp is not None) else None
    if (
        isinstance(cached, dict)
        and cached.get("stamp") == stamp
        and isinstance(cached.get("selectors"), dict)
    ):
        selectors: dict[str, str] = {
            str(k): str(v) for k, v in cached["selectors"].items() if v and str(v).strip()
        }
    else:
        try:
            ws, origin = read_workspace_and_origin_compat(ref, strict_origin=True)
        except (
            OSError,
            ValueError,
            RecursionError,
            tarfile.TarError,
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
            NotImplementedError,
        ) as exc:
            msg = f"session-sync: analytics policy rejected unreadable session {ref.id}: {exc}"
            if errors is not None:
                errors.append(msg)
            print(msg, file=sys.stderr)
            return False
        selectors = _extract_policy_selectors(ws, origin)
        if meta_cache is not None and stamp is not None:
            meta_cache[cache_key] = {"stamp": stamp, "selectors": selectors}
            if meta_cache_dirty is not None:
                meta_cache_dirty.append(True)
    candidates = [
        selectors[k]
        for k in (*_POLICY_WS_FIELDS, *_POLICY_ORIGIN_FIELDS)
        if k in selectors
    ]
    if not candidates:
        if require_opt_in:
            return False
        return not fail_closed
    tokens: set[str] = set()
    for cand in candidates:
        tokens.update(_repo_tokens(cand))

    if denylist and any(d in tokens for d in denylist):
        return False
    if allowlist and not any(a in tokens for a in allowlist):
        return False
    if require_opt_in:
        root_str = selectors.get("git_root") or selectors.get("cwd") or ""
        if not root_str or not resolve_repo_opt_in(Path(root_str)):
            return False
    return True


def resolve_sync_analytics(data: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized ``sync.analytics`` settings from raw config dict."""
    raw = dict((data.get("sync") or {}).get("analytics") or {})
    out_raw = raw.get("out")
    rate_raw = raw.get("rate_card")
    tz_raw = raw.get("timezone")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "out": Path(str(out_raw)).expanduser() if out_raw else None,
        "rate_card": Path(str(rate_raw)).expanduser() if rate_raw else None,
        "timezone": str(tz_raw).strip() if tz_raw else None,
    }


def _resolve_target_root(target: Any) -> Path | None:
    root_fn = getattr(target, "_root", None)
    if callable(root_fn):
        try:
            resolved = root_fn()
            if isinstance(resolved, Path):
                return resolved
        except Exception:
            return None
    direct = getattr(target, "root", None)
    return direct if isinstance(direct, Path) else None


def run_post_push_analytics(
    cfg: Any,
    target: Any,
    source: Path,
    machine: str,
    include: set[str] | None,
    *,
    verbose: bool = False,
) -> None:
    """Best-effort daily analytics update after a successful sync push.

    Respects the sync pass's ``include`` session scope (allowlist/denylist/
    opt-in policy) and resolves filesystem targets' real corpus root so
    hub-only archives are covered and default output sits beside the corpus.
    """
    analytics_cfg = resolve_sync_analytics(cfg.as_dict())
    if not analytics_cfg["enabled"]:
        return
    try:
        corpus_root = _resolve_target_root(target)
        out_dir = analytics_cfg["out"] or (
            (corpus_root.parent / "analytics")
            if corpus_root is not None
            else (cfg.home / "analytics")
        )
        rc = (
            load_rate_card(analytics_cfg["rate_card"])
            if analytics_cfg["rate_card"]
            else None
        )
        if corpus_root is not None:
            # Re-verify hub live sessions and archives against the current sync
            # policy so narrowed allowlists or new denylists exclude stale items,
            # while keeping the selector cache in private local state (never in
            # the content-free analytics export directory).
            meta_cache_path = cfg.home / _POLICY_META_CACHE_FILENAME
            meta_cache = (
                _load_policy_meta_cache(meta_cache_path) if _POLICY_CACHE_RELIABLE_CTIME else {}
            )
            meta_cache_dirty: list[bool] = []
            summary = timed_call(
                "daily-analytics",
                compile_daily_analytics,
                out_dir=out_dir,
                corpus_root=corpus_root,
                machine=machine,
                rate_card=rc,
                tz_name=analytics_cfg["timezone"],
                session_filter=lambda ref: _hub_ref_admitted(
                    ref,
                    cfg,
                    meta_cache=meta_cache if _POLICY_CACHE_RELIABLE_CTIME else None,
                    meta_cache_dirty=meta_cache_dirty,
                ),
            )
            if meta_cache_dirty and _POLICY_CACHE_RELIABLE_CTIME:
                _save_policy_meta_cache(meta_cache_path, meta_cache)
        else:
            # Raw-source fallback (e.g. SSH/ingest): restrict strictly to
            # sessions admitted by the sync policy before reading metadata.
            summary = timed_call(
                "daily-analytics",
                compile_daily_analytics,
                out_dir=out_dir,
                state_root=source,
                machine=machine,
                rate_card=rc,
                tz_name=analytics_cfg["timezone"],
                include_session_ids=include,
            )
        if verbose:
            print(
                f"session-sync: analytics updated {len(summary['days_written'])} day(s) "
                f"in {out_dir}"
            )
    except Exception as exc:
        print(f"session-sync: analytics update failed (ignored): {exc}", file=sys.stderr)
