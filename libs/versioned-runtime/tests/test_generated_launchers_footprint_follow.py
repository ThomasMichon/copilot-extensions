"""Regression tests for generated launchers, fallbacks, and service entrypoints under install-footprint=new."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import venv
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
RESOLVER_DIR = Path(__file__).resolve().parents[1]
RESOLVER_PS1 = RESOLVER_DIR / "resolve-runtime.ps1"
RESOLVER_SH = RESOLVER_DIR / "resolve-runtime.sh"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _seed_probe_slot(
    root: Path,
    version: str,
    *,
    nested_venv: bool,
    module_path: str,
    body: str,
) -> Path:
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
    dest = site_dir / module_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    pkg = dest.parent
    while pkg != site_dir:
        init = pkg / "__init__.py"
        if not init.exists():
            init.write_text("", encoding="utf-8")
        pkg = pkg.parent
    dest.write_text(body, encoding="utf-8")
    return env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _clean_env(home: Path, *drop_keys: str) -> dict[str, str]:
    drop = {
        "AGENT_RT_FOLLOW",
        "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_RT_ROOT",
        *drop_keys,
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["HOME"] = str(home) if os.name == "nt" else home.as_posix()
    env["USERPROFILE"] = str(home)
    return env


def _extract_block(path: Path, start_marker: str, end_marker: str) -> str:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.find(start_marker)
    assert start != -1, f"start marker {start_marker!r} not found in {path}"
    body_start = start + len(start_marker)
    end = text.find(end_marker, body_start)
    assert end != -1, f"end marker {end_marker!r} not found in {path}"
    return text[body_start:end]


def _seed_resolvers(legacy_root: Path) -> None:
    bin_dir = legacy_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(RESOLVER_PS1, bin_dir / "resolve-runtime.ps1")
    shutil.copyfile(RESOLVER_SH, bin_dir / "resolve-runtime.sh")


def _ps_shell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def test_bridge_fallback_and_service_launcher_use_redirected_root(tmp_path: Path) -> None:
    """Bridge compatibility fallback (PS1/SH) and generated service launcher propagate AGENT_RT_ROOT."""
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy = home / ".agent-bridge"
    new_root = suite / "apps" / "agent-bridge"
    _seed_resolvers(legacy)
    probe_body = (
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], "
        "'install': os.environ.get('AGENT_BRIDGE_INSTALL_DIR'), "
        "'config': os.environ.get('AGENT_BRIDGE_CONFIG_DIR'), "
        "'log': os.environ.get('AGENT_BRIDGE_CONNECT_LOG'), "
        "'cwd': os.getcwd()}))\n"
    )
    _seed_probe_slot(legacy, "0.1.0", nested_venv=False, module_path="agent_bridge/__main__.py", body=probe_body)
    _seed_probe_slot(new_root, "0.2.0", nested_venv=True, module_path="agent_bridge/__main__.py", body=probe_body)

    ps1_install = REPO_ROOT / "plugins/agent-bridge/scripts/install.ps1"
    sh_install = REPO_ROOT / "plugins/agent-bridge/scripts/install.sh"
    sh_text = sh_install.read_text(encoding="utf-8")
    assert 'app_root="${AGENT_RT_ROOT:-$root}"' in sh_text
    assert 'export AGENT_BRIDGE_INSTALL_DIR="$app_root"' in sh_text
    assert 'cd -- "$app_root"' in sh_text
    assert '_app_root="${AGENT_RT_ROOT:-$_root}"' in sh_text

    env = _clean_env(
        home,
        "AGENT_BRIDGE_INSTALL_DIR",
        "AGENT_BRIDGE_CONFIG_DIR",
        "AGENT_BRIDGE_CONNECT_LOG",
        "AGENT_BRIDGE_INSTALLATION_ID",
    )

    if sys.platform == "win32" or shutil.which("pwsh"):
        shell = _ps_shell()
        assert shell is not None
        block = _extract_block(ps1_install, "$_snap = ''\n", "    exit 126\n}") + "    exit 126\n}\n"
        launcher = tmp_path / "bridge-fallback.ps1"
        launcher.write_text(
            f"$_root = '{str(legacy).replace(chr(39), chr(39) * 2)}'\n"
            "$_source = ''\n$_qualifiedSource = $false\n$_pipelineInput = $false\n"
            + block,
            encoding="utf-8",
        )
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher), "status"],
            env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data["argv"] == ["status"]
        assert Path(data["install"]) == new_root
        assert Path(data["config"]) == new_root
        assert Path(data["log"]) == new_root / "logs" / "connect.log"

    if sys.platform != "win32":
        bash = shutil.which("bash")
        assert bash is not None
        # 1. POSIX compatibility fallback
        fb_block = _extract_block(
            sh_install,
            'if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]] ||\n',
            '    exit 126\nfi\n',
        )
        fb = tmp_path / "bridge-fallback.sh"
        fb.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"_root={shlex.quote(legacy.as_posix())}\n_payload=''\n"
            'if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]] ||\n'
            + fb_block
            + "    exit 126\nfi\n",
            encoding="utf-8",
        )
        fb.chmod(0o755)
        proc = subprocess.run([bash, str(fb), "status"], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data["install"] == new_root.as_posix()
        assert data["config"] == new_root.as_posix()
        assert data["log"] == (new_root / "logs" / "connect.log").as_posix()

        # 2. POSIX generated service launcher (retaining $root for support files, using $app_root for env & cwd)
        svc_block = _extract_block(sh_install, "cat >> \"$staged\" << 'SERVICE' || return 1\n", "\nSERVICE\n")
        (legacy / "bin" / "native_owned.sh").write_text(
            "start_native_owned_process() { __native_owned_pid=99999; printf '%s' \"$AGENT_RT_PY\" > \"$1/python\"; }\n"
            "wait_native_owned_process() { __native_owned_code=0; }\n",
            encoding="utf-8",
        )
        (legacy / "bin" / "bootstrap-uv.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        # Stub daemon_instance_runtime.pyz with a no-op NativeChildCustody.retire()
        import zipfile
        with zipfile.ZipFile(legacy / "bin" / "daemon_instance_runtime.pyz", "w") as zf:
            zf.writestr("agent_procutil/__init__.py", "")
            zf.writestr(
                "agent_procutil/native_child.py",
                "class NativeChildCustody:\n    def __init__(self, pid): pass\n    def retire(self): pass\n",
            )
        svc = legacy / "bin" / "agent-bridge-service"
        # Replace os.close(8) since our stub does not open fd 8.
        svc.write_text(
            "#!/usr/bin/env bash\n_uv_directory=''\n"
            + svc_block.replace("os.close(8)\n", ""),
            encoding="utf-8",
        )
        svc.chmod(0o755)
        proc_svc = subprocess.run([bash, str(svc), "--check"], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert proc_svc.returncode == 0, proc_svc.stderr
        svc_data = json.loads(proc_svc.stdout.strip())
        assert svc_data["argv"] == ["start", "--check"]
        assert svc_data["install"] == new_root.as_posix()
        assert svc_data["config"] == new_root.as_posix()
        assert svc_data["log"] == (new_root / "logs" / "connect.log").as_posix()
        assert Path(svc_data["cwd"]).resolve() == new_root.resolve()


def test_containers_fallback_uses_redirected_root(tmp_path: Path) -> None:
    """Containers fallback templates (init.ps1 & init.sh) propagate AGENT_RT_ROOT into HOME and STATE_DIR."""
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy = home / ".agent-containers"
    new_root = suite / "apps" / "agent-containers"
    _seed_resolvers(legacy)
    probe_body = (
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], "
        "'home': os.environ.get('AGENT_CONTAINERS_HOME'), "
        "'state': os.environ.get('AGENT_CONTAINERS_STATE_DIR')}))\n"
    )
    _seed_probe_slot(legacy, "0.1.0", nested_venv=False, module_path="agent_containers/__main__.py", body=probe_body)
    _seed_probe_slot(new_root, "0.2.0", nested_venv=True, module_path="agent_containers/__main__.py", body=probe_body)

    init_ps1 = REPO_ROOT / "plugins/agent-containers/scripts/init.ps1"
    init_sh = REPO_ROOT / "plugins/agent-containers/scripts/init.sh"
    assert '_app_root="${AGENT_RT_ROOT:-$_root}"' in init_sh.read_text(encoding="utf-8")
    assert '_app_root="${AGENT_RT_ROOT:-$_root}"' in init_ps1.read_text(encoding="utf-8")

    env = _clean_env(home, "AGENT_CONTAINERS_HOME", "AGENT_CONTAINERS_STATE_DIR")
    if sys.platform == "win32" or shutil.which("pwsh"):
        shell = _ps_shell()
        assert shell is not None
        body = _extract_block(init_ps1, "$ps1Content = @'\n", "\n'@")
        body = (
            body.replace("__ROOT__", str(legacy).replace("'", "''"))
            .replace("__SOURCE__", "")
            .replace("__CONTEXT__", "")
            .replace("__MODE__", "legacy")
        )
        launcher = tmp_path / "agent-containers.ps1"
        launcher.write_text(body + "\n", encoding="utf-8")
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher), "list"],
            env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data == {"argv": ["list"], "home": str(new_root), "state": str(new_root)}

    if sys.platform != "win32":
        bash = shutil.which("bash")
        assert bash is not None
        fb = _extract_block(init_sh, 'if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]]; then\n', "    exit 126\nfi\n")
        launcher_sh = tmp_path / "agent-containers.sh"
        launcher_sh.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"_root={shlex.quote(legacy.as_posix())}\n_payload=''\n_bound_mode=legacy\n"
            'if [[ -z "$_payload" || ! -f "$_payload/scripts/runtime-gate.sh" ]]; then\n'
            + fb
            + "    exit 126\nfi\n",
            encoding="utf-8",
        )
        launcher_sh.chmod(0o755)
        proc = subprocess.run([bash, str(launcher_sh), "list"], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == {
            "argv": ["list"], "home": new_root.as_posix(), "state": new_root.as_posix(),
        }


def test_index_service_launch_selects_new_root_before_loading_service_env(tmp_path: Path) -> None:
    """Index service launcher resolves redirected root before loading service.env and exports AGENT_INDEX_HOME."""
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy = home / ".agent-index"
    new_root = suite / "apps" / "agent-index"
    _seed_resolvers(legacy)
    probe_body = (
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], "
        "'home': os.environ.get('AGENT_INDEX_HOME'), "
        "'marker': os.environ.get('AGENT_INDEX_ENV_MARKER')}))\n"
    )
    _seed_probe_slot(legacy, "0.1.0", nested_venv=False, module_path="agent_index/__main__.py", body=probe_body)
    _seed_probe_slot(new_root, "0.2.0", nested_venv=True, module_path="agent_index/__main__.py", body=probe_body)
    (legacy / "service.env").write_text("AGENT_INDEX_ENV_MARKER=legacy-env\n", encoding="utf-8")
    (new_root / "service.env").write_text("AGENT_INDEX_ENV_MARKER=new-env\n", encoding="utf-8")

    svc_sh = REPO_ROOT / "plugins/agent-index/scripts/service-runtime.sh"
    svc_ps1 = REPO_ROOT / "plugins/agent-index/scripts/service-runtime.ps1"
    idx_install_ps1 = REPO_ROOT / "plugins/agent-index/scripts/install.ps1"
    assert 'export AGENT_INDEX_HOME="$app_root"' in svc_sh.read_text(encoding="utf-8")
    assert "$IndexServiceRoot = $env:AGENT_RT_ROOT" in svc_ps1.read_text(encoding="utf-8")

    env = _clean_env(home, "AGENT_INDEX_HOME", "AGENT_INDEX_ENV_MARKER")
    if sys.platform == "win32" or shutil.which("pwsh"):
        shell = _ps_shell()
        assert shell is not None
        shutil.copyfile(svc_ps1, legacy / "bin" / "service-runtime.ps1")
        (legacy / "bin" / "bootstrap-capture.ps1").write_text("", encoding="utf-8")
        (legacy / "bin" / "bootstrap-capture.exe").write_text("", encoding="utf-8")
        (legacy / "bin" / "bootstrap-uv.ps1").write_text(
            "function Get-UvRuntimeAdmissionBudget { @{ TimeoutMilliseconds = 5000; CleanupMilliseconds = 1000 } }\n"
            "function Resolve-UvRuntimePython([string]$ExpectedPython, [string]$UvPath, $InvokeCaptured) {\n"
            "    @{ Status = 'selected'; Python = $ExpectedPython; Uv = $UvPath }\n"
            "}\n",
            encoding="utf-8",
        )
        fake_uv = tmp_path / "uv.exe"
        fake_uv.write_text("", encoding="utf-8")
        # Extract the generated launcher template from Write-ServiceFiles in install.ps1.
        raw_tpl = _extract_block(idx_install_ps1, '    $launcherContent = @"\n', '\n"@\n    [System.IO.File]::WriteAllText($Launcher')
        rendered = (
            raw_tpl.replace("`$", "$")
            .replace("``", "`")
            .replace("$((Join-Path $InstallDir 'bin\\service-runtime.ps1') -replace \"'\",\"''\")", str(legacy / "bin" / "service-runtime.ps1").replace("'", "''"))
            .replace("$($InstallDir -replace \"'\",\"''\")", str(legacy).replace("'", "''"))
            .replace("$($uv -replace \"'\",\"''\")", str(fake_uv).replace("'", "''"))
        )
        launcher = tmp_path / "index-service.ps1"
        launcher.write_text(rendered + "\n", encoding="utf-8")
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher)],
            env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == {
            "argv": ["start"], "home": str(new_root), "marker": "new-env",
        }

    if sys.platform != "win32":
        bash = shutil.which("bash")
        assert bash is not None
        shutil.copyfile(svc_sh, legacy / "bin" / "service-runtime.sh")
        (legacy / "bin" / "service-runtime.sh").write_text(
            (legacy / "bin" / "service-runtime.sh").read_text(encoding="utf-8").replace("os.close(8)\n", ""),
            encoding="utf-8",
        )
        (legacy / "bin" / "service-runtime.sh").chmod(0o755)
        (legacy / "bin" / "native_owned.sh").write_text(
            "start_native_owned_process() { __native_owned_pid=99999; printf '%s' \"$AGENT_RT_PY\" > \"$1/python\"; }\n"
            "wait_native_owned_process() { __native_owned_code=0; }\n",
            encoding="utf-8",
        )
        (legacy / "bin" / "bootstrap-uv.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        import zipfile
        with zipfile.ZipFile(legacy / "bin" / "daemon_instance_runtime.pyz", "w") as zf:
            zf.writestr("agent_procutil/__init__.py", "")
            zf.writestr(
                "agent_procutil/native_child.py",
                "class NativeChildCustody:\n    def __init__(self, pid): pass\n    def retire(self): pass\n",
            )
        proc = subprocess.run(
            [bash, str(legacy / "bin" / "service-runtime.sh"), legacy.as_posix(), "/usr/bin/uv", "service", ""],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == {
            "argv": ["start"], "home": new_root.as_posix(), "marker": "new-env",
        }


def test_logger_and_installer_engine_vault_commands_refresh_application_home(tmp_path: Path) -> None:
    """Logger binstubs (install.{ps1,sh}) and installer-engine Vault templates propagate redirected home."""
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    # 1. Logger generated command
    legacy_log = home / ".agent-logger"
    new_log = suite / "apps" / "agent-logger"
    _seed_resolvers(legacy_log)
    log_body = "import json, os, sys\nprint(json.dumps({'home': os.environ.get('AGENT_LOGGER_HOME'), 'argv': sys.argv[1:]}))\n"
    _seed_probe_slot(legacy_log, "0.1.0", nested_venv=False, module_path="agent_logger/__main__.py", body=log_body)
    _seed_probe_slot(new_log, "0.2.0", nested_venv=True, module_path="agent_logger/__main__.py", body=log_body)

    # 2. Shared installer-engine Vault command template
    legacy_vault = home / ".agent-vault"
    new_vault = suite / "apps" / "agent-vault"
    _seed_resolvers(legacy_vault)
    vault_body = "import json, os, sys\nprint(json.dumps({'home': os.environ.get('AGENT_VAULT_HOME'), 'argv': sys.argv[1:]}))\n"
    _seed_probe_slot(legacy_vault, "0.1.0", nested_venv=False, module_path="agent_vault/__main__.py", body=vault_body)
    _seed_probe_slot(new_vault, "0.2.0", nested_venv=True, module_path="agent_vault/__main__.py", body=vault_body)

    logger_ps1_src = REPO_ROOT / "plugins/agent-logger/scripts/install.ps1"
    logger_sh_src = REPO_ROOT / "plugins/agent-logger/scripts/install.sh"
    ie_ps1 = REPO_ROOT / "libs/installer-engine/installer-engine.ps1"
    ie_sh = REPO_ROOT / "libs/installer-engine/installer-engine.sh"
    assert 'export AGENT_LOGGER_HOME="$AGENT_RT_ROOT"' in logger_sh_src.read_text(encoding="utf-8")
    assert 'export AGENT_VAULT_HOME="\\$AGENT_RT_ROOT"' in ie_sh.read_text(encoding="utf-8")

    env = _clean_env(home, "AGENT_LOGGER_HOME", "AGENT_VAULT_HOME")
    if sys.platform == "win32" or shutil.which("pwsh"):
        shell = _ps_shell()
        assert shell is not None
        # Logger PS1 binstub
        log_tpl = _extract_block(logger_ps1_src, "    $ps1Content = @'\n", "\n'@\n    [System.IO.File]::WriteAllText($ps1Path")
        log_ps1 = tmp_path / "agent-logger.ps1"
        log_ps1.write_text(log_tpl + "\n", encoding="utf-8")
        r_log = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(log_ps1), "status"],
            env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert r_log.returncode == 0, r_log.stderr
        assert json.loads(r_log.stdout.strip()) == {"home": str(new_log), "argv": ["status"]}

        # Shared installer-engine Vault PS1 template (fast path)
        ie_tpl = _extract_block(ie_ps1, '    $ps1Content = @"\n', "\n$earlyDispatcher\n")
        ie_rendered = (
            ie_tpl.replace("`$", "$")
            .replace("$runtimeRootLiteral", str(legacy_vault).replace("'", "''"))
            .replace("$commandLiteral", "agent-vault")
            .replace("$moduleLiteral", "agent_vault")
        )
        vault_ps1 = tmp_path / "agent-vault.ps1"
        vault_ps1.write_text(ie_rendered + "\n", encoding="utf-8")
        r_vault = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(vault_ps1), "which"],
            env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
        )
        assert r_vault.returncode == 0, r_vault.stderr
        assert json.loads(r_vault.stdout.strip()) == {"home": str(new_vault), "argv": ["which"]}

    if sys.platform != "win32":
        bash = shutil.which("bash")
        assert bash is not None
        log_sh_tpl = _extract_block(logger_sh_src, "export PYTHONUTF8=1\n_name=\"agent-logger\"\n", "\nif [ -n \"${AGENT_LOGGER_NO_SELFPROVISION:-}\" ]; then")
        log_sh = tmp_path / "agent-logger"
        log_sh.write_text("#!/usr/bin/env bash\nexport PYTHONUTF8=1\n_name=\"agent-logger\"\n" + log_sh_tpl + "\n", encoding="utf-8")
        log_sh.chmod(0o755)
        r_log = subprocess.run([bash, str(log_sh), "status"], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert r_log.returncode == 0, r_log.stderr
        assert json.loads(r_log.stdout.strip()) == {"home": new_log.as_posix(), "argv": ["status"]}

        ie_sh_tpl = _extract_block(ie_sh, "export PYTHONUTF8=1\n", "\n$early_dispatch\n")
        ie_sh_rendered = (
            ie_sh_tpl.replace("\\$", "$")
            .replace('"$command_name"', '"agent-vault"')
            .replace("$runtime_root_literal", shlex.quote(legacy_vault.as_posix()))
            .replace("$snapshot_installer_literal", "scripts/install.sh")
            .replace('"$module_name"', '"agent_vault"')
        )
        vault_sh = tmp_path / "agent-vault"
        vault_sh.write_text("#!/usr/bin/env bash\nexport PYTHONUTF8=1\n" + ie_sh_rendered + "\n", encoding="utf-8")
        vault_sh.chmod(0o755)
        r_vault = subprocess.run([bash, str(vault_sh), "which"], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert r_vault.returncode == 0, r_vault.stderr
        assert json.loads(r_vault.stdout.strip()) == {"home": new_vault.as_posix(), "argv": ["which"]}


def test_vault_windows_service_launcher_redirects_state_and_arguments(tmp_path: Path) -> None:
    """Vault's generated Windows service launcher moves runtime home while preserving external config and refusing incomplete new slots."""
    vault_install_ps1 = REPO_ROOT / "plugins/agent-vault/scripts/install.ps1"
    raw_tpl = _extract_block(vault_install_ps1, '    $launcherBody = @"\n', '\n"@\n    Publish-RuntimeHelperFile -Content $launcherBody')
    assert "$_redirected" in raw_tpl
    assert "`$env:AGENT_VAULT_HOME = `$_appRoot" in raw_tpl
    assert "`$_serviceArguments += @('--configuration-root', `$_configRoot)" in raw_tpl
    assert "Selected Vault runtime is unavailable; use explicit installation management." in raw_tpl

    if sys.platform != "win32" and not shutil.which("pwsh"):
        return
    shell = _ps_shell()
    assert shell is not None
    home = tmp_path
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    legacy = home / ".agent-vault"
    new_root = suite / "apps" / "agent-vault"
    _seed_resolvers(legacy)

    # External configuration owner (separate from runtime home), read via the real Vault configuration modules.
    ext_cfg_root = tmp_path / "external-config-owner"
    ext_cfg_root.mkdir(parents=True)
    (ext_cfg_root / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "external-owner-vault"}) + "\n", encoding="utf-8",
    )
    ext_cfg_file = ext_cfg_root / "service-config.json"
    ext_cfg_file.write_text(json.dumps({"group": "external-group", "port": 19942}) + "\n", encoding="utf-8")
    vault_src = REPO_ROOT / "plugins" / "agent-vault" / "src"
    cfg_layers_src = REPO_ROOT / "libs" / "configuration-layers" / "src"
    repo_policy_src = REPO_ROOT / "libs" / "repository-policy" / "src"

    svc_body = (
        "import json, os, sys\n"
        "from agent_vault import config as vault_config\n"
        "from agent_vault.configuration import runtime_enabled\n"
        "from agent_vault.service_arguments import parse_service_arguments\n"
        "parsed = parse_service_arguments()\n"
        "cfg = vault_config.load_config()\n"
        "print(json.dumps({'argv': sys.argv[1:], "
        "'home': os.environ.get('AGENT_VAULT_HOME'), "
        "'run_dir': os.environ.get('AGENT_VAULT_RUN_DIR'), "
        "'core': os.environ.get('AGENT_VAULT_CORE_RUN_DIR'), "
        "'cache': os.environ.get('AGENT_VAULT_CACHE_DIR'), "
        "'sock': os.environ.get('AGENT_VAULT_SOCKET'), "
        "'pipe': os.environ.get('AGENT_VAULT_PIPE'), "
        "'pid': os.environ.get('AGENT_VAULT_PID'), "
        "'log': os.environ.get('AGENT_VAULT_LOG'), "
        "'config': os.environ.get('AGENT_VAULT_CONFIG'), "
        "'config_root_arg': parsed.configuration_root, "
        "'bound_root': str(vault_config.configuration_source() or ''), "
        "'enabled': runtime_enabled(), "
        "'cfg_group': cfg.group, "
        "'cfg_port': cfg.port, "
        "'inst_id': os.environ.get('AGENT_VAULT_INSTALLATION_ID')}))\n"
    )
    legacy_py = _seed_probe_slot(legacy, "0.1.0", nested_venv=False, module_path="agent_vault/service.py", body=svc_body)
    new_py = _seed_probe_slot(new_root, "0.2.0", nested_venv=True, module_path="agent_vault/service.py", body=svc_body)
    site_dir = (
        new_py.parent.parent / "Lib" / "site-packages"
        if os.name == "nt"
        else next((new_py.parent.parent / "lib").glob("python*/site-packages"))
    )
    (site_dir / "agent_vault" / "__init__.py").write_text(
        "import sys\n"
        f"for _p in ({str(cfg_layers_src)!r}, {str(repo_policy_src)!r}):\n"
        "    if _p not in sys.path:\n"
        "        sys.path.insert(0, _p)\n"
        f"__path__.append({str(vault_src / 'agent_vault')!r})\n",
        encoding="utf-8",
    )

    (legacy / "bin" / "bootstrap-capture.ps1").write_text("", encoding="utf-8")
    (legacy / "bin" / "bootstrap-uv.ps1").write_text(
        "function Get-UvRuntimeAdmissionBudget { @{ TimeoutMilliseconds = 5000; CleanupMilliseconds = 1000 } }\n"
        "function Resolve-UvRuntimePython([string]$ExpectedPython, [string]$UvPath, $InvokeCaptured) {\n"
        "    @{ Status = 'selected'; Python = $ExpectedPython; Uv = $UvPath }\n"
        "}\n",
        encoding="utf-8",
    )
    fake_uv = tmp_path / "uv.exe"
    fake_uv.write_text("", encoding="utf-8")
    rendered = raw_tpl.replace("`$", "$").replace("``", "`")
    replacements = {
        "$($InstallDir -replace \"'\",\"''\")": str(legacy).replace("'", "''"),
        "$($LinkPython -replace \"'\",\"''\")": str(legacy_py).replace("'", "''"),
        "$($RunDir -replace \"'\",\"''\")": str(legacy / "run").replace("'", "''"),
        "$((Join-Path $InstallDir 'core') -replace \"'\",\"''\")": str(legacy / "core").replace("'", "''"),
        "$((Join-Path $InstallDir 'cache') -replace \"'\",\"''\")": str(legacy / "cache").replace("'", "''"),
        "$($SocketPath -replace \"'\",\"''\")": str(legacy / "run" / "agent-vault.sock").replace("'", "''"),
        "$($PipePath -replace \"'\",\"''\")": r"\\.\pipe\agent-vault-legacy",
        "$($PidFile -replace \"'\",\"''\")": str(legacy / "run" / "agent-vault-service.pid").replace("'", "''"),
        "$($LogFile -replace \"'\",\"''\")": str(legacy / "logs" / "agent-vault-service.log").replace("'", "''"),
        "$($serviceConfigurationPath -replace \"'\",\"''\")": str(ext_cfg_file).replace("'", "''"),
        "$($serviceConfigurationRoot -replace \"'\",\"''\")": str(ext_cfg_root).replace("'", "''"),
        "$($installationId -replace \"'\",\"''\")": "legacy-inst-id",
        "$($TaskName -replace \"'\",\"''\")": "Agent Vault Service",
        "$($uv -replace \"'\",\"''\")": str(fake_uv).replace("'", "''"),
        "$portDirective": "Remove-Item Env:AGENT_VAULT_PORT -ErrorAction SilentlyContinue",
        "$nativeDefaultDirective": "",
    }
    for k, v in replacements.items():
        rendered = rendered.replace(k, v)
    assert re.search(r"\$\(\$", rendered) is None, rendered

    launcher = tmp_path / "vault-service.ps1"
    launcher.write_text(rendered + "\n", encoding="utf-8")
    env = _clean_env(home, "AGENT_VAULT_HOME", "AGENT_VAULT_INSTALLATION_ID", "AGENT_VAULT_CONFIG")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher)],
        env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    data = json.loads(proc.stdout.strip())
    assert data["home"] == str(new_root)
    assert data["run_dir"] == str(new_root / "run")
    assert data["core"] == str(new_root / "core")
    assert data["cache"] == str(new_root / "cache")
    assert data["sock"] == str(new_root / "run" / "agent-vault.sock")
    assert data["pipe"] == r"\\.\pipe\agent-vault"
    assert data["pid"] == str(new_root / "run" / "agent-vault-service.pid")
    assert data["log"] == str(new_root / "logs" / "agent-vault-service.log")
    # External configuration owner and captured JSON config remain preserved independently of runtime home.
    assert data["config"] == str(ext_cfg_file)
    assert data["config_root_arg"] == str(ext_cfg_root)
    assert Path(data["bound_root"]).resolve() == ext_cfg_root.resolve()
    assert data["enabled"] is True
    assert data["cfg_group"] == "external-group"
    assert data["cfg_port"] == 19942
    assert data["inst_id"] is None

    # Incomplete new-footprint slot must refuse launch rather than falling back to legacy $LinkPython.
    (new_root / "versions" / "0.2.0" / ".install-complete.json").unlink()
    proc_incomplete = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(launcher)],
        env=env, capture_output=True, text=True, timeout=30, check=False, creationflags=_CREATE_NO_WINDOW,
    )
    assert proc_incomplete.returncode != 0
    assert "Selected Vault runtime is unavailable" in (proc_incomplete.stderr + proc_incomplete.stdout)
    assert not proc_incomplete.stdout.strip()
