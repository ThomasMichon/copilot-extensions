"""Structural read origins for native resources used by the release closure."""
from __future__ import annotations

import ast
from collections.abc import Iterable
from textwrap import indent

RUNTIME = "libs/versioned-runtime/"
CONTEXT = "libs/installation-context/"
CONTEXT_BASE = CONTEXT + "_installation_context_base.py"
SLOT_OWNERSHIP = CONTEXT + "_installation_context_runtime_slot_ownership.py"
_SOURCE = RUNTIME + "versioned_runtime_source.py"
_PRIMITIVE = RUNTIME + "versioned_runtime.py"
_CONSTRUCTION = RUNTIME + "versioned_runtime_construction.py"
_PUBLICATION = RUNTIME + "versioned_runtime_publication.py"
_INSTALLATION = CONTEXT + "installation_context.py"
NATIVE_CACHE_INITS = {
    _PRIMITIVE: ("_runtime_components", '_runtime_components = globals().get("_retained_runtime_components", {})'),
    _CONSTRUCTION: ("_cached_identity_component", "_cached_identity_component: ModuleType | None = None"),
    _PUBLICATION: ("_leases", "_leases: Any = None"),
}
COMPLETE_PROVIDERS = {
    "_runtime": "",
    "_runtime_component": "name: str",
    "_identity_component": "runtime: ModuleType | None = None",
    "lease_component": "",
    "_short_slot_reader": "",
}
_NATIVE_CACHE_NAMES = {name for name, _ in NATIVE_CACHE_INITS.values()}
_WINDOWS_PATH = r'''
value = os.path.abspath(PATH)
if not value.startswith("\\\\?\\"):
    value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
'''


def _loader(
    name: str, path: str, module: str, error: str, *,
    read: str | None = None, register: bool = True,
) -> str:
    namespace = f"sys.modules[spec.name] = {module}\n" if register else ""
    run = f"spec.loader.exec_module({module})"
    if read:
        run = f'exec(compile({read}.read_bytes(), str({path}), "exec"), {module}.__dict__)'
    return (
        f"spec = importlib.util.spec_from_file_location({name}, {path})\n"
        f"if spec is None or spec.loader is None:\n    raise {error}\n"
        f"{module} = importlib.util.module_from_spec(spec)\n{namespace}{run}\n"
    )


def match_native_region(parents: Iterable[ast.AST], source: str) -> set[ast.AST] | None:
    """Match one consecutive sequence of origin and execution statements."""
    expected = [ast.dump(node) for node in ast.parse(source).body]
    size = len(expected)
    match = None
    for parent in parents:
        for _, body in ast.iter_fields(parent):
            if not isinstance(body, list) or len(body) < size:
                continue
            for index, node in enumerate(body[:len(body) - size + 1]):
                if not isinstance(node, ast.stmt) or ast.dump(node) != expected[0]:
                    continue
                region = body[index:index + size]
                if [ast.dump(statement) for statement in region] == expected:
                    if match is not None:
                        return None
                    match = {child for statement in region for child in ast.walk(statement)}
    return match


def provider_signature_matches(function: ast.FunctionDef) -> bool:
    declaration = ast.parse(f"def provider({COMPLETE_PROVIDERS[function.name]}): pass").body[0]
    return isinstance(declaration, ast.FunctionDef) and ast.dump(function.args) == ast.dump(declaration.args)


