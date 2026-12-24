"""Tests for refreshing exact-session guidance after knowledge repair-pair and resume."""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import test_creation_tail_repair as fixture_source

from agent_worktrees import (
    __main__ as core,
    config as cfg,
    context_cli,
    launch_seed_state,
    output,
    procs,
    session_binding_cli,
    session_guidance_refresh,
    sessions,
    tracking,
    worktree_trust,
)

_creation_anchor_seed = fixture_source._creation_anchor_seed

_MARKER_RE = re.compile(
    r"\n<!-- agent-worktrees:session-guidance (\{[^\r\n]*\}) -->\n?$",
)


def _marker_timestamp(content: str) -> int:
    match = _MARKER_RE.search(content)
    assert match is not None, f"missing session-guidance marker in:\n{content}"
    data = json.loads(match.group(1))
    assert isinstance(data["timestamp"], (int, float))
    return int(data["timestamp"])


def _seed_stale_guidance(copilot_home: Path, session_id: str, worktree_id: str, ts_ms: int) -> Path:
    target = (
        copilot_home
        / "session-state"
        / session_id
        / "instructions"
        / "agent-worktrees"
        / "session-guidance.instructions.md"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    marker = json.dumps({"launchKey": "a" * 64, "timestamp": ts_ms})
    target.write_text(
        "# Agent Worktrees session guidance\n\n"
        f"Checkout: repo=harness; id={worktree_id}; role=unpaired; kind=worktree; "
        "status=active; writable=true; locus=local; delegate=none; path=/stale.\n"
        "State: source=knowledge_repo; repo=knowledge; status=ready; path=/anchor. "
        f"Pair: unavailable (worktree '{worktree_id}' is not paired).\n"
        f"\n<!-- agent-worktrees:session-guidance {marker} -->\n",
        encoding="utf-8",
        newline="\n",
    )
    return target


@pytest.fixture
def unpaired_with_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _creation_anchor_seed: Path,
) -> SimpleNamespace:
    build = cast(Callable[..., SimpleNamespace], fixture_source._creation_fixture)
    fixture = build(tmp_path, monkeypatch, anchor_seed=_creation_anchor_seed)
    for anchor in fixture.anchors.values():
        exclude = anchor / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write("\n.github/copilot/settings.local.json\n")
    launch_seed_state.take(fixture.record.yaml_path, seed_id=fixture.seed.seed_id)
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "processes_with_cwd_under", lambda *args, **kwargs: [])

    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    session_id = "sess-repair-1111-2222-3333"
    record = tracking.load_record(fixture.record.yaml_path)
    if record.sessions is None:
        record.sessions = []
    record.sessions.append(
        tracking.SessionEntry(
            session_id=session_id,
            started_at="2026-12-23T00:00:00+00:00",
            state="active",
        )
    )
    record.head_session = session_id
    tracking.save_record(record)

    initial_ts = int(time.time() * 1000) - 5_000
    guidance_path = _seed_stale_guidance(copilot_home, session_id, record.worktree_id, initial_ts)
    fixture.copilot_home = copilot_home
    fixture.session_id = session_id
    fixture.guidance_path = guidance_path
    fixture.initial_ts = initial_ts
    return fixture


