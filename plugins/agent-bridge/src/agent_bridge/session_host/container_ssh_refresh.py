"""Non-waking container SSH broker refresh for agent-bridge Session Hosts.

On Windows, trusted container OpenSSH connections route through a plugin-owned
loopback byte broker whose port is ephemeral and exits when idle. This module
re-resolves live container SSH coordinates through ``agent-containers
session-host-ssh`` while preserving container identity pins and ``HostKeyAlias``
validation.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from ssh_manager import SSHConfig

log = logging.getLogger("agent-bridge.session-host.container")

_FULL_CONTAINER_ID = re.compile(r"^[0-9a-fA-F]{64}$")
_HOST_ALIAS_SUFFIX = re.compile(r"-([0-9a-fA-F]{12})$")
_UNSUPPORTED_SUBCOMMAND_MARKER = "invalid choice: 'session-host-ssh'"
_TERMINAL_CONTAINER_STATES = frozenset({
    "exited", "dead", "missing", "removing", "stopped", "created",
})
_TRANSIENT_CONTAINER_STATES = frozenset({"paused", "restarting"})

ProviderRunner = Callable[..., Awaitable[tuple[int, bytes, bytes]]]


def needs_container_ssh_refresh(config: SSHConfig) -> bool:
    """Whether *config* uses a config-file broker endpoint without ProxyCommand."""
    return config.proxy_command is None and bool(config.config_file)


def host_alias_id_prefix(host_alias: str | None) -> str | None:
    """Extract the 12-hex container-ID suffix from a recorded host alias."""
    if not isinstance(host_alias, str) or not host_alias:
        return None
    match = _HOST_ALIAS_SUFFIX.search(host_alias)
    return match.group(1).lower() if match else None


def _extract_state_flag(tokens: Sequence[str], flag: str) -> str | None:
    for index, token in enumerate(tokens):
        if token == flag and index + 1 < len(tokens):
            value = str(tokens[index + 1]).strip()
            return value or None
        if token.startswith(f"{flag}="):
            value = token.split("=", 1)[1].strip()
            return value or None
    return None


def _resolve_provider_prefix(
    state_command: Sequence[str] | None,
    provider_command: Sequence[str] | None,
) -> tuple[list[str] | None, str | None, str | None]:
    """Return ``(provider_prefix, state_expected_instance, state_expected_runtime)``."""
    from ..transport import _reresolve_stale_interpreter

    if state_command:
        resolved_state = _reresolve_stale_interpreter([str(item) for item in state_command])
        try:
            verb_index = resolved_state.index("session-host-state")
        except ValueError:
            verb_index = -1
        if verb_index > 0:
            tail = resolved_state[verb_index + 1 :]
            return (
                resolved_state[:verb_index],
                _extract_state_flag(tail, "--expected-instance"),
                _extract_state_flag(tail, "--expected-runtime"),
            )
    if provider_command:
        resolved_provider = _reresolve_stale_interpreter([str(item) for item in provider_command])
        if resolved_provider:
            return resolved_provider, None, None
    return None, None, None


def _plan_container_ssh_refresh(
    name: str,
    *,
    state_command: Sequence[str] | None = None,
    provider_command: Sequence[str] | None = None,
    host_alias: str | None = None,
    expected_instance: str | None = None,
) -> tuple[list[str] | None, str | None, str | None]:
    """Return ``(argv, full_instance_pin, prefix_pin)`` with strict pin validation."""
    if not name:
        return None, None, None
    prefix, state_instance, state_runtime = _resolve_provider_prefix(
        state_command, provider_command,
    )
    if not prefix:
        return None, None, None

    norm_expected: str | None = None
    for candidate in (state_instance, expected_instance):
        if candidate is None:
            continue
        text = str(candidate).strip()
        if not text:
            continue
        if not _FULL_CONTAINER_ID.fullmatch(text):
            raise ValueError(f"Invalid expected container instance id: {candidate!r}")
        lowered = text.lower()
        if norm_expected is not None and norm_expected != lowered:
            raise RuntimeError(
                "Conflicting container instance pins between state_command and target metadata"
            )
        norm_expected = lowered

    alias_prefix = host_alias_id_prefix(host_alias)
    if norm_expected is not None and alias_prefix is not None:
        if not norm_expected.startswith(alias_prefix):
            raise RuntimeError(
                "Conflicting container identity pins between expected instance and host alias"
            )

    command = [*prefix, "session-host-ssh", name]
    if norm_expected is not None:
        command.extend(["--expected-instance", norm_expected])
    elif alias_prefix is not None:
        command.extend(["--expected-container-id-prefix", alias_prefix])
    if state_runtime is not None:
        command.extend(["--expected-runtime", state_runtime])
    if isinstance(host_alias, str) and host_alias and alias_prefix is not None:
        command.extend(["--host-alias", host_alias])
    effective_prefix = norm_expected[:12] if norm_expected is not None else alias_prefix
    return command, norm_expected, effective_prefix


def build_container_ssh_refresh_command(
    name: str,
    *,
    state_command: Sequence[str] | None = None,
    provider_command: Sequence[str] | None = None,
    host_alias: str | None = None,
    expected_instance: str | None = None,
) -> list[str] | None:
    """Build the ``agent-containers session-host-ssh`` argv with strict identity pins."""
    command, _full_pin, _prefix_pin = _plan_container_ssh_refresh(
        name,
        state_command=state_command,
        provider_command=provider_command,
        host_alias=host_alias,
        expected_instance=expected_instance,
    )
    return command


def _ssh_config_from_dict(raw: dict[str, Any]) -> SSHConfig:
    return SSHConfig(
        host_alias=str(raw.get("host_alias") or ""),
        hostname=raw.get("hostname"),
        user=raw.get("user"),
        port=raw.get("port"),
        identity_file=raw.get("identity_file"),
        proxy_command=raw.get("proxy_command"),
        config_file=raw.get("config_file"),
        extra_options=dict(raw.get("extra_options") or {}),
    )


def ssh_config_to_dict(config: SSHConfig) -> dict[str, Any]:
    return {
        "host_alias": config.host_alias,
        "hostname": config.hostname,
        "user": config.user,
        "port": config.port,
        "identity_file": config.identity_file,
        "proxy_command": config.proxy_command,
        "config_file": config.config_file,
        "extra_options": dict(config.extra_options),
    }


async def refresh_container_ssh_config(
    name: str,
    config: SSHConfig,
    *,
    state_command: Sequence[str] | None = None,
    provider_command: Sequence[str] | None = None,
    expected_instance: str | None = None,
    timeout: float = 45.0,
    run_provider: ProviderRunner | None = None,
) -> SSHConfig:
    """Re-resolve live SSH broker/config coordinates for a running container."""
    if not needs_container_ssh_refresh(config):
        return config
    command, full_pin, expected_prefix = _plan_container_ssh_refresh(
        name,
        state_command=state_command,
        provider_command=provider_command,
        host_alias=config.host_alias,
        expected_instance=expected_instance,
    )
    if command is None:
        return config

    if run_provider is None:
        from .container_transport import _run_provider

        runner: ProviderRunner = _run_provider
    else:
        runner = run_provider

    rc, out, err = await runner(command, timeout=timeout)
    if rc != 0:
        detail = (err or out).decode(errors="replace").strip()
        if rc == 2 and _UNSUPPORTED_SUBCOMMAND_MARKER in detail:
            log.warning(
                "agent-containers does not support session-host-ssh yet for %s; "
                "using recorded SSH config (upgrade agent-containers for stale "
                "Windows broker recovery)",
                name,
            )
            return config
        raise RuntimeError(
            f"agent-containers session-host-ssh failed for {name} (rc={rc}): {detail}"
        )
    try:
        payload = json.loads(out.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "agent-containers session-host-ssh returned invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or payload.get("name") != name:
        raise RuntimeError(
            "agent-containers session-host-ssh returned mismatched container metadata"
        )
    raw_ssh = payload.get("ssh")
    if not isinstance(raw_ssh, dict):
        raise RuntimeError(
            "agent-containers session-host-ssh returned missing SSH coordinates"
        )
    refreshed = _ssh_config_from_dict(raw_ssh)
    if not refreshed.host_alias:
        raise RuntimeError(
            "agent-containers session-host-ssh returned an empty host_alias"
        )
    raw_reply_id = payload.get("container_id")
    if not isinstance(raw_reply_id, str) or not _FULL_CONTAINER_ID.fullmatch(raw_reply_id):
        raise RuntimeError(
            f"agent-containers session-host-ssh returned invalid container_id for {name}"
        )
    reply_id = raw_reply_id.lower()
    refreshed_prefix = host_alias_id_prefix(refreshed.host_alias)
    if full_pin is not None and reply_id != full_pin:
        raise RuntimeError(
            f"agent-containers session-host-ssh returned mismatched identity "
            f"for {name} (expected full instance {full_pin[:12]})"
        )
    if expected_prefix is not None:
        if not reply_id.startswith(expected_prefix) or refreshed_prefix != expected_prefix:
            raise RuntimeError(
                f"agent-containers session-host-ssh returned mismatched identity "
                f"for {name} (expected prefix {expected_prefix})"
            )
    if config.host_alias and host_alias_id_prefix(config.host_alias) is not None:
        if refreshed.host_alias != config.host_alias:
            raise RuntimeError(
                f"agent-containers session-host-ssh changed recorded host_alias "
                f"for {name}"
            )
    return refreshed


async def query_container_running(
    name: str,
    *,
    state_command: Sequence[str],
    expected_prefix: str | None = None,
    timeout: float = 45.0,
    run_provider: ProviderRunner | None = None,
) -> bool:
    """Non-waking running check for container relay reconnect gates.

    Returns ``True`` when the pinned container is running, ``False`` when
    confirmed stopped/missing/replaced, and raises :class:`ConnectionError`
    when the provider reply is unavailable or invalid (inconclusive).
    """
    from ..transport import _reresolve_stale_interpreter

    cmd = _reresolve_stale_interpreter([str(item) for item in state_command])
    if not cmd:
        raise ConnectionError("container state_command unavailable")
    if run_provider is None:
        from .container_transport import _run_provider

        runner: ProviderRunner = _run_provider
    else:
        runner = run_provider
    rc, out, err = await runner(cmd, timeout=timeout)
    if rc != 0:
        raise ConnectionError(
            f"container state query failed for {name} (rc={rc}): "
            f"{(err or out).decode(errors='replace').strip()}"
        )
    try:
        state = json.loads(out.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConnectionError("container state query returned invalid JSON") from exc
    if not isinstance(state, dict) or state.get("name") != name:
        raise ConnectionError("container state query returned mismatched metadata")
    running = state.get("running")
    if type(running) is not bool:
        raise ConnectionError(
            f"container state query returned non-boolean running for {name}"
        )
    raw_status = state.get("status") if state.get("status") is not None else state.get("state")
    if raw_status is not None:
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise ConnectionError(
                f"container state query returned malformed status for {name}"
            )
        normalized_status = raw_status.strip().lower()
        if normalized_status in _TRANSIENT_CONTAINER_STATES:
            raise ConnectionError(
                f"container '{name}' is in transient state {normalized_status!r}"
            )
        if running and normalized_status != "running":
            raise ConnectionError(
                f"container '{name}' reported running=True with status {normalized_status!r}"
            )
        if not running and normalized_status not in _TERMINAL_CONTAINER_STATES:
            raise ConnectionError(
                f"container '{name}' reported non-terminal state {normalized_status!r}"
            )
    if not running:
        return False
    raw_id = state.get("container_id")
    if expected_prefix is not None:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ConnectionError(
                f"container state query omitted container_id while running for {name}"
            )
        if not raw_id.strip().lower().startswith(expected_prefix.lower()):
            return False
    return True
