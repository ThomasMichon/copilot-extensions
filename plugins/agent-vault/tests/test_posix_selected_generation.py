"""Native POSIX management verifies generation identity, not unit activity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import venv

import pytest


PLUGIN = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt", reason="native POSIX service management")


def _function(name: str) -> str:
    source = (PLUGIN / "scripts/install.sh").read_text(encoding="utf-8")
    subshell = name in ("_active_vault_python", "_prepare_vault_directory_macos")
    opening, closing = (r"\(", r"\)") if subshell else (r"\{", r"\}")
    match = re.search(rf"^{name}\(\) {opening}.*?^{closing}", source, re.M | re.S)
    assert match is not None, name
    return match.group()


def _directory_admission() -> str:
    return (
        f"SCRIPT_DIR={shlex.quote(str(PLUGIN / 'scripts'))}\n"
        f"_vault_acl_python() {{ printf '%s\\n' {shlex.quote(sys.executable)}; }}\n"
        + _function("_vault_check_path_root") + "\n"
        + _function("_vault_unix_directory_owner_mode") + "\n"
        + _function("_prepare_vault_directory_macos") + "\n"
        + _function("_prepare_vault_directory") + "\n"
    )


def test_posix_generation_wait_preserves_fractional_timeout_and_rejects_oversized_input(
    tmp_path: Path,
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    calls = tmp_path / "python-calls"
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/sh\n"
        "printf '%s\\000' \"$@\" >> \"$ARGS_FILE\"\n"
        "printf '\\000' >> \"$ARGS_FILE\"\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    long_timeout = "9" * 33
    script = tmp_path / "generation.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"INSTALL_DIR={shlex.quote(str(tmp_path))}; RUN_DIR=\"$INSTALL_DIR/run\"\n"
        "SOCKET_PATH=\"$RUN_DIR/socket\"; PIPE_PATH=\"$RUN_DIR/pipe\"\n"
        "PID_FILE=\"$RUN_DIR/pid\"; LOG_FILE=\"$RUN_DIR/log\"\n"
        "SERVICE_SUFFIX=; INSTALLATION_ID=fixture\n"
        + _function("_vault_selected_generation")
        + "\n_vault_selected_generation \"$PYTHON\" ready 120\n"
        "_vault_selected_generation \"$PYTHON\" ready 0.5\n"
        "_vault_selected_generation \"$PYTHON\" ready\n"
        + f"if _vault_selected_generation \"$PYTHON\" ready {long_timeout}; then exit 9; "
        "else [[ $? == 2 ]]; fi\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [bash, str(script)], capture_output=True, text=True, timeout=10,
        env={**os.environ, "ARGS_FILE": str(calls), "PYTHON": str(python)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr.splitlines() == [
        "Selected Vault generation readiness timeout is invalid",
    ]
    records = [record for record in calls.read_bytes().split(b"\0\0") if record]
    invocations = [record.split(b"\0") for record in records]
    assert [arguments[-2:] for arguments in invocations] == [
        [b"ready", b"120"],
        [b"ready", b"0.5"],
        [b"ready", b"300"],
    ]


def test_posix_embedded_generation_probe_rejects_long_timeout_before_conversion() -> None:
    source = _function("_vault_selected_generation")
    start_marker = "# BEGIN selected-generation-argument-validation\n"
    end_marker = "# END selected-generation-argument-validation"
    start = source.index(start_marker) + len(start_marker)
    end = source.index(end_marker, start)
    validation = source[start:end].strip()
    code = (
        "import sys\n"
        "def float(_value):\n    raise RuntimeError('timeout was converted')\n"
        + validation
    )
    result = subprocess.run(
        [sys.executable, "-c", code, "root", "ready", "9" * 10_000],
        capture_output=True, text=True, timeout=5,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "timeout is invalid" in result.stderr


def test_posix_embedded_generation_probe_accepts_fractional_timeout() -> None:
    source = _function("_vault_selected_generation")
    start_marker = "# BEGIN selected-generation-argument-validation\n"
    end_marker = "# END selected-generation-argument-validation"
    start = source.index(start_marker) + len(start_marker)
    end = source.index(end_marker, start)
    validation = source[start:end].strip()
    code = "import sys\n" + validation + "\nprint(timeout)\n"
    result = subprocess.run(
        [sys.executable, "-c", code, "root", "ready", "0.5"],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "0.5\n"


@pytest.mark.parametrize("timeout", ["301", "300.5", "-0.5", "nan", "1e999"])
def test_posix_embedded_generation_probe_rejects_invalid_float_timeout(
    timeout: str,
) -> None:
    source = _function("_vault_selected_generation")
    start_marker = "# BEGIN selected-generation-argument-validation\n"
    end_marker = "# END selected-generation-argument-validation"
    start = source.index(start_marker) + len(start_marker)
    end = source.index(end_marker, start)
    validation = source[start:end].strip()
    code = "import sys\n" + validation
    result = subprocess.run(
        [sys.executable, "-c", code, "root", "ready", timeout],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "timeout is invalid" in result.stderr


@pytest.mark.parametrize(
    "before,after,manager,expected,starts",
    [(0, 0, 0, 0, 0), (1, 0, 0, 0, 1), (1, 1, 0, 1, 1),
     (2, 0, 0, 1, 0), (3, 0, 0, 1, 0), (1, 0, 7, 7, 1)],
)
def test_posix_start_does_not_certify_an_old_active_unit(
    tmp_path: Path, before: int, after: int, manager: int, expected: int, starts: int,
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    units = tmp_path / "units"
    units.mkdir()
    (units / "fixture.service").write_text("retained unit", encoding="utf-8")
    calls = tmp_path / "calls"
    script = tmp_path / "start.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"UNIT_DIR={shlex.quote(str(units))}; SYSTEMD_UNIT=fixture.service\n"
        f"RUN_DIR={shlex.quote(str(tmp_path.resolve() / 'run'))}\n"
        f"CALLS={shlex.quote(str(calls))}; checks=0\n"
        "_active_vault_python() { printf '%s\\n' selected-python; }\n"
        f"systemctl() {{ printf '%s\\n' \"$*\" >> \"$CALLS\"; return {manager}; }}\n"
        "_vault_selected_generation() {\n"
        " [[ \"$1\" == selected-python ]] || return 9\n"
        " checks=$((checks+1)); if [[ \"$checks\" == 1 ]]; then\n"
        f"  [[ \"$2\" == ready && \"$3\" == 0 ]] || return 9; return {before}; fi\n"
        " [[ \"$2\" == ready ]] || return 9\n"
        f" return {after}\n"
        "}\n_install_service() {\n"
        " [[ \"$LINK_PYTHON\" == selected-python && \"$NO_SERVICE\" == 0 ]] || return 9\n"
        " systemctl --user restart \"$SYSTEMD_UNIT\" || return \"$?\"\n"
        " _vault_selected_generation \"$LINK_PYTHON\" ready\n"
        "}\n_fail() { printf '%s\\n' \"$1\" >&2; }\n_ok() { printf '%s\\n' \"$1\"; }\n"
        + _directory_admission() + _function("do_start") + "\ndo_start\n",
        encoding="utf-8",
    )
    result = subprocess.run([bash, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == expected, result.stdout + result.stderr
    observed = calls.read_text().splitlines() if calls.exists() else []
    assert observed == ["--user restart fixture.service"] * starts
    assert (units / "fixture.service").read_text() == "retained unit"
    if expected:
        assert "generation is ready" not in result.stdout


def test_posix_management_resolver_is_read_only_and_caller_scoped(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    root = tmp_path / "runtime"
    (root / "bin").mkdir(parents=True)
    resolver = root / "bin/resolve-runtime.sh"
    resolver.write_text(
        '[[ "$AGENT_RT_RESOLVE_TRACE_MODE" == read-only ]] || return 9\n'
        "AGENT_RT_PY=selected-python\n", encoding="utf-8",
    )
    script = tmp_path / "resolve.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"INSTALL_DIR={shlex.quote(str(root))}; LINK_PYTHON=unbuilt-python\n"
        "AGENT_RT_ROOT=retained-root; AGENT_RT_RESOLVE_TRACE_MODE=retained-mode\n"
        + _function("_active_vault_python")
        + '\nselected="$(_active_vault_python)"\n'
        '[[ "$selected" == selected-python && "$AGENT_RT_ROOT" == retained-root'
        ' && "$AGENT_RT_RESOLVE_TRACE_MODE" == retained-mode ]]\n',
        encoding="utf-8",
    )
    before = resolver.read_bytes()
    result = subprocess.run([bash, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert resolver.read_bytes() == before


def test_posix_replacement_stays_under_the_unit_stop_lifecycle(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    units = tmp_path / "units"
    units.mkdir()
    (units / "fixture.service").write_text("retained unit", encoding="utf-8")
    calls = tmp_path / "calls"
    script = tmp_path / "lifecycle.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"UNIT_DIR={shlex.quote(str(units))}; SYSTEMD_UNIT=fixture.service\n"
        f"RUN_DIR={shlex.quote(str(tmp_path.resolve() / 'run'))}\n"
        f"CALLS={shlex.quote(str(calls))}; managed=older\n"
        "_active_vault_python() { printf '%s\\n' selected-python; }\n"
        "systemctl() {\n"
        " printf '%s\\n' \"$*\" >> \"$CALLS\"\n"
        " case \"$2\" in restart) managed=current;; stop) managed=absent;;\n"
        " is-active) [[ \"$managed\" != absent ]];; *) return 9;; esac\n"
        "}\n"
        "_vault_selected_generation() {\n"
        " [[ \"$1\" == selected-python && \"$2\" == ready ]] || return 9\n"
        " [[ \"$managed\" == current ]]\n"
        "}\n"
        "_install_service() {\n"
        " [[ \"$LINK_PYTHON\" == selected-python && \"$NO_SERVICE\" == 0 ]] || return 9\n"
        " systemctl --user restart \"$SYSTEMD_UNIT\"\n"
        " _vault_selected_generation \"$LINK_PYTHON\" ready\n"
        "}\n"
        "_fail() { printf '%s\\n' \"$1\" >&2; }\n_ok() { :; }; _skip() { :; }\n"
        + _directory_admission() + _function("do_start") + "\n" + _function("do_stop")
        + "\ndo_start\n[[ \"$managed\" == current ]]\ndo_stop\n[[ \"$managed\" == absent ]]\n",
        encoding="utf-8",
    )
    result = subprocess.run([bash, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.read_text().splitlines() == [
        "--user restart fixture.service", "--user is-active fixture.service", "--user stop fixture.service",
    ]


def test_posix_start_resolves_and_publishes_only_after_an_overlapping_update(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None and shutil.which("flock") is not None
    source = (PLUGIN / "scripts/install.sh").read_text(encoding="utf-8")
    lock_start = source.index("# === install-transaction lock (fail-closed) ===")
    lock_end = source.index("# === end install-transaction lock ===", lock_start)
    lock = source[lock_start:lock_end]
    admission_start = source.index('case "$ACTION:${DRY_RUN:-0}" in')
    admission = source[admission_start:source.index('\ncase "$ACTION" in', admission_start)]
    root = tmp_path.resolve() / "runtime"
    root.mkdir(mode=0o700)
    marker = root / "current-version"
    marker.write_text("older", encoding="utf-8")
    unit = root / "fixture.service"
    unit.write_text("older", encoding="utf-8")
    common = (
        "set -euo pipefail\n"
        f"INSTALL_DIR={shlex.quote(str(root))}; UNIT_DIR=\"$INSTALL_DIR\"; SYSTEMD_UNIT=fixture.service\n"
        'RUN_DIR="$INSTALL_DIR/run"; NO_SERVICE=0\n'
        f"FIXTURE={shlex.quote(str(tmp_path))}; COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC=10\n"
        "_fail() { printf '%s\\n' \"$1\" >&2; }\n_ok() { :; }\nsystemctl() { return 9; }\n"
        + _directory_admission() + _function("_prepare_service_installation") + "\n" + lock + "\n"
    )
    updater = tmp_path / "update.sh"
    updater.write_text(
        common + "ACTION=update\n" + admission
        + '\n: > "$FIXTURE/update-held"\n'
        'deadline=$((SECONDS+8))\n'
        'while [[ ! -f "$FIXTURE/release-update" ]]; do\n'
        ' [[ "$SECONDS" -lt "$deadline" ]] || exit 9; sleep 0.01\n'
        'done\nprintf newer > "$INSTALL_DIR/current-version"\n',
        encoding="utf-8",
    )
    starter = tmp_path / "start.sh"
    starter.write_text(
        common + "ACTION=start\n"
        'flock() { : > "$FIXTURE/start-waiting"; command flock "$@"; }\n'
        + admission + "\n"
        '_active_vault_python() { : > "$FIXTURE/start-resolved"; cat "$INSTALL_DIR/current-version"; }\n'
        '_vault_selected_generation() { return 1; }\n'
        '_install_service() { printf "%s" "$LINK_PYTHON" > "$UNIT_DIR/$SYSTEMD_UNIT"; }\n'
        + _function("do_start") + "\ndo_start\n",
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment.pop("COPILOT_EXT_NO_FLOCK", None)
    children: list[subprocess.Popen[str]] = []

    def await_file(path: Path) -> None:
        deadline = time.monotonic() + 5
        while not path.exists():
            assert all(child.poll() is None for child in children), "transaction exited before admission"
            assert time.monotonic() < deadline, "transaction did not reach its admission boundary"
            time.sleep(0.01)

    try:
        children.append(subprocess.Popen(
            [bash, str(updater)], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
        await_file(tmp_path / "update-held")
        children.append(subprocess.Popen(
            [bash, str(starter)], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
        await_file(tmp_path / "start-waiting")
        assert not (tmp_path / "start-resolved").exists()
        assert unit.read_text() == "older"
        (tmp_path / "release-update").touch()
        for child in children:
            stdout, stderr = child.communicate(timeout=12)
            assert child.returncode == 0, stdout + stderr
        assert (tmp_path / "start-resolved").exists()
        assert marker.read_text() == unit.read_text() == "newer"
    finally:
        (tmp_path / "release-update").touch(exist_ok=True)
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.communicate(timeout=5)


@pytest.mark.parametrize(
    "mode,ready,selected,expected,staged,delayed",
    [("ready", False, True, 1, False, False), ("ready", True, True, 0, False, False),
     ("ready", True, False, 3, False, False), ("ready", True, True, 0, True, False),
     ("ready", False, True, 0, False, True)],
)
def test_posix_generation_probe_uses_the_selected_isolated_runtime(
    tmp_path: Path, mode: str, ready: bool, selected: bool, expected: int, staged: bool,
    delayed: bool,
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    root = tmp_path / "runtime"
    runtime = root / "versions/current"
    venv.EnvBuilder(with_pip=False).create(runtime)
    python = runtime / "bin/python"
    site = next((runtime / "lib").glob("python*/site-packages"))
    package = site / "agent_vault"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    report = tmp_path / "observed.json"
    project = tmp_path / "project"
    project.mkdir()
    (project / "agent_vault.py").write_text("raise AssertionError('cwd import')\n", encoding="utf-8")
    (package / "configuration.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def service_configuration_snapshot(project):\n"
        " path=Path(os.environ.get('AGENT_VAULT_CONFIG',project+'/native.json')).absolute()\n"
        " return {'root':project,'config':str(path),'native_default_owner':'1'}\n",
        encoding="utf-8",
    )
    (package / "config.py").write_text(
        "import json,os,pathlib,sys\n"
        "def bind_service_configuration(root, *, native_default=False):\n"
        f" pathlib.Path({str(report)!r}).write_text(json.dumps({{"
        "'root':root,'native':native_default,'prefix':sys.prefix,"
        "'home':os.environ.get('AGENT_VAULT_HOME'),"
        "'runtime':os.environ.get('AGENT_RT_ROOT'),"
        "'cwd':os.getcwd(),'staged':os.environ.get('COPILOT_PLUGIN_STAGED_FROM'),"
        "'config':os.environ.get('AGENT_VAULT_CONFIG'),"
        "'port':os.environ.get('AGENT_VAULT_PORT')}))\n",
        encoding="utf-8",
    )
    (package / "service.py").write_text("def run_dir(): return 'fixture'\n", encoding="utf-8")
    if delayed:
        generation_source = (
            "import time\n"
            "now = [0.0]\n"
            "time.monotonic = lambda: now[0]\n"
            "time.sleep = lambda seconds: now.__setitem__(0, now[0] + 30.0)\n"
            "def endpoint_health(endpoint): return {'accepting_work': now[0] >= 120.0}\n"
            "def same_generation(status): return status is not None and status.get('accepting_work') is True\n"
        )
    else:
        generation_source = (
            f"def endpoint_health(endpoint): return {{'accepting_work':{ready!r}}}\n"
            f"def same_generation(status): return {ready!r}\n"
        )
    (package / "service_generation.py").write_text(
        "def read_endpoint(root): return root\n"
        f"def selected(): return {selected!r}\n"
        + generation_source,
        encoding="utf-8",
    )
    suffix = (
        "set -euo pipefail\n"
        f"INSTALL_DIR={shlex.quote(str(root))}; RUN_DIR=\"$INSTALL_DIR/run\"\n"
        "SOCKET_PATH=fixture; PIPE_PATH=fixture; PID_FILE=fixture; LOG_FILE=fixture\n"
        "SERVICE_SUFFIX=fixture; INSTALLATION_ID=fixture\n"
        f"COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT={shlex.quote(str(project))}\n"
        + _function("_vault_selected_generation")
        + f"\n_vault_selected_generation {shlex.quote(str(python))} {mode}"
        + ("\n" if delayed else " 0\n")
    )
    script = tmp_path / "probe.sh"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    payload = home / ".copilot/installed-plugins/example/agent-vault"
    if staged:
        scripts = payload / "scripts"
        scripts.mkdir(parents=True)
        (payload / "plugin.json").write_text('{"name":"agent-vault"}', encoding="utf-8")
        shutil.copyfile(PLUGIN / "pyproject.toml", payload / "pyproject.toml")
        shutil.copyfile(PLUGIN / "scripts/vault_linux_install_path.py", scripts / "vault_linux_install_path.py")
        (project / "native.json").write_text('{"enabled":true}', encoding="utf-8")
        (scripts / "runtime-activation.sh").write_text(
            'vault_bootstrap_python() { printf \'%s\\n\' "$FIXTURE_PYTHON"; }\n'
            "vault_runtime_activation() {\n"
            ' "$FIXTURE_PYTHON" -I -c \'import json,os; '
            'assert json.load(open(os.environ["AGENT_VAULT_CONFIG"]))["enabled"] is True\'\n'
            "}\n", encoding="utf-8",
        )
        source = (PLUGIN / "scripts/install.sh").read_text(encoding="utf-8")
        prefix = source[:source.index("# === install-contract:v4 smoke seam")]
        prefix = prefix.replace('. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"', ":")
        script = scripts / "install.sh"
        script.write_text(
            prefix + '[[ "$(umask)" =~ ^0*2$ ]] || exit 91\n'
            + _function("_vault_initialize_paths") + "\n_vault_initialize_paths\n"
            + f'[[ "$INSTALL_DIR" == {shlex.quote(str(home / "relative-vault"))} ]] || exit 92\n'
            + suffix, encoding="utf-8",
        )
    else:
        script.write_text(suffix, encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    for name in (
        "AGENT_VAULT_CONFIG", "COPILOT_PLUGIN_INSTALL_STAGED", "COPILOT_PLUGIN_STAGED_FROM",
        "COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT",
    ):
        environment.pop(name, None)
    environment["PYTHONPATH"] = str(project)
    environment["AGENT_RT_ROOT"] = str(project)
    if staged:
        environment.update({
            "HOME": f"{home.parent}//{home.name}/", "AGENT_VAULT_CONFIG": "native.json", "FIXTURE_PYTHON": str(python),
        })
    command = [bash, str(script), "start"]
    if staged:
        command = [bash, "-c", 'umask 002; exec "$@"', "_", *command, "--install-dir", "relative-vault"]
    result = subprocess.run(
        command, cwd=project, env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert json.loads(report.read_text()) == {
        "root": str(project), "native": True, "prefix": str(runtime), "home": str(root),
        "config": str(project / "native.json"), "port": "0", "runtime": str(root),
        "cwd": str(home if staged else project), "staged": str(payload) if staged else None,
    }
