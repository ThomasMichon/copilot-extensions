"""Zero-agent federated Hub ASGI application and server runner."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint  # type: ignore[import-untyped]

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
    from .federation_hub_bridges_route import bridges_router
    from .federation_hub_ingress import ingress_router
    from .federation_hub_reflection import FederationHubReflectionBroker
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
    reflection = FederationHubReflectionBroker(store)
    store.set_reflection_broker(reflection)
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
            reflection.shutdown()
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
    app.state.hub_reflection = reflection
    app.state.shutting_down = False
    app.include_router(ingress_router)
    app.include_router(hub_router)
    app.include_router(bridges_router)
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
    import os
    import sys

    from .federation_config import FederationHubConfig

    gateway_config_path = getattr(args, "gateway_config", None)
    if gateway_config_path is not None:
        if (
            args.caller_token is not None
            or args.spoke_token is not None
            or args.allow_insecure_no_auth
            or getattr(args, "credentials_stdin", False)
            or getattr(args, "reflection_allow_all_spokes", False)
            or any(
                name in os.environ
                for name in (
                    "AGENT_BRIDGE_HUB_CALLER_TOKEN",
                    "AGENT_BRIDGE_HUB_SPOKE_TOKEN",
                    "AGENT_BRIDGE_HUB_SPOKE_TOKENS",
                )
            )
        ):
            raise SystemExit(
                "Hub --gateway-config cannot be combined with token, stdin, or insecure flags"
            )
        from .federation_hub_gateway import BridgeHubGatewayConfig, run_hub_gateway_server

        try:
            gw_cfg = BridgeHubGatewayConfig.load(gateway_config_path)
        except ValueError as exc:
            raise SystemExit(f"Hub gateway config refused: {exc}") from None
        run_hub_gateway_server(gw_cfg)
        return

    overrides: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "hub_id": args.hub_id,
        "caller_token": args.caller_token,
        "spoke_token": args.spoke_token,
        "heartbeat_timeout_s": args.heartbeat_timeout,
        "disconnect_evict_s": args.disconnect_evict,
    }
    if getattr(args, "reflection_spokes", None):
        overrides["reflection_spokes"] = list(args.reflection_spokes)
    if getattr(args, "reflection_allow_all_spokes", False):
        overrides["reflection_allow_all_spokes"] = True
    if args.allow_insecure_no_auth:
        overrides["allow_insecure_no_auth"] = True
    if getattr(args, "credentials_stdin", False):
        from .federation_hub_credentials import read_hub_credentials

        if (
            args.caller_token is not None
            or args.spoke_token is not None
            or args.allow_insecure_no_auth
            or any(
                name in os.environ
                for name in (
                    "AGENT_BRIDGE_HUB_CALLER_TOKEN",
                    "AGENT_BRIDGE_HUB_SPOKE_TOKEN",
                    "AGENT_BRIDGE_HUB_SPOKE_TOKENS",
                )
            )
        ):
            raise SystemExit("Hub credential stdin cannot be combined with legacy authentication")
        try:
            overrides.update(read_hub_credentials(sys.stdin.buffer))
            cfg = FederationHubConfig.from_env(overrides=overrides)
            cfg.validate_auth_ready()
        except ValueError:
            raise SystemExit("Hub credential stdin admission refused") from None
    else:
        cfg = FederationHubConfig.from_env(overrides=overrides)
    run_hub_server(cfg, log_level=args.log_level)


def register_hub_command(sub: argparse._SubParsersAction[Any]) -> None:
    """Retain the original parser import path."""
    from .federation_hub_cli import register_hub_command as register

    register(sub)
