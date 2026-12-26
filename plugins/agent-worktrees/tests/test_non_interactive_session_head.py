from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import (
    config,
    config_authority,
    locks,
    procs,
    profile_assignment,
    sessions,
    tracking,
    tracking_lifecycle,
    tracking_session_registry,
)
from agent_worktrees import session_liveness as liveness


@pytest.mark.parametrize(("argv", "expected"), [
    (["copilot", "-p", "hi"], True),
    (["copilot", "--prompt", "hi"], True),
    (["copilot", "--prompt=hi"], True),
    (["copilot", "-p=hi"], True),
    (["copilot", "-sp", "hi"], True),
    (["copilot", "-phi"], True),
    (["copilot", "-panswer=42"], True),
    (["copilot", "-spanswer=42"], True),
    (["copilot", "-p=answer=42"], True),
    ([r"C:\Program Files\Copilot\COPILOT.EXE.OLD-1", "-p", "hi"], True),
    (["node", "/app/@github/copilot/npm-loader.js", "-p", "hi"], True),
    (["nodejs.exe", "--require", "setup.js", "--no-warnings", "--",
      r"C:\app\@GitHub\Copilot\npm-loader.js", "-p", "hi"], True),
    (["copilot", "--resume", "-p", "hi"], True),
    (["copilot", "-sr", "-p", "hi"], True),
    (["copilot", "--resume", "previous", "-p", "hi"], True),
    (["copilot", "--prompt", "--interactive"], True),
    (["copilot", "-p", "--acp"], True),
    (["copilot"], False),
    (["copilot", "--interactive", "seed"], False),
    (["copilot", "--interactive", "--prompt"], False),
    (["copilot", "--prompt", "do it", "--interactive", "seed"], False),
    (["copilot", "--interactive", "seed", "--prompt", "do it"], False),
    (["copilot", "--prompt=do it", "--interactive=seed"], False),
    (["copilot", "--interactive=seed", "--prompt=do it"], False),
    (["copilot", "-p", "do it", "-i", "seed"], False),
    (["copilot", "-i", "seed", "-p", "do it"], False),
    (["copilot", "-p=do it", "-i=seed"], False),
    (["copilot", "-p", "hi", "-iseed=42"], False),
    (["copilot", "-iseed=42", "-p", "hi"], False),
    (["copilot", "-p=hi", "-i=seed=42"], False),
    (["copilot", "-s=p"], False),
    (["copilot", "-sCfoo=p"], False),
    (["copilot", "-si", "seed", "-p", "do it"], False),
    (["copilot", "-p", "do it", "-si", "seed"], False),
    (["copilot", "-p", "do it", "--acp"], False),
    (["copilot", "--acp", "-p", "do it"], False),
    (["copilot", "--prompt=do it", "--acp"], False),
    (["copilot", "--acp", "--stdio"], False),
    (["copilot", "--model", "-p"], False),
    (["copilot", "-sC", "-p"], False),
    (["copilot", "-nproject"], False),
    (["copilot", "--", "-p", "hi"], False),
    (["python", "-p", "hi"], False),
    (["node", "other.js", "/app/@github/copilot/npm-loader.js", "-p", "hi"], False),
    (["node", "--require", "/app/@github/copilot/npm-loader.js", "other.js", "-p"], False),
    (["node", "--eval", "/app/@github/copilot/npm-loader.js", "-p"], False),
])
def test_prompt_options(argv: list[str], expected: bool) -> None:
    assert liveness.argv_is_non_interactive_prompt(argv) is expected


