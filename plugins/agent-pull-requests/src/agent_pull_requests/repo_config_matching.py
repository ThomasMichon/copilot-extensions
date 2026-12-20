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


def _github_default_api(protocol: str | None, api_base: str) -> str:
    """Normalize an implicit public GitHub endpoint to ``https://github.com`` for comparisons."""
    if api_base:
        return api_base
    return "https://github.com" if protocol == "github" else ""


def api_bases_match(protocol: str | None, left: str, right: str) -> bool:
    """Compare normalized API base URLs with provider-aware equivalence (GitHub/GHE & ADO org aliases)."""
    if left == right:
        return True
    if protocol == "github":
        from .protocol_github import github_endpoints

        try:
            # Equivalence requires identical canonical REST and GraphQL routes from github_endpoints().
            return github_endpoints(left) == github_endpoints(right)
        except ValueError:
            return False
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


def _effective_endpoint(
    proto: str | None,
    raw_api: str,
    validate_api_base: Callable[[str], str],
) -> str:
    cleaned = raw_api.strip()
    if cleaned:
        return validate_api_base(cleaned)
    if proto in (None, "github"):
        return "https://github.com"
    return ""


def merge_pr_section(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    normalize_protocol: Callable[[object], Any],
    validate_api_base: Callable[[str], str],
    base_default_proto: str | None = None,
    base_default_api: str = "",
    overlay_default_proto: str | None = None,
    overlay_default_api: str | None = None,
) -> dict[str, Any]:
    """Merge PR config layers while clearing inherited credentials on provider/endpoint changes."""
    merged = dict(base)
    has_base_creds = bool(base.get("token_command") or base.get("token_env"))
    base_proto = (
        normalize_protocol(base.get("provider"))
        or base_default_proto
        or ("github" if has_base_creds else None)
    )
    eff_over_default_proto = overlay_default_proto if overlay_default_proto is not None else base_default_proto
    eff_over_default_api = overlay_default_api if overlay_default_api is not None else base_default_api
    over_has_proto = "provider" in overlay and overlay["provider"] is not None
    over_proto = normalize_protocol(overlay["provider"]) if over_has_proto else None
    effective_over_proto = over_proto or ((eff_over_default_proto or "github") if over_has_proto else None)
    proto_changed = (
        over_has_proto
        and base_proto is not None
        and (effective_over_proto is None or effective_over_proto != base_proto)
    )

    base_api_raw = str(base.get("api_base") or "").strip() or base_default_api.strip()
    over_has_api = "api_base" in overlay and overlay["api_base"] is not None
    over_api_raw = str(overlay["api_base"]).strip() if over_has_api else ""
    effective_over_api = over_api_raw or (eff_over_default_api.strip() if over_has_api else "")
    api_changed = False
    if over_has_api:
        cmp_base_proto = base_proto or ("github" if ("token_command" in base or "token_env" in base or base_api_raw) else None)
        cmp_over_proto = effective_over_proto or cmp_base_proto
        try:
            b_api = _effective_endpoint(cmp_base_proto, base_api_raw, validate_api_base)
            o_api = _effective_endpoint(cmp_over_proto, effective_over_api, validate_api_base)
            if b_api and o_api:
                api_changed = not api_bases_match(cmp_over_proto, b_api, o_api)
            elif b_api != o_api:
                api_changed = True
        except ValueError:
            api_changed = True
    if proto_changed or api_changed:
        merged.pop("token_command", None)
        merged.pop("token_env", None)
    for key, value in overlay.items():
        if value is not None:
            merged[key] = value
    return merged


