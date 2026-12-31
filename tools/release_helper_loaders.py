"""Conservative, data-only discovery of release helper file-loading edges."""
from __future__ import annotations

import ast
import hashlib
import sys
from collections import Counter
from copy import copy
from pathlib import PurePosixPath
from typing import NoReturn, cast

from promotion_unit_contract import UnitEvidenceError, relative_file
from release_native_paths import (
    COMPLETE_PROVIDERS, COMPOSED_IMPORTS, CONTEXT, CONTEXT_BASE, NATIVE_CACHE_INITS, ORIGINS,
    PATH_PARAMETERS, READ_GLOBALS, REGIONS, RETAINED_PROVIDER_GLOBALS, RUNTIME, SLOT_OWNERSHIP,
    indirect_component_reference, match_native_region, native_binding_allowed, native_initial_bindings,
    native_namespace_allowed, provider_signature_matches,
    ordinary_type_query, plain_type_reference,
)
from retained_actor_presentation import (
    legacy_guardian_projection,
    snapshot_guardian_projection,
)

_SPEC = "importlib.util.spec_from_file_location"
_MODULE = "importlib.util.module_from_spec"
_UNSUPPORTED = {"SourceFileLoader", "SourcelessFileLoader", "load_module"}
_ACTOR_PRIVATE = {"_load_resource", "_supervise_windows"}
_RETAINED_PRIVATE = {"_guardian_packet", "_load_guardian_resources", "_run_guardian_child"}
_PRIVATE_BOUNDARIES = _ACTOR_PRIVATE | _RETAINED_PRIVATE
_SENSITIVE = _UNSUPPORTED | _PRIVATE_BOUNDARIES | {
    "spec_from_file_location", "module_from_spec", "exec_module", "_load_module",
}
_ADAPTER = cast(ast.FunctionDef, ast.parse(
    "def _load_module(path, name):\n"
    "    spec = importlib.util.spec_from_file_location(name, path)\n"
    "    module = importlib.util.module_from_spec(spec)\n"
    "    assert spec.loader is not None\n"
    "    spec.loader.exec_module(module)\n"
    "    return module\n"
).body[0])
_TOOL_ROOT = ast.parse('tool_root = (trusted_source or scratch) / "tools"').body[0]
_ACTOR_SOURCE = "libs/installer-engine/installer_engine_process.py"
_RETAINED_ACTOR_SHA256 = "689db795d0e738890462073d22aa6dac2a31f93be1c74b1d2fe483d1513ec4e7"
_RETAINED_ACCOUNTING_ACTOR_SHA256 = "cd63e0203c0625f6deab85cd795fb4fe96bbfd4f1112b4aba51537795be54f54"
_RETAINED_STREAMING_ACTOR_SHA256 = "e35bbcb5168b98f4c2a9a1eaae287b6d671acf857135d84bf8325a1bfc89d067"
_RETAINED_PROGRESS_ACTOR_SHA256 = "7023003b6250a95a222ddf8db8ebd0182ce3b5ab687141fe24fb7de9a9207e74"
_RETAINED_SCOPE_ACTOR_SHA256 = "b059d417bbb02f9018c22c86c00d62680d8ffbbf332db1ca478a5794f0896c71"
_RETAINED_PROGRESS_SCOPE_ACTOR_SHA256 = "68c3d6ef5428d83748ec42aa0b9d62f501f36169818994c4275fa7f6598c7d60"
_RETAINED_PURE_COMPONENT_ACTOR_SHA256 = "1ba21cb3914ad97408bcd8e92d6fe9f36cb70f7eee53924b17a7336e2d6cc181"
_RETAINED_DIAGNOSTICS_ACTOR_SHA256 = "42b4d4b69890c1f4d3313c1192733ea9632a84d8a505bf3ae66a2c1325fb3818"
_RETAINED_OPTIONAL_ARCHIVE_ACTOR_SHA256 = "0ab4b8397a535026869799247d6601ecc77be6e23b6602d366e91bb1bb6698a8"
_RETAINED_PRIVATE_SCOPE_ACTOR_SHA256 = "2364d090919b94804cc7f2d057137193eaa94201056ab712ff1516fa0b6acc69"
_RETAINED_SHORT_SLOT_ACTOR_SHA256 = "ae2a3703c60c33f9ae828e685cbd7615564324a967d575369c45c9c4bc028bbc"
_RESOURCE_ADAPTER = cast(ast.FunctionDef, ast.parse(
    "def _load_resource(name, path):\n"
    "    spec = importlib.util.spec_from_file_location(name, path)\n"
    "    if spec is None or spec.loader is None:\n"
    '        raise ImportError("installer guardian resource could not be loaded")\n'
    "    module = importlib.util.module_from_spec(spec)\n"
    "    sys.modules[name] = module\n"
    "    spec.loader.exec_module(module)\n"
    "    return module\n"
).body[0])
# Product/runtime actors are not repository implementation edges. These are
# the only resource calls admitted through the exact private adapter above.
_EXTERNAL_RUNTIME_LOADS = tuple(
    ast.parse(expression, mode="eval").body for expression in (
        '_load_resource("installer_guardian_runtime", args.runtime_path)',
        '_load_resource("installer_guardian_procutil", args.procutil_path)',
    )
)
_OWNED_RUNTIME_MAIN = ast.parse(
    "_supervise_windows(args, args.command[1:])", mode="eval",
).body
_MAIN_GUARD = ast.parse('__name__ == "__main__"', mode="eval").body
_SUPERVISOR_ARGS = cast(ast.FunctionDef, ast.parse("def _supervise_windows(args, argv): pass").body[0]).args
_DYNAMIC_OPERATIONS = {
    "importlib.import_module", "builtins.__import__", "runpy.run_path",
    "runpy.run_module", "builtins.exec", "builtins.eval",
}
_DYNAMIC_NAMESPACES = {"importlib", "builtins", "runpy"}
_DYNAMIC_NAMESPACE_ESCAPES = {
    f"{namespace}.{attribute}" for namespace in _DYNAMIC_NAMESPACES
    for attribute in ("__dict__", "__getattribute__", "__getattr__")
}
_DIRECT_EXEC = "@direct-builtin-exec"
# These installed-slot actors resolve product inputs, not repository helpers.
# Pin the complete signature/body AST, including path and receipt validation;
# changed actors require explicit requalification, never a path-only exception.
_INSTALLED_ACTORS = {
    "libs/agent-procutil/src/agent_procutil/windows_broker_cell.py": (
        "validate", "cb3f5d340bbd1a1ec274a5f9dc076ed1bc535c876afb736bb33ae5ebaaf26d74",
        ("importlib", "os", "stat", "sys", "Path"),
    ),
    "libs/agent-procutil/src/agent_procutil/windows_broker_retention.py": (
        "runtime_component", "e27fd235b40ce6dec13f48d908df90b75d0e47f6d4ecf67e6323ceb793401dd1",
        ("importlib", "stat", "Path"),
    ),
}


