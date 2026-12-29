"""Explicit related-repository PR bindings do not require a local checkout."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Config, PRConfig, RepoConfig


def validated_pr_block(layer: dict[str, Any]) -> dict[str, Any]:
    policy = layer.get("pr", {})
    if not isinstance(policy, dict):
        raise ValueError("PR policy must be a mapping")
    if any(field in policy and type(policy[field]) is not bool for field in ("enabled", "required")):
        raise ValueError("PR enablement flags must be boolean")
    if "provider" in policy and policy["provider"] not in ("azure-devops", "github", "gitea"):
        raise ValueError("Unsupported PR policy provider")
    if "repository" in policy:
        parse_repository(policy["repository"])
    return policy


def parse_repository(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("pr.repository must be a provider repository slug")
    value = value.strip()
    if value and (value.count("/") != 1 or any(not part or part in (".", "..") for part in value.split("/"))
                  or any(ord(character) < 32 for character in value)):
        raise ValueError("pr.repository must be owner/name or project/repository")
    return value


def remember_checkout_free_pr(
    bindings: dict[str, PRConfig], name: str,
    machine_repo: dict[str, Any], related_pr: dict[str, Any],
) -> None:
    from . import config as cfg
    if "pr" in machine_repo:
        raw = cfg._deep_merge({"pr": related_pr}, machine_repo)
        bindings[name] = cfg._parse_pr(raw.get("pr"))


def control_plane_pr_map(*, strict: bool = False) -> dict[str, dict[str, Any]]:
    """Share discovery only within an explicitly scoped config acquisition."""
    from . import config as cfg
    from .config_acquisition import owner_call
    from .config_cache import memoize_in_scope

    return memoize_in_scope(
        owner_call,
        cfg._control_plane_related_pr_map, cfg._CONTROL_PLANE_PR_OWNER,
        source="control-plane-related-pr",
        **({"strict": True} if strict else {}),
    )


def resolve_related_binding(
    config: Config, repo_slug: str, *, include_control_plane: bool = True,
) -> tuple[RepoConfig | None, str, str]:
    from . import config as cfg
    entries = control_plane_pr_map() if include_control_plane else {}
    targets = dict(config.repos)
    targets.update({
        name: cfg.RepoConfig(anchor="", worktree_root="", default_branch="", pr=pr)
        for name, pr in getattr(config, "checkout_free_pr", {}).items()
    })
    matches: list[tuple[str, RepoConfig | dict[str, Any]]] = [
        (name, value) for name, value in targets.items() if value.pr.repository == repo_slug
    ]
    matches.extend((name, raw) for name, raw in entries.items() if name not in targets
                   and parse_repository(raw.get("repository", "")) == repo_slug)
    if len(matches) > 1:
        return None, "", "Multiple related definitions claim the same PR repository"
    if not matches:
        return None, "", ""
    name, raw = matches[0]
    if isinstance(raw, cfg.RepoConfig):
        if raw.pr.provider not in ("azure-devops", "github", "gitea"):
            return None, name, "The target PR binding needs an explicit supported provider"
        if raw.pr.provider != "github" and not raw.pr.api_base:
            return None, name, "The target PR binding needs its own hosting endpoint"
        return raw, name, ""
    if raw.get("provider") not in ("azure-devops", "github", "gitea"):
        return None, name, "The related PR binding needs an explicit supported provider"
    if raw["provider"] != "github" and not raw.get("api_base"):
        return None, name, "The related PR binding needs its own hosting endpoint"
    pr = cfg._parse_pr(raw)
    return cfg.RepoConfig(anchor="", worktree_root="", default_branch="", pr=pr), name, ""
