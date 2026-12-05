"""Read-only far-side inspection of a mesh SSH Session Host.

The far side of a mesh SSH Host is a persistent machine: its authority file
survives reboots and its PIDs can be reused by unrelated processes of the same
account. This module only *reads* -- the authority file, the kernel boot id and
``/proc/<pid>/stat`` -- and classifies what it saw. Nothing here signals a
process or changes a file, so a wrong answer can at worst leave a Host
running or retain a record; it can never stop an unrelated process.

Process identity uses the start time (field 22 of ``/proc/<pid>/stat``) parsed
past the parenthesised command name, which is stable even when that name
contains spaces or is renamed later. A recorded start time that does not equal
that parse -- including one the launcher captured with a plain whitespace split
while the command name contained a space -- is never treated as a match. It is
not proof of death either: classification falls back to "unknown", which
callers treat as inconclusive.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

PROBE_MARKER = "__AGENT_BRIDGE_SSH_HOST_PROBE__"

#: ``gone``: provably not the recorded process (absent, zombie, or a new boot).
#: ``match``: the recorded process, same boot and start time.
#: ``unknown``: anything else -- unreadable, or a present process whose start
#: time does not match the record.
Identity = Literal["gone", "match", "unknown"]
Liveness = Literal["dead", "live", "inconclusive"]
_STATES = frozenset({"running", "stopped", "child_exited"})

_PROBE_SCRIPT = """
import json
import os
import sys

args = json.loads(ARGS)
result = {"marker": args["marker"], "authority": "skipped", "record": None}
pids = [int(pid) for pid in args["pids"]]
path = args["path"]
if path:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        result["authority"] = "absent"
    except OSError:
        result["authority"] = "unreadable"
    else:
        try:
            record = json.loads(text)
        except ValueError:
            record = None
        if isinstance(record, dict):
            result["authority"] = "present"
            result["record"] = record
            for key in ("host_pid", "pid", "child_pid"):
                try:
                    pids.append(int(record.get(key) or 0))
                except (TypeError, ValueError):
                    pass
        else:
            result["authority"] = "malformed"
try:
    with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
        result["boot_id"] = handle.read().strip()
except OSError:
    result["boot_id"] = ""
procs = {}
procfs = os.path.isfile("/proc/self/stat")
for pid in sorted({pid for pid in pids if pid > 1}):
    if not procfs:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            stat = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        procs[str(pid)] = {"status": "absent"}
        continue
    except OSError:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    close = stat.rfind(")")
    fields = stat[close + 2:].split() if close >= 0 else []
    if len(fields) < 20:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    procs[str(pid)] = {
        "status": "zombie" if fields[0] in ("Z", "X") else "present",
        "ticks": fields[19],
    }
