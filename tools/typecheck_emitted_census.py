"""Static census of Python launches and writes in Harness emitted programs.

The Harness emitted-input declaration names producers but pins no digests, so
these checks refuse the ways an emitted program or executable asset could run
Python the checker never sees. Each returns a refusal message, or None.
"""
from __future__ import annotations

import ast
import re


# Windows resolves executable names case-insensitively, so every spelling counts.
_ASSET_PYTHON = re.compile(
    r"(?<![.\w-])py(?:thon[0-9.]*)?(?:\.exe)?\b|\bsys\.executable\b|<<-?\s*['\"]?PY\b", re.IGNORECASE,
)
# A standalone or attached short-option cluster ending in c: -c, -cCODE, -Ic, "-c".
_DASH_C = re.compile(r"(?<!\S)['\"]?-[A-Za-z]*c")
_DISCOVERY = re.compile(r"\b(?:command\s+-v|which|Get-Command)\s+\S+", re.IGNORECASE)
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*['\"]?[A-Za-z_]")
_PYTHON_SUFFIXES = (".py", ".pyw", ".pyc", ".pth")
_OPEN_MODULES = {"io", "codecs", "builtins"}
_COPY_CALLS = {
    ("shutil", "copy"), ("shutil", "copy2"), ("shutil", "copyfile"), ("shutil", "move"),
    ("os", "rename"), ("os", "replace"), ("os", "link"), ("os", "symlink"),
}
_PATH_TYPES = {"Path", "PurePath", "PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath"}
_SHELL_CALLS = {"system", "popen", "execv", "execve", "execl", "execle", "execlp", "execvp", "execvpe",
                "spawnv", "spawnve", "spawnl", "spawnle", "posix_spawn", "posix_spawnp", "startfile"}
_UNKNOWN_TARGET = ast.Constant(value=None)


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


def asset_launch_refusal(asset: str, content: bytes, heredoc: tuple[int, int] | None) -> str | None:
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
            return f"{asset}:{number}: undeclared Python launch in an executable asset"
    if heredoc is not None:
        lines = content.decode("utf-8", errors="replace").splitlines()
        starts = [n for n, line in enumerate(lines, 1) if _HEREDOC.search(line) and not launch < n <= end]
        if starts != [launch]:
            return f"{asset}: the declared Python asset may contain only its declared heredoc"
    return None


def _argument(node: ast.Call, index: int, *names: str) -> ast.expr | None:
    if len(node.args) > index:
        return node.args[index]
    return next((k.value for k in node.keywords if k.arg in names), None)


def _owner(func: ast.expr) -> str | None:
    return func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else None


def _writes(mode: ast.expr | None) -> bool:
    if mode is None:
        return False
    return not (isinstance(mode, ast.Constant) and isinstance(mode.value, str) and not set(mode.value) & set("wax+"))


def write_target(node: ast.Call, *, links: bool = False) -> ast.expr | None:
    """Return the path a file-writing call writes, or None for any other call.

    ``links`` adds copy, move and link destinations, which emitted programs may
    not use to create code; a write whose path is not an argument is unknown.
    """
    func, owner = node.func, _owner(node.func)
    if (isinstance(func, ast.Name) and func.id == "open") or (
        isinstance(func, ast.Attribute) and func.attr == "open" and owner in _OPEN_MODULES
    ):
        if not _writes(_argument(node, 1, "mode")):
            return None
        return _argument(node, 0, "file", "filename") or _UNKNOWN_TARGET
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr == "open" and owner == "os":
        return _argument(node, 0, "path") or _UNKNOWN_TARGET
    if func.attr == "open":
        return func.value if _writes(_argument(node, 0, "mode")) else None
    if func.attr in {"write_text", "write_bytes"}:
        return func.value
    if not links:
        return None
    if (owner, func.attr) in _COPY_CALLS:
        return _argument(node, 1, "dst") or _UNKNOWN_TARGET
    if func.attr in {"symlink_to", "hardlink_to"}:
        return func.value
    if func.attr in {"rename", "replace"} and len(node.args) == 1 and not node.keywords:
        return node.args[0]
    return None


def _path_constructor(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id in _PATH_TYPES
    return isinstance(func, ast.Attribute) and (
        (func.attr in _PATH_TYPES and _owner(func) == "pathlib")
        or (func.attr == "join" and ast.unparse(func.value) == "os.path")
    )


def _written_name(target: ast.expr) -> str | None:
    """The literal final component of a written path, or None when it is computed.

    Only path joins (``/``), path constructors and ``os.path.join`` are followed;
    any other expression could compute a Python file name.
    """
    while True:
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            return target.value
        if isinstance(target, ast.BinOp) and isinstance(target.op, ast.Div):
            target = target.right
        elif isinstance(target, ast.Call) and _path_constructor(target.func) and target.args and not target.keywords:
            target = target.args[-1]
        elif isinstance(target, ast.JoinedStr) and target.values:
            last = target.values[-1]
            # Only a literal suffix ("{name}.pid") fixes the file type.
            if isinstance(last, ast.Constant) and isinstance(last.value, str) and "." in last.value:
                return last.value
            return None
        else:
            return None


def emitted_program_refusal(tree: ast.Module, *, leaf: bool) -> str | None:
    """Refuse code an emitted program could run or write past the checker.

    Python may run only as a declared ``sys.executable -c`` child; nothing may
    execute strings, import by path, start a shell or name an interpreter; and a
    write must target a literal non-Python file name (a leaf may not write).
    """
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and ast.unparse(node) == "sys.executable":
            launch = parents.get(node)
            if not (
                isinstance(launch, (ast.List, ast.Tuple)) and launch.elts[0] is node and len(launch.elts) > 1
                and isinstance(launch.elts[1], ast.Constant) and launch.elts[1].value == "-c"
            ):
                return "Unknown Python launch in an emitted Python program"
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _ASSET_PYTHON.search(node.value):
            holder = parents.get(node)
            elements = holder.elts if isinstance(holder, (ast.List, ast.Tuple)) else []
            offset = next((i for i, item in enumerate(elements) if item is node), 0)
            previous = elements[offset - 1] if offset else None
            body = isinstance(previous, ast.Constant) and previous.value == "-c"
            argument = bool(elements) or (isinstance(holder, ast.Call) and holder.args[:1] == [node])
            if argument and not body:
                return "Unknown Python launch in an emitted Python program"
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        root = func
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(func, ast.Name) and func.id in {"exec", "eval", "compile", "__import__"}:
            return "Unsupported dynamic code in an emitted Python program"
        if isinstance(root, ast.Name) and root.id in {"runpy", "importlib"} and ast.unparse(node) != "runpy.run_path(sys.argv[1])":
            return "Unsupported dynamic code in an emitted Python program"
        if (isinstance(func, ast.Attribute) and _owner(func) == "os" and func.attr in _SHELL_CALLS) or any(
            k.arg == "shell" and not (isinstance(k.value, ast.Constant) and k.value.value is False) for k in node.keywords
        ):
            return "Unknown Python launch in an emitted Python program"
        target = write_target(node, links=True)
        if target is None:
            continue
        if leaf:
            return "Unsupported deeper nested Python producer"
        name = _written_name(target)
        if name is None or name.lower().endswith(_PYTHON_SUFFIXES):
            return "Emitted Python program writes a Python file or a computed path"
    return None
