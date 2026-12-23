"""Unit tests for the WezTerm + Worktree Manager terminal bridge."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import machine_roster, terminal_bridge, terminal_bridge_cli, wezterm_lua


@pytest.fixture(autouse=True)
def _isolate_worktree_manager_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_HOME", str(tmp_path / "wm-home"))


def test_format_tab_title_encodes_machine_codename_id_disposition_and_pulse() -> None:
    title = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="windows",
        worktree_id="calm-otter-1a2b",
        dirty=True,
        live_pulse=True,
        mux_live=True,
    )
    assert title == f"calm-otter-1a2b [dev-box/win] {terminal_bridge.GLYPH_DIRTY} {terminal_bridge.GLYPH_PULSE}"

    wsl_parked = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="WSL",
        worktree_id="brisk-fern-22cc",
        recovery_candidate=True,
        mux_live=False,
    )
    assert wsl_parked == f"brisk-fern-22cc [dev-box/WSL] {terminal_bridge.GLYPH_PARKED}"

    attn = terminal_bridge.format_tab_title(
        machine="node-b",
        env="linux",
        worktree_id="quiet-fox-99ee",
        state="needs_attention",
    )
    assert attn == f"quiet-fox-99ee [node-b/lin] {terminal_bridge.GLYPH_ATTN}"

    ts_with_codename = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="windows",
        worktree_id="dev-box-win-20261106-173819-6408",
        codename="steady-bracket",
        dirty=True,
        live_pulse=True,
        mux_live=True,
    )
    assert ts_with_codename == (
        f"6408 steady-bracket [dev-box/win] {terminal_bridge.GLYPH_DIRTY} {terminal_bridge.GLYPH_PULSE} "
        "dev-box-win-20261106-173819-6408"
    )
    assert terminal_bridge.extract_machine_badge(ts_with_codename) == "dev-box/win"

    ts_no_codename = terminal_bridge.format_tab_title(
        machine="node-b",
        env="linux",
        worktree_id="node-b-linux-20261019-222428-caa1",
        state="clean",
    )
    assert ts_no_codename == f"caa1 [node-b/lin] {terminal_bridge.GLYPH_CLEAN} node-b-linux-20261019-222428-caa1"

    # 32-hex sibling (-k) timestamped ID from a long hostname uses suffix-stripped 4-hex prefix
    # and keeps ID-first layout even when exceeding _MAX_TAB_TITLE_LEN.
    ts32_sib = "development-server-01-linux-20261214-120000-0123456789abcdef0123456789abcdef-k"
    _, id4_32 = terminal_bridge.derive_codename_and_id4(ts32_sib)
    assert id4_32 == "cdef"
    ts32_stable = terminal_bridge.format_stable_tab_title(ts32_sib, machine="development-server-01", env="linux")
    assert ts32_stable.startswith("cdef [") and ts32_stable.endswith(ts32_sib)
    ts32_title = terminal_bridge.format_tab_title(
        machine="development-server-01",
        env="linux",
        worktree_id=ts32_sib,
        codename="steady-bracket",
        dirty=True,
    )
    assert len(ts32_title) > terminal_bridge._MAX_TAB_TITLE_LEN
    assert ts32_title.startswith("cdef [") and ts32_title.endswith(ts32_sib)

    long_wt = "extremely-long-codename-" + ("x" * 100) + "-abcd"
    long_title = terminal_bridge.format_tab_title(
        machine="very-long-workstation-name",
        env="wsl",
        worktree_id=long_wt,
        dirty=True,
        live_pulse=True,
    )
    assert long_wt in long_title
    assert long_title.startswith(long_wt + " [")
    assert terminal_bridge.extract_machine_badge(long_title) is not None
    assert "~" in (terminal_bridge.extract_machine_badge(long_title) or "")
    assert len(long_title) <= 256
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

    from worktree_manager import remote_terminal_launch

    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="brisk-fern-22cc",
        is_local=False,
        env="linux",
        mux_session="wt-brisk-fern-22cc",
        mux_live=True,
        ssh_alias="node-b",
        ssh_shell="bash",
    ) == [
        "ssh",
        "-t",
        "node-b",
        remote_terminal_launch.shell_command("bash", ["tmux", "attach-session", "-t", "=wt-brisk-fern-22cc"]),
    ]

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
    assert "[dev-box/win]" in local_wt["tab_title"]

    parked_wt = by_key[("dev-box:windows", "parked-owl-33dd")]
    assert parked_wt["parked_resume_argv"][:3] == ["worktree-manager", "terminal", "parked-prompt"]

    # Unavailable reporting_context must not revive stale stamped machine name.
    unavail_wt = by_key[("node-b:linux", "remote-fox-44ee")]
    assert unavail_wt["machine"] == ""
    assert "[unknown/lin]" in unavail_wt["tab_title"]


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
            "machine": "dev",
            "env": "windows",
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
        {"pane_id": 9, "worktree_id": "open-stale-3333", "tab_title": "[dev/win] open-stale-3333 OLD"},
    ]

    plan = terminal_bridge.plan_tab_reconcile(entries, panes)
    assert [x["worktree_id"] for x in plan.open_background_mux] == ["bg-mux-1111"]
    assert [x["worktree_id"] for x in plan.open_parked_recovery] == ["crashed-wt-2222"]
    assert plan.open_parked_recovery[0]["argv"][1:3] == ["terminal", "parked-prompt"]
    assert plan.update_titles == ({"op": "set_title", "pane_id": 9, "worktree_id": "open-stale-3333", "origin_env_id": "", "title": "[dev] open-stale-3333 NEW"},)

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
    assert [c["op"] for c in calls] == ["open", "set_title", "open", "set_title", "set_title"]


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
                "tab_title": "calm-otter-1a2b [dev/win]",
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


def test_review_round2_pulse_ssh_scoped_roster_origin_matching_and_cache_only_lua(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import datetime, timedelta, timezone
    from machine_transport import parse_machines_yaml

    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    fresh_ts = (now - timedelta(seconds=20)).isoformat()
    stale_ts = (now - timedelta(seconds=180)).isoformat()

    # 1. live_pulse uses live_rest first, with live_intent_at/idle fallback; never triggers on shell-only
    assert terminal_bridge._derive_live_pulse({"live_rest": "busy", "mux_session": False}, now_utc=now) is True
    assert terminal_bridge._derive_live_pulse({"live_rest": "idle", "status": "active", "mux_session": True}, now_utc=now) is False
    assert terminal_bridge._derive_live_pulse({"live_rest": "awaiting-operator", "status": "active", "mux_session": True}, now_utc=now) is False
    assert terminal_bridge._derive_live_pulse({"status": "active", "mux_session": True}, now_utc=now) is False
    assert terminal_bridge._derive_live_pulse({"live_intent_at": fresh_ts, "live_intent_idle": False}, now_utc=now) is True
    assert terminal_bridge._derive_live_pulse({"live_intent_at": fresh_ts, "live_intent_idle": True}, now_utc=now) is False
    assert terminal_bridge._derive_live_pulse({"live_intent_at": stale_ts, "live_intent_idle": False}, now_utc=now) is False

    # 2. _resolve_peer_ssh rejects incomplete (alias, "") pairs when a machine has no SSH environments
    no_ssh_roster = parse_machines_yaml(
        {"machines": {"local-only": {"display_name": "Local Only"}}},
        require_alias=False,
    )
    assert terminal_bridge._resolve_peer_ssh(no_ssh_roster, "local-only", "windows") == (None, None)

    # 3. Scoped CLI process with COPILOT_EXTENSIONS_CONTEXT resolves project machines.yaml without Picker state
    scoped_reg = tmp_path / "scoped-aw"
    scoped_reg.mkdir()
    anchor = tmp_path / "demo-anchor"
    (anchor / ".agent-worktrees").mkdir(parents=True)
    (anchor / ".agent-worktrees" / "machines.yaml").write_text(
        "machines:\n  remote-box:\n    display_name: Remote Box\n    ssh:\n      environments:\n        - name: linux\n          alias: remote-box-ssh\n          shell: bash\n",
        encoding="utf-8",
    )
    (scoped_reg / "repos.yaml").write_text(
        f"repos:\n  demo-proj:\n    windows: {anchor.as_posix()}\n    linux: {anchor.as_posix()}\n",
        encoding="utf-8",
    )
    (scoped_reg / "projects.yaml").write_text(
        f"projects:\n  demo-proj:\n    anchor: {anchor.as_posix()}\n",
        encoding="utf-8",
    )
    from worktree_manager import agent_plugin_runtime

    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "scoped-test")
    monkeypatch.setattr(agent_plugin_runtime, "_namespaced_plugin_root", lambda _name: scoped_reg)
    roster = terminal_bridge._load_project_machine_roster("demo-proj")
    assert roster is not None
    assert terminal_bridge._resolve_peer_ssh(roster, "remote-box", "linux") == ("remote-box-ssh", "bash")

    # 4. Origin-aware pane matching never matches unidentified panes for duplicate IDs or explicit --origin-env-id
    dup_entries = [
        {
            "origin_env_id": "box-a:windows", "worktree_id": "shared-wt-1234",
            "machine": "box-a", "env": "windows", "is_local": True,
            "status": "active", "state": "clean", "mux_live": True,
            "tab_title": "[box-a] shared-wt-1234 ✓", "attach_argv": ["psmux", "attach-session", "-t", "wt-shared-wt-1234"],
        },
        {
            "origin_env_id": "box-b:linux", "worktree_id": "shared-wt-1234",
            "machine": "box-b", "env": "linux", "is_local": False,
            "status": "active", "state": "clean", "mux_live": True,
            "tab_title": "[box-b] shared-wt-1234 ✓", "attach_argv": ["ssh", "-t", "box-b", "tmux attach-session -t =wt-shared-wt-1234"],
        },
    ]
    unidentified_pane = {"pane_id": 5, "worktree_id": "shared-wt-1234", "tab_title": "shared-wt-1234"}
    plan_dup = terminal_bridge.plan_tab_reconcile(dup_entries, [unidentified_pane], include_remote=True)
    # Neither origin treats the unidentified pane as matching -> both schedule opens and zero conflicting title updates
    assert len(plan_dup.open_background_mux) == 2
    assert plan_dup.update_titles == ()

    # Explicit origin_env_id on pane matches ONLY that exact origin
    origin_pane = {"pane_id": 6, "worktree_id": "shared-wt-1234", "origin_env_id": "box-b:linux", "tab_title": "old"}
    plan_exact = terminal_bridge.plan_tab_reconcile(dup_entries, [origin_pane], include_remote=True)
    assert [x["origin_env_id"] for x in plan_exact.open_background_mux] == ["box-a:windows"]
    assert [(x["pane_id"], x["origin_env_id"]) for x in plan_exact.update_titles] == [(6, "box-b:linux")]

    # jump with --origin-env-id does NOT focus an unidentified pane
    monkeypatch.setattr(terminal_bridge, "read_warm_snapshot", lambda _p, **kw: {"ok": True, "entries": dup_entries})
    jump_calls: list[dict[str, Any]] = []

    def fake_jump_ctrl(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        jump_calls.append(payload)
        if payload["op"] == "list":
            return {"ok": True, "panes": [unidentified_pane]}
        return {"ok": True, "pane_id": 99}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", fake_jump_ctrl)
    rc_j = terminal_bridge_cli.main([
        "--json", "jump", "--project", "demo-proj",
        "--worktree-id", "shared-wt-1234", "--origin-env-id", "box-b:linux",
    ])
    assert rc_j == 0
    assert json.loads(capsys.readouterr().out)["action"] == "opened"
    assert [c["op"] for c in jump_calls] == ["list", "open", "set_title"]

    # 5 & 6. Lua bridge disables bare-ID fallback for duplicate worktree IDs and keeps update-status cache-only with backoff
    lua = wezterm_lua.render_wezterm_bridge_lua("demo-proj")
    assert "counts[entry.worktree_id] == 1" in lua
    assert "refresh_live_titles_from_cache" in lua
    assert "CACHE_NEXT_RETRY_AT" in lua
    # update-status callback must not spawn Python child processes
    update_block = lua.split('wezterm.on("update-status"', 1)[1].split("end)", 1)[0]
    assert "run_child_process" not in update_block


def test_review_round3_fail_closed_slot_remote_parked_and_cache_publisher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import agent_plugin_runtime, terminal_bridge_cache

    # 1. Refused/missing slot fails closed instead of falling back to ~/.agent-worktrees
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_slot", lambda _name, **_kw: None)
    assert terminal_bridge._default_runtime_home() is None
    assert terminal_bridge._resident_call("health", {}) is None

    # 2. Remote recovery_candidate receives origin-targeted parked prompt (never silent SSH resume)
    remote_entry = terminal_bridge._entry_from_row(
        {
            "id": "rem-park-11aa",
            "status": "active",
            "state": "clean",
            "mux_session": False,
            "recovery_candidate": True,
        },
        project="demo-proj",
        is_local=False,
        origin_env_id="node-b:linux",
        fallback_machine="node-b",
        fallback_env="linux",
        ssh_alias="node-b-ssh",
        ssh_shell="bash",
        manager_command=["worktree-manager"],
    )
    assert remote_entry is not None
    assert remote_entry.parked_resume_argv is not None
    assert "--ssh-alias" in remote_entry.parked_resume_argv
    assert "node-b-ssh" in remote_entry.parked_resume_argv
    assert "--ssh-shell" in remote_entry.parked_resume_argv

    # Jump refuses automatic resume if a parked target lacks parked_resume_argv
    monkeypatch.setattr(
        terminal_bridge,
        "read_warm_snapshot",
        lambda _p, **kw: {
            "ok": True,
            "entries": [{
                "origin_env_id": "node-b:linux",
                "worktree_id": "rem-park-11aa",
                "machine": "node-b",
                "env": "linux",
                "is_local": False,
                "mux_live": False,
                "recovery_candidate": True,
                "startup_policy": "manual",
                "tab_title": "[node-b] rem-park-11aa ⏸",
                "attach_argv": ["ssh", "-t", "node-b-ssh", "demo-proj --worktree-id rem-park-11aa"],
                "parked_resume_argv": None,
            }],
        },
    )
    monkeypatch.setattr(
        terminal_bridge,
        "call_resident_terminal_control",
        lambda payload, **kw: {"ok": True, "panes": []} if payload["op"] == "list" else {"ok": True},
    )
    rc_refuse = terminal_bridge_cli.main([
        "--json", "jump", "--project", "demo-proj",
        "--worktree-id", "rem-park-11aa", "--origin-env-id", "node-b:linux",
    ])
    assert rc_refuse == 1
    refuse_res = json.loads(capsys.readouterr().out)
    assert refuse_res["ok"] is False
    assert refuse_res["error"]["code"] == "unavailable"

    # 3. Default Lua cache_file matches WORKTREE_MANAGER_HOME contract and documents watch-cache
    lua = wezterm_lua.render_wezterm_bridge_lua("demo-proj")
    assert 'os.getenv("WORKTREE_MANAGER_HOME")' in lua
    assert "terminal-bridge-cache/" in lua
    assert "watch-cache --project demo-proj" in lua
    assert "cache_file = nil" not in lua

    cache_file = tmp_path / "cache" / "demo-proj.json"
    pub = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=cache_file,
        once=True,
        snapshot_reader=lambda _p, **kw: {
            "ok": True,
            "entries": [{"origin_env_id": "dev:windows", "worktree_id": "wt-1234", "tab_title": "[dev] wt-1234 ✓"}],
        },
    )
    assert pub["ok"] is True
    assert pub["writes"] == 1
    assert cache_file.is_file()
    written = json.loads(cache_file.read_text(encoding="utf-8"))
    assert written["entries"][0]["tab_title"] == "[dev] wt-1234 ✓"

    # 4. reconcile --include-remote --startup restores remote parked prompts
    remote_plan = terminal_bridge.plan_tab_reconcile(
        [remote_entry.to_dict()],
        [],
        include_remote=True,
        startup_only=True,
    )
    assert [x["worktree_id"] for x in remote_plan.open_parked_recovery] == ["rem-park-11aa"]

    # 5. watch_title_cache consumes multipart initial worktrees-feed through done and backs off on rejection/EOF
    import os as _os
    import socket as _socket
    import threading as _threading
    from zdd import routing as _routing

    mon_home = tmp_path / "mon-home"
    mon_home.mkdir()
    (mon_home / "status-monitor-control.token").write_text("tok-feed", encoding="utf-8")

    # (a) Rejected subscription + EOF enforces exponential backoff instead of tight-looping
    srv_rej = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv_rej.bind(("127.0.0.1", 0))
    srv_rej.listen(4)
    port_rej = srv_rej.getsockname()[1]
    seen_reqs: list[dict[str, Any]] = []

    def _serve_reject() -> None:
        srv_rej.settimeout(2.0)
        handled = 0
        while handled < 2:
            try:
                conn, _ = srv_rej.accept()
            except OSError:
                break
            with conn:
                raw = conn.recv(4096)
                if not raw:
                    continue
                seen_reqs.append(json.loads(raw.decode("utf-8")))
                conn.sendall(b'{"version":1,"result":{"ok":false,"error":"rejected"}}\n')
                handled += 1

    t_rej = _threading.Thread(target=_serve_reject, daemon=True)
    t_rej.start()
    _routing.publish_active(
        mon_home / "status-monitor-routing",
        bind="127.0.0.1", port=port_rej, pid=_os.getpid(), version=None, demote_existing=True,
    )
    sleeps: list[float] = []
    res_rej = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "rej.json",
        runtime_home=mon_home,
        interval_s=0.1,
        max_iterations=3,
        snapshot_reader=lambda _p, **kw: {"ok": True, "entries": []},
        sleep_fn=lambda sec, _ev: sleeps.append(sec),
    )
    t_rej.join(timeout=2.0)
    srv_rej.close()
    assert res_rej["iterations"] == 3
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]
    assert seen_reqs[0]["payload"]["project"] == "demo-proj"

    # (b) Multipart initial publication using real worktrees-feed wire format ({"type":"done"} / {"type":"commit"})
    srv_ok = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv_ok.bind(("127.0.0.1", 0))
    srv_ok.listen(2)
    port_ok = srv_ok.getsockname()[1]

    def _serve_multipart() -> None:
        srv_ok.settimeout(2.0)
        while True:
            try:
                conn, _ = srv_ok.accept()
            except OSError:
                break
            with conn:
                raw = conn.recv(4096)
                if not raw:
                    continue
                conn.sendall(b'{"type":"row","worktree":{"id":"wt-1234"}}\n')
                conn.sendall(b'{"type":"done","cursor":1}\n')
                conn.sendall(b'{"type":"commit","cursor":2}\n')
                break

    t_ok = _threading.Thread(target=_serve_multipart, daemon=True)
    t_ok.start()
    _routing.publish_active(
        mon_home / "status-monitor-routing",
        bind="127.0.0.1", port=port_ok, pid=_os.getpid(), version=None, demote_existing=True,
    )
    sleeps_ok: list[float] = []
    res_ok = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "ok.json",
        runtime_home=mon_home,
        interval_s=1.0,
        max_iterations=2,
        snapshot_reader=lambda _p, **kw: {"ok": True, "entries": []},
        sleep_fn=lambda sec, _ev: sleeps_ok.append(sec),
    )
    t_ok.join(timeout=2.0)
    srv_ok.close()
    assert res_ok["iterations"] == 2
    assert sleeps_ok == []

    # 6. parked-prompt rejects partial or empty SSH pairs instead of falling back to local resume
    assert terminal_bridge_cli.main([
        "parked-prompt", "--project", "demo-proj", "--worktree-id", "rem-park-11aa", "--ssh-alias", "node-b-ssh",
    ]) == 2
    assert terminal_bridge_cli.main([
        "parked-prompt", "--project", "demo-proj", "--worktree-id", "rem-park-11aa", "--ssh-shell", "bash",
    ]) == 2
    assert terminal_bridge_cli.main([
        "parked-prompt", "--project", "demo-proj", "--worktree-id", "rem-park-11aa", "--ssh-alias", " ", "--ssh-shell", "bash",
    ]) == 2


def test_review_round4_canonical_titles_badge_recovery_idempotent_open_heartbeats_and_lua(
    tmp_path: Path,
) -> None:
    import os as _os
    import socket as _socket
    import threading as _threading
    from zdd import routing as _routing
    from worktree_manager import terminal_bridge_cache

    # 1. Monitor-facing tab titles preserve full canonical worktree_id for -k, timestamped, and long IDs
    t_sib = terminal_bridge.format_tab_title(
        machine="dev-box", env="wsl", worktree_id="calm-otter-1a2b-k", state="clean",
    )
    assert "calm-otter-1a2b-k" in t_sib
    t_ts = terminal_bridge.format_tab_title(
        machine="dev-box", env="linux", worktree_id="host-linux-20261211-120000-abcd",
        codename="cobalt", state="dirty",
    )
    assert "host-linux-20261211-120000-abcd" in t_ts
    long_id = "extraordinarily-long-multi-segment-codename-for-testing-truncation-limits-1a2b"
    t_long = terminal_bridge.format_tab_title(machine="dev-box", env="windows", worktree_id=long_id, state="active")
    assert long_id in t_long

    # 2. pane_matches_entry recovers [dev-box/WSL] badge from ID-first and legacy tab_title when pane.machine is absent
    wsl_entry = {
        "origin_env_id": "dev-box:wsl", "worktree_id": "calm-otter-1a2b",
        "machine": "dev-box", "env": "wsl", "is_local": False,
    }
    win_entry = {
        "origin_env_id": "dev-box:windows", "worktree_id": "calm-otter-1a2b",
        "machine": "dev-box", "env": "windows", "is_local": True,
    }
    for sample_title in ("calm-otter-1a2b [dev-box/WSL] ✓", "[dev-box/WSL] calm-otter-1a2b ✓"):
        wsl_pane = {"pane_id": 11, "worktree_id": "calm-otter-1a2b", "tab_title": sample_title}
        dup_wts, dup_tags = terminal_bridge._origin_collision_sets([win_entry, wsl_entry])
        assert terminal_bridge.pane_matches_entry(
            wsl_pane, wsl_entry, duplicate_wt_ids=dup_wts, duplicate_tags_for_wt=dup_tags, explicit_origin=True,
        ) is True
        assert terminal_bridge.pane_matches_entry(
            wsl_pane, win_entry, duplicate_wt_ids=dup_wts, duplicate_tags_for_wt=dup_tags, explicit_origin=True,
        ) is False

    # 3. open_tab_idempotent sends origin-aware operation_key and rediscovers/retries with fresh key on stale-receipt
    seen_ops: list[dict[str, Any]] = []

    def stale_then_ok(payload: dict[str, Any]) -> dict[str, Any]:
        seen_ops.append(dict(payload))
        if payload["op"] == "open" and len([x for x in seen_ops if x["op"] == "open"]) == 1:
            return {"ok": False, "error": {"code": "stale-receipt", "message": "stale"}}
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        return {"ok": True, "pane_id": 88}

    res_open = terminal_bridge.open_tab_idempotent(
        project="demo-proj",
        origin_env_id="dev-box:wsl",
        worktree_id="calm-otter-1a2b",
        argv=["echo"],
        tab_title="calm-otter-1a2b [dev-box/WSL] ✓",
        terminal_caller=stale_then_ok,
        entry=wsl_entry,
    )
    assert res_open["ok"] is True and res_open["pane_id"] == 88
    assert [x["op"] for x in seen_ops] == ["open", "list", "open", "set_title"]
    assert seen_ops[0]["operation_key"].startswith("wt-open:")
    assert len(seen_ops[0]["operation_key"]) <= 32
    assert seen_ops[0]["tab_title"] == "calm-otter-1a2b [dev-box/WSL]"
    assert seen_ops[2]["operation_key"] != seen_ops[0]["operation_key"]
    assert seen_ops[3]["title"] == "calm-otter-1a2b [dev-box/WSL] ✓"

    # Changing only disposition/pulse glyph keeps the SAME stable creation title and operation_key,
    # whereas changing argv (e.g. parked vs live) produces a distinct deterministic key.
    seen_glyph: list[str] = []
    seen_argv: list[str] = []

    def _capture_glyph(p: dict[str, Any]) -> dict[str, Any]:
        if p["op"] == "open":
            seen_glyph.append(str(p["operation_key"]))
        return {"ok": True, "pane_id": 89}

    def _capture_argv(p: dict[str, Any]) -> dict[str, Any]:
        if p["op"] == "open":
            seen_argv.append(str(p["operation_key"]))
        return {"ok": True, "pane_id": 90}

    terminal_bridge.open_tab_idempotent(
        project="demo-proj", origin_env_id="dev-box:wsl", worktree_id="calm-otter-1a2b",
        argv=["echo"], tab_title="[dev-box/WSL] calm-otter-1a2b ✚ ⟳",
        terminal_caller=_capture_glyph, coord_db_path=tmp_path / "glyph-coord.sqlite3",
    )
    assert seen_glyph[0] == seen_ops[0]["operation_key"]
    terminal_bridge.open_tab_idempotent(
        project="demo-proj", origin_env_id="dev-box:wsl", worktree_id="calm-otter-1a2b",
        argv=["echo", "parked"], tab_title="[dev-box/WSL] calm-otter-1a2b ⏸",
        terminal_caller=_capture_argv, coord_db_path=tmp_path / "argv-coord.sqlite3",
    )
    assert seen_argv[0] != seen_ops[0]["operation_key"]

    # apply_tab_reconcile passes entry + collision metadata so stale-receipt rediscovery reuses a live replacement pane
    rec_plan = terminal_bridge.plan_tab_reconcile(
        [{**wsl_entry, "status": "active", "state": "clean", "mux_live": True, "tab_title": "[dev-box/WSL] calm-otter-1a2b ✓", "attach_argv": ["echo"]}],
        [], include_remote=True,
    )
    rec_calls: list[dict[str, Any]] = []

    def rec_caller(payload: dict[str, Any]) -> dict[str, Any]:
        rec_calls.append(dict(payload))
        if payload["op"] == "open":
            return {"ok": False, "error": {"code": "stale-receipt", "message": "stale"}}
        if payload["op"] == "set_title":
            return {"ok": True}
        return {"ok": True, "panes": [wsl_pane]}

    rec_res = terminal_bridge.apply_tab_reconcile(rec_plan, project="demo-proj", dry_run=False, terminal_caller=rec_caller)
    assert rec_res["ok"] is True
    assert [c["op"] for c in rec_calls] == ["open", "list", "set_title"]
    assert rec_res["applied"][0]["result"]["pane_id"] == 11

    # 4. Persistent feed ignores heartbeats + multipart non-commit frames, waking ONLY once per commit barrier
    mon_home = tmp_path / "mon-hb"
    mon_home.mkdir()
    (mon_home / "status-monitor-control.token").write_text("tok-hb", encoding="utf-8")
    srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    accept_count = {"n": 0}

    def _serve_hb() -> None:
        srv.settimeout(3.0)
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            with conn:
                raw = conn.recv(4096)
                if not raw:
                    continue
                accept_count["n"] += 1
                conn.sendall(b'{"type":"done","cursor":1}\n')
                conn.sendall(b'{"type":"heartbeat"}\n')
                conn.sendall(b'{"type":"row","worktree":{"id":"wt-1234"}}\n')
                conn.sendall(b'{"type":"order","ids":["wt-1234"]}\n')
                conn.sendall(b'{"type":"commit","cursor":2}\n')
                conn.sendall(b'{"type":"heartbeat"}\n')
                conn.sendall(b'{"type":"row","worktree":{"id":"wt-1234"}}\n')
                conn.sendall(b'{"type":"commit","cursor":3}\n')
                break

    t_hb = _threading.Thread(target=_serve_hb, daemon=True)
    t_hb.start()
    _routing.publish_active(
        mon_home / "status-monitor-routing",
        bind="127.0.0.1", port=port, pid=_os.getpid(), version=None, demote_existing=True,
    )
    read_count = {"n": 0}

    def _reader(_p: str, **kw: Any) -> dict[str, Any]:
        read_count["n"] += 1
        return {
            "ok": True,
            "entries": [{
                "origin_env_id": "dev:windows", "machine": "dev", "env": "windows",
                "worktree_id": "wt-1234", "tab_title": f"[dev] wt-1234 v{read_count['n']}",
                "attach_argv": ["unused-huge-field"],
            }],
        }

    cache_hb = tmp_path / "hb-cache.json"
    hb_res = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=cache_hb,
        runtime_home=mon_home,
        interval_s=2.0,
        max_iterations=3,
        snapshot_reader=_reader,
        sleep_fn=lambda _s, _e: None,
    )
    t_hb.join(timeout=3.0)
    srv.close()
    assert hb_res["ok"] is True
    assert hb_res["iterations"] == 3
    assert read_count["n"] == 3
    assert accept_count["n"] == 1
    compact_doc = json.loads(cache_hb.read_text(encoding="utf-8"))
    assert "attach_argv" not in compact_doc["entries"][0]
    assert compact_doc["entries"][0]["machine_tag"] == "dev/win"

    # 4b. Repeated immediate EOF after done barrier preserves exponential reconnect backoff
    srv_eof = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv_eof.bind(("127.0.0.1", 0))
    srv_eof.listen(4)
    port_eof = srv_eof.getsockname()[1]

    def _serve_eof() -> None:
        srv_eof.settimeout(2.0)
        handled = 0
        while handled < 2:
            try:
                conn, _ = srv_eof.accept()
            except OSError:
                break
            with conn:
                raw = conn.recv(4096)
                if not raw:
                    continue
                conn.sendall(b'{"type":"done","cursor":1}\n')
                handled += 1

    t_eof = _threading.Thread(target=_serve_eof, daemon=True)
    t_eof.start()
    _routing.publish_active(
        mon_home / "status-monitor-routing",
        bind="127.0.0.1", port=port_eof, pid=_os.getpid(), version=None, demote_existing=True,
    )
    eof_sleeps: list[float] = []
    terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "eof.json",
        runtime_home=mon_home,
        interval_s=0.1,
        max_iterations=3,
        snapshot_reader=_reader,
        sleep_fn=lambda sec, _ev: eof_sleeps.append(sec),
    )
    t_eof.join(timeout=2.0)
    srv_eof.close()
    assert len(eof_sleeps) == 2 and eof_sleeps[1] > eof_sleeps[0]

    # 5. Failed cache write returns ok: False with write-failed error
    dir_as_file = tmp_path / "cannot-write-dir"
    dir_as_file.mkdir()
    fail_pub = terminal_bridge_cache.watch_title_cache(
        "demo-proj", out_path=dir_as_file, once=True, snapshot_reader=_reader,
    )
    assert fail_pub["ok"] is False
    assert fail_pub["error"]["code"] == "write-failed"

    # 6, 7, 8. Lua uses long-bracket gsub patterns (no unescaped double quote), reads full file, and guards cross-origin fallback
    lua = wezterm_lua.render_wezterm_bridge_lua("demo-proj")
    assert '[==[^[%[%]%(%)%{%}<>,;:"\'`|]+]==]' in lua
    assert 'f:read("*a")' in lua
    assert "LIVE_BADGE_TITLES" in lua
    assert "elseif wt_id and LIVE_TITLES[wt_id] then" in lua
    assert 'string.gsub(text, "%[[^%]]+%]", " ")' in lua
    assert 'classify_canonical_worktree_id' in lua
    assert 'local function format_fallback_title(wt_id, tag, disp, pulse)' in lua
    assert 'return id4 .. tag .. disp .. pulse .. " " .. wt_id' in lua
    assert 'return format_fallback_title(uv.WT_ID, tag, disp, pulse)' in lua

    # 9. Shortened hostnames (development-a vs development-b) never collide in badges or provider-shaped pane matching
    tag_a = terminal_bridge.format_machine_tag("development-a", "linux")
    tag_b = terminal_bridge.format_machine_tag("development-b", "linux")
    assert tag_a != tag_b
    entry_a = {
        "origin_env_id": "development-a:linux", "worktree_id": "calm-otter-1a2b",
        "machine": "development-a", "env": "linux", "is_local": False,
        "status": "active", "state": "clean", "mux_live": True,
        "tab_title": terminal_bridge.format_tab_title(machine="development-a", env="linux", worktree_id="calm-otter-1a2b"),
        "attach_argv": ["ssh", "-t", "dev-a", "echo"],
    }
    entry_b = {
        "origin_env_id": "development-b:linux", "worktree_id": "calm-otter-1a2b",
        "machine": "development-b", "env": "linux", "is_local": False,
        "status": "active", "state": "clean", "mux_live": True,
        "tab_title": terminal_bridge.format_tab_title(machine="development-b", env="linux", worktree_id="calm-otter-1a2b"),
        "attach_argv": ["ssh", "-t", "dev-b", "echo"],
    }
    # Provider-shaped TerminalPane.to_dict() record (no origin_env_id, no user_vars, machine=None because '/' in badge)
    provider_pane_a = {
        "pane_id": 31, "tab_id": 3, "window_id": 0, "title": "ssh",
        "tab_title": entry_a["tab_title"], "cwd": "/tmp", "is_active": False,
        "workspace": "default", "worktree_id": "calm-otter-1a2b", "machine": None,
    }
    dups_ab, tags_ab = terminal_bridge._origin_collision_sets([entry_a, entry_b])
    assert tags_ab == {}
    assert terminal_bridge.pane_matches_entry(
        provider_pane_a, entry_a, duplicate_wt_ids=dups_ab, duplicate_tags_for_wt=tags_ab, explicit_origin=True,
    ) is True
    assert terminal_bridge.pane_matches_entry(
        provider_pane_a, entry_b, duplicate_wt_ids=dups_ab, duplicate_tags_for_wt=tags_ab, explicit_origin=True,
    ) is False

    # 10. ID-shaped machine name (node-a-1234) is never misparsed as worktree_id by terminal-control-v1
    id_host_title = terminal_bridge.format_tab_title(
        machine="node-a-1234", env="windows", worktree_id="calm-otter-1a2b", state="dirty",
    )
    assert id_host_title.startswith("calm-otter-1a2b [node-a-1234/win] ")
    import sys as _sys
    aw_src = Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "src"
    if aw_src.is_dir():
        _sys.path.insert(0, str(aw_src))
        try:
            from agent_worktrees.terminal_control_wezterm import infer_worktree_id as _aw_infer

            assert _aw_infer(tab_title=id_host_title) == "calm-otter-1a2b"
        finally:
            _sys.path.remove(str(aw_src))

    # 11. Concurrent stale-receipt reopens coordinate per target via CAS so only one replacement pane opens
    coord_db = tmp_path / "coord.sqlite3"
    live_replacement: list[dict[str, Any]] = []
    created_keys: list[str] = []
    caller_lock = _threading.Lock()

    def _concurrent_monitor(payload: dict[str, Any]) -> dict[str, Any]:
        with caller_lock:
            if payload["op"] == "list":
                return {"ok": True, "panes": list(live_replacement)}
            if payload["op"] == "set_title":
                return {"ok": True}
            key = str(payload["operation_key"])
            if ":r" not in key:
                return {"ok": False, "error": {"code": "stale-receipt", "message": "stale"}}
            created_keys.append(key)
            if not live_replacement:
                live_replacement.append({
                    "pane_id": 501, "worktree_id": "calm-otter-1a2b",
                    "tab_title": "[dev-box/WSL] calm-otter-1a2b ✓",
                })
            return {"ok": True, "pane_id": 501}

    results_conc: list[dict[str, Any]] = []

    def _run_reopen() -> None:
        results_conc.append(
            terminal_bridge.open_tab_idempotent(
                project="demo-proj", origin_env_id="dev-box:wsl", worktree_id="calm-otter-1a2b",
                argv=["echo", "conc"], tab_title="[dev-box/WSL] calm-otter-1a2b ✓",
                terminal_caller=_concurrent_monitor, entry=wsl_entry,
                duplicate_wt_ids=dup_wts, duplicate_tags_for_wt=dup_tags,
                explicit_origin=True, coord_db_path=coord_db,
            )
        )

    t_c1 = _threading.Thread(target=_run_reopen)
    t_c2 = _threading.Thread(target=_run_reopen)
    t_c1.start()
    t_c2.start()
    t_c1.join(timeout=3.0)
    t_c2.join(timeout=3.0)
    assert len(results_conc) == 2
    assert all(r.get("ok") is True and r.get("pane_id") == 501 for r in results_conc)
    # Cross-process CAS check: two callers that both observed gen=0 converge on the exact same gen=1 key
    cas_db = tmp_path / "cas.sqlite3"
    g1 = terminal_bridge_cache._read_or_cas_generation(cas_db, "wt-open:shared", expected_gen=0)
    g2 = terminal_bridge_cache._read_or_cas_generation(cas_db, "wt-open:shared", expected_gen=0)
    assert g1 == 1 and g2 == 1

    # 12. SSH routing resolves from configured origin (node-a:linux), ignoring reported display machine=node-b
    from machine_transport import parse_machines_yaml

    two_host_roster = parse_machines_yaml(
        {
            "machines": {
                "node-a": {"display_name": "Node A", "ssh": {"environments": [{"name": "linux", "alias": "ssh-node-a", "shell": "bash"}]}},
                "node-b": {"display_name": "Node B", "ssh": {"environments": [{"name": "linux", "alias": "ssh-node-b", "shell": "bash"}]}},
            }
        },
        require_alias=False,
    )
    orig_loader = terminal_bridge._load_project_machine_roster
    try:
        terminal_bridge._load_project_machine_roster = lambda _p, **kw: two_host_roster
        snap_origin = terminal_bridge.read_warm_snapshot(
            "demo-proj",
            resident_caller=lambda action, payload, **kw: (
                {"ok": False} if action == "worktrees-read" else {
                    "ok": True,
                    "peers": [{
                        "origin_env_id": "node-a:linux",
                        "reporting_context": {"version": 1, "status": "resolved", "machine": "node-b", "environment": "linux"},
                    }],
                    "worktrees": [{
                        "origin_env_id": "node-a:linux",
                        "wt": {"id": "origin-wt-1234", "machine": "node-b", "status": "active", "state": "clean", "mux_session": True},
                    }],
                }
            ),
        )
    finally:
        terminal_bridge._load_project_machine_roster = orig_loader
    assert snap_origin["entries"][0]["ssh_alias"] == "ssh-node-a"

    # 13. Post-open set_title failure returns ok=False while preserving the opened pane_id
    def _fail_title_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "open":
            return {"ok": True, "pane_id": 612}
        return {"ok": False, "error": {"code": "command-failed", "message": "title failed"}}

    partial = terminal_bridge.open_tab_idempotent(
        project="demo-proj", origin_env_id="dev-box:wsl", worktree_id="calm-otter-1a2b",
        argv=["echo", "title-fail"], tab_title="[dev-box/WSL] calm-otter-1a2b ✓",
        terminal_caller=_fail_title_caller, coord_db_path=tmp_path / "tf-coord.sqlite3",
    )
    assert partial["ok"] is False
    assert partial["pane_id"] == 612
    assert partial["title_applied"] is False
    assert partial["error"]["code"] == "command-failed"


def test_resident_call_accepts_large_snapshot_over_256kib_and_caps_control_frames(
    tmp_path: Path,
) -> None:
    import os as _os
    import socket as _socket
    import threading as _threading
    from zdd import routing as _routing

    mon_home = tmp_path / "mon-large-snap"
    mon_home.mkdir()
    (mon_home / "status-monitor-control.token").write_text("tok-snap", encoding="utf-8")

    # Build >300 KiB local and mirror snapshots (above 256 KiB control bound, within 16 MiB snapshot bound).
    large_worktrees = [
        {
            "id": f"large-wt-{i:04d}",
            "status": "active",
            "state": "clean",
            "machine": "dev-box",
            "environment": "windows",
            "mux_session": False,
            "title": "x" * 2400,
        }
        for i in range(140)
    ]
    large_local_reply = (
        json.dumps({"version": 1, "result": {"ok": True, "worktrees": large_worktrees}}) + "\n"
    ).encode("utf-8")
    large_mirror_reply = (
        json.dumps({
            "version": 1,
            "result": {
                "ok": True,
                "peers": [{"origin_env_id": "node-b:linux", "conn_state": "live"}],
                "worktrees": [
                    {"origin_env_id": "node-b:linux", "wt": {"id": f"rem-wt-{i:04d}", "title": "y" * 2400}}
                    for i in range(140)
                ],
            },
        })
        + "\n"
    ).encode("utf-8")
    oversized_health_reply = (
        json.dumps({"version": 1, "result": {"status": "ready", "pad": "z" * (270 * 1024)}}) + "\n"
    ).encode("utf-8")
    assert len(large_local_reply) > terminal_bridge._MAX_FRAME_BYTES
    assert len(large_mirror_reply) > terminal_bridge._MAX_FRAME_BYTES
    assert len(oversized_health_reply) > terminal_bridge._MAX_FRAME_BYTES

    srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def _serve() -> None:
        srv.settimeout(3.0)
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(3.0)
                raw = b""
                while b"\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if not raw:
                    continue
                req = json.loads(raw.decode("utf-8"))
                action = req.get("action")
                if action == "worktrees-read":
                    conn.sendall(large_local_reply)
                elif action == "fleet-mirror-read":
                    conn.sendall(large_mirror_reply)
                elif action == "health":
                    try:
                        conn.sendall(oversized_health_reply)
                    except OSError:
                        pass

    thread = _threading.Thread(target=_serve, daemon=True)
    thread.start()
    _routing.publish_active(
        mon_home / "status-monitor-routing",
        bind="127.0.0.1",
        port=port,
        pid=_os.getpid(),
        version=None,
        demote_existing=True,
    )
    try:
        snap = terminal_bridge.read_warm_snapshot("demo-proj", runtime_home=mon_home, timeout=3.0)
        health = terminal_bridge._resident_call("health", {}, runtime_home=mon_home, timeout=3.0)
    finally:
        srv.close()
        thread.join(timeout=3.0)

    assert snap["ok"] is True
    assert snap["local_available"] is True
    assert snap["mirror_available"] is True
    assert len(snap["entries"]) == 280
    # Non-snapshot control responses still reject frames exceeding _MAX_FRAME_BYTES.
    assert health is None


def test_jump_and_reconcile_degrade_cleanly_on_open_only_drivers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_entry = {
        "origin_env_id": "node-a:windows",
        "worktree_id": "calm-otter-1a2b",
        "machine": "node-a",
        "env": "windows",
        "is_local": True,
        "status": "active",
        "state": "clean",
        "mux_live": True,
        "recovery_candidate": False,
        "startup_policy": "manual",
        "tab_title": "[node-a/win] gizmo-dead calm-otter-1a2b ✓",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-calm-otter-1a2b"],
        "parked_resume_argv": None,
    }
    monkeypatch.setattr(
        terminal_bridge,
        "read_warm_snapshot",
        lambda _p, **kw: {"ok": True, "entries": [sample_entry]},
    )

    seen_ops: list[str] = []
    seen_open_keys: list[str] = []

    def open_only_caller(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        op = str(payload.get("op") or "")
        seen_ops.append(op)
        if op == "list":
            return {"ok": False, "error": {"code": "unsupported-op", "message": "wt is open-only"}}
        if op == "open":
            assert payload.get("tab_title") == "calm-otter-1a2b [node-a/win]"
            key = str(payload.get("operation_key") or "")
            replayed = key in seen_open_keys
            seen_open_keys.append(key)
            return {"ok": True, "backend": "wt", "pane_id": None, "launched": True, "replayed": replayed}
        return {"ok": False, "error": {"code": "unsupported-op", "message": "unsupported"}}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", open_only_caller)

    # Two explicit jumps on an open-only driver mint distinct operation_keys so a second
    # jump after closing the first tab actually opens a fresh tab instead of replaying.
    rc_jump1 = terminal_bridge_cli.main([
        "--json", "jump", "--project", "demo-proj", "--worktree-id", "calm-otter-1a2b",
    ])
    assert rc_jump1 == 0
    jump1_res = json.loads(capsys.readouterr().out)
    assert jump1_res["ok"] is True
    assert jump1_res["action"] == "opened"
    assert jump1_res["result"]["replayed"] is False

    rc_jump2 = terminal_bridge_cli.main([
        "--json", "jump", "--project", "demo-proj", "--worktree-id", "calm-otter-1a2b",
    ])
    assert rc_jump2 == 0
    jump2_res = json.loads(capsys.readouterr().out)
    assert jump2_res["ok"] is True
    assert jump2_res["action"] == "opened"
    assert jump2_res["result"]["replayed"] is False
    assert len(seen_open_keys) == 2 and seen_open_keys[0] != seen_open_keys[1]
    assert seen_ops == ["list", "open", "list", "open"]

    # reconcile --apply and --dry-run both return an empty actionable plan when list is unsupported.
    seen_ops.clear()
    rc_apply = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--apply"])
    assert rc_apply == 0
    apply_res = json.loads(capsys.readouterr().out)
    assert apply_res["ok"] is True
    assert apply_res["skipped"] is True
    assert apply_res["list_supported"] is False
    assert apply_res["unsupported_ops"] == ["list"]
    assert apply_res["plan"] == {
        "open_background_mux": [],
        "open_parked_recovery": [],
        "update_titles": [],
        "stale_final_tabs": [],
    }
    assert apply_res["reason"] == "unsupported-op"
    assert apply_res["applied"] == []
    assert seen_ops == ["list"]

    rc_dry = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--dry-run"])
    assert rc_dry == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["ok"] is True
    assert dry_res["skipped"] is True
    assert dry_res["list_supported"] is False
    assert dry_res["unsupported_ops"] == ["list"]
    assert dry_res["plan"] == {
        "open_background_mux": [],
        "open_parked_recovery": [],
        "update_titles": [],
        "stale_final_tabs": [],
    }


def test_reconcile_apply_treats_unsupported_set_title_as_skipped_while_preserving_errors(
    tmp_path: Path,
) -> None:
    plan = terminal_bridge.TabReconcilePlan(
        open_background_mux=(),
        open_parked_recovery=(),
        update_titles=(
            {"op": "set_title", "pane_id": 7, "worktree_id": "calm-otter-1a2b", "title": "[node-a/lin] calm-otter-1a2b ✓"},
        ),
    )
    res_unsupported = terminal_bridge.apply_tab_reconcile(
        plan,
        project="demo-proj",
        dry_run=False,
        terminal_caller=lambda _p: {"ok": False, "error": {"code": "unsupported-op", "message": "no set_title"}},
    )
    assert res_unsupported["ok"] is True
    assert res_unsupported["errors"] == []
    assert res_unsupported["unsupported_ops"] == ["set_title"]

    # Opening a missing tab whose driver rejects post-open set_title as unsupported-op
    # still succeeds and bubbles set_title into reconcile unsupported_ops.
    open_plan = terminal_bridge.TabReconcilePlan(
        open_background_mux=(
            {
                "op": "open",
                "worktree_id": "calm-otter-1a2b",
                "origin_env_id": "node-a:linux",
                "machine": "node-a",
                "env": "linux",
                "is_local": True,
                "tab_title": "[node-a/lin] calm-otter-1a2b ✓",
                "argv": ["tmux", "attach-session", "-t", "wt-calm-otter-1a2b"],
                "reason": "background-mux",
            },
        ),
        open_parked_recovery=(),
        update_titles=(),
    )

    def _open_ok_title_unsupported(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "open":
            return {"ok": True, "pane_id": 42}
        return {"ok": False, "error": {"code": "unsupported-op", "message": "no set_title"}}

    res_open_unsupported = terminal_bridge.apply_tab_reconcile(
        open_plan, project="demo-proj", dry_run=False, terminal_caller=_open_ok_title_unsupported,
    )
    assert res_open_unsupported["ok"] is True
    assert res_open_unsupported["errors"] == []
    assert res_open_unsupported["unsupported_ops"] == ["set_title"]

    res_failed = terminal_bridge.apply_tab_reconcile(
        plan,
        project="demo-proj",
        dry_run=False,
        terminal_caller=lambda _p: {"ok": False, "error": {"code": "command-failed", "message": "boom"}},
    )
    assert res_failed["ok"] is False
    assert len(res_failed["errors"]) == 1
    assert "unsupported_ops" not in res_failed


def test_build_direct_attach_supports_generalized_ssh_and_venue_transports_with_native_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps1 = tmp_path / "launch-session.ps1"
    sh = tmp_path / "launch-session.sh"
    ps1.write_text("# ps1\n", encoding="utf-8")
    sh.write_text("#!/bin/sh\n", encoding="utf-8")

    # 1. Plain ssh prefix (without trailing "--") still appends the remote mux attach command.
    plain_ssh = terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="linux",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
        transport_argv=["ssh", "-t", "node-b"],
        wrap_remote_script=ps1,
        origin_env_id="node-b:linux",
        machine="node-b",
        tab_title="[node-b/lin] calm-otter-1a2b",
        host_is_windows=True,
    )
    assert plain_ssh[:6] == ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(ps1), "--remote-attach"]
    sep = plain_ssh.index("--")
    assert plain_ssh[sep + 1 : sep + 4] == ["ssh", "-t", "node-b"]
    assert "tmux attach-session -t =wt-calm-otter-1a2b" in plain_ssh[sep + 4]

    # 2. Non-PTY `agent-codespaces ssh --remote-cmd`, `ssh -T`, and non-worktree-addressable
    # `agent-ssh copilot` are rejected rather than launching a non-interactive or wrong-anchor session.
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="linux",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
        transport_argv=["agent-codespaces", "ssh", "my-cs-1", "--remote-cmd"],
        wrap_remote_script=sh,
    ) == []
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="linux",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
        transport_argv=["ssh", "-T", "node-b"],
        wrap_remote_script=sh,
    ) == []
    assert terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="venue",
        mux_session=None,
        mux_live=False,
        transport_argv=["agent-ssh", "copilot", "node-b"],
    ) == []

    # Interactive `--` passthrough prefix appends the remote command and wraps on POSIX.
    gh_cs_ssh = terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="linux",
        mux_session=None,
        mux_live=False,
        transport_argv=["gh", "codespace", "ssh", "-c", "my-cs-1", "--"],
        wrap_remote_script=sh,
        origin_env_id="agent-codespaces:my-cs-1",
        machine="agent-codespaces",
        tab_title="[agent-codespaces] my-cs-1",
        host_is_windows=False,
    )
    assert gh_cs_ssh[:3] == ["bash", str(sh), "--remote-attach"]
    sep_gh = gh_cs_ssh.index("--")
    assert gh_cs_ssh[sep_gh + 1 : sep_gh + 7] == ["gh", "codespace", "ssh", "-c", "my-cs-1", "--"]
    assert "demo-proj --worktree-id calm-otter-1a2b" in gh_cs_ssh[sep_gh + 7]

    # 3. Supported interactive TTY venue copilot targets forward `--worktree-id` and reject mismatched muxes.
    for provider, target in [
        ("agent-codespaces", "my-cs-1"),
        ("agent-containers", "ctr-1"),
    ]:
        argv = terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session="wt-calm-otter-1a2b",
            mux_live=True,
            transport_argv=[provider, "copilot", target],
            wrap_remote_script=None,
        )
        assert argv == [provider, "copilot", target, "--worktree-id", "calm-otter-1a2b"]
        # Mismatched custom mux session or conflicting explicit --worktree-id is refused.
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session="custom-other-mux",
            mux_live=True,
            transport_argv=[provider, "copilot", target],
        ) == []
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session=None,
            mux_live=False,
            transport_argv=[provider, "copilot", target, "--worktree-id", "other-wt-9999"],
        ) == []

    # 4. Snapshot + parked-resume round-trip threads transport_argv + destination env,
    # serializes option-like tokens (`-t`, `--`) cleanly, and resolves the shared launch script once.
    from worktree_manager import relocated_launch

    resolve_script_calls = 0

    def _count_script() -> Path:
        nonlocal resolve_script_calls
        resolve_script_calls += 1
        return ps1

    monkeypatch.setattr(relocated_launch, "_relocated_launch_script", _count_script)

    def _fake_caller(action: str, _payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if action == "worktrees-read":
            return {"ok": True, "worktrees": []}
        return {
            "ok": True,
            "peers": [],
            "worktrees": [
                {
                    "origin_env_id": "agent-containers:ctr-1",
                    "wt": {
                        "id": "calm-otter-1a2b", "status": "active", "state": "clean",
                        "mux_live": False, "recovery_candidate": True,
                        "transport_argv": ["agent-containers", "copilot", "ctr-1"],
                    },
                },
                {
                    "origin_env_id": "node-b:linux",
                    "wt": {
                        "id": "brisk-fern-22cc", "status": "active", "state": "clean",
                        "env": "linux", "mux_live": False, "recovery_candidate": True,
                        "transport_argv": ["ssh", "-t", "node-b"],
                    },
                },
            ],
        }

    snap = terminal_bridge.read_warm_snapshot("demo-proj", resident_caller=_fake_caller)
    assert snap["ok"] is True
    assert resolve_script_calls == 1
    by_wt = {e["worktree_id"]: e for e in snap["entries"]}
    assert "--remote-attach" in by_wt["calm-otter-1a2b"]["attach_argv"]
    assert by_wt["calm-otter-1a2b"]["attach_argv"][-5:] == [
        "agent-containers", "copilot", "ctr-1", "--worktree-id", "calm-otter-1a2b",
    ]

    # Option-like tokens (`-t`, `--`) survive parked-prompt parsing via `--transport-arg=<value>`.
    parked_ssh = by_wt["brisk-fern-22cc"]["parked_resume_argv"]
    assert parked_ssh is not None
    parsed_ssh = terminal_bridge_cli._build_parser().parse_args(parked_ssh[parked_ssh.index("parked-prompt") :])
    assert parsed_ssh.transport_argv == ["ssh", "-t", "node-b"]
    assert parsed_ssh.remote_env == "linux"

    # Cross-platform parked resume: resuming a Linux SSH row on Windows keeps bash (never pwsh -EncodedCommand).
    import os as _os
    import subprocess as _subprocess

    launched: list[list[str]] = []

    def _record_call(cmd: list[str]) -> int:
        launched.append(list(cmd))
        return 0

    monkeypatch.setattr("builtins.input", lambda _prompt="": "r")
    monkeypatch.setattr(_os, "name", "nt")
    monkeypatch.setattr(_subprocess, "call", _record_call)
    rc_parked = terminal_bridge_cli._run_parked_prompt(parsed_ssh)
    assert rc_parked == 0
    assert len(launched) == 1
    sep_l = launched[0].index("--")
    assert launched[0][sep_l + 1 : sep_l + 4] == ["ssh", "-t", "node-b"]
    assert "bash -lc" in launched[0][sep_l + 4]
    assert "EncodedCommand" not in launched[0][sep_l + 4]

    parked_gh = terminal_bridge.build_parked_resume_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        remote_env="linux",
        transport_argv=["gh", "codespace", "ssh", "-c", "my-cs-1", "--"],
        manager_command=["worktree-manager"],
    )
    parsed_gh = terminal_bridge_cli._build_parser().parse_args(parked_gh[parked_gh.index("parked-prompt") :])
    assert parsed_gh.transport_argv == ["gh", "codespace", "ssh", "-c", "my-cs-1", "--"]


def test_remote_attach_wrappers_and_venue_transports_match_owner_parsers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise wrapper lease invocations and generalized venue transport argv against owner CLI parsers."""
    import argparse
    import ast
    import sys
    from types import ModuleType, SimpleNamespace

    repo_root = Path(__file__).resolve().parents[2]

    def _stub_plugin_resolve() -> None:
        pr = ModuleType("plugin_resolve")
        pr.__path__ = []
        refl = ModuleType("plugin_resolve.reflection")
        refl.selection_json = lambda value: value  # type: ignore[attr-defined]
        refl.selection_spec = lambda value: value  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "plugin_resolve", pr)
        monkeypatch.setitem(sys.modules, "plugin_resolve.reflection", refl)

    _stub_plugin_resolve()

    # 1. Native wrappers (launch-session.ps1 and launch-session.sh) <-> agent-worktrees terminal parser.
    ps1_text = (repo_root / "worktree-manager" / "bin" / "launch-session.ps1").read_text(encoding="utf-8")
    sh_text = (repo_root / "worktree-manager" / "bin" / "launch-session.sh").read_text(encoding="utf-8")
    for text in (ps1_text, sh_text):
        for token in (
            "attach-register", "attach-release", "--timeout", "--worktree-id",
            "--wrapper-pid", "--attachment-id", "--origin-env-id", "--machine", "--env", "--tab-title", "--json",
        ):
            assert token in text

    tc_src = repo_root / "plugins" / "agent-worktrees" / "src" / "agent_worktrees" / "terminal_control_cli.py"
    tc_tree = ast.parse(tc_src.read_text(encoding="utf-8"))
    tc_fn = next(
        n for n in tc_tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_build_parser"
    )
    tc_ns: dict[str, Any] = {
        "argparse": argparse,
        "terminal_control": SimpleNamespace(
            DRIVER_NAMES=("wezterm", "konsole", "tabby", "wt", "none"),
            DEFAULT_COMMAND_TIMEOUT_S=5.0,
        ),
    }
    exec(compile(ast.Module(body=[tc_fn], type_ignores=[]), str(tc_src), "exec"), tc_ns)
    aw_parser: argparse.ArgumentParser = tc_ns["_build_parser"]()

    reg = aw_parser.parse_args([
        "--timeout", "1.5", "attach-register",
        "--worktree-id", "calm-otter-1a2b",
        "--wrapper-pid", "4242",
        "--attachment-id", "att-0123456789abcdef",
        "--json",
        "--origin-env-id", "node-b:linux",
        "--machine", "node-b",
        "--env", "linux",
        "--tab-title", "[node-b/lin] calm-otter-1a2b",
    ])
    assert reg.subcommand == "attach-register"
    assert reg.worktree_id == "calm-otter-1a2b"
    assert reg.wrapper_pid == 4242
    assert reg.attachment_id == "att-0123456789abcdef"
    assert reg.origin_env_id == "node-b:linux"
    assert reg.json is True

    rel = aw_parser.parse_args([
        "--timeout", "1.5", "attach-release",
        "--attachment-id", "att-0123456789abcdef",
        "--json",
    ])
    assert rel.subcommand == "attach-release"
    assert rel.attachment_id == "att-0123456789abcdef"
    assert rel.json is True

    # 2. agent-codespaces copilot owner parser (forwards --worktree-id).
    cs_pkg = ModuleType("fixture_cs")
    cs_pkg.__path__ = []
    cs_prep = ModuleType("fixture_cs.plugin_preparation")
    cs_prep.disabled_plugin = lambda value: value  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fixture_cs", cs_pkg)
    monkeypatch.setitem(sys.modules, "fixture_cs.plugin_preparation", cs_prep)

    cs_venue_src = repo_root / "plugins" / "agent-codespaces" / "src" / "agent_codespaces" / "copilot_venue.py"
    cs_venue_tree = ast.parse(cs_venue_src.read_text(encoding="utf-8"))
    cs_venue_fn = next(
        n for n in cs_venue_tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "add_copilot_subparser"
    )
    cs_ns: dict[str, Any] = {"argparse": argparse, "__package__": "fixture_cs"}
    exec(compile(ast.Module(body=[cs_venue_fn], type_ignores=[]), str(cs_venue_src), "exec"), cs_ns)

    cs_parser = argparse.ArgumentParser(prog="agent-codespaces")
    cs_sub = cs_parser.add_subparsers(dest="command")
    cs_ns["add_copilot_subparser"](cs_sub)

    cs_copilot_argv = terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="venue",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
        transport_argv=["agent-codespaces", "copilot", "my-cs-1"],
    )
    parsed_cs_cop = cs_parser.parse_args(cs_copilot_argv[1:])
    assert parsed_cs_cop.command == "copilot"
    assert parsed_cs_cop.name == "my-cs-1"
    assert parsed_cs_cop.worktree_id == "calm-otter-1a2b"
    assert parsed_cs_cop.stop is False and parsed_cs_cop.detach is False

    # Parser-backed regression: both providers accept lifecycle flags and their unambiguous
    # argparse abbreviations (`--stop`, `--sto`, `--detach`, `--det`), so interactive attach must reject them.
    for flag, attr in (("--stop", "stop"), ("--sto", "stop"), ("--detach", "detach"), ("--det", "detach")):
        assert getattr(cs_parser.parse_args(["copilot", "my-cs-1", flag]), attr) is True
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session="wt-calm-otter-1a2b",
            mux_live=True,
            transport_argv=["agent-codespaces", "copilot", "my-cs-1", flag],
        ) == []
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session=None,
            mux_live=False,
            transport_argv=["agent-codespaces", "copilot", flag, "my-cs-1"],
        ) == []

    # 3. agent-containers copilot owner parser (forwards --worktree-id).
    ctr_src = repo_root / "plugins" / "agent-containers" / "src" / "agent_containers" / "copilot_venue.py"
    ctr_tree = ast.parse(ctr_src.read_text(encoding="utf-8"))
    ctr_fns: list[ast.stmt] = [
        n for n in ctr_tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name in {"add_plugin_selection_arguments", "add_copilot_subparser"}
    ]
    ctr_ns: dict[str, Any] = {
        "argparse": argparse,
        "selection_json": lambda value: value,
        "selection_spec": lambda value: value,
    }
    exec(compile(ast.Module(body=ctr_fns, type_ignores=[]), str(ctr_src), "exec"), ctr_ns)
    ctr_parser = argparse.ArgumentParser(prog="agent-containers")
    ctr_sub = ctr_parser.add_subparsers(dest="command")
    ctr_ns["add_copilot_subparser"](ctr_sub)

    ctr_argv = terminal_bridge.build_direct_attach_argv(
        project="demo-proj",
        worktree_id="calm-otter-1a2b",
        is_local=False,
        env="venue",
        mux_session="wt-calm-otter-1a2b",
        mux_live=True,
        transport_argv=["agent-containers", "copilot", "ctr-1"],
    )
    parsed_ctr = ctr_parser.parse_args(ctr_argv[1:])
    assert parsed_ctr.command == "copilot"
    assert parsed_ctr.name == "ctr-1"
    assert parsed_ctr.worktree_id == "calm-otter-1a2b"
    assert parsed_ctr.stop is False and parsed_ctr.detach is False

    for flag, attr in (("--stop", "stop"), ("--sto", "stop"), ("--detach", "detach"), ("--det", "detach")):
        assert getattr(ctr_parser.parse_args(["copilot", "ctr-1", flag]), attr) is True
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session="wt-calm-otter-1a2b",
            mux_live=True,
            transport_argv=["agent-containers", "copilot", "ctr-1", flag],
        ) == []
        assert terminal_bridge.build_direct_attach_argv(
            project="demo-proj",
            worktree_id="calm-otter-1a2b",
            is_local=False,
            env="venue",
            mux_session=None,
            mux_live=False,
            transport_argv=["agent-containers", "copilot", flag, "ctr-1"],
        ) == []


