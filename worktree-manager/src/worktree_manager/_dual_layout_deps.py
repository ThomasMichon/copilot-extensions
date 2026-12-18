"""Local dependency closure staging, overlapping-tree reuse, and governed wheel/source installs."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
from .runtime_identity import running_payload_dir, runtime_scripts

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_DIST_NAME_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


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


def collect_local_dependency_closure(
    package_dir: Path, *, boundary: Path,
) -> tuple[tuple[str, Path], ...]:
    """Discover external local ``[tool.uv.sources]`` dependencies under ``boundary``.

    Returns canonically sorted ``(rel_posix_from_boundary, resolved_path)`` pairs
    for local package directories and wheels outside ``package_dir`` itself.
    """
    pkg_resolved = package_dir.resolve()
    boundary_resolved = boundary.resolve()
    queue: list[Path] = [pkg_resolved]
    visited: set[Path] = {pkg_resolved}
    external: dict[str, Path] = {}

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
                if cand_resolved != pkg_resolved and pkg_resolved not in cand_resolved.parents:
                    rel_key = cand_resolved.relative_to(boundary_resolved).as_posix()
                    external[rel_key] = cand_resolved

    return tuple(sorted(external.items(), key=lambda item: item[0]))


def stage_local_dependencies(
    staging_dir: Path,
    external_deps: tuple[tuple[str, Path], ...],
) -> tuple[tuple[str, Path], ...]:
    """Copy admitted external local dependencies into ``staging_dir/.local-deps``.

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


