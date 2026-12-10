"""Negative effect admission uses synthetic audit events, never real actors."""

from pathlib import Path
import os
import sys
from types import FrameType, SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from promotion_unit_contract import UnitEvidenceError
from promotion_unit_effects import UnitRun, path_spelling


def test_extended_windows_paths_retain_the_same_storage_boundary() -> None:
    from pathlib import PureWindowsPath

    for ordinary, extended in (
        (r"C:\fixture\synthetic", r"\\?\C:\fixture\synthetic"),
        (r"\\example\fixture\synthetic", r"\\?\UNC\example\fixture\synthetic"),
    ):
        root = PureWindowsPath(ordinary)
        assert PureWindowsPath(path_spelling(extended, "win32")) == root
        assert PureWindowsPath(path_spelling(extended + r"\data", "win32")).is_relative_to(root)
        assert not PureWindowsPath(path_spelling(extended + r"-other\data", "win32")).is_relative_to(root)
        assert path_spelling(extended, "linux") == extended
    assert path_spelling(r"\\?\Volume{fixture}\data", "win32") == r"\\?\Volume{fixture}\data"


def test_native_extended_temporary_paths_remain_confined(tmp_path: Path) -> None:
    root = tmp_path / "synthetic"
    run = UnitRun(Mock(), tmp_path, {}, root)
    run.active = True

    def native(path: Path) -> str:
        value = str(path)
        if sys.platform != "win32":
            return value
        return "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value

    run.audit("os.remove", (native(root / "held-input"), -1))
    run.audit("open", (native(root / "held-input"), "w", 0))
    with pytest.raises(UnitEvidenceError, match="mutation outside"):
        run.audit("os.remove", (native(tmp_path / "outside"), -1))


@pytest.mark.parametrize("event", [
    "subprocess.Popen", "socket.__new__", "os.system", "os.posix_spawn",
    "os.exec", "os.fork", "ctypes.dlopen",
])
def test_prohibited_actor_events_are_recorded_even_if_exception_is_caught(tmp_path: Path, event: str) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="not an eligible unit effect"):
        run.audit(event, ())
    assert run.effects == [event]


def test_only_declared_local_python_source_is_admitted(tmp_path: Path) -> None:
    admitted = "helper.py"
    run = UnitRun(Mock(), tmp_path, {admitted: "a" * 64}, tmp_path)
    run.active = True
    run.audit("open", (str(tmp_path / admitted), "r", 0))
    assert run.opened_sources == {admitted}
    with pytest.raises(UnitEvidenceError, match="unadmitted source"):
        run.audit("open", (str(tmp_path / "other.py"), "r", 0))


def test_actual_git_storage_is_not_a_synthetic_fixture(tmp_path: Path) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="Git storage"):
        run.audit("open", (str(tmp_path / ".git/config"), "r", 0))


def test_writes_are_limited_to_synthetic_temporary_storage(tmp_path: Path) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path / "synthetic")
    run.active = True
    run.audit("open", (str(tmp_path / "synthetic/data.json"), "w", 0))
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.audit("open", (str(tmp_path / "host-data.json"), "w", 0))


@pytest.mark.parametrize(
    "flags", [os.O_RDONLY | os.O_TRUNC, os.O_RDONLY | os.O_APPEND],
    ids=["truncate", "append"],
)
def test_readonly_mutating_open_flags_are_refused_before_any_file_open(tmp_path: Path, flags: int) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path / "synthetic")
    run.active = True
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.audit("open", (str(tmp_path / "host-data.json"), "r", flags))


def test_fixture_alias_cannot_escape_synthetic_temporary_storage(tmp_path: Path) -> None:
    temporary = tmp_path / "synthetic"
    run = UnitRun(Mock(), tmp_path, {}, temporary)
    run.active = True
    run.audit("os.symlink", ("fixture0", str(temporary / "fixture-current"), -1))
    with pytest.raises(UnitEvidenceError, match="indirection outside"):
        run.audit("os.symlink", ("../../host", str(temporary / "fixture-current"), -1))


def test_hardlink_relative_source_is_resolved_against_its_own_directory(tmp_path: Path) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="indirection outside"):
        run.audit("os.link", ("host-file.txt", str(tmp_path / "alias"), -1, -1))


def test_directory_relative_cleanup_is_bound_to_the_actual_private_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "readlink", lambda path: str(tmp_path))
    run.audit("os.remove", ("fixture.json", 41))
    monkeypatch.setattr(os, "readlink", lambda path: str(tmp_path.parent))
    with pytest.raises(UnitEvidenceError, match="mutation outside"):
        run.audit("os.remove", ("host.json", 41))


