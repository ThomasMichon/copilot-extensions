"""Hand the resident mux daemon over between the legacy and new install footprints.

The legacy Manager root (``~/.worktree-manager``) and the new-footprint app root
(``~/.copilot-extensions/apps/worktree-manager``) each keep their own routing
table, so a daemon in one never sees a successor in the other as superseding
it. The profile's install-footprint selector decides which footprint serves:

* the activation owner of the selected footprint (``bootstrap_activation``)
  retires the other footprint's routed daemon with :func:`retire_outgoing`,
  but only after its own footprint's daemon reports ready, active service
  within a bounded wait: one bounded drain attempt, then a graceful shutdown,
  and otherwise an identity-scoped force-stop of that exact mux-daemon
  process. One deadline set at entry bounds every request, native probe and
  exit wait, keeping a small reserve to restore a cancelled drain. This follows
  the bounded outgoing cutoff in ``visions/installer/README.md`` (replacement
  is kill by default, handoff only for one bounded attempt) and introduces no
  periodic resident retirement reaper (``CONTRIBUTING.md``). Its result is
  reported, never a veto on the incoming activation. A ready but passive peer
  is the other footprint's own successor mid-cutover and is left to that
  owner; a draining peer is already leaving, so it is retired and this
  attempt never undoes its drain;
* an unselected footprint's resident daemon retires itself once the selected
  footprint's daemon is confirmed serving, so a daemon whose footprint was
  deselected without an activation still converges on one daemon. The
  selected footprint's resident never drains or stops its peer. A resident's
  check runs on one background thread, never on the daemon's work loop, and
  backs off while a routed peer stays alive without answering, so a stalled
  replacement cannot stall the surviving daemon's own resident work.

Both footprints serialize on one lock in the legacy root's routing directory,
beside a durable record of the drain in progress and whether that attempt owns
it. The record is written before the drain request, so an activation owner that
exits mid-drain leaves the drain owned: once that owner is gone, either
footprint's resident restores the drained daemon, which then retires itself only
through self-retirement. A peer that was already draining owns its own drain, so
recovery leaves it unchanged. A later activation adopts or restores a recorded
drain before replacing its record. Selection is revalidated after each blocking
request and probe, immediately before every stop; a reversal restores only the
drain its cancelled attempt owns. A peer whose routed endpoint answers as
another process is never drained or stopped, since that endpoint belongs to a
different daemon.

Nothing retires without a serving daemon in the selected footprint: a peer
that reports itself passive or draining does not count. A custom
``WORKTREE_MANAGER_ROOT`` outside both footprints is never touched. The daemon
is a request server, not the PTY host, so hosted sessions survive; the
force-stop fallback verifies the mux-daemon command line, its ``--root`` and
its process start time, so session hosts are never targets. Its kill is bound
to that start time through a pidfd or process handle, and on macOS, which has
no pidfd, through a kqueue exit watch registered between native birth checks.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator

from agent_procutil import no_window_kwargs
from zdd import routing
from zdd.darwin_identity import native_identity
from zdd.diagnostics import process_start_time, terminate_pid_if_identity
from zdd.process_exit import observe_original_exit, open_process

from . import mux_daemon_cutover
from .mux_file_lock import _try_lock_file_once, _unlock_file
from .self_install import default_root

LEGACY = "legacy"
NEW = "new"
#: Seconds between handoff checks; the first check runs immediately.
CHECK_INTERVAL_S = 5.0
#: Ceiling of the backoff while a routed peer is alive but does not answer.
MAX_CHECK_INTERVAL_S = 60.0
#: Consecutive serving observations of the selected daemon before self-retirement.
CONFIRMATIONS = 2
LOCK_NAME = "footprint-handoff.lock"
RECORD_NAME = "footprint-handoff.json"
#: Overall budget for the activation owner's retirement of the outgoing daemon.
RETIRE_DEADLINE_S = 30.0
#: How long the one drain attempt waits for in-flight requests to finish.
RETIRE_DRAIN_S = 5.0
#: How long the activation owner waits for its own daemon to serve (e.g. its resident lease).
SERVING_WAIT_S = 10.0
_REQUEST_TIMEOUT_S = 3.0
#: Kept back from the retirement deadline so a cancelled or unproven attempt can restore its drain.
_RESTORE_RESERVE_S = 1.0
_MIN_BUDGET_S = 0.05
_POLL_S = 0.1


@dataclass
class _State:
    next_check: float = 0.0
    confirms: int = 0
    self_retiring: bool = False
    #: Consecutive checks whose routed peer was alive but did not answer.
    unanswered: int = 0
    worker: threading.Thread | None = None
    #: The daemon's footprint, classified once by its first check; its root is fixed for its life.
    classified: bool = False
    mine: tuple[str, Path] | None = None


_STATES: weakref.WeakKeyDictionary[Any, _State] = weakref.WeakKeyDictionary()


def footprint_roots() -> dict[str, Path]:
    """The default Manager root of each install footprint for this profile."""
    profile = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
    return {
        LEGACY: profile / ".worktree-manager",
        NEW: Path.home() / ".copilot-extensions" / "apps" / "worktree-manager",
    }


def coordination_dir() -> Path:
    """Where both footprints' checks lock and record a drain in progress."""
    return mux_daemon_cutover.routing_dir(footprint_roots()[LEGACY])


