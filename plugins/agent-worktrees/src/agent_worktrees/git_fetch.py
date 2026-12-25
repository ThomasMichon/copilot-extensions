"""Explicit fetch transport shared by ordinary and creation-scoped fetches."""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from .git_errors import GitError
from .git_acquisition_budget import NETWORK_HARD_TIMEOUT, NETWORK_SOFT_TIMEOUT, acquisition_budget
from .git_state_types import _GitHookOptions

_HEX_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CANNOT_LOCK_REF_RE = re.compile(r"cannot lock ref ['\"]([^'\"]+)['\"]", re.IGNORECASE)
_UNABLE_TO_CREATE_LOCK_RE = re.compile(
    r"Unable to create ['\"]([^'\"]+\.lock)['\"]",
    re.IGNORECASE,
)


class _CompletionOptions(TypedDict, total=False):
    kill_tree: bool


@dataclass(frozen=True)
class RefLockInfo:
    """Structured metadata for a Git ref-lock failure."""

    ref: str = ""
    path: str = ""
    age_seconds: float | None = None
    exists: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "path": self.path,
            "age_seconds": round(self.age_seconds, 1) if self.age_seconds is not None else None,
            "exists": self.exists,
        }


@dataclass(frozen=True)
class ResolvedUpstreamFetch:
    """Result of fetching upstream or falling back to verified ``FETCH_HEAD``."""

    upstream_ref: str
    used_fetch_head: bool
    warning: str = ""
    error: str = ""
    ref_lock: RefLockInfo | None = None


def is_ref_lock_error(exc: GitError) -> bool:
    """Return True when *exc* indicates Git could not lock a ref or create a ``.lock`` file."""
    lower = (exc.stderr or "").lower()
    if "cannot lock ref" in lower:
        return True
    return "unable to create" in lower and ".lock" in lower and "file exists" in lower


