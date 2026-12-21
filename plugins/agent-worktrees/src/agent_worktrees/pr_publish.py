"""Publishing a tracked PR's head from ``push-changes`` and ``create-pr``.

A PR's head can live on a remote other than the repo's own: the role-aware
fork-PR flow publishes it to the caller's fork (``pr.fork.remote``), and
``create-pr`` records that remote on the PR (``PRRecord.remote``). Every later
update of the head must go to that same remote -- pushing it to the repo's own
remote instead creates a second branch the PR never sees, and the PR is left
on its old head.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, replace
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import BinaryIO, TypedDict

from . import git_acquisition_budget, git_ops, output, publication_deadline, push_timeout, tracking
from .config import Config, PRConfig, RepoConfig, SourceAttribution

#: Why ``push-changes``/``create-pr`` refuse when :func:`push_remote` can't tell.
UNREADABLE_REMOTE = (
    "Couldn't tell which remote holds this PR's head: the remote it was published to "
    "is gone from this checkout, a fork or the repo's own remote couldn't be read in "
    "time, or the branch is on several of them and the provider's PR head didn't single "
    "one out. Nothing was pushed."
)
#: How long one ``ls-remote`` probe may take (``fetch``'s own bound).
PROBE_TIMEOUT = git_acquisition_budget.NETWORK_HARD_TIMEOUT
#: Long enough for another worktree to finish the longest bounded push it can make
#: while holding the publication lock: ``git_ops.push`` retries once without its auth
#: override after a failure, each attempt bounded by the push timeout; plus buffer
#: for scheduling/cleanup.
PUBLISH_LOCK_ACQUIRE_TIMEOUT_S = publication_deadline.lock_wait(push_timeout.DEFAULT_PUSH_TIMEOUT)
PUBLISH_LOCK_RETRY_INTERVAL_S = 0.1
#: A scheme's own port: naming it explicitly is still the same destination.
_DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "git": 9418}


class PublishLockTimeout(TimeoutError):
    """The PR publication lock stayed held past the bounded acquisition budget."""


@dataclass(frozen=True)
class PushTarget:
    remote: str
    head_repo: str = ""
    head_identity: str = ""


class _RewriteOptions(TypedDict, total=False):
    allow_history_rewrite: bool
    force: bool


def _fork_remotes(repo: RepoConfig) -> list[str]:
    """Every fork remote this repo's config can publish through: the base
    ``pr.fork`` and each role override's (``create-pr`` publishes through the
    role-resolved one) that is *enabled* -- ``remote`` defaults to ``fork`` even
    when forking is off, and an unrelated local ``fork`` remote must not count --
    deduplicated in that order."""
    prcfg = getattr(repo, "pr", None)
    roles = sorted((getattr(prcfg, "roles", None) or {}).items())
    blocks = [getattr(prcfg, "fork", None)] + [getattr(o, "fork", None) for _r, o in roles]
    names = [getattr(b, "remote", "") or "" for b in blocks
             if b is not None and getattr(b, "enabled", False)]
    return [n for i, n in enumerate(names) if n and n != repo.remote and n not in names[:i]]


def _identity(url: str, cwd: str) -> str:
    """A remote URL's full destination: ``host[:port]/owner/name`` (scheme, user and
    a scheme's default port aside, so a repo's ssh and https forms agree), or a
    local repository's path."""
    u = url
    head, sep, rest = u.partition(":")
    if "://" in u:
        parts = urllib.parse.urlsplit(u)
        if parts.scheme == "file":
            try:
                port = parts.port
            except ValueError:
                return "invalid:" + u
            host = (parts.hostname or "").lower()
            if parts.netloc and host != "localhost":
                if parts.username or parts.password or port is not None or not host:
                    return "invalid:" + u
                path = os.path.normcase(os.path.abspath(urllib.parse.unquote(parts.path)))
                return f"file:{host}:{path}"
            return "path:" + os.path.normcase(os.path.abspath(urllib.parse.unquote(parts.path)))
        host, path = (parts.hostname or "").lower(), parts.path
        if parts.scheme.lower() in ("http", "git"):  # plaintext: never the same destination as a secure one
            host = f"{parts.scheme.lower()}://{host}"
        try:
            port = parts.port
        except ValueError:  # not a port: never the same destination as anything
            return "invalid:" + u
        if port is not None and port != _DEFAULT_PORTS.get(parts.scheme.split("+")[-1]):
            host = f"{host}:{port}"
    elif sep and len(head) > 1 and "/" not in head and "\\" not in head:  # [user@]host:path
        host, path = head.rpartition("@")[2].lower(), rest
    else:  # a local path (Windows drive letters included)
        return "path:" + os.path.normcase(os.path.abspath(os.path.join(cwd, u)))
    path = path.strip("/")
    return f"{host}/{path[:-4] if path.endswith('.git') else path}".lower()