def _key(path: Path) -> str:
    # Installed roots may carry the Windows extended-length prefix; resolve() keeps it.
    text = str(path.resolve())
    if os.name == "nt":
        if text[:8].casefold() == "\\\\?\\unc\\":
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
    return os.path.normcase(text)


def _same(left: Path, right: Path) -> bool:
    try:
        return _key(left) == _key(right)
    except OSError:
        return False


def classify(root: Path) -> tuple[str, Path] | None:
    """``(footprint, other footprint's root)`` for a default footprint root, else ``None``."""
    roots = footprint_roots()
    for name, path in roots.items():
        if _same(root, path):
            other = LEGACY if name == NEW else NEW
            return name, roots[other]
    return None


def selected_footprint() -> str | None:
    """The profile's selected footprint, or ``None`` when the selector is unreadable."""
    try:
        from .application_footprints import install_footprint

        return install_footprint()
    except (OSError, ValueError):
        return None


@contextmanager
def _coordinated(wait_s: float = 0.0) -> Iterator[bool]:
    """Hold the cross-footprint handoff lock, waiting up to ``wait_s``; ``False`` if another check holds it."""
    try:
        handle = open(coordination_dir() / LOCK_NAME, "a+b")
    except OSError:
        yield False
        return
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                held = _try_lock_file_once(handle)
            except OSError:
                held = False
            if held or time.monotonic() >= deadline:
                break
            time.sleep(_POLL_S)
        try:
            yield held
        finally:
            if held:
                try:
                    _unlock_file(handle)
                except OSError:
                    pass
    finally:
        handle.close()


_MY_BIRTH: list[str | None] = []


def _me() -> dict[str, Any]:
    if not _MY_BIRTH:
        _MY_BIRTH.append(process_start_time(os.getpid()))
    return {"pid": os.getpid(), "birth": _MY_BIRTH[0]}


def _is_me(process: dict[str, Any]) -> bool:
    me = _me()
    return bool(process.get("pid") == me["pid"] and process.get("birth") == me["birth"])


def _alive(process: dict[str, Any]) -> bool:
    """Whether the recorded process still runs; one that exited but is not yet reaped does not."""
    pid = int(process["pid"])
    birth = process.get("birth") or process_start_time(pid)
    if birth is None:
        return False
    try:
        # An exited, unreaped process keeps its start time; only its exit proves it is gone.
        return not observe_original_exit(pid, birth)
    except (OSError, ValueError, NotImplementedError):
        return process_start_time(pid) == birth