@pytest.mark.parametrize(("platform", "expected"), [
    ("win32", [r"C:\Program Files\copilot.exe", "--prompt", 'say "hi"']),
    ("linux", ["/bin/copilot", "-p", ""]),
    ("darwin", ["/bin/copilot", "--prompt=hi"]),
    ("unsupported", None),
])
def test_process_argv(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: list[str] | None,
) -> None:
    monkeypatch.setattr(liveness, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(liveness, "_windows_process_cmdline",
                        lambda pid: r'"C:\Program Files\copilot.exe" --prompt "say \"hi\""')
    monkeypatch.setattr(liveness, "Path",
                        lambda path: SimpleNamespace(read_bytes=lambda: b"/bin/copilot\0-p\0\0"))
    monkeypatch.setattr(liveness, "_darwin_procargs2",
                        lambda pid: (b"/bin/copilot", [b"alias", b"--prompt=hi"]))
    assert liveness._process_argv(42) == expected


def test_unreadable_process_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int) -> str | None:
        raise PermissionError

    monkeypatch.setattr(liveness, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(liveness, "_windows_process_cmdline", denied)
    assert liveness._process_argv(42) is None


def test_local_ancestry_is_bounded_and_stops_at_cycles(
    monkeypatch: pytest.MonkeyPatch, _isolate_hook_ancestry: Callable[[], list[int]],
) -> None:
    monkeypatch.setattr(liveness, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(liveness, "os", SimpleNamespace(getpid=lambda: 100))
    monkeypatch.setattr(procs, "parent_pid", lambda pid: pid - 1)
    assert _isolate_hook_ancestry() == list(range(99, 83, -1))
    monkeypatch.setattr(procs, "parent_pid", {100: 99, 99: 100}.get)
    assert _isolate_hook_ancestry() == [99]


def _payload(*pids: int) -> dict[str, Any]:
    return {"_agentWorktrees": {"terminal": {"ancestors": list(pids)}}}


@pytest.mark.parametrize(("inner", "outer", "expected"), [
    (["copilot"], ["copilot", "-p", "outer"], False),
    (["copilot", "-p", "inner"], ["copilot"], True),
    (None, ["copilot", "-p", "outer"], False),
])
def test_ancestor_search_never_classifies_using_outer_copilot(
    monkeypatch: pytest.MonkeyPatch,
    inner: list[str] | None,
    outer: list[str],
    expected: bool,
) -> None:
    process_argv: dict[int, list[str] | None] = {40: ["shell"], 41: inner, 42: outer}
    inspected: list[int] = []

    def observe(pid: int) -> list[str] | None:
        inspected.append(pid)
        return process_argv[pid]

    monkeypatch.setattr(liveness, "_process_argv", observe)
    assert liveness.session_is_non_interactive_prompt(
        None, payload=_payload(40, 41, 42), resident=True,
    ) is expected
    assert inspected == [40, 41]


@pytest.mark.parametrize(("locks_present", "ancestors", "explicit_pid", "inner", "expected"), [
    ([41, 99], [40, 41, 42], 42, ["copilot"], False),
    ([41], [40, 42], 42, ["copilot"], False),
    ([41], [40, 41, 42], None, None, False),
    ([], [40, 42], 41, ["copilot", "--prompt", "inner"], True),
])
def test_exact_session_pid_precedes_other_ancestry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_session_state_dir: Path,
    locks_present: list[int],
    ancestors: list[int],
    explicit_pid: int | None,
    inner: list[str] | None,
    expected: bool,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "123")
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: True)
    session_dir = tmp_session_state_dir / "starting"
    session_dir.mkdir()
    for pid in locks_present:
        (session_dir / f"inuse.{pid}.lock").touch()
    inspected: list[int] = []

    def observe(pid: int) -> list[str] | None:
        inspected.append(pid)
        return inner if pid == 41 else ["copilot", "-p", "outer"]

    monkeypatch.setattr(liveness, "_process_argv", observe)
    payload: dict[str, Any] = {
        "_agentWorktrees": {
            "nativeSource": {
                "ancestors": [
                    True, -1, {"pid": "bad"},
                    *({"pid": pid, "start_time": "123"} for pid in ancestors),
                ],
            },
        },
    }
    assert liveness.session_is_non_interactive_prompt(
        "starting", pid=explicit_pid, payload=payload, resident=True,
    ) is expected
    assert inspected == [41]


