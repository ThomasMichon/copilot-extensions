"""The real child owner must not clamp an opted-in callback to acquisition time."""
from __future__ import annotations

from contextlib import contextmanager
import base64
import importlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
for directory in ("installer-engine", "versioned-runtime"):
    sys.path.insert(0, str(ROOT / "libs" / directory))
import installer_engine
import installer_engine_process
from test_local_install_source import application_adapter as _application_adapter

application_adapter = _application_adapter
_CHILD = installer_engine._child


def test_long_callback_reaches_real_child_owner_with_retained_execution_budget(
    application_adapter: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = application_adapter
    source, backend = fixture.source, fixture.source.engine
    clock = [100.0]
    monkeypatch.setattr(source, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(backend, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    for location in (fixture.application, fixture.old):
        path = location / "application.json"
        declaration = json.loads(path.read_text())
        declaration["callback_timeout_seconds"] = {"setup": 180, "start": 900}
        path.write_text(json.dumps(declaration))

    def check_deadline(deadline: float) -> None:
        if clock[0] >= deadline:
            raise TimeoutError("retained execution deadline expired")

    def verify() -> None:
        check_deadline(fixture.inputs.deadline)

    @contextmanager
    def retained(
        snapshot: Path, component: str, *, retention_deadline: float | None = None,
        selected: Any = None,
    ) -> Iterator[tuple[Any, SimpleNamespace]]:
        fixture.inputs.deadline = retention_deadline or clock[0] + 600
        fixture.inputs.verify = verify
        yield (
            selected if selected is not None else source.select_project(snapshot, component)
        ), fixture.inputs
        verify()

    observations: list[dict[str, Any]] = []

    def run_owned(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        observations.append(options)
        assert options["timeout"] == 1740
        assert options["deadline"] == 3040
        clock[0] += 901
        check_deadline(options["deadline"])
        (fixture.old / "install-success.json").write_text(json.dumps({
            "state": "installed", "version": fixture.old.name,
        }))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(source, "project_inputs", retained)
    monkeypatch.setattr(backend, "_child", _CHILD)
    monkeypatch.setattr(backend, "_check_deadline", check_deadline)
    monkeypatch.setattr(backend, "_procutil", lambda _inputs: ModuleType("fixture_procutil"))
    monkeypatch.setattr(backend, "run_owned", run_owned)
    result = fixture.install()
    assert result == {"state": "installed", "slot": str(fixture.old)}
    assert clock[0] == 1001
    assert len(observations) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows retained Job guardian")
@pytest.mark.parametrize("boundary", ["guardian", "caller"])
@pytest.mark.parametrize("producer", ["success", "failed", "missing-receipt"])
def test_windows_application_keeps_producer_result_after_receiptless_relay_exit(
    application_adapter: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    boundary: str, producer: str,
) -> None:
    fixture = application_adapter
    process = installer_engine_process
    runtime_path = ROOT / "libs/versioned-runtime/versioned_runtime.py"
    spec = spec_from_file_location(
        "presentation_fixture_procutil",
        ROOT / "libs/agent-procutil/src/agent_procutil/__init__.py",
    )
    assert spec is not None and spec.loader is not None
    procutil = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, procutil)
    spec.loader.exec_module(procutil)
    sources = {
        name: base64.b64decode(value)
        for name, value in json.loads(process._guardian_packet(procutil, runtime_path, None)).items()
    }
    member = "_construction_procutil/_output_relay.py"
    marker = b'if __name__ == "__main__":'
    assert marker in sources[member]
    fault = sources[member].replace(marker, b'''
def _copy(parent_pid):
    if first := sys.stdin.buffer.readline():
        os.write(1, first)
    if sys.stdin.buffer.readline():
        Path(os.environ["INSTALLER_TEST_RELAY_SIGNAL"]).touch()
        os._exit(1)
    return 0

''' + marker)
    if boundary == "guardian":
        sources[member] = fault
    else:
        relay = importlib.import_module(procutil.__name__ + "._output_relay")
        monkeypatch.setattr(relay, "_retained_source_bytes", fault, raising=False)

    signal = tmp_path / "relay-exited"
    monkeypatch.setenv("INSTALLER_TEST_RELAY_SIGNAL", str(signal))
    env = dict(os.environ)
    child_source = """
import json, pathlib, sys, time
gate, slot, mode = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
print("started", flush=True)
print("staged", flush=True)
deadline = time.monotonic() + 8
while not gate.exists():
    if time.monotonic() >= deadline:
        raise SystemExit(29)
    time.sleep(.01)
for _ in range(13):
    print("still working", flush=True)
    time.sleep(.2)
if mode == "success":
    (slot / "install-success.json").write_text(json.dumps({"state": "installed", "version": slot.name}))
raise SystemExit(23 if mode == "failed" else 0)
"""
    results: list[subprocess.CompletedProcess[str]] = []

    def run_child(_argv: list[str], *, candidate: Path, **_options: Any) -> None:
        with (
            (tmp_path / "forwarded").open("wb") as output,
            fixture.source.engine.runtime.construction_lease(fixture.root, candidate.name) as descriptor,
        ):
            results.append(process.run_owned(
                [sys.executable, "-I", "-B", "-c", child_source, str(signal), str(candidate), producer],
                cwd=candidate, env=env, timeout=2, procutil=procutil,
                construction_fd=descriptor, runtime_root=fixture.root,
                runtime_version=candidate.name, runtime_path=runtime_path, guardian_sources=sources,
                output_fds={"stderr": output.fileno()},
            ))

    monkeypatch.setattr(fixture.source.engine, "_child", run_child)
    warning = "WARNING: installer output forwarding was incomplete."
    if producer == "success":
        assert fixture.install() == {"state": "installed", "slot": str(fixture.old)}
        assert results[0].stderr.count(warning) == 1
    elif producer == "failed":
        with pytest.raises(subprocess.CalledProcessError) as failure:
            fixture.install()
        assert failure.value.returncode == 23
        assert failure.value.stderr.count(warning) == 1
    else:
        with pytest.raises(FileNotFoundError, match="install-success.json"):
            fixture.install()
        assert results[0].returncode == 0
        assert results[0].stderr.count(warning) == 1
    assert signal.is_file()
    assert (fixture.old / "install-success.json").is_file() is (producer == "success")
