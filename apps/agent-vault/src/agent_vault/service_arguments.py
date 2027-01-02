"""Service arguments and explicit native configuration-source binding."""

from __future__ import annotations

import argparse
import sys

from . import config
from .configuration import runtime_enabled


def parse_service_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agent Vault Service")
    parser.add_argument("--foreground", action="store_true", help="Run in foreground")
    parser.add_argument("--persistent", action="store_true", help="Disable inactivity timeout")
    parser.add_argument(
        "--configuration-root",
        help="Native configuration source captured by the launcher; independent of service state cwd",
    )
    parser.add_argument("--native-default-owner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--tcp-port",
        type=int,
        default=None,
        help="TCP listener port (must be 0 for OS-assigned loopback port; static ports are not supported)",
    )
    parser.add_argument("--ping", action="store_true", help="Check if service is running")
    parser.add_argument("--stop", action="store_true", help="Stop running service")
    parser.add_argument("--ensure-selected", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--cooperative-only", action="store_true",
        help="Check the existing selected Vault without starting or replacing a service",
    )
    parser.add_argument(
        "--export-handoff", action="store_true",
        help=(
            "Drain-safe cutover (#743): if a daemon is running and reachable "
            "over an owner-gated local transport, print its unlocked-state "
            "handoff payload as one line of JSON to stdout (empty output, exit "
            "0, when there is nothing to hand off -- never raises). Installer-"
            "internal; piped straight into the successor's --handoff-stdin, "
            "never written to disk."
        ),
    )
    parser.add_argument(
        "--handoff-stdin", action="store_true",
        help=(
            "Drain-safe cutover (#743): accept a JSON handoff payload -- via "
            "the AGENT_VAULT_HANDOFF_JSON env var (the systemd-managed "
            "restart path) or, failing that, stdin (the direct-invocation "
            "path) -- and warm this generation with it before serving -- no "
            "re-unlock. Consumed before detaching and applied by the admitted "
            "resident; never touches disk, never logged."
        ),
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose logging")
    args = parser.parse_args()
    if args.tcp_port is not None and args.tcp_port != 0:
        parser.error("--tcp-port must be 0 (dynamic loopback port); static ports are not supported")
    if args.native_default_owner and args.configuration_root is None:
        parser.error("--native-default-owner requires --configuration-root")
    if args.cooperative_only and (
        args.ping or args.stop or args.export_handoff or args.handoff_stdin
        or args.ensure_selected or args.tcp_port is not None
    ):
        parser.error("--cooperative-only cannot be combined with other service actions or a listener port")
    if args.configuration_root is not None:
        config.bind_service_configuration(
            args.configuration_root, native_default=args.native_default_owner,
        )
        read_only = args.ping or args.cooperative_only
        if not (read_only or args.stop or args.export_handoff) and not runtime_enabled():
            parser.error('Agent Vault is inactive; runtime activation requires enabled=true')
    return args


def report_health(*, cooperative_only: bool = False) -> int:
    if cooperative_only:
        from .service_cooperative_readiness import check
        from .serving_context import ServingContextError

        try:
            check()
        except ServingContextError as error:
            print(f"Vault cooperative readiness refused ({error.code}): {error}", file=sys.stderr)
            return 1
        print("Selected Vault already serving from a verified cache-capable owner; no transition performed")
        return 0
    from .service import send_command

    response = send_command({"action": "ping"})
    if response and response.get("ok"):
        print(
            f"Vault service running - PID {response['pid']}, "
            f"TTL {response['ttl']}s, {response['cached']} cached entries, "
            f"cli={response['cli']}"
        )
        return 0
    print("Vault service not running")
    return 1
