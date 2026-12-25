"""Static lifecycle-receiver rules over synthetic application sources.

The real-tree scan is ``tools/check-lifecycle-receivers.py`` in the source guards; these units
prove its allowlist: each supported shape is received, the declared-without-receiver shape of
the earlier Chat, Index and PR service gaps fails, and every other shape fails closed.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from lifecycle_receivers import ENGINE, check, implicit_arguments  # noqa: E402

_GAP = (
    "import argparse\n"
    "def main(argv=None):\n"
    "    parser = argparse.ArgumentParser()\n"
    "    parser.add_argument('--config', required=True)\n"
    "    parser.parse_args(argv)\n"
)
_RECEIVER = "def main(argv):\n    return argv[1] == '__source-start'\n"
_SOURCE = "plugins/agent-example/src/agent_example"
_LABEL = "plugins/agent-example: agent-example"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(
    root: Path, name: str, modules: dict[str, str], *, entry: str = "main",
    start: tuple[str, ...] = ("__source-start",), setup: tuple[str, ...] = (),
    remove: str | None = None, dependencies: tuple[str, ...] = (), declared: bool = True,
) -> None:
    source = root / "plugins" / name
    package = name.replace("-", "_")
    if declared:
        _write(source / "application-source.json", json.dumps({
            "schema": "copilot-extensions.application-source", "version": 1, "name": name,
        }))
    lines = [
        "[project]", f'name = "{name}"', 'version = "1.0.0"', f"dependencies = {json.dumps(list(dependencies))}",
        "[project.scripts]", f'{name} = "{package}.__main__:{entry}"',
        "[tool.setuptools.packages.find]", 'where = ["src"]',
    ]
    if declared:
        lines += [
            "[tool.copilot-extensions.application]",
            f"setup = {json.dumps(list(setup))}", f"start = {json.dumps(list(start))}",
            *([f'remove = "{remove}"'] if remove else []),
        ]
    _write(source / "pyproject.toml", "\n".join(lines) + "\n")
    _write(source / "src" / package / "__init__.py", "")
    for module, text in modules.items():
        _write(source / "src" / package / f"{module}.py", text)


def _unsupported(location: str) -> str:
    return f"unsupported lifecycle-receiver registration shape at {location}; use a supported form"


def test_the_engine_passes_fixed_arguments_only_to_the_manager_install() -> None:
    engine = (ROOT / ENGINE).read_text(encoding="utf-8")
    assert implicit_arguments(engine) == {"worktree-manager": [("self-install", "--apply")]}


@pytest.mark.parametrize("main", [
    "def main(argv):\n    if argv[1:] == ['__source-start']:\n        return 0\n",
    "def main(argv):\n    return '__source-start' != argv[1]\n",
    "def main(argv):\n    if argv[1] in ('__source-setup', '__source-start'):\n        return 0\n",
    "def main(argv):\n    return argv[1] not in {'__source-start'}\n",
    "def main(argv):\n    return '__source-start' in argv\n",
    "def main(sub):\n    sub.add_parser('__source-start')\n",
    "def main(sub):\n    for command in ('__source-setup', '__source-start'):\n"
    "        sub.add_parser(command, help='internal').set_defaults(func=print)\n",
], ids=[
    "equal-list", "reversed-not-equal", "membership", "not-in-set", "literal-in-value", "subcommand",
    "registered-loop",
])
def test_a_supported_receiver_shape_is_received(tmp_path: Path, main: str) -> None:
    _project(tmp_path, "agent-example", {"__main__": main})
    found, failures = check(tmp_path, engine="")
    assert [application.name for application in found] == ["agent-example"]
    assert failures == []


@pytest.mark.parametrize("modules", [
    {"__main__": "from .hosting import start\ndef main():\n    return start\n"},
    {"__main__": "from agent_example.hosting import start\ndef main():\n    return start\n"},
    {"__main__": "import agent_example.hosting\ndef main():\n    return agent_example.hosting.start\n"},
    {"__main__": "def main():\n    from .hosting import start\n    return start\n"},
    {"__main__": "def main():\n    pass\n", "__init__": "def start(argv):\n    return argv[1] == '__source-start'\n"},
], ids=["relative-from", "absolute-from", "import", "lazy-import", "parent-package"])
def test_a_receiver_in_a_reached_module_is_received(tmp_path: Path, modules: dict[str, str]) -> None:
    hosting = {"hosting": "def start(argv):\n    return argv[1] == '__source-start'\n"}
    _project(tmp_path, "agent-example", {**hosting, **modules})
    assert check(tmp_path, engine="")[1] == []


@pytest.mark.parametrize("declared", [True, False], ids=["dependency", "undeclared-dependency"])
def test_a_lazily_imported_first_party_dependency_can_receive(tmp_path: Path, declared: bool) -> None:
    _project(tmp_path, "agent-dep", {
        "__main__": "def main():\n    pass\n",
        "cli": "def run(argv):\n    if argv[1] == '__source-start':\n        return 0\n",
    }, declared=False)
    _project(tmp_path, "agent-example", {
        "__main__": "def main():\n    from agent_dep.cli import run\n    return run([])\n",
    }, dependencies=("agent-dep>=1",) if declared else ())
    found, failures = check(tmp_path, engine="")
    assert [application.name for application in found] == ["agent-example"]
    assert bool(failures) is not declared


@pytest.mark.parametrize("modules", [
    {"__main__": _GAP},
    {"__main__": _GAP, "hosting": "def start(argv):\n    return argv[1] in ('__source-setup', '__source-start')\n"},
], ids=["declared-without-receiver", "receiver-in-an-unreached-module"])
def test_a_declared_argument_without_a_receiver_fails(tmp_path: Path, modules: dict[str, str]) -> None:
    _project(tmp_path, "agent-example", modules, setup=("__source-setup",))
    _, failures = check(tmp_path, engine="")
    assert failures == [
        f"{_LABEL} declares lifecycle argument {argument!r} for command 'agent-example', but no module "
        "reachable from 'agent_example.__main__' receives it"
        for argument in ("__source-setup", "__source-start")
    ]


@pytest.mark.parametrize(("modules", "line"), [
    ({"__main__": "import subprocess\ndef main():\n    subprocess.run(['agent-example', '__source-start'])\n"}, 3),
    ({"__main__": "def main(parser):\n    parser.add_argument('step', choices=['__source-start'])\n"}, 2),
    ({"__main__": "HANDLERS = {'__source-start': print}\ndef main(argv):\n    return HANDLERS[argv[1]]()\n"}, 1),
    ({"__main__": "def main(argv):\n    match argv[1]:\n        case '__source-start':\n            return 0\n"}, 3),
    ({"__main__": "def main(sub):\n    for command, text in (('__source-start', 'start'),):\n"
                  "        sub.add_parser(command, help=text)\n"}, 2),
    ({"__main__": "def main(sub):\n    for step in ('__source-start',):\n        sub.add_parser(step)\n"
                  "        step = 'other'\n"}, 2),
    ({"__main__": "import sys\ndef main():\n    pass\nif __name__ == '__main__':\n"
                  "    assert sys.argv[1] == '__source-start'\n"}, 5),
    ({"__main__": "def main(argv):\n    if __name__ != '__main__':\n        return 0\n"
                  "    return argv[1] == '__source-start'\n"}, 4),
    ({"__main__": "from . import hosting\ndef main():\n    return hosting\n",
      "hosting": "def start(argv):\n    return argv[1] == '__source-start'\n"}, 1),
    ({"__main__": "import importlib\ndef main():\n    return importlib.import_module('agent_example.hosting')\n",
      "hosting": "def start(argv):\n    return argv[1] == '__source-start'\n"}, 3),
], ids=[
    "sent-to-a-child", "choices", "dispatch-table", "match-case", "unpacked-loop", "rebound-loop-target",
    "script-only-guard", "function-with-a-script-guard", "child-module-from-import", "dynamic-import",
])
def test_an_unsupported_receiver_shape_fails_closed(
    tmp_path: Path, modules: dict[str, str], line: int,
) -> None:
    _project(tmp_path, "agent-example", modules)
    assert check(tmp_path, engine="")[1] == [
        f"{_LABEL} declares lifecycle argument '__source-start' for command 'agent-example', but no supported "
        "receiver is reachable from 'agent_example.__main__': " + _unsupported(f"{_SOURCE}/__main__.py:{line}")
    ]


def test_engine_fixed_arguments_need_their_own_receivers(tmp_path: Path) -> None:
    engine = (
        "def install(record):\n"
        "    if record['name'] == 'agent-example':\n"
        "        _run(record, ['self-install', '--apply'])\n"
    )
    receiver = "def main(argv):\n    if argv[1] == 'self-install' and '--apply' in argv:\n        return 0\n"
    _project(tmp_path, "agent-example", {"__main__": receiver}, start=())
    assert check(tmp_path, engine=engine)[1] == []
    _project(tmp_path, "agent-example", {"__main__": "def main(argv):\n    return 0\n"}, start=())
    assert [failure.split("argument ")[1].split(" ")[0] for failure in check(tmp_path, engine=engine)[1]] == [
        "'self-install'", "'--apply'",
    ]


@pytest.mark.parametrize(("modules", "remove"), [
    ({"__main__": "from .impl import main\n", "impl": _RECEIVER}, None),
    ({"__main__": "from agent_example.impl import main\n", "impl": "from .core import main\n", "core": _RECEIVER},
     None),
    ({"__main__": _RECEIVER, "removal": "def main():\n    pass\n"}, "agent_example.removal:main"),
], ids=["re-exported-entry", "re-exported-twice", "removal-callback"])
def test_a_supported_callback_resolves_to_its_definition(
    tmp_path: Path, modules: dict[str, str], remove: str | None,
) -> None:
    _project(tmp_path, "agent-example", modules, remove=remove)
    assert check(tmp_path, engine="")[1] == []


@pytest.mark.parametrize(("entry", "modules", "remove", "message"), [
    ("absent", {"__main__": _RECEIVER}, None,
     "command 'agent-example' entry 'agent_example.__main__:absent': 'agent_example.__main__' does not define "
     "'absent'"),
    ("main", {"__main__": "from .impl import main\n", "impl": ""}, None,
     "command 'agent-example' entry 'agent_example.__main__:main': 'agent_example.impl' does not define 'main'"),
    ("main", {"__main__": _RECEIVER}, "agent_example.removal:main",
     "removal callback 'agent_example.removal:main': module 'agent_example.removal' is not in the "
     "application's first-party source"),
    ("main", {"__main__": _RECEIVER}, "agent_example.__main__:remove",
     "removal callback 'agent_example.__main__:remove': 'agent_example.__main__' does not define 'remove'"),
], ids=["missing-entry", "missing-re-exported-entry", "missing-removal-module", "missing-removal-callable"])
def test_a_missing_callback_fails(
    tmp_path: Path, entry: str, modules: dict[str, str], remove: str | None, message: str,
) -> None:
    _project(tmp_path, "agent-example", modules, entry=entry, remove=remove)
    assert check(tmp_path, engine="")[1] == [f"{_LABEL} {message}"]


@pytest.mark.parametrize(("main", "line"), [
    ("import sys\nif sys.platform:\n    def main(argv):\n        return argv[1] == '__source-start'\n", 3),
    (_RECEIVER + "def wrap(function):\n    return function\nmain = wrap(main)\n", 5),
    (_RECEIVER + "del main\n", 3),
    (_RECEIVER + "def reset():\n    global main\n    main = None\n", 4),
    ("main = print\n", 1),
    ("def wrap(function):\n    return function\n@wrap\n" + _RECEIVER, 4),
    ("from .impl import *\n" + _RECEIVER, 1),
    ("async def main(argv):\n    return argv[1] == '__source-start'\n", 1),
    ("from .__main__ import main\n", 1),
], ids=[
    "conditional-def", "wrapped", "deleted", "global-rebinding", "assignment", "decorated", "star-import",
    "async-def", "re-export-cycle",
])
def test_an_unsupported_entry_binding_fails_closed(tmp_path: Path, main: str, line: int) -> None:
    _project(tmp_path, "agent-example", {"__main__": main})
    failures = check(tmp_path, engine="")[1]
    assert len(failures) == 1
    assert failures[0].startswith(f"{_LABEL} command 'agent-example' entry 'agent_example.__main__:main': ")
    assert failures[0].endswith(_unsupported(f"{_SOURCE}/__main__.py:{line}"))


@pytest.mark.parametrize(("modules", "remove", "location"), [
    ({"__init__": "def hooks():\n    pass\n", "hooks": ""}, "agent_example:hooks", f"{_SOURCE}/hooks.py:1"),
    ({}, "agent_example.__main__:Hooks.remove", "plugins/agent-example/pyproject.toml:12"),
], ids=["shadowed-by-a-child-module", "dotted-attribute"])
def test_an_unsupported_removal_reference_fails_closed(
    tmp_path: Path, modules: dict[str, str], remove: str, location: str,
) -> None:
    _project(tmp_path, "agent-example", {"__main__": _RECEIVER, **modules}, remove=remove)
    failures = check(tmp_path, engine="")[1]
    assert len(failures) == 1
    assert failures[0].startswith(f"{_LABEL} removal callback {remove!r}: ")
    assert failures[0].endswith(_unsupported(location))


def test_an_unreadable_declaration_is_reported_not_skipped(tmp_path: Path) -> None:
    _project(tmp_path, "agent-example", {"__main__": "def main():\n    pass\n"})
    pyproject = tmp_path / "plugins/agent-example/pyproject.toml"
    pyproject.write_text(pyproject.read_text(encoding="utf-8").replace('start = ["__source-start"]', "start = 1"),
                         encoding="utf-8")
    found, failures = check(tmp_path, engine="")
    assert found == []
    assert failures == [
        "plugins/agent-example: cannot read application 'agent-example' lifecycle declaration: "
        "application declaration requires setup and start argument lists"
    ]
