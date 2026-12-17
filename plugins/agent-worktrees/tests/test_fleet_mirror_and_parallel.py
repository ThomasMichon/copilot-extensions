"""Strictly-typed regression tests for warm FleetMirrorStore reads and parallel fleet probing."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import list_views_cli as fleet
from agent_worktrees import status_monitor_cutover as control
from agent_worktrees.fleet_mirror_transport import FleetMirrorRuntime, READ_ACTION


_FULL_PRESENT_SELECTION: dict[str, Any] = {
    "worktree_id": None,
    "codename": None,
    "status_filter": None,
    "platform_filter": "linux",
    "include_missing": False,
}


def _entry(
    key: str,
    *,
    envs: list[tuple[str, str]],
    ssh_ready: bool = True,
    copilot: bool = True,
    alias: str = "",
) -> cfg.MachineEntry:
    return cfg.MachineEntry(
        key=key,
        display_name=key,
        environment=envs[0][0] if envs else "",
        ssh_ready=ssh_ready,
        copilot=copilot,
        alias=alias,
        ssh_environments=[
            cfg.SSHEnvironment(name=name, alias=alias_) for name, alias_ in envs
        ],
    )


def _fake_config(
    tmp_path: Path, *, machine: str = "atlas-core", platform: str = "wsl",
) -> SimpleNamespace:
    return SimpleNamespace(
        machine=machine,
        platform=platform,
        default_repo=SimpleNamespace(anchor=str(tmp_path)),
    )


def _three_targets() -> dict[str, cfg.MachineEntry]:
    return {
        "atlas-core": _entry("atlas-core", envs=[
            ("windows", "atlas-core"), ("wsl", "atlas-core-wsl"),
        ]),
        "ember": _entry("ember", envs=[("linux", "ember")]),
    }


def _run_json(
    argv: list[str],
    entries: dict[str, cfg.MachineEntry],
    config: SimpleNamespace,
    *,
    run_side_effect: Callable[..., Any],
    project: str = "agent-worktrees",
) -> dict[str, Any]:
    buf = io.StringIO()
    with patch.object(cfg, "load_config", return_value=config), \
         patch.object(cfg, "load_machines_yaml", return_value=entries), \
         patch.object(cfg, "project_name", return_value=project), \
         patch.object(subprocess, "run", side_effect=run_side_effect), \
         redirect_stdout(buf):
        rc = fleet.run_fleet(argv)
    assert rc == 0
    parsed = json.loads(buf.getvalue())
    assert isinstance(parsed, dict)
    return parsed


def _record_calls(
    calls: list[tuple[list[str], dict[str, Any]]],
    stdout: str = '{"worktrees": []}',
) -> Callable[..., SimpleNamespace]:
    def _fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    return _fake_run


def test_parallel_probes_run_concurrently_preserve_order_and_isolate_failures(
    tmp_path: Path,
) -> None:
    """Direct probes execute concurrently in bounded parallel workers, preserve
    exact deterministic target order even when completions arrive out of order,
    and isolate per-host timeouts without failing sibling hosts."""
    names = ["host-a", "host-b", "host-c", "host-d"]
    entries = {name: _entry(name, envs=[("linux", name)]) for name in names}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")
    barrier = threading.Barrier(len(names), timeout=3.0)
    delays = {"host-a": 0.06, "host-b": 0.03, "host-c": 0.0, "host-d": 0.01}

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        alias = cmd[-2]
        barrier.wait()
        if alias == "host-c":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        time.sleep(delays[alias])
        payload = json.dumps({"worktrees": [{"id": f"wt-{alias}"}]})
        return SimpleNamespace(returncode=0, stdout=payload, stderr="")

    with patch.object(fleet, "_read_local_fleet_mirror", return_value=None):
        result = _run_json(["--json"], entries, config, run_side_effect=_fake_run)

    assert [row["machine"] for row in result["hosts"]] == names
    by_machine = {row["machine"]: row for row in result["hosts"]}
    for ok_name in ("host-a", "host-b", "host-d"):
        assert by_machine[ok_name]["reachable"] is True
        assert [w["id"] for w in by_machine[ok_name]["worktrees"]] == [f"wt-{ok_name}"]
    assert by_machine["host-c"]["reachable"] is False
    assert by_machine["host-c"]["worktrees"] == []
    assert by_machine["host-c"]["error"]


def test_warm_fleet_mirror_serves_live_peers_without_ssh_including_windows(
    tmp_path: Path,
) -> None:
    """Warm live peers in the local resident mirror (including Windows ``pwsh``
    peers keyed as ``<machine>:windows``) are served without SSH while preserving
    provenance and ``--tracking-status`` filtering; local, stale, and
    disconnected targets fall back to direct probes."""
    entries = {
        "atlas-core": _entry("atlas-core", envs=[
            ("windows", "atlas-core"), ("wsl", "atlas-core-wsl"),
        ]),
        "ember": _entry("ember", envs=[("linux", "ember")]),
        "borealis": _entry("borealis", envs=[("linux", "borealis")]),
        "cygnus": _entry("cygnus", envs=[("linux", "cygnus")]),
    }
    config = _fake_config(tmp_path, machine="atlas-core", platform="wsl")
    win_ctx: dict[str, Any] = {
        "version": 1, "status": "resolved", "hostname": "win-box",
        "machine": "atlas-core", "environment": "windows", "execution_machine": "atlas-core",
    }
    mirror_payload: dict[str, Any] = {
        "ok": True,
        "contract_version": 1,
        "mirror_seq": 17,
        "peers": [
            {
                "origin_env_id": "atlas-core:windows",
                "project": "demo",
                "origin_generation": "gen-win",
                "origin_revision": 4,
                "conn_state": "live",
                "observed_at": 1700000100.0,
                "last_seen_at": 1700000105.0,
                "last_error": None,
                "row_count": 2,
                "charter_included": True,
                "selection": {**_FULL_PRESENT_SELECTION, "platform_filter": "windows"},
                "reporting_context": win_ctx,
            },
            {
                "origin_env_id": "ember:linux",
                "project": "demo",
                "origin_generation": "gen-ember",
                "origin_revision": 9,
                "conn_state": "live",
                "observed_at": 1700000200.0,
                "last_seen_at": 1700000202.0,
                "last_error": None,
                "row_count": 1,
                "charter_included": True,
                "selection": _FULL_PRESENT_SELECTION,
            },
            {
                "origin_env_id": "borealis:linux",
                "project": "demo",
                "origin_generation": "gen-bor",
                "origin_revision": 2,
                "conn_state": "stale",
                "observed_at": 1700000010.0,
                "last_seen_at": 1700000010.0,
                "last_error": "reconnecting",
                "row_count": 1,
            },
            {
                "origin_env_id": "cygnus:linux",
                "project": "demo",
                "origin_generation": "gen-cyg",
                "origin_revision": 1,
                "conn_state": "disconnected",
                "observed_at": 1700000005.0,
                "last_seen_at": 1700000005.0,
                "last_error": "ssh closed",
                "row_count": 0,
            },
        ],
        "worktrees": [
            {
                "origin_env_id": "atlas-core:windows",
                "project": "demo",
                "wt": {"id": "win-active", "status": "active", "repo": "demo"},
            },
            {
                "origin_env_id": "atlas-core:windows",
                "project": "demo",
                "wt": {"id": "win-done", "status": "finalized", "repo": "demo"},
            },
            {
                "origin_env_id": "ember:linux",
                "project": "demo",
                "wt": {"id": "ember-active", "status": "active", "repo": "demo"},
            },
            {
                "origin_env_id": "borealis:linux",
                "project": "demo",
                "wt": {"id": "bor-old", "status": "active", "repo": "demo"},
            },
        ],
    }
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        wid = "local-wt" if cmd[0] != "ssh" else f"ssh-{cmd[-2]}"
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"worktrees": [{"id": wid, "status": "active"}]}),
            stderr="",
        )

    with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
        result = _run_json(
            ["--json", "--tracking-status", "active"],
            entries, config, run_side_effect=_fake_run, project="demo",
        )

    assert [(r["machine"], r["env"]) for r in result["hosts"]] == [
        ("atlas-core", "windows"),
        ("atlas-core", "wsl"),
        ("ember", "linux"),
        ("borealis", "linux"),
        ("cygnus", "linux"),
    ]
    ssh_aliases = sorted(cmd[-2] for cmd in calls if cmd[0] == "ssh")
    local_calls = [cmd for cmd in calls if cmd[0] != "ssh"]
    assert ssh_aliases == ["borealis", "cygnus"]
    assert len(local_calls) == 1

    by_key = {(r["machine"], r["env"]): r for r in result["hosts"]}
    win = by_key[("atlas-core", "windows")]
    assert win["reachable"] is True
    assert [w["id"] for w in win["worktrees"]] == ["win-active"]
    assert win["reporting_context"] == win_ctx
    assert win["projection"]["source"] == "fleet-mirror"
    assert win["projection"]["conn_state"] == "live"
    assert win["projection"]["observed_at"] == 1700000100.0
    assert win["projection"]["roster_count"] == 2
    assert win["projection"]["selected_count"] == 1
    assert win["mirror"] == {
        "origin_env_id": "atlas-core:windows",
        "conn_state": "live",
        "observed_at": 1700000100.0,
        "last_seen_at": 1700000105.0,
        "mirror_seq": 17,
    }
    assert win["availability"]["status"] == "advisory"
    assert "conn_state=live" in win["availability"]["reason"]

    ember = by_key[("ember", "linux")]
    assert [w["id"] for w in ember["worktrees"]] == ["ember-active"]
    assert ember["mirror"]["origin_env_id"] == "ember:linux"
    assert [w["id"] for w in by_key[("borealis", "linux")]["worktrees"]] == ["ssh-borealis"]
    assert [w["id"] for w in by_key[("cygnus", "linux")]["worktrees"]] == ["ssh-cygnus"]


@pytest.mark.parametrize("flag", ["--refresh", "--live", "--all"])
def test_refresh_live_and_all_bypass_fleet_mirror(tmp_path: Path, flag: str) -> None:
    """``--refresh``, ``--live``, and ``--all`` skip the local mirror so every
    host is probed directly."""
    config = _fake_config(tmp_path, machine="atlas-core", platform="wsl")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(
        fleet, "_read_local_fleet_mirror", side_effect=AssertionError("mirror must be skipped"),
    ):
        result = _run_json(
            ["--json", flag], _three_targets(), config,
            run_side_effect=_record_calls(calls),
        )
    assert len(calls) == 3
    assert all("mirror" not in row for row in result["hosts"])


def test_mirror_malformed_context_or_incomplete_snapshot_falls_back_to_ssh(
    tmp_path: Path,
) -> None:
    """A mirrored peer with malformed ``reporting_context`` or mismatched
    ``row_count`` is never trusted and falls back to direct SSH probing."""
    entries = {
        "bad-ctx": _entry("bad-ctx", envs=[("linux", "bad-ctx")]),
        "short-snap": _entry("short-snap", envs=[("linux", "short-snap")]),
    }
    config = _fake_config(tmp_path, machine="observer", platform="wsl")
    mirror_payload: dict[str, Any] = {
        "ok": True,
        "contract_version": 1,
        "mirror_seq": 3,
        "peers": [
            {
                "origin_env_id": "bad-ctx:linux",
                "project": "demo",
                "origin_generation": "gen-1",
                "origin_revision": 1,
                "conn_state": "live",
                "observed_at": 1700000001.0,
                "last_seen_at": 1700000002.0,
                "row_count": 0,
                "charter_included": True,
                "selection": _FULL_PRESENT_SELECTION,
                "reporting_context": {"version": 1, "status": "resolved"},
            },
            {
                "origin_env_id": "short-snap:linux",
                "project": "demo",
                "origin_generation": "gen-2",
                "origin_revision": 2,
                "conn_state": "live",
                "observed_at": 1700000001.0,
                "last_seen_at": 1700000002.0,
                "row_count": 2,
                "charter_included": True,
                "selection": _FULL_PRESENT_SELECTION,
            },
        ],
        "worktrees": [
            {"origin_env_id": "short-snap:linux", "project": "demo", "wt": {"id": "only-one"}},
        ],
    }
    calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
        result = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(calls, stdout='{"worktrees": [{"id": "direct"}]}'),
            project="demo",
        )
    assert sorted(cmd[-2] for cmd, _ in calls) == ["bad-ctx", "short-snap"]
    assert all("mirror" not in row for row in result["hosts"])


def test_mirror_rows_fail_closed_for_delegate_finalization_and_label_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Mirrored rows stay advisory for delegate finalization (never authorizing
    destructive caller-gone/terminal inference) and print ``(mirrored roster)``
    in human output."""
    entries = {
        "atlas-core": _entry("atlas-core", envs=[("wsl", "atlas-core-wsl")]),
        "ember": _entry("ember", envs=[("linux", "ember")]),
    }
    config = _fake_config(tmp_path, machine="atlas-core", platform="wsl")
    mirror_payload: dict[str, Any] = {
        "ok": True,
        "contract_version": 1,
        "mirror_seq": 5,
        "peers": [
            {
                "origin_env_id": "ember:linux",
                "project": "demo",
                "origin_generation": "gen-e",
                "origin_revision": 1,
                "conn_state": "live",
                "observed_at": 1700000300.0,
                "last_seen_at": 1700000301.0,
                "row_count": 1,
                "charter_included": True,
                "selection": _FULL_PRESENT_SELECTION,
                "reporting_context": {
                    "version": 1, "status": "resolved", "hostname": "ember-host",
                    "machine": "ember", "environment": "linux", "execution_machine": "ember",
                },
            },
        ],
        "worktrees": [
            {
                "origin_env_id": "ember:linux",
                "project": "demo",
                "wt": {"id": "parent-wt", "status": "finalized", "repo": "demo"},
            },
        ],
    }
    local_reply = json.dumps({
        "worktrees": [{
            "id": "child-wt",
            "status": "active",
            "repo": "demo",
            "caller_worktree": "ember/demo/parent-wt",
        }],
        "projection": {
            "quality": "current", "observed_at": 1700000302.0,
            "freshness": {"refreshed_age_s": 1.0, "bound_s": 90.0},
            "roster_count": 1, "selected_count": 1,
        },
        "reporting_context": {
            "version": 1, "status": "resolved", "hostname": "atlas-host",
            "machine": "atlas-core", "environment": "wsl", "execution_machine": "atlas-core",
        },
    })

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        assert cmd[0] != "ssh"
        return SimpleNamespace(returncode=0, stdout=local_reply, stderr="")

    with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
        result = _run_json(["--json"], entries, config, run_side_effect=_fake_run, project="demo")
    child = result["hosts"][0]["worktrees"][0]
    assert child["caller_state"]["state"] == "resolved"
    assert child["delegate_finalizable"] is False
    assert child["delegate_finalizable_reason"] == "host-roster-advisory"

    with patch.object(cfg, "load_config", return_value=config), \
         patch.object(cfg, "load_machines_yaml", return_value=entries), \
         patch.object(cfg, "project_name", return_value="demo"), \
         patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload), \
         patch.object(subprocess, "run", side_effect=_fake_run):
        assert fleet.run_fleet([]) == 0
    out = capsys.readouterr().out
    assert "ember (linux)" in out and "(mirrored roster)" in out