@pytest.mark.parametrize("flags", [os.O_RDONLY, os.O_WRONLY | os.O_TRUNC])
def test_unattributed_relative_low_level_opens_are_refused(tmp_path: Path, flags: int) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="unattributable descriptor-relative open"):
        run.audit("open", ("data.txt", None, flags))


def test_descriptor_relative_open_validates_the_actual_target_before_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    temporary = tmp_path / "synthetic"
    original = Mock()
    monkeypatch.setattr(os, "open", original)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "readlink", lambda path: str(tmp_path))
    run = UnitRun(Mock(), tmp_path, {}, temporary)
    run.active = True
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.guarded_open("data.txt", os.O_WRONLY | os.O_TRUNC, dir_fd=41)
    original.assert_not_called()
    assert run.effects == ["write outside synthetic unit temporary storage"]
    assert run._open_paths == []


def test_guarded_open_keeps_descriptor_and_flag_semantics_and_clears_its_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flags = os.O_RDONLY | (1 << 28)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "readlink", lambda path: str(tmp_path))
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.active = True
    target = tmp_path / "data.txt"
    resolutions = []
    resolve = Path.resolve

    def resolved(path: Path, *args: bool, **kwargs: bool) -> Path:
        if path == target:
            resolutions.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolved)

    def original(name: str, actual_flags: int, mode: int, *, dir_fd: int | None) -> None:
        assert name == "data.txt" and actual_flags == flags and mode == 0o640 and dir_fd == 41
        run.audit("open", (name, None, actual_flags))
        raise OSError("synthetic open refusal")

    run._os_open = cast(Any, original)
    with pytest.raises(OSError, match="synthetic open refusal"):
        run.guarded_open("data.txt", flags, 0o640, dir_fd=41)
    assert resolutions == [target]

    class SelectedPath:
        calls = 0

        def __fspath__(self) -> str:
            self.calls += 1
            return "data.txt" if self.calls == 1 else str(tmp_path.parent / "host.txt")

    selected = SelectedPath()
    with pytest.raises(OSError, match="synthetic open refusal"):
        run.guarded_open(selected, flags, 0o640, dir_fd=41)
    assert selected.calls == 1 and resolutions == [target, target]
    monkeypatch.setattr(os, "readlink", lambda path: str(tmp_path.parent))
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.guarded_open("data.txt", os.O_WRONLY, 0o640, dir_fd=41)
    assert run.effects == ["write outside synthetic unit temporary storage"]
    assert run._open_paths == []


def test_framework_activity_outside_execution_does_not_claim_a_unit_effect(tmp_path: Path) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.audit("subprocess.Popen", ())
    run.audit("open", (str(Path("unadmitted.py")), "r", 0))
    assert run.effects == []


def test_nested_relative_open_restores_enclosing_path_after_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    temporary = tmp_path / "synthetic"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        os, "readlink",
        lambda path: str(temporary if str(path).endswith("/42") else tmp_path / "outside"),
    )
    run = UnitRun(Mock(), tmp_path, {}, temporary)
    run.active = True
    executed = []

    def original(name: str, flags: int, mode: int, *, dir_fd: int | None) -> int:
        assert dir_fd == 42
        with pytest.raises(UnitEvidenceError, match="write outside"):
            run.guarded_open(name, flags, dir_fd=41)
        run.audit("open", (name, None, flags))
        executed.append((name, dir_fd))
        return 17

    run._os_open = cast(Any, original)
    assert run.guarded_open("same.txt", os.O_WRONLY | os.O_CREAT, dir_fd=42) == 17
    assert executed == [("same.txt", 42)]
    assert run._open_paths == []
    assert run.effects == ["write outside synthetic unit temporary storage"]


@pytest.mark.parametrize("reason", ["known failure", ""])
def test_xpass_cannot_be_serialized_as_unqualified_passing_evidence(tmp_path: Path, reason: str) -> None:
    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    run.pytest_runtest_logreport(cast(pytest.TestReport, SimpleNamespace(
        nodeid="test.py::test_case", when="call", outcome="passed", wasxfail=reason,
    )))
    assert run.effects == ["xfail/xpass outcome is not positive unit evidence"]


def test_only_the_actual_python_test_frame_starts_a_call_context(tmp_path: Path) -> None:
    def body() -> None:
        pass

    run = UnitRun(Mock(), tmp_path, {}, tmp_path)
    item = SimpleNamespace(obj=body, nodeid="test.py::test_case")
    run.pytest_runtest_call(cast(pytest.Function, item))
    assert run.dynamic_context(cast(FrameType, SimpleNamespace(f_code=body.__code__))) == item.nodeid + "|call"
    assert run.dynamic_context(cast(FrameType, SimpleNamespace(f_code=UnitRun.pytest_runtest_logreport.__code__))) is None
    run.pytest_runtest_teardown(cast(pytest.Item, item))
    assert run.dynamic_context(cast(FrameType, SimpleNamespace(f_code=body.__code__))) is None