def test_read_warm_snapshot_and_watch_cache_reuse_default_runtime_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Default runtime-home lookup resolves once per snapshot and is reused across healthy feed ticks."""
    from worktree_manager import terminal_bridge_cache

    resolve_calls = 0
    fake_home = tmp_path / "rt-home"
    fake_home.mkdir()

    def _fake_default_home() -> Path:
        nonlocal resolve_calls
        resolve_calls += 1
        return fake_home

    monkeypatch.setattr(terminal_bridge, "_default_runtime_home", _fake_default_home)
    seen_homes: list[Path | None] = []

    def _fake_resident_call(action: str, payload: dict[str, Any], *, runtime_home: Path | None = None, **kw: Any) -> dict[str, Any]:
        seen_homes.append(runtime_home)
        if action == "worktrees-read":
            return {"ok": True, "worktrees": []}
        return {"ok": True, "peers": [], "worktrees": []}

    monkeypatch.setattr(terminal_bridge, "_resident_call", _fake_resident_call)
    snap = terminal_bridge.read_warm_snapshot("demo-proj")
    assert snap["ok"] is True
    assert resolve_calls == 1
    assert seen_homes == [fake_home, fake_home]

    # Across healthy watch_title_cache iterations, default runtime_home resolves once; disconnect resets it.
    resolve_calls = 0
    outcomes = iter(["interval", "disconnected", "interval"])
    connected_homes: list[Path | None] = []

    class _FakeFeed:
        def __init__(self, project: str, *, runtime_home: Path | None) -> None:
            self._runtime_home = runtime_home
            self._sock: object | None = None

        def connect(self, *, timeout_s: float, stop_event: Any) -> bool:
            connected_homes.append(self._runtime_home)
            self._sock = object()
            return True

        def wait_for_commit_or_interval(self, *, interval_s: float, stop_event: Any) -> str:
            out = next(outcomes, "interval")
            if out == "disconnected":
                self._sock = None
            return out

        def close(self) -> None:
            self._sock = None

    monkeypatch.setattr(terminal_bridge_cache, "_PersistentFeedClient", _FakeFeed)
    res = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles.json",
        interval_s=0.1,
        max_iterations=4,
        sleep_fn=lambda _s, _e: None,
    )
    assert res["ok"] is True
    assert res["iterations"] == 4
    assert resolve_calls == 2  # once initially, once after disconnected reset
    assert connected_homes == [fake_home, fake_home]


def test_select_complete_slot_skips_versions_iterdir_when_current_marker_valid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Valid ``current-version`` resolves without enumerating historical ``versions/*``."""
    from collections.abc import Iterator
    import os as _os
    from worktree_manager import agent_plugin_runtime as apr

    root = tmp_path / ".agent-worktrees"
    versions = root / "versions"
    active = versions / "1.42.5-dev1"
    for slot in (active, versions / "1.40.0-dev1"):
        py = slot / ("Scripts/python.exe" if _os.name == "nt" else "bin/python")
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("", encoding="utf-8")
        (slot / ".install-complete.json").write_text("{}", encoding="utf-8")
    (root / "current-version").write_text("1.42.5-dev1\n", encoding="utf-8")

    real_iterdir = Path.iterdir
    iterdir_calls: list[Path] = []

    def _spy_iterdir(self: Path) -> Iterator[Path]:
        if self == versions:
            iterdir_calls.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _spy_iterdir)
    assert apr._select_complete_slot(root) == active.resolve()
    assert iterdir_calls == []

    # Removing the active marker falls back to enumerating versions/.
    (root / "current-version").unlink()
    assert apr._select_complete_slot(root) == active.resolve()
    assert len(iterdir_calls) == 1


