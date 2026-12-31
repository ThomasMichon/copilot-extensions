"""Filesystem safety, reparse-point rejection, hashing, and locking for dual-layout runtimes."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from single_instance_lease import OperationLock, OperationLockedError

_REPARSE_POINT_FLAG = 0x400  # Windows FILE_ATTRIBUTE_REPARSE_POINT
_OPS_LOCK_NAME = ".runtime-ops.lock"
_LIFECYCLE_LOCK_NAME = ".runtime-lifecycle.lock"
LEASE_SCHEMA = "copilot-extensions.dual-layout-lease"
COMPLETE_MARKER = ".install-complete.json"
STAGE_SLOT_MARKER = ".slot-id"

AST_VALIDATION_HELPERS_SRC = (
    "_UNKNOWN = object()\n\n\n"
    "def _is_main_guard(test: ast.expr) -> bool:\n"
    "    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq) or len(test.comparators) != 1:\n"
    "        return False\n"
    "    left, right = test.left, test.comparators[0]\n"
    "    return (\n"
    '        (isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__")\n'
    '        or (isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__")\n'
    "    )\n\n\n"
    "def _resolve_call_target(func: ast.expr, bound: dict[str, object], *, require_defined: bool = False, label: str = 'Entrypoint'):\n"
    "    import builtins\n"
    "    if isinstance(func, ast.Name):\n"
    "        if func.id in bound:\n"
    "            return func.id, bound[func.id]\n"
    "        if func.id in builtins.__dict__:\n"
    "            return func.id, builtins.__dict__[func.id]\n"
    "        if require_defined:\n"
    '            raise RuntimeError(f"{label} references undefined target {func.id!r}")\n'
    "        return None\n"
    "    if isinstance(func, ast.Attribute):\n"
    "        parts = [func.attr]\n"
    "        cur = func.value\n"
    "        while isinstance(cur, ast.Attribute):\n"
    "            parts.append(cur.attr)\n"
    "            cur = cur.value\n"
    "        if isinstance(cur, ast.Name):\n"
    "            if cur.id in bound:\n"
    "                obj = bound[cur.id]\n"
    "            elif cur.id in builtins.__dict__:\n"
    "                obj = builtins.__dict__[cur.id]\n"
    "            elif require_defined:\n"
    '                raise RuntimeError(f"{label} references undefined target {cur.id!r}")\n'
    "            else:\n"
    "                return None\n"
    "            if obj is _UNKNOWN:\n"
    '                return ".".join([cur.id, *reversed(parts)]), _UNKNOWN\n'
    "            for attr in reversed(parts):\n"
    "                if obj is _UNKNOWN:\n"
    '                    return ".".join([cur.id, *reversed(parts)]), _UNKNOWN\n'
    "                if not hasattr(obj, attr):\n"
    '                    raise RuntimeError(f"{label} target {cur.id}.{attr} is missing")\n'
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
    "        if isinstance(value, (ast.Name, ast.Attribute)):\n"
    "            resolved = _resolve_call_target(value, bound)\n"
    "            bound[target.id] = resolved[1] if resolved is not None else _UNKNOWN\n"
    "        else:\n"
    "            bound[target.id] = _UNKNOWN\n\n\n"
    "def _eval_static_cond(test: ast.expr) -> bool | None:\n"
    "    import os as _os\n"
    "    def _static_val(expr: ast.expr) -> tuple[bool, object]:\n"
    "        if isinstance(expr, ast.Constant):\n"
    "            return True, expr.value\n"
    "        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):\n"
    "            items = []\n"
    "            for el in expr.elts:\n"
    "                ok, v = _static_val(el)\n"
    "                if not ok:\n"
    "                    return False, None\n"
    "                items.append(v)\n"
    "            return True, tuple(items)\n"
    "        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):\n"
    '            if expr.value.id == "sys" and expr.attr in {"platform", "version_info"}:\n'
    "                return True, getattr(sys, expr.attr)\n"
    '            if expr.value.id == "os" and expr.attr == "name":\n'
    "                return True, _os.name\n"
    "        if (\n"
    "            isinstance(expr, ast.Call)\n"
    "            and isinstance(expr.func, ast.Attribute)\n"
    '            and expr.func.attr == "startswith"\n'
    "            and len(expr.args) == 1\n"
    "            and not expr.keywords\n"
    "        ):\n"
    "            ok_r, recv = _static_val(expr.func.value)\n"
    "            ok_a, arg = _static_val(expr.args[0])\n"
    "            if ok_r and ok_a and isinstance(recv, str) and isinstance(arg, (str, tuple)):\n"
    "                return True, recv.startswith(arg)\n"
    "        return False, None\n"
    "    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):\n"
    "        inner = _eval_static_cond(test.operand)\n"
    "        return (not inner) if inner is not None else None\n"
    "    if isinstance(test, ast.BoolOp) and isinstance(test.op, (ast.And, ast.Or)):\n"
    "        vals = [_eval_static_cond(v) for v in test.values]\n"
    "        if isinstance(test.op, ast.And):\n"
    "            if any(v is False for v in vals):\n"
    "                return False\n"
    "            return True if all(v is True for v in vals) else None\n"
    "        if any(v is True for v in vals):\n"
    "            return True\n"
    "        return False if all(v is False for v in vals) else None\n"
    "    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:\n"
    "        ok_l, left = _static_val(test.left)\n"
    "        ok_r, right = _static_val(test.comparators[0])\n"
    "        if ok_l and ok_r:\n"
    "            op = test.ops[0]\n"
    "            try:\n"
    "                if isinstance(op, ast.Eq): return bool(left == right)\n"
    "                if isinstance(op, ast.NotEq): return bool(left != right)\n"
    "                if isinstance(op, ast.Lt): return bool(left < right)\n"
    "                if isinstance(op, ast.LtE): return bool(left <= right)\n"
    "                if isinstance(op, ast.Gt): return bool(left > right)\n"
    "                if isinstance(op, ast.GtE): return bool(left >= right)\n"
    "                if isinstance(op, ast.In): return bool(left in right)\n"
    "                if isinstance(op, ast.NotIn): return bool(left not in right)\n"
    "            except TypeError:\n"
    "                return None\n"
    "    ok_s, val = _static_val(test)\n"
    "    return bool(val) if ok_s else None\n\n\n"
    "def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:\n"
    "    if handler.type is None:\n"
    "        return True\n"
    "    names = [handler.type] if not isinstance(handler.type, ast.Tuple) else list(handler.type.elts)\n"
    '    return any(isinstance(el, ast.Name) and el.id in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"} for el in names)\n\n\n'
    "def _validate_ast_block(stmts, bound: dict[str, object], *, pkg: str | None, label: str, reject_top_raise: bool = False) -> None:\n"
    "    for n in stmts:\n"
    "        if isinstance(n, ast.Import):\n"
    "            for a in n.names:\n"
    "                mod = importlib.import_module(a.name)\n"
    "                if a.asname:\n"
    "                    bound[a.asname] = mod\n"
    "                else:\n"
    '                    root_name = a.name.split(".", 1)[0]\n'
    "                    bound[root_name] = sys.modules[root_name]\n"
    "        elif isinstance(n, ast.ImportFrom):\n"
    "            lvl = n.level or 0\n"
    '            im = importlib.import_module(("." * lvl) + (n.module or ""), package=pkg) if lvl else (importlib.import_module(n.module) if n.module else None)\n'
    "            if im is None:\n"
    "                continue\n"
    "            for a in n.names:\n"
    '                if a.name == "*":\n'
    "                    continue\n"
    '                bound[a.asname or a.name] = getattr(im, a.name) if hasattr(im, a.name) else importlib.import_module(f"{im.__name__}.{a.name}")\n'
    "        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):\n"
    "            bound[n.name] = lambda: None\n"
    "        elif isinstance(n, ast.ClassDef):\n"
    "            bound[n.name] = _UNKNOWN\n"
    "        elif isinstance(n, ast.Assign):\n"
    "            for target in n.targets:\n"
    "                _bind_local_assign(target, n.value, bound)\n"
    "        elif isinstance(n, ast.AnnAssign):\n"
    "            _bind_local_assign(n.target, n.value, bound)\n"
    "        elif isinstance(n, ast.If):\n"
    "            if _is_main_guard(n.test):\n"
    "                _validate_ast_block(n.body, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "            else:\n"
    "                cond = _eval_static_cond(n.test)\n"
    "                if cond is True:\n"
    "                    _validate_ast_block(n.body, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "                elif cond is False:\n"
    "                    _validate_ast_block(n.orelse, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "                else:\n"
    "                    for branch in (n.body, n.orelse):\n"
    "                        if not branch:\n"
    "                            continue\n"
    "                        branch_bound = dict(bound)\n"
    "                        try:\n"
    "                            _validate_ast_block(branch, branch_bound, pkg=pkg, label=label, reject_top_raise=False)\n"
    "                            bound.update(branch_bound)\n"
    "                        except ImportError:\n"
    "                            pass\n"
    "        elif isinstance(n, ast.Try):\n"
    "            try_bound = dict(bound)\n"
    "            try:\n"
    "                _validate_ast_block(n.body, try_bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "            except ImportError:\n"
    "                matched = next((h for h in n.handlers if _handler_catches_import_error(h)), None)\n"
    "                if matched is None:\n"
    "                    raise\n"
    "                _validate_ast_block(matched.body, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "            else:\n"
    "                bound.update(try_bound)\n"
    "                _validate_ast_block(n.orelse, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "            _validate_ast_block(n.finalbody, bound, pkg=pkg, label=label, reject_top_raise=reject_top_raise)\n"
    "        elif isinstance(n, ast.Raise):\n"
    "            exc = n.exc\n"
    "            is_sys_exit = (\n"
    "                isinstance(exc, ast.Call)\n"
    "                and isinstance(exc.func, ast.Name)\n"
    '                and exc.func.id == "SystemExit"\n'
    '            ) or (isinstance(exc, ast.Name) and exc.id == "SystemExit")\n'
    "            if reject_top_raise and not is_sys_exit:\n"
    '                raise RuntimeError(f"{label} unconditionally raises at top level")\n'
    "            if isinstance(exc, ast.Call) and exc.args and isinstance(exc.args[0], ast.Call):\n"
    "                resolved = _resolve_call_target(exc.args[0].func, bound, require_defined=True, label=label)\n"
    "                if resolved is not None and resolved[1] is not _UNKNOWN and not callable(resolved[1]):\n"
    '                    raise RuntimeError(f"{label} target {resolved[0]!r} is not callable")\n'
    "        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):\n"
    "            call = n.value\n"
    "            outer = _resolve_call_target(call.func, bound, require_defined=True, label=label)\n"
    "            if outer is not None and outer[1] is not _UNKNOWN and not callable(outer[1]):\n"
    '                raise RuntimeError(f"{label} target {outer[0]!r} is not callable")\n'
    '            is_exit_call = ((isinstance(call.func, ast.Attribute) and call.func.attr == "exit") or (isinstance(call.func, ast.Name) and call.func.id == "exit"))\n'
    "            if is_exit_call and call.args and isinstance(call.args[0], ast.Call):\n"
    "                inner = _resolve_call_target(call.args[0].func, bound, require_defined=True, label=label)\n"
    "                if inner is not None and inner[1] is not _UNKNOWN and not callable(inner[1]):\n"
    '                    raise RuntimeError(f"{label} target {inner[0]!r} is not callable")\n\n\n'
)

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".test-runs",
    "build",
    "dist",
})
DEFAULT_IGNORE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")


def is_link_or_reparse_point(path: Path) -> bool:
    """True when ``path`` is a POSIX symlink or Windows junction/reparse point."""
    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if getattr(exc, "winerror", None) == 123:
            normalized = Path(os.path.normpath(str(path)))
            if normalized != path:
                return is_link_or_reparse_point(normalized)
            return False
        raise
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_FLAG)
    )


def check_ordinary_path(path: Path, *, root: Path | None = None) -> None:
    """Verify ``path`` has no parent traversal, links/reparse points, or root escape."""
    if ".." in path.parts:
        raise ValueError(f"Dual-layout path must not contain parent traversal: {path}")
    if root is not None:
        if ".." in root.parts:
            raise ValueError(f"Dual-layout root must not contain parent traversal: {root}")
        check_ordinary_path(root)
        root_resolved = root.resolve()
        current = path
        while True:
            if is_link_or_reparse_point(current):
                raise ValueError(
                    f"Dual-layout path must not traverse links or reparse points: {current}"
                )
            if current == root or current.parent == current:
                break
            current = current.parent
        resolved = path.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise ValueError(f"Dual-layout path escapes root {root}: {path}")
        return
    for candidate in reversed((path, *path.parents)):
        if is_link_or_reparse_point(candidate):
            raise ValueError(
                f"Dual-layout path must not traverse links or reparse points: {candidate}"
            )


def _is_ignored_dir(name: str, ignore_dir_names: frozenset[str]) -> bool:
    return name in ignore_dir_names or name.endswith(".egg-info")


def _is_ignored_file(name: str, ignore_suffixes: tuple[str, ...]) -> bool:
    return name.endswith(ignore_suffixes)


def assert_tree_has_no_links(
    tree: Path,
    *,
    ignore_dir_names: frozenset[str] = DEFAULT_IGNORE_DIRS,
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES,
) -> None:
    """Walk ``tree`` (without following links) and fail closed on any link or reparse point."""
    if is_link_or_reparse_point(tree):
        raise ValueError(f"Dual-layout tree root is a link or reparse point: {tree}")
    if not tree.is_dir():
        raise ValueError(f"Dual-layout tree root is not a directory: {tree}")
    pending = [tree]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                entry_path = Path(entry.path)
                if is_link_or_reparse_point(entry_path):
                    raise ValueError(
                        f"Dual-layout tree contains a link or reparse point: {entry_path}"
                    )
                if entry.is_dir(follow_symlinks=False):
                    if _is_ignored_dir(entry.name, ignore_dir_names):
                        continue
                    pending.append(entry_path)
                else:
                    if _is_ignored_file(entry.name, ignore_suffixes):
                        continue
                    info = entry_path.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError(
                            f"Dual-layout tree contains a non-ordinary entry: {entry_path}"
                        )


def hash_ordinary_tree(
    tree: Path,
    *,
    ignore_dir_names: frozenset[str] = DEFAULT_IGNORE_DIRS,
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES,
) -> str:
    """Compute a deterministic SHA-256 digest over every ordinary file in ``tree``."""
    assert_tree_has_no_links(
        tree,
        ignore_dir_names=ignore_dir_names,
        ignore_suffixes=ignore_suffixes,
    )
    hasher = hashlib.sha256()
    files: list[Path] = []
    pending = [tree]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                entry_path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if not _is_ignored_dir(entry.name, ignore_dir_names):
                        pending.append(entry_path)
                elif not _is_ignored_file(entry.name, ignore_suffixes):
                    files.append(entry_path)
    for file_path in sorted(files, key=lambda p: p.relative_to(tree).as_posix()):
        rel = file_path.relative_to(tree).as_posix().encode("utf-8")
        data = file_path.read_bytes()
        hasher.update(rel)
        hasher.update(b"\0")
        hasher.update(str(len(data)).encode("ascii"))
        hasher.update(b":")
        hasher.update(data)
        hasher.update(b"\n")
    return hasher.hexdigest()


def hash_source_closure(
    primary: Path,
    external_deps: tuple[tuple[str, Path], ...],
    *,
    ignore_dir_names: frozenset[str] = DEFAULT_IGNORE_DIRS,
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES,
) -> str:
    """Compute a deterministic SHA-256 digest over ``primary`` and its local dependency closure."""
    primary_digest = hash_ordinary_tree(
        primary,
        ignore_dir_names=ignore_dir_names,
        ignore_suffixes=ignore_suffixes,
    )
    if not external_deps:
        return primary_digest
    hasher = hashlib.sha256()
    hasher.update(b"primary\0")
    hasher.update(primary_digest.encode("ascii"))
    hasher.update(b"\n")
    for rel_key, dep_path in sorted(external_deps, key=lambda item: item[0]):
        check_ordinary_path(dep_path)
        if dep_path.is_dir():
            dep_digest = hash_ordinary_tree(
                dep_path,
                ignore_dir_names=ignore_dir_names,
                ignore_suffixes=ignore_suffixes,
            )
        elif dep_path.is_file():
            dep_digest = hashlib.sha256(dep_path.read_bytes()).hexdigest()
        else:
            raise ValueError(
                f"Dual-layout dependency is not an ordinary file or directory: {dep_path}"
            )
        hasher.update(b"dep\0")
        hasher.update(rel_key.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(dep_digest.encode("ascii"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def copy_ordinary_tree(
    source: Path,
    dest: Path,
    *,
    ignore_dir_names: frozenset[str] = DEFAULT_IGNORE_DIRS,
    ignore_suffixes: tuple[str, ...] = DEFAULT_IGNORE_SUFFIXES,
    dirs_exist_ok: bool = False,
) -> None:
    """Pre-validate zero links/reparse points across ``source``, then copy into ``dest``."""
    check_ordinary_path(source)
    check_ordinary_path(dest)
    assert_tree_has_no_links(
        source,
        ignore_dir_names=ignore_dir_names,
        ignore_suffixes=ignore_suffixes,
    )

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            entry = Path(directory) / name
            if is_link_or_reparse_point(entry):
                raise ValueError(
                    f"Dual-layout source mutated to link or reparse point during copy: {entry}"
                )
            if entry.is_dir():
                if _is_ignored_dir(name, ignore_dir_names):
                    ignored.add(name)
            elif _is_ignored_file(name, ignore_suffixes):
                ignored.add(name)
        return ignored

    shutil.copytree(source, dest, ignore=_ignore, symlinks=False, dirs_exist_ok=dirs_exist_ok)


def _unlink_link_only(link_path: Path) -> None:
    """Remove a symlink or Windows junction entry itself without following its target."""
    if link_path.is_symlink():
        try:
            link_path.unlink()
            return
        except OSError:
            if os.name == "nt":
                os.rmdir(link_path)
                return
            raise
    if os.name == "nt":
        try:
            os.rmdir(link_path)
            return
        except OSError:
            pass
    link_path.unlink()


def _unlink_ordinary_file(file_path: Path) -> None:
    try:
        file_path.unlink()
    except PermissionError:
        if os.name == "nt":
            os.chmod(file_path, stat.S_IWRITE)
            file_path.unlink()
            return
        raise


def remove_ordinary_tree(tree: Path, *, root: Path) -> None:
    """Verify ``root``/ancestors/``tree`` are ordinary, then remove without following descendant links.

    Preserves strict root and ancestor link/reparse-point rejection while safely unlinking
    builder-owned descendant symlinks (such as Linux ``.venv/lib64 -> lib``) without following them.
    """
    check_ordinary_path(tree, root=root)
    if not tree.exists():
        return
    if not tree.is_dir():
        _unlink_ordinary_file(tree)
        return
    stack: list[tuple[Path, bool]] = [(tree, False)]
    while stack:
        current, visited = stack.pop()
        if visited:
            try:
                os.rmdir(current)
            except PermissionError:
                if os.name == "nt":
                    os.chmod(current, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                    os.rmdir(current)
                else:
                    raise
            continue
        if is_link_or_reparse_point(current):
            _unlink_link_only(current)
            continue
        stack.append((current, True))
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if is_link_or_reparse_point(entry_path):
                    _unlink_link_only(entry_path)
                elif entry.is_dir(follow_symlinks=False):
                    stack.append((entry_path, False))
                else:
                    _unlink_ordinary_file(entry_path)


def replace_dir_atomic(src: Path, dst: Path, *, timeout: float = 3.0) -> None:
    """Atomically move directory ``src`` to ``dst``, retrying transient Windows handle locks."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.02
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(delay, max(0.01, deadline - time.monotonic())))
            delay = min(delay * 2.0, 0.25)


