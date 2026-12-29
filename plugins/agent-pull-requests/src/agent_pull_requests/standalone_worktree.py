"""Read-only local worktree metadata & git checkout helpers for standalone PR CLI verbs.

Reads canonical ``agent-worktrees`` tracking YAML files and local Git state directly
from disk without shelling out to ``agent-worktrees`` commands.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from agent_procutil import no_window_kwargs

from .dynamic_subscriptions import _interprocess_lock, _normalize_api_base
from .repo_config import (
    _GIT_ISOLATION_DROP,
    _git_output,
    _home_dir,
    _iter_registered_repos,
    _project_config_dir,
    _read_git_origin_url,
    _resolve_worktrees_root,
    normalize_protocol,
    parse_remote_slug_and_protocol,
)

_TERMINAL_TRACKING_STATES = frozenset({"merged", "closed", "abandoned", "cancelled", "canceled"})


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
    require_unique: bool = False,
) -> tuple[Path, dict[str, Any]] | None:
    """Find the nearest tracked root; ownership proofs may require a unique match."""
    target = (cwd or Path.cwd()).resolve()
    target_norm = _norm_path(target)
    best: tuple[int, Path, dict[str, Any]] | None = None
    tied = False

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
                    tied = False
                elif score == best[0]:
                    tied = True
    if best is None or (require_unique and tied):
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


def _default_repo_for_record(
    record: dict[str, Any],
    *,
    cwd: Path | None = None,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> str:
    """Resolve an inherited ``owner/repo`` slug for tracking entries that omit ``repo``."""
    raw_repo = record.get("repo")
    if isinstance(raw_repo, str) and "/" in raw_repo.strip():
        return raw_repo.strip()
    proj_name = (
        str(raw_repo).strip()
        if isinstance(raw_repo, str) and raw_repo.strip()
        else (project or "")
    )
    eff_home = _home_dir(home)
    wt_root, _ = _resolve_worktrees_root(eff_home, worktrees_home)
    if proj_name:
        for name, meta in _iter_registered_repos(wt_root):
            if name.casefold() != proj_name.casefold():
                continue
            remote = str(meta.get("remote") or meta.get("url") or meta.get("origin") or "")
            if remote:
                slug, _, _ = parse_remote_slug_and_protocol(remote)
                if slug:
                    return slug
    wt_path_raw = record.get("worktree_path") or record.get("path")
    checkout = Path(str(wt_path_raw)) if isinstance(wt_path_raw, str) and wt_path_raw.strip() else cwd
    if checkout is not None and checkout.is_dir():
        remote = _read_git_origin_url(checkout)
        if remote:
            slug, _, _ = parse_remote_slug_and_protocol(remote)
            if slug:
                return slug
    return ""


def _normalized_pr_entries(
    record: dict[str, Any],
    *,
    default_repo: str = "",
) -> list[dict[str, Any]]:
    prs: list[dict[str, Any]] = []
    raw_prs = record.get("prs")
    if isinstance(raw_prs, list):
        for item in raw_prs:
            if isinstance(item, dict):
                entry = dict(item)
                if not entry.get("repo") and default_repo:
                    entry["repo"] = default_repo
                prs.append(entry)
    raw_pr = record.get("pr")
    if isinstance(raw_pr, dict) and raw_pr.get("number"):
        entry = dict(raw_pr)
        if not entry.get("repo") and default_repo:
            entry["repo"] = default_repo
        if not any(
            p.get("number") == entry.get("number")
            and str(p.get("repo") or "").casefold() == str(entry.get("repo") or "").casefold()
            for p in prs
        ):
            prs.append(entry)
    return prs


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
    default_repo = _default_repo_for_record(
        record, cwd=cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    return _normalized_pr_entries(record, default_repo=default_repo)


def _select_active_pr_index(prs: list[dict[str, Any]]) -> int | None:
    """Select the canonical active PR index: newest non-terminal by ``(opened_at, idx)``."""
    if not prs:
        return None
    indexed = list(enumerate(prs))
    active = [
        (idx, item) for idx, item in indexed
        if str(item.get("state") or "open").strip().lower() not in _TERMINAL_TRACKING_STATES
    ]
    pool = active if active else indexed
    chosen_idx, _ = max(pool, key=lambda pair: (str(pair[1].get("opened_at") or ""), pair[0]))
    return chosen_idx


def resolve_active_tracked_pr_entry(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve the active tracked PR mapping using canonical non-terminal ordering."""
    prs = list_tracked_prs(cwd, project=project, home=home, worktrees_home=worktrees_home)
    idx = _select_active_pr_index(prs)
    return prs[idx] if idx is not None else None


