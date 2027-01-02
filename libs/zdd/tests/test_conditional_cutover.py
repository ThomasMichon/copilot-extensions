from __future__ import annotations

import inspect
import os
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

import pytest

from zdd import breadcrumb, conditional, routing
from zdd.conditional import (
    ConditionalCutover, PreparedCutover, RuntimeAttestation, RuntimePreparation, RuntimeSnapshot,
)
from zdd.cutover import CutoverOrchestrator, _Handle
from zdd.cutover_lock import CutoverLock
from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.native_passive import Preparation, SelectedService
from zdd.native_passive_unit import NativeUnit
from zdd.private_protocol import PeerIdentity
from zdd.routing import Endpoint


class Handle:
    pid = 202
    exited = False

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def terminate(self) -> None:
        self.events.append("terminate")
        self.exited = True

    def poll(self) -> int | None:
        return 0 if self.exited else None


Case = tuple[Path, Endpoint, list[str], Handle, RuntimeSnapshot, ConditionalCutover, CutoverOrchestrator]
T = TypeVar("T")


def present(value: T | None) -> T:
    assert value is not None
    return value


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: str(pid * 10))
    old = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=61001,
        pid=101,
        version="1.0.0",
    )
    events: list[str] = []

    class Client:
        def health(self) -> dict[str, object]:
            pytest.fail("conditional health must use attestation")

        def drain(self, **kwargs: object) -> dict[str, bool]:
            events.append("drain")
            return {"drained": True, "clean": True, "forced": False}

        def undrain(self) -> dict[str, object]:
            events.append("undrain")
            return {}

        def shutdown(self) -> dict[str, object]:
            events.append("shutdown")
            return {}

        def adopt_relay(self) -> dict[str, object]:
            return {}

    handle = Handle(events)

    def terminate_identity(pid: int, start: str | None, *, exit_timeout: float | None) -> dict[str, bool]:
        assert pid == handle.pid and start == str(pid * 10)
        assert exit_timeout == 5.0
        handle.terminate()
        return {"killed": True, "identity_verified": True, "exit_confirmed": True}

    monkeypatch.setattr("zdd.diagnostics.terminate_pid_if_identity", terminate_identity)

    def spawn(port: int) -> Handle:
        events.append("spawn")
        return handle

    def health(endpoint: Endpoint) -> RuntimeAttestation:
        return RuntimeAttestation(
            endpoint.pid,
            endpoint.process_start_time,
            endpoint.version,
            "effective-config-v1",
            True,
        )

    def retire(endpoint: Endpoint, successor: Endpoint) -> None:
        Client().shutdown()

    def undrain(endpoint: Endpoint) -> None:
        Client().undrain()

    snapshot = RuntimeSnapshot(
        "effective-config-v1",
        spawn_passive=spawn,
        attest=health,
        make_client=lambda _: Client(),
        retire=retire,
        confirm_retired=lambda endpoint, timeout: True,
        drain_predecessor=lambda old, new, timeout: Client().drain(
            timeout=timeout, poll=1.0, force=False
        ),
        undrain_predecessor=undrain,
        adopt_successor=lambda new: Client().adopt_relay(),
    )
    request = ConditionalCutover(
        expected_active=old,
        selected_is_newer=lambda selected, serving: (
            tuple(map(int, selected.split("."))) > tuple(map(int, serving.split(".")))
        ),
        capture_runtime=lambda _: snapshot,
        routing_lock_timeout=0.05,
    )
    orch = CutoverOrchestrator(
        tmp_path,
        bind="127.0.0.1",
        version="2.0.0",
        spawn_passive=lambda _: pytest.fail("ambient spawn must never be used"),
        health_check=lambda *_: pytest.fail("ambient health must never be used"),
        make_client=lambda _: pytest.fail("ambient credentials must never be used"),
        pick_free_port=lambda: 61002,
    )
    return tmp_path, old, events, handle, snapshot, request, orch


@pytest.mark.parametrize("captured", [False, True])
def test_conditional_publication_refuses_before_routing_or_draining(case: Case, captured: bool) -> None:
    from contextlib import AbstractContextManager, nullcontext

    root, old, events, _handle, snapshot, request, orch = case

    def refuse(owner: Endpoint) -> AbstractContextManager[Callable[[], str | None]]:
        assert owner == old
        assert present(routing.read_table(root))["active"] == old.to_dict()
        return nullcontext(lambda: "fixture: incumbent store held")

    if captured:
        snapshot = replace(snapshot, publication_admission=refuse)
    result = orch.run(conditional=replace(
        request, capture_runtime=lambda _: snapshot, require_publication_admission=True,
    ))
    assert not result.ok and not result.committed
    assert ("store held" if captured else "store admission unavailable") in (result.error or "")
    assert present(routing.read_table(root))["active"] == old.to_dict()
    assert "drain" not in events and "shutdown" not in events


def test_conditional_storage_admission_is_bound_to_the_routing_root(case: Case) -> None:
    from contextlib import nullcontext

    from zdd.conditional import BoundPublicationAdmission

    root, old, events, _handle, snapshot, request, orch = case
    borrowed = BoundPublicationAdmission(
        root / "other", lambda: None, lambda _: pytest.fail("borrowed admission was used"),
    )
    snapshot = replace(snapshot, publication_admission=lambda _: nullcontext(borrowed))
    result = orch.run(conditional=replace(
        request, capture_runtime=lambda _: snapshot, require_storage_attestation=True,
    ))
    assert not result.ok and not result.committed
    assert "different routing root" in (result.error or "")
    assert present(routing.read_table(root))["active"] == old.to_dict()
    assert "drain" not in events and "shutdown" not in events