def _remote_snapshot(
    remote: str, *, cwd: str,
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str], PushTarget]:
    """Read fresh fetch/push destinations and derive authority from those exact URLs."""
    fetch = git_ops.git("remote", "get-url", remote, cwd=cwd, check=False, isolated_repository=True)
    push = git_ops.git("remote", "get-url", "--push", "--all", remote, cwd=cwd,
                       check=False, isolated_repository=True)
    url = fetch.stdout.rstrip("\r\n") if fetch.returncode == 0 else ""
    slug = git_ops.slug_from_url(url) if url else None
    identity = _identity(url, cwd) if url else ""
    pushes = {_identity(u, cwd) for u in push.stdout.splitlines() if u.strip()}
    if not slug or push.returncode != 0 or pushes != {identity}:
        return fetch, push, PushTarget(remote)
    return fetch, push, PushTarget(remote, slug, identity)


def push_slug(remote: str, *, cwd: str) -> str | None:
    """The repo slug ``git push <remote>`` writes to, or None when it can't be read
    or any push URL names another destination than the fetch URL (a separate
    ``pushurl``, even one with the same ``owner/name`` on another host): a tip,
    lease or credential resolved from one must not guard a push to another."""
    return _remote_snapshot(remote, cwd=cwd)[2].head_repo or None


def push_identity(remote: str, *, cwd: str) -> str:
    """``host/owner/name`` of where ``git push <remote>`` writes (see :func:`push_slug`),
    or "" when it can't be read: the same ``owner/name`` on another host is another
    repository."""
    return _remote_snapshot(remote, cwd=cwd)[2].head_identity


def _transport_settings(remote: str, *, cwd: str) -> tuple[tuple[str, str], ...]:
    from .git_push_transport import REMOTE_TRANSPORT_SETTINGS

    prefix = f"remote.{remote}."
    pattern = "^" + re.escape(prefix) + "(" + "|".join(REMOTE_TRANSPORT_SETTINGS) + ")$"
    args = ("config", "--null", "--get-regexp", pattern)
    configured = git_ops.git(*args, cwd=cwd, check=False, isolated_repository=True)
    if configured.returncode == 1 and not configured.stdout and not configured.stderr:
        return ()
    if configured.returncode != 0:
        raise git_ops.GitError(["git", *args], configured.returncode, configured.stderr)
    if not configured.stdout.endswith("\0"):
        raise ValueError("Remote transport configuration is not NUL-terminated.")
    values: dict[str, list[str]] = {key: [] for key in REMOTE_TRANSPORT_SETTINGS}
    for item in configured.stdout.split("\0")[:-1]:
        name, _, value = item.partition("\n")
        if not name.startswith(prefix) or name[len(prefix):] not in values:
            raise ValueError("Remote transport configuration contains an unexpected key.")
        values[name[len(prefix):]].append(value)
    return tuple((key, value) for key in REMOTE_TRANSPORT_SETTINGS for value in values[key])


def _tip(remote: str, branch: str, worktree_path: str) -> str | None:
    """*branch*'s tip on *remote*: "" when it isn't there, ``None`` when the
    remote couldn't be read (or not within :data:`PROBE_TIMEOUT`). Probes the
    fully qualified ref and keeps only an exact match: ``ls-remote`` treats its
    pattern as a tail glob (``feature/x`` also matches ``archive/feature/x``)."""
    ref = f"refs/heads/{branch}"
    try:
        from .git_push_transport import captured_urls, observed_ref

        with git_acquisition_budget.acquisition_budget(time.monotonic() + PROBE_TIMEOUT):
            destinations = captured_urls(remote)
            if destinations:
                return observed_ref(remote, destinations, ref, worktree_path)
            out = git_ops.git(*git_ops._auth_config_args(remote, cwd=worktree_path),
                              "ls-remote", remote, ref, cwd=worktree_path,
                              check=False, timeout=PROBE_TIMEOUT,
                              soft_timeout=git_acquisition_budget.NETWORK_SOFT_TIMEOUT, kill_tree=True)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if out.returncode != 0:
        return None
    for line in out.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() == ref:
            return sha.strip()
    return ""


def _provider_head(
    repo: RepoConfig, pr: tracking.PRRecord, *, expected_ref: str = "", expected_identity: str = "",
) -> str:
    """The PR's actual head commit, from the provider; "" when it can't be read."""
    number, slug = getattr(pr, "number", None), getattr(pr, "repo", "") or ""
    if not number or "/" not in slug:
        return ""
    try:
        from . import providers
        from .providers.pr_source import same_repository

        prcfg = repo.pr
        provider_name = getattr(pr, "provider", "") or prcfg.provider
        provider = providers.get_provider(provider_name)
        result = provider.get_pull(slug, int(number),
                                   api_base=getattr(prcfg, "api_base", "") or "",
                                   token=providers.account_token_for_slug(slug, prcfg))
        if expected_ref and (
            result.state not in ("open", "active") or result.merged
            or result.number != int(number) or result.head_ref != expected_ref
            or result.base_ref != repo.default_branch
            or not same_repository(
                _identity(result.head_url, ""), expected_identity, provider_name,
            )
        ):
            return ""
        return result.head_sha.strip()
    except Exception:
        return ""


