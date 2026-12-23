"""Opt-in post-push daily analytics hook for ``session-sync``."""

from __future__ import annotations

import sys
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_io import read_workspace_and_origin_compat
from agent_logger.analytics_pricing import load_rate_card
from agent_logger.sync.origin import resolve_repo_opt_in
from agent_logger.sync.timing import timed_call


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
) -> bool:
    """Re-verify a hub session/archive against the current sync policy."""
    allowlist = [p.lower() for p in (cfg.sync_repo_allowlist or [])]
    denylist = [p.lower() for p in (cfg.sync_repo_denylist or [])]
    fail_closed = bool(cfg.sync_repo_allowlist_fail_closed)
    require_opt_in = bool(cfg.sync_require_repo_opt_in)
    if not allowlist and not denylist and not require_opt_in:
        return True

    try:
        ws, origin = read_workspace_and_origin_compat(ref)
    except (
        OSError,
        ValueError,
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
    candidates = [
        str(v).strip()
        for v in (
            ws.get("git_root"),
            ws.get("cwd"),
            ws.get("repository"),
            origin.get("source_repo"),
            origin.get("repo"),
        )
        if v and str(v).strip()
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
        root_str = ws.get("git_root") or ws.get("cwd") or ""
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
            # policy so narrowed allowlists or new denylists exclude stale items.
            summary = timed_call(
                "daily-analytics",
                compile_daily_analytics,
                out_dir=out_dir,
                corpus_root=corpus_root,
                machine=machine,
                rate_card=rc,
                tz_name=analytics_cfg["timezone"],
                session_filter=lambda ref: _hub_ref_admitted(ref, cfg),
            )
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