def test_conditional_cutover_accepts_native_bsd_birth(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _old, events, _handle, _snapshot, request, orch = case
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: f"{pid * 10}:22")
    old = routing.publish_active(
        root, bind="127.0.0.1", port=61001, pid=101, version="1.0.0",
    )
    result = orch.run(conditional=replace(request, expected_active=old))
    assert result.ok and result.committed and result.retirement_confirmed
    assert events == ["spawn", "drain", "shutdown"]
    assert present(routing.read_table(root))["active"]["process_start_time"] == "2020:22"


def two_phase(
    case: Case, *,
    prepare_change: Callable[[RuntimePreparation], object] | None = None,
    activate_change: Callable[[Endpoint, dict[str, bool]], object] | None = None,
) -> tuple[ConditionalCutover, CutoverOrchestrator]:
    root, old, events, _, snapshot, request, orch = case
    state = {"active": False}

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        result = snapshot.attest(endpoint)
        if endpoint.pid != old.pid:
            result = replace(result, ready=state["active"])
        return result

    def prepared(endpoint: Endpoint) -> RuntimePreparation:
        assert not state["active"]
        assert routing.read_active_endpoint(root, verify_listener=False) == old
        events.append("prepare")
        return RuntimePreparation(
            endpoint.pid, endpoint.process_start_time, endpoint.version,
            snapshot.identity, True,
        )

    def activation_fence(endpoint: Endpoint) -> None:
        assert endpoint.generation > old.generation
        assert routing.read_active_endpoint(root, verify_listener=False) == endpoint
        assert not attest(endpoint).ready
        # The coordinator must not hold the routing fence across a receiver
        # callback: another native lock owner has to be able to acquire it.
        acquired: list[bool] = []

        def receiver_fence() -> None:
            with routing.routing_lock(root, deadline=time.monotonic() + 0.05):
                acquired.append(True)
        worker = threading.Thread(target=receiver_fence)
        worker.start()
        worker.join(timeout=1)
        assert not worker.is_alive() and acquired == [True]
        events.append("activate")

    def activate(endpoint: Endpoint) -> None:
        activation_fence(endpoint)
        state["active"] = True

    def retire(old_endpoint: Endpoint, new_endpoint: Endpoint) -> None:
        assert state["active"] and attest(new_endpoint).ready
        snapshot.retire(old_endpoint, new_endpoint)

    def relay(endpoint: Endpoint) -> dict[str, bool]:
        assert "shutdown" in events and state["active"]
        events.append("relay")
        return {"adopted": True}

    two_stage = replace(
        snapshot, attest=attest, attest_prepared=prepared, activate_successor=activate,
        retire=retire, adopt_successor=relay,
    )
    # Keep the normal callbacks typed and inject malformed replies only for negative cases.
    if prepare_change is not None:
        change_preparation = prepare_change

        def malformed_preparation(endpoint: Endpoint) -> object:
            return change_preparation(prepared(endpoint))

        object.__setattr__(two_stage, "attest_prepared", malformed_preparation)
    if activate_change is not None:
        change_activation = activate_change

        def malformed_activation(endpoint: Endpoint) -> object:
            activation_fence(endpoint)
            return change_activation(endpoint, state)

        object.__setattr__(two_stage, "activate_successor", malformed_activation)
    return replace(request, capture_runtime=lambda _: two_stage), orch


