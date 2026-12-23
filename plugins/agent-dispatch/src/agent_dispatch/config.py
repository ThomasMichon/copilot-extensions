"""Runtime configuration for the agent-dispatch coordinator and CLI.

All values come from the environment so the same code runs loopback-only on a
lone dev box or against a designated coordinator host on a shared network:

- ``AGENT_DISPATCH_HOST`` / ``AGENT_DISPATCH_PORT`` -- where the coordinator binds.
- ``AGENT_DISPATCH_DB`` -- the SQLite queue file (server side).
- ``AGENT_DISPATCH_TOKEN`` -- optional bearer token (server validates, client sends).
- ``AGENT_DISPATCH_CONTROL_TOKEN`` -- separate coordinator control bearer
  required to activate or transition managed producer scopes.
- ``AGENT_DISPATCH_GC_INTERVAL`` -- seconds between automatic **liveness
  garbage-collection** passes (server side; ``0`` disables). A GC pass requeues a
  held task only when its owner worktree is *confirmed gone* -- not on elapsed
  time. ``AGENT_DISPATCH_SWEEP_INTERVAL`` is a **deprecated alias** kept for one
  release (the recovery mechanism moved from lease expiry to liveness).
- ``AGENT_DISPATCH_URL`` -- the coordinator base URL the CLI talks to (defaults to
  ``http://<host>:<port>``); set this to point the CLI at a remote coordinator.
- ``AGENT_DISPATCH_SHARED_URL`` -- the **shared/elected coordinator** endpoint used
  for cross-machine dispatch (multi-machine binding: the always-on hosted-coordinator endpoint).
  A client keeps its **local** loopback coordinator for same-machine work and
  reaches this one only when it opts in (``--shared``), so the single-machine /
  works-with-no-service property is preserved (hybrid topology).
- ``AGENT_DISPATCH_SHARED_TOKEN`` -- bearer token for the shared coordinator
  (independent of the local ``AGENT_DISPATCH_TOKEN``; per-client, as the shared
  endpoint is exposed only through the secured mesh).
- ``AGENT_DISPATCH_SHARED_CONTROL_TOKEN`` -- control bearer for managed producer
  transitions on the shared coordinator.
- ``AGENT_DISPATCH_TASK_AUTHORITY`` -- opt-in ``central`` default for fleet
  clients, or strict ``local`` authority. Explicit authority never fails over
  between independent queues; unset preserves the legacy routing policy.
- ``AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND`` -- preferred on-demand command
  that prints the current producer capability; the raw
  ``AGENT_DISPATCH_PRODUCER_CAPABILITY`` remains a fallback.
- ``AGENT_DISPATCH_TOKEN_CACHE_TTL`` -- seconds a successful ``*_COMMAND``
  credential fetch is reused from process memory (default 300; ``0`` re-runs
  the command on every use). Failures are never cached, and a coordinator
  ``401``/``403`` evicts the credentials the rejected request carried.
- ``AGENT_DISPATCH_NO_AUTOSTART`` -- set to any value to disable the CLI's
  lazy on-demand coordinator start (a client command that finds no live local
  coordinator otherwise starts one detached, then proceeds).
- ``AGENT_DISPATCH_HANDOFF_FALLBACK`` -- **default-off** opt-in for the
  coordinator's handoff-fallback reconciliation (an unclaimed
  ``handoff``-labeled ``proposed``/``queued`` task past
  ``AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE`` triggers exactly one
  ``agent-bridge resume <worktree>`` (then ``send``; if a live interactive
  CLI still holds it, stopping it via ``agent-worktrees restart`` first) launch
  attempt; see
  ``efforts/active/context-handoff-overhaul``). Off by default because this is
  the coordinator autonomously spawning a real Copilot process on a time
  heuristic -- a genuinely safety-relevant action.
- ``AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE`` -- seconds an unclaimed handoff task
  must sit idle before the fallback launch fires (default 1 hour: generous, so
  a stored handoff whose successor is merely mid cold-start, or an operator who
  simply hasn't looked yet, is never preempted).
- ``AGENT_DISPATCH_POOL_PUBLICATION`` -- default-off configured-cohort and
  per-scope metadata maintenance on the existing coordinator/master cadences.
  Projection fences fresh legacy spawning; this does not migrate ordinary
  allocator or worker-prompt consumers.
- ``AGENT_DISPATCH_RELATIONSHIP_ADMISSION`` / ``AGENT_DISPATCH_RELATIONSHIP_AUTHORITY``
  -- explicit trusted ``module:factory`` admission owner and its original
  ``local``/``central`` queue authority, or ``local-ordinary`` with ``local``
  for the native ordinary assembly; absent by default. Configuration does not
  qualify participants or enable pool allocation.
"""

from __future__ import annotations

import math
import os
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from collections.abc import Callable

from .install_paths import install_dir

if TYPE_CHECKING:
    from . import rendezvous
    from .control_authority import ControlAuthority

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9847
DEFAULT_SWEEP_INTERVAL = 60.0

#: Minimum age (seconds) before an UNOWNED proposed/queued task pinned to a
#: no-longer-live target worktree is reaped by the liveness GC (see
#: ``TaskQueue.reap_orphaned_targets``). Generous by default so a freshly-stored
#: handoff whose successor hasn't started is never reaped; ``0`` reaps as soon as
#: the worktree is gone. Env override: ``AGENT_DISPATCH_ORPHAN_GRACE``.
DEFAULT_ORPHAN_GRACE = 86400.0  # 24h

