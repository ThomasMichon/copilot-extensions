"""Read-only local worktree metadata & git checkout helpers for standalone PR CLI verbs.

Reads canonical ``agent-worktrees`` tracking YAML files and local Git state directly
from disk without shelling out to ``agent-worktrees`` commands.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml
from agent_procutil import no_window_kwargs

from .repo_config import (
    _git_output,
    _home_dir,
    _iter_registered_repos,
    _project_config_dir,
    _resolve_worktrees_root,
)


def _norm_path(path: Path) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return os.path.normcase(os.path.normpath(resolved))


def _tracking_dirs(
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> list[Path]:
    eff_home = _home_dir(home)
    wt_root, mode = _resolve_worktrees_root(eff_home, worktrees_home)
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path | None) -> None:
        if candidate is None:
            return
        wt_dir = candidate / "worktrees"
        key = _norm_path(wt_dir)
        if key not in seen and wt_dir.is_dir():
            seen.add(key)
            dirs.append(wt_dir)

    if project:
        _add(_project_config_dir(project, home=eff_home, worktrees_home=wt_root, mode=mode))
    for name, _meta in _iter_registered_repos(wt_root):
        _add(_project_config_dir(name, home=eff_home, worktrees_home=wt_root, mode=mode))
    if mode == "cell":
        repos_root = wt_root.parent.parent / "repos"
        if repos_root.is_dir():
            try:
                for repo_dir in sorted(repos_root.iterdir()):
                    if repo_dir.is_dir():
                        _add(repo_dir / "agent-worktrees")
            except OSError:
                pass
    elif mode == "app":
        repos_root = wt_root.parent.parent / "repos"
        if repos_root.is_dir():
            try:
                for repo_dir in sorted(repos_root.iterdir()):
                    if repo_dir.is_dir():
                        _add(repo_dir)
            except OSError:
                pass
    _add(wt_root)
    return dirs


def find_local_worktree_record(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Locate the local tracking YAML whose ``worktree_path`` matches ``cwd`` (or an ancestor)."""
    target = (cwd or Path.cwd()).resolve()
    target_norm = _norm_path(target)
    best: tuple[int, Path, dict[str, Any]] | None = None

    for wt_dir in _tracking_dirs(project=project, home=home, worktrees_home=worktrees_home):
        try:
            yaml_files = sorted(wt_dir.glob("*.yaml"))
        except OSError:
            continue
        for path in yaml_files:
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
            if not isinstance(loaded, dict):
                continue
            raw_wt_path = loaded.get("worktree_path") or loaded.get("path")
            if not isinstance(raw_wt_path, str) or not raw_wt_path.strip():
                continue
            wt_norm = _norm_path(Path(raw_wt_path))
            if target_norm == wt_norm or target_norm.startswith(wt_norm + os.sep):
                score = len(wt_norm)
                if best is None or score > best[0]:
                    best = (score, path, loaded)
    if best is None:
        return None
    return best[1], best[2]