@pytest.mark.parametrize("condition", [
    "ready", "stage-open", "old-invocation", "old-process-not-exited", "same-port", "occupied-port",
    "different-root", "different-generation", "different-routing-root", "unbound-receipt",
    "pre-successor-writer", "pre-dual-writer", "pre-unavailable", "stale-disposal-proof",
    "refused-transfer", "stale-restore-proof", "dual-writer", "lost-continuity", "changed-before-retire",
])
def test_native_activation_binds_fresh_invocation_and_fences_writers(
    case: Case, monkeypatch: pytest.MonkeyPatch, condition: str, reserved_port: socket.socket,
) -> None:
    if sys.platform != "linux":
        pytest.skip("native unit evidence is Linux-only")
    root, old, events, handle, _, _, _ = case
    request, _ = two_phase(case)
    inherited = present(request.capture_runtime(old))
    activate = present(inherited.activate_successor)
    name = "agent-dispatch.service"
    predecessor = PeerIdentity(101, "1010", "1000")
    candidate = PeerIdentity(202, "2020", "1000")
    staged = PeerIdentity(303, "3030", "1000")
    selected = SelectedService(root, root, name, "2.0.0")
    port = old.port if condition == "same-port" else int(reserved_port.getsockname()[1])
    if condition != "occupied-port":
        reserved_port.close()
    receipt_selection = {
        "different-root": replace(selected, root=root / "other-install"),
        "different-generation": replace(selected, generation="1.5.0"),
        "different-routing-root": replace(selected, routing_root=root / "other-routing"),
        "unbound-receipt": None,
    }.get(condition, selected)
    preparation = Preparation("finite", old, port, staged, name, "1" * 32, 800, selection=receipt_selection)
    manager = NativeUnit(
        name, "active", "running", candidate.pid, "/" + name,
        "1" * 32 if condition == "old-invocation" else "2" * 32, root / name, root,
    )
    writers: tuple[PeerIdentity, ...] = (predecessor,)
    if condition == "pre-successor-writer":
        writers = (candidate,)
    if condition == "pre-dual-writer":
        writers = (predecessor, candidate)
    continuity = True
    if condition == "stage-open":
        selected.stage.mkdir(mode=0o700)

    monkeypatch.setattr(NativeUnit, "peer", lambda _self: candidate)
    monkeypatch.setattr(
        "zdd.native_activation.process_exit.observe_original_exit",
        lambda pid, birth: (pid, birth) == (staged.pid, staged.start_time) and condition != "old-process-not-exited",
    )
    if condition == "stale-disposal-proof":
        refused = False
        route_lock = routing.routing_lock

        def refuse_publication(*_args: object, **_kwargs: object) -> tuple[Endpoint, Endpoint | None]:
            nonlocal refused
            refused = True
            raise routing.ActivePublicationRefused("fixture publication refused")

        @contextmanager
        def change_writer_on_lock(config_dir: str | os.PathLike[str], *, deadline: float) -> Iterator[None]:
            nonlocal writers
            if refused:
                # This would invalidate any observation taken before waiting
                # for the generic disposal lock.
                writers = (candidate,)
            with route_lock(config_dir, deadline=deadline):
                yield

        monkeypatch.setattr(routing, "publish_active_with_previous_guarded", refuse_publication)
        monkeypatch.setattr(routing, "routing_lock", change_writer_on_lock)
    if condition == "stale-restore-proof":
        publish = routing.publish_active_with_previous_guarded

        def finish_transfer_during_restore(*args: Any, **kwargs: Any) -> tuple[Endpoint, Endpoint | None]:
            nonlocal writers
            if kwargs.get("pid") == old.pid:
                writers = (candidate,)
            return publish(*args, **kwargs)

        monkeypatch.setattr(routing, "publish_active_with_previous_guarded", finish_transfer_during_restore)

    def observe(incumbent: Endpoint, successor: Endpoint, timeout: float) -> NativeContinuity:
        assert incumbent == old and successor.pid == candidate.pid and 0 < timeout <= 3
        if condition == "pre-unavailable":
            raise RuntimeError("owner observation unavailable")
        return NativeContinuity(incumbent, successor, writers, continuity)

    def transfer(endpoint: Endpoint) -> None:
        nonlocal writers, continuity
        if condition in ("refused-transfer", "stale-restore-proof"):
            events.append("transfer-refused")
            raise RuntimeError("native writer transfer refused")
        activate(endpoint)
        writers = (candidate, predecessor) if condition == "dual-writer" else (candidate,)
        continuity = condition != "lost-continuity"

    def drain(incumbent: Endpoint, successor: Endpoint, timeout: float) -> dict[str, object]:
        nonlocal manager
        result = inherited.drain_predecessor(incumbent, successor, timeout)
        if condition == "changed-before-retire":
            manager = replace(manager, invocation="3" * 32)
        return result

    snapshot = replace(
        inherited, activate_successor=transfer, drain_predecessor=drain,
        native_activation=NativeActivation(selected, preparation, lambda *_: manager, observe),
    )
    class NoEphemeralSocket(socket.socket):
        def bind(self, address: object) -> None:
            assert isinstance(address, tuple) and address == ("127.0.0.1", port)
            super().bind(address)

    monkeypatch.setattr(socket, "socket", NoEphemeralSocket)
    result = conditional.run_conditional_cutover(
        root, version="2.0.0", request=replace(request, capture_runtime=lambda _: snapshot),
    )
    active = present(routing.read_active_endpoint(root, verify_listener=False))
    if condition == "ready":
        assert result.ok and result.retirement_confirmed and active.pid == candidate.pid
        assert events == ["spawn", "prepare", "activate", "drain", "shutdown", "relay"]
    else:
        assert not result.ok and "shutdown" not in events
        if condition in ("refused-transfer", "stale-restore-proof", "dual-writer", "lost-continuity", "changed-before-retire"):
            assert active.pid == candidate.pid and "undrain" not in events and not handle.exited
            assert result.serving_endpoint is None
            assert breadcrumb.read_breadcrumb(root) is not None
        else:
            assert active.pid == predecessor.pid and "activate" not in events
        if condition in (
            "stage-open", "old-process-not-exited", "same-port", "occupied-port",
            "different-root", "different-generation", "different-routing-root", "unbound-receipt",
        ):
            assert "spawn" not in events
            assert breadcrumb.read_breadcrumb(root) is None
        if condition == "stage-open":
            assert selected.stage.is_dir()
        if condition in ("pre-successor-writer", "pre-dual-writer", "pre-unavailable", "stale-disposal-proof"):
            assert not handle.exited and "terminate" not in events and not result.rolled_back
            assert breadcrumb.read_breadcrumb(root) is not None
        if condition == "stale-disposal-proof":
            assert "fixture publication refused" in (result.error or "")
        if condition in ("refused-transfer", "stale-restore-proof"):
            assert events[-1] == "transfer-refused"

@pytest.fixture
def reserved_port() -> Iterator[socket.socket]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        yield holder



def test_two_phase_preparation_is_not_readiness_before_publication(case: Case) -> None:
    root, _, events, _, _, _, _ = case
    request, orch = two_phase(case)
    result = orch.run(conditional=request, health_timeout=0)
    assert result.ok and result.retirement_confirmed
    assert events == ["spawn", "prepare", "activate", "drain", "shutdown", "relay"]
    assert routing.read_active_endpoint(root, verify_listener=False) == result.serving_endpoint
    assert "published successor activated and ready" in result.steps
    assert breadcrumb.read_breadcrumb(root) is None


