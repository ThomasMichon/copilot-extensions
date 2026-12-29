"""``repos gh`` command handler with account token injection and source attribution."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType

from . import output
from .repos_gh_entry import gh_args_need_attribution
from .repos_registry_reader import RepositoryResolutionError


def _activate_lightweight_project(explicit_project: str | None) -> None:
    """Resolve and activate the active project without importing ``__main__``."""
    from . import config as cfg
    from .identity_read_entry import _cwd_inside_project, _resolve_project_lightweight

    if cfg.active_project() and not explicit_project:
        return
    os.environ.pop("AGENT_WORKTREES_PROJECT_ROUTED", None)
    project, assumed = _resolve_project_lightweight(explicit_project)
    if project:
        cfg.set_active_project(project)
        if explicit_project and isinstance(assumed, Path) and not _cwd_inside_project(assumed):
            try:
                os.chdir(assumed)
            except OSError:
                pass


def _infer_active_github_slug_lightweight(explicit_project: str | None) -> str | None:
    from . import config as cfg
    from . import git_ops, pr_config, repos

    _activate_lightweight_project(explicit_project)
    config = cfg.load_config()
    try:
        remote = pr_config._resolve_repo_remote(config, config.default_repo)
    except Exception:
        return None
    if not repos.github_owner(remote):
        return None
    return git_ops.slug_from_url(remote)


def _prepare_args(
    executable: str,
    target: str,
    gh_args: Sequence[str],
    *,
    env: Mapping[str, str],
    host_mod: ModuleType | None,
    explicit_project: str | None,
) -> tuple[list[str], list[Path]]:
    needs_attribution, effective_args = gh_args_need_attribution(gh_args)
    if not needs_attribution:
        return effective_args, []
    if host_mod is None:
        _activate_lightweight_project(explicit_project)
    from . import auto_attribution

    return auto_attribution.prepare_gh_invocation(executable, target, gh_args, env=env)


def run_repos_gh(
    rest: Sequence[str],
    *,
    host_mod: ModuleType | None = None,
    explicit_project: str | None = None,
) -> int:
    """Execute ``repos gh`` while preserving ``repos_cli`` monkeypatch seams."""
    from . import git_ops, repos

    if host_mod is None and explicit_project:
        _activate_lightweight_project(explicit_project)

    args = list(rest)
    require_account = bool(args and args[0] == "--require-account")
    if require_account:
        args = args[1:]
    target: str | None = None
    if args and args[0] == "--":
        gh_args = args[1:]
    elif args and not args[0].startswith("-"):
        target = args[0]
        gh_args = args[1:]
        if gh_args and gh_args[0] == "--":
            gh_args = gh_args[1:]
    else:
        gh_args = args
    if target is None:
        if host_mod is not None:
            from . import config as cfg

            target = host_mod._core()._infer_active_github_slug(cfg.load_config())
        else:
            try:
                target = _infer_active_github_slug_lightweight(explicit_project)
            except Exception as exc:
                output.err(str(exc))
                return 1
    if not target or not gh_args:
        output.err(
            "Usage: repos gh [owner|owner/name|registered-repo-name] "
            "[--] <gh args...>  "
            "(repo inferred from the active project when omitted)"
        )
        return 1
    which_fn = host_mod.shutil.which if host_mod is not None else shutil.which
    run_fn = host_mod.subprocess.run if host_mod is not None else subprocess.run
    sys_mod = host_mod.sys if host_mod is not None else sys
    executable = which_fn("gh")
    if executable is None:
        output.err("gh CLI not found on PATH")
        return 1
    if repos.is_unresolved_registered_target(target):
        output.err(
            f"'{target}' is a registered repo whose remote has no derivable "
            "GitHub owner -- refusing to run gh under ambient auth for a "
            "known-but-unresolvable identity. Pass an explicit owner/name, "
            "or set an account: override for this repo."
        )
        return 1
    try:
        if require_account:
            from agent_procutil import no_window_kwargs

            from .github_credentials import CredentialObservationError
            from .repos_gh_credentials import environment

            try:
                env = environment(target)
            except (ValueError, CredentialObservationError) as exc:
                output.err(str(exc))
                return 1
            prepared_args, temp_files = _prepare_args(
                executable,
                target,
                gh_args,
                env=env,
                host_mod=host_mod,
                explicit_project=explicit_project,
            )
            try:
                return int(
                    run_fn(
                        [executable, *prepared_args],
                        env=env,
                        stdout=sys_mod.stdout.buffer,
                        stderr=sys_mod.stderr.buffer,
                        **no_window_kwargs(),
                    ).returncode
                )
            finally:
                for tf in temp_files:
                    tf.unlink(missing_ok=True)
        if host_mod is not None:
            env, login, injected = host_mod._core()._gh_env_for_repo(target)
        else:
            from .github_credentials import gh_env_for_repo

            env, login, injected = gh_env_for_repo(target)
    except (git_ops.AccountCredentialError, RepositoryResolutionError, OSError, ValueError) as exc:
        output.err(str(exc))
        return 1
    if login and not injected:
        output.warn(f"could not mint a gh token for '{login}'; using ambient auth")
    try:
        prepared_args, temp_files = _prepare_args(
            executable,
            target,
            gh_args,
            env=env,
            host_mod=host_mod,
            explicit_project=explicit_project,
        )
    except (OSError, ValueError) as exc:
        output.err(str(exc))
        return 1
    try:
        return int(run_fn([executable, *prepared_args], env=env).returncode)
    finally:
        for tf in temp_files:
            tf.unlink(missing_ok=True)
