"""Connection Owner registry -- durable, ref-counted ownership of a CodeSpace's
persistent connection (the credential relay + the exclusive claim), independent
of any single agent-bridge dispatch.

Background
----------
Three consumers share a machine's link to a CodeSpace and must coexist without
breaking each other: agent-bridge **dispatch** (ACP / Session-Host), the
**credential-relay**, and one-off ``agent-codespaces ssh`` commands. They do not
conflict over connectivity -- they conflict over two *single-owner* resources:
the relay ``-R`` bind (dotfiles#561) and the exclusive claim (dotfiles#897). The
fix is to give those a single durable **Connection Owner** and make the three
consumers non-owning **tenants**.

The registry records which tenants need the durable connection and whether its
relay is pinned. Its host-side JSON file (``~/.agent-codespaces/connection-owner.json``)
is guarded by an exclusive lock and written atomically. The reconciler below
owns the channels that realize that intent.

Model
-----
A Connection Owner keeps one durable connection per CodeSpace on this machine
alive while there is any reason to:

* the credential relay is **pinned** (``pin=True`` -- the relay is the Owner's
  own always-on service while the CodeSpace should be able to authenticate), or
* at least one **tenant** currently needs it (a dispatch, a one-off ssh, ...).
  Tenants are ref-counted by id and heartbeated, so a forgotten tenant is
  reclaimed by TTL.

:func:`should_hold` = pinned **or** >= 1 live tenant. Only when it is ``False``
may a later increment tear the connection down.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import asyncio
import json
import logging
import os
import platform
import time
from pathlib import Path
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, fields
from typing import TYPE_CHECKING, Any, Protocol, cast

from .config import RUNTIME_DIR, ensure_runtime_dir
from .owner_identity import beacon_identity, owner_identity_matches, owner_process_identity
from .owner_ports import sanitize_port as _sanitize_port
from .owner_ports import clear_session_forwards, sanitize_hold_forwards, set_hold_forwards
from .owner_startup import DEFAULT_OWNER_STARTUP_TIMEOUT, spawn_owner_process, wait_for_owner_startup
from .owner_liveness import (
    OwnerLiveness,
    _LIVE_STALE_FLOOR as _LIVE_STALE_FLOOR,
    active_relay_ports_of as _active_relay_ports_of,
    channel_host_port_drifted as _channel_host_port_drifted,
    sanitize_relay_ports as _sanitize_relay_ports,
)
from . import owner_session_records
from .owner_session_records import DEFAULT_TTL as DEFAULT_TTL, OwnerHold as OwnerHold
from . import __version__ as _PROCESS_VERSION
from .source_build import capture_owner_runtime

if TYPE_CHECKING:
    from .session_forwards import SessionForwards

log = logging.getLogger("agent-codespaces")

OWNER_FILE = RUNTIME_DIR / "connection-owner.json"
_LOCK_FILE = RUNTIME_DIR / "connection-owner.lock"

# A tenant is held by a *logical* consumer (a dispatch, a one-off ssh), not by
# the short-lived CLI process that registered it, so reclamation is TTL-based: a
# live tenant refreshes via :func:`heartbeat`; a forgotten one expires after the
# TTL. A **pinned** relay has no TTL -- it persists until explicitly unpinned.
# A session tenant (a detached CLI-mode session) is renewed by the Owner's own
# venue probe while its mux session exists, but never beyond this absolute cap
# from its first hold -- a forgotten session cannot hold a CodeSpace's
# connection (and keep it awake) forever.
DEFAULT_SESSION_MAX_LEASE = 24 * 3600.0


def _this_host() -> str:
    return platform.node()


@contextmanager
def _owner_lock(timeout: float = 10.0, poll: float = 0.05) -> Iterator[None]:
    """Cross-platform exclusive lock via O_CREAT|O_EXCL lock file.

    Mirrors :func:`agent_codespaces.lease._lease_lock`, with its own lock file so
    the two stores never serialize against each other.
    """
    ensure_runtime_dir()
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except PermissionError:
            # Windows can expose an unlinking lock as access-denied until the
            # last handle closes. Never steal it or hide a persistent I/O error.
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(poll)
        except FileExistsError:
            if time.monotonic() >= deadline:
                # Stale lock recovery: if older than timeout*3, steal it.
                try:
                    age = time.time() - _LOCK_FILE.stat().st_mtime
                    if age > timeout * 3:
                        _LOCK_FILE.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                raise RuntimeError(
                    "Could not acquire connection-owner lock (held by another process)"
                ) from None
            time.sleep(poll)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        _LOCK_FILE.unlink(missing_ok=True)


def _read_holds() -> dict[str, OwnerHold]:
    """Read connection-owner.json -> {codespace: OwnerHold}. {} if absent/corrupt."""
    if not OWNER_FILE.exists():
        return {}
    try:
        raw = json.loads(OWNER_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.warning("connection-owner.json unreadable; treating as empty")
        return {}
    if not isinstance(raw, dict):
        log.warning("connection-owner.json is not an object; treating as empty")
        return {}
    holds: dict[str, OwnerHold] = {}
    known_fields = {f.name for f in fields(OwnerHold)}
    for codespace, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        # Tolerate forward-compat extra keys (a newer writer may add fields):
        # filter to this dataclass's fields rather than dropping the whole record
        # on an unknown key, and force ``codespace`` to the map key.
        fields_in = {k: v for k, v in rec.items() if k in known_fields}
        fields_in["codespace"] = codespace
        try:
            hold = OwnerHold(**fields_in)
        except TypeError:
            continue
        hold.tenants = owner_session_records.normalize_tenants(hold.tenants)
        hold.daemon_port = _sanitize_port(hold.daemon_port)
        sanitize_hold_forwards(hold)
        hold.sessions = owner_session_records.normalize_sessions(hold.sessions)
        holds[codespace] = hold
    return holds


def _write_holds(holds: dict[str, OwnerHold]) -> None:
    """Atomically write connection-owner.json."""
    ensure_runtime_dir()
    tmp = OWNER_FILE.with_suffix(".json.tmp")
    payload = {c: asdict(hold) for c, hold in holds.items()}
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, OWNER_FILE)


def _prune_hold(hold: OwnerHold, ttl: float) -> None:
    """Drop stale (or lease-expired session) tenants from ``hold`` in place."""
    now = time.time()
    for tenant, meta in list(hold.sessions.items()):
        if meta.get("expires_at", 0.0) <= now and tenant in hold.tenants:
            log.info(
                "Session tenant %s on %s reached its absolute lease cap; releasing",
                tenant, hold.codespace,
            )
            hold.tenants.pop(tenant, None)
    live = hold.live_tenants(ttl)
    if len(live) != len(hold.tenants):
        for tenant in list(hold.tenants):
            if tenant not in live:
                log.info(
                    "Reclaiming stale connection tenant %s on %s",
                    tenant, hold.codespace,
                )
        hold.tenants = live
    hold.sessions = {t: m for t, m in hold.sessions.items() if t in hold.tenants}
    if not hold.sessions:
        # The daemon forward exists only for session tenants.
        clear_session_forwards(hold)


def _prune(holds: dict[str, OwnerHold], ttl: float) -> dict[str, OwnerHold]:
    """Prune stale tenants, then drop holds with no reason to persist."""
    owner_session_records.migrate_pending_deliveries(holds, OWNER_FILE)
    live: dict[str, OwnerHold] = {}
    for codespace, hold in holds.items():
        _prune_hold(hold, ttl)
        if hold.should_hold(ttl):
            live[codespace] = hold
        else:
            log.info("Releasing connection hold on %s (no tenants, not pinned)", codespace)
    return live


def get_hold(codespace: str, ttl: float = DEFAULT_TTL) -> OwnerHold | None:
    """Return the (pruned) hold for ``codespace``, or ``None``."""
    with _owner_lock():
        holds = _prune(_read_holds(), ttl)
        _write_holds(holds)
        return holds.get(codespace)


def list_holds(ttl: float = DEFAULT_TTL, prune: bool = True) -> list[OwnerHold]:
    """Return current holds (optionally pruned).

    When pruning, the cleaned state is written back **unconditionally** -- ``_prune``
    mutates ``OwnerHold`` objects in place (dropping stale tenants), so a value-wise
    dict comparison can't detect that change; writing always keeps the on-disk store
    from retaining stale tenants.
    """
    with _owner_lock():
        holds = _read_holds()
        if prune:
            holds = _prune(holds, ttl)
            _write_holds(holds)
        return list(holds.values())


def should_hold(codespace: str, ttl: float = DEFAULT_TTL) -> bool:
    """Whether the durable connection to ``codespace`` should be kept up."""
    hold = get_hold(codespace, ttl)
    return hold.should_hold(ttl) if hold else False


def hold(
    codespace: str,
    tenant: str,
    *,
    pin: bool = False,
    ttl: float = DEFAULT_TTL,
    daemon_port: int | None = None,
    mux_session: str | None = None,
    mux_endpoint: dict[str, Any] | None = None,
    confirmed: bool = False,
    max_lease: float = DEFAULT_SESSION_MAX_LEASE,
    fresh: bool = False,
    restore: dict[str, Any] | None = None,
    reverse_forwards: dict[int, int] | None = None,
    local_forwards: dict[int, int] | None = None,
) -> OwnerHold:
    """Register (or refresh) ``tenant`` on the connection to ``codespace``.

    Creates the hold if absent. Idempotent per tenant -- re-registering the same
    tenant just refreshes its heartbeat and preserves ``created_at``. ``pin=True``
    marks the credential relay as pinned (the Owner's always-on service); pin is
    sticky and only cleared by :func:`release` with ``unpin=True``.

    ``mux_session`` makes this a **session tenant**: the Owner renews it on its
    own while that mux session exists, up to an absolute ``max_lease`` counted
    from the tenant's first hold (a re-hold never extends it). A session tenant
    is *unconfirmed* until its launcher re-holds it with ``confirmed=True`` once
    the session is up: until then a probe that cannot see the mux session never
    releases it -- only the TTL does. ``daemon_port`` asks for the host bridge
    daemon reverse forward. ``mux_endpoint`` pins an optional portable native
    attempt; a pending endpoint may gain native proof, never another identity.
    ``fresh=True`` starts a new launch
    generation (unconfirmed, new lease), so nothing -- neither an older
    session's confirmation nor an in-flight probe of it -- can release the new
    launch; ``restore`` puts back a session entry exactly as it was before a
    failed relaunch (its ``assigned_local_forwards`` key, too). ``reverse_forwards`` / ``local_forwards`` replace the
    hold's extra forwards of that direction.
    """
    if not codespace:
        raise RuntimeError("hold requires a CodeSpace name")
    if not tenant:
        raise RuntimeError("hold requires a tenant id")
    endpoint = owner_session_records.selected_endpoint(mux_session, mux_endpoint, confirmed)
    now = time.time()
    with _owner_lock():
        holds = _prune(_read_holds(), ttl)
        existing = holds.get(codespace)
        if existing is None:
            existing = OwnerHold(
                codespace=codespace,
                host=_this_host(),
                created_at=now,
                heartbeat_at=now,
            )
            holds[codespace] = existing
        existing.tenants[tenant] = now
        existing.heartbeat_at = now
        if pin:
            existing.pinned = True
        if mux_session:
            current = existing.sessions.get(tenant) or {}
            if fresh and "mux_endpoint" in current:
                raise ValueError("A retained portable mux attempt must be settled before a fresh launch")
            if fresh and owner_session_records._read_pending(codespace, OWNER_FILE).get(tenant):
                raise RuntimeError("A pending owned delivery must be reconciled before starting another launch")
            existing.sessions[tenant] = owner_session_records.session_record(
                current, mux_session=mux_session, mux_endpoint=mux_endpoint, endpoint=endpoint,
                confirmed=confirmed, fresh=fresh, restore=restore, now=now, max_lease=max_lease,
            )
        port = _sanitize_port(daemon_port)
        if port is not None:
            existing.daemon_port = port
        from .owner_local_forwards import reuse_assigned_local_forwards
        local_forwards = reuse_assigned_local_forwards(existing, local_forwards)
        set_hold_forwards(existing, reverse_forwards, local_forwards, (restore or {}).get("assigned_local_forwards"))
        _write_holds(holds)
        return existing


def record_pending_delivery(codespace: str, tenant: str, pending: dict[str, Any] | None) -> None:
    """Journal the owned send independently of its expiring connection tenant."""
    owner_session_records.record_pending_delivery(
        codespace, tenant, pending, owner_file=OWNER_FILE,
        lock=_owner_lock, read_holds=_read_holds, write_holds=_write_holds,
    )


def get_pending_delivery(codespace: str, tenant: str) -> dict[str, Any] | None:
    getter: Callable[..., Any] = owner_session_records.get_pending_delivery
    return cast(
        "dict[str, Any] | None",
        getter(
            codespace, tenant, owner_file=OWNER_FILE,
            lock=_owner_lock, read_holds=_read_holds, write_holds=_write_holds,
        ),
    )


def heartbeat(
    codespace: str, tenant: str, ttl: float = DEFAULT_TTL,
    *, generation: str | None = None,
) -> OwnerHold | None:
    """Refresh ``tenant``'s heartbeat. Returns the hold, or ``None`` if absent.

    Unlike :func:`hold`, does not create missing holds or tenants. A reclaimed
    tenant returns the hold if it still exists for other reasons, else ``None``.
    A supplied generation atomically fences renewal against replacement.
    """
    now = time.time()
    with _owner_lock():
        holds = _prune(_read_holds(), ttl)
        existing = holds.get(codespace)
        if existing is None:
            return None
        if generation is not None and (existing.sessions.get(tenant) or {}).get("generation") != generation:
            return existing
        if tenant in existing.tenants:
            existing.tenants[tenant] = now
            existing.heartbeat_at = now
            _write_holds(holds)
        return existing


def release(
    codespace: str,
    tenant: str | None = None,
    *,
    unpin: bool = False,
    ttl: float = DEFAULT_TTL,
    generation: str | None = None,
) -> OwnerHold | None:
    """Drop ``tenant`` (and/or unpin) from the hold on ``codespace``.

    With ``generation``, a session tenant is dropped only if it is still that
    launch generation (compare-and-delete); a newer launch is left alone.

    Returns the updated hold, or ``None`` if the hold no longer has any reason to
    persist (no live tenants and not pinned) and was removed -- the signal a
    later increment uses to tear the connection down. Releasing an unknown
    tenant / codespace is a no-op.
    """
    with _owner_lock():
        holds = _prune(_read_holds(), ttl)
        existing = holds.get(codespace)
        if existing is None:
            return None
        if (
            generation is not None
            and (tenant is None or (existing.sessions.get(tenant) or {}).get("generation") != generation)
        ):
            return existing
        if tenant is not None:
            existing.tenants.pop(tenant, None)
            existing.sessions.pop(tenant, None)
            if not existing.sessions:
                clear_session_forwards(existing)
        if unpin:
            existing.pinned = False
        existing.heartbeat_at = time.time()
        if existing.should_hold(ttl):
            _write_holds(holds)
            return existing
        del holds[codespace]
        _write_holds(holds)
        return None


# ---------------------------------------------------------------------------
# Liveness beacon (tenant-defer prerequisite, dotfiles#1345)
# ---------------------------------------------------------------------------
#
# The registry above records *intent* (which CodeSpaces should be held). The
# beacon below records that a Connection Owner daemon is actually **running** and
# reconciling on this machine. A tenant (a one-off ``agent-codespaces ssh``, an
# agent-bridge dispatch) may only defer its relay to the Owner when the Owner is
# live -- otherwise it would skip standing up its own relay and be left with no
# credential auth. The daemon refreshes the beacon every reconcile cycle and
# removes it on clean shutdown; a crashed daemon leaves a beacon that ages out
# within a few intervals, so :func:`is_owner_live` fails safe (the tenant falls
# back to owning its own relay). Nothing consumes this yet -- it is additive; the
# consumer rewire (making ssh/dispatch defer) is the next increment.

LIVE_FILE = RUNTIME_DIR / "connection-owner.live.json"

_PROCESS_STARTED_AT = time.time()
_PROCESS_SELECTION = capture_owner_runtime(RUNTIME_DIR)


def _write_liveness(
    interval: float,
    active: Iterable[str] | None = None,
    bridge_forwards: Iterable[str] | None = None,
    *,
    active_relay_ports: dict[str, int] | None = None,
    state: str = "active",
) -> None:
    """Refresh the daemon liveness beacon (best-effort; never raises).

    ``active`` names CodeSpaces with live relay channels; ``bridge_forwards``
    names CodeSpaces with live host-bridge-daemon forwards.
    """
    try:
        ensure_runtime_dir()
        payload = {
            "pid": os.getpid(),
            "version": _PROCESS_VERSION,
            "host": _this_host(),
            "process_started_at": _PROCESS_STARTED_AT,
            "process_identity": owner_process_identity(os.getpid()),
            "heartbeat_at": time.time(),
            "interval": float(interval),
            "active": sorted(active or ()) if state == "active" else [],
            "active_relay_ports": _sanitize_relay_ports(active_relay_ports) if state == "active" else {},
            "bridge_forwards": sorted(bridge_forwards or ()) if state == "active" else [],
            "heals": ["bridge-serving", "single-owner"],  # what this Owner repairs itself
            "owner_control_version": 1,
            "runtime_identity": _PROCESS_SELECTION.identity if _PROCESS_SELECTION else "",
            "state": state,
            "work_lease_version": 1,
            "portable_mux_version": 1,
        }
        tmp = LIVE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, LIVE_FILE)
    except Exception as exc:  # a beacon write must never crash the daemon
        log.debug("Connection Owner liveness beacon write failed: %s", exc)


def _clear_liveness() -> None:
    """Remove this daemon's own liveness beacon (never another Owner's; never raises)."""
    try:
        with _owner_lock():
            if (current := read_liveness()) is not None and current.pid == os.getpid():
                LIVE_FILE.unlink(missing_ok=True)
    except Exception as exc:
        log.debug("Connection Owner liveness beacon clear failed: %s", exc)


def read_liveness() -> OwnerLiveness | None:
    """Read the liveness beacon, or ``None`` if absent / malformed."""
    try:
        raw = json.loads(LIVE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    active_raw = raw.get("active")
    if not isinstance(active_raw, list):
        active_raw = []
    relay_ports = _sanitize_relay_ports(raw.get("active_relay_ports"))
    bridge_raw = raw.get("bridge_forwards")
    if not isinstance(bridge_raw, list):
        bridge_raw = []
    try:
        return OwnerLiveness(
            pid=int(raw.get("pid", 0)),
            host=str(raw.get("host", "")),
            heartbeat_at=float(raw.get("heartbeat_at", 0.0)),
            interval=float(raw.get("interval", 0.0)),
            process_started_at=float(raw.get("process_started_at", 0.0)),
            process_identity=beacon_identity(raw),
            active=tuple(str(cs) for cs in active_raw if isinstance(cs, str)),
            active_relay_ports=relay_ports,
            bridge_forwards=tuple(str(cs) for cs in bridge_raw if isinstance(cs, str)),
            version=raw["version"] if isinstance(raw.get("version"), str) else "",
            owner_control_version=(
                raw["owner_control_version"] if type(raw.get("owner_control_version")) is int else 0
            ),
            runtime_identity=(
                raw["runtime_identity"] if isinstance(raw.get("runtime_identity"), str) else ""
            ),
            state=(
                raw.get("state", "active") if raw.get("state", "active") in ("active", "passive")
                else "unknown"
            ),
            work_lease_version=(
                raw["work_lease_version"] if type(raw.get("work_lease_version")) is int else 0
            ),
            portable_mux_version=(
                raw["portable_mux_version"] if type(raw.get("portable_mux_version")) is int else 0
            ),
        )
    except (TypeError, ValueError):
        return None


def _pid_alive(pid: int) -> bool | None:
    """Best-effort: is ``pid`` a live process? ``None`` when undeterminable.

    POSIX uses ``os.kill(pid, 0)``; on Windows that would KILL the pid, so we
    never probe there (heartbeat freshness plus the beacon's birth identity
    decide instead).
    """
    if pid <= 0:
        return False
    if platform.system() == "Windows":
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return None


def _live_snapshot(now: float | None = None) -> OwnerLiveness | None:
    """Read the beacon **once** and return it iff the Owner is live.

    Live = the beacon is fresh AND its pid is not provably dead. Reading once
    keeps every liveness answer (``is_owner_live``, the active set) consistent
    with a single snapshot and avoids double filesystem IO.
    """
    live = read_liveness()
    if live is None:
        return None
    if not live.is_fresh(now):
        return None
    if _pid_alive(live.pid) is False or not owner_identity_matches(live, _this_host()):
        return None
    return live


def is_owner_live(now: float | None = None) -> bool:
    """True if a Connection Owner daemon is running + reconciling on this machine.

    Fails safe: a missing / stale beacon, or a beacon whose pid is provably dead,
    reads as **not live** so a tenant falls back to owning its own relay.
    """
    return _live_snapshot(now) is not None


def verified_owner_beacon(live: OwnerLiveness | None) -> bool:
    """Authenticate process readiness, not merely a selected slot's installation."""
    if (live is None or live.pid <= 0 or live.host != _this_host()
            or not live.process_identity or live.state not in ("active", "passive")):
        return False
    try:
        from agent_procutil._daemon_instance_store import _plain

        info = _plain(LIVE_FILE)
        return bool(info.st_nlink == 1 and (os.name == "nt" or not info.st_mode & 0o022)
                    and live.is_fresh() and owner_process_identity(live.pid) == live.process_identity)
    except (OSError, ValueError):
        return False


