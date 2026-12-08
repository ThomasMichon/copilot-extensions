"""Far-side launch scope for remote Session Host spawners.

Bridge-side only: :class:`~.spawner.CodeSpaceSpawner` raises
:class:`RemoteLaunchUnsupportedError` for a boundary outside
:data:`LAUNCH_BOUNDARIES` before touching the far side.
"""

from __future__ import annotations

from typing import NoReturn

from .unchained import raise_unchained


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

    Raised through :func:`~.unchained.raise_unchained`, so an exception the
    caller is handling stays out of the refusal.
    """
    raise_unchained(RemoteLaunchUnsupportedError())
