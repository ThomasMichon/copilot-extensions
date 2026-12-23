"""Automatic source-worktree and agent-worktree attribution for PRs, issues, and comments.

Ensures PR descriptions, filed issues, issue comments, and PR comments/replies carry
verified provenance from both the leaf source worktree and any controlling agent worktree,
and guarantees that rewriting PR or issue descriptions always puts valid attribution back.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import codename as codename_mod
from . import (
    codename_tracking,
    operation_attribution,
    pr_config,
    repos,
    root_chain,
    tracking,
    tracking_claims,
)
from . import config as cfg
from .codename_attribution import public_codename
from .providers import attribution as attr
from .providers.attribution_body import (
    published_marker,
    restore_or_preserve_description,
    strip_unquoted_source_comments,
)

AUTO_ATTRIBUTION_GUID = "4e9a2c71-8b35-4d60-a1f4-9c2d7e5b8012"

_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GENERIC_REMOTE_SLUG_RE = re.compile(
    r"(?:https?://[^/\s]+/(?:[^/\s]+/)*?|git@[^:\s]+:(?:[^/\s]+/)*?|ssh://[^/\s]+/(?:[^/\s]+/)*?)"
    r"([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)
_ITEM_TAIL_RE = re.compile(r"/(?:pull|pulls|issues)/[0-9]+(?:/.*)?$", re.IGNORECASE)


def _remote_slug(remote: str) -> str:
    gh = str(repos.github_slug(remote or "") or "")
    if gh:
        return gh
    m = _GENERIC_REMOTE_SLUG_RE.search((remote or "").strip())
    return m.group(1) if m is not None else ""


def auto_attribution_enabled(*, environ: Mapping[str, str] | None = None) -> bool:
    """Return True unless ``AUTO_ATTRIBUTION_GUID`` (or ``all``) is tripped."""
    env = os.environ if environ is None else environ
    try:
        from agent_killswitch import tripped

        return not tripped(AUTO_ATTRIBUTION_GUID, environ=env)
    except Exception:
        raw = env.get("CE_KILLSWITCH", "").strip().lower()
        if not raw:
            return True
        tokens = {tok.strip() for tok in re.split(r"[,;\s]+", raw) if tok.strip()}
        return not (tokens & {"*", "all", AUTO_ATTRIBUTION_GUID})


def _is_safe_segment(val: str | None) -> bool:
    return bool(
        val and "\x00" not in val and "/" not in val and "\\" not in val and val not in {".", ".."}
    )


def _resolve_local_machine(active_cfg: cfg.Config | None) -> str:
    if active_cfg is not None and active_cfg.machine:
        return active_cfg.machine
    try:
        return cfg.load_config().machine or ""
    except Exception:
        return ""


def _safe_published_marker(body: str | None) -> str | None:
    if not body:
        return None
    try:
        return published_marker(body)
    except Exception:
        return None


def _canonicalize_host(raw_host: str, *, provider_name: str = "") -> str:
    """Canonicalize API endpoints to ``hostname[:port]`` (preserving non-default ports)."""
    from urllib.parse import urlsplit

    cleaned = (raw_host or "").strip()
    if not cleaned:
        return ""
    prov = provider_name.strip().casefold()
    if prov:
        try:
            from . import providers

            cleaned = providers.get_provider(prov).authority_endpoint(cleaned) or cleaned
        except Exception:
            pass
    if cleaned.startswith("git@") and ":" in cleaned and "://" not in cleaned:
        host = cleaned.split("@", 1)[1].split(":", 1)[0].strip().casefold()
    else:
        parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
        if not parsed.hostname:
            return ""
        host = parsed.hostname.casefold()
        try:
            port = parsed.port
        except ValueError:
            return ""
        default_ports = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
        if port is not None and port != default_ports.get(parsed.scheme.casefold(), 443):
            host = f"{host}:{port}"
    if host in {"api.github.com", "api.github.com:443"} and prov in {"", "github"}:
        return "github.com"
    return host


def _canonicalize_authority(
    raw_host: str, *, provider_name: str = "", repo_slug: str = ""
) -> str:
    """Canonicalize full authority (scheme, host, port, and instance root path)."""
    from urllib.parse import urlsplit

    cleaned = (raw_host or "").strip()
    if not cleaned:
        return ""
    prov = provider_name.strip().casefold()
    if prov and not repo_slug:
        try:
            from . import providers

            cleaned = providers.get_provider(prov).authority_endpoint(cleaned) or cleaned
        except Exception:
            pass
    if cleaned.startswith("git@") and ":" in cleaned and "://" not in cleaned:
        host = cleaned.split("@", 1)[1].split(":", 1)[0].strip().casefold()
        scheme, root_path = "https", ""
    else:
        had_scheme = "://" in cleaned
        parsed = urlsplit(cleaned if had_scheme else f"https://{cleaned}")
        if not parsed.hostname:
            return ""
        raw_scheme = parsed.scheme.casefold() if had_scheme else "https"
        scheme = "https" if raw_scheme in {"ssh", "git"} else raw_scheme
        host = parsed.hostname.casefold()
        try:
            port = parsed.port
        except ValueError:
            return ""
        default_ports = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
        if port is not None and port != default_ports.get(raw_scheme, 443):
            host = f"{host}:{port}"
        path = _ITEM_TAIL_RE.sub("", parsed.path.rstrip("/")).rstrip("/")
        if path.lower().endswith(".git"):
            path = path[:-4].rstrip("/")
        eff_slug = (repo_slug or _remote_slug(cleaned) if had_scheme and repo_slug else repo_slug)
        clean_slug = eff_slug.strip().strip("/").casefold()
        if clean_slug and path.casefold().endswith("/" + clean_slug):
            path = path[: -(len(clean_slug) + 1)].rstrip("/")
        for api_sfx in ("/api/v3", "/api/v1"):
            if path.casefold().endswith(api_sfx):
                path = path[: -len(api_sfx)].rstrip("/")
                break
        root_path = "" if (prov == "github" or host == "github.com") else path
    if (
        host in {"api.github.com", "api.github.com:443"}
        and prov in {"", "github"}
        and not root_path
    ):
        return "github.com"
    if scheme != "https" or root_path:
        return f"{scheme}://{host}{root_path}"
    return host


def _prcfg_host(prcfg: cfg.PRConfig) -> str:
    prov = (prcfg.provider or "").strip().casefold()
    api_base = (prcfg.api_base or "").strip()
    if api_base:
        return _canonicalize_authority(api_base, provider_name=(prov or "github"))
    if prov == "github":
        return _canonicalize_host(
            os.environ.get("GH_HOST", "").strip() or "github.com", provider_name="github"
        )
    return ""


def _pr_matches_host(
    pr: tracking.PRRecord, target_host: str, *, repo_slug_override: str = ""
) -> bool:
    want = _canonicalize_authority(target_host)
    if not want:
        return True
    eff_repo_slug = repo_slug_override or (pr.repo or "")
    if pr.url:
        u_host = _canonicalize_authority(pr.url, repo_slug=eff_repo_slug)
        if u_host:
            return u_host == want
    obs_base = getattr(pr, "head_observed_api_base", "") or ""
    if obs_base:
        obs_host = _canonicalize_authority(
            obs_base, provider_name=(pr.provider or ""), repo_slug=eff_repo_slug
        )
        if obs_host:
            return obs_host == want
    prov = (pr.provider or "").strip().casefold()
    if want == "github.com":
        return prov in {"", "github"}
    return False


def _project_for_slug(
    slug: str, active_cfg: cfg.Config | None, *, target_host: str = ""
) -> str | None:
    norm = slug.strip().casefold()
    want_host = _canonicalize_authority(target_host)
    if active_cfg is not None:
        active_slug = (active_cfg.default_repo.pr.repository or "").strip().casefold()
        if active_slug == norm and active_cfg.repo_name:
            cfg_host = _prcfg_host(active_cfg.default_repo.pr)
            if not want_host or (cfg_host and cfg_host == want_host):
                return active_cfg.repo_name
    try:
        reg = repos.read_registry()
        for name, entry in reg.repos.items():
            derived = _remote_slug(entry.remote or "")
            entry_host = _canonicalize_authority(entry.remote or "", repo_slug=derived)
            if want_host and entry_host != want_host:
                continue
            if derived.casefold() == norm or name.casefold() == norm.split("/")[-1]:
                if derived and derived.casefold() != norm:
                    continue
                return name
    except Exception:
        pass
    return None


def _load_project_cfg(
    project: str | None, fallback: cfg.Config | None = None
) -> cfg.Config | None:
    if project:
        try:
            return cfg.load_project_config(project)
        except Exception:
            if (
                fallback is not None
                and fallback.repo_name == project
                and project in fallback.repos
            ):
                return fallback
            return None
    if fallback is not None:
        return fallback
    try:
        return cfg.load_config()
    except Exception:
        return None


def _find_cwd_worktree(
    cwd: Path,
    active_cfg: cfg.Config | None,
    *,
    fallback_project: str | None = None,
) -> tuple[tracking.WorktreeRecord | None, str | None]:
    if active_cfg is not None:
        proj = active_cfg.repo_name or None
    else:
        from .project_anchor_lookup import attribution_project

        proj = attribution_project(cwd)
        fallback_project = None
    seen: list[str] = []
    for cand in (proj, fallback_project):
        if cand and cand not in seen:
            seen.append(cand)
    for cand_proj in seen:
        try:
            wt_id = tracking.find_worktree_id_by_cwd(str(cwd), project=cand_proj)
            if wt_id:
                rec = tracking.load_record_by_id(
                    wt_id, tracking_path=cfg.tracking_dir(cand_proj)
                )
                if rec is not None:
                    return rec, (rec.repo or cand_proj)
        except Exception:
            continue
    return None, None


def _load_owner_record(
    record: tracking.WorktreeRecord, current_project: str | None, this_machine: str
) -> tuple[tracking.WorktreeRecord | None, str | None]:
    parsed = record.owner_claim_ref
    if parsed is None or not _is_safe_segment(parsed.worktree_id):
        return None, None
    if parsed.machine and (not this_machine or parsed.machine != this_machine):
        return None, None
    parent_proj = parsed.project or current_project
    if parent_proj is not None and not _is_safe_segment(parent_proj):
        return None, None
    try:
        parent = tracking.load_record_by_id(
            parsed.worktree_id, tracking_path=cfg.tracking_dir(parent_proj)
        )
        if parent is not None and parent.worktree_id == parsed.worktree_id:
            return parent, (parent.repo or parent_proj)
    except Exception:
        pass
    return None, None


def _find_target_pr_and_owner(
    target_project: str | None,
    target_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    target_host: str = "",
    include_branch_pr: bool = True,
    active_cfg: cfg.Config | None = None,
) -> tuple[tracking.WorktreeRecord | None, tracking.PRRecord | None]:
    if not target_project:
        return None, None
    norm_slug = target_slug.strip().casefold()
    proj_slug = operation_attribution.resolve_project_default_slug(target_project, active_cfg)
    try:
        records = tracking.list_records(
            cfg.tracking_dir(target_project), repo_filter=target_project, copy_records=False
        )
    except Exception:
        return None, None
    if pr_number is not None:
        for rec in records:
            rec_proj = rec.repo or target_project
            for pr in rec.prs:
                if pr.number == pr_number and operation_attribution.pr_matches_target(
                    pr, rec_proj, norm_slug, target_host, project_slug=proj_slug
                ):
                    return rec, pr
    eff_include_branch_pr = include_branch_pr and (pr_number is None)
    if head_branch:
        clean_head = head_branch.split(":", 1)[-1].strip()
        rec_obj, pr_obj = operation_attribution.select_branch_pr_or_owner(
            list(records),
            norm_slug,
            clean_head,
            target_host=target_host,
            eff_include_branch_pr=eff_include_branch_pr,
            target_project=target_project,
            project_slug=proj_slug,
        )
        return (
            rec_obj if isinstance(rec_obj, tracking.WorktreeRecord) else None,
            pr_obj if isinstance(pr_obj, tracking.PRRecord) else None,
        )
    return None, None


def _find_unique_claimed_child(
    agent_record: tracking.WorktreeRecord, target_project: str | None, this_machine: str
) -> tracking.WorktreeRecord | None:
    if not target_project or not _is_safe_segment(target_project):
        return None
    candidates: list[tracking.WorktreeRecord] = []
    for claim in agent_record.resources:
        if claim.kind != "worktree" or not claim.is_live:
            continue
        parsed = tracking_claims.parse_claim_ref(str(claim.ref or ""))
        if parsed is None or parsed.project != target_project:
            continue
        if parsed.machine and (not this_machine or parsed.machine != this_machine):
            continue
        if not _is_safe_segment(parsed.worktree_id):
            continue
        try:
            child = tracking.load_record_by_id(
                parsed.worktree_id, tracking_path=cfg.tracking_dir(target_project)
            )
            if (
                child is not None
                and child.worktree_id == parsed.worktree_id
                and child.status == "active"
            ):
                candidates.append(child)
        except Exception:
            continue
    return candidates[0] if len(candidates) == 1 else None


def resolve_source_and_agent_records(
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    include_branch_pr: bool = True,
) -> tuple[
    tracking.WorktreeRecord | None,
    str | None,
    tracking.WorktreeRecord | None,
    str | None,
    tracking.PRRecord | None,
]:
    """Resolve ``(source_record, source_project, agent_record, agent_project, matched_pr)``."""
    resolved_cwd = (cwd or Path.cwd()).resolve()
    this_machine = _resolve_local_machine(config)
    target_project = _project_for_slug(target_repo_slug, config, target_host=target_host)
    cwd_record, cwd_project = _find_cwd_worktree(
        resolved_cwd, config, fallback_project=target_project
    )
    if not this_machine and cwd_project:
        this_machine = _resolve_local_machine(_load_project_cfg(cwd_project))

    pr_owner, matched_pr = _find_target_pr_and_owner(
        target_project,
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        target_host=target_host,
        include_branch_pr=include_branch_pr,
        active_cfg=config,
    )
    if (
        pr_owner is not None
        and pr_number is None
        and not include_branch_pr
        and pr_owner.status != "active"
        and cwd_record is not None
        and cwd_record.status == "active"
    ):
        if target_project and cwd_project == target_project:
            pr_owner, matched_pr = None, None
        elif head_branch and _find_unique_claimed_child(
            cwd_record, target_project, this_machine
        ) is not None:
            pr_owner, matched_pr = None, None
    if pr_owner is not None:
        owner_rec, owner_proj = _load_owner_record(pr_owner, target_project, this_machine)
        if (
            owner_rec is None
            and cwd_record is not None
            and cwd_record.worktree_id != pr_owner.worktree_id
        ):
            owner_rec, owner_proj = cwd_record, cwd_project
        return pr_owner, target_project, owner_rec, owner_proj, matched_pr

    if cwd_record is not None and target_project and cwd_project == target_project:
        owner_rec, owner_proj = _load_owner_record(cwd_record, cwd_project, this_machine)
        return cwd_record, cwd_project, owner_rec, owner_proj, None

    if cwd_record is not None:
        if pr_number is None and head_branch:
            child = _find_unique_claimed_child(cwd_record, target_project, this_machine)
            if child is not None:
                return child, target_project, cwd_record, cwd_project, None
        cwd_matched = operation_attribution.match_explicit_repo_pr(
            cwd_record,
            target_repo_slug,
            pr_number=pr_number,
            head_branch=head_branch,
            target_host=target_host,
            include_branch_pr=include_branch_pr,
        )
        owner_rec, owner_proj = _load_owner_record(cwd_record, cwd_project, this_machine)
        return (
            cwd_record,
            cwd_project,
            owner_rec,
            owner_proj,
            cwd_matched if isinstance(cwd_matched, tracking.PRRecord) else None,
        )

    return None, None, None, None, None


def _publishable_record_codename(
    record: tracking.WorktreeRecord,
    project: str | None,
    *,
    explicit_override: bool | None = None,
    frozen_mode: object | None = None,
) -> str | None:
    proj_cfg = _load_project_cfg(project)
    if proj_cfg is None:
        return None
    if not record.codename:
        try:
            codename_tracking.ensure_codename(
                record,
                cfg.tracking_dir(project),
                codename_tracking.wordlist_for_repo(proj_cfg),
                **codename_tracking.allocation_policy_kwargs_for_repo(proj_cfg),
            )
        except Exception:
            pass
    cname = record.codename
    if not isinstance(cname, str) or not codename_mod.is_valid_handle(cname):
        return None
    prcfg = proj_cfg.default_repo.pr
    if explicit_override is None and prcfg.source_attribution is False:
        return None
    explicit = (
        explicit_override
        if explicit_override is not None
        else bool(prcfg.source_attribution_configured)
    )
    eff_mode_for_custom = (
        frozen_mode if explicit_override is not None else prcfg.source_attribution
    )
    if record.codename_source == "custom" and eff_mode_for_custom != "codename":
        return None
    if not attr.may_publish_codename(
        codename_source=record.codename_source,
        source_attribution_configured=explicit,
    ):
        return None
    return public_codename(cname, record.worktree_id)


def _target_allows_raw_internal(
    target_slug: str,
    effective_mode: object,
    explicit_visibility: str | None,
    *,
    target_host: str = "",
    active_cfg: cfg.Config | None = None,
) -> bool:
    """Require affirmative private/internal visibility on the matching destination host."""
    if explicit_visibility == "public" or effective_mode is not True:
        return False
    if explicit_visibility == "internal":
        return True
    expected_host = _canonicalize_authority(target_host)
    if not expected_host and active_cfg is not None:
        expected_host = _prcfg_host(active_cfg.default_repo.pr)
    try:
        reg = repos.read_registry()
        norm = target_slug.strip().casefold()
        for entry in reg.repos.values():
            raw_derived = _remote_slug(entry.remote or "")
            derived = raw_derived.casefold()
            if derived != norm:
                continue
            entry_host = _canonicalize_authority(entry.remote or "", repo_slug=raw_derived)
            if expected_host and entry_host != expected_host:
                continue
            if not expected_host and entry_host == "github.com":
                return entry.visibility in ("private", "internal")
            if expected_host:
                return entry.visibility in ("private", "internal")
    except Exception:
        pass
    return False


def _resolve_target_policy(
    target_repo_slug: str,
    active_cfg: cfg.Config | None,
    matched_pr: tracking.PRRecord | None,
    *,
    target_host: str = "",
    source_rec: tracking.WorktreeRecord | None = None,
) -> tuple[object, bool | None]:
    """Return ``(effective_source_attribution_mode, frozen_explicit_override)``."""
    del source_rec
    if matched_pr is not None and matched_pr.attribution_mode:
        frozen_mode = tracking.attribution_from_frozen_mode(matched_pr)
        return frozen_mode, bool(matched_pr.attribution_explicit)
    want_host = _canonicalize_authority(target_host)
    norm_slug = target_repo_slug.strip().casefold()
    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                cand_prcfg = res.repo_config.pr
                cand_host = _prcfg_host(cand_prcfg)
                if not want_host or (cand_host and cand_host == want_host):
                    target_prcfg = cand_prcfg
        except Exception:
            target_prcfg = None
        if (
            target_prcfg is None
            and (active_cfg.default_repo.pr.repository or "").strip().casefold() == norm_slug
        ):
            def_host = _prcfg_host(active_cfg.default_repo.pr)
            if not want_host or (def_host and def_host == want_host):
                target_prcfg = active_cfg.default_repo.pr
    if target_prcfg is None:
        target_proj = _project_for_slug(target_repo_slug, active_cfg, target_host=want_host)
        target_cfg = _load_project_cfg(target_proj)
        if target_cfg is not None:
            cand_def = target_cfg.default_repo.pr
            cand_def_host = _prcfg_host(cand_def)
            if not want_host or (cand_def_host and cand_def_host == want_host):
                target_prcfg = cand_def
    if target_prcfg is None:
        return "codename", None
    return target_prcfg.source_attribution, None


def _resolve_frozen_ambient_agent_codename(
    source_rec: tracking.WorktreeRecord,
    source_proj: str | None,
    agent_rec: tracking.WorktreeRecord,
    agent_proj: str | None,
) -> str | None:
    """Resolve and freeze an ambient ``agent_rec`` root codename under the sidecar lock."""
    if agent_rec.owner_ref:
        try:
            return root_chain.resolve_root_codename(
                agent_rec, project=agent_proj, include_short_id=True
            )
        except Exception:
            return None
    src_hop = root_chain._hop_identity(source_proj, source_rec)
    agt_hop = root_chain._hop_identity(agent_proj, agent_rec)
    chain_key = root_chain._chain_identity_key((src_hop, agt_hop))
    if (
        chain_key is None
        or not _is_safe_segment(source_rec.worktree_id)
        or (source_proj is not None and not _is_safe_segment(source_proj))
    ):
        return _publishable_record_codename(agent_rec, agent_proj)
    freeze_file = root_chain._freeze_path(source_proj, source_rec.worktree_id)
    try:
        with tracking._RecordLock(freeze_file, require_sidecar=True):
            frozen, frozen_cname = root_chain._load_frozen_root(
                source_proj, source_rec.worktree_id, chain_key
            )
            if frozen:
                return frozen_cname
            resolved = _publishable_record_codename(agent_rec, agent_proj)
            re_frozen, winner = root_chain._load_frozen_root(
                source_proj, source_rec.worktree_id, chain_key
            )
            if re_frozen:
                return winner
            root_chain._freeze_root(
                source_proj, source_rec.worktree_id, chain_key, resolved
            )
            return resolved
    except Exception:
        return None


def resolve_publication_marker(
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    head_sha: str = "",
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
    include_branch_pr: bool = True,
) -> str:
    """Build the appropriate ``<!-- agent-worktrees:source ... -->`` marker, or ``""``."""
    if not auto_attribution_enabled(environ=environ):
        return ""
    if not target_repo_slug or not _SLUG_RE.fullmatch(target_repo_slug.strip()):
        return ""

    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None

    source_rec, source_proj, agent_rec, agent_proj, matched_pr = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        target_host=target_host,
        cwd=cwd,
        config=active_cfg,
        include_branch_pr=include_branch_pr,
    )
    effective_mode, frozen_explicit = _resolve_target_policy(
        target_repo_slug,
        active_cfg,
        matched_pr,
        target_host=target_host,
        source_rec=source_rec,
    )
    if effective_mode is False:
        return ""

    source_cfg = _load_project_cfg(source_proj, active_cfg)
    if (
        frozen_explicit is None
        and source_cfg is not None
        and source_cfg.default_repo.pr.source_attribution is False
    ):
        return ""

    if _target_allows_raw_internal(
        target_repo_slug,
        effective_mode,
        visibility,
        target_host=target_host,
        active_cfg=active_cfg,
    ):
        if source_rec is None or (frozen_explicit is None and source_cfg is None):
            return ""
        sessions = source_rec.sessions or []
        live = [s for s in sessions if not s.ended_at]
        session_id = (live[-1] if live else sessions[-1]).session_id if sessions else ""
        agent_wt = ""
        if agent_rec is not None and agent_rec.worktree_id != source_rec.worktree_id:
            agent_cfg = _load_project_cfg(agent_proj, active_cfg)
            if agent_cfg is not None and agent_cfg.default_repo.pr.source_attribution is True:
                agent_wt = agent_rec.worktree_id
        return attr.build_marker(
            source_rec.worktree_id,
            agent_worktree=agent_wt,
            machine=source_rec.execution_machine,
            session=session_id,
            head=head_sha,
        )

    src_configured = (
        frozen_explicit
        if frozen_explicit is not None
        else bool(
            source_cfg.default_repo.pr.source_attribution_configured
            if source_cfg is not None
            else False
        )
    )
    if source_rec is None:
        strict_err = operation_attribution.preflight_strict_codename(
            None,
            source_attribution_configured=src_configured,
            environ=environ,
        )
        if strict_err:
            raise ValueError(strict_err)
        return ""

    source_cname = _publishable_record_codename(
        source_rec,
        source_proj,
        explicit_override=frozen_explicit,
        frozen_mode=(effective_mode if frozen_explicit is not None else None),
    )
    strict_err = operation_attribution.preflight_strict_codename(
        source_rec,
        source_attribution_configured=src_configured,
        environ=environ,
    )
    if strict_err:
        raise ValueError(strict_err)
    if not source_cname:
        if operation_attribution.is_strict_encrypted_required(environ):
            raise ValueError(
                "Encrypted PR attribution is required, but this worktree has no valid "
                "publishable codename."
            )
        return ""

    source_cfg = _load_project_cfg(source_proj, active_cfg)
    root_cname: str | None = None
    if source_rec.owner_ref:
        if source_cfg is not None:
            try:
                root_cname = root_chain.resolve_root_codename(
                    source_rec, project=source_proj, include_short_id=True
                )
            except Exception:
                root_cname = None
    elif agent_rec is not None and agent_rec.worktree_id != source_rec.worktree_id:
        root_cname = _resolve_frozen_ambient_agent_codename(
            source_rec, source_proj, agent_rec, agent_proj
        )

    enc_token: str | None = None
    if source_cfg is not None:
        from . import identity_marker

        try:
            enc_token = root_chain._identity_field_for_marker(
                source_rec, source_cfg, head=head_sha
            )
        except identity_marker.IdentityMarkerError as exc:
            raise ValueError(str(exc)) from exc
        except Exception:
            enc_token = None

    if not enc_token and operation_attribution.is_strict_encrypted_required(environ):
        raise ValueError(
            "Encrypted PR attribution is required, but no encrypted identity token could "
            "be produced."
        )

    return attr.build_codename_marker(source_cname, root=root_cname, identity=enc_token)


def resolve_fallback_marker(
    target_repo_slug: str, *, pr_number: int | None = None, head_branch: str | None = None,
    target_host: str = "", cwd: Path | None = None, config: cfg.Config | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return ``None`` under explicit anonymous policy, marker str if resolved, else ``""``."""
    if not auto_attribution_enabled(environ=environ):
        return ""
    if not target_repo_slug or not _SLUG_RE.fullmatch(target_repo_slug.strip()):
        return ""
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    source_rec, source_proj, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug, pr_number=pr_number, head_branch=head_branch,
        target_host=target_host, cwd=cwd, config=active_cfg,
    )
    effective_mode, frozen_explicit = _resolve_target_policy(
        target_repo_slug, active_cfg, matched_pr, target_host=target_host, source_rec=source_rec,
    )
    if effective_mode is False:
        return None
    if frozen_explicit is None and source_rec is not None:
        src_cfg = _load_project_cfg(source_proj, active_cfg)
        if src_cfg is not None and src_cfg.default_repo.pr.source_attribution is False:
            return None
    return resolve_publication_marker(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        target_host=target_host,
        cwd=cwd,
        config=active_cfg,
        environ=environ,
    )