result["procs"] = procs
sys.stdout.write(json.dumps(result))
"""


class ProbeTransport(Protocol):
    async def run(self, command: str, *, timeout: float = ...) -> tuple[int, str, str]: ...


@dataclass(frozen=True)
class ProcessProbe:
    """One ``/proc/<pid>/stat`` reading."""

    status: str
    ticks: str = ""

    @property
    def gone(self) -> bool:
        return self.status in ("absent", "zombie")


@dataclass(frozen=True)
class AuthorityProbe:
    """Authority file, boot id and process readings from one far-side probe."""

    authority: str
    record: dict[str, Any] | None
    boot_id: str
    procs: dict[int, ProcessProbe] = field(default_factory=dict)

    def process(self, pid: int) -> ProcessProbe:
        return self.procs.get(pid, ProcessProbe("unreadable"))


@dataclass(frozen=True)
class HostAuthority:
    """The validated identity fields of a version-2 authority record."""

    session_id: str
    nonce: str
    state: str
    host_pid: int
    child_pid: int
    port: int
    boot_id: str
    host_ticks: str
    child_ticks: str
    record: dict[str, Any]


def build_probe_command(path: str, pids: list[int] | tuple[int, ...] = ()) -> str:
    """Command reading ``path`` plus the boot id and every relevant process."""
    args = json.dumps({
        "marker": PROBE_MARKER, "path": path, "pids": [int(pid) for pid in pids],
    })
    script = f"ARGS = {args!r}\n{_PROBE_SCRIPT}"
    return f"python3 -I -S -c {shlex.quote(script)}"


def parse_probe_output(output: str) -> AuthorityProbe:
    """Parse probe output; raises ``ConnectionError`` when it is not a probe."""
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise ConnectionError("far-side Session Host probe output is unreadable") from exc
    if not isinstance(data, dict) or data.get("marker") != PROBE_MARKER:
        raise ConnectionError("far-side Session Host probe output is unrecognised")
    record = data.get("record")
    procs: dict[int, ProcessProbe] = {}
    for pid, reading in (data.get("procs") or {}).items():
        if not isinstance(reading, dict):
            continue
        procs[int(pid)] = ProcessProbe(
            str(reading.get("status") or "unreadable"),
            str(reading.get("ticks") or ""),
        )
    return AuthorityProbe(
        authority=str(data.get("authority") or "unreadable"),
        record=record if isinstance(record, dict) else None,
        boot_id=str(data.get("boot_id") or ""),
        procs=procs,
    )


async def probe_host(
    transport: ProbeTransport, path: str, pids: list[int] | tuple[int, ...] = (),
    *, timeout: float = 30.0,
) -> AuthorityProbe:
    """Run one read-only probe; any transport or parse failure is inconclusive."""
    rc, out, err = await transport.run(build_probe_command(path, pids), timeout=timeout)
    if rc != 0:
        raise ConnectionError(
            f"far-side Session Host probe failed (rc={rc}): {(err or out or '').strip()}"
        )
    return parse_probe_output((out or "").strip())


def parse_authority(record: dict[str, Any], session_id: str) -> HostAuthority:
    """Validate a version-2 authority record; raises ``ValueError`` otherwise."""
    try:
        recorded_session = str(record["session_id"])
        host_pid = int(record.get("host_pid", record["pid"]))
        child_pid = int(record["child_pid"])
        port = int(record["port"])
        version = int(record.get("version", 0))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"authority record is invalid for {session_id}") from exc
    state = str(record.get("state") or "")
    nonce = str(record.get("nonce") or "")
    boot_id = str(record.get("boot_id") or "")
    host_ticks = str(record.get("host_start_ticks") or "")
    child_ticks = str(record.get("child_start_ticks") or "")
    if (
        version != 2
        or recorded_session != session_id
        or host_pid <= 1
        or child_pid <= 1
        or port <= 0
        or state not in _STATES
        or not nonce
        or not boot_id
        or not host_ticks
        or not child_ticks
    ):
        raise ValueError(
            f"authority record does not identify a Host for {session_id} "
            f"(version={version}, recorded={recorded_session!r}, state={state!r})"
        )
    return HostAuthority(
        session_id=recorded_session, nonce=nonce, state=state, host_pid=host_pid,
        child_pid=child_pid, port=port, boot_id=boot_id, host_ticks=host_ticks,
        child_ticks=child_ticks, record=record,
    )


def process_identity(
    probe: AuthorityProbe, pid: int, recorded_ticks: str, recorded_boot: str,
) -> Identity:
    """Whether ``pid`` is still the recorded process."""
    if not probe.boot_id:
        # No boot id means no Linux procfs view: nothing can be proven.
        return "unknown"
    if recorded_boot and probe.boot_id != recorded_boot:
        return "gone"
    reading = probe.process(pid)
    if reading.gone:
        return "gone"
    if (
        reading.status == "present"
        and recorded_boot
        and probe.boot_id == recorded_boot
        and recorded_ticks
        and recorded_ticks == reading.ticks
    ):
        return "match"
    return "unknown"


def host_liveness(probe: AuthorityProbe, authority: HostAuthority) -> Liveness:
    """Classify the recorded Host from one probe.

    ``dead`` needs both recorded processes provably gone. ``live`` needs the
    Host to match and its child to agree with the recorded state. Everything
    else -- including a lone survivor or a start-time mismatch -- is
    ``inconclusive`` and must keep the record and target ownership.

    The Host publishes ``child_exited`` only after it has waited on its child,
    so that state alone proves the recorded child gone; whatever now holds the
    child's PID is unrelated and must not block the verdict.
    """
    host = process_identity(probe, authority.host_pid, authority.host_ticks, authority.boot_id)
    if authority.state == "child_exited" and probe.boot_id:
        child: Identity = "gone"
    else:
        child = process_identity(
            probe, authority.child_pid, authority.child_ticks, authority.boot_id,
        )
    if host == "gone" and child == "gone":
        return "dead"
    if host == "match" and (
        (child == "match" and authority.state == "running")
        or (child == "gone" and authority.state == "child_exited")
    ):
        return "live"
    return "inconclusive"


def owned_pids(authority: HostAuthority) -> tuple[int, ...]:
    """Recorded processes whose exit a stop must still prove."""
    if authority.state == "child_exited":
        return (authority.host_pid,)
    return (authority.host_pid, authority.child_pid)


def exited_since(before: ProcessProbe, after: ProcessProbe, *, rebooted: bool) -> bool:
    """Whether the process seen as ``before`` has exited by ``after``.

    A different start time at the same PID proves the earlier process exited;
    the comparison uses the stable parse, so a rename cannot fake it.
    """
    if rebooted or after.gone:
        return True
    return (
        before.status == "present" and after.status == "present"
        and bool(before.ticks) and bool(after.ticks) and before.ticks != after.ticks
    )
