"""The one strict JSON decoder for Session Host far-side files and replies.

``json.loads`` keeps the last of a repeated object name and accepts ``NaN``
and ``Infinity``, so ``{"port": 1, "port": 2}`` would be read as whichever
value came last. Far-side registration files, claims and the replies the
bridge reads from the bundle decode through :func:`strict_loads` instead: a
duplicate name at any depth, a non-finite number or nesting deep enough to
exhaust the parser is one :class:`StrictJsonError`, never a chosen value.
"""

from __future__ import annotations

import json
import math
from typing import NoReturn


class StrictJsonError(ValueError):
    """The input is not strict JSON; the message never echoes it."""


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise StrictJsonError("duplicate JSON object name")
        value[key] = item
    return value


def _invalid_constant(_value: str) -> object:
    raise StrictJsonError("non-finite JSON number")


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise StrictJsonError("non-finite JSON number")
    return number


def _raise_unchained(error: Exception) -> NoReturn:
    # ``from None`` only hides the handled exception, which keeps the whole
    # input in ``JSONDecodeError.doc``. A bare re-raise after clearing the
    # chain never re-chains, even inside a caller's ``except`` block.
    try:
        raise error
    except Exception:
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True
        raise


def strict_loads(text: str | bytes) -> object:
    """Decode ``text``; raise :class:`StrictJsonError` unless it is strict JSON.

    Bytes must be UTF-8. The error carries no ``__cause__`` or
    ``__context__``, so the rejected input is never reachable from it.
    """
    try:
        decoded = text.decode("utf-8") if isinstance(text, bytes) else text
        return json.loads(
            decoded, object_pairs_hook=_unique,
            parse_constant=_invalid_constant, parse_float=_finite_float,
        )
    except StrictJsonError as error:
        message = str(error)
    except (ValueError, RecursionError):
        message = "invalid JSON"
    _raise_unchained(StrictJsonError(message))