def _inspect_source_comments(body: str) -> tuple[str | None, bool]:
    """Return ``(valid_marker_or_none, has_any_nonliteral_source_comment)``."""
    if not body:
        return None, False
    try:
        marker = published_marker(body)
        has_nonliteral = marker is not None
    except ValueError:
        marker = None
        has_nonliteral = True
    if not has_nonliteral and "agent-worktrees:source" in body:
        has_nonliteral = strip_unquoted_source_comments(body) != body
    return marker, has_nonliteral


def sanitize_unattributed_body(
    body: str, target_repo_slug: str, *, pr_number: int | None = None,
    head_branch: str | None = None, target_host: str = "", cwd: Path | None = None,
    config: cfg.Config | None = None, visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Sanitize disallowed or malformed raw source comments when no fallback marker applies."""
    return operation_attribution.sanitize_unattributed_body_impl(
        body, target_repo_slug, pr_number=pr_number, head_branch=head_branch,
        target_host=target_host, cwd=cwd, config=config, visibility=visibility, environ=environ,
    )


def prepare_native_metadata_current_and_fallback(
    raw_current: str, requested: str, target_repo_slug: str, pr_number: int, *,
    provider_name: str, raw_host: str,
    fallback_marker: str | Callable[[], str | None] | None = "",
    attribution_override: bool | None = None, config: cfg.Config | None = None,
    visibility: str | None = None,
) -> tuple[str, str | Callable[[], str | None] | None]:
    """Delegate native metadata sanitization to ``operation_attribution``."""
    return operation_attribution.prepare_native_metadata_current_and_fallback(
        raw_current, requested, target_repo_slug, pr_number, provider_name=provider_name,
        raw_host=raw_host, fallback_marker=fallback_marker,
        attribution_override=attribution_override, config=config, visibility=visibility,
    )


def stamp_body(
    body: str,
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    head_sha: str = "",
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
    include_branch_pr: bool = True,
) -> str:
    """Ensure ``body`` carries a destination-compliant source-attribution marker."""
    if not auto_attribution_enabled(environ=environ):
        return body
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    source_rec, source_proj, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        target_host=target_host,
        cwd=cwd,
        config=active_cfg,
        include_branch_pr=include_branch_pr,
    )
    existing, has_nonliteral = _inspect_source_comments(body)
    if existing is not None:
        anon, permitted = operation_attribution.supplied_marker_allowed_for_destination(
            existing,
            target_repo_slug,
            target_host=target_host,
            active_cfg=active_cfg,
            matched_pr=matched_pr,
            source_rec=source_rec,
            source_proj=source_proj,
            visibility=visibility,
            require_encrypted_codename=True,
            environ=environ,
        )
        if anon:
            return strip_unquoted_source_comments(body).rstrip(" \t\r\n")
        if permitted:
            return body
    effective_mode, _ = _resolve_target_policy(
        target_repo_slug,
        active_cfg,
        matched_pr,
        target_host=target_host,
        source_rec=source_rec,
    )
    if effective_mode is False:
        return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body
    marker = resolve_publication_marker(
        target_repo_slug, pr_number=pr_number, head_branch=head_branch, head_sha=head_sha,
        target_host=target_host, cwd=cwd, config=active_cfg, visibility=visibility,
        environ=environ, include_branch_pr=include_branch_pr,
    )
    if not marker:
        return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body
    return restore_or_preserve_description("", body, fallback_marker=marker)


def stamp_body_for_operation(
    body: str, target_repo_slug: str, *, kind: str, operation_id: str,
    pr_number: int | None = None, head_sha: str = "", event: str = "",
    config: cfg.Config | None = None, state_dir: Path | None = None,
) -> str:
    """Stamp ``body`` idempotently per ``operation_id`` scoped to provider and endpoint."""
    return operation_attribution.stamp_body_for_operation(
        body, target_repo_slug, kind=kind, operation_id=operation_id, pr_number=pr_number,
        head_sha=head_sha, event=event, config=config, state_dir=state_dir,
    )


def prepare_gh_invocation(
    gh_executable: str, target: str, gh_args: Sequence[str], *, env: Mapping[str, str],
    cwd: Path | None = None, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[str], list[Path]]:
    """Transparently stamp/restore source+agent-worktree attribution on ``repos gh`` writes."""
    from . import gh_auto_attribution

    return gh_auto_attribution.prepare_gh_invocation(
        gh_executable, target, gh_args, env=env, cwd=cwd, runner=runner
    )


def sync_reused_pr_metadata(
    config: cfg.Config, result: dict[str, object], *, args: object = None,
    repo: str | None = None, title: str | None = None, body: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Update title/description (and restore attribution) when ``create-pr`` reuses an open PR."""
    operation_attribution.sync_reused_pr_metadata_impl(
        config, result, args=args, repo=repo, title=title, body=body, warn=warn
    )
