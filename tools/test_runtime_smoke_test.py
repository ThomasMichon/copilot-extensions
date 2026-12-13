"""Cross-platform unit tests for standalone tools/runtime_smoke_test.py."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_MODULE_PATH = Path(__file__).resolve().parent / "runtime_smoke_test.py"
_SPEC = importlib.util.spec_from_file_location("runtime_smoke_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = mod
_SPEC.loader.exec_module(mod)


def _test_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in (
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "WINDIR",
        "TEMP",
        "TMP",
        "APPDATA",
        "LOCALAPPDATA",
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    return env


def _make_stub(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        py_path = bin_dir / f"{name}.py"
        py_path.write_text(body, encoding="utf-8")
        cmd_path = bin_dir / f"{name}.cmd"
        cmd_path.write_text(
            f'@echo off\r\n"{sys.executable}" "%~dp0{py_path.name}" %*\r\n',
            encoding="utf-8",
        )
        return cmd_path
    path = bin_dir / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_discover_default_project_stdlib_parser(tmp_path: Path) -> None:
    assert mod.discover_default_project(tmp_path) is None
    reg = tmp_path / ".agent-worktrees" / "projects.yaml"
    reg.parent.mkdir(parents=True)
    reg.write_text(
        "# header\nprojects:\n  # comment\n  demo-repo:\n    config_dir: .demo-repo\n  other-repo:\n    anchor: /tmp/other\n",
        encoding="utf-8",
    )
    assert mod.discover_default_project(tmp_path) == "demo-repo"


def test_detect_version_drift_grace_exemptions_and_home_scoping(tmp_path: Path) -> None:
    now = 2_000_000.0
    user_home = tmp_path / "copilot"  # Account name contains 'copilot' -- must NOT exempt stale daemons!
    other_home = tmp_path / "other-user"
    for root, ver, age in (
        (".agent-bridge", "0.20.4-dev1", 3600.0),
        (".agent-dispatch", "0.25.19-dev1", 120.0),
        (".agent-worktrees", "1.42.2-dev1", 3600.0),
        (".agent-mcp", "0.4.20-dev1", 3600.0),
    ):
        marker = user_home / root / "current-version"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(ver + "\n", encoding="utf-8")
        os.utime(marker, (now - age, now - age))

    processes = [
        # Account name contains 'copilot', but role is agent_bridge.server -> MUST flag as stale!
        (101, f"{user_home}/.agent-bridge/versions/0.19.0-dev1/bin/python -m agent_bridge.server"),
        (102, f"{user_home}/.agent-bridge/versions/0.20.4-dev1/bin/python -m agent_bridge.server"),
        (103, f"{user_home}/.agent-dispatch/versions/0.25.0-dev1/bin/python -m agent_dispatch.serve"),
        (104, f"{user_home}/.agent-worktrees/versions/1.30.0-dev1/bin/python -m agent_worktrees.normalized_backend -- copilot"),
        (105, f"{user_home}/.agent-bridge/versions/0.19.0-dev1/bin/python -m agent_bridge session-host-agent"),
        (106, f"{user_home}/.agent-mcp/versions/0.4.18-dev1/.venv/bin/python -m agent_mcp forward --config demo.yaml"),
        # Shared-host process belonging to a DIFFERENT home directory -> MUST be ignored!
        (107, f"{other_home}/.agent-bridge/versions/0.18.0-dev1/bin/python -m agent_bridge.server"),
    ]
    stale, exempted = mod.detect_version_drift(
        home=user_home, processes=processes, grace_seconds=900.0, now_epoch=now,
    )
    assert [p["pid"] for p in stale] == [101]
    assert {p["pid"] for p in exempted} == {104, 105, 106}


def test_analyze_picker_captures_clean_mux_unknown_and_traceback() -> None:
    st_ok, summary_ok, det_ok = mod.analyze_picker_captures(["Worktrees | demo-host | healthy\nwt-1 ready"])
    assert st_ok == "pass"
    assert det_ok["mux_unknown_count"] == 0
    assert "0 MUX(?)" in summary_ok

    st_warn, summary_warn, det_warn = mod.analyze_picker_captures([
        "Worktrees | demo-host\n  wt-alpha  MUX(?)  idle\n  wt-beta  MUX(?)  idle",
    ])
    assert st_warn == "warn"
    assert det_warn["mux_unknown_count"] == 2
    assert "MUX(?)" in summary_warn

    st_fail, summary_fail, det_fail = mod.analyze_picker_captures([
        "Traceback (most recent call last):\nModuleNotFoundError: No module named 'textual'",
    ])
    assert st_fail == "fail"
    assert "Traceback (most recent call last):" in det_fail["tracebacks"]
    assert "crashed" in summary_fail

    st_empty, _, _ = mod.analyze_picker_captures(["   \n  "])
    assert st_empty == "fail"


def test_bridge_all_projects_and_empty_live_sessions_with_active_wt_mux(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(
        bin_dir,
        "agent-bridge",
        """import json, sys
