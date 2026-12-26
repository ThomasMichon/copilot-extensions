"""Reap superseded coordinator processes (single-active-coordinator invariant).

A graceful coordinator cutover (``zdd`` ``CutoverOrchestrator``) retires only the
*one* predecessor it replaces -- it sends ``old_client.shutdown()`` to the daemon
whose route it just took over. It does **not** reconcile the *full set* of live
coordinators. Across repeated updates and restarts that gap leaks processes:

- a cutover spawns its replacement as a **detached** ``serve --passive`` process;
  once *that* is superseded by a *later* cutover whose predecessor is a
  **different** process (e.g. a plain ``serve`` restart that re-published the
  routing table over the top), the earlier detached passive is never anyone's
  "old" and so is never sent ``/shutdown``;
- a plain (non-cutover) ``serve`` restart re-publishes routing to itself but does
  not retire the coordinator it displaced.

Each straggler keeps a bound port and tens of MB of RSS, indefinitely, until a
human cleans up. This module closes the gap: given the authoritative active
coordinator (the ``active`` entry of the routing table), it terminates every
*other* live coordinator process.

Design:

- **Pure core, IO at the edges.** :func:`is_coordinator_cmdline` and
  :func:`select_superseded_pids` are pure and unit-tested; enumeration and
  termination are thin, injectable seams.
- **Precise matching.** Only the coordinator (``agent_dispatch serve``) is
  matched -- never the supervisor (``agent_dispatch supervise serve``), the
  scheduler (``agent_dispatch schedule serve``), a worker, or the ``_cutover``
  helper itself. Interpreter options are parsed: ``-m`` must name exactly
  ``agent_dispatch``, ``-c`` never matches (except the exact leased-process
  bootstrap that a test-lifecycle lease wraps around a launch), and the first
  argument after the module or ``agent-dispatch`` program must be exactly
  ``serve``.
- **One install home.** Only coordinators of the caller's install home are
  candidates (the ``-X agent_dispatch_install_dir`` marker, else an absolute
  program inside that home), so a cutover in one Manager-owned home never
  terminates another home's coordinator.
- **Fail-soft.** Enumeration or termination failures are logged and swallowed;
  the reaper never raises into its caller (the queue must never fail to serve
  because a stray could not be reaped). It also refuses to act when it cannot
  anchor on an active pid, so it can never terminate the *only* coordinator.
"""

from __future__ import annotations

import logging
import ntpath
import os
import posixpath
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from .install_paths import install_dir as runtime_install_dir, normalized_path
from .procutil import no_window_kwargs, powershell_host

log = logging.getLogger(__name__)

_ENUM_TIMEOUT_S = 15.0
_COORD_NAMES = ("agent_dispatch", "agent-dispatch")
# Windows launches add ``-X agent_dispatch_install_dir=<root>`` (procutil).
_INSTALL_MARKER = "agent_dispatch_install_dir"
# The exact inline program agent_procutil wraps around a launch whose daemon
# instance is leased (a test lifecycle); pinned to procutil by a unit test.
_LEASED_BOOTSTRAP = (
    "import sys;sys.path.insert(0,sys.argv.pop(1));"
    "from agent_procutil._daemon_instance_child import main;"
    "sys.path.pop(0);main()"
)

# SIGTERM is cooperative on POSIX: a stuck or uninterruptible-IO process can
# ignore it forever, leaving :func:`terminate_pid`'s caller believing it
# "reaped" a straggler that is, in fact, still alive -- the same
# believes-it-cleaned-up-but-didn't shape as #3068's self-retire gap,
# generalized to this module's own termination primitive. Confirm actual
# death within this grace window before reporting success; escalate to
# SIGKILL if it hasn't.
_TERMINATE_GRACE_S = 5.0
_TERMINATE_POLL_S = 0.2

# reap_superseded_coordinators terminates candidates concurrently (see its
# docstring) to bound total wall time, but an unbounded one-thread-per-pid
# pool would itself become a resource spike against a large accumulation of
# stragglers -- exactly the scenario this reaper exists to clean up. Cap it.
_REAP_MAX_WORKERS = 8


