"""Registry snapshots must not deny a concurrent canonical record replacement."""

import os
from collections.abc import Callable
from pathlib import Path
import threading

import pytest

from agent_procutil import _daemon_instance_io as record_io, _daemon_instance_store as store
from agent_procutil._daemon_instance_io import _open_snapshot, _replace_snapshot
from agent_procutil._daemon_instance_owner import mkdir_private


@pytest.mark.parametrize("cursor", [False, True])
def test_record_reader_allows_atomic_replacement_while_its_snapshot_is_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cursor: bool,
) -> None:
    root = tmp_path / "records"
    mkdir_private(root)
    key = "a" * 32
    path = root / (key + ".instance")
    before = {"key": key} if cursor else {"schema": "1", "instance_id": key, "state": "reserved"}
    after = {"key": "b" * 32} if cursor else {**before, "state": "running"}

    def read() -> dict[str, str]:
        return {"key": store._read_cursor(root)} if cursor else store._read(path)

    def write(record: dict[str, str]) -> None:
        if cursor:
            store._write_cursor(root, record["key"])
        else:
            store._write(path, record)

    write(before)
    opened, release = threading.Event(), threading.Event()
    reader_identity: list[int] = []
    snapshots: list[dict[str, str]] = []
    failures: list[BaseException] = []
    original_fstat = os.fstat

    def hold_open_snapshot(descriptor: int) -> os.stat_result:
        info = original_fstat(descriptor)
        if reader_identity and threading.get_ident() == reader_identity[0]:
            opened.set()
            if not release.wait(5):
                raise TimeoutError("record reader release was not observed")
        return info

    def snapshot() -> None:
        reader_identity.append(threading.get_ident())
        try:
            snapshots.append(read())
        except BaseException as error:
            failures.append(error)

    monkeypatch.setattr(os, "fstat", hold_open_snapshot)
    reader = threading.Thread(target=snapshot)
    reader.start()
    try:
        assert opened.wait(5), "the record snapshot was not opened"
        write(after)
    finally:
        release.set()
        reader.join(timeout=5)
        assert not reader.is_alive(), "the owned record reader did not settle"
    assert not failures
    assert snapshots == [before]
    assert read() == after


@pytest.mark.parametrize("suffix", ["a", "ab", "abc", "abcd", "\u00e9\U0001f600"])
def test_record_publication_preserves_the_exact_target_name(tmp_path: Path, suffix: str) -> None:
    root = tmp_path / suffix
    mkdir_private(root)
    key = "a" * 32
    path = root / (key + ".instance")
    record = {"schema": "1", "instance_id": key}
    store._write(path, record)
    assert set(root.iterdir()) == {path}
    assert store._read(path) == record
    store._write(path, {**record, "state": "running"})
    assert set(root.iterdir()) == {path}
    assert store._read(path) == {**record, "state": "running"}


def test_record_snapshot_is_read_only_and_noninheritable(tmp_path: Path) -> None:
    path = tmp_path / "snapshot"
    path.write_bytes(b"snapshot")
    with _open_snapshot(path) as stream:
        assert stream.read() == b"snapshot"
        assert not os.get_inheritable(stream.fileno())
        with pytest.raises(OSError):
            os.write(stream.fileno(), b"changed")
    assert path.read_bytes() == b"snapshot"