#: Minimum age (seconds) before an unclaimed ``handoff``-labeled task is
#: eligible for the coordinator's fallback launch. Env override:
#: ``AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE``.
DEFAULT_HANDOFF_FALLBACK_GRACE = 3600.0  # 1h

# Discovery: the coordinator advertises its bound endpoint in a rendezvous file
# under this runtime dir; clients resolve it there (env override -> file -> the
# legacy fixed port). Honors overrides so a branded/side-by-side deployment keeps
# its own namespace. See docs/patterns/local-endpoint-discovery.md.
RUN_DIR_ENV = "AGENT_DISPATCH_RUN_DIR"
ROUTING_DIR_ENV = "AGENT_DISPATCH_ROUTING_DIR"
ENDPOINT_ENV = "AGENT_DISPATCH_ENDPOINT"  # marketplace-isolation: allow legacy-compatibility
OVERRIDES_ENV = "AGENT_DISPATCH_OVERRIDES"
# Opt-in: keep a WSL guest a *client* of the Windows host's coordinator (the
# pre-per-environment behavior). Default (unset) means a WSL guest runs and
# resolves its OWN coordinator, coexisting with the Windows one via dynamic ports.
WSL_WINDOWS_CLIENT_ENV = "AGENT_DISPATCH_WSL_WINDOWS_CLIENT"


def wsl_windows_client() -> bool:
    """True when a WSL guest is explicitly opted in to remain a *client* of the
    Windows host's coordinator (via ``AGENT_DISPATCH_WSL_WINDOWS_CLIENT``).

    Per-execution-environment ownership makes each environment run its own
    coordinator: a WSL guest, by default, owns and resolves its **own**
    coordinator (on an OS-assigned dynamic port), coexisting with the Windows
    host's. A box that deliberately wants the old cross-mount client behavior
    sets this opt-in.
    """
    return os.environ.get(WSL_WINDOWS_CLIENT_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def run_dir() -> Path:
    """The runtime dir that holds the rendezvous (endpoint) file."""
    return Path(os.environ.get(RUN_DIR_ENV) or (install_dir() / "run"))


def default_db_path() -> Path:
    """The default queue database path under the active install root."""
    return install_dir() / "tasks.db"


def overrides_path() -> Path:
    """The local, out-of-band operator-override store for supervised units.

    A machine-local JSON file (``~/.agent-dispatch/overrides.json``) mapping a
    supervised unit's **registration id** to an override record. It is deliberately
    *not* under any repo, so a repo re-sync can never quietly undo an override; the
    single supervisor daemon subtracts overridden-off ids from its desired set each
    reconcile, and the ``supervise override`` CLI reads/writes it. Honors
    ``AGENT_DISPATCH_OVERRIDES`` for side-by-side / test deployments (kept beside the
    run dir so a branded namespace carries its overrides too)."""
    return Path(
        os.environ.get(OVERRIDES_ENV)
        or (install_dir() / "overrides.json")
    )


def routing_dir() -> Path:
    """Stable zdd routing-table directory shared by all installed versions.

    The graceful daemon-cutover (docs/patterns/graceful-daemon-cutover.md) flips a
    file-based routing table (``active.json``) here so a version update stands the
    new coordinator up beside the old and moves clients over without a restart.
    It lives at the install root (never a version slot) so it survives every swap.
    Honors ``AGENT_DISPATCH_ROUTING_DIR`` for side-by-side / test deployments
    (mirrors ``run_dir`` / ``overrides_path``), so an isolated or branded namespace
    does not read the real install's routing table.
    """
    return Path(
        os.environ.get(ROUTING_DIR_ENV) or install_dir()
    )


def coordinator_start_lock_path(root: Path | None = None) -> Path:
    """Resolve the coordinator's existing start/cutover lock without acquiring it."""
    return (Path(root) if root is not None else routing_dir()) / "serve-start.lock"


#: Wildcard bind addresses that expose the coordinator on **every** interface
#: (including the LAN). Binding one of these without a bearer token would put the
#: powerful task-control API on the network unauthenticated, so it is guarded
#: (see :func:`requires_token_bind`). A *specific* host-local IP (loopback, a
#: Windows vEthernet(WSL) address, a Docker bridge gateway) is the operator's
#: deliberate choice of a non-LAN interface and is **not** guarded here.
WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})  # noqa: S104 -- guarded, not bound blindly


def requires_token_bind(host: str) -> bool:
    """True if binding ``host`` exposes the API on all interfaces (the LAN), so a
    bearer token must be present before serving."""
    return (host or "").strip() in WILDCARD_BIND_HOSTS


