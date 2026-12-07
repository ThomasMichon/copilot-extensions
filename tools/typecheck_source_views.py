"""Faithful checker-only views of fixed, shared-namespace Python fragments."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import io
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tokenize
from typing import Callable

from tools.typecheck_programs import IdentityReader, ProgramInputs

INSTALLATION_ENTRY = "libs/installation-context/installation_context.py"
GUARD_ENTRY = "plugins/copilot-extensions-maintainer/scripts/copilot-mention-guard.py"
GUARD_MODULE = "copilot_mention_guard"
HARNESS_PREFIX = "plugins/copilot-extensions-maintainer/"
HARNESS_DECLARATION = HARNESS_PREFIX + "python-emitted-inputs.json"
_WRAPPER = r'''
"""Resolve, validate, and explicitly mutate marketplace installation context."""
from __future__ import annotations
import os
from pathlib import Path
_FRAGMENT_FILES = ()
def _fragment_directory(script: Path) -> Path:
    if script.drive.casefold() == "\\\\?\\globalroot" and script.root == "\\":
        return script.parent
    return script.resolve().parent
def _native_fragment(path: Path) -> Path:
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)
def _load_fragments() -> None:
    fragment_dir = _fragment_directory(Path(__file__))
    for fragment_name in _FRAGMENT_FILES:
        fragment_path = fragment_dir / fragment_name
        exec(compile(_native_fragment(fragment_path).read_text(encoding="utf-8"), str(fragment_path), "exec"), globals())
_load_fragments()
if __name__ == "__main__":
    raise SystemExit(globals()["main"]())
'''


class SourceViewError(ValueError):
    """Source correspondence is incomplete or no longer matches the view."""


@dataclass(frozen=True)
class InstallerProgramView:
    root: Path
    paths: tuple[str, ...]
    verify: Callable[[], None]


@contextmanager
def installer_program_view(
    root: Path, program: str, paths: tuple[str, ...], shared: tuple[str, ...],
    stage_factory: Callable[[], Path], identity: IdentityReader,
) -> Iterator[InstallerProgramView | None]:
    """Qualify declared installer consumers through the production materializer."""
    from tools import materialize_installer_engine as materializer
    from tools import installer_engine_ref, uv_editable_ref

    consumer = root / program
    plan = materializer.derived_file_pairs(
        root, root, copied_consumer=(consumer, consumer),
    )
    if not plan:
        yield None
        return
    stage = stage_factory()

    def members(base: Path, directory: str) -> tuple[str, ...]:
        found: list[str] = []
        for parent, directories, files in os.walk(base / directory, followlinks=False):
            current = Path(parent)
            identity(current, directory=True)
            directories[:] = [
                name for name in directories
                if name not in {"__pycache__", ".pytest_cache", ".ruff_cache"}
            ]
            for name in directories:
                identity(current / name, directory=True)
            for name in sorted(files):
                if not name.endswith((".pyc", ".pyo")):
                    found.append((current / name).relative_to(base).as_posix())
        return tuple(sorted(found))

    directories = (program, *shared, "libs/installer-engine")
    membership = tuple((directory, members(root, directory)) for directory in directories)
    source_paths = {path for _directory, entries in membership for path in entries}
    owner_root = Path(__file__).resolve().parents[1]
    owner_paths: list[str] = []
    for module in (materializer, installer_engine_ref, uv_editable_ref):
        location = module.__file__
        if not isinstance(location, str):
            raise SourceViewError("Installer composition owner has no physical source")
        owner_paths.append(Path(location).relative_to(owner_root).as_posix())
    owner_inputs = ProgramInputs.capture(owner_root, tuple(owner_paths), identity)
    inputs = ProgramInputs.capture(root, tuple(sorted(source_paths)), identity)

    def verify_sources() -> None:
        owner_inputs.verify()
        inputs.verify()
        if membership != tuple((directory, members(root, directory)) for directory in directories):
            raise SourceViewError("Installer composition source membership changed")

    stage.parent.mkdir(parents=True, exist_ok=True)
    if stage.exists() or stage.is_symlink():
        raise SourceViewError("Installer checker candidate must be a fresh directory")
    stage.mkdir()
    stage_identity = identity(stage, directory=True)
    outputs: ProgramInputs | None = None
    output_members: tuple[str, ...] = ()
    try:
        for directory in (program, *shared):
            destination = stage / directory
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                root / directory, destination, symlinks=True,
                ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache", "*.pyc", "*.pyo"),
            )
        verify_sources()
        log = materializer.materialize_ref_into(
            source_consumer_dir=consumer, dest_consumer_dir=stage / program,
            canonical_root=root, dest_root=stage,
            human_sources=materializer.validate_human_output_sources(root, consumers=(consumer,)),
        )
        if not any(line.startswith("SKIP") for line in log):
            log.extend(materializer.materialize_derived_files(
                stage, canonical_root=root, copied_consumer=(consumer, stage / program),
            ))
        refusals = [line for line in log if line.startswith("SKIP")]
        if refusals:
            raise SourceViewError("Installer checker composition refused:\n" + "\n".join(refusals))
        verify_sources()
        output_members = members(stage, "")
        outputs = ProgramInputs.capture(stage, output_members, identity)

        def verify() -> None:
            verify_sources()
            assert outputs is not None
            outputs.verify()
            if output_members != members(stage, ""):
                raise SourceViewError("Installer checker candidate membership changed")
            for source, target in plan:
                if source.suffix == ".py":
                    provider = stage / target.relative_to(root)
                    if provider.with_suffix(".pyi").exists() or provider.with_suffix("").is_dir():
                        raise SourceViewError("Competing provider for a materialized installer module")

        inventory = tuple(sorted(set(paths) | {
            path for path in output_members if path.endswith(".py")
        }))
        yield InstallerProgramView(stage, inventory, verify)
        verify()
    finally:
        if identity(stage, directory=True) != stage_identity:
            raise SourceViewError("Installer checker candidate directory was replaced")
        if outputs is not None:
            outputs.verify()
            if output_members != members(stage, ""):
                raise SourceViewError("Installer checker candidate membership changed; retained")
        shutil.rmtree(stage)


@dataclass(frozen=True)
class SourceLine:
    path: str
    number: int


@dataclass(frozen=True)
class SourceView:
    output: Path
    content: bytes
    inputs: tuple[tuple[str, bytes], ...]
    lines: tuple[SourceLine, ...]
    identity: tuple[int, int]

    def verify(self, root: Path) -> None:
        """Do not credit changed inputs or a changed checker view."""
        prefix = self.inputs[0][0].rsplit("/", 1)[0] + "/"
        present = {
            prefix + path.name
            for path in (root / prefix).glob("_installation_context_*.py")
            if path.name != "_installation_context_worker.py"
        }
        if present != {path for path, _content in self.inputs[1:]}:
            raise SourceViewError(
                "Installation-context fragment membership changed during type checking"
            )
        self._verify_bytes(root)

    def _verify_bytes(self, root: Path) -> None:
        for path, content in self.inputs:
            if _read(root, path) != content:
                raise SourceViewError(f"{path}: source changed during type checking")
        if self.output.read_bytes() != self.content:
            raise SourceViewError(
                "Composed checker source changed during type checking"
            )

    def diagnostics(self, text: str, root: Path) -> str:
        """Translate MyPy's composed line numbers back to physical source."""
        names = {str(self.output), self.output.as_posix()}
        if self.output.is_relative_to(root):
            relative = self.output.relative_to(root)
            names.update((str(relative), relative.as_posix()))
        expression = re.compile(
            r"^(?:"
            + "|".join(re.escape(name) for name in sorted(names))
            + r"):(\d+)(:.*)$",
            re.MULTILINE,
        )

        def replace(match: re.Match[str]) -> str:
            number = int(match.group(1))
            if not 1 <= number <= len(self.lines):
                raise SourceViewError(
                    "Checker diagnostic is outside the composed source map"
                )
            source = self.lines[number - 1]
            return f"{source.path}:{source.number}{match.group(2)}"

        return expression.sub(replace, text)


