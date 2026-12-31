"""Canonical source application emission, independent of wheels or installation."""
from __future__ import annotations

import json
import importlib
import hashlib
from collections.abc import Callable
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any
from urllib.request import ProxyHandler, build_opener
import zipfile

import pytest

import materialize_source_applications as applications
import source_preparation_process as processes
from standalone_python_artifacts import injected_resources
from standalone_build import APPLICATION_SOURCE_FALLBACKS, RUNTIME_RESOURCES

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, name: str, content: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _seal(root: Path) -> dict[Path, tuple[str, int]]:
    return {
        path.relative_to(root): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


def _run_entry(
    path: Path, *arguments: str, executable: str, shell: str,
    environment: dict[str, str], cwd: Path, timeout: float = 90,
) -> subprocess.CompletedProcess[str]:
    if shell == "cmd":
        command = [executable, "/d", "/c", str(path.with_suffix(".cmd")), *arguments]
    elif shell == "sh":
        command = [executable, str(path.with_suffix(".sh")), *arguments]
    else:
        command = [executable, "-NoProfile", "-NonInteractive", "-File",
                   str(path.with_suffix(".ps1")), *arguments]
    return processes.run(
        command, cwd=cwd, env=environment, text=True, deadline=time.monotonic() + timeout,
    )


@pytest.fixture
def candidate(tmp_path: Path) -> Path:
    root = tmp_path / "candidate"
    project = root / "worktree-manager"
    canonical = ROOT / "libs/versioned-runtime"
    for path in (canonical / "standalone_build.py", *(
        canonical / name for name in RUNTIME_RESOURCES
    )):
        target = root / "libs/versioned-runtime" / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    for name in (
        "runtime_application_binstubs.py", "runtime_application_install.py",
        "runtime_application_qualification.py",
    ):
        path = root / "libs/installer-engine" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "libs/installer-engine" / name, path)
    for destination, relative, names in APPLICATION_SOURCE_FALLBACKS["worktree_manager"]:
        for name in names:
            target = project / destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "worktree-manager" / relative / name, target)
    _write(project, "pyproject.toml", (
        '[project]\nname = "copilot-extensions-worktree-manager"\nversion = "1.2.3"\n'
        'requires-python = ">=3.11"\ndependencies = ["external>=1"]\n'
        '[project.scripts]\nworktree-manager = "worktree_manager.cli:main"\n'
        'install-helper = "worktree_manager.cli:main"\n'
        '[dependency-groups]\nfirst-party-core = ["example-core"]\ndev = ["pytest"]\n'
        '[tool.uv.sources]\nexample-core = {path = "libs/example", editable = false}\n'
        'external = {path = "vendor/external-1.0-py3-none-any.whl"}\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        '[tool.setuptools.package-data]\nworktree_manager = ["data/*.toml"]\n'
    ))
    shutil.copyfile(ROOT / "worktree-manager/setup.py", project / "setup.py")
    for name in ("README.md", "LICENSE"):
        _write(project, name, name + "\n")
    _write(project, "src/worktree_manager/__init__.py", "VALUE = 'manager'\n")
    _write(project, "src/worktree_manager/cli.py", (
        "import json, sys\n"
        "def main():\n"
        "    print(json.dumps(sys.argv[1:]))\n"
        "    return 7 if '--exit-seven' in sys.argv else 0\n"
    ))
    _write(project, "src/worktree_manager/data/plugins.toml", "version = 1\n")
    _write(project, "scripts/runtime_entry.py", "VALUE = 'resource'\n")
    for _destination, relative, names in APPLICATION_SOURCE_FALLBACKS["worktree_manager"]:
        for name in names:
            target = project / relative / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "worktree-manager" / relative / name, target)
    _write(project, "vendor/external-1.0-py3-none-any.whl", "retained vendor archive\n")
    _write(project, "application-source.json", json.dumps({
        "schema": "copilot-extensions.application-source", "version": 1,
        "name": "worktree-manager",
    }))
    _write(project, "libs/example/pyproject.toml", (
        '[project]\nname = "example-core"\nversion = "1.0"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        '[tool.setuptools.package-data]\nexample_core = ["data/*.txt"]\n'
    ))
    _write(project, "libs/example/src/example_core/__init__.py", "VALUE = 'core'\n")
    _write(project, "libs/example/src/example_core/data/notice.txt", "package data\n")
    _write(project, "libs/example/LICENSE", "core license\n")
    return root


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_source_application_contains_embedded_code_resources_and_notices(
    candidate: Path, monkeypatch: pytest.MonkeyPatch, relative: bool,
) -> None:
    source = candidate / "worktree-manager"
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    resources = injected_resources("worktree-manager", candidate)
    if relative:
        monkeypatch.chdir(candidate.parent)
    selected = Path(candidate.name) if relative else candidate
    assert all(line.startswith("OK") for line in applications.materialize(selected))
    emitted = candidate / "apps/worktree-manager"
    metadata = tomllib.loads((emitted / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == "1.2.3"
    assert metadata["project"]["dependencies"] == ["external>=1"]
    assert metadata["dependency-groups"] == {"dev": ["pytest"]}
    assert metadata["tool"]["uv"]["sources"] == {
        "external": {"path": "vendor/external-1.0-py3-none-any.whl"},
    }
    assert (emitted / "vendor/external-1.0-py3-none-any.whl").read_bytes() == before[
        Path("vendor/external-1.0-py3-none-any.whl")
    ]
    assert metadata["tool"]["setuptools"]["package-data"]["example_core"] == [
        "LICENSE", "data/*.txt",
    ]
    assert (emitted / "src/example_core/__init__.py").read_bytes() == before[
        Path("libs/example/src/example_core/__init__.py")
    ]
    assert (emitted / "src/example_core/LICENSE").read_text() == "core license\n"
    assert (emitted / "src/example_core/data/notice.txt").read_text() == "package data\n"
    assert (emitted / "src/worktree_manager/_runtime_assets/scripts/runtime_entry.py").read_text() == (
        "VALUE = 'resource'\n"
    )
    assert (emitted / "scripts/runtime_entry.py").read_text() == "VALUE = 'resource'\n"
    assert not (emitted / "libs").exists()
    assert not (emitted / ".venv").exists()
    assert all((emitted / "src" / name).read_bytes() == path.read_bytes()
               for name, path in resources.items())
    assert before == {
        path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()
    }


def _add_context_package(candidate: Path) -> None:
    library = candidate / "worktree-manager/libs/example"
    _write(library, "src/example_context/__init__.py", "VALUE = 'context'\n")
    _write(library, "src/example_context/data/settings.json", '{"value": "context"}\n')
    with (library / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write('example_context = ["data/*.json"]\n')


@pytest.mark.parametrize("sibling", [False, True], ids=["local-library", "canonical-reference"])
def test_source_application_retains_multiple_embedded_packages(
    candidate: Path, sibling: bool,
) -> None:
    _add_context_package(candidate)
    source = candidate / "worktree-manager"
    library = source / "libs/example"
    if sibling:
        destination = candidate / "libs/example"
        shutil.move(library, destination)
        library = destination
        manifest = source / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace(
            'path = "libs/example", editable = false',
            'path = "../libs/example", editable = true',
        ), encoding="utf-8")
        from materialize_main import materialize_uv_editable_ref_into

        report = materialize_uv_editable_ref_into(
            source_consumer_dir=source, dest_consumer_dir=source, canonical_root=candidate,
        )
        assert report and all(line.startswith("OK") for line in report), report
        library = source / "libs/example"
    before = _seal(source)
    library_before = _seal(library)
    report = applications.materialize(candidate)
    assert report and all(line.startswith("OK") for line in report), report
    emitted = candidate / "apps/worktree-manager"
    metadata = tomllib.loads((emitted / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["tool"]["setuptools"]["package-data"]["example_context"] == [
        "LICENSE", "data/*.json",
    ]
    for package in ("example_core", "example_context"):
        assert (emitted / "src" / package / "__init__.py").read_bytes() == (
            library / "src" / package / "__init__.py"
        ).read_bytes()
        assert (emitted / "src" / package / "LICENSE").read_bytes() == (
            library / "LICENSE"
        ).read_bytes()
    assert (emitted / "src/example_context/data/settings.json").read_text() == (
        '{"value": "context"}\n'
    )
    assert _seal(source) == before
    assert _seal(library) == library_before


def test_source_application_retains_build_bin_assets_alongside_setup(candidate: Path) -> None:
    source = candidate / "worktree-manager"
    _write(source, "bin/runtime-entry.sh", "#!/bin/sh\nexit 0\n")
    report = applications.materialize(candidate)
    assert report and all(line.startswith("OK") for line in report), report
    emitted = candidate / "apps/worktree-manager"
    assert (emitted / "bin/runtime-entry.sh").read_bytes() == (
        source / "bin/runtime-entry.sh"
    ).read_bytes()
    assert (emitted / "src/worktree_manager/_runtime_assets/bin/runtime-entry.sh").read_bytes() == (
        source / "bin/runtime-entry.sh"
    ).read_bytes()
    assert all((emitted / "bin" / ("setup" + suffix)).is_file() for suffix in (".ps1", ".cmd", ".sh"))


@pytest.mark.parametrize("fault", [
    "declaration", "missing-input", "missing-fallback", "collision", "script-shape",
    "command-setup", "command-license", "command-src", "command-bin", "command-build", "command-dist",
])
def test_source_application_rejects_bad_inputs_before_creating_output(
    candidate: Path, fault: str,
) -> None:
    source = candidate / "worktree-manager"
    if fault == "declaration":
        (source / "application-source.json").write_text("{}")
    elif fault == "missing-input":
        (source / "libs/example/LICENSE").unlink()
    elif fault == "missing-fallback":
        for destination, _relative, names in APPLICATION_SOURCE_FALLBACKS["worktree_manager"]:
            for name in names:
                (source / destination / name).unlink()
        (candidate / "fleet-manager/src/fleet_manager/__init__.py").unlink()
    elif fault == "script-shape":
        manifest = source / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace('"worktree_manager.cli:main"', "true"))
    elif fault.startswith("command-"):
        manifest = source / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace(
            'install-helper = "worktree_manager.cli:main"',
            fault.removeprefix("command-") + ' = "worktree_manager.cli:main"',
        ))
    else:
        _write(source, "src/example_core/__init__.py", "VALUE = 'foreign'\n")
    assert any(line.startswith("SKIP") for line in applications.materialize(candidate))
    assert not (candidate / "apps").exists()


def test_source_application_retains_declared_sibling_resources(
    candidate: Path,
) -> None:
    source = candidate / "worktree-manager"
    for destination, _relative, names in APPLICATION_SOURCE_FALLBACKS["worktree_manager"]:
        for name in names:
            (source / destination / name).unlink()
    before = _seal(source)
    sibling_before = _seal(candidate / "fleet-manager")
    result = applications.materialize(candidate)
    assert result and all(line.startswith("OK") for line in result), result
    emitted = candidate / "apps/worktree-manager"
    for destination, relative, names in APPLICATION_SOURCE_FALLBACKS["worktree_manager"]:
        for name in names:
            expected = (source / relative / name).read_bytes()
            assert (emitted / destination / name).read_bytes() == expected
            assert (
                emitted / "src/worktree_manager/_runtime_assets" / destination / name
            ).read_bytes() == expected
    assert _seal(source) == before
    assert _seal(candidate / "fleet-manager") == sibling_before


def test_source_application_refuses_external_resource_before_output(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import standalone_python_artifacts as artifacts

    _write(candidate.parent, "foreign.py", "VALUE = 'foreign'\n")
    resources = injected_resources("worktree-manager", candidate)
    resources["worktree_manager/foreign.py"] = candidate.parent / "foreign.py"
    monkeypatch.setattr(artifacts, "injected_resources", lambda *_args: resources)
    assert any(line.startswith("SKIP") for line in applications.materialize(candidate))
    assert not (candidate / "apps").exists()


def test_source_application_does_not_replace_an_existing_output(candidate: Path) -> None:
    _write(candidate, "apps/worktree-manager/keep.txt", "keep\n")
    assert any(line.startswith("SKIP") for line in applications.materialize(candidate))
    assert (candidate / "apps/worktree-manager/keep.txt").read_text() == "keep\n"


def _plugin_manifest(name: str, dependencies: list[str]) -> str:
    package = name.replace("-", "_")
    return (
        f'[project]\nname = "{name}"\nversion = "0.4.0"\nrequires-python = ">=3.11"\n'
        f'dependencies = {json.dumps(dependencies)}\n[project.scripts]\n{name} = "{package}.cli:main"\n'
        f'{name}-tool = "{package}.cli:main"\n'
        '[tool.uv.sources]\nalpha-lib = {path = "libs/alpha"}\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        f'[tool.setuptools.data-files]\n"share/{name}" = ["ready.json"]\n'
    )


def _add_plugin_application(candidate: Path, name: str = "agent-example") -> Path:
    """A plugin application whose local libraries reference one another."""
    plugin = candidate / "plugins" / name
    package = name.replace("-", "_")
    _write(plugin, "pyproject.toml", _plugin_manifest(name, ["alpha-lib"]))
    _write(plugin, "ready.json", '{"ready": true}\n')
    _write(plugin, f"src/{package}/__init__.py", "")
    _write(plugin, f"src/{package}/cli.py", "def main():\n    return 0\n")
    _write(plugin, "libs/alpha/pyproject.toml", (
        '[project]\nname = "alpha-lib"\nversion = "1.0"\ndependencies = ["beta-lib"]\n'
        '[tool.uv.sources]\nbeta-lib = {path = "../beta"}\n'
    ))
    _write(plugin, "libs/alpha/src/alpha_lib/__init__.py", "VALUE = 'alpha'\n")
    _write(plugin, "libs/beta/pyproject.toml", '[project]\nname = "beta-lib"\nversion = "1.0"\n')
    _write(plugin, "libs/beta/src/beta_lib/__init__.py", "VALUE = 'beta'\n")
    _write(plugin, "application-source.json", json.dumps({
        "schema": "copilot-extensions.application-source", "version": 1, "name": name,
    }))
    return plugin


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


@pytest.fixture
def embedding_app(candidate: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(applications, "_EMBEDDED_SOURCE_APPS", {"agent-example"})
    app = _add_plugin_application(candidate, "agent-example")
    build = '[build-system]\nrequires = ["setuptools>=83"]\nbuild-backend = "setuptools.build_meta"\n'
    (app / "pyproject.toml").write_text(
        build + _plugin_manifest("agent-example", ["alpha-lib[client]>=1; sys_platform == 'linux'"]),
        encoding="utf-8",
    )
    for directory, settings in {
        "alpha": (
            'dependencies = ["beta-lib"]\n[project.optional-dependencies]\n'
            'client = ["httpx>=0.28; python_version >= \'3.11\'"]\n'
            '[tool.uv.sources]\nbeta-lib = {path = "../beta"}\n'
        ),
        "beta": 'dependencies = ["packaging>=24"]\n',
    }.items():
        library = app / "libs" / directory
        _write(library, "pyproject.toml", (
            build +
            f'[project]\nname = "{directory}-lib"\nversion = "1.0"\nrequires-python = ">=3.11"\n' + settings
            + '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        ))
        _write(library, "LICENSE", directory + " license")
        shutil.copytree(library, candidate / "libs" / directory)
    _write(app, "libs/alpha/src/alpha_lib/py.typed", "")
    return app


def test_opted_in_application_embeds_libraries_without_changing_legacy_source(
    candidate: Path, embedding_app: Path,
) -> None:
    from packaging.requirements import Requirement

    before = _seal(embedding_app)
    report = applications.materialize(candidate)
    assert len(report) == 2 and all(line.startswith("OK") for line in report), report
    emitted = candidate / "apps" / embedding_app.name
    manifest = tomllib.loads((emitted / "pyproject.toml").read_text(encoding="utf-8"))
    assert not (emitted / "libs").exists()
    assert not manifest.get("tool", {}).get("uv", {}).get("sources")
    dependencies = {requirement.name: requirement for item in manifest["project"]["dependencies"]
                    if (requirement := Requirement(item))}
    assert set(dependencies) == {"packaging", "httpx"}
    platform = dependencies["packaging"].marker
    httpx = dependencies["httpx"].marker
    assert platform is not None and httpx is not None
    assert platform.evaluate({"sys_platform": "linux"})
    assert not platform.evaluate({"sys_platform": "win32"})
    assert httpx.evaluate({"sys_platform": "linux", "python_version": "3.11"})
    assert not httpx.evaluate({"sys_platform": "linux", "python_version": "3.10"})
    assert (emitted / "src/alpha_lib/LICENSE").read_text(encoding="utf-8") == "alpha license"
    assert (emitted / "src/beta_lib/__init__.py").is_file()
    assert (emitted / "src/alpha_lib/py.typed").is_file()
    assert manifest["tool"]["setuptools"]["package-data"] == {
        "alpha_lib": ["LICENSE", "py.typed"], "beta_lib": ["LICENSE"],
    }
    assert _seal(embedding_app) == before


@pytest.mark.parametrize("array_form", ["inline", "array-of-tables"])
def test_explicit_uv_cache_keys_refresh_embedded_code_without_a_version_bump(
    candidate: Path, embedding_app: Path, tmp_path: Path, array_form: str,
) -> None:
    from test_vendored_lib_cache_keys import _AMBIENT, _BACKEND, _write_project

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required")
    manifest = embedding_app / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    uv_settings = tomllib.loads(text)["tool"]["uv"]
    original_keys = [{"file": "pyproject.toml"}, {"file": "src/agent_example/**/*.py"}]
    if array_form == "inline":
        text = applications._table(text, "tool.uv", {**uv_settings, "cache-keys": original_keys})
    else:
        text = applications._table(text, "tool.uv", uv_settings) + "".join(
            "\n[[tool.uv.cache-keys]]\nfile = " + json.dumps(key["file"]) + "\n" for key in original_keys
        )
    manifest.write_text(
        text.replace("[tool.uv]\n", "[tool.uv]\nconcurrent-builds = 4 # preserve this setting\n", 1),
        encoding="utf-8",
    )
    lib = embedding_app / "libs/alpha"
    lib_manifest = lib / "pyproject.toml"
    lib_manifest.write_text(
        lib_manifest.read_text(encoding="utf-8") + '\n[tool.setuptools.package-data]\nalpha_lib = ["helper.sh"]\n',
        encoding="utf-8",
    )
    _write(lib, "src/alpha_lib/helper.sh", "echo fixture\n")
    before = _seal(embedding_app)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    assert _seal(embedding_app) == before

    emitted = tmp_path / "agent_example"
    (candidate / "apps/agent-example").rename(emitted)
    manifest = emitted / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    assert "concurrent-builds = 4 # preserve this setting" in text
    project = tomllib.loads(text)["project"]
    project["version"] = "0.1.0"
    project["dependencies"] = []
    text = applications._table(text, "project", project)
    manifest.write_text(applications._table(text, "build-system", {
        "requires": [], "build-backend": "_mini_backend", "backend-path": ["."],
    }), encoding="utf-8")
    _write(emitted, "_mini_backend.py", _BACKEND)
    consumer = tmp_path / "consumer"
    _write_project(consumer, (
        '[project]\nname = "consumer"\nversion = "0.1.0"\ndependencies = ["agent-example"]\n'
        '[tool.uv.sources]\nagent-example = { path = "../agent_example" }\n'
    ))
    _write(consumer, "_mini_backend.py", _BACKEND.replace(
        '["cklib", "plainlib"] if NAME == "ckroot"', '["agent-example"] if NAME == "consumer"',
    ))
    environment = {key: value for key, value in os.environ.items() if key not in _AMBIENT}
    environment.update(UV_CACHE_DIR=str(tmp_path / "uv-cache"), UV_NO_CONFIG="1")
    python_rel = "Scripts/python.exe" if os.name == "nt" else "bin/python"

    def run(*command: str) -> str:
        result = processes.run(
            list(command), cwd=tmp_path, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert result.returncode == 0, result.stderr
        assert isinstance(result.stdout, str)
        return result.stdout

    def install(name: str) -> str:
        venv = tmp_path / name
        python = str(venv / python_rel)
        run(uv, "venv", "--offline", "--python", sys.executable, str(venv))
        run(uv, "pip", "install", "--offline", "--python", python, str(consumer))
        return run(python, "-I", "-c", "import alpha_lib; print(alpha_lib.VALUE)").strip()

    assert install("before") == "alpha"
    embedded = emitted / "src/alpha_lib/__init__.py"
    old = embedded.stat()
    embedded.write_text("VALUE = 'updated'\n", encoding="utf-8")
    os.utime(embedded, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
    assert install("after") == "updated"
    keys = tomllib.loads(text)["tool"]["uv"]["cache-keys"]
    assert keys[:2] == original_keys
    assert {"file": "src/alpha_lib/helper.sh"} in keys


@pytest.mark.parametrize(("path", "value", "diagnostic"), [
    ("src/alpha_lib/__init__.py", "VALUE = 'app'\n", "package collides"),
    ("libs/alpha/setup.py", "from setuptools import setup\nsetup(cmdclass={})\n", "unsupported build"),
])
def test_opted_in_application_rejects_unsupported_library_inputs(
    candidate: Path, embedding_app: Path, path: str, value: str, diagnostic: str,
) -> None:
    _write(embedding_app, path, value)
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and diagnostic in line for line in report), report
    assert not (candidate / "apps" / embedding_app.name).exists()


@pytest.fixture
def emitted_logger(candidate: Path) -> Path:
    from materialize_main import materialize_uv_editable_ref_into

    app = candidate / "plugins/agent-logger"
    shutil.copytree(ROOT / "plugins/agent-logger", app, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    shutil.copytree(ROOT / "libs/installer-engine", candidate / "libs/installer-engine",
                    dirs_exist_ok=True, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    for name in (
        "agent-procutil", "configuration-layers", "config-migrate", "dropin-registry", "plugin-activation",
        "plugin-resolve", "single-instance-lease", "update-driver", "zdd",
    ):
        shutil.copytree(ROOT / "libs" / name, candidate / "libs" / name,
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
    report = materialize_uv_editable_ref_into(
        source_consumer_dir=app, dest_consumer_dir=app, canonical_root=candidate,
    )
    assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    legacy = _seal(app)
    report = applications.materialize(candidate)
    assert len(report) == 2 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _seal(app) == legacy
    return candidate / "apps/agent-logger"


def test_unselected_source_app_preserves_the_ordinary_path_dependency(
    candidate: Path, embedding_app: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(applications, "_EMBEDDED_SOURCE_APPS", {"agent-logger"})
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    output = candidate / "apps" / embedding_app.name
    assert (output / "pyproject.toml").read_bytes() == (embedding_app / "pyproject.toml").read_bytes()
    assert (output / "libs/alpha/src/alpha_lib/__init__.py").is_file()
    assert not (output / "src/alpha_lib").exists()


def test_future_frozen_input_app_is_not_emitted_without_one_process_owner(
    candidate: Path, embedding_app: Path,
) -> None:
    _write(embedding_app, "scripts/installer_source_build.py", "raise AssertionError('must stay inert')\n")
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "exactly one canonical agent-procutil" in line for line in report)
    assert not (candidate / "apps" / embedding_app.name).exists()


def test_frozen_input_package_without_project_metadata_fails_only_its_application(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _write(plugin, "scripts/installer_source_build.py", "raise AssertionError('must stay inert')\n")
    _write(plugin, "libs/beta/pyproject.toml", '[build-system]\nrequires = ["setuptools"]\n')
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "no ordinary project name" in line for line in report), report
    assert not (candidate / "apps/agent-example").exists()
    assert (candidate / "apps/worktree-manager/pyproject.toml").is_file()


@pytest.mark.parametrize("also_in", ["src", "libs/alpha/src"])
def test_retained_process_owner_import_cannot_also_be_embedded(
    candidate: Path, embedding_app: Path, also_in: str,
) -> None:
    manifest = embedding_app / "pyproject.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "[tool.uv.sources]\n", '[tool.uv.sources]\nagent-procutil = {path = "libs/agent-procutil"}\n',
    ), encoding="utf-8")
    owner = embedding_app / "libs/agent-procutil"
    _write(owner, "pyproject.toml", (
        '[build-system]\nrequires = ["setuptools>=83"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "agent-procutil"\nversion = "1"\nrequires-python = ">=3.11"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
    ))
    _write(owner, "src/agent_procutil/__init__.py", "VALUE = 'owned'\n")
    _write(embedding_app, f"{also_in}/agent_procutil/__init__.py", "VALUE = 'duplicate'\n")
    shutil.copytree(owner, candidate / "libs/agent-procutil")
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "package collides: agent_procutil" in line for line in report), report
    assert not (candidate / "apps/agent-example").exists()


@pytest.fixture
def emitted_index(candidate: Path) -> Path:
    from materialize_main import materialize_uv_editable_ref_into

    app = candidate / "plugins/agent-index"
    shutil.copytree(ROOT / "plugins/agent-index", app, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    shutil.copyfile(ROOT / "fleet-manager/pyproject.toml", candidate / "fleet-manager/pyproject.toml")
    shutil.copytree(ROOT / "libs/installer-engine", candidate / "libs/installer-engine",
                    dirs_exist_ok=True, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    for name in ("agent-procutil", "configuration-layers", "dropin-registry", "single-instance-lease",
                 "update-driver", "zdd"):
        shutil.copytree(ROOT / "libs" / name, candidate / "libs" / name,
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
    report = materialize_uv_editable_ref_into(
        source_consumer_dir=app, dest_consumer_dir=app, canonical_root=candidate,
    )
    assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    before = _seal(app)
    report = applications.materialize(candidate)
    assert len(report) == 2 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _seal(app) == before
    return candidate / "apps/agent-index"


def _materialized_plugin(candidate: Path, name: str, *, packaged_assets: bool = False) -> Path:
    from materialize_launch_wrapper_assets import materialize_into
    from materialize_main import materialize_uv_editable_ref_into

    source = ROOT / "plugins" / name
    app = candidate / "plugins" / name
    shutil.copytree(source, app, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    shutil.copytree(ROOT / "libs/installer-engine", candidate / "libs/installer-engine",
                    dirs_exist_ok=True, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    report = materialize_uv_editable_ref_into(source_consumer_dir=source, dest_consumer_dir=app, canonical_root=ROOT)
    assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    if packaged_assets:
        report = materialize_into(source_consumer_dir=source, dest_consumer_dir=app, canonical_root=ROOT)
        assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    for entry in (app / "libs").iterdir():
        target = candidate / "libs" / entry.name / "pyproject.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry / "pyproject.toml", target)
    return app


def _emit_materialized_plugin(candidate: Path, name: str, *, packaged_assets: bool = False) -> Path:
    app = _materialized_plugin(candidate, name, packaged_assets=packaged_assets)
    legacy = _seal(app)
    report = applications.materialize(candidate)
    assert len(report) == 2 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _seal(app) == legacy
    return candidate / "apps" / name


@pytest.fixture
def emitted_bridge(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-bridge", packaged_assets=True)


@pytest.fixture
def emitted_codespaces(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-codespaces")


@pytest.fixture
def emitted_containers(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-containers")


@pytest.fixture
def emitted_machines(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-machines")


@pytest.fixture
def emitted_mcp(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-mcp")


def test_mcp_relocation_keeps_headed_driver_separate(
    candidate: Path, emitted_mcp: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-mcp"
    emitted_mcp.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    manifest = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))
    project = manifest["project"]
    assert project["optional-dependencies"]["headed"] == ["agent-copilot-driver-core"]
    assert "agent-copilot-driver-core" not in project["dependencies"]
    assert "agent-procutil[retirement-custody]" in project["dependencies"]
    assert set(manifest["tool"]["uv"]["sources"]) == {
        "agent-copilot-driver-core", "agent-procutil", "agent-repository-policy",
        "agent-single-instance-lease", "agent-zdd",
    }
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_mcp/decorators/harness.js",
            "agent_mcp/incoming-contract.json",
            "configuration_layers/__init__.py",
            "credential_relay/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_remote_driver/", "repository_policy/", "agent_procutil/")) for name in names)


@pytest.fixture
def emitted_vault(candidate: Path) -> Path:
    fleet = candidate / "fleet-manager/pyproject.toml"
    shutil.copyfile(ROOT / "fleet-manager/pyproject.toml", fleet)
    return _emit_materialized_plugin(candidate, "agent-vault")


def test_vault_relocation_preserves_process_extra_and_entry_points(
    candidate: Path, emitted_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-vault"
    emitted_vault.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == ["agent-procutil", "zdd"]
    project = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    original = tomllib.loads(
        (ROOT / "plugins/agent-vault/pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert "agent-procutil[retirement-custody]" in project["dependencies"]
    for extra in ("cache", "kek", "ssh"):
        assert project["optional-dependencies"][extra] == original["optional-dependencies"][extra]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "configuration_layers/__init__.py",
            "credential_relay/__init__.py",
            "agent_vault/registry_credential.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "zdd/", "fleet_manager/")) for name in names)
        entry_points = next(name for name in names if name.endswith(".dist-info/entry_points.txt"))
        entries = archive.read(entry_points).decode()
        assert "docker-credential-agent-vault = agent_vault.registry_credential:main" in entries
        assert "[agent_vault.extensions]\ncore-delegation = agent_vault.core_ext:register" in entries


def test_machines_relocation_retains_flat_context_and_embeds_readiness(
    candidate: Path, emitted_machines: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-machines"
    emitted_machines.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "installation-context", "zdd",
    ]
    project = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))
    assert "agent-installation-context" in project["project"]["dependencies"]
    assert project["tool"]["uv"]["sources"]["agent-installation-context"]["path"] == "libs/installation-context"
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_machines/health-collection-v1.json",
            "agent_machines/installation-repair-v1.json",
            "installer_readiness/graph.py",
            "machine_transport/__init__.py",
        } <= names
        assert "installation_context.py" not in names
        assert not any(name.startswith(("agent_procutil/", "zdd/")) for name in names)


def test_machines_rejects_collision_with_retained_flat_module(candidate: Path) -> None:
    app = _materialized_plugin(candidate, "agent-machines")
    _write(app, "src/installation_context/__init__.py", "")
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "module collides: installation_context" in line for line in report), report
    assert not (candidate / "apps/agent-machines/pyproject.toml").exists()


@pytest.fixture
def emitted_remote_driver(candidate: Path) -> Path:
    return _emit_materialized_plugin(candidate, "agent-remote-driver", packaged_assets=True)


def test_remote_driver_relocation_preserves_connector_and_optional_sdk(
    candidate: Path, emitted_remote_driver: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-driver"
    emitted_remote_driver.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "repository-policy", "zdd",
    ]
    project = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "agent-copilot-driver-core[sdk]" not in project["optional-dependencies"]["sdk"]
    assert any(item.startswith("github-copilot-sdk") for item in project["optional-dependencies"]["sdk"])
    assert not any(item.startswith("github-copilot-sdk") for item in project["dependencies"])
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_remote_driver_app/_runtime_assets/extensions/agent-remote-driver/native-connector.json",
            "agent_remote_driver_app/_runtime_assets/extensions/agent-remote-driver/core/native-connector.mjs",
            "agent_remote_driver/bridge_extension/native-connector.mjs",
            "agent_remote_driver/headed/acp-adapter.mjs",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "repository_policy/", "zdd/")) for name in names)


@pytest.fixture
def emitted_dispatch(candidate: Path) -> Path:
    app = _materialized_plugin(candidate, "agent-dispatch", packaged_assets=True)
    service = candidate / "services/dispatch"
    shutil.copytree(ROOT / "services/dispatch", service, ignore=shutil.ignore_patterns("tests"))
    sibling = candidate / "plugins/agent-pull-requests/pyproject.toml"
    sibling.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "plugins/agent-pull-requests/pyproject.toml", sibling)
    legacy = _seal(app), _seal(service)
    report = applications.materialize(candidate)
    assert len(report) == 3 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert (_seal(app), _seal(service)) == legacy
    return candidate / "apps/agent-dispatch"


@pytest.fixture
def emitted_pull_requests(candidate: Path) -> Path:
    from materialize_main import materialize_uv_editable_ref_into

    app = _materialized_plugin(candidate, "agent-pull-requests")
    service = candidate / "services/pr"
    shutil.copytree(ROOT / "services/pr", service, ignore=shutil.ignore_patterns("tests"))
    fleet = candidate / "fleet-manager"
    shutil.copytree(ROOT / "fleet-manager", fleet, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("tests", "__pycache__"))
    report = materialize_uv_editable_ref_into(
        source_consumer_dir=ROOT / "fleet-manager", dest_consumer_dir=fleet, canonical_root=ROOT,
    )
    assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    for component in ("fleet-manager", "pr-service"):
        for asset in injected_resources(component, ROOT).values():
            target = candidate / asset.relative_to(ROOT)
            if not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(asset, target)
    legacy = _seal(app), _seal(service), _seal(fleet)
    report = applications.materialize(candidate)
    assert len(report) == 4 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert (_seal(app), _seal(service), _seal(fleet)) == legacy
    return candidate / "apps/agent-pull-requests"


@pytest.fixture
def emitted_ssh(candidate: Path) -> Path:
    from materialize_main import materialize_uv_editable_ref_into

    app = _materialized_plugin(candidate, "agent-ssh")
    for relative in ("fleet-manager", "services/ssh"):
        shutil.copytree(ROOT / relative, candidate / relative, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
        report = materialize_uv_editable_ref_into(
            source_consumer_dir=ROOT / relative, dest_consumer_dir=candidate / relative, canonical_root=ROOT,
        )
        assert report and all(line.startswith("OK") for line in report), "\n".join(report)
    for component in ("fleet-manager", "ssh-service"):
        for asset in injected_resources(component, ROOT).values():
            target = candidate / asset.relative_to(ROOT)
            if not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(asset, target)
    legacy = _seal(app), _seal(candidate / "services/ssh")
    report = applications.materialize(candidate)
    assert len(report) == 4 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert (_seal(app), _seal(candidate / "services/ssh")) == legacy
    return candidate / "apps/agent-ssh"


def test_ssh_client_relocation_preserves_separate_service_source(
    candidate: Path, emitted_ssh: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = candidate / "apps/agent-ssh-service"
    service_tree = _tree(service)
    assert "libs/fleet-manager/src/fleet_manager/__init__.py" in service_tree
    baseline = tmp_path / "opted-in"
    (candidate / "apps").rename(baseline)
    with monkeypatch.context() as previous:
        previous.setattr(applications, "_EMBEDDED_SOURCE_APPS", applications._EMBEDDED_SOURCE_APPS - {"agent-ssh"})
        report = applications.materialize(candidate)
    assert len(report) == 4 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _tree(service) == service_tree

    relocated = tmp_path / "relocated-ssh"
    (baseline / emitted_ssh.name).rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == ["agent-procutil", "zdd"]
    manifest = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["optional-dependencies"]["fleet"] == []
    assert {"file": "src/ssh_manager/__init__.py"} in manifest["tool"]["uv"]["cache-keys"]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_ssh/health-observation-v1.json",
            "fleet_contracts/__init__.py",
            "ssh_manager/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "zdd/", "fleet_manager/")) for name in names)


def test_pull_requests_relocates_without_rewriting_the_service_sibling(
    candidate: Path, emitted_pull_requests: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = candidate / "apps/agent-pull-requests-service"
    carried = service / "libs/agent-pull-requests"
    assert (service / "libs/fleet-manager/src/fleet_manager/__init__.py").is_file()
    assert not (carried / "src/pr_filters").exists()
    opted_in_service = _tree(service)
    opted_in = tmp_path / "opted-in"
    (candidate / "apps").rename(opted_in)
    with monkeypatch.context() as baseline:
        baseline.setattr(applications, "_EMBEDDED_SOURCE_APPS",
                          applications._EMBEDDED_SOURCE_APPS - {"agent-pull-requests"})
        report = applications.materialize(candidate)
    assert len(report) == 4 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _tree(service) == opted_in_service

    relocated = tmp_path / "relocated-pull-requests"
    (opted_in / emitted_pull_requests.name).rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "pr-filters", "zdd",
    ]
    project = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["optional-dependencies"]["fleet"] == []
    assert "agent-pr-filters" in project["dependencies"]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_pull_requests/metadata/consumer-telemetry-contract.json",
            "work_coalescing_singleton/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "pr_filters/", "zdd/", "fleet_manager/")) for name in names)


def test_dispatch_source_app_relocates_without_rewriting_the_service_sibling(
    candidate: Path, emitted_dispatch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = candidate / "apps/agent-dispatch-service"
    carried = service / "libs/agent-dispatch"
    source = candidate / "plugins/agent-dispatch"
    assert (carried / "src/agent_dispatch/client.py").read_bytes() == (
        source / "src/agent_dispatch/client.py"
    ).read_bytes()
    carried_sources = tomllib.loads((carried / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["sources"]
    assert (carried / carried_sources["agent-configuration-layers"]["path"]
            / "src/configuration_layers/__init__.py").is_file()
    assert not (carried / "src/configuration_layers").exists()

    opted_in_service = _tree(service)
    opted_in = tmp_path / "opted-in"
    (candidate / "apps").rename(opted_in)
    with monkeypatch.context() as baseline:
        baseline.setattr(applications, "_EMBEDDED_SOURCE_APPS",
                          applications._EMBEDDED_SOURCE_APPS - {"agent-dispatch"})
        report = applications.materialize(candidate)
    assert len(report) == 3 and all(line.startswith("OK") for line in report), "\n".join(report)
    assert _tree(service) == opted_in_service

    relocated = tmp_path / "relocated-dispatch"
    (opted_in / emitted_dispatch.name).rename(relocated)
    original = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == ["agent-procutil", "zdd"]
    optional = tomllib.loads(
        (relocated / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["optional-dependencies"]
    assert optional["replay"] == []
    assert optional["mcp"] == original["optional-dependencies"]["mcp"]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_dispatch/identities/goal-driven.identity.md",
            "agent_dispatch/service_launchers/bootstrap-capture.exe",
            "configuration_layers/__init__.py",
            "repository_policy/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "zdd/")) for name in names)


def test_containers_source_app_keeps_provider_role_optional_after_relocation(
    candidate: Path, emitted_containers: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-containers"
    emitted_containers.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "repository-policy", "zdd",
    ]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_containers/metadata/consumer-telemetry-contract.json",
            "plugin_activation/__init__.py",
            "ssh_manager/__init__.py",
            "venue_copilot/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "repository_policy/", "zdd/")) for name in names)
        assert any(name.endswith("/share/copilot-extensions/agent_containers/readiness-isolation.json")
                   for name in names)
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        requirements = archive.read(metadata).decode().splitlines()
        assert {
            "Requires-Dist: agent-repository-policy",
            "Requires-Dist: agent-procutil",
            'Requires-Dist: paramiko>=4.0.0; extra == "provider-exec"',
        } <= set(requirements)
        assert sum(row.startswith("Requires-Dist: paramiko") for row in requirements) == 1


def test_codespaces_source_app_builds_with_venue_code_and_helper_assets(
    candidate: Path, emitted_codespaces: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-codespaces"
    emitted_codespaces.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "repository-policy", "zdd",
    ]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_codespaces/codespace_assets/ado-auth-helper-relay",
            "agent_codespaces/codespace_assets/ado-auth-helper-wrapper",
            "agent_codespaces/codespace_assets/auth-error-policy.instructions.md",
            "ssh_manager/__init__.py",
            "venue_copilot/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "repository_policy/", "zdd/")) for name in names)
        assert any(name.endswith("/share/copilot-extensions/agent_codespaces/readiness-isolation.json")
                   for name in names)
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        requirements = archive.read(metadata).decode().splitlines()
        assert {"Requires-Dist: agent-repository-policy", "Requires-Dist: agent-procutil"} <= set(requirements)
        assert not any(row.startswith("Requires-Dist: agent-venue-copilot") for row in requirements)


def test_bridge_source_app_builds_with_transport_and_receiving_assets(
    candidate: Path, emitted_bridge: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-bridge"
    emitted_bridge.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == [
        "agent-procutil", "repository-policy", "zdd",
    ]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = set(archive.namelist())
        assert {
            "agent_bridge/ui_static/index.html",
            "agent_bridge/receiving_assets/plugins/agent-remote-driver/bin/control-session.mjs",
            "machine_transport/__init__.py",
            "agent_remote_driver/bridge_extension/native-connector.mjs",
            "ssh_manager/__init__.py",
        } <= names
        assert not any(name.startswith(("agent_procutil/", "repository_policy/", "zdd/")) for name in names)
        assert any(name.endswith("/share/copilot-extensions/agent_bridge/readiness-isolation.json") for name in names)
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        requirements = archive.read(metadata).decode().splitlines()
        assert "Requires-Dist: agent-procutil[metrics]" in requirements
        assert "Requires-Dist: agent-repository-policy" in requirements
        assert not any(row.startswith("Requires-Dist: agent-machine-transport") for row in requirements)


def test_index_source_app_embeds_libraries_without_promoting_host_dependencies(
    candidate: Path, emitted_index: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-index"
    emitted_index.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == ["agent-procutil", "zdd"]
    project = tomllib.loads((relocated / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert set(project["dependencies"]) == {"agent-procutil", "agent-zdd", "httpx>=0.27", "pyyaml>=6.0"}
    assert "lancedb" in project["optional-dependencies"]["store"]
    assert "uvicorn>=0.52.3" in project["optional-dependencies"]["server"]
    assert project["optional-dependencies"]["fleet"] == []
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        names = archive.namelist()
        assert {"agent_index/__main__.py", "configuration_layers/__init__.py"} <= set(names)
        assert not any(name.startswith(("agent_procutil/", "zdd/")) for name in names)
        assert any(name.endswith("/share/copilot-extensions/agent_index/readiness-isolation.json") for name in names)


def test_logger_builds_with_embedded_libraries_after_relocation(
    candidate: Path, emitted_logger: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    relocated = tmp_path / "relocated-logger"
    emitted_logger.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    assert sorted(path.name for path in (relocated / "libs").iterdir()) == ["agent-procutil", "zdd"]
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    backend = importlib.import_module("setuptools.build_meta")
    with zipfile.ZipFile(wheels / backend.build_wheel(str(wheels))) as archive:
        assert {
            "agent_logger/__init__.py",
            "configuration_layers/__init__.py",
            "single_instance_lease/operation.sh",
        } <= set(archive.namelist())
        metadata = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        assert not any(name.startswith(("agent_procutil/", "zdd/")) for name in archive.namelist())
        assert {row for row in archive.read(metadata).decode().splitlines()
                if row.startswith("Requires-Dist: agent-")} == {
            "Requires-Dist: agent-procutil", 'Requires-Dist: agent-zdd; sys_platform == "win32"',
        }


@pytest.mark.parametrize("emitter", [
    "emitted_logger", "emitted_index", "emitted_bridge", "emitted_codespaces", "emitted_containers",
    "emitted_dispatch", "emitted_machines", "emitted_pull_requests", "emitted_remote_driver", "emitted_ssh",
    "emitted_vault", "emitted_mcp",
])
@pytest.mark.parametrize("owner_declared", [True, False], ids=["repaired-graph", "previous-graph"])
def test_actual_installer_loads_process_ownership_from_frozen_relocated_source(
    candidate: Path, tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    emitter: str, owner_declared: bool,
) -> None:
    if not owner_declared:
        import source_application_embedding

        monkeypatch.setattr(source_application_embedding, "verify_installer_process_owner", lambda *_args: None)
        retained = source_application_embedding._retained_source_closure
        # The separately retained Driver also points at procutil in the MCP fixture.
        omitted = {"agent-procutil", "agent-zdd", "agent-copilot-driver-core"}
        monkeypatch.setattr(source_application_embedding, "_retained_source_closure",
                            lambda *args: retained(*args) - omitted)
    emitted: Path = request.getfixturevalue(emitter)
    relocated = tmp_path / emitted.name
    emitted.rename(relocated)
    candidate.rename(tmp_path / "concealed")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", (
            "import sys; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); sys.path.insert(1, sys.argv[2]); "
            "import installer_engine as engine; "
            "inputs = engine.freeze_inputs(Path(sys.argv[3]), Path(sys.argv[4])); "
            "owner = engine._procutil(inputs); "
            "expected = inputs.plugin / 'libs/agent-procutil/src/agent_procutil/__init__.py'; "
            "assert Path(owner.__file__).resolve() == expected.resolve(); "
            "assert callable(owner.spawn_sync_in_kill_on_close_job)"
        ), str(ROOT / "libs/installer-engine"), str(ROOT / "libs/versioned-runtime"),
         str(relocated), str(tmp_path / "frozen")],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if owner_declared:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "Runtime inputs do not declare the canonical agent-procutil dependency" in result.stderr


def _assert_staged_bridge_lifecycle(
    slot: Path, home: Path, environment: dict[str, str], tmp_path: Path,
) -> None:
    log = tmp_path / "bridge.log"
    env = {
        **environment,
        "AGENT_BRIDGE_CONFIG_DIR": str(home / "bridge-config"),
        "AGENT_BRIDGE_INSTALL_DIR": str(slot.parent.parent),
        "AGENT_BRIDGE_DYNAMIC_PORT": "1",
    }
    opener = build_opener(ProxyHandler({}))
    with log.open("wb") as output, subprocess.Popen(
        [str(slot / ".venv/bin/python"), "-I", "-u", "-m", "agent_bridge",
         "start", "--bind", "127.0.0.1", "--passive", "--idle-shutdown", "10"],
        cwd=home, env=env, stdout=output, stderr=subprocess.STDOUT,
    ) as child:
        try:
            deadline = time.monotonic() + 30
            while child.poll() is None and time.monotonic() < deadline:
                match = re.search(r"Starting on 127\.0\.0\.1:(\d+)", log.read_text(errors="replace"))
                if match:
                    try:
                        with opener.open(f"http://127.0.0.1:{match[1]}/health?probe=liveness", timeout=1) as response:
                            health = json.load(response)
                    except OSError:
                        pass
                    else:
                        assert health["status"] == "ok" and health["service"] == "agent-bridge"
                        break
                time.sleep(0.1)
            else:
                pytest.fail(log.read_text(errors="replace"))
            assert child.wait(timeout=25) == 0, log.read_text(errors="replace")
        finally:
            if child.poll() is None:
                child.kill()


def _assert_staged_bridge_bundles(slot: Path, home: Path, environment: dict[str, str]) -> None:
    result = processes.run(
        [str(slot / ".venv/bin/python"), "-I", "-c", (
            "from pathlib import Path; from zipfile import ZipFile; "
            "from agent_bridge.portable_policy import policy_sources; "
            "from agent_bridge.session_host.bundle import build_session_host_bundle; "
            "policy = dict(policy_sources()); "
            "bundle, _ = build_session_host_bundle(Path('bundles')); "
            "archive = ZipFile(bundle); "
            "assert all(archive.read(name) == data for name, data in policy.items()); "
            "assert policy['licenses/agent-repository-policy-0.txt']; "
            "assert policy['licenses/PyYAML-0.txt']"
        )],
        cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("name", "emitter", "selector_var"), [
    ("agent-logger", "emitted_logger", "QUALIFY_LOGGER_SOURCE_STAGE"),
    ("agent-index", "emitted_index", "QUALIFY_INDEX_SOURCE_STAGE"),
    ("agent-bridge", "emitted_bridge", "QUALIFY_BRIDGE_SOURCE_STAGE"),
    ("agent-codespaces", "emitted_codespaces", "QUALIFY_CODESPACES_SOURCE_STAGE"),
    ("agent-containers", "emitted_containers", "QUALIFY_CONTAINERS_SOURCE_STAGE"),
    ("agent-dispatch", "emitted_dispatch", "QUALIFY_DISPATCH_SOURCE_STAGE"),
    ("agent-machines", "emitted_machines", "QUALIFY_MACHINES_SOURCE_STAGE"),
    ("agent-mcp", "emitted_mcp", "QUALIFY_MCP_SOURCE_STAGE"),
    ("agent-pull-requests", "emitted_pull_requests", "QUALIFY_PULL_REQUESTS_SOURCE_STAGE"),
    ("agent-remote-driver", "emitted_remote_driver", "QUALIFY_REMOTE_DRIVER_SOURCE_STAGE"),
    ("agent-ssh", "emitted_ssh", "QUALIFY_SSH_SOURCE_STAGE"),
    ("agent-vault", "emitted_vault", "QUALIFY_VAULT_SOURCE_STAGE"),
])
def test_emitted_app_stages_and_runs_without_changing_selection(
    candidate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest, name: str, emitter: str, selector_var: str,
) -> None:
    if os.name != "posix" or os.environ.get(selector_var) != "1":
        pytest.skip("opt-in POSIX source-stage qualification with a managed UV interpreter and package feed")
    emitted: Path = request.getfixturevalue(emitter)
    uv = shutil.which("uv")
    shell = shutil.which("sh")
    assert uv is not None and shell is not None
    assert all(line.startswith("OK") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="b" * 40,
    ))
    identity = json.loads((emitted / "runtime-source.json").read_text(encoding="utf-8"))
    home = tmp_path / "h"
    app_root = home / ".copilot-extensions/apps" / name
    slot = app_root / "versions" / identity["runtime_version"]
    slot.parent.mkdir(parents=True)
    emitted.rename(slot)
    candidate.rename(tmp_path / "concealed")
    selector = app_root / "current-version"
    selector.write_bytes(b"0.9\n")
    foreign = tmp_path / "foreign-venv"
    _write(foreign, "untouched", "unrelated environment")
    before = _seal(foreign)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(foreign))
    environment = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "XDG_CONFIG_HOME": str(home / "config"), "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never",
    }
    if name == "agent-vault":
        environment = {key: value for key, value in environment.items() if not key.startswith("AGENT_VAULT_")}
    staged = _run_entry(
        slot / "bin/setup", "--stage", executable=shell, shell="sh",
        cwd=home, environment=environment, timeout=120,
    )
    assert staged.returncode == 0, staged.stderr
    assert json.loads(staged.stdout)["state"] == "staged"
    entry_args = ("service", "--support-json") if name == "agent-remote-driver" else (
        ("version",) if name in {"agent-codespaces", "agent-containers"} else ("--version",)
    )
    if name == "agent-vault":
        entry_args = ("invocation-contract", "--json")
    launched = _run_entry(
        slot / name, *entry_args, executable=shell, shell="sh",
        cwd=home, environment=environment, timeout=30,
    )
    assert launched.returncode == 0, launched.stderr
    if name == "agent-index":
        from packaging.version import Version

        project = tomllib.loads((slot / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        assert Version(launched.stdout.strip()) == Version(project["version"])
        client_only = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c",
             "import importlib.util; assert all(importlib.util.find_spec(p) is None "
             "for p in ('lancedb', 'numpy', 'uvicorn'))"],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert client_only.returncode == 0, client_only.stderr
    elif name == "agent-remote-driver":
        assert json.loads(launched.stdout)["contract"] == "copilot-driver.service.commands"
    elif name == "agent-vault":
        assert json.loads(launched.stdout)["schema"] == "agent-vault.invocation"
        assert not (home / ".agent-vault").exists()
    else:
        assert name in launched.stdout
    if name == "agent-bridge":
        _assert_staged_bridge_bundles(slot, home, environment)
        _assert_staged_bridge_lifecycle(slot, home, environment, tmp_path)
    if name == "agent-codespaces":
        help_result = _run_entry(
            slot / name, "--help", executable=shell, shell="sh",
            cwd=home, environment=environment, timeout=30,
        )
        assert help_result.returncode == 0 and "copilot" in help_result.stdout, help_result.stderr
        receiving = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from io import BytesIO; from zipfile import ZipFile; "
                "from agent_codespaces.portable_mux_launch import build_receiving_policy_check; "
                "from repository_policy.receiving import build_receiving_policy_archive; "
                "assert callable(build_receiving_policy_check); "
                "_, payload = build_receiving_policy_archive(); "
                "with_archive = ZipFile(BytesIO(payload)); "
                "assert with_archive.read('licenses/agent-repository-policy-0.txt'); "
                "assert with_archive.read('licenses/PyYAML-0.txt')"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert receiving.returncode == 0, receiving.stderr
    if name == "agent-containers":
        _write(home, "fixture-fleet.yaml", "fleets:\n  sample:\n    image: fixture\n")
        local = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from importlib.util import find_spec; from io import BytesIO; "
                "from pathlib import Path; from zipfile import ZipFile; "
                "from agent_containers.plugin_config import load_fragment; "
                "from agent_containers.hosting_policy import require_portable_hosting; "
                "from repository_policy.receiving import build_receiving_policy_archive; "
                "fragment = load_fragment('fixture', Path('fixture-fleet.yaml')); "
                "assert fragment.fleets == {'sample': {'image': 'fixture'}}; "
                "assert callable(require_portable_hosting); assert find_spec('paramiko') is None; "
                "_, payload = build_receiving_policy_archive(); archive = ZipFile(BytesIO(payload)); "
                "assert archive.read('licenses/agent-repository-policy-0.txt'); "
                "assert archive.read('licenses/PyYAML-0.txt')"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert local.returncode == 0, local.stderr
    if name == "agent-dispatch":
        client = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from importlib.util import find_spec; "
                "from httpx import MockTransport, Response; "
                "from agent_dispatch.client import DispatchClient; "
                "assert find_spec('agent_dispatch_service') is None; "
                "assert find_spec('mcp') is None\n"
                "def reply(request):\n"
                "    assert request.method == 'GET' and request.url.path == '/tasks'\n"
                "    assert request.url.params['repo'] == 'fixture'\n"
                "    return Response(200, json=[{'id': 'fixture-task'}])\n"
                "with DispatchClient('http://127.0.0.1', transport=MockTransport(reply)) as client:\n"
                "    assert client.list(repo='fixture') == [{'id': 'fixture-task'}]\n"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert client.returncode == 0, client.stderr
    if name == "agent-pull-requests":
        local = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from importlib.util import find_spec; "
                "from agent_pull_requests.github_contract import parse_repo_slug; "
                "from agent_pull_requests.standalone_worktree import canonical_provider_authority; "
                "assert parse_repo_slug('example/project') == ('example', 'project'); "
                "assert canonical_provider_authority('github', 'https://api.github.com') == 'https://github.com'; "
                "assert all(find_spec(p) is None for p in ('agent_pull_requests_service', 'fleet_manager'))"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert local.returncode == 0, local.stderr
    if name == "agent-machines":
        local = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from importlib.metadata import distribution; from pathlib import Path; "
                "import installation_context; from installer_readiness import graph; "
                "owner = distribution('agent-installation-context'); "
                "expected = owner.locate_file('installation_context.py'); "
                "assert Path(installation_context.__file__).resolve() == Path(expected).resolve(); "
                "assert graph.normalize_source is installation_context.normalize_source"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert local.returncode == 0, local.stderr
    if name == "agent-mcp":
        base = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c",
             "from importlib.util import find_spec; assert find_spec('agent_remote_driver') is None"],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert base.returncode == 0, base.stderr
        headed = home / "headed-env"
        extra_environment = {**environment, "UV_PROJECT_ENVIRONMENT": str(headed)}
        synced = processes.run(
            [uv, "sync", "--project", str(slot), "--python", str(slot / ".venv/bin/python"),
             "--no-dev", "--extra", "headed"],
            cwd=home, env=extra_environment, text=True, deadline=time.monotonic() + 120,
        )
        assert synced.returncode == 0, synced.stderr
        import_only = processes.run(
            [str(headed / "bin/python"), "-I", "-c", (
                "from importlib.metadata import distribution; from pathlib import Path; "
                "from agent_remote_driver.headed import launcher; "
                "owner = distribution('agent-copilot-driver-core'); "
                "assert Path(launcher.__file__).resolve() == "
                "Path(owner.locate_file('agent_remote_driver/headed/launcher.py')).resolve()"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert import_only.returncode == 0, import_only.stderr
    if name == "agent-remote-driver":
        local = processes.run(
            [str(slot / ".venv/bin/python"), "-I", "-c", (
                "from importlib.util import find_spec; from pathlib import Path; from zipfile import ZipFile; "
                "import agent_remote_driver_app as app; "
                "from agent_remote_driver_app.connector import _assets; "
                "from agent_remote_driver.session_host.bundle import build_session_host_bundle; "
                "assert find_spec('copilot') is None; "
                "assets = _assets(Path(app.__file__).parent / '_runtime_assets'); "
                "assert assets['extensions/agent-remote-driver/native-connector.json']; "
                "bundle, _ = build_session_host_bundle(Path('bundles')); archive = ZipFile(bundle); "
                "assert archive.read('licenses/agent-repository-policy-0.txt'); "
                "assert archive.read('licenses/PyYAML-0.txt')"
            )],
            cwd=home, env=environment, text=True, deadline=time.monotonic() + 30,
        )
        assert local.returncode == 0, local.stderr
        assert not (app_root / "connector-marketplace").exists()
    if name == "agent-ssh":
        registry = home / "registry.json"
        registry.write_text(json.dumps({"transport": "direct", "machines": [
            {"name": "fixture", "hostname": "fixture.example.invalid", "user": "example"},
        ]}), encoding="utf-8")
        recipe = home / "module.yaml"
        shutil.copyfile(ROOT / "plugins/agent-ssh/contract/examples/direct.module.yaml", recipe)
        local = _run_entry(
            slot / name, "emit-profile", str(registry), "--module", str(recipe), "--print",
            executable=shell, shell="sh", cwd=home, environment=environment, timeout=30,
        )
        assert local.returncode == 0, local.stderr
        assert "Host fixture\n" in local.stdout and "HostName fixture.example.invalid" in local.stdout
        assert not (home / ".ssh").exists()
    assert selector.read_bytes() == b"0.9\n"
    assert _seal(foreign) == before


def test_opted_in_application_rejects_ambiguous_library_identity(
    candidate: Path, embedding_app: Path,
) -> None:
    shutil.copytree(candidate / "libs/alpha", candidate / "libs/another-alpha")
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "known first-party libraries" in line for line in report), report
    assert not (candidate / "apps" / embedding_app.name).exists()


def test_opted_in_application_rejects_different_paths_for_one_distribution(
    candidate: Path, embedding_app: Path,
) -> None:
    shutil.copytree(embedding_app / "libs/beta", embedding_app / "libs/other-beta")
    manifest = embedding_app / "pyproject.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        'alpha-lib = {path = "libs/alpha"}',
        'alpha-lib = {path = "libs/alpha"}\nbeta-lib = {path = "libs/other-beta"}',
    ), encoding="utf-8")
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "multiple local paths" in line for line in report), report
    assert not (candidate / "apps" / embedding_app.name).exists()


def test_second_application_emits_beside_manager_with_its_nested_libraries(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    before = _tree(plugin)
    report = applications.materialize(candidate)
    assert len(report) == 2 and all(line.startswith("OK") for line in report), report
    emitted = candidate / "apps/agent-example"
    assert (emitted / "pyproject.toml").read_bytes() == before["pyproject.toml"]
    assert (emitted / "ready.json").read_bytes() == before["ready.json"]
    for library in ("alpha", "beta"):
        relative = f"libs/{library}/src/{library}_lib/__init__.py"
        assert (emitted / relative).read_bytes() == before[relative]
        assert (emitted / f"libs/{library}/pyproject.toml").read_bytes() == before[
            f"libs/{library}/pyproject.toml"
        ]
    assert (emitted / "MANIFEST.in").read_text() == "recursive-include src *\n"
    assert not (emitted / "setup.py").exists() and not (emitted / "_standalone_runtime_build.py").exists()
    for name in ("install.py", "runtime_application_qualification.py"):
        assert (emitted / name).read_bytes() == (
            candidate / "libs/installer-engine" / (
                "runtime_application_install.py" if name == "install.py" else name
            )
        ).read_bytes()
    assert all((emitted / name).is_file() for name in (
        "agent-example.ps1", "agent-example-tool.ps1", "install.ps1", "bin/setup.ps1",
    ))
    assert (emitted / ".python-version").read_text() == ">=3.11\n"
    assert _tree(plugin) == before
    assert sorted(line.rpartition(" (")[2].split(";")[0].rstrip(")") for line in report) == [
        "application source", "embedded application source",
    ]


def _release_scope(root: Path) -> None:
    _write(root, "tools/promotion-release-scope.json", json.dumps({
        "schema": "copilot-extensions.promotion-release-scope/v1",
        "release_roots": ["apps", "libs", "plugins", "tools", "worktree-manager"],
        "excluded": {},
    }))
    _write(root, "tools/promotion-release-scope-patterns.json", json.dumps({
        "schema": "copilot-extensions.promotion-release-scope-patterns/v1",
        "excluded_patterns": {"*/*/libs/*/tests": "tests inside a vendored library copy"},
    }))


def test_an_emitted_application_carries_exactly_what_promotion_releases(candidate: Path) -> None:
    import versioned_runtime_source as owner
    from promotion_release_scope import load_scope

    plugin = _add_plugin_application(candidate)
    _write(plugin, "libs/alpha/tests/test_alpha.py", "def test_alpha():\n    pass\n")
    _release_scope(candidate)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    emitted = candidate / "apps/agent-example"
    assert (emitted / "libs/alpha/src/alpha_lib/__init__.py").is_file()
    assert not (emitted / "libs/alpha/tests").exists()
    assert all(line.startswith("OK") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="b" * 40,
    ))
    scope = load_scope(candidate)
    assert scope is not None and all(
        scope.released(path.relative_to(candidate).as_posix())
        for path in emitted.rglob("*") if path.is_file()
    )
    assert owner.read_source_identity(emitted, "0.4.0", plugin="agent-example") is not None
    assert (plugin / "libs/alpha/tests/test_alpha.py").is_file()


def test_an_application_carrying_unreleased_paths_is_not_bound(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _write(plugin, "libs/alpha/tests/test_alpha.py", "def test_alpha():\n    pass\n")
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    _release_scope(candidate)
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    skipped = [line for line in bound if line.startswith("SKIP")]
    assert len(skipped) == 1 and "agent-example" in skipped[0], bound
    assert "outside the release scope" in skipped[0]
    assert not (candidate / "apps/agent-example/runtime-source.json").exists()


def test_an_application_carrying_a_link_is_not_bound(candidate: Path) -> None:
    _add_plugin_application(candidate)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    emitted = candidate / "apps/agent-example"
    try:
        (emitted / "linked.json").symlink_to(emitted / "pyproject.toml")
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    skipped = [line for line in bound if line.startswith("SKIP")]
    assert len(skipped) == 1 and "must not contain links" in skipped[0], bound
    assert not (emitted / "runtime-source.json").exists()


def _published(candidate: Path) -> tuple[Path, Path]:
    """A plugin whose application was emitted and bound to one source, as promotion does."""
    plugin = _add_plugin_application(candidate)
    _write(plugin, "skills/legacy/SKILL.md", "legacy only\n")
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    assert all(line.startswith("OK") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="b" * 40,
    ))
    return plugin, candidate / "apps/agent-example"


def test_a_published_application_replaces_its_project_byte_exactly(candidate: Path) -> None:
    plugin, emitted = _published(candidate)
    published = _tree(emitted)
    assert applications.adopt_published(
        candidate, plugin, source_commit="a" * 40, source_tree="b" * 40,
    ) == "agent-example"
    assert _tree(plugin) == published
    assert not (plugin / "skills").exists() and not (plugin / "application-source.json").exists()
    assert applications.adopt_published(
        candidate, plugin, source_commit="a" * 40, source_tree="b" * 40,
    ) is None


def test_a_project_that_has_not_opted_in_is_not_adopted(candidate: Path) -> None:
    plugin = candidate / "plugins/agent-legacy"
    _write(plugin, "pyproject.toml", '[project]\nname = "agent-legacy"\nversion = "1.0"\n')
    before = _tree(plugin)
    assert applications.adopt_published(
        candidate, plugin, source_commit="a" * 40, source_tree="b" * 40,
    ) is None
    assert _tree(plugin) == before


def _tamper_published(emitted: Path) -> None:
    (emitted / "ready.json").write_text('{"ready": false}\n', encoding="utf-8")


def _unbind_published(emitted: Path) -> None:
    (emitted / "runtime-source.json").unlink()


def _unpublish(emitted: Path) -> None:
    shutil.rmtree(emitted)


@pytest.mark.parametrize(("damage", "problem", "source"), [
    (_tamper_published, "does not match its source identity", ("a" * 40, "b" * 40)),
    (_unbind_published, "has no valid source identity", ("a" * 40, "b" * 40)),
    (_unpublish, "is not published", ("a" * 40, "b" * 40)),
    (lambda _emitted: None, "is bound to another source", ("c" * 40, "b" * 40)),
    (lambda _emitted: None, "is bound to another source", ("a" * 40, "c" * 40)),
])
def test_a_published_application_that_is_not_exact_is_refused(
    candidate: Path, damage: Callable[[Path], None], problem: str, source: tuple[str, str],
) -> None:
    plugin, emitted = _published(candidate)
    damage(emitted)
    before = _tree(plugin)
    with pytest.raises(ValueError, match=problem):
        applications.adopt_published(
            candidate, plugin, source_commit=source[0], source_tree=source[1],
        )
    assert _tree(plugin) == before


def test_finalized_main_adopts_an_application_bound_to_its_promotion_source(candidate: Path) -> None:
    plugin, emitted = _published(candidate)
    published = _tree(emitted)
    assert applications.adopt_published(
        candidate, plugin, source_commit="c" * 40, source_tree="d" * 40, bound=False,
    ) == "agent-example"
    assert _tree(plugin) == published


@pytest.mark.parametrize(("damage", "problem"), [
    (_tamper_published, "does not match its source identity"),
    (_unbind_published, "has no valid source identity"),
    (_unpublish, "is not published"),
])
def test_finalized_main_still_refuses_an_application_that_is_not_self_consistent(
    candidate: Path, damage: Callable[[Path], None], problem: str,
) -> None:
    plugin, emitted = _published(candidate)
    damage(emitted)
    before = _tree(plugin)
    with pytest.raises(ValueError, match=problem):
        applications.adopt_published(
            candidate, plugin, source_commit="c" * 40, source_tree="d" * 40, bound=False,
        )
    assert _tree(plugin) == before


def test_finalized_main_rebinding_recomputes_the_published_digest(candidate: Path) -> None:
    import published_application as published

    plugin, emitted = _published(candidate)
    promoted = json.loads((emitted / "runtime-source.json").read_text(encoding="utf-8"))["assembly_hash"]
    applications.adopt_published(
        candidate, plugin, source_commit="c" * 40, source_tree="d" * 40, bound=False,
    )
    owner, fingerprints = published._identity_owner()
    assert owner.assembly_hash(
        plugin, native_path=fingerprints.native_path, fingerprint=fingerprints.fingerprint_source,
    ) == promoted


@pytest.mark.parametrize("bound", [True, False], ids=["promotion", "finalized-main"])
@pytest.mark.parametrize("planted", [
    "__pycache__/module.txt", "module.pyc", "agent_example.egg-info/PKG-INFO",
    "build/lib/module.txt", "snapshot-provenance.json",
])
def test_a_published_application_carrying_content_its_digest_skips_is_refused(
    candidate: Path, planted: str, bound: bool,
) -> None:
    plugin, emitted = _published(candidate)
    _write(emitted, planted, "outside the digest\n")
    before = _tree(plugin)
    with pytest.raises(ValueError, match="carries content outside its source identity"):
        applications.adopt_published(
            candidate, plugin, source_commit="a" * 40 if bound else "c" * 40,
            source_tree="b" * 40 if bound else "d" * 40, bound=bound,
        )
    assert _tree(plugin) == before


def test_a_published_application_carrying_a_link_is_refused(candidate: Path) -> None:
    plugin, emitted = _published(candidate)
    try:
        (emitted / "linked.json").symlink_to(emitted / "ready.json")
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    before = _tree(plugin)
    with pytest.raises(ValueError, match="must not contain links"):
        applications.adopt_published(
            candidate, plugin, source_commit="a" * 40, source_tree="b" * 40,
        )
    assert _tree(plugin) == before


@pytest.mark.parametrize("linked", ["project", "ancestor"])
def test_a_project_reached_through_a_link_is_never_replaced(
    candidate: Path, tmp_path: Path, linked: str,
) -> None:
    plugin, _emitted = _published(candidate)
    target = plugin if linked == "project" else plugin.parent
    outside = tmp_path / "outside"
    shutil.move(target, outside)
    try:
        target.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    before = _tree(outside)
    with pytest.raises(ValueError, match="must not contain links"):
        applications.adopt_published(
            candidate, plugin, source_commit="a" * 40, source_tree="b" * 40,
        )
    assert _tree(outside) == before


def test_the_repository_projects_are_scanned_once_for_all_declared_applications(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_plugin_application(candidate)
    _add_plugin_application(candidate, "agent-other")
    scans: list[Path] = []
    original = applications._first_party

    def counted(root: Path) -> Any:
        scans.append(root)
        return original(root)

    monkeypatch.setattr(applications, "_first_party", counted)
    report = applications.materialize(candidate)
    assert len(report) == 3 and all(line.startswith("OK") for line in report), report
    assert len(scans) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "name", "extra-key", "package", "escaping-library", "missing-data-file", "escaping-data-file",
        "no-project", "setuptools-not-a-table", "generated-data-file",
    ],
)
def test_a_bad_application_is_skipped_without_blocking_the_others(
    candidate: Path, fault: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    if fault == "no-project":
        _write(plugin, "pyproject.toml", '[tool.setuptools.packages.find]\nwhere = ["src"]\n')
    elif fault == "setuptools-not-a-table":
        _write(plugin, "pyproject.toml", (
            '[project]\nname = "agent-example"\nversion = "0.4.0"\nrequires-python = ">=3.11"\n'
            '[project.scripts]\nagent-example = "agent_example.cli:main"\n'
            '[tool]\nsetuptools = "unsupported"\n'
        ))
    elif fault == "generated-data-file":
        _write(plugin, "install.py", "# a project file the emitted application must not replace\n")
        manifest = plugin / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace('["ready.json"]', '["install.py"]'))
    if fault == "missing-data-file":
        (plugin / "ready.json").unlink()
    elif fault == "escaping-data-file":
        _write(candidate, "ready.json", "{}\n")
        manifest = plugin / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace('["ready.json"]', '["../../ready.json"]'))
    if fault == "name":
        _write(plugin, "application-source.json", json.dumps({
            "schema": "copilot-extensions.application-source", "version": 1,
            "name": "agent-example-tool",
        }))
    elif fault == "extra-key":
        _write(plugin, "application-source.json", json.dumps({
            "schema": "copilot-extensions.application-source", "version": 1,
            "name": "agent-example", "extra": True,
        }))
    elif fault == "package":
        (plugin / "src/agent_example/__init__.py").unlink()
    elif fault == "escaping-library":
        _write(candidate, "outside/pyproject.toml", '[project]\nname = "outside"\nversion = "1"\n')
        _write(plugin, "libs/beta/pyproject.toml", (
            '[project]\nname = "beta-lib"\nversion = "1.0"\n'
            '[tool.uv.sources]\noutside = {path = "../../../../outside"}\n'
        ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "SKIP"], report
    assert (candidate / "apps/worktree-manager/pyproject.toml").is_file()
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


@pytest.mark.parametrize(
    ("name", "package", "extra"),
    [("agent-containers", "agent_containers", "_runtime_profile.py"), ("agent-worktrees", "agent_worktrees", None)],
)
def test_plugin_application_receives_the_complete_trusted_resource_map(
    name: str, package: str, extra: str | None,
) -> None:
    resources = applications._resources(ROOT / "plugins" / name, ROOT)
    expected = {f"{package}/{destination}" for destination in RUNTIME_RESOURCES.values()}
    if extra:
        expected.add(f"{package}/{extra}")
    assert expected <= set(resources)
    assert all(path.is_file() for path in resources.values())


def test_every_declared_application_is_bound_and_exported(candidate: Path) -> None:
    import versioned_runtime_source as owner

    _add_plugin_application(candidate)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    assert len(bound) == 2 and all(line.startswith("OK") for line in bound), bound
    identity = owner.read_source_identity(candidate / "apps/agent-example", "0.4.0", plugin="agent-example")
    assert identity is not None and identity.source_commit == "a" * 40
    assert applications.promotion_outputs(candidate) == ("apps/agent-example", "apps/worktree-manager")
    assert applications.retain_outputs(candidate, ("plugins/agent-example",)) == (
        "apps/agent-example", "plugins/agent-example",
    )
    assert applications.retain_outputs(candidate, ("plugins/agent-bridge",)) == ("plugins/agent-bridge",)


def test_declaring_another_application_does_not_change_the_manager_output(
    candidate: Path, tmp_path: Path,
) -> None:
    alone = tmp_path / "alone"
    shutil.copytree(candidate, alone)
    assert all(line.startswith("OK") for line in applications.materialize(alone))
    _add_plugin_application(candidate)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    assert _tree(candidate / "apps/worktree-manager") == _tree(alone / "apps/worktree-manager")


def _add_sibling_application(candidate: Path) -> None:
    """A first-party project the emitted application cannot carry, and one it does carry."""
    _write(candidate, "plugins/agent-sibling/pyproject.toml", '[project]\nname = "agent-sibling"\nversion = "1"\n')
    _write(candidate, "libs/alpha-lib/pyproject.toml", '[project]\nname = "alpha-lib"\nversion = "1"\n')


def test_integration_extras_naming_a_sibling_application_are_emptied_not_removed(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + (
        '[project.optional-dependencies]\n'
        'fleet = ["Agent_Sibling[x]>=1; sys_platform == \'win32\'", "requests"]\n'
        'only = ["agent-sibling"]\n'
        'both = ["agent-example[fleet]", "agent-sibling", "alpha-lib"]\n'
        '[dependency-groups]\ndev = ["agent-sibling", "pytest", {include-group = "extra"}]\n'
        'extra = ["agent-sibling"]\n'
    ))
    before = manifest.read_bytes()
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {
        "fleet": ["requests"], "only": [], "both": ["agent-example[fleet]", "alpha-lib"],
    }
    assert emitted["dependency-groups"] == {
        "dev": ["pytest", {"include-group": "extra"}], "extra": [],
    }
    assert emitted["project"]["dependencies"] == ["alpha-lib"]
    line = next(item for item in report if "agent-example" in item)
    assert "extra:fleet:agent-sibling" in line and "group:dev:agent-sibling" in line
    assert manifest.read_bytes() == before


def _plugin_sibling(candidate: Path, name: str = "agent-sibling", manifest: str = "") -> Path:
    """A plugin application with its own package, which another application may depend on."""
    plugin = candidate / "plugins" / name
    _write(plugin, "pyproject.toml", f'[project]\nname = "{name}"\nversion = "1"\n{manifest}')
    _write(plugin, f"src/{name.replace('-', '_')}/__init__.py", f"NAME = '{name}'\n")
    return plugin


def _require(plugin: Path, *requirements: str) -> None:
    """Add base requirements to a fixture application by regenerating its manifest."""
    wanted = ["alpha-lib", *requirements]
    _write(plugin, "pyproject.toml", _plugin_manifest(plugin.name, wanted))
    assert tomllib.loads((plugin / "pyproject.toml").read_text())["project"]["dependencies"] == wanted


def _emitted(candidate: Path, name: str = "agent-example") -> dict[str, Any]:
    return tomllib.loads((candidate / "apps" / name / "pyproject.toml").read_text())


def test_a_base_dependency_on_a_sibling_application_carries_it_flat_inside_the_emitted_tree(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    sibling = _plugin_sibling(candidate)
    _require(plugin, "agent_sibling>=1")
    before, original = _tree(sibling), _tree(plugin)
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert (emitted / "libs/agent-sibling/pyproject.toml").read_bytes() == before["pyproject.toml"]
    assert (emitted / "libs/agent-sibling/src/agent_sibling/__init__.py").read_bytes() == before[
        "src/agent_sibling/__init__.py"
    ]
    assert (emitted / "libs/agent-sibling/MANIFEST.in").read_text() == "recursive-include src *\n"
    assert _emitted(candidate)["tool"]["uv"]["sources"] == {
        "alpha-lib": {"path": "libs/alpha"}, "agent-sibling": {"path": "libs/agent-sibling"},
    }
    assert "carried sibling applications: agent-sibling" in next(line for line in report if "agent-example" in line)
    assert _tree(sibling) == before and _tree(plugin) == original


def test_frozen_input_app_can_retain_the_process_owner_through_an_adopted_sibling(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _write(plugin, "scripts/installer_source_build.py", "raise AssertionError('must stay inert')\n")
    sibling = _plugin_sibling(candidate, manifest=(
        'dependencies = ["agent-procutil"]\n[tool.uv.sources]\nagent-procutil = {path = "libs/agent-procutil"}\n'
    ))
    _write(sibling, "libs/agent-procutil/pyproject.toml", '[project]\nname = "agent-procutil"\nversion = "1"\n')
    _write(sibling, "libs/agent-procutil/src/agent_procutil/__init__.py", "VALUE = 'owned'\n")
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert (emitted / "libs/agent-procutil/src/agent_procutil/__init__.py").is_file()
    assert _emitted(candidate)["tool"]["uv"]["sources"]["agent-sibling"] == {"path": "libs/agent-sibling"}


def test_a_carried_application_gets_the_sources_for_the_first_party_projects_it_requires(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    sibling = _plugin_sibling(candidate, manifest=(
        'dependencies = ["gamma-lib", "alpha-lib", "beta-lib"]\n'
        '[tool.uv.sources]\ngamma-lib = {path = "libs/gamma"}\nbeta-lib = {path = "libs/beta"}\n'
    ))
    _write(sibling, "libs/gamma/pyproject.toml", '[project]\nname = "gamma-lib"\nversion = "1.0"\n')
    _write(sibling, "libs/gamma/src/gamma_lib/__init__.py", "VALUE = 'gamma'\n")
    for name in ("pyproject.toml", "src/beta_lib/__init__.py"):
        _write(sibling, f"libs/beta/{name}", (plugin / f"libs/beta/{name}").read_text())
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert tomllib.loads((emitted / "libs/agent-sibling/pyproject.toml").read_text())["tool"]["uv"]["sources"] == {
        "gamma-lib": {"path": "../gamma"}, "beta-lib": {"path": "../beta"}, "alpha-lib": {"path": "../alpha"},
    }
    assert (emitted / "libs/gamma/src/gamma_lib/__init__.py").is_file()
    assert not (emitted / "libs/agent-sibling/libs").exists()
    assert sorted(path.name for path in (emitted / "libs").iterdir()) == [
        "agent-sibling", "alpha", "beta", "gamma",
    ]
    assert (emitted / "libs/beta/src/beta_lib/__init__.py").read_text() == "VALUE = 'beta'\n"
    assert all(
        sorted(path.name for path in (emitted / "libs" / name).iterdir()) == expected
        for name, expected in (("alpha", ["pyproject.toml", "src"]), ("gamma", ["pyproject.toml", "src"]))
    )


def test_a_carried_application_with_a_build_script_brings_the_build_helper(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    sibling = _plugin_sibling(candidate)
    shutil.copyfile(ROOT / "worktree-manager/setup.py", sibling / "setup.py")
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    carried = candidate / "apps/agent-example/libs/agent-sibling"
    assert (carried / "setup.py").is_file()
    assert (carried / "_standalone_runtime_build.py").read_bytes() == (
        candidate / "libs/versioned-runtime/standalone_build.py"
    ).read_bytes()
    assert (carried / "MANIFEST.in").read_text() == (
        "include _standalone_runtime_build.py\nrecursive-include src *\n"
    )


def test_an_extra_of_a_carried_application_selects_and_carries_the_sibling_it_needs(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate, manifest=(
        '[project.optional-dependencies]\nmore = ["agent-other", "requests"]\nunused = ["agent-unused"]\n'
    ))
    _plugin_sibling(candidate, "agent-other")
    _plugin_sibling(candidate, "agent-unused")
    _require(plugin, "agent-sibling[more]")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert sorted(path.name for path in (emitted / "libs").iterdir()) == [
        "agent-other", "agent-sibling", "alpha", "beta",
    ]
    assert _emitted(candidate)["tool"]["uv"]["sources"] == {
        "alpha-lib": {"path": "libs/alpha"}, "agent-sibling": {"path": "libs/agent-sibling"},
    }
    carried = tomllib.loads((emitted / "libs/agent-sibling/pyproject.toml").read_text())
    assert carried["tool"]["uv"]["sources"] == {"agent-other": {"path": "../agent-other"}}
    assert "agent-unused" in carried["project"]["optional-dependencies"]["unused"]
    assert "carried sibling applications: agent-other, agent-sibling" in next(
        line for line in report if "agent-example" in line
    )


def test_a_carried_application_gets_the_sources_for_the_projects_its_extras_and_groups_require(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate, manifest=(
        '[project.optional-dependencies]\nmore = ["beta-lib"]\n'
        '[dependency-groups]\ndev = ["alpha-lib", "pytest", {include-group = "extra"}]\nextra = ["pytest-cov"]\n'
    ))
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    carried = _emitted(candidate)
    assert carried["tool"]["uv"]["sources"] == {
        "alpha-lib": {"path": "libs/alpha"}, "agent-sibling": {"path": "libs/agent-sibling"},
    }
    sibling = tomllib.loads((candidate / "apps/agent-example/libs/agent-sibling/pyproject.toml").read_text())
    assert sibling["tool"]["uv"]["sources"] == {
        "beta-lib": {"path": "../beta"}, "alpha-lib": {"path": "../alpha"},
    }
    assert sibling["dependency-groups"]["dev"] == ["alpha-lib", "pytest", {"include-group": "extra"}]


def test_a_carried_application_follows_its_own_base_dependencies_to_other_applications(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate, manifest='dependencies = ["agent-other"]\n')
    _plugin_sibling(candidate, "agent-other")
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    assert sorted(path.name for path in (candidate / "apps/agent-example/libs").iterdir()) == [
        "agent-other", "agent-sibling", "alpha", "beta",
    ]


def test_carried_applications_that_share_a_library_keep_one_copy_and_refuse_divergent_ones(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    manifest = (
        'dependencies = ["beta-lib"]\n[tool.uv.sources]\nbeta-lib = {path = "libs/beta"}\n'
    )
    siblings = [_plugin_sibling(candidate, name, manifest) for name in ("agent-sibling", "agent-other")]
    for sibling in siblings:
        for name in ("pyproject.toml", "src/beta_lib/__init__.py"):
            _write(sibling, f"libs/beta/{name}", (plugin / f"libs/beta/{name}").read_text())
    _require(plugin, "agent-sibling", "agent-other")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert sorted(path.name for path in (emitted / "libs").iterdir()) == [
        "agent-other", "agent-sibling", "alpha", "beta",
    ]
    for name in ("agent-sibling", "agent-other"):
        assert tomllib.loads((emitted / "libs" / name / "pyproject.toml").read_text())["tool"]["uv"][
            "sources"
        ] == {"beta-lib": {"path": "../beta"}}

    shutil.rmtree(candidate / "apps")
    _write(siblings[1], "libs/beta/src/beta_lib/__init__.py", "VALUE = 'diverged'\n")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "the copies of beta-lib differ" in next(line for line in report if line.startswith("OMIT"))


def test_a_carried_application_with_a_single_file_path_source_carries_that_file(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    sibling = _plugin_sibling(candidate, manifest=(
        'dependencies = ["wheel-lib"]\n'
        '[tool.uv.sources]\nwheel-lib = {path = "wheels/wheel_lib-1.0-py3-none-any.whl"}\n'
    ))
    _write(sibling, "wheels/wheel_lib-1.0-py3-none-any.whl", "wheel bytes")
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert (emitted / "libs/wheel_lib-1.0-py3-none-any.whl").read_text() == "wheel bytes"
    assert tomllib.loads((emitted / "libs/agent-sibling/pyproject.toml").read_text())["tool"]["uv"]["sources"][
        "wheel-lib"
    ] == {"path": "../wheel_lib-1.0-py3-none-any.whl"}


def test_a_sibling_name_that_two_projects_share_cannot_stand_in_for_either(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate)
    _plugin_sibling(candidate, "agent-twin", '')
    twin = candidate / "plugins/agent-twin/pyproject.toml"
    twin.write_text(twin.read_text().replace("agent-twin", "agent-sibling"))
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: agent-sibling (ambiguous: more than one project has this name)" in next(
        line for line in report if line.startswith("OMIT")
    )
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


def test_a_base_dependency_on_a_library_or_an_embedding_application_omits_only_that_application(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    original = (plugin / "pyproject.toml").read_text()
    _write(candidate, "libs/shared-lib/pyproject.toml", '[project]\nname = "shared-lib"\nversion = "1"\n')
    _require(plugin, "shared-lib")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: shared-lib (not an application)" in next(
        line for line in report if line.startswith("OMIT")
    )

    shutil.rmtree(candidate / "apps", ignore_errors=True)
    (plugin / "pyproject.toml").write_text(original)
    _require(plugin, "copilot-extensions-worktree-manager")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "copilot-extensions-worktree-manager (it embeds its own libraries)" in next(
        line for line in report if line.startswith("OMIT")
    )


def test_a_copied_library_depending_on_a_sibling_application_omits_only_that_application(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    _write(plugin, "libs/beta/pyproject.toml", (
        '[project]\nname = "beta-lib"\nversion = "1.0"\ndependencies = ["Agent_Sibling>=1"]\n'
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: agent-sibling (a copied library's base dependency" in next(
        line for line in report if line.startswith("OMIT")
    )
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


@pytest.mark.parametrize("selected", ["alpha-lib[feature]", "Alpha_Lib[ other , feature ]"])
def test_a_base_dependency_selecting_a_library_extra_that_needs_a_sibling_omits_only_that_application(
    candidate: Path, selected: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    alpha = plugin / "libs/alpha/pyproject.toml"
    alpha.write_text(alpha.read_text() + (
        '[project.optional-dependencies]\n'
        'feature = ["beta-lib[deep]", "alpha-lib[other]"]\nother = ["alpha-lib[feature]", "requests"]\n'
    ))
    beta = plugin / "libs/beta/pyproject.toml"
    beta.write_text(beta.read_text() + '[project.optional-dependencies]\ndeep = ["Agent_Sibling>=1"]\n')
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'dependencies = ["alpha-lib"]', f'dependencies = ["{selected}"]',
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: agent-sibling" in next(
        line for line in report if line.startswith("OMIT")
    )
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


def test_a_library_extra_that_needs_a_sibling_blocks_only_where_it_is_selected(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    alpha = plugin / "libs/alpha/pyproject.toml"
    alpha.write_text(alpha.read_text() + '[project.optional-dependencies]\nfeature = ["agent-sibling"]\n')
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + (
        '[project.optional-dependencies]\nfleet = ["alpha-lib[feature]", "requests"]\n'
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": ["requests"]}
    assert "extra:fleet:agent-sibling" in next(line for line in report if "agent-example" in line)


@pytest.mark.parametrize("through", ["base", "library-extra"])
def test_a_copied_library_selecting_a_root_extra_that_needs_a_sibling_omits_only_that_application(
    candidate: Path, through: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    alpha = plugin / "libs/alpha/pyproject.toml"
    manifest = plugin / "pyproject.toml"
    if through == "base":
        alpha.write_text(alpha.read_text().replace(
            'dependencies = ["beta-lib"]', 'dependencies = ["beta-lib", "Agent_Example[fleet]"]',
        ))
    else:
        alpha.write_text(alpha.read_text() + (
            '[project.optional-dependencies]\nfeature = ["agent-example[ fleet ]"]\n'
        ))
        manifest.write_text(manifest.read_text().replace(
            'dependencies = ["alpha-lib"]', 'dependencies = ["alpha-lib[feature]"]',
        ))
    manifest.write_text(manifest.read_text() + (
        '[project.optional-dependencies]\nfleet = ["agent-sibling", "requests"]\n'
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: agent-sibling" in next(
        line for line in report if line.startswith("OMIT")
    )
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


def test_a_copied_library_selecting_a_root_extra_without_a_sibling_keeps_the_application(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    alpha = plugin / "libs/alpha/pyproject.toml"
    alpha.write_text(alpha.read_text().replace(
        'dependencies = ["beta-lib"]', 'dependencies = ["beta-lib", "agent-example[fleet]"]',
    ))
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + '[project.optional-dependencies]\nfleet = ["requests"]\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": ["requests"]}


@pytest.mark.parametrize("dependent", ["agent-a", "agent-z"])
def test_siblings_the_application_requires_directly_are_adopted_whatever_their_names_sort_to(
    candidate: Path, dependent: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    other = "agent-z" if dependent == "agent-a" else "agent-a"
    alpha = plugin / "libs/alpha/pyproject.toml"
    alpha.write_text(alpha.read_text() + f'[project.optional-dependencies]\nfeature = ["{other}"]\n')
    _plugin_sibling(candidate, dependent, 'dependencies = ["alpha-lib[feature]"]\n')
    _plugin_sibling(candidate, other)
    _require(plugin, "agent-a", "agent-z")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert sorted(path.name for path in (emitted / "libs").iterdir()) == ["agent-a", "agent-z", "alpha", "beta"]
    assert tomllib.loads((emitted / "libs" / dependent / "pyproject.toml").read_text())["tool"]["uv"][
        "sources"
    ] == {"alpha-lib": {"path": "../alpha"}}


@pytest.mark.parametrize("order", ["win-first", "unix-first"])
def test_a_sibling_cannot_repeat_the_marker_specific_copies_of_a_library_it_gives_no_source_for(
    candidate: Path, order: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate, manifest='dependencies = ["alpha-lib"]\n')
    _require(plugin, "agent-sibling")
    _write(plugin, "libs/alpha-unix/pyproject.toml", (plugin / "libs/alpha/pyproject.toml").read_text())
    _write(plugin, "libs/alpha-unix/src/alpha_lib/__init__.py", "VALUE = 'alpha'\n")
    copies = [
        '{path = "libs/alpha", marker = "sys_platform == \'win32\'"}',
        '{path = "libs/alpha-unix", marker = "sys_platform != \'win32\'"}',
    ]
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'alpha-lib = {path = "libs/alpha"}',
        "alpha-lib = [" + ", ".join(copies if order == "win-first" else copies[::-1]) + "]",
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "alpha-lib has marker-specific sources" in next(line for line in report if line.startswith("OMIT"))
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


@pytest.mark.parametrize("source", [
    '{git = "https://example.invalid/sibling.git"}',
    '{url = "https://example.invalid/sibling.zip"}',
    '{index = "private"}',
])
def test_a_remote_source_the_application_declares_for_a_carried_sibling_repoints_to_the_copy(
    candidate: Path, source: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate)
    _require(plugin, "agent-sibling")
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'alpha-lib = {path = "libs/alpha"}', f'alpha-lib = {{path = "libs/alpha"}}\nagent_sibling = {source}',
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    assert _emitted(candidate)["tool"]["uv"]["sources"] == {
        "alpha-lib": {"path": "libs/alpha"}, "agent_sibling": {"path": "libs/agent-sibling"},
    }


def test_a_remote_source_a_carried_sibling_declares_for_a_library_repoints_to_the_copy(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate, manifest=(
        'dependencies = ["alpha-lib"]\n'
        '[tool.uv.sources]\nalpha-lib = {git = "https://example.invalid/alpha.git"}\n'
    ))
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    carried = tomllib.loads((candidate / "apps/agent-example/libs/agent-sibling/pyproject.toml").read_text())
    assert carried["tool"]["uv"]["sources"] == {"alpha-lib": {"path": "../alpha"}}


@pytest.mark.parametrize("owner", ["application", "sibling"])
@pytest.mark.parametrize("source", [
    '{git = "https://example.invalid/pkg.git", marker = "sys_platform == \'win32\'"}',
    '[{git = "https://example.invalid/pkg.git"}, {url = "https://example.invalid/pkg.zip"}]',
])
def test_a_remote_source_chosen_by_marker_for_a_carried_project_omits_only_that_application(
    candidate: Path, owner: str, source: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    if owner == "application":
        _plugin_sibling(candidate)
        _require(plugin, "agent-sibling")
        manifest = plugin / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace(
            'alpha-lib = {path = "libs/alpha"}', f'alpha-lib = {{path = "libs/alpha"}}\nagent-sibling = {source}',
        ))
        named, owning = "agent-sibling", "agent-example"
    else:
        _plugin_sibling(candidate, manifest=f'dependencies = ["alpha-lib"]\n[tool.uv.sources]\nalpha-lib = {source}\n')
        _require(plugin, "agent-sibling")
        named, owning = "alpha-lib", "agent-sibling"
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert f"{named} has marker-specific sources, which {owning} cannot repeat" in next(
        line for line in report if line.startswith("OMIT")
    )
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


@pytest.mark.parametrize("owner", ["application", "sibling"])
def test_a_marker_list_mixing_a_local_path_and_a_remote_source_omits_only_that_application(
    candidate: Path, owner: str,
) -> None:
    mixed = (
        '[{{path = "{path}", marker = "sys_platform == \'win32\'"}}, '
        '{{git = "https://example.invalid/pkg.git", marker = "sys_platform != \'win32\'"}}]'
    )
    plugin = _add_plugin_application(candidate)
    if owner == "application":
        _plugin_sibling(candidate)
        _require(plugin, "agent-sibling")
        manifest = plugin / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace(
            'alpha-lib = {path = "libs/alpha"}',
            f'alpha-lib = {{path = "libs/alpha"}}\nagent-sibling = {mixed.format(path="libs/alpha")}',
        ))
        named, owning = "agent-sibling", "agent-example"
    else:
        sibling = _plugin_sibling(candidate, manifest=(
            f'dependencies = ["gamma-lib"]\n[tool.uv.sources]\ngamma-lib = {mixed.format(path="libs/gamma")}\n'
        ))
        _write(sibling, "libs/gamma/pyproject.toml", '[project]\nname = "gamma-lib"\nversion = "1.0"\n')
        _write(sibling, "libs/gamma/src/gamma_lib/__init__.py", "VALUE = 'gamma'\n")
        _require(plugin, "agent-sibling")
        named, owning = "gamma-lib", "agent-sibling"
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert f"{named} has marker-specific sources, which {owning} cannot repeat" in next(
        line for line in report if line.startswith("OMIT")
    )


@pytest.mark.parametrize("entry", ["libs/agent-sibling", "LIBS/agent-sibling/pyproject.toml"])
def test_a_project_input_that_is_a_directory_or_name_collision_with_a_carried_sibling_omits_only_that_application(
    candidate: Path, entry: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate)
    _require(plugin, "agent-sibling")
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace('["ready.json"]', f'["ready.json", "{entry}"]'))
    _write(plugin, entry, "data\n")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "collides with a project input" in next(line for line in report if line.startswith("OMIT"))
    assert sorted(path.name for path in (candidate / "apps").iterdir()) == ["worktree-manager"]


def test_a_carried_library_with_only_a_manifest_still_gets_its_rewritten_manifest(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    sibling = _plugin_sibling(candidate, manifest=(
        'dependencies = ["beta-meta"]\n[tool.uv.sources]\nbeta-meta = {path = "libs/meta"}\n'
    ))
    _write(sibling, "libs/meta/pyproject.toml", (
        '[project]\nname = "beta-meta"\nversion = "1"\ndependencies = ["gamma-lib"]\n'
        '[tool.uv.sources]\ngamma-lib = {path = "../nested/gamma"}\n'
    ))
    _write(sibling, "libs/nested/gamma/pyproject.toml", '[project]\nname = "gamma-lib"\nversion = "1"\n')
    _write(sibling, "libs/nested/gamma/src/gamma_lib/__init__.py", "VALUE = 'gamma'\n")
    _require(plugin, "agent-sibling")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = candidate / "apps/agent-example"
    assert tomllib.loads((emitted / "libs/meta/pyproject.toml").read_text())["tool"]["uv"]["sources"] == {
        "gamma-lib": {"path": "../gamma"},
    }
    assert (emitted / "libs/gamma/src/gamma_lib/__init__.py").is_file()


@pytest.mark.parametrize("requirement", [
    "alpha-lib trailing junk",
    "agent-sibling @ https://example.invalid/agent_sibling-1-py3-none-any.whl",
    "./vendored/agent-sibling",
    "agent-sibling>=1 ; extra ==",
])
@pytest.mark.parametrize("where", ["base", "extra"])
def test_a_requirement_that_is_not_a_complete_pep_508_name_skips_only_that_application(
    candidate: Path, requirement: str, where: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate)
    if where == "base":
        _require(plugin, requirement)
    else:
        manifest = plugin / "pyproject.toml"
        manifest.write_text(manifest.read_text() + (
            f'[project.optional-dependencies]\nfleet = [{json.dumps(requirement)}]\n'
        ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "SKIP"], report
    skipped = next(line for line in report if line.startswith("SKIP"))
    assert "PEP 508" in skipped or "direct reference" in skipped, skipped
    assert not (candidate / "apps/agent-example").exists()


def test_a_dependency_group_entry_that_is_not_a_requirement_or_an_include_skips_only_that_application(
    candidate: Path,
) -> None:
    plugin = _add_plugin_application(candidate)
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + '[dependency-groups]\ndev = [{path = "./vendored"}]\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "SKIP"], report
    assert "must be strings" in next(line for line in report if line.startswith("SKIP"))


@pytest.mark.parametrize("table", ["optional-dependencies", "dependency-groups"])
def test_a_malformed_requirement_table_skips_only_that_application(
    candidate: Path, table: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    manifest = plugin / "pyproject.toml"
    prefix = "[project.optional-dependencies]" if table == "optional-dependencies" else "[dependency-groups]"
    manifest.write_text(manifest.read_text() + f'{prefix}\nfleet = "agent-sibling"\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "SKIP"], report
    assert "requirements must be lists" in next(line for line in report if line.startswith("SKIP"))


@pytest.mark.parametrize("style", ["inline", "dotted", "multiline-inline"])
def test_extras_and_groups_defined_inline_or_dotted_are_trimmed_in_place(
    candidate: Path, style: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    extras = {
        "inline": 'optional-dependencies = { fleet = ["agent-sibling", "requests"], only = ["agent-sibling"] }\n',
        "dotted": (
            'optional-dependencies.fleet = ["agent-sibling", "requests"]\n'
            'optional-dependencies.only = ["agent-sibling"]\n'
        ),
        "multiline-inline": (
            'optional-dependencies = { fleet = [\n    "agent-sibling",  # a [bracket] "quote"\n'
            '    "requests",\n  ], only = ["agent-sibling"] }\n'
        ),
    }[style]
    text = manifest.read_text().replace('requires-python = ">=3.11"\n', 'requires-python = ">=3.11"\n' + extras)
    manifest.write_text('dependency-groups = { dev = ["agent-sibling", "pytest"] }\n' + text)
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": ["requests"], "only": []}
    assert emitted["dependency-groups"] == {"dev": ["pytest"]}


@pytest.mark.parametrize("line", ["[Examples]", "[project.optional-dependencies]", "[[tool.uv.index]]"])
@pytest.mark.parametrize("style", ["inline", "dotted"])
def test_a_bracket_line_inside_a_multiline_string_is_not_a_table_header(
    candidate: Path, style: str, line: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    extras = {
        "inline": 'optional-dependencies = { fleet = ["agent-sibling", "requests"] }\n',
        "dotted": 'optional-dependencies.fleet = ["agent-sibling", "requests"]\n',
    }[style]
    manifest.write_text(manifest.read_text().replace(
        'requires-python = ">=3.11"\n',
        'requires-python = ">=3.11"\n'
        f'description = """Summary.\n{line}\nmore\n"""\n'
        'keywords = [\n  "a",\n]\n' + extras,
    ))
    report = applications.materialize(candidate)
    assert sorted(entry.split()[0] for entry in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": ["requests"]}
    assert emitted["project"]["description"] == f"Summary.\n{line}\nmore\n"


@pytest.mark.parametrize(
    ("literal", "kept"),
    [('"""requests ; extra == "x""""', 'requests ; extra == "x"'), ('"""requests ; extra == """""', 'requests ; extra == ""')],
)
def test_a_multiline_string_closing_after_content_quotes_does_not_swallow_adjacent_fields(
    candidate: Path, literal: str, kept: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'requires-python = ">=3.11"\n',
        'requires-python = ">=3.11"\n'
        f'optional-dependencies.fleet = ["agent-sibling", {literal}]\n'
        'optional-dependencies.only = ["agent-sibling"]\n',
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": [kept], "only": []}
    assert emitted["project"]["dependencies"] == ["alpha-lib"]
    assert "agent-example" in emitted["project"]["scripts"]


@pytest.mark.parametrize("order", ["sibling-copy-last", "sibling-copy-first"])
def test_a_base_dependency_selecting_an_extra_of_any_marker_specific_copy_is_followed(
    candidate: Path, order: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    alpha = plugin / "libs/alpha/pyproject.toml"
    alpha.write_text(alpha.read_text() + '[project.optional-dependencies]\nfeature = ["agent-sibling"]\n')
    _write(plugin, "libs/alpha-unix/pyproject.toml", (
        '[project]\nname = "alpha-lib"\nversion = "1.0"\ndependencies = ["beta-lib"]\n'
        '[project.optional-dependencies]\nfeature = ["requests"]\n'
        '[tool.uv.sources]\nbeta-lib = {path = "../beta"}\n'
    ))
    _write(plugin, "libs/alpha-unix/src/alpha_lib/__init__.py", "VALUE = 'alpha'\n")
    copies = [
        '{path = "libs/alpha", marker = "sys_platform == \'win32\'"}',
        '{path = "libs/alpha-unix", marker = "sys_platform != \'win32\'"}',
    ]
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'dependencies = ["alpha-lib"]', 'dependencies = ["alpha-lib[feature]"]',
    ).replace(
        'alpha-lib = {path = "libs/alpha"}',
        "alpha-lib = [" + ", ".join(copies if order == "sibling-copy-first" else copies[::-1]) + "]",
    ))
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    assert "outside its source closure: agent-sibling" in next(
        line for line in report if line.startswith("OMIT")
    )


@pytest.mark.parametrize("header", [
    "[ project.optional-dependencies ]",
    '[project."optional-dependencies"]',
    '["project" . "optional-dependencies"]',
    "[project.optional-dependencies] # extras",
    "[project.'optional-dependencies']",
])
def test_an_extras_table_is_found_however_its_header_is_spelled(candidate: Path, header: str) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + f'{header}\nfleet = ["agent-sibling", "requests"]\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["project"]["optional-dependencies"] == {"fleet": ["requests"]}


@pytest.mark.parametrize("header", [
    "[ dependency-groups ]", '["dependency-groups"]', "[dependency-groups]   # groups", "['dependency-groups']",
])
def test_a_dependency_groups_table_is_found_however_its_header_is_spelled(
    candidate: Path, header: str,
) -> None:
    plugin = _add_plugin_application(candidate)
    _add_sibling_application(candidate)
    manifest = plugin / "pyproject.toml"
    manifest.write_text(manifest.read_text() + f'{header}\ndev = ["agent-sibling", "pytest"]\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    emitted = tomllib.loads((candidate / "apps/agent-example/pyproject.toml").read_text())
    assert emitted["dependency-groups"] == {"dev": ["pytest"]}


def test_a_rewritten_table_replaces_its_subtables_and_every_other_definition() -> None:
    text = (
        '[tool.uv.sources.gone]\npath = "a"\n\n[tool.uv.sources.kept]\npath = "b"\n\n'
        '[other]\nvalue = "x"\n'
    )
    rewritten = applications._table(text, "tool.uv.sources", {"kept": {"path": "b"}})
    assert tomllib.loads(rewritten) == {
        "tool": {"uv": {"sources": {"kept": {"path": "b"}}}}, "other": {"value": "x"},
    }
    assert "gone" not in rewritten and rewritten.count("kept") == 1


def test_a_rewrite_refuses_rather_than_drop_settings_that_share_an_entry_with_the_table() -> None:
    text = '[tool]\nuv = { sources = { a = "x" }, index = "y" }\n'
    with pytest.raises(ValueError, match="shares an entry"):
        applications._table(text, "tool.uv.sources", {})


def test_a_rewrite_refuses_a_table_under_a_parent_that_is_not_a_table() -> None:
    with pytest.raises(ValueError, match="non-table parent"):
        applications._table('tool = "x"\n', "tool.uv.sources", {"a": "b"})


def test_an_unrelated_malformed_project_manifest_does_not_stop_emission(candidate: Path) -> None:
    _add_plugin_application(candidate)
    _write(candidate, "plugins/agent-broken/pyproject.toml", 'project = "not a table"\n')
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OK"], report
    assert (candidate / "apps/agent-example/pyproject.toml").is_file()


@pytest.mark.parametrize("name", ["con", "nul", "com1", "lpt0"])
def test_source_commands_refuse_device_names_before_output(
    candidate: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    manifest = candidate / "worktree-manager/pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'install-helper = "worktree_manager.cli:main"', name + ' = "worktree_manager.cli:main"',
    ))
    mkdir = Path.mkdir

    def reject_output(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == candidate / "apps/worktree-manager":
            raise AssertionError("a device command reached output creation")
        mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", reject_output)
    assert any(line.startswith("SKIP") for line in applications.materialize(candidate))
    assert not (candidate / "apps").exists()


def test_source_application_association_uses_canonical_identity_and_distinct_local_versions(
    candidate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import versioned_runtime_source as owner

    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    duplicate = tmp_path / "second-input"
    shutil.copytree(candidate, duplicate)
    versions = []
    for root, commit in ((candidate, "a" * 40), (duplicate, "b" * 40)):
        with monkeypatch.context() as patched:
            patched.setattr(owner, "_runtime", lambda: pytest.fail("release loaded runtime activation"))
            assert all(line.startswith("OK") for line in applications.bind_source(
                root, source_commit=commit, source_tree="c" * 40,
            ))
        application = root / "apps/worktree-manager"
        identity = owner.read_source_identity(application, "1.2.3", plugin="worktree-manager")
        assert identity is not None
        assert identity.source_commit == commit and identity.source_tree == "c" * 40
        versions.append(identity.runtime_version)
        assert tomllib.loads((application / "pyproject.toml").read_text())["project"]["version"] == "1.2.3"
    assert versions[0] != versions[1]


@pytest.mark.parametrize("fault", ["commit", "tree", "version", "name"])
def test_source_application_association_rejects_bad_identity_without_replacing_inputs(
    candidate: Path, fault: str,
) -> None:
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    target = candidate / "apps/worktree-manager/runtime-source.json"
    manifest = target.with_name("pyproject.toml")
    if fault == "version":
        manifest.write_text(manifest.read_text().replace('version = "1.2.3"', "version = 3"))
    elif fault == "name":
        manifest.write_text(manifest.read_text().replace(
            'name = "copilot-extensions-worktree-manager"', 'name = "other-project"',
        ))
    assert any(line.startswith("SKIP") for line in applications.bind_source(
        candidate, source_commit="not-a-commit" if fault == "commit" else "a" * 40,
        source_tree="not-a-tree" if fault == "tree" else "c" * 40,
    ))
    assert not target.exists()
    target.write_bytes(b"existing\n")
    assert any(line.startswith("SKIP") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="c" * 40,
    ))
    assert target.read_bytes() == b"existing\n"


def test_source_binding_ignores_an_omitted_application_and_binds_the_rest(candidate: Path) -> None:
    plugin = _add_plugin_application(candidate)
    _write(candidate, "libs/shared-lib/pyproject.toml", '[project]\nname = "shared-lib"\nversion = "1"\n')
    _require(plugin, "shared-lib")
    report = applications.materialize(candidate)
    assert sorted(line.split()[0] for line in report) == ["OK", "OMIT"], report
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    assert sorted(line.split()[0] for line in bound) == ["OK", "OMIT"], bound
    assert (candidate / "apps/worktree-manager/runtime-source.json").is_file()
    assert not (candidate / "apps/agent-example").exists()


def test_source_binding_does_not_turn_an_application_that_was_not_emitted_into_a_skip(
    candidate: Path, native_file_symlink: Callable[..., None], tmp_path: Path,
) -> None:
    (candidate / "apps").mkdir()
    native_file_symlink(candidate / "apps/worktree-manager", tmp_path / "missing", target_is_directory=True)
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    assert [line.split()[0] for line in bound] == ["OMIT"], bound
    assert not (tmp_path / "missing").exists()


def test_source_binding_refuses_an_application_output_that_is_a_live_link(
    candidate: Path, native_file_symlink: Callable[..., None], tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (candidate / "apps").mkdir()
    native_file_symlink(candidate / "apps/worktree-manager", outside, target_is_directory=True)
    bound = applications.bind_source(candidate, source_commit="a" * 40, source_tree="b" * 40)
    assert [line.split()[0] for line in bound] == ["SKIP"], bound
    assert not (outside / "runtime-source.json").exists()


def test_a_vendor_pointer_failure_in_a_carried_sibling_stays_a_fatal_skip(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uv_editable_ref

    plugin = _add_plugin_application(candidate)
    _plugin_sibling(candidate)
    _require(plugin, "agent-sibling")
    monkeypatch.setattr(
        uv_editable_ref, "materialized_local_source_problems",
        lambda directory: ["a vendor pointer did not resolve"] if directory.name == "agent-sibling" else [],
    )
    report = applications.materialize(candidate)
    assert any(line.startswith("SKIP") and "vendor pointer" in line for line in report), report
    assert not any(line.startswith("OMIT") for line in report), report
    assert not (candidate / "apps/agent-example").exists()


def _promote(candidate: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[list[str]]]:
    """Run promotion's consume step over the candidate, returning its summary and its Git calls."""
    import promote_release as promotion
    import promotion_control

    reader = SimpleNamespace(read_changefiles=lambda: [])
    accumulator = SimpleNamespace(compute=lambda _grouped: {})
    materializer = SimpleNamespace(
        materialize=lambda root, **_kwargs: applications.materialize(root),
    )
    modules = {
        "promote_changefile": reader, "promote_accumulate_bumps": accumulator,
        "promote_materialize_main": materializer,
    }
    monkeypatch.setattr(promotion, "_load_module", lambda _path, name: modules[name])
    import promotion_versions
    monkeypatch.setattr(promotion_versions, "seed_versions", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(promotion_control, "preserve_control", lambda *_args, **_kwargs: None)
    calls: list[list[str]] = []

    def git(arguments: list[str], **_kwargs: object) -> str:
        calls.append(arguments)
        assert arguments == ["rev-parse", "HEAD", "HEAD^{tree}"]
        return "a" * 40 + "\n" + "b" * 40

    monkeypatch.setattr(promotion, "_git", git)
    return promotion.consume_pending_changes(candidate, main_head="c" * 40, repo=candidate), calls


def test_promotion_passes_its_selected_git_identity_to_the_source_application(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import versioned_runtime_source as owner

    result, calls = _promote(candidate, monkeypatch)
    assert all(line.startswith("OK") for line in result["materialize_log"])
    identity = owner.read_source_identity(
        candidate / "apps/worktree-manager", "1.2.3", plugin="worktree-manager",
    )
    assert identity is not None and identity.source_commit == "a" * 40
    assert identity.source_tree == "b" * 40
    assert len(calls) == 1


def test_promotion_publishes_the_other_applications_when_one_cannot_be_carried(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import versioned_runtime_source as owner

    plugin = _add_plugin_application(candidate)
    _write(candidate, "libs/shared-lib/pyproject.toml", '[project]\nname = "shared-lib"\nversion = "1"\n')
    _require(plugin, "shared-lib")
    result, _calls = _promote(candidate, monkeypatch)
    log = result["materialize_log"]
    assert not any(line.startswith("SKIP") for line in log), log
    assert [line.split()[0] for line in log if not line.startswith("OK")] == ["OMIT", "OMIT"], log
    assert not (candidate / "apps/agent-example").exists()
    assert owner.read_source_identity(
        candidate / "apps/worktree-manager", "1.2.3", plugin="worktree-manager",
    ) is not None


def test_an_application_that_fails_while_it_is_written_leaves_no_partial_output(
    candidate: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import published_application

    _add_plugin_application(candidate)

    def fail(_members: object, _helper: str) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(published_application, "source_manifest_in", fail)
    report = applications.materialize(candidate)
    assert [line.split()[0] for line in report] == ["SKIP", "SKIP"], report
    assert list((candidate / "apps").iterdir()) == []


def test_source_association_survives_actual_git_archive_and_checkout(
    candidate: Path, tmp_path: Path,
) -> None:
    import prepare_runtime_source as preparation
    import promote_release as promotion
    from promotion_source_archive import composition_budget
    import versioned_runtime_source as owner

    shutil.copyfile(ROOT / ".gitattributes", candidate / ".gitattributes")
    shutil.copyfile(ROOT / ".gitignore", candidate / ".gitignore")
    _write(
        candidate / "worktree-manager", "src/worktree_manager/production_picker/_build_info.py",
        "VALUE = 'required-source-shim'\n",
    )
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    assert all(line.startswith("OK") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="b" * 40,
    ))
    deadline = time.monotonic() + 90
    preparation._git(candidate, "init", "-q", deadline=deadline)
    with composition_budget(deadline):
        promotion.build_promotion_tree(candidate)
    preparation._git(
        candidate, "-c", "user.name=Source Fixture", "-c", "user.email=fixture@example.com",
        "-c", "commit.gpgsign=false", "commit", "-qm", "source fixture", deadline=deadline,
    )
    commit = preparation._git(candidate, "rev-parse", "HEAD", deadline=deadline)
    archive = tmp_path / "source.tar"
    preparation._archive(candidate, commit, archive, deadline=deadline)
    exported = tmp_path / "exported"
    exported.mkdir()
    preparation._extract_archive(archive, exported, deadline=deadline)
    assert owner.read_source_identity(
        exported / "apps/worktree-manager", "1.2.3", plugin="worktree-manager",
    ) is not None
    checkout = promotion.add_scratch_worktree(commit, repo=candidate)
    try:
        original = candidate / "apps/worktree-manager"
        changed = [
            path.relative_to(original).as_posix()
            for path in original.rglob("*") if path.is_file()
            and path.read_bytes() != (checkout / "apps/worktree-manager" / path.relative_to(original)).read_bytes()
        ]
        assert not changed, changed
        assert owner.read_source_identity(
            checkout / "apps/worktree-manager", "1.2.3", plugin="worktree-manager",
        ) is not None
    finally:
        promotion.remove_scratch_worktree(checkout, repo=candidate)


def test_source_application_refuses_a_relative_linked_root(
    candidate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    native_file_symlink: Callable[..., None],
) -> None:
    native_file_symlink(tmp_path / "linked", candidate, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    assert any(line.startswith("SKIP") for line in applications.materialize(Path("linked")))
    assert not (candidate / "apps").exists()


def test_source_application_materialization_refuses_a_changed_file_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import materialize_main as materializer

    pointer = tmp_path / "pointer.md"
    pointer.write_bytes(b"no longer a file pointer\n")
    monkeypatch.setattr(materializer, "find_file_pointers", lambda *_args, **_kwargs: [pointer])
    assert materializer.materialize_file_pointers(tmp_path, canonical_root=tmp_path) == [
        f"SKIP {pointer}: file pointer changed during materialization",
    ]
    assert pointer.read_bytes() == b"no longer a file pointer\n"


@pytest.mark.parametrize("selected", ["worktree-manager", "plugins/agent-containers"])
def test_local_promotion_export_retains_only_the_selected_source_application(
    candidate: Path, monkeypatch: pytest.MonkeyPatch, selected: str,
) -> None:
    import local_runtime_promotion as local
    import promote_release as promotion

    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    monkeypatch.setattr(promotion, "_rev_parse", lambda ref, **_kwargs: ref.removesuffix("^{commit}"))
    monkeypatch.setattr(promotion, "add_scratch_worktree", lambda *_args, **_kwargs: candidate)
    monkeypatch.setattr(promotion, "consume_pending_changes", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(promotion, "build_promotion_tree", lambda *_args, **_kwargs: "c" * 40)
    removed = []
    monkeypatch.setattr(promotion, "remove_scratch_worktree", lambda path, **_kwargs: removed.append(path))
    composed = local.compose(
        candidate, source_commit="a" * 40, main_seed="b" * 40,
        select_inputs=lambda _root: (selected,),
    )
    assert composed.export_paths is not None
    assert ("apps/worktree-manager" in composed.export_paths) == (selected == "worktree-manager")
    assert selected in composed.export_paths
    assert removed == [candidate]


def test_relocated_source_build_uses_only_embedded_inputs(
    candidate: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = importlib.import_module("setuptools.build_meta")

    _add_context_package(candidate)
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    relocated = tmp_path / "relocated"
    shutil.move(str(candidate / "apps/worktree-manager"), relocated)
    candidate.rename(tmp_path / "concealed")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.chdir(relocated)
    filename = backend.build_wheel(str(wheels))
    with zipfile.ZipFile(wheels / filename) as archive:
        assert archive.read("example_core/__init__.py") == b"VALUE = 'core'\n"
        assert archive.read("example_core/LICENSE") == b"core license\n"
        assert archive.read("example_core/data/notice.txt") == b"package data\n"
        assert archive.read("example_context/__init__.py") == b"VALUE = 'context'\n"
        assert archive.read("example_context/LICENSE") == b"core license\n"
        assert archive.read("example_context/data/settings.json") == b'{"value": "context"}\n'
        assert archive.read("worktree_manager/_runtime_assets/scripts/runtime_entry.py") == (
            b"VALUE = 'resource'\n"
        )
        metadata = archive.read(
            "copilot_extensions_worktree_manager-1.2.3.dist-info/METADATA",
        )
        assert b"Requires-Dist: external>=1" in metadata
        assert b"Requires-Dist: example-core" not in metadata


@pytest.mark.parametrize("shell", ["powershell", "pwsh", "cmd"] if os.name == "nt" else ["sh"])
def test_copied_source_setup_stages_without_selecting(
    candidate: Path, tmp_path: Path, shell: str,
) -> None:
    executable = shutil.which(shell)
    uv = shutil.which("uv")
    if executable is None or uv is None:
        pytest.skip("native shell and UV are required")
    source = candidate / "worktree-manager"
    manifest = source / "pyproject.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace('["external>=1"]', "[]")
        .replace('external = {path = "vendor/external-1.0-py3-none-any.whl"}\n', "")
        .replace('dev = ["pytest"]\n', "")
        + '\n[build-system]\nrequires = []\nbuild-backend = "_stage_backend"\n'
        'backend-path = ["src"]\n',
        encoding="utf-8",
    )
    _write(source, "src/_stage_backend.py", '''
from pathlib import Path
import base64, csv, hashlib, io, zipfile

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    root = Path(__file__).parent
    metadata = "copilot_extensions_worktree_manager-1.2.3.dist-info"
    filename = "copilot_extensions_worktree_manager-1.2.3-py3-none-any.whl"
    members = {path.relative_to(root).as_posix(): path.read_bytes()
               for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
    members[metadata + "/METADATA"] = (
        b"Metadata-Version: 2.3\\nName: copilot-extensions-worktree-manager\\nVersion: 1.2.3\\n\\n"
    )
    members[metadata + "/WHEEL"] = (
        b"Wheel-Version: 1.0\\nGenerator: fixture\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n\\n"
    )
    records = io.StringIO()
    writer = csv.writer(records)
    for name, content in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
        writer.writerow([name, "sha256=" + digest, len(content)])
    writer.writerow([metadata + "/RECORD", "", ""])
    members[metadata + "/RECORD"] = records.getvalue().encode()
    with zipfile.ZipFile(Path(wheel_directory) / filename, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return filename
''')
    (candidate / "libs/installer-engine/runtime_application_binstubs.py").write_text(
        "raise RuntimeError('input source generator must not execute')\n", encoding="utf-8",
    )
    assert all(line.startswith("OK") for line in applications.materialize(candidate))
    assert all(line.startswith("OK") for line in applications.bind_source(
        candidate, source_commit="a" * 40, source_tree="b" * 40,
    ))
    identity = json.loads(
        (candidate / "apps/worktree-manager/runtime-source.json").read_text(encoding="utf-8"),
    )
    home = tmp_path / "home"
    slot = home / ".copilot-extensions/apps/worktree-manager/versions" / identity["runtime_version"]
    slot.parent.mkdir(parents=True)
    shutil.copytree(candidate / "apps/worktree-manager", slot)
    candidate.rename(tmp_path / "concealed")
    marker = slot.parent.parent / "current-version"
    marker.write_bytes(b"0.9\n")
    global_command = home / ".local/bin/worktree-manager.cmd"
    global_command.parent.mkdir(parents=True)
    global_command.write_bytes(b"legacy\n")
    poison = home / "poison"
    poison.mkdir()
    sentinel = poison / "called"
    for name in ("python", "python3", "py"):
        _write(poison, name + (".cmd" if os.name == "nt" else ""), (
            f'@echo called>"{sentinel}"\r\n@exit /b 89\r\n' if os.name == "nt" else
            '#!/bin/sh\necho called > ' + shlex.quote(str(sentinel)) + '\nexit 89\n'
        ))
        if os.name != "nt":
            (poison / name).chmod(0o700)
    environment = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"), "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never", "UV_NO_CONFIG": "1",
        "PATH": os.pathsep.join((str(Path(uv).parent), str(poison), os.environ.get("PATH", ""))),
    }

    def run(path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        return _run_entry(
            path, *arguments, executable=executable, shell=shell, cwd=home, environment=environment,
        )

    unstaged = _seal(slot)
    refused = run(slot / "worktree-manager", "--exit-seven", "two words")
    assert refused.returncode != 0
    assert _seal(slot) == unstaged
    baseline = None
    for _ in range(2):
        staged = run(slot / "bin/setup", "--stage")
        assert staged.returncode == 0, staged.stderr
        assert json.loads(staged.stdout)["state"] == "staged"
        assert marker.read_bytes() == b"0.9\n"
        assert global_command.read_bytes() == b"legacy\n"
        assert not sentinel.exists()
        observed = _seal(slot)
        if baseline is None:
            baseline = observed
        else:
            assert observed == baseline
    assert (slot / "uv.lock").is_file()
    assert (slot / ".venv/pyvenv.cfg").is_file()
    launched = run(slot / "worktree-manager", "--exit-seven", "two words")
    assert launched.returncode == 7, launched.stderr
    assert json.loads(launched.stdout) == ["--exit-seven", "two words"]
    helper = run(slot / "install-helper", "--exit-seven", "two words")
    assert helper.returncode == 7, helper.stderr
    assert json.loads(helper.stdout) == ["--exit-seven", "two words"]
    assert baseline == _seal(slot)


@pytest.mark.skipif(
    not os.environ.get("MANAGER_SOURCE_APPLICATION"),
    reason="requires an explicitly prepared promotion-produced Manager source app",
)
def test_actual_promoted_manager_source_app_stages_without_activation(tmp_path: Path) -> None:
    from packaging.version import Version
    from urllib.parse import urlsplit
    from urllib.request import url2pathname
    import versioned_runtime_source as owner

    source = Path(os.environ["MANAGER_SOURCE_APPLICATION"]).resolve(strict=True)
    assert not (source / ".venv").exists()
    metadata = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    identity = owner.read_source_identity(
        source, metadata["project"]["version"], plugin="worktree-manager",
    )
    assert identity is not None
    before = _seal(source)
    home = tmp_path / "home"
    slot = home / ".copilot-extensions/apps/worktree-manager/versions" / identity.runtime_version
    slot.parent.mkdir(parents=True)
    shutil.copytree(source, slot)
    marker = slot.parent.parent / "current-version"
    marker.write_bytes(b"legacy\n")
    global_command = home / ".local/bin/worktree-manager.cmd"
    global_command.parent.mkdir(parents=True)
    global_command.write_bytes(b"legacy\n")
    shell = "powershell" if os.name == "nt" else "sh"
    executable = shutil.which(shell)
    assert executable is not None
    environment = {
        **os.environ, "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never", "WORKTREE_MANAGER_ROOT": str(slot.parent.parent),
    }
    baseline = None
    for _ in range(2):
        result = _run_entry(
            slot / "bin/setup", "--stage", executable=executable, shell=shell,
            cwd=home, environment=environment, timeout=180,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["state"] == "staged"
        assert marker.read_bytes() == b"legacy\n"
        assert global_command.read_bytes() == b"legacy\n"
        observed = _seal(slot)
        if baseline is None:
            baseline = observed
        else:
            assert baseline == observed
    assert (slot / ".venv/pyvenv.cfg").is_file()
    assert (slot / "uv.lock").is_file()
    assert not (slot / ".install-complete.json").exists()
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    observation = processes.run(
        [str(python), "-I", "-B", "-c",
         "import importlib.metadata,json,sys; "
         "d=importlib.metadata.distribution('copilot-extensions-worktree-manager'); "
         "print(json.dumps({'version':d.version,'prefix':sys.prefix,"
         "'origin':json.loads(d.read_text('direct_url.json'))}))"],
        cwd=home, env=environment, text=True, deadline=time.monotonic() + 30, check=True,
    )
    installed = json.loads(observation.stdout)
    assert Path(installed["prefix"]).samefile(slot / ".venv")
    assert Version(installed["version"]) == Version(identity.package_version)
    assert installed["origin"]["dir_info"] == {"editable": False}
    origin = urlsplit(installed["origin"]["url"])
    assert origin.scheme == "file" and Path(url2pathname(origin.path)).samefile(slot)
    assert _seal(slot) == baseline
    assert _seal(source) == before
