"""Git subprocess helper and worktree state classification.

The main wrapper and early anchor probe share explicit-aware Git discovery.
:func:`git` provides consistent error handling, explicit cwd and readable output.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast, overload
from plugin_resolve.git import resolve_git


from . import env_scrub, git_acquisition_budget, git_classification_memo, git_tree_diff, push_timeout
from .git_process import (
    ProcessRunner as _ProcessRunner, TextRunner as _TextRunner,
    execute as _execute_git, current_branch as _probe_current_branch,
)
from .checkout_data import preservation_reason
from .git_repository_environment import (
    _NO_HOOKS_PATH as _NO_HOOKS_PATH,
    _REPOSITORY_CONTEXT_ENV as _REPOSITORY_CONTEXT_ENV,
    repository_identity_env as repository_identity_env,
    credential_config_scoped,
    identity_scoped,
)
from .git_errors import GitError as GitError, _redact_args as _redact_args
from .git_fetch import _fetch_refspecs as _fetch_refspecs
from .git_state_types import (
    _GitProbeOptions,
    _GitStateFields,
    FastForwardResult as FastForwardResult,
    WorktreeBaseResult as WorktreeBaseResult,
    WorktreeState as WorktreeState,
    WorktreeStateInfo as WorktreeStateInfo,
)
from .repos_registry_reader import RepositoryResolutionError
from .github_credentials import (
    AccountCredentialError as AccountCredentialError,
    GitAuthArgs, account_selection,
    gh_token_for_target as gh_token_for_target,
)

log = logging.getLogger("agent-worktrees")

# --- Path helpers -----------------------------------------------------------

def _normalize_wt_path(p: str) -> str:
    """Normalize a worktree path for comparison (case-insensitive on Windows)."""
    p = str(Path(p).resolve()).rstrip("/\\")
    if sys.platform == "win32":
        return p.lower()
    return p


def is_cwd_inside(worktree_path: str) -> bool:
    """Return True if the current working directory is inside *worktree_path*."""
    cwd = _normalize_wt_path(os.getcwd())
    wt = _normalize_wt_path(worktree_path)
    return cwd == wt or cwd.startswith(wt + os.sep)


def _resolve_to_anchor_uncached(repo_path: Path) -> Path:
    def _probe(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        from agent_procutil import no_window_kwargs
        env = repository_identity_env()
        return subprocess.run(
            [resolve_git(env=env), "-C", str(cwd), *args], capture_output=True, text=True, timeout=5,
            env=env, **no_window_kwargs(),
        )
    git_path = repo_path / ".git"
    if git_path.is_dir():
        return repo_path
    if git_path.is_file():
        try:
            r = _probe(repo_path, "rev-parse", "--git-common-dir")
            if r.returncode == 0:
                common = Path(r.stdout.strip())
                common = common if common.is_absolute() else (repo_path / common).resolve()
                anchor = common.parent
                if (anchor / ".git").is_dir():
                    return anchor
                bare = _probe(common, "--git-dir", str(common), "rev-parse", "--is-bare-repository")
                if bare.returncode == 0 and bare.stdout.strip() == "true":
                    return common
        except Exception:
            pass
    return repo_path


def resolve_to_anchor(repo_path: Path) -> Path:
    """Resolve a git worktree path back to its anchor (#7088); memoized inside config-cache scopes."""
    from .config_cache import memoize_in_scope
    return memoize_in_scope(_resolve_to_anchor_uncached, repo_path)


#: A hooks directory guaranteed to hold no hooks, used to disable a repo's
#: client-side guard hooks for trusted mechanical git ops (squash re-commit /
#: rebase -- NOT ``push()``, which must let a repo's real pre-push release
#: guard run -- #3561; see :func:`git` ``no_hooks``). Server-side branch
#: protection is unaffected. #3707.


@overload
def git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
    soft_timeout: float | None = None,
    no_hooks: bool = False,
    kill_tree: bool = False,
    isolated_repository: bool = False,
    auth_acquisition: bool = False,
    unattended: bool = False,
    input_data: None = None,
    observation_deadline: float | None = None,
    extra_config: tuple[tuple[str, str], ...] = (),
) -> subprocess.CompletedProcess[str]: ...


@overload
def git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
    soft_timeout: float | None = None,
    no_hooks: bool = False,
    kill_tree: bool = False,
    isolated_repository: bool = False,
    auth_acquisition: bool = False,
    unattended: bool = False,
    input_data: bytes,
    observation_deadline: float | None = None,
    extra_config: tuple[tuple[str, str], ...] = (),
) -> subprocess.CompletedProcess[bytes]: ...


@overload
def git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
    soft_timeout: float | None = None,
    no_hooks: bool = False,
    kill_tree: bool = False,
    isolated_repository: bool = False,
    auth_acquisition: bool = False,
    unattended: bool = False,
    input_data: bytes | None,
    observation_deadline: float | None = None,
    extra_config: tuple[tuple[str, str], ...] = (),
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]: ...


