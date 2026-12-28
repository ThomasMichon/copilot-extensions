"""Confirm session-owned remote forwarding on an already started master."""

from __future__ import annotations

import asyncio
import functools
from pathlib import Path

from .config_sources import SSHConfig
from .forward_ownership import owned_forward_args, plan_forwarding
from .manager_redaction import terminate_to_completion
from .process import terminate_ssh_process_tree
from .proxy import create_ssh_subprocess, redaction_kwargs
from .redaction import Policy


class ForwardConfirmationError(RuntimeError):
    """A session forward cannot be attributed to the owned SSH connection."""

    def __init__(self, index: int | None = None) -> None:
        super().__init__("SSH could not confirm the requested session forwards")
        self.index = index


def session_forward_pairs(
    config: SSHConfig, forwards: list[str],
) -> list[tuple[str, str]]:
    try:
        if not config.effective_config or any(
            name.casefold() in {
                "controlpath", "controlmaster", "controlpersist", "forkafterauthentication",
            }
            for name in config.extra_options
        ):
            raise ValueError("Missing effective profile")
        plan_forwarding(config.host_alias, config.effective_config, forwards)
        flags = owned_forward_args(config.host_alias, (), forwards)
        if any(not spec.startswith(("127.0.0.1:", "[::1]:")) for spec in flags[1::2]):
            raise ValueError("An exact loopback listener address is required")
    except ValueError:
        raise ForwardConfirmationError() from None
    return list(zip(flags[::2], flags[1::2]))


async def confirm_session_forwards(
    config: SSHConfig, socket: Path, pairs: list[tuple[str, str]],
    *, env: dict[str, str] | None, redact: Policy,
) -> None:
    for index, (flag, spec) in enumerate(pairs):
        proc: asyncio.subprocess.Process | None = None
        try:
            # Do not let the control client add profile forwards to the request.
            proc = await create_ssh_subprocess(
                "ssh", "-F", "none", "-S", str(socket), "-O", "forward",
                flag, spec, "--", config.ssh_target,
                config=config, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                **redaction_kwargs(redact),
            )
            result = await asyncio.wait_for(proc.wait(), timeout=15.0)
        except (OSError, TimeoutError):
            raise ForwardConfirmationError(index) from None
        finally:
            if proc is not None and proc.returncode is None:
                await terminate_to_completion(
                    functools.partial(terminate_ssh_process_tree, proc), redact,
                )
        if result != 0:
            raise ForwardConfirmationError(index)