def _valid_record(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    owner, target = data.get("owner"), data.get("target")
    return (
        isinstance(owner, dict) and type(owner.get("pid")) is int
        and isinstance(target, dict) and type(target.get("pid")) is int
        and target.get("footprint") in (LEGACY, NEW)
        and isinstance(target.get("host"), str) and type(target.get("port")) is int
        and type(data.get("owns_drain", True)) is bool
    )


def _owns_drain(record: dict[str, Any]) -> bool:
    """Whether the recorded attempt owns its target's drain; one it found already draining does not."""
    return record.get("owns_drain", True) is True


def _read_record() -> dict[str, Any] | None:
    try:
        data = json.loads((coordination_dir() / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if _valid_record(data) else None


def _write_record(record: dict[str, Any]) -> bool:
    path = coordination_dir() / RECORD_NAME
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        os.replace(staged, path)
        return True
    except OSError:
        try:
            staged.unlink()
        except OSError:
            pass
        return False


def _clear_record() -> None:
    try:
        (coordination_dir() / RECORD_NAME).unlink()
    except FileNotFoundError:
        pass


def _remaining(deadline: float, cap: float | None = None) -> float:
    left = deadline - time.monotonic()
    return left if cap is None else min(cap, left)


def _routed_endpoint(root: Path) -> routing.Endpoint | None:
    try:
        table = routing.read_table(mux_daemon_cutover.routing_dir(root))
    except (OSError, ValueError, TypeError):
        return None
    raw = table.get("active") if isinstance(table, dict) else None
    endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if endpoint is None or not endpoint.port or endpoint.pid == os.getpid():
        return None
    return endpoint


def _client(
    target: dict[str, Any], root: Path, *, timeout: float = _REQUEST_TIMEOUT_S,
) -> mux_daemon_cutover.ControlClient:
    """A client whose request, response fragments and release share one ``timeout`` budget."""
    if timeout < _MIN_BUDGET_S:
        raise TimeoutError("footprint handoff budget exhausted")
    from .mux_serving_observation import _existing_token

    token, _identity = _existing_token(root)
    return mux_daemon_cutover.ControlClient(
        f"http://{routing.format_authority(target['host'], target['port'])}",
        root=root, token=token, timeout=timeout, completion_timeout_s=timeout,
    )


def _identify(
    target: dict[str, Any], root: Path, *, timeout: float = _REQUEST_TIMEOUT_S,
) -> tuple[str, dict[str, Any] | None]:
    """``("ok", health)`` from the target itself, ``("unreachable", None)``, or ``("mismatch", None)``.

    A mismatch is another process answering at the target's endpoint, such as a
    stale route whose port now belongs to a different daemon of the same root.
    """
    try:
        status = _client(target, root, timeout=timeout).health()
    except Exception:  # noqa: BLE001 - an unreachable peer is simply not serving.
        return "unreachable", None
    if not isinstance(status, dict):
        return "unreachable", None
    if type(status.get("pid")) is int and status["pid"] != target["pid"]:
        return "mismatch", None
    birth = status.get("process_start_time")
    if target.get("birth") is not None and birth is not None and birth != target["birth"]:
        return "mismatch", None
    return "ok", status


def _health(
    target: dict[str, Any], root: Path, *, timeout: float = _REQUEST_TIMEOUT_S,
) -> dict[str, Any] | None:
    """The target's own health report, or ``None`` when it is unreachable or is another process."""
    return _identify(target, root, timeout=timeout)[1]


def _serving(status: dict[str, Any] | None) -> bool:
    # Older daemons omit ``active``; a peer reporting ``active: False`` (passive) rejects normal work.
    return status is not None and status.get("status") == "ready" and status.get("active") is not False


def _restore(
    target: dict[str, Any], root: Path, outcome: str, *, timeout: float = _REQUEST_TIMEOUT_S,
) -> str:
    """Undo the drain this attempt owns; on failure the record keeps it owned for the next check."""
    try:
        _client(target, root, timeout=timeout).undrain()
    except Exception:  # noqa: BLE001 - the next check reconciles the recorded drain.
        return "restore-failed"
    _clear_record()
    return outcome


def _reconcile(
    runtime: Any, state: _State, footprint: str, other_root: Path, record: dict[str, Any],
) -> str | None:
    """Finish or undo a recorded drain; ``None`` once it no longer constrains this check."""
    owner, target = record["owner"], record["target"]
    if not _is_me(owner) and _alive(owner):
        return "handoff-pending"
    owned = _owns_drain(record)
    if target["footprint"] == footprint:
        if target["pid"] == os.getpid() and owned:
            # The other footprint drained this daemon and is gone: keep serving.
            if runtime.draining and not runtime.retire_requested and not runtime.shutdown_requested:
                runtime.undrain()
            _clear_record()
            return "restored-self"
        if owned and _alive(target):
            return "handoff-pending"
        _clear_record()
        return None
    if not owned:
        # The recorded attempt found its peer already retiring itself; that drain is the peer's own.
        _clear_record()
        return None
    # The other footprint's daemon was drained by an owner that is gone: undo that drain.
    status = _health(target, other_root)
    if status is None:
        if _alive(target):
            state.unanswered += 1
            return "retire-pending"
        _clear_record()
        return None
    state.unanswered = 0
    if status.get("status") != "draining":
        # The recorded drain never took effect: nothing to restore, and undrain would clear other intent.
        _clear_record()
        return None
    return _restore(target, other_root, "restored-other")


def _self_retirement(runtime: Any, state: _State, footprint: str) -> str:
    if runtime.shutdown_requested or not runtime.retire_requested:
        state.self_retiring = False
        return "inactive"
    routed_here = mux_daemon_cutover.active_generation_for_pid(os.getpid(), root=Path(runtime.root)) is not None
    if selected_footprint() == footprint and routed_here:
        runtime.undrain()
        state.self_retiring = False
        return "self-retire-cancelled"
    return "retiring-self"


def _converge(runtime: Any, state: _State, footprint: str, other_root: Path) -> str:
    selected = selected_footprint()
    if selected is None or selected == footprint:
        # The selected footprint's activation owner retires its peer; the resident never does.
        state.confirms = state.unanswered = 0
        return "not-applicable" if selected is None else "selected"
    endpoint = _routed_endpoint(other_root)
    target = None if endpoint is None else {
        "footprint": LEGACY if footprint == NEW else NEW,
        "pid": endpoint.pid, "birth": None, "host": endpoint.client_host, "port": endpoint.port,
    }
    status = None if target is None else _health(target, other_root)
    # Back off only from a live peer that stops answering; a stale route fails fast.
    silent = status is None and target is not None and type(target["pid"]) is int and _alive(target)
    state.unanswered = state.unanswered + 1 if silent else 0
    if target is None or not _serving(status):
        state.confirms = 0
        return "no-other"
    state.confirms += 1
    if state.confirms < CONFIRMATIONS:
        return "confirming"
    # Read the selector only after the final health response, so a reversal during it cancels.
    serving = _serving(_health(target, other_root))
    if not serving or selected_footprint() != selected:
        state.confirms = 0
        return "selection-changed"
    state.confirms = 0
    state.self_retiring = True
    runtime.begin_retire()
    return "retiring-self"


def _interval(state: _State) -> float:
    return min(CHECK_INTERVAL_S * 2.0 ** min(state.unanswered, 6), MAX_CHECK_INTERVAL_S)


def sync(runtime: Any, *, resident: bool) -> str:
    """Start one throttled handoff check for ``runtime`` off its work loop; returns what it did.

    Peer probes can block for a request timeout, so the check runs on one
    background thread per runtime and the caller's loop never waits on a peer.
    """
    if not resident or runtime.passive or runtime.shutdown_requested:
        return "inactive"
    state = _STATES.setdefault(runtime, _State())
    if state.worker is not None and state.worker.is_alive():
        return "checking"
    # Classification resolves paths, so only the worker does it; a cached negative needs no filesystem.
    if state.classified and state.mine is None:
        return "not-applicable"
    if time.monotonic() < state.next_check:
        return "throttled"
    state.worker = threading.Thread(
        target=_check_quietly, args=(runtime,), name="mux-footprint-handoff", daemon=True,
    )
    state.worker.start()
    return "started"


def _check_quietly(runtime: Any) -> None:
    try:
        check(runtime, resident=True)
    except Exception:  # noqa: BLE001 - a failed check is retried on the next interval.
        pass


def check(runtime: Any, *, resident: bool, now: float | None = None) -> str:
    """One throttled handoff check for ``runtime``, run synchronously; returns the action taken."""
    if not resident or runtime.passive or runtime.shutdown_requested:
        return "inactive"
    state = _STATES.setdefault(runtime, _State())
    current = time.monotonic() if now is None else now
    if current < state.next_check:
        return "throttled"
    state.next_check = current + CHECK_INTERVAL_S
    try:
        return _check(runtime, state)
    finally:
        state.next_check = current + _interval(state)


def _check(runtime: Any, state: _State) -> str:
    if not state.classified:
        state.mine = classify(Path(runtime.root))
        state.classified = True
    mine = state.mine
    if mine is None:
        state.confirms = 0
        return "not-applicable"
    footprint, other_root = mine
    if footprint == LEGACY:
        # The coordination directory lives in this daemon's own root; a new-footprint
        # daemon never creates a legacy root that is not installed.
        try:
            coordination_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    if not coordination_dir().is_dir():
        state.confirms = 0
        return "inactive" if runtime.draining else "no-other"
    with _coordinated() as held:
        if not held:
            return "busy"
        record = _read_record()
        action = None if record is None else _reconcile(runtime, state, footprint, other_root, record)
        if action is not None:
            return action
        if state.self_retiring:
            return _self_retirement(runtime, state, footprint)
        if runtime.draining:
            return "inactive"
        return _converge(runtime, state, footprint, other_root)


def _selected_serving(root: Path, deadline: float) -> bool:
    """Whether this footprint's own routed daemon reports ready, active service before ``deadline``.

    A published cutover or a same-version probe can still be passive while its
    daemon waits for the resident lease; only explicit ``active: True`` counts.
    """
    while True:
        endpoint = _routed_endpoint(root)
        if endpoint is not None and endpoint.pid is not None:
            target = {"pid": endpoint.pid, "birth": None, "host": endpoint.client_host, "port": endpoint.port}
            status = _health(target, root, timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))
            if status is not None and status.get("status") == "ready" and status.get("active") is True:
                return True
        if _remaining(deadline) <= _POLL_S:
            return False
        time.sleep(_POLL_S)


def _command_line(pid: int, timeout: float) -> list[str]:
    """``pid``'s argv from one native probe bounded by ``timeout``; empty when it cannot be read exactly.

    Each argument keeps its embedded spaces and quotes, so a ``--root`` that
    contains them still compares as one path.
    """
    if sys.platform == "win32":
        argv = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            f'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CommandLine',
        ]
        out = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, timeout=timeout, check=False, **no_window_kwargs(),
        )
        text = (out.stdout or "").strip()
        return _windows_argv(text) if text else []
    if sys.platform == "linux":
        try:
            parts = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            return []
        if parts and not parts[-1]:
            parts.pop()  # The terminator after the last argument.
        return [os.fsdecode(part) for part in parts]
    if sys.platform == "darwin":
        payload = _darwin_procargs(pid)
        return [] if payload is None else _procargs_argv(payload)
    return []


