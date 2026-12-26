"""Private push transport, shared by ancestry and proved owned-PR replay policies."""

from __future__ import annotations

import subprocess
import logging
import re
import tempfile
import shlex
import uuid
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

from . import git_acquisition_budget, git_ops, push_timeout
from .github_credentials import GitAuthArgs

_destination: ContextVar[
    tuple[str, tuple[str, ...], tuple[tuple[str, str], ...], str | None] | None
] = ContextVar("push_destination", default=None)
REMOTE_TRANSPORT_SETTINGS = ("receivepack", "uploadpack", "proxy", "proxyauthmethod", "vcs", "mirror", "pushoption")


def _partial_output(raw: str | bytes | None) -> str:
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw or ""


def _auth_attempts(auth: list[str]) -> list[list[str]]:
    if auth and isinstance(auth, GitAuthArgs) and auth.allow_ambient_retry:
        return [auth, []]
    return [auth]


@contextmanager
def pinned_destination(remote: str, urls: tuple[str, ...],
                       settings: tuple[tuple[str, str], ...] = (), *,
                       fetch_url: str | None = None) -> Iterator[None]:
    """Bind this publication's transport/auth to an already verified URL."""
    token = _destination.set((remote, urls, settings, fetch_url))
    try:
        yield
    finally:
        _destination.reset(token)

def captured_urls(remote: str) -> tuple[str, ...]:
    snapshot = _destination.get()
    return snapshot[1] if snapshot and snapshot[0] == remote else ()


