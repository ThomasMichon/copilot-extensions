"""Never-wedge obligation-reclaim resolvers (resource-obligation-settlement Ph4).

The **gone** / **safe** verdicts the reclaim sweep injects into
:func:`tracking.sweep_abandoned_obligations`, extracted here so the manual
``agent-worktrees claims sweep`` verb **and** finalize's obligation gate (a
self-heal, dotfiles#1161) share **one** conservative implementation instead of
duplicating it across a module boundary (``finalize`` cannot import
``__main__``).

Everything is **same-machine only** and **conservative** -- every unknown is
spare, and the sweep only ever flips an ``active`` claim to ``abandoned`` on a
*definitive* gone-AND-safe verdict (:func:`obligations.should_abandon`). A
cross-machine child is deferred to the lease mirror (``None``). No verdict is
ever fabricated; nothing with real work is abandoned on a guess.

(Distinct from :mod:`agent_worktrees.reclaim`, which reaps stray *session
processes* -- this module reclaims *ledger obligations*.)
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from agent_procutil import no_window_flags

from . import claimant as _claimant
from . import config as cfg
from . import git_ops, legacy_wsl_record_locality, obligations, tracking, tracking_claims

log = logging.getLogger(__name__)

#: Resource kinds whose obligation disposition is mirrored onto a **cross-machine
#: lease** (the lease's diagnostic ``context`` under ``obligations.CONTEXT_KEY``),
#: rather than provable from a local worktree record. The sweep reads that
#: mirror generically -- it never learns any single resource plugin's internals,
#: only the shared obligation vocabulary + the lease store. agent-codespaces
#: populates it for ``codespace`` (at clean disconnect -> ``at-rest``, at release
#: -> ``released``); ``container`` is reserved for agent-containers. ``task``
#: (ThomasMichon/copilot-extensions#2584) is populated by
#: ``agent_dispatch.hibernation_claims`` via :mod:`task_claim_registry`'s 4-tier
#: origin chain rather than :mod:`lease_config`'s stricter bound-knowledge-repo-
#: only policy -- see :func:`lease_disposition_of`.
_LEASEABLE_KINDS: frozenset[str] = frozenset({"codespace", "container", "task"})

#: Kinds within :data:`_LEASEABLE_KINDS` that resolve their lease origin through
#: :mod:`task_claim_registry`'s 4-tier chain instead of the default
#: :func:`lease_config.load_lease_settings` (bound-knowledge-repo-only).
_EXTERNALLY_DISCOVERABLE_KINDS: frozenset[str] = frozenset({"task"})

#: A full GitHub PR URL, e.g. ``https://github.com/owner/repo/pull/123``.
_GH_PR_URL = re.compile(
    r"^https?://github\.com/([^/]+/[^/]+)/pull/(\d+)/?$", re.IGNORECASE)
#: The repo-qualified GitHub shorthand ``owner/repo#123`` (GitHub-only; ADO refs
#: are full URLs and never match this).
_GH_PR_SHORT = re.compile(r"^([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#(\d+)$")

#: A classic ADO PR URL on the ``<org>.visualstudio.com`` host, e.g.
#: ``https://my-org.visualstudio.com/Example-Web/_git/example-web/pullrequest/2285417``
#: (group 1 = ``<org>.visualstudio.com`` host, group 2 = PR id).
_ADO_PR_VSTS = re.compile(
    r"^https?://([A-Za-z0-9._-]+\.visualstudio\.com)/.+/pullrequest/(\d+)/?$",
    re.IGNORECASE)
#: The modern ADO PR URL on ``dev.azure.com/<org>``, e.g.
#: ``https://dev.azure.com/my-org/Example-Web/_git/example-web/pullrequest/2285417``
#: (group 1 = ``<org>`` slug, group 2 = PR id).
_ADO_PR_DEVAZURE = re.compile(
    r"^https?://dev\.azure\.com/([A-Za-z0-9._-]+)/.+/pullrequest/(\d+)/?$",
    re.IGNORECASE)


def load_claim_child_record(
    ref: str, config: cfg.Config,
) -> tuple[tracking.WorktreeRecord | None, bool]:
    """Load the tracking record for a worktree-claim's child ref (same-machine).

    Returns ``(record_or_None, judgeable)``. ``judgeable`` is False for a
    cross-machine child (this machine cannot see it -- the sweep must defer to
    the lease mirror). A same-machine child that has no local record yields
    ``(None, True)`` -- judgeable, and gone.
    """
    parsed = tracking_claims.parse_claim_ref(ref)
    if parsed is None:
        return (None, False)
    if parsed.machine and parsed.machine != config.machine:
        legacy_path = legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(parsed, config)
        if legacy_path is None:
            return (None, False)  # cross-machine -> not judgeable here
        path = legacy_path
    elif parsed.machine and parsed.project:
        path = (cfg.project_dir(parsed.project) / "worktrees"
                / f"{parsed.worktree_id}.yaml")
    else:  # bare/same-repo ref
        path = cfg.tracking_dir() / f"{parsed.worktree_id}.yaml"
    if not path.exists():
        return (None, True)
    try:
        return (tracking.load_record(path), True)
    except Exception:
        return (None, False)


def repo_for_project(
    project: str | None, config: cfg.Config,
) -> cfg.RepoConfig | None:
    """Resolve the :class:`RepoConfig` for a claim child's project (same-machine).

    Returns the repo from ``config.repos`` when the project is known there, or
    the active ``default_repo`` for a bare/same-project ref; ``None`` when the
    child's repo cannot be resolved from the current context (so the caller
    spares rather than guesses). Fully best-effort.
    """
    try:
        repos = getattr(config, "repos", None) or {}
        if project and project in repos:
            repo: cfg.RepoConfig = repos[project]
            return repo
        if not project or project == getattr(config, "repo_name", None):
            return config.default_repo
    except Exception:
        return None
    return None


def child_branch_merged(
    child: tracking.WorktreeRecord, ref: str, config: cfg.Config,
) -> bool | None:
    """Prove a gone, non-terminal child's work is SAFE via a branch-merged check.

    The crashed-holder case (dotfiles#1161): a child whose record is present but
    whose dir was removed while its status is still ``active``/``pushed`` -- its
    ``finalize`` never ran, so the ``finalized``-status shortcut in the sweep
    can't clear it, and it wedges the owner's ``block``-mode finalize forever.
    Prove it safe **only** when its feature branch's content already landed on
    its project upstream (a crash *after* the work merged), reusing finalize's
    squash-aware :func:`finalize._is_content_on_upstream`.

    Returns ``True`` on a positive merge proof, else ``None`` (spare -- never
    ``False``: a non-merged, branch-gone, or unresolvable child is left for a
    human, never abandoned on a guess). Same-machine + resolvable-repo only, and
    checked against the LOCAL ``origin/<default>`` (no fetch), so a stale anchor
    spares rather than misjudges.
    """
    parsed = tracking_claims.parse_claim_ref(ref)
    if parsed is None:
        return None
    repo = repo_for_project(parsed.project, config)
    if repo is None:
        return None
    branch = None
    pr = getattr(child, "pr", None)
    if pr is not None and getattr(pr, "branch", None):
        branch = pr.branch
    if not branch:
        branch = f"worktree/{child.worktree_id}"
    upstream = f"{repo.remote}/{repo.default_branch}"
    try:
        verify = git_ops.git(
            "rev-parse", "--verify", "--quiet", branch,
            cwd=repo.anchor, check=False,
        )
        if verify.returncode != 0:
            return None  # branch ref gone -> can't prove -> spare
        from . import finalize as _finalize
        # Resolved through finalize (not finalize_ref) so its seam stays patchable.
        if _finalize._is_content_on_upstream(  # type: ignore[attr-defined]
            branch, upstream, cwd=repo.anchor,
        ):
            return True
    except Exception:
        return None
    return None


def gone_of(ref: str) -> bool | None:
    """Is the claim's holder **provably gone** on this machine? (tri-state).

    Reuses the same-machine claimant-liveness resolver: record absent / terminal
    status / worktree dir removed -> gone (``True``); still present -> ``False``;
    cross-machine or unresolvable -> ``None`` (spare).
    """
    alive = _claimant.local_claimant_alive(ref)
    return None if alive is None else (not alive)


def safe_of(claim: tracking_claims.ResourceClaim, config: cfg.Config) -> bool | None:
    """Is the claim's resource **provably safe**? (tri-state, conservative).

    Only a ``worktree`` child is provable within agent-worktrees. A ``finalized``
    child is safe (its finalize verified content upstream); an ``orphaned`` child
    (push failed) is unsafe; a gone, non-terminal child is proven safe only when
    its branch content already landed upstream (:func:`child_branch_merged`).
    Everything else is ``None`` (spare).
    """
    if claim.kind != "worktree":
        return None
    child, judgeable = load_claim_child_record(claim.ref, config)
    if not judgeable or child is None:
        return None
    from . import checkout_hydration_catalog

    if checkout_hydration_catalog.is_dehydrated(child):
        return None  # a dehydrated child is held, not settled
    if child.status == "finalized":
        return True
    if child.status == "orphaned":
        return False
    return child_branch_merged(child, claim.ref, config)


def lease_disposition_of(
    kind: str, ref: str, config: cfg.Config,
) -> obligations.Disposition | None:
    """Best-effort read of a leaseable resource's **mirrored disposition**.

    A leaseable resource (a CodeSpace, a container) carries its obligation
    disposition on its **cross-machine lease** -- the lease record's diagnostic
    ``context`` under :data:`obligations.CONTEXT_KEY`, populated by the owning
    plugin when it settles/releases (agent-codespaces at clean disconnect ->
    ``at-rest``, at release -> ``released``). The sweep reads it generically
    (``obligations.from_context``) so it can reclaim a stale obligation whose
    resource is provably settled -- both the **missed-settle** case (the local
    ledger never got flipped) and the **cross-machine** case (the box was
    settled from another machine; this machine's stale local claim reads the
    shared lease as the source of truth).

    Fully **degrade-safe**: an unconfigured store, an absent lease, a network
    failure, or any error -> ``None`` (spare; the sweep never abandons on an
    unreadable mirror). A present lease with no/``active`` disposition normalizes
    to ``active`` -> also spare.

    ``kind`` in :data:`_EXTERNALLY_DISCOVERABLE_KINDS` (``task``) resolves its
    lease origin through :mod:`task_claim_registry`'s 4-tier chain instead of
    the default bound-knowledge-repo-only :func:`lease_config.load_lease_settings`
    -- see that module's docstring (ThomasMichon/copilot-extensions#2584).
    """
    try:
        from . import lease_store
        if kind in _EXTERNALLY_DISCOVERABLE_KINDS:
            from . import task_claim_registry
            settings = task_claim_registry.load_task_claim_settings()
        else:
            from . import lease_config
            settings = lease_config.load_lease_settings()
        snapshot = lease_store.GitLeaseStore(settings).inspect(kind, ref)
    except Exception as exc:  # unconfigured / network / protocol -> spare
        log.debug("lease disposition read for %s/%s degraded: %s", kind, ref, exc)
        return None
    if snapshot is None:
        return None  # absent lease -> unproven (spare); release tombstones it
    return obligations.from_context(snapshot.record.context)


def leaseable_settled(
    claim: tracking_claims.ResourceClaim, config: cfg.Config,
) -> bool | None:
    """Is a leaseable claim's resource **provably settled** via its lease mirror?

    Returns ``True`` only when the mirrored disposition is a settled value
    (``at-rest`` / ``released`` / ``abandoned`` -- the work is off-box-safe and
    the obligation's liability is discharged); otherwise ``None`` (spare -- an
    ``active``, absent, or unreadable mirror is never reclaimed on a guess). This
    single settled/unsettled verdict drives **both** the gone and safe tri-states
    for a leaseable kind: a settled lease means the resource is safe AND the
    obligation is no longer a live liability.
    """
    disposition = lease_disposition_of(claim.kind, claim.ref, config)
    if disposition in (obligations.AT_REST, obligations.RELEASED,
                       obligations.ABANDONED):
        return True
    return None


def _github_pr_view_args(ref: str) -> list[str] | None:
    """Map a **GitHub** PR ref to ``gh pr view`` args, or ``None`` if not GitHub.

    Accepts a full URL (``https://github.com/owner/repo/pull/N`` -> ``[url]``,
    which ``gh`` resolves directly) or the repo-qualified shorthand
    ``owner/repo#N`` (-> ``[N, --repo, owner/repo]``). An **ADO** URL
    (``*.visualstudio.com`` / ``dev.azure.com``), a bare number, or any other
    shape yields ``None`` -- the sweep spares it (ADO is Phase 2; a bare number is
    ambiguous without a repo).
    """
    ref = (ref or "").strip()
    # Reached only via pr_merged/claim_gone/claim_safe's dispatch, keyed
    # exclusively on kind="pr" -- restrict to that exact kind, not the
    # broader PR_LIKE_KINDS, so a mismatched bug/issue-kind canonical ref
    # can never be silently accepted/queried as a PR target here.
    ref = tracking_claims.decanonicalize_ref(
        ref, expected_kinds=frozenset({"pr"}),
    )
    m = _GH_PR_URL.match(ref)
    if m:
        return [ref]
    m = _GH_PR_SHORT.match(ref)
    if m:
        return [m.group(2), "--repo", m.group(1)]
    return None


def _github_pr_merged(ref: str) -> bool | None:
    """Is a **GitHub** PR claim's PR provably **MERGED**? (tri-state).

    Shells ``gh pr view <ref> --json state`` and returns ``True`` only on a
    definitive ``MERGED`` state; an ``OPEN`` PR (still owed), a ``CLOSED`` but
    unmerged PR (abandoned work -- never silently reclaimed), a non-GitHub ref, a
    missing ``gh``, an auth/visibility failure (e.g. the ambient account can't
    see the repo), or any error -> ``None`` (spare). Never raises.
    """
    args = _github_pr_view_args(ref)
    if args is None:
        return None
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        proc = subprocess.run(
            [gh, "pr", "view", *args, "--json", "state"],
            capture_output=True, text=True, timeout=30,
            creationflags=no_window_flags(),
        )
    except Exception as exc:
        log.debug("gh pr view for %s degraded: %s", ref, exc)
        return None
    if proc.returncode != 0:
        return None
    try:
        state = json.loads(proc.stdout).get("state")
    except (ValueError, TypeError):
        return None
    return True if state == "MERGED" else None


def _ado_pr_view_args(ref: str) -> list[str] | None:
    """Map an **ADO** PR ref to ``az repos pr show`` args, or ``None`` if not ADO.

    Recognizes the classic ``https://<org>.visualstudio.com/.../pullrequest/N``
    and modern ``https://dev.azure.com/<org>/.../pullrequest/N`` URL shapes (the
    example-web case). Returns ``["--id", N, "--org", <org-url>]`` -- the org URL
    ``az`` needs to resolve the org-wide-unique PR id (the repo/project in the
    URL is not required by ``az repos pr show``). A GitHub ref, a bare number, or
    any other shape yields ``None`` (spare).
    """
    ref = (ref or "").strip()
    # Reached only via pr_merged/claim_gone/claim_safe's dispatch, keyed
    # exclusively on kind="pr" -- restrict to that exact kind, not the
    # broader PR_LIKE_KINDS, so a mismatched bug/issue-kind canonical ref
    # can never be silently accepted/queried as a PR target here.
    ref = tracking_claims.decanonicalize_ref(
        ref, expected_kinds=frozenset({"pr"}),
    )
    m = _ADO_PR_VSTS.match(ref)
    if m:
        return ["--id", m.group(2), "--org", f"https://{m.group(1)}/"]
    m = _ADO_PR_DEVAZURE.match(ref)
    if m:
        return ["--id", m.group(2), "--org",
                f"https://dev.azure.com/{m.group(1)}/"]
    return None


def _ado_pr_merged(ref: str) -> bool | None:
    """Is an **ADO** PR claim's PR provably **completed** (merged)? (tri-state).

    Shells ``az repos pr show --id N --org <org> --query status -o tsv`` (the
    azure-devops extension) and returns ``True`` only on a definitive
    ``completed`` status; an ``active`` PR (still owed), an ``abandoned`` PR
    (closed unmerged -- never silently reclaimed), a non-ADO ref, a missing
    ``az`` / azure-devops extension, an auth/visibility failure, or any error ->
    ``None`` (spare). Never raises. The ADO analog of :func:`_github_pr_merged`
    -- ``az`` reaches ADO under the operator's ambient ``az login`` (best-effort;
    unauthenticated -> nonzero exit -> spare), keeping the sweep dependency-free
    beyond the CLI the harness already uses for ADO. We project to just the
    ``status`` field (not the full ``-o json`` payload) so a PR title/description
    carrying non-UTF-8 (cp1252) bytes can't crash decoding into a false spare;
    ``errors="replace"`` hardens it further.
    """
    args = _ado_pr_view_args(ref)
    if args is None:
        return None
    az = shutil.which("az")
    if not az:
        return None
    try:
        proc = subprocess.run(
            [az, "repos", "pr", "show", *args, "--query", "status", "-o", "tsv"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=45,
            creationflags=no_window_flags(),
        )
    except Exception as exc:
        log.debug("az repos pr show for %s degraded: %s", ref, exc)
        return None
    if proc.returncode != 0:
        return None
    return True if (proc.stdout or "").strip() == "completed" else None


def _gitea_pr_url_parts(
    ref: str,
) -> tuple[str, str, int | None, str, str, int] | None:
    """Parse a candidate Gitea PR URL into ``(scheme, host, port, prefix, repo, number)``.

    Matches ``https?://<host>[:<port>][/<prefix>]/<owner>/<repo>/pulls/<number>[/]``
    (rejecting userinfo, queries, fragments, dot-segments, and non-positive PR
    numbers). Host authorization is checked separately against configured Gitea
    PR bindings by :func:`_gitea_pr_target` so no hostname is ever hardcoded.
    """
    ref = (ref or "").strip()
    ref = tracking_claims.decanonicalize_ref(
        ref, expected_kinds=frozenset({"pr"}),
    )
    if not ref or "://" not in ref:
        return None
    try:
        parsed = urlsplit(ref)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        scheme not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    raw_path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    if not raw_path.startswith("/"):
        return None
    segments = raw_path[1:].split("/")
    if len(segments) < 4 or any(seg in ("", ".", "..") for seg in segments):
        return None
    if segments[-2].lower() != "pulls":
        return None
    num_text = segments[-1]
    if not (num_text.isascii() and num_text.isdigit()):
        return None
    try:
        number = int(num_text)
    except ValueError:
        return None
    if number <= 0:
        return None
    owner_seg, repo_seg = segments[-4], segments[-3]
    repo_slug = f"{owner_seg}/{repo_seg}"
    prefix_path = "/" + "/".join(segments[:-4]) if len(segments) > 4 else ""
    return (scheme, host, port, prefix_path, repo_slug, number)


def _url_authority_matches(
    parsed_scheme: str,
    parsed_host: str,
    parsed_port: int | None,
    prefix_path: str,
    *,
    target_scheme: str,
    target_host: str,
    target_port: int | None,
    target_prefix: str,
) -> bool:
    """Compare scheme, lowercased host, normalized effective port, and exact prefix."""
    if parsed_scheme != target_scheme or parsed_host != target_host:
        return False
    default_port = 443 if parsed_scheme == "https" else 80
    return (
        (parsed_port or default_port) == (target_port or default_port)
        and prefix_path == target_prefix
    )


def _gitea_binding_matches_url(
    binding: object,
    parsed_scheme: str,
    parsed_host: str,
    parsed_port: int | None,
    prefix_path: str,
) -> bool:
    """True when ``binding`` is a configured Gitea PRConfig for the URL's host/prefix."""
    if (getattr(binding, "provider", "") or "").strip().lower() != "gitea":
        return False
    api_base = (getattr(binding, "api_base", "") or "").strip().rstrip("/")
    if not api_base:
        return False
    try:
        base = urlsplit(api_base)
        base_port = base.port
    except ValueError:
        return False
    base_scheme = base.scheme.lower()
    base_host = (base.hostname or "").lower()
    if (
        base_scheme not in ("http", "https")
        or not base_host
        or base.username is not None
        or base.password is not None
        or base.query
        or base.fragment
    ):
        return False
    return _url_authority_matches(
        parsed_scheme, parsed_host, parsed_port, prefix_path,
        target_scheme=base_scheme,
        target_host=base_host,
        target_port=base_port,
        target_prefix=base.path.rstrip("/"),
    )


