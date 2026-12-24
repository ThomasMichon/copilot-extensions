"""Cross-platform unit tests for standalone tools/runtime_smoke_test.py."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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
        (".worktree-manager", "0.14.2-dev1", 3600.0),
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
        (108, f"bash {user_home}/.worktree-manager/versions/0.12.3-dev1/payload/bin/launch-session.sh --project demo"),
        (109, f"pwsh.exe -NoProfile -NoLogo -File {user_home}/.worktree-manager/versions/0.12.3-dev1/payload/bin/launch-session.ps1 -Project demo"),
        (110, f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File {user_home}/.worktree-manager/versions/0.12.3-dev1/payload/bin/pane-wrapper.ps1"),
        (111, f"pwsh.exe -NoProfile -NoLogo -File {user_home}/.worktree-manager/versions/0.12.3-dev1/payload/bin/pane-launch.ps1"),
        # Live session-host driver bundles (.pyz) spawned by agent-bridge must stay exempt.
        (112, f"{user_home}/.agent-bridge/versions/0.19.0-dev1/bin/python -I -S {user_home}/.cache/agent-bridge/driver-bundles/session-host-a69e7f229cd088f3.pyz"),
        (113, f"{user_home}/.agent-bridge/versions/0.19.0-dev1/Scripts/python.exe -I -S 'C:\\Users\\demo\\AppData\\Local\\agent-bridge\\driver-bundles\\session-host-09c2deb0668d5f7c.pyz'"),
        # Non-session-host .pyz under agent-bridge MUST still be flagged as stale!
        (114, f"{user_home}/.agent-bridge/versions/0.19.0-dev1/bin/python -I -S {user_home}/.cache/agent-bridge/driver-bundles/other-tool-1234abcd.pyz"),
        # Shared-host process belonging to a DIFFERENT home directory -> MUST be ignored!
        (107, f"{other_home}/.agent-bridge/versions/0.18.0-dev1/bin/python -m agent_bridge.server"),
    ]
    stale, exempted = mod.detect_version_drift(
        home=user_home, processes=processes, grace_seconds=900.0, now_epoch=now,
    )
    assert [p["pid"] for p in stale] == [101, 114]
    assert {p["pid"] for p in exempted} == {104, 105, 106, 108, 109, 110, 111, 112, 113}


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

    # Dual-field and constant-target manifests both expect <fp_root>/marketplace.
    const_mp = fp_root / "marketplace"
    const_mp.mkdir(parents=True)
    (fp_root / "promoted-footprint.json").write_text(
        json.dumps({
            "generation_dir": "generations/g1",
            "marketplace_dir": "generations/g1/marketplace",
            "persistent_marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    local_cfg.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(const_mp)}}}}),
        encoding="utf-8",
    )
    dual_info = mod.check_promoted_overlay(tmp_path, anchor, {})
    assert dual_info["active"] is True and dual_info["ok"] is True
    assert dual_info["marketplace_dir"] == str(const_mp.resolve())

    (fp_root / "promoted-footprint.json").write_text(
        json.dumps({"marketplace_dir": "marketplace"}),
        encoding="utf-8",
    )
    const_info = mod.check_promoted_overlay(tmp_path, anchor, {})
    assert const_info["active"] is True and const_info["ok"] is True
    assert const_info["marketplace_dir"] == str(const_mp.resolve())

    # Restore legacy manifest for the remaining negative assertions below.
    (fp_root / "promoted-footprint.json").write_text(
        json.dumps({"generation_dir": "generations/g1", "marketplace_dir": "generations/g1/marketplace"}),
        encoding="utf-8",
    )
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


def test_resume_probe_refuses_pending_seed_and_preserves_staged_intent(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "agent-worktrees", "")
    _make_stub(bin_dir, "copilot", "")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "")

    staged_seed = tmp_path / "staged-seed.json"
    staged_seed.write_text(json.dumps({"prompt": "real queued work"}), encoding="utf-8")
    mux_invoked: list[list[str]] = []

    def fake_run(argv: Any, **_kwargs: Any) -> tuple[int, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            return (
                0,
                json.dumps({
                    "worktree": {"id": "wt-staged"},
                    "launch": {
                        "cmd": [sys.executable, "-m", "agent_worktrees.launch_seed_exec", "--seed-file", str(staged_seed)],
                        "work_dir": str(tmp_path),
                        "seed_pending": True,
                        "seed_id": "seed-42",
                        "seed_kind": "resume",
                    },
                }),
                "",
                None,
            )
        mux_invoked.append(parts)
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run)
    res = mod.check_launch_and_resume_probe(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        include_resume=True,
        resume_worktree="wt-staged",
        deadline=time.monotonic() + 30.0,
    )
    assert res.status == "warn"
    assert res.details["refused_seed_pending"] is True
    assert res.details["seed_id"] == "seed-42"
    assert res.details["resume_probe_ran"] is False
    assert mux_invoked == []
    assert json.loads(staged_seed.read_text(encoding="utf-8")) == {"prompt": "real queued work"}


def _pid_is_alive(pid: int) -> bool:
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    import ctypes
    from ctypes import wintypes

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return False
    kernel32: Any = win_dll("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = int(kernel32.OpenProcess(0x1000, False, int(pid)) or 0)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _wait_pid_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_is_alive(pid)


def test_run_cmd_timeout_terminates_child_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    wrapper_code = (
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    rc, _out, _err, err_msg = mod.run_cmd([sys.executable, "-c", wrapper_code], timeout=0.8)
    assert rc is None
    assert err_msg is not None and "timed out" in err_msg
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(grandchild_pid), f"grandchild pid {grandchild_pid} survived run_cmd timeout"


def test_doctor_report_validation_catches_blocking_failures_and_malformed_json(tmp_path: Path) -> None:
    valid_doc: dict[str, Any] = {
        "prerequisites": [{"name": "git", "optional": False, "satisfied": True}],
        "core": {"installed": True, "state": "installed"},
        "plugin_alignment": {"source_kind": "local", "ok": True, "phantom": [], "published_prereq_gaps": []},
        "repo_registration": {"ok": True, "problems": [], "unknown": []},
    }
    assert mod.validate_doctor_report(valid_doc) == []

    # source_kind="none" is non-blocking per doctor_cli._alignment_blocking.
    none_align = dict(valid_doc, plugin_alignment={"source_kind": "none", "ok": False})
    assert mod.validate_doctor_report(none_align) == []

    # Blocking repo_registration, plugin_alignment, core, and malformed JSON must fail.
    bad_repo = dict(valid_doc, repo_registration={"ok": False, "problems": [{"repo": "broken-repo", "detail": "missing"}]})
    assert any("repo_registration failed: broken-repo" in m for m in mod.validate_doctor_report(bad_repo))

    bad_align = dict(valid_doc, plugin_alignment={"source_kind": "local", "ok": False, "phantom": ["ghost"]})
    assert any("plugin_alignment failed" in m for m in mod.validate_doctor_report(bad_align))

    bad_core = dict(valid_doc, core={"installed": False, "state": "absent"})
    assert any("core not installed" in m for m in mod.validate_doctor_report(bad_core))

    assert any("malformed JSON" in m for m in mod.validate_doctor_report(None))
    assert any("missing valid 'repo_registration'" in m for m in mod.validate_doctor_report({"prerequisites": []}))

    # End-to-end through check_aliases_and_contexts: rc=0 doctor with repo_registration.ok=false FAILS.
    bin_dir = tmp_path / "bin"
    _make_stub(
        bin_dir,
        "worktree-manager",
        f"""import json, sys
