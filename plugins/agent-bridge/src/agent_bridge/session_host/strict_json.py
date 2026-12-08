"""The one strict JSON decoder for replies produced on a Session Host's far side.

``json.loads`` keeps the last of a repeated object name and accepts ``NaN``
and ``Infinity``, so a far-side reply carrying ``{"state": "pending", ...,
"state": "gone"}`` would be read as whichever value came last. Every bridge
reader of far-side output -- the authority record and its read reply, the
stop verdict, the liveness probe and the bundle's ``--support-json`` --
decodes through :func:`strict_loads` instead, so a duplicate name at any depth,
a non-finite number or nesting deep enough to exhaust the parser is one
:class:`ValueError`, never a silently chosen value.

:data:`~.authority_read.LOAD_SNIPPET` carries the far-side twin of these
rules for the record the far side itself acts on.
"""

from __future__ import annotations

import json
import math

from .unchained import raise_unchained


class StrictJsonError(ValueError):
    """Far-side output is not strict JSON; the message never echoes it."""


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


def strict_loads(text: str) -> object:
    """Decode ``text``; raise :class:`StrictJsonError` unless it is strict JSON.

    The error is a fresh one with no ``__cause__`` or ``__context__``, even
    when the caller is handling another exception: the decoder's own error
    keeps the whole reply in ``doc``, and a hook's error keeps the hook's
    frames, so neither is chained or re-raised.
    """
    try:
        return json.loads(
            text, object_pairs_hook=_unique,
            parse_constant=_invalid_constant, parse_float=_finite_float,
        )
    except StrictJsonError as error:
        message = str(error)
    except (ValueError, RecursionError):
        message = "invalid JSON"
    raise_unchained(StrictJsonError(message))