def test_tracers_ask_for_a_context_only_between_call_and_teardown(tmp_path: Path) -> None:
    def body() -> None:
        pass

    def switcher(frame: FrameType) -> None:
        pass

    asking = SimpleNamespace(should_start_context=switcher)
    unrelated = SimpleNamespace()
    coverage = SimpleNamespace(_collector=SimpleNamespace(
        tracers=[asking, unrelated], should_start_context=switcher,
    ))
    run = UnitRun(cast(Any, coverage), tmp_path, {}, tmp_path)
    item = SimpleNamespace(obj=body, nodeid="test.py::test_case")
    run.pytest_runtest_setup(cast(pytest.Item, item))
    assert asking.should_start_context is None
    run.pytest_runtest_call(cast(pytest.Function, item))
    assert asking.should_start_context is switcher
    run.pytest_runtest_teardown(cast(pytest.Item, item))
    assert asking.should_start_context is None
    assert not hasattr(unrelated, "should_start_context")
    UnitRun(cast(Any, SimpleNamespace(_collector=None)), tmp_path, {}, tmp_path).ask_for_contexts(True)


def test_real_coverage_records_each_call_context_after_toggling(tmp_path: Path) -> None:
    import importlib.util

    import coverage

    source = tmp_path / "bodies.py"
    source.write_text(
        "def helper():\n"
        "    return 1\n"
        "def first():\n"
        "    return helper()\n"
        "def second():\n"
        "    return helper() + 1\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("synthetic_context_bodies", source)
    assert spec is not None and spec.loader is not None
    bodies = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bodies)
    cov = coverage.Coverage(
        data_file=None, config_file=False, include=[str(source)],
        plugins=[lambda registry: registry.add_dynamic_context(run)],
    )
    run = UnitRun(cov, tmp_path, {}, tmp_path)
    with cov.collect():
        for body in (bodies.first, bodies.second):
            item = SimpleNamespace(obj=body, nodeid="bodies.py::" + body.__name__)
            run.pytest_runtest_setup(cast(pytest.Item, item))
            bodies.helper()
            run.pytest_runtest_call(cast(pytest.Function, item))
            body()
            run.pytest_runtest_teardown(cast(pytest.Item, item))
            bodies.helper()
    recorded = cov.get_data().contexts_by_lineno(str(source))
    assert {line: sorted(names) for line, names in recorded.items()} == {
        2: ["", "bodies.py::first|call", "bodies.py::second|call"],
        4: ["bodies.py::first|call"],
        6: ["bodies.py::second|call"],
    }


