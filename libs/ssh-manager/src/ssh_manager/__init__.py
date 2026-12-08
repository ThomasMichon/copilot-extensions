"""ssh-manager -- shared SSH ControlMaster connection multiplexer.

Provides a single ConnectionManager that owns one SSH ControlMaster
connection per remote host. Plugins that need SSH import this library
instead of spawning SSH directly.

Usage::

    from ssh_manager import ConnectionManager, SSHProfileSource

    manager = ConnectionManager()
    source = SSHProfileSource(host_alias="my-server")

    info = await manager.ensure_connected("my-server", source)
    result = await manager.exec_command("my-server", "uname -a")
    print(result.stdout)

    await manager.disconnect("my-server")
"""

from .codespace_source import CodespaceConfigSource
from .carrier import (
    CarrierBackpressure,
    CarrierError,
    CarrierLease,
    CarrierProtocolError,
    CarrierRemoteError,
    CarrierStale,
    CarrierSubscription,
    CarrierUnavailable,
    Envelope,
    EnvelopeType,
    PersistentCarrier,
    StdioCarrierServer,
    decode_envelope,
    encode_envelope,
    hello_envelope,
    read_envelope,
    validate_hello,
)
from .config_sources import ConfigSource, SSHConfig, SSHProfileResolutionError, SSHProfileSource
from .forward import (
    LocalForward,
    build_forward_ssh_args,
    build_remote_exec_args,
    pick_free_local_port,
    prepare_exact_forward,
)
from .frozen_profile import (
    SSHProfileForwardingError,
    UnsupportedSSHPlatformError,
    UnsupportedSSHRouteError,
    freeze_ssh_config,
    is_frozen_config,
    require_frozen_argv,
)
from .health import HealthStatus, check_health, ensure_healthy
from .locks import LockHolder, TargetBusyError, TargetLock, locks_dir, pid_alive
from .command_retry import TRANSIENT_SSH_STDERR, exec_with_retry, is_transient_ssh_failure
from .manager import (
    EXEC_COMMAND_CLEANUP_TIMEOUT,
    CommandResult,
    ConnectionInfo,
    ConnectionManager,
    get_default_manager,
)
from .platform import MultiplexMode, PlatformInfo, detect_platform
from .relay_channel import SupervisedRelayForward

__all__ = [
    "EXEC_COMMAND_CLEANUP_TIMEOUT",
    "TRANSIENT_SSH_STDERR",
    "CommandResult",
    "CarrierBackpressure",
    "CarrierError",
    "CarrierLease",
    "CarrierProtocolError",
    "CarrierRemoteError",
    "CarrierStale",
    "CarrierSubscription",
    "CarrierUnavailable",
    "ConfigSource",
    "CodespaceConfigSource",
    "ConnectionInfo",
    "ConnectionManager",
    "HealthStatus",
    "Envelope",
    "EnvelopeType",
    "LockHolder",
    "LocalForward",
    "MultiplexMode",
    "PlatformInfo",
    "PersistentCarrier",
    "SSHConfig",
    "SSHProfileForwardingError",
    "SSHProfileResolutionError",
    "SSHProfileSource",
    "SupervisedRelayForward",
    "TargetBusyError",
    "TargetLock",
    "StdioCarrierServer",
    "UnsupportedSSHPlatformError",
    "UnsupportedSSHRouteError",
    "build_forward_ssh_args",
    "build_remote_exec_args",
    "check_health",
    "decode_envelope",
    "detect_platform",
    "ensure_healthy",
    "encode_envelope",
    "exec_with_retry",
    "freeze_ssh_config",
    "get_default_manager",
    "hello_envelope",
    "is_frozen_config",
    "is_transient_ssh_failure",
    "locks_dir",
    "pick_free_local_port",
    "pid_alive",
    "prepare_exact_forward",
    "read_envelope",
    "require_frozen_argv",
    "validate_hello",
]
