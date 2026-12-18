"""Local dependency closure staging, overlapping-tree reuse, and governed wheel/source installs."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from ._dual_layout_fs import (
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_SUFFIXES,
    check_ordinary_path,
    copy_ordinary_tree,
    hash_ordinary_tree,
    is_link_or_reparse_point,
)
from ._dual_layout_wheels import (
    LocalWheelInfo,
    collect_projects_and_validate_graph,
    inspect_local_wheels,
    restore_preserved_requires_dist,
    rewrite_manifests_for_closed_wheels,
    target_marker_env,
    venv_site_packages,
    verify_installed_wheel_graph,
)
from .runtime_identity import running_payload_dir, runtime_scripts

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def clean_subprocess_env() -> dict[str, str]:
    clean_env = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
    }
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONUTF8"] = "1"
    return clean_env


def _walk_relative_ordinary(base: Path, raw_path: str, *, boundary: Path) -> Path | None:
    """Resolve ``base / raw_path`` step-by-step refusing symlinks/reparse points and boundary escape."""
    if not raw_path or Path(raw_path).is_absolute():
        return None
    boundary_r = boundary.resolve()
    current = base.resolve()
    for part in Path(raw_path).parts:
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
        else:
            current = current / part
        if is_link_or_reparse_point(current):
            raise ValueError(f"Local uv.sources path traverses a link or reparse point: {current}")
        resolved = current.resolve()
        if resolved != boundary_r and boundary_r not in resolved.parents:
            return None
    return current


def _discover_inherited_uv_config(
    package_dir: Path, *, boundary: Path,
) -> tuple[str, Path] | None:
    """Return ``(rel_posix_from_boundary, resolved_path)`` for an inherited ancestor UV config.

    Mirrors ``installer_dependency_config.config_inputs()``: walks upward from
    ``package_dir`` to ``boundary`` (inclusive) stopping at the first ``uv.toml``
    or ``pyproject.toml`` containing ``[tool.uv]``. Returns ``None`` when
    ``package_dir`` itself owns the nearest config (already copied with the app)
    or when no ancestor config exists within ``boundary``.
    """
    pkg_resolved = package_dir.resolve()
    boundary_resolved = boundary.resolve()
    if pkg_resolved == boundary_resolved or boundary_resolved not in pkg_resolved.parents:
        return None
    current = pkg_resolved
    while True:
        uv_toml = current / "uv.toml"
        if uv_toml.exists() or is_link_or_reparse_point(uv_toml):
            check_ordinary_path(uv_toml, root=boundary_resolved)
            if uv_toml.is_file():
                if current == pkg_resolved:
                    return None
                resolved = uv_toml.resolve()
                return resolved.relative_to(boundary_resolved).as_posix(), resolved
        manifest = current / "pyproject.toml"
        if manifest.exists() or is_link_or_reparse_point(manifest):
            check_ordinary_path(manifest, root=boundary_resolved)
            if manifest.is_file():
                data: dict[str, Any] = tomllib.loads(manifest.read_text(encoding="utf-8"))
                tool = data.get("tool")
                if isinstance(tool, dict) and "uv" in tool:
                    if current == pkg_resolved:
                        return None
                    resolved = manifest.resolve()
                    return resolved.relative_to(boundary_resolved).as_posix(), resolved
        if current == boundary_resolved:
            break
        current = current.parent
    return None


def collect_local_dependency_closure(
    package_dir: Path, *, boundary: Path,
) -> tuple[tuple[str, Path], ...]:
    """Discover external local ``[tool.uv.sources]`` dependencies and inherited UV config under ``boundary``.

    Returns canonically sorted ``(rel_posix_from_boundary, resolved_path)`` pairs
    for local package directories, wheels, and inherited ancestor UV configuration
    files outside ``package_dir`` itself.
    """
    pkg_resolved = package_dir.resolve()
    boundary_resolved = boundary.resolve()
    queue: list[Path] = [pkg_resolved]
    visited: set[Path] = {pkg_resolved}
    external: dict[str, Path] = {}

    inherited_cfg = _discover_inherited_uv_config(pkg_resolved, boundary=boundary_resolved)
    if inherited_cfg is not None:
        cfg_rel, cfg_path = inherited_cfg
        external[cfg_rel] = cfg_path

    while queue:
        current = queue.pop(0)
        pyproject = current / "pyproject.toml"
        if not pyproject.is_file() or is_link_or_reparse_point(pyproject):
            continue
        data: dict[str, Any] = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        if not isinstance(sources, dict):
            continue
        for raw_decl in sources.values():
            entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                cand = _walk_relative_ordinary(current, raw_path, boundary=boundary_resolved)
                if cand is None or not cand.exists():
                    continue
                cand_resolved = cand.resolve()
                if cand_resolved in visited:
                    continue
                is_whl = cand.is_file() and cand.suffix == ".whl"
                is_pkg = cand.is_dir() and (cand / "pyproject.toml").is_file()
                if not is_whl and not is_pkg:
                    continue
                visited.add(cand_resolved)
                if is_pkg:
                    queue.append(cand_resolved)
                is_ignored_in_pkg = (
                    pkg_resolved in cand_resolved.parents
                    and any(
                        part in DEFAULT_IGNORE_DIRS or part.endswith(".egg-info")
                        for part in cand_resolved.relative_to(pkg_resolved).parts
                    )
                )
                if (
                    is_whl
                    or is_ignored_in_pkg
                    or (cand_resolved != pkg_resolved and pkg_resolved not in cand_resolved.parents)
                ):
                    rel_key = cand_resolved.relative_to(boundary_resolved).as_posix()
                    external[rel_key] = cand_resolved

    return tuple(sorted(external.items(), key=lambda item: item[0]))


def stage_local_dependencies(
    staging_dir: Path,
    external_deps: tuple[tuple[str, Path], ...],
) -> tuple[tuple[str, Path], ...]:
    """Copy admitted external local dependencies and inherited config into ``staging_dir/.local-deps``.

    Wheels are placed inside uniquely named subdirectories (``w<index>/<wheel.name>``)
    so their PEP 427 basenames remain intact.
    """
    if not external_deps:
        return ()
    local_deps_dir = staging_dir / ".local-deps"
    local_deps_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[str, Path]] = []
    for index, (rel_key, dep_path) in enumerate(sorted(external_deps, key=lambda item: item[0])):
        check_ordinary_path(dep_path)
        if dep_path.is_file() and dep_path.suffix == ".whl":
            staged_whl = local_deps_dir / f"w{index}" / dep_path.name
            staged_whl.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dep_path, staged_whl)
            staged.append((rel_key, staged_whl))
        elif dep_path.is_file():
            staged_file = local_deps_dir / f"f{index}" / dep_path.name
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dep_path, staged_file)
            staged.append((rel_key, staged_file))
        elif dep_path.is_dir():
            staged_dir = local_deps_dir / f"d{index}-{dep_path.name}"
            copy_ordinary_tree(dep_path, staged_dir)
            staged.append((rel_key, staged_dir))
    return tuple(staged)


def collect_local_install_targets(staging_dir: Path, source: object) -> list[Path]:
    """Discover local ``[tool.uv.sources]`` dependency packages/wheels for non-editable installation."""
    orig_root = getattr(source, "path", None)
    source_root = getattr(source, "source_root", None)
    orig_path = orig_root if isinstance(orig_root, Path) else staging_dir
    boundary = source_root if isinstance(source_root, Path) else orig_path

    queue: list[tuple[Path, Path]] = [(staging_dir, orig_path)]
    visited_staged: set[Path] = {staging_dir.resolve()}
    visited_orig: set[Path] = {orig_path.resolve()}
    targets: list[Path] = []
    local_deps_dir = staging_dir / ".local-deps"

    while queue:
        cur_staged, cur_orig = queue.pop(0)
        pyproject = cur_staged / "pyproject.toml"
        if not pyproject.is_file() or is_link_or_reparse_point(pyproject):
            continue
        data: dict[str, Any] = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        if not isinstance(sources, dict):
            continue
        for raw_decl in sources.values():
            entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                staged_cand = _walk_relative_ordinary(cur_staged, raw_path, boundary=staging_dir)
                if staged_cand is not None and staged_cand.exists():
                    staged_r = staged_cand.resolve()
                    if staged_r in visited_staged:
                        continue
                    if staged_cand.is_file() and staged_cand.suffix == ".whl":
                        visited_staged.add(staged_r)
                        targets.append(staged_cand)
                        continue
                    if staged_cand.is_dir() and (staged_cand / "pyproject.toml").is_file():
                        visited_staged.add(staged_r)
                        targets.append(staged_cand)
                        queue.append((staged_cand, cur_orig / raw_path))
                        continue
                if cur_orig != cur_staged:
                    orig_cand = _walk_relative_ordinary(cur_orig, raw_path, boundary=boundary)
                    if orig_cand is None or not orig_cand.exists():
                        continue
                    orig_r = orig_cand.resolve()
                    if orig_r in visited_orig:
                        continue
                    visited_orig.add(orig_r)
                    local_deps_dir.mkdir(parents=True, exist_ok=True)
                    if orig_cand.is_file() and orig_cand.suffix == ".whl":
                        copied_whl = local_deps_dir / f"w{len(targets)}" / orig_cand.name
                        copied_whl.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(orig_cand, copied_whl)
                        targets.append(copied_whl)
                    elif orig_cand.is_dir() and (orig_cand / "pyproject.toml").is_file():
                        copied_dir = local_deps_dir / f"d{len(targets)}-{orig_cand.name}"
                        copy_ordinary_tree(orig_cand, copied_dir)
                        visited_staged.add(copied_dir.resolve())
                        targets.append(copied_dir)
                        queue.append((copied_dir, orig_cand))
    return targets


_MODULE_LOAD_LOCK = threading.RLock()


def load_runtime_script_module(script_name: str, mod_name: str) -> Any:
    """Load a governed runtime script module from ``runtime_scripts``."""
    scripts_dir = runtime_scripts(Path(__file__).resolve().parent, running_payload_dir)
    script_path = scripts_dir / script_name
    if not script_path.is_file():
        raise RuntimeError(f"Governed runtime script is unavailable: {script_path}")
    with _MODULE_LOAD_LOCK:
        existing = sys.modules.get(mod_name)
        existing_file = getattr(existing, "__file__", None)
        if existing is not None and isinstance(existing_file, str):
            if Path(existing_file).resolve() == script_path.resolve():
                return existing
        spec = importlib.util.spec_from_file_location(mod_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load runtime script from {script_path}")
        module = importlib.util.module_from_spec(spec)
        previous = sys.modules.get(mod_name)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if sys.modules.get(mod_name) is module:
                if previous is None:
                    sys.modules.pop(mod_name, None)
                else:
                    sys.modules[mod_name] = previous
            raise
        return module


def load_installer_dependency_policy() -> Any:
    """Load the governed ``installer_dependency_policy`` module from runtime scripts."""
    load_runtime_script_module("installer_dependency_config.py", "installer_dependency_config")
    return load_runtime_script_module(
        "installer_dependency_policy.py", "installer_dependency_policy",
    )


def _load_wheel_modules() -> tuple[Any, Any]:
    load_installer_dependency_policy()
    wheel_inputs = load_runtime_script_module("installer_wheel_inputs.py", "installer_wheel_inputs")
    wheel_snapshot = load_runtime_script_module("installer_wheel_snapshot.py", "installer_wheel_snapshot")
    return wheel_inputs, wheel_snapshot


def load_versioned_runtime_leases() -> Any:
    """Load the governed ``versioned_runtime_leases`` module from runtime scripts."""
    return load_runtime_script_module(
        "versioned_runtime_leases.py", "_dual_layout_versioned_runtime_leases",
    )


def load_versioned_runtime() -> Any:
    """Load the governed ``versioned_runtime`` module from runtime scripts."""
    return load_runtime_script_module(
        "versioned_runtime.py", "_dual_layout_versioned_runtime",
    )


def protected_versioned_runtime_slots(runtime_root: Path, *, vr: Any) -> set[str]:
    """Return lowercase protected slots from references, selectors, and strict ``dev-claim.json``."""
    claim_path = vr.dev_claim_path(runtime_root)
    if claim_path.exists() or is_link_or_reparse_point(claim_path):
        check_ordinary_path(claim_path, root=runtime_root)
        if not claim_path.is_file():
            raise ValueError(f"dev-claim.json is not an ordinary file: {claim_path}")
    protected: set[str] = vr._leases.gc_protected_versions(
        runtime_root,
        keep=None,
        protect_pids=False,
        link_name=vr.CURRENT_LINK,
        selectors=(vr.CURRENT_VERSION_FILE, vr.LAST_KNOWN_GOOD_FILE),
        current_version=vr.current_version,
        dev_claim=vr.read_dev_claim,
        dev_version=vr.DEV_VERSION,
        live_versions=lambda _r: set(),
        running=lambda _r: set(),
        versions=vr.list_versions,
    )
    return protected


def _discover_in_tree_sources(
    ctx_primary: Path,
    ctx_local_dirs: list[Path],
    ctx_local_wheels: list[Path],
    *,
    build_root: Path,
) -> None:
    """Discover local wheel and package sources inside ``ctx_primary`` and already-staged dirs."""
    queue: list[Path] = [ctx_primary, *ctx_local_dirs]
    seen_dirs: set[Path] = {path.resolve() for path in queue}
    seen_wheels: set[Path] = {path.resolve() for path in ctx_local_wheels}
    while queue:
        cur_dir = queue.pop(0)
        pyproject = cur_dir / "pyproject.toml"
        if not pyproject.is_file() or is_link_or_reparse_point(pyproject):
            continue
        data: dict[str, Any] = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        if not isinstance(sources, dict):
            continue
        for raw_decl in sources.values():
            entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                cand = _walk_relative_ordinary(cur_dir, raw_path, boundary=build_root)
                if cand is None or not cand.exists():
                    continue
                cand_r = cand.resolve()
                if cand.is_file() and cand.suffix == ".whl":
                    if cand_r not in seen_wheels:
                        seen_wheels.add(cand_r)
                        ctx_local_wheels.append(cand)
                elif cand.is_dir() and (cand / "pyproject.toml").is_file():
                    if cand_r not in seen_dirs:
                        seen_dirs.add(cand_r)
                        ctx_local_dirs.append(cand)
                        queue.append(cand)


def _materialize_build_closure(
    build_root: Path,
    ctx_primary: Path,
    staged_closure: tuple[tuple[str, Path], ...],
) -> tuple[list[Path], list[Path]]:
    """Copy staged closure into ``build_root``, reusing verified overlapping descendants."""
    copied_dirs: list[Path] = [ctx_primary.resolve()]
    ctx_local_dirs: list[Path] = []
    ctx_local_wheels: list[Path] = []
    ordered = sorted(staged_closure, key=lambda item: (len(Path(item[0]).parts), item[0]))
    for rel_key, staged_dep in ordered:
        ctx_dep = build_root / rel_key
        check_ordinary_path(ctx_dep, root=build_root)
        if staged_dep.is_dir():
            if ctx_dep.exists() or is_link_or_reparse_point(ctx_dep):
                check_ordinary_path(ctx_dep, root=build_root)
                ctx_resolved = ctx_dep.resolve()
                if not ctx_dep.is_dir() or not any(parent in ctx_resolved.parents for parent in copied_dirs):
                    raise RuntimeError(f"Unexpected build-context collision for local dependency: {rel_key!r}")
                if hash_ordinary_tree(ctx_dep) != hash_ordinary_tree(staged_dep):
                    raise RuntimeError(
                        f"Overlapping local dependency {rel_key!r} drifted from frozen staged input"
                    )
            else:
                ctx_dep.parent.mkdir(parents=True, exist_ok=True)
                copy_ordinary_tree(staged_dep, ctx_dep)
                copied_dirs.append(ctx_dep.resolve())
            ctx_local_dirs.append(ctx_dep)
        elif staged_dep.is_file():
            if ctx_dep.exists() or is_link_or_reparse_point(ctx_dep):
                check_ordinary_path(ctx_dep, root=build_root)
                ctx_resolved = ctx_dep.resolve()
                if not ctx_dep.is_file() or not any(parent in ctx_resolved.parents for parent in copied_dirs):
                    raise RuntimeError(f"Unexpected build-context collision for local artifact: {rel_key!r}")
                if hashlib.sha256(ctx_dep.read_bytes()).digest() != hashlib.sha256(staged_dep.read_bytes()).digest():
                    raise RuntimeError(
                        f"Overlapping local artifact {rel_key!r} drifted from frozen staged input"
                    )
            else:
                ctx_dep.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staged_dep, ctx_dep)
            if ctx_dep.suffix == ".whl":
                ctx_local_wheels.append(ctx_dep)
    return ctx_local_dirs, ctx_local_wheels


def _install_closed_wheels(
    uv: str,
    venv_python: Path,
    archives: dict[str, Path],
    expected: dict[str, str],
    *,
    env: dict[str, str],
    policy: Any,
    deadline: float,
) -> None:
    _, wheel_snapshot = _load_wheel_modules()
    with wheel_snapshot.retain_wheel_inputs(
        archives,
        expected,
        max_wheels=max(len(archives), 1),
        max_archive_bytes=64 << 20,
        max_total_bytes=256 << 20,
        max_snapshot_bytes=256 << 20,
        deadline=deadline,
    ) as snapshot:
        with policy.retain_closed_wheel_install(
            uv, snapshot, python=venv_python.resolve(), env=env,
        ) as wheel_tx:
            wheel_res = subprocess.run(
                list(wheel_tx.argv),
                env=wheel_tx.environment,
                cwd=wheel_tx.cwd,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
                **no_window_kwargs(),
            )
            if wheel_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to install closed local wheel(s) into slot venv: "
                    f"{(wheel_res.stderr or wheel_res.stdout).strip()}"
                )


def _run_governed_build_install(
    uv: str,
    venv_python: Path,
    build_root: Path,
    ctx_primary: Path,
    ctx_local_dirs: list[Path],
    ctx_local_wheels: list[Path],
    *,
    extra_flags: list[str],
    env: dict[str, str],
    policy: Any,
) -> None:
    deadline = time.monotonic() + 300.0
    archives: dict[str, Path] = {}
    expected: dict[str, str] = {}
    active_wheel_infos: dict[str, LocalWheelInfo] = {}
    unclosed_reqs: list[str] = []
    omitted_requires: dict[str, list[str]] = {}
    project_requested_extras: dict[str, set[str]] = {}
    wheel_requested_extras: dict[str, set[str]] = {}
    target_env = target_marker_env()
    project_dist_by_path: dict[Path, str] = {}
    active_dir_paths: list[Path] = []

    if ctx_local_dirs or ctx_local_wheels:
        wheel_info_by_path: dict[Path, LocalWheelInfo] = {}
        if ctx_local_wheels:
            wheel_inputs, _ = _load_wheel_modules()
            wheel_info_by_path = inspect_local_wheels(
                ctx_local_wheels, wheel_inputs=wheel_inputs, deadline=deadline,
            )
        graph = collect_projects_and_validate_graph(
            [ctx_primary, *ctx_local_dirs],
            wheel_info_by_path,
            build_root=build_root,
            target_env=target_env,
        )
        active_dir_paths = list(graph.active_dir_paths)
        active_wheel_infos = graph.active_wheel_infos
        unclosed_reqs = list(graph.unclosed_reqs)
        project_requested_extras = graph.project_requested_extras
        wheel_requested_extras = graph.wheel_requested_extras
        project_dist_by_path = {
            proj.path.resolve(): proj.dist_name for proj in graph.active_projects
        }
        if wheel_info_by_path:
            omitted_requires = rewrite_manifests_for_closed_wheels(
                [ctx_primary, *ctx_local_dirs],
                wheel_info_by_path,
                active_wheels=set(active_wheel_infos),
                active_project_paths=set(project_dist_by_path),
                target_env=target_env,
                build_root=build_root,
                policy=policy,
            )
            for info in active_wheel_infos.values():
                if info.path.name in archives:
                    raise RuntimeError(f"Duplicate active local wheel filename in closure: {info.path.name}")
                archives[info.path.name] = info.path
                expected[info.path.name] = info.digest

    trusted_roots = tuple(sorted({
        ctx_primary.resolve(),
        *(dep.resolve() for dep in ctx_local_dirs),
    }))
    dir_specs: list[str] = []
    for dep in active_dir_paths:
        dep_dist = project_dist_by_path.get(dep.resolve(), "")
        dep_extras = sorted(project_requested_extras.get(dep_dist, ()))
        dir_specs.append(f"{dep}[{','.join(dep_extras)}]" if dep_extras else str(dep))
    primary_dist = project_dist_by_path.get(ctx_primary.resolve(), "")
    primary_extras = sorted(project_requested_extras.get(primary_dist, ()))
    primary_spec = f"{ctx_primary}[{','.join(primary_extras)}]" if primary_extras else str(ctx_primary)

    args = [
        "--python", str(venv_python),
        "--link-mode", "copy",
        *extra_flags,
        *unclosed_reqs,
        *dir_specs,
        primary_spec,
    ]
    result = policy.run_uv_install(
        uv,
        args,
        env=env,
        cwd=ctx_primary,
        trusted_source_roots=trusted_roots,
        non_editable=True,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to install runtime dependencies into slot venv: "
            f"{(result.stderr or result.stdout).strip()}"
        )
    if archives:
        _install_closed_wheels(
            uv, venv_python, archives, expected, env=env, policy=policy, deadline=deadline,
        )
    if omitted_requires or active_wheel_infos:
        site_packages = venv_site_packages(venv_python)
        restore_preserved_requires_dist(site_packages, omitted_requires)
        if active_wheel_infos:
            verify_installed_wheel_graph(
                site_packages,
                active_wheel_infos,
                wheel_requested_extras=wheel_requested_extras,
                target_env=target_env,
            )


def load_staged_closure(staging_dir: Path) -> tuple[str | None, tuple[tuple[str, Path], ...]]:
    """Read frozen staged closure metadata written during staging, if present."""
    manifest = staging_dir / ".local-deps" / ".closure.json"
    if not manifest.is_file() or is_link_or_reparse_point(manifest):
        return None, ()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None, ()
    primary_rel = data.get("primary_rel")
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        return primary_rel if isinstance(primary_rel, str) else None, ()
    pairs: list[tuple[str, Path]] = []
    for item in raw_entries:
        if isinstance(item, dict):
            rel_key = item.get("rel")
            staged_rel = item.get("staged")
            if isinstance(rel_key, str) and isinstance(staged_rel, str):
                staged_path = staging_dir / staged_rel
                check_ordinary_path(staged_path, root=staging_dir)
                pairs.append((rel_key, staged_path))
    return (
        primary_rel if isinstance(primary_rel, str) else None,
        tuple(sorted(pairs, key=lambda item: item[0])),
    )


def install_into_venv(
    venv_python: Path,
    staging_dir: Path,
    local_targets: list[Path],
    *,
    primary_rel: str | None = None,
    staged_closure: tuple[tuple[str, Path], ...] = (),
) -> None:
    """Install ``staging_dir`` and its local dependency closure via ``installer_dependency_policy``."""
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required to install runtime dependencies into a dual-layout slot")
    policy = load_installer_dependency_policy()
    env = clean_subprocess_env()
    extra_flags: list[str] = []
    if os.environ.get("DUAL_LAYOUT_NO_INDEX") == "1":
        extra_flags.append("--no-index")
    if os.environ.get("DUAL_LAYOUT_OFFLINE") == "1":
        extra_flags.append("--offline")

    if staged_closure and primary_rel:
        with tempfile.TemporaryDirectory(prefix="dual-layout-build-") as tmp_root:
            build_root = Path(tmp_root).resolve()
            ctx_primary = build_root / primary_rel
            copy_ordinary_tree(
                staging_dir,
                ctx_primary,
                ignore_dir_names=DEFAULT_IGNORE_DIRS | {".local-deps", ".runtime-bootstrap"},
                ignore_suffixes=DEFAULT_IGNORE_SUFFIXES,
                dirs_exist_ok=True,
            )
            ctx_local_dirs, ctx_local_wheels = _materialize_build_closure(
                build_root, ctx_primary, staged_closure,
            )
            _discover_in_tree_sources(
                ctx_primary, ctx_local_dirs, ctx_local_wheels, build_root=build_root,
            )
            _run_governed_build_install(
                uv, venv_python, build_root, ctx_primary, ctx_local_dirs, ctx_local_wheels,
                extra_flags=extra_flags, env=env, policy=policy,
            )
        return

    local_dirs = [target for target in local_targets if target.is_dir()]
    local_wheels = [target for target in local_targets if target.is_file() and target.suffix == ".whl"]
    if local_wheels:
        with tempfile.TemporaryDirectory(prefix="dual-layout-build-") as tmp_root:
            build_root = Path(tmp_root).resolve()
            ctx_primary = build_root / "primary"
            copy_ordinary_tree(
                staging_dir,
                ctx_primary,
                ignore_dir_names=DEFAULT_IGNORE_DIRS | {".runtime-bootstrap"},
                ignore_suffixes=DEFAULT_IGNORE_SUFFIXES,
            )
            staging_r = staging_dir.resolve()
            ctx_dirs = [
                ctx_primary / target.resolve().relative_to(staging_r)
                for target in local_dirs
                if target.resolve().is_relative_to(staging_r)
            ]
            ctx_wheels = [
                ctx_primary / target.resolve().relative_to(staging_r)
                for target in local_wheels
                if target.resolve().is_relative_to(staging_r)
            ]
            _run_governed_build_install(
                uv, venv_python, build_root, ctx_primary, ctx_dirs, ctx_wheels,
                extra_flags=extra_flags, env=env, policy=policy,
            )
        return

    staging_r = staging_dir.resolve()
    _run_governed_build_install(
        uv, venv_python, staging_r, staging_r, local_dirs, [],
        extra_flags=extra_flags, env=env, policy=policy,
    )
