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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml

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
    automerge_label: str = ""
    hold_labels: tuple[str, ...] = ()
    wip_title_prefixes: tuple[str, ...] = ()
    merge_actor: str = ""
    required_body_sections: tuple[str, ...] = ()
    source_attribution: bool | str = "codename"
    auto_open: bool = False
    project: str = ""
    anchor: Path | None = None
    source: str = "inferred"

    def subscription_descriptor(self) -> dict[str, Any]:
        """Secret-free descriptor persisted alongside dynamic subscriptions."""
        return {
            "repo": self.repo,
            "protocol": self.protocol,
            "perspective": self.perspective,
            "api_base": self.api_base,
            "project": self.project,
            "default_branch": self.default_branch,
            "reviewer": self.reviewer,
            "source": self.source,
        }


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
    if "://" in raw:
        parsed = urlsplit(raw)
        scheme = parsed.scheme or "https"
        host = (parsed.hostname or "").lower()
        port = f":{parsed.port}" if parsed.port else ""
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
    if host == "dev.azure.com" and "_git" in segments:
        git_idx = segments.index("_git")
        if git_idx >= 2 and git_idx + 1 < len(segments):
            org = segments[0]
            project = segments[git_idx - 1]
            repo_name = segments[git_idx + 1]
            return f"{project}/{repo_name}", "azure-devops", f"https://dev.azure.com/{org}"
    if host == "ssh.dev.azure.com" and len(segments) >= 4 and segments[0] == "v3":
        org, project, repo_name = segments[1], segments[2], segments[3]
        return f"{project}/{repo_name}", "azure-devops", f"https://dev.azure.com/{org}"
    if host.endswith(".visualstudio.com") and "_git" in segments:
        git_idx = segments.index("_git")
        if git_idx + 1 < len(segments):
            org = host.split(".", 1)[0]
            project = segments[git_idx - 1] if git_idx >= 1 else segments[git_idx + 1]
            repo_name = segments[git_idx + 1]
            return f"{project}/{repo_name}", "azure-devops", f"https://dev.azure.com/{org}"

    if len(segments) >= 2:
        slug = f"{segments[-2]}/{segments[-1]}"
        if host == "github.com":
            return slug, "github", ""
        if host in gitea_hosts or "gitea" in host:
            api = f"{scheme}://{host_with_port}" if scheme in {"http", "https"} else f"https://{host}"
            return slug, "gitea", api
        if host.endswith(".github.com"):
            return slug, "github", f"https://{host_with_port}/api/v3"
        return slug, None, f"https://{host_with_port}"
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


def _load_inrepo_config(root: Path) -> tuple[dict[str, Any], str]:
    for rel in _INREPO_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            data = _load_yaml(candidate)
            if data:
                return data, "inrepo"
    return {}, ""


