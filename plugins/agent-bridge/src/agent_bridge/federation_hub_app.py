"""Zero-agent federated Hub ASGI application and server runner."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Callable, Protocol, TypeVar, cast

_CallableT = TypeVar("_CallableT", bound=Callable[..., Any])


class _DaemonDecorator(Protocol):
    def __call__(self, function: _CallableT, /) -> _CallableT: ...


if TYPE_CHECKING:
    from fastapi import FastAPI

    from .federation_config import FederationHubConfig

    daemon_entrypoint = cast(Callable[..., _DaemonDecorator], daemon_entrypoint)

log = logging.getLogger("agent-bridge.hub")


def create_hub_app(config: FederationHubConfig | None = None) -> FastAPI:
    """Create the zero-agent federated Hub FastAPI application.

    Hub mode intentionally instantiates no SessionManager, no local ACP
    children, no SQLite session database, and no SSH carriers. All state is
    sourced from authenticated spoke links and cached in memory.
    """
    from fastapi import FastAPI

    from . import __version__
    from .federation_config import FederationHubConfig
    from .federation_hub_ingress import ingress_router
    from .federation_hub_routes import router as hub_router
    from .federation_hub_rpc import FederationRpcRouter
    from .federation_store import FederationHubStore

    cfg = config if config is not None else FederationHubConfig.from_env()
    cfg.validate_auth_ready()

    store = FederationHubStore(
        hub_id=cfg.hub_id,
        heartbeat_timeout_s=cfg.heartbeat_timeout_s,
        disconnect_evict_s=cfg.disconnect_evict_s,
        max_events_per_session=cfg.max_events_per_session,
        max_fleet_events=cfg.max_fleet_events,
    )
    rpc = FederationRpcRouter(default_timeout_s=cfg.rpc_timeout_s)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.shutting_down = False
        reap_interval = max(0.5, min(5.0, cfg.heartbeat_timeout_s / 3.0))

        async def _reap_loop() -> None:
            while not app.state.shutting_down:
                await asyncio.sleep(reap_interval)
                try:
                    store.reap_liveness()
                except Exception:
                    log.warning("Hub liveness reap tick failed", exc_info=True)

        reap_task = asyncio.create_task(_reap_loop(), name="federation-hub-liveness")
        try:
            yield
        finally:
            app.state.shutting_down = True
            reap_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reap_task
            rpc.shutdown()

    app = FastAPI(
        title="Agent Bridge Federation Hub",
        description="Zero-agent federated state cache and real-time router for agent-bridge",
        version=__version__,
        lifespan=_lifespan,
    )
    app.state.hub_config = cfg
    app.state.hub_store = store
    app.state.hub_rpc = rpc
    app.state.shutting_down = False
    app.include_router(ingress_router)
    app.include_router(hub_router)
    return app


@daemon_entrypoint("agent-bridge-hub", source=__file__, purpose="production")
def run_hub_server(config: FederationHubConfig, *, log_level: str = "info") -> None:
    """Run the federated hub server under uvicorn (pure Python h11 + wsproto)."""
    import uvicorn

    app = create_hub_app(config)
    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        ws="wsproto",
        log_level=log_level,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(uv_config)
    # Expose server.should_exit so active SSE/WS streams terminate BEFORE
    # Uvicorn waits for request draining prior to lifespan teardown.
    app.state.uvicorn_server = server
    server.run()


def _cmd_hub(args: argparse.Namespace) -> None:
    from .federation_config import FederationHubConfig

    overrides: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "hub_id": args.hub_id,
        "caller_token": args.caller_token,
        "spoke_token": args.spoke_token,
        "heartbeat_timeout_s": args.heartbeat_timeout,
        "disconnect_evict_s": args.disconnect_evict,
    }
    if args.allow_insecure_no_auth:
        overrides["allow_insecure_no_auth"] = True
    cfg = FederationHubConfig.from_env(overrides=overrides)
    run_hub_server(cfg, log_level=args.log_level)


def register_hub_command(sub: argparse._SubParsersAction[Any]) -> None:
    """Register the ``agent-bridge hub`` CLI subcommand."""
    hub_p = sub.add_parser(
        "hub",
        help="Run agent-bridge in zero-agent federated hub mode",
    )
    hub_p.add_argument("--host", default=None, help="Bind address (default: 0.0.0.0)")
    hub_p.add_argument("--port", type=int, default=None, help="Listen port (default: 9285)")
    hub_p.add_argument("--hub-id", default=None, help="Logical hub identifier")
    hub_p.add_argument("--caller-token", default=None, help="Caller auth token (or AGENT_BRIDGE_HUB_CALLER_TOKEN)")
    hub_p.add_argument("--spoke-token", default=None, help="Spoke auth token (or AGENT_BRIDGE_HUB_SPOKE_TOKEN)")
    hub_p.add_argument("--heartbeat-timeout", type=float, default=None, help="Spoke stale threshold in seconds")
    hub_p.add_argument("--disconnect-evict", type=float, default=None, help="Disconnected spoke eviction TTL in seconds")
    hub_p.add_argument("--log-level", default="info", help="Uvicorn log level")
    hub_p.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="Disable token authentication (for isolated local test harnesses only)",
    )
    hub_p.set_defaults(func=_cmd_hub)
