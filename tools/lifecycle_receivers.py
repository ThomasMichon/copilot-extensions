"""Prove statically that every declared application lifecycle step has an implemented receiver.

Installation invokes an application's primary console command with its declared setup and
start arguments, and the Manager install with the engine's own fixed arguments. A declaration
whose command never handles that argument fails only on a real machine. This reads the same
roster and declarations promotion uses, then parses the source reachable from the command's
entry module; it never imports, executes or installs an application.

The check accepts an explicit allowlist of registration shapes rather than modelling Python
binding. A declaration it cannot prove through a supported shape fails closed, naming the
location as "unsupported lifecycle-receiver registration shape at <file>:<line>; use a
supported form"; it never passes silently.

Supported receivers, in a reachable module outside any branch on ``__name__`` or
``TYPE_CHECKING`` and outside a function containing one:

* one comparison of a value with a string literal, or with a literal tuple, list or set of
  strings: ``argv[0] == "__source-start"``, ``argv[1:] == ["__source-setup"]``,
  ``argv[0] in ("__source-setup", "__source-start")``, ``"--apply" in rest``;
* ``<subparsers>.add_parser("<literal>", ...)``;
* ``for name in ("<literal>", ...):`` whose first statement calls ``.add_parser(name, ...)``,
  optionally chained, and whose body never rebinds ``name``.

Reachable modules are the entry module, its parent packages, and every first-party module an
``import a.b`` or ``from base import name`` statement in a reachable module names (``base``
only), including imports inside functions. A child module reached only through
``from base import child``, ``importlib.import_module`` or ``__import__`` is not followed.

Supported entry and removal callbacks are ``module:name`` where ``name`` has exactly one
module-scope binding: an undecorated top-level ``def``, or a top-level ``from base import name``
re-export from first-party source, followed to its definition. A dotted attribute path, any
other or repeated binding (assignment, ``del``, ``global``, a conditional or decorated
definition, a star import) or a child module of the same name is unsupported. Reflection
(``setattr``, ``globals()``, ``exec``) is outside the model.

Given each earlier declaration it reports the missing ``agent-index``, ``agent-chat-service`` and
``agent-pull-requests-service`` receivers. The real-tree scan is a source guard rather than a
promotion unit because it reads every application's source, which the unit packet admits only
file by file.
"""
from __future__ import annotations

import ast
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import materialize_source_applications as applications_source
from runtime_application_project import install_callbacks

ENGINE = "libs/installer-engine/runtime_application_install.py"
_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


@dataclass(frozen=True)
class Application:
    """One roster application's declared lifecycle and where its code lives."""

    name: str
    source: Path
    command: str
    entry: str
    arguments: tuple[str, ...]
    remove: str | None
    roots: tuple[Path, ...]


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _package_roots(project: Path, metadata: dict[str, Any]) -> list[Path]:
    """Import roots of one first-party project, in the order its build selects them."""
    tool = metadata.get("tool", {})
    find = tool.get("setuptools", {}).get("packages", {}).get("find", {}) if isinstance(tool, dict) else {}
    where = find.get("where", []) if isinstance(find, dict) else []
    names = [entry for entry in where if isinstance(entry, str)] if isinstance(where, list) else []
    roots = [project / name for name in (*names, "src")]
    return [root for root in dict.fromkeys(roots) if root.is_dir()] or [project]


def _metadata(project: Path) -> dict[str, Any]:
    return tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))


def _requirements(project: dict[str, Any]) -> Iterator[str]:
    values = [project.get("dependencies", [])]
    optional = project.get("optional-dependencies", {})
    if isinstance(optional, dict):
        values.extend(optional.values())
    for value in values:
        for requirement in value if isinstance(value, list) else []:
            match = _REQUIREMENT_NAME.match(requirement) if isinstance(requirement, str) else None
            if match:
                yield _normalized(match.group(1))


def _import_roots(
    first_party: dict[str, Path | None], source: Path, metadata: dict[str, Any],
) -> tuple[Path, ...]:
    """The application's own import roots first, then those of its first-party dependencies."""
    roots = _package_roots(source, metadata)
    seen = {source.resolve()}
    pending = list(_requirements(metadata.get("project", {})))
    while pending:
        directory = first_party.get(pending.pop(0))
        if directory is None or directory.resolve() in seen:
            continue
        seen.add(directory.resolve())
        dependency = _metadata(directory)
        roots.extend(_package_roots(directory, dependency))
        pending.extend(_requirements(dependency.get("project", {})))
    return tuple(dict.fromkeys(roots))


