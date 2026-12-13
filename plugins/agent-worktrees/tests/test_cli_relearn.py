"""Strictly typed tests for Wave 2B PATH-first guidance, MIGRATION_MAP, and CLI Re-Learn."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
from agent_worktrees import __main__ as aw_main
from agent_worktrees import cli_relearn

_PF_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "path_first_guidance.py"


def _load_pf_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("path_first_guidance_under_test", _PF_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_map_rewrites_verbs_with_stderr_notice_and_reverts_on_guid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))

    # Silent back-compat alias (`pr-create`) emits no stderr notice.
    assert cli_relearn.apply_migration_map(["pr-create", "--json"]) == ["create-pr", "--json"]
    assert capsys.readouterr().err == ""

    # Guessed alias (`ls`) rewrites to `list` AND emits a 1-line `[CLI-UPDATED]` notice.
    assert cli_relearn.apply_migration_map(["ls", "--json"]) == ["list", "--json"]
    assert "[CLI-UPDATED]" in capsys.readouterr().err

    # Compound alias (`claims-show`) expands to multi-token `claims show`.
    assert cli_relearn.apply_migration_map(["claims-show", "--json"]) == [
        "claims",
        "show",
        "--json",
    ]
    capsys.readouterr()

    # Tripping CLI_RELEARN_GUID disables non-permanent rewrites immediately (<1s revert).
    assert aw_main.main(["killswitch", "trip", cli_relearn.CLI_RELEARN_GUID, "--json"]) == 0
    capsys.readouterr()
    assert cli_relearn.apply_migration_map(["ls", "--json"]) == ["ls", "--json"]


def test_pr_watch_and_unknown_subcommand_emit_relearn_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))

    # Calling `pr-watch 16266 --json` without `wait <repo>` emits structured JSON hint.
    rc = cli_relearn.check_pr_watch_relearn(["16266", "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "missing-pr-watch-subverb"
    assert "pr-watch wait" in payload["expected"]

    # Unknown subcommand (`finlize --json`) suggests `finalize` via fuzzy match.
    rc_unk = cli_relearn.render_unknown_subcommand(
        "finlize", ["--json"], ["list", "status", "finalize", "create"]
    )
    assert rc_unk == 2
    unk_payload = json.loads(capsys.readouterr().out)
    assert "finalize" in unk_payload["suggestions"]
    assert "DATA" in unk_payload["palette"]


def test_agent_worktrees_bare_invocation_refused_in_agent_session_unless_force_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-agent-guard")

    bare_calls: list[bool] = []

    def fake_bare(has_proj: bool) -> int:
        bare_calls.append(has_proj)
        return 0

    monkeypatch.setattr(aw_main, "dispatch_bare_invocation", fake_bare)

    # Default in agent session: bare invocation refuses interactive TUI with exit 2.
    assert aw_main.main([]) == 2
    assert bare_calls == []
    assert "[CLI-RELEARN]" in capsys.readouterr().err

    # `--force-tty` bypasses the guard cleanly.
    assert aw_main.main(["--force-tty"]) == 0
    assert len(bare_calls) == 1


def test_path_first_helper_rewrites_anti_path_prose_and_honors_killswitch(
    tmp_path: Path,
) -> None:
    pf = _load_pf_helper()
    assert pf.path_first_enabled(home=tmp_path, environ={}) is True
    assert (
        pf.path_first_enabled(
            home=tmp_path,
            environ={"CE_KILLSWITCH": str(pf.PATH_FIRST_GUIDANCE_GUID)},
        )
        is False
    )

    sample = (
        "## agent-dispatch session command catalog\n\n"
        "Invoke the exact `argv` below. Do not search `PATH` or substitute a "
        "same-named command from another payload.\n"
    )
    rewritten = str(pf.rewrite_anti_path_prose(sample))
    assert "Do not search `PATH`" not in rewritten
    assert "directly on `PATH`" in rewritten


def test_stdlib_fallback_yaml_json_parity_and_project_prefixed_relearn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    pf = _load_pf_helper()
    # Force stdlib-only evaluation (`agent_killswitch` unavailable).
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)
    yaml_file = tmp_path / ".copilot-extensions" / "killswitches.yaml"
    yaml_file.parent.mkdir(parents=True)

    # 1. GUID entry with `tripped: false` must NOT disable PATH-first guidance.
    yaml_file.write_text(
        f"version: 1\ntripped_guids:\n  {pf.PATH_FIRST_GUIDANCE_GUID}:\n    tripped: false\n",
        encoding="utf-8",
    )
    assert pf.path_first_enabled(home=tmp_path, environ={}) is True

    # 2. Persisted parent subsystem `hooks: false` disables PATH-first guidance without library.
    yaml_file.write_text("version: 1\nsubsystems:\n  hooks: false\n", encoding="utf-8")
    assert pf.path_first_enabled(home=tmp_path, environ={}) is False

    # 3. JSON fallback table parity (`hooks.session_start` tripped vs enabled).
    yaml_file.unlink()
    json_file = tmp_path / ".copilot-extensions" / "killSwitches" / "killswitch-table.json"
    json_file.parent.mkdir(parents=True)
    json_file.write_text(
        json.dumps({"subsystems": {"hooks.session_start": {"tripped": True}}}),
        encoding="utf-8",
    )
    assert pf.path_first_enabled(home=tmp_path, environ={}) is False


def test_project_prefixed_aliases_headless_acp_exempt_and_manager_force_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-r2")

    # Headless `--acp` / `--stdio` passthrough launches are never blocked by the TUI guard.
    assert (
        cli_relearn.guard_agent_interactive_launch(
            force_tty=False, passthrough_args=["--", "--acp", "--stdio"]
        )
        is None
    )

    # Legacy on-disk Manager without `killswitch_cli.py` omits `--force-tty`; new gets it.
    old_mgr_root = tmp_path / "old-mgr"
    (old_mgr_root / "bin").mkdir(parents=True)
    (old_mgr_root / "src" / "worktree_manager").mkdir(parents=True)
    old_bin = old_mgr_root / "bin" / "worktree-manager"
    old_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    (old_mgr_root / "src" / "worktree_manager" / "__main__.py").write_text("", encoding="utf-8")
    assert cli_relearn.manager_supports_force_tty([str(old_bin)]) is False
    (old_mgr_root / "src" / "worktree_manager" / "killswitch_cli.py").write_text(
        "", encoding="utf-8"
    )
    assert cli_relearn.manager_supports_force_tty([str(old_bin)]) is True

    # Project-prefixed and `worktrees`-folded invocations rewrite cleanly.
    assert aw_main.main(["--project", "example", "killswitches", "guids", "--json"]) == 0
    assert "[CLI-UPDATED]" in capsys.readouterr().err
    assert (
        aw_main.main(["--project", "example", "worktrees", "killswitches", "guids", "--json"]) == 0
    )
    assert "[CLI-UPDATED]" in capsys.readouterr().err
