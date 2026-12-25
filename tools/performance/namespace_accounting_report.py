"""Report namespace collector snapshots from a bounded, supplied JSONL export."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import BinaryIO

MAX_BYTES = 8 * 1024 * 1024
MAX_LINE = 64 * 1024
MAX_RECORDS = 20_000
MAX_SCOPES = 256
_MAX_COUNT = (1 << 63) - 1
_EVENTS = ("reader_cpu_observation", "reader_cpu_sample_completed")
_COUNTS = (
    "completed", "succeeded", "failed", "wall_known", "wall_unknown",
    "thread_cpu_known", "thread_cpu_unknown",
)


@dataclass
class Scope:
    snapshot: dict[str, int | float | None]
    stamp: int
    issues: bool
    conflict: bool = False


@dataclass
class Report:
    scopes: dict[tuple[str, str], Scope] = field(default_factory=dict)
    invalid: int = 0
    limited: bool = False

    def observe(self, event: object, *, since: int, until: int) -> None:
        if not isinstance(event, dict) or event.get("event") not in _EVENTS:
            return
        if event.get("plugin") != "agent-bridge" or event.get("role") != "namespace-list":
            return
        stamp = event.get("ts")
        if type(stamp) is not int or stamp < 0:
            self.invalid += 1
            return
        if not since <= stamp < until:
            return
        try:
            namespace, epoch, snapshot, issues = _decode(event)
        except ValueError:
            self.invalid += 1
            return
        key = namespace, epoch
        previous = self.scopes.get(key)
        if previous is None:
            if len(self.scopes) >= MAX_SCOPES:
                self.limited = True
                return
            self.scopes[key] = Scope(snapshot, stamp, issues)
        else:
            previous.issues |= issues
            completed = snapshot["completed"]
            last_completed = previous.snapshot["completed"]
            assert isinstance(completed, int) and isinstance(last_completed, int)
            if completed > last_completed:
                previous.snapshot = snapshot
                previous.stamp = stamp
                previous.conflict = False
            elif completed == last_completed:
                previous.conflict |= previous.snapshot != snapshot
                previous.stamp = min(previous.stamp, stamp)

    def result(self, since: int, until: int) -> dict[str, object]:
        rows = [
            {
                "namespace": namespace,
                "epoch": epoch,
                "first_seen_at_ms": scope.stamp,
                "collector": None if scope.conflict else scope.snapshot,
                "coverage": "unavailable" if scope.conflict else "observed_lower_bound",
                "producer_issues": scope.issues,
            }
            for (namespace, epoch), scope in sorted(self.scopes.items())
        ]
        return {
            "schema": "agent.namespace-accounting-report.v1",
            "since_ms": since,
            "until_ms": until,
            "invalid_records": self.invalid,
            "limited": self.limited,
            "epochs": rows,
        }


def _decode(
    event: dict[object, object],
) -> tuple[str, str, dict[str, int | float | None], bool]:
    namespace, collector = event.get("namespace"), event.get("collector")
    if not isinstance(namespace, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", namespace):
        raise ValueError("invalid namespace")
    if not isinstance(collector, dict) or collector.get("coverage") != "observed_lower_bound":
        raise ValueError("invalid collector")
    epoch, issues = collector.get("epoch"), collector.get("issues")
    if not isinstance(epoch, str) or not re.fullmatch(r"[0-9a-f]{32}", epoch):
        raise ValueError("invalid epoch")
    if not isinstance(issues, list) or not all(isinstance(issue, str) for issue in issues):
        raise ValueError("invalid issues")
    counts: dict[str, int] = {}
    for key in _COUNTS:
        value = collector.get(key)
        if type(value) is not int or not 0 <= value <= _MAX_COUNT:
            raise ValueError("invalid count")
        counts[key] = value
    if counts["succeeded"] + counts["failed"] != counts["completed"]:
        raise ValueError("inconsistent attempt count")
    snapshot: dict[str, int | float | None] = {**counts}
    for cost in ("wall", "thread_cpu"):
        known, unknown = counts[f"{cost}_known"], counts[f"{cost}_unknown"]
        field_name = f"{cost}_seconds"
        if known + unknown != counts["completed"] or field_name not in collector:
            raise ValueError("inconsistent contribution count")
        value = collector[field_name]
        if (known == 0 and value is not None) or (
            known > 0 and (
                not isinstance(value, (int, float)) or isinstance(value, bool)
                or not math.isfinite(value) or value < 0
            )
        ):
            raise ValueError("invalid collector cost")
        snapshot[field_name] = value
    return namespace, epoch, snapshot, bool(issues)


def reduce_export(stream: BinaryIO, *, since: int, until: int) -> dict[str, object]:
    if not 0 <= since < until:
        raise ValueError("require 0 <= since < until")
    report = Report()
    remaining = MAX_BYTES
    for _ in range(MAX_RECORDS):
        limit = min(MAX_LINE, remaining)
        line = stream.readline(limit + 1)
        if not line:
            break
        if len(line) > limit or not line.endswith(b"\n"):
            report.limited = True
            break
        remaining -= len(line)
        try:
            report.observe(json.loads(line), since=since, until=until)
        except (ValueError, RecursionError, OverflowError):
            report.invalid += 1
    else:
        report.limited |= bool(stream.read(1))
    return report.result(since, until)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since-ms", type=int, required=True, help="inclusive event timestamp")
    parser.add_argument("--until-ms", type=int, required=True, help="exclusive event timestamp")
    args = parser.parse_args(argv)
    if not 0 <= args.since_ms < args.until_ms:
        parser.error("require 0 <= since < until")
    print(json.dumps(reduce_export(sys.stdin.buffer, since=args.since_ms, until=args.until_ms)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
