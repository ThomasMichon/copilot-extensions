"""Real uv front-door controls; no production application or service is installed."""
from __future__ import annotations

import base64
import csv
import hashlib
import importlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "installer-engine"))
import runtime_application_install
from runtime_application_binstubs import global_binstubs, slot_binstubs, write_slot_binstubs
from runtime_application_project import emit, install_callbacks

install_source: ModuleType = vars(importlib.import_module("local_install_profile"))["source_inputs"]
from installer_wheel_snapshot import retain_wheel_inputs

engine = install_source.engine


@pytest.mark.skipif(os.name != "nt", reason="native Windows path-length boundary")
@pytest.mark.parametrize("length", [251, 259])
@pytest.mark.parametrize("fail_replace", [False, True])
def test_application_atomic_write_preserves_ordinary_destination_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, length: int, fail_replace: bool,
) -> None:
    root = Path(str(tmp_path).removeprefix("\\\\?\\"))
    name = "versioned_runtime_construction.py"
    directory = root / ("p" * (length - len(str(root / name)) - 1))
    directory.mkdir()
    destination = directory / name
    assert len(str(destination)) == length
    destination.write_bytes(b"incumbent")
    temporary_paths: list[Path] = []
    mkstemp = tempfile.mkstemp

    def create(**options: Any) -> tuple[int, str]:
        descriptor, filename = mkstemp(**options)
        temporary_paths.append(Path(filename))
        return descriptor, filename

    monkeypatch.setattr(tempfile, "mkstemp", create)

    if fail_replace:
        def refuse(_source: Path, _destination: Path) -> None:
            raise PermissionError("fixture replacement refused")

        monkeypatch.setattr(os, "replace", refuse)
        with pytest.raises(PermissionError, match="fixture replacement refused"):
            runtime_application_install._write(destination, b"incoming")
    else:
        runtime_application_install._write(destination, b"incoming")

    assert destination.read_bytes() == (b"incumbent" if fail_replace else b"incoming")
    assert list(directory.iterdir()) == [destination]
    assert len(temporary_paths) == 1
    assert len(str(temporary_paths[0])) < 260


@pytest.mark.parametrize("abi,target", [
    ("win32", "x86"),
    ("win_amd64", "x86_64"),
    ("win_arm64", "aarch64"),
])
@pytest.mark.parametrize("implementation", [None, "cpython"])
def test_emitted_launchers_follow_interpreter_abi_not_host_machine(
    tmp_path: Path, abi: str, target: str, implementation: None | str,
) -> None:
    from packaging.markers import Marker

    wheel = tmp_path / "fixture_app-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture")
    environment = {
        "sys_platform": "win32", "platform_machine": "AMD64", "python_full_version": "3.13.0",
        **({"implementation_name": implementation} if implementation is not None else {}),
    }
    original = dict(environment)
    application = emit(
        tmp_path / "application", distribution="fixture-app", version="1.0.0",
        requires_python=">=3.13", commands={"fixture-app": "fixture_app:main"},
        wheels={"fixture-app": wheel},
        target_environment=environment,
        target_tags=[f"cp313-cp313-{abi}", "py3-none-any"],
    )
    assert (application / ".python-version").read_text(encoding="utf-8") == (
        f"{implementation or 'cpython'}-3.13.0-windows-{target}-none\n"
    )
    for name in ("install.ps1", "install.cmd", "install.sh"):
        launcher = (application / name).read_text(encoding="utf-8")
        assert f"cpython-3.13.0-windows-{target}-none" in launcher
        assert "--compile-bytecode" in launcher
        assert "pyvenv.cfg" in launcher
        assert "--python-platform" not in launcher
    for name in ("fixture-app.ps1", "fixture-app.cmd", "fixture-app.sh"):
        launcher = (application / name).read_text(encoding="utf-8")
        assert "--python-platform" not in launcher
        assert ".venv" in launcher
    constraints = next(
        line.removeprefix("environments = ")
        for line in (application / "pyproject.toml").read_text(encoding="utf-8").splitlines()
        if line.startswith("environments = ")
    )
    assert json.loads(constraints) == ["sys_platform == 'win32' and platform_machine == 'AMD64'"]
    marker = Marker(json.loads(constraints)[0])
    assert marker.evaluate({"sys_platform": "win32", "platform_machine": "AMD64"})
    assert not marker.evaluate({"sys_platform": "win32", "platform_machine": "aarch64"})
    assert not marker.evaluate({"sys_platform": "linux", "platform_machine": "AMD64"})
    assert environment == original


def test_linux_application_keeps_plain_python_request_and_exact_marker_constraints(tmp_path: Path) -> None:
    wheel = tmp_path / "fixture_app-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture")
    environment = {
        "sys_platform": "linux", "platform_machine": "aarch64", "python_full_version": "3.13.0",
        "implementation_name": "pypy",
    }
    original = dict(environment)
    application = emit(
        tmp_path / "application", distribution="fixture-app", version="1.0.0",
        requires_python=">=3.13", commands={"fixture-app": "fixture_app:main"},
        wheels={"fixture-app": wheel}, target_environment=environment, target_tags=["py3-none-any"],
    )
    assert (application / ".python-version").read_text(encoding="utf-8") == "3.13.0\n"
    assert "sys_platform == 'linux' and platform_machine == 'aarch64'" in (
        application / "pyproject.toml"
    ).read_text(encoding="utf-8")
    for name in ("fixture-app.ps1", "fixture-app.cmd", "fixture-app.sh",
                 "install.ps1", "install.cmd", "install.sh"):
        assert "--python-platform" not in (application / name).read_text(encoding="utf-8")
    assert environment == original


@pytest.mark.parametrize("tags", [None, ["py3-none-any"], ["cp313-cp313-win32", "cp313-cp313-win_amd64"]])
def test_windows_application_refuses_missing_or_ambiguous_interpreter_abi(tmp_path: Path, tags: None | list[str]) -> None:
    with pytest.raises(ValueError, match="unambiguous Windows Python ABI"):
        emit(
            tmp_path / "application", distribution="fixture-app", version="1.0.0",
            requires_python=">=3.13", commands={"fixture-app": "fixture_app:main"}, wheels={},
            target_environment={"sys_platform": "win32", "platform_machine": "AMD64"},
            target_tags=tags,
        )
    assert not (tmp_path / "application").exists()


