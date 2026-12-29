"""Verify retained guardian extensions as AST data.

Each edit must match once in its expected scope. The caller checks the
remainder against the already admitted actor; no edited AST is executed.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from copy import deepcopy


class _UnrecognizedPresentation(ValueError):
    pass


class _Projection:
    def __init__(self, tree: ast.Module, key: Callable[[ast.AST], str]) -> None:
        self.tree = deepcopy(tree)
        self.key = key

    def _scope(self, name: str) -> ast.AST:
        if not name:
            return self.tree
        definitions = [
            node for node in self.tree.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        ]
        if len(definitions) != 1:
            raise _UnrecognizedPresentation
        return definitions[0]

    def _splice(
        self, scope: str, field: str, new: list[ast.AST], old: list[ast.AST],
        *, owner: Callable[[ast.AST], bool] | None = None, first: bool = False,
    ) -> None:
        expected = [self.key(node) for node in new]
        matches: list[tuple[list[ast.AST], int]] = []
        for node in ast.walk(self._scope(scope)):
            if owner is not None and not owner(node):
                continue
            values = getattr(node, field, None)
            if not isinstance(values, list):
                continue
            positions = range(len(values) - len(new) + 1)
            for index in positions[:1] if first else positions:
                span = values[index:index + len(new)]
                if all(type(got) is type(want) for got, want in zip(span, new, strict=True)) and [
                    self.key(item) for item in span
                ] == expected:
                    matches.append((values, index))
        if len(matches) != 1:
            raise _UnrecognizedPresentation
        values, index = matches[0]
        values[index:index + len(new)] = old

    def statements(
        self, scope: str, new: str, old: str = "", *, arm: str = "body",
        owner: Callable[[ast.AST], bool] | None = None, first: bool = False,
    ) -> None:
        self._splice(scope, arm, list(ast.parse(new).body), list(ast.parse(old).body), owner=owner, first=first)

    def keyword(self, scope: str, new: str, old: str = "") -> None:
        self._splice(scope, "keywords", _keywords(new), _keywords(old))

    def argument(self, scope: str, new: str, old: str) -> None:
        self._splice(scope, "args", [ast.parse(new, mode="eval").body], [ast.parse(old, mode="eval").body])

    def expression(self, scope: str, new: str, old: str) -> None:
        expression = ast.parse(new, mode="eval").body
        expected = self.key(expression)
        matches: list[tuple[ast.AST, str]] = []
        for node in ast.walk(self._scope(scope)):
            for field, value in ast.iter_fields(node):
                if type(value) is type(expression) and self.key(value) == expected:
                    matches.append((node, field))
        if len(matches) != 1:
            raise _UnrecognizedPresentation
        node, field = matches[0]
        setattr(node, field, ast.parse(old, mode="eval").body)

    def warning_literal(self) -> None:
        matches = [
            node for node in self.tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "_PRESENTATION_WARNING"
        ]
        if len(matches) != 1 or not isinstance(matches[0].value, ast.Constant):
            raise _UnrecognizedPresentation
        position = self.tree.body.index(matches[0])
        if not position or self.key(self.tree.body[position - 1]) != self.key(
            ast.parse("_DIAGNOSTICS_WARNED = False").body[0],
        ):
            raise _UnrecognizedPresentation
        value = matches[0].value.value
        if not (
            isinstance(value, str) and value.startswith("WARNING: ") and value.endswith("\n")
            and len(value) <= 144 and all(" " <= char <= "~" for char in value[:-1])
        ):
            raise _UnrecognizedPresentation
        self.tree.body.remove(matches[0])


def _keywords(code: str) -> list[ast.AST]:
    call = ast.parse(f"f({code})", mode="eval").body
    assert isinstance(call, ast.Call)
    return list(call.keywords)


def snapshot_guardian_projection(
    tree: ast.Module, key: Callable[[ast.AST], str],
) -> ast.Module | None:
    """Reduce only the verified input selection to the already pinned actor."""
    projection = _Projection(tree, key)
    try:
        spawn = """
try:
    process = subprocess.Popen(
        [sys.executable, "-I", *entry, "--owner-fd", str(owner_read), "--", *argv],
        pass_fds=(owner_read,) if construction_fd is None else (owner_read, construction_fd),
        start_new_session=True, **options,
    )
except OSError as error:
    raise ChildLaunchError(f"Installer child could not start: {error}") from error
"""
        projection.statements(
            "run_owned", """
held = globals().get("_retained_guardian_sources")
entry = ("-c", held["_installer_process.py"]) if held is not None else (str(Path(__file__).resolve()),)
""" + spawn, spawn.replace("*entry", "str(Path(__file__).resolve())"),
        )
        projection.statements("_guardian_packet", """
