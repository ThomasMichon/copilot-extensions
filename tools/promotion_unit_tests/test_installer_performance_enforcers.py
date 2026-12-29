"""In-process CI enforcers for installer performance budgets (Enforcers 1-5).

Exercises all five performance-defense contracts without spawning processes or
mutating repository state so the required ``unit-tests`` PR lane catches bloat,
hash-amplification, preflight cold-spawn, log-silence, and diagnostics regressions:

1. Static bloat & shrink-only budget ratchet (``check_installer_bloat``).
2. Closed-wheel file-I/O & hash-amplification budget (``freeze_inputs``).
3. Preflight subprocess-hop & ``-B`` flag accounting + zero-spawn current-app skip.
4. ``update-phase-timings/v1`` log parser, 5-minute wall-time & 30 s silence gate.
5. Child diagnostics forwarding & wheel-deadline starvation ratchet (``_child``).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
import importlib.util
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
import json
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_installer_bloat as bloat
import parse_update_timings as timings


def _budget_ceiling(section: str, metric: str) -> int:
    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    targets = cfg.get("targets", {}).get(section, {})
    baselines = cfg.get("baselines", {}).get(section, {})
    value = baselines.get(metric, targets[metric])
    assert isinstance(value, int)
    return value


def _load_installer_engine(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO / "libs" / "versioned-runtime"))
    monkeypatch.syspath_prepend(str(REPO / "libs" / "installer-engine"))
    path = REPO / "libs" / "installer-engine" / "installer_engine.py"
    spec = cast(
        ModuleSpec,
        importlib.util.spec_from_file_location("enforcer_installer_engine", path),
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    cast(Loader, spec.loader).exec_module(module)
    return module


# ── Enforcer 1: Static bloat & shrink-only budget ratchet ───────────────────


def test_enforcer1_budget_config_is_well_formed_and_shrink_only() -> None:
    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    assert cfg["schema"] == bloat.SCHEMA
    targets = cfg["targets"]
    assert targets["timings_s"]["full_suite_update_total_s"] <= 300
    assert targets["timings_s"]["incremental_update_total_s"] <= 60
    assert targets["timings_s"]["noop_update_total_s"] <= 15
    assert targets["timings_s"]["max_log_silence_s"] <= 30
    assert targets["preflight"]["subprocess_call_sites"] == 0
    assert targets["preflight"]["no_bytecode_flag_sites"] == 0
    assert targets["io"]["closed_wheel_freeze_hash_passes"] == 2
    assert targets["deadline"]["wheel_deadline_clamps_child_timeout"] == 0


def test_enforcer1_no_bytecode_flag_audit_and_ratchet(tmp_path: Path) -> None:
    plan = (
        tmp_path / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "update_runtime_plan.py"
    )
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        "import subprocess\n"
        "subprocess.run(['python', '-I', '-B', 'probe.py'])\n"
        "subprocess.run(['python', 'normal.py'])\n",
        encoding="utf-8",
    )
    audit = bloat.audit_repo(tmp_path)
    assert audit["preflight"]["subprocess_call_sites"] == 2
    assert audit["preflight"]["no_bytecode_flag_sites"] == 1
    cfg = bloat.build_refreshed_config(audit, initialize=True)
    assert bloat.check_budget(audit, cfg) == []

    # Adding a second -B cold spawn must immediately breach the shrink-only baseline.
    plan.write_text(
        "import subprocess\n"
        "subprocess.run(['python', '-I', '-B', 'probe1.py'])\n"
        "subprocess.run(['python', '-I', '-B', 'probe2.py'])\n",
        encoding="utf-8",
    )
    grown = bloat.audit_repo(tmp_path)
    errors = bloat.check_budget(grown, cfg)
    assert any("preflight.no_bytecode_flag_sites=2 exceeds baseline 1" in e for e in errors)


# ── Enforcer 2: Closed-wheel file-I/O & hash-amplification guard ────────────


def test_enforcer2_closed_wheel_freeze_hash_amplification_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _load_installer_engine(monkeypatch)
    plugin = tmp_path / "source" / "demo-plugin"
    (plugin / "src" / "demo_plugin").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "demo-plugin"\nversion = "1.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    (plugin / "src" / "demo_plugin" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (plugin / "src" / "demo_plugin" / "core.py").write_text(
        "def run(): return 1\n# " + ("x" * 4096) + "\n", encoding="utf-8",
    )
    # Seed a generated bytecode artifact to measure include_generated behavior.
    cache_dir = plugin / "src" / "demo_plugin" / "__pycache__"
    cache_dir.mkdir(parents=True)
    (cache_dir / "core.cpython-312.pyc").write_bytes(b"pyc-fixture")

    original_fingerprint = engine.runtime.fingerprint_source
    hash_passes = 0
    hashed_paths_per_pass: list[tuple[Path, ...]] = []

    def counting_fingerprint(files: tuple[Path, ...], *args: Any, **kwargs: Any) -> str:
        nonlocal hash_passes
        hash_passes += 1
        hashed_paths_per_pass.append(tuple(files))
        return cast(str, original_fingerprint(files, *args, **kwargs))

    class _InlineExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _InlineExecutor:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
            fut: Future[Any] = Future()
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                fut.set_exception(exc)
            return fut

    def _serial_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        return results

    fingerprint_mod = engine.runtime._runtime_component("versioned_runtime_fingerprint")
    monkeypatch.setattr(fingerprint_mod, "ThreadPoolExecutor", _InlineExecutor)
    monkeypatch.setattr(engine, "_bounded_content_map", _serial_map)
    monkeypatch.setattr(engine.runtime, "fingerprint_source", counting_fingerprint)

    # Also count actual payload-byte hashing through hashlib.sha256 across the
    # entire closed-wheel freeze so extra per-file digests cannot hide behind a
    # single fingerprint_source() wrapper call.
    import hashlib as _hashlib

    real_sha256 = _hashlib.sha256
    hashed_payload_bytes = 0

    class _CountingHash:
        def __init__(self, initial: bytes = b"") -> None:
            nonlocal hashed_payload_bytes
            self._inner = real_sha256(initial)
            hashed_payload_bytes += len(initial)

        def update(self, data: bytes) -> None:
            nonlocal hashed_payload_bytes
            hashed_payload_bytes += len(data)
            self._inner.update(data)

        def digest(self) -> bytes:
            return self._inner.digest()

        def hexdigest(self) -> str:
            return self._inner.hexdigest()

    monkeypatch.setattr(_hashlib, "sha256", lambda data=b"": _CountingHash(data))
    snapshot_mod = sys.modules["installer_wheel_snapshot"]
    real_file_sig = snapshot_mod._file_sig

    # 1. Normal path (POSIX st_ctime_ns or Windows ChangeTime available): must stay
    #    strictly within the 2-pass ceiling for both wrapper calls and actual SHA-256 bytes.
    def _available_sig(src: Path, native: Callable[[Path], str]) -> tuple[int, int, int, int, int, int | None]:
        st = Path(native(src)).lstat()
        return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev, 1)

    monkeypatch.setattr(snapshot_mod, "_file_sig", _available_sig)
    dest = tmp_path / "frozen"
    frozen = engine.freeze_inputs(plugin, dest, closed_wheel_source=True)
    assert frozen.closed_wheel_source is True

    max_passes = _budget_ceiling("io", "closed_wheel_freeze_hash_passes")
    assert hash_passes <= max_passes, (
        f"closed_wheel freeze_inputs performed {hash_passes} full hash passes "
        f"(budget ceiling: {max_passes}, target: 2)"
    )
    total_input_bytes = sum(p.stat().st_size for p in hashed_paths_per_pass[0])
    # Two canonical passes hash each file's bytes at most twice plus small manifest
    # framing (relative paths + hex digests), well below 3x payload bytes.
    assert hashed_payload_bytes <= total_input_bytes * max_passes + 2048, (
        f"closed_wheel freeze_inputs hashed {hashed_payload_bytes} bytes for "
        f"{total_input_bytes} bytes of input (max passes={max_passes})"
    )

    generated_hashed = sum(
        1 for p in hashed_paths_per_pass[0] if "__pycache__" in p.parts or p.suffix == ".pyc"
    )
    include_generated_ceiling = _budget_ceiling("io", "closed_wheel_include_generated")
    if include_generated_ceiling == 0:
        assert generated_hashed == 0, (
            f"closed_wheel freeze_inputs hashed {generated_hashed} generated __pycache__/.pyc files"
        )
    else:
        assert generated_hashed <= 1

    # 2. Windows ChangeTime-unavailable fallback: when ChangeTime is None on Windows
    #    (e.g. non-NTFS volume), freeze_inputs falls back to 3 passes and still succeeds.
    def _unavailable_win_sig(src: Path, native: Callable[[Path], str]) -> tuple[int, int, int, int, int, int | None]:
        st = Path(native(src)).lstat()
        return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev, None)

    hash_passes = 0
    hashed_payload_bytes = 0
    monkeypatch.setattr(snapshot_mod, "_file_sig", _unavailable_win_sig)
    monkeypatch.setattr(snapshot_mod, "_IS_WINDOWS", True)
    dest_fallback = tmp_path / "frozen-fallback"
    frozen_fallback = engine.freeze_inputs(plugin, dest_fallback, closed_wheel_source=True)
    assert frozen_fallback.closed_wheel_source is True
    assert hash_passes == 3
    assert real_file_sig is not None


def test_enforcer2_closed_wheel_freeze_retains_dist_and_build_and_detects_mid_freeze_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _load_installer_engine(monkeypatch)
    plugin = tmp_path / "source" / "demo-plugin"
    (plugin / "src" / "demo_plugin" / "__pycache__").mkdir(parents=True)
    (plugin / ".pytest_cache").mkdir(parents=True)
    (plugin / "dist").mkdir(parents=True)
    (plugin / "build").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "demo-plugin"\nversion = "1.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    (plugin / "src" / "demo_plugin" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (plugin / "src" / "demo_plugin" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"pyc")
    (plugin / ".pytest_cache" / "state").write_text("cache\n", encoding="utf-8")
    (plugin / "dist" / "legacy.whl").write_bytes(b"whl-bytes")
    (plugin / "build" / "artifact.bin").write_bytes(b"build-bytes")

    class _InlineExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _InlineExecutor:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
            fut: Future[Any] = Future()
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                fut.set_exception(exc)
            return fut

    def _serial_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        return results

    fingerprint_mod = engine.runtime._runtime_component("versioned_runtime_fingerprint")
    monkeypatch.setattr(fingerprint_mod, "ThreadPoolExecutor", _InlineExecutor)
    monkeypatch.setattr(engine, "_bounded_content_map", _serial_map)

    dest = tmp_path / "frozen-ok"
    frozen = engine.freeze_inputs(plugin, dest, closed_wheel_source=True)
    assert (frozen.plugin / "dist" / "legacy.whl").read_bytes() == b"whl-bytes"
    assert (frozen.plugin / "build" / "artifact.bin").read_bytes() == b"build-bytes"
    assert not (frozen.plugin / "src" / "demo_plugin" / "__pycache__").exists()
    assert not (frozen.plugin / ".pytest_cache").exists()

    # Mutating a source file mid-freeze must fail closed and remove the partial destination.
    target_src = plugin / "src" / "demo_plugin" / "__init__.py"
    mutated = {"done": False}

    def _mutating_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            if not mutated["done"]:
                mutated["done"] = True
                target_src.write_text("VALUE = 999999\n", encoding="utf-8")
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        return results

    monkeypatch.setattr(engine, "_bounded_content_map", _mutating_map)
    bad_dest = tmp_path / "frozen-mutated"
    with pytest.raises(RuntimeError, match="Runtime input content changed while freezing inputs"):
        engine.freeze_inputs(plugin, bad_dest, closed_wheel_source=True)
    assert not bad_dest.exists()


def test_enforcer2_closed_wheel_freeze_rejects_equal_length_dest_and_mtime_preserved_source_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    engine = _load_installer_engine(monkeypatch)
    plugin = tmp_path / "source" / "demo-plugin"
    (plugin / "src" / "demo_plugin").mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "demo-plugin"\nversion = "1.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    src_file = plugin / "src" / "demo_plugin" / "__init__.py"
    src_file.write_text("VALUE = 1\n", encoding="utf-8")

    class _InlineExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _InlineExecutor:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
            fut: Future[Any] = Future()
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                fut.set_exception(exc)
            return fut

    fingerprint_mod = engine.runtime._runtime_component("versioned_runtime_fingerprint")
    monkeypatch.setattr(fingerprint_mod, "ThreadPoolExecutor", _InlineExecutor)

    # 1. Equal-length destination rewrite (VALUE = 1 -> VALUE = 2) must fail closed.
    dest_corrupt = tmp_path / "frozen-dest-corrupt"

    def _corrupt_dest_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        frozen_target = dest_corrupt / "src" / "demo_plugin" / "__init__.py"
        frozen_target.write_text("VALUE = 2\n", encoding="utf-8")
        return results

    monkeypatch.setattr(engine, "_bounded_content_map", _corrupt_dest_map)
    with pytest.raises(RuntimeError, match="Runtime input content changed while freezing inputs"):
        engine.freeze_inputs(plugin, dest_corrupt, closed_wheel_source=True)
    assert not dest_corrupt.exists()

    # 2. Equal-length, mtime-preserving source rewrite must fail closed (even on Windows NTFS).
    dest_src_rewrite = tmp_path / "frozen-src-rewrite"
    orig_stat = src_file.lstat()

    def _mtime_preserving_source_rewrite_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        src_file.write_text("VALUE = 2\n", encoding="utf-8")
        os.utime(src_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        return results

    monkeypatch.setattr(engine, "_bounded_content_map", _mtime_preserving_source_rewrite_map)
    with pytest.raises(RuntimeError, match="Runtime input content changed while freezing inputs"):
        engine.freeze_inputs(plugin, dest_src_rewrite, closed_wheel_source=True)
    assert not dest_src_rewrite.exists()

    # 3. Both stat sweeps report on_progress and enforce hard deadlines on fake clocks.
    src_file.write_text("VALUE = 1\n", encoding="utf-8")
    snapshot_mod = sys.modules["installer_wheel_snapshot"]
    from installer_wheel_inputs import WheelDeadlineError

    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    progress_hits = 0

    def _bump_progress() -> None:
        nonlocal progress_hits
        progress_hits += 1

    def _serial_map(
        fn: Any, items: Any, *, on_result: Any = None, **_kwargs: Any,
    ) -> list[Any]:
        results: list[Any] = []
        for item in items:
            result = fn(item)
            if on_result is not None:
                on_result(result)
            results.append(result)
        return results

    monkeypatch.setattr(engine, "_bounded_content_map", _serial_map)
    dest_progress = tmp_path / "frozen-progress"
    engine.freeze_inputs(
        plugin, dest_progress, deadline=200.0, on_progress=_bump_progress, closed_wheel_source=True,
    )
    assert progress_hits >= 6

    # Expiring the deadline mid-initial-sweep must fail closed immediately with WheelDeadlineError.
    def _expiring_progress() -> None:
        clock[0] = 250.0

    dest_expired = tmp_path / "frozen-expired"
    with pytest.raises(WheelDeadlineError):
        snapshot_mod.snapshot_regular_file_sigs(
            (plugin / "pyproject.toml", src_file),
            native_path=engine._native_retained_path,
            check_time=lambda: engine._check_deadline(200.0),
            on_progress=_expiring_progress,
        )
    assert not dest_expired.exists()

    # 4. Retained-buffer equal-length corruption before copying (both in-memory and
    #    rolled-to-disk SpooledTemporaryFile) must fail closed against the independent
    #    source baseline fingerprint.
    import tempfile as _tempfile

    real_spool = _tempfile.SpooledTemporaryFile
    for rolled_to_disk in (False, True):
        class _CorruptingSpool:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                if rolled_to_disk:
                    kwargs["max_size"] = 1
                self._inner = real_spool(*args, **kwargs)

            def __enter__(self) -> _CorruptingSpool:
                self._inner.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self._inner.__exit__(*args)

            def tell(self) -> int:
                return int(self._inner.tell())

            def rollover(self) -> None:
                self._inner.rollover()

            def seek(self, pos: int) -> int:
                return int(self._inner.seek(pos))

            def write(self, data: bytes) -> int:
                tampered = data.replace(b"VALUE = 1", b"VALUE = 9")
                return int(self._inner.write(tampered))

            def read(self, size: int = -1) -> bytes:
                return bytes(self._inner.read(size))

        monkeypatch.setattr(engine.tempfile, "SpooledTemporaryFile", _CorruptingSpool)
        dest_buf = tmp_path / f"frozen-buf-corrupt-{rolled_to_disk}"
        with pytest.raises(RuntimeError, match="Runtime input content changed while freezing inputs"):
            engine.freeze_inputs(plugin, dest_buf, closed_wheel_source=True)
        assert not dest_buf.exists()


# ── Enforcer 3: Preflight subprocess-hop & -B cold-spawn accounting gate ────


def _load_update_runtime_plan(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load ``update_runtime_plan.py`` under a synthetic package (no heavy plugin deps)."""
    monkeypatch.syspath_prepend(str(REPO / "libs" / "agent-procutil" / "src"))
    pkg_name = "_enforcer_agent_worktrees"
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(REPO / "plugins" / "agent-worktrees" / "src" / "agent_worktrees")]
    monkeypatch.setitem(sys.modules, pkg_name, pkg)

    reconcile_mod = ModuleType(f"{pkg_name}.reconcile")
    excluded_mod = ModuleType(f"{pkg_name}.excluded_runtime_units")
    setattr(excluded_mod, "ExcludedUnitAssessment", object)
    setattr(excluded_mod, "plan_excluded_runtime_step", lambda *a, **kw: None)
    gate_mod = ModuleType(f"{pkg_name}.update_gate")

    class _MachineDetectionError(RuntimeError):
        pass

    setattr(gate_mod, "MachineDetectionError", _MachineDetectionError)
    app_mod = ModuleType(f"{pkg_name}.update_runtime_application")
    setattr(app_mod, "plan_step", lambda *a, **kw: None)

    for sub_name, sub_mod in (
        ("reconcile", reconcile_mod),
        ("excluded_runtime_units", excluded_mod),
        ("update_gate", gate_mod),
        ("update_runtime_application", app_mod),
    ):
        monkeypatch.setitem(sys.modules, f"{pkg_name}.{sub_name}", sub_mod)
        setattr(pkg, sub_name, sub_mod)

    path = REPO / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "update_runtime_plan.py"
    spec = cast(
        ModuleSpec,
        importlib.util.spec_from_file_location(f"{pkg_name}.update_runtime_plan", path),
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    cast(Loader, spec.loader).exec_module(module)
    return module


def test_enforcer3_prepared_current_app_uses_zero_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _load_update_runtime_plan(monkeypatch)

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during current-app check: {args!r}")

    monkeypatch.setattr(plan.subprocess, "run", _forbid_spawn)
    monkeypatch.setattr(plan, "_deployed_version", lambda _step: "1.2.3")

    fake_source = SimpleNamespace(application=object(), payload=tmp_path)
    step = plan.RuntimeUpdateStep(
        name="agent-bridge",
        phase="runtime_reconcile",
        payload=tmp_path,
        runtime_root=tmp_path / "runtime",
        target_version="1.2.3",
        source=cast(Any, fake_source),
    )
    assert plan._runtime_footprint_current(step) is True


def test_enforcer3_live_preflight_spawns_and_no_bytecode_within_budget() -> None:
    preflight = bloat._audit_preflight(REPO)
    spawns = preflight["subprocess_call_sites"]
    no_b = preflight["no_bytecode_flag_sites"]
    assert spawns <= _budget_ceiling("preflight", "subprocess_call_sites")
    assert no_b <= _budget_ceiling("preflight", "no_bytecode_flag_sites")


# ── Enforcer 4: update-phase-timings/v1 parser & wall-time/silence gate ─────


def test_enforcer4_healthy_full_suite_log_passes_5min_and_liveness_gates(tmp_path: Path) -> None:
    log_text = "\n".join([
        "[08:00:00.000Z] update/manager starting [elapsed 0.0s]",
        "[08:00:12.500Z] update/engine/runtime_preflight starting [elapsed 0.0s]",
        "[08:00:16.000Z] update/engine/runtime_preflight done [duration 3.5s]",
        "[08:00:35.000Z] update/engine/engine_runtime/agent-worktrees done OK [duration 19.0s]",
        "[08:00:55.000Z] update/engine/module_update/agent-bridge done OK [duration 20.0s]",
        "[08:01:15.000Z] update/engine/runtime_reconcile/agent-dispatch done OK [duration 20.0s]",
        "[08:01:35.000Z] update/engine/runtime_reconcile/agent-index done OK [duration 20.0s]",
        "[08:01:55.000Z] update/engine/runtime_reconcile/agent-logger done OK [duration 20.0s]",
        "[08:02:10.000Z] update/engine/runtime_reconcile done [duration 114.0s]",
        "[08:02:15.000Z] update/engine/binstubs done [duration 5.0s]",
        "[08:02:15.100Z] update/manager done exit 0 [duration 120.0s]",
        "[08:02:15.200Z] update/manager done exit 0 [duration 135.2s]",
    ])
    ledger = timings.parse_log_text(log_text)
    assert ledger["schema"] == bloat.TIMINGS_SCHEMA
    assert ledger["update_kind"] == "full_suite"
    assert ledger["total_s"] == pytest.approx(135.2, abs=0.01)
    assert ledger["phases"]["manager"] == pytest.approx(135.2, abs=0.01)
    assert "agent-bridge" in ledger["changed_apps"]
    assert ledger["max_log_silence_s"] == pytest.approx(20.0, abs=0.01)
    assert ledger["missing_diagnostics"] is False
    assert len(ledger["changed_apps"]) == 5

    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    assert bloat.check_timings_ledger(ledger, cfg) == []

    log_path = tmp_path / "healthy.log"
    out_path = tmp_path / "timings.json"
    log_path.write_text(log_text, encoding="utf-8")
    rc = timings.main([
        str(log_path),
        "--output", str(out_path),
        "--baseline", str(REPO / "tools" / "installer-performance-budget.json"),
        "--enforce",
    ])
    assert rc == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["total_s"] == pytest.approx(135.2, abs=0.01)


def test_enforcer4_long_silence_midnight_rollover_and_missing_diagnostics_fail_gate(
    tmp_path: Path,
) -> None:
    # Reproduces the 0a19701a failure shape: 75-minute silent footprint gap,
    # UTC midnight rollover, and timeout with missing_diagnostics.
    log_text = "\n".join([
        "[23:00:00.000Z] update/manager starting [elapsed 0.0s]",
        "[00:15:13.000Z] update/manager updated 0.21.0 -> 0.21.1 [elapsed 4513.0s]",
        "[00:20:28.500Z] update/engine/runtime_preflight done [duration 315.5s]",
        "[00:33:10.000Z] update/engine/engine_runtime/agent-worktrees failed timed out (129.109s) [duration 761.5s]",
    ])
    result_path = tmp_path / "0a19701a.result.json"
    result_path.write_text(
        json.dumps({"duration_s": 6472.9, "missing_diagnostics": True}),
        encoding="utf-8",
    )
    log_path = tmp_path / "0a19701a.log"
    log_path.write_text(log_text, encoding="utf-8")

    ledger = timings.parse_log_file(log_path, result_path=result_path)
    assert ledger["update_kind"] == "full_suite"
    assert ledger["total_s"] == pytest.approx(6472.9, abs=0.01)
    assert ledger["max_log_silence_s"] == pytest.approx(4513.0, abs=0.01)
    assert ledger["missing_diagnostics"] is True
    assert ledger["failed_apps"] == ["agent-worktrees"]
    assert ledger["max_log_silence_window"]["from"] == "23:00:00.000Z"

    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    errors = bloat.check_timings_ledger(ledger, cfg)
    assert any("total_s=6472.90s exceeds full_suite ceiling 300s" in e for e in errors)
    assert any("max_log_silence_s=4513.00s exceeds ceiling 30s" in e for e in errors)
    assert any("missing_diagnostics to be exactly false" in e for e in errors)
    assert timings.main([
        str(log_path), "--result", str(result_path), "--enforce",
    ]) == 1


def test_enforcer4_incremental_and_noop_classification_and_ceilings() -> None:
    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    inc_log = "\n".join([
        "[09:00:00.000Z] update/engine starting [elapsed 0.0s]",
        "[09:00:18.000Z] update/engine/runtime_reconcile/agent-bridge done OK [duration 18.0s]",
        "[09:00:22.000Z] update/engine/runtime_reconcile/agent-vault skipped SKIPPED (current) [duration 4.0s]",
        "[09:00:40.000Z] update/engine/runtime_reconcile/agent-mcp done OK [duration 18.0s]",
    ])
    inc = timings.parse_log_text(inc_log)
    assert inc["update_kind"] == "incremental"
    assert inc["changed_apps"] == ["agent-bridge", "agent-mcp"]
    assert inc["skipped_apps"] == ["agent-vault"]
    assert bloat.check_timings_ledger(inc, cfg) == []

    noop_log = "\n".join([
        "[09:10:00.000Z] update/manager starting [elapsed 0.0s]",
        "[09:10:02.000Z] update/manager/manager_self_update already current (0.21.2-dev1) [elapsed 0.0s]",
        "[09:10:02.001Z] update/manager/manager_self_update current [duration 0.0s]",
        "[09:10:05.000Z] update/engine/module_update agent-bridge (SKIPPED (current)) [elapsed 1.0s]",
        "[09:10:08.000Z] update/engine/runtime_reconcile done [duration 3.0s]",
        "[09:10:09.000Z] update/engine done exit 0 [duration 7.0s]",
    ])
    noop = timings.parse_log_text(noop_log)
    assert noop["update_kind"] == "noop"
    assert noop["skipped_apps"] == ["agent-bridge"]
    assert bloat.check_timings_ledger(noop, cfg) == []

    # Producer-shaped no-op where update_runtime suppresses per-app skipped lines
    # must still classify as noop (15 s ceiling), not full_suite (300 s ceiling).
    silent_noop = "\n".join([
        "[09:20:00.000Z] update/manager/manager_self_update current [duration 0.0s]",
        "[09:20:20.000Z] update/engine/runtime_reconcile done [duration 20.0s]",
    ])
    silent_ledger = timings.parse_log_text(silent_noop)
    assert silent_ledger["update_kind"] == "noop"
    assert any("exceeds noop ceiling 15s" in e for e in bloat.check_timings_ledger(silent_ledger, cfg))


def test_enforcer4_rejects_empty_and_ambiguous_logs_and_clears_retried_failures(
    tmp_path: Path,
) -> None:
    # Empty or non-timestamped logs must be rejected rather than passing at 0 s.
    for bad_text in ("", "no timestamps here\njust plain output\n"):
        with pytest.raises(ValueError, match="no timestamped records"):
            timings.parse_log_text(bad_text)
        bad_path = tmp_path / "empty.log"
        bad_path.write_text(bad_text, encoding="utf-8")
        assert timings.main([str(bad_path), "--enforce"]) == 1

    # Ambiguous timestamped log with no app/completion records requires explicit kind.
    ambiguous = "[10:00:00.000Z] update/manager starting [elapsed 0.0s]\n[10:00:05.000Z] heartbeat\n"
    with pytest.raises(ValueError, match="cannot infer update_kind"):
        timings.parse_log_text(ambiguous)
    explicit = timings.parse_log_text(ambiguous, update_kind="full_suite")
    assert explicit["update_kind"] == "full_suite"

    # Delayed/buffered child timestamps (out-of-order by a few seconds) must NOT
    # trigger a false 86,400 s midnight rollover or fail timing budgets.
    delayed_log = "\n".join([
        "[08:00:00.000Z] update/engine starting [elapsed 0.0s]",
        "[08:00:10.000Z] update/engine/runtime_reconcile/agent-bridge done OK [duration 10.0s]",
        "[08:00:08.000Z] update/engine/runtime_reconcile/agent-bridge delayed child line",
        "[08:00:14.000Z] update/engine done exit 0 [duration 14.0s]",
    ])
    delayed = timings.parse_log_text(delayed_log)
    assert delayed["total_s"] == pytest.approx(14.0, abs=0.01)
    assert delayed["max_log_silence_s"] == pytest.approx(10.0, abs=0.01)
    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    assert bloat.check_timings_ledger(delayed, cfg) == []

    # Retried app that succeeds clears prior failure from failed_apps (no double count).
    retry_log = "\n".join([
        "[10:10:00.000Z] update/engine/module_update/agent-bridge starting [elapsed 0.0s]",
        "[10:10:10.000Z] update/engine/module_update/agent-bridge failed installer exited 1 [duration 10.0s]",
        "[10:10:11.000Z] update/engine/module_update/agent-bridge starting [elapsed 0.0s]",
        "[10:10:20.000Z] update/engine/module_update/agent-bridge done OK [duration 9.0s]",
    ])
    retried = timings.parse_log_text(retry_log)
    assert retried["changed_apps"] == ["agent-bridge"]
    assert retried["failed_apps"] == []
    assert retried["update_kind"] == "incremental"


def test_enforcer4_diagnostics_completeness_is_attempt_scoped_and_respects_result() -> None:
    # 1. Reservation-only UNATTRIBUTED announcement must NOT mask a timeout.
    reservation_only = "\n".join([
        "[11:00:00.000Z] update/engine/engine_runtime/agent-worktrees starting [elapsed 0.0s]",
        "Installer diagnostics (UNATTRIBUTED): /tmp/installer-diagnostics/abc123",
        "[11:00:25.000Z] update/engine/engine_runtime/agent-worktrees failed timed out [duration 25.0s]",
    ])
    assert timings.parse_log_text(reservation_only)["missing_diagnostics"] is True

    # 2. Mixed-app: App A writes complete diagnostics, App B times out without them.
    mixed_app = "\n".join([
        "[11:10:00.000Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "installer diagnostics captured",
        "[11:10:05.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 5.0s]",
        "[11:10:06.000Z] update/engine/runtime_reconcile/agent-vault starting [elapsed 0.0s]",
        "[11:10:15.000Z] update/engine/runtime_reconcile/agent-vault failed timed out [duration 9.0s]",
    ])
    assert timings.parse_log_text(mixed_app)["missing_diagnostics"] is True

    # 3. Explicitly complete result satisfies completeness even without a log path.
    timeout_only = "\n".join([
        "[11:20:00.000Z] update/engine/runtime_reconcile/agent-vault starting [elapsed 0.0s]",
        "[11:20:10.000Z] update/engine/runtime_reconcile/agent-vault failed timed out [duration 10.0s]",
    ])
    assert timings.parse_log_text(
        timeout_only, result={"missing_diagnostics": False},
    )["missing_diagnostics"] is False

    # 4. Explicit missing marker in log cannot be overridden by result=False.
    explicit_missing = timeout_only + "\nWARNING: Installer diagnostics unavailable; continuing with missing diagnostics.\n"
    assert timings.parse_log_text(
        explicit_missing, result={"missing_diagnostics": False},
    )["missing_diagnostics"] is True

    # 5. Terminal timeout line uses matched app identity (does not leak __global__),
    #    and retry attempt #2 cannot reuse attempt #1's completed diagnostics.
    single_complete = "\n".join([
        "[11:30:00.000Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "installer diagnostics captured",
        "[11:30:05.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 5.0s]",
    ])
    assert timings.parse_log_text(single_complete)["missing_diagnostics"] is False

    retry_missing = "\n".join([
        "[11:30:00.000Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "installer diagnostics captured",
        "[11:30:05.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 5.0s]",
        "[11:30:06.000Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "[11:30:12.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 6.0s]",
    ])
    assert timings.parse_log_text(retry_missing)["missing_diagnostics"] is True


# ── Enforcer 5: Deadline-isolation & diagnostics-completeness contract ──────


def test_enforcer5_child_forwards_diagnostics_path_and_propagates_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _load_installer_engine(monkeypatch)
    plugin = tmp_path / "plugin"
    (plugin / "scripts").mkdir(parents=True)
    diag_script = plugin / "scripts" / "installer_diagnostics.py"
    diag_script.write_text("# fixture\n", encoding="utf-8")

    @contextmanager
    def _fake_procutil(*_args: Any, **_kwargs: Any) -> Iterator[object]:
        yield object()

    captured: list[dict[str, Any]] = []

    def _timeout_run_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append({"argv": argv, **kwargs})
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="partial stdout")

    monkeypatch.setattr(engine, "retained_procutil", _fake_procutil)
    monkeypatch.setattr(engine, "run_owned", _timeout_run_owned)

    inputs = engine.FrozenInputs(
        plugin=plugin,
        packages=(plugin,),
        payload_hash="0" * 64,
        diagnostics=True,
    )
    with pytest.raises(subprocess.TimeoutExpired):
        engine._child(
            [str(tmp_path / "python.exe"), "-c", "pass"],
            inputs=inputs,
            descriptor=None,
            timeout=180.0,
            cwd=tmp_path,
        )
    assert len(captured) == 1
    assert captured[0]["diagnostics_path"] == diag_script
    assert captured[0]["timeout"] == pytest.approx(180.0, abs=0.01)


