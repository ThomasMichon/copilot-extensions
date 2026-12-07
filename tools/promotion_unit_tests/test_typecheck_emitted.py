"""Actor-free emitted-source admission using synthetic, nonexecuted producers."""
from __future__ import annotations

import ast
import copy
from dataclasses import replace
import json
from pathlib import Path
from typing import Any, cast

import pytest

from tools import typecheck as checker
from tools import typecheck_source_views as views


def emitted_source(root: Path) -> tuple[tuple[str, ...], dict[str, Any]]:
    relative = views.HARNESS_PREFIX + "producer.py"
    source = b"def emit():\n    subprocess.run([sys.executable, '-c', \"value: int = 1\"])\n"
    path = root / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(source)
    shell = views.HARNESS_PREFIX + "fixture.sh"
    shell_body = b"value: int = 2\n"
    shell_source = b"python <<'PY'\n" + shell_body + b"PY\n"
    (root / shell).write_bytes(shell_source)
    declaration = {
        "version": 2,
        "programs": [
            {"path": relative, "function": "emit", "selector": "python-c", "index": 0,
             "origins": {}, "transport": "unicode-python-c",
             "role": "synthetic-constant", "classification": "static-parent-constant-relation-only",
             "sites": 1},
            {"path": shell, "function": "", "selector": "quoted-heredoc", "index": 0, "origins": {},
             "transport": "quoted-shell-utf8", "role": "synthetic-shell",
             "classification": "static-shell-body-unobserved", "sites": 0},
        ],
        "data_writes": [],
    }
    (root / views.HARNESS_DECLARATION).write_text(json.dumps(declaration), encoding="utf-8")
    return (relative,), declaration


@pytest.mark.parametrize("change", [
    "unchanged", "missing-site", "extra-site", "hidden-producer", "duplicate-epoch", "moved", "new-member",
])
def test_emitted_census_checks_current_synthetic_producer(
    tmp_path: Path, change: str,
) -> None:
    paths, declaration = emitted_source(tmp_path)
    path = tmp_path / paths[0]
    if change == "missing-site":
        declaration["programs"][0]["sites"] = 0
    elif change == "extra-site":
        path.write_bytes(path.read_bytes() + b"    subprocess.run([sys.executable, '-c', \"value: int = 1\"])\n")
    elif change == "duplicate-epoch":
        declaration["programs"].append(dict(declaration["programs"][0]))
    elif change == "hidden-producer":
        path.write_bytes(path.read_bytes() + b"\ndef hidden():\n    subprocess.run([sys.executable, '-c', 'pass'])\n")
    elif change == "moved":
        # Edits that move a declared producer need no declaration change.
        path.write_bytes(b"# moved\n# twice\n" + path.read_bytes().replace(b"value: int = 1", b"value: int = 3"))
    elif change == "new-member":
        member = views.HARNESS_PREFIX + "helper.py"
        (tmp_path / member).write_bytes(b"def helper() -> int:\n    return 1\n")
        paths = (*paths, member)
    (tmp_path / views.HARNESS_DECLARATION).write_text(json.dumps(declaration), encoding="utf-8")
    if change in {"missing-site", "extra-site", "hidden-producer", "duplicate-epoch"}:
        with pytest.raises(views.SourceViewError):
            views.harness_emitted_inputs(tmp_path, paths)
        return
    inputs, programs = views.harness_emitted_inputs(tmp_path, paths)
    assert len(inputs) == len(paths) + 2 and len(programs) == 2
    first = b"value: int = 3" if change == "moved" else b"value: int = 1"
    assert [body for _, body, _, _ in programs] == [first, b"value: int = 2\n"]
    assert programs[0][0] == paths[0] and programs[0][2:] == ((4, 4) if change == "moved" else (2, 2))


