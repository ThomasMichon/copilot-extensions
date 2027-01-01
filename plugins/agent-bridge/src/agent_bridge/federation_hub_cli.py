"""Lightweight CLI parser registration for ``agent-bridge hub``.

Kept separate from ``federation_hub_app`` so registering service subcommands
during fast-read CLI verbs (``status``, ``version``) never imports FastAPI,
Uvicorn, Pydantic, or daemon-instance modules.
"""

from __future__ import annotations

import argparse
from typing import Any


def _cmd_hub(args: argparse.Namespace) -> None:
    from .federation_hub_app import _cmd_hub as run_hub

    run_hub(args)


def register_hub_command(sub: argparse._SubParsersAction[Any]) -> None:
    """Register the ``agent-bridge hub`` CLI subcommand without server imports."""
    hub_p = sub.add_parser(
        "hub",
        help="Run agent-bridge in zero-agent federated hub mode",
    )
    hub_p.add_argument("--host", default=None, help="Bind address (default: 0.0.0.0)")
    hub_p.add_argument("--port", type=int, default=None, help="Listen port (default: 9285)")
    hub_p.add_argument("--hub-id", default=None, help="Logical hub identifier")
    hub_p.add_argument(
        "--caller-token",
        default=None,
        help="Caller auth token (or AGENT_BRIDGE_HUB_CALLER_TOKEN)",
    )
    hub_p.add_argument(
        "--spoke-token",
        default=None,
        help="Spoke auth token (or AGENT_BRIDGE_HUB_SPOKE_TOKEN)",
    )
    hub_p.add_argument(
        "--gateway-config",
        default=None,
        help="Path to private agent-bridge.hub-gateway/v1 JSON config (outbound Gateway mode)",
    )
    hub_p.add_argument(
        "--credentials-stdin",
        action="store_true",
        help="Read one credential record from private piped stdin; disallow legacy auth inputs",
    )
    hub_p.add_argument(
        "--heartbeat-timeout",
        type=float,
        default=None,
        help="Spoke stale threshold in seconds",
    )
    hub_p.add_argument(
        "--disconnect-evict",
        type=float,
        default=None,
        help="Disconnected spoke eviction TTL in seconds",
    )
    hub_p.add_argument(
        "--reflection-spoke",
        dest="reflection_spokes",
        action="append",
        default=None,
        help="Authorize this spoke_id to receive reflected fleet Bridge inventory (repeatable)",
    )
    hub_p.add_argument(
        "--reflection-allow-all-spokes",
        action="store_true",
        help="Authorize all authenticated spokes to receive reflected fleet Bridge inventory",
    )
    hub_p.add_argument("--log-level", default="info", help="Uvicorn log level")
    hub_p.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="Disable token authentication (for isolated local test harnesses only)",
    )
    hub_p.set_defaults(func=_cmd_hub)