if "doctor" in sys.argv[1:]:
    print(json.dumps({bad_repo!r}))
else:
    print("worktree-manager 1.0.0")
""",
    )
    res = mod.check_aliases_and_contexts(
        env=_test_env(tmp_path, bin_dir),
        project=None,
        commands=["worktree-manager"],
        worktree_cwd=None,
        deadline=time.monotonic() + 20.0,
    )
    assert res.status == "fail"
    assert "repo_registration failed: broken-repo" in res.summary


def test_windows_mux_inspection_uses_passive_ipc_and_never_invokes_psmux_cli(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    import socket
    import threading

    received_payloads: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    key = "A1b2C3d4E5f6G7h8I9j0"

    def serve_once() -> None:
        conn, _addr = srv.accept()
        with conn:
            data = conn.recv(4096)
            received_payloads.append(data)
            conn.sendall(b"OK\nwt-demo-9999\n")

    t = threading.Thread(target=serve_once, daemon=True)
    t.start()
    try:
        data_dir = tmp_path / ".psmux"
        data_dir.mkdir()
        (data_dir / "wt-demo-9999.port").write_text(str(port), encoding="ascii")
        (data_dir / "wt-demo-9999.key").write_text(key, encoding="ascii")
        env = _test_env(tmp_path, tmp_path / "empty-bin")
        env["PSMUX_DATA_DIR"] = str(data_dir)

        # Even if os.name == "nt", list_local_wt_mux_sessions MUST NOT call run_cmd / psmux CLI.
        def fail_if_cli_called(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("psmux CLI must never be executed for passive inspection")

        monkeypatch.setattr(mod._proc, "run_cmd", fail_if_cli_called)
        monkeypatch.setattr(mod._proc, "_is_windows", lambda: True)
        sessions, err = mod.list_local_wt_mux_sessions(env, deadline=time.monotonic() + 10.0)
        t.join(timeout=3.0)
        assert err is None
        assert sessions == ["wt-demo-9999"]
        # Confirm constructed IPC auth prefix was not silently masked to asterisks.
        assert received_payloads and received_payloads[0].startswith((b"AU" + b"TH " + key.encode("ascii") + b"\n"))
    finally:
        srv.close()

    # Malformed registration reports passive observation unavailable rather than silent zero.
    bad_dir = tmp_path / ".psmux-bad"
    bad_dir.mkdir()
    (bad_dir / "wt-bad.port").write_text("not-a-port", encoding="ascii")
    (bad_dir / "wt-bad.key").write_text(key, encoding="ascii")
    bad_env = _test_env(tmp_path, tmp_path / "empty-bin")
    bad_env["PSMUX_DATA_DIR"] = str(bad_dir)
    sessions_bad, err_bad = mod.list_local_wt_mux_sessions(bad_env, deadline=time.monotonic() + 10.0)
    assert sessions_bad is None
    assert err_bad is not None and "unavailable" in err_bad


def test_disposable_mux_cleanup_failure_fails_picker_and_resume_probes(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "worktree-manager", "")
    _make_stub(bin_dir, "agent-worktrees", "")
    _make_stub(bin_dir, "copilot", "")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "")

    def fake_run_cleanup_fails(argv: Any, **_kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            return 0, json.dumps({"launch": {"cmd": ["copilot", "--version"], "work_dir": str(tmp_path)}}), "", None
        if "kill-session" in parts:
            return None, "", "", "timed out after 5.0s"
        if "display-message" in parts:
            return 0, "0\n", "", None
        if "capture-pane" in parts:
            return 0, "Worktrees\nrow1\nrow2\nrow3\n", "", None
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run_cleanup_fails)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    (tmp_path / "src" / "demo").mkdir(parents=True)
    env = _test_env(tmp_path, bin_dir)

    picker_res = mod.check_picker_tui_probe(env=env, project="demo", deadline=time.monotonic() + 30.0)
    assert picker_res.status == "fail"
    assert picker_res.details["cleanup_ok"] is False
    assert picker_res.details["cleanup_socket"] in picker_res.summary
    assert picker_res.details["cleanup_session"] in picker_res.summary

    resume_res = mod.check_launch_and_resume_probe(
        env=env,
        project="demo",
        include_resume=True,
        resume_worktree=None,
        deadline=time.monotonic() + 30.0,
    )
    assert resume_res.status == "fail"
    assert resume_res.details["cleanup_ok"] is False
    assert resume_res.details["cleanup_socket"] in resume_res.summary
    assert resume_res.details["cleanup_session"] in resume_res.summary


def test_subset_installation_skips_absent_peers_and_fails_missing_expected_alias(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    # Subset install: ONLY agent-worktrees and agent-mcp installed (no vault/dispatch/bridge/wm).
    for app in ("agent-worktrees", "agent-mcp"):
        marker = tmp_path / f".{app}" / "current-version"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1.0.0\n", encoding="utf-8")

    _make_stub(
        bin_dir,
        "agent-worktrees",
        """import json, sys