def test_resident_hooks_never_inspect_service_ancestry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(liveness, "_current_process_ancestors", lambda: [42])
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])
    assert liveness.session_is_non_interactive_prompt(None, payload={})
    assert not liveness.session_is_non_interactive_prompt(None, payload={}, resident=True)
    assert not liveness.session_is_non_interactive_prompt(None)


@pytest.fixture
def checkout(
    monkeypatch_config: Any,
    tmp_tracking_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, Path, Path]:
    # Use the actual registry and renderer while avoiding platform-dependent trust/setup.
    wt_id = "wt-example"
    cwd = tmp_path / "checkouts" / wt_id
    cwd.mkdir(parents=True)
    anchor = tmp_path / "anchor"
    (anchor / ".agent-worktrees").mkdir(parents=True)
    (anchor / ".agent-worktrees" / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    platform = config.detect_platform()
    repo_config = config.Config(
        srcroot=str(tmp_path), machine="test", platform=platform, repo_name="example",
        repos={"example": config.RepoConfig(anchor=str(anchor), worktree_root=str(cwd.parent))},
    )
    monkeypatch.setattr(config, "project_dir", lambda name=None: tmp_path)
    monkeypatch.setattr(config, "load_config", lambda **kw: repo_config)
    monkeypatch.setattr(config, "load_project_config", lambda name, **kw: repo_config)
    monkeypatch.setattr(config_authority, "load_project_authority_config", lambda name, **kw: repo_config)
    config.set_active_project("example")
    tracking.create_new_record(
        wt_id, f"worktree/{wt_id}", str(cwd), "example", "test", platform, tmp_tracking_dir,
    )
    monkeypatch.setattr(cli, "_activate_project_for_path", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_spawn_status_updater", lambda *a: None)
    monkeypatch.setattr("agent_worktrees.worktree_trust.ensure_record_trusted", lambda record: False)
    return wt_id, cwd, tmp_tracking_dir / f"{wt_id}.yaml"


def _start(cwd: Path, **kwargs: Any) -> argparse.Namespace:
    payload = _payload(42)
    payload.update(sessionId="starting", cwd=str(cwd), source="new")
    return argparse.Namespace(hook_payload=payload, resident_environment=True, **kwargs)


@pytest.mark.parametrize("head_state", ["live", "dead", "vacant", "yielded-pending"])
def test_prompt_start_preserves_worktree_bytes_and_read_only_context(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    head_state: str,
) -> None:
    wt_id, cwd, path = checkout
    head = "head-live" if head_state == "live" else "predecessor"
    if head_state != "vacant":
        tracking_session_registry.register_session(wt_id, head)
    if head_state == "yielded-pending":
        tracking_lifecycle.open_handoff(tracking.load_record(path), head, "handoff-token")
    before = path.read_bytes()
    session_dir = tmp_session_state_dir / "starting"
    session_dir.mkdir()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])
    monkeypatch.setattr(liveness, "session_liveness", lambda sid: "live" if head_state == "live" else "dead")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("prompt registration must not run worktree write paths")

    monkeypatch.setattr(cli, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(cli, "_ensure_status_monitor", unexpected)
    monkeypatch.setattr(cli, "_spawn_status_updater", unexpected)
    monkeypatch.setattr(cli, "_adopt_linked_worktree", unexpected)
    monkeypatch.setattr(profile_assignment, "bind", unexpected)
    monkeypatch.setattr(profile_assignment, "maintain", unexpected)
    assert cli.cmd_register_session(_start(cwd, emit_context=True)) == 0
    assert path.read_bytes() == before
    assert not (session_dir / "worktree-binding.json").exists()
    message = json.loads(capsys.readouterr().out)["additionalContext"]
    assert f"id={wt_id}" in message
    assert "did not register against the worktree or claim its head" in message


def test_prompt_start_does_not_adopt_an_untracked_checkout(
    checkout: tuple[str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, cwd, _ = checkout
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "--prompt=probe"])

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("prompt start must not adopt a checkout")

    monkeypatch.setattr(cli, "_adopt_linked_worktree", unexpected)
    assert cli.cmd_register_session(_start(cwd.parent / "untracked", emit_context=True)) == 0
    assert json.loads(capsys.readouterr().out) == {}


@pytest.mark.parametrize("mode", [
    "bind", "programmatic", "handoff", "candidate", "interactive", "prompt-with-interactive", "prompt-with-acp",
])
def test_prompt_guard_does_not_block_authorized_registration(
    checkout: tuple[str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    wt_id, cwd, path = checkout
    argv = {
        "interactive": ["copilot", "--interactive", "seed"],
        "prompt-with-interactive": ["copilot", "--prompt", "do it", "--interactive", "seed"],
        "prompt-with-acp": ["copilot", "--prompt", "do it", "--acp"],
    }.get(mode, ["copilot", "-p", "probe"])
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: argv)
    if mode in {"handoff", "candidate"}:
        tracking_session_registry.register_session(wt_id, "predecessor")
        tracking_lifecycle.open_handoff(tracking.load_record(path), "predecessor", "handoff-token")
    args = _start(cwd)
    if mode == "handoff":
        args.handoff_token = "handoff-token"
    if mode == "candidate":
        args.handoff_candidate_token = "handoff-token"
    if mode == "programmatic":
        args.source = "bind"
    if mode == "bind":
        assert cli.cmd_bind_session(argparse.Namespace(session_id="starting", worktree_id=wt_id, pid=42)) == 0
    else:
        assert cli.cmd_register_session(args) == 0
    record = tracking.load_record(path)
    assert record.session_entry("starting") is not None
    if mode == "candidate":
        assert record.resolved_head_session is None
        assert record.handoffs[0].state == "pending"
        assert record.handoffs[0].candidate == "starting"
    else:
        assert record.resolved_head_session == "starting"
        if mode == "handoff":
            assert record.handoffs[0].state == "linked"


@pytest.mark.parametrize("phase", ["after-hook-live", "after-prompt-exit", "before-hook-marker-live"])
def test_resident_reconciler_and_backfill_preserve_vacant_worktree_for_prompt_sessions(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from agent_worktrees import session_backfill, session_catalog

    wt_id, cwd, path = checkout
    before = path.read_bytes()
    session_dir = tmp_session_state_dir / "prompt-sid"
    session_dir.mkdir()
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        f"cwd: {json.dumps(str(cwd))}\ncreated_at: '2026-12-26T10:00:00Z'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])

    if phase != "before-hook-marker-live":
        payload = _payload(42)
        payload.update(sessionId="prompt-sid", cwd=str(cwd), source="new")
        assert cli.cmd_register_session(
            argparse.Namespace(hook_payload=payload, resident_environment=True, emit_context=False),
        ) == 0
        assert liveness.is_marked_non_interactive_prompt(session_dir)

    live_pid = 42 if phase != "after-prompt-exit" else None
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: live_pid)
    if phase == "after-prompt-exit":
        # After exit, process argv is unavailable; reconciliation must rely on the persisted marker.
        monkeypatch.setattr(liveness, "_process_argv", lambda pid: None)

    reconciler = session_catalog.ResidentSessionReconciler()
    reconciler._paths[session_catalog._path_key(str(cwd))] = ("example", wt_id, path, str(cwd))
    observation = session_catalog._session_observation(session_dir)
    assert observation is not None
    outcome = reconciler._reconcile_session(observation)
    assert outcome["registered"] == 0
    assert path.read_bytes() == before
    record = tracking.load_record(path)
    assert record.sessions == []
    assert record.resolved_head_session is None
    assert liveness.is_marked_non_interactive_prompt(session_dir)

    if phase == "before-hook-marker-live":
        # Once the catalog saw the live prompt and persisted its marker, a later sweep
        # after the prompt exits must still skip registration without re-probing argv.
        monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: None)
        monkeypatch.setattr(liveness, "_process_argv", lambda pid: pytest.fail("must not probe after marker"))
        outcome_after_exit = reconciler._reconcile_session(observation)
        assert outcome_after_exit["registered"] == 0
        assert path.read_bytes() == before
        assert tracking.load_record(path).resolved_head_session is None

    assert session_backfill.backfill_sessions([record], strict=False) == {}
    assert session_backfill.backfill_sessions([record], strict=True) == {}


def test_reconciler_classifies_prompt_outside_record_lock(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_worktrees import session_catalog

    wt_id, cwd, path = checkout
    session_dir = tmp_session_state_dir / "prompt-lock-order"
    session_dir.mkdir()
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        f"cwd: {json.dumps(str(cwd))}\ncreated_at: '2026-12-26T10:00:00Z'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: 42)
    key = os.path.normcase(os.path.abspath(path))
    probes = 0

    def observe_outside_lock(pid: int) -> list[str]:
        nonlocal probes
        probes += 1
        assert tracking._thread_sidecar_counts().get(key, 0) == 0
        return ["copilot", "-p", "probe"]

    monkeypatch.setattr(liveness, "_process_argv", observe_outside_lock)
    monkeypatch.setattr(
        liveness,
        "session_is_non_interactive_prompt",
        lambda *a, **kw: pytest.fail("must reuse live_pid without rescanning session locks"),
    )

    reconciler = session_catalog.ResidentSessionReconciler()
    reconciler._paths[session_catalog._path_key(str(cwd))] = ("example", wt_id, path, str(cwd))
    observation = session_catalog._session_observation(session_dir)
    assert observation is not None
    assert reconciler._reconcile_session(observation)["registered"] == 0
    assert probes == 1
    assert reconciler._reconcile_session(observation)["registered"] == 0
    assert probes == 1


@pytest.mark.parametrize("transition", ["bind", "interactive-resume", "handoff"])
def test_authorized_registration_clears_non_interactive_marker_for_backfill(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    from agent_worktrees import session_backfill, session_catalog

    wt_id, cwd, path = checkout
    session_dir = tmp_session_state_dir / "starting"
    session_dir.mkdir()
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        f"cwd: {json.dumps(str(cwd))}\nupdated_at: '2026-12-26T10:00:00Z'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])

    assert cli.cmd_register_session(_start(cwd)) == 0
    assert liveness.is_marked_non_interactive_prompt(session_dir)
    assert tracking.load_record(path).resolved_head_session is None

    if transition == "bind":
        assert cli.cmd_bind_session(argparse.Namespace(session_id="starting", worktree_id=wt_id, pid=42)) == 0
    elif transition == "interactive-resume":
        monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "--resume", "starting"])
        assert cli.cmd_register_session(_start(cwd)) == 0
    else:
        tracking_session_registry.register_session(wt_id, "predecessor")
        tracking_lifecycle.open_handoff(tracking.load_record(path), "predecessor", "handoff-token")
        assert cli.cmd_register_session(_start(cwd, handoff_token="handoff-token")) == 0

    assert not liveness.is_marked_non_interactive_prompt(session_dir)
    assert liveness.is_authorized_prompt_session(session_dir)
    assert tracking.load_record(path).resolved_head_session == "starting"

    # A subsequent resident sweep while the authorized process still carries -p in argv
    # must not recreate the opt-out marker or exclude the session from backfill.
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: 42)
    reconciler = session_catalog.ResidentSessionReconciler()
    reconciler._paths[session_catalog._path_key(str(cwd))] = ("example", wt_id, path, str(cwd))
    observation = session_catalog._session_observation(session_dir)
    assert observation is not None
    reconciler._reconcile_session(observation)
    assert not liveness.is_marked_non_interactive_prompt(session_dir)

    empty_view = tracking.load_record(path)
    empty_view.sessions = []
    assert session_backfill.backfill_sessions([empty_view], strict=False) == {wt_id: ["starting"]}
    assert session_backfill.backfill_sessions([empty_view], strict=True) == {wt_id: ["starting"]}