@dataclass(frozen=True)
class Config:
    """Resolved coordinator configuration."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    db_path: str = ""
    token: str | None = None
    #: A raw value, or a :class:`~agent_dispatch.control_authority.ControlAuthority`
    #: that resolves on demand (the serve path never fetches at startup).
    control_token: str | ControlAuthority | None = None
    sweep_interval: float = DEFAULT_SWEEP_INTERVAL
    orphan_grace: float = DEFAULT_ORPHAN_GRACE
    handoff_fallback_enabled: bool = False
    handoff_fallback_grace: float = DEFAULT_HANDOFF_FALLBACK_GRACE
    pool_publication_enabled: bool = False
    relationship_admission: str | None = None
    relationship_authority: str | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_control_token(
    direct_var: str = "AGENT_DISPATCH_CONTROL_TOKEN",
    command_var: str = "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
) -> str | None:
    """Resolve a control-bearer token: a direct env value, else a fetch command.

    Mirrors :func:`shared_token`'s command-indirection pattern for the plain
    (non-shared) control token, so a deployment can fetch it **on demand**
    from an external store (e.g. a credential/vault CLI) via
    ``<command_var>`` instead of persisting the raw secret in the
    environment -- fetch, use, let go (a successful fetch is reused from
    process memory only, for a bounded TTL; see :func:`run_token_command`).

    Deliberately **not** called from :func:`load_config` -- a command fetch
    can shell out (and even prompt interactively), so it must run only where
    the token is actually needed (:func:`client_control_token`), never as a side effect of resolving
    unrelated config (host/port/db) a caller like ``client_url()`` only
    wants for addressing, which would otherwise run the fetch command
    redundantly on every default-path CLI invocation.
    """
    direct = os.environ.get(direct_var)
    if direct:
        return direct
    command = os.environ.get(command_var)
    if command:
        return run_token_command(command)
    return None


def load_config() -> Config:
    """Resolve the coordinator config from the environment.

    ``control_token`` here is the raw env value only (no command fetch) --
    see :func:`resolve_control_token`'s docstring for why. The coordinator's
    serve path wraps it in a
    :class:`~agent_dispatch.control_authority.ControlAuthority`, which fetches
    on demand per request and recovers once the fetch starts succeeding.
    """
    return Config(
        host=os.environ.get("AGENT_DISPATCH_HOST", DEFAULT_HOST),
        port=int(os.environ.get("AGENT_DISPATCH_PORT", str(DEFAULT_PORT))),
        db_path=os.environ.get("AGENT_DISPATCH_DB", str(default_db_path())),
        token=os.environ.get("AGENT_DISPATCH_TOKEN") or None,
        control_token=os.environ.get("AGENT_DISPATCH_CONTROL_TOKEN") or None,
        sweep_interval=float(
            os.environ.get("AGENT_DISPATCH_GC_INTERVAL")
            or os.environ.get("AGENT_DISPATCH_SWEEP_INTERVAL")
            or str(DEFAULT_SWEEP_INTERVAL)
        ),
        orphan_grace=float(
            os.environ.get("AGENT_DISPATCH_ORPHAN_GRACE") or str(DEFAULT_ORPHAN_GRACE)
        ),
        handoff_fallback_enabled=_truthy_env("AGENT_DISPATCH_HANDOFF_FALLBACK"),
        pool_publication_enabled=_truthy_env("AGENT_DISPATCH_POOL_PUBLICATION"),
        relationship_admission=os.environ.get("AGENT_DISPATCH_RELATIONSHIP_ADMISSION"),
        relationship_authority=os.environ.get("AGENT_DISPATCH_RELATIONSHIP_AUTHORITY"),
        handoff_fallback_grace=float(
            os.environ.get("AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE")
            or str(DEFAULT_HANDOFF_FALLBACK_GRACE)
        ),
    )


def _windows_run_dirs() -> list[Path]:
    """Candidate Windows-side agent-dispatch runtime dirs, seen from WSL via ``/mnt/c``.

    A WSL guest has no local coordinator; the Windows host owns it and advertises
    its endpoint under ``%USERPROFILE%\\.agent-dispatch\\run``, visible from WSL at
    ``/mnt/c/Users/<user>/.agent-dispatch/run``. Honors ``AGENT_DISPATCH_WINDOWS_RUN_DIR``;
    else globs the mounted Windows profiles (skipping system profiles), newest
    ``endpoint.json`` first.
    """
    override = os.environ.get("AGENT_DISPATCH_WINDOWS_RUN_DIR")
    if override:
        return [Path(override)]
    mount = os.environ.get("AGENT_DISPATCH_WINDOWS_MOUNT", "/mnt/c")
    users = Path(mount) / "Users"
    skip = {"public", "default", "default user", "all users"}
    candidates: list[tuple[float, Path]] = []
    _legacy = ".agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
    try:
        for profile in users.iterdir():
            if profile.name.lower() in skip:
                continue
            ep = profile / _legacy / "run" / "endpoint.json"
            try:
                mtime = ep.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, ep.parent))
    except OSError:
        return []
    candidates.sort(reverse=True)
    return [d for _, d in candidates]


def _discovered_wsl_port(default_port: int) -> int:
    """The coordinator port a WSL client should use: the ``AGENT_DISPATCH_ENDPOINT``
    override, else the Windows-side rendezvous file, else ``default_port``. The host
    is resolved separately by ``netinfo`` (mirrored -> 127.0.0.1, NAT -> gateway)."""
    from . import rendezvous

    override = os.environ.get(ENDPOINT_ENV)
    if override:
        try:
            ep = rendezvous.Endpoint.parse(override)
            if ep.transport == "tcp":
                return ep.tcp_host_port[1]
        except ValueError:
            pass
    for d in _windows_run_dirs():
        found = rendezvous.read_endpoint(d)
        if found is not None and found.transport == "tcp":
            try:
                return found.tcp_host_port[1]
            except ValueError:
                continue
    return default_port


def _routing_url() -> str | None:
    """The zdd routing-table active coordinator URL, or ``None``.

    The graceful daemon-cutover flips ``active.json`` (routing_dir) so clients
    follow a new coordinator generation without a restart. This is the authority
    on the coordinator *host*; it self-heals a dead ``active`` to ``previous``.
    Defensive: any failure (zdd absent, table missing/corrupt) returns ``None`` so
    resolution falls through to the legacy rendezvous ladder.
    """
    try:
        from zdd.routing import read_active_endpoint

        ep = read_active_endpoint(routing_dir())
    except Exception:
        return None
    return ep.base_url if ep is not None else None


def _discover_local_endpoint() -> rendezvous.Endpoint | None:
    """The coordinator endpoint from the local discovery ladder, or ``None``.

    ``AGENT_DISPATCH_ENDPOINT`` override -> the local rendezvous file (this host's
    coordinator). Returns ``None`` when nothing is discovered so the caller uses
    the fixed default.
    """
    from . import rendezvous

    override = os.environ.get(ENDPOINT_ENV)
    try:
        return rendezvous.resolve(run_dir(), override=override, probe=rendezvous.connect_probe)
    except rendezvous.EndpointUnavailable:
        return None


def _url_listening(base_url: str, *, timeout: float = 0.25) -> bool:
    """True if a TCP listener accepts a connection at ``base_url``'s host:port.

    The zdd routing table deliberately returns a **mid-startup** coordinator's
    endpoint (``read_active_endpoint`` keeps a live-pid/no-listener-yet entry so a
    racing client addresses the NEW generation, not the old). That is correct for
    *addressing* (``client_url``) but not for *liveness*: a client that treats the
    routed endpoint as reachable would connect before the socket is accepting and
    get ``Connection refused``. So liveness must probe the actual socket.
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(base_url)
        host, port = parsed.hostname, parsed.port
    except (ValueError, TypeError):
        return False
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def _health_responsive(base_url: str, *, timeout: float = 3.0, token: str | None = None) -> bool:
    """True if ``base_url``'s ``/health`` endpoint answers within ``timeout``.

    A TCP listener can stay open (still ``accept()``-ing new connections) long
    after the process behind it has wedged -- confirmed live in a real
    incident: a coordinator hung mid-cycle for hours while still holding its
    socket, so every ``_url_listening`` probe kept reporting it as live and the
    CLI's lazy-start never tried to replace it. Liveness must therefore include
    a real bounded HTTP round-trip, not just a socket connect.

    Sends ``token`` if given, else the configured bearer token
    (``client_token()``) -- a token-protected coordinator otherwise answers 401
    here and would be permanently misclassified as dead. An explicit ``token``
    lets a caller that knows its own effective server token (e.g. ``serve()``
    with an explicit ``--token``/``Config.token`` override differing from the
    ambient environment) probe accurately instead of always falling back to
    the environment's token (ThomasMichon/copilot-extensions#3066 follow-up).

    Any HTTP response at all -- including a 401/403 from an *authenticated*
    endpoint rejecting our credentials -- is treated as **live**: a process
    that answers with an auth error is still definitely running and serving
    requests, it's simply protected by a token this caller doesn't hold (e.g.
    a healthy incumbent started with a different token than the one we're
    probing with). Only a genuine connection failure (refused, timed out,
    reset) means dead -- credential mismatch must never be conflated with
    "no coordinator is there" (ThomasMichon/copilot-extensions#3066 follow-up).
    """
    request = urllib.request.Request(f"{base_url.rstrip('/')}/health")
    token = token if token is not None else client_token()
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 -- fixed loopback host from our own routing table
            return bool(200 <= resp.status < 300)
    except urllib.error.HTTPError:
        # Any HTTP status (401/403/...) proves a live process answered --
        # only connection-level failures below mean nothing is there.
        return True
    except (OSError, urllib.error.URLError, ValueError, TimeoutError):
        return False


