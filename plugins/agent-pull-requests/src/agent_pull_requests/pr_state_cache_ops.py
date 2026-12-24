"""High-level service-first PR read caching & incremental refresh orchestration.

Bridges ``standalone_cli`` and ``standalone_inspect`` to ``WatchDaemon``'s
in-memory/disk ``PRStateCache`` (when running) and the local owner-private
disk cache for immutable revision artifacts (``diff`` and ``file``).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

from .pr_state_cache import (
    MUTABLE_FACETS,
    PRCacheKey,
    compute_threads_delta,
    default_mutable_ttl_s,
    get_pr_state_cache,
    is_pr_cache_disabled,
)
from .protocol_base import ResolvedToken
from .repo_config import ResolvedRepoConfig
from .standalone_subscriptions import WatchRequest, _try_daemon, resolve_state_root


def _extract_head_sha(payload: dict[str, Any]) -> str:
    for field in ("headRefOid", "head_sha", "headSha", "source_sha", "sourceCommit"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_base_sha(payload: dict[str, Any]) -> str:
    for field in ("merge_base_sha", "common_commit", "base_sha"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_target_sha(payload: dict[str, Any]) -> str:
    for field in ("target_sha", "targetCommit", "baseRefOid"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_diff_base_key(payload: dict[str, Any]) -> str:
    return _extract_base_sha(payload) or _extract_target_sha(payload)


def _extract_iteration_id(payload: dict[str, Any]) -> int | None:
    raw = payload.get("iteration_id")
    return raw if type(raw) is int and raw > 0 else None


def _extract_updated_at(payload: dict[str, Any]) -> str:
    for field in ("updatedAt", "updated_at"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _daemon_cache_get(
    watch_request: WatchRequest | None,
    *,
    key: PRCacheKey,
    entry_kind: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    req: dict[str, Any] = {
        "repo": key.repo,
        "number": key.number,
        "protocol": key.protocol,
        "api_base": key.api_base,
        "entry_kind": entry_kind,
        **(extra or {}),
    }
    if entry_kind in MUTABLE_FACETS and not req.get("allow_stale") and "max_age_s" not in req:
        req["max_age_s"] = default_mutable_ttl_s()
    resp = _try_daemon(watch_request, "pr_cache_get", req)
    if resp is not None and resp.get("hit") is True and isinstance(resp.get("record"), dict):
        return cast(dict[str, Any], resp["record"])
    return None


def _daemon_cache_put(
    watch_request: WatchRequest | None,
    *,
    key: PRCacheKey,
    entry_kind: str,
    data: dict[str, Any],
    extra: dict[str, Any] | None = None,
) -> bool:
    req: dict[str, Any] = {
        "repo": key.repo,
        "number": key.number,
        "protocol": key.protocol,
        "api_base": key.api_base,
        "entry_kind": entry_kind,
        "data": data,
        **(extra or {}),
    }
    return _try_daemon(watch_request, "pr_cache_put", req) is not None


def _mark_cache_hit(payload: dict[str, Any], *, cached_at: float | None, transport: str) -> dict[str, Any]:
    out = dict(payload)
    out["cache_hit"] = True
    out["transport"] = transport
    if isinstance(cached_at, (int, float)):
        out["cached_at"] = cached_at
    return out


def _resolve_revision_from_status(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None,
    state_root: Path,
    token: ResolvedToken | None = None,
    force_refresh: bool = False,
) -> tuple[str, str, str]:
    """Return ``(head_sha, merge_base_sha, target_sha)`` from cache or a lightweight status read."""
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    if not force_refresh:
        rec = _daemon_cache_get(watch_request, key=key, entry_kind="status")
        if rec is not None and isinstance(rec.get("payload"), dict):
            p = rec["payload"]
            return _extract_head_sha(p), _extract_base_sha(p), _extract_target_sha(p)
        local_rec = get_pr_state_cache(state_root=state_root).get_facet(
            key, "status", max_age_s=default_mutable_ttl_s(),
        )
        if local_rec is not None and isinstance(local_rec.get("payload"), dict):
            p = local_rec["payload"]
            return _extract_head_sha(p), _extract_base_sha(p), _extract_target_sha(p)
    try:
        st = cached_get_status(
            driver,
            repo,
            number,
            config=config,
            watch_request=watch_request,
            state_root=state_root,
            token=token,
            force_refresh=force_refresh,
        )
    except Exception:
        return "", "", ""
    if isinstance(st, dict):
        return _extract_head_sha(st), _extract_base_sha(st), _extract_target_sha(st)
    return "", "", ""


def invalidate_pr_state_cache(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> None:
    """Immediately invalidate mutable cached PR facets after a local write."""
    if type(number) is not int or number < 1:
        return
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(
        protocol=config.protocol, api_base=config.api_base, repo=repo, number=number,
    )
    _try_daemon(
        watch_request,
        "pr_cache_invalidate",
        {
            "repo": key.repo,
            "number": key.number,
            "protocol": key.protocol,
            "api_base": key.api_base,
        },
    )
    get_pr_state_cache(state_root=root).invalidate(key)


def cached_get_status(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch PR status, reusing ``WatchDaemon``'s service cache when fresh."""
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=root)
    gen_before = cache.current_generation(key)
    if not force_refresh and not is_pr_cache_disabled():
        rec = _daemon_cache_get(watch_request, key=key, entry_kind="status")
        if rec is not None and isinstance(rec.get("payload"), dict):
            return _mark_cache_hit(
                rec["payload"], cached_at=rec.get("cached_at"), transport="watch-daemon-cache",
            )
    kwargs: dict[str, Any] = {"config": config}
    if token is not None:
        kwargs["token"] = token
    fresh = cast(dict[str, Any], driver.get_status(repo, number, **kwargs))
    if isinstance(fresh, dict) and not is_pr_cache_disabled():
        meta: dict[str, Any] = {
            "head_sha": _extract_head_sha(fresh),
            "iteration_id": _extract_iteration_id(fresh),
            "updated_at": _extract_updated_at(fresh),
            "expected_generation": gen_before,
        }
        if not _daemon_cache_put(watch_request, key=key, entry_kind="status", data=fresh, extra=meta):
            cache.put_facet(
                key, "status", fresh,
                head_sha=str(meta["head_sha"]),
                iteration_id=meta["iteration_id"] if isinstance(meta["iteration_id"], int) else None,
                updated_at=str(meta["updated_at"]),
                expected_generation=gen_before,
            )
    return fresh