def implicit_arguments(engine: str) -> dict[str, list[tuple[str, ...]]]:
    """Fixed arguments the engine itself passes to one named application's command.

    The engine selects them as ``if record["name"] == "<name>": ... _run(record, [<literals>], ...)``.
    """
    found: dict[str, list[tuple[str, ...]]] = {}
    for node in ast.walk(ast.parse(engine)):
        if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
            continue
        test = node.test
        if not (
            len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.left, ast.Subscript) and isinstance(test.left.value, ast.Name)
            and test.left.value.id == "record" and _string(test.left.slice) == "name"
            and _string(test.comparators[0]) is not None
        ):
            continue
        name = _string(test.comparators[0])
        assert name is not None
        for statement in node.body:
            for call in ast.walk(statement):
                if (
                    isinstance(call, ast.Call) and _terminal(call.func) == "_run"
                    and len(call.args) >= 2 and isinstance(call.args[1], ast.List)
                ):
                    values = [_string(element) for element in call.args[1].elts]
                    if values and all(value is not None for value in values):
                        found.setdefault(name, []).append(tuple(value for value in values if value))
    return found


def applications(root: Path, *, engine: str | None = None) -> tuple[list[Application], list[str]]:
    """Every opted-in roster application with its declared lifecycle, plus declaration problems."""
    if engine is None and (root / ENGINE).is_file():
        engine = (root / ENGINE).read_text(encoding="utf-8")
    implicit = implicit_arguments(engine) if engine else {}
    first_party = applications_source._first_party(root)
    found: list[Application] = []
    problems: list[str] = []
    for source, name in applications_source._declared(root):
        label = source.relative_to(root).as_posix()
        try:
            metadata = _metadata(source)
            project = metadata.get("project", {})
            command = applications_source._identity(project)
            entry = project["scripts"][command]
            extras = list(project.get("optional-dependencies", {}) or {})
            arguments: list[str] = []
            for selected in ([], *([extra] for extra in extras), extras):
                for step in install_callbacks(command, extras=selected, metadata=metadata):
                    arguments.extend(step or [])
            for fixed in implicit.get(name, []):
                arguments.extend(fixed)
            settings = metadata.get("tool", {}).get("copilot-extensions", {}).get("application", {})
            remove = settings.get("remove") if isinstance(settings, dict) else None
            found.append(Application(
                name=name, source=source, command=command, entry=entry,
                arguments=tuple(dict.fromkeys(arguments)),
                remove=remove if isinstance(remove, str) else None,
                roots=_import_roots(first_party, source, metadata),
            ))
        except (OSError, KeyError, TypeError, AttributeError, ValueError) as error:
            problems.append(f"{label}: cannot read application {name!r} lifecycle declaration: {error}")
    return found, problems


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _terminal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


_UNSUPPORTED = "unsupported lifecycle-receiver registration shape at {}; use a supported form"
_GUARDS = frozenset({"__name__", "TYPE_CHECKING"})


def _literals(node: ast.AST) -> tuple[str, ...]:
    """The strings a literal stands for: a string, or a non-empty tuple, list or set of strings."""
    value = _string(node)
    if value is not None:
        return (value,)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and node.elts:
        values = [_string(element) for element in node.elts]
        strings = [value for value in values if value is not None]
        if len(strings) == len(values):
            return tuple(strings)
    return ()


def _compared(node: ast.Compare) -> tuple[str, ...]:
    """The literals one comparison dispatches a non-literal value on."""
    if len(node.ops) != 1:
        return ()
    left, right, operator = node.left, node.comparators[0], node.ops[0]
    if isinstance(operator, (ast.Eq, ast.NotEq)):
        literal, other = (_literals(left), right) if _literals(left) else (_literals(right), left)
        return literal if literal and not _literals(other) else ()
    if isinstance(operator, (ast.In, ast.NotIn)):
        value = _string(left)
        if value is not None:
            return () if _literals(right) else (value,)
        if not _literals(left) and isinstance(right, (ast.Tuple, ast.List, ast.Set)):
            return _literals(right)
    return ()


