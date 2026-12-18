"""Built-runtime construction, mandatory readiness probing, and locked direct-exec binstubs."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from ._dual_layout_fs import (
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_SUFFIXES,
    check_ordinary_path,
    copy_ordinary_tree,
    is_link_or_reparse_point,
    write_atomic,
)
from ._dual_layout_launchers import (
    LAUNCHER_SCRIPT as LAUNCHER_SCRIPT,
    LEASES_DIR as LEASES_DIR,
    LEGACY_CURRENT_MARKER as LEGACY_CURRENT_MARKER,
    OPS_LOCK_NAME as OPS_LOCK_NAME,
    PlatformKind as PlatformKind,
    SELECTION_MARKER as SELECTION_MARKER,
    admit_binstub_targets as admit_binstub_targets,
    host_platform as host_platform,
    is_attributable_binstub as is_attributable_binstub,
    render_domain_binstubs as render_domain_binstubs,
    render_slot_runner as _render_slot_runner,
    render_stable_launcher as render_stable_launcher,
)
from .runtime_identity import running_payload_dir, runtime_scripts

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_IMPORT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


@dataclass(frozen=True)
class BuiltRuntime:
    """Verified runnable runtime artifacts produced inside a staged slot."""

    python_relpath: str
    entrypoint_relpath: str
    runner_relpath: str
    import_name: str


def validate_slot_id(slot_id: str) -> str:
    if not isinstance(slot_id, str) or not _SLOT_ID_RE.fullmatch(slot_id) or slot_id.endswith("."):
        raise ValueError(f"Invalid slot identifier: {slot_id!r}")
    return slot_id


def read_package_metadata(
    pyproject: Path, *, command: str | None = None,
) -> tuple[str, str, str | None]:
    check_ordinary_path(pyproject)
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"{pyproject}: missing [project] table")
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{pyproject}: missing [project].name")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"{pyproject}: missing [project].version")
    scripts = project.get("scripts")
    selected_script: str | None = None
    if isinstance(scripts, dict) and scripts:
        raw_target: object = None
        if command is not None and command in scripts:
            raw_target = scripts[command]
        else:
            raw_target = next(iter(scripts.values()))
        if not isinstance(raw_target, str) or not raw_target.strip():
            raise ValueError(f"{pyproject}: invalid [project.scripts] target: {raw_target!r}")
        selected_script = raw_target.strip()
    return name.strip(), validate_slot_id(version.strip()), selected_script


def _discover_import_name(staging_dir: Path, package_name: str) -> str:
    src_dir = staging_dir / "src"
    if src_dir.is_dir() and not is_link_or_reparse_point(src_dir):
        for entry in sorted(src_dir.iterdir()):
            if entry.is_dir() and (entry / "__init__.py").is_file() and _IMPORT_NAME_RE.fullmatch(entry.name):
                return entry.name
            if entry.is_file() and entry.suffix == ".py" and _IMPORT_NAME_RE.fullmatch(entry.stem):
                return entry.stem
    candidate = package_name.replace("-", "_")
    if _IMPORT_NAME_RE.fullmatch(candidate):
        return candidate
    raise ValueError(f"Cannot derive valid Python import name for {package_name!r}")


def _clean_subprocess_env() -> dict[str, str]:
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


def _collect_local_install_targets(staging_dir: Path, source: object) -> list[Path]:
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


def _load_runtime_script_module(script_name: str, mod_name: str) -> Any:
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


def _load_installer_dependency_policy() -> Any:
    """Load the governed ``installer_dependency_policy`` module from runtime scripts."""
    return _load_runtime_script_module(
        "installer_dependency_policy.py", "_dual_layout_installer_dependency_policy",
    )


def load_versioned_runtime_leases() -> Any:
    """Load the governed ``versioned_runtime_leases`` module from runtime scripts."""
    return _load_runtime_script_module(
        "versioned_runtime_leases.py", "_dual_layout_versioned_runtime_leases",
    )


def _load_staged_closure(staging_dir: Path) -> tuple[str | None, tuple[tuple[str, Path], ...]]:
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


def _install_into_venv(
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
    policy = _load_installer_dependency_policy()
    env = _clean_subprocess_env()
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
            ctx_local_dirs: list[Path] = []
            for rel_key, staged_dep in staged_closure:
                ctx_dep = build_root / rel_key
                ctx_dep.parent.mkdir(parents=True, exist_ok=True)
                if staged_dep.is_dir():
                    copy_ordinary_tree(staged_dep, ctx_dep)
                    ctx_local_dirs.append(ctx_dep)
                elif staged_dep.is_file():
                    shutil.copy2(staged_dep, ctx_dep)
            trusted_roots = tuple(sorted({
                ctx_primary.resolve(),
                *(dep.resolve() for dep in ctx_local_dirs),
            }))
            args = [
                "--python", str(venv_python),
                "--link-mode", "copy",
                *extra_flags,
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
    else:
        local_dirs = [target for target in local_targets if target.is_dir()]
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


def build_slot_runtime(
    staging_dir: Path,
    source: object,
    command: str,
    platform_name: PlatformKind,
) -> BuiltRuntime:
    """Build an isolated ``.venv`` with full runtime deps, package data, and runnable entrypoint."""
    check_ordinary_path(staging_dir)
    pkg_name, version, script_target = read_package_metadata(
        staging_dir / "pyproject.toml", command=command,
    )
    import_name = _discover_import_name(staging_dir, pkg_name)

    primary_rel, staged_closure = _load_staged_closure(staging_dir)
    local_targets: list[Path] = []
    if not staged_closure:
        orig_root = getattr(source, "path", None)
        source_root = getattr(source, "source_root", None)
        if isinstance(orig_root, Path) and isinstance(source_root, Path) and orig_root != source_root:
            external_deps = collect_local_dependency_closure(orig_root, boundary=source_root)
            if external_deps:
                staged_closure = stage_local_dependencies(staging_dir, external_deps)
                primary_rel = orig_root.resolve().relative_to(source_root.resolve()).as_posix()
        if not staged_closure:
            local_targets = _collect_local_install_targets(staging_dir, source)

    venv_dir = staging_dir / ".venv"
    venv_cmd = [sys.executable, "-I", "-m", "venv", "--without-pip", "--copies", str(venv_dir)]
    result = subprocess.run(
        venv_cmd,
        capture_output=True,
        text=True,
        check=False,
        **no_window_kwargs(),
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to construct slot venv: {result.stderr or result.stdout}")

    plat_host = host_platform()
    python_rel = ".venv/Scripts/python.exe" if plat_host == "win32" else ".venv/bin/python"
    venv_python = staging_dir / python_rel
    check_ordinary_path(venv_python, root=staging_dir)
    if not venv_python.is_file():
        raise RuntimeError(f"Constructed slot venv is missing Python interpreter: {venv_python}")

    _install_into_venv(
        venv_python,
        staging_dir,
        local_targets,
        primary_rel=primary_rel,
        staged_closure=staged_closure,
    )

    runner_rel = ".runtime-bootstrap/run.py"
    runner_body = _render_slot_runner(
        package_name=pkg_name, version=version, import_name=import_name, script_target=script_target,
    )
    write_atomic(staging_dir / runner_rel, runner_body.encode("utf-8"))

    if platform_name == "win32":
        ep_rel = f".venv/Scripts/{command}.cmd"
        win_py_rel = python_rel.replace("/", "\\")
        ep_body = (
            "@echo off\r\n"
            "setlocal\r\n"
            'set "PYTHONUTF8=1"\r\n'
            'set "SLOT_DIR=%~dp0..\\.."\r\n'
            f'"%SLOT_DIR%\\{win_py_rel}" -I "%SLOT_DIR%\\.runtime-bootstrap\\run.py" %*\r\n'
        ).encode("utf-8")
        write_atomic(staging_dir / ep_rel, ep_body)
    else:
        ep_rel = f".runtime-bootstrap/{command}"
        ep_body = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'SLOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"\n'
            f'exec "$SLOT_DIR/{python_rel}" -I "$SLOT_DIR/.runtime-bootstrap/run.py" "$@"\n'
        ).encode("utf-8")
        write_atomic(staging_dir / ep_rel, ep_body, executable=True)

    return BuiltRuntime(
        python_relpath=python_rel,
        entrypoint_relpath=ep_rel,
        runner_relpath=runner_rel,
        import_name=import_name,
    )


def verify_slot_readiness(
    slot_dir: Path,
    *,
    built: BuiltRuntime,
    platform_name: PlatformKind,
    extra_probe: Callable[[Path], None] | None = None,
) -> None:
    """Mandatory readiness probe verifying built interpreter import AND console-script entrypoint."""
    check_ordinary_path(slot_dir)
    if not _IMPORT_NAME_RE.fullmatch(built.import_name):
        raise RuntimeError(f"Invalid import module name for readiness probe: {built.import_name!r}")

    py_exe = slot_dir / built.python_relpath
    ep_exe = slot_dir / built.entrypoint_relpath
    runner = slot_dir / built.runner_relpath
    for item, label in ((py_exe, "interpreter"), (ep_exe, "entrypoint"), (runner, "runner")):
        check_ordinary_path(item, root=slot_dir)
        if not item.is_file():
            raise RuntimeError(f"Readiness probe failed: missing built {label}: {item}")

    clean_env = _clean_subprocess_env()

    imp_proc = subprocess.run(
        [str(py_exe), "-I", "-c", f"import {built.import_name}"],
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=60,
        check=False,
        **no_window_kwargs(),
    )
    if imp_proc.returncode != 0:
        raise RuntimeError(
            f"Readiness import probe failed for {built.import_name}: "
            f"{(imp_proc.stderr or imp_proc.stdout).strip()}"
        )

    plat_host = host_platform()
    if platform_name == plat_host:
        if plat_host == "win32" and ep_exe.suffix.lower() in {".cmd", ".bat"}:
            probe_cmd = [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(ep_exe), "--dual-layout-probe"]
        else:
            probe_cmd = [str(ep_exe), "--dual-layout-probe"]
    else:
        probe_cmd = [str(py_exe), "-I", str(runner), "--dual-layout-probe"]

    ep_proc = subprocess.run(
        probe_cmd,
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=60,
        check=False,
        **no_window_kwargs(),
    )
    if ep_proc.returncode != 0:
        raise RuntimeError(
            f"Readiness entrypoint probe failed for {ep_exe.name}: "
            f"{(ep_proc.stderr or ep_proc.stdout).strip()}"
        )
    try:
        probe_doc = json.loads(ep_proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise RuntimeError(f"Readiness entrypoint probe returned non-JSON output: {ep_proc.stdout!r}") from exc
    if not isinstance(probe_doc, dict) or probe_doc.get("ok") is not True:
        raise RuntimeError(f"Readiness entrypoint probe reported failure: {probe_doc!r}")

    if extra_probe is not None:
        extra_probe(slot_dir)


def legacy_slot_python(slot_dir: Path) -> Path | None:
    """Locate the Python interpreter inside a legacy ``versioned_runtime`` slot."""
    if is_link_or_reparse_point(slot_dir) or not slot_dir.is_dir():
        return None
    nested = slot_dir / ".venv"
    if is_link_or_reparse_point(nested):
        return None
    subpaths = (
        ("Scripts/python.exe", "bin/python")
        if host_platform() == "win32"
        else ("bin/python", "Scripts/python.exe")
    )
    for env_root in (nested, slot_dir):
        if not env_root.is_dir() or is_link_or_reparse_point(env_root):
            continue
        for sub in subpaths:
            candidate = env_root / sub
            if not candidate.exists():
                continue
            try:
                check_ordinary_path(candidate.parent, root=slot_dir)
            except ValueError:
                continue
            if os.name == "nt" and is_link_or_reparse_point(candidate):
                continue
            if candidate.is_file():
                return candidate
    return None


def verify_legacy_slot_readiness(
    slot_dir: Path,
    *,
    command: str,
    platform_name: PlatformKind,
    extra_probe: Callable[[Path], None] | None = None,
) -> None:
    """Readiness probe for a legacy ``versioned_runtime`` rollback slot."""
    check_ordinary_path(slot_dir)
    py_exe = legacy_slot_python(slot_dir)
    if py_exe is None:
        raise RuntimeError(f"Legacy rollback slot is missing Python interpreter: {slot_dir}")
    import_name = command.replace("-", "_")
    if not _IMPORT_NAME_RE.fullmatch(import_name):
        raise RuntimeError(f"Invalid legacy import name: {import_name!r}")
    host_is_win = host_platform() == "win32"
    py_matches_host = (py_exe.suffix.lower() == ".exe") == host_is_win
    if py_matches_host:
        clean_env = _clean_subprocess_env()
        imp_proc = subprocess.run(
            [str(py_exe), "-I", "-c", f"import {import_name}"],
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=60,
            check=False,
            **no_window_kwargs(),
        )
        if imp_proc.returncode != 0:
            raise RuntimeError(
                f"Legacy rollback readiness import probe failed for {import_name}: "
                f"{(imp_proc.stderr or imp_proc.stdout).strip()}"
            )
    if extra_probe is not None:
        extra_probe(slot_dir)
