from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
import os
import shlex
import shutil
import subprocess
import sys
import time
import platform as host_platform
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeAlias, TypedDict, cast

if TYPE_CHECKING:
    from typing_extensions import Unpack

import pytest
from agent_procutil import JobHandle, no_window_kwargs
import installation_context

from agent_machines import installation_repair as repair_api
from agent_machines import installation_repair_admission as admission_api
from agent_machines.installation_repair_admission import (
    RepairAdmissionError, admit_host, ordinary_environment,
)
from agent_machines.installation_repair_process import run_action
from installer_readiness.model import Invocation, Module, Platform, PluginInstallation


class _ReadOptions(TypedDict):
    readonly: bool
    timeout: float


class _RepairOptions(TypedDict, total=False):
    required: bool
    apply: bool
    confirm_restart: str


class Configure(Protocol):
    def __call__(
        self, *, restart: str = "none", classification: str = "required",
        dependencies: tuple[str, ...] = (),
    ) -> None: ...


RepairFixture: TypeAlias = tuple[Path, Path, Path, Configure, str]

pytestmark = pytest.mark.guard


@pytest.mark.parametrize("reparse", [False, True])
def test_payload_identity_refuses_parent_replacement_during_enumeration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reparse: bool) -> None:
    import stat
    from types import SimpleNamespace

    root = tmp_path / "payload"
    root.mkdir()
    (root / "entry.py").write_bytes(b"content")
    replaced = False
    original_lstat, original_iterdir = Path.lstat, Path.iterdir

    def entries(path: Path) -> Iterator[Path]:
        nonlocal replaced
        result = list(original_iterdir(path))
        if path == root:
            replaced = True
        return iter(result)

    def observed(path: Path) -> os.stat_result | SimpleNamespace:
        if path == root and replaced:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR if reparse else stat.S_IFLNK,
                st_file_attributes=0x400 if reparse else 0,
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "iterdir", entries)
    monkeypatch.setattr(Path, "lstat", observed)
    with pytest.raises(RepairAdmissionError, match="linked or reparse"):
        admission_api.payload_identity(root)


def test_payload_identity_preserves_content_paths_and_ignored_directories(tmp_path: Path) -> None:
    import hashlib

    root = tmp_path / "payload"
    (root / "scripts").mkdir(parents=True)
    (root / "plugin.json").write_bytes(b"manifest")
    script = root / "scripts" / "check.py"
    script.write_bytes(b"ready")
    expected = admission_api.digest([
        ("plugin.json", hashlib.sha256(b"manifest").hexdigest()),
        ("scripts/check.py", hashlib.sha256(b"ready").hexdigest()),
    ])
    assert admission_api.payload_identity(root) == expected
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "ignored.pyc").write_bytes(b"ignored")
    assert admission_api.payload_identity(root) == expected
    script.write_bytes(b"changed")
    assert admission_api.payload_identity(root) != expected


@pytest.mark.parametrize("kind", ["reparse-file", "reparse-directory", "nonregular", "oversized"])
def test_payload_identity_keeps_entry_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    import stat
    from types import SimpleNamespace

    root = tmp_path / "payload"
    root.mkdir()
    entry = root / "entry"
    if kind == "reparse-directory":
        entry.mkdir()
    else:
        entry.write_bytes(b"content")
    original = Path.lstat

    def observed(path: Path) -> os.stat_result | SimpleNamespace:
        info = original(path)
        if path != entry:
            return info
        return SimpleNamespace(
            st_mode=stat.S_IFIFO if kind == "nonregular" else info.st_mode,
            st_file_attributes=0x400 if kind.startswith("reparse") else 0,
            st_size=8 * 1024 * 1024 + 1 if kind == "oversized" else info.st_size,
        )

    monkeypatch.setattr(Path, "lstat", observed)
    with pytest.raises(RepairAdmissionError):
        admission_api.payload_identity(root)


@pytest.mark.parametrize("containerized,expected", [(True, "linux"), (False, "wsl")])
def test_installation_repair_platform_uses_userspace_not_container_host_kernel(
    monkeypatch: pytest.MonkeyPatch, containerized: bool, expected: str,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_platform, "release", lambda: "6.6-microsoft-standard-WSL2")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("container", raising=False)
    monkeypatch.setattr(Path, "is_file", lambda path: containerized)
    assert repair_api.current_platform().value == expected


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def repair_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RepairFixture:
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    if getattr(installation_context, "_is_wsl_guest")():
        monkeypatch.setenv("WSL_DISTRO_NAME", "fixture-wsl")
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    market = project / ".ai"
    payload = market / "agent-example"
    payload.mkdir(parents=True)
    write_json(market / ".claude-plugin" / "marketplace.json", {
        "name": "fixture",
        "plugins": [{"name": "agent-example", "source": "./agent-example"}],
    })
    write_json(project / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {
            "fixture": {"source": {"source": "directory", "path": "./.ai"}},
        },
        "enabledPlugins": {"agent-example@fixture": True},
    })
    write_json(payload / "plugin.json", {
        "name": "agent-example", "version": "1.0.0",
        "installerReadiness": "installer-readiness.json",
    })
    write_json(payload / "payload-invocation.json", {
        "schema": "copilot-extensions.payload-invocation", "version": 2,
        "command": "agent-example", "module": "agent_example",
        "legacyRuntimeRoot": ".agent-example", "installationContext": "required",
        "noSelfProvisionEnv": "AGENT_EXAMPLE_NO_SELFPROVISION",
        "payloadRootEnv": "AGENT_EXAMPLE_PAYLOAD_ROOT", "purpose": "Fixture runtime",
    })
    write_json(payload / "readiness-isolation.json", {
        "schema": "copilot-extensions.readiness-isolation", "version": 1,
        "plugin": "agent-example", "module": "agent_example",
    })
    scripts = payload / "scripts"
    scripts.mkdir()
    # Actual native owner actions: readiness may read but never create its state.
    (scripts / "action.ps1").write_text(
        "param([string]$Action, [string]$Module)\n"
        "$state = Join-Path $env:HOME ($Module.Replace('/', '-') + '.ready')\n"
        "if ($Action -eq 'install') {\n"
        "  if ($env:AGENT_EXAMPLE_NO_SELFPROVISION) { exit 8 }\n"
        "  [IO.File]::WriteAllText($state, 'ready'); exit 0\n"
        "}\n"
        "if ($env:AGENT_EXAMPLE_NO_SELFPROVISION -ne '1') { exit 9 }\n"
        "$value = if (Test-Path -LiteralPath $state) { 'ready' } else { 'not-ready' }\n"
        "@{schema='copilot-extensions.module-readiness'; version=1; "
        "module=$Module; state=$value; detail='fixture-private-detail'} "
        "| ConvertTo-Json -Compress\n",
        encoding="utf-8",
    )
    (scripts / "action.sh").write_text(
        '#!/usr/bin/env bash\nset -eu\n'
        'state="$HOME/${2//\\//-}.ready"\n'
        'if [ "$1" = install ]; then\n'
        '  [ -z "${AGENT_EXAMPLE_NO_SELFPROVISION:-}" ] || exit 8\n'
        '  printf ready > "$state"; exit 0\nfi\n'
        '[ "${AGENT_EXAMPLE_NO_SELFPROVISION:-}" = 1 ] || exit 9\n'
        'value=not-ready; [ ! -f "$state" ] || value=ready\n'
        'printf \'{"schema":"copilot-extensions.module-readiness","version":1,'
        '"module":"%s","state":"%s","detail":"fixture-private-detail"}\\n\' "$2" "$value"\n',
        encoding="utf-8",
    )

    def configure(
        *, restart: str = "none", classification: str = "required",
        dependencies: tuple[str, ...] = (),
    ) -> None:
        modules = []
        for name, deps in (("base", ()), ("child", dependencies)):
            local_id = "agent-example/" + name
            invocations = {}
            installers = {}
            for platform in ("windows", "linux", "wsl", "macos"):
                target = "scripts/action." + ("ps1" if platform == "windows" else "sh")
                invocations[platform] = {
                    "kind": "payload-script", "path": target,
                    "arguments": ["probe", local_id],
                }
                installers[platform] = {
                    "kind": "payload-script", "path": target,
                    "arguments": ["install", local_id],
                }
            modules.append({
                "id": local_id, "platforms": list(invocations),
                "classification": classification if name == "base" else "required",
                "installer": installers, "readiness": {
                    "schema": "copilot-extensions.module-readiness", "version": 1,
                    "configurationEmpty": "satisfied", "invocations": invocations,
                },
                "dependsOn": list(deps), "restart": restart if name == "base" else "none",
            })
        write_json(payload / "installer-readiness.json", {
            "schema": "copilot-extensions.installer-readiness", "version": 1,
            "owner": {"plugin": "agent-example"}, "state": "supported", "modules": modules,
        })

    configure(dependencies=("agent-example/base",))
    host = admit_host(project, home=home)
    assert not host.refused
    assert not host.report.findings
    identity = next(iter(host.bindings.values())).installation.provenance.marketplace_id
    return home, project, payload, configure, identity


def invoke(
    fixture: RepairFixture, *, apply: bool = False, digest: str | None = None,
    selection: Sequence[str] = ("child",),
) -> repair_api.RepairReport:
    home, project, _, _, identity = fixture
    return repair_api.repair(
        project, home=home,
        modules=[identity + "::agent-example/" + name for name in selection],
        apply=apply, expected_plan_digest=digest,
    )


@pytest.mark.parametrize("initial", [None, "stale"])
def test_explicit_refresh_runs_real_owner_for_missing_or_stale_dependency(
    repair_fixture: RepairFixture, initial: str | None,
) -> None:
    home, project, _, _, identity = repair_fixture
    state = home / "agent-example-base.ready"
    if initial is not None:
        state.write_text(initial, encoding="utf-8")
    selected = [identity + "::agent-example/base"]
    plan = repair_api.repair(project, home=home, modules=selected)
    assert not plan["apply"]
    assert (state.read_text(encoding="utf-8") if state.exists() else None) == initial
    result = repair_api.repair(
        project, home=home, modules=selected, apply=True, refresh=True,
        expected_plan_digest=plan["planDigest"],
    )
    assert result["status"] == "ready"
    assert result["outcomes"][0]["attempted"]
    assert state.read_text(encoding="utf-8") == "ready"
    assert not (home / "agent-example-child.ready").exists()
    journal = home / ".agent-machines" / "installation-repair" / "restarts.json"
    assert "inFlight" not in json.loads(journal.read_text())


def test_unconfirmed_installer_fences_later_repair(repair_fixture: RepairFixture) -> None:
    from agent_machines.installation_repair_restarts import RestartJournal

    home, project, _, _, identity = repair_fixture
    selected = identity + "::agent-example/base"
    plan = repair_api.repair(project, home=home, modules=[selected])
    journal = RestartJournal(home)
    with journal.locked():
        journal.begin_action(selected, plan["planDigest"])
    with pytest.raises(RepairAdmissionError, match="unconfirmed installer"):
        repair_api.repair(
            project, home=home, modules=[selected], apply=True,
            expected_plan_digest=plan["planDigest"],
        )
    assert not (home / "agent-example-base.ready").exists()
    assert json.loads(journal.path.read_text())["inFlight"]["module"] == selected