def test_repair_pair_dry_run_preserves_guidance_and_apply_refreshes_immediately(
    unpaired_with_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = unpaired_with_session
    before_text = fx.guidance_path.read_text(encoding="utf-8")
    assert "role=unpaired" in before_text
    assert "Pair: unavailable" in before_text

    # Verify tracking-record lock is already released when guidance refresh runs.
    lock_released_during_refresh: list[bool] = []
    real_refresh = session_guidance_refresh.refresh_worktree_session_guidance

    def _spy_refresh(
        config: cfg.Config, record: tracking.WorktreeRecord, **kw: Any,
    ) -> list[str]:
        acquired: list[bool] = []

        def _probe_from_other_thread() -> None:
            with tracking._RecordLock(
                fx.record.yaml_path, blocking=False, require_sidecar=True,
            ) as guard:
                acquired.append(guard.acquired)

        probe = threading.Thread(target=_probe_from_other_thread)
        probe.start()
        probe.join(timeout=5.0)
        lock_released_during_refresh.extend(acquired)
        return real_refresh(config, record, **kw)

    monkeypatch.setattr(
        session_guidance_refresh, "refresh_worktree_session_guidance", _spy_refresh,
    )

    # Dry-run must not mutate session guidance.
    with output.capture_json_output() as stream:
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair", "--worktree-id", fx.record.worktree_id, "--json",
        ])
    assert code == 0
    dry_report = json.loads(stream.getvalue())
    assert dry_report["applied"] is False
    assert fx.guidance_path.read_text(encoding="utf-8") == before_text

    # --apply repairs the pair and immediately refreshes session guidance.
    with output.capture_json_output() as stream:
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair",
            "--worktree-id", fx.record.worktree_id,
            "--apply",
            "--creation-nonce", fx.record.creation_nonce,
            "--json",
        ])
    assert code == 0
    apply_report = json.loads(stream.getvalue())
    assert apply_report["applied"] is True
    assert apply_report["refreshed_sessions"] == [fx.session_id]
    assert lock_released_during_refresh == [True]

    after_text = fx.guidance_path.read_text(encoding="utf-8")
    assert "role=harness" in after_text
    assert "role=unpaired" not in after_text
    assert f"KnowledgePair: role=knowledge; id={fx.record.worktree_id}-k;" in after_text
    assert "Pair: unavailable" not in after_text
    refreshed_ts = _marker_timestamp(after_text)
    assert refreshed_ts > fx.initial_ts

    # A subsequent Copilot sessionStart with a newer millisecond timestamp can still update it.
    hook_client = core._load_hook_client_module()
    assert hook_client is not None
    later_payload: dict[str, Any] = {
        "sessionId": fx.session_id,
        "cwd": fx.record.worktree_path,
        "source": "resume",
        "timestamp": refreshed_ts + 500,
    }
    assert hook_client._write_session_guidance(
        later_payload,
        decision_context="[agent-worktrees] Resumed session launch.",
        claim_launch=True,
    ) is True
    later_text = fx.guidance_path.read_text(encoding="utf-8")
    assert _marker_timestamp(later_text) == refreshed_ts + 500


def test_direct_register_session_on_resume_refreshes_stale_session_guidance(
    unpaired_with_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = unpaired_with_session
    # Apply pair recovery first so the worktree record is paired.
    with output.capture_json_output():
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair",
            "--worktree-id", fx.record.worktree_id,
            "--apply",
            "--creation-nonce", fx.record.creation_nonce,
            "--json",
        ])
    assert code == 0

    # Simulate a pre-repair stale guidance file left on disk before ACP resume.
    stale_ts = int(time.time() * 1000) + 60_000  # even if stale marker is slightly ahead of clock
    _seed_stale_guidance(fx.copilot_home, fx.session_id, fx.record.worktree_id, stale_ts)
    assert "role=unpaired" in fx.guidance_path.read_text(encoding="utf-8")

    monkeypatch.setattr(session_binding_cli, "_spawn_status_updater", lambda *_a, **_k: None)
    monkeypatch.setattr(
        session_binding_cli, "_register_manager_owned_monitor_session", lambda *_a, **_k: True,
    )
    monkeypatch.setattr(tracking, "register_session", lambda *_a, **_k: None)
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a, **_k: None)

    args = argparse.Namespace(
        worktree_id=fx.record.worktree_id,
        session_id=fx.session_id,
        cwd=fx.record.worktree_path,
        stdin=False,
        pid=4242,
        pane=None,
        launch_id=None,
        assignment_token=None,
        emit_context=False,
        handoff_token=None,
        handoff_candidate_token=None,
        hook_payload=None,
        resident_environment=False,
    )
    assert session_binding_cli.cmd_register_session(args) == 0

    after_text = fx.guidance_path.read_text(encoding="utf-8")
    assert "role=harness" in after_text
    assert f"KnowledgePair: role=knowledge; id={fx.record.worktree_id}-k;" in after_text
    assert "Pair: unavailable" not in after_text
    assert _marker_timestamp(after_text) > stale_ts


def test_refresh_skips_missing_session_state_directory_without_creating_it(
    unpaired_with_session: SimpleNamespace,
) -> None:
    fx = unpaired_with_session
    config = cfg.load_config(include_control_plane_related_pr=False)
    record = tracking.load_record(fx.record.yaml_path)
    missing_id = "sess-does-not-exist-9999"

    assert session_guidance_refresh.refresh_session_guidance(
        config, record, missing_id, source="repair-pair",
    ) is False
    assert not (fx.copilot_home / "session-state" / missing_id).exists()
