"""Opt-in, default-off fail-closed write fencing across PR providers."""

from __future__ import annotations

import os
from typing import Any

from .protocol_errors import ProtocolError

SHADOW_ONLY_ENV = "AGENT_PULL_REQUESTS_SHADOW_ONLY"
SHADOW_ONLY_ERROR_CODE = "shadow_only_mutation_blocked"


class ShadowOnlyMutationBlockedError(ProtocolError):
    """Fail-closed refusal raised before any auth or HTTP call in shadow_only mode."""

    def __init__(
        self,
        action: str,
        *,
        provider: str = "azure-devops",
        vote: int | None = None,
    ) -> None:
        self.code = SHADOW_ONLY_ERROR_CODE
        self.action = action
        self.provider = provider
        self.vote = vote
        detail = f" (vote={vote})" if vote is not None else ""
        super().__init__(
            f"{SHADOW_ONLY_ERROR_CODE}: {provider} {action}{detail} blocked in shadow_only mode",
            transient=False,
        )


def parse_shadow_only_flag(raw: object) -> bool:
    """Validate an explicit ``pr.shadow_only`` boolean setting."""
    if type(raw) is not bool:
        raise ValueError("pr.shadow_only must be a boolean")
    return raw


def effective_shadow_only(*flags: bool) -> bool:
    """Validate and combine explicit boolean shadow_only flags."""
    enabled = False
    for flag in flags:
        if type(flag) is not bool:
            raise ValueError("shadow_only must be a boolean")
        if flag:
            enabled = True
    return enabled


def is_shadow_only_enabled(*, shadow_only: bool = False) -> bool:
    """Return True when shadow_only is explicitly enabled or set via environment."""
    if type(shadow_only) is not bool:
        raise ValueError("shadow_only must be a boolean")
    if shadow_only:
        return True
    raw = os.environ.get(SHADOW_ONLY_ENV, "").strip().lower()
    if not raw or raw in {"0", "false", "no", "off"}:
        return False
    return True


def enforce_mutation_allowed(
    action: str,
    *,
    provider: str,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Refuse outbound provider mutations before any credential lookup or provider IO."""
    if is_shadow_only_enabled(shadow_only=shadow_only):
        raise ShadowOnlyMutationBlockedError(action, provider=provider, vote=vote)


def enforce_ado_mutation_allowed(
    action: str,
    *,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Refuse outbound ADO mutations before any credential lookup or provider IO."""
    enforce_mutation_allowed(
        action, provider="azure-devops", shadow_only=shadow_only, vote=vote,
    )


def enforce_driver_mutation(
    driver: Any,
    config: Any,
    action: str,
    *,
    vote: int | None = None,
) -> None:
    """Enforce shadow_only for a standalone protocol driver before readback or mutation."""
    enforce_mutation_allowed(
        action,
        provider=str(config.protocol),
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)),
            bool(config.shadow_only),
        ),
        vote=vote,
    )