@dataclass(frozen=True)
class GuardAliasView(SourceView):
    def verify(self, root: Path) -> None:
        if (
            tuple(path for path, _content in self.inputs) != (GUARD_ENTRY,)
            or self.output.name != GUARD_MODULE + ".py"
        ):
            raise SourceViewError("Guard alias requires its exact single-source binding")
        self._verify_bytes(root)


@dataclass(frozen=True)
class SetupProgramView(SourceView):
    def verify(self, root: Path) -> None:
        if len(self.inputs) != 1 or not self.inputs[0][0].endswith("/setup.py"):
            raise SourceViewError("Setup view requires one complete physical program")
        self._verify_bytes(root)


def setup_program_view(root: Path, paths: tuple[str, ...], output: Path) -> SetupProgramView:
    """Keep independent build entrypoints separate without rewriting their code."""
    if len(paths) != 1 or not paths[0].endswith("/setup.py"):
        raise SourceViewError("Setup view requires one complete physical program")
    source = paths[0]
    content = _read(root, source)
    _parse(content, source)
    _reject_directives(source, content)
    identity = _write_view(output, content)
    return SetupProgramView(
        output, content, ((source, content),),
        tuple(SourceLine(source, number) for number in range(1, len(content.splitlines()) + 1)),
        identity,
    )


def _write_view(output: Path, content: bytes) -> tuple[int, int]:
    output.parent.mkdir(parents=True, exist_ok=True)
    identity: tuple[int, int] | None = None
    try:
        with output.open("xb") as stream:
            info = os.fstat(stream.fileno())
            identity = info.st_dev, info.st_ino
            stream.write(content)
    except BaseException:
        if identity is not None:
            current = output.lstat()
            if (current.st_dev, current.st_ino) != identity:
                raise SourceViewError("Checker output replaced during creation; retained")
            output.unlink()
        raise
    assert identity is not None
    return identity


