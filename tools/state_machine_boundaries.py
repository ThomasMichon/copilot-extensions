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
    "store_refresh.py",
    "dead_letter_recovery.py",
    "bridge_sync.py",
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
_SQL_UPDATE_TASKS_SET_RE = re.compile(
    r"\bUPDATE\s+tasks\s+SET\b",
    re.IGNORECASE,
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
        rel_in_core = path.relative_to(base).as_posix()
        if rel_in_core not in BRIDGE_STATE_OWNERS:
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


def _flatten_str_parts(node: ast.AST) -> list[str | None] | None:
    """Flatten string literals, f-strings, and ``+`` chains into literal chunks and ``None`` (dynamic)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        parts: list[str | None] = []
        for item in node.values:
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                parts.append(item.value)
            else:
                parts.append(None)
        return parts
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten_str_parts(node.left)
        right = _flatten_str_parts(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else [None]) + (right if right is not None else [None])
    return None


def _sql_status_violation_in_parts(parts: list[str | None]) -> str | None:
    """Return violation reason if flattened SQL parts statically or dynamically set ``tasks.status``."""
    static_joined = "".join(p for p in parts if p is not None)
    if not _SQL_UPDATE_TASKS_SET_RE.search(static_joined):
        return None
    if _SQL_STATUS_UPDATE_RE.search(static_joined):
        return "SQL UPDATE tasks SET status is allowed only in TaskStoreV2 store modules"
    seen_update_set = False
    seen_where = False
    prefix = ""
    for part in parts:
        if part is not None:
            prefix += part
            if not seen_update_set and _SQL_UPDATE_TASKS_SET_RE.search(prefix):
                seen_update_set = True
            if seen_update_set and re.search(
                r"\bUPDATE\s+tasks\s+SET\b.*\bWHERE\b", prefix, re.IGNORECASE | re.DOTALL,
            ):
                seen_where = True
        elif seen_update_set and not seen_where:
            return "dynamically assembled SQL UPDATE tasks SET is allowed only in TaskStoreV2 store modules"
    return None


def _sql_update_violations(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(lineno, reason)`` for non-owner ``UPDATE tasks SET`` status/dynamic mutations."""
    found: list[tuple[int, str]] = []
    seen_lines: set[int] = set()
    parent_add: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parent_add.add(id(node.left))
            parent_add.add(id(node.right))

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        if lineno in seen_lines:
            continue
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            if id(node) in parent_add:
                continue
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
                if (
                    isinstance(node.left, ast.Constant)
                    and isinstance(node.left.value, str)
                    and re.search(
                        r"\bUPDATE\s+tasks\s+SET\b(?:(?!\bWHERE\b).)*%",
                        node.left.value,
                        re.IGNORECASE | re.DOTALL,
                    )
                ):
                    seen_lines.add(lineno)
                    found.append((
                        lineno,
                        "dynamically assembled SQL UPDATE tasks SET is allowed only in TaskStoreV2 store modules",
                    ))
                continue
            parts = _flatten_str_parts(node)
            if parts is not None:
                reason = _sql_status_violation_in_parts(parts)
                if reason is not None:
                    seen_lines.add(lineno)
                    found.append((lineno, reason))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
            and isinstance(node.func.value, ast.Constant)
            and isinstance(node.func.value.value, str)
            and _SQL_UPDATE_TASKS_SET_RE.search(node.func.value.value)
            and not re.search(
                r"\bUPDATE\s+tasks\s+SET\b(?:(?!\{).)*\bWHERE\b",
                node.func.value.value,
                re.IGNORECASE | re.DOTALL,
            )
        ):
            seen_lines.add(lineno)
            found.append((
                lineno,
                "dynamically assembled SQL UPDATE tasks SET is allowed only in TaskStoreV2 store modules",
            ))
    return found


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
        rel_in_core = path.relative_to(base).as_posix()
        if rel_in_core not in DISPATCH_STATUS_OWNERS:
            for lineno, reason in _sql_update_violations(tree):
                violations.append(f"[dispatch-status-owner] {rel}:{lineno}: {reason}")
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


def _catches_busy_error_and_restores(try_node: ast.Try) -> bool:
    for handler in try_node.handlers:
        if handler.type is None:
            continue
        matches_busy = any(
            (isinstance(sub, ast.Name) and sub.id == "BridgeSessionBusyError")
            or (isinstance(sub, ast.Attribute) and sub.attr == "BridgeSessionBusyError")
            for sub in ast.walk(handler.type)
        )
        if not matches_busy:
            continue
        calls_restore = any(
            isinstance(sub, ast.Call) and _call_target_name(sub) == "restore_suspended_to_started"
            for stmt in handler.body
            for sub in ast.walk(stmt)
        )
        if calls_restore:
            return True
    return False


