"""Check the callable-scoped lifecycle census, including non-plugin services."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
import json
from pathlib import Path
import re
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CENSUS = ROOT / "tools" / "daemon-coverage.json"
CLASSIFICATIONS = {
    "resident", "supervised-service-child", "finite-worker",
    "caller-contained", "venue-agent", "native",
}
APIS = {
    "Popen", "create_subprocess_exec", "create_subprocess_shell", "spawn_daemon",
    "spawn_keeper", "spawn_instance", "spawn_finite_worker", "spawn_dispatch_daemon",
    "fork", "serve_forever", "run_app", "start_server", "create_server",
    "uvicorn.run", "HTTPServer", "ThreadingHTTPServer",
    "posix_spawn", "posix_spawnp",
}
_PYTHON_API_CANDIDATE = re.compile(
    "|".join(re.escape(token) for token in sorted(
        {api.split(".", 1)[0] for api in APIS} | {"getattr"},
    )),
)
SKIP = {
    "tests", "libs", "__pycache__", "node_modules", ".venv", ".test-venvs",
    ".venv-test", "build", "dist", "obj", ".git",
    ".test-runs", ".pytest_cache",
}
NATIVE = re.compile(
    r"(?<![\w-])(Start-Process|New-ScheduledTaskAction|Start-NativeDaemon|"
    r"start_native_daemon|nohup)(?![\w-])|^\s*(ExecStart|ENTRYPOINT)\s*(?:=|\[)"
)


_APP_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_GENERATED_APP_HELPERS: dict[str, str] = {
    "install.py": "libs/installer-engine/runtime_application_install.py",
    "runtime_application_qualification.py": "libs/installer-engine/runtime_application_qualification.py",
    "_standalone_runtime_build.py": "libs/versioned-runtime/standalone_build.py",
}


def _declared_generated_apps(root: Path) -> dict[str, Path]:
    """Map opted-in generated ``apps/<name>`` outputs to their canonical source directories."""
    declared: dict[str, Path] = {}
    root_resolved = root.resolve()
    for pattern in ("*/application-source.json", "*/*/application-source.json"):
        for declaration in sorted(root.glob(pattern)):
            if declaration.is_symlink() or not declaration.is_file():
                continue
            rel = declaration.relative_to(root)
            if rel.parts[0] == "apps" or any(part in SKIP for part in rel.parts[:-1]):
                continue
            try:
                if not declaration.resolve().is_relative_to(root_resolved):
                    continue
                doc = json.loads(declaration.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            name = doc.get("name")
            if (
                doc == {
                    "schema": "copilot-extensions.application-source",
                    "version": 1,
                    "name": name,
                }
                and isinstance(name, str)
                and _APP_NAME_RE.fullmatch(name)
            ):
                declared[name] = declaration.parent
    return declared


def _is_verified_generated_app_copy(
    root: Path, path: Path, declared_apps: dict[str, Path],
) -> bool:
    """True only when ``apps/<name>/<rel>`` is byte-identical to its canonical source or helper."""
    if path.is_symlink():
        return False
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    if len(rel.parts) < 3 or rel.parts[0] != "apps":
        return False
    app_name = rel.parts[1]
    canonical_owner = declared_apps.get(app_name)
    if canonical_owner is None:
        return False
    subpath = Path(*rel.parts[2:])
    subpath_posix = subpath.as_posix()
    candidates: list[Path] = [canonical_owner / subpath]
    helper_rel = _GENERATED_APP_HELPERS.get(subpath_posix)
    if helper_rel is not None:
        candidates.append(root / helper_rel)
    for other_name, other_owner in declared_apps.items():
        if other_name != app_name:
            candidates.append(other_owner / subpath)
    try:
        actual_bytes = path.read_bytes()
    except OSError:
        return False
    for cand in candidates:
        if cand.is_symlink() or not cand.is_file():
            continue
        try:
            if cand.read_bytes() == actual_bytes:
                return True
        except OSError:
            continue
    return False


def source_files(root: Path) -> Iterator[Path]:
    import os

    declared_apps = _declared_generated_apps(root)
    for owner in (
        "apps", "plugins", "worktree-manager", "fleet-manager", "services", "tools",
        "libs/copilot-driver-core",
    ):
        for directory, dirs, files in os.walk(root / owner):
            dirs[:] = sorted(name for name in dirs if name not in SKIP)
            for name in sorted(files):
                if name.startswith(("test_", "versioned_runtime", "installer_engine")):
                    continue
                path = Path(directory) / name
                if path.suffix in {".py", ".ps1", ".sh", ".js", ".mjs", ".ts"} or name.startswith(("Dockerfile", "Containerfile")):
                    if owner == "apps" and _is_verified_generated_app_copy(root, path, declared_apps):
                        continue
                    yield path


def python_sites(
    text: str, filename: str, *, finite: bool = False, collect_functions: bool = True,
) -> tuple[Counter[tuple[str, str]], dict[str, ast.AST]]:
    if (
        not collect_functions and not finite
        and text.isascii() and _PYTHON_API_CANDIDATE.search(text) is None
    ):
        compile(text, filename, "exec", dont_inherit=True)
        return Counter(), {}
    tree = ast.parse(text, filename=filename)
    scoped_aliases: dict[str, dict[str, str]] = {}
    globals_by_scope: dict[str, set[str]] = {}
    nonlocals_by_scope: dict[str, set[str]] = {}
    local_defs: dict[str, set[str]] = {}
    scope_kinds: dict[str, str] = {"": "module"}

    def parent_scope(current_scope: str) -> str:
        return current_scope.rsplit(".", 1)[0] if "." in current_scope else ""

    def enclosing_function_scope(current_scope: str, identifier: str) -> str:
        fallback = ""
        prefix = parent_scope(current_scope)
        while prefix:
            if scope_kinds.get(prefix) == "function":
                if not fallback:
                    fallback = prefix
                if identifier in local_defs.get(prefix, ()):
                    return prefix
            prefix = parent_scope(prefix)
        return fallback

    def binding_scope(current_scope: str, identifier: str) -> str:
        if identifier in globals_by_scope.get(current_scope, ()):
            return ""
        if identifier in nonlocals_by_scope.get(current_scope, ()):
            return enclosing_function_scope(current_scope, identifier)
        return current_scope

    def resolve_alias(caller_scope: str, identifier: str) -> str:
        if identifier in globals_by_scope.get(caller_scope, ()):
            return scoped_aliases.get("", {}).get(identifier, identifier)
        if identifier in nonlocals_by_scope.get(caller_scope, ()):
            target_scope = enclosing_function_scope(caller_scope, identifier)
            return scoped_aliases.get(target_scope, {}).get(identifier, identifier)
        bound = scoped_aliases.get(caller_scope)
        if bound is not None and identifier in bound:
            return bound[identifier]
        prefix = parent_scope(caller_scope)
        while prefix:
            if scope_kinds.get(prefix) != "class":
                bound = scoped_aliases.get(prefix)
                if bound is not None and identifier in bound:
                    return bound[identifier]
            prefix = parent_scope(prefix)
        return scoped_aliases.get("", {}).get(identifier, identifier)

    def api_name(value: ast.AST, caller_scope: str = "") -> str:
        node_type = type(value)
        if node_type is ast.Attribute:
            assert isinstance(value, ast.Attribute)
            if (
                finite and type(value.value) is ast.Name
                and value.value.id == "subprocess" and value.attr == "run"
            ):
                return "subprocess.run"
            if (
                type(value.value) is ast.Name
                and value.value.id == "uvicorn" and value.attr == "run"
            ):
                return "uvicorn.run"
            return value.attr
        if node_type is ast.Name:
            assert isinstance(value, ast.Name)
            return resolve_alias(caller_scope, value.id)
        if (
            node_type is ast.Call
            and isinstance(value, ast.Call)
            and type(value.func) is ast.Name
            and value.func.id == "getattr" and len(value.args) >= 2
            and type(value.args[1]) is ast.Constant and isinstance(value.args[1].value, str)
        ):
            return value.args[1].value
        return ""

    imports: list[tuple[str, str, str]] = []
    assigns: list[tuple[str, ast.Assign]] = []
    calls: list[tuple[str, str, ast.expr]] = []
    functions: dict[str, ast.AST] = {}
    scope: list[str] = []

    def record_local_target(current_scope: str, target: ast.AST | None) -> None:
        if target is None:
            return
        if type(target) is ast.Name:
            assert isinstance(target, ast.Name)
            local_defs.setdefault(current_scope, set()).add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                record_local_target(current_scope, element)
        elif isinstance(target, ast.Starred):
            record_local_target(current_scope, target.value)

    def walk_node(node: ast.AST, eval_scope: str) -> None:
        node_type = type(node)
        if node_type is ast.FunctionDef or node_type is ast.AsyncFunctionDef:
            assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            local_defs.setdefault(eval_scope, set()).add(node.name)
            scope.append(node.name)
            current = ".".join(scope)
            scope_kinds[current] = "function"
            params = local_defs.setdefault(current, set())
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                params.add(arg.arg)
            if node.args.vararg is not None:
                params.add(node.args.vararg.arg)
            if node.args.kwarg is not None:
                params.add(node.args.kwarg.arg)
            if collect_functions:
                functions[current] = node
            for decorator in node.decorator_list:
                walk_node(decorator, eval_scope)
            for type_param in getattr(node, "type_params", ()):
                walk_node(type_param, eval_scope)
            walk_node(node.args, eval_scope)
            if node.returns is not None:
                walk_node(node.returns, eval_scope)
            for statement in node.body:
                walk_node(statement, current)
            scope.pop()
            return
        if node_type is ast.ClassDef:
            assert isinstance(node, ast.ClassDef)
            local_defs.setdefault(eval_scope, set()).add(node.name)
            scope.append(node.name)
            current = ".".join(scope)
            scope_kinds[current] = "class"
            for decorator in node.decorator_list:
                walk_node(decorator, eval_scope)
            for type_param in getattr(node, "type_params", ()):
                walk_node(type_param, eval_scope)
            for base in node.bases:
                walk_node(base, eval_scope)
            for keyword in node.keywords:
                walk_node(keyword, eval_scope)
            for statement in node.body:
                walk_node(statement, current)
            scope.pop()
            return
        if node_type is ast.Global:
            assert isinstance(node, ast.Global)
            globals_by_scope.setdefault(eval_scope, set()).update(node.names)
            return
        if node_type is ast.Nonlocal:
            assert isinstance(node, ast.Nonlocal)
            nonlocals_by_scope.setdefault(eval_scope, set()).update(node.names)
            return
        if node_type is ast.Import:
            assert isinstance(node, ast.Import)
            for alias in node.names:
                local_defs.setdefault(eval_scope, set()).add(
                    alias.asname or alias.name.split(".", 1)[0],
                )
            return
        if node_type is ast.ImportFrom:
            assert isinstance(node, ast.ImportFrom)
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound_name = alias.asname or alias.name
                local_defs.setdefault(eval_scope, set()).add(bound_name)
                if node.module == "uvicorn" and alias.name == "run":
                    imports.append((eval_scope, bound_name, "uvicorn.run"))
                elif alias.name in APIS:
                    imports.append((eval_scope, bound_name, alias.name))
            return
        if node_type is ast.Assign:
            assert isinstance(node, ast.Assign)
            for target in node.targets:
                record_local_target(eval_scope, target)
            assigns.append((eval_scope, node))
        elif node_type is ast.AnnAssign or node_type is ast.AugAssign or node_type is ast.NamedExpr:
            assert isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr))
            record_local_target(eval_scope, node.target)
        elif node_type is ast.For or node_type is ast.AsyncFor:
            assert isinstance(node, (ast.For, ast.AsyncFor))
            record_local_target(eval_scope, node.target)
        elif node_type is ast.With or node_type is ast.AsyncWith:
            assert isinstance(node, (ast.With, ast.AsyncWith))
            for item in node.items:
                record_local_target(eval_scope, item.optional_vars)
        elif node_type is ast.ExceptHandler:
            assert isinstance(node, ast.ExceptHandler)
            if node.name is not None:
                local_defs.setdefault(eval_scope, set()).add(node.name)
        elif node_type is ast.Delete:
            assert isinstance(node, ast.Delete)
            for target in node.targets:
                record_local_target(eval_scope, target)
        elif node_type is ast.MatchAs or node_type is ast.MatchStar:
            assert isinstance(node, (ast.MatchAs, ast.MatchStar))
            if node.name is not None:
                local_defs.setdefault(eval_scope, set()).add(node.name)
        elif node_type is ast.MatchMapping:
            assert isinstance(node, ast.MatchMapping)
            if node.rest is not None:
                local_defs.setdefault(eval_scope, set()).add(node.rest)
        elif node_type is ast.Call:
            assert isinstance(node, ast.Call)
            calls.append((".".join(scope), eval_scope, node.func))
        for child in ast.iter_child_nodes(node):
            walk_node(child, eval_scope)

    walk_node(tree, "")
    for current, names in local_defs.items():
        names -= globals_by_scope.get(current, set())
        names -= nonlocals_by_scope.get(current, set())
    for import_scope, bound_name, api in imports:
        target_scope = binding_scope(import_scope, bound_name)
        scoped_aliases.setdefault(target_scope, {})[bound_name] = api

    def alias_state() -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
        return tuple(
            (key, tuple(sorted(mapping.items())))
            for key, mapping in sorted(scoped_aliases.items())
        )

    # Resolve chained aliases per declared binding scope with guaranteed
    # termination even on competing or cyclic assignments.
    seen_states = {alias_state()}
    for _ in range(len(assigns)):
        for assign_scope, assign in assigns:
            name = api_name(assign.value, assign_scope)
            if name in APIS:
                for target in assign.targets:
                    if type(target) is ast.Name:
                        target_scope = binding_scope(assign_scope, target.id)
                        scoped_aliases.setdefault(target_scope, {})[target.id] = name
        state = alias_state()
        if state in seen_states:
            break
        seen_states.add(state)
    sites: Counter[tuple[str, str]] = Counter()
    for census_scope, call_eval_scope, func in calls:
        name = api_name(func, call_eval_scope)
        if name in APIS or (finite and name == "subprocess.run"):
            sites[(census_scope or "<module>", name)] += 1
    return sites, functions


def native_sites(text: str, *, docker: bool = False) -> Counter[tuple[str, str]]:
    sites: Counter[tuple[str, str]] = Counter()
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", "*")):
            continue
        for match in NATIVE.finditer(line):
            sites[("<script>", match.group(1) or match.group(2))] += 1
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    if "ProcessStartInfo" in code:
        count = len(re.findall(r"(?:\]::|\$\w+\.)Start\s*\(", code))
        if count:
            sites[("<script>", "Process.Start")] = count
    count = len(re.findall(
        r"\bInvoke-CimMethod\b[^\n]*\bWin32_Process\b[^\n]*-MethodName\s+['\"]?Create\b",
        code, flags=re.IGNORECASE,
    ))
    if count:
        sites[("<script>", "Win32_Process.Create")] = count
    if docker:
        healthcheck = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("HEALTHCHECK"):
                healthcheck = stripped.endswith("\\")
            elif re.match(r"CMD\s+(?:\[|\S)", stripped):
                sites[("<script>", "HEALTHCHECK" if healthcheck else "CMD")] += 1
                healthcheck = False
            elif stripped and not stripped.startswith("#"):
                healthcheck = healthcheck and stripped.endswith("\\")
    return sites


def javascript_sites(text: str) -> Counter[tuple[str, str]]:
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.DOTALL)
    names = {"spawn", "fork", "createServer", "listen"}
    names.update(re.findall(r"\bspawn\s+as\s+(\w+)", text))
    sites: Counter[tuple[str, str]] = Counter()
    for name in names:
        count = len(re.findall(rf"\b{name}\s*\(", text))
        if count:
            sites[("<script>", name if name in {"fork", "createServer", "listen"} else "spawn")] += count
    return sites


def native_executable_text(text: str) -> str:
    text = re.sub(r"<#.*?#>", "", text, flags=re.DOTALL)
    lines = []
    delimiter = None
    for line in text.splitlines():
        if delimiter is not None:
            if line.startswith(delimiter):
                delimiter = None
            continue
        if re.search(r"@(['\"])\s*$", line):
            delimiter = "'@" if line.rstrip().endswith("@'") else '"@'
            continue
        if not line.lstrip().startswith("#"):
            lines.append(line)
    return "\n".join(lines)


def admitted(node: ast.AST, service: str, text: str, *, production: bool = False) -> bool:
    """Only executable shared admission counts, never a comment or detach flag."""
    def admission_import(statement: ast.stmt) -> ast.ImportFrom | None:
        if isinstance(statement, ast.Try):
            if (
                len(statement.body) != 1 or len(statement.handlers) != 1
                or statement.orelse or statement.finalbody
            ):
                return None
            handler = statement.handlers[0]
            if (
                not isinstance(handler.type, ast.Name)
                or handler.type.id not in {"ImportError", "ModuleNotFoundError"}
                or len(handler.body) != 1 or not isinstance(handler.body[0], ast.Raise)
            ):
                return None
            cause = handler.body[0].cause
            if cause is not None and not (
                isinstance(cause, ast.Constant) and cause.value is None
            ):
                return None
            error = handler.body[0].exc
            if error is not None and not (
                isinstance(error, ast.Call) and isinstance(error.func, ast.Name)
                and error.func.id.endswith("Error") and not error.keywords
                and all(isinstance(arg, ast.Constant) for arg in error.args)
            ):
                return None
            statement = statement.body[0]
        return statement if (
            isinstance(statement, ast.ImportFrom)
            and statement.module == "agent_procutil.daemon_instances"
        ) else None

    imports: dict[str, str] = {}
    module = ast.parse(text)
    node_body: list[ast.stmt] = list(getattr(node, "body", []))
    for item in [*module.body, *node_body]:
        imported = admission_import(item)
        if imported is not None:
            imports.update({alias.asname or alias.name: alias.name for alias in imported.names})
    for item in module.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            imports.pop(item.name, None)
        elif isinstance(item, ast.Assign):
            for target in item.targets:
                if isinstance(target, ast.Name):
                    imports.pop(target.id, None)

    def has_source(call: ast.Call) -> bool:
        return any(
            keyword.arg == "source" and ast.unparse(keyword.value) in {
                "__file__", "Path(__file__)", "Path(__file__).resolve()",
                "Path(__file__).absolute()",
            }
            for keyword in call.keywords
        )

    def has_purpose(call: ast.Call) -> bool:
        values = [keyword.value for keyword in call.keywords if keyword.arg == "purpose"]
        if production:
            return len(values) == 1 and isinstance(values[0], ast.Constant) and values[0].value == "production"
        return not values or len(values) == 1 and isinstance(values[0], ast.Constant) and values[0].value is None
    for candidate in getattr(node, "decorator_list", []):
        if (
            isinstance(candidate, ast.Call) and isinstance(candidate.func, ast.Name)
            and imports.get(candidate.func.id) == "daemon_entrypoint"
            and candidate.args and isinstance(candidate.args[0], ast.Constant)
            and candidate.args[0].value == service
            and has_source(candidate)
            and has_purpose(candidate)
        ):
            return True
    body = node_body
    body = body[1:] if body and isinstance(body[0], ast.Expr) and (
        isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str)
    ) else body
    pure_setup = {
        "argparse.ArgumentParser", "parser.add_argument", "parser.parse_args",
        "sys.path.insert", "str", "int", "Path",
    }
    for statement in body:
        if isinstance(statement, ast.Try) and admission_import(statement) is not None:
            continue
        call = statement.value if isinstance(statement, (ast.Assign, ast.AnnAssign)) else None
        if isinstance(statement, (ast.With, ast.AsyncWith)) and len(statement.items) == 1:
            call = statement.items[0].context_expr
        if (
            isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and imports.get(call.func.id) == "admit_daemon_instance"
            and call.args and (
                isinstance(call.args[0], ast.Constant) and call.args[0].value == service
                or service.startswith("$") and ast.unparse(call.args[0]) == service[1:]
            )
            and has_source(call)
            and has_purpose(call)
        ):
            return True
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        if not isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Expr)):
            break
        calls = [item for item in ast.walk(statement) if isinstance(item, ast.Call)]
        if not calls or any(ast.unparse(item.func) not in pure_setup for item in calls):
            break
    return False


def verify(root: Path = ROOT, census_path: Path | None = None) -> list[str]:
    path = census_path or root / "tools" / "daemon-coverage.json"
    try:
        document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        prefixes: dict[str, str] = document["prefixes"]

        def expand(key: str) -> str:
            prefix, tail = key.split(":", 1)
            expanded = ("" if prefixes[prefix] == "." else prefixes[prefix] + "/") + tail
            filename = Path(expanded.split("::", 1)[0])
            if filename.is_absolute() or ".." in filename.parts:
                raise ValueError("census sources must remain repository-relative")
            return expanded

        entries: list[dict[str, Any]] = []
        for classification, sites in document["sites"].items():
            for key, count in sites.items():
                entries.append({
                    "site": expand(key),
                    "classification": classification, "count": count,
                })
        entrypoints: dict[str, str] = {expand(key): service for key, service in document["entrypoints"].items()}
        context_required = {expand(key) for key in document.get("context_required", [])}
        owners: dict[str, list[str]] = {
            expand(key): [expand(target) for target in targets]
            for key, targets in document.get("admission_owners", {}).items()
        }
        native_entries: dict[str, str] = {
            expand(key): service for key, service in document.get("native_entrypoints", {}).items()
        }
    except (OSError, ValueError, KeyError) as error:
        return [f"invalid daemon census: {error}"]
    entrypoint_files = {key.split("::", 1)[0] for key in entrypoints}
    native_entry_files = set(native_entries)
    problems: list[str] = []
    actual: dict[str, int] = {}
    functions: dict[str, ast.AST] = {}
    source_text: dict[str, str] = {}
    for file in source_files(root):
        relative = file.relative_to(root).as_posix()
        text = file.read_text(encoding="utf-8-sig")
        need_functions = relative in entrypoint_files
        if need_functions or relative in native_entry_files:
            source_text[relative] = text
        try:
            if file.suffix == ".py":
                sites, bodies = python_sites(text, relative, collect_functions=need_functions)
                if bodies:
                    functions.update({f"{relative}::{name}": node for name, node in bodies.items()})
            elif file.suffix in {".js", ".mjs", ".ts"}:
                sites = javascript_sites(text)
            else:
                sites = native_sites(text, docker=file.name.startswith(("Dockerfile", "Containerfile")))
        except SyntaxError as error:
            problems.append(f"{relative}: cannot verify source: {error}")
            continue
        actual.update({f"{relative}::{name}::{api}": count for (name, api), count in sites.items()})
    expected: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = entry.get("site", "")
        kind = entry.get("classification")
        if key in expected or kind not in CLASSIFICATIONS:
            problems.append(f"{key}: duplicate or invalid lifecycle classification")
        expected[key] = entry
        if actual.get(key) != entry.get("count"):
            problems.append(f"{key}: census count {entry.get('count')} != actual {actual.get(key, 0)}")
        if kind in {"resident", "supervised-service-child"}:
            targets = owners.get(key.split("::", 1)[0], [])
            if not targets or any(target not in entrypoints and target not in native_entries for target in targets):
                problems.append(f"{key}: persistent launch needs an admitted startup owner")
    for key, service in entrypoints.items():
        body = functions.get(key)
        if body is None:
            problems.append(f"{key}: missing entrypoint")
        elif not admitted(
            body, service, source_text[key.split("::", 1)[0]],
            production=key not in context_required,
        ):
            problems.append(f"{key}: entrypoint lacks shared startup admission ({service})")
    for filename, service in native_entries.items():
        text = source_text.get(filename, "")
        code = native_executable_text(text)
        code = code.replace("`\n", " ")
        pattern = (
            r"(?m)^\s*\$\w+\s*=\s*Enter-DaemonInstance\s+-Service\s+"
            + re.escape("'" + service + "'")
        )
        match = re.search(pattern, code)
        invocation = code[match.start():].splitlines()[0] if match else ""
        if (
            match is None or "daemon_instances.ps1" not in code
            or not re.search(r"-Purpose\s+production\b", invocation)
            or re.search(r"(?i)\bfunction\s+Enter-DaemonInstance\b", code)
        ):
            problems.append(f"{filename}: native entrypoint lacks shared startup admission ({service})")
    for helper in document.get("native_helpers", []):
        source = root / helper["source"]
        if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
            problems.append(f"{helper['source']}: native helper source leaves the repository")
            continue
        try:
            code = source.read_text(encoding="utf-8")
        except OSError:
            problems.append(f"{helper['source']}: missing native helper entrypoint")
            continue
        if source.suffix == ".py":
            try:
                tree = ast.parse(code)
            except SyntaxError:
                problems.append(f"{helper['source']}: invalid shared Python helper source")
                continue
            helper_bodies = [
                node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == helper["entrypoint"]
            ]
            entrypoint_present = len(helper_bodies) == 1
            commands: set[str] = set()
            for helper_body in helper_bodies:
                for node in ast.walk(helper_body):
                    if (
                        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "add_parser"
                    ):
                        commands.add(
                            node.args[0].value if node.args
                            and isinstance(node.args[0], ast.Constant)
                            and isinstance(node.args[0].value, str) else "<dynamic>"
                        )
        else:
            entrypoint_present = bool(re.search(
                r"\bint\s+" + re.escape(helper["entrypoint"]) + r"\s*\(", code,
            ))
            commands = set(re.findall(r'strcmp\s*\(\s*argv\[1\]\s*,\s*"([^"]+)"', code))
        if (
            helper.get("owner") != "agent_procutil.daemon_instances"
            or helper.get("protocol") != 1
            or not entrypoint_present
            or any(kind not in CLASSIFICATIONS for kind in helper["commands"].values())
        ):
            problems.append(f"{helper['source']}: invalid shared native helper classification")
        if commands != set(helper["commands"]):
            problems.append(f"{helper['source']}: native command census differs: {sorted(commands)}")
    for key, helper in document.get("finite_helpers", {}).items():
        filename = expand(key)
        source = root / filename
        if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
            problems.append(f"{filename}: finite helper source leaves the repository")
            continue
        try:
            sites, _ = python_sites(source.read_text(encoding="utf-8"), filename, finite=True)
        except (OSError, SyntaxError) as error:
            problems.append(f"{filename}: cannot verify finite helper: {error}")
            continue
        finite_commands = {
            name: count for (name, api), count in sites.items() if api == "subprocess.run"
        }
        if (
            helper.get("classification") not in {"finite-worker", "caller-contained"}
            or finite_commands != helper.get("commands")
            or any(api != "subprocess.run" for _, api in sites)
        ):
            problems.append(f"{filename}: finite helper command census differs")
    for key in actual.keys() - expected.keys():
        problems.append(f"{key}: unclassified shipped launch/service site")
    return sorted(problems)


def main() -> int:
    problems = verify()
    if problems:
        print("\n".join(problems))
        return 1
    print("check-daemon-coverage: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
