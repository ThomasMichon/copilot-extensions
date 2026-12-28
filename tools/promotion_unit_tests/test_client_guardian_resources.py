"""The retained client pair survives the actual guardian launch boundary."""

from __future__ import annotations

import base64
from collections.abc import Callable
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_source(name: str, path: Path) -> ModuleType:
    specification = importlib.util.spec_from_file_location(name, path)
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    specification.loader.exec_module(module)
    return module


if "fleet_manager" not in sys.modules:
    _load_source("fleet_manager", ROOT / "fleet-manager/src/fleet_manager/__init__.py")
_diagnostics = _load_source(
    "promotion_original_client_diagnostics",
    ROOT / "fleet-manager/tests/test_client_diagnostics.py",
)
installed = _diagnostics.installed
installed_procutil = _diagnostics.installed_procutil
installed_runtime = _diagnostics.installed_runtime
test_client_resource_preparation_consumes_shared_startup_deadline = (
    _diagnostics.test_client_resource_preparation_consumes_shared_startup_deadline
)


@pytest.fixture(autouse=True)
def _portable_artifact_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fleet_manager import artifacts, artifact_staging

    def open_fixture(path: Path) -> int:
        assert Path(path).resolve().is_relative_to(tmp_path.resolve())
        return os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))

    def directory_fixture(path: Path) -> tuple[int, int]:
        assert Path(path).resolve().is_relative_to(tmp_path.resolve())
        info = Path(path).lstat()
        return info.st_dev, info.st_ino

    # Native sharing/identity is separate; framing, byte checks and path checks stay real.
    monkeypatch.setattr(artifacts, "_open_artifact", open_fixture)
    monkeypatch.setattr(artifact_staging, "directory_identity", directory_fixture)


class _ValueStructureType(type):
    def __mul__(cls, count: int) -> type[Any]:
        assert count >= 0
        return _ValueStructure


class _ValueStructure(metaclass=_ValueStructureType):
    pass


def _inert_native_import() -> ModuleType:
    module = ModuleType("ctypes")
    module.__file__ = None
    setattr(module, "__path__", [])
    setattr(module, "Structure", _ValueStructure)
    setattr(module, "c_int64", object())
    setattr(module, "c_uint32", object())
    setattr(module, "c_ubyte", object())
    setattr(module, "wintypes", SimpleNamespace(LPVOID=object(), DWORD=object(), WORD=object()))

    def native_access(name: str) -> object:
        raise AssertionError(f"native ctypes API is outside this pure unit: {name}")

    setattr(module, "__getattr__", native_access)
    return module


def test_accounting_resource_defers_native_binding_and_reuses_one_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    class NoNativeImport(ModuleType):
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"portable resource accessed native bindings: {name}")

    monkeypatch.setitem(sys.modules, "ctypes", NoNativeImport("ctypes"))
    package_name = "promotion_lazy_accounting_fixture"
    monkeypatch.setitem(sys.modules, package_name, ModuleType(package_name))
    _load_source(
        package_name,
        ROOT / "libs/agent-procutil/src/agent_procutil/__init__.py",
    )
    adapter_name = package_name + "._windows_job_types"
    monkeypatch.setitem(sys.modules, adapter_name, ModuleType(adapter_name))
    module = _load_source(
        adapter_name,
        ROOT / "libs/agent-procutil/src/agent_procutil/_windows_job_types.py",
    )
    assert "_JobBasicAccountingInformation" not in vars(module)
    with pytest.raises(AttributeError):
        module.unknown_accounting_type
    monkeypatch.setitem(sys.modules, "ctypes", _inert_native_import())
    accounting = module._JobBasicAccountingInformation
    assert module._JobBasicAccountingInformation is accounting
    assert vars(module)["_JobBasicAccountingInformation"] is accounting
    assert len(accounting._fields_) == 8