args = sys.argv[1:]
if "--version" in args:
    print("agent-worktrees 1.0.0")
elif "installer-readiness" in args:
    print(json.dumps({"state": "ready"}))
elif "handoffs-check" in args:
    print(json.dumps({"checked": 0, "found": 0, "findings": []}))
elif "resolve" in args:
    print(json.dumps({"launch": {"cmd": ["copilot"]}}))
""",
    )
    _make_stub(
        bin_dir,
        "agent-mcp",
        """import json, sys
if "--version" in sys.argv[1:]:
    print("agent-mcp 1.0.0")
else:
    print(json.dumps({"state": "ready"}))
""",
    )
    # Build an isolated PATH without host suite commands so only our subset stubs exist.
    env = _test_env(tmp_path, bin_dir)
    env["PATH"] = str(bin_dir)
    monkeypatch.setattr(mod._probes, "_list_processes", lambda _env, **_kw: ([], None))

    args = mod.build_parser().parse_args(["--json"])
    rc, payload = mod.run_smoke_test(args, env=env)
    assert rc == 0, payload
    by_name = {c["name"]: c for c in payload["checks"]}
    assert by_name["aliases_and_contexts"]["status"] == "pass"
    assert by_name["vault_continuity"]["status"] == "skip"
    assert by_name["bridge_and_live_sessions"]["status"] == "skip"
    assert by_name["picker_tui_probe"]["status"] == "skip"

    # Now add installed-footprint metadata for agent-vault WITHOUT its binstub on PATH -> MUST FAIL!
    vault_marker = tmp_path / ".agent-vault" / "current-version"
    vault_marker.parent.mkdir(parents=True, exist_ok=True)
    vault_marker.write_text("1.0.0\n", encoding="utf-8")
    rc_missing, payload_missing = mod.run_smoke_test(args, env=env)
    assert rc_missing == 1
    by_name_missing = {c["name"]: c for c in payload_missing["checks"]}
    assert "agent-vault" in by_name_missing["aliases_and_contexts"]["details"]["missing"]
    assert by_name_missing["vault_continuity"]["status"] == "fail"


def test_new_footprint_ssh_payload_is_not_an_installed_runtime(tmp_path: Path) -> None:
    ssh_payload = tmp_path / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-ssh"
    ssh_payload.mkdir(parents=True)
    suite_root = tmp_path / ".copilot-extensions"
    suite_root.mkdir()
    selector = suite_root / "install-footprint"
    env = _test_env(tmp_path, tmp_path / "bin")
    env["PATH"] = str(tmp_path / "bin")
    discover = mod.discover_expected_suite_commands

    assert "agent-ssh" in discover(tmp_path, env)
    selector.write_bytes(b"new\r\n")
    assert "agent-ssh" not in discover(tmp_path, env)

    for root in (tmp_path / ".agent-ssh", suite_root / "apps" / "agent-ssh"):
        root.mkdir(parents=True)
        marker = root / "current-version"
        marker.write_text("1.0.0\n", encoding="utf-8")
        observed = mod.check_aliases_and_contexts(
            env=env,
            project=None,
            commands=discover(tmp_path, env),
            worktree_cwd=None,
            deadline=time.monotonic() + 10,
        )
        assert observed.status == "fail"
        assert observed.details["missing"] == ["agent-ssh"]
        marker.unlink()


@pytest.mark.parametrize(
    ("is_parent", "mode", "attributes", "tag"),
    [
        (False, stat.S_IFLNK, 0, 0),
        (False, stat.S_IFREG, 0x400, 0),
        (False, stat.S_IFREG, 0, 0xA000000C),
        (True, stat.S_IFDIR, 0x400, 0),
    ],
)
def test_linked_footprint_selector_preserves_legacy_ssh_discovery(
    tmp_path: Path, monkeypatch: Any, is_parent: bool, mode: int, attributes: int, tag: int,
) -> None:
    ssh_payload = tmp_path / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-ssh"
    ssh_payload.mkdir(parents=True)
    suite_root = tmp_path / ".copilot-extensions"
    suite_root.mkdir()
    selector = suite_root / "install-footprint"
    selector.write_bytes(b"new")
    env = _test_env(tmp_path, tmp_path / "bin")
    env["PATH"] = str(tmp_path / "bin")
    original_lstat = Path.lstat
    linked_path = suite_root if is_parent else selector

    def lstat(candidate: Path) -> os.stat_result | SimpleNamespace:
        if candidate == linked_path:
            return SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_reparse_tag=tag)
        return original_lstat(candidate)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert "agent-ssh" in mod.discover_expected_suite_commands(tmp_path, env)


def test_missing_project_alias_is_detected_unless_knowledge_only(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    anchor = tmp_path / "src" / "demo-app"
    (anchor / ".agent-worktrees").mkdir(parents=True)
    (anchor / ".agent-worktrees" / "config.yaml").write_text("repo_name: demo-app\n", encoding="utf-8")
    reg = tmp_path / ".agent-worktrees" / "projects.yaml"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("projects:\n  demo-app:\n    config_dir: ~/.demo-app\n", encoding="utf-8")

    _make_stub(
        bin_dir,
        "agent-worktrees",
        f"""import json, sys