def _registers(statement: ast.stmt, name: str) -> bool:
    """Whether ``statement`` is a call chain through ``.add_parser(name, ...)``."""
    current: ast.AST | None = statement.value if isinstance(statement, (ast.Expr, ast.Assign)) else None
    while isinstance(current, ast.Call):
        function = current.func
        if (
            isinstance(function, ast.Attribute) and function.attr == "add_parser" and current.args
            and isinstance(current.args[0], ast.Name) and current.args[0].id == name
        ):
            return True
        current = function.value if isinstance(function, ast.Attribute) else None
    return False


def _rebinds(node: ast.AST) -> set[str]:
    """Every name anything inside ``node`` binds or unbinds, in any scope it contains."""
    bound: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and not isinstance(child.ctx, ast.Load):
            bound.add(child.id)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(child.name)
        elif isinstance(child, ast.arg):
            bound.add(child.arg)
        elif isinstance(child, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and child.name:
            bound.add(child.name)
        elif isinstance(child, ast.MatchMapping) and child.rest:
            bound.add(child.rest)
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            bound.update(alias.asname or alias.name.split(".")[0] for alias in child.names)
        elif isinstance(child, (ast.Global, ast.Nonlocal)):
            bound.update(child.names)
    return bound


def _received(nodes: Iterable[ast.AST]) -> set[str]:
    """Arguments the supported receiver shapes among ``nodes`` dispatch on."""
    received: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Compare):
            received.update(_compared(node))
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser" and node.args
        ):
            value = _string(node.args[0])
            if value is not None:
                received.add(value)
        elif (
            isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.target, ast.Name)
            and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) and node.body
            and _registers(node.body[0], node.target.id)
            and not any(node.target.id in _rebinds(statement) for statement in node.body)
        ):
            received.update(_literals(node.iter))
    return received


def _mentions_guard(node: ast.AST) -> bool:
    return any(
        (isinstance(child, ast.Name) and child.id in _GUARDS)
        or (isinstance(child, ast.Attribute) and child.attr == "TYPE_CHECKING")
        for child in ast.walk(node)
    )


def _branches_on_guard(node: ast.AST) -> bool:
    """Whether ``node`` runs some of its code only for one value of ``__name__`` or
    ``TYPE_CHECKING``."""
    if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
        return _mentions_guard(node.test)
    if isinstance(node, ast.BoolOp):
        return any(_mentions_guard(value) for value in node.values)
    if isinstance(node, ast.Match):
        return _mentions_guard(node.subject)
    if isinstance(node, ast.comprehension):
        return any(_mentions_guard(condition) for condition in node.ifs)
    return False


def _live(tree: ast.Module) -> Iterator[ast.AST]:
    """Nodes outside any guard branch and any function containing one, which could skip or
    return before its receiver behind a console script."""
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if _branches_on_guard(node):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and any(
            _branches_on_guard(child) for child in ast.walk(node)
        ):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _line(path: Path, text: str) -> int:
    """The first line of ``path`` containing ``text``, or 1."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 1
    return next((number for number, line in enumerate(lines, 1) if text in line), 1)


class _Sources:
    """Parsed first-party modules and their facts, shared by every application's index."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.trees: dict[Path, ast.Module | None] = {}
        self.nodes: dict[Path, list[ast.AST]] = {}
        self.receivers: dict[Path, set[str]] = {}
        self.listings: dict[Path, frozenset[str]] = {}

    def listing(self, root: Path) -> frozenset[str]:
        """Top-level importable names under one import root."""
        if root not in self.listings:
            names: set[str] = set()
            for entry in root.iterdir():
                if entry.is_dir():
                    names.add(entry.name)
                elif entry.suffix == ".py":
                    names.add(entry.stem)
            self.listings[root] = frozenset(names)
        return self.listings[root]

    def tree(self, path: Path) -> ast.Module | None:
        if path not in self.trees:
            try:
                self.trees[path] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
                self.trees[path] = None
        return self.trees[path]

    def live(self, path: Path, tree: ast.Module) -> list[ast.AST]:
        if path not in self.nodes:
            self.nodes[path] = list(_live(tree))
        return self.nodes[path]

    def received(self, path: Path, tree: ast.Module) -> set[str]:
        if path not in self.receivers:
            self.receivers[path] = _received(self.live(path, tree))
        return self.receivers[path]

    def location(self, path: Path, line: int) -> str:
        try:
            label = path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            label = path.as_posix()
        return f"{label}:{line}"

    def unsupported(self, path: Path, line: int) -> str:
        return _UNSUPPORTED.format(self.location(path, line))


