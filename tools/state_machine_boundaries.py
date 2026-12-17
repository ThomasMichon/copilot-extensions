"""Structural AST guards for ``agent-bridge`` and ``agent-dispatch`` ``core_v2`` state machines.

Enforces the binding boundaries documented in
``docs/patterns/state-machine-coordination.md``:

1. ``bridge-state-owner``: Inside ``plugins/agent-bridge/src/agent_bridge/core_v2/``,
   only ``actor.py`` and ``actor_lifecycle.py`` may assign to ``._state``.
2. ``dispatch-status-owner``: Inside ``plugins/agent-dispatch/src/agent_dispatch/core_v2/``,
   only the ``TaskStoreV2`` store modules may issue SQL ``UPDATE tasks SET ... status = ...``.
3. ``quiescent-park-contract``: ``bridge_adapter.py``'s ``park_session`` must never
   send ``force=true`` on ``/stop`` and must retain ``if_quiescent=true``;
   ``supervisor_rounds.py`` must pass ``if_quiescent`` and handle ``BridgeSessionBusyError``.
4. ``no-retired-custody-imports``: Neither ``core_v2`` package may import retired
   legacy custody/fencing modules.
5. ``cross-plugin-isolation``: ``agent-dispatch/core_v2`` never imports ``agent_bridge``
   internals, and ``agent-bridge/core_v2`` never imports ``agent_dispatch`` internals.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re

BRIDGE_CORE_V2 = Path("plugins/agent-bridge/src/agent_bridge/core_v2")
DISPATCH_CORE_V2 = Path("plugins/agent-dispatch/src/agent_dispatch/core_v2")

BRIDGE_STATE_OWNERS: frozenset[str] = frozenset({
    "actor.py",
    "actor_lifecycle.py",
})

DISPATCH_STATUS_OWNERS: frozenset[str] = frozenset({
    "store.py",
    "store_lifecycle.py",
    "store_rounds.py",
    "store_attachments.py",
    "store_reclaim.py",
    "dead_letter_recovery.py",
})

RETIRED_CUSTODY_MODULES: frozenset[str] = frozenset({
    "spawn_reservation_machine",
    "supervisor_startup_fence",
    "bridge_native_settlement",
    "acquisition_receipts",
    "pool_publication_custody",
    "relinquishment_closeout",
})

_SQL_STATUS_UPDATE_RE = re.compile(
    r"\bUPDATE\s+tasks\s+SET\b(?:(?!\bWHERE\b)[^;])*\bstatus\s*=",
    re.IGNORECASE | re.DOTALL,
)
_FORCE_TRUE_RE = re.compile(r"\bforce\s*=\s*true\b", re.IGNORECASE)
_IF_QUIESCENT_TRUE_RE = re.compile(r"\bif_quiescent\s*=\s*true\b", re.IGNORECASE)


def _iter_python_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        path for path in directory.rglob("*.py")
        if path.is_file() and "__pycache__" not in path.parts
    )


def _parse_module(path: Path, repo_root: Path) -> tuple[ast.Module | None, str | None]:
    rel = path.relative_to(repo_root).as_posix()
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"{rel}: unreadable source ({exc})"
    try:
        return ast.parse(source, filename=rel), None
    except SyntaxError as exc:
        return None, f"{rel}:{exc.lineno or 0}: syntax error ({exc.msg})"


def _iter_assignment_targets(node: ast.AST) -> list[ast.AST]:
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets.extend(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        targets.append(node.target)
    flat: list[ast.AST] = []
    stack = list(targets)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.Tuple, ast.List)):
            stack.extend(current.elts)
        else:
            flat.append(current)
    return flat


def _imported_module_segments(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                found.append((node.lineno, mod))
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                found.append((node.lineno, full))
    return found


def _extract_string_fragments(node: ast.AST) -> list[tuple[int, str]]:
    """Return literal strings and static parts of JoinedStr nodes."""
    results: list[tuple[int, str]] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            results.append((getattr(sub, "lineno", 0), sub.value))
        elif isinstance(sub, ast.JoinedStr):
            parts = [
                part.value for part in sub.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ]
            if parts:
                results.append((getattr(sub, "lineno", 0), "".join(parts)))
    return results


def _find_function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _check_bridge_state_owner(repo_root: Path) -> list[str]:
    violations: list[str] = []
    base = repo_root / BRIDGE_CORE_V2
    if not base.is_dir():
        return [f"missing expected directory: {BRIDGE_CORE_V2.as_posix()}"]
    for path in _iter_python_files(base):
        tree, err = _parse_module(path, repo_root)
        if err is not None:
            violations.append(err)
            continue
        assert tree is not None
        rel = path.relative_to(repo_root).as_posix()
        if path.name not in BRIDGE_STATE_OWNERS:
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    for target in _iter_assignment_targets(node):
                        if isinstance(target, ast.Attribute) and target.attr == "_state":
                            violations.append(
                                f"[bridge-state-owner] {rel}:{node.lineno}: direct assignment to "
                                "._state is allowed only in core_v2/actor.py and core_v2/actor_lifecycle.py"
                            )
        violations.extend(_check_imports_for_module(tree, rel, forbidden_plugin="agent_dispatch"))
    return violations


def _check_dispatch_boundaries(repo_root: Path) -> list[str]:
    violations: list[str] = []
    base = repo_root / DISPATCH_CORE_V2
    if not base.is_dir():
        return [f"missing expected directory: {DISPATCH_CORE_V2.as_posix()}"]
    for path in _iter_python_files(base):
        tree, err = _parse_module(path, repo_root)
        if err is not None:
            violations.append(err)
            continue
        assert tree is not None
        rel = path.relative_to(repo_root).as_posix()
        if path.name not in DISPATCH_STATUS_OWNERS:
            for lineno, text in _extract_string_fragments(tree):
                if _SQL_STATUS_UPDATE_RE.search(text):
                    violations.append(
                        f"[dispatch-status-owner] {rel}:{lineno}: SQL UPDATE tasks SET status "
                        "is allowed only in TaskStoreV2 store modules"
                    )
        violations.extend(_check_imports_for_module(tree, rel, forbidden_plugin="agent_bridge"))
    violations.extend(_check_quiescent_park_contract(repo_root))
    return violations


def _check_imports_for_module(
    tree: ast.Module, rel: str, *, forbidden_plugin: str,
) -> list[str]:
    violations: list[str] = []
    for lineno, target in _imported_module_segments(tree):
        parts = tuple(part for part in target.split(".") if part)
        if not parts:
            continue
        if parts[0] == forbidden_plugin:
            violations.append(
                f"[cross-plugin-isolation] {rel}:{lineno}: core_v2 must not import "
                f"{forbidden_plugin!r} internals directly ({target})"
            )
        for segment in parts:
            if segment in RETIRED_CUSTODY_MODULES:
                violations.append(
                    f"[no-retired-custody-imports] {rel}:{lineno}: core_v2 must not import "
                    f"retired legacy custody/fencing module {segment!r} ({target})"
                )
                break
    return violations


def _check_quiescent_park_contract(repo_root: Path) -> list[str]:
    violations: list[str] = []
    adapter_path = repo_root / DISPATCH_CORE_V2 / "bridge_adapter.py"
    tree, err = _parse_module(adapter_path, repo_root)
    if err is not None:
        violations.append(f"[quiescent-park-contract] {err}")
    elif tree is not None:
        rel = adapter_path.relative_to(repo_root).as_posix()
        park_fn = _find_function(tree, "park_session")
        if park_fn is None:
            violations.append(
                f"[quiescent-park-contract] {rel}: missing park_session() method"
            )
        else:
            fragments = _extract_string_fragments(park_fn)
            has_if_quiescent = False
            for lineno, text in fragments:
                if "/stop" in text and _FORCE_TRUE_RE.search(text):
                    violations.append(
                        f"[quiescent-park-contract] {rel}:{lineno}: park_session must never "
                        "issue /stop with force=true"
                    )
                if _IF_QUIESCENT_TRUE_RE.search(text):
                    has_if_quiescent = True
            if not has_if_quiescent:
                violations.append(
                    f"[quiescent-park-contract] {rel}:{park_fn.lineno}: park_session must "
                    "preserve conditional if_quiescent=true query parameter"
                )

    rounds_path = repo_root / DISPATCH_CORE_V2 / "supervisor_rounds.py"
    rounds_tree, rounds_err = _parse_module(rounds_path, repo_root)
    if rounds_err is not None:
        violations.append(f"[quiescent-park-contract] {rounds_err}")
    elif rounds_tree is not None:
        rel = rounds_path.relative_to(repo_root).as_posix()
        has_if_quiescent_kw = False
        catches_busy_error = False
        for node in ast.walk(rounds_tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "if_quiescent":
                        has_if_quiescent_kw = True
            elif isinstance(node, ast.ExceptHandler) and node.type is not None:
                for sub in ast.walk(node.type):
                    if isinstance(sub, ast.Name) and sub.id == "BridgeSessionBusyError":
                        catches_busy_error = True
                    elif isinstance(sub, ast.Attribute) and sub.attr == "BridgeSessionBusyError":
                        catches_busy_error = True
        if not has_if_quiescent_kw:
            violations.append(
                f"[quiescent-park-contract] {rel}: supervisor_rounds must pass if_quiescent "
                "when parking idle_turn sessions"
            )
        if not catches_busy_error:
            violations.append(
                f"[quiescent-park-contract] {rel}: supervisor_rounds must catch "
                "BridgeSessionBusyError to restore STARTED on HTTP 409"
            )
    return violations


def check(repo_root: Path) -> list[str]:
    """Return all state-machine boundary violations under ``repo_root``."""
    violations: list[str] = []
    violations.extend(_check_bridge_state_owner(repo_root))
    violations.extend(_check_dispatch_boundaries(repo_root))
    return violations
