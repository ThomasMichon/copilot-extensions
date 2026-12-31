"""Simplified internal session-engine primitives for agent-bridge."""

from __future__ import annotations

from .acp_driver import (
    AcpClientFactory,
    AcpDriverConfig,
    AcpSessionDriver,
    StreamsOpener,
)
from .actor import (
    DriverFactory,
    SessionActor,
    SessionDriver,
    SessionEngine,
    SessionSnapshot,
    SessionState,
    SessionStoppedError,
)
from .driver_transport import (
    BundleBuilder,
    DriverRemoteVenueTransport,
    ForwardFactory,
    ForwardTunnel,
    RelayFactory,
    SecretLookup,
)
from .facade import (
    CORE_V2_ENV,
    CoreV2SessionFacade,
    TransportFactory,
    core_v2_enabled_from_env,
    create_core_v2_facade,
)
from .local_driver_transport import LocalDriverVenueTransport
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
from .session_view import (
    CoreV2SessionRecord,
    CoreV2SessionView,
    SessionRegistryStore,
)
from .transport_builder import build_venue_transport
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
    "CORE_V2_ENV",
    "AcpClientFactory",
    "AcpDriverConfig",
    "AcpSessionDriver",
    "AcquireResult",
    "AsyncOperationCoordinator",
    "AttachFn",
    "BundleBuilder",
    "ConnectedHost",
    "CoreV2SessionFacade",
    "CoreV2SessionRecord",
    "CoreV2SessionView",
    "DirectTunnel",
    "DriverFactory",
    "DriverRemoteVenueTransport",
    "ExecuteResult",
    "ForwardFactory",
    "ForwardTunnel",
    "HostRegistration",
    "LocalDriverVenueTransport",
    "OperationConflictError",
    "OperationRecord",
    "OperationStatus",
    "OperationStore",
    "ReconcileOutcome",
    "ReconcileResult",
    "RegistrationReconciler",
    "RelayFactory",
    "SecretLookup",
    "SessionActor",
    "SessionDriver",
    "SessionEngine",
    "SessionHostTarget",
    "SessionRegistryStore",
    "SessionSnapshot",
    "SessionState",
    "SessionStoppedError",
    "StreamsOpener",
    "TransportFactory",
    "TransportUnavailableError",
    "TunnelHandle",
    "VenueCapabilities",
    "VenueTransport",
    "attach_driver_v2",
    "build_venue_transport",
    "core_v2_enabled_from_env",
    "create_core_v2_facade",
    "payload_hash",
    "registration_from_driver_hint",
    "select_registration",
]
