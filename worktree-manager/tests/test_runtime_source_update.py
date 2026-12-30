"""Source-aware suite caller: qualify the actual provider before any installation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import agent_procutil
import pytest

from worktree_manager import engine_client as ec
from worktree_manager import runtime_source_config as config
from worktree_manager import runtime_source_prepare as preparation
from worktree_manager import runtime_source_update as update
from worktree_manager import self_install, update_orchestration
from worktree_manager.runtime_source import ResolvedSource, SourceAcquisitionError


def inventory(*names: str) -> dict[str, Any]:
    return {
        "contract": 1,
        "runtime_sources": {
            "schema": update.SCHEMA, "version": update.CONTRACT, "application_profiles": {},
        },
        "entries": [{
            "id": name, "title": name, "kind": "universal", "enabled": "active",
            "installed": True, "payload": "1", "selected": "1", "running": "1",
            "source": "marketplace", "updatable": True, "limitation": "",
        } for name in names],
    }


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def enable() -> None:
    config.set_source(config.RuntimeSource("dev", allow_dev=True))


@pytest.mark.parametrize("phase", [
    "complete", "reuse", "portfolio", "path", "outside", "mixed", "timeout", "late",
])
@pytest.mark.parametrize("extras", [None, {"agent-bridge": ("fixture-extra",)}])
def test_complete_application_handoff_uses_one_owned_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, extras: dict[str, tuple[str, ...]] | None,
) -> None:
    directory = tmp_path / "trusted" / "tools"
    directory.mkdir(parents=True)
    provider = directory / "local_install_source.py"
    provider.write_text("# trusted provider fixture\n", encoding="utf-8")
    tool = directory / "prepare_runtime_source.py"
    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "checkout",
        "a" * 40, "b" * 40, "c" * 40, "d" * 40,
    )
    output = tmp_path / "prepared"
    names = ("agent-worktrees", "agent-bridge")
    expected = {name: str(output / "profiles" / name / "snapshot") for name in names}
    if phase == "reuse":
        expected = {name: str(output.parent / "previous" / "profiles" / name / "snapshot") for name in names}
    deadline = time.monotonic() + 30
    clock = time.monotonic
    late = [False]
    monkeypatch.setattr("worktree_manager.runtime_source_prepare.time.monotonic", lambda: deadline + 1 if late[0] else clock())
    calls: list[list[str]] = []

    def run(command: list[str], **options: Any) -> SimpleNamespace:
        calls.append(command)
        assert command == [
            sys.executable, "-I", "-B", "-X", "utf8", str(provider),
            "--source-checkout", str(resolved.checkout), "--source-commit", resolved.commit,
            "--main-head", resolved.main_head, "--branch", "dev",
            "--output", str(output), "--prepare-applications", "--uv", "selected-uv",
            "--deadline", str(deadline),
            "--project", "agent-worktrees", "--project", "agent-bridge",
            *(["--application-extras", json.dumps(extras, sort_keys=True)] if extras is not None else []),
        ]
        assert options["cwd"] == (Path(provider.anchor) if os.name == "nt" else provider.parent)
        assert options["env"] == {"FEED_SETTING": "retained", "PYTHONUTF8": "1", "PYTHONSAFEPATH": "1"}
        assert options["deadline"] == deadline and 0 < options["timeout"] <= 30
        assert options["procutil"] is agent_procutil
        assert options["construction_fd"] is None
        if phase == "timeout":
            raise subprocess.TimeoutExpired(command, options["timeout"])
        late[0] = phase == "late"
        receipt = dict(expected)
        if phase == "portfolio":
            receipt.pop("agent-bridge")
        if phase == "path":
            receipt["agent-bridge"] = str(tmp_path / "foreign")
        if phase == "outside":
            receipt["agent-bridge"] = str(tmp_path / "other-root" / "previous" / "profiles" / "agent-bridge" / "snapshot")
        if phase == "mixed":
            receipt["agent-bridge"] = str(tmp_path / "previous" / "profiles" / "agent-bridge" / "snapshot")
        return SimpleNamespace(stdout=json.dumps(receipt))

    monkeypatch.setattr("worktree_manager.runtime_source_prepare.shutil.which", lambda name: "located-uv" if name == "uv" else None)
    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=lambda value: "selected-uv",
        _native_retained_path=lambda path: str(path), run_owned=run,
    )))
    options: dict[str, Any] = dict(
        deadline=deadline, environment={"FEED_SETTING": "retained", "PYTHONPATH": "discard"}, extras=extras,
    )
    if phase in {"complete", "reuse"}:
        assert preparation.prepare_applications(tool, resolved, names, output, **options) == {
            name: Path(path) for name, path in expected.items()
        }
    else:
        message = {
            "portfolio": "different portfolio", "path": "different snapshot",
            "outside": "different snapshot", "mixed": "different preparations",
            "timeout": "preparation failed", "late": "over-budget receipt",
        }[phase]
        with pytest.raises(ValueError, match=message):
            preparation.prepare_applications(tool, resolved, names, output, **options)
    assert len(calls) == 1


def test_adopter_preparation_and_export_run_owned_children_with_exact_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "trusted" / "tools"
    directory.mkdir(parents=True)
    provider = directory / "local_install_source.py"
    exporter = directory / "application_footprint.py"
    for path in (provider, exporter):
        path.write_text("# trusted fixture\n", encoding="utf-8")
    tool = directory / "prepare_runtime_source.py"
    checkout, commit, ref = tmp_path / "adopter", "a" * 40, "refs/remotes/origin/main"
    output = tmp_path / "prepared" / "attempt"
    deadline = time.monotonic() + 30
    calls: list[list[str]] = []
    receipts: list[str] = []

    def run(command: list[str], **options: Any) -> SimpleNamespace:
        calls.append(command)
        assert options["deadline"] == deadline and options["procutil"] is agent_procutil
        return SimpleNamespace(stdout=receipts.pop(0))

    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=lambda value: "selected-uv",
        _native_retained_path=lambda path: str(path), run_owned=run,
    )))
    snapshots = {name: output / "profiles" / name / "snapshot" for name in ("alpha", "beta")}
    receipts.append(json.dumps({name: str(path) for name, path in snapshots.items()}))
    assert preparation.prepare_adopter_applications(
        tool, checkout, commit, ref, ("alpha", "beta"), output, deadline=deadline, uv=Path("uv"),
    ) == snapshots
    assert calls[-1][6:] == [
        "--prepare-applications", "--source-checkout", str(checkout), "--source-commit", commit,
        "--adopter-ref", ref, "--uv", "selected-uv", "--deadline", str(deadline),
        "--output", str(output), "--project", "alpha", "--project", "beta",
    ]
    with pytest.raises(ValueError, match="full commit"):
        preparation.prepare_adopter_applications(
            tool, checkout, "main", ref, ("alpha",), output, deadline=deadline, uv=Path("uv"),
        )

    footprint = tmp_path / "exports" / "attempt"
    receipts.append(json.dumps({"footprint": str(footprint)}))
    assert preparation.export_prepared_footprint(
        tool, snapshots, {"alpha": (), "beta": ("alpha",)}, footprint, deadline=deadline,
    ) == footprint
    assert calls[-1][5:9] == [str(exporter), "--export-snapshots", json.dumps(
        {name: str(path) for name, path in snapshots.items()}
    ), "--dependencies"]
    assert json.loads(calls[-1][9]) == {"alpha": [], "beta": ["alpha"]}
    assert "--projects" not in calls[-1]
    renamed = tmp_path / "exports" / "renamed"
    receipts.append(json.dumps({"footprint": str(renamed)}))
    assert preparation.export_prepared_footprint(
        tool, snapshots, {}, renamed, deadline=deadline, projects={"beta": "app"},
    ) == renamed
    assert calls[-1][10:12] == ["--projects", json.dumps({"beta": "app"})]
    with pytest.raises(ValueError, match="closed edges"):
        preparation.export_prepared_footprint(
            tool, snapshots, {}, tmp_path / "exports" / "unknown", deadline=deadline, projects={"gamma": "app"},
        )
    receipts.append(json.dumps({"footprint": str(tmp_path / "elsewhere")}))
    with pytest.raises(ValueError, match="different output"):
        preparation.export_prepared_footprint(tool, snapshots, {}, tmp_path / "exports" / "again", deadline=deadline)
    assert len(calls) == 4


def test_e17_prepare_applications_uses_short_non_extended_windows_cwd_and_native_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E17: deep provider paths (>260 chars) and \\\\?\\ anchors use a safe short Windows cwd."""
    from pathlib import PureWindowsPath

    # Verify anchor stripping helper for both plain, \\?\ drive, and \\?\UNC\ paths
    # without mutating the shared os.name attribute.
    assert preparation._windows_safe_cwd(
        PureWindowsPath(r"\\?\C:\very\long\path\local_install_source.py"), platform_name="nt",
    ) == Path("C:\\")
    assert preparation._windows_safe_cwd(
        PureWindowsPath(r"\\?\UNC\server\share\tools\local_install_source.py"), platform_name="nt",
    ) == Path("\\\\server\\share\\")

    deep = tmp_path / ("segment_" + "a" * 50) / ("segment_" + "b" * 50) / ("segment_" + "c" * 50) / ("segment_" + "d" * 50) / "tools"
    if os.name == "nt":
        native_deep = Path("\\\\?\\" + str(deep.resolve()))
        native_deep.mkdir(parents=True)
        provider = native_deep / "local_install_source.py"
        provider.write_text("# deep provider\n", encoding="utf-8")
        tool = native_deep / "prepare_runtime_source.py"
    else:
        deep.mkdir(parents=True)
        provider = deep / "local_install_source.py"
        provider.write_text("# deep provider\n", encoding="utf-8")
        tool = deep / "prepare_runtime_source.py"

    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "checkout",
        "a" * 40, "b" * 40, "c" * 40, "d" * 40,
    )
    output = (
        tmp_path
        / "deep-out"
        / ("dir_" + "x" * 60)
        / ("dir_" + "y" * 60)
        / ("dir_" + "z" * 60)
        / ("dir_" + "w" * 60)
        / "applications"
        / "prepared"
    )
    assert len(str(output.parent)) > 260
    deadline = time.monotonic() + 30
    captured_command: list[str] = []
    captured_cwd: list[Path] = []
    pre_child_state: list[tuple[bool, bool]] = []

    def fake_native(path: Path) -> str:
        text = str(path)
        if os.name == "nt" and not text.startswith("\\\\?\\"):
            return "\\\\?\\" + text
        return text

    def run(command: list[str], **options: Any) -> SimpleNamespace:
        parent_target = Path(fake_native(output.parent))
        output_target = Path(fake_native(output))
        pre_child_state.append((parent_target.is_dir(), output_target.exists()))
        captured_command[:] = command
        captured_cwd.append(options["cwd"])
        return SimpleNamespace(stdout=json.dumps({
            "agent-worktrees": str(output / "profiles" / "agent-worktrees" / "snapshot"),
        }))

    monkeypatch.setattr("worktree_manager.runtime_source_prepare.shutil.which", lambda name: "located-uv" if name == "uv" else None)
    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=lambda value: "selected-uv",
        _native_retained_path=fake_native, run_owned=run,
    )))

    result = preparation.prepare_applications(
        tool, resolved, ("agent-worktrees",), output, deadline=deadline,
        source_descriptor={"source": "github", "repo": "example/suite"},
    )
    assert "agent-worktrees" in result
    assert json.loads(captured_command[captured_command.index("--source-descriptor") + 1]) == {
        "source": "github", "repo": "example/suite",
    }
    assert pre_child_state == [(True, False)]
    assert len(captured_cwd) == 1
    cwd = captured_cwd[0]
    assert isinstance(cwd, Path)
    if os.name == "nt":
        assert not str(cwd).startswith("\\\\?\\")
        assert len(str(cwd)) < 258
        assert captured_command[0] == fake_native(Path(sys.executable))
        assert captured_command[5] == fake_native(provider)
        assert captured_command[captured_command.index("--output") + 1] == fake_native(output)
    else:
        assert cwd == provider.parent