# Only the origin and execution slices are matched. The surrounding functions
# remain governed by the ordinary commit-bound dependency and coverage checks.
REGIONS = {
    (_SOURCE, "_runtime"): ('''
retained = globals().get("_retained_runtime")
if retained is not None:
    return cast(ModuleType, retained)
candidates: list[Path] = []
for name in ("versioned_runtime.py", "_versioned_runtime.py"):
    path = Path(__file__).with_name(name)
    if os.name == "nt":
''' + indent(_WINDOWS_PATH.replace("PATH", "path") + "path = Path(value)\n", "        ") + '''
    try:
        info = path.lstat()
    except FileNotFoundError:
        continue
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    ):
        raise SourceIdentityError("Runtime primitive must be an ordinary co-located file")
    candidates.append(path)
if len(candidates) != 1:
    raise SourceIdentityError("Runtime resources require exactly one named or packaged primitive")
path = candidates[0]
''' + _loader(
        '"source_identity_versioned_runtime"', "path", "module",
        'SourceIdentityError("Co-located runtime primitive is unavailable")',
    ) + "return module\n",),
    (_SOURCE, "fingerprint_source"): ('''
component = _runtime()._runtime_component("versioned_runtime_fingerprint")
return cast(str, component.fingerprint_source(
    paths, _normalize_windows_extended_path=_normalize_windows_extended_path,
    _native_path=_native_path, on_progress=on_progress, file_hashes=file_hashes,
    on_file=on_file, _fingerprint_entries=fingerprint_entries,
    _os_module=os, parallel_reads=parallel_reads,
))
''',),
    (_SOURCE, "fingerprint_entries"): ('''
component = _runtime()._runtime_component("versioned_runtime_fingerprint")
return cast(str, component.fingerprint_entries(
    entries, label=label, root_label=root_label, roots=roots,
    normalize_link=normalize_link, path_type=path_type, file_hashes=file_hashes,
    on_file=on_file, on_progress=on_progress, io_path=io_path, reported_path=reported_path,
    _os_module=os, parallel_reads=parallel_reads,
))
''',),
    (_PRIMITIVE, "_runtime_component"): (
        'if (retained := globals().get("_retained_runtime_component")) is not None:\n'
        '    return retained(name)\n'
        'with _runtime_components_lock:\n'
        '    if name not in _runtime_components:\n'
        + indent(
            'source = Path(__file__).with_name(name + ".py")\n'
            'spec = importlib.util.spec_from_file_location(__name__ + "_" + name, source)\n'
            'if spec is None or spec.loader is None:\n'
            '    raise FileNotFoundError(f"Runtime component is unavailable: {name}")\n'
            'component = importlib.util.module_from_spec(spec)\n'
            'sys.modules[spec.name] = component\n'
            'read_source = source\n'
            'if os.name == "nt":\n'
            + indent(_WINDOWS_PATH.replace("PATH", "source") + "read_source = Path(value)\n", "    ")
            + 'exec(compile(read_source.read_bytes(), str(source), "exec"), component.__dict__)\n'
            '_runtime_components[name] = component\n',
            "        ",
        )
        + '    return _runtime_components[name]\n',
    ),
    (_CONSTRUCTION, "_identity_component"): (
        '''
global _cached_identity_component
loader = getattr(runtime, "_runtime_component", None)
if callable(loader):
    return loader("versioned_runtime_identity")
if _cached_identity_component is None:
''' + indent(
            'source = Path(__file__).with_name("versioned_runtime_identity.py")\n'
            + _loader('__name__ + "_identity"', "source", "module",
                      'FileNotFoundError(f"Runtime identity component is unavailable: {source}")',
                      read="native_path(source)")
            + '_cached_identity_component = module\n',
            "    ",
        ) + 'return _cached_identity_component\n',
    ),
    (_CONSTRUCTION, "native_path"): (r'''
value = os.path.abspath(path)
if os.name == "nt" and not value.startswith("\\\\?\\"):
    value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
return Path(value)
''',),
    (_CONSTRUCTION, "construction_session"): (
        "cell_module = None\n",
        'source = Path(__file__).with_name("installer_engine_footprint.py")\n'
        + _loader('"_construction_footprint"', "source", "provider",
                  'RuntimeError("The canonical footprint provider is unavailable")'),
        '''
source = Path(__file__).resolve().parent / "installation-context" / "installation_context.py"
if not source.is_file():
    source = Path(__file__).resolve().parent.parent / "installation-context" / "installation_context.py"
''' + _loader(
            '"construction_cell_context"', "source", "cell_module",
            'RuntimeError("cell construction requires the canonical receipt validator")',
        ),
    ),
    (_PUBLICATION, "lease_component"): (
        'global _leases\nif _leases is None:\n'
        + indent(_loader(
            '__name__ + "_leases"', 'Path(__file__).with_name("versioned_runtime_leases.py")', "_leases",
            'PublicationProofError("Publication lease component is unavailable")', register=False,
        ), "    ")
        + 'return _leases\n',
    ),
    (_INSTALLATION, "_load_fragments"): ('''
fragment_dir = _fragment_directory(Path(__file__))
for fragment_name in _FRAGMENT_FILES:
    fragment_path = fragment_dir / fragment_name
    exec(compile(_native_fragment(fragment_path).read_text(encoding="utf-8"),
                 str(fragment_path), "exec"), globals())
''',),
    (_INSTALLATION, "_fragment_directory"): (r'''
if script.drive.casefold() == "\\\\?\\globalroot" and script.root == "\\":
    return script.parent
return script.resolve().parent
''',),
    (_INSTALLATION, "_native_fragment"): (r'''
value = str(path)
if os.name != "nt" or value.startswith("\\\\?\\"):
    return path
return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)
''',),
    (SLOT_OWNERSHIP, "_short_slot_reader"): ('''
import runpy
source = _native_fragment(_fragment_directory(Path(__file__)) / "_installation_slot_binding.py")
if _is_link_or_junction(source):
    _fail("Short runtime slot reader must not be a link.")
if not source.is_file():
    return None
return cast(Callable[[Path, str], Path | None], runpy.run_path(str(source))["find_short_runtime_slot"])
''',),
}

