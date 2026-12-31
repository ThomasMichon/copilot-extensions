"""Pass launch admission through transport setup to a helper waiting for input."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from .transports import TransportUnavailableError


async def dispatch_remote_launch(
    run: Callable[..., Awaitable[tuple[int, str, str]]], command: str, timeout: float,
    input_bytes: bytes, admit: Callable[[], Awaitable[None]], *, guarded: bool,
) -> tuple[int, str, str]:
    if not guarded:
        await admit()
        return await run(command, timeout=timeout, input_bytes=input_bytes)

    refusal: Exception | None = None

    async def before_input() -> None:
        nonlocal refusal
        try:
            await admit()
        except Exception as exc:
            refusal = exc
            raise

    try:
        return await run(command, timeout=timeout, input_bytes=input_bytes, before_input=before_input)
    except TransportUnavailableError:
        if refusal is not None:
            raise refusal from None
        raise
