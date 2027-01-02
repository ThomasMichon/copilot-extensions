"""Disposable proof of the prepare-to-commit boundary, with no live Vault."""

from __future__ import annotations

import os
import socket
import sys
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Literal, Protocol

import pytest
from single_instance_lease import AlreadyRunningError, SingleInstance
from zdd.private_protocol import Channel, Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_receiver import GuardedChannel

from agent_vault import cache_protection, cache_recovery, serving_context
from agent_vault import service_cooperative_transfer as transfer
from agent_vault.cache import CACHE_ENABLE_ENV, PersistentCache
from agent_vault.rendezvous import Endpoint
from agent_vault.service_handoff import peer_identity


class FixtureOwner:
    """Uses the actual writer lease; the only route is a file in the fixture."""

    def __init__(
        self,
        root: Path,
        incumbent: transfer.Observation,
        candidate: transfer.Candidate,
    ) -> None:
        self.incoming, self.original = candidate, incumbent
        self.route = root / "route"
        self.route.write_text(incumbent.route.to_spec(), encoding="ascii")
        self.incumbent_lease = SingleInstance(root, service="fixture-writer")
        self.incoming_lease = SingleInstance(root, service="fixture-writer")
        self.incumbent_lease.acquire()
        self.identity = self.incumbent_lease.held_file_identity()
        self.observed = incumbent
        self.fail: str | None = None
        self.trace: list[str] = []
        self.locked = False
        self.cancelled = Event()
        self.recovery_cancelled = Event()
        self.recovery: Deadline | None = None
        self.transfer_attempt: str | None = None

    @contextmanager
    def fence(self, deadline: Deadline) -> Iterator[None]:
        deadline.remaining()
        assert not self.locked
        self.locked = True
        try:
            yield
        except RuntimeError:
            if self.fail != "suppressed_publish_error":
                raise
        finally:
            self.locked = False

    def snapshot(self) -> transfer.Observation:
        assert self.route.read_text(encoding="ascii") == self.observed.route.to_spec()
        return self.observed

    def observe(self, deadline: Deadline) -> transfer.Observation:
        deadline.remaining()
        if deadline is self.recovery:
            assert self.locked
            if self.fail == "stalled_before_restore" or (
                self.fail == "stalled_after_restore" and self.trace[-1] == "restore"
            ):
                self.recovery_cancelled.set()
        observed = self.snapshot()
        if self.fail in {
            "transient_transfer_contradiction",
            "transient_read_contradiction",
            "late_transfer_contradiction",
            "late_read_contradiction",
        } and (
            observed.writer == self.incoming.peer and observed.admitted == self.original.writer
        ):
            self.observed = replace(observed, admitted=None)
            if self.fail in {"late_transfer_contradiction", "late_read_contradiction"}:
                self.cancelled.set()
        return observed

    def authorize(
        self,
        incumbent: transfer.Observation,
        successor: transfer.Candidate,
        deadline: Deadline,
    ) -> bool:
        assert self.locked
        deadline.remaining()
        return (
            self.fail != "no_consent" and incumbent == self.original and successor == self.incoming
        )

    def transfer_writer(self, attempt_id: str, deadline: Deadline) -> bool:
        assert self.locked
        deadline.remaining()
        self.trace.append("transfer")
        self.transfer_attempt = attempt_id
        assert self.observed == self.original
        with pytest.raises(AlreadyRunningError):
            self.incoming_lease.acquire(expected_file_identity=self.identity)
        self.incumbent_lease.release()
        if self.fail in {"vacant", "unknown_writer"}:
            writer: Literal["vacant"] | None = "vacant" if self.fail == "vacant" else None
            self.observed = replace(self.observed, writer=writer, admitted=None)
            return False
        self.incoming_lease.acquire(expected_file_identity=self.identity)
        admitted = (
            self.original.admitted
            if self.fail
            in {
                "contradictory",
                "transient_transfer_contradiction",
                "late_transfer_contradiction",
            }
            else None
        )
        if self.fail == "unknown_admission":
            admitted = "unknown"
        self.observed = replace(self.observed, writer=self.incoming.peer, admitted=admitted)
        if self.fail == "transfer_raises":
            raise RuntimeError("fixture failure after transfer")
        if self.fail == "transfer_cancelled":
            self.cancelled.set()
        return self.fail not in {
            "transfer",
            "rollback_unknown",
            "stalled_before_restore",
            "stalled_after_restore",
        }

    def read_primary(
        self,
        candidate: transfer.Candidate,
        attempt_id: str,
        deadline: Deadline,
    ) -> transfer.PrimaryRead | None:
        assert self.locked and self.observed.admitted is None
        deadline.remaining()
        assert self.incoming_lease.held_file_identity() == self.identity
        assert self.transfer_attempt == attempt_id
        self.trace.append("read-primary")
        if self.fail in {"transient_read_contradiction", "late_read_contradiction"}:
            self.observed = replace(self.observed, admitted=self.original.admitted)
        if self.fail == "foreign_read":
            candidate = replace(candidate, cache_scope=("another", "cache"))
        read_attempt = "previous-attempt" if self.fail == "stale_read" else attempt_id
        return transfer.PrimaryRead(candidate, read_attempt, self.fail != "missing_primary", True)

    def publish_route(self, deadline: Deadline) -> bool:
        assert self.locked
        deadline.remaining()
        self.trace.append("publish")
        assert self.incoming_lease.held_file_identity() == self.identity
        assert self.observed.admitted is None
        self.route.write_text(self.incoming.endpoint.to_spec(), encoding="ascii")
        self.observed = replace(
            self.observed,
            route=self.incoming.endpoint,
            admitted=self.incoming.peer if self.fail == "early_admit" else None,
        )
        if self.fail == "suppressed_publish_error":
            raise RuntimeError("fixture lost publication response")
        return self.fail != "publication_receipt"

    def open_admission(self, deadline: Deadline) -> bool:
        assert self.locked
        deadline.remaining()
        assert self.observed.route == self.incoming.endpoint and self.observed.admitted is None
        self.trace.append("admit")
        self.observed = replace(self.observed, admitted=self.incoming.peer)
        return True

    def restore_incumbent(self, deadline: Deadline) -> bool:
        assert self.locked
        if self.recovery is not None:
            assert deadline is self.recovery
        deadline.remaining()
        self.trace.append("restore")
        if self.fail == "rollback_unknown":
            return False
        self.incoming_lease.release()
        self.incumbent_lease.acquire(expected_file_identity=self.identity)
        self.observed = self.original
        return True


