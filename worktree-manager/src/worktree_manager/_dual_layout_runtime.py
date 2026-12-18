"""Built-runtime construction, mandatory readiness probing, and locked direct-exec binstubs."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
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
    "wrapper_code_path = sys.argv[4] if len(sys.argv) > 4 else ''\n"
    "extra_module = sys.argv[5] if len(sys.argv) > 5 else ''\n"
    "mod = importlib.import_module(import_name)\n"
    "eps = [ep for ep in importlib.metadata.entry_points(group='console_scripts') if ep.name == command]\n"
    "for ep in eps:\n"
    "    target = ep.load()\n"
    "    if not callable(target):\n"
    "        raise RuntimeError(f'Legacy console-script target {ep.value!r} is not callable')\n"
    "def _is_main_guard(test: ast.expr) -> bool:\n"
    "    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq) or len(test.comparators) != 1:\n"
    "        return False\n"
    "    left, right = test.left, test.comparators[0]\n"
    "    return (\n"
    "        (isinstance(left, ast.Name) and left.id == '__name__' and isinstance(right, ast.Constant) and right.value == '__main__')\n"
    "        or (isinstance(right, ast.Name) and right.id == '__name__' and isinstance(left, ast.Constant) and left.value == '__main__')\n"
    "    )\n"
    "def _resolve_call_target(func: ast.expr, bound: dict[str, object]) -> tuple[str, object] | None:\n"
    "    if isinstance(func, ast.Name) and func.id in bound:\n"
    "        return func.id, bound[func.id]\n"
    "    if isinstance(func, ast.Attribute):\n"
    "        parts = [func.attr]\n"
    "        cur: ast.expr = func.value\n"
    "        while isinstance(cur, ast.Attribute):\n"
    "            parts.append(cur.attr)\n"
    "            cur = cur.value\n"
    "        if isinstance(cur, ast.Name) and cur.id in bound:\n"
    "            obj: object = bound[cur.id]\n"
    "            for attr in reversed(parts):\n"
    "                if not hasattr(obj, attr):\n"
    "                    raise RuntimeError(f'Wrapper target {cur.id}.{attr} is missing')\n"
    "                obj = getattr(obj, attr)\n"
    "            return '.'.join([cur.id, *reversed(parts)]), obj\n"
    "    return None\n"
    "def _bind_local_assign(target: ast.expr, value: ast.expr | None, bound: dict[str, object]) -> None:\n"
    "    if not isinstance(target, ast.Name):\n"
    "        return\n"
    "    if isinstance(value, ast.Lambda):\n"
    "        bound[target.id] = lambda: None\n"
    "    elif isinstance(value, (ast.Constant, ast.List, ast.Dict, ast.Set, ast.Tuple)):\n"
    "        bound[target.id] = 0\n"
    "    elif value is not None:\n"
    "        resolved = _resolve_call_target(value, bound)\n"
    "        if resolved is not None:\n"
    "            bound[target.id] = resolved[1]\n"
    "        else:\n"
    "            bound.pop(target.id, None)\n"
    "def _validate_ast_block(stmts: list[ast.stmt], bound: dict[str, object], *, pkg: str | None, label: str, reject_top_raise: bool = False) -> None:\n"
    "    for n in stmts:\n"
    "        if isinstance(n, ast.Import):\n"
    "            for a in n.names:\n"
    "                bound[a.asname or a.name.split('.')[0]] = importlib.import_module(a.name)\n"
    "        elif isinstance(n, ast.ImportFrom):\n"
    "            lvl = n.level or 0\n"
    "            im = importlib.import_module(('.' * lvl) + (n.module or ''), package=pkg) if lvl else (importlib.import_module(n.module) if n.module else None)\n"
    "            if im is None:\n"
    "                continue\n"
    "            for a in n.names:\n"
    "                if a.name == '*':\n"
    "                    continue\n"
    "                bound[a.asname or a.name] = getattr(im, a.name) if hasattr(im, a.name) else importlib.import_module(f'{im.__name__}.{a.name}')\n"
    "        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):\n"
    "            bound[n.name] = lambda: None\n"
    "        elif isinstance(n, ast.Assign):\n"
    "            for target in n.targets:\n"
    "                _bind_local_assign(target, n.value, bound)\n"
    "        elif isinstance(n, ast.AnnAssign):\n"
    "            _bind_local_assign(n.target, n.value, bound)\n"
    "        elif isinstance(n, ast.If) and _is_main_guard(n.test):\n"
    "            _validate_ast_block(n.body, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "        elif isinstance(n, ast.Raise):\n"
    "            exc = n.exc\n"
    "            is_sys_exit = (\n"
    "                isinstance(exc, ast.Call)\n"
    "                and isinstance(exc.func, ast.Name)\n"
    "                and exc.func.id == 'SystemExit'\n"
    "            ) or (isinstance(exc, ast.Name) and exc.id == 'SystemExit')\n"
    "            if reject_top_raise and not is_sys_exit:\n"
    "                raise RuntimeError(f'{label} unconditionally raises at top level')\n"
    "            if isinstance(exc, ast.Call) and exc.args and isinstance(exc.args[0], ast.Call):\n"
    "                resolved = _resolve_call_target(exc.args[0].func, bound)\n"
    "                if resolved is not None and not callable(resolved[1]):\n"
    "                    raise RuntimeError(f'{label} target {resolved[0]!r} is not callable')\n"
    "        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):\n"
    "            call = n.value\n"
    "            if isinstance(call.func, ast.Attribute) and call.func.attr == 'exit' and call.args and isinstance(call.args[0], ast.Call):\n"
    "                resolved = _resolve_call_target(call.args[0].func, bound)\n"
    "                if resolved is not None and not callable(resolved[1]):\n"
    "                    raise RuntimeError(f'{label} target {resolved[0]!r} is not callable')\n"
    "            else:\n"
    "                resolved = _resolve_call_target(call.func, bound)\n"
    "                if resolved is not None and not callable(resolved[1]):\n"
    "                    raise RuntimeError(f'{label} target {resolved[0]!r} is not callable')\n"
    "def _check_main(target_mod_name: str) -> None:\n"
    "    target_mod = importlib.import_module(target_mod_name)\n"
    "    if getattr(target_mod, '__path__', None) is None:\n"
    "        return\n"
    "    spec = importlib.util.find_spec(f'{target_mod_name}.__main__')\n"
    "    if spec is None:\n"
    "        raise RuntimeError(f'Legacy executable module {target_mod_name}.__main__ is missing')\n"
    "    origin = spec.origin\n"
    "    if not origin or origin in {'built-in', 'frozen'}:\n"
    "        return\n"
    "    origin_path = Path(origin)\n"
    "    if not origin_path.is_file():\n"
    "        raise RuntimeError(f'Legacy executable module {target_mod_name}.__main__ origin is missing: {origin}')\n"
    "    tree = ast.parse(origin_path.read_text(encoding='utf-8'), filename=origin)\n"
    "    compile(tree, origin, 'exec')\n"
    "    _validate_ast_block(tree.body, {}, pkg=target_mod_name, label=f'Legacy {target_mod_name}.__main__', reject_top_raise=True)\n"
    "if wrapper_code_path:\n"
    "    w_src = Path(wrapper_code_path).read_text(encoding='utf-8')\n"
    "    w_tree = ast.parse(w_src, filename=wrapper_code_path)\n"
    "    compile(w_tree, wrapper_code_path, 'exec')\n"
    "    _validate_ast_block(w_tree.body, {}, pkg=None, label=f'Legacy console wrapper {command}', reject_top_raise=True)\n"
    "if extra_module:\n"
    "    _check_main(extra_module)\n"
    "if mode in {'bootstrap', 'module'} or not eps:\n"
    "    _check_main(import_name)\n"
    "print(json.dumps({'ok': True, 'mode': mode, 'import_name': import_name, 'console_scripts': len(eps), 'wrapper_checked': bool(wrapper_code_path or extra_module)}))\n"
)


def _resolve_shebang_interpreter(shebang_line: str, *, host_is_win: bool) -> Path | None:
    stripped = shebang_line.strip()
    if not stripped:
        return None
    if stripped.startswith('"') and stripped.count('"') >= 2:
        exe_text = stripped[1 : stripped.index('"', 1)]
        return Path(exe_text) if exe_text else None
    direct = Path(stripped)
    if direct.is_file():
        return direct
    try:
        tokens = shlex.split(stripped, posix=(not host_is_win))
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return None
    if tokens[0] == "/usr/bin/env":
        return None
    return Path(tokens[0])


def _inspect_shell_or_cmd_wrapper(
    cand: Path, text: str, *, slot_dir: Path, host_is_win: bool,
) -> tuple[str | None, str | None]:
    """Validate script references inside a legacy ``.cmd``/``.bat`` or shell console wrapper."""
    slot_win = str(slot_dir).replace("/", "\\")
    dp0_win = str(cand.parent).replace("/", "\\") + "\\"
    expanded = text.replace("%~dp0", dp0_win)
    slot_assign = re.search(r'(?im)^\s*set\s+"?SLOT_DIR=([^"\r\n]+)"?', expanded)
    if slot_assign:
        resolved_slot = str(Path(slot_assign.group(1)).resolve())
        expanded = re.sub(r"(?i)%SLOT_DIR%", resolved_slot.replace("\\", "\\\\"), expanded)
    else:
        expanded = re.sub(r"(?i)%SLOT_DIR%", slot_win.replace("\\", "\\\\"), expanded)
    expanded = expanded.replace("$SLOT_DIR", slot_dir.as_posix())

    # Check if the wrapper invokes a specific Python script file.
    py_script_match = re.search(r'(?:"([^"\r\n]+\.py)"|\'([^\'\r\n]+\.py)\'|(\S+\.py))', expanded)
    if py_script_match:
        raw_script = py_script_match.group(1) or py_script_match.group(2) or py_script_match.group(3)
        if raw_script and not raw_script.startswith(("%", "$")):
            script_path = Path(raw_script)
            if not script_path.is_absolute():
                script_path = (cand.parent / script_path).resolve()
            if not script_path.is_file() or is_link_or_reparse_point(script_path):
                raise RuntimeError(
                    f"Legacy console wrapper {cand} references missing script: {script_path}"
                )
            return script_path.read_text(encoding="utf-8"), None

    # Check if the wrapper invokes `python ... -m <module>`.
    mod_match = re.search(r"(?:^|\s)-m\s+([A-Za-z_][A-Za-z0-9_.]*)", expanded)
    if mod_match:
        return None, mod_match.group(1)

    # Reject references to nonexistent literal .exe paths inside .cmd wrappers.
    if host_is_win:
        for exe_match in re.finditer(r'"([^"\r\n]+\.exe)"', expanded, flags=re.IGNORECASE):
            raw_exe = exe_match.group(1)
            if "%" in raw_exe:
                continue
            exe_path = Path(raw_exe)
            if not exe_path.is_file():
                raise RuntimeError(
                    f"Legacy console wrapper {cand} references missing executable: {exe_path}"
                )
    return None, None


def _check_legacy_console_candidate(
    cand: Path, *, slot_dir: Path, host_is_win: bool, fallback_python: Path,
) -> tuple[Path, str | None, str | None]:
    """Validate a legacy console wrapper and return ``(probe_python, wrapper_code, extra_module)``."""
    check_ordinary_path(cand, root=slot_dir)
    raw = cand.read_bytes()
    if not raw:
        raise RuntimeError(f"Legacy console entrypoint is empty: {cand}")
    suffix = cand.suffix.lower()
    if suffix == ".exe":
        if raw[:2] != b"MZ":
            raise RuntimeError(f"Legacy Windows executable is invalid: {cand}")
        if zipfile.is_zipfile(cand):
            with zipfile.ZipFile(cand) as zf:
                if "__main__.py" not in zf.namelist():
                    raise RuntimeError(f"Legacy Windows console wrapper missing __main__.py: {cand}")
                main_src = zf.read("__main__.py").decode("utf-8")
            compile(main_src, f"{cand}!__main__.py", "exec")
            probe_py = fallback_python
            if main_src.startswith("#!"):
                shebang_py = _resolve_shebang_interpreter(
                    main_src.splitlines()[0][2:], host_is_win=True,
                )
                if shebang_py is not None:
                    if not shebang_py.is_file():
                        raise RuntimeError(
                            f"Legacy Windows console wrapper has broken shebang: {cand} -> {shebang_py}"
                        )
                    probe_py = shebang_py
            return probe_py, main_src, None
        return fallback_python, None, None
    if suffix in {".cmd", ".bat"}:
        text = raw.decode("utf-8")
        wrapper_code, extra_mod = _inspect_shell_or_cmd_wrapper(
            cand, text, slot_dir=slot_dir, host_is_win=host_is_win,
        )
        return fallback_python, wrapper_code, extra_mod
    if not host_is_win:
        if not os.access(cand, os.X_OK):
            raise RuntimeError(f"Legacy POSIX entrypoint is not executable: {cand}")
        if raw.startswith(b"#!"):
            first_line = raw.splitlines()[0][2:].decode("utf-8", errors="replace").strip()
            shebang_exe = _resolve_shebang_interpreter(first_line, host_is_win=False)
            if shebang_exe is not None and not shebang_exe.is_file():
                raise RuntimeError(f"Legacy POSIX entrypoint has broken shebang: {cand}")
            if "python" in first_line.lower():
                text = raw.decode("utf-8")
                compile(text, str(cand), "exec")
                probe_py = shebang_exe if shebang_exe is not None else fallback_python
                return probe_py, text, None
            if any(sh_name in first_line.lower() for sh_name in ("/sh", "bash", "env sh", "env bash")):
                shell_bin = shutil.which("bash" if "bash" in first_line.lower() else "sh")
                if shell_bin is not None:
                    syntax = subprocess.run(
                        [shell_bin, "-n", str(cand)],
                        capture_output=True, text=True, timeout=30, check=False,
                    )
                    if syntax.returncode != 0:
                        raise RuntimeError(
                            f"Legacy POSIX shell wrapper has invalid syntax: {cand}: {syntax.stderr.strip()}"
                        )
                text = raw.decode("utf-8")
                wrapper_code, extra_mod = _inspect_shell_or_cmd_wrapper(
                    cand, text, slot_dir=slot_dir, host_is_win=False,
                )
                return fallback_python, wrapper_code, extra_mod
    return fallback_python, None, None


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
    probe_py = py_exe
    wrapper_code: str | None = None
    extra_module: str | None = None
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
                probe_py, wrapper_code, extra_module = _check_legacy_console_candidate(
                    cand, slot_dir=slot_dir, host_is_win=use_win_layout, fallback_python=py_exe,
                )
                mode = "console"
                break

    if py_matches_host:
        clean_env = _clean_subprocess_env()
        with tempfile.TemporaryDirectory(prefix="dual-layout-legacy-probe-") as tmp_dir:
            wrapper_code_arg = ""
            if wrapper_code is not None:
                wrapper_tmp = Path(tmp_dir) / "wrapper_under_probe.py"
                wrapper_tmp.write_text(wrapper_code, encoding="utf-8")
                wrapper_code_arg = str(wrapper_tmp)
            if use_bootstrap:
                probe_script = Path(tmp_dir) / "probe.py"
                probe_script.write_text(_LEGACY_PROBE_SCRIPT, encoding="utf-8")
                probe_cmd = [
                    str(probe_py), "-I", "-S", "-B", "-X", "utf8",
                    str(legacy_bootstrap), str(probe_script),
                    command, import_name, "bootstrap", wrapper_code_arg, extra_module or "",
                ]
            else:
                probe_cmd = [
                    str(probe_py), "-I", "-c", _LEGACY_PROBE_SCRIPT,
                    command, import_name, mode, wrapper_code_arg, extra_module or "",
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