def _discovered_endpoint_health_responsive(
    endpoint: rendezvous.Endpoint, *, timeout: float = 3.0, token: str | None = None,
) -> bool:
    """True if a discovered ``rendezvous.Endpoint`` answers ``/health``.

    ``_discover_local_endpoint()`` returns a ``rendezvous.Endpoint`` (already
    ``connect_probe``-verified live), not a bare URL string -- only its ``tcp``
    transport maps onto a plain HTTP round trip. A ``unix``/``pipe`` endpoint has
    no such mapping here, so it's treated as live off the existing connect probe
    alone (unchanged pre-existing behavior for those transports) rather than
    guessing at a URL for a socket kind ``_health_responsive`` can't speak to.
    """
    if endpoint.transport != "tcp":
        return True
    host, port = endpoint.tcp_host_port
    # A wildcard/unspecified bind (``0.0.0.0``/``::``, permitted by
    # ``check_bind_safety()`` when a token is configured) isn't a dialable
    # destination -- normalize to the loopback equivalent first, same as
    # ``server._loopback_probe_url()`` does for the routing-table path,
    # else a live wildcard-bound incumbent found only through legacy
    # discovery is misclassified as dead and the new non-passive serve
    # guard starts a duplicate (review follow-up on
    # ThomasMichon/copilot-extensions#3066).
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    elif host in ("::", "[::]"):
        host = "::1"
    # An IPv6 literal such as ``::1`` needs bracketing (``http://[::1]:port``)
    # or ``urllib`` misparses it, with the same dead-misclassification result.
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return _health_responsive(f"http://{host}:{port}", token=token)


class CoordinatorStarting(ConnectionError):
    """An identified incumbent has not yet begun serving requests."""