def test_read_local_fleet_mirror_round_trips_real_control_server(tmp_path: Path) -> None:
    """``_read_local_fleet_mirror`` connects over loopback via ``ControlClient``
    and decodes a live ``FleetMirrorRuntime`` snapshot."""
    from zdd import routing

    runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3")
    assert runtime.activate(generation="gen-host") is True
    runtime.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-ember",
        revision=3,
        observed_at=1700000500.0,
        rows=[{"id": "wt-1", "repo": "demo", "status": "active"}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
    )

    token = "test-mirror-token"
    control.control_token_path(tmp_path).write_text(token, encoding="utf-8")
    server = control.ControlServer(
        lambda action, payload: (
            runtime.handle(action, payload) if action == READ_ACTION
            else {"ok": False, "error": {"code": "unsupported", "message": action}}
        ),
        port=0,
        token=token,
    )
    server.start()
    try:
        routing.publish_active(
            control.routing_dir(tmp_path),
            bind="127.0.0.1",
            port=server.port,
            pid=os.getpid(),
        )
        with patch.object(cfg, "install_dir", return_value=tmp_path):
            data = fleet._read_local_fleet_mirror("demo", timeout=2.0)
    finally:
        server.close()

    assert data is not None
    assert data["ok"] is True
    assert len(data["peers"]) == 1
    assert data["peers"][0]["origin_env_id"] == "ember:linux"
    assert data["peers"][0]["conn_state"] == "live"
    assert data["peers"][0]["charter_included"] is True
    assert [entry["wt"]["id"] for entry in data["worktrees"]] == ["wt-1"]