def resolve_local_worktree_id(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> str | None:
    """Return the local tracked ``worktree_id`` for ``cwd`` without calling ``agent-worktrees``."""
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        return None
    path, record = found
    wt_id = record.get("worktree_id") or record.get("id") or path.stem
    return str(wt_id).strip() if isinstance(wt_id, str) and wt_id.strip() else None


def list_tracked_prs(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Return tracked PR records stored in the local worktree tracking YAML."""
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        return []
    _, record = found
    prs: list[dict[str, Any]] = []
    raw_prs = record.get("prs")
    if isinstance(raw_prs, list):
        for item in raw_prs:
            if isinstance(item, dict):
                prs.append(dict(item))
    raw_pr = record.get("pr")
    if isinstance(raw_pr, dict) and raw_pr.get("number"):
        if not any(
            p.get("number") == raw_pr.get("number")
            and str(p.get("repo") or "").casefold() == str(raw_pr.get("repo") or "").casefold()
            for p in prs
        ):
            prs.append(dict(raw_pr))
    return prs


def resolve_active_tracked_pr(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> tuple[str, int] | None:
    """Resolve the active tracked ``(repo, number)`` from local worktree metadata."""
    prs = list_tracked_prs(cwd, project=project, home=home, worktrees_home=worktrees_home)
    if not prs:
        return None
    active = [
        item for item in prs
        if str(item.get("state") or "open").lower() not in {"merged", "closed"}
    ]
    chosen = active[-1] if active else prs[-1]
    repo = chosen.get("repo")
    number = chosen.get("number")
    if isinstance(repo, str) and repo.strip() and type(number) is int and number > 0:
        return repo.strip(), number
    return None


def update_local_tracked_pr(
    cwd: Path | None = None,
    *,
    url: str | None = None,
    number: int | None = None,
    state: str | None = None,
    provider: str | None = None,
    branch: str | None = None,
    pr: int | None = None,
    select_branch: str | None = None,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> dict[str, Any]:
    """Atomically update PR tracking metadata on the current worktree YAML record."""
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        raise ValueError(
            "no tracked local worktree record found for this directory; "
            "run from a tracked worktree or pass --claimant-dir"
        )
    path, record = found
    prs = [dict(item) for item in record.get("prs", []) if isinstance(item, dict)]
    target_idx: int | None = None
    for idx, entry in enumerate(prs):
        if pr is not None and entry.get("number") == pr:
            target_idx = idx
            break
        if select_branch and str(entry.get("branch") or "") == select_branch:
            target_idx = idx
            break
    if target_idx is None:
        if number is not None:
            for idx, entry in enumerate(prs):
                if entry.get("number") == number:
                    target_idx = idx
                    break
        elif prs:
            target_idx = len(prs) - 1

    entry = dict(prs[target_idx]) if target_idx is not None else {}
    if url is not None:
        entry["url"] = url
    if number is not None:
        entry["number"] = number
    if state is not None:
        entry["state"] = state
    if provider is not None:
        entry["provider"] = provider
    if branch is not None:
        entry["branch"] = branch

    if target_idx is not None:
        prs[target_idx] = entry
    else:
        prs.append(entry)
    record["prs"] = prs
    record["pr"] = dict(entry)

    encoded = yaml.safe_dump(record, sort_keys=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {"ok": True, "worktree_record": str(path), "pr": entry}


def current_git_branch(cwd: Path | None = None) -> str:
    """Return the active Git branch name for ``cwd``, raising on detached HEAD or non-repo."""
    root = (cwd or Path.cwd()).resolve()
    branch = _git_output(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch is None or not branch.strip():
        raise ValueError(f"cannot determine current git branch in {root}; pass --head explicitly")
    cleaned = branch.strip()
    if cleaned == "HEAD":
        raise ValueError("repository is in detached HEAD state; pass --head explicitly")
    return cleaned


def latest_git_commit_subject(cwd: Path | None = None) -> str:
    """Return the most recent commit subject in ``cwd``."""
    root = (cwd or Path.cwd()).resolve()
    subject = _git_output(root, "log", "-1", "--format=%s")
    return subject.strip() if isinstance(subject, str) else ""


def git_push_branch(
    branch: str,
    *,
    cwd: Path | None = None,
    remote: str = "origin",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Push current HEAD to ``<remote>/<branch>`` directly via Git (no ``agent-worktrees`` call)."""
    root = (cwd or Path.cwd()).resolve()
    git_bin = shutil.which("git") or "git"
    argv = [git_bin, "-C", str(root), "push", "-u", remote, f"HEAD:{branch}"]
    if dry_run:
        return {"pushed": False, "dry_run": True, "remote": remote, "branch": branch, "argv": argv}
    proc = subprocess.run(  # noqa: S603 - fixed git push command with resolved binary
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120.0,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"git push to {remote}/{branch} failed"
        raise RuntimeError(detail)
    head_sha = (_git_output(root, "rev-parse", "HEAD") or "").strip()
    return {
        "pushed": True,
        "remote": remote,
        "branch": branch,
        "head_sha": head_sha,
    }
