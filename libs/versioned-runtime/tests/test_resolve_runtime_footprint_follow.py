"""Regression tests for install-footprint=new redirect in libs/versioned-runtime/resolve-runtime.{ps1,sh}."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

RESOLVER_DIR = Path(__file__).resolve().parents[1]
RESOLVER_PS1 = RESOLVER_DIR / "resolve-runtime.ps1"
RESOLVER_SH = RESOLVER_DIR / "resolve-runtime.sh"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _seed_slot(root: Path, version: str, *, nested_venv: bool) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    slot = root / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-12-17T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    env_dir = slot / ".venv" if nested_venv else slot
    py = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        py.chmod(0o755)
    return py


def _run_ps1(home: Path, rt_root: Path, extra_env: dict[str, str] | None = None) -> tuple[str, str]:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell not available")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_RT_FOLLOW", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_ROOT"}
    }
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["AGENT_RT_ROOT"] = str(rt_root)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            (
                f". '{RESOLVER_PS1}' -TraceMode read-only; "
                'Write-Output "PY=$AgentRtPy"; Write-Output "RT=$env:AGENT_RT_ROOT"'
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        creationflags=_CREATE_NO_WINDOW,
    )
    py = rt = ""
    for line in proc.stdout.splitlines():
        if line.startswith("PY="):
            py = line[3:]
        elif line.startswith("RT="):
            rt = line[3:]
    return py, rt


def _run_sh(home: Path, rt_root: Path, extra_env: dict[str, str] | None = None) -> tuple[str, str]:
    shell = shutil.which("sh") or shutil.which("bash")
    if not shell:
        pytest.skip("POSIX shell not available")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_RT_FOLLOW", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_ROOT"}
    }
    env["HOME"] = home.as_posix()
    env["USERPROFILE"] = str(home)
    env["AGENT_RT_ROOT"] = rt_root.as_posix()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [
            shell,
            "-c",
            f'. "{RESOLVER_SH.as_posix()}"; printf "PY=%s\\nRT=%s\\n" "$AGENT_RT_PY" "$AGENT_RT_ROOT"',
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        creationflags=_CREATE_NO_WINDOW,
    )
    py = rt = ""
    for line in proc.stdout.splitlines():
        if line.startswith("PY="):
            py = line[3:]
        elif line.startswith("RT="):
            rt = line[3:]
    return py, rt


def test_resolve_runtime_ps1_follows_new_footprint_and_protects_carriers(tmp_path: Path) -> None:
    if sys.platform != "win32" and not shutil.which("pwsh"):
        pytest.skip("PowerShell not available")
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    legacy_cs = home / ".agent-codespaces"
    new_cs = suite / "apps" / "agent-codespaces"
    legacy_py = _seed_slot(legacy_cs, "0.8.18-dev1", nested_venv=False)
    new_py = _seed_slot(new_cs, "0.9.0-dev1", nested_venv=True)

    legacy_ssh = home / ".agent-ssh"
    new_ssh = suite / "apps" / "agent-ssh"
    legacy_ssh_py = _seed_slot(legacy_ssh, "0.5.0-dev1", nested_venv=False)
    _seed_slot(new_ssh, "0.5.1-dev1", nested_venv=True)

    # 1. Selector absent -> resolves legacy.
    py, rt = _run_ps1(home, legacy_cs)
    assert Path(py) == legacy_py
    assert Path(rt) == legacy_cs

    # 2. Selector=new -> redirects legacy ~/.agent-codespaces to ~/.copilot-extensions/apps/agent-codespaces.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    py, rt = _run_ps1(home, legacy_cs)
    assert Path(py) == new_py
    assert Path(rt) == new_cs

    # 3. AGENT_RT_FOLLOW=0 opts out -> stays on legacy.
    py, rt = _run_ps1(home, legacy_cs, {"AGENT_RT_FOLLOW": "0"})
    assert Path(py) == legacy_py
    assert Path(rt) == legacy_cs

    # 4. COPILOT_EXTENSIONS_CONTEXT set opts out -> stays on caller root.
    py, rt = _run_ps1(home, legacy_cs, {"COPILOT_EXTENSIONS_CONTEXT": "C:/cell/install.json"})
    assert Path(py) == legacy_py

    # 5. Protected SSH carriers never redirect even when selector=new (including mixed-case on Windows).
    py, rt = _run_ps1(home, legacy_ssh)
    assert Path(py) == legacy_ssh_py
    assert Path(rt) == legacy_ssh

    if sys.platform == "win32":
        mixed_ssh = home / ".Agent-SSH"
        py_mix, rt_mix = _run_ps1(home, mixed_ssh)
        assert Path(py_mix).resolve() == legacy_ssh_py.resolve()
        assert rt_mix.casefold() == str(mixed_ssh).casefold()

    legacy_ssh_svc = home / ".AGENT-SSH-SERVICE"
    new_ssh_svc = suite / "apps" / "agent-ssh-service"
    legacy_ssh_svc_py = _seed_slot(legacy_ssh_svc, "0.5.0-dev1", nested_venv=False)
    _seed_slot(new_ssh_svc, "0.5.1-dev1", nested_venv=True)
    py_svc, rt_svc = _run_ps1(home, legacy_ssh_svc)
    assert Path(py_svc).resolve() == legacy_ssh_svc_py.resolve()
    assert rt_svc.casefold() == str(legacy_ssh_svc).casefold()

    # 6. Caller script root-propagation pattern (runtime-gate.ps1 / logger-sync.ps1):
    #    after sourcing resolve-runtime.ps1, propagating $env:AGENT_RT_ROOT into $runtimeRoot
    #    passes the new-footprint root to the child's application-home environment variable.
    shell = shutil.which("pwsh") or shutil.which("powershell")
    assert shell is not None
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_RT_FOLLOW", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_ROOT", "AGENT_CODESPACES_HOME"}
    }
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    proc = subprocess.run(
        [
            shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
            (
                f"$runtimeRoot = '{legacy_cs}'; "
                "$env:AGENT_RT_ROOT = $runtimeRoot; "
                f". '{RESOLVER_PS1}' -TraceMode read-only; "
                "if ($env:AGENT_RT_ROOT) { $runtimeRoot = $env:AGENT_RT_ROOT }; "
                "$env:AGENT_CODESPACES_HOME = $runtimeRoot; "
                'Write-Output "PY=$AgentRtPy"; Write-Output "HOME=$env:AGENT_CODESPACES_HOME"'
            ),
        ],
        env=env, capture_output=True, text=True, timeout=30, check=True, creationflags=_CREATE_NO_WINDOW,
    )
    assert f"PY={new_py}" in proc.stdout
    assert f"HOME={new_cs}" in proc.stdout


def test_resolve_runtime_sh_follows_new_footprint_and_protects_carriers(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX resolver test uses native POSIX paths")
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    legacy_cs = home / ".agent-codespaces"
    new_cs = suite / "apps" / "agent-codespaces"
    legacy_py = _seed_slot(legacy_cs, "0.8.18-dev1", nested_venv=False)
    new_py = _seed_slot(new_cs, "0.9.0-dev1", nested_venv=True)

    legacy_ssh = home / ".agent-ssh"
    new_ssh = suite / "apps" / "agent-ssh"
    legacy_ssh_py = _seed_slot(legacy_ssh, "0.5.0-dev1", nested_venv=False)
    _seed_slot(new_ssh, "0.5.1-dev1", nested_venv=True)

    py, rt = _run_sh(home, legacy_cs)
    assert Path(py) == legacy_py
    assert Path(rt) == legacy_cs

    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    py, rt = _run_sh(home, legacy_cs)
    assert Path(py) == new_py
    assert Path(rt) == new_cs

    py, rt = _run_sh(home, legacy_cs, {"AGENT_RT_FOLLOW": "0"})
    assert Path(py) == legacy_py

    py, rt = _run_sh(home, legacy_ssh)
    assert Path(py) == legacy_ssh_py
    assert Path(rt) == legacy_ssh


def _extract_codespaces_ps1_launcher(install_root: Path) -> str:
    install_ps1 = RESOLVER_DIR.parents[1] / "plugins" / "agent-codespaces" / "scripts" / "install.ps1"
    text = install_ps1.read_text(encoding="utf-8")
    start_marker = "$ps1Content = @'\n"
    start = text.find(start_marker)
    if start == -1:
        start_marker = "$ps1Content = @'\r\n"
        start = text.find(start_marker)
    assert start != -1, "could not locate generated agent-codespaces.ps1 template"
    body_start = start + len(start_marker)
    end = text.find("\n'@", body_start)
    assert end != -1, "could not locate end of generated agent-codespaces.ps1 template"
    template = text[body_start:end].replace("\r\n", "\n")
    return template.replace("__RUNTIME_ROOT__", str(install_root).replace("'", "''")) + "\n"


def _extract_codespaces_sh_launcher(install_root: Path) -> str:
    install_sh = RESOLVER_DIR.parents[1] / "plugins" / "agent-codespaces" / "scripts" / "install.sh"
    text = install_sh.read_text(encoding="utf-8")
    start_marker = "cat << 'STUB'\n"
    start = text.find(start_marker)
    assert start != -1, "could not locate generated agent-codespaces bash template"
    body_start = start + len(start_marker)
    end = text.find("\nSTUB\n", body_start)
    assert end != -1, "could not locate end of generated agent-codespaces bash template"
    import shlex

    return f"#!/usr/bin/env bash\n_root={shlex.quote(install_root.as_posix())}\n" + text[body_start:end] + "\n"


def test_generated_codespaces_launchers_refresh_application_home_on_new_footprint(tmp_path: Path) -> None:
    """Generated agent-codespaces launchers (install.ps1 & install.sh) update AGENT_CODESPACES_HOME to the redirected root."""
    import venv

    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    legacy_cs = home / ".agent-codespaces"
    new_cs = suite / "apps" / "agent-codespaces"
    (legacy_cs / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(RESOLVER_PS1, legacy_cs / "bin" / "resolve-runtime.ps1")
    shutil.copyfile(RESOLVER_SH, legacy_cs / "bin" / "resolve-runtime.sh")

    ps1_launcher_text = _extract_codespaces_ps1_launcher(legacy_cs)
    sh_launcher_text = _extract_codespaces_sh_launcher(legacy_cs)
    # POSIX launcher must resolve outside command substitution so AGENT_RT_ROOT & AGENT_CODESPACES_HOME survive.
    assert '_python="$(_resolve_python' not in sh_launcher_text
    assert 'export AGENT_CODESPACES_HOME="$AGENT_RT_ROOT"' in sh_launcher_text
    assert "$env:AGENT_CODESPACES_HOME = $env:AGENT_RT_ROOT" in ps1_launcher_text

    # Seed real lightweight venvs for both legacy and new slots with a probe agent_codespaces module.
    def _seed_probe_slot(root: Path, version: str, *, nested_venv: bool, label: str) -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "current-version").write_text(f"{version}\n", encoding="utf-8")
        slot = root / "versions" / version
        slot.mkdir(parents=True, exist_ok=True)
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-12-17T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        env_dir = slot / ".venv" if nested_venv else slot
        venv.create(env_dir, with_pip=False, symlinks=(os.name != "nt"))
        site_dir = (
            env_dir / "Lib" / "site-packages"
            if os.name == "nt"
            else next((env_dir / "lib").glob("python*/site-packages"))
        )
        pkg = site_dir / "agent_codespaces"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(
            "import json, os, sys\n"
            f"print(json.dumps({{'slot': {label!r}, 'argv': sys.argv[1:], "
            "'home': os.environ.get('AGENT_CODESPACES_HOME'), "
            "'rt': os.environ.get('AGENT_RT_ROOT')}))\n",
            encoding="utf-8",
        )

    _seed_probe_slot(legacy_cs, "0.8.18-dev1", nested_venv=False, label="legacy")
    _seed_probe_slot(new_cs, "0.9.0-dev1", nested_venv=True, label="new")

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGENT_RT_FOLLOW", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_ROOT", "AGENT_CODESPACES_HOME"}
    }
    base_env["HOME"] = str(home) if os.name == "nt" else home.as_posix()
    base_env["USERPROFILE"] = str(home)

    if sys.platform == "win32" or shutil.which("pwsh"):
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        launcher_ps1 = tmp_path / "agent-codespaces.ps1"
        launcher_ps1.write_text(ps1_launcher_text, encoding="utf-8")

        # Legacy selector -> runs legacy interpreter with legacy AGENT_CODESPACES_HOME.
        proc_legacy = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher_ps1), "status"],
            env=base_env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert proc_legacy.returncode == 0, f"stdout={proc_legacy.stdout!r}\nstderr={proc_legacy.stderr!r}"
        assert json.loads(proc_legacy.stdout.strip()) == {
            "slot": "legacy", "argv": ["status"], "home": str(legacy_cs), "rt": str(legacy_cs),
        }

        # selector=new -> runs new-slot interpreter AND refreshes AGENT_CODESPACES_HOME + AGENT_RT_ROOT.
        (suite / "install-footprint").write_text("new\n", encoding="utf-8")
        proc_new = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher_ps1), "status"],
            env=base_env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert proc_new.returncode == 0, f"stdout={proc_new.stdout!r}\nstderr={proc_new.stderr!r}"
        assert json.loads(proc_new.stdout.strip()) == {
            "slot": "new", "argv": ["status"], "home": str(new_cs), "rt": str(new_cs),
        }
        (suite / "install-footprint").unlink()

    if sys.platform != "win32":
        bash = shutil.which("bash")
        assert bash is not None
        launcher_sh = tmp_path / "agent-codespaces"
        launcher_sh.write_text(sh_launcher_text, encoding="utf-8")
        launcher_sh.chmod(0o755)

        proc_legacy = subprocess.run(
            [bash, str(launcher_sh), "status"],
            env=base_env, capture_output=True, text=True, timeout=30, check=True,
        )
        assert json.loads(proc_legacy.stdout.strip()) == {
            "slot": "legacy", "argv": ["status"], "home": legacy_cs.as_posix(), "rt": legacy_cs.as_posix(),
        }

        (suite / "install-footprint").write_text("new\n", encoding="utf-8")
        proc_new = subprocess.run(
            [bash, str(launcher_sh), "status"],
            env=base_env, capture_output=True, text=True, timeout=30, check=True,
        )
        assert json.loads(proc_new.stdout.strip()) == {
            "slot": "new", "argv": ["status"], "home": new_cs.as_posix(), "rt": new_cs.as_posix(),
        }