ORIGINS = {
    (_SOURCE, "_runtime"): (_PRIMITIVE,),
    (_CONSTRUCTION, "_identity_component"): (RUNTIME + "versioned_runtime_identity.py",),
    (_CONSTRUCTION, "construction_session"): (
        "libs/installer-engine/installer_engine_footprint.py", _INSTALLATION,
    ),
    (_PUBLICATION, "lease_component"): (RUNTIME + "versioned_runtime_leases.py",),
    (SLOT_OWNERSHIP, "_short_slot_reader"): (
        _INSTALLATION, CONTEXT_BASE, CONTEXT + "_installation_slot_binding.py",
    ),
}

READ_GLOBALS = {
    (_CONSTRUCTION, "_identity_component"): ("native_path",),
    (_INSTALLATION, "_load_fragments"): ("_FRAGMENT_FILES", "_fragment_directory", "_native_fragment"),
    (SLOT_OWNERSHIP, "_short_slot_reader"): ("Path", "cast", "_fragment_directory", "_native_fragment"),
}
COMPOSED_IMPORTS = {
    "Path": "pathlib.Path", "cast": "typing.cast", **{name: name for name in ("os", "sys", "stat")},
}

PATH_PARAMETERS = {"_runtime_component": "name", "native_path": "path",
                   "_native_fragment": "path", "_fragment_directory": "script"}
_AMBIENT_READS = {
    _PRIMITIVE: ('"_retained_runtime_component" not in globals()',),
    _INSTALLATION: ('globals()["main"]()',),
    CONTEXT + "_installation_context_mode_cli.py": ("vars(arguments).items()",),
}

AMBIENT_READS = {
    path: {ast.dump(ast.parse(expr, mode="eval").body) for expr in expressions}
    for path, expressions in _AMBIENT_READS.items()
}

RETAINED_PROVIDER_GLOBALS = {"_retained_runtime", "_retained_runtime_component", "_retained_runtime_components"}
PROTECTED_GLOBALS = {
    "__file__", "Path", "cast", "_FRAGMENT_FILES", "_fragment_directory", "_native_fragment",
    "native_path", "_runtime", "_runtime_component", "_runtime_components", "_short_slot_reader",
    "os", "sys", "stat", "pathlib", "getattr", "hasattr", "compile", "exec", "importlib", "runpy", "type",
    "isinstance", "issubclass", *RETAINED_PROVIDER_GLOBALS, *_NATIVE_CACHE_NAMES,
    "functools", "lru_cache",
}
_READ_HELPERS = {name for _, name in REGIONS} | {"lru_cache"}
_REFLECTIVE_CALLS = {"getattr", "hasattr", "setattr", "delattr"}
_REFLECTIVE_MEMBERS = {
    "__bases__", "__class__", "__closure__", "__code__", "__delattr__", "__dict__",
    "__func__", "__getattribute__", "__globals__", "__mro__", "__self__", "__setattr__",
    "__args__", "__origin__", "__parameters__", "__type_params__", "get_args", "get_origin", "get_type_hints",
    "_current_frames", "_getframe", "currentframe", "getouterframes", "getinnerframes",
    "f_back", "f_builtins", "f_globals", "f_locals", "gi_frame", "cr_frame", "ag_frame", "tb_frame",
}
_SHARED_NAMESPACE_MEMBERS = {
    "argparse", "builtins", "functools", "importlib", "io", "_io", "os", "pathlib", "runpy", "stat", "sys",
}
_PATH_CLASS_NAMES = {
    f"{prefix}{suffix}"
    for prefix in ("", "Pure")
    for suffix in ("Path", "PosixPath", "WindowsPath")
}
_PROTECTED_ATTR_READS = _REFLECTIVE_MEMBERS | _NATIVE_CACHE_NAMES
_PROTECTED_REFLECTIVE_NAMES = _SHARED_NAMESPACE_MEMBERS | _PATH_CLASS_NAMES | _NATIVE_CACHE_NAMES
_TYPE_CHECKS = {"isinstance": "builtins.isinstance", "issubclass": "builtins.issubclass"}
_EAGER_BUILTIN_TYPES = {name: f"builtins.{name}" for name in ("dict", "list", "tuple")}
_EAGER_GENERIC_ORIGINS = {*_EAGER_BUILTIN_TYPES.values(),
    "collections.abc.Callable", "contextlib.AbstractContextManager", "typing.Callable", "typing.ContextManager",
}


def is_native_fragment(path: str) -> bool:
    name = path.removeprefix(CONTEXT)
    return (
        path.startswith(CONTEXT) and "/" not in name and name.startswith("_installation_context_")
        and name.endswith(".py") and not name.endswith("_worker.py")
    )