def selected_successor_ready(live: OwnerLiveness | None) -> bool:
    """Selection inequality permits retirement only after the incoming process is ready."""
    return bool(
        _PROCESS_SELECTION and live and live.pid != os.getpid() and verified_owner_beacon(live)
        and (selected := _PROCESS_SELECTION.selected_identity())
        and selected != _PROCESS_SELECTION.identity and live.runtime_identity == selected
    )


def owner_active_codespaces(now: float | None = None) -> set[str]:
    """CodeSpaces the live Owner currently has a relay channel for.

    Empty when the Owner is not live (a stale/absent beacon's ``active`` list is
    meaningless), so callers fail safe. Reads the beacon once.
    """
    live = _live_snapshot(now)
    return set(live.active) if live and live.state == "active" else set()


def owner_serves_relay(codespace: str, now: float | None = None) -> bool:
    """True iff a live Owner is currently serving ``codespace``'s relay.

    This is the gate a tenant checks before deferring: only when the Owner is
    live **and** already owns this CodeSpace's relay may the tenant skip standing
    up its own ``-R``.
    """
    return bool(codespace) and codespace in owner_active_codespaces(now)


def owner_relay_port(codespace: str, now: float | None = None) -> int | None:
    """Remote listen port the live Owner is serving for ``codespace``, or ``None``."""
    if not codespace:
        return None
    live = _live_snapshot(now)
    if not live or live.state != "active":
        return None
    port = live.active_relay_ports.get(codespace)
    return port if isinstance(port, int) and 1 <= port <= 65535 else None