args = sys.argv[1:]
if "--version" in args:
    print("agent-worktrees 1.0.0")
elif "repos" in args:
    print({str(anchor)!r})
elif "installer-readiness" in args:
    print(json.dumps({{"state": "ready"}}))
elif "handoffs-check" in args:
    print(json.dumps({{"checked": 0, "found": 0, "findings": []}}))
elif "resolve" in args:
    print(json.dumps({{"launch": {{"cmd": ["copilot"]}}}}))
""",
    )
    env = _test_env(tmp_path, bin_dir)
    env["PATH"] = str(bin_dir)
    monkeypatch.setattr(mod._probes, "_list_processes", lambda _env, **_kw: ([], None))

    # Normal adopted project whose binstub is missing MUST fail aliases_and_contexts.
    args = mod.build_parser().parse_args(["--json", "--project", "demo-app"])
    rc_bad, payload_bad = mod.run_smoke_test(args, env=env)
    assert rc_bad == 1
    by_name_bad = {c["name"]: c for c in payload_bad["checks"]}
    assert "demo-app" in by_name_bad["aliases_and_contexts"]["details"]["missing"]

    # Knowledge-only companion repo explicitly declares knowledge_only: true -> binstub NOT required.
    (anchor / ".agent-worktrees" / "config.yaml").write_text(
        "repo_name: demo-app\nknowledge_only: true\n", encoding="utf-8",
    )
    rc_ko, payload_ko = mod.run_smoke_test(args, env=env)
    assert rc_ko == 0, payload_ko
    by_name_ko = {c["name"]: c for c in payload_ko["checks"]}
    assert by_name_ko["aliases_and_contexts"]["status"] == "pass"
    assert by_name_ko["aliases_and_contexts"]["details"]["knowledge_only_project"] is True


def test_run_cmd_exited_wrapper_live_child_cleaned_up(tmp_path: Path) -> None:
    pid_file = tmp_path / "orphan-child.pid"
    wrapper_code = (
        "import os, pathlib, subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "os._exit(0)\n"
    )
    t0 = time.monotonic()
    rc, _out, _err, err_msg = mod.run_cmd([sys.executable, "-c", wrapper_code], timeout=0.8)
    elapsed = time.monotonic() - t0
    assert rc is None
    assert err_msg is not None and "timed out" in err_msg
    assert elapsed < 6.0
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(child_pid), f"orphaned child pid {child_pid} survived after wrapper exit"


def test_home_dir_prefers_userprofile_on_windows_and_home_on_posix(monkeypatch: Any) -> None:
    mixed_env = {"HOME": "/git-bash/home", "USERPROFILE": "/windows/profile"}
    monkeypatch.setattr(mod._proc, "_is_windows", lambda: True)
    assert mod.home_dir(mixed_env) == Path("/windows/profile")
    monkeypatch.setattr(mod._proc, "_is_windows", lambda: False)
    assert mod.home_dir(mixed_env) == Path("/git-bash/home")


def test_partial_windows_mux_observation_preserves_sessions_and_warns_or_fails(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    import socket
    import threading

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    key = "A1b2C3d4E5f6G7h8I9j0"

    def serve_once() -> None:
        conn, _addr = srv.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"OK\nwt-partial-1\n")

    t = threading.Thread(target=serve_once, daemon=True)
    t.start()
    try:
        data_dir = tmp_path / ".psmux"
        data_dir.mkdir()
        (data_dir / "wt-partial-1.port").write_text(str(port), encoding="ascii")
        (data_dir / "wt-partial-1.key").write_text(key, encoding="ascii")
        (data_dir / "wt-partial-bad.port").write_text("bad-port", encoding="ascii")
        (data_dir / "wt-partial-bad.key").write_text(key, encoding="ascii")

        env = _test_env(tmp_path, tmp_path / "empty-bin")
        env["PSMUX_DATA_DIR"] = str(data_dir)
        monkeypatch.setattr(mod._proc, "_is_windows", lambda: True)
        sessions, err = mod.list_local_wt_mux_sessions(env, deadline=time.monotonic() + 10.0)
        t.join(timeout=3.0)
        assert sessions == ["wt-partial-1"]
        assert err is not None and "incomplete/unavailable" in err
    finally:
        srv.close()

    bin_dir = tmp_path / "bin"
    _make_stub(
        bin_dir,
        "agent-bridge",
        """import json, sys
