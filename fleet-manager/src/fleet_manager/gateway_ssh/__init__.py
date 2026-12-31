"""Gateway SSH driver sub-module of ``fleet-manager``."""

from __future__ import annotations

from pathlib import Path

from .driver import (
    Credential,
    EffectsOwner,
    FleetDriver,
    LifecycleOwner,
    MemoryEffects,
    ProfileOwner,
    RegisteredTransport,
)
from .enrollment import (
    Enrollment,
    MemoryState,
    Principal,
    initial_state,
    validate_state,
)
from .files import FileEffects, FileState
from .gateway_role import (
    ROLE_SCHEMA,
    ROLE_VERSION,
    DeclaredMember,
    GatewayProviderAdapter,
    GatewayRoleDeclaration,
    apply_gateway_role,
    load_registry,
    parse_gateway_declaration,
    plan_gateway_role,
    render_forwarding_authorized_keys,
    render_podman_quadlet,
    render_sshd_dropin,
)
from .member_driver import (
    MEMBER_SCHEMA,
    MEMBER_VERSION,
    MemberTopology,
    PeerDeclaration,
    check_member_status,
    converge_member_profiles,
    default_known_hosts_path,
    fragment_filename,
    parse_member_topology,
    reconcile_enrollment,
    render_member_ssh_fragment,
    to_driver_result,
)
from .member_supervisor import (
    WINDOWS_WAKE_EVENT_ID,
    WINDOWS_WAKE_LOG,
    WINDOWS_WAKE_PROVIDER,
    ChildScopedRelaySupervisor,
    ManagedChild,
    ReverseConnectorSpec,
    build_reverse_connector_argv,
    render_windows_wake_autostart_plan,
)
from .protocol import (
    CAPABILITIES,
    Refused,
    UnknownEffect,
    checked_request,
    decode,
    directory,
    encode,
    key_fingerprint,
    machine,
    peer,
    public_key,
    request,
    response,
    roster,
)
from .topology import COMPAT_LABELS, LABEL
from .wire import PrototypeWire, SharedWire

_KNOWN_DRIVER_MODULES = frozenset({"gateway-ssh", "topology"})


def driver_module_path(module: str = "gateway-ssh") -> Path | None:
    """Return the packaged ``module.yaml`` for a ``fleet-manager`` SSH driver module."""
    if module not in _KNOWN_DRIVER_MODULES:
        return None
    candidate = Path(__file__).resolve().parent / "transports" / module / "module.yaml"
    return candidate if candidate.is_file() else None


__all__ = [
    "CAPABILITIES",
    "COMPAT_LABELS",
    "LABEL",
    "MEMBER_SCHEMA",
    "MEMBER_VERSION",
    "ROLE_SCHEMA",
    "ROLE_VERSION",
    "WINDOWS_WAKE_EVENT_ID",
    "WINDOWS_WAKE_LOG",
    "WINDOWS_WAKE_PROVIDER",
    "ChildScopedRelaySupervisor",
    "Credential",
    "DeclaredMember",
    "EffectsOwner",
    "Enrollment",
    "FileEffects",
    "FileState",
    "FleetDriver",
    "GatewayProviderAdapter",
    "GatewayRoleDeclaration",
    "LifecycleOwner",
    "ManagedChild",
    "MemberTopology",
    "MemoryEffects",
    "MemoryState",
    "PeerDeclaration",
    "Principal",
    "ProfileOwner",
    "PrototypeWire",
    "Refused",
    "RegisteredTransport",
    "ReverseConnectorSpec",
    "SharedWire",
    "UnknownEffect",
    "apply_gateway_role",
    "build_reverse_connector_argv",
    "check_member_status",
    "checked_request",
    "converge_member_profiles",
    "decode",
    "default_known_hosts_path",
    "directory",
    "driver_module_path",
    "encode",
    "fragment_filename",
    "initial_state",
    "key_fingerprint",
    "load_registry",
    "machine",
    "parse_gateway_declaration",
    "parse_member_topology",
    "peer",
    "plan_gateway_role",
    "public_key",
    "reconcile_enrollment",
    "render_forwarding_authorized_keys",
    "render_member_ssh_fragment",
    "render_podman_quadlet",
    "render_sshd_dropin",
    "render_windows_wake_autostart_plan",
    "request",
    "response",
    "roster",
    "to_driver_result",
    "validate_state",
]