@pytest.mark.parametrize("change", [
    "edited-body", "comment", "discovery", "other-asset", "dash-c", "py-launcher", "upper-exe",
    "second-heredoc", "variable-heredoc", "attached-dash-c",
])
def test_executable_assets_launch_python_only_through_the_declared_heredoc(
    tmp_path: Path, change: str,
) -> None:
    paths, _ = emitted_source(tmp_path)
    shell = tmp_path / views.HARNESS_PREFIX / "fixture.sh"
    discovered = b'py_bin="$(command -v python3 || true)"\n"$py_bin" - <<\'PY\'\nvalue: int = 2\nPY\n'
    if change == "edited-body":
        shell.write_bytes(shell.read_bytes().replace(b"value: int = 2", b"value: int = 4"))
    elif change == "comment":
        (tmp_path / views.HARNESS_PREFIX / "other.sh").write_bytes(b"# python3 -c 'pass'\nexit 0\n")
    elif change == "discovery":
        shell.write_bytes(discovered)
    elif change == "other-asset":
        (tmp_path / views.HARNESS_PREFIX / "other.sh").write_bytes(b"python3 tool.py\n")
    elif change == "dash-c":
        shell.write_bytes(shell.read_bytes() + b"python3 -c 'value: int = \"wrong\"'\n")
    elif change == "py-launcher":
        (tmp_path / views.HARNESS_PREFIX / "other.ps1").write_bytes(b"& py -3 tool.py\r\n")
    elif change == "upper-exe":
        (tmp_path / views.HARNESS_PREFIX / "other.ps1").write_bytes(b"& PYTHON.EXE -c \"value: int = 'wrong'\"\r\n")
    elif change == "second-heredoc":
        shell.write_bytes(shell.read_bytes() + b"python3 <<'EXTRA'\nvalue: int = 'wrong'\nEXTRA\n")
    elif change == "attached-dash-c":
        shell.write_bytes(shell.read_bytes().replace(b"python <<", b"python -c\"value: int = 'wrong'\" <<"))
    else:
        shell.write_bytes(discovered + b"\"$py_bin\" - <<'EXTRA'\nvalue: int = 'wrong'\nEXTRA\n")
    if change in {"edited-body", "comment", "discovery"}:
        programs = views.harness_emitted_inputs(tmp_path, paths)[1]
        assert programs[-1][1] == (b"value: int = 4\n" if change == "edited-body" else b"value: int = 2\n")
        return
    message = "only its declared heredoc" if change == "variable-heredoc" else "undeclared Python launch"
    with pytest.raises(views.SourceViewError, match=message):
        views.harness_emitted_inputs(tmp_path, paths)


