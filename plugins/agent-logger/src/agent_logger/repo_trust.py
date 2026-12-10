"""Registered-project trust gate for repo-local config discovery.

Repo-local config lets a *checked-in file* hand this machine directives --
where to sync session data, how to write logs, what schema fields to trust.
Reading that file from an arbitrary local checkout would let anyone who gets
us to `git clone` their repo (e.g. a public repo crafted to look interesting,
with our own config filenames planted in it) redirect a facility machine's
behavior without a human ever having reviewed or approved that repo.

The trust boundary is therefore: repo-local config is honored ONLY for a
checkout of a repo the operator has explicitly *registered* as a known
project (``agent-worktrees repos add`` -- an affirmative, one-time decision,
never silently inferred from "someone cloned this locally"), and only when
that checkout's current branch is the repo's registered ``default_branch``
(never an arbitrary feature/PR branch, which could carry an unreviewed
config change). Both checks fail *safe*: any ambiguity (no remote, no
registry entry, detached HEAD, registry unreadable) is treated as
"untrusted", which simply means repo-local config is treated as absent --
never an error, since plenty of legitimate checkouts (a fresh clone with no
committed config at all) look the same from here.
"""

from __future__ import annotations

import logging
import os
import platform
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from agent_procutil import no_window_kwargs
from plugin_activation import normalize_remote

try:
    import yaml
except ImportError:  # pragma: no cover - pyyaml is a hard dependency
    yaml = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

_REPOS_YAML_ENV = "AGENT_WORKTREES_REPOS_YAML"


def _normalize_git_remote(url: str) -> str | None:
    """Normalize a git remote URL for comparison, using the shared,
    already-tested normalizer (``plugin_activation.normalize_remote``) that
    agent-worktrees' own repository-identity resolution relies on --
    handling the ``https://host/owner/repo(.git)``, ``git@host:owner/repo``,
    and ``ssh://`` forms uniformly, folding host case but deliberately
    preserving URL *path* case (a self-hosted Git server, e.g. Gitea, can be
    case-sensitive on its filesystem).

    GitHub itself is known case-insensitive for ``owner/repo``, so -- exactly
    mirroring ``agent_worktrees.project_state._normalized_repository_remote``
    -- a ``github.com`` remote gets a further full casefold on top.
    Explicit protocol-default ports are equivalent to their omitted form;
    non-default ports remain part of the identity.
    """
    try:
        parsed = urlsplit(url)
        default_port = {
            "http": 80, "https": 443, "ssh": 22, "git": 9418,
        }.get(parsed.scheme.casefold())
        if default_port is not None and parsed.port == default_port:
            url = urlunsplit(parsed._replace(netloc=parsed.netloc.rsplit(":", 1)[0]))
    except ValueError:
        return None
    normalized = normalize_remote(url)
    if normalized is None or normalized.startswith("file-relative:"):
        # A relative/unparseable value has no stable, comparable identity.
        return None
    if normalized.startswith("network:github.com/"):
        normalized = normalized.casefold()
    return normalized


# Ambient Git environment variables that redirect git's notion of "which
# repository" regardless of an explicit `-C <root>` -- a stale/leaked
# GIT_DIR (etc.) in the calling process's environment could otherwise make
# this probe inspect a different repository than `root`, decoupling the
# trust decision from the config actually being loaded. Cleared on every
# invocation below; mirrors the same clearing in aggregate.py's own
# `_run_git`.
_AMBIENT_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _run_git(root: Path, *args: str) -> str | None:
    """Run a git command in ``root``; return stdout on success, else None.

    Any failure (git missing, not a real git checkout, timeout, non-zero
    exit, detached HEAD for branch queries, etc.) is swallowed to None --
    this is an input to a fail-safe trust decision, never something that
    should raise into a config-loading path.
    """
    env = os.environ.copy()
    for key in _AMBIENT_GIT_ENV_VARS:
        env.pop(key, None)
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = result.stdout.strip()
    return output or None


def application_registry() -> Path | None:
    """The suite registry when this invocation runs from an application slot."""
    from configuration_context.footprint import application_root, registry_root

    application = application_root("agent-logger", origin=__file__)
    return registry_root(application) if application is not None else None


