"""Regression tests for incomplete numbered slot cleanup and retry recovery in installer_engine."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INSTALLER_DIR = _REPO_ROOT / "libs" / "installer-engine"
_RUNTIME_DIR = _REPO_ROOT / "libs" / "versioned-runtime"


def _load_canonical_engine(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    for directory in (_INSTALLER_DIR, _RUNTIME_DIR):
        text = str(directory)
        if text not in sys.path:
            monkeypatch.syspath_prepend(text)
    spec = importlib.util.spec_from_file_location(
        "canonical_installer_engine_partial_slot",
        _INSTALLER_DIR / "installer_engine.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _create_fake_application(
    engine: ModuleType, tmp_path: Path,
) -> tuple[Path, Path, Path, Any]:
    """Build a minimal self-contained plugin + application directory for _construct testing."""
    plugin = tmp_path / "plugin"
    (plugin / "src").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "example-app"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (plugin / "src" / "example_app.py").write_text("VALUE = 1\n", encoding="utf-8")

    application = tmp_path / "application"
    (application / "wheels").mkdir(parents=True)
    (application / ".python-version").write_text("3.12\n", encoding="utf-8")
    (application / "application.json").write_text(
        json.dumps({"name": "example-app", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (application / "install.ps1").write_text("param([switch]$stage)\nexit 0\n", encoding="utf-8")
    (application / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    wheel = application / "wheels" / "example_app-1.0.0-py3-none-any.whl"
    wheel_bytes = b"PK\x05\x06" + b"\x00" * 18
    wheel.write_bytes(wheel_bytes)
    wheel_hash = hashlib.sha256(wheel_bytes).hexdigest()

    from dataclasses import dataclass
    import installer_wheel_snapshot as wheel_snapshot_mod

    @dataclass(frozen=True)
    class _FakeWheelSnapshot(wheel_snapshot_mod.WheelSnapshot):
        def verify(self) -> None:
            return None

    wheel_stat = wheel.stat()
    wheel_inputs = engine.WheelInstallInputs(
        snapshot=_FakeWheelSnapshot(
            paths={wheel.name: wheel},
            archives={},
            _records={wheel.name: (wheel_stat, wheel_stat, wheel_hash, len(wheel_bytes))},
            _deadline=time.monotonic() + 120.0,
        ),
        binding_json=json.dumps({"profile": "fixture"}, sort_keys=True, separators=(",", ":")),
        distributions=(("example-app", "1.0.0", wheel.name, wheel_hash),),
    )
    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    uv.write_text("", encoding="utf-8")
    return plugin, application, uv, wheel_inputs


def _fake_stage_child(
    *,
    fail_attempts: set[int],
    attempts: list[int],
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Fake _child for application staging that either fails or creates a minimal slot .venv."""
    def _run(
        argv: list[str],
        *,
        candidate: Path | None = None,
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        attempt = len(attempts) + 1
        attempts.append(attempt)
        if attempt in fail_attempts:
            raise subprocess.CalledProcessError(1, argv, output="", stderr="")
        assert candidate is not None
        venv = candidate / ".venv"
        py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_bytes(b"fake-python")
        (venv / "pyvenv.cfg").write_text("home = .\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return _run


def _patch_lightweight_engine(
    engine: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    *,
    child_runner: Any,
) -> None:
    """Patch only external subprocess/wheel hooks while keeping real versioned_runtime & _construct."""
    from contextlib import contextmanager
    from dataclasses import replace

    @contextmanager
    def _passthrough_retained(
        inputs: Any, _uv: Path, _python: Path, *, refresh: bool, timeout: float = 180,
    ) -> Iterator[Any]:
        retained_hash = engine.runtime.fingerprint_source(
            engine._source_input_files(inputs.packages, closed_wheel_source=inputs.closed_wheel_source),
        )
        yield replace(inputs, retained_hash=retained_hash)

    monkeypatch.setattr(engine, "_retained_inputs", _passthrough_retained)
    monkeypatch.setattr(engine, "_verify_application_wheels", lambda _inputs, _slot: None)
    monkeypatch.setattr(engine, "_input_origins", lambda _inputs, _slot: {})
    monkeypatch.setattr(engine, "_verify_installed", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "check_construction", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "_child", child_runner)


def test_preexisting_partial_numbered_slot_is_cleaned_before_application_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-existing unready numbered slot containing .python-version must not wedge
    retries with FileExistsError during _construct()."""
    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    version = "0.9.22-dev1+source.84cf1beb"
    partial_slot = root / "versions" / version
    partial_slot.mkdir(parents=True)
    # Seed the exact leftover files from an earlier aborted Windows staging attempt.
    (partial_slot / ".python-version").write_text("3.12\n", encoding="utf-8")
    (partial_slot / "install.ps1").write_text("stale\n", encoding="utf-8")
    (partial_slot / "leftover.txt").write_text("orphan\n", encoding="utf-8")

    attempts: list[int] = []
    _patch_lightweight_engine(
        engine, monkeypatch,
        child_runner=_fake_stage_child(fail_attempts=set(), attempts=attempts),
    )

    with engine.numbered_candidate(
        root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
        health_module="example_app", wheel_inputs=wheel_inputs, application=application,
        reuse_generations=False,
    ) as candidate:
        assert candidate.reused is False
        assert candidate.slot == partial_slot
        assert (candidate.slot / ".python-version").is_file()
        assert not (candidate.slot / "leftover.txt").exists()
        assert engine.runtime.is_complete(root, version)
    assert attempts == [1]


def test_failed_application_staging_discards_partial_slot_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When install.ps1 --stage exits non-zero after copying files into the slot,
    numbered_candidate discards the unfinished slot so no orphan remains and retry succeeds."""
    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    version = "0.9.22-dev1+source.retry1"
    slot_dir = root / "versions" / version

    attempts: list[int] = []
    _patch_lightweight_engine(
        engine, monkeypatch,
        child_runner=_fake_stage_child(fail_attempts={1}, attempts=attempts),
    )

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ):
            pytest.fail("failed staging must not yield a ready candidate")
    assert exc_info.value.returncode == 1
    assert not slot_dir.exists()
    assert not engine.runtime.marker_path(root, version).exists()

    # Same-target retry succeeds cleanly without FileExistsError.
    with engine.numbered_candidate(
        root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
        health_module="example_app", wheel_inputs=wheel_inputs, application=application,
        reuse_generations=False,
    ) as candidate:
        assert candidate.reused is False
        assert engine.runtime.is_complete(root, version)
    assert attempts == [1, 2]


def test_failed_cleanup_preserves_primary_error_and_retry_still_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """If discard_failed_candidate fails (e.g. transient AV lock), the primary failure
    propagates intact and the next retry still cleans the partial slot via clean_incomplete."""
    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    version = "0.9.22-dev1+source.retry2"
    slot_dir = root / "versions" / version

    attempts: list[int] = []
    _patch_lightweight_engine(
        engine, monkeypatch,
        child_runner=_fake_stage_child(fail_attempts={1}, attempts=attempts),
    )

    real_discard = engine.runtime.discard_failed_candidate

    def _failing_discard(*_a: Any, **_k: Any) -> bool:
        raise PermissionError("injected transient AV lock")

    monkeypatch.setattr(engine.runtime, "discard_failed_candidate", _failing_discard)
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ):
            pytest.fail("failed staging must not yield a ready candidate")
    assert exc_info.value.returncode == 1
    assert "failed-candidate-cleanup: injected transient AV lock" in capsys.readouterr().err
    # Partial slot survived the failed discard.
    assert (slot_dir / ".python-version").is_file()

    # Restore normal cleanup; retry cleans the surviving partial slot via clean_incomplete=True.
    monkeypatch.setattr(engine.runtime, "discard_failed_candidate", real_discard)
    with engine.numbered_candidate(
        root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
        health_module="example_app", wheel_inputs=wheel_inputs, application=application,
        reuse_generations=False,
    ) as candidate:
        assert candidate.reused is False
        assert engine.runtime.is_complete(root, version)
    assert attempts == [1, 2]


