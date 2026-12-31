"""Persistence for a dormant native conversation after its caller admits hosting."""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING

from .session_state import hydrating, publish
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .retained_metadata_import import MetadataImport
    from .session_manager import Session, SessionManager
    from .spawn_target import SpawnTarget

NATIVE_OWNER_CALLER_PREFIX = "native-owner-resume:"


def persist(
    manager: SessionManager, target: SpawnTarget, native_session_id: str,
    agent_name: str | None, worktree_id: str, metadata: MetadataImport | None,
) -> Session:
    from .session_manager import Session

    matches = [
        session for session in manager._sessions.values()
        if session.acp_session_id == native_session_id
        and session.target.worktree_id == target.worktree_id
    ]
    if metadata is None:
        retained = manager._db.execute_read(
            "SELECT 1 FROM workspace_embodiments WHERE creation_writer_json IS NOT NULL "
            "AND (native_session_id=? OR json_extract(worktree_json,'$.id')=?) LIMIT 1",
            (native_session_id, worktree_id),
        )
        if retained and not matches:
            from .acquisition_contract import AcquisitionRefused

            raise AcquisitionRefused(
                "retained_metadata_held",
                "Native import requires the original retained metadata recovery owner",
            )
    if len(matches) > 1:
        raise ValueError("multiple bridge records claim the native worktree head")
    if matches:
        if metadata is not None:
            raise ValueError("Retained metadata cannot replace another native control record")
        session = matches[0]
        if (
            session.target.cwd != target.cwd or session.status != SessionStatus.STOPPED
            or target.type == "ssh" and (
                session.target.type != target.type or session.target.project != target.project
                or session.target.host != target.host
            )
        ):
            raise ValueError("native conversation already has a different or live owner")
        return session
    from .events import EventLog

    if metadata is not None:
        metadata.require(target.to_json(), native_session_id, agent_name)
    if not target.cwd:
        raise ValueError("native import requires an exact workspace and conversation")
    session_id = metadata.session_id if metadata is not None else str(uuid.uuid4())[:12]
    config = metadata.config if metadata is not None else {"mcp_servers": target.mcp_servers}
    session = Session(
        session_id, f"resumed-{native_session_id[:8]}", target, agent_name,
        caller_id=metadata.caller_id if metadata is not None else NATIVE_OWNER_CALLER_PREFIX + worktree_id,
    )
    session.acp_session_id = native_session_id
    with hydrating():  # constructed here; nothing else can reach it yet
        publish(session, status=SessionStatus.STOPPED)
    session.background_recovery_enabled = False
    session.mcp_servers = [dict(server) for server in config["mcp_servers"]]
    session.model_override = config.get("model_override")
    session.effort_override = config.get("effort_override")
    manager._db.create_session(
        session_id=session_id,
        name=session.name,
        agent_name=agent_name,
        caller_id=session.caller_id,
        target_dir=target.cwd,
        target_type=target.type,
        status=SessionStatus.STOPPED.value,
        now=time.time(),
        target_json=target.to_json(),
        config_json=json.dumps(config),
        acp_session_id=native_session_id,
        background_recovery_enabled=False,
        _on_create=metadata.commit if metadata is not None else None,
    )
    session.event_log = EventLog(
        db=manager._db, session_id=session_id, worktree_id=target.worktree_id,
    )
    from .consumer_telemetry import bind as bind_consumer_telemetry

    bind_consumer_telemetry(manager, session)
    manager._sessions[session_id] = session
    return session