@pytest.mark.parametrize("change", [
    "data-write", "literal-suffix", "python-write", "python-open", "keyword-open", "io-open", "concat-name",
    "format-name", "computed-path", "copy", "script-launch", "runpy", "shell", "exec", "shell-python-write",
    "shell-dash-c", "member-python-open", "member-exec",
])
def test_emitted_programs_cannot_write_python_or_run_dynamic_code(tmp_path: Path, change: str) -> None:
    paths, _ = emitted_source(tmp_path)
    producer = tmp_path / paths[0]
    shell = tmp_path / views.HARNESS_PREFIX / "fixture.sh"
    bodies = {
        "data-write": "from pathlib import Path; Path('/tmp/out.pid').write_text('1')",
        "python-write": "from pathlib import Path; Path('child.py').write_text(\"value: int = 'wrong'\")",
        "python-open": "open('child.py', 'w').write(\"value: int = 'wrong'\")",
        "literal-suffix": "from pathlib import Path; n = 'x'; (Path('/tmp') / f'{n}.pid').write_text('1')",
        "keyword-open": "open(file='child.py', mode='w').write('x')",
        "io-open": "import io; io.open('child.py', 'w').write('x')",
        "concat-name": "from pathlib import Path; Path('child.' + 'py').write_text('x')",
        "format-name": "from pathlib import Path; Path('{}.py'.format('child')).write_text('x')",
        "computed-path": "import sys; from pathlib import Path; Path(sys.argv[1]).write_text('x')",
        "copy": "import shutil; shutil.copy('/tmp/source', 'child.py')",
        "script-launch": "import subprocess, sys; subprocess.run([sys.executable, 'child.txt'])",
        "runpy": "import runpy; runpy.run_path('child.txt')",
        "shell": "import subprocess; subprocess.run('python3 child.txt', shell=True)",
        "exec": "exec(\"value: int = 'wrong'\")",
    }
    if change in bodies:
        producer.write_bytes(producer.read_bytes().replace(b'"value: int = 1"', repr(bodies[change]).encode()))
    elif change == "shell-python-write":
        shell.write_bytes(shell.read_bytes().replace(
            b"value: int = 2", b"from pathlib import Path; Path('child.py').write_text('x')"))
    elif change == "shell-dash-c":
        shell.write_bytes(shell.read_bytes().replace(
            b"value: int = 2", b"import subprocess, sys; subprocess.run([sys.executable, '-c', 'pass'])"))
    elif change == "member-python-open":
        producer.write_bytes(producer.read_bytes() + b"\ndef extra():\n    open('child.py', 'w').write('x')\n")
    else:
        producer.write_bytes(producer.read_bytes() + b"\ndef extra():\n    exec('value: int = 1')\n")
    if change in {"data-write", "literal-suffix"}:
        assert b".pid" in views.harness_emitted_inputs(tmp_path, paths)[1][0][1]
        return
    with pytest.raises(views.SourceViewError, match="Python file|dynamic code|nested Python|generated Python|launch"):
        views.harness_emitted_inputs(tmp_path, paths)


def test_shared_binding_verification_is_per_pass_and_never_skips_an_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, _ = emitted_source(tmp_path)
    owner = checker._SourceViews(tmp_path, tmp_path / "stage")
    emitted = owner.add_harness(paths)
    calls = []
    verify = views.HarnessProgramView.verify

    def observe(view: views.HarnessProgramView, root: Path) -> None:
        calls.append(view.output)
        verify(view, root)

    monkeypatch.setattr(views.HarnessProgramView, "verify", observe)
    owner.verify()
    owner.verify()
    assert len(calls) == 2
    last = emitted[-1].output
    content = last.read_bytes()
    last.write_bytes(content + b"# changed\n")
    with pytest.raises(views.SourceViewError, match="Checker output changed"):
        owner.verify()
    last.write_bytes(content)
    owner.views[-1] = replace(cast(views.HarnessProgramView, emitted[-1]), members=())
    with pytest.raises(views.SourceViewError, match="membership changed"):
        owner.verify()
    owner.views[-1] = emitted[-1]
    owner.cleanup()
    assert not list(owner.stage.iterdir())


@pytest.mark.parametrize("change", ["source", "member", "asset", "replaced-output"])
def test_emitted_views_refuse_current_binding_drift_without_foreign_cleanup(
    tmp_path: Path, change: str,
) -> None:
    paths, _ = emitted_source(tmp_path)
    owner = checker._SourceViews(tmp_path, tmp_path / "stage")
    emitted = owner.add_harness(paths)
    if change == "source":
        path = tmp_path / paths[0]
        path.write_bytes(path.read_bytes() + b"\n")
    elif change == "member":
        (tmp_path / views.HARNESS_PREFIX / "extra.py").write_bytes(b"pass\n")
    elif change == "asset":
        (tmp_path / views.HARNESS_PREFIX / "extra.sh").write_bytes(b"exit 0\n")
    else:
        output = emitted[-1].output
        output.rename(output.with_suffix(".saved"))
        output.write_bytes(b"foreign: int = 1\n")
    with pytest.raises((checker.TypecheckError, views.SourceViewError)):
        owner.verify()
    if change == "replaced-output":
        with pytest.raises(checker.TypecheckError, match="Replaced checker output retained"):
            owner.cleanup()
        assert emitted[-1].output.read_bytes() == b"foreign: int = 1\n"


