"""Raise a value-free Session Host error with no exception chain.

``raise Error(...) from None`` only hides the handled exception: it stays on
``__context__``, where a ``JSONDecodeError`` keeps the whole decoded reply in
``doc`` and an ``int()`` failure names the value it rejected. A plain ``raise``
also attaches whatever exception a calling frame is still handling. Every
value-free error ``session_host`` raises while another exception could be
active goes through :func:`raise_unchained` instead.
"""

from __future__ import annotations

from typing import NoReturn


def raise_unchained(error: Exception) -> NoReturn:
    """Raise ``error`` with no ``__cause__`` or ``__context__``.

    The chain is cleared after the raise and the error re-raised bare, which
    never re-chains, so this holds inside the caller's own ``except`` block.
    """
    try:
        raise error
    except Exception:
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True
        raise
