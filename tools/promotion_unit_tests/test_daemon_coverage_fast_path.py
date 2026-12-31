"""Focused equivalence contracts for the daemon-coverage scanner fast path."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

SPEC = importlib.util.spec_from_file_location(
    "promotion_daemon_coverage_guard",
    Path(__file__).resolve().parents[1] / "check-daemon-coverage.py",
)
assert SPEC is not None and SPEC.loader is not None
GUARD: Any = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)


def _write_repo(
    root: Path,
    files: dict[str, str],
    *,
    sites: dict[str, dict[str, int]] | None = None,
    entrypoints: dict[str, str] | None = None,
) -> None:
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    tools = root / "tools"
    tools.mkdir(exist_ok=True)
    census = {
        "schema": 1,
        "prefixes": {"s": "services/example/src"},
        "sites": sites or {},
        "entrypoints": entrypoints or {},
        "context_required": list(entrypoints or {}),
    }
    (tools / "daemon-coverage.json").write_text(json.dumps(census), encoding="utf-8")


def test_unmatched_ascii_file_skips_ast_parse_but_still_rejects_syntax_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repo(tmp_path, {
        "services/example/src/plain.py": "def helper(x: int) -> int:\n    return x + 1\n",
    })
    parsed: list[str] = []
    original_parse = ast.parse

    def record_parse(source: str | bytes, filename: str = "<unknown>", *args: Any, **kwargs: Any) -> Any:
        parsed.append(filename)
        return original_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(GUARD.ast, "parse", record_parse)
    assert GUARD.verify(tmp_path) == []
    assert parsed == []

    (tmp_path / "services/example/src/plain.py").write_text("def broken(:\n", encoding="utf-8")
    problems = GUARD.verify(tmp_path)
    assert any("cannot verify source" in problem for problem in problems)
    assert parsed == []


@pytest.mark.parametrize("body,expected_api", [
    ("import subprocess\ndef go(argv):\n    getattr(subprocess, '\\x50open')(argv)\n", "Popen"),
    ("import subprocess\ndef go(argv):\n    getattr(subprocess, 'Po' 'pen')(argv)\n", "Popen"),
    ("def go(argv):\n    \uff30\uff4f\uff50\uff45\uff4e(argv)\n", "Popen"),
    ("def go(argv):\n    if False:\n        Popen(argv)\n", "Popen"),
    (
        "import subprocess\ndef go(argv):\n    second(argv)\nsecond = first\nfirst = subprocess.Popen\n",
        "Popen",
    ),
], ids=["escaped-getattr", "concat-getattr", "nfkc-non-ascii", "dead-branch", "chained-alias"])
def test_fast_path_preserves_obfuscated_non_ascii_dead_branch_and_chained_aliases(
    tmp_path: Path, body: str, expected_api: str,
) -> None:
    _write_repo(tmp_path, {"services/example/src/service.py": body})
    problems = GUARD.verify(tmp_path)
    assert any(f"::go::{expected_api}: unclassified" in problem for problem in problems)


def test_only_declared_entrypoint_files_retain_function_asts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repo(
        tmp_path,
        {
            "services/example/src/entry.py": (
                "from agent_procutil.daemon_instances import daemon_entrypoint\n"
                "@daemon_entrypoint('svc', source=__file__)\n"
                "def serve() -> None:\n    pass\n"
            ),
            "services/example/src/other.py": "def helper(argv):\n    return Popen(argv)\n",
        },
        sites={"caller-contained": {"s:other.py::helper::Popen": 1}},
        entrypoints={"s:entry.py::serve": "svc"},
    )
    collect_flags: dict[str, bool] = {}
    original = GUARD.python_sites

    def spy(text: str, filename: str, *, finite: bool = False, collect_functions: bool = True) -> Any:
        collect_flags[filename] = collect_functions
        return original(text, filename, finite=finite, collect_functions=collect_functions)

    monkeypatch.setattr(GUARD, "python_sites", spy)
    assert GUARD.verify(tmp_path) == []
    assert collect_flags == {
        "services/example/src/entry.py": True,
        "services/example/src/other.py": False,
    }


def test_competing_and_cyclic_alias_assignments_terminate_and_classify(
    tmp_path: Path,
) -> None:
    _write_repo(tmp_path, {
        "services/example/src/service.py": (
            "import os, subprocess\n"
            "launch = subprocess.Popen\n"
            "launch = os.fork\n"
            "first = subprocess.Popen\n"
            "second = os.fork\n"
            "first = second\n"
            "second = first\n"
            "def go(argv):\n"
            "    launch(argv)\n"
            "    first(argv)\n"
        ),
    })
    problems = GUARD.verify(tmp_path)
    assert any("::go::fork: unclassified" in problem for problem in problems)


def test_reused_local_alias_names_across_functions_stay_scoped_and_terminate(
    tmp_path: Path,
) -> None:
    _write_repo(tmp_path, {
        "services/example/src/service.py": (
            "import os, subprocess\n"
            "def first(argv):\n"
            "    launch = subprocess.Popen\n"
            "    return launch(argv)\n"
            "def second():\n"
            "    launch = os.fork\n"
            "    return launch()\n"
        ),
    })
    problems = GUARD.verify(tmp_path)
    assert any("::first::Popen: unclassified" in problem for problem in problems)
    assert any("::second::fork: unclassified" in problem for problem in problems)


@pytest.mark.parametrize("body,expected_site", [
    (
        "import subprocess\n"
        "def configure():\n"
        "    global launch\n"
        "    launch = subprocess.Popen\n"
        "def go(argv):\n"
        "    return launch(argv)\n",
        "::go::Popen: unclassified",
    ),
    (
        "def configure():\n"
        "    global launch\n"
        "    from subprocess import Popen as launch\n"
        "def go(argv):\n"
        "    return launch(argv)\n",
        "::go::Popen: unclassified",
    ),
    (
        "import subprocess\n"
        "def outer(argv):\n"
        "    launch = None\n"
        "    def bind():\n"
        "        nonlocal launch\n"
        "        launch = subprocess.Popen\n"
        "    bind()\n"
        "    return launch(argv)\n",
        "::outer::Popen: unclassified",
    ),
    (
        "def outer(argv):\n"
        "    launch = None\n"
        "    class Helper:\n"
        "        def bind(self):\n"
        "            nonlocal launch\n"
        "            from subprocess import Popen as launch\n"
        "    def runner():\n"
        "        return launch(argv)\n",
        "::outer.runner::Popen: unclassified",
    ),
    (
        "import subprocess\n"
        "def outer(argv):\n"
        "    def launch(cmd):\n"
        "        return cmd\n"
        "    def middle():\n"
        "        def bind():\n"
        "            nonlocal launch\n"
        "            launch = subprocess.Popen\n"
        "        bind()\n"
        "    middle()\n"
        "    return launch(argv)\n",
        "::outer::Popen: unclassified",
    ),
    (
        "import subprocess\n"
        "def outer(argv, ctx):\n"
        "    with ctx() as launch:\n"
        "        def middle():\n"
        "            def bind():\n"
        "                nonlocal launch\n"
        "                launch = subprocess.Popen\n"
        "            bind()\n"
        "        middle()\n"
        "        return launch(argv)\n",
        "::outer::Popen: unclassified",
    ),
], ids=[
    "global-assign", "global-import", "nonlocal-assign",
    "nonlocal-import-through-class", "nonlocal-def-intervening-scope",
    "nonlocal-with-intervening-scope",
])
def test_global_and_nonlocal_alias_bindings_propagate_to_declared_scope(
    tmp_path: Path, body: str, expected_site: str,
) -> None:
    _write_repo(tmp_path, {"services/example/src/service.py": body})
    problems = GUARD.verify(tmp_path)
    assert any(expected_site in problem for problem in problems)


def test_method_free_name_lookup_skips_enclosing_class_namespace_but_class_body_keeps_its_own(
    tmp_path: Path,
) -> None:
    _write_repo(tmp_path, {
        "services/example/src/service.py": (
            "import asyncio, subprocess\n"
            "launch = subprocess.Popen\n"
            "class Server:\n"
            "    launch = asyncio.start_server\n"
            "    started = launch(None)\n"
            "    def run(self, argv):\n"
            "        return launch(argv)\n"
        ),
    })
    problems = GUARD.verify(tmp_path)
    assert any("::Server::start_server: unclassified" in problem for problem in problems)
    assert any("::Server.run::Popen: unclassified" in problem for problem in problems)


@pytest.mark.parametrize("body,expected_site", [
    (
        "def outer(argv):\n"
        "    from subprocess import Popen as launch\n"
        "    def inner(proc=launch(argv)):\n"
        "        global launch\n"
        "        return proc\n"
        "    return inner\n",
        "::outer.inner::Popen: unclassified",
    ),
    (
        "def outer(argv):\n"
        "    from subprocess import Popen as launch\n"
        "    @launch(argv)\n"
        "    def inner():\n"
        "        global launch\n"
        "        return None\n"
        "    return inner\n",
        "::outer.inner::Popen: unclassified",
    ),
    (
        "def outer(argv):\n"
        "    from subprocess import Popen as launch\n"
        "    class Child(launch(argv)):\n"
        "        launch = None\n"
        "    return Child\n",
        "::outer.Child::Popen: unclassified",
    ),
], ids=["default-arg-with-global-body", "decorator-with-global-body", "class-base-with-shadowed-body"])
def test_definition_header_calls_resolve_in_enclosing_evaluation_scope(
    tmp_path: Path, body: str, expected_site: str,
) -> None:
    _write_repo(tmp_path, {"services/example/src/service.py": body})
    problems = GUARD.verify(tmp_path)
    assert any(expected_site in problem for problem in problems)