def _windows_argv(command_line: str) -> list[str]:
    """Split a Windows command line as the C runtime does when it builds a process's argv."""
    import ctypes
    from ctypes import wintypes

    windll: Any = ctypes
    shell32 = windll.WinDLL("shell32", use_last_error=True)
    kernel32 = windll.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    count = ctypes.c_int(0)
    argv = shell32.CommandLineToArgvW(command_line, ctypes.byref(count))
    if not argv:
        raise OSError(windll.get_last_error(), "CommandLineToArgvW failed")
    try:
        return [str(argv[index]) for index in range(count.value)]
    finally:
        kernel32.LocalFree(argv)


def _darwin_procargs(pid: int) -> bytes | None:
    """``pid``'s bounded ``KERN_PROCARGS2`` payload, or ``None`` when it cannot be read."""
    import ctypes

    try:
        query = ctypes.CDLL(None, use_errno=True).sysctl
        query.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        query.restype = ctypes.c_int
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, exact PID
        size = ctypes.c_size_t()
        if query(mib, 3, None, ctypes.byref(size), None, 0) != 0 or not 4 < size.value <= 1 << 20:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if query(mib, 3, buffer, ctypes.byref(size), None, 0) != 0 or not 4 < size.value <= len(buffer):
            return None
        return buffer.raw[:size.value]
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _procargs_argv(payload: bytes) -> list[str]:
    """The argv in a ``KERN_PROCARGS2`` payload: argc, the exec path, padding, then argc arguments.

    The environment strings that follow the arguments are never read. A
    truncated or malformed payload yields no arguments.
    """
    if len(payload) < 4:
        return []
    argc = int.from_bytes(payload[:4], sys.byteorder, signed=True)
    if not 0 < argc <= 4096:
        return []
    executable, separator, remaining = payload[4:].partition(b"\0")
    if not executable or not separator:
        return []
    remaining = remaining.lstrip(b"\0")
    arguments: list[str] = []
    for _ in range(argc):
        argument, separator, remaining = remaining.partition(b"\0")
        if not separator:
            return []
        arguments.append(os.fsdecode(argument))
    return arguments


