"""Identity-bound end through the existing local managed lifecycle owner."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from .session_launch_lock import deadline_scope, end_lock_scope
from .session_status import SessionStatus
from .turn_admission import teardown_fence

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

CAPABILITY = "managed_exact_end"
_END_TIMEOUT_SECONDS = 10.0
_EXACT_END_FENCE_ATTR = "_exact_end_fenced"
router = APIRouter(tags=["sessions"])


def end_fence_active(session: Any) -> bool:
    """Whether an exact managed end is fencing new durable message admission."""
    return int(getattr(session, _EXACT_END_FENCE_ATTR, 0)) > 0


@contextlib.contextmanager
def _exact_end_fence(session: Any) -> Iterator[None]:
    setattr(session, _EXACT_END_FENCE_ATTR, int(getattr(session, _EXACT_END_FENCE_ATTR, 0)) + 1)
    try:
        yield
    finally:
        setattr(session, _EXACT_END_FENCE_ATTR, int(getattr(session, _EXACT_END_FENCE_ATTR, 1)) - 1)


class ExactEndBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    native_session_id: StrictStr = Field(
        min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    if_idle: StrictBool = False


class ExactEndResult(BaseModel):
    session_id: str
    native_session_id: str
    status: str = "ended"
    assignment_released: bool = True
    history_preserved: bool = True


def require_holder(
    manager: SessionManager, session_id: str, session: Session, native_session_id: str | None,
) -> None:
    from .remote_relationships import owned

    row = manager.db.get_session(session_id)
    if (
        not native_session_id or manager._sessions.get(session_id) is not session
        or session.acp_session_id != native_session_id
        or session.client is not None and session.client.acp_session_id != native_session_id
        or row is None or row["acp_session_id"] != native_session_id
        or session.status == SessionStatus.ENDED or row["status"] == "ended"
    ):
        raise ValueError("expected_native_mismatch")
    if session.target.type != "local" or owned(session):
        raise ValueError("native_end_owner_unsupported")


async def end_exact(
    manager: SessionManager,
    session_id: str,
    native_session_id: str,
    *,
    if_idle: bool = False,
) -> ExactEndResult:
    """End only the selected local managed native conversation under shared locks."""
    from .hosted_transport_prepare import settle_local_launch_for_session_end
    from .runtime_custody import RuntimeCustodyError
    from .session_manager import SessionBusyError

    owns_v2 = getattr(manager, "owns_core_v2_session", None)
    end_v2 = getattr(manager, "end_session_exact_v2", None)
    if callable(owns_v2) and callable(end_v2) and owns_v2(session_id):
        return cast(ExactEndResult, await end_v2(
            session_id, native_session_id, if_idle=if_idle,
        ))

    session = manager._sessions.get(session_id)
    if session is None:
        raise KeyError(session_id)
    require_holder(manager, session_id, session, native_session_id)
    if manager.db.has_retained_custody(session_id):
        raise RuntimeCustodyError(
            "Retained runtime custody requires outcome reconciliation before teardown",
        )
    if session.has_active_background_tasks:
        raise SessionBusyError(session_id, session.active_background_tasks)

    deadline = asyncio.get_running_loop().time() + _END_TIMEOUT_SECONDS
    worktree_id: str | None = None
    async with contextlib.AsyncExitStack() as locks:
        try:
            async with deadline_scope(deadline):
                await locks.enter_async_context(session._turn_start_lock)
                fence = locks.enter_context(teardown_fence(session, defer_send=True))
                locks.enter_context(_exact_end_fence(session))
                await locks.enter_async_context(end_lock_scope(session))
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise ValueError("native_end_lifecycle_busy") from exc
        if manager._sessions.get(session_id) is None:
            raise KeyError(session_id)
        require_holder(manager, session_id, session, native_session_id)
        if manager.db.has_retained_custody(session_id):
            raise RuntimeCustodyError(
                "Retained runtime custody requires outcome reconciliation before teardown",
            )
        if session.has_active_background_tasks:
            raise SessionBusyError(session_id, session.active_background_tasks)
        if if_idle:
            if session.status != SessionStatus.STOPPED and not session.is_at_rest():
                raise ValueError("native_end_not_idle")
            if manager.db.count_pending_prompts(session_id) > 0:
                raise ValueError("native_end_pending_prompts")
            from . import pending_stop

            if pending_stop.unattached_launch(manager, session) is not None:
                raise ValueError("native_end_not_idle")
            try:
                async with deadline_scope(deadline):
                    hosted_live = await manager._hosted_turn_live(session)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ValueError("native_end_not_idle") from exc
            if hosted_live:
                raise ValueError("native_end_not_idle")
        worktree_id = session.target.worktree_id
        from .creation_worktree_writer import JOURNAL_KEY

        if worktree_id and (session.target.venue or {}).get(JOURNAL_KEY):
            from .acquisition_contract import AcquisitionRefused
            from .acquisition_executor import executor

            try:
                locks.enter_context(
                    executor(manager.db, f"retained-recovery:{worktree_id}"),
                )
            except AcquisitionRefused as exc:
                raise ValueError("native_end_lifecycle_busy") from exc
            if manager.db.has_retained_custody(session_id):
                raise RuntimeCustodyError(
                    "Retained runtime custody requires outcome reconciliation before teardown",
                )
        await settle_local_launch_for_session_end(manager, session_id, exact=True)
        fence.commit()
        try:
            async with deadline_scope(deadline):
                await manager._quiesce_session(
                    session,
                    preserve_workspace=True,
                    expected_native_session_id=native_session_id,
                )
        except SessionBusyError:
            raise
        except Exception as exc:
            raise RuntimeError("native_end_unconfirmed") from exc
        try:
            async with deadline_scope(deadline):
                await manager._end_session_owned(
                    session_id, force=False, preserve_workspace=True, exact=True,
                )
        except (KeyError, RuntimeCustodyError, SessionBusyError):
            raise
        except Exception as exc:
            raise RuntimeError("native_end_unconfirmed") from exc

        ownership = manager.db.get_worktree_ownership(worktree_id) if worktree_id else None
        if (
            manager._sessions.get(session_id) is not None
            or manager.db.get_session(session_id) is not None
            or (ownership is not None and ownership.get("session_id") == session_id)
        ):
            raise RuntimeError("native_end_unconfirmed")
    return ExactEndResult(session_id=session_id, native_session_id=native_session_id)


@router.post("/api/v1/sessions/{session_id}/end/exact", response_model=ExactEndResult)
async def end_exact_managed(
    session_id: str, request: Request, body: ExactEndBody,
) -> ExactEndResult:
    from .runtime_custody import RuntimeCustodyError
    from .session_manager import SessionBusyError, SessionManager

    manager = cast(SessionManager, request.app.state.session_manager)
    try:
        return await end_exact(
            manager, session_id, body.native_session_id, if_idle=body.if_idle,
        )
    except KeyError:
        raise HTTPException(404, detail={"code": "native_end_unavailable"}) from None
    except SessionBusyError as exc:
        raise HTTPException(409, detail={"code": "native_end_busy", "message": str(exc)}) from exc
    except RuntimeCustodyError as exc:
        raise HTTPException(
            409, detail={"code": "native_end_custody_held", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(502, detail={"code": "native_end_unconfirmed"}) from exc