def _reject_directives(path: str, content: bytes) -> None:
    normalized = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for token in tokenize.tokenize(io.BytesIO(normalized).readline):
        if token.type == tokenize.COMMENT and (
            re.match(r"#\s*mypy:", token.string)
            or (
                re.match(r"#\s*type:\s*ignore\b", token.string)
                and not token.line[: token.start[1]].strip()
            )
        ):
            raise SourceViewError(
                f"{path}: module-wide checker directives cannot qualify a composition"
            )


def guard_alias_view(root: Path, paths: tuple[str, ...], output: Path) -> GuardAliasView:
    """Expose exactly one real hyphenated source without rewriting any bytes."""
    if paths.count(GUARD_ENTRY) != 1 or output.name != GUARD_MODULE + ".py":
        raise SourceViewError("Guard alias requires its exact owned physical source")
    content = _read(root, GUARD_ENTRY)
    _parse(content, GUARD_ENTRY)
    _reject_directives(GUARD_ENTRY, content)
    identity = _write_view(output, content)
    return GuardAliasView(
        output, content, ((GUARD_ENTRY, content),),
        tuple(SourceLine(GUARD_ENTRY, number) for number in range(1, len(content.splitlines()) + 1)),
        identity,
    )


def _read(root: Path, relative: str) -> bytes:
    path = root / relative
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise SourceViewError(
            f"{relative}: source must be a file inside the repository"
        )
    return path.read_bytes()


def _parse(
    content: bytes, filename: str, *, feature_version: tuple[int, int] | None = None,
) -> ast.Module:
    try:
        compile(content, filename, "exec", dont_inherit=True)
        return ast.parse(content, filename=filename, feature_version=feature_version)
    except SyntaxError as exc:
        raise SourceViewError(
            f"{filename}:{exc.lineno}: invalid composed source: {exc.msg}"
        ) from exc


def installation_view(
    root: Path, paths: tuple[str, ...], output: Path, *, entry_path: str = INSTALLATION_ENTRY,
) -> SourceView:
    """Inline only the literal loader's actual call, without importing product code."""
    entry = _read(root, entry_path)
    tree = _parse(entry, entry_path)
    declarations = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_FRAGMENT_FILES"
            for target in node.targets
        )
    ]
    if len(declarations) != 1:
        raise SourceViewError(
            "Installation-context composition requires one fixed declaration"
        )
    value: object = ast.literal_eval(declarations[0].value)
    declarations[0].value = ast.Tuple(elts=[], ctx=ast.Load())
    if ast.dump(tree) != ast.dump(ast.parse(_WRAPPER)):
        raise SourceViewError(
            "Installation-context loader changed; qualify its new composition"
        )
    call = tree.body[-2]
    if (
        not isinstance(value, tuple)
        or not value
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"_installation_context_[a-z_]+\.py", name)
            for name in value
        )
    ):
        raise SourceViewError(
            "Installation-context fragments must be fixed, local Python filenames"
        )
    fragments = tuple(name for name in value if isinstance(name, str))
    if len(set(fragments)) != len(fragments):
        raise SourceViewError("Installation-context fragment list contains duplicates")
    prefix = entry_path.rsplit("/", 1)[0] + "/"
    members = tuple(prefix + name for name in fragments)
    physical = {
        path
        for path in paths
        if path.startswith(prefix)
        and "/" not in path[len(prefix) :]
        and path.rsplit("/", 1)[-1].startswith("_installation_context_")
        and path != prefix + "_installation_context_worker.py"
    }
    if set(members) != physical or entry_path not in paths:
        raise SourceViewError(
            "Installation-context fragment membership differs from physical inventory"
        )
    inputs = (
        (entry_path, entry),
        *((name, _read(root, name)) for name in members),
    )
    lines: list[SourceLine] = []
    chunks: list[bytes] = []

    def append(
        path: str, content: bytes, *, start: int = 1, fragment: bool = False
    ) -> None:
        source_lines = content.splitlines(keepends=True)
        source_tree = _parse(content, path) if fragment else None
        _reject_directives(path, content)
        future_lines: set[int] = set()
        if source_tree is not None:
            for node in source_tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                    if [(alias.name, alias.asname) for alias in node.names] != [
                        ("annotations", None)
                    ]:
                        raise SourceViewError(
                            f"{path}: unsupported fragment future import"
                        )
                    if (
                        node.end_lineno != node.lineno
                        or source_lines[node.lineno - 1].split(b"#", 1)[0].strip()
                        != b"from __future__ import annotations"
                    ):
                        raise SourceViewError(
                            f"{path}: future import must occupy its own source line"
                        )
                    future_lines.add(node.lineno)
        for number, line in enumerate(source_lines, start):
            chunks.append(
                b"\n" if number in future_lines else line.rstrip(b"\r\n") + b"\n"
            )
            lines.append(SourceLine(path, number))

    entry_lines = entry.splitlines(keepends=True)
    append(entry_path, b"".join(entry_lines[: call.lineno - 1]))
    append(entry_path, b"\n", start=call.lineno)
    for name, content in inputs[1:]:
        append(name, content, fragment=True)
    append(
        entry_path,
        b"".join(entry_lines[call.end_lineno or call.lineno :]),
        start=(call.end_lineno or call.lineno) + 1,
    )
    content = b"".join(chunks)
    _parse(content, str(output))
    identity = _write_view(output, content)
    return SourceView(output, content, inputs, tuple(lines), identity)


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _shape(node: ast.AST) -> str:
    def semantic(value: object) -> object:
        if isinstance(value, ast.AST):
            fields = {}
            for name, child in ast.iter_fields(value):
                if (
                    name == "type_params" and child == []
                    and isinstance(value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                ):
                    continue
                fields[name] = semantic(child)
            return {"node": type(value).__name__, "fields": fields}
        if isinstance(value, list):
            return [semantic(child) for child in value]
        if value is None or isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, bytes):
            return {"bytes": value.hex()}
        if isinstance(value, float):
            return {"float": value.hex()}
        if isinstance(value, complex):
            return {"complex": [value.real.hex(), value.imag.hex()]}
        if value is Ellipsis:
            return {"ellipsis": True}
        raise SourceViewError("Unsupported semantic AST field")

    return _digest(json.dumps(semantic(node), sort_keys=True, separators=(",", ":")).encode("utf-8"))