def _is_target_daemon(pid: int, root: Path, *, timeout: float) -> bool:
    """Whether ``pid`` runs ``worktree_manager mux-daemon run`` bound to ``root``, in any root spelling."""
    tokens = _command_line(pid, timeout)
    if not mux_daemon_cutover._is_mux_daemon_cmdline(" ".join(tokens)):
        return False
    for token in tokens:
        if token.startswith("--root="):
            return _same(Path(token.split("=", 1)[1]).expanduser(), root)
    return _same(default_root(follow=False), root)


def _force_stop(target: dict[str, Any], root: Path, footprint: str, deadline: float) -> str:
    """Stop exactly the recorded mux-daemon process: ``stopped``, ``cancelled`` or ``unproven``.

    Never a session host or a reused pid: one native probe bounded by the
    remaining budget verifies the mux-daemon command line and ``--root``, the
    selection is checked again after that blocking probe, and the kill goes
    through an OS object bound to the recorded process start time. Unlike the
    legacy-lock cutover, this reaches the identity-bound kill for a
    protocol-aware daemon, but only after its one drain and shutdown failed.
    """
    if not _alive(target):
        return "stopped"
    budget = _remaining(deadline)
    if budget < _MIN_BUDGET_S:
        return "unproven"
    try:
        identified = _is_target_daemon(target["pid"], root, timeout=budget)
    except (OSError, ValueError, subprocess.SubprocessError):
        identified = False
    if selected_footprint() != footprint:
        return "cancelled"
    budget = _remaining(deadline)
    if not identified or budget < _MIN_BUDGET_S:
        return "unproven" if _alive(target) else "stopped"
    try:
        result = _terminate(target["pid"], target["birth"], exit_timeout=budget)
    except (OSError, ValueError):
        result = {}
    if all(result.get(key) is True for key in ("killed", "identity_verified", "exit_confirmed")):
        return "stopped"
    return "unproven" if _alive(target) else "stopped"


