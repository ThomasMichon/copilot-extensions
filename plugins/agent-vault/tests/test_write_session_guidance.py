from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / "scripts" / "write_session_guidance.py"
SPEC = importlib.util.spec_from_file_location("vault_guidance", SCRIPT)
assert SPEC and SPEC.loader
writer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = writer
SPEC.loader.exec_module(writer)


def _target(home: Path) -> Path:
    return (
        home / ".copilot" / "session-state" / "session-1" / "instructions"
        / "agent-vault" / "session-guidance.instructions.md"
    )


def test_writes_catalog_and_replaces_stale_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(writer, "_run_producer", lambda *args: "catalog")
    target = _target(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("stale", encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert "catalog" in target.read_text(encoding="utf-8")
    assert "stale" not in target.read_text(encoding="utf-8")


def test_rejects_invalid_session_ids_without_running_producer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        writer, "_run_producer",
        lambda *args: pytest.fail("producer must not run"),
    )
    for session_id in ("", "../escape", "slash/value", "a" * 129):
        assert not writer.write_session_guidance(
            {"sessionId": session_id}, home=tmp_path
        )
    assert not (tmp_path / ".copilot").exists()


def test_rejects_ancestor_symlink_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(writer, "_run_producer", lambda *args: "catalog")
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (tmp_path / ".copilot").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    assert not writer.write_session_guidance(
        {"sessionId": "session-1"}, home=tmp_path
    )


def test_over_budget_output_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(writer, "_run_producer", lambda *args: "x" * 5000)
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    content = _target(tmp_path).read_text(encoding="utf-8")
    assert "omitted because" in content
    assert len(content.encode("utf-8")) <= writer._GUIDANCE_MAX_BYTES


def test_reparse_detection_is_fail_closed() -> None:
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
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"bad")))
    assert writer.main() == 0
    assert capsys.readouterr().out == "{}"


def test_wrapper_writes_exact_session_file(tmp_path: Path) -> None:
    shell = shutil.which("pwsh")
    if os.name == "nt":
        shell = shell or shutil.which("powershell.exe")
    if shell:
        command = [shell, "-NoProfile", "-File", str(PLUGIN / "scripts" / "write-session-guidance.ps1")]
    else:
        bash = shutil.which("bash")
        if not bash:
            pytest.skip("no supported shell")
        command = [bash, str(PLUGIN / "scripts" / "write-session-guidance.sh")]
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "COPILOT_PLUGIN_ROOT": str(PLUGIN)}
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    result = subprocess.run(
        command, input='{"sessionId":"session-1"}', text=True,
        capture_output=True,
        env=env,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    assert _target(home).is_file()


def test_hook_and_rule_contracts() -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    entries = hooks["hooks"]["sessionStart"]
    assert entries == []
    assert "write-session-guidance" not in json.dumps(entries)
    assert "emit-command-catalog" not in json.dumps(entries)
    declaration = json.loads(
        (PLUGIN / "session-context.json").read_text(encoding="utf-8")
    )
    assert declaration["contributors"] == []
    assert declaration["sessionStart"]["context"] == "none"
    assert not (PLUGIN / "instructions" / "session-guidance.instructions.md").exists()
    pointer = (PLUGIN / "rules" / "session-guidance.mdc").read_text(encoding="utf-8")
    assert pointer.startswith("---\ndescription: '")
    assert "\nalwaysApply: true\n---\n" in pointer
    assert "](" not in pointer
    assert "agent-vault" in pointer
    assert "session-guidance.instructions.md" not in pointer


def test_vault_engagement_protocol_documented() -> None:
    skill = (PLUGIN / "skills" / "agent-vault" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.isascii()
    assert len(skill.splitlines()) < 500
    flat = " ".join(skill.split())
    for clause in (
        "## When Vault reports locked (Vault-Engagement Protocol)",
        "no automatic dialog, toast, or mobile notification",
        "agent-vault which --json",
        "agent-vault cache-status --json",
        "agent-vault cache-verify",
        "in-memory unlocked RAM cache only",
        "when `owner` is `selected-service`, use the configured service/consumer route",
        "declaring the entry in `cache_entries` or `cache_manifests`",
        "Prepare ONE consolidated Vault Docket",
        "Send ONE operator-reachable notification packet",
    ):
        assert clause in flat, clause

