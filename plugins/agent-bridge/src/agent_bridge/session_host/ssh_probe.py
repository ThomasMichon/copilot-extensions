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
_PROC_STATUSES = frozenset({"absent", "unreadable", "zombie", "present"})
_AUTHORITY_STATES = frozenset({"skipped", "absent", "unreadable", "present", "malformed"})
_PID_DIGITS = 10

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


def _malformed(detail: str) -> ConnectionError:
    return ConnectionError(f"far-side Session Host probe output is malformed: {detail}")


def _is_digits(value: object) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit()


def _probe_pid(key: object) -> int:
    """A canonical decimal PID key; anything else (``"1_0"``, ``" 12"``) is malformed."""
    if not _is_digits(key) or len(str(key)) > _PID_DIGITS or str(int(str(key))) != key:
        raise _malformed(f"process key {str(key)[:32]!r}")
    return int(str(key))


def _process_reading(pid: int, reading: object) -> ProcessProbe:
    if not isinstance(reading, dict):
        raise _malformed(f"reading for pid {pid}")
    status = reading.get("status")
    ticks = reading.get("ticks", "")
    if status not in _PROC_STATUSES or not isinstance(ticks, str):
        raise _malformed(f"reading for pid {pid}")
    if (status == "present" or ticks) and not _is_digits(ticks):
        raise _malformed(f"start time for pid {pid}")
    return ProcessProbe(status, ticks)


def parse_probe_output(output: str) -> AuthorityProbe:
    """Parse probe output strictly; raises ``ConnectionError`` otherwise.

    The probe's verdicts decide whether a Host is dead, so output that does
    not have exactly the probe's shape -- a non-decimal PID key, an unknown
    status, a non-numeric start time, a non-string boot id -- is never
    coerced into a reading: it is inconclusive, like an unreachable machine.
    """
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise ConnectionError("far-side Session Host probe output is unreadable") from exc
    if not isinstance(data, dict) or data.get("marker") != PROBE_MARKER:
        raise ConnectionError("far-side Session Host probe output is unrecognised")
    authority = data.get("authority")
    record = data.get("record")
    boot_id = data.get("boot_id")
    raw_procs = data.get("procs", {})
    if authority not in _AUTHORITY_STATES:
        raise _malformed(f"authority status {str(authority)[:32]!r}")
    if record is not None and not isinstance(record, dict):
        raise _malformed("authority record")
    if (authority == "present") != (record is not None):
        raise _malformed("authority record")
    if not isinstance(boot_id, str):
        raise _malformed("boot id")
    if not isinstance(raw_procs, dict):
        raise _malformed("process readings")
    procs: dict[int, ProcessProbe] = {}
    for key, reading in raw_procs.items():
        pid = _probe_pid(key)
        procs[pid] = _process_reading(pid, reading)
    return AuthorityProbe(
        authority=authority,
        record=record if isinstance(record, dict) else None,
        boot_id=boot_id,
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


def _int_field(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def parse_authority(record: dict[str, Any], session_id: str) -> HostAuthority:
    """Validate a version-2 authority record; raises ``ValueError`` otherwise.

    Fields are checked by type, never coerced: a float or string PID could
    otherwise truncate to a different, absent process and fake a "gone".
    """
    raw_host = record.get("host_pid", record.get("pid"))
    host_pid = _int_field(raw_host)
    pid = _int_field(record.get("pid", raw_host))
    child_pid = _int_field(record.get("child_pid"))
    port = _int_field(record.get("port"))
    version = _int_field(record.get("version"))
    if host_pid is None or pid is None or child_pid is None or port is None or version is None:
        raise ValueError(f"authority record is invalid for {session_id}")
    fields = {
        key: record.get(key)
        for key in ("session_id", "state", "nonce", "boot_id")
    }
    host_ticks = record.get("host_start_ticks")
    child_ticks = record.get("child_start_ticks")
    if (
        not all(isinstance(value, str) for value in fields.values())
        or not _is_digits(host_ticks)
        or not _is_digits(child_ticks)
    ):
        raise ValueError(f"authority record is invalid for {session_id}")
    recorded_session = str(fields["session_id"])
    state = str(fields["state"])
    nonce = str(fields["nonce"])
    boot_id = str(fields["boot_id"])
    if (
        version != 2
        or recorded_session != session_id
        or pid != host_pid
        or host_pid <= 1
        or child_pid <= 1
        or port <= 0
        or state not in _STATES
        or not nonce
        or not boot_id
    ):
        raise ValueError(
            f"authority record does not identify a Host for {session_id} "
            f"(version={version}, recorded={recorded_session!r}, state={state!r})"
        )
    return HostAuthority(
        session_id=recorded_session, nonce=nonce, state=state, host_pid=host_pid,
        child_pid=child_pid, port=port, boot_id=boot_id, host_ticks=str(host_ticks),
        child_ticks=str(child_ticks), record=record,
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