class _Index:
    """First-party modules by dotted name, resolved lazily against ordered import roots."""

    def __init__(self, roots: Iterable[Path], sources: _Sources) -> None:
        self.roots = tuple(roots)
        self.sources = sources
        self.paths: dict[str, Path | None] = {}

    def path(self, module: str) -> Path | None:
        if module not in self.paths:
            parts = module.split(".")
            self.paths[module] = next((
                candidate
                for root in self.roots if parts[0] in self.sources.listing(root)
                for candidate in (
                    root.joinpath(*parts, "__init__.py"),
                    root.joinpath(*parts[:-1], parts[-1] + ".py"),
                )
                if candidate.is_file()
            ), None)
        return self.paths[module]

    def module(self, module: str) -> tuple[Path, ast.Module] | None:
        path = self.path(module)
        tree = self.sources.tree(path) if path else None
        return (path, tree) if path and tree else None


def _relative(package: str, level: int, name: str) -> str | None:
    """``name`` imported ``level`` dots relative to ``package``, or None beyond its top."""
    parts = package.split(".") if package else []
    if level - 1 >= len(parts):
        return None
    return ".".join([*parts[: len(parts) - (level - 1)], *([name] if name else [])])


def _package(module: str, path: Path) -> str:
    """The package relative imports in ``module`` resolve against."""
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def _base(node: ast.ImportFrom, package: str) -> str | None:
    return _relative(package, node.level, node.module or "") if node.level else node.module


def _imports(nodes: Iterable[ast.AST], package: str) -> Iterator[str]:
    """Modules the import statements among ``nodes`` name: ``import a.b`` loads ``a.b`` and
    ``from base import name`` loads ``base``."""
    for node in nodes:
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _base(node, package)
            if base:
                yield base


