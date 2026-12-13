"""Automatic source-worktree and agent-worktree attribution for PRs, issues, and comments.

Ensures PR descriptions, filed issues, issue comments, and PR comments/replies carry
verified provenance from both the leaf source worktree and any controlling agent worktree,
and guarantees that rewriting PR or issue descriptions always puts valid attribution back.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import codename as codename_mod
from . import codename_tracking, pr_config, repos, root_chain, tracking
from . import config as cfg
from .codename_attribution import public_codename
from .providers import attribution as attr
from .providers.attribution_body import published_marker, restore_or_preserve_description

AUTO_ATTRIBUTION_GUID = "4e9a2c71-8b35-4d60-a1f4-9c2d7e5b8012"

_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_OR_ISSUE_URL_RE = re.compile(r"/(?:pull|pulls|issues)/([0-9]+)(?:[/?#]|$)")
_API_PULL_ITEM_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/pulls/([0-9]+)$")
_API_ISSUE_ITEM_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/issues/([0-9]+)$")
_API_CREATE_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/(pulls|issues)$")
_API_ISSUE_COMMENT_RE = re.compile(
    r"^/?repos/([^/]+/[^/]+)/issues/(?:([0-9]+)/comments|comments/[0-9]+)$"
)
_API_PULL_COMMENT_RE = re.compile(
    r"^/?repos/([^/]+/[^/]+)/pulls/(?:([0-9]+)/(?:comments(?:/[0-9]+/replies)?|reviews)|comments/[0-9]+)$"
)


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
            derived = str(repos.github_slug(entry.remote or "") or "")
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
    record: tracking.WorktreeRecord, current_project: str | None
) -> tuple[tracking.WorktreeRecord | None, str | None]:
    parsed = record.owner_claim_ref
    if parsed is None or not parsed.worktree_id:
        return None, None
    parent_proj = parsed.project or current_project
    try:
        parent = tracking.load_record_by_id(
            parsed.worktree_id, tracking_path=cfg.tracking_dir(parent_proj)
        )
        if parent is not None:
            return parent, (parent.repo or parent_proj)
    except Exception:
        pass
    return None, None


def _find_target_pr_owner(
    target_project: str | None,
    target_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
) -> tracking.WorktreeRecord | None:
    if not target_project:
        return None
    norm_slug = target_slug.strip().casefold()
    try:
        records = tracking.list_records(
            cfg.tracking_dir(target_project), repo_filter=target_project, copy_records=False
        )
    except Exception:
        return None
    if pr_number is not None:
        for rec in records:
            for pr in rec.prs:
                if pr.number == pr_number and (
                    not pr.repo or pr.repo.strip().casefold() == norm_slug
                ):
                    return rec
    if head_branch:
        clean_head = head_branch.split(":", 1)[-1].strip()
        for rec in records:
            if rec.branch == clean_head or any(p.branch == clean_head for p in rec.prs):
                return rec
    return None


def _find_unique_claimed_child(
    agent_record: tracking.WorktreeRecord, target_project: str | None
) -> tracking.WorktreeRecord | None:
    if not target_project:
        return None
    candidates: list[tracking.WorktreeRecord] = []
    for claim in agent_record.resources:
        if claim.kind != "worktree" or not claim.is_live:
            continue
        ref = str(getattr(claim, "ref", "") or "")
        parts = ref.split("#", 1)[0].split("/")
        if len(parts) >= 3 and parts[-2] == target_project:
            child_id = parts[-1]
        elif len(parts) == 2 and parts[0] == target_project:
            child_id = parts[1]
        else:
            continue
        try:
            child = tracking.load_record_by_id(
                child_id, tracking_path=cfg.tracking_dir(target_project)
            )
            if child is not None and child.status == "active":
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
]:
    """Resolve ``(source_record, source_project, agent_record, agent_project)``."""
    resolved_cwd = (cwd or Path.cwd()).resolve()
    target_project = _project_for_slug(target_repo_slug, config)
    cwd_record, cwd_project = _find_cwd_worktree(resolved_cwd, config)

    # 1. Explicit PR/branch owner in the target project always wins as source_record.
    pr_owner = _find_target_pr_owner(
        target_project, target_repo_slug, pr_number=pr_number, head_branch=head_branch
    )
    if pr_owner is not None:
        owner_rec, owner_proj = _load_owner_record(pr_owner, target_project)
        if (
            owner_rec is None
            and cwd_record is not None
            and cwd_record.worktree_id != pr_owner.worktree_id
        ):
            owner_rec, owner_proj = cwd_record, cwd_project
        return pr_owner, target_project, owner_rec, owner_proj

    # 2. CWD is inside a source worktree of the target project itself.
    if cwd_record is not None and target_project and cwd_project == target_project:
        owner_rec, owner_proj = _load_owner_record(cwd_record, cwd_project)
        return cwd_record, cwd_project, owner_rec, owner_proj

    # 3. CWD is inside a controlling agent worktree (e.g. a control-plane worktree).
    if cwd_record is not None:
        if pr_number is None and head_branch:
            child = _find_unique_claimed_child(cwd_record, target_project)
            if child is not None:
                return child, target_project, cwd_record, cwd_project
        owner_rec, owner_proj = _load_owner_record(cwd_record, cwd_project)
        return cwd_record, cwd_project, owner_rec, owner_proj

    return None, None, None, None


def _publishable_record_codename(
    record: tracking.WorktreeRecord, project: str | None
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
    if prcfg.source_attribution is False:
        return None
    explicit = bool(prcfg.source_attribution_configured)
    if record.codename_source == "custom" and prcfg.source_attribution != "codename":
        return None
    if not attr.may_publish_codename(
        codename_source=record.codename_source,
        source_attribution_configured=explicit,
    ):
        return None
    return public_codename(cname, record.worktree_id)


def _target_allows_raw_internal(
    target_slug: str, target_prcfg: cfg.PRConfig | None, explicit_visibility: str | None
) -> bool:
    if explicit_visibility == "public":
        return False
    if target_prcfg is None or target_prcfg.source_attribution is not True:
        return False
    if explicit_visibility == "internal":
        return True
    try:
        reg = repos.read_registry()
        norm = target_slug.strip().casefold()
        for entry in reg.repos.values():
            derived = str(repos.github_slug(entry.remote or "") or "").casefold()
            if derived == norm and entry.visibility in ("private", "internal"):
                return True
    except Exception:
        pass
    # Non-github.com custom api_base with explicit source_attribution: True is internal.
    api_base = (target_prcfg.api_base or "").strip().lower()
    return bool(api_base and "github.com" not in api_base)


def resolve_publication_marker(
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    head_sha: str = "",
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

    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                target_prcfg = res.repo_config.pr
        except Exception:
            target_prcfg = None
    if target_prcfg is None:
        target_proj = _project_for_slug(target_repo_slug, active_cfg)
        target_cfg = _load_project_cfg(target_proj)
        if target_cfg is not None:
            target_prcfg = target_cfg.default_repo.pr

    if target_prcfg is not None and target_prcfg.source_attribution is False:
        return ""

    source_rec, source_proj, agent_rec, agent_proj = resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        cwd=cwd,
        config=active_cfg,
    )
    if source_rec is None:
        return ""

    if _target_allows_raw_internal(target_repo_slug, target_prcfg, visibility):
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

    source_cname = _publishable_record_codename(source_rec, source_proj)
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
        try:
            enc_token = root_chain._identity_field_for_marker(
                source_rec, source_cfg, head=head_sha
            )
        except Exception:
            enc_token = None

    return attr.build_codename_marker(source_cname, root=root_cname, identity=enc_token)


def stamp_body(
    body: str,
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    head_sha: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Ensure ``body`` carries one valid source-attribution marker when enabled."""
    if _safe_published_marker(body) is not None:
        return body
    marker = resolve_publication_marker(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        head_sha=head_sha,
        cwd=cwd,
        config=config,
        visibility=visibility,
        environ=environ,
    )
    if not marker:
        return body
    return restore_or_preserve_description("", body, fallback_marker=marker)


