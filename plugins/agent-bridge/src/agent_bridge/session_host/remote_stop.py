"""Host-owned stop of a far-side (CodeSpace or container) Session Host.

The bridge never signals a far-side process. To stop a launch it asks that
launch's own Session Host to terminate its child tree, then verifies the
result read-only:

* **Host-owned termination.** :func:`remote_stop_command` runs a short script
  on the far side. While the Host recorded in the authority file is still the
  recorded process (same kernel boot, same start time, still its own session
  leader), the script dials the Host's loopback port, presents ATTACH with the
  launch nonce read from that authority file and sends TERMINATE. The Host
  kills its child tree itself and, under its ``acp`` lifetime, exits with it.
  A Host whose nonce, session, version or lifetime does not match is never
  asked to stop.
* **Read-only verification.** The launch is *gone* only on positive evidence:
  a new boot; the Host's pid absent or a zombie and no live process left in
  the Host's session (the Host is its own session leader, so every process it
  started stays in that session unless it deliberately leaves it); or the
  Host's pid naming a process that is neither the recorded start time nor that
  session's leader. Linux never reuses a pid while it still names a session, so
  that last case proves the session is empty. Emptiness needs two consecutive
  complete scans of ``/proc`` that agree (see ``_CENSUS``): a member can fork
  and exit while one scan runs, so a single scan, or one that lost a pid
  mid-read, proves nothing and a census that never settles stays pending.
  A zombie counts as dead only once its task list holds no other thread (see
  ``_OBSERVE``): a leader that called ``pthread_exit()`` is a zombie while
  its other threads still run.
* **Pending when unsure.** Anything else -- an unreadable authority, boot id
  or ``/proc`` entry, a ``/proc`` view that may hide processes (see
  ``_VERDICT``), a Host held by another front, a child or session member that
  outlives its Host, a Host that does not exit in time -- is *pending*.
  Callers that await the verdict keep their record and refuse a relaunch
  beside it; a later stop recomputes the same evidence from scratch, so a
  retry can never forget a survivor.
* **Exact authority retirement.** Only a launch-abort asks for the authority
  file to be retired. The file is first renamed to a private name, which
  captures exactly the inode that was published at that instant; it is removed
  only if it still names this session and launch nonce, and is otherwise linked
  back without replacing anything published since. No other path removes the
  file.

A process that leaves the Host's session (``setsid`` or a daemonizing double
fork) is outside this custody; the Host's own tree-kill is the only owner that
can see it.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from dataclasses import dataclass

from .ssh_destination import checked_remote_path

STOP_MARKER = "__AGENT_BRIDGE_SESSION_HOST_STOP__"
PROCFS_VIEW_MARKER = "__AGENT_BRIDGE_SESSION_HOST_PROCFS_VIEW__"

#: Upper bound on how long the far side waits for the Host to exit.
MAX_WAIT_SECONDS = 60.0
#: Linux ``PID_MAX_LIMIT`` (64-bit): no process id is larger.
_MAX_PID = 4_194_304

#: Every reason the far-side script or the parser can report. Reasons are a
#: closed vocabulary so a verdict can be logged without echoing far-side output.
REASONS = frozenset({
    "host exited",
    "host pid was reused",
    "far side rebooted",
    "authority absent",
    "authority unreadable",
    "authority malformed",
    "authority names a different launch",
    "authority version unsupported",
    "host lifetime is not acp",
    "authority lacks process identity",
    "boot id unreadable",
    "process evidence unreadable",
    "host identity is ambiguous",
    "child outlived its host",
    "session members outlived the host",
    "session census unsettled",
    "process view filtered",
    "a recorded pid is present without an authority",
    "host port unreachable",
    "host refused the stop request",
    "host did not exit",
    "authority retirement failed",
    "stop command failed",
    "stop output missing",
    "stop output malformed",
})
_AUTHORITY_OUTCOMES = frozenset({"kept", "retired", "superseded", "absent", "failed"})


#: One settled census of a launch's session, kept separate so its interleavings
#: can be exercised directly. ``census(leader)`` is "empty" only after two
#: consecutive complete scans of /proc find no live member of the session and
#: the same dead (zombie) members. A scan is complete only when the listing was
#: read and every listed pid was then observed; a pid that vanished between the
#: listing and its read may have forked a member the listing missed, so that
#: scan proves nothing. A pid read back as a process that started no earlier
#: than the listing (its start time, in clock ticks since boot, is not below
#: the ``CLOCK_BOOTTIME`` tick taken just before ``listdir()``) is not provably
#: the process listed: the listed one may have exited and its pid been reused,
#: so that scan is incomplete too. A member forked after one scan's listing
#: descends from a process that scan listed: that process was seen live
#: (caught), seen dead (so a second scan finds the child it left, or the child
#: dies and changes the dead set), or vanished or was replaced (incomplete). Anything else is "members",
#: "unreadable" or, after the bounded attempts, "unsettled". The script never
#: signals, so nothing is killed between scans. An unrelated process exiting
#: mid-scan also makes that scan partial, so the budget is many quick scans.
CENSUS_SCANS = 40

_CENSUS = "CENSUS_SCANS = %d\n" % CENSUS_SCANS + """

