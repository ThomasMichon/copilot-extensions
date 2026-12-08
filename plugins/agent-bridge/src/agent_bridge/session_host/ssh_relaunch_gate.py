"""The read-only gate a mesh SSH Session Host launch must pass first.

A mesh machine is persistent: its authority file outlives reboots, its PIDs
can be reused by unrelated processes of the same account, and a Host's
detached session can outlive the Host itself. Before a launch,
:func:`relaunch_refusal` inspects the far side without signalling anything
and returns why the launch must not proceed, or ``None``:

* **Evidence.** The far side must expose a Linux boot id and a process table
  that shows pid 1. A POSIX shell alone is not enough: without both, the
  Host-owned verified stop (:mod:`.remote_stop`) could never prove the new
  launch gone, so a filtered ``/proc`` (``hidepid``) or a non-Linux system
  refuses.
* **Indexed launch.** A launch the host index recorded (:class:`IndexedLaunch`)
  is inspected only through a transport bound to its recorded machine (see
  :meth:`IndexedLaunch.binds`). Its authority must name the same nonce and
  both PIDs; without an authority, both recorded PIDs are required.
* **Session census.** Both recorded processes gone is not enough on the same
  boot: another member of the old detached session can survive them. The
  verified stop's read-only inspection (``inspect_only``) must report the old
  session empty, unless the far side has provably rebooted since.

Every reason is fixed text plus the closed vocabularies of
:mod:`.ssh_probe` and :data:`.remote_stop.REASONS`; none carries far-side
output.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .deferred_cleanup import DeferredCleanup
from .remote_stop import parse_stop_verdict, remote_stop_command
from .ssh_destination import recorded_destination
from .ssh_endpoint import checked_mesh_endpoint
from .ssh_probe import (
    AuthorityProbe,
    HostAuthority,
    ProbeTransport,
    host_liveness,
    owned_pids,
    parse_authority,
    probe_host,
    valid_pid,
)

#: Bound for one census command; the caller's inspection deadline bounds the
#: gate as a whole.
CENSUS_TIMEOUT = 30.0


def authority_of(probe: AuthorityProbe, session_id: str) -> HostAuthority | None:
    """The probe's validated authority, or ``None`` when absent or invalid."""
    if probe.authority != "present" or probe.record is None:
        return None
    try:
        return parse_authority(probe.record, session_id)
    except ValueError:
        return None


@dataclass(frozen=True)
class IndexedLaunch:
    """What the host index recorded for one mesh launch: its machine and processes.

    ``host_pid``/``child_pid`` are ``0`` when the record has none.
    """

    alias: str
    remote_dir: str
    destination: dict[str, str]
    nonce: str
    host_pid: int
    child_pid: int

    @classmethod
    def from_record(cls, record: Any) -> IndexedLaunch:
        """Validate an indexed mesh record; raises ``ValueError`` naming no value."""
        checked = checked_mesh_endpoint(
            getattr(record, "boundary", None), getattr(record, "endpoint", None),
        )
        nonce = getattr(record, "nonce", None)
        if not isinstance(nonce, str) or not nonce:
            raise ValueError("mesh SSH Session Host record has no launch nonce")
        pids = (getattr(record, "host_pid", None), getattr(record, "child_pid", None))
        # ``None``/``0`` mean "not recorded"; anything else is an in-range pid.
        if not all(
            pid is None or (type(pid) is int and pid == 0) or valid_pid(pid) for pid in pids
        ):
            raise ValueError("mesh SSH Session Host record has invalid PIDs")
        return cls(
            alias=str(checked["ssh"]["host_alias"]),
            remote_dir=str(checked["remote_dir"]),
            destination=recorded_destination(checked.get("ssh_destination")),
            nonce=nonce,
            host_pid=pids[0] or 0,
            child_pid=pids[1] or 0,
        )

    def binds(self, transport: object, remote_dir: object) -> bool:
        """Whether ``transport`` (and the spawner's ``remote_dir``) reach this launch.

        Only a transport rebuilt from the recorded endpoint is pinned to the
        recorded destination; a launch-time transport resolves its alias
        afresh and could reach another machine, so it never binds.
        """
        return (
            getattr(transport, "host_alias", None) == self.alias
            and getattr(transport, "remote_dir", None) == self.remote_dir
            and remote_dir == self.remote_dir
            and getattr(transport, "expected_destination", None) == self.destination
        )


async def relaunch_refusal(
    transport: ProbeTransport,
    authority_path: str,
    session_id: str,
    indexed: IndexedLaunch | None,
    *,
    cleanup: DeferredCleanup | None = None,
) -> str | None:
    """Why a launch for ``session_id`` must not proceed, or ``None`` (see module).

    Probe and census failures raise (the caller treats them as pending);
    nothing here signals or changes the far side.
    """
    probe = await probe_host(transport, authority_path, (1,), cleanup=cleanup)
    if not probe.boot_id or probe.process(1).status != "present":
        return "the far side shows no usable Linux boot id and process table"
    if probe.authority == "absent":
        if indexed is None:
            return None
        if indexed.host_pid <= 1 or indexed.child_pid <= 1:
            return "the indexed launch records an incomplete process pair"
        census = remote_stop_command(
            "", session_id, "", pids=(indexed.host_pid, indexed.child_pid), inspect_only=True,
        )
    else:
        authority = authority_of(probe, session_id)
        if authority is None:
            return f"its authority is {probe.authority} or invalid"
        if indexed is not None and (
            authority.nonce != indexed.nonce
            or (authority.host_pid, authority.child_pid) != (indexed.host_pid, indexed.child_pid)
        ):
            return "its authority names a different launch than the index"
        liveness = host_liveness(probe, authority)
        if liveness != "dead":
            return f"it is {liveness}"
        census = remote_stop_command(
            authority_path, session_id, authority.nonce, pids=owned_pids(authority),
            boot_id=authority.boot_id, inspect_only=True,
        )
    returncode, output, _err = await transport.run(census, timeout=CENSUS_TIMEOUT)
    verdict = parse_stop_verdict(returncode, output)
    if not verdict.gone:
        return f"its session is not provably empty ({verdict.reason})"
    return None
