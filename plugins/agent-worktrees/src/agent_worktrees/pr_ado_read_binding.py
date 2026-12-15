"""Resolve how a tracked PR is read: through its repository's configured policy or, for a
direct-push repository, as a read-only Azure DevOps observation bound to its own Git remote."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from dataclasses import replace
import re
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from . import git_ops
from .config import PRConfig, RepoConfig
from .pr_worker_config import matches_remote
from .providers.pr_source import same_repository
from .tracking import PRRecord


_PUBLICATION_SETTINGS = ("enabled", "required", "api_base", "repository", "token_env", "token_command")

#: Within one reconciliation batch or decision (:func:`remote_snapshots`), each repository's
#: Git remote is read once: ``{(anchor, remote name): URL, or None when it has none}``.
_REMOTES: contextvars.ContextVar[dict[tuple[str, str], str | None] | None] = contextvars.ContextVar(
    "direct_repo_remotes", default=None,
)


@contextlib.contextmanager
def remote_snapshots() -> Iterator[None]:
    """Read each repository's Git remote once within one batch or decision.

    The snapshot ends with the scope, so the next decision reads the remote again and sees
    any change to it."""
    if _REMOTES.get() is not None:
        yield
        return
    token = _REMOTES.set({})
    try:
        yield
    finally:
        _REMOTES.reset(token)


def _origin_url(repo: RepoConfig) -> str | None:
    """*repo*'s Git remote URL, or ``None`` when it has none; one read per open snapshot scope."""
    key = (str(repo.anchor), repo.remote)
    snapshots = _REMOTES.get()
    if snapshots is not None and key in snapshots:
        return snapshots[key]
    try:
        remote = git_ops.git(
            "remote", "get-url", repo.remote, cwd=repo.anchor, check=False, isolated_repository=True,
        )
        url = None if remote.returncode else remote.stdout.strip()
    except (ValueError, OSError):
        url = None
    if snapshots is not None:
        snapshots[key] = url
    return url


def _direct_profile(policy: PRConfig) -> bool:
    """Whether *policy* is the unconfigured direct-push profile: it publishes no PRs and
    names no endpoint, target repository or credentials, so none can be inferred here.
    A policy that does not state every one of those settings is not that profile."""
    default = PRConfig()
    return getattr(policy, "provider", None) in (default.provider, "azure-devops") and all(
        getattr(policy, name, None) == getattr(default, name) for name in _PUBLICATION_SETTINGS
    )


def _organization_endpoint(raw: str) -> str | None:
    """The organization root a hosted Azure DevOps URL names (https, default port, no
    credentials; ``dev.azure.com`` or ``visualstudio.com`` form), else ``None``."""
    try:
        url = urlsplit(raw)
        port = url.port
    except ValueError:
        return None
    if url.scheme != "https" or url.username or url.password or port not in (None, 443):
        return None
    host = url.hostname or ""
    if host == "dev.azure.com":
        org = url.path.lstrip("/").partition("/")[0]
        return f"https://{host}/{org}" if re.fullmatch(r"[a-zA-Z0-9-]+", org) else None
    if re.fullmatch(r"[a-zA-Z0-9-]+\.visualstudio\.com", host):
        return f"https://{host}"
    return None


def _names_slug(recorded: str, slug: str) -> bool:
    """Whether a stored ``project/repo`` names *slug*, the names decoded from the URL.

    The stored value is spelled as the Git remote spelled it (percent-encoded) and the
    URL-derived one is decoded, so both pass through the repository matcher's canonical
    form: the stored value is decoded once and the names encoded once. A literal ``%`` in
    a name therefore never matches an encoded space."""
    project, _, name = slug.partition("/")
    try:
        return same_repository(
            recorded, f"{quote(project, safe='')}/{quote(name, safe='')}", "azure-devops",
        )
    except ValueError:  # not valid percent-encoded UTF-8
        return False


def observation_policy(pr: PRRecord, repo: RepoConfig) -> PRConfig | None:
    """The Azure DevOps policy that reads tracked *pr* read-only, or ``None``.

    Only a direct-push repository qualifies, so no publication setting is inferred or
    written. Its tracked URL must be a hosted Azure DevOps pull request URL (the classic
    and modern forms alike) that names this repository's own Git remote, and a stored
    ``project/repo`` must agree with the URL."""
    policy = repo.pr
    if not _direct_profile(policy) or pr.provider not in ("", "azure-devops"):
        return None
    endpoint = _organization_endpoint(pr.url)
    if endpoint is None:
        return None
    from .pr_reconcile import tracked_pr_slug

    # Only the URL names the repository, and its number must be the tracked PR's.
    slug = tracked_pr_slug(replace(pr, repo=""), "", endpoint, "azure-devops")
    if not slug or ("/" in pr.repo and not _names_slug(pr.repo, slug)):
        return None
    observed = replace(policy, provider="azure-devops", api_base=endpoint)
    try:
        origin = _origin_url(repo)
        if origin is None or not matches_remote(origin, slug, observed, repo.anchor):
            return None
    except (ValueError, OSError):
        return None
    return observed


def tracked_read_target(
    pr: PRRecord, repo: RepoConfig, fallback: str = "",
) -> tuple[Any, str, PRConfig] | Literal[False] | None:
    """``(provider, slug, policy)`` to read tracked *pr* with, *policy* being the one the
    read must use for its endpoint and credentials; ``False``/``None`` as
    :func:`.finalize_open_pr_gate.trusted_target`.

    The repository's configured policy decides first. Only when that trusts nothing may a
    direct-push repository observe a hosted PR bound to its own Git remote
    (:func:`observation_policy`), without inferring or writing any publication setting.
    Either way the same ``trusted_target`` check applies, so the response must prove the
    repository."""
    from .finalize_open_pr_gate import trusted_target

    policy = repo.pr
    target = trusted_target(pr, policy, fallback)
    if target is None and (observed := observation_policy(pr, repo)) is not None:
        policy = observed
        target = trusted_target(replace(pr, repo=""), observed)
    return (*target, policy) if target else target
