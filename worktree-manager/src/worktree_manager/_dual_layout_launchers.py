"""Locked direct-exec slot runner, stable launcher, and PATH binstub renderers."""
from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path
from typing import Literal

from ._dual_layout_fs import COMPLETE_MARKER, LEASE_SCHEMA, check_ordinary_path, is_link_or_reparse_point

PlatformKind = Literal["linux", "win32"]

_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MAX_BINSTUB_BYTES = 262_144

SELECTION_MARKER = "current-selection"
LEGACY_CURRENT_MARKER = "current-version"
LAUNCHER_SCRIPT = ".runtime-launcher.py"
OPS_LOCK_NAME = ".runtime-ops.lock"
LEASES_DIR = ".leases"


_OS_LOCK_HELPERS_SRC = (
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
    "def _try_unlink_unheld_lease(lease_path: Path) -> None:\n"
    "    try:\n"
    "        fd = os.open(str(lease_path), os.O_RDWR)\n"
    "    except OSError:\n"
    "        return\n"
    "    probe = None\n"
    "    try:\n"
    '        probe = os.fdopen(fd, "r+b", buffering=0)\n'
    "        _os_lock(probe, blocking=False)\n"
    "    except OSError:\n"
    "        try:\n"
    "            probe.close() if probe is not None else os.close(fd)\n"
    "        except OSError:\n"
    "            pass\n"
    "        return\n"
    '    if sys.platform == "win32":\n'
    "        _os_unlock(probe)\n"
    "        try:\n"
    "            probe.close()\n"
    "        except OSError:\n"
    "            pass\n"
    "        try:\n"
    "            lease_path.unlink(missing_ok=True)\n"
    "        except OSError:\n"
    "            pass\n"
    "    else:\n"
    "        try:\n"
    "            if os.fstat(probe.fileno()).st_ino == lease_path.lstat().st_ino:\n"
    "                lease_path.unlink(missing_ok=True)\n"
    "        except OSError:\n"
    "            pass\n"
    "        finally:\n"
    "            try:\n"
    "                probe.close()\n"
    "            except OSError:\n"
    "                pass\n\n\n"
    "def _release_owned_lease(stream, lease_path: Path | None) -> None:\n"
    "    if stream is not None:\n"
    '        if sys.platform == "win32":\n'
    "            _os_unlock(stream)\n"
    "        try:\n"
    "            stream.close()\n"
    "        except OSError:\n"
    "            pass\n"
    "    if lease_path is not None:\n"
    "        _try_unlink_unheld_lease(lease_path)\n\n\n"
)


def host_platform() -> PlatformKind:
    return "win32" if os.name == "nt" else "linux"


