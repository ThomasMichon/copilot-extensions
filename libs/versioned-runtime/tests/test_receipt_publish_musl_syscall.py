"""The Linux receipt publisher uses a no-replace syscall only for known ABIs."""
from collections.abc import Callable
import ctypes
import errno
import json
import os
from pathlib import Path
import platform
import sys
from types import SimpleNamespace

import pytest

LIBRARY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIBRARY))
import versioned_runtime_publication as proof

Arguments = tuple[int | bytes, ...]
RENAMEAT2_TYPES = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)


class _NativeCall:
    def __init__(self, run: Callable[[Arguments], int]) -> None:
        self.argtypes: tuple[type[object], ...] = ()
        self.restype: type[object] | None = None
        self.calls: list[Arguments] = []
        self.run = run

    def __call__(self, *args: int | bytes) -> int:
        assert ctypes.get_errno() == 0
        self.calls.append(args)
        return self.run(args)


def _publish(
    monkeypatch: pytest.MonkeyPatch,
    library: SimpleNamespace,
    source: Path,
    target: Path,
    *,
    system: str = "linux",
    machine: str = "x86_64",
    pointer_size: int = 8,
    windows: bool = False,
    publish: Callable[[Path, Path], None] | None = None,
) -> None:
    def load(name: None, *, use_errno: bool) -> SimpleNamespace:
        assert name is None and use_errno and not windows
        return library

    def sizeof(value: type[object]) -> int:
        assert value is ctypes.c_void_p
        return pointer_size

    previous_errno = ctypes.set_errno(errno.EIO)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(proof, "sys", SimpleNamespace(platform=system))
            patch.setattr(proof, "os", SimpleNamespace(
                name="nt" if windows else "posix", fsencode=os.fsencode, rename=os.rename,
                strerror=os.strerror,
            ))
            patch.setattr(platform, "machine", lambda: machine)
            patch.setattr(ctypes, "sizeof", sizeof)
            patch.setattr(ctypes, "CDLL", load)
            (publish or proof._publish_receipt)(source, target)
    finally:
        ctypes.set_errno(previous_errno)


def test_linux_prefers_libc_renameat2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rename = _NativeCall(lambda _: 0)
    syscall = _NativeCall(lambda _: 0)
    source, target = tmp_path / "stage", tmp_path / "receipt"
    _publish(
        monkeypatch, SimpleNamespace(renameat2=rename, syscall=syscall), source, target,
        machine="unknown",
    )
    assert rename.calls == [(-100, os.fsencode(source), -100, os.fsencode(target), 1)]
    assert rename.argtypes == RENAMEAT2_TYPES
    assert rename.restype is ctypes.c_int
    assert not syscall.calls


@pytest.mark.parametrize(("machine", "pointer_size", "number"), [
    ("x86_64", 8, 316), ("aarch64", 8, 276), ("i686", 4, 353),
])
def test_syscall_publishes_the_original_receipt_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str, pointer_size: int, number: int,
) -> None:
    path, target = tmp_path / "receipt.jsonl", tmp_path / "target"
    original = proof._publish_receipt
    published: list[tuple[Path, os.stat_result, bytes]] = []

    def rename(args: Arguments) -> int:
        staged, destination = args[2], args[4]
        assert isinstance(staged, bytes) and isinstance(destination, bytes)
        source = Path(os.fsdecode(staged))
        published.append((source, source.stat(), source.read_bytes()))
        source.rename(os.fsdecode(destination))
        return 0

    syscall = _NativeCall(rename)

    def publish(source: Path, destination: Path) -> None:
        _publish(
            monkeypatch, SimpleNamespace(syscall=syscall), source, destination,
            machine=machine, pointer_size=pointer_size, publish=original,
        )

    monkeypatch.setattr(proof, "_publish_receipt", publish)
    receipt = proof.Receipt(path, tmp_path, [target], "files")
    try:
        [(source, before, header_bytes)] = published
        after = path.stat()
        assert syscall.calls == [(number, -100, os.fsencode(source), -100, os.fsencode(path), 1)]
        assert syscall.argtypes == (ctypes.c_long, *RENAMEAT2_TYPES)
        assert syscall.restype is ctypes.c_long
        assert not source.exists()
        assert before.st_nlink == after.st_nlink == 1
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        assert path.read_bytes() == header_bytes
        assert json.loads(header_bytes) == {
            "schema": proof.SCHEMA, "version": 1, "kind": "header",
            "root": str(proof.absolute(tmp_path)), "targets": [str(proof.absolute(target))],
            "producer": "files", "file_identity": [before.st_dev, before.st_ino],
        }
    finally:
        receipt.finish("success")


@pytest.mark.parametrize("error", [errno.EEXIST, errno.ENOSYS, errno.ENOTSUP, 0])
def test_syscall_failure_preserves_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int,
) -> None:
    def fail(_: Arguments) -> int:
        ctypes.set_errno(error)
        return -1

    source, target = tmp_path / "stage", tmp_path / "receipt"
    source.write_bytes(b"unpublished")
    before = None
    if error == errno.EEXIST:
        target.write_bytes(b"foreign receipt")
        before = target.stat()
    syscall = _NativeCall(fail)
    with pytest.raises(FileExistsError if before is not None else OSError) as caught:
        _publish(monkeypatch, SimpleNamespace(syscall=syscall), source, target)
    assert caught.value.errno == (error or errno.ENOTSUP)
    assert caught.value.filename == (str(target) if error else None)
    assert source.read_bytes() == b"unpublished"
    assert syscall.calls == [(316, -100, os.fsencode(source), -100, os.fsencode(target), 1)]
    if before is not None:
        assert target.stat().st_ino == before.st_ino
        assert target.read_bytes() == b"foreign receipt"
    else:
        assert not target.exists()


@pytest.mark.parametrize(("machine", "pointer_size", "has_syscall"), [
    ("sparc64", 8, True), ("x86_64", 4, True), ("x86_64", 8, False),
])
def test_unverified_syscall_is_never_invoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str, pointer_size: int, has_syscall: bool,
) -> None:
    syscall = _NativeCall(lambda _: 0)
    library = SimpleNamespace(syscall=syscall) if has_syscall else SimpleNamespace()
    source, target = tmp_path / "stage", tmp_path / "receipt"
    with pytest.raises(OSError, match="Atomic no-replace receipt publication is unavailable") as caught:
        _publish(monkeypatch, library, source, target, machine=machine, pointer_size=pointer_size)
    assert caught.value.errno == errno.ENOTSUP
    assert not syscall.calls


def test_macos_uses_exclusive_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rename = _NativeCall(lambda _: 0)
    source, target = tmp_path / "stage", tmp_path / "receipt"
    _publish(monkeypatch, SimpleNamespace(renamex_np=rename), source, target, system="darwin")
    assert rename.calls == [(os.fsencode(source), os.fsencode(target), 0x00000004)]
    assert rename.argtypes == (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    assert rename.restype is ctypes.c_int


def test_windows_uses_os_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = tmp_path / "stage", tmp_path / "receipt"
    source.write_bytes(b"staged receipt")
    _publish(monkeypatch, SimpleNamespace(), source, target, system="win32", windows=True)
    assert not source.exists()
    assert target.read_bytes() == b"staged receipt"