def test_missing_default_runtime_home_does_not_repeat_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When _default_runtime_home() returns None, snapshot and watch_title_cache skip redundant scans."""
    from worktree_manager import terminal_bridge_cache

    resolve_calls = 0
    resident_calls = 0

    def _none_home() -> Path | None:
        nonlocal resolve_calls
        resolve_calls += 1
        return None

    def _fail_resident(*_a: Any, **_kw: Any) -> dict[str, Any] | None:
        nonlocal resident_calls
        resident_calls += 1
        return None

    monkeypatch.setattr(terminal_bridge, "_default_runtime_home", _none_home)
    monkeypatch.setattr(terminal_bridge, "_resident_call", _fail_resident)

    snap = terminal_bridge.read_warm_snapshot("demo-proj")
    assert snap["ok"] is False
    assert resolve_calls == 1
    assert resident_calls == 0

    resolve_calls = 0
    sleeps: list[float] = []
    res = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "missing.json",
        interval_s=0.1,
        max_iterations=2,
        sleep_fn=lambda sec, _ev: sleeps.append(sec),
    )
    assert res["ok"] is False
    assert resolve_calls == 2
    assert resident_calls == 0
    assert len(sleeps) == 1


def test_final_tab_detection_badges_stale_tabs_and_close_final_safety(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FINAL worktree tabs get FINAL badges, surface in stale_final_tabs, and only close with confirmation."""
    final_title = terminal_bridge.format_tab_title(
        machine="dev-box",
        env="windows",
        worktree_id="done-otter-11aa",
        is_final=True,
    )
    assert final_title == f"done-otter-11aa [dev-box/win] {terminal_bridge.GLYPH_CLEAN} FINAL"

    entries = [
        {
            "origin_env_id": "dev-box:windows",
            "worktree_id": "done-otter-11aa",
            "machine": "dev-box",
            "env": "windows",
            "is_local": True,
            "status": "finalized",
            "state": "completed",
            "mux_live": False,
            "tab_title": final_title,
            "attach_argv": [],
        },
        {
            "origin_env_id": "dev-box:windows",
            "worktree_id": "live-fox-22bb",
            "machine": "dev-box",
            "env": "windows",
            "is_local": True,
            "status": "active",
            "state": "clean",
            "mux_live": True,
            "tab_title": f"[dev-box/win] live-fox-22bb {terminal_bridge.GLYPH_CLEAN}",
            "attach_argv": ["psmux", "attach-session", "-t", "wt-live-fox-22bb"],
        },
    ]
    panes = [
        {"pane_id": 11, "worktree_id": "done-otter-11aa", "origin_env_id": "dev-box:windows", "tab_title": "[dev-box/win] done-otter-11aa ✓"},
        {"pane_id": 12, "worktree_id": "live-fox-22bb", "origin_env_id": "dev-box:windows", "tab_title": f"[dev-box/win] live-fox-22bb {terminal_bridge.GLYPH_CLEAN}"},
        # Pane from another repository must NOT be flagged as FINAL.
        {"pane_id": 13, "worktree_id": "other-repo-99zz", "origin_env_id": "dev-box:windows", "tab_title": "[dev-box/win] other-repo-99zz"},
    ]
    plan = terminal_bridge.plan_tab_reconcile(entries, panes)
    assert [t["pane_id"] for t in plan.stale_final_tabs] == [11]
    assert plan.stale_final_tabs[0]["status"] == "finalized"
    assert [u["pane_id"] for u in plan.update_titles] == [11]
    assert plan.update_titles[0]["title"] == final_title

    # apply_tab_reconcile never auto-closes stale FINAL tabs.
    term_ops: list[dict[str, Any]] = []

    def _record_term_op(payload: dict[str, Any]) -> dict[str, Any]:
        term_ops.append(dict(payload))
        return {"ok": True}

    applied = terminal_bridge.apply_tab_reconcile(
        plan,
        project="demo-proj",
        dry_run=False,
        terminal_caller=_record_term_op,
    )
    assert applied["ok"] is True
    assert [op["op"] for op in term_ops] == ["set_title"]

    # CLI stale-tabs + close-final safety checks.
    current_entries: list[dict[str, Any]] = list(entries)
    monkeypatch.setattr(
        terminal_bridge,
        "read_warm_snapshot",
        lambda _p, **_kw: {"ok": True, "entries": list(current_entries)},
    )
    closed_panes: list[int] = []

    def _fake_ctrl(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": panes}
        if payload["op"] == "close":
            closed_panes.append(int(payload["pane_id"]))
            return {"ok": True}
        return {"ok": True}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _fake_ctrl)

    rc_stale = terminal_bridge_cli.main(["--json", "stale-tabs", "--project", "demo-proj"])
    assert rc_stale == 0
    stale_out = json.loads(capsys.readouterr().out)
    assert [t["pane_id"] for t in stale_out["stale_final_tabs"]] == [11]

    # close-final --dry-run validates targets and previews closes without prompting or mutating.
    rc_dry = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--pane-id", "11", "--dry-run",
    ])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert [t["pane_id"] for t in dry_out["would_close"]] == [11]
    assert closed_panes == []

    # close-final refuses without --yes in --json mode.
    rc_need_confirm = terminal_bridge_cli.main(["--json", "close-final", "--project", "demo-proj", "--all"])
    assert rc_need_confirm == 1
    need_out = json.loads(capsys.readouterr().out)
    assert need_out["confirmation_required"] is True
    assert closed_panes == []

    # close-final refuses non-FINAL active pane, even when zero FINAL tabs exist.
    rc_non_final = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--pane-id", "12", "--yes",
    ])
    assert rc_non_final == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not-final"
    assert closed_panes == []

    current_entries[:] = [entries[1]]  # only active worktree, zero FINAL tabs
    rc_empty_explicit = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--pane-id", "12", "--yes",
    ])
    assert rc_empty_explicit == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not-final"
    assert closed_panes == []
    current_entries[:] = list(entries)

    # Interactive confirmation revalidates snapshot + panes after input(); if worktree resumed, refuses close.
    class _FakeTty:
        def isatty(self) -> bool:
            return True

    def _confirm_and_resume(_prompt: str = "") -> str:
        # Simulate worktree resuming to active while operator was reading the confirmation prompt.
        current_entries[0] = {**entries[0], "status": "active", "state": "clean", "mux_live": True}
        return "y"

    import sys as _sys

    # Managed agent session (COPILOT_AGENT_SESSION_ID set) must never block on input() even on a TTY.
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "agent-session-123")
    monkeypatch.setattr(_sys, "stdin", _FakeTty())
    monkeypatch.setattr("builtins.input", lambda _p="": (_ for _ in ()).throw(AssertionError("must not prompt")))
    rc_managed = terminal_bridge_cli.main(["close-final", "--project", "demo-proj", "--pane-id", "11"])
    assert rc_managed == 1
    _ = capsys.readouterr()
    assert closed_panes == []

    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    monkeypatch.setattr("builtins.input", _confirm_and_resume)
    rc_reval = terminal_bridge_cli.main(["close-final", "--project", "demo-proj", "--pane-id", "11"])
    assert rc_reval == 1
    _ = capsys.readouterr()
    assert closed_panes == []
    current_entries[:] = list(entries)

    # close-final closes verified FINAL pane with --yes.
    rc_close = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--pane-id", "11", "--yes",
    ])
    assert rc_close == 0
    close_out = json.loads(capsys.readouterr().out)
    assert close_out["ok"] is True
    assert [c["pane_id"] for c in close_out["closed"]] == [11]
    assert closed_panes == [11]

    # Disconnected remote peer's cached FINAL tab stays visible in stale-tabs,
    # but is excluded from close-final eligibility (neither --all nor --pane-id closes it).
    remote_final_entry = {
        "origin_env_id": "node-b:linux",
        "worktree_id": "remote-done-88ff",
        "machine": "node-b",
        "env": "linux",
        "is_local": False,
        "status": "finalized",
        "state": "completed",
        "mux_live": False,
        "tab_title": f"[node-b/lin] remote-done-88ff {terminal_bridge.GLYPH_CLEAN} FINAL",
        "attach_argv": [],
    }
    remote_pane = {
        "pane_id": 14,
        "worktree_id": "remote-done-88ff",
        "origin_env_id": "node-b:linux",
        "tab_title": f"[node-b/lin] remote-done-88ff {terminal_bridge.GLYPH_CLEAN} FINAL",
    }
    monkeypatch.setattr(
        terminal_bridge,
        "read_warm_snapshot",
        lambda _p, **_kw: {
            "ok": True,
            "peers": [{"origin_env_id": "node-b:linux", "conn_state": "disconnected"}],
            "entries": [remote_final_entry],
        },
    )
    def _disc_ctrl(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": [remote_pane]}
        if payload["op"] == "close":
            closed_panes.append(int(payload["pane_id"]))
            return {"ok": True}
        return {"ok": True}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _disc_ctrl)
    closed_panes.clear()
    rc_stale_disc = terminal_bridge_cli.main([
        "--json", "stale-tabs", "--project", "demo-proj", "--include-remote",
    ])
    assert rc_stale_disc == 0
    disc_tabs = json.loads(capsys.readouterr().out)["stale_final_tabs"]
    assert [(t["pane_id"], t["close_eligible"]) for t in disc_tabs] == [(14, False)]

    rc_close_disc = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--include-remote", "--all", "--yes",
    ])
    assert rc_close_disc == 0
    assert json.loads(capsys.readouterr().out)["closed"] == []
    assert closed_panes == []

    rc_close_disc_id = terminal_bridge_cli.main([
        "--json", "close-final", "--project", "demo-proj", "--include-remote", "--pane-id", "14", "--yes",
    ])
    assert rc_close_disc_id == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not-final"
    assert closed_panes == []

    # compact_title_cache_payload derives is_final from either status or state (matching planner).
    from worktree_manager import terminal_bridge_cache

    compact = terminal_bridge_cache.compact_title_cache_payload(
        "demo-proj",
        {
            "entries": [
                {
                    "origin_env_id": "dev-box:windows",
                    "worktree_id": "state-only-final-44dd",
                    "machine": "dev-box",
                    "env": "windows",
                    "status": "",
                    "state": "finalized",
                    "tab_title": "[dev-box/win] state-only-final-44dd ✓ FINAL",
                },
            ],
        },
    )
    assert compact["entries"][0]["is_final"] is True


