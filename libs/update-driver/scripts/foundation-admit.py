"""Fixed release-aware admission, imported only from the verified source closure."""

from pathlib import Path
import sys

SOURCE = Path(__file__).absolute().parent.parent
sys.path[:0] = [
    str(SOURCE / "src"), str(SOURCE.parent / "agent-procutil" / "src"),
    str(SOURCE.parent / "single-instance-lease" / "src"),
    str(SOURCE.parent / "zdd" / "src"),
]

from update_driver.foundation_admission import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