def primary_responsive(probe: Callable[[], bool]) -> bool:
    try:
        return probe()
    except CoordinatorStarting:
        return False


def _windows_application_discovery() -> bool:
    from .install_paths import uses_application_install_dir

    return os.name == "nt" and uses_application_install_dir(install_dir().resolve()) and not (
        os.environ.get(ENDPOINT_ENV) or os.environ.get("AGENT_DISPATCH_PORT")
    )


def reconcile_route_error(
    root: Path, *, recover_empty: bool = False, source_recovery_table: dict[str, object] | None = None,
) -> str | None:
    if _windows_application_discovery():
        import sys
        from .windows_application_endpoint import OwnerUnresolved, selected_url

        try:
            route = selected_url(
                root, run_dir(), recover_empty=recover_empty, source_recovery_table=source_recovery_table,
            )
        except (OwnerUnresolved, CoordinatorStarting) as error:
            return str(error)
        print(f"agent-dispatch: coordinator reconciliation: {route or 'no live selected application route'}",
              file=sys.stderr, flush=True)
    return None


def has_live_local_coordinator(*, token: str | None = None, client_observation: bool = True) -> bool:
    """True if a local coordinator is discoverable **and** answering its probe.

    Consults the zdd routing table first (authoritative on the host; it self-heals
    a dead ``active`` to ``previous``), then the legacy discovery ladder
    (``AGENT_DISPATCH_ENDPOINT`` -> the rendezvous file, probed for a live
    listener) **only when the routing table has no entry at all**. The CLI's
    lazy-start uses this to decide whether a coordinator is up before a client
    command runs, so it must mean **actually reachable**: the routing table alone
    returns a mid-startup (live-pid, not-yet-listening) endpoint, so the routed
    URL is additionally socket-probed here -- otherwise lazy-start would stop
    waiting the instant a just-spawned coordinator wrote its routing entry and the
    very next client call would race the bind and get ``Connection refused``.

    A listening socket alone is not sufficient: a wedged coordinator can hold its
    socket open indefinitely while never answering a request (see
    ``_health_responsive``), so an actually-reachable endpoint must also answer
    ``/health`` within a bounded timeout before it counts as live.

    When the routing table *does* have an entry, it is authoritative and the
    result must come from it alone -- never fall through to the legacy discovery
    ladder on a routed health-check failure. ``client_url()`` prefers the routed
    URL whenever one exists, so falling back here to a *different*, healthy
    legacy endpoint would report "live" while every real request still goes to
    the wedged routed generation, silently defeating this whole check.

    ``token`` overrides the ambient environment token for the ``/health`` probe
    -- pass a caller-known effective token (e.g. an explicit ``--token``/
    ``Config.token``) when it may differ from ``AGENT_DISPATCH_TOKEN``, else the
    probe against a token-protected incumbent started with a different token
    would 401 and be misclassified as dead (ThomasMichon/copilot-extensions#3066
    follow-up).
    """
    if _windows_application_discovery():
        from .windows_application_endpoint import selected_url

        url = selected_url(routing_dir(), run_dir(), client_observation=client_observation, token=token or client_token())
        if url is None:
            return False
        if not _health_responsive(url, token=token):
            raise CoordinatorStarting(f"{url}: selected coordinator owns the listener but health is unavailable")
        return True
    routed = _routing_url()
    if routed is not None:
        return _url_listening(routed) and _health_responsive(routed, token=token)
    discovered = _discover_local_endpoint()
    return discovered is not None and _discovered_endpoint_health_responsive(
        discovered, token=token,
    )


def client_url(*, local: bool = False, token: str | None = None) -> str:
    """The base URL the CLI should talk to.

    Resolution order:

    1. ``AGENT_DISPATCH_URL`` -- explicit operator override, ignored for strict
       local authority (``local=True``).
    2. On a **WSL guest opted in** to Windows-client mode
       (``AGENT_DISPATCH_WSL_WINDOWS_CLIENT``), resolve the Windows-owned
       coordinator dynamically (probe ``127.0.0.1`` for mirrored, then the
       default gateway for NAT; cached best-effort), taking the **port from the
       rendezvous file** (the Windows-side ``endpoint.json``) when present, else
       the fixed default.
    3. A Windows application requires its verified native owner; other local
       environments retain routing, rendezvous and fixed-port compatibility.
    """
    override = os.environ.get("AGENT_DISPATCH_URL")
    if override and not local:
        return override
    if _windows_application_discovery():
        from .windows_application_endpoint import OwnerUnresolved, selected_url

        url = selected_url(routing_dir(), run_dir(), client_observation=True, token=token or client_token())
        if url is None:
            raise OwnerUnresolved(
                "selected application active.json has no live coordinator; verify the Windows startup registration"
            )
        return url
    cfg = load_config()
    try:
        from .netinfo import is_wsl, resolve_wsl_client_url

        if is_wsl() and wsl_windows_client():
            # Opt-in only: this WSL guest is a client of the Windows-owned
            # coordinator (legacy cross-mount discovery). By default a WSL guest
            # falls through and resolves its OWN local coordinator, exactly like a
            # standalone Linux host or the Windows host itself.
            return resolve_wsl_client_url(_discovered_wsl_port(cfg.port))
        # Standalone Linux, the Windows host, AND (by default) a WSL guest: the
        # zdd routing table is the authority -- a graceful cutover flips it to the
        # new coordinator generation, so clients follow the live port without a
        # restart. Fall back to the rendezvous file (legacy discovery) when no
        # routing table is published yet.
        routed = _routing_url()
        if routed:
            return routed
        ep = _discover_local_endpoint()
        if ep is not None and ep.transport == "tcp":
            host, port = ep.tcp_host_port
            return f"http://{host}:{port}"
    except Exception:
        # Detection/probe/discovery failure must never break the CLI -- fall back
        # to the local default and let the actual request fail loud if unreachable.
        return cfg.url
    return cfg.url