@pytest.mark.parametrize("failed", [False, True])
def test_retained_streaming_packet_writer_settles_without_reopening_sources(
    installed: tuple[SimpleNamespace, Path], monkeypatch: pytest.MonkeyPatch,
    failed: bool, _canonical: bool = False,
) -> None:
    construction, _, evidence = installed_procutil(installed, monkeypatch)

    class Thread:
        def __init__(self, target: Callable[..., object], args: tuple[Any, ...] = (), **_kwargs: object) -> None:
            self.target, self.args = target, args

        def start(self) -> None:
            self.target(*self.args)

        def join(self, _timeout: float) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    class Input(io.BytesIO):
        written: bytes | None = None

        def write(self, data: Any) -> int:
            if failed:
                raise OSError("fixture packet write failed")
            return super().write(data[:2])

        def close(self) -> None:
            self.written = self.getvalue()
            super().close()

    class Selector:
        def __enter__(self) -> "Selector":
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def register(self, *_args: object) -> None:
            pass

        def select(self, _timeout: float) -> list[tuple[str, int]]:
            return [("fixture-readable", 1)]

    process = SimpleNamespace(
        args=["fixture"], stdin=Input(), stdout=io.BytesIO(b"out"),
        stderr=io.BytesIO(b"err"), poll=lambda: 0, text_mode=False,
    )
    with construction._procutil_resource(evidence) as package, monkeypatch.context() as modules:
        streaming = sys.modules[package.__name__ + ".streaming"]
        if _canonical:
            name = package.__name__ + ".measured_streaming"
            modules.setitem(sys.modules, name, ModuleType(name))
            streaming = _load_source(
                name, ROOT / "libs/agent-procutil/src/agent_procutil/streaming.py",
            )
        monkeypatch.setattr(streaming.threading, "Thread", Thread)
        monkeypatch.setattr(streaming.selectors, "DefaultSelector", Selector)
        monkeypatch.setattr(streaming, "_windows_pipe_probe", lambda _stream: lambda: 4096)
        capture = streaming.SyncProcessOutput(process, input_bytes=b"complete packet")
        if failed:
            with pytest.raises(OSError, match="fixture packet write failed"):
                capture.wait(1)
        else:
            capture.wait(1)
        assert capture.finish(1) == (b"out", b"err")
        assert process.stdin.closed
        assert process.stdin.written == (b"" if failed else b"complete packet")
        assert capture._finished


def test_retained_relay_launch_uses_the_verified_bytes_not_its_file(
    installed: tuple[SimpleNamespace, Path], monkeypatch: pytest.MonkeyPatch, _canonical: bool = False,
) -> None:
    construction, _, evidence = installed_procutil(installed, monkeypatch)
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def launch(argv: list[str], **options: Any) -> None:
        calls.append((argv, options))
        raise RuntimeError("fixture launch stopped before native execution")

    with construction._procutil_resource(evidence) as package, monkeypatch.context() as modules:
        relay = sys.modules[package.__name__ + "._output_relay"]
        retained = relay._retained_source_bytes
        if _canonical:
            name = package.__name__ + ".measured_relay"
            modules.setitem(sys.modules, name, ModuleType(name))
            relay = _load_source(
                name, ROOT / "libs/agent-procutil/src/agent_procutil/_output_relay.py",
            )
            setattr(relay, "_retained_source_bytes", retained)
        monkeypatch.setattr(package, "spawn_sync_in_kill_on_close_job", launch)
        monkeypatch.setattr(relay, "Path", lambda *_: pytest.fail("reopened relay path"))
        with pytest.raises(RuntimeError, match="fixture launch stopped"):
            relay.ByteRelay(3)
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv[1:4] == ["-I", "-B", "-c"]
    assert base64.b64encode(retained).decode("ascii") in argv[4]
    assert argv[5] == "--copy"
    assert options["allow_breakaway"] is False


