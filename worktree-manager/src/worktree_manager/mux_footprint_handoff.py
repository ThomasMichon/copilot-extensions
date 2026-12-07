"""Hand the resident mux daemon over between the legacy and new install footprints.

The legacy Manager root (``~/.worktree-manager``) and the new-footprint app root
(``~/.copilot-extensions/apps/worktree-manager``) each keep their own routing
table, so a daemon in one never sees a successor in the other as superseding
it. The profile's install-footprint selector decides which footprint serves:

* the selected footprint's resident daemon drains and shuts down a serving
  daemon still routed in the other footprint;
* an unselected footprint's resident daemon retires itself once the selected
  footprint's daemon is confirmed serving, so an older selected daemon that
  predates this handoff still converges on one daemon.

Both footprints' checks serialize on one lock in the legacy root's routing
directory, beside a durable record of the drain in progress. The record is
written before the drain request, so a lost response or a failed shutdown or
undrain leaves the attempt owned: its owner, a restarted owner, or the drained
daemon itself (once the owner is gone) finishes or undoes it. Selection and
this daemon's own serving state are revalidated before drain, shutdown and
self-retirement; a reversal restores only the drain its cancelled attempt owns.

Neither side acts without a serving daemon in the selected footprint: a peer
that reports itself passive or draining does not count. A custom
``WORKTREE_MANAGER_ROOT`` outside both footprints is never touched. The daemon
is a request server, not the PTY host, so hosted sessions survive.
"""

from __future__ import annotations

import json
import os
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from zdd import routing
from zdd.diagnostics import process_start_time

from . import mux_daemon_cutover
from .mux_file_lock import _try_lock_file_once, _unlock_file

LEGACY = "legacy"
NEW = "new"
#: Seconds between handoff checks; the first check runs immediately.
CHECK_INTERVAL_S = 5.0
#: Consecutive serving observations of the selected daemon before self-retirement.
CONFIRMATIONS = 2
LOCK_NAME = "footprint-handoff.lock"
RECORD_NAME = "footprint-handoff.json"
_DRAIN_TIMEOUT_S = 0.5
_REQUEST_TIMEOUT_S = 3.0


@dataclass
class _State:
    next_check: float = 0.0
    confirms: int = 0
    self_retiring: bool = False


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
def _coordinated() -> Iterator[bool]:
    """Hold the cross-footprint handoff lock; ``False`` while the other footprint's check holds it."""
    try:
        handle = open(coordination_dir() / LOCK_NAME, "a+b")
    except OSError:
        yield False
        return
    try:
        try:
            held = _try_lock_file_once(handle)
        except OSError:
            held = False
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
    return process.get("pid") == me["pid"] and process.get("birth") == me["birth"]


def _alive(process: dict[str, Any]) -> bool:
    birth = process_start_time(int(process["pid"]))
    return birth is not None and (process.get("birth") is None or birth == process.get("birth"))


