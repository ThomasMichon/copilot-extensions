"""Verified unchanged-application reuse fast path for suite and Manager updates.

Per ``directive-installers-never-block-on-existing-impl-match-20261229``,
matching an incumbent installation may ONLY select an optimized reuse path
(skipping redundant release download, lock compilation, snapshot emission, and
reinstall for verified healthy slots), and MUST NEVER block or veto an update
or self-update. Any mismatch, missing file, symlink, shallow-clone gap, or
incomplete health probe returns ``None`` so the caller runs the full isolated
preparation and installation path.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
from typing import Any

from .runtime_source import ResolvedSource, SourceAcquisitionError, _git

_HEX_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"[0-9][A-Za-z0-9._+-]*")
_DEV_SLOT_RE = re.compile(r"dev(?:-(?:[0-9a-f]{32}|[0-9a-f]{64}))?")
_DIST_SEP_RE = re.compile(r"[-_.]+")
_CMD_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SHARED_CHANGE_PREFIXES = ("libs/", "tools/")
_SHARED_CHANGE_FILES = frozenset({"pyproject.toml"})
# Non-project source directories embedded into standalone distributions by
# standalone_build.py / tools/standalone_consumers.py outside libs/ and tools/.
_COMPONENT_EXTRA_PREFIXES: Mapping[str, tuple[str, ...]] = {
    "worktree-manager": ("fleet-manager/src/fleet_manager/",),
    "pr-service": ("plugins/ai-attribution/scripts/",),
}
_MAX_JSON_BYTES = 4 << 20
_BRIDGE_ROOT_ENV = "AGENT_BRIDGE_INSTALL_DIR"
_LINUX_RETIREMENT_UNITS: Mapping[str, tuple[str, ...]] = {
    "agent-codespaces": ("agent-codespaces-owner.service",),
    "agent-bridge": ("agent-bridge.service",),
    "agent-dispatch": ("agent-dispatch.service", "agent-dispatch-supervisor.service"),
    "agent-vault": ("agent-vault.service",),
    "agent-index": ("agent-index.service", "agent-index-engine.service"),
}

IsCompleteFn = Callable[[Path, str, str], bool]
PublicationCurrentFn = Callable[[Path, dict[str, Any]], bool]


def current_marker_environment() -> dict[str, str]:
    """Return the PEP 508 marker environment matching ``_query_marker_environment``."""
    info = sys.implementation.version
    impl_ver = f"{info.major}.{info.minor}.{info.micro}"
    if info.releaselevel != "final":
        impl_ver += info.releaselevel[0] + str(info.serial)
    return {
        "implementation_name": sys.implementation.name,
        "implementation_version": impl_ver,
        "os_name": os.name,
        "platform_machine": platform.machine(),
        "platform_release": platform.release(),
        "platform_system": platform.system(),
        "platform_version": platform.version(),
        "python_full_version": platform.python_version(),
        "platform_python_implementation": platform.python_implementation(),
        "python_version": ".".join(platform.python_version_tuple()[:2]),
        "sys_platform": sys.platform,
    }


def _is_indirect(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _ordinary_file(path: Path, *, max_bytes: int = _MAX_JSON_BYTES) -> bytes | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > max_bytes
    ):
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
    except OSError:
        return None
    return data if len(data) <= max_bytes else None


def _strict_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key: {key}")
        out[key] = value
    return out


def _read_json(path: Path, *, max_bytes: int = _MAX_JSON_BYTES) -> dict[str, Any] | None:
    raw = _ordinary_file(path, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw, object_pairs_hook=_strict_pairs)
    except (UnicodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_selector(root: Path, filename: str) -> str | None:
    raw = _ordinary_file(root / filename, max_bytes=4096)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8-sig").strip()
    except UnicodeError:
        return None


def _normalize_dist(name: str) -> str:
    return _DIST_SEP_RE.sub("-", name).lower()


def _default_is_complete(app_root: Path, version: str, payload_hash: str) -> bool:
    from .self_install import _runtime_installer

    try:
        runtime = _runtime_installer().runtime
        return bool(runtime.is_complete(app_root, version, expect_hash=payload_hash))
    except Exception:
        return False


def _slot_launchers_ready(slot: Path, app_doc: Mapping[str, Any]) -> bool:
    """Verify platform-specific slot-local launchers exist and are executable on POSIX."""
    commands = app_doc.get("commands")
    if (
        not isinstance(commands, list)
        or not commands
        or any(not isinstance(cmd, str) or _CMD_NAME_RE.fullmatch(cmd) is None for cmd in commands)
    ):
        return False
    module_spec = app_doc.get("module")
    has_callable = isinstance(module_spec, str) and ":" in module_spec
    for cmd in commands:
        if os.name == "nt":
            for suffix in (".cmd", ".ps1", ".sh"):
                if not _ordinary_file(slot / f"{cmd}{suffix}", max_bytes=65536):
                    return False
        else:
            for name in (f"{cmd}.sh", cmd):
                if not _interpreter_ready(slot / name):
                    return False
        if has_callable and not _ordinary_file(slot / f"{cmd}.py", max_bytes=65536):
            return False
    return True


def _default_publication_current(slot: Path, app_doc: dict[str, Any]) -> bool:
    """Verify non-Manager slot-local and global published launchers are intact and current."""
    if not _slot_launchers_ready(slot, app_doc):
        return False
    try:
        import importlib
        from .self_install import _runtime_installer

        _runtime_installer()
        owner: Any
        try:
            from .runtime_application_inputs import provider_root

            owner = importlib.import_module("runtime_application_install")._load(
                provider_root() / "libs" / "installer-engine" / "runtime_application_install.py",
                "_manager_reuse_publication_owner",
            )
        except Exception:
            owner = importlib.import_module("runtime_application_install")
        replacements = owner._global_replacements(slot, app_doc, None)
        if not isinstance(replacements, dict) or not replacements:
            return False
        for target_path, expected_bytes in replacements.items():
            if not isinstance(expected_bytes, bytes):
                return False
            actual = _ordinary_file(Path(target_path), max_bytes=65536)
            if actual != expected_bytes:
                return False
        return True
    except Exception:
        return False


def _changed_paths_between(
    checkout: Path,
    source_commit: str,
    target_commit: str,
    *,
    deadline: float,
    environment: dict[str, str] | None,
    cache: dict[tuple[Path, str, str], frozenset[str] | None],
) -> frozenset[str] | None:
    key = (checkout, source_commit, target_commit)
    if key in cache:
        return cache[key]
    git_dir = checkout / ".git"
    if not git_dir.exists() or git_dir.is_symlink():
        cache[key] = None
        return None
    try:
        # Disable rename detection so moved files report their removed source path,
        # and use NUL delimiters (-z) so paths with spaces/quotes are never C-escaped.
        out = _git(
            checkout, "diff", "--no-renames", "-z", "--name-only", f"{source_commit}..{target_commit}",
            deadline=deadline, environment=environment,
        )
    except SourceAcquisitionError:
        cache[key] = None
        return None
    paths = frozenset(item.replace("\\", "/") for item in out.split("\0") if item)
    cache[key] = paths
    return paths


def _declared_python_project_dirs(
    checkout: Path,
    target_commit: str,
    *,
    deadline: float,
    environment: dict[str, str] | None,
    cache: dict[tuple[Path, str], dict[str, str]],
) -> dict[str, str]:
    key = (checkout, target_commit)
    if key in cache:
        return cache[key]
    from . import source_config

    result: dict[str, str] = {}
    try:
        text = _git(
            checkout, "show", f"{target_commit}:pyproject.toml",
            deadline=deadline, environment=environment,
        )
        data = source_config.tomllib.loads(text)
    except (SourceAcquisitionError, UnicodeError, ValueError):
        cache[key] = result
        return result
    if isinstance(data, dict):
        tool = data.get("tool")
        settings = tool.get("copilot-extensions") if isinstance(tool, dict) else None
        locations = settings.get("python-projects") if isinstance(settings, dict) else None
        if isinstance(locations, dict):
            for proj_name, rel_dir in locations.items():
                if isinstance(proj_name, str) and isinstance(rel_dir, str) and rel_dir.strip("/"):
                    result[_normalize_dist(proj_name)] = rel_dir.strip("/").replace("\\", "/")
    cache[key] = result
    return result


_TOOLS_NON_RUNTIME_PREFIXES = (
    "tools/promotion_unit_tests/",
    "tools/on_demand_tests/",
    "tools/tests/",
)


def _is_shared_runtime_change(rel: str) -> bool:
    """True when *rel* affects shared runtime/build inputs (excluding tools/ test-only files)."""
    if rel in _SHARED_CHANGE_FILES or rel.startswith("libs/"):
        return True
    if rel.startswith("tools/"):
        if any(rel.startswith(prefix) for prefix in _TOOLS_NON_RUNTIME_PREFIXES):
            return False
        leaf = rel.rsplit("/", 1)[-1]
        return not (leaf.startswith("test_") and leaf.endswith(".py"))
    return False


def _component_unchanged_across_commits(
    component: str,
    distributions: Mapping[str, Any],
    *,
    checkout: Path,
    source_commit: str,
    target_commit: str,
    deadline: float,
    environment: dict[str, str] | None,
    git_diff_cache: dict[tuple[Path, str, str], frozenset[str] | None],
    project_dirs_cache: dict[tuple[Path, str], dict[str, str]] | None = None,
) -> bool:
    changed = _changed_paths_between(
        checkout, source_commit, target_commit,
        deadline=deadline, environment=environment, cache=git_diff_cache,
    )
    if changed is None:
        return False
    if not changed:
        return True
    pdirs = _declared_python_project_dirs(
        checkout, target_commit,
        deadline=deadline, environment=environment,
        cache=project_dirs_cache if project_dirs_cache is not None else {},
    )
    affected_prefixes: list[str] = []
    norm_comp = _normalize_dist(component)
    affected_prefixes.extend(_COMPONENT_EXTRA_PREFIXES.get(norm_comp, ()))
    if component == "worktree-manager":
        affected_prefixes.append("worktree-manager/")
    elif norm_comp in pdirs:
        affected_prefixes.append(f"{pdirs[norm_comp]}/")
        if pdirs[norm_comp] == "services/pr":
            affected_prefixes.append("plugins/ai-attribution/scripts/")
    else:
        # Only cross-commit-reuse ordinary plugins/<component> packages; non-standard
        # standalone layouts conservatively require exact commit equality.
        try:
            listing = _git(
                checkout, "ls-tree", target_commit, "--", f"plugins/{component}/pyproject.toml",
                deadline=deadline, environment=environment,
            )
        except SourceAcquisitionError:
            return False
        if not listing.strip():
            return False
        affected_prefixes.append(f"plugins/{component}/")
    for dist_name in distributions:
        if isinstance(dist_name, str) and dist_name:
            norm = _normalize_dist(dist_name)
            if norm != norm_comp:
                affected_prefixes.append(f"plugins/{norm}/")
                affected_prefixes.append(f"{norm}/")
                if norm in pdirs:
                    affected_prefixes.append(f"{pdirs[norm]}/")
    for rel in changed:
        if _is_shared_runtime_change(rel) or any(rel.startswith(prefix) for prefix in affected_prefixes):
            return False
    return True


def _has_linux_systemd_unit(component: str, *, home: Path | None = None, platform_name: str | None = None) -> bool:
    """True on Linux when any retirement-eligible systemd user unit for *component* exists."""
    plat = sys.platform if platform_name is None else platform_name
    if not plat.startswith("linux"):
        return False
    units = _LINUX_RETIREMENT_UNITS.get(component)
    if not units:
        return False
    systemd_dir = (Path.home() if home is None else home) / ".config" / "systemd" / "user"
    try:
        if not os.path.lexists(systemd_dir):
            return False
        if _is_indirect(systemd_dir) or not systemd_dir.is_dir():
            return True
        for unit in units:
            if os.path.lexists(systemd_dir / unit):
                return True
        for child in systemd_dir.iterdir():
            if child.name.endswith(".wants") and child.is_dir():
                for unit in units:
                    if os.path.lexists(child / unit):
                        return True
    except OSError:
        return True
    return False


def _interpreter_ready(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size <= 0
    ):
        return False
    if os.name != "nt":
        return bool(info.st_mode & 0o111) and os.access(path, os.X_OK)
    return True


def _installed_module_present(venv_dir: Path, module_spec: object) -> bool:
    if not isinstance(module_spec, str) or not module_spec:
        return False
    module_path = module_spec.partition(":")[0]
    parts = module_path.split(".")
    if not parts or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in parts):
        return False
    site_dirs: list[Path] = []
    if os.name == "nt":
        sp = venv_dir / "Lib" / "site-packages"
        if not _is_indirect(venv_dir / "Lib") and not _is_indirect(sp) and sp.is_dir():
            site_dirs.append(sp)
    else:
        lib_dir = venv_dir / "lib"
        if not _is_indirect(lib_dir) and lib_dir.is_dir():
            try:
                for child in sorted(lib_dir.iterdir()):
                    if child.name.startswith("python") and not _is_indirect(child) and child.is_dir():
                        sp = child / "site-packages"
                        if not _is_indirect(sp) and sp.is_dir():
                            site_dirs.append(sp)
            except OSError:
                return False
    for sp in site_dirs:
        cur = sp
        parents_ok = True
        for pkg in parts[:-1]:
            cur = cur / pkg
            if (
                _is_indirect(cur)
                or not cur.is_dir()
                or _ordinary_file(cur / "__init__.py", max_bytes=1 << 20) is None
            ):
                parents_ok = False
                break
        if not parents_ok:
            continue
        leaf = parts[-1]
        if _ordinary_file(cur / f"{leaf}.py", max_bytes=1 << 20) is not None:
            return True
        leaf_dir = cur / leaf
        if (
            not _is_indirect(leaf_dir)
            and leaf_dir.is_dir()
            and _ordinary_file(leaf_dir / "__init__.py", max_bytes=1 << 20) is not None
        ):
            return True
    return False


def installed_slot_if_reusable(
    app_root: Path,
    component: str,
    *,
    resolved: ResolvedSource,
    expected_extras: Sequence[str] = (),
    marker_env: Mapping[str, str] | None = None,
    deadline: float,
    environment: dict[str, str] | None = None,
    git_diff_cache: dict[tuple[Path, str, str], frozenset[str] | None] | None = None,
    project_dirs_cache: dict[tuple[Path, str], dict[str, str]] | None = None,
    is_complete_fn: IsCompleteFn | None = None,
    publication_current_fn: PublicationCurrentFn | None = None,
) -> str | None:
    """Return the selected installed slot version iff verified healthy and unchanged for *resolved*."""
    if _has_linux_systemd_unit(component):
        return None
    if _is_indirect(app_root) or not app_root.is_dir():
        return None
    # Conservatively fall back to full preparation whenever custom provider-roots
    # selection metadata exists so canonical provider-root comparison always runs.
    if os.path.lexists(app_root / "runtime-provider-roots.json"):
        return None
    selected = _read_selector(app_root, "current-version")
    if (
        not selected
        or _DEV_SLOT_RE.fullmatch(selected) is not None
        or _VERSION_RE.fullmatch(selected) is None
        or _read_selector(app_root, "last-known-good") != selected
    ):
        return None
    versions_dir = app_root / "versions"
    slot = versions_dir / selected
    if _is_indirect(versions_dir) or _is_indirect(slot) or not slot.is_dir():
        return None
    try:
        if not slot.resolve().is_relative_to(versions_dir.resolve()):
            return None
    except OSError:
        return None

    venv_dir = slot / ".venv"
    python_rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    python_bin = venv_dir / python_rel
    if (
        _ordinary_file(slot / "uv.lock") is None
        or _ordinary_file(slot / "pyproject.toml", max_bytes=1 << 20) is None
        or _is_indirect(venv_dir)
        or _ordinary_file(venv_dir / "pyvenv.cfg", max_bytes=65536) is None
        or _is_indirect(python_bin.parent)
        or not _interpreter_ready(python_bin)
    ):
        return None

    # Normal Manager installs complete via versioned_runtime.mark_complete without
    # emitting install-success.json; non-Manager applications always publish it.
    if component != "worktree-manager":
        success_doc = _read_json(slot / "install-success.json", max_bytes=65536)
        if success_doc != {"state": "installed", "version": selected}:
            return None

    runtime_src = _read_json(slot / "runtime-source.json", max_bytes=65536)
    if (
        runtime_src is None
        or runtime_src.get("schema") != "copilot-extensions.runtime-source"
        or runtime_src.get("version") != 1
        or runtime_src.get("plugin") != component
    ):
        return None
    source_commit = runtime_src.get("source_commit")
    source_tree = runtime_src.get("source_tree")
    if (
        not isinstance(source_commit, str) or _HEX_SHA.fullmatch(source_commit) is None
        or not isinstance(source_tree, str) or _HEX_SHA.fullmatch(source_tree) is None
    ):
        return None

    app_doc = _read_json(slot / "application.json")
    if app_doc is None or app_doc.get("name") != component:
        return None
    if component == "agent-bridge" and (
        app_doc.get("root_environment") != _BRIDGE_ROOT_ENV
        or app_doc.get("setup") != []
        or app_doc.get("start") != ["__source-start"]
    ):
        return None
    if not _slot_launchers_ready(slot, app_doc):
        return None
    if not _installed_module_present(venv_dir, app_doc.get("module")):
        return None
    construction = app_doc.get("construction")
    if not isinstance(construction, dict):
        return None
    payload_hash = construction.get("payload_hash")
    if not isinstance(payload_hash, str) or _SHA256.fullmatch(payload_hash) is None:
        return None
    installed_extras = construction.get("extras")
    if (
        not isinstance(installed_extras, list)
        or not all(isinstance(item, str) for item in installed_extras)
        or sorted(installed_extras) != sorted(expected_extras)
    ):
        return None
    wheel_inputs = construction.get("wheel_inputs")
    if not isinstance(wheel_inputs, dict):
        return None
    binding = wheel_inputs.get("binding")
    distributions = wheel_inputs.get("distributions")
    if not isinstance(binding, dict) or not isinstance(distributions, dict) or not distributions:
        return None
    target = binding.get("target")
    if not isinstance(target, dict):
        return None
    expected_env = dict(current_marker_environment() if marker_env is None else marker_env)
    if target.get("environment") != expected_env:
        return None

    if source_commit == resolved.commit:
        if source_tree != resolved.tree:
            return None
    else:
        cache = git_diff_cache if git_diff_cache is not None else {}
        if not _component_unchanged_across_commits(
            component, distributions,
            checkout=resolved.checkout, source_commit=source_commit, target_commit=resolved.commit,
            deadline=deadline, environment=environment, git_diff_cache=cache,
            project_dirs_cache=project_dirs_cache,
        ):
            return None

    checker = _default_is_complete if is_complete_fn is None else is_complete_fn
    if not checker(app_root, selected, payload_hash):
        return None
    if component != "worktree-manager":
        pub_checker = _default_publication_current if publication_current_fn is None else publication_current_fn
        if not pub_checker(slot, app_doc):
            return None
    return selected


@dataclass(frozen=True)
class BridgeReconcileResult:
    returncode: int
    detail: str | None = None


def reconcile_reused_bridge(
    slot: Path,
    *,
    environment: Mapping[str, str] | None = None,
    timeout: float | None = None,
    heartbeat_interval_s: float = 15.0,
) -> BridgeReconcileResult:
    """Reconcile serving state for a verified reused ``agent-bridge`` slot via ``__source-start``."""
    from .runtime_source_prepare import _preparation_heartbeat

    if _is_indirect(slot) or not slot.is_dir() or slot.parent.name != "versions":
        return BridgeReconcileResult(1, "invalid agent-bridge slot directory")
    app_root = slot.parent.parent
    if _is_indirect(app_root) or not app_root.is_dir() or _is_indirect(slot.parent):
        return BridgeReconcileResult(1, "invalid agent-bridge application root")
    if (
        _read_selector(app_root, "current-version") != slot.name
        or _read_selector(app_root, "last-known-good") != slot.name
    ):
        return BridgeReconcileResult(1, "selected agent-bridge slot changed before reconciliation")
    app_doc = _read_json(slot / "application.json")
    if (
        app_doc is None
        or app_doc.get("name") != "agent-bridge"
        or app_doc.get("root_environment") != _BRIDGE_ROOT_ENV
        or app_doc.get("setup") != []
        or app_doc.get("start") != ["__source-start"]
    ):
        return BridgeReconcileResult(1, "agent-bridge application declaration mismatch")
    module_spec = app_doc.get("module")
    if not isinstance(module_spec, str) or not module_spec:
        return BridgeReconcileResult(1, "missing agent-bridge module declaration")
    venv_dir = slot / ".venv"
    python_rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    python_bin = venv_dir / python_rel
    if _is_indirect(venv_dir) or _is_indirect(python_bin.parent) or not _interpreter_ready(python_bin):
        return BridgeReconcileResult(1, "agent-bridge slot interpreter unavailable")
    if ":" in module_spec:
        entry = slot / "agent-bridge.py"
        if not _ordinary_file(entry, max_bytes=65536):
            return BridgeReconcileResult(1, "agent-bridge slot launcher script missing")
        target = [str(entry)]
    else:
        target = ["-m", module_spec]
    effective_timeout = 180.0
    if timeout is not None:
        effective_timeout = timeout
    else:
        declared = app_doc.get("callback_timeout_seconds")
        if isinstance(declared, dict):
            raw_start = declared.get("start")
            if (
                isinstance(raw_start, (int, float))
                and not isinstance(raw_start, bool)
                and math.isfinite(raw_start)
                and 0 < raw_start <= 3600
            ):
                effective_timeout = float(raw_start)
    child_env = dict(os.environ if environment is None else environment)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        child_env.pop(key, None)
    child_env[_BRIDGE_ROOT_ENV] = str(app_root)
    child_env["PYTHONUTF8"] = "1"
    argv = [str(python_bin), "-I", "-B", "-X", "utf8", *target, "__source-start"]
    kwargs: dict[str, Any] = {
        "cwd": slot.anchor if os.name == "nt" else str(slot),
        "env": child_env,
        "stdin": subprocess.DEVNULL,
        "timeout": effective_timeout,
        "check": False,
    }
    if os.name == "nt":
        from agent_procutil import no_window_kwargs

        kwargs.update(no_window_kwargs())
    try:
        with _preparation_heartbeat("reconcile-reused-bridge", interval_s=heartbeat_interval_s):
            completed = subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        return BridgeReconcileResult(1, f"timed out after {effective_timeout:.0f}s: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:
        return BridgeReconcileResult(1, f"launch failed: {exc}")
    code = int(completed.returncode)
    return BridgeReconcileResult(code, None if code == 0 else f"exited {code}")


def parse_reuse_exclusions(arguments: Sequence[str]) -> tuple[bool, frozenset[str]]:
    """Return ``(reuse_allowed, forced_components)`` from forwarded update CLI arguments.

    Any unrecognized flag or positional token disables reuse so the normal
    preparation and engine CLI validation paths reject invalid arguments.
    """
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--auto", action="store_true")
    parser.add_argument("--no-anchor-sync", action="store_true")
    parser.add_argument("--no-prune-pivots", action="store_true")
    parser.add_argument("--no-manager", action="store_true")
    parser.add_argument("--no-project-controller", action="store_true")
    parser.add_argument("--skip-modules", nargs="*")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--recreate-venv", action="store_true")
    parser.add_argument("--repair-engine", nargs="?")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target")
    parser.add_argument("--phase")
    parser.add_argument("--plugin", action="append")
    parser.add_argument("--force-runtime", action="append")
    try:
        opts, unknown = parser.parse_known_args(list(arguments))
    except argparse.ArgumentError:
        return False, frozenset()
    if (
        unknown
        or opts.force
        or opts.recreate_venv
        or opts.repair_engine is not None
        or opts.dry_run
        or opts.target is not None
        or opts.phase is not None
        or opts.plugin
    ):
        return False, frozenset()
    forced = frozenset(name for name in (opts.force_runtime or ()) if isinstance(name, str) and name)
    return True, forced


def find_reusable_applications(
    apps_root: Path,
    components: Sequence[str],
    *,
    resolved: ResolvedSource,
    extras: Mapping[str, Sequence[str]],
    forced_components: frozenset[str] = frozenset(),
    deadline: float,
    environment: dict[str, str] | None = None,
    marker_env: Mapping[str, str] | None = None,
    is_complete_fn: IsCompleteFn | None = None,
    publication_current_fn: PublicationCurrentFn | None = None,
) -> dict[str, str]:
    """Return ``{component: slot_version}`` for every component verified healthy and unchanged."""
    env_snapshot = current_marker_environment() if marker_env is None else marker_env
    diff_cache: dict[tuple[Path, str, str], frozenset[str] | None] = {}
    project_dirs_cache: dict[tuple[Path, str], dict[str, str]] = {}
    reusable: dict[str, str] = {}
    for component in components:
        if component in forced_components:
            continue
        slot = installed_slot_if_reusable(
            apps_root / component,
            component,
            resolved=resolved,
            expected_extras=extras.get(component, ()),
            marker_env=env_snapshot,
            deadline=deadline,
            environment=environment,
            git_diff_cache=diff_cache,
            project_dirs_cache=project_dirs_cache,
            is_complete_fn=is_complete_fn,
            publication_current_fn=publication_current_fn,
        )
        if slot is not None:
            reusable[component] = slot
    return reusable


def append_skip_modules(arguments: Sequence[str], skip_names: Sequence[str]) -> list[str]:
    """Merge *skip_names* into the final effective ``--skip-modules`` flag."""
    if not skip_names:
        return list(arguments)
    out = list(arguments)
    last_idx: int | None = None
    last_eq = False
    for idx, token in enumerate(out):
        if token == "--skip-modules":
            last_idx = idx
            last_eq = False
        elif token.startswith("--skip-modules="):
            last_idx = idx
            last_eq = True
    if last_idx is None:
        return [*out, "--skip-modules", *skip_names]
    if last_eq:
        val = out[last_idx].partition("=")[2]
        if not val:
            return out
        extras = [name for name in skip_names if name != val]
        return [*out[:last_idx], "--skip-modules", val, *extras, *out[last_idx + 1:]]
    end = last_idx + 1
    while end < len(out) and not out[end].startswith("-"):
        end += 1
    if end == last_idx + 1:
        # Bare --skip-modules already skips all non-engine modules.
        return out
    existing = set(out[last_idx + 1:end])
    extras = [name for name in skip_names if name not in existing]
    return [*out[:end], *extras, *out[end:]]
