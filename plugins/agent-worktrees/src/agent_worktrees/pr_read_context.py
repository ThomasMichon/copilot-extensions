"""One-shot reads resolve target configuration without acquiring a worktree."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from .config import Config, PRConfig, RepoConfig
    from .pr_config import ForeignRepoResolution


def scoped_read_dispatch(dispatch: Callable[[list[str]], int]) -> Callable[[list[str]], int]:
    @wraps(dispatch)
    def scoped(argv: list[str]) -> int:
        if argv[:1] and argv[0] in ("snapshot", "snapshot-batch", "status", "threads", "diff", "inventory", "population"):
            from .config_cache import ConfigCacheSession
            from .inrepo_config_source import resolution_budget

            with ConfigCacheSession().scope(), resolution_budget(reuse_snapshots=True):
                if argv[0] == "snapshot-batch":
                    from .pr_snapshot_batch_cli import dispatch as batch_dispatch
                    return batch_dispatch(argv[1:])
                if argv[0] == "inventory":
                    from .pr_inventory_cli import dispatch as inventory_dispatch
                    return inventory_dispatch(argv[1:])
                if argv[0] == "population":
                    from .pr_population_cli import dispatch as population_dispatch
                    return population_dispatch(argv[1:])
                return dispatch(argv)
        return dispatch(argv)

    return scoped


def resolve_read_repo_config(
    config: Config, repository: str, *, explicit: bool = False,
) -> ForeignRepoResolution:
    from . import pr_config
    from .pr_related_binding import resolve_related_binding

    if explicit:
        resolve: Callable[..., tuple[RepoConfig | None, str, str]] = resolve_related_binding
        repo, name, error = resolve(config, repository, include_control_plane=False)
        if repo is not None or error:
            return pr_config.ForeignRepoResolution(repo, name, error=error)
        if getattr(config, "repo_name", None) == "pr-worker":
            worker = config.repos.get("pr-worker")
            worker_pr = (
                worker.pr
                if worker is not None
                else getattr(config, "checkout_free_pr", {}).get("pr-worker")
            )
            if worker_pr is not None and worker_pr.repository:
                return pr_config.ForeignRepoResolution(
                    None, error="Explicit worker policy addresses another PR target",
                )
    return pr_config.resolve_repo_config_for_slug(config, repository)


def read_report(
    verb: str, prcfg: PRConfig, repo: str, number: int, *,
    api_base: str = "", token: str | None = None,
) -> dict[str, Any]:
    """Resolve on-demand reports under the same selected target binding."""
    from .providers import account_token_for_slug, get_provider
    read: Callable[..., dict[str, Any]]
    if verb == "threads":
        from .pr_thread_report import thread_report as read
    elif verb == "diff":
        from .pr_diff_report import diff_report as read
    else:
        raise ValueError(f"Unknown on-demand report verb: {verb}")
    provider = get_provider(prcfg.provider)
    selected_token = token if token is not None else account_token_for_slug(repo, prcfg)
    return read(provider, repo, number, api_base=api_base or prcfg.api_base, token=selected_token)


def read_explicit_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("explicit PR configuration file is unavailable")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (UnicodeError, yaml.YAMLError):
        raise ValueError("explicit PR configuration must be a valid UTF-8 mapping") from None
    if not isinstance(raw, dict) or not raw:
        raise ValueError("explicit PR configuration must be a nonempty mapping")
    declared_repos = raw.get("repos")
    if (
        not isinstance(declared_repos, dict) or not declared_repos
        or any(not isinstance(name, str) or not name or not isinstance(repo, dict)
               for name, repo in declared_repos.items())
    ):
        raise ValueError("explicit PR configuration repos must be a nonempty mapping of mappings")
    return raw


def load_read_config(path: Path | None = None) -> Config:
    from . import config, related, repos
    if path is not None:
        raw = read_explicit_config(path)
        if raw.get("repo_name") == "pr-worker":
            return config.load_config(
                path,
                include_control_plane_related_pr=False,
                include_knowledge_preferences=False,
            )
        return config.load_config(path)
    if config.active_project():
        return config.load_config(path)
    anchor = related.find_control_plane_anchor()
    if not anchor:
        raise ValueError("PR read needs an explicit --project or --config with a resolvable target binding")
    anchor_path = Path(anchor).resolve()
    matches = [entry.name for entry in repos.list_repos()
               if (local_path := entry.local_path()) and Path(local_path).resolve() == anchor_path]
    if len(matches) != 1:
        raise ValueError("PR read control-plane configuration is unavailable or ambiguous; pass --project")
    return config.load_project_config(matches[0])


def explicit_observation_config(path: Path, repository: str) -> Config:
    """Resolve typed snapshot reads through the existing passive selected-file owner."""
    from . import config
    from .pr_inventory_config import load_binding

    try:
        selected = load_binding(
            path.absolute(), repository, providers=("github", "gitea", "azure-devops"),
            allow_default_github_endpoint=True,
        )
    except OSError:
        raise ValueError("explicit snapshot configuration is unavailable") from None
    target = config.RepoConfig(anchor="", worktree_root="", pr=selected)
    return config.Config(srcroot="", machine="", platform="", explicit_pr_target=target)
