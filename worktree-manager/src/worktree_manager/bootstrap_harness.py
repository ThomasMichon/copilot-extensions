"""Discover and register the first harness before selecting a Manager release."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import cast
from urllib.parse import unquote, urlsplit

from agent_procutil._daemon_instance_owner import private_temp_dir

from . import footprint_migration_receipt, harness_state, registered_suite, runtime_source_repository, source_config
from .config_write_lock import config_write_lock, retained_sidecar_lock
from .footprint_migration_copy import write_private
from .git_routing import checkout_environment

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false", "-c", "core.longpaths=true",
         "-c", "protocol.ext.allow=never", "-C", str(directory), *args],
        env={**checkout_environment(os.environ), "GIT_TERMINAL_PROMPT": "0"}, check=True,
        timeout=180, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout.strip()


def _github(value: str) -> tuple[str, str]:
    parts = value.removeprefix("https://github.com/").removesuffix(".git").split("/")
    if len(parts) != 2 or not all(_NAME.fullmatch(part) for part in parts):
        raise ValueError("Expected a GitHub owner/repository, HTTPS URL, or existing checkout path")
    return parts[1], "https://github.com/" + "/".join(parts)


def _azure_repos_parts(host: str, parts: list[str]) -> tuple[list[str], str] | None:
    """Return (prefix_segments, repo_segment) for a supported Azure Repos path."""
    if host == "dev.azure.com":
        git_index = 2
    elif re.fullmatch(r"[a-z0-9-]+\.visualstudio\.com", host):
        if len(parts) >= 4 and parts[0] == "DefaultCollection" and parts[2] == "_git":
            git_index = 2
        else:
            git_index = 1
    else:
        return None
    if len(parts) <= git_index + 1 or parts[git_index] != "_git":
        return None
    tail = parts[git_index + 1:]
    if len(tail) == 1:
        return parts[:git_index], tail[0]
    if len(tail) == 2 and tail[0] == "_optimized":
        return parts[:git_index], tail[1]
    return None


def repository_remote(value: str) -> tuple[str, str]:
    """GitHub shorthand or a provider-qualified Azure Repos HTTPS clone URL."""
    if "://" not in value or value.startswith("https://github.com/"):
        return _github(value)
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    parts = parsed.path.removeprefix("/").split("/")
    azure = _azure_repos_parts(host, parts)
    if (parsed.scheme != "https" or parsed.netloc != host or parsed.query or parsed.fragment
            or azure is None):
        raise ValueError("Expected a GitHub or Azure Repos HTTPS clone URL; use a local checkout for other hosts")
    prefix, repo_segment = azure
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*", unquote(p)) for p in (*prefix, repo_segment)):
        raise ValueError("Invalid Azure Repos path")
    name = unquote(repo_segment).removesuffix(".git")
    if not _NAME.fullmatch(name):
        raise ValueError("Repository name is not a supported registration label")
    return name, value


def _is_other_host_remote(value: str) -> bool:
    """True when *value* is a non-credential-bearing remote outside GitHub/Azure Repos HTTPS."""
    if not isinstance(value, str) or not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    if "://" in value:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").casefold()
        if not host or parsed.password is not None or parsed.query or parsed.fragment or not parsed.path.strip("/"):
            return False
        if parsed.username is not None and parsed.scheme != "ssh":
            return False
        if parsed.scheme == "ssh":
            return True
        if host in {"github.com", "dev.azure.com"} or host.endswith(".visualstudio.com"):
            return False
        return parsed.scheme in {"https", "http", "git"}
    scp = re.fullmatch(
        r"(?:(?P<user>[^:@/\s]+)@)?(?P<host>\[[0-9A-Fa-f:]+\]|[A-Za-z0-9][A-Za-z0-9._-]*):(?P<path>[^\\?#\s]+)",
        value,
    )
    if scp is not None:
        return scp.group("user") is not None or len(scp.group("host")) > 1
    return False


def _anchor(path: Path) -> Path:
    runtime_source_repository._ordinary(path)
    if not path.is_dir() or not Path(_git(path, "rev-parse", "--show-toplevel")).samefile(path):
        raise ValueError("Harness must name a checkout root")
    return path


def _refresh_clean(checkout: Path) -> bool:
    status = _git(checkout, "status", "--porcelain=v1", "--untracked-files=all")
    if not status:
        return True
    relative = ".github/copilot/settings.local.json"
    if status != "?? " + relative:
        return False
    path = checkout / relative
    runtime_source_repository._ordinary(path)
    if not path.is_file():
        return False
    data = json.loads(path.read_bytes())
    marker = data.get("_agentWorktreesKnowledgePluginOverlay") if isinstance(data, dict) else None
    # Permit the untracked product of composition, never changes in the index.
    # It remains unignored: Git will refuse a fast-forward that would overwrite it.
    return (isinstance(marker, dict) and marker.get("version") == 1
            and isinstance(marker.get("marketplaces"), dict) and isinstance(marker.get("enabledPlugins"), dict))


class DirtyCheckoutError(ValueError):
    """Raised when an existing checkout has uncommitted changes that block refresh."""


def acquire_checkout(srcroot: Path, checkout: Path, remote: str) -> Path:
    """Clone without executing repository hooks, or fast-forward a matching clean anchor."""
    runtime_source_repository._ordinary(srcroot)
    runtime_source_repository._ordinary(checkout)
    if not checkout.exists():
        if checkout.parent != srcroot:
            raise ValueError("New checkout must be directly under the selected source root")
        srcroot.mkdir(parents=True, exist_ok=True)
        _git(srcroot, "clone", "--no-recurse-submodules", "--", remote, str(checkout))
    else:
        _anchor(checkout)
        actual = _git(checkout, "remote", "get-url", "origin")
        if repository_remote(actual)[1].casefold() != remote.casefold():
            raise ValueError("Existing checkout has a different origin")
        if not _refresh_clean(checkout):
            raise DirtyCheckoutError(f"Refusing to update a dirty checkout: {checkout}")
        branch = _git(checkout, "symbolic-ref", "--short", "HEAD")
        upstream = _git(checkout, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if upstream != f"origin/{branch}":
            raise ValueError("Refusing to refresh from a different tracking branch")
        _git(checkout, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
        _git(checkout, "merge", "--ff-only", "--no-overwrite-ignore", "FETCH_HEAD")
        if _git(checkout, "rev-parse", "HEAD") != _git(checkout, "rev-parse", "FETCH_HEAD"):
            raise ValueError("Local checkout has unpublished commits")
    return _anchor(checkout)


def _load_existing_yaml(path: Path) -> dict[str, object]:
    import yaml

    runtime_source_repository._ordinary(path)
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Existing registry document must be a mapping: {path.name}")
    return dict(loaded)


def _expand_anchor(raw: str | None) -> Path | None:
    if not raw:
        return None
    expanded = Path(os.path.expanduser(raw))
    return expanded if expanded.is_absolute() and expanded.is_dir() else None


def _validate_prospective_anchors(
    registry: Path, projects_doc: dict[str, object], repos_doc: dict[str, object],
) -> None:
    inputs = harness_state.ProfileInputRoots(registry, {})
    docs = {registry / "projects.yaml": projects_doc, registry / "repos.yaml": repos_doc}
    raw_projects = projects_doc.get("projects")
    if not isinstance(raw_projects, dict) or not raw_projects:
        raise ValueError("Default harness is not registered")
    for project in sorted(raw_projects):
        selected = harness_state.project_anchor_selection(
            str(project), input_roots=inputs, reader=docs.__getitem__,
        )
        anchor = _expand_anchor(selected.anchor)
        if anchor is None:
            raise ValueError(f"Registered harness {project} has no available anchor")
        if (anchor / "HEAD").is_file() and (anchor / "objects").is_dir():
            raise ValueError(
                f"Registered harness {project} requires a materialized worktree, not a Git directory"
            )


def _try_byte0_lock(fd: int) -> bool:
    """Non-blocking byte-0 lock matching agent-worktrees' sidecar protocol (no sentinel write)."""
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            locking = cast(Callable[[int, int, int], None], getattr(msvcrt, "locking"))
            locking(fd, cast(int, getattr(msvcrt, "LK_NBLCK")), 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_byte0(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        locking = cast(Callable[[int, int, int], None], getattr(msvcrt, "locking"))
        locking(fd, cast(int, getattr(msvcrt, "LK_UNLCK")), 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _sidecar_lock(lock_path: Path, *, timeout: float = 10.0) -> Iterator[None]:
    runtime_source_repository._ordinary(lock_path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            if _try_byte0_lock(fd):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Could not acquire registry publication lock: {lock_path}")
            time.sleep(0.05)
        yield
    finally:
        try:
            if acquired:
                _unlock_byte0(fd)
        finally:
            os.close(fd)


@contextmanager
def _registry_publication_lock(root: Path, registry: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Acquire Worktrees' lock order: PR-authority lock (when app root exists), then repos.lock."""
    with ExitStack() as stack:
        aw_root = root / "apps" / "agent-worktrees"
        if aw_root.is_dir() and not aw_root.is_symlink():
            authority_lock = aw_root / "pr-rewrite-authority.lock"
            runtime_source_repository._ordinary(authority_lock)
            stack.enter_context(retained_sidecar_lock(authority_lock, timeout=timeout))
        stack.enter_context(_sidecar_lock(registry / "repos.lock", timeout=timeout))
        yield


def _read_migrated_state(
    registry: Path,
) -> tuple[dict[str, object], dict[str, object], dict[str, object], dict[str, object]]:
    inputs = harness_state.ProfileInputRoots(registry, {})
    projects_doc: dict[str, object] = {}
    existing_projects: dict[str, object] = {}
    if (registry / "projects.yaml").exists() or (registry / "projects.yaml").is_symlink():
        projects_doc = _load_existing_yaml(registry / "projects.yaml")
        existing_projects = dict(harness_state.projects_registry(input_roots=inputs, strict=True)["projects"])
    repos_doc: dict[str, object] = {}
    existing_repos: dict[str, object] = {}
    if (registry / "repos.yaml").exists() or (registry / "repos.yaml").is_symlink():
        repos_doc = _load_existing_yaml(registry / "repos.yaml")
        existing_repos = dict(harness_state.repos_registry(input_roots=inputs, strict=True)["repos"])
    return projects_doc, existing_projects, repos_doc, existing_repos


def _check_migrated_target(
    registry: Path,
    name: str,
    checkout: Path,
    remote: str | None,
    platform_key: str,
    existing_projects: dict[str, object],
    existing_repos: dict[str, object],
) -> tuple[str, Path]:
    inputs = harness_state.ProfileInputRoots(registry, {})
    docs: dict[Path, dict[str, object]] = {
        registry / "projects.yaml": {"projects": existing_projects},
        registry / "repos.yaml": {"repos": existing_repos},
    }
    if existing_projects:
        target_name = name
        if target_name not in existing_projects and remote is None:
            matches: list[tuple[str, Path]] = []
            for candidate in sorted(existing_projects):
                sel = harness_state.project_anchor_selection(
                    str(candidate), input_roots=inputs, reader=docs.__getitem__,
                )
                anchor = _expand_anchor(sel.anchor)
                if anchor is not None and anchor.samefile(checkout):
                    matches.append((str(candidate), anchor))
            if len(matches) == 1:
                return matches[0]
        if target_name not in existing_projects:
            raise ValueError("Existing registry requires an explicit registration update")
        selected = harness_state.project_anchor_selection(
            target_name, input_roots=inputs, reader=docs.__getitem__,
        )
        registered = _expand_anchor(selected.anchor)
        if registered is None:
            raise ValueError(f"Registered harness {target_name} has no available anchor")
        if remote is None and not registered.samefile(checkout):
            raise ValueError("Existing harness name refers to another checkout")
        return target_name, registered
    if name in existing_repos:
        prior_entry = existing_repos[name]
        if not isinstance(prior_entry, dict):
            raise ValueError("Existing repository catalog entry conflicts; explicit registration update required")
        prior_path = prior_entry.get(platform_key)
        if not (isinstance(prior_path, str) and prior_path):
            fallback = harness_state._registered_repo_path(prior_entry, platform_key)
            if fallback and Path(os.path.expanduser(fallback)).is_absolute():
                prior_path = fallback
        if isinstance(prior_path, str) and prior_path:
            prior_resolved = Path(os.path.expanduser(prior_path)).absolute()
            if prior_resolved != checkout.absolute():
                same = False
                try:
                    same = prior_resolved.samefile(checkout)
                except OSError:
                    same = False
                if not same:
                    raise ValueError(
                        "Existing repository catalog entry refers to another checkout; "
                        "explicit registration update required"
                    )
        prior_remote = prior_entry.get("remote")
        if isinstance(prior_remote, str) and prior_remote and remote is not None:
            if repository_remote(prior_remote)[1].casefold() != remote.casefold():
                raise ValueError(
                    "Existing repository catalog entry refers to another remote; "
                    "explicit registration update required"
                )
    return name, checkout


def first_registration(root: Path, srcroot: Path, repository: str) -> Path:
    """Create one complete registry or reuse an identical prior registration."""
    for path in (root, srcroot):
        if not path.is_absolute():
            raise ValueError("Footprint and source root must be absolute")
        runtime_source_repository._ordinary(path)
    registry = root / "registry"
    local = Path(repository).expanduser()
    remote = None
    if local.is_absolute() or local.is_dir():
        checkout = _anchor(local.absolute())
        name = checkout.name
        if not _NAME.fullmatch(name):
            raise ValueError("Invalid harness name")
    else:
        name, remote = repository_remote(repository)
        checkout = srcroot / name

    existing = registry.exists() or registry.is_symlink()
    has_receipt = (registry / "footprint.json").exists() or (registry / "footprint.json").is_symlink()
    platform_key = harness_state._platform_key()

    if existing and has_receipt:
        default, anchors = registered_suite.registrations(root)
        if default not in anchors:
            raise ValueError("Existing registry requires an explicit registration update")
        if remote is None:
            registered = anchors[default]
            if name == default:
                if not registered.samefile(checkout):
                    raise ValueError("Existing harness name refers to another checkout")
            elif not registered.samefile(checkout):
                raise ValueError("Existing registry requires an explicit registration update")
            name = default
            checkout = registered
        else:
            if name != default:
                raise ValueError("Existing registry requires an explicit registration update")
            checkout = anchors[default]
    elif existing:
        runtime_source_repository._ordinary(registry)
        if not registry.is_dir():
            raise ValueError("Existing registry path must be a directory")
        _pdoc, existing_projects, _rdoc, existing_repos = _read_migrated_state(registry)
        name, checkout = _check_migrated_target(
            registry, name, checkout, remote, platform_key, existing_projects, existing_repos,
        )
    if remote:
        acquire_checkout(srcroot, checkout, remote)
    refreshed_checkout = checkout
    if not existing:
        root.mkdir(parents=True, exist_ok=True)
        entry = {platform_key: str(checkout)}
        if remote:
            entry["remote"] = remote
        documents: tuple[tuple[str, dict[str, object]], ...] = (
            ("repos.yaml", {"repos": {name: entry}}),
            ("projects.yaml", {"projects": {name: {}}}),
            ("footprint.json", {"schema": "copilot-extensions.suite-footprint", "version": 1,
                                "root": str(root), "default_project": name, "srcroot": str(srcroot)}),
        )
        with private_temp_dir(root) as temporary:
            staging = temporary / "registry"
            staging.mkdir()
            for filename, document in documents:
                write_private(staging / filename, (json.dumps(document) + "\n").encode("utf-8"))
            staging.rename(registry)
    elif not has_receipt:
        # Serialize migrated-registry publication under Worktrees' lock order
        # (checkout acquisition stays outside the locks), re-reading inputs and
        # writing owner-only files with footprint.json last so retries resume cleanly.
        with _registry_publication_lock(root, registry), config_write_lock(registry / "repos.yaml"):
            if (registry / "footprint.json").exists() or (registry / "footprint.json").is_symlink():
                default, anchors = registered_suite.registrations(root)
                if default not in anchors:
                    raise ValueError("Existing registry requires an explicit registration update")
                if remote is None and anchors[default].samefile(refreshed_checkout):
                    return anchors[default]
                if name != default:
                    raise ValueError("Existing registry requires an explicit registration update")
                if not anchors[name].samefile(refreshed_checkout):
                    raise ValueError("Registered harness anchor changed during refresh; retry bootstrap")
                return anchors[name]
            projects_doc, existing_projects, repos_doc, existing_repos = _read_migrated_state(registry)
            name, checkout = _check_migrated_target(
                registry, name, checkout, remote, platform_key, existing_projects, existing_repos,
            )
            if not checkout.samefile(refreshed_checkout):
                raise ValueError("Registered harness anchor changed during refresh; retry bootstrap")
            receipt_doc: dict[str, object] = {
                "schema": "copilot-extensions.suite-footprint", "version": 1,
                "root": str(root), "default_project": name, "srcroot": str(srcroot),
            }
            to_write: list[tuple[str, dict[str, object]]] = []
            if existing_projects:
                prospective_projects = {**projects_doc, "projects": existing_projects}
                prospective_repos = {**repos_doc, "repos": existing_repos}
                _validate_prospective_anchors(registry, prospective_projects, prospective_repos)
                to_write.append(("footprint.json", receipt_doc))
            else:
                existing_entry = existing_repos.get(name)
                merged_entry: dict[str, object] = (
                    dict(existing_entry) if isinstance(existing_entry, dict) else {}
                )
                merged_entry[platform_key] = str(checkout)
                if remote:
                    merged_entry["remote"] = remote
                existing_repos[name] = merged_entry
                prospective_repos = {**repos_doc, "repos": existing_repos}
                prospective_projects = {**projects_doc, "projects": {name: {}}}
                _validate_prospective_anchors(registry, prospective_projects, prospective_repos)
                to_write.extend([
                    ("repos.yaml", prospective_repos),
                    ("projects.yaml", prospective_projects),
                    ("footprint.json", receipt_doc),
                ])
            for filename, document in to_write:
                write_private(registry / filename, (json.dumps(document) + "\n").encode("utf-8"))
    return registered_suite.registrations(root)[1][name]


def reconcile_migrated_receipt(root: Path, srcroot: Path) -> bool:
    """Backfill registry/footprint.json for a valid pre-receipt migrated new-footprint registry."""
    if not root.is_absolute():
        raise ValueError("Footprint root must be absolute")
    runtime_source_repository._ordinary(root)
    registry = root / "registry"
    runtime_source_repository._ordinary(registry)
    receipt = registry / "footprint.json"
    if not registry.is_dir() or receipt.exists() or receipt.is_symlink():
        return False
    projects_path = registry / "projects.yaml"
    if not (projects_path.exists() or projects_path.is_symlink()):
        return False
    if not srcroot.is_absolute():
        raise ValueError("Source root must be absolute")
    runtime_source_repository._ordinary(srcroot)
    with _registry_publication_lock(root, registry), config_write_lock(registry / "repos.yaml"):
        if receipt.exists() or receipt.is_symlink():
            return False
        projects_doc, existing_projects, repos_doc, existing_repos = _read_migrated_state(registry)
        if not existing_projects:
            return False
        config_path = registry / "config.yaml"
        config_doc = (
            _load_existing_yaml(config_path)
            if (config_path.exists() or config_path.is_symlink())
            else {}
        )
        default, ambiguous = footprint_migration_receipt._select_default_project(
            projects_doc, existing_projects, existing_repos, config_doc,
        )
        if default is None:
            choices = ", ".join(ambiguous) if ambiguous else "none"
            raise ValueError(
                f"Migrated registry has ambiguous default project ({choices}) and no footprint.json; "
                "pass --repo to select the default harness"
            )
        prospective_projects = {**projects_doc, "projects": existing_projects}
        prospective_repos = {**repos_doc, "repos": existing_repos}
        _validate_prospective_anchors(registry, prospective_projects, prospective_repos)
        receipt_doc: dict[str, object] = {
            "schema": "copilot-extensions.suite-footprint",
            "version": 1,
            "root": str(root),
            "default_project": default,
            "srcroot": str(srcroot),
        }
        write_private(receipt, (json.dumps(receipt_doc) + "\n").encode("utf-8"))
        return True


def refresh_registrations(root: Path, srcroot: Path, repository: str | None) -> Path:
    reconcile_migrated_receipt(root, srcroot)
    default, anchors = registered_suite.registrations(root)
    rows = harness_state.repos_registry(
        strict=True, input_roots=harness_state.ProfileInputRoots(root / "registry", {}),
    ).get("repos", {})
    for name, anchor in anchors.items():
        if name == default and repository:
            # first_registration refreshed a remote request; a local request
            # explicitly selects the working checkout without a fetch.
            continue
        entry = rows.get(name)
        remote = entry.get("remote") if isinstance(entry, dict) else None
        if remote:
            if _is_other_host_remote(remote):
                _anchor(anchor)
                continue
            try:
                acquire_checkout(srcroot, anchor, repository_remote(remote)[1])
            except (DirtyCheckoutError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if name == default:
                    raise
                if isinstance(exc, DirtyCheckoutError):
                    print(
                        f"WARNING: skipping refresh of dirty secondary anchor {name}: {anchor}",
                        file=sys.stderr,
                    )
                elif isinstance(exc, subprocess.TimeoutExpired):
                    print(
                        f"WARNING: skipping refresh of secondary anchor {name} "
                        f"(timed out after {exc.timeout:g}s): {anchor}",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"WARNING: skipping refresh of secondary anchor {name} "
                        f"(git exited {exc.returncode}): {anchor}",
                        file=sys.stderr,
                    )
    return anchors[default]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--srcroot", type=Path, default=Path.home() / "src")
    parser.add_argument("--repo", default=os.environ.get("HARNESS_REPO"))
    args = parser.parse_args(argv)
    anchor = None
    if args.repo:
        anchor = first_registration(args.root, args.srcroot, args.repo)
    elif (args.root / "registry").exists():
        reconcile_migrated_receipt(args.root, args.srcroot)
        default, anchors = registered_suite.registrations(args.root)
        anchor = anchors[default]
    selection = runtime_source_repository.read(anchor, default_repository=source_config.DEFAULT_REPO)
    print(json.dumps(selection, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
