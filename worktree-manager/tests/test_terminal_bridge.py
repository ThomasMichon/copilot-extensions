"""Unit tests for the WezTerm + Worktree Manager terminal bridge."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import machine_roster, terminal_bridge, terminal_bridge_cli, wezterm_lua


def test_format_tab_title_encodes_machine_codename_id_disposition_and_pulse() -> None:
    title = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="windows",
        worktree_id="calm-otter-1a2b",
        dirty=True,
        live_pulse=True,
        mux_live=True,
    )
    assert title == f"[dev-box] calm-otter-1a2b {terminal_bridge.GLYPH_DIRTY} {terminal_bridge.GLYPH_PULSE}"

    wsl_parked = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="WSL",
        worktree_id="brisk-fern-22cc",
        recovery_candidate=True,
        mux_live=False,
    )
    assert wsl_parked == f"[dev-box/WSL] brisk-fern-22cc {terminal_bridge.GLYPH_PARKED}"

    attn = terminal_bridge.format_tab_title(
        machine="node-b",
        env="linux",
        worktree_id="quiet-fox-99ee",
        state="needs_attention",
    )
    assert attn == f"[node-b] quiet-fox-99ee {terminal_bridge.GLYPH_ATTN}"

    long_title = terminal_bridge.format_tab_title(
        machine="very-long-workstation-name",
        env="wsl",
        worktree_id="extremely-long-codename-" + ("x" * 100) + "-abcd",
        dirty=True,
        live_pulse=True,
    )
    assert len(long_title) <= 96
    assert "abcd" in long_title
    assert "\n" not in long_title


def test_build_direct_attach_and_parked_resume_argv() -> None:
    # psmux rejects tmux's '=' exact-match prefix; use bare target for psmux.
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=True,
        env="windows",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
    ) == ["psmux", "attach-session", "-t", "wt-calm-otter-1a2b"]

    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=True,
        env="linux",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
    ) == ["tmux", "attach-session", "-t", "=wt-calm-otter-1a2b"]

    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="brisk-fern-22cc",
        is_local=False,
        env="linux",
        mux_session="wt-brisk-fern-22cc",
        mux_live=True,
        ssh_alias="node-b",
        ssh_shell="bash",
    ) == ["ssh", "-t", "node-b", "tmux attach-session -t =wt-brisk-fern-22cc"]

    remote_pwsh = terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="brisk-fern-22cc",
        is_local=False,
        env="windows",
        mux_session="wt-brisk-fern-22cc",
        mux_live=True,
        ssh_alias="win-peer",
        ssh_shell="pwsh",
    )
    assert remote_pwsh[:3] == ["ssh", "-t", "win-peer"]
    assert "EncodedCommand" in remote_pwsh[3]

    # Remote entry without usable SSH profile must return [] instead of local command.
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="brisk-fern-22cc",
        is_local=False,
        env="linux",
        mux_session="wt-brisk-fern-22cc",
        mux_live=True,
        ssh_alias=None,
    ) == []
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="brisk-fern-22cc",
        is_local=False,
        env="linux",
        mux_session=None,
        mux_live=False,
        ssh_alias=None,
    ) == []

    parked = terminal_bridge.build_parked_resume_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        machine="dev-box",
        title="Investigate bridge",
        manager_command=["worktree-manager"],
    )
    assert parked == [
        "worktree-manager",
        "terminal",
        "parked-prompt",
        "--project",
        "demo-proj",
        "--worktree-id",
        "calm-otter-1a2b",
        "--machine",
        "dev-box",
        "--title",
        "Investigate bridge",
    ]

    with pytest.raises(ValueError):
        terminal_bridge.build_direct_attach_argv(
            project="bad project!",
            worktree_id="calm-otter-1a2b",
            is_local=True,
            env="linux",
            mux_session=None,
            mux_live=False,
        )


def test_read_warm_snapshot_merges_local_and_mirrored_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_roster, "selected_entries", lambda _project: [])

    # Uses real naming-free publication rows with reporting_context and boolean mux_session.
    def fake_resident(action: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if action == "worktrees-read":
            return {
                "ok": True,
                "reporting_context": {
                    "version": 1,
                    "status": "resolved",
                    "hostname": "dev-box-host",
                    "machine": "dev-box",
                    "environment": "windows",
                    "execution_machine": "dev-box",
                },
                "worktrees": [
                    {
                        "id": "calm-otter-1a2b",
                        "status": "active",
                        "state": "clean",
                        "dirty": False,
                        "mux_session": True,
                        "title": "Build bridge",
                    },
                    {
                        "id": "parked-owl-33dd",
                        "status": "active",
                        "state": "clean",
                        "mux_session": False,
                        "recovery_candidate": False,
                        "startup_policy": "reopen-tab",
                        "title": "After reboot",
                    },
                ],
            }
        if action == "fleet-mirror-read":
            return {
                "ok": True,
                "peers": [
                    {
                        "origin_env_id": "dev-box:wsl",
                        "conn_state": "live",
                        "reporting_context": {
                            "version": 1,
                            "status": "resolved",
                            "hostname": "dev-box-wsl",
                            "machine": "dev-box",
                            "environment": "wsl",
                            "execution_machine": "dev-box",
                        },
                    },
                    {
                        "origin_env_id": "node-b:linux",
                        "conn_state": "live",
                        "reporting_context": {"version": 1, "status": "unavailable"},
                    },
                ],
                "worktrees": [
                    {
                        "origin_env_id": "dev-box:wsl",
                        "wt": {
                            "id": "calm-otter-1a2b",
                            "status": "active",
                            "state": "dirty",
                            "mux_session": True,
                        },
                    },
                    {
                        "origin_env_id": "node-b:linux",
                        "wt": {
                            "id": "remote-fox-44ee",
                            "machine": "stale-name-must-not-revive",
                            "status": "active",
                            "state": "clean",
                            "mux_session": True,
                        },
                    },
                ],
            }
        return {"ok": False}

    snap = terminal_bridge.read_warm_snapshot(
        "demo-proj",
        resident_caller=fake_resident,
        manager_command=["worktree-manager"],
    )
    assert snap["ok"] is True
    assert snap["local_available"] is True
    assert snap["mirror_available"] is True
    # Windows and WSL rows sharing the same worktree_id are preserved as distinct origins.
    keys = [(e["origin_env_id"], e["worktree_id"]) for e in snap["entries"]]
    assert ("dev-box:windows", "calm-otter-1a2b") in keys
    assert ("dev-box:wsl", "calm-otter-1a2b") in keys
    assert ("node-b:linux", "remote-fox-44ee") in keys

    by_key = {(e["origin_env_id"], e["worktree_id"]): e for e in snap["entries"]}
    local_wt = by_key[("dev-box:windows", "calm-otter-1a2b")]
    assert local_wt["mux_live"] is True
    assert local_wt["mux_session"] == "wt-calm-otter-1a2b"
    assert local_wt["attach_argv"] == ["psmux", "attach-session", "-t", "wt-calm-otter-1a2b"]
    # Active status with clean state renders ✓ rather than ✚.
    assert terminal_bridge.GLYPH_CLEAN in local_wt["tab_title"]
    assert "[dev-box]" in local_wt["tab_title"]

    parked_wt = by_key[("dev-box:windows", "parked-owl-33dd")]
    assert parked_wt["parked_resume_argv"][:3] == ["worktree-manager", "terminal", "parked-prompt"]

    # Unavailable reporting_context must not revive stale stamped machine name.
    unavail_wt = by_key[("node-b:linux", "remote-fox-44ee")]
    assert unavail_wt["machine"] == ""
    assert "[unknown]" in unavail_wt["tab_title"]


def test_plan_and_apply_tab_reconcile() -> None:
    entries = [
        {
            "worktree_id": "bg-mux-1111",
            "is_local": True,
            "state": "active",
            "mux_live": True,
            "recovery_candidate": False,
            "startup_policy": "manual",
            "tab_title": "[dev] bg-mux-1111 +",
            "attach_argv": ["psmux", "attach-session", "-t", "=wt-bg-mux-1111"],
            "parked_resume_argv": None,
        },
        {
            "worktree_id": "crashed-wt-2222",
            "is_local": True,
            "state": "active",
            "mux_live": False,
            "recovery_candidate": True,
            "startup_policy": "manual",
            "tab_title": "[dev] crashed-wt-2222 P",
            "attach_argv": ["demo-proj", "--worktree-id", "crashed-wt-2222"],
            "parked_resume_argv": ["worktree-manager", "terminal", "parked-prompt", "--project", "demo-proj", "--worktree-id", "crashed-wt-2222"],
        },
        {
            "worktree_id": "open-stale-3333",
            "is_local": True,
            "state": "active",
            "mux_live": True,
            "recovery_candidate": False,
            "startup_policy": "manual",
            "tab_title": "[dev] open-stale-3333 NEW",
            "attach_argv": ["psmux", "attach-session", "-t", "=wt-open-stale-3333"],
            "parked_resume_argv": None,
        },
        {
            "worktree_id": "done-wt-4444",
            "is_local": True,
            "state": "finalized",
            "mux_live": False,
            "recovery_candidate": True,
            "startup_policy": "reopen-tab",
            "tab_title": "[dev] done-wt-4444",
            "attach_argv": ["demo-proj", "--worktree-id", "done-wt-4444"],
            "parked_resume_argv": ["worktree-manager", "terminal", "parked-prompt"],
        },
    ]
    panes = [
        {"pane_id": 9, "worktree_id": "open-stale-3333", "tab_title": "[dev] open-stale-3333 OLD"},
    ]

    plan = terminal_bridge.plan_tab_reconcile(entries, panes)
    assert [x["worktree_id"] for x in plan.open_background_mux] == ["bg-mux-1111"]
    assert [x["worktree_id"] for x in plan.open_parked_recovery] == ["crashed-wt-2222"]
    assert plan.open_parked_recovery[0]["argv"][1:3] == ["terminal", "parked-prompt"]
    assert plan.update_titles == ({"op": "set_title", "pane_id": 9, "worktree_id": "open-stale-3333", "title": "[dev] open-stale-3333 NEW"},)

    # startup_only restores parked tabs without forcing background mux tabs
    startup_plan = terminal_bridge.plan_tab_reconcile(entries, panes, startup_only=True)
    assert startup_plan.open_background_mux == ()
    assert [x["worktree_id"] for x in startup_plan.open_parked_recovery] == ["crashed-wt-2222"]

    calls: list[dict[str, Any]] = []
    dry = terminal_bridge.apply_tab_reconcile(plan, dry_run=True, terminal_caller=lambda p: {"ok": True})
    assert dry["dry_run"] is True
    assert calls == []

    def fake_term(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return {"ok": True, "pane_id": 50}

    applied = terminal_bridge.apply_tab_reconcile(plan, dry_run=False, terminal_caller=fake_term)
    assert applied["ok"] is True
    assert len(calls) == 3
    assert [c["op"] for c in calls] == ["open", "open", "set_title"]


def test_render_wezterm_bridge_lua_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    lua = wezterm_lua.render_wezterm_bridge_lua(
        "demo-proj",
        jump_key="J",
        sync_key="S",
        restore_on_startup=True,
    )
    assert 'wezterm.on("update-status"' in lua
    assert 'wezterm.on("format-tab-title"' in lua
    assert "InputSelector" in lua
    assert 'wezterm.on("gui-startup"' in lua
    assert "--origin-env-id" in lua
    assert 'project = "demo-proj"' in lua
    assert 'jump_key = "J"' in lua

    out_file = tmp_path / "worktree_manager_bridge.lua"
    rc = terminal_bridge_cli.main([
        "--json", "emit-lua", "--project", "demo-proj", "--out", str(out_file),
    ])
    assert rc == 0
    emit_res = json.loads(capsys.readouterr().out)
    assert emit_res["ok"] is True
    assert out_file.is_file()

    # Jump prefers parked_resume_argv for non-live reopen-tab entries (even when recovery_candidate is False)
    monkeypatch.setattr(
        terminal_bridge,
        "read_warm_snapshot",
        lambda project, **kw: {
            "ok": True,
            "entries": [{
                "origin_env_id": "dev:windows",
                "worktree_id": "calm-otter-1a2b",
                "machine": "dev",
                "env": "windows",
                "tab_title": "[dev] calm-otter-1a2b",
                "attach_argv": ["demo-proj", "--worktree-id", "calm-otter-1a2b"],
                "parked_resume_argv": ["worktree-manager", "terminal", "parked-prompt", "--project", "demo-proj", "--worktree-id", "calm-otter-1a2b"],
                "mux_live": False,
                "recovery_candidate": False,
                "startup_policy": "reopen-tab",
            }],
        },
    )
    term_calls: list[dict[str, Any]] = []

    def fake_term_open(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        term_calls.append(payload)
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        return {"ok": True, "pane_id": 77}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", fake_term_open)
    rc_jump = terminal_bridge_cli.main([
        "--json", "jump", "--project", "demo-proj",
        "--worktree-id", "calm-otter-1a2b", "--origin-env-id", "dev:windows",
    ])
    assert rc_jump == 0
    jump_res = json.loads(capsys.readouterr().out)
    assert jump_res["ok"] is True
    assert jump_res["action"] == "opened"
    assert [c["op"] for c in term_calls] == ["list", "open"]
    assert term_calls[1]["argv"][1:3] == ["terminal", "parked-prompt"]