@pytest.mark.parametrize("released", [False, True])
def test_recovery_application_producer_imports_only_admitted_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: bool,
) -> None:
    from worktree_manager import runtime_source_release

    tools = tmp_path / "tool-dependencies"
    tools.mkdir()
    (tools / "recovery_probe.py").write_text("VALUE = 42\n", encoding="utf-8")
    (tools / "sitecustomize.py").write_text("raise RuntimeError('site hook ran')\n", encoding="utf-8")
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    (ambient / "recovery_probe.py").write_text("VALUE = 0\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(ambient))
    provider = tmp_path / ("bootstrap_manager_release.py" if released else "local_install_source.py")
    provider.write_text(
        "# --main-head prepare_released_snapshots\n"
        "import sys, json\nfrom pathlib import Path\nfrom recovery_probe import VALUE\n"
        "assert VALUE == 42 and sys.flags.isolated and sys.flags.no_site\n"
        "assert Path(_recovery_tool_dependencies).name == 'tool-dependencies'\n"
        "assert 'sitecustomize' not in sys.modules\n"
        "assert Path(sys.argv[0]).resolve() == Path(__file__).resolve()\n"
        "output = Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "print(json.dumps({'agent-worktrees': str(output / 'profiles/agent-worktrees/snapshot')}))\n",
        encoding="utf-8",
    )
    if released:
        (tmp_path / "local_install_source.py").write_text("raise AssertionError('unexpected fallback')\n")
        monkeypatch.setattr(runtime_source_release, "_release_access", lambda repo: ("example/suite", ["fixture"]))

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, cwd=options["cwd"], env=options["env"], timeout=options["timeout"],
            capture_output=True, text=True, check=True, **agent_procutil.no_window_kwargs(),
        )

    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=str, _native_retained_path=str, run_owned=run,
    )))
    resolved = ResolvedSource(
        config.RuntimeSource("main"), tmp_path / "checkout", "a" * 40, "b" * 40, "c" * 40, "c" * 40,
    )
    output = tmp_path / "applications"
    assert preparation.prepare_applications(
        tmp_path / "prepare_runtime_source.py", resolved, ("agent-worktrees",), output,
        deadline=time.monotonic() + 30, uv=Path("uv"), tool_dependencies=tools,
    ) == {"agent-worktrees": output / "profiles/agent-worktrees/snapshot"}


