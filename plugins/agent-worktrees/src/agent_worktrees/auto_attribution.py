"""Automatic source-worktree and agent-worktree attribution for PRs, issues, and comments.

Ensures PR descriptions, filed issues, issue comments, and PR comments/replies carry
verified provenance from both the leaf source worktree and any controlling agent worktree,
and guarantees that rewriting PR or issue descriptions always puts valid attribution back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import codename as codename_mod
from . import codename_tracking, pr_config, repos, root_chain, tracking, tracking_claims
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
    r"(?:https?://[^/\s]+/|git@[^:\s]+:|ssh://[^/\s]+/)([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)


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


def _project_for_slug(slug: str, active_cfg: cfg.Config | None) -> str | None:
    norm = slug.strip().casefold()
    if active_cfg is not None:
        active_slug = (active_cfg.default_repo.pr.repository or "").strip().casefold()
        if active_slug == norm and active_cfg.repo_name:
            return active_cfg.repo_name
    try:
        reg = repos.read_registry()
        for name, entry in reg.repos.items():
            derived = _remote_slug(entry.remote or "")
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
            pass
    if fallback is not None:
        return fallback
    try:
        return cfg.load_config()
    except Exception:
        return None


def _find_cwd_worktree(
    cwd: Path, active_cfg: cfg.Config | None
) -> tuple[tracking.WorktreeRecord | None, str | None]:
    if active_cfg is not None:
        proj = active_cfg.repo_name or None
        if not proj:
            return None, None
    else:
        try:
            proj = cfg.load_config().repo_name or None
        except Exception:
            proj = None
    try:
        wt_id = tracking.find_worktree_id_by_cwd(str(cwd), project=proj)
        if wt_id:
            rec = tracking.load_record_by_id(wt_id, tracking_path=cfg.tracking_dir(proj))
            if rec is not None:
                return rec, (rec.repo or proj)
    except Exception:
        pass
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
) -> tuple[tracking.WorktreeRecord | None, tracking.PRRecord | None]:
    if not target_project:
        return None, None
    norm_slug = target_slug.strip().casefold()
    try:
        records = tracking.list_records(
            cfg.tracking_dir(target_project), repo_filter=target_project, copy_records=False
        )
    except Exception:
        return None, None
    if pr_number is not None:
        for rec in records:
            for pr in rec.prs:
                if pr.number == pr_number and (
                    not pr.repo or pr.repo.strip().casefold() == norm_slug
                ):
                    return rec, pr
    if head_branch:
        clean_head = head_branch.split(":", 1)[-1].strip()
        for rec in records:
            for pr in rec.prs:
                if pr.branch == clean_head:
                    return rec, pr
            if rec.branch == clean_head:
                return rec, None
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
    cwd: Path | None = None,
    config: cfg.Config | None = None,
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
    target_project = _project_for_slug(target_repo_slug, config)
    cwd_record, cwd_project = _find_cwd_worktree(resolved_cwd, config)

    pr_owner, matched_pr = _find_target_pr_and_owner(
        target_project, target_repo_slug, pr_number=pr_number, head_branch=head_branch
    )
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
        owner_rec, owner_proj = _load_owner_record(cwd_record, cwd_project, this_machine)
        return cwd_record, cwd_project, owner_rec, owner_proj, None

    return None, None, None, None, None


def _publishable_record_codename(
    record: tracking.WorktreeRecord,
    project: str | None,
    *,
    explicit_override: bool | None = None,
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
    if record.codename_source == "custom" and prcfg.source_attribution != "codename":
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
    expected_host = target_host.strip().casefold()
    if not expected_host and active_cfg is not None:
        prcfg = active_cfg.default_repo.pr
        api_base = (prcfg.api_base or "").strip()
        if api_base:
            expected_host = str(repos.derive_https_host(api_base) or "").casefold()
        elif (prcfg.provider or "").strip().casefold() == "github":
            expected_host = "github.com"
    try:
        reg = repos.read_registry()
        norm = target_slug.strip().casefold()
        for entry in reg.repos.values():
            derived = _remote_slug(entry.remote or "").casefold()
            if derived != norm:
                continue
            entry_host = str(repos.derive_https_host(entry.remote or "") or "").casefold()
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
) -> tuple[object, bool | None]:
    """Return ``(effective_source_attribution_mode, frozen_explicit_override)``."""
    if matched_pr is not None and matched_pr.attribution_mode:
        frozen_mode = tracking.attribution_from_frozen_mode(matched_pr)
        return frozen_mode, bool(matched_pr.attribution_explicit)
    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                target_prcfg = res.repo_config.pr
        except Exception:
            target_prcfg = None
        if (
            target_prcfg is None
            and (active_cfg.default_repo.pr.repository or "").strip().casefold()
            == target_repo_slug.strip().casefold()
        ):
            target_prcfg = active_cfg.default_repo.pr
    if target_prcfg is None:
        target_proj = _project_for_slug(target_repo_slug, active_cfg)
        target_cfg = _load_project_cfg(target_proj)
        if target_cfg is not None:
            target_prcfg = target_cfg.default_repo.pr
    if target_prcfg is None:
        return "codename", None
    return target_prcfg.source_attribution, None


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
        cwd=cwd,
        config=active_cfg,
    )
    effective_mode, frozen_explicit = _resolve_target_policy(
        target_repo_slug, active_cfg, matched_pr
    )
    if effective_mode is False:
        return ""
    if source_rec is None:
        return ""

    if _target_allows_raw_internal(
        target_repo_slug,
        effective_mode,
        visibility,
        target_host=target_host,
        active_cfg=active_cfg,
    ):
        sessions = source_rec.sessions or []
        live = [s for s in sessions if not s.ended_at]
        session_id = (live[-1] if live else sessions[-1]).session_id if sessions else ""
        agent_wt = (
            agent_rec.worktree_id
            if agent_rec is not None and agent_rec.worktree_id != source_rec.worktree_id
            else ""
        )
        return attr.build_marker(
            source_rec.worktree_id,
            agent_worktree=agent_wt,
            machine=source_rec.execution_machine,
            session=session_id,
            head=head_sha,
        )

    source_cname = _publishable_record_codename(
        source_rec, source_proj, explicit_override=frozen_explicit
    )
    if not source_cname:
        return ""

    source_cfg = _load_project_cfg(source_proj, active_cfg)
    root_cname: str | None = None
    if source_cfg is not None:
        try:
            root_cname = root_chain.resolve_root_codename(
                source_rec, project=source_proj, include_short_id=True
            )
        except Exception:
            root_cname = None
    if (
        not root_cname
        and agent_rec is not None
        and agent_rec.worktree_id != source_rec.worktree_id
    ):
        root_cname = _publishable_record_codename(agent_rec, agent_proj)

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

    return attr.build_codename_marker(source_cname, root=root_cname, identity=enc_token)


def resolve_fallback_marker(
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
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
    _, _, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        cwd=cwd,
        config=active_cfg,
    )
    effective_mode, _ = _resolve_target_policy(target_repo_slug, active_cfg, matched_pr)
    if effective_mode is False:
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


def _supplied_marker_allowed_for_destination(
    marker: str,
    target_repo_slug: str,
    *,
    target_host: str = "",
    active_cfg: cfg.Config | None,
    matched_pr: tracking.PRRecord | None,
    visibility: str | None,
) -> tuple[bool, bool]:
    """Return ``(anonymous_opt_out, marker_permitted_as_is)``."""
    effective_mode, _ = _resolve_target_policy(target_repo_slug, active_cfg, matched_pr)
    if effective_mode is False:
        return True, False
    fields = attr.parse_marker(marker) or {}
    if "worktree" in fields:
        return False, _target_allows_raw_internal(
            target_repo_slug,
            effective_mode,
            visibility,
            target_host=target_host,
            active_cfg=active_cfg,
        )
    return False, ("codename" in fields)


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
    body: str,
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Sanitize disallowed or malformed raw source comments when no fallback marker applies."""
    if not auto_attribution_enabled(environ=environ):
        return body
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    _, _, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        cwd=cwd,
        config=active_cfg,
    )
    existing, has_nonliteral = _inspect_source_comments(body)
    if existing is not None:
        anon, permitted = _supplied_marker_allowed_for_destination(
            existing,
            target_repo_slug,
            target_host=target_host,
            active_cfg=active_cfg,
            matched_pr=matched_pr,
            visibility=visibility,
        )
        if anon:
            return strip_unquoted_source_comments(body).rstrip(" \t\r\n")
        if permitted:
            return body
    return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body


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
    _, _, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        cwd=cwd,
        config=active_cfg,
    )
    existing, has_nonliteral = _inspect_source_comments(body)
    if existing is not None:
        anon, permitted = _supplied_marker_allowed_for_destination(
            existing,
            target_repo_slug,
            target_host=target_host,
            active_cfg=active_cfg,
            matched_pr=matched_pr,
            visibility=visibility,
        )
        if anon:
            return strip_unquoted_source_comments(body).rstrip(" \t\r\n")
        if permitted:
            return body
    effective_mode, _ = _resolve_target_policy(target_repo_slug, active_cfg, matched_pr)
    if effective_mode is False:
        return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body
    marker = resolve_publication_marker(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        head_sha=head_sha,
        target_host=target_host,
        cwd=cwd,
        config=active_cfg,
        visibility=visibility,
        environ=environ,
    )
    if not marker:
        return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body
    return restore_or_preserve_description("", body, fallback_marker=marker)


