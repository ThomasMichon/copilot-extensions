"""Live CLI registration, Session Host reservation and venue descriptor models.

Split out of ``models.py`` (module-size guard); re-exported from there, so
``from agent_bridge.models import LiveSessionVenue`` keeps working.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, StrictBool, model_serializer


class LiveSessionVenue(BaseModel):
    """Where a remote-venue CLI-mode session lives and how to reattach to it.

    Absent (``None``) for the ordinary local case. Populated by a venue's own
    CLI-mode launch verb (agent-bridge-cli-mode-sessions Phase 4) -- never
    inferred or guessed by the bridge itself.
    """

    #: Venue provider boundary ("codespace", "container", "ssh", or another
    #: provider-owned kind). Local sessions carry no venue at all rather than
    #: a "local" kind here.
    kind: str
    #: The venue's own name/identifier (CodeSpace name, container name).
    target: str
    #: The multiplexer session name to attach to on that venue
    #: (``embody``'s own ``wt-<worktree_id>`` convention).
    mux_session_name: str
    #: Provider-owned versioned addressing for a portable native attempt.
    #: Absence preserves legacy default-server addressing; an invalid/pending
    #: descriptor must never be treated as absence by the venue consumer.
    mux_endpoint: dict[Any, Any] | None = None
    #: The worktree that launched and supervises this session, as a qualified
    #: ``machine/project/worktree_id`` ref (no ``#session``), so a successor
    #: session in that worktree -- e.g. after a context handoff -- can find the
    #: workers it supervises. Optional; set by the venue's launch verb.
    supervisor_ref: str | None = None

    @model_serializer(mode="wrap")
    def serialize_venue(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        if self.mux_endpoint is None:
            result.pop("mux_endpoint", None)
        return result


class CreateCliModeReservationRequest(BaseModel):
    """Request to reserve a worktree for an upcoming CLI-mode session.

    Created by the operator (or a control surface acting on their explicit
    request) *before* the muxed, interactive CLI process starts -- never
    ambiently. See ``visions/remote-interactive-sessions``
    §opt-in-not-ambient-default.
    """

    worktree_id: str
    ttl_seconds: float = 300.0
    venue: LiveSessionVenue | None = None  # inherited by the claiming live session


class RegisterLiveSessionRequest(BaseModel):
    """Registration payload from the bundled agent-bridge extension."""

    session_id: str
    clear_targeting_metadata: bool = False
    machine: str | None = None
    cwd: str | None = None
    worktree_id: str | None = None
    repo: str | None = None
    branch: str | None = None
    pid: int | None = None
    role: str | None = None
    driven_by: str | None = None
    venue: LiveSessionVenue | None = None
    process_started_at: float | None = None  # with pid: one process instance; routes refuse non-finite
    qualified_events: StrictBool = False


class CliModeReservationInfo(BaseModel):
    """Public view of a CLI-mode Session Host reservation."""

    worktree_id: str
    reservation_id: str
    created_at: float
    expires_at: float
    #: The live session that claimed this reservation, once one has -- None
    #: while still awaiting its CLI process (§allocate-before-launch).
    claimed_by_session_id: str | None = None
    venue: LiveSessionVenue | None = None