args = sys.argv[1:]
if "status" in args:
    print(json.dumps({"status": "ok", "version": "0.20.4", "ready": True, "topology_ready": True, "credential_relay_ready": True, "draining": False}))
elif "list" in args:
    assert "--all-projects" in args, f"expected --all-projects in {args}"
    print(json.dumps({"version": 1, "bridges": []}))
""",
    )
    monkeypatch.setattr(mod._probes, "list_local_wt_mux_sessions", lambda _env, **_kw: (["wt-demo-1234"], None))
    res = mod.check_bridge_and_live_sessions(
        env=_test_env(tmp_path, bin_dir),
        deadline=time.monotonic() + 30.0,
    )
    assert res.status == "fail"
    assert "empty despite 1 active local wt-* mux" in res.summary

    # Incomplete bridge inventory (complete=false) warns even with a live row.
    _make_stub(
        bin_dir,
        "agent-bridge",
        """import json, sys
args = sys.argv[1:]
if "status" in args:
    print(json.dumps({"status": "ok", "version": "0.20.4", "ready": True, "topology_ready": True, "credential_relay_ready": True, "draining": False}))
elif "list" in args:
    assert "--all-projects" in args, f"expected --all-projects in {args}"
    print(json.dumps({"version": 1, "complete": False, "bridges": [{"worktree_id": "wt-1", "live": True}]}))
""",
    )
    res_inc = mod.check_bridge_and_live_sessions(
        env=_test_env(tmp_path, bin_dir),
        deadline=time.monotonic() + 30.0,
    )
    assert res_inc.status == "warn"
    assert "incomplete" in res_inc.summary

    # Mux inspection failure must fail closed rather than looking like 0 sessions.
    monkeypatch.setattr(mod._probes, "list_local_wt_mux_sessions", lambda _env, **_kw: (None, "mux timed out"))
    res_mux_err = mod.check_bridge_and_live_sessions(
        env=_test_env(tmp_path, bin_dir),
        deadline=time.monotonic() + 30.0,
    )
    assert res_mux_err.status == "fail"
    assert "mux session inspection failed" in res_mux_err.summary


def test_dispatch_held_gone_fails_and_unconfigured_is_tolerated(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    anchor = tmp_path / "src" / "demo-project"
    anchor.mkdir(parents=True)
    _make_stub(
        bin_dir,
        "agent-dispatch",
        """import json, sys
if "health" in sys.argv[1:]:
    print(json.dumps({"backlog": {"held_gone": 2, "dead_letter": 0, "queued": 1}}))
""",
    )
    _make_stub(
        bin_dir,
        "agent-worktrees",
        f"""import json, sys
if "repos" in sys.argv[1:]:
    print({str(anchor)!r})
else:
    print(json.dumps({{"version": 1, "checked": 10, "found": 0, "findings": []}}))
""",
    )
    res = mod.check_dispatch_and_handoff(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        deadline=time.monotonic() + 30.0,
    )
    assert res.status == "fail"
    assert "2 held_gone" in res.summary

    _make_stub(
        bin_dir,
        "agent-dispatch",
        """import json, sys