def _remote_matches_gitea_authority(
    remote: str,
    parsed_scheme: str,
    parsed_host: str,
    parsed_port: int | None,
    prefix_path: str,
    repo_slug: str,
) -> bool:
    """True when an HTTP(S) git remote names ``repo_slug`` at the exact same authority."""
    if not remote or "://" not in remote:
        return False
    try:
        parsed = urlsplit(remote.strip())
        remote_port = parsed.port
    except ValueError:
        return False
    remote_scheme = parsed.scheme.lower()
    remote_host = (parsed.hostname or "").lower()
    if (
        remote_scheme not in ("http", "https")
        or not remote_host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    raw_path = parsed.path.rstrip("/")
    if raw_path.endswith(".git"):
        raw_path = raw_path[:-4]
    if not raw_path.startswith("/"):
        return False
    segments = raw_path[1:].split("/")
    if len(segments) < 2 or any(seg in ("", ".", "..") for seg in segments):
        return False
    remote_slug = f"{segments[-2]}/{segments[-1]}"
    if remote_slug.lower() != repo_slug.lower():
        return False
    remote_prefix = "/" + "/".join(segments[:-2]) if len(segments) > 2 else ""
    return _url_authority_matches(
        parsed_scheme, parsed_host, parsed_port, prefix_path,
        target_scheme=remote_scheme,
        target_host=remote_host,
        target_port=remote_port,
        target_prefix=remote_prefix,
    )


def _is_http_remote(remote: str) -> bool:
    stripped = (remote or "").strip().lower()
    return stripped.startswith(("http://", "https://"))


def _ssh_remote_host(remote: str) -> str | None:
    """Extract the lowercased hostname from an SSH remote (`ssh://...` or `user@host:path`)."""
    text = (remote or "").strip()
    if not text or _is_http_remote(text):
        return None
    if "://" in text:
        try:
            parsed = urlsplit(text)
        except ValueError:
            return None
        if parsed.scheme.lower() not in ("ssh", "git+ssh"):
            return None
        return (parsed.hostname or "").lower() or None
    if ":" not in text:
        return None
    host_part = text.split(":", 1)[0].rsplit("@", 1)[-1].strip()
    if not host_part or "/" in host_part:
        return None
    return host_part.lower()


def _resolve_authority_related_gitea_binding(
    active_cfg: cfg.Config,
    repo_slug: str,
    scheme: str,
    host: str,
    port: int | None,
    prefix_path: str,
) -> tuple[cfg.PRConfig | None, bool]:
    """Find a checkout-free / related Gitea binding matching ``(repo_slug, authority)``.

    Returns ``(binding_or_None, fatal_error)``; refuses multiple definitions at
    the same authority while ignoring unrelated-host bindings sharing a slug.
    """
    from . import pr_related_binding

    try:
        entries = pr_related_binding.control_plane_pr_map()  # type: ignore[no-untyped-call]
    except Exception:
        return (None, True)
    targets: dict[str, object] = dict(getattr(active_cfg, "repos", None) or {})
    for name, pr in (getattr(active_cfg, "checkout_free_pr", None) or {}).items():
        targets[name] = cfg.RepoConfig(anchor="", worktree_root="", default_branch="", pr=pr)

    matches: list[cfg.PRConfig] = []
    for _name, value in targets.items():
        pr_obj = getattr(value, "pr", None)
        if pr_obj is None:
            continue
        if (getattr(pr_obj, "repository", "") or "").lower() != repo_slug.lower():
            continue
        if _gitea_binding_matches_url(pr_obj, scheme, host, port, prefix_path):
            matches.append(pr_obj)
    for name, raw in entries.items():
        if name in targets or not isinstance(raw, dict):
            continue
        try:
            raw_slug = pr_related_binding.parse_repository(raw.get("repository", ""))
        except ValueError:
            return (None, True)
        if raw_slug.lower() != repo_slug.lower():
            continue
        try:
            pr_obj = cfg._parse_pr(raw)
        except Exception:
            return (None, True)
        if _gitea_binding_matches_url(pr_obj, scheme, host, port, prefix_path):
            matches.append(pr_obj)
    if len(matches) > 1:
        return (None, True)
    return (matches[0] if matches else None, False)


def _load_registered_entry_repo(
    entry_name: str, active_cfg: cfg.Config | None,
) -> tuple[cfg.RepoConfig | None, bool]:
    """Load one registered entry's :class:`RepoConfig`.

    Returns ``(repo_config_or_None, fatal_error)``:
    - ``(repo_cfg, False)`` on clean load;
    - ``(None, False)`` on ``ProjectNotRegisteredError`` (checkout-free entry);
    - ``(None, True)`` on unreadable/malformed configuration (caller must fail closed).
    """
    if active_cfg is not None and entry_name == getattr(active_cfg, "repo_name", None):
        try:
            return (active_cfg.default_repo, False)
        except Exception:
            return (None, True)
    try:
        foreign = cfg.load_project_config(entry_name)
    except cfg.ProjectNotRegisteredError:
        return (None, False)
    except Exception:
        return (None, True)
    resolved = foreign.repos.get(entry_name)
    if resolved is None:
        return (None, False)
    return (resolved, False)


def _gitea_pr_target(
    ref: str, config: cfg.Config | None = None,
) -> tuple[str, int, cfg.PRConfig] | None:
    """Resolve a configured Gitea ``(repo_slug, number, pr_config)`` for ``ref``.

    Disambiguates registered repositories (both HTTP(S) and SSH remotes) by
    exact URL authority (scheme, host, effective port, and case-sensitive
    deployment prefix) before falling back to checkout-free/active-config
    bindings. Fails closed (``None``) on ambiguous matches at the same
    authority, on unreadable/malformed owning repository configuration, or on
    any unconfigured host / non-Gitea binding.
    """
    parts = _gitea_pr_url_parts(ref)
    if parts is None:
        return None
    scheme, host, port, prefix_path, repo_slug, number = parts

    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None

    try:
        from . import repos as repos_mod
        entries = repos_mod.list_repos()
    except Exception:
        entries = []

    slug_entries = [
        entry for entry in entries
        if (remote := (getattr(entry, "remote", "") or "").strip())
        and (slug := git_ops.slug_from_url(remote))
        and slug.lower() == repo_slug.lower()
    ]
    http_authority_matches = [
        entry for entry in slug_entries
        if _is_http_remote(getattr(entry, "remote", "") or "")
        and _remote_matches_gitea_authority(
            getattr(entry, "remote", "") or "",
            scheme, host, port, prefix_path, repo_slug,
        )
    ]
    if len(http_authority_matches) > 1:
        return None  # ambiguous HTTP(S) registrations at the same authority

    matched_bindings: list[cfg.PRConfig] = []
    owned_by_registered = False
    for entry in http_authority_matches:
        repo_cfg, fatal = _load_registered_entry_repo(entry.name, active_cfg)
        if fatal:
            return None  # unreadable owning config -> fail closed
        if repo_cfg is not None:
            owned_by_registered = True
            if _gitea_binding_matches_url(
                repo_cfg.pr, scheme, host, port, prefix_path,
            ):
                matched_bindings.append(repo_cfg.pr)

    for entry in slug_entries:
        remote = (getattr(entry, "remote", "") or "").strip()
        if _is_http_remote(remote):
            continue  # HTTP(S) entries already filtered by exact authority above
        ssh_host = _ssh_remote_host(remote)
        if ssh_host is not None and ssh_host != host:
            continue  # SSH registration belongs to a different host
        repo_cfg, fatal = _load_registered_entry_repo(entry.name, active_cfg)
        if fatal:
            return None  # unreadable owning config on matching host -> fail closed
        if repo_cfg is not None and _gitea_binding_matches_url(
            repo_cfg.pr, scheme, host, port, prefix_path,
        ):
            matched_bindings.append(repo_cfg.pr)

    if len(matched_bindings) > 1:
        return None  # ambiguous registered repositories at the same authority
    if len(matched_bindings) == 1:
        return (repo_slug, number, matched_bindings[0])
    if owned_by_registered:
        return None  # exact-authority registered owner is not a matching Gitea binding

    if active_cfg is not None:
        if not slug_entries:
            try:
                from . import pr_config
                resolution = pr_config.resolve_repo_config_for_slug(
                    active_cfg, repo_slug, allow_git=False,
                )
            except Exception:
                return None
            if resolution.error:
                return None
            if (
                resolution.resolved
                and resolution.repo_config is not None
                and _gitea_binding_matches_url(
                    resolution.repo_config.pr, scheme, host, port, prefix_path,
                )
            ):
                return (repo_slug, number, resolution.repo_config.pr)
        else:
            related_binding, related_fatal = _resolve_authority_related_gitea_binding(
                active_cfg, repo_slug, scheme, host, port, prefix_path,
            )
            if related_fatal:
                return None
            if related_binding is not None:
                return (repo_slug, number, related_binding)

        explicit = getattr(active_cfg, "explicit_pr_target", None)
        if explicit is not None and _gitea_binding_matches_url(
            getattr(explicit, "pr", None), scheme, host, port, prefix_path,
        ):
            return (repo_slug, number, explicit.pr)
        repos_map = getattr(active_cfg, "repos", None) or {}
        if isinstance(repos_map, dict):
            for repo_cfg in repos_map.values():
                binding = getattr(repo_cfg, "pr", None)
                if binding is not None and _gitea_binding_matches_url(
                    binding, scheme, host, port, prefix_path,
                ):
                    return (repo_slug, number, binding)
    return None


def _gitea_pr_merged(ref: str, config: cfg.Config | None = None) -> bool | None:
    """Is a configured **Gitea** PR claim's PR provably **merged**? (tri-state).

    Matches only PR URLs whose host and base path match a configured Gitea
    provider binding, then queries live PR state via :class:`GiteaProvider`.
    Returns ``True`` only when definitively merged; open PRs, closed-unmerged
    PRs, unconfigured hosts, missing tokens, or API/network errors -> ``None``
    (spare). Never raises.
    """
    target = _gitea_pr_target(ref, config)
    if target is None:
        return None
    repo_slug, number, binding = target
    try:
        from . import providers
        token = providers.resolve_token(binding)
        if not token:
            return None
        provider = providers.get_provider("gitea")
        pull = provider.get_pull(
            repo_slug, number, api_base=binding.api_base, token=token,
        )
    except Exception as exc:
        log.debug("gitea get_pull for %s degraded: %s", ref, exc)
        return None
    return True if pull.merged is True else None


def pr_merged(ref: str, config: cfg.Config | None = None) -> bool | None:
    """Is a PR claim's PR provably **merged**? (tri-state) -- GitHub, ADO, or Gitea.

    Dispatches by ref shape: a GitHub ref (full ``github.com`` URL or the
    ``owner/repo#N`` shorthand) -> :func:`_github_pr_merged` (``gh pr view``); an
    ADO PR URL (``*.visualstudio.com`` / ``dev.azure.com``) ->
    :func:`_ado_pr_merged` (``az repos pr show``); a configured Gitea PR URL
    (``https?://<configured-host>/<owner>/<repo>/pulls/<number>``) ->
    :func:`_gitea_pr_merged` (:class:`GiteaProvider`). An unrecognized ref, an
    unconfigured host, a missing tool/token, an auth/visibility failure, or any
    error -> ``None`` (spare). Never raises.
    """
    if _github_pr_view_args(ref) is not None:
        return _github_pr_merged(ref)
    if _ado_pr_view_args(ref) is not None:
        return _ado_pr_merged(ref)
    if _gitea_pr_url_parts(ref) is not None:
        return _gitea_pr_merged(ref, config)
    return None


_DEFAULT_PR_MERGED = pr_merged


def _invoke_pr_merged(ref: str, config: cfg.Config | None) -> bool | None:
    """Pass ``config`` to the default :func:`pr_merged` while preserving 1-arg test mocks."""
    if pr_merged is _DEFAULT_PR_MERGED:
        return pr_merged(ref, config)
    return pr_merged(ref)


def session_claim_gone(claim: tracking_claims.ResourceClaim, config: cfg.Config) -> bool | None:
    """Is a ``kind="session"`` claim's own Copilot session **provably gone**?

    A session claim's ref is self-referential (``format_claim_ref(machine,
    project, worktree_id, session=session_id)`` names the SAME worktree that
    holds the claim, not a child) so :func:`load_claim_child_record` resolves
    it correctly with no special-casing. Corroborated against a real PID
    check for that SPECIFIC session id (:func:`sessions.session_id_is_live`,
    factored out of ``worktree_session_lock_state``'s "any session" check),
    so a crashed/killed session cannot wedge finalize forever, matching the
    invariant every other claim kind already gets from this sweep. A live
    process whose activity lease expired (:mod:`session_lease`) is also gone:
    the claim is a lease, so an idle pane cannot pin it. Cross-machine (or otherwise
    unresolvable) is ``None`` (spare); the record itself being gone entirely
    is a stronger, positive "gone" signal than any per-session PID check.
    """
    parsed = tracking_claims.parse_claim_ref(claim.ref)
    if parsed is None or not parsed.session:
        return None
    record, judgeable = load_claim_child_record(claim.ref, config)
    if not judgeable:
        return None
    if record is None:
        return True
    from . import session_lease, sessions
    from .push_timeout import ObservationUnavailable

    try:
        if not sessions.session_id_is_live(record, parsed.session):
            return True
    except ObservationUnavailable:
        return None
    # A live but idle session holds only a lease; expiry releases it without
    # sessionEnd. Missing activity evidence stays live (False), never gone.
    return session_lease.lease_expired(record, claim) is True


def claim_gone(claim: tracking_claims.ResourceClaim, config: cfg.Config) -> bool | None:
    """Tri-state **gone** verdict, dispatched by claim kind.

    A ``worktree`` claim reuses the same-machine claimant-liveness resolver
    (:func:`gone_of`). A leaseable kind (codespace/container) is *gone* when its
    lease mirror shows the obligation settled (:func:`leaseable_settled`). A
    ``pr`` claim is *gone* when its PR (GitHub **or** ADO) is provably merged
    (:func:`pr_merged`). A ``session`` claim is *gone* when its own Copilot
    process is confirmed dead (:func:`session_claim_gone`). Every other kind
    is ``None`` (spare).
    """
    if claim.kind == "worktree":
        return gone_of(claim.ref)
    if claim.kind in _LEASEABLE_KINDS:
        return leaseable_settled(claim, config)
    if claim.kind == "pr":
        return _invoke_pr_merged(claim.ref, config)
    if claim.kind == "session":
        return session_claim_gone(claim, config)
    return None


def claim_safe(claim: tracking_claims.ResourceClaim, config: cfg.Config) -> bool | None:
    """Tri-state **safe** verdict, dispatched by claim kind.

    A ``worktree`` claim proves safety from the child's record/branch
    (:func:`safe_of`). A leaseable kind proves it from the lease's settled
    disposition mirror (:func:`leaseable_settled`). A ``pr`` claim proves it from
    a provably-merged PR (:func:`pr_merged`). A ``session`` claim carries no
    separate at-risk payload of its own -- any uncommitted work the session
    left behind is exactly what the descriptor's own dirtiness/open-claims
    facts already surface independently -- so its ``safe`` verdict mirrors
    :func:`session_claim_gone`'s own verdict (gone implies safe) rather than
    running a second, separate probe. Every other kind is ``None``.
    """
    if claim.kind == "worktree":
        return safe_of(claim, config)
    if claim.kind in _LEASEABLE_KINDS:
        return leaseable_settled(claim, config)
    if claim.kind == "pr":
        return _invoke_pr_merged(claim.ref, config)
    if claim.kind == "session":
        return session_claim_gone(claim, config)
    return None


def make_resolvers(config: cfg.Config) -> tuple[
    Callable[[tracking_claims.ResourceClaim], bool | None],
    Callable[[tracking_claims.ResourceClaim], bool | None],
]:
    """Return the ``(gone_of, safe_of)`` pair for :func:`tracking.sweep_abandoned_obligations`.

    Both resolvers now take the **claim** (not just its ref) and are bound to
    ``config`` -- the gone verdict needs the claim's *kind* to route a leaseable
    resource to its lease disposition mirror rather than the worktree-liveness
    resolver. PR merge verdicts are memoized per sweep invocation so checking
    both gone and safe for the same PR ref issues at most one provider query.
    """
    pr_cache: dict[str, bool | None] = {}

    def _pr_verdict(ref: str) -> bool | None:
        if ref not in pr_cache:
            pr_cache[ref] = _invoke_pr_merged(ref, config)
        return pr_cache[ref]

    def _gone(claim: tracking_claims.ResourceClaim) -> bool | None:
        if claim.kind == "pr":
            return _pr_verdict(claim.ref)
        return claim_gone(claim, config)

    def _safe(claim: tracking_claims.ResourceClaim) -> bool | None:
        if claim.kind == "pr":
            return _pr_verdict(claim.ref)
        return claim_safe(claim, config)

    return (_gone, _safe)


def self_heal(
    record: tracking.WorktreeRecord,
    config: cfg.Config,
    *,
    path: Path | None = None,
    save: bool = True,
) -> list[tracking_claims.ResourceClaim]:
    """Reclaim ``record``'s **own** blocking claims that are provably gone+safe.

    The never-wedge sweep applied to a single owner -- used by finalize's
    obligation gate to self-heal against a crashed/missed settlement before it
    would block. Returns the claims it flipped to ``abandoned`` (or, for a
    ``pr``-kind claim whose PR is provably merged, ``released`` -- a clean
    completion, not a reclaim; see `tracking_claims.sweep_abandoned_obligations`).
    Empty on a no-op. Conservative: only definitive gone-AND-safe claims flip;
    unknown is spare.
    """
    g, s = make_resolvers(config)
    return tracking_claims.sweep_abandoned_obligations(
        record, gone_of=g, safe_of=s, save=save, path=path,
    )