def _default_repos_yaml_root() -> Path:
    """Mirror agent-worktrees' own legacy registry-root fallback (see
    ``agent_worktrees.registry_paths._legacy_root``): honors ``$AGENT_HOME``
    so a machine using that override is not silently treated as an
    unregistered install.

    Does NOT replicate agent-worktrees' further "validated installation
    context" resolution (its ``COPILOT_EXTENSIONS_CONTEXT``-gated
    marketplace-isolation payload-root indirection) -- that would require
    importing agent-worktrees' own installed package, which is not a runtime
    dependency plugins take on each other (agent-bridge's own repos.yaml
    resolution has this identical, pre-existing scope; see
    ``agent_bridge.agent_registry_common._REPOS_YAML_DEFAULT``).

    An application slot always reads the suite registry: its sibling Worktrees
    owner and ``tenancy._aw_home`` ignore inherited ``$AGENT_HOME`` pins.
    """
    registry = application_registry()
    if registry is not None:
        return registry
    override = os.environ.get("AGENT_HOME", "").strip()
    if override:
        return Path(override) / ".agent-worktrees"  # marketplace-isolation: allow registry
    if platform.system() == "Windows":
        home = Path(os.environ.get("USERPROFILE") or Path.home())
    else:
        home = Path.home()
    return home / ".agent-worktrees"  # marketplace-isolation: allow registry


def _registered_default_branch(remote_url: str) -> str | None:
    """Look up ``remote_url`` in the agent-worktrees repos registry.

    Returns the registered ``default_branch`` (falling back to ``master``,
    matching agent-worktrees' own convention) when the remote matches a
    registered entry, or None when the registry is unreadable/missing or no
    entry matches -- i.e. the repo is not a known, operator-registered
    project.
    """
    if yaml is None:  # pragma: no cover - pyyaml is a hard dependency
        return None
    normalized = _normalize_git_remote(remote_url)
    if normalized is None:
        return None
    override = os.environ.get(_REPOS_YAML_ENV, "").strip()
    path = (
        Path(override).expanduser()
        if override
        else _default_repos_yaml_root() / "repos.yaml"
    )
    if not path.is_file():
        log.debug("agent-worktrees repos registry not found at %s", path)
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        log.warning("failed to parse agent-worktrees repos registry at %s", path)
        return None
    if not isinstance(data, dict):
        # Malformed registry (e.g. a top-level list/scalar) is exactly the
        # same "can't confirm registration" case as unreadable/missing --
        # fail safe to untrusted, never raise into a config-loading path.
        return None
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return None
    for entry in repos.values():
        if not isinstance(entry, dict):
            continue
        entry_remote = entry.get("remote")
        if not isinstance(entry_remote, str):
            continue
        if _normalize_git_remote(entry_remote) != normalized:
            continue
        default_branch = entry.get("default_branch")
        if default_branch is None:
            return "master"
        if not isinstance(default_branch, str) or not default_branch.strip():
            # A malformed registry entry (e.g. `default_branch: 123`) must
            # not be silently coerced into a plausible-looking branch name
            # via str(...) -- that could spuriously trust a checkout whose
            # branch happens to match the coerced text. Fail closed for
            # THIS entry (keep scanning; a later entry may still match).
            log.warning(
                "agent-worktrees repos registry has a non-string "
                "default_branch for a project matching this remote -- "
                "treating it as unregistered"
            )
            continue
        return default_branch
    return None


def _git_remote_urls(root: Path) -> list[str]:
    """Return every configured remote URL in ``root`` (any local name).

    agent-worktrees supports registering a project under a non-``origin``
    local remote name (e.g. ``upstream``), so the trust decision must match
    against ALL of a checkout's remotes, not assume ``origin`` -- a
    registered checkout using a different local name would otherwise be
    silently treated as unregistered.

    ``--local`` restricts the read to the checkout's own ``.git/config`` --
    without it, ``git config`` also reads global/system configuration, so a
    global ``remote.*.url`` matching a registered project could make a
    checkout with no local remote at all pass the gate.
    """
    output = _run_git(root, "config", "--local", "--get-regexp", r"^remote\..*\.url$")
    if output is None:
        return []
    urls = []
    for line in output.splitlines():
        _, _, url = line.partition(" ")
        if url:
            urls.append(url)
    return urls