def test_committed_immutable_slot_is_preserved_on_reuse_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completed numbered slots stay strictly immutable: matching hash reuses without
    reconstructing, different hash raises ContentRepairRequired, corrupt marker raises HealthRepairRequired."""
    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    version = "0.9.22-dev1+source.immutable1"

    attempts: list[int] = []
    _patch_lightweight_engine(
        engine, monkeypatch,
        child_runner=_fake_stage_child(fail_attempts=set(), attempts=attempts),
    )

    with engine.numbered_candidate(
        root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
        health_module="example_app", wheel_inputs=wheel_inputs, application=application,
        reuse_generations=False,
    ) as first:
        sentinel = first.slot / "published-sentinel.txt"
        sentinel.write_text("immutable\n", encoding="utf-8")

    # Matching payload hash -> reuse without touching published files.
    with engine.numbered_candidate(
        root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
        health_module="example_app", wheel_inputs=wheel_inputs, application=application,
        reuse_generations=False,
    ) as reused:
        assert reused.reused is True
        assert sentinel.read_text(encoding="utf-8") == "immutable\n"
    assert attempts == [1]

    # Changed source content -> ContentRepairRequired, published slot untouched.
    (plugin / "src" / "example_app.py").write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(engine.ContentRepairRequired):
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ):
            pytest.fail("content conflict must refuse")
    assert sentinel.read_text(encoding="utf-8") == "immutable\n"
    assert engine.runtime.is_complete(root, version)

    # Corrupt completion marker -> HealthRepairRequired, published slot untouched.
    marker = engine.runtime.marker_path(root, version)
    marker.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(engine.HealthRepairRequired):
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ):
            pytest.fail("corrupt marker must refuse")
    assert sentinel.read_text(encoding="utf-8") == "immutable\n"


def test_selected_incomplete_numbered_slot_is_refused_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incomplete numbered slot referenced by current-version must refuse reconstruction
    for distinct-generation repair rather than being deleted in place."""
    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    version = "0.9.22-dev1+source.selected1"
    partial_slot = root / "versions" / version
    partial_slot.mkdir(parents=True)
    sentinel = partial_slot / ".python-version"
    sentinel.write_text("3.12\n", encoding="utf-8")
    (root / "current-version").write_text(version + "\n", encoding="utf-8")

    attempts: list[int] = []
    _patch_lightweight_engine(
        engine, monkeypatch,
        child_runner=_fake_stage_child(fail_attempts=set(), attempts=attempts),
    )

    with pytest.raises(RuntimeError, match="selected incomplete runtime requires distinct-generation health repair"):
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ):
            pytest.fail("selected incomplete slot must refuse")
    assert sentinel.is_file()
    assert attempts == []