def test_e21_prepare_applications_creates_missing_output_parent_and_surfaces_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E21: prepare_applications creates missing output.parent privately and surfaces stderr on failure."""
    directory = tmp_path / "trusted" / "tools"
    directory.mkdir(parents=True)
    provider = directory / "local_install_source.py"
    provider.write_text("# provider\n", encoding="utf-8")
    tool = directory / "prepare_runtime_source.py"
    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "checkout",
        "a" * 40, "b" * 40, "c" * 40, "d" * 40,
    )
    output = tmp_path / "fresh-manager-root" / "runtime-sources" / "applications" / "run-001"
    assert not output.parent.exists()
    deadline = time.monotonic() + 30
    parent_existed_before_child = [False]
    output_existed_before_child = [True]

    def run_ok(command: list[str], **options: Any) -> SimpleNamespace:
        parent_existed_before_child[0] = output.parent.is_dir()
        output_existed_before_child[0] = output.exists()
        return SimpleNamespace(stdout=json.dumps({
            "agent-worktrees": str(output / "profiles" / "agent-worktrees" / "snapshot"),
        }))

    monkeypatch.setattr("worktree_manager.runtime_source_prepare.shutil.which", lambda name: "located-uv" if name == "uv" else None)
    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=lambda value: "selected-uv",
        _native_retained_path=lambda path: str(path), run_owned=run_ok,
    )))
    snapshots = preparation.prepare_applications(
        tool, resolved, ("agent-worktrees",), output, deadline=deadline,
    )
    assert parent_existed_before_child[0] is True
    assert output_existed_before_child[0] is False
    assert snapshots == {"agent-worktrees": output / "profiles" / "agent-worktrees" / "snapshot"}

    def run_fail(command: list[str], **options: Any) -> SimpleNamespace:
        raise subprocess.CalledProcessError(
            1, command,
            output="unfiltered-stdout-secret",
            stderr="Authorization: Bearer raw-bearer-secret\nFileNotFoundError: https://user:supersecret@feed.example/simple token=topsecret",
        )

    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace(engine=SimpleNamespace(
        _select_uv_executable=lambda value: "selected-uv",
        _native_retained_path=lambda path: str(path), run_owned=run_fail,
    )))
    with pytest.raises(ValueError) as exc_info:
        preparation.prepare_applications(
            tool, resolved, ("agent-worktrees",), output.with_name("run-002"), deadline=deadline,
        )
    message = str(exc_info.value)
    assert message.startswith("Complete-application preparation failed (exit 1):")
    assert "FileNotFoundError:" in message
    assert "https://[redacted]@feed.example/simple" in message
    assert "Bearer [redacted]" in message
    assert "token=[redacted]" in message
    for leaked in ("raw-bearer-secret", "supersecret", "topsecret", "unfiltered-stdout-secret"):
        assert leaked not in message


@pytest.mark.parametrize("case", ["deadline", "names", "main", "assets", "uv", "extras"])
def test_complete_application_handoff_refuses_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    provider = tmp_path / "local_install_source.py"
    if case != "assets":
        provider.write_text("# trusted provider fixture\n", encoding="utf-8")
    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "checkout",
        "a" * 40, "b" * 40, "c" * 40, None if case == "main" else "d" * 40,
    )
    monkeypatch.setattr("worktree_manager.runtime_source_prepare.shutil.which", lambda _: None)
    monkeypatch.setattr(preparation, "_runtime_installer", lambda: SimpleNamespace())
    with pytest.raises(ValueError, match={
        "deadline": "live finite deadline", "names": "bounded portfolio", "main": "Main seed",
        "assets": "assets are unavailable", "uv": "uv is required",
        "extras": "extras require",
    }[case]):
        preparation.prepare_applications(
            tmp_path / "prepare_runtime_source.py", resolved,
            ("../escape",) if case == "names" else ("agent-worktrees",),
            tmp_path / "prepared", deadline=0 if case == "deadline" else time.monotonic() + 30,
            extras={"unselected": ()} if case == "extras" else None,
        )


def test_marketplace_uses_no_capability_or_source_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ec, "engine_base_command", lambda: pytest.fail("default path is unchanged"))
    monkeypatch.setattr(update, "acquire", lambda *_: pytest.fail("no source acquisition"))
    arguments = ["--force"]
    assert update.prepare_suite(None, arguments) == update.PreparedSuite(arguments)
    assert update.prepare_suite(None, arguments).arguments is arguments


@pytest.mark.parametrize("capability", [None, {}, {"schema": update.SCHEMA, "version": True},
                                           {"schema": update.SCHEMA, "version": 1}])
def test_unsupported_provider_refused_before_acquisition(
    monkeypatch: pytest.MonkeyPatch, capability: object,
) -> None:
    enable()
    document = inventory("agent-worktrees")
    document["runtime_sources"] = capability
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["exact-provider"])
    monkeypatch.setattr(ec, "run_json", lambda *a, **kw: document)
    monkeypatch.setattr(update, "acquire", lambda *_: pytest.fail("unsupported engine cannot acquire"))
    with pytest.raises(ValueError, match="No update was run"):
        update.prepare_suite(None, [])


@pytest.mark.parametrize(("arguments", "expected"), [
    ([], ["agent-bridge", "agent-worktrees"]),
    (["--skip-modules"], ["agent-worktrees"]),
    (["--skip-modules", "agent-bridge", "--force"], ["agent-worktrees"]),
    (["--skip-modules=agent-bridge"], ["agent-worktrees"]),
])
def test_exact_inventory_eligibility_and_skip_semantics(arguments: list[str], expected: list[str]) -> None:
    document = inventory("agent-worktrees", "agent-bridge", "disabled", "payload-only")
    document["entries"][2]["updatable"] = False
    document["entries"][3]["kind"] = "none"
    assert update._targets(document, arguments) == expected


def test_refuses_second_packet_and_missing_engine() -> None:
    with pytest.raises(ValueError, match="second source packet"):
        update._targets(inventory("agent-worktrees"), ["--runtime-sources", "{}"])
    with pytest.raises(ValueError, match="no eligible engine"):
        update._targets(inventory("agent-bridge"), [])
    with pytest.raises(ValueError, match="Invalid source-backed update"):
        update._targets(inventory("agent-worktrees"), ["--runtime-sources"])
    document = inventory("agent-worktrees")
    document["entries"][0]["kind"] = "unsupported"
    with pytest.raises(ValueError, match="unsupported runtime scope"):
        update._targets(document, [])


@pytest.mark.parametrize("capability", [
    None, {}, {"schema": "copilot-extensions.runtime-application-profile", "version": True},
    {"schema": "copilot-extensions.runtime-application-profile", "version": 2},
    {"schema": "foreign", "version": 1},
    {"schema": "copilot-extensions.runtime-application-profile", "version": 1},
])
def test_required_profile_target_uses_actual_engine_capability(
    tmp_path: Path, capability: dict[str, Any] | None,
) -> None:
    actual = inventory("agent-worktrees")
    value = None if capability is None else {
        **capability, "plugin": "agent-containers", "runtime_root": str(tmp_path),
        "profile": "provider-exec", "extras": ["provider-exec"],
    }
    actual["runtime_sources"]["application_profiles"] = {"agent-containers": {"selection": value}}
    if capability == {"schema": "copilot-extensions.runtime-application-profile", "version": 1} and type(capability["version"]) is int:
        assert update._application_profiles(actual, ["agent-containers"]) == {"agent-containers": value}
    else:
        with pytest.raises(ValueError, match="profile.*unavailable"):
            update._application_profiles(actual, ["agent-containers"])


def test_unprofiled_application_has_no_invented_extras(tmp_path: Path) -> None:
    assert update._application_profiles(inventory("agent-worktrees"), ["agent-worktrees"]) == {
        "agent-worktrees": None,
    }
    with pytest.raises(ValueError, match="profile selection is unavailable"):
        update._application_profiles(inventory("agent-worktrees"), ["agent-containers"])


def test_required_target_refusal_precedes_both_update_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import update_events

    enable()
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["old-v1-engine"])
    document = inventory("agent-worktrees", "agent-containers")
    document["runtime_sources"]["version"] = 1
    monkeypatch.setattr(ec, "run_json", lambda *args, **kwargs: document)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")

    @contextmanager
    def acquire(selection: config.RuntimeSource) -> Iterator[ResolvedSource]:
        yield ResolvedSource(selection, tmp_path, "a" * 40, "b" * 40, "a" * 40, "e" * 40)

    monkeypatch.setattr(update, "acquire", acquire)
    monkeypatch.setattr(update, "prepare_applications", lambda *a, **kw: pytest.fail("no build"))
    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(self_install, "self_update", lambda **kwargs: pytest.fail("no self-update"))
    monkeypatch.setattr(ec, "run_engine_passthrough", lambda *args, **kwargs: pytest.fail("no suite"))
    run = update_events.UpdateRun()
    assert update_orchestration.run_update_steps([], run, version="1") == 1
    assert run.finish(1) == 1


@pytest.mark.parametrize("value", [
    {"schema": "foreign", "version": 1, "planner": "scripts/runtime_profile.py"},
    {"schema": "copilot-extensions.runtime-application-profile", "version": True},
    {"error": "owned profile query unavailable"},
])
def test_invalid_source_target_declaration_is_not_an_ignored_optional_field(
    tmp_path: Path, value: dict[str, Any],
) -> None:
    document = inventory("agent-worktrees")
    document["runtime_sources"]["application_profiles"] = {"agent-containers": {"selection": value}}
    with pytest.raises(ValueError, match="profile.*unavailable"):
        update._application_profiles(document, ["agent-containers"])


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("profiled", [False, True])
def test_one_selection_frozen_provider_and_persistent_packet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scoped: bool, profiled: bool,
) -> None:
    enable()
    calls = []
    command = ["selected-python", "-I", "selected-engine"]
    environment = {"HOME": str(tmp_path), "FIXTURE": "selected"} if scoped else None
    profile = {
        "schema": "copilot-extensions.runtime-application-profile", "version": 1,
        "plugin": "agent-bridge", "runtime_root": str(tmp_path / "bridge"),
        "profile": "fixture-profile", "extras": ["fixture-extra"],
    }
    monkeypatch.setattr(ec, "engine_base_command", lambda: command if not scoped else pytest.fail("stale handle"))
    monkeypatch.setattr(ec, "installed_engine_command", lambda env: command if env is environment else None)

    def read(project: str | None, arguments: list[str], **kwargs: object) -> dict[str, Any]:
        assert project == "example"
        assert arguments == ["update", "--inventory", "--json"]
        assert kwargs == {"engine_command": command, **({"environment": environment} if scoped else {})}
        calls.append("capability")
        document = inventory("agent-worktrees", "agent-bridge")
        if profiled:
            document["runtime_sources"]["application_profiles"] = {
                "agent-bridge": {"selection": profile},
            }
        return document

    @contextmanager
    def acquire(selection: config.RuntimeSource, **kwargs: Any) -> Iterator[ResolvedSource]:
        assert kwargs["environment"] is environment
        assert kwargs["deadline"] > time.monotonic()
        calls.append("acquire")
        yield ResolvedSource(selection, tmp_path, "a" * 40, "b" * 40, "a" * 40, "e" * 40)
        calls.append("released")

    def prepare(tool: Path, resolved: ResolvedSource, names: tuple[str, ...], output: Path, **kwargs: Any) -> dict[str, Path]:
        assert calls[0:2] == ["capability", "acquire"]
        calls.append("portfolio")
        assert resolved.commit == "a" * 40
        assert resolved.main_head == "e" * 40
        assert output.parent == tmp_path / "manager/runtime-sources/applications"
        assert names == ("agent-bridge", "agent-worktrees")
        assert kwargs["extras"] == ({"agent-bridge": ("fixture-extra",)} if profiled else {})
        assert kwargs["environment"] is environment
        return {name: output / "profiles" / name / "snapshot" for name in names}

    monkeypatch.setattr(ec, "run_json", read)
    monkeypatch.setattr(update, "acquire", acquire)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")
    monkeypatch.setattr(update, "prepare_applications", prepare)
    prepared = update.prepare_suite("example", ["--force"], environment=environment)
    command.append("changed-after-probe")
    assert prepared.engine_command == command[:-1]
    assert calls == ["capability", "acquire", "portfolio", "released"]
    assert prepared.arguments[:2] == ["--force", "--runtime-sources"]
    packet = json.loads(prepared.arguments[2])
    assert packet["schema"] == update.SCHEMA and packet["version"] == 2
    assert set(packet["sources"]) == {"agent-bridge", "agent-worktrees"}
    assert packet["source"] == {"commit": "a" * 40, "tree": "b" * 40, "main_seed": "e" * 40}
    assert packet["sources"]["agent-bridge"]["profile"] == (profile if profiled else None)


def test_orchestration_preparation_failure_precedes_independent_self_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable()
    from worktree_manager import update_events

    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(self_install, "self_update", lambda **kw: pytest.fail("no Manager mutation"))
    monkeypatch.setattr(ec, "run_engine_passthrough", lambda *a, **kw: pytest.fail("no suite mutation"))

    def refuse(*args: object, **kwargs: object) -> None:
        raise ValueError("selected provider unsupported")

    monkeypatch.setattr(update, "prepare_suite", refuse)
    run = update_events.UpdateRun()
    assert update_orchestration.run_update_steps([], run, version="1") == 1
    assert run.finish(1) == 1


@pytest.mark.parametrize("error_cls", [update.SuitePreparationError, SourceAcquisitionError])
def test_orchestration_recovers_suite_preparation_failure_via_manager_self_update_and_reexec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_cls: type[Exception],
) -> None:
    """When suite preparation fails on an incumbent Manager, self-update and re-exec the new slot."""
    enable()
    from worktree_manager import manager_update_check, update_events

    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.delenv(update_orchestration.SELF_UPDATE_REEXEC_ENV, raising=False)
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path)
    monkeypatch.setattr(ec, "run_engine_passthrough", lambda *a, **kw: pytest.fail("incumbent must not run engine"))

    def failing_prepare(*args: object, **kwargs: object) -> None:
        raise error_cls("incumbent preparer failed on retired runtime")

    monkeypatch.setattr(update, "prepare_suite", failing_prepare)
    invalidated: list[bool] = []
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: invalidated.append(True))

    reexec_calls: list[tuple[Path, str, list[str]]] = []

    def fake_reexec(root: Path, ver: str, rest: list[str], env: dict[str, str] | None) -> int:
        reexec_calls.append((root, ver, list(rest)))
        return 0

    monkeypatch.setattr(
        self_install, "self_update",
        lambda **kw: self_install.SelfUpdateResult(action="updated", previous="0.17.3-dev1", version="0.20.2-dev1"),
    )
    monkeypatch.setattr(update_orchestration, "_reexec_updated_manager", fake_reexec)
    run = update_events.UpdateRun()
    assert run.finish(update_orchestration.run_update_steps(["--auto"], run, version="0.17.3-dev1")) == 0
    assert invalidated == [True]
    assert reexec_calls == [(tmp_path.resolve(), "0.20.2-dev1", ["--auto"])]

    monkeypatch.setenv(update_orchestration.SELF_UPDATE_REEXEC_ENV, "1")
    monkeypatch.setattr(self_install, "self_update", lambda **kw: pytest.fail("must not recurse"))
    run2 = update_events.UpdateRun()
    assert run2.finish(update_orchestration.run_update_steps(["--auto"], run2, version="0.20.2-dev1")) == 1

    monkeypatch.delenv(update_orchestration.SELF_UPDATE_REEXEC_ENV, raising=False)
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **kw: self_install.SelfUpdateResult(action="already-current", previous="0.20.2-dev1", version="0.20.2-dev1"),
    )
    monkeypatch.setattr(
        update_orchestration, "_reexec_updated_manager",
        lambda *_a: pytest.fail("must not re-exec when already-current"),
    )
    run3 = update_events.UpdateRun()
    assert run3.finish(update_orchestration.run_update_steps(["--auto"], run3, version="0.20.2-dev1")) == 1

    # 4. Already-selected newer slot (action=already-current, version != running generation) still re-execs.
    reexec_calls.clear()
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action="already-current", previous="0.20.2-dev1", version="0.20.2-dev1",
        ),
    )
    monkeypatch.setattr(update_orchestration, "_reexec_updated_manager", fake_reexec)
    run4 = update_events.UpdateRun()
    assert run4.finish(update_orchestration.run_update_steps(["--auto"], run4, version="0.17.3-dev1")) == 0
    assert reexec_calls == [(tmp_path.resolve(), "0.20.2-dev1", ["--auto"])]

    # 4b. Source-qualified selected slot (current-version != plain package su.version) re-execs the slot name.
    qualified_slot = "0.20.2-dev1+source.abcdef123456.profile.1234567890abcdef"
    (tmp_path / "current-version").write_text(qualified_slot + "\n", encoding="utf-8")
    reexec_calls.clear()
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action="updated", previous="0.17.3-dev1", version="0.20.2-dev1",
        ),
    )
    run4b = update_events.UpdateRun()
    assert run4b.finish(update_orchestration.run_update_steps(["--auto"], run4b, version="0.17.3-dev1")) == 0
    assert reexec_calls == [(tmp_path.resolve(), qualified_slot, ["--auto"])]
    (tmp_path / "current-version").unlink()

    # 5. Recovery self-update failure/auth_required reports its diagnostic before returning 1.
    messages: list[str] = []
    monkeypatch.setattr(
        self_install, "self_update",
        lambda **kw: self_install.SelfUpdateResult(
            action="auth_required", previous="0.17.3-dev1", reason="github token missing",
        ),
    )
    run5 = update_events.UpdateRun()
    orig_say = run5.say

    def capture_say(message: str, **kw: Any) -> None:
        messages.append(message)
        orig_say(message, **kw)

    monkeypatch.setattr(run5, "say", capture_say)
    assert run5.finish(update_orchestration.run_update_steps(["--auto"], run5, version="0.17.3-dev1")) == 1
    assert any("auth_required" in m and "github token missing" in m for m in messages)


def test_reexecuted_child_keeps_suite_preflight_enabled_and_skips_second_self_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guarded re-exec child on non-marketplace source passes suite preflight and reaches prepare_suite."""
    enable()
    from worktree_manager import manager_update_check, update_events

    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setenv(update_orchestration.SELF_UPDATE_REEXEC_ENV, "1")
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr(self_install, "self_update", lambda **kw: pytest.fail("re-exec must skip second self-update"))
    seen_prepare: list[list[str]] = []

    def fake_prepare(project: str | None, args: list[str], **kw: object) -> update.PreparedSuite:
        seen_prepare.append(list(args))
        return update.PreparedSuite(["--auto", "--runtime-sources", "packet"], ["engine"])

    monkeypatch.setattr(update, "prepare_suite", fake_prepare)
    monkeypatch.setattr(ec, "run_engine_passthrough", lambda *_a, **_kw: 0)
    run = update_events.UpdateRun()
    assert run.finish(update_orchestration.run_update_steps(["--auto"], run, version="0.20.2-dev1")) == 0
    assert seen_prepare == [["--auto"]]