@dataclass(frozen=True)
class CoordProc:
    """A live coordinator (``agent_dispatch serve``) process."""

    pid: int
    cmdline: str


class _Census(list[CoordProc]):
    """The coordinators one enumeration found, plus the pids it could not classify.

    A process whose command line could not be read, or whose ``ps`` listing was
    refused, is neither a coordinator nor shown to be something else. Its pid is
    ``unclassified``: its identity is unknown, so a later check must neither
    signal it (the number may now belong to an unrelated process) nor report it
    as confirmed gone.
    """

    def __init__(
        self, procs: Iterable[CoordProc] = (), unclassified: Iterable[int] = (),
    ) -> None:
        super().__init__(procs)
        self.unclassified = frozenset(unclassified)


class _CensusUnavailable(RuntimeError):
    """The native inventory did not establish any process identities."""


def _unclassified(procs: list[CoordProc]) -> frozenset[int]:
    return procs.unclassified if isinstance(procs, _Census) else frozenset()


@dataclass
class ReapResult:
    """Outcome of a reap pass (best-effort; never raised)."""

    reaped: list[int] = field(default_factory=list)
    skipped_keep: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _basename(token: str) -> str:
    """The final path component of ``token`` under this platform's separators.

    A backslash is a separator only on Windows; on POSIX it is an ordinary
    filename character, so ``/h/other\\agent-dispatch`` is not the coordinator.
    """
    return ntpath.basename(token) if os.name == "nt" else posixpath.basename(token)


@dataclass(frozen=True)
class _CoordinatorLaunch:
    """A parsed coordinator command line."""

    program: str
    install_dir: str | None


def _split_cmdline(cmdline: str) -> list[str]:
    posix = os.name != "nt"
    try:
        toks = shlex.split(cmdline, posix=posix)
    except ValueError:
        toks = cmdline.split()
    if posix:
        # POSIX splitting already removed the syntactic quoting; any quote left
        # is part of the argument and must stay, or ``/x/agent-dispatch'``
        # would read as the coordinator script.
        return toks
    # Windows (non-POSIX) splitting keeps the one pair of quotes around a
    # quoted token; remove exactly that pair, never a quote inside the value.
    return [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'" else tok
        for tok in toks
    ]


def _install_marker(option: str) -> str | None:
    key, sep, value = option.partition("=")
    return value if sep and key == _INSTALL_MARKER else None


def _is_absolute(path: str) -> bool:
    return ntpath.isabs(path) or posixpath.isabs(path)


def _leased_launch_rest(toks: list[str], start: int) -> list[str] | None:
    """The launch arguments after a leased bootstrap beginning at ``start``.

    ``-c <bootstrap> <absolute procutil root> <original arguments>`` is how a
    leased launch is wrapped. The bootstrap must be the exact procutil program
    followed by an absolute root; anything else is ``None``.

    Only an exact argument vector (the Windows command line, or a quoted
    rendering of ``/proc/<pid>/cmdline``) qualifies: it carries the bootstrap
    and the whole root as one token each. A ``ps`` listing never carries one;
    :func:`_listing_vector` refuses it.
    """
    if toks[start:start + 1] != [_LEASED_BOOTSTRAP]:
        return None
    end = start + 1
    if end < len(toks) and _is_absolute(toks[end]):
        return toks[end + 1:]
    return None


def _render_vector(vector: list[str]) -> str:
    """Render an argument vector so :func:`_split_cmdline` splits it back exactly."""
    return subprocess.list2cmdline(vector) if os.name == "nt" else shlex.join(vector)


def _listing_vector(args: str) -> list[str] | None:
    """The argument vector behind one ``ps`` listing line, else ``None``.

    ``ps`` joins the arguments with single spaces and adds no quoting, so only
    the whitespace-separated words are a literal fact. A leased launch puts the
    procutil bootstrap and an import root, whose own spaces cannot be told from
    argument boundaries, in front of its command. Rather than guess where that
    root ends, any listing carrying the bootstrap is refused: the exact vector
    (``/proc``, or the Windows command line) is the only evidence trusted for it.
    """
    return None if _LEASED_BOOTSTRAP in args else args.split()