def cached_get_checks(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    expected_head_sha: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch PR checks/policy evaluations, reusing ``WatchDaemon``'s service cache when fresh."""
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=root)
    gen_before = cache.current_generation(key)
    if not force_refresh and not is_pr_cache_disabled():
        rec = _daemon_cache_get(
            watch_request,
            key=key,
            entry_kind="checks",
            extra={"expected_head_sha": expected_head_sha},
        )
        if rec is not None and isinstance(rec.get("payload"), dict):
            return _mark_cache_hit(
                rec["payload"], cached_at=rec.get("cached_at"), transport="watch-daemon-cache",
            )
    kwargs: dict[str, Any] = {"config": config}
    if token is not None:
        kwargs["token"] = token
    fresh = cast(dict[str, Any], driver.get_checks(repo, number, **kwargs))
    if isinstance(fresh, dict) and not is_pr_cache_disabled():
        meta: dict[str, Any] = {
            "head_sha": _extract_head_sha(fresh) or expected_head_sha,
            "iteration_id": _extract_iteration_id(fresh),
            "updated_at": _extract_updated_at(fresh),
            "expected_generation": gen_before,
        }
        if not _daemon_cache_put(watch_request, key=key, entry_kind="checks", data=fresh, extra=meta):
            cache.put_facet(
                key, "checks", fresh,
                head_sha=str(meta["head_sha"]),
                iteration_id=meta["iteration_id"] if isinstance(meta["iteration_id"], int) else None,
                updated_at=str(meta["updated_at"]),
                expected_generation=gen_before,
            )
    return fresh