def _own_remote(repo: RepoConfig, worktree_path: str) -> PushTarget | None:
    """The repo's own remote as the push target, only while ``git push`` writes where
    it fetches from: the push's lease and credential come from the fetch URL, so a
    ``pushurl`` naming another destination is refused (``None``) like a fork's."""
    return PushTarget(repo.remote) if push_slug(repo.remote, cwd=worktree_path) else None


def push_target(repo: RepoConfig, pr: tracking.PRRecord, worktree_path: str) -> PushTarget | None:
    """The git remote holding *pr*'s head, to push its updates to, read under
    :func:`publish_lock`: the branch tips it compares and the identity it returns
    come from one snapshot, never across a fork setup that repoints the remote
    in between. ``None`` too when the lock can't be had."""
    try:
        with publish_lock(worktree_path, push_timeout_seconds=publication_deadline.configured(repo.pr)):
            return _select_push_target(repo, pr, worktree_path)
    except PublishLockTimeout:
        return None


def _select_push_target(repo: RepoConfig, pr: tracking.PRRecord, worktree_path: str) -> PushTarget | None:
    """The git remote holding *pr*'s head, to push its updates to.

    The remote ``create-pr`` recorded on the PR, when it isn't the repo's own
    (a fork-headed PR): that one, as long as it still exists in this checkout --
    a config edit or a removed remote never redirects the PR's updates to the
    repo's own remote. A record from before that was kept is resolved from the
    branch's presence: a configured fork remote (base or role override) holding
    it while the repo's own remote doesn't; on several of them -- including the
    state an earlier ``push-changes`` left by pushing a fork-headed PR's update
    to the repo's own remote -- the one whose tip is the PR's actual head, read
    from the provider. ``None`` when it can't be decided (the recorded remote
    is gone, a deciding remote or the provider couldn't be read, no tip
    matches, or the chosen remote's push URL names another repo than its fetch
    URL): guessing could keep pushing updates to a branch the PR never sees.
    """
    try:
        with git_acquisition_budget.acquisition_budget(time.monotonic() + PROBE_TIMEOUT):
            return _discover_push_target(repo, pr, worktree_path)
    except (TimeoutError, subprocess.TimeoutExpired):
        return None


def _discover_push_target(repo: RepoConfig, pr: tracking.PRRecord, worktree_path: str) -> PushTarget | None:
    """Resolve all candidate remotes within the selection's shared deadline."""
    recorded = (getattr(pr, "remote", "") or "").strip()
    if recorded:
        # The name alone isn't proof: fork setup repoints `fork` when the identity changes,
        # and a repoint to another host can keep the same owner/name.
        want = (getattr(pr, "head_repo", "") or "").lower()
        _, _, candidate = _remote_snapshot(recorded, cwd=worktree_path)
        got = candidate.head_repo.lower()
        want_identity = getattr(pr, "head_identity", "") or ""
        identity = candidate.head_identity
        if not got or (want and got != want) or (want_identity and identity != want_identity):
            return None
        return PushTarget(recorded, got, identity)
    branch = getattr(pr, "branch", "") or ""
    configured = _fork_remotes(repo)
    forks = [f for f in configured if git_ops.has_remote(f, cwd=worktree_path)]
    if not branch or not configured:
        return _own_remote(repo, worktree_path)
    if len(forks) < len(configured):
        # A configured fork remote is gone from this checkout (removed or renamed):
        # the PR's head may live there. A matching SHA on the repo's own remote
        # doesn't prove the head is there (a stray copy can hold the same commit),
        # so nothing is decided until the remote is back.
        return None
    tips = {f: _tip(f, branch, worktree_path) for f in forks}
    if None in tips.values():
        return None
    holding = [f for f, tip in tips.items() if tip]
    if not holding:
        return _own_remote(repo, worktree_path)
    tips[repo.remote] = _tip(repo.remote, branch, worktree_path)
    if tips[repo.remote] is None:
        return None
    found: str | None
    if not tips[repo.remote] and len(holding) == 1:
        found = holding[0]
    else:
        head = _provider_head(repo, pr)
        matches = [r for r in [*holding, repo.remote] if head and tips[r] == head]
        found = matches[0] if len(matches) == 1 else None
    # The tips (and the push's lease) were read from the fetch URL: the push must land there too.
    if not found:
        return None
    _, _, candidate = _remote_snapshot(found, cwd=worktree_path)
    slug = candidate.head_repo
    fork = found != repo.remote
    return PushTarget(found, slug if fork else "", candidate.head_identity if fork else "") if slug else None


def push_remote(repo: RepoConfig, pr: tracking.PRRecord, worktree_path: str) -> str | None:
    target = push_target(repo, pr, worktree_path)
    return target.remote if target else None