def _deep_merge_plain(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if value is None:
            continue
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge_plain(existing, value)
        else:
            merged[key] = value
    return merged


def merge_project_config_layer(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    normalize_protocol: Callable[[object], Any],
    validate_api_base: Callable[[str], str],
    parse_remote: Callable[[str], tuple[str | None, Any, str]],
) -> dict[str, Any]:
    """Merge ``config.d/*.yaml`` and ``config.yaml`` while isolating PR credentials on endpoint changes."""
    merged = dict(base)
    for key, value in overlay.items():
        if value is None:
            continue
        existing = merged.get(key)
        if key == "pr" and isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = merge_pr_section(
                existing, value, normalize_protocol=normalize_protocol, validate_api_base=validate_api_base,
            )
        elif key == "repos" and isinstance(existing, dict) and isinstance(value, dict):
            repos_merged = dict(existing)
            for repo_key, over_entry in value.items():
                if over_entry is None:
                    continue
                base_entry = repos_merged.get(repo_key)
                if not (isinstance(base_entry, dict) and isinstance(over_entry, dict)):
                    repos_merged[repo_key] = over_entry
                    continue
                entry_out = _deep_merge_plain(
                    {k: v for k, v in base_entry.items() if k != "pr"},
                    {k: v for k, v in over_entry.items() if k != "pr"},
                )
                base_rem = str(base_entry.get("remote") or "")
                over_rem = str(over_entry.get("remote") or base_rem)
                _, b_r_proto, b_r_api = parse_remote(base_rem)
                _, o_r_proto, o_r_api = parse_remote(over_rem)
                base_pr = dict(base_entry["pr"]) if isinstance(base_entry.get("pr"), dict) else None
                over_pr = over_entry.get("pr") if isinstance(over_entry.get("pr"), dict) else None
                if base_pr is not None and over_entry.get("remote") and over_rem != base_rem:
                    if not str(base_pr.get("api_base") or "").strip():
                        b_eff_proto = normalize_protocol(base_pr.get("provider")) or b_r_proto
                        o_eff_proto = o_r_proto or b_eff_proto
                        try:
                            b_eff_api = _effective_endpoint(b_eff_proto, b_r_api, validate_api_base)
                            o_eff_api = _effective_endpoint(o_eff_proto, o_r_api, validate_api_base)
                        except ValueError:
                            b_eff_api, o_eff_api = "", "mismatch"
                        if (b_eff_proto is not None and o_eff_proto is not None and b_eff_proto != o_eff_proto) or (
                            (bool(b_eff_api) or bool(o_eff_api))
                            and not api_bases_match(o_eff_proto or b_eff_proto, b_eff_api, o_eff_api)
                        ):
                            base_pr.pop("token_command", None)
                            base_pr.pop("token_env", None)
                if base_pr is not None and over_pr is not None:
                    entry_out["pr"] = merge_pr_section(
                        base_pr,
                        over_pr,
                        normalize_protocol=normalize_protocol,
                        validate_api_base=validate_api_base,
                        base_default_proto=b_r_proto,
                        base_default_api=b_r_api,
                        overlay_default_proto=o_r_proto,
                        overlay_default_api=o_r_api,
                    )
                elif over_pr is not None:
                    entry_out["pr"] = dict(over_pr)
                elif base_pr is not None:
                    entry_out["pr"] = base_pr
                repos_merged[repo_key] = entry_out
            merged[key] = repos_merged
        elif isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge_plain(existing, value)
        else:
            merged[key] = value
    return merged


def _layer_endpoint(
    layer_obj: dict[str, Any],
    layer_r_proto: str | None,
    layer_r_api: str,
    *,
    repo_explicit_proto: str | None,
    repo_explicit_api: str,
    normalize_protocol: Callable[[object], Any],
    validate_api_base: Callable[[str], str],
) -> tuple[str | None, str]:
    proto = normalize_protocol(layer_obj.get("provider")) or repo_explicit_proto or layer_r_proto
    raw_api = str(layer_obj.get("api_base") or "").strip() or repo_explicit_api or layer_r_api
    try:
        api = _effective_endpoint(proto, raw_api, validate_api_base)
    except ValueError:
        api = ""
    return proto, api


def layer_pr_sections(
    *,
    global_cfg: dict[str, Any],
    matched: MatchedRegistration,
    inrepo_cfg: dict[str, Any],
    inrepo_src: str,
    project_cfg: dict[str, Any],
    machine_repo: dict[str, Any],
    inferred_proto: str | None,
    inferred_api: str,
    gitea_hosts: frozenset[str],
    inrepo_remote: str = "",
) -> tuple[dict[str, Any], str]:
    """Layer PR config sections in canonical precedence while isolating credentials per binding."""
    from . import repo_config as rc

    merged_pr: dict[str, Any] = {}
    source = "inferred"
    cred_bindings: dict[str, tuple[str | None, str]] = {}

    if isinstance(global_cfg.get("pr"), dict):
        merged_pr = rc._merge_pr_section(merged_pr, global_cfg["pr"])
        source = "global"
        g_proto = rc.normalize_protocol(merged_pr.get("provider")) or "github"
        g_api_raw = str(merged_pr.get("api_base") or "").strip()
        g_api = _effective_endpoint(g_proto, g_api_raw, rc._validate_api_base)
        # Compare global credentials against the effective repo-scoped binding (after explicit
        # registry/inrepo/related/project api_base overrides) rather than only the raw Git remote.
        repo_scoped_pr: dict[str, Any] = {}
        for candidate_layer in (
            matched.registry_pr,
            inrepo_cfg.get("pr"),
            matched.related_pr,
            project_cfg.get("pr"),
            machine_repo.get("pr"),
        ):
            if isinstance(candidate_layer, dict):
                repo_scoped_pr = rc._merge_pr_section(
                    repo_scoped_pr,
                    candidate_layer,
                    base_default_proto=inferred_proto,
                    base_default_api=inferred_api,
                    overlay_default_proto=inferred_proto,
                    overlay_default_api=inferred_api,
                )
        target_proto = rc.normalize_protocol(repo_scoped_pr.get("provider")) or inferred_proto
        target_api_raw = str(repo_scoped_pr.get("api_base") or "").strip() or inferred_api
        try:
            eff_target_api = (
                _effective_endpoint(target_proto or g_proto, target_api_raw, rc._validate_api_base)
                if (target_proto is not None or target_api_raw)
                else ""
            )
        except ValueError:
            eff_target_api = ""
        remote_proto_mismatch = target_proto is not None and target_proto != g_proto
        remote_api_mismatch = bool(eff_target_api) and (
            not g_api or not api_bases_match(target_proto or g_proto, g_api, eff_target_api)
        )
        if remote_proto_mismatch or remote_api_mismatch:
            merged_pr.pop("token_command", None)
            merged_pr.pop("token_env", None)
            if remote_proto_mismatch:
                merged_pr.pop("provider", None)
                merged_pr.pop("api_base", None)
            elif remote_api_mismatch and matched.project:
                merged_pr.pop("api_base", None)
        for cred_field in ("token_command", "token_env"):
            if merged_pr.get(cred_field):
                cred_bindings[cred_field] = (g_proto, g_api)

    repo_explicit_proto: str | None = None
    repo_explicit_api = ""

    def _apply_layer(
        layer_obj: object,
        next_source: str,
        layer_r_proto: str | None,
        layer_r_api: str,
    ) -> None:
        nonlocal merged_pr, source, repo_explicit_proto, repo_explicit_api
        if not isinstance(layer_obj, dict):
            return
        active_binding = cred_bindings.get("token_command") or cred_bindings.get("token_env")
        if active_binding is not None:
            d_proto, d_api = active_binding
        elif source == "global":
            d_proto, d_api = "github", ""
        else:
            d_proto, d_api = layer_r_proto, layer_r_api
        merged_pr = rc._merge_pr_section(
            merged_pr,
            layer_obj,
            base_default_proto=d_proto,
            base_default_api=d_api,
            overlay_default_proto=layer_r_proto,
            overlay_default_api=layer_r_api,
        )
        source = next_source
        if "provider" in layer_obj and layer_obj["provider"] is not None:
            repo_explicit_proto = rc.normalize_protocol(layer_obj["provider"])
        if "api_base" in layer_obj and layer_obj["api_base"] is not None:
            repo_explicit_api = str(layer_obj["api_base"]).strip()
        layer_bound: tuple[str | None, str] | None = None
        for cred_field in ("token_command", "token_env"):
            if layer_obj.get(cred_field):
                if layer_bound is None:
                    layer_bound = _layer_endpoint(
                        layer_obj,
                        layer_r_proto,
                        layer_r_api,
                        repo_explicit_proto=repo_explicit_proto,
                        repo_explicit_api=repo_explicit_api,
                        normalize_protocol=rc.normalize_protocol,
                        validate_api_base=rc._validate_api_base,
                    )
                cred_bindings[cred_field] = layer_bound
            elif not merged_pr.get(cred_field):
                cred_bindings.pop(cred_field, None)

    def _clear_creds_if_endpoint_shifted() -> None:
        for cred_field in ("token_command", "token_env"):
            if not merged_pr.get(cred_field):
                cred_bindings.pop(cred_field, None)
                continue
            c_proto, c_api = cred_bindings.get(cred_field, (None, ""))
            final_proto = rc.normalize_protocol(merged_pr.get("provider")) or inferred_proto or c_proto
            explicit_merged_api = str(merged_pr.get("api_base") or "").strip()
            final_api_raw = explicit_merged_api or inferred_api
            try:
                final_api = _effective_endpoint(final_proto, final_api_raw, rc._validate_api_base)
            except ValueError:
                final_api = ""
            proto_shifted = (
                c_proto is not None and final_proto is not None and c_proto != final_proto
            )
            api_shifted = (bool(c_api) or bool(final_api)) and not api_bases_match(
                final_proto or c_proto, c_api, final_api,
            )
            if proto_shifted or api_shifted:
                merged_pr.pop(cred_field, None)
                cred_bindings.pop(cred_field, None)

    reg_remote = matched.registry_remote
    eff_inrepo_remote = inrepo_remote or reg_remote
    eff_proj_remote = matched.project_remote or reg_remote or eff_inrepo_remote

    _, reg_r_proto, reg_r_api = rc.parse_remote_slug_and_protocol(reg_remote, gitea_hosts=gitea_hosts)
    _, inrepo_r_proto, inrepo_r_api = rc.parse_remote_slug_and_protocol(
        eff_inrepo_remote, gitea_hosts=gitea_hosts,
    )
    _, proj_r_proto, proj_r_api = rc.parse_remote_slug_and_protocol(
        eff_proj_remote, gitea_hosts=gitea_hosts,
    )

    for layer_obj, next_source, lr_proto, lr_api in (
        (matched.registry_pr, "registry", reg_r_proto, reg_r_api),
        (inrepo_cfg.get("pr"), inrepo_src or "inrepo", inrepo_r_proto, inrepo_r_api),
        (matched.related_pr, "related", reg_r_proto or inrepo_r_proto, reg_r_api or inrepo_r_api),
        (project_cfg.get("pr"), "project", proj_r_proto, proj_r_api),
    ):
        _apply_layer(layer_obj, next_source, lr_proto, lr_api)

    # Clear lower-layer credentials if a higher remote/anchor or endpoint override changed the effective
    # endpoint (including when global pr.api_base was inherited or repos.<name> defines only remote/anchor).
    _clear_creds_if_endpoint_shifted()
    _apply_layer(machine_repo.get("pr"), "project", inferred_proto, inferred_api)
    _clear_creds_if_endpoint_shifted()

    if source == "inferred" and matched.project and (inferred_proto is not None or bool(inferred_api)):
        source = "registry"
    return merged_pr, source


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
                # Preserve explicitly declared empty `pr: {}` blocks so higher overlays clear inherited defaults.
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
    for name, meta in registered_entries:
        if name.casefold() == token.casefold():
            anchor = platform_anchor_from_meta(meta, platform=platform)
            return anchor if anchor is not None and anchor.is_dir() else None
    direct = Path(token).expanduser()
    if direct.is_absolute() and direct.is_dir():
        return direct
    return None


def _git_common_dir(checkout: Path) -> Path | None:
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if text.startswith("gitdir:"):
            raw_dir = Path(text.split(":", 1)[1].strip())
            resolved = raw_dir if raw_dir.is_absolute() else (checkout / raw_dir).resolve()
            commondir = resolved / "commondir"
            if commondir.is_file():
                try:
                    common = Path(commondir.read_text(encoding="utf-8").strip())
                    return (common if common.is_absolute() else (resolved / common)).resolve()
                except (OSError, UnicodeError):
                    return resolved
            return resolved
    return None


def _load_one_control_plane_related_pr(
    cp_project: str,
    root: Path,
    *,
    registered_entries: list[tuple[str, dict[str, Any]]],
    home: Path,
    worktrees_home: Path,
    mode: str,
    platform: str,
) -> dict[str, dict[str, Any]]:
    from . import repo_config as rc

    merged = _load_related_pr_from_root(root, load_yaml=rc._load_yaml)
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
            # Explicit pr blocks (including pr: {}) replace inherited lower related pr blocks wholesale.
            for existing_key in [k for k in merged if k.casefold() == name.casefold()]:
                del merged[existing_key]
            if pr_block:
                merged[name] = pr_block
    return {name: block for name, block in merged.items() if block}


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
    """Read checkout-free ``related.<name>.pr`` bindings only from approved registered control planes."""
    from . import repo_config as rc

    registered_entries = rc._iter_registered_repos(worktrees_home)
    if not registered_entries:
        return {}
    norm_checkout_api = rc._validate_api_base(checkout_api) if checkout_api else ""
    checkout_resolved = checkout.resolve() if checkout is not None and checkout.is_dir() else None
    checkout_git_common = _git_common_dir(checkout_resolved) if checkout_resolved is not None else None
    path_matched: list[str] = []
    anchors_by_project: list[tuple[str, Path]] = []
    seen_cp: set[str] = set()
    for name, meta in registered_entries:
        if name.casefold() in seen_cp:
            continue
        seen_cp.add(name.casefold())
        ident = _resolve_entry_identity(
            name,
            meta,
            repo=checkout_slug or "",
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map={},
        )
        if ident.anchor is not None and ident.anchor.is_dir():
            anchor_resolved = ident.anchor.resolve()
            anchors_by_project.append((name, anchor_resolved))
            if checkout_resolved is not None and checkout_slug:
                slug_ok = (
                    (ident.explicit_repo and ident.explicit_repo.casefold() == checkout_slug.casefold())
                    or (ident.remote_slug and ident.remote_slug.casefold() == checkout_slug.casefold())
                )
                if not slug_ok:
                    continue
                if checkout_proto is not None and ident.entry_proto is not None and ident.entry_proto != checkout_proto:
                    continue
                eff_checkout_api = _github_default_api(checkout_proto, norm_checkout_api)
                eff_entry_api = _github_default_api(ident.entry_proto, ident.entry_api)
                if eff_checkout_api and eff_entry_api and not api_bases_match(
                    ident.entry_proto or checkout_proto, eff_entry_api, eff_checkout_api,
                ):
                    continue
                if checkout_resolved == anchor_resolved or (
                    checkout_git_common is not None and _git_common_dir(anchor_resolved) == checkout_git_common
                ):
                    path_matched.append(name)
    if len(path_matched) == 1 and checkout_resolved is not None:
        return _load_one_control_plane_related_pr(
            path_matched[0],
            checkout_resolved,
            registered_entries=registered_entries,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            platform=platform,
        )
    if len(path_matched) > 1:
        return {}
    # Outside any registered control-plane checkout (e.g. background daemon polling), recover approved
    # related.yaml bindings solely from registered control-plane anchors without trusting CWD.
    aggregated: dict[str, dict[str, Any]] = {}
    owners: dict[str, str] = {}
    for cp_name, anchor_dir in anchors_by_project:
        cp_map = _load_one_control_plane_related_pr(
            cp_name,
            anchor_dir,
            registered_entries=registered_entries,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            platform=platform,
        )
        for rel_name, pr_block in cp_map.items():
            existing_key = next((k for k in aggregated if k.casefold() == rel_name.casefold()), None)
            if existing_key is None:
                aggregated[rel_name] = pr_block
                owners[rel_name.casefold()] = cp_name
            elif aggregated[existing_key] != pr_block:
                # Preserve conflicting definitions under distinct names so matcher fails closed as ambiguous.
                prev_owner = owners.pop(existing_key.casefold(), "")
                prev_block = aggregated.pop(existing_key)
                if prev_owner:
                    aggregated[f"{prev_owner}:{existing_key}"] = prev_block
                aggregated[f"{cp_name}:{rel_name}"] = pr_block
    return aggregated


def lookup_related_pr(related_pr_map: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    direct = related_pr_map.get(name)
    if direct is not None:
        return direct
    name_cf = name.casefold()
    for key, val in related_pr_map.items():
        if key.casefold() == name_cf:
            return val
    return {}


@dataclass(frozen=True)
class _EntryIdentity:
    anchor: Path | None
    remote: str
    registry_remote: str
    project_remote: str
    explicit_repo: str
    remote_slug: str | None
    entry_proto: str | None
    entry_api: str
    meta_pr: dict[str, Any]
    rel_pr: dict[str, Any]
    default_branch: str


def _resolve_entry_identity(
    name: str,
    meta: dict[str, Any],
    *,
    repo: str,
    home: Path,
    worktrees_home: Path,
    mode: str,
    gitea_hosts: frozenset[str],
    platform: str,
    rel_map: dict[str, dict[str, Any]],
) -> _EntryIdentity:
    """Resolve one project's anchor, remote, and key-presence-aware effective PR binding."""
    from . import repo_config as rc

    proj_dir = rc._project_config_dir(name, home=home, worktrees_home=worktrees_home, mode=mode)
    proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
    machine_repo = rc._repo_override_block(proj_cfg, repo=repo, project_name=name)

    meta_anchor = rc._platform_anchor_from_meta(meta, platform=platform) if meta else None
    raw_proj_anchor = proj_cfg.get("anchor")
    proj_anchor = (
        Path(raw_proj_anchor.strip()).expanduser()
        if isinstance(raw_proj_anchor, str) and raw_proj_anchor.strip()
        else None
    )
    raw_repo_anchor = machine_repo.get("anchor")
    repo_anchor = (
        Path(raw_repo_anchor.strip()).expanduser()
        if isinstance(raw_repo_anchor, str) and raw_repo_anchor.strip()
        else None
    )
    anchor = repo_anchor or proj_anchor or meta_anchor

    raw_registry_remote = str(meta.get("remote") or meta.get("url") or meta.get("origin") or "")
    registry_remote = raw_registry_remote or (
        rc._read_git_origin_url(meta_anchor) if meta_anchor is not None and meta_anchor.is_dir() else ""
    )
    project_remote = (
        raw_registry_remote
        or (rc._read_git_origin_url(proj_anchor) if proj_anchor is not None and proj_anchor.is_dir() else "")
        or registry_remote
    )
    remote = str(machine_repo.get("remote") or raw_registry_remote)
    if not remote and anchor is not None and anchor.is_dir():
        remote = rc._read_git_origin_url(anchor)
    remote_slug, remote_proto, remote_api = rc.parse_remote_slug_and_protocol(
        remote, gitea_hosts=gitea_hosts,
    )

    raw_meta_pr = meta.get("pr")
    meta_pr: dict[str, Any] = raw_meta_pr if isinstance(raw_meta_pr, dict) else {}
    rel_pr = lookup_related_pr(rel_map, name)
    raw_proj_pr = proj_cfg.get("pr")
    proj_pr: dict[str, Any] = raw_proj_pr if isinstance(raw_proj_pr, dict) else {}
    raw_repo_pr = machine_repo.get("pr")
    repo_pr: dict[str, Any] = raw_repo_pr if isinstance(raw_repo_pr, dict) else {}

    # Key-presence-aware merge so an explicit empty "" override resets to remote defaults
    # instead of falling through to a stale lower-layer api_base or provider.
    layered_pr: dict[str, Any] = {}
    for layer in (meta_pr, rel_pr, proj_pr, repo_pr):
        if layer:
            layered_pr = merge_pr_section(
                layered_pr,
                layer,
                normalize_protocol=rc.normalize_protocol,
                validate_api_base=rc._validate_api_base,
                base_default_proto=remote_proto,
                base_default_api=remote_api,
            )

    repos_map = proj_cfg.get("repos")
    repo_key_matched = bool(
        repo
        and isinstance(repos_map, dict)
        and any(
            isinstance(key, str) and key.casefold() == repo.casefold() and isinstance(val, dict)
            for key, val in repos_map.items()
        )
    )
    explicit_repo = str(layered_pr.get("repository") or "").strip() or (repo if repo_key_matched else "")
    entry_proto = rc.normalize_protocol(layered_pr.get("provider")) or remote_proto
    entry_api_raw = str(layered_pr.get("api_base") or "").strip() or remote_api
    try:
        entry_api = rc._validate_api_base(entry_api_raw) if entry_api_raw else ""
    except ValueError:
        entry_api = ""
    reg_branch = str(meta.get("default_branch") or "").strip()
    return _EntryIdentity(
        anchor=anchor,
        remote=remote,
        registry_remote=registry_remote,
        project_remote=project_remote,
        explicit_repo=explicit_repo,
        remote_slug=remote_slug,
        entry_proto=entry_proto,
        entry_api=entry_api,
        meta_pr=meta_pr,
        rel_pr=rel_pr,
        default_branch=reg_branch,
    )


def resolve_project_binding(
    project: str,
    *,
    repo: str = "",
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
    canonical_name = project
    matched_meta: dict[str, Any] = {}
    for name, meta in rc._iter_registered_repos(worktrees_home):
        if name.casefold() == proj_cf:
            canonical_name = name
            matched_meta = meta
            break
    ident = _resolve_entry_identity(
        canonical_name,
        matched_meta,
        repo=repo,
        home=home,
        worktrees_home=worktrees_home,
        mode=mode,
        gitea_hosts=gitea_hosts,
        platform=platform,
        rel_map=related_pr_map,
    )
    prelim_slug = ident.explicit_repo or (ident.remote_slug or "")
    if prelim_slug and prelim_slug.casefold() != repo.casefold():
        ident = _resolve_entry_identity(
            canonical_name,
            matched_meta,
            repo=prelim_slug,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map=related_pr_map,
        )
    resolved_slug = ident.explicit_repo or (ident.remote_slug or "")
    return resolved_slug, ident.entry_proto, ident.entry_api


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
    registry_remote: str = ""
    project_remote: str = ""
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
        if project and name.casefold() != project.casefold():
            continue
        ident = _resolve_entry_identity(
            name,
            meta,
            repo=repo,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map=rel_map,
        )
        slug_matches = (
            (ident.explicit_repo and ident.explicit_repo.casefold() == target_cf)
            or (ident.remote_slug and ident.remote_slug.casefold() == target_cf)
        )
        if not slug_matches:
            continue
        is_explicit_project = bool(project and name.casefold() == project.casefold())
        proto_conflicts = (
            expected_protocol is not None
            and ident.entry_proto is not None
            and ident.entry_proto != expected_protocol
        )
        eff_cmp_proto = ident.entry_proto or expected_protocol
        eff_entry_api = _github_default_api(ident.entry_proto, ident.entry_api)
        api_matches = (
            not norm_expected_api
            or not eff_entry_api
            or api_bases_match(eff_cmp_proto, eff_entry_api, norm_expected_api)
        )
        if proto_conflicts or not api_matches:
            if is_explicit_project:
                explicit_project_conflict = True
            continue
        if is_explicit_project:
            score = 5
        elif (
            (expected_protocol is not None and ident.entry_proto == expected_protocol)
            and (
                not norm_expected_api
                or (eff_entry_api and api_bases_match(eff_cmp_proto, eff_entry_api, norm_expected_api))
            )
        ):
            score = 4
        elif norm_expected_api and eff_entry_api and api_bases_match(eff_cmp_proto, eff_entry_api, norm_expected_api):
            score = 4
        else:
            score = 3

        candidate = MatchedRegistration(
            project=name,
            anchor=ident.anchor,
            remote=ident.remote,
            registry_remote=ident.registry_remote,
            project_remote=ident.project_remote,
            default_branch=ident.default_branch,
            registry_pr=ident.meta_pr or None,
            related_pr=ident.rel_pr or None,
        )
        if score > best_score:
            best_score = score
            best_matches = [candidate]
        elif score == best_score:
            if not any(existing.project.casefold() == name.casefold() for existing in best_matches):
                best_matches.append(candidate)

    if explicit_project_conflict and best_score < 5:
        raise ValueError(
            f"explicit project {project!r} conflicts with requested protocol/endpoint "
            f"(protocol={expected_protocol!r}, api_base={norm_expected_api!r})"
        )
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
        ident = _resolve_entry_identity(
            project,
            {},
            repo=repo,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map=rel_map,
        )
        eff_cmp_proto = ident.entry_proto or expected_protocol
        eff_entry_api = _github_default_api(ident.entry_proto, ident.entry_api)
        if (
            ((ident.explicit_repo and ident.explicit_repo.casefold() == target_cf)
             or (ident.remote_slug and ident.remote_slug.casefold() == target_cf))
            and (expected_protocol is None or ident.entry_proto is None or ident.entry_proto == expected_protocol)
            and (not norm_expected_api or not eff_entry_api or api_bases_match(eff_cmp_proto, eff_entry_api, norm_expected_api))
        ):
            return MatchedRegistration(
                project=project,
                anchor=ident.anchor,
                remote=ident.remote,
                registry_remote=ident.registry_remote,
                project_remote=ident.project_remote,
                related_pr=ident.rel_pr or None,
            )
    return MatchedRegistration()