def test_direct_vs_mirrored_fleet_payload_preserves_charter_and_list_annotations(
    tmp_path: Path,
) -> None:
    """Warm-mirrored fleet rows preserve ``charter`` metadata through the
    subscription feed and mirror store and apply ``list_inventory.annotate_row()``
    so ``agent_bound`` and ``head_session_id`` match direct ``--refresh`` reads."""
    import argparse

    from agent_worktrees import list_inventory
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    charter = {
        "charter_kind": "completion",
        "root_goal": "Ship parallel fleet reads",
        "delivery_bar": "merged",
    }
    reciprocal = {
        "version": 1,
        "state": "bound-here",
        "binding": {
            "state": "bound-here",
            "session_id": "sess-1234",
            "head_revision": 2,
        },
    }
    source_row: dict[str, Any] = {
        "id": "ember-linux-20261217-010101-abcd",
        "repo": "demo",
        "status": "active",
        "platform": "linux",
        "checkout_present": True,
        "charter": charter,
        "reciprocal_relation": reciprocal,
    }

    # 1. Produce feed frames from a real WorktreesRuntime with include_charter=True
    #    and ingest them into a real FleetMirrorRuntime.
    peer_runtime = WorktreesRuntime(tmp_path / "peer-current.sqlite3")
    peer_runtime.activate()
    peer_runtime.publish("demo", [source_row], observed_at=1700000600.0)
    try:
        feed_request: dict[str, Any] = {
            "contract_version": 1,
            "project": "demo",
            "include_missing": False,
            "include_charter": True,
        }
        tx_frames: list[dict[str, Any]] = []
        stream = peer_runtime.feed.stream(feed_request, lambda: False)
        try:
            for frame in stream:
                tx_frames.append(frame)
                if frame.get("type") == "done":
                    break
        finally:
            stream.close()

        # Also capture the direct read envelope (what `list --json --passive` emits).
        direct_read = peer_runtime.handle({**feed_request, "passive": True})
        direct_rows = list_inventory.apply_filters_and_sort(
            list(direct_read["worktrees"]),
            argparse.Namespace(),
        )
        direct_envelope = {
            "worktrees": direct_rows,
            "projection": direct_read["projection"],
            **(
                {"reporting_context": direct_read["reporting_context"]}
                if "reporting_context" in direct_read
                else {}
            ),
        }
    finally:
        peer_runtime.shutdown()

    mirror_runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3")
    assert mirror_runtime.activate(generation="gen-host") is True
    mirror_runtime.store.apply_feed_transaction("ember:linux", "demo", tx_frames)
    mirror_payload = mirror_runtime.read({"contract_version": 1, "project": "demo"})

    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")

    def _direct_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=json.dumps(direct_envelope), stderr="")

    with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
        mirrored = _run_json(
            ["--json"], entries, config,
            run_side_effect=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("warm mirror must not spawn SSH")
            ),
            project="demo",
        )
    direct = _run_json(
        ["--json", "--refresh"], entries, config,
        run_side_effect=_direct_run,
        project="demo",
    )

    mirrored_wt = mirrored["hosts"][0]["worktrees"][0]
    direct_wt = direct["hosts"][0]["worktrees"][0]
    assert mirrored_wt["charter"] == charter
    assert direct_wt["charter"] == charter
    assert mirrored_wt["agent_bound"] is True
    assert direct_wt["agent_bound"] is True
    assert mirrored_wt["head_session_id"] == "sess-1234"
    assert direct_wt["head_session_id"] == "sess-1234"
    assert mirrored_wt == direct_wt