def render_slot_auto_lease_module() -> str:
    """Render stdlib-only site-packages auto-lease module protecting direct ``python -m`` workers.

    Loaded automatically by ``_dual_layout_slot_lease.pth`` for every Python process
    executing out of a published dual-layout slot's ``.venv`` interpreter (including
    self-spawned ``[python, '-m', '<pkg>', ...]`` children that bypass launchers).
    """
    return (
        '"""Automatic per-process keeper lease for published dual-layout slot venv processes."""\n'
        "from __future__ import annotations\n\n"
        "import atexit\nimport json\nimport os\nimport stat\nimport sys\nimport time\nimport uuid\n"
        "from pathlib import Path\n\n"
        f"_LEASE_SCHEMA = {LEASE_SCHEMA!r}\n"
        f"_OPS_LOCK_NAME = {OPS_LOCK_NAME!r}\n"
        f"_LEASES_DIR = {LEASES_DIR!r}\n"
        f"_COMPLETE_MARKER = {COMPLETE_MARKER!r}\n"
        "_WIN_LOCK_OFFSET = 1 << 30\n"
        "_REPARSE_FLAG = 0x400\n"
        "_LEASE_STATE: tuple[object, Path, int] | None = None\n"
        "_ATEXIT_REGISTERED = False\n"
        "_FORK_REGISTERED = False\n\n\n"
        "def _is_link(path: Path) -> bool:\n"
        "    if path.is_symlink():\n"
        "        return True\n"
        "    try:\n"
        "        info = path.lstat()\n"
        "    except (FileNotFoundError, NotADirectoryError):\n"
        "        return False\n"
        "    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & _REPARSE_FLAG)\n\n\n"
        + _OS_LOCK_HELPERS_SRC
        + "def _locate_published_slot() -> tuple[Path, Path, str] | None:\n"
        "    current = Path(__file__).resolve().parent\n"
        "    venv_dir = None\n"
        "    for cand in (current, *current.parents):\n"
        '        if cand.name == ".venv":\n'
        "            venv_dir = cand\n"
        "            break\n"
        "    if venv_dir is None:\n"
        "        return None\n"
        "    slot_dir = venv_dir.parent\n"
        "    versions_dir = slot_dir.parent\n"
        '    if versions_dir.name != "versions":\n'
        "        return None\n"
        "    runtime_root = versions_dir.parent\n"
        "    if _is_link(runtime_root) or _is_link(versions_dir) or _is_link(slot_dir):\n"
        "        return None\n"
        "    if not (slot_dir / _COMPLETE_MARKER).is_file():\n"
        "        return None\n"
        "    return runtime_root, slot_dir, slot_dir.name\n\n\n"
        "def _close_inherited_lease(stream) -> None:\n"
        "    try:\n"
        "        stream.close()\n"
        "    except OSError:\n"
        "        pass\n\n\n"
        "def _release_lease() -> None:\n"
        "    global _LEASE_STATE\n"
        "    state = _LEASE_STATE\n"
        "    _LEASE_STATE = None\n"
        "    if state is None:\n"
        "        return\n"
        "    stream, lease_path, owner_pid = state\n"
        "    if owner_pid != os.getpid():\n"
        "        _close_inherited_lease(stream)\n"
        "        return\n"
        "    _release_owned_lease(stream, lease_path)\n\n\n"
        "def _after_fork_in_child() -> None:\n"
        "    global _LEASE_STATE\n"
        "    state = _LEASE_STATE\n"
        "    _LEASE_STATE = None\n"
        "    try:\n"
        "        _acquire_auto_lease()\n"
        "    finally:\n"
        "        if state is not None:\n"
        "            _close_inherited_lease(state[0])\n"
        "            _try_unlink_unheld_lease(state[1])\n\n\n"
        "def _acquire_auto_lease() -> None:\n"
        "    global _LEASE_STATE, _ATEXIT_REGISTERED, _FORK_REGISTERED\n"
        "    if _LEASE_STATE is not None:\n"
        "        return\n"
        '    if os.environ.get("DUAL_LAYOUT_DISABLE_AUTO_LEASE") == "1":\n'
        "        return\n"
        "    located = _locate_published_slot()\n"
        "    if located is None:\n"
        "        return\n"
        "    runtime_root, slot_dir, slot_id = located\n"
        "    ops_path = runtime_root / _OPS_LOCK_NAME\n"
        "    if _is_link(ops_path):\n"
        "        return\n"
        "    ops_stream = None\n"
        "    lease_stream = None\n"
        "    lease_path = None\n"
        "    pid = os.getpid()\n"
        "    try:\n"
        "        ops_fd = os.open(str(ops_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '        ops_stream = os.fdopen(ops_fd, "r+b", buffering=0)\n'
        "        _os_lock(ops_stream, blocking=True)\n"
        "        if not slot_dir.is_dir() or not (slot_dir / _COMPLETE_MARKER).is_file():\n"
        "            return\n"
        "        leases_dir = runtime_root / _LEASES_DIR\n"
        "        if _is_link(leases_dir):\n"
        "            return\n"
        "        leases_dir.mkdir(parents=True, exist_ok=True)\n"
        '        lease_path = leases_dir / f"{slot_id}-pid-{pid}-{uuid.uuid4().hex[:8]}.lease"\n'
        "        lfd = os.open(str(lease_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '        lease_stream = os.fdopen(lfd, "r+b", buffering=0)\n'
        '        payload = (json.dumps({"schema": _LEASE_SCHEMA, "slot_id": slot_id, "pid": pid}) + "\\n").encode("utf-8")\n'
        "        lease_stream.seek(0)\n"
        "        lease_stream.write(payload)\n"
        "        lease_stream.flush()\n"
        "        os.fsync(lease_stream.fileno())\n"
        "        _os_lock(lease_stream, blocking=False)\n"
        "        _LEASE_STATE = (lease_stream, lease_path, pid)\n"
        "        if not _ATEXIT_REGISTERED:\n"
        "            atexit.register(_release_lease)\n"
        "            _ATEXIT_REGISTERED = True\n"
        "        if not _FORK_REGISTERED and hasattr(os, 'register_at_fork'):\n"
        "            os.register_at_fork(after_in_child=_after_fork_in_child)\n"
        "            _FORK_REGISTERED = True\n"
        "    except OSError:\n"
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
        "    finally:\n"
        "        if ops_stream is not None:\n"
        "            _os_unlock(ops_stream)\n"
        "            try:\n"
        "                ops_stream.close()\n"
        "            except OSError:\n"
        "                pass\n\n\n"
        "_acquire_auto_lease()\n"
    )