def cached_get_threads(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    expected_head_sha: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch PR discussion threads with service caching and incremental delta computation."""
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=root)
    gen_before = cache.current_generation(key)
    prev_payload: dict[str, Any] | None = None

    if not is_pr_cache_disabled():
        if not force_refresh:
            rec = _daemon_cache_get(
                watch_request,
                key=key,
                entry_kind="threads",
                extra={"expected_head_sha": expected_head_sha},
            )
            if rec is not None and isinstance(rec.get("payload"), dict):
                return _mark_cache_hit(
                    rec["payload"], cached_at=rec.get("cached_at"), transport="watch-daemon-cache",
                )
        stale_rec = _daemon_cache_get(
            watch_request, key=key, entry_kind="threads", extra={"allow_stale": True},
        )
        if stale_rec is None:
            stale_rec = cache.get_facet(key, "threads", allow_stale=True)
        if stale_rec is not None and isinstance(stale_rec.get("payload"), dict):
            prev_payload = stale_rec["payload"]

    kwargs: dict[str, Any] = {"config": config}
    if token is not None:
        kwargs["token"] = token
    fresh = cast(dict[str, Any], driver.get_threads(repo, number, **kwargs))
    if isinstance(fresh, dict) and not is_pr_cache_disabled():
        if prev_payload is not None:
            fresh = dict(fresh)
            fresh["incremental_delta"] = compute_threads_delta(prev_payload, fresh)
        meta: dict[str, Any] = {
            "head_sha": _extract_head_sha(fresh) or expected_head_sha,
            "iteration_id": _extract_iteration_id(fresh),
            "updated_at": _extract_updated_at(fresh),
            "expected_generation": gen_before,
        }
        if not _daemon_cache_put(watch_request, key=key, entry_kind="threads", data=fresh, extra=meta):
            cache.put_facet(
                key, "threads", fresh,
                head_sha=str(meta["head_sha"]),
                iteration_id=meta["iteration_id"] if isinstance(meta["iteration_id"], int) else None,
                updated_at=str(meta["updated_at"]),
                expected_generation=gen_before,
            )
    return fresh


def cached_get_diff(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    paths: tuple[str, ...] = (),
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    expected_head_sha: str = "",
    expected_base_sha: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch PR diff, reusing immutable cached diffs keyed by exact ``(head_sha, base_sha, paths)``."""
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=root)

    head_sha = expected_head_sha.strip()
    base_sha = expected_base_sha.strip()
    if (
        not head_sha
        and not force_refresh
        and not is_pr_cache_disabled()
        and cache.has_cached_diff(key)
    ):
        res_head, res_base, res_target = _resolve_revision_from_status(
            driver,
            repo,
            number,
            config=config,
            watch_request=watch_request,
            state_root=root,
            token=token,
            force_refresh=False,
        )
        head_sha = res_head
        if not base_sha:
            base_sha = res_base or res_target

    if head_sha and not force_refresh and not is_pr_cache_disabled():
        rec = _daemon_cache_get(
            watch_request,
            key=key,
            entry_kind="diff",
            extra={"head_sha": head_sha, "base_sha": base_sha, "paths": list(paths)},
        )
        transport = "watch-daemon-cache"
        if rec is None:
            rec = cache.get_diff(key, head_sha=head_sha, base_sha=base_sha, paths=paths)
            transport = "pr-disk-cache"
        if rec is not None and isinstance(rec.get("payload"), dict):
            return _mark_cache_hit(rec["payload"], cached_at=rec.get("cached_at"), transport=transport)

    kwargs: dict[str, Any] = {"config": config}
    if paths:
        kwargs["paths"] = paths
    if token is not None:
        kwargs["token"] = token
    fresh = cast(dict[str, Any], driver.get_diff(repo, number, **kwargs))
    if isinstance(fresh, dict) and not is_pr_cache_disabled():
        # Only cache a diff immutably when the response itself carries an explicit
        # revision SHA so a concurrent push cannot bind a newer diff to an earlier key.
        pinned_head = _extract_head_sha(fresh)
        pinned_base = _extract_diff_base_key(fresh) or base_sha
        if pinned_head:
            extra = {"head_sha": pinned_head, "base_sha": pinned_base, "paths": list(paths)}
            _daemon_cache_put(watch_request, key=key, entry_kind="diff", data=fresh, extra=extra)
            cache.put_diff(key, fresh, head_sha=pinned_head, base_sha=pinned_base, paths=paths)
    return fresh


