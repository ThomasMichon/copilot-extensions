"""Read-only Vault admission that cannot fall back to generation replacement."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_procutil._daemon_instance_identity import birth_identity, path_identity
from zdd.private_protocol import Deadline, PeerIdentity

from . import config, serving_context
from . import service_generation as generation
from .cutover import negotiate_auth_state
from .rendezvous import Endpoint, _open_endpoint, is_local_native_endpoint, read_endpoint_strict
from .service_handoff import peer_identity
from .service_predecessor import Predecessor

if TYPE_CHECKING:
    from .service import VaultService


_REQUEST: dict[str, Any] = {"action": "ping", "health_only": True, "cooperative_readiness": True}
_PROTOCOL = 1
_CAPABILITY_FILE = "cooperative-readiness.json"
_BOUND = 4096
_TIMEOUT = 2.0


def _slot_evidence() -> tuple[str, tuple[str, str]]:
    slot = generation.PROCESS_SLOT
    root = config.home_dir()
    marker = slot / ".runtime-bootstrap" / "runtime-generation"
    if slot.parent != root / "versions" or generation.selected_slot() != slot:
        raise ValueError("No selected installed slot")
    for path in (root, slot.parent, slot, marker.parent, marker):
        info = path.lstat()
        ordinary = stat.S_ISREG(info.st_mode) if path == marker else stat.S_ISDIR(info.st_mode)
        if (
            not ordinary
            or path.resolve(strict=True) != path
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise ValueError("Invalid selected slot provenance")
    identity = path_identity(slot)
    with marker.open("rb") as stream:
        value = stream.read(65).strip()
    if (
        not re.fullmatch(rb"[0-9a-f]{32}", value)
        or value.decode("ascii") != generation.PROCESS_GENERATION
    ):
        raise ValueError("No exact selected generation marker")
    if generation.selected_slot() != slot or path_identity(slot) != identity:
        raise ValueError("Selected physical Vault slot changed")
    return generation.PROCESS_GENERATION, identity


def _probe(endpoint: Endpoint, peer: PeerIdentity) -> dict[str, Any] | None:
    if config.IS_WINDOWS:
        from .winpipe import pipe_send

        return pipe_send(endpoint.address, _REQUEST, _TIMEOUT, expected_peer=peer)
    from zdd.private_unix import connect

    deadline = Deadline(_TIMEOUT)
    request = json.dumps(_REQUEST).encode("ascii") + b"\n"
    with closing(connect(Path(endpoint.address), peer, deadline)) as channel:
        channel.write_all(request, deadline)
        buffer = bytearray()
        for _ in range(_BOUND):
            chunk = channel.read_exact(1, deadline)
            if chunk == b"\n":
                reply = json.loads(buffer)
                return reply if isinstance(reply, dict) else None
            buffer.extend(chunk)
    return None


def _capability(
    endpoint: Endpoint, slot: tuple[str, tuple[str, str]], birth: str,
) -> dict[str, object]:
    return {
        "protocol": _PROTOCOL,
        "endpoint": endpoint.to_record(),
        "generation": slot[0],
        "slot_identity": list(slot[1]),
        "birth": birth,
    }


def publish_capability(root: Path) -> None:
    """Advertise non-mutating probing for this exact installed native owner."""
    temporary: Path | None = None
    try:
        endpoint = read_endpoint_strict(root)
        if endpoint is None or endpoint.pid != os.getpid():
            return
        record = _capability(endpoint, _slot_evidence(), birth_identity(endpoint.pid))
        with tempfile.NamedTemporaryFile(dir=root, prefix=".cooperative-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(record).encode("utf-8"))
        temporary.replace(root / _CAPABILITY_FILE)
    except (OSError, ValueError, RuntimeError):
        # Ordinary service startup never depends on this optional proof.
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _advertises(root: Path, expected: dict[str, object]) -> bool:
    path = root / _CAPABILITY_FILE
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or path.resolve(strict=True) != path
        ):
            return False
        with _open_endpoint(path) as stream:
            raw = stream.read(_BOUND + 1)
        if len(raw) > _BOUND:
            return False
        actual = json.loads(raw)
        return (
            isinstance(actual, dict)
            and type(actual.get("protocol")) is int
            and actual == expected
        )
    except (OSError, ValueError, RuntimeError):
        return False


def _refuse(code: str, reason: str) -> serving_context.ServingContextError:
    return serving_context.ServingContextError(code, reason)


def check() -> None:
    """Confirm an already-serving selected owner, not permission to replace it."""
    root = config.run_dir()
    try:
        slot = _slot_evidence()
        endpoint = read_endpoint_strict(root)
        # Do not dial TCP, a configured override, or a different installation.
        if endpoint is None or not is_local_native_endpoint(
            endpoint, is_windows=config.IS_WINDOWS
        ):
            raise ValueError("No native endpoint")
        previous = Predecessor.capture(endpoint, config.home_dir())
    except (OSError, ValueError, RuntimeError):
        raise _refuse(
            "owner_evidence_unavailable",
            "Exact local Vault ownership could not be verified",
        ) from None
    if previous is None:
        raise _refuse(
            "owner_evidence_unavailable", "Exact local Vault ownership could not be verified"
        )
    if not Path(previous.record["source"]).is_relative_to(generation.PROCESS_SLOT):
        raise _refuse(
            "cooperative_prepublication_unavailable",
            "A different Vault generation owns discovery; "
            "private auth transfer does not prove a safe replacement",
        )
    expected = _capability(endpoint, slot, previous.record["birth"])
    if not _advertises(root, expected):
        raise _refuse(
            "cooperative_capability_unproved",
            "No non-mutating readiness capability is bound to this incumbent",
        )
    peer: PeerIdentity | None = None
    try:
        peer = peer_identity(previous.pid)
        if birth_identity(previous.pid) != previous.record["birth"]:
            raise ValueError("Incumbent process changed")
        response = _probe(endpoint, peer)
    except (OSError, ValueError, RuntimeError):
        response = None
    if (
        peer is None or response is None
        or not generation.same_generation(response)
        or response["pid"] != previous.pid
        or type(response.get("cooperative_readiness_protocol")) is not int
        or response["cooperative_readiness_protocol"] != _PROTOCOL
        or negotiate_auth_state(response.get("auth_handoff_versions")) is None
        or response.get("accepting_work") is not True
    ):
        raise _refuse(
            "cooperative_readiness_unproved",
            "The native Vault did not confirm compatible serving readiness",
        )
    try:
        current = Predecessor.capture(endpoint, config.home_dir())
        if (
            current is None
            or current.record != previous.record
            or peer_identity(previous.pid) != peer
            or read_endpoint_strict(root) != endpoint
            or _slot_evidence() != slot
            or not _advertises(root, expected)
        ):
            raise ValueError("Vault proof changed")
    except (OSError, ValueError, RuntimeError):
        raise _refuse(
            "owner_evidence_changed",
            "The selected native Vault proof changed or could not be read",
        ) from None
    context = response.get("serving_context")
    if (
        not serving_context.verified_local_owner(response, is_windows=config.IS_WINDOWS)
        or not isinstance(context, dict)
        or context.get("primary_at_start") not in ("empty", "readable")
    ):
        raise _refuse(
            "cache_context_unproved",
            "The native Vault did not confirm usable primary cache context",
        )


def readiness_response(service: VaultService, transport: str) -> dict[str, Any]:
    """Return fresh primary-cache context, without normal ping's keepalive or backend lookup."""
    if transport != ("pipe" if config.IS_WINDOWS else "unix") or not service._runtime_can_work:
        return {"ok": False}
    try:
        context = serving_context.verify()
    except serving_context.ServingContextError:
        context = {"state": "unverified"}
    health = service._generation_health()
    return {
        key: health[key]
        for key in (
            "ok",
            "pid",
            "accepting_work",
            "generation_protocol",
            "runtime_generation",
            "auth_handoff_versions",
        )
    } | {"cooperative_readiness_protocol": _PROTOCOL, "serving_context": context}
