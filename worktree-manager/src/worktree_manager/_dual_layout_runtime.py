"""Built-runtime construction, mandatory readiness probing, and locked direct-exec binstubs."""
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
from typing import Any, Literal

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
LEGACY_CURRENT_MARKER = "current-version"
LAUNCHER_SCRIPT = ".runtime-launcher.py"
OPS_LOCK_NAME = ".runtime-ops.lock"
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
        if key not in {"PYTHONPATH", "PYTHONHOME", "__PYVENV_LAUNCHER__"}
    }
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["PYTHONUTF8"] = "1"
    return clean_env


def _render_slot_runner(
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
                        copied_whl = local_deps_dir / f"{len(targets)}-{orig_cand.name}"
                        shutil.copy2(orig_cand, copied_whl)
                        targets.append(copied_whl)
                    elif orig_cand.is_dir() and (orig_cand / "pyproject.toml").is_file():
                        copied_dir = local_deps_dir / f"{len(targets)}-{orig_cand.name}"
                        copy_ordinary_tree(orig_cand, copied_dir)
                        visited_staged.add(copied_dir.resolve())
                        targets.append(copied_dir)
                        queue.append((copied_dir, orig_cand))
    return targets


def _install_into_venv(venv_python: Path, staging_dir: Path, local_targets: list[Path]) -> None:
    """Install ``staging_dir`` and its local/runtime dependency closure into ``venv_python`` via uv."""
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required to install runtime dependencies into a dual-layout slot")
    cmd = [
        uv, "pip", "install",
        "--python", str(venv_python),
        "--link-mode", "copy",
        "--no-config",
        "--no-sources",
    ]
    find_links = os.environ.get("DUAL_LAYOUT_FIND_LINKS") or os.environ.get("PIP_FIND_LINKS")
    if find_links:
        for entry in find_links.split(os.pathsep):
            if entry.strip():
                cmd.extend(["--find-links", entry.strip()])
    if os.environ.get("DUAL_LAYOUT_NO_INDEX") == "1":
        cmd.append("--no-index")
    if os.environ.get("DUAL_LAYOUT_OFFLINE") == "1":
        cmd.append("--offline")
    cmd.extend(str(target) for target in local_targets)
    cmd.append(str(staging_dir))

    env = _clean_subprocess_env()
    env["UV_NO_CONFIG"] = "1"
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
        **no_window_kwargs(),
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

    _install_into_venv(venv_python, staging_dir, local_targets)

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
