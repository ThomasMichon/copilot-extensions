"""The no-flock installer path uses only its prepared bootstrap interpreter."""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from test_install_completed_slot_admission import (
    _bash,
    _posix,
    _run_sh,
    _sh_quote,
    _sh_real_lock_harness,
)

pytestmark = pytest.mark.skipif(
    _bash() is None or os.name == "nt", reason="requires POSIX descriptor locking"
)

_NO_AMBIENT = """
export COPILOT_EXT_NO_FLOCK=1 COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC=1
unset COPILOT_EXT_NO_PYFLOCK
__install_lock_fd=""
__install_lock_link=""
python3() { echo AMBIENT >> "$EVENTS"; return 99; }
python() { echo AMBIENT >> "$EVENTS"; return 99; }
"""


def _assert_no_ambient(tmp_path: Path) -> None:
    assert "AMBIENT" not in (tmp_path / "events.txt").read_text(encoding="utf-8")


def test_no_flock_uses_prepared_interpreter_not_ambient_python(tmp_path: Path) -> None:
    action = (
        _NO_AMBIENT
        + f"BRIDGE_BOOTSTRAP_PYTHON={_sh_quote(_posix(sys.executable))}\n"
        + "rc=0; _enter_install_lock || rc=$?\n"
        + 'echo "RC=$rc FD=$__install_lock_fd"\n'
        + '[[ ! -e "$INSTALL_DIR/.install.lock.pid" ]]\n'
        + "_exit_install_lock\n"
    )
    result = _run_sh(_sh_real_lock_harness(tmp_path, action))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RC=0 FD=8" in result.stdout, result.stdout + result.stderr
    _assert_no_ambient(tmp_path)


@pytest.mark.parametrize("prepared", ["missing", "non-executable", "directory"])
def test_no_flock_missing_preparation_never_uses_ambient_or_pid_fallback(
    tmp_path: Path, prepared: str
) -> None:
    interpreter = tmp_path / "non-executable-python"
    if prepared == "non-executable":
        interpreter.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        interpreter.chmod(0o644)
    elif prepared == "directory":
        interpreter.mkdir()
    if prepared == "missing":
        selection = (
            "unset BRIDGE_BOOTSTRAP_PYTHON\n"
            "_initialize_bridge_bootstrap() { echo INSPECT >> \"$EVENTS\"; return 17; }\n"
        )
    else:
        selection = f"BRIDGE_BOOTSTRAP_PYTHON={_sh_quote(_posix(interpreter))}\n"
    action = (
        _NO_AMBIENT
        + selection
        + 'ln() { echo PID_FALLBACK >> "$EVENTS"; return 99; }\n'
        + "rc=0; _enter_install_lock || rc=$?\n"
        + 'echo "RC=$rc"\n'
    )
    result = _run_sh(_sh_real_lock_harness(tmp_path, action))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RC=1" in result.stdout, result.stdout + result.stderr
    assert "run explicit installer preparation" in result.stderr, result.stderr
    _assert_no_ambient(tmp_path)
    assert "PID_FALLBACK" not in (tmp_path / "events.txt").read_text(encoding="utf-8")
    assert not (tmp_path / "install" / ".install.lock").exists()


def test_no_flock_without_fcntl_retains_existing_pid_fallback(tmp_path: Path) -> None:
    interpreter = tmp_path / "no-fcntl-python"
    block_fcntl = """
import builtins
import os
import sys

original_import = builtins.__import__
def import_without_fcntl(name, *args, **kwargs):
    if name == "fcntl":
        with open(os.environ["EVENTS"], "a", encoding="utf-8") as events:
            events.write("NO_FCNTL\\n")
        raise ImportError("controlled fcntl absence")
    return original_import(name, *args, **kwargs)

builtins.__import__ = import_without_fcntl
exec(sys.argv.pop(1))
"""
    interpreter.write_text(
        '#!/bin/sh\n[ "$1" = -I ] && [ "$2" = -B ] && [ "$3" = -c ] || exit 99\n'
        'program="$4"\nshift 4\n'
        f"exec {_sh_quote(_posix(sys.executable))} -I -B -c "
        f'{_sh_quote(block_fcntl)} "$program" "$@"\n',
        encoding="utf-8",
    )
    interpreter.chmod(0o755)
    action = (
        _NO_AMBIENT
        + "export EVENTS\n"
        + f"BRIDGE_BOOTSTRAP_PYTHON={_sh_quote(_posix(interpreter))}\n"
        + "rc=0; _enter_install_lock || rc=$?\n"
        + 'echo "RC=$rc"\n'
        + '[[ -L "$INSTALL_DIR/.install.lock.pid" ]]\n'
        + "_exit_install_lock\n"
        + '[[ ! -e "$INSTALL_DIR/.install.lock.pid" ]]\n'
    )
    result = _run_sh(_sh_real_lock_harness(tmp_path, action))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RC=0" in result.stdout, result.stdout + result.stderr
    assert "NO_FCNTL" in (tmp_path / "events.txt").read_text(encoding="utf-8")
    _assert_no_ambient(tmp_path)
