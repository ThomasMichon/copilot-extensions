"""Real snapshot dispatch through canonical, disposable installation owners."""

from __future__ import annotations

import importlib.util
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv
from types import ModuleType, SimpleNamespace
from collections.abc import Iterator, Mapping, Sequence
from typing import TypedDict, cast

import pytest
from agent_procutil.owned_process import run_caller_owned

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_PLUGIN = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN.parents[1]


class Snapshot(TypedDict):
    schema: str
    state_root: str
    topology: dict[str, str]
    profiles: dict[str, str]
    aliases: list[dict[str, str]]
    captured_at: str
    connectivity: str
    effective_routes: str


class DeadlineResult(TypedDict):
    phase: str
    seconds: float
    deadline_seconds: int
    exception: str
    descendant_reaped: bool


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


launcher = load(_PLUGIN / "scripts" / "snapshot_runtime.py", "snapshot_launcher_test")
writer = load(_PLUGIN / "scripts" / "write_session_guidance.py", "snapshot_writer_test")


def _functional_profile() -> bool:
    profile = os.environ.get("AGENT_SSH_SNAPSHOT_TEST_PROFILE", "standard")
    if profile not in ("standard", "busy-host-functional"):
        raise ValueError(f"Unknown SSH snapshot test profile: {profile}")
    return profile == "busy-host-functional"


def _optional_functional_prelude() -> str:
    if not _functional_profile():
        return ""
    return (
        "from agent_ssh import _worktrees\n"
        "from functools import partial\n"
        "_worktrees._read_state_root=partial(_worktrees._read_state_root,timeout=30)\n"
    )