def _parse_coordinator(cmdline: str) -> _CoordinatorLaunch | None:
    """Parse an exact ``agent_dispatch serve`` launch, else ``None``.

    Accepted shapes, and nothing looser:

    - ``<binstub agent_dispatch|agent-dispatch> serve ...``;
    - ``<python> [interpreter options] -m agent_dispatch serve ...``;
    - ``<python> [interpreter options] <script agent-dispatch> serve ...``
      (a POSIX shebang binstub as shown by ``ps``);
    - any python shape above behind one exact leased-process bootstrap,
      ``<python> [interpreter options] -c <bootstrap> <root> ...``, which
      agent_procutil adds when the daemon instance carries a test lease.

    The subcommand must be the first argument after the program. Interpreter
    options are walked exactly: ``-X``/``-W``/``--check-hash-based-pycs``
    consume their value, ``-c`` (inline code other than that bootstrap) and any
    other module reject, and the first non-option token ends interpreter
    options. The ``-X agent_dispatch_install_dir=<root>`` marker is captured
    only from interpreter options, so program arguments can never spoof a home.
    """
    if not cmdline:
        return None
    return _parse_tokens(_split_cmdline(cmdline), leased=False)


def _parse_tokens(toks: list[str], *, leased: bool) -> _CoordinatorLaunch | None:
    if not toks:
        return None
    program = toks[0]
    if _basename(program) in _COORD_NAMES:
        return _CoordinatorLaunch(program, None) if toks[1:2] == ["serve"] else None
    install_dir: str | None = None
    i = 1
    while i < len(toks):
        tok = toks[i]
        if tok == "--check-hash-based-pycs":
            i += 2
            continue
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        if tok.startswith("--"):
            i += 1
            continue
        # A short-option cluster such as ``-BIm`` or ``-Xkey=value``.
        j = 1
        while j < len(tok):
            flag = tok[j]
            if flag == "c":
                rest = None if leased or tok != "-c" else _leased_launch_rest(toks, i + 1)
                if rest is None:
                    return None
                return _parse_tokens([*toks[:i], *rest], leased=True)
            if flag in ("m", "X", "W"):
                attached = tok[j + 1:]
                if attached:
                    value: str | None = attached
                    i += 1
                else:
                    value = toks[i + 1] if i + 1 < len(toks) else None
                    i += 2
                if value is None:
                    return None
                if flag == "m":
                    if value != "agent_dispatch" or toks[i:i + 1] != ["serve"]:
                        return None
                    return _CoordinatorLaunch(program, install_dir)
                if flag == "X":
                    install_dir = _install_marker(value) or install_dir
                break
            j += 1
        else:
            i += 1
    script = toks[i:i + 2]
    if len(script) == 2 and _basename(script[0]) in _COORD_NAMES and script[1] == "serve":
        return _CoordinatorLaunch(program, install_dir)
    return None


def is_coordinator_cmdline(cmdline: str) -> bool:
    """True when ``cmdline`` is an ``agent_dispatch serve`` coordinator.

    Matches the module form (``python -m agent_dispatch serve ...``) and the
    binstub form (``.../agent-dispatch serve ...``). Deliberately rejects the
    supervisor (``... agent_dispatch supervise serve``), the scheduler
    (``... agent_dispatch schedule serve``), the ``_cutover`` helper, another
    module or inline ``-c`` code that merely mentions ``agent_dispatch serve``:
    see :func:`_parse_coordinator` for the exact accepted shapes.
    """
    return _parse_coordinator(cmdline) is not None


def coordinator_install_dir(cmdline: str) -> str | None:
    """The ``-X agent_dispatch_install_dir=<root>`` home of a coordinator, if marked."""
    launch = _parse_coordinator(cmdline)
    return launch.install_dir if launch is not None else None


def _within(path: str, root: Path) -> bool:
    try:
        candidate = normalized_path(Path(path))
        base = normalized_path(root)
        return os.path.commonpath([candidate, base]) == base
    except (OSError, ValueError):
        return False


