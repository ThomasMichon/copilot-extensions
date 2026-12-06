"""Read-only POSIX process inventory for orphan-launcher inspection."""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import sys
from typing import Any


def enumerate_launcher_shells_posix(
    proc: Path, *, boot_time: Callable[[], float | None],
) -> list[dict[str, Any]] | None:
    """Include every process so launcher checks can trace controlling ancestors."""
    try:
        entries = [e for e in proc.iterdir() if e.name.isdigit()]
    except OSError:
        return None
    clk = 100
    if sys.platform != "win32":
        try:
            clk = os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError):
            pass
    boot = boot_time()
    procs: list[dict[str, Any]] = []
    for entry in entries:
        pid = int(entry.name)
        try:
            comm = (entry / "comm").read_text(errors="ignore").strip().lower()
        except OSError:
            continue
        try:
            cmdline = (
                (entry / "cmdline")
                .read_bytes()
                .replace(b"\x00", b" ")
                .decode(errors="ignore")
                .strip()
            )
        except OSError:
            cmdline = ""
        ppid, sid, start_ticks = -1, -1, None
        try:
            stat = (entry / "stat").read_text(errors="ignore")
            rparen = stat.rfind(")")
            rest = stat[rparen + 1 :].split()
            # After comm: state(0) ppid(1) pgrp(2) session(3) ... starttime(19).
            ppid = int(rest[1])
            sid = int(rest[3])
            start_ticks = int(rest[19])
        except (OSError, IndexError, ValueError):
            pass
        create_epoch = boot + (start_ticks / clk) if (boot and start_ticks is not None) else None
        procs.append({
            "pid": pid, "ppid": ppid, "name": comm, "cmdline": cmdline,
            "create_epoch": create_epoch, "session_id": sid,
        })
    return procs