def load_runtime_script_module(script_name: str, mod_name: str) -> Any:
    """Load a governed runtime script module from ``runtime_scripts``."""
    scripts_dir = runtime_scripts(Path(__file__).resolve().parent, running_payload_dir)
    script_path = scripts_dir / script_name
    if not script_path.is_file():
        raise RuntimeError(f"Governed runtime script is unavailable: {script_path}")
    existing = sys.modules.get(mod_name)
    existing_file = getattr(existing, "__file__", None)
    if existing is not None and isinstance(existing_file, str):
        if Path(existing_file).resolve() == script_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load runtime script from {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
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


def _normalize_dist_name(name: str) -> str:
    return _DIST_NAME_RE.sub("-", name.strip()).lower()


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


def _inspect_local_wheels(
    wheel_paths: list[Path], *, deadline: float,
) -> tuple[dict[Path, str], dict[str, Path], dict[str, str], list[str]]:
    wheel_inputs, _ = _load_wheel_modules()
    limits = wheel_inputs.WheelLimits(64 << 20, 256 << 20, 64 << 20, 4 << 20, 20_000, 100, 1 << 20)
    name_by_path: dict[Path, str] = {}
    archives: dict[str, Path] = {}
    expected: dict[str, str] = {}
    extra_reqs: list[str] = []
    for whl in wheel_paths:
        check_ordinary_path(whl)
        if not whl.is_file() or whl.suffix != ".whl":
            raise RuntimeError(f"Expected ordinary wheel archive: {whl}")
        if whl.name in archives:
            raise RuntimeError(f"Duplicate local wheel filename in closure: {whl.name}")
        with whl.open("rb") as stream:
            facts = wheel_inputs.inspect_archive(stream, limits=limits, deadline=deadline)
        digest = "sha256:" + hashlib.sha256(whl.read_bytes()).hexdigest()
        dist_name = _normalize_dist_name(facts.name)
        name_by_path[whl.resolve()] = dist_name
        archives[whl.name] = whl
        expected[whl.name] = digest
        for req in facts.requires_dist:
            if isinstance(req, str) and not (";" in req and "extra ==" in req):
                extra_reqs.append(req)
    return name_by_path, archives, expected, extra_reqs


def _filter_wheel_reqs(reqs: list[Any], drop_names: set[str]) -> list[Any]:
    return [
        req for req in reqs
        if not (
            isinstance(req, str)
            and (m := _REQ_NAME_RE.match(req)) is not None
            and _normalize_dist_name(m.group(1)) in drop_names
        )
    ]


def _rewrite_manifests_for_closed_wheels(
    project_dirs: list[Path],
    wheel_name_by_path: dict[Path, str],
    *,
    build_root: Path,
    policy: Any,
) -> None:
    closed_names = set(wheel_name_by_path.values())
    for proj_dir in project_dirs:
        manifest = proj_dir / "pyproject.toml"
        if not manifest.is_file():
            continue
        data: dict[str, Any] = tomllib.loads(manifest.read_text(encoding="utf-8"))
        changed = False
        tool = data.get("tool")
        uv_table = tool.get("uv") if isinstance(tool, dict) else None
        sources = uv_table.get("sources") if isinstance(uv_table, dict) else None
        stripped_names: set[str] = set()
        if isinstance(sources, dict):
            for key in list(sources):
                raw_decl = sources[key]
                entries = raw_decl if isinstance(raw_decl, list) else [raw_decl]
                kept: list[Any] = []
                for entry in entries:
                    raw_path = entry.get("path") if isinstance(entry, dict) else None
                    if isinstance(raw_path, str) and raw_path.strip():
                        cand = _walk_relative_ordinary(proj_dir, raw_path, boundary=build_root)
                        if cand is not None and cand.resolve() in wheel_name_by_path:
                            expected_dist = wheel_name_by_path[cand.resolve()]
                            if _normalize_dist_name(key) != expected_dist:
                                raise RuntimeError(
                                    f"Local wheel source {key!r} does not match wheel distribution {expected_dist!r}"
                                )
                            stripped_names.add(expected_dist)
                            changed = True
                            continue
                    kept.append(entry)
                if len(kept) != len(entries):
                    if not kept:
                        del sources[key]
                    else:
                        sources[key] = kept if isinstance(raw_decl, list) else kept[0]
        project = data.get("project")
        if isinstance(project, dict) and (stripped_names or closed_names):
            drop_names = stripped_names | closed_names
            deps = project.get("dependencies")
            if isinstance(deps, list):
                new_deps = _filter_wheel_reqs(deps, drop_names)
                if new_deps != deps:
                    project["dependencies"] = new_deps
                    changed = True
            opt_deps = project.get("optional-dependencies")
            if isinstance(opt_deps, dict):
                for group_key, group_reqs in list(opt_deps.items()):
                    if isinstance(group_reqs, list):
                        new_reqs = _filter_wheel_reqs(group_reqs, drop_names)
                        if new_reqs != group_reqs:
                            opt_deps[group_key] = new_reqs
                            changed = True
        if changed:
            policy._write_toml(manifest, data)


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
    unclosed_reqs: list[str] = []
    if ctx_local_wheels:
        wheel_names, archives, expected, extra_reqs = _inspect_local_wheels(
            ctx_local_wheels, deadline=deadline,
        )
        _rewrite_manifests_for_closed_wheels(
            [ctx_primary, *ctx_local_dirs], wheel_names, build_root=build_root, policy=policy,
        )
        admitted_names = set(wheel_names.values())
        unclosed_reqs = [
            req for req in extra_reqs
            if (m := _REQ_NAME_RE.match(req)) is None
            or _normalize_dist_name(m.group(1)) not in admitted_names
        ]
    trusted_roots = tuple(sorted({
        ctx_primary.resolve(),
        *(dep.resolve() for dep in ctx_local_dirs),
    }))
    args = [
        "--python", str(venv_python),
        "--link-mode", "copy",
        *extra_flags,
        *unclosed_reqs,
        *(str(dep) for dep in ctx_local_dirs),
        str(ctx_primary),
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
            )
            ctx_local_dirs, ctx_local_wheels = _materialize_build_closure(
                build_root, ctx_primary, staged_closure,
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

    trusted_roots = tuple(sorted({
        staging_dir.resolve(),
        *(target.resolve() for target in local_dirs),
    }))
    args = [
        "--python", str(venv_python),
        "--link-mode", "copy",
        *extra_flags,
        *(str(target) for target in local_dirs),
        str(staging_dir),
    ]
    result = policy.run_uv_install(
        uv,
        args,
        env=env,
        cwd=staging_dir,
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
