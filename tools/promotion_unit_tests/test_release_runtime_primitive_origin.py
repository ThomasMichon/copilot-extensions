"""Bind the existing co-located runtime loader to its canonical source."""

import ast
import runpy
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from promotion_release_helpers import helper_closure
from promotion_unit_contract import UnitEvidenceError
from release_helper_loaders import dynamic_loads
from release_native_paths import CONTEXT, SLOT_OWNERSHIP, _loader


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = "libs/versioned-runtime/"


def test_runtime_source_closure_includes_native_components() -> None:
    sources, decisions = helper_closure(ROOT, entrypoints=("versioned_runtime_source",))
    slot_binding = CONTEXT + "_installation_slot_binding.py"
    assert {
        RUNTIME + "versioned_runtime.py",
        RUNTIME + "versioned_runtime_construction.py",
        RUNTIME + "versioned_runtime_leases.py",
        RUNTIME + "versioned_runtime_publication.py",
        CONTEXT + "installation_context.py",
        SLOT_OWNERSHIP,
        slot_binding,
        "libs/installer-engine/installer_engine_footprint.py",
    } <= sources
    assert {RUNTIME + "versioned_runtime_leases.py", slot_binding} <= decisions


@pytest.mark.parametrize(("entrypoint", "alternate"), [
    ("versioned_runtime_source", "_versioned_runtime.py"),
    ("versioned_runtime_construction", "installation-context/installation_context.py"),
    ("versioned_runtime_construction", "installer_engine_footprint.py"),
])
def test_release_closure_rejects_packaged_only_origins_in_source(
    tmp_path: Path, entrypoint: str, alternate: str,
) -> None:
    source = RUNTIME + entrypoint + ".py"
    shadow = tmp_path / RUNTIME / alternate
    shadow.parent.mkdir(parents=True)
    (tmp_path / source).write_bytes((ROOT / source).read_bytes())
    shadow.write_text("# packaged layout fixture\n", encoding="utf-8")
    with pytest.raises(UnitEvidenceError, match="packaged-only release implementation shadows qualified source") as exc:
        helper_closure(tmp_path, entrypoints=(entrypoint,))
    assert str(exc.value).endswith(RUNTIME + alternate)


def test_native_loader_keeps_execution_on_the_qualified_read_path() -> None:
    source = _loader('"component"', "source", "module", "ImportError()", read="native_path(source)")
    namespace, execution = ast.parse(source).body[-2:]
    assert ast.unparse(namespace) == "sys.modules[spec.name] = module"
    assert ast.unparse(execution) == "exec(compile(native_path(source).read_bytes(), str(source), 'exec'), module.__dict__)"


def test_composed_slot_reader_executes_the_qualified_binding(tmp_path: Path) -> None:
    context = runpy.run_path(str(ROOT / (CONTEXT + "installation_context.py")))
    select_reader = cast(Callable[[], Callable[[Path, str], Path | None] | None], context["_short_slot_reader"])
    reader = select_reader()
    assert reader is not None
    binding = ROOT / (CONTEXT + "_installation_slot_binding.py")
    assert Path(reader.__code__.co_filename).samefile(binding)
    assert reader(tmp_path, "3.4.5") is None


def test_runtime_source_loader_docstring_does_not_pin_origin() -> None:
    relative = RUNTIME + "versioned_runtime_source.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    changed = source.replace("Load the single explicit primitive", "Load the canonical primitive")
    assert changed != source
    assert RUNTIME + "versioned_runtime.py" in dynamic_loads(ast.parse(changed), relative)


