"""Contained app consumer checks; no installed-host or live venue effects."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import sysconfig
import time
import types
import venv
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from agent_procutil.owned_process import run_caller_owned

from agent_codespaces import __main__ as cli, config, owner_cli
from agent_codespaces.config import CodespacesConfig

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
SOURCE = "1.2.3-dev4+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16


def test_disabled_start_never_sets_up_or_launches_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = CodespacesConfig()
    resolved.connection_owner.enabled = False

    def read(*, include_cwd: bool) -> CodespacesConfig:
        assert include_cwd is False
        return resolved

    monkeypatch.setattr(config, "load_merged_config", read)
    monkeypatch.setattr(owner_cli, "cmd_source_setup", lambda *_: pytest.fail("unexpected setup"))
    monkeypatch.setattr("agent_codespaces.connection_owner.ensure_owner_running",
                        lambda *_: pytest.fail("unexpected launch"))
    assert cli.main(["__source-start"]) == 0


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("state", [
    "ready", "failed-ensure", "unselected", "foreign-package",
    "missing-proof", "refused-selection", "legacy-binding",
    "delayed-windows", "delayed-posix",
])
def test_start_admits_only_selected_installed_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    nested: bool, state: str,
) -> None:
    from importlib import metadata

    resolved = CodespacesConfig()
    resolved.connection_owner.enabled = True
    monkeypatch.setattr(config, "load_merged_config", lambda **_: resolved)
    root = tmp_path / "runtime"
    slot = root / "versions" / SOURCE
    slot.mkdir(parents=True)
    prefix = slot / ".venv" if nested else slot
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(owner_cli, "__file__", str(prefix / "lib" / "owner_cli.py"))
    monkeypatch.setattr(metadata, "version", lambda _: (
        "9.0.0" if state == "foreign-package" else "1.2.3.dev4"
    ))
    (root / "current-version").write_text(
        "different\n" if state == "unselected" else SOURCE + "\n", encoding="utf-8-sig",
    )
    calls: list[Any] = []
    from agent_codespaces import application_provider, connection_owner, source_build

    monkeypatch.setattr(application_provider, "register_installed_application",
                        lambda: pytest.fail("startup must not register providers"))

    selection = types.SimpleNamespace(
        root=root, identity="qualified-completion",
        selected_identity=lambda: None if state == "refused-selection" else "qualified-completion",
    )
    monkeypatch.setattr(source_build, "capture_owner_runtime", lambda actual: (
        None if state == "missing-proof" else selection
    ))
    monkeypatch.setattr(connection_owner, "_PROCESS_SELECTION", (
        None if state == "legacy-binding" else selection
    ))
    if state.startswith("delayed-"):
        monkeypatch.setattr(sys, "platform", "win32" if state == "delayed-windows" else "linux")

    def ensure_owner_running(actual: Any, *, spawn_timeout: float = 30.0) -> bool:
        calls.append(actual)
        if state.startswith("delayed-"):
            return spawn_timeout >= 33.0
        return state == "ready"

    monkeypatch.setattr("agent_codespaces.connection_owner.ensure_owner_running",
                        ensure_owner_running)
    if state in {
        "unselected", "foreign-package", "missing-proof", "refused-selection", "legacy-binding",
    }:
        assert cli.main(["__source-start"]) == 1
        message = capsys.readouterr().err
        expected = (
            "not selected" if state == "unselected"
            else "generation differ" if state == "foreign-package"
            else "attribution"
        )
        assert expected in message
        assert not calls
    else:
        assert cli.main(["__source-start"]) == (0 if state in {"ready", "delayed-windows"} else 1)
        assert calls == [resolved]


def test_stage_only_preserves_provider_selectors_and_live_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location(
        "_codespaces_application_install",
        REPO / "libs" / "installer-engine" / "runtime_application_install.py",
    )
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, installer)
    spec.loader.exec_module(installer)
    slot = tmp_path / "runtime" / "versions" / SOURCE
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    (prefix / "pyvenv.cfg").write_text("fixture\n")
    protected: dict[Path, tuple[bytes, int]] = {}
    for relative in (
        "runtime/current-version", "runtime/last-known-good",
        "runtime/connection-owner.holds.json", "runtime/connection-owner.local-forwards.json",
        "bridge/providers.d/agent-codespaces.json", "bridge/config.yaml",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"incumbent\n")
        protected[path] = (path.read_bytes(), path.stat().st_mtime_ns)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(installer, "_run", lambda *_: pytest.fail("stage invoked callback"))
    monkeypatch.setattr(installer, "_qualified", lambda *_: pytest.fail("stage published"))
    assert installer.install(slot, stage=True) == {"state": "staged", "slot": str(slot)}
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected} == protected


@pytest.mark.parametrize("unsafe", ["writable", "foreign", "exclusions"])
def test_setup_refusal_preserves_application_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    unsafe: str,
) -> None:
    if unsafe == "writable" and os.name != "posix":
        pytest.skip("POSIX mode bits")
    from agent_procutil import _daemon_instance_store as store

    spec = importlib.util.spec_from_file_location(
        "_codespaces_application_install",
        REPO / "libs" / "installer-engine" / "runtime_application_install.py",
    )
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, installer)
    spec.loader.exec_module(installer)
    home = tmp_path / "home"
    for name in ("HOME", "USERPROFILE", "AGENT_HOME", "XDG_CONFIG_HOME",
                 "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(home))
    home.mkdir()
    monkeypatch.setenv("AGENT_CODESPACES_HOME", str(home / "unrelated-root"))
    root = home / "runtime"
    prefix = root / "versions" / SOURCE / ".venv"
    root.mkdir(mode=0o700)
    prefix.mkdir(parents=True)
    (prefix / "pyvenv.cfg").write_text("fixture\n")
    if unsafe == "writable":
        root.chmod(0o775)
    elif unsafe == "foreign":
        plain = store._plain

        def check_owner(path: Path, **kwargs: bool) -> os.stat_result:
            if path == root:
                raise OSError("daemon instance path has a foreign owner")
            return plain(path, **kwargs)

        monkeypatch.setattr(store, "_plain", check_owner)
    else:
        evidence = root / "connection-owner.predecessors.json"
        evidence.write_bytes(b"{")
        evidence.chmod(0o600)

    launcher = home / "bin" / "agent-codespaces"
    launcher.parent.mkdir()
    protected = {
        launcher: b"incumbent launcher\n",
        root / "current-version": b"1.2.2\n",
        root / "last-known-good": b"1.2.2\n",
    }
    for path, body in protected.items():
        path.write_bytes(body)
    before = root.lstat()
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(installer, "_materialize_interpreter", lambda _: None)
    monkeypatch.setattr(installer, "_application", lambda _: {
        "name": "agent-codespaces", "setup": ["__source-setup"], "start": ["__source-start"],
        "root_environment": "AGENT_CODESPACES_HOME",
    })
    monkeypatch.setattr(installer, "_global_replacements", lambda *_: {launcher: b"incoming"})
    monkeypatch.setattr(
        "agent_codespaces.application_provider.register_installed_application",
        lambda: pytest.fail("refused setup must not register a provider"),
    )

    @contextmanager
    def qualified(*_args: object, **_kwargs: object) -> Iterator[tuple[None, Callable[[], object]]]:
        yield None, lambda: pytest.fail("refused setup proceeded to publication")

    def run(
        record: dict[str, Any], command: list[str], selected_root: Path, _slot: Path,
        **_kwargs: object,
    ) -> None:
        assert command == ["__source-setup"]
        monkeypatch.setenv(record["root_environment"], str(selected_root))
        if cli.main(command):
            raise RuntimeError("application setup refused")

    monkeypatch.setattr(installer, "_qualified", qualified)
    monkeypatch.setattr(installer, "_run", run)
    with pytest.raises(RuntimeError, match="application setup refused"):
        installer.install(root / "versions" / SOURCE, stage=False)
    error = capsys.readouterr().err
    assert str(root) in error
    assert {
        "writable": "permits untrusted writes",
        "foreign": "foreign owner",
        "exclusions": "Expecting property name",
    }[unsafe] in error
    assert {path: path.read_bytes() for path in protected} == protected
    assert os.path.samestat(root.lstat(), before)
    assert root.lstat().st_mode == before.st_mode
    assert not (root / ".startup-attempt").exists()


@pytest.fixture(scope="module")
def installed_application(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Path, Path, Path]]:
    root = tmp_path_factory.mktemp("copied-app")
    project = root / "source"
    project.mkdir()
    for name in ("pyproject.toml", "README.md", "readiness-isolation.json"):
        shutil.copyfile(PLUGIN / name, project / name)
    shutil.copytree(PLUGIN / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    wheels = root / "wheels"
    wheels.mkdir()
    build = run_caller_owned([
        sys.executable, "-I", "-c",
        "from setuptools.build_meta import build_wheel; "
        "import sys; build_wheel(sys.argv[1])", str(wheels),
    ], cwd=project, timeout=60, max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20)
    assert build.returncode == 0, build.stdout + build.stderr
    wheel, = wheels.glob("*.whl")
    copied = root / "copied" / wheel.name
    copied.parent.mkdir()
    shutil.copyfile(wheel, copied)
    prefix = root / "slot" / ".venv"
    venv.EnvBuilder(with_pip=False).create(prefix)
    python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    uv = shutil.which("uv")
    assert uv is not None, "canonical test runner requires UV"
    assert copied.read_bytes() == wheel.read_bytes()
    # Closed local artifact fixture, as in test_runtime_application_binstubs;
    # third-party dependencies come only from the runner's seasoned closure.
    result = run_caller_owned([
        uv, "pip", "install", "--python", str(python), "--offline", "--no-deps",
        "--no-index", str(copied),
    ], cwd=root, timeout=60, max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20)
    assert result.returncode == 0, result.stdout + result.stderr
    # Reuse the runner's admitted dependency closure, not its editable app.
    site = prefix / ("Lib/site-packages" if os.name == "nt"
                     else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
    (site / "fixture-dependencies.pth").write_text(
        f"import site; site.addsitedir({sysconfig.get_path('purelib')!r})\n", encoding="utf-8",
    )
    shutil.rmtree(project)
    shutil.rmtree(wheels)
    yield root, prefix, python


@pytest.mark.parametrize("bridge_first", [False, True])
def test_copied_wheel_installed_setup_resources_and_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    installed_application: tuple[Path, Path, Path], bridge_first: bool,
    record_property: Any,
) -> None:
    root, prefix, python = installed_application
    home = tmp_path / "home"
    home.mkdir()
    bridge = tmp_path / "bridge-config"
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "AGENT_HOME": str(home), "AGENT_BRIDGE_CONFIG_DIR": str(bridge),
        "AGENT_BRIDGE_INSTALL_DIR": str(tmp_path / "other-code"),
        "AGENT_CODESPACES_HOME": str(tmp_path / "codespaces-state"),
    }
    env.pop("PYTHONPATH", None)
    env.pop("AGENT_BRIDGE_PROVIDERS_DIR", None)
    global_command = home / ".local" / "bin" / (
        "agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces"
    )
    if bridge_first:
        bridge.mkdir()
        (bridge / "config.yaml").write_bytes(b"existing bridge configuration\n")
    preserved: dict[Path, tuple[bytes, int]] = {}
    for name in ("connection-owner.holds.json", "connection-owner.local-forwards.json"):
        path = Path(env["AGENT_CODESPACES_HOME"]) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"reserved fixture state\n")
        preserved[path] = (path.read_bytes(), path.stat().st_mtime_ns)
    resources = run_caller_owned([
        str(python), "-I", "-c",
        "from pathlib import Path; import sys, agent_codespaces; "
        "from agent_codespaces.codespace_assets import asset_text; "
        "assert Path(agent_codespaces.__file__).is_relative_to(Path(sys.prefix)); "
        "assert all(asset_text(name) for name in "
        "('ado-auth-helper-relay','ado-auth-helper-wrapper','auth-error-policy.instructions.md'))",
    ], cwd=root, env=env, timeout=30, max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20)
    assert resources.returncode == 0, resources.stdout + resources.stderr
    console = prefix / ("Scripts/agent-codespaces.exe" if os.name == "nt"
                        else "bin/agent-codespaces")
    declaration = bridge / "providers.d" / "agent-codespaces.standalone.json"
    modified = None
    for label in ("first", "repeat"):
        started = time.monotonic()
        result = run_caller_owned(
            [str(console), "__source-setup"], cwd=root, env=env, timeout=30,
            max_stdout_bytes=1 << 20, max_stderr_bytes=1 << 20,
        )
        elapsed = time.monotonic() - started
        record_property(f"installed_setup_{label}_seconds", elapsed)
        print(f"codespaces installed setup {label}: {elapsed:.3f}s; bridge_first={bridge_first}")
        assert result.returncode == 0, result.stdout + result.stderr
        if modified is not None:
            assert declaration.stat().st_mtime_ns == modified
        modified = declaration.stat().st_mtime_ns
    manifest = json.loads(declaration.read_text())
    assert manifest["command"] == [str(global_command)]
    assert not global_command.exists()
    assert not (tmp_path / "other-code").exists()
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in preserved} == preserved
    if bridge_first:
        assert (bridge / "config.yaml").read_bytes() == b"existing bridge configuration\n"
    monkeypatch.syspath_prepend(str(REPO / "plugins" / "agent-bridge" / "src"))
    from agent_bridge import provider_sources

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setattr(provider_sources, "resolve_active_plugins",
                        lambda: pytest.fail("plain application must not require plugin activation"))
    before = provider_sources.scan_provider_registry()
    assert "codespace" not in before.manifests
    assert any(f.reason == "missing-target" for f in before.findings)
    global_command.parent.mkdir(parents=True)
    global_command.write_text("fixture global front door\n")
    global_command.chmod(0o700)
    after = provider_sources.scan_provider_registry()
    assert after.manifests["codespace"].command == (str(global_command),)
    assert any(f.reason == "legacy-unattributed" for f in after.findings)