def _write_temp_body(content: str, cleanup: list[Path]) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="aw-attr-", suffix=".md")
    path = Path(raw_path)
    cleanup.append(path)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    return path


def _parse_selector_number(token: str | None) -> int | None:
    if not token:
        return None
    stripped = token.strip().lstrip("#")
    if stripped.isdigit():
        val = int(stripped)
        return val if val > 0 else None
    m = _PR_OR_ISSUE_URL_RE.search(token)
    return int(m.group(1)) if m else None


def _fetch_gh_item_body(
    gh_executable: str,
    slug: str,
    kind: str,
    selector: str | None,
    *,
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[int | None, str]:
    num = _parse_selector_number(selector)
    if num is not None:
        endpoint = f"repos/{slug}/{'pulls' if kind == 'pr' else 'issues'}/{num}"
        proc = runner(
            [gh_executable, "api", endpoint],
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            try:
                data = json.loads(proc.stdout)
                if isinstance(data, dict):
                    raw_body = data.get("body")
                    return num, (raw_body if isinstance(raw_body, str) else "")
            except ValueError:
                pass
        return num, ""
    if kind == "pr":
        cmd = [gh_executable, "pr", "view"]
        if selector:
            cmd.append(selector)
        cmd.extend(["--repo", slug, "--json", "number,body"])
        proc = runner(
            cmd,
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            try:
                data = json.loads(proc.stdout)
                if isinstance(data, dict):
                    n = data.get("number")
                    b = data.get("body")
                    return (
                        (n if isinstance(n, int) else None),
                        (b if isinstance(b, str) else ""),
                    )
            except ValueError:
                pass
    return None, ""


def _extract_cli_body_arg(
    tokens: list[str],
) -> tuple[list[str], str | None, str | None, str | None]:
    """Parse ``gh <pr|issue> <verb>`` args into ``(rest, body, selector, head)``."""
    out: list[str] = []
    body_text: str | None = None
    selector: str | None = None
    head_branch: str | None = None
    # Flags on gh pr/issue create/edit/comment/review that consume a following value.
    valued_flags = {
        "-R",
        "--repo",
        "-t",
        "--title",
        "-B",
        "--base",
        "-H",
        "--head",
        "-l",
        "--label",
        "--add-label",
        "--remove-label",
        "-a",
        "--assignee",
        "--add-assignee",
        "--remove-assignee",
        "-r",
        "--reviewer",
        "--add-reviewer",
        "--remove-reviewer",
        "-m",
        "--milestone",
        "-p",
        "--project",
        "--add-project",
        "--remove-project",
        "-T",
        "--template",
        "--recover",
    }
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"-b", "--body"} and i + 1 < len(tokens):
            body_text = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--body="):
            body_text = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in {"-F", "--body-file"} and i + 1 < len(tokens):
            fpath = tokens[i + 1]
            body_text = (
                sys.stdin.read() if fpath == "-" else Path(fpath).read_bytes().decode("utf-8")
            )
            i += 2
            continue
        if tok.startswith("--body-file="):
            fpath = tok.split("=", 1)[1]
            body_text = (
                sys.stdin.read() if fpath == "-" else Path(fpath).read_bytes().decode("utf-8")
            )
            i += 1
            continue
        if tok in {"-H", "--head"} and i + 1 < len(tokens):
            head_branch = tokens[i + 1]
            out.extend((tok, tokens[i + 1]))
            i += 2
            continue
        if tok.startswith("--head="):
            head_branch = tok.split("=", 1)[1]
            out.append(tok)
            i += 1
            continue
        if tok in valued_flags and i + 1 < len(tokens):
            out.extend((tok, tokens[i + 1]))
            i += 2
            continue
        if not tok.startswith("-") and selector is None:
            selector = tok
        out.append(tok)
        i += 1
    return out, body_text, selector, head_branch


def _infer_slug(target: str, tokens: Sequence[str]) -> str:
    for idx, tok in enumerate(tokens):
        if tok in {"-R", "--repo"} and idx + 1 < len(tokens):
            cand = tokens[idx + 1].strip()
            if _SLUG_RE.fullmatch(cand):
                return cand
        if tok.startswith("--repo="):
            cand = tok.split("=", 1)[1].strip()
            if _SLUG_RE.fullmatch(cand):
                return cand
    if _SLUG_RE.fullmatch(target.strip()):
        return target.strip()
    try:
        reg = repos.read_registry()
        entry = reg.repos.get(target.strip())
        if entry is not None:
            derived = str(repos.github_slug(entry.remote or "") or "")
            if derived and _SLUG_RE.fullmatch(derived):
                return derived
    except Exception:
        pass
    return ""


def _prepare_gh_api_args(
    gh_executable: str,
    gh_args: list[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None,
    cleanup: list[Path],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    method: str | None = None
    has_write_payload = False
    endpoint_idx: int | None = None
    input_idx: int | None = None
    input_path: str | None = None
    body_field_idx: int | None = None
    body_val: str | None = None

    valued = {"-X", "--method", "-H", "--header", "-q", "--jq", "-t", "--template", "--hostname"}
    field_flags = {"-f", "--raw-field", "-F", "--field"}
    i = 1
    while i < len(gh_args):
        tok = gh_args[i]
        if tok in {"-X", "--method"} and i + 1 < len(gh_args):
            method = gh_args[i + 1].upper()
            i += 2
            continue
        if tok.startswith("--method="):
            method = tok.split("=", 1)[1].upper()
            i += 1
            continue
        if tok == "--input" and i + 1 < len(gh_args):
            has_write_payload = True
            input_idx = i + 1
            input_path = gh_args[i + 1]
            i += 2
            continue
        if tok.startswith("--input="):
            has_write_payload = True
            input_idx = i
            input_path = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in field_flags and i + 1 < len(gh_args):
            has_write_payload = True
            spec = gh_args[i + 1]
            if spec.startswith("body="):
                raw_v = spec.split("=", 1)[1]
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    p = raw_v[1:]
                    body_val = (
                        sys.stdin.read() if p == "-" else Path(p).read_bytes().decode("utf-8")
                    )
                else:
                    body_val = raw_v
                body_field_idx = i
            i += 2
            continue
        if tok in valued and i + 1 < len(gh_args):
            i += 2
            continue
        if not tok.startswith("-") and endpoint_idx is None:
            endpoint_idx = i
        i += 1

    if endpoint_idx is None:
        return gh_args
    eff_method = method or ("POST" if has_write_payload else "GET")
    if eff_method not in {"POST", "PATCH"}:
        return gh_args

    endpoint = gh_args[endpoint_idx].split("?", 1)[0]
    slug = ""
    pr_num: int | None = None
    is_description_rewrite = False
    fetch_kind = "pr"

    if m := _API_PULL_ITEM_RE.match(endpoint):
        if eff_method != "PATCH":
            return gh_args
        slug, pr_num, is_description_rewrite, fetch_kind = m.group(1), int(m.group(2)), True, "pr"
    elif m := _API_ISSUE_ITEM_RE.match(endpoint):
        if eff_method != "PATCH":
            return gh_args
        slug, pr_num, is_description_rewrite, fetch_kind = (
            m.group(1),
            int(m.group(2)),
            True,
            "issue",
        )
    elif m := _API_CREATE_RE.match(endpoint):
        if eff_method != "POST":
            return gh_args
        slug = m.group(1)
    elif m := _API_PULL_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
    elif m := _API_ISSUE_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
    else:
        return gh_args

    def _transform_body(raw_body: str) -> str:
        if is_description_rewrite and pr_num is not None:
            _, current_body = _fetch_gh_item_body(
                gh_executable, slug, fetch_kind, str(pr_num), env=env, runner=runner
            )
            fallback = resolve_publication_marker(
                slug, pr_number=(pr_num if fetch_kind == "pr" else None), cwd=cwd
            )
            if _safe_published_marker(current_body) is None and not fallback:
                return raw_body
            return restore_or_preserve_description(
                current_body, raw_body, fallback_marker=fallback
            )
        if not raw_body.strip() and endpoint.endswith("/reviews"):
            return raw_body
        return stamp_body(raw_body, slug, pr_number=pr_num, cwd=cwd)

    updated = list(gh_args)
    if body_field_idx is not None and body_val is not None:
        new_body = _transform_body(body_val)
        temp = _write_temp_body(new_body, cleanup)
        updated[body_field_idx] = "-F"
        updated[body_field_idx + 1] = f"body=@{temp}"
        return updated

    if input_idx is not None and input_path is not None and input_path != "-":
        try:
            payload = json.loads(Path(input_path).read_bytes().decode("utf-8"))
        except (OSError, UnicodeError, ValueError):
            return gh_args
        if isinstance(payload, dict) and isinstance(payload.get("body"), str):
            payload["body"] = _transform_body(payload["body"])
            temp_json = _write_temp_body(json.dumps(payload, ensure_ascii=False), cleanup)
            if updated[input_idx].startswith("--input="):
                updated[input_idx] = f"--input={temp_json}"
            else:
                updated[input_idx] = str(temp_json)
            return updated
    return gh_args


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
    args = list(gh_args)
    if "--no-attribution" in args:
        return [tok for tok in args if tok != "--no-attribution"], []
    if not auto_attribution_enabled() or len(args) < 2:
        return args, []
    if any(tok in {"-h", "--help"} for tok in args):
        return args, []

    run_fn = subprocess.run if runner is None else runner
    cleanup: list[Path] = []

    try:
        if args[0] == "api":
            return (
                _prepare_gh_api_args(
                    gh_executable, args, env=env, cwd=cwd, cleanup=cleanup, runner=run_fn
                ),
                cleanup,
            )

        group, verb = args[0], args[1]
        if group not in {"pr", "issue"} or verb not in {"create", "edit", "comment", "review"}:
            return args, []
        if any(tok in {"-w", "--web", "-e", "--editor"} for tok in args[2:]):
            return args, []

        slug = _infer_slug(target, args[2:])
        if not slug:
            return args, []

        stripped_tail, body_text, selector, head_branch = _extract_cli_body_arg(args[2:])
        if body_text is None:
            if (
                group == "issue"
                and verb == "create"
                and any(t in {"-t", "--title"} or t.startswith("--title=") for t in stripped_tail)
            ):
                marker = resolve_publication_marker(slug, cwd=cwd)
                if marker:
                    temp = _write_temp_body(f"{marker}\n", cleanup)
                    return [group, verb, *stripped_tail, "--body-file", str(temp)], cleanup
            return args, []

        if verb == "edit":
            item_num, current_body = _fetch_gh_item_body(
                gh_executable, slug, group, selector, env=env, runner=run_fn
            )
            fallback = resolve_publication_marker(
                slug,
                pr_number=(item_num if group == "pr" else None),
                head_branch=head_branch,
                cwd=cwd,
            )
            if _safe_published_marker(current_body) is not None or fallback:
                final_body = restore_or_preserve_description(
                    current_body, body_text, fallback_marker=fallback
                )
            else:
                final_body = body_text
        else:
            if verb == "review" and not body_text.strip():
                return args, []
            pr_num = _parse_selector_number(selector) if group == "pr" else None
            final_body = stamp_body(
                body_text, slug, pr_number=pr_num, head_branch=head_branch, cwd=cwd
            )

        temp = _write_temp_body(final_body, cleanup)
        return [group, verb, *stripped_tail, "--body-file", str(temp)], cleanup
    except Exception:
        # Never block non-PR/emergency gh reads on unexpected wrapper errors, EXCEPT
        # explicit attribution conflicts raised by restore_or_preserve_description.
        for p in cleanup:
            p.unlink(missing_ok=True)
        raise


def sync_reused_pr_metadata(
    config: cfg.Config,
    result: dict[str, object],
    *,
    repo: str | None = None,
    title: str | None = None,
    body: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Update title/description (and restore attribution) when ``create-pr`` reuses an open PR."""
    num = result.get("number")
    clean_title = title.strip() if title and title.strip() else None
    if not isinstance(num, int) or (body is None and clean_title is None):
        return
    slug = str(repo or result.get("repo") or config.default_repo.pr.repository or "").strip()
    if not slug:
        return
    from . import pr_metadata

    meta_res = pr_metadata.update_metadata(config, slug, num, title=clean_title, body=body)
    result["metadata_update"] = meta_res
    if warn is not None and not meta_res.get("ok") and meta_res.get("error"):
        warn(f"Existing PR metadata update did not confirm: {meta_res['error']}")
