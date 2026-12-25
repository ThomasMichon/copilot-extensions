"""Native SHA-256 integrity, refusal priority and exact handle lifetime."""
from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from types import SimpleNamespace

import local_install_hash as hashing
import pytest


class ObservedBCrypt(hashing._BCrypt):
    def __init__(self) -> None:
        super().__init__()
        self.failures: list[str] = []
        self.algorithms: set[int] = set()
        self.hashes: set[int] = set()
        self.calls: list[str] = []

    def call(self, name: str, *arguments: object) -> None:
        self.calls.append(name)
        if self.failures and name == self.failures[0]:
            self.failures.pop(0)
            raise OSError(f"injected {name}")
        super().call(name, *arguments)

    def open(self) -> int:
        handle = super().open()
        self.algorithms.add(handle)
        return handle

    def create(self, algorithm: int) -> int:
        handle = super().create(algorithm)
        self.hashes.add(handle)
        return handle

    def duplicate(self, source: int) -> int:
        handle = super().duplicate(source)
        self.hashes.add(handle)
        return handle

    def destroy(self, handle: int) -> None:
        super().destroy(handle)
        self.hashes.remove(handle)

    def close(self, handle: int) -> None:
        super().close(handle)
        self.algorithms.remove(handle)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[ObservedBCrypt]:
    if sys.platform != "win32":
        pytest.skip("actual Windows BCrypt controls")
    observed = ObservedBCrypt()
    monkeypatch.setattr(hashing, "_BCrypt", lambda: observed)
    try:
        yield observed
    finally:
        observed.failures.clear()
        for handle in tuple(observed.hashes):
            observed.destroy(handle)
        for handle in tuple(observed.algorithms):
            observed.close(handle)
        assert not observed.hashes and not observed.algorithms


@pytest.mark.parametrize("data,expected", [
    (b"", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    (b"abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
    (b"a" * 1000000, "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"),
    (bytes(range(256)) * 515, None),
])
def test_native_vectors_chunking_and_non_destructive_digest(
    api: ObservedBCrypt, data: bytes, expected: str | None,
) -> None:
    expected = expected or hashlib.sha256(data).hexdigest()
    for chunk in (1, 511, 65536, 1048576):
        if chunk == 1 and len(data) > 200000:
            continue
        with hashing.sha256(lambda: None) as digest:
            for position in range(0, len(data), chunk):
                digest.update(data[position:position + chunk])
            assert digest.digest().hex() == expected
            assert digest.digest().hex() == expected
            digest.update(b"\0tail")
            assert digest.digest() == hashlib.sha256(data + b"\0tail").digest()
        assert not api.algorithms and not api.hashes


@pytest.mark.parametrize("failure", [
    "BCryptOpenAlgorithmProvider", "BCryptCreateHash", "BCryptHashData",
    "BCryptDuplicateHash", "BCryptFinishHash", "BCryptDestroyHash",
    "BCryptCloseAlgorithmProvider",
])
def test_native_failure_is_not_accepted(api: ObservedBCrypt, failure: str) -> None:
    api.failures = [failure]
    with pytest.raises(OSError, match=f"injected {failure}"), hashing.sha256(lambda: None) as digest:
        digest.update(b"binary\0fixture")
        digest.digest()
    assert not api.failures and not api.hashes
    if failure == "BCryptCloseAlgorithmProvider":
        assert len(api.algorithms) == 1
        api.close(next(iter(api.algorithms)))
    assert not api.algorithms


def test_primary_refusal_survives_cleanup_failure(api: ObservedBCrypt) -> None:
    api.failures = ["BCryptHashData", "BCryptDestroyHash"]
    with (
        pytest.raises(OSError, match="injected BCryptHashData") as error,
        hashing.sha256(lambda: None) as digest,
    ):
        digest.update(b"unaccepted")
    assert any("injected BCryptDestroyHash" in note for note in getattr(error.value, "__notes__", []))
    assert len(api.hashes) == 1 and len(api.algorithms) == 1
    # The fixture owns the unreleased native handles, not a fictional successful close.


def test_expired_work_still_releases_native_handles(api: ObservedBCrypt) -> None:
    expired = False

    def check() -> None:
        if expired:
            raise TimeoutError("original work deadline")

    with pytest.raises(TimeoutError, match="original work deadline"), hashing.sha256(check) as digest:
        digest.update(b"before deadline")
        expired = True
        digest.digest()
    assert not api.hashes and not api.algorithms
    assert api.calls[-2:] == ["BCryptDestroyHash", "BCryptCloseAlgorithmProvider"]


def test_real_native_failure_status_is_visible(api: ObservedBCrypt) -> None:
    with pytest.raises(OSError, match="BCryptHashData failed with NTSTATUS 0x"):
        api.call("BCryptHashData", None, b"invalid handle", 14, 0)
    assert not api.hashes and not api.algorithms


def test_independent_states_close_without_affecting_each_other(api: ObservedBCrypt) -> None:
    with hashing.sha256(lambda: None) as first:
        first.update(b"first")
        with hashing.sha256(lambda: None) as second:
            second.update(b"second")
            assert first.digest() == hashlib.sha256(b"first").digest()
            assert second.digest() == hashlib.sha256(b"second").digest()
        first.update(b" tail")
        assert first.digest() == hashlib.sha256(b"first tail").digest()
    assert not api.hashes and not api.algorithms
    with pytest.raises(ValueError, match="closed"):
        first.digest()


def test_non_windows_uses_stdlib_without_native_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> None:
        raise AssertionError("Windows API loaded off Windows")

    monkeypatch.setattr(hashing, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(hashing, "_BCrypt", unavailable)
    with hashing.sha256(lambda: None) as digest:
        digest.update(b"ordinary\0bytes")
        assert digest.digest() == hashlib.sha256(b"ordinary\0bytes").digest()


def test_windows_denial_never_switches_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied() -> None:
        raise PermissionError("native provider denied")

    monkeypatch.setattr(hashing, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(hashing, "_BCrypt", denied)
    with pytest.raises(PermissionError, match="native provider denied"), hashing.sha256(lambda: None):
        pytest.fail("native denial was bypassed")