def test_two_phase_adoption_keeps_only_allowlisted_diagnostics(case: Case) -> None:
    request, orch = two_phase(case)
    snapshot = present(request.capture_runtime(request.expected_active))

    def adopt(endpoint: Endpoint) -> dict[str, object]:
        response = snapshot.adopt_successor(endpoint)
        return {**response, "private_settings": "fixture-private-adoption-secret"}

    captured = replace(snapshot, adopt_successor=adopt)
    result = orch.run(
        conditional=replace(request, capture_runtime=lambda _: captured), health_timeout=0,
    )
    assert result.ok and result.retirement_confirmed
    assert "successor resource adoption confirmed" in result.steps
    assert "fixture-private-adoption-secret" not in repr(result.to_dict())
    assert "private_settings" not in repr(result.to_dict())


@pytest.mark.parametrize("field,value", [
    ("pid", 303), ("pid", True), ("process_start_time", "999"),
    ("version", "other"), ("config_identity", "other"),
    ("prepared", False), ("prepared", 1), ("prepared", "true"),
])
def test_invalid_preparation_never_publishes_or_activates(case: Case, field: str, value: object) -> None:
    root, old, events, _, _, _, _ = case

    def malformed(reply: RuntimePreparation) -> RuntimePreparation:
        object.__setattr__(reply, field, value)
        return reply

    request, orch = two_phase(case, prepare_change=malformed)
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed and result.rolled_back
    assert events == ["spawn", "prepare", "terminate"]
    assert routing.read_active_endpoint(root, verify_listener=False) == old


def test_serving_attestation_cannot_substitute_for_preparation(case: Case) -> None:
    _, _, events, _, _, _, _ = case
    request, orch = two_phase(case, prepare_change=lambda reply: RuntimeAttestation(
        reply.pid, reply.process_start_time, reply.version, reply.config_identity, True,
    ))
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed
    assert "activate" not in events and "drain" not in events and "shutdown" not in events


@pytest.mark.parametrize("failure", ["exception", "not-ready", "invalid-result", "route"])
def test_activation_failure_retains_promoted_candidate_without_retirement(case: Case, failure: str) -> None:
    root, old, events, handle, _, _, _ = case
    winner = replace(old, pid=303, process_start_time="3030", version="3", generation=20)

    def fail(endpoint: Endpoint, state: dict[str, bool]) -> object:
        if failure == "exception":
            raise ValueError("fixture-private-secret")
        if failure == "invalid-result":
            return {"ready": True, "secret": "fixture-private-secret"}
        if failure == "route":
            state["active"] = True
            routing._atomic_write(root / "active.json", {"active": winner.to_dict()})
        return None

    request, orch = two_phase(case, activate_change=fail)
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed and not result.rolled_back
    assert events[:3] == ["spawn", "prepare", "activate"]
    assert "drain" not in events and "shutdown" not in events and "terminate" not in events
    assert handle.poll() is None
    expected = winner if failure == "route" else old
    active = routing.read_active_endpoint(root, verify_listener=False)
    assert present(active).pid == expected.pid
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))
    assert "fixture-private-secret" not in repr(result.to_dict())


def test_active_readiness_is_rechecked_after_preparation_and_activation(case: Case) -> None:
    root, old, events, _, snapshot, _, _ = case
    request, orch = two_phase(case)
    base = present(request.capture_runtime(old))

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        reply = base.attest(endpoint)
        if endpoint.pid != old.pid and "drain" in events:
            return replace(reply, ready=False)
        return reply

    altered = replace(base, attest=attest, drain_predecessor=snapshot.drain_predecessor)
    request = replace(request, capture_runtime=lambda _: altered)
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed
    assert events == ["spawn", "prepare", "activate", "drain", "undrain"]
    assert present(routing.read_active_endpoint(root, verify_listener=False)).pid == old.pid


@pytest.mark.parametrize("missing", ["attest_prepared", "activate_successor"])
def test_two_phase_callbacks_must_be_explicitly_paired(case: Case, missing: str) -> None:
    snapshot = case[4]
    with pytest.raises(ValueError, match="must be paired"):
        if missing == "attest_prepared":
            replace(snapshot, activate_successor=lambda _: None)
        else:
            replace(snapshot, attest_prepared=lambda _: pytest.fail("unpaired callback invoked"))


@pytest.mark.parametrize("operation", ["attest_prepared", "activate_successor"])
def test_two_phase_async_callbacks_are_not_accepted(case: Case, operation: str) -> None:
    async def invalid(_: Endpoint) -> None:
        pytest.fail("callback must never be scheduled")

    request, _ = two_phase(case)
    snapshot = present(request.capture_runtime(request.expected_active))
    object.__setattr__(snapshot, operation, invalid)
    with pytest.raises(ValueError, match="synchronous"):
        replace(snapshot)


@pytest.mark.parametrize("operation", ["attest_prepared", "activate_successor"])
def test_two_phase_returned_coroutine_is_closed_not_scheduled(case: Case, operation: str) -> None:
    _, _, events, _, _, _, _ = case
    request, orch = two_phase(case)
    base = present(request.capture_runtime(request.expected_active))
    invoked: list[str] = []

    async def invalid() -> None:
        invoked.append("scheduled")

    coroutine = invalid()

    def return_coroutine(_: Endpoint) -> Awaitable[None]:
        return coroutine

    object.__setattr__(base, operation, return_coroutine)
    result = orch.run(
        conditional=request, health_timeout=0,
    )
    assert not result.ok and not result.committed
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED and not invoked
    assert "drain" not in events and "shutdown" not in events