def is_foreign_home_coordinator(cmdline: str, home: Path) -> bool:
    """True unless ``cmdline`` is a coordinator attributable to ``home``.

    A marked launch belongs to exactly its declared absolute root. An unmarked
    launch belongs to ``home`` only when its absolute program lives inside it;
    an absolute program elsewhere (another install home, including the legacy
    machine-global one) is foreign. A bare program name carries no home
    evidence and keeps the historical host-wide treatment.
    """
    launch = _parse_coordinator(cmdline)
    if launch is None:
        return True
    if launch.install_dir is not None:
        return not (
            os.path.isabs(launch.install_dir)
            and normalized_path(Path(launch.install_dir)) == normalized_path(home)
        )
    return os.path.isabs(launch.program) and not _within(launch.program, home)


def _scan_ps(text: str) -> tuple[list[CoordProc], list[int]]:
    """Coordinators in ``ps -eo pid=,args=`` output, and the pids it refused.

    Each match keeps the exact vector :func:`_listing_vector` rebuilt, rendered
    so later parsing of :attr:`CoordProc.cmdline` cannot re-read the lossy
    listing differently. A listing it refuses (a leased launch) is not dropped
    silently: its pid is returned as unclassified.
    """
    procs: list[CoordProc] = []
    unclassified: list[int] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid_s, args = parts
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        vector = _listing_vector(args)
        if vector is None:
            unclassified.append(pid)
            continue
        cmdline = _render_vector(vector)
        if is_coordinator_cmdline(cmdline):
            procs.append(CoordProc(pid=pid, cmdline=cmdline))
    return procs, unclassified


def _scan_win(text: str) -> tuple[list[CoordProc], list[int]]:
    """Coordinators in ``<pid>\\t<commandline>`` lines, and the unreadable pids.

    A process with no command line (CIM reports none for one it may not read) is
    returned as unclassified.
    """
    procs: list[CoordProc] = []
    unclassified: list[int] = []
    for line in text.splitlines():
        if "\t" not in line:
            continue
        pid_s, cmd = line.split("\t", 1)
        try:
            pid = int(pid_s.strip())
        except ValueError:
            continue
        if is_coordinator_cmdline(cmd):
            procs.append(CoordProc(pid=pid, cmdline=cmd))
        elif not cmd.strip():
            unclassified.append(pid)
    return procs, unclassified


def parse_ps_output(text: str) -> list[CoordProc]:
    """Parse ``ps -eo pid=,args=`` output into coordinator procs (pure)."""
    return _scan_ps(text)[0]


def parse_win_output(text: str) -> list[CoordProc]:
    """Parse ``<pid>\\t<commandline>`` lines (Win32_Process) into procs (pure)."""
    return _scan_win(text)[0]


def _iter_proc(proc_root: Path = Path("/proc")) -> _Census | None:
    """Coordinators read from ``<proc>/<pid>/cmdline``; ``None`` without procfs.

    Unlike a ``ps`` listing, which joins the arguments with single spaces, the
    NUL-separated vector keeps every argument boundary. The command line is
    re-rendered quoted, so it splits back into the exact vector. A process that
    exists but whose command line cannot be read is unclassified.
    """
    try:
        names = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return None
    if not names:
        return None
    procs: list[CoordProc] = []
    unclassified: list[int] = []
    for name in names:
        try:
            raw = (proc_root / name / "cmdline").read_bytes()
        except (FileNotFoundError, ProcessLookupError, NotADirectoryError):
            continue  # exited meanwhile
        except OSError:
            unclassified.append(int(name))  # hidden from this user, or an I/O error
            continue
        if b"agent_dispatch" not in raw and b"agent-dispatch" not in raw:
            continue
        parts = (raw[:-1] if raw.endswith(b"\0") else raw).split(b"\0")
        cmdline = shlex.join(os.fsdecode(part) for part in parts)
        if is_coordinator_cmdline(cmdline):
            procs.append(CoordProc(pid=int(name), cmdline=cmdline))
    return _Census(procs, unclassified)