def head_branch_gone(repo: RepoConfig, pr: tracking.PRRecord, worktree_path: str) -> bool:
    """Whether *pr*'s head branch is confirmed absent from the remote holding it
    (a fork-headed PR's fork): the remote and the absence check are one snapshot
    under :func:`publish_lock`, since a fork setup repointing the remote between
    them would find the branch "absent" on another fork and retire a live PR.
    Unreadable or undecided is never "gone"."""
    try:
        with publish_lock(worktree_path, push_timeout_seconds=publication_deadline.configured(repo.pr)):
            target = _select_push_target(repo, pr, worktree_path)
            # The exact ref: `ls-remote <branch>` is a tail glob, so an unrelated
            # `archive/<branch>` would keep a deleted head looking present.
            return target is not None and _tip(target.remote, pr.branch, worktree_path) == ""
    except PublishLockTimeout:
        return False


def _pr_for(record: tracking.WorktreeRecord | None, branch: str) -> tracking.PRRecord | None:
    """The live tracked PR whose head is *branch*, if any."""
    return next((p for p in (record.prs if record is not None else [])
                 if p.branch == branch and not tracking._pr_is_terminal(p)), None)


#: Why a push is refused when the recorded fork remote was repointed after it was chosen.
REPOINTED = ("The remote holding this PR's head was repointed at another repository "
             "while the push was being prepared. Nothing was pushed; re-run to resolve it again.")


def _publish_lock_timeout_message(timeout: float) -> str:
    return (
        f"Timed out waiting {timeout:g}s for the PR publication lock; "
        "another worktree may still be updating the fork remote or pushing "
        "through it. Nothing was pushed."
    )