def test_reexec_updated_manager_uses_new_slot_interpreter_and_sets_guard_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = tmp_path / "versions" / "0.20.2-dev1"
    py = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_bytes(b"")
    app_entry = slot / "worktree-manager.py"
    app_entry.write_text("# entry\n", encoding="utf-8")
    monkeypatch.setattr(
        self_install, "_runtime_installer",
        lambda: SimpleNamespace(runtime=SimpleNamespace(slot_python=lambda r, v: py)),
    )
    captured: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kw: Any) -> SimpleNamespace:
        captured.append((argv, kw))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = update_orchestration._reexec_updated_manager(
        tmp_path, "0.20.2-dev1", ["--auto", "--wait"], {"PYTHONPATH": "/stale", "KEEP": "1"},
    )
    assert rc == 0
    assert len(captured) == 1
    argv, opts = captured[0]
    assert argv[0] == str(py)
    assert str(app_entry) in argv
    assert argv[-3:] == ["update", "--auto", "--wait"]
    assert opts["env"][update_orchestration.SELF_UPDATE_REEXEC_ENV] == "1"
    assert opts["env"]["KEEP"] == "1"
    assert "PYTHONPATH" not in opts["env"]


def test_guarded_update_authenticated_continuation_avoids_reexec_lock_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-executed child inherits authenticated continuation without deadlocking on CutoverLock."""
    from worktree_manager import automatic_updates_cli as au_cli, update_events

    monkeypatch.setattr(update_events, "_ut", None)
    monkeypatch.setattr(au_cli, "default_root", lambda: tmp_path)
    monkeypatch.setattr(au_cli, "admit_trigger", lambda *_a: None)
    monkeypatch.delenv(au_cli.CONTINUATION_TOKEN_ENV, raising=False)

    child_calls: list[list[str]] = []
    observed_results: dict[str, int] = {}

    def parent_execute(forwarded: list[str], trigger: str, auto_trigger: str | None) -> int:
        token = au_cli.active_continuation_token()
        assert token is not None and len(token) == 64

        # 1. Unauthenticated contender is still blocked with exit code 5.
        monkeypatch.delenv(au_cli.CONTINUATION_TOKEN_ENV, raising=False)
        observed_results["unauthenticated"] = au_cli.guarded_update(
            ["--auto"], lambda *_a: pytest.fail("unauthenticated contender must not enter"),
        )

        # 2. Forged token is still blocked with exit code 5.
        monkeypatch.setenv(au_cli.CONTINUATION_TOKEN_ENV, "0" * 64)
        observed_results["forged"] = au_cli.guarded_update(
            ["--auto"], lambda *_a: pytest.fail("forged token must not enter"),
        )

        # 3. Authenticated continuation from active lock holder succeeds without deadlock.
        def child_execute(f: list[str], _t: str, _a: str | None) -> int:
            child_calls.append(list(f))
            return 0

        monkeypatch.setenv(au_cli.CONTINUATION_TOKEN_ENV, token)
        observed_results["authenticated"] = au_cli.guarded_update(["--auto"], child_execute)
        return observed_results["authenticated"]

    assert au_cli.guarded_update(["--auto"], parent_execute) == 0
    assert observed_results == {"unauthenticated": 5, "forged": 5, "authenticated": 0}
    assert child_calls == [["--auto"]]
    assert au_cli.active_continuation_token() is None
    token_file = tmp_path / "automatic-updates" / "update-transaction" / ".continuation-token"
    assert not token_file.exists()

    # 4. Crashed parent leaving a stale token + new lock owner: delayed child with stale token is refused (exit 5).
    lock_dir = tmp_path / "automatic-updates" / "update-transaction"
    stale_token = "a" * 64
    token_file.write_text(
        json.dumps({"token": stale_token, "pid": os.getpid() + 99999, "start_time": "dead-parent-birth"}),
        encoding="utf-8",
    )
    from zdd.cutover_lock import CutoverLock

    with CutoverLock(lock_dir):
        # Even before a new owner overwrites the stale token file, lock-owner identity rejects it.
        monkeypatch.setenv(au_cli.CONTINUATION_TOKEN_ENV, stale_token)
        assert au_cli.guarded_update(
            ["--auto"], lambda *_a: pytest.fail("stale token from crashed parent must not enter"),
        ) == 5


def test_orchestration_passes_same_provider_and_source_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as manager, update_events

    enable()
    calls = []
    selected = ["exact", "provider"]
    environment = {"FIXTURE": "selected"}
    monkeypatch.setattr(update_events, "_ut", None)

    def prepare(project: str | None, arguments: list[str], **kwargs: object) -> update.PreparedSuite:
        assert project == "sample" and arguments == ["--force"]
        assert kwargs == {"environment": environment}
        calls.append("prepare")
        return update.PreparedSuite(["--force", "--runtime-sources", "packet"], selected)

    def self_update(**kwargs: object) -> self_install.SelfUpdateResult:
        calls.append("manager")
        assert kwargs == {"dry_run": False}
        return self_install.SelfUpdateResult(action="already-current", version="1")

    def execute(project: str | None, arguments: list[str], **kwargs: object) -> int:
        calls.append("engine")
        assert project == "sample"
        assert arguments == ["update", "--no-manager", "--force", "--runtime-sources", "packet"]
        assert kwargs == {"environment": environment, "engine_command": selected}
        return 17

    monkeypatch.setattr(update, "prepare_suite", prepare)
    monkeypatch.setattr(self_install, "self_update", self_update)
    monkeypatch.setattr(ec, "run_engine_passthrough", execute)
    monkeypatch.setattr("worktree_manager.update_bootstrap.prepare_update", lambda arguments: SimpleNamespace(
        arguments=arguments, fresh_manager=False, exit_code=0, environment=environment,
    ))
    assert manager._cmd_update(["--project", "sample", "--force"]) == 17
    assert calls == ["prepare", "manager", "engine"]


@pytest.mark.parametrize("fault", ["", "exit", "timeout", "commit", "outside", "bytes"])
def test_preparer_process_is_own_isolated_code_and_receipt_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str,
) -> None:
    source = self_install._runtime_installer().runtime_source
    output = tmp_path / "prepared"
    digest = "c" * 64
    version = source.runtime_version("1.0.0", "a" * 40, digest)
    identity = source.SourceIdentity("agent-worktrees", "1.0.0", "a" * 40, "b" * 40, digest, version)
    document = identity.document()
    payload = output / "agent-worktrees" / version
    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "untrusted",
        "a" * 40, "b" * 40, "a" * 40, "e" * 40,
    )
    tool = tmp_path / "trusted/preparer.py"

    def execute(command: list[str], **kwargs: Any) -> SimpleNamespace:
        assert command == [
            sys.executable, "-I", "-B", "-X", "utf8", str(tool),
            "--source", str(resolved.checkout), "--commit", "a" * 40,
            "--branch", "dev", "--plugin", "agent-worktrees", "--output", str(output),
        ]
        assert kwargs["timeout"] == 600 and kwargs["stdin"] == subprocess.DEVNULL
        assert "PYTHONPATH" not in kwargs["env"]
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 600)
        if fault == "commit":
            document["source_commit"] = "d" * 40
        return SimpleNamespace(returncode=23 if fault == "exit" else 0, stderr="refused", stdout=json.dumps({
            "payload": str(tmp_path / version if fault == "outside" else payload), "identity": document,
        }))

    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "hostile"))
    monkeypatch.setattr("worktree_manager.runtime_source_prepare.subprocess.run", execute)
    monkeypatch.setattr(source, "read_source_identity", lambda *a, **kw: None if fault == "bytes" else identity)
    if fault:
        with pytest.raises(ValueError):
            preparation.prepare(tool, resolved, "agent-worktrees", output)
    else:
        record = preparation.prepare(tool, resolved, "agent-worktrees", output)
        assert record == {"payload": str(payload), "identity": {"runtime_source": document, "runtime_version": version}}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended-length paths")
@pytest.mark.parametrize("location", ["inside", "outside", "traversal"])
def test_preparer_accepts_only_the_same_native_output_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, location: str,
) -> None:
    installer = self_install._runtime_installer()
    source = installer.runtime_source
    output = tmp_path / "prepared"
    digest = "c" * 64
    version = source.runtime_version("1.0.0", "a" * 40, digest)
    identity = source.SourceIdentity("agent-worktrees", "1.0.0", "a" * 40, "b" * 40, digest, version)
    parent = output / "agent-worktrees" if location == "inside" else tmp_path / "other"
    payload = Path(installer.engine._native_retained_path(parent / version))
    if location == "traversal":
        payload = (
            Path(installer.engine._native_retained_path(output))
            / "other" / ".." / "agent-worktrees" / version
        )
    resolved = ResolvedSource(
        config.RuntimeSource("dev", allow_dev=True), tmp_path / "untrusted",
        "a" * 40, "b" * 40, "a" * 40,
    )
    monkeypatch.setattr(
        "worktree_manager.runtime_source_prepare.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stderr="", stdout=json.dumps({
                "payload": str(payload), "identity": identity.document(),
            }),
        ),
    )
    monkeypatch.setattr(source, "read_source_identity", lambda *args, **kwargs: identity)
    if location == "inside":
        record = preparation.prepare(tmp_path / "tool", resolved, "agent-worktrees", output)
        assert record["payload"] == str(payload)
    else:
        with pytest.raises(ValueError, match="different selection"):
            preparation.prepare(tmp_path / "tool", resolved, "agent-worktrees", output)


def test_preparer_real_process_returns_a_usable_selected_payload(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(checkout), *args], check=True, capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20,
        ).stdout.strip()

    git("init", "-q", "--initial-branch=dev")
    git("config", "core.autocrlf", "false")
    plugin = checkout / "plugins" / "agent-fixture"
    (plugin / "src").mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"agent-fixture","version":"1.0.0"}')
    (plugin / "pyproject.toml").write_text('[project]\nname="agent-fixture"\nversion="1.0.0"\n')
    (plugin / "src" / "example.py").write_text("value = 1\n")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Fixture")
    commit, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
    git("update-ref", "refs/remotes/origin/dev", commit)
    resolved = ResolvedSource(config.RuntimeSource("dev", allow_dev=True), checkout, commit, tree, commit)
    tool = Path(__file__).resolve().parents[2] / "tools" / "prepare_runtime_source.py"
    output = tmp_path / "prepared"
    first = preparation.prepare(tool, resolved, "agent-fixture", output)
    second = preparation.prepare(tool, resolved, "agent-fixture", output)
    assert first == second
    assert (Path(first["payload"]) / "src" / "example.py").read_text() == "value = 1\n"
    assert first["identity"]["runtime_source"]["source_commit"] == commit


@pytest.mark.parametrize("relative", ["prepare_runtime_source.py", "tools/prepare_runtime_source.py"])
def test_installed_preparer_does_not_treat_wheel_assets_as_a_source_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str,
) -> None:
    scripts = tmp_path / "_runtime_assets" / "scripts"
    tool = scripts / "runtime-source-tools" / relative
    tool.parent.mkdir(parents=True)
    tool.write_text("# installed preparer", encoding="utf-8")
    monkeypatch.setattr(preparation, "_runtime_scripts", lambda: scripts)
    monkeypatch.setattr(
        preparation, "running_payload_dir",
        lambda: pytest.fail("installed asset lookup attempted source-payload discovery"),
    )
    assert preparation.preparer() == tool


def test_json_and_passthrough_share_exact_scoped_command_and_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = ["selected", "engine"]
    environment = {"SELECTED": "1", "PYTHONPATH": "parent-must-not-leak"}
    calls: list[list[str]] = []
    monkeypatch.setattr(ec, "engine_base_command", lambda: pytest.fail("no stale engine handle"))
    monkeypatch.setattr(ec, "installed_engine_command", lambda env: command)
    monkeypatch.setattr("worktree_manager.update_driver_cli.handoff_environment", lambda args: {})

    def execute(argv: list[str], **kwargs: object) -> SimpleNamespace:
        assert argv[:2] == command
        assert kwargs["env"] == {"SELECTED": "1", "PYTHONUTF8": "1", "PYTHONSAFEPATH": "1"}
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"contract": 1}')

    monkeypatch.setattr("worktree_manager.engine_client.subprocess.run", execute)
    assert ec.run_json(None, ["update", "--inventory", "--json"], environment=environment) == {"contract": 1}
    assert ec.run_engine_passthrough(None, ["update", "--no-manager"], environment=environment, engine_command=command) == 0
    assert len(calls) == 2


def test_e22_prepare_suite_scales_preparation_budget_for_new_footprint_portfolio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E22: prepare_suite scales deadline with fixed overhead + portfolio size inside the 7200s ceiling."""
    assert update._preparation_budget_seconds(1) == 1860.0
    assert update._preparation_budget_seconds(4) == 2940.0
    assert update._preparation_budget_seconds(6) == 3660.0
    assert update._preparation_budget_seconds(11) == 5460.0
    assert update._preparation_budget_seconds(12) == 5820.0
    assert update._preparation_budget_seconds(25) == 6000.0

    # Simulate selector=new with 11 updatable apps + 2 protected SSH carriers.
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    monkeypatch.setattr("worktree_manager.application_footprints.install_footprint", lambda *_a, **_kw: "new")
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(update, "default_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")
    monkeypatch.setattr("worktree_manager.runtime_source_update.time.monotonic", lambda: 1000.0)

    non_ssh = (
        "agent-bridge", "agent-codespaces", "agent-containers", "agent-dispatch",
        "agent-index", "agent-logger", "agent-machines", "agent-mcp",
        "agent-pull-requests", "agent-vault", "agent-worktrees",
    )
    entries = [
        {"id": name, "title": name, "kind": "universal", "enabled": "yes", "installed": True,
         "payload": "1.0.0", "selected": "1.0.0", "running": "", "source": "main",
         "updatable": True, "limitation": ""}
        for name in (*non_ssh, "agent-ssh", "agent-ssh-service")
    ]
    containers_profile = {
        "schema": "copilot-extensions.runtime-application-profile", "version": 1,
        "plugin": "agent-containers", "runtime_root": str(tmp_path / "apps" / "agent-containers"),
        "profile": "default", "extras": [],
    }
    doc = {
        "contract": 1,
        "entries": entries,
        "runtime_sources": {
            "schema": update.SCHEMA,
            "version": update.CONTRACT,
            "application_footprint_targeting": 1,
            "application_profiles": {"agent-containers": {"selection": containers_profile}},
        },
    }
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)

    seen_deadlines: list[tuple[str, float]] = []
    seen_names: list[tuple[str, ...]] = []

    @contextmanager
    def fake_acquire(selection: config.RuntimeSource, **kwargs: Any) -> Iterator[ResolvedSource]:
        assert selection.channel == "main"
        seen_deadlines.append(("acquire", kwargs["deadline"]))
        yield ResolvedSource(selection, tmp_path / "src", "a" * 40, "b" * 40, "a" * 40, "a" * 40)

    def fake_prepare(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **kwargs: Any,
    ) -> dict[str, Path]:
        seen_names.append(names)
        seen_deadlines.append(("prepare", kwargs["deadline"]))
        return {name: output / "profiles" / name / "snapshot" for name in names}

    synced_calls: list[tuple[ResolvedSource, float | None]] = []

    def fake_sync(resolved: ResolvedSource, *, deadline: float | None = None, **_kw: Any) -> Path:
        synced_calls.append((resolved, deadline))
        return tmp_path / "main-marketplace"

    monkeypatch.setattr(update, "acquire", fake_acquire)
    monkeypatch.setattr(update, "prepare_applications", fake_prepare)
    monkeypatch.setattr("worktree_manager.main_marketplace.sync_main_marketplace", fake_sync)

    prepared = update.prepare_suite(None, [])
    assert seen_names == [tuple(sorted(non_ssh))]
    assert seen_deadlines == [("acquire", 6460.0), ("prepare", 6460.0)]
    assert len(synced_calls) == 1
    assert synced_calls[0][1] == 6460.0
    packet = json.loads(prepared.arguments[prepared.arguments.index("--runtime-sources") + 1])
    assert set(packet["sources"]) == set(non_ssh)
    assert "agent-ssh" not in packet["sources"] and "agent-ssh-service" not in packet["sources"]