def native_initial_bindings(path: str) -> dict[str, str]:
    safe_types = {**_TYPE_CHECKS, **_EAGER_BUILTIN_TYPES}
    if path != CONTEXT_BASE and is_native_fragment(path):
        safe_types.update(COMPOSED_IMPORTS)
    return safe_types


def native_binding_allowed(
    node: ast.AST, region: set[ast.AST], parents: dict[ast.AST, ast.AST], path: str,
) -> bool:
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return node in region or PROTECTED_GLOBALS.isdisjoint(node.names)
    if isinstance(node, ast.Name) and (cache := NATIVE_CACHE_INITS.get(path)) and node.id == cache[0]:
        return node in region
    if node not in region and not _read_helper_access_allowed(node, parents, path):
        return False
    if not isinstance(node, ast.Name) or node.id not in {"globals", "locals", "vars", "__builtins__"}:
        return True
    if node in region:
        return True
    expression = parents.get(node)
    allowed = AMBIENT_READS.get(path, set())
    while isinstance(expression, ast.expr):
        if ast.dump(expression) in allowed:
            return True
        expression = parents.get(expression)
    return False


def _read_helper(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Name) and node.id in _READ_HELPERS
        or isinstance(node, ast.Attribute) and node.attr in _READ_HELPERS
    )


def _read_helper_access_allowed(node: ast.AST, parents: dict[ast.AST, ast.AST], path: str) -> bool:
    if isinstance(node, ast.Attribute):
        if node.attr in _PROTECTED_ATTR_READS:
            return False
        if node.attr in PROTECTED_GLOBALS and not isinstance(node.ctx, ast.Load):
            return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _REFLECTIVE_MEMBERS:
        return False
    if isinstance(node, ast.alias) and node.name.rsplit(".", 1)[-1] in _REFLECTIVE_MEMBERS:
        return False
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and _read_helper(node):
        parent = parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            return True
        if path == _PRIMITIVE and node.id == "_runtime_component" and isinstance(parent, ast.keyword):
            # The component callback has its own receiver and call-site check.
            return parent.arg == "component"
        return (
            path == RUNTIME + "versioned_runtime_fingerprint.py"
            and node.id in {"native_path", "fingerprint_entries"} and isinstance(parent, ast.arguments)
            and isinstance(function := parents.get(parent), ast.FunctionDef) and function.name == "fingerprint_source"
            and any(arg.arg == "_" + node.id and value is node for arg, value in zip(parent.kwonlyargs, parent.kw_defaults))
        )
    if isinstance(node, ast.Attribute) and _read_helper(node.value):
        return isinstance(node.ctx, ast.Load) and not node.attr.startswith("__")
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in _REFLECTIVE_CALLS and len(node.args) >= 2
    ):
        receiver, member = node.args[:2]
        if _read_helper(receiver):
            return False
        if (
            node.func.id in {"setattr", "delattr"} and isinstance(member, ast.Constant)
            and isinstance(member.value, str) and member.value in PROTECTED_GLOBALS
        ):
            return False
        if (
            isinstance(member, ast.Constant) and isinstance(member.value, str)
            and member.value in _PROTECTED_REFLECTIVE_NAMES
        ):
            return False
        return (
            isinstance(member, ast.Constant) and isinstance(member.value, str)
            or node.func.id == "getattr" and _bounded_probe_member(node, member, parents, path)
        )
    return True


_STAT_PROBE_FIELDS = frozenset({"st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_nlink"})
_WINDOWS_PROBE_FIELDS = frozenset({
    "GetCurrentProcess", "CloseHandle", "LocalFree", "CreateDirectoryW", "CreateFileW",
    "OpenProcessToken", "GetTokenInformation", "ConvertSidToStringSidW", "GetNamedSecurityInfoW",
    "ConvertSecurityDescriptorToStringSecurityDescriptorW",
    "ConvertStringSecurityDescriptorToSecurityDescriptorW", "SetFileSecurityW",
})
_BOUNDED_PROBES: dict[tuple[str, str], tuple[int | None, frozenset[str]]] = {
    (_PUBLICATION, "state_fd"): (None, _STAT_PROBE_FIELDS),
    (RUNTIME + "versioned_runtime_leases.py", "_read_runtime_reference_state"): (None, _STAT_PROBE_FIELDS),
    (RUNTIME + "versioned_runtime_leases.py", "_windows_private_lease_file"): (1, _WINDOWS_PROBE_FIELDS),
    (RUNTIME + "versioned_runtime_cache.py", "maintain"): (1, frozenset({"collect", "collect_legacy"})),
}


def _probe_binding_matches(node: ast.For | ast.comprehension, name: str, column: int | None) -> bool:
    target = node.target
    if column is not None:
        if not isinstance(target, ast.Tuple) or len(target.elts) <= column:
            return False
        target = target.elts[column]
    return isinstance(target, ast.Name) and target.id == name