def _checked_listing(out: subprocess.CompletedProcess[str], *, windows: bool) -> str:
    # Even a system with no coordinators must list the enumerator itself.
    # Never include the captured command lines or diagnostics in an error.
    if out.returncode != 0:
        raise _CensusUnavailable(f"process census failed with exit code {out.returncode}")
    row = r"(?m)^[ \t]*[0-9]+\t" if windows else r"(?m)^[ \t]*[0-9]+[ \t]+\S"
    if not out.stdout or not re.search(row, out.stdout):
        raise _CensusUnavailable("process census returned no usable rows")
    return out.stdout


def _iter_posix() -> list[CoordProc]:
    procs = _iter_proc()
    if procs is not None:
        return procs
    argv = ["ps", "-eo", "pid=,args="]
    out = subprocess.run(  # noqa: S603 -- fixed argv, no shell; ps via PATH by design
        argv, capture_output=True, text=True, timeout=_ENUM_TIMEOUT_S, check=False,
    )
    return _Census(*_scan_ps(_checked_listing(out, windows=False)))


def _iter_windows() -> list[CoordProc]:
    # A non-terminating CIM error must not leave a successful empty pipeline.
    ps_script = (
        "Get-CimInstance Win32_Process -ErrorAction Stop | "
        "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
    )
    argv = [powershell_host(), "-NoProfile", "-NonInteractive", "-Command", ps_script]
    out = subprocess.run(  # noqa: S603 -- fixed argv, no shell; pwsh/powershell via PATH
        argv, capture_output=True, text=True, timeout=_ENUM_TIMEOUT_S, check=False,
        **no_window_kwargs(),
    )
    return _Census(*_scan_win(_checked_listing(out, windows=True)))


def iter_coordinator_processes() -> list[CoordProc]:
    """Enumerate live coordinator processes (best-effort; ``[]`` on failure)."""
    try:
        return list(_iter_coordinator_processes_strict())
    except Exception:  # best-effort: enumeration must never raise into a caller
        log.debug("coordinator enumeration failed", exc_info=True)
        return []


def _iter_coordinator_processes_strict() -> list[CoordProc]:
    """Like :func:`iter_coordinator_processes` but lets an enumeration failure
    raise instead of collapsing it to ``[]``. :func:`_confirmed_gone_or_reused`
    needs this distinction: if it were handed the fail-soft version, a
    transient ``ps``/CIM failure would look identical to "enumerated fine,
    pid not found" -- and get misread as *confirmed* pid reuse rather than an
    indeterminate probe, falsely reporting a successful retirement.
    """
    return _iter_windows() if os.name == "nt" else _iter_posix()


def is_live_coordinator_pid(
    pid: int, *, list_procs: Callable[[], list[CoordProc]] = iter_coordinator_processes,
) -> bool:
    """True when *pid* is currently a live ``agent_dispatch serve`` process.

    Combines the liveness check and the identity check (the pid must still be
    *this* service's own coordinator, not some unrelated process pid reuse
    handed to us) into one enumeration pass -- the same guard
    :mod:`single_instance_lease`'s reaper documents as necessary before
    terminating a recorded pid. Used as the injected ``pid_alive`` for
    :func:`zdd.breadcrumb.reap_abandoned_passive` (the downstream tracker).
    """
    try:
        procs = list_procs()
    except Exception:  # best-effort: enumeration must never raise into a caller
        log.debug("coordinator enumeration failed", exc_info=True)
        return False
    return any(p.pid == pid for p in procs)


