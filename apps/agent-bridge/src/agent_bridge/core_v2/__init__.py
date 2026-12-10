"""Simplified internal session-engine primitives for agent-bridge."""

from __future__ import annotations

from .actor import (
    DriverFactory,
    SessionActor,
    SessionDriver,
    SessionEngine,
    SessionSnapshot,
    SessionState,
    SessionStoppedError,
)
from .operations import (
    AcquireResult,
    AsyncOperationCoordinator,
    ExecuteResult,
    OperationConflictError,
    OperationRecord,
    OperationStatus,
    OperationStore,
    payload_hash,
)
from .reconciler import (
    AttachFn,
    ConnectedHost,
    ReconcileOutcome,
    ReconcileResult,
    RegistrationReconciler,
    SessionHostTarget,
    attach_driver_v2,
)
from .transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
    VenueTransport,
    registration_from_driver_hint,
    select_registration,
)

__all__ = [
    "AcquireResult",
    "AsyncOperationCoordinator",
    "AttachFn",
    "ConnectedHost",
    "DirectTunnel",
    "DriverFactory",
    "ExecuteResult",
    "HostRegistration",
    "OperationConflictError",
    "OperationRecord",
    "OperationStatus",
    "OperationStore",
    "ReconcileOutcome",
    "ReconcileResult",
    "RegistrationReconciler",
    "SessionActor",
    "SessionDriver",
    "SessionEngine",
    "SessionHostTarget",
    "SessionSnapshot",
    "SessionState",
    "SessionStoppedError",
    "TransportUnavailableError",
    "TunnelHandle",
    "VenueCapabilities",
    "VenueTransport",
    "attach_driver_v2",
    "payload_hash",
    "registration_from_driver_hint",
    "select_registration",
]