@contextmanager
def _url_aliases(
    pairs: Sequence[tuple[str, str]], *, logical_remote: str = "", logical_fetch: str = "",
) -> Iterator[list[str]]:
    def quoted(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'
    with tempfile.TemporaryDirectory(prefix="agent-worktrees-url-config-") as directory:
        config = Path(directory) / "pin.config"
        content = "".join(
            f"[url {quoted(url)}]\n\tinsteadOf = {quoted(alias)}\n"
            for url, alias in pairs
        )
        if logical_remote:
            fetch_alias = f"agent-worktrees-hook-fetch-{uuid.uuid4().hex}"
            fetch_url = logical_fetch or pairs[0][0]
            content += f"[url {quoted(fetch_url)}]\n\tinsteadOf = {quoted(fetch_alias)}\n"
            content += (f"[remote {quoted(logical_remote)}]\n\turl = \"\"\n"
                        f"\turl = {quoted(fetch_alias)}\n\tpushurl = \"\"\n")
            content += "".join(f"\tpushurl = {quoted(alias)}\n" for _url, alias in pairs)
        config.write_text(content, encoding="utf8")
        yield ["-c", f"include.path={config.as_posix()}"]


@contextmanager
def _hook_identity(remote: str, cwd: str | Path) -> Iterator[list[str]]:
    """Forward the real pre-push hook unchanged except for its logical remote name."""
    hook = git_ops.git("rev-parse", "--git-path", "hooks/pre-push", cwd=cwd,
                       isolated_repository=True).stdout.strip()
    path = Path(cwd, hook).resolve()
    if not path.is_file() or (os.name != "nt" and not os.access(path, os.X_OK)):
        yield []
        return
    with tempfile.TemporaryDirectory(prefix="agent-worktrees-push-hook-") as directory:
        proxy = Path(directory) / "pre-push"
        proxy.write_text(
            "#!/bin/sh\nexec " + shlex.quote(path.as_posix()) + " " +
            shlex.quote(remote) + ' "$2"\n', encoding="utf-8", newline="\n",
        )
        proxy.chmod(0o700)
        yield ["-c", f"core.hooksPath={Path(directory).as_posix()}"]


def validate_force_push(
    branch: str, *, allow_history_rewrite: bool, force_with_lease: bool,
    force_with_lease_expect: str | None, force: bool,
) -> str:
    """Validate low-level history-rewrite and unleased force-push guards."""
    if force:
        source, separator, destination = branch.rpartition(":")
        dest_branch = destination.removeprefix("refs/heads/")
        if (not allow_history_rewrite or force_with_lease or force_with_lease_expect is not None
                or not separator or not source or source.startswith(("-", "+"))
                or not destination.startswith("refs/heads/") or "/" not in dest_branch
                or dest_branch in {"main", "master", "dev"} or dest_branch.startswith(("worktree/", "release/"))):
            return "Unleased force pushes require explicit rewrite authorization for a private refs/heads/ branch."
    if allow_history_rewrite and not force_with_lease_expect and not force:
        return "History rewrites require an exact expected-head lease."
    return ""


def push(
    remote: str, branch: str, *, cwd: str | Path,
    force_with_lease: bool = False, force_with_lease_expect: str | None = None,
    force: bool = False,
    timeout: float | None = push_timeout.DEFAULT_PUSH_TIMEOUT,
) -> git_ops.PushResult:
    if force:
        source, separator, target = branch.rpartition(":")
        if separator and source and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", source):
            resolved = git_ops.git(
                "--no-replace-objects", "rev-parse", "--verify", f"{source}^{{commit}}",
                cwd=cwd, check=False, isolated_repository=True,
            )
            resolved_sha = resolved.stdout.strip()
            if resolved.returncode != 0 or not resolved_sha:
                return git_ops.PushResult(
                    ok=False,
                    stderr=resolved.stderr or f"Cannot resolve push source: {source}",
                )
            branch = f"{resolved_sha}:{target}"
    extra = (["--force"] if force else
             [f"--force-with-lease={branch.rsplit(':', 1)[-1]}:{force_with_lease_expect}"]
             if force_with_lease_expect is not None else
             ["--force-with-lease"] if force_with_lease else [])
    pinned = _destination.get()
    prior_tracked = _read_tracking_tip(remote, branch, cwd) if (force and pinned and pinned[0] == remote) else None
    destinations = pinned[1] if pinned and pinned[0] == remote else ()
    destination = destinations[0] if destinations else remote
    transport_remote = f"agent-worktrees-pinned-{uuid.uuid4().hex}" if destinations else remote
    destination_args = ([
        "-c", f"remote.{transport_remote}.url={destination}",
        *[argument for key, value in pinned[2] for argument in (
            "-c", f"remote.{transport_remote}.{key}={value}",
        )],
        *[argument for index, url in enumerate(destinations) for argument in (
            "-c", f"remote.{transport_remote}.pushurl={transport_remote}-url-{index}",
        )],
    ] if pinned and pinned[0] == remote else [])
    auth_destination = next((url for url in destinations if url.lower().startswith("https://")), destination)
    try:
        auth_args = (git_ops._auth_config_args_for_url(auth_destination) if pinned and pinned[0] == remote
                     else git_ops._auth_config_args(remote, cwd=cwd))
    except git_ops.GitError as exc:
        return git_ops.PushResult(ok=False, stderr=exc.stderr)
    attempts = _auth_attempts(auth_args)
    last_stderr = last_stdout = ""
    returncode = None
    for prefix in attempts:
        try:
            aliases = [(url, f"{transport_remote}-url-{index}") for index, url in enumerate(destinations)]
            alias_context: AbstractContextManager[list[str]]
            hook_context: AbstractContextManager[list[str]]
            if destinations:
                alias_context = _url_aliases(
                    aliases, logical_remote=remote, logical_fetch=(pinned[3] or "") if pinned else "",
                )
                hook_context = _hook_identity(remote, cwd)
            else:
                alias_context, hook_context = nullcontext([]), nullcontext([])
            with alias_context as alias_args, hook_context as hook_args:
                result = git_ops.git(
                    *prefix, *destination_args, *alias_args, *hook_args, "push", transport_remote, branch, *extra, "--quiet",
                    cwd=cwd, check=False, timeout=timeout, kill_tree=True,
                    isolated_repository=True,
                )
        except subprocess.TimeoutExpired as exc:
            return git_ops.PushResult(
                ok=False, stderr=push_timeout.message(exc, timeout),
                timeout_streams=(_partial_output(exc.stdout), _partial_output(exc.stderr)),
            )
        if result.returncode == 0:
            warning = ""
            if pinned and pinned[0] == remote:
                try:
                    _refresh_tracking(remote, destinations, branch, cwd, timeout,
                                      force_with_lease_expect, force=force, prior_tracked=prior_tracked)
                except (OSError, git_ops.GitError, TimeoutError, subprocess.TimeoutExpired) as exc:
                    if isinstance(exc, subprocess.TimeoutExpired):
                        detail = f"remote-ref probe timed out after {exc.timeout:g} seconds"
                    else:
                        detail = exc.stderr if isinstance(exc, git_ops.GitError) else str(exc)
                    warning = (f"Push succeeded, but local remote-tracking refresh failed: "
                               f"{type(exc).__name__}: {detail.strip() or 'no further diagnostic details'}.")
                    logging.getLogger("agent-worktrees").warning(warning)
            return git_ops.PushResult(ok=True, stderr=warning, returncode=0)
        last_stderr, last_stdout = result.stderr or last_stderr, result.stdout or last_stdout
        returncode = result.returncode
    return git_ops.PushResult(ok=False, stderr=last_stderr, stdout=last_stdout, returncode=returncode)


def observed_ref(remote: str, destinations: tuple[str, ...], target: str,
                 cwd: str | Path) -> str:
    """Read a pinned exact ref: its SHA, empty when absent, or raise on failure."""
    alias = f"agent-worktrees-observe-{uuid.uuid4().hex}-url"
    pinned = _destination.get()
    probe_settings = tuple((key, value) for key, value in (pinned[2] if pinned else ())
                           if key in ("uploadpack", "proxy", "proxyauthmethod", "vcs"))
    probe_remote = f"agent-worktrees-probe-{uuid.uuid4().hex}"
    with git_acquisition_budget.acquisition_budget(
        time.monotonic() + git_acquisition_budget.NETWORK_HARD_TIMEOUT,
    ), _url_aliases([(destinations[0], alias)]) as alias_args:
        auth = git_ops._auth_config_args_for_url(destinations[0])
        for prefix in _auth_attempts(auth):
            published = git_ops.git(
                *prefix, *alias_args,
                "-c", f"remote.{probe_remote}.url={alias}",
                *[argument for key, value in probe_settings for argument in (
                    "-c", f"remote.{probe_remote}.{key}={value}",
                )],
                "ls-remote", probe_remote, target, cwd=cwd,
                check=False, timeout=git_acquisition_budget.NETWORK_HARD_TIMEOUT,
                soft_timeout=git_acquisition_budget.NETWORK_SOFT_TIMEOUT,
                kill_tree=True, isolated_repository=True,
            )
            if published.returncode == 0:
                break
    rows = [line.split() for line in published.stdout.splitlines()]
    sha = next((row[0] for row in rows if len(row) == 2 and row[1] == target), "")
    if published.returncode:
        raise OSError("Cannot observe published remote ref for tracking refresh")
    return sha


def published_ref(remote: str, destinations: tuple[str, ...], target: str,
                  cwd: str | Path) -> str:
    """Require a present pinned ref for post-push tracking refresh."""
    sha = observed_ref(remote, destinations, target, cwd)
    if not sha:
        raise OSError("Cannot observe published remote ref for tracking refresh")
    return sha


def _tracking_ref(remote: str, target: str, cwd: str | Path) -> str:
    """Resolve the remote-tracking ref for *target*, or '' when unmapped/excluded."""
    mappings = git_ops.git("config", "--get-all", f"remote.{remote}.fetch",
                           cwd=cwd, check=False, isolated_repository=True).stdout.splitlines()
    for mapping in mappings:
        if not mapping.startswith("^"):
            continue
        excluded = mapping[1:]
        if excluded == target:
            return ""
        if excluded.count("*") == 1:
            prefix, suffix = excluded.split("*")
            if target.startswith(prefix) and target.endswith(suffix) and len(target) >= len(prefix) + len(suffix):
                return ""
    for mapping in mappings:
        fetch_source, _, fetch_target = mapping.lstrip("+").partition(":")
        if fetch_source == target and fetch_target:
            return fetch_target
        if fetch_source.count("*") == 1 and fetch_target.count("*") == 1:
            prefix, suffix = fetch_source.split("*")
            if not target.startswith(prefix) or (suffix and not target.endswith(suffix)):
                continue
            end = len(target) - len(suffix) if suffix else len(target)
            if end < len(prefix):
                continue
            return fetch_target.replace("*", target[len(prefix):end])
    return ""


def _read_tracking_tip(remote: str, refspec: str, cwd: str | Path) -> str:
    """Snapshot the local tracking ref tip before an unlocked force push or probe."""
    _, separator, target = refspec.partition(":")
    if not separator:
        target = "refs/heads/" + refspec.removeprefix("refs/heads/")
    if not target.startswith("refs/heads/"):
        return ""
    tracked = _tracking_ref(remote, target, cwd)
    if not tracked:
        return ""
    return git_ops.git("rev-parse", "--verify", tracked, cwd=cwd,
                       check=False, isolated_repository=True).stdout.strip()


def _refresh_tracking(remote: str, destinations: tuple[str, ...], refspec: str, cwd: str | Path,
                      timeout: float | None, expected: str | None = None, *, force: bool = False,
                      prior_tracked: str | None = None) -> None:
    """Preserve Git's named-remote tracking update only for the still-matching remote."""
    from . import pr_publish

    source, separator, target = refspec.partition(":")
    if not separator:
        source = ""
        target = "refs/heads/" + refspec.removeprefix("refs/heads/")
    if not target.startswith("refs/heads/"):
        return
    if force and prior_tracked is None:
        prior_tracked = _read_tracking_tip(remote, refspec, cwd)
    sha = published_ref(remote, destinations, target, cwd)
    with pr_publish.publish_lock(str(cwd), acquire_timeout=1.0):
        current = git_ops.git("remote", "get-url", "--push", "--all", remote,
                              cwd=cwd, check=False, isolated_repository=True)
        if current.returncode or tuple(current.stdout.splitlines()) != destinations:
            return
        pinned = _destination.get()
        if pinned and pinned[0] == remote and pinned[3] is not None:
            current_fetch = git_ops.git("remote", "get-url", remote, cwd=cwd,
                                        check=False, isolated_repository=True)
            if current_fetch.returncode or current_fetch.stdout.rstrip("\r\n") != pinned[3]:
                return
        tracked = _tracking_ref(remote, target, cwd)
        if not tracked:
            return
        previous = git_ops.git("rev-parse", "--verify", tracked, cwd=cwd,
                               check=False, isolated_repository=True).stdout.strip()
        if (previous and not (force and source == sha and previous == prior_tracked)
                and previous != expected
                and not git_ops.is_commit_ancestor(previous, sha, cwd=cwd)):
            # Another completed publication or concurrent fetch may already have
            # advanced this tracking ref. Never roll it back to an older push.
            return
        git_ops.git("update-ref", tracked, sha, previous or "0" * len(sha), cwd=cwd,
                    isolated_repository=True)