def _unfollowed(index: _Index, tree: ast.Module, package: str) -> Iterator[int]:
    """Lines where ``tree`` may load a first-party module the walk does not follow."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = _base(node, package)
            if base and any(
                alias.name != "*" and index.path(f"{base}.{alias.name}") is not None for alias in node.names
            ):
                yield node.lineno
        elif isinstance(node, ast.Call) and _terminal(node.func) in {"import_module", "__import__"}:
            yield node.lineno


_Reached = tuple[str, Path, ast.Module]


def _unreceived(index: _Index, entry: str, arguments: Iterable[str]) -> tuple[list[str], list[_Reached]]:
    """Arguments no first-party module reachable from ``entry`` receives, in declared order, and
    the modules reached.

    The walk is breadth-first from the entry module, with each module's parent packages, and
    stops once every argument has a receiver.
    """
    missing = dict.fromkeys(arguments)
    queue = deque([entry])
    visited: set[str] = set()
    reached: list[_Reached] = []
    while queue and missing:
        parts = queue.popleft().split(".")
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            if name in visited:
                continue
            visited.add(name)
            found = index.module(name)
            if found is None:
                continue
            path, tree = found
            reached.append((name, path, tree))
            for argument in index.sources.received(path, tree) & missing.keys():
                del missing[argument]
            queue.extend(_imports(index.sources.live(path, tree), _package(name, path)))
    return list(missing), reached


def _unsupported(index: _Index, reached: list[_Reached], argument: str) -> str | None:
    """Where reachable source may handle ``argument`` through an unsupported shape: its first
    literal mention, else the first first-party load the walk does not follow."""
    for _, path, tree in reached:
        lines = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == argument
        ]
        if lines:
            return index.sources.location(path, min(lines))
    for name, path, tree in reached:
        line = min(_unfollowed(index, tree, _package(name, path)), default=None)
        if line is not None:
            return index.sources.location(path, line)
    return None


def _bindings(tree: ast.Module, name: str) -> list[ast.AST]:
    """Every node binding ``name`` in ``tree``'s module scope, a ``global`` declaration of it
    anywhere, and every star import, in source order."""
    found: list[ast.AST] = [
        node for node in ast.walk(tree) if isinstance(node, ast.Global) and name in node.names
    ]
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                found.append(node)
            pending.extend(node.decorator_list)
            if isinstance(node, ast.ClassDef):
                pending.extend(node.bases)
                pending.extend(keyword.value for keyword in node.keywords)
            else:
                pending.append(node.args)
                pending.extend([node.returns] if node.returns else [])
            continue
        if isinstance(node, ast.Lambda):
            pending.append(node.args)
            continue
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) and node.id == name:
            found.append(node)
        elif isinstance(node, ast.Import) and any(
            (alias.asname or alias.name.split(".")[0]) == name for alias in node.names
        ):
            found.append(node)
        elif isinstance(node, ast.ImportFrom) and any(
            alias.name == "*" or (alias.asname or alias.name) == name for alias in node.names
        ):
            found.append(node)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == name:
            found.append(node)
        elif isinstance(node, ast.MatchMapping) and node.rest == name:
            found.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return sorted(found, key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)))


def _defined(index: _Index, module: str, name: str, seen: set[tuple[str, str]]) -> str | None:
    """Why ``name`` in ``module`` is not a supported implemented function, or None."""
    seen.add((module, name))
    path = index.path(module)
    if path is None:
        return f"module {module!r} is not in the application's first-party source"
    tree = index.sources.tree(path)
    if tree is None:
        return f"module {module!r} cannot be parsed"
    child = index.path(f"{module}.{name}")
    if child is not None:
        return f"{module!r} has a child module named {name!r}: " + index.sources.unsupported(child, 1)
    bindings = _bindings(tree, name)
    if not bindings:
        return f"{module!r} does not define {name!r}"
    stars = [
        node for node in bindings
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
    ]
    if stars or len(bindings) > 1:
        node = (stars or bindings)[0 if stars else 1]
        return f"{module!r} may bind {name!r} more than once: " + index.sources.unsupported(
            path, int(getattr(node, "lineno", 1)),
        )
    binding = bindings[0]
    line = int(getattr(binding, "lineno", 1))
    if not any(binding is statement for statement in tree.body):
        return f"{module!r} binds {name!r} inside another statement: " + index.sources.unsupported(path, line)
    if isinstance(binding, ast.FunctionDef):
        if binding.decorator_list:
            return f"{module!r} decorates {name!r}: " + index.sources.unsupported(path, line)
        return None
    if isinstance(binding, ast.ImportFrom):
        aliases = [alias for alias in binding.names if (alias.asname or alias.name) == name]
        base = _base(binding, _package(module, path))
        if len(aliases) != 1 or not base or (base, aliases[0].name) in seen:
            return f"{module!r} re-exports {name!r} ambiguously or in a cycle: " + index.sources.unsupported(
                path, line,
            )
        return _defined(index, base, aliases[0].name, seen)
    return f"{module!r} binds {name!r} other than by a top-level def or from-import: " + (
        index.sources.unsupported(path, line)
    )


def _callable(index: _Index, reference: str, declaration: Path) -> str | None:
    """Why the ``module:name`` reference declared in ``declaration`` is not a supported
    implemented function, or None."""
    module, separator, name = (part.strip() for part in reference.partition(":"))
    if not separator or not module or not name or "." in name:
        return f"{reference!r} is not a module:function reference: " + index.sources.unsupported(
            declaration, _line(declaration, reference),
        )
    return _defined(index, module, name, set())


def check(root: Path, *, engine: str | None = None) -> tuple[list[Application], list[str]]:
    """The roster checked, and every declared lifecycle argument, entry or removal callback
    without a supported implementation."""
    found, failures = applications(root, engine=engine)
    sources = _Sources(root)
    for application in found:
        label = f"{application.source.relative_to(root).as_posix()}: {application.name}"
        index = _Index(application.roots, sources)
        declaration = application.source / "pyproject.toml"
        missing = _callable(index, application.entry, declaration)
        if missing:
            failures.append(f"{label} command {application.command!r} entry {application.entry!r}: {missing}")
            continue
        module = application.entry.partition(":")[0].strip()
        unreceived, reached = _unreceived(index, module, application.arguments)
        for argument in unreceived:
            location = _unsupported(index, reached, argument)
            reason = (
                f"no supported receiver is reachable from {module!r}: " + _UNSUPPORTED.format(location)
                if location else f"no module reachable from {module!r} receives it"
            )
            failures.append(
                f"{label} declares lifecycle argument {argument!r} for command "
                f"{application.command!r}, but {reason}"
            )
        if application.remove is not None:
            missing = _callable(index, application.remove, declaration)
            if missing:
                failures.append(f"{label} removal callback {application.remove!r}: {missing}")
    return found, failures
