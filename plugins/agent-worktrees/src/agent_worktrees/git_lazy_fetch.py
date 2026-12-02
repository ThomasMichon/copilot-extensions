"""Scope where Git may not lazily fetch missing objects from a promisor remote.

On a partial (``--filter=blob:none``) clone, read-only checks such as
``git cherry`` compute patch IDs and fault in every missing blob one request
at a time. Inside :func:`no_lazy_fetch`, :func:`agent_worktrees.git_ops.git`
sets ``GIT_NO_LAZY_FETCH=1`` so those checks fail fast instead; callers treat
the failure as "unknown" and fall back to checks that need only trees and
commits. Full clones are unaffected. Git before 2.44 ignores the variable.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_DISABLED: ContextVar[bool] = ContextVar("agent_worktrees_no_lazy_fetch", default=False)


@contextmanager
def no_lazy_fetch() -> Iterator[None]:
    """Disable lazy object fetches for git commands run in this context."""
    token = _DISABLED.set(True)
    try:
        yield
    finally:
        _DISABLED.reset(token)


def env() -> dict[str, str]:
    """Environment overrides for the current context."""
    return {"GIT_NO_LAZY_FETCH": "1"} if _DISABLED.get() else {}
