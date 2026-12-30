"""Read-only control-authority readiness probe for ``agent-dispatch``.

Evaluates client control-credential configuration (``direct``, ``command``,
``missing``) and proves the coordinator's dedicated read-only
``GET /control-readiness`` control guard without mutating queue state,
reading service-env files, discovering ambient secrets, or starting a daemon.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from . import config as _config

CONTROL_READINESS_SCHEMA = "agent-dispatch.control-readiness/v1"
CONTROL_READINESS_PATH = "/control-readiness"


@dataclass(frozen=True)
class ControlSourceProbe:
    """Resolved client-side control-credential state (token redacted in repr)."""

    source: str
    configured: bool
    present: bool
    token: str | None = None
    diagnostic: str | None = None

    def __repr__(self) -> str:
        return (
            f"ControlSourceProbe(source={self.source!r}, "
            f"configured={self.configured!r}, present={self.present!r})"
        )


def _is_valid_header_token(token: str) -> bool:
    """True when ``token`` can be ASCII-encoded safely in an HTTP header."""
    return bool(token) and token.isascii() and "\r" not in token and "\n" not in token


def resolve_control_source(
    args: object,
    *,
    shared: bool = False,
    env: Mapping[str, str] | None = None,
    run_command: Callable[[str], tuple[str | None, str | None]] | None = None,
) -> ControlSourceProbe:
    """Inspect client control-credential configuration using non-env CLI surfaces first.

    Precedence:
    1. ``--control-token-file`` (protected file, ``source="file"``).
    2. ``--control-token-stdin`` (STDIO pipe, ``source="stdin"``).
    3. ``--control-token-vault-ref`` (direct vault reference, ``source="vault_ref"``).
    4. Explicit ``--control-token`` CLI argument (``source="direct"``).
    5. Debug/test-hook environment variable (``AGENT_DISPATCH_[SHARED_]CONTROL_TOKEN[_COMMAND]``).
    6. Absent (``source="missing"``).

    Never reads ``service.env``, overlays configuration, or echoes credential text.
    """
    from .client_control import read_cached_control_token_stdin
    from .local_control_ipc import (
        read_control_token_file,
        resolve_control_token_vault_ref,
    )

    token_file = getattr(args, "control_token_file", None)
    if token_file is not None:
        if not isinstance(token_file, str) or not token_file.strip():
            return ControlSourceProbe(
                source="file", configured=True, present=False, token=None,
                diagnostic="control token file path is empty",
            )
        token, reason = read_control_token_file(token_file)
        if token is not None:
            return ControlSourceProbe(source="file", configured=True, present=True, token=token)
        return ControlSourceProbe(
            source="file", configured=True, present=False, token=None,
            diagnostic=reason or "control token file could not be read",
        )

    if getattr(args, "control_token_stdin", False):
        token, reason = read_cached_control_token_stdin(args)
        if token is not None:
            return ControlSourceProbe(source="stdin", configured=True, present=True, token=token)
        return ControlSourceProbe(
            source="stdin", configured=True, present=False, token=None,
            diagnostic=reason or "control token stdin could not be read",
        )

    vault_ref = getattr(args, "control_token_vault_ref", None)
    if vault_ref is not None:
        if not isinstance(vault_ref, str) or not vault_ref.strip():
            return ControlSourceProbe(
                source="vault_ref", configured=True, present=False, token=None,
                diagnostic="control token vault reference is empty",
            )
        token, reason = resolve_control_token_vault_ref(vault_ref)
        if token is not None:
            return ControlSourceProbe(
                source="vault_ref", configured=True, present=True, token=token,
            )
        return ControlSourceProbe(
            source="vault_ref", configured=True, present=False, token=None,
            diagnostic=reason or "control token vault reference failed",
        )

    explicit = getattr(args, "control_token", None)
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit:
            return ControlSourceProbe(
                source="direct",
                configured=True,
                present=False,
                token=None,
                diagnostic="configured control token is empty",
            )
        if not _is_valid_header_token(explicit):
            return ControlSourceProbe(
                source="direct",
                configured=True,
                present=False,
                token=None,
                diagnostic="configured control token is not valid ASCII HTTP bearer text",
            )
        return ControlSourceProbe(
            source="direct",
            configured=True,
            present=True,
            token=explicit,
        )

    effective_env = os.environ if env is None else env
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    command_var = direct_var + "_COMMAND"

    direct = effective_env.get(direct_var)
    if direct:
        if not _is_valid_header_token(direct):
            return ControlSourceProbe(
                source="direct",
                configured=True,
                present=False,
                token=None,
                diagnostic="configured control token is not valid ASCII HTTP bearer text",
            )
        return ControlSourceProbe(
            source="direct",
            configured=True,
            present=True,
            token=direct,
        )

    command = effective_env.get(command_var)
    if command:
        runner = _config.run_token_command_detailed if run_command is None else run_command
        try:
            token, reason = runner(command)
        except UnicodeDecodeError:
            token, reason = None, "invalid UTF-8 output"
        if token:
            if not _is_valid_header_token(token):
                return ControlSourceProbe(
                    source="command",
                    configured=True,
                    present=False,
                    token=None,
                    diagnostic=(
                        "control token command failed (non-ASCII or malformed bearer output)"
                    ),
                )
            return ControlSourceProbe(
                source="command",
                configured=True,
                present=True,
                token=token,
            )
        safe_reason = reason or "unknown failure"
        return ControlSourceProbe(
            source="command",
            configured=True,
            present=False,
            token=None,
            diagnostic=f"control token command failed ({safe_reason})",
        )

    return ControlSourceProbe(
        source="missing",
        configured=False,
        present=False,
        token=None,
    )


def _auth_headers(token: str | None) -> dict[str, str]:
    if not token:
        return {}
    scheme = "Bear" + "er "
    return {"Authorization": scheme + token}


def _response_detail(response: httpx.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        return None
    if isinstance(body, dict):
        return body.get("detail")
    return None


def _result(
    probe: ControlSourceProbe,
    *,
    ready: bool,
    authorized: bool,
    server_control_configured: bool | None,
    status: str,
    retryable: bool,
    diagnostic: str,
) -> dict[str, Any]:
    return {
        "schema": CONTROL_READINESS_SCHEMA,
        "ready": ready,
        "authorized": authorized,
        "source": probe.source,
        "configured": probe.configured,
        "present": probe.present,
        "server_control_configured": server_control_configured,
        "status": status,
        "retryable": retryable,
        "diagnostic": diagnostic,
    }


def _classify_503(probe: ControlSourceProbe, response: httpx.Response) -> dict[str, Any]:
    detail = _response_detail(response)
    reason = detail.get("reason") if isinstance(detail, dict) else None
    if reason == "control_authority_not_configured":
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=False,
            status="server_control_unavailable",
            retryable=False,
            diagnostic="coordinator control authority is not configured",
        )
    if reason == "control_authority_temporarily_unavailable" or (
        isinstance(detail, str) and "temporarily unavailable" in detail.lower()
    ):
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=True,
            status="server_control_unavailable",
            retryable=True,
            diagnostic="coordinator control authority is temporarily unavailable",
        )
    return _result(
        probe,
        ready=False,
        authorized=False,
        server_control_configured=None,
        status="server_control_unavailable",
        retryable=True,
        diagnostic="coordinator reported control authority unavailable (HTTP 503)",
    )


def evaluate_control_readiness(
    probe: ControlSourceProbe,
    *,
    request_probe: Callable[[str | None], httpx.Response],
    has_data_token: bool = False,
) -> dict[str, Any]:
    """Probe ``GET /control-readiness`` and classify client vs server state."""
    if probe.source in ("command", "vault_ref") and not probe.present:
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="client_command_failed",
            retryable=True,
            diagnostic=probe.diagnostic or "control token lookup failed",
        )

    if probe.source in ("direct", "file", "stdin") and not probe.present:
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="unauthorized",
            retryable=False,
            diagnostic=probe.diagnostic or "configured control token is invalid",
        )

    try:
        response = request_probe(probe.token)
    except (UnicodeEncodeError, ValueError):
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="unauthorized",
            retryable=False,
            diagnostic="configured credential could not be encoded as an HTTP header",
        )
    except (httpx.HTTPError, OSError) as exc:
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="coordinator_unreachable",
            retryable=True,
            diagnostic=f"coordinator unreachable ({type(exc).__name__})",
        )

    code = response.status_code
    if code == 200:
        try:
            body = response.json()
        except ValueError:
            body = None
        if (
            probe.present
            and isinstance(body, dict)
            and body.get("authorized") is True
            and body.get("ready") is True
        ):
            return _result(
                probe,
                ready=True,
                authorized=True,
                server_control_configured=True,
                status="ready",
                retryable=False,
                diagnostic="control authority verified",
            )
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="coordinator_unreachable",
            retryable=False,
            diagnostic="coordinator returned an invalid control-readiness response",
        )

    if code == 503:
        return _classify_503(probe, response)

    if code == 403:
        if probe.source == "missing":
            return _result(
                probe,
                ready=False,
                authorized=False,
                server_control_configured=True,
                status="missing_client_authority",
                retryable=False,
                diagnostic=(
                    "client control authority is missing; coordinator requires control authority"
                ),
            )
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=True,
            status="unauthorized",
            retryable=False,
            diagnostic=(
                "control bearer rejected by coordinator "
                "(ordinary worker bearer or wrong control credential)"
            ),
        )

    if code == 401:
        # When the client also holds an ordinary data bearer, one read-only
        # probe using that data bearer distinguishes an unconfigured server
        # control authority (503) from a rejected control credential (403)
        # without weakening unauthenticated 401 enforcement on the coordinator.
        if has_data_token and probe.token is not None:
            try:
                disambig = request_probe(None)
            except (httpx.HTTPError, OSError):
                disambig = None
            if disambig is not None:
                if disambig.status_code == 503:
                    return _classify_503(probe, disambig)
                if disambig.status_code == 403:
                    return _result(
                        probe,
                        ready=False,
                        authorized=False,
                        server_control_configured=True,
                        status="unauthorized",
                        retryable=False,
                        diagnostic=(
                            "control bearer rejected by coordinator "
                            "(wrong control credential or ordinary worker bearer)"
                        ),
                    )
        if probe.source == "missing":
            return _result(
                probe,
                ready=False,
                authorized=False,
                server_control_configured=None,
                status="missing_client_authority",
                retryable=False,
                diagnostic="client control authority is missing (coordinator returned HTTP 401)",
            )
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="unauthorized",
            retryable=False,
            diagnostic="coordinator rejected control bearer (HTTP 401)",
        )

    if code in {404, 405, 501}:
        return _result(
            probe,
            ready=False,
            authorized=False,
            server_control_configured=None,
            status="endpoint_unsupported",
            retryable=False,
            diagnostic="running coordinator does not support GET /control-readiness",
        )

    return _result(
        probe,
        ready=False,
        authorized=False,
        server_control_configured=None,
        status="coordinator_unreachable",
        retryable=code >= 500,
        diagnostic=f"coordinator returned unexpected HTTP {code} from /control-readiness",
    )


def emit(result: Mapping[str, Any]) -> int:
    """Emit redacted JSON readiness output and return 0 only when authorized."""
    json.dump(result, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if (result.get("ready") is True and result.get("authorized") is True) else 1