def _valid_record(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    owner, target = data.get("owner"), data.get("target")
    return (
        isinstance(owner, dict) and type(owner.get("pid")) is int
        and isinstance(target, dict) and type(target.get("pid")) is int
        and target.get("footprint") in (LEGACY, NEW)
        and isinstance(target.get("host"), str) and type(target.get("port")) is int
    )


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


def _other_endpoint(root: Path) -> routing.Endpoint | None:
    try:
        table = routing.read_table(mux_daemon_cutover.routing_dir(root))
    except (OSError, ValueError, TypeError):
        return None
    raw = table.get("active") if isinstance(table, dict) else None
    endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if endpoint is None or not endpoint.port or endpoint.pid == os.getpid():
        return None
    return endpoint


def _client(target: dict[str, Any], root: Path) -> mux_daemon_cutover.ControlClient:
    from .mux_serving_observation import _existing_token

    token, _identity = _existing_token(root)
    return mux_daemon_cutover.ControlClient(
        f"http://{routing.format_authority(target['host'], target['port'])}",
        root=root, token=token, timeout=_REQUEST_TIMEOUT_S,
    )


def _health(target: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """The target's own health report, or ``None`` when it is unreachable or is another process."""
    try:
        status = _client(target, root).health()
    except Exception:  # noqa: BLE001 - an unreachable peer is simply not serving.
        return None
    if not isinstance(status, dict):
        return None
    if type(status.get("pid")) is int and status["pid"] != target["pid"]:
        return None
    birth = status.get("process_start_time")
    if target.get("birth") is not None and birth is not None and birth != target["birth"]:
        return None
    return status


def _serving(status: dict[str, Any] | None) -> bool:
    # Older daemons omit ``active``; a peer reporting ``active: False`` (passive) rejects normal work.
    return status is not None and status.get("status") == "ready" and status.get("active") is not False


def _still_serving(runtime: Any) -> bool:
    return (
        not runtime.passive and not runtime.shutdown_requested and not runtime.retire_requested
        and runtime.accepting_requests()
    )


def _restore(client: mux_daemon_cutover.ControlClient, outcome: str) -> str:
    """Undo the drain this attempt owns; on failure the record keeps it owned for the next check."""
    try:
        client.undrain()
    except Exception:  # noqa: BLE001 - the next check reconciles the recorded drain.
        return "restore-failed"
    _clear_record()
    return outcome


def _drive(runtime: Any, footprint: str, target: dict[str, Any], root: Path) -> str:
    """Drain, revalidate and shut down the recorded target; restore it if retirement cannot proceed."""
    try:
        client = _client(target, root)
        # Not ControlClient.drain(): that adopts a successor routed in the *same* root.
        result = client._request(
            mux_daemon_cutover.drain_kind(),
            {"timeout": _DRAIN_TIMEOUT_S, "poll": 0.05, "force": False},
        )
    except Exception:  # noqa: BLE001 - the drain may have taken effect; the record keeps it owned.
        return "retire-pending"
    if selected_footprint() != footprint or not _still_serving(runtime):
        return _restore(client, "restored-other")
    if not result.get("drained"):
        return _restore(client, "drain-deferred")
    try:
        client.shutdown()
    except Exception:  # noqa: BLE001 - the next check retries the recorded retirement.
        return "retire-pending"
    _clear_record()
    return "retired-other"


def _reconcile(runtime: Any, footprint: str, other_root: Path, record: dict[str, Any]) -> str | None:
    """Finish or undo a recorded drain; ``None`` once it no longer constrains this check."""
    owner, target = record["owner"], record["target"]
    if not _is_me(owner) and _alive(owner):
        return "handoff-pending"
    if target["footprint"] == footprint:
        if target["pid"] == os.getpid():
            # The other footprint drained this daemon and is gone: keep serving.
            if runtime.draining and not runtime.retire_requested and not runtime.shutdown_requested:
                runtime.undrain()
            _clear_record()
            return "restored-self"
        if _alive(target):
            return "handoff-pending"
        _clear_record()
        return None
    status = _health(target, other_root)
    if status is None:
        if _alive(target):
            return "retire-pending"
        _clear_record()
        return None
    if selected_footprint() == footprint and _still_serving(runtime):
        if not _is_me(owner) and not _write_record({"owner": _me(), "target": target}):
            return "retire-failed"
        return _drive(runtime, footprint, target, other_root)
    if status.get("status") != "draining":
        # The recorded drain never took effect: nothing to restore, and undrain would clear other intent.
        _clear_record()
        return None
    try:
        client = _client(target, other_root)
    except Exception:  # noqa: BLE001 - the next check retries.
        return "restore-failed"
    return _restore(client, "restored-other")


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
    if selected is None:
        state.confirms = 0
        return "not-applicable"
    endpoint = _other_endpoint(other_root)
    target = None if endpoint is None else {
        "footprint": LEGACY if footprint == NEW else NEW,
        "pid": endpoint.pid, "birth": None, "host": endpoint.client_host, "port": endpoint.port,
    }
    status = None if target is None else _health(target, other_root)
    if target is None or not _serving(status):
        state.confirms = 0
        return "no-other"
    if footprint == selected:
        state.confirms = 0
        target["birth"] = status.get("process_start_time") or process_start_time(target["pid"])
        if not _write_record({"owner": _me(), "target": target}):
            return "retire-failed"
        return _drive(runtime, footprint, target, other_root)
    state.confirms += 1
    if state.confirms < CONFIRMATIONS:
        return "confirming"
    if selected_footprint() != selected or not _serving(_health(target, other_root)):
        state.confirms = 0
        return "selection-changed"
    state.confirms = 0
    state.self_retiring = True
    runtime.begin_retire()
    return "retiring-self"


def sync(runtime: Any, *, resident: bool, now: float | None = None) -> str:
    """One throttled handoff check for ``runtime``; returns the action taken."""
    if not resident or runtime.passive or runtime.shutdown_requested:
        return "inactive"
    state = _STATES.setdefault(runtime, _State())
    current = time.monotonic() if now is None else now
    if current < state.next_check:
        return "throttled"
    state.next_check = current + CHECK_INTERVAL_S
    mine = classify(Path(runtime.root))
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
        action = None if record is None else _reconcile(runtime, footprint, other_root, record)
        if action is not None:
            return action
        if state.self_retiring:
            return _self_retirement(runtime, state, footprint)
        if runtime.draining:
            return "inactive"
        return _converge(runtime, state, footprint, other_root)
