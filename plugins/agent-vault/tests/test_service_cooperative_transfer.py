"""Disposable proof of the prepare-to-commit boundary, with no live Vault."""

from __future__ import annotations

import os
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
from zdd.private_protocol import Deadline, PeerIdentity
from zdd.private_receiver import GuardedChannel

from agent_vault import service_cooperative_transfer as transfer
from agent_vault import serving_context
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

    @contextmanager
    def fence(self, deadline: Deadline) -> Iterator[None]:
        deadline.remaining()
        assert not self.locked
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def observe(self) -> transfer.Observation:
        assert self.route.read_text(encoding="ascii") == self.observed.route.to_spec()
        return self.observed

    def transfer_writer(self, deadline: Deadline) -> bool:
        assert self.locked
        deadline.remaining()
        self.trace.append("transfer")
        assert self.observed == self.original
        with pytest.raises(AlreadyRunningError):
            self.incoming_lease.acquire(expected_file_identity=self.identity)
        self.incumbent_lease.release()
        self.incoming_lease.acquire(expected_file_identity=self.identity)
        self.observed = replace(self.observed, writer=self.incoming.peer, admitted=None)
        return self.fail not in {"transfer", "rollback_unknown"}

    def publish(self, deadline: Deadline) -> bool:
        assert self.locked
        deadline.remaining()
        self.trace.append("publish")
        assert self.incoming_lease.held_file_identity() == self.identity
        assert self.observed.admitted is None
        self.route.write_text(self.incoming.endpoint.to_spec(), encoding="ascii")
        self.observed = replace(
            self.observed,
            route=self.incoming.endpoint,
            admitted=self.incoming.peer,
        )
        return self.fail != "publication_receipt"

    def restore_incumbent(self, deadline: Deadline) -> bool:
        assert self.locked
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
        ("ready", "committed", ["transfer", "publish"]),
        ("legacy", "refused", []),
        ("unreadable", "refused", []),
        ("expired", "refused", []),
        ("abort", "refused", []),
        ("no_consent", "refused", []),
        ("changed_selection", "refused", []),
        ("transfer", "aborted", ["transfer", "restore"]),
        ("rollback_unknown", "unconfirmed", ["transfer", "restore"]),
        ("publication_receipt", "unconfirmed", ["transfer", "publish"]),
    ],
)
def test_private_prepare_to_commit(
    case: str,
    expected: str,
    operations: list[str],
    hermetic_vault_ipc: Path,
    monkeypatch: pytest.MonkeyPatch,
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
    original_endpoint = Endpoint(transport, first, incumbent.pid, installation_id="fixture")
    candidate = transfer.Candidate(
        server,
        Endpoint(transport, second, server.pid, installation_id="fixture"),
        "new-generation",
        "selection-revision",
        context,
    )
    initial = transfer.Observation(original_endpoint, incumbent, incumbent, candidate.selection)
    owner = FixtureOwner(root, initial, candidate)
    owner.fail = case
    cancelled = Event()
    deadline = Deadline(3, cancelled=cancelled)
    transaction = transfer.CooperativeTransfer(initial, candidate, owner, deadline)

    def primary() -> dict[str, str]:
        return {
            "state": "verified",
            "context": context,
            "primary_at_start": "unreadable" if case == "unreadable" else "readable",
        }

    monkeypatch.setattr(serving_context, "verify", primary)

    def attest(channel: GuardedChannel) -> None:
        with closing(channel):
            transfer.attest_candidate(
                channel,
                deadline,
                expected_owner=server,
                candidate=candidate,
            )

    try:
        if case == "legacy":
            assert not transaction.stage(None)
            assert owner.trace == [] and owner.observe() == initial
            return
        with native_channel(root, server, deadline) as (client, remote):
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(attest, remote)
                assert transaction.stage(client) is (case != "unreadable")
        assert owner.trace == []
        assert owner.observe() == initial
        assert owner.incumbent_lease.held_file_identity() == owner.identity
        if case == "abort":
            transaction.abort()
        if case == "changed_selection":
            owner.observed = replace(initial, selection="changed")
        with native_channel(root, server, deadline) as (client, remote):
            if case == "expired":
                cancelled.set()
            if expected == "refused":
                assert transaction.commit(client, consented=case != "no_consent") == expected
            else:
                with ThreadPoolExecutor(max_workers=1) as worker:
                    worker.submit(attest, remote)
                    assert transaction.commit(client, consented=True) == expected
            assert transaction.commit(client, consented=True) == "refused"
        assert owner.trace == operations
        assert owner.observe().route == (
            candidate.endpoint if case in {"ready", "publication_receipt"} else original_endpoint
        )
    finally:
        owner.incoming_lease.release()
        owner.incumbent_lease.release()
