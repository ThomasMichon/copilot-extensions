"""Guards and fresh-subprocess isolation tests for lazy ``__main__`` imports (#18038)."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src" / "agent_worktrees"
MAIN_PATH = SRC / "__main__.py"
FRONT_DOOR_PATH = SRC / "front_door_cli.py"

_HEAVY_STARTUP_MODULES = (
    "yaml",
    "sqlite3",
    "_sqlite3",
    "socket",
    "dataclasses",
    "shutil",
    "hashlib",
    "agent_worktrees.config",
    "agent_worktrees.tracking",
    "agent_worktrees.git_ops",
    "agent_worktrees.sessions",
    "agent_worktrees.activity",
    "agent_worktrees.front_door_cli",
    "agent_worktrees.worktree_creation",
    "agent_worktrees.worktree_status_audit",
    "agent_worktrees.resident_recovery",
    "agent_worktrees.installer",
    "agent_worktrees.finalize",
    "agent_worktrees.pr_ops",
)


def _subprocess_env() -> dict[str, str]:
    repo_root = Path(__file__).resolve().parents[3]
    paths = [str(Path(__file__).resolve().parents[1] / "src")]
    libs_dir = repo_root / "libs"
    if libs_dir.is_dir():
        for child in sorted(libs_dir.iterdir()):
            src_dir = child / "src"
            if src_dir.is_dir():
                paths.append(str(src_dir))
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _run_fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_subprocess_env(),
        timeout=60,
        check=False,
    )


def _local_bindings(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    bound: set[str] = set()
    for arg in fn_node.args.posonlyargs + fn_node.args.args + fn_node.args.kwonlyargs:
        bound.add(arg.arg)
    if fn_node.args.vararg:
        bound.add(fn_node.args.vararg.arg)
    if fn_node.args.kwarg:
        bound.add(fn_node.args.kwarg.arg)

    def visit(node: ast.AST, is_fn_root: bool = False) -> None:
        for child in ast.iter_child_nodes(node):
            if not is_fn_root and isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bound.add(child.name)
                continue
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                            bound.add(sub.id)
            elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                bound.add(child.target.id)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    bound.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(child, (ast.For, ast.AsyncFor)):
                for sub in ast.walk(child.target):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        bound.add(sub.id)
            elif isinstance(child, (ast.With, ast.AsyncWith)):
                for item in child.items:
                    if item.optional_vars is not None:
                        for sub in ast.walk(item.optional_vars):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                                bound.add(sub.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                bound.add(child.name)
            visit(child, False)

    visit(fn_node, True)
    return bound


def _free_lazy_loads(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    lazy_names: frozenset[str],
    outer_bound: frozenset[str] = frozenset(),
) -> set[str]:
    bound = outer_bound | _local_bindings(fn_node)
    used: set[str] = set()

    def visit(node: ast.AST, is_fn_root: bool = False) -> None:
        for child in ast.iter_child_nodes(node):
            if is_fn_root and child is fn_node.returns:
                continue
            if is_fn_root and isinstance(child, ast.arguments):
                for default in child.defaults + [d for d in child.kw_defaults if d is not None]:
                    visit(default, False)
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                used.update(_free_lazy_loads(child, lazy_names, bound))
                continue
            if isinstance(child, ast.AnnAssign):
                if child.value is not None:
                    visit(child.value, False)
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                if child.id in lazy_names and child.id not in bound:
                    used.add(child.id)
            visit(child, False)

    visit(fn_node, True)
    return used


def _need_calls_in(fn_node: ast.AST, lazy_names: frozenset[str]) -> set[str]:
    requested: set[str] = set()
    for node in ast.walk(fn_node):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_need"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    requested.add(arg.value)
                elif (
                    isinstance(arg, ast.Starred)
                    and isinstance(arg.value, ast.Attribute)
                    and arg.value.attr == "LAZY_NAMES"
                ):
                    requested.update(lazy_names)
    return requested


def _assert_lazy_completeness(path: Path, lazy_names: frozenset[str]) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    # 1. No top-level executable expression outside TYPE_CHECKING / __main__ guard
    #    may reference a lazy-exported global.
    module_leaks: list[tuple[int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.If):
            if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node.test, ast.Compare):
                continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id in lazy_names:
                module_leaks.append((sub.lineno, sub.id))
    assert not module_leaks, f"{path.name} has top-level lazy global loads: {module_leaks}"

    # 2. Every function referencing a lazy global must declare it via _need(...).
    missing: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in ("_need", "__getattr__", "__dir__"):
            continue
        used = _free_lazy_loads(node, lazy_names)
        if not used:
            continue
        covered = _need_calls_in(node, lazy_names)
        gap = sorted(used - covered)
        if gap:
            missing[f"{node.name}@L{node.lineno}"] = gap
    assert not missing, f"{path.name} functions missing _need(...) for lazy globals: {missing}"


@pytest.mark.guard
def test_main_lazy_exports_ast_completeness() -> None:
    from agent_worktrees._main_lazy_exports import LAZY_NAMES

    _assert_lazy_completeness(MAIN_PATH, LAZY_NAMES)


@pytest.mark.guard
def test_front_door_lazy_exports_ast_completeness() -> None:
    from agent_worktrees import front_door_cli

    lazy_names = frozenset(front_door_cli._LAZY_MODULES) | front_door_cli._LAZY_MLC_ATTRS
    _assert_lazy_completeness(FRONT_DOOR_PATH, lazy_names)


@pytest.mark.guard
def test_recognized_verbs_covers_all_command_map_entries() -> None:
    from agent_worktrees import __main__ as m

    m._load_full_command_surface()
    missing = sorted(set(m.COMMAND_MAP.keys()) - set(m._RECOGNIZED_VERBS))
    assert not missing, f"COMMAND_MAP verbs missing from _RECOGNIZED_VERBS: {missing}"


def test_fresh_import_main_defers_heavy_modules() -> None:
    code = (
        "import json, sys\n"
        "import agent_worktrees.__main__ as m\n"
        f"heavy = [name for name in {_HEAVY_STARTUP_MODULES!r} if name in sys.modules]\n"
        "print(json.dumps({'heavy': heavy, 'full_loaded': m._FULL_SURFACE_LOADED, 'cluster_loaded': m._CLUSTER_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip())
    assert payload["heavy"] == []
    assert payload["full_loaded"] is False
    assert payload["cluster_loaded"] is False


def test_console_entry_from_import_dunder_probe_does_not_load_full_surface() -> None:
    """CPython probes ``__path__`` during ``from .__main__ import console_entry``."""
    code = (
        "import json, sys\n"
        "from agent_worktrees.__main__ import console_entry\n"
        "import agent_worktrees.__main__ as m\n"
        "assert callable(console_entry)\n"
        "assert getattr(m, '__path__', None) is None\n"
        f"heavy = [name for name in {_HEAVY_STARTUP_MODULES!r} if name in sys.modules]\n"
        "print(json.dumps({'heavy': heavy, 'full_loaded': m._FULL_SURFACE_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip())
    assert payload["heavy"] == []
    assert payload["full_loaded"] is False


def test_fresh_main_version_avoids_heavy_imports_and_full_surface() -> None:
    code = (
        "import json, sys\n"
        "import agent_worktrees.__main__ as m\n"
        "rc = m.main(['--version'])\n"
        "avoid = ['yaml', 'sqlite3', '_sqlite3', 'agent_worktrees.config', "
        "'agent_worktrees.tracking', 'agent_worktrees.git_ops', "
        "'agent_worktrees.sessions', 'agent_worktrees.installer']\n"
        "loaded = [name for name in avoid if name in sys.modules]\n"
        "print('RESULT:' + json.dumps({'rc': rc, 'loaded': loaded, 'full': m._FULL_SURFACE_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    result_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT:")][-1]
    payload = json.loads(result_line.removeprefix("RESULT:"))
    assert payload["rc"] == 0
    assert payload["loaded"] == []
    assert payload["full"] is False


def test_fresh_unknown_subcommand_skips_full_command_surface() -> None:
    code = (
        "import json\n"
        "from pathlib import Path\n"
        "import agent_worktrees.__main__ as m\n"
        "m._resolve_active_project = lambda _: ('demo', Path('.'))\n"
        "m._cwd_is_inside_project = lambda _: True\n"
        "m._installed_sibling_slugs = lambda: set()\n"
        "rc = m.main(['definitely-not-a-command'])\n"
        "print('RESULT:' + json.dumps({'rc': rc, 'full': m._FULL_SURFACE_LOADED, 'cluster': m._CLUSTER_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    result_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT:")][-1]
    payload = json.loads(result_line.removeprefix("RESULT:"))
    assert payload["rc"] == 2
    assert payload["full"] is False
    assert payload["cluster"] is False


def test_fresh_restore_mux_help_is_not_rejected_as_unknown() -> None:
    code = (
        "from pathlib import Path\n"
        "import agent_worktrees.__main__ as m\n"
        "m._resolve_active_project = lambda _: ('demo', Path('.'))\n"
        "m._cwd_is_inside_project = lambda _: True\n"
        "try:\n"
        "    m.main(['restore-mux', '--help'])\n"
        "except SystemExit as exc:\n"
        "    raise SystemExit(0 if exc.code == 0 else 1)\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    assert "usage: agent-worktrees restore-mux" in proc.stdout


def test_fresh_context_cli_get_and_picker_bootstrap_skip_full_cluster(tmp_path: Path) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    code = (
        "import json\n"
        "from pathlib import Path\n"
        "import agent_worktrees.__main__ as m\n"
        "from agent_worktrees import config as cfg\n"
        f"anchor = Path({str(anchor)!r})\n"
        f"wt_root = Path({str(tmp_path / 'wts')!r})\n"
        "config = cfg.Config(\n"
        "    srcroot=str(anchor.parent), machine='test', platform='windows', repo_name='demo',\n"
        "    repos={'demo': cfg.RepoConfig(anchor=str(anchor), worktree_root=str(wt_root))},\n"
        ")\n"
        "m._resolve_active_project = lambda _: ('demo', anchor)\n"
        "m._cwd_is_inside_project = lambda _: True\n"
        "cfg.load_config = lambda *a, **k: config\n"
        "def _forbid(): raise AssertionError('full cluster loaded')\n"
        "m._load_full_command_surface = _forbid\n"
        "rc_get = m.main(['get', 'worktree-dir'])\n"
        "rc_pb = m.main(['picker-bootstrap', '--json'])\n"
        "print('RESULT:' + json.dumps({'rc_get': rc_get, 'rc_pb': rc_pb, 'full': m._FULL_SURFACE_LOADED, 'cluster': m._CLUSTER_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    result_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT:")][-1]
    payload = json.loads(result_line.removeprefix("RESULT:"))
    assert payload["rc_get"] == 0
    assert payload["rc_pb"] == 0
    assert payload["full"] is False
    assert payload["cluster"] is False


def test_fresh_lazy_exports_resolve_without_full_surface_and_honor_cold_overrides() -> None:
    code = (
        "import json\n"
        "import agent_worktrees.__main__ as m\n"
        "from agent_worktrees._main_lazy_exports import LAZY_NAMES\n"
        "sentinel = object()\n"
        "m.__dict__['cfg'] = sentinel\n"
        "m._need('cfg')\n"
        "assert m.__dict__['cfg'] is sentinel\n"
        "del m.__dict__['cfg']\n"
        "for name in sorted(LAZY_NAMES):\n"
        "    val = getattr(m, name)\n"
        "    assert val is not None or name.startswith('_')\n"
        "print(json.dumps({'count': len(LAZY_NAMES), 'full': m._FULL_SURFACE_LOADED}))\n"
    )
    proc = _run_fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip())
    assert payload["count"] > 100
    assert payload["full"] is False