def _bounded_probe_member(
    call: ast.Call, member: ast.AST, parents: dict[ast.AST, ast.AST], path: str,
) -> bool:
    if not isinstance(member, ast.Name) or len(call.args) != 2 or call.keywords:
        return False
    owner = parents.get(call)
    loops: list[ast.For | ast.comprehension] = []
    while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        if isinstance(owner, ast.For):
            loops.append(owner)
        elif isinstance(owner, ast.GeneratorExp):
            loops.extend(owner.generators)
        owner = parents.get(owner)
    if not isinstance(owner, ast.FunctionDef) or not isinstance(parents.get(owner), ast.Module):
        return False
    policy = _BOUNDED_PROBES.get((path, owner.name))
    if policy is None:
        return False
    column, allowed = policy
    loops = [loop for loop in loops if _probe_binding_matches(loop, member.id, column)]
    if len(loops) != 1 or _binding_count(owner, member.id) != 1:
        return False
    values = loops[0].iter
    if isinstance(values, ast.Name):
        if _binding_count(owner, values.id) != 1:
            return False
        value = next((
            statement.value for statement in owner.body
            if isinstance(statement, (ast.Assign, ast.AnnAssign))
            and (targets := statement.targets if isinstance(statement, ast.Assign) else [statement.target])
            and len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == values.id
        ), None)
        if not isinstance(value, ast.Tuple):
            return False
        values = value
    if not isinstance(values, ast.Tuple) or not values.elts:
        return False
    for value in values.elts:
        if column is not None:
            if not isinstance(value, ast.Tuple) or len(value.elts) <= column:
                return False
            value = value.elts[column]
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str) or value.value not in allowed:
            return False
    return True


def _binding_count(scope: ast.FunctionDef, name: str) -> int:
    return sum(
        isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load)
        or _implicit_binding(node, None) == name
        for node in ast.walk(scope)
    )


def indirect_component_reference(node: ast.AST, region: set[ast.AST]) -> bool:
    # The matched construction adapter is the only owner of the string-based lookup.
    return isinstance(node, ast.Constant) and node.value == "_runtime_component" and node not in region


_PATH_NAMESPACES = {"os", "os.path", "sys", "stat", "pathlib", "argparse", "functools", "io", "_io"}
_PATH_NAMESPACE_ALIASES = {"pathlib.os": "os", "pathlib.io": "io"}
_DIRECT_NATIVE_MEMBERS = {"functools.lru_cache", "io.open", "_io.open"}
_PLATFORM_PATHS = {"posixpath", "ntpath"}
_PATH_CLASSES = {f"pathlib.{name}" for name in _PATH_CLASS_NAMES}
_CLI_PATH_ARGUMENTS = {
    (_PRIMITIVE, "main"): {"p": {"--root"}, "session_parser": {"--footprint"}},
    (RUNTIME + "versioned_runtime_readiness.py", "main"): {
        "parser": {"--payload", "--deployment-manifest"},
    },
    (_SOURCE, "main"): {"parser": {"--payload", "--snapshot-root"}},
    (_SOURCE, "add_runtime_cli_commands"): {
        "redirects": {"--payload-dir", "--ownership-receipt"},
        "subparsers.choices['activate']": {"--ownership-receipt"},
        "context": {"--output"},
        "parser": {"--context", "--receipt", "--path", "--output-receipt"},
    },
}
_PARSER_CONSTRUCTORS = {
    (_PRIMITIVE, "main"): {
        "p": "argparse.ArgumentParser", "sub": "p.add_subparsers",
        "session_parser": "sub.add_parser", "ap": "sub.add_parser",
    },
    (RUNTIME + "versioned_runtime_readiness.py", "main"): {"parser": "argparse.ArgumentParser"},
    (_SOURCE, "main"): {"parser": "argparse.ArgumentParser"},
    (_SOURCE, "add_runtime_cli_commands"): {
        "redirects": "subparsers.add_parser", "context": "subparsers.add_parser",
        "parser": "subparsers.add_parser",
    },
}


