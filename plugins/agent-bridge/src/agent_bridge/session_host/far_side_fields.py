"""Bounds for the process ids and ports a far-side authority record names.

Every path that accepts a far-side record's pid or port -- the readiness
poll, recovery adoption, the read-only probe and the stop -- checks it with
these validators, and the far-side scripts get the same limits from
:data:`BOUNDS_SNIPPET`, so a value one path accepts is never one another
path rejects. Values are checked by type, never coerced: a ``bool``, float
or string is not a pid or port.
"""

from __future__ import annotations

#: Linux ``PID_MAX_LIMIT`` (64-bit): no process id is larger.
MAX_PID = 4_194_304
#: The highest TCP port.
MAX_PORT = 65535
#: The same limits for a far-side script, which cannot import this module.
BOUNDS_SNIPPET = f"MAX_PID = {MAX_PID}\nMAX_PORT = {MAX_PORT}\n"


def record_pid(value: object) -> int | None:
    """``value`` when it is an ``int`` in ``2..MAX_PID``, else ``None``.

    PID 1 is the far side's init, never a launched Host or child.
    """
    if type(value) is int and 1 < value <= MAX_PID:
        return value
    return None


def record_port(value: object) -> int | None:
    """``value`` when it is an ``int`` in ``1..MAX_PORT``, else ``None``."""
    if type(value) is int and 0 < value <= MAX_PORT:
        return value
    return None