def git(
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    capture: bool = True,
    timeout: float | None = None,
    soft_timeout: float | None = None,
    no_hooks: bool = False,
    kill_tree: bool = False,
    isolated_repository: bool = False,
    auth_acquisition: bool = False,
    unattended: bool = False,
    input_data: bytes | None = None,
    observation_deadline: float | None = None,
    extra_config: tuple[tuple[str, str], ...] = (),
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run a git command with consistent error handling.

    Args:
        *args: Git subcommand and arguments (without 'git' prefix).
        cwd: Working directory for the command.
        check: If True, raise GitError on non-zero exit.
        capture: If True, capture stdout and stderr.
        timeout: Optional subprocess bound; None preserves unbounded network ops.
            Inspection callers pass a bound to prevent stalled probes.
        soft_timeout: Warn after output inactivity without renewing the hard bound.
        observation_deadline: Optional absolute monotonic, cleanup-inclusive
            deadline for independently contained text observations; never persisted.
        no_hooks: If True, run with ``-c core.hooksPath=<empty>`` so a repo's client-side
            guard hooks cannot block/corrupt trusted plumbing that only re-arranges
            ALREADY-committed content (squash re-commit, rebase). **``push()`` never passes
            this** (#3561): a real pre-push release guard (e.g. ``check-changefile-presence.py``)
            must be allowed to block a non-compliant push (not ``--no-verify``; scopes the
            disable to internal git ops). #3707.
        kill_tree: If True (real timeout), kill the whole tree on a stall -- :mod:`push_timeout`.
        isolated_repository: Ignore inherited Git repo/config selectors; use cwd.
        auth_acquisition: Record update-auth use only after this acquisition child runs.
        unattended: No one is watching (background sweeps): never open a Git
            Credential Manager sign-in window, and kill the whole process tree on timeout.
        input_data: Captured binary stdin/output for plumbing protocols.
    Returns:
        CompletedProcess with text output, or bytes when input_data is supplied.
    """
    if observation_deadline is not None and not _windows_observation():
        raise push_timeout.ObservationUnavailable("bounded observation is Windows-only")
    prefix = (["-c", f"core.hooksPath={_NO_HOOKS_PATH}"] if no_hooks else []) + [a for k, v in extra_config for a in ("-c", f"{k}={v}")]
    env = (
        repository_identity_env(preserve_credentials=credential_config_scoped())
        if isolated_repository or identity_scoped() else os.environ.copy()
    )
    from .update_auth_context import repository_environment, run_acquisition
    env = repository_environment(env)
    env = env_scrub.scrub_python_runtime_env({**env, "GIT_TERMINAL_PROMPT": "0"})
    if unattended:
        from ._git_credential_route import NON_INTERACTIVE
        env.update(NON_INTERACTIVE)
        # A plain subprocess timeout kills only git.exe on Windows, orphaning
        # its remote and credential helpers; kill the whole tree instead.
        kill_tree = kill_tree or (capture and timeout is not None)
    cmd = [resolve_git(env=env, cwd=cwd), *git_acquisition_budget.git_prefix(args), *prefix, *args]

    def execute() -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        timeout = git_acquisition_budget.remaining_timeout(requested_timeout)
        from agent_procutil import no_window_kwargs
        return _execute_git(
            cmd, cwd=cwd, env=env, capture=capture, timeout=timeout,
            kill_tree=git_acquisition_budget.effective_kill_tree(kill_tree, capture=capture, timeout=timeout),
            input_data=input_data, observation_deadline=observation_deadline,
            run=cast(_ProcessRunner, subprocess.run),
            bounded_run=cast(_ProcessRunner, push_timeout.run_bounded),
            window_options=no_window_kwargs,
            soft_timeout=soft_timeout,
        )

    requested_timeout = timeout
    result = (
        cast(
            subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes],
            run_acquisition(execute, repository=True),
        )
        if auth_acquisition else execute()
    )
    if check and result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else result.stderr
        raise GitError(cmd, result.returncode, stderr.strip())
    return result


_DEFAULT_GIT = git


def refine_state_with_session(state: WorktreeState, turns: int) -> WorktreeState:
    """Layer the session-derived ``CONVO`` refinement onto a git ``state``.

    A clean, commit-less worktree (:attr:`WorktreeState.UNUSED`) whose session
    held conversation turns is not idle -- it is rendered as a distinct
    ``CONVO`` block rather than grey ``UNUSED``.  Centralized here so every
    surface that reports a worktree's *display* state -- the tmux status bar
    (``status-segment``) and the picker data contract
    (``list --json --classify``) -- draws from one vocabulary instead of each
    re-deriving the rule.

    Pure: performs no git or session I/O; ``turns`` is supplied by the caller
    (e.g. from :class:`sessions.SessionContext`).  Only ``UNUSED`` is refined;
    any other state is returned unchanged.
    """
    if state == WorktreeState.UNUSED and turns > 0:
        return WorktreeState.CONVO
    return state


def _rev_count(rangespec: str, *, cwd: str | Path) -> int:
    """Return ``git rev-list --count <rangespec>`` as an int (0 on failure)."""
    result = git("rev-list", "--count", rangespec, cwd=cwd, check=False)
    if result.returncode != 0:
        return 0
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 0


def can_fast_forward(info: WorktreeStateInfo) -> bool:
    """Return True when an already-classified worktree is fast-forward eligible.

    Eligible means: clean working tree, no local commits ahead of upstream,
    and strictly behind.  This is a cheap predicate over an existing
    :class:`WorktreeStateInfo` (no git calls); the freshness of ``behind``
    depends on whether the classification fetched first.
    """
    return info.dirty == 0 and info.ahead == 0 and info.behind > 0


def _get_current_branch_safe(
    cwd: str | Path, *, timeout: float | None = None, kill_tree: bool = False,
    observation_deadline: float | None = None,
) -> str | None:
    """Return the worktree's current branch, or None if detached/unreadable."""
    return _probe_current_branch(
        cwd, timeout=timeout, kill_tree=kill_tree, observation_deadline=observation_deadline,
        run=cast(_TextRunner, git), use_file_probe=git is _DEFAULT_GIT,
    )


def current_branch(
    cwd: str | Path, *, timeout: float | None = None, kill_tree: bool = False,
    observation_deadline: float | None = None,
) -> str | None:
    """Return the branch, retaining legacy unbounded defaults unless opted in."""
    if timeout is None and not kill_tree and observation_deadline is None:
        return _get_current_branch_safe(cwd)
    return _get_current_branch_safe(
        cwd, timeout=timeout, kill_tree=kill_tree,
        observation_deadline=observation_deadline,
    )


_CLASSIFY_GIT_TIMEOUT = 15.0


def _windows_observation() -> bool:
    return sys.platform == "win32"


def _observation_deadline(deadline: float | None = None) -> float:
    limit = time.monotonic() + _CLASSIFY_GIT_TIMEOUT
    return min(deadline, limit) if deadline is not None else limit


_observation_options = push_timeout._observation_options


def classify_worktree(
    worktree_path: str,
    branch: str,
    *,
    fetch: bool = False,
    remote: str = "origin",
    default_branch: str = "master",
    active_paths: set[str] | None = None,
    observation_deadline: float | None = None,
) -> WorktreeStateInfo:
    """Windows shares 15s D, including 5s cleanup; ACTIVE/GONE stay confirmed.
    Ordinary POSIX retains its legacy path; explicit bounded requests refuse.
    """
    if not _windows_observation():
        if observation_deadline is not None:
            raise push_timeout.ObservationUnavailable("bounded observation is Windows-only")
        from .git_observation_legacy import classify
        legacy_classify = cast(Callable[..., WorktreeStateInfo], classify)
        return legacy_classify(
            sys.modules[__name__], worktree_path, branch, fetch=fetch, remote=remote,
            default_branch=default_branch, active_paths=active_paths,
        )
    path = Path(worktree_path)
    if not path.exists() or not (path / ".git").exists():
        # A missing checkout (or one without .git) is GONE unless dehydrated.
        from .checkout_hydration_catalog import is_dehydrated_checkout
        held = is_dehydrated_checkout(path)
        return WorktreeStateInfo(state=WorktreeState.DEHYDRATED if held else WorktreeState.GONE)

    deadline = _observation_deadline(observation_deadline)
    norm = worktree_path.rstrip("/\\")
    active = active_paths is not None and any(
        norm.lower() == ap.lower() if sys.platform == "win32" else norm == ap
        for ap in active_paths
    )
    actual_branch, drift = None, False
    upstream = f"{remote}/{default_branch}"

    # The first probe and all subsequent probes share one cleanup-inclusive D.
    try:
        actual_branch = _get_current_branch_safe(path, **_observation_options(deadline))
        drift = bool(actual_branch and actual_branch != branch)
        if active:
            return WorktreeStateInfo(
                state=WorktreeState.ACTIVE, current_branch=actual_branch, branch_drift=drift,
            )
        return _classify_git_state(
            path, cast(str, actual_branch) if drift else branch, upstream,
            fetch=fetch, remote=remote, default_branch=default_branch,
            actual_branch=actual_branch, drift=drift,
            observation_deadline=deadline,
        )
    except (subprocess.TimeoutExpired, push_timeout.ObservationUnavailable) as error:
        log.warning(
            "classify_worktree: Git observation unavailable for %s: %s", path, error,
        )
        attempted = bool(getattr(error, "fetch_requested", False))
        return WorktreeStateInfo(
            state=WorktreeState.ACTIVE if active else WorktreeState.UNKNOWN,
            current_branch=actual_branch, branch_drift=drift,
            fetch_requested=attempted, fetch_failed=attempted,
        )


def _classify_git_state(
    path: Path,
    effective_branch: str,
    upstream: str,
    *,
    fetch: bool,
    remote: str,
    default_branch: str,
    actual_branch: str | None,
    drift: bool,
    observation_deadline: float | None = None,
) -> WorktreeStateInfo:
    """Git classification retaining one deadline and actual fetch-attempt state."""
    if observation_deadline is not None and not _windows_observation():
        raise push_timeout.ObservationUnavailable("bounded observation is Windows-only")
    deadline = _observation_deadline(observation_deadline) if _windows_observation() else None
    fetch_started = False
    fetch_attempted = False

    def _g(*args: str) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_started
        try:
            options: _GitProbeOptions = (
                cast(_GitProbeOptions, _observation_options(deadline)) if deadline is not None
                else {"timeout": push_timeout.capped_timeout(_CLASSIFY_GIT_TIMEOUT, cmd=("git", *args))}
            )
            result = git(*args, cwd=path, check=False, **options)
        except (subprocess.TimeoutExpired, push_timeout.ObservationUnavailable) as error:
            if args[0] == "fetch" and getattr(error, "observation_started", deadline is None):
                fetch_started = True
            setattr(error, "fetch_requested", fetch_started or fetch_attempted)
            raise
        if args[0] == "fetch":
            fetch_started = True
        return result

    # Offline classification may continue after a failed fetch, but it must
    # never masquerade as confirmed refreshed evidence for cleanup.
    fetch_failed = False
    if fetch:
        wait_deadline = deadline - push_timeout.OBSERVATION_CLEANUP_SECONDS if deadline is not None else None
        outcome = git_classification_memo.run_scoped_fetch(
            path, remote, default_branch,
            run_fetch=lambda: _g("fetch", "--no-tags", remote, default_branch, "--quiet"),
            fetch_started=lambda: fetch_started,
            wait_deadline=wait_deadline, default_wait_timeout=_CLASSIFY_GIT_TIMEOUT,
        )
        fetch_attempted, fetch_failed = outcome.shared_attempt, outcome.fetch_failed
        if outcome.wait_expired and wait_deadline is not None and time.monotonic() >= wait_deadline:
            err = push_timeout.ObservationUnavailable("timed out waiting for in-flight git fetch")
            setattr(err, "fetch_requested", True)
            raise err

    # Dirty check
    result = _g("status", "--porcelain")
    dirty_lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    dirty_count = len(dirty_lines)
    fields: _GitStateFields = dict(
        current_branch=actual_branch, branch_drift=drift,
        fetch_requested=fetch, fetch_failed=fetch_failed,
    )

    # Branch-level probes depend only on refs the memo key reads from files,
    # so an idle worktree reuses its last settled answer with zero spawns. A
    # failed dirty check is not evidence of a clean, readable repository.
    memo_key = git_classification_memo.key(path, effective_branch, upstream, dirty_count > 0)
    memo_key = memo_key if result.returncode == 0 else None
    cached = git_classification_memo.lookup(memo_key, dirty=dirty_count, **fields)
    if cached is not None:
        return cached
    reusable = result.returncode == 0

    cherry_timed_out = patch_id_only = False

    def _probe(*args: str, timeout_cap: float | None = None) -> subprocess.CompletedProcess[str]:
        nonlocal reusable, cherry_timed_out, patch_id_only
        try:
            if timeout_cap is None:
                probe = _g(*args)
            else:
                opts: _GitProbeOptions = (
                    cast(_GitProbeOptions, _observation_options(deadline, cap=timeout_cap))
                    if deadline is not None else {"timeout": push_timeout.capped_timeout(min(_CLASSIFY_GIT_TIMEOUT, timeout_cap), cmd=("git", *args))}
                )
                probe = git(*args, cwd=path, check=False, **opts)
        except subprocess.TimeoutExpired:
            if args and args[0] == "cherry" and timeout_cap is not None:
                cherry_timed_out = True
                git_classification_memo.note_cherry_timeout(memo_key)
            else:
                reusable = False
            raise
        if not git_classification_memo.reusable(args, probe):
            patch_id_only, reusable = (True, reusable) if (probe.returncode == 0 and args and args[0] == "cherry") else (patch_id_only, False)
        return probe

    from . import display_observation_memo
    skip_cherry = display_observation_memo.active() and git_classification_memo.cherry_backed_off(memo_key)
    info = _classify_branch(_probe, path, effective_branch, upstream, dirty_count, fields, skip_cherry=skip_cherry)
    cherry_provisional = cherry_timed_out or skip_cherry or patch_id_only
    git_classification_memo.store(
        memo_key, info, reusable=reusable and not cherry_provisional,
        provisional_ttl=git_classification_memo.CHERRY_BACKOFF_SECONDS if (cherry_provisional and reusable) else None,
    )
    return info


_CHERRY_MAX_BEHIND, _FAR_BEHIND_CHERRY_TIMEOUT = 500, 1.0


def _classify_branch(
    _g: Callable[..., subprocess.CompletedProcess[str]], path: Path, effective_branch: str,
    upstream: str, dirty_count: int, fields: _GitStateFields, *, skip_cherry: bool = False,
) -> WorktreeStateInfo:
    """Branch-level classification after the dirty check (memoizable)."""
    # Ahead / behind in one spawn.  A symmetric-difference count also lets us
    # defer merge-base: unrelated histories necessarily have commits on both
    # sides, while an all-ahead or all-behind pair already shares an ancestor.
    counts_r = _g(
        "rev-list", "--left-right", "--count",
        f"{effective_branch}...{upstream}",
    )
    counts_ok = counts_r.returncode == 0
    try:
        ahead_s, behind_s = counts_r.stdout.split()
        ahead = int(ahead_s) if counts_ok else 0
        behind = int(behind_s) if counts_ok else 0
    except (AttributeError, TypeError, ValueError):
        counts_ok = False
        ahead = behind = 0

    merge_base: str | None = None

    def _merge_base() -> str | None:
        nonlocal merge_base
        if merge_base is None:
            mb = _g("merge-base", upstream, effective_branch)
            if mb.returncode != 0:
                return None
            merge_base = mb.stdout.strip()
        return merge_base

    if (not counts_ok or (ahead > 0 and behind > 0)) and _merge_base() is None:
        return WorktreeStateInfo(state=WorktreeState.ORPHAN, dirty=dirty_count, **fields)
    if not counts_ok:
        return WorktreeStateInfo(state=WorktreeState.UNKNOWN, dirty=dirty_count, **fields)
    title = ""
    if ahead > 0:
        title_r = _g("--no-pager", "log", "-1", "--format=%s", effective_branch)
        if title_r.returncode == 0:
            title = title_r.stdout.strip()
            if len(title) > 60:
                title = title[:57] + "..."

    if dirty_count > 0:
        return WorktreeStateInfo(state=WorktreeState.DIRTY, ahead=ahead, behind=behind, dirty=dirty_count, title=title, **fields)

    if ahead == 0:
        reflog = _g("--no-pager", "reflog", "show", effective_branch, "--format=%gs")
        has_commits = any(ln.startswith("commit") for ln in (reflog.stdout or "").splitlines())
        return WorktreeStateInfo(
            state=WorktreeState.COMPLETED if has_commits else WorktreeState.UNUSED,
            ahead=0, behind=behind, title="", **fields,
        )

    # Check patch-id equivalence; bound far-behind scans so stale branches fall
    # through to O(changed-files) tree comparison instead of timing out UNKNOWN.
    cherry_r = None
    if not skip_cherry:
        try:
            cherry_r = _g("cherry", upstream, effective_branch, **(
                {"timeout_cap": _FAR_BEHIND_CHERRY_TIMEOUT} if behind > _CHERRY_MAX_BEHIND else {}
            ))
        except subprocess.TimeoutExpired:
            cherry_r = None
    if cherry_r is not None and cherry_r.returncode == 0 and cherry_r.stdout.strip() and not any(
        ln.startswith("+") for ln in cherry_r.stdout.splitlines()
    ):
        return WorktreeStateInfo(state=WorktreeState.COMPLETED, ahead=ahead, behind=behind, title=title, **fields)

    # Fallback: direct blob comparison for cases git-cherry can't match
    # (e.g. content arrived on upstream via a different patch shape).
    merge_base = _merge_base()
    if merge_base is None:
        return WorktreeStateInfo(state=WorktreeState.ORPHAN, dirty=dirty_count, **fields)
    try:
        branch_changes = git_tree_diff.read(_g, merge_base, effective_branch)
        if not branch_changes:
            return WorktreeStateInfo(state=WorktreeState.UNUSED, ahead=ahead, behind=behind, title=title, **fields)
        upstream_objects = git_tree_diff.read_objects(_g, upstream, branch_changes)
    except git_tree_diff.TreeDiffError as exc:
        log.warning("classify_worktree: tree comparison failed for %s: %s", path, exc)
        return WorktreeStateInfo(state=WorktreeState.UNKNOWN, ahead=ahead, behind=behind, title=title, **fields)

    # Upstream-only changes do not make this branch WIP. Compare object IDs
    # only on paths changed by the branch, without two Git children per path.
    has_unmerged = any(
        upstream_objects.get(file, "0" * len(after)) != after
        for file, (_before, after) in branch_changes.items()
    )
    return WorktreeStateInfo(
        state=WorktreeState.WIP if has_unmerged else WorktreeState.COMPLETED,
        ahead=ahead, behind=behind, title=title,
        **fields,
    )


# --- High-level git operations for finalization ---


def has_remote(remote: str, *, cwd: str | Path) -> bool:
    """Return True if *remote* is configured in the repo."""
    kw: dict[str, Any] = {"timeout": push_timeout.capped_timeout(_CLASSIFY_GIT_TIMEOUT, cmd=("git", "remote"))} if push_timeout.probe_deadline() is not None else {}
    result = git("remote", cwd=cwd, check=False, **kw)
    if result.returncode != 0:
        return False
    return remote in (result.stdout or "").split()


def remote_url(remote: str, *, cwd: str | Path) -> str | None:
    """Return *remote*'s configured fetch URL, or ``None`` if unset/absent."""
    result = git("remote", "get-url", remote, cwd=cwd, check=False)
    if result.returncode != 0:
        return None
    url = (result.stdout or "").strip()
    return url or None


def ensure_remote(name: str, url: str, *, cwd: str | Path) -> bool:
    """Idempotently point local remote *name* at *url* (add or repoint it).

    The role-aware fork-PR flow's remote-setup primitive: a repo's ``origin``
    stays the upstream fetch/rebase source of truth throughout, while a
    separate remote (conventionally ``fork``) is added/repointed to the
    caller's personal fork for the actual publish step. Never touches any
    OTHER remote. Returns ``True`` on success (added, repointed, or already
    correct), ``False`` on a git failure (never raises).
    """
    if has_remote(name, cwd=cwd):
        if remote_url(name, cwd=cwd) == url:
            return True
        result = git("remote", "set-url", name, url, cwd=cwd, check=False)
    else:
        result = git("remote", "add", name, url, cwd=cwd, check=False)
    return result.returncode == 0


#: Hard ceiling for network fetch, including quiet credential acquisition.
#: Its output-idle warning is separate from this non-renewable hard ceiling.
DEFAULT_FETCH_TIMEOUT = git_acquisition_budget.NETWORK_HARD_TIMEOUT


def fetch(
    remote: str, *, cwd: str | Path, timeout: float | None = DEFAULT_FETCH_TIMEOUT,
    isolated_repository: bool = False, no_hooks: bool = False, branch: str | None = None,
) -> None:
    """Fetch from a remote (auto-authenticating cross-account remotes; #29).

    Background output inactivity warns after 30 seconds; its hard ceiling is five minutes.
    Explicit shorter timeouts and enclosing acquisition budgets still apply.
    ``None`` retains the hard ceiling for background acquisition. Foreground
    creation explicitly selects ``None`` to wait for completion; numeric or
    enclosing budgets still apply.
    Foreground creation reports elapsed stage heartbeats during quiet fetches
    instead of requesting a stream-idle timer from the unbounded process owner.
    Hard expiry raises :class:`GitError` (returncode 124). ``branch`` refreshes
    its tracking ref independently of configured fetch mappings.
    """
    _fetch_branches(
        remote, cwd=cwd, branches=(branch,) if branch else (), timeout=timeout,
        isolated_repository=isolated_repository, no_hooks=no_hooks,
    )


def _fetch_branches(
    remote: str, *, cwd: str | Path, branches: tuple[str, ...],
    timeout: float | None = DEFAULT_FETCH_TIMEOUT,
    isolated_repository: bool = False, no_hooks: bool = False,
    tracking_remote: str | None = None,
) -> None:
    destination = remote if tracking_remote is None else tracking_remote
    _fetch_refspecs(
        remote, cwd=cwd,
        refspec=tuple(f"+refs/heads/{branch}:refs/remotes/{destination}/{branch}" for branch in branches),
        timeout=timeout, isolated_repository=isolated_repository, no_hooks=no_hooks,
    )


def rebase(onto: str, *, cwd: str | Path, after: str | None = None) -> bool:
    """Rebase the current branch, replaying only commits after ``after`` if set."""
    args = ("--onto", onto, after) if after else (onto,)
    result = git("rebase", *args, cwd=cwd, check=False, no_hooks=True)
    if result.returncode != 0:
        git("rebase", "--abort", cwd=cwd, check=False)
        return False
    return True


def checkout(branch: str, *, cwd: str | Path) -> None:
    """Checkout a branch."""
    git("checkout", branch, "--quiet", cwd=cwd)


def merge_ff(branch: str, *, cwd: str | Path) -> bool:
    """Fast-forward merge. Returns True on success."""
    result = git("merge", branch, "--ff-only", "--quiet", cwd=cwd, check=False)
    return result.returncode == 0


def fast_forward_worktree(
    worktree_path: str | Path,
    *,
    remote: str = "origin",
    default_branch: str = "master",
    do_fetch: bool = True,
) -> FastForwardResult:
    """Safely fast-forward a worktree's branch to its upstream default branch.

    Fast-forward *only*.  The branch is advanced to ``<remote>/<default_branch>``
    only when ALL of these hold:

    - the working tree is clean (no uncommitted changes),
    - the branch has zero commits ahead of upstream (no local work to lose),
    - the branch is strictly behind upstream.

    A dirty, ahead, diverged, or detached worktree is never touched -- this
    function never rebases, never creates a merge commit, and never discards
    local commits.  When ``do_fetch`` is True the remote is fetched first so
    the ahead/behind comparison and fast-forward target are against the
    freshest upstream; a fetch failure (e.g. offline) is non-fatal: it falls back to
    the already-known upstream ref and the result carries ``fetch_error``.
    """
    path = Path(worktree_path)
    if not path.exists() or not (path / ".git").exists():
        return FastForwardResult(updated=False, reason="gone")

    upstream = f"{remote}/{default_branch}"
    fetch_error: str | None = None
    if do_fetch and has_remote(remote, cwd=path):
        try:
            fetch(remote, cwd=path)
        except Exception as exc:
            # Offline or auth failure: compare against the local upstream ref, but report it.
            fetch_error = str(getattr(exc, "stderr", "") or exc).strip() or type(exc).__name__

    def _result(updated: bool, reason: str, **counts: int) -> FastForwardResult:
        return FastForwardResult(updated=updated, reason=reason, fetch_error=fetch_error, **counts)

    if not ref_exists(upstream, cwd=path):
        return _result(False, "no-upstream")
    if not is_clean(cwd=path):
        return _result(False, "dirty")

    branch = _get_current_branch_safe(path)
    if branch is None:
        return _result(False, "detached")

    mb = git("merge-base", upstream, branch, cwd=path, check=False)
    if mb.returncode != 0:
        return _result(False, "orphan")
    merge_base = mb.stdout.strip()

    ahead = _rev_count(f"{merge_base}..{branch}", cwd=path)
    behind = _rev_count(f"{branch}..{upstream}", cwd=path)

    if ahead > 0:
        return _result(False, "diverged" if behind > 0 else "ahead", ahead=ahead, behind=behind)
    if behind == 0:
        return _result(False, "up-to-date")

    if not merge_ff(upstream, cwd=path):
        return _result(False, "ff-failed", behind=behind)
    return _result(True, "updated", behind=behind)


def worktree_suffix(worktree_id: str) -> str:
    """The final dash-delimited token of a worktree id (its short hash).

    Worktree ids embed the authoring machine name and creation timestamp
    (e.g. ``example-host-20260917-125245-3a94``). This suffix is the only
    part safe to surface in content that may leave the machine (a commit
    message, a PR title, a branch name): callers that need a fallback label
    for an untitled worktree must use this instead of the raw ``worktree_id``,
    which would otherwise leak the machine name and timestamp into public
    repos.

    A worktree id with no dash has no trailing token to extract -- returning
    it verbatim would publish the whole (potentially identifying) id, so that
    case instead derives a short, deterministic, non-reversible digest.
    """
    if "-" in worktree_id:
        return worktree_id.rsplit("-", 1)[-1]
    return hashlib.sha256(worktree_id.encode("utf-8")).hexdigest()[:8]


def merge_squash(branch: str, worktree_id: str, *, cwd: str | Path) -> bool:
    """Squash merge with auto-commit. Returns True on success."""
    result = git("merge", branch, "--squash", "--quiet", cwd=cwd, check=False)
    if result.returncode != 0:
        return False
    # no_hooks: this is the plugin's own trusted landing commit of ALREADY-reviewed
    # worktree content into the anchor's default branch. It must not be blocked by
    # the client-side guard hooks (the anchor-commit / default-branch pre-commit
    # guard), which exist to stop *stray* human/agent commits -- not this
    # mechanical finalize step. Mirrors the sibling squash path + rebase/push.
    # The commit message uses only the worktree's short suffix, never the raw
    # worktree_id -- which embeds the authoring machine name and timestamp and
    # must not leak into a commit that can land on a public default branch.
    commit_r = git(
        "commit", "--no-edit", "-m", f"squash: merge worktree {worktree_suffix(worktree_id)}",
        cwd=cwd, check=False, no_hooks=True,
    )
    return commit_r.returncode == 0


@dataclass
class PushResult:
    """Outcome of :func:`push` -- truthy on success, but also carrying git's
    stderr/stdout and a retry classification so callers can surface the *real*
    reason a push failed instead of a generic "rejected".

    Both streams matter: git's OWN protocol messages (``! [rejected] ...``,
    ``error: failed to push some refs ...``) land on stderr, but a pre-push
    hook's own check output is whatever THAT hook script wrote to -- many
    (a plain ``print()``/``echo`` in a lint/contract check) write to stdout,
    not stderr. Surfacing only ``stderr`` silently dropped exactly that
    detail: a caller saw a bare "failed to push some refs" with no hint
    which check failed, even though the hook had already printed the
    specific ``[FAIL] ...`` reason to stdout (confirmed live: a
    module-size-cap violation's full detail was invisible this way across
    six retries).

    ``__bool__`` returns ``ok`` so every existing ``if git_ops.push(...)`` /
    ``pushed = git_ops.push(...)`` call keeps working unchanged.
    """

    ok: bool
    stderr: str = ""
    stdout: str = ""
    rebase_base_sha: str = ""
    published_head_sha: str = ""
    head_repo: str = ""
    head_identity: str = ""

    def __bool__(self) -> bool:
        return self.ok

    @property
    def retryable(self) -> bool:
        """True only when the failure is a **non-fast-forward race** (the remote
        advanced) -- the one case a fetch + rebase + re-push actually fixes.

        Everything else recurs identically on retry and must surface at once: a
        **pre-push hook decline** (e.g. a repo's version-consistency / lint
        gate), an **auth / permission** error (403, multi-account token
        mismatch), or a **protected-branch** block. Classified from git's
        stderr; an empty/unknown stderr is treated as non-retryable so a mystery
        failure is shown rather than silently retried 3x.
        """
        if self.ok:
            return False
        s = self.stderr.lower()
        return (
            "non-fast-forward" in s
            or "fetch first" in s
            or "stale info" in s
            or "tip of your current branch is behind" in s
            or "the remote contains work that you do" in s
        )

    @property
    def failure_detail(self) -> str:
        """Render both streams for a failed push's error message.

        Never just ``stderr``: git's own protocol messages (``error: failed
        to push some refs ...``) land on stderr, but a pre-push hook's own
        check output is whatever THAT hook script wrote to -- many (a plain
        ``print()``/``echo`` in a lint/contract check) write to stdout, not
        stderr. Surfacing only stderr silently dropped exactly that detail: a
        caller saw a bare "failed to push some refs" with no hint which check
        failed or why, even though the hook had already printed the specific
        reason -- confirmed live, a module-size-cap violation's full
        ``[FAIL] ...`` detail was invisible this way across six retries.
        Empty string when both streams are empty (nothing to add).
        """
        parts = []
        if self.stdout and self.stdout.strip():
            parts.append(f"git (stdout): {self.stdout.strip()}")
        if self.stderr and self.stderr.strip():
            parts.append(f"git (stderr): {self.stderr.strip()}")
        return ("\n" + "\n".join(parts)) if parts else ""

def is_commit_ancestor(ancestor: str, descendant: str, *, cwd: str | Path) -> bool:
    """Strict object ancestry, unlike the content-equivalent merge predicate."""
    return git("--no-replace-objects", "merge-base", "--is-ancestor", ancestor, descendant, cwd=cwd, check=False, isolated_repository=True).returncode == 0


def push(
    remote: str,
    branch: str,
    *,
    cwd: str | Path,
    force_with_lease: bool = False,
    force_with_lease_expect: str | None = None,
    force: bool = False,
    allow_history_rewrite: bool = False,
    timeout: float | None = push_timeout.DEFAULT_PUSH_TIMEOUT,
) -> PushResult:
    """Push a branch to remote. Returns a :class:`PushResult` (truthy on success).

    Auto-authenticates without persisting tokens (#29). The explicit old-object lease is
    ancestor-checked unless the owned-PR publisher explicitly authorizes a rewrite.
    Failures retain both streams and retryability (#993). A timeout kills the process tree.
    Unlike ``rebase``, this is NEVER given ``no_hooks=True`` (#3561): a real pre-push release guard
    must be allowed to block a push. Worktree callers wrap this with ``hooks.allow_pr_push()``.
    """
    from . import git_push_transport
    if error := git_push_transport.validate_force_push(
        branch, allow_history_rewrite=allow_history_rewrite,
        force_with_lease=force_with_lease, force_with_lease_expect=force_with_lease_expect, force=force,
    ):
        return PushResult(ok=False, stderr=error)
    if force_with_lease_expect and not allow_history_rewrite and not is_commit_ancestor(
        force_with_lease_expect, branch.split(":", 1)[0] if ":" in branch else branch, cwd=cwd):
        return PushResult(ok=False, stderr=f"Refusing: {force_with_lease_expect} not an ancestor.")
    return git_push_transport.push(
        remote, branch, cwd=cwd, force_with_lease=force_with_lease,
        force_with_lease_expect=force_with_lease_expect, force=force, timeout=timeout,
    )


# --- Cross-account authentication (#29) -------------------------------------
#
# push-changes / finalize run plain git push/fetch against ``origin``. When the
# repo is owned by a *different* GitHub account than the active ``gh`` account
# (e.g. a personal-account-owned repo while the active account is a work
# account), a plain push 403s. We resolve the owner from the remote URL and, if
# a ``gh`` account for that owner is authenticated, inject its token as a
# one-shot HTTP auth header -- never writing the token to ``.git/config``.
#
# An unconfigured org-owner hint may retain default Git behavior. An explicit
# repository account or account map must never fall back to another identity.

def _remote_url(remote: str, *, cwd: str | Path) -> str | None:
    """Return the configured URL for *remote*, or None."""
    result = git("remote", "get-url", remote, cwd=cwd, check=False, isolated_repository=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def resolve_remote_name(remote_or_url: str, *, cwd: str | Path) -> str:
    """Resolve a configured remote name from either its name or registry URL."""
    result = git("remote", cwd=cwd, check=False)
    if result.returncode != 0:
        return remote_or_url or "origin"
    names = [name.strip() for name in result.stdout.splitlines() if name.strip()]
    if remote_or_url in names:
        return remote_or_url
    expected = remote_or_url.rstrip("/")
    if expected:
        for name in names:
            actual = (_remote_url(name, cwd=cwd) or "").rstrip("/")
            if actual == expected:
                return name
    if "origin" in names:
        return "origin"
    return names[0] if names else (remote_or_url or "origin")


def _parse_github_owner(url: str) -> str | None:
    """Extract the owner from a github.com remote URL (https or ssh form).

    Delegates to :func:`repos.github_owner`, whose host matching is
    boundary-aware (the host must actually *be* ``github.com``, not merely
    contain that substring) -- this function decides which host a minted
    token gets sent to (see :func:`_auth_config_args_for_url`), so a
    lookalike host such as ``evilgithub.com`` must never match.
    """
    if not url:
        return None
    from . import repos
    return repos.github_owner(url)


def slug_from_url(url: str | None) -> str | None:
    """Parse the hosting repo slug from a remote *URL*, or None.

    The provider-correct repo identifier -- GitHub ``owner/name`` or Azure
    DevOps ``project/repo``. The pure URL-parsing core of :func:`remote_slug`
    (which resolves a remote *name* to its URL first). Parses the last two path
    components (dropping a trailing ``.git``), so it works for both https and
    ssh forms and for self-hosted hosts with a path prefix, e.g.:

        https://host/gitea/example-user/test-chamber.git -> example-user/test-chamber
        git@github.com:owner/repo.git                -> owner/repo
        https://{org}.visualstudio.com/{proj}/_git/{repo} -> {proj}/{repo}

    This is the value a PR provider needs (the API is keyed on the provider
    repo slug), as opposed to the local project name. Accepts a URL string
    (callers that have only a remote *name* should use :func:`remote_slug`).
    """
    if not url:
        return None
    s = url.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    s = s.rstrip("/")
    # Normalize scp-like ssh (git@host:owner/repo) by splitting on ':' too.
    parts = [p for p in re.split(r"[/:]", s) if p]
    if len(parts) < 2:
        return None
    # Azure DevOps https remotes carry a ``_git`` segment:
    #   https://{org}.visualstudio.com/{project}/_git/{repo}
    #   https://dev.azure.com/{org}/{project}/_git/{repo}
    # The provider API is keyed on ``{project}/{repo}`` -- the segment before
    # ``_git`` is the project, the one after is the repo. (ADO ssh remotes use
    # ``v3/{org}/{project}/{repo}`` with no ``_git`` and resolve fine below.)
    if "_git" in parts:
        gi = parts.index("_git")
        if 0 < gi < len(parts) - 1:
            return f"{parts[gi - 1]}/{parts[gi + 1]}"
    return f"{parts[-2]}/{parts[-1]}"


def remote_slug(remote: str, *, cwd: str | Path) -> str | None:
    """Return the hosting repo slug for the remote *named* ``remote``.

    The provider-correct repo identifier (GitHub ``owner/name`` or Azure DevOps
    ``project/repo``). Resolves the remote name (e.g. ``origin``) to its
    configured URL in ``cwd``, then defers to :func:`slug_from_url` for the
    parse. Callers that already hold a remote URL should call
    :func:`slug_from_url` directly.
    """
    return slug_from_url(_remote_url(remote, cwd=cwd))


@functools.cache
def _gh_token_for_owner(owner: str) -> str | None:
    """Return a ``gh`` token for the GitHub account *owner*, or None.

    Cached per-owner so a push/fetch pair makes at most one ``gh`` call.
    """
    executable = shutil.which("gh") if owner else None
    if executable is None:
        return None
    from agent_procutil import no_window_kwargs

    try:
        result = subprocess.run(
            [executable, "auth", "token", "--user", owner],
            capture_output=True, text=True, timeout=git_acquisition_budget.remaining_timeout(60),
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        git_acquisition_budget.remaining_timeout(None)
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def gh_token_for_account(account: str) -> str | None:
    """Public: mint a ``gh`` token for a specific account login, or None.

    The auth-provider seam for the repo-scoped identity layer -- ``gh`` itself
    is the token store/minter in v1.  Returns None when ``gh`` is unavailable
    or ``account`` is not an authenticated ``gh`` account. Execution callers
    use :func:`gh_token_for_target` to enforce configured identity choices.
    """
    return _gh_token_for_owner(account)


@contextmanager
def _credential_pin_lock(repo_path: Path, git_dir: str) -> Iterator[None]:
    """Serialize concurrent :func:`pin_git_credential` calls on one checkout.

    An interprocess file lock (same OS-native primitive as the binstub
    installer's own lock) keyed on the resolved ``--git-dir``, so two
    processes racing to pin the same repo (e.g. a registration and a
    concurrent backfill) can never interleave the helper-reset/username/
    helper-append writes into a mixed-account result.
    """
    git_dir_path = Path(git_dir)
    if not git_dir_path.is_absolute():
        git_dir_path = repo_path / git_dir_path
    lock_path = git_dir_path / "agent-worktrees-credential-pin.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        stream = lock_path.open("a+b")
    except OSError:
        # No writable git-dir (unexpected, but never worth failing the pin
        # attempt over) -- proceed unlocked rather than raise.
        yield
        return
    try:
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        if sys.platform == "win32":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def pin_git_credential(repo_path: str | Path, login: str, host: str = "github.com") -> bool:
    """Persist a repo-local git credential pin for ``login`` on ``host``.

    The account resolved at register/clone/adopt time (repos.yaml's
    ``account_map``, an explicit ``account:``, or an authenticated owner
    login) is only advisory to *this* tool's own commands: they inject a
    per-invocation token override (:func:`_auth_config_args`) and never touch
    the repo's actual git config. Any *other* tool that runs a plain ``git
    fetch``/``git pull`` in that checkout (a CI job, an IDE, an unattended
    machine-maintenance task, ...) instead gets whatever account ``gh``'s
    own generic ``credential.https://<host>.helper`` currently considers
    *active* -- which drifts independently of which account this repo
    actually needs and can silently authenticate as the wrong identity
    against a private repo.

    This writes a **local**, repo-scoped override so any plain git client
    resolves the same login this tool already knows is correct, regardless of
    which ``gh`` account happens to be active right now:

        [credential "https://<host>"]
            helper =
            username = <login>
            helper = !f() { if test x$1 = xget; then token=$(gh auth token \\
                --hostname <host> --user '<login>') || exit $?; printf \\
                '%s\\n' "password=$token"; fi; }; f

    The leading empty ``helper =`` resets any inherited (global/system)
    helper list for this exact host before appending the pinned one -- git's
    credential-helper chain is otherwise cumulative across scopes, so without
    the reset the pinned helper would just be appended after (not replace) a
    generic ``gh auth git-credential`` helper that resolves the wrong
    account. That reset, the username write, and the helper append are three
    independent ``git config`` processes; an interprocess lock (keyed on the
    resolved ``--git-dir``) serializes concurrent pins of the same checkout
    (e.g. two registrations/backfills racing) so they can never interleave
    into a helper/username combination pulled from different accounts.

    No-ops (returns ``False``, never raises) when ``repo_path`` is not a git
    working directory, ``login``/``host`` is empty or contains a character
    outside ``[A-Za-z0-9_.-]`` (the helper is a ``!``-prefixed shell script;
    a stray quote/backtick/``$``/separator in either would either break the
    single-quoting around ``login`` or inject a command that runs whenever
    git invokes this helper -- reject rather than attempt to escape), ``gh``
    is not on ``PATH``, or ``login`` **is** the currently active ``gh``
    account. That last case mirrors :func:`_auth_config_args`'s own
    same-account skip (#900): when the login is already active, the
    inherited default credential helper (GCM, a vault-backed helper, ...)
    already authenticates correctly, and forcing it to a ``gh auth
    token``-backed helper here could turn a working plain push into a 403
    if that OAuth token happens to lack push scope -- callers treat this as
    a best-effort convenience, not a required step.
    """
    _safe = re.compile(r"[A-Za-z0-9_.-]+")
    # ``fullmatch`` (not ``match``): with a trailing ``$`` anchor, ``match``
    # still accepts a string ending in a single newline (Python regex ``$``
    # matches before a trailing "\n" as well as at the true end of string),
    # so e.g. "evil.com\n" would slip past a "^...$" match check and get
    # written into the stored helper as an embedded newline.
    if not login or not host or not _safe.fullmatch(login) or not _safe.fullmatch(host):
        return False
    path = Path(repo_path)
    if not path.is_dir() or shutil.which("gh") is None:
        return False
    env = repository_identity_env()
    from agent_procutil import no_window_kwargs

    try:
        # ``--git-dir`` (not ``--is-inside-work-tree``) so this also pins a
        # *bare* anchor repo (agent-worktrees' own pattern for a checkout
        # that must never be edited directly, e.g. a repo with core.bare set
        # after conversion from a normal clone) -- a bare repo has no work
        # tree to be "inside", but plain `git fetch`/`pull` there is exactly
        # the case this pin protects. Inherited repository-selection env vars
        # (GIT_DIR/GIT_WORK_TREE/GIT_CONFIG/...) are stripped so this always
        # targets ``path``, never whatever repo the caller's own process
        # context points at (see :func:`repository_identity_env`).
        probe = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-dir"],
            capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
        )
        if probe.returncode != 0:
            return False
        git_dir = probe.stdout.strip()
        key = f"credential.https://{host}"
        active = _active_gh_account()
        if active and active.casefold() == login.casefold():
            # login is already the active gh account: the inherited default
            # helper already authenticates correctly, so don't force a
            # gh-auth-token-backed helper on top of it (see the docstring
            # above). But a *stale* pin from a previous, different login left
            # in .git/config (e.g. this repo's account_map mapping was later
            # corrected to what is now the active account) would otherwise
            # keep forcing that old identity -- clear it so "the active
            # helper already works" is actually true for this checkout.
            with _credential_pin_lock(path, git_dir):
                subprocess.run(
                    ["git", "-C", str(path), "config", "--local", "--unset-all", f"{key}.helper"],
                    capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
                )
                subprocess.run(
                    ["git", "-C", str(path), "config", "--local", "--unset-all",
                     f"{key}.username"],
                    capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
                )
            return False
        with _credential_pin_lock(path, git_dir):
            helper_script = (
                "!f() { if test x$1 = xget; then "
                f"token=$(gh auth token --hostname {host} --user '{login}') || exit $?; "
                "printf '%s\\n' \"password=$token\"; fi; }; f"
            )
            subprocess.run(
                ["git", "-C", str(path), "config", "--local", "--unset-all", f"{key}.helper"],
                capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
            )
            subprocess.run(
                ["git", "-C", str(path), "config", "--local", "--add", f"{key}.helper", ""],
                capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
            )
            subprocess.run(
                ["git", "-C", str(path), "config", "--local", f"{key}.username", login],
                capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
            )
            result = subprocess.run(
                ["git", "-C", str(path), "config", "--local", "--add",
                 f"{key}.helper", helper_script],
                capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
            )
        return result.returncode == 0
    except Exception:
        return False


@functools.cache
def _active_gh_account() -> str | None:
    """Return the login of the **active** ``gh`` account, or None.

    Parsed from ``gh auth status`` (no network call). Used to decide whether
    the cross-account token override is needed: when the repo owner *is* the
    active account, the default credential helper already authenticates as
    that user, and overriding it with the account's ``gh`` OAuth token can
    instead cause a 403 (the device/web OAuth token may lack push scope).
    """
    if shutil.which("gh") is None:
        return None
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True, text=True, timeout=git_acquisition_budget.remaining_timeout(10),
        )
    except Exception:
        git_acquisition_budget.remaining_timeout(None)
        return None
    # `gh auth status` prints per-account blocks; the active one carries a
    # following "Active account: true" line. Track the most recent
    # "account <login>" and return it when the active marker appears. Fall
    # back to the sole logged-in account when no active marker is present
    # (older single-account `gh`).
    text = result.stdout + result.stderr
    accounts: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        m = re.search(r"account\s+([A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)", line)
        if m:
            current = m.group(1)
            accounts.append(current)
        if "Active account: true" in line and current:
            return current
    return accounts[0] if len(accounts) == 1 else None


def active_gh_account() -> str | None:
    """Public accessor for the **active** ``gh`` account login (or None).

    Thin wrapper over the cached internal resolver so other modules -- notably
    the PR token path -- can apply the same "owner == active account" guard the
    git auth-args path uses, without reaching for a private symbol.
    """
    return _active_gh_account()


def list_gh_accounts() -> list[str]:
    """Return the logins of all authenticated ``gh`` accounts (may be empty).

    Parsed from ``gh auth status`` (no network call). Used at registration time
    to offer the operator a concrete set of accounts when a repo's owner is an
    org (not itself a ``gh`` account).
    """
    if shutil.which("gh") is None:
        return []
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return []
    text = result.stdout + result.stderr
    seen: list[str] = []
    for line in text.splitlines():
        if "Logged in to" not in line:
            continue
        m = re.search(r"account\s+([A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)", line)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def _auth_config_args_for_url(url: str) -> list[str]:
    """Build ``-c http.extraheader=...`` args to auth as ``url``'s owner.

    The URL-based core of :func:`_auth_config_args`, usable *before* a repo
    exists (e.g. the initial ``git clone`` -- there is no checked-out remote
    to resolve a name against yet). See :func:`_auth_config_args` for the
    full cross-account rationale and the same-account skip.

    HTTPS-only: a plain ``http://`` remote would otherwise send the bearer
    token over an unencrypted connection (``_parse_github_owner`` itself
    matches ``https?://``, since it also backs the account-*resolution*
    path where scheme doesn't matter -- the credential-*injection* callers
    must gate separately).
    """
    if not url.strip().lower().startswith("https://"):
        return []
    owner = _parse_github_owner(url)
    if not owner:
        return []
    slug = slug_from_url(url)
    try:
        selection = account_selection(slug)
        account = selection.login or owner
        active = _active_gh_account()
        if active and active.casefold() == account.casefold():
            return []
        token = gh_token_for_target(selection)
    except (AccountCredentialError, RepositoryResolutionError) as exc:
        raise GitError(["git", "authenticate"], 1, str(exc)) from exc
    if not token:
        return []
    cred = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    scheme = "ba" + "sic"
    return GitAuthArgs(
        ["-c", f"http.extraheader=AUTHORIZATION: {scheme} {cred}"],
        allow_ambient_retry=not selection.configured,
    )


def _auth_config_args(remote: str, *, cwd: str | Path) -> list[str]:
    """Use legacy cross-account headers only outside auth-managed update scopes."""
    from .update_auth_context import managed_repository
    if managed_repository():
        return []
    url = _remote_url(remote, cwd=cwd)
    if not url:
        return []
    return _auth_config_args_for_url(url)


def ref_exists(ref: str, *, cwd: str | Path) -> bool:
    """Return True if a git ref/commit resolves in the repo."""
    result = git(
        "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}",
        cwd=cwd, check=False,
    )
    return result.returncode == 0


def remote_branch_exists(remote: str, branch: str, *, cwd: str | Path) -> bool:
    """Return True if *branch* exists on *remote* (via ls-remote)."""
    result = git(
        *_auth_config_args(remote, cwd=cwd),
        "ls-remote", "--heads", remote, branch,
        cwd=cwd, check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def remote_branch_state(remote: str, branch: str, *, cwd: str | Path) -> str:
    """Return the tri-state presence of *branch* on *remote* (via ls-remote).

    Unlike :func:`remote_branch_exists` (which collapses "absent" and
    "unreachable" into ``False``), this distinguishes:

    - ``"present"``  -- the remote is reachable and advertises the branch.
    - ``"absent"``   -- the remote is reachable but has no such branch (e.g. it
      was auto-deleted after a merge).
    - ``"unknown"``  -- ``ls-remote`` failed (remote unreachable / auth error);
      the caller must not infer deletion from this.

    Callers that would take a destructive or irreversible action on the
    strength of a branch being *gone* (e.g. refusing to reuse it) must treat
    only ``"absent"`` as authoritative and fall back to their prior behavior on
    ``"unknown"``.
    """
    result = git(
        *_auth_config_args(remote, cwd=cwd),
        "ls-remote", "--heads", remote, branch,
        cwd=cwd, check=False,
    )
    if result.returncode != 0:
        return "unknown"
    return "present" if result.stdout.strip() else "absent"


def local_branch_exists(branch: str, *, cwd: str | Path) -> bool:
    """Return True if a local branch named *branch* exists."""
    result = git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
        cwd=cwd, check=False,
    )
    return result.returncode == 0


def resolve_start_point(
    remote: str, default_branch: str, *, cwd: str | Path
) -> str:
    """Pick the best start point for a new worktree branch.

    Prefers ``<remote>/<default_branch>`` (normal case), then a local
    ``<default_branch>``, then ``HEAD`` -- so a repo with no remote (or no
    fetched default branch) still works instead of failing with
    ``fatal: invalid reference: <remote>/<default_branch>``.
    """
    upstream = f"{remote}/{default_branch}"
    if ref_exists(upstream, cwd=cwd):
        return upstream
    if ref_exists(default_branch, cwd=cwd):
        return default_branch
    return "HEAD"


def prepare_worktree_base(
    anchor: str | Path,
    *,
    remote: str,
    default_branch: str,
    fast_forward_anchor: bool = True,
) -> WorktreeBaseResult:
    """Fetch a repository, safely refresh its anchor, and select a fresh base.

    Fetch failure is non-fatal: callers still receive the best last-known
    remote/local/HEAD start point. Anchor advancement reuses
    :func:`fast_forward_worktree` and is attempted only when the anchor is
    checked out on its configured default branch.
    """
    from .worktree_base_preparation import prepare_worktree_base as prepare

    return prepare(
        Path(anchor), remote=remote, default_branch=default_branch,
        fast_forward_anchor=fast_forward_anchor,
    )


def create_worktree(
    anchor: str | Path, worktree_path: str, branch: str, start_point: str, *, sparse: Any = None,
) -> None:
    """Create a new git worktree on a new branch (long paths enabled on Windows)."""
    from . import git_longpaths, sparse_checkout

    git_longpaths.ensure_repository(anchor)
    if sparse is not None:
        sparse_checkout.create_sparse_worktree(anchor, worktree_path, branch, start_point, sparse)
        return
    git(*git_longpaths.invocation_args(), "worktree", "add", worktree_path, "-b", branch, start_point, "--quiet", cwd=anchor)


def remove_worktree(anchor: str | Path, worktree_path: str) -> bool:
    """Remove a worktree. Returns True on success."""
    target = Path(worktree_path)
    if not target.is_absolute():
        target = (Path(anchor) / target).absolute()
    if reason := preservation_reason(target):
        raise ValueError(reason)
    result = git(
        "worktree", "remove", str(target), "--force", cwd=anchor, check=False,
        extra_config=(("core.longpaths", "true"), ("core.fsmonitor", "false")),
    )
    return result.returncode == 0


def delete_branch(name: str, *, cwd: str | Path, force: bool = False) -> bool:
    """Delete a local branch. Returns True on success.

    Refuses a branch retained by a dehydrated checkout: it is the only durable
    copy of that checkout's HEAD until rehydration.
    """
    from . import checkout_hydration_catalog

    try:
        with checkout_hydration_catalog.reservation_lock(cwd):
            holder = checkout_hydration_catalog.dehydrated_branch_holder(cwd, name)
            if holder:
                log.warning("Refusing to delete branch %s: retained by dehydrated worktree %s", name, holder)
                return False
            flag = "-D" if force else "-d"
            result = git("branch", flag, name, cwd=cwd, check=False)
    except checkout_hydration_catalog.CatalogError as exc:
        log.warning("Refusing to delete branch %s: %s", name, exc)
        return False
    return result.returncode == 0


def force_branch(name: str, target: str, *, cwd: str | Path, config: object = None) -> str | None:
    """``git branch -f name target`` unless a dehydrated checkout retains ``name``.

    The reservation check and the ref write run under the repository's
    reservation lock, so a concurrent dehydration cannot interleave. Returns
    ``None`` on success or a refusal/failure message.
    """
    from . import checkout_hydration_catalog

    try:
        with checkout_hydration_catalog.reservation_lock(cwd):
            holder = checkout_hydration_catalog.dehydrated_branch_holder(cwd, name, config)
            if holder:
                return f"{name} is retained by dehydrated worktree {holder}; rehydrate it first."
            result = git("branch", "-f", name, target, cwd=cwd, check=False)
    except checkout_hydration_catalog.CatalogError as exc:
        return f"cannot verify branch reservation for {name}: {exc}"
    if result.returncode != 0:
        return f"Failed to set {name} to {target}: {result.stderr.strip()}"
    return None


def get_dirty_files(cwd: str | Path) -> list[str]:
    """Return list of uncommitted changes (porcelain format)."""
    result = git("status", "--porcelain", cwd=cwd, check=False)
    return [ln for ln in result.stdout.splitlines() if ln.strip()]


def get_commits_ahead(
    branch: str, upstream: str, *, cwd: str | Path
) -> list[str]:
    """Return one-line commit log of branch commits not in upstream."""
    result = git(
        "log", "--oneline", f"{upstream}..{branch}",
        cwd=cwd, check=False,
    )
    return [ln for ln in result.stdout.splitlines() if ln.strip()]


def is_clean(*, cwd: str | Path) -> bool:
    """Return True if the working tree has no uncommitted changes."""
    result = git("status", "--porcelain", cwd=cwd, check=False)
    return result.returncode == 0 and not result.stdout.strip()


def squash_branch(
    upstream: str, message: str, *, cwd: str | Path
) -> tuple[bool, str | None]:
    """Squash all commits ahead of *upstream* into one on the current branch.

    Uses soft reset to merge-base, then re-commits.  A backup ref is
    created before the reset and restored on failure.

    Returns ``(ok, reason)``:
      * ``(True, None)``  -- squashed (or the no-op case of 0-1 commits).
      * ``(False, reason)`` -- failed; *reason* is a human-readable diagnostic
        carrying the underlying git failure (stderr/stdout), and the branch has
        been restored to its original commits.  Callers MUST NOT proceed with a
        push on a ``False`` result -- doing so would push the unsquashed
        commits, violating the one-commit-per-worktree invariant.
    """
    mb = git("merge-base", upstream, "HEAD", cwd=cwd, check=False)
    if mb.returncode != 0:
        return False, _git_detail(
            f"could not compute merge-base with {upstream}", mb
        )
    merge_base = mb.stdout.strip()

    count_r = git("rev-list", "--count", f"{merge_base}..HEAD", cwd=cwd, check=False)
    if count_r.returncode != 0:
        return False, _git_detail("could not count commits to squash", count_r)
    count = int(count_r.stdout.strip())
    if count <= 1:
        return True, None  # nothing to squash

    # Save backup ref for rollback
    orig_head = git("rev-parse", "HEAD", cwd=cwd, check=False).stdout.strip()
    git("update-ref", "refs/pre-squash-backup", orig_head, cwd=cwd, check=False)

    reset_r = git("reset", "--soft", merge_base, cwd=cwd, check=False)
    if reset_r.returncode != 0:
        git("reset", "--hard", orig_head, cwd=cwd, check=False)
        git("update-ref", "-d", "refs/pre-squash-backup", cwd=cwd, check=False)
        return False, _git_detail(
            f"git reset --soft {merge_base[:12]} failed", reset_r
        )

    commit_r = git("commit", "-m", message, cwd=cwd, check=False, no_hooks=True)
    if commit_r.returncode != 0:
        git("reset", "--hard", orig_head, cwd=cwd, check=False)
        git("update-ref", "-d", "refs/pre-squash-backup", cwd=cwd, check=False)
        return False, _git_detail(
            "git commit of the squashed tree failed "
            "(a failing commit hook is the common cause)",
            commit_r,
        )

    return True, None


def _git_detail(summary: str, result: object) -> str:
    """Compose a one-line diagnostic from a git result's stderr/stdout."""
    parts = [summary]
    for stream in ("stderr", "stdout"):
        text = getattr(result, stream, "") or ""
        text = text.strip()
        if text:
            parts.append(text)
    return ": ".join(parts)


def delete_backup_ref(*, cwd: str | Path) -> None:
    """Remove the pre-squash backup ref after successful finalization."""
    git("update-ref", "-d", "refs/pre-squash-backup", cwd=cwd, check=False)


def restore_backup_ref(*, cwd: str | Path) -> bool:
    """Restore the worktree branch from the pre-squash backup ref.

    Returns True if restoration succeeded, False if no backup exists.
    """
    ref = git("rev-parse", "refs/pre-squash-backup", cwd=cwd, check=False)
    if ref.returncode != 0:
        return False
    git("reset", "--hard", ref.stdout.strip(), cwd=cwd, check=False)
    git("update-ref", "-d", "refs/pre-squash-backup", cwd=cwd, check=False)
    return True


def get_current_branch(cwd: str | Path) -> str:
    """Return the current branch name."""
    result = git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd)
    return result.stdout.strip()


def prune_worktrees(*, cwd: str | Path) -> None:
    """Prune stale worktree entries."""
    git("worktree", "prune", cwd=cwd, check=False)


def list_worktree_paths(
    *,
    cwd: str | Path,
    fail_on_error: bool = False,
    isolated_repository: bool = False,
) -> list[Path]:
    """Return the on-disk paths of every worktree registered on this repo.

    Parses ``git worktree list --porcelain -z`` -- one NUL-delimited path per
    registered tree, including the main checkout. Returns ``[]`` if the command
    fails unless *fail_on_error* is true, in which case the Git error is raised.
    ``isolated_repository`` opts custody probes out of inherited Git selectors.
    """
    res = git("worktree", "list", "--porcelain", "-z", cwd=cwd, check=False,
              isolated_repository=isolated_repository, input_data=b"")
    if res.returncode != 0:
        if fail_on_error:
            detail = os.fsdecode(res.stderr or res.stdout or "git worktree list failed").strip()
            raise RuntimeError(detail)
        return []
    paths: list[Path] = []
    for line in os.fsdecode(res.stdout or b"").split("\0"):
        if line.startswith("worktree "):
            paths.append(Path(line[len("worktree "):]))
    return paths


def is_branch_merged(
    branch: str,
    target: str,
    *,
    cwd: str | Path,
) -> bool:
    """Check if all commits on *branch* are reachable from *target*.

    Compares tree content (blob-level), not commit identity, so this
    returns True for squash-merged branches too.  Falls back to
    commit-ancestry check when tree comparison isn't possible.
    """
    # Fast path: branch ref doesn't exist locally
    ref_check = git("rev-parse", "--verify", branch, cwd=cwd, check=False)
    if ref_check.returncode != 0:
        return True  # branch already gone -- nothing to protect

    # Check commit ancestry first
    result = git(
        "merge-base", "--is-ancestor", branch, target,
        cwd=cwd, check=False,
    )
    if result.returncode == 0:
        return True

    # Patch-id comparison via `git cherry` -- detects equivalent patches
    # even when commit SHAs differ (squash-merge) and even when the
    # target later modified the same files.
    cherry_r = git("cherry", target, branch, cwd=cwd, check=False)
    if cherry_r.returncode == 0 and cherry_r.stdout.strip():
        unmerged = [ln for ln in cherry_r.stdout.splitlines()
                    if ln.startswith("+")]
        if not unmerged:
            return True

    # Fallback: direct blob comparison for cases git-cherry can't match.
    diff_r = git("diff", "--name-only", branch, target, cwd=cwd, check=False)
    if diff_r.returncode != 0:
        return False  # can't determine -- assume not merged
    changed = [f for f in diff_r.stdout.splitlines() if f.strip()]
    if not changed:
        return True  # identical trees

    # Compare blobs for files the branch changed vs their state on target
    mb = git("merge-base", target, branch, cwd=cwd, check=False)
    if mb.returncode != 0:
        return False
    merge_base = mb.stdout.strip()

    branch_diff = git(
        "diff", "--name-only", merge_base, branch, cwd=cwd, check=False,
    )
    branch_files = [f for f in branch_diff.stdout.splitlines() if f.strip()]
    for file in branch_files:
        b_blob = git("rev-parse", f"{branch}:{file}", cwd=cwd, check=False)
        t_blob = git("rev-parse", f"{target}:{file}", cwd=cwd, check=False)
        if b_blob.stdout.strip() != t_blob.stdout.strip():
            return False

    return True
