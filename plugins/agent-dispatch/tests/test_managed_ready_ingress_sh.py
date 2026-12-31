"""POSIX foreground gates with prepared applications and no coordinator effects."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

import pytest

from . import source_publication_fixture as fixture
from .test_managed_ready_ingress_ps1 import (
    ready_application_python as ready_application_python,
    ready_command_payload as ready_command_payload,
    prepared_managed_helper as prepared_managed_helper,
)


@pytest.mark.parametrize("materialized", [False, True], ids=["raw", "materialized"])
@pytest.mark.parametrize("scenario", [
    "ordinary", "readiness", "configuration", "missing-uv", "missing-provider",
    "archive-unavailable", "unsupported-emitter", "signal",
])
def test_posix_ready_gate_preserves_process_and_stream_ownership(
    tmp_path: Path, materialized: bool, scenario: str, ready_command_payload: Path,
    ready_application_python: Path, prepared_managed_helper: tuple[Path, Path, Path],
) -> None:
    shell = shutil.which("bash")
    if os.name == "nt" or shell is None:
        pytest.skip("This control requires native POSIX Bash")
    uv, _, managed_root = prepared_managed_helper
    env = fixture.environment(tmp_path)
    home = Path(env["HOME"])
    home.chmod(0o700)
    payload = tmp_path / "source/plugins/agent-dispatch"
    shutil.copytree(ready_command_payload, payload)
    scripts = payload / "scripts"
    if materialized:
        previous = sys.path[:]
        try:
            sys.path.insert(0, str(fixture.REPO / "tools"))
            import runpy

            owner = runpy.run_path(str(fixture.REPO / "tools/materialize_installer_engine.py"))
            for source, target in owner["derived_file_pairs"](
                fixture.REPO, payload.parents[1], copied_consumer=(fixture.PLUGIN, payload),
            ):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        finally:
            sys.path[:] = previous
    root = home / ".agent-dispatch"
    slot = root / "versions/1.2.3"
    built = subprocess.run(
        [str(uv), "venv", "--no-project", "--no-python-downloads",
         "--python", str(ready_application_python), str(slot)],
        capture_output=True, text=True, timeout=20,
        env={**env, "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never"},
    )
    assert built.returncode == 0, built.stdout + built.stderr
    package = slot / "lib/python3.10/site-packages/agent_dispatch"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import json,os,signal,sys\nfrom pathlib import Path\n"
        "value={'pid':os.getpid(),'argv':sys.argv[1:],'stdin':sys.stdin.read(),"
        "'python':sys.executable,'isolated':sys.flags.isolated,"
        "'bytecode':sys.dont_write_bytecode}\n"
        "if os.environ.get('INHERITED_FD_TARGET'):\n"
        " for fd in range(5,10): os.write(fd,('application-fd-%s\\n'%fd).encode())\n"
        "Path(os.environ['READY_EVIDENCE']).write_text(json.dumps(value),encoding='utf-8')\n"
        "print('application stdout',flush=True)\n"
        "print('application stderr',file=sys.stderr,flush=True)\n"
        "if os.environ.get('SIGNAL_MODE'): signal.pause()\n"
        "raise SystemExit(37)\n", encoding="utf-8",
    )
    descriptor = slot / "share/copilot-extensions/agent_dispatch/readiness-isolation.json"
    descriptor.parent.mkdir(parents=True)
    shutil.copy2(payload / "readiness-isolation.json", descriptor)
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "1.2.3", "completed_at": "fixture", "pid": 0}), encoding="utf-8",
    )
    (root / "current-version").write_text("1.2.3\n", encoding="utf-8")
    decision = {
        "status": "ready", "actualMode": "legacy", "desiredMode": "legacy",
        "legacy": {"root": str(root)}, "installGeneration": 7,
        "environment": {"homeRealPath": str(home)},
    }
    (scripts / "installation-context/installation-context.sh").write_text(
        "#!/bin/sh\nprintf '%s\\n' " + shlex.quote(json.dumps(decision)) + "\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        "printf 'installer should not run\\n' >&2\nexit 98\n", encoding="utf-8",
    )
    commands = tmp_path / "commands"
    commands.mkdir()
    for name in (
        "bash", "dirname", "awk", "grep", "cat", "sed", "wc", "readlink", "id",
        "stat", "chmod", "mkdir", "date", "tail", "tr", "sleep", "mv", "sort", "cut",
    ):
        utility = shutil.which(name)
        assert utility, name
        (commands / name).symlink_to(utility)
    if scenario != "missing-uv":
        (commands / "uv").symlink_to(uv)
    evidence = tmp_path / "application.json"
    env.update(
        PATH=str(commands), AGENT_DISPATCH_PAYLOAD_ROOT=str(payload),
        AGENT_DISPATCH_INSTALL_DIR=str(root), AGENT_DISPATCH_NO_SELFPROVISION="1",
        UV_PYTHON_INSTALL_DIR=str(managed_root), UV_PYTHON_DOWNLOADS="never",
        UV_OFFLINE="1", UV_NO_CONFIG="1", UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        PYTHONDONTWRITEBYTECODE="1", READY_EVIDENCE=str(evidence),
    )
    arguments = ["show", "space value", 'quote"value', "", "end\\", "\u03bb", "2026-11-30"]
    if scenario == "readiness":
        arguments = ["installer-readiness"]
    elif scenario == "configuration":
        arguments = ["telemetry", "capabilities"]
    if scenario == "missing-provider":
        provider = scripts / "_bootstrap_python/bootstrap-uv.sh"
        provider.rename(provider.with_suffix(".unavailable"))
    if scenario == "archive-unavailable":
        (scripts / "command-errors.pyz").rename(scripts / "unavailable.pyz")
    entry = payload / "bin/agent-dispatch"
    if scenario == "unsupported-emitter":
        entry = root / "bin/runtime-gate.sh"
        entry.parent.mkdir()
        shutil.copy2(scripts / "runtime-gate.sh", entry)
        (root / "payload-dir").write_text(str(payload), encoding="utf-8")
        env["AGENT_DISPATCH_COMMAND_MODULE"] = "private-unsupported-emitter"
    if scenario == "signal":
        env["SIGNAL_MODE"] = "1"
    command = [shell, str(entry), *arguments]
    descriptors = tmp_path / "descriptors"
    if scenario in ("ordinary", "signal"):
        env["INHERITED_FD_TARGET"] = str(descriptors)
        command = [
            shell, "-c",
            'exec 5>>"$INHERITED_FD_TARGET" 6>>"$INHERITED_FD_TARGET" '
            '7>>"$INHERITED_FD_TARGET" 8>>"$INHERITED_FD_TARGET" 9>>"$INHERITED_FD_TARGET"\n'
            'exec "$@"\n', "dispatch-process-ownership", *command,
        ]
    with subprocess.Popen(
        command, env=env, cwd=tmp_path, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        try:
            if scenario == "signal":
                assert process.stdin is not None
                process.stdin.write("caller input\n")
                process.stdin.close()
                process.stdin = None
                deadline = time.monotonic() + 25
                while not evidence.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.025)
                assert evidence.exists(), "Application did not reach its inert signal wait"
                assert json.loads(evidence.read_text(encoding="utf-8"))["pid"] == process.pid
                process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=10)
            else:
                stdout, stderr = process.communicate("caller input\n", timeout=35)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        refused = scenario in ("missing-uv", "missing-provider", "unsupported-emitter")
        if refused:
            assert process.returncode != 0 and not stdout and not evidence.exists(), stderr
            assert "installer should not run" not in stderr
        else:
            assert process.returncode == (-signal.SIGTERM if scenario == "signal" else 37), stderr
            assert stdout == "application stdout\n" and "application stderr" in stderr
            actual = json.loads(evidence.read_text(encoding="utf-8"))
            assert actual == {
                "pid": process.pid, "argv": arguments, "stdin": "caller input\n",
                "python": str(slot / "bin/python"), "isolated": int(scenario == "readiness"),
                "bytecode": True,
            }
    if scenario in ("ordinary", "signal"):
        assert descriptors.read_text(encoding="utf-8").splitlines() == [
            f"application-fd-{fd}" for fd in range(5, 10)
        ]
    if scenario == "archive-unavailable":
        assert "evidence support unavailable; original command continues" in stderr
    reader = subprocess.run(
        [sys.executable, "-I", str(scripts / (
            "unavailable.pyz" if scenario == "archive-unavailable" else "command-errors.pyz"
        )), "traces"],
        env=env, capture_output=True, text=True, timeout=15,
    )
    assert reader.returncode == 0, reader.stderr
    discovery = json.loads(reader.stdout)
    assert discovery["automatic_reports"]["supported"] is False
    assert not discovery["records"], reader.stdout
    if scenario == "ordinary":
        # A namespace poller may request the admitted launch once and replay it.
        evidence.unlink()
        plain = {key: value for key, value in env.items() if key != "INHERITED_FD_TARGET"}
        planned = subprocess.run(
            [shell, str(entry), *arguments], env={**plain, "COPILOT_EXTENSIONS_LAUNCH_PLAN": "v1"},
            cwd=tmp_path, capture_output=True, text=True, timeout=35,
        )
        assert planned.returncode == 0 and not evidence.exists(), planned.stdout + planned.stderr
        plan = json.loads(planned.stdout)
        assert plan["contract"] == "copilot-extensions.launch-plan/v1"
        assert (plan["runtimeRoot"], plan["cwd"], plan["argv"][0]) == (
            str(root), str(tmp_path), str(slot / "bin/python"),
        )
        assert [check[0] for check in plan["checks"]] == ["status"]
        assert "COPILOT_EXTENSIONS_LAUNCH_PLAN" not in plan["environment"]
        (scripts / "installation-context/installation-context.sh").write_text(
            "#!/bin/sh\nexit 97\n", encoding="utf-8",
        )
        replayed = subprocess.run(
            plan["argv"], env=plan["environment"], cwd=plan["cwd"], input="caller input\n",
            capture_output=True, text=True, timeout=35,
        )
        assert replayed.returncode == 37 and replayed.stdout == "application stdout\n", replayed.stderr
        assert json.loads(evidence.read_text(encoding="utf-8"))["argv"] == arguments
