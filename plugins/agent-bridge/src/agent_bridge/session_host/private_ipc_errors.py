"""Translate private IPC failures without retaining caller exception state."""

from __future__ import annotations

from typing import NoReturn

from zdd.private_protocol import PrivateIPCError, Refusal


def refuse_unchained(reason: Refusal) -> NoReturn:
    try:
        raise PrivateIPCError(reason) from None
    except PrivateIPCError as error:
        # Python supplies the active caller exception even outside a local handler.
        error.__context__ = None
        raise
