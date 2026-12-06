"""Identity-verified retirement of a far-side Session Host.

The far side records each launch in an authority file (session id, launch
nonce, host and child pids, kernel boot id and each process's start time).
Every far-side reap runs :func:`verified_reap_command`, which signals a
recorded process only while all of that evidence still names it:

* the authority file still carries this session and launch nonce, and its
  pids equal the bridge record's;
* the kernel boot id is unchanged; and
* the process's start time (field 22 of ``/proc/<pid>/stat``, parsed past the
  parenthesised command name, as :mod:`.ssh_probe` reads it) equals the record.

All of that is read again immediately before *each* signal, so a pid reused
between SIGTERM and SIGKILL is never signalled. Per-pid signals go through a
pidfd opened before the check when the far side supports one. The process
group is signalled only while a verified member still belongs to it.

The processes the launch owns beyond its Host and child -- MCP servers and
sub-agents it started, in or out of the Host's process group -- are taken from
one ``/proc`` census before each signal round: every descendant of a verified
Host, child or already-held member, and every member of the Host's process
group while a verified process leads it, each held with the start time read in
the same ``stat`` read that made it a member. Each is signalled by that
identity and must be seen to exit, like the Host and child, before the reap is
confirmed; one that survives SIGKILL retains the record.

Evidence that cannot be read is never treated as an exit: the script stops
without signalling and the caller keeps its record. Positive evidence of exit
(absent pid, zombie, a new boot, or a verified process whose start time later
changes) is. A record without an authority file or nonce is never signalled;
it is confirmed only once every recorded pid is gone. A confirmed reap that was
asked to remove the authority file removes it only while it still names this
session and launch nonce.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Sequence

REAPED_MARKER = "__REAPED__"
ABSENT_MARKER = "__ABSENT__"

#: Exit codes of the far-side script; any code other than 0 retains the record.
OUTCOMES = {
    42: "recorded or owned processes survived SIGKILL",
    43: "authority names a different launch",
    44: "boot id unreadable",
    46: "host pid now names a different process",
    47: "child pid now names a different process",
    48: "authority absent while a recorded pid is present",
    49: "process or authority evidence unreadable",
    50: "record has no far-side authority and a recorded pid is present",
}

_SCRIPT = """
import json
import os
import signal
import sys
import time

args = json.loads(ARGS)
path = args["path"]
session_id = args["session_id"]
expected_nonce = args["nonce"]
expected_pids = args["pids"]
unlink_state = args["unlink"]
EXITED = ("Z", "X")


def observe(pid):
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        sys.exit(49)
    close = raw.rfind(")")
    fields = raw[close + 2:].split() if close >= 0 else []
    if len(fields) < 20:
        sys.exit(49)
    return fields[19], fields[0], fields[2]


def running(pid, start):
    seen = observe(pid)
    return seen is not None and seen[1] not in EXITED and seen[0] == start


def all_exited(pids):
    for pid in pids:
        seen = observe(pid)
        if seen is not None and seen[1] not in EXITED:
            return False
    return True


def load():
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError:
        sys.exit(49)
    try:
        state = json.loads(text)
    except ValueError:
        sys.exit(49)
    if not isinstance(state, dict):
        sys.exit(49)
    return state


def authority(state):
    if state.get("session_id") != session_id:
        sys.exit(43)
    if expected_nonce is not None and state.get("nonce") != expected_nonce:
        sys.exit(43)
    try:
        pids = (int(state["host_pid"]), int(state["child_pid"]))
    except (KeyError, TypeError, ValueError):
        sys.exit(43)
    if expected_pids is not None and list(pids) != list(expected_pids):
        sys.exit(43)
    starts = (str(state.get("host_start_ticks") or ""), str(state.get("child_start_ticks") or ""))
    boot = str(state.get("boot_id") or "")
    if min(pids) <= 0 or not all(starts) or not boot:
        sys.exit(49)
    return pids, starts, boot


def same_boot(boot):
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            return handle.read().strip() == boot
    except OSError:
        sys.exit(44)


def still_names_this_launch():
    try:
        with open(path, encoding="utf-8") as handle:
            current = json.loads(handle.read())
    except (OSError, ValueError):
        return False
    return (
        isinstance(current, dict)
        and current.get("session_id") == session_id
        and (expected_nonce is None or current.get("nonce") == expected_nonce)
    )


def done():
    # Remove the authority only while it still names this launch; one a
    # relaunch has since written belongs to that launch and stays.
    if unlink_state and still_names_this_launch():
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    print("__REAPED__")
    sys.exit(0)


