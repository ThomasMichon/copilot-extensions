"""Structural read origins for native resources used by the release closure."""
from __future__ import annotations

import ast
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


# Only the origin and execution slices are matched. The surrounding functions
# remain governed by the ordinary commit-bound dependency and coverage checks.
REGIONS = {
    (_SOURCE, "_runtime"): ('''
retained = globals().get("_retained_runtime")
if retained is not None:
    return cast(ModuleType, retained)
''', '''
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
    ) + "return module\n"),
    (_PRIMITIVE, "_runtime_component"): (
        'source = Path(__file__).with_name(name + ".py")\n'
        'spec = importlib.util.spec_from_file_location(__name__ + "_" + name, source)\n'
        'if spec is None or spec.loader is None:\n'
        '    raise FileNotFoundError(f"Runtime component is unavailable: {name}")\n'
        'component = importlib.util.module_from_spec(spec)\n'
        'sys.modules[spec.name] = component\n'
        'read_source = source\n'
        'if os.name == "nt":\n'
        + indent(_WINDOWS_PATH.replace("PATH", "source") + "read_source = Path(value)\n", "    ")
        + 'exec(compile(read_source.read_bytes(), str(source), "exec"), component.__dict__)\n',
    ),
    (_CONSTRUCTION, "_identity_component"): (
        'source = Path(__file__).with_name("versioned_runtime_identity.py")\n'
        + _loader('__name__ + "_identity"', "source", "module",
                  'FileNotFoundError(f"Runtime identity component is unavailable: {source}")',
                  read="native_path(source)"),
        '''
loader = getattr(runtime, "_runtime_component", None)
if callable(loader):
    return loader("versioned_runtime_identity")
''',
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
    (_PUBLICATION, "lease_component"): (_loader(
        '__name__ + "_leases"', 'Path(__file__).with_name("versioned_runtime_leases.py")', "_leases",
        'PublicationProofError("Publication lease component is unavailable")', register=False,
    ),),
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

PATH_PARAMETERS = {"_runtime_component": "name", "native_path": "path",
                   "_native_fragment": "path", "_fragment_directory": "script"}
_AMBIENT_READS = {
    _PRIMITIVE: (
        'globals().get("_retained_runtime_components", {})',
        '"_retained_runtime_component" not in globals()',
        'globals().get("_retained_runtime_component")',
    ),
    _INSTALLATION: ('globals()["main"]()',),
    CONTEXT + "_installation_context_mode_cli.py": ("vars(arguments).items()",),
}

AMBIENT_READS = {
    path: {ast.dump(ast.parse(expr, mode="eval").body) for expr in expressions}
    for path, expressions in _AMBIENT_READS.items()
}

PROTECTED_GLOBALS = {
    "__file__", "Path", "cast", "_FRAGMENT_FILES", "_fragment_directory", "_native_fragment",
    "native_path", "_runtime", "_runtime_component", "_short_slot_reader",
}


def native_binding_allowed(
    node: ast.AST, region: set[ast.AST], parents: dict[ast.AST, ast.AST], path: str,
) -> bool:
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return PROTECTED_GLOBALS.isdisjoint(node.names)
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


def indirect_component_reference(node: ast.AST, region: set[ast.AST]) -> bool:
    # The matched construction adapter is the only owner of the string-based lookup.
    return isinstance(node, ast.Constant) and node.value == "_runtime_component" and node not in region
