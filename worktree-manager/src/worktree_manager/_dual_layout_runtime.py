"""Built-runtime construction, mandatory readiness probing, and direct-exec binstubs."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agent_procutil import no_window_kwargs

from ._dual_layout_fs import (
    LEASE_SCHEMA,
    check_ordinary_path,
    copy_ordinary_tree,
    is_link_or_reparse_point,
    write_atomic,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PlatformKind = Literal["linux", "win32"]

_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_IMPORT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")

SELECTION_MARKER = "current-selection"
LEASES_DIR = ".leases"


@dataclass(frozen=True)
class BuiltRuntime:
    """Verified runnable runtime artifacts produced inside a staged slot."""

    python_relpath: str
    entrypoint_relpath: str
    runner_relpath: str
    import_name: str


def host_platform() -> PlatformKind:
    return "win32" if os.name == "nt" else "linux"


def validate_slot_id(slot_id: str) -> str:
    if not isinstance(slot_id, str) or not _SLOT_ID_RE.fullmatch(slot_id) or slot_id.endswith("."):
        raise ValueError(f"Invalid slot identifier: {slot_id!r}")
    return slot_id


def read_package_metadata(pyproject: Path) -> tuple[str, str, str | None]:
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
    first_script: str | None = None
    if isinstance(scripts, dict):
        for target in scripts.values():
            if isinstance(target, str) and ":" in target:
                first_script = target.strip()
                break
    return name.strip(), validate_slot_id(version.strip()), first_script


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


def _render_slot_runner(
    *, package_name: str, version: str, import_name: str, script_target: str | None,
) -> str:
    return (
        '"""Keeper-lease-aware slot runtime launcher (invoked directly by PATH shims)."""\n'
        "from __future__ import annotations\n\n"
        "import importlib\nimport json\nimport os\nimport runpy\nimport sys\nimport uuid\n"
        "from contextlib import contextmanager\nfrom pathlib import Path\n\n"
        f"_PACKAGE = {package_name!r}\n"
        f"_VERSION = {version!r}\n"
        f"_IMPORT_NAME = {import_name!r}\n"
        f"_SCRIPT_TARGET = {script_target!r}\n"
        f"_LEASE_SCHEMA = {LEASE_SCHEMA!r}\n"
        "_WIN_LOCK_OFFSET = 1 << 30\n\n\n"
        "@contextmanager\n"
        "def _keeper_lease(slot: Path):\n"
        "    slot_id = slot.name\n"
        f"    leases_dir = slot.parent.parent / {LEASES_DIR!r}\n"
        "    leases_dir.mkdir(parents=True, exist_ok=True)\n"
        '    lease_path = leases_dir / f"{slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}.lease"\n'
        "    fd = os.open(str(lease_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '    stream = os.fdopen(fd, "r+b", buffering=0)\n'
        "    try:\n"
        '        payload = json.dumps({"schema": _LEASE_SCHEMA, "slot_id": slot_id, "pid": os.getpid()}).encode("utf-8")\n'
        "        stream.seek(0)\n"
        "        stream.write(payload)\n"
        "        stream.flush()\n"
        '        if sys.platform == "win32":\n'
        "            import msvcrt\n"
        "            stream.seek(_WIN_LOCK_OFFSET)\n"
        "            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "        else:\n"
        "            import fcntl\n"
        "            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        yield lease_path\n"
        "    finally:\n"
        "        try:\n"
        '            if sys.platform == "win32":\n'
        "                import msvcrt\n"
        "                stream.seek(_WIN_LOCK_OFFSET)\n"
        "                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)\n"
        "            else:\n"
        "                import fcntl\n"
        "                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)\n"
        "        except OSError:\n"
        "            pass\n"
        "        try:\n"
        "            stream.close()\n"
        "        except OSError:\n"
        "            pass\n"
        "        try:\n"
        "            lease_path.unlink(missing_ok=True)\n"
        "        except OSError:\n"
        "            pass\n\n\n"
        "def main(argv: list[str] | None = None) -> int:\n"
        "    args = list(sys.argv[1:] if argv is None else argv)\n"
        "    slot = Path(__file__).resolve().parent.parent\n"
        '    if args == ["--dual-layout-probe"]:\n'
        "        mod = importlib.import_module(_IMPORT_NAME)\n"
        '        print(json.dumps({"ok": True, "slot": slot.name, "package": _PACKAGE, "version": _VERSION, "module_file": getattr(mod, "__file__", None)}))\n'
        "        return 0\n"
        "    with _keeper_lease(slot):\n"
        '        if _SCRIPT_TARGET and ":" in _SCRIPT_TARGET:\n'
        '            mod_name, _, attr = _SCRIPT_TARGET.partition(":")\n'
        "            target = getattr(importlib.import_module(mod_name), attr)\n"
        "            sys.argv = [sys.argv[0], *args]\n"
        "            rc = target()\n"
        "            return int(rc) if isinstance(rc, int) else 0\n"
        "        sys.argv = [sys.argv[0], *args]\n"
        '        runpy.run_module(_IMPORT_NAME, run_name="__main__")\n'
        "        return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def _install_package_into_site_packages(
    staging_dir: Path, site_packages: Path, package_name: str, version: str,
) -> None:
    src_dir = staging_dir / "src"
    if src_dir.is_dir() and not is_link_or_reparse_point(src_dir):
        for entry in sorted(src_dir.iterdir()):
            target = site_packages / entry.name
            if entry.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                copy_ordinary_tree(entry, target)
            elif entry.is_file():
                shutil.copy2(entry, target)
    else:
        data = tomllib.loads((staging_dir / "pyproject.toml").read_text(encoding="utf-8"))
        modules = data.get("tool", {}).get("setuptools", {}).get("py-modules", [])
        if isinstance(modules, list):
            for mod in modules:
                if isinstance(mod, str) and _IMPORT_NAME_RE.fullmatch(mod):
                    src_file = staging_dir / f"{mod}.py"
                    check_ordinary_path(src_file, root=staging_dir)
                    shutil.copy2(src_file, site_packages / src_file.name)
    dist_info = site_packages / f"{package_name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    write_atomic(
        dist_info / "METADATA",
        f"Metadata-Version: 2.1\nName: {package_name}\nVersion: {version}\n".encode("utf-8"),
    )


def build_slot_runtime(
    staging_dir: Path,
    _source: object,
    command: str,
    platform_name: PlatformKind,
) -> BuiltRuntime:
    """Build a real isolated ``.venv`` runtime + runnable entrypoint executable inside ``staging_dir``."""
    check_ordinary_path(staging_dir)
    pkg_name, version, script_target = read_package_metadata(staging_dir / "pyproject.toml")
    import_name = _discover_import_name(staging_dir, pkg_name)

    venv_dir = staging_dir / ".venv"
    venv_cmd = [sys.executable, "-m", "venv", "--without-pip", "--copies", str(venv_dir)]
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

    sp_proc = subprocess.run(
        [str(venv_python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        capture_output=True,
        text=True,
        check=False,
        **no_window_kwargs(),
    )
    if sp_proc.returncode != 0 or not sp_proc.stdout.strip():
        raise RuntimeError(f"Failed to locate slot site-packages: {sp_proc.stderr}")
    site_packages = Path(sp_proc.stdout.strip())
    check_ordinary_path(site_packages, root=staging_dir)
    _install_package_into_site_packages(staging_dir, site_packages, pkg_name, version)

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
        ep_rel = f".venv/bin/{command}"
        ep_body = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'SLOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"\n'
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
    """Mandatory readiness probe verifying built interpreter import AND entrypoint execution."""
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

    clean_env = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "__PYVENV_LAUNCHER__"}
    }
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONUTF8"] = "1"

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


def render_domain_binstubs(
    command: str,
    runtime_root: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> dict[str, str]:
    """Render stable ``PATH`` shims launching the verified slot runtime directly (no ``uv run``)."""
    if not _DOMAIN_RE.fullmatch(command):
        raise ValueError(f"Invalid command name: {command!r}")
    plat = host_platform() if platform_name is None else platform_name
    env_var = command.upper().replace("-", "_") + "_ROOT"
    root_posix = runtime_root.as_posix()
    sh_body = (
        "#!/usr/bin/env bash\n"
        f"# {command} dual-layout binstub (direct verified runtime, keeper-lease aware)\n"
        "set -euo pipefail\n"
        f'root="${{{env_var}:-{root_posix}}}"\n'
        f'slot="$(sed -n \'s/^CURRENT_SLOT=//p\' "$root/{SELECTION_MARKER}" | head -n 1 | tr -d \'\\r\')"\n'
        'if [ -z "$slot" ]; then echo "No active runtime selected" >&2; exit 1; fi\n'
        'slot_dir="$root/versions/$slot"\n'
        f'if [ -x "$slot_dir/.venv/bin/{command}" ]; then\n'
        f'  exec "$slot_dir/.venv/bin/{command}" "$@"\n'
        "fi\n"
        'exec "$slot_dir/.venv/bin/python" -I "$slot_dir/.runtime-bootstrap/run.py" "$@"\n'
    )
    if plat != "win32":
        return {command: sh_body}
    root_win = str(runtime_root).replace("/", "\\")
    cmd_body = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "PYTHONUTF8=1"\r\n'
        f'if "%{env_var}%"=="" set "{env_var}={root_win}"\r\n'
        'set "SLOT="\r\n'
        f'for /f "usebackq tokens=1,2 delims==" %%A in ("%{env_var}%\\{SELECTION_MARKER}") do (\r\n'
        '  if "%%A"=="CURRENT_SLOT" set "SLOT=%%B"\r\n'
        ")\r\n"
        'if "%SLOT%"=="" exit /b 1\r\n'
        f'call "%{env_var}%\\versions\\%SLOT%\\.venv\\Scripts\\{command}.cmd" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )
    ps1_body = (
        f"# {command} dual-layout binstub (direct verified runtime, keeper-lease aware)\n"
        "$env:PYTHONUTF8 = '1'\n"
        f"$root = if ($env:{env_var}) {{ $env:{env_var} }} else {{ '{root_win}' }}\n"
        f"$sel = Join-Path $root '{SELECTION_MARKER}'\n"
        "$slot = (Get-Content $sel | Where-Object { $_ -like 'CURRENT_SLOT=*' } | Select-Object -First 1) -replace '^CURRENT_SLOT=', ''\n"
        "$slot = $slot.Trim()\n"
        "if (-not $slot) { throw 'No active runtime selected' }\n"
        "$slotDir = Join-Path (Join-Path $root 'versions') $slot\n"
        "& (Join-Path $slotDir '.venv\\Scripts\\python.exe') -I (Join-Path $slotDir '.runtime-bootstrap\\run.py') @args\n"
        "exit $LASTEXITCODE\n"
    )
    return {
        f"{command}.cmd": cmd_body,
        f"{command}.ps1": ps1_body,
        command: sh_body,
    }