@pytest.mark.parametrize("failure", ["exception", "false", "missing", "coercion", "readiness"])
def test_two_phase_final_resource_adoption_failure_is_not_success(case: Case, failure: str) -> None:
    root, _, events, handle, _, _, _ = case
    request, orch = two_phase(case)
    base = present(request.capture_runtime(request.expected_active))
    state = {"adopted": False}

    def adopt(endpoint: Endpoint) -> dict[str, object]:
        assert "shutdown" in events
        if failure == "exception":
            raise ValueError("fixture-private-secret")
        state["adopted"] = True
        replies: dict[str, dict[str, object]] = {
            "false": {"adopted": False}, "missing": {},
            "coercion": {"adopted": 1}, "readiness": {"adopted": True},
        }
        return replies[failure]

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        response = base.attest(endpoint)
        return replace(response, ready=False) if state["adopted"] else response

    altered = replace(base, adopt_successor=adopt, attest=attest)
    result = orch.run(
        conditional=replace(request, capture_runtime=lambda _: altered), health_timeout=0,
    )
    assert not result.ok and result.committed and result.retirement_confirmed
    assert result.serving_endpoint is None
    assert events == ["spawn", "prepare", "activate", "drain", "shutdown"]
    assert handle.poll() is None
    assert present(routing.read_active_endpoint(root, verify_listener=False)).pid == handle.pid
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))
    assert "fixture-private-secret" not in repr(result.to_dict())