if "status" in sys.argv[1:]:
    print(json.dumps({"status": "ok", "version": "0.20.4", "ready": True, "topology_ready": True, "credential_relay_ready": True}))
else:
    print(json.dumps({"version": 1, "complete": True, "bridges": [{"worktree_id": "wt-partial-1", "live": True}]}))
""",
    )
    monkeypatch.setattr(
        mod._probes,
        "list_local_wt_mux_sessions",
        lambda _env, **_kw: (["wt-partial-1"], "passive Windows PSMux observation incomplete/unavailable (1 error(s): bad port)"),
    )
    res_warn = mod.check_bridge_and_live_sessions(env=_test_env(tmp_path, bin_dir), deadline=time.monotonic() + 20.0)
    assert res_warn.status == "warn"
    assert "incomplete/unavailable" in res_warn.summary

    # With 0 live bridges, confirmed partial wt-* session MUST still trigger fail.
    _make_stub(
        bin_dir,
        "agent-bridge",
        """import json, sys
if "status" in sys.argv[1:]:
    print(json.dumps({"status": "ok", "version": "0.20.4", "ready": True, "topology_ready": True, "credential_relay_ready": True}))
else:
    print(json.dumps({"version": 1, "complete": True, "bridges": []}))
""",
    )
    res_fail = mod.check_bridge_and_live_sessions(env=_test_env(tmp_path, bin_dir), deadline=time.monotonic() + 20.0)
    assert res_fail.status == "fail"
    assert "empty despite 1 active local wt-* mux" in res_fail.summary


def test_seed_free_admission_only_resume_wrapper_runs_live_probe(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "agent-worktrees", "")
    _make_stub(bin_dir, "copilot", "")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "")

    launched_cmds: list[list[str]] = []

    def fake_run(argv: Any, **_kwargs: Any) -> tuple[int, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            return (
                0,
                json.dumps({
                    "worktree": {"id": "wt-clean"},
                    "launch": {
                        "cmd": [
                            sys.executable, "-m", "agent_worktrees.launch_seed_exec",
                            "--record", str(tmp_path / "wt-clean.yaml"),
                            "--admission-only", "--", "copilot", "--resume", "sess-1",
                        ],
                        "work_dir": str(tmp_path),
                        "seed_pending": False,
                        "seed_id": None,
                        "seed_kind": None,
                    },
                }),
                "",
                None,
            )
        if "new-window" in parts:
            launched_cmds.append(parts)
        if "display-message" in parts:
            return 0, "0\n", "", None
        if "capture-pane" in parts:
            return 0, "Copilot CLI ready\n", "", None
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    res = mod.check_launch_and_resume_probe(
        env=_test_env(tmp_path, bin_dir),
        project="demo-project",
        include_resume=True,
        resume_worktree="wt-clean",
        deadline=time.monotonic() + 30.0,
    )
    assert res.status == "pass", res
    assert res.details["resume_probe_ran"] is True
    assert res.details["cleanup_ok"] is True
    assert launched_cmds and "--admission-only" in launched_cmds[0]


def test_shared_probe_job_retains_cold_start_child_across_calls_until_cleanup(tmp_path: Path) -> None:
    pid_file = tmp_path / "cold-server.pid"
    spawn_code = (
        "import pathlib, subprocess, sys\n"
        "p = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
    )
    probe_job = mod._proc._WindowsProbeJob()
    server_pid: int | None = None
    try:
        rc1, _o1, _e1, err1 = mod.run_cmd([sys.executable, "-c", spawn_code], timeout=5.0, win_job=probe_job)
        assert err1 is None and rc1 == 0
        server_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Cold-started child must survive across the spawning CLI exit and follow-up CLI call.
        assert _pid_is_alive(server_pid)
        rc2, out2, _e2, err2 = mod.run_cmd(
            [sys.executable, "-c", "print('followup-ok')"], timeout=5.0, win_job=probe_job,
        )
        assert err2 is None and rc2 == 0 and "followup-ok" in out2
        assert _pid_is_alive(server_pid)
    finally:
        probe_job.close()
        if server_pid is not None and sys.platform != "win32":
            try:
                os.kill(server_pid, 9)
            except ProcessLookupError:
                pass
    if server_pid is not None:
        assert _wait_pid_dead(server_pid), f"cold-started server pid {server_pid} survived probe teardown"


def test_uncertain_new_session_timeout_still_runs_scoped_cleanup(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "worktree-manager", "")
    _make_stub(bin_dir, "agent-worktrees", "")
    _make_stub(bin_dir, "copilot", "")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "")
    (tmp_path / "src" / "demo").mkdir(parents=True)

    kill_calls: list[list[str]] = []

    def fake_run(argv: Any, **_kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "resolve" in parts:
            return 0, json.dumps({"launch": {"cmd": ["copilot", "--version"], "work_dir": str(tmp_path)}}), "", None
        if "new-session" in parts:
            return None, "", "", "timed out after 10.0s"
        if "kill-session" in parts:
            kill_calls.append(parts)
            return 0, "", "", None
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run)
    env = _test_env(tmp_path, bin_dir)

    p_res = mod.check_picker_tui_probe(env=env, project="demo", deadline=time.monotonic() + 30.0)
    assert p_res.status == "fail"
    assert p_res.details["cleanup_ok"] is True

    r_res = mod.check_launch_and_resume_probe(
        env=env, project="demo", include_resume=True, resume_worktree=None, deadline=time.monotonic() + 30.0,
    )
    assert r_res.status == "fail"
    assert r_res.details["cleanup_ok"] is True
    assert len(kill_calls) == 2
    assert all("-L" in call and "kill-session" in call for call in kill_calls)


def test_systemd_idle_exited_and_zdd_ready_units_classified_accurately(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "agent-dispatch", "import json; print(json.dumps({'state': 'ready'}))\n")
    _make_stub(bin_dir, "systemctl", "")
    env = _test_env(tmp_path, bin_dir)
    env["PATH"] = str(bin_dir)

    real_run = mod._probes.run_cmd
    prop_orders = [
        "Result=success\nExecMainStatus=0\n",
        "ExecMainStatus=0\nResult=success\n",
    ]
    for show_output in prop_orders:
        def fake_run(
            argv: Any,
            *,
            _show_output: str = show_output,
            **kwargs: Any,
        ) -> tuple[int | None, str, str, str | None]:
            parts = [str(p) for p in argv]
            if parts[0] == "systemctl":
                if "list-unit-files" in parts:
                    return 0, "agent-codespaces-owner.service enabled\nagent-dispatch.service enabled\n", "", None
                if "is-active" in parts:
                    unit = parts[-1]
                    if unit == "agent-codespaces-owner.service":
                        return 3, "inactive\n", "", None
                    if unit == "agent-dispatch.service":
                        return 3, "failed\n", "", None
                if "show" in parts:
                    unit = parts[-1]
                    if unit == "agent-codespaces-owner.service":
                        return 0, _show_output, "", None
                    return 0, "Result=exit-code\nExecMainStatus=2\n", "", None
            res: tuple[int | None, str, str, str | None] = real_run(argv, **kwargs)
            return res

        monkeypatch.setattr(mod._probes, "run_cmd", fake_run)
        monkeypatch.setattr(mod._probes, "_list_processes", lambda _env, **_kw: ([], None))
        monkeypatch.setattr(mod._probes, "_is_windows", lambda: False)

        res = mod.check_services_and_convergence(
            env=env,
            drift_grace_seconds=900.0,
            deadline=time.monotonic() + 30.0,
            expected_commands=["agent-dispatch"],
        )
        assert res.status == "warn", res
        assert res.details["idle_exited_units"] == ["agent-codespaces-owner.service"]
        assert res.details["zdd_superseded_units"] == ["agent-dispatch.service(failed)"]
        assert res.details["inactive_enabled_units"] == []

    # A cleanly stopped non-on-demand service (e.g. agent-dispatch-supervisor.service) MUST fail!
    def fake_stopped_supervisor(argv: Any, **kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if parts[0] == "systemctl":
            if "list-unit-files" in parts:
                return 0, "agent-dispatch-supervisor.service enabled\n", "", None
            if "is-active" in parts:
                return 3, "inactive\n", "", None
            if "show" in parts:
                return 0, "Result=success\nExecMainStatus=0\n", "", None
        res: tuple[int | None, str, str, str | None] = real_run(argv, **kwargs)
        return res

    monkeypatch.setattr(mod._probes, "run_cmd", fake_stopped_supervisor)
    res_sup = mod.check_services_and_convergence(
        env=env,
        drift_grace_seconds=900.0,
        deadline=time.monotonic() + 30.0,
        expected_commands=["agent-dispatch"],
    )
    assert res_sup.status == "fail"
    assert res_sup.details["inactive_enabled_units"] == ["agent-dispatch-supervisor.service(inactive)"]
    assert res_sup.details["idle_exited_units"] == []

    # A timed-out is-active probe MUST fail closed even when readiness reported ready.
    def fake_timeout_probe(argv: Any, **kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if parts[0] == "systemctl":
            if "list-unit-files" in parts:
                return 0, "agent-dispatch.service enabled\n", "", None
            if "is-active" in parts:
                return None, "", "", "timed out after 5.0s"
        res: tuple[int | None, str, str, str | None] = real_run(argv, **kwargs)
        return res

    monkeypatch.setattr(mod._probes, "run_cmd", fake_timeout_probe)
    res_to = mod.check_services_and_convergence(
        env=env,
        drift_grace_seconds=900.0,
        deadline=time.monotonic() + 30.0,
        expected_commands=["agent-dispatch"],
    )
    assert res_to.status == "fail"
    assert res_to.details["zdd_superseded_units"] == []
    assert res_to.details["inactive_enabled_units"] == ["agent-dispatch.service(timed out after 5.0s)"]

    # Remote shared coordinator ready MUST NOT mask a failed local agent-dispatch.service!
    _make_stub(
        bin_dir,
        "agent-dispatch",
        """import json, sys