def test_cleanup_confirmation_recovers_without_installing_or_bypassing_live_owner(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_machines.__main__ import main
    from agent_machines.installation_repair_restarts import RestartJournal

    home, project, _, _, identity = repair_fixture
    selected = identity + "::agent-example/base"
    plan = repair_api.repair(project, home=home, modules=[selected])
    journal = RestartJournal(home)
    with journal.locked():
        journal.begin_action(selected, plan["planDigest"])
        pending = journal.action_fence()["pendingDigest"]
        assert isinstance(pending, str)
        with pytest.raises(RepairAdmissionError, match="already active"):
            repair_api.repair(project, home=home, confirm_cleanup=pending)
    inspection = repair_api.repair(project, home=home)
    assert inspection["status"] == "cleanup-required"
    assert inspection["actionFence"]["pendingDigest"] == pending
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert main([
        "installation-repair", "--project-root", str(project), "--confirm-cleanup", pending,
    ]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cleanup-confirmed"
    assert not (home / "agent-example-base.ready").exists()
    fresh = repair_api.repair(project, home=home, modules=[selected])
    completed = repair_api.repair(
        project, home=home, modules=[selected], apply=True,
        expected_plan_digest=fresh["planDigest"],
    )
    assert completed["status"] == "ready"


def test_cleanup_confirmation_is_generation_bound_and_keeps_restart_obligations(
    tmp_path: Path,
) -> None:
    from agent_machines.installation_repair_restarts import RestartJournal

    journal = RestartJournal(tmp_path)
    with journal.locked():
        journal.require("fixture::example/restart", "session", "a" * 64)
        restart = journal.pending_digest
        journal.begin_action("fixture::example/runtime", "b" * 64)
        first = journal.action_fence()["pendingDigest"]
        assert isinstance(first, str)
        journal.confirm_action_cleanup(first)
        journal.begin_action("fixture::example/runtime", "b" * 64)
        second = journal.action_fence()["pendingDigest"]
        assert isinstance(second, str) and second != first
        with pytest.raises(RepairAdmissionError, match="fence changed"):
            journal.confirm_action_cleanup(first)
        assert journal.action_fence()["pendingDigest"] == second
        journal.confirm_action_cleanup(second)
        assert journal.pending_digest == restart
        assert journal.action_fence()["pending"] is None


@pytest.mark.parametrize("phase", ["begin", "finish"])
@pytest.mark.parametrize("signal_first", [False, True])
def test_fence_persistence_finishes_before_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, signal_first: bool,
) -> None:
    import signal
    from agent_machines.installation_repair_restarts import RestartJournal

    journal = RestartJournal(tmp_path)
    original = RestartJournal._save
    with journal.locked():
        if phase == "finish":
            journal.begin_action("fixture::example/runtime", "a" * 64)

        def interrupted(instance: RestartJournal) -> None:
            if signal_first:
                signal.raise_signal(signal.SIGINT)
            original(instance)
            if not signal_first:
                signal.raise_signal(signal.SIGINT)

        with monkeypatch.context() as patch:
            patch.setattr(RestartJournal, "_save", interrupted)
            with pytest.raises(KeyboardInterrupt):
                if phase == "begin":
                    journal.begin_action("fixture::example/runtime", "a" * 64)
                else:
                    journal.finish_action()
        persisted = json.loads(journal.path.read_text())
        assert ("inFlight" in persisted) == (phase == "begin")
        assert (journal._inflight is not None) == (phase == "begin")
        journal.finish_action()
    with RestartJournal(tmp_path).locked():
        pass


@pytest.mark.parametrize("phase", ["begin", "finish"])
def test_fence_write_failure_restores_in_memory_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    import signal
    from agent_machines.installation_repair_restarts import RestartJournal

    journal = RestartJournal(tmp_path)
    with journal.locked():
        if phase == "finish":
            journal.begin_action("fixture::example/runtime", "a" * 64)
        previous = journal._inflight

        def failed(instance: RestartJournal) -> None:
            signal.raise_signal(signal.SIGINT)
            raise OSError("synthetic persistence failure")

        with monkeypatch.context() as patch:
            patch.setattr(RestartJournal, "_save", failed)
            with pytest.raises(OSError, match="persistence failure"):
                if phase == "begin":
                    journal.begin_action("fixture::example/runtime", "a" * 64)
                else:
                    journal.finish_action()
        assert journal._inflight == previous
        journal.finish_action()


@pytest.mark.parametrize("initial", [None, "stale"])
def test_ssh_maintenance_consumer_converges_through_real_repair_owner(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], initial: str | None,
) -> None:
    """Keep source selection, CLI handler, owner CLI and native actions real."""
    import argparse

    home, project, payload, _, _ = repair_fixture
    source = Path(__file__).resolve().parents[2] / "agent-ssh" / "src"
    monkeypatch.syspath_prepend(str(source))
    from agent_ssh import driver_dependencies

    module = payload / "transports" / "example" / "module.yaml"
    module.parent.mkdir(parents=True)
    module.write_text(
        "module: example\nruntimeDependencies: [agent-example/base]\n",
        encoding="utf-8",
    )
    composer = payload / "transports" / "topology" / "module.yaml"
    composer.parent.mkdir(parents=True)
    composer.write_text("module: topology\ncomposesOutboundDrivers: true\n", encoding="utf-8")
    machines = project / "machines.yaml"
    machines.write_text(
        "machines:\n  worker:\n    ssh:\n"
        "      driver: {plugin: agent-example, module: topology}\n"
        "      outbound: [{plugin: agent-example, module: example}]\n",
        encoding="utf-8",
    )
    write_json(home / ".copilot" / "config.json", {"trustedFolders": [str(project)]})
    subprocess.run(
        ["git", "-C", str(project), "init", "--quiet"], check=True,
        **no_window_kwargs(),
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    state = home / "agent-example-base.ready"
    if initial is not None:
        state.write_text(initial, encoding="utf-8")
    # This fixture supplies the selected completed executor, not an installer
    # substitute: all requests enter its real CLI and admitted manifest actions.
    monkeypatch.setattr(
        driver_dependencies, "repair_command",
        lambda: ([sys.executable, "-I", "-B", "-m", "agent_machines"], dict(os.environ)),
    )
    preview = argparse.Namespace(project_root=project, machines=machines, apply=False, json=True)
    assert driver_dependencies.command(preview) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "planned"
    assert (state.read_text(encoding="utf-8") if state.exists() else None) == initial
    preview.apply = True
    assert driver_dependencies.command(preview) == 0, capsys.readouterr().out
    assert json.loads(capsys.readouterr().out)["state"] == "applied"
    assert state.read_text(encoding="utf-8") == "ready"
    assert not (home / "agent-example-child.ready").exists()


def test_refresh_restart_chain_resumes_through_the_existing_nonrefresh_owner(
    repair_fixture: RepairFixture,
) -> None:
    home, project, _, configure, identity = repair_fixture
    configure(restart="session", dependencies=("agent-example/base",))
    selected = [identity + "::agent-example/child"]
    plan = repair_api.repair(project, home=home, modules=selected)
    first = repair_api.repair(
        project, home=home, modules=selected, apply=True, refresh=True,
        expected_plan_digest=plan["planDigest"],
    )
    assert first["status"] == "incomplete"
    assert (home / "agent-example-base.ready").exists()
    assert not (home / "agent-example-child.ready").exists()
    repair_api.repair(
        project, home=home, confirm_restart=cast(str, first["restarts"]["pendingDigest"]),
    )
    continued = repair_api.repair(
        project, home=home, modules=selected, apply=True,
        expected_plan_digest=plan["planDigest"],
    )
    assert continued["status"] == "ready"
    assert continued["outcomes"][0]["attempted"] is False
    assert (home / "agent-example-child.ready").exists()
    assert not continued["restarts"]["pending"]


def use_installer_runtime(payload: Path) -> None:
    (payload / "payload-invocation.json").unlink()
    manifest_path = payload / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["installerRuntime"] = "installer-runtime.json"
    write_json(manifest_path, manifest)
    write_json(payload / "installer-runtime.json", {
        "schema": "copilot-extensions.installer-runtime", "version": 1,
        "runtimeRoot": ".agent-example",
        "noSelfProvisionEnv": "AGENT_EXAMPLE_NO_SELFPROVISION",
    })


def test_installer_runtime_optional_owner_preserves_required_census(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    home, project, payload, _, _ = repair_fixture
    add_repair_peer(repair_fixture, "agent-peer")
    use_installer_runtime(payload)
    path = payload / "installer-readiness.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for module in data["modules"]:
        module["classification"] = "optional"
    write_json(path, data)
    monkeypatch.setattr(repair_api, "_invoke", _ready_read)
    plan = repair_api.repair(project, home=home, required=True)
    assert plan["requiredSatisfied"]
    assert all("::agent-peer/" in row["module"] for row in plan["outcomes"])
    plan = invoke(repair_fixture)
    assert all(row["observedBefore"]["state"] == "ready" for row in plan["outcomes"])
    assert all("::agent-example/" in row["module"] for row in plan["outcomes"])
    assert not list(home.glob("*.ready"))


def test_readiness_probe_names_selected_project_outside_payload(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    home, project, _, _, _ = repair_fixture
    calls = []

    def capture(
        argv: Sequence[str], *, cwd: Path, environment: Mapping[str, str], **_: object,
    ) -> repair_api.ActionResult:
        from agent_machines.installation_repair_process import ActionResult

        calls.append((cwd, environment))
        return ActionResult("exited", 0, json.dumps({
            "schema": "copilot-extensions.module-readiness", "version": 1,
            "module": argv[-1], "state": "ready",
        }).encode())

    monkeypatch.setenv("COPILOT_PROJECT_DIR", str(home))
    monkeypatch.setattr(repair_api, "run_action", capture)
    plan = repair_api.repair(project, home=home, required=True)
    assert plan["requiredSatisfied"]
    assert calls
    for cwd, environment in calls:
        assert Path(cwd) == project.resolve()
        assert Path(environment["COPILOT_PROJECT_DIR"]) == project.resolve()


def test_plan_digest_binds_the_selected_project(repair_fixture: RepairFixture, tmp_path: Path) -> None:
    home, project, _, _, _ = repair_fixture
    other = tmp_path / "other"
    write_json(other / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {
            "fixture": {"source": {"source": "directory", "path": str(project / ".ai")}},
        },
        "enabledPlugins": {"agent-example@fixture": True},
    })
    first = repair_api.repair(project, home=home, required=True)
    second = repair_api.repair(other, home=home, required=True)
    assert first["planDigest"] != second["planDigest"]
    with pytest.raises(repair_api.RepairAdmissionError):
        repair_api.repair(
            other, home=home, required=True, apply=True,
            expected_plan_digest=first["planDigest"],
        )


@pytest.mark.parametrize("change", [
    {"schema": "unknown"}, {"version": True}, {"version": 2},
    {"runtimeRoot": "../escape"}, {"noSelfProvisionEnv": "invalid-name"},
    {"command": "invented"}, {"noSelfProvisionEnv": None},
])
def test_installer_runtime_invalid_contract_refuses_before_probes(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    home, project, payload, _, _ = repair_fixture
    use_installer_runtime(payload)
    path = payload / "installer-runtime.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(change)
    write_json(path, data)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("unadmitted probe"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)
    assert not list(home.glob("*.ready"))


@pytest.mark.parametrize("reference", [None, "", "../outside.json", "/outside.json",
                                       "C:outside.json", "sub\\owner.json", "\0invalid", "missing.json"])
def test_installer_runtime_invalid_reference_refuses_before_probes(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, reference: str,
) -> None:
    home, project, payload, _, _ = repair_fixture
    use_installer_runtime(payload)
    path = payload / "plugin.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["installerRuntime"] = reference
    write_json(path, data)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("unadmitted probe"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)


@pytest.mark.parametrize("reparse", [False, True])
def test_installer_runtime_refuses_linked_declaration_ancestor(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, reparse: bool,
) -> None:
    import stat
    from types import SimpleNamespace

    home, project, payload, _, _ = repair_fixture
    use_installer_runtime(payload)
    nested = payload / "metadata"
    nested.mkdir()
    (payload / "installer-runtime.json").rename(nested / "installer-runtime.json")
    path = payload / "plugin.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["installerRuntime"] = "metadata/installer-runtime.json"
    write_json(path, data)
    original = Path.lstat

    def lstat(path: Path) -> os.stat_result | SimpleNamespace:
        info = original(path)
        if path == nested:
            return SimpleNamespace(
                st_mode=info.st_mode if reparse else stat.S_IFLNK,
                st_file_attributes=0x400 if reparse else 0,
            )
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("linked probe"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True, readiness_only=True)


def test_installer_runtime_dual_protocol_refuses_before_probes(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    home, project, payload, _, _ = repair_fixture
    invocation = (payload / "payload-invocation.json").read_bytes()
    use_installer_runtime(payload)
    (payload / "payload-invocation.json").write_bytes(invocation)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("ambiguous probe"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)


@pytest.mark.parametrize("readiness_only", [False, True])
@pytest.mark.parametrize("hash_excluded", [False, True])
def test_installer_runtime_changes_invalidate_plan(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, readiness_only: bool, hash_excluded: bool,
) -> None:
    home, project, payload, _, _ = repair_fixture
    use_installer_runtime(payload)
    path = payload / "installer-runtime.json"
    if hash_excluded:
        excluded = payload / "__pycache__"
        excluded.mkdir()
        path = path.rename(excluded / path.name)
        manifest_path = payload / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["installerRuntime"] = "__pycache__/installer-runtime.json"
        write_json(manifest_path, manifest)
    monkeypatch.setattr(repair_api, "_invoke", _ready_read)
    plan = repair_api.repair(project, home=home, required=True, readiness_only=readiness_only)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["noSelfProvisionEnv"] = "AGENT_EXAMPLE_OTHER_NO_SELFPROVISION"
    write_json(path, data)
    if readiness_only:
        changed = repair_api.repair(project, home=home, required=True, readiness_only=True)
        assert changed["planDigest"] != plan["planDigest"]
        return
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("changed-plan probe"))
    with pytest.raises(RepairAdmissionError, match="inputs changed"):
        repair_api.repair(
            project, home=home, required=True, apply=True,
            expected_plan_digest=plan["planDigest"],
        )


@pytest.mark.parametrize("readiness_only", [False, True])
def test_installer_runtime_claim_without_readiness_is_not_skipped(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, readiness_only: bool,
) -> None:
    home, project, payload, _, _ = repair_fixture
    peer = add_repair_peer(repair_fixture, "agent-peer", shared_root=True)
    use_installer_runtime(payload)
    path = payload / "plugin.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("installerReadiness")
    write_json(path, data)
    host = admit_host(project, home=home, readiness_only=readiness_only)
    owner = next(binding for binding in host.bindings.values()
                 if binding.installation.payload_root == peer)
    assert owner.refusal == "ordinary-legacy-writer-ambiguous"
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("duplicate-writer probe"))
    if readiness_only:
        result = repair_api.repair(project, home=home, required=True, readiness_only=True)
        assert not result["requiredSatisfied"]
        return
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)


@pytest.mark.parametrize("mode", ["migration", "unready-core"])
def test_installer_runtime_preserves_mode_refusal(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    home, _, payload, _, _ = repair_fixture
    use_installer_runtime(payload)
    original = installation_context.probe_legacy_entrypoint

    def probe(**kwargs: object) -> dict[str, object]:
        result = original(**kwargs)
        result.update(
            actualMode="namespaced" if mode == "unready-core" else "legacy",
            desiredMode="namespaced", status="migration-required", allowMutation=True,
        )
        return result

    monkeypatch.setattr(installation_context, "probe_legacy_entrypoint", probe)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("unadmitted mode"))
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert not any(row["attempted"] for row in result["outcomes"])
    assert not list(home.glob("*.ready"))


def _ready_read(
    module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
    readonly: bool, timeout: float,
) -> repair_api.ActionResult:
    from agent_machines.installation_repair_process import ActionResult

    assert readonly
    return ActionResult("exited", 0, json.dumps({
        "schema": "copilot-extensions.module-readiness", "version": 1,
        "module": module.module_id, "state": "ready",
    }).encode())


def test_readiness_only_never_walks_payload_or_qualifies_installers(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    home, project, _, _, _ = repair_fixture
    monkeypatch.setattr(admission_api, "payload_identity", lambda *a: pytest.fail("payload walk"))
    monkeypatch.setattr(repair_api, "_invoke", _ready_read)
    original = repair_api._admit_invocation
    actions = []

    def qualify(invocation: Invocation, platform: Platform) -> tuple[list[str], Path, str, str]:
        actions.append(invocation.arguments[0])
        return original(invocation, platform)

    monkeypatch.setattr(repair_api, "_admit_invocation", qualify)
    result = repair_api.repair(project, home=home, required=True, readiness_only=True)
    assert result["requiredSatisfied"]
    assert actions and set(actions) == {"probe"}
    assert not any(row["attempted"] for row in result["outcomes"])
    owner = next(iter(admit_host(project, home=home, readiness_only=True).bindings.values()))
    assert "payloadDigest" not in owner.evidence()
    assert "readinessDeclarationDigest" in owner.evidence()


@pytest.mark.parametrize("linked", ["declaration", "action", "directory"])
@pytest.mark.parametrize("reparse", [False, True])
def test_readiness_only_refuses_original_linked_paths_before_resolution(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, linked: str, reparse: bool,
) -> None:
    import stat
    from types import SimpleNamespace

    home, project, payload, _, _ = repair_fixture
    mirror = payload / "plain"
    mirror.mkdir()
    if linked == "declaration":
        source = payload / "installer-readiness.json"
        destination = mirror / source.name
        shutil.copyfile(source, destination)
    elif linked == "action":
        source = payload / "scripts" / ("action.ps1" if os.name == "nt" else "action.sh")
        destination = mirror / source.name
        shutil.copyfile(source, destination)
    else:
        source = payload / "scripts"
        destination = mirror / "scripts"
        shutil.copytree(source, destination)
    original_lstat, original_resolve = Path.lstat, Path.resolve

    def lstat(path: Path) -> os.stat_result | SimpleNamespace:
        if path == source:
            return SimpleNamespace(
                st_mode=original_lstat(path).st_mode if reparse else stat.S_IFLNK,
                st_file_attributes=0x400 if reparse else 0,
                st_reparse_tag=0,
            )
        return original_lstat(path)

    def resolve(path: Path, strict: bool = False) -> Path:
        if path == source:
            return destination
        if linked == "directory" and path.is_relative_to(source):
            return destination / path.relative_to(source)
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("linked probe executed"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True, readiness_only=True)


def test_readiness_only_skips_capabilities_but_retains_declared_runtime_claims(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, payload, _, _ = repair_fixture
    capability = payload.parent / "tool-only"
    write_json(capability / "plugin.json", {
        "name": "tool-only", "version": "1.0.0", "runtimeScope": "none",
    })
    catalog = payload.parent / ".claude-plugin" / "marketplace.json"
    data = json.loads(catalog.read_text())
    data["plugins"].append({"name": "tool-only", "source": "./tool-only"})
    write_json(catalog, data)
    settings = project / ".github" / "copilot" / "settings.json"
    data = json.loads(settings.read_text())
    data["enabledPlugins"]["tool-only@fixture"] = True
    write_json(settings, data)
    original = installation_context.resolve_payload_source

    def resolve(**kwargs: Any) -> dict[str, object]:
        if kwargs["plugin_id"] == "tool-only":
            assert (capability / "payload-invocation.json").exists(), "non-application qualified"
        return original(**kwargs)

    monkeypatch.setattr(installation_context, "resolve_payload_source", resolve)
    monkeypatch.setattr(repair_api, "_invoke", _ready_read)
    assert repair_api.repair(project, home=home, required=True, readiness_only=True)["requiredSatisfied"]
    shutil.copyfile(payload / "payload-invocation.json", capability / "payload-invocation.json")
    result = repair_api.repair(project, home=home, required=True, readiness_only=True)
    assert not result["requiredSatisfied"], "a second declared runtime claimant was omitted"
    assert all(row["observedBefore"]["state"] == "unknown" for row in result["outcomes"])


def test_readiness_only_incomplete_enabled_inventory_still_refuses(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    home, project, _, _, _ = repair_fixture
    settings = project / ".github" / "copilot" / "settings.json"
    data = json.loads(settings.read_text())
    data["enabledPlugins"]["missing-provider@fixture"] = True
    write_json(settings, data)
    monkeypatch.setattr(repair_api, "_invoke", lambda *a, **k: pytest.fail("incomplete inventory probe"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True, readiness_only=True)


@pytest.mark.parametrize("dependency", [False, True])
def test_readiness_only_qualifies_only_owners_in_the_required_closure(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, dependency: bool,
) -> None:
    home, project, payload, _, _ = repair_fixture
    optional = payload.parent / "optional-addon"
    shutil.copytree(payload, optional)
    (optional / "payload-invocation.json").unlink()
    for name in ("plugin.json", "installer-readiness.json"):
        data = json.loads((optional / name).read_text().replace("agent-example", "optional-addon"))
        for module in data.get("modules", []):
            module["classification"] = "optional"
        write_json(optional / name, data)
    catalog = payload.parent / ".claude-plugin" / "marketplace.json"
    data = json.loads(catalog.read_text())
    data["plugins"].append({"name": "optional-addon", "source": "./optional-addon"})
    write_json(catalog, data)
    settings = project / ".github" / "copilot" / "settings.json"
    data = json.loads(settings.read_text())
    data["enabledPlugins"]["optional-addon@fixture"] = True
    write_json(settings, data)
    if dependency:
        declaration = payload / "installer-readiness.json"
        data = json.loads(declaration.read_text())
        data["modules"][1]["dependsOn"].append("optional-addon/base")
        write_json(declaration, data)
    invoked = []

    def observe(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform,
        **kwargs: Unpack[_ReadOptions],
    ) -> repair_api.ActionResult:
        invoked.append(module.module_id)
        return _ready_read(module, owner, platform, **kwargs)

    monkeypatch.setattr(repair_api, "_invoke", observe)
    result = repair_api.repair(project, home=home, required=True, readiness_only=True)
    assert result["requiredSatisfied"] is (not dependency)
    assert all(name.startswith("agent-example/") for name in invoked)
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)


@pytest.mark.parametrize("empty", [False, True])
def test_readiness_only_digest_cannot_authorize_apply(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, empty: bool) -> None:
    home, project, _, _, _ = repair_fixture
    if empty:
        settings = project / ".github" / "copilot" / "settings.json"
        data = json.loads(settings.read_text())
        data["enabledPlugins"]["agent-example@fixture"] = False
        write_json(settings, data)
    monkeypatch.setattr(repair_api, "_invoke", _ready_read)
    observed = repair_api.repair(project, home=home, required=True, readiness_only=True)
    monkeypatch.setattr(repair_api, "_observe", lambda *a: pytest.fail("apply reached observation"))
    with pytest.raises(RepairAdmissionError, match="plan inputs changed"):
        repair_api.repair(
            project, home=home, required=True, apply=True,
            expected_plan_digest=observed["planDigest"],
        )


@pytest.mark.parametrize("changed", ["readiness", "declaration", "documentation"])
def test_readiness_only_revalidates_its_execution_and_declaration_scope(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    home, project, payload, _, _ = repair_fixture

    def observe(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform,
        **kwargs: Unpack[_ReadOptions],
    ) -> repair_api.ActionResult:
        if changed == "readiness":
            path = module.readiness[platform].target
            path.write_text(path.read_text() + "\n# changed\n", encoding="utf-8")
        elif changed == "declaration":
            path = payload / "installer-readiness.json"
            declaration = json.loads(path.read_text())
            declaration["modules"][0]["readiness"]["configurationEmpty"] = "unsatisfied"
            write_json(path, declaration)
        else:
            (payload / "README.md").write_text("unrelated documentation", encoding="utf-8")
        return _ready_read(module, owner, platform, **kwargs)

    monkeypatch.setattr(repair_api, "_invoke", observe)
    result = repair_api.repair(project, home=home, required=True, readiness_only=True)
    assert result["requiredSatisfied"] is (changed == "documentation")
    assert result["selectionRefusal"] == (
        None if changed == "documentation" else "required-inventory-changed"
    )
    assert not any(row["attempted"] for row in result["outcomes"])


@pytest.mark.parametrize("options", [
    {"required": True, "apply": True}, {"required": False},
    {"required": True, "confirm_restart": "unselected"},
])
def test_readiness_only_refuses_effectful_or_unrequired_scope_before_state(monkeypatch: pytest.MonkeyPatch, options: _RepairOptions) -> None:
    monkeypatch.setattr(repair_api, "RestartJournal", lambda *a: pytest.fail("state accessed"))
    with pytest.raises(RepairAdmissionError, match="read-only required selection"):
        repair_api.repair(Path("unused"), readiness_only=True, **options)


@pytest.mark.parametrize("changed", ("missing", "reparse"))
def test_readonly_invocation_refuses_changed_project_context_before_execution(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    import stat
    from types import SimpleNamespace

    home, project, _, _, _ = repair_fixture
    platform = repair_api.current_platform()
    host = admit_host(project, home=home, readiness_only=True)
    selected = repair_api._closure(host, repair_api._required_modules(host), platform)
    _inputs, owners = repair_api._binding_inputs(host, selected, platform)
    module = selected[0]
    original = Path.lstat

    def lstat(path: Path) -> os.stat_result | SimpleNamespace:
        if path == project:
            if changed == "missing":
                raise FileNotFoundError("project context disappeared")
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(repair_api, "run_action", lambda *a, **k: pytest.fail("changed context executed"))
    result = repair_api._invoke(
        module, owners[module.owner.owner_id], platform, readonly=True, timeout=1,
    )
    assert result.status == "invocation-refused"


@pytest.mark.parametrize("contract", ["missing", "unknown", "changed"])
def test_readiness_refuses_unqualified_payload_before_execution_without_blocking_installer(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, contract: str,
) -> None:
    home, project, payload, _, _ = repair_fixture
    platform = repair_api.current_platform()
    host = admit_host(project, home=home)
    selected = repair_api._closure(host, repair_api._required_modules(host), platform)
    _inputs, owners = repair_api._binding_inputs(host, selected, platform)
    module = selected[0]
    declaration = payload / "readiness-isolation.json"
    if contract == "missing":
        declaration.unlink()
    else:
        value = json.loads(declaration.read_text())
        value["version" if contract == "unknown" else "newOptionalField"] = 2
        write_json(declaration, value)
    calls = []

    def run(argv: Sequence[str], *, readonly: bool, **kwargs: object) -> repair_api.ActionResult:
        assert readonly is False
        calls.append(argv)
        return repair_api.ActionResult("exited", 0)

    monkeypatch.setattr(repair_api, "run_action", run)
    observation = repair_api._observe(module, owners[module.owner.owner_id], platform, 1)
    assert observation.state == "unknown"
    assert observation.reason == (
        "readiness-invocation-refused" if contract == "changed"
        else "readiness-isolation-unqualified"
    )
    assert not calls
    assert repair_api._invoke(
        module, owners[module.owner.owner_id], platform, readonly=False, timeout=1,
    ).status == "exited"
    assert len(calls) == 1


@pytest.mark.parametrize("qualified_refusal", [True, False])
def test_runtime_contract_refusal_stays_unknown_with_owning_update_recovery(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, qualified_refusal: bool,
) -> None:
    from configuration_context.readiness import REFUSAL

    home, project, _, _, _ = repair_fixture
    platform = repair_api.current_platform()
    host = admit_host(project, home=home, readiness_only=True)
    selected = repair_api._closure(host, repair_api._required_modules(host), platform)
    _inputs, owners = repair_api._binding_inputs(host, selected, platform)
    module = selected[0]
    output = json.dumps(REFUSAL).encode() if qualified_refusal else b"unrelated failure"
    monkeypatch.setattr(
        repair_api, "run_action",
        lambda *args, **kwargs: repair_api.ActionResult("exited", 126, output),
    )
    observed = repair_api._observe(module, owners[module.owner.owner_id], platform, 1)
    assert observed.state == "unknown"
    assert observed.reason == (
        "readiness-isolation-unqualified" if qualified_refusal else "readiness-invalid-output"
    )
    assert observed.evidence().get("recovery") == (
        "update-owning-installation" if qualified_refusal else None
    )


def test_readiness_project_context_does_not_change_installer_working_directory(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, payload, _, _ = repair_fixture
    platform = repair_api.current_platform()
    host = admit_host(project, home=home)
    selected = repair_api._closure(host, repair_api._required_modules(host), platform)
    _inputs, owners = repair_api._binding_inputs(host, selected, platform)
    module = selected[0]

    def run(
        argv: Sequence[str], *, cwd: Path, readonly: bool, **kwargs: object,
    ) -> repair_api.ActionResult:
        assert cwd == payload and readonly is False
        assert repair_api.PROBE_ENV not in cast(Mapping[str, str], kwargs["environment"])
        return repair_api.ActionResult("exited", 0)

    monkeypatch.setattr(repair_api, "run_action", run)
    assert repair_api._invoke(
        module, owners[module.owner.owner_id], platform, readonly=False, timeout=1,
    ).status == "exited"


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.parametrize("relative,absolute", (("", True), (".", True), ("tools", True), (".", False)))
def test_readonly_environment_excludes_checkout_git_before_actual_index_gate(
    repair_fixture: RepairFixture, relative: str, absolute: bool,
) -> None:
    from dataclasses import replace

    home, project, _, _, _ = repair_fixture
    subprocess.run(["git", "init", "-q", str(project)], check=True, **no_window_kwargs())
    shell = shutil.which("pwsh") or shutil.which("powershell") if os.name == "nt" else shutil.which("bash")
    if shell is None:
        pytest.skip("native gate interpreter is unavailable")
    local = project / relative if relative else project
    local.mkdir(exist_ok=True)
    marker = project / "checkout-git-executed"
    shadow = local / ("git.cmd" if os.name == "nt" else "git")
    shadow.write_text(
        f'@echo shadow>"{marker}"\r\n@exit /b 99\r\n' if os.name == "nt" else
        f'#!/bin/sh\nprintf shadow > "{marker.as_posix()}"\nexit 99\n',
        encoding="utf-8",
    )
    shadow.chmod(0o755)
    owner = next(iter(admit_host(project, home=home, readiness_only=True).bindings.values()))
    source = dict(owner.environment)
    source["PATH"] = relative + (os.pathsep + source["PATH"] if absolute else "")
    environment = repair_api._environment(replace(owner, environment=source), readonly=True)
    assert all(Path(entry).is_absolute() for entry in environment["PATH"].split(os.pathsep))
    if not absolute:
        assert environment["PATH"] == str(Path(os.devnull).absolute())
    assert environment["NoDefaultCurrentDirectoryInExePath"] == "1"
    index = Path(__file__).resolve().parents[3] / "plugins/agent-index"
    staged = home.parent / "index-payload"
    shutil.copytree(index, staged, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
    scripts = staged / "scripts"
    selector = scripts / "_bootstrap_python"
    selector.mkdir(exist_ok=True)
    (selector / "select.ps1").write_text(
        "'" + sys.executable.replace("'", "''") + "'\n", encoding="utf-8",
    )
    (selector / "select.sh").write_text(
        "#!/bin/sh\nprintf '%s\\n' " + shlex.quote(sys.executable) + "\n",
        encoding="utf-8",
    )
    command = (
        [shell, "-NoProfile", "-File", str(scripts / "runtime-gate.ps1")] if os.name == "nt"
        else [shell, str(scripts / "runtime-gate.sh")]
    )
    result = subprocess.run(
        [*command, "installer-readiness"], cwd=project, env=environment,
        capture_output=True, text=True, timeout=20, **no_window_kwargs(),
    )
    # A prepared Windows gate needs no PATH tools for an unconfigured project.
    ready = absolute or os.name == "nt"
    assert result.returncode == (0 if ready else 1), result.stdout + result.stderr
    if ready:
        assert json.loads(result.stdout)["state"] == "configuration-empty"
    assert not marker.exists()


@pytest.mark.timeout(30)
@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.skipif(os.name != "nt", reason="native Windows executable discovery")
@pytest.mark.parametrize("relative", ("", ".", "tools"))
def test_readiness_host_discovery_excludes_checkout_interpreter(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, relative: str,
) -> None:
    from installer_readiness.model import Invocation, Platform

    _, project, payload, _, _ = repair_fixture
    script = payload / "host-probe.ps1"
    script.write_text("'installed-host'\n", encoding="utf-8")
    local = project / relative if relative else project
    local.mkdir(exist_ok=True)
    for name in ("pwsh.exe", "powershell.exe"):
        (local / name).write_bytes(b"not an admitted interpreter")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", relative + os.pathsep + os.environ["PATH"])
    argv = repair_api._argv(Invocation("payload-script", script, ()), Platform.WINDOWS)
    assert Path(argv[0]).is_absolute()
    assert Path(argv[0]).parent != local
    result = run_action(
        argv, cwd=project, environment=os.environ, timeout=10, readonly=True,
    )
    assert result.status == "exited" and result.exit_code == 0
    assert result.stdout.strip() == b"installed-host"


@pytest.mark.timeout(30)
@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.parametrize("readonly", (False, True))
def test_readonly_environment_excludes_relative_bash_startup(repair_fixture: RepairFixture, readonly: bool) -> None:
    from dataclasses import replace
    from .test_invoke_payload_runtime_lock import _bash

    bash = _bash()
    if bash is None:
        pytest.skip("Bash is unavailable")
    home, project, payload, _, _ = repair_fixture
    startup = project / "checkout-startup.sh"
    startup.write_text("printf sourced > checkout-startup-ran\n", encoding="utf-8")
    script = payload / "readiness.sh"
    script.write_text("printf '{\"state\":\"ready\"}\\n'\n", encoding="utf-8")
    owner = next(iter(admit_host(project, home=home, readiness_only=True).bindings.values()))
    source = dict(owner.environment, BASH_ENV="./checkout-startup.sh")
    environment = repair_api._environment(replace(owner, environment=source), readonly=readonly)
    result = run_action(
        [bash, script.as_posix()], cwd=project, environment=environment,
        timeout=10, readonly=readonly,
    )
    assert result.status == "exited" and result.exit_code == 0
    assert json.loads(result.stdout)["state"] == "ready"
    assert (project / "checkout-startup-ran").exists() is (not readonly)
    assert ("BASH_ENV" in environment) is (not readonly)
    assert source["BASH_ENV"] == "./checkout-startup.sh"


@pytest.mark.timeout(30)
@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.contract("agent_machines.caller_owned_required_readiness")
@pytest.mark.parametrize("generic", [False, True])
def test_readiness_only_actual_caller_observes_without_constructing_an_install_plan(repair_fixture: RepairFixture, generic: bool) -> None:
    from agent_procutil.owned_process import run_caller_owned

    home, project, payload, _, _ = repair_fixture
    windows = payload / "scripts" / "action.ps1"
    windows.write_text(windows.read_text().replace(
        "$state =",
        "if (-not [string]::Equals((Get-Location).ProviderPath, $env:REPAIR_EXPECTED_PROJECT, "
        "[StringComparison]::OrdinalIgnoreCase)) {\n"
        "  @{schema='copilot-extensions.module-readiness'; version=1; module=$Module; "
        "state='failed'; detail='wrong project context'} | ConvertTo-Json -Compress\n"
        "  exit 1\n}\n$state =",
        1,
    ), encoding="utf-8")
    posix = payload / "scripts" / "action.sh"
    posix.write_text(posix.read_text().replace(
        'state="$HOME/',
        'if [ "$PWD" != "$REPAIR_EXPECTED_PROJECT" ]; then\n'
        '  printf \'{"schema":"copilot-extensions.module-readiness","version":1,'
        '"module":"%s","state":"failed","detail":"wrong project context"}\\n\' "$2"\n'
        '  exit 1\nfi\nstate="$HOME/',
        1,
    ), encoding="utf-8")
    plugin = "service-example" if generic else "agent-example"
    if generic:
        payload = payload.rename(payload.with_name(plugin))
        for path in (
            payload / "plugin.json", payload / "payload-invocation.json",
            payload / "installer-readiness.json", payload / "readiness-isolation.json",
            payload.parent / ".claude-plugin" / "marketplace.json",
            project / ".github" / "copilot" / "settings.json",
        ):
            path.write_text(path.read_text().replace("agent-example", plugin), encoding="utf-8")
        invocation = payload / "payload-invocation.json"
        data = json.loads(invocation.read_text())
        data["version"] = 1
        data["runtimeRoot"] = data.pop("legacyRuntimeRoot")
        data.pop("installationContext")
        write_json(invocation, data)
        declaration = payload / "installer-readiness.json"
        data = json.loads(declaration.read_text())
        for module in data["modules"]:
            for action in module["readiness"]["invocations"].values():
                action.pop("path")
                action.update(kind="payload-command", command=plugin)
        write_json(declaration, data)
        (payload / "bin").mkdir()
        (payload / "bin" / (plugin + ".ps1")).write_text(
            '& (Join-Path $PSScriptRoot "..\\scripts\\action.ps1") @args\nexit $LASTEXITCODE\n',
            encoding="utf-8",
        )
        command = payload / "bin" / plugin
        command.write_text(
            '#!/usr/bin/env bash\nexec bash "$(dirname "$0")/../scripts/action.sh" "$@"\n',
            encoding="utf-8",
        )
        command.chmod(0o755)
    for name in ("base", "child"):
        (home / f"{plugin}-{name}.ready").write_text("ready")
    with (payload / "unrelated.bin").open("wb") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    environment = ordinary_environment(os.environ, home=home, payload=payload)
    environment["REPAIR_EXPECTED_PROJECT"] = str(project)
    result = run_caller_owned(
        [sys.executable, "-m", "agent_machines", "installation-repair",
         "--project-root", str(project), "--required", "--caller-owned-readiness"],
        cwd=home, env=environment,
        timeout=15, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["requiredSatisfied"] and observed["callerOwnedReadiness"], observed
    assert not observed["apply"] and not any(row["attempted"] for row in observed["outcomes"])
    assert not (home / ("." + plugin)).exists()


@pytest.mark.timeout(75)
@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.contract("agent_machines.caller_owned_required_readiness_budget")
def test_readiness_only_roster_respects_the_original_caller_budget(repair_fixture: RepairFixture) -> None:
    from agent_procutil.owned_budget import OwnedExecutionBudget
    from agent_procutil.owned_process import run_caller_owned

    home, project, payload, _, _ = repair_fixture
    names = ["agent-example", *(f"agent-example-{index}" for index in range(1, 12))]
    for name in names[1:]:
        target = payload.with_name(name)
        shutil.copytree(payload, target)
        for path in target.glob("*.json"):
            path.write_text(path.read_text().replace("agent-example", name), encoding="utf-8")
    for name in names:
        target = payload.with_name(name)
        declaration = target / "installer-readiness.json"
        data = json.loads(declaration.read_text())
        data["modules"] = data["modules"][:1]
        write_json(declaration, data)
        (home / (name + "-base.ready")).write_text("ready")
    capabilities = [f"capability-{index}" for index in range(128)]
    for name in capabilities:
        write_json(payload.with_name(name) / "plugin.json", {
            "name": name, "version": "1.0.0", "runtimeScope": "none",
        })
    catalog = payload.parent / ".claude-plugin" / "marketplace.json"
    data = json.loads(catalog.read_text())
    data["plugins"] = [{"name": name, "source": "./" + name} for name in [*names, *capabilities]]
    write_json(catalog, data)
    settings = project / ".github" / "copilot" / "settings.json"
    data = json.loads(settings.read_text())
    data["enabledPlugins"] = {name + "@fixture": True for name in [*names, *capabilities]}
    write_json(settings, data)
    started = time.monotonic()
    result = run_caller_owned(
        [sys.executable, "-m", "agent_machines", "installation-repair",
         "--project-root", str(project), "--required", "--caller-owned-readiness"],
        cwd=project, env=ordinary_environment(os.environ, home=home, payload=payload),
        timeout=55, max_stdout_bytes=65536, max_stderr_bytes=65536,
        budget=OwnedExecutionBudget.from_timeout(60, cleanup_reserve=5),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["requiredSatisfied"] and len(observed["outcomes"]) == len(names)
    assert time.monotonic() - started < 60
    assert not observed["apply"] and not any(row["attempted"] for row in observed["outcomes"])


def test_installation_repair_discovery_and_plan_never_install(repair_fixture: RepairFixture) -> None:
    home, project, _, _, _ = repair_fixture
    discovery = repair_api.repair(project, home=home)
    assert discovery["status"] == "discovered"
    assert discovery["outcomes"] == []
    plan = invoke(repair_fixture)
    assert plan["status"] == "observed"
    assert [row["observedBefore"]["state"] for row in plan["outcomes"]] == [
        "not-ready", "not-ready",
    ]
    assert not list(home.glob("*.ready"))
    assert not (home / ".agent-example").exists()
    assert "fixture-private-detail" not in json.dumps(plan)


@pytest.mark.parametrize("dependency", [True, False])
def test_installation_repair_required_selects_only_required_closure(repair_fixture: RepairFixture, dependency: bool) -> None:
    home, project, _, configure, identity = repair_fixture
    configure(classification="optional", dependencies=("agent-example/base",) if dependency else ())
    result = repair_api.repair(project, home=home, required=True)
    assert result["projectRoot"] == str(project.resolve())
    assert result["requiredSelection"] is True
    expected = ["child"] if not dependency else ["base", "child"]
    assert result["selected"] == [identity + "::agent-example/" + name for name in expected]
    assert result["status"] == "observed" and not result["requiredSatisfied"]
    assert not list(home.glob("*.ready"))


@pytest.mark.parametrize("invalid", ["settings", "missing-payload", "missing-contract"])
def test_installation_repair_required_refuses_incomplete_census_before_probes(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, invalid: str,
) -> None:
    home, project, payload, _, _ = repair_fixture
    settings_path = project / ".github" / "copilot" / "settings.json"
    if invalid == "settings":
        settings_path.write_text("{", encoding="utf-8")
    elif invalid == "missing-payload":
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings["enabledPlugins"]["absent@fixture"] = True
        write_json(settings_path, settings)
    else:
        manifest_path = payload / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.pop("installerReadiness")
        manifest["runtimeScope"] = "machine-gated"
        write_json(manifest_path, manifest)
    monkeypatch.setattr(repair_api, "_observe", lambda *args: pytest.fail("probe before census"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)
    assert not list(home.glob("*.ready"))


def test_installation_repair_required_empty_set_is_qualified_observation(repair_fixture: RepairFixture) -> None:
    home, project, payload, _, _ = repair_fixture
    manifest_path = payload / "installer-readiness.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for module in manifest["modules"]:
        module["classification"] = "optional"
    write_json(manifest_path, manifest)
    result = repair_api.repair(project, home=home, required=True)
    assert result["status"] == "observed" and result["requiredSatisfied"]
    assert result["selected"] == [] and not list(home.glob("*.ready"))


def test_installation_repair_required_keeps_unsupported_requirement(repair_fixture: RepairFixture) -> None:
    home, project, payload, _, _ = repair_fixture
    manifest_path = payload / "installer-readiness.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    platform = repair_api.current_platform().value
    for module in manifest["modules"]:
        module["platforms"].remove(platform)
        module["installer"].pop(platform)
        module["readiness"]["invocations"].pop(platform)
    write_json(manifest_path, manifest)
    result = repair_api.repair(project, home=home, required=True)
    assert result["selected"] and not result["requiredSatisfied"]
    assert all(row["observedBefore"]["state"] == "unsupported" for row in result["outcomes"])
    assert not list(home.glob("*.ready"))


def test_installation_repair_required_rejects_mixed_selection(repair_fixture: RepairFixture) -> None:
    home, project, _, _, identity = repair_fixture
    with pytest.raises(RepairAdmissionError, match="selection"):
        repair_api.repair(
            project, home=home, required=True, modules=[identity + "::agent-example/child"],
        )
    with pytest.raises(RepairAdmissionError, match="restart confirmation"):
        repair_api.repair(project, home=home, required=True, confirm_restart="unused")


def test_installation_repair_required_rejects_changed_selection_before_apply(repair_fixture: RepairFixture) -> None:
    home, project, _, configure, _ = repair_fixture
    configure(classification="optional")
    preview = repair_api.repair(project, home=home, required=True)
    configure(classification="required")
    with pytest.raises(RepairAdmissionError, match="inputs changed"):
        repair_api.repair(
            project, home=home, required=True, apply=True,
            expected_plan_digest=preview["planDigest"],
        )
    assert not list(home.glob("*.ready"))


def add_repair_peer(fixture: RepairFixture, name: str, *, shared_root: bool = False) -> Path:
    _, project, payload, _, _ = fixture
    peer = payload.parent / name
    shutil.copytree(payload, peer)
    for relative in ("plugin.json", "payload-invocation.json", "installer-readiness.json"):
        path = peer / relative
        value = json.loads(path.read_text(encoding="utf-8").replace("agent-example", name))
        if relative == "payload-invocation.json" and shared_root:
            value["legacyRuntimeRoot"] = ".agent-example"
        write_json(path, value)
    catalog = payload.parent / ".claude-plugin" / "marketplace.json"
    value = json.loads(catalog.read_text(encoding="utf-8"))
    value["plugins"].append({"name": name, "source": "./" + name})
    write_json(catalog, value)
    settings = project / ".github" / "copilot" / "settings.json"
    value = json.loads(settings.read_text(encoding="utf-8"))
    value["enabledPlugins"][name + "@fixture"] = True
    write_json(settings, value)
    return peer


def test_installation_repair_required_refuses_collisions_before_independent_probe(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, _, _, _ = repair_fixture
    add_repair_peer(repair_fixture, "agent-peer", shared_root=True)
    add_repair_peer(repair_fixture, "agent-independent")
    host = admit_host(project, home=home)
    assert not host.refused and len(host.bindings) == 3
    assert sum(owner.refusal is not None for owner in host.bindings.values()) == 2
    monkeypatch.setattr(repair_api, "_observe", lambda *args: pytest.fail("probe before refusal"))
    with pytest.raises(RepairAdmissionError, match="complete enabled-owner inventory"):
        repair_api.repair(project, home=home, required=True)
    assert not list(home.glob("*.ready"))


@pytest.mark.parametrize("apply,transition,stage", [
    (False, "missing-contract", "initial"),
    (True, "missing-contract", "initial"),
    (True, "missing-contract", "initial-ready"),
    (True, "new-required", "initial"),
    (True, "missing-contract", "post-install"),
])
def test_installation_repair_required_revalidates_complete_selection_after_probe(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, apply: bool, transition: str, stage: str,
) -> None:
    home, project, _, _, _ = repair_fixture
    peer = add_repair_peer(repair_fixture, "agent-peer")
    manifest_path = peer / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if transition == "missing-contract":
        manifest.pop("installerReadiness")
        write_json(manifest_path, manifest)
    else:
        declaration = peer / "installer-readiness.json"
        value = json.loads(declaration.read_text(encoding="utf-8"))
        for module in value["modules"]:
            module["classification"] = "optional"
        write_json(declaration, value)
    initially_ready = not apply or stage == "initial-ready"
    if initially_ready:
        for name in ("base", "child"):
            (home / ("agent-example-" + name + ".ready")).write_text("ready", encoding="utf-8")
    preview = repair_api.repair(project, home=home, required=True)
    assert preview["requiredSatisfied"] is initially_ready
    original_invoke = repair_api._invoke
    changed = False

    def invoke_then_change(
        *args: Unpack[tuple[Module, repair_api.OwnerBinding, Platform]],
        **kwargs: Unpack[_ReadOptions],
    ) -> repair_api.ActionResult:
        nonlocal changed
        result = original_invoke(*args, **kwargs)
        if kwargs["readonly"] and not changed and (
            stage.startswith("initial") or (home / "agent-example-base.ready").is_file()
        ):
            changed = True
            if transition == "missing-contract":
                manifest["runtimeScope"] = "machine-gated"
                write_json(manifest_path, manifest)
            else:
                for module in value["modules"]:
                    module["classification"] = "required"
                write_json(declaration, value)
        return result

    monkeypatch.setattr(repair_api, "_invoke", invoke_then_change)
    result = repair_api.repair(
        project, home=home, required=True, apply=apply,
        expected_plan_digest=preview["planDigest"] if apply else None,
    )
    assert changed and not result["requiredSatisfied"]
    assert (home / "agent-example-child.ready").exists() is initially_ready
    assert sum(row["attempted"] for row in result["outcomes"]) == int(stage == "post-install")
    if not apply:
        assert result["selectionRefusal"] == "required-inventory-changed"
    if stage == "post-install":
        assert (home / "agent-example-base.ready").is_file()
    elif not initially_ready:
        assert not list(home.glob("*.ready"))


@pytest.mark.timeout(60 if os.name == "nt" else 30)
def test_installation_repair_native_apply_freshly_probes_dependencies(repair_fixture: RepairFixture) -> None:
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "ready"
    assert result["requiredSatisfied"]
    assert [row["attempted"] for row in result["outcomes"]] == [True, True]
    assert [cast(dict[str, str], row["observedAfter"])["state"] for row in result["outcomes"]] == ["ready", "ready"]
    again = invoke(repair_fixture, apply=True, digest=result["planDigest"])
    assert again["status"] == "ready"
    assert not any(row["attempted"] for row in again["outcomes"])


@pytest.mark.parametrize("initial_ready,prerequisite_makes_ready", [
    (True, False), (False, True), (True, True),
])
def test_installation_repair_refreshes_dependent_after_native_prerequisite(
    repair_fixture: RepairFixture, initial_ready: bool, prerequisite_makes_ready: bool,
) -> None:
    home, _, payload, _, _ = repair_fixture
    child_state = home / "agent-example-child.ready"
    if initial_ready:
        child_state.write_text("ready", encoding="utf-8")
    script = payload / "scripts" / "action.ps1"
    child_action = (
        "[IO.File]::WriteAllText($child, 'ready')"
        if prerequisite_makes_ready else
        "if (Test-Path -LiteralPath $child) { Remove-Item -LiteralPath $child }"
    )
    script.write_text(script.read_text(encoding="utf-8").replace(
        "  [IO.File]::WriteAllText($state, 'ready'); exit 0",
        "  if ($Module -eq 'agent-example/base') {\n"
        "    $child = Join-Path $env:HOME 'agent-example-child.ready'\n"
        f"    {child_action}\n"
        "  }\n"
        "  [IO.File]::WriteAllText($state, 'ready'); exit 0",
    ), encoding="utf-8")
    script = payload / "scripts" / "action.sh"
    child_action = (
        'printf ready > "$HOME/agent-example-child.ready"'
        if prerequisite_makes_ready else 'rm -f "$HOME/agent-example-child.ready"'
    )
    script.write_text(script.read_text(encoding="utf-8").replace(
        '  printf ready > "$state"; exit 0',
        '  if [ "$2" = agent-example/base ]; then\n'
        f"    {child_action}\n"
        "  fi\n"
        '  printf ready > "$state"; exit 0',
    ), encoding="utf-8")
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = result["outcomes"]
    assert result["status"] == "ready" and result["requiredSatisfied"]
    assert base["attempted"]
    assert child["observedBefore"]["state"] == ("ready" if initial_ready else "not-ready")
    assert child["attempted"] is not prerequisite_makes_ready
    assert cast(dict[str, str], child["observedAfter"])["state"] == "ready"
    assert child_state.read_text(encoding="utf-8") == "ready"


@pytest.mark.parametrize("stage", ["admission", "closure", "hashing", "readiness"])
@pytest.mark.parametrize("boundary", ["post-install", "dependent"])
@pytest.mark.timeout(60 if os.name == "nt" else 30)
def test_installation_repair_revalidation_cancellation_retains_completed_outcomes(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, stage: str, boundary: str,
) -> None:
    home, _, _, _, _ = repair_fixture
    target = {
        "admission": "admit_host", "closure": "_closure",
        "hashing": "_binding_inputs", "readiness": "_invoke",
    }[stage]
    original = getattr(repair_api, target)
    passed_post_install = False

    def interrupted(*args: object, **kwargs: object) -> object:
        nonlocal passed_post_install
        if (home / "agent-example-base.ready").exists() and (
            stage != "readiness" or (
                kwargs["readonly"] and cast(Module, args[0]).module_id == (
                    "agent-example/base" if boundary == "post-install" else "agent-example/child"
                )
            )
        ):
            if boundary == "dependent" and stage != "readiness" and not passed_post_install:
                passed_post_install = True
            else:
                raise KeyboardInterrupt
        return original(*args, **kwargs)

    monkeypatch.setattr(repair_api, target, interrupted)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = result["outcomes"]
    assert result["interrupted"] and result["status"] == "incomplete"
    assert not result["requiredSatisfied"]
    assert base["attempted"] and base["installer"] == {"status": "exited", "exitCode": 0}
    assert not child["attempted"] and child["installer"] is None
    assert child["observedBefore"]["state"] == "not-ready"
    cancelled = base if boundary == "post-install" else child
    assert cancelled["observedAfter"] == {
        "state": "unknown",
        "reason": "readiness-interrupted" if stage == "readiness"
        else "owner-revalidation-interrupted",
    }
    if boundary == "post-install":
        assert child["observedAfter"] is None
        assert child["blockedBy"] == [base["module"]]
    else:
        assert cast(dict[str, str], base["observedAfter"])["state"] == "ready"
    assert not (home / "agent-example-child.ready").exists()


@pytest.mark.parametrize("selection,changed_module", [
    (("base",), "base"), (("child",), "child"), (("child",), "base"),
])
@pytest.mark.timeout(60 if os.name == "nt" else 30)
def test_installation_repair_refuses_binding_changed_during_post_install_readiness(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, selection: tuple[str, ...], changed_module: str,
) -> None:
    home, _, payload, _, _ = repair_fixture
    original = repair_api._invoke
    final_module = "agent-example/" + changed_module

    def changing(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        result = original(module, owner, platform, readonly=readonly, timeout=timeout)
        if (
            readonly and module.module_id == final_module
            and (home / (module.module_id.replace("/", "-") + ".ready")).exists()
        ):
            manifest = payload / "plugin.json"
            value = json.loads(manifest.read_text(encoding="utf-8"))
            value["version"] = "1.0.1"
            write_json(manifest, value)
        return result

    monkeypatch.setattr(repair_api, "_invoke", changing)
    plan = invoke(repair_fixture, selection=selection)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"], selection=selection)
    assert result["status"] == "incomplete" and not result["requiredSatisfied"]
    assert not result["interrupted"]
    outcome = next(row for row in result["outcomes"] if row["module"].endswith(final_module))
    assert outcome["attempted"]
    assert outcome["installer"] == {"status": "exited", "exitCode": 0}
    assert outcome["observedAfter"] == {"state": "unknown", "reason": "owner-binding-changed"}
    assert (home / (final_module.replace("/", "-") + ".ready")).exists()
    if selection == ("child",) and changed_module == "base":
        child = result["outcomes"][-1]
        assert not child["attempted"] and child["installer"] is None
        assert child["blockedBy"] == [outcome["module"]]
        assert not (home / "agent-example-child.ready").exists()


def test_installation_repair_admits_manifest_declared_readiness_path(repair_fixture: RepairFixture) -> None:
    _, _, payload, configure, identity = repair_fixture
    configure(dependencies=())
    declaration = payload / "contracts" / "readiness.json"
    declaration.parent.mkdir()
    (payload / "installer-readiness.json").rename(declaration)
    manifest = payload / "plugin.json"
    value = json.loads(manifest.read_text(encoding="utf-8"))
    value["installerReadiness"] = "contracts/readiness.json"
    write_json(manifest, value)
    plan = invoke(repair_fixture)
    selected = identity + "::agent-example/child"
    assert [row["module"] for row in plan["outcomes"]] == [selected]
    assert all(row["observedBefore"]["state"] == "not-ready" for row in plan["outcomes"])
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "ready"
    assert [row["module"] for row in result["outcomes"]] == [selected]
    assert all(row["attempted"] for row in result["outcomes"])


@pytest.mark.parametrize("probe_ready", [False, True])
def test_installation_repair_refuses_binding_changed_during_refreshed_readiness(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, probe_ready: bool,
) -> None:
    home, _, payload, _, _ = repair_fixture
    original = repair_api._invoke

    def changing(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        refreshed = (
            readonly and module.module_id == "agent-example/child"
            and (home / "agent-example-base.ready").exists()
        )
        if refreshed and probe_ready:
            (home / "agent-example-child.ready").write_text("ready", encoding="utf-8")
        result = original(module, owner, platform, readonly=readonly, timeout=timeout)
        if refreshed:
            manifest = payload / "plugin.json"
            value = json.loads(manifest.read_text(encoding="utf-8"))
            value["version"] = "1.0.1"
            write_json(manifest, value)
        return result

    monkeypatch.setattr(repair_api, "_invoke", changing)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = result["outcomes"]
    assert result["status"] == "incomplete" and not result["requiredSatisfied"]
    assert base["attempted"] and cast(dict[str, str], base["observedAfter"])["state"] == "ready"
    assert not child["attempted"]
    assert child["installer"] == {"status": "refused", "reason": "owner-binding-changed"}
    assert cast(dict[str, str], child["observedAfter"])["state"] == ("ready" if probe_ready else "not-ready")
    assert (home / "agent-example-child.ready").exists() is probe_ready


@pytest.mark.skipif(os.name != "nt", reason="native Windows execution-policy contract")
def test_installation_repair_powershell_fallback_has_process_scoped_policy(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = repair_api.path_interpreter
    if not original("powershell"):
        pytest.skip("Windows PowerShell is unavailable")
    monkeypatch.setattr(
        repair_api, "path_interpreter", lambda name: None if name == "pwsh" else original(name),
    )
    monkeypatch.setenv("PSExecutionPolicyPreference", "Restricted")
    plan = invoke(repair_fixture)
    assert all(row["observedBefore"]["state"] == "not-ready" for row in plan["outcomes"])
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "ready"
    assert all(cast(dict[str, str], row["observedAfter"])["state"] == "ready" for row in result["outcomes"])


@pytest.mark.parametrize("failure", ["installer", "restart"])
def test_installation_repair_ready_middle_cannot_hide_transitive_blocker(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from agent_machines.installation_repair_process import ActionResult

    home, _, payload, _, _ = repair_fixture
    declaration = payload / "installer-readiness.json"
    value = json.loads(declaration.read_text(encoding="utf-8"))
    if failure == "restart":
        value["modules"][0]["restart"] = "session"
    leaf = json.loads(json.dumps(value["modules"][1]))
    leaf["id"] = "agent-example/leaf"
    leaf["dependsOn"] = ["agent-example/child"]
    for action in leaf["installer"].values():
        action["arguments"][-1] = leaf["id"]
    for action in leaf["readiness"]["invocations"].values():
        action["arguments"][-1] = leaf["id"]
    value["modules"].append(leaf)
    write_json(declaration, value)
    original = repair_api._invoke

    def invoke_owner(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        if readonly and module.module_id == "agent-example/child":
            return ActionResult("exited", 0, json.dumps({
                "schema": "copilot-extensions.module-readiness", "version": 1,
                "module": module.module_id, "state": "ready",
            }).encode())
        result = original(module, owner, platform, readonly=readonly, timeout=timeout)
        if failure == "installer" and not readonly and module.module_id == "agent-example/base":
            return ActionResult("exited", 7)
        return result

    monkeypatch.setattr(repair_api, "_invoke", invoke_owner)
    plan = invoke(repair_fixture, selection=("leaf",))
    result = invoke(
        repair_fixture, selection=("leaf",), apply=True, digest=plan["planDigest"],
    )
    base, middle, leaf_outcome = result["outcomes"]
    assert result["status"] == "incomplete"
    assert middle["observedBefore"]["state"] == "ready"
    assert middle["blockedBy"] == [base["module"]]
    assert leaf_outcome["blockedBy"] == [middle["module"]]
    assert not middle["attempted"] and not leaf_outcome["attempted"]
    assert not (home / "agent-example-leaf.ready").exists()


def test_installation_repair_stale_digest_refuses_before_execution(repair_fixture: RepairFixture) -> None:
    plan = invoke(repair_fixture)
    home, _, payload, _, _ = repair_fixture
    (payload / "scripts" / "action.ps1").write_text("# changed\n", encoding="utf-8")
    with pytest.raises(RepairAdmissionError, match="inputs changed"):
        invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert not list(home.glob("*.ready"))


@pytest.mark.parametrize("modules,digest", [((), None), (("child",), None), ((), "a" * 64)])
def test_installation_repair_apply_requires_explicit_bound_selection(repair_fixture: RepairFixture, modules: tuple[str, ...], digest: str | None) -> None:
    with pytest.raises(RepairAdmissionError, match="requires qualified modules"):
        invoke(repair_fixture, apply=True, digest=digest, selection=modules)


def test_installation_repair_restart_blocks_actual_dependents(repair_fixture: RepairFixture) -> None:
    _, _, _, configure, _ = repair_fixture
    configure(restart="session", dependencies=("agent-example/base",))
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    base, child = result["outcomes"]
    assert cast(dict[str, str], base["observedAfter"])["state"] == "ready"
    assert base["restartRequired"]
    assert not child["attempted"]
    assert child["blockedBy"] == [base["module"]]


@pytest.mark.parametrize("restart", ["shell", "session", "machine"])
@pytest.mark.timeout(60 if os.name == "nt" else 30)
def test_installation_repair_restart_survives_repeated_apply_until_exact_confirmation(
    repair_fixture: RepairFixture, restart: str,
) -> None:
    home, project, _, configure, _ = repair_fixture
    configure(restart=restart, dependencies=("agent-example/base",))
    plan = invoke(repair_fixture)
    first = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    again = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = again["outcomes"]
    assert again["status"] == "incomplete" and not again["requiredSatisfied"]
    assert first["restarts"] == again["restarts"]
    assert first["outcomes"][0]["attempted"] and base["restartRequired"]
    assert not base["attempted"] and not child["attempted"]
    assert child["blockedBy"] == [base["module"]]
    assert not (home / "agent-example-child.ready").exists()
    with pytest.raises(RepairAdmissionError, match="batch changed"):
        repair_api.repair(project, home=home, confirm_restart="0" * 64)
    observed = invoke(repair_fixture)
    assert observed["restarts"] == first["restarts"]
    confirmed = repair_api.repair(
        project, home=home, confirm_restart=first["restarts"]["pendingDigest"],
    )
    assert confirmed["status"] == "restart-confirmed"
    assert confirmed["confirmation"] == "operator-attestation"
    assert confirmed["restarts"]["pending"] == []
    final = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert final["status"] == "ready" and final["requiredSatisfied"]
    assert not final["outcomes"][0]["attempted"]
    assert final["outcomes"][1]["attempted"]


@pytest.mark.timeout(60 if os.name == "nt" else 30)
def test_installation_repair_accumulates_independent_restart_steps(repair_fixture: RepairFixture) -> None:
    _, _, payload, configure, identity = repair_fixture
    configure(restart="session", dependencies=())
    declaration = payload / "installer-readiness.json"
    value = json.loads(declaration.read_text(encoding="utf-8"))
    value["modules"][1]["restart"] = "machine"
    write_json(declaration, value)
    plan = invoke(repair_fixture, selection=("base", "child"))
    result = invoke(
        repair_fixture, selection=("base", "child"), apply=True, digest=plan["planDigest"],
    )
    assert result["status"] == "incomplete"
    assert all(row["attempted"] and row["restartRequired"] for row in result["outcomes"])
    pending = result["restarts"]["pending"]
    assert [(row["module"], row["restart"]) for row in pending] == [
        (identity + "::agent-example/base", "session"),
        (identity + "::agent-example/child", "machine"),
    ]
    again = invoke(
        repair_fixture, selection=("base", "child"), apply=True, digest=plan["planDigest"],
    )
    assert not any(row["attempted"] for row in again["outcomes"])
    assert again["restarts"] == result["restarts"]


def test_installation_repair_restart_is_recorded_before_interrupted_action(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, _, configure, _ = repair_fixture
    configure(restart="session", dependencies=("agent-example/base",))
    original = repair_api._invoke

    def interrupted(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        if not readonly:
            journal = repair_api.RestartJournal(home)
            journal.load()
            assert module.qualified_id in journal.pending
            raise KeyboardInterrupt
        return original(module, owner, platform, readonly=readonly, timeout=timeout)

    monkeypatch.setattr(repair_api, "_invoke", interrupted)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["interrupted"] and result["outcomes"][0]["restartRequired"]
    assert len(result["restarts"]["pending"]) == 1
    again = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert not any(row["attempted"] for row in again["outcomes"])
    assert again["restarts"] == result["restarts"]


def test_installation_repair_restart_publication_failure_prevents_installer(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, _, configure, _ = repair_fixture
    configure(restart="session", dependencies=("agent-example/base",))
    plan = invoke(repair_fixture)

    def fail_save(self: repair_api.RestartJournal) -> NoReturn:
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(repair_api.RestartJournal, "_save", fail_save)
    with pytest.raises(RepairAdmissionError, match="cannot be accessed or persisted"):
        invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert not list(home.glob("*.ready"))


def test_installation_repair_failed_installer_cannot_count_ready(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines.installation_repair_process import ActionResult

    original = repair_api._invoke

    def failed(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        result = original(module, owner, platform, readonly=readonly, timeout=timeout)
        return result if readonly else ActionResult("exited", 7)

    monkeypatch.setattr(repair_api, "_invoke", failed)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    base, child = result["outcomes"]
    assert cast(dict[str, str], base["observedAfter"])["state"] == "ready"
    assert cast(dict[str, str | int | None], base["installer"])["exitCode"] == 7
    assert not child["attempted"]
    assert child["blockedBy"] == [base["module"]]


def test_installation_repair_ordinary_environment_drops_inherited_core(tmp_path: Path) -> None:
    clean = ordinary_environment({
        "COPILOT_EXTENSIONS_CONTEXT": "foreign", "COPILOT_EXTENSIONS_ACTION": "repair",
        "AGENT_EXAMPLE_CELL_ROOT": "foreign", "COPILOT_PLUGIN_STAGED_FROM": "foreign",
        "COPILOT_EXTENSIONS_TEST_CONTAINED": "1", "PATH": "fixture-path",
    }, home=tmp_path, payload=tmp_path / "payload")
    assert clean == {
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "COPILOT_PLUGIN_ROOT": str(tmp_path / "payload"),
        "COPILOT_EXTENSIONS_TEST_CONTAINED": "1", "PATH": "fixture-path",
    }


def test_installation_repair_missing_readonly_protocol_never_runs(repair_fixture: RepairFixture) -> None:
    home, _, payload, _, _ = repair_fixture
    (payload / "payload-invocation.json").unlink()
    plan = invoke(repair_fixture)
    assert plan["outcomes"][0]["observedBefore"] == {
        "state": "unknown", "reason": "owner-readonly-protocol-not-declared",
    }
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    assert not any(row["attempted"] for row in result["outcomes"])
    assert not list(home.glob("*.ready"))


def test_installation_repair_migration_permission_is_not_repair_permission(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_probe = installation_context.probe_legacy_entrypoint

    def migration(**kwargs: object) -> dict[str, object]:
        result = real_probe(**kwargs)
        result.update(status="migration-required", desiredMode="namespaced", allowMutation=True)
        return result

    monkeypatch.setattr(installation_context, "probe_legacy_entrypoint", migration)
    plan = invoke(repair_fixture)
    assert plan["outcomes"][0]["observedBefore"]["reason"] == (
        "ordinary-owner-mutation-not-admitted"
    )
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert not any(row["attempted"] for row in result["outcomes"])


def test_installation_repair_changed_binding_after_probe_prevents_install(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_machines.installation_repair_process import ActionResult

    plan = invoke(repair_fixture)
    home, _, payload, _, _ = repair_fixture
    calls = []

    def changed(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        calls.append(readonly)
        assert readonly
        (payload / "plugin.json").write_text(
            (payload / "plugin.json").read_text(encoding="utf-8").replace("1.0.0", "1.0.1"),
            encoding="utf-8",
        )
        return ActionResult("exited", 0, json.dumps({
            "schema": "copilot-extensions.module-readiness", "version": 1,
            "module": module.module_id, "state": "not-ready",
        }).encode())

    monkeypatch.setattr(repair_api, "_invoke", changed)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert cast(dict[str, str | int | None], result["outcomes"][0]["installer"])["reason"] == "owner-binding-changed"
    assert not any(row["attempted"] for row in result["outcomes"])
    assert calls == [True, True]
    assert not list(home.glob("*.ready"))


def test_installation_repair_interruption_preserves_partial_outcomes(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines.installation_repair_process import ActionResult

    def interrupted(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        if not readonly:
            raise KeyboardInterrupt
        return ActionResult("exited", 0, json.dumps({
            "schema": "copilot-extensions.module-readiness", "version": 1,
            "module": module.module_id, "state": "not-ready",
        }).encode())

    monkeypatch.setattr(repair_api, "_invoke", interrupted)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["interrupted"]
    assert result["status"] == "incomplete"
    assert cast(dict[str, str | int | None], result["outcomes"][0]["installer"])["status"] == "interrupted"
    assert not result["outcomes"][1]["attempted"]


@pytest.mark.parametrize("output,state", [
    (b"not-json", "unknown"),
    (b'{"schema":"copilot-extensions.module-readiness","version":1,'
     b'"module":"foreign/runtime","state":"ready"}', "unknown"),
])
def test_installation_repair_invalid_probe_is_not_dependency_readiness(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, output: bytes, state: str,
) -> None:
    from agent_machines.installation_repair_process import ActionResult

    monkeypatch.setattr(
        repair_api, "_invoke",
        lambda *args, **kwargs: ActionResult("exited", 0, output),
    )
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = result["outcomes"]
    assert cast(dict[str, str], base["observedAfter"])["state"] == state
    assert child["blockedBy"] == [base["module"]]
    assert not child["attempted"]
    assert result["status"] == "incomplete"


def test_installation_repair_independent_branch_continues(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines.installation_repair_process import ActionResult

    _, _, _, configure, _ = repair_fixture
    configure(dependencies=())
    real_invoke = repair_api._invoke

    def fail_base(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        if module.module_id.endswith("/base"):
            if not readonly:
                return ActionResult("exited", 3)
            return ActionResult("exited", 0, json.dumps({
                "schema": "copilot-extensions.module-readiness", "version": 1,
                "module": module.module_id, "state": "not-ready",
            }).encode())
        return real_invoke(module, owner, platform, readonly=readonly, timeout=timeout)

    monkeypatch.setattr(repair_api, "_invoke", fail_base)
    plan = invoke(repair_fixture, selection=("base", "child"))
    result = invoke(
        repair_fixture, selection=("base", "child"), apply=True, digest=plan["planDigest"],
    )
    assert result["status"] == "incomplete"
    assert cast(dict[str, str], result["outcomes"][1]["observedAfter"])["state"] == "ready"
    assert result["outcomes"][1]["attempted"]


def test_installation_repair_distinct_sources_refuse_shared_legacy_writer(repair_fixture: RepairFixture) -> None:
    home, project, payload, _, _ = repair_fixture
    peer = project / ".peer"
    shutil.copytree(payload.parent, peer)
    manifest = peer / ".claude-plugin" / "marketplace.json"
    value = json.loads(manifest.read_text())
    value["name"] = "peer"
    write_json(manifest, value)
    settings = project / ".github" / "copilot" / "settings.json"
    value = json.loads(settings.read_text())
    value["extraKnownMarketplaces"]["peer"] = {
        "source": {"source": "directory", "path": "./.peer"},
    }
    value["enabledPlugins"]["agent-example@peer"] = True
    write_json(settings, value)
    host = admit_host(project, home=home)
    assert len(host.bindings) == 2
    assert len({owner.installation.provenance.source_fingerprint
                for owner in host.bindings.values()}) == 2
    assert all(owner.refusal == "ordinary-legacy-writer-ambiguous"
               for owner in host.bindings.values())
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    assert not any(row["attempted"] for row in result["outcomes"])
    assert not list(home.glob("*.ready"))


def _directory_alias(path: Path, target: Path) -> None:
    if os.name != "nt":
        path.symlink_to(target, target_is_directory=True)
        return
    command = f'"{os.environ["ComSpec"]}" /d /c mklink /J "{path}" "{target}"'
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("peer_mode", [
    "repairable", "no-readiness", "no-readiness-or-protocol", "no-protocol", "invalid-root",
    "aliased-roots", "aliased-ancestor", "mixed-scope-roots", "missing-provenance",
    "missing-enabled-payload",
])
def test_installation_repair_same_marketplace_plugins_refuse_shared_legacy_writer(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, peer_mode: str,
) -> None:
    home, project, payload, _, _ = repair_fixture
    peer = payload.parent / "agent-peer"
    shutil.copytree(payload, peer)
    for name in ("plugin.json", "payload-invocation.json", "installer-readiness.json"):
        path = peer / name
        value = json.loads(path.read_text().replace("agent-example", "agent-peer"))
        if name == "payload-invocation.json":
            value["legacyRuntimeRoot"] = (
                "../escape" if peer_mode == "invalid-root"
                else ".agent-peer" if peer_mode == "aliased-roots" else ".agent-example"
            )
            if peer_mode in ("no-readiness-or-protocol", "no-protocol"):
                value.pop("noSelfProvisionEnv")
        elif name == "plugin.json" and peer_mode.startswith("no-readiness"):
            value.pop("installerReadiness")
        write_json(path, value)
    manifest = payload.parent / ".claude-plugin" / "marketplace.json"
    value = json.loads(manifest.read_text())
    value["plugins"].append({"name": "agent-peer", "source": "./agent-peer"})
    write_json(manifest, value)
    settings = project / ".github" / "copilot" / "settings.json"
    value = json.loads(settings.read_text())
    peer_source = (
        "agent-peer@missing" if peer_mode == "missing-provenance"
        else "agent-absent@fixture" if peer_mode == "missing-enabled-payload"
        else "agent-peer@fixture"
    )
    value["enabledPlugins"][peer_source] = True
    write_json(settings, value)
    if peer_mode in ("mixed-scope-roots", "missing-provenance"):
        marketplace = "missing" if peer_mode == "missing-provenance" else "fixture"
        installed = home / ".copilot" / "installed-plugins" / marketplace / "agent-peer"
        shutil.copytree(peer, installed)
        if peer_mode == "mixed-scope-roots":
            write_json(home / ".copilot" / "settings.json", {
                "enabledPlugins": {"agent-peer@fixture": True},
            })
    if peer_mode == "aliased-roots":
        shared = home / "shared-runtime"
        shared.mkdir()
        for name in (".agent-example", ".agent-peer"):
            _directory_alias(home / name, shared)
        assert os.path.samefile(home / ".agent-example", home / ".agent-peer")
    elif peer_mode == "aliased-ancestor":
        alias = home.parent / "linked-home"
        _directory_alias(alias, home)
        home = alias
    host = admit_host(project, home=home)
    aliased = peer_mode.startswith("aliased-")
    unresolved_peer = peer_mode in (
        "mixed-scope-roots", "missing-provenance", "missing-enabled-payload",
    )
    assert bool(host.refused) == (
        aliased or unresolved_peer or peer_mode in ("no-protocol", "invalid-root")
    )
    assert not host.report.findings
    binding_count = 0 if aliased else 2 if peer_mode == "repairable" else 1
    assert len(host.bindings) == binding_count
    if aliased:
        assert len(host.refused) == 2
    assert len({owner.installation.provenance.source_fingerprint
                for owner in host.bindings.values()}) == int(binding_count > 0)
    assert len({owner.installation.owner_id for owner in host.bindings.values()}) == binding_count
    refusal = (
        "ordinary-legacy-ownership-unresolved" if peer_mode == "invalid-root" or unresolved_peer
        else "ordinary-legacy-writer-ambiguous"
    )
    assert all(owner.refusal == refusal
               for owner in host.bindings.values())
    monkeypatch.setattr(repair_api, "run_action", lambda *a, **k: pytest.fail("executed"))
    modules = [module.qualified_id for module in host.report.modules]
    if peer_mode == "aliased-ancestor":
        with pytest.raises(RepairAdmissionError, match="linked or reparse"):
            repair_api.repair(project, home=home, modules=modules)
        with pytest.raises(RepairAdmissionError, match="linked or reparse"):
            repair_api.repair(
                project, home=home, modules=modules, apply=True, expected_plan_digest="0" * 64,
            )
        return
    plan = repair_api.repair(project, home=home, modules=modules)
    result = repair_api.repair(
        project, home=home, modules=modules, apply=True, expected_plan_digest=plan["planDigest"],
    )
    assert len(result["outcomes"]) == (
        2 if peer_mode.startswith("no-readiness") or unresolved_peer else 4
    )
    assert result["status"] == "incomplete"
    assert not any(row["attempted"] for row in result["outcomes"])
    assert not list(home.glob("*.ready"))


def test_installation_repair_disabled_unavailable_peer_does_not_poison_census(repair_fixture: RepairFixture) -> None:
    home, project, _, _, _ = repair_fixture
    settings = project / ".github" / "copilot" / "settings.json"
    value = json.loads(settings.read_text())
    value["enabledPlugins"]["agent-absent@fixture"] = False
    write_json(settings, value)
    host = admit_host(project, home=home)
    assert not host.refused and len(host.bindings) == 1
    assert all(owner.refusal is None for owner in host.bindings.values())


def test_installation_repair_census_binding_disagreement_refuses_execution(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    home, project, _, _, _ = repair_fixture
    original = admission_api._binding

    def changed(
        installation: PluginInstallation, *, source: str, home: Path,
        project_root: Path, environment: Mapping[str, str], readiness_only: bool = False,
    ) -> repair_api.OwnerBinding:
        return replace(original(
            installation, source=source, home=home, project_root=project_root,
            environment=environment, readiness_only=readiness_only,
        ), legacy_root=home / ".different")

    monkeypatch.setattr(admission_api, "_binding", changed)
    monkeypatch.setattr(repair_api, "run_action", lambda *a, **k: pytest.fail("executed"))
    host = admit_host(project, home=home)
    assert not host.bindings
    assert host.refused == {"agent-example@fixture": "enabled-owner-admission-refused"}
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    assert not any(row["attempted"] for row in result["outcomes"])


def test_installation_repair_cycle_refuses_before_any_invocation(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, payload, _, _ = repair_fixture
    path = payload / "installer-readiness.json"
    declaration = json.loads(path.read_text())
    declaration["modules"][0]["dependsOn"] = ["agent-example/child"]
    write_json(path, declaration)
    monkeypatch.setattr(repair_api, "_invoke", lambda *args, **kwargs: pytest.fail("executed"))
    with pytest.raises(RepairAdmissionError, match="cycle"):
        invoke(repair_fixture)


def test_installation_repair_unsupported_platform_never_invokes(repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, payload, _, _ = repair_fixture
    path = payload / "installer-readiness.json"
    declaration = json.loads(path.read_text())
    actual = repair_api.current_platform().value
    for module in declaration["modules"]:
        module["platforms"].remove(actual)
        module["installer"].pop(actual)
        module["readiness"]["invocations"].pop(actual)
    write_json(path, declaration)
    monkeypatch.setattr(repair_api, "_invoke", lambda *args, **kwargs: pytest.fail("executed"))
    plan = invoke(repair_fixture)
    assert plan["outcomes"][0]["observedBefore"]["state"] == "unsupported"
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert result["status"] == "incomplete"
    assert not any(row["attempted"] for row in result["outcomes"])


@pytest.mark.parametrize("empty_satisfied", [True, False])
def test_installation_repair_optional_empty_prerequisite_respects_declared_semantics(
    repair_fixture: RepairFixture, monkeypatch: pytest.MonkeyPatch, empty_satisfied: bool,
) -> None:
    from agent_machines.installation_repair_process import ActionResult

    _, _, payload, configure, _ = repair_fixture
    configure(classification="optional", dependencies=("agent-example/base",))
    path = payload / "installer-readiness.json"
    declaration = json.loads(path.read_text())
    declaration["modules"][0]["readiness"]["configurationEmpty"] = (
        "satisfied" if empty_satisfied else "unsatisfied"
    )
    write_json(path, declaration)

    def probe(
        module: Module, owner: repair_api.OwnerBinding, platform: Platform, *,
        readonly: bool, timeout: float,
    ) -> repair_api.ActionResult:
        if readonly:
            state = "configuration-empty" if module.module_id.endswith("/base") else "ready"
            return ActionResult("exited", 0, json.dumps({
                "schema": "copilot-extensions.module-readiness", "version": 1,
                "module": module.module_id, "state": state,
            }).encode())
        return ActionResult("exited", 2)

    monkeypatch.setattr(repair_api, "_invoke", probe)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    base, child = result["outcomes"]
    if empty_satisfied:
        assert result["status"] == "ready"
        assert not base["attempted"]
        assert not child["blockedBy"]
        assert base["configurationEmpty"] == "satisfied"
        assert base["satisfied"] is True
        assert child["satisfied"] is True
    else:
        assert result["status"] == "incomplete"
        assert not result["requiredSatisfied"]
        assert child["observedBefore"]["state"] == "ready"
        assert child["blockedBy"] == [base["module"]]
        assert base["configurationEmpty"] == "unsatisfied"
        assert base["satisfied"] is False
        assert child["satisfied"] is False


def test_outcome_evidence_reports_satisfied_and_configuration_empty(
    repair_fixture: RepairFixture,
) -> None:
    from dataclasses import replace
    from installer_readiness.model import ConfigurationEmpty

    plan = repair_api.plan_repair(repair_fixture[1], modules=(), home=repair_fixture[0])
    module = plan.host.report.modules[0]
    satisfied_mod = replace(module, configuration_empty=ConfigurationEmpty.SATISFIED)
    unsatisfied_mod = replace(module, configuration_empty=ConfigurationEmpty.UNSATISFIED)
    empty_obs = repair_api.Observation("configuration-empty", "validated-owner-readiness")
    ready_obs = repair_api.Observation("ready", "validated-owner-readiness")

    ev_empty_ok = repair_api.Outcome(module=satisfied_mod, before=empty_obs).evidence()
    assert ev_empty_ok["configurationEmpty"] == "satisfied"
    assert ev_empty_ok["satisfied"] is True

    ev_empty_bad = repair_api.Outcome(module=unsatisfied_mod, before=empty_obs).evidence()
    assert ev_empty_bad["configurationEmpty"] == "unsatisfied"
    assert ev_empty_bad["satisfied"] is False

    ev_ready_ok = repair_api.Outcome(
        module=unsatisfied_mod, before=ready_obs,
        installer={"status": "exited", "exitCode": 0},
    ).evidence()
    assert ev_ready_ok["satisfied"] is True

    ev_installer_fail = repair_api.Outcome(
        module=unsatisfied_mod, before=ready_obs,
        installer={"status": "exited", "exitCode": 1},
    ).evidence()
    assert ev_installer_fail["satisfied"] is False

    ev_blocked = repair_api.Outcome(
        module=unsatisfied_mod, before=ready_obs, blocked_by=("market::pkg/dep",),
    ).evidence()
    assert ev_blocked["satisfied"] is False

    ev_restart = repair_api.Outcome(
        module=unsatisfied_mod, before=ready_obs, restart_required=True,
    ).evidence()
    assert ev_restart["satisfied"] is False


def test_installation_repair_active_cell_validates_receipts_and_refuses_ordinary_init(
    repair_fixture: RepairFixture,
) -> None:
    import installation_context as context

    home, project, payload, _, identity = repair_fixture
    environment = ordinary_environment(os.environ, home=home, payload=payload)
    stamped = context.stamp_context(
        payload_root=payload, plugin_id="agent-example", copilot_home=home / ".copilot",
        project_root=project, environment=environment, durable_home=home / ".copilot-extensions",
        payload_version="1.0.0", payload_origin="explicit",
        expected_namespace_generation=0, expected_install_generation=0,
    )
    install_path = Path(stamped["installReceipt"])
    install = context.read_json(install_path)
    namespace = context.read_json(Path(install["namespaceReceipt"]))
    write_json(home / ".copilot-extensions" / "installation-mode.json", {
        "schema": "copilot-extensions.installation-mode", "version": 1,
        "installationMode": {"enabled": True},
    })
    write_json(install_path.parent / "installation-activation.json", {
        "schema": "copilot-extensions.installation-activation", "version": 1,
        "marketplaceId": identity, "pluginId": "agent-example",
        "mode": "namespaced", "state": "active",
        "environment": {
            "platform": "windows" if os.name == "nt" else "posix",
            "homeRealPath": str(home.resolve()),
            "wslDistro": None if os.name == "nt" else os.environ.get("WSL_DISTRO_NAME") or None,
        },
        "context": str(install_path), "namespaceGeneration": namespace["generation"],
        "installGeneration": install["generation"], "generation": 1,
        "legacy": {
            "disposition": "absent",
            "probe": {"declared": True, "result": "absent", "checkedAt": "2026-01-01T00:00:00Z"},
        },
        "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
    })
    host = admit_host(project, home=home)
    owner = next(iter(host.bindings.values()))
    assert owner.mode == "core-active"
    assert owner.refusal is None
    assert owner.environment["COPILOT_EXTENSIONS_CONTEXT"] == str(install_path)
    plan = invoke(repair_fixture)
    result = invoke(repair_fixture, apply=True, digest=plan["planDigest"])
    assert cast(dict[str, str | int | None], result["outcomes"][0]["installer"])["reason"] == "active-core-action-not-declared"
    assert not any(row["attempted"] for row in result["outcomes"])
    assert not list(home.glob("*.ready"))
    for name in ("base", "child"):
        (home / f"agent-example-{name}.ready").write_text("ready")
    observed = invoke(repair_fixture)
    assert all(row["observedBefore"]["state"] == "ready" for row in observed["outcomes"])


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
def test_installation_repair_process_bounds_both_pipes(tmp_path: Path, pipe: str) -> None:
    result = run_action(
        [sys.executable, "-c", f"import sys; sys.{pipe}.write('x' * 70000)"],
        cwd=tmp_path, environment=os.environ, timeout=5, readonly=True,
    )
    assert result.status == "output-limit"
    assert result.stdout == b""


def test_installation_repair_process_timeout(tmp_path: Path) -> None:
    result = run_action(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path, environment=os.environ, timeout=0.2, readonly=True,
    )
    assert result.status == "timeout"
    assert (result.exit_code is not None) == (os.name == "nt")


def test_caller_owned_readiness_borrows_verified_posix_group_without_detaching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from agent_machines import installation_repair_process as process_api

    monkeypatch.setattr(process_api, "os", SimpleNamespace(
        name="posix", getppid=lambda: 100, getpgrp=lambda: 100, getsid=lambda pid: 100,
    ))
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(kwargs)
        assert kwargs["borrow_parent_scope"] is True and kwargs["binary"] is True
        return subprocess.CompletedProcess(argv, 0, b"observed", b"")

    monkeypatch.setattr(process_api, "run_caller_owned", run)
    monkeypatch.setattr(process_api, "spawn_sync_in_kill_on_close_job", lambda *a, **k: pytest.fail("new group"))
    with process_api.caller_owned_readiness(True):
        result = process_api.run_action(
            ["probe"], cwd=tmp_path, environment={}, timeout=1, readonly=True,
        )
    assert result.stdout == b"observed" and len(calls) == 1
    assert not process_api._termination.caller_owned_readiness


def test_caller_owned_readiness_refuses_a_foreign_group_before_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from agent_machines import installation_repair_process as process_api

    monkeypatch.setattr(process_api, "os", SimpleNamespace(
        name="posix", getppid=lambda: 100, getpgrp=lambda: 200, getsid=lambda pid: 200,
    ))
    with pytest.raises(ValueError, match="enclosing parent's native group"):
        with process_api.caller_owned_readiness(True):
            pytest.fail("unowned scope admitted")


@pytest.mark.parametrize("extra", [
    ["--apply"], ["--expected-plan-digest", "unselected"], ["--confirm-restart", "unselected"],
    ["--confirm-cleanup", "unselected"],
])
def test_caller_owned_readiness_never_admits_repair_or_restart_effects(monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> None:
    from agent_machines.__main__ import main

    monkeypatch.setattr(repair_api, "repair", lambda *a, **k: pytest.fail("effectful selection"))
    assert main(["installation-repair", "--required", "--caller-owned-readiness", *extra]) == 1


@pytest.mark.timeout(30)
@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.contract("agent_machines.caller_owned_required_readiness")
def test_outer_required_read_timeout_reaps_nested_probe(repair_fixture: RepairFixture) -> None:
    import shlex
    from agent_procutil.owned_process import run_caller_owned

    home, project, payload, _, _ = repair_fixture
    marker = home / "nested-probes.json"
    helper = payload / "scripts" / "held-probe.py"
    helper.write_text(
        "import json,os,subprocess,sys,time\nfrom pathlib import Path\n"
        "from agent_procutil import no_window_kwargs\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "**no_window_kwargs())\n"
        f"Path({str(marker)!r}).write_text(json.dumps([os.getpid(),child.pid]))\n"
        "time.sleep(60)\n", encoding="utf-8",
    )
    if os.name == "nt":
        (payload / "scripts" / "action.ps1").write_text(
            f"& '{sys.executable.replace(chr(39), chr(39) * 2)}' "
            f"'{str(helper).replace(chr(39), chr(39) * 2)}'\nexit $LASTEXITCODE\n",
            encoding="utf-8",
        )
    else:
        (payload / "scripts" / "action.sh").write_text(
            f"#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))}\n",
            encoding="utf-8",
        )
    environment = ordinary_environment(os.environ, home=home, payload=payload)
    with pytest.raises(subprocess.TimeoutExpired):
        run_caller_owned(
            [sys.executable, "-m", "agent_machines", "installation-repair",
             "--project-root", str(project), "--required", "--caller-owned-readiness"],
            cwd=project, env=environment, timeout=10,
            max_stdout_bytes=65536, max_stderr_bytes=65536,
        )
    assert marker.is_file(), "the aggregate timeout must exercise an already-running probe"
    for pid in json.loads(marker.read_text()):
        _assert_process_stopped(pid, timeout=0)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux caller-loss and PID-handle control")
@pytest.mark.timeout(30)
def test_outer_apply_timeout_reaps_installers_and_preserves_fence(
    repair_fixture: RepairFixture,
) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux caller-loss and PID-handle control")
    import shlex
    import signal
    from agent_procutil._linux_pidfd import open_pidfd, send_pidfd_signal
    from agent_procutil.owned_process import run_caller_owned

    home, project, payload, _, identity = repair_fixture
    marker = home / "installers.json"
    helper = payload / "scripts" / "held-installer.py"
    helper.write_text(
        "import json,os,subprocess,sys,time\nfrom pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "pids=[os.getpid(),child.pid]\n"
        "identities=[{'pid':pid,'start':Path(f'/proc/{pid}/stat').read_text()"
        ".split(') ',1)[1].split()[19]} for pid in pids]\n"
        f"Path({str(marker)!r}).write_text(json.dumps(identities))\n"
        "time.sleep(60)\n", encoding="utf-8",
    )
    action = payload / "scripts" / "action.sh"
    action.write_text(
        "#!/usr/bin/env bash\n"
        f'if [ "$1" = install ]; then exec {shlex.quote(sys.executable)} '
        f"{shlex.quote(str(helper))}; fi\n" + action.read_text(),
        encoding="utf-8",
    )
    selected = identity + "::agent-example/base"
    plan = repair_api.repair(project, home=home, modules=[selected])
    environment = ordinary_environment(os.environ, home=home, payload=payload)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_caller_owned(
                [sys.executable, "-m", "agent_machines", "installation-repair",
                 "--project-root", str(project), "--module", selected, "--apply", "--refresh",
                 "--expected-plan-digest", plan["planDigest"], "--json"],
                cwd=project, env=environment, timeout=10,
                max_stdout_bytes=65536, max_stderr_bytes=65536,
            )
        assert marker.is_file(), "the timeout must interrupt an already-running installer"
        for item in json.loads(marker.read_text()):
            _assert_process_stopped(item["pid"])
        with pytest.raises(RepairAdmissionError, match="unconfirmed installer"):
            repair_api.repair(
                project, home=home, modules=[selected], apply=True,
                expected_plan_digest=plan["planDigest"],
            )
    finally:
        if marker.is_file():
            for item in json.loads(marker.read_text()):
                descriptor = None
                try:
                    descriptor = open_pidfd(item["pid"])
                    current = Path(f"/proc/{item['pid']}/stat").read_text().split(") ", 1)[1]
                    if current.split()[19] == item["start"]:
                        send_pidfd_signal(descriptor, signal.SIGKILL)
                except (FileNotFoundError, ProcessLookupError):
                    pass
                finally:
                    if descriptor is not None:
                        os.close(descriptor)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job launch/cancellation seam")
def test_installation_repair_process_cancellation_reaps_started_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines import installation_repair_process as process_api

    started = []
    spawn = process_api.spawn_sync_in_kill_on_close_job
    sleep = process_api.time.sleep
    interrupted = False

    def record(
        argv: list[str] | str, *, require_job: bool = False,
        allow_breakaway: bool = True, **kwargs: Any,
    ) -> tuple[subprocess.Popen[bytes], JobHandle | None]:
        result = spawn(argv, require_job=require_job, allow_breakaway=allow_breakaway, **kwargs)
        started.append(result[0])
        return result

    def interrupt(_seconds: float) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        sleep(_seconds)

    monkeypatch.setattr(process_api, "spawn_sync_in_kill_on_close_job", record)
    monkeypatch.setattr(process_api.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_action(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path, environment=os.environ, timeout=5, readonly=True,
        )
    assert len(started) == 1
    assert started[0].poll() is not None


def test_installation_repair_process_reaps_inherited_pipe_descendant(tmp_path: Path) -> None:
    marker = tmp_path / "descendant-pid"
    code = (
        "import subprocess, sys; from pathlib import Path; "
        "from agent_procutil import no_window_kwargs; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdout=sys.stdout, stderr=sys.stderr, **no_window_kwargs()); "
        "Path(sys.argv[1]).write_text(str(child.pid))"
    )
    result = run_action(
        [sys.executable, "-c", code, str(marker)],
        cwd=tmp_path, environment=os.environ, timeout=2, readonly=True,
    )
    assert marker.is_file()
    assert result.status == "timeout"
    _assert_process_stopped(int(marker.read_text()))


def _assert_process_stopped(pid: int, *, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x00100000, False, pid)
            if not handle:
                break
            try:
                alive = kernel.WaitForSingleObject(handle, 0) == 0x102
            finally:
                kernel.CloseHandle(handle)
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            proc = Path("/proc") / str(pid) / "stat"
            alive = not proc.is_file() or proc.read_text().split(") ", 1)[1][0] != "Z"
        if not alive:
            break
        assert time.monotonic() < deadline, "owned descendant survived cleanup"
        time.sleep(0.02)


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("protocol", ["payload-invocation", "installer-runtime"])
@pytest.mark.timeout(60)
def test_installation_repair_installed_cli_native_first_touch(repair_fixture: RepairFixture, required: bool, protocol: str) -> None:
    home, project, payload, _, identity = repair_fixture
    if protocol == "installer-runtime":
        use_installer_runtime(payload)
    path = payload / "installer-readiness.json"
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration["modules"] = declaration["modules"][:1]
    write_json(path, declaration)
    command = Path(sys.executable).parent / (
        "agent-machines.exe" if os.name == "nt" else "agent-machines"
    )
    assert command.is_file(), "this contract requires the installed console entry point"
    environment = ordinary_environment(os.environ, home=home, payload=project / ".ai")
    argv = [
        str(command), "installation-repair", "--project-root", str(project),
        *(["--required"] if required else ["--module", identity + "::agent-example/base"]),
    ]
    plan = run_action(argv, cwd=project, environment=environment, timeout=15, readonly=True)
    assert plan.status == "exited" and plan.exit_code == 0
    preview = json.loads(plan.stdout)
    assert not list(home.glob("*.ready"))
    applied = run_action(
        [*argv, "--apply", "--expected-plan-digest", preview["planDigest"]],
        cwd=project, environment=environment, timeout=30, readonly=False,
    )
    assert applied.status == "exited" and applied.exit_code == 0
    result = json.loads(applied.stdout)
    assert result["status"] == "ready"
    assert list(home.glob("*.ready"))