def claim_owner_singleton(interval: float) -> bool:
    """Atomically become the machine's only Connection Owner daemon.

    Concurrent starts of the same installed identity share one beacon winner.
    A selected different identity may publish passive readiness immediately;
    its separate native work lease, not beacon metadata, admits channel work.
    Unattributed legacy/source callers retain the original discovery singleton.
    """
    with _owner_lock():
        if _PROCESS_SELECTION and _PROCESS_SELECTION.superseded():
            return False
        live = _live_snapshot()
        if live is not None and live.pid != os.getpid():
            if not _PROCESS_SELECTION or live.runtime_identity == _PROCESS_SELECTION.identity:
                return False
        from .owner_identity import retain_legacy_exclusion

        retain_legacy_exclusion(read_liveness())
        _write_liveness(interval, state="passive")
        return True


def should_defer_to_owner(
    config: Any, *, no_relay: bool = False, env: Any | None = None
) -> bool:
    """Whether a one-off tenant should defer its credential relay to the Owner.

    True only when the relay is wanted (not ``no_relay``), the operator has not
    set the ``AGENT_CODESPACES_NO_OWNER_DEFER`` escape hatch, and
    ``connection_owner.enabled`` is on. The Owner does not need to already be
    running: this spins it up on-demand (:func:`ensure_owner_running`) when it
    is not yet live, since the daemon is deliberately not assumed to be a
    permanently-resident background service. Only when the feature is disabled,
    or spin-up genuinely fails, does this return False -- the tenant then keeps
    owning its own relay and behavior is unchanged from before this feature
    existed.
    """
    if no_relay:
        return False
    env = os.environ if env is None else env
    if env.get("AGENT_CODESPACES_NO_OWNER_DEFER"):
        return False
    co = getattr(config, "connection_owner", None)
    if not (co and getattr(co, "enabled", False)):
        return False
    return ensure_owner_running(config)


