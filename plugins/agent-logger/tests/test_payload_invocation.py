from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_logger.segmenter.ramp_up import _render_brief

PLUGIN = Path(__file__).resolve().parents[1]
EXPECTED_COMMANDS = {
    "agent-logger",
    "collate-session",
    "prepare-session-log",
    "ramp-up-session",
    "read-session-digest",
    "session-sync",
}


def _capability_text() -> str:
    paths = [
        *sorted((PLUGIN / "skills").rglob("*.md")),
        *sorted((PLUGIN / "agents").rglob("*.md")),
    ]
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def test_payload_manifest_covers_every_runtime_command() -> None:
    manifest = json.loads(
        (PLUGIN / "payload-invocation.json").read_text(encoding="utf-8")
    )

    assert manifest["version"] == 2
    assert manifest["plugin"] == "agent-logger"
    assert manifest["legacyRuntimeRoot"] == ".agent-logger"
    assert manifest["installationContext"] == "required"
    assert manifest["payloadRootEnv"] == "AGENT_LOGGER_PAYLOAD_ROOT"
    assert manifest["payloadDispatcher"] == {
        "posix": "scripts/runtime-gate.sh",
        "windows": "scripts/runtime-gate.ps1",
    }
    assert {command["command"] for command in manifest["commands"]} == EXPECTED_COMMANDS

    posix = (PLUGIN / "bin" / "collate-session").read_text(encoding="utf-8")
    powershell = (PLUGIN / "bin" / "collate-session.ps1").read_text(
        encoding="utf-8"
    )
    assert "runtime-gate.sh" in posix
    assert "payload-dir" not in posix
    assert 'COPILOT_EXTENSIONS_PAYLOAD_MODULE="agent_logger.segmenter.collate"' in posix
    assert r"runtime-gate.ps1" in powershell
    assert "payload-dir" not in powershell
    assert (
        "$env:COPILOT_EXTENSIONS_PAYLOAD_MODULE = 'agent_logger.segmenter.collate'"
        in powershell
    )


def test_session_start_emits_payload_catalog_after_bootstrap() -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    session_hooks = hooks["hooks"]["sessionStart"]
    expected_order = [
        "register-cold-store-provider",
        "write-session-guidance",
    ]

    assert len(session_hooks) == 2
    assert "bootstrap-check" not in json.dumps(session_hooks)
    assert [
        next(name for name in expected_order if name in hook["bash"])
        for hook in session_hooks
    ] == expected_order
    for hook in session_hooks:
        for shell in ("bash", "powershell"):
            assert "COPILOT_PLUGIN_ROOT" in hook[shell]
            assert "'{}'" in hook[shell]


def test_agent_capabilities_use_command_specific_catalog_entries() -> None:
    text = _capability_text()

    for command in EXPECTED_COMMANDS:
        assert f'<agent-logger catalog "{command}" argv[0]>' in text
    assert "installed-plugins/*/agent-logger" not in text
    assert "~/.agent-logger/.venv" not in text
    assert "Ensure `agent-logger` is on PATH" not in text
    assert "If `agent-logger` is not on PATH" not in text
    assert "explicit service-management boundary" in text
    assert "explicit remote-management boundary" in text


def test_rampup_guidance_uses_effort_as_durable_intent() -> None:
    skill = (PLUGIN / "skills" / "ramp-up-session" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    agent = (PLUGIN / "agents" / "session-rampup.agent.md").read_text(
        encoding="utf-8"
    )
    normalized_agent = " ".join(agent.split())

    assert "effort-focus show --json" in skill
    assert "effort-focus show --json" in agent
    assert "canonical objective, plan, journal, and completion gate" in skill
    assert "only to recover immediate facts" in normalized_agent
    assert "skip deeper transcript reads entirely" in normalized_agent
    assert "--tail-turns 10" in agent
    assert "active_effort.active" in agent
    assert "do not pass the caller's local `effort_argv0` through" in skill


def test_progress_audit_has_a_separate_bounded_read_only_branch() -> None:
    agent = (PLUGIN / "agents" / "session-rampup.agent.md").read_text(
        encoding="utf-8"
    )
    branch = agent.split("## Progress-audit mode", 1)[1].split(
        "## Takeover/cleanup budget", 1
    )[0]
    text = " ".join(branch.split())
    for requirement in (
        "original limits/holds",
        "observation cutoff",
        "assigned chronological range",
        "read/output budget",
        "exact `digest_argv0`",
        "AGENT_LOGGER_NO_SELFPROVISION=1",
        "including on the remote host",
        "A refusal or missing runtime means unavailable evidence",
        "only when the caller permits tool-owned ephemeral collation",
        "unique `--output-dir <path>` for each reader's collation",
        "Never reuse the default per-session directory",
        "bound to that reader's returned directory",
        "Missing collation permission or command means missing evidence",
        "exact returned `digest_dir`",
        "do not re-run the default digest lookup",
        "If source selection or range coverage cannot be established, report that gap",
        "Read assigned chronological chunks fully within budget",
        "record the exact unreviewed span",
        "No whole-lifetime efficiency claim from a sampled range",
        "messages sent: none",
        "skip the takeover/cleanup procedure below",
    ):
        assert requirement in text, requirement
    assert agent.index("## Progress-audit mode") < agent.index("## Procedure")
    skill = (PLUGIN / "skills" / "ramp-up-session" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "`mode: progress-audit`" in skill


@pytest.mark.parametrize(
    ("module", "command"),
    [
        ("agent_logger.segmenter.collate", "collate-session"),
        ("agent_logger.segmenter.prepare_log", "prepare-session-log"),
        ("agent_logger.segmenter.ramp_up", "ramp-up-session"),
        ("agent_logger.segmenter.read_digest", "read-session-digest"),
    ],
)
def test_auxiliary_help_uses_public_command_name(module: str, command: str) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        value
        for value in (str(PLUGIN / "src"), env.get("PYTHONPATH", ""))
        if value
    )
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.startswith(f"usage: {command} ")


def test_ramp_brief_uses_caller_supplied_command_paths(tmp_path: Path) -> None:
    brief = _render_brief(
        session={"id": "example-session"},
        workspace={},
        session_start={},
        checkpoints=[],
        turns=[],
        snapshots=[],
        tail_turns=10,
        digest_dir=tmp_path,
        other_count=1,
    )

    assert "caller-supplied `digest_argv0`" in brief
    assert "caller-supplied ramp command" in brief
    assert "read-session-digest example-session" not in brief
    assert "`ramp-up-session" not in brief