def test_backfill_excludes_unmarked_live_prompt_and_preserves_authorized_live_prompt(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import session_backfill

    wt_id, cwd, path = checkout
    session_dir = tmp_session_state_dir / "live-unmarked"
    session_dir.mkdir()
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        f"cwd: {json.dumps(str(cwd))}\nupdated_at: '2026-12-26T10:00:00Z'\n",
        encoding="utf-8",
    )
    (session_dir / "inuse.42.lock").touch()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "123")
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: True)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])

    # Before either the hook or catalog writes any marker, both backfill modes exclude it.
    assert not (session_dir / liveness.NON_INTERACTIVE_PROMPT_MARKER).exists()
    empty_view = tracking.load_record(path)
    assert session_backfill.backfill_sessions([empty_view], strict=False) == {}
    assert session_backfill.backfill_sessions([empty_view], strict=True) == {}

    # Once explicitly authorized via bind-session, both backfill modes preserve it even
    # while the same live -p process still holds inuse.42.lock.
    assert cli.cmd_bind_session(argparse.Namespace(session_id="live-unmarked", worktree_id=wt_id, pid=42)) == 0
    assert liveness.is_authorized_prompt_session(session_dir)
    rebuilt = tracking.load_record(path)
    rebuilt.sessions = []
    assert session_backfill.backfill_sessions([rebuilt], strict=False) == {wt_id: ["live-unmarked"]}
    assert session_backfill.backfill_sessions([rebuilt], strict=True) == {wt_id: ["live-unmarked"]}