class Listener(Protocol):
    def accept(self, deadline: Deadline, *, expected: PeerIdentity) -> GuardedChannel: ...
    def close(self) -> None: ...


@pytest.mark.parametrize("disable_during_read", [False, True])
def test_scoped_primary_pins_the_store_during_selection_aba(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disable_during_read: bool,
) -> None:
    root, original, alternate = (tmp_path / name for name in ("configured", "a", "b"))
    for path in (original, alternate):
        path.mkdir()
        (path / "credential-cache.enc").write_bytes(b"fixture")
    selected = original
    reads = []
    monkeypatch.setenv("AGENT_VAULT_CACHE_DIR", str(root))
    monkeypatch.setenv(CACHE_ENABLE_ENV, "1")
    monkeypatch.setattr(cache_recovery, "selected_cache", lambda _root: (selected, None))
    monkeypatch.setattr(cache_recovery, "source_key", lambda path: path.name)
    instance = PersistentCache(root)
    monkeypatch.setattr(instance, "_crypto_available", lambda: True)

    def read(*, readonly: bool, strict: bool, require_primary: bool) -> dict[str, object]:
        nonlocal selected
        assert readonly and strict and require_primary
        selected = alternate
        try:
            instance._refresh_selection()
            reads.append(instance._base_dir)
            if disable_during_read:
                monkeypatch.setenv(CACHE_ENABLE_ENV, "0")
            return {"v": 1, "entries": {}}
        finally:
            selected = original

    monkeypatch.setattr(instance, "_read_selected_store", read)
    expected = ("unreadable", None) if disable_during_read else ("readable", ("configured", "a"))
    assert cache_protection.inspect_scoped_primary(instance) == expected
    assert reads == [original]
    assert not instance._store_pinned