_WITNESSES = {
    "pid_file": "/__harness_typing_witness__/descendant.pid",
    "procutil_src": "/__harness_typing_witness__/repo/libs/agent-procutil/src",
    "source": "/__harness_typing_witness__/repo/plugins/copilot-extensions-maintainer/scripts/copilot-mention-guard.py",
}


def _emitted_string(node: ast.expr, values: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _emitted_string(node.left, values) + _emitted_string(node.right, values)
    if isinstance(node, ast.JoinedStr):
        result = ""
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                result += part.value
            elif (
                isinstance(part, ast.FormattedValue) and part.conversion == 114
                and part.format_spec is None
            ):
                value = part.value
                if (
                    isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id == "str" and len(value.args) == 1
                    and not value.keywords and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in values
                ):
                    result += repr(values[value.args[0].id])
                else:
                    raise SourceViewError("Unsupported harness interpolation")
            else:
                raise SourceViewError("Unsupported harness interpolation")
        return result
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "repr" and len(node.args) == 1 and not node.keywords
        and isinstance(node.args[0], ast.Name) and node.args[0].id in values
    ):
        return repr(values[node.args[0].id])
    raise SourceViewError("Unknown harness emitted expression; review its producer")


def _witness_positions(text: str, values: dict[str, str]) -> ast.Module:
    tree = _parse(
        text.encode("utf-8"), "<portable-harness-typing-witness>", feature_version=(3, 10),
    )
    sensitive = {"open", "pathlib", "runpy", "sys"}
    for binding in ast.walk(tree):
        if (
            isinstance(binding, ast.Name) and isinstance(binding.ctx, ast.Store) and binding.id in sensitive
        ) or (
            isinstance(binding, (ast.FunctionDef, ast.ClassDef)) and binding.name in sensitive
        ) or (isinstance(binding, ast.arg) and binding.arg in sensitive):
            raise SourceViewError("Shadowed value-insensitive fixture binding")
        if isinstance(binding, ast.alias) and binding.asname in sensitive:
            raise SourceViewError("Shadowed fixture import binding")
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node.value not in values.values():
            if "__harness_typing_witness__" in node.value:
                raise SourceViewError("Fixture value escaped its single string literal")
            continue
        parent = parents.get(node)
        if not isinstance(parent, ast.Call):
            raise SourceViewError("Fixture value occurs in a value-dependent position")
        allowed = {"open": 0, "pathlib.Path": 0, "runpy.run_path": 0, "sys.path.insert": 1}
        name = ast.unparse(parent.func)
        if name not in allowed or len(parent.args) <= allowed[name] or parent.args[allowed[name]] is not node:
            raise SourceViewError("Fixture value occurs in an unreviewed call position")
        node.value = "__portable_parameter__"
    return tree


@dataclass(frozen=True)
class HarnessProgramView(SourceView):
    members: tuple[str, ...]
    assets: tuple[str, ...]
    origin: tuple[str, int, int]

    def verify(self, root: Path) -> None:
        present = tuple(sorted(
            path.relative_to(root).as_posix()
            for path in (root / HARNESS_PREFIX).rglob("*.py")
        ))
        assets = _harness_assets(root)
        if present != self.members or assets != self.assets:
            raise SourceViewError("Harness producer/member/asset membership changed")
        self._verify_bytes(root)

    def diagnostics(self, text: str, root: Path) -> str:
        _path, first, last = self.origin
        result = []
        for line in text.splitlines(keepends=True):
            mapped = super().diagnostics(line, root)
            if mapped != line:
                body = mapped.rstrip("\r\n")
                ending = mapped[len(body):]
                mapped = body + f" [emitted expression range {first}-{last}; portable typing witness]" + ending
            result.append(mapped)
        return "".join(result)


def _harness_assets(root: Path) -> tuple[str, ...]:
    return tuple(sorted(
        p.relative_to(root).as_posix()
        for p in (root / HARNESS_PREFIX).rglob("*")
        if p.is_file() and (p.suffix in {".sh", ".ps1", ".js", ".mjs", ".cjs"} or p.name == "hooks.json")
    ))