def write_atomic(path: Path, data: bytes, *, executable: bool = False) -> None:
    """Write ``data`` to ``path`` via sibling temp file + fsync + ``os.replace``."""
    check_ordinary_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and os.name != "nt":
            tmp_path.chmod(0o755)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _acquire_lock_with_timeout(lock_path: Path, *, timeout: float) -> OperationLock:
    lock = OperationLock(lock_path.resolve())
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.01
    while True:
        try:
            lock.acquire()
            return lock
        except OperationLockedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(delay, max(0.005, deadline - time.monotonic())))
            delay = min(delay * 2.0, 0.1)


@contextmanager
def runtime_operation_lock(runtime_root: Path, *, timeout: float = 30.0) -> Iterator[OperationLock]:
    """Coordinate staging commit, selection, lease acquisition, and pruning under one OS lock."""
    check_ordinary_path(runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_root.resolve() / _OPS_LOCK_NAME
    check_ordinary_path(lock_path, root=runtime_root)
    lock = _acquire_lock_with_timeout(lock_path, timeout=timeout)
    try:
        yield lock
    finally:
        lock.release()


@contextmanager
def runtime_lifecycle_lock(runtime_root: Path, *, timeout: float = 30.0) -> Iterator[OperationLock]:
    """Serialize slow slot lifecycle transitions (rollback, reuse, retirement) outside ops lock."""
    check_ordinary_path(runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_root.resolve() / _LIFECYCLE_LOCK_NAME
    check_ordinary_path(lock_path, root=runtime_root)
    lock = _acquire_lock_with_timeout(lock_path, timeout=timeout)
    try:
        yield lock
    finally:
        lock.release()


def acquire_stage_lock(staging_root: Path, stage_name: str) -> OperationLock:
    """Acquire a non-blocking OS lock protecting an active staging directory from pruning."""
    check_ordinary_path(staging_root)
    staging_root.mkdir(parents=True, exist_ok=True)
    lock_path = staging_root.resolve() / f"{stage_name}.lock"
    check_ordinary_path(lock_path, root=staging_root)
    lock = OperationLock(lock_path)
    lock.acquire()
    return lock


def stage_lock_is_active(staging_root: Path, stage_name: str) -> bool:
    """True when ``stage_name`` has a live OS-locked staging owner."""
    lock_path = staging_root.resolve() / f"{stage_name}.lock"
    if not lock_path.exists() and not is_link_or_reparse_point(lock_path):
        return False
    check_ordinary_path(lock_path, root=staging_root)
    probe = OperationLock(lock_path)
    try:
        probe.acquire()
    except OperationLockedError:
        return True
    else:
        probe.release()
        return False


def active_stage_slot_ids(
    staging_root: Path,
    *,
    slot_id_pattern: str = r"[A-Za-z0-9][A-Za-z0-9._+-]*",
) -> set[str]:
    """Return slot IDs reserved by active OS-locked staging directories."""
    import re as _re

    if not staging_root.exists() and not is_link_or_reparse_point(staging_root):
        return set()
    check_ordinary_path(staging_root)
    if not staging_root.is_dir():
        return set()
    slot_re = _re.compile(slot_id_pattern)
    active: set[str] = set()
    for entry in sorted(staging_root.iterdir()):
        check_ordinary_path(entry, root=staging_root)
        if not entry.is_dir() or not stage_lock_is_active(staging_root, entry.name):
            continue
        marker = entry / STAGE_SLOT_MARKER
        if not marker.exists() and not is_link_or_reparse_point(marker):
            continue
        check_ordinary_path(marker, root=staging_root)
        if not marker.is_file():
            continue
        slot_id = marker.read_text(encoding="utf-8").strip()
        if slot_id and slot_re.fullmatch(slot_id) and not slot_id.endswith("."):
            active.add(slot_id)
    return active


def open_slot_lease_locked(runtime_root: Path, slot_id: str, *, leases_dir_name: str = ".leases") -> tuple[OperationLock, Path]:
    """Acquire an OS-locked keeper lease on ``slot_id`` (caller holds ``runtime_operation_lock``)."""
    import uuid as _uuid

    leases_dir = runtime_root / leases_dir_name
    check_ordinary_path(leases_dir, root=runtime_root)
    leases_dir.mkdir(parents=True, exist_ok=True)
    lease_path = (leases_dir / f"{slot_id}-{os.getpid()}-{_uuid.uuid4().hex[:8]}.lease").resolve()
    write_atomic(
        lease_path,
        (json.dumps({"schema": LEASE_SCHEMA, "slot_id": slot_id, "pid": os.getpid()}) + "\n").encode("utf-8"),
    )
    lock = OperationLock(lease_path)
    lock.acquire()
    return lock, lease_path


def close_slot_lease(lock: OperationLock, lease_path: Path) -> None:
    """Release and best-effort unlink an OS-locked keeper lease."""
    try:
        lock.release()
    finally:
        try:
            lease_path.unlink(missing_ok=True)
        except OSError:
            pass


def snapshot_files(targets: list[Path]) -> list[tuple[Path, bytes | None, int]]:
    """Validate targets are ordinary paths, then capture bytes/mode (or ``None`` if absent)."""
    snapshot: list[tuple[Path, bytes | None, int]] = []
    for target in targets:
        check_ordinary_path(target)
        if target.exists():
            if not target.is_file():
                raise ValueError(f"Dual-layout target path is not an ordinary file: {target}")
            snapshot.append((target, target.read_bytes(), target.stat().st_mode))
        else:
            snapshot.append((target, None, 0))
    return snapshot


def restore_files(snapshot: list[tuple[Path, bytes | None, int]]) -> None:
    """Best-effort restore files captured by ``snapshot_files`` after a pre-commit failure."""
    for target, old_bytes, old_mode in snapshot:
        try:
            if is_link_or_reparse_point(target):
                continue
            check_ordinary_path(target)
            if old_bytes is None:
                if target.exists() and not is_link_or_reparse_point(target):
                    target.unlink(missing_ok=True)
            else:
                try:
                    write_atomic(target, old_bytes, executable=bool(old_mode & 0o111))
                except OSError:
                    if not is_link_or_reparse_point(target):
                        target.write_bytes(old_bytes)
        except (OSError, ValueError):
            pass


def _is_windows_delete_pending(exc: PermissionError) -> bool:
    return os.name == "nt" and getattr(exc, "winerror", None) == 5


def live_leased_slots(
    runtime_root: Path,
    *,
    leases_dir_name: str = ".leases",
    slot_id_pattern: str = r"[A-Za-z0-9][A-Za-z0-9._+-]*",
) -> set[str]:
    """Return slot IDs protected by live leases under ``runtime_root/<leases_dir_name>``."""
    import re as _re

    leases = runtime_root / leases_dir_name
    if not leases.exists() and not is_link_or_reparse_point(leases):
        return set()
    check_ordinary_path(leases, root=runtime_root)
    if not leases.is_dir():
        raise ValueError(f"Leases root is not an ordinary directory: {leases}")
    slot_re = _re.compile(slot_id_pattern)
    active: set[str] = set()
    for entry in sorted(leases.iterdir()):
        if entry.name.startswith(".") and entry.name.endswith(".tmp"):
            if is_link_or_reparse_point(entry):
                raise ValueError(f"Dual-layout path must not traverse links or reparse points: {entry}")
            continue
        check_ordinary_path(entry, root=leases)
        try:
            is_file = entry.is_file()
            is_dir = False if is_file else entry.is_dir()
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            if _is_windows_delete_pending(exc):
                continue
            raise
        if is_file:
            is_live, slot_id = probe_lease_file(entry, leases_root=leases)
            if is_live:
                if slot_id and slot_re.fullmatch(slot_id):
                    active.add(slot_id)
                active.add(entry.stem)
            else:
                try:
                    entry.unlink(missing_ok=True)
                except PermissionError as exc:
                    if not _is_windows_delete_pending(exc):
                        raise
        elif is_dir:
            active.add(entry.name)
    return active


def try_acquire_trash_batch_lock(trash_root: Path, batch_name: str) -> tuple[OperationLock, Path] | None:
    """Non-blocking exclusive OS lock on a detached cleanup batch directory."""
    check_ordinary_path(trash_root)
    trash_root.mkdir(parents=True, exist_ok=True)
    lock_path = trash_root.resolve() / f"{batch_name}.lock"
    check_ordinary_path(lock_path, root=trash_root)
    lock = OperationLock(lock_path)
    try:
        lock.acquire()
    except OperationLockedError:
        return None
    return lock, lock_path


def release_trash_batch_lock(lock: OperationLock, lock_path: Path, batch_dir: Path) -> None:
    """Release a cleanup batch lock and unlink its lock file once ``batch_dir`` is gone."""
    try:
        lock.release()
    finally:
        if not batch_dir.exists():
            lock_path.unlink(missing_ok=True)


def probe_lease_file(lease_path: Path, *, leases_root: Path) -> tuple[bool, str | None]:
    """Inspect a lease file under ``leases_root``.

    Returns ``(is_live, slot_id)``:
    * Fails closed (raises ``ValueError``) if ``lease_path`` is a link/reparse point.
    * Treats a lease that vanished while an exiting keeper unlinked it as inactive.
    * For OS-locked keeper lease files (``LEASE_SCHEMA``), probes ``OperationLock``:
      returns ``(True, slot_id)`` while held, ``(False, None)`` once dead/unlocked.
    * For plain-text static lease pins, returns ``(True, text)`` conservatively.
    """
    check_ordinary_path(lease_path, root=leases_root)
    try:
        if not lease_path.is_file():
            return False, None
        raw = lease_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False, None
    except PermissionError as exc:
        if _is_windows_delete_pending(exc):
            return False, None
        raise
    if not raw:
        return False, None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("schema") == LEASE_SCHEMA:
        slot_id = parsed.get("slot_id")
        if not lease_path.exists():
            return False, None
        probe = OperationLock(lease_path.resolve())
        try:
            probe.acquire()
        except OperationLockedError:
            return True, str(slot_id) if isinstance(slot_id, str) and slot_id else None
        except FileNotFoundError:
            return False, None
        except PermissionError as exc:
            if _is_windows_delete_pending(exc):
                return False, None
            raise
        else:
            probe.release()
            return False, None
    return True, raw