def test_mirror_peer_without_charter_coverage_falls_back_to_direct_probe(
    tmp_path: Path,
) -> None:
    """A mirrored peer populated by a provider without ``charter_included``
    coverage falls back to direct SSH probing instead of dropping charters."""
    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")
    legacy_mirror: dict[str, Any] = {
        "ok": True,
        "contract_version": 1,
        "mirror_seq": 8,
        "peers": [
            {
                "origin_env_id": "ember:linux",
                "project": "demo",
                "origin_generation": "gen-legacy",
                "origin_revision": 1,
                "conn_state": "live",
                "observed_at": 1700000700.0,
                "last_seen_at": 1700000701.0,
                "row_count": 1,
                "charter_included": False,
            },
        ],
        "worktrees": [
            {"origin_env_id": "ember:linux", "project": "demo", "wt": {"id": "wt-no-charter"}},
        ],
    }
    direct_reply = json.dumps({
        "worktrees": [{"id": "wt-no-charter", "charter": {"charter_kind": "standing"}}],
    })
    calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=legacy_mirror):
        result = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(calls, stdout=direct_reply),
            project="demo",
        )
    assert len(calls) == 1 and calls[0][0][0] == "ssh"
    assert "mirror" not in result["hosts"][0]
    assert result["hosts"][0]["worktrees"][0]["charter"] == {"charter_kind": "standing"}