def _confirmed_gone_or_reused(
    pid: int,
    *,
    list_procs: Callable[[], list[CoordProc]] = _iter_coordinator_processes_strict,
) -> bool | None:
    """True only when enumeration *succeeded* and confirms ``pid`` is no
    longer our coordinator (already gone, or the OS recycled the number to
    an unrelated process). ``False`` -- meaning "do not skip escalation" --
    covers "it's still our coordinator" and unexpected enumerator exceptions.
    A failed probe must never be read as proof of pid reuse.

    ``None`` means the native listing was unusable or the census could not classify ``pid`` (an
    unreadable command line, a refused ``ps`` listing): its identity is
    unknown. The number may have been recycled to an unrelated process (for
    example a leased launch that a ``ps`` listing cannot parse), so the caller
    must not signal it, and must not report it gone either. The census's own
    verdict is the only evidence: there is no second read to recover a skipped
    pid with.
    The default ``list_procs`` is deliberately the *strict* (non-fail-soft)
    enumerator -- the fail-soft ``iter_coordinator_processes`` would collapse
    a real probe failure to ``[]``, which is indistinguishable here from "it
    enumerated fine and the pid just isn't a coordinator" and would wrongly
    read as a confirmed mismatch.
    """
    try:
        procs = list_procs()
    except (_CensusUnavailable, OSError, subprocess.SubprocessError, UnicodeError):
        log.debug("coordinator process census unavailable")
        return None
    except Exception:  # best-effort; indeterminate, not a confirmed mismatch
        log.debug("coordinator enumeration failed", exc_info=True)
        return False
    if any(p.pid == pid for p in procs):
        return False
    if pid in _unclassified(procs):
        return None
    return True


def select_superseded_pids(
    procs: list[CoordProc], keep_pids: set[int],
) -> list[int]:
    """Pure: pids in ``procs`` that are not in ``keep_pids`` (to be reaped)."""
    return [p.pid for p in procs if p.pid not in keep_pids]