def resolve_active_tracked_pr(
    cwd: Path | None = None,
    *,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> tuple[str, int] | None:
    """Resolve the active tracked ``(repo, number)`` using canonical non-terminal ordering."""
    chosen = resolve_active_tracked_pr_entry(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if chosen is None:
        return None
    repo = chosen.get("repo")
    number = chosen.get("number")
    if isinstance(repo, str) and repo.strip() and type(number) is int and number > 0:
        return repo.strip(), number
    return None


def _repo_from_pr_url(url: str) -> str | None:
    """Extract ``owner/repo`` (or ADO ``project/repo``) from a GitHub/Gitea/ADO PR URL."""
    stripped = url.strip()
    if "://" not in stripped:
        return None
    segments = [seg for seg in urlsplit(stripped).path.split("/") if seg]
    if "_git" in segments:
        git_idx = segments.index("_git")
        if git_idx >= 1 and git_idx + 1 < len(segments):
            return f"{segments[git_idx - 1]}/{segments[git_idx + 1]}"
    for marker in ("pull", "pulls"):
        if marker in segments:
            idx = segments.index(marker)
            if idx >= 2:
                return f"{segments[idx - 2]}/{segments[idx - 1]}"
    return None


def update_local_tracked_pr(
    cwd: Path | None = None,
    *,
    repo: str | None = None,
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
    upsert: bool = False,
) -> dict[str, Any]:
    """Atomically update PR tracking metadata under Worktrees' canonical ``<id>.lock`` sidecar."""
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        raise ValueError(
            "no tracked local worktree record found for this directory; "
            "run from a tracked worktree or pass --claimant-dir"
        )
    path, _ = found
    # Match agent_worktrees.tracking._RecordLock sidecar path (<id>.lock, not <id>.yaml.lock).
    lock_path = path.with_suffix(".lock")
    with _interprocess_lock(lock_path):
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"worktree tracking record {path} is malformed")
        record: dict[str, Any] = loaded
        default_repo = _default_repo_for_record(
            record, cwd=cwd, project=project, home=home, worktrees_home=worktrees_home,
        )
        prs = [dict(item) for item in record.get("prs", []) if isinstance(item, dict)]
        # Seed from legacy single-PR mapping when `prs` list is absent/empty.
        if not prs and isinstance(record.get("pr"), dict) and record["pr"]:
            prs = [dict(record["pr"])]

        target_idx: int | None = None
        if pr is not None or select_branch is not None:
            for idx, entry in enumerate(prs):
                pr_ok = pr is None or entry.get("number") == pr
                br_ok = select_branch is None or str(entry.get("branch") or "") == select_branch
                repo_ok = repo is None or (
                    str(entry.get("repo") or default_repo).casefold() == repo.casefold()
                )
                if pr_ok and br_ok and repo_ok:
                    target_idx = idx
                    break
            if target_idx is None:
                raise ValueError(
                    f"no tracked PR in {path.name} matches selector "
                    f"(pr={pr!r}, select_branch={select_branch!r})"
                )
        elif upsert and number is not None:
            for idx, entry in enumerate(prs):
                if entry.get("number") != number:
                    continue
                if repo is not None:
                    entry_repo = str(entry.get("repo") or default_repo)
                    if entry_repo and entry_repo.casefold() != repo.casefold():
                        continue
                target_idx = idx
                break
        elif prs:
            # Match resolve_active_tracked_pr(): target the active non-terminal PR, not blindly the last item.
            target_idx = _select_active_pr_index(prs)

        entry = dict(prs[target_idx]) if target_idx is not None else {}
        url_repo = _repo_from_pr_url(url) if url is not None else None
        if repo is not None and url_repo is not None and url_repo.casefold() != repo.casefold():
            raise ValueError(
                f"inconsistent PR URL {url!r} (repo {url_repo!r}) for explicit repo {repo!r}"
            )
        new_repo = repo if repo is not None else url_repo
        old_number = entry.get("number")
        old_repo = str(entry.get("repo") or "")
        old_provider = str(entry.get("provider") or "")
        old_branch = str(entry.get("branch") or "")
        old_url = str(entry.get("url") or "")
        reassigned = (
            (number is not None and old_number is not None and number != old_number)
            or bool(new_repo and old_repo and new_repo.casefold() != old_repo.casefold())
            or bool(provider and old_provider and provider != old_provider)
        )
        identity_changed = (
            (number is not None and number != old_number)
            or (provider is not None and provider != old_provider)
            or bool(new_repo and new_repo.casefold() != old_repo.casefold())
        )
        ownership_changed = (
            identity_changed
            or (branch is not None and branch != old_branch)
            or (url is not None and url != old_url)
        )
        if new_repo is not None:
            entry["repo"] = new_repo
        if url is not None:
            entry["url"] = url
        if number is not None:
            entry["number"] = number
        if provider is not None:
            entry["provider"] = provider
        if reassigned:
            # Mirror agent_worktrees.pr_ops._set_pr_locked: clear stale fork/publication fields.
            for field in (
                "remote", "head_repo", "head_identity", "head_owner",
                "base_sha", "head_sha", "patch_id", "opened_at", "closed_at",
            ):
                if field in entry:
                    entry[field] = ""
            entry["state"] = "open"
            raw_rev = entry.get("pr_revision")
            entry["pr_revision"] = (int(raw_rev) if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else 0) + 1
        if ownership_changed:
            for field in ("rewrite_owner", "rewrite_identity"):
                if field in entry:
                    entry[field] = ""
            if not reassigned and entry.get("head_sha"):
                raw_rev = entry.get("pr_revision")
                entry["pr_revision"] = (int(raw_rev) if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else 0) + 1
        if identity_changed:
            for field in ("attribution_head", "head_observed_at", "head_observed_api_base"):
                if field in entry:
                    entry[field] = ""
        if branch is not None:
            entry["branch"] = branch
        if state is not None:
            entry["state"] = state
        elif not entry.get("state"):
            entry["state"] = "open"

        # Stamp monotonic opened_at on newly appended OR reassigned entries that cleared opened_at
        # so active-PR ranking never regresses to an older open PR.
        if not entry.get("opened_at"):
            now_dt = datetime.now(timezone.utc)
            latest_dt: datetime | None = None
            for idx_ex, existing in enumerate(prs):
                if target_idx is not None and idx_ex == target_idx:
                    continue
                raw_ts = existing.get("opened_at")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        parsed_dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                        if parsed_dt.tzinfo is None:
                            parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                        if latest_dt is None or parsed_dt > latest_dt:
                            latest_dt = parsed_dt
                    except ValueError:
                        pass
            if latest_dt is not None and now_dt <= latest_dt:
                now_dt = latest_dt + timedelta(seconds=1)
            entry["opened_at"] = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")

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


def canonical_provider_authority(protocol: str, api_base: str) -> str:
    """Return canonical provider endpoint authority (including port, subpath, and ADO org)."""
    proto = normalize_protocol(protocol) or ""
    norm = _normalize_api_base(api_base) if api_base else ""
    if proto == "github":
        if not norm or norm in {"https://github.com", "https://api.github.com"}:
            return "https://github.com"
        return norm[:-7] if norm.endswith("/api/v3") else norm
    if proto == "azure-devops" and norm:
        parsed = urlsplit(norm)
        host = (parsed.hostname or "").lower()
        port = f":{parsed.port}" if parsed.port else ""
        segs = [s for s in parsed.path.split("/") if s]
        if host.endswith(".visualstudio.com"):
            return f"https://dev.azure.com/{host.split('.', 1)[0].lower()}"
        if segs:
            return f"{parsed.scheme.lower()}://{host}{port}/{segs[0].lower()}"
        return f"{parsed.scheme.lower()}://{host}{port}"
    return norm.lower()


def extract_tracked_pr_binding(entry: dict[str, Any]) -> tuple[str, str]:
    """Extract ``(protocol, api_base)`` from a local tracked PR entry."""
    entry_proto = normalize_protocol(entry.get("provider")) or ""
    obs_api = str(entry.get("head_observed_api_base") or "").strip()
    if obs_api:
        norm_obs = _normalize_api_base(obs_api)
        if not entry_proto:
            host = (urlsplit(norm_obs).hostname or "").lower()
            if host in {"github.com", "api.github.com"} or host.endswith(".github.com"):
                entry_proto = "github"
            elif host == "dev.azure.com" or host.endswith(".visualstudio.com"):
                entry_proto = "azure-devops"
        return entry_proto, norm_obs
    raw_url = str(entry.get("url") or "").strip()
    if raw_url and "://" in raw_url:
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = f":{parsed.port}" if parsed.port else ""
        netloc = f"{host}{port}"
        segs = [s for s in parsed.path.split("/") if s]
        if host == "dev.azure.com" and segs:
            return entry_proto or "azure-devops", f"https://dev.azure.com/{segs[0]}"
        if host.endswith(".visualstudio.com"):
            return entry_proto or "azure-devops", f"https://dev.azure.com/{host.split('.', 1)[0]}"
        if host == "github.com":
            return entry_proto or "github", ""
        if entry_proto == "github" or host.endswith(".github.com"):
            return entry_proto or "github", f"{scheme}://{netloc}/api/v3"
        prefix = ""
        for marker in ("pulls", "pull"):
            if marker in segs:
                idx = segs.index(marker)
                if idx >= 2:
                    prefix_segs = segs[: idx - 2]
                    prefix = "/" + "/".join(prefix_segs) if prefix_segs else ""
                break
        return entry_proto, f"{scheme}://{netloc}{prefix}"
    return entry_proto, ""


def _entry_matches_binding(
    entry: dict[str, Any],
    *,
    protocol: str,
    api_base: str,
    inherited_protocol: str = "",
    inherited_api_base: str = "",
) -> bool:
    """Return True iff tracked PR entry matches the closed PR's provider and full endpoint."""
    want_proto = normalize_protocol(protocol) or ""
    entry_proto, entry_api = extract_tracked_pr_binding(entry)
    eff_proto = entry_proto or normalize_protocol(inherited_protocol) or ""
    if want_proto and eff_proto and eff_proto != want_proto:
        return False
    raw_url = str(entry.get("url") or "").strip()
    explicit_public_github = (
        not entry_api
        and "://" in raw_url
        and (urlsplit(raw_url).hostname or "").lower() == "github.com"
    )
    eff_api = "https://github.com" if explicit_public_github else (entry_api or inherited_api_base)
    want_auth = canonical_provider_authority(want_proto, api_base)
    entry_auth = canonical_provider_authority(eff_proto or want_proto, eff_api)
    if want_auth and entry_auth and want_auth != entry_auth:
        return False
    return True


def mark_local_tracked_pr_closed(
    cwd: Path | None = None,
    *,
    repo: str,
    number: int,
    protocol: str = "",
    api_base: str = "",
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> bool:
    """Mark an existing matching local tracked PR entry closed after confirmed remote closure.

    Never creates a worktree record or appends a PR entry for arbitrary untracked targets.
    """
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        return False
    path, snapshot = found
    # Resolve inherited provider slug/binding outside the record lock so no Git calls run under lock.
    inherited_repo = _default_repo_for_record(
        snapshot, cwd=cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    root = (cwd or Path.cwd()).resolve()
    remote_url = _read_git_origin_url(root)
    _, inh_proto, inh_api = parse_remote_slug_and_protocol(remote_url) if remote_url else (None, None, "")
    inherited_protocol = inh_proto or ""
    inherited_api_base = inh_api or ""
    with _interprocess_lock(path.with_suffix(".lock")):
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return False
        if not isinstance(loaded, dict):
            return False
        raw_rec_repo = str(loaded.get("repo") or "").strip()
        default_repo = raw_rec_repo if "/" in raw_rec_repo else inherited_repo
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        updated = False
        raw_prs = loaded.get("prs")
        if isinstance(raw_prs, list):
            for idx, item in enumerate(raw_prs):
                if not isinstance(item, dict) or item.get("number") != number:
                    continue
                item_repo = str(item.get("repo") or default_repo)
                if not item_repo or item_repo.casefold() != repo.casefold():
                    continue
                if not _entry_matches_binding(
                    item,
                    protocol=protocol,
                    api_base=api_base,
                    inherited_protocol=inherited_protocol,
                    inherited_api_base=inherited_api_base,
                ):
                    continue
                entry = dict(item)
                entry["state"] = "closed"
                if not entry.get("closed_at"):
                    entry["closed_at"] = now_iso
                entry["provider_confirmed_terminal"] = True
                raw_prs[idx] = entry
                updated = True
                break
            if updated:
                loaded["prs"] = raw_prs
        single_pr = loaded.get("pr")
        if isinstance(single_pr, dict) and single_pr.get("number") == number:
            s_repo = str(single_pr.get("repo") or default_repo)
            if (
                s_repo
                and s_repo.casefold() == repo.casefold()
                and _entry_matches_binding(
                    single_pr,
                    protocol=protocol,
                    api_base=api_base,
                    inherited_protocol=inherited_protocol,
                    inherited_api_base=inherited_api_base,
                )
            ):
                s_entry = dict(single_pr)
                s_entry["state"] = "closed"
                if not s_entry.get("closed_at"):
                    s_entry["closed_at"] = now_iso
                s_entry["provider_confirmed_terminal"] = True
                loaded["pr"] = s_entry
                updated = True
        if not updated:
            return False
        encoded = yaml.safe_dump(loaded, sort_keys=False).encode("utf-8")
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
    return True


def reconcile_discovered_tracked_pr(
    cwd: Path | None = None,
    *,
    repo: str,
    number: int,
    branch: str,
    url: str = "",
    protocol: str = "",
    api_base: str = "",
    local_branch: str = "",
    expected_stale_number: int | None = None,
    project: str | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> str:
    """Atomically reconcile a uniquely discovered open PR into an existing local worktree record.

    Returns ``"reconciled"`` when the local tracking YAML was updated, ``"no_record"`` when
    ``cwd`` is not backed by a local worktree tracking record, or ``"conflict"`` when the
    record moved, is unreadable, or was concurrently updated to a different fresh active PR.
    """
    found = find_local_worktree_record(
        cwd, project=project, home=home, worktrees_home=worktrees_home,
    )
    if found is None:
        return "no_record"
    path, snapshot = found
    root = (cwd or Path.cwd()).resolve()
    target_norm = _norm_path(root)
    inherited_repo = _default_repo_for_record(
        snapshot, cwd=root, project=project, home=home, worktrees_home=worktrees_home,
    )
    remote_url = _read_git_origin_url(root)
    _, inh_proto, inh_api = parse_remote_slug_and_protocol(remote_url) if remote_url else (None, None, "")
    inherited_protocol = inh_proto or ""
    inherited_api_base = inh_api or ""
    norm_api = _normalize_api_base(api_base) if api_base else ""

    with _interprocess_lock(path.with_suffix(".lock")):
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return "conflict"
        if not isinstance(loaded, dict):
            return "conflict"
        raw_wt_path = loaded.get("worktree_path") or loaded.get("path")
        if not isinstance(raw_wt_path, str) or not raw_wt_path.strip():
            return "conflict"
        wt_norm = _norm_path(Path(raw_wt_path))
        if target_norm != wt_norm and not target_norm.startswith(wt_norm + os.sep):
            return "conflict"

        raw_rec_repo = str(loaded.get("repo") or "").strip()
        default_repo = raw_rec_repo if "/" in raw_rec_repo else inherited_repo
        prs = [dict(item) for item in loaded.get("prs", []) if isinstance(item, dict)]
        if not prs and isinstance(loaded.get("pr"), dict) and loaded["pr"]:
            prs = [dict(loaded["pr"])]

        def _same_identity(item: dict[str, Any]) -> bool:
            if item.get("number") != number:
                return False
            item_repo = str(item.get("repo") or default_repo)
            if not item_repo or item_repo.casefold() != repo.casefold():
                return False
            return _entry_matches_binding(
                item,
                protocol=protocol,
                api_base=norm_api,
                inherited_protocol=inherited_protocol,
                inherited_api_base=inherited_api_base,
            )

        active_idx = _select_active_pr_index(prs)
        if active_idx is not None:
            cur = prs[active_idx]
            cur_state = str(cur.get("state") or "open").strip().lower()
            cur_repo = str(cur.get("repo") or default_repo).strip()
            cur_num = cur.get("number")
            cur_branch = str(cur.get("branch") or "").strip()
            cur_valid = bool(cur_repo and type(cur_num) is int and cur_num >= 1)
            cur_branch_fresh = (
                not local_branch
                or local_branch.lower().startswith("worktree/")
                or not cur_branch
                or cur_branch == local_branch
            )
            cur_proven_terminal = (
                expected_stale_number is not None
                and cur_num == expected_stale_number
                and cur_repo.casefold() == repo.casefold()
                and _entry_matches_binding(
                    cur,
                    protocol=protocol,
                    api_base=norm_api,
                    inherited_protocol=inherited_protocol,
                    inherited_api_base=inherited_api_base,
                )
            )
            if cur_proven_terminal:
                cur = dict(cur)
                cur["state"] = "closed"
                cur["provider_confirmed_terminal"] = True
                prs[active_idx] = cur
            elif cur_valid and cur_state not in _TERMINAL_TRACKING_STATES and cur_branch_fresh and not _same_identity(cur):
                return "conflict"

        target_idx = next((idx for idx, item in enumerate(prs) if _same_identity(item)), None)
        entry = dict(prs[target_idx]) if target_idx is not None else {}
        entry["repo"] = repo
        entry["number"] = number
        if url:
            entry["url"] = url
        if protocol:
            entry["provider"] = protocol
        if norm_api:
            entry["head_observed_api_base"] = norm_api
        entry["branch"] = branch
        entry["state"] = "open"
        entry.pop("closed_at", None)
        entry.pop("provider_confirmed_terminal", None)

        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        latest_dt: datetime | None = None
        for idx_ex, existing in enumerate(prs):
            if target_idx is not None and idx_ex == target_idx:
                continue
            raw_ts = existing.get("opened_at")
            if isinstance(raw_ts, str) and raw_ts.strip():
                try:
                    parsed_dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                    if parsed_dt.tzinfo is None:
                        parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                    parsed_dt = parsed_dt.astimezone(timezone.utc).replace(microsecond=0)
                    if latest_dt is None or parsed_dt > latest_dt:
                        latest_dt = parsed_dt
                except ValueError:
                    pass
        if latest_dt is not None and now_dt <= latest_dt:
            now_dt = latest_dt + timedelta(seconds=1)
        entry["opened_at"] = now_dt.isoformat().replace("+00:00", "Z")

        if target_idx is not None:
            prs[target_idx] = entry
        else:
            prs.append(entry)
        loaded["prs"] = prs
        loaded["pr"] = dict(entry)

        encoded = yaml.safe_dump(loaded, sort_keys=False).encode("utf-8")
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
    return "reconciled"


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


def current_git_head_sha(cwd: Path | None = None) -> str:
    """Return the full HEAD commit SHA in ``cwd`` (isolated from inherited Git selectors)."""
    root = (cwd or Path.cwd()).resolve()
    sha = _git_output(root, "rev-parse", "HEAD")
    return sha.strip() if isinstance(sha, str) else ""


def validate_publication_branch(branch: str) -> str:
    """Refuse publishing raw ``worktree/*`` branch names or invalid ref names."""
    cleaned = branch.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or cleaned.startswith("-"):
        raise ValueError(f"invalid publication branch name: {branch!r}")
    if cleaned.lower().startswith("worktree/"):
        raise ValueError(
            f"refusing to publish internal worktree branch {cleaned!r}; "
            "use a public-safe PR branch name (pass --branch or create a PR first)"
        )
    return cleaned


def derive_publication_branch(
    branch: str, *, title: str = "", topic: str = "",
) -> str:
    """Derive a public-safe ``pr/<slug>-<hash>`` branch when running from ``worktree/<id>``."""
    cleaned = branch.strip()
    if not cleaned.lower().startswith("worktree/"):
        return validate_publication_branch(cleaned)
    raw_seed = (topic or title or "changes").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw_seed).strip("-")[:32] or "changes"
    suffix = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:6]
    return validate_publication_branch(f"pr/{slug}-{suffix}")


def git_push_branch(
    branch: str,
    *,
    cwd: Path | None = None,
    remote: str = "origin",
    dry_run: bool = False,
    expected_head: str | None = None,
    expected_remote_head: str | None = None,
    protected_branches: tuple[str, ...] = (),
    default_branch: str = "",
) -> dict[str, Any]:
    """Push current HEAD to ``<remote>/<branch>`` directly via fast-forward Git with isolated env."""
    branch = validate_publication_branch(branch)
    protected = {b.strip() for b in protected_branches if isinstance(b, str) and b.strip()}
    if default_branch.strip():
        protected.add(default_branch.strip())
    if not protected:
        protected = {"main", "master"}
    if branch in protected:
        raise ValueError(
            f"refusing standalone push to protected branch {branch!r} "
            f"(protected: {sorted(protected)})"
        )
    root = (cwd or Path.cwd()).resolve()
    push_oid = ""
    if expected_head:
        observed_head = current_git_head_sha(root)
        if not observed_head or observed_head.lower() != expected_head.strip().lower():
            raise ValueError(
                f"local HEAD mismatch in {root}: expected {expected_head}, observed {observed_head or '<none>'}"
            )
        push_oid = observed_head
    if expected_remote_head is not None:
        # Distinguish omitted (None) from "" (remote branch must be absent).
        # Verify the remote tip read-only without enabling force-pushing so fast-forward
        # protection is always preserved (never discarding published commits).
        ls_out = _git_output(root, "ls-remote", remote, f"refs/heads/{branch}")
        if ls_out is None:
            raise RuntimeError(f"failed to observe remote tip for {remote}/{branch}")
        remote_sha = ls_out.strip().split()[0] if ls_out.strip() else ""
        expected_clean = expected_remote_head.strip().lower()
        if remote_sha.lower() != expected_clean:
            raise ValueError(
                f"remote head mismatch on {remote}/{branch}: "
                f"expected {expected_remote_head or '<absent>'}, observed {remote_sha or '<absent>'}"
            )
    if not push_oid:
        push_oid = current_git_head_sha(root)
    refspec = f"{push_oid}:refs/heads/{branch}" if push_oid else f"HEAD:refs/heads/{branch}"
    git_bin = shutil.which("git") or "git"
    argv = [git_bin, "-C", str(root), "push", "-u", remote, refspec]
    if dry_run:
        return {"pushed": False, "dry_run": True, "remote": remote, "branch": branch, "head_sha": push_oid, "argv": argv}
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_ISOLATION_DROP}
    # Set the managed-publication marker after validating the publication branch so linked
    # worktrees with AGENT_WORKTREES_HOOKS=1 allow standalone pushes while keeping protected-branch checks.
    clean_env["AGENT_WORKTREES_PR_PUSH"] = "1"
    proc = subprocess.run(  # noqa: S603 - fixed fast-forward git push command with isolated env
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env,
        check=False,
        timeout=120.0,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"git push to {remote}/{branch} failed"
        raise RuntimeError(detail)
    return {
        "pushed": True,
        "remote": remote,
        "branch": branch,
        "head_sha": push_oid or current_git_head_sha(root),
    }