def test_feed_client_negotiates_include_charter_capability(tmp_path: Path) -> None:
    """``worktrees_feed_client._client`` keeps ``include_charter`` when the
    resident advertises ``worktrees-charter-v1`` and strips it for older
    residents lacking that capability."""
    from zdd import routing

    from agent_worktrees import worktrees_feed_client as feed_client
    from agent_worktrees.worktrees_feed import FEED_CAPABILITY
    from agent_worktrees.worktrees_runtime_contract import CHARTER_CAPABILITY

    for caps, expected_present in (
        ([FEED_CAPABILITY, CHARTER_CAPABILITY], True),
        ([FEED_CAPABILITY], False),
    ):
        root = tmp_path / ("with-charter" if expected_present else "legacy")
        root.mkdir()
        token = "feed-cap-token"
        control.control_token_path(root).write_text(token, encoding="utf-8")

        def _handle(
            _action: str, _payload: dict[str, Any], *, current_caps: list[str] = caps,
        ) -> dict[str, Any]:
            return {"status": "ready", "capabilities": current_caps}

        server = control.ControlServer(
            _handle,
            port=0,
            token=token,
        )
        server.start()
        try:
            routing.publish_active(
                control.routing_dir(root),
                bind="127.0.0.1",
                port=server.port,
                pid=os.getpid(),
            )
            req: dict[str, Any] = {
                "contract_version": 1,
                "project": "demo",
                "include_charter": True,
            }
            with patch.object(cfg, "install_dir", return_value=root):
                feed_client._client(req)
            assert ("include_charter" in req) is expected_present
        finally:
            server.close()


