"""Packaging-neutral adapter (V7) and the skill-facing ``which`` resolution contract."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from test_supplementary_install import ALPHA, TOOL, Fixture, commit, ready, tree, write
from worktree_manager import supplementary_install as supplementary
from worktree_manager.footprint_migration_services import launcher_argv
from worktree_manager.supplementary_install import install

try:  # tomllib is stdlib on 3.11+; tomli backports it for 3.10.
    tomllib: Any = importlib.import_module("tomllib")
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.10
    tomllib = importlib.import_module("tomli")

ADAPTER = Path(__file__).with_name("fixtures") / "supplementary-adapter"
NATIVE = "plugin:native@owner/adopter/hello-native"
ARTIFACT = "hello.cmd" if os.name == "nt" else "hello.sh"
REPOSITORY = Path(__file__).resolve().parents[2]


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The root binding the canonical producer writes into application.json.
PRODUCER = load_module("supplementary_adapter_producer", REPOSITORY / "tools" / "runtime_application_project.py")
ROOT_ENVIRONMENT: str = PRODUCER.root_binding("hello-native")[0]


def copy_project(destination: Path) -> Path:
    """Copy the adapter and record its artifact digests, as building the adapter wheel would.

    The digests are derived from the pristine checked-in bytes at preparation
    time, never committed beside them; tampering happens after this step.
    """
    shutil.copytree(ADAPTER, destination, ignore=shutil.ignore_patterns("__pycache__"))
    artifacts = destination / "src" / "hello_native_adapter" / "artifacts"
    manifest = json.loads((artifacts / "declaration.json").read_text(encoding="utf-8"))
    for entry in manifest["artifacts"].values():
        entry["sha256"] = hashlib.sha256((artifacts / entry["file"]).read_bytes()).hexdigest()
    (artifacts / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return destination


def test_adapter_reads_the_root_binding_the_producer_supplies() -> None:
    adapter = load_module("supplementary_adapter_fixture", ADAPTER / "src" / "hello_native_adapter" / "__init__.py")
    assert ROOT_ENVIRONMENT == "HELLO_NATIVE_HOME"
    assert adapter.ROOT_ENVIRONMENT == ROOT_ENVIRONMENT


def test_fixture_commits_no_digest_of_its_own_artifacts() -> None:
    """Digests of in-tree files are derived when the adapter is built, never pinned in the PR."""
    artifacts = ADAPTER / "src" / "hello_native_adapter" / "artifacts"
    assert not (artifacts / "manifest.json").exists()
    declared = json.loads((artifacts / "declaration.json").read_text(encoding="utf-8"))
    assert all("sha256" not in entry for entry in declared["artifacts"].values())


def run_adapter(project: Path, *args: str, root: Path | None = None) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": str(project / "src")}
    environment.pop(ROOT_ENVIRONMENT, None)
    if root is not None:
        environment[ROOT_ENVIRONMENT] = str(root)
    return subprocess.run(
        [sys.executable, "-m", "hello_native_adapter", *args], env=environment,
        capture_output=True, text=True, timeout=60, check=False, **no_window_kwargs(),
    )


def setup_arguments() -> list[str]:
    metadata = tomllib.loads((ADAPTER / "pyproject.toml").read_text(encoding="utf-8"))
    application = metadata["tool"]["copilot-extensions"]["application"]
    assert application["start"] == []
    return list(application["setup"])


def test_adapter_setup_verifies_its_artifact_and_preserves_configuration(tmp_path: Path) -> None:
    project = copy_project(tmp_path / "slot")
    root = tmp_path / "root"
    setup = setup_arguments()
    assert run_adapter(project, *setup).returncode == 1  # the application root is required
    assert run_adapter(project, *setup, root=root).returncode == 0
    config = root / "state" / "config.json"
    config.write_text('{"greeting": "edited"}', encoding="utf-8")
    assert run_adapter(project, *setup, root=root).returncode == 0
    assert json.loads(config.read_text(encoding="utf-8")) == {"greeting": "edited"}
    ran = run_adapter(project)
    assert ran.returncode == 0, ran.stderr
    artifacts = project / "src" / "hello_native_adapter" / "artifacts"
    assert "hello-native 1.0 from" in ran.stdout
    assert Path(ran.stdout.split(" from ", 1)[1].strip()).resolve() == artifacts.resolve()

    (artifacts / ARTIFACT).write_bytes(b"echo tampered")
    for args in (setup, []):
        refused = run_adapter(project, *args, root=root)
        assert refused.returncode == 1 and "does not match the recorded" in refused.stderr
        assert "tampered" not in refused.stdout


def register_adapter(fx: Fixture) -> None:
    """Add the adapter as an adopter plugin registration at a new commit."""
    plugins = ("alpha", "beta", "gamma", "native")
    write(fx.source / ".github/plugin/marketplace.json", {
        "name": "adopter-local", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in plugins],
    })
    write(fx.source / "plugins/native/plugin.json", {"name": "native"})
    write(fx.source / "plugins/native/scripts/service.yaml", TOOL.format(
        name="hello-native", project="hello-native", commands="hello-native", dependencies="",
    ))
    copy_project(fx.source / "plugins/native/app")
    pyproject = fx.source / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + 'hello-native = "plugins/native/app"\n', encoding="utf-8",
    )
    commit(fx.source)
    settings = fx.harness / ".github/copilot/settings.json"
    selection = json.loads(settings.read_text(encoding="utf-8"))
    selection["enabledPlugins"]["native@adopter-local"] = True
    write(settings, selection)


def adapter_footprint(fx: Fixture, output: Path, *, tamper: bool = False) -> Path:
    """The exported footprint for the adapter: its project plus slot-local setup front doors.

    The front doors stand in for the generated ``bin/setup``: they invoke the
    project's declared setup callback, then select the slot and publish a
    neutral launcher that runs the adapter's entry point from the slot.
    """
    write(output / "footprint.json", {
        "schema": "copilot-extensions.application-footprint", "version": 1,
        "apps": [{"name": "hello-native", "version": "1.0", "dependencies": []}],
    })
    app = copy_project(output / "apps" / "hello-native")
    if tamper:
        (app / "src" / "hello_native_adapter" / "artifacts" / ARTIFACT).write_bytes(b"echo tampered")
    write(app / "application.json", {
        "name": "hello-native", "commands": ["hello-native"], "root_environment": ROOT_ENVIRONMENT,
        "construction": {"runtime_version": "1.0", "identity": {"runtime_source": {"source_commit": fx.commit}}},
    })
    write(app / "uv.lock", "version = 1\n")
    setup = " ".join(setup_arguments())
    write(app / "bin" / "setup.ps1", (
        "$ErrorActionPreference = 'Stop'\n"
        "if ($args -contains '--stage') { exit 0 }\n"
        "$slot = Split-Path -Parent $PSScriptRoot\n"
        "$python = $env:ADAPTER_TEST_PYTHON\n"
        "$env:PYTHONPATH = Join-Path $slot 'src'\n"
        f"& $python -m hello_native_adapter {setup}\n"
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        f"Set-Content -LiteralPath (Join-Path $env:{ROOT_ENVIRONMENT} 'current-version') -Value (Split-Path -Leaf $slot)\n"
        "New-Item -ItemType Directory -Force -Path $env:SUPPLEMENTARY_TEST_BIN | Out-Null\n"
        "Set-Content -LiteralPath (Join-Path $env:SUPPLEMENTARY_TEST_BIN 'hello-native.cmd') -Value @(\n"
        "  \"@set `\"PYTHONPATH=$slot\\src`\"\", \"@`\"$python`\" -m hello_native_adapter %*\")\n"
    ))
    write(app / "bin" / "setup.sh", (
        "#!/bin/sh\nset -eu\n"
        'if [ "${1:-}" = "--stage" ]; then exit 0; fi\n'
        'slot=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\n'
        f'PYTHONPATH="$slot/src" "$ADAPTER_TEST_PYTHON" -m hello_native_adapter {setup}\n'
        f'basename "$slot" > "${ROOT_ENVIRONMENT}/current-version"\n'
        'mkdir -p "$SUPPLEMENTARY_TEST_BIN"\n'
        "printf '#!/bin/sh\\nPYTHONPATH=\"%s/src\" exec \"%s\" -m hello_native_adapter \"$@\"\\n' "
        '"$slot" "$ADAPTER_TEST_PYTHON" > "$SUPPLEMENTARY_TEST_BIN/hello-native"\n'
        'chmod +x "$SUPPLEMENTARY_TEST_BIN/hello-native"\n'
    ))
    return output


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
    if shutil.which("pwsh" if os.name == "nt" else "sh") is None:
        pytest.skip("application setup needs PowerShell 7 or a POSIX shell")
    fx = Fixture(tmp_path)
    register_adapter(fx)
    monkeypatch.setenv("HOME", str(fx.home))
    monkeypatch.setenv("USERPROFILE", str(fx.home))
    monkeypatch.setenv("SUPPLEMENTARY_TEST_BIN", str(fx.home / ".local" / "bin"))
    monkeypatch.setenv("ADAPTER_TEST_PYTHON", sys.executable)
    fx.opt_in()
    return fx


def install_adapter(fx: Fixture, *, tamper: bool = False) -> tuple[int, dict[str, object]]:
    def export(
        snapshots: Any, dependencies: Any, projects: Any, output: Path, deadline: float,
    ) -> Path:
        assert dict(projects) == {"hello-native": "hello-native"}
        return adapter_footprint(fx, output, tamper=tamper)

    return install(fx.ctx, fx.harness, (), (NATIVE,), produce=fx.produce, export=export, qualify=ready, timeout=120.0)


def test_adapter_carried_artifact_installs_and_runs_from_its_slot(adapter: Fixture) -> None:
    fx = adapter
    code, message = supplementary.which(fx.ctx, "hello-native", fx.harness)
    assert code == 1 and NATIVE in message
    code, report = install_adapter(fx)
    assert code == supplementary.EXIT_OK, report
    assert report["result"] == "installed"
    root = fx.ctx.apps_root / "hello-native"
    slot = root / "versions" / "1.0"
    assert json.loads((root / "state" / "config.json").read_text(encoding="utf-8")) == {"greeting": "hello"}
    assert not (slot / "state").exists()

    code, launcher = supplementary.which(fx.ctx, "hello-native")
    assert code == 0
    ran = subprocess.run(
        launcher_argv(Path(launcher), []), capture_output=True, text=True, timeout=60, check=False,
        **no_window_kwargs(),
    )
    assert ran.returncode == 0, ran.stderr
    origin = Path(ran.stdout.split(" from ", 1)[1].strip()).resolve()
    assert origin == (slot / "src" / "hello_native_adapter" / "artifacts").resolve()
    assert not origin.is_relative_to(fx.source.resolve())
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[NATIVE].action == "reused"


def test_a_tampered_artifact_fails_setup_and_records_no_receipt(adapter: Fixture) -> None:
    fx = adapter
    code, report = install_adapter(fx, tamper=True)
    assert code == supplementary.EXIT_FAILED and report["result"] == "failed"
    assert NATIVE not in supplementary.load_receipts(fx.ctx)
    assert supplementary.which(fx.ctx, "hello-native")[0] == 1


def suggested_install(message: str) -> list[str]:
    """The arguments of the install action named in a ``which`` diagnostic."""
    action = message.split("`")[1]
    words = [w.strip('"\'') for w in shlex.split(action, posix=os.name != "nt")]
    assert words[:3] == ["worktree-manager", "supplementary", "install"], action
    return words[2:]


def assert_install_is_accepted(fx: Fixture, arguments: list[str]) -> None:
    """The suggested install parses and plans; a usage error would exit 2."""
    assert supplementary.main([*arguments, "--dry-run", "--json"], context=fx.ctx) in (
        supplementary.EXIT_OK, supplementary.EXIT_BLOCKED,
    )


def test_which_cli_contract_for_skills(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The documented skill-facing contract: stream, exit code and no side effects."""
    fx = Fixture(tmp_path)
    fx.opt_in()
    before = tree(fx.home)
    assert supplementary.main(["which", "alpha", "--harness", str(fx.harness)], context=fx.ctx) == 1
    out, err = capsys.readouterr()
    assert out == ""
    suggested = suggested_install(err)
    assert suggested == ["install", ALPHA, "--harness", str(fx.harness)]
    assert_install_is_accepted(fx, suggested)
    capsys.readouterr()
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == 1
    out, err = capsys.readouterr()
    assert out == "" and "not provided by any installed supplementary installable" in err
    assert tree(fx.home) == before  # never installs, stamps or records anything

    # Without --harness, an enrolled source selection supplies the install action's context.
    assert supplementary.main(["enroll", "--harness", str(fx.harness)], context=fx.ctx) == 0
    capsys.readouterr()
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == 1
    out, err = capsys.readouterr()
    assert out == "" and suggested_install(err) == ["install", ALPHA, "--harness", str(fx.harness.absolute())]
    assert supplementary.main(["unenroll"], context=fx.ctx) == 0
    capsys.readouterr()

    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.count("\n") == 1 and Path(out.strip()).is_file()
    assert not Path(out.strip()).is_relative_to(fx.source)

    Path(out.strip()).unlink()
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == 1
    out, err = capsys.readouterr()
    assert out == "" and "launcher is not installed" in err
    assert suggested_install(err) == ["install", ALPHA, "--harness", "<harness-checkout>"]
    sources = ["--harness", str(fx.harness), "--repository", str(fx.source)]
    assert supplementary.main(["which", "alpha", *sources], context=fx.ctx) == 1
    out, err = capsys.readouterr()
    assert out == "" and "launcher is not installed" in err
    suggested = suggested_install(err)
    assert suggested == ["install", ALPHA, *sources]
    assert_install_is_accepted(fx, suggested)
    with pytest.raises(SystemExit) as raised:
        supplementary.main(["which"], context=fx.ctx)
    assert raised.value.code == 2
