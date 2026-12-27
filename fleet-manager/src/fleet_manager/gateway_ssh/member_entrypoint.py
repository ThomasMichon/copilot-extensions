"""Packaged member actions composed by the existing directory and profile owners."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from ..gateway_ssh_policy import GatewaySSHPolicy
from ..ssh_directory import DirectoryUpdate
from .member_driver import (
    MemberProfilePublication,
    check_member_status,
    converge_member_profiles,
    parse_member_topology,
)
from .protocol import Refused


class DirectoryReader(Protocol):
    async def wait(self, after: int, *, seconds: int) -> DirectoryUpdate | None: ...


class _Decision(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


class _Policy(Protocol):
    def resolve(self, machine: str, environment: str) -> _Decision: ...


@dataclass(frozen=True)
class MemberOwner:
    """Selected by trusted local owner code, never loaded from topology input."""

    directory: DirectoryReader
    policy_digest: str
    environment: str
    public_key: str
    config_d: Path
    gateway_alias: str
    identity_file: Path
    validate_directory: Callable[[DirectoryUpdate], None]
    profiles_active: Callable[[], bool]
    supervisor_healthy: Callable[[], bool]
    publish: Callable[[DirectoryUpdate, MemberProfilePublication], None]


async def _snapshot(owner: MemberOwner, timeout: float) -> DirectoryUpdate | None:
    return await asyncio.wait_for(owner.directory.wait(0, seconds=0), min(timeout, 10.0))


def run_member(
    doc: dict[str, Any], domain: str, machine: str, *, owner: MemberOwner | None,
    verb: str, apply: bool, timeout: float,
) -> tuple[str, str]:
    topology = parse_member_topology(doc, domain, machine)
    if not isinstance(doc["ssh_domains"][domain]["gateway"], dict):
        raise Refused("Gateway member configuration must be a mapping")
    if owner is None:
        return "planned", "directory unavailable: no authenticated member source selected"
    try:
        update = asyncio.run(_snapshot(owner, timeout))
        if update is None:
            return "planned", "directory unavailable: no current directory"
        selected = DirectoryUpdate.parse(update.encoded)
    except Exception:
        return "planned", "directory unavailable: authenticated read or validation failed"

    snapshot = selected.to_dict()
    directory = snapshot["directory"]
    if directory["controller"] != topology.controller or directory["policy_digest"] != owner.policy_digest:
        return "planned", "directory unavailable: controller or policy does not match"
    admitted = next(
        (row for row in directory["machines"]
         if row["machine"] == machine and row["environment"] == owner.environment),
        None,
    )
    if (
        admitted is None or admitted["public_key"] != owner.public_key
        or doc["machines"][machine].get("environment", "linux") != owner.environment
    ):
        return "planned", "directory unavailable: local member identity not admitted"
    # A directory can contain several environments for a machine. Compare only
    # the registry-selected environment, never whichever row occurs last.
    directory["machines"] = [
        row for row in directory["machines"]
        if (entry := doc["machines"].get(row["machine"]))
        and isinstance(entry, dict)
        and row["environment"] == entry.get("environment", "linux")
    ]
    try:
        owner.validate_directory(selected)
        policy = cast(Callable[[object], _Policy], GatewaySSHPolicy.from_dict)(snapshot["policy"])
        local = policy.resolve(machine, owner.environment).to_dict()
        if topology.local_outbound and not local["effective_outbound"]:
            return "planned", "directory policy does not admit local outbound profiles"
        rows = {row["machine"]: row for row in directory["machines"]}
        managed_hops = {peer.machine for peer in topology.peers if peer.inbound}
        for peer in topology.peers:
            if not peer.inbound or not topology.local_outbound:
                continue
            environment = doc["machines"][peer.machine].get("environment", "linux")
            decision = policy.resolve(peer.machine, environment).to_dict()
            if not decision["effective_inbound"] or decision["controller"] != topology.controller:
                return "planned", "directory policy does not admit a declared inbound peer"
            path = decision["host_path"]
            if peer.via_machine is None:
                if path:
                    return "planned", "directory policy requires an undeclared mediation path"
            elif (
                not path or path[0]["machine"] != peer.via_machine
                or any(
                    (row := rows.get(hop["machine"])) is None
                    or row["environment"] != hop["environment"] for hop in path
                )
                or (peer.host_key is None and not rows.get(peer.machine, {}).get("host_key"))
            ):
                return "planned", "directory policy or accepted pins do not prove the declared mediation path"
            elif any(
                hop["machine"] != topology.local_machine and hop["machine"] not in managed_hops
                for hop in path
            ):
                return "planned", "declared mediation hop has no managed inbound profile"
            elif peer.user is None and peer.machine not in rows:
                return "planned", "directory unavailable: mediation target has no admitted or declared login"
    except Exception:
        return "planned", "directory unavailable: member admission or revision validation failed"

    try:
        if apply:
            converge_member_profiles(
                topology, directory, config_d=owner.config_d,
                gateway_alias=owner.gateway_alias, identity_file=owner.identity_file,
                publish=lambda publication: owner.publish(selected, publication),
            )
        status = check_member_status(
            topology, directory, config_d=owner.config_d,
            gateway_alias=owner.gateway_alias, identity_file=owner.identity_file,
            supervisor_healthy=owner.supervisor_healthy(),
        )
        if status["state"] == "ready" and not owner.profiles_active():
            return "planned", "managed Gateway SSH profiles are not active through the selected Include"
    except Exception:
        return "failed", "member profile owner or status check failed"
    state = str(status["state"])
    if verb == "setup":
        state = "applied" if apply and state == "ready" else "planned"
    return state, str(status["detail"])