@pytest.mark.parametrize(
    ("source", "disable_env", "expect_sync"),
    [
        (config.RuntimeSource("marketplace"), None, True),
        (config.RuntimeSource("main"), None, True),
        (config.RuntimeSource("stable", ref="v1.0.0"), None, False),
        (config.RuntimeSource("exact", ref="a" * 40), None, False),
        (config.RuntimeSource("dev", allow_dev=True), None, False),
        (config.RuntimeSource("main"), "1", False),
    ],
)
def test_prepare_suite_gates_main_marketplace_sync_on_main_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: config.RuntimeSource,
    disable_env: str | None,
    expect_sync: bool,
) -> None:
    """Only effective.channel == 'main' on selector=new (when not disabled) syncs main-marketplace."""
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    if disable_env is None:
        monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    else:
        monkeypatch.setenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", disable_env)
    monkeypatch.setattr("worktree_manager.application_footprints.install_footprint", lambda *_a, **_kw: "new")
    monkeypatch.setattr(update, "configured_source", lambda: source)
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(update, "default_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")
    doc = {
        "contract": 1,
        "entries": [
            {"id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal", "enabled": "yes",
             "installed": True, "payload": "1.0.0", "selected": "1.0.0", "running": "",
             "source": "main", "updatable": True, "limitation": ""},
        ],
        "runtime_sources": {
            "schema": update.SCHEMA,
            "version": update.CONTRACT,
            "application_footprint_targeting": 1,
            "application_profiles": {},
        },
    }
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)

    @contextmanager
    def fake_acquire(selection: config.RuntimeSource, **_kw: Any) -> Iterator[ResolvedSource]:
        yield ResolvedSource(selection, tmp_path / "src", "a" * 40, "b" * 40, "a" * 40, "a" * 40)

    def fake_prepare(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any,
    ) -> dict[str, Path]:
        return {name: output / "profiles" / name / "snapshot" for name in names}

    synced: list[ResolvedSource] = []

    def fake_sync(resolved: ResolvedSource, **_kw: Any) -> Path:
        synced.append(resolved)
        return tmp_path / "main-marketplace"

    monkeypatch.setattr(update, "acquire", fake_acquire)
    monkeypatch.setattr(update, "prepare_applications", fake_prepare)
    monkeypatch.setattr("worktree_manager.main_marketplace.sync_main_marketplace", fake_sync)

    prepared = update.prepare_suite(None, [])
    assert bool(synced) is expect_sync
    assert prepared.promoted_footprint is None
    assert (prepared.payload_marketplace is not None) is expect_sync