def _functional_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep actual bootstrap/runtime dispatch; widen only the test's positive calls."""
    if not _functional_profile():
        return
    contributor_argv = writer._contributor_argv
    run_owned = writer._run_owned_contributor
    driver = (
        "import runpy,subprocess,sys\n"
        "path=sys.argv[1]\n"
        "main=runpy.run_path(path)['main']\n"
        "original_call=subprocess.call\n"
        "def call(command,**kwargs):\n"
        " assert command[-2]=='-c',command\n"
        f" command[-1]={_optional_functional_prelude()!r}+command[-1]\n"
        " return original_call(command,**kwargs)\n"
        "subprocess.call=call\n"
        "sys.argv=[path,'snapshot']\n"
        "raise SystemExit(main())\n"
    )

    def argv(root: Path, stem: str) -> list[str] | None:
        command = contributor_argv(root, stem)
        if command and stem == "emit-mesh-pointer" and command[-1] == "snapshot":
            return [*command[:-2], "-c", driver, command[-2]]
        return cast(list[str] | None, command)

    def owned(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        kwargs["timeout"] = 60
        return cast(subprocess.CompletedProcess[str], run_owned(*args, **kwargs))

    monkeypatch.setattr(writer, "_contributor_argv", argv)
    monkeypatch.setattr(writer, "_run_owned_contributor", owned)


def _evidence_profile() -> dict[str, str]:
    return {
        "test_profile": "busy-host-functional" if _functional_profile() else "standard",
        "original_budget_performance": "unqualified",
    }


def test_windowless_parent_retains_native_pipe_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(writer.sys, "executable", str(tmp_path / "pythonw.exe"))
    argv = writer._contributor_argv(_PLUGIN, "emit-mesh-pointer")
    assert argv[0] == str(tmp_path / "python.exe")
    assert argv[1:4] == ["-I", "-X", "utf8"]


def test_legacy_decision_and_slot_selection_belong_to_packaged_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    python = tmp_path / "versions" / "1.0.0" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("not executed")

    class Primitive:
        def probe_legacy_entrypoint(self, **kwargs: object) -> dict[str, object]:
            calls.append(kwargs)
            return {"probeReason": "legacy-active", "legacy": {"root": str(tmp_path)}}

    class Runtime:
        def resolve_python(self, root: Path) -> Path:
            assert root == tmp_path
            return python

        def versions_root(self, root: Path) -> Path:
            return root / "versions"

    monkeypatch.setattr(
        launcher,
        "load",
        lambda path, _: Primitive() if "installation-context" in str(path) else Runtime(),
    )
    command, environment = launcher.runtime_command(
        tmp_path,
        "agent-ssh",
        {
            "PYTHONPATH": "foreign",
            "PYTHONHOME": "foreign",
            "VIRTUAL_ENV": "foreign",
        },
    )
    assert command[:4] == [str(python), "-I", "-X", "utf8"]
    assert calls[0]["plugin_id"] == "agent-ssh"
    assert not {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"} & environment.keys()
    assert environment["AGENT_SSH_NO_SELFPROVISION"] == "1"


@pytest.mark.parametrize(
    "reason", ["migration-required", "maintenance-active", "foreign-environment"]
)
def test_nonlegacy_decision_never_selects_a_legacy_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    class Primitive:
        def probe_legacy_entrypoint(self, **_: object) -> dict[str, object]:
            return {"probeReason": reason, "context": None}

    def imported(path: Path, _: str) -> Primitive:
        assert path.name != "versioned_runtime.py", "refusal fell back to legacy"
        return Primitive()

    monkeypatch.setattr(launcher, "load", imported)
    with pytest.raises(ValueError, match="refuses"):
        launcher.runtime_command(tmp_path, "agent-ssh", {})


def test_missing_completed_runtime_cannot_fall_back_to_running_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Primitive:
        def probe_legacy_entrypoint(self, **_: object) -> dict[str, object]:
            return {"probeReason": "legacy-active", "legacy": {"root": str(tmp_path)}}

        def resolve_python(self, _: Path) -> None:
            return None

    monkeypatch.setattr(launcher, "load", lambda *_: Primitive())
    with pytest.raises(FileNotFoundError, match="completed runtime"):
        launcher.runtime_command(tmp_path, "agent-ssh", {})


@pytest.mark.parametrize("changed", ["generation", "governance"])
def test_optional_runtime_selection_revalidates_caller_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    root = tmp_path / "durable" / "marketplaces" / "sample" / "plugins" / "agent-ssh"
    cell = root.parent.parent
    (cell / "plugins" / "agent-worktrees").mkdir(parents=True)
    own = {
        "pluginRoot": str(root), "cellRoot": str(cell),
        "installReceipt": str(root / "install.json"), "generation": 1,
        "invocationGovernance": {"actualMode": "namespaced"},
    }
    active = {key: value for key, value in own.items() if key != "invocationGovernance"}
    governance = dict(cast(dict[str, str], own["invocationGovernance"]))
    calls: list[str] = []

    def context(
        _primitive: object, _receipt: Path, _durable: Path, plugin: str,
        _cell: Path, _environment: Mapping[str, str],
    ) -> dict[str, object]:
        calls.append(plugin)
        return dict(active) if plugin == "agent-ssh" else {"payloadRoot": str(tmp_path)}

    peer = SimpleNamespace(
        _active_context=context,
        _governance=lambda *_args: dict(governance),
        peer_environment=lambda *_args: {},
    )
    monkeypatch.setattr(launcher, "load", lambda *_args: peer)
    monkeypatch.setitem(sys.modules, "_owner_installation_context", cast(ModuleType, object()))

    def runtime(*_args: object) -> tuple[list[str], dict[str, str]]:
        calls.append("runtime")
        if changed == "generation":
            active["generation"] = 2
        else:
            governance["actualMode"] = "legacy"
        return ["python", "-m", "agent_worktrees"], {}

    monkeypatch.setattr(launcher, "runtime_command", runtime)
    with pytest.raises(ValueError, match="Caller installation changed"):
        launcher.worktrees_command(tmp_path, own)
    assert calls[-2:] == ["runtime", "agent-ssh"]


def _slot_command(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runtime = load(_PLUGIN / "scripts" / "versioned_runtime.py", "snapshot_slot_authority")
    original = launcher.load

    class Primitive:
        def probe_legacy_entrypoint(self, **_: object) -> dict[str, object]:
            return {"probeReason": "legacy-active", "legacy": {"root": str(root)}}

    monkeypatch.setattr(
        launcher,
        "load",
        lambda path, name: (
            Primitive()
            if "installation-context" in str(path)
            else runtime
            if path.name == "versioned_runtime.py"
            else original(path, name)
        ),
    )
    slot = root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    (slot / ".install-complete.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "completed_at": "2026-01-01T00:00:00Z",
                "pid": 1,
            }
        )
    )
    (root / "current-version").write_text("1.0.0")
    return slot


@pytest.mark.parametrize("nested", [False, True])
def test_redirected_interpreter_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    slot = _slot_command(tmp_path / "owner", monkeypatch)
    environment = slot / ".venv" if nested else slot
    environment.mkdir(exist_ok=True)
    outside = tmp_path / "outside" / "Scripts"
    outside.mkdir(parents=True)
    (outside / "python.exe").write_text("must not execute")
    link = environment / "Scripts"
    if os.name == "nt":
        result = run_caller_owned(
            [os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(link), str(outside)],
            timeout=5,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
        assert result.returncode == 0, result.stderr
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="interpreter"):
        launcher.runtime_command(tmp_path, "agent-ssh", {})


@pytest.mark.parametrize("nested", [False, True])
def test_interpreter_leaf_is_never_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    slot = _slot_command(tmp_path / "owner", monkeypatch)
    binary = (slot / ".venv" if nested else slot) / "bin"
    binary.mkdir(parents=True)
    python = binary / "python"
    python.write_text("not executed")
    original = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        assert path != python, "interpreter leaf was resolved"
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    argv, _ = launcher.runtime_command(tmp_path, "agent-ssh", {})
    assert argv[0] == str(python)


@pytest.mark.skipif(os.name == "nt", reason="native POSIX venv interpreter symlink")
@pytest.mark.parametrize("nested", [False, True])
def test_posix_interpreter_leaf_symlink_remains_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    slot = _slot_command(tmp_path / "owner", monkeypatch)
    binary = (slot / ".venv" if nested else slot) / "bin"
    binary.mkdir(parents=True)
    python = binary / "python"
    python.symlink_to(sys.executable)
    argv, _ = launcher.runtime_command(tmp_path, "agent-ssh", {})
    assert argv[0] == str(python)


def _purelib(python: str | Path, *, scheme: str | None = None) -> Path:
    code = (
        "import json,sys,sysconfig; "
        "options={'scheme':sys.argv[1]} if len(sys.argv)>1 else {}; "
        "print(json.dumps(sysconfig.get_path('purelib',**options)))"
    )
    result = run_caller_owned(
        [str(python), "-I", "-X", "utf8", "-c", code, *([scheme] if scheme else [])],
        timeout=5,
        max_stdout_bytes=8192,
        max_stderr_bytes=8192,
    )
    if result.returncode:
        raise ValueError("Selected interpreter purelib query failed")
    path = Path(json.loads(result.stdout))
    if not path.is_absolute():
        raise ValueError("Selected interpreter purelib must be absolute")
    return path


def _compile_native_fixture(python: Path, paths: Sequence[Path]) -> None:
    result = run_caller_owned(
        [str(python), "-I", "-m", "compileall", "-q", *(str(path) for path in paths)],
        timeout=60 if _functional_profile() else 30,
        max_stdout_bytes=8192,
        max_stderr_bytes=8192,
    )
    assert result.returncode == 0, result.stderr


def test_native_fixture_compilation_does_not_use_the_runner_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "module.py"
    source.write_text("value = 'native fixture'\n", encoding="utf-8")
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "runner-cache"))
    _compile_native_fixture(Path(sys.executable), [source])
    assert list((tmp_path / "__pycache__").glob("module.*.pyc"))