def _parser_reference(node: ast.Name, parents: dict[ast.AST, ast.AST], key: tuple[str, str]) -> bool:
    member = parents.get(node)
    if isinstance(member, ast.Attribute) and member.value is node:
        if not isinstance(member.ctx, ast.Load):
            return False
        use = parents.get(member)
        if member.attr in {"add_argument", "add_parser", "add_subparsers", "error", "parse_args"}:
            return isinstance(use, ast.Call) and use.func is member
        if node.id == "subparsers" and member.attr == "choices" and isinstance(use, ast.Subscript):
            method = parents.get(use)
            call = parents.get(method) if isinstance(method, ast.Attribute) else None
            return (
                isinstance(use.ctx, ast.Load) and isinstance(use.slice, ast.Constant) and use.slice.value == "activate"
                and isinstance(method, ast.Attribute) and method.value is use and method.attr == "add_argument"
                and isinstance(call, ast.Call) and call.func is method
            )
        return False
    return (
        key == (_PRIMITIVE, "main") and node.id == "sub" and isinstance(member, ast.Call)
        and bool(member.args) and member.args[0] is node
        and ast.unparse(member.func) in {
            "_runtime_component('versioned_runtime_source').add_runtime_cli_commands",
            "_runtime_component('versioned_runtime_cache').add_cli",
        }
    )


def _parser_bindings(
    scope: ast.FunctionDef, parents: dict[ast.AST, ast.AST], key: tuple[str, str],
) -> bool:
    nodes = list(ast.walk(scope))
    expected = _PARSER_CONSTRUCTORS[key]
    parser_nodes = {*expected, "subparsers"}
    allowed_parameter = (
        scope.args.args[0] if key == (_SOURCE, "add_runtime_cli_commands")
        and len(scope.args.args) == 1 and not scope.args.defaults and scope.args.args[0].arg == "subparsers"
        else None
    )
    if key == (_SOURCE, "add_runtime_cli_commands") and allowed_parameter is None:
        return False
    for node in nodes:
        if isinstance(node, ast.Name) and node.id in parser_nodes:
            if isinstance(node.ctx, ast.Load):
                if not _parser_reference(node, parents, key):
                    return False
            elif node.id == "subparsers":
                return False
        if _implicit_binding(node, allowed_parameter) in parser_nodes:
            return False
    for name, constructor in expected.items():
        writes = [
            node for node in nodes if isinstance(node, ast.Name) and node.id == name
            and not isinstance(node.ctx, ast.Load)
        ]
        if len(writes) != 1 or not any(
            isinstance(node, ast.Assign) and node.targets == writes
            and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == constructor
            and _parser_constructor_options(node.value, key, name)
            for node in nodes
        ):
            return False
    return True


def _implicit_binding(node: ast.AST, allowed_parameter: ast.arg | None) -> str | None:
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    if isinstance(node, ast.arg) and node is not allowed_parameter:
        return node.arg
    return None


def _parser_constructor_options(call: ast.Call, key: tuple[str, str], binding: str) -> bool:
    if isinstance(call.func, ast.Attribute) and call.func.attr == "add_parser":
        if len(call.args) != 1 or not (
            isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
            or key == (_SOURCE, "add_runtime_cli_commands") and binding == "parser"
            and isinstance(call.args[0], ast.Name) and call.args[0].id == "command"
        ):
            return False
    elif call.args:
        return False
    for keyword in call.keywords:
        value = keyword.value
        if keyword.arg == "description" and isinstance(value, ast.Name) and value.id == "__doc__":
            continue
        if keyword.arg in {"prog", "dest", "help"} and isinstance(value, ast.Constant) and isinstance(value.value, str):
            continue
        if keyword.arg == "required" and isinstance(value, ast.Constant) and isinstance(value.value, bool):
            continue
        return False
    return True


def _cli_path_options(call: ast.Call) -> bool:
    if any(not isinstance(arg, ast.Constant) or not isinstance(arg.value, str) for arg in call.args):
        return False
    for keyword in call.keywords:
        value = keyword.value
        if keyword.arg == "type":
            continue
        if keyword.arg == "action" and isinstance(value, ast.Constant) and value.value == "append":
            continue
        if keyword.arg == "required" and isinstance(value, ast.Constant) and isinstance(value.value, bool):
            continue
        if keyword.arg == "help" and isinstance(value, ast.Constant) and isinstance(value.value, str):
            continue
        if keyword.arg == "default" and isinstance(value, ast.List) and not value.elts:
            continue
        return False
    return True


def _cli_path_argument(call: ast.Call, parents: dict[ast.AST, ast.AST], path: str) -> bool:
    if (
        not isinstance(parents.get(call), ast.Expr) or not isinstance(call.func, ast.Attribute)
        or call.func.attr != "add_argument" or not call.args or not isinstance(call.args[0], ast.Constant)
    ):
        return False
    scope = parents.get(call)
    while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        scope = parents.get(scope)
    if not isinstance(scope, ast.FunctionDef) or not isinstance(parents.get(scope), ast.Module):
        return False
    key = (path, scope.name)
    receivers = _CLI_PATH_ARGUMENTS.get(key, {})
    return (
        call.args[0].value in receivers.get(ast.unparse(call.func.value), set())
        and _cli_path_options(call)
        and _parser_bindings(scope, parents, key)
    )


def _identity_comparison(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Compare) and all(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops)


