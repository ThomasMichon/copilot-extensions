"""Checkout-free repository matching, ADO slug canonicalization, and related-PR helpers."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .repository_contract import endpoint_matches, validate_repo_slug

_RELATED_CANDIDATES = (
    Path(".copilot-extensions") / "agent-worktrees" / "related.yaml",
    Path(".agent-worktrees") / "related.yaml",
)
_ADO_ORG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def api_bases_match(protocol: str | None, left: str, right: str) -> bool:
    """Compare normalized API base URLs with provider-aware equivalence (e.g. ADO org aliases)."""
    if left == right:
        return True
    if protocol is not None and left and right:
        return endpoint_matches(protocol, left, right)
    return False


def normalize_ado_three_part_repo(
    raw_repo: str,
    explicit_proto: str | None,
    explicit_api: str,
    *,
    validate_api_base: Callable[[str], str],
) -> tuple[str, str]:
    """Canonicalize explicit Azure DevOps ``<org>/<Project>/<repo>`` into ``(<Project>/<repo>, api_base)``."""
    if raw_repo.count("/") != 2:
        return raw_repo, explicit_api
    if explicit_proto != "azure-devops":
        raise ValueError(
            f"cannot resolve three-part repository slug ({raw_repo!r}); "
            "pass --repo owner/name (for Azure DevOps, pass --repo '<Project>/<repo>' "
            "with --protocol azure-devops and --api-base https://dev.azure.com/<org> or -p <project>)"
        )
    org, project, name = raw_repo.split("/")
    canonical_slug = f"{project}/{name}"
    if (
        not org
        or not _ADO_ORG_RE.fullmatch(org.lower())
        or not validate_repo_slug(canonical_slug, provider="azure-devops")
    ):
        raise ValueError(
            f"invalid Azure DevOps repository slug ({raw_repo!r}); "
            "expected '<Project>/<repo>' or '<org>/<Project>/<repo>'"
        )
    derived_api = validate_api_base(f"https://dev.azure.com/{org}")
    if explicit_api and not api_bases_match("azure-devops", explicit_api, derived_api):
        raise ValueError(
            f"conflicting Azure DevOps organization between --repo {raw_repo!r} "
            f"and --api-base {explicit_api!r}"
        )
    return canonical_slug, explicit_api or derived_api


def merge_pr_section(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    normalize_protocol: Callable[[object], Any],
    validate_api_base: Callable[[str], str],
    base_default_proto: str | None = None,
    base_default_api: str = "",
) -> dict[str, Any]:
    """Merge PR config layers while clearing inherited credentials on provider/endpoint changes."""
    merged = dict(base)
    base_proto = normalize_protocol(base.get("provider")) or base_default_proto
    over_has_proto = "provider" in overlay and overlay["provider"] is not None
    over_proto = normalize_protocol(overlay["provider"]) if over_has_proto else None
    effective_over_proto = over_proto or ((base_default_proto or "github") if over_has_proto else None)
    proto_changed = (
        over_has_proto
        and base_proto is not None
        and (effective_over_proto is None or effective_over_proto != base_proto)
    )

    base_api_raw = str(base.get("api_base") or "").strip() or base_default_api.strip()
    over_has_api = "api_base" in overlay and overlay["api_base"] is not None
    over_api_raw = str(overlay["api_base"]).strip() if over_has_api else ""
    effective_over_api = over_api_raw or (base_default_api.strip() if over_has_api else "")
    api_changed = False
    if over_has_api and base_api_raw:
        if not effective_over_api:
            api_changed = True
        else:
            try:
                b_api = validate_api_base(base_api_raw)
                o_api = validate_api_base(effective_over_api)
                api_changed = not api_bases_match(over_proto or base_proto, b_api, o_api)
            except ValueError:
                api_changed = True
    if proto_changed or api_changed:
        merged.pop("token_command", None)
        merged.pop("token_env", None)
    for key, value in overlay.items():
        if value is not None:
            merged[key] = value
    return merged


def _load_related_pr_from_root(
    root: Path, *, load_yaml: Callable[[Path], dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    for rel in _RELATED_CANDIDATES:
        candidate = root / rel
        if not candidate.is_file():
            continue
        data = load_yaml(candidate)
        related = data.get("related")
        if not isinstance(related, dict):
            continue
        out: dict[str, dict[str, Any]] = {}
        for name, entry in related.items():
            if isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("pr"), dict):
                # Committed related.yaml carries endpoint/policy metadata, never arbitrary shell token commands.
                sanitized = {
                    k: v for k, v in entry["pr"].items()
                    if k not in {"token_command", "token_env"}
                }
                if sanitized:
                    out[name] = sanitized
        return out
    return {}


def _resolve_knowledge_root(
    raw_knowledge: object,
    *,
    registered_entries: list[tuple[str, dict[str, Any]]],
    platform: str,
    platform_anchor_from_meta: Callable[..., Path | None],
) -> Path | None:
    if not isinstance(raw_knowledge, str) or not raw_knowledge.strip():
        return None
    token = raw_knowledge.strip()
    direct = Path(token).expanduser()
    if direct.is_dir():
        return direct
    for name, meta in registered_entries:
        if name.casefold() == token.casefold():
            anchor = platform_anchor_from_meta(meta, platform=platform)
            if anchor is not None and anchor.is_dir():
                return anchor
    return None


def load_control_plane_related_pr(
    checkout: Path | None,
    *,
    checkout_slug: str | None,
    checkout_proto: str | None,
    checkout_api: str,
    home: Path,
    worktrees_home: Path,
    mode: str,
    gitea_hosts: frozenset[str],
    platform: str,
) -> dict[str, dict[str, Any]]:
    """Read checkout-free ``related.<name>.pr`` bindings only from an approved registered control plane."""
    if checkout is None or not checkout.is_dir() or not checkout_slug:
        return {}
    from . import repo_config as rc

    registered_entries = rc._iter_registered_repos(worktrees_home)
    norm_checkout_api = rc._validate_api_base(checkout_api) if checkout_api else ""
    cp_project = ""
    for name, meta in registered_entries:
        remote = str(meta.get("remote") or meta.get("url") or meta.get("origin") or "")
        slug, reg_proto, reg_api = rc.parse_remote_slug_and_protocol(remote, gitea_hosts=gitea_hosts)
        if not slug or slug.casefold() != checkout_slug.casefold():
            continue
        if checkout_proto is not None and reg_proto is not None and reg_proto != checkout_proto:
            continue
        norm_reg_api = rc._validate_api_base(reg_api) if reg_api else ""
        if norm_checkout_api and norm_reg_api and not api_bases_match(
            reg_proto or checkout_proto, norm_reg_api, norm_checkout_api,
        ):
            continue
        cp_project = name
        break
    if not cp_project:
        return {}
    merged = _load_related_pr_from_root(checkout, load_yaml=rc._load_yaml)
    proj_dir = rc._project_config_dir(cp_project, home=home, worktrees_home=worktrees_home, mode=mode)
    proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
    knowledge_root = _resolve_knowledge_root(
        proj_cfg.get("knowledge_repo") or proj_cfg.get("state_root"),
        registered_entries=registered_entries,
        platform=platform,
        platform_anchor_from_meta=rc._platform_anchor_from_meta,
    )
    if knowledge_root is not None:
        overlay = _load_related_pr_from_root(knowledge_root, load_yaml=rc._load_yaml)
        for name, pr_block in overlay.items():
            existing = merged.get(name)
            merged[name] = rc._merge_pr_section(existing, pr_block) if existing else pr_block
    return merged


def lookup_related_pr(related_pr_map: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    direct = related_pr_map.get(name)
    if direct is not None:
        return direct
    name_cf = name.casefold()
    for key, val in related_pr_map.items():
        if key.casefold() == name_cf:
            return val
    return {}


def resolve_project_binding(
    project: str,
    *,
    home: Path,
    worktrees_home: Path,
    mode: str,
    gitea_hosts: frozenset[str],
    platform: str,
    related_pr_map: dict[str, dict[str, Any]],
) -> tuple[str, str | None, str]:
    """Resolve ``(repo_slug, protocol, api_base)`` for an explicit ``--project`` registration."""
    from . import repo_config as rc

    proj_cf = project.casefold()
    proj_dir = rc._project_config_dir(project, home=home, worktrees_home=worktrees_home, mode=mode)
    proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
    machine_repo = rc._repo_override_block(proj_cfg, repo="", project_name=project)
    rel_pr = lookup_related_pr(related_pr_map, project)

    matched_meta: dict[str, Any] = {}
    for name, meta in rc._iter_registered_repos(worktrees_home):
        if name.casefold() == proj_cf:
            matched_meta = meta
            break

    raw_meta_pr = matched_meta.get("pr")
    meta_pr: dict[str, Any] = raw_meta_pr if isinstance(raw_meta_pr, dict) else {}
    raw_repo_pr = machine_repo.get("pr")
    repo_pr: dict[str, Any] = raw_repo_pr if isinstance(raw_repo_pr, dict) else {}
    raw_proj_pr = proj_cfg.get("pr")
    proj_pr: dict[str, Any] = raw_proj_pr if isinstance(raw_proj_pr, dict) else {}

    remote = str(
        machine_repo.get("remote")
        or matched_meta.get("remote")
        or matched_meta.get("url")
        or matched_meta.get("origin")
        or ""
    )
    if not remote and matched_meta:
        anchor = rc._platform_anchor_from_meta(matched_meta, platform=platform)
        if anchor is not None and anchor.is_dir():
            remote = rc._read_git_origin_url(anchor)
    remote_slug, remote_proto, remote_api = rc.parse_remote_slug_and_protocol(
        remote, gitea_hosts=gitea_hosts,
    )

    resolved_slug = ""
    for pr_block in (repo_pr, proj_pr, rel_pr, meta_pr):
        explicit = str(pr_block.get("repository") or "").strip()
        if explicit:
            resolved_slug = explicit
            break
    if not resolved_slug:
        resolved_slug = remote_slug or ""

    resolved_proto = (
        rc.normalize_protocol(repo_pr.get("provider"))
        or rc.normalize_protocol(proj_pr.get("provider"))
        or rc.normalize_protocol(rel_pr.get("provider"))
        or rc.normalize_protocol(meta_pr.get("provider"))
        or remote_proto
    )
    raw_api = str(
        repo_pr.get("api_base")
        or proj_pr.get("api_base")
        or rel_pr.get("api_base")
        or meta_pr.get("api_base")
        or remote_api
        or ""
    ).strip()
    try:
        resolved_api = rc._validate_api_base(raw_api) if raw_api else ""
    except ValueError:
        resolved_api = ""
    return resolved_slug, resolved_proto, resolved_api


def resolve_repo_slug_for_project(
    project: str,
    *,
    home: Path,
    worktrees_home: Path,
    mode: str,
    gitea_hosts: frozenset[str],
    platform: str,
    related_pr_map: dict[str, dict[str, Any]],
) -> str:
    slug, _, _ = resolve_project_binding(
        project,
        home=home,
        worktrees_home=worktrees_home,
        mode=mode,
        gitea_hosts=gitea_hosts,
        platform=platform,
        related_pr_map=related_pr_map,
    )
    return slug


@dataclass(frozen=True)
class MatchedRegistration:
    project: str = ""
    anchor: Path | None = None
    remote: str = ""
    default_branch: str = ""
    registry_pr: dict[str, Any] | None = None
    related_pr: dict[str, Any] | None = None


def match_registered_repo(
    repo: str,
    *,
    home: Path,
    worktrees_home: Path,
    mode: str,
    project: str | None,
    gitea_hosts: frozenset[str],
    platform: str,
    expected_protocol: str | None = None,
    expected_api_base: str = "",
    related_pr_map: dict[str, dict[str, Any]] | None = None,
) -> MatchedRegistration:
    """Match ``repo`` to its registered project/related binding, refusing ambiguous ties."""
    from . import repo_config as rc

    target_cf = repo.casefold()
    norm_expected_api = rc._validate_api_base(expected_api_base) if expected_api_base else ""
    rel_map = related_pr_map or {}
    best_score = 0
    best_matches: list[MatchedRegistration] = []
    explicit_project_conflict = False

    candidates: list[tuple[str, dict[str, Any]]] = list(rc._iter_registered_repos(worktrees_home))
    seen_names = {name.casefold() for name, _ in candidates}
    for rel_name in rel_map:
        if rel_name.casefold() not in seen_names:
            seen_names.add(rel_name.casefold())
            candidates.append((rel_name, {}))

    for name, meta in candidates:
        proj_dir = rc._project_config_dir(name, home=home, worktrees_home=worktrees_home, mode=mode)
        proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
        machine_repo = rc._repo_override_block(proj_cfg, repo=repo, project_name=name)

        anchor: Path | None = None
        for raw_anchor in (machine_repo.get("anchor"), proj_cfg.get("anchor")):
            if isinstance(raw_anchor, str) and raw_anchor.strip():
                anchor = Path(raw_anchor.strip()).expanduser()
                break
        if anchor is None:
            anchor = rc._platform_anchor_from_meta(meta, platform=platform)

        remote = str(
            machine_repo.get("remote")
            or meta.get("remote")
            or meta.get("url")
            or meta.get("origin")
            or ""
        )
        if not remote and anchor is not None and anchor.is_dir():
            remote = rc._read_git_origin_url(anchor)
        slug, remote_proto, remote_api = rc.parse_remote_slug_and_protocol(
            remote, gitea_hosts=gitea_hosts,
        )

        raw_meta_pr = meta.get("pr")
        meta_pr: dict[str, Any] = raw_meta_pr if isinstance(raw_meta_pr, dict) else {}
        rel_pr = lookup_related_pr(rel_map, name)
        raw_proj_pr = proj_cfg.get("pr")
        proj_pr: dict[str, Any] = raw_proj_pr if isinstance(raw_proj_pr, dict) else {}
        raw_repo_pr = machine_repo.get("pr")
        repo_pr: dict[str, Any] = raw_repo_pr if isinstance(raw_repo_pr, dict) else {}
        explicit_repo = str(
            repo_pr.get("repository")
            or proj_pr.get("repository")
            or rel_pr.get("repository")
            or meta_pr.get("repository")
            or ""
        )
        reg_branch = str(meta.get("default_branch") or "").strip()

        entry_proto = (
            rc.normalize_protocol(repo_pr.get("provider"))
            or rc.normalize_protocol(proj_pr.get("provider"))
            or rc.normalize_protocol(rel_pr.get("provider"))
            or rc.normalize_protocol(meta_pr.get("provider"))
            or remote_proto
        )
        entry_api_raw = str(
            repo_pr.get("api_base")
            or proj_pr.get("api_base")
            or rel_pr.get("api_base")
            or meta_pr.get("api_base")
            or remote_api
            or ""
        )
        try:
            entry_api = rc._validate_api_base(entry_api_raw) if entry_api_raw else ""
        except ValueError:
            entry_api = ""

        slug_matches = (
            (explicit_repo and explicit_repo.casefold() == target_cf)
            or (slug and slug.casefold() == target_cf)
        )
        if not slug_matches:
            continue
        is_explicit_project = bool(project and name.casefold() == project.casefold())
        proto_conflicts = (
            expected_protocol is not None
            and entry_proto is not None
            and entry_proto != expected_protocol
        )
        eff_cmp_proto = entry_proto or expected_protocol
        api_matches = (
            not norm_expected_api
            or not entry_api
            or api_bases_match(eff_cmp_proto, entry_api, norm_expected_api)
        )
        if proto_conflicts or not api_matches:
            if is_explicit_project:
                explicit_project_conflict = True
            continue
        if is_explicit_project:
            score = 5
        elif (
            (expected_protocol is not None and entry_proto == expected_protocol)
            and (not norm_expected_api or (entry_api and api_bases_match(eff_cmp_proto, entry_api, norm_expected_api)))
        ):
            score = 4
        elif norm_expected_api and entry_api and api_bases_match(eff_cmp_proto, entry_api, norm_expected_api):
            score = 4
        else:
            score = 3

        candidate = MatchedRegistration(
            project=name,
            anchor=anchor,
            remote=remote,
            default_branch=reg_branch,
            registry_pr=meta_pr or None,
            related_pr=rel_pr or None,
        )
        if score > best_score:
            best_score = score
            best_matches = [candidate]
        elif score == best_score:
            if not any(existing.project.casefold() == name.casefold() for existing in best_matches):
                best_matches.append(candidate)

    if explicit_project_conflict and best_score < 5:
        return MatchedRegistration()
    if len(best_matches) > 1:
        names = ", ".join(sorted(item.project for item in best_matches))
        hint = (
            "pass --project to disambiguate"
            if expected_protocol is not None and norm_expected_api
            else "pass --project, --protocol, or --api-base to disambiguate"
        )
        raise ValueError(
            f"ambiguous repository {repo!r} matches multiple registered projects ({names}); {hint}"
        )
    if len(best_matches) == 1:
        return best_matches[0]
    if project and not explicit_project_conflict:
        proj_dir = rc._project_config_dir(project, home=home, worktrees_home=worktrees_home, mode=mode)
        proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
        machine_repo = rc._repo_override_block(proj_cfg, repo=repo, project_name=project)
        anchor_raw = machine_repo.get("anchor") or proj_cfg.get("anchor")
        anchor = Path(str(anchor_raw)).expanduser() if isinstance(anchor_raw, str) and anchor_raw else None
        remote = str(machine_repo.get("remote") or "")
        if not remote and anchor is not None and anchor.is_dir():
            remote = rc._read_git_origin_url(anchor)
        slug, remote_proto, remote_api = rc.parse_remote_slug_and_protocol(
            remote, gitea_hosts=gitea_hosts,
        )
        rel_pr_fb = lookup_related_pr(rel_map, project)
        raw_proj_pr = proj_cfg.get("pr")
        proj_pr_fb: dict[str, Any] = raw_proj_pr if isinstance(raw_proj_pr, dict) else {}
        raw_repo_pr = machine_repo.get("pr")
        repo_pr_fb: dict[str, Any] = raw_repo_pr if isinstance(raw_repo_pr, dict) else {}
        explicit_repo = str(
            repo_pr_fb.get("repository")
            or proj_pr_fb.get("repository")
            or rel_pr_fb.get("repository")
            or ""
        )
        entry_proto = (
            rc.normalize_protocol(repo_pr_fb.get("provider"))
            or rc.normalize_protocol(proj_pr_fb.get("provider"))
            or rc.normalize_protocol(rel_pr_fb.get("provider"))
            or remote_proto
        )
        entry_api_raw = str(
            repo_pr_fb.get("api_base")
            or proj_pr_fb.get("api_base")
            or rel_pr_fb.get("api_base")
            or remote_api
            or ""
        )
        try:
            entry_api = rc._validate_api_base(entry_api_raw) if entry_api_raw else ""
        except ValueError:
            entry_api = ""
        eff_cmp_proto = entry_proto or expected_protocol
        if (
            ((explicit_repo and explicit_repo.casefold() == target_cf) or (slug and slug.casefold() == target_cf))
            and (expected_protocol is None or entry_proto is None or entry_proto == expected_protocol)
            and (not norm_expected_api or not entry_api or api_bases_match(eff_cmp_proto, entry_api, norm_expected_api))
        ):
            return MatchedRegistration(
                project=project,
                anchor=anchor,
                remote=remote,
                related_pr=rel_pr_fb or None,
            )
    return MatchedRegistration()