@pytest.mark.parametrize(("relative", "before", "after"), [
    (RUNTIME + "versioned_runtime_source.py", '"_versioned_runtime.py"', '"../foreign.py"'),
    (RUNTIME + "versioned_runtime_source.py", "from pathlib import Path", "from pathlib import PurePath as Path"),
    (RUNTIME + "versioned_runtime_source.py", "from functools import lru_cache",
     "import functools\nfunctools.lru_cache = fixture_cache\nfrom functools import lru_cache"),
    (RUNTIME + "versioned_runtime_source.py", "\n    return module\n", "\n    return unrelated\n"),
    (RUNTIME + "versioned_runtime.py", 'name + ".py"', '"/tmp/foreign.py"'),
    (RUNTIME + "versioned_runtime.py", "read_source.read_bytes()", "unqualified.read_bytes()"),
    (RUNTIME + "versioned_runtime.py", "def _runtime_component", "compile = None\n\n\ndef _runtime_component"),
    (RUNTIME + "versioned_runtime.py", 'p = argparse.ArgumentParser(prog="versioned_runtime", description=__doc__)',
     "p = FixtureParser()"),
    (RUNTIME + "versioned_runtime.py", '    p.add_argument("--root"', '    p.add_argument = replacement\n'
     '    p.add_argument("--root"'),
    (RUNTIME + "versioned_runtime.py", '    p.add_argument("--root"', '    setattr(p, "add_argument", replacement)\n'
     '    p.add_argument("--root"'),
    (RUNTIME + "versioned_runtime.py", '    p.add_argument("--root"', '    parser_reference = p\n'
     '    p.add_argument("--root"'),
    (RUNTIME + "versioned_runtime.py", 'p.add_argument("--root", required=True, type=Path,',
     'p.add_argument("--root", required=True, type=Path, action=fixture_action,'),
    (RUNTIME + "versioned_runtime.py", 'p.add_argument("--root", required=True, type=Path,',
     'p.add_argument("--root", required=True, type=Path, **fixture_options,'),
    (RUNTIME + "versioned_runtime.py", 'argparse.ArgumentParser(prog="versioned_runtime", description=__doc__)',
     'argparse.ArgumentParser(prog="versioned_runtime", description=__doc__, formatter_class=fixture_formatter)'),
    (RUNTIME + "versioned_runtime_source.py", '    subparsers.choices["activate"].add_argument(',
     '    parser_reference = subparsers.choices["activate"]\n'
     '    subparsers.choices["activate"].add_argument('),
    (RUNTIME + "versioned_runtime_source.py", '    redirects = subparsers.add_parser(',
     '    subparsers = fixture_parser\n    redirects = subparsers.add_parser('),
    (RUNTIME + "versioned_runtime_source.py", '    redirects = subparsers.add_parser(',
     '    from fixtures import parser as subparsers\n    redirects = subparsers.add_parser('),
    (RUNTIME + "versioned_runtime.py", '\n_leases = _runtime_component("versioned_runtime_leases")',
     '\nsetattr(sys.modules[__name__], "os", replacement)\n_leases = _runtime_component("versioned_runtime_leases")'),
    (RUNTIME + "versioned_runtime_construction.py", "source = Path(__file__).resolve().parent.parent /",
     'source = Path("/tmp") /'),
    (RUNTIME + "versioned_runtime_construction.py", "runtime: ModuleType | None = None) -> Any:",
     "runtime: ModuleType | None = None, native_path=None) -> Any:"),
    (RUNTIME + "versioned_runtime_construction.py", "def _identity_component(runtime: ModuleType | None = None)",
     "def _identity_component(runtime: ModuleType | None = fixture_provider)"),
    (RUNTIME + "versioned_runtime_construction.py", "def native_path(path: Path)",
     "path = Path('external')\n\n\ndef native_path()"),
    (RUNTIME + "versioned_runtime_publication.py", 'Path(__file__).with_name("versioned_runtime_leases.py")',
     'Path("/tmp/foreign.py")'),
    (CONTEXT + "installation_context.py", '"_installation_context_runtime_slot_ownership.py"',
     '"../unqualified.py"'),
    (CONTEXT + "installation_context.py", '"_installation_context_runtime_slot_ownership.py"',
     '"_installation_context_worker.py"'),
    (CONTEXT + "installation_context.py", '"_installation_context_runtime_slot_ownership.py"',
     '"_installation_context_fixture_worker.py"'),
    (CONTEXT + "installation_context.py", "\n_load_fragments()\n",
     "\nif True:\n    _FRAGMENT_FILES = ()\n_load_fragments()\n"),
    (CONTEXT + "installation_context.py", "def _load_fragments()",
     'def _load_fragments(_FRAGMENT_FILES=("../unqualified.py",))'),
    (CONTEXT + "installation_context.py", "def _load_fragments() -> None:\n",
     'def _load_fragments() -> None:\n    _FRAGMENT_FILES = ("../unqualified.py",)\n'),
    (CONTEXT + "installation_context.py", "def _load_fragments()",
     "def _load_fragments(_fragment_directory=None)"),
    (CONTEXT + "installation_context.py", "def _load_fragments()",
     "def _load_fragments(_native_fragment=None)"),
    (CONTEXT + "installation_context.py", "\n_load_fragments()\n",
     '\nglobals()["_FRAGMENT_FILES"] = ("external.py",)\n_load_fragments()\n'),
    (CONTEXT + "installation_context.py", "\n_load_fragments()\n",
     '\ndef change():\n    global _FRAGMENT_FILES\n    _FRAGMENT_FILES = ()\n_load_fragments()\n'),
    (SLOT_OWNERSHIP, '"_installation_slot_binding.py"', '"/tmp/unqualified.py"'),
    (SLOT_OWNERSHIP, "def _short_slot_reader()", "def _short_slot_reader(_native_fragment=None)"),
    (SLOT_OWNERSHIP, "            reader = _short_slot_reader()",
     "            _short_slot_reader = fixture_reader\n            reader = _short_slot_reader()"),
    (SLOT_OWNERSHIP, "    import runpy\n", "    return None\n    import runpy\n"),
])
def test_native_loader_rejects_unqualified_read_origin(relative: str, before: str, after: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    assert before in source
    with pytest.raises(UnitEvidenceError):
        dynamic_loads(ast.parse(source.replace(before, after)), relative)


@pytest.mark.parametrize("statement", [
    "if name == 'test_component':\n        return None",
    "return _runtime_components[name]",
])
def test_component_loader_rejects_statements_outside_qualified_provider(statement: str) -> None:
    relative = RUNTIME + "versioned_runtime.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    signature = "def _runtime_component(name: str) -> Any:\n"
    assert signature in source
    changed = source.replace(signature, f"{signature}    {statement}\n", 1)
    with pytest.raises(UnitEvidenceError, match="native runtime provider has an unqualified statement"):
        dynamic_loads(ast.parse(changed), relative)


@pytest.mark.parametrize(("relative", "body"), [
    (RUNTIME + "versioned_runtime.py", "import builtins\nbuiltins.exec(candidate_bytes)"),
    (RUNTIME + "versioned_runtime.py", "from builtins import exec as execute\nexecute(candidate_bytes)"),
    (RUNTIME + "versioned_runtime.py", "from builtins import compile as make_code\n"
     "make_code(candidate_bytes, '<candidate>', 'exec')"),
    (CONTEXT + "_installation_context_base.py", "import builtins\nbuiltins.eval(candidate_bytes)"),
    (RUNTIME + "versioned_runtime.py", "import runpy\nrunpy.run_path(candidate_path)"),
    (RUNTIME + "versioned_runtime.py", "from runpy import run_path as load\nload(candidate_path)"),
    (RUNTIME + "versioned_runtime.py", "import importlib\nimportlib.import_module(candidate_module)"),
    (RUNTIME + "versioned_runtime_source.py", "import_module(candidate_module)"),
])
def test_native_loader_rejects_unqualified_executable_aliases(relative: str, body: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(UnitEvidenceError, match="dynamic module loading or executable alias"):
        dynamic_loads(ast.parse(source + "\n" + body), relative)


@pytest.mark.parametrize(("file", "extension"), [
    ("versioned_runtime.py", 'def candidate(_runtime_component):\n'
     '    return _runtime_component("versioned_runtime_identity")\n'),
    ("versioned_runtime.py", 'def candidate():\n    _runtime_component = other\n'
     '    return _runtime_component("versioned_runtime_identity")\n'),
    ("versioned_runtime.py", 'def candidate():\n    from other import _runtime_component\n'
     '    return _runtime_component("versioned_runtime_identity")\n'),
    ("versioned_runtime_source.py", 'def candidate(runtime):\n'
     '    return runtime._runtime_component("versioned_runtime_identity")\n'),
    ("versioned_runtime_source.py", "def candidate():\n    runtime = _runtime()\n"
     "    runtime._runtime_component = replacement\n"
     '    return runtime._runtime_component("versioned_runtime_identity")\n'),
    ("versioned_runtime_source.py", "def candidate():\n    runtime = _runtime()\n"
     "    del runtime._runtime_component\n"),
    ("versioned_runtime_source.py", 'def candidate():\n'
     '    return getattr(_runtime(), "_runtime_component")("versioned_runtime_identity")\n'),
    ("versioned_runtime_source.py", 'def candidate(receiver):\n'
     '    selector = getattr(receiver, "_runtime_component")\n'
     '    return selector("versioned_runtime_identity")\n'),
    ("versioned_runtime_source.py", 'def candidate():\n'
     '    return factory()._runtime()._runtime_component("versioned_runtime_identity")\n'),
])
def test_runtime_component_origin_requires_the_canonical_receiver(file: str, extension: str) -> None:
    relative = RUNTIME + file
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(
        UnitEvidenceError,
        match="canonical native component owner|native component receiver|attribute is mutated|accessed indirectly|native global namespace",
    ):
        dynamic_loads(ast.parse(source + "\n" + extension), relative)


@pytest.mark.parametrize("body", [
    "import os as platform_os\nplatform_os.path.abspath = replacement",
    "from os import path as native_paths\ndel native_paths.abspath",
    "native_paths = os.path\nnative_paths.abspath = replacement",
    "import os as platform_os\nnative_paths = platform_os\nnative_paths.path.abspath = replacement",
    "native_paths = getattr(os, 'path')\nnative_paths.abspath = replacement",
    "os.path.__dict__['abspath'] = replacement",
    "from os import path as native_paths\nnamespace = native_paths.__dict__",
    "native_paths = os.path.__getattribute__('__dict__')",
    "from os.path import __dict__ as namespace\nalias = namespace",
    "setattr(Path, 'with_name', replacement)",
    "path_class = Path\npath_class.with_name = replacement",
    "from pathlib import Path as PathType\npath_class = PathType",
    "import pathlib\npath_class = pathlib.Path",
    "candidate_abspath = os.path.abspath",
    "from os.path import abspath as rooted\ncandidate_abspath = rooted",
    "import pathlib\npath_class = getattr(pathlib, 'Path')",
    "type(Path()).with_name = replacement",
    "path_class = Path().resolve().__class__",
    "import posixpath\nposixpath.abspath = replacement",
    "import ntpath as native_paths\nnative_paths.abspath = replacement",
    "from ntpath import abspath as rooted\ncandidate_abspath = rooted",
    "def cast(kind, value):\n    return kind\npath_class = cast(Path, None)",
    "def candidate(isinstance):\n    return isinstance(None, Path)",
    "capture = fixture().add_argument(type=Path)",
    "sys.modules['os.path'].abspath = replacement",
    "from sys import modules as module_table\nalias = module_table",
    "from pathlib import PurePath\nsetattr(PurePath, 'with_name', replacement)",
    "import pathlib\npath_class = pathlib.PureWindowsPath",
    "import pathlib\nnative_os = pathlib.os",
    "from pathlib import os as native_os\nnative_os.path.abspath = replacement",
    "method_metadata = Path().with_name.__globals__",
    "method_metadata = Path().with_name.__func__.__code__",
    "import argparse\nParser = argparse.ArgumentParser",
    "from argparse import ArgumentParser as RegisteredParser\nParser = RegisteredParser",
    "import functools as decoration\ncache_factory = decoration.lru_cache",
    "from functools import lru_cache as cache_decorator\ncache_factory = cache_decorator",
    "import functools\nfunctools.lru_cache = fixture_cache",
])
def test_native_loader_rejects_aliased_path_namespace_mutation(body: str) -> None:
    relative = RUNTIME + "versioned_runtime_construction.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(
        UnitEvidenceError, match="native loader namespace is mutated|native global namespace|executable alias",
    ):
        dynamic_loads(ast.parse(source + "\n" + body), relative)


@pytest.mark.parametrize("body", [
    "native_instance = Path()\npath_class = native_instance.__class__",
    "native_instance = Path()\npath_class = type(native_instance)",
    "from builtins import type as reflection\nnative_instance = Path()\npath_class = reflection(native_instance)",
    "factory = type[int]\npath_class = factory(Path())",
    "native_instance = Path()\nmatches = type(native_instance) == fixture_type",
    "matches = type == fixture_type",
])
def test_native_loader_rejects_class_recovery_from_stored_paths(body: str) -> None:
    relative = RUNTIME + "versioned_runtime_construction.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(UnitEvidenceError, match="native global namespace|executable alias"):
        dynamic_loads(ast.parse(source + "\n" + body), relative)


@pytest.mark.parametrize(("relative", "body"), [
    (RUNTIME + "versioned_runtime_construction.py", "metadata = native_path.__code__"),
    (RUNTIME + "versioned_runtime_construction.py", "metadata = getattr(native_path, '__name__')"),
    (RUNTIME + "versioned_runtime_construction.py", "reader = native_path"),
    (RUNTIME + "versioned_runtime_construction.py", "readers = (native_path,)"),
    (RUNTIME + "versioned_runtime_construction.py", "inspect_value(native_path)"),
    (RUNTIME + "versioned_runtime_construction.py", "p = Path()\nmetadata = p.with_name.__func__"),
    (RUNTIME + "versioned_runtime_source.py", "runtime = _runtime()\nruntime.Path = fixture_path"),
    (RUNTIME + "versioned_runtime_source.py", "runtime = _runtime()\ncache = runtime._runtime_components"),
    (RUNTIME + "versioned_runtime_source.py", "reader = getattr(_runtime(), requested_member)"),
    (RUNTIME + "versioned_runtime_source.py", "reader_type = getattr(_runtime(), 'Path')"),
    (RUNTIME + "versioned_runtime_publication.py", "type_inputs = _RecoveryEntries.__args__"),
    (RUNTIME + "versioned_runtime_publication.py", "from typing import get_args as type_inputs"),
    (RUNTIME + "versioned_runtime_construction.py", "from typing import get_type_hints as type_metadata"),
    (RUNTIME + "versioned_runtime_construction.py", "method_metadata = Path.cwd.__self__"),
    (RUNTIME + "versioned_runtime_publication.py", "provider = lease_component()\nresult = getattr(provider, member)"),
    (RUNTIME + "versioned_runtime_publication.py", "result = getattr(lease_component(), member)"),
    (RUNTIME + "versioned_runtime_construction.py", "value = fixture_frame.f_locals"),
    (RUNTIME + "versioned_runtime_construction.py", "from sys import _getframe as probe"),
    (RUNTIME + "versioned_runtime_source.py", "value = getattr(_runtime(), 'io')"),
])
def test_native_loader_rejects_unqualified_read_helper_reflection(relative: str, body: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(UnitEvidenceError, match="native global namespace"):
        dynamic_loads(ast.parse(source + "\n" + body), relative)


@pytest.mark.parametrize(("relative", "body", "reason"), [
    (CONTEXT + "_installation_context_files.py", "from fixture_native_origin import *", "wildcard import"),
    (CONTEXT + "_installation_context_runtime_slot_completion.py", "def _short_slot_reader(): return None",
     "composed native slot reader is rebound"),
    (CONTEXT + "installation_context.py", "from fixtures import reader as _short_slot_reader",
     "composed native slot reader is rebound"),
    (RUNTIME + "versioned_runtime_construction.py", "from fixture_native_origin import *", "wildcard import"),
    (SLOT_OWNERSHIP, "os.path.abspath = replacement", "native loader namespace is mutated"),
    (SLOT_OWNERSHIP, "del sys.modules", "native loader namespace is mutated"),
    (SLOT_OWNERSHIP, "stat.S_ISREG = replacement", "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_source.py", "_retained_runtime = None", "native retained provider is rebound"),
    (RUNTIME + "versioned_runtime.py", "hasattr = fixture_probe", "native loader builtin is rebound|executable alias"),
    (RUNTIME + "versioned_runtime.py", "_retained_runtime_component = None", "native retained provider is rebound"),
    (RUNTIME + "versioned_runtime.py", "_runtime_components = {}", "native provider cache is rebound"),
    (RUNTIME + "versioned_runtime_construction.py", "from sample import identity as _cached_identity_component",
     "native provider cache is rebound"),
    (RUNTIME + "versioned_runtime_publication.py", "from sample import lease as _leases",
     "native provider cache is rebound"),
    (RUNTIME + "versioned_runtime_construction.py", "import io as reader\nreader.open = None",
     "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_construction.py", "from pathlib import io as reader\nreader.open = None",
     "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_source.py", "runtime = _runtime()\nvalue = runtime.os",
     "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_source.py", "value = _runtime().sys",
     "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_source.py", "runtime = _runtime()\nreader_type = runtime.Path",
     "native loader namespace is mutated"),
    (RUNTIME + "versioned_runtime_construction.py", "value = cast(FixtureGeneric[Path], None)",
     "native loader namespace is mutated"),
])
def test_native_source_cannot_replace_shared_bindings(relative: str, body: str, reason: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    with pytest.raises(UnitEvidenceError, match=reason):
        dynamic_loads(ast.parse(source + "\n" + body), relative)
