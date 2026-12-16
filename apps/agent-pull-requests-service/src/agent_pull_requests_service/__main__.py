"""Explicit standalone service commands; no installation or automatic activation."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    from . import local_client
    local_client.add_commands(commands)
    from . import filtered_client
    filtered_client.add_commands(commands)
    from . import evaluation_client
    evaluation_client.add_command(commands)
    from . import http_master
    http_master.add_command(commands)
    for operation in ("provision", "serve", "adopt-terminal", "adopt-snapshot-batches", "retire-stale-reminders"):
        command = commands.add_parser(operation)
        command.add_argument("--config", type=Path, required=True)
        if operation == "retire-stale-reminders":
            command.add_argument(
                "--dry-run",
                action="store_true",
                help="Validate subscriber constraints and report proposed removals without modifying storage",
            )
    health = commands.add_parser("ready", help="Read bounded-age passive local readiness")
    health.add_argument("--status", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == evaluation_client.COMMAND:
        return evaluation_client.run(args)
    if args.command in local_client.COMMANDS:
        return local_client.run(args)
    if args.command in filtered_client.COMMANDS:
        return filtered_client.run(args)
    try:
        if args.command == http_master.COMMAND:
            return http_master.run_command(args)
        from .hosting import ready, run

        if args.command == "ready":
            return 0 if ready(args.status) else 1
        from .local_config import load_service_config

        config = load_service_config(args.config)
        if args.command == "provision":
            native = config.root / "watch-subscriptions.json"
            if native.exists() or native.is_symlink():
                raise ValueError("native and replay state roots must be separate")
            config.provision()
        elif args.command == "adopt-snapshot-batches":
            from .local_config import LocalHostConfig
            from .snapshot_batch_transition import adopt as adopt_batches
            if not isinstance(config, LocalHostConfig):
                raise ValueError("snapshot batch transition requires the local repository profile")
            adopt_batches(config)
        elif args.command == "retire-stale-reminders":
            import json
            import time
            from agent_pull_requests.repository_stale_reminders import retire as retire_stale
            from single_instance_lease import SingleInstance
            from .local_config import LocalHostConfig
            if not isinstance(config, LocalHostConfig) or not config.stale_reminders_storage:
                raise ValueError("retire-stale-reminders requires a local profile with stale_reminders_storage")
            store = config.store()
            with SingleInstance(config.root, service="agent-pull-requests-watch"):
                outcome = retire_stale(
                    store,
                    lifecycle_checkpoint=lambda: None,
                    expires_at=int(time.time()) + config.operation_seconds,
                    dry_run=bool(args.dry_run),
                )
            print(json.dumps(outcome, allow_nan=False))
        elif args.command == "adopt-terminal":
            from .config import HostConfig
            from .terminal_transition import adopt

            if not isinstance(config, HostConfig):
                raise ValueError("retained transition requires the workspace host profile")
            adopt(config)
        else:
            asyncio.run(run(config))
        return 0
    except (Exception, KeyboardInterrupt) as error:
        # Operator-supplied references and provider errors can contain secrets.
        print(
            f"agent-pull-requests-service: {args.command} unavailable "
            f"({type(error).__name__}); state retained", file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