def _terminate(pid: int, birth: str | None, *, exit_timeout: float) -> dict[str, Any]:
    """Signal exactly the process ``pid`` born at ``birth``; macOS has no pidfd for zdd's binding."""
    if sys.platform == "darwin":
        return _terminate_darwin(pid, birth, exit_timeout=exit_timeout)
    return terminate_pid_if_identity(pid, birth, exit_timeout=exit_timeout)


def stop_unready_publication_daemon(
    root: Path, endpoint: routing.Endpoint, *, can_stop: Callable[[], bool], authorize: Callable[[], None],
) -> bool:
    """Under cutover custody, stop only the installed incoming bootstrap's exact native process."""
    pid, birth, generation = endpoint.pid, endpoint.process_start_time, endpoint.version
    if (
        endpoint.bind != "127.0.0.1" or not 0 < endpoint.port < 65536 or endpoint.generation <= 0
        or pid is None or pid <= 0 or not birth or not generation
    ):
        return False
    launcher = root / "versions" / generation / ".runtime-bootstrap" / "runtime_launcher.py"
    try:
        if process_start_time(pid) != birth:
            return observe_original_exit(pid, birth)
        argv = _command_line(pid, timeout=3.0)
        if not (
            argv[1:6] == ["-I", "-S", "-B", "-X", "utf8"] and len(argv) >= 12
            and Path(argv[6]) == launcher
            and argv[7:12] == ["-m", "worktree_manager", "mux-daemon", "run", f"--root={root}"]
            and argv[12:] in ([], [f"--listen-port={endpoint.port}", "--passive"])
        ):
            return observe_original_exit(pid, birth)
        authorize()
        if process_start_time(pid) != birth or not can_stop():
            return False
        result = _terminate(pid, birth, exit_timeout=5.0)
        return (
            result.get("identity_verified") is True and result.get("exit_confirmed") is True
            or observe_original_exit(pid, birth)
        )
    except (OSError, ValueError, NotImplementedError, subprocess.SubprocessError):
        return False


def archive_ready_publication(
    root: Path, endpoint: routing.Endpoint, table: dict[str, Any], publication: ModuleType, *,
    still_owned: Callable[[], bool], authorize: Callable[[], None],
) -> bool:
    """Archive only an exited, bound cutover's record; keep unknown writer custody untouched."""
    from zdd import breadcrumb
    from .mux_serving_observation import probe_publication_health

    directory = mux_daemon_cutover.routing_dir(root)
    path = breadcrumb.breadcrumb_path(directory)
    snapshot = publication.state_path(path, private=True, max_bytes=8192)
    if snapshot is None or endpoint.pid is None or not endpoint.process_start_time:
        return False
    record = json.loads(publication.CopyPublication._bytes(path, snapshot))
    if (
        not isinstance(record, dict)
        or record.get("state") not in ("flipped", "draining", "committed", "publication-uncertain")
        or record.get("requires_writer_reconciliation", False) is not False
        or record.get("predecessor_drain_requested", record.get("old") is not None) is not False
        or type(record.get("new_pid")) is not int or record["new_pid"] != endpoint.pid
        or type(record.get("new_port")) is not int or record["new_port"] != endpoint.port
        or record.get("new_process_start_time") != endpoint.process_start_time
        or record.get("old") is not None and record["old"] != table.get("previous")
        or breadcrumb.owner_exited(record) is not True
    ):
        return False
    authorize()
    if probe_publication_health(root, table) != "ready":
        return False
    with routing.routing_lock(directory, deadline=time.monotonic() + 1):
        if not still_owned() or publication.state_path(path, private=True, max_bytes=8192) != snapshot:
            return False
        archive = path.with_name(f"cutover.manager-settled-{snapshot.digest}.json")
        publication._publish_receipt(path, archive)
        if os.name != "nt":
            parent_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    return True