@pytest.mark.parametrize("change", ["later-copy", "winning-copy", "winning-stub"])
def test_emitted_provider_uses_ordered_canonical_winner(tmp_path: Path, change: str) -> None:
    canonical = tmp_path / "libs/agent-procutil/src"
    package = canonical / "agent_procutil"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(b"raise RuntimeError('never imported')\n")
    later = tmp_path / "later"
    later.mkdir()
    (later / "agent_procutil.py").write_bytes(b"raise RuntimeError('never imported')\n")
    if change == "later-copy":
        assert checker._harness_procutil_provider(tmp_path, [str(canonical), str(later)]) == package
    elif change == "winning-copy":
        with pytest.raises(checker.TypecheckError, match="winning candidate-local"):
            checker._harness_procutil_provider(tmp_path, [str(later), str(canonical)])
    else:
        (package / "__init__.pyi").write_bytes(b"")
        with pytest.raises(checker.TypecheckError, match="winning agent_procutil stub"):
            checker._harness_procutil_provider(tmp_path, [str(canonical), str(later)])


@pytest.mark.parametrize("change", ["nested-sink", "nested-literal", "function", "parameter", "import", "module-store"])
def test_lexical_bindings_cannot_hide_producers(tmp_path: Path, change: str) -> None:
    paths, declaration = emitted_source(tmp_path)
    path = tmp_path / paths[0]
    source = path.read_bytes()
    if change == "nested-sink":
        source = (
            b"def emit():\n    script = 'value: int = 1'\n"
            b"    def launch(script: str):\n        subprocess.run([sys.executable, '-c', script])\n"
            b"    launch(\"value: int = 'wrong'\")\n"
        )
    elif change == "nested-literal":
        source = b"def emit():\n    def launch():\n        subprocess.run([sys.executable, '-c', \"value: int = 1\"])\n"
    elif change == "function":
        source += b"\ndef str(value):\n    return 42\n"
    elif change == "parameter":
        source = source.replace(b"def emit():", b"def emit(repr):")
    elif change == "import":
        source += b"\nfrom builtins import int as str\n"
    else:
        source += b"\nrepr = lambda value: 42\n"
    path.write_bytes(source)
    if change == "nested-sink":
        declaration["programs"][0]["selector"] = "assignment:script"
    (tmp_path / views.HARNESS_DECLARATION).write_text(json.dumps(declaration), encoding="utf-8")
    if change == "nested-literal":
        assert views.harness_emitted_inputs(tmp_path, paths)[1][0][1] == b"value: int = 1"
        return
    with pytest.raises(views.SourceViewError, match="nested|conversion binding"):
        views.harness_emitted_inputs(tmp_path, paths)


def test_semantic_shape_normalizes_only_empty_optional_host_fields() -> None:
    original = ast.parse("def sample():\n    return b'value'\n").body[0]
    setattr(original, "_fields", tuple(name for name in original._fields if name != "type_params"))
    if hasattr(original, "type_params"):
        delattr(original, "type_params")
    newer = copy.deepcopy(original)
    setattr(newer, "_fields", (*newer._fields, "type_params"))
    setattr(newer, "type_params", [])
    assert views._shape(original) == views._shape(newer)
    setattr(newer, "type_params", [ast.Name(id="T", ctx=ast.Load())])
    assert views._shape(original) != views._shape(newer)
    unknown = copy.deepcopy(original)
    setattr(unknown, "_fields", (*unknown._fields, "future_semantic_field"))
    setattr(unknown, "future_semantic_field", [])
    assert views._shape(original) != views._shape(unknown)
    changed = ast.parse("def sample():\n    return b'changed'\n").body[0]
    assert views._shape(original) != views._shape(changed)


def test_harness_minimum_parser_refuses_newer_nonempty_language_semantics() -> None:
    with pytest.raises(views.SourceViewError, match="invalid composed source"):
        views._parse(b"def sample[T](value: T) -> T:\n    return value\n",
                     "synthetic-newer-language", feature_version=(3, 10))