def test_child_failure_logs_exit_code_and_command_when_streams_are_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Even when a failing child emits no captured stdout/stderr (e.g. inherited-stream
    fallback), _child logs its exit code and executable name to stderr before re-raising."""
    from contextlib import contextmanager

    engine = _load_canonical_engine(monkeypatch)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    inputs = engine.FrozenInputs(plugin, (plugin,), "0" * 64)

    @contextmanager
    def _fake_procutil(*_a: Any, **_k: Any) -> Iterator[object]:
        yield object()

    def _fail_run(argv: list[str], **_k: Any) -> Any:
        raise subprocess.CalledProcessError(1, argv, output="", stderr="")

    monkeypatch.setattr(engine, "retained_procutil", _fake_procutil)
    monkeypatch.setattr(engine, "run_owned", _fail_run)

    with pytest.raises(subprocess.CalledProcessError):
        engine._child(
            [str(tmp_path / "powershell.exe"), "-File", "install.ps1", "--stage"],
            inputs=inputs, descriptor=None, timeout=10,
        )
    err = capsys.readouterr().err
    assert "Installer child failed (exit 1): powershell.exe" in err


def test_fresh_slot_construction_succeeds_while_unrelated_publication_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh-slot construction must not request clean_incomplete=True (which acquires
    the root-wide publication lock with timeout=0) when versions/<version> does not exist."""
    import threading

    engine = _load_canonical_engine(monkeypatch)
    plugin, application, uv, wheel_inputs = _create_fake_application(engine, tmp_path)
    root = tmp_path / "app-root"
    root.mkdir(parents=True)
    version = "0.9.22-dev1+source.freshpub1"

    pub_held = threading.Event()
    release_pub = threading.Event()
    pub_released = threading.Event()

    def _hold_publication() -> None:
        with engine.runtime._publication_lease(root, timeout=5.0):
            pub_held.set()
            release_pub.wait(timeout=10.0)
        pub_released.set()

    holder = threading.Thread(target=_hold_publication, daemon=True)
    holder.start()
    assert pub_held.wait(timeout=5.0)

    attempts: list[int] = []
    inner_child = _fake_stage_child(fail_attempts=set(), attempts=attempts)

    def _child_after_slot(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # slot() has already succeeded while _publication_lease was held; now release
        # the unrelated publication lock so mark_complete() can finish normally.
        assert not pub_released.is_set()
        release_pub.set()
        assert pub_released.wait(timeout=5.0)
        return inner_child(argv, **kwargs)

    _patch_lightweight_engine(engine, monkeypatch, child_runner=_child_after_slot)
    try:
        with engine.numbered_candidate(
            root, version, plugin=plugin, uv=uv, base_python=Path(sys.executable),
            health_module="example_app", wheel_inputs=wheel_inputs, application=application,
            reuse_generations=False,
        ) as candidate:
            assert candidate.reused is False
            assert engine.runtime.is_complete(root, version)
    finally:
        release_pub.set()
        holder.join(timeout=5.0)
    assert attempts == [1]