def test_watch_title_cache_auto_open_respects_user_closed_tabs_and_dual_feed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """watch_title_cache --auto-open opens new agents, suppresses user-closed tabs until resume, and wakes on mirror commits."""
    from worktree_manager import terminal_bridge_cache

    live_entry = {
        "origin_env_id": "node-b:linux",
        "worktree_id": "fresh-otter-33cc",
        "machine": "node-b",
        "env": "linux",
        "is_local": False,
        "status": "active",
        "state": "clean",
        "mux_live": True,
        "tab_title": "[node-b/lin] fresh-otter-33cc ✓",
        "attach_argv": ["ssh", "-t", "node-b", "bash -lc 'tmux attach-session -t =wt-fresh-otter-33cc'"],
    }
    stopped_entry = {**live_entry, "mux_live": False}

    # Tick 1: new live remote agent appears -> auto-opened (pane 50).
    # Tick 2: user closes pane 50 while mux stays live -> suppressed (NOT reopened).
    # Tick 3: mux stops -> clears suppression.
    # Tick 4: agent resumes (mux_live=True again) -> auto-opened (pane 51).
    snapshots = [
        {"ok": True, "entries": [live_entry]},
        {"ok": True, "entries": [live_entry]},
        {"ok": True, "entries": [stopped_entry]},
        {"ok": True, "entries": [live_entry]},
    ]
    panes_seq: list[list[dict[str, Any]]] = [
        [],
        [],
        [],
        [],
    ]
    tick = 0
    opened_calls: list[dict[str, Any]] = []

    def _snap_reader(_project: str, **_kw: Any) -> dict[str, Any]:
        nonlocal tick
        idx = min(tick, len(snapshots) - 1)
        tick += 1
        return snapshots[idx]

    def _term_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": panes_seq[min(tick - 1, len(panes_seq) - 1)]}
        if payload["op"] == "open":
            opened_calls.append(dict(payload))
            return {"ok": True, "pane_id": 49 + len(opened_calls)}
        return {"ok": True}

    class _NoopFeed:
        def __init__(self, _project: str, *, runtime_home: Path | None, action: str = "worktrees-feed") -> None:
            self._sock: object | None = object()
            self._runtime_home = runtime_home
            self._action = action

        def connect(self, **_kw: Any) -> bool:
            self._sock = object()
            return True

        def wait_for_commit_or_interval(self, **_kw: Any) -> str:
            return "commit"

        def close(self) -> None:
            self._sock = None

    monkeypatch.setattr(terminal_bridge_cache, "_PersistentFeedClient", _NoopFeed)
    monkeypatch.setattr(terminal_bridge_cache, "_wait_any_feed", lambda _feeds, **_kw: "commit")

    res = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles.json",
        interval_s=0.1,
        max_iterations=4,
        snapshot_reader=_snap_reader,
        sleep_fn=lambda _s, _e: None,
        auto_open=True,
        include_remote=True,
        terminal_caller=_term_caller,
    )
    assert res["ok"] is True
    assert res["auto_opened"] == 2
    assert len(opened_calls) == 2

    # Temporary mirror unavailability must preserve last_open_targets AND manual-close suppression:
    # if the user closes a remote tab DURING a mirror outage, recovery must suppress it (zero reopen).
    last_open: dict[tuple[str, str], bool] = {("node-b:linux", "fresh-otter-33cc"): False}
    user_closed: dict[tuple[str, str], bool] = {}
    reopened_after_drop: list[dict[str, Any]] = []

    def _drop_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        reopened_after_drop.append(dict(payload))
        return {"ok": True, "pane_id": 60}

    # Mirror drops temporarily while operator closes the pane -> last_open history survives outage.
    assert terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj",
        {"ok": True, "local_available": True, "mirror_available": False, "entries": []},
        include_remote=True,
        terminal_caller=_drop_caller,
        last_open_targets=last_open,
        user_closed_targets=user_closed,
    ) == 0
    assert ("node-b:linux", "fresh-otter-33cc") in last_open
    # Mirror recovers with mux still live -> missing-pane transition recorded as user-closed (zero reopen).
    assert terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj",
        {"ok": True, "local_available": True, "mirror_available": True, "entries": [live_entry]},
        include_remote=True,
        terminal_caller=_drop_caller,
        last_open_targets=last_open,
        user_closed_targets=user_closed,
    ) == 0
    assert ("node-b:linux", "fresh-otter-33cc") in user_closed
    assert reopened_after_drop == []

    # Shared worktree_id across two origins: if only one open succeeds, the failed origin
    # must NOT enter last_open_targets (or get suppressed on the next tick).
    dup_win = {
        "origin_env_id": "dev:windows", "worktree_id": "shared-wt-55ee",
        "machine": "dev", "env": "windows", "is_local": True,
        "status": "active", "state": "clean", "mux_live": True,
        "tab_title": "[dev/win] shared-wt-55ee ✓",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-shared-wt-55ee"],
    }
    dup_wsl = {
        "origin_env_id": "dev:wsl", "worktree_id": "shared-wt-55ee",
        "machine": "dev", "env": "wsl", "is_local": False,
        "status": "active", "state": "clean", "mux_live": True,
        "tab_title": "[dev/WSL] shared-wt-55ee ✓",
        "attach_argv": ["ssh", "-t", "dev-wsl", "bash -lc 'tmux attach-session -t =wt-shared-wt-55ee'"],
    }
    dup_last: dict[tuple[str, str], bool] = {}
    dup_closed: dict[tuple[str, str], bool] = {}

    def _partial_open(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        if payload["op"] == "open":
            if "[dev/win]" in str(payload.get("tab_title") or ""):
                return {"ok": True, "pane_id": 70}
            return {"ok": False, "error": {"code": "command-failed", "message": "transient"}}
        return {"ok": True}

    assert terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj",
        {"ok": True, "local_available": True, "mirror_available": True, "entries": [dup_win, dup_wsl]},
        include_remote=True,
        terminal_caller=_partial_open,
        last_open_targets=dup_last,
        user_closed_targets=dup_closed,
    ) == 1
    assert dup_last == {("dev:windows", "shared-wt-55ee"): True}
    assert ("dev:wsl", "shared-wt-55ee") not in dup_last

    # When no terminal is running (list fails), auto-open never spawns a cold terminal.
    cold_opens: list[dict[str, Any]] = []

    def _cold_list_fail_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": False, "error": {"code": "command-failed", "message": "not running"}}
        cold_opens.append(dict(payload))
        return {"ok": True}

    res_cold = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles2.json",
        once=True,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": [live_entry]},
        auto_open=True,
        include_remote=True,
        terminal_caller=_cold_list_fail_caller,
    )
    assert res_cold["ok"] is True
    assert res_cold["auto_opened"] == 0
    assert cold_opens == []

    # Default terminal_caller in watch_title_cache forwards explicit runtime_home to terminal control.
    custom_home = tmp_path / "isolated-rt-home"
    seen_term_homes: list[Path | None] = []

    def _capture_term_home(
        payload: dict[str, Any], *, runtime_home: Path | None = None, **_kw: Any,
    ) -> dict[str, Any]:
        seen_term_homes.append(runtime_home)
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        return {"ok": True, "pane_id": 88}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _capture_term_home)
    res_home = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles3.json",
        runtime_home=custom_home,
        once=True,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": [live_entry]},
        auto_open=True,
        include_remote=True,
    )
    assert res_home["ok"] is True
    assert seen_term_homes and all(h == custom_home for h in seen_term_homes)


