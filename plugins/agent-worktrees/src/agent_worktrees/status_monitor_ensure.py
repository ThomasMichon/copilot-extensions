"""``status-monitor-ensure``: the ordinary resident ensure boundary as a command.

Tool hooks that find the resident absent ask for this instead of spawning the
monitor themselves, so enablement, resident-recovery holds and single-active
ownership stay with the selected runtime. It never reaps.
"""

from __future__ import annotations

import argparse

from . import status_monitor_runtime


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    sub.add_parser(
        "status-monitor-ensure",
        help="Start the resident monitor if no current one is live (asked by "
        "tool hooks that found the resident absent; never reaps)",
    )


def cmd_status_monitor_ensure(args: argparse.Namespace) -> int:
    if not status_monitor_runtime._status_monitor_enabled():
        print("status-monitor: disabled for this test run -- skipped")
        return 0
    ensure = status_monitor_runtime._core_helper(
        "_ensure_status_monitor", status_monitor_runtime._ensure_status_monitor,
    )
    if ensure():
        print("status-monitor: current monitor live or started")
        return 0
    print("status-monitor: not started (recovery held or spawn failed)")
    return 1