async def await_owner_relay(
    codespace: str, *, timeout: float = 30.0, poll: float = 0.5
) -> bool:
    """Wait up to ``timeout`` s for the live Owner to serve ``codespace``'s relay.

    Returns True as soon as the Owner reports a live relay for it, else False on
    timeout. A tenant that has placed a hold calls this so git-dependent
    provisioning does not run before the Owner's relay is actually up.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if owner_serves_relay(codespace):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll)


# The reconciler realizes registry intent using injected, unstarted relay channels.


class RelayChannel(Protocol):
    """The subset of ``ssh_manager.SupervisedRelayForward`` the Owner drives.

    ``start`` establishes the reverse-forward and starts the self-healing
    monitor; ``stop`` tears it down (idempotent); ``is_alive`` (a **property**,
    matching ``SupervisedRelayForward``) reports whether the underlying
    ``ssh -N -R`` process is currently running.
    """

    @property
    def is_alive(self) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


# Build a (not-yet-started) relay channel for a CodeSpace by name.
RelayFactory = Callable[[str], RelayChannel]


class ConnectionOwner:
    """Reconciles live credential-relay channels against the registry.

    One :class:`ConnectionOwner` per machine owns the set of relay channels. It
    is the single owner of each CodeSpace's relay (so the ``-R`` bind is
    single-owner by construction, dotfiles#561); agent-bridge dispatch and one-off
    ``agent-codespaces ssh`` are non-owning tenants that only ``hold``/``release``
    in the registry.

    With ``sessions`` (a :class:`~agent_codespaces.session_forwards.SessionForwards`)
    it also keeps each hold's host-bridge-daemon forward and renews/releases
    detached-session tenants from its own venue probe (see that module).
    """

    def __init__(
        self,
        factory: RelayFactory,
        *,
        ttl: float = DEFAULT_TTL,
        sessions: SessionForwards | None = None,
    ) -> None:
        self._factory = factory
        self._ttl = ttl
        self._channels: dict[str, RelayChannel] = {}
        self._sessions = sessions
        self._shutdown_task: asyncio.Task[None] | None = None

    def idle_limit(self, idle: float) -> float:
        """How long it stays up with no hold: longer while a transcript push is owed."""
        return max(idle, self._sessions.owed_grace()) if self._sessions is not None else idle

    def active_codespaces(self) -> set[str]:
        """CodeSpaces with a currently-live relay channel under this Owner."""
        return {cs for cs, channel in self._channels.items() if channel.is_alive}

    def active_relay_ports(self) -> dict[str, int]:
        """CodeSpace -> remote listen port for each currently-live relay channel."""
        return _active_relay_ports_of(self._channels)

    def active_daemon_forwards(self) -> dict[str, int]:
        """CodeSpace -> listen port of each currently-live daemon forward."""
        return self._sessions.active() if self._sessions else {}

    async def ensure(self, codespace: str) -> bool:
        """Ensure a started relay channel for ``codespace`` iff it is held.

        Returns ``True`` when a channel is present (already running or freshly
        started), ``False`` when the CodeSpace is not held (any existing channel
        is stopped and dropped). If starting the channel fails, the half-created
        channel is dropped (so the next reconcile builds a fresh one) and the
        error propagates to the caller.
        """
        if not should_hold(codespace, self._ttl):
            await self.drop(codespace)
            return False
        channel = self._channels.get(codespace)
        if channel is None:
            from .owner_beacon import build_owner_channel

            channel = await build_owner_channel(
                self._factory, codespace, retain=lambda ch: self._channels.__setitem__(codespace, ch),
            )
        if channel.is_alive and _channel_host_port_drifted(channel):
            from .owner_beacon import stop_owner_channel

            log.info(
                "Connection Owner: host relay port changed for %s; re-establishing forward",
                codespace,
            )
            await stop_owner_channel(channel)
        if not channel.is_alive:
            try:
                await channel.start()
            except BaseException:
                from .owner_beacon import stop_owner_channel

                await stop_owner_channel(channel)
                self._channels.pop(codespace, None)
                raise
        return True

    async def drop(self, codespace: str) -> None:
        """Stop and forget the relay channel for ``codespace`` (idempotent)."""
        from .owner_beacon import stop_owner_channel

        channel = self._channels.get(codespace)
        if channel is not None:
            await stop_owner_channel(channel)
            self._channels.pop(codespace, None)

    async def reconcile(self) -> None:
        """Bring live channels in line with the registry: start held, stop unheld.

        Resilient per CodeSpace: a channel that fails to start is logged and
        dropped (retried next cycle) without aborting reconciliation of the rest.
        Session tenants are probed first so a released tenant's forwards are
        torn down in the same cycle.
        """
        if self._sessions is not None:
            await self._sessions.probe(list_holds(self._ttl))
        holds = {h.codespace: h for h in list_holds(self._ttl)}
        holds = await self._sessions.usable(holds, self) if self._sessions is not None else holds
        held = set(holds)
        for codespace in list(self._channels):
            if codespace not in held:
                await self.drop(codespace)
        for codespace in held:
            try:
                await self.ensure(codespace)
            except Exception as exc:  # one bad CS must not stall the rest
                log.warning(
                    "Connection Owner: failed to ensure relay for %s: %s",
                    codespace, exc,
                )
        if self._sessions is not None:
            await self._sessions.reconcile(holds)

    async def shutdown(self) -> None:
        """Stop all relay and daemon channels (daemon shutdown). Registry untouched."""
        from .owner_beacon import settle_owner_task

        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown())
        cancelled = await settle_owner_task(self._shutdown_task)
        self._shutdown_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _shutdown(self) -> None:
        errors: list[Exception] = []
        for codespace in list(self._channels):
            try:
                await self.drop(codespace)
            except Exception as exc:
                errors.append(exc)
        if self._sessions is not None:
            try:
                await self._sessions.shutdown()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]


# Real transport factory + admitted daemon runner.


def make_supervised_relay_factory(
    config: Any,
    *,
    gh_env: dict[str, str] | None = None,
    relay_cls: type[Any] | None = None,
    config_source_cls: type[Any] | None = None,
    port_resolver: Callable[[Any], int] | None = None,
) -> RelayFactory:
    """Build a :data:`RelayFactory` backed by ``ssh_manager.SupervisedRelayForward``.

    Per CodeSpace the factory resolves the CodeSpace SSH config
    (``CodespaceConfigSource`` -> ``gh codespace ssh --config``) and the host
    relay port (``relay_launch.effective_relay_port``) and constructs an
    **unstarted** ``SupervisedRelayForward`` -- mirroring the per-dispatch relay
    setup in ``__main__._start_supervised_relay``, but owned by the persistent
    Connection Owner rather than a single dispatch. The ``host_port_resolver``
    lets the ``-R`` target follow a relay that rebinds a new host port after a
    daemon restart (dotfiles#855). The transport / config-source classes and the
    port resolver are injectable so this is unit-testable without a real
    CodeSpace or an SSH subprocess.
    """
    if relay_cls is None:
        from ssh_manager import SupervisedRelayForward

        relay_cls = SupervisedRelayForward
    if config_source_cls is None:
        from ssh_manager.codespace_source import CodespaceConfigSource

        config_source_cls = CodespaceConfigSource
    if port_resolver is None:
        from .relay_launch import effective_relay_port

        port_resolver = effective_relay_port

    def factory(codespace: str) -> RelayChannel:
        ssh_config = config_source_cls(codespace, gh_env=gh_env).get_ssh_config()
        relay_port = port_resolver(config)
        return cast(
            RelayChannel,
            relay_cls(
                ssh_config,
                relay_port,
                host_port_resolver=lambda: port_resolver(config),
            ),
        )

    return factory


def _bridge_forwards_of(owner: Any) -> dict[str, int]:
    """The Owner's live bridge forwards (an Owner without session support has none)."""
    method = getattr(owner, "active_daemon_forwards", None)
    return method() if callable(method) else {}


@daemon_entrypoint(
    "agent-codespaces-owner", source=__file__, purpose="production",
    runtime_root=lambda owner, **kwargs: Path(os.path.abspath(RUNTIME_DIR)),
)
async def run_owner_daemon(
    owner: ConnectionOwner,
    *,
    interval: float = 15.0,
    stop_event: asyncio.Event | None = None,
    idle_shutdown_after: float | None = None,
) -> None:
    """Run the Connection Owner reconcile loop until ``stop_event`` is set.

    Reconciles immediately, then every ``interval`` seconds, so the set of live
    relay channels tracks the registry (a tenant hold/release is reflected within
    one interval). A failed reconcile cycle is logged and the loop continues (a
    transient error must not kill the daemon). On exit -- normal stop or an
    unexpected error -- all channels are stopped (registry intent is untouched).

    Deliberately **not** meant to run forever unconditionally: when
    ``idle_shutdown_after`` is set (the default), the loop exits cleanly on its
    own once the hold registry has been completely empty (no pinned CodeSpace,
    no live tenant -- nothing bridge-controlled or direct-driven currently needs
    it) for that many seconds, rather than being forced to remain resident
    indefinitely. A tenant that needs it again later starts it back up
    on-demand (:func:`ensure_owner_running`). ``None`` disables idle shutdown.

    A selected incoming build starts passively alongside an incumbent, then
    acquires the shared work lease before admitting any channel mutations.
    Selection changes end new work admission; verified incoming readiness
    then permits incumbent cleanup and self-retirement. Its lease stays held
    through native cleanup. Same-build contenders do not duplicate it.
    """
    from .owner_beacon import run_owner_loop

    await run_owner_loop(
        owner, interval=interval, stop_event=stop_event,
        idle_shutdown_after=idle_shutdown_after,
    )


def ensure_owner_running(
    config: Any, *, spawn_timeout: float = DEFAULT_OWNER_STARTUP_TIMEOUT, poll: float = 0.2
) -> bool:
    """Best-effort on-demand start of the Connection Owner daemon.

    Returns ``True`` once this installed identity is live (possibly passive) --
    already running, or freshly
    spawned (detached, surviving this caller's own exit) and observed to become
    live within ``spawn_timeout`` (30 seconds by default, including cold imports
    and configuration loading). Returns ``False`` on spawn failure, child exit
    before readiness, or timeout. Callers retain their existing refusal or
    direct-relay fallback rather than treating a spawned process as ready. This is the
    on-demand half of "spins up when needed, exits when idle" -- the daemon is
    never assumed to already be running as a permanent background service.
    """
    def selected_is_live() -> bool:
        if _PROCESS_SELECTION is None:
            return is_owner_live()
        live = _live_snapshot()
        return bool(live and live.runtime_identity == _PROCESS_SELECTION.identity)

    if selected_is_live():
        return True
    try:
        child, stdio_log = spawn_owner_process(
            RUNTIME_DIR, source=__file__, installed=_PROCESS_SELECTION is not None,
        )
    except Exception as exc:
        log.warning("Connection Owner on-demand spin-up failed: %s", exc)
        return False
    return wait_for_owner_startup(
        child, selected_is_live, timeout=spawn_timeout, poll=poll,
        log_path=stdio_log,
    )
