"""Simplified internal task store and keyed supervisor primitives for ``agent-dispatch``."""

from __future__ import annotations

from .bridge_adapter import (
    BridgeAdapterError,
    HttpKeyedBridgeClient,
    build_authorization_header,
    resolve_bridge_config_dir,
)
from .runtime import (
    CORE_V2_ENV,
    core_v2_enabled_from_env,
    create_supervisor_v2,
    run_supervisor_v2_loop,
)
from .store import (
    ACTIVE_DEDUP_STATUSES,
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    TERMINAL_STATUSES,
    AttachmentV2,
    CreateTaskOutcome,
    DedupConflictError,
    IdempotencyConflictError,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskEventV2,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
    TaskStoreV2,
)
from .supervisor import (
    BridgeSessionRef,
    BridgeSessionStatus,
    CycleReport,
    KeyedBridgeClient,
    SupervisorV2,
    WorkspaceAuthority,
    session_dedup_key_for,
    stop_dedup_key_for,
)
from .worktree_adapter import (
    WorkspaceAdapterError,
    WorktreesWorkspaceAuthority,
)

__all__ = [
    "ACTIVE_DEDUP_STATUSES",
    "CONCLUDED_STATUSES",
    "CORE_V2_ENV",
    "HELD_STATUSES",
    "TERMINAL_STATUSES",
    "AttachmentV2",
    "BridgeAdapterError",
    "BridgeSessionRef",
    "BridgeSessionStatus",
    "CreateTaskOutcome",
    "CycleReport",
    "DedupConflictError",
    "HttpKeyedBridgeClient",
    "IdempotencyConflictError",
    "InboxEntryV2",
    "KeyedBridgeClient",
    "LeaseOwnershipError",
    "SupervisorV2",
    "TaskEventV2",
    "TaskRecordV2",
    "TaskStatusV2",
    "TaskStoreError",
    "TaskStoreV2",
    "WorkspaceAdapterError",
    "WorkspaceAuthority",
    "WorktreesWorkspaceAuthority",
    "build_authorization_header",
    "core_v2_enabled_from_env",
    "create_supervisor_v2",
    "resolve_bridge_config_dir",
    "run_supervisor_v2_loop",
    "session_dedup_key_for",
    "stop_dedup_key_for",
]
