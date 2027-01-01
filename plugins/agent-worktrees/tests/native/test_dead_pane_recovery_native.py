"""Opt-in native Windows PSMux atomic dead-pane retirement regression (kept out of unit CI)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from agent_procutil import no_window_kwargs
from agent_remote_driver.mux_observation import observe_psmux
from agent_remote_driver.mux_observation_types import Observation
from agent_worktrees import dead_pane_recovery as dpr

pytestmark = [
    pytest.mark.timeout(90),
    pytest.mark.skipif(
        os.name != "nt" or os.environ.get("COPILOT_DRIVER_HEADED_MUX_E2E") != "1",
        reason="Explicitly select the isolated native Windows PSMux lane",
    ),
]


def test_native_psmux_atomic_dead_pane_retire_preserves_live_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove real PSMux 3.4 atomic if-shell retires a retained dead pane without touching a live sibling."""
    if TYPE_CHECKING:
        from tools.plugin_test_command_safety import private_mux_args
    else:
        from plugin_test_command_safety import private_mux_args

    binary = os.environ.get("PSMUX_TEST_BIN") or shutil.which("psmux.exe")
    assert binary and Path(binary).is_file(), "Set PSMUX_TEST_BIN or put psmux.exe on PATH"

    mux_data = tmp_path / "psmux-data"
    mux_data.mkdir(parents=True, exist_ok=True)
    namespace_args = private_mux_args(tmp_path)
    assert len(namespace_args) == 2 and namespace_args[0] == "-L"
    ns = namespace_args[1]

    monkeypatch.setenv("PSMUX_DATA_DIR", str(mux_data))
    monkeypatch.setenv("PSMUX_NO_WARM", "1")
    monkeypatch.setenv("PSMUX_CONFIG_FILE", os.devnull)

    dead_id = "same-" + uuid4().hex[:8]
    live_id = "live-" + uuid4().hex[:8]
    dead_sess = f"wt-{dead_id}"
    live_sess = f"wt-{live_id}"
    other_ns_args = private_mux_args(tmp_path)
    other_ns = other_ns_args[1]

    def _run_psmux_ns(ns_args: list[str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [binary, *ns_args, *args],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
            stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )

    def _run_psmux(*args: str) -> subprocess.CompletedProcess[str]:
        return _run_psmux_ns(namespace_args, *args)

    def _scoped_inventory_for(target_ns: str, ns_args: list[str]) -> dict[str, tuple[str, int]]:
        entries: dict[str, tuple[str, int]] = {}
        prefix = f"{target_ns}__"
        for port_file in mux_data.glob(f"{prefix}*.port"):
            base = port_file.stem
            sess_name = base[len(prefix):]
            if _run_psmux_ns(ns_args, "has-session", "-t", sess_name).returncode == 0:
                entries[base] = (sess_name, 0)
        return entries

    def _observe_private(session_name: str) -> Observation:
        return observe_psmux(
            session_name, timeout=2.0, data_dir=mux_data, namespace=ns,
            _inventory=lambda: _scoped_inventory_for(ns, namespace_args),
        )

    def _observe_other(session_name: str) -> Observation:
        return observe_psmux(
            session_name, timeout=2.0, data_dir=mux_data, namespace=other_ns,
            _inventory=lambda: _scoped_inventory_for(other_ns, other_ns_args),
        )

    live_script = tmp_path / "live_child.py"
    live_script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    dead_script = tmp_path / "dead_child.py"
    dead_script.write_text("import time\ntime.sleep(1.5)\nraise SystemExit(1)\n", encoding="utf-8")

    owned_endpoints: list[tuple[str, str, int, str, str]] = []

    def _record_owned(target_ns: str, sess: str) -> None:
        base = f"{target_ns}__{sess}"
        port = int((mux_data / f"{base}.port").read_text(encoding="ascii").strip())
        key = (mux_data / f"{base}.key").read_text(encoding="utf-8").strip()
        ident = dpr._tcp_exchange(
            port, key, "display-message -p '#{session_name}\t#{session_id}:#{session_created}'", timeout=2.0,
        )
        assert ident is not None and ident.strip().startswith(f"{sess}\t"), f"failed to verify fixture server {sess}: {ident!r}"
        incarnation = ident.strip().split("\t", 1)[1]
        owned_endpoints.append((target_ns, sess, port, key, incarnation))

    try:
        # 1. Start a live sibling in ns (with remain-on-exit on) AND a live SAME-NAME session in other_ns!
        live_proc = _run_psmux(
            "new-session", "-d", "-s", live_sess, "-P", "-F", "#{pane_id}",
            sys.executable, str(live_script),
        )
        assert live_proc.returncode == 0, live_proc.stdout + live_proc.stderr
        _record_owned(ns, live_sess)
        assert _run_psmux("set-option", "-t", live_sess, "remain-on-exit", "on").returncode == 0
        same_name_other = _run_psmux_ns(
            other_ns_args,
            "new-session", "-d", "-s", dead_sess, "-P", "-F", "#{pane_id}",
            sys.executable, str(live_script),
        )
        assert same_name_other.returncode == 0, same_name_other.stdout + same_name_other.stderr
        _record_owned(other_ns, dead_sess)

        # 2. Start dead_sess (single dead pane) AND a 2-pane session (1 dead, 1 live) + a renamed-after-probe dead session!
        dead_proc = _run_psmux(
            "new-session", "-d", "-s", dead_sess, "-P", "-F", "#{pane_id}",
            sys.executable, str(dead_script),
        )
        assert dead_proc.returncode == 0, dead_proc.stdout + dead_proc.stderr
        _record_owned(ns, dead_sess)
        assert _run_psmux("set-option", "-t", dead_sess, "remain-on-exit", "on").returncode == 0

        two_sess = f"wt-two-{uuid4().hex[:6]}"
        assert _run_psmux("new-session", "-d", "-s", two_sess, sys.executable, str(dead_script)).returncode == 0
        _record_owned(ns, two_sess)
        assert _run_psmux("set-option", "-t", two_sess, "remain-on-exit", "on").returncode == 0
        assert _run_psmux("split-window", "-t", two_sess, sys.executable, str(live_script)).returncode == 0

        rename_sess = f"wt-ren-{uuid4().hex[:6]}"
        assert _run_psmux("new-session", "-d", "-s", rename_sess, sys.executable, str(dead_script)).returncode == 0
        _record_owned(ns, rename_sess)
        assert _run_psmux("set-option", "-t", rename_sess, "remain-on-exit", "on").returncode == 0

        # Wait until native observation confirms dead_sess is single-pane all-dead.
        deadline = time.monotonic() + 15
        dead_occ = dpr.PaneOccupancy(status="unknown")
        while time.monotonic() < deadline:
            dead_occ = dpr.inspect_windows_psmux_occupancy(dead_id, observe_mux=_observe_private)
            if dead_occ.status == "all-dead" and len(dead_occ.pane_ids) == 1:
                break
            time.sleep(0.15)
        assert dead_occ.status == "all-dead" and len(dead_occ.pane_ids) == 1, f"Expected single-pane all-dead; got {dead_occ}"

        # Confirm live sibling AND same-name session in other_ns are live.
        live_occ = dpr.inspect_windows_psmux_occupancy(live_id, observe_mux=_observe_private)
        assert live_occ.status == "live", f"Expected live sibling; got {live_occ}"
        other_occ = dpr.inspect_windows_psmux_occupancy(dead_id, observe_mux=_observe_other)
        assert other_occ.status == "live", f"Expected live same-name session in other_ns; got {other_occ}"

        # Real server-side 6-invariant guard proofs:
        # (a) LIVE pane: refused, pane stays live, remain-on-exit unchanged!
        live_pane_id = live_occ.pane_ids[0]
        assert dpr._default_kill_pane(
            live_sess, live_pane_id, expected_incarnation=live_occ.incarnation, namespace=ns,
        ) is False
        live_after_direct = dpr.inspect_windows_psmux_occupancy(live_id, observe_mux=_observe_private)
        assert live_after_direct.status == "live" and live_after_direct.incarnation == live_occ.incarnation
        live_port, live_key = owned_endpoints[0][2], owned_endpoints[0][3]
        assert (dpr._tcp_exchange(live_port, live_key, "show-options -v remain-on-exit") or "").strip() == "on"
        assert (dpr._tcp_exchange(live_port, live_key, f"show-options -p -t {live_pane_id} -v remain-on-exit") or "").strip() != "off"

        # (b) 2-PANE session (%1 dead, %2 live): poll until 1 dead + 1 live, then verify server window_panes==1 refuses!
        two_deadline = time.monotonic() + 15
        two_obs = Observation("unknown")
        while time.monotonic() < two_deadline:
            two_obs = _observe_private(two_sess)
            if len(two_obs.panes) == 2 and any(p.dead for p in two_obs.panes) and any(not p.dead for p in two_obs.panes):
                break
            time.sleep(0.15)
        assert len(two_obs.panes) == 2 and any(p.dead for p in two_obs.panes), f"Expected 1 dead + 1 live; got {two_obs}"
        two_dead_pane = next(p.pane_id for p in two_obs.panes if p.dead)
        assert dpr._default_kill_pane(
            two_sess, two_dead_pane, expected_incarnation=two_obs.incarnation, namespace=ns,
        ) is False
        assert len(_observe_private(two_sess).panes) == 2

        # (c) RENAMED session AFTER identity probe & right BEFORE if-shell dispatch: server returns REFUSED!
        ren_deadline = time.monotonic() + 15
        ren_obs = Observation("unknown")
        while time.monotonic() < ren_deadline:
            ren_obs = _observe_private(rename_sess)
            if ren_obs.status == "present" and len(ren_obs.panes) == 1 and ren_obs.panes[0].dead:
                break
            time.sleep(0.15)
        assert ren_obs.status == "present" and len(ren_obs.panes) == 1 and ren_obs.panes[0].dead
        ren_pane = ren_obs.panes[0].pane_id
        ren_port, ren_key, ren_inc = owned_endpoints[-1][2], owned_endpoints[-1][3], owned_endpoints[-1][4]
        server_refused: list[bool] = []

        def _rename_right_before_dispatch() -> bool:
            dpr._tcp_exchange(ren_port, ren_key, f"rename-session {rename_sess}-moved", timeout=2.0)
            owned_endpoints[-1] = (ns, f"{rename_sess}-moved", ren_port, ren_key, ren_inc)
            return True

        def _record_server_refused() -> None:
            server_refused.append(True)

        assert dpr._default_kill_pane(
            rename_sess, ren_pane, expected_incarnation=ren_inc, namespace=ns,
            on_before_dispatch=_rename_right_before_dispatch,
            on_confirmed_refused=_record_server_refused,
        ) is False
        assert server_refused == [True]
        assert (dpr._tcp_exchange(ren_port, ren_key, "display-message -p '#{session_name}\t#{pane_dead}'") or "").strip() == f"{rename_sess}-moved\t1"

        refused_ok, refused_reason = dpr.retire_dead_psmux_session(
            live_id,
            expected_incarnation=live_occ.incarnation,
            expected_pane_ids=frozenset(live_occ.pane_ids),
            observe_mux=_observe_private,
            mux=binary,
            namespace=ns,
        )
        assert refused_ok is False and refused_reason == "pane-became-live"

        # Wait for the exited pane child handle to finish closing, then confirm PID-aware verification passes.
        pid_deadline = time.monotonic() + 5
        pid_reason: str | None = "pane-process-alive"
        while time.monotonic() < pid_deadline:
            pid_reason = dpr.verify_dead_pane_pids(dead_sess, dead_occ, namespace=ns)
            if pid_reason is None:
                break
            time.sleep(0.1)
        assert pid_reason is None, f"Expected dead pane PID to settle; got {pid_reason}"

        # Atomically retire dead_sess in ns via direct TCP if-shell respawn-pane (no -k, no kill-session -t).
        t_start = time.monotonic()
        retired_ok, retired_reason = dpr.retire_dead_psmux_session(
            dead_id,
            expected_incarnation=dead_occ.incarnation,
            expected_pane_ids=frozenset(dead_occ.pane_ids),
            observe_mux=_observe_private,
            mux=binary,
            namespace=ns,
            confirm_timeout_s=5.0,
        )
        retire_ms = (time.monotonic() - t_start) * 1000.0
        assert retired_ok is True and retired_reason == "retired", f"retire failed: {retired_ok=} {retired_reason=} {dead_occ=}"
        t_abs = time.monotonic()
        assert dpr.inspect_windows_psmux_occupancy(dead_id, observe_mux=_observe_private).status == "absent"
        absent_ms = (time.monotonic() - t_abs) * 1000.0
        assert _run_psmux("has-session", "-t", dead_sess).returncode != 0
        print(f"NATIVE_PSMUX_BENCH retire_ms={retire_ms:.1f} absent_probe_ms={absent_ms:.1f}", flush=True)

        # BOTH live sibling in ns AND live same-name session in other_ns MUST remain untouched!
        live_after = dpr.inspect_windows_psmux_occupancy(live_id, observe_mux=_observe_private)
        assert live_after.status == "live" and live_after.incarnation == live_occ.incarnation
        other_after = dpr.inspect_windows_psmux_occupancy(dead_id, observe_mux=_observe_other)
        assert other_after.status == "live" and other_after.incarnation == other_occ.incarnation
    finally:
        # Clean up ONLY recorded fixture servers through their verified authenticated endpoints (exact incarnation).
        for _target_ns, sess, port, key, inc in owned_endpoints:
            ident = dpr._tcp_exchange(
                port, key, "display-message -p '#{session_name}\t#{session_id}:#{session_created}'", timeout=1.0,
            )
            if ident is not None and ident.strip() == f"{sess}\t{inc}":
                dpr._tcp_exchange(port, key, "kill-session", timeout=1.0)