def _try_publish_lock(fh: BinaryIO) -> bool:
    fh.seek(0, os.SEEK_END)
    if fh.tell() == 0:
        fh.write(b"\0")
        fh.flush()
    fh.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            lock: Callable[[int, int, int], None] = getattr(msvcrt, "locking")
            lock(fh.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
        else:
            import fcntl

            flock: Callable[[int, int], None] = getattr(fcntl, "flock")
            flock(fh.fileno(), getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"))
        return True
    except OSError:
        return False


def _lock_publish_file(fh: BinaryIO, *, timeout: float = PUBLISH_LOCK_ACQUIRE_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if _try_publish_lock(fh):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PublishLockTimeout(_publish_lock_timeout_message(timeout))
        time.sleep(min(PUBLISH_LOCK_RETRY_INTERVAL_S, remaining))


def _unlock_publish_file(fh: BinaryIO) -> None:
    fh.seek(0)
    if os.name == "nt":
        import msvcrt

        unlock: Callable[[int, int, int], None] = getattr(msvcrt, "locking")
        unlock(fh.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
    else:
        import fcntl

        flock: Callable[[int, int], None] = getattr(fcntl, "flock")
        flock(fh.fileno(), getattr(fcntl, "LOCK_UN"))


#: The publication locks this thread holds: a nested acquisition (a decision made
#: under the lock that reads a push target, which takes it too) joins the outer one.
_held = threading.local()


@contextlib.contextmanager
def publish_lock(cwd: str, *, acquire_timeout: float | None = None,
                 push_timeout_seconds: float = push_timeout.DEFAULT_PUSH_TIMEOUT) -> Iterator[None]:
    """Serialize remote configuration and snapshot verification across worktrees.

    Push transport uses a captured URL outside this lock. Re-entrant within a
    thread; the file lives in the clone's shared git directory.
    """
    timeout = publication_deadline.validate(push_timeout_seconds)
    if acquire_timeout is None:
        acquire_timeout = (PUBLISH_LOCK_ACQUIRE_TIMEOUT_S if timeout == push_timeout.DEFAULT_PUSH_TIMEOUT
                           else publication_deadline.lock_wait(timeout))
    common_result = git_ops.git("rev-parse", "--git-common-dir", cwd=cwd,
                                check=False, isolated_repository=True)
    if common_result.returncode or not common_result.stdout.strip():
        raise PublishLockTimeout("Cannot resolve this repository's publication lock.")
    common = common_result.stdout.strip()
    path = Path(cwd, common) / "agent-worktrees-publish.lock"
    key = os.path.normcase(str(path.resolve()))
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    if key in held:
        yield
        return
    from . import git_acquisition_budget
    effective_timeout = git_acquisition_budget.remaining_timeout(acquire_timeout)
    with path.open("a+b") as fh:
        _lock_publish_file(
            fh,
            timeout=effective_timeout if effective_timeout is not None else acquire_timeout,
        )
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
            _unlock_publish_file(fh)


def metadata_lock(
    worktree_id: str, *, project: str | None = None, timeout: float | None = None,
) -> contextlib.AbstractContextManager[object]:
    """Serialize explicit publication and manual PR reassignment, not Picker stamps."""
    from . import config as cfg
    path = (cfg.tracking_dir(project) if project else cfg.tracking_dir()) / f"{worktree_id}.pr-authority.yaml"
    return tracking._RecordLock(
        path, timeout=PUBLISH_LOCK_ACQUIRE_TIMEOUT_S if timeout is None else timeout, require_sidecar=True,
    )


def record_rewrite_ownership(config: Config, record: tracking.WorktreeRecord, pr: tracking.PRRecord,
                             branch: str, head_sha: str, identity: str) -> str:
    """Stamp a successful create-pr publication through a fresh, generation-bound RMW."""
    from . import config as cfg, pr_publication_state
    if not identity:
        return "Publication had no attested destination; rewrite ownership was not recorded."
    path = cfg.tracking_dir(config.repo_name) / f"{record.worktree_id}.yaml"
    try:
        with metadata_lock(record.worktree_id, project=config.repo_name), tracking._RecordLock(path, require_sidecar=True):
            fresh = tracking.load_record(path)
            current = _publication_pr(fresh, pr)
            if (current is None or not pr_publication_state.matches(current, pr)
                    or current.branch != branch or current.head_sha != head_sha
                    or current.state not in ("open", "active")
                    or current.number != pr.number or current.repo.lower() != pr.repo.lower()
                    or current.provider != pr.provider):
                return "Tracked PR changed since publication; rewrite ownership was not recorded."
            owner = f"{record.worktree_id}:{branch}"
            if current.rewrite_owner != owner or current.rewrite_identity != identity:
                current.rewrite_owner = owner
                current.rewrite_identity = identity
                current.pr_revision += 1
                tracking.save_record(fresh)
            pr_publication_state.copy_pr(pr, current)
            return ""
    except (OSError, ValueError, TimeoutError) as exc:
        return f"Could not record rewrite ownership: {exc}"


def push_checked(record: tracking.WorktreeRecord | None, remote: str, refspec: str, *, cwd: str,
                 expected_head_repo: str = "", expected_head_identity: str = "",
                 force_with_lease: bool = False,
                 force_with_lease_expect: str | None = None,
                 force: bool = False,
                 timeout: float = push_timeout.DEFAULT_PUSH_TIMEOUT,
                 allow_history_rewrite: bool = False, repo: RepoConfig | None = None,
                 strict_lease: bool = False,
                 validate_source: Callable[[], None] | None = None) -> git_ops.PushResult:
    """Verify the destination under the short configuration lock, then push a
    pinned URL without holding the clone-wide lock through hooks/network I/O.
    When it goes to
    the PR's recorded fork, that remote must still name the fork's repo
    (``head_repo``) at push time -- another worktree's fork setup could have
    repointed it since it was chosen. Optional local source validation runs
    under that short lock and may acquire metadata after publication; it
    must not perform remote I/O or retain a lock through transport."""
    invalid_force = "Unleased force pushes require explicit rewrite authorization and are incompatible with leases."
    if force and (not allow_history_rewrite or strict_lease or force_with_lease
                  or force_with_lease_expect is not None):
        return git_ops.PushResult(ok=False, stderr=invalid_force)
    timeout = publication_deadline.validate(timeout)
    checked_policy = getattr(getattr(repo, "pr", None), "publication_checks", None)
    if checked_policy is not None:
        from . import pr_publication_checks
        source = refspec.partition(":")[0]
        publication = pr_publication_checks.enforce(cwd, repo, head=source)
        if not publication["ok"]:
            return git_ops.PushResult(ok=False, stderr=pr_publication_checks.failure_detail(publication))
        try:
            refspec = pr_publication_checks.pin_refspec(cwd, refspec, publication["head"])
        except pr_publication_checks.CheckError as exc:
            return git_ops.PushResult(ok=False, stderr=str(exc))
    pr = _pr_for(record, refspec.rpartition(":")[2].removeprefix("refs/heads/"))
    want = (expected_head_repo or getattr(pr, "head_repo", "") or "").lower()
    # The full host/owner/name, read when the target was chosen (or recorded at
    # publish): the same owner/name on another host is another repository. Every
    # fork push must know it -- a fresh or legacy target as much as a recorded one.
    want_identity = expected_head_identity or (
        getattr(pr, "head_identity", "") if remote == getattr(pr, "remote", "") else "")
    try:
        with publish_lock(cwd, push_timeout_seconds=timeout):
            got = identity = ""
            fetch, urls, candidate = _remote_snapshot(remote, cwd=cwd)
            if expected_head_repo or remote == getattr(pr, "remote", ""):
                got = candidate.head_repo.lower()
                identity = candidate.head_identity
                if not want or got != want or not want_identity or identity != want_identity:
                    return git_ops.PushResult(ok=False, stderr=REPOINTED)
            elif record is not None:
                got = candidate.head_repo.lower()
                identity = candidate.head_identity
            if pr is not None and pr.rewrite_identity and pr.rewrite_identity != identity:
                return git_ops.PushResult(ok=False, stderr=REPOINTED)
            rewrite_args: _RewriteOptions = {"allow_history_rewrite": True} if allow_history_rewrite else {}
            if allow_history_rewrite and force:
                rewrite_args["force"] = True
            # get-url expands insteadOf/pushInsteadOf before the snapshot leaves
            # the lock. A later remote-name repoint cannot redirect transport or auth.
            destination_rows = urls.stdout.splitlines() if urls.returncode == 0 else []
            if not destination_rows or any(not url.strip() for url in destination_rows):
                return git_ops.PushResult(ok=False, stderr=UNREADABLE_REMOTE)
            destinations = tuple(destination_rows)
            if len({_identity(url, cwd) for url in destinations}) != 1:
                return git_ops.PushResult(ok=False, stderr=UNREADABLE_REMOTE)
            fetch_url = fetch.stdout.rstrip("\r\n")
            if fetch.returncode or not fetch_url.strip():
                return git_ops.PushResult(ok=False, stderr=UNREADABLE_REMOTE)
            try:
                transport_settings = _transport_settings(remote, cwd=cwd)
            except git_ops.GitError as exc:
                return git_ops.PushResult(ok=False, stderr=exc.stderr)
            except ValueError as exc:
                return git_ops.PushResult(ok=False, stderr=str(exc))
            if validate_source is not None:
                validate_source()
        from .git_push_transport import pinned_destination
        with pinned_destination(remote, destinations, tuple(transport_settings), fetch_url=fetch_url):
            from . import pr_creation_state
            try:
                prepared = pr_creation_state.publication_source(
                    record, pr, remote, pr.branch if pr else "", cwd, getattr(repo, "pr", None),
                )
                prepared_pr = pr if prepared else None
                if prepared:
                    if prepared_pr is None:
                        raise ValueError("Prepared publication has no tracked PR.")
                    if identity != prepared_pr.creation["identity"] or git_ops.git(
                        "rev-parse", "--verify", f"{refspec.partition(':')[0]}^{{commit}}",
                        cwd=cwd, isolated_repository=True,
                    ).stdout.strip() != prepared_pr.creation["push_head"]:
                        raise ValueError("Prepared first-push destination or source changed before transport.")
                    strict_lease = True
                    destination = refspec.partition(":")[2] or f"refs/heads/{prepared_pr.branch}"
                    refspec = f"{prepared_pr.creation['push_head']}:{destination}"
            except ValueError as exc:
                return git_ops.PushResult(ok=False, stderr=str(exc))
            if force and strict_lease:
                return git_ops.PushResult(ok=False, stderr=invalid_force)
            result = git_ops.push(remote, refspec, cwd=cwd, force_with_lease=force_with_lease,
                                  force_with_lease_expect=force_with_lease_expect, timeout=timeout, **rewrite_args)
            if (
                not strict_lease and not result and force_with_lease_expect and "stale info" in result.stderr
            ):
                # A timed-out push may have succeeded without recording its head.
                # Normal fast-forward publication cannot overwrite a racing update.
                source, _, destination = refspec.partition(":")
                destination = destination or source
                tip = _tip(remote, destination.removeprefix("refs/heads/"), cwd)
                if tip and git_ops.is_commit_ancestor(tip, source, cwd=cwd):
                    result = git_ops.push(remote, refspec, cwd=cwd, timeout=timeout)
                elif tip and repo is not None and checked_policy is None:
                    from . import pr_rebase
                    recovery_result = pr_rebase.push(
                        record, repo, remote, refspec, force_with_lease_expect,
                        cwd=cwd, timeout=timeout, reconcile_head=tip,
                    )
                    if recovery_result:
                        result = recovery_result
                    else:
                        result.stdout += "\n" + recovery_result.stdout
                        result.stderr += "\n" + recovery_result.stderr
            if not strict_lease and repo is not None and checked_policy is None and force_with_lease_expect and result.stderr == (
                f"Refusing: {force_with_lease_expect} not an ancestor."
            ):
                from . import pr_rebase
                result = pr_rebase.push(
                    record, repo, remote, refspec, force_with_lease_expect, cwd=cwd, timeout=timeout,
                )
            if result:
                result.head_repo = got
                result.head_identity = identity
                if prepared_pr is not None:
                    result.published_head_sha = prepared_pr.creation["push_head"]
                elif checked_policy is not None:
                    result.published_head_sha = publication["head"]
            return result
    except PublishLockTimeout as exc:
        return git_ops.PushResult(ok=False, stderr=str(exc))


def update_remote(repo: RepoConfig, record: tracking.WorktreeRecord | None,
                  branch: str, worktree_path: str, default: str,
                  owner: str = "", head_repo: str = "",
                  head_identity: str = "") -> tuple[str | None, str, str, str]:
    """Where ``create-pr`` pushes *branch*, the fork owner for its ``<owner>:<branch>``
    PR head ("" for the repo's own remote), and that fork's ``head_repo`` and full
    ``host/owner/name`` identity ("" for the repo remote) -- the identity the push
    must find, read when the target was chosen, never re-read later: while a live tracked PR on it has been published,
    the remote holding its head (:func:`push_target`) -- today's role/fork config may
    name another remote, and pushing there would leave the PR on its old head;
    otherwise *default*, *owner*, *head_repo*, and *head_identity*, resolved from config.
    ``(None, "", "", "")`` when the PR's remote can't be told, or a fork can't be fetched."""
    pr = _pr_for(record, branch)
    if pr is None or not (pr.remote or pr.number or pr.head_sha):
        return default, owner, head_repo, head_identity
    target = push_target(repo, pr, worktree_path)
    if target is None:
        return None, "", "", ""
    where = target.remote
    if where == repo.remote:
        return where, "", "", ""
    try:  # create-pr fetched only the repo's own remote; the lease below compares against this one
        git_ops.fetch(where, cwd=worktree_path)
    except git_ops.GitError:
        return None, "", "", ""
    slug = target.head_repo
    # The PR head's owner recorded at publish (an explicit pr.fork.owner survives reruns
    # and later config changes); else the configured one; else the fork's own owner.
    return (where, getattr(pr, "head_owner", "") or owner or slug.partition("/")[0], slug,
            target.head_identity)


def record_remote(pr: tracking.PRRecord, remote: str, repo_remote: str, worktree_path: str) -> None:
    """Record on *pr* the remote its head was published to and, for a fork, that fork's
    ``owner/name``, which :func:`push_remote` checks the remote still points at."""
    fork = remote != repo_remote
    pr.remote = remote if fork else ""
    if fork:
        _, _, target = _remote_snapshot(remote, cwd=worktree_path)
        pr.head_repo, pr.head_identity = target.head_repo, target.head_identity
    else:
        pr.head_repo = pr.head_identity = ""


def record_remote_identity(pr: tracking.PRRecord, remote: str, repo_remote: str, head_repo: str = "",
                           head_identity: str = "", head_owner: str = "") -> None:
    fork = remote != repo_remote
    pr.remote = remote if fork else ""
    pr.head_repo = head_repo if fork else ""
    pr.head_identity = head_identity if fork else ""
    pr.head_owner = (head_owner or pr.head_owner) if fork else ""


def push_history_message(pushed: git_ops.PushResult, feature: str, source: str) -> str:
    if getattr(pushed, "rebase_base_sha", ""):
        return f"Published a verified source-owned PR rebase on '{feature}' from '{source}'."
    return (
        f"Preserved the published PR tip on '{feature}' and pushed "
        f"incremental updates from '{source}'."
    )


def _advance_published_snapshot(pr: tracking.PRRecord, head_sha: str, *, cwd: str) -> None:
    """Advance only an idle snapshot contained in the previous published head."""
    if not pr.branch or not pr.head_sha or not Path(cwd).is_dir():
        return
    ref = f"refs/heads/{pr.branch}"
    result = git_ops.git(
        "for-each-ref", "--format=%(refname)%09%(objectname)%09%(worktreepath)%09%(symref)",
        ref, cwd=cwd, check=False, isolated_repository=True,
    )
    if result.returncode:
        return
    rows = [line.split("\t") for line in result.stdout.splitlines()]
    row = next((fields for fields in rows if len(fields) == 4 and fields[0] == ref), None)
    if row is None or row[1] == head_sha:
        return
    previous = row[1]
    if row[2] or row[3] or not git_ops.is_commit_ancestor(previous, pr.head_sha, cwd=cwd):
        output.warn(f"Local PR ref '{ref}' was retained; it is checked out or has unpublished history.")
        return
    directory = git_ops.git(
        "rev-parse", "--path-format=absolute", "--git-common-dir",
        cwd=cwd, check=False, isolated_repository=True,
    )
    if directory.returncode:
        return
    # Native receive checks linked-worktree occupancy as well as the exact lease.
    # This local bookkeeping must not run a second set of publication hooks.
    receiver = shlex.join((
        "git", "-c", "receive.denyCurrentBranch=refuse", "-c", f"core.hooksPath={os.devnull}", "receive-pack",
    ))
    updated = git_ops.git(
        "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
        "send-pack", "--no-signed", f"--receive-pack={receiver}", f"--force-with-lease={ref}:{previous}",
        "--", directory.stdout.strip(), f"{head_sha}:{ref}",
        cwd=cwd, check=False, isolated_repository=True,
    )
    if updated.returncode:
        output.warn(f"Local PR ref '{ref}' update was not confirmed; inspect it before cleanup.")


def _persist_head(
    config: Config, record: tracking.WorktreeRecord, pushed_pr: tracking.PRRecord | None, head_sha: str,
    *, remote: str = "", head_repo: str = "", head_identity: str = "", rebase_base_sha: str = "",
) -> None:
    """Persist an established publication without provider-side effects."""
    if pushed_pr is not None:
        expected = replace(pushed_pr)
        if rebase_base_sha:
            pushed_pr.base_sha = rebase_base_sha
        if pushed_pr.base_sha:
            from .pr_ops import _patch_id
            pushed_pr.patch_id = _patch_id(pushed_pr.base_sha, head_sha, cwd=record.worktree_path)
        pushed_pr.head_sha = head_sha
        pushed_pr.head_observed_at = ""
        pushed_pr.head_observed_api_base = ""
        if pushed_pr.state in ("", "creating"):
            pushed_pr.state = "open"
        if remote and remote != config.default_repo.remote:
            record_remote_identity(pushed_pr, remote, config.default_repo.remote, head_repo, head_identity)
    if pushed_pr is not None:
        persist_publication(config, record, pushed_pr, expected=expected)


def record_reconciled_head(
    config: Config, record: tracking.WorktreeRecord, pr: tracking.PRRecord, head_sha: str,
    *, rebase_base_sha: str = "",
) -> None:
    """Settle a proven existing publication, never push or refresh PR metadata."""
    _persist_head(config, record, pr, head_sha, rebase_base_sha=rebase_base_sha)


def record_pushed_head(
    config: Config, record: tracking.WorktreeRecord, worktree_id: str,
    pushed_pr: tracking.PRRecord | None, head_sha: str,
    *, remote: str = "", head_repo: str = "", head_identity: str = "", rebase_base_sha: str = "",
) -> None:
    """Record a successful push, then refresh provider observation and attribution."""
    _persist_head(
        config, record, pushed_pr, head_sha, remote=remote,
        head_repo=head_repo, head_identity=head_identity, rebase_base_sha=rebase_base_sha,
    )
    from . import pr_publication_labels
    labels = pr_publication_labels.refresh(config, record, pushed_pr)
    if labels and not labels["ok"]:
        output.warn(f"PR head was pushed; publication labels need repair: {labels['error']}")
    from . import pr_ops

    observation_error = pr_ops.refresh_head_observation(config, record, pushed_pr, head_sha)
    if observation_error:
        output.warn(
            "PR head was pushed, but authoritative provider observation "
            f"failed: {observation_error}"
        )
    attribution_error = pr_ops.refresh_source_attribution(
        worktree_id, config, record, pushed_pr, head_sha,
    )
    if attribution_error:
        output.warn(
            f"PR head was pushed, but source attribution publication "
            f"failed: {attribution_error}"
        )


def persist_publication(config: Config, record: tracking.WorktreeRecord, pr: tracking.PRRecord,
                        *, expected: tracking.PRRecord | None = None) -> None:
    """Persist a successful push's lease through a fresh, revision-checked RMW."""
    from . import config as cfg, pr_publication_state

    path = cfg.tracking_dir(config.repo_name) / f"{record.worktree_id}.yaml"
    fields = ("state", "base_sha", "head_sha", "patch_id", "remote", "head_repo",
              "head_identity", "head_owner", "head_observed_at", "head_observed_api_base", "provider", "opened_at")
    with metadata_lock(record.worktree_id, project=config.repo_name), tracking._RecordLock(path, require_sidecar=True):
        fresh = tracking.load_record(path)
        current = _publication_pr(fresh, pr)
        if (current is None or tracking._pr_is_terminal(current)
                or (not pr_publication_state.matches(current, expected) if expected is not None
                    else current.pr_revision != pr.pr_revision)
                or (current.branch, current.repo, current.number) != (pr.branch, pr.repo, pr.number)
                or (current.provider != pr.provider and not (
                    not current.provider and pr.provider == config.default_repo.pr.provider
                    and expected is not None and not expected.provider
                ))):
            raise ValueError("PR head was pushed, but tracking authority changed; inspect and reconcile its lease.")
        previous = replace(current)
        if any(getattr(current, field) != getattr(pr, field) for field in fields):
            for field in fields:
                setattr(current, field, getattr(pr, field))
            current.pr_revision += 1
            tracking.save_record(fresh)
        pr_publication_state.copy_pr(pr, current)
        _advance_published_snapshot(previous, pr.head_sha, cwd=record.worktree_path)


def _publication_pr(record: tracking.WorktreeRecord, pr: tracking.PRRecord) -> tracking.PRRecord | None:
    matches = [p for p in record.prs if tracking._pr_identity_match(p, pr)]
    return matches[0] if len(matches) == 1 else None


def prepare_existing_publication(
    record: tracking.WorktreeRecord | None, existing: tracking.PRRecord | None,
    branch: str, prcfg: PRConfig, attribution: SourceAttribution | None,
    *, remote: str = "", cwd: str = "",
) -> tracking.PRRecord | None:
    """Persist a fresh association before a legacy feature-branch push starts."""
    if record is None or existing is not None:
        return existing
    from . import pr_publication_state
    target = tracking.PRRecord(
        branch=branch, provider=prcfg.provider, repo=record.repo or "",
        state="creating", opened_at=pr_publication_state.monotonic_opened_at(record),
    )
    previous = next((p for p in reversed(record.prs)
                     if p.branch == branch and tracking._pr_is_terminal(p) and p.head_sha), None)
    if previous is not None:
        identity = previous.rewrite_identity or previous.head_identity
        if not identity or identity != push_identity(remote, cwd=cwd):
            raise ValueError("Prior terminal PR destination is not attested here; reconcile before reusing its branch.")
        target.head_sha, target.base_sha, target.patch_id = previous.head_sha, previous.base_sha, previous.patch_id
        target.remote, target.head_repo, target.head_identity = previous.remote, previous.head_repo, previous.head_identity
        target.head_owner = previous.head_owner
    tracking.stamp_frozen_attribution(
        target, attribution=prcfg.source_attribution if attribution is None else attribution,
        explicit=attribution is not None or prcfg.source_attribution_configured,
    )
    record.prs.append(target)
    tracking.save_record(record)
    return target