if "installer-readiness" in sys.argv[1:]:
    print(json.dumps({"state": "not-configured"}))
else:
    raise SystemExit(1)
""",
    )
    res_unconf = mod.check_dispatch_and_handoff(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        deadline=time.monotonic() + 30.0,
    )
    assert res_unconf.status == "pass"


def test_promoted_overlay_pure_schema_verification(tmp_path: Path) -> None:
    fp_root = tmp_path / "local-promoted"
    mp_dir = fp_root / "generations" / "g1" / "marketplace"
    mp_dir.mkdir(parents=True)
    (fp_root / "promoted-footprint.json").write_text(
        json.dumps({"generation_dir": "generations/g1", "marketplace_dir": "generations/g1/marketplace"}),
        encoding="utf-8",
    )
    suite = tmp_path / ".copilot-extensions"
    suite.mkdir()
    (suite / "promoted-footprint-override.json").write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint-override", "version": 1, "path": str(fp_root)}),
        encoding="utf-8",
    )
    anchor = tmp_path / "src" / "demo-project"
    local_cfg = anchor / ".github" / "copilot" / "settings.local.json"
    local_cfg.parent.mkdir(parents=True)
    local_cfg.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(mp_dir)}}}}),
        encoding="utf-8",
    )
    ok_info = mod.check_promoted_overlay(tmp_path, anchor, {})
    assert ok_info["active"] is True and ok_info["ok"] is True

    local_cfg.write_text(
        json.dumps({
            "_illegal_key": True,
            "extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(mp_dir)}}},
        }),
        encoding="utf-8",
    )
    bad_info = mod.check_promoted_overlay(tmp_path, anchor, {})
    assert bad_info["ok"] is False
    assert "non-Copilot keys" in bad_info["error"]

    # Malformed non-object settings/manifest/override metadata fails closed without raising.
    local_cfg.write_text("[]", encoding="utf-8")
    assert mod.check_promoted_overlay(tmp_path, anchor, {})["ok"] is False
    (fp_root / "promoted-footprint.json").write_text("[]", encoding="utf-8")
    assert mod.check_promoted_overlay(tmp_path, anchor, {})["ok"] is False
    (suite / "promoted-footprint-override.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    bad_ovr = mod.check_promoted_overlay(tmp_path, anchor, {})
    assert bad_ovr["active"] is True and bad_ovr["ok"] is False


def test_remote_ssh_quoting_rejects_option_alias_and_preserves_path() -> None:
    args = mod.build_parser().parse_args([
        "--ssh", "demo-host",
        "--project", "my repo; touch /tmp/pwn",
        "--worktree-cwd", "/srv/wt one",
        "--resume-worktree", "wt $(id)",
    ])
    ssh_argv, remote_cmd = mod.build_remote_ssh_command(args)
    assert "--" in ssh_argv
    dash_idx = ssh_argv.index("--")
    assert ssh_argv[dash_idx + 1] == "demo-host"
    assert "${PATH:+:$PATH}" in remote_cmd
    assert "'my repo; touch /tmp/pwn'" in remote_cmd
    assert "--worktree-cwd '/srv/wt one'" in remote_cmd
    assert "'wt $(id)'" in remote_cmd

    bad_args = mod.build_parser().parse_args(["--ssh=-oProxyCommand=evil"])
    rc, payload = mod._run_remote_ssh(bad_args)
    assert rc == 1
    assert payload["overall"] == "fail"
    assert "Invalid SSH alias" in payload["error"]


def test_expired_deadline_fails_closed_and_non_utf8_bytes_do_not_crash(tmp_path: Path) -> None:
    past = time.monotonic() - 5.0
    env = _test_env(tmp_path, tmp_path / "empty-bin")
    svc = mod.check_services_and_convergence(env=env, drift_grace_seconds=900.0, deadline=past)
    assert svc.status == "fail"
    assert "budget exceeded" in svc.summary

    disp = mod.check_dispatch_and_handoff(env=env, deadline=past)
    assert disp.status == "fail"
    assert "budget exceeded" in disp.summary

    rc, out, _err, err_msg = mod.run_cmd(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'box:\\xe2\\x94\\x80 bad:\\xff\\n')"],
        timeout=10.0,
    )
    assert err_msg is None and rc == 0
    assert "box:" in out and "\ufffd" in out


def test_include_resume_probe_fails_closed_on_nonzero_pane_exit(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "agent-worktrees", "")
    _make_stub(bin_dir, "copilot", "")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "")

    def fake_run(argv: Any, **_kwargs: Any) -> tuple[int, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            # Match real nested `{worktree: ..., launch: {cmd, work_dir, env}}` envelope!
            return (
                0,
                json.dumps({
                    "worktree": {"id": "wt-test"},
                    "launch": {"cmd": ["fake-copilot"], "work_dir": str(tmp_path), "env": {"DEMO": "1"}},
                }),
                "",
                None,
            )
        if "display-message" in parts:
            return 0, "1 2\n", "", None
        if "capture-pane" in parts:
            return 0, "fatal error launching copilot\n", "", None
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run)
    res = mod.check_launch_and_resume_probe(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        include_resume=True,
        resume_worktree="wt-test",
        deadline=time.monotonic() + 30.0,
    )
    assert res.status == "fail"
    assert "exited non-zero (rc=2)" in res.summary

    # Unobservable display-message failure must fail closed rather than passing.
    def fake_unobservable(argv: Any, **_kwargs: Any) -> tuple[int, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            return 0, json.dumps({"launch": {"cmd": ["fake-copilot"], "work_dir": str(tmp_path)}}), "", None
        if "display-message" in parts:
            return 1, "", "cant find pane", None
        return 0, "hello\n", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_unobservable)
    res_unobs = mod.check_launch_and_resume_probe(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        include_resume=True,
        resume_worktree="wt-test",
        deadline=time.monotonic() + 30.0,
    )
    assert res_unobs.status == "fail"
    assert "display-message failed" in res_unobs.summary

    # Verify the remote SSH bootstrap bundles both modules and runs standalone via python3 -.
    bootstrap = mod.build_remote_stream_bootstrap()
    rc_b, out_b, _err_b, err_msg_b = mod._probes.run_cmd(
        [sys.executable, "-", "--help"],
        stdin_text=bootstrap,
        timeout=15.0,
    )
    assert err_msg_b is None and rc_b == 0
    assert "--include-resume" in out_b


def test_readiness_strictness_census_failure_and_inactive_vault(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    # agent-mcp returning state=failed must FAIL (not warn); nonzero rc printing ready must also FAIL.
    _make_stub(bin_dir, "agent-mcp", "import json; print(json.dumps({'state': 'failed', 'detail': 'bad cfg'}))\n")
    _make_stub(bin_dir, "agent-worktrees", "import json; print(json.dumps({'state': 'ready'})); raise SystemExit(1)\n")
    monkeypatch.setattr(mod._probes, "_list_processes", lambda _env, **_kw: (None, "ps crashed"))
    res_svc = mod.check_services_and_convergence(
        env=_test_env(tmp_path, bin_dir),
        drift_grace_seconds=900.0,
        deadline=time.monotonic() + 30.0,
    )
    assert res_svc.status == "fail"
    assert "agent-mcp=failed" in res_svc.summary
    assert "agent-worktrees=error" in res_svc.summary
    assert "process census unavailable: ps crashed" in res_svc.summary

    # Explicitly inactive vault (configuration-empty) with failing ping skips cleanly.
    _make_stub(
        bin_dir,
        "agent-vault",
        """import json, sys
if "installer-readiness" in sys.argv[1:]:
    print(json.dumps({"state": "configuration-empty"}))
else:
    raise SystemExit(1)
""",
    )
    res_v = mod.check_vault_continuity(
        env=_test_env(tmp_path, bin_dir),
        deadline=time.monotonic() + 30.0,
    )
    assert res_v.status == "skip"
    assert "configuration-empty" in res_v.summary