def test_enforcer5_wheel_deadline_isolation_ratchet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _load_installer_engine(monkeypatch)
    plugin = tmp_path / "plugin"
    plugin.mkdir(parents=True)

    @contextmanager
    def _fake_procutil(*_args: Any, **_kwargs: Any) -> Iterator[object]:
        yield object()

    observed: list[dict[str, float]] = []

    def _ok_run_owned(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        now = time.monotonic()
        effective = float(kwargs["timeout"])
        forwarded_deadline = kwargs.get("deadline")
        if forwarded_deadline is not None:
            effective = min(effective, float(forwarded_deadline) - now)
        observed.append({
            "timeout": float(kwargs["timeout"]),
            "deadline": float(forwarded_deadline) if forwarded_deadline is not None else -1.0,
            "effective": effective,
        })
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(engine, "retained_procutil", _fake_procutil)
    monkeypatch.setattr(engine, "run_owned", _ok_run_owned)

    # 1. Construction-phase children (default isolate_wheel_deadline=False) still honor
    #    wheel_inputs.deadline so closed-wheel acquisition/staging stays bounded.
    tight_wheel_inputs = cast(Any, SimpleNamespace(deadline=time.monotonic() + 40.0))
    inputs = engine.FrozenInputs(
        plugin=plugin,
        packages=(plugin,),
        payload_hash="0" * 64,
        wheel_inputs=tight_wheel_inputs,
        diagnostics=True,
    )
    engine._child(
        [str(tmp_path / "python.exe"), "-c", "pass"],
        inputs=inputs,
        descriptor=None,
        timeout=180.0,
        cwd=tmp_path,
    )
    assert 30.0 <= observed[-1]["effective"] <= 41.0

    # 2. Post-staging activation/startup callbacks (isolate_wheel_deadline=True) must
    #    never be starved by a consumed wheel_inputs.deadline (0a19701a's 129.109 s kill).
    engine._child(
        [str(tmp_path / "python.exe"), "-c", "pass"],
        inputs=inputs,
        descriptor=None,
        timeout=180.0,
        cwd=tmp_path,
        allow_breakaway=True,
        isolate_wheel_deadline=True,
    )
    clamps_ceiling = _budget_ceiling("deadline", "wheel_deadline_clamps_child_timeout")
    assert clamps_ceiling == 0
    assert observed[-1]["timeout"] == pytest.approx(180.0, abs=0.01)
    assert observed[-1]["effective"] >= 179.0, (
        f"isolated callback timeout was starved by prior wheel_inputs.deadline "
        f"(got {observed[-1]['effective']:.2f}s, expected full 180s)"
    )

    # 3. When wheel_inputs.deadline already exceeds now + timeout (e.g. retention_deadline
    #    with construction headroom), isolate_wheel_deadline preserves the larger deadline.
    roomy_deadline = time.monotonic() + 3000.0
    roomy_inputs = engine.FrozenInputs(
        plugin=plugin,
        packages=(plugin,),
        payload_hash="0" * 64,
        wheel_inputs=cast(Any, SimpleNamespace(deadline=roomy_deadline)),
        diagnostics=True,
    )
    engine._child(
        [str(tmp_path / "python.exe"), "-c", "pass"],
        inputs=roomy_inputs,
        descriptor=None,
        timeout=180.0,
        cwd=tmp_path,
        allow_breakaway=True,
        isolate_wheel_deadline=True,
    )
    assert observed[-1]["timeout"] == pytest.approx(180.0, abs=0.01)
    assert observed[-1]["deadline"] == pytest.approx(roomy_deadline, abs=0.01)


def test_enforcer5_install_application_isolates_callback_deadline_and_forwards_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    _load_installer_engine(monkeypatch)
    monkeypatch.syspath_prepend(str(REPO / "libs" / "installer-engine"))
    monkeypatch.syspath_prepend(str(REPO / "libs" / "versioned-runtime"))
    import install_source as source
    import installer_wheel_inputs as wheel_inputs_mod
    import installer_wheel_snapshot as snapshot_mod

    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])

    snapshot_dir = tmp_path / "snapshot"
    payload = snapshot_dir / "plugin"
    (payload / "scripts").mkdir(parents=True)
    (payload / "scripts" / "installer_diagnostics.py").write_text("# fixture\n", encoding="utf-8")
    application = snapshot_dir / "application"
    application.mkdir(parents=True)
    declaration = {
        "name": "demo-app",
        "construction": {"fixture": True},
        "module": "demo_app",
        "commands": ["demo-app"],
        "root_environment": "DEMO_APP_HOME",
        "default_directory": "demo-app",
        "setup": ["--setup"],
        "start": ["--start"],
    }
    (application / "application.json").write_text(json.dumps(declaration), encoding="utf-8")
    root = tmp_path / "runtime"
    version = "1.0.profile.fixture"
    slot = root / "versions" / version
    slot.mkdir(parents=True)
    (slot / "application.json").write_text(json.dumps(declaration), encoding="utf-8")

    # Build a real WheelSnapshot + WheelInstallInputs over an ordinary fixture wheel file
    # so both post-callback inputs.verify() and enclosing snapshot.verify() execute for real.
    wheel_file = tmp_path / "demo_app-1.0.0-py3-none-any.whl"
    wheel_bytes = b"PK\x05\x06" + b"\x00" * 18
    wheel_file.write_bytes(wheel_bytes)
    wheel_digest = "sha256:" + hashlib.sha256(wheel_bytes).hexdigest()
    binding_json = json.dumps(
        {"wheels": [{"name": "demo-app", "version": "1.0.0", "filename": wheel_file.name, "sha256": wheel_digest}]},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    )

    selected = SimpleNamespace(
        payload=payload,
        identity=SimpleNamespace(package_version="1.0"),
        project={"application": "application"},
        closed_wheel_source=False,
    )
    payload_hash = "a" * 64
    selection: dict[str, Any] = {
        "runtime_version": version,
        "payload_hash": payload_hash,
        "extras": [],
        "local_packages": ["demo-app"],
        "identity": {"fixture": True},
    }
    recorded: dict[str, Any] = {}
    held_snapshot: list[Any] = []

    @contextmanager
    def _fake_project_inputs(
        *_args: Any, retention_deadline: float | None = None, **_kwargs: Any,
    ) -> Iterator[tuple[Any, Any]]:
        recorded["retention_deadline"] = retention_deadline
        acq_deadline = clock[0] + 600.0
        retained_dir = tmp_path / "retained-wheels"
        retained_dir.mkdir(exist_ok=True)
        with snapshot_mod.open_wheel_snapshot(
            retained_dir,
            {wheel_file.name: wheel_file},
            {wheel_file.name: wheel_digest},
            max_wheels=8,
            max_archive_bytes=1 << 20,
            max_total_bytes=1 << 20,
            max_snapshot_bytes=1 << 20,
            deadline=acq_deadline,
            retention_deadline=retention_deadline,
        ) as snap:
            held_snapshot.append(snap)
            real_inputs = snapshot_mod.WheelInstallInputs(
                snap,
                binding_json,
                (("demo-app", "1.0.0", wheel_file.name, wheel_digest),),
            )
            yield selected, real_inputs
            real_inputs.verify()

    @contextmanager
    def _fake_candidate(_home: Path, _ver: str, **options: Any) -> Iterator[Any]:
        recorded["candidate_diagnostics"] = options.get("diagnostics")
        # Simulate slow staging consuming retention_deadline down to only 40 s left.
        original_deadline = float(recorded["retention_deadline"])
        clock[0] = original_deadline - 40.0
        yield SimpleNamespace(
            slot=slot,
            payload_hash=payload_hash,
            frozen_plugin=payload,
            descriptor=7,
            reused=False,
        )

    def _fake_child(_argv: list[str], **options: Any) -> None:
        recorded["child_options"] = options
        recorded["deadline_before_callback"] = options["inputs"].wheel_inputs.deadline
        # Simulate a 100 s callback (within its 180 s allowance, but 60 s PAST the
        # original retention_deadline): post-callback inputs.verify() and enclosing
        # open_wheel_snapshot() exit must succeed cleanly.
        clock[0] += 100.0
        (slot / "install-success.json").write_text(
            json.dumps({"state": "installed", "version": version}),
            encoding="utf-8",
        )

    monkeypatch.setattr(source, "project_inputs", _fake_project_inputs)
    monkeypatch.setattr(source, "select_project", lambda *_: selected)
    monkeypatch.setattr(source, "native_selection", lambda *_: selection)
    monkeypatch.setattr(source, "application_inputs", lambda *_: declaration["construction"])
    monkeypatch.setattr(source.sources, "read_source_identity", lambda *_a, **_kw: selected.identity)
    monkeypatch.setattr(source.engine, "numbered_candidate", _fake_candidate)
    monkeypatch.setattr(source.engine, "_package_roots", lambda *_: ())
    monkeypatch.setattr(source.engine, "_child", _fake_child)

    result = source.install_application(
        snapshot_dir, "demo-app", payload, root,
        uv=tmp_path / "uv", base_python=Path(sys.executable),
        health_module="demo_app", expected_version=version,
        expected_hash=payload_hash,
    )
    assert result == {"state": "installed", "slot": str(slot)}
    original_deadline = float(recorded["retention_deadline"])
    assert original_deadline == pytest.approx(100.0 + 1200.0 + 180.0, abs=0.01)
    assert clock[0] == pytest.approx(original_deadline + 60.0, abs=0.01)
    assert recorded["deadline_before_callback"] >= original_deadline + 180.0
    assert recorded["candidate_diagnostics"] is True
    child_opts = recorded["child_options"]
    assert child_opts["isolate_wheel_deadline"] is True
    assert child_opts["allow_breakaway"] is True
    assert child_opts["timeout"] == 180
    assert child_opts["inputs"].diagnostics is True

    # Already-expired snapshots must still fail closed and refuse extension.
    clock[0] = float(recorded["deadline_before_callback"]) + 1.0
    with pytest.raises(wheel_inputs_mod.WheelDeadlineError):
        held_snapshot[0].extend_retention(clock[0] + 600.0)

    # Work-count regression: no-op extend_retention skips wheel re-hashing (0 digests)
    # while an actual extension verifies custody exactly once (1 digest, not 2).
    digest_calls = 0
    real_digest = snapshot_mod._digest

    def _counting_digest(*args: Any, **kwargs: Any) -> Any:
        nonlocal digest_calls
        digest_calls += 1
        return real_digest(*args, **kwargs)

    clock[0] = 500.0
    retained_dir2 = tmp_path / "retained-wheels-work-count"
    retained_dir2.mkdir()
    with snapshot_mod.open_wheel_snapshot(
        retained_dir2,
        {wheel_file.name: wheel_file},
        {wheel_file.name: wheel_digest},
        max_wheels=8,
        max_archive_bytes=1 << 20,
        max_total_bytes=1 << 20,
        max_snapshot_bytes=1 << 20,
        deadline=1100.0,
        retention_deadline=2000.0,
    ) as snap2:
        inputs2 = snapshot_mod.WheelInstallInputs(
            snap2,
            binding_json,
            (("demo-app", "1.0.0", wheel_file.name, wheel_digest),),
        )
        monkeypatch.setattr(snapshot_mod, "_digest", _counting_digest)
        # No-op extension (requested <= current 2000.0): 0 wheel digests.
        assert inputs2.extend_retention(1800.0) == 2000.0
        assert digest_calls == 0
        # Non-finite deadline still rejected even if no-op.
        with pytest.raises(wheel_inputs_mod.WheelError):
            inputs2.extend_retention(float("nan"))
        # Real extension (requested > current 2000.0): exactly 1 custody digest, not 2.
        assert inputs2.extend_retention(2500.0) == 2500.0
        assert digest_calls == 1
        # Expired snapshot still fails closed even on a no-op deadline <= current.
        clock[0] = 2501.0
        with pytest.raises(wheel_inputs_mod.WheelDeadlineError):
            inputs2.extend_retention(2000.0)
        clock[0] = 2400.0  # allow context exit verify() to pass cleanly


