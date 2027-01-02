"""Use real private IPC to qualify a disposable unpublished preparation peer."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Literal, Protocol

import pytest
from agent_procutil._daemon_instance_identity import path_identity
from agent_procutil._short_runtime_slot import short_runtime_name
from single_instance_lease import AlreadyRunningError, SingleInstance
from zdd.private_protocol import Channel, Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from agent_vault import (
    cache_machine,
    cache_protection,
    cache_recovery,
    config,
    service_generation,
    serving_context,
)
from agent_vault import service_cooperative_preparation as preparation
from agent_vault.cache import CACHE_DIR_ENV, CACHE_ENABLE_ENV, PersistentCache
from agent_vault.cache_dpapi import CacheProtectionError
from agent_vault.service_handoff import peer_identity


class Listener(Protocol):
    def accept(self, deadline: Deadline, *, expected: PeerIdentity) -> GuardedChannel: ...
    def close(self) -> None: ...


@contextmanager
def native_channel(
    root: Path,
    peer: PeerIdentity,
    deadline: Deadline,
) -> Iterator[tuple[GuardedChannel, GuardedChannel]]:
    listener: Listener
    if os.name == "nt":
        from zdd.private_windows import WindowsListener, connect

        address = rf"\\.\pipe\vault-prepare-{uuid.uuid4().hex}"
        listener = WindowsListener(address)

        def dial() -> GuardedChannel:
            return connect(address, peer, deadline)
    else:
        from zdd.private_unix import UnixListener
        from zdd.private_unix import connect as connect_unix

        address_path = root / "prepare.sock"
        listener = UnixListener(address_path)

        def dial() -> GuardedChannel:
            return connect_unix(address_path, peer, deadline)

    with closing(listener), ThreadPoolExecutor(max_workers=1) as worker:

        def accept() -> GuardedChannel:
            return listener.accept(deadline, expected=peer)

        accepted = worker.submit(accept)
        with closing(dial()) as caller, closing(accepted.result(timeout=3)) as candidate:
            yield caller, candidate


@pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="native authenticated IPC")
@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "foreign_peer",
        "wrong_installation",
        "wrong_slot",
        "wrong_scope",
        "wrong_context",
        "no_primary",
        "missing_cipher",
        "unreadable",
        "disabled_during_read",
        "root_changed_during_read",
        "removed_during_read",
        "replaced_during_read",
        "removed_key_during_read",
        "replaced_key_during_read",
        "keyless_primary",
        "changed_selection",
        "same_generation_other_slot",
        "compact_slot",
        "expired",
        "legacy_peer",
        "replayed_reply",
    ],
)
def test_private_preparation_keeps_incumbent_intact(
    case: str,
    hermetic_vault_ipc: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = hermetic_vault_ipc / "run"
    logical_slot = "1.2+fixture" if case == "compact_slot" else "selected"
    slot_name = short_runtime_name(logical_slot) if case == "compact_slot" else logical_slot
    slot = root / "versions" / slot_name
    marker = slot / ".runtime-bootstrap" / "runtime-generation"
    marker.parent.mkdir(parents=True)
    generation = "a" * 32
    marker.write_text(generation, encoding="ascii")
    selector = root / "current-version"
    selector.write_text(logical_slot, encoding="ascii")
    if case == "compact_slot":
        (slot / ".runtime-slot-ownership.json").write_text(
            json.dumps(
                {
                    "schema": "copilot-extensions.runtime-slot-ownership",
                    "version": 1,
                    "runtime": {"version": logical_slot, "root": str(slot)},
                }
            ),
            encoding="utf-8",
        )
    if case == "same_generation_other_slot":
        other = root / "versions" / "different" / ".runtime-bootstrap"
        other.mkdir(parents=True)
        (other / "runtime-generation").write_text(generation, encoding="ascii")
    route = root / "endpoint.json"
    route.write_bytes(b'{"fixture":"incumbent"}')
    primary = root / "primary"
    alternate = root / "alternate"
    for location in (primary, alternate):
        location.mkdir()
        (location / "credential-cache.enc").write_bytes(b"fixture-encrypted-store")
        (location / "credential-cache.key").write_bytes(b"fixture-key")
    cache_file = primary / "credential-cache.enc"
    key_file = primary / "credential-cache.key"

    monkeypatch.setenv(config.INSTALLATION_ID_ENV, "fixture")
    monkeypatch.setenv(CACHE_ENABLE_ENV, "1")
    monkeypatch.setenv(CACHE_DIR_ENV, str(root))
    monkeypatch.setattr(config, "home_dir", lambda: root)
    monkeypatch.setattr(service_generation, "home_dir", lambda: root)
    monkeypatch.setattr(service_generation, "PROCESS_SLOT", slot)
    monkeypatch.setattr(service_generation, "PROCESS_GENERATION", generation)
    selected = alternate if case == "wrong_scope" else primary
    monkeypatch.setattr(cache_recovery, "selected_cache", lambda _root: (selected, None))
    monkeypatch.setattr(cache_recovery, "source_key", lambda path: path.name)
    instance = PersistentCache(root)
    monkeypatch.setattr(serving_context, "get_cache", lambda: instance)
    context: Literal["windows-interactive", "unix-user"] = (
        "windows-interactive" if os.name == "nt" else "unix-user"
    )
    monkeypatch.setattr(serving_context, "_native_context", lambda: context)
    reads = []
    opened = []
    cancelled = Event()
    original_read = cache_machine._read

    def observe_read(path: Path, *, expected: tuple[int, int, int, int, int]) -> bytes:
        opened.append(path)
        return original_read(path, expected=expected)

    monkeypatch.setattr(cache_machine, "_read", observe_read)

    class Cipher:
        def decrypt(self, raw: bytes) -> bytes:
            reads.append((instance._base_dir, raw))
            if case == "disabled_during_read":
                monkeypatch.setenv(CACHE_ENABLE_ENV, "0")
            elif case == "root_changed_during_read":
                monkeypatch.setenv(CACHE_DIR_ENV, str(alternate))
            elif case == "removed_during_read":
                cache_file.unlink()
            elif case == "replaced_during_read":
                replacement = primary / "replacement"
                replacement.write_bytes(b"different-fixture-store")
                replacement.replace(cache_file)
            elif case == "removed_key_during_read":
                key_file.unlink()
            elif case == "replaced_key_during_read":
                replacement = primary / "key-replacement"
                replacement.write_bytes(b"different-fixture-key")
                replacement.replace(key_file)
            elif case in {"changed_selection", "same_generation_other_slot"}:
                selector.write_text("different", encoding="ascii")
            elif case == "expired":
                cancelled.set()
            return b"not-json" if case == "unreadable" else b'{"v":1,"entries":{}}'

    def get_cipher(*, readonly: bool, read_key: Callable[[Path], bytes]) -> Cipher | None:
        assert readonly
        if case == "missing_cipher":
            return None
        if case != "keyless_primary":
            assert read_key(instance._key_file) == b"fixture-key"
        return Cipher()

    monkeypatch.setattr(instance, "_get_fernet", get_cipher)
    monkeypatch.setattr(cache_machine, "read_store", lambda *_: pytest.fail("replica was read"))
    monkeypatch.setattr(instance, "_write_key", lambda *_: pytest.fail("primary key was written"))
    if case == "no_primary":
        cache_file.unlink()
    if case == "keyless_primary":
        key_file.unlink()
    peer = peer_identity(os.getpid())
    claimed_context: Literal["windows-interactive", "unix-user"] = context
    if case == "wrong_context":
        claimed_context = (
            "unix-user" if context == "windows-interactive" else "windows-interactive"
        )
    target = preparation.PreparationTarget(
        PeerIdentity(peer.pid + 1, peer.start_time, peer.principal)
        if case == "foreign_peer"
        else peer,
        "foreign" if case == "wrong_installation" else "fixture",
        generation,
        ("bad", "file") if case == "wrong_slot" else path_identity(slot),
        claimed_context,
        (root.name, primary.name),
    )
    incumbent = SingleInstance(root, service="fixture-writer")
    incumbent.acquire()
    writer_before = incumbent.held_file_identity()
    deadline = Deadline(3, cancelled=cancelled)
    receipt: dict[str, object] = {}

    def capture(channel: Channel, frame: dict[str, object], expiry: Deadline) -> None:
        if frame.get("readable_primary") is True:
            receipt.update(frame)
        write_frame(channel, frame, expiry)

    def respond(channel: GuardedChannel) -> bool:
        with closing(channel):
            if case == "legacy_peer":
                read_frame(channel, deadline)
                return False
            return preparation.respond(channel, peer, target, deadline)

    def replay(channel: GuardedChannel) -> None:
        with closing(channel):
            assert read_frame(channel, deadline)["challenge"] != receipt["challenge"]
            write_frame(channel, receipt, deadline)

    try:
        if case == "replayed_reply":
            monkeypatch.setattr(preparation, "write_frame", capture)
        with native_channel(root, peer, deadline) as (caller, candidate):
            if case == "foreign_peer":
                assert not preparation.prepare(caller, target, deadline)
            else:
                with ThreadPoolExecutor(max_workers=1) as worker:
                    response = worker.submit(respond, candidate)
                    expected = case in {
                        "ready",
                        "replayed_reply",
                        "keyless_primary",
                        "compact_slot",
                    }
                    assert preparation.prepare(caller, target, deadline) is expected
                    assert response.result(timeout=3) is expected
        if case == "replayed_reply":
            with native_channel(root, peer, deadline) as (caller, candidate):
                with ThreadPoolExecutor(max_workers=1) as worker:
                    replayed = worker.submit(replay, candidate)
                    assert not preparation.prepare(caller, target, deadline)
                    replayed.result(timeout=3)
        if case in {
            "foreign_peer",
            "wrong_installation",
            "wrong_slot",
            "missing_cipher",
            "legacy_peer",
        }:
            assert reads == []
        if case in {"wrong_scope", "wrong_context"}:
            assert opened == []
            assert reads == []
        if case == "root_changed_during_read":
            assert opened == [cache_file, key_file]
        if case == "ready":
            assert reads == [(primary, b"fixture-encrypted-store")]
        assert route.read_bytes() == b'{"fixture":"incumbent"}'
        assert incumbent.held_file_identity() == writer_before
        with pytest.raises(AlreadyRunningError):
            SingleInstance(root, service="fixture-writer").acquire()
    finally:
        incumbent.release()


@pytest.mark.parametrize("descriptor_changes", [False, True])
def test_bound_read_compares_ctime_only_within_the_same_stat_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    descriptor_changes: bool,
) -> None:
    primary = tmp_path / "fixture-primary"
    primary.write_bytes(b"fixture-encrypted-store")
    expected = cache_machine.file_stamp(primary.lstat())
    actual_fstat = os.fstat
    reads = 0

    def fstat(descriptor: int) -> SimpleNamespace:
        nonlocal reads
        info = actual_fstat(descriptor)
        reads += 1
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_size=info.st_size,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=expected[4] + (reads if descriptor_changes else 1),
        )

    monkeypatch.setattr(os, "fstat", fstat)
    if descriptor_changes:
        with pytest.raises(CacheProtectionError, match="changed while reading"):
            cache_machine._read(primary, expected=expected)
    else:
        assert cache_machine._read(primary, expected=expected) == b"fixture-encrypted-store"


@pytest.mark.parametrize("replace_key", [False, True])
def test_scoped_primary_revalidates_the_fernet_key_used_by_the_real_cipher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_key: bool,
) -> None:
    pytest.importorskip("Cryptodome")
    from agent_vault.protected_crypto import Fernet

    root = tmp_path / "synthetic-cache"
    root.mkdir()
    key_path = root / "credential-cache.key"
    primary = root / "credential-cache.enc"
    fixture_key = Fernet.generate_key()
    key_path.write_bytes(fixture_key)
    primary.write_bytes(Fernet(fixture_key).encrypt(b'{"v":1,"entries":{}}'))
    monkeypatch.setenv(CACHE_ENABLE_ENV, "1")
    monkeypatch.setattr(cache_recovery, "selected_cache", lambda _root: (root, None))
    monkeypatch.setattr(cache_recovery, "source_key", lambda selected: selected.name)
    original_decrypt = Fernet.decrypt
    reads = []

    def decrypt(cipher: Fernet, encrypted: bytes | str) -> bytes:
        plaintext = original_decrypt(cipher, encrypted)
        reads.append(True)
        if replace_key:
            replacement = root / "replacement"
            replacement.write_bytes(Fernet.generate_key())
            replacement.replace(key_path)
        return plaintext

    monkeypatch.setattr(Fernet, "decrypt", decrypt)
    scope = (root.name, root.name)
    assert cache_protection.inspect_scoped_primary(
        PersistentCache(root),
        expected_scope=scope,
    ) == (None if replace_key else scope)
    assert reads == [True]
