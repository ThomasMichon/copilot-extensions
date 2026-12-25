"""Legacy payload launchers hand off to the selected new-footprint slot."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generator = _load("app_route_generator", ROOT / "libs" / "payload-invocation" / "generate.py")
rendering = _load("app_route_rendering", ROOT / "libs" / "payload-invocation" / "template_rendering.py")
LEGACY_EXIT = 23
ROUTED_EXIT = 31


def _manifest(tmp_path: Path, **extra: object) -> Path:
    payload = tmp_path / "payload"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    (payload / "plugin.json").write_text('{"name":"agent-example"}', encoding="utf-8")
    (scripts / "dispatch.sh").write_text('#!/bin/sh\necho LEGACY\nexit 23\n', encoding="utf-8")
    (scripts / "dispatch.ps1").write_text("'LEGACY'\nexit 23\n", encoding="utf-8")
    (scripts / "dispatch.sh").chmod(0o755)
    for suffix in ("sh", "ps1"):
        (scripts / f"install.{suffix}").write_text("", encoding="utf-8")
        (scripts / f"resolve-runtime.{suffix}").write_text("", encoding="utf-8")
    (payload / "application-source.json").write_text(json.dumps({
        "schema": rendering.APPLICATION_SOURCE_SCHEMA, "version": 1, "name": "agent-example",
    }), encoding="utf-8")
    manifest = payload / "payload-invocation.json"
    manifest.write_text(json.dumps({
        "schema": generator.SCHEMA, "version": 1,
        "command": "agent-example", "module": "agent_example",
        "purpose": "Example command", "runtimeRoot": ".agent-example",
        "noSelfProvisionEnv": "EXAMPLE_NO_PROVISION",
        "payloadRootEnv": "EXAMPLE_PAYLOAD_ROOT",
        "payloadDispatcher": {"posix": "scripts/dispatch.sh", "windows": "scripts/dispatch.ps1"},
        **extra,
    }), encoding="utf-8")
    return manifest


def _home(tmp_path: Path, selector: bytes | None = b"new\n", version: str = "1.0.0") -> Path:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    slot = suite / "apps" / "agent-example" / "versions" / version
    slot.mkdir(parents=True)
    if selector is not None:
        (suite / "install-footprint").write_bytes(selector)
    (suite / "apps" / "agent-example" / "current-version").write_text(version + "\n")
    (slot / "agent-example.ps1").write_text(
        "'ROUTED'\n'payload=' + [string]$env:EXAMPLE_PAYLOAD_ROOT\n$args\n"
        "'root=' + [string]$env:AGENT_EXAMPLE_HOME\nexit 31\n",
        encoding="utf-8",
    )
    shell = slot / "agent-example.sh"
    shell.write_text(
        '#!/bin/sh\necho ROUTED\necho "payload=${EXAMPLE_PAYLOAD_ROOT:-}"\n'
        'for a in "$@"; do echo "$a"; done\necho "root=${AGENT_EXAMPLE_HOME:-}"\nexit 31\n',
        encoding="utf-8",
    )
    shell.chmod(0o755)
    return home


def _hosts() -> list[str]:
    return ["sh", "pwsh", "powershell.exe"]


def _command(host: str) -> str | None:
    if host == "sh" and os.name == "nt":
        executable = Path(r"C:\Program Files\Git\bin\bash.exe")
        return str(executable) if executable.is_file() else None
    return shutil.which(host)


def _posix(path: Path) -> str:
    text = str(path)
    return "/" + text[0].lower() + text[2:].replace("\\", "/") if os.name == "nt" else text


def _run(
    manifest: Path, home: Path, host: str, helpers: Path | None = None, **env: str,
) -> subprocess.CompletedProcess[str]:
    command = _command(host)
    if not command:
        pytest.skip(f"{host} unavailable")
    launcher = manifest.parent / "bin" / ("agent-example" + ("" if host == "sh" else ".ps1"))
    argv = [command, str(launcher)] if host == "sh" else [command, "-NoProfile", "-File", str(launcher)]
    if helpers is not None:
        # Git Bash's wrapper prepends its own tools, so put helpers first from inside.
        argv = [command, "-c", 'PATH="$1:$PATH"; export PATH; shift; exec sh "$@"', "_",
                _posix(helpers), str(launcher)]
    base = {
        key: value for key, value in os.environ.items()
        if key not in {
            "AGENT_HOME", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_EXAMPLE_HOME",
            "COPILOT_EXTENSIONS_BOOT_TRACE",
        }
    }
    base.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "EXAMPLE_PAYLOAD_ROOT": "stale", "EXAMPLE_NO_PROVISION": "1",
    })
    base.update(env)
    return subprocess.run(
        [*argv, "first", "two words"], env=base, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize("host", _hosts())
@pytest.mark.parametrize("selector", [b"new", b"new\n", b"new\r\n"])
def test_selected_new_footprint_routes_to_slot(tmp_path: Path, host: str, selector: bytes) -> None:
    manifest = _manifest(tmp_path)
    generator.process_manifest(manifest, check=False)
    result = _run(manifest, _home(tmp_path, selector), host)
    assert result.returncode == ROUTED_EXIT, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[:4] == ["ROUTED", "payload=", "first", "two words"]
    assert lines[4].replace("\\", "/").endswith("/.copilot-extensions/apps/agent-example"), lines


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
def test_powershell_hand_off_restores_the_root_environment(tmp_path: Path, host: str) -> None:
    command = _command(host)
    if not command:
        pytest.skip(f"{host} unavailable")
    manifest = _manifest(tmp_path)
    generator.process_manifest(manifest, check=False)
    home = _home(tmp_path)
    launcher = str(manifest.parent / "bin" / "agent-example.ps1").replace("'", "''")
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"AGENT_HOME", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_EXAMPLE_HOME"}
    }
    env.update({"HOME": str(home), "USERPROFILE": str(home), "EXAMPLE_NO_PROVISION": "1"})
    result = subprocess.run(
        [command, "-NoProfile", "-Command",
         f"& '{launcher}'; 'exit=' + $LASTEXITCODE; 'after=' + [string]$env:AGENT_EXAMPLE_HOME"],
        env=env, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = result.stdout.splitlines()
    assert lines[0] == "ROUTED", result.stdout + result.stderr
    assert f"exit={ROUTED_EXIT}" in lines and lines[-1] == "after=", lines


@pytest.mark.parametrize("host", _hosts())
@pytest.mark.parametrize("case", [
    "legacy-selector", "missing-selector", "padded-selector", "upper-selector",
    "context", "foreign-agent-home", "foreign-root", "marketplaces",
    "missing-slot-command", "invalid-version", "missing-version",
])
def test_anything_unexpected_keeps_the_legacy_path(tmp_path: Path, host: str, case: str) -> None:
    selector = {
        "legacy-selector": b"legacy\n", "missing-selector": None,
        "padded-selector": b"new \n", "upper-selector": b"NEW\n",
    }.get(case, b"new\n")
    home = _home(tmp_path, selector, version="../1" if case == "invalid-version" else "1.0.0")
    suite = home / ".copilot-extensions"
    env: dict[str, str] = {}
    if case == "context":
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(tmp_path / "context.json")
    elif case == "foreign-agent-home":
        env["AGENT_HOME"] = str(tmp_path / "other-home")
    elif case == "foreign-root":
        env["AGENT_EXAMPLE_HOME"] = str(home / ".agent-example")
    elif case == "marketplaces":
        (suite / "marketplaces").mkdir()
    elif case == "missing-slot-command":
        slot = suite / "apps" / "agent-example" / "versions" / "1.0.0"
        (slot / "agent-example.ps1").unlink()
        (slot / "agent-example.sh").unlink()
    elif case == "missing-version":
        (suite / "apps" / "agent-example" / "current-version").unlink()
    manifest = _manifest(tmp_path)
    generator.process_manifest(manifest, check=False)
    result = _run(manifest, home, host, None, **env)
    assert result.returncode == LEGACY_EXIT, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "LEGACY"


@pytest.mark.parametrize("selector", [None, b"new", b"new\n", b"new\r\n", b"legacy\n", b"new\n\n", b"new\r"])
def test_posix_route_reads_markers_without_helper_processes(tmp_path: Path, selector: bytes | None) -> None:
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    log = tmp_path / "helpers.log"
    for name in ("cat", "cmp", "tr", "head", "od", "wc", "dd", "sed", "awk"):
        helper = helpers / name
        helper.write_bytes(f'#!/bin/sh\nprintf "%s\\n" {name} >> "$HELPER_LOG"\nexit 1\n'.encode())
        helper.chmod(0o755)
    manifest = _manifest(tmp_path)
    generator.process_manifest(manifest, check=False)
    result = _run(manifest, _home(tmp_path, selector), "sh", helpers=helpers, HELPER_LOG=_posix(log))
    routed = selector in {b"new", b"new\n", b"new\r\n"}
    assert result.returncode == (ROUTED_EXIT if routed else LEGACY_EXIT), result.stdout + result.stderr
    assert not log.exists(), log.read_text()


@pytest.mark.parametrize("host", _hosts())
def test_matching_root_environment_still_routes(tmp_path: Path, host: str) -> None:
    home = _home(tmp_path)
    manifest = _manifest(tmp_path)
    generator.process_manifest(manifest, check=False)
    root = home / ".copilot-extensions" / "apps" / "agent-example"
    if host == "sh" and os.name == "nt":
        pytest.skip("Git Bash rewrites Windows root spellings")
    result = _run(manifest, home, host, AGENT_EXAMPLE_HOME=str(root))
    assert result.returncode == ROUTED_EXIT, result.stdout + result.stderr


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("capable", [True, False])
def test_piped_input_routes_only_to_a_forwarding_slot(tmp_path: Path, host: str, capable: bool) -> None:
    command = _command(host)
    if not command:
        pytest.skip(f"{host} unavailable")
    manifest = _manifest(tmp_path, powershellPipelineInput=True)
    (manifest.parent / "scripts" / "dispatch.ps1").write_text(
        "'LEGACY'\n$input\nexit 23\n", encoding="utf-8",
    )
    generator.process_manifest(manifest, check=False)
    home = _home(tmp_path)
    slot = home / ".copilot-extensions" / "apps" / "agent-example" / "versions" / "1.0.0"
    # An older installed slot that predates pipeline forwarding never sees $input,
    # so a newer payload must keep piped calls on the legacy path.
    (slot / "agent-example.ps1").write_text(
        (rendering.SLOT_PIPELINE_INPUT_CAPABILITY + "\n" if capable else "")
        + "'ROUTED'\n$input\nexit 31\n",
        encoding="utf-8",
    )
    launcher = str(manifest.parent / "bin" / "agent-example.ps1").replace("'", "''")
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"AGENT_HOME", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_EXAMPLE_HOME"}
    }
    env.update({"HOME": str(home), "USERPROFILE": str(home), "EXAMPLE_NO_PROVISION": "1"})

    def run(script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [command, "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, capture_output=True, text=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    piped = run(f"'a', 'b c' | & '{launcher}'; exit $LASTEXITCODE")
    expected = ("ROUTED", ROUTED_EXIT) if capable else ("LEGACY", LEGACY_EXIT)
    assert piped.returncode == expected[1], piped.stdout + piped.stderr
    assert piped.stdout.splitlines() == [expected[0], "a", "b c"]
    direct = run(f"& '{launcher}'; exit $LASTEXITCODE")
    assert direct.returncode == ROUTED_EXIT, direct.stdout + direct.stderr
    assert direct.stdout.splitlines() == ["ROUTED"]


def test_pipeline_capability_mirrors_slot_launchers() -> None:
    binstubs = _load(
        "app_route_binstubs", ROOT / "libs" / "installer-engine" / "runtime_application_binstubs.py",
    )
    assert rendering.SLOT_PIPELINE_INPUT_CAPABILITY == binstubs.PIPELINE_INPUT_CAPABILITY
    launcher = binstubs.slot_binstubs("agent-example", "agent_example")["agent-example.ps1"]
    assert rendering.SLOT_PIPELINE_INPUT_CAPABILITY + "\n" in launcher


def test_protected_connectivity_never_routes(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, protectedConnectivity=True)
    data = generator.load_manifest(manifest)
    assert data["application"] is None
    generator.process_manifest(manifest, check=False)
    for name in ("agent-example", "agent-example.ps1"):
        assert "_app_route" not in (manifest.parent / "bin" / name).read_text(encoding="utf-8")
        assert "_appRoute" not in (manifest.parent / "bin" / name).read_text(encoding="utf-8")


def test_rejects_invalid_application_source(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    (manifest.parent / "application-source.json").write_text('{"name":"x"}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid application source"):
        generator.load_manifest(manifest)


def test_root_environments_mirror_application_projects() -> None:
    project = _load("app_route_project", ROOT / "tools" / "runtime_application_project.py")
    names = set(project._ROOTS) | {"agent-ssh", "agent-logger", "example-app"}
    for name in names:
        assert rendering.application_root_environment(name) == project.root_binding(name)[0]