def send(pid, start, sig):
    handle = None
    opener = getattr(os, "pidfd_open", None)
    if opener is not None:
        try:
            handle = opener(pid)
        except ProcessLookupError:
            return
        except OSError:
            handle = None
    try:
        if not running(pid, start):
            return
        if handle is not None:
            signal.pidfd_send_signal(handle, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    finally:
        if handle is not None:
            os.close(handle)


if not path:
    if expected_pids and all_exited(expected_pids):
        done()
    sys.exit(50)
state = load()
if state is None:
    if expected_pids and all_exited(expected_pids):
        done()
    print("__ABSENT__")
    sys.exit(0 if expected_nonce is None else 48)
pids, starts, boot = authority(state)
if not same_boot(boot):
    done()
for pid, start, code in zip(pids, starts, (46, 47)):
    seen = observe(pid)
    if seen is not None and seen[0] != start:
        sys.exit(code)


def signal_round(sig):
    current = load()
    if current is None:
        sys.exit(49)
    if authority(current) != (pids, starts, boot):
        sys.exit(43)
    if not same_boot(boot):
        sys.exit(49)
    enlist()
    for pid, start in sorted(members):
        send(pid, start, sig)
    host = pids[0]
    group = False
    for pid, start in zip(pids, starts):
        seen = observe(pid)
        if seen is not None and seen[1] not in EXITED and seen[0] == start and seen[2] == str(host):
            group = True
    if group:
        try:
            os.killpg(host, sig)
        except (ProcessLookupError, PermissionError):
            pass
    for pid, start in zip(pids, starts):
        send(pid, start, sig)


def census():
    try:
        names = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        sys.exit(49)
    seen = {}
    for name in names:
        try:
            with open("/proc/%s/stat" % name, encoding="utf-8", errors="replace") as handle:
                raw = handle.read()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # Gone mid-walk, or another user's process this reap could not
            # signal anyway.
            continue
        except OSError:
            sys.exit(49)
        close = raw.rfind(")")
        fields = raw[close + 2:].split() if close >= 0 else []
        if len(fields) < 20 or not fields[19].isdigit():
            sys.exit(49)
        seen[int(name)] = (fields[19], fields[0], int(fields[1]), fields[2])
    return seen


def alive_as(seen, pid, start):
    entry = seen.get(pid)
    return entry is not None and entry[1] not in EXITED and entry[0] == start


def enlist():
    # Every process the verified launch owns, each with the start time read
    # in the same stat read that made it a member: the descendants of the
    # verified Host and child (and of members already held, so an orphan's
    # new children count), plus the Host's process group while a verified
    # member still leads it. A pid reused later carries another start time
    # and is never signalled or awaited as the member.
    seen = census()
    verified = [pid for pid, start in zip(pids, starts) if alive_as(seen, pid, start)]
    frontier = verified + [pid for pid, start in members if alive_as(seen, pid, start)]
    children = {}
    for pid, entry in seen.items():
        children.setdefault(entry[2], []).append(pid)
    found = set()
    while frontier:
        for pid in children.get(frontier.pop(), ()):
            if pid not in found and pid not in pids:
                found.add(pid)
                frontier.append(pid)
    if any(seen[pid][3] == str(pids[0]) for pid in verified):
        found.update(pid for pid, entry in seen.items() if entry[3] == str(pids[0]) and pid not in pids)
    found.discard(os.getpid())
    for pid in found:
        if seen[pid][1] not in EXITED:
            members.add((pid, seen[pid][0]))


def everything():
    return list(zip(pids, starts)) + sorted(members)


def gone_within(seconds):
    deadline = time.monotonic() + seconds
    while True:
        if not any(running(pid, start) for pid, start in everything()):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


members = set()
enlist()
if not gone_within(0.0):
    signal_round(signal.SIGTERM)
    if not gone_within(1.0):
        signal_round(signal.SIGKILL)
        if not gone_within(2.0):
            sys.exit(42)
done()
"""


def verified_reap_script(
    state_path: str,
    session_id: str,
    *,
    expected_nonce: str | None = None,
    expected_pids: Sequence[int] | None = None,
    unlink_state: bool = False,
) -> str:
    """The far-side Python program that retires one recorded launch."""
    args = {
        "path": state_path,
        "session_id": session_id,
        "nonce": expected_nonce,
        "pids": None if expected_pids is None else [int(pid) for pid in expected_pids],
        "unlink": unlink_state,
    }
    return f"ARGS = {json.dumps(args)!r}\n{_SCRIPT}"


def verified_reap_command(
    state_path: str,
    session_id: str,
    *,
    expected_nonce: str | None = None,
    expected_pids: Sequence[int] | None = None,
    unlink_state: bool = False,
) -> str:
    """Shell command running :func:`verified_reap_script` on the far side.

    ``state_path`` empty means the record has no far-side authority: nothing is
    signalled and the reap is confirmed only once every ``expected_pids`` entry
    is gone. ``expected_nonce`` ``None`` skips the nonce comparison and accepts
    an absent authority file (``ABSENT_MARKER``); callers that retire a
    registered Host always pass the recorded nonce.
    """
    script = verified_reap_script(
        state_path,
        session_id,
        expected_nonce=expected_nonce,
        expected_pids=expected_pids,
        unlink_state=unlink_state,
    )
    return f"python3 -c {shlex.quote(script)}"


def reap_confirmed(returncode: int | None, output: str | None, *, accept_absent: bool) -> bool:
    """Whether the far-side script positively confirmed the launch is gone."""
    text = output or ""
    return returncode == 0 and (
        REAPED_MARKER in text or accept_absent and ABSENT_MARKER in text
    )


def describe_outcome(returncode: int | None) -> str:
    """A value-free reason for a far-side reap outcome."""
    if returncode == 0:
        return "confirmed"
    if returncode is None:
        return "no exit status"
    return OUTCOMES.get(returncode, f"exit {returncode}")
