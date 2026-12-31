"""The accepted Dispatch installer prepares its declared helper before entering setup."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

import pytest

from update_driver import first_use


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX installer prerequisite entry")
@pytest.mark.parametrize("prepare_code", [0, 37])
def test_dispatch_prepares_declared_python_before_installer(area: Path, prepare_code: int) -> None:
    scripts = area / "payload" / "scripts"
    scripts.mkdir(parents=True)
    repository = Path(__file__).resolve().parents[3]
    shutil.copyfile(
        repository / "libs/installer-engine/bootstrap-uv.sh", scripts / "bootstrap-uv.sh",
    )
    (scripts / "installer-instance-python-version.txt").write_text(
        "cpython@3.11.18\n", encoding="utf-8",
    )
    tools = area / "tools"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$*" >>"$FIXTURE_UV_TRACE"
case "$1 ${2:-}" in
    '--version ') printf 'uv 0.12.6\\n' ;;
    'python install')
        test "$FIXTURE_PREPARE_CODE" = 0 || exit "$FIXTURE_PREPARE_CODE"
        : >"$FIXTURE_UV_READY"
        ;;
    'python find')
        test -f "$FIXTURE_UV_READY" || exit 29
        printf '%s\\n' "$FIXTURE_PYTHON"
        ;;
    *) exit 91 ;;
esac
""",
        encoding="utf-8",
    )
    uv.chmod(0o700)
    python = tools / "prepared-python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o700)
    entered = area / "installer-entered"
    (scripts / "install.sh").write_text(
        'printf "%s\\n" "$@" >"$FIXTURE_INSTALLER_ENTERED"\n'
        'test -f "$FIXTURE_UV_READY" || exit 29\n',
        encoding="utf-8",
    )
    trace = area / "uv-trace"
    environment = {
        **os.environ,
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "FIXTURE_UV_TRACE": str(trace), "FIXTURE_UV_READY": str(area / "uv-ready"),
        "FIXTURE_PYTHON": str(python), "FIXTURE_PREPARE_CODE": str(prepare_code),
        "FIXTURE_INSTALLER_ENTERED": str(entered),
    }

    assert first_use._run_installer(
        scripts.parent, area / "installation", str(area), environment, "provision",
        plugin_id="agent-dispatch",
    ) == prepare_code
    assert trace.read_text(encoding="utf-8").splitlines() == [
        "--version", "python install --no-bin --no-registry cpython@3.11.18",
        *(["python find --no-project --system --managed-python --no-python-downloads cpython@3.11.18"]
          if prepare_code == 0 else []),
    ]
    assert entered.exists() is (prepare_code == 0)
    if prepare_code == 0:
        assert entered.read_text(encoding="utf-8").splitlines() == [
            "provision", "--install-dir", str(area / "installation"),
        ]
