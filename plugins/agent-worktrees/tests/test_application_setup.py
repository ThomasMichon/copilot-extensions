"""Source-application compatibility publication and private setup dispatch."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from agent_worktrees import _shutdown_exit, application_setup, current_roster_entry, installer

PLUGIN = Path(__file__).resolve().parents[1]
RESOLVERS = ("resolve-runtime.ps1", "resolve-runtime.sh")


@pytest.fixture
def application(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "application"
    slot = root / "versions" / "1.2.3"
    slot.mkdir(parents=True)
    (slot / "application.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    commands = tmp_path / "commands"
    commands.mkdir()
    monkeypatch.setattr(installer, "local_bin", lambda: commands)
    monkeypatch.setattr(installer, "scripts_dir", lambda: PLUGIN / "scripts")
    snapshot: dict[str, Any] = {"projects": {"demo": {}}}
    registry = installer.projects_yaml_path()
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps(snapshot), encoding="utf-8")

    def read_registry(*, strict: bool = False) -> dict[str, Any]:
        return snapshot

    monkeypatch.setattr(installer, "read_projects_registry", read_registry)
    return root, commands


def test_setup_publishes_readers_and_preserves_commands(
    application: tuple[Path, Path],
) -> None:
    root, commands = application
    registry = installer.projects_yaml_path().read_bytes()
    stale = commands / "prior.cmd"
    stale.write_bytes(b"retained old command\n")

    assert application_setup.setup_application() == 0
    for name in RESOLVERS:
        assert (root / "bin" / name).read_bytes() == (PLUGIN / "scripts" / name).read_bytes()
    first = {path: path.read_bytes() for path, _ in installer._project_binstub_specs("demo")}
    assert application_setup.setup_application() == 0
    assert {path: path.read_bytes() for path in first} == first
    assert installer.projects_yaml_path().read_bytes() == registry
    assert stale.read_bytes() == b"retained old command\n"
    receipt = installer._read_receipt("demo")
    assert receipt is not None
    assert receipt["owner"]["payload_root"] == root.as_posix()


@pytest.mark.parametrize("missing", RESOLVERS)
def test_setup_requires_both_readers_before_publication(
    application: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, missing: str,
) -> None:
    root, commands = application
    assets = tmp_path / "assets"
    assets.mkdir()
    for name in RESOLVERS:
        if name != missing:
            (assets / name).write_bytes((PLUGIN / "scripts" / name).read_bytes())
    monkeypatch.setattr(installer, "scripts_dir", lambda: assets)
    previous = root / "bin" / "resolve-runtime.ps1"
    previous.parent.mkdir()
    previous.write_bytes(b"retained resolver\n")
    registry = installer.projects_yaml_path().read_bytes()

    assert application_setup.setup_application() == 1
    assert previous.read_bytes() == b"retained resolver\n"
    assert not (root / "bin" / "resolve-runtime.sh").exists()
    assert not list(commands.iterdir())
    assert installer.projects_yaml_path().read_bytes() == registry


def test_readers_do_not_follow_an_indirect_command_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "application"
    root.mkdir()
    outside = tmp_path / "other-installation"
    outside.mkdir()
    try:
        (root / "bin").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    retained = outside / "resolve-runtime.ps1"
    retained.write_bytes(b"other installation\n")
    monkeypatch.setattr(installer, "scripts_dir", lambda: PLUGIN / "scripts")

    assert not application_setup._deploy_runtime_resolvers(root)
    assert retained.read_bytes() == b"other installation\n"
    assert not (outside / "resolve-runtime.sh").exists()


@pytest.mark.parametrize(
    ("arguments", "source_setup"),
    [
        (["__source-setup"], True),
        (["__source-start"], False),
        (["__source-setup", "--unknown"], False),
    ],
)
def test_setup_dispatch_retains_the_existing_shutdown_owner(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], source_setup: bool,
) -> None:
    captured: list[Callable[[], int]] = []

    def legacy() -> int:
        return 17

    def capture(handler: Callable[[], int]) -> None:
        captured.append(handler)

    monkeypatch.setattr(sys, "argv", ["agent-worktrees", *arguments])
    monkeypatch.setattr(_shutdown_exit, "run_and_exit", capture)
    current_roster_entry.run_legacy_console(legacy)
    assert captured == [application_setup.setup_application if source_setup else legacy]


def _posix_path(path: Path) -> str:
    value = path.as_posix()
    return "/" + value[0].lower() + value[2:] if os.name == "nt" else value


def _shell_executable(host: str) -> str:
    executable = shutil.which(host)
    if host in ("bash", "sh") and os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin" / f"{host}.exe" if git else None
        executable = str(candidate) if candidate and candidate.is_file() else None
    if not executable:
        pytest.skip(f"{host} unavailable")
    return executable


def _make_complete_slot(root: Path, version: str) -> Path:
    slot = root / "versions" / version
    py_bin = slot / ".venv" / "bin" / "python"
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py_bin.chmod(0o755)
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-12-22T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    return py_bin


@pytest.mark.parametrize("host", ["sh", "bash", "pwsh"])
def test_published_app_resolver_defaults_to_app_root_without_agent_rt_root(
    host: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published <app>/bin/resolve-runtime.{ps1,sh} defaults to its application root
    across POSIX sh, bash (including relative sourcing), and pwsh when older callers
    source it without AGENT_RT_ROOT on a cold new-footprint host, and still honors
    completed rollback follow records."""
    home = tmp_path / "home"
    legacy_root = home / ".agent-worktrees"
    app_root = home / ".copilot-extensions" / "apps" / "agent-worktrees"
    legacy_py = _make_complete_slot(legacy_root, "1.0.0")
    app_py = _make_complete_slot(app_root, "2.0.0")
    monkeypatch.setattr(installer, "scripts_dir", lambda: PLUGIN / "scripts")
    assert application_setup._deploy_runtime_resolvers(app_root, app_default=True)

    published = app_root / "bin" / ("resolve-runtime.ps1" if host == "pwsh" else "resolve-runtime.sh")
    unisolated = {
        "AGENT_RT_ROOT", "AGENT_RT_FOLLOW", "AGENT_RT_FENCE_WAIT",
        "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_BOOT_TRACE",
        "COPILOT_EXTENSIONS_CONTEXT",
    }
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _source_published(
        *,
        relative: bool = False,
        raw_script_copy: bool = False,
        repeated_sep_home: bool = False,
        explicit_rt_root: bool = False,
    ) -> Path | None:
        executable = _shell_executable(host)
        environ = {k: v for k, v in os.environ.items() if k.upper() not in unisolated}
        target = published
        if raw_script_copy and host == "bash":
            shutil.copy2(PLUGIN / "scripts" / "resolve-runtime.sh", published)
        cwd = app_root if relative else tmp_path
        if host in ("sh", "bash"):
            home_str = _posix_path(home)
            if repeated_sep_home:
                parent, _, leaf = home_str.rpartition("/")
                home_str = f"{parent}//{leaf}/"
            environ["HOME"] = home_str
            if explicit_rt_root:
                environ["AGENT_RT_ROOT"] = _posix_path(app_root)
            if relative:
                argv = [
                    executable, "-c",
                    f"set -eu; cd '{_posix_path(app_root)}'; . 'bin/resolve-runtime.sh'; printf '%s' \"$AW_PY\"",
                ]
            else:
                argv = [executable, "-c", f"set -eu; . '{_posix_path(target)}'; printf '%s' \"$AW_PY\""]
        else:
            environ["USERPROFILE"] = str(home)
            environ["HOME"] = str(home)
            if explicit_rt_root:
                environ["AGENT_RT_ROOT"] = str(app_root)
            rel_ps1 = ".\\bin\\resolve-runtime.ps1" if os.name == "nt" else "./bin/resolve-runtime.ps1"
            source_arg = rel_ps1 if relative else str(target)
            quoted = source_arg.replace("'", "''")
            argv = [
                executable, "-NoProfile", "-NonInteractive", "-Command",
                f". '{quoted}'; [Console]::Out.Write($AwPy)",
            ]
        result = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, env=environ, timeout=60,
            stdin=subprocess.DEVNULL, creationflags=no_window, check=False,
        )
        assert result.returncode == 0, result.stderr
        text = result.stdout.strip()
        if not text:
            return None
        if host in ("sh", "bash") and os.name == "nt" and text.startswith("/"):
            text = f"{text[1].upper()}:{text[2:]}"
        return Path(text)

    # 1. Cold install-footprint=new host: no migration record, no AGENT_RT_ROOT.
    assert _source_published() == app_py
    # 2. Relative bin/resolve-runtime.sh sourcing from app_root works even on an un-marked copy.
    if host == "bash":
        assert _source_published(relative=True, raw_script_copy=True) == app_py
        assert application_setup._deploy_runtime_resolvers(app_root, app_default=True)

    # 3. Completed rollback to legacy redirects back to legacy (including repeated separators in HOME
    #    with a normalized AGENT_RT_ROOT passed by the launcher).
    mig_dir = home / ".copilot-extensions" / "footprint-migration"
    mig_dir.mkdir(parents=True, exist_ok=True)
    (mig_dir / "selected.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.footprint-follow",
            "version": 1,
            "migrationId": "m-1",
            "direction": "backward",
            "selector": "legacy",
            "completedAt": "2026-12-22T00:00:00Z",
            "roots": [{"app": "agent-worktrees", "kind": "app", "legacy": str(legacy_root), "new": str(app_root)}],
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    (home / ".copilot-extensions" / "install-footprint").write_text("legacy\n", encoding="ascii")
    assert _source_published() == legacy_py
    if host in ("sh", "bash"):
        assert _source_published(repeated_sep_home=True, explicit_rt_root=True) == legacy_py
        # Recovery block with repeated separators in HOME and normalized AGENT_RT_ROOT.
        (home / ".copilot-extensions" / "install-footprint").write_text("corrupt\n", encoding="ascii")
        (mig_dir / "recovery").write_text("m-rec\n", encoding="ascii")
        assert _source_published(repeated_sep_home=True, explicit_rt_root=True) is None