def test_routing_budget_is_fresh_after_runtime_capture(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _, _, _, snapshot, request, orch = case
    now = [100.0]
    deadlines: list[float | None] = []
    real_validate = routing.validate_active

    def capture(_owner: Endpoint) -> RuntimeSnapshot:
        now[0] += 30.0
        return snapshot

    def validate(
        config_dir: Path, expected: Endpoint, *,
        refuse_current: Callable[[dict[str, object] | None], str | None] | None = None,
        lock_deadline: float | None = None,
    ) -> None:
        deadlines.append(lock_deadline)
        real_validate(config_dir, expected, refuse_current=refuse_current, lock_deadline=lock_deadline)

    monkeypatch.setattr(conditional, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(routing, "validate_active", validate)
    with CutoverLock(root):
        prepared = PreparedCutover(orch, replace(request, capture_runtime=capture))
    assert deadlines == pytest.approx([
        100.0 + request.routing_lock_timeout,
        130.0 + request.routing_lock_timeout,
    ])
    assert prepared.routing_deadline() == pytest.approx(130.0 + request.routing_lock_timeout)


@pytest.mark.parametrize("change", ["pid", "generation", "start", "missing-start", "newer"])
def test_conditional_refuses_changed_or_unverified_owner_before_mutation(case: Case, change: str) -> None:
    root, old, events, _, _, request, orch = case
    if change == "missing-start":
        expected = replace(old, process_start_time=None)
        routing._atomic_write(root / "active.json", {"active": expected.to_dict()})
        request = replace(request, expected_active=expected)
    else:
        altered = {
            "pid": replace(old, pid=999),
            "generation": replace(old, generation=old.generation + 1),
            "start": replace(old, process_start_time="9999"),
            "newer": replace(old, version="3.0.0"),
        }[change]
        routing._atomic_write(root / "active.json", {"active": altered.to_dict()})
        if change == "newer":
            request = replace(request, expected_active=altered)
    before = (root / "active.json").read_bytes()
    result = orch.run(conditional=request)
    assert not result.ok and not result.committed
    assert result.error
    assert events == []
    assert (root / "active.json").read_bytes() == before
    assert breadcrumb.read_breadcrumb(root) is None


def test_conditional_revalidates_after_native_cutover_lock_wait(case: Case) -> None:
    root, old, events, _, _, request, orch = case
    with CutoverLock(root):
        routing._atomic_write(
            root / "active.json",
            {"active": replace(old, generation=9).to_dict()},
        )
        result = orch.run(conditional=request, lock_timeout=0)
    assert not result.ok and events == []
    result = orch.run(conditional=request)
    assert not result.ok and "changed" in present(result.error) and events == []


@pytest.mark.parametrize("snapshot_kind", ["missing", "mismatch", "identity-reused"])
def test_conditional_snapshot_refusal_is_pre_spawn(
    case: Case, monkeypatch: pytest.MonkeyPatch, snapshot_kind: str,
) -> None:
    root, _, events, _, snapshot, request, orch = case
    if snapshot_kind == "missing":
        request = replace(request, capture_runtime=lambda _: None)
    elif snapshot_kind == "mismatch":
        snapshot = replace(snapshot, identity="not-the-serving-config")
        request = replace(request, capture_runtime=lambda _: snapshot)
    else:
        monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda _: "wrong")
    before = (root / "active.json").read_bytes()
    result = orch.run(conditional=request)
    assert not result.ok and result.error
    assert events == []
    assert (root / "active.json").read_bytes() == before


def test_conditional_success_uses_captured_context_and_attests_retirement(
    case: Case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, old, events, _, snapshot, request, orch = case
    secret = "fixture-only-control-token"
    child_environment = {"DATABASE": "captured.db", "CONTROL_TOKEN": secret}
    seen: list[Endpoint] = []

    def spawn(port: int) -> _Handle:
        assert child_environment["DATABASE"] == "captured.db"
        assert child_environment["CONTROL_TOKEN"] == secret
        return snapshot.spawn_passive(port)

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        seen.append(endpoint)
        return snapshot.attest(endpoint)

    request = replace(
        request,
        capture_runtime=lambda _: replace(snapshot, spawn_passive=spawn, attest=attest),
    )
    monkeypatch.setenv("DATABASE", "unrelated-caller.db")
    monkeypatch.setenv("COPILOT_TEST_SECRET", "must-not-be-copied")
    result = orch.run(conditional=request)
    assert result.ok and result.committed
    assert events == ["spawn", "drain", "shutdown"]
    assert seen[0] == old
    assert len([ep for ep in seen if ep.pid == 202]) >= 2
    assert present(result.serving_endpoint).pid == 202
    assert result.retirement_requested is True
    assert secret not in repr(request) + repr(result.to_dict())


def test_candidate_promoted_then_displaced_twice_is_not_disposed(case: Case) -> None:
    root, _, events, handle, snapshot, request, orch = case

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        attested = snapshot.attest(endpoint)
        if endpoint.pid == 202:
            for pid, port in ((202, 61002), (303, 61003), (404, 61004)):
                routing.publish_active(
                    root, bind="127.0.0.1", port=port, pid=pid,
                    version="2.0.0", demote_existing=True,
                )
            return replace(attested, ready=False)
        return attested

    request = replace(request, capture_runtime=lambda _: replace(snapshot, attest=attest))
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.rolled_back
    assert handle.poll() is None and events == ["spawn"]
    assert any("candidate disposal refused" in step for step in result.steps)


@pytest.mark.parametrize("exit_confirmed", [False, True])
def test_disposal_confirms_native_exit_before_releasing_publication_fence(
    case: Case, monkeypatch: pytest.MonkeyPatch, exit_confirmed: bool,
) -> None:
    root, _, events, handle, snapshot, request, orch = case
    outcomes: list[str] = []

    def publish_competitor() -> None:
        try:
            with routing.routing_lock(root, deadline=time.monotonic()):
                outcomes.append("admitted")
        except routing.RoutingLockTimeout:
            outcomes.append("blocked")

    def terminate(pid: int, start: str | None, *, exit_timeout: float | None) -> dict[str, bool]:
        assert pid == handle.pid and start == str(pid * 10) and exit_timeout == 5.0
        competitor = threading.Thread(target=publish_competitor)
        competitor.start()
        competitor.join(timeout=2)
        assert not competitor.is_alive()
        if exit_confirmed:
            handle.terminate()
        return {
            "killed": True, "identity_verified": True, "exit_confirmed": exit_confirmed,
        }

    monkeypatch.setattr("zdd.diagnostics.terminate_pid_if_identity", terminate)
    monkeypatch.setattr(
        orch, "_await_exit",
        lambda _: pytest.fail("candidate exit checked outside publication fence"),
    )
    attest = snapshot.attest
    request = replace(request, capture_runtime=lambda _: replace(
        snapshot, attest=lambda endpoint: replace(
            attest(endpoint), ready=endpoint.pid != handle.pid,
        ),
    ))
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and result.rolled_back is exit_confirmed
    assert outcomes == ["blocked"]
    assert events == (["spawn", "terminate"] if exit_confirmed else ["spawn"])
    if exit_confirmed:
        assert breadcrumb.read_breadcrumb(root) is None
    else:
        assert present(breadcrumb.read_breadcrumb(root))["state"] == "conditional-started"


@pytest.mark.parametrize("content", ["{", "{}", '{"state":"unknown"}'])
def test_ordinary_cutover_refuses_unverifiable_breadcrumb(case: Case, content: str) -> None:
    root, _, events, _, _, _, orch = case
    breadcrumb.breadcrumb_path(root).write_text(content)
    result = orch.run()
    assert not result.ok and "owner-led recovery" in present(result.error)
    assert events == []
    assert breadcrumb.breadcrumb_path(root).read_text() == content


def test_ordinary_cutover_returns_failure_on_unverifiable_route(case: Case) -> None:
    root, _, events, _, _, _, orch = case
    routing.routing_table_path(root).write_text("{corrupt")
    result = orch.run()
    assert not result.ok and "publication custody unavailable" in present(result.error)
    assert events == [] and breadcrumb.read_breadcrumb(root) is None
    assert routing.routing_table_path(root).read_text() == "{corrupt"


def test_saturated_history_does_not_block_verified_owner_handoff(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    from zdd import publication_history

    root, _, events, _, _, request, orch = case
    monkeypatch.setattr(publication_history, "MAX_ENTRIES", 1)
    result = orch.run(conditional=request)
    assert result.ok and events == ["spawn", "drain", "shutdown"]
    assert present(routing.read_table(root))[publication_history.KEY]["saturated"]


@pytest.mark.skipif(sys.platform != "linux", reason="native Linux directory fsync")
def test_post_rename_fsync_failure_retains_routable_successor(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    import stat

    root, _, events, handle, snapshot, _, orch = case
    orch.spawn_passive = snapshot.spawn_passive
    orch.health_check = lambda *_: True
    orch.make_client = snapshot.make_client
    monkeypatch.setattr(routing, "_pid_alive", lambda _: True)
    monkeypatch.setattr(routing, "_listening", lambda *_a, **_k: True)
    real_fsync = os.fsync
    injected = False

    def fsync(descriptor: int) -> None:
        nonlocal injected
        if (
            not injected
            and stat.S_ISDIR(os.fstat(descriptor).st_mode)
            and ((routing.read_table(root) or {}).get("active") or {}).get("pid") == 202
        ):
            injected = True
            raise OSError("fixture post-rename directory flush failure")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    result = orch.run()
    assert injected
    assert not result.ok and not result.rolled_back and result.publication_uncertain
    assert events == ["spawn"] and handle.poll() is None
    assert present(routing.read_table(root))["active"]["pid"] == 202
    assert present(breadcrumb.read_breadcrumb(root))["state"] == "publication-uncertain"
    assert result.to_dict()["publication_uncertain"] is True
    refused = orch.run()
    assert not refused.ok and "owner-led recovery" in present(refused.error)


def test_conditional_pre_adoption_combination_refuses_before_mutation(case: Case) -> None:
    root, _, events, _, _, request, orch = case
    before = (root / "active.json").read_bytes()
    orch.drain_before_publish = True
    result = orch.run(conditional=request)
    assert not result.ok and result.conditional
    assert "pre-publication drain" in present(result.error)
    assert events == [] and breadcrumb.read_breadcrumb(root) is None
    assert (root / "active.json").read_bytes() == before


def test_conditional_can_borrow_caller_guard_without_bypassing_capture(case: Case) -> None:
    root, _, events, _, _, request, orch = case
    with CutoverLock(root) as lease:
        result = orch.run(conditional=request, held_lock=lease)
        assert result.ok and result.retirement_confirmed
        assert lease.held
        assert events == ["spawn", "drain", "shutdown"]
    assert breadcrumb.read_breadcrumb(root) is None


@pytest.mark.parametrize("conditional_request", [False, True])
def test_borrowed_guard_refuses_corrupt_recovery_before_any_capture(
    case: Case, conditional_request: bool,
) -> None:
    root, _, events, _, _, request, orch = case
    path = root / "cutover.json"
    path.write_text("broken", encoding="utf-8")
    before = (root / "active.json").read_bytes()
    with CutoverLock(root) as lease:
        result = orch.run(
            conditional=request if conditional_request else None,
            held_lock=lease,
        )
        assert lease.held
    assert not result.ok and "owner-led recovery" in present(result.error)
    assert events == [] and path.read_text() == "broken"
    assert (root / "active.json").read_bytes() == before


@pytest.mark.parametrize("after_flip", [False, True])
def test_conditional_config_mismatch_rolls_back_before_retiring(case: Case, after_flip: bool) -> None:
    root, old, events, _, snapshot, request, orch = case

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        health = snapshot.attest(endpoint)
        if endpoint.pid == 202 and (not after_flip or "drain" in events):
            return replace(health, config_identity="wrong")
        return health

    request = replace(request, capture_runtime=lambda _: replace(snapshot, attest=attest))
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed
    assert result.rolled_back == (not after_flip)
    assert "shutdown" not in events
    assert ("terminate" in events) == (not after_flip)
    assert present(routing.read_table(root))["active"]["pid"] == old.pid
    assert ("undrain" in events) == after_flip


def test_conditional_route_winner_during_health_is_not_overwritten(case: Case) -> None:
    root, old, events, _, snapshot, request, orch = case
    winner = replace(old, pid=303, process_start_time="3030", generation=20, version="3.0.0")

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        if endpoint.pid == 202:
            routing._atomic_write(root / "active.json", {"active": winner.to_dict()})
        return snapshot.attest(endpoint)

    request = replace(request, capture_runtime=lambda _: replace(snapshot, attest=attest))
    result = orch.run(conditional=request)
    assert not result.ok and not result.committed
    assert events == ["spawn", "terminate"]
    assert present(routing.read_table(root))["active"] == winner.to_dict()


def test_conditional_capture_cannot_change_owner_before_spawn(case: Case) -> None:
    root, old, events, _, snapshot, request, orch = case
    winner = replace(old, generation=20)

    def capture(endpoint: Endpoint) -> RuntimeSnapshot:
        routing._atomic_write(root / "active.json", {"active": winner.to_dict()})
        return snapshot

    result = orch.run(conditional=replace(request, capture_runtime=capture))
    assert not result.ok and "changed" in present(result.error) and not events
    assert breadcrumb.read_breadcrumb(root) is None


def test_conditional_refuses_unfinished_transition_without_recovery(case: Case) -> None:
    root, old, events, _, _, request, orch = case
    breadcrumb.write_breadcrumb(root, state="started", new_port=61002, new_pid=999)
    before = (root / "active.json").read_bytes()
    crumb = breadcrumb.read_breadcrumb(root)
    result = orch.run(conditional=request)
    assert not result.ok and "owner-led recovery" in present(result.error)
    assert not events
    assert (root / "active.json").read_bytes() == before
    assert breadcrumb.read_breadcrumb(root) == crumb


@pytest.mark.parametrize("content", ["{", "{}", '{"state":"unknown"}'])
def test_conditional_refuses_unverifiable_transition_state(case: Case, content: str) -> None:
    root, _, events, _, _, request, orch = case
    path = breadcrumb.breadcrumb_path(root)
    path.write_text(content)
    result = orch.run(conditional=request)
    assert not result.ok and "owner-led recovery" in present(result.error)
    assert not events and path.read_text() == content


def test_conditional_drained_predecessor_can_be_restored(case: Case) -> None:
    root, old, events, _, snapshot, request, orch = case

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        response = snapshot.attest(endpoint)
        if "drain" in events:
            return replace(response, ready=False)
        return response

    result = orch.run(
        conditional=replace(request, capture_runtime=lambda _: replace(snapshot, attest=attest)),
        health_timeout=0,
    )
    assert not result.ok and not result.rolled_back
    assert result.serving_endpoint is None
    assert events == ["spawn", "drain", "undrain"]
    assert present(routing.read_table(root))["active"]["pid"] == old.pid
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))


def test_conditional_post_flip_route_winner_prevents_rollback_and_retirement(case: Case) -> None:
    root, old, events, _, snapshot, request, orch = case
    winner = replace(old, pid=303, process_start_time="3030", generation=20, version="3.0.0")
    def drain(predecessor: Endpoint, successor: Endpoint, timeout: float) -> dict[str, object]:
        response = snapshot.drain_predecessor(predecessor, successor, timeout)
        routing._atomic_write(root / "active.json", {"active": winner.to_dict()})
        return response

    result = orch.run(
        conditional=replace(
            request,
            capture_runtime=lambda _: replace(snapshot, drain_predecessor=drain),
        )
    )
    assert not result.ok and not result.committed and not result.rolled_back
    assert result.serving_endpoint is None
    assert events == ["spawn", "drain"]
    assert present(routing.read_table(root))["active"] == winner.to_dict()
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))