def test_prepare_suite_recovers_interrupted_main_marketplace_through_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted main-marketplace mirror bypasses only pre-sync inventory and heals via prepare_suite()."""
    from worktree_manager import main_marketplace
    from test_main_marketplace import _make_promoted_repo

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    suite_root = tmp_path / ".copilot-extensions"
    suite_root.mkdir(parents=True)
    (suite_root / "install-footprint").write_text("new\n", encoding="utf-8")
    monkeypatch.setattr("worktree_manager.application_footprints.install_footprint", lambda *_a, **_kw: "new")
    monkeypatch.setattr(main_marketplace, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(update, "configured_source", lambda: config.RuntimeSource("marketplace"))
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(update, "default_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    selection = config.RuntimeSource("main", repo=str(repo))
    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2), suite_root=suite_root,
    )
    marker = target / main_marketplace.IN_PROGRESS_MARKER_NAME
    marker.write_text('{"interrupted": true}\n', encoding="utf-8")
    assert main_marketplace.has_interrupted_mirror(suite_root)

    seen_inventory_disable: list[str | None] = []
    doc = {
        "contract": 1,
        "entries": [
            {"id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal", "enabled": "yes",
             "installed": True, "payload": "1.0.0", "selected": "1.0.0", "running": "",
             "source": "main", "updatable": True, "limitation": ""},
        ],
        "runtime_sources": {
            "schema": update.SCHEMA,
            "version": update.CONTRACT,
            "application_footprint_targeting": 1,
            "application_profiles": {},
        },
    }

    def fake_run_json(_project: Any, _args: list[str], **kwargs: Any) -> dict[str, Any]:
        env = kwargs.get("environment") or {}
        seen_inventory_disable.append(env.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE"))
        if env.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") != "1":
            raise ec.EngineError("simulated promoted_marketplace_scope failure on interrupted mirror")
        return doc

    @contextmanager
    def fake_acquire(_sel: config.RuntimeSource, **_kw: Any) -> Iterator[ResolvedSource]:
        yield ResolvedSource(selection, repo, c2, t2, c2, c2)

    def fake_prepare(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any,
    ) -> dict[str, Path]:
        return {name: output / "profiles" / name / "snapshot" for name in names}

    monkeypatch.setattr(ec, "run_json", fake_run_json)
    monkeypatch.setattr(update, "acquire", fake_acquire)
    monkeypatch.setattr(update, "prepare_applications", fake_prepare)

    prepared = update.prepare_suite(None, [])
    assert seen_inventory_disable == ["1"]
    assert not marker.exists()
    assert prepared.promoted_footprint is None
    assert prepared.payload_marketplace == target
    assert json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))["commit"] == c2


def test_payload_marketplace_handoff_preserves_manager_isolation_and_engine_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """payload_marketplace passes OVERRIDE_ENV to engine passthrough without redirecting Manager self-update."""
    from worktree_manager import manager_update_check, self_install, update_orchestration

    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    mp = tmp_path / ".copilot-extensions" / "main-marketplace"
    mp.mkdir(parents=True)
    prepared = update.PreparedSuite(
        arguments=["--runtime-sources", "{}"],
        engine_command=["selected-engine"],
        promoted_footprint=None,
        payload_marketplace=mp,
    )

    manager_env_seen: dict[str, str | None] = {}
    captured_child_env: dict[str, str] = {}

    def fake_self_update(*, dry_run: bool = False) -> self_install.SelfUpdateResult:
        assert dry_run is False
        manager_env_seen["override"] = os.environ.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT")
        manager_env_seen["disable"] = os.environ.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE")
        return self_install.SelfUpdateResult(action="already-current", version="1.0.0", reason="")

    def fake_subprocess_run(_cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        captured_child_env.update(kwargs["env"])
        return SimpleNamespace(returncode=0)

    class _FakeRun:
        def child_environment(self, env: dict[str, str] | None = None) -> dict[str, str]:
            return dict(os.environ if env is None else env)

        @contextmanager
        def self_update_phase(self) -> Iterator[None]:
            yield

        def say(self, *_a: Any, **_kw: Any) -> None:
            pass

        def record_self_update(self, *_a: Any, **_kw: Any) -> None:
            pass

        def record_engine_error(self, *_a: Any, **_kw: Any) -> None:
            pass

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(update, "prepare_suite", lambda *_a, **_kw: prepared)
    monkeypatch.setattr(self_install, "self_update", fake_self_update)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr("worktree_manager.picker_review.require_writable", lambda: None)
    monkeypatch.setattr("worktree_manager.engine_toolchain_context.require_context", lambda *_a, **_kw: None)
    monkeypatch.setattr("worktree_manager.engine_update_process.subprocess.run", fake_subprocess_run)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "isolated-test")

    rc = update_orchestration.run_update_steps([], _FakeRun(), version="1.0.0")  # type: ignore[arg-type]
    assert rc == 0
    assert manager_env_seen == {"override": None, "disable": "1"}
    assert captured_child_env.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT") == str(mp)
    assert "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE" not in captured_child_env


def test_e22_repair_application_engine_uses_1800s_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E22: _repair_application_engine gives prepare_footprint + install an 1800s budget (not 300s)."""
    from worktree_manager import (
        application_footprints, footprint_migration_shims, runtime_source_prepare, update_bootstrap,
    )

    home = tmp_path / "home"
    app_root = home / ".copilot-extensions" / "apps" / "agent-worktrees"
    app_root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(self_install, "default_root", lambda: tmp_path / "manager")
    monkeypatch.setattr(runtime_source_prepare, "preparer", lambda: tmp_path / "preparer")
    monkeypatch.setattr("time.monotonic", lambda: 2000.0)

    captured: dict[str, float] = {}

    def fake_prepare(_tool: Any, _rs: Any, _out: Path, **kwargs: Any) -> Path:
        captured["prepare"] = kwargs["deadline"]
        return tmp_path / "footprint"

    planned = SimpleNamespace(name="agent-worktrees", version="1.0.0", root=app_root)
    monkeypatch.setattr(runtime_source_prepare, "prepare_footprint", fake_prepare)
    monkeypatch.setattr(application_footprints, "plan", lambda *_a, **_kw: (planned,))
    monkeypatch.setattr(application_footprints, "select_generation", lambda app, _prev, **kw: app)

    def fake_install(_apps: Any, *, stage: bool, deadline: float) -> None:
        assert stage is False
        captured["install"] = deadline
        (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    monkeypatch.setattr(application_footprints, "install", fake_install)
    monkeypatch.setattr(footprint_migration_shims, "install", lambda _h: {"status": "installed"})

    res = update_bootstrap._repair_application_engine(SimpleNamespace(), {})  # type: ignore[arg-type]
    assert res.exit_code == 0
    assert captured == {"prepare": 3800.0, "install": 3800.0}


def test_prepare_suite_skips_retired_runtime_plugins_in_target_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading across a runtime retirement omits payload-only plugins from prepare_applications."""
    enable()
    checkout = tmp_path / "checkout"
    for name, has_pyproject, scope in (
        ("agent-worktrees", True, "universal"),
        ("agent-bridge", True, "universal"),
        ("budget-guidance", False, None),
        ("retired-explicit-none", False, "none"),
        ("broken-universal-no-pyproject", False, "universal"),
    ):
        plugin_dir = checkout / "plugins" / name
        plugin_dir.mkdir(parents=True)
        manifest: dict[str, Any] = {"name": name, "version": "1.0.0"}
        if scope is not None:
            manifest["runtimeScope"] = scope
        (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        if has_pyproject:
            (plugin_dir / "pyproject.toml").write_text("[project]\nname = 'pkg'\n", encoding="utf-8")

    # Root-declared extra Python project is preserved even without plugins/<name>/pyproject.toml.
    (checkout / "pyproject.toml").write_text(
        '[tool.copilot-extensions.python-projects]\n"custom-app" = "apps/custom-app"\n',
        encoding="utf-8",
    )
    custom_plugin = checkout / "plugins" / "custom-app"
    custom_plugin.mkdir(parents=True)
    (custom_plugin / "plugin.json").write_text(json.dumps({"name": "custom-app"}), encoding="utf-8")

    doc = inventory(
        "agent-worktrees",
        "agent-bridge",
        "budget-guidance",
        "retired-explicit-none",
        "broken-universal-no-pyproject",
        "custom-app",
        "unknown-plugin",
    )
    doc["runtime_sources"]["application_profiles"] = {
        "budget-guidance": {
            "selection": {
                "schema": "copilot-extensions.runtime-application-profile",
                "version": 1,
                "plugin": "budget-guidance",
                "runtime_root": str(tmp_path / "apps" / "budget-guidance"),
                "profile": "default",
                "extras": ["retired-extra"],
            },
        },
    }
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")

    @contextmanager
    def fake_acquire(selection: config.RuntimeSource, **_kw: Any) -> Iterator[ResolvedSource]:
        yield ResolvedSource(selection, checkout, "a" * 40, "b" * 40, "a" * 40, "e" * 40)

    seen_names: list[tuple[str, ...]] = []
    seen_extras: list[dict[str, tuple[str, ...]]] = []

    def fake_prepare(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **kwargs: Any,
    ) -> dict[str, Path]:
        seen_names.append(names)
        seen_extras.append(dict(kwargs["extras"]))
        return {name: output / "profiles" / name / "snapshot" for name in names}

    monkeypatch.setattr(update, "acquire", fake_acquire)
    monkeypatch.setattr(update, "prepare_applications", fake_prepare)

    prepared = update.prepare_suite(None, [])
    expected = (
        "agent-bridge",
        "agent-worktrees",
        "broken-universal-no-pyproject",
        "custom-app",
        "unknown-plugin",
    )
    assert seen_names == [expected]
    assert seen_extras == [{}]
    packet = json.loads(prepared.arguments[prepared.arguments.index("--runtime-sources") + 1])
    assert tuple(sorted(packet["sources"])) == expected
    assert "budget-guidance" not in packet["sources"]
    assert "retired-explicit-none" not in packet["sources"]


def test_prepare_suite_local_promotion_skips_retired_runtime_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local-promotion upgrades also omit plugins whose runtime was retired in the promoted marketplace."""
    enable()
    leased_target = tmp_path / "local-promotion"
    mp = leased_target / "marketplace"
    for name, scope in (("agent-worktrees", "universal"), ("agent-bridge", "universal"), ("budget-guidance", None)):
        plugin_dir = mp / "plugins" / name
        plugin_dir.mkdir(parents=True)
        manifest: dict[str, Any] = {"name": name, "version": "1.0.0"}
        if scope is not None:
            manifest["runtimeScope"] = scope
        (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    metadata = {
        "kind": "local-promotion",
        "manifest": {
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "main_seed": "e" * 40,
            "marketplace_dir": "marketplace",
            "applications": {
                "agent-worktrees": {"component": "agent-worktrees"},
                "agent-bridge": {"component": "agent-bridge"},
            },
        },
    }

    @contextmanager
    def fake_lease(*_a: Any, **_kw: Any) -> Iterator[tuple[Path, dict[str, Any], Path]]:
        yield leased_target, metadata, leased_target

    doc = inventory("agent-worktrees", "agent-bridge", "budget-guidance")
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")
    monkeypatch.setattr(update, "resolve_leased_promoted_override", fake_lease)
    monkeypatch.setattr("worktree_manager.promoted_footprint.promoted_marketplace_dir", lambda _d, _m: mp)

    seen_names: list[tuple[str, ...]] = []

    def fake_prepare_local(
        _tool: Path, _target: Path, names: tuple[str, ...], output: Path, **_kw: Any,
    ) -> dict[str, Path]:
        seen_names.append(names)
        return {name: output / "profiles" / name / "snapshot" for name in names}

    monkeypatch.setattr(update, "prepare_local_applications", fake_prepare_local)

    prepared = update.prepare_suite(None, [])
    assert seen_names == [("agent-bridge", "agent-worktrees")]
    packet = json.loads(prepared.arguments[prepared.arguments.index("--runtime-sources") + 1])
    assert tuple(sorted(packet["sources"])) == ("agent-bridge", "agent-worktrees")
    assert "budget-guidance" not in packet["sources"]


def test_prepare_suite_reads_retirement_from_selected_commit_not_stale_checkout_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cached checkout HEAD predates retirement, filtering inspects resolved.commit without moving HEAD."""
    enable()
    repo = tmp_path / "cached-repo"
    repo.mkdir()

    def git(*args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True, capture_output=True, text=True, encoding="utf-8",
        )
        return res.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")

    # Commit 1 (left checked out as HEAD): budget-guidance still has pyproject.toml and runtimeScope.
    for name in ("agent-worktrees", "agent-bridge", "budget-guidance"):
        pdir = repo / "plugins" / name
        pdir.mkdir(parents=True)
        (pdir / "plugin.json").write_text(
            json.dumps({"name": name, "version": "1.0.0", "runtimeScope": "universal"}),
            encoding="utf-8",
        )
        (pdir / "pyproject.toml").write_text(f"[project]\nname = '{name}'\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "pre-retirement")
    pre_commit = git("rev-parse", "HEAD")

    # Commit 2 on a separate branch: budget-guidance retires its Python runtime, then checkout returns to commit 1.
    git("checkout", "-b", "post-retirement")
    (repo / "plugins" / "budget-guidance" / "pyproject.toml").unlink()
    (repo / "plugins" / "budget-guidance" / "plugin.json").write_text(
        json.dumps({"name": "budget-guidance", "version": "1.0.1"}),
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-m", "retire budget-guidance runtime")
    post_commit = git("rev-parse", "HEAD")
    post_tree = git("rev-parse", f"{post_commit}^{{tree}}")
    git("checkout", "main")

    # Confirm stale checkout HEAD still has the pre-retirement files on disk.
    assert git("rev-parse", "HEAD") == pre_commit
    assert (repo / "plugins" / "budget-guidance" / "pyproject.toml").is_file()

    doc = inventory("agent-worktrees", "agent-bridge", "budget-guidance")
    # Also include a profile-error row for the retired plugin to verify filtering precedes profile validation.
    doc["runtime_sources"]["application_profiles"] = {
        "budget-guidance": {"error": "owned profile query unavailable"},
    }
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")

    @contextmanager
    def fake_acquire(selection: config.RuntimeSource, **_kw: Any) -> Iterator[ResolvedSource]:
        yield ResolvedSource(selection, repo, post_commit, post_tree, post_commit, post_commit)

    seen_names: list[tuple[str, ...]] = []

    def fake_prepare(
        _tool: Path, _resolved: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any,
    ) -> dict[str, Path]:
        seen_names.append(names)
        return {name: output / "profiles" / name / "snapshot" for name in names}

    monkeypatch.setattr(update, "acquire", fake_acquire)
    monkeypatch.setattr(update, "prepare_applications", fake_prepare)

    prepared = update.prepare_suite(None, [])
    assert git("rev-parse", "HEAD") == pre_commit
    assert seen_names == [("agent-bridge", "agent-worktrees")]
    packet = json.loads(prepared.arguments[prepared.arguments.index("--runtime-sources") + 1])
    assert tuple(sorted(packet["sources"])) == ("agent-bridge", "agent-worktrees")
    assert "budget-guidance" not in packet["sources"]


def test_prepare_suite_local_promotion_ignores_profile_error_for_retired_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profile errors on a retired plugin do not abort local-promotion preparation."""
    enable()
    leased_target = tmp_path / "local-promotion-err"
    mp = leased_target / "marketplace"
    for name, scope in (("agent-worktrees", "universal"), ("budget-guidance", None)):
        plugin_dir = mp / "plugins" / name
        plugin_dir.mkdir(parents=True)
        manifest: dict[str, Any] = {"name": name, "version": "1.0.0"}
        if scope is not None:
            manifest["runtimeScope"] = scope
        (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")

    metadata = {
        "kind": "local-promotion",
        "manifest": {
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "main_seed": "e" * 40,
            "marketplace_dir": "marketplace",
            "applications": {"agent-worktrees": {"component": "agent-worktrees"}},
        },
    }

    @contextmanager
    def fake_lease(*_a: Any, **_kw: Any) -> Iterator[tuple[Path, dict[str, Any], Path]]:
        yield leased_target, metadata, leased_target

    doc = inventory("agent-worktrees", "budget-guidance")
    doc["runtime_sources"]["application_profiles"] = {
        "budget-guidance": {"error": "owned profile query unavailable"},
    }
    monkeypatch.setattr(ec, "engine_base_command", lambda: ["selected-engine"])
    monkeypatch.setattr(ec, "run_json", lambda *_a, **_kw: doc)
    monkeypatch.setattr(update, "_preparer", lambda: tmp_path / "trusted-preparer")
    monkeypatch.setattr(update, "resolve_leased_promoted_override", fake_lease)
    monkeypatch.setattr("worktree_manager.promoted_footprint.promoted_marketplace_dir", lambda _d, _m: mp)
    monkeypatch.setattr(
        update,
        "prepare_local_applications",
        lambda _tool, _target, names, output, **_kw: {
            name: output / "profiles" / name / "snapshot" for name in names
        },
    )

    prepared = update.prepare_suite(None, [])
    packet = json.loads(prepared.arguments[prepared.arguments.index("--runtime-sources") + 1])
    assert tuple(sorted(packet["sources"])) == ("agent-worktrees",)
    assert "budget-guidance" not in packet["sources"]


def test_prepare_applications_discards_failed_output_directory_without_touching_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed or timed-out application preparation removes its own partial output directory."""
    from types import SimpleNamespace
    from worktree_manager import runtime_source_prepare as rsp

    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    tool = tool_dir / "prepare.py"
    tool.write_text("# stub\n", encoding="utf-8")
    (tool_dir / "local_install_source.py").write_text("# stub\n", encoding="utf-8")

    apps_dir = tmp_path / "runtime-sources" / "applications"
    output = apps_dir / "failed-run-uuid"
    sibling = apps_dir / "good-sibling-uuid"
    sibling.mkdir(parents=True)
    (sibling / "keep.txt").write_text("keep", encoding="utf-8")

    def fake_run_owned(*_args: Any, **_kwargs: Any) -> Any:
        (output / "source").mkdir(parents=True, exist_ok=True)
        readonly = output / "source" / "partial.bin"
        readonly.write_bytes(b"partial-build")
        os.chmod(readonly, 0o444)
        raise subprocess.TimeoutExpired(["local_install_source.py"], 1800)

    fake_engine = SimpleNamespace(
        _select_uv_executable=lambda path: path,
        _native_retained_path=lambda p: str(p),
        run_owned=fake_run_owned,
    )
    monkeypatch.setattr(rsp, "_runtime_installer", lambda: SimpleNamespace(engine=fake_engine))
    resolved = ResolvedSource(
        config.RuntimeSource("main"), tmp_path / "src", "a" * 40, "b" * 40, "a" * 40, "a" * 40,
    )
    with pytest.raises(ValueError, match="Complete-application preparation failed"):
        rsp.prepare_applications(
            tool, resolved, ("agent-worktrees",), output,
            deadline=time.monotonic() + 60, uv=Path("uv"),
        )
    assert not output.exists()
    assert (sibling / "keep.txt").read_text(encoding="utf-8") == "keep"

    # Pre-existing output directory is refused before launch and survives intact.
    existing = apps_dir / "existing-good-uuid"
    existing.mkdir(parents=True)
    (existing / "snapshot.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="already exists"):
        rsp.prepare_applications(
            tool, resolved, ("agent-worktrees",), existing,
            deadline=time.monotonic() + 60, uv=Path("uv"),
        )
    assert (existing / "snapshot.json").read_text(encoding="utf-8") == "{}"

    # Symlink output refuses traversal and preserves the external target.
    external = tmp_path / "external-target"
    external.mkdir()
    (external / "precious.txt").write_text("safe", encoding="utf-8")
    link_output: Path | None = apps_dir / "linked-uuid"
    try:
        assert link_output is not None
        link_output.symlink_to(external, target_is_directory=True)
    except OSError:
        link_output = None
    if link_output is not None:
        rsp._discard_failed_output(link_output, native=str)
        assert (external / "precious.txt").read_text(encoding="utf-8") == "safe"

    # Cleanup permission/open failure never masks the original preparation error.
    locked_output = apps_dir / "locked-uuid"
    locked_output.mkdir(parents=True)
    monkeypatch.setattr("agent_procutil.scratch.remove_scratch", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied")))
    rsp._discard_failed_output(locked_output, native=str)
    assert locked_output.exists()

    # _repair_application_engine passes a fresh non-existing output path under its staging tempdir.
    from worktree_manager import update_bootstrap

    repair_outputs: list[Path] = []
    monkeypatch.setattr("worktree_manager.self_install.default_root", lambda: tmp_path / "mgr-root")
    monkeypatch.setattr("worktree_manager.runtime_source_prepare.preparer", lambda: tool)

    def fake_prepare_fp(_tool: Path, _src: ResolvedSource, out: Path, **_kw: Any) -> Path:
        assert not out.exists()
        repair_outputs.append(out)
        return out / "footprint"

    monkeypatch.setattr("worktree_manager.runtime_source_prepare.prepare_footprint", fake_prepare_fp)
    monkeypatch.setattr(
        update_bootstrap, "_install_repaired_engine_footprint",
        lambda fp, _env, **_kw: update_bootstrap.RepairResult(True, None),
    )
    res = update_bootstrap._repair_application_engine(resolved, {})
    assert len(repair_outputs) == 1 and repair_outputs[0].name == "output"
    assert res == update_bootstrap.RepairResult(True, None)