def _terminate_darwin(pid: int, birth: str | None, *, exit_timeout: float) -> dict[str, Any]:
    """SIGTERM ``pid`` only while it is still the process born at ``birth``.

    ``open_process`` registers a kqueue NOTE_EXIT watch between two native
    birth checks, so the watch belongs to the recorded process; birth is checked
    once more right before the signal. Without a pidfd that one syscall is the
    narrowest reuse window Darwin allows. Exit is confirmed through the watch,
    never by looking the pid up again.
    """
    method = "darwin-kqueue"
    if birth is None:
        return {"killed": False, "identity_verified": False, "method": method}
    try:
        reference = open_process(pid, birth)
    except (OSError, ValueError, NotImplementedError):  # ProcessLookupError is an OSError.
        return {"killed": False, "identity_verified": False, "method": method}
    timeout = min(max(exit_timeout, 0.0), 30.0)
    killed = False
    try:
        if reference.wait(0):
            return {"killed": False, "identity_verified": True, "exit_confirmed": True, "method": method}
        if native_identity(pid)[0] != birth:
            return {"killed": False, "identity_verified": False, "method": method}
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except ProcessLookupError:
            pass  # Exited after the birth check; the watch still proves it was this process.
        return {"killed": killed, "identity_verified": True, "exit_confirmed": reference.wait(timeout),
                "method": method}
    except (OSError, ValueError, NotImplementedError, TimeoutError, RuntimeError):
        return {"killed": killed, "identity_verified": killed, "method": method}
    finally:
        reference.close()


def _wait_exit(target: dict[str, Any], deadline: float) -> bool:
    while _alive(target):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)
    return True


def _cancel(target: dict[str, Any], root: Path, sent: bool, deadline: float) -> str:
    """The selection reversed mid-retirement: undo only the drain this attempt sent."""
    if not sent:
        _clear_record()
        return "selection-changed"
    return _restore(target, root, "selection-changed", timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))


def _retire(
    target: dict[str, Any], root: Path, footprint: str, deadline: float, *, owns_drain: bool = True,
) -> str:
    """One bounded drain, then shutdown, else an identity-scoped force-stop of the recorded target.

    Every step runs on the budget left before ``deadline``, minus a reserve
    that lets a cancelled or unproven attempt restore its drain in time. A
    target that was already draining (its own self-retirement) is never
    undrained by this attempt, which does not own that drain.
    """
    work = deadline - _RESTORE_RESERVE_S
    sent = drained = False
    drain_s = min(RETIRE_DRAIN_S, max(0.0, _remaining(work)) / 3)
    try:
        client = _client(target, root, timeout=_remaining(work, drain_s + _REQUEST_TIMEOUT_S))
        sent = owns_drain
        # Not ControlClient.drain(): that adopts a successor routed in the *same* root.
        result = client._request(
            mux_daemon_cutover.drain_kind(), {"timeout": drain_s, "poll": 0.05, "force": False},
        )
        drained = bool(result.get("drained"))
    except Exception:  # noqa: BLE001 - a lost or refused drain falls through to the bounded stop.
        pass
    if selected_footprint() != footprint:
        return _cancel(target, root, sent, deadline)
    if drained:
        try:
            _client(target, root, timeout=_remaining(work, _REQUEST_TIMEOUT_S)).shutdown()
        except Exception:  # noqa: BLE001 - the force-stop below bounds the cutoff.
            pass
        if _wait_exit(target, time.monotonic() + max(0.0, _remaining(work)) / 2):
            _clear_record()
            return "retired"
        if selected_footprint() != footprint:
            return _cancel(target, root, sent, deadline)
    stop = _force_stop(target, root, footprint, work)
    if stop == "cancelled":
        return _cancel(target, root, sent, deadline)
    if stop == "stopped" and _wait_exit(target, work):
        _clear_record()
        return "force-stopped"
    # Reported, never a veto: leave the survivor serving so its own self-retirement can finish.
    if not sent:
        _clear_record()
    else:
        # A failed undrain stays recorded for the residents.
        _restore(target, root, "cleanup-unproven", timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))
    return "cleanup-unproven"