held = globals().get("_retained_guardian_sources")
sources = {name: held[name] for name in members if not name.startswith("_construction_procutil/")} if held is not None else {}
for name in (name for name in members if name not in sources):
    with paths[name].open("rb") as incoming:
        sources[name] = incoming.read(_GUARDIAN_SOURCE_LIMIT + 1)
""", """
sources = {}
for name, path in paths.items():
    with path.open("rb") as incoming:
        sources[name] = incoming.read(_GUARDIAN_SOURCE_LIMIT + 1)
""")
    except _UnrecognizedPresentation:
        return None
    return projection.tree


def _caller(projection: _Projection) -> None:
    scope = "_retained_windows"
    projection.statements(
        scope, "reader, writer = os.pipe()\nactivity = None\nprocess = None",
        "reader, writer = os.pipe()\nprocess = None",
    )
    projection.statements(scope, """
if streaming:
    activity = import_module(cast(ModuleType, procutil).__name__ + ".streaming").WindowsOutputActivity()
handles = [handle] if activity is None else [handle, activity.handle]
startup.lpAttributeList = {"handle_list": handles}
""", 'startup.lpAttributeList = {"handle_list": [handle]}\n')
    release_owner = "cast(Any, os).set_handle_inheritable(handle, False)"
    projection.statements(scope, """
if activity is not None:
    cast(Any, os).set_handle_inheritable(activity.handle, True)
""", owner=lambda node: isinstance(node, ast.Try) and bool(node.finalbody)
       and projection.key(node.finalbody[0]) == projection.key(ast.parse(release_owner).body[0]), first=True)
    projection.statements(scope, f"""
{release_owner}
if activity is not None:
    cast(Any, os).set_handle_inheritable(activity.handle, False)
""", release_owner, arm="finalbody")
    sequence = ast.parse(
        '[str(root), *(["--activity-handle", str(activity.handle)] if activity is not None else []), "--runtime-version"]',
        mode="eval",
    ).body
    assert isinstance(sequence, ast.List)
    projection._splice(scope, "elts", list(sequence.elts), [sequence.elts[0], sequence.elts[-1]])
    projection.keyword(scope, "presentation_best_effort=True", "presentation_best_effort=diagnostics_path is not None")
    prior = "deadline=execution_deadline, wait_for_eof=False"
    projection.keyword(scope, prior + ", activity_observer=activity.observe if activity is not None else None", prior)
    projection.statements(scope, "_diagnostics_warning(cast(ModuleType, procutil))", "_diagnostics_warning()")
    launch_check = """\
if outcome["launch_error"] is not None:
    raise ChildLaunchError(f"Installer child could not start: {outcome['launch_error']}")
"""
    projection.statements(
        scope, launch_check + 'stderr = outcome["stderr"] if capture is None else '
        'capture.with_presentation_notice(outcome["stderr"], _PRESENTATION_WARNING)', launch_check,
    )
    projection.keyword(
        scope, 'output=outcome["stdout"], stderr=stderr', 'output=outcome["stdout"], stderr=outcome["stderr"]',
    )
    projection.expression(
        scope, 'subprocess.CompletedProcess(argv, outcome["returncode"], outcome["stdout"], stderr)',
        'subprocess.CompletedProcess(argv, outcome["returncode"], outcome["stdout"], outcome["stderr"])',
    )
    close_reader = "if reader >= 0:\n    os.close(reader)\n"
    projection.statements(scope, "if activity is not None:\n    activity.close()\n" + close_reader, close_reader, arm="finalbody")


def _diagnostics(projection: _Projection) -> None:
    projection.statements("", "from importlib import import_module\nimport json", "from importlib import import_module\nimport io\nimport json")
    projection.statements("", "from pathlib import Path\nfrom types import ModuleType", "from pathlib import Path\nimport threading\nfrom types import ModuleType")
    projection.statements("", """
def _diagnostics_warning(procutil: ModuleType) -> None:
    global _DIAGNOSTICS_WARNED
    os.environ["COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING"] = "1"
    if _DIAGNOSTICS_WARNED:
        return
    _DIAGNOSTICS_WARNED = True
    import_module(procutil.__name__ + ".streaming").bounded_stderr_notice(
        "WARNING: installer diagnostics unavailable; continuing with missing diagnostics.\\n",
    )