def test_wait_any_feed_wakes_immediately_on_mirror_snapshot_socketpair() -> None:
    """Real unpatched _PersistentFeedClient + _wait_any_feed wakes on fleet-mirror-feed snapshot."""
    import socket as _socket
    from worktree_manager import terminal_bridge_cache

    s1_a, s1_b = _socket.socketpair()
    s2_a, s2_b = _socket.socketpair()
    try:
        f_local = terminal_bridge_cache._PersistentFeedClient("demo-proj", runtime_home=None, action="worktrees-feed")
        f_mirror = terminal_bridge_cache._PersistentFeedClient("demo-proj", runtime_home=None, action="fleet-mirror-feed")
        f_local._sock = s1_a
        f_mirror._sock = s2_a
        # Heartbeat alone does not wake early; subsequent snapshot frame wakes immediately as "commit".
        s2_b.sendall(b'{"type":"heartbeat","mirror_seq":4}\n{"type":"snapshot","mirror_seq":5}\n')
        assert terminal_bridge_cache._wait_any_feed([f_local, f_mirror], interval_s=1.0, stop_event=None) == "commit"
        assert f_mirror._buf == b""
    finally:
        for sock in (s1_a, s1_b, s2_a, s2_b):
            sock.close()


def test_reconcile_launch_cold_starts_terminal_and_lua_wires_close_final(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """reconcile --apply --launch opens tabs even when no terminal window is running; Lua wires Ctrl+Shift+X."""
    entries = [
        {
            "origin_env_id": "dev-box:windows",
            "worktree_id": "calm-otter-1a2b",
            "machine": "dev-box",
            "env": "windows",
            "is_local": True,
            "status": "active",
            "state": "clean",
            "mux_live": True,
            "tab_title": "[dev-box/win] calm-otter-1a2b ✓",
            "attach_argv": ["psmux", "attach-session", "-t", "wt-calm-otter-1a2b"],
        },
    ]
    monkeypatch.setattr(terminal_bridge, "read_warm_snapshot", lambda _p, **_kw: {"ok": True, "entries": entries})
    seen_ops: list[str] = []
    seen_open_timeouts: list[float | None] = []

    def _cold_ctrl(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        seen_ops.append(str(payload["op"]))
        if payload["op"] == "list":
            return {"ok": False, "error": {"code": "command-failed", "message": "failed to connect"}}
        if payload["op"] == "capabilities":
            return {"ok": True, "available": True, "ops": ["capabilities", "list", "open", "focus", "close", "set_title"]}
        if payload["op"] == "open":
            raw_t = payload.get("timeout_s")
            seen_open_timeouts.append(float(raw_t) if isinstance(raw_t, (int, float)) else None)
            return {"ok": True, "pane_id": 1}
        return {"ok": True}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _cold_ctrl)

    # Without --launch, reconcile --apply fails closed when terminal list fails.
    rc_fail = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--apply"])
    assert rc_fail == 1
    _ = capsys.readouterr()
    assert seen_ops == ["list"]

    # Transient/malformed list errors must NEVER cold-launch even with --launch.
    for bad_list in (
        {"ok": False, "error": {"code": "timeout", "message": "wezterm cli timed out"}},
        {"ok": False, "error": {"code": "command-failed", "message": "wezterm cli list returned invalid JSON"}},
        {"ok": False, "error": {"code": "command-failed", "message": "broken pipe"}},
    ):
        seen_ops.clear()

        def _bad_ctrl(payload: dict[str, Any], _resp: dict[str, Any] = bad_list, **_kw: Any) -> dict[str, Any]:
            seen_ops.append(str(payload["op"]))
            return _resp

        monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _bad_ctrl)
        rc_bad = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--apply", "--launch"])
        assert rc_bad == 1
        _ = capsys.readouterr()
        assert seen_ops == ["list"]

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _cold_ctrl)

    # With --launch and definite not-running list error, checks capabilities and passes bounded timeout_s to open.
    seen_ops.clear()
    seen_open_timeouts.clear()
    rc_ok = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--apply", "--launch"])
    assert rc_ok == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert seen_ops[:3] == ["list", "capabilities", "open"]
    assert seen_open_timeouts == [12.0]

    # Generated Lua includes remote reconcile, Ctrl+Shift+X close-final InputSelector, and cache-only toast.
    lua = wezterm_lua.render_wezterm_bridge_lua("demo-proj", include_remote=True, close_final_key="X")
    assert "include_remote = true" in lua
    assert 'close_final_key = "X"' in lua
    assert '"stale-tabs"' in lua
    assert '"close-final"' in lua
    assert "close_eligible" in lua
    assert "captured_ids" in lua
    assert '"--all"' not in lua
    assert "notify_new_final_tabs" in lua
    update_block = lua.split('wezterm.on("update-status"', 1)[1].split("end)", 1)[0]
    assert "run_child_process" not in update_block