def _is_idle_turn_quiescent_expr(expr: ast.expr | None) -> bool:
    """Return True if ``expr`` enables conditional parking for ``idle_turn`` suspensions."""
    if _is_literal_bool(expr, True):
        return True
    if (
        isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and isinstance(expr.ops[0], ast.Eq)
        and len(expr.comparators) == 1
    ):
        sides = (expr.left, expr.comparators[0])
        return any(
            isinstance(side, ast.Constant) and side.value == "idle_turn"
            for side in sides
        )
    return False


def _call_target_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _keyword_arg(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_literal_bool(expr: ast.expr | None, expected: bool) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is expected


def _find_park_calls_with_busy_guard(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    target_names: frozenset[str],
) -> list[tuple[ast.Call, bool]]:
    """Return ``(call, guarded_by_busy_error)`` for matching park calls inside ``fn``."""
    found: list[tuple[ast.Call, bool]] = []

    def visit(node: ast.AST, in_busy_try: bool) -> None:
        if isinstance(node, ast.Try):
            guarded = in_busy_try or _catches_busy_error_and_restores(node)
            for stmt in node.body:
                visit(stmt, guarded)
            for handler in node.handlers:
                for stmt in handler.body:
                    visit(stmt, in_busy_try)
            for stmt in node.orelse:
                visit(stmt, in_busy_try)
            for stmt in node.finalbody:
                visit(stmt, in_busy_try)
            return
        if isinstance(node, ast.Call) and _call_target_name(node) in target_names:
            found.append((node, in_busy_try))
        for child in ast.iter_child_nodes(node):
            visit(child, in_busy_try)

    for stmt in fn.body:
        visit(stmt, False)
    return found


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
                if _FORCE_TRUE_RE.search(text):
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
        helper_fn = _find_function(rounds_tree, "_invoke_park_session")
        if helper_fn is None:
            violations.append(
                f"[quiescent-park-contract] {rel}: missing _invoke_park_session() helper"
            )
        else:
            forwards_true = any(
                _is_literal_bool(_keyword_arg(node, "if_quiescent"), True)
                for node in ast.walk(helper_fn)
                if isinstance(node, ast.Call)
            )
            raises_busy = any(
                isinstance(node, ast.Raise)
                and node.exc is not None
                and any(
                    (isinstance(sub, ast.Name) and sub.id == "BridgeSessionBusyError")
                    or (isinstance(sub, ast.Attribute) and sub.attr == "BridgeSessionBusyError")
                    for sub in ast.walk(node.exc)
                )
                for node in ast.walk(helper_fn)
            )
            if not forwards_true or not raises_busy:
                violations.append(
                    f"[quiescent-park-contract] {rel}:{helper_fn.lineno}: _invoke_park_session must "
                    "forward if_quiescent=True and raise BridgeSessionBusyError when unsupported"
                )

        park_targets = frozenset({"_invoke_park_session", "park_session", "park_fn"})
        for fn_name, require_literal_true in (
            ("_try_auto_suspend_quiescent", True),
            ("_reconcile_suspended_attachment", False),
        ):
            fn = _find_function(rounds_tree, fn_name)
            if fn is None:
                violations.append(
                    f"[quiescent-park-contract] {rel}: missing {fn_name}() parking path"
                )
                continue
            calls = _find_park_calls_with_busy_guard(fn, park_targets)
            if not calls:
                violations.append(
                    f"[quiescent-park-contract] {rel}:{fn.lineno}: {fn_name} has no recognized "
                    "park call"
                )
                continue
            for call, guarded in calls:
                iq_expr = _keyword_arg(call, "if_quiescent")
                if require_literal_true:
                    if not _is_literal_bool(iq_expr, True):
                        violations.append(
                            f"[quiescent-park-contract] {rel}:{call.lineno}: {fn_name} must pass "
                            "if_quiescent=True"
                        )
                else:
                    if not _is_idle_turn_quiescent_expr(iq_expr):
                        violations.append(
                            f"[quiescent-park-contract] {rel}:{call.lineno}: {fn_name} must pass "
                            "if_quiescent=True or an equality check against 'idle_turn'"
                        )
                if not guarded:
                    violations.append(
                        f"[quiescent-park-contract] {rel}:{call.lineno}: {fn_name} must wrap its "
                        "park call in try/except BridgeSessionBusyError calling restore_suspended_to_started"
                    )
    return violations


def check(repo_root: Path) -> list[str]:
    """Return all state-machine boundary violations under ``repo_root``."""
    violations: list[str] = []
    violations.extend(_check_bridge_state_owner(repo_root))
    violations.extend(_check_dispatch_boundaries(repo_root))
    return violations
