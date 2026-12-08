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

import asyncio
import json
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .authority_read import LOAD_SNIPPET
from .deferred_cleanup import DeferredCleanup

# Re-exported: callers validate far-side paths and report failures the same way.
from .ssh_destination import SshDestinationError, safe_token
from .ssh_destination import checked_remote_path as checked_remote_path
from .ssh_destination import remote_failure as remote_failure
from .strict_json import StrictJsonError, strict_loads
from .unchained import raise_unchained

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
#: Linux ``PID_MAX_LIMIT`` (64-bit): no process id is larger.
MAX_PID = 4_194_304
#: The highest TCP port an authority record can name.
_MAX_PORT = 65535
#: Fields every probe emits; ``marker`` is checked separately.
_PROBE_FIELDS = ("authority", "record", "boot_id", "procs")
#: Tracks the cleanup of probes abandoned at their deadline when the caller
#: does not supply its own :class:`DeferredCleanup`.
_ABANDONED = DeferredCleanup()

# The boot id is read exactly as the launcher records it (``read().strip()``):
# a differing boot id proves a reboot, so the probe must reproduce the
# writer's encoding byte for byte rather than normalize it differently.
_PROBE_SCRIPT = """
import json
import os
import stat
import sys
""" + LOAD_SNIPPET + """
args = json.loads(ARGS)
result = {"marker": args["marker"], "authority": "skipped", "record": None}
pids = [int(pid) for pid in args["pids"]]
path = args["path"]
if path:
    record, problem, _text = load(path)
    if record is None:
        result["authority"] = problem.rsplit(" ", 1)[-1]
    else:
        result["authority"] = "present"
        result["record"] = record
        for key in ("host_pid", "pid", "child_pid"):
            try:
                pids.append(int(record.get(key) or 0))
            except (TypeError, ValueError, OverflowError):
                pass
try:
    with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
        result["boot_id"] = handle.read().strip()
except OSError:
    result["boot_id"] = ""
procs = {}
procfs = os.path.isfile("/proc/self/stat")
for pid in sorted({pid for pid in pids if pid > 0}):
    if not procfs:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            line = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        procs[str(pid)] = {"status": "absent"}
        continue
    except OSError:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    close = line.rfind(")")
    fields = line[close + 2:].split() if close >= 0 else []
    if len(fields) < 20:
        procs[str(pid)] = {"status": "unreadable"}
        continue
    procs[str(pid)] = {
        "status": "zombie" if fields[0] in ("Z", "X") else "present",
        "ticks": fields[19],
    }
result["procs"] = procs
try:
    reply = json.dumps(result)
except (ValueError, RecursionError):
    result["authority"], result["record"] = "malformed", None
    reply = json.dumps(result)
sys.stdout.write(reply)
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
    """Command reading ``path`` plus the boot id and every relevant process.

    ``path`` is ``""`` (processes only) or a :func:`checked_remote_path`;
    ``pids`` are ``int`` (never ``bool``) process ids in ``1..MAX_PID``.
    Raises ``ValueError`` otherwise, naming neither.
    """
    if path != "":
        checked_remote_path(path)
    if not isinstance(pids, (list, tuple)) or not all(valid_pid(pid) for pid in pids):
        raise ValueError("probe process ids must be integers in 1..MAX_PID")
    args = json.dumps({"marker": PROBE_MARKER, "path": path, "pids": list(pids)})
    script = f"ARGS = {args!r}\n{_PROBE_SCRIPT}"
    return f"python3 -I -S -c {shlex.quote(script)}"


def _malformed(detail: str) -> ConnectionError:
    """Malformed probe output; ``detail`` names the field, never its value."""
    return ConnectionError(f"far-side Session Host probe output is malformed: {detail}")


def valid_pid(value: object) -> bool:
    """An ``int`` (never ``bool``) process id in ``1..MAX_PID``."""
    return type(value) is int and 0 < value <= MAX_PID


def _is_digits(value: object) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit()


def _probe_pid(key: object) -> int:
    """A canonical decimal PID key; anything else (``"1_0"``, ``" 12"``) is malformed."""
    if not _is_digits(key) or len(str(key)) > _PID_DIGITS or str(int(str(key))) != key:
        raise _malformed("process key")
    pid = int(str(key))
    if not valid_pid(pid):
        raise _malformed("process key")
    return pid


def _process_reading(reading: object) -> ProcessProbe:
    if not isinstance(reading, dict):
        raise _malformed("process reading")
    status = reading.get("status")
    ticks = reading.get("ticks", "")
    # Type before membership: an array or object status would otherwise
    # escape as TypeError instead of an inconclusive reading.
    if not isinstance(status, str) or status not in _PROC_STATUSES:
        raise _malformed("process reading")
    if not isinstance(ticks, str):
        raise _malformed("process reading")
    # The script reports start ticks for every present or zombie process, so
    # one without them is partial output, never proof the process is gone.
    if (status in ("present", "zombie") or ticks) and not _is_digits(ticks):
        raise _malformed("process start time")
    return ProcessProbe(status, ticks)


def parse_probe_output(output: object) -> AuthorityProbe:
    """Parse probe output strictly; raises ``ConnectionError`` otherwise.

    The probe's verdicts decide whether a Host is dead, so output that does
    not have exactly the probe's shape -- a missing field, a value of the
    wrong JSON type, a non-decimal PID key, an unknown status, a non-numeric
    start time, a repeated object name or a non-finite number -- is never
    coerced into a reading: it is inconclusive, like an unreachable machine.
    Every value is type-checked before it is compared or looked up, so no
    shape can escape as another exception type.

    ``output`` is parsed as received: JSON already tolerates surrounding
    whitespace, so nothing is stripped first. Errors name the failed field,
    never a value, and carry no ``__cause__`` or ``__context__``, even when
    the caller is handling another exception.
    """
    try:
        return _parse_probe_output(output)
    except ConnectionError as error:
        failure = error
    raise_unchained(failure)


def _parse_probe_output(output: object) -> AuthorityProbe:
    data: object = None
    if isinstance(output, str):
        try:
            data = strict_loads(output)
        except StrictJsonError:
            data = None
    if data is None:
        raise ConnectionError("far-side Session Host probe output is unreadable")
    if not isinstance(data, dict) or data.get("marker") != PROBE_MARKER:
        raise ConnectionError("far-side Session Host probe output is unrecognised")
    missing = [key for key in _PROBE_FIELDS if key not in data]
    if missing:
        raise _malformed(f"missing {', '.join(missing)}")
    authority = data["authority"]
    record = data["record"]
    boot_id = data["boot_id"]
    raw_procs = data["procs"]
    if not isinstance(authority, str) or authority not in _AUTHORITY_STATES:
        raise _malformed("authority status")
    if record is not None and not isinstance(record, dict):
        raise _malformed("authority record")
    if (authority == "present") != (record is not None):
        raise _malformed("authority record")
    # The far side reports the boot id exactly as the launcher records it
    # (stripped); a value with whitespace or control characters can only be
    # corrupt, and a boot-id mismatch would otherwise read as a reboot.
    if not isinstance(boot_id, str) or (boot_id and not _boot_token(boot_id)):
        raise _malformed("boot id")
    if not isinstance(raw_procs, dict):
        raise _malformed("process readings")
    procs: dict[int, ProcessProbe] = {}
    for key, reading in raw_procs.items():
        pid = _probe_pid(key)
        procs[pid] = _process_reading(reading)
    return AuthorityProbe(
        authority=authority,
        record=record if isinstance(record, dict) else None,
        boot_id=boot_id,
        procs=procs,
    )


async def probe_host(
    transport: ProbeTransport, path: str, pids: list[int] | tuple[int, ...] = (),
    *, timeout: float = 30.0, cleanup: DeferredCleanup | None = None,
) -> AuthorityProbe:
    """Run one read-only probe; any transport or parse failure is inconclusive.

    Every failure is a value-free ``ConnectionError`` with no ``__cause__``
    or ``__context__`` (even inside the caller's ``except``), never a reading:

    * an invalid ``path`` or process id (only a corrupt record produces one;
      it is never sent to the far side);
    * any exception from ``transport.run`` -- an ssh-manager
      ``ConnectionError`` (whose message can hold the login user, host or
      raw ``ssh`` output), ``OSError``, ``TimeoutError``, ``RuntimeError``,
      ... -- except the transport's own value-free
      :class:`SshDestinationError`, which keeps its type and message but,
      like every other failure, loses the chain it picked up on the way
      (retrieving it from the bounded wait inside the caller's ``except``
      attaches the caller's exception);
    * a transport that outlives ``timeout``: one deadline covers the whole
      probe, even a transport that ignores its own ``timeout`` or shields
      its cancellation cleanup -- that cleanup continues, tracked by
      ``cleanup`` (the caller's, which it closes; otherwise this module's);
    * an ``ssh`` failure the transport reports as exit 255 (any non-zero
      exit is inconclusive, never a reading);
    * a reply that is not ``(int, str, str | None)``, a non-zero exit, or
      output :func:`parse_probe_output` rejects.

    ``CancelledError`` is a ``BaseException`` and always propagates.
    """
    try:
        return await _probe_host(transport, path, pids, timeout=timeout, cleanup=cleanup)
    except ConnectionError as error:  # SshDestinationError included, same object
        failure = error
    # Raised from an ordinary resume, never through a throw into the task,
    # which would chain each awaiting frame's handled exception back on.
    await asyncio.sleep(0)
    raise_unchained(failure)


async def _probe_host(
    transport: ProbeTransport, path: str, pids: list[int] | tuple[int, ...],
    *, timeout: float, cleanup: DeferredCleanup | None,
) -> AuthorityProbe:
    command: str | None
    try:
        command = build_probe_command(path, pids)
    except (TypeError, ValueError):
        command = None
    if command is None:
        raise ConnectionError(
            "far-side Session Host probe refused an invalid path or process id"
        )
    budget = max(timeout, 0.0)
    reply: object = None
    outcome = "failed"
    try:
        tracker = cleanup if cleanup is not None else _ABANDONED
        reply = await tracker.within(transport.run(command, timeout=budget), budget)
    except SshDestinationError:
        raise
    except (TimeoutError, asyncio.TimeoutError):
        outcome = "timed out"
    except Exception:  # noqa: BLE001 -- normalized below, never chained
        reply = None
    if reply is None:
        raise ConnectionError(f"far-side Session Host probe {outcome}")
    return _probe_reply(reply)


def _probe_reply(reply: object) -> AuthorityProbe:
    """Classify a transport reply; malformed or failed replies are inconclusive."""
    if not isinstance(reply, tuple) or len(reply) != 3:
        raise ConnectionError("far-side Session Host probe reply is malformed")
    rc, out, err = reply
    if type(rc) is not int or not (err is None or isinstance(err, str)):
        raise ConnectionError("far-side Session Host probe reply is malformed")
    if rc != 0:
        raise ConnectionError(f"far-side Session Host probe failed ({remote_failure(rc, err)})")
    return parse_probe_output(out)


def _int_field(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def parse_authority(record: dict[str, Any], session_id: str) -> HostAuthority:
    """Validate a version-2 authority record; raises ``ValueError`` otherwise.

    Fields are checked by type, never coerced: a float or string PID could
    otherwise truncate to a different, absent process and fake a "gone".
    """
    if not isinstance(record, dict):
        raise ValueError(f"authority record is invalid for {session_id}")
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
    failed = [
        name for name, bad in (
            ("version", version != 2),
            ("session_id", recorded_session != session_id),
            ("pid", pid != host_pid or host_pid <= 1 or host_pid > MAX_PID),
            ("child_pid", child_pid <= 1 or child_pid > MAX_PID),
            ("port", not 0 < port <= _MAX_PORT),
            ("state", state not in _STATES),
            ("nonce", not nonce),
            ("boot_id", not _boot_token(boot_id)),
        ) if bad
    ]
    if failed:
        # Names the failed checks only; far-side values are never echoed.
        raise ValueError(
            f"authority record does not identify a Host for {session_id} "
            f"(failed: {', '.join(failed)})"
        )
    return HostAuthority(
        session_id=recorded_session, nonce=nonce, state=state, host_pid=host_pid,
        child_pid=child_pid, port=port, boot_id=boot_id, host_ticks=str(host_ticks),
        child_ticks=str(child_ticks), record=record,
    )


def _boot_token(value: str) -> bool:
    """An ASCII token, as the kernel writes a boot id.

    Any other spelling is corrupt, and comparing it would read as a reboot.
    """
    return value.isascii() and safe_token(value)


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
