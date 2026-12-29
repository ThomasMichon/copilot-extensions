"""The standalone Linux hook can release its own writer lease on termination."""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PROGRAM = """
import signal
import atexit
import sys
from pathlib import Path

scripts, suite, mode = sys.argv[1:]
sys.path.insert(0, scripts)
from hook_runtime import _follow_lease, _writer_identity

def existing(signum, frame):
    print("existing handler", flush=True)

signal.signal(signal.SIGTERM, existing if mode == "custom" else signal.SIG_DFL)
_writer_identity().install_linux_writer_shutdown()
if mode == "fallback-registration":
    from nudge_status import _hook_runtime
    fallback = _hook_runtime()
    assert fallback._writer_identity() is not _writer_identity()
    _follow_lease = fallback._follow_lease

def confirm_lease():
    leases = list((Path(suite) / "footprint-writers").iterdir())
    assert len(leases) == 1 and leases[0].is_file()
    print("lease held", flush=True)

if mode in {"during-registration", "fallback-registration"}:
    register = atexit.register
    def interrupt(callback):
        confirm_lease()
        signal.raise_signal(signal.SIGTERM)
        return register(callback)
    atexit.register = interrupt

assert _follow_lease(Path(suite)) is True
assert not mode.endswith("registration"), "pending termination should run after lease acquisition"
confirm_lease()
if mode == "during-cleanup":
    unlink = Path.unlink
    def interrupt_unlink(path, *args, **kwargs):
        if path.parent.name == "footprint-writers":
            signal.raise_signal(signal.SIGTERM)
        return unlink(path, *args, **kwargs)
    Path.unlink = interrupt_unlink
else:
    signal.raise_signal(signal.SIGTERM)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGTERM and owner-only writer lease")
@pytest.mark.parametrize("mode", [
    "default", "during-registration", "fallback-registration", "during-cleanup", "custom",
])
def test_linux_sigterm_settles_only_the_hook_lease(tmp_path: Path, mode: str) -> None:
    suite = tmp_path / ".copilot-extensions"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", PROGRAM, str(SCRIPTS), str(suite), mode],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if mode != "custom":
        assert result.returncode == -signal.SIGTERM, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["lease held"]
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["lease held", "existing handler"]
    assert list((suite / "footprint-writers").iterdir()) == []