def listing_mark():
    try:
        hz = os.sysconf("SC_CLK_TCK")
        now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError, ValueError):
        return None
    if hz <= 0:
        return None
    return now * hz // 1000000000


def census(leader):
    me = os.getpid()
    previous = None
    for attempt in range(CENSUS_SCANS):
        if attempt:
            time.sleep(0.02)
        mark = listing_mark()
        if mark is None:
            return "unreadable"
        try:
            names = os.listdir("/proc")
        except OSError:
            return "unreadable"
        complete = True
        dead = set()
        for name in names:
            if not name.isdigit() or int(name) == me:
                continue
            seen = observe(int(name))
            if seen == UNREADABLE:
                return "unreadable"
            if seen is None:
                complete = False
                continue
            if not seen[2][0].isdigit():
                return "unreadable"
            if int(seen[2][0]) >= mark:
                complete = False
                continue
            if seen[1] != str(leader):
                continue
            if seen[0] not in DEAD:
                return "members"
            dead.add((name, seen[2][0]))
        current = frozenset(dead) if complete else None
        if current is not None and current == previous:
            return "empty"
        previous = current
    return "unsettled"
"""

#: How evidence becomes a verdict, kept separate so the /proc view check can
#: be exercised directly. Every ``gone`` -- an empty census, a reused host pid
#: or a changed boot id -- goes through ``confirmed()``, which accepts it only
#: when ``/proc`` is this observer's own, complete process view; any doubt is
#: pending. A ``proc`` mount with ``hidepid`` (other than ``0``/``off``)
#: omits other users' pids, so a member that changed its uid would be missed.
#: The far side does not try to prove an exemption: the kernel's group and
#: ptrace checks depend on capabilities and on user-namespace id mappings that
#: it cannot verify. ``/proc/self/mountinfo`` lists mounts in creation order,
#: not stacking order, so any such mount at ``/proc`` filters the view.
#: Unreadable evidence: any mount over a ``/proc/<pid>`` path; a mount at
#: ``/proc`` or over the boot id's path that is not ``proc`` exposing that same
#: path (its mountinfo root is the covered path, ``/`` for ``/proc`` itself),
#: such as a ``proc`` bind of another file; a ``/proc`` from another pid
#: namespace (this observer's ``NSpid`` is not just its own pid); and an
#: unreadable or malformed table or no mount at ``/proc``.
_VERDICT = """
BOOT_ID = "/proc/sys/kernel/random/boot_id"


def procfs_view():
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        with open("/proc/self/status", encoding="utf-8") as handle:
            status = handle.read().splitlines()
    except OSError:
        return UNREADABLE
    nspid = [line.split()[1:] for line in status if line.startswith("NSpid:")]
    if nspid != [[str(os.getpid())]]:
        return UNREADABLE
    found = False
    filtered = False
    for line in lines:
        head, separator, tail = line.partition(" - ")
        mount = head.split()
        source = tail.split()
        if not separator or len(mount) < 5 or len(source) < 3:
            return UNREADABLE
        point = mount[4]
        if point != "/proc" and not point.startswith("/proc/"):
            continue
        covered = point[len("/proc"):]
        if covered[1:].split("/")[0].isdigit():
            return UNREADABLE
        if point != "/proc" and not (BOOT_ID + "/").startswith(point + "/"):
            continue
        if source[0] != "proc" or mount[3] != (covered or "/"):
            return UNREADABLE
        if point != "/proc":
            continue
        found = True
        values = dict(
            option.partition("=")[::2] for option in source[2].split(",")
        )
        if values.get("hidepid", "off") not in ("0", "off"):
            filtered = True
    if not found:
        return UNREADABLE
    if filtered:
        return "filtered"
    return "full"


def confirmed(reason):
    view = procfs_view()
    if view == "full":
        return "gone", reason
    if view == "filtered":
        return "pending", "process view filtered"
    return "pending", "process evidence unreadable"


