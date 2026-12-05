"""Tests for the agent-containers session guidance writer."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_PLUGIN = Path(__file__).resolve().parents[1]
_SCRIPT = _PLUGIN / "scripts" / "write_session_guidance.py"
_SPEC = importlib.util.spec_from_file_location("agent_containers_guidance_writer_under_test", _SCRIPT)
assert _SPEC and _SPEC.loader
writer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = writer
_SPEC.loader.exec_module(writer)


def _target(home: Path) -> Path:
    return (
        home
        / ".copilot"
        / "session-state"
        / "session-1"
        / "instructions"
        / "agent-containers"
        / "session-guidance.instructions.md"
    )


def test_writes_command_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        writer,
        "_run_contributor",
        lambda root, stem, payload: "## Agent Containers session command catalog\n\ncatalog",
    )
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert _target(tmp_path).read_text(encoding="utf-8") == (
        "# Agent Containers session guidance\n\n"
        "## Agent Containers session command catalog\n\ncatalog\n"
    )


def test_no_content_replaces_stale_guidance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "")
    target = _target(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("stale guidance", encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    content = target.read_text(encoding="utf-8")
    assert "stale guidance" not in content
    assert "unavailable" in content


def test_over_budget_content_writes_explicit_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        writer, "_run_contributor", lambda root, stem, payload: "x" * 5000
    )
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert "omitted because" in _target(tmp_path).read_text(encoding="utf-8")


@pytest.mark.parametrize("session_id", ("", "../escape", "slash/value", "a" * 129))
def test_rejects_unsafe_session_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_id: str
) -> None:
    monkeypatch.setattr(
        writer,
        "_run_contributor",
        lambda *args: pytest.fail("must not run for an unsafe session id"),
    )
    assert not writer.write_session_guidance({"sessionId": session_id}, home=tmp_path)
    assert not (tmp_path / ".copilot").exists()


@pytest.mark.parametrize("component", (".copilot", "session-state", "session-1"))
def test_rejects_ancestor_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, component: str
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "guidance")
    outside = tmp_path / "outside"
    outside.mkdir()
    if component == ".copilot":
        link = tmp_path / ".copilot"
    elif component == "session-state":
        copilot = tmp_path / ".copilot"
        copilot.mkdir()
        link = copilot / "session-state"
    else:
        state = tmp_path / ".copilot" / "session-state"
        state.mkdir(parents=True)
        link = state / "session-1"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    assert not writer.write_session_guidance(
        {"sessionId": "session-1"}, home=tmp_path
    )


def test_resolve_runtime_error_fails_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "guidance")
    original_resolve = Path.resolve

    def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path.name == "session-state":
            raise RuntimeError("symlink loop")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert not writer.write_session_guidance(
        {"sessionId": "session-1"}, home=tmp_path
    )


def test_reparse_detection_without_link_creation() -> None:
    path = SimpleNamespace(
        lstat=lambda: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
        )
    )
    assert writer._is_link_or_reparse(path)


def test_main_always_emits_empty_object(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(buffer=__import__("io").BytesIO(b"not json")),
    )
    assert writer.main() == 0
    assert capsys.readouterr().out == "{}"


def test_run_contributor_does_not_start_a_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "emit_command_catalog.py").write_text(
        'def render_context():\n    return "catalog"\n', encoding="utf-8",
    )
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("catalog must render in process"),
    )
    assert writer._run_contributor(tmp_path, "emit-command-catalog", b"{}") == "catalog"
    assert not (scripts / "__pycache__").exists()


@pytest.mark.timeout(45)
def test_powershell_wrapper_writes_bounded_session_file(tmp_path: Path) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    home = tmp_path / "home"
    home.mkdir()
    payload = json.dumps({"sessionId": "session-1", "source": "copilot-cli"})
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "COPILOT_PLUGIN_ROOT": str(_PLUGIN),
        # Every test invocation uses a fresh HOME, so pwsh never finds a
        # cached "last checked" timestamp and would otherwise attempt a
        # real network call on every run (an update-notification check --
        # see about_Update_Notifications). That network dependency serves
        # no purpose for a non-interactive, one-shot script and is a
        # plausible source of CI-only latency; disable it outright.
        "POWERSHELL_UPDATECHECK": "Off",
    }
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(_PLUGIN / "scripts" / "write-session-guidance.ps1"),
        ],
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert content.startswith("# Agent Containers session guidance\n\n")
    assert len(content.encode("utf-8")) <= writer._GUIDANCE_MAX_BYTES


def test_hook_and_rule_contracts() -> None:
    hooks = json.loads((_PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    entries = hooks["hooks"]["sessionStart"]
    assert not any(
        "write-session-guidance" in entry.get("bash", "")
        or "write-session-guidance" in entry.get("powershell", "")
        for entry in entries
    )

    assert not (_PLUGIN / "instruction-projections.json").exists()
    assert not (_PLUGIN / "instructions" / "session-guidance.instructions.md").exists()
    pointer = (_PLUGIN / "rules" / "session-guidance.mdc").read_text(encoding="utf-8")
    assert pointer.startswith("---\ndescription: '")
    assert "\nalwaysApply: true\n---\n" in pointer
    assert "](" not in pointer
    assert "already-disclosed session folder" in pointer
    assert "instructions/agent-containers/session-guidance.instructions.md" in pointer
    assert ".local/bin/agent-containers" in pointer
    assert "~/.copilot/session-state" not in pointer