# Windows resolves executable names case-insensitively, so every spelling counts.
_ASSET_PYTHON = re.compile(
    r"(?<![.\w-])py(?:thon[0-9.]*)?(?:\.exe)?\b|\bsys\.executable\b|<<-?\s*['\"]?PY\b", re.IGNORECASE,
)
_DASH_C = re.compile(r"(?<!\S)['\"]?-c['\"]?(?!\S)")
_DISCOVERY = re.compile(r"\b(?:command\s+-v|which|Get-Command)\s+\S+", re.IGNORECASE)
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*['\"]?[A-Za-z_]")
_PYTHON_SUFFIXES = (".py", ".pyw")


def _asset_python_launches(path: str, content: bytes) -> list[tuple[int, str]]:
    """Name every non-comment asset line that names a Python interpreter.

    A static census: an interpreter held in a shell variable is invisible here and
    is left to review.
    """
    hits: list[tuple[int, str]] = []
    for number, line in enumerate(content.decode("utf-8", errors="replace").splitlines(), 1):
        code = line.lstrip()
        if not path.endswith(".json") and code.startswith(("#", "//")):
            continue
        if _ASSET_PYTHON.search(code):
            hits.append((number, code))
    return hits


def _census_asset_launches(asset: str, content: bytes, heredoc: tuple[int, int] | None) -> None:
    """Allow Python only through the declared heredoc of its declared asset.

    ``heredoc`` is the declared launch line and the body's closing line. In that
    asset a line may otherwise only discover an interpreter (``command -v``).
    """
    launch, end = heredoc or (0, 0)
    for number, code in _asset_python_launches(asset, content):
        if launch < number <= end:
            continue  # the declared body is checked as an emitted program
        declared = number == launch and not _DASH_C.search(code)
        discovery = heredoc is not None and not _ASSET_PYTHON.search(_DISCOVERY.sub("", code))
        if not (declared or discovery):
            raise SourceViewError(f"{asset}:{number}: undeclared Python launch in an executable asset")
    if heredoc is not None:
        lines = content.decode("utf-8", errors="replace").splitlines()
        starts = [n for n, line in enumerate(lines, 1) if _HEREDOC.search(line) and not launch < n <= end]
        if starts != [launch]:
            raise SourceViewError(f"{asset}: the declared Python asset may contain only its declared heredoc")


def _write_target(node: ast.Call) -> ast.expr | None:
    """Return the path a file-writing call writes, or None for any other call."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in {"write_text", "write_bytes"}:
        return func.value
    if isinstance(func, ast.Name) and func.id == "open" and node.args:
        target, mode_args = node.args[0], node.args[1:2]
    elif isinstance(func, ast.Attribute) and func.attr == "open":
        target, mode_args = func.value, node.args[:1]
    else:
        return None
    mode = mode_args[0] if mode_args else next((k.value for k in node.keywords if k.arg == "mode"), None)
    if mode is None or (isinstance(mode, ast.Constant) and isinstance(mode.value, str) and not set(mode.value) & set("wax+")):
        return None
    return target


def _written_name(target: ast.expr) -> str | None:
    """The literal final component of a written path, or None when it is computed."""
    while True:
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            return target.value
        if isinstance(target, ast.BinOp):
            target = target.right
        elif isinstance(target, ast.Call) and target.args:
            target = target.args[-1]
        elif isinstance(target, ast.JoinedStr) and target.values:
            target = target.values[-1]
        else:
            return None


def _census_emitted_program(tree: ast.Module, *, leaf: bool) -> None:
    """Refuse code an emitted program could run or write past the checker."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval"}:
            raise SourceViewError("Unsupported dynamic code in an emitted Python program")
        target = _write_target(node)
        if target is None:
            continue
        if leaf:
            raise SourceViewError("Unsupported deeper nested Python producer")
        name = _written_name(target)
        if name is None or name.lower().endswith(_PYTHON_SUFFIXES):
            raise SourceViewError("Emitted Python program writes a Python file or a computed path")


def _harness_binding(fn: ast.FunctionDef, name: str, site: ast.AST) -> ast.expr:
    parents = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}

    def local(node: ast.AST) -> bool:
        while node in parents:
            node = parents[node]
            if node is fn:
                return True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return False
        return False

    if not local(site):
        raise SourceViewError("Ambiguous nested producer binding")
    arguments = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    arguments.extend(arg for arg in (fn.args.vararg, fn.args.kwarg) if arg is not None)
    if any(arg.arg == name for arg in arguments):
        raise SourceViewError("Parameter-backed producer binding")
    definitions = [
        node for node in ast.walk(fn) if isinstance(node, ast.Assign) and local(node)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]
    stores = [
        node for node in ast.walk(fn) if isinstance(node, ast.Name)
        and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == name and local(node)
    ]
    for node in ast.walk(fn):
        if isinstance(node, ast.Nonlocal) and name in node.names:
            raise SourceViewError("Ambiguous nonlocal producer binding")
        if not local(node):
            continue
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node is not fn and node.name == name
        ) or (
            isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name
        ) or (
            isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names
        ) or (
            isinstance(node, ast.ExceptHandler) and node.name == name
        ) or (
            isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name
        ) or (
            isinstance(node, ast.MatchMapping) and node.rest == name
        ):
            raise SourceViewError("Ambiguous lexical producer binding")
    if len(definitions) != 1 or len(stores) != 1:
        raise SourceViewError("Unbound or ambiguous reassigned producer binding")
    suites: dict[ast.stmt, tuple[list[ast.AST], int]] = {}
    for node in ast.walk(fn):
        for _field, children in ast.iter_fields(node):
            if isinstance(children, list):
                for position, child in enumerate(children):
                    if isinstance(child, ast.stmt):
                        suites[child] = children, position
    definition = definitions[0]
    suite, position = suites[definition]
    statement = site
    while statement in parents:
        if isinstance(statement, ast.stmt) and statement in suites:
            use_suite, use_position = suites[statement]
            if use_suite is suite and use_position > position:
                return definition.value
        statement = parents[statement]
    raise SourceViewError("Producer binding must precede its use in the same or ancestor suite")


