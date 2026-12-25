"""The SSH service's internal foreground container/host entry point."""

import argparse
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

from . import __version__

if TYPE_CHECKING:
    from .config import ServiceConfig
    from .local_control import LocalControl

async def _foreground(
    config: "ServiceConfig",
    *,
    lifecycle: "LocalControl | None" = None,
    readiness_file: Path | None = None,
) -> int:
    from agent_procutil.daemon_instances import admit_daemon_instance

    with admit_daemon_instance(
        "agent-ssh-service", source=__file__, purpose="production",
        runtime_root=Path(os.path.abspath(config.to_dict()["data_dir"])),
    ):
        from .native_receiver import NativeReceiverConfig

        if isinstance(config, NativeReceiverConfig):
            from .native_receiver import run as run_receiver

            await run_receiver(config, lifecycle=lifecycle)
            return 0
        from .hosting import UnsettledRelay, run

        try:
            if lifecycle is None and readiness_file is None:
                await run(config)
            elif lifecycle is None:
                await run(config, readiness_file=readiness_file)
            elif readiness_file is None:
                await run(config, lifecycle=lifecycle)
            else:
                await run(config, lifecycle=lifecycle, readiness_file=readiness_file)
            return 0
        except UnsettledRelay as unsettled:
            print("agent-ssh-service: native-relay-cleanup-unconfirmed; "
                  "foreground custody and writer lease retained", file=sys.stderr)
            await unsettled.settle()
            return 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in {"__source-start", "__local-serve", "__local-stop"}:
        from .source_start import dispatch

        try:
            return dispatch(argv)
        except (OSError, ValueError, RuntimeError) as error:
            from .config import SSHServiceError

            diagnostic = str(error) if isinstance(error, SSHServiceError) or str(error) == (
                "installed-Source-provider-unsupported"
            ) else type(error).__name__
            print("agent-ssh-service: " + diagnostic, file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--readiness-file", type=Path, default=None)
    parser.add_argument("--check-ready", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.check_ready is not None:
        from .hosting import check_readiness

        return 0 if check_readiness(args.check_ready) else 1
    if args.config is None:
        parser.error("--config is required unless --check-ready is supplied")
    import asyncio
    import sqlite3
    import subprocess

    from fleet_manager.gateway_service_channel import TransportError
    from fleet_manager.planning import PlanError
    from single_instance_lease import AlreadyRunningError

    from .config import ServiceConfig, SSHServiceError
    try:
        if args.readiness_file is not None:
            from .hosting import invalidate_readiness

            invalidate_readiness(args.readiness_file, create=False)
        loaded = ServiceConfig.load(args.config)
        if args.data_dir is not None:
            raw_config = loaded.to_dict()
            raw_config["data_dir"] = str(args.data_dir)
            loaded = ServiceConfig.from_dict(raw_config)
        return asyncio.run(
            _foreground(loaded, readiness_file=args.readiness_file)
        )
    except (OSError, PlanError, SSHServiceError, TransportError,
            AlreadyRunningError, sqlite3.Error, subprocess.SubprocessError, RuntimeError) as exc:
        print("agent-ssh-service: " + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