def plain_type_reference(node: ast.Name | ast.Attribute, parents: dict[ast.AST, ast.AST]) -> bool:
    if not isinstance(node, ast.Name) or node.id != "type":
        return False
    parent = parents.get(node)
    if _identity_comparison(parent):
        return True
    if not isinstance(parent, ast.Subscript) or parent.value is not node:
        return False
    child: ast.AST = node
    while isinstance(parent, (ast.Tuple, ast.List, ast.Subscript, ast.BinOp)):
        child, parent = parent, parents.get(parent)
    if isinstance(parent, (ast.arg, ast.AnnAssign)):
        return parent.annotation is child
    return isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is child


def ordinary_type_query(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    parent = parents.get(call)
    return _identity_comparison(parent) or (
        isinstance(parent, ast.Attribute) and parent.attr == "__name__" and isinstance(parent.ctx, ast.Load)
    )


def _ordinary_path_result(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    child: ast.AST = call
    parent = parents.get(child)
    while (
        isinstance(parent, (ast.Attribute, ast.Subscript)) and parent.value is child
        or isinstance(parent, ast.Call) and parent.func is child
    ):
        if isinstance(parent, (ast.Attribute, ast.Subscript)):
            if not isinstance(parent.ctx, ast.Load):
                return False
            if isinstance(parent, ast.Attribute) and parent.attr.startswith("__"):
                return False
        child, parent = parent, parents.get(parent)
    return not (
        isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
        and parent.func.id in {"type", "vars", "getattr", "setattr", "delattr"}
    )


def _argparse_member_use(node: ast.Name | ast.Attribute, parents: dict[ast.AST, ast.AST]) -> bool:
    child: ast.AST = node
    parent = parents.get(child)
    if isinstance(parent, ast.Call) and parent.func is child:
        return _ordinary_path_result(parent, parents)
    while isinstance(parent, (ast.Tuple, ast.List, ast.Subscript, ast.BinOp)):
        child, parent = parent, parents.get(parent)
    if isinstance(parent, (ast.arg, ast.AnnAssign)):
        return parent.annotation is child
    return isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is child


def _type_origin(node: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, "")
    if isinstance(node, ast.Attribute):
        return f"{_type_origin(node.value, aliases)}.{node.attr}"
    return ""


def _bounded_eager_type(
    path_class: ast.expr, expression: ast.AST, parents: dict[ast.AST, ast.AST], aliases: dict[str, str],
) -> bool:
    child: ast.AST = path_class
    while child is not expression:
        parent = parents.get(child)
        if isinstance(parent, ast.Subscript):
            if parent.slice is not child or _type_origin(parent.value, aliases) not in _EAGER_GENERIC_ORIGINS:
                return False
        elif isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitOr):
            other = parent.right if parent.left is child else parent.left
            if not isinstance(other, ast.Constant) or other.value is not None:
                return False
        elif not isinstance(parent, (ast.Tuple, ast.List)) or child not in parent.elts:
            return False
        child = parent
    return True


def _path_type_use(
    node: ast.Name | ast.Attribute, parents: dict[ast.AST, ast.AST], path: str, aliases: dict[str, str],
) -> bool:
    parent = parents.get(node)
    if isinstance(parent, ast.Call) and parent.func is node:
        return _ordinary_path_result(parent, parents)
    if isinstance(parent, ast.Attribute) and parent.attr in {"cwd", "home"}:
        call = parents.get(parent)
        return isinstance(call, ast.Call) and call.func is parent and _ordinary_path_result(call, parents)
    if isinstance(parent, ast.keyword):
        call = parents.get(parent)
        if not isinstance(call, ast.Call):
            return False
        if parent.arg == "type":
            return aliases.get("argparse") == "argparse" and _cli_path_argument(call, parents, path)
        return (
            path == RUNTIME + "versioned_runtime_fingerprint.py" and parent.arg == "path_type"
            and isinstance(call.func, ast.Name) and call.func.id == "_fingerprint_entries"
        )
    child: ast.AST = node
    while isinstance(parent, (ast.Tuple, ast.List, ast.Subscript, ast.BinOp)):
        child, parent = parent, parents.get(parent)
    if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name):
        binding = aliases.get(parent.func.id, "")
        index = {"typing.cast": 0, "builtins.isinstance": 1, "builtins.issubclass": 1}.get(binding)
        return (
            index is not None and len(parent.args) > index and parent.args[index] is child
            and _bounded_eager_type(node, child, parents, aliases)
        )
    if isinstance(parent, (ast.arg, ast.AnnAssign)):
        return parent.annotation is child
    if (
        isinstance(parent, ast.Assign)
        and parent.value is child and isinstance(child, ast.Subscript)
        and isinstance(child.value, ast.Name) and child.value.id == "dict" and len(parent.targets) == 1
        and isinstance(target := parent.targets[0], ast.Name)
    ):
        return _bounded_eager_type(node, child, parents, aliases) and (path, target.id) in {
            (RUNTIME + "versioned_runtime_publication.py", "_RecoveryEntries"),
            (RUNTIME + "versioned_runtime_publication.py", "_PublicationProofs"),
            (RUNTIME + "standalone_build.py", "DirectoryIdentities"),
        }
    return isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is child


