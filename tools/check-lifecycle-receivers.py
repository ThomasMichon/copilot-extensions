"""Fail when a declared application lifecycle step has no implemented receiver."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from lifecycle_receivers import check  # noqa: E402


def main() -> int:
    checked, failures = check(ROOT)
    if not checked:
        failures.append("no application-source roster entries were found")
    for failure in failures:
        print(f"ERROR: {failure}")
    if failures:
        return 1
    print(f"OK: {len(checked)} applications receive every declared lifecycle argument")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