def render_slot_runner(
    *, package_name: str, version: str, import_name: str, script_target: str | None,
) -> str:
    return (
        '"""Keeper-lease-aware slot runtime launcher (invoked by stable launcher or directly)."""\n'
        "from __future__ import annotations\n\n"
        "import ast\nimport importlib\nimport importlib.util\nimport json\nimport os\nimport runpy\n"
        "import sys\nimport time\nimport uuid\n"
        "from contextlib import contextmanager\nfrom pathlib import Path\n\n"
        f"_PACKAGE = {package_name!r}\n"
        f"_VERSION = {version!r}\n"
        f"_IMPORT_NAME = {import_name!r}\n"
        f"_SCRIPT_TARGET = {script_target!r}\n"
        f"_LEASE_SCHEMA = {LEASE_SCHEMA!r}\n"
        f"_OPS_LOCK_NAME = {OPS_LOCK_NAME!r}\n"
        f"_LEASES_DIR = {LEASES_DIR!r}\n"
        "_WIN_LOCK_OFFSET = 1 << 30\n"
        "_ACTIVE_LEASES: list[list[object]] = []\n"
        "_FORK_REGISTERED = False\n\n\n"
        + _OS_LOCK_HELPERS_SRC
        + "def _open_lease(slot: Path):\n"
        "    slot_id = slot.name\n"
        "    runtime_root = slot.parent.parent\n"
        "    ops_path = runtime_root / _OPS_LOCK_NAME\n"
        "    ops_fd = os.open(str(ops_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '    ops_stream = os.fdopen(ops_fd, "r+b", buffering=0)\n'
        "    lease_path = None\n"
        "    lease_stream = None\n"
        "    pid = os.getpid()\n"
        "    try:\n"
        "        _os_lock(ops_stream, blocking=True)\n"
        "        leases_dir = runtime_root / _LEASES_DIR\n"
        "        leases_dir.mkdir(parents=True, exist_ok=True)\n"
        '        lease_path = leases_dir / f"{slot_id}-{pid}-{uuid.uuid4().hex[:8]}.lease"\n'
        "        fd = os.open(str(lease_path), os.O_RDWR | os.O_CREAT, 0o600)\n"
        '        lease_stream = os.fdopen(fd, "r+b", buffering=0)\n'
        '        payload = (json.dumps({"schema": _LEASE_SCHEMA, "slot_id": slot_id, "pid": pid}) + "\\n").encode("utf-8")\n'
        "        lease_stream.seek(0)\n"
        "        lease_stream.write(payload)\n"
        "        lease_stream.flush()\n"
        "        os.fsync(lease_stream.fileno())\n"
        "        _os_lock(lease_stream, blocking=False)\n"
        "        return lease_stream, lease_path, pid\n"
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
        "            pass\n\n\n"
        "def _after_fork_in_child() -> None:\n"
        "    for entry in list(_ACTIVE_LEASES):\n"
        "        old_stream, old_path = entry[0], entry[1]\n"
        "        entry[0] = None\n"
        "        entry[1] = None\n"
        "        entry[2] = None\n"
        "        try:\n"
        "            new_stream, new_path, new_pid = _open_lease(entry[3])\n"
        "            entry[0] = new_stream\n"
        "            entry[1] = new_path\n"
        "            entry[2] = new_pid\n"
        "        except OSError:\n"
        "            pass\n"
        "        finally:\n"
        "            if old_stream is not None:\n"
        "                try:\n"
        "                    old_stream.close()\n"
        "                except OSError:\n"
        "                    pass\n"
        "            if old_path is not None:\n"
        "                _try_unlink_unheld_lease(old_path)\n\n\n"
        "@contextmanager\n"
        "def _keeper_lease(slot: Path):\n"
        "    global _FORK_REGISTERED\n"
        "    if not _FORK_REGISTERED and hasattr(os, 'register_at_fork'):\n"
        "        os.register_at_fork(after_in_child=_after_fork_in_child)\n"
        "        _FORK_REGISTERED = True\n"
        "    lease_stream, lease_path, owner_pid = _open_lease(slot)\n"
        "    entry = [lease_stream, lease_path, owner_pid, slot]\n"
        "    _ACTIVE_LEASES.append(entry)\n"
        "    try:\n"
        "        yield lease_path\n"
        "    finally:\n"
        "        try:\n"
        "            _ACTIVE_LEASES.remove(entry)\n"
        "        except ValueError:\n"
        "            pass\n"
        "        cur_stream, cur_path, cur_pid = entry[0], entry[1], entry[2]\n"
        "        entry[0] = entry[1] = entry[2] = None\n"
        "        if cur_pid != os.getpid():\n"
        "            if cur_stream is not None:\n"
        "                try:\n"
        "                    cur_stream.close()\n"
        "                except OSError:\n"
        "                    pass\n"
        "        else:\n"
        "            _release_owned_lease(cur_stream, cur_path)\n\n\n"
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
        "def _is_main_guard(test: ast.expr) -> bool:\n"
        "    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq) or len(test.comparators) != 1:\n"
        "        return False\n"
        "    left, right = test.left, test.comparators[0]\n"
        '    return ((isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__") or (isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__"))\n\n\n'
        "def _resolve_bound_target(func: ast.expr, bound: dict[str, object]):\n"
        "    if isinstance(func, ast.Name) and func.id in bound:\n"
        "        return func.id, bound[func.id]\n"
        "    if isinstance(func, ast.Attribute):\n"
        "        parts = [func.attr]\n"
        "        cur = func.value\n"
        "        while isinstance(cur, ast.Attribute):\n"
        "            parts.append(cur.attr)\n"
        "            cur = cur.value\n"
        "        if isinstance(cur, ast.Name) and cur.id in bound:\n"
        "            obj = bound[cur.id]\n"
        "            for attr in reversed(parts):\n"
        "                if not hasattr(obj, attr):\n"
        '                    raise RuntimeError(f"Executable module target {cur.id}.{attr} is missing")\n'
        "                obj = getattr(obj, attr)\n"
        '            return ".".join([cur.id, *reversed(parts)]), obj\n'
        "    return None\n\n\n"
        "def _bind_local_assign(target: ast.expr, value: ast.expr | None, bound: dict[str, object]) -> None:\n"
        "    if not isinstance(target, ast.Name):\n"
        "        return\n"
        "    if isinstance(value, ast.Lambda):\n"
        "        bound[target.id] = lambda: None\n"
        "    elif isinstance(value, (ast.Constant, ast.List, ast.Dict, ast.Set, ast.Tuple)):\n"
        "        bound[target.id] = 0\n"
        "    elif value is not None:\n"
        "        resolved = _resolve_bound_target(value, bound)\n"
        "        if resolved is not None:\n"
        "            bound[target.id] = resolved[1]\n"
        "        else:\n"
        "            bound.pop(target.id, None)\n\n\n"
        "def _validate_ast_stmts(stmts, bound: dict[str, object], import_name: str) -> None:\n"
        "    for node in stmts:\n"
        "        if isinstance(node, ast.Import):\n"
        "            for alias in node.names:\n"
        '                bound[alias.asname or alias.name.split(".")[0]] = importlib.import_module(alias.name)\n'
        "        elif isinstance(node, ast.ImportFrom):\n"
        "            lvl = node.level or 0\n"
        '            im = importlib.import_module(("." * lvl) + (node.module or ""), package=import_name) if lvl else (importlib.import_module(node.module) if node.module else None)\n'
        "            if im is None:\n"
        "                continue\n"
        "            for alias in node.names:\n"
        '                if alias.name == "*":\n'
        "                    continue\n"
        '                bound[alias.asname or alias.name] = getattr(im, alias.name) if hasattr(im, alias.name) else importlib.import_module(f"{im.__name__}.{alias.name}")\n'
        "        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):\n"
        "            bound[node.name] = lambda: None\n"
        "        elif isinstance(node, ast.Assign):\n"
        "            for target in node.targets:\n"
        "                _bind_local_assign(target, node.value, bound)\n"
        "        elif isinstance(node, ast.AnnAssign):\n"
        "            _bind_local_assign(node.target, node.value, bound)\n"
        "        elif isinstance(node, ast.If) and _is_main_guard(node.test):\n"
        "            _validate_ast_stmts(node.body, bound, import_name)\n"
        "        elif isinstance(node, ast.Raise):\n"
        "            exc = node.exc\n"
        "            is_sys_exit = (isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == 'SystemExit') or (isinstance(exc, ast.Name) and exc.id == 'SystemExit')\n"
        "            if not is_sys_exit:\n"
        '                raise RuntimeError(f"Executable module fallback {import_name}.__main__ unconditionally raises at top level")\n'
        "            if isinstance(exc, ast.Call) and exc.args and isinstance(exc.args[0], ast.Call):\n"
        "                resolved = _resolve_bound_target(exc.args[0].func, bound)\n"
        "                if resolved is not None and not callable(resolved[1]):\n"
        '                    raise RuntimeError(f"Executable module fallback {import_name}.__main__ target {resolved[0]!r} is not callable")\n'
        "        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):\n"
        "            call = node.value\n"
        "            target_call = call.args[0] if (isinstance(call.func, ast.Attribute) and call.func.attr == 'exit' and call.args and isinstance(call.args[0], ast.Call)) else call\n"
        "            resolved = _resolve_bound_target(target_call.func, bound)\n"
        "            if resolved is not None and not callable(resolved[1]):\n"
        '                raise RuntimeError(f"Executable module fallback {import_name}.__main__ target {resolved[0]!r} is not callable")\n\n\n'
        "def _validate_main_module(import_name: str) -> None:\n"
        '    main_spec = importlib.util.find_spec(f"{import_name}.__main__")\n'
        "    if main_spec is None or main_spec.loader is None:\n"
        '        raise RuntimeError(f"Executable module fallback {import_name}.__main__ is missing")\n'
        "    origin = main_spec.origin\n"
        '    if not origin or origin in {"built-in", "frozen"}:\n'
        "        return\n"
        "    origin_path = Path(origin)\n"
        "    if not origin_path.is_file():\n"
        '        raise RuntimeError(f"Executable module fallback {import_name}.__main__ origin is missing: {origin}")\n'
        '    tree = ast.parse(origin_path.read_text(encoding="utf-8"), filename=origin)\n'
        '    compile(tree, origin, "exec")\n'
        "    _validate_ast_stmts(tree.body, {}, import_name)\n\n\n"
        "def main(argv: list[str] | None = None) -> object:\n"
        "    args = list(sys.argv[1:] if argv is None else argv)\n"
        "    slot = Path(__file__).resolve().parent.parent\n"
        '    if args == ["--dual-layout-probe"]:\n'
        "        mod = importlib.import_module(_IMPORT_NAME)\n"
        "        if _SCRIPT_TARGET is not None:\n"
        "            _resolve_script_callable(_SCRIPT_TARGET)\n"
        '        elif getattr(mod, "__path__", None) is not None:\n'
        "            _validate_main_module(_IMPORT_NAME)\n"
        '        print(json.dumps({"ok": True, "slot": slot.name, "package": _PACKAGE, "version": _VERSION, "module_file": getattr(mod, "__file__", None), "script_target": _SCRIPT_TARGET}))\n'
        "        return 0\n"
        "    with _keeper_lease(slot):\n"
        "        if _SCRIPT_TARGET is not None:\n"
        "            target = _resolve_script_callable(_SCRIPT_TARGET)\n"
        "            sys.argv = [sys.argv[0], *args]\n"
        "            return target()\n"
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
        + _OS_LOCK_HELPERS_SRC
        + "def _read_selected_slot(root: Path) -> str:\n"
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
        "def _has_interactive_console() -> bool:\n"
        '    if sys.platform != "win32":\n'
        "        return True\n"
        "    if sys.stdin is None or sys.stdout is None:\n"
        "        return False\n"
        "    try:\n"
        "        if not (sys.stdin.isatty() and sys.stdout.isatty()):\n"
        "            return False\n"
        "    except (AttributeError, OSError, ValueError):\n"
        "        return False\n"
        "    try:\n"
        "        import ctypes\n"
        "        k32 = ctypes.windll.kernel32\n"
        "        if not k32.GetConsoleCP():\n"
        "            return False\n"
        "        mode = ctypes.c_uint32()\n"
        "        in_h = k32.GetStdHandle(-10)\n"
        "        out_h = k32.GetStdHandle(-11)\n"
        "        return bool(k32.GetConsoleMode(in_h, ctypes.byref(mode)) and k32.GetConsoleMode(out_h, ctypes.byref(mode)))\n"
        "    except (AttributeError, OSError):\n"
        "        return False\n\n\n"
        "def _stream_handle(stream):\n"
        "    if stream is None:\n"
        "        return subprocess.DEVNULL\n"
        "    try:\n"
        "        return stream.fileno()\n"
        "    except (AttributeError, OSError, ValueError):\n"
        "        return subprocess.DEVNULL\n\n\n"
        "def _windows_launch_kwargs() -> dict[str, object]:\n"
        '    if sys.platform != "win32":\n'
        "        return {}\n"
        "    if _has_interactive_console():\n"
        "        return {}\n"
        "    return {\n"
        '        "stdin": _stream_handle(sys.stdin),\n'
        '        "stdout": _stream_handle(sys.stdout),\n'
        '        "stderr": _stream_handle(sys.stderr),\n'
        '        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),\n'
        "    }\n\n\n"
        "def _resolve_slot_command(slot_dir: Path, args: list[str]) -> list[str]:\n"
        '    is_win = sys.platform == "win32"\n'
        '    py_rel = ".venv/Scripts/python.exe" if is_win else ".venv/bin/python"\n'
        "    py_exe = slot_dir / py_rel\n"
        '    bootstrap_dir = slot_dir / ".runtime-bootstrap"\n'
        '    runner = bootstrap_dir / "run.py"\n'
        "    if (\n"
        "        not _is_link(bootstrap_dir)\n"
        "        and runner.is_file()\n"
        "        and not _is_link(runner)\n"
        "        and py_exe.is_file()\n"
        "        and not _is_link(py_exe)\n"
        "    ):\n"
        '        return [str(py_exe), "-I", str(runner), *args]\n'
        "    # Retained legacy versioned-runtime bootstrap acquires its own .retention-leases lease.\n"
        '    legacy_bootstrap = bootstrap_dir / "runtime_launcher.py"\n'
        "    if (\n"
        '        slot_dir.name != "dev"\n'
        "        and not _is_link(bootstrap_dir)\n"
        "        and legacy_bootstrap.is_file()\n"
        "        and not _is_link(legacy_bootstrap)\n"
        "    ):\n"
        "        for py_cand in (py_exe, slot_dir / ('Scripts/python.exe' if is_win else 'bin/python')):\n"
        "            env_root = py_cand.parent.parent\n"
        "            if (\n"
        "                not _is_link(env_root)\n"
        "                and not _is_link(py_cand.parent)\n"
        "                and (not is_win or not _is_link(py_cand))\n"
        "                and py_cand.is_file()\n"
        "            ):\n"
        '                return [str(py_cand), "-I", "-S", "-B", "-X", "utf8", str(legacy_bootstrap), "-m", _IMPORT_FALLBACK, *args]\n'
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
        '        child_env.pop("__PYVENV_LAUNCHER__", None)\n'
        '        child_env["PYTHONNOUSERSITE"] = "1"\n'
        '        child_env["PYTHONUTF8"] = "1"\n'
        "        proc = subprocess.run(cmd, env=child_env, check=False, **_windows_launch_kwargs())\n"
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


def _default_base_python() -> Path:
    """Return the stable base Python executable rather than a removable venv interpreter."""
    current = Path(sys.executable)
    prefix_resolved = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix)
    in_venv = prefix_resolved != base_prefix.resolve()
    base_raw = getattr(sys, "_base_executable", None)
    if isinstance(base_raw, str) and base_raw.strip():
        base_cand = Path(base_raw)
        if base_cand.is_file() and (
            not in_venv or not base_cand.resolve().is_relative_to(prefix_resolved)
        ):
            if os.name == "nt" and base_cand.name.lower() == "pythonw.exe":
                console_py = base_cand.parent / "python.exe"
                if console_py.is_file():
                    return console_py
            return base_cand
    if in_venv:
        exe_name = (
            "python.exe"
            if os.name == "nt" and current.name.lower() == "pythonw.exe"
            else current.name
        )
        base_roots = (Path(sys.base_exec_prefix), base_prefix)
        rel_candidates = (
            (Path("python.exe"), Path(exe_name), Path("Scripts") / "python.exe")
            if os.name == "nt"
            else (
                Path("bin") / exe_name,
                Path("bin") / f"python{sys.version_info.major}.{sys.version_info.minor}",
                Path("bin") / "python3",
                Path("bin") / "python",
            )
        )
        for base_root in base_roots:
            for rel in rel_candidates:
                cand = base_root / rel
                if cand.is_file():
                    return cand
    return current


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
    py_path = _default_base_python() if launcher_python is None else launcher_python
    py_posix = py_path.as_posix()
    root_sh = shlex.quote(root_posix)
    py_sh = shlex.quote(py_posix)
    sh_body = (
        "#!/usr/bin/env bash\n"
        f"# {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\n"
        "set -euo pipefail\n"
        f"default_root={root_sh}\n"
        f'root="${{{env_var}:-$default_root}}"\n'
        f"py={py_sh}\n"
        'if [ ! -x "$py" ]; then py="$(command -v python3 || command -v python)"; fi\n'
        f'exec "$py" -I "$root/{LAUNCHER_SCRIPT}" "$@"\n'
    )
    if plat != "win32":
        return {command: sh_body}
    root_win = str(runtime_root).replace("/", "\\")
    py_win = str(py_path).replace("/", "\\")
    root_cmd = root_win.replace("%", "%%")
    py_cmd = py_win.replace("%", "%%")
    root_ps1 = root_win.replace("'", "''")
    py_ps1 = py_win.replace("'", "''")
    cmd_body = (
        "@echo off\r\n"
        "setlocal EnableExtensions DisableDelayedExpansion\r\n"
        'set "PYTHONUTF8=1"\r\n'
        f"REM {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\r\n"
        f'if "%{env_var}%"=="" set "{env_var}={root_cmd}"\r\n'
        f'set "LAUNCHER_PY={py_cmd}"\r\n'
        'if not exist "%LAUNCHER_PY%" set "LAUNCHER_PY=python"\r\n'
        f'"%LAUNCHER_PY%" -I "%{env_var}%\\{LAUNCHER_SCRIPT}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )
    ps1_body = (
        f"# {command} dual-layout binstub ({SELECTION_MARKER} via locked {LAUNCHER_SCRIPT})\n"
        "$env:PYTHONUTF8 = '1'\n"
        f"$root = if ($env:{env_var}) {{ $env:{env_var} }} else {{ '{root_ps1}' }}\n"
        f"$py = '{py_ps1}'\n"
        "if (-not (Test-Path -LiteralPath $py)) { $py = 'python' }\n"
        f"& $py -I (Join-Path $root '{LAUNCHER_SCRIPT}') @args\n"
        "exit $LASTEXITCODE\n"
    )
    return {
        f"{command}.cmd": cmd_body,
        f"{command}.ps1": ps1_body,
        command: sh_body,
    }


def _normalize_root_str(raw: str) -> str:
    expanded = raw.strip()
    home = str(Path.home())
    userprofile = os.environ.get("USERPROFILE") or home
    for token, repl in (
        ("${HOME}", home),
        ("$HOME", home),
        ("%USERPROFILE%", userprofile),
        ("$env:USERPROFILE", userprofile),
    ):
        if expanded.startswith(token):
            expanded = repl + expanded[len(token):]
            break
    if expanded == "~" or expanded.startswith(("~/", "~\\")):
        expanded = home + expanded[1:]
    if expanded.startswith("\\\\?\\UNC\\"):
        expanded = "\\\\" + expanded[8:]
    elif expanded.startswith("\\\\?\\"):
        expanded = expanded[4:]
    posix = expanded.replace("\\", "/")
    if posix.startswith("/") or (len(posix) >= 3 and posix[1] == ":" and posix[2] == "/"):
        posix = os.path.normpath(posix).replace("\\", "/")
    posix = posix.rstrip("/")
    return posix.lower() if os.name == "nt" else posix


def _same_runtime_root(candidate: str, runtime_root: Path) -> bool:
    if not candidate.strip():
        return False
    expected = {
        _normalize_root_str(str(runtime_root)),
        _normalize_root_str(os.path.abspath(runtime_root)),
        _normalize_root_str(str(runtime_root.resolve())),
    }
    return _normalize_root_str(candidate) in expected


def _extract_embedded_root(text: str, *, env_var: str, suffix: str) -> str | None:
    if suffix == ".cmd":
        match = re.search(
            rf'(?im)^(?:if\s+"%{re.escape(env_var)}%"==""\s+)?set\s+"(?:{re.escape(env_var)}|_ROOT)=([^"\r\n]+)"',
            text,
        )
        return match.group(1).replace("%%", "%") if match else None
    if suffix == ".ps1":
        dual = re.search(
            rf"\$root\s*=\s*if\s*\(\$env:{re.escape(env_var)}\)\s*\{{\s*\$env:{re.escape(env_var)}\s*\}}\s*else\s*\{{\s*'((?:[^'\r\n]|'')+)'\s*\}}",
            text,
        )
        if dual:
            return dual.group(1).replace("''", "'")
        legacy = re.search(r"""(?m)^\$_root\s*=\s*(?:'((?:[^'\r\n]|'')+)'|"([^"\r\n]+)")\s*$""", text)
        if legacy:
            return legacy.group(1).replace("''", "'") if legacy.group(1) is not None else legacy.group(2)
        return None
    default_sh = re.search(r"(?m)^default_root=([^\r\n]+)\r?$", text)
    if default_sh:
        try:
            parts = shlex.split(default_sh.group(1), posix=True)
        except ValueError:
            return None
        return parts[0] if len(parts) == 1 else None
    dual_sh = re.search(rf'(?m)^root="\$\{{{re.escape(env_var)}:-([^"\r\n]+)\}}"\r?$', text)
    if dual_sh:
        return dual_sh.group(1)
    legacy_sh = re.search(r"""(?m)^_root=(?:'([^'\r\n]+)'|"([^"\r\n]+)")\s*\r?$""", text)
    return (legacy_sh.group(1) or legacy_sh.group(2)) if legacy_sh else None


def is_attributable_binstub(
    target: Path,
    *,
    command: str,
    runtime_root: Path,
    _depth: int = 0,
) -> bool:
    """True only when ``target`` is a generated binstub attributable to ``(command, runtime_root)``."""
    if _depth > 1 or not _DOMAIN_RE.fullmatch(command):
        return False
    if is_link_or_reparse_point(target) or not target.is_file():
        return False
    try:
        if target.stat().st_size > _MAX_BINSTUB_BYTES:
            return False
        raw = target.read_bytes()
    except OSError:
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if "\x00" in text:
        return False

    suffix = target.suffix.lower()
    env_var = command.upper().replace("-", "_") + "_ROOT"
    import_name = command.replace("-", "_")

    # 1. Dual-layout binstub generated for this exact (command, runtime_root).
    dual_marker = f"REM {command} dual-layout binstub (" if suffix == ".cmd" else f"# {command} dual-layout binstub ("
    if dual_marker in text:
        embedded = _extract_embedded_root(text, env_var=env_var, suffix=suffix)
        return embedded is not None and _same_runtime_root(embedded, runtime_root)

    # 2. Legacy worktree-manager versioned binstubs targeting this runtime_root.
    if command == "worktree-manager":
        if suffix == ".cmd" and 'set "WORKTREE_MANAGER_ROOT=%USERPROFILE%\\.worktree-manager"' in text and LEGACY_CURRENT_MARKER in text:
            return _same_runtime_root("%USERPROFILE%/.worktree-manager", runtime_root)
        if suffix == ".ps1" and "# worktree-manager binstub (versioned)" in text and 'Join-Path $env:USERPROFILE ".worktree-manager"' in text:
            return _same_runtime_root("$env:USERPROFILE/.worktree-manager", runtime_root)
        if suffix == "" and "# worktree-manager binstub (versioned)" in text and 'root="${root:-$HOME/.worktree-manager}"' in text:
            return _same_runtime_root("$HOME/.worktree-manager", runtime_root)

    # 3. Legacy installer-engine .cmd wrapper delegating strictly to its attributable sibling .ps1.
    if suffix == ".cmd" and f"echo [{command}] binstub not found:" in text:
        ps1_match = re.search(r'(?im)^set\s+"_PS1=([^"\r\n]+)"\s*$', text)
        if ps1_match:
            raw_ps1 = ps1_match.group(1).replace("%~dp0", str(target.parent) + "\\")
            sibling = target.with_suffix(".ps1")
            if _same_runtime_root(raw_ps1, sibling):
                return is_attributable_binstub(
                    sibling, command=command, runtime_root=runtime_root, _depth=_depth + 1,
                )
        return False

    # 4. Legacy installer-engine sh / ps1 / cmd binstubs referencing this exact runtime_root.
    has_legacy_dispatch = (
        ("resolve-runtime.ps1" in text or LEGACY_CURRENT_MARKER in text)
        if suffix == ".ps1"
        else ("resolve-runtime" in text or LEGACY_CURRENT_MARKER in text)
    )
    has_command_identity = (
        f"[{command}]" in text
        or f"-m {import_name}" in text
        or f'"{command}"' in text
        or f"'{command}'" in text
        or f"{env_var}" in text
    )
    if has_legacy_dispatch and has_command_identity:
        embedded = _extract_embedded_root(text, env_var=env_var, suffix=suffix)
        return embedded is not None and _same_runtime_root(embedded, runtime_root)
    return False


def admit_binstub_targets(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> None:
    """Fail closed unless every target command path in ``bin_dir`` is absent or owned by this runtime."""
    if not _DOMAIN_RE.fullmatch(command):
        raise ValueError(f"Invalid command name: {command!r}")
    check_ordinary_path(runtime_root)
    check_ordinary_path(bin_dir)
    for name in render_domain_binstubs(command, runtime_root, platform_name=platform_name):
        target = bin_dir / name
        if not target.exists() and not is_link_or_reparse_point(target):
            continue
        check_ordinary_path(target)
        if not target.is_file():
            raise ValueError(f"Dual-layout target path is not an ordinary file: {target}")
        if not is_attributable_binstub(target, command=command, runtime_root=runtime_root):
            raise ValueError(
                f"Refusing to overwrite foreign command at {target}: "
                f"not attributable to {command} under {runtime_root}"
            )