def _resolve_operation_endpoint_scope(
    target_repo_slug: str, active_cfg: cfg.Config | None
) -> tuple[str, str]:
    """Return ``(provider_name, endpoint_host)`` for scoping operation attribution cache."""
    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                target_prcfg = res.repo_config.pr
        except Exception:
            target_prcfg = None
        if target_prcfg is None:
            target_prcfg = active_cfg.default_repo.pr
    if target_prcfg is None:
        target_proj = _project_for_slug(target_repo_slug, active_cfg)
        target_cfg = _load_project_cfg(target_proj)
        if target_cfg is not None:
            target_prcfg = target_cfg.default_repo.pr
    raw_prov = (target_prcfg.provider if target_prcfg else "") or "github"
    provider_name = raw_prov.strip().casefold()
    api_base = ((target_prcfg.api_base if target_prcfg else "") or "").strip()
    if api_base:
        host = str(repos.derive_https_host(api_base) or api_base).strip().casefold()
    elif provider_name == "github":
        host = (os.environ.get("GH_HOST", "").strip() or "github.com").casefold()
    else:
        host = ""
    return provider_name, host


def _read_operation_cache(
    cache_file: Path, input_hash: str, expected_scope: str
) -> tuple[bool, str | None]:
    try:
        raw = cache_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        cached = json.loads(raw)
    except ValueError:
        return True, None
    if isinstance(cached, dict):
        if cached.get("scope") != expected_scope:
            return False, None
        if cached.get("input_sha256") == input_hash and isinstance(
            cached.get("stamped_body"), str
        ):
            return True, str(cached["stamped_body"])
        return True, None
    return True, None