def test_watch_title_cache_skips_idle_terminal_list_polling_and_lua_throttles_final_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """watch_title_cache must not poll terminal.list on unchanged periodic ticks; Lua gates FINAL scans on cache changes."""
    from worktree_manager import terminal_bridge_cache, wezterm_lua

    entry_a = {
        "origin_env_id": "dev:windows",
        "worktree_id": "steady-rivet-11aa",
        "machine": "dev",
        "env": "windows",
        "is_local": True,
        "status": "active",
        "state": "clean",
        "mux_live": True,
        "tab_title": "[dev/win] steady-rivet-11aa ✓",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-steady-rivet-11aa"],
    }
    entry_b = {
        **entry_a,
        "worktree_id": "bright-gear-22bb",
        "tab_title": "[dev/win] bright-gear-22bb ✓",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-bright-gear-22bb"],
    }
    # 4 identical ticks followed by 1 tick where a new live mux agent appears.
    snapshots = [
        {"ok": True, "entries": [entry_a]},
        {"ok": True, "entries": [entry_a]},
        {"ok": True, "entries": [entry_a]},
        {"ok": True, "entries": [entry_a]},
        {"ok": True, "entries": [entry_a, entry_b]},
    ]
    tick = 0
    list_calls = 0
    open_calls: list[str] = []

    def _snap_reader(_project: str, **_kw: Any) -> dict[str, Any]:
        nonlocal tick
        idx = min(tick, len(snapshots) - 1)
        tick += 1
        return snapshots[idx]

    def _term_caller(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal list_calls
        if payload["op"] == "list":
            list_calls += 1
            panes = [{"pane_id": 1, "tab_id": 1, "window_id": 0, "worktree_id": "steady-rivet-11aa", "tab_title": entry_a["tab_title"]}]
            return {"ok": True, "panes": panes}
        if payload["op"] == "open":
            open_calls.append(str(payload.get("worktree_id") or ""))
            return {"ok": True, "pane_id": 2}
        return {"ok": True}

    class _NoopFeed:
        def __init__(self, _project: str, *, runtime_home: Path | None, action: str = "worktrees-feed") -> None:
            self._sock: object | None = object()
            self._runtime_home = runtime_home
            self._action = action

        def connect(self, **_kw: Any) -> bool:
            self._sock = object()
            return True

        def wait_for_commit_or_interval(self, **_kw: Any) -> str:
            return "interval"

        def close(self) -> None:
            self._sock = None

    monkeypatch.setattr(terminal_bridge_cache, "_PersistentFeedClient", _NoopFeed)
    monkeypatch.setattr(terminal_bridge_cache, "_wait_any_feed", lambda _feeds, **_kw: "interval")

    res = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles.json",
        interval_s=0.1,
        max_iterations=5,
        snapshot_reader=_snap_reader,
        sleep_fn=lambda _s, _e: None,
        auto_open=True,
        include_remote=False,
        terminal_caller=_term_caller,
    )
    assert res["ok"] is True
    # Only tick 1 (initial) and tick 5 (entry_b appeared) should query terminal.list.
    assert list_calls == 2
    assert open_calls == ["bright-gear-22bb"]

    # Transient open failure on an unchanged snapshot must retry after backoff and succeed.
    transient_attempts = 0
    transient_list_calls = 0
    fake_clock = [100.0]

    def _monotonic() -> float:
        return fake_clock[0]

    def _advance_sleep(_s: float, _e: Any) -> None:
        fake_clock[0] += 5.0

    def _transient_term_caller(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal transient_attempts, transient_list_calls
        if payload["op"] == "list":
            transient_list_calls += 1
            panes = (
                [{"pane_id": 9, "tab_id": 9, "window_id": 0, "worktree_id": "steady-rivet-11aa", "tab_title": entry_a["tab_title"]}]
                if transient_attempts >= 2
                else []
            )
            return {"ok": True, "panes": panes}
        if payload["op"] == "open":
            transient_attempts += 1
            if transient_attempts == 1:
                return {"ok": False, "error": {"code": "timeout", "message": "transient open failure"}}
            return {"ok": True, "pane_id": 9}
        return {"ok": True}

    class _SteppingFeed(_NoopFeed):
        def wait_for_commit_or_interval(self, **_kw: Any) -> str:
            fake_clock[0] += 5.0
            return "interval"

    def _wait_step(_feeds: Any, **_kw: Any) -> str:
        fake_clock[0] += 5.0
        return "interval"

    monkeypatch.setattr(terminal_bridge_cache, "_PersistentFeedClient", _SteppingFeed)
    monkeypatch.setattr(terminal_bridge_cache, "_wait_any_feed", _wait_step)
    monkeypatch.setattr("worktree_manager.terminal_bridge_cache.time.monotonic", _monotonic)

    res_retry = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles_retry.json",
        interval_s=0.1,
        max_iterations=4,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": [entry_a]},
        sleep_fn=_advance_sleep,
        auto_open=True,
        include_remote=False,
        terminal_caller=_transient_term_caller,
    )
    assert res_retry["ok"] is True
    assert transient_attempts == 2
    assert res_retry["auto_opened"] == 1
    # Tick 1 failed, tick 2 retried & succeeded, ticks 3 & 4 stayed idle (zero extra list polls).
    assert transient_list_calls == 2

    # Remote live mux transitioning from empty attach_argv to a usable command must change
    # the reconciliation signature and immediately open without waiting for title changes.
    remote_not_ready = {
        "origin_env_id": "node-b:linux",
        "worktree_id": "remote-ready-33cc",
        "machine": "node-b",
        "env": "linux",
        "is_local": False,
        "status": "active",
        "state": "clean",
        "mux_live": True,
        "tab_title": "[node-b/lin] remote-ready-33cc ✓",
        "attach_argv": [],
    }
    remote_ready = {
        **remote_not_ready,
        "attach_argv": ["ssh", "-t", "node-b", "bash -lc 'tmux attach-session -t =wt-remote-ready-33cc'"],
    }
    ready_snaps = [
        {"ok": True, "entries": [remote_not_ready]},
        {"ok": True, "entries": [remote_ready]},
    ]
    ready_tick = 0
    ready_opened: list[str] = []

    def _ready_reader(_p: str, **_kw: Any) -> dict[str, Any]:
        nonlocal ready_tick
        snap = ready_snaps[min(ready_tick, len(ready_snaps) - 1)]
        ready_tick += 1
        return snap

    def _ready_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": []}
        if payload["op"] == "open":
            ready_opened.append(str(payload.get("worktree_id") or ""))
            return {"ok": True, "pane_id": 44}
        return {"ok": True}

    res_ready = terminal_bridge_cache.watch_title_cache(
        "demo-proj",
        out_path=tmp_path / "titles_ready.json",
        interval_s=0.1,
        max_iterations=2,
        snapshot_reader=_ready_reader,
        sleep_fn=_advance_sleep,
        auto_open=True,
        include_remote=True,
        terminal_caller=_ready_caller,
    )
    assert res_ready["ok"] is True
    assert ready_opened == ["remote-ready-33cc"]

    # Background auto-open restores the unambiguous active pane for the opened tab's window
    # (reading nested rec["result"]["window_id"] across two windows), and skips focus restoration
    # when multiple tabs in the same window report is_active=True (WezTerm per-tab semantics).
    focus_calls: list[int] = []
    two_window_panes = [
        {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "steady-rivet-11aa", "tab_title": entry_a["tab_title"]},
        {"pane_id": 20, "tab_id": 20, "window_id": 1, "is_active": True, "worktree_id": "other-wt-44dd", "tab_title": "[dev/win] other-wt-44dd"},
    ]

    def _two_window_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": two_window_panes}
        if payload["op"] == "open":
            return {"ok": True, "pane_id": 22, "window_id": 1}
        if payload["op"] == "focus":
            focus_calls.append(int(payload["pane_id"]))
            return {"ok": True}
        return {"ok": True}

    opened_two_win = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj",
        {"ok": True, "entries": [entry_a, entry_b]},
        include_remote=False,
        terminal_caller=_two_window_caller,
        last_open_targets={},
        user_closed_targets={},
    )
    assert opened_two_win == 1
    assert focus_calls == [20]

    # Ambiguous multi-tab is_active=True in the same window must NOT call focus.
    ambig_focus_calls: list[int] = []
    ambig_panes = [
        {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "steady-rivet-11aa", "tab_title": entry_a["tab_title"]},
        {"pane_id": 11, "tab_id": 11, "window_id": 0, "is_active": True, "worktree_id": "other-wt-44dd", "tab_title": "[dev/win] other-wt-44dd"},
    ]

    def _ambig_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": ambig_panes}
        if payload["op"] == "open":
            return {"ok": True, "pane_id": 12, "window_id": 0}
        if payload["op"] == "focus":
            ambig_focus_calls.append(int(payload["pane_id"]))
            return {"ok": True}
        return {"ok": True}

    opened_ambig = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj",
        {"ok": True, "entries": [entry_a, entry_b]},
        include_remote=False,
        terminal_caller=_ambig_caller,
        last_open_targets={},
        user_closed_targets={},
    )
    assert opened_ambig == 1
    assert ambig_focus_calls == []

    # Lua skips JSON re-parse on unchanged raw cache and throttles FINAL-tab scans per window
    # (covering newly opened FINAL tabs and multiple windows without unthrottled tab-switch scans).
    lua = wezterm_lua.render_wezterm_bridge_lua("demo-proj", include_remote=True)
    assert "LAST_CACHE_RAW" in lua
    assert "if raw == LAST_CACHE_RAW then" in lua
    assert "next(LIVE_FINAL_KEYS) == nil" in lua
    assert "LAST_FINAL_SCAN_AT" in lua
    assert "window:window_id()" in lua
    assert "if not force and (now - (LAST_FINAL_SCAN_AT[win_key] or 0)) < interval then" in lua
    update_block = lua.split('wezterm.on("update-status"', 1)[1].split("end)", 1)[0]
    assert "local refreshed = refresh_live_titles_from_cache(cfg)" in update_block
    assert "pcall(notify_new_final_tabs, window, cfg, refreshed)" in update_block
    assert "pcall(sort_window_tabs, window, cfg)" in update_block


