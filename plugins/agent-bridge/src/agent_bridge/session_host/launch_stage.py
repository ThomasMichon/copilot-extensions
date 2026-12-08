"""Far-side launch scope for remote Session Host spawners.

Bridge-side only: :class:`~.spawner.CodeSpaceSpawner` raises
:class:`RemoteLaunchUnsupportedError` for a boundary outside
:data:`LAUNCH_BOUNDARIES` before touching the far side.
"""

from __future__ import annotations

from typing import NoReturn


#: Boundaries :class:`~.spawner.CodeSpaceSpawner` launches a far-side Host over.
LAUNCH_BOUNDARIES = frozenset({"codespace", "container"})


class RemoteLaunchUnsupportedError(RuntimeError):
    """A far-side launch over a missing or unsupported boundary.

    Raised before any far-side call; nothing was shipped, run or claimed. No
    caller asks for a mesh SSH far-side launch: mesh SSH sessions still run over
    the process-owned stdio path, unchanged.
    """

    def __init__(self) -> None:
        super().__init__(
            "far-side Session Host launch is supported only for CodeSpace and "
            "container boundaries"
        )


def raise_launch_unsupported() -> NoReturn:
    """Raise :class:`RemoteLaunchUnsupportedError` with no cause or context.

    A plain ``raise`` inside a caller's ``except`` block attaches the handled
    exception as ``__context__``; clearing it and re-raising bare (which never
    re-chains) keeps the caller's exception out of the refusal.
    """
    error = RemoteLaunchUnsupportedError()
    try:
        raise error
    except RemoteLaunchUnsupportedError:
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True
        raise