def _pid_alive(pid: int) -> bool:
    """Best-effort POSIX liveness probe via a signal-0 kill (no side effect)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours to signal-probe -- assume alive
    return True


def terminate_pid(
    pid: int,
    *,
    grace_seconds: float = _TERMINATE_GRACE_S,
    poll_seconds: float = _TERMINATE_POLL_S,
    kill_grace_seconds: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    pid_alive: Callable[[int], bool] = _pid_alive,
    confirmed_gone_or_reused: Callable[[int], bool | None] | None = _confirmed_gone_or_reused,
    is_windows: bool = os.name == "nt",
) -> bool:
    """Terminate ``pid`` and confirm it is actually gone before reporting so.

    On Windows, ``os.kill`` maps straight to ``TerminateProcess`` -- already an
    unconditional, immediate kill, so there is nothing to escalate. On POSIX,
    ``SIGTERM`` is cooperative: a stuck process (wedged, or blocked in
    uninterruptible IO) can simply never act on it. This waits up to
    ``grace_seconds`` confirming real death via ``pid_alive``, then -- unless
    ``confirmed_gone_or_reused`` reports the pid was definitively recycled to
    an unrelated process in the meantime (an *indeterminate* probe never
    counts) -- escalates to ``SIGKILL``, then confirms *that* death too within
    ``kill_grace_seconds`` (defaults to ``grace_seconds``). A process that
    survives even SIGKILL (stuck in uninterruptible IO) is reported as a
    failure rather than a false "reaped". ``True`` only on confirmed death (or
    an already-gone process); ``False`` when a signal could not be delivered,
    or the process is still alive after every step above.

    ``confirmed_gone_or_reused`` is also consulted *before the very first
    signal*: a caller's own candidate list (an earlier enumeration pass) can
    already be stale by the time this runs, so a coordinator this pid used to
    identify may have already exited and had the number recycled before we
    ever get here. This narrows -- it does not eliminate -- the inherent
    pid-based TOCTOU race (a truly airtight guard needs an OS-bound process
    handle/birth-time check that neither this module nor any of this
    codebase's other pid-based termination paths currently use).

    When ``confirmed_gone_or_reused`` returns ``None`` (the census could not
    classify the pid, so its identity is unknown), at either check, nothing
    further is signalled and the termination is reported unverified
    (``False``): the pid is neither shown to be ours nor shown to be gone.
    """
    if confirmed_gone_or_reused is not None:
        verdict = confirmed_gone_or_reused(pid)
        if verdict is None:
            log.warning(
                "pid=%s could not be identified before the first signal -- not "
                "signalling a possibly reused pid; termination unverified", pid,
            )
            return False
        if verdict:
            log.debug(
                "pid=%s already confirmed gone or reused before the first signal "
                "-- skipping rather than signalling a stale candidate", pid,
            )
            return True

    if is_windows:
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except ProcessLookupError:
            return True  # already gone -- the desired end state
        except (PermissionError, OSError):
            log.debug("could not terminate coordinator pid=%s", pid, exc_info=True)
            return False

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True  # already gone -- the desired end state
    except (PermissionError, OSError):
        log.debug("could not terminate coordinator pid=%s", pid, exc_info=True)
        return False

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        sleep(poll_seconds)
    if not pid_alive(pid):
        return True

    if confirmed_gone_or_reused is not None:
        verdict = confirmed_gone_or_reused(pid)
        if verdict is None:
            log.warning(
                "pid=%s survived SIGTERM but could not be identified -- not "
                "escalating against a possibly reused pid; termination unverified",
                pid,
            )
            return False
        if verdict:
            # pid_alive found *something* alive at that number, but enumeration
            # positively confirms it is no longer our coordinator -- the OS
            # already recycled it to an unrelated process in the tiny window
            # since our last check. Escalating here would SIGKILL a stranger;
            # the process we actually meant to terminate is already gone.
            log.debug(
                "pid=%s confirmed no longer our coordinator -- treating as "
                "already gone rather than escalating against a reused pid", pid,
            )
            return True

    log.warning(
        "pid=%s did not exit within %.1fs of SIGTERM -- escalating to SIGKILL "
        "to avoid reporting a reap that never actually completed (see #3068)",
        pid, grace_seconds,
    )
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except ProcessLookupError:
        return True  # exited in the tiny window between the last check and now
    except (PermissionError, OSError):
        log.debug("could not SIGKILL coordinator pid=%s", pid, exc_info=True)
        return False

    kill_deadline = time.monotonic() + (
        grace_seconds if kill_grace_seconds is None else kill_grace_seconds
    )
    while time.monotonic() < kill_deadline:
        if not pid_alive(pid):
            return True
        sleep(poll_seconds)
    if not pid_alive(pid):
        return True

    log.error(
        "pid=%s is still alive after SIGKILL (likely stuck in uninterruptible "
        "IO) -- reporting the reap as failed rather than a false success",
        pid,
    )
    return False


def reap_superseded_coordinators(
    *,
    keep_pids: Iterable[int | None],
    list_procs: Callable[[], list[CoordProc]] = iter_coordinator_processes,
    terminate: Callable[[int], bool] = terminate_pid,
    home: Path | None = None,
) -> ReapResult:
    """Terminate every live coordinator of this install home except ``keep_pids``.

    ``keep_pids`` must include the authoritative active coordinator (the routing
    table's ``active`` pid) and this process. If it is empty the pass is a no-op
    (the reaper never terminates the sole coordinator when it cannot anchor on an
    active). Best-effort and fail-soft: returns a :class:`ReapResult`, never
    raises.

    Enumeration is host-wide, but selection is scoped to ``home`` (default: this
    process's install root): a coordinator not attributable to that home (see
    :func:`is_foreign_home_coordinator`) is never selected, so
    a cutover in one Manager-owned home cannot retire another home's active
    coordinator. The default ``terminate`` rechecks identity against the same
    home-scoped census immediately before signalling.

    Candidates are terminated **concurrently** (a small thread pool), not one
    at a time: ``terminate`` (``terminate_pid`` by default) can itself take up
    to a ``grace_seconds`` + ``kill_grace_seconds`` wait per pid to confirm
    real death before escalating, and this reap pass runs synchronously on a
    deploy's critical path -- serially summing that wait across several
    simultaneously-wedged stragglers would turn an accumulation of zombies
    into an effectively hung deploy. Running them in parallel bounds the
    whole pass to roughly one candidate's worst-case wait, regardless of how
    many stragglers are found.
    """
    keep = {int(p) for p in keep_pids if p}
    result = ReapResult(skipped_keep=sorted(keep))
    if not keep:
        result.errors.append("no active pid to anchor on; reap skipped")
        log.debug("reap skipped: empty keep set")
        return result
    root = runtime_install_dir() if home is None else home
    try:
        procs = [
            p for p in list_procs() if not is_foreign_home_coordinator(p.cmdline, root)
        ]
    except Exception as exc:  # best-effort: enumeration failure is non-fatal
        result.errors.append(f"enumeration failed: {exc}")
        return result
    pids = select_superseded_pids(procs, keep)
    if not pids:
        return result
    if terminate is terminate_pid:
        def home_census() -> list[CoordProc]:
            census = _iter_coordinator_processes_strict()
            return _Census(
                (p for p in census if not is_foreign_home_coordinator(p.cmdline, root)),
                _unclassified(census),
            )

        def terminate_in_home(pid: int) -> bool:
            return terminate_pid(
                pid,
                confirmed_gone_or_reused=lambda candidate: _confirmed_gone_or_reused(
                    candidate, list_procs=home_census,
                ),
            )

        terminate = terminate_in_home
    from concurrent.futures import ThreadPoolExecutor

    workers = min(len(pids), _REAP_MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = dict(zip(pids, pool.map(terminate, pids), strict=True))
    for pid in pids:
        if outcomes[pid]:
            result.reaped.append(pid)
        else:
            result.errors.append(f"terminate pid={pid} failed")
    if result.reaped:
        log.info("reaped %d superseded coordinator(s): %s",
                 len(result.reaped), result.reaped)
    return result


def reap_abandoned_passive_backstop(
    config_dir: str | os.PathLike[str],
    *,
    record: dict[str, Any] | None,
    grace_seconds: float | None = None,
) -> dict[str, Any]:
    """Retire a passive daemon stranded by an abandoned cutover (#5195).

    Thin composition of :func:`zdd.breadcrumb.reap_abandoned_passive` with
    this module's own coordinator-identified liveness check
    (:func:`is_live_coordinator_pid`) and termination
    (:func:`terminate_pid`), plus the current routing-table ``active`` pid so
    a genuinely-promoted passive is never touched.

    ``record`` must be the breadcrumb read *before*
    :func:`zdd.breadcrumb.recover_stale_cutover` ran, if that also runs in the
    same pass -- see that function's docstring on why. ``grace_seconds``
    overrides the library default when the caller wants an env-tunable
    window (the coordinator's periodic sweep does). Best-effort: any failure
    is caught and reported in the returned dict, never raised.
    """
    try:
        from zdd.breadcrumb import reap_abandoned_passive
        from zdd.routing import read_table

        table = read_table(config_dir) or {}
        active = table.get("active") if isinstance(table, dict) else None
        active_pid = active.get("pid") if isinstance(active, dict) else None
        recorded_pid = record.get("new_pid") if isinstance(record, dict) else None
        if active_pid and recorded_pid and recorded_pid != active_pid:
            from .cutover_process import is_windows, verified_pair

            if is_windows():
                # A truthy ``active_pid`` was read from ``active``, so it is a dict.
                active_entry = cast("dict[str, Any]", active)
                pair = verified_pair(int(active_pid), active_entry.get("process_start_time"))
                # zdd's breadcrumb records the original spawn PID before health;
                # the promoted route instead names the verified serving child.
                if recorded_pid in pair:
                    active_pid = recorded_pid
        kwargs: dict[str, Any] = {}
        if grace_seconds is not None:
            kwargs["grace_seconds"] = grace_seconds
        def terminate_candidate(pid: int) -> bool:
            from zdd.diagnostics import terminate_pid_if_identity

            result = terminate_pid_if_identity(
                pid, (record or {}).get("new_process_start_time"), exit_timeout=5.0,
            )
            return all(
                result.get(key) is True for key in ("killed", "identity_verified", "exit_confirmed")
            )

        return reap_abandoned_passive(
            config_dir,
            pid_alive=is_live_coordinator_pid,
            terminate=terminate_candidate,
            active_pid=int(active_pid) if active_pid else None,
            record=record,
            **kwargs,
        )
    except Exception as exc:  # best-effort: reap must never raise into a caller
        import logging

        reason = f"native passive recovery unavailable ({type(exc).__name__}); reap refused"
        logging.getLogger("zdd").error(reason)
        return {
            "reaped": False, "refused": True, "reason": reason,
            "pid": record.get("new_pid") if isinstance(record, dict) else None,
        }