def repo_config_is_trusted(root: Path) -> bool:
    """Is ``root`` a registered project checked out on its default branch?

    See the module docstring above for the full threat model. Set
    ``$AGENT_LOGGER_TRUST_REPO_CONFIG`` to an absolute checkout path (or an
    ``os.pathsep``-joined list of them) to bypass this gate for exactly
    those checkouts after the operator has independently confirmed each is
    safe (e.g. local development against an unregistered clone); this is a
    machine-local environment choice, never something a repo can set for
    itself, and it is deliberately scoped to specific paths rather than a
    global boolean -- a global bypass would also apply to every OTHER
    checkout probed in the same process (e.g. every adopted repo
    ``discover_tenants`` iterates), not just the one the operator confirmed.

    Fails *safe* on ambiguity: a checkout whose remotes match more than one
    registered project with *different* default branches has no single
    resolvable trust decision, so it is treated as untrusted rather than
    picking whichever remote happened to be checked first.
    """
    override = os.environ.get("AGENT_LOGGER_TRUST_REPO_CONFIG", "").strip()
    if override:
        trusted_paths = {
            Path(p).expanduser().resolve()
            for p in override.split(os.pathsep)
            if p.strip()
        }
        try:
            resolved_root = root.resolve()
        except OSError:
            resolved_root = root
        if resolved_root in trusted_paths:
            return True

    remotes = _git_remote_urls(root)
    if not remotes:
        log.debug("%s: no local git remotes -- repo-local config untrusted", root)
        return False
    # Collect every registered match rather than stopping at the first --
    # a raw remote URL can carry embedded credentials, so only a count (never
    # the URLs themselves) is ever logged.
    default_branches = {
        branch
        for remote in remotes
        if (branch := _registered_default_branch(remote)) is not None
    }
    if not default_branches:
        log.warning(
            "%s: none of its %d local remote(s) is a registered agent-worktrees "
            "project -- ignoring its repo-local config",
            root,
            len(remotes),
        )
        return False
    if len(default_branches) > 1:
        log.warning(
            "%s: its remotes match registered projects with conflicting "
            "default branches (%s) -- ignoring its repo-local config",
            root,
            ", ".join(sorted(default_branches)),
        )
        return False
    (default_branch,) = default_branches
    # ``symbolic-ref`` (not ``rev-parse --abbrev-ref``) so a fresh checkout
    # with no commits yet still resolves its branch name instead of failing;
    # it still fails (fail-safe -> untrusted) on a genuinely detached HEAD.
    branch = _run_git(root, "symbolic-ref", "--short", "HEAD")
    if branch != default_branch:
        log.warning(
            "%s: checked out on %r, not the registered default branch %r -- "
            "ignoring its repo-local config",
            root,
            branch,
            default_branch,
        )
        return False
    return True


def has_symlink_ancestor(root: Path, candidate: Path) -> bool:
    """Does any path component between ``root`` and ``candidate`` (inclusive
    of the leaf) resolve through a symlink?

    Checking only the leaf file (``candidate.is_symlink()``) misses a repo
    committing an INTERMEDIATE directory as a symlink -- e.g. ``.config`` as
    a symlink to somewhere outside the checkout -- which would let
    ``candidate.is_file()`` / a YAML load still follow it to read arbitrary
    machine-local content despite the leaf itself being an ordinary file.
    """
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return True  # not even under root -- treat as unsafe
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def path_traverses_symlink(path: Path) -> bool:
    """Does ANY named component along ``path``'s LITERAL (uncollapsed)
    route resolve through a symlink?

    Unlike comparing ``os.path.normpath(path).resolve()`` against its own
    normalized form, this checks each component at the point it's
    introduced -- BEFORE a later ``..`` segment can lexically cancel it
    back out of the final logical path. A path such as
    ``.../link/../trusted`` (where ``link`` is a symlink) collapses to
    ``.../trusted`` under ``normpath()``, silently erasing the fact the
    literal route passed through ``link`` first; walking incrementally
    here catches that regardless of what a later ``..`` does. ``..``/``.``
    themselves pop/skip a manually tracked stack of already-checked named
    components rather than being handed to the filesystem, so a symlink
    check is never run against a path string that itself still contains
    ``..`` (which the OS would silently re-resolve through whatever the
    preceding component points at).
    """
    stack: list[str] = []
    anchor = path.anchor
    for part in path.parts:
        if part == anchor or part in (".", ""):
            continue
        if part == "..":
            if stack:
                stack.pop()
            continue
        stack.append(part)
        if Path(anchor, *stack).is_symlink():
            return True
    return False

