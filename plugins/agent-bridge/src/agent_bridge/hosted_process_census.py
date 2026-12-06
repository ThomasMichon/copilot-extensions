"""One-read process census for hosted transport custody.

Retiring a hosted transport signals its child's whole tree, each process
bound to the identity it carried when the tree was enumerated. Reading the
ancestry in one pass and the start tokens in another would let a descendant
exit between the two reads and its pid be adopted by an unrelated process,
whose token the reap would then hold and signal. Here each process's parent,
process group and start token come from the same ``/proc/<pid>/stat`` read,
so a token can only ever describe the process that was seen as a member.

Linux only: elsewhere there is no ``/proc`` and the census is empty, leaving
the tree to the Host's own teardown as before.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class CensusEntry:
    """A process as observed in one ``/proc/<pid>/stat`` read."""

    ppid: int
    pgrp: int
    start: str


def parse_stat(raw: str) -> CensusEntry | None:
    """The census fields of one ``/proc/<pid>/stat`` line, ``None`` if malformed.

    ``comm`` is parenthesised and may contain spaces or parentheses, so the
    fields are counted after the last ``)``; the start token uses the same
    field and format as ``zdd.diagnostics.process_start_time``.
    """
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    rest = raw[rparen + 1:].split()
    if len(rest) < 20 or not rest[19].isdigit():
        return None
    try:
        return CensusEntry(ppid=int(rest[1]), pgrp=int(rest[2]), start=rest[19])
    except ValueError:
        return None


def snapshot() -> dict[int, CensusEntry]:
    """Every readable process, each from a single ``stat`` read.

    A process that exits mid-walk, or whose entry cannot be read, is left
    out: it is either gone or not this user's to signal. Empty off Linux or
    when ``/proc`` cannot be listed.
    """
    if not sys.platform.startswith("linux"):
        return {}
    try:
        names = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return {}
    processes: dict[int, CensusEntry] = {}
    for name in names:
        try:
            with open(f"/proc/{name}/stat", encoding="ascii", errors="replace") as handle:
                raw = handle.read()
        except OSError:
            continue
        entry = parse_stat(raw)
        if entry is not None:
            processes[int(name)] = entry
    return processes


def descendants(root: int, processes: dict[int, CensusEntry]) -> list[tuple[int, str]]:
    """``root``'s transitive children in ``processes``, shallow first, with tokens."""
    children: dict[int, list[int]] = {}
    for pid, entry in processes.items():
        children.setdefault(entry.ppid, []).append(pid)
    members: list[tuple[int, str]] = []
    seen = {root}
    frontier = [root]
    while frontier:
        parent = frontier.pop(0)
        for pid in sorted(children.get(parent, ())):
            if pid not in seen:
                seen.add(pid)
                members.append((pid, processes[pid].start))
                frontier.append(pid)
    return members