""", """
def _diagnostics_warning() -> None:
    global _DIAGNOSTICS_WARNED
    os.environ["COPILOT_EXTENSIONS_DIAGNOSTICS_MISSING"] = "1"
    if _DIAGNOSTICS_WARNED:
        return
    _DIAGNOSTICS_WARNED = True
    sink = sys.stderr
    message = "WARNING: installer diagnostics unavailable; continuing with missing diagnostics.\\n"
    if isinstance(sink, io.StringIO) or (
        isinstance(sink, io.TextIOWrapper) and isinstance(sink.buffer, io.BytesIO)
    ):
        try:
            sink.write(message)
        except (OSError, ValueError):
            pass
        return

    def notify() -> None:
        descriptor = None
        try:
            descriptor = os.dup(sink.fileno())
            os.write(descriptor, message.encode("ascii"))
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            if descriptor is not None:
                os.close(descriptor)

    try:
        thread = threading.Thread(target=notify, name="installer-guardian-notice", daemon=True)
        thread.start()
        thread.join(.05)
    except RuntimeError:
        pass
""")
    projection.statements("", """
@contextmanager
def _diagnostic_capture(path: Path | None, procutil: ModuleType) -> Iterator[tuple[dict[str, BinaryIO], Callable[[], None]]]:
    def fallback() -> None:
        _diagnostics_warning(procutil)

    if path is None:
        yield {}, fallback
        return
    try:
        diagnostics = _load_resource("installer_guardian_diagnostics", path)
    except Exception:
        fallback()
        yield {}, fallback
        return
    with diagnostics.capture() as destinations:
        yield destinations, diagnostics.warn
""", """
@contextmanager
def _diagnostic_capture(path: Path | None) -> Iterator[tuple[dict[str, BinaryIO], Callable[[], None]]]:
    if path is None:
        yield {}, _diagnostics_warning
        return
    try:
        diagnostics = _load_resource("installer_guardian_diagnostics", path)
    except Exception:
        _diagnostics_warning()
        yield {}, _diagnostics_warning
        return
    with diagnostics.capture() as destinations:
        yield destinations, diagnostics.warn
""")


def _guardian(projection: _Projection) -> None:
    scope = "_supervise_windows"
    projection.argument(
        scope, '_diagnostic_capture(getattr(args, "diagnostics_path", None), procutil)',
        '_diagnostic_capture(getattr(args, "diagnostics_path", None))',
    )
    projection.statements(scope, """
kernel.CloseHandle(args.owner_handle)
if (handle := getattr(args, "activity_handle", None)) is not None:
    kernel.CloseHandle(handle)
""", "kernel.CloseHandle(args.owner_handle)", arm="finalbody")
    scope = "_run_guardian_child"
    projection.statements(scope, """
handle = getattr(args, "activity_handle", None)
activity = None if handle is None else import_module(procutil.__name__ + ".streaming").WindowsOutputActivity(handle)
reported = 0.0
""", owner=lambda node: isinstance(node, ast.If)
       and projection.key(node.test) == projection.key(ast.parse("streaming or archive_fds", mode="eval").body), first=True)
    disconnect = 'if disconnected():\n    raise _OwnerDisconnected("installer caller exited during child execution")\n'
    projection.statements(scope, "nonlocal reported\n" + disconnect + """
if activity is not None and (progress := capture.raw_output_progress()) > reported:
    activity.notify()
    reported = progress
""", disconnect, owner=lambda node: isinstance(node, ast.FunctionDef) and node.name == "observe_owner", first=True)
    projection.keyword(
        scope, "presentation_best_effort=True",
        'presentation_best_effort=getattr(args, "diagnostics_path", None) is not None',
    )
    projection.statements(scope, """
return {
    "returncode": process.returncode, "stdout": stdout, "timed_out": timed_out, "launch_error": None,
    "stderr": stderr if capture is None else capture.with_presentation_notice(stderr, _PRESENTATION_WARNING),
}
""", """
return {
    "returncode": process.returncode, "stdout": stdout,
    "stderr": stderr, "timed_out": timed_out, "launch_error": None,
}
""")
    owner_arg = 'ownership.add_argument("--owner-handle", type=int)\n'
    root_arg = 'parser.add_argument("--runtime-root")\n'
    projection.statements("", owner_arg + 'parser.add_argument("--activity-handle", type=int)\n' + root_arg, owner_arg + root_arg)


def legacy_guardian_projection(
    tree: ast.Module, key: Callable[[ast.AST], str],
) -> ast.Module | None:
    """Undo only a verified presentation extension, for comparison with the admitted actor."""
    projection = _Projection(tree, key)
    try:
        projection.warning_literal()
        _caller(projection)
        _diagnostics(projection)
        _guardian(projection)
    except _UnrecognizedPresentation:
        return None
    return projection.tree