def cached_get_file(
    driver: Any,
    repo: str,
    number: int | None,
    rel_path: str,
    *,
    ref: str,
    is_sha: bool,
    start_line: int | None,
    end_line: int | None,
    max_bytes: int,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    expected_commit_sha: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch a PR/commit file blob, reusing immutable cached content keyed by exact commit SHA."""
    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number or 0)
    cache = get_pr_state_cache(state_root=root)

    commit_sha = ref.strip() if is_sha else expected_commit_sha.strip()
    if (
        not commit_sha
        and number is not None
        and ref in {"head", "base", "target"}
        and not force_refresh
        and not is_pr_cache_disabled()
        and cache.has_cached_file(key, path=rel_path)
    ):
        res_head, res_base, res_target = _resolve_revision_from_status(
            driver,
            repo,
            number,
            config=config,
            watch_request=watch_request,
            state_root=root,
            token=token,
            force_refresh=False,
        )
        if ref == "head":
            commit_sha = res_head
        elif ref == "base":
            commit_sha = res_base
            if not commit_sha and res_head and res_target:
                mb_rec = _daemon_cache_get(
                    watch_request,
                    key=key,
                    entry_kind="merge_base",
                    extra={"head_sha": res_head, "target_sha": res_target},
                )
                if mb_rec is not None:
                    commit_sha = str(mb_rec.get("merge_base_sha") or "").strip()
                if not commit_sha:
                    commit_sha = cache.get_merge_base(
                        key, head_sha=res_head, target_sha=res_target,
                    )
        elif ref == "target":
            commit_sha = res_target

    if commit_sha and not force_refresh and not is_pr_cache_disabled():
        extra = {
            "commit_sha": commit_sha,
            "path": rel_path,
            "start_line": start_line,
            "end_line": end_line,
            "max_bytes": max_bytes,
        }
        rec = _daemon_cache_get(watch_request, key=key, entry_kind="file", extra=extra)
        transport = "watch-daemon-cache"
        if rec is None:
            rec = cache.get_file(
                key,
                commit_sha=commit_sha,
                path=rel_path,
                start_line=start_line,
                end_line=end_line,
                max_bytes=max_bytes,
            )
            transport = "pr-disk-cache"
        if rec is not None and isinstance(rec.get("payload"), dict):
            hit = _mark_cache_hit(rec["payload"], cached_at=rec.get("cached_at"), transport=transport)
            hit["ref"] = ref
            return hit

    kwargs: dict[str, Any] = {
        "ref": ref,
        "start_line": start_line,
        "end_line": end_line,
        "max_bytes": max_bytes,
        "config": config,
    }
    if token is not None:
        kwargs["token"] = token
    fresh = cast(dict[str, Any], driver.get_file(repo, number, rel_path, **kwargs))
    if isinstance(fresh, dict) and not is_pr_cache_disabled():
        pinned_sha = str(fresh.get("commit_sha") or fresh.get("sha") or (ref.strip() if is_sha else "")).strip()
        if pinned_sha:
            extra = {
                "commit_sha": pinned_sha,
                "path": rel_path,
                "start_line": start_line,
                "end_line": end_line,
                "max_bytes": max_bytes,
            }
            _daemon_cache_put(watch_request, key=key, entry_kind="file", data=fresh, extra=extra)
            cache.put_file(
                key,
                fresh,
                commit_sha=pinned_sha,
                path=rel_path,
                start_line=start_line,
                end_line=end_line,
                max_bytes=max_bytes,
            )
            if ref == "base":
                # Only bind a resolved merge base to the exact (head_sha, target_sha) pair
                # returned alongside the live merge-base resolution (never an earlier status).
                resp_head = _extract_head_sha(fresh)
                resp_target = _extract_target_sha(fresh)
                if resp_head and resp_target:
                    mb_extra = {"head_sha": resp_head, "target_sha": resp_target}
                    _daemon_cache_put(
                        watch_request,
                        key=key,
                        entry_kind="merge_base",
                        data={"merge_base_sha": pinned_sha},
                        extra=mb_extra,
                    )
                    cache.put_merge_base(
                        key,
                        head_sha=resp_head,
                        target_sha=resp_target,
                        merge_base_sha=pinned_sha,
                    )
    return fresh


def _publish_bundle_facet(
    *,
    cache: Any,
    watch_request: WatchRequest | None,
    key: PRCacheKey,
    facet: str,
    payload: dict[str, Any],
    fallback_head_sha: str,
    gen_before: int,
) -> None:
    meta: dict[str, Any] = {
        "head_sha": _extract_head_sha(payload) or fallback_head_sha,
        "iteration_id": _extract_iteration_id(payload),
        "updated_at": _extract_updated_at(payload),
        "expected_generation": gen_before,
    }
    if not _daemon_cache_put(watch_request, key=key, entry_kind=facet, data=payload, extra=meta):
        cache.put_facet(
            key,
            facet,
            payload,
            head_sha=str(meta["head_sha"]),
            iteration_id=meta["iteration_id"] if isinstance(meta["iteration_id"], int) else None,
            updated_at=str(meta["updated_at"]),
            expected_generation=gen_before,
        )


def _lookup_cached_diff(
    *,
    cache: Any,
    watch_request: WatchRequest | None,
    key: PRCacheKey,
    head_sha: str,
    base_sha: str,
    paths: tuple[str, ...],
) -> dict[str, Any] | None:
    if not head_sha:
        return None
    rec = _daemon_cache_get(
        watch_request,
        key=key,
        entry_kind="diff",
        extra={"head_sha": head_sha, "base_sha": base_sha, "paths": list(paths)},
    )
    transport = "watch-daemon-cache"
    if rec is None:
        rec = cache.get_diff(key, head_sha=head_sha, base_sha=base_sha, paths=paths)
        transport = "pr-disk-cache"
    if rec is not None and isinstance(rec.get("payload"), dict):
        return _mark_cache_hit(rec["payload"], cached_at=rec.get("cached_at"), transport=transport)
    return None


def cached_get_bundle(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    include_checks: bool = True,
    include_threads: bool = True,
    include_diff: bool = True,
    paths: tuple[str, ...] = (),
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch PR bundle concurrently while reusing cached facets and unchanged revision diffs."""
    base_kw: dict[str, Any] = {"config": config}
    if token is not None:
        base_kw["token"] = token
    diff_kw = dict(base_kw)
    if paths:
        diff_kw["paths"] = paths

    def _fetch_status() -> dict[str, Any]:
        return cast(dict[str, Any], driver.get_status(repo, number, **base_kw))

    def _fetch_checks() -> dict[str, Any]:
        return cast(dict[str, Any], driver.get_checks(repo, number, **base_kw))

    def _fetch_threads() -> dict[str, Any]:
        return cast(dict[str, Any], driver.get_threads(repo, number, **base_kw))

    def _fetch_diff() -> dict[str, Any]:
        return cast(dict[str, Any], driver.get_diff(repo, number, **diff_kw))

    if is_pr_cache_disabled():
        tasks: dict[str, Any] = {"status": _fetch_status}
        if include_checks:
            tasks["checks"] = _fetch_checks
        if include_threads:
            tasks["threads"] = _fetch_threads
        if include_diff:
            tasks["diff"] = _fetch_diff
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = {k: pool.submit(fn) for k, fn in tasks.items()}
            return {k: fut.result() for k, fut in futures.items()}

    root = resolve_state_root(explicit=state_root)
    key = PRCacheKey(protocol=config.protocol, api_base=config.api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=root)
    gen_before = cache.current_generation(key)

    results: dict[str, Any] = {}
    status_from_cache = False
    if not force_refresh:
        status_rec = _daemon_cache_get(watch_request, key=key, entry_kind="status")
        if status_rec is not None and isinstance(status_rec.get("payload"), dict):
            status_from_cache = True
            results["status"] = _mark_cache_hit(
                status_rec["payload"],
                cached_at=status_rec.get("cached_at"),
                transport="watch-daemon-cache",
            )
            cached_head = _extract_head_sha(status_rec["payload"])
            cached_base = _extract_diff_base_key(status_rec["payload"])
            if include_checks:
                checks_rec = _daemon_cache_get(
                    watch_request,
                    key=key,
                    entry_kind="checks",
                    extra={"expected_head_sha": cached_head},
                )
                if checks_rec is not None and isinstance(checks_rec.get("payload"), dict):
                    results["checks"] = _mark_cache_hit(
                        checks_rec["payload"],
                        cached_at=checks_rec.get("cached_at"),
                        transport="watch-daemon-cache",
                    )
            if include_threads:
                threads_rec = _daemon_cache_get(
                    watch_request,
                    key=key,
                    entry_kind="threads",
                    extra={"expected_head_sha": cached_head, "allow_unbound": True},
                )
                if threads_rec is not None and isinstance(threads_rec.get("payload"), dict):
                    results["threads"] = _mark_cache_hit(
                        threads_rec["payload"],
                        cached_at=threads_rec.get("cached_at"),
                        transport="watch-daemon-cache",
                    )
            if include_diff:
                diff_hit = _lookup_cached_diff(
                    cache=cache,
                    watch_request=watch_request,
                    key=key,
                    head_sha=cached_head,
                    base_sha=cached_base,
                    paths=paths,
                )
                if diff_hit is not None:
                    results["diff"] = diff_hit

    prev_threads_payload: dict[str, Any] | None = None
    if include_threads and "threads" not in results:
        stale_rec = _daemon_cache_get(
            watch_request, key=key, entry_kind="threads", extra={"allow_stale": True},
        )
        if stale_rec is None:
            stale_rec = cache.get_facet(key, "threads", allow_stale=True)
        if stale_rec is not None and isinstance(stale_rec.get("payload"), dict):
            prev_threads_payload = stale_rec["payload"]

    # When status is a cache miss and a prior immutable diff exists for this PR
    # (e.g. after mutable invalidation), run status/checks/threads concurrently
    # and check the diff cache as soon as status returns before downloading diff.
    defer_diff = (
        include_diff
        and "diff" not in results
        and "status" not in results
        and not force_refresh
        and cache.has_cached_diff(key)
    )

    immediate_tasks: dict[str, Any] = {}
    if "status" not in results:
        immediate_tasks["status"] = _fetch_status
    if include_checks and "checks" not in results:
        immediate_tasks["checks"] = _fetch_checks
    if include_threads and "threads" not in results:
        immediate_tasks["threads"] = _fetch_threads
    if include_diff and "diff" not in results and not defer_diff:
        immediate_tasks["diff"] = _fetch_diff

    fetched: dict[str, Any] = {}
    if immediate_tasks:
        workers = len(immediate_tasks) + (1 if defer_diff else 0)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {k: pool.submit(fn) for k, fn in immediate_tasks.items()}
            if defer_diff:
                status_fresh = futures["status"].result()
                fetched["status"] = status_fresh
                results["status"] = status_fresh
                if isinstance(status_fresh, dict):
                    diff_hit = _lookup_cached_diff(
                        cache=cache,
                        watch_request=watch_request,
                        key=key,
                        head_sha=_extract_head_sha(status_fresh),
                        base_sha=_extract_diff_base_key(status_fresh),
                        paths=paths,
                    )
                    if diff_hit is not None:
                        results["diff"] = diff_hit
                if "diff" not in results:
                    futures["diff"] = pool.submit(_fetch_diff)
            for k, fut in futures.items():
                if k in results:
                    continue
                val = fut.result()
                fetched[k] = val
                results[k] = val

    raw_status = results.get("status")
    status_payload: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    status_head = _extract_head_sha(status_payload)
    status_diff_base = _extract_diff_base_key(status_payload)

    raw_checks = results.get("checks")
    checks_head = _extract_head_sha(raw_checks) if isinstance(raw_checks, dict) else ""
    raw_diff = results.get("diff")
    diff_head = _extract_head_sha(raw_diff) if isinstance(raw_diff, dict) else ""
    if (
        status_from_cache
        and status_head
        and (
            (checks_head and checks_head.casefold() != status_head.casefold())
            or (diff_head and diff_head.casefold() != status_head.casefold())
        )
    ):
        # Cached status lagged behind a newer revision observed in checks/diff:
        # perform one bounded refresh of status and reselect mismatched revision-bound sections.
        refreshed_status = _fetch_status()
        fetched["status"] = refreshed_status
        results["status"] = refreshed_status
        status_payload = refreshed_status if isinstance(refreshed_status, dict) else {}
        status_head = _extract_head_sha(status_payload)
        status_diff_base = _extract_diff_base_key(status_payload)
        reconcile_tasks: dict[str, Any] = {}
        if status_head:
            if include_checks and (not checks_head or checks_head.casefold() != status_head.casefold()):
                chk_rec = _daemon_cache_get(
                    watch_request, key=key, entry_kind="checks",
                    extra={"expected_head_sha": status_head},
                )
                if chk_rec is not None and isinstance(chk_rec.get("payload"), dict):
                    results["checks"] = _mark_cache_hit(
                        chk_rec["payload"],
                        cached_at=chk_rec.get("cached_at"),
                        transport="watch-daemon-cache",
                    )
                    fetched.pop("checks", None)
                else:
                    reconcile_tasks["checks"] = _fetch_checks
            if include_diff and (not diff_head or diff_head.casefold() != status_head.casefold()):
                diff_hit = _lookup_cached_diff(
                    cache=cache, watch_request=watch_request, key=key,
                    head_sha=status_head, base_sha=status_diff_base, paths=paths,
                )
                if diff_hit is not None:
                    results["diff"] = diff_hit
                    fetched.pop("diff", None)
                else:
                    reconcile_tasks["diff"] = _fetch_diff
        if reconcile_tasks:
            with ThreadPoolExecutor(max_workers=len(reconcile_tasks)) as pool:
                rec_futures = {k: pool.submit(fn) for k, fn in reconcile_tasks.items()}
                for k, fut in rec_futures.items():
                    val = fut.result()
                    fetched[k] = val
                    results[k] = val

    if isinstance(fetched.get("status"), dict):
        _publish_bundle_facet(
            cache=cache,
            watch_request=watch_request,
            key=key,
            facet="status",
            payload=fetched["status"],
            fallback_head_sha=status_head,
            gen_before=gen_before,
        )
    if isinstance(fetched.get("checks"), dict):
        _publish_bundle_facet(
            cache=cache,
            watch_request=watch_request,
            key=key,
            facet="checks",
            payload=fetched["checks"],
            fallback_head_sha=status_head,
            gen_before=gen_before,
        )
    if isinstance(fetched.get("threads"), dict):
        fresh_threads = fetched["threads"]
        if prev_threads_payload is not None:
            fresh_threads = dict(fresh_threads)
            fresh_threads["incremental_delta"] = compute_threads_delta(prev_threads_payload, fresh_threads)
            results["threads"] = fresh_threads
        _publish_bundle_facet(
            cache=cache,
            watch_request=watch_request,
            key=key,
            facet="threads",
            payload=fresh_threads,
            fallback_head_sha="",
            gen_before=gen_before,
        )
    if isinstance(fetched.get("diff"), dict):
        fresh_diff = fetched["diff"]
        pinned_head = _extract_head_sha(fresh_diff)
        pinned_base = _extract_diff_base_key(fresh_diff) or status_diff_base
        if pinned_head:
            extra = {"head_sha": pinned_head, "base_sha": pinned_base, "paths": list(paths)}
            _daemon_cache_put(watch_request, key=key, entry_kind="diff", data=fresh_diff, extra=extra)
            cache.put_diff(key, fresh_diff, head_sha=pinned_head, base_sha=pinned_base, paths=paths)

    return results


def cached_read_checks_with_policies(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    token: ResolvedToken | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch raw checks through PR state cache and evaluate PR policies fresh."""
    from .policy_extensions import ensure_checks_policy_evaluated

    resolved_tok = token
    if resolved_tok is None:
        resolver = getattr(driver, "resolve_token", None)
        if callable(resolver):
            cand = resolver(config)
            if isinstance(cand, ResolvedToken):
                resolved_tok = cand
    raw_payload = cached_get_checks(
        driver,
        repo,
        number,
        config=config,
        watch_request=watch_request,
        state_root=state_root,
        token=resolved_tok,
        force_refresh=force_refresh,
    )
    return ensure_checks_policy_evaluated(
        raw_payload,
        config=config,
        driver=driver,
        repo=repo,
        number=number,
        token=resolved_tok,
    )


def cached_read_status_with_threads(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    want_threads: bool,
    resolve_threads: bool,
    force_refresh: bool,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Fetch PR status and optional threads with cache invalidation per resolved thread."""
    status = cached_get_status(
        driver, repo, number, config=config, watch_request=watch_request,
        state_root=state_root, force_refresh=force_refresh,
    )
    if want_threads:
        thread_data = cached_get_threads(
            driver, repo, number, config=config, watch_request=watch_request,
            state_root=state_root, force_refresh=force_refresh or resolve_threads,
        )
        status["threads"] = thread_data.get("threads", [])
        for key in (
            "issue_comments",
            "reviews",
            "threads_truncated",
            "issue_comments_truncated",
            "reviews_truncated",
        ):
            if key in thread_data:
                status[key] = thread_data[key]
        if resolve_threads:
            resolved_ids: list[str] = []
            for thread in status["threads"]:
                if isinstance(thread, dict) and not thread.get("is_resolved") and thread.get("id"):
                    tid = str(thread["id"])
                    driver.set_thread_resolved(repo, number, tid, resolved=True, config=config)
                    invalidate_pr_state_cache(
                        repo, number, config=config, watch_request=watch_request, state_root=state_root,
                    )
                    resolved_ids.append(tid)
            status["resolved_thread_ids"] = resolved_ids
    return status


__all__ = [
    "cached_get_bundle",
    "cached_get_checks",
    "cached_get_diff",
    "cached_get_file",
    "cached_get_status",
    "cached_get_threads",
    "cached_read_checks_with_policies",
    "cached_read_status_with_threads",
    "invalidate_pr_state_cache",
]