def settled(outcome):
    if outcome == "empty":
        return confirmed("host exited")
    if outcome == "members":
        return "pending", "session members outlived the host"
    if outcome == "unsettled":
        return "pending", "session census unsettled"
    return "pending", "process evidence unreadable"
"""

#: How the far side reads one pid, kept separate so its /proc cases can be
#: exercised directly. ``observe(pid)`` returns (state, session, start tokens),
#: ``None`` when the pid vanished before it was read, or ``UNREADABLE``. The
#: start time is accepted both parsed past the command name and as the
#: launcher's plain split records it, so either spelling matches. A dead state
#: is believed only once the pid's task list holds no other thread: a
#: thread-group leader that called ``pthread_exit()`` reads as a zombie while
#: its other threads still run, so it counts as live; an unreadable task list
#: is unreadable evidence and a vanished one makes the scan incomplete.
_OBSERVE = """
def observe(pid):
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return UNREADABLE
    close = raw.rfind(")")
    fields = raw[close + 2:].split() if close >= 0 else []
    if len(fields) < 20:
        return UNREADABLE
    plain = raw.split()
    state = fields[0]
    if state in DEAD:
        try:
            tasks = os.listdir("/proc/%d/task" % pid)
        except (FileNotFoundError, ProcessLookupError):
            return None
        except OSError:
            return UNREADABLE
        if any(task != str(pid) for task in tasks):
            state = "threads"
    return (state, fields[3], (fields[19], plain[21] if len(plain) > 21 else ""))
"""

_SCRIPT = """
import hashlib
import hmac
import json
import os
import socket
import stat
import struct
import sys
import time

args = json.loads(ARGS)
path = args["path"]
session_id = args["session_id"]
nonce_sha = args["nonce_sha256"]
recorded_pids = [int(pid) for pid in args["pids"]]
wait = float(args["wait"])
retire = bool(args["retire"])
recorded_boot = args["boot"]
UNREADABLE = "unreadable"
DEAD = ("Z", "X")


def finish(state, reason, authority="kept"):
    sys.stdout.write(args["marker"] + json.dumps(
        {"state": state, "reason": reason, "authority": authority}))
    sys.stdout.flush()
    raise SystemExit(0)


def load(name):
    # The entry itself is never followed (a symlink there, even a dangling
    # one, is unreadable, never absent) and must be a regular file.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "authority absent"
    except OSError:
        return None, "authority unreadable"
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, "authority unreadable"
            raw = handle.read(65537)
    except OSError:
        return None, "authority unreadable"
    if len(raw) > 65536:
        return None, "authority malformed"
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "authority malformed"
    if not isinstance(record, dict):
        return None, "authority malformed"
    return record, ""


def names_launch(record):
    nonce = record.get("nonce")
    if (
        not nonce_sha or record.get("session_id") != session_id
        or not isinstance(nonce, str) or not nonce
    ):
        return False
    digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, nonce_sha)


def pid_field(record, key):
    value = record.get(key)
    if type(value) is int and 1 < value <= 4194304:
        return value
    return 0


def ticks_field(record, key):
    value = record.get(key)
    if type(value) is int and value >= 0:
        value = str(value)
    if isinstance(value, str) and value.isdigit():
        return value
    return ""


""" + _OBSERVE + """