def _required_harness_programs(
    trees: dict[str, ast.Module], data_writes: list[object],
) -> dict[tuple[str, str, str], int]:
    required: dict[tuple[str, str, str], int] = {}
    observed_data_writes: list[dict[str, str]] = []
    for path, tree in trees.items():
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

        def context(node: ast.AST) -> ast.FunctionDef:
            producer = node
            chain: list[ast.AST] = []
            while node in parents:
                node = parents[node]
                chain.append(node)
            functions = [n for n in chain if isinstance(n, ast.FunctionDef)]
            container = parents.get(producer)
            nested_body: ast.expr | None = None
            if isinstance(producer, ast.Constant) and producer.value == "-c" and isinstance(container, (ast.List, ast.Tuple)):
                offset = container.elts.index(producer)
                if offset + 1 < len(container.elts):
                    nested_body = container.elts[offset + 1]
            literal_nested = (
                isinstance(nested_body, ast.Constant) and isinstance(nested_body.value, str)
            )
            if not functions or (len(functions) != 1 and not literal_nested) or any(
                isinstance(n, (ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda)) for n in chain
            ):
                raise SourceViewError("Unsupported module/class/async/nested Python producer context")
            return functions[-1]

        def source(fn: ast.FunctionDef, expression: ast.expr, site: ast.expr) -> None:
            if isinstance(expression, ast.Name):
                expression = _harness_binding(fn, expression.id, site)
            if isinstance(expression, ast.IfExp):
                if ast.unparse(expression.test) != "name == 'startup'":
                    raise SourceViewError("Unknown value-dependent Python producer")
                source(fn, expression.body, site)
                source(fn, expression.orelse, site)
                return
            key = path, fn.name, _shape(expression)
            required[key] = required.get(key, 0) + 1

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == "-c":
                fn = context(node)
                container = parents.get(node)
                if not isinstance(container, (ast.List, ast.Tuple)):
                    raise SourceViewError("Unsupported Python-c command form")
                offset = container.elts.index(node)
                if offset + 1 >= len(container.elts):
                    raise SourceViewError("Missing or indirect Python-c body")
                if ast.unparse(container.elts[0]) != "sys.executable":
                    if fn.name != "test_shipped_wrapper_fails_open_on_unavailable_guard":
                        raise SourceViewError("Unknown Python/shell-c invocation")
                    continue
                source(fn, container.elts[offset + 1], container)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval"}:
                raise SourceViewError("Unsupported dynamic code in a Harness member")
            target = _write_target(node) if isinstance(node, ast.Call) else None
            if isinstance(node, ast.Call) and target is not None:
                fn = context(node)
                receiver = target
                if isinstance(receiver, ast.Name):
                    receiver = _harness_binding(fn, receiver.id, node)
                python_file = any(
                    isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.endswith(".py")
                    for n in ast.walk(receiver)
                )
                if python_file:
                    if not isinstance(node.func, ast.Attribute) or node.func.attr != "write_text" or not node.args:
                        raise SourceViewError("Unsupported generated Python write")
                    source(fn, node.args[0], node)
                else:
                    observed_data_writes.append({"path": path, "function": fn.name})
    # Each non-Python write is declared once per occurrence by its function, so a new
    # write needs a reviewed entry while moved or edited lines need none.
    def ordered(rows: list[object]) -> list[object]:
        return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))

    if not isinstance(data_writes, list) or ordered(list(observed_data_writes)) != ordered(data_writes):
        raise SourceViewError("Unknown or missing file-write producer")
    return required