@pytest.mark.parametrize("result", ["no_decryption", "decrypted", "removed_during_read"])
def test_scoped_primary_never_attests_a_synthesized_empty_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: str,
) -> None:
    root = tmp_path / "cache"
    root.mkdir()
    primary = root / "credential-cache.enc"
    primary.write_bytes(b"fixture")
    (root / "credential-cache.key").write_bytes(b"fixture")
    monkeypatch.setenv(CACHE_ENABLE_ENV, "1")
    monkeypatch.setattr(cache_recovery, "selected_cache", lambda _root: (root, None))
    monkeypatch.setattr(cache_recovery, "source_key", lambda path: path.name)
    instance = PersistentCache(root)
    decrypted = []

    class Cipher:
        def decrypt(self, raw: bytes) -> bytes:
            decrypted.append(raw)
            if result == "removed_during_read":
                primary.unlink()
            return b'{"v":1,"entries":{}}'

    monkeypatch.setattr(
        instance,
        "_get_fernet",
        lambda **_: None if result == "no_decryption" else Cipher(),
    )
    actual = cache_protection.inspect_scoped_primary(instance)
    assert actual == (
        ("readable", ("cache", "cache")) if result == "decrypted" else ("unreadable", None)
    )
    assert decrypted == ([] if result == "no_decryption" else [b"fixture"])


@pytest.mark.parametrize("windows", [False, True])
def test_alias_cannot_be_a_distinct_route(tmp_path: Path, windows: bool) -> None:
    context: Literal["windows-interactive", "unix-user"]
    if windows:
        transport = "pipe"
        original, candidate_address = r"\\.\pipe\Vault-Fixture", r"\\.\pipe\VAULT-fixture"
        context = "windows-interactive"
    else:
        transport = "unix"
        original, candidate_address = "/tmp/vault.sock", "/tmp//vault.sock"
        context = "unix-user"
    incumbent = PeerIdentity(123, "41", "fixture")
    peer = PeerIdentity(124, "44", "fixture")
    route = Endpoint(transport, original, incumbent.pid)
    candidate = transfer.Candidate(
        peer,
        Endpoint(transport, candidate_address, peer.pid),
        "new",
        "selection",
        context,
        ("device", "inode"),
        ("configured", "selected"),
    )
    initial = transfer.Observation(route, incumbent, incumbent, candidate.selection)
    owner = FixtureOwner(tmp_path, initial, candidate)
    try:
        with pytest.raises(ValueError, match="distinct bound peers"):
            transfer.CooperativeTransfer(initial, candidate, owner, Deadline(1))
        assert owner.trace == [] and owner.snapshot() == initial
    finally:
        owner.incumbent_lease.release()


@contextmanager
def native_channel(
    root: Path,
    peer: PeerIdentity,
    deadline: Deadline,
) -> Iterator[tuple[GuardedChannel, GuardedChannel]]:
    listener: Listener
    if os.name == "nt":
        from zdd.private_windows import WindowsListener, connect

        address = rf"\\.\pipe\vault-candidate-{uuid.uuid4().hex}"
        listener = WindowsListener(address)

        def dial() -> GuardedChannel:
            return connect(address, peer, deadline)
    else:
        from zdd.private_unix import UnixListener
        from zdd.private_unix import connect as connect_unix

        address_path = root / "candidate.sock"
        listener = UnixListener(address_path)

        def dial() -> GuardedChannel:
            return connect_unix(address_path, peer, deadline)

    with closing(listener), ThreadPoolExecutor(max_workers=1) as worker:

        def accept() -> GuardedChannel:
            return listener.accept(deadline, expected=peer)

        accepted = worker.submit(accept)
        with closing(dial()) as client, closing(accepted.result(timeout=3)) as server:
            yield client, server


@pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="native authenticated IPC")
@pytest.mark.parametrize(
    ("case", "expected", "operations"),
    [
        ("ready", "committed", ["transfer", "read-primary", "publish", "admit"]),
        ("legacy", "refused", []),
        ("unreadable", "refused", []),
        ("empty", "refused", []),
        ("wrong_slot", "refused", []),
        ("wrong_endpoint", "refused", []),
        ("wrong_cache", "refused", []),
        ("expired", "refused", []),
        ("abort", "refused", []),
        ("abort_while_staging", "refused", []),
        ("replayed_prepare", "refused", []),
        ("no_consent", "refused", []),
        ("changed_selection", "refused", []),
        pytest.param(
            "hardlink_alias",
            "refused",
            [],
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Unix socket hard link"),
        ),
        ("transfer", "aborted", ["transfer", "restore"]),
        ("transfer_raises", "aborted", ["transfer", "restore"]),
        ("transfer_cancelled", "aborted", ["transfer", "restore"]),
        ("vacant", "aborted", ["transfer", "restore"]),
        ("unknown_writer", "unconfirmed", ["transfer"]),
        ("rollback_unknown", "unconfirmed", ["transfer", "restore"]),
        ("stalled_before_restore", "unconfirmed", ["transfer"]),
        ("stalled_after_restore", "unconfirmed", ["transfer", "restore"]),
        ("contradictory", "unconfirmed", ["transfer"]),
        ("transient_transfer_contradiction", "unconfirmed", ["transfer"]),
        ("transient_read_contradiction", "unconfirmed", ["transfer", "read-primary"]),
        ("late_transfer_contradiction", "unconfirmed", ["transfer"]),
        ("late_read_contradiction", "unconfirmed", ["transfer", "read-primary"]),
        ("unknown_admission", "unconfirmed", ["transfer"]),
        ("missing_primary", "aborted", ["transfer", "read-primary", "restore"]),
        ("foreign_read", "aborted", ["transfer", "read-primary", "restore"]),
        ("stale_read", "aborted", ["transfer", "read-primary", "restore"]),
        ("early_admit", "unconfirmed", ["transfer", "read-primary", "publish"]),
        ("publication_receipt", "unconfirmed", ["transfer", "read-primary", "publish"]),
        ("suppressed_publish_error", "unconfirmed", ["transfer", "read-primary", "publish"]),
    ],
)
def test_private_prepare_to_commit(
    case: str,
    expected: str,
    operations: list[str],
    hermetic_vault_ipc: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    root = hermetic_vault_ipc / "run"
    server = peer_identity(os.getpid())
    incumbent = PeerIdentity(server.pid + 1, server.start_time, server.principal)
    context: Literal["windows-interactive", "unix-user"]
    if os.name == "nt":
        transport = "pipe"
        first, second = r"\\.\pipe\fixture-original", r"\\.\pipe\fixture-candidate"
        context = "windows-interactive"
    else:
        transport = "unix"
        first, second = str(root / "old.sock"), str(root / "next.sock")
        context = "unix-user"
        for address in (first, second):
            listener = socket.socket(getattr(socket, "AF_UNIX"))
            request.addfinalizer(listener.close)
            listener.bind(address)
            listener.listen(1)
    original_endpoint = Endpoint(transport, first, incumbent.pid, installation_id="fixture")
    candidate = transfer.Candidate(
        server,
        Endpoint(transport, second, server.pid, installation_id="fixture"),
        "new-generation",
        "selection-revision",
        context,
        ("device", "inode"),
        ("configured", "selected"),
    )
    initial = transfer.Observation(original_endpoint, incumbent, incumbent, candidate.selection)
    owner = FixtureOwner(root, initial, candidate)
    owner.fail = case
    deadline = Deadline(3, cancelled=owner.cancelled)
    transaction = transfer.CooperativeTransfer(initial, candidate, owner, deadline)
    if case.startswith("stalled_"):
        owner.recovery = Deadline(2, cancelled=owner.recovery_cancelled)
        monkeypatch.setattr(transfer, "Deadline", lambda _timeout: owner.recovery)

    def primary() -> tuple[str, tuple[str, str]]:
        if case in ("empty", "unreadable"):
            raise serving_context.ServingContextError(
                "cache_primary_unreadable", "fixture refusal"
            )
        return context, ("different", "cache") if case == "wrong_cache" else candidate.cache_scope

    monkeypatch.setattr(serving_context, "verify_scoped_primary", primary)
    monkeypatch.setattr(
        transfer,
        "_slot_evidence",
        lambda: (
            candidate.generation,
            ("old", "inode") if case == "wrong_slot" else candidate.slot_identity,
        ),
    )
    saved_reply: dict[str, object] = {}

    def save_reply(channel: Channel, frame: dict[str, object], expiry: Deadline) -> None:
        if frame.get("prepared") is True:
            saved_reply.update(frame)
        write_frame(channel, frame, expiry)

    if case == "replayed_prepare":
        monkeypatch.setattr(transfer, "write_frame", save_reply)

    def observe_selection() -> str:
        if case == "abort_while_staging":
            transaction.abort()
        return candidate.selection

    def attest(channel: GuardedChannel) -> None:
        with closing(channel):
            transfer.attest_candidate(
                channel,
                deadline,
                expected_owner=server,
                candidate=candidate,
                observe_endpoint=lambda: (
                    original_endpoint if case == "wrong_endpoint" else candidate.endpoint
                ),
                observe_selection=observe_selection,
            )

    def replay(channel: GuardedChannel) -> None:
        with closing(channel):
            assert read_frame(channel, deadline)["challenge"] != saved_reply["challenge"]
            write_frame(channel, saved_reply, deadline)

    try:
        if case == "legacy":
            assert not transaction.stage(None)
            assert owner.trace == [] and owner.snapshot() == initial
            return
        with native_channel(root, server, deadline) as (client, remote):
            with ThreadPoolExecutor(max_workers=1) as worker:
                response = worker.submit(attest, remote)
                staged = case not in {
                    "unreadable",
                    "empty",
                    "wrong_slot",
                    "wrong_endpoint",
                    "wrong_cache",
                    "abort_while_staging",
                }
                assert transaction.stage(client) is staged
                response.result(timeout=3)
        assert owner.trace == []
        assert owner.snapshot() == initial
        assert owner.incumbent_lease.held_file_identity() == owner.identity
        if case == "abort":
            transaction.abort()
        if case == "changed_selection":
            owner.observed = replace(initial, selection="changed")
        if case == "hardlink_alias":
            Path(second).unlink()
            os.link(first, second)
            assert os.path.realpath(first) != os.path.realpath(second)
        with native_channel(root, server, deadline) as (client, remote):
            if case == "expired":
                owner.cancelled.set()
            if expected == "refused" and case not in {
                "no_consent",
                "replayed_prepare",
                "hardlink_alias",
            }:
                assert transaction.commit(client) == expected
            else:
                with ThreadPoolExecutor(max_workers=1) as worker:
                    response = worker.submit(
                        replay if case == "replayed_prepare" else attest, remote
                    )
                    assert transaction.commit(client) == expected
                    response.result(timeout=3)
            assert transaction.commit(client) == "refused"
        assert owner.trace == operations
        assert owner.snapshot().route == (
            candidate.endpoint
            if case in {"ready", "early_admit", "publication_receipt", "suppressed_publish_error"}
            else original_endpoint
        )
    finally:
        owner.incoming_lease.release()
        owner.incumbent_lease.release()
