"""Read-only resolver for per-repo PR protocol and perspective from agent-worktrees config.

Reads canonical ``agent-worktrees`` configuration files directly so
``agent-pull-requests`` always knows a repository's protocol (``github``,
``gitea``, ``azure-devops``), endpoint, credential binding, and default
perspective (``author`` or ``reviewer``) without shelling out to deprecated
``agent-worktrees pr-*`` commands.

Precedence mirrors ``agent-worktrees`` (highest wins):
1. Machine-local project override: ``~/.{project}/config.yaml``
2. Repository committed config (first present):
   ``<root>/.copilot-extensions/agent-worktrees/config.yaml``,
   ``<root>/.agent-worktrees/config.yaml``,
   ``<root>/.agent-worktrees.yaml``
3. Machine-wide defaults: ``~/.agent-worktrees/config.yaml``

Never executes credential commands, mutates files, or caches secret values.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

import yaml
from agent_procutil import no_window_kwargs

from .repo_config_matching import (
    api_bases_match as _api_bases_match,
    layer_pr_sections as _layer_pr_sections,
    load_control_plane_related_pr as _load_control_plane_related_pr,
    match_registered_repo as _match_registered_repo,
    merge_pr_section as _merge_pr_section_impl,
    merge_project_config_layer as _merge_project_config_layer_impl,
    normalize_ado_three_part_repo as _normalize_ado_three_part_repo_impl,
    resolve_project_binding as _resolve_project_binding,
)
from .shadow_only import parse_shadow_only_flag

Protocol = Literal["github", "gitea", "azure-devops"]
Perspective = Literal["author", "reviewer"]

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REVIEW_VERBS = frozenset({
    "review", "threads", "resolve-thread", "reopen-thread", "workspace",
})
_AUTHOR_VERBS = frozenset({
    "create", "push", "update", "merge", "ready", "nudge", "complete", "abandon",
})
_INREPO_CANDIDATES = (
    Path(".copilot-extensions") / "agent-worktrees" / "config.yaml",
    Path(".agent-worktrees") / "config.yaml",
    Path(".agent-worktrees.yaml"),
)


@dataclass(frozen=True)
class ResolvedRepoConfig:
    """Resolved protocol, perspective, and policy for one repository."""

    repo: str
    protocol: Protocol
    perspective: Perspective
    api_base: str = ""
    token_command: str = ""
    token_env: str = ""
    default_branch: str = "main"
    reviewer: str = ""
    review_blocking: bool = False
    approval_required: bool = True
    automerge_label: str = ""
    hold_labels: tuple[str, ...] = ()
    wip_title_prefixes: tuple[str, ...] = ()
    merge_actor: str = ""
    self_approve: bool = False
    pr_enabled: bool | None = None
    has_roles: bool = False
    protected_branches: tuple[str, ...] = ()
    strategy: str = ""
    fork_enabled: bool = False
    role_fork_enabled: bool = False
    required_body_sections: tuple[str, ...] = ()
    publication_checks: tuple[str, ...] = ()
    source_attribution: bool | str = "codename"
    auto_open: bool = False
    shadow_only: bool = False
    project: str = ""
    anchor: Path | None = None
    source: str = "inferred"
    binding_concrete: bool = False
    policy_config: Any = None

    def __post_init__(self) -> None:
        if type(self.shadow_only) is not bool:
            raise ValueError("pr.shadow_only must be a boolean")

    def subscription_descriptor(self) -> dict[str, Any]:
        """Secret-free descriptor persisted alongside dynamic subscriptions."""
        return {
            "repo": self.repo,
            "protocol": self.protocol,
            "perspective": self.perspective,
            "api_base": _validate_api_base(self.api_base),
            "project": self.project,
            "default_branch": self.default_branch,
            "reviewer": self.reviewer,
            "source": self.source,
        }


def _validate_api_base(raw: str) -> str:
    """Reject credential-bearing URLs and normalize scheme/host while preserving path case."""
    stripped = raw.strip().rstrip("/")
    if not stripped:
        return ""
    if "://" not in stripped:
        if "@" in stripped:
            raise ValueError("api_base must not contain embedded credentials")
        return stripped
    parsed = urlsplit(stripped)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("api_base must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("api_base must not contain query or fragment")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def normalize_protocol(raw: object) -> Protocol | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower().replace("_", "-")
    if value == "github":
        return "github"
    if value == "gitea":
        return "gitea"
    if value in {"azure-devops", "ado", "azure"}:
        return "azure-devops"
    return None


def normalize_perspective(raw: object) -> Perspective | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if value == "author":
        return "author"
    if value == "reviewer":
        return "reviewer"
    return None


def _home_dir(home: Path | None = None) -> Path:
    if home is not None:
        return home
    override = os.environ.get("AGENT_HOME", "").strip()
    if override:
        return Path(os.path.abspath(override))
    return Path.home()


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def parse_remote_slug_and_protocol(
    remote_url: str, *, gitea_hosts: frozenset[str] = frozenset(),
) -> tuple[str | None, Protocol | None, str]:
    """Parse ``(repo_slug, protocol, api_base)`` from a Git remote URL."""
    raw = remote_url.strip()
    if not raw:
        return None, None, ""
    host = ""
    path_part = ""
    scheme = "https"
    parsed_port: int | None = None
    if "://" in raw:
        parsed = urlsplit(raw)
        scheme = (parsed.scheme or "https").lower()
        host = (parsed.hostname or "").lower()
        try:
            parsed_port = parsed.port
        except ValueError:
            return None, None, ""
        port = f":{parsed_port}" if parsed_port else ""
        host_with_port = f"{host}{port}"
        path_part = parsed.path.lstrip("/")
    elif ":" in raw and "@" in raw.split(":", 1)[0]:
        _, rest = raw.split("@", 1)
        host, path_part = rest.split(":", 1)
        host = host.lower()
        host_with_port = host
        path_part = path_part.lstrip("/")
    else:
        return None, None, ""

    if path_part.endswith(".git"):
        path_part = path_part[:-4]
    segments = [part for part in path_part.split("/") if part]

    # Azure DevOps: https://dev.azure.com/{org}/{project}/_git/{repo}
    # or https://{org}.visualstudio.com/{project}/_git/{repo}
    # or git@ssh.dev.azure.com:v3/{org}/{project}/{repo}
    from .repository_contract import canonical_ado_org, validate_repo_slug

    if host == "dev.azure.com" and "_git" in segments:
        if scheme != "https" or parsed_port not in (None, 443):
            return None, None, ""
        git_idx = segments.index("_git")
        if git_idx >= 2 and git_idx + 1 < len(segments):
            org = segments[0]
            if canonical_ado_org(f"https://dev.azure.com/{org}") is not None:
                project = unquote(segments[git_idx - 1])
                repo_name = unquote(segments[git_idx + 1])
                slug = f"{project}/{repo_name}"
                if validate_repo_slug(slug, provider="azure-devops"):
                    return slug, "azure-devops", f"https://dev.azure.com/{org}"
        return None, None, ""
    if host == "ssh.dev.azure.com" and len(segments) >= 4 and segments[0] == "v3":
        org = segments[1]
        project = unquote(segments[2])
        repo_name = unquote(segments[3])
        slug = f"{project}/{repo_name}"
        if (
            canonical_ado_org(f"https://dev.azure.com/{org}") is not None
            and validate_repo_slug(slug, provider="azure-devops")
        ):
            return slug, "azure-devops", f"https://dev.azure.com/{org}"
        return None, None, ""
    if host.endswith(".visualstudio.com") and "_git" in segments:
        if scheme != "https" or parsed_port not in (None, 443):
            return None, None, ""
        ado_org = canonical_ado_org(f"https://{host}")
        git_idx = segments.index("_git")
        if ado_org is not None and git_idx + 1 < len(segments):
            raw_proj = segments[git_idx - 1] if git_idx >= 1 else segments[git_idx + 1]
            project = unquote(raw_proj)
            repo_name = unquote(segments[git_idx + 1])
            slug = f"{project}/{repo_name}"
            if validate_repo_slug(slug, provider="azure-devops"):
                return slug, "azure-devops", f"https://dev.azure.com/{ado_org}"
        return None, None, ""

    if len(segments) >= 2:
        slug = f"{segments[-2]}/{segments[-1]}"
        prefix_path = "/" + "/".join(segments[:-2]) if len(segments) > 2 else ""
        if host == "github.com":
            return slug, "github", ""
        if host in gitea_hosts or "gitea" in host:
            base_origin = f"{scheme}://{host_with_port}" if scheme in {"http", "https"} else f"https://{host}"
            return slug, "gitea", f"{base_origin}{prefix_path}"
        if host.endswith(".github.com"):
            return slug, "github", f"https://{host_with_port}{prefix_path}/api/v3"
        return slug, None, f"https://{host_with_port}{prefix_path}"
    return None, None, ""


def _read_git_origin_url(checkout: Path) -> str:
    """Read ``remote.origin.url`` from ``.git/config`` (supporting linked worktrees)."""
    dot_git = checkout / ".git"
    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""
        if text.startswith("gitdir:"):
            raw_dir = Path(text.split(":", 1)[1].strip())
            resolved = raw_dir if raw_dir.is_absolute() else (checkout / raw_dir).resolve()
            commondir_file = resolved / "commondir"
            if commondir_file.is_file():
                try:
                    common = Path(commondir_file.read_text(encoding="utf-8").strip())
                    git_dir = common if common.is_absolute() else (resolved / common).resolve()
                except (OSError, UnicodeError):
                    git_dir = resolved
            else:
                git_dir = resolved
    if git_dir is None:
        return ""
    config_file = git_dir / "config"
    if not config_file.is_file():
        return ""
    try:
        lines = config_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    in_origin = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_origin = stripped.lower() == '[remote "origin"]'
            continue
        if in_origin and stripped.lower().startswith("url"):
            _, sep, value = stripped.partition("=")
            if sep:
                return value.strip()
    return ""


def _find_git_root(start: Path) -> Path | None:
    current = start.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _current_platform() -> str:
    if os.name == "nt":
        return "windows"
    if os.environ.get("WSL_DISTRO_NAME"):
        return "wsl"
    try:
        if "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower():
            return "wsl"
    except OSError:
        pass
    return "linux"


def _platform_anchor_from_meta(meta: dict[str, Any], *, platform: str) -> Path | None:
    """Resolve canonical nested ``paths.<platform>``, then top-level platform/legacy keys."""
    paths_map = meta.get("paths")
    if isinstance(paths_map, dict):
        nested = paths_map.get(platform)
        if isinstance(nested, str) and nested.strip():
            return Path(nested.strip()).expanduser()
    for key in (platform, "anchor", "path", "local_path"):
        raw = meta.get(key)
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip()).expanduser()
    return None


_GIT_ISOLATION_DROP = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
})


def _git_output(root: Path, *args: str) -> str | None:
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_ISOLATION_DROP}
    from .scoped_config_git import config_git
    try:
        proc = subprocess.run(
            [config_git(root, clean_env), "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env,
            check=False,
            timeout=5.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return str(proc.stdout)


def _read_committed_config_from_ref(root: Path, ref: str) -> dict[str, Any]:
    for rel in _INREPO_CANDIDATES:
        text = _git_output(root, "show", f"{ref}:{rel.as_posix()}")
        if text is None or not text.strip():
            continue
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        if isinstance(loaded, dict) and loaded:
            return loaded
    return {}


def _load_committed_inrepo_config(
    root: Path, *, default_branch: str = "", remote: str = "origin",
) -> tuple[dict[str, Any], str]:
    """Two-hop offline committed-ref resolution mirroring ``inrepo_config_source.py``.

    1. Start from ``<remote>/HEAD``'s branch (or ``<remote>/<default_branch>`` when
       ``<remote>/HEAD`` is absent).
    2. If that branch's committed config declares a different ``default_branch``
       that exists at ``<remote>/<declared>``, follow that hop once more.
    """
    initial_ref = ""
    sym = _git_output(root, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD")
    if sym and sym.strip():
        initial_ref = sym.strip()
    elif default_branch.strip():
        candidate_ref = f"{remote}/{default_branch.strip()}"
        if _git_output(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{candidate_ref}"):
            initial_ref = candidate_ref

    if not initial_ref:
        return {}, ""

    data = _read_committed_config_from_ref(root, initial_ref)
    if data:
        declared = data.get("default_branch")
        if isinstance(declared, str) and declared.strip():
            target_ref = f"{remote}/{declared.strip()}"
            if target_ref != initial_ref and _git_output(
                root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{target_ref}",
            ):
                hopped = _read_committed_config_from_ref(root, target_ref)
                if hopped:
                    return hopped, "inrepo-committed"
        return data, "inrepo-committed"
    return {}, ""


def _load_inrepo_config(root: Path, *, default_branch: str = "") -> tuple[dict[str, Any], str]:
    committed, committed_src = _load_committed_inrepo_config(root, default_branch=default_branch)
    if committed:
        return committed, committed_src
    for rel in _INREPO_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            data = _load_yaml(candidate)
            if data:
                return data, "inrepo"
    return {}, ""


def _load_project_config(project_dir: Path, *, default_remote: str = "") -> dict[str, Any]:
    """Load machine-project layers: sorted ``config.d/*.yaml`` beneath ``config.yaml``."""
    merged: dict[str, Any] = {}
    dropin_dir = project_dir / "config.d"
    if dropin_dir.is_dir():
        try:
            dropins = sorted(
                path for path in dropin_dir.iterdir()
                if path.is_file() and path.suffix.lower() in {".yaml", ".yml"}
            )
        except OSError:
            dropins = []
        for path in dropins:
            data = _load_yaml(path)
            if data:
                merged = _merge_project_config_layer_impl(
                    merged,
                    data,
                    normalize_protocol=normalize_protocol,
                    validate_api_base=_validate_api_base,
                    parse_remote=parse_remote_slug_and_protocol,
                    default_remote=default_remote,
                )
    top = _load_yaml(project_dir / "config.yaml")
    if top:
        merged = _merge_project_config_layer_impl(
            merged,
            top,
            normalize_protocol=normalize_protocol,
            validate_api_base=_validate_api_base,
            parse_remote=parse_remote_slug_and_protocol,
            default_remote=default_remote,
        )
    return merged


def _resolve_worktrees_root(home: Path, worktrees_home: Path | None) -> tuple[Path, str]:
    """Resolve ``(registry_root, mode)`` for cell, app-footprint, or legacy execution.

    - Managed cell (``COPILOT_EXTENSIONS_CONTEXT``): sibling ``<cell>/plugins/agent-worktrees``
      (matching ``registry_paths.registry_root()``), mode ``"cell"``.
    - App footprint (``<suite>/apps/agent-worktrees``): mode ``"app"``.
    - Legacy: ``~/.agent-worktrees`` (or explicit ``worktrees_home`` / ``AGENT_WORKTREES_HOME``).
    """
    if worktrees_home is not None:
        if worktrees_home.name == "agent-worktrees" and worktrees_home.parent.name == "plugins":
            return worktrees_home, "cell"
        if worktrees_home.name == "agent-worktrees" and worktrees_home.parent.name == "apps":
            return worktrees_home, "app"
        return worktrees_home, "legacy"
    env_wt = os.environ.get("AGENT_WORKTREES_HOME", "").strip()
    if env_wt:
        resolved = Path(os.path.abspath(env_wt))
        if resolved.name == "agent-worktrees" and resolved.parent.name == "plugins":
            return resolved, "cell"
        if resolved.name == "agent-worktrees" and resolved.parent.name == "apps":
            return resolved, "app"
        return resolved, "legacy"
    context_raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if context_raw:
        ctx_path = Path(context_raw)
        # Managed cell layout: <cell>/plugins/<plugin>/install.json -> <cell>/plugins/agent-worktrees
        if ctx_path.is_absolute() and ctx_path.parent.parent.name == "plugins":
            sibling_root = ctx_path.parent.parent / "agent-worktrees"
            if sibling_root.is_dir():
                return sibling_root, "cell"
    return home / ".agent-worktrees", "legacy"


def _project_config_dir(
    name: str, *, home: Path, worktrees_home: Path, mode: str,
) -> Path | None:
    """Resolve canonical project override directory for cell, app-footprint, or legacy mode.

    In managed cell or app-footprint mode, never falls back to stale legacy ``~/.<name>``.
    """
    if mode == "cell":
        cell_root = worktrees_home.parent.parent
        repos_root = cell_root / "repos"
        if not repos_root.is_dir():
            return None
        try:
            candidates = sorted(p for p in repos_root.iterdir() if p.is_dir())
        except OSError:
            return None
        for repo_dir in candidates:
            state_dir = repo_dir / "agent-worktrees"
            if not state_dir.is_dir():
                continue
            receipt_file = repo_dir / "repository.json"
            if receipt_file.is_file():
                try:
                    import json

                    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, ValueError):
                    receipt = None
                if isinstance(receipt, dict) and str(receipt.get("project") or "").casefold() == name.casefold():
                    return state_dir
            if repo_dir.name.casefold() == name.casefold():
                return state_dir
        return None
    if mode == "app":
        suite_root = worktrees_home.parent.parent
        return suite_root / "repos" / name
    return home / f".{name}"


def _merge_pr_section(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    base_default_proto: str | None = None,
    base_default_api: str = "",
    overlay_default_proto: str | None = None,
    overlay_default_api: str | None = None,
) -> dict[str, Any]:
    return _merge_pr_section_impl(
        base,
        overlay,
        normalize_protocol=normalize_protocol,
        validate_api_base=_validate_api_base,
        base_default_proto=base_default_proto,
        base_default_api=base_default_api,
        overlay_default_proto=overlay_default_proto,
        overlay_default_api=overlay_default_api,
    )


def _normalize_ado_three_part_repo(
    raw_repo: str, explicit_proto: Protocol | None, explicit_api: str,
) -> tuple[str, str]:
    return _normalize_ado_three_part_repo_impl(
        raw_repo, explicit_proto, explicit_api, validate_api_base=_validate_api_base,
    )


def _as_str_tuple(raw: object) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw if isinstance(item, str) and item)
    return ()


def _iter_registered_repos(worktrees_home: Path) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for filename, root_key in (("repos.yaml", "repos"), ("projects.yaml", "projects")):
        data = _load_yaml(worktrees_home / filename)
        mapping = data.get(root_key)
        if isinstance(mapping, dict):
            for name, meta in mapping.items():
                if isinstance(name, str) and isinstance(meta, dict):
                    entries.append((name, meta))
    return entries


def _known_gitea_hosts(global_cfg: dict[str, Any]) -> frozenset[str]:
    hosts: set[str] = set()
    pr_section = global_cfg.get("pr")
    if isinstance(pr_section, dict) and normalize_protocol(pr_section.get("provider")) == "gitea":
        api = pr_section.get("api_base")
        if isinstance(api, str) and "://" in api:
            host = (urlsplit(api).hostname or "").lower()
            if host:
                hosts.add(host)
    return frozenset(hosts)


def _repo_override_block(
    project_cfg: dict[str, Any], *, repo: str, project_name: str,
) -> dict[str, Any]:
    repos_map = project_cfg.get("repos")
    if not isinstance(repos_map, dict):
        return {}
    for candidate in (repo, project_name):
        if not candidate:
            continue
        entry = repos_map.get(candidate)
        if isinstance(entry, dict):
            return entry
    for candidate in (repo, project_name):
        if not candidate:
            continue
        cand_cf = candidate.casefold()
        for key, entry in repos_map.items():
            if isinstance(key, str) and key.casefold() == cand_cf and isinstance(entry, dict):
                return entry
    return {}


def resolve_perspective(
    *,
    explicit: str | None = None,
    verb: str = "",
    configured: object = None,
) -> Perspective:
    """Resolve ``author`` vs ``reviewer`` from explicit flag, verb, or repo config."""
    chosen = normalize_perspective(explicit)
    if chosen is not None:
        return chosen
    verb_norm = verb.strip().lower()
    if verb_norm in _REVIEW_VERBS:
        return "reviewer"
    if verb_norm in _AUTHOR_VERBS:
        return "author"
    from_cfg = normalize_perspective(configured)
    if from_cfg is not None:
        return from_cfg
    return "author"


def resolve_repo_config(
    repo: str | None = None,
    *,
    cwd: Path | None = None,
    project: str | None = None,
    perspective: str | None = None,
    protocol: str | None = None,
    api_base: str | None = None,
    verb: str = "",
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> ResolvedRepoConfig:
    """Resolve per-repo PR protocol, endpoint, perspective, and policy directly from config.

    Never invokes ``agent-worktrees`` subprocesses or falls back to deprecated PR commands.
    """
    resolved_home = _home_dir(home)
    wt_home, wt_mode = _resolve_worktrees_root(resolved_home, worktrees_home)
    global_cfg = _load_project_config(wt_home)
    gitea_hosts = _known_gitea_hosts(global_cfg)
    platform = _current_platform()

    checkout = _find_git_root(cwd) if cwd is not None else _find_git_root(Path.cwd())
    checkout_remote = _read_git_origin_url(checkout) if checkout is not None else ""
    checkout_slug, checkout_proto, checkout_api = parse_remote_slug_and_protocol(
        checkout_remote, gitea_hosts=gitea_hosts,
    )
    related_pr_map = _load_control_plane_related_pr(
        checkout,
        checkout_slug=checkout_slug,
        checkout_proto=checkout_proto,
        checkout_api=checkout_api,
        home=resolved_home,
        worktrees_home=wt_home,
        mode=wt_mode,
        gitea_hosts=gitea_hosts,
        platform=platform,
    )

    explicit_proto = normalize_protocol(protocol)
    explicit_api = _validate_api_base(api_base) if api_base else ""

    raw_repo = (repo or "").strip()
    if raw_repo:
        raw_repo, explicit_api = _normalize_ado_three_part_repo(
            raw_repo, explicit_proto, explicit_api,
        )
    project_proto: Protocol | None = None
    project_norm_api = ""
    proj_slug = ""
    raw_proj_proto: str | None = None
    proj_api = ""
    if project:
        proj_slug, raw_proj_proto, proj_api = _resolve_project_binding(
            project,
            repo=raw_repo,
            home=resolved_home,
            worktrees_home=wt_home,
            mode=wt_mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            related_pr_map=related_pr_map,
        )
        if not proj_slug:
            raise ValueError(
                f"cannot resolve repository for project {project!r}; "
                "register the project or omit --project"
            )
    if not raw_repo and project:
        raw_repo = proj_slug
    if not raw_repo:
        raw_repo = checkout_slug or ""

    effective_repo, explicit_api = _normalize_ado_three_part_repo(
        raw_repo, explicit_proto, explicit_api,
    )
    from .repository_contract import validate_repo_slug
    if not effective_repo or not validate_repo_slug(effective_repo, allow_ado_spaces=True):
        raise ValueError(
            f"cannot resolve repository slug ({effective_repo!r}); pass --repo owner/name"
        )
    project_matches_repo = bool(project and proj_slug and proj_slug.casefold() == effective_repo.casefold())
    if project and not project_matches_repo:
        raise ValueError(
            f"repository {effective_repo!r} does not match explicit project {project!r} "
            f"(bound to {proj_slug!r})"
        )
    if project_matches_repo:
        project_proto = normalize_protocol(raw_proj_proto)
        project_norm_api = proj_api
        project_eff_api = project_norm_api or ("https://github.com" if project_proto == "github" else "")
        if explicit_proto is not None and project_proto is not None and explicit_proto != project_proto:
            raise ValueError(
                f"explicit --protocol {explicit_proto!r} conflicts with explicit project {project!r} "
                f"(bound to {project_proto!r})"
            )
        if (
            explicit_api
            and project_eff_api
            and not _api_bases_match(explicit_proto or project_proto, project_eff_api, explicit_api)
        ):
            raise ValueError(
                f"explicit --api-base {explicit_api!r} conflicts with explicit project {project!r} "
                f"(bound to {project_eff_api!r})"
            )

    checkout_norm_api = _validate_api_base(checkout_api) if checkout_api else ""
    checkout_eff_api = checkout_norm_api or ("https://github.com" if checkout_proto == "github" else "")
    project_eff_api = project_norm_api or ("https://github.com" if project_proto == "github" else "")
    checkout_matches_target = bool(
        checkout is not None
        and (not project or project_matches_repo)
        and checkout_slug
        and checkout_slug.casefold() == effective_repo.casefold()
        and (explicit_proto is None or checkout_proto is None or checkout_proto == explicit_proto)
        and (project_proto is None or checkout_proto is None or checkout_proto == project_proto)
        and (
            not explicit_api
            or not checkout_eff_api
            or _api_bases_match(explicit_proto or checkout_proto, checkout_eff_api, explicit_api)
        )
        and (
            not project_eff_api
            or not checkout_eff_api
            or _api_bases_match(project_proto or checkout_proto, checkout_eff_api, project_eff_api)
        )
    )
    expected_proto = explicit_proto or project_proto or (
        checkout_proto if checkout_matches_target else None
    )
    expected_api = explicit_api or project_eff_api or (
        checkout_eff_api if checkout_matches_target else ""
    )
    matched = _match_registered_repo(
        effective_repo,
        home=resolved_home,
        worktrees_home=wt_home,
        mode=wt_mode,
        project=project,
        gitea_hosts=gitea_hosts,
        platform=platform,
        expected_protocol=expected_proto,
        expected_api_base=expected_api,
        related_pr_map=related_pr_map,
    )
    matched_project = matched.project
    anchor = matched.anchor
    matched_remote = matched.remote
    registry_default_branch = matched.default_branch

    proj_dir = (
        _project_config_dir(matched_project, home=resolved_home, worktrees_home=wt_home, mode=wt_mode)
        if matched_project else None
    )
    project_cfg = (
        _load_project_config(proj_dir, default_remote=matched.project_remote or matched.registry_remote)
        if proj_dir is not None else {}
    )
    machine_repo = _repo_override_block(
        project_cfg, repo=effective_repo, project_name=matched_project,
    )
    hint_branch = str(
        machine_repo.get("default_branch")
        or project_cfg.get("default_branch")
        or registry_default_branch
        or global_cfg.get("default_branch")
        or ""
    ).strip()

    # Use the active checkout ONLY when its slug AND provider/endpoint match the target;
    # otherwise read the matched registered anchor's committed default-branch config.
    inrepo_root: Path | None = None
    if checkout_matches_target and checkout is not None:
        inrepo_root = checkout
    elif anchor is not None and anchor.is_dir():
        inrepo_root = anchor

    inrepo_cfg, inrepo_src = (
        _load_inrepo_config(inrepo_root, default_branch=hint_branch)
        if inrepo_root is not None else ({}, "")
    )
    inrepo_remote = (
        _read_git_origin_url(inrepo_root)
        if inrepo_root is not None and inrepo_root.is_dir() else ""
    )

    remote_for_inference = matched_remote or (
        checkout_remote if checkout_matches_target else ""
    )
    _, inferred_proto, inferred_api = parse_remote_slug_and_protocol(
        remote_for_inference, gitea_hosts=gitea_hosts,
    )

    merged_pr, source, policy_ext_source = _layer_pr_sections(
        global_cfg=global_cfg,
        matched=matched,
        inrepo_cfg=inrepo_cfg,
        inrepo_src=inrepo_src,
        project_cfg=project_cfg,
        machine_repo=machine_repo,
        inferred_proto=inferred_proto,
        inferred_api=inferred_api,
        gitea_hosts=gitea_hosts,
        inrepo_remote=inrepo_remote,
    )

    concrete_protocol = (
        explicit_proto
        or normalize_protocol(merged_pr.get("provider"))
        or inferred_proto
        or (checkout_proto if checkout_matches_target else None)
    )
    configured_protocol = (
        normalize_protocol(merged_pr.get("provider"))
        or inferred_proto
        or (checkout_proto if checkout_matches_target else None)
        or "github"
    )
    configured_api = _validate_api_base(
        str(merged_pr.get("api_base") or "").strip()
        or inferred_api
        or (checkout_norm_api if checkout_matches_target else "")
    )
    resolved_protocol = explicit_proto or configured_protocol
    resolved_api = _validate_api_base(explicit_api) if explicit_api else configured_api
    binding_concrete = bool(concrete_protocol is not None or explicit_api or configured_api)
    if binding_concrete and not validate_repo_slug(effective_repo, provider=resolved_protocol):
        raise ValueError(
            f"invalid repository slug ({effective_repo!r}) for provider {resolved_protocol!r}"
        )
    # Never carry configured forge credentials across an explicit protocol or endpoint override.
    override_mismatches_binding = (
        (explicit_proto is not None and explicit_proto != configured_protocol)
        or (bool(explicit_api) and not _api_bases_match(resolved_protocol, resolved_api, configured_api))
    )
    if override_mismatches_binding:
        source, policy_ext_source = "inferred", ""
    default_branch = str(
        machine_repo.get("default_branch")
        or project_cfg.get("default_branch")
        or inrepo_cfg.get("default_branch")
        or registry_default_branch
        or global_cfg.get("default_branch")
        or "main"
    )
    resolved_perspective = resolve_perspective(
        explicit=perspective,
        verb=verb,
        configured=merged_pr.get("perspective"),
    )

    raw_attr = merged_pr.get("source_attribution", "codename")
    source_attribution: bool | str = (
        raw_attr if isinstance(raw_attr, (bool, str)) else "codename"
    )

    raw_pub_checks = merged_pr.get("publication_checks")
    pub_checks: tuple[str, ...]
    if isinstance(raw_pub_checks, dict):
        pub_checks = tuple(
            str(k) for k, v in raw_pub_checks.items()
            if isinstance(k, str) and k and v not in (False, None, "")
        )
    elif isinstance(raw_pub_checks, (list, tuple)):
        pub_checks = tuple(
            str(item.get("name") or item.get("kind") or "check")
            if isinstance(item, dict)
            else str(item)
            for item in raw_pub_checks
            if item
        )
    elif raw_pub_checks:
        pub_checks = (str(raw_pub_checks),)
    else:
        pub_checks = ()

    review_blocking = bool(merged_pr.get("review_blocking", False))
    approval_required = (
        bool(merged_pr["approval_required"])
        if "approval_required" in merged_pr and merged_pr["approval_required"] is not None
        else True
    )
    token_command = "" if override_mismatches_binding else str(merged_pr.get("token_command") or "").strip()
    token_env = "" if override_mismatches_binding else str(merged_pr.get("token_env") or "").strip()

    raw_fork = merged_pr.get("fork")
    fork_enabled = bool(raw_fork.get("enabled", False)) if isinstance(raw_fork, dict) else bool(raw_fork)
    strategy = str(merged_pr.get("strategy") or "").strip()
    pr_enabled: bool | None = (
        bool(merged_pr.get("enabled", False)) or bool(merged_pr.get("required", False))
        if ("enabled" in merged_pr or "required" in merged_pr)
        else None
    )
    self_approve = bool(merged_pr.get("self_approve", False))
    raw_roles = merged_pr.get("roles")
    has_roles = isinstance(raw_roles, dict) and bool(raw_roles)
    role_fork_enabled = isinstance(raw_roles, dict) and any(
        isinstance(rc, dict) and (bool(rc["fork"].get("enabled", False)) if isinstance(rc.get("fork"), dict) else bool(rc.get("fork")))
        for rc in raw_roles.values()
    )
    raw_protected = (
        machine_repo.get("protected_branches")
        or project_cfg.get("protected_branches")
        or inrepo_cfg.get("protected_branches")
        or global_cfg.get("protected_branches")
    )
    parsed_protected = _as_str_tuple(raw_protected)
    protected_branches = parsed_protected if parsed_protected else ((default_branch,) if default_branch else ())

    from .policy_extensions import extract_policy_observation_config

    return ResolvedRepoConfig(
        repo=effective_repo, protocol=resolved_protocol, perspective=resolved_perspective,
        api_base=resolved_api, token_command=token_command, token_env=token_env,
        default_branch=default_branch, reviewer=str(merged_pr.get("reviewer") or "").strip(),
        review_blocking=review_blocking, approval_required=approval_required,
        automerge_label=str(merged_pr.get("automerge_label") or "").strip(),
        hold_labels=_as_str_tuple(merged_pr.get("hold_labels")),
        wip_title_prefixes=_as_str_tuple(merged_pr.get("wip_title_prefixes")),
        merge_actor=str(merged_pr.get("merge_actor") or "").strip(),
        self_approve=self_approve, pr_enabled=pr_enabled, has_roles=has_roles,
        protected_branches=protected_branches, strategy=strategy, fork_enabled=fork_enabled,
        role_fork_enabled=role_fork_enabled,
        required_body_sections=_as_str_tuple(merged_pr.get("required_body_sections")),
        publication_checks=pub_checks, source_attribution=source_attribution,
        auto_open=bool(merged_pr.get("auto_open", False)),
        shadow_only=parse_shadow_only_flag(merged_pr["shadow_only"]) if "shadow_only" in merged_pr else False,
        project=matched_project, anchor=anchor, source=source, binding_concrete=binding_concrete,
        policy_config=extract_policy_observation_config(
            merged_pr, source=source, policy_extensions_source=policy_ext_source,
        ),
    )
