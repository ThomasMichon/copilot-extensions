"""``repos gh`` command handler with account token injection and source attribution."""

from __future__ import annotations

from collections.abc import Sequence
from types import ModuleType

from . import auto_attribution, output
from . import config as cfg
from .repos_registry_reader import RepositoryResolutionError


def run_repos_gh(rest: Sequence[str], *, host_mod: ModuleType) -> int:
    """Execute ``repos gh`` while preserving ``repos_cli`` monkeypatch seams."""
    from . import git_ops, repos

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
        target = host_mod._core()._infer_active_github_slug(cfg.load_config())
    if not target or not gh_args:
        output.err(
            "Usage: repos gh [owner|owner/name|registered-repo-name] "
            "[--] <gh args...>  "
            "(repo inferred from the active project when omitted)"
        )
        return 1
    executable = host_mod.shutil.which("gh")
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
            prepared_args, temp_files = auto_attribution.prepare_gh_invocation(
                executable, target, gh_args, env=env
            )
            try:
                return int(
                    host_mod.subprocess.run(
                        [executable, *prepared_args],
                        env=env,
                        stdout=host_mod.sys.stdout.buffer,
                        stderr=host_mod.sys.stderr.buffer,
                        **no_window_kwargs(),
                    ).returncode
                )
            finally:
                for tf in temp_files:
                    tf.unlink(missing_ok=True)
        env, login, injected = host_mod._core()._gh_env_for_repo(target)
    except (git_ops.AccountCredentialError, RepositoryResolutionError, OSError, ValueError) as exc:
        output.err(str(exc))
        return 1
    if login and not injected:
        output.warn(f"could not mint a gh token for '{login}'; using ambient auth")
    try:
        prepared_args, temp_files = auto_attribution.prepare_gh_invocation(
            executable, target, gh_args, env=env
        )
    except (OSError, ValueError) as exc:
        output.err(str(exc))
        return 1
    try:
        return int(host_mod.subprocess.run([executable, *prepared_args], env=env).returncode)
    finally:
        for tf in temp_files:
            tf.unlink(missing_ok=True)