def test_dynamic_context_disables_switching_once_call_starts_and_on_makereport(tmp_path: Path) -> None:
    def body() -> None:
        pass

    def switcher(frame: FrameType) -> None:
        pass

    asking = SimpleNamespace(should_start_context=switcher)
    cov = SimpleNamespace(_collector=SimpleNamespace(
        tracers=[asking], should_start_context=switcher,
    ))
    run = UnitRun(cast(Any, cov), tmp_path, {}, tmp_path)
    item = SimpleNamespace(obj=body, nodeid="test.py::test_case")
    run.pytest_runtest_call(cast(pytest.Function, item))
    assert asking.should_start_context is switcher
    assert run.dynamic_context(cast(FrameType, SimpleNamespace(f_code=body.__code__))) == item.nodeid + "|call"
    assert asking.should_start_context is None

    run.pytest_runtest_call(cast(pytest.Function, item))
    assert asking.should_start_context is switcher
    run.pytest_runtest_makereport(
        cast(pytest.Item, item), cast(Any, SimpleNamespace(when="setup")),
    )
    assert asking.should_start_context is switcher
    run.pytest_runtest_makereport(
        cast(pytest.Item, item), cast(Any, SimpleNamespace(when="call")),
    )
    assert asking.should_start_context is None


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_non_linux_platforms_disable_lexical_audit_fast_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    root = tmp_path / "repo"
    temporary = tmp_path / "temp"
    root.mkdir()
    temporary.mkdir()
    admitted = root / "module.py"
    admitted.write_text("VALUE = 1\n", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", platform)
    run = UnitRun(Mock(), root, {"module.py": "a" * 64}, temporary)
    run.active = True
    assert run._temp_disjoint is False
    assert run._fast_in_temp(str(temporary / "pytest" / "test_a0" / "data.txt")) is False
    run.audit("open", (str(admitted.resolve()), "r", 0))
    assert run._verified_root_reads == set()


def test_disjoint_temporary_fast_path_preserves_symlink_rename_git_and_read_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "repo"
    temporary = tmp_path / "temp"
    root.mkdir()
    temporary.mkdir()
    admitted = root / "module.py"
    admitted.write_text("VALUE = 1\n", encoding="utf-8")
    unadmitted = root / "other.py"
    unadmitted.write_text("VALUE = 2\n", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    run = UnitRun(Mock(), root, {"module.py": "a" * 64}, temporary)
    run.active = True
    assert run._temp_disjoint is True

    temp_prefix = run._temp_raw_prefix
    bucket_a = f"{temp_prefix}pytest/test_a0"
    bucket_b = f"{temp_prefix}pytest/test_b0"
    sub_a = f"{temp_prefix}tmp_sub_a"
    run.audit("os.mkdir", (bucket_a, 0o777, -1))
    run.audit("open", (f"{bucket_a}/data.txt", "w", 0))

    with pytest.raises(UnitEvidenceError, match="Git storage"):
        run.audit("open", (f"{bucket_a}/.git/config", "r", 0))
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.audit("open", (f"{bucket_a}/../../../escape.txt", "w", 0))
    with pytest.raises(UnitEvidenceError, match="unattributable Python bytecode"):
        run.audit("open", (f"{bucket_a}/bad.pyc", "r", 0))

    # Symlink in bucket_a or sub_a taints only that bucket, not unrelated buckets or global state.
    run.audit("os.symlink", ("target", f"{bucket_a}/link", -1))
    if os.name == "posix":
        assert "pytest:test_a0" in run._symlink_buckets
        assert "pytest:test_b0" not in run._symlink_buckets
        assert run._global_temp_symlink is False

        run.audit("os.symlink", ("target", f"{sub_a}/link", -1))
        assert "sub:tmp_sub_a" in run._symlink_buckets
        assert run._global_temp_symlink is False

        # Renaming from a clean bucket does not taint destination or global state.
        run.audit("os.rename", (f"{bucket_b}/clean_src", f"{temp_prefix}pytest/test_c0/dst", -1, -1))
        assert "pytest:test_c0" not in run._symlink_buckets
        assert run._global_temp_symlink is False

        # Renaming from a symlinked bucket taints the destination bucket without flipping global state.
        run.audit("os.rename", (f"{bucket_a}/dir", f"{bucket_b}/moved", -1, -1))
        assert "pytest:test_b0" in run._symlink_buckets
        assert run._global_temp_symlink is False

        # Hard-linking into another bucket conservatively taints the destination bucket as well.
        run.audit("os.link", (f"{bucket_a}/link", f"{temp_prefix}pytest/test_d0/copied_link", -1, -1))
        assert "pytest:test_d0" in run._symlink_buckets
        assert run._global_temp_symlink is False
    else:
        run._global_temp_symlink = False
        run._symlink_buckets.add("pytest:test_a0")

    # Dot segments, repeated separators, and empty parent remainders must fall back to canonical resolution.
    assert run._temp_bucket(f"{temp_prefix}pytest/") is None
    assert run._fast_in_temp(f"{temp_prefix}pytest/./test_a0/link/config") is False
    assert run._fast_in_temp(f"{temp_prefix}pytest//test_a0/link/config") is False
    assert run._fast_in_temp(f"{temp_prefix}pytest/test_a0/.") is False
    assert run._fast_in_temp(f"{temp_prefix}pytest/test_b0/data.txt") is (os.name != "posix")

    # Renaming the parent pytest/ directory propagates descendant symlink taint conservatively.
    run.audit("os.rename", (f"{temp_prefix}pytest/", f"{temp_prefix}moved", -1, -1))
    assert run._global_temp_symlink is True
    assert run._fast_in_temp(f"{temp_prefix}moved/test_a0/file.txt") is False

    # Non-canonical spelling traversing temporary storage must never enter _verified_root_reads.
    noncanonical_admitted = str(temporary / "pytest" / "test_a0" / ".." / ".." / ".." / "repo" / "module.py")
    run.audit("open", (noncanonical_admitted, "r", 0))
    assert "module.py" in run.opened_files and "module.py" in run.opened_sources
    assert noncanonical_admitted not in run._verified_root_reads

    # Verified read-only canonical root files cache after admission; writes and unadmitted reads stay refused.
    canonical_admitted = str(admitted.resolve())
    run.audit("open", (canonical_admitted, "r", 0))
    assert canonical_admitted in run._verified_root_reads
    run.audit("open", (canonical_admitted, "r", 0))
    with pytest.raises(UnitEvidenceError, match="write outside"):
        run.audit("open", (canonical_admitted, "w", 0))
    with pytest.raises(UnitEvidenceError, match="unadmitted source"):
        run.audit("open", (str(unadmitted.resolve()), "r", 0))

