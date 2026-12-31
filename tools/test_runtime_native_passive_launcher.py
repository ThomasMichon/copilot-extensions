"""Use rendered POSIX launchers and disposable versions, not a native manager."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import subprocess
import sys
import venv
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType
from zipfile import ZipFile

import pytest

_LIBS = Path(__file__).resolve().parents[1] / "libs"
sys.path[:0] = [str(_LIBS / d) for d in ("installer-engine", "zdd/src", "versioned-runtime")]
import runtime_application_install as installer  # noqa: E402
import runtime_application_qualification as qualification  # noqa: E402
import versioned_runtime_leases as runtime_leases  # noqa: E402
import versioned_runtime_publication as publication_protocol  # noqa: E402
from runtime_application_qualification import check_launcher_custody  # noqa: E402
from runtime_application_project import emit  # noqa: E402
from versioned_runtime_leases import RetentionTimeout, _publication_lease  # noqa: E402
from zdd.native_passive_runtime import RuntimeSupport, _signature, probe_runtime, qualify_start_binding  # noqa: E402
from zdd.native_passive_stage import locked_launcher_publication  # noqa: E402
from zdd.native_passive_unit import NativePreparationError, NativeUnit  # noqa: E402
from zdd.private_protocol import Deadline  # noqa: E402

_BOOTSTRAP = Path("/usr/bin/python3")
_READER = _LIBS / "agent-procutil/src/agent_procutil/_short_runtime_slot.py"
pytestmark = pytest.mark.skipif(sys.platform != "linux" or not _BOOTSTRAP.is_file(), reason="Linux shell bootstrap")


def _slot(root: Path, version: str, name: str, *, short: bool) -> Path:
    physical = "~s-" + hashlib.sha256(version.encode("ascii")).hexdigest()[:24] if short else version
    slot = root / "versions" / physical
    slot.mkdir(parents=True)
    if short:
        (slot / ".runtime-slot-ownership.json").write_text(json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"root": str(slot), "version": version},
        }), encoding="utf-8")
    command = slot / (name + ".sh")
    command.write_text(f"#!/bin/sh\nprintf '%s\\n' 'ordinary-{version}'\n", encoding="ascii")
    command.chmod(0o700)
    return slot


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize(("name", "verb"), [("agent-bridge", "start"), ("agent-dispatch", "serve")])
def test_rolling_native_launcher_selects_original_handler_only_while_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, verb: str, short: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    environment = name.replace("-", "_").upper() + "_INSTALL_DIR"
    monkeypatch.delenv(environment, raising=False)
    root = tmp_path / ".copilot-extensions" / "apps" / name
    new = _slot(root, "1.2.3", name, short=short)
    _slot(root, "1.2.2", name, short=short)
    root.chmod(0o700)
    current = root / "current-version"
    current.write_text("1.2.3\n", encoding="ascii")
    bin_dir = tmp_path / ".local/bin"
    bin_dir.mkdir(parents=True)
    kwargs = {"short_selector": (_BOOTSTRAP, _READER.read_text(encoding="utf-8"))} if short else {}
    launcher = bin_dir / name
    prefix = new / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
    executable = prefix / "bin/python"
    site = next((prefix / "lib").glob("python*/site-packages"))
    package = site / name.replace("-", "_")
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "native_passive_start.py").write_text(
        "import json, os, sys\n"
        "if sys.argv[1:] in (['--contract'], ['--rolling-contract']):\n"
        f"    report = {{'schema': 'zdd.native-passive-preparation', 'service': {name!r}, "
        f"'version': 1, 'generation': '1.2.3', 'root': {str(root)!r}, 'unit': {name + '.service'!r}}}\n"
        "    if sys.argv[1:] == ['--rolling-contract']:\n"
        "        if not os.environ.get('FIXTURE_RETAINED_CAPABILITY'):\n"
        "            raise SystemExit(2)\n"
        "        report.update(version=2, retained_launcher=1)\n"
        "    print(json.dumps(report))\n"
        "else:\n"
        "    assert sys.argv[1:] == ['--retained']\n"
        "    print('original-preparation')\n", encoding="ascii",
    )
    installed_renderer = new / "runtime_application_binstubs.py"
    installed_renderer.write_bytes((_LIBS / "installer-engine" / installed_renderer.name).read_bytes())
    installed = runpy.run_path(str(installed_renderer))["global_binstubs"]
    assert "native-passive-launcher" not in installed(name, environment, f".{name}", root=root, **kwargs)[name]
    component = site / "zdd/native_passive_launcher.py"
    component.parent.mkdir()
    original = (_LIBS / "zdd/src/zdd" / component.name).read_bytes()
    component.write_bytes(original)
    app_wheel = tmp_path / "app-1.2.3-py3-none-any.whl"
    zdd_wheel = tmp_path / "agent_zdd-1.2.3-py3-none-any.whl"
    with ZipFile(app_wheel, "w"):
        pass
    with ZipFile(zdd_wheel, "w") as archive:
        archive.writestr("zdd/native_passive_launcher.py", original)
    artifact = emit(
        tmp_path / "artifact", distribution="app", version="1.2.3", requires_python=">=3.11",
        commands={name: name.replace("-", "_")}, wheels={"app": app_wheel, "agent-zdd": zdd_wheel},
    )
    installed_renderer.write_bytes((artifact / installed_renderer.name).read_bytes())
    installed = runpy.run_path(str(installed_renderer))["global_binstubs"]
    generated = installed(name, environment, f".{name}", root=root, **kwargs)
    for leaf, text in generated.items():
        path = bin_dir / leaf
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)
    assert "native-passive-launcher" not in generated[name + ".ps1"]
    assert "native-passive-launcher" not in generated[name + ".cmd"]
    component.write_text("raise AssertionError('unverified component ran')\n", encoding="ascii")
    assert installed(name, environment, f".{name}", root=root, **kwargs) == generated

    def invoke(command: str = verb) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [launcher, command], cwd=root, env={**os.environ, "INVOCATION_ID": "1" * 32},
            text=True, capture_output=True, timeout=5, check=False,
        )

    unit = NativeUnit(
        name + ".service", "inactive", "dead", 0, "", "", root / (name + ".service"), root,
        entrypoint=(str(launcher), verb),
    )
    guard = qualify_start_binding(unit, executable, root, 5)
    assert guard is not None
    expected_runtime = RuntimeSupport(executable, _signature(executable))
    monkeypatch.delenv("FIXTURE_RETAINED_CAPABILITY", raising=False)
    assert probe_runtime(executable, unit.name, "1.2.3", root, 5) == expected_runtime
    with pytest.raises(NativePreparationError, match="preparation support"):
        probe_runtime(executable, unit.name, "1.2.3", root, 5, require_launcher=True)
    monkeypatch.setenv("FIXTURE_RETAINED_CAPABILITY", "1")
    assert probe_runtime(executable, unit.name, "1.2.3", root, 5) == expected_runtime
    assert probe_runtime(executable, unit.name, "1.2.3", root, 5, require_launcher=True) == expected_runtime
    assert invoke().stdout == "ordinary-1.2.3\n"
    current.write_text("1.2.2\n", encoding="ascii")
    assert invoke().stdout == "ordinary-1.2.2\n"
    stage = root / ".native-passive"
    stage.mkdir(mode=0o700)
    token = "1" * 32
    request = {
        "version": 3, "id": token, "root": str(root), "unit": unit.name, "launcher": guard.wire(),
        "runtime": expected_runtime.wire(),
    }

    def write(path: Path, data: object) -> None:
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)

    write(stage / "request.json", request)
    write(stage / "dispatch.json", {"id": token})
    assert invoke().stdout == "original-preparation\n"
    with monkeypatch.context() as override:
        override.setenv(environment, str(tmp_path / "not-the-unit-root"))
        assert invoke().stdout == "original-preparation\n"
    with _publication_lease(root):
        with pytest.raises(RuntimeError, match="retained native preparation"):
            check_launcher_custody(root, {launcher: launcher.read_bytes()})
        check_launcher_custody(root, {})
    assert invoke().stdout == "original-preparation\n"
    assert invoke("status").stdout == "ordinary-1.2.2\n"
    write(stage / "dispatch.json", {"id": "2" * 32})
    refused = invoke()
    assert refused.returncode == 78 and refused.stdout == ""
    assert json.loads(refused.stderr)["reason"] == "retained-launcher-evidence-unavailable"
    write(stage / "dispatch.json", {"id": token})
    trap = root / "outside-launcher"
    trap.write_text("#!/bin/sh\nprintf 'unexpected dispatch\\n'\n", encoding="ascii")
    trap.chmod(0o700)
    write(stage / "request.json", {**request, "runtime": RuntimeSupport(trap, _signature(trap)).wire()})
    refused = invoke()
    assert refused.returncode == 78 and refused.stdout == ""
    stage.rename(root / ".native-passive-retired-fixture")
    assert invoke().stdout == "ordinary-1.2.2\n"
    with _publication_lease(root):
        check_launcher_custody(root, {launcher: launcher.read_bytes()})


def test_native_arming_and_launcher_replacement_share_the_root_lock(tmp_path: Path) -> None:
    root = tmp_path / "install"
    root.mkdir(mode=0o700)
    launcher = tmp_path / "agent-bridge"
    other = tmp_path / "other-install"
    with locked_launcher_publication(root, launcher, Deadline(1)):
        with pytest.raises(RetentionTimeout):
            with _publication_lease(root, timeout=0):
                pytest.fail("publication cannot replace the launcher during arming")
        key = publication_protocol.group(other, launcher)
        with pytest.raises(RetentionTimeout):
            with runtime_leases._kernel_lease(
                launcher.parent, key, kind="publication", shared=False, timeout=0,
            ):
                pytest.fail("a different root cannot replace the same launcher during arming")


def test_startup_rollback_keeps_the_bound_launcher_until_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "install"
    slot = root / "versions/1.2.3"
    slot.mkdir(parents=True)
    launcher = tmp_path / "agent-bridge"
    launcher.write_bytes(b"qualified gate")
    current, last_good = root / "current-version", root / "last-known-good"
    current.write_bytes(b"1.2.3\n")
    last_good.write_bytes(b"1.2.2\n")
    marker = root / ".startup-attempt"
    marker.write_bytes(b"attempt\n")
    stage = root / ".native-passive"
    stage.mkdir(mode=0o700)
    monkeypatch.setattr(qualification, "_startup_rollback_admitted", lambda *_args: True)
    monkeypatch.setattr(qualification, "_active_route_names_slot", lambda *_args: False)
    replaced = {launcher: b"qualified gate"}
    publication = ModuleType("native_fixture_publication")
    setattr(publication, "target_leases", lambda *_args: nullcontext())

    def rollback() -> None:
        qualification._rollback_failed_startup(
            installer, subprocess.CalledProcessError(installer.STARTUP_ROLLED_BACK_EXIT_CODE, "fixture"),
            root=root, slot=slot, runtime=runtime_leases, publication=publication,
            selectors=(current, last_good), selector_before={current: b"1.2.2\n", last_good: b"1.2.2\n"},
            selector_forms=(b"1.2.3\n", b"1.2.3\r\n"), replacements=replaced, written=replaced,
            previous={launcher: b"older launcher"}, attempt_marker=marker, attempt_token=b"attempt\n",
        )

    rollback()
    assert launcher.read_bytes() == b"qualified gate" and current.read_bytes() == b"1.2.3\n"
    assert marker.exists()
    stage.rename(root / ".native-passive-retired-fixture")
    with pytest.raises(installer.ApplicationStartupRolledBack):
        rollback()
    assert launcher.read_bytes() == b"older launcher" and current.read_bytes() == b"1.2.2\n"


def test_current_publisher_cannot_rebind_another_roots_retained_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_root, root = tmp_path / "old", tmp_path / "incoming"
    old_root.mkdir(mode=0o700)
    stage = old_root / ".native-passive"
    stage.mkdir(mode=0o700)
    slot = root / "versions/1.2.3"
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    (prefix / "pyvenv.cfg").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o700)
    launcher = bin_dir / "agent-bridge"
    original = f"#!/bin/sh\n# zdd-native-passive-launcher:v1 {stage}\n".encode()
    launcher.write_bytes(original)
    fresh = b"#!/bin/sh\n# incoming launcher\n"
    runtime = ModuleType("native_fixture_runtime")
    setattr(runtime, "_publication_lease", _publication_lease)
    setattr(runtime, "_runtime_component", lambda _name: publication_protocol)
    setattr(runtime, "is_complete", lambda *_args, **_kwargs: True)

    @contextmanager
    def qualified(*_args: object, **_kwargs: object) -> Iterator[tuple[ModuleType, Callable[[], None]]]:
        yield runtime, lambda: None

    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(installer, "_materialize_interpreter", lambda *_args: None)
    monkeypatch.setattr(installer, "_qualified", qualified)
    monkeypatch.setattr(installer, "_publication_current", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(installer, "_global_replacements", lambda *_args: {launcher: fresh})
    monkeypatch.setattr(installer, "_application", lambda *_args: {
        "name": "agent-bridge", "setup": [], "start": [], "construction": {"payload_hash": "fixture"},
    })
    with pytest.raises(RuntimeError, match="retained native preparation"):
        installer.install(slot, stage=False, global_bin=bin_dir)
    assert launcher.read_bytes() == original and not (root / "current-version").exists()
    stage.rename(old_root / ".native-passive-retired-fixture")
    installer.install(slot, stage=False, global_bin=bin_dir)
    assert launcher.read_bytes() == fresh