def test_cli_only_grouping_age_sort_dedup_focus_cooldown_if_active_and_startup_tabs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers CLI-only filtering (no ACP), machine+env+age sorting, duplicate dedup, focus restore, cooldown, --if-active, and startup-tabs."""
    from worktree_manager import terminal_bridge_cache

    e_local_new = {
        "origin_env_id": "dev:windows", "worktree_id": "newer-cli-22bb", "machine": "dev", "env": "windows",
        "is_local": True, "status": "active", "state": "dirty", "mux_live": True, "interface": "cli",
        "started_at": "2026-12-16T10:00:00",
        "tab_title": "newer-cli-22bb [dev/win] ✚",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-newer-cli-22bb"],
    }
    e_local_old = {
        "origin_env_id": "dev:windows", "worktree_id": "older-cli-11aa", "machine": "dev", "env": "windows",
        "is_local": True, "status": "active", "state": "dirty", "mux_live": True, "interface": "cli",
        "started_at": "2026-12-15T08:00:00",
        "tab_title": "older-cli-11aa [dev/win] ✚",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-older-cli-11aa"],
    }
    e_local_acp = {
        "origin_env_id": "dev:windows", "worktree_id": "acp-agent-33cc", "machine": "dev", "env": "windows",
        "is_local": True, "status": "active", "state": "dirty", "mux_live": True, "interface": "acp",
        "started_at": "2026-12-14T08:00:00",
        "tab_title": "acp-agent-33cc [dev/win] ✚",
        "attach_argv": ["psmux", "attach-session", "-t", "wt-acp-agent-33cc"],
    }
    e_remote_b = {
        "origin_env_id": "node-b:linux", "worktree_id": "rem-old-44dd", "machine": "node-b", "env": "linux",
        "is_local": False, "status": "active", "state": "dirty", "mux_live": True, "interface": "cli",
        "started_at": "2026-12-15T01:00:00",
        "tab_title": "rem-old-44dd [node-b/lin] ✚",
        "attach_argv": ["ssh", "-t", "node-b", "tmux attach-session -t =wt-rem-old-44dd"],
    }
    e_remote_a = {
        "origin_env_id": "node-a:wsl", "worktree_id": "rem-wsl-55ee", "machine": "node-a", "env": "wsl",
        "is_local": False, "status": "active", "state": "dirty", "mux_live": True, "interface": "cli",
        "started_at": "2026-12-16T01:00:00",
        "tab_title": "rem-wsl-55ee [node-a/WSL] ✚",
        "attach_argv": ["ssh", "-t", "node-a-wsl", "tmux attach-session -t =wt-rem-wsl-55ee"],
    }
    e_final = {
        "origin_env_id": "dev:windows", "worktree_id": "done-wt-66ff", "machine": "dev", "env": "windows",
        "is_local": True, "status": "finalized", "state": "completed", "mux_live": False, "interface": "cli",
        "started_at": "2026-12-10T01:00:00",
        "tab_title": "done-wt-66ff [dev/win] ✓ FINAL",
        "attach_argv": [],
    }
    all_entries = [e_remote_b, e_local_new, e_local_acp, e_remote_a, e_local_old, e_final]

    # 1. plan_tab_reconcile excludes ACP, groups by machine+env then sorts by age,
    #    closes ONLY confirmed duplicate single-pane agent tabs on distinct tab_ids,
    #    and preserves same-tab splits, cwd-only ordinary shells, non-agent tabs, and FINAL tabs.
    panes: list[dict[str, Any]] = [
        {"pane_id": 1, "tab_id": 1, "window_id": 0, "is_active": True, "worktree_id": None, "tab_title": "pwsh.exe"},
        {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
        {"pane_id": 11, "tab_id": 11, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
        # Same-tab split on tab_id=12 -> must NEVER be closed!
        {"pane_id": 12, "tab_id": 12, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
        {"pane_id": 13, "tab_id": 12, "window_id": 0, "is_active": False, "worktree_id": None, "tab_title": "pwsh.exe"},
        # Ordinary shell inferred only from cwd (empty tab_title, no origin_env_id/WT_ID) -> must NEVER be closed!
        {"pane_id": 14, "tab_id": 14, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": ""},
        {"pane_id": 20, "tab_id": 20, "window_id": 0, "is_active": True, "worktree_id": "done-wt-66ff", "tab_title": e_final["tab_title"]},
    ]
    plan = terminal_bridge.plan_tab_reconcile(
        all_entries, panes, include_remote=True, focused_pane_ids={11},
    )
    # ACP entry must NOT be opened; remaining CLI agents open in grouped (dev/win, node-a/wsl, node-b/lin) + age order.
    assert [x["worktree_id"] for x in plan.open_background_mux] == [
        "newer-cli-22bb", "rem-wsl-55ee", "rem-old-44dd",
    ]
    # Duplicate active CLI tab closes ONLY unfocused single-pane confirmed tab 10 (keeping focused tab 11);
    # split tab 12 (panes 12/13), cwd-only shell pane 14, non-agent pane 1, and FINAL pane 20 are untouched.
    assert len(plan.close_duplicate_tabs) == 1
    assert plan.close_duplicate_tabs[0]["pane_id"] == 10
    assert plan.close_duplicate_tabs[0]["kept_pane_id"] == 11
    assert [x["pane_id"] for x in plan.stale_final_tabs] == [20]
    # cwd-only shell pane 14 must NOT be retitled (so a second reconciliation pass still spares it!).
    assert all(u["pane_id"] != 14 for u in plan.update_titles)
    pass2_panes = [p for p in panes if p["pane_id"] != 10]
    plan_pass2 = terminal_bridge.plan_tab_reconcile(all_entries, pass2_panes, include_remote=True, focused_pane_ids={11})
    assert plan_pass2.close_duplicate_tabs == ()
    assert all(u["pane_id"] != 14 for u in plan_pass2.update_titles)

    # 1b. Recycled pane ID after mux restart is refused at close boundary without killing unrelated tab.
    recycled_close_calls: list[int] = []

    def _recycled_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            # Mux restarted: pane 10 is now an unrelated shell tab!
            return {"ok": True, "panes": [{"pane_id": 10, "tab_id": 99, "window_id": 0, "worktree_id": None, "tab_title": "pwsh.exe"}]}
        if payload["op"] == "close":
            recycled_close_calls.append(int(payload["pane_id"]))
        return {"ok": True}

    stale_close_out = terminal_bridge.apply_tab_reconcile(
        terminal_bridge.TabReconcilePlan((), (), (), close_duplicate_tabs=plan.close_duplicate_tabs),
        project="demo-proj", dry_run=False, terminal_caller=_recycled_caller,
    )
    assert stale_close_out["ok"] is False
    assert recycled_close_calls == []
    assert stale_close_out["errors"][0]["error"]["code"] == "stale-target"

    # 1b2. Cross-origin survivor guard: if dev:windows keeper pane 11 disappears and only node-b:linux's
    #      tab with the same worktree_id & [node-b/lin] badge remains, refuse to close pane 10!
    cross_origin_closes: list[int] = []

    def _cross_origin_caller(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {
                "ok": True,
                "panes": [
                    {"pane_id": 10, "tab_id": 10, "window_id": 0, "worktree_id": "older-cli-11aa", "tab_title": "older-cli-11aa [dev/win] ✚"},
                    {"pane_id": 77, "tab_id": 77, "window_id": 0, "worktree_id": "older-cli-11aa", "tab_title": "older-cli-11aa [node-b/lin] ✚"},
                ],
            }
        if payload["op"] == "close":
            cross_origin_closes.append(int(payload["pane_id"]))
        return {"ok": True}

    cross_out = terminal_bridge.apply_tab_reconcile(
        terminal_bridge.TabReconcilePlan(
            (), (), (),
            close_duplicate_tabs=plan.close_duplicate_tabs,
            duplicate_wt_ids=frozenset({"older-cli-11aa"}),
        ),
        project="demo-proj", dry_run=False, terminal_caller=_cross_origin_caller,
    )
    assert cross_out["ok"] is False
    assert cross_origin_closes == []
    assert cross_out["errors"][0]["error"]["code"] == "stale-target"

    # 1c. CLI --dry-run uses top-level focused_pane_id consistently with --apply.
    monkeypatch.setattr(terminal_bridge, "read_warm_snapshot", lambda _p, **_k: {"ok": True, "entries": [e_local_old]})
    monkeypatch.setattr(
        terminal_bridge,
        "call_resident_terminal_control",
        lambda payload, **_k: {
            "ok": True,
            "focused_pane_id": 11,
            "panes": [
                {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
                {"pane_id": 11, "tab_id": 11, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
            ],
        },
    )
    assert terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--dry-run"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["plan"]["close_duplicate_tabs"][0]["pane_id"] == 10
    assert dry_out["plan"]["close_duplicate_tabs"][0]["kept_pane_id"] == 11

    # 2. Compact title cache emits deterministic machine+env+age sort_rank for Lua sorting.
    compact = terminal_bridge_cache.compact_title_cache_payload("demo-proj", {"entries": all_entries})
    ranks = {e["worktree_id"]: e["sort_rank"] for e in compact["entries"]}
    assert ranks["older-cli-11aa"] < ranks["newer-cli-22bb"] < ranks["rem-wsl-55ee"] < ranks["rem-old-44dd"]

    # 3. _sync_auto_open_tabs uses focused_pane_id (even with multiple is_active=True tabs),
    #    closes duplicate active-agent tab, detects manual close, holds during cooldown, and reloads after cooldown.
    clock = [1000.0]
    ops_log: list[dict[str, Any]] = []
    live_panes: list[dict[str, Any]] = [
        {"pane_id": 1, "tab_id": 1, "window_id": 0, "is_active": True, "worktree_id": None, "tab_title": "pwsh.exe"},
        {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
    ]
    focused_id = [1]

    def _sync_caller(payload: dict[str, Any]) -> dict[str, Any]:
        ops_log.append(dict(payload))
        if payload["op"] == "list":
            return {"ok": True, "focused_pane_id": focused_id[0], "panes": list(live_panes)}
        if payload["op"] == "open":
            new_pid = 50 + len(ops_log)
            live_panes.append({
                "pane_id": new_pid, "tab_id": new_pid, "window_id": 0, "is_active": True,
                "worktree_id": payload.get("worktree_id"), "tab_title": payload.get("tab_title", ""),
            })
            return {"ok": True, "pane_id": new_pid, "window_id": 0}
        if payload["op"] == "close":
            live_panes[:] = [p for p in live_panes if p["pane_id"] != payload["pane_id"]]
            return {"ok": True}
        return {"ok": True}

    last_open: dict[tuple[str, str], bool] = {}
    user_closed: dict[tuple[str, str], Any] = {}
    term_state: dict[str, Any] = {}
    snap_two = {"ok": True, "local_available": True, "mirror_available": True, "entries": [e_local_old, e_local_new, e_local_acp]}
    opened_1 = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj", snap_two, include_remote=False, terminal_caller=_sync_caller,
        last_open_targets=last_open, user_closed_targets=user_closed,
        terminal_state=term_state, close_cooldown_s=60.0, now_fn=lambda: clock[0],
    )
    assert opened_1 == 1
    # Focus must be restored to user's focused_pane_id=1 despite multiple is_active=True panes!
    assert any(c.get("op") == "focus" and c.get("pane_id") == 1 for c in ops_log)
    # ACP agent must never be opened.
    assert not any(c.get("op") == "open" and c.get("worktree_id") == "acp-agent-33cc" for c in ops_log)

    # Simulate operator manually closing newer-cli-22bb:
    live_panes[:] = [p for p in live_panes if p.get("worktree_id") != "newer-cli-22bb"]
    ops_log.clear()
    clock[0] = 1010.0
    opened_during_cd = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj", snap_two, include_remote=False, terminal_caller=_sync_caller,
        last_open_targets=last_open, user_closed_targets=user_closed,
        terminal_state=term_state, close_cooldown_s=60.0, now_fn=lambda: clock[0],
    )
    assert opened_during_cd == 0
    assert ("dev:windows", "newer-cli-22bb") in user_closed
    assert term_state.get("next_cooldown_expiry") == 1070.0

    # Still within cooldown at t=1050 -> stays suppressed.
    clock[0] = 1050.0
    opened_still_cd = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj", snap_two, include_remote=False, terminal_caller=_sync_caller,
        last_open_targets=last_open, user_closed_targets=user_closed,
        terminal_state=term_state, close_cooldown_s=60.0, now_fn=lambda: clock[0],
    )
    assert opened_still_cd == 0

    # If GUI exits during cooldown, next_cooldown_expiry clears (no 50ms busy-loop) while suppression stays recorded.
    clock[0] = 1055.0
    terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj", snap_two, include_remote=False,
        terminal_caller=lambda _p: {"ok": False, "error": {"code": "unavailable", "message": "no live WezTerm GUI socket found"}},
        last_open_targets=last_open, user_closed_targets=user_closed,
        terminal_state=term_state, close_cooldown_s=60.0, now_fn=lambda: clock[0],
    )
    assert term_state.get("available") is False
    assert term_state.get("next_cooldown_expiry") is None
    assert ("dev:windows", "newer-cli-22bb") in user_closed

    # After cooldown expires at t=1075 -> active CLI agent reloads automatically with focus restored!
    ops_log.clear()
    clock[0] = 1075.0
    opened_after_cd = terminal_bridge_cache._sync_auto_open_tabs(
        "demo-proj", snap_two, include_remote=False, terminal_caller=_sync_caller,
        last_open_targets=last_open, user_closed_targets=user_closed,
        terminal_state=term_state, close_cooldown_s=60.0, now_fn=lambda: clock[0],
    )
    assert opened_after_cd == 1
    assert ("dev:windows", "newer-cli-22bb") not in user_closed
    assert any(c.get("op") == "focus" and c.get("pane_id") == 1 for c in ops_log)

    # 3b. watch_title_cache detects a terminal-side manual close even when the snapshot never changes.
    w_clock = [2000.0]
    w_panes: list[dict[str, Any]] = [
        {"pane_id": 10, "tab_id": 10, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]},
    ]
    w_opened: list[str] = []
    w_tick = [0]

    def _w_snap(_project: str, **_k: Any) -> dict[str, Any]:
        w_tick[0] += 1
        if w_tick[0] == 2:
            # Operator manually closes tab between probes while snapshot stays identical.
            w_panes.clear()
            w_clock[0] += 15.0
        elif w_tick[0] == 3:
            w_clock[0] += 15.0  # still inside 40s cooldown
        elif w_tick[0] == 4:
            w_clock[0] += 30.0  # cooldown expired
        return {"ok": True, "local_available": True, "mirror_available": True, "entries": [e_local_old]}

    def _w_term(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": True, "panes": list(w_panes)}
        if payload["op"] == "open":
            w_opened.append(str(payload.get("worktree_id") or ""))
            w_panes.append({"pane_id": 99, "tab_id": 99, "window_id": 0, "is_active": True, "worktree_id": "older-cli-11aa", "tab_title": e_local_old["tab_title"]})
            return {"ok": True, "pane_id": 99, "window_id": 0}
        return {"ok": True}

    class _MockFeed:
        def __init__(self, _p: str, *, runtime_home: Path | None, action: str = "worktrees-feed") -> None:
            self._sock: object | None = object()
            self._runtime_home = runtime_home
            self._action = action

        def connect(self, **_k: Any) -> bool:
            self._sock = object()
            return True

        def wait_for_commit_or_interval(self, **_k: Any) -> str:
            return "interval"

        def close(self) -> None:
            self._sock = None

    monkeypatch.setattr(terminal_bridge_cache, "_PersistentFeedClient", _MockFeed)
    monkeypatch.setattr(terminal_bridge_cache, "_wait_any_feed", lambda _f, **_k: "interval")
    monkeypatch.setattr("time.monotonic", lambda: w_clock[0])
    w_res = terminal_bridge_cache.watch_title_cache(
        "demo-proj", out_path=tmp_path / "unchanged-snap.json", interval_s=1.0, max_iterations=4,
        snapshot_reader=_w_snap, sleep_fn=lambda _s, _e: None,
        auto_open=True, include_remote=False, close_cooldown_s=40.0, pane_probe_interval_s=10.0,
        terminal_caller=_w_term,
    )
    assert w_res["ok"] is True
    assert w_opened == ["older-cli-11aa"]

    # 4. CLI startup-tabs returns grouped + age-sorted CLI-only tabs, and reconcile --launch --if-active
    #    skips cold-launch when only ACP / inactive / parked-recovery worktrees exist (zero live CLI agents).
    e_parked_only = {
        "origin_env_id": "dev:windows", "worktree_id": "parked-wt-77aa", "machine": "dev", "env": "windows",
        "is_local": True, "status": "active", "state": "clean", "mux_live": False, "interface": "cli",
        "recovery_candidate": True, "startup_policy": "reopen-tab",
        "started_at": "2026-12-13T01:00:00",
        "tab_title": "parked-wt-77aa [dev/win] ⏸",
        "attach_argv": ["demo-proj", "--worktree-id", "parked-wt-77aa"],
        "parked_resume_argv": ["worktree-manager", "terminal", "parked-prompt", "--project", "demo-proj", "--worktree-id", "parked-wt-77aa"],
    }
    monkeypatch.setattr(terminal_bridge, "read_warm_snapshot", lambda _p, **_k: {"ok": True, "entries": all_entries})
    rc_st = terminal_bridge_cli.main(["--json", "startup-tabs", "--project", "demo-proj", "--include-remote"])
    assert rc_st == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["ok"] is True
    assert [t["worktree_id"] for t in st_out["tabs"]] == [
        "older-cli-11aa", "newer-cli-22bb", "rem-wsl-55ee", "rem-old-44dd",
    ]

    monkeypatch.setattr(terminal_bridge, "read_warm_snapshot", lambda _p, **_k: {"ok": True, "entries": [e_local_acp, e_final, e_parked_only]})
    open_attempted: list[dict[str, Any]] = []

    def _not_running_caller(payload: dict[str, Any], **_k: Any) -> dict[str, Any]:
        if payload["op"] == "list":
            return {"ok": False, "error": {"code": "unavailable", "message": "no live WezTerm GUI socket found"}}
        if payload["op"] == "capabilities":
            return {"ok": True, "available": True, "ops": ["capabilities", "list", "open", "focus", "close", "set_title"]}
        if payload["op"] == "open":
            open_attempted.append(payload)
        return {"ok": True}

    monkeypatch.setattr(terminal_bridge, "call_resident_terminal_control", _not_running_caller)
    rc_if = terminal_bridge_cli.main(["--json", "reconcile", "--project", "demo-proj", "--apply", "--launch", "--if-active"])
    assert rc_if == 0
    if_out = json.loads(capsys.readouterr().out)
    assert if_out["ok"] is True and if_out["launched"] is False and if_out["reason"] == "no-active-cli-agents"
    assert open_attempted == []

    # 5. Lua emits focus-preserving tab sort (non-agent tabs last, strict origin/badge lookup) and zero-blank-tab gui-startup.
    lua_startup = wezterm_lua.render_wezterm_bridge_lua("demo-proj", include_remote=True, restore_on_startup=True)
    assert "LIVE_ORDER_RANK" in lua_startup
    assert "local function tab_sort_rank(tab, orig_idx)" in lua_startup
    assert "return r or (100000 + orig_idx)" in lua_startup
    assert "return 200000 + orig_idx" in lua_startup
    assert "act.MoveTab(desired_idx)" in lua_startup
    assert "orig_active_tab:activate()" in lua_startup
    assert '"startup-tabs"' in lua_startup
    assert "wezterm.mux.spawn_window({ args = first.argv })" in lua_startup
    assert "win:spawn_tab({ args = item.argv })" in lua_startup









