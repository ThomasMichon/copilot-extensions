"""Reattachable ACP byte-stream broker owned by the Copilot execution core.

The protocol names are loaded on first use, so the far-side registration and
``--launch-v2`` commands, which never use them, do not import ``asyncio``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .protocol import (
        MsgType,
        ProtocolError,
        pack_frame,
        pack_liveness,
        pack_u64,
        read_message,
        unpack_frame,
        unpack_liveness,
        unpack_u64,
        write_message,
    )

__all__ = [
    "MsgType", "ProtocolError", "pack_frame", "pack_liveness", "pack_u64",
    "read_message", "unpack_frame", "unpack_liveness", "unpack_u64", "write_message",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        return getattr(importlib.import_module(".protocol", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