def current_boot():
    try:
        with open(BOOT_ID, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


""" + _CENSUS + _VERDICT + """


def without_authority():
    if not recorded_pids:
        return "pending", "authority absent"
    if recorded_boot:
        boot = current_boot()
        if not boot:
            return "pending", "boot id unreadable"
        if boot != recorded_boot:
            return confirmed("far side rebooted")
    for pid in recorded_pids:
        seen = observe(pid)
        if seen == UNREADABLE:
            return "pending", "process evidence unreadable"
        if seen is not None and seen[0] not in DEAD:
            return "pending", "a recorded pid is present without an authority"
    return settled(census(recorded_pids[0]))


record, problem = load(path) if path else (None, "authority absent")
if record is None:
    if problem == "authority absent":
        state, reason = without_authority()
        finish(state, reason, "absent" if retire else "kept")
    finish("pending", problem)
if not names_launch(record):
    finish("pending", "authority names a different launch")
if record.get("version") != 2:
    finish("pending", "authority version unsupported")
stoppable = record.get("lifetime_policy") == "acp"
host_pid = pid_field(record, "host_pid") if "host_pid" in record else pid_field(record, "pid")
child_pid = pid_field(record, "child_pid")
port = record.get("port")
host_ticks = ticks_field(record, "host_start_ticks")
child_ticks = ticks_field(record, "child_start_ticks")
boot_id = record.get("boot_id")
if (
    not host_pid or not child_pid or not host_ticks or not child_ticks
    or type(port) is not int or not 0 < port < 65536
    or not isinstance(boot_id, str) or not boot_id
):
    finish("pending", "authority lacks process identity")
nonce_bytes = record["nonce"].encode("utf-8")


def assess():
    boot = current_boot()
    if not boot:
        return "pending", "boot id unreadable"
    if boot != boot_id:
        return confirmed("far side rebooted")
    host = observe(host_pid)
    if host == UNREADABLE:
        return "pending", "process evidence unreadable"
    if host is not None and host[0] not in DEAD:
        matched = host_ticks in host[2]
        leader = host[1] == str(host_pid)
        if matched and leader:
            return "live", ""
        if not matched and not leader:
            return confirmed("host pid was reused")
        return "pending", "host identity is ambiguous"
    child = observe(child_pid)
    if child == UNREADABLE:
        return "pending", "process evidence unreadable"
    if child is not None and child[0] not in DEAD and child_ticks in child[2]:
        return "pending", "child outlived its host"
    return settled(census(host_pid))


def frame(kind, payload):
    return struct.pack(">I", len(payload) + 1) + kind + payload


def receive(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def request_stop(deadline):
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    except OSError:
        return "host port unreachable"
    sent = False
    try:
        sock.sendall(frame(b"A", struct.pack(">Q", 0) + nonce_bytes))
        head = receive(sock, 5)
        if head is None or head[4:5] != b"H":
            return "host refused the stop request"
        sock.sendall(frame(b"T", b""))
        sent = True
        # Keep draining: the Host flushes its buffered frames before it reads
        # TERMINATE, and must not block on a full socket.
        sock.settimeout(0.2)
        while time.monotonic() < deadline:
            try:
                if not sock.recv(65536):
                    break
            except socket.timeout:
                if assess()[0] != "live":
                    break
    except OSError:
        pass
    finally:
        sock.close()
    return "" if sent else "host refused the stop request"


def retire_authority():
    tomb = "%s.retired-%s" % (path, os.urandom(8).hex())
    try:
        os.rename(path, tomb)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "failed"
    captured, _problem = load(tomb)
    if captured is not None and names_launch(captured):
        try:
            os.unlink(tomb)
        except OSError:
            return "failed"
        return "retired"
    # Not provably ours: put it back without replacing anything newer.
    try:
        os.link(tomb, path)
    except FileExistsError:
        pass
    except OSError:
        return "failed"
    try:
        os.unlink(tomb)
    except OSError:
        return "failed"
    return "superseded" if captured is not None else "failed"


deadline = time.monotonic() + wait
state, reason = assess()
sent = False
failure = "host did not exit"
while state == "live":
    if not stoppable:
        state, reason = "pending", "host lifetime is not acp"
        break
    if time.monotonic() >= deadline:
        state, reason = "pending", "host did not exit" if sent else failure
        break
    if not sent:
        problem = request_stop(deadline)
        if problem:
            failure = problem
        else:
            sent = True
    time.sleep(0.1 if sent else 0.25)
    state, reason = assess()
authority = "kept"
if state == "gone" and retire:
    authority = retire_authority()
    if authority == "failed":
        state, reason = "pending", "authority retirement failed"
finish(state, reason, authority)
"""


@dataclass(frozen=True)
class StopVerdict:
    """The far side's answer to one stop request.

    ``gone`` is true only on positive evidence that the launch's Host, child
    and session members have all exited; every other answer is pending.
    ``reason`` is drawn from :data:`REASONS`. ``authority`` reports what a
    retiring stop did with the authority file (``kept`` when not asked).
    """

    gone: bool
    reason: str
    authority: str = "kept"


def remote_stop_command(
    state_path: str,
    session_id: str,
    nonce: str,
    *,
    pids: tuple[int, ...] = (),
    wait_seconds: float = 10.0,
    retire_authority: bool = False,
    boot_id: str = "",
) -> str:
    """Far-side command that stops one launch through its own Session Host.

    ``state_path`` is the launch's authority file (a
    :func:`~.ssh_destination.checked_remote_path`), ``nonce`` its launch nonce.
    Only the nonce's SHA-256 travels in the command; the script reads the nonce
    itself from the authority file it has verified. ``pids`` are the bridge
    record's Host and child pids, used only when the authority file is absent:
    the launch is then gone once every one of them is absent and the Host's
    session is empty, or once the far side has rebooted since ``boot_id`` (the
    launch's recorded kernel boot, when known).

    A record without a nonce or authority path cannot name its Host, so it
    cannot be stopped. Passing an empty ``state_path`` *and* ``nonce`` with the
    recorded ``pids`` builds an absence-only check: it asks no Host to stop and
    reports gone only when those pids and the Host's session are empty.

    Raises ``ValueError`` for an invalid argument, naming none of their values.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("a far-side stop requires the session id")
    if not all(type(pid) is int and 1 < pid <= _MAX_PID for pid in pids):
        raise ValueError("far-side stop pids must be integers in 2..PID_MAX_LIMIT")
    if state_path == "" and nonce == "":
        if not pids or retire_authority:
            raise ValueError("an absence-only check requires pids and retires nothing")
    else:
        checked_remote_path(state_path)
        if not isinstance(nonce, str) or not nonce:
            raise ValueError("a far-side stop requires the launch nonce")
    if not isinstance(boot_id, str):
        raise ValueError("a far-side stop boot id must be text")
    if not 0 < float(wait_seconds) <= MAX_WAIT_SECONDS:
        raise ValueError("far-side stop wait must be within (0, 60] seconds")
    args = json.dumps({
        "marker": STOP_MARKER,
        "path": state_path,
        "session_id": session_id,
        "nonce_sha256": hashlib.sha256(nonce.encode("utf-8")).hexdigest() if nonce else "",
        "pids": list(pids),
        "wait": float(wait_seconds),
        "retire": bool(retire_authority),
        "boot": boot_id,
    })
    script = f"ARGS = {args!r}\n{_SCRIPT}"
    return f"python3 -I -S -c {shlex.quote(script)}"


def _final_verdict(output: str | None, marker: str) -> str | None:
    """The text after ``marker`` on the reply's final line, else ``None``.

    The verdict must be the reply's one standalone final line: ``marker``
    occurs exactly once in the whole reply (a diagnostic line that embeds it,
    or a second verdict, makes the reply unusable) and starts the final line
    (one trailing newline aside). Anything after the verdict -- or a marker
    inside another line -- is never read as one.
    """
    text = output or ""
    if text.endswith("\n"):
        text = text[:-1]
    if text.count(marker) != 1:
        return None
    final = text.rsplit("\n", 1)[-1]
    return final[len(marker):] if final.startswith(marker) else None


def parse_stop_verdict(returncode: int | None, output: str | None) -> StopVerdict:
    """Classify a stop command's result; anything unexpected is pending.

    The verdict is read only from the reply's one standalone final line
    (see :func:`_final_verdict`).
    """
    if returncode != 0:
        return StopVerdict(False, "stop command failed")
    if STOP_MARKER not in (output or ""):
        return StopVerdict(False, "stop output missing")
    body = _final_verdict(output, STOP_MARKER)
    try:
        data = json.loads(body) if body is not None else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return StopVerdict(False, "stop output malformed")
    state = data.get("state")
    reason = data.get("reason")
    authority = data.get("authority")
    if (
        not isinstance(state, str) or not isinstance(reason, str)
        or not isinstance(authority, str)
        or state not in ("gone", "pending")
        or reason not in REASONS
        or authority not in _AUTHORITY_OUTCOMES
    ):
        return StopVerdict(False, "stop output malformed")
    return StopVerdict(state == "gone", reason, authority)


#: Every view :func:`parse_procfs_view` can report.
PROCFS_VIEWS = frozenset({"full", "filtered", "unreadable"})


def procfs_view_command() -> str:
    """Far-side command that reports the verified stop's ``/proc`` view.

    It runs the stop script's own ``procfs_view()`` check -- the same code,
    not a copy -- so a launch can refuse a machine where the verified stop
    could never confirm an exit: a ``hidepid`` mount, a ``/proc`` from another
    pid namespace, or a masked or unreadable mount table all leave a Host that
    nothing can prove gone.
    """
    script = (
        "import os\n"
        f"MARKER = {PROCFS_VIEW_MARKER!r}\n"
        'UNREADABLE = "unreadable"\n'
        + _VERDICT
        + "\nprint(MARKER + procfs_view())\n"
    )
    return f"python3 -I -S -c {shlex.quote(script)}"


def parse_procfs_view(returncode: int | None, output: str | None) -> str:
    """``full``, ``filtered`` or ``unreadable``; anything unexpected is unreadable.

    The view is read only from the reply's one standalone final line (see
    :func:`_final_verdict`).
    """
    if returncode != 0:
        return "unreadable"
    view = _final_verdict(output, PROCFS_VIEW_MARKER)
    return view if view in PROCFS_VIEWS else "unreadable"