def native_namespace_allowed(
    node: ast.Name | ast.Attribute, parents: dict[ast.AST, ast.AST],
    origins: dict[str, str], imports: dict[str, set[str]], path: str, aliases: dict[str, str],
) -> bool:
    root: ast.AST = node
    members = []
    while isinstance(root, ast.Attribute):
        members.append(root.attr)
        root = root.value
    bases: set[str] = set()
    if isinstance(root, ast.Name):
        bases.update({origins.get(root.id, ""), *imports.get(root.id, ())})
        if root.id in COMPOSED_IMPORTS and is_native_fragment(path):
            bases.add(COMPOSED_IMPORTS[root.id])
    targets = set()
    for base in bases:
        module, separator, tail = base.partition(".")
        if module in _PLATFORM_PATHS:
            base = "os.path" + separator + tail
        target = ".".join((base, *reversed(members)))
        targets.add(target)
        for alias, origin in _PATH_NAMESPACE_ALIASES.items():
            if target == alias or target.startswith(alias + "."):
                targets.add(origin + target[len(alias):])
    if isinstance(node, ast.Attribute) and node.attr in _SHARED_NAMESPACE_MEMBERS and not (
        targets & _PATH_NAMESPACE_ALIASES.keys()
    ):
        parent = parents.get(node)
        return node.attr == "stat" and isinstance(parent, ast.Call) and parent.func is node
    if isinstance(node, ast.Attribute) and node.attr in _PATH_CLASS_NAMES and not targets & _PATH_CLASSES:
        return False
    owned = {target for target in targets if target.partition(".")[0] in _PATH_NAMESPACES}
    if any(member.startswith("__") for target in owned for member in target.split(".")[1:]):
        return False
    if not isinstance(node.ctx, ast.Load):
        return isinstance(node, ast.Name) or not owned
    if targets & _PATH_CLASSES:
        return _path_type_use(node, parents, path, aliases)
    if any(target.startswith("argparse.") and target != "argparse.SUPPRESS" for target in owned):
        return _argparse_member_use(node, parents)
    parent = parents.get(node)
    if targets & _DIRECT_NATIVE_MEMBERS:
        return isinstance(parent, ast.Call) and parent.func is node
    if "sys.modules" in targets:
        return (
            path == _PRIMITIVE and isinstance(parent, ast.Subscript)
            and parent.value is node and isinstance(parent.ctx, ast.Load)
            and isinstance(parent.slice, ast.Name) and parent.slice.id == "__name__"
            and isinstance(use := parents.get(parent), ast.Call) and parent in use.args
            and isinstance(use.func, ast.Attribute) and use.func.attr in {"schedule", "run_cli"}
            and isinstance(use.func.value, ast.Call)
            and ast.unparse(use.func.value) == "_runtime_component('versioned_runtime_cache')"
        )
    if any(target.startswith("os.path.") for target in owned):
        return (
            isinstance(parent, ast.Call) and parent.func is node
            or isinstance(parent, ast.Attribute) and parent.value is node
        )
    if not targets & _PATH_NAMESPACES:
        return True
    if isinstance(parent, ast.Attribute) and parent.value is node:
        return True
    if (
        path == RUNTIME + "versioned_runtime_fingerprint.py" and isinstance(parent, ast.arguments)
        and isinstance(function := parents.get(parent), ast.FunctionDef)
        and function.name in {"fingerprint_entries", "fingerprint_source"}
        and any(arg.arg == "_os_module" and value is node for arg, value in zip(parent.kwonlyargs, parent.kw_defaults))
    ):
        return True
    # Existing platform probes read one named member without exporting a namespace.
    return (
        isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
        and parent.func.id in {"getattr", "hasattr"} and len(parent.args) >= 2
        and parent.args[0] is node and isinstance(parent.args[1], ast.Constant)
        and isinstance(parent.args[1].value, str) and not parent.args[1].value.startswith("__")
        and all(
            f"{target}.{parent.args[1].value}" not in (
                _PATH_NAMESPACES | _PATH_CLASSES | _PATH_NAMESPACE_ALIASES.keys() | {"sys.modules"}
            )
            and target not in {"argparse", "functools", "os.path", "io", "_io"}
            for target in targets & _PATH_NAMESPACES
        )
    )
