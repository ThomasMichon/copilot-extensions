"""The owner batch reads only qualified transcripts and metadata."""

from __future__ import annotations

import json
import sys
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest
from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from agent_worktrees import __main__ as cli, locks, mux_activity_batch as batch, procs, sessions


@pytest.mark.parametrize("clipped", [False, True])
def test_explicit_idle_bounds_the_scan_independently_of_byte_clipping(clipped: bool) -> None:
    before = b'{"type":"user.message","timestamp":1,"data":{}}\n'
    idle = b'{"type":"session.idle","timestamp":2,"data":{}}\n'
    data = before * 270 + idle
    assert batch._compact_events(data, clipped=clipped) == [
        {"type": "session.idle", "timestamp": 2, "data": {}},
    ]


def test_darwin_ancestry_needs_a_native_parent_and_an_older_birth_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / "inuse.300.lock").write_text("")
    births = {300: "100:9", 200: "100:2", 100: "100:10"}
    parents = {300: 200, 200: 100}
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(locks, "process_start_time", births.get)
    monkeypatch.setattr(procs, "parent_pid", lambda _: None)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(ppid=lambda: parents.get(pid, 0)))
    assert batch._lineage(tmp_path) == {300: {"ppid": 200}}


@pytest.mark.parametrize("tree", ["tree-a", "tree.a"])
def test_activity_batch_checks_panes_and_transcript_fingerprints_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str], tree: str,
) -> None:
    identities = [("native-a", tree, 300), ("native-b", "tree-b", 301)]
    owner_name = sessions.mux_session_name(tree)
    for native, _, pid in identities:
        directory = tmp_path / native
        directory.mkdir()
        (directory / f"inuse.{pid}.lock").write_text("")
        (directory / "events.jsonl").write_text(
            '{"type":"session.start","timestamp":1,"data":{}}\n'
            '{"type":"user.message","timestamp":2,"data":{"content":"not activity metadata"}}\n'
            '{"type":"session.idle","timestamp":3,"data":{}}\n',
        )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: pid in {300, 301})
    monkeypatch.setattr(locks, "process_start_time", lambda pid: str(pid))
    parent = {300: 200, 301: 201, 200: 100, 201: 100, 100: 1}
    monkeypatch.setattr(procs, "parent_pid", parent.get)

    scans: list[set[str]] = []

    def observe(_mux: str, names: set[str], *, deadline: float | None = None) -> list[str]:
        scans.append(names)
        return [
            f"{owner_name}|%7|200|$1:100",
            f"wt-tree-b|%8|201|$2:{100 if len(scans) % 2 else 101}",
        ]

    monkeypatch.setattr(batch, "_panes", observe)
    request: list[dict[str, Any]] = [
        {"session_id": native, "worktree_id": tree} for native, tree, _ in identities
    ]
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request)))
    assert cli.main(["session-binding", "--activity-batch-stdin"]) == 0
    (row,) = json.loads(capfd.readouterr().out)["rows"]
    assert row["session_id"] == "native-a"
    assert row["binding"]["worktree_id"] == tree
    assert row["events"] == [{"type": "session.idle", "timestamp": 3, "data": {}}]
    assert scans == [{owner_name, "wt-tree-b"}] * 2

    request[0]["prior"] = [row["binding"], row["fingerprint"]]
    (unchanged,) = batch.read_batch(StringIO(json.dumps(request)))["rows"]
    assert unchanged["events"] is None
    with (tmp_path / "native-a" / "events.jsonl").open("a") as stream:
        stream.write('{"type":"tool.execution_start"')
    assert not batch.read_batch(StringIO(json.dumps(request)))["rows"]


def test_colliding_requested_mux_names_do_not_invoke_a_pane_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_query(*args: Any) -> list[str]:
        pytest.fail("ambiguous worktree IDs cannot share qualified pane evidence")

    monkeypatch.setattr(sessions, "_mux_bin", lambda: "tmux")
    monkeypatch.setattr(batch, "_panes", unexpected_query)
    request = [
        {"session_id": "native-a", "worktree_id": "tree.a"},
        {"session_id": "native-b", "worktree_id": "tree_a"},
    ]
    assert batch.read_batch(StringIO(json.dumps(request))) == {"version": 1, "rows": []}


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX caller-owned mux group")
def test_nested_cleanup_refusal_stops_the_batch_and_reports_no_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retained = OwnedCleanupError(None)
    calls = 0

    def refuse(*args: object, **kwargs: object) -> Any:
        nonlocal calls
        calls += 1
        assert kwargs["borrow_parent_scope"] is True
        raise retained

    monkeypatch.setattr(sessions, "_mux_bin", lambda: "tmux")
    monkeypatch.setattr(batch, "is_psmux", lambda _mux: False)
    monkeypatch.setattr(batch, "run_caller_owned", refuse)
    request = json.dumps([{"session_id": "native-a", "worktree_id": "tree-a"}])
    assert batch.read_batch(StringIO(request), deadline=time.monotonic() + 1) == {
        "version": 1, "rows": [], "incomplete": "enclosing-cleanup-required",
    }
    assert calls == 1
    with pytest.raises(batch._IncompletePaneRead) as refusal:
        batch._panes("tmux", {"wt-tree-a"}, deadline=time.monotonic() + 1)
    assert refusal.value.__cause__ is retained


@pytest.mark.skipif(sys.platform != "linux", reason="Linux group settlement proof")
def test_real_activity_batch_settles_a_quiet_nested_descendant(tmp_path: Path) -> None:
    from zdd.process_exit import observe_original_exit

    # This fixture is the only program the worker can launch as its mux client.
    # A quiet descendant retaining the output pipe makes the pane read incomplete.
    marker = tmp_path / "created"
    client = tmp_path / "tmux-fixture"
    client.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from zdd.diagnostics import process_start_time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(20)'])\n"
        f"Path({str(marker)!r}).write_text(json.dumps([child.pid, process_start_time(child.pid)]))\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    client.chmod(0o700)
    worker = (
        "import sys; from agent_worktrees import __main__ as cli, sessions; "
        "sessions._mux_bin = lambda: sys.argv[1]; "
        "sys.exit(cli.main(['session-binding', '--activity-batch-stdin', "
        "'--activity-borrow-deadline', sys.argv[2]]))"
    )
    budget = OwnedExecutionBudget.from_timeout(3.0, cleanup_reserve=0.8)
    result = run_caller_owned(
        [sys.executable, "-I", "-c", worker, str(client), str(budget.execution_deadline)],
        input_text=json.dumps([{"session_id": "native-a", "worktree_id": "tree-a"}]),
        timeout=2, budget=budget, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"version": 1, "rows": [], "incomplete": "pane-read-incomplete"}
    pid, birth = json.loads(marker.read_text(encoding="utf-8"))
    assert observe_original_exit(pid, birth)
