"""Built-runtime construction, mandatory readiness probing, and locked direct-exec binstubs."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from ._dual_layout_deps import (
    clean_subprocess_env as _clean_subprocess_env,
    collect_local_dependency_closure as collect_local_dependency_closure,
    collect_local_install_targets as collect_local_install_targets,
    install_into_venv as _install_into_venv,
    load_installer_dependency_policy as load_installer_dependency_policy,
    load_staged_closure as _load_staged_closure,
    load_versioned_runtime as load_versioned_runtime,
    load_versioned_runtime_leases as load_versioned_runtime_leases,
    protected_versioned_runtime_slots as protected_versioned_runtime_slots,
    stage_local_dependencies as stage_local_dependencies,
)
from ._dual_layout_fs import (
    check_ordinary_path,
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
    render_slot_auto_lease_module as _render_slot_auto_lease_module,
    render_slot_runner as _render_slot_runner,
    render_stable_launcher as render_stable_launcher,
)
from ._dual_layout_wheels import venv_site_packages as _venv_site_packages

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


def _load_installer_dependency_policy() -> Any:
    return load_installer_dependency_policy()


def _collect_local_install_targets(staging_dir: Path, source: object) -> list[Path]:
    return collect_local_install_targets(staging_dir, source)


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

    site_packages = _venv_site_packages(venv_python, root=staging_dir)
    write_atomic(
        site_packages / "_dual_layout_slot_lease.py",
        _render_slot_auto_lease_module().encode("utf-8"),
    )
    write_atomic(
        site_packages / "_dual_layout_slot_lease.pth",
        b"import _dual_layout_slot_lease\n",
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


_LEGACY_PROBE_SCRIPT = (
    "import ast, importlib, importlib.metadata, importlib.util, json, sys\n"
    "from pathlib import Path\n"
    "command, import_name, mode = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "mod = importlib.import_module(import_name)\n"
    "eps = [ep for ep in importlib.metadata.entry_points(group='console_scripts') if ep.name == command]\n"
    "for ep in eps:\n"
    "    target = ep.load()\n"
    "    if not callable(target):\n"
    "        raise RuntimeError(f'Legacy console-script target {ep.value!r} is not callable')\n"
    "def _check_main() -> None:\n"
    "    if getattr(mod, '__path__', None) is None:\n"
    "        return\n"
    "    spec = importlib.util.find_spec(f'{import_name}.__main__')\n"
    "    if spec is None:\n"
    "        raise RuntimeError(f'Legacy executable module {import_name}.__main__ is missing')\n"
    "    origin = spec.origin\n"
    "    if not origin or not Path(origin).is_file():\n"
    "        importlib.import_module(f'{import_name}.__main__')\n"
    "        return\n"
    "    tree = ast.parse(Path(origin).read_text(encoding='utf-8'), filename=origin)\n"
    "    compile(tree, origin, 'exec')\n"
    "    top_exit = any(\n"
    "        (isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and isinstance(n.exc.func, ast.Name) and n.exc.func.id == 'SystemExit')\n"
    "        or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == 'exit')\n"
    "        for n in tree.body\n"
    "    )\n"
    "    if not top_exit:\n"
    "        importlib.import_module(f'{import_name}.__main__')\n"
    "        return\n"
    "    bound: dict[str, object] = {}\n"
    "    for n in tree.body:\n"
    "        if isinstance(n, ast.Import):\n"
    "            for a in n.names:\n"
    "                bound[a.asname or a.name.split('.')[0]] = importlib.import_module(a.name)\n"
    "        elif isinstance(n, ast.ImportFrom):\n"
    "            lvl = n.level or 0\n"
    "            im = importlib.import_module(('.' * lvl) + (n.module or ''), package=import_name) if lvl else (importlib.import_module(n.module) if n.module else None)\n"
    "            if im is None:\n"
    "                continue\n"
    "            for a in n.names:\n"
    "                if a.name == '*':\n"
    "                    continue\n"
    "                bound[a.asname or a.name] = getattr(im, a.name) if hasattr(im, a.name) else importlib.import_module(f'{im.__name__}.{a.name}')\n"
    "        elif isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call) and n.exc.args:\n"
    "            arg0 = n.exc.args[0]\n"
    "            if isinstance(arg0, ast.Call) and isinstance(arg0.func, ast.Name) and arg0.func.id in bound and not callable(bound[arg0.func.id]):\n"
    "                raise RuntimeError(f'Legacy __main__ target {arg0.func.id!r} is not callable')\n"
    "if mode in {'bootstrap', 'module'} or not eps:\n"
    "    _check_main()\n"
    "print(json.dumps({'ok': True, 'mode': mode, 'import_name': import_name, 'console_scripts': len(eps)}))\n"
)


def _check_legacy_console_candidate(cand: Path, *, slot_dir: Path, host_is_win: bool) -> None:
    check_ordinary_path(cand, root=slot_dir)
    raw = cand.read_bytes()
    if not raw:
        raise RuntimeError(f"Legacy console entrypoint is empty: {cand}")
    suffix = cand.suffix.lower()
    if suffix == ".exe":
        if raw[:2] != b"MZ":
            raise RuntimeError(f"Legacy Windows executable is invalid: {cand}")
    elif suffix not in {".cmd", ".bat"} and not host_is_win:
        if not os.access(cand, os.X_OK):
            raise RuntimeError(f"Legacy POSIX entrypoint is not executable: {cand}")
        if raw.startswith(b"#!"):
            first = raw.splitlines()[0][2:].decode("utf-8", errors="replace").strip().split()
            if first and first[0] != "/usr/bin/env" and not Path(first[0]).is_file():
                raise RuntimeError(f"Legacy POSIX entrypoint has broken shebang: {cand}")
            if first and "python" in " ".join(first).lower():
                compile(raw.decode("utf-8"), str(cand), "exec")


def verify_legacy_slot_readiness(
    slot_dir: Path,
    *,
    command: str,
    platform_name: PlatformKind,
    extra_probe: Callable[[Path], None] | None = None,
) -> None:
    """Validate legacy import AND exact CLI execution path (including retained bootstrap)."""
    check_ordinary_path(slot_dir)
    py_exe = legacy_slot_python(slot_dir)
    if py_exe is None:
        raise RuntimeError(f"Legacy rollback slot is missing Python interpreter: {slot_dir}")
    import_name = command.replace("-", "_")
    if not _IMPORT_NAME_RE.fullmatch(import_name):
        raise RuntimeError(f"Invalid legacy import name: {import_name!r}")

    bootstrap_dir = slot_dir / ".runtime-bootstrap"
    legacy_bootstrap = bootstrap_dir / "runtime_launcher.py"
    use_bootstrap = False
    if slot_dir.name != "dev" and (
        legacy_bootstrap.exists() or is_link_or_reparse_point(legacy_bootstrap)
    ):
        check_ordinary_path(legacy_bootstrap, root=slot_dir)
        use_bootstrap = legacy_bootstrap.is_file()

    host_is_win = host_platform() == "win32"
    py_matches_host = (py_exe.suffix.lower() == ".exe") == host_is_win
    use_win_layout = host_is_win if py_matches_host else (platform_name == "win32")

    mode = "bootstrap" if use_bootstrap else "module"
    if not use_bootstrap:
        legacy_candidates = (
            (
                slot_dir / ".venv/Scripts" / f"{command}.exe",
                slot_dir / ".venv/Scripts" / f"{command}.cmd",
                slot_dir / "Scripts" / f"{command}.exe",
                slot_dir / "Scripts" / f"{command}.cmd",
            )
            if use_win_layout
            else (slot_dir / ".venv/bin" / command, slot_dir / "bin" / command)
        )
        for cand in legacy_candidates:
            if cand.is_file() and not is_link_or_reparse_point(cand):
                _check_legacy_console_candidate(cand, slot_dir=slot_dir, host_is_win=use_win_layout)
                mode = "console"
                break

    if py_matches_host:
        clean_env = _clean_subprocess_env()
        if use_bootstrap:
            with tempfile.TemporaryDirectory(prefix="dual-layout-legacy-probe-") as tmp_dir:
                probe_script = Path(tmp_dir) / "probe.py"
                probe_script.write_text(_LEGACY_PROBE_SCRIPT, encoding="utf-8")
                probe_cmd = [
                    str(py_exe), "-I", "-S", "-B", "-X", "utf8",
                    str(legacy_bootstrap), str(probe_script), command, import_name, "bootstrap",
                ]
                proc = subprocess.run(
                    probe_cmd,
                    capture_output=True,
                    text=True,
                    env=clean_env,
                    timeout=60,
                    check=False,
                    **no_window_kwargs(),
                )
        else:
            proc = subprocess.run(
                [str(py_exe), "-I", "-c", _LEGACY_PROBE_SCRIPT, command, import_name, mode],
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=60,
                check=False,
                **no_window_kwargs(),
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Legacy rollback readiness entrypoint probe ({mode}) failed for {command}: "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        try:
            probe_doc = json.loads(proc.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError) as exc:
            raise RuntimeError(
                f"Legacy rollback readiness probe returned non-JSON output: {proc.stdout!r}"
            ) from exc
        if not isinstance(probe_doc, dict) or probe_doc.get("ok") is not True:
            raise RuntimeError(f"Legacy rollback readiness probe reported failure: {probe_doc!r}")

    if extra_probe is not None:
        extra_probe(slot_dir)
