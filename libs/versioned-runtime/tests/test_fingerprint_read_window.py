"""Explicit real-reader qualification, outside the actor-free unit packet."""
from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import sys
import threading
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import versioned_runtime_fingerprint as fingerprint


pytestmark = [
    pytest.mark.portfolio_tier("T3"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.timeout(30),
]


def _expected_digest(contents: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(contents):
        for field in (name.encode("utf-8"), b"file", contents[name]):
            digest.update(len(field).to_bytes(8, "big"))
            digest.update(field)
    return digest.hexdigest()


def _fingerprint(
    paths: Sequence[Path], *,
    label: Callable[[Path], str] = lambda path: path.name,
    file_hashes: MutableMapping[Path, str] | None = None,
    on_file: Callable[[Path, bytes], None] | None = None,
    on_progress: Callable[[], None] | None = None,
    io_path: Callable[[Path], Path] = lambda path: path,
    reported_path: Callable[[Path], Path] = lambda path: path,
) -> str:
    return fingerprint.fingerprint_entries(
        {path: "file" for path in paths}, label=label,
        root_label=lambda path: path.as_posix(), roots={path.parent for path in paths},
        normalize_link=lambda target: target, path_type=Path,
        file_hashes=file_hashes, on_file=on_file, on_progress=on_progress,
        io_path=io_path, reported_path=reported_path,
    )


class _GatedReads:
    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, *, fail_first: bool = False,
    ) -> None:
        self.paths = tuple(root / f"{index}.py" for index in range(6))
        self.contents = {path.name: path.name.encode("utf-8") + b"\0" for path in self.paths}
        for path in self.paths:
            path.write_bytes(self.contents[path.name])
        self.started = {path: threading.Event() for path in self.paths}
        self.release = {path: threading.Event() for path in self.paths[:4]}
        self.initial_started = threading.Event()
        self.completed: set[Path] = set()
        self.active = 0
        self.peak = 0
        lock = threading.Lock()
        original_read = Path.read_bytes

        def read(path: Path) -> bytes:
            if path not in self.started:
                return original_read(path)
            with lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.started[path].set()
                if all(self.started[entry].is_set() for entry in self.paths[:4]):
                    self.initial_started.set()
            try:
                gate = self.release.get(path)
                if gate is not None:
                    assert gate.wait(10), f"fixture did not release {path.name}"
                if fail_first and path == self.paths[0]:
                    raise OSError("fixture read refusal")
                return original_read(path)
            finally:
                with lock:
                    self.active -= 1
                    self.completed.add(path)

        monkeypatch.setattr(Path, "read_bytes", read)

    def release_all(self) -> None:
        for event in self.release.values():
            event.set()


def test_cached_labels_preserve_framing_serial_callbacks_and_fresh_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk = tmp_path / "physical"
    disk.mkdir()
    (disk / "a.py").write_bytes(b"a\0")
    (disk / "b.py").write_bytes(b"before callback")
    paths = (tmp_path / "declared" / "b.py", tmp_path / "declared" / "a.py")
    reported = tmp_path / "reported"
    owner = threading.get_ident()
    calls: dict[Path, int] = {}
    observations: list[tuple[Path, bytes]] = []
    readers: list[int] = []
    hashes: dict[Path, str] = {}
    mutate = True
    original_read = Path.read_bytes

    def read(path: Path) -> bytes:
        if path.parent == disk:
            readers.append(threading.get_ident())
        return original_read(path)

    def label(path: Path) -> str:
        calls[path] = calls.get(path, 0) + 1
        return path.name

    def observe(path: Path, data: bytes) -> None:
        assert threading.get_ident() == owner
        observations.append((path, data))
        if mutate and path.name == "a.py":
            (disk / "b.py").write_bytes(b"after callback")

    monkeypatch.setattr(Path, "read_bytes", read)
    actual = _fingerprint(
        paths, label=label, file_hashes=hashes, on_file=observe,
        io_path=lambda path: disk / path.name,
        reported_path=lambda path: reported / path.name,
    )
    expected = {"a.py": b"a\0", "b.py": b"after callback"}
    assert actual == _expected_digest(expected)
    assert calls == dict.fromkeys(paths, 1)
    assert observations == [(reported / name, expected[name]) for name in sorted(expected)]
    assert hashes == {
        reported / name: hashlib.sha256(data).hexdigest() for name, data in expected.items()
    }
    assert readers == [owner, owner]

    mutate = False
    calls.clear()
    observations.clear()
    hashes.clear()
    (disk / "b.py").write_bytes(b"fresh content")
    fresh = _fingerprint(
        paths, label=label, file_hashes=hashes, on_file=observe,
        io_path=lambda path: disk / path.name,
        reported_path=lambda path: reported / path.name,
    )
    assert fresh == _expected_digest({"a.py": b"a\0", "b.py": b"fresh content"})
    assert fresh != actual
    assert calls == dict.fromkeys(paths, 1)
    assert readers == [owner] * 4


def test_read_window_refills_before_previous_window_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _GatedReads(tmp_path, monkeypatch)
    with ThreadPoolExecutor(max_workers=1) as callers:
        result = callers.submit(_fingerprint, reads.paths)
        try:
            assert reads.initial_started.wait(5), "initial four readers did not start"
            reads.release[reads.paths[0]].set()
            assert reads.started[reads.paths[4]].wait(5), "reader window did not refill"
            assert all(not gate.is_set() for path, gate in reads.release.items() if path != reads.paths[0])
        finally:
            reads.release_all()
        assert result.result(timeout=10) == _expected_digest(reads.contents)
    assert reads.peak == 4
    assert reads.active == 0
    assert reads.completed == set(reads.paths)


@pytest.mark.parametrize("failure", ["read", "progress"])
def test_fingerprint_error_settles_outstanding_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    reads = _GatedReads(tmp_path, monkeypatch, fail_first=failure == "read")
    shutdown_started = threading.Event()

    class ObservedReaders(ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_started.set()
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    def progress() -> None:
        raise RuntimeError("fixture progress refusal")

    monkeypatch.setattr(fingerprint, "ThreadPoolExecutor", ObservedReaders)
    with ThreadPoolExecutor(max_workers=1) as callers:
        result = callers.submit(
            _fingerprint, reads.paths, on_progress=progress if failure == "progress" else None,
        )
        try:
            assert reads.initial_started.wait(5), "initial four readers did not start"
            reads.release[reads.paths[0]].set()
            assert shutdown_started.wait(5), "failure did not enter reader settlement"
            assert not result.done(), "fingerprint returned before outstanding readers settled"
        finally:
            reads.release_all()
        error = OSError if failure == "read" else RuntimeError
        with pytest.raises(error, match=f"fixture {failure} refusal"):
            result.result(timeout=10)
    assert reads.peak == 4
    assert reads.active == 0
    assert reads.completed == set(reads.paths[:4])


def test_parallel_reads_opt_in_prefetches_concurrently_while_calling_on_file_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _GatedReads(tmp_path, monkeypatch)
    owner_tid: list[int] = []
    observed: list[tuple[str, bytes]] = []

    def _on_file(path: Path, data: bytes) -> None:
        assert threading.get_ident() == owner_tid[0]
        observed.append((path.name, data))

    def _run() -> str:
        owner_tid.append(threading.get_ident())
        return fingerprint.fingerprint_entries(
            {path: "file" for path in reads.paths},
            label=lambda path: path.name,
            root_label=lambda path: path.as_posix(),
            roots={path.parent for path in reads.paths},
            normalize_link=lambda target: target,
            path_type=Path,
            file_hashes=None,
            on_file=_on_file,
            parallel_reads=True,
        )

    with ThreadPoolExecutor(max_workers=1) as callers:
        result = callers.submit(_run)
        try:
            assert reads.initial_started.wait(5), "parallel_reads=True did not prefetch four readers"
        finally:
            reads.release_all()
        assert result.result(timeout=10) == _expected_digest(reads.contents)
    assert reads.peak == 4
    assert observed == [(name, reads.contents[name]) for name in sorted(reads.contents)]


def test_bounded_signature_sweeps_concurrency_owner_callbacks_and_freeze_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise real bounded_content_map through snapshot_regular_file_sigs, verify_closed_sources, and freeze_inputs."""
    import importlib

    engine_dir = str(Path(__file__).resolve().parents[2] / "installer-engine")
    monkeypatch.syspath_prepend(engine_dir)
    engine = importlib.import_module("installer_engine")
    snapshot_mod = importlib.import_module("installer_wheel_snapshot")
    from installer_wheel_inputs import WheelDeadlineError

    plugin = tmp_path / "source" / "demo-plugin"
    pkg_dir = plugin / "src" / "demo_plugin"
    pkg_dir.mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "demo-plugin"\nversion = "1.0.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    files = [plugin / "pyproject.toml"]
    for i in range(6):
        f = pkg_dir / f"mod_{i}.py"
        f.write_text(f"VAL = {i}\n", encoding="utf-8")
        files.append(f)
    file_tuple = tuple(files)

    # 1. Verify bounded concurrency (peak == 4) and owner-thread on_progress for both
    #    snapshot_regular_file_sigs and verify_closed_sources using the real bounded mapper.
    real_sig = snapshot_mod._file_sig
    owner = threading.get_ident()
    for phase in ("snapshot", "verify"):
        active = 0
        peak = 0
        state_lock = threading.Lock()
        four_started = threading.Event()
        release = threading.Event()
        progress_threads: list[int] = []

        def _gated_sig(src: Path, native: Callable[[Path], str]) -> Any:
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
                if active >= 4:
                    four_started.set()
            try:
                assert release.wait(timeout=5.0)
                return real_sig(src, native)
            finally:
                with state_lock:
                    active -= 1

        def _on_progress() -> None:
            progress_threads.append(threading.get_ident())

        before_sigs = (
            {f: real_sig(f, engine._native_retained_path) for f in file_tuple}
            if phase == "verify" else {}
        )
        offsets = {f: (0, f.stat().st_size) for f in file_tuple}
        monkeypatch.setattr(snapshot_mod, "_file_sig", _gated_sig)
        with ThreadPoolExecutor(max_workers=1) as caller:
            def _run() -> Any:
                nonlocal owner
                owner = threading.get_ident()
                if phase == "snapshot":
                    return snapshot_mod.snapshot_regular_file_sigs(
                        file_tuple,
                        native_path=engine._native_retained_path,
                        check_time=lambda: None,
                        on_progress=_on_progress,
                        content_map=engine._DEFAULT_BOUNDED_CONTENT_MAP,
                    )
                return snapshot_mod.verify_closed_sources(
                    file_tuple,
                    before_sigs,
                    offsets,
                    np=engine._native_retained_path,
                    check_time=lambda: None,
                    on_progress=_on_progress,
                    content_map=engine._DEFAULT_BOUNDED_CONTENT_MAP,
                )

            fut = caller.submit(_run)
            try:
                assert four_started.wait(timeout=5.0), f"{phase} did not reach 4 concurrent probes"
            finally:
                release.set()
            res = fut.result(timeout=10.0)
        monkeypatch.setattr(snapshot_mod, "_file_sig", real_sig)
        assert peak == 4
        assert len(progress_threads) == len(file_tuple)
        assert all(tid == owner for tid in progress_threads)
        if phase == "snapshot":
            assert set(res) == set(file_tuple)

    # 2. Mutation failure through real freeze_inputs + real bounded signature mapper must fail closed
    #    and remove the partial destination directory.
    target = pkg_dir / "mod_0.py"
    mutated = {"done": False}
    orig_ver = engine._ver_c

    def _mutate_before_verify(*args: Any, **kwargs: Any) -> bool:
        if not mutated["done"]:
            mutated["done"] = True
            target.write_text("VAL = 999999\n", encoding="utf-8")
        return bool(orig_ver(*args, **kwargs))

    monkeypatch.setattr(engine, "_ver_c", _mutate_before_verify)
    dest_mut = tmp_path / "frozen-mut"
    with pytest.raises(RuntimeError, match="Runtime input content changed while freezing inputs"):
        engine.freeze_inputs(plugin, dest_mut, closed_wheel_source=True)
    assert not dest_mut.exists()
    monkeypatch.setattr(engine, "_ver_c", orig_ver)

    # 3. Mid-sweep deadline expiry during bounded signature sweep must fail closed with
    #    WheelDeadlineError and leave no destination directory behind.
    calls_seen = {"n": 0}
    orig_sig_c = engine._sig_c

    def _expiring_sig_c(
        fpaths: tuple[Path, ...], *, native_path: Callable[[Path], str],
        check_time: Callable[[], None], on_progress: Callable[[], None] | None = None,
        content_map: Callable[..., list[Any]] | None = None,
    ) -> Any:
        def _mid_expire() -> None:
            calls_seen["n"] += 1
            if calls_seen["n"] >= 3:
                raise WheelDeadlineError("mid-sweep deadline expired")
            check_time()
        return orig_sig_c(
            fpaths, native_path=native_path, check_time=_mid_expire,
            on_progress=on_progress, content_map=content_map,
        )

    monkeypatch.setattr(engine, "_sig_c", _expiring_sig_c)
    dest_exp = tmp_path / "frozen-exp"
    with pytest.raises(WheelDeadlineError, match="mid-sweep deadline expired"):
        engine.freeze_inputs(plugin, dest_exp, closed_wheel_source=True)
    assert not dest_exp.exists()
    monkeypatch.setattr(engine, "_sig_c", orig_sig_c)


def test_large_batch_scales_read_window_to_eight_workers_and_preserves_framing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = tuple(tmp_path / f"f-{index:02d}.py" for index in range(40))
    contents = {p.name: f"body-{index}\0".encode("utf-8") for index, p in enumerate(paths)}
    for p in paths:
        p.write_bytes(contents[p.name])
    active = peak = 0
    lock = threading.Lock()
    eight_started = threading.Event()
    release = threading.Event()
    original_read = Path.read_bytes

    def gated_read(path: Path) -> bytes:
        nonlocal active, peak
        if path.parent != tmp_path:
            return original_read(path)
        with lock:
            active += 1
            peak = max(peak, active)
            if active >= 8:
                eight_started.set()
        try:
            assert release.wait(timeout=5.0)
            return original_read(path)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(Path, "read_bytes", gated_read)
    with ThreadPoolExecutor(max_workers=1) as caller:
        fut = caller.submit(_fingerprint, paths)
        try:
            assert eight_started.wait(timeout=5.0), "large batch (>32 files) did not scale to 8 readers"
        finally:
            release.set()
        digest = fut.result(timeout=10.0)
    assert digest == _expected_digest(contents)
    assert peak == 8
    assert active == 0


def test_assembly_files_scandir_skips_generated_and_preserves_subproject_rules(
    tmp_path: Path,
) -> None:
    import versioned_runtime_identity as vri

    root = tmp_path / "pkg"
    (root / "src").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="demo"\nversion="1.0.0"\n', encoding="utf-8")
    (root / "src" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / "src" / "mod.pyc").write_bytes(b"pyc")
    (root / "runtime-source.json").write_text("{}", encoding="utf-8")
    (root / "snapshot-provenance.json").write_text("{}", encoding="utf-8")
    (root / "build").mkdir()
    (root / "build" / "ignored.txt").write_text("skip", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / ".venv" / "ignored.py").write_text("skip", encoding="utf-8")
    (root / "src" / "dist").mkdir()
    (root / "src" / "dist" / "kept.py").write_text("keep", encoding="utf-8")

    files = vri.assembly_files(root, native_root=fingerprint.native_path(root))
    rels = sorted(
        Path(fingerprint.normalize_windows_extended_path(str(p))).relative_to(root).as_posix()
        for p in files
    )
    assert rels == ["pyproject.toml", "src/dist/kept.py", "src/mod.py"]
    assert vri.assembly_hash(
        root, native_path=fingerprint.native_path, fingerprint=fingerprint.fingerprint_source,
    ) == fingerprint.fingerprint_source([root / r for r in rels])


def test_assembly_files_skips_vanished_pyc_before_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import versioned_runtime_identity as vri

    root = tmp_path / "pkg"
    root.mkdir()
    (root / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / "mod.pyc").write_bytes(b"pyc")

    class _VanishedPyc:
        def __init__(self, inner: os.DirEntry[str]) -> None:
            self._inner = inner
            self.name = inner.name
            self.path = inner.path

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            if self.name.endswith(".pyc"):
                raise FileNotFoundError(self.path)
            return self._inner.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            if self.name.endswith(".pyc"):
                raise AssertionError("excluded .pyc must not be statted")
            return self._inner.stat(follow_symlinks=follow_symlinks)

    real_scandir = os.scandir

    class _WrappedScan:
        def __init__(self, path: Any) -> None:
            self._ctx = real_scandir(path)

        def __enter__(self) -> list[Any]:
            return [_VanishedPyc(e) for e in self._ctx.__enter__()]

        def __exit__(self, *exc: object) -> None:
            self._ctx.__exit__(*exc)

    monkeypatch.setattr(os, "scandir", lambda path: _WrappedScan(path))
    files = vri.assembly_files(root, native_root=fingerprint.native_path(root))
    rels = [Path(fingerprint.normalize_windows_extended_path(str(p))).relative_to(root).as_posix() for p in files]
    assert rels == ["mod.py"]


def test_assembly_files_uses_platform_case_for_root_sidecars(tmp_path: Path) -> None:
    import os
    import versioned_runtime_identity as vri

    root = tmp_path / "pkg"
    root.mkdir()
    (root / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / "RUNTIME-SOURCE.JSON").write_text("{}", encoding="utf-8")
    (root / "SNAPSHOT-PROVENANCE.JSON").write_text("{}", encoding="utf-8")
    files = vri.assembly_files(root, native_root=fingerprint.native_path(root))
    rels = sorted(
        Path(fingerprint.normalize_windows_extended_path(str(p))).relative_to(root).as_posix()
        for p in files
    )
    if os.name == "nt":
        assert rels == ["mod.py"]
    else:
        assert rels == ["RUNTIME-SOURCE.JSON", "SNAPSHOT-PROVENANCE.JSON", "mod.py"]


def _can_symlink(tmp_path: Path, target: Path) -> bool:
    probe = tmp_path / ".symlink-probe"
    try:
        probe.symlink_to(target, target_is_directory=True)
        probe.unlink()
        return True
    except OSError:
        return False


def test_fingerprint_source_reclassifies_directory_swapped_to_symlink_before_descent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import shutil
    import stat

    root = tmp_path / "root"
    nested = root / "sub"
    nested.mkdir(parents=True)
    (nested / "inner.py").write_text("X = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    real_symlinks = _can_symlink(tmp_path, outside)
    real_scandir = os.scandir
    real_lstat = os.lstat
    real_resolve = Path.resolve
    swapped = False

    class _FakeLinkStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = stat.S_IFLNK | 0o777
            self.st_file_attributes = getattr(base, "st_file_attributes", 0) | 0x400

    class _SwapOnExit:
        def __init__(self, path: Any) -> None:
            self._path = Path(fingerprint.normalize_windows_extended_path(str(path)))
            self._ctx = real_scandir(path)

        def __enter__(self) -> Any:
            return self._ctx.__enter__()

        def __exit__(self, *exc: object) -> None:
            nonlocal swapped
            self._ctx.__exit__(*exc)
            if not swapped and self._path == root:
                swapped = True
                if real_symlinks:
                    shutil.rmtree(nested)
                    nested.symlink_to(outside, target_is_directory=True)

    if not real_symlinks:
        def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            norm = Path(fingerprint.normalize_windows_extended_path(str(path)))
            if swapped and norm == nested:
                return _FakeLinkStat(real_lstat(path, *args, **kwargs))
            return real_lstat(path, *args, **kwargs)

        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            norm = Path(fingerprint.normalize_windows_extended_path(str(self)))
            if swapped and norm == nested:
                return outside
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        monkeypatch.setattr(Path, "resolve", _fake_resolve)

    monkeypatch.setattr(os, "scandir", lambda path: _SwapOnExit(path))
    with pytest.raises(ValueError, match="points outside every declared root"):
        fingerprint.fingerprint_source([root])


def test_assembly_files_rejects_directory_swapped_to_symlink_before_descent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import shutil
    import stat
    import versioned_runtime_identity as vri

    root = tmp_path / "pkg"
    nested = root / "sub"
    nested.mkdir(parents=True)
    (nested / "inner.py").write_text("X = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    real_symlinks = _can_symlink(tmp_path, outside)
    real_scandir = os.scandir
    real_path_lstat = Path.lstat
    swapped = False

    class _FakeLinkStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = stat.S_IFLNK | 0o777
            self.st_file_attributes = getattr(base, "st_file_attributes", 0) | 0x400

    class _SwapOnExit:
        def __init__(self, path: Any) -> None:
            self._path = Path(fingerprint.normalize_windows_extended_path(str(path)))
            self._ctx = real_scandir(path)

        def __enter__(self) -> Any:
            return self._ctx.__enter__()

        def __exit__(self, *exc: object) -> None:
            nonlocal swapped
            self._ctx.__exit__(*exc)
            if not swapped and self._path == root:
                swapped = True
                if real_symlinks:
                    shutil.rmtree(nested)
                    nested.symlink_to(outside, target_is_directory=True)

    if not real_symlinks:
        def _fake_path_lstat(self: Path) -> Any:
            norm = Path(fingerprint.normalize_windows_extended_path(str(self)))
            if swapped and norm == nested:
                return _FakeLinkStat(real_path_lstat(self))
            return real_path_lstat(self)

        monkeypatch.setattr(Path, "lstat", _fake_path_lstat)

    monkeypatch.setattr(os, "scandir", lambda path: _SwapOnExit(path))
    with pytest.raises(vri.SourceIdentityError, match="must not be linked"):
        vri.assembly_files(root, native_root=fingerprint.native_path(root))



