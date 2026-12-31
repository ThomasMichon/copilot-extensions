"""Serving lifetime and typed adapters for legacy connection custody."""

from __future__ import annotations

import asyncio
import os
import sys
from argparse import Namespace
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Protocol

from .service_connections import Closable as PipeServer, VaultConnections, settle_owned

if TYPE_CHECKING:
    from .service import VaultService


def prepare_resident(
    args: Namespace, *, handoff_payload: dict[str, Any] | None = None, handoff_consumed: bool = False,
    password_ttl: int | None = None,
) -> VaultService:
    from . import service as api
    from .password_lifetime import configured_password_ttl
    from .service_logging import configure_logging

    configure_logging(api.log, str(api.LOG_FILE), verbose=args.verbose)
    service = api.VaultService()
    service.password_ttl = (
        configured_password_ttl(api.PASSWORD_TTL) if password_ttl is None else password_ttl
    )
    if args.persistent:
        service.ttl_override = 0
        api.log.info("Persistent mode - inactivity timeout disabled")
    service.initialize()
    if args.handoff_stdin:
        from .cutover import apply_handoff_payload, consume_pending_handoff

        payload = handoff_payload if handoff_consumed else consume_pending_handoff(
            environ=os.environ, stdin=sys.stdin,
        )
        warmed = apply_handoff_payload(service, payload)
        api.log.info("Drain-safe cutover: warmed %d vault(s) from predecessor handoff", warmed)
    return service


class UnixServerFactory(Protocol):
    def __call__(
        self, callback: Callable[[asyncio.StreamReader, asyncio.StreamWriter], None], *, path: str,
    ) -> Awaitable[asyncio.Server]: ...


async def unix_server(
    callback: Callable[[asyncio.StreamReader, asyncio.StreamWriter], None], *, path: str,
) -> asyncio.Server:
    start: UnixServerFactory = getattr(asyncio, "start_unix_server")
    return await start(callback, path=path)


async def serve(
    service: VaultService, tcp_port: int | None, servers: list[asyncio.Server],
    pipes: list[PipeServer], connections: VaultConnections,
) -> None:
    from . import service as api
    from .federated_relay import selected_relay

    generation = service._generation = api.ServiceGeneration(service, connections, servers, pipes)
    relay = service._federated_relay = selected_relay()
    try:
        await generation.start(tcp_port)
        loop = asyncio.get_running_loop()
        warmer = api.CacheWarmRuntime(service, service._cache_warm, connections)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-expiry") as expiry:
            try:
                while not service._shutdown and not service.is_expired:
                    await settle_owned(loop.run_in_executor(expiry, service._check_password_ttl))
                    await generation.tick()
                    warmer.tick()
                    if relay is not None:
                        await relay.tick(serving=(
                            generation.hooks_started and service._runtime_can_work
                            and not service._shutdown
                        ))
                    await asyncio.sleep(0.5)
            finally:
                try:
                    if relay is not None:
                        await settle_owned(relay.close())
                        relay = None
                finally:
                    await settle_owned(warmer.close())
    finally:
        if relay is not None:
            await settle_owned(relay.close())