def harness_emitted_inputs(
    root: Path, paths: tuple[str, ...],
) -> tuple[tuple[tuple[str, bytes], ...], tuple[tuple[str, bytes, int, int], ...]]:
    """Recognize only this owner's declared source expressions, without execution."""
    raw = _read(root, HARNESS_DECLARATION)
    declaration: object = json.loads(raw)
    if not isinstance(declaration, dict) or set(declaration) != {"version", "programs", "data_writes"}:
        raise SourceViewError("Invalid harness declaration fields; private capture records are not declarations")
    if declaration["version"] != 2:
        raise SourceViewError("Unknown harness declaration")
    # Members and assets are read from the checkout. The declaration names each
    # producer's role, never file digests or line positions (CONTRIBUTING.md:
    # no same-PR hash pins); the census below refuses any undeclared producer.
    members = tuple(sorted(p for p in paths if p.startswith(HARNESS_PREFIX)))
    inputs: list[tuple[str, bytes]] = [(HARNESS_DECLARATION, raw)]
    trees: dict[str, ast.Module] = {}
    for member in members:
        content = _read(root, member)
        tree = _parse(content, member, feature_version=(3, 10))
        for node in ast.walk(tree):
            names: tuple[str, ...] = ()
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names = (node.id,)
            elif isinstance(node, ast.arg):
                names = (node.arg,)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = (node.name,)
            elif isinstance(node, ast.alias):
                names = (node.asname or node.name.split(".")[0],)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                names = tuple(node.names)
            elif isinstance(node, ast.ExceptHandler) and node.name is not None:
                names = (node.name,)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
                names = (node.name,)
            elif isinstance(node, ast.MatchMapping) and node.rest is not None:
                names = (node.rest,)
            if {"str", "repr"}.intersection(names):
                raise SourceViewError("Shadowed fixture conversion binding")
        inputs.append((member, content))
        trees[member] = tree
    assets = _harness_assets(root)
    asset_inputs = [(asset, _read(root, asset)) for asset in assets]
    inputs.extend(asset_inputs)
    programs = declaration["programs"]
    if not isinstance(programs, list) or not programs:
        raise SourceViewError("Empty harness program declaration")
    rendered: list[tuple[str, bytes, int, int]] = []
    seen: set[tuple[str, str, str, int]] = set()
    covered: dict[tuple[str, str, str], int] = {}
    nested_required: set[tuple[str, str, str]] = set()
    nested_covered: set[tuple[str, str, str]] = set()
    shell_count = 0
    heredocs: dict[str, tuple[int, int]] = {}
    for row in programs:
        if set(row) != {"path", "function", "selector", "index", "origins", "transport", "role", "classification", "sites"}:
            raise SourceViewError("Unknown harness program fields")
        if not isinstance(row["sites"], int) or isinstance(row["sites"], bool) or row["sites"] < 0:
            raise SourceViewError("Harness program sites must count its call/write sites")
        path, function, selector, index = row["path"], row["function"], row["selector"], row["index"]
        if row["classification"] not in {
            "portable-parameterized-source-not-native-input",
            "static-parent-constant-relation-only", "static-shell-body-unobserved",
        }:
            raise SourceViewError("Unknown or private native provenance classification")
        if (selector == "write-text") != (row["transport"] == "windows-write-text-utf8-epoch"):
            raise SourceViewError("Generated Python write epoch transport changed")
        key = path, function, selector, index
        if key in seen:
            raise SourceViewError("Duplicate harness program role")
        seen.add(key)
        if selector == "quoted-heredoc":
            shell_count += 1
            shell_text = dict(inputs)[path].decode("utf-8")
            matches = list(re.finditer(r"<<'PY'\r?\n(.*?)\r?\nPY\r?\n", shell_text, re.S))
            if len(matches) != 1 or index != 0:
                raise SourceViewError("Unknown or additional shell Python producer")
            match = matches[0]
            body = match[1] + "\n"
            first = shell_text[:match.start(1)].count("\n") + 1
            last = first + body.count("\n") - 1
            if row["origins"] or row["sites"]:
                raise SourceViewError("Shell Python body cannot declare fixture origins or call sites")
            shell_tree = _parse(body.encode("utf-8"), path, feature_version=(3, 10))
            if any(isinstance(n, ast.Constant) and n.value == "-c" for n in ast.walk(shell_tree)):
                raise SourceViewError("Unknown nested Python producer in the shell body")
            _census_emitted_program(shell_tree, leaf=False)
            heredocs[path] = first - 1, last + 1
        else:
            functions = [n for n in ast.walk(trees[path]) if isinstance(n, ast.FunctionDef) and n.name == function]
            if len(functions) != 1:
                raise SourceViewError("Ambiguous harness producer function")
            fn = functions[0]
            candidates: list[ast.expr] = []
            if selector.startswith(("assignment:", "nested:")):
                name = selector.partition(":")[2]
                candidates = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                              and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)]
            elif selector == "python-c":
                for node in ast.walk(fn):
                    if isinstance(node, (ast.List, ast.Tuple)):
                        for offset, item in enumerate(node.elts[:-1]):
                            if isinstance(item, ast.Constant) and item.value == "-c":
                                candidates.append(node.elts[offset + 1])
            elif selector == "write-text":
                candidates = [n.args[0] for n in ast.walk(fn) if isinstance(n, ast.Call)
                              and isinstance(n.func, ast.Attribute) and n.func.attr == "write_text" and n.args]
            elif selector == "startup":
                for n in ast.walk(fn):
                    if not isinstance(n, (ast.List, ast.Tuple)):
                        continue
                    for i, item in enumerate(n.elts[:-1]):
                        value = n.elts[i + 1]
                        if (
                            isinstance(item, ast.Constant) and item.value == "-c"
                            and isinstance(value, ast.IfExp)
                            and ast.unparse(value.test) == "name == 'startup'"
                        ):
                            candidates.append(value.body)
            else:
                raise SourceViewError("Unknown fixed harness selector")
            if not isinstance(index, int) or not 0 <= index < len(candidates):
                raise SourceViewError("Missing harness expression/epoch")
            expression = candidates[index]
            expression_key = path, function, _shape(expression)
            if selector.startswith("nested:"):
                if row["sites"]:
                    raise SourceViewError("Nested Python body runs only from its parent")
                nested_covered.add(expression_key)
            else:
                if expression_key in covered:
                    raise SourceViewError("Duplicate emitted body identity")
                if not row["sites"]:
                    raise SourceViewError("Missing emitted callsite/write epoch count")
                covered[expression_key] = row["sites"]
            values: dict[str, str] = {}
            for name, origin in row["origins"].items():
                if name not in _WITNESSES:
                    raise SourceViewError("Unknown or shadowed fixture origin")
                definition = _harness_binding(fn, name, expression)
                if ast.unparse(definition) != origin:
                    raise SourceViewError("Fixture component relation changed")
                values[name] = _WITNESSES[name]
            if any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in {"str", "repr"} for n in ast.walk(fn)):
                raise SourceViewError("Shadowed fixture conversion")
            body = _emitted_string(expression, values)
            if not selector.startswith("nested:"):
                try:
                    emitted_tree = _parse(body.encode("utf-8"), path, feature_version=(3, 10))
                except SourceViewError as error:
                    raise SourceViewError(f"{row['role']}: {body!r}: {error}") from error
                if any(isinstance(n, ast.Constant) and n.value == "-c" for n in ast.walk(emitted_tree)):
                    nested_required.add(expression_key)
                _census_emitted_program(emitted_tree, leaf=False)
            if selector.startswith("nested:"):
                parent = _parse(body.encode("utf-8"), path, feature_version=(3, 10))
                nested = [
                    n.elts[i + 1] for n in ast.walk(parent) if isinstance(n, (ast.List, ast.Tuple))
                    for i, item in enumerate(n.elts[:-1])
                    if isinstance(item, ast.Constant) and item.value == "-c"
                ]
                if len(nested) != 1 or not isinstance(nested[0], ast.Constant) or not isinstance(nested[0].value, str):
                    raise SourceViewError("Unknown nested Python producer")
                body = nested[0].value
                leaf = _parse(body.encode("utf-8"), path, feature_version=(3, 10))
                if any(isinstance(node, ast.Constant) and node.value == "-c" for node in ast.walk(leaf)):
                    raise SourceViewError("Unsupported deeper nested Python producer")
                _census_emitted_program(leaf, leaf=True)
                values = {}
            normal = _witness_positions(body, values)
            escaped = {name: value + "'\"\\\n{injection}" for name, value in values.items()}
            escaped_body = body if selector.startswith("nested:") else _emitted_string(expression, escaped)
            if ast.dump(normal) != ast.dump(_witness_positions(escaped_body, escaped)):
                raise SourceViewError("Fixture escaping changed executable AST structure")
            first, last = expression.lineno, expression.end_lineno or expression.lineno
        encoded = body.encode("utf-8")
        if row["transport"] == "windows-write-text-utf8-epoch":
            encoded = encoded.replace(b"\n", b"\r\n")
        elif row["transport"] not in {"unicode-python-c", "quoted-shell-utf8", "nested-parent-constant"}:
            raise SourceViewError("Unknown emitted transport")
        _reject_directives(path, encoded)
        _parse(encoded, path, feature_version=(3, 10))
        rendered.append((path, encoded, first, last))
    if covered != _required_harness_programs(trees, declaration["data_writes"]) or nested_required != nested_covered or shell_count != 1:
        raise SourceViewError("Incomplete/extra harness Python producer, nested body or write epoch")
    for asset, content in asset_inputs:
        _census_asset_launches(asset, content, heredocs.get(asset))
    return tuple(inputs), tuple(rendered)


def harness_emitted_views(
    root: Path, paths: tuple[str, ...], output: Path,
) -> tuple[HarnessProgramView, ...]:
    """Materialize fixed portable typing witnesses, never actual native-input claims."""
    inputs, programs = harness_emitted_inputs(root, paths)
    members = tuple(sorted(p for p in paths if p.startswith(HARNESS_PREFIX)))
    assets = _harness_assets(root)
    result: list[HarnessProgramView] = []
    try:
        for index, (path, content, first, last) in enumerate(programs):
            target = output / f"harness_program_{index:03}.py"
            identity = _write_view(target, content)
            result.append(HarnessProgramView(
                target, content, inputs,
                tuple(SourceLine(path, first) for _ in content.splitlines()),
                identity, members, assets, (path, first, last),
            ))
    except BaseException:
        for view in result:
            if view.output.exists() and (view.output.stat().st_dev, view.output.stat().st_ino) == view.identity:
                view.output.unlink()
        raise
    return tuple(result)