def test_unmarked_delta_and_staged_snapshot_clear_charter_coverage(tmp_path: Path) -> None:
    """An unmarked ``apply_delta`` or staged snapshot replacement clears prior
    ``charter_included`` coverage so ``fleet`` falls back to direct probing
    instead of serving charter-less replacement rows."""
    runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3")
    assert runtime.activate(generation="gen-host") is True
    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")

    # 1. Start with a charter-covered live snapshot.
    runtime.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=1,
        observed_at=1700000800.0,
        rows=[{"id": "wt-1", "repo": "demo", "status": "active", "charter": {"charter_kind": "standing"}}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
    )
    covered = runtime.read({"contract_version": 1, "project": "demo"})
    assert covered["peers"][0]["charter_included"] is True

    # 2. Unmarked legacy delta clears charter coverage -> fleet falls back to SSH.
    runtime.store.apply_delta(
        "ember:linux",
        "demo",
        generation="gen-peer",
        base_revision=1,
        revision=2,
        observed_at=1700000810.0,
        upserts=[{"id": "wt-1", "repo": "demo", "status": "active"}],
        expected_count=1,
    )
    after_delta = runtime.read({"contract_version": 1, "project": "demo"})
    assert after_delta["peers"][0]["charter_included"] is False
    delta_calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=after_delta):
        res = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(delta_calls, stdout='{"worktrees": [{"id": "direct-1"}]}'),
            project="demo",
        )
    assert len(delta_calls) == 1 and delta_calls[0][0][0] == "ssh"
    assert "mirror" not in res["hosts"][0]

    # 3. Re-cover with charter snapshot, then replace via staged snapshot -> clears coverage.
    runtime.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=3,
        observed_at=1700000820.0,
        rows=[{"id": "wt-1", "repo": "demo", "status": "active", "charter": {"charter_kind": "standing"}}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
    )
    runtime.store.stage_snapshot_begin(
        "stage-1",
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=4,
        observed_at=1700000830.0,
        expected_count=1,
    )
    runtime.store.stage_snapshot_chunk(
        "stage-1", [{"id": "wt-staged", "repo": "demo", "status": "active"}],
    )
    runtime.store.stage_snapshot_commit("stage-1")
    after_stage = runtime.read({"contract_version": 1, "project": "demo"})
    assert after_stage["peers"][0]["charter_included"] is False
    stage_calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=after_stage):
        res2 = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(stage_calls, stdout='{"worktrees": [{"id": "direct-2"}]}'),
            project="demo",
        )
    assert len(stage_calls) == 1 and stage_calls[0][0][0] == "ssh"
    assert "mirror" not in res2["hosts"][0]