def test_removal_refuses_a_bound_short_slot_before_inspecting_publication(
    removal_plan_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = removal_plan_fixture
    reader = engine.runtime._runtime_component("_short_runtime_slot")
    logical = "2.0+source.fixture"
    slot = fixture.slot.with_name(reader.short_runtime_name(logical))
    slot.mkdir()
    (slot / reader.SHORT_RUNTIME_OWNERSHIP_FILE).write_text(json.dumps({
        "schema": "copilot-extensions.runtime-slot-ownership",
        "version": 1,
        "runtime": {"root": str(slot), "version": logical},
    }), encoding="utf-8")
    assert reader.short_runtime_version_for_selection(slot) == logical
    assert not (slot / "install-success.json").exists()

    def forbid_publication(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A short slot without publication evidence reached publication inspection")

    before = {
        path: path.read_bytes()
        for root in (fixture.root, fixture.global_bin)
        for path in root.rglob("*")
        if path.is_file()
    }
    monkeypatch.setattr(runtime_application_install, "publication_directory", forbid_publication)
    with pytest.raises(ValueError, match="requires an absolute numbered version slot"):
        runtime_application_install.plan_application_removal(
            slot, component="fixture-app", global_bin=fixture.global_bin,
        )
    after = {
        path: path.read_bytes()
        for root in (fixture.root, fixture.global_bin)
        for path in root.rglob("*")
        if path.is_file()
    }
    assert after == before


@pytest.mark.parametrize("damage", [
    "none", "missing", "extra", "bytes", "directory", "deadline", "permission",
])
def test_application_wheel_copy_damage_requires_distinct_repair_not_deadline_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    from installer_wheel_inputs import WheelDeadlineError
    content = b"fixture wheel bytes"
    wheels = tmp_path / "wheels"
    if damage != "missing":
        wheels.mkdir()
        path = wheels / "fixture.whl"
        if damage == "directory":
            path.mkdir()
        else:
            path.write_bytes(b"damaged" if damage == "bytes" else content)
        if damage == "extra":
            (wheels / "unexpected.whl").write_bytes(content)
    inputs = SimpleNamespace(
        distributions=[("fixture", "1.0", "fixture.whl", "sha256:" + hashlib.sha256(content).hexdigest())],
        deadline=0 if damage == "deadline" else time.monotonic() + 30,
    )
    if damage == "permission":
        def denied(_path: Path) -> None:
            raise PermissionError("fixture permission denied")
        monkeypatch.setattr(sys.modules[engine.verify_application_wheels.__module__], "_open", denied)
    if damage == "none":
        engine.verify_application_wheels(inputs, tmp_path)
    else:
        failure = {
            "deadline": WheelDeadlineError, "permission": PermissionError,
        }.get(damage, engine.HealthRepairRequired)
        with pytest.raises(failure):
            engine.verify_application_wheels(inputs, tmp_path)


@pytest.mark.parametrize("variant", ["cp313d", "cp313t"])
def test_windows_application_refuses_variants_even_with_standard_compatibility_tags(tmp_path: Path, variant: str) -> None:
    with pytest.raises(ValueError, match="standard CPython target"):
        emit(
            tmp_path / "application", distribution="fixture-app", version="1.0.0",
            requires_python=">=3.13", commands={"fixture-app": "fixture_app:main"}, wheels={},
            target_environment={
                "sys_platform": "win32", "platform_machine": "AMD64",
                "python_full_version": "3.13.0", "implementation_name": "cpython",
            },
            target_tags=[f"cp313-{variant}-win_amd64", "cp313-cp313-win_amd64", "py3-none-any"],
        )
    assert not (tmp_path / "application").exists()


def test_windows_application_refuses_non_cpython_target(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="standard CPython target"):
        emit(
            tmp_path / "application", distribution="fixture-app", version="1.0.0",
            requires_python=">=3.13", commands={"fixture-app": "fixture_app:main"}, wheels={},
            target_environment={
                "sys_platform": "win32", "platform_machine": "AMD64",
                "python_full_version": "3.13.0", "implementation_name": "pypy",
            },
            target_tags=["cp313-cp313-win_amd64", "py3-none-any"],
        )
    assert not (tmp_path / "application").exists()


@pytest.fixture
def synthetic_user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    if os.name == "nt":
        monkeypatch.setenv("HOMEDRIVE", home.drive)
        monkeypatch.setenv("HOMEPATH", str(home)[len(home.drive):])
    return home


@pytest.fixture
def install_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_user_home: Path,
) -> SimpleNamespace:
    root = tmp_path / "root"
    slot = root / "versions" / "2.0"
    (slot / ".venv").mkdir(parents=True)
    (slot / ".venv" / "pyvenv.cfg").write_text("fixture", encoding="utf-8")
    (root / "current-version").write_bytes(b"1.0\n")
    (root / "last-known-good").write_bytes(b"0.9\n")
    record = {
        "name": "fixture-app", "module": "fixture_app", "commands": ["fixture-app"],
        "root_environment": "FIXTURE_APP_HOME", "default_directory": ".fixture-app",
        "setup": [], "start": ["--start"], "construction": {"payload_hash": "fixture"},
    }
    (slot / "application.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    actual_is_complete = engine.runtime.is_complete
    monkeypatch.setattr(engine.runtime, "is_complete", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        runtime_application_install, "_resources", lambda _slot: (engine.runtime, engine),
    )

    @contextmanager
    def qualified(*_: Any, **_kwargs: Any) -> Iterator[Any]:
        yield engine.runtime, lambda: None

    monkeypatch.setattr(runtime_application_install, "_qualified", qualified)
    original_load = runtime_application_install._load
    binstubs = ModuleType("fixture_application_binstubs")
    setattr(binstubs, "global_binstubs", global_binstubs)

    def load(path: Path, name: str) -> ModuleType:
        return binstubs if name == "_application_binstubs" else original_load(path, name)

    monkeypatch.setattr(runtime_application_install, "_load", load)
    return SimpleNamespace(
        root=root, slot=slot, global_bin=root / "global", record=record,
        default_bin=synthetic_user_home / ".local" / "bin",
        publication=engine.runtime._runtime_component("versioned_runtime_publication"),
        actual_is_complete=actual_is_complete,
    )


@pytest.fixture
def removal_plan_fixture(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    fixture = install_transaction
    monkeypatch.setattr(sys, "prefix", str(fixture.root.parent / "external-environment"))
    fixture.global_bin.mkdir()
    for path, content in runtime_application_install._global_replacements(
        fixture.slot, fixture.record, fixture.global_bin,
    ).items():
        path.write_bytes(content)
    for name in ("current-version", "last-known-good"):
        (fixture.root / name).write_bytes((fixture.slot.name + "\n").encode())
    fixture.association = SimpleNamespace(
        identity=SimpleNamespace(plugin="fixture-app"),
        inputs={"payload_hash": "a" * 64}, receipt={"lock_id": "sha256:" + "b" * 64},
    )
    fixture.checks = []
    monkeypatch.setattr(
        runtime_application_install, "_construction_inputs",
        lambda *_args: fixture.association,
    )
    monkeypatch.setattr(
        runtime_application_install, "_inspect_application_wheels",
        lambda *_args: fixture.checks.append("wheels"),
    )
    monkeypatch.setattr(
        runtime_application_install, "_unchanged_application",
        lambda *_args: fixture.checks.append("unchanged"),
    )
    monkeypatch.setattr(
        engine.runtime, "require_immutable_environment",
        lambda *_args: fixture.checks.append("immutable"),
    )
    return fixture


def test_removal_plan_requires_actual_source_and_exact_owned_publications_without_effects(
    removal_plan_fixture: SimpleNamespace,
) -> None:
    fixture = removal_plan_fixture
    before = {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()}
    plan = runtime_application_install.plan_application_removal(
        fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
    )
    assert plan.slot == fixture.slot and plan.root == fixture.root
    assert plan.component == "fixture-app"
    assert plan.payload_hash == "a" * 64
    assert plan.profile_lock_id == "sha256:" + "b" * 64
    assert {path for path, _content in plan.publications} == {
        *fixture.global_bin.iterdir(),
        fixture.root / "current-version", fixture.root / "last-known-good",
    }
    assert all(path.read_bytes() == content for path, content in plan.publications)
    assert fixture.checks == ["wheels", "immutable", "unchanged"]
    assert {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("damage", [
    "relative", "traversal", "slot-name", "helper-inside", "interpreter-inside",
    "prefix-inside", "component", "incomplete", "current", "rollback",
    "foreign-command", "missing-command", "command-directory", "expired",
])
def test_removal_plan_refuses_unowned_or_self_removing_inputs_before_effects(
    removal_plan_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    fixture = removal_plan_fixture
    slot = fixture.slot
    if damage == "relative":
        slot = Path("versions") / slot.name
    elif damage == "traversal":
        slot = slot.parent / "not-the-slot" / ".." / slot.name
    elif damage == "slot-name":
        moved = slot.with_name("dev")
        slot.rename(moved)
        slot = moved
    elif damage == "helper-inside":
        component = Path(runtime_application_install.__file__).with_name(
            "runtime_application_qualification.py",
        )
        (slot / "runtime").mkdir()
        shutil.copyfile(component, slot / "runtime" / component.name)
        monkeypatch.setattr(runtime_application_install, "__file__", str(slot / "install.py"))
    elif damage == "interpreter-inside":
        monkeypatch.setattr(sys, "executable", str(slot / ".venv" / "python.exe"))
    elif damage == "prefix-inside":
        monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    elif damage == "component":
        fixture.association.identity.plugin = "different-app"
    elif damage == "incomplete":
        monkeypatch.setattr(engine.runtime, "is_complete", lambda *_args, **_kwargs: False)
    elif damage in {"current", "rollback"}:
        name = "current-version" if damage == "current" else "last-known-good"
        (fixture.root / name).write_bytes(b"another-generation\n")
    elif damage in {"foreign-command", "missing-command", "command-directory"}:
        command = fixture.global_bin / "fixture-app.cmd"
        if damage == "foreign-command":
            command.write_bytes(b"another installation owns this command\n")
        else:
            command.unlink()
            if damage == "command-directory":
                command.mkdir()
    before = {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()}
    with pytest.raises((ValueError, RuntimeError, TimeoutError)):
        runtime_application_install.plan_application_removal(
            slot, component="fixture-app", global_bin=fixture.global_bin,
            deadline=time.monotonic() - 1 if damage == "expired" else time.monotonic() + 30,
        )
    assert {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("changed", ["selector", "launcher", "directory", "command-directory"])
def test_removal_plan_detects_replaced_publications_and_directory_identity(
    removal_plan_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    fixture = removal_plan_fixture
    if changed == "directory":
        def verify(*_args: Any) -> None:
            fixture.slot.rename(fixture.slot.with_name(fixture.slot.name + ".original"))
            fixture.slot.mkdir()
            (fixture.slot / ".venv").mkdir()
            (fixture.slot / "application.json").write_text(json.dumps(fixture.record))
    elif changed == "command-directory":
        def verify(*_args: Any) -> None:
            original = fixture.global_bin.with_name("original-commands")
            fixture.global_bin.rename(original)
            shutil.copytree(original, fixture.global_bin)
    else:
        def verify(*_args: Any) -> None:
            path = (
                fixture.root / "current-version" if changed == "selector"
                else fixture.global_bin / "fixture-app.cmd"
            )
            path.write_bytes(b"concurrent-owner\n")
    monkeypatch.setattr(runtime_application_install, "_unchanged_application", verify)
    with pytest.raises(RuntimeError, match="changed"):
        runtime_application_install.plan_application_removal(
            fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
        )


def test_removal_custody_holds_generation_and_shared_publication_guards(
    removal_plan_fixture: SimpleNamespace,
) -> None:
    fixture = removal_plan_fixture
    plan = runtime_application_install.plan_application_removal(
        fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
    )
    leases = engine.runtime._leases
    with runtime_application_install.application_removal_custody(plan):
        for kind, version, shared in (
            ("construction", fixture.slot.name, False),
            ("retention", fixture.slot.name, True),
            ("publication", "selectors", False),
        ):
            with pytest.raises((leases.RetentionTimeout, leases.ConstructionTimeout)):
                with leases._kernel_lease(
                    fixture.root, version, kind=kind, shared=shared, timeout=0,
                ):
                    pytest.fail("removal custody allowed a competing owner")
        command = fixture.global_bin / "fixture-app.cmd"
        with pytest.raises(leases.RetentionTimeout):
            with leases._kernel_lease(
                command.parent, fixture.publication.group(fixture.root, command),
                kind="publication", shared=False, timeout=0,
            ):
                pytest.fail("removal custody did not serialize shared commands")
        assert all(path.read_bytes() == content for path, content in plan.publications)


def test_removal_custody_refuses_a_live_runtime_reference_without_mutating_publications(
    removal_plan_fixture: SimpleNamespace,
) -> None:
    fixture = removal_plan_fixture
    plan = runtime_application_install.plan_application_removal(
        fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
    )
    leases = engine.runtime._leases
    with leases._kernel_lease(
        fixture.root, fixture.slot.name, kind="retention", shared=True, timeout=0,
    ):
        with pytest.raises(leases.RetentionTimeout):
            with runtime_application_install.application_removal_custody(plan):
                pytest.fail("removal custody admitted a live runtime reference")
        assert all(path.read_bytes() == content for path, content in plan.publications)


@pytest.mark.parametrize("changed", ["selector", "launcher", "source"])
def test_removal_custody_rechecks_the_plan_after_acquiring_guards(
    removal_plan_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    fixture = removal_plan_fixture
    plan = runtime_application_install.plan_application_removal(
        fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
    )
    if changed == "source":
        fixture.association.inputs["payload_hash"] = "c" * 64
    else:
        path = (
            fixture.root / "current-version" if changed == "selector"
            else fixture.global_bin / "fixture-app.cmd"
        )
        path.write_bytes(b"concurrent-owner\n")
    with pytest.raises(RuntimeError):
        with runtime_application_install.application_removal_custody(plan):
            pytest.fail("removal custody admitted changed ownership evidence")


@pytest.fixture
def application_artifacts(tmp_path: Path) -> SimpleNamespace:
    artifacts = importlib.import_module("runtime_application_artifacts")
    slot = tmp_path / "installation" / "versions" / "2.0"
    (slot / ".venv").mkdir(parents=True)
    (slot / ".venv" / "a.txt").write_bytes(b"first original artifact\n")
    (slot / ".venv" / "module.py").write_bytes(b"original application\n")
    binding = {
        "component": "fixture-app", "payload_hash": "a" * 64,
        "profile_lock_id": "sha256:" + "b" * 64,
    }
    return SimpleNamespace(
        owner=artifacts, slot=slot, binding=binding,
        receipt=tmp_path / "external-owner" / "removal.json",
        deadline=time.monotonic() + 30,
    )


@pytest.fixture
def removal_packet_fixture(
    removal_plan_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    fixture = removal_plan_fixture
    artifacts = importlib.import_module("runtime_application_artifacts")
    monkeypatch.setattr(runtime_application_install, "_artifacts", lambda _slot: artifacts)
    for name, content in (
        ("install.py", b"# original application helper\n"),
        ("runtime-source.json", b'{"source":"original"}\n'),
        ("runtime/control.py", b"# original control resource\n"),
        ("wheels/fixture_app-1.0-py3-none-any.whl", b"original profile wheel\n"),
    ):
        path = fixture.slot / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    fixture.deadline = time.monotonic() + 30
    (fixture.slot / ".runtime-bootstrap").mkdir()
    fixture.binding = {
        "component": "fixture-app", "payload_hash": "a" * 64,
        "profile_lock_id": "sha256:" + "b" * 64,
    }
    artifacts.seal_inventory(fixture.slot, fixture.binding, deadline=fixture.deadline)
    fixture.plan = runtime_application_install.plan_application_removal(
        fixture.slot, component="fixture-app", global_bin=fixture.global_bin,
    )
    with runtime_application_install.application_removal_custody(fixture.plan):
        pass
    fixture.packet = fixture.root.parent / "external-removal-packet"
    return fixture


def test_removal_packet_retains_original_controls_publications_and_physical_receipt(
    removal_packet_fixture: SimpleNamespace,
) -> None:
    fixture = removal_packet_fixture
    before = {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()}
    runtime_application_install.prepare_application_removal(
        fixture.plan, fixture.packet, deadline=fixture.deadline,
    )
    retained = runtime_application_install.read_application_removal(
        fixture.packet, deadline=fixture.deadline,
    )
    assert retained == fixture.plan
    for name in (
        "install.py", "application.json", "runtime-source.json", "runtime/control.py",
        "wheels/fixture_app-1.0-py3-none-any.whl",
    ):
        assert (fixture.packet / name).read_bytes() == (fixture.slot / name).read_bytes()
    receipt = json.loads((fixture.packet / "original-cleanup.json").read_bytes())
    assert receipt["binding"] == fixture.binding
    assert receipt["entries"]["runtime/control.py"]["inode"] == (
        fixture.slot / "runtime" / "control.py"
    ).stat().st_ino
    packet = json.loads((fixture.packet / "removal-packet.json").read_bytes())
    assert {row["path"] for row in packet["publications"]} == {
        str(path) for path, _content in fixture.plan.publications
    }
    assert all(row["state"]["inode"] == Path(row["path"]).stat().st_ino
               for row in packet["publications"])
    assert {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()} == before


def test_removal_helper_retains_only_original_controls_before_application_import(
    removal_packet_fixture: SimpleNamespace,
) -> None:
    fixture = removal_packet_fixture
    helper = fixture.root.parent / "external-helper"
    runtime_application_install.retain_application_removal_helper(
        fixture.slot, helper, deadline=fixture.deadline,
    )
    assert runtime_application_install.read_application_removal_helper(
        helper, deadline=fixture.deadline,
    ) == fixture.slot
    assert (helper / "install.py").read_bytes() == (fixture.slot / "install.py").read_bytes()
    assert (helper / "wheels" / "fixture_app-1.0-py3-none-any.whl").is_file()
    assert not (helper / ".venv").exists()
    shutil.rmtree(fixture.slot)
    assert runtime_application_install.read_application_removal_helper(
        helper, deadline=fixture.deadline,
    ) == fixture.slot


@pytest.mark.parametrize("damage", ["inside", "partial", "source", "retained"])
def test_removal_helper_refuses_unsafe_partial_or_changed_controls(
    removal_packet_fixture: SimpleNamespace, damage: str,
) -> None:
    fixture = removal_packet_fixture
    helper = fixture.root.parent / "external-helper"
    if damage == "inside":
        helper = fixture.root / "helper"
    elif damage == "partial":
        helper.mkdir()
    elif damage == "source":
        (fixture.slot / "runtime" / "control.py").write_bytes(b"changed")
    if damage == "retained":
        runtime_application_install.retain_application_removal_helper(
            fixture.slot, helper, deadline=fixture.deadline,
        )
        (helper / "runtime" / "control.py").write_bytes(b"changed")
        with pytest.raises(RuntimeError, match="controls"):
            runtime_application_install.read_application_removal_helper(
                helper, deadline=fixture.deadline,
            )
    else:
        with pytest.raises((ValueError, RuntimeError, FileExistsError)):
            runtime_application_install.retain_application_removal_helper(
                fixture.slot, helper, deadline=fixture.deadline,
            )
        assert not (helper / "removal-helper.json").exists()


def test_project_owned_removal_callback_emits_only_an_opted_in_external_route(tmp_path: Path) -> None:
    callback = "fixture_app.removal:main"
    declaration = {"setup": [], "start": [], "remove": callback}
    assert install_callbacks("fixture-app", metadata={
        "tool": {"copilot-extensions": {"application": declaration}},
    }) == ([], [])
    wheel = tmp_path / "fixture_app-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture")
    slot = emit(
        tmp_path / "application", distribution="fixture-app", version="1.0",
        requires_python=">=3.10", commands={"fixture-app": "fixture_app:main"},
        wheels={"fixture-app": wheel}, setup=[], start=[], remove=callback,
    )
    assert runtime_application_install._application(slot)["remove"] == callback
    for extension in (".ps1", ".cmd", ".sh"):
        assert "--no-project --no-sync" in (slot / ("fixture-app" + extension)).read_text()
        assert "--no-project --no-sync" not in (slot / ("install" + extension)).read_text()


@pytest.mark.parametrize("callback", [None, False, [], "", "fixture", "fixture:bad-name", "fixture:main\n"])
def test_removal_callback_metadata_refuses_nonentrypoints(callback: Any) -> None:
    with pytest.raises(ValueError, match="removal callback"):
        install_callbacks("fixture-app", metadata={
            "tool": {"copilot-extensions": {"application": {
                "setup": [], "start": [], "remove": callback,
            }}},
        })


def test_install_entry_dispatches_removal_without_entering_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    observed = []

    def remove(slot: Path, workspace: Path, **options: Any) -> dict[str, str]:
        observed.append((slot, workspace, options))
        return {"state": "removed"}

    monkeypatch.setattr(runtime_application_install, "run_application_removal", remove)
    monkeypatch.setattr(runtime_application_install, "install", lambda *_a, **_kw: pytest.fail(
        "removal entered target-venv installation",
    ))
    workspace = tmp_path / "external"
    assert runtime_application_install.main([
        "uninstall", "--workspace", str(workspace), "--timeout", "45",
        "--instance-id", "a" * 32,
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "removed"}
    assert len(observed) == 1
    _slot, actual, options = observed[0]
    assert actual == workspace and options["arguments"] == ["--instance-id", "a" * 32]
    assert time.monotonic() < options["deadline"] <= time.monotonic() + 45


def test_removal_packet_preparation_retains_but_does_not_require_retiring_a_live_runtime(
    removal_packet_fixture: SimpleNamespace,
) -> None:
    fixture = removal_packet_fixture
    with engine.runtime._leases._kernel_lease(
        fixture.root, fixture.slot.name, kind="retention", shared=True, timeout=0,
    ):
        runtime_application_install.prepare_application_removal(
            fixture.plan, fixture.packet, deadline=fixture.deadline,
        )
        assert runtime_application_install.read_application_removal(
            fixture.packet, deadline=fixture.deadline,
        ) == fixture.plan


@pytest.mark.parametrize("extended", [
    False, pytest.param(True, marks=pytest.mark.skipif(os.name != "nt", reason="Windows alias")),
])
def test_removal_packet_records_but_never_adopts_application_owned_pending_artifacts(
    removal_packet_fixture: SimpleNamespace, extended: bool,
) -> None:
    fixture = removal_packet_fixture
    owner = importlib.import_module("runtime_application_artifacts")
    pending = fixture.slot / ".runtime-bootstrap" / "service-instance.json"
    pending.write_bytes(b"original application-owned service artifact\n")
    runtime_application_install.prepare_application_removal(
        fixture.plan, fixture.packet, deadline=fixture.deadline,
        pending_artifacts=(owner._native(pending) if extended else pending,),
    )
    receipt = fixture.packet / "original-cleanup.json"
    record = json.loads(receipt.read_bytes())
    assert ".runtime-bootstrap/service-instance.json" not in record["entries"]
    packet = json.loads((fixture.packet / "removal-packet.json").read_bytes())
    assert packet["pending_artifacts"][".runtime-bootstrap/service-instance.json"]["inode"] == (
        pending.stat().st_ino
    )
    before = {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()}
    with pytest.raises(RuntimeError, match="unattributed"):
        owner.remove_from_receipt(
            fixture.slot, fixture.binding, receipt, deadline=fixture.deadline,
        )
    assert {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("damage", ["unlisted", "original", "outside", "duplicate", "directory"])
def test_removal_packet_pending_exception_cannot_adopt_originals_or_unknown_objects(
    removal_packet_fixture: SimpleNamespace, damage: str,
) -> None:
    fixture = removal_packet_fixture
    pending = fixture.slot / ".runtime-bootstrap" / "service-instance.json"
    pending.write_bytes(b"original application-owned service artifact\n")
    paths: tuple[Path, ...] = (pending,)
    if damage == "unlisted":
        (pending.parent / "unattributed.json").write_bytes(b"not declared\n")
    elif damage == "original":
        paths = (fixture.slot / "install.py",)
    elif damage == "outside":
        paths = (fixture.root / "current-version",)
    elif damage == "duplicate":
        paths = (pending, pending)
    else:
        paths = (pending.parent,)
    before = {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()}
    with pytest.raises((OSError, ValueError, RuntimeError)):
        runtime_application_install.prepare_application_removal(
            fixture.plan, fixture.packet, deadline=fixture.deadline, pending_artifacts=paths,
        )
    assert not (fixture.packet / "removal-packet.json").exists()
    assert {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("damage", ["source", "wheel", "resource", "inside", "partial"])
def test_removal_packet_refuses_changed_inputs_or_an_unsafe_destination_before_effects(
    removal_packet_fixture: SimpleNamespace, damage: str,
) -> None:
    fixture = removal_packet_fixture
    path = {
        "source": fixture.slot / "runtime-source.json",
        "wheel": fixture.slot / "wheels" / "fixture_app-1.0-py3-none-any.whl",
        "resource": fixture.slot / "runtime" / "control.py",
    }.get(damage)
    if path is not None:
        path.write_bytes(b"changed input\n")
    if damage == "inside":
        fixture.packet = fixture.root / "removal-packet"
    elif damage == "partial":
        fixture.packet.mkdir()
        (fixture.packet / "install.py").write_bytes(b"partial earlier copy\n")
    before = {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()}
    with pytest.raises((OSError, RuntimeError, ValueError)):
        runtime_application_install.prepare_application_removal(
            fixture.plan, fixture.packet, deadline=fixture.deadline,
        )
    assert not (fixture.packet / "removal-packet.json").exists()
    assert {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("damage", ["incomplete", "resource", "wheel", "receipt", "extra"])
def test_retained_removal_packet_refuses_partial_or_changed_controls_without_fresh_preflight(
    removal_packet_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    fixture = removal_packet_fixture
    runtime_application_install.prepare_application_removal(
        fixture.plan, fixture.packet, deadline=fixture.deadline,
    )
    path = fixture.packet / {
        "incomplete": "removal-packet.json", "resource": "runtime/control.py",
        "wheel": "wheels/fixture_app-1.0-py3-none-any.whl",
        "receipt": "original-cleanup.json", "extra": "unattributed.py",
    }[damage]
    if damage == "incomplete":
        path.unlink()
    else:
        path.write_bytes(b"changed retained input\n")
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("packet recovery attempted a fresh installation preflight")
    monkeypatch.setattr(runtime_application_install, "plan_application_removal", forbidden)
    with pytest.raises((OSError, RuntimeError, ValueError)):
        runtime_application_install.read_application_removal(
            fixture.packet, deadline=fixture.deadline,
        )


def test_retained_removal_packet_keeps_original_evidence_after_slot_and_publications_are_gone(
    removal_packet_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = removal_packet_fixture
    runtime_application_install.prepare_application_removal(
        fixture.plan, fixture.packet, deadline=fixture.deadline,
    )
    original = (fixture.packet / "original-cleanup.json").read_bytes()
    for path, _content in fixture.plan.publications:
        path.unlink()
    shutil.rmtree(fixture.slot)
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("packet recovery attempted a fresh installation preflight")
    monkeypatch.setattr(runtime_application_install, "plan_application_removal", forbidden)
    assert runtime_application_install.read_application_removal(
        fixture.packet, deadline=fixture.deadline,
    ) == fixture.plan
    assert (fixture.packet / "original-cleanup.json").read_bytes() == original


@pytest.fixture
def prepared_removal_packet(removal_packet_fixture: SimpleNamespace) -> SimpleNamespace:
    fixture = removal_packet_fixture
    runtime_application_install.prepare_application_removal(
        fixture.plan, fixture.packet, deadline=fixture.deadline,
    )
    fixture.withdrawal = fixture.packet.parent / "original-publication-withdrawal.json"
    return fixture


def test_packet_publication_withdrawal_and_reclamation_use_original_evidence(
    prepared_removal_packet: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = prepared_removal_packet
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("partial removal attempted a fresh installation preflight")
    monkeypatch.setattr(runtime_application_install, "plan_application_removal", forbidden)
    runtime_application_install.withdraw_application_publications(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    original = fixture.withdrawal.read_bytes()
    assert all(not path.exists() for path, _content in fixture.plan.publications)
    assert fixture.slot.is_dir()
    runtime_application_install.reclaim_application_removal(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    assert not fixture.slot.exists()
    runtime_application_install.withdraw_application_publications(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    runtime_application_install.reclaim_application_removal(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    assert not fixture.slot.exists() and fixture.withdrawal.read_bytes() == original


def test_packet_reclamation_checks_application_references_inside_runtime_custody(
    prepared_removal_packet: SimpleNamespace,
) -> None:
    fixture = prepared_removal_packet
    runtime_application_install.withdraw_application_publications(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    checked = []

    def references() -> None:
        leases = engine.runtime._leases
        with pytest.raises(leases.RetentionTimeout):
            with leases._kernel_lease(
                fixture.root, fixture.slot.name, kind="retention", shared=True, timeout=0,
            ):
                pytest.fail("reference validation ran outside exclusive runtime custody")
        checked.append(True)
        raise RuntimeError("original application reference is unsettled")

    with pytest.raises(RuntimeError, match="unsettled"):
        runtime_application_install.reclaim_application_removal(
            fixture.packet, fixture.withdrawal, deadline=fixture.deadline, validate=references,
        )
    assert checked == [True] and fixture.slot.is_dir()
    runtime_application_install.reclaim_application_removal(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    assert not fixture.slot.exists()


def test_packet_publication_withdrawal_resumes_only_its_original_partial_effects(
    prepared_removal_packet: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = prepared_removal_packet
    unlink = Path.unlink
    def interrupt(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == "fixture-app.cmd":
            raise PermissionError("fixture interrupted publication withdrawal")
        unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(PermissionError, match="interrupted publication"):
            runtime_application_install.withdraw_application_publications(
                fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
            )
    original = fixture.withdrawal.read_bytes()
    assert not (fixture.root / "current-version").exists()
    assert (fixture.global_bin / "fixture-app.cmd").is_file()
    runtime_application_install.withdraw_application_publications(
        fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
    )
    assert all(not path.exists() for path, _content in fixture.plan.publications)
    assert fixture.withdrawal.read_bytes() == original


@pytest.mark.parametrize("damage", ["missing", "replacement", "changed", "directory", "inside"])
def test_packet_publication_withdrawal_refuses_unreceipted_loss_or_new_owners_before_effects(
    prepared_removal_packet: SimpleNamespace, damage: str,
) -> None:
    fixture = prepared_removal_packet
    command = fixture.global_bin / "fixture-app.cmd"
    if damage == "missing":
        command.unlink()
    elif damage == "replacement":
        content = command.read_bytes()
        command.rename(command.with_name("preserved-original.cmd"))
        command.write_bytes(content)
    elif damage == "changed":
        command.write_bytes(b"new owner\n")
    elif damage == "directory":
        command.unlink()
        command.mkdir()
    else:
        fixture.withdrawal = fixture.packet / "withdrawal.json"
    before = {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()}
    with pytest.raises((OSError, RuntimeError, ValueError)):
        runtime_application_install.withdraw_application_publications(
            fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
        )
    assert not fixture.withdrawal.exists()
    assert {path: path.read_bytes() for path in fixture.root.rglob("*") if path.is_file()} == before


def test_packet_withdrawal_refuses_live_runtime_and_reclamation_requires_original_withdrawal(
    prepared_removal_packet: SimpleNamespace,
) -> None:
    fixture = prepared_removal_packet
    with engine.runtime._leases._kernel_lease(
        fixture.root, fixture.slot.name, kind="retention", shared=True, timeout=0,
    ):
        with pytest.raises(TimeoutError):
            runtime_application_install.withdraw_application_publications(
                fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
            )
    assert not fixture.withdrawal.exists()
    with pytest.raises((OSError, RuntimeError, ValueError)):
        runtime_application_install.reclaim_application_removal(
            fixture.packet, fixture.withdrawal, deadline=fixture.deadline,
        )
    assert fixture.slot.is_dir()
    assert all(path.read_bytes() == content for path, content in fixture.plan.publications)


@pytest.mark.parametrize("damage", ["bytes", "replacement", "missing", "extra", "directory"])
def test_original_application_inventory_refuses_changed_or_unattributed_artifacts(
    application_artifacts: SimpleNamespace, damage: str,
) -> None:
    fixture = application_artifacts
    owner, slot = fixture.owner, fixture.slot
    owner.seal_inventory(slot, fixture.binding, deadline=fixture.deadline)
    path = slot / ".venv" / "module.py"
    if damage == "bytes":
        path.write_bytes(b"changed application\n")
    elif damage == "replacement":
        path.rename(path.with_suffix(".original"))
        path.write_bytes(b"original application\n")
        path.with_suffix(".original").unlink()
    elif damage == "missing":
        path.unlink()
    elif damage == "extra":
        (slot / "user-data.txt").write_bytes(b"not construction-owned\n")
    else:
        original = slot / ".venv-original"
        (slot / ".venv").rename(original)
        shutil.copytree(original, slot / ".venv")
        shutil.rmtree(original)
    before = {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()}
    with pytest.raises((OSError, ValueError, RuntimeError)):
        owner.prepare_cleanup(
            slot, fixture.binding, fixture.receipt, deadline=fixture.deadline,
        )
    assert not fixture.receipt.exists()
    assert {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("existing", ["complete", "inventory"])
def test_application_inventory_never_retrofits_or_reseals_completed_construction(
    application_artifacts: SimpleNamespace, existing: str,
) -> None:
    fixture = application_artifacts
    if existing == "complete":
        (fixture.slot / ".install-complete.json").write_bytes(b"completed\n")
    else:
        fixture.owner.seal_inventory(
            fixture.slot, fixture.binding, deadline=fixture.deadline,
        )
    before = {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()}
    with pytest.raises((ValueError, RuntimeError)):
        fixture.owner.seal_inventory(
            fixture.slot, fixture.binding, deadline=fixture.deadline,
        )
    assert {path: path.read_bytes() for path in fixture.slot.rglob("*") if path.is_file()} == before


def test_application_cleanup_retains_original_physical_receipt_across_partial_failure(
    application_artifacts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = application_artifacts
    owner, slot = fixture.owner, fixture.slot
    owner.seal_inventory(slot, fixture.binding, deadline=fixture.deadline)
    owner.prepare_cleanup(slot, fixture.binding, fixture.receipt, deadline=fixture.deadline)
    original_receipt = fixture.receipt.read_bytes()
    unlink = Path.unlink
    removed = []

    def interrupt(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == "module.py":
            raise PermissionError("fixture interrupted physical cleanup")
        unlink(path, *args, **kwargs)
        removed.append(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(PermissionError, match="interrupted physical cleanup"):
            owner.remove_from_receipt(
                slot, fixture.binding, fixture.receipt, deadline=fixture.deadline,
            )
    assert removed and slot.exists()
    assert fixture.receipt.read_bytes() == original_receipt
    owner.remove_from_receipt(
        slot, fixture.binding, fixture.receipt, deadline=fixture.deadline,
    )
    assert not slot.exists()
    assert fixture.receipt.read_bytes() == original_receipt
    owner.remove_from_receipt(
        slot, fixture.binding, fixture.receipt, deadline=fixture.deadline,
    )
    assert fixture.receipt.read_bytes() == original_receipt


@pytest.mark.parametrize("damage", [
    "replacement", "extra", "slot", "binding", "expired", "shared-receipt", "malformed-receipt",
])
def test_partial_application_cleanup_never_adopts_new_objects_or_a_new_target(
    application_artifacts: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    fixture = application_artifacts
    owner, slot = fixture.owner, fixture.slot
    owner.seal_inventory(slot, fixture.binding, deadline=fixture.deadline)
    owner.prepare_cleanup(slot, fixture.binding, fixture.receipt, deadline=fixture.deadline)
    original_module = slot / ".venv" / "module.py"
    original_module.rename(slot.parent.parent.parent / "removed-original.py")
    if damage == "replacement":
        (slot / ".venv" / "module.py").write_bytes(b"original application\n")
    elif damage == "extra":
        (slot / "new-owner.txt").write_bytes(b"preserve new owner\n")
    elif damage == "slot":
        slot.rename(slot.with_name("original-slot"))
        slot.mkdir()
    elif damage == "binding":
        fixture.binding["component"] = "another-app"
    elif damage == "shared-receipt":
        os.link(fixture.receipt, fixture.receipt.with_name("another-reference.json"))
    elif damage == "malformed-receipt":
        fixture.receipt.write_bytes(b'{"schema":"ambiguous","schema":"duplicate"}\n')
    else:
        fixture.deadline = time.monotonic() - 1
    before = {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()}
    with pytest.raises((OSError, ValueError, RuntimeError, TimeoutError)):
        owner.remove_from_receipt(
            slot, fixture.binding, fixture.receipt, deadline=fixture.deadline,
        )
    assert {path: path.read_bytes() for path in slot.rglob("*") if path.is_file()} == before


def test_external_application_artifact_cleanup_uses_canonical_custody_and_original_receipt(
    application: tuple[Path, Path, Path, dict[str, str]], tmp_path: Path,
) -> None:
    root, slot, caller, environment = application
    extension = ".cmd" if os.name == "nt" else ".sh"
    installed = invoke(slot / ("install" + extension), [], caller, environment)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert (slot / ".application-artifacts.json").is_file()
    inventory = json.loads((slot / ".application-artifacts.json").read_bytes())
    assert ".runtime-bootstrap/runtime-generation" in inventory["entries"]
    control = tmp_path / "external-control-bootstrap"
    control.mkdir()
    shutil.copyfile(slot / "install.py", control / "install.py")
    shutil.copytree(slot / "runtime", control / "runtime")
    external = tmp_path / "external-removal-owner"
    shutil.rmtree(tmp_path / "actual source")
    shutil.rmtree(tmp_path / "artifacts")
    command_directory = tmp_path / "home" / ".local" / "bin"
    program = """
import importlib.util,json,pathlib,sys,time
control,external,slot,commands=map(pathlib.Path,sys.argv[1:])
spec=importlib.util.spec_from_file_location('external_application_cleanup',control/'install.py')
assert spec is not None and spec.loader is not None
provider=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=provider
spec.loader.exec_module(provider)
deadline=time.monotonic()+30
plan=provider.plan_application_removal(
    slot,component='fixture-app',global_bin=commands,deadline=deadline,
)
provider.prepare_application_removal(plan,external,deadline=deadline)
spec=importlib.util.spec_from_file_location('retained_application_cleanup',external/'install.py')
assert spec is not None and spec.loader is not None
provider=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=provider
spec.loader.exec_module(provider)
assert provider.read_application_removal(external,deadline=deadline)==plan
runtime,_=provider._resources(external)
artifacts=provider._artifacts(external)
binding={
    'component':plan.component,'payload_hash':plan.payload_hash,
    'profile_lock_id':plan.profile_lock_id,
}
receipt=external/'original-cleanup.json'
original=receipt.read_bytes()
def remove(candidate):
    artifacts.remove_from_receipt(candidate,binding,receipt,deadline=deadline)
try:
    runtime.remove_owned_candidate(plan.root,slot.name,remove=remove)
except RuntimeError as error:
    assert 'selected or in use' in str(error),str(error)
else:
    raise AssertionError('canonical cleanup admitted selected application')
assert slot.is_dir() and receipt.read_bytes()==original
withdrawal=external.parent/'original-withdrawal.json'
provider.withdraw_application_publications(external,withdrawal,deadline=deadline)
original_withdrawal=withdrawal.read_bytes()
provider.reclaim_application_removal(external,withdrawal,deadline=deadline)
assert not slot.exists() and receipt.read_bytes()==original
provider.withdraw_application_publications(external,withdrawal,deadline=deadline)
provider.reclaim_application_removal(external,withdrawal,deadline=deadline)
assert not slot.exists() and receipt.read_bytes()==original
assert withdrawal.read_bytes()==original_withdrawal
assert provider.read_application_removal(external,deadline=deadline)==plan
print(json.dumps({'candidate':'removed','receipt':'original','retry':'settled'}))
"""
    result = subprocess.run(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-B", "-c", program,
         str(control), str(external), str(slot), str(command_directory)],
        cwd=caller, env=environment, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {
        "candidate": "removed", "receipt": "original", "retry": "settled",
    }
    assert not slot.exists()
    assert not any((root / name).exists() for name in ("current-version", "last-known-good"))
    assert not list(command_directory.glob("fixture-*"))
    assert (external / "original-cleanup.json").is_file()
    assert list((external / "wheels").glob("*.whl"))


@pytest.mark.parametrize("budgets,expected", [
    (None, [180, 180]),
    ({"setup": 240, "start": 600}, [240, 600]),
    ({"start": 600}, [180, 600]),
])
def test_install_callback_budgets_reach_actual_subprocess_boundary(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, budgets: dict[str, int] | None, expected: list[int],
) -> None:
    fixture = install_transaction
    fixture.record["setup"] = ["--setup"]
    if budgets is not None:
        fixture.record["callback_timeout_seconds"] = budgets
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record))
    invocations = []

    def run(argv: list[str], **options: Any) -> SimpleNamespace:
        invocations.append((argv, options))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    runtime_application_install.install(
        fixture.slot, stage=False, global_bin=fixture.global_bin,
    )
    assert [options["timeout"] for _, options in invocations] == expected
    assert [argv[-1] for argv, _ in invocations] == ["--setup", "--start"]
    assert (fixture.slot / "install-success.json").is_file()


@contextmanager
def _preserve_default_launchers(directory: Path, command: str) -> Iterator[tuple[str, ...]]:
    directory.mkdir(parents=True)
    originals = {
        command + suffix: f"incumbent {command}{suffix}\r\n".encode("utf-8")
        for suffix in ("", ".sh", ".ps1", ".cmd")
    }
    for name, content in originals.items():
        (directory / name).write_bytes(content)
    yield tuple(originals)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == originals


def test_worktree_manager_declared_start_timeout_reaches_self_install_and_outer_budget(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tomllib = importlib.import_module("tomllib")

    repo_root = Path(__file__).resolve().parents[1]
    metadata = tomllib.loads((repo_root / "worktree-manager" / "pyproject.toml").read_text(encoding="utf-8"))
    setup, start = install_callbacks("worktree-manager", metadata=metadata)
    assert (setup, start) == ([], [])
    budgets = metadata["tool"]["copilot-extensions"]["application"]["callback_timeout_seconds"]
    assert budgets == {"start": 600}

    fixture = install_transaction
    fixture.record.update(
        name="worktree-manager", module="worktree_manager", commands=["worktree-manager"],
        root_environment="WORKTREE_MANAGER_ROOT", default_directory=".worktree-manager",
        setup=setup, start=start, callback_timeout_seconds=budgets,
    )
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    assert runtime_application_install.application_install_timeout(fixture.record) == 1260

    invocations: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **options: Any) -> SimpleNamespace:
        invocations.append((argv, options))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    # Manager accepts only its owned command directory; the mocked callback cannot publish.
    with _preserve_default_launchers(fixture.default_bin, "worktree-manager"):
        result = runtime_application_install.install(
            fixture.slot, stage=False, global_bin=fixture.default_bin,
        )
    assert not fixture.global_bin.exists()
    assert result == {"state": "installed", "slot": str(fixture.slot)}
    assert len(invocations) == 1
    argv, options = invocations[0]
    assert argv[-2:] == ["self-install", "--apply"]
    assert options["timeout"] == 600


def test_agent_dispatch_declared_start_timeout_reaches_start_callback_and_outer_budget(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tomllib = importlib.import_module("tomllib")

    repo_root = Path(__file__).resolve().parents[1]
    metadata = tomllib.loads(
        (repo_root / "plugins" / "agent-dispatch" / "pyproject.toml").read_text(encoding="utf-8"),
    )
    setup, start = install_callbacks("agent-dispatch", metadata=metadata)
    assert (setup, start) == ([], ["__source-start"])
    budgets = metadata["tool"]["copilot-extensions"]["application"]["callback_timeout_seconds"]
    assert budgets == {"start": 360}

    fixture = install_transaction
    fixture.record.update(
        name="agent-dispatch", module="agent_dispatch", commands=["agent-dispatch"],
        root_environment="AGENT_DISPATCH_INSTALL_DIR", default_directory=".agent-dispatch",
        setup=setup, start=start, callback_timeout_seconds=budgets,
    )
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    assert runtime_application_install.application_install_timeout(fixture.record) == 1020

    invocations: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **options: Any) -> SimpleNamespace:
        invocations.append((argv, options))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    with _preserve_default_launchers(fixture.default_bin, "agent-dispatch") as names:
        result = runtime_application_install.install(
            fixture.slot, stage=False, global_bin=fixture.global_bin,
        )
    assert all((fixture.global_bin / name).is_file() for name in names)
    assert result == {"state": "installed", "slot": str(fixture.slot)}
    assert len(invocations) == 1
    argv, options = invocations[0]
    assert argv[-1] == "__source-start"
    assert options["timeout"] == 360


def test_agent_bridge_declared_start_timeout_reaches_start_callback_and_outer_budget(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tomllib = importlib.import_module("tomllib")

    repo_root = Path(__file__).resolve().parents[1]
    metadata = tomllib.loads(
        (repo_root / "plugins" / "agent-bridge" / "pyproject.toml").read_text(encoding="utf-8"),
    )
    setup, start = install_callbacks("agent-bridge", metadata=metadata)
    assert (setup, start) == ([], ["__source-start"])
    budgets = metadata["tool"]["copilot-extensions"]["application"]["callback_timeout_seconds"]
    assert budgets == {"start": 360}

    fixture = install_transaction
    fixture.record.update(
        name="agent-bridge", module="agent_bridge", commands=["agent-bridge"],
        root_environment="AGENT_BRIDGE_INSTALL_DIR", default_directory=".agent-bridge",
        setup=setup, start=start, callback_timeout_seconds=budgets,
    )
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    assert runtime_application_install.application_install_timeout(fixture.record) == 1020

    invocations: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **options: Any) -> SimpleNamespace:
        invocations.append((argv, options))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    with _preserve_default_launchers(fixture.default_bin, "agent-bridge") as names:
        result = runtime_application_install.install(
            fixture.slot, stage=False, global_bin=fixture.global_bin,
        )
    assert all((fixture.global_bin / name).is_file() for name in names)
    assert result == {"state": "installed", "slot": str(fixture.slot)}
    assert len(invocations) == 1
    argv, options = invocations[0]
    assert argv[-1] == "__source-start"
    assert options["timeout"] == 360


@pytest.mark.parametrize("explicit", [False, True])
def test_install_cli_selects_publication_without_changing_callbacks_or_default_commands(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    fixture = install_transaction
    home = fixture.root / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(runtime_application_install, "__file__", str(fixture.slot / "install.py"))
    fixture.record["commands"].append("fixture-alias")
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record))
    default = home / ".local" / "bin"
    default.mkdir(parents=True)
    sentinel = default / "fixture-app"
    sentinel.write_bytes(b"incumbent default command\n")
    selected = fixture.global_bin if explicit else default
    calls: list[list[str]] = []

    def run(_record: dict[str, Any], arguments: list[str], *_args: Any, **_kw: Any) -> None:
        if arguments:
            calls.append(arguments)

    monkeypatch.setattr(runtime_application_install, "_run", run)
    argv = [
        *(["--global-bin", str(selected)] if explicit else []),
        "--", "--global-bin", "application-owned-value",
    ]
    assert runtime_application_install.main(argv) == 0
    assert runtime_application_install.main(argv) == 0
    assert calls == [["--start", "--global-bin", "application-owned-value"]] * 2
    for command in fixture.record["commands"]:
        for name, text in global_binstubs(
            command, fixture.record["root_environment"], fixture.record["default_directory"],
            root=fixture.root,
        ).items():
            assert (selected / name).read_bytes() == text.encode()
    if explicit:
        assert sentinel.read_bytes() == b"incumbent default command\n"
    assert (fixture.slot / "install-success.json").is_file()


@pytest.mark.parametrize("invalid", [
    "relative", "control", "file", "stage", "manager", "current-slot", "retained-slot",
])
def test_explicit_publication_refuses_before_materialization_or_callbacks(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, invalid: str,
) -> None:
    fixture = install_transaction
    selected = fixture.global_bin
    if invalid == "relative":
        selected = Path("relative")
    elif invalid == "control":
        selected = fixture.root / "bad\nname"
    elif invalid == "file":
        selected.write_text("not a directory")
        selected /= "commands"
    elif invalid in {"current-slot", "retained-slot"}:
        selected = fixture.slot if invalid == "current-slot" else fixture.root / "versions" / "1.0"
        selected.mkdir(exist_ok=True)
        (selected / "fixture-app.sh").write_bytes(b"owned slot-local launcher\n")
    if invalid == "manager":
        fixture.record["name"] = "worktree-manager"
        fixture.record["commands"] = ["worktree-manager"]
        (fixture.slot / "application.json").write_text(json.dumps(fixture.record))
        monkeypatch.setattr(runtime_application_install, "_run", lambda *_a, **_kw: pytest.fail(
            "Manager must retain its owned publication directory",
        ))
    else:
        monkeypatch.setattr(
            runtime_application_install, "_materialize_interpreter",
            lambda *_: pytest.fail("invalid publication selection reached interpreter preparation"),
        )
    with pytest.raises(ValueError, match="command directory"):
        runtime_application_install.install(
            fixture.slot, stage=invalid == "stage", global_bin=selected,
        )
    assert not (fixture.slot / "install-success.json").exists()
    assert (fixture.root / "current-version").read_bytes() == b"1.0\n"
    if invalid in {"current-slot", "retained-slot"}:
        assert (selected / "fixture-app.sh").read_bytes() == b"owned slot-local launcher\n"


def test_stage_cli_rejects_publication_selection_before_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_application_install, "install", lambda *_a, **_kw: pytest.fail(
        "invalid stage selection reached install",
    ))
    with pytest.raises(SystemExit) as error:
        runtime_application_install.main(["--stage", "--global-bin", "/commands"])
    assert error.value.code == 2


def test_emitted_application_retains_callback_budget_contract(tmp_path: Path) -> None:
    wheel = tmp_path / "fixture_app-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture")
    application = emit(
        tmp_path / "application", distribution="fixture-app", version="1.0.0",
        requires_python=">=3.10", commands={"fixture-app": "fixture_app:main"},
        wheels={"fixture-app": wheel}, setup=["prepare"], start=["serve"],
        callback_timeout_seconds={"setup": 240, "start": 600},
    )
    record = runtime_application_install._application(application)
    assert record["callback_timeout_seconds"] == {"setup": 240, "start": 600}
    assert runtime_application_install.application_install_timeout(record) == 1500
    assert (application / "install.py").read_bytes() == Path(
        runtime_application_install.__file__,
    ).read_bytes()
    from daemon_lifecycle_assets import ARCHIVE_NAME, lifecycle_archive

    assert (application / "runtime" / ARCHIVE_NAME).read_bytes() == lifecycle_archive(
        Path(__file__).resolve().parents[1],
    )


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
@pytest.mark.parametrize("changed", [
    None, "current-version", "last-known-good", "command", "receipt", "completion",
])
def test_publication_current_requires_complete_selected_receipt_and_all_commands(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, ending: bytes, changed: None | str,
) -> None:
    fixture = install_transaction
    fixture.record["commands"].append("fixture-alias")
    fixture.record["setup"] = []
    fixture.record["start"] = []
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    monkeypatch.setattr(engine.runtime, "is_complete", fixture.actual_is_complete)
    marker = engine.runtime.mark_complete(
        fixture.root, fixture.slot.name,
        payload_hash=fixture.record["construction"]["payload_hash"],
    )
    fixture.global_bin.mkdir()
    commands = {}
    for name in fixture.record["commands"]:
        commands.update(global_binstubs(
            name, fixture.record["root_environment"], fixture.record["default_directory"],
            root=fixture.root,
        ))
    for name, content in commands.items():
        (fixture.global_bin / name).write_bytes(content.encode("utf-8"))
    selectors = [fixture.root / name for name in ("current-version", "last-known-good")]
    for path in selectors:
        path.write_bytes(fixture.slot.name.encode("utf-8") + ending)
    receipt = fixture.slot / "install-success.json"
    receipt.write_bytes(json.dumps({
        "state": "installed", "version": fixture.slot.name,
    }, sort_keys=True).encode("utf-8") + b"\n")
    if changed in {"current-version", "last-known-good"}:
        (fixture.root / changed).write_bytes(b"another-generation\n")
    elif changed == "command":
        (fixture.global_bin / "fixture-alias.cmd").write_bytes(b"changed secondary command\n")
    elif changed == "receipt":
        receipt.write_bytes(b'{"state":"installed","version":"another-generation"}\n')
    elif changed == "completion":
        content = json.loads(marker.read_bytes())
        content["payload_hash"] = "another-payload"
        marker.write_text(json.dumps(content), encoding="utf-8")
    watched = [*selectors, receipt, marker, *(fixture.global_bin / name for name in commands)]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched}

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("publication proof must not execute callbacks or publish")

    monkeypatch.setattr(runtime_application_install, "_run", forbidden)
    monkeypatch.setattr(runtime_application_install, "_write", forbidden)
    monkeypatch.setattr(fixture.publication, "publish_selectors", forbidden)
    assert runtime_application_install._publication_current(
        fixture.slot, fixture.record, global_bin=fixture.global_bin,
    ) is (changed is None)
    if changed is None:
        assert runtime_application_install.install(
            fixture.slot, stage=False, global_bin=fixture.global_bin,
        ) == {"state": "installed", "slot": str(fixture.slot)}
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched} == before


@pytest.mark.parametrize("setup,start,arguments", [
    ([], [], ()),
    (["--setup"], [], ()),
    ([], ["--start"], ()),
    (["--setup"], ["--start"], ()),
    (["--setup"], [], ("--config", "fixture")),
    ([], ["--start"], ("--config", "fixture")),
])
def test_current_publication_reenters_configuration_and_readiness_owners(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, setup: list[str], start: list[str], arguments: tuple[str, ...],
) -> None:
    fixture = install_transaction
    fixture.record.update(setup=setup, start=start)
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    calls = []

    def owner(_record: dict[str, Any], command: list[str], root: Path, slot: Path, **_kwargs: Any) -> None:
        assert root == fixture.root and slot == fixture.slot
        if command:
            calls.append(tuple(command))

    monkeypatch.setattr(runtime_application_install, "_run", owner)
    expected = {"state": "installed", "slot": str(fixture.slot)}
    assert runtime_application_install.install(
        fixture.slot, stage=False, global_bin=fixture.global_bin,
    ) == expected
    assert runtime_application_install._publication_current(
        fixture.slot, fixture.record, global_bin=fixture.global_bin,
    )
    calls.clear()
    assert runtime_application_install.install(
        fixture.slot, stage=False, global_bin=fixture.global_bin, arguments=arguments,
    ) == expected
    assert calls == [
        tuple([*callback, *arguments]) for callback in (setup, start) if callback
    ], f"setup={setup!r} start={start!r} arguments={arguments!r} owner_calls={calls!r}"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("phase", ["setup", "launcher", "publication"])
def test_install_transaction_before_start_failure_restores_prior_state(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, phase: str, existing: bool,
) -> None:
    fixture = install_transaction
    starts = []
    previous = {}
    if existing:
        fixture.global_bin.mkdir()
        for name in global_binstubs(
            fixture.record["name"], fixture.record["root_environment"],
            fixture.record["default_directory"], root=fixture.root,
        ):
            previous[name] = b"unrecognized old launcher: " + name.encode() + b"\r\n"
            (fixture.global_bin / name).write_bytes(previous[name])

    def command(_record: dict[str, Any], arguments: list[str], _root: Path, _slot: Path, **_kwargs: Any) -> None:
        if arguments == ["--setup"]:
            raise RuntimeError("setup refused")
        if arguments:
            starts.append(arguments)

    monkeypatch.setattr(runtime_application_install, "_run", command)
    if phase == "setup":
        fixture.record["setup"] = ["--setup"]
        (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    elif phase == "launcher":
        write = runtime_application_install._write
        failed = False

        def partial_launchers(path: Path, content: bytes) -> None:
            nonlocal failed
            if path.name.endswith(".ps1") and not failed:
                failed = True
                raise RuntimeError("launcher refused")
            write(path, content)

        monkeypatch.setattr(runtime_application_install, "_write", partial_launchers)
    else:
        def partial_publication(root: Path, version: str, *_: Any) -> None:
            (root / "current-version").write_bytes((version + "\n").encode())
            raise RuntimeError("publication refused")

        monkeypatch.setattr(fixture.publication, "publish_selectors", partial_publication)
    with pytest.raises(RuntimeError, match=phase + " refused"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert starts == []
    assert (fixture.root / "current-version").read_bytes() == b"1.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"0.9\n"
    assert {
        path.name: path.read_bytes() for path in fixture.global_bin.glob("*")
        if path.name != ".publication-leases"
    } == previous
    assert not (fixture.slot / "install-success.json").exists()


@pytest.mark.parametrize("with_start", [False, True])
def test_install_replaces_all_declared_old_launchers_without_incumbent_provenance(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, with_start: bool,
) -> None:
    fixture = install_transaction
    fixture.record["commands"].append("fixture-alias")
    fixture.record["start"] = ["--start"] if with_start else []
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    commands = {}
    for name in fixture.record["commands"]:
        commands.update(global_binstubs(
            name, fixture.record["root_environment"],
            fixture.record["default_directory"], root=fixture.root,
        ))
    fixture.global_bin.mkdir()
    for name in commands:
        (fixture.global_bin / name).write_bytes(b"unknown legacy launcher\n")
    unrelated = fixture.global_bin / "another-command"
    unrelated.write_bytes(b"unrelated command\n")
    data = fixture.root / "application.db"
    data.write_bytes(b"preserved application state")
    starts = []

    def command(_record: dict[str, Any], arguments: list[str], root: Path, slot: Path, **_kwargs: Any) -> None:
        if arguments:
            assert (root / "current-version").read_text().strip() == slot.name
            assert all((fixture.global_bin / name).read_bytes() == text.encode()
                       for name, text in commands.items())
            starts.append(arguments)

    monkeypatch.setattr(runtime_application_install, "_run", command)
    result = runtime_application_install.install(
        fixture.slot, stage=False, global_bin=fixture.global_bin,
    )
    assert result["state"] == "installed"
    assert starts == ([["--start"]] if with_start else [])
    assert all((fixture.global_bin / name).read_bytes() == text.encode()
               for name, text in commands.items())
    assert (fixture.root / "current-version").read_bytes() == b"2.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"2.0\n"
    assert (fixture.slot / "install-success.json").is_file()
    assert unrelated.read_bytes() == b"unrelated command\n"
    assert data.read_bytes() == b"preserved application state"


def test_install_replacement_preserves_launcher_changed_during_setup(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = install_transaction
    fixture.global_bin.mkdir()
    command = fixture.global_bin / "fixture-app"
    command.write_bytes(b"old launcher\n")
    calls = []

    def setup(_record: dict[str, Any], arguments: list[str], _root: Path, _slot: Path, **_kwargs: Any) -> None:
        calls.append(arguments)
        command.write_bytes(b"concurrent replacement\n")

    monkeypatch.setattr(runtime_application_install, "_run", setup)
    with pytest.raises(RuntimeError, match="launcher changed before publication"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert len(calls) == 1
    assert command.read_bytes() == b"concurrent replacement\n"
    assert [path for path in fixture.global_bin.iterdir() if path.name != ".publication-leases"] == [command]
    assert (fixture.root / "current-version").read_bytes() == b"1.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"0.9\n"
    assert not (fixture.slot / "install-success.json").exists()


@pytest.mark.parametrize("kind", ["directory", "oversized"])
def test_install_replacement_refuses_nonordinary_or_unbounded_launcher(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    fixture = install_transaction
    fixture.global_bin.mkdir()
    command = fixture.global_bin / "fixture-app"
    if kind == "directory":
        command.mkdir()
    else:
        command.write_bytes(b"x" * 65537)
    calls = []
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: calls.append(True))
    with pytest.raises(RuntimeError, match="not an ordinary file"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert not calls
    assert command.is_dir() if kind == "directory" else command.stat().st_size == 65537
    assert (fixture.root / "current-version").read_bytes() == b"1.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"0.9\n"
    assert not (fixture.slot / "install-success.json").exists()


@pytest.mark.parametrize("damage", [
    "none", "missing", "extra", "bytes", "directory", "reparse", "deadline", "permission",
])
def test_application_wheel_damage_distinguishes_repair_from_transient_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    from installer_wheel_inputs import WheelDeadlineError

    content = b"fixture wheel bytes"
    wheels = tmp_path / "wheels"
    if damage != "missing":
        wheels.mkdir()
        path = wheels / "fixture.whl"
        if damage == "directory":
            path.mkdir()
        else:
            path.write_bytes(b"damaged" if damage == "bytes" else content)
        if damage == "extra":
            (wheels / "unexpected.whl").write_bytes(content)
    inputs = SimpleNamespace(
        distributions=[("fixture", "1.0", "fixture.whl", "sha256:" + hashlib.sha256(content).hexdigest())],
        deadline=0 if damage == "deadline" else time.monotonic() + 30,
    )
    if damage == "permission":
        def denied(_path: Path) -> None:
            raise PermissionError("fixture permission denied")
        monkeypatch.setattr(sys.modules[engine.verify_application_wheels.__module__], "_open", denied)
    if damage == "reparse":
        lstat = Path.lstat

        def reparse(path: Path, *args: Any, **kwargs: Any) -> os.stat_result | SimpleNamespace:
            if path == wheels:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return lstat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", reparse)
    if damage == "none":
        engine.verify_application_wheels(inputs, tmp_path)
    else:
        failure = {
            "deadline": WheelDeadlineError, "permission": PermissionError,
        }.get(damage, engine.HealthRepairRequired)
        with pytest.raises(failure):
            engine.verify_application_wheels(inputs, tmp_path)


def test_install_transaction_verifies_inputs_outside_selector_update(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = install_transaction
    verified = []

    def unchanged() -> None:
        with engine.runtime._publication_lease(fixture.root, timeout=0):
            verified.append(True)

    @contextmanager
    def qualified(*_: Any, **_kwargs: Any) -> Iterator[Any]:
        yield engine.runtime, unchanged

    monkeypatch.setattr(runtime_application_install, "_qualified", qualified)
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: None)
    runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert verified
    assert (fixture.root / "last-known-good").read_bytes() == b"2.0\n"


@pytest.mark.parametrize("serving_committed", [False, True])
def test_install_transaction_unknown_start_retains_selection_not_last_good(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, serving_committed: bool,
) -> None:
    fixture = install_transaction
    serving = fixture.root / "serving-fixture"
    cause = subprocess.TimeoutExpired(["fixture-start"], 180)

    def start(_record: dict[str, Any], arguments: list[str], root: Path, slot: Path, **_kwargs: Any) -> None:
        if not arguments:
            return
        assert (root / "current-version").read_text().strip() == slot.name
        assert (root / "last-known-good").read_bytes() == b"0.9\n"
        if serving_committed:
            serving.write_text("fixture models accepted work", encoding="utf-8")
        raise cause

    monkeypatch.setattr(runtime_application_install, "_run", start)
    with pytest.raises(RuntimeError, match="startup outcome is unknown") as failure:
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert failure.value.__cause__ is cause
    assert (fixture.root / "current-version").read_bytes() == b"2.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"0.9\n"
    assert serving.is_file() == serving_committed
    assert (fixture.global_bin / "fixture-app.cmd").is_file()
    assert not (fixture.slot / "install-success.json").exists()


@pytest.mark.parametrize("reply_lost", [False, True])
@pytest.mark.parametrize("changed_selection", [False, True])
def test_install_transaction_unknown_start_preserves_concurrent_selector_winner(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, reply_lost: bool, changed_selection: bool,
) -> None:
    fixture = install_transaction
    winner = b"concurrent owner's command\n"

    def start(_record: dict[str, Any], arguments: list[str], root: Path, _slot: Path, **_kwargs: Any) -> None:
        if not arguments:
            return
        if changed_selection:
            (root / "current-version").write_bytes(b"3.0\n")
            (root / "last-known-good").write_bytes(b"2.9\n")
        (fixture.global_bin / "fixture-app.cmd").write_bytes(winner)
        if reply_lost:
            raise RuntimeError("lost startup reply")

    monkeypatch.setattr(runtime_application_install, "_run", start)
    with pytest.raises(RuntimeError, match="startup outcome is unknown"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert (fixture.root / "current-version").read_bytes() == (
        b"3.0\n" if changed_selection else b"2.0\n"
    )
    assert (fixture.root / "last-known-good").read_bytes() == (
        b"2.9\n" if changed_selection else b"0.9\n"
    )
    assert (fixture.global_bin / "fixture-app.cmd").read_bytes() == winner
    assert not (fixture.slot / "install-success.json").exists()


def test_install_transaction_pre_start_failure_preserves_concurrent_winner(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = install_transaction
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: None)

    def publication(root: Path, *_: Any) -> None:
        (root / "current-version").write_bytes(b"3.0\n")
        (root / "last-known-good").write_bytes(b"2.9\n")
        raise RuntimeError("publication outcome changed")

    monkeypatch.setattr(fixture.publication, "publish_selectors", publication)
    with pytest.raises(RuntimeError, match="selector changed during recovery"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert (fixture.root / "current-version").read_bytes() == b"3.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"2.9\n"
    assert (fixture.global_bin / "fixture-app.cmd").is_file()
    assert not (fixture.slot / "install-success.json").exists()


@pytest.mark.parametrize("phase", ["publication", "launcher"])
def test_failed_update_recovers_before_another_installer_can_commit(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    fixture = install_transaction
    lock = engine.runtime._publication_lease
    publish = cast(Callable[..., None], fixture.publication.publish_selectors)
    write = runtime_application_install._write
    won: list[object] = []
    winner = fixture.slot.name if phase == "publication" else "3.0"
    commands = global_binstubs(
        fixture.record["name"], fixture.record["root_environment"],
        fixture.record["default_directory"], root=fixture.root,
    )

    @contextmanager
    def competing_update(root: Path) -> Iterator[Any]:
        try:
            with lock(root):
                yield
        finally:
            if not won:
                won.append(True)
                with lock(root):
                    for name, content in commands.items():
                        (fixture.global_bin / name).write_bytes(content.encode("utf-8"))
                    publish(root, winner, None, lambda home, version: (
                        home / "last-known-good"
                    ).write_bytes((version + "\n").encode("utf-8")))

    def failed_publication(*args: Any) -> None:
        publish(*args)
        raise RuntimeError("publication refused")

    def failed_launcher(path: Path, content: bytes) -> None:
        if path.name.endswith(".ps1"):
            raise RuntimeError("launcher refused")
        write(path, content)

    monkeypatch.setattr(engine.runtime, "_publication_lease", competing_update)
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: None)
    if phase == "publication":
        monkeypatch.setattr(fixture.publication, "publish_selectors", failed_publication)
    else:
        monkeypatch.setattr(runtime_application_install, "_write", failed_launcher)
    with pytest.raises(RuntimeError, match=phase + " refused"):
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert won
    assert (fixture.root / "current-version").read_text().strip() == winner
    assert (fixture.root / "last-known-good").read_text().strip() == winner
    assert all((fixture.global_bin / name).read_bytes() == text.encode("utf-8")
               for name, text in commands.items())


def test_shared_launchers_serialize_recovery_across_distinct_installation_roots(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    fixture = install_transaction
    commands = global_binstubs(
        fixture.record["name"], fixture.record["root_environment"],
        fixture.record["default_directory"], root=fixture.root,
    )
    fixture.global_bin.mkdir()
    for name in commands:
        (fixture.global_bin / name).write_bytes(b"old shared launcher\n")
    other = tmp_path / "other" / "versions" / "3.0"
    (other / ".venv").mkdir(parents=True)
    (other / ".venv/pyvenv.cfg").write_text("fixture", encoding="utf-8")
    record = {**fixture.record, "start": []}
    (other / "application.json").write_text(json.dumps(record), encoding="utf-8")
    program = """
import contextlib,json,pathlib,sys
library,runtime_library,slot,commands=map(pathlib.Path,sys.argv[1:])
sys.path[:0]=[str(library),str(runtime_library)]
import runtime_application_install as app
import versioned_runtime as runtime
from runtime_application_binstubs import global_binstubs
from types import SimpleNamespace
sys.prefix=str(slot/'.venv')
runtime.is_complete=lambda *a,**k:True
app._resources=lambda *a:(runtime,None)
@contextlib.contextmanager
def qualified(*a,**k):
    yield runtime,lambda:None
app._qualified=qualified
app._load=lambda *a:SimpleNamespace(global_binstubs=global_binstubs)
app._run=lambda *a,**kw:None
lease=runtime._publication_lease
@contextlib.contextmanager
def entered(root):
    with lease(root):
        print('contending',flush=True)
        yield
runtime._publication_lease=entered
print(json.dumps(app.install(slot,stage=False,global_bin=commands)),flush=True)
"""
    children: list[subprocess.Popen[str]] = []
    write = runtime_application_install._write

    def fail_after_competitor_enters(path: Path, content: bytes) -> None:
        if path.name.endswith(".ps1"):
            raise RuntimeError("launcher refused")
        if not children:
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", program,
                 str(Path(runtime_application_install.__file__).parent),
                 str(Path(engine.runtime.__file__).parent), str(other),
                 str(fixture.global_bin)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
            )
            children.append(child)
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "contending", child.communicate(timeout=5)
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=1)
        write(path, content)

    monkeypatch.setattr(runtime_application_install, "_write", fail_after_competitor_enters)
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: None)
    try:
        with pytest.raises(RuntimeError, match="launcher refused"):
            runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
        child, = children
        output, error = child.communicate(timeout=10)
        assert child.returncode == 0, output + error
        assert json.loads(output.splitlines()[-1])["state"] == "installed"
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)
    expected = global_binstubs(
        record["name"], record["root_environment"], record["default_directory"], root=other.parent.parent,
    )
    assert all((fixture.global_bin / name).read_bytes() == text.encode("utf-8")
               for name, text in expected.items())
    assert (fixture.root / "current-version").read_bytes() == b"1.0\n"


def test_install_without_start_commits_one_update_after_unlocked_verification(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = install_transaction
    fixture.record["start"] = []
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")
    checks = []
    updates = []
    lock = engine.runtime._publication_lease
    publish = cast(Callable[..., None], fixture.publication.publish_selectors)

    def published(*args: Any) -> None:
        updates.append(True)
        return publish(*args)

    def unchanged() -> None:
        checks.append(True)
        with lock(fixture.root, timeout=0):
            pass

    @contextmanager
    def update(root: Path) -> Iterator[Any]:
        with lock(root):
            yield

    @contextmanager
    def qualified(*_: Any, **_kwargs: Any) -> Iterator[Any]:
        yield engine.runtime, unchanged

    monkeypatch.setattr(runtime_application_install, "_qualified", qualified)
    monkeypatch.setattr(engine.runtime, "_publication_lease", update)
    monkeypatch.setattr(fixture.publication, "publish_selectors", published)
    monkeypatch.setattr(runtime_application_install, "_run", lambda *_, **_kw: None)
    runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert checks and len(updates) == 1
    assert (fixture.root / "current-version").read_bytes() == b"2.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"2.0\n"
    assert (fixture.global_bin / "fixture-app.cmd").is_file()
    assert (fixture.slot / "install-success.json").is_file()


def test_fleet_client_install_publishes_without_a_host_callback(install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = install_transaction
    setup, start = install_callbacks("fleet-manager")
    fixture.record.update(
        name="fleet-manager", module="fleet_manager.__main__:main", commands=["fleet-manager"],
        root_environment="FLEET_MANAGER_HOME", default_directory=".fleet-manager",
        setup=setup, start=start,
    )
    (fixture.slot / "application.json").write_text(json.dumps(fixture.record), encoding="utf-8")

    def refuse_callback(_record: dict[str, Any], arguments: list[str], *_: Any, **_kwargs: Any) -> None:
        if arguments:
            pytest.fail("ordinary Fleet client installation must not invoke a hosting callback")

    monkeypatch.setattr(runtime_application_install, "_run", refuse_callback)
    runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert (fixture.root / "current-version").read_bytes() == b"2.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"2.0\n"
    assert (fixture.global_bin / "fleet-manager.cmd").is_file()
    assert (fixture.slot / "install-success.json").is_file()


def test_install_transaction_cancelled_start_retains_selection(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = install_transaction
    cancellation = KeyboardInterrupt()

    def start(_record: dict[str, Any], arguments: list[str], _root: Path, _slot: Path, **_kwargs: Any) -> None:
        if arguments:
            raise cancellation

    monkeypatch.setattr(runtime_application_install, "_run", start)
    with pytest.raises(KeyboardInterrupt) as failure:
        runtime_application_install.install(fixture.slot, stage=False, global_bin=fixture.global_bin)
    assert failure.value is cancellation
    assert "startup outcome is unknown" in capsys.readouterr().err
    assert (fixture.root / "current-version").read_bytes() == b"2.0\n"
    assert (fixture.root / "last-known-good").read_bytes() == b"0.9\n"
    assert (fixture.global_bin / "fixture-app.cmd").is_file()
    assert not (fixture.slot / "install-success.json").exists()


def test_install_transaction_last_good_follows_start_acknowledgement(
    install_transaction: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = install_transaction
    starts = []

    def start(_record: dict[str, Any], arguments: list[str], root: Path, slot: Path, **_kwargs: Any) -> None:
        if arguments:
            assert (root / "current-version").read_text().strip() == slot.name
            assert (root / "last-known-good").read_bytes() == b"0.9\n"
            starts.append(arguments)

    monkeypatch.setattr(runtime_application_install, "_run", start)
    result = runtime_application_install.install(
        fixture.slot, stage=False, global_bin=fixture.global_bin,
    )
    assert result == {"state": "installed", "slot": str(fixture.slot)}
    assert starts == [["--start"]]
    assert (fixture.root / "last-known-good").read_bytes() == b"2.0\n"
    assert json.loads((fixture.slot / "install-success.json").read_text())["state"] == "installed"


@pytest.mark.skipif(os.name != "nt", reason="native Windows application dispatch")
@pytest.mark.parametrize("name", ["worktree-manager", "fixture-app"])
def test_native_manager_dispatch_uses_app_root_not_long_slot_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], name: str,
) -> None:
    root = tmp_path / "app"
    slot = root / "versions" / ("1.0+" + "a" * 180)
    slot.mkdir(parents=True)
    (slot / (name + ".py")).write_text(
        "import os\nprint(os.getcwd())\n", encoding="utf-8",
    )
    monkeypatch.setattr(
        runtime_application_install, "_resources", lambda _slot: (None, engine),
    )
    runtime_application_install._run({
        "name": name, "module": "fixture_app:main", "root_environment": "FIXTURE_APP_HOME",
    }, ["--fixture"], root, slot)
    actual = capfd.readouterr().out.strip()
    assert Path(actual).samefile(root if name == "worktree-manager" else slot)


@pytest.mark.parametrize("stage,failure", [(True, False), (False, False), (False, True)])
def test_manager_regular_install_routes_to_its_owner_before_generic_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synthetic_user_home: Path,
    stage: bool, failure: bool,
) -> None:
    slot = tmp_path / "root" / "versions" / "1.2.3"
    (slot / ".venv").mkdir(parents=True)
    (slot / ".venv" / "pyvenv.cfg").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.setattr(
        runtime_application_install, "_application", lambda _slot: {"name": "worktree-manager"},
    )
    calls = []

    def owner(record: dict[str, Any], command: list[str], root: Path, selected: Path, **_kwargs: Any) -> None:
        calls.append((command, root, selected))
        if failure:
            raise RuntimeError("finite installation owner refused")

    monkeypatch.setattr(runtime_application_install, "_run", owner)
    if failure:
        with pytest.raises(RuntimeError, match="owner refused"):
            runtime_application_install.install(slot, stage=stage)
    else:
        result = runtime_application_install.install(slot, stage=stage)
        assert result["state"] == ("staged" if stage else "installed")
    assert calls == ([] if stage else [(["self-install", "--apply"], slot.parent.parent, slot)])
    assert not (slot.parent.parent / "current-version").exists()
    assert not (synthetic_user_home / ".local" / "bin").exists()


@pytest.mark.skipif(os.name == "nt", reason="native POSIX interpreter links")
@pytest.mark.parametrize("refusal", [None, "foreign-alias", "completed", "indirect-directory", "busy"])
def test_staging_materializes_only_the_running_interpreter_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: None | str) -> None:
    interpreter = sys.executable
    slot = tmp_path / "slot"
    directory = slot / ".venv" / "bin"
    directory.mkdir(parents=True)
    source = tmp_path / "python-base"
    source.write_bytes(b"selected interpreter bytes")
    source.chmod(0o700)
    aliases = [directory / name for name in (
        "python", f"python{sys.version_info.major}",
        f"python{sys.version_info.major}.{sys.version_info.minor}",
    )]
    for index, alias in enumerate(aliases):
        alias.symlink_to(aliases[0] if index == 2 else source)
    package = directory / "hardlinked-package"
    os.link(source, package)
    before = package.stat()
    monkeypatch.setattr(sys, "executable", str(aliases[0]))
    if refusal is None:
        aliases[1].unlink()
        os.link(source, aliases[1])
    if refusal == "foreign-alias":
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"not the selected interpreter")
        aliases[-1].unlink()
        aliases[-1].symlink_to(foreign)
    elif refusal == "completed":
        (slot / ".install-complete.json").write_text("completed")
    elif refusal == "indirect-directory":
        moved = directory.with_name("elsewhere")
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
    if refusal == "busy":
        with subprocess.Popen([
            interpreter, "-c",
            "import fcntl,os,sys;"
            "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_DIRECTORY);"
            "fcntl.flock(fd,fcntl.LOCK_EX);"
            "print('held',flush=True);sys.stdin.readline();os.close(fd)",
            str(directory),
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0) as owner:
            assert owner.stdout is not None
            assert owner.stdout.readline().strip() == "held"
            with pytest.raises(RuntimeError, match="already in progress"):
                runtime_application_install._materialize_interpreter(slot)
            assert all(alias.is_symlink() for alias in aliases)
            owner.communicate("\n", timeout=10)
            assert owner.returncode == 0
        runtime_application_install._materialize_interpreter(slot)
        assert all(not alias.is_symlink() for alias in aliases)
    elif refusal:
        with pytest.raises(RuntimeError, match="interpreter"):
            runtime_application_install._materialize_interpreter(slot)
        assert all(alias.is_symlink() for alias in aliases)
    else:
        runtime_application_install._materialize_interpreter(slot)
        assert aliases[1].samefile(source)
        assert all(not alias.is_symlink() and alias.read_bytes() == source.read_bytes()
                   and os.access(alias, os.X_OK) for alias in aliases)
        runtime_application_install._materialize_interpreter(slot)
    assert package.samefile(source)
    assert (package.stat().st_dev, package.stat().st_ino) == (before.st_dev, before.st_ino)


@pytest.mark.parametrize("wheel_present", [False, True])
def test_application_source_fallback_only_on_real_wheel_absence(tmp_path: Path, wheel_present: bool) -> None:
    source = tmp_path / "source"
    package = source / "src" / "fallback_app"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname="fallback-app"\nversion="1.0.0"\n'
        '[project.scripts]\nfallback-app="fallback_app:main"\n',
        encoding="utf-8",
    )
    wheel = tmp_path / "fallback_app-1.0.0-py3-none-any.whl"
    if wheel_present:
        wheel.write_bytes(b"not a wheel")
    destination = emit(
        tmp_path / "application", distribution="fallback-app", version="1.0.0",
        requires_python=">=3.10", commands={"fallback-app": "fallback_app:main"},
        wheels={"fallback-app": wheel}, source_fallbacks={"fallback-app": source},
    )
    manifest = (destination / "pyproject.toml").read_text()
    if wheel_present:
        assert (destination / "wheels" / wheel.name).read_bytes() == b"not a wheel"
        assert not (destination / "source").exists()
    else:
        assert 'path = "source/fallback-app", editable = false' in manifest
        assert (destination / "source" / "fallback-app" / "src" / "fallback_app" /
                "__init__.py").read_text() == "VALUE = 1\n"
        assert not (destination / "wheels" / wheel.name).exists()


@pytest.fixture(scope="session")
def application_python(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("a real uv executable is required")
    root = tmp_path_factory.mktemp("application-managed-python")
    home = root / "home"
    home.mkdir()
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("UV_") and key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
    }
    environment.update(
        HOME=str(home), USERPROFILE=str(home),
        UV_PYTHON_INSTALL_DIR=str(root / "python"), UV_CACHE_DIR=str(root / "cache"),
    )
    if os.name == "nt":
        environment.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    version = ".".join(map(str, sys.version_info[:3]))
    result = subprocess.run(
        [uv, "python", "install", "--no-bin", "--no-registry", version],
        env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return root / "python"


@pytest.fixture
def application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
    application_python: Path,
) -> tuple[Path, Path, Path, dict[str, str]]:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("a real uv executable is required")
    long_repair = getattr(request, "param", None) == "long-repair"
    standalone = getattr(request, "param", None) == "standalone-service"
    watch = getattr(request, "param", None) == "standalone-watch"
    distribution = "agent-ssh-service" if standalone else "fixture-app"
    component = "ssh-service" if standalone else "fixture-app"
    if watch:
        component = distribution = "agent-pull-requests"
    wheel_prefix = distribution.replace("-", "_") + "-1.0.0"
    root = tmp_path / "runtime root"
    if watch:
        root = tmp_path / "apps" / component
    artifact = tmp_path / "artifacts"
    artifact.mkdir()
    wheel = artifact / (wheel_prefix + "-py3-none-any.whl")
    files = {
        "fixture_app.py": (
            "import json, os, sys\nfrom pathlib import Path\n"
            "def cli():\n"
            "    if '--setup' in sys.argv:\n"
            "        Path(os.environ['FIXTURE_APP_HOME'], 'setup.json').write_text('setup')\n"
            "    if '--start' in sys.argv:\n"
            "        root = Path(os.environ['FIXTURE_APP_HOME'])\n"
            "        assert (root / 'current-version').is_file()\n"
            "        if '--slow-start' in sys.argv:\n"
            "            import time\n"
            "            time.sleep(0.5)\n"
            "        (root / 'started.json').write_text('started')\n"
            "    if '--unicode-output' in sys.argv:\n"
            "        print('\\u2192\\u03b1')\n"
            "    print(json.dumps({'args': sys.argv[1:], 'cwd': os.getcwd(), 'prefix': sys.prefix,\n"
            "                      'home': os.environ.get('FIXTURE_APP_HOME')}))\n"
            "    return 17 if '--fail' in sys.argv else 0\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(cli())\n"
        ).encode(),
        wheel_prefix + ".dist-info/METADATA": (
            f"Metadata-Version: 2.1\nName: {distribution}\nVersion: 1.0.0\n"
            "Requires-Python: >=3.10\n"
        ).encode(),
        wheel_prefix + ".dist-info/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode(),
    }
    if standalone:
        files["fixture_app.py"] = files["fixture_app.py"].replace(
            b"FIXTURE_APP_HOME", b"AGENT_SSH_SERVICE_HOME",
        )
    if watch:
        repo = Path(__file__).resolve().parents[1]
        for project in [repo / "plugins" / component, *(repo / "libs" / name for name in (
            "zdd", "single-instance-lease", "work-coalescing-singleton", "agent-procutil",
            "pr-filters", "update-driver",
        ))]:
            package = project / "src"
            for path in package.rglob("*.py"):
                files[path.relative_to(package).as_posix()] = path.read_bytes()
    public_removal = getattr(request, "param", None) == "public-removal"
    if public_removal:
        files["fixture_removal.py"] = (
            "import os, sys\n"
            "def main(*, provider, slot, workspace, arguments, global_bin, deadline):\n"
            "    assert arguments == ['--fixture']\n"
            "    assert sys.prefix == sys.base_prefix\n"
            "    packet = workspace / 'packet'\n"
            "    if os.path.lexists(packet):\n"
            "        plan = provider.read_application_removal(packet, deadline=deadline)\n"
            "    else:\n"
            "        plan = provider.plan_application_removal(\n"
            "            slot, component='fixture-app', global_bin=global_bin, deadline=deadline)\n"
            "        provider.prepare_application_removal(plan, packet, deadline=deadline)\n"
            "    provider.withdraw_application_publications(\n"
            "        packet, workspace / 'withdrawal.json', deadline=deadline)\n"
            "    provider.reclaim_application_removal(\n"
            "        packet, workspace / 'withdrawal.json', deadline=deadline)\n"
            "    return {'state': 'removed', 'python': sys.executable, 'callback': __file__}\n"
        ).encode()
    if getattr(request, "param", None) == "long-asset":
        member = "/".join(["fixture_assets", *["nested-resources" * 2] * 5, "operational.txt"])
        files[member] = b"retained operational asset\n"
    if getattr(request, "param", None) == "wheel-data":
        for scheme in ("data", "purelib", "platlib"):
            files[f"{wheel_prefix}.data/{scheme}/share/fixture-app/{scheme}.txt"] = (
                f"retained {scheme} asset\n".encode()
            )
    if getattr(request, "param", None) == "selector-lock":
        files["fixture_app.py"] = files["fixture_app.py"].replace(
            b"def cli():\n",
            (
                "def cli():\n"
                "    if '--setup' in sys.argv or '--start' in sys.argv:\n"
                "        import importlib.util\n"
                "        root = Path(os.environ['FIXTURE_APP_HOME'])\n"
                "        path = Path(sys.prefix).parent / 'runtime' / 'versioned_runtime_leases.py'\n"
                "        spec = importlib.util.spec_from_file_location('fixture_selector', path)\n"
                "        leases = importlib.util.module_from_spec(spec)\n"
                "        sys.modules[spec.name] = leases\n"
                "        spec.loader.exec_module(leases)\n"
                "        with leases._publication_lease(root, timeout=0):\n"
                "            with (root / 'callback-selection-checks').open('a') as log:\n"
                "                log.write(('setup' if '--setup' in sys.argv else 'start') + '\\n')\n"
                "        if '--start' in sys.argv:\n"
                "            path = path.with_name('versioned_runtime.py')\n"
                "            spec = importlib.util.spec_from_file_location('fixture_runtime', path)\n"
                "            runtime = importlib.util.module_from_spec(spec)\n"
                "            sys.modules[spec.name] = runtime\n"
                "            spec.loader.exec_module(runtime)\n"
                "            runtime.activate(root, Path(sys.prefix).parent.name, link_free=True)\n"
            ).encode(),
        )
    if long_repair:
        files["fixture_app.py"] += (
            b"\nif sys.argv[0] == '-c':\n"
            b"    assert Path.cwd().samefile(Path(sys.prefix).parent), 'wrong physical health cwd'\n"
        )
    rows = [
        (name, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode(),
         len(raw))
        for name, raw in files.items()
    ]
    record = wheel_prefix + ".dist-info/RECORD"
    output = io.StringIO()
    csv.writer(output, lineterminator="\n").writerows([*rows, (record, "", "")])
    files[record] = output.getvalue().encode()
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED if watch else zipfile.ZIP_STORED) as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    source = tmp_path / "actual source"
    source.mkdir()
    (source / "fixture_app.py").write_bytes(files["fixture_app.py"])
    if public_removal:
        (source / "fixture_removal.py").write_bytes(files["fixture_removal.py"])
    entry = "agent_pull_requests.__main__:main" if watch else "fixture_app:cli"
    (source / "pyproject.toml").write_text(
        f'[project]\nname="{distribution}"\nversion="1.0.0"\n'
        f'[project.scripts]\n{distribution}="{entry}"\n', encoding="utf-8",
    )
    source_hash = engine.runtime_source.assembly_hash(source)
    identity = engine.runtime_source.SourceIdentity(
        component, "1.0.0", "a" * 40, "b" * 40, source_hash,
        engine.runtime_source.runtime_version("1.0.0", "a" * 40, source_hash),
    )
    (source / "runtime-source.json").write_text(json.dumps(identity.document()), encoding="utf-8")
    digest = "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
    profile = {
        "component": component,
        "roots": [distribution],
        "release": {"identity": "source:" + identity.source_commit,
                    "sha256": "sha256:" + identity.assembly_hash},
        "wheels": [{
            "name": distribution, "version": "1.0.0", "filename": wheel.name,
            "sha256": digest, "requires_python": ">=3.10", "requires_dist": [],
            "provides_extras": [], "selected_extras": [],
        }],
    }
    selected = install_source.ProjectSource(source, identity, {
        "projects": {component: {"artifact": {"wheels": [
            {"name": distribution, "filename": wheel.name, "sha256": digest},
        ]}}},
    }, component)
    with retain_wheel_inputs(
        {wheel.name: wheel}, {wheel.name: digest}, max_wheels=1,
        max_archive_bytes=1 << 20, max_total_bytes=1 << 20, max_snapshot_bytes=1 << 20,
        deadline=time.monotonic() + 60,
    ) as retained:
        inputs = engine.WheelInstallInputs(
            retained, json.dumps(profile, sort_keys=True, separators=(",", ":")),
            ((distribution, "1.0.0", wheel.name, digest),),
        )
        construction = install_source.application_inputs(selected, inputs)
    generation = construction["runtime_version"]
    if long_repair:
        generation += ".repair." + "c" * 32
        shortfall = 280 - len(str(root / "versions" / generation))
        if shortfall >= 0:
            root /= "physical-" + "r" * shortfall
    slot = root / "versions" / generation
    emit(
        slot, distribution=distribution, version="1.0.0",
        requires_python=f">={sys.version_info.major}.{sys.version_info.minor}",
        commands={distribution: entry} if watch else {distribution: entry, "fixture-alias": entry},
        wheels={distribution: wheel},
        setup=[] if watch else ["--setup"], start=["__source-start"] if watch else ["--start"],
        construction=construction, runtime_source=identity.document(),
        remove="fixture_removal:main" if public_removal else None,
    )
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("UV_") and key not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}
    }
    environment["UV_CACHE_DIR"] = str(root / "cache" / "uv")
    environment["UV_PYTHON_INSTALL_DIR"] = str(application_python)
    environment["UV_PYTHON_DOWNLOADS"] = "never"
    if watch:
        environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)
        environment["AGENT_PULL_REQUESTS_HOME"] = str(root)
    home = tmp_path / "home"
    home.mkdir()
    environment.update(HOME=str(home), USERPROFILE=str(home))
    if os.name == "nt":
        environment.update(HOMEDRIVE=home.drive, HOMEPATH=str(home)[len(home.drive):])
    flags = vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0
    result = subprocess.run(
        [uv, "lock", *(["--project", engine._native_retained_path(slot)] if long_repair else []),
         "--offline", "--python", sys.executable],
        cwd=tmp_path if long_repair else slot,
        env=environment, capture_output=True, text=True, timeout=30, creationflags=flags,
    )
    assert result.returncode == 0, result.stderr
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "fixture_app.py").write_text("raise RuntimeError('caller hijack')", encoding="utf-8")
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    return root, slot, caller, environment


@pytest.mark.parametrize("application", ["standalone-watch"], indirect=True)
def test_standalone_watch_install_stays_cold(application: tuple[Path, Path, Path, dict[str, str]]) -> None:
    root, slot, caller, environment = application
    result = invoke(slot / ("install.ps1" if os.name == "nt" else "install.sh"), [], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "current-version").read_text().strip() == slot.name
    assert json.loads((slot / "install-success.json").read_bytes()) == {"state": "installed", "version": slot.name}
    for directory in (Path(environment["AGENT_PULL_REQUESTS_HOME"]), root / "state", root / "run"):
        assert not list(directory.glob("watch-*"))
        assert not (directory / "agent-pull-requests-watch.lock").exists()
        assert not (directory / "active.json").exists()


def invoke(path: Path, arguments: list[str], caller: Path, environment: dict[str, str], *, host: str | None=None) -> subprocess.CompletedProcess[str]:
    if path.suffix == ".ps1":
        host = host or shutil.which("powershell.exe") or shutil.which("pwsh")
        if host is None:
            pytest.skip("PowerShell is unavailable")
        command: str | list[str] = [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path), *arguments]
    elif path.suffix == ".cmd":
        if os.name != "nt":
            pytest.skip("native CMD is unavailable")
        invocation = subprocess.list2cmdline([str(path), *arguments])
        command = f'"{os.environ["COMSPEC"]}" /d /s /c "{invocation}"'
    else:
        if os.name == "nt":
            pytest.skip("native POSIX execution is unavailable")
        command = [str(path), *arguments]
    return subprocess.run(
        command, cwd=caller, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )


@pytest.mark.parametrize("application", ["standalone-service"], indirect=True)
@pytest.mark.parametrize("failure", [
    pytest.param(None, id="accepted"), "component", "source", "profile", "wheel",
    "completion", "construction", "selection", "entry-point", "python",
])
def test_read_only_installed_application_source_under_publication_lease(application: tuple[Path, Path, Path, dict[str, str]], failure: tuple[None, ...] | str) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    extension = ".ps1" if os.name == "nt" else ".sh"
    installed = invoke(slot / ("install" + extension), [], caller, environment)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    (slot / "install-success.json").unlink()
    (root / "last-known-good").write_bytes(b"0.9.0\n")
    if failure == "source":
        path = slot / "runtime-source.json"
        data = json.loads(path.read_bytes())
        data["source_tree"] = "c" * 40
        path.write_text(json.dumps(data), encoding="utf-8")
    elif failure == "profile":
        path = slot / ".runtime-input-origins.json"
        data = json.loads(path.read_bytes())
        data["packages"]["agent-ssh-service"] = "file:///unselected.whl"
        path.write_text(json.dumps(data), encoding="utf-8")
    elif failure == "wheel":
        path = next((slot / "wheels").glob("*.whl"))
        with path.open("ab") as stream:
            stream.write(b"altered")
    elif failure == "completion":
        (slot / engine.runtime.COMPLETE_MARKER).unlink()
    elif failure == "construction":
        path = slot / "application.json"
        data = json.loads(path.read_bytes())
        data["construction"]["source_hash"] = "0" * 64
        path.write_text(json.dumps(data), encoding="utf-8")
    elif failure == "selection":
        (root / "current-version").write_bytes(b"1.0.0\n")
    python = sys.executable if failure == "python" else str(engine.runtime.slot_python(root, slot.name))
    script = r"""
import builtins, importlib.util, json, pathlib, subprocess, sys
slot, failure = pathlib.Path(sys.argv[1]), json.loads(sys.argv[2])
root = slot.parent.parent
def snapshot():
    files = {}
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        relative, state = path.relative_to(root), path.stat()
        try:
            data = path.read_bytes()
        except PermissionError:
            assert relative.parts[0] == '.publication-leases'
            data = ('held-native-lease', state.st_size)
        files[str(relative)] = state.st_mtime_ns, data
    return files
before = snapshot()
spec = importlib.util.spec_from_file_location('qualification_api', slot / 'install.py')
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)
original_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    assert name != 'fixture_app', 'reader imported the application'
    return original_import(name, *args, **kwargs)
def forbidden(*args, **kwargs):
    raise AssertionError('reader attempted lifecycle effects')
builtins.__import__ = guarded_import
api._write = forbidden
subprocess.run = forbidden
resources = api._resources
def guarded_resources(slot):
    runtime, engine = resources(slot)
    for action in ('construction_lease', 'retention_lease', '_publication_lease', 'mark_complete'):
        setattr(runtime, action, forbidden)
    return runtime, engine
api._resources = guarded_resources
try:
    result = api.qualify_installed_application(
        slot, component='wrong' if failure == 'component' else 'ssh-service',
        command='agent-ssh-service',
        entry_point='wrong:main' if failure == 'entry-point' else 'fixture_app:cli',
        deadline=__import__('time').monotonic() + 10,
    )
except (ValueError, RuntimeError) as error:
    assert failure is not None, str(error)
    assert snapshot() == before, 'reader changed the installation on refusal'
    print(json.dumps({'rejected': failure, 'reason': str(error)}))
else:
    assert failure is None, 'reader accepted invalid installed inputs'
    assert result.slot.samefile(slot)
    assert result.root.samefile(root)
    assert result.python.samefile(sys.executable)
    source = result.identity.document()
    assert source['plugin'] == 'ssh-service'
    assert source == json.loads((slot / 'runtime-source.json').read_bytes())
    assert snapshot() == before, 'reader changed the installation'
    print(json.dumps({'qualified': source, 'profile': result.profile_lock_id}))
"""
    with engine.runtime._publication_lease(root):
        result = subprocess.run(
            [engine._native_retained_path(python), "-I", "-B", "-c", script,
             str(slot), json.dumps(failure)],
            executable=engine._native_retained_path(python),
            cwd=caller, env=environment, capture_output=True, text=True, timeout=15,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    response = json.loads(result.stdout)
    assert ("qualified" in response) is (failure is None)


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_application_run_requires_prepared_environment(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    _root, slot, caller, environment = application
    result = invoke(slot / ("fixture-app" + extension), [], caller, environment)
    assert result.returncode != 0
    assert "not staged" in result.stderr
    assert f"install{extension}" in result.stderr
    assert "--stage" in result.stderr
    assert (slot / ("install" + extension)).is_file()
    assert not (slot / ".venv").exists()


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_removal_frontdoor_uses_external_python_before_target_environment_preflight(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    _root, slot, caller, environment = application
    for filename, text in slot_binstubs("fixture-app", "fixture_app:cli", removal=True).items():
        path = slot / filename
        path.write_text(text, encoding="utf-8", newline="")
        if not path.suffix or path.suffix == ".sh":
            path.chmod(0o700)
    (slot / "install.py").write_text(
        "import json, sys\n"
        "print(json.dumps({'args': sys.argv[1:], 'prefix': sys.prefix, "
        "'python': sys.executable, 'isolated': sys.flags.isolated}))\n"
        "raise SystemExit(23)\n",
        encoding="utf-8",
    )
    poison = caller / "foreign-environment"
    environment.update(
        UV_PROJECT=str(slot), UV_PROJECT_ENVIRONMENT=str(poison),
        UV_PYTHON=str(caller / "not-python"), VIRTUAL_ENV=str(poison),
        PYTHONPATH=str(caller), PYTHONHOME=str(caller),
    )
    result = invoke(
        slot / ("fixture-app" + extension),
        ["uninstall", "--workspace", "space value", "", "--instance-id", "a" * 32],
        caller, environment,
    )
    assert result.returncode == 23, result.stdout + result.stderr
    record = json.loads(result.stdout)
    assert record["args"] == [
        "uninstall", "--workspace", "space value", "", "--instance-id", "a" * 32,
    ]
    assert record["isolated"] == 1
    assert not Path(record["prefix"]).resolve().is_relative_to(slot.resolve())
    assert not Path(record["python"]).resolve().is_relative_to(slot.resolve())
    assert not (slot / ".venv").exists()
    assert not poison.exists()
    ordinary = invoke(slot / ("fixture-app" + extension), ["status"], caller, environment)
    assert ordinary.returncode != 0
    assert "not staged" in ordinary.stderr


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_undeclared_removal_keeps_ordinary_application_launch_contract(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    _root, slot, caller, environment = application
    result = invoke(slot / ("fixture-app" + extension), ["uninstall"], caller, environment)
    assert result.returncode != 0
    assert "not staged" in result.stderr
    assert not (slot / ".venv").exists()


@pytest.mark.parametrize("application", ["public-removal"], indirect=True)
def test_real_public_removal_and_retained_entry_retry_after_source_and_slot_loss(
    application: tuple[Path, Path, Path, dict[str, str]],
) -> None:
    root, slot, caller, environment = application
    extension = ".ps1" if os.name == "nt" else ".sh"
    installed = invoke(slot / ("install" + extension), [], caller, environment)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    shutil.rmtree(root.parent / "actual source")
    workspace = root.parent / "external removal"
    result = invoke(
        slot / ("fixture-app" + extension),
        ["uninstall", "--workspace", str(workspace), "--fixture"], caller, environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = json.loads(result.stdout)
    assert record["state"] == "removed"
    assert not slot.exists()
    assert not (root / "current-version").exists()
    assert not Path(record["python"]).resolve().is_relative_to(root.resolve())
    assert Path(record["callback"]).is_relative_to(workspace / "helper" / "wheels")
    retry = subprocess.run(
        [record["python"], "-I", "-B", str(workspace / "packet" / "install.py"),
         "uninstall", "--workspace", str(workspace), "--fixture"],
        cwd=caller, env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert json.loads(retry.stdout)["state"] == "removed"


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_prepared_application_ignores_ambient_python_selection(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    _root, slot, caller, environment = application
    managed = Path(environment["UV_PYTHON_INSTALL_DIR"])
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    before = (slot / "uv.lock").read_bytes()
    poison = caller / ("python.exe" if os.name == "nt" else "python")
    poison.write_text("not an interpreter", encoding="utf-8")
    poison.chmod(0o700)
    environment.update(
        UV_PYTHON=str(poison), UV_PYTHON_PREFERENCE="only-system",
        VIRTUAL_ENV=str(caller / "foreign-environment"),
        PATH=str(caller) + os.pathsep + environment["PATH"],
    )
    result = invoke(slot / ("fixture-app" + extension), ["space value", "--fail"], caller, environment)
    assert result.returncode == 17, result.stderr
    record = json.loads(result.stdout)
    assert record["args"] == ["space value", "--fail"]
    assert Path(record["prefix"]).samefile(slot / ".venv")
    configuration = dict(
        line.split(" = ", 1) for line in (slot / ".venv" / "pyvenv.cfg").read_text().splitlines()
        if " = " in line
    )
    assert Path(configuration["home"]).resolve().is_relative_to(managed.resolve())
    assert (slot / "uv.lock").read_bytes() == before
    assert not (caller / "foreign-environment").exists()


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_isolated_frontdoor_prints_unicode_without_environment_encoding(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    _root, slot, caller, environment = application
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    environment.update(PYTHONUTF8="0", PYTHONIOENCODING="ascii", UV_PYTHON=sys.executable)
    result = invoke(slot / ("fixture-app" + extension), ["--unicode-output"], caller, environment)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == "\u2192\u03b1"


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_install_stage_uses_uv_without_touching_root_selection(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    root, slot, caller, environment = application
    environment.update(UV_PYTHON=sys.executable, UV_PROJECT_ENVIRONMENT=str(caller / "wrong-env"),
                       UV_NO_SYNC="1", PYTHONPATH=str(caller), VIRTUAL_ENV=str(caller / "wrong-env"))
    result = invoke(slot / ("install" + extension), ["--stage"],
                    caller, environment)
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    assert record == {"state": "staged", "slot": str(slot.resolve())}
    assert (slot / ".venv" / "pyvenv.cfg").is_file()
    interpreter = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert interpreter.is_file() and not interpreter.is_symlink()
    assert not (root / "current-version").exists()
    assert not (root / ".venv").exists()
    assert not (caller / "wrong-env").exists()
    assert not (root / "setup.json").exists()
    assert not (root / "started.json").exists()
    assert not (slot / engine.runtime.COMPLETE_MARKER).exists()
    assert not (slot / ".runtime-input-origins.json").exists()
    assert not (slot / ".runtime-bootstrap").exists()
    assert not (Path(environment["HOME"]) / ".local" / "bin").exists()


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_regular_install_runs_setup_publishes_then_starts(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    result = invoke(slot / ("install" + extension), [], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout.splitlines()[-1])["state"] == "installed"
    assert (root / "setup.json").read_text() == "setup"
    assert (root / "started.json").read_text() == "started"
    assert (root / "current-version").read_text().strip() == slot.name
    assert (slot / "install-success.json").is_file()
    completion = json.loads((slot / engine.runtime.COMPLETE_MARKER).read_text())
    declaration = json.loads((slot / "application.json").read_text())
    assert completion["payload_hash"] == declaration["construction"]["payload_hash"]
    assert not (root / ".venv").exists()
    globals_root = Path(environment["HOME"]) / ".local" / "bin"
    followup = invoke(globals_root / ("fixture-app" + extension), ["--fail", "", "\u03b1", "100% ready!"],
                      caller, environment)
    assert followup.returncode == 17, followup.stderr
    assert json.loads(followup.stdout)["args"] == ["--fail", "", "\u03b1", "100% ready!"]
    alias = invoke(globals_root / ("fixture-alias" + extension), ["--fail"], caller, environment)
    assert alias.returncode == 17, alias.stderr


@pytest.mark.parametrize("application", ["wheel-data"], indirect=True)
def test_generated_install_verifies_relocated_wheel_data(
    application: tuple[Path, Path, Path, dict[str, str]],
) -> None:
    root, slot, caller, environment = application
    result = invoke(slot / ("install.ps1" if os.name == "nt" else "install.sh"),
                    [], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout.splitlines()[-1])["state"] == "installed"
    assert (root / "current-version").read_text().strip() == slot.name
    assert (slot / "install-success.json").is_file()
    receipt = json.loads((slot / ".runtime-input-origins.json").read_text())
    wheels = engine.WheelReuseInputs(
        slot.name, json.dumps(receipt["wheel_inputs"], sort_keys=True, separators=(",", ":")),
        time.monotonic() + 60,
    )
    python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def run(arguments: list[str]) -> None:
        subprocess.run(
            arguments, cwd=caller, env=environment, capture_output=True, text=True,
            timeout=30, check=True,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )

    def verify() -> None:
        engine.verify_installed_inputs(
            slot, python, "fixture_app", origins=receipt["packages"], extras=(),
            local_packages=tuple(receipt["local_packages"]), excluded_packages=[],
            wheel_inputs=wheels, require_frozen_origin=False, run=run,
        )

    verify()
    for scheme in ("data", "purelib", "platlib"):
        asset = next((slot / ".venv").rglob(f"{scheme}.txt"))
        contents = asset.read_bytes()
        assert contents == f"retained {scheme} asset\n".encode()
        asset.write_bytes(b"X" + contents[1:])
        with pytest.raises(engine.DependencyPolicyError, match="input evidence differs"):
            verify()
        asset.write_bytes(contents)
        retained = asset.with_suffix(".missing")
        asset.rename(retained)
        with pytest.raises(engine.DependencyPolicyError, match="input evidence differs"):
            verify()
        retained.rename(asset)
    verify()


@pytest.mark.parametrize("application", ["wheel-data"], indirect=True)
@pytest.mark.parametrize("damage", [
    "tamper", "missing",
    pytest.param("escape", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX symlink control")),
])
def test_relocated_wheel_data_damage_blocks_completion(
    application: tuple[Path, Path, Path, dict[str, str]], damage: str,
) -> None:
    root, slot, caller, environment = application
    entry = slot / ("install.ps1" if os.name == "nt" else "install.sh")
    staged = invoke(entry, ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    asset = slot / ".venv/share/fixture-app/data.txt"
    if damage == "tamper":
        contents = asset.read_bytes()
        asset.write_bytes(b"X" + contents[1:])
    else:
        outside = caller / "outside.txt"
        asset.rename(outside)
        if damage == "escape":
            asset.symlink_to(outside)
    result = invoke(entry, [], caller, environment)
    assert result.returncode != 0, result.stdout + result.stderr
    expected = {
        "tamper": "installed content differs from its wheel",
        "missing": "FileNotFoundError",
        "escape": "installed member differs from its wheel",
    }
    assert expected[damage] in result.stderr
    if damage == "missing":
        assert repr(str(asset))[1:-1] in result.stderr
    assert not (root / "current-version").exists()
    assert not (root / "setup.json").exists()
    assert not (root / "started.json").exists()
    assert not (slot / "install-success.json").exists()
    assert not (slot / engine.runtime.COMPLETE_MARKER).exists()


@pytest.mark.parametrize("application", ["selector-lock"], indirect=True)
def test_regular_install_callbacks_can_update_selection_without_parent_lock(application: tuple[Path, Path, Path, dict[str, str]]) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    result = invoke(slot / ("install.ps1" if os.name == "nt" else "install.sh"),
                    [], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "callback-selection-checks").read_text().splitlines() == ["setup", "start"]
    assert (root / "current-version").read_text().strip() == slot.name
    assert (root / "last-known-good").read_text().strip() == slot.name
    assert (slot / "install-success.json").is_file()


@pytest.mark.parametrize("start_budget,succeeds", [(0.1, False), (10, True)])
def test_real_application_callback_obeys_selected_finite_budget(
    application: tuple[Path, Path, Path, dict[str, str]], start_budget: float, succeeds: bool,
) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    path = slot / "application.json"
    record = json.loads(path.read_text())
    record.update(
        start=["--start", "--slow-start"],
        callback_timeout_seconds={"start": start_budget},
    )
    path.write_text(json.dumps(record))
    result = invoke(
        slot / ("install.ps1" if os.name == "nt" else "install.sh"),
        [], caller, environment,
    )
    assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
    assert (root / "current-version").read_text().strip() == slot.name
    assert (slot / "install-success.json").is_file() is succeeds
    assert (root / "last-known-good").is_file() is succeeds
    assert (root / "started.json").is_file() is succeeds
    if not succeeds:
        assert "startup outcome is unknown" in result.stderr
        assert "TimeoutExpired" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy path-length behavior")
@pytest.mark.parametrize("application", ["long-asset"], indirect=True)
def test_installed_wheel_health_keeps_long_path_content_checks(application: tuple[Path, Path, Path, dict[str, str]]) -> None:
    _root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    result = invoke(slot / "install.cmd", [], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    record = json.loads((slot / ".runtime-input-origins.json").read_text())
    wheels = engine.WheelReuseInputs(
        slot.name, json.dumps(record["wheel_inputs"], sort_keys=True, separators=(",", ":")),
        time.monotonic() + 60,
    )
    legacy_calls = """
import pathlib
def legacy(operation):
    def call(path, *args, **kwargs):
        if 'fixture_assets' in path.parts and len(str(path)) >= 260 and not str(path).startswith(chr(92) * 2 + '?' + chr(92)):
            raise FileNotFoundError('legacy Windows path exceeds MAX_PATH')
        return operation(path, *args, **kwargs)
    return call
pathlib.Path.stat = legacy(pathlib.Path.stat)
pathlib.Path.open = legacy(pathlib.Path.open)
"""

    def run(arguments: list[str]) -> None:
        arguments = list(arguments)
        index = arguments.index("-c") + 1
        arguments[index] = legacy_calls + arguments[index]
        result = subprocess.run(
            arguments, executable=arguments[0], cwd=caller, env=environment,
            capture_output=True, text=True,
            timeout=30, creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
        )
        result.check_returncode()

    def verify() -> None:
        engine.verify_installed_inputs(
            slot, slot / ".venv" / "Scripts" / "python.exe", "fixture_app",
            origins=record["packages"], extras=tuple(record.get("extras", [])),
            local_packages=tuple(record["local_packages"]), excluded_packages=[],
            wheel_inputs=wheels, run=run,
        )

    verify()
    asset = next(Path(engine._native_retained_path(slot / ".venv")).rglob("operational.txt"))
    assert len(str(asset)) >= 260
    contents = asset.read_bytes()
    asset.write_bytes(b"X" + contents[1:])
    with pytest.raises(subprocess.CalledProcessError, match="non-zero exit status") as failure:
        verify()
    assert "installed content differs from its wheel" in failure.value.stderr


@pytest.mark.skipif(os.name != "nt", reason="native Windows long repair-slot cwd")
@pytest.mark.parametrize("application", ["long-repair"], indirect=True)
@pytest.mark.parametrize("host_name", ["powershell.exe", "pwsh"])
def test_generated_install_verifies_actual_long_repair_slot(application: tuple[Path, Path, Path, dict[str, str]], host_name: str) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    host = shutil.which(host_name)
    if host is None:
        pytest.skip(f"native {host_name} is unavailable")
    assert ".repair." in slot.name and len(str(slot)) >= 260
    assert (slot / "install.py").read_bytes() == Path(
        runtime_application_install.__file__,
    ).read_bytes()
    source = (slot / "runtime-source.json").read_bytes()
    declaration = (slot / "application.json").read_bytes()
    print(json.dumps({"repair_slot_length": len(str(slot))}))
    staged = invoke(slot / "install.ps1", ["--stage"], caller, environment, host=host)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    python = engine.runtime.slot_python(root, slot.name)
    assert python is not None
    print(json.dumps({"repair_python_length": len(str(python))}))
    installed = invoke(slot / "install.ps1", [], caller, environment, host=host)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    completion = json.loads((slot / engine.runtime.COMPLETE_MARKER).read_bytes())
    construction = json.loads(declaration)["construction"]
    assert completion["payload_hash"] == construction["payload_hash"]
    assert (root / "current-version").read_text().strip() == slot.name
    assert (slot / "runtime-source.json").read_bytes() == source
    assert (slot / "application.json").read_bytes() == declaration
    command = invoke(slot / "fixture-app.ps1", ["--fail"], caller, environment, host=host)
    assert command.returncode == 17, command.stdout + command.stderr
    assert Path(json.loads(command.stdout)["prefix"]).samefile(slot / ".venv")


@pytest.mark.parametrize("foreign_interpreter", [False, True])
def test_retention_bootstrap_uses_the_completed_application_environment(
    application: tuple[Path, Path, Path, dict[str, str]], foreign_interpreter: bool,
) -> None:
    import runtime_launcher

    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    extension = ".cmd" if os.name == "nt" else ".sh"
    installed = invoke(slot / ("install" + extension), [], caller, environment)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    completion = (slot / engine.runtime.COMPLETE_MARKER).read_bytes()
    identity = runtime_launcher.runtime_identity(slot)
    metadata = (
        slot / engine.runtime.COMPLETE_MARKER,
        slot / ".runtime-bootstrap" / "runtime-generation",
    )
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in metadata}
    reused = invoke(slot / ("install" + extension), [], caller, environment)
    assert reused.returncode == 0, reused.stdout + reused.stderr
    assert runtime_launcher.runtime_identity(slot) == identity
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in metadata} == before
    python = sys.executable if foreign_interpreter else str(engine.runtime.slot_python(root, slot.name))
    interpreters = [python]
    if os.name == "nt" and not foreign_interpreter:
        interpreters.append(str(engine._native_retained_path(Path(python))))
    for python in interpreters:
        result = subprocess.run(
            [python, "-I", "-S", "-B", "-X", "utf8",
             str(slot / ".runtime-bootstrap" / "runtime_launcher.py"),
             "--runtime-identity", identity, "-m", "fixture_app", "--fail"],
            executable=python, cwd=caller, env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=30,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )
        if foreign_interpreter:
            assert result.returncode != 0
            assert "interpreter resolved outside its slot" in result.stderr
            assert not result.stdout.strip()
        else:
            assert result.returncode == 17, result.stdout + result.stderr
            assert Path(json.loads(result.stdout)["prefix"]).samefile(slot / ".venv")
    assert (slot / engine.runtime.COMPLETE_MARKER).read_bytes() == completion


@pytest.mark.parametrize("metadata", ["runtime-generation", ".install-complete.json"])
@pytest.mark.parametrize("kind", ["missing", "oversized", "malformed", "linked", "fifo"])
def test_retained_identity_refuses_unusable_metadata_before_launch(tmp_path: Path, metadata: str, kind: str) -> None:
    import runtime_launcher

    if kind in {"linked", "fifo"} and os.name == "nt":
        pytest.skip("POSIX metadata fixture")
    slot = tmp_path / "versions" / "1.2.3"
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "runtime-generation").write_text("1" * 32, encoding="ascii")
    completion = slot / ".install-complete.json"
    completion.write_text(json.dumps({
        "version": slot.name, "completed_at": "2026-01-01", "pid": 0, "payload_hash": "a" * 64,
    }), encoding="utf-8")
    path = bootstrap / metadata if metadata == "runtime-generation" else completion
    if kind == "malformed" and metadata == ".install-complete.json":
        pytest.skip("Completion schema admission belongs to the existing retention lease")
    if kind == "oversized":
        path.write_bytes(b"1" * 65537)
    elif kind == "malformed":
        path.write_text("not-a-generation", encoding="ascii")
    else:
        previous = path.with_name("original-metadata")
        path.rename(previous)
        if kind == "linked":
            path.symlink_to(previous)
        elif kind == "fifo":
            vars(os)["mkfifo"](path)
    with pytest.raises((OSError, ValueError)):
        runtime_launcher.runtime_identity(slot)


def test_retention_bootstrap_preserves_the_historical_direct_slot(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    slot = root / "versions" / "1.2.3"
    venv.EnvBuilder(with_pip=False).create(slot)
    python = engine.runtime.slot_python(root, slot.name)
    flags = vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0
    locations = subprocess.run(
        [str(python), "-I", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
        executable=str(python), capture_output=True, text=True, timeout=30, creationflags=flags,
    )
    assert locations.returncode == 0, locations.stderr
    (Path(locations.stdout.strip()) / "historical_fixture.py").write_text(
        "import sys\nprint(sys.prefix)\nraise SystemExit(7)\n", encoding="utf-8",
    )
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    for path in Path(engine.runtime.__file__).parent.glob("versioned_runtime*.py"):
        shutil.copyfile(path, bootstrap / path.name)
    shutil.copyfile(
        Path(runtime_application_install.__file__).with_name("runtime_launcher.py"),
        bootstrap / "runtime_launcher.py",
    )
    engine.runtime.mark_complete(root, slot.name, payload_hash="historical-fixture")
    result = subprocess.run(
        [str(python), "-I", "-S", "-B", "-X", "utf8",
         str(bootstrap / "runtime_launcher.py"), "-m", "historical_fixture"],
        executable=str(python), cwd=tmp_path, capture_output=True,
        text=True, timeout=30, creationflags=flags,
    )
    assert result.returncode == 7, result.stdout + result.stderr
    assert Path(result.stdout.strip()) == slot


@pytest.mark.parametrize("stage", [False, True])
def test_install_forwards_explicit_application_arguments_only_when_regular(application: tuple[Path, Path, Path, dict[str, str]], stage: bool) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    forwarded = ["--config", str(caller / "config with spaces.json"), "--role", "host"]
    extension = ".cmd" if os.name == "nt" else ".sh"
    result = invoke(
        slot / ("install" + extension),
        [*(["--stage"] if stage else []), "--", *forwarded], caller, environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    if stage:
        assert records == [{"state": "staged", "slot": str(slot)}]
        assert not (root / "setup.json").exists()
        assert not (root / "started.json").exists()
        assert not (root / "current-version").exists()
    else:
        assert records[0]["args"] == ["--setup", *forwarded]
        assert records[1]["args"] == ["--start", *forwarded]
        assert records[2]["state"] == "installed"
        record = json.loads((slot / "application.json").read_text())
        module_record = {**record, "module": "json.tool"}
        runtime_application_install._run(module_record, ["--help"], root, slot)
        with pytest.raises(RuntimeError, match="exit code 2"):
            runtime_application_install._run(
                module_record, ["--unrecognized-fixture-option"], root, slot,
            )


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_failed_start_retains_selection_without_claiming_installation(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    root, slot, caller, environment = application
    record = json.loads((slot / "application.json").read_text())
    record["start"] = ["--fail"]
    (slot / "application.json").write_text(json.dumps(record), encoding="utf-8")
    environment["UV_PYTHON"] = sys.executable
    result = invoke(slot / ("install" + extension), [], caller, environment)
    assert result.returncode != 0
    assert "startup outcome is unknown" in result.stderr
    assert (root / "current-version").read_text().strip() == slot.name
    assert not (root / "last-known-good").exists()
    assert not (slot / "install-success.json").exists()
    assert (Path(environment["HOME"]) / ".local" / "bin" / "fixture-app.cmd").is_file()
    assert (Path(environment["HOME"]) / ".local" / "bin" / "fixture-alias.cmd").is_file()


def test_partial_selector_failure_restores_previous_publication(application: tuple[Path, Path, Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    extension = ".cmd" if os.name == "nt" else ".sh"
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stderr
    record = json.loads((slot / "application.json").read_text())
    record.update(setup=[], start=[])
    (slot / "application.json").write_text(json.dumps(record), encoding="utf-8")
    original = b"0.9.0.source.original\n"
    (root / "current-version").write_bytes(original)
    (root / "last-known-good").write_bytes(original)
    spec = importlib.util.spec_from_file_location("_fixture_install", slot / "install.py")
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    replace = cast(Callable[[Path, Path], None], installer.os.replace)

    def fail_last_good(source: Path, destination: Path) -> None:
        if Path(destination) == root / "last-known-good":
            raise OSError("injected publication failure")
        return replace(source, destination)

    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.setattr(sys, "executable", str(
        slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    ))
    monkeypatch.setattr(installer.os, "replace", fail_last_good)
    global_bin = root / "global"
    with pytest.raises(OSError, match="injected publication failure"):
        installer.install(slot, stage=False, global_bin=global_bin)
    assert (root / "current-version").read_bytes() == original
    assert (root / "last-known-good").read_bytes() == original
    assert not [path for path in global_bin.iterdir() if path.name != ".publication-leases"]
    assert not (slot / "install-success.json").exists()


@pytest.mark.parametrize("failure_point", ["after-start", "after-success", "direct-exit"])
def test_real_qualification_finishes_before_install_success(
    application: tuple[Path, Path, Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch, failure_point: str,
) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    extension = ".cmd" if os.name == "nt" else ".sh"
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stderr
    spec = importlib.util.spec_from_file_location("_qualification_install", slot / "install.py")
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    load = installer._load
    success = slot / "install-success.json"
    trigger = success if failure_point == "after-success" else root / "started.json"

    def observed_load(path: Path, name: str) -> ModuleType:
        module = load(path, name)
        if name == "_application_engine":
            verify = cast(Callable[..., None], module.verify_application_wheels)

            def guarded_verify(*args: Any, **kwargs: Any) -> None:
                if trigger.exists():
                    raise RuntimeError("injected qualification failure " + failure_point)
                return verify(*args, **kwargs)

            monkeypatch.setattr(module, "verify_application_wheels", guarded_verify)
        return cast(ModuleType, module)

    monkeypatch.setattr(installer, "_load", observed_load)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.setattr(sys, "executable", str(
        slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    ))
    if failure_point == "direct-exit":
        record = json.loads((slot / "application.json").read_bytes())
        with pytest.raises(RuntimeError, match="injected qualification failure direct-exit"):
            with installer._qualified(slot, record):
                trigger.write_text("activation fixture", encoding="utf-8")
        assert not success.exists()
        assert not (root / "current-version").exists()
        return
    if failure_point == "after-start":
        with pytest.raises(installer.ApplicationStartupUncertain) as failed:
            installer.install(slot, stage=False, global_bin=root / "global")
        assert str(failed.value.__cause__) == "injected qualification failure after-start"
        assert not success.exists()
        assert not (root / "last-known-good").exists()
    else:
        assert installer.install(
            slot, stage=False, global_bin=root / "global",
        )["state"] == "installed"
        assert success.is_file()
        assert (root / "last-known-good").read_text().strip() == slot.name
    assert (root / "started.json").is_file()
    assert (root / "current-version").read_text().strip() == slot.name


@pytest.mark.parametrize("failure", ["missing-inputs", "source-mismatch", "installed-content"])
def test_unqualified_application_does_not_publish_or_run_setup(application: tuple[Path, Path, Path, dict[str, str]], failure: str) -> None:
    root, slot, caller, environment = application
    extension = ".cmd" if os.name == "nt" else ".sh"
    environment["UV_PYTHON"] = sys.executable
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stderr
    if failure == "installed-content":
        site = slot / ".venv" / (
            "Lib/site-packages" if os.name == "nt"
            else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        )
        (site / "fixture_app.py").write_text("raise RuntimeError('damaged installed content')\n")
    else:
        record = json.loads((slot / "application.json").read_text())
        if failure == "missing-inputs":
            record["construction"] = None
        else:
            record["construction"]["source_hash"] = "0" * 64
        (slot / "application.json").write_text(json.dumps(record), encoding="utf-8")
    result = invoke(slot / ("install" + extension), [], caller, environment)
    assert result.returncode != 0, result.stdout + result.stderr
    for path in (
        root / "current-version", root / "last-known-good", root / "setup.json",
        root / "started.json", slot / engine.runtime.COMPLETE_MARKER, slot / "install-success.json",
        Path(environment["HOME"]) / ".local" / "bin",
    ):
        assert not path.exists(), path


def test_regular_install_reuses_canonical_completion_without_restamping(application: tuple[Path, Path, Path, dict[str, str]]) -> None:
    root, slot, caller, environment = application
    extension = ".cmd" if os.name == "nt" else ".sh"
    environment["UV_PYTHON"] = sys.executable
    first = invoke(slot / ("install" + extension), [], caller, environment)
    assert first.returncode == 0, first.stdout + first.stderr
    marker = slot / engine.runtime.COMPLETE_MARKER
    before = marker.read_bytes(), marker.stat().st_mtime_ns
    second = invoke(slot / ("install" + extension), [], caller, environment)
    assert second.returncode == 0, second.stdout + second.stderr
    assert (marker.read_bytes(), marker.stat().st_mtime_ns) == before
    assert (root / "current-version").read_text().strip() == slot.name


def test_fresh_repair_generation_replaces_selection_and_retires_old_frontend(application: tuple[Path, Path, Path, dict[str, str]]) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    incoming = slot.with_name(slot.name + ".repair." + "d" * 32)
    assert not (slot / ".venv").exists()
    shutil.copytree(slot, incoming)
    extension = ".ps1" if os.name == "nt" else ".sh"
    first = invoke(slot / ("install" + extension), [], caller, environment)
    assert first.returncode == 0, first.stdout + first.stderr
    original = (slot / engine.runtime.COMPLETE_MARKER).read_bytes()
    assert not (incoming / ".venv").exists()
    updated = invoke(incoming / ("install" + extension), [], caller, environment)
    assert updated.returncode == 0, updated.stdout + updated.stderr
    assert json.loads(updated.stdout.splitlines()[-1])["state"] == "installed"
    for selector in ("current-version", "last-known-good"):
        assert (root / selector).read_text().strip() == incoming.name
    assert (slot / engine.runtime.COMPLETE_MARKER).read_bytes() == original
    selected_python = incoming / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    collected = subprocess.run(
        [str(selected_python), "-I", "-B", str(incoming / "runtime" / "versioned_runtime.py"),
         "--root", str(root), "--json", "gc", "--protect-pids", "--min-age-days", "0"],
        executable=engine._native_retained_path(selected_python),
        cwd=caller, env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert json.loads(collected.stdout) == {"removed": [slot.name]}
    assert not slot.exists() and selected_python.is_file()
    public = Path(environment["HOME"]) / ".local" / "bin" / ("fixture-app" + extension)
    result = invoke(public, ["--after-replacement"], caller, environment)
    assert result.returncode == 0, result.stdout + result.stderr
    facts = json.loads(result.stdout)
    assert Path(facts["prefix"]).samefile(incoming / ".venv")
    assert facts["args"] == ["--after-replacement"]


def test_definite_pre_ready_startup_failure_rolls_back_upgrade_to_last_known_good(
    application: tuple[Path, Path, Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    incoming = slot.with_name(slot.name + ".repair." + "e" * 32)
    shutil.copytree(slot, incoming)
    extension = ".cmd" if os.name == "nt" else ".sh"
    first = invoke(slot / ("install" + extension), [], caller, environment)
    assert first.returncode == 0, first.stdout + first.stderr
    assert (root / "current-version").read_text().strip() == slot.name
    assert (root / "last-known-good").read_text().strip() == slot.name

    staged = invoke(incoming / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stderr

    mod_name = "_test_rollback_installer"
    spec = importlib.util.spec_from_file_location(mod_name, incoming / "install.py")
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, mod_name, installer)
    spec.loader.exec_module(installer)
    qualification = installer._qualification()
    real_run = installer._run

    def failing_start_78(
        record: dict[str, Any], command: list[str], run_root: Path, run_slot: Path, *, timeout: float = 180,
    ) -> None:
        if command == record["start"]:
            raise qualification.ApplicationCommandFailed(installer.STARTUP_ROLLED_BACK_EXIT_CODE)
        real_run(record, command, run_root, run_slot, timeout=timeout)

    monkeypatch.setattr(installer, "_run", failing_start_78)
    monkeypatch.setattr(sys, "prefix", str(incoming / ".venv"))
    monkeypatch.setattr(sys, "executable", str(
        incoming / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    ))
    # Existing incumbent active.json must not break or block rollback to the incumbent.
    (root / "active.json").write_text(
        json.dumps({"active": {"version": slot.name}}), encoding="utf-8",
    )
    # An undeclared/legacy application (fixture-app with start=["--start"]) returning
    # exit 78 must NOT roll back; it retains ApplicationStartupUncertain.
    assert qualification._startup_rollback_admitted(installer, incoming) is False
    with pytest.raises(installer.ApplicationStartupUncertain):
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert (root / "current-version").read_text().strip() == incoming.name
    assert (root / "last-known-good").read_text().strip() == slot.name
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")

    # Verify capability admission accepts only rollback-safe applications with __source-start.
    app_json = incoming / "application.json"
    orig_app_text = app_json.read_text(encoding="utf-8")
    try:
        for app_name, start_cmd, expected in (
            ("agent-bridge", ["__source-start"], True),
            ("agent-dispatch", ["__source-start"], True),
            ("agent-bridge", ["--start"], False),
            ("fixture-app", ["__source-start"], False),
        ):
            data = json.loads(orig_app_text)
            data["name"] = app_name
            data["start"] = start_cmd
            app_json.write_text(json.dumps(data), encoding="utf-8")
            assert qualification._startup_rollback_admitted(installer, incoming) is expected
    finally:
        app_json.write_text(orig_app_text, encoding="utf-8")

    monkeypatch.setattr(qualification, "_startup_rollback_admitted", lambda _inst, _slot: True)
    with pytest.raises(installer.ApplicationStartupRolledBack) as rolled_back:
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert rolled_back.value.restored == slot.name
    assert (root / "current-version").read_text().strip() == slot.name
    assert (root / "last-known-good").read_text().strip() == slot.name
    assert not (incoming / "install-success.json").exists()

    # Reactivating a previously installed slot that already carries a historical
    # install-success.json receipt must still roll back on confirmed exit 78.
    (incoming / "install-success.json").write_text(
        json.dumps({"state": "installed", "version": incoming.name}), encoding="utf-8",
    )
    with pytest.raises(installer.ApplicationStartupRolledBack) as reactivate_rolled_back:
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert reactivate_rolled_back.value.restored == slot.name
    assert (root / "current-version").read_text().strip() == slot.name
    assert (root / "last-known-good").read_text().strip() == slot.name
    (incoming / "install-success.json").unlink()

    # If active.json already names the incoming slot (e.g. a concurrent standalone
    # startup published it), rollback must be refused.
    def failing_start_78_after_incoming_route_published(
        record: dict[str, Any], command: list[str], run_root: Path, run_slot: Path, *, timeout: float = 180,
    ) -> None:
        if command == record["start"]:
            (run_root / "active.json").write_text(
                json.dumps({"active": {"version": run_slot.name}}), encoding="utf-8",
            )
            raise qualification.ApplicationCommandFailed(installer.STARTUP_ROLLED_BACK_EXIT_CODE)
        real_run(record, command, run_root, run_slot, timeout=timeout)

    monkeypatch.setattr(installer, "_run", failing_start_78_after_incoming_route_published)
    with pytest.raises(installer.ApplicationStartupUncertain):
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert (root / "current-version").read_text().strip() == incoming.name
    assert (root / "last-known-good").read_text().strip() == slot.name
    # Restore incumbent selection + active.json for subsequent assertions.
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    (root / "active.json").write_text(
        json.dumps({"active": {"version": slot.name}}), encoding="utf-8",
    )

    # Configured separate routing directory (e.g. AGENT_BRIDGE_CONFIG_DIR) naming the
    # incoming slot must also block rollback even when <root>/active.json names incumbent.
    separate_routing = root.parent / "separate-routing"
    separate_routing.mkdir(exist_ok=True)
    (separate_routing / "active.json").write_text(
        json.dumps({"active": {"version": incoming.name}}), encoding="utf-8",
    )
    app_json = incoming / "application.json"
    orig_app_text = app_json.read_text(encoding="utf-8")
    try:
        app_data = json.loads(orig_app_text)
        app_data["name"] = "agent-bridge"
        app_json.write_text(json.dumps(app_data), encoding="utf-8")
        monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(separate_routing))
        assert qualification._active_route_names_slot(installer, root, incoming) is True
        # Normalized PEP 440 route versions match hyphenated slot spellings (dev/post/rc/a/b).
        norm_route = separate_routing / "norm-active.json"
        for active_ver, slot_ver in (
            ("0.4.1.dev3", "0.4.1-dev3"),
            ("1.2.3rc1", "1.2.3-rc1"),
            ("1.2.3a1", "1.2.3-a1"),
            ("1.2.3b2", "1.2.3-b2"),
        ):
            norm_route.write_text(json.dumps({"active": {"version": active_ver}}), encoding="utf-8")
            assert qualification._active_route_file_names_slot(installer, norm_route, slot_ver) is True
        monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
        assert qualification._active_route_names_slot(installer, root, incoming) is False
    finally:
        app_json.write_text(orig_app_text, encoding="utf-8")

    # Overlapping startup attempt (newer .startup-attempt token or active.json for slot)
    # must prevent the first installer from rolling back underneath the newer startup.
    def failing_start_78_after_overlapping_attempt(
        record: dict[str, Any], command: list[str], run_root: Path, run_slot: Path, *, timeout: float = 180,
    ) -> None:
        if command == record["start"]:
            (run_root / ".startup-attempt").write_text(f"{run_slot.name}:newer-attempt\n", encoding="ascii")
            raise qualification.ApplicationCommandFailed(installer.STARTUP_ROLLED_BACK_EXIT_CODE)
        real_run(record, command, run_root, run_slot, timeout=timeout)

    monkeypatch.setattr(installer, "_run", failing_start_78_after_overlapping_attempt)
    with pytest.raises(installer.ApplicationStartupUncertain):
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert (root / "current-version").read_text().strip() == incoming.name
    assert (root / "last-known-good").read_text().strip() == slot.name

    # Generic exit code 1 (uncertain outcome) must still raise ApplicationStartupUncertain.
    def failing_start_1(
        record: dict[str, Any], command: list[str], run_root: Path, run_slot: Path, *, timeout: float = 180,
    ) -> None:
        if command == record["start"]:
            raise qualification.ApplicationCommandFailed(1)
        real_run(record, command, run_root, run_slot, timeout=timeout)

    monkeypatch.setattr(installer, "_run", failing_start_1)
    with pytest.raises(installer.ApplicationStartupUncertain):
        installer.install(incoming, stage=False, global_bin=root / "global")
    assert (root / "current-version").read_text().strip() == incoming.name
    assert (root / "last-known-good").read_text().strip() == slot.name


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_global_uses_nested_home_relative_root(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    root, slot, caller, environment = application
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    nested = Path(environment["HOME"]) / ".fixture-app" / "engine"
    copied = nested / "versions" / slot.name
    shutil.copytree(slot, copied)
    (nested / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    globals_root = root / "nested-global"
    globals_root.mkdir()
    for name, text in global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app/engine",
    ).items():
        path = globals_root / name
        path.write_text(text, encoding="utf-8", newline="")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    environment.pop("FIXTURE_APP_HOME", None)
    environment["UV_PYTHON"] = sys.executable
    result = invoke(globals_root / ("fixture-app" + extension), ["--fail"], caller, environment)
    assert result.returncode == 17, result.stderr
    facts = json.loads(result.stdout)
    assert Path(facts["prefix"]).samefile(copied / ".venv")
    assert facts["home"] and Path(facts["home"]).samefile(nested)


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_global_forwards_to_slot_uv_and_preserves_failure(application: tuple[Path, Path, Path, dict[str, str]], extension: str) -> None:
    root, slot, caller, environment = application
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    binaries = root / "global"
    binaries.mkdir()
    for name, text in global_binstubs("fixture-app", "FIXTURE_APP_HOME", ".fixture-app").items():
        path = binaries / name
        path.write_text(text, encoding="utf-8", newline="")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    environment.update(FIXTURE_APP_HOME=str(root), UV_PYTHON=sys.executable)
    result = invoke(binaries / ("fixture-app" + extension), ["--fail", "space value", "100% ready!"],
                    caller, environment)
    assert result.returncode == 17, result.stderr
    record = json.loads(result.stdout)
    assert record["args"] == ["--fail", "space value", "100% ready!"]
    assert Path(record["cwd"]) == caller
    assert Path(record["prefix"]).samefile(slot / ".venv")


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
@pytest.mark.parametrize("inherited", [
    "legacy", "legacy-trailing", "legacy-separators", "sibling-app", "explicit", "case-distinct",
    pytest.param("sibling-spelling", marks=pytest.mark.skipif(os.name != "nt", reason="Windows spelling")),
])
def test_global_maps_inherited_footprint_root_to_baked_root(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str, inherited: str,
) -> None:
    root, slot, caller, environment = application
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    home = Path(environment["HOME"])
    selected = home / ".copilot-extensions" / "apps" / "fixture-app"
    copied = selected / "versions" / slot.name
    shutil.copytree(slot, copied)
    (selected / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    legacy = home / ".fixture-app"
    (legacy / "versions" / slot.name / "payload").mkdir(parents=True)
    (legacy / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    doors = root / "selected-global"
    doors.mkdir()
    for name, text in global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=selected,
    ).items():
        path = doors / name
        path.write_text(text, encoding="utf-8", newline="")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    # Windows names one directory however a pin spells it; POSIX keeps a
    # case-distinct directory as an explicit custom root.
    distinct = home / ".FIXTURE-APP"
    explicit = os.name != "nt" and inherited == "case-distinct"
    if explicit:
        if distinct.exists():
            pytest.skip("case-insensitive POSIX file system")
        distinct.symlink_to(root, target_is_directory=True)
    environment["FIXTURE_APP_HOME"] = {
        "legacy": str(legacy),
        "legacy-trailing": str(legacy) + os.sep,
        "legacy-separators": str(legacy).replace("\\", "/"),
        "sibling-app": str(home / ".copilot-extensions" / "apps" / "other-app"),
        "sibling-spelling": str(home).swapcase().replace("\\", "/") + "\\.Copilot-Extensions/APPS\\other-app",
        "explicit": str(root),
        "case-distinct": str(home).swapcase() + "\\.FIXTURE-APP\\" if os.name == "nt" else str(distinct),
    }[inherited]
    environment["UV_PYTHON"] = sys.executable
    result = invoke(doors / ("fixture-app" + extension), ["--fail"], caller, environment)
    assert result.returncode == 17, result.stdout + result.stderr
    facts = json.loads(result.stdout)
    explicit = explicit or inherited == "explicit"
    expected_root, expected_slot = (root, slot) if explicit else (selected, copied)
    assert Path(facts["prefix"]).samefile(expected_slot / ".venv")
    assert facts["home"] and Path(facts["home"]).samefile(expected_root)


def _posix_shell() -> tuple[Path, str]:
    """A POSIX shell and the PATH tail that supplies its utilities."""
    if os.name != "nt":
        return Path("/bin/sh"), os.environ.get("PATH", "")
    # Never invoke Windows' bash.exe alias (which launches WSL). Git's own
    # bin\sh.exe launcher prepends its utilities, which would hide a PATH shim.
    git = shutil.which("git")
    utilities = Path(git).parent.parent / "usr" / "bin" if git else None
    if utilities is None or not (utilities / "sh.exe").is_file():
        pytest.skip("native Git Bash is unavailable")
    return utilities / "sh.exe", str(utilities)


@pytest.mark.parametrize("windows", [
    pytest.param(True, id="windows"),
    pytest.param(False, id="posix", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX spelling")),
])
@pytest.mark.parametrize(("inherited", "folds"), [
    ("unset", 0), ("legacy", 0), ("legacy-trailing", 0), ("sibling-app", 0), ("custom", 0),
    ("case-distinct", 1),
])
def test_global_shell_door_maps_inherited_root_without_per_profile_processes(
    tmp_path: Path, windows: bool, inherited: str, folds: int,
) -> None:
    """Every launch runs the pin check, so canonical spellings spawn nothing and
    other footprint-shaped Windows spellings fold once, not once per path."""
    shell, utilities = _posix_shell()
    home = tmp_path / "home"
    selected = home / ".copilot-extensions" / "apps" / "fixture-app"
    custom = tmp_path / "custom"
    for root in (selected, custom):
        (root / "versions" / "1").mkdir(parents=True)
        (root / "current-version").write_text("1\n", encoding="utf-8")
        script = root / "versions" / "1" / "fixture-app.sh"
        script.write_text('#!/bin/sh\nprintf \'%s\\n\' "$FIXTURE_APP_HOME"\n', encoding="utf-8", newline="\n")
        script.chmod(0o700)
    door = tmp_path / "fixture-app.sh"
    door.write_text(
        global_binstubs("fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=selected)[door.name],
        encoding="utf-8", newline="",
    )
    door.chmod(0o700)
    shims = tmp_path / "shims"
    shims.mkdir()
    log = tmp_path / "tr.log"
    shim = shims / "tr"
    shim.write_text('#!/bin/sh\necho tr >>"$TR_LOG"\nexec /usr/bin/tr "$@"\n', encoding="utf-8", newline="\n")
    shim.chmod(0o700)
    spelled = str(home).swapcase().replace("\\", "/")
    distinct = home / ".FIXTURE-APP"
    pin = {
        "unset": "",
        "legacy": str(home / ".fixture-app"),
        "legacy-trailing": str(home / ".fixture-app") + os.sep,
        "sibling-app": str(home / ".copilot-extensions" / "apps" / "other-app"),
        "custom": str(custom),
        "case-distinct": spelled + "\\.FIXTURE-APP\\" if windows else str(distinct),
    }[inherited]
    explicit = inherited == "custom"
    if not windows and inherited == "case-distinct":
        # POSIX keeps a case-distinct directory as an explicit custom root.
        distinct.symlink_to(custom, target_is_directory=True)
        explicit, folds = True, 0
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"OS", "HOME", "USERPROFILE", "PATH", "FIXTURE_APP_HOME"}
    }
    environment.update(
        PATH=str(shims) + os.pathsep + utilities, TR_LOG=str(log),
        HOME=str(home), USERPROFILE=str(home), FIXTURE_APP_HOME=pin,
    )
    if windows:
        environment["OS"] = "Windows_NT"
    result = subprocess.run(
        [str(shell), str(door)], env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(result.stdout.strip()).samefile(custom if explicit else selected)
    assert (log.read_text(encoding="utf-8").count("tr") if log.exists() else 0) == folds


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
@pytest.mark.parametrize("version", ["..", "1/../../outside", "1 & echo unsafe"])
def test_global_refuses_invalid_marker_without_invocation(application: tuple[Path, Path, Path, dict[str, str]], extension: str, version: str) -> None:
    root, _slot, caller, environment = application
    binary = root / ("fixture-app" + extension)
    binary.write_text(
        global_binstubs("fixture-app", "FIXTURE_APP_HOME", ".fixture-app")[binary.name],
        encoding="utf-8", newline="",
    )
    if extension == ".sh":
        binary.chmod(0o700)
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    environment["FIXTURE_APP_HOME"] = str(root)
    result = invoke(binary, [], caller, environment)
    assert result.returncode != 0
    assert not result.stdout.strip()


@pytest.mark.parametrize("host_name", ["powershell.exe", "pwsh"])
def test_powershell_slot_launcher_forwards_pipeline_input(tmp_path: Path, host_name: str) -> None:
    host = shutil.which(host_name)
    if host is None:
        pytest.skip(f"{host_name} is unavailable")
    app_root = tmp_path / "root" / "apps" / "fixture-app"
    slot = app_root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    venv.EnvBuilder(with_pip=False).create(slot / ".venv")
    (slot / "uv.lock").write_text("", encoding="utf-8")
    site = (
        slot / ".venv" / "Lib" / "site-packages"
        if os.name == "nt"
        else next((slot / ".venv" / "lib").glob("python*/site-packages"))
    )
    (site / "fixture_app.py").write_text(
        "import json, sys\n"
        "sys.stderr.write('routed child diagnostic\\n')\n"
        "sys.stderr.flush()\n"
        "stdin = sys.stdin.buffer.read().decode('utf-8').splitlines()\n"
        "print(json.dumps({'args': sys.argv[1:], 'stdin': stdin}))\n"
        "raise SystemExit(37)\n",
        encoding="utf-8",
    )
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    launcher = slot / "fixture-app.ps1"
    launcher.write_text(slot_binstubs("fixture-app", "fixture_app")["fixture-app.ps1"], encoding="utf-8", newline="")
    installer = slot / "install.ps1"
    installer.write_text(slot_binstubs("fixture-app", "fixture_app")["install.ps1"], encoding="utf-8", newline="")
    removal = tmp_path / "removal" / "fixture-app.ps1"
    removal.parent.mkdir()
    removal.write_text(
        slot_binstubs("fixture-app", "fixture_app", removal=True)["fixture-app.ps1"],
        encoding="utf-8", newline="",
    )
    public = tmp_path / "global" / "fixture-app.ps1"
    public.parent.mkdir()
    public.write_text(
        global_binstubs("fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=app_root)["fixture-app.ps1"],
        encoding="utf-8", newline="",
    )
    environment = dict(os.environ)
    environment.pop("FIXTURE_APP_HOME", None)

    def quote(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"

    def run(script: str, env: dict[str, str] = environment) -> tuple[int, list[str], str]:
        result = subprocess.run(
            [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=60,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
        return result.returncode, lines, result.stdout + result.stderr

    def record(script: str) -> tuple[int, dict[str, Any]]:
        code, lines, output = run(script)
        assert len(lines) == 1, output
        return code, json.loads(lines[0])

    # Legacy argument passing must keep literal quotes, trailing backslashes and a
    # literal stop-parsing marker, the pipeline must stay UTF-8 through both the
    # global and slot launchers, and redirected native stderr must not end the call.
    arguments = ["status", "x y", "--%", 'say "hi there"', '{"k": "v w"}', "dir name\\", ""]
    quoted_arguments = " ".join("'" + argument.replace("'", "''") + "'" for argument in arguments)
    for entry in (launcher, public):
        code, facts = record(
            f"'a', 'b c', '\u03b1\u2192\u03b2' | & {quote(entry)} {quoted_arguments} 2>$null; exit $LASTEXITCODE"
        )
        assert code == 37
        assert facts["stdin"] == ["a", "b c", "\u03b1\u2192\u03b2"]
        assert facts["args"][-len(arguments):] == arguments
        code, facts = record(f"& {quote(entry)} status 2>$null; exit $LASTEXITCODE")
        assert code == 37
        assert facts["stdin"] == []
        assert facts["args"][-1] == "status"

    # Without uv on PATH, ordinary staged app execution still succeeds directly via
    # the slot venv interpreter, while uv-backed install and removal branches fail
    # explicitly with 127 rather than reporting the caller's prior success.
    empty = tmp_path / "empty"
    empty.mkdir()
    missing = dict(environment, PATH=str(empty))
    code, lines, output = run(
        f"$before = $env:PATH; $global:LASTEXITCODE = 0; & {quote(launcher)} status 2>$null; "
        f"$rc = $LASTEXITCODE; if ($env:PATH -cne $before) {{ throw 'PATH leaked' }}; exit $rc",
        missing,
    )
    assert code == 37, output
    assert len(lines) == 1 and json.loads(lines[0])["args"] == ["status"]
    for entry, argument in ((installer, "--stage"), (removal, "uninstall")):
        code, lines, output = run(
            f"$global:LASTEXITCODE = 0; & {quote(entry)} {argument} 2>$null; exit $LASTEXITCODE", missing,
        )
        assert code == 127, output
        assert not lines, output

    # A corrupt/unstartable staged interpreter must fail nonzero rather than
    # leaking a caller's prior zero $LASTEXITCODE.
    broken_slot = tmp_path / "broken" / "versions" / "1.0.0"
    (broken_slot / ".venv" / ("Scripts" if os.name == "nt" else "bin")).mkdir(parents=True)
    (broken_slot / "uv.lock").write_text("", encoding="utf-8")
    (broken_slot / ".venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    broken_py = broken_slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    broken_py.write_text("not-an-executable", encoding="utf-8")
    broken_launcher = broken_slot / "fixture-app.ps1"
    broken_launcher.write_text(
        slot_binstubs("fixture-app", "fixture_app")["fixture-app.ps1"], encoding="utf-8", newline="",
    )
    code, lines, output = run(
        f"$global:LASTEXITCODE = 0; & {quote(broken_launcher)} status 2>$null; exit $LASTEXITCODE",
        missing,
    )
    assert code != 0, output
    assert not lines, output


def test_existing_launcher_is_not_partially_overwritten(tmp_path: Path) -> None:
    (tmp_path / "install.cmd").write_text("retained", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_slot_binstubs(tmp_path, "fixture-app", "fixture_app")
    assert (tmp_path / "install.cmd").read_text(encoding="utf-8") == "retained"
    assert not (tmp_path / "fixture-app.ps1").exists()


def test_slot_binstubs_override_cross_drive_uv_cache_dir_and_preserve_same_drive(tmp_path: Path) -> None:
    """New-footprint launchers enforce same-drive UV_CACHE_DIR so --link-mode hardlink succeeds."""
    if os.name != "nt":
        pytest.skip("Windows drive-root hardlink guard test")
    host = shutil.which("pwsh") or shutil.which("powershell")
    assert host is not None

    app_root = tmp_path / "fixture-app"
    slot = app_root / "versions" / "1.0.0"
    (slot / ".venv" / "Scripts").mkdir(parents=True)
    for name in ("uv.lock", ".venv/pyvenv.cfg", ".venv/Scripts/python.exe"):
        (slot / name).write_text("", encoding="utf-8")
    binstubs = slot_binstubs("fixture-app", "fixture_app")
    for filename in ("fixture-app.ps1", "fixture-app.cmd", "install.ps1", "install.cmd", "install.sh"):
        (slot / filename).write_text(binstubs[filename], encoding="utf-8", newline="")

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "fake_uv.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'uv_cache_dir': os.environ.get('UV_CACHE_DIR', ''), 'args': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    (fake / "uv.cmd").write_text(f'@"{sys.executable}" "%~dp0fake_uv.py" %*\r\n', encoding="utf-8", newline="")

    expected_app_cache = str(app_root / "cache" / "uv")
    slot_drive = os.path.splitdrive(str(slot))[0].upper()
    other_drive = "Q:" if slot_drive != "Q:" else "Z:"
    cross_drive_cache = f"{other_drive}\\.tools\\uv-cache"
    same_drive_cache = str(tmp_path / "custom-same-drive-cache")

    base_env = dict(os.environ, PATH=str(fake) + os.pathsep + os.environ.get("PATH", ""))

    def run_ps1(entry: Path, uv_cache: str | None) -> dict[str, Any]:
        env = dict(base_env)
        if uv_cache is None:
            env.pop("UV_CACHE_DIR", None)
        else:
            env["UV_CACHE_DIR"] = uv_cache
        res = subprocess.run(
            [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(entry), "--stage"],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=60, creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
        )
        assert res.returncode == 0, res.stdout + res.stderr
        lines = [line for line in res.stdout.splitlines() if line.startswith("{")]
        assert len(lines) == 1, res.stdout + res.stderr
        return cast(dict[str, Any], json.loads(lines[0]))

    def run_cmd(entry: Path, uv_cache: str | None) -> dict[str, Any]:
        env = dict(base_env)
        if uv_cache is None:
            env.pop("UV_CACHE_DIR", None)
        else:
            env["UV_CACHE_DIR"] = uv_cache
        res = subprocess.run(
            ["cmd.exe", "/d", "/c", str(entry), "--stage"],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=60, creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
        )
        assert res.returncode == 0, res.stdout + res.stderr
        lines = [line for line in res.stdout.splitlines() if line.startswith("{")]
        assert len(lines) == 1, res.stdout + res.stderr
        return cast(dict[str, Any], json.loads(lines[0]))

    for entry, runner in (
        (slot / "install.ps1", run_ps1),
        (slot / "install.cmd", run_cmd),
    ):
        # Unset -> app-local same-drive cache; existing .venv skips redundant --compile-bytecode
        unset = runner(entry, None)
        assert os.path.normcase(unset["uv_cache_dir"]) == os.path.normcase(expected_app_cache)
        assert "--link-mode" in unset["args"] and "hardlink" in unset["args"]
        assert "--compile-bytecode" not in unset["args"]

        # Fresh slot without .venv/pyvenv.cfg still passes --compile-bytecode
        (slot / ".venv" / "pyvenv.cfg").unlink()
        try:
            fresh = runner(entry, None)
            assert "--compile-bytecode" in fresh["args"]
        finally:
            (slot / ".venv" / "pyvenv.cfg").write_text("", encoding="utf-8")

        # Cross-drive ambient UV_CACHE_DIR -> overridden to app-local same-drive cache
        cross = runner(entry, cross_drive_cache)
        assert os.path.normcase(cross["uv_cache_dir"]) == os.path.normcase(expected_app_cache)

        # UNC network cache against a local slot -> overridden to app-local same-drive cache
        unc = runner(entry, r"\\server\share\uv-cache")
        assert os.path.normcase(unc["uv_cache_dir"]) == os.path.normcase(expected_app_cache)

        # Same-drive explicit UV_CACHE_DIR -> preserved
        same = runner(entry, same_drive_cache)
        assert os.path.normcase(same["uv_cache_dir"]) == os.path.normcase(same_drive_cache)

    # Extended-length cross-drive, extended-length UNC, single-char UNC, and forward-slash UNC in .ps1 -> overridden
    for extended_cache in (
        f"\\\\?\\{cross_drive_cache}",
        r"\\?\UNC\server\share\uv-cache",
        r"\\x\share\uv-cache",
        "//server/share/uv-cache",
    ):
        ext_cross = run_ps1(slot / "install.ps1", extended_cache)
        assert os.path.normcase(ext_cross["uv_cache_dir"]) == os.path.normcase(expected_app_cache)

    # Same-drive relative & root-relative paths from same-drive cwd -> preserved
    for rel_cache in (r".cache\uv", r"\uv-cache"):
        rel_same = run_ps1(slot / "install.ps1", rel_cache)
        assert rel_same["uv_cache_dir"] == rel_cache

    # Relative & root-relative paths when caller cwd is on a different drive than the slot -> overridden
    # Also verify UNC-hosted slot preserves same-share cache and overrides different-share or local-drive cache.
    ps1_src = binstubs["install.ps1"]
    guard_start = ps1_src.index("$slotNorm =")
    guard_end = ps1_src.index("$forwarded =")
    guard_snippet = ps1_src[guard_start:guard_end]
    for case_slot, case_cache, expected_result in (
        # Caller cwd is on slot_drive (tmp_path); slot is on other_drive -> relative/root-relative must override
        (f"{other_drive}\\apps\\fixture\\versions\\1.0.0", r".cache\uv", f"{other_drive}\\apps\\fixture\\cache\\uv"),
        (f"{other_drive}\\apps\\fixture\\versions\\1.0.0", r"\uv-cache", f"{other_drive}\\apps\\fixture\\cache\\uv"),
        # UNC slot: local drive or different share -> override; same share (different case) -> preserve
        (r"\\srv\shareA\apps\fixture\versions\1.0.0", r"C:\uv-cache", r"\\srv\shareA\apps\fixture\cache\uv"),
        (r"\\srv\shareA\apps\fixture\versions\1.0.0", r"\\srv\shareB\uv-cache", r"\\srv\shareA\apps\fixture\cache\uv"),
        (r"\\srv\shareA\apps\fixture\versions\1.0.0", r"\\SRV\SHAREA\custom-cache", r"\\SRV\SHAREA\custom-cache"),
    ):
        probe_script = (
            f"$slot = '{case_slot}'\n"
            f"$env:UV_CACHE_DIR = '{case_cache}'\n"
            + guard_snippet
            + "Write-Output $env:UV_CACHE_DIR\n"
        )
        res = subprocess.run(
            [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             base64.b64encode(probe_script.encode("utf-16-le")).decode("ascii")],
            cwd=tmp_path, env=base_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=60, creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert os.path.normcase(res.stdout.strip()) == os.path.normcase(expected_result), (
            case_slot, case_cache, res.stdout, res.stderr
        )

    # POSIX / Git Bash .sh launcher guards cross-drive, single-char UNC host (\\x\share), and UNC Windows paths
    sh = shutil.which("sh") or shutil.which("bash")
    if sh and shutil.which("cygpath"):
        for sh_cache, expected in (
            (cross_drive_cache, expected_app_cache),
            (r"\\server\share\uv-cache", expected_app_cache),
            (r"\\x\share\uv-cache", expected_app_cache),
            (r"\\?\UNC\server\share\uv-cache", expected_app_cache),
            (same_drive_cache, same_drive_cache),
        ):
            sh_env = dict(base_env, UV_CACHE_DIR=sh_cache)
            sh_env["COPILOT_INSTALLER_UV"] = str(fake / "uv.cmd")
            res = subprocess.run(
                [sh, str(slot / "install.sh"), "--stage"],
                cwd=tmp_path, env=sh_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", timeout=60, creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
            )
            assert res.returncode == 0, res.stdout + res.stderr
            lines = [line for line in res.stdout.splitlines() if line.startswith("{")]
            assert len(lines) == 1, res.stdout + res.stderr
            sh_facts = cast(dict[str, Any], json.loads(lines[0]))
            assert os.path.normcase(sh_facts["uv_cache_dir"]) == os.path.normcase(expected)


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_stage_precompiles_slot_bytecode_and_app_launcher_runs_venv_directly_without_uv(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    """Staging precompiles .venv bytecode into <app>/cache/python/<slot>; CLI runs venv directly."""
    root, slot, caller, environment = application
    staged = invoke(slot / ("install" + extension), ["--stage"], caller, environment)
    assert staged.returncode == 0, staged.stdout + staged.stderr

    cache_dir = root / "cache" / "python" / slot.name
    native_cache = Path("\\\\?\\" + str(cache_dir)) if os.name == "nt" else cache_dir
    assert native_cache.is_dir(), f"expected precompiled bytecode dir: {cache_dir}"
    fixture_pycs = [path for path in native_cache.rglob("*.pyc") if "fixture_app" in path.name]
    assert fixture_pycs, f"expected fixture_app bytecode in {cache_dir}"
    assert not list((slot / ".venv").rglob("*.pyc")), "bytecode must stay outside the immutable slot"
    mtimes_before = {str(path): path.stat().st_mtime_ns for path in fixture_pycs}

    # Prepend a failing uv shim on PATH and poison ambient PYTHONPYCACHEPREFIX;
    # ordinary staged launch must succeed directly through the slot .venv interpreter
    # without invoking uv and reuse precompiled .pyc.
    shim_bin = caller / "fail-uv-bin"
    shim_bin.mkdir()
    if os.name == "nt":
        (shim_bin / "uv.cmd").write_text(
            "@echo off\r\n>&2 echo unexpected uv invocation\r\nexit /b 99\r\n",
            encoding="utf-8", newline="",
        )
        (shim_bin / "uv.exe").write_text("not-an-exe", encoding="utf-8")
    posix_uv = shim_bin / "uv"
    posix_uv.write_text("#!/bin/sh\necho unexpected uv invocation >&2\nexit 99\n", encoding="utf-8", newline="\n")
    posix_uv.chmod(0o700)
    poison_cache = caller / "ambient-pycache"
    direct_env = dict(environment, PYTHONPYCACHEPREFIX=str(poison_cache))
    if extension == ".sh":
        _shell, utilities = _posix_shell()
        direct_env["PATH"] = str(shim_bin) + os.pathsep + utilities
    else:
        direct_env["PATH"] = str(shim_bin)
    result = invoke(slot / ("fixture-app" + extension), ["probe-arg"], caller, direct_env)
    assert result.returncode == 0, result.stdout + result.stderr
    facts = json.loads(result.stdout)
    assert facts["args"] == ["probe-arg"]
    assert Path(facts["prefix"]).samefile(slot / ".venv")
    assert not poison_cache.exists()
    assert not list((slot / ".venv").rglob("*.pyc"))
    mtimes_after = {str(path): path.stat().st_mtime_ns for path in fixture_pycs}
    assert mtimes_after == mtimes_before


@pytest.mark.parametrize("application", ["standalone-service"], indirect=True)
@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_qualification_accepts_slot_external_pycache_and_refuses_unprefixed(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    """qualify_installed_application accepts slot-scoped pycache_prefix and refuses unprefixed writes."""
    root, slot, caller, environment = application
    environment["UV_PYTHON"] = sys.executable
    installed = invoke(slot / ("install" + extension), [], caller, environment)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    python = str(engine.runtime.slot_python(root, slot.name))
    native_python = engine._native_retained_path(python)
    cache_dir = root / "cache" / "python" / slot.name
    cache_arg = ("\\\\?\\" + str(cache_dir)) if os.name == "nt" else str(cache_dir)
    probe_code = (
        "import importlib.util, json, pathlib, sys; "
        "slot = pathlib.Path(sys.argv[1]); "
        "spec = importlib.util.spec_from_file_location('q', slot / 'install.py'); "
        "api = importlib.util.module_from_spec(spec); sys.modules['q'] = api; spec.loader.exec_module(api); "
        "res = api.qualify_installed_application(slot, component='ssh-service', command='agent-ssh-service', entry_point='fixture_app:cli'); "
        "print(json.dumps({'slot': str(res.slot), 'no_bc': sys.dont_write_bytecode, 'prefix': sys.pycache_prefix}))"
    )
    ok = subprocess.run(
        [native_python, "-I", "-X", "utf8", "-X", f"pycache_prefix={cache_arg}", "-c", probe_code, str(slot)],
        executable=native_python, cwd=caller, env=environment, capture_output=True, text=True, timeout=30,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    facts = json.loads(ok.stdout)
    assert facts["no_bc"] is False and facts["prefix"] == cache_arg
    assert not list((slot / ".venv").rglob("*.pyc"))

    # Also exercise qualification and confirm the slot launcher does not leak
    # its versioned .venv/{Scripts,bin} directory onto PATH.
    (slot / "agent-ssh-service.py").write_text(
        "import importlib.util, json, os, pathlib, sys\n"
        "slot = pathlib.Path(sys.prefix).parent\n"
        "spec = importlib.util.spec_from_file_location('q', slot / 'install.py')\n"
        "api = importlib.util.module_from_spec(spec)\n"
        "sys.modules['q'] = api\n"
        "spec.loader.exec_module(api)\n"
        "res = api.qualify_installed_application(\n"
        "    slot, component='ssh-service', command='agent-ssh-service', entry_point='fixture_app:cli',\n"
        ")\n"
        "print(json.dumps({\n"
        "    'slot': str(res.slot),\n"
        "    'no_bc': sys.dont_write_bytecode,\n"
        "    'prefix': sys.prefix,\n"
        "    'path': os.environ.get('PATH', ''),\n"
        "}))\n",
        encoding="utf-8",
    )
    via_launcher = invoke(slot / ("agent-ssh-service" + extension), [], caller, environment)
    assert via_launcher.returncode == 0, via_launcher.stdout + via_launcher.stderr
    launched = json.loads(via_launcher.stdout)
    assert launched["no_bc"] is False
    assert Path(launched["prefix"]).samefile(slot / ".venv")
    venv_bin = Path(python).parent
    for entry in launched["path"].split(os.pathsep):
        if not entry:
            continue
        assert os.path.normcase(os.path.abspath(entry)) != os.path.normcase(os.path.abspath(str(venv_bin)))
        try:
            assert not Path(entry).samefile(venv_bin), f"versioned venv bin leaked onto PATH: {entry}"
        except OSError:
            pass
    assert not list((slot / ".venv").rglob("*.pyc"))

    # Unprefixed writable execution and wrong external prefix must still be refused.
    for bad_flags in ([], ["-X", f"pycache_prefix={caller / 'wrong-cache'}"]):
        rejected = subprocess.run(
            [native_python, "-I", "-X", "utf8", *bad_flags, "-c", probe_code, str(slot)],
            executable=native_python, cwd=caller, env=environment, capture_output=True, text=True, timeout=30,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )
        assert rejected.returncode != 0
        assert "isolated no-bytecode Python" in rejected.stderr


@pytest.mark.parametrize("extension", [".cmd", ".ps1", ".sh"])
def test_stage_hardlinks_venv_packages_under_poisoned_uv_env(
    application: tuple[Path, Path, Path, dict[str, str]], extension: str,
) -> None:
    """New-footprint staging always hard-links .venv packages even when UV_NO_CACHE/UV_LINK_MODE/uv.toml/cross-drive cache are poisoned."""
    root, slot, caller, environment = application
    poison_config = caller / "poison-uv.toml"
    poison_config.write_text('no-cache = true\nlink-mode = "copy"\n', encoding="utf-8")
    poisoned = dict(environment)
    poisoned["UV_NO_CACHE"] = "1"
    poisoned["UV_LINK_MODE"] = "copy"
    poisoned["UV_CONFIG_FILE"] = str(poison_config)
    if os.name == "nt":
        slot_drive = os.path.splitdrive(str(slot.resolve()))[0].upper()
        other_drive = "Q:" if slot_drive != "Q:" else "Z:"
        poisoned["UV_CACHE_DIR"] = f"{other_drive}\\.tools\\uv-cache"
    else:
        poisoned["UV_CACHE_DIR"] = "   "

    staged = invoke(slot / ("install" + extension), ["--stage"], caller, poisoned)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert "Failed to hardlink" not in staged.stderr, staged.stderr

    site_packages = (
        slot / ".venv" / "Lib" / "site-packages"
        if os.name == "nt"
        else next((slot / ".venv" / "lib").glob("python*/site-packages"))
    )
    installed_py = [
        path for path in site_packages.rglob("*.py")
        if path.is_file() and "fixture_app" in str(path)
    ]
    assert installed_py, f"expected fixture_app .py files in {site_packages}"
    assert all(path.stat().st_nlink > 1 for path in installed_py), [
        (str(path), path.stat().st_nlink) for path in installed_py
    ]


def test_ps1_install_overrides_existing_cache_dir_beneath_cross_drive_junction(
    tmp_path: Path,
) -> None:
    """An existing ordinary cache subdir beneath a cross-drive NTFS junction is overridden."""
    if os.name != "nt":
        pytest.skip("Windows NTFS junction guard test")
    host = shutil.which("pwsh") or shutil.which("powershell")
    assert host is not None

    slot = tmp_path / "apps" / "fixture-app" / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    for filename, text in slot_binstubs("fixture-app", "fixture_app").items():
        (slot / filename).write_text(text, encoding="utf-8", newline="")
    (slot / "uv.lock").write_text("# fixture\n", encoding="utf-8")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "uv.cmd").write_text(
        '@echo off\r\n"%s" -c "import json, os; print(json.dumps({\'uv_cache_dir\': os.environ.get(\'UV_CACHE_DIR\', \'\'), \'uv_no_cache\': os.environ.get(\'UV_NO_CACHE\', \'\')}))"\r\n'
        % sys.executable,
        encoding="utf-8", newline="",
    )

    slot_drive = os.path.splitdrive(str(slot.resolve()))[0].upper()
    # Prefer a second existing drive so an already-existing ordinary subdir
    # beneath the junction exercises ancestor reparse-point walking.
    target_dir: Path | None = None
    existing_sub: str | None = None
    for letter in ("D", "E", "Q", "F", "C"):
        drive = f"{letter}:"
        if drive == slot_drive:
            continue
        root_dir = Path(drive + "\\")
        if root_dir.is_dir():
            try:
                child = next(
                    entry.name for entry in root_dir.iterdir()
                    if entry.is_dir() and not entry.is_symlink()
                )
            except (OSError, StopIteration):
                continue
            target_dir = root_dir
            existing_sub = child
            break

    junction = tmp_path / "cache-link"
    junction_target = str(target_dir) if target_dir is not None else ("Q:\\.tools" if slot_drive != "Q:" else "Z:\\.tools")
    mklink = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), junction_target],
        capture_output=True, text=True, timeout=15,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
    )
    assert mklink.returncode == 0, mklink.stdout + mklink.stderr

    chained = tmp_path / "chained-link"
    mklink2 = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(chained), str(junction)],
        capture_output=True, text=True, timeout=15,
        creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
    )
    assert mklink2.returncode == 0, mklink2.stdout + mklink2.stderr

    expected_cache = str((slot.parent.parent / "cache" / "uv").resolve())
    for candidate in (
        junction / (existing_sub or "uv"),
        chained / (existing_sub or "uv"),
    ):
        if existing_sub is not None:
            assert candidate.is_dir()
        env = {
            **os.environ,
            "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            "UV_CACHE_DIR": str(candidate),
            "UV_NO_CACHE": "1",
        }
        res = subprocess.run(
            [host, "-NoProfile", "-File", str(slot / "install.ps1"), "--stage"],
            cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=30,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"],
        )
        assert res.returncode == 0, res.stdout + res.stderr
        facts = json.loads(res.stdout.strip().splitlines()[-1])
        assert os.path.normcase(facts["uv_cache_dir"]) == os.path.normcase(expected_cache)
        assert facts["uv_no_cache"] == "0"


def test_generated_install_sh_passes_posix_shell_syntax_check() -> None:
    """Generated POSIX install and application slot launchers parse cleanly under sh -n."""
    sh = (
        str(Path(r"C:\Program Files\Git\bin\sh.exe"))
        if os.name == "nt" and Path(r"C:\Program Files\Git\bin\sh.exe").is_file()
        else (shutil.which("sh") or shutil.which("bash"))
    )
    if sh is None:
        pytest.skip("POSIX shell unavailable for syntax check")
    generated = slot_binstubs("fixture-app", "fixture_app")
    for name in ("install.sh", "install", "fixture-app.sh", "fixture-app"):
        res = subprocess.run(
            [sh, "-n"],
            input=generated[name],
            capture_output=True, text=True, timeout=15,
            creationflags=vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0,
        )
        assert res.returncode == 0, f"{name} failed sh -n:\n{res.stderr}"


def test_slot_application_launchers_do_not_prepend_venv_bin_to_path() -> None:
    """Generated .ps1, .cmd, .sh, and extensionless slot launchers must not mutate PATH."""
    import re

    generated = slot_binstubs("fixture-app", "fixture_app")
    assert "$env:PATH" not in generated["fixture-app.ps1"]
    assert "$previousPath" not in generated["fixture-app.ps1"]
    assert 'set "PATH=' not in generated["fixture-app.cmd"]
    for name in ("fixture-app.sh", "fixture-app"):
        assert "_venv_bin" not in generated[name]
        assert re.search(r"(?<![A-Z0-9_])PATH=", generated[name]) is None
        assert "export PATH" not in generated[name]


@pytest.mark.parametrize(("host_kind", "extension"), [
    pytest.param("pwsh", ".ps1", id="pwsh-ps1"),
    pytest.param("powershell.exe", ".ps1", id="powershell-ps1"),
    pytest.param("cmd", ".cmd", id="cmd"),
    pytest.param("sh", ".sh", id="posix-sh"),
    pytest.param("sh", "", id="posix-extensionless"),
])
def test_slot_launchers_preserve_stable_shim_resolution_across_version_update(
    tmp_path: Path, host_kind: str, extension: str,
) -> None:
    """Long-lived children spawned through slot launchers resolve bare CLIs via stable shims after current-version advances."""
    if host_kind == "cmd":
        if os.name != "nt":
            pytest.skip("native CMD is unavailable")
        shell_exe = os.environ["COMSPEC"]
        base_path = os.environ.get("PATH", "")
    elif host_kind in ("pwsh", "powershell.exe"):
        found = shutil.which(host_kind)
        if found is None:
            pytest.skip(f"{host_kind} is unavailable")
        shell_exe = found
        base_path = os.environ.get("PATH", "")
    else:
        shell_path, utilities = _posix_shell()
        shell_exe = str(shell_path)
        base_path = utilities

    app_root = tmp_path / "apps" / "fixture-app"
    global_bin = tmp_path / "local-bin"
    global_bin.mkdir(parents=True)

    def make_slot(version: str, *, plant_stale_shim: bool) -> Path:
        slot = app_root / "versions" / version
        slot.mkdir(parents=True)
        venv.EnvBuilder(with_pip=False).create(slot / ".venv")
        (slot / "uv.lock").write_text("# fixture\n", encoding="utf-8")
        site = (
            slot / ".venv" / "Lib" / "site-packages"
            if os.name == "nt"
            else next((slot / ".venv" / "lib").glob("python*/site-packages"))
        )
        (site / "fixture_dep.py").write_text(
            f"SLOT_DEP_VERSION = {version!r}\n", encoding="utf-8",
        )
        (site / "fixture_app.py").write_text(
            "import json, os, pathlib, subprocess, sys\n"
            "import fixture_dep\n"
            f"VERSION = {version!r}\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'spawn-child':\n"
            "    _, child_script, ready_file, go_file, child_out, kind, bare_cmd, shell_bin = args\n"
            "    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0\n"
            "    child = subprocess.Popen(\n"
            "        [sys.executable, '-I', '-B', child_script, ready_file, go_file, child_out, kind, bare_cmd, shell_bin],\n"
            "        creationflags=creationflags,\n"
            "    )\n"
            "    rc = child.wait(timeout=30)\n"
            "    print(json.dumps({\n"
            "        'version': VERSION,\n"
            "        'dep_version': fixture_dep.SLOT_DEP_VERSION,\n"
            "        'prefix': sys.prefix,\n"
            "        'executable': sys.executable,\n"
            "        'path': os.environ.get('PATH', ''),\n"
            "        'child_rc': rc,\n"
            "    }))\n"
            "    raise SystemExit(rc)\n"
            "print(json.dumps({\n"
            "    'version': VERSION,\n"
            "    'dep_version': fixture_dep.SLOT_DEP_VERSION,\n"
            "    'prefix': sys.prefix,\n"
            "    'executable': sys.executable,\n"
            "    'path': os.environ.get('PATH', ''),\n"
            "}))\n",
            encoding="utf-8",
        )
        for filename, text in slot_binstubs("fixture-app", "fixture_app").items():
            target = slot / filename
            target.write_text(text, encoding="utf-8", newline="")
            if filename in ("fixture-app", "fixture-app.sh", "install", "install.sh"):
                target.chmod(0o700)
        if plant_stale_shim:
            venv_bin = slot / ".venv" / ("Scripts" if os.name == "nt" else "bin")
            (venv_bin / "fixture-app.cmd").write_text(
                "@echo off\r\necho STALE_SLOT_1_0_0\r\nexit /b 91\r\n",
                encoding="utf-8", newline="",
            )
            (venv_bin / "fixture-app.ps1").write_text(
                "Write-Output 'STALE_SLOT_1_0_0'\nexit 91\n",
                encoding="utf-8", newline="",
            )
            for posix_name in ("fixture-app", "fixture-app.sh"):
                stale = venv_bin / posix_name
                stale.write_text(
                    "#!/bin/sh\necho STALE_SLOT_1_0_0\nexit 91\n",
                    encoding="utf-8", newline="\n",
                )
                stale.chmod(0o700)
        return slot

    slot_v1 = make_slot("1.0.0", plant_stale_shim=True)
    slot_v2 = make_slot("2.0.0", plant_stale_shim=False)
    for filename, text in global_binstubs(
        "fixture-app", "FIXTURE_APP_HOME", ".fixture-app", root=app_root,
    ).items():
        target = global_bin / filename
        target.write_text(text, encoding="utf-8", newline="")
        if filename in ("fixture-app", "fixture-app.sh"):
            target.chmod(0o700)
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    child_script = tmp_path / "long_lived_child.py"
    child_script.write_text(
        "import json, os, pathlib, shutil, subprocess, sys, time\n"
        "ready_file, go_file, child_out, kind, bare_cmd, shell_bin = sys.argv[1:7]\n"
        "which_before = shutil.which(bare_cmd)\n"
        "pathlib.Path(ready_file).write_text(json.dumps({\n"
        "    'path': os.environ.get('PATH', ''),\n"
        "    'which_before': which_before,\n"
        "}), encoding='utf-8')\n"
        "deadline = time.monotonic() + 20.0\n"
        "while not pathlib.Path(go_file).exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise SystemExit(95)\n"
        "    time.sleep(0.05)\n"
        "which_after = shutil.which(bare_cmd)\n"
        "creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0\n"
        "if kind == 'cmd':\n"
        "    cmd = f'\"{shell_bin}\" /d /s /c \"{bare_cmd} report\"'\n"
        "elif kind in ('pwsh', 'powershell.exe'):\n"
        "    cmd = [shell_bin, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', f'& {bare_cmd} report; exit $LASTEXITCODE']\n"
        "else:\n"
        "    cmd = [shell_bin, '-c', f'{bare_cmd} report']\n"
        "res = subprocess.run(\n"
        "    cmd, capture_output=True, text=True, encoding='utf-8', timeout=25,\n"
        "    creationflags=creationflags,\n"
        ")\n"
        "pathlib.Path(child_out).write_text(json.dumps({\n"
        "    'returncode': res.returncode,\n"
        "    'stdout': res.stdout,\n"
        "    'stderr': res.stderr,\n"
        "    'which_before': which_before,\n"
        "    'which_after': which_after,\n"
        "    'inherited_path': os.environ.get('PATH', ''),\n"
        "}), encoding='utf-8')\n"
        "raise SystemExit(res.returncode)\n",
        encoding="utf-8",
    )

    ready_file = tmp_path / "child.ready"
    go_file = tmp_path / "version.upgraded"
    child_out = tmp_path / "child.result.json"
    bare_cmd = "fixture-app.sh" if extension == ".sh" else "fixture-app"
    entry = global_bin / ("fixture-app" + extension)
    spawn_args = [
        "spawn-child", str(child_script), str(ready_file), str(go_file),
        str(child_out), host_kind, bare_cmd, shell_exe,
    ]
    env = dict(os.environ)
    env.pop("FIXTURE_APP_HOME", None)
    env["PATH"] = str(global_bin) + (os.pathsep + base_path if base_path else "")

    if host_kind == "cmd":
        invocation = subprocess.list2cmdline([str(entry), *spawn_args])
        parent_cmd: str | list[str] = f'"{shell_exe}" /d /s /c "{invocation}"'
    elif host_kind in ("pwsh", "powershell.exe"):
        parent_cmd = [shell_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(entry), *spawn_args]
    else:
        parent_cmd = [shell_exe, str(entry), *spawn_args]

    creationflags = vars(subprocess)["CREATE_NO_WINDOW"] if os.name == "nt" else 0
    parent = subprocess.Popen(
        parent_cmd, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", creationflags=creationflags,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not ready_file.exists():
            if parent.poll() is not None:
                stdout, stderr = parent.communicate(timeout=5)
                raise AssertionError(f"parent exited before child became ready ({parent.returncode}): {stdout}{stderr}")
            if time.monotonic() > deadline:
                parent.kill()
                stdout, stderr = parent.communicate(timeout=5)
                raise AssertionError(f"timed out waiting for child ready: {stdout}{stderr}")
            time.sleep(0.05)

        # Advance current-version while the child process is still alive.
        (app_root / "current-version").write_text("2.0.0\n", encoding="utf-8")
        go_file.write_text("2.0.0\n", encoding="utf-8")
        stdout, stderr = parent.communicate(timeout=30)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)

    assert parent.returncode == 0, stdout + stderr
    parent_lines = [line for line in stdout.splitlines() if line.startswith("{")]
    assert len(parent_lines) == 1, stdout + stderr
    parent_facts = json.loads(parent_lines[0])
    assert parent_facts["version"] == "1.0.0"
    assert parent_facts["dep_version"] == "1.0.0"
    assert Path(parent_facts["prefix"]).samefile(slot_v1 / ".venv")

    venv_bin_name = "Scripts" if os.name == "nt" else "bin"
    slot_v1_bin = slot_v1 / ".venv" / venv_bin_name
    slot_v2_bin = slot_v2 / ".venv" / venv_bin_name

    def assert_no_venv_bin(path_value: str, forbidden: Path) -> None:
        forbidden_norm = os.path.normcase(os.path.abspath(str(forbidden)))
        for item in path_value.split(os.pathsep):
            if not item:
                continue
            assert os.path.normcase(os.path.abspath(item)) != forbidden_norm, (
                f"versioned venv bin leaked onto PATH: {item}"
            )
            try:
                assert not Path(item).samefile(forbidden), f"versioned venv bin leaked onto PATH: {item}"
            except OSError:
                pass

    assert_no_venv_bin(parent_facts["path"], slot_v1_bin)

    child_facts = json.loads(child_out.read_text(encoding="utf-8"))
    assert child_facts["returncode"] == 0, child_facts
    assert_no_venv_bin(child_facts["inherited_path"], slot_v1_bin)
    if host_kind != "sh" or os.name != "nt":
        assert child_facts["which_after"] is not None
        assert Path(child_facts["which_after"]).parent.samefile(global_bin)

    nested_lines = [line for line in child_facts["stdout"].splitlines() if line.startswith("{")]
    assert len(nested_lines) == 1, child_facts
    nested = json.loads(nested_lines[0])
    assert nested["version"] == "2.0.0"
    assert nested["dep_version"] == "2.0.0"
    assert Path(nested["prefix"]).samefile(slot_v2 / ".venv")
    assert_no_venv_bin(nested["path"], slot_v1_bin)
    assert_no_venv_bin(nested["path"], slot_v2_bin)