def client_token() -> str | None:
    """The bearer token the CLI should send, if any."""
    return os.environ.get("AGENT_DISPATCH_TOKEN") or None


def client_control_token() -> str | None:
    """The separate control bearer for managed producer transitions and
    evaluator registrations.

    Resolved from ``AGENT_DISPATCH_CONTROL_TOKEN`` when set; otherwise, if
    ``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` is set, by running that command
    (mirrors :func:`shared_token`'s on-demand fetch pattern) so the secret
    need not persist in the client's environment.
    """
    return resolve_control_token()


def failover_machine() -> str | None:
    """The peer machine (its SSH alias) to fail dispatch over to when this
    environment's local coordinator is down (``AGENT_DISPATCH_FAILOVER_MACHINE``).

    This is the **SSH-transport** failover: rather than a hosted HTTP endpoint
    behind a bearer, the client opens an SSH local port-forward to the peer's
    loopback coordinator (authenticated by the machine's own SSH key -- no token)
    and runs the command against it, keeping the caller's local repo/worktree
    context. ``None`` when unset -- the client is then local-only (or uses the
    hosted ``AGENT_DISPATCH_SHARED_URL`` fallback, if configured). Preferred over
    the hosted HTTP fallback when both are set: per-machine identity, no shared
    secret.
    """
    return os.environ.get("AGENT_DISPATCH_FAILOVER_MACHINE") or None


def shared_url() -> str | None:
    """The **shared/elected coordinator** base URL for cross-machine dispatch.

    ``AGENT_DISPATCH_SHARED_URL`` (multi-machine binding: the always-on hosted-coordinator
    endpoint). ``None`` when no shared coordinator is configured -- the client is
    then local-only and a ``--shared`` command errors loudly rather than silently
    falling back to the local queue (which would strand a cross-machine task).
    """
    return os.environ.get("AGENT_DISPATCH_SHARED_URL") or None


def shared_token() -> str | None:
    """The bearer token for the shared coordinator, if any.

    Independent of the local ``AGENT_DISPATCH_TOKEN`` (``AGENT_DISPATCH_SHARED_TOKEN``):
    the two coordinators authenticate separately -- the shared one is exposed only
    through the secured mesh atop its own per-client bearer.

    Resolved from ``AGENT_DISPATCH_SHARED_TOKEN`` when set; otherwise, if
    ``AGENT_DISPATCH_SHARED_TOKEN_COMMAND`` is set, by running that command and
    using its stdout. The command indirection lets a deployment fetch the secret
    **on demand** from an external store (e.g. a credential/vault CLI) so it is
    never persisted in the environment -- fetch, use, let go (a successful fetch
    is reused from process memory only, for at most
    ``AGENT_DISPATCH_TOKEN_CACHE_TTL`` seconds). Returns ``None``
    when neither is set, or when the command fails or yields nothing.
    """
    direct = os.environ.get("AGENT_DISPATCH_SHARED_TOKEN")
    if direct:
        return direct
    command = os.environ.get("AGENT_DISPATCH_SHARED_TOKEN_COMMAND")
    if command:
        return run_token_command(command)
    return None


def shared_control_token() -> str | None:
    """The control bearer for managed transitions on the shared coordinator."""
    direct = os.environ.get("AGENT_DISPATCH_SHARED_CONTROL_TOKEN")
    if direct:
        return direct
    command = os.environ.get("AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND")
    if command:
        return run_token_command(command)
    return None


def producer_capability() -> str | None:
    """Resolve the current managed-producer capability on demand.

    Command indirection is preferred so the capability need not persist in the
    environment. The raw environment value remains a compatibility fallback,
    including when the configured fetch command fails or returns no value.
    """
    command = os.environ.get("AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND")
    if command:
        fetched = run_token_command(command)
        if fetched:
            return fetched
    return os.environ.get("AGENT_DISPATCH_PRODUCER_CAPABILITY") or None


def run_token_command(command: str) -> str | None:
    """Run a token-fetch command and return its stdout (stripped), or ``None``.

    ``command`` is parsed with :func:`shlex.split` and run **without a shell**
    (fixed argv), so it handles quoted arguments (e.g. a vault entry name with
    spaces) without exposing shell metacharacters. Any failure -- unparseable
    command, non-zero exit, timeout, empty output -- degrades to ``None`` so a
    missing/broken fetcher never crashes the CLI; the request then proceeds
    tokenless and fails loudly at the coordinator if a token was required.

    A successful result is reused from process memory for a bounded TTL (see
    :mod:`agent_dispatch.token_cache`) so a long-lived loop does not re-run
    the command on every operation; failures are never cached.
    """
    from .token_cache import cached_fetch

    return cached_fetch(command, lambda: run_token_command_detailed(command)[0])