@pytest.mark.parametrize("member", ["streaming", "relay"])
def test_canonical_streaming_implementations_are_measured(
    installed: tuple[SimpleNamespace, Path], monkeypatch: pytest.MonkeyPatch, member: str,
) -> None:
    if member == "streaming":
        for failed in (False, True):
            test_retained_streaming_packet_writer_settles_without_reopening_sources(
                installed, monkeypatch, failed, _canonical=True,
            )
    else:
        test_retained_relay_launch_uses_the_verified_bytes_not_its_file(
            installed, monkeypatch, _canonical=True,
        )


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("failed", [False, True])
def test_construction_owner_call_keeps_pair_available_and_preserves_failure_custody(
    installed: tuple[SimpleNamespace, Path], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, failed: bool, platform: str,
) -> None:
    monkeypatch.setitem(sys.modules, "ctypes", _inert_native_import())
    _diagnostics.test_construction_owner_call_keeps_pair_available_and_preserves_failure_custody(
        installed, monkeypatch, tmp_path, failed, platform,
    )


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("member", [
    "_construction_procutil/__init__.py", "_construction_procutil/_job_scopes.py",
    "_construction_procutil/_windows_job_types.py",
    "_construction_procutil/streaming.py", "_construction_procutil/_output_relay.py",
    "_versioned_runtime.py", "versioned_runtime_leases.py", "versioned_runtime_construction.py",
    "versioned_runtime_source.py", "versioned_runtime_publication.py", "_installer_process.py",
    "versioned_runtime_identity.py", "versioned_runtime_fingerprint.py",
])
def test_guardian_receives_admitted_pair_after_disk_replacement(
    installed: tuple[SimpleNamespace, Path], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, member: str, failed: bool,
) -> None:
    construction, package, _ = installed_procutil(installed, monkeypatch, diagnose=False)
    installed_runtime(installed, monkeypatch)
    path = Path(__file__).parents[2] / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    process_bytes = path.read_bytes()
    setattr(owner, "_retained_source_bytes", process_bytes)
    (package / "_installer_process.py").write_bytes(process_bytes)
    original = construction.artifact_staging._bytes
    observed: list[list[str]] = []
    failure: Any = RuntimeError("native ownership is unconfirmed")
    failure.process, failure.job = object(), object()
    custody = failure.process, failure.job

    def replaced(path: Path, limit: int) -> bytes:
        content = original(path, limit)
        if path == package / member:
            path.write_text("raise AssertionError('late unadmitted guardian code executed')\n")
        return cast(bytes, content)

    class Guardian:
        returncode = 0
        stdin = None

        def __init__(self, argv: list[str], **options: Any) -> None:
            assert "--procutil-path" not in argv
            assert options["stdin"] == subprocess.PIPE
            assert options["close_fds"] is True
            assert len(options["startupinfo"].lpAttributeList["handle_list"]) == 1
            observed.append(argv)
            self.bootstrap = argv[argv.index("-c") + 1]
            self.completed = False

        def communicate(self, *, input: str | None = None, timeout: float) -> tuple[str, str]:
            if not self.completed:
                assert isinstance(input, str)
                before = set(sys.modules)
                namespace: dict[str, Any] = {"__name__": "fixture_retained_guardian"}
                with monkeypatch.context() as stdio:
                    stdio.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(input.encode("ascii"))))
                    exec(compile(self.bootstrap, "<guardian-bootstrap>", "exec"), namespace)
                with namespace["_load_guardian_resources"](namespace["_guardian_sources"]) as (runtime, module):
                    runtime.require_immutable_environment(tmp_path / "guardian-check")
                    private_modules = {
                        name for name in sys.modules
                        if name.startswith((runtime.__name__, module.__name__))
                    }
                    assert module.__path__ == []
                    assert module._job_child_environment({}, inherit_current=False) == {}
                    assert module.__name__ in sys.modules
                    accounting_module = sys.modules[module.__name__ + "._windows_job_types"]
                    assert "_JobBasicAccountingInformation" not in vars(accounting_module)
                    # The native attribute resolves from retained bytes, never
                    # from the substituted file or an ambient package.
                    accounting = module._JobBasicAccountingInformation
                    assert accounting is accounting_module._JobBasicAccountingInformation
                    assert [name for name, _ in accounting._fields_] == [
                        "TotalUserTime", "TotalKernelTime", "ThisPeriodTotalUserTime",
                        "ThisPeriodTotalKernelTime", "TotalPageFaultCount", "TotalProcesses",
                        "ActiveProcesses", "TotalTerminatedProcesses",
                    ]
                    assert runtime._runtime_component("versioned_runtime_leases").__name__ in sys.modules
                assert before <= set(sys.modules)
                assert not private_modules.intersection(sys.modules)
                self.completed = True
                if failed:
                    raise failure
            else:
                assert input is None
            return json.dumps({
                "returncode": 0, "stdout": "complete", "stderr": "",
                "timed_out": False, "launch_error": None,
            }), ""

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda value: value))
    monkeypatch.setitem(sys.modules, "ctypes", _inert_native_import())
    monkeypatch.setattr(owner, "os", SimpleNamespace(
        **{**vars(os), "name": "nt", "set_handle_inheritable": lambda *_: None},
    ))
    monkeypatch.setattr(construction, "os", owner.os)
    monkeypatch.setattr(owner.subprocess, "STARTUPINFO", SimpleNamespace, raising=False)
    monkeypatch.setattr(owner.subprocess, "Popen", Guardian)
    monkeypatch.setattr(construction.artifact_staging, "_bytes", replaced)
    def process_resource(name: str, *, evidence: dict[str, Any]) -> ModuleType:
        assert name == "_installer_process.py"
        _path, content = construction._process_resource_data(name, evidence=evidence)
        assert content == process_bytes
        return owner

    installed[0].files = [
        entry for entry in installed[0].files if str(entry) != "fleet_manager/_installer_process.py"
    ] + [type(installed[0].files[0])("fleet_manager/_installer_process.py", process_bytes)]
    evidence = construction.artifact_staging.diagnose_client()
    monkeypatch.setattr(construction, "_process_resource", process_resource)
    slot = tmp_path / "runtime" / "versions" / "fixture"
    slot.mkdir(parents=True)
    if failed:
        with pytest.raises(RuntimeError) as caught:
            construction._run(["fixture"], slot, "fixture", descriptor=1, resource_evidence=evidence)
        assert caught.value is failure
        assert (failure.process, failure.job) == custody
    else:
        assert construction._run(
            ["fixture"], slot, "fixture", descriptor=1, resource_evidence=evidence,
        ) == b"complete"
    assert len(observed) == 1


