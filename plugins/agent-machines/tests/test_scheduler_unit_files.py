"""Unit-file stale-input checks operate only on fixture-owned paths."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from agent_machines import scheduler_retirement as retirement


def test_absent_capture_and_remove_create_nothing(tmp_path: Path) -> None:
    path = tmp_path / "absent" / "update.service"
    proof = retirement.LinuxUnitProof.capture((path,))
    proof.verify()
    proof.remove(path)
    assert not proof.mutated
    assert not path.parent.exists()


def test_write_create_replace_truncate_and_remove(tmp_path: Path) -> None:
    path = tmp_path / "update.service"
    proof = retirement.LinuxUnitProof.capture((path,))
    proof.write(path, "long original definition\n")
    assert path.read_bytes() == b"long original definition\n"
    proof.write(path, "short\n")
    assert path.read_bytes() == b"short\n"
    assert proof.mutated
    proof.verify()
    proof.remove(path)
    assert not path.exists()
    proof.verify()


@pytest.mark.parametrize("operation", ["write", "remove"])
def test_changed_sibling_blocks_all_mutation(tmp_path: Path, operation: str) -> None:
    service, timer = tmp_path / "update.service", tmp_path / "update.timer"
    service.write_bytes(b"service")
    timer.write_bytes(b"timer")
    proof = retirement.LinuxUnitProof.capture((service, timer))
    timer.write_bytes(b"foreign timer")
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        if operation == "write":
            proof.write(service, "replacement")
        else:
            proof.remove(service)
    assert not proof.mutated
    assert service.read_bytes() == b"service"
    assert timer.read_bytes() == b"foreign timer"


def test_replacement_with_identical_bytes_is_not_the_same_file(tmp_path: Path) -> None:
    path, replacement = tmp_path / "update.service", tmp_path / "replacement"
    path.write_bytes(b"service")
    proof = retirement.LinuxUnitProof.capture((path,))
    replacement.write_bytes(b"service")
    replacement.replace(path)
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        proof.remove(path)
    assert path.read_bytes() == b"service"
    assert not proof.mutated


@pytest.mark.parametrize("appeared", [False, True])
def test_presence_changes_refuse(tmp_path: Path, appeared: bool) -> None:
    path = tmp_path / "update.service"
    if not appeared:
        path.write_bytes(b"service")
    proof = retirement.LinuxUnitProof.capture((path,))
    if appeared:
        path.write_bytes(b"foreign")
    else:
        path.unlink()
    with pytest.raises(retirement.RetirementRefused, match="changed"):
        proof.verify()
    assert not proof.mutated


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFDIR, stat.S_IFIFO])
def test_nonregular_files_refuse_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int,
) -> None:
    path = tmp_path / "update.service"
    info = os.stat_result((mode, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    monkeypatch.setattr(Path, "lstat", lambda self: info)

    def forbidden_open(*args: object, **kwargs: object) -> int:
        raise AssertionError("nonregular file must not be opened")

    monkeypatch.setattr(os, "open", forbidden_open)
    with pytest.raises(retirement.RetirementRefused, match="not an ordinary file"):
        retirement.LinuxUnitProof.capture((path,))


@pytest.mark.parametrize("operation", ["write", "remove"])
def test_unknown_paths_are_never_mutated(tmp_path: Path, operation: str) -> None:
    path = tmp_path / "foreign.service"
    path.write_bytes(b"foreign")
    proof = retirement.LinuxUnitProof.capture(())
    with pytest.raises(retirement.RetirementRefused, match="path changed"):
        if operation == "write":
            proof.write(path, "replacement")
        else:
            proof.remove(path)
    assert path.read_bytes() == b"foreign"
    assert not proof.mutated


def test_late_refusal_reports_prior_mutation(tmp_path: Path) -> None:
    service, timer = tmp_path / "update.service", tmp_path / "update.timer"
    service.write_bytes(b"service")
    timer.write_bytes(b"timer")
    proof = retirement.LinuxUnitProof.capture((service, timer))
    proof.write(service, "changed")
    timer.write_bytes(b"foreign")
    with pytest.raises(retirement.RetirementPartialMutation) as caught:
        proof.remove(service)
    assert caught.value.changed
    assert service.read_bytes() == b"changed"
    assert timer.read_bytes() == b"foreign"


@pytest.mark.parametrize("operation", ["write", "remove"])
def test_unadmitted_path_after_mutation_reports_partial(
    tmp_path: Path, operation: str,
) -> None:
    path, foreign = tmp_path / "update.service", tmp_path / "foreign.service"
    proof = retirement.LinuxUnitProof.capture((path,))
    proof.write(path, "service")
    with pytest.raises(retirement.RetirementPartialMutation):
        if operation == "write":
            proof.write(foreign, "foreign")
        else:
            proof.remove(foreign)
    assert path.read_bytes() == b"service"
    assert not foreign.exists()


def test_capture_rejects_file_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "update.service"
    path.write_bytes(b"service")
    original_fstat = os.fstat

    def mutate_after_stat(descriptor: int) -> os.stat_result:
        info = original_fstat(descriptor)
        path.write_bytes(b"changed contents")
        return info

    monkeypatch.setattr(os, "fstat", mutate_after_stat)
    with pytest.raises(retirement.RetirementRefused, match="changed while reading"):
        retirement.LinuxUnitProof.capture((path,))
    assert path.read_bytes() == b"changed contents"


def test_descriptor_identity_is_checked_before_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, replacement = tmp_path / "update.service", tmp_path / "replacement"
    path.write_bytes(b"service")
    replacement.write_bytes(b"foreign")
    proof = retirement.LinuxUnitProof.capture((path,))
    original_open = os.open

    def replace_before_open(name: Path, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_RDWR:
            replacement.replace(path)
        return original_open(name, flags, mode)

    monkeypatch.setattr(os, "open", replace_before_open)
    with pytest.raises(retirement.RetirementRefused, match="before replacement"):
        proof.write(path, "new")
    assert path.read_bytes() == b"foreign"
    assert not proof.mutated


def test_absent_creation_is_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "update.service"
    proof = retirement.LinuxUnitProof.capture((path,))
    original_open = os.open

    def appear_before_open(name: Path, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_CREAT:
            path.write_bytes(b"foreign")
        return original_open(name, flags, mode)

    monkeypatch.setattr(os, "open", appear_before_open)
    with pytest.raises(FileExistsError):
        proof.write(path, "new")
    assert path.read_bytes() == b"foreign"
    assert not proof.mutated


@pytest.mark.parametrize("present", [False, True])
def test_invalid_text_fails_before_write_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: bool,
) -> None:
    path = tmp_path / "update.service"
    if present:
        path.write_bytes(b"service")
    proof = retirement.LinuxUnitProof.capture((path,))
    original_open = os.open
    write_opens: list[int] = []

    def track_write_open(name: Path, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_RDWR:
            write_opens.append(flags)
        return original_open(name, flags, mode)

    monkeypatch.setattr(os, "open", track_write_open)
    with pytest.raises(UnicodeEncodeError):
        proof.write(path, "\ud800")
    assert not write_opens
    assert not proof.mutated
    if present:
        assert path.read_bytes() == b"service"
    else:
        assert not path.exists()
    proof.verify()


def test_exclusive_creation_is_recorded_and_closed_if_stream_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "update.service"
    proof = retirement.LinuxUnitProof.capture((path,))
    original_open, original_fdopen = os.open, os.fdopen
    descriptors: list[int] = []

    def track_open(name: Path, flags: int, mode: int = 0o777) -> int:
        descriptor = original_open(name, flags, mode)
        descriptors.append(descriptor)
        return descriptor

    def fail_stream(*args: object, **kwargs: object) -> None:
        raise OSError("stream setup failed")

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "fdopen", fail_stream)
    with pytest.raises(OSError, match="stream setup failed"):
        proof.write(path, "service")
    assert proof.mutated
    assert path.exists()
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    monkeypatch.setattr(os, "fdopen", original_fdopen)
    with pytest.raises(retirement.RetirementPartialMutation):
        proof.verify()


def test_replaced_nonregular_file_is_opened_nonblocking_and_refused_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "update.service"
    path.write_bytes(b"service")
    nonblocking = getattr(os, "O_NONBLOCK", 0x40000000)
    monkeypatch.setattr(os, "O_NONBLOCK", nonblocking, raising=False)
    original_open = os.open

    def check_open(name: Path, flags: int, mode: int = 0o777) -> int:
        assert flags & nonblocking, "replacement FIFO must not block open"
        return original_open(name, flags & ~nonblocking, mode)

    info = os.stat_result((stat.S_IFIFO, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    monkeypatch.setattr(os, "open", check_open)
    monkeypatch.setattr(os, "fstat", lambda descriptor: info)
    with pytest.raises(retirement.RetirementRefused, match="before reading"):
        retirement.LinuxUnitProof.capture((path,))