@pytest.mark.parametrize("ending", ["\n", "\r\n", ""])
def test_emitted_diagnostics_annotate_only_the_current_generated_output(
    tmp_path: Path, ending: str,
) -> None:
    paths, _ = emitted_source(tmp_path)
    owner = checker._SourceViews(tmp_path, tmp_path / "stage")
    emitted = owner.add_harness(paths)
    origin = (paths[0], 110, 110)
    parent, child = (
        replace(cast(views.HarnessProgramView, view), origin=origin, lines=(views.SourceLine(paths[0], 110),))
        for view in emitted
    )
    owner.views = [parent, child]
    newline = ending or "\n"
    physical = f"{paths[0]}:110: error: physical"
    raw = newline.join([
        f"{parent.output}:1: error: parent", f"{child.output}:1: error: child", physical,
    ]) + ending
    mapped = owner.diagnostics(raw)
    assert mapped.count("[emitted expression range 110-110; portable typing witness]") == 2
    assert physical + ending == mapped.splitlines(keepends=True)[-1]
    assert mapped.splitlines(keepends=True)[0].endswith("portable typing witness]" + newline)
    with pytest.raises(views.SourceViewError, match="outside the composed source map"):
        parent.diagnostics(f"{parent.output}:2: error: invalid", tmp_path)
    owner.cleanup()


def named_source(root: Path, source: str, origins: dict[str, str] | None = None) -> tuple[str, ...]:
    paths, declaration = emitted_source(root)
    content = source.encode()
    (root / paths[0]).write_bytes(content)
    declaration["programs"][0].update(selector="assignment:script", origins=origins or {})
    (root / views.HARNESS_DECLARATION).write_text(json.dumps(declaration), encoding="utf-8")
    return paths


@pytest.mark.parametrize("change", [
    "parameter", "parameter-dead", "posonly", "kwonly", "vararg", "kwarg", "dead", "after",
    "import", "function", "class", "global", "unconditional", "same-suite",
    "opposite-branch", "finally", "local-helper",
])
def test_named_producer_requires_a_direct_prior_nonparameter_binding(tmp_path: Path, change: str) -> None:
    headers = {
        "parameter": "script: str", "parameter-dead": "script: str", "posonly": "script, /", "kwonly": "*, script",
        "vararg": "*script", "kwarg": "**script",
    }
    assignment = "    script = 'value: int = 1'\n"
    sink = "    subprocess.run([sys.executable, '-c', script])\n"
    body = assignment + sink
    if change in {"dead", "parameter-dead"}:
        body = "    if False:\n    " + assignment + sink
    elif change == "after":
        body = sink + assignment
    elif change in {"import", "function", "class", "global"}:
        extra = {
            "import": "    from other import value as script\n",
            "function": "    def script():\n        return 'wrong'\n",
            "class": "    class script:\n        pass\n",
            "global": "    global script\n",
        }[change]
        body = extra + assignment + sink
    elif change == "unconditional":
        body = assignment + "    for item in (1,):\n    " + sink
    elif change == "same-suite":
        body = "    if enabled:\n    " + assignment + "    " + sink
    elif change == "opposite-branch":
        body = "    if enabled:\n    " + assignment + "    else:\n    " + sink
    elif change == "finally":
        body = "    try:\n    " + assignment + "    finally:\n    " + sink
    elif change == "local-helper":
        body = assignment + "    def helper():\n        script = 'unrelated local'\n" + sink
    paths = named_source(tmp_path, f"def emit({headers.get(change, '')}):\n" + body)
    if change in {"unconditional", "same-suite", "local-helper"}:
        assert views.harness_emitted_inputs(tmp_path, paths)[1][0][1] == b"value: int = 1"
    else:
        with pytest.raises(views.SourceViewError, match="binding"):
            views.harness_emitted_inputs(tmp_path, paths)