def _without_empty_type_parameters(node: ast.AST) -> ast.AST:
    """Keep the original tree untouched, copying only changed branches."""
    replacement = node
    for field, value in ast.iter_fields(node):
        if (
            field == "type_params" and value == []
            and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ):
            # Python 3.12 added this empty field; nonempty type parameters stay pinned.
            if replacement is node:
                replacement = copy(node)
            vars(replacement)["_fields"] = tuple(name for name in node._fields if name != field)
            continue
        normalized: object
        if isinstance(value, ast.AST):
            normalized = _without_empty_type_parameters(value)
        elif isinstance(value, list):
            items = value
            for index, item in enumerate(value):
                if isinstance(item, ast.AST):
                    child = _without_empty_type_parameters(item)
                    if child is not item:
                        if items is value:
                            items = value.copy()
                        items[index] = child
            normalized = items
        else:
            continue
        if normalized is not value:
            if replacement is node:
                replacement = copy(node)
            setattr(replacement, field, normalized)
    return replacement


def _dump_ast(tree: ast.AST) -> str:
    normalized = _without_empty_type_parameters(tree)
    options = {"show_empty": True} if sys.version_info >= (3, 13) else {}
    return ast.dump(normalized, **options)


def _actor_digest(function: ast.FunctionDef) -> str:
    signature = _dump_ast(function.args)
    body = _dump_ast(ast.Module(body=function.body, type_ignores=[]))
    return hashlib.sha256((signature + "\n" + body).encode("utf-8")).hexdigest()


