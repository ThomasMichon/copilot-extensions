"""Fast-forward a bare agent-worktrees anchor's branch ref directly.

Split out of ``repos.py`` to respect its shrink-only module-size baseline
(``tools/module-size-baseline.json``) -- see :func:`repos.sync_repo`, which
delegates to :func:`sync_bare_anchor` whenever the registered repo is
detected to be bare.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import uuid

from . import bare_anchor_files, git_ops


def _display_command(argv: list[str]) -> str:
    """A copy-paste command for the operator's shell: PowerShell literal
    quoting on Windows, POSIX quoting elsewhere, so ``$``, backticks and
    quotes in a path or ref are never reinterpreted."""
    if os.name == "nt":
        return " ".join([argv[0], *("'" + a.replace("'", "''") + "'" for a in argv[1:])])
    return shlex.join(argv)


def is_bare(path: str | os.PathLike[str]) -> bool:
    """Whether ``path`` is a bare repository (no work tree of its own)."""
    probe = git_ops.git(
        "rev-parse", "--is-bare-repository", cwd=os.fspath(path), check=False,
        isolated_repository=True,
    )
    return probe.returncode == 0 and probe.stdout.strip() == "true"


def _branch_selection(
    anchor: str | os.PathLike[str], default_branch: str | None, *, bare: bool,
) -> tuple[str, str | None]:
    args = ("branch", "--show-current") if bare else ("rev-parse", "--abbrev-ref", "HEAD")
    probe = git_ops.git(*args, cwd=os.fspath(anchor), check=False, isolated_repository=True)
    current = probe.stdout.strip() if probe.returncode == 0 else ""
    if not current or current == "HEAD":
        return "", "detached HEAD"
    target = default_branch or current
    if current != target:
        if bare:
            return target, (
                f"HEAD is on '{current}', not declared default '{target}' "
                "(bare anchor); switch it explicitly with: "
                + _display_command(
                    ["git", "-C", str(anchor), "symbolic-ref", "HEAD", f"refs/heads/{target}"]
                )
            )
        return target, f"on '{current}', not '{target}'"
    return target, None


def branch_skip_reason(
    anchor: str | os.PathLike[str], default_branch: str | None, *, bare: bool = False,
) -> str | None:
    """The same isolated branch eligibility used by auth discovery and sync."""
    _, reason = _branch_selection(anchor, default_branch, bare=bare)
    return reason + " -- skipped" if reason and not bare else reason


def sync_bare_anchor(
    path: str, declared_branch: str | None, *, remote: str = "origin", no_hooks: bool = False,
) -> tuple[str, str]:
    """Fast-forward a bare worktree-class anchor's branch ref directly.

    A bare anchor (``core.bare`` with every real edit happening in linked
    worktrees -- agent-worktrees' own worktree-class layout, e.g. its
    managed project anchors) has no index or work tree, so neither the
    dirty-check (``git status --porcelain``) nor the normal fast-forward
    (``git merge --ff-only``) in :func:`repos.sync_repo` can run there --
    both unconditionally fail with "fatal: this operation must be run in a
    work tree", on every call regardless of actual sync state.

    There is no "dirty" (uncommitted work-tree) concept without a work tree
    to hold it, but the branch ref itself can still be ahead of, or diverged
    from, its upstream -- refs advance independently of any work tree, which
    is exactly what the ancestry check below detects and refuses to clobber.
    This fetches the upstream branch into a private scratch ref -- rather
    than trusting a plain fetch, which would honor whatever fetch refspec
    the repo is configured with (a mirror-style bare clone can carry
    ``+refs/*:refs/*``; git applies a configured refspec IN ADDITION TO an
    explicit one, not instead of it, so even our own explicit refspec alone
    would not stop it from also force-writing straight into
    ``refs/heads/*`` and clobbering the branch before any check here runs --
    so the fetch passes ``--refmap=`` to ignore configured refspecs, plus
    ``--no-tags``) -- then moves the branch ref forward with an atomic
    compare-and-swap ``update-ref`` once confirmed to be a strict
    fast-forward, mirroring
    ``agent_machines.self_update._fast_forward_bare_repo``.

    An anchor that still carries an index and checked-out files (a converted
    ordinary clone) has those files advanced with the ref
    (:mod:`bare_anchor_files`): a stale index, local edits, or an untracked or
    ignored path in the way refuse BEFORE the ref moves. The detail always
    ends with ``; files=<status>`` once the ref is known to be current.

    ``no_hooks``, opt-in and ``False`` by default (an interactive/manual
    ``repos sync`` still wants a repo's own client-side hooks to run), is set
    by :func:`agent_worktrees.service_sources.ensure_current` for deployment:
    a configured ``reference-transaction`` hook must not be able to run, and
    reject, a service-source deployment sync -- #7088. It is threaded through
    every ref write here AND into :mod:`bare_anchor_files`'s own index/work-tree
    operations (``update-index --refresh``, ``read-tree``) for a converted-bare
    anchor, so a configured ``post-index-change`` hook is equally suppressed.
    """

    # Inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE must never redirect the
    # ref move or the fetch to another repository: always act on `path`.
    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return git_ops.git(
            *args, cwd=path, check=False, isolated_repository=True, no_hooks=no_hooks,
        )

    target, skip = _branch_selection(path, declared_branch, bare=True)
    if skip:
        return ("skipped", skip)
    old_sha = _git("rev-parse", "--verify", f"refs/heads/{target}").stdout.strip()
    if not old_sha:
        return ("error", f"could not resolve '{target}'")

    scratch_ref = f"refs/agent-worktrees/repos-sync-fetch/{target}.{uuid.uuid4().hex}"

    def _cleanup_scratch() -> None:
        _git("update-ref", "-d", scratch_ref)

    # Git applies a remote's configured fetch refspec(s) IN ADDITION TO an
    # explicit one given on the command line, not instead of it -- so a
    # mirror-style `+refs/*:refs/*` remote would still force-write straight
    # into refs/heads/<target>. `--refmap=` (ignore_refmaps) makes our
    # scratch_ref refspec the only one that can land anywhere, without
    # touching the repo's config; the shared fetch transport keeps
    # credential-aware auth (dotfiles#2069) and the network hard timeout.
    try:
        git_ops._fetch_refspecs(
            remote, cwd=path, refspec=(f"+refs/heads/{target}:{scratch_ref}",),
            isolated_repository=True, no_hooks=no_hooks, ignore_refmaps=True, no_tags=True,
        )
    except git_ops.GitError as exc:
        _cleanup_scratch()
        return ("error", exc.stderr or str(exc))

    new_sha = _git("rev-parse", "--verify", scratch_ref).stdout.strip()
    if not new_sha:
        _cleanup_scratch()
        return ("skipped", f"{remote}/{target} not found after fetch")
    if new_sha == old_sha:
        _cleanup_scratch()
        status = bare_anchor_files.current_status(path, old_sha, no_hooks=no_hooks)
        if status == bare_anchor_files.STALE_INDEX:
            resolved: list[str] = []
            refusal = bare_anchor_files.precheck(
                path, old_sha, old_sha, branch=target, no_hooks=no_hooks, base_out=resolved,
            )
            if refusal:
                return ("synced", f"{target}; files={refusal}")
            base_sha = resolved[0] if resolved else old_sha
            status = bare_anchor_files.refresh(path, base_sha, old_sha, no_hooks=no_hooks)
            if status.startswith(bare_anchor_files.REFRESH_FAILED):
                return (
                    "synced",
                    f"{target} ref at {old_sha[:12]} (index from {base_sha[:12]}) "
                    f"but anchor files were not refreshed; files={status}",
                )
        return ("synced", f"{target}; files={status}")
    ancestry = _git("merge-base", "--is-ancestor", old_sha, new_sha)
    if ancestry.returncode != 0:
        _cleanup_scratch()
        return ("skipped", "not fast-forwardable (diverged)")
    resolved = []
    refusal = bare_anchor_files.precheck(
        path, old_sha, new_sha, branch=target, no_hooks=no_hooks, base_out=resolved,
    )
    if refusal:
        _cleanup_scratch()
        return (
            "skipped",
            f"{target} not fast-forwarded: anchor files cannot advance safely; files={refusal}",
        )
    base_sha = resolved[0] if resolved else old_sha
    updated = _git("update-ref", f"refs/heads/{target}", new_sha, old_sha)
    _cleanup_scratch()
    if updated.returncode != 0:
        return ("error", updated.stderr.strip() or "git update-ref failed")
    files = bare_anchor_files.refresh(path, base_sha, new_sha, no_hooks=no_hooks)
    if files.startswith(bare_anchor_files.REFRESH_FAILED):
        # The ref already moved; report the resolved index base so the
        # documented `read-tree -m -u <from> <branch>` command matches the index.
        return (
            "synced",
            f"{target} ref advanced from {base_sha[:12]} but anchor files were not refreshed; "
            f"files={files}",
        )
    return ("synced", f"{target}; files={files}")