def test_conditional_post_flip_lock_contention_retains_generations_and_recovery(case: Case) -> None:
    root, _, events, _, snapshot, request, orch = case
    acquired, release = threading.Event(), threading.Event()
    contention_started: list[float] = []

    def hold() -> None:
        with routing._routing_lock(root):
            contention_started.append(time.monotonic())
            acquired.set()
            assert release.wait(5)

    thread = threading.Thread(target=hold)
    def drain(predecessor: Endpoint, successor: Endpoint, timeout: float) -> dict[str, object]:
        response = snapshot.drain_predecessor(predecessor, successor, timeout)
        thread.start()
        assert acquired.wait(2)
        return response

    try:
        result = orch.run(
            conditional=replace(
                request,
                capture_runtime=lambda _: replace(snapshot, drain_predecessor=drain),
            )
        )
        assert time.monotonic() - contention_started[0] < 1
    finally:
        release.set()
        thread.join(2)
    assert not result.ok and not result.committed and not result.rolled_back
    assert events == ["spawn", "drain"]
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))


@pytest.mark.parametrize("post_spawn", [False, True])
def test_native_routing_thread_contention_has_bounded_owner_outcome(case: Case, post_spawn: bool) -> None:
    root, old, events, _, snapshot, request, orch = case
    acquired = threading.Event()
    release = threading.Event()
    contention_started: list[float] = []

    def hold() -> None:
        with routing._routing_lock(root):
            contention_started.append(time.monotonic())
            acquired.set()
            assert release.wait(5)

    thread = threading.Thread(target=hold)
    if post_spawn:

        def spawn(port: int) -> _Handle:
            thread.start()
            assert acquired.wait(2)
            return snapshot.spawn_passive(port)

        request = replace(
            request, capture_runtime=lambda _: replace(snapshot, spawn_passive=spawn)
        )
    else:
        thread.start()
        assert acquired.wait(2)
    try:
        result = orch.run(conditional=request, health_timeout=0)
        assert time.monotonic() - contention_started[0] < 1
    finally:
        release.set()
        thread.join(2)
    assert not result.ok and not result.committed
    assert events == (["spawn"] if post_spawn else [])
    assert present(routing.read_table(root))["active"] == old.to_dict()
    if post_spawn:
        assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))


