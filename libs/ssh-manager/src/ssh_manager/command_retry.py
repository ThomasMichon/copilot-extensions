"""Transient SSH failure classification and the idempotent-exec retry loop.

The dev-tunnel service behind CodeSpace SSH resets a share of connections
mid-flight ("An existing connection was forcibly closed", "error getting
tunnel", an RPC "Unavailable", a bare exit 255). These signatures classify
such a transient transport failure so idempotent callers can retry instead
of failing an operation that would succeed on a second try. ssh_manager owns
CommandResult, so this is the one shared definition for every plugin.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .manager_redaction import shown

if TYPE_CHECKING:
    from .manager import CommandResult, ConnectionManager

log = logging.getLogger("ssh-manager")

_TRANSIENT_SSH_EXIT = 255
TRANSIENT_SSH_STDERR = re.compile(
    r"forcibly closed|connection reset|broken pipe|closed network connection|"
    r"connection closed|wsarecv|kex_exchange_identification|error getting tunnel|"
    r"code = Unavailable|server preface|Connection timed out|"
    r"Timeout, server .* not responding",
    re.IGNORECASE,
)


def is_transient_ssh_failure(result: CommandResult) -> bool:
    """True when ``result`` is a transient SSH/tunnel failure, not a genuine
    nonzero exit of the remote command."""
    if getattr(result, "timed_out", False):
        return True
    code = getattr(result, "exit_code", None)
    if code == _TRANSIENT_SSH_EXIT:
        return True
    return bool(
        code not in (0, None)
        and TRANSIENT_SSH_STDERR.search(getattr(result, "stderr", "") or "")
    )


async def exec_with_retry(
    manager: ConnectionManager,
    host: str,
    command: str,
    *,
    timeout: float | None = 60.0,
    input_bytes: bytes | None = None,
    attempts: int = 3,
    reconnect: Callable[[], Awaitable[object]] | None = None,
) -> CommandResult:
    """``exec_command`` with retry and backoff on transient SSH/tunnel failures.

    Only for IDEMPOTENT commands -- a retry may re-run the command. A genuine
    nonzero exit of the remote command is returned at once. Between attempts
    it best-effort awaits ``reconnect()`` to heal a dropped ControlMaster (a
    no-op for direct SSH, where each exec is a fresh connection). Its logs
    follow the manager's ``redact_diagnostics`` policy for ``host``, read as
    each is written: an opt-in during an attempt or a reconnect applies to
    every later record.
    """
    kwargs: dict[str, Any] = {"timeout": timeout}
    if input_bytes is not None:
        kwargs["input_bytes"] = input_bytes
    result = await manager.exec_command(host, command, **kwargs)
    delay = 2.0
    for attempt in range(1, attempts):
        if not is_transient_ssh_failure(result):
            return result
        redact = _redacts(manager, host)
        log.warning(
            "Transient SSH failure on %s (attempt %d/%d, exit %s); retrying in %.0fs: %s",
            shown(redact, host), attempt, attempts, getattr(result, "exit_code", None),
            delay, shown(redact, (getattr(result, "stderr", "") or "").strip()[:200]),
        )
        if reconnect is not None:
            try:
                await reconnect()
            except Exception as exc:  # best-effort heal
                redact = _redacts(manager, host)
                log.debug("Reconnect before retry on %s failed: %s",
                          shown(redact, host), shown(redact, exc))
        await asyncio.sleep(delay)
        delay = min(delay * 2, 8.0)
        result = await manager.exec_command(host, command, **kwargs)
    return result


def _redacts(manager: ConnectionManager, host: str) -> bool:
    """The manager's current redaction policy for ``host`` (off if it has none)."""
    redacts = getattr(manager, "redacts", None)
    return bool(redacts(host)) if callable(redacts) else False