def test_monitor_restart_without_reconciliation_invalidates_retained_liveness(
    tmp_path: Path,
) -> None:
    """After a monitor crash/restart without peer reconciliation, retained
    persisted ``live`` states are demoted to ``stale`` on ``activate()`` so
    ``fleet`` falls back to direct probing instead of serving stale pre-crash rows."""
    db_path = tmp_path / "fleet-mirror.sqlite3"
    first_monitor = FleetMirrorRuntime(db_path)
    assert first_monitor.activate(generation="gen-before-crash") is True
    first_monitor.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=1,
        observed_at=1700000900.0,
        rows=[{"id": "wt-pre-crash", "repo": "demo", "status": "active"}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
    )
    assert first_monitor.read({"contract_version": 1, "project": "demo"})["peers"][0]["conn_state"] == "live"

    # Simulate an unclean crash and fresh replacement resident that has not reconciled peers yet.
    restarted_monitor = FleetMirrorRuntime(db_path)
    assert restarted_monitor.activate(generation="gen-after-crash") is True
    after_restart = restarted_monitor.read({"contract_version": 1, "project": "demo"})
    assert after_restart["peers"][0]["conn_state"] == "stale"
    assert [entry["wt"]["id"] for entry in after_restart["worktrees"]] == ["wt-pre-crash"]

    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=after_restart):
        res = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(calls, stdout='{"worktrees": [{"id": "wt-fresh"}]}'),
            project="demo",
        )
    assert len(calls) == 1 and calls[0][0][0] == "ssh"
    assert "mirror" not in res["hosts"][0]
    assert [w["id"] for w in res["hosts"][0]["worktrees"]] == ["wt-fresh"]


def test_uncovered_baseline_then_marked_delta_stays_uncovered(tmp_path: Path) -> None:
    """Once a legacy delta or staged snapshot clears ``charter_included``, a
    subsequent marked delta (even with no upserts) must NOT reassert coverage
    until a complete charter-covered snapshot replaces the baseline."""
    runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3")
    assert runtime.activate(generation="gen-host") is True
    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")

    # 1. Start with a charter-covered baseline, then clear via unmarked delta.
    runtime.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=1,
        observed_at=1700001000.0,
        rows=[{"id": "wt-1", "repo": "demo", "status": "active", "charter": {"charter_kind": "standing"}}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
        selection=_FULL_PRESENT_SELECTION,
    )
    runtime.store.apply_delta(
        "ember:linux",
        "demo",
        generation="gen-peer",
        base_revision=1,
        revision=2,
        observed_at=1700001010.0,
        upserts=[{"id": "wt-1", "repo": "demo", "status": "active"}],
        expected_count=1,
    )
    # 2. A subsequent marked delta with no upserts must keep charter_included=False.
    runtime.store.apply_delta(
        "ember:linux",
        "demo",
        generation="gen-peer",
        base_revision=2,
        revision=3,
        observed_at=1700001020.0,
        upserts=[],
        expected_count=1,
        charter_included=True,
        selection=_FULL_PRESENT_SELECTION,
    )
    after_marked_delta = runtime.read({"contract_version": 1, "project": "demo"})
    assert after_marked_delta["peers"][0]["charter_included"] is False
    assert "selection" not in after_marked_delta["peers"][0]
    calls: list[tuple[list[str], dict[str, Any]]] = []
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=after_marked_delta):
        res = _run_json(
            ["--json"], entries, config,
            run_side_effect=_record_calls(calls, stdout='{"worktrees": [{"id": "direct"}]}'),
            project="demo",
        )
    assert len(calls) == 1 and calls[0][0][0] == "ssh"
    assert "mirror" not in res["hosts"][0]

    # 3. Only a complete charter-covered snapshot restores coverage.
    runtime.store.apply_snapshot(
        "ember:linux",
        "demo",
        generation="gen-peer",
        revision=4,
        observed_at=1700001030.0,
        rows=[{"id": "wt-1", "repo": "demo", "status": "active", "charter": {"charter_kind": "standing"}}],
        expected_count=1,
        conn_state="live",
        charter_included=True,
        selection=_FULL_PRESENT_SELECTION,
    )
    restored = runtime.read({"contract_version": 1, "project": "demo"})
    assert restored["peers"][0]["charter_included"] is True
    assert restored["peers"][0]["selection"] == _FULL_PRESENT_SELECTION