def test_native_file_lock_deadline_does_not_publish(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has a native byte-lock test")
    import fcntl

    old = routing.publish_active(tmp_path, bind="127.0.0.1", port=61001)
    before = (tmp_path / "active.json").read_bytes()
    with (tmp_path / "active.lock").open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(routing.RoutingLockTimeout):
            routing.publish_active_with_previous_guarded(
                tmp_path,
                bind="127.0.0.1",
                port=61002,
                expected_active=old,
                lock_deadline=time.monotonic() + 0.05,
            )
        assert time.monotonic() - started < 1
    assert (tmp_path / "active.json").read_bytes() == before


def test_native_routing_does_not_treat_io_error_as_contention() -> None:
    import errno

    def denied() -> None:
        raise OSError(errno.EIO, "fixture I/O failure")

    with pytest.raises(OSError) as exc:
        routing._wait_for_lock(denied, time.monotonic() + 10)
    assert exc.value.errno == errno.EIO


def test_conditional_never_disposes_a_candidate_published_by_another_owner(case: Case) -> None:
    root, _, events, _, snapshot, request, orch = case

    def attest(endpoint: Endpoint) -> RuntimeAttestation:
        if endpoint.pid == 202:
            routing.publish_active(
                root,
                bind=endpoint.bind,
                port=endpoint.port,
                pid=endpoint.pid,
                version=endpoint.version,
                process_start_time=endpoint.process_start_time,
            )
        return snapshot.attest(endpoint)

    result = orch.run(
        conditional=replace(
            request,
            capture_runtime=lambda _: replace(snapshot, attest=attest),
        )
    )
    assert not result.ok and not result.rolled_back and not result.committed
    assert events == ["spawn"]
    assert present(routing.read_table(root))["active"]["pid"] == 202
    assert breadcrumb.is_stale(breadcrumb.read_breadcrumb(root))


def test_conditional_never_replaces_or_terminates_predecessor_as_candidate(case: Case) -> None:
    root, old, events, handle, _, request, orch = case
    handle.pid = present(old.pid)
    result = orch.run(conditional=request, health_timeout=0)
    assert not result.ok and not result.committed
    assert events == ["spawn"]
    assert present(routing.read_table(root))["active"] == old.to_dict()


def test_windows_native_lock_adapter_uses_only_bounded_nonblocking_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    calls: list[int] = []

    def locking(fd: int, mode: int, count: int) -> None:
        calls.append(mode)
        assert mode == 2 and count == 1
        raise OSError(errno.EACCES, "fixture mandatory byte lock held")

    monkeypatch.setitem(
        sys.modules,
        "msvcrt",
        SimpleNamespace(
            locking=locking,
            LK_LOCK=1,
            LK_NBLCK=2,
            LK_UNLCK=3,
        ),
    )
    monkeypatch.setattr(routing, "sys", SimpleNamespace(platform="win32"))
    started = time.monotonic()
    with pytest.raises(routing.RoutingLockTimeout):
        with routing._file_routing_lock(tmp_path, deadline=started + 0.02):
            pytest.fail("contended acquisition must not enter the mutation body")
    assert calls and set(calls) == {2}
    assert time.monotonic() - started < 1