def _slug_from_remote_url(raw: object) -> str:
    from urllib.parse import unquote

    if not isinstance(raw, str):
        return ""
    text = raw.strip().rstrip("/")
    if not text:
        return ""
    if text.endswith(".git"):
        text = text[:-4]
    if "/_git/" in text:
        prefix, repo_name = text.rsplit("/_git/", 1)
        proj = unquote(prefix.rsplit("/", 1)[-1])
        decoded_repo = unquote(repo_name)
        return f"{proj}/{decoded_repo}" if proj and decoded_repo else decoded_repo
    if ":" in text and "://" not in text:
        text = text.split(":", 1)[1]
    elif "://" in text:
        text = text.split("://", 1)[1]
        if "/" in text:
            text = text.split("/", 1)[1]
    parts = [unquote(p) for p in text.strip("/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def _load_config_yaml(path_raw: object) -> dict[str, Any] | None:
    from pathlib import Path

    if not isinstance(path_raw, str) or not path_raw.strip():
        return None
    config_path = Path(path_raw)
    if not config_path.is_file():
        return None
    import yaml

    try:
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _matching_config_pr_sections(
    loaded: dict[str, Any],
    repo: str,
    *,
    default_only: bool = False,
    project: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    candidates: list[dict[str, Any]] = []
    top_pr = loaded.get("pr")
    if isinstance(top_pr, dict):
        candidates.append(top_pr)
    repos = loaded.get("repos")
    is_worker_cfg = isinstance(repos, dict) and "pr-worker" in repos
    if isinstance(repos, dict):
        repo_cf = repo.casefold()
        default_key = str(
            project or loaded.get("repo_name") or loaded.get("default_repo") or ""
        ).strip().casefold()
        for key, entry in repos.items():
            if not isinstance(entry, dict):
                continue
            pr_sec = entry.get("pr")
            if not isinstance(pr_sec, dict):
                continue
            key_cf = key.casefold() if isinstance(key, str) else ""
            if default_only:
                if key == "pr-worker" or len(repos) == 1 or (default_key and key_cf == default_key):
                    candidates.append(pr_sec)
                continue
            entry_repo = str(pr_sec.get("repository") or "").strip()
            remote_slugs = {
                _slug_from_remote_url(entry.get(fld)).casefold()
                for fld in ("remote_url", "url", "remote")
            }
            remote_slugs.discard("")
            if (
                key == "pr-worker"
                or (not repo_cf and (len(repos) == 1 or (default_key and key_cf == default_key)))
                or (key_cf and repo_cf and key_cf == repo_cf)
                or (entry_repo and repo_cf and entry_repo.casefold() == repo_cf)
                or (repo_cf and repo_cf in remote_slugs)
            ):
                candidates.append(pr_sec)
    return candidates, is_worker_cfg


def _config_file_has_any_shadow_only(path_raw: object) -> bool:
    loaded = _load_config_yaml(path_raw)
    if loaded is None:
        return False
    top_pr = loaded.get("pr")
    if isinstance(top_pr, dict) and "shadow_only" in top_pr and parse_shadow_only_flag(top_pr["shadow_only"]):
        return True
    repos = loaded.get("repos")
    if isinstance(repos, dict):
        for entry in repos.values():
            if not isinstance(entry, dict):
                continue
            pr_sec = entry.get("pr")
            if isinstance(pr_sec, dict) and "shadow_only" in pr_sec and parse_shadow_only_flag(pr_sec["shadow_only"]):
                return True
    return False


def _shadow_only_from_config_file(
    path_raw: object, repo: str, *, project: str | None = None,
) -> tuple[str, bool, bool]:
    """Return ``(provider, shadow_only, matched)`` from an explicit Worktrees config file."""
    loaded = _load_config_yaml(path_raw)
    if loaded is None:
        return "", False, False
    candidates, is_worker_cfg = _matching_config_pr_sections(loaded, repo, project=project)
    if not candidates:
        return "", False, False
    provider = ""
    shadow_val = False
    explicit_shadow = False
    for pr_sec in candidates:
        p = str(pr_sec.get("provider") or "").strip()
        if p:
            provider = p
        if "shadow_only" in pr_sec:
            shadow_val = parse_shadow_only_flag(pr_sec["shadow_only"])
            explicit_shadow = True
    return provider, shadow_val, (explicit_shadow or is_worker_cfg)


def _caller_cwd(args: Any) -> Any:
    from pathlib import Path

    claimant = getattr(args, "claimant_dir", None)
    return Path(claimant) if isinstance(claimant, str) and claimant.strip() else None


def _effective_worktree_auto_open(args: Any, *, checkout_resolved: Any = None) -> bool:
    """Resolve Worktrees' effective ``pr.auto_open`` for worktree-mode ``create``."""
    if getattr(args, "no_open", False):
        return False
    from . import worktree_author

    selected_project = worktree_author.resolve_project(args)
    loaded = _load_config_yaml(getattr(args, "config", None))
    if loaded is not None:
        candidates, is_worker_cfg = _matching_config_pr_sections(
            loaded, "", default_only=True, project=selected_project,
        )
        found_auto = False
        auto_val = False
        for pr_sec in candidates:
            if "auto_open" in pr_sec:
                auto_val = bool(pr_sec["auto_open"])
                found_auto = True
        if found_auto:
            return auto_val
        if is_worker_cfg:
            return False
    resolved = checkout_resolved
    if resolved is None:
        from . import worktree_author
        from .repo_config import resolve_repo_config

        try:
            resolved = resolve_repo_config(
                "", cwd=_caller_cwd(args), project=worktree_author.resolve_project(args),
            )
        except (ValueError, OSError):
            return True
    if loaded is not None and resolved.repo:
        repo_candidates, _ = _matching_config_pr_sections(loaded, resolved.repo)
        found_auto = False
        auto_val = False
        for pr_sec in repo_candidates:
            if "auto_open" in pr_sec:
                auto_val = bool(pr_sec["auto_open"])
                found_auto = True
        if found_auto:
            return auto_val
    if resolved.source == "inferred":
        return True
    return bool(resolved.auto_open)


def _pr_sec_fork_info(pr_sec: dict[str, Any]) -> tuple[bool, bool, bool]:
    """Return ``(has_base_fork, base_fork_enabled, role_fork_enabled)`` for one PR config dict."""
    has_base = "fork" in pr_sec
    base_val = False
    if has_base:
        raw_fork = pr_sec["fork"]
        base_val = bool(raw_fork.get("enabled", False)) if isinstance(raw_fork, dict) else bool(raw_fork)
    role_val = False
    raw_roles = pr_sec.get("roles")
    if isinstance(raw_roles, dict):
        for role_cfg in raw_roles.values():
            if not isinstance(role_cfg, dict) or "fork" not in role_cfg:
                continue
            rf = role_cfg["fork"]
            if bool(rf.get("enabled", False)) if isinstance(rf, dict) else bool(rf):
                role_val = True
                break
    return has_base, base_val, role_val


def _effective_worktree_fork_enabled(args: Any, *, checkout_resolved: Any = None) -> bool:
    """Return True when worktree-mode ``create`` may invoke provider-side fork bootstrap."""
    if getattr(args, "confirm_fork", False):
        return True
    from . import worktree_author

    selected_project = worktree_author.resolve_project(args)
    loaded = _load_config_yaml(getattr(args, "config", None))
    if loaded is not None:
        candidates, is_worker_cfg = _matching_config_pr_sections(
            loaded, "", default_only=True, project=selected_project,
        )
        found_fork = False
        fork_val = False
        role_fork = False
        for pr_sec in candidates:
            has_base, base_val, rf = _pr_sec_fork_info(pr_sec)
            if has_base:
                fork_val = base_val
                found_fork = True
            if rf:
                role_fork = True
        if role_fork or (found_fork and fork_val):
            return True
        if is_worker_cfg:
            return False
    resolved = checkout_resolved
    if resolved is None:
        from . import worktree_author
        from .repo_config import resolve_repo_config

        try:
            resolved = resolve_repo_config(
                "", cwd=_caller_cwd(args), project=worktree_author.resolve_project(args),
            )
        except (ValueError, OSError):
            return False
    if loaded is not None and resolved.repo:
        repo_candidates, _ = _matching_config_pr_sections(loaded, resolved.repo)
        found_fork = False
        fork_val = False
        role_fork = False
        for pr_sec in repo_candidates:
            has_base, base_val, rf = _pr_sec_fork_info(pr_sec)
            if has_base:
                fork_val = base_val
                found_fork = True
            if rf:
                role_fork = True
        if role_fork or (found_fork and fork_val):
            return True
        if found_fork and not fork_val and not bool(getattr(resolved, "role_fork_enabled", False)):
            return False
    return bool(getattr(resolved, "fork_enabled", False)) or bool(
        getattr(resolved, "role_fork_enabled", False)
    )


def _worktree_admin_id_from_git_pointer(git_root: Any) -> str:
    """Read linked worktree admin ID from ``.git`` file's ``gitdir:`` pointer (zero subprocesses)."""
    from pathlib import Path

    if not isinstance(git_root, Path):
        return ""
    dot_git = git_root / ".git"
    if not dot_git.is_file():
        return ""
    try:
        for raw_line in dot_git.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.lower().startswith("gitdir:"):
                raw_target = line.split(":", 1)[1].strip()
                if not raw_target:
                    return ""
                target = Path(raw_target)
                if not target.is_absolute():
                    target = (git_root / target).resolve()
                if target.parent.name == "worktrees" and target.name and target.name != "worktrees":
                    return target.name
                return ""
    except (OSError, UnicodeError):
        return ""
    return ""


_PR_NON_TERMINAL_STATES = frozenset({"creating", "open", "active", ""})


def _read_local_active_pr_info(
    args: Any, *, checkout_resolved: Any = None, branch: str = "",
) -> tuple[str, str, bool] | None:
    """Read tracked PR ``(repo, branch, is_terminal)`` from local worktree YAML (zero subprocesses)."""
    from pathlib import Path
    import yaml
    from . import repo_config, worktree_author

    cwd = _caller_cwd(args) or Path.cwd()
    git_root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
    worktree_id = (
        str(getattr(args, "worktree_id", "") or "").strip()
        or _worktree_admin_id_from_git_pointer(git_root)
        or (git_root.name if git_root is not None else cwd.name)
    )
    if not worktree_id:
        return None
    project = worktree_author.resolve_project(args) or ""
    if not project:
        resolved = checkout_resolved
        if resolved is None:
            try:
                resolved = repo_config.resolve_repo_config("", cwd=cwd)
            except (ValueError, OSError):
                return None
        project = resolved.project
    if not project:
        return None
    resolved_home = repo_config._home_dir()
    wt_home, mode = repo_config._resolve_worktrees_root(resolved_home, None)
    proj_dir = repo_config._project_config_dir(
        project, home=resolved_home, worktrees_home=wt_home, mode=mode,
    )
    if proj_dir is None:
        return None
    rec_path = proj_dir / "worktrees" / f"{worktree_id}.yaml"
    if not rec_path.is_file():
        return None
    try:
        data = yaml.safe_load(rec_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    raw_prs = data.get("prs")
    if isinstance(raw_prs, list):
        prs = raw_prs
    elif isinstance(data.get("pr"), dict):
        prs = [data["pr"]]
    else:
        return None
    if not prs:
        return None
    valid = [(i, p) for i, p in enumerate(prs) if isinstance(p, dict)]
    if not valid:
        return None
    non_terminal = [
        (i, p) for i, p in valid
        if str(p.get("state") or "").strip().lower() in _PR_NON_TERMINAL_STATES
    ]
    record_repo = str(data.get("repo") or "").strip()
    if branch:
        matched = next(
            (p for _, p in non_terminal if str(p.get("branch") or "").strip() == branch),
            None,
        )
        if matched is None:
            return None
        matched_repo = str(matched.get("repo") or "").strip() or record_repo
        return matched_repo, branch, False
    pool = non_terminal or valid
    _, active = max(pool, key=lambda item: (str(item[1].get("opened_at") or ""), item[0]))
    active_repo = str(active.get("repo") or "").strip() or record_repo
    active_branch = str(active.get("branch") or "").strip()
    is_terminal = str(active.get("state") or "").strip().lower() not in _PR_NON_TERMINAL_STATES
    return active_repo, active_branch, is_terminal


def resolve_local_shadow_only(
    args: Any, provider: str = "", *, repo_override: str = "", checkout_resolved: Any = None,
) -> tuple[str, bool]:
    """Resolve target repository ``(provider, shadow_only)`` from local config/env."""
    from . import worktree_author

    repo = (repo_override or str(getattr(args, "repo", "") or "")).strip()
    target_project = None if repo else worktree_author.resolve_project(args)
    cfg_provider, cfg_shadow, cfg_matched = _shadow_only_from_config_file(
        getattr(args, "config", None), repo, project=target_project,
    )
    eff_provider = provider or cfg_provider
    if cfg_matched:
        return eff_provider or "unknown", cfg_shadow
    if (
        checkout_resolved is not None
        and (
            not repo
            or (checkout_resolved.repo and repo.casefold() == checkout_resolved.repo.casefold())
        )
    ):
        resolved = checkout_resolved
    else:
        from . import worktree_author
        from .repo_config import resolve_repo_config

        cwd = _caller_cwd(args)
        target_project = None if repo else worktree_author.resolve_project(args)
        try:
            resolved = resolve_repo_config(
                repo,
                cwd=cwd,
                project=target_project,
                protocol=eff_provider or None,
            )
        except ValueError as exc:
            if not repo and "cannot resolve repository" in str(exc):
                return eff_provider or "unknown", False
            raise
        except OSError:
            if not repo:
                return eff_provider or "unknown", False
            raise
    if not repo and getattr(args, "config", None) and resolved.repo:
        cfg2_provider, cfg2_shadow, cfg2_matched = _shadow_only_from_config_file(
            getattr(args, "config", None), resolved.repo,
        )
        if cfg2_matched:
            return str(cfg2_provider or resolved.protocol or eff_provider or "unknown"), cfg2_shadow
    return str(resolved.protocol or eff_provider or "unknown"), bool(resolved.shadow_only)


_NATIVE_MUTATION_ACTIONS: dict[str, str] = {
    "close": "close_pr",
    "abandon": "close_pr",
    "ready": "mark_ready",
    "update": "update_pull",
    "nudge": "request_review",
    "resolve-thread": "resolve_thread",
    "reopen-thread": "reopen_thread",
    "comment": "comment-post",
    "review": "review-submit",
    "create": "create_pull",
    "merge": "merge_pull",
}


def preflight_native_mutation(
    args: Any,
    *,
    launch: list[str] | None = None,
    repo_override: str = "",
    worktree_create: bool = False,
) -> None:
    """Enforce shadow_only before native mutation dispatch or ledger admission."""
    cmd = str(getattr(args, "command", "") or "")
    if cmd == "status" and getattr(args, "resolve_threads", False):
        action: str | None = "resolve_thread"
    else:
        action = _NATIVE_MUTATION_ACTIONS.get(cmd)
    if action is None:
        return
    if getattr(args, "dry_run", False):
        return
    if cmd == "abandon" and str(getattr(args, "creation", "") or "").strip():
        return
    checkout_state: list[Any] = []

    def _get_checkout_resolved() -> Any:
        if not checkout_state:
            from . import worktree_author
            from .repo_config import resolve_repo_config

            try:
                checkout_state.append(
                    resolve_repo_config(
                        "",
                        cwd=_caller_cwd(args),
                        project=worktree_author.resolve_project(args),
                    )
                )
            except ValueError as exc:
                if "cannot resolve repository" in str(exc):
                    checkout_state.append(None)
                else:
                    raise
            except OSError:
                checkout_state.append(None)
        return checkout_state[0]

    if cmd == "create" and worktree_create:
        checkout = _get_checkout_resolved()
        will_open = (
            not getattr(args, "no_open", False)
            and _effective_worktree_auto_open(args, checkout_resolved=checkout)
        )
        if _effective_worktree_fork_enabled(args, checkout_resolved=checkout):
            fork_provider, fork_shadow = resolve_local_shadow_only(
                args, checkout_resolved=checkout,
            )
            enforce_mutation_allowed(
                "ensure_fork",
                provider=fork_provider,
                shadow_only=fork_shadow,
            )
        if not will_open:
            return
    eff_repo = repo_override
    if (
        not eff_repo
        and not str(getattr(args, "repo", "") or "").strip()
        and not is_shadow_only_enabled()
    ):
        from agent_procutil.owned_process import OwnedCleanupError
        from . import worktree_author

        has_cfg_shadow = _config_file_has_any_shadow_only(getattr(args, "config", None))
        if cmd == "create":
            if not getattr(args, "new", False):
                explicit_branch = str(getattr(args, "branch", "") or "").strip()
                info: tuple[str, str, bool] | None = None
                if has_cfg_shadow and launch:
                    try:
                        info = worktree_author.resolve_active_pr_info(
                            args, launch, worktree_author._peer_run_kwargs(args),
                            branch=explicit_branch,
                        )
                    except OwnedCleanupError:
                        raise
                    except Exception:
                        info = None
                else:
                    info = _read_local_active_pr_info(
                        args,
                        checkout_resolved=_get_checkout_resolved(),
                        branch=explicit_branch,
                    )
                if info is not None:
                    active_repo, active_branch, is_terminal = info
                    if (
                        not is_terminal
                        and active_repo
                        and (not explicit_branch or explicit_branch == active_branch)
                    ):
                        eff_repo = active_repo
        elif not (cmd == "merge" and getattr(args, "all", False)):
            if has_cfg_shadow and launch:
                try:
                    active_repo, _ = worktree_author.resolve_active_pr(
                        args, launch, worktree_author._peer_run_kwargs(args),
                    )
                    eff_repo = active_repo
                except OwnedCleanupError:
                    raise
                except Exception:
                    eff_repo = ""
            else:
                info = _read_local_active_pr_info(
                    args, checkout_resolved=_get_checkout_resolved(),
                )
                if info is not None and info[0]:
                    eff_repo = info[0]
    provider, local_shadow = resolve_local_shadow_only(
        args,
        repo_override=eff_repo,
        checkout_resolved=(checkout_state[0] if checkout_state else None),
    )
    vote: int | None = None
    if cmd == "review" and provider == "azure-devops":
        from .protocol_base import ADO_VERDICT_VOTE_CODES

        raw_event = getattr(args, "event", "")
        canonical = raw_event.strip().upper() if isinstance(raw_event, str) else ""
        vote = ADO_VERDICT_VOTE_CODES.get(canonical)
    enforce_mutation_allowed(
        action,
        provider=provider,
        shadow_only=local_shadow,
        vote=vote,
    )


__all__ = [
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "effective_shadow_only",
    "enforce_ado_mutation_allowed",
    "enforce_driver_mutation",
    "enforce_mutation_allowed",
    "is_shadow_only_enabled",
    "parse_shadow_only_flag",
    "preflight_native_mutation",
    "resolve_local_shadow_only",
]