def test_filtered_peer_subscription_falls_back_when_fleet_request_exceeds_coverage(
    tmp_path: Path,
) -> None:
    """A peer subscribed with ``status_filter='active'`` serves ``--tracking-status
    active`` from the mirror, while unfiltered ``fleet --json`` and
    ``--tracking-status finalized`` fall back to direct SSH probing."""
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    peer_runtime = WorktreesRuntime(tmp_path / "peer-filtered.sqlite3")
    peer_runtime.activate()
    peer_runtime.publish(
        "demo",
        [
            {"id": "wt-active", "repo": "demo", "status": "active", "platform": "linux", "checkout_present": True},
            {"id": "wt-done", "repo": "demo", "status": "finalized", "platform": "linux", "checkout_present": True},
        ],
        observed_at=1700001100.0,
    )
    try:
        active_feed_req: dict[str, Any] = {
            "contract_version": 1,
            "project": "demo",
            "status_filter": "active",
            "include_missing": False,
            "include_charter": True,
        }
        tx_frames: list[dict[str, Any]] = []
        stream = peer_runtime.feed.stream(active_feed_req, lambda: False)
        try:
            for frame in stream:
                tx_frames.append(frame)
                if frame.get("type") == "done":
                    break
        finally:
            stream.close()
    finally:
        peer_runtime.shutdown()

    mirror_runtime = FleetMirrorRuntime(tmp_path / "fleet-mirror.sqlite3")
    assert mirror_runtime.activate(generation="gen-host") is True
    mirror_runtime.store.apply_feed_transaction("ember:linux", "demo", tx_frames)
    mirror_payload = mirror_runtime.read({"contract_version": 1, "project": "demo"})
    assert mirror_payload["peers"][0]["selection"]["status_filter"] == "active"

    entries = {"ember": _entry("ember", envs=[("linux", "ember")])}
    config = _fake_config(tmp_path, machine="observer", platform="wsl")

    # Matching filter (--tracking-status active) is served from the warm mirror without SSH.
    with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
        active_res = _run_json(
            ["--json", "--tracking-status", "active"], entries, config,
            run_side_effect=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("matching filtered mirror must not spawn SSH")
            ),
            project="demo",
        )
    assert "mirror" in active_res["hosts"][0]
    assert [w["id"] for w in active_res["hosts"][0]["worktrees"]] == ["wt-active"]

    # Unfiltered fleet and --tracking-status finalized exceed coverage -> direct SSH fallback.
    for argv in (["--json"], ["--json", "--tracking-status", "finalized"]):
        calls: list[tuple[list[str], dict[str, Any]]] = []
        with patch.object(fleet, "_read_local_fleet_mirror", return_value=mirror_payload):
            fallback_res = _run_json(
                argv, entries, config,
                run_side_effect=_record_calls(calls, stdout='{"worktrees": [{"id": "wt-done", "status": "finalized"}]}'),
                project="demo",
            )
        assert len(calls) == 1 and calls[0][0][0] == "ssh"
        assert "mirror" not in fallback_res["hosts"][0]
        assert [w["id"] for w in fallback_res["hosts"][0]["worktrees"]] == ["wt-done"]
