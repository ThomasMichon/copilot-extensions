"""Tests that systemd user units avoid duplicate-coordinator crash loops."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
INSTALL_SH = PLUGIN / "scripts" / "install.sh"


def _shell_function(name: str) -> str:
    text = INSTALL_SH.read_text(encoding="utf-8")
    start = text.index(f"{name}() {{")
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unterminated shell function: {name}")


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="POSIX systemd installer",
)
def test_systemd_units_prevent_zdd_cutover_crash_loop(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    units = tmp_path / "units"
    bindir = tmp_path / "bin"
    state = tmp_path / "state"
    for directory in (runtime / "supervisors", units, bindir, state):
        directory.mkdir(parents=True)

    env_file = runtime / "supervisor.env"
    env_file.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    service_env = runtime / "service.env"
    service_env.write_text("", encoding="utf-8")

    fake_systemctl = bindir / "systemctl"
    fake_systemctl.write_text(
        '#!/bin/bash\nset -eu\nshift\nop="$1"; shift\nunit="${1:-}"\n'
        'echo "$op $unit" >> "$STATE/calls"\n'
        'case "$op" in\n'
        'is-enabled) echo enabled;;\n'
        'is-active) echo active;;\n'
        'daemon-reload|enable|reset-failed|restart|start|stop|disable) :;;\n'
        '*) exit 99;;\n'
        'esac\n',
        encoding="utf-8",
    )
    fake_systemctl.chmod(0o700)

    install_text = INSTALL_SH.read_text(encoding="utf-8")
    assert "RestartPreventExitStatus=2" in install_text

    functions = "\n".join(
        _shell_function(name)
        for name in (
            "_supervisor_audit",
            "_supervisor_action",
            "_supervisor_mode",
            "_supervisor_labels_configured",
            "_supervisor_env_for_unit",
            "_install_supervisor_unit",
            "_install_service",
        )
    )
    values = {
        "INSTALL_DIR": runtime,
        "UNIT_DIR": units,
        "ENV_FILE": service_env,
        "SUPERVISOR_PROFILE_DIR": runtime / "supervisors",
        "SUPERVISOR_ENV_FILE": env_file,
        "SUPERVISOR_UNIT": "agent-dispatch-supervisor.service",
        "SUPERVISOR_UNIT_BASE": "agent-dispatch-supervisor",
        "SYSTEMD_UNIT": "agent-dispatch.service",
        "SUPERVISOR_LAUNCHER": runtime / "launcher.sh",
        "SUPERVISOR_PATH": "/fixture/bin",
        "VENV_PYTHON": sys.executable,
        "PKG_SRC_DIR": PLUGIN / "src" / "agent_dispatch",
        "ACTION": "update",
        "SRC_VERSION": "1.2.3",
        "SUPERVISOR_AUDIT_CORRELATION": "123-456",
    }
    script = "\n".join(
        [
            "set -euo pipefail",
            '_warn() { echo "$*" >&2; }; _ok() { :; }; _skip() { :; }; _step() { :; }',
            "_require_actions() { :; }; _is_wsl() { return 1; }; NO_SERVICE=0",
            functions,
            *(f"{key}={shlex.quote(str(value))}" for key, value in values.items()),
            "_install_service --no-restart",
            '_install_supervisor_unit "$SUPERVISOR_UNIT" "$SUPERVISOR_ENV_FILE" primary',
        ]
    )
    result = subprocess.run(
        ["/bin/bash"],
        input=script,
        text=True,
        capture_output=True,
        timeout=20,
        env=dict(os.environ, STATE=str(state), PATH=f"{bindir}:/usr/bin:/bin"),
        check=False,
    )
    assert result.returncode == 0, result.stderr

    coord_unit = (units / "agent-dispatch.service").read_text(encoding="utf-8")
    sup_unit = (units / "agent-dispatch-supervisor.service").read_text(encoding="utf-8")
    calls = (state / "calls").read_text(encoding="utf-8").splitlines()

    assert "RestartPreventExitStatus=2" in coord_unit
    assert "reset-failed agent-dispatch.service" in calls
    assert "restart agent-dispatch.service" not in calls
    assert "After=network.target agent-dispatch.service" in sup_unit
    assert "Wants=agent-dispatch.service" not in sup_unit