def format_lock_age(age_seconds: float) -> str:
    """Format a non-negative lock file age in seconds for diagnostics."""
    total = max(0, int(age_seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, seconds = divmod(total, 60)
        return f"{minutes}m {seconds}s"
    if total < 86400:
        hours, rem = divmod(total, 3600)
        return f"{hours}h {rem // 60}m"
    days, rem = divmod(total, 86400)
    return f"{days}d {rem // 3600}h"


def _resolve_git_path(flag: str, *, cwd: str | Path, isolated_repository: bool = False) -> Path | None:
    from . import git_ops

    try:
        result = git_ops.git(
            "rev-parse", flag, cwd=cwd, check=False, timeout=5,
            isolated_repository=isolated_repository,
        )
    except (subprocess.TimeoutExpired, TimeoutError, OSError):
        return None
    raw = (result.stdout or "").strip() if result.returncode == 0 else ""
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (Path(cwd) / candidate).resolve()
    return candidate


def _safe_under(root: Path, relative: str) -> Path | None:
    try:
        resolved_root = root.resolve()
        candidate = (resolved_root / relative).resolve()
        candidate.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    return candidate


def inspect_ref_lock(
    exc: GitError,
    *,
    cwd: str | Path,
    remote: str = "",
    branch: str = "",
) -> RefLockInfo:
    """Extract ref name, lock file path, and on-disk age for a Git ref-lock failure."""
    stderr = exc.stderr or ""
    ref_match = _CANNOT_LOCK_REF_RE.search(stderr)
    ref = ref_match.group(1) if ref_match else (
        f"refs/remotes/{remote}/{branch}" if remote and branch else ""
    )
    path_match = _UNABLE_TO_CREATE_LOCK_RE.search(stderr)
    candidates: list[Path] = []
    common_dir = _resolve_git_path("--git-common-dir", cwd=cwd)
    if common_dir is not None:
        if path_match:
            raw_path = Path(path_match.group(1))
            resolved_candidate = raw_path if raw_path.is_absolute() else (Path(cwd) / raw_path)
            under = _safe_under(common_dir, str(resolved_candidate))
            if under is not None:
                candidates.append(under)
        if ref:
            under = _safe_under(common_dir, f"{ref}.lock")
            if under is not None:
                candidates.append(under)
        if remote and branch:
            under = _safe_under(common_dir, f"refs/remotes/{remote}/{branch}.lock")
            if under is not None:
                candidates.append(under)
        packed = _safe_under(common_dir, "packed-refs.lock")
        if packed is not None:
            candidates.append(packed)

    seen: set[str] = set()
    first_path = ""
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if not first_path:
            first_path = key
        try:
            st = candidate.stat()
        except OSError:
            continue
        age_seconds = max(0.0, time.time() - st.st_mtime)
        return RefLockInfo(ref=ref, path=key, age_seconds=age_seconds, exists=True)
    return RefLockInfo(ref=ref, path=first_path, age_seconds=None, exists=False)


def format_ref_lock_diagnostic(
    info: RefLockInfo,
    *,
    remote: str = "",
    branch: str = "",
    operation: str = "",
    fallback_error: str = "",
) -> str:
    """Build a structured, actionable diagnostic naming the stale lock path and age."""
    target_ref = info.ref or (f"refs/remotes/{remote}/{branch}" if remote and branch else "remote tracking ref")
    prefix = f"{operation}: cannot update '{target_ref}'" if operation else f"Cannot update '{target_ref}'"
    if info.path and info.exists and info.age_seconds is not None:
        lock_detail = f"stale lock file '{info.path}' (age {format_lock_age(info.age_seconds)})"
    elif info.path:
        lock_detail = f"lock file '{info.path}' (not currently present on disk)"
    else:
        lock_detail = "a Git ref lock file prevented updating the remote-tracking ref"
    parts = [f"{prefix} due to {lock_detail}."]
    if fallback_error:
        parts.append(f"FETCH_HEAD fallback also failed: {fallback_error}")
    parts.append(
        "Verify no live git process is running in the shared repository, "
        "then remove the stale .lock file and retry."
    )
    return " ".join(parts)


_TEMP_FETCH_REF_PREFIX = "refs/agent-worktrees/fetch-head/"


def _cleanup_temp_fetch_ref(
    temp_ref: str, *, cwd: str | Path, isolated_repository: bool = False,
) -> None:
    from . import git_ops

    try:
        deleted = git_ops.git(
            "update-ref", "-d", "--no-deref", temp_ref,
            cwd=cwd, check=False, timeout=5, isolated_repository=isolated_repository,
        )
        if deleted.returncode == 0:
            return
    except (subprocess.TimeoutExpired, TimeoutError, OSError):
        pass
    # When packed-refs.lock blocks update-ref -d (or it times out), remove only our own loose temp ref file.
    common_dir = _resolve_git_path(
        "--git-common-dir", cwd=cwd, isolated_repository=isolated_repository,
    )
    if common_dir is None:
        return
    loose = _safe_under(common_dir, temp_ref)
    if loose is None:
        return
    try:
        loose.unlink(missing_ok=True)
    except OSError:
        pass


def fetch_branch_head_sha(
    remote: str,
    branch: str,
    *,
    cwd: str | Path,
    timeout: float | None = NETWORK_HARD_TIMEOUT,
    isolated_repository: bool = False,
    no_hooks: bool = False,
) -> str:
    """Fetch *branch* from *remote* into an invocation-owned temporary ref outside ``refs/remotes/*``.

    Uses ``--no-tags --refmap=`` with an explicit per-invocation destination ref
    so neither a stale ``refs/remotes/<remote>/<branch>.lock`` nor a concurrent
    fetch overwriting ``FETCH_HEAD`` (even from another remote with the same
    branch name) can corrupt the resolved commit SHA. Cleans up the temporary
    ref before returning.
    """
    from . import git_ops

    clean_branch = branch.removeprefix("refs/heads/").strip()
    if not clean_branch:
        raise GitError(["git", "fetch", remote], 1, "cannot fetch branch head for an empty branch name")
    temp_ref = f"{_TEMP_FETCH_REF_PREFIX}{os.getpid()}-{secrets.token_hex(8)}"
    refspec = f"+refs/heads/{clean_branch}:{temp_ref}"
    try:
        _fetch_refspecs(
            remote,
            cwd=cwd,
            refspec=(refspec,),
            timeout=timeout,
            isolated_repository=isolated_repository,
            no_hooks=no_hooks,
            ignore_refmaps=True,
            no_tags=True,
        )
        verified = git_ops.git(
            "rev-parse", "--verify", "--end-of-options", f"{temp_ref}^{{commit}}",
            cwd=cwd, check=False, isolated_repository=isolated_repository,
        )
        resolved = (verified.stdout or "").strip() if verified.returncode == 0 else ""
        if not resolved or _HEX_SHA_RE.fullmatch(resolved) is None:
            raise GitError(
                ["git", "rev-parse", "--verify", f"{temp_ref}^{{commit}}"],
                verified.returncode or 1,
                f"fetched commit for '{remote}/{clean_branch}' could not be verified locally",
            )
        return resolved
    finally:
        _cleanup_temp_fetch_ref(temp_ref, cwd=cwd, isolated_repository=isolated_repository)


def fetch_upstream_or_fetch_head(
    remote: str,
    branch: str,
    *,
    fetch_cwd: str | Path,
    fallback_cwd: str | Path | None = None,
    upstream: str,
    operation: str,
) -> ResolvedUpstreamFetch:
    """Fetch *remote*, falling back to verified ``FETCH_HEAD`` only on ref-lock failures.

    Never silently falls back to a stale local ``refs/remotes/<remote>/<branch>``
    ref: if the normal fetch fails for a non-lock reason or the ``FETCH_HEAD``
    fallback also fails, returns an error so callers fail closed.
    """
    from . import git_ops

    try:
        git_ops.fetch(remote, cwd=fetch_cwd)
        return ResolvedUpstreamFetch(upstream_ref=upstream, used_fetch_head=False)
    except GitError as exc:
        if not is_ref_lock_error(exc):
            return ResolvedUpstreamFetch(
                upstream_ref="",
                used_fetch_head=False,
                error=(
                    f"{operation}: failed to fetch from '{remote}': {exc}. "
                    f"Refusing to proceed against a possibly stale '{upstream}' ref."
                ),
            )
        lock_info = inspect_ref_lock(exc, cwd=fetch_cwd, remote=remote, branch=branch)
        target_cwd = fallback_cwd if fallback_cwd is not None else fetch_cwd
        try:
            sha = fetch_branch_head_sha(remote, branch, cwd=target_cwd)
        except GitError as fallback_exc:
            return ResolvedUpstreamFetch(
                upstream_ref="",
                used_fetch_head=False,
                error=format_ref_lock_diagnostic(
                    lock_info,
                    remote=remote,
                    branch=branch,
                    operation=operation,
                    fallback_error=str(fallback_exc),
                ),
                ref_lock=lock_info,
            )
        lock_msg = format_ref_lock_diagnostic(
            lock_info,
            remote=remote,
            branch=branch,
            operation=operation,
        )
        return ResolvedUpstreamFetch(
            upstream_ref=sha,
            used_fetch_head=True,
            warning=(
                f"{lock_msg} Proceeding against verified FETCH_HEAD commit "
                f"{sha[:12]} for '{remote}/{branch}'."
            ),
            ref_lock=lock_info,
        )


def _fetch_refspecs(
    remote: str, *, cwd: str | Path, refspec: tuple[str, ...],
    timeout: float | None = NETWORK_HARD_TIMEOUT,
    isolated_repository: bool = False, no_hooks: bool = False,
    ignore_refmaps: bool = False, no_tags: bool = False,
) -> None:
    from . import git_ops, tracking_write

    refmap = ["--refmap="] if refspec and ignore_refmaps else []
    tag_args = ["--no-tags"] if no_tags else []
    hook_options: _GitHookOptions = {"no_hooks": True} if no_hooks else {}
    hard_timeout: float | None = NETWORK_HARD_TIMEOUT if timeout is None else min(timeout, NETWORK_HARD_TIMEOUT)
    if tracking_write.foreground_completion_active() and timeout is None:
        hard_timeout = None
    completion_options: _CompletionOptions = {"kill_tree": True} if hard_timeout is None else {}
    started = time.monotonic()
    try:
        with acquisition_budget(started + hard_timeout) if hard_timeout is not None else nullcontext():
            git_ops.git(
                *git_ops._auth_config_args(remote, cwd=cwd), "fetch", remote, "--progress",
                *tag_args, *refmap, *refspec,
                cwd=cwd, timeout=hard_timeout,
                soft_timeout=NETWORK_SOFT_TIMEOUT if hard_timeout is not None else None,
                **completion_options,
                isolated_repository=isolated_repository,
                auth_acquisition=True, **hook_options,
            )
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        elapsed = exc.timeout if isinstance(exc, subprocess.TimeoutExpired) else time.monotonic() - started
        raise GitError(
            ["git", "fetch", remote, "--progress", *tag_args, *refmap, *refspec], 124,
            f"fetch from '{remote}' timed out after {elapsed:g}s "
            "(hard timeout; output does not renew the absolute deadline)",
        ) from exc
