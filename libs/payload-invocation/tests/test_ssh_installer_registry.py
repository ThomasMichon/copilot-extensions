"""Standalone registry fallbacks use prepared Python and the bundled reader."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)
from test_codespaces_installer_construction import _function

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]
READER_FILES = ("resolve_effective_config.py", "config_schema.py", "config_yaml.py")
SCENARIOS = (
    "path", "plain-path", "srcroot", "home", "missing-library", "invalid", "unprepared",
    "missing-uv", "missing-reader", "partial-reader", "vendored", "checkout",
    "source-qualified", "no-registry",
)


def _program(seed: Seed, shell: str, library: str) -> str:
    plugin = json.loads((seed.scripts.parent / "plugin.json").read_text())["name"]
    bridge = plugin == "agent-bridge"
    title = "Bridge" if bridge else "Ssh"
    if shell == "bash":
        descriptors = "".join(
            f"exec {fd}>{_quote(seed.root.parent / ('registry-fd-' + str(fd)), shell)}\n"
            for fd in range(5, 10)
        )
        writes = "".join(f"printf retained >&{fd}\n" for fd in range(5, 10))
        marker = _quote(seed.root.parent / "registry-parent-exit", shell)
        return (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nACTION=inspect\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            + "\n".join(_function(seed, shell, name) for name in (
                "_bootstrap_python", "_resolve_vendored_lib",
            )) + "\n"
            + descriptors
            + f"_registry_parent_exit() {{ printf parent > {marker}; }}\n"
            + "trap _registry_parent_exit EXIT\n"
            + f"export BASH_ENV={_quote(seed.root.parent / 'registry-startup.sh', shell)}\n"
            + 'export ENV="$BASH_ENV"\n'
            "before=$(export -p)\n"
            f"value=$(_resolve_vendored_lib {_quote(library, shell)}) || :\n"
            '[[ "$(export -p)" == "$before" ]] || exit 8\n'
            + f"[[ ! -e {marker} ]] || exit 9\n"
            + writes
            + 'printf "%s" "$value"\n'
        )
    return (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n"
        f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        f"$PluginDir={_quote(seed.scripts.parent, shell)}\n"
        "$WheelProfile=''\n$Action='inspect'\n$script:driverPython=$null\n"
        f"$script:{title}InstallerSelection=$null\n"
        f"$InstallDir={_quote(seed.root, shell)}\n"
        + "\n".join(_function(seed, shell, name) for name in (
            "Get-BootstrapPython", "Resolve-VendoredLib",
        )) + "\n"
        "$before=Get-ChildItem Env: | Sort-Object Name | Select-Object Name,Value | ConvertTo-Json -Compress\n"
        f"try {{ $value=Resolve-VendoredLib -LibName {_quote(library, shell)} }}\n"
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 7 }\n"
        "$after=Get-ChildItem Env: | Sort-Object Name | Select-Object Name,Value | ConvertTo-Json -Compress\n"
        "if ($before -cne $after) { throw 'Registry lookup changed caller environment' }\n$value\n"
    )


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-ssh", "agent-bridge"), indirect=True)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_registry_fallback(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    library_name = "fixture'lib"
    home = Path(seed.env["HOME"])
    checkout = home / "registry Ren\u00e9 \u03bb \U0001f680's" / "copilot-extensions"
    library = checkout / "libs" / library_name
    library.mkdir(parents=True)
    if scenario != "missing-library":
        (library / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    repositories = (
        "repos:\n  other.repo: {}\n  .hidden: {}\n  owner/repo: {}\n"
        "  2026-notes: {}\n  other repo: {}\n  nan: {}\n  inf: {}\n"
        "  true: {}\n  null: {}\n  owner's repo: {}\n"
        "  \"other: repo\": {}\n  \"copilot-extensions\":\n"
    )
    path = "~/" + checkout.relative_to(home).as_posix() if scenario == "home" else str(checkout)
    content = (
        "srcroot: " + json.dumps(str(checkout.parent)) + "\n" + repositories + "    class: worktree\n"
        if scenario == "srcroot" else repositories + "    path: " + json.dumps(path) + "\n"
    )
    if scenario == "plain-path":
        content = repositories + "    path: " + path + " # ignored 'quote\n"
    if scenario == "invalid":
        content = "repos: [invalid\n"
    content = content.replace(r"\u00e9", r"\xE9").replace(r"\ud83d\ude80", r"\U0001F680")
    registry = home / ".git-repos"
    if scenario != "no-registry":
        registry.write_bytes(
            (content.replace("\n", "\r\n") if materialized else content).encode("utf-8-sig"),
        )
    reader = seed.scripts
    if not materialized:
        reader = seed.scripts.parent.parent / "agent-index/scripts"
        reader.mkdir(parents=True)
        for name in READER_FILES:
            shutil.move(seed.scripts / name, reader / name)
    if scenario == "missing-reader":
        for name in READER_FILES:
            (reader / name).unlink()
    if scenario == "partial-reader":
        (reader / "config_yaml.py").unlink()
    if scenario == "missing-uv":
        seed.uv.rename(seed.uv.with_name("unavailable-" + seed.uv.name))
    if scenario == "unprepared":
        store = home / "empty-store"
        store.mkdir()
        seed.env["UV_PYTHON_INSTALL_DIR"] = str(store)
    fallback = home / "src/copilot-extensions/libs" / library_name
    fallback_cases = {
        "invalid", "unprepared", "missing-uv", "missing-reader", "partial-reader", "no-registry",
    }
    expected: Path | None = library
    if scenario in fallback_cases:
        expected = fallback
    elif scenario in {"vendored", "checkout"}:
        expected = (
            seed.scripts.parent / "libs" if scenario == "vendored"
            else seed.scripts.parent.parents[1] / "libs"
        ) / library_name
    elif scenario in {"missing-library", "source-qualified"}:
        expected = None
    if expected is not None and expected != library:
        expected.mkdir(parents=True)
        (expected / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    if scenario == "source-qualified":
        (seed.scripts.parent / "runtime-source.json").write_text("{}", encoding="utf-8")
    before_registry = registry.read_bytes() if registry.exists() else None
    before_runtime = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    if shell == "bash":
        (seed.root.parent / "registry-startup.sh").write_text(
            "printf 'startup noise\\n'\n"
            f"printf ran > {_quote(seed.root.parent / 'registry-startup-ran', shell)}\n",
            encoding="utf-8",
        )
    code = _program(seed, shell, library_name)
    if shell == "bash":
        command = [support._host(shell), "--noprofile", "--norc", "-c", code]
    else:
        script = seed.scripts / "registry-probe.ps1"
        script.write_text(code, encoding="utf-8")
        command = [support._host(shell), "-NoProfile", "-File", str(script)]
    started = time.monotonic()
    result = subprocess.run(
        command, input="caller input\n", capture_output=True, text=True, encoding="utf-8",
        env=seed.env, cwd=home, timeout=40, creationflags=support.FLAGS,
    )
    elapsed = time.monotonic() - started
    if scenario == "source-qualified":
        assert "Source-qualified payload" in result.stderr, result
    else:
        assert result.returncode == 0, result.stdout + result.stderr
    if expected is None:
        assert not result.stdout.strip(), result
    else:
        assert Path(result.stdout.strip()).samefile(expected), result.stdout + result.stderr
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert not any("python install" in call for call in calls), calls
    if scenario in {"vendored", "checkout", "source-qualified", "missing-reader", "partial-reader", "no-registry"}:
        assert not calls, calls
    elif seed.scripts.parent.name == "agent-bridge" and scenario != "missing-uv":
        assert sum("python find " in call for call in calls) == 1, calls
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    if shell == "bash":
        assert not (seed.root.parent / "registry-startup-ran").exists()
        assert (seed.root.parent / "registry-parent-exit").read_text() == "parent"
        assert all(
            (seed.root.parent / f"registry-fd-{fd}").read_text() == "retained"
            for fd in range(5, 10)
        )
    assert (registry.read_bytes() if registry.exists() else None) == before_registry
    assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before_runtime
    assert not list(home.rglob("__pycache__"))
    record_property("ssh_installer_registry", json.dumps({
        "plugin": seed.scripts.parent.name,
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "network": "disabled", "helper_python": "3.11.18", "ambient_calls": 0,
        "seconds": elapsed, "uv_calls": len(calls),
    }))