def _merge_pr_section(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if value is not None:
            merged[key] = value
    return merged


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


def _match_registered_repo(
    repo: str,
    *,
    home: Path,
    worktrees_home: Path,
    project: str | None,
    gitea_hosts: frozenset[str],
) -> tuple[str, Path | None, str]:
    """Match ``repo`` to ``(project_name, anchor_path, remote_url)`` from agent-worktrees files."""
    target_cf = repo.casefold()
    repo_tail = repo.split("/", 1)[-1].casefold()
    best: tuple[int, str, Path | None, str] | None = None

    for name, meta in _iter_registered_repos(worktrees_home):
        anchor_raw = meta.get("anchor") or meta.get("path") or meta.get("local_path") or ""
        anchor = Path(str(anchor_raw)).expanduser() if isinstance(anchor_raw, str) and anchor_raw else None
        remote = str(meta.get("remote") or meta.get("url") or meta.get("origin") or "")
        if not remote and anchor is not None and anchor.is_dir():
            remote = _read_git_origin_url(anchor)
        slug, _, _ = parse_remote_slug_and_protocol(remote, gitea_hosts=gitea_hosts)
        # Also check ~/.{name}/config.yaml for an explicit pr.repository slug.
        proj_cfg = _load_yaml(home / f".{name}" / "config.yaml")
        raw_proj_pr = proj_cfg.get("pr")
        proj_pr: dict[str, Any] = raw_proj_pr if isinstance(raw_proj_pr, dict) else {}
        explicit_repo = str(proj_pr.get("repository") or "")
        if not anchor and isinstance(proj_cfg.get("anchor"), str) and proj_cfg["anchor"]:
            anchor = Path(proj_cfg["anchor"]).expanduser()

        score = 0
        if project and name.casefold() == project.casefold():
            score = 4
        elif explicit_repo and explicit_repo.casefold() == target_cf:
            score = 3
        elif slug and slug.casefold() == target_cf:
            score = 3
        elif name.casefold() == repo_tail:
            score = 2
        if score > 0 and (best is None or score > best[0]):
            best = (score, name, anchor, remote)

    if best is not None:
        return best[1], best[2], best[3]
    if project:
        proj_cfg = _load_yaml(home / f".{project}" / "config.yaml")
        anchor_raw = proj_cfg.get("anchor")
        anchor = Path(str(anchor_raw)).expanduser() if isinstance(anchor_raw, str) and anchor_raw else None
        remote = _read_git_origin_url(anchor) if anchor is not None and anchor.is_dir() else ""
        return project, anchor, remote
    return "", None, ""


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
    wt_home = worktrees_home if worktrees_home is not None else resolved_home / ".agent-worktrees"
    global_cfg = _load_yaml(wt_home / "config.yaml")
    gitea_hosts = _known_gitea_hosts(global_cfg)

    checkout = _find_git_root(cwd) if cwd is not None else _find_git_root(Path.cwd())
    checkout_remote = _read_git_origin_url(checkout) if checkout is not None else ""
    checkout_slug, checkout_proto, checkout_api = parse_remote_slug_and_protocol(
        checkout_remote, gitea_hosts=gitea_hosts,
    )

    effective_repo = (repo or "").strip() or (checkout_slug or "")
    if not effective_repo or not _REPO_SLUG_RE.fullmatch(effective_repo):
        raise ValueError(
            f"cannot resolve repository slug ({effective_repo!r}); pass --repo owner/name"
        )

    matched_project, anchor, matched_remote = _match_registered_repo(
        effective_repo,
        home=resolved_home,
        worktrees_home=wt_home,
        project=project,
        gitea_hosts=gitea_hosts,
    )

    # Prefer in-repo config from the active checkout when it matches the target repo,
    # otherwise read the registered anchor's in-repo config.
    inrepo_root: Path | None = None
    if checkout is not None and checkout_slug and checkout_slug.casefold() == effective_repo.casefold():
        inrepo_root = checkout
    elif anchor is not None and anchor.is_dir():
        inrepo_root = anchor

    inrepo_cfg, inrepo_src = _load_inrepo_config(inrepo_root) if inrepo_root is not None else ({}, "")
    project_cfg = _load_yaml(resolved_home / f".{matched_project}" / "config.yaml") if matched_project else {}

    # Layer PR sections: global defaults < in-repo config < machine-local project override.
    merged_pr: dict[str, Any] = {}
    source = "inferred"
    if isinstance(global_cfg.get("pr"), dict):
        merged_pr = _merge_pr_section(merged_pr, global_cfg["pr"])
        source = "global"
    if isinstance(inrepo_cfg.get("pr"), dict):
        merged_pr = _merge_pr_section(merged_pr, inrepo_cfg["pr"])
        source = inrepo_src or "inrepo"
    if isinstance(project_cfg.get("pr"), dict):
        merged_pr = _merge_pr_section(merged_pr, project_cfg["pr"])
        source = "project"
    # Optional per-repo override nested under `repos.<name>.pr` in project config.
    repos_map = project_cfg.get("repos")
    if isinstance(repos_map, dict):
        repo_tail = effective_repo.split("/", 1)[-1]
        for key_candidate in (effective_repo, repo_tail, matched_project):
            entry = repos_map.get(key_candidate) if key_candidate else None
            if isinstance(entry, dict) and isinstance(entry.get("pr"), dict):
                merged_pr = _merge_pr_section(merged_pr, entry["pr"])
                source = "project"
                break

    remote_for_inference = matched_remote or (
        checkout_remote if checkout_slug and checkout_slug.casefold() == effective_repo.casefold() else ""
    )
    _, inferred_proto, inferred_api = parse_remote_slug_and_protocol(
        remote_for_inference, gitea_hosts=gitea_hosts,
    )

    resolved_protocol = (
        normalize_protocol(protocol)
        or normalize_protocol(merged_pr.get("provider"))
        or inferred_proto
        or (checkout_proto if checkout_slug and checkout_slug.casefold() == effective_repo.casefold() else None)
        or "github"
    )
    resolved_api = (
        (api_base or "").strip()
        or str(merged_pr.get("api_base") or "").strip()
        or inferred_api
        or (checkout_api if checkout_slug and checkout_slug.casefold() == effective_repo.casefold() else "")
    )
    default_branch = str(
        project_cfg.get("default_branch")
        or inrepo_cfg.get("default_branch")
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

    return ResolvedRepoConfig(
        repo=effective_repo,
        protocol=resolved_protocol,
        perspective=resolved_perspective,
        api_base=resolved_api,
        token_command=str(merged_pr.get("token_command") or "").strip(),
        token_env=str(merged_pr.get("token_env") or "").strip(),
        default_branch=default_branch,
        reviewer=str(merged_pr.get("reviewer") or "").strip(),
        review_blocking=bool(merged_pr.get("review_blocking", False)),
        automerge_label=str(merged_pr.get("automerge_label") or "").strip(),
        hold_labels=_as_str_tuple(merged_pr.get("hold_labels")),
        wip_title_prefixes=_as_str_tuple(merged_pr.get("wip_title_prefixes")),
        merge_actor=str(merged_pr.get("merge_actor") or "").strip(),
        required_body_sections=_as_str_tuple(merged_pr.get("required_body_sections")),
        source_attribution=source_attribution,
        auto_open=bool(merged_pr.get("auto_open", False)),
        project=matched_project,
        anchor=anchor,
        source=source,
    )