def run_token_command_detailed(command: str) -> tuple[str | None, str | None]:
    """Like :func:`run_token_command` (always a fresh, uncached run), plus a
    secret-free failure reason.

    Returns ``(token, None)`` on success or ``(None, reason)`` where ``reason``
    names only the failure class (exit code, timeout, empty output) -- never
    the command's output, which may carry token material.
    """
    import shlex
    import subprocess
    from agent_procutil import no_window_kwargs

    try:
        argv = shlex.split(command)
    except ValueError:
        return None, "unparseable command"
    if not argv:
        return None, "empty command"
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed argv (shlex.split), no shell
            argv,
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            timeout=30,
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run ({type(exc).__name__})"
    if proc.returncode != 0:
        return None, f"exited {proc.returncode}"
    raw_stdout: bytes | str | None = proc.stdout
    if isinstance(raw_stdout, bytes):
        try:
            decoded_stdout: str | None = raw_stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None, "invalid UTF-8 output"
    else:
        decoded_stdout = raw_stdout
    return token_from_output(proc.returncode, decoded_stdout)


def token_from_output(returncode: int | None, stdout: str | None) -> tuple[str | None, str | None]:
    """Map a finished fetch command to ``(token, None)`` or ``(None, reason)``."""
    if returncode != 0:
        return None, f"exited {returncode}"
    token = (stdout or "").strip()
    if not token:
        return None, "produced no output"
    return token, None


# -- federation (relay-rendezvous directory + fenced-epoch lease) -------------
#
# Federation lets the operator's coordinators federate across machines over a
# rendezvous directory (the fleet directory served by the shared/hosted
# coordinator). A node opts in by declaring a *role*; the runtime
# (:class:`~agent_dispatch.federation_runner.FederationRunner`) then keeps it
# present in the directory and -- for a lease-eligible role -- drives the
# fenced-epoch coordinator lease. See the ``agent-dispatch-federation`` effort.

#: The federation roles a node may declare. ``coordinator``/``standby`` are
#: **lease-eligible** (they run the fenced lease; which one is *active* is decided
#: by the lease, not this hint); ``peer``/``satellite`` are presence-only.
FEDERATION_ROLES = frozenset({"peer", "coordinator", "standby", "satellite"})

#: Roles that participate in the fenced-epoch coordinator lease.
FEDERATION_LEASE_ROLES = frozenset({"coordinator", "standby"})

DEFAULT_FEDERATION_INTERVAL = 15.0


def federation_role() -> str | None:
    """This node's declared federation role (``AGENT_DISPATCH_FEDERATION_ROLE``),
    or ``None`` when federation is not enabled. An unrecognized value is treated
    as unset so a typo fails closed rather than silently mis-registering."""
    role = (os.environ.get("AGENT_DISPATCH_FEDERATION_ROLE") or "").strip().lower()
    return role if role in FEDERATION_ROLES else None


def federation_enabled() -> bool:
    """Whether this node participates in federation (a valid role is declared)."""
    return federation_role() is not None


def federation_instance() -> str | None:
    """The stable directory id this node registers under.

    ``AGENT_DISPATCH_FEDERATION_INSTANCE`` when set; otherwise the machine id
    resolved from context (``identity.resolve_machine``), falling back to the
    hostname. ``None`` only when nothing can be resolved (the caller must then
    supply one explicitly)."""
    explicit = (os.environ.get("AGENT_DISPATCH_FEDERATION_INSTANCE") or "").strip()
    if explicit:
        return explicit
    try:
        from .identity import resolve_machine

        machine = resolve_machine()
        if machine:
            return machine
    except Exception:
        pass
    import socket

    return socket.gethostname() or None


def federation_interval() -> float:
    """Seconds between federation ticks (``AGENT_DISPATCH_FEDERATION_INTERVAL``).

    A tick must fire comfortably inside both the lease staleness threshold and the
    directory presence TTL; the default is well under both."""
    raw = os.environ.get("AGENT_DISPATCH_FEDERATION_INTERVAL")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_FEDERATION_INTERVAL


#: The rendezvous backends federation can select between. ``gateway`` (default)
#: is the Phase-3 coordinator-hosted backend over ``AGENT_DISPATCH_SHARED_URL``;
#: ``devtunnels`` is the Phase-4 single-user work-environment backend over the
#: Dev Tunnels management service (no stable URL needed).
FEDERATION_BACKENDS = frozenset({"gateway", "devtunnels"})

DEFAULT_FEDERATION_DEVTUNNEL_LABEL = "agent-dispatch-federation"


def federation_backend() -> str:
    """Which rendezvous backend federation drives
    (``AGENT_DISPATCH_FEDERATION_BACKEND``); defaults to ``gateway`` (Phase 3)
    so existing deployments are unaffected. An unrecognized value also falls
    back to ``gateway`` rather than silently no-op'ing federation."""
    raw = (os.environ.get("AGENT_DISPATCH_FEDERATION_BACKEND") or "").strip().lower()
    return raw if raw in FEDERATION_BACKENDS else "gateway"


def federation_devtunnel_label() -> str:
    """The Dev Tunnels label the ``devtunnels`` backend publishes/enumerates
    under (``AGENT_DISPATCH_FEDERATION_DEVTUNNEL_LABEL``)."""
    raw = (os.environ.get("AGENT_DISPATCH_FEDERATION_DEVTUNNEL_LABEL") or "").strip()
    return raw or DEFAULT_FEDERATION_DEVTUNNEL_LABEL