def _spelling(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _spelling(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _scope_nodes(scope: ast.AST) -> list[ast.AST]:
    """Keep bindings in their lexical scope, including definition-time inputs."""
    nodes: list[ast.AST] = [scope]
    stack: list[ast.AST] = list(ast.iter_child_nodes(scope))
    while stack:
        child = stack.pop()
        nodes.append(child)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            for field, value in ast.iter_fields(child):
                if field == "body":
                    continue
                if isinstance(value, ast.AST):
                    nodes.extend(ast.walk(value))
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, ast.AST):
                            nodes.extend(ast.walk(item))
        else:
            stack.extend(ast.iter_child_nodes(child))
    return nodes


class _Discovery:
    def __init__(self, tree: ast.Module, relative: str):
        self.tree = tree
        self.relative = relative_file(relative)
        if ":" in relative:
            raise UnitEvidenceError(f"noncanonical release implementation path: {relative}")
        parents: dict[ast.AST, ast.AST] = {}
        sensitive_loads: list[ast.AST] = []
        file_rebound = False
        stack: list[ast.AST] = [tree]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == "__file__":
                    file_rebound = True
                elif isinstance(node.ctx, ast.Load) and node.id in _SENSITIVE:
                    sensitive_loads.append(node)
            elif isinstance(node, ast.Attribute):
                if isinstance(node.ctx, ast.Load) and node.attr in _SENSITIVE:
                    sensitive_loads.append(node)
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == "__file__":
                file_rebound = True
            elif isinstance(node, ast.MatchMapping) and node.rest == "__file__":
                file_rebound = True
            for child in ast.iter_child_nodes(node):
                parents[child] = node
                stack.append(child)
        self.parents = parents
        self._file_rebound = file_rebound
        self._sensitive_loads = sensitive_loads
        self.result: set[str] = set()
        self.handled: set[ast.Call] = set()
        self.actor_adapter: ast.FunctionDef | None = None
        self.actor_supervisor: ast.FunctionDef | None = None
        self.actor_calls: set[ast.Call] = set()
        self.installed_actor: ast.FunctionDef | None = None

    def installed_runtime_boundary(self) -> None:
        contract = _INSTALLED_ACTORS.get(self.relative)
        if contract is None:
            return
        name, digest, _ = contract
        definitions = [
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        ]
        if (
            len(definitions) != 1 or not isinstance(definitions[0], ast.FunctionDef)
            or self.parents[definitions[0]] is not self.tree
            or definitions[0].decorator_list or _actor_digest(definitions[0]) != digest
        ):
            self.fail(self.tree, "installed runtime actor signature or body changed")
        self.installed_actor = definitions[0]

    def fail(self, node: ast.AST, reason: str) -> NoReturn:
        raise UnitEvidenceError(
            f"unsupported file-loading release implementation: {self.relative}:"
            f"{getattr(node, 'lineno', 0)}: {reason}"
        )

    def runtime_boundary(self) -> None:
        """Admit only the existing owned Windows product/runtime actor seam."""
        if self.relative != _ACTOR_SOURCE:
            return
        if any(
            isinstance(node, ast.FunctionDef) and node.name == "_load_guardian_resources"
            for node in self.tree.body
        ):
            fingerprint = hashlib.sha256(
                _dump_ast(self.tree).encode("utf-8"),
            ).hexdigest()
            if fingerprint not in {
                _RETAINED_ACTOR_SHA256, _RETAINED_ACCOUNTING_ACTOR_SHA256,
                _RETAINED_STREAMING_ACTOR_SHA256,
                _RETAINED_PROGRESS_ACTOR_SHA256,
                _RETAINED_SCOPE_ACTOR_SHA256,
                _RETAINED_PROGRESS_SCOPE_ACTOR_SHA256,
                _RETAINED_PURE_COMPONENT_ACTOR_SHA256,
                _RETAINED_DIAGNOSTICS_ACTOR_SHA256,
                _RETAINED_OPTIONAL_ARCHIVE_ACTOR_SHA256,
                _RETAINED_PRIVATE_SCOPE_ACTOR_SHA256,
                _RETAINED_SHORT_SLOT_ACTOR_SHA256,
            }:
                actor = snapshot_guardian_projection(self.tree, _dump_ast)
                projected = legacy_guardian_projection(
                    self.tree if actor is None else actor, _dump_ast,
                )
                if projected is None or hashlib.sha256(
                    _dump_ast(projected).encode("utf-8"),
                ).hexdigest() != _RETAINED_SHORT_SLOT_ACTOR_SHA256:
                    self.fail(self.tree, "retained runtime actor source shape changed")
                fingerprint = _RETAINED_SHORT_SLOT_ACTOR_SHA256
            if fingerprint in {
                _RETAINED_DIAGNOSTICS_ACTOR_SHA256,
                _RETAINED_OPTIONAL_ARCHIVE_ACTOR_SHA256,
                _RETAINED_PRIVATE_SCOPE_ACTOR_SHA256,
                _RETAINED_SHORT_SLOT_ACTOR_SHA256,
            }:
                self.actor_adapter = next(
                    node for node in self.tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "_load_resource"
                )
            # This exact actor transports a complete source bundle, not file
            # loader edges. Foreign modules still cannot access its private seams.
            self.actor_calls.update(
                node for node in ast.walk(self.tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _PRIVATE_BOUNDARIES
            )
            return
        definitions = [
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in _ACTOR_PRIVATE
        ]
        if not definitions:
            return
        adapters = [node for node in definitions if node.name == "_load_resource"]
        supervisors = [node for node in definitions if node.name == "_supervise_windows"]
        if (
            len(adapters) != 1 or len(supervisors) != 1
            or not all(
                isinstance(node, ast.FunctionDef) and self.parents[node] is self.tree
                and not node.decorator_list for node in definitions
            )
        ):
            self.fail(self.tree, "private runtime boundary requires unique top-level functions")
        adapter, supervisor = cast(ast.FunctionDef, adapters[0]), cast(ast.FunctionDef, supervisors[0])
        if (
            ast.dump(ast.Module(body=adapter.body, type_ignores=[]))
            != ast.dump(ast.Module(body=_RESOURCE_ADAPTER.body, type_ignores=[]))
            or ast.dump(adapter.args) != ast.dump(_RESOURCE_ADAPTER.args)
            or ast.dump(supervisor.args) != ast.dump(_SUPERVISOR_ARGS)
        ):
            self.fail(adapter, "external runtime adapter body or signature changed")
        expected = Counter(ast.dump(call) for call in _EXTERNAL_RUNTIME_LOADS)
        observed: Counter[str] = Counter()
        main_calls = 0
        for node in ast.walk(self.tree):
            if (
                isinstance(node, ast.Name) and node.id in _ACTOR_PRIVATE
                and isinstance(node.ctx, (ast.Store, ast.Del))
                or isinstance(node, ast.arg) and node.arg in _ACTOR_PRIVATE
                or isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
                and node.name in _ACTOR_PRIVATE
                or isinstance(node, ast.MatchMapping) and node.rest in _ACTOR_PRIVATE
                or isinstance(node, (ast.Global, ast.Nonlocal))
                and _ACTOR_PRIVATE.intersection(node.names)
            ):
                self.fail(node, "private runtime boundary is rebound")
            if not (
                isinstance(node, ast.Name) and node.id in _ACTOR_PRIVATE
                and isinstance(node.ctx, ast.Load)
            ):
                continue
            call = self.parents.get(node)
            if not isinstance(call, ast.Call) or call.func is not node:
                self.fail(node, "private runtime boundary cannot be aliased")
            ancestors = []
            current = self.parents.get(call)
            while current is not None:
                ancestors.append(current)
                current = self.parents.get(current)
            lexical = next((
                parent for parent in ancestors
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef))
            ), self.tree)
            if node.id == "_load_resource":
                key = ast.dump(call)
                if lexical is not supervisor or key not in expected:
                    self.fail(call, "unrecognized external runtime resource call")
                observed[key] += 1
            elif (
                lexical is not self.tree or ast.dump(call) != ast.dump(_OWNED_RUNTIME_MAIN)
                or not any(
                    isinstance(parent, ast.If) and self.parents.get(parent) is self.tree
                    and ast.dump(parent.test) == ast.dump(_MAIN_GUARD)
                    and (call if index == 0 else ancestors[index - 1]) in parent.body
                    for index, parent in enumerate(ancestors)
                )
            ):
                self.fail(call, "private runtime supervisor is callable only from owned main")
            else:
                main_calls += 1
            self.actor_calls.add(call)
        if observed != expected or main_calls != 1:
            self.fail(self.tree, "external runtime boundary requires exactly two resource loads and owned main")
        self.actor_adapter = adapter
        self.actor_supervisor = supervisor

    def dominates(self, binding: ast.AST, use: ast.AST) -> bool:
        parent = self.parents.get(binding)
        if parent is None:
            return False
        for _, value in ast.iter_fields(parent):
            if isinstance(value, list) and binding in value:
                current = use
                while current in self.parents and self.parents[current] is not parent:
                    current = self.parents[current]
                return current in value and value.index(binding) < value.index(current)
        return False

    def binding(self, call: ast.Call, writes: Counter[str]) -> tuple[str, ast.AST]:
        parent = self.parents.get(call)
        if isinstance(parent, ast.Assign) and parent.value is call and len(parent.targets) == 1:
            target = parent.targets[0]
        elif isinstance(parent, ast.AnnAssign) and parent.value is call:
            target = parent.target
        else:
            self.fail(call, "loader result requires a direct single-name binding")
        if not isinstance(target, ast.Name) or writes[target.id] != 1:
            self.fail(call, "loader binding is reassigned or unsupported")
        return target.id, parent

    def native_region(self, scope: ast.AST, source: str, *, direct: bool = False) -> set[ast.AST]:
        parents = (
            parent for parent in ([scope] if direct else _scope_nodes(scope))
            if parent is scope or not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        )
        region = match_native_region(parents, source)
        if region is None:
            self.fail(scope, "native read origin or loader sequence changed")
        return region

    def native_loads(self, scope: ast.AST, writes: Counter[str], aliases: dict[str, str]) -> set[ast.AST]:
        if scope is self.tree and (cache := NATIVE_CACHE_INITS.get(self.relative)):
            if writes[cache[0]] != 1:
                self.fail(scope, "native provider cache is rebound")
            return self.native_region(scope, cache[1], direct=True)
        if not isinstance(scope, ast.FunctionDef) or self.parents.get(scope) is not self.tree:
            return set()
        key = (self.relative, scope.name)
        templates = REGIONS.get(key)
        if templates is None:
            return set()
        if any(writes[name] for name in READ_GLOBALS.get(key, ())):
            self.fail(scope, "canonical native read input is shadowed")
        runtime_provider = scope.name in COMPLETE_PROVIDERS
        region = {
            node for template in templates for node in self.native_region(scope, template, direct=runtime_provider)
        }
        files = ORIGINS.get(key, ())
        if scope.name == "_load_fragments":
            declarations = [
                node.value for node in self.tree.body if isinstance(node, ast.Assign)
                and len(node.targets) == 1 and _spelling(node.targets[0]) == "_FRAGMENT_FILES"
            ]
            if len(declarations) != 1 or not isinstance(declarations[0], ast.Tuple):
                self.fail(scope, "native fragment origins are not a static tuple")
            fragments = [self.literal_path(node) for node in declarations[0].elts]
            if not fragments or any(
                not file.startswith("_installation_context_") or "/" in file or not file.endswith(".py")
                for file in fragments
            ):
                self.fail(scope, "unsupported native fragment origin")
            files = tuple(CONTEXT + file for file in fragments)
        if scope.name in {"native_path", "_native_fragment", "_fragment_directory"}:
            body = scope.body[1:] if ast.get_docstring(scope) is not None else scope.body
            if any(node not in region for node in body):
                self.fail(scope, "native path transformation changed")
        if runtime_provider:
            if not provider_signature_matches(scope):
                self.fail(scope, "native runtime provider signature changed")
            if any(node not in region for node in scope.body[int(ast.get_docstring(scope) is not None):]):
                self.fail(scope, "native runtime provider has an unqualified statement")
        decorators = scope.decorator_list
        if scope.name in {"_runtime", "_short_slot_reader"}:
            if (
                [ast.unparse(node) for node in decorators] != ["lru_cache(maxsize=1)"]
                or aliases.get("lru_cache") != "functools.lru_cache"
            ):
                self.fail(scope, "native runtime cache binding changed")
        elif decorators:
            self.fail(scope, "native loader decorator is unsupported")
        imports = {
            "Path": "pathlib.Path", "cast": "typing.cast", "ModuleType": "types.ModuleType",
            **{name: name for name in ("importlib", "os", "runpy", "sys", "stat")},
        }
        if self.relative == SLOT_OWNERSHIP:
            del imports["Path"]
            del imports["cast"]
        for node in region:
            if isinstance(node, ast.Name) and node.id in imports and aliases.get(node.id) != imports[node.id]:
                self.fail(node, "native loader import is rebound")
        stores = Counter(node.id for node in region if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
        inputs = {node.id for node in region if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        arguments = {node.arg for node in ast.walk(scope.args) if isinstance(node, ast.arg)}
        if scope.name in PATH_PARAMETERS and arguments != {PATH_PARAMETERS[scope.name]}:
            self.fail(scope, "native path input must be the canonical parameter")
        stores.update(arguments & inputs)
        if any(writes[name] != count for name, count in stores.items()):
            self.fail(scope, "native read origin is rebound")
        self.result.update(files)
        self.handled.update(node for node in region if isinstance(node, ast.Call))
        return region

    def path(self, node: ast.AST, aliases: dict[str, str], tool_root: bool) -> PurePosixPath:
        if isinstance(node, ast.Name) and node.id == "tool_root" and tool_root:
            return PurePosixPath("tools")
        if (
            isinstance(node, ast.Call) and self.resolve(node.func, aliases) == "pathlib.Path"
            and len(node.args) == 1 and not node.keywords
            and isinstance(node.args[0], ast.Name) and node.args[0].id == "__file__"
        ):
            return PurePosixPath(self.relative)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            base = self.path(node.value, aliases, tool_root)
            if base == PurePosixPath("."):
                self.fail(node, "self-file path escapes repository")
            return base.parent
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "resolve" and not node.args and not node.keywords:
                return self.path(node.func.value, aliases, tool_root)
            if node.func.attr == "with_name" and len(node.args) == 1 and not node.keywords:
                name = self.literal_path(node.args[0])
                if "/" in name:
                    self.fail(node, "with_name requires one literal filename")
                base = self.path(node.func.value, aliases, tool_root)
                if base == PurePosixPath("."):
                    self.fail(node, "with_name requires a self-file path")
                return base.with_name(name)
        if (
            isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents" and isinstance(node.slice, ast.Constant)
            and type(node.slice.value) is int and node.slice.value >= 0
        ):
            base = self.path(node.value.value, aliases, tool_root)
            if node.slice.value >= len(base.parents):
                self.fail(node, "self-file parents index escapes repository")
            return base.parents[node.slice.value]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.path(node.left, aliases, tool_root) / self.literal_path(node.right)
        self.fail(node, "file path is not a supported self-file-relative expression")

    def literal_path(self, node: ast.AST) -> str:
        if (
            not isinstance(node, ast.Constant) or not isinstance(node.value, str)
            or not node.value or "\\" in node.value or ":" in node.value
            or node.value.startswith("/")
            or any(part.casefold() in ("", ".", "..", ".git") for part in node.value.split("/"))
        ):
            self.fail(node, "file path must be a non-escaping literal relative path")
        return node.value

    @staticmethod
    def resolve(node: ast.AST, aliases: dict[str, str]) -> str:
        spelling = _spelling(node)
        root, separator, suffix = spelling.partition(".")
        if root not in aliases:
            return ""
        return aliases[root] + (separator + suffix if separator else "")

    def dynamic_modules(
        self, nodes: list[ast.AST], writes: Counter[str],
        imports: dict[str, set[str]], inherited: dict[str, set[str]] | None,
        *, native: set[ast.AST] | None,
    ) -> dict[str, set[str]]:
        """Reject escaped executable bindings outside the owned read regions."""
        if native is None and not self.relative.startswith("tools/"):
            return {}
        operations = _DYNAMIC_OPERATIONS if native is None else _DYNAMIC_OPERATIONS | {
            "builtins.compile", "builtins.globals", "builtins.locals", "builtins.vars",
            "builtins.type", "builtins.getattr", "builtins.hasattr", "builtins.setattr", "builtins.delattr",
        }
        origins = {
            name: set(targets) for name, targets in (
                inherited if inherited is not None else {
                    "__import__": {"builtins.__import__"},
                    "eval": {"builtins.eval"},
                    "exec": {_DIRECT_EXEC},
                }
            ).items()
        }
        if native is not None:
            for name in ("compile", "type", "getattr", "hasattr", "setattr", "delattr"):
                origins.setdefault(name, {f"builtins.{name}"})
        for name, targets in imports.items():
            relevant = targets.intersection(_DYNAMIC_NAMESPACES | operations | _DYNAMIC_NAMESPACE_ESCAPES)
            if relevant:
                origins.setdefault(name, set()).update(relevant)
        if writes["exec"] and _DIRECT_EXEC in origins.get("exec", set()):
            origins["exec"].remove(_DIRECT_EXEC)
            origins["exec"].add("builtins.exec")
        for node in nodes:
            if (
                isinstance(node, ast.ImportFrom) and not node.level
                and node.module in _DYNAMIC_NAMESPACES
                and any(item.name == "*" for item in node.names)
            ):
                self.fail(node, "wildcard dynamic module or executable import")
            if not isinstance(node, (ast.Name, ast.Attribute)):
                continue
            spelling = _spelling(node)
            root, separator, suffix = spelling.partition(".")
            targets = {
                target + (separator + suffix if separator else "")
                for target in origins.get(root, ())
            }
            parent = self.parents.get(node)
            if not isinstance(node.ctx, ast.Load):
                if native is not None and isinstance(node, ast.Attribute) and (
                    origins.get(root, set()) & _DYNAMIC_NAMESPACES
                ):
                    self.fail(node, "native executable namespace is mutated")
                continue
            if native is not None:
                if node in native and targets in ({"runpy"}, {"runpy.run_path"}):
                    continue
                if targets == {"builtins.type"} and plain_type_reference(node, self.parents):
                    continue
                if (
                    self.relative == RUNTIME + "versioned_runtime_source.py"
                    and targets == {"importlib.import_module"} and not writes[root]
                    and isinstance(parent, ast.Call) and parent.func is node
                    and ast.unparse(parent) == "import_module('tomllib')"
                ):
                    continue
            if isinstance(node, ast.Name) and isinstance(parent, ast.Call) and parent.func is node:
                direct_exec = node.id == "exec" and targets == {_DIRECT_EXEC}
                direct_compile = node.id == "compile" and targets == {"builtins.compile"}
                # In tools the parent guard owns direct exec. Native reads must match their own region.
                if (native is None and direct_exec) or (
                    native is not None and node in native and (direct_exec or direct_compile)
                ):
                    continue
                if (
                    native is not None and node.id in {"type", "getattr", "hasattr", "setattr", "delattr"}
                    and targets == {f"builtins.{node.id}"} and not writes[node.id]
                    and (node.id != "type" or ordinary_type_query(parent, self.parents))
                ):
                    continue
            if (
                targets.intersection(operations | {_DIRECT_EXEC})
                or spelling in operations
            ):
                self.fail(node, "dynamic module loading or executable alias is not admitted")
            if targets.intersection(_DYNAMIC_NAMESPACE_ESCAPES) or (
                targets.intersection(_DYNAMIC_NAMESPACES)
                and not (isinstance(parent, ast.Attribute) and parent.value is node)
            ):
                self.fail(node, "dynamic module or executable namespace cannot escape")
        return origins

    def native_component_receiver(self, node: ast.Name | ast.Attribute, nodes: list[ast.AST],
                                  writes: Counter[str]) -> bool:
        if isinstance(node, ast.Name):
            return self.relative == RUNTIME + "versioned_runtime.py"
        if self.relative != RUNTIME + "versioned_runtime_source.py":
            return False
        receiver = node.value
        if isinstance(receiver, ast.Name):
            if writes[receiver.id] != 1:
                return False
            for binding in nodes:
                if (
                    isinstance(binding, ast.Assign) and len(binding.targets) == 1
                    and _spelling(binding.targets[0]) == receiver.id and self.dominates(binding, node)
                ):
                    receiver = binding.value
                    break
        return (
            isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "_runtime"
            and not receiver.args and not receiver.keywords
        )

    def scope(
        self, scope: ast.AST, inherited: dict[str, str],
        inherited_dynamic: dict[str, set[str]] | None = None,
    ) -> None:
        nodes = _scope_nodes(scope)
        writes = Counter(
            node.id for node in nodes
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
        )
        imports: dict[str, str] = {}
        import_counts: Counter[str] = Counter()
        import_targets: dict[str, set[str]] = {}

        def imported(local: str, target: str) -> None:
            imports[local] = target
            import_targets.setdefault(local, set()).add(target)
            import_counts[local] += 1
            writes[local] += 1

        for node in nodes:
            if isinstance(node, ast.Import):
                for item in node.names:
                    local = item.asname or item.name.split(".")[0]
                    if item.name.rsplit(".", 1)[-1] in _PRIVATE_BOUNDARIES or local in _PRIVATE_BOUNDARIES:
                        self.fail(node, "private runtime boundary cannot be imported")
                    imported(local, item.name if item.asname else local)
            elif isinstance(node, ast.ImportFrom):
                for item in node.names:
                    if item.name in _PRIVATE_BOUNDARIES or item.asname in _PRIVATE_BOUNDARIES:
                        self.fail(node, "private runtime boundary cannot be imported")
                    if item.name == "*" and node.module in ("importlib", "importlib.util", "importlib.machinery"):
                        self.fail(node, "wildcard loader import")
                    local = item.asname or item.name
                    imported(local, f"{node.module}.{item.name}" if not node.level else "")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not scope:
                writes[node.name] += 1
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                writes[node.name] += 1
            elif isinstance(node, ast.MatchMapping) and node.rest:
                writes[node.rest] += 1
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for node in ast.walk(scope.args):
                if isinstance(node, ast.arg):
                    writes[node.arg] += 1
        aliases = {name: target for name, target in inherited.items() if not writes[name]}
        aliases.update({
            name: target for name, target in imports.items()
            if writes[name] == import_counts[name] and len(import_targets[name]) == 1
        })
        # Shadowed imports must not turn a known loader alias into an invisible call.
        tainted = {name for name in inherited | imports if writes[name] and name not in aliases}
        for node in nodes:
            if isinstance(node, ast.Call) and _spelling(node.func).split(".")[0] in tainted:
                root = _spelling(node.func).split(".")[0]
                targets = import_targets.get(root, set()) | {inherited.get(root, "")}
                leaf = _spelling(node.func).rsplit(".", 1)[-1]
                if leaf in _SENSITIVE | {"Path"} or any(
                    target.rsplit(".", 1)[-1] in _SENSITIVE | {"Path"} for target in targets
                ):
                    self.fail(node, "loader or path import is shadowed")
        is_context = self.relative == CONTEXT + "installation_context.py"
        is_slot = self.relative == SLOT_OWNERSHIP
        is_runtime = self.relative.startswith(RUNTIME)
        is_fragment = (
            self.relative.startswith(CONTEXT + "_installation_context_")
            and not self.relative.endswith("_worker.py")
        )
        owned_native = is_runtime or is_context or is_fragment or self.relative == CONTEXT + "_installation_slot_binding.py"
        native = self.native_loads(scope, writes, aliases)
        dynamic_origins = self.dynamic_modules(
            nodes, writes, import_targets, inherited_dynamic,
            native=native if owned_native else None,
        )
        if writes["__file__"]:
            for node in nodes:
                if isinstance(node, ast.Name) and node.id == "__file__" and isinstance(node.ctx, ast.Load):
                    self.fail(node, "self-file identity is rebound")
        if scope is self.actor_adapter:
            if aliases.get("importlib") != "importlib" or aliases.get("sys") != "sys":
                self.fail(scope, "external runtime adapter imports are rebound")
            self.handled.update(node for node in nodes if isinstance(node, ast.Call))
            return
        if scope is self.installed_actor:
            for name in _INSTALLED_ACTORS[self.relative][2]:
                expected = "pathlib.Path" if name == "Path" else name
                if aliases.get(name) != expected:
                    self.fail(scope, "installed runtime actor imports are rebound")
            self.handled.update(node for node in nodes if isinstance(node, ast.Call))
            return
        if scope is self.tree and is_fragment:
            for name, expected in COMPOSED_IMPORTS.items():
                if (writes[name] or self.relative == CONTEXT_BASE) and aliases.get(name) != expected:
                    self.fail(scope, "composed native context import is rebound")
            if any(writes[name] for name in ("_fragment_directory", "_native_fragment", "_FRAGMENT_FILES")):
                self.fail(scope, "composed native context origin helper is rebound")
        if owned_native:
            if "*" in imports:
                self.fail(scope, "wildcard import is unsupported in an owned native source")
            if any(writes[name] for name in ("compile", "exec", "getattr", "globals", "hasattr", "str")):
                self.fail(scope, "native loader builtin is rebound")
            if any(writes[name] for name in RETAINED_PROVIDER_GLOBALS):
                self.fail(scope, "native retained provider is rebound")
            if scope is self.tree:
                owners = {name for path, name in REGIONS if path == self.relative}
                definitions = {node.name for node in self.tree.body if isinstance(node, ast.FunctionDef)}
                if not owners <= definitions or any(writes[name] != 1 for name in owners):
                    self.fail(scope, "native loader owner is missing or rebound")
                if is_context and writes["_FRAGMENT_FILES"] != 1:
                    self.fail(scope, "native fragment origins are rebound")
            for node in nodes:
                if not native_binding_allowed(node, native, self.parents, self.relative):
                    self.fail(node, "native global namespace cannot escape or be rebound")
                if (
                    is_slot and self.resolve(node, aliases) in {"runpy", "runpy.run_path", "runpy.run_module"}
                    and node not in native
                ):
                    self.fail(node, "native slot reader has no qualified file origin")
                if (
                    isinstance(node, (ast.Name, ast.Attribute)) and node not in native
                    and not native_namespace_allowed(node, self.parents, inherited, import_targets, self.relative, aliases)
                ):
                    self.fail(node, "native loader namespace is mutated or escapes")
        if is_runtime:
            primitive = self.relative == RUNTIME + "versioned_runtime.py"
            is_source = self.relative == RUNTIME + "versioned_runtime_source.py"
            if writes["_runtime_component"] != int(primitive and scope is self.tree) or (
                is_source and writes["_runtime"] != int(scope is self.tree)
            ):
                self.fail(scope, "canonical native component owner is rebound")
            for node in nodes:
                if (isinstance(node, ast.Attribute) and node.attr == "_runtime_component"
                        and not isinstance(node.ctx, ast.Load)):
                    self.fail(node, "native component loader attribute is mutated")
                if indirect_component_reference(node, native):
                    self.fail(node, "native component loader cannot be accessed indirectly")
                if not isinstance(node, (ast.Name, ast.Attribute)) or not isinstance(node.ctx, ast.Load):
                    continue
                identifier = getattr(node, "id", getattr(node, "attr", ""))
                short_reader = (
                    self.relative == RUNTIME + "versioned_runtime_construction.py"
                    and isinstance(scope, ast.FunctionDef) and scope.name == "read_version_dir"
                    and identifier == "component"
                )
                if not short_reader and identifier != "_runtime_component":
                    continue
                parent = self.parents.get(node)
                if short_reader and isinstance(scope, ast.FunctionDef):
                    if writes["component"] != 1 or not any(
                        isinstance(arg, ast.arg) and arg.arg == "component" for arg in ast.walk(scope.args)
                    ):
                        self.fail(node, "native slot component callback is rebound")
                elif not self.native_component_receiver(node, nodes, writes):
                    self.fail(node, "native component receiver is not canonical")
                if (
                    primitive
                    and isinstance(parent, ast.keyword) and parent.arg == "component"
                    and isinstance(receiver := self.parents[parent], ast.Call)
                    and _spelling(receiver.func) == "read_version_dir"
                    and isinstance(receiver.func, ast.Attribute) and isinstance(receiver.func.value, ast.Call)
                    and ast.unparse(receiver.func.value) == "_runtime_component('versioned_runtime_construction')"
                ):
                    continue
                if not isinstance(parent, ast.Call) or parent.func is not node or len(parent.args) != 1 or parent.keywords:
                    self.fail(node, "native runtime component requires a literal name")
                name = self.literal_path(parent.args[0])
                if name != "_short_runtime_slot" and not (
                    name.startswith("versioned_runtime_") and name.removeprefix("versioned_runtime_").isidentifier()
                ):
                    self.fail(node, "native runtime component has an unsupported name")
                self.result.add(RUNTIME + name + ".py")
        if scope is self.actor_supervisor:
            if writes["args"] != 1 or any(
                isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del))
                and _spelling(node).split(".")[0] == "args"
                or isinstance(node, (ast.Global, ast.Nonlocal)) and "args" in node.names
                for node in nodes
            ):
                self.fail(scope, "external runtime resource argument is rebound")
        adapter = (
            self.relative == "tools/promote_release.py" and isinstance(scope, ast.FunctionDef)
            and scope.name == "_load_module" and self.parents.get(scope) is self.tree
        )
        if adapter:
            scope = cast(ast.FunctionDef, scope)
            if (
                ast.dump(ast.Module(body=scope.body, type_ignores=[]))
                != ast.dump(ast.Module(body=_ADAPTER.body, type_ignores=[]))
                or scope.decorator_list or [arg.arg for arg in scope.args.args] != ["path", "name"]
                or scope.args.posonlyargs or scope.args.kwonlyargs or scope.args.defaults
                or scope.args.vararg or scope.args.kwarg
                or aliases.get("importlib") != "importlib"
                or any(
                    isinstance(node, ast.Name) and node.id == "_load_module"
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    or isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                        (item.asname or item.name.split(".")[0]) == "_load_module"
                        for item in node.names
                    )
                    for node in _scope_nodes(self.tree)
                )
            ):
                self.fail(scope, "canonical adapter body or bindings changed")
            self.handled.update(node for node in nodes if isinstance(node, ast.Call))
            return
        tool_root = False
        if (
            self.relative == "tools/promote_release.py" and isinstance(scope, ast.FunctionDef)
            and scope.name == "consume_pending_changes" and self.parents.get(scope) is self.tree
            and writes["tool_root"] == 1
        ):
            tool_root = any(ast.dump(node) == ast.dump(_TOOL_ROOT) for node in nodes)
        calls = [node for node in nodes if isinstance(node, ast.Call) and node not in native]
        specs: dict[str, ast.AST] = {}
        modules: dict[str, tuple[str, ast.AST]] = {}
        for call in calls:
            if call in self.actor_calls:
                self.handled.add(call)
                continue
            operation = self.resolve(call.func, aliases)
            leaf = getattr(call.func, "attr", getattr(call.func, "id", ""))
            if leaf in _UNSUPPORTED or operation.rsplit(".", 1)[-1] in _UNSUPPORTED:
                self.fail(call, "legacy or explicit file loader is not admitted")
            if operation == _SPEC:
                if len(call.args) != 2 or call.keywords:
                    self.fail(call, "spec requires exactly name and file path")
                path = self.path(call.args[1], aliases, tool_root=False)
                self.result.add(relative_file(path.as_posix()))
                name, statement = self.binding(call, writes)
                specs[name] = statement
                self.handled.add(call)
            elif leaf == "_load_module" or operation == "promote_release._load_module":
                local_adapter = (
                    self.relative == "tools/promote_release.py"
                    and isinstance(call.func, ast.Name) and call.func.id == "_load_module"
                    and writes["_load_module"] == 0
                    and sum(
                        isinstance(node, ast.FunctionDef) and node.name == "_load_module"
                        for node in self.tree.body
                    ) == 1
                )
                if not (local_adapter or operation == "promote_release._load_module"):
                    self.fail(call, "unbound canonical adapter")
                if len(call.args) != 2 or call.keywords:
                    self.fail(call, "adapter requires exactly path and name")
                if tool_root:
                    root_binding = next(node for node in nodes if ast.dump(node) == ast.dump(_TOOL_ROOT))
                    allowed_root = self.dominates(root_binding, call)
                else:
                    allowed_root = False
                path = self.path(call.args[0], aliases, allowed_root)
                self.result.add(relative_file(path.as_posix()))
                self.handled.add(call)
        for call in calls:
            if self.resolve(call.func, aliases) != _MODULE:
                continue
            if (
                len(call.args) != 1 or call.keywords or not isinstance(call.args[0], ast.Name)
                or call.args[0].id not in specs
                or not self.dominates(specs[call.args[0].id], call)
            ):
                self.fail(call, "module_from_spec has no preceding supported spec binding")
            name, statement = self.binding(call, writes)
            modules[name] = (call.args[0].id, statement)
            self.handled.add(call)
        for call in calls:
            if not isinstance(call.func, ast.Attribute) or call.func.attr != "exec_module":
                continue
            loader = call.func.value
            if (
                not isinstance(loader, ast.Attribute) or loader.attr != "loader"
                or not isinstance(loader.value, ast.Name) or loader.value.id not in specs
                or len(call.args) != 1 or call.keywords or not isinstance(call.args[0], ast.Name)
                or call.args[0].id not in modules
            ):
                self.fail(call, "exec_module has no supported spec/module provenance")
            spec_name = loader.value.id
            module_spec, statement = modules[call.args[0].id]
            if module_spec != spec_name or not self.dominates(statement, call):
                self.fail(call, "exec_module spec/module bindings differ or do not dominate")
            self.handled.add(call)
        for node in nodes:
            if node in native:
                continue
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                resolved = self.resolve(node, aliases)
                parent = self.parents.get(node)
                if resolved.rsplit(".", 1)[-1] in _SENSITIVE:
                    if not (
                        isinstance(parent, ast.Call) and parent.func is node and parent in self.handled
                    ):
                        self.fail(node, "unsupported loader reference or alias")
                if resolved in ("importlib", "importlib.util", "importlib.machinery", "promote_release"):
                    if not (isinstance(parent, ast.Attribute) and parent.value is node):
                        self.fail(node, "loader namespace alias is not admitted")
            if isinstance(node, ast.Name) and node.id in specs and isinstance(node.ctx, ast.Load):
                parent = self.parents.get(node)
                current = parent
                while current is not None and not isinstance(current, ast.stmt):
                    current = self.parents.get(current)
                if not (
                    isinstance(parent, ast.Attribute) and parent.attr == "loader"
                    or isinstance(parent, ast.Call) and parent in self.handled
                    and self.resolve(parent.func, aliases) == _MODULE
                    or isinstance(current, ast.Assert)
                ):
                    self.fail(node, "spec references or aliases are not admitted")
            if isinstance(node, ast.Attribute) and node.attr == "loader":
                parent = self.parents.get(node)
                if not (
                    isinstance(parent, ast.Attribute) and parent.attr == "exec_module"
                    and isinstance(self.parents.get(parent), ast.Call)
                    and self.parents[parent] in self.handled
                ):
                    current = parent
                    while current is not None and not isinstance(current, ast.stmt):
                        current = self.parents.get(current)
                    if not isinstance(current, ast.Assert):
                        self.fail(node, "loader references or aliases are not admitted")
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                root = _spelling(node).split(".")[0]
                if root in specs | modules or aliases.get(root, "").startswith(
                    ("importlib", "promote_release", "pathlib"),
                ):
                    self.fail(node, "loader namespace or spec/module provenance is mutated")
        for child in nodes:
            if child is not scope and isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
            ):
                self.scope(child, aliases, dynamic_origins)

    def run(self) -> set[str]:
        if self._file_rebound:
            self.fail(self.tree, "self-file identity is rebound")
        self.runtime_boundary()
        self.installed_runtime_boundary()
        self.scope(self.tree, native_initial_bindings(self.relative))
        for node in self._sensitive_loads:
            parent = self.parents.get(node)
            if not isinstance(parent, ast.Call) or parent.func is not node or parent not in self.handled:
                self.fail(node, "unsupported loader reference or alias")
        return self.result


def dynamic_loads(tree: ast.Module, relative: str) -> set[str]:
    """Return bounded file-loader edges without importing or executing source.

    Self-file Path expressions and the exact promotion adapter yield source
    edges. The exact Windows guardian and installed-slot actor seams admit
    external runtime loads, not repository edges. Tools-only dynamic import/executable
    aliases are refused; direct builtin exec remains the parent guard's
    registered build-input boundary. Unsupported provenance raises
    UnitEvidenceError rather than silently omitting an implementation edge.
    """
    return _Discovery(tree, relative).run()