@pytest.mark.parametrize("fault", ["missing", "missing-accounting", "extra", "text", "empty", "oversized"])
def test_guardian_refuses_invalid_closure_without_read_or_execution(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    path = Path(__file__).parents[2] / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    sources: dict[str, Any] = {name: b"raise AssertionError('invalid closure executed')\n" for name in owner._GUARDIAN_MEMBERS}
    if fault == "missing":
        sources.pop("_construction_procutil/_job_scopes.py")
    elif fault == "missing-accounting":
        sources.pop("_construction_procutil/_windows_job_types.py")
    elif fault == "extra":
        sources["extra.py"] = b"extra"
    elif fault == "text":
        sources["_installer_process.py"] = "text"
    elif fault == "empty":
        sources["_installer_process.py"] = b""
    else:
        sources["_installer_process.py"] = b"x" * (owner._GUARDIAN_SOURCE_LIMIT + 1)
    monkeypatch.setattr(Path, "open", lambda *_a, **_k: pytest.fail("provided closure reopened a file"))
    with pytest.raises(ValueError, match="exact bounded source closure"):
        owner._guardian_packet(None, None, sources)
    before = set(sys.modules)
    with pytest.raises(ValueError, match="exact bounded source closure"):
        with owner._load_guardian_resources(sources):
            pytest.fail("invalid closure was admitted")
    assert set(sys.modules) == before


@pytest.mark.parametrize("fault", [
    "missing", "missing-accounting", "extra", "bad-base64", "empty", "oversized", "nonstring", "duplicate",
])
def test_bootstrap_rejects_invalid_complete_packet_before_executing_owner(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    path = Path(__file__).parents[2] / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    encoded: dict[str, Any] = {
        name: base64.b64encode(b"raise AssertionError('invalid closure executed')\n").decode("ascii")
        for name in owner._GUARDIAN_MEMBERS
    }
    if fault == "missing":
        encoded.pop("_construction_procutil/_job_scopes.py")
    elif fault == "missing-accounting":
        encoded.pop("_construction_procutil/_windows_job_types.py")
    elif fault == "extra":
        encoded["extra.py"] = encoded["_installer_process.py"]
    elif fault == "bad-base64":
        encoded["_installer_process.py"] = "?"
    elif fault == "empty":
        encoded["_installer_process.py"] = ""
    elif fault == "oversized":
        encoded["_installer_process.py"] = base64.b64encode(b"x" * (owner._GUARDIAN_SOURCE_LIMIT + 1)).decode("ascii")
    elif fault == "nonstring":
        encoded["_installer_process.py"] = 1
    packet = json.dumps(encoded)
    if fault == "duplicate":
        packet = packet[:-1] + ', "_installer_process.py": ' + json.dumps(encoded["_installer_process.py"]) + "}"
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(packet.encode("ascii"))))
    with pytest.raises(ValueError):
        exec(compile(owner._GUARDIAN_BOOTSTRAP, "<guardian-bootstrap>", "exec"), {"__name__": "fixture"})


