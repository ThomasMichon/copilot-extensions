#!/usr/bin/env python3
"""Fail when ``agent-bridge`` or ``agent-dispatch`` ``core_v2`` violates state-machine boundaries."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from state_machine_boundaries import check  # noqa: E402


def main() -> int:
    violations = check(ROOT)
    for violation in violations:
        print(f"ERROR: {violation}")
    if violations:
        return 1
    print(
        "check-state-machine-boundaries: OK "
        "(bridge/dispatch core_v2 state-owner, quiescent-park, and isolation boundaries hold)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