def test_bind_interleaved_before_reconciler_lock_is_never_overwritten_by_stale_marker(
    checkout: tuple[str, Path, Path],
    tmp_session_state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import session_backfill, session_catalog

    wt_id, cwd, path = checkout
    session_dir = tmp_session_state_dir / "interleaved"
    session_dir.mkdir()
    (session_dir / "events.jsonl").write_text("", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        f"cwd: {json.dumps(str(cwd))}\nupdated_at: '2026-12-26T10:00:00Z'\n",
        encoding="utf-8",
    )
    (session_dir / "inuse.42.lock").touch()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(locks, "process_start_time", lambda pid: "123")
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: True)
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: 42)
    monkeypatch.setattr(liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"])

    original_probe = liveness.pid_is_non_interactive_prompt
    interleaved_once = False

    def probe_then_bind(pid: int) -> bool:
        nonlocal interleaved_once
        result = original_probe(pid)
        if not interleaved_once:
            interleaved_once = True
            # Simulate an authorized bind completing after the sweep probes argv
            # and before the sweep acquires _RecordLock.
            assert cli.cmd_bind_session(
                argparse.Namespace(session_id="interleaved", worktree_id=wt_id, pid=42),
            ) == 0
        return result

    monkeypatch.setattr(liveness, "pid_is_non_interactive_prompt", probe_then_bind)
    reconciler = session_catalog.ResidentSessionReconciler()
    reconciler._paths[session_catalog._path_key(str(cwd))] = ("example", wt_id, path, str(cwd))
    observation = session_catalog._session_observation(session_dir)
    assert observation is not None
    reconciler._reconcile_session(observation)

    assert interleaved_once
    assert not liveness.is_marked_non_interactive_prompt(session_dir)
    assert liveness.is_authorized_prompt_session(session_dir)
    record = tracking.load_record(path)
    assert record.resolved_head_session == "interleaved"
    rebuilt = tracking.load_record(path)
    rebuilt.sessions = []
    assert session_backfill.backfill_sessions([rebuilt], strict=False) == {wt_id: ["interleaved"]}
    assert session_backfill.backfill_sessions([rebuilt], strict=True) == {wt_id: ["interleaved"]}