@pytest.mark.parametrize("boundary", ["spawn", "completion"])
def test_guardian_cannot_report_success_after_requested_execution_limit(
    monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    path = ROOT / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    clock = {"now": 0.0}
    observed: list[tuple[str, float]] = []

    def communicate(*, timeout: float) -> tuple[str, str]:
        if boundary == "completion":
            clock["now"] = 2.0
        return "complete", ""

    process = SimpleNamespace(returncode=0, communicate=communicate, wait=lambda **_: None)
    job = SimpleNamespace(terminate_and_wait=lambda timeout: observed.append(("retire", timeout)))

    def spawn(*_args: object, **_kwargs: object) -> tuple[SimpleNamespace, SimpleNamespace]:
        if boundary == "spawn":
            clock["now"] = 2.0
        return process, job

    procutil = SimpleNamespace(
        spawn_sync_in_kill_on_close_job=spawn, no_window_kwargs=lambda: {},
        SyncProcessLaunchError=RuntimeError,
    )
    monkeypatch.setattr(owner, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    outcome = owner._run_guardian_child(
        SimpleNamespace(timeout=1.0), ["fixture"], procutil, lambda: False, None,
        {"returncode": 1, "stdout": "", "stderr": "", "timed_out": True, "launch_error": None},
    )
    assert outcome["timed_out"] is True
    assert observed == [("retire", 10)]


@pytest.mark.parametrize("absolute_deadline", [None, 2.0])
def test_progress_guardian_renews_only_quiet_time_and_keeps_explicit_cap(
    monkeypatch: pytest.MonkeyPatch, absolute_deadline: float | None,
) -> None:
    path = ROOT / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    clock = {"now": 0.0}
    observed: list[tuple[str, float]] = []
    process = SimpleNamespace(returncode=0, wait=lambda **_: None)
    job = SimpleNamespace(terminate_and_wait=lambda timeout: observed.append(("retire", timeout)))

    def wait(timeout: float, **options: Any) -> None:
        assert timeout == 1.0
        assert options["deadline"] == absolute_deadline
        clock["now"] = 3.0

    capture = SimpleNamespace(
        wait=wait, finish=lambda _: ("productive", ""), deliver=lambda: None,
        archive_failed=False, with_presentation_notice=lambda text, _notice: text,
    )
    procutil = SimpleNamespace(
        spawn_sync_in_kill_on_close_job=lambda *_a, **_k: (process, job),
        no_window_kwargs=lambda: {}, SyncProcessLaunchError=RuntimeError,
    )
    monkeypatch.setattr(owner, "_output_capture", lambda *_a, **_k: capture)
    monkeypatch.setattr(owner, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(owner, "sys", SimpleNamespace(stderr=SimpleNamespace(fileno=lambda: 2)))
    outcome = owner._run_guardian_child(
        SimpleNamespace(timeout=1.0, progress_output=True), ["fixture"], procutil,
        lambda: False, absolute_deadline, {},
    )
    assert outcome["timed_out"] is (absolute_deadline is not None)
    assert outcome["stdout"] == "productive"
    assert observed == [("retire", 10)]


@pytest.mark.parametrize("deadline", [None, 2.0])
@pytest.mark.parametrize("boundary", ["packet", "startup", "completion", "retirement"])
def test_retained_guardian_preserves_deadline_before_launch_and_after_settlement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, boundary: str, deadline: float | None,
) -> None:
    path = ROOT / "libs/installer-engine/installer_engine_process.py"
    spec = importlib.util.spec_from_file_location("fixture_guardian", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    clock = {"now": 0.0}
    launches: list[list[str]] = []
    inheritance: list[bool] = []

    def packet(*_args: object) -> str:
        if boundary == "packet":
            clock["now"] = 3.0
        return "{}"

    def startup() -> SimpleNamespace:
        if boundary == "startup":
            clock["now"] = 3.0
        return SimpleNamespace()

    class Guardian:
        returncode = 0

        def __init__(self, argv: list[str], **_options: object) -> None:
            self.stdin = None
            assert argv[argv.index("--deadline") + 1] == "2.0"
            launches.append(argv)
            self.calls = 0

        def communicate(self, *, input: str | None = None, timeout: float) -> tuple[str, str]:
            self.calls += 1
            assert 0 < timeout <= 32
            if boundary == "completion" or boundary == "retirement" and self.calls == 2:
                clock["now"] = 3.0
            return json.dumps({
                "returncode": 0, "stdout": "complete", "stderr": "",
                "timed_out": False, "launch_error": None,
            }), ""

    monkeypatch.setattr(owner, "_guardian_packet", packet)
    monkeypatch.setattr(owner, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda value: value))
    monkeypatch.setattr(owner, "os", SimpleNamespace(
        **{**vars(os), "set_handle_inheritable": lambda _handle, flag: inheritance.append(flag)},
    ))
    monkeypatch.setattr(owner.subprocess, "STARTUPINFO", startup, raising=False)
    monkeypatch.setattr(owner.subprocess, "Popen", Guardian)
    with pytest.raises(owner.ChildTimeoutExpired) as caught:
        owner._retained_windows(
            ["fixture"], cwd=tmp_path, env={}, timeout=2.0,
            procutil=SimpleNamespace(no_window_kwargs=lambda: {}),
            root=tmp_path, version="fixture", runtime_path=tmp_path / "runtime.py",
            deadline=deadline,
        )
    assert caught.value.output == ("" if boundary in ("packet", "startup") else "complete")
    assert len(launches) == (0 if boundary in ("packet", "startup") else 1)
    assert inheritance == [True, False]