if "--local" in sys.argv[1:]:
    print(json.dumps({"state": "not-ready", "detail": "local coordinator down"}))
    raise SystemExit(1)
print(json.dumps({"state": "ready", "detail": "remote shared coordinator healthy"}))
""",
    )

    def fake_failed_local_dispatch(argv: Any, **kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if parts[0] == "systemctl":
            if "list-unit-files" in parts:
                return 0, "agent-dispatch.service enabled\n", "", None
            if "is-active" in parts:
                return 3, "failed\n", "", None
        res: tuple[int | None, str, str, str | None] = real_run(argv, **kwargs)
        return res

    monkeypatch.setattr(mod._probes, "run_cmd", fake_failed_local_dispatch)
    res_remote = mod.check_services_and_convergence(
        env=env,
        drift_grace_seconds=900.0,
        deadline=time.monotonic() + 30.0,
        expected_commands=["agent-dispatch"],
    )
    assert res_remote.status == "fail"
    assert res_remote.details["zdd_superseded_units"] == []
    assert res_remote.details["inactive_enabled_units"] == ["agent-dispatch.service(failed)"]


def test_picker_tui_probe_strips_agent_session_id_from_probe_env(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "worktree-manager", "pass\n")
    _make_stub(bin_dir, "psmux" if os.name == "nt" else "tmux", "pass\n")

    seen_envs: list[dict[str, str]] = []

    def fake_run(argv: Any, **kwargs: Any) -> tuple[int | None, str, str, str | None]:
        call_env = kwargs.get("env")
        if isinstance(call_env, dict):
            seen_envs.append(dict(call_env))
        parts = [str(p) for p in argv]
        if "capture-pane" in parts:
            return 0, "Worktree Picker\nActive\nIdle\nDone\n", "", None
        if "display-message" in parts or "list-panes" in parts:
            return 0, "0 0\n", "", None
        return 0, "", "", None

    monkeypatch.setattr(mod, "run_cmd", fake_run)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    env = _test_env(tmp_path, bin_dir)
    env["COPILOT_AGENT_SESSION_ID"] = "agent-session-abc123"

    res = mod.check_picker_tui_probe(env=env, project="demo", deadline=time.monotonic() + 30.0)
    assert res.status == "pass", res.summary
    assert seen_envs
    assert all("COPILOT_AGENT_SESSION_ID" not in e for e in seen_envs)


def test_bridge_and_live_sessions_gives_cold_list_45s_cap_bounded_by_deadline(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "agent-bridge", "pass\n")
    env = _test_env(tmp_path, bin_dir)
    env["PATH"] = str(bin_dir)

    list_timeouts: list[float] = []

    def fake_run(argv: Any, **kwargs: Any) -> tuple[int | None, str, str, str | None]:
        parts = [str(p) for p in argv]
        if "status" in parts:
            return 0, json.dumps({"status": "ok", "ready": True}), "", None
        if "list" in parts and "--all-projects" in parts:
            list_timeouts.append(float(kwargs["timeout"]))
            return 0, json.dumps({"version": 1, "bridges": []}), "", None
        return 0, "", "", None

    monkeypatch.setattr(mod._probes, "run_cmd", fake_run)
    monkeypatch.setattr(mod._probes, "resolve_anchor", lambda *_a, **_kw: tmp_path)
    monkeypatch.setattr(mod._probes, "list_local_wt_mux_sessions", lambda *_a, **_kw: ([], None))

    res_long = mod.check_bridge_and_live_sessions(
        env=env, project="demo", deadline=time.monotonic() + 120.0, expected_commands=["agent-bridge"],
    )
    assert res_long.status == "pass", res_long.summary
    assert len(list_timeouts) == 1 and 44.0 <= list_timeouts[0] <= 45.0

    # Still strictly bounded by a shorter overall remaining deadline.
    res_short = mod.check_bridge_and_live_sessions(
        env=env, project="demo", deadline=time.monotonic() + 12.0, expected_commands=["agent-bridge"],
    )
    assert res_short.status == "pass", res_short.summary
    assert len(list_timeouts) == 2 and list_timeouts[1] <= 12.0