@pytest.mark.skipif(os.name != "nt", reason="actual Windows denied delete sharing")
def test_record_replacement_does_not_override_a_reader_denying_delete(tmp_path: Path) -> None:
    key = "a" * 32
    path = tmp_path / (key + ".instance")
    record = {"schema": "1", "instance_id": key, "state": "reserved"}
    store._write(path, record)
    with path.open("rb"):
        with pytest.raises(PermissionError):
            store._write(path, {**record, "state": "running"})
    assert store._read(path) == record
    assert not list(tmp_path.glob("*.pending"))


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_record_replacement_tolerates_a_scanner_reading_the_staging_file(tmp_path: Path) -> None:
    staging, path = tmp_path / "record.pending", tmp_path / "record"
    staging.write_bytes(b"new")
    with _open_snapshot(staging):
        _replace_snapshot(staging, path)
    assert path.read_bytes() == b"new"
    assert not staging.exists()


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_record_replacement_waits_out_a_transient_staging_holder(tmp_path: Path) -> None:
    staging, path = tmp_path / "record.pending", tmp_path / "record"
    staging.write_bytes(b"new")
    holder = staging.open("rb")
    timer = threading.Timer(.2, holder.close)
    timer.start()
    try:
        _replace_snapshot(staging, path)
    finally:
        timer.cancel()
        holder.close()
    assert path.read_bytes() == b"new"


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_record_replacement_stops_waiting_for_a_persistent_staging_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(record_io, "_STAGING_SHARING_WAIT_SECONDS", .1)
    staging, path = tmp_path / "record.pending", tmp_path / "record"
    staging.write_bytes(b"new")
    with staging.open("rb"), pytest.raises(PermissionError):
        _replace_snapshot(staging, path)
    assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_record_write_caps_the_staging_wait_to_the_lifecycle_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "a" * 32
    path = tmp_path / (key + ".instance")
    record = {"schema": "1", "instance_id": key, "state": "reserved"}
    store._write(path, record)
    replace = record_io._replace_snapshot

    def held(
        staging: Path, target: Path, *, remaining: Callable[[], float] | None = None,
    ) -> None:
        with staging.open("rb"):
            replace(staging, target, remaining=remaining)

    monkeypatch.setattr(record_io, "_replace_snapshot", held)
    started = store._monotonic_clock()
    with pytest.raises(TimeoutError):
        store._write(path, {**record, "state": "cleaning"}, deadline=started + .1)
    assert store._monotonic_clock() - started < 1
    assert store._read(path) == record
    with pytest.raises(TimeoutError):
        store._write(path, {**record, "state": "cleaning"}, deadline=store._monotonic_clock())
    assert store._read(path) == record
    assert not list(tmp_path.glob("*.pending"))


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_record_write_refuses_publication_when_the_holder_releases_after_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "a" * 32
    path = tmp_path / (key + ".instance")
    record = {"schema": "1", "instance_id": key, "state": "reserved"}
    store._write(path, record)
    clock = [store._monotonic_clock()]
    monkeypatch.setattr(store, "_monotonic_clock", lambda: clock[0])
    replace = record_io._replace_snapshot

    def slow_staging(
        staging: Path, target: Path, *, remaining: Callable[[], float] | None = None,
    ) -> None:
        clock[0] += 10  # staging and fsync consumed the whole budget
        replace(staging, target, remaining=remaining)

    monkeypatch.setattr(record_io, "_replace_snapshot", slow_staging)
    with pytest.raises(TimeoutError):
        store._write(path, {**record, "state": "cleaning"}, deadline=clock[0] + 5)
    assert store._read(path) == record
    assert not list(tmp_path.glob("*.pending"))


@pytest.mark.skipif(os.name != "nt", reason="actual Windows staging sharing")
def test_cursor_write_does_not_retry_past_the_reconciliation_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store._write_cursor(tmp_path, "a" * 32)
    replace = record_io._replace_snapshot

    def held(
        staging: Path, target: Path, *, remaining: Callable[[], float] | None = None,
    ) -> None:
        with staging.open("rb"):
            replace(staging, target, remaining=remaining)

    monkeypatch.setattr(record_io, "_replace_snapshot", held)
    started = store._monotonic_clock()
    with pytest.raises(PermissionError):
        store._write_cursor(tmp_path, "b" * 32, deadline=started)
    assert store._monotonic_clock() - started < .5
    assert store._read_cursor(tmp_path) == "a" * 32
    monkeypatch.setattr(record_io, "_replace_snapshot", replace)
    store._write_cursor(tmp_path, "b" * 32, deadline=started)
    assert store._read_cursor(tmp_path) == "b" * 32