def _older_snapshot_slot() -> Path:
    root = Path.home() / ".agent-ssh"
    slot = root / "versions" / "0.9.0"
    shutil.copytree(
        root / "versions" / "1.0.0",
        slot,
        ignore=shutil.ignore_patterns(".install-complete.json", "__pycache__"),
    )
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    legacy = (_PLUGIN / "tests" / "fixtures" / "session_snapshot_legacy.py.txt").read_bytes()
    legacy = legacy.replace(b"\r\n", b"\n")
    # Exact released snapshot module from 75424b8, before its executable tail.
    assert hashlib.sha256(legacy).hexdigest() == (
        "d8dfe999045d24b4fa9517f1e32f3a74d56233b5d3c90086da1cfb0920068098"
    )
    (_purelib(python) / "agent_ssh" / "session_snapshot.py").write_bytes(legacy)
    (slot / ".install-complete.json").write_text(
        json.dumps(
            {
                "version": "0.9.0",
                "completed_at": "2026-01-01T00:00:00Z",
                "pid": os.getpid(),
            }
        )
    )
    (root / "versions" / "2.0.0").mkdir()
    (root / "current-version").write_text("2.0.0")
    (root / "last-known-good").write_text("0.9.0")
    return python


def test_selected_peer_purelib_uses_its_minor_not_the_runner_minor(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_python = sys.executable
    selected_version = sys.version_info
    runner_minor = 10 if selected_version.minor != 10 else 11
    module = sys.modules[__name__]
    monkeypatch.setattr(
        module,
        "sys",
        SimpleNamespace(
            executable=selected_python,
            version_info=SimpleNamespace(major=3, minor=runner_minor),
        ),
    )
    # Ask the real selected interpreter for a POSIX layout even on Windows;
    # no second host runtime or fabricated interpreter answer is required.
    path = _purelib(selected_python, scheme="posix_prefix")
    assert f"python{selected_version.major}.{selected_version.minor}" in str(path)
    assert f"python3.{runner_minor}/" not in path.as_posix()


def _fixture_source_roots(source: Path) -> Iterator[Path]:
    pending, visited = [source], set[Path]()
    while pending:
        project = pending.pop().resolve()
        if project in visited:
            continue
        assert project.is_relative_to(_REPO)
        visited.add(project)
        manifest = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        if (project / "src").is_dir():
            yield project / "src"
        for origin in manifest.get("tool", {}).get("uv", {}).get("sources", {}).values():
            if isinstance(origin, dict) and "path" in origin:
                pending.append(project / origin["path"])


def test_native_fixture_selects_transitive_declared_sources_without_unrelated_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(globals(), "_REPO", tmp_path)
    for name, dependency in (
        ("caller", "dependency"), ("dependency", "transitive"),
        ("transitive", "caller"), ("unrelated", None),
    ):
        project = tmp_path / name
        (project / "src").mkdir(parents=True)
        (project / "pyproject.toml").write_text(
            f'[tool.uv.sources]\nselected = {{path = "../{dependency}"}}\n'
            if dependency else "",
            encoding="utf-8",
        )
    assert set(_fixture_source_roots(tmp_path / "caller")) == {
        tmp_path / name / "src" for name in ("caller", "dependency", "transitive")
    }


def _cell(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, host_context: bool = False,
    legacy: bool = False, nested: bool = False, cold_payload: bool = False,
) -> tuple[dict[str, Path], dict[str, Path]]:
    original_home = Path.home()
    original_peer_site = None
    original_peer_python = None
    if host_context:
        runtime = launcher.load(
            _PLUGIN / "scripts" / "versioned_runtime.py", "native_fixture_runtime"
        )
        peer_python = runtime.resolve_python(original_home / ".agent-worktrees")
        assert peer_python is not None
        original_peer_python = peer_python
        original_peer_site = _purelib(peer_python)
    if legacy:
        home = root / "home"
        home.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
        monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
        monkeypatch.delenv("AGENT_RT_ROOT", raising=False)
        monkeypatch.setenv("AGENT_HOME", str(original_home if host_context else home))
        copilot = home / ".copilot"
        copilot.mkdir()
        monkeypatch.setenv("COPILOT_HOME", str(copilot))
        monkeypatch.setenv("COPILOT_CACHE_HOME", str(home / ".copilot-cache"))
        (copilot / "settings.json").write_text(
            json.dumps(
                {
                    "extraKnownMarketplaces": {
                        "snapshot-tools": {
                            "source": {"source": "github", "repo": "example/snapshot-tools"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        catalog = root / ".github" / "plugin"
        catalog.mkdir(parents=True)
        (catalog / "marketplace.json").write_text(
            json.dumps(
                {
                    "name": "snapshot-tools",
                    "owner": {"name": "example"},
                    "plugins": [
                        {
                            "name": name,
                            "source": f"./home/.copilot/installed-plugins/snapshot-tools/{name}",
                        }
                        for name in ("agent-ssh", "agent-worktrees")
                    ],
                }
            ),
            encoding="utf-8",
        )
        cached_catalog = (
            home / ".copilot-cache" / "marketplaces" / "snapshot-tools" / ".github" / "plugin"
        )
        cached_catalog.mkdir(parents=True)
        shutil.copyfile(catalog / "marketplace.json", cached_catalog / "marketplace.json")
    primitive = load(
        _PLUGIN / "scripts" / "installation-context" / "installation_context.py",
        "snapshot_fixture_primitive",
    )
    durable = root / "durable"
    contexts: dict[str, Path] = {}
    payloads: dict[str, Path] = {}
    for plugin in ("agent-ssh", "agent-worktrees"):
        payload = (
            home / ".copilot" / "installed-plugins" / "snapshot-tools" / plugin
            if legacy
            else root / "payloads" / plugin
        )
        source = _REPO / "plugins" / plugin
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc") if cold_payload else None
        shutil.copytree(source / "scripts", payload / "scripts", ignore=ignore)
        shutil.copytree(source / "src", payload / "src", ignore=ignore)
        shutil.copyfile(source / "plugin.json", payload / "plugin.json")
        shutil.copytree(source / "bin", payload / "bin")
        procutil = payload / "libs" / "agent-procutil" / "src" / "agent_procutil"
        procutil.mkdir(parents=True)
        shutil.copyfile(
            _REPO / "libs" / "agent-procutil" / "src" / "agent_procutil" / "__init__.py",
            procutil / "__init__.py",
        )
        environment = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "COPILOT_EXTENSIONS_CONTEXT",
                "COPILOT_PLUGIN_ROOT",
                "AGENT_RT_ROOT",
            }
        }
        if legacy:
            receipt = home / f".{plugin}" / "install.json"
            receipt.parent.mkdir(parents=True, exist_ok=True)
        else:
            context = primitive.stamp_context(
                payload_version="1.0.0",
                payload_origin="explicit",
                expected_namespace_generation=0 if not contexts else 1,
                expected_install_generation=0,
                payload_root=payload,
                plugin_id=plugin,
                durable_home=durable,
                source_descriptor={"kind": "github", "repo": "example/snapshot-tools"},
                marketplace_key="snapshot-tools",
                environment=environment,
            )
            receipt = Path(context["installReceipt"])
            primitive.compare_and_swap_activation(
                context=receipt,
                expected_marketplace_id=context["marketplaceId"],
                expected_plugin_id=plugin,
                expected_namespace_generation=1,
                expected_install_generation=1,
                expected_activation_generation=0,
                activation_mode="namespaced",
                activation_state="active",
                legacy_disposition="absent",
                legacy_probe={
                    "declared": True,
                    "result": "absent",
                    "checkedAt": "2026-01-01T00:00:00Z",
                },
                durable_home=durable,
                environment=environment,
            )
        slot = receipt.parent / "versions" / "1.0.0"
        environment_root = slot / ".venv" if nested else slot
        native_peer = host_context and plugin == "agent-worktrees"
        if native_peer:
            assert original_peer_site is not None and original_peer_python is not None
            subprocess.run(
                [str(original_peer_python), "-m", "venv", "--without-pip", str(environment_root)],
                check=True,
                capture_output=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
            )
            site = environment_root / original_peer_site.relative_to(original_peer_python.parent.parent)
            # Preserve the independent peer's installed package/dependency bytes
            # and interpreter ABI instead of mixing in source dependencies.
            shutil.copytree(original_peer_site, site, dirs_exist_ok=True)
            shutil.rmtree(site / "agent_worktrees")
            shutil.copytree(
                payload / "src" / "agent_worktrees",
                site / "agent_worktrees",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        else:
            venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(environment_root)
            site = environment_root / (
                "Lib/site-packages"
                if os.name == "nt"
                else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
            )
        # Materialize an installed package layout, not dozens of editable
        # source roots on sys.path (which has very different native I/O cost).
        ignore = shutil.ignore_patterns("__pycache__")
        if not native_peer:
            for source_root in _fixture_source_roots(source):
                for package in source_root.iterdir():
                    if package.is_dir():
                        shutil.copytree(
                            package, site / package.name, dirs_exist_ok=True, ignore=ignore
                        )
                    elif package.suffix == ".py":
                        shutil.copyfile(package, site / package.name)
            paths = [str(p) for p in sys.path if "site-packages" in p]
            (site / "snapshot-fixture.pth").write_text("\n".join(paths) + "\n", encoding="utf-8")
        payload_source = payload / "src" / plugin.replace("-", "_")
        payload_inputs = [
            payload_source / "_peer_launch.py",
            *payload_source.glob("_installation_context*.py"),
            payload / "scripts" / "installation-context",
        ]
        payload_inputs.extend(
            path for name in (
                "snapshot_runtime.py", "snapshot_worktrees.py",
                "versioned_runtime.py", "registry_root.py",
            )
            if (path := payload / "scripts" / name).is_file()
        )
        _compile_native_fixture(
            environment_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
            [site / "agent_worktrees" if native_peer else site, *([] if cold_payload else payload_inputs)],
        )
        (slot / ".install-complete.json").write_text(
            json.dumps(
                {
                    "version": "1.0.0",
                    "completed_at": "2026-01-01T00:00:00Z",
                    "pid": os.getpid(),
                }
            ),
            encoding="utf-8",
        )
        (receipt.parent / "current-version").write_text("1.0.0", encoding="utf-8")
        contexts[plugin] = receipt
        payloads[plugin] = payload
    if not legacy:
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(contexts["agent-ssh"]))
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", str(payloads["agent-ssh"]))
    monkeypatch.setenv("AGENT_SSH_PAYLOAD_ROOT", str(payloads["agent-ssh"]))
    monkeypatch.setenv("AGENT_RT_ROOT", str(contexts["agent-ssh"].parent))
    return contexts, payloads


def _snapshot(home: Path) -> Snapshot:
    content = (
        home
        / ".copilot"
        / "session-state"
        / "session-1"
        / "instructions"
        / "agent-ssh"
        / "session-guidance.instructions.md"
    ).read_text(encoding="utf-8")
    assert "session command catalog" in content
    assert len(content.encode("utf-8")) <= 4096
    values = [
        cast(Snapshot, json.loads(part.split("\n```", 1)[0]))
        for part in content.split("```json\n")[1:]
    ]
    return next(
        value
        for value in values
        if value.get("schema") == "copilot-extensions.ssh-session-snapshot"
    )


def _configured_caller(root: Path) -> tuple[Path, Path]:
    repo = root / "caller"
    state = root / "state"
    for path in (repo, state):
        path.mkdir()
        subprocess.run(
            ["git", "init", "-q", str(path)],
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
        )
    (repo / ".agent-worktrees").mkdir()
    (repo / ".agent-worktrees" / "config.yaml").write_text(
        "stateless: true\nrequires_external_state_root: true\n",
        encoding="utf-8",
    )
    registry = Path.home() / ".agent-worktrees"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "projects.yaml").write_text(
        json.dumps(
            {
                "projects": {"caller": {"anchor": str(repo)}},
            }
        ),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps(
            {
                "repos": {
                    name: {
                        "class": "worktree",
                        "remote": f"https://github.com/example/{name}",
                        "windows": str(path),
                        "linux": str(path),
                        "macos": str(path),
                    }
                    for name, path in (("caller", repo), ("state", state))
                },
            }
        ),
        encoding="utf-8",
    )
    config = Path.home() / ".caller"
    config.mkdir()
    (config / "config.yaml").write_text(
        json.dumps(
            {
                "knowledge_repo": "state",
                "repos": {
                    "caller": {
                        "anchor": str(repo),
                        "worktree_root": str(root / "worktrees"),
                        "stateless": True,
                        "requires_external_state_root": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    machines = state / ".agent-worktrees"
    machines.mkdir()
    (machines / "machines.yaml").write_text(
        json.dumps(
            {
                "machines": {
                    "host": {
                        "ssh": {
                            "ready": True,
                            "environments": [
                                {"name": "linux", "alias": "host-a"},
                            ],
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return repo, machines / "machines.yaml"


@pytest.mark.timeout(300 if _functional_profile() else 150)
def test_real_native_writer_avoids_slow_shell_and_refreshes_external_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, payloads = _cell(tmp_path / "cell", monkeypatch, legacy=True)
    home = tmp_path / "output"
    home.mkdir()
    repo, machines = _configured_caller(tmp_path)
    assert not (Path.home() / ".agent-worktrees" / "payload-dir").exists()
    monkeypatch.setenv("AGENT_SSH_NO_SELFPROVISION", "1")
    observed_calls: list[tuple[float, int | str]] = []
    owned = writer._run_owned_contributor

    def observed(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        try:
            result = cast(subprocess.CompletedProcess[str], owned(*args, **kwargs))
            observed_calls.append((round(time.monotonic() - started, 3), result.returncode))
            return result
        except Exception as error:
            observed_calls.append((round(time.monotonic() - started, 3), type(error).__name__))
            raise

    monkeypatch.setattr(writer, "_run_owned_contributor", observed)
    # A controlled slow shell reproduces the old route's deadline failure.
    shell_script = (
        payloads["agent-ssh"]
        / "scripts"
        / ("emit-mesh-pointer.ps1" if os.name == "nt" else "emit-mesh-pointer.sh")
    )
    slow_shell_seconds = writer._SUBPROCESS_TIMEOUT_S + 1
    shell_script.write_text(
        f"Start-Sleep -Seconds {slow_shell_seconds}\n"
        if os.name == "nt"
        else f"sleep {slow_shell_seconds}\n"
    )
    new_argv = writer._contributor_argv
    shell = (
        (shutil.which("pwsh") or shutil.which("powershell.exe"))
        if os.name == "nt"
        else shutil.which("bash")
    )
    old_argv = (
        [shell, "-NoProfile", "-File", str(shell_script)]
        if os.name == "nt"
        else [shell, str(shell_script)]
    )
    with monkeypatch.context() as old:
        old.setattr(
            writer,
            "_contributor_argv",
            lambda root, stem: old_argv if stem == "emit-mesh-pointer" else new_argv(root, stem),
        )
        assert writer.write_session_guidance(
            {"sessionId": "session-1", "cwd": str(repo)}, home=home
        )
        assert (
            "snapshot contributor failed or timed out"
            in (
                home
                / ".copilot/session-state/session-1/instructions/agent-ssh/session-guidance.instructions.md"
            ).read_text()
        )
        assert observed_calls[-1][1] == "TimeoutExpired", observed_calls
    _functional_writer(monkeypatch)
    samples = []
    captured = []
    for alias in ("host-a", "host-b"):
        started = time.monotonic()
        assert writer.write_session_guidance(
            {"sessionId": "session-1", "cwd": str(repo)},
            home=home,
        )
        samples.append(time.monotonic() - started)
        try:
            value = _snapshot(home)
        except StopIteration:
            pytest.fail(f"contributor outcomes: {observed_calls}; writer samples: {samples}")
        assert value["connectivity"] == value["effective_routes"] == "unobserved"
        assert value["topology"]["status"] == "available", (value["state_root"], samples)
        assert value["topology"]["origin"] == "external-state"
        assert value["state_root"] == "bound"
        assert value["aliases"][0]["alias"] == alias
        captured.append(value["captured_at"])
        machines.write_text(machines.read_text().replace("host-a", "host-b"))
    assert captured[0] != captured[1]
    assert writer._SUBPROCESS_TIMEOUT_S == 15
    old_python = _older_snapshot_slot()
    empty = run_caller_owned(
        [str(old_python), "-I", "-X", "utf8", "-m", "agent_ssh.session_snapshot"],
        cwd=repo,
        env=dict(os.environ),
        timeout=15,
        max_stdout_bytes=8192,
        max_stderr_bytes=8192,
    )
    assert empty.returncode == 0 and not empty.stdout.strip()
    old_samples, old_captured = [], []
    for _ in range(2):
        started = time.monotonic()
        assert writer.write_session_guidance(
            {"sessionId": "session-1", "cwd": str(repo)}, home=home
        )
        old_samples.append(round(time.monotonic() - started, 3))
        value = _snapshot(home)
        assert value["topology"]["status"] == "available"
        assert value["state_root"] == "bound"
        old_captured.append(value["captured_at"])
    assert old_captured[0] != old_captured[1]
    with capsys.disabled():
        print(
            json.dumps(
                {
                    "measurement": "new-payload-released-old-snapshot-module-lkg-runtime",
                    "n": 2,
                    "samples_seconds": old_samples,
                    "cache": "not-controlled",
                    "phases": ["fresh", "resumed"],
                    "topology": "available",
                    **_evidence_profile(),
                }
            )
        )
    from agent_ssh import session_snapshot

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    controls = load(_PLUGIN / "tests" / "test_session_snapshot.py", "snapshot_profile_controls")
    config_d = controls.fragment(profiles)
    before = {path: path.read_bytes() for path in profiles.rglob("*") if path.is_file()}
    shutil.rmtree(Path.home() / ".agent-worktrees" / "versions")
    unavailable = session_snapshot.capture(cwd=repo, config_d=config_d)
    assert unavailable["topology"]["status"] == unavailable["state_root"] == "unavailable"
    assert unavailable["profiles"]["validation"] == "non-executing-structure-and-source"
    assert unavailable["profiles"]["status"] != "not-inspected"
    assert before == {path: path.read_bytes() for path in profiles.rglob("*") if path.is_file()}
    # A recorded payload marker is not a readiness requirement for an already
    # completed, inventory-qualified legacy runtime.
    (Path.home() / ".agent-worktrees" / "payload-dir").write_text("relative-peer")
    manifest = payloads["agent-worktrees"] / "plugin.json"
    manifest.write_text(json.dumps({"name": "foreign-peer"}), encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1", "cwd": str(repo)}, home=home)
    assert _snapshot(home)["topology"]["status"] == "refused"
    shutil.rmtree(payloads["agent-worktrees"])
    assert writer.write_session_guidance({"sessionId": "session-1", "cwd": str(repo)}, home=home)
    assert _snapshot(home)["topology"]["status"] == "unavailable"
    with capsys.disabled():
        print(
            json.dumps(
                {
                    "measurement": "canonical-legacy-source-writer",
                    "n": 2,
                    "samples_seconds": samples,
                    "cache": "not-controlled",
                    "phases": ["fresh", "resumed"],
                    "external_state": "available",
                    "composed_two_second_gate": "unqualified",
                    **_evidence_profile(),
                }
            )
        )


@pytest.mark.timeout(300 if _functional_profile() else 150)
@pytest.mark.parametrize("nested", [False, True])
def test_explicit_native_owner_and_foreign_context_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], nested: bool,
) -> None:
    from agent_ssh import _worktrees

    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "AGENT_HOME"):
        monkeypatch.setenv(name, str(home))
    contexts, payloads = _cell(tmp_path / "cell", monkeypatch, nested=nested)
    command, environment = launcher.runtime_command(
        payloads["agent-ssh"],
        "agent-ssh",
        dict(os.environ),
    )
    assert Path(command[0]).is_relative_to(contexts["agent-ssh"].parent / "versions")
    assert environment["COPILOT_EXTENSIONS_CONTEXT"] == str(contexts["agent-ssh"])
    active = _worktrees.validate_context()
    assert active is not None
    repo, machines = _configured_caller(tmp_path)
    from agent_procutil.owned_process import run_caller_owned

    argv, selected = launcher.worktrees_command(payloads["agent-ssh"], active)
    prepare = (
        "import sys\nfrom pathlib import Path\n"
        "from agent_worktrees import registry_paths,project_state\n"
        "root=registry_paths.registry_root()\n"
        "assert root==Path(sys.argv[1])\n"
        "for name in ('projects.yaml','repos.yaml'):\n"
        " (root/name).write_bytes((Path.home()/'.agent-worktrees'/name).read_bytes())\n"
        "state=project_state.ensure_project_state('caller')\n"
        "(state/'config.yaml').write_bytes((Path.home()/'.caller/config.yaml').read_bytes())\n"
        "print('fixture-bound')\n"
    )
    prepared = run_caller_owned(
        [*argv[:-1], "-c", prepare, str(contexts["agent-worktrees"].parent)],
        cwd=repo,
        env=selected,
        timeout=15,
        max_stdout_bytes=1024,
        max_stderr_bytes=4096,
    )
    assert prepared.returncode == 0, prepared.stderr
    assert prepared.stdout.strip() == "fixture-bound"
    # Only canonical cell-local state may answer the selected peer. Leaving
    # duplicate legacy data could conceal a wrong-owner fallback.
    shutil.rmtree(home / ".agent-worktrees")
    shutil.rmtree(home / ".caller")

    def native_state_root(
        cwd: Path, own: Mapping[str, object] | None,
    ) -> tuple[Path | None, str]:
        result = run_caller_owned(
            [
                *command[:-2], "-c",
                _optional_functional_prelude() + "import json,sys\n"
                "from pathlib import Path\n"
                "from agent_ssh import _worktrees\n"
                "assert Path(sys.prefix)==Path(sys.argv[1])\n"
                "try:\n"
                " path,status=_worktrees.state_root(Path.cwd(),json.load(sys.stdin))\n"
                "except _worktrees.ContextRefused:\n"
                " import traceback; traceback.print_exc()\n"
                " raise SystemExit(126)\n"
                "print(json.dumps([str(path) if path else None,status]))\n",
                str(Path(command[0]).parent.parent),
            ],
            cwd=cwd,
            env=environment,
            input_text=json.dumps(own),
            timeout=60 if _functional_profile() else 15,
            max_stdout_bytes=8192,
            max_stderr_bytes=8192,
        )
        if result.returncode == 126:
            raise _worktrees.ContextRefused(
                f"native optional state-root request refused: {result.stderr}"
            )
        assert result.returncode == 0, result.stderr
        path, status = cast(tuple[str | None, str], json.loads(result.stdout))
        return Path(path) if path else None, status

    samples = []
    for _ in range(2):
        started = time.monotonic()
        assert native_state_root(repo, active) == (machines.parent.parent, "bound")
        samples.append(round(time.monotonic() - started, 3))
    with capsys.disabled():
        print(
            json.dumps(
                {
                    "measurement": "canonical-namespaced-optional-state-root",
                    "n": 2,
                    "samples_seconds": samples,
                    "cache": "not-controlled",
                    "state_root": "bound",
                    "parent": "completed-ssh-runtime",
                    "outer_observer_seconds": 60 if _functional_profile() else 15,
                    "optional_peer_deadline_seconds": 30 if _functional_profile() else 10,
                    **_evidence_profile(),
                }
            )
        )
    for field in ("generation", "namespaceGeneration", "sourceFingerprint"):
        restricted = {**active, field: "changed"}
        with pytest.raises(_worktrees.ContextRefused):
            native_state_root(repo, restricted)
    slot = Path(argv[0]).parent.parent
    site = slot / (
        "Lib/site-packages"
        if os.name == "nt"
        else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    api = site / "agent_worktrees" / "state_root_request.py"
    supported = api.read_bytes()
    api.unlink()
    try:
        assert native_state_root(repo, active) == (None, "unavailable")
    finally:
        api.write_bytes(supported)
    shutil.rmtree(contexts["agent-worktrees"].parent / "versions")
    with pytest.raises(_worktrees.ContextRefused):
        native_state_root(repo, active)
    contexts["agent-worktrees"].unlink()
    with pytest.raises(_worktrees.ContextRefused):
        native_state_root(tmp_path, active)
    shutil.rmtree(contexts["agent-worktrees"].parent)
    assert native_state_root(tmp_path, active) == (None, "unavailable")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(contexts["agent-worktrees"]))
    with pytest.raises((ValueError, RuntimeError)):
        launcher.runtime_command(payloads["agent-ssh"], "agent-ssh", dict(os.environ))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(contexts["agent-ssh"]))
    contexts["agent-ssh"].write_text("{}", encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError)):
        launcher.runtime_command(payloads["agent-ssh"], "agent-ssh", dict(os.environ))


@pytest.mark.timeout(150)
def test_native_optional_deadline_reaps_actual_adapter_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, payloads = _cell(tmp_path / "cell", monkeypatch, legacy=True)
    repo, _ = _configured_caller(tmp_path)
    _optional_deadline_controls(tmp_path, payloads, repo)


def test_optional_deadline_teardown_never_signals_a_reused_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_ssh import _worktrees

    scripts = tmp_path / "payload" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "snapshot_runtime.py").write_text("# disposable resolver\n", encoding="utf-8")
    cleanup = tmp_path / "cleanup"
    checks: dict[int, int] = {}
    phases = iter(("resolution", "execution"))

    def running(pid: int) -> bool:
        checks[pid] = checks.get(pid, 0) + 1
        # The owned child is gone; a later PID-only lookup sees its replacement.
        return checks[pid] > 1

    def expired(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        phase = next(phases)
        pid = 12345 if phase == "resolution" else 23456
        (cleanup / f"{phase}.pid").write_text(str(pid), encoding="utf-8")
        raise subprocess.TimeoutExpired(argv, cast(float, kwargs["timeout"]))

    monkeypatch.setattr(
        sys.modules[__name__], "load", lambda *_: SimpleNamespace(_pid_running=running)
    )
    monkeypatch.setattr(_worktrees, "run_caller_owned", expired)
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("PID-only teardown signalled a process"))
    results = _optional_deadline_controls(cleanup, {"agent-ssh": scripts.parent}, tmp_path)
    assert checks == {12345: 1, 23456: 1}
    assert all(result["descendant_reaped"] for result in results)


def _optional_deadline_controls(
    tmp_path: Path, payloads: Mapping[str, Path], repo: Path,
) -> list[DeadlineResult]:
    from unittest.mock import patch

    from agent_ssh import _worktrees

    tmp_path.mkdir(parents=True, exist_ok=True)
    resolver = payloads["agent-ssh"] / "scripts" / "snapshot_runtime.py"
    original = resolver.read_text(encoding="utf-8")
    adapter = payloads["agent-ssh"] / "scripts" / "snapshot_worktrees.py"
    controls = load(
        _PLUGIN / "tests" / "test_write_session_guidance.py", "snapshot_cleanup_controls"
    )
    results: list[DeadlineResult] = []
    run_owned = _worktrees.run_caller_owned
    expirations: list[float | None] = []

    def observed(
        argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
        max_stdout_bytes: int, max_stderr_bytes: int, input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert timeout == 10
        try:
            return run_owned(
                argv, cwd=cwd, env=env, timeout=timeout, max_stdout_bytes=max_stdout_bytes,
                max_stderr_bytes=max_stderr_bytes,
                **({"input_text": input_text} if input_text is not None else {}),
            )
        except subprocess.TimeoutExpired as exc:
            expirations.append(exc.timeout)
            raise

    for phase in ("resolution", "execution"):
        pid_file = tmp_path / f"{phase}.pid"
        blocked = (
            "import os,subprocess,sys,time\nfrom pathlib import Path\n"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
            "creationflags=0x08000000 if os.name=='nt' else 0)\n"
            f"Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        resolver.write_text(original, encoding="utf-8")
        if phase == "resolution":
            resolver.write_text(
                original
                + "\ndef worktrees_command(*args):\n"
                + "".join("    " + line + "\n" for line in blocked.splitlines()),
                encoding="utf-8",
            )
        else:
            adapter.write_text(blocked, encoding="utf-8")
        # Cleanup belongs to the caller-owned worker and enclosing test Job.
        # A PID from fixture output is observation, never termination authority.
        started = time.monotonic()
        with patch.object(_worktrees, "run_caller_owned", observed):
            assert _worktrees.state_root(repo, None) == (None, "unavailable")
        elapsed = time.monotonic() - started
        assert elapsed < 13  # 10s plus owned cleanup, not a new deadline.
        assert pid_file.is_file()
        assert not controls._pid_running(int(pid_file.read_text()))
        assert expirations == [10] * (len(results) + 1)
        results.append(
            {
                "phase": phase, "seconds": round(elapsed, 3),
                "deadline_seconds": 10, "exception": "TimeoutExpired",
                "descendant_reaped": True,
            }
        )
    return results


@pytest.mark.skipif(
    not os.environ.get("AGENT_SSH_NATIVE_CALLER"),
    reason="requires an explicitly selected, configured native caller",
)
@pytest.mark.timeout(300 if _functional_profile() else 150)
def test_native_configured_external_state_source_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    caller = Path(os.environ["AGENT_SSH_NATIVE_CALLER"]).resolve(strict=True)
    assert caller.is_dir()
    _cell(tmp_path / "cell", monkeypatch, host_context=True, legacy=True)
    output = tmp_path / "output"
    output.mkdir()
    _functional_writer(monkeypatch)
    samples, captured = [], []
    for phase in ("fresh", "resumed"):
        started = time.monotonic()
        assert writer.write_session_guidance(
            {"sessionId": "session-1", "cwd": str(caller)}, home=output
        )
        samples.append(round(time.monotonic() - started, 3))
        value = _snapshot(output)
        assert value["topology"]["status"] == "available", (value["state_root"], samples)
        assert value["topology"]["origin"] == "external-state"
        assert value["state_root"] == "bound"
        assert value["connectivity"] == value["effective_routes"] == "unobserved"
        captured.append(value["captured_at"])
    assert captured[0] != captured[1]
    with capsys.disabled():
        print(
            json.dumps(
                {
                    "measurement": "native-configured-external-state-source-consumer",
                    "n": 2,
                    "samples_seconds": samples,
                    "phases": ["fresh", "resumed"],
                    "cache": "not-controlled",
                    "contributors": "actual",
                    "topology": "available",
                    "same_session_refreshed": True,
                    "contributor_deadline_seconds": 60 if _functional_profile() else 15,
                    "optional_peer_deadline_seconds": 30 if _functional_profile() else 10,
                    "composed_two_second_gate": "unqualified",
                    **_evidence_profile(),
                }
            )
        )