# -- satellite outbound gate --------------------------------------------------
#
# The ``satellite-agent-exposure`` effort's security steer (2026-08-03): a
# satellite is *exposed* only under an explicit, operator-controlled criterion,
# never unconditionally just because a federation role is configured. This gate
# sits strictly in front of the ``role=satellite`` presence loop
# (:class:`~agent_dispatch.federation_runner.FederationRunner`) -- it decides
# *whether* the node registers/heartbeats/pushes its embodiment status at all,
# not merely what it advertises once registered. Default-closed: an operator
# must deliberately open it.

#: Values that open the gate. Anything else (unset, "closed", a typo) closes
#: it -- fails closed, never open, on a misconfiguration.
_SATELLITE_GATE_OPEN_VALUES = frozenset({"open", "1", "true", "yes", "on"})


def satellite_gate_open() -> bool:
    """Whether this node's satellite exposure gate is open
    (``AGENT_DISPATCH_SATELLITE_GATE``). Closed (``False``) by default and on
    any unrecognized value -- opening exposure is something an operator must
    say explicitly, never something a typo or an unset var accidentally does."""
    raw = (os.environ.get("AGENT_DISPATCH_SATELLITE_GATE") or "").strip().lower()
    return raw in _SATELLITE_GATE_OPEN_VALUES


#: Default cap on concurrently self-spawned local worktrees a satellite's
#: work-intake loop will maintain (see the ``satellite-agent-exposure``
#: effort's Phase 3 design). Deliberately small: a satellite is a field
#: machine, not a fleet coordinator, and an unbounded claim loop could
#: otherwise drain the whole queue into local spawns on one drain cycle.
_SATELLITE_MAX_CONCURRENT_DEFAULT = 1


def satellite_max_concurrent() -> int:
    """The concurrency cap for satellite work-intake
    (``AGENT_DISPATCH_SATELLITE_MAX_CONCURRENT``). Degrades to the safe
    default on unset/non-positive/unparseable values -- a misconfiguration
    must never silently raise the cap."""
    raw = os.environ.get("AGENT_DISPATCH_SATELLITE_MAX_CONCURRENT")
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _SATELLITE_MAX_CONCURRENT_DEFAULT


def satellite_project() -> str | None:
    """An explicit override for the ``agent-worktrees`` project a satellite
    embodies claimed work into (``AGENT_DISPATCH_SATELLITE_PROJECT``), or
    ``None`` to derive one **per task** instead
    (:func:`agent_dispatch.satellite_work_intake.SatelliteWorkIntake._resolve_project`
    -- from the task's own repo lane via
    :func:`agent_dispatch.embody.project_for_task`). Set this only when every
    task this satellite pulls belongs to the same project; leave it unset for
    a satellite that pulls affinitied work across more than one. Either way,
    a task-intake spawn never falls back to CWD-based discovery: this loop
    runs from a daemon/service context with no meaningful CWD, and a silent
    CWD fallback there would risk embodying the wrong project rather than
    surfacing the misconfiguration."""
    return os.environ.get("AGENT_DISPATCH_SATELLITE_PROJECT") or None


#: Default bound (seconds) on one satellite work-intake spawn attempt
#: (``agent-worktrees embody``). This loop's spawn call runs synchronously
#: inside the same federation tick that also asserts this node's presence
#: (register/heartbeat) -- an unbounded launch could otherwise hang that
#: tick indefinitely and starve heartbeats behind it. Long enough for a
#: normal embody invocation (process spawn + initial mux/session bring-up,
#: not the task itself, which runs detached) to complete.
_SATELLITE_SPAWN_TIMEOUT_DEFAULT = 30.0


def satellite_spawn_timeout() -> float:
    """The bound (seconds) on one satellite work-intake spawn attempt
    (``AGENT_DISPATCH_SATELLITE_SPAWN_TIMEOUT``). Degrades to the safe
    default on unset/non-positive/non-finite/unparseable values -- a
    misconfiguration (including ``inf``/an overflowing literal, both of
    which satisfy a plain ``value > 0`` check) must never silently make a
    hung launch block heartbeats indefinitely."""
    raw = os.environ.get("AGENT_DISPATCH_SATELLITE_SPAWN_TIMEOUT")
    if raw:
        try:
            value = float(raw)
            if value > 0 and math.isfinite(value):
                return value
        except ValueError:
            pass
    return _SATELLITE_SPAWN_TIMEOUT_DEFAULT


#: Default wall-clock budget (seconds) for one satellite work-intake tick's
#: WHOLE queued-task discovery pagination -- independent of any single
#: request's own HTTP timeout. Several slow-but-responsive round trips
#: could otherwise sum well past the federation directory's presence TTL
#: once a spawn attempt's own bound is added on top.
_SATELLITE_DISCOVERY_TIMEOUT_DEFAULT = 10.0


def satellite_discovery_timeout() -> float:
    """The wall-clock budget (seconds) for one satellite work-intake tick's
    queued-task discovery pagination
    (``AGENT_DISPATCH_SATELLITE_DISCOVERY_TIMEOUT``). Degrades to the safe
    default on unset/non-positive/non-finite/unparseable values, mirroring
    :func:`satellite_spawn_timeout`'s validation."""
    raw = os.environ.get("AGENT_DISPATCH_SATELLITE_DISCOVERY_TIMEOUT")
    if raw:
        try:
            value = float(raw)
            if value > 0 and math.isfinite(value):
                return value
        except ValueError:
            pass
    return _SATELLITE_DISCOVERY_TIMEOUT_DEFAULT