def test_enforcer5_progress_heartbeats_keep_log_silence_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import io

    monkeypatch.syspath_prepend(str(REPO / "libs" / "update-telemetry" / "src"))
    monkeypatch.syspath_prepend(str(REPO / "libs" / "agent-procutil" / "src"))
    from update_telemetry.human import HumanOperation

    # Deterministic virtual-clock Event/Thread pair (no real OS threads or sleeps,
    # keeping this test UnitRun-eligible while validating real default 15 s cadence
    # over a simulated > 30 s operation through the real production entrypoints).
    base_utc = datetime(2026, 12, 29, 8, 0, 0, tzinfo=timezone.utc)
    clock = [0.0]

    def _wall() -> datetime:
        return base_utc + timedelta(seconds=clock[0])

    def _mono() -> float:
        return clock[0]

    active_beats: list[tuple[Callable[[], None], _VirtualEvent]] = []

    class _VirtualEvent:
        def __init__(self) -> None:
            self.stopped = False
            self.intervals: list[float] = []
            self.remaining_beats = 0

        def wait(self, timeout: float | None = None) -> bool:
            if self.stopped:
                return True
            assert timeout is not None and timeout > 0
            self.intervals.append(timeout)
            if self.remaining_beats <= 0:
                return True
            self.remaining_beats -= 1
            clock[0] += timeout
            return False

        def set(self) -> None:
            self.stopped = True

    class _VirtualThread:
        def __init__(self, *, target: Callable[[], None], **_kwargs: Any) -> None:
            self._target = target
            self.started = False
            self.joined = False

        def start(self) -> None:
            self.started = True
            active_beats.append((self._target, last_event[0]))

        def join(self, timeout: float | None = None) -> None:
            self.joined = True

    last_event: list[_VirtualEvent] = []

    def _make_event() -> _VirtualEvent:
        ev = _VirtualEvent()
        last_event[:] = [ev]
        return ev

    fake_threading = SimpleNamespace(Event=_make_event, Thread=_VirtualThread)

    def _simulate_silent_work(duration_s: float) -> None:
        assert active_beats, "production entrypoint did not start a heartbeat"
        target, ev = active_beats.pop()
        # Drive beats at the production helper's actual default interval until duration_s.
        start_t = clock[0]
        # Peek default interval by letting the loop run exact ticks covering duration_s.
        ev.remaining_beats = 3
        target()
        assert ev.intervals, "heartbeat loop did not wait on its default interval"
        elapsed = clock[0] - start_t
        if elapsed < duration_s:
            clock[0] = start_t + duration_s

    # 1. Exercise production runtime_source_prepare.prepare_footprint() with default cadence.
    prep_path = REPO / "worktree-manager" / "src" / "worktree_manager" / "runtime_source_prepare.py"
    wm_pkg = ModuleType("_enforcer_wm")
    wm_pkg.__path__ = [str(prep_path.parent)]
    monkeypatch.setitem(sys.modules, "_enforcer_wm", wm_pkg)
    for sub in ("promoted_footprint", "runtime_application_inputs", "engine_environment", "application_footprints"):
        stub = ModuleType(f"_enforcer_wm.{sub}")
        if sub == "runtime_application_inputs":
            setattr(stub, "prepare_application_inputs", lambda *a, **kw: None)
        elif sub == "engine_environment":
            setattr(stub, "_engine_environment", lambda env=None: dict(env or {}))
        elif sub == "application_footprints":
            setattr(stub, "install_footprint", lambda: "legacy")
        monkeypatch.setitem(sys.modules, f"_enforcer_wm.{sub}", stub)
        setattr(wm_pkg, sub, stub)
    prep_spec = cast(ModuleSpec, importlib.util.spec_from_file_location("_enforcer_wm.runtime_source_prepare", prep_path))
    prep_mod = importlib.util.module_from_spec(prep_spec)
    monkeypatch.setitem(sys.modules, prep_spec.name, prep_mod)
    cast(Loader, prep_spec.loader).exec_module(prep_mod)
    monkeypatch.setattr(prep_mod, "threading", fake_threading)
    monkeypatch.setattr(prep_mod.time, "monotonic", _mono)
    monkeypatch.setattr(prep_mod, "_ensure_private_parent", lambda *_a, **_kw: None)

    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    tool_file = tool_dir / "prepare_runtime_source.py"
    tool_file.write_text("# stub\n", encoding="utf-8")
    (tool_dir / "application_footprint.py").write_text("# stub\n", encoding="utf-8")
    prep_out = tmp_path / "prep-out"

    def _fake_prep_run_owned(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        _simulate_silent_work(50.0)
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"footprint": str(prep_out / "footprint")}), stderr="",
        )

    fake_engine = SimpleNamespace(
        _native_retained_path=lambda p: str(p),
        run_owned=_fake_prep_run_owned,
    )
    monkeypatch.setattr(prep_mod, "_runtime_installer", lambda: SimpleNamespace(engine=fake_engine))

    # 2. Exercise production update_installer_process._run_human_installer() with default cadence.
    inst_path = REPO / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "update_installer_process.py"
    aw_pkg = ModuleType("_enforcer_aw_hb")
    aw_pkg.__path__ = [str(inst_path.parent)]
    monkeypatch.setitem(sys.modules, "_enforcer_aw_hb", aw_pkg)
    output_stub = ModuleType("_enforcer_aw_hb.output")

    @contextmanager
    def _stub_human_op(label: str, *, enabled: bool = True) -> Iterator[Any]:
        if not enabled:
            yield None
            return
        with HumanOperation(label) as op:
            yield op

    @contextmanager
    def _stub_native_output() -> Iterator[None]:
        yield None

    from update_telemetry.human import current_operation as _current_op

    setattr(output_stub, "human_operation", _stub_human_op)
    setattr(output_stub, "current_operation", _current_op)
    setattr(output_stub, "native_output", _stub_native_output)
    monkeypatch.setitem(sys.modules, "_enforcer_aw_hb.output", output_stub)
    setattr(aw_pkg, "output", output_stub)

    for sub in ("installer_run", "installer_capabilities"):
        stub = ModuleType(f"_enforcer_aw_hb.{sub}")
        if sub == "installer_capabilities":
            setattr(stub, "HUMAN_UTF8_ENV", "HUMAN_UTF8")
            setattr(stub, "powershell_file_target", lambda *a, **kw: None)
            setattr(stub, "powershell_human_utf8_supported", lambda *a, **kw: False)
        elif sub == "installer_run":
            setattr(stub, "run_installer", lambda *a, **kw: None)
        monkeypatch.setitem(sys.modules, f"_enforcer_aw_hb.{sub}", stub)
        setattr(aw_pkg, sub, stub)

    inst_spec = cast(ModuleSpec, importlib.util.spec_from_file_location("_enforcer_aw_hb.update_installer_process", inst_path))
    inst_mod = importlib.util.module_from_spec(inst_spec)
    monkeypatch.setitem(sys.modules, inst_spec.name, inst_mod)
    cast(Loader, inst_spec.loader).exec_module(inst_mod)
    monkeypatch.setattr(inst_mod, "threading", fake_threading)

    def _fake_subprocess_run(argv: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        _simulate_silent_work(50.0)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(inst_mod.subprocess, "run", _fake_subprocess_run)

    buf = io.StringIO()
    resolved = SimpleNamespace(
        checkout=tmp_path,
        commit="a" * 40,
        main_head="b" * 40,
        selection=SimpleNamespace(branch="main", repo="ThomasMichon/copilot-extensions"),
    )
    with HumanOperation("update/manager", stream=buf, wall=_wall, monotonic=_mono) as mgr:
        fp = prep_mod.prepare_footprint(
            tool_file, resolved, prep_out, deadline=clock[0] + 600.0,
        )
        assert fp == prep_out / "footprint"
        mgr.complete("done", "exit 0")

    clock[0] += 1.0
    with HumanOperation("update/engine", stream=buf, wall=_wall, monotonic=_mono) as eng:
        with HumanOperation("runtime_reconcile"):
            res = inst_mod._run_human_installer(["python", "-c", "pass"], label="agent-bridge")
            assert res.returncode == 0
        eng.complete("done", "exit 0")

    log_text = buf.getvalue()
    assert "prepare-footprint starting" in log_text
    assert "prepare-footprint still working" in log_text
    assert "agent-bridge running still working" in log_text
    ledger = timings.parse_log_text(log_text, update_kind="full_suite")
    assert ledger["changed_apps"] == ["agent-bridge"]
    assert ledger["total_s"] >= 100.0
    assert ledger["max_log_silence_s"] <= 15.01
    cfg = bloat.load_config(REPO / "tools" / "installer-performance-budget.json")
    assert bloat.check_timings_ledger(ledger, cfg) == []


def test_enforcer4_interleaved_parallel_reconcile_attributes_diagnostics_per_app() -> None:
    # Parallel runtime_reconcile emits interleaved app lines:
    # agent-bridge starts, agent-dispatch starts, agent-bridge captures diagnostics
    # and times out cleanly, while agent-dispatch succeeds -> missing_diagnostics is False.
    ok_interleaved = "\n".join([
        "[08:00:00.000Z] update/engine/runtime_reconcile starting [elapsed 0.0s]",
        "[08:00:00.100Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "[08:00:00.200Z] update/engine/runtime_reconcile/agent-dispatch starting [elapsed 0.0s]",
        "[08:00:10.000Z] update/engine/runtime_reconcile/agent-bridge installer diagnostics captured [elapsed 9.9s]",
        "[08:00:11.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 10.9s]",
        "[08:00:12.000Z] update/engine/runtime_reconcile/agent-dispatch done OK [duration 11.8s]",
        "[08:00:12.100Z] update/engine/runtime_reconcile done [duration 12.1s]",
    ])
    ledger_ok = timings.parse_log_text(ok_interleaved)
    assert ledger_ok["changed_apps"] == ["agent-dispatch"]
    assert ledger_ok["failed_apps"] == ["agent-bridge"]
    assert ledger_ok["missing_diagnostics"] is False

    # Conversely, if agent-dispatch captures diagnostics but agent-bridge times out
    # WITHOUT diagnostics, missing_diagnostics must remain True (no cross-app masking).
    missing_interleaved = "\n".join([
        "[08:00:00.000Z] update/engine/runtime_reconcile starting [elapsed 0.0s]",
        "[08:00:00.100Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "[08:00:00.200Z] update/engine/runtime_reconcile/agent-dispatch starting [elapsed 0.0s]",
        "[08:00:10.000Z] update/engine/runtime_reconcile/agent-dispatch installer diagnostics captured [elapsed 9.8s]",
        "[08:00:11.000Z] update/engine/runtime_reconcile/agent-bridge failed timed out [duration 10.9s]",
        "[08:00:12.000Z] update/engine/runtime_reconcile/agent-dispatch failed timed out [duration 11.8s]",
    ])
    ledger_missing = timings.parse_log_text(missing_interleaved)
    assert ledger_missing["failed_apps"] == ["agent-bridge", "agent-dispatch"]
    assert ledger_missing["missing_diagnostics"] is True

    # Interleaved raw (unprefixed) diagnostics emitted while both A and B are active
    # are ambiguous and must NOT satisfy B's diagnostics completeness when B times out.
    ambiguous_raw = "\n".join([
        "[08:00:00.000Z] update/engine/runtime_reconcile starting [elapsed 0.0s]",
        "[08:00:00.100Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "[08:00:00.200Z] update/engine/runtime_reconcile/agent-dispatch starting [elapsed 0.0s]",
        "installer diagnostics captured",
        "[08:00:10.000Z] update/engine/runtime_reconcile/agent-bridge done OK [duration 9.9s]",
        "[08:00:12.000Z] update/engine/runtime_reconcile/agent-dispatch failed timed out [duration 11.8s]",
    ])
    ledger_ambiguous = timings.parse_log_text(ambiguous_raw)
    assert ledger_ambiguous["changed_apps"] == ["agent-bridge"]
    assert ledger_ambiguous["failed_apps"] == ["agent-dispatch"]
    assert ledger_ambiguous["missing_diagnostics"] is True

    # Producer-shaped [elapsed ...] progress lines with "done"/"failed" (e.g. from
    # HumanOperation translating legacy [OK]/[FAIL] installer lines) must NOT pop
    # agent-bridge out of active_app_attempts prematurely; otherwise raw diagnostics
    # emitted while both apps are still running would be misattributed to agent-dispatch.
    elapsed_progress_interleaved = "\n".join([
        "[08:00:00.000Z] update/engine/runtime_reconcile starting [elapsed 0.0s]",
        "[08:00:00.100Z] update/engine/runtime_reconcile/agent-bridge starting [elapsed 0.0s]",
        "[08:00:00.200Z] update/engine/runtime_reconcile/agent-dispatch starting [elapsed 0.0s]",
        "[08:00:05.000Z] update/engine/runtime_reconcile/agent-bridge done staged wheel [elapsed 4.9s]",
        "installer diagnostics captured",
        "[08:00:10.000Z] update/engine/runtime_reconcile/agent-bridge done OK [duration 9.9s]",
        "[08:00:12.000Z] update/engine/runtime_reconcile/agent-dispatch failed timed out [duration 11.8s]",
    ])
    ledger_elapsed = timings.parse_log_text(elapsed_progress_interleaved)
    assert ledger_elapsed["changed_apps"] == ["agent-bridge"]
    assert ledger_elapsed["failed_apps"] == ["agent-dispatch"]
    assert ledger_elapsed["missing_diagnostics"] is True