@pytest.mark.parametrize("change", ["dead-origin", "same-suite", "after-expression"])
def test_fixture_origin_requires_the_same_unconditional_binding_guarantee(
    tmp_path: Path, change: str,
) -> None:
    source = (
        "def emit(tmp_path):\n"
        "    if False:\n        pid_file = tmp_path / 'descendant.pid'\n"
        "    script = f\"open({str(pid_file)!r}, 'w').close()\"\n"
        "    subprocess.run([sys.executable, '-c', script])\n"
    )
    if change == "same-suite":
        source = (
            "def emit(tmp_path):\n    if enabled:\n"
            "        pid_file = tmp_path / 'descendant.pid'\n"
            "        script = f\"open({str(pid_file)!r}, 'w').close()\"\n"
            "        subprocess.run([sys.executable, '-c', script])\n"
        )
    elif change == "after-expression":
        source = (
            "def emit(tmp_path):\n"
            "    script = f\"open({str(pid_file)!r}, 'w').close()\"\n"
            "    pid_file = tmp_path / 'descendant.pid'\n"
            "    subprocess.run([sys.executable, '-c', script])\n"
        )
    paths = named_source(tmp_path, source, {"pid_file": "tmp_path / 'descendant.pid'"})
    if change == "same-suite":
        assert b"__harness_typing_witness__" in views.harness_emitted_inputs(tmp_path, paths)[1][0][1]
        return
    with pytest.raises(views.SourceViewError, match="binding"):
        views.harness_emitted_inputs(tmp_path, paths)


@pytest.mark.parametrize("change", ["leaf", "python-c", "python-write", "keyword-open", "io-open"])
def test_nested_programs_are_supported_only_to_the_declared_leaf_depth(tmp_path: Path, change: str) -> None:
    child = "value: int = 1\n"
    if change == "python-c":
        child = "subprocess.run([sys.executable, '-c', \"value: int = 'wrong'\"])\n"
    elif change == "python-write":
        child = "Path('grandchild.py').write_text(\"value: int = 'wrong'\")\n"
    elif change == "keyword-open":
        child = "open(file='grandchild.py', mode='w').write('x')\n"
    elif change == "io-open":
        child = "io.open('grandchild.py', 'w').write('x')\n"
    parent = f"subprocess.run([sys.executable, '-c', {child!r}])\n"
    paths = named_source(tmp_path, f"def emit():\n    script = {parent!r}\n"
                         "    subprocess.run([sys.executable, '-c', script])\n")
    declaration_path = tmp_path / views.HARNESS_DECLARATION
    declaration = json.loads(declaration_path.read_bytes())
    nested = dict(declaration["programs"][0])
    nested.update(selector="nested:script", transport="nested-parent-constant",
                  role="synthetic-child", sites=0)
    declaration["programs"].append(nested)
    declaration_path.write_text(json.dumps(declaration), encoding="utf-8")
    if change == "leaf":
        assert len(views.harness_emitted_inputs(tmp_path, paths)[1]) == 3
    else:
        with pytest.raises(views.SourceViewError, match="deeper nested"):
            views.harness_emitted_inputs(tmp_path, paths)


@pytest.mark.parametrize("change", ["except", "match-as", "match-star", "match-rest", "delete"])
def test_unsupported_non_name_rebindings_cannot_mask_producer(tmp_path: Path, change: str) -> None:
    sink = "subprocess.run([sys.executable, '-c', script])\n"
    if change == "except":
        statements = "    try:\n        raise ValueError()\n    except ValueError as script:\n        " + sink
    elif change == "delete":
        statements = "    del script\n    " + sink
    else:
        pattern = {
            "match-as": "script", "match-star": "[*script]",
            "match-rest": "{'key': item, **script}",
        }[change]
        statements = f"    match supplied:\n        case {pattern}:\n            " + sink
    paths = named_source(tmp_path, "def emit(supplied):\n    script = 'value: int = 1'\n" + statements)
    with pytest.raises(views.SourceViewError, match="binding"):
        views.harness_emitted_inputs(tmp_path, paths)
