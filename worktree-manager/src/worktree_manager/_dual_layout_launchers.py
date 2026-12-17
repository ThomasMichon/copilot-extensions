"""Locked direct-exec slot runner, stable launcher, and PATH binstub renderers."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Literal

from ._dual_layout_fs import LEASE_SCHEMA

PlatformKind = Literal["linux", "win32"]

_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

SELECTION_MARKER = "current-selection"
LEGACY_CURRENT_MARKER = "current-version"
LAUNCHER_SCRIPT = ".runtime-launcher.py"
OPS_LOCK_NAME = ".runtime-ops.lock"
LEASES_DIR = ".leases"


def host_platform() -> PlatformKind:
    return "win32" if os.name == "nt" else "linux"


def render_slot_runner(
    *, package_name: str, version: str, import_name: str, script_target: str | None,
) -> str:
    return (
        '"""Keeper-lease-aware slot runtime launcher (invoked by stable launcher or directly)."""\n'
        "from __future__ import annotations\n\n"
        "import importlib\nimport importlib.util\nimport json\nimport os\nimport runpy\n"
        "import sys\nimport time\nimport uuid\n"
        "from contextlib import contextmanager\nfrom pathlib import Path\n\n"
        f"_PACKAGE = {package_name!r}\n"
        f"_VERSION = {version!r}\n"
        f"_IMPORT_NAME = {import_name!r}\n"
        f"_SCRIPT_TARGET = {script_target!r}\n"
        f"_LEASE_SCHEMA = {LEASE_SCHEMA!r}\n"
        f"_OPS_LOCK_NAME = {OPS_LOCK_NAME!r}\n"
        f"_LEASES_DIR = {LEASES_DIR!r}\n"
        "_WIN_LOCK_OFFSET = 1 << 30\n\n\n"
        "def _os_lock(stream, *, blocking: bool = False, timeout: float = 30.0) -> None:\n"
        "    deadline = time.monotonic() + timeout\n"
        "    delay = 0.005\n"
        "    while True:\n"
        "        try:\n"
        '            if sys.platform == "win32":\n'
        "                import msvcrt\n"
        "                stream.seek(_WIN_LOCK_OFFSET)\n"
        "                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "                stream.seek(0)\n"
        "            else:\n"
        "                import fcntl\n"
        "                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "            return\n"
        "        except OSError:\n"
        "            if not blocking or time.monotonic() >= deadline:\n"
        "                raise\n"
        "            time.sleep(min(delay, max(0.005, deadline - time.monotonic())))\n"
        "            delay = min(delay * 2.0, 0.1)\n\n\n"
        "def _os_unlock(stream) -> None:\n"
        "    try:\n"
        '        if sys.platform == "win32":\n'
        "            import msvcrt\n"
        "            stream.seek(_WIN_LOCK_OFFSET)\n"
        "            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)\n"
        "        else:\n"
        "            import fcntl\n"
        "            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)\n"
        "    except OSError:\n"
        "        pass\n\n\n"
        "@contextmanager\n"
        "def _keeper_lease(slot: Path):\n"
        '    if os.environ.get("DUAL_LAYOUT_LEASE_HELD") == "1":\n'
        "        yield None\n"
        "        return\n"
        "    slot_id = slot.name\n"
        "    runtime_root = slot.parent.parent\n"
        "    ops_path = runtime_root / _OPS_LOCK_NAME\n"
        "    ops_fd = os.open(str(ops_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '    ops_stream = os.fdopen(ops_fd, "r+b", buffering=0)\n'
        "    lease_path = None\n"
        "    lease_stream = None\n"
        "    try:\n"
        "        _os_lock(ops_stream, blocking=True)\n"
        "        leases_dir = runtime_root / _LEASES_DIR\n"
        "        leases_dir.mkdir(parents=True, exist_ok=True)\n"
        '        lease_path = leases_dir / f"{slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}.lease"\n'
        "        fd = os.open(str(lease_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '        lease_stream = os.fdopen(fd, "r+b", buffering=0)\n'
        '        payload = (json.dumps({"schema": _LEASE_SCHEMA, "slot_id": slot_id, "pid": os.getpid()}) + "\\n").encode("utf-8")\n'
        "        lease_stream.seek(0)\n"
        "        lease_stream.write(payload)\n"
        "        lease_stream.flush()\n"
        "        os.fsync(lease_stream.fileno())\n"
        "        _os_lock(lease_stream, blocking=False)\n"
        "    finally:\n"
        "        _os_unlock(ops_stream)\n"
        "        try:\n"
        "            ops_stream.close()\n"
        "        except OSError:\n"
        "            pass\n"
        "    try:\n"
        "        yield lease_path\n"
        "    finally:\n"
        "        if lease_stream is not None:\n"
        "            _os_unlock(lease_stream)\n"
        "            try:\n"
        "                lease_stream.close()\n"
        "            except OSError:\n"
        "                pass\n"
        "        if lease_path is not None:\n"
        "            try:\n"
        "                lease_path.unlink(missing_ok=True)\n"
        "            except OSError:\n"
        "                pass\n\n\n"
        "def _resolve_script_callable(spec: str):\n"
        '    if ":" not in spec:\n'
        '        raise RuntimeError(f"Invalid console-script target: {spec!r}")\n'
        '    mod_name, _, attr_path = spec.partition(":")\n'
        "    if not mod_name.strip() or not attr_path.strip():\n"
        '        raise RuntimeError(f"Invalid console-script target: {spec!r}")\n'
        "    obj = importlib.import_module(mod_name.strip())\n"
        '    for part in attr_path.strip().split("."):\n'
        "        obj = getattr(obj, part)\n"
        "    if not callable(obj):\n"
        '        raise RuntimeError(f"Console-script target {spec!r} is not callable")\n'
        "    return obj\n\n\n"
        "def main(argv: list[str] | None = None) -> int:\n"
        "    args = list(sys.argv[1:] if argv is None else argv)\n"
        "    slot = Path(__file__).resolve().parent.parent\n"
        '    if args == ["--dual-layout-probe"]:\n'
        "        mod = importlib.import_module(_IMPORT_NAME)\n"
        "        if _SCRIPT_TARGET is not None:\n"
        "            _resolve_script_callable(_SCRIPT_TARGET)\n"
        "        else:\n"
        '            main_spec = importlib.util.find_spec(f"{_IMPORT_NAME}.__main__")\n'
        '            if main_spec is None and getattr(mod, "__path__", None) is not None:\n'
        '                raise RuntimeError(f"Executable module fallback {_IMPORT_NAME}.__main__ is missing")\n'
        "            if main_spec is not None:\n"
        '                importlib.import_module(f"{_IMPORT_NAME}.__main__")\n'
        '        print(json.dumps({"ok": True, "slot": slot.name, "package": _PACKAGE, "version": _VERSION, "module_file": getattr(mod, "__file__", None), "script_target": _SCRIPT_TARGET}))\n'
        "        return 0\n"
        "    with _keeper_lease(slot):\n"
        "        if _SCRIPT_TARGET is not None:\n"
        "            target = _resolve_script_callable(_SCRIPT_TARGET)\n"
        "            sys.argv = [sys.argv[0], *args]\n"
        "            rc = target()\n"
        "            return int(rc) if isinstance(rc, int) else 0\n"
        "        sys.argv = [sys.argv[0], *args]\n"
        '        runpy.run_module(_IMPORT_NAME, run_name="__main__")\n'
        "        return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def render_stable_launcher(command: str) -> str:
    """Render the stable ``.runtime-launcher.py`` that locks selection + keeper lease atomically.

    Holds ``.runtime-ops.lock`` while reading ``current-selection`` (falling back to
    legacy ``current-version`` during first-time upgrades), validating the slot, and
    writing+locking its keeper lease file; releases ``.runtime-ops.lock`` before
    executing the slot runtime while retaining the keeper lease until process exit.
    """
    if not _DOMAIN_RE.fullmatch(command):
        raise ValueError(f"Invalid command name: {command!r}")
    import_fallback = command.replace("-", "_")
    return (
        '"""Stable locked runtime launcher coordinating selection and keeper-lease custody."""\n'
        "from __future__ import annotations\n\n"
        "import json\nimport os\nimport re\nimport stat\nimport subprocess\n"
        "import sys\nimport time\nimport uuid\nfrom pathlib import Path\n\n"
        f"_COMMAND = {command!r}\n"
        f"_IMPORT_FALLBACK = {import_fallback!r}\n"
        f"_SELECTION_MARKER = {SELECTION_MARKER!r}\n"
        f"_LEGACY_MARKER = {LEGACY_CURRENT_MARKER!r}\n"
        f"_OPS_LOCK_NAME = {OPS_LOCK_NAME!r}\n"
        f"_LEASES_DIR = {LEASES_DIR!r}\n"
        f"_LEASE_SCHEMA = {LEASE_SCHEMA!r}\n"
        '_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")\n'
        "_WIN_LOCK_OFFSET = 1 << 30\n"
        "_REPARSE_FLAG = 0x400\n\n\n"
        "def _is_link(path: Path) -> bool:\n"
        "    if path.is_symlink():\n"
        "        return True\n"
        "    try:\n"
        "        info = path.lstat()\n"
        "    except (FileNotFoundError, NotADirectoryError):\n"
        "        return False\n"
        "    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & _REPARSE_FLAG)\n\n\n"
        "def _os_lock(stream, *, blocking: bool, timeout: float = 30.0) -> None:\n"
        "    deadline = time.monotonic() + timeout\n"
        "    delay = 0.005\n"
        "    while True:\n"
        "        try:\n"
        '            if sys.platform == "win32":\n'
        "                import msvcrt\n"
        "                stream.seek(_WIN_LOCK_OFFSET)\n"
        "                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "                stream.seek(0)\n"
        "            else:\n"
        "                import fcntl\n"
        "                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "            return\n"
        "        except OSError:\n"
        "            if not blocking or time.monotonic() >= deadline:\n"
        "                raise\n"
        "            time.sleep(min(delay, max(0.005, deadline - time.monotonic())))\n"
        "            delay = min(delay * 2.0, 0.1)\n\n\n"
        "def _os_unlock(stream) -> None:\n"
        "    try:\n"
        '        if sys.platform == "win32":\n'
        "            import msvcrt\n"
        "            stream.seek(_WIN_LOCK_OFFSET)\n"
        "            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)\n"
        "        else:\n"
        "            import fcntl\n"
        "            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)\n"
        "    except OSError:\n"
        "        pass\n\n\n"
        "def _read_selected_slot(root: Path) -> str:\n"
        "    sel = root / _SELECTION_MARKER\n"
        "    slot = ''\n"
        "    if sel.exists() or _is_link(sel):\n"
        "        if _is_link(sel) or not sel.is_file():\n"
        '            raise RuntimeError(f"Selection marker is not an ordinary file: {sel}")\n'
        '        for line in sel.read_text(encoding="utf-8").splitlines():\n'
        '            key, sep, val = line.partition("=")\n'
        '            if sep and key == "CURRENT_SLOT" and val.strip():\n'
        "                slot = val.strip()\n"
        "                break\n"
        "    else:\n"
        "        legacy = root / _LEGACY_MARKER\n"
        "        if legacy.exists() or _is_link(legacy):\n"
        "            if _is_link(legacy) or not legacy.is_file():\n"
        '                raise RuntimeError(f"Legacy marker is not an ordinary file: {legacy}")\n'
        '            slot = legacy.read_text(encoding="utf-8").strip()\n'
        '    if not slot or not _SLOT_ID_RE.fullmatch(slot) or slot.endswith("."):\n'
        '        raise RuntimeError("No active runtime selected")\n'
        "    return slot\n\n\n"
        "def _resolve_slot_command(slot_dir: Path, args: list[str]) -> list[str]:\n"
        '    is_win = sys.platform == "win32"\n'
        '    py_rel = ".venv/Scripts/python.exe" if is_win else ".venv/bin/python"\n'
        "    py_exe = slot_dir / py_rel\n"
        '    runner = slot_dir / ".runtime-bootstrap" / "run.py"\n'
        "    if runner.is_file() and not _is_link(runner) and py_exe.is_file() and not _is_link(py_exe):\n"
        '        return [str(py_exe), "-I", str(runner), *args]\n'
        "    # Legacy incumbent fallback when current-selection has not been committed yet.\n"
        "    legacy_candidates = (\n"
        '        [slot_dir / ".venv/Scripts" / f"{_COMMAND}.exe", slot_dir / ".venv/Scripts" / f"{_COMMAND}.cmd",\n'
        '         slot_dir / "Scripts" / f"{_COMMAND}.exe", slot_dir / "Scripts" / f"{_COMMAND}.cmd"]\n'
        "        if is_win else\n"
        '        [slot_dir / ".venv/bin" / _COMMAND, slot_dir / "bin" / _COMMAND]\n'
        "    )\n"
        "    for cand in legacy_candidates:\n"
        "        if cand.is_file() and not _is_link(cand):\n"
        '            if is_win and cand.suffix.lower() in {".cmd", ".bat"}:\n'
        '                return [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(cand), *args]\n'
        "            return [str(cand), *args]\n"
        "    for py_cand in (py_exe, slot_dir / ('Scripts/python.exe' if is_win else 'bin/python')):\n"
        "        if py_cand.is_file() and not _is_link(py_cand):\n"
        '            return [str(py_cand), "-I", "-m", _IMPORT_FALLBACK, *args]\n'
        '    raise RuntimeError(f"Selected runtime slot has no runnable entrypoint: {slot_dir}")\n\n\n'
        "def main(argv: list[str] | None = None) -> int:\n"
        "    args = list(sys.argv[1:] if argv is None else argv)\n"
        "    root = Path(__file__).resolve().parent\n"
        "    ops_path = root / _OPS_LOCK_NAME\n"
        "    ops_fd = os.open(str(ops_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '    ops_stream = os.fdopen(ops_fd, "r+b", buffering=0)\n'
        "    lease_path = None\n"
        "    lease_stream = None\n"
        "    cmd: list[str] = []\n"
        "    try:\n"
        "        _os_lock(ops_stream, blocking=True)\n"
        "        slot_id = _read_selected_slot(root)\n"
        '        versions_dir = root / "versions"\n'
        "        slot_dir = versions_dir / slot_id\n"
        "        if _is_link(versions_dir) or _is_link(slot_dir) or not slot_dir.is_dir():\n"
        '            raise RuntimeError(f"Selected runtime slot is missing or invalid: {slot_dir}")\n'
        "        cmd = _resolve_slot_command(slot_dir, args)\n"
        "        leases_dir = root / _LEASES_DIR\n"
        "        leases_dir.mkdir(parents=True, exist_ok=True)\n"
        '        lease_path = leases_dir / f"{slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}.lease"\n'
        "        lfd = os.open(str(lease_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '        lease_stream = os.fdopen(lfd, "r+b", buffering=0)\n'
        '        payload = (json.dumps({"schema": _LEASE_SCHEMA, "slot_id": slot_id, "pid": os.getpid()}) + "\\n").encode("utf-8")\n'
        "        lease_stream.seek(0)\n"
        "        lease_stream.write(payload)\n"
        "        lease_stream.flush()\n"
        "        os.fsync(lease_stream.fileno())\n"
        "        _os_lock(lease_stream, blocking=False)\n"
        "    except BaseException:\n"
        "        if lease_stream is not None:\n"
        "            _os_unlock(lease_stream)\n"
        "            try:\n"
        "                lease_stream.close()\n"
        "            except OSError:\n"
        "                pass\n"
        "        if lease_path is not None:\n"
        "            try:\n"
        "                lease_path.unlink(missing_ok=True)\n"
        "            except OSError:\n"
        "                pass\n"
        "        raise\n"
        "    finally:\n"
        "        _os_unlock(ops_stream)\n"
        "        try:\n"
        "            ops_stream.close()\n"
        "        except OSError:\n"
        "            pass\n"
        "    try:\n"
        "        child_env = dict(os.environ)\n"
        '        child_env["DUAL_LAYOUT_LEASE_HELD"] = "1"\n'
        '        child_env["PYTHONNOUSERSITE"] = "1"\n'
        '        child_env["PYTHONUTF8"] = "1"\n'
        "        proc = subprocess.run(cmd, env=child_env, check=False)\n"
        "        return int(proc.returncode)\n"
        "    finally:\n"
        "        if lease_stream is not None:\n"
        "            _os_unlock(lease_stream)\n"
        "            try:\n"
        "                lease_stream.close()\n"
        "            except OSError:\n"
        "                pass\n"
        "        if lease_path is not None:\n"
        "            try:\n"
        "                lease_path.unlink(missing_ok=True)\n"
        "            except OSError:\n"
        "                pass\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def render_domain_binstubs(
    command: str,
    runtime_root: Path,
    *,
    platform_name: PlatformKind | None = None,
    launcher_python: Path | None = None,
) -> dict[str, str]:
    """Render stable ``PATH`` shims invoking the locked ``.runtime-launcher.py`` (no ``uv run``)."""
    if not _DOMAIN_RE.fullmatch(command):
        raise ValueError(f"Invalid command name: {command!r}")
    plat = host_platform() if platform_name is None else platform_name
    env_var = command.upper().replace("-", "_") + "_ROOT"
    root_posix = runtime_root.as_posix()
    py_path = Path(sys.executable) if launcher_python is None else launcher_python
    py_posix = py_path.as_posix()
    sh_body = (
        "#!/usr/bin/env bash\n"
        f"# {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\n"
        "set -euo pipefail\n"
        f'root="${{{env_var}:-{root_posix}}}"\n'
        f'py="{py_posix}"\n'
        'if [ ! -x "$py" ]; then py="$(command -v python3 || command -v python)"; fi\n'
        f'exec "$py" -I "$root/{LAUNCHER_SCRIPT}" "$@"\n'
    )
    if plat != "win32":
        return {command: sh_body}
    root_win = str(runtime_root).replace("/", "\\")
    py_win = str(py_path).replace("/", "\\")
    cmd_body = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "PYTHONUTF8=1"\r\n'
        f"REM {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\r\n"
        f'if "%{env_var}%"=="" set "{env_var}={root_win}"\r\n'
        f'set "LAUNCHER_PY={py_win}"\r\n'
        'if not exist "%LAUNCHER_PY%" set "LAUNCHER_PY=python"\r\n'
        f'"%LAUNCHER_PY%" -I "%{env_var}%\\{LAUNCHER_SCRIPT}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )
    ps1_body = (
        f"# {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\n"
        "$env:PYTHONUTF8 = '1'\n"
        f"$root = if ($env:{env_var}) {{ $env:{env_var} }} else {{ '{root_win}' }}\n"
        f"$py = '{py_win}'\n"
        "if (-not (Test-Path -LiteralPath $py)) { $py = 'python' }\n"
        f"& $py -I (Join-Path $root '{LAUNCHER_SCRIPT}') @args\n"
        "exit $LASTEXITCODE\n"
    )
    return {
        f"{command}.cmd": cmd_body,
        f"{command}.ps1": ps1_body,
        command: sh_body,
    }