def _atomic_retain_operation_cache(
    cache_dir: Path,
    cache_file: Path,
    payload_bytes: bytes,
    input_hash: str,
    expected_scope: str,
    candidate: str,
) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(dir=cache_dir, prefix=f".{cache_file.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
        try:
            os.link(tmp_path, cache_file)
            return candidate
        except FileExistsError:
            exists, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            if winner is not None:
                return winner
            if exists:
                return candidate
        except OSError:
            pass
        lock_path = cache_dir / f"{cache_file.stem}.lock"
        deadline = time.monotonic() + 2.0
        lock_fd: int | None = None
        while time.monotonic() < deadline:
            try:
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except FileExistsError:
                time.sleep(0.01)
        if lock_fd is None:
            _, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            return winner if winner is not None else candidate
        try:
            os.close(lock_fd)
            exists, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            if winner is not None:
                return winner
            if not exists:
                os.replace(tmp_path, cache_file)
            return candidate
        finally:
            lock_path.unlink(missing_ok=True)
    finally:
        tmp_path.unlink(missing_ok=True)


def stamp_body_for_operation(
    body: str,
    target_repo_slug: str,
    *,
    kind: str,
    operation_id: str,
    pr_number: int | None = None,
    head_sha: str = "",
    config: cfg.Config | None = None,
) -> str:
    """Stamp ``body`` idempotently per ``operation_id`` scoped to provider and endpoint."""
    if not auto_attribution_enabled():
        return body
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    provider_name, endpoint_host = _resolve_operation_endpoint_scope(
        target_repo_slug, active_cfg
    )
    _, _, _, _, matched_pr = resolve_source_and_agent_records(
        target_repo_slug, pr_number=pr_number, config=active_cfg
    )
    effective_mode, _ = _resolve_target_policy(target_repo_slug, active_cfg, matched_pr)
    allows_raw = _target_allows_raw_internal(
        target_repo_slug, effective_mode, None, target_host=endpoint_host, active_cfg=active_cfg
    )
    expected_scope = f"{provider_name}:{endpoint_host}:{effective_mode!r}:{allows_raw}"
    input_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    cache_key = hashlib.sha256(
        (
            f"{expected_scope}\0{target_repo_slug.casefold()}\0{pr_number}\0{kind}\0{operation_id}"
        ).encode()
    ).hexdigest()
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        cache_dir = Path(durable).expanduser() / "state" / "operation-attribution"
    else:
        agent_home = os.environ.get("AGENT_HOME", "").strip()
        base = Path(agent_home).expanduser() if agent_home else Path.home()
        cache_dir = base / ".copilot-extensions" / "state" / "operation-attribution"
    cache_file = cache_dir / f"{cache_key}.json"
    exists, hit = _read_operation_cache(cache_file, input_hash, expected_scope)
    if hit is not None:
        return sanitize_unattributed_body(
            hit,
            target_repo_slug,
            pr_number=pr_number,
            target_host=endpoint_host,
            config=active_cfg,
        )

    stamped = stamp_body(
        body,
        target_repo_slug,
        pr_number=pr_number,
        head_sha=head_sha,
        target_host=endpoint_host,
        config=active_cfg,
    )
    if exists:
        return stamped
    payload_bytes = json.dumps(
        {"scope": expected_scope, "input_sha256": input_hash, "stamped_body": stamped},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        return _atomic_retain_operation_cache(
            cache_dir, cache_file, payload_bytes, input_hash, expected_scope, stamped
        )
    except OSError:
        return stamped


def prepare_gh_invocation(
    gh_executable: str,
    target: str,
    gh_args: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[str], list[Path]]:
    """Transparently stamp/restore source+agent-worktree attribution on ``repos gh`` writes."""
    from . import gh_auto_attribution

    return gh_auto_attribution.prepare_gh_invocation(
        gh_executable, target, gh_args, env=env, cwd=cwd, runner=runner
    )


def sync_reused_pr_metadata(
    config: cfg.Config,
    result: dict[str, object],
    *,
    args: object = None,
    repo: str | None = None,
    title: str | None = None,
    body: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Update title/description (and restore attribution) when ``create-pr`` reuses an open PR."""
    if not auto_attribution_enabled():
        return
    if args is not None and (getattr(args, "dry_run", False) or getattr(args, "no_open", False)):
        return
    if result.get("pr_open_skipped"):
        return
    num = result.get("number")
    clean_title = title.strip() if title and title.strip() else None
    if not isinstance(num, int) or (body is None and clean_title is None):
        return
    slug = str(repo or result.get("repo") or config.default_repo.pr.repository or "").strip()
    if not slug:
        return
    from . import pr_metadata

    try:
        meta_res = pr_metadata.update_metadata(config, slug, num, title=clean_title, body=body)
    except Exception as exc:
        meta_res = {"ok": False, "error": str(exc) or type(exc).__name__}
    result["metadata_update"] = meta_res
    if (
        warn is not None
        and not getattr(args, "json", False)
        and not meta_res.get("ok")
        and meta_res.get("error")
    ):
        warn(f"Existing PR metadata update did not confirm: {meta_res['error']}")