def retire_outgoing(root: Path, *, deadline_s: float = RETIRE_DEADLINE_S) -> dict[str, Any]:
    """Retire the other footprint's daemon after activating ``root``; the result never vetoes activation.

    Called by the selected footprint's activation owner, which runs the incoming
    slot's code, so an outgoing daemon that predates this handoff is still retired.
    Nothing is touched until ``root``'s own daemon reports ready, active service
    within :data:`SERVING_WAIT_S`; one ``deadline_s`` budget from entry bounds the rest.
    """
    deadline = time.monotonic() + deadline_s
    mine = classify(root)
    if mine is None:
        return {"outcome": "not-applicable"}
    footprint, other_root = mine
    if selected_footprint() != footprint:
        return {"outcome": "not-selected"}
    endpoint = _routed_endpoint(other_root)
    birth = None if endpoint is None or endpoint.pid is None else process_start_time(endpoint.pid)
    if endpoint is None or birth is None:
        return {"outcome": "no-other"}
    if endpoint.process_start_time is not None and endpoint.process_start_time != birth:
        # The routed daemon exited and its pid was reused: never adopt the later process's identity.
        return {"outcome": "no-other"}
    other = LEGACY if footprint == NEW else NEW
    target = {
        "footprint": other, "pid": endpoint.pid, "birth": birth,
        "host": endpoint.client_host, "port": endpoint.port,
    }
    report: dict[str, Any] = {"pid": endpoint.pid, "footprint": other}
    gate = _peer_gate(*_identify(target, other_root, timeout=_remaining(deadline, _REQUEST_TIMEOUT_S)))
    if gate is not None:
        return {**report, "outcome": gate}
    if not _selected_serving(root, min(deadline, time.monotonic() + SERVING_WAIT_S)):
        # The outgoing daemon may be the only one serving; its own self-retirement converges later.
        return {**report, "outcome": "incoming-not-serving"}
    if footprint == LEGACY:
        try:
            coordination_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    with _coordinated(wait_s=max(0.0, min(_remaining(deadline) / 3, 10.0))) as held:
        if not held:
            return {**report, "outcome": "busy"}
        # Identify the peer again right before any request that changes it: the route may have gone stale.
        kind, status = _identify(target, other_root, timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))
        gate = _peer_gate(kind, status)
        if gate is not None:
            return {**report, "outcome": gate}
        record = _read_record()
        adopted = False
        if record is not None:
            pending, adopted = _settle_prior(record, target, other_root, footprint, deadline)
            if pending is not None:
                return {**report, "outcome": pending}
        owns_drain = adopted or status is None or status.get("status") != "draining"
        if not _write_record({"owner": _me(), "target": target, "owns_drain": owns_drain}):
            return {**report, "outcome": "retire-failed"}
        return {**report, "outcome": _retire(target, other_root, footprint, deadline, owns_drain=owns_drain)}


def _peer_gate(kind: str, status: dict[str, Any] | None) -> str | None:
    """Why the outgoing peer must be left alone, or ``None`` when this attempt may retire it."""
    if kind == "mismatch":
        # Another process answers at the routed endpoint; its drain or shutdown would hit the wrong daemon.
        return "other-mismatch"
    if status is not None and status.get("status") == "ready" and status.get("active") is False:
        # A passive peer is the other footprint's own successor mid-cutover; leave it to that owner.
        # A draining peer also reports inactive, but it is already leaving: retire it within the deadline.
        return "other-passive"
    return None


def _settle_prior(
    record: dict[str, Any], target: dict[str, Any], other_root: Path, footprint: str, deadline: float,
) -> tuple[str | None, bool]:
    """Settle a drain an earlier attempt left recorded before this attempt replaces its record.

    Returns an outcome that ends this attempt with the record kept, or ``None``
    and whether this attempt adopts the recorded drain of ``target`` itself, so
    an unproven stop still restores a drain a crashed or failed attempt owned.
    """
    owner, prior = record["owner"], record["target"]
    if not _is_me(owner) and _alive(owner):
        return "handoff-pending", False
    owned = _owns_drain(record)
    same = (
        prior["footprint"] == target["footprint"] and prior["pid"] == target["pid"]
        and prior.get("birth") in (None, target["birth"])
    )
    if same:
        return None, owned
    if not owned or not _alive(prior):
        return None, False
    if prior["footprint"] == footprint:
        # A daemon of this footprint restores its own recorded drain once it sees the owner gone.
        return "handoff-pending", False
    status = _health(prior, other_root, timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))
    if status is None:
        return "handoff-pending", False
    if status.get("status") != "draining":
        return None, False
    restored = _restore(prior, other_root, "restored", timeout=_remaining(deadline, _REQUEST_TIMEOUT_S))
    return (None if restored == "restored" else restored), False
