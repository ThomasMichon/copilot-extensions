"""Shared result and error identities for module and finite-file consumers."""

from dataclasses import dataclass
import re


_WORKTREE_PREFIX = "wt-"
_MAX_WORKTREE_ID = 200
WORKTREE_SESSION = re.compile(rf"{_WORKTREE_PREFIX}[A-Za-z0-9_-]{{1,{_MAX_WORKTREE_ID}}}")


def session_name_limit(session: str) -> int:
    return _MAX_WORKTREE_ID + len(_WORKTREE_PREFIX) if WORKTREE_SESSION.fullmatch(session) else 200


class ObservationUnavailable(RuntimeError):
    """No authoritative native presence result was obtained."""


@dataclass(frozen=True)
class Pane:
    pane_id: str
    dead: bool
    active: bool
    path: str
    pid: int | None = None


@dataclass(frozen=True)
class Observation:
    status: str
    reason: str = ""
    incarnation: str = ""
    clients: int | None = None
    panes: tuple[Pane, ...] = ()

    def presence(self) -> bool:
        if self.status not in {"present", "absent"}:
            raise ObservationUnavailable("PSMux observation unavailable: " + self.reason)
        return self.status == "present"
