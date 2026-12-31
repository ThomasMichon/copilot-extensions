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
    config_authority,
    context_cli,
    launch_seed_state,
    native_lifecycle_source,
    output,
    procs,
    related,
    session_binding_cli,
    session_guidance_refresh,
    sessions,
    tracking,
    tracking_write,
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


def test_refresh_preserves_ready_payload_catalog_under_installed_wheel_layout(
    unpaired_with_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = unpaired_with_session
    with output.capture_json_output():
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair",
            "--worktree-id", fx.record.worktree_id,
            "--apply",
            "--creation-nonce", fx.record.creation_nonce,
            "--json",
        ])
    assert code == 0

    # Seed existing guidance with a real, ready payload command catalog (as written at sessionStart).
    ready_payload = {
        "schema": "copilot-extensions.session-command-catalog",
        "version": 1,
        "plugin": "agent-worktrees",
        "payload": {"provenance": "payload-local"},
        "commands": [
            {
                "id": "agent-worktrees",
                "argv": ["/installed-plugins/agent-worktrees/bin/payload/agent-worktrees"],
                "shell": "direct",
                "purpose": "Manage worktrees",
                "availability": "ready",
            }
        ],
        "binding": {"status": "selected", "version": 1},
        "residentControl": {"version": 1, "pluginId": "agent-worktrees"},
    }
    ts_ms = int(time.time() * 1000) + 10_000
    marker = json.dumps({"launchKey": "b" * 64, "timestamp": ts_ms})
    fx.guidance_path.write_text(
        "# Agent Worktrees session guidance\n\n"
        "## agent-worktrees session command catalog\n\n"
        "Invoke `agent-worktrees` directly on `PATH`.\n\n"
        f"```json\n{json.dumps(ready_payload, sort_keys=True)}\n```\n\n"
        f"Checkout: repo=harness; id={fx.record.worktree_id}; role=unpaired.\n"
        f"\n<!-- agent-worktrees:session-guidance {marker} -->\n",
        encoding="utf-8",
        newline="\n",
    )

    # Simulate an installed-wheel hook_client whose _runtime_assets lacks bin/payload/.
    real_hook_client = core._load_hook_client_module()
    assert real_hook_client is not None
    unbundled_catalog = {
        "schema": "copilot-extensions.session-command-catalog",
        "version": 1,
        "plugin": "agent-worktrees",
        "payload": {"provenance": "payload-local"},
        "commands": [
            {
                "id": "agent-worktrees",
                "argv": ["/site-packages/agent_worktrees/_runtime_assets/bin/payload/agent-worktrees"],
                "shell": "direct",
                "purpose": "Manage worktrees",
                "availability": "unavailable",
            }
        ],
        "binding": {"status": "unresolved", "version": 1},
    }
    real_enrich = real_hook_client._enrich_session_payload

    def _wheel_enrich(payload: dict[str, Any]) -> dict[str, Any]:
        enriched = dict(real_enrich(payload))
        meta = dict(enriched.get("_agentWorktrees") or {})
        meta["commandCatalog"] = (
            "## agent-worktrees session command catalog\n\n"
            "Invoke `agent-worktrees` directly on `PATH`.\n\n"
            f"```json\n{json.dumps(unbundled_catalog, sort_keys=True)}\n```"
        )
        enriched["_agentWorktrees"] = meta
        return enriched

    monkeypatch.setattr(real_hook_client, "_enrich_session_payload", _wheel_enrich)
    monkeypatch.setattr(core, "_load_hook_client_module", lambda: real_hook_client)

    config = cfg.load_config(include_control_plane_related_pr=False)
    record = tracking.load_record(fx.record.yaml_path)
    assert session_guidance_refresh.refresh_session_guidance(
        config, record, fx.session_id, source="repair-pair",
    ) is True

    after_text = fx.guidance_path.read_text(encoding="utf-8")
    assert "/installed-plugins/agent-worktrees/bin/payload/agent-worktrees" in after_text
    assert '"availability": "ready"' in after_text
    assert "_runtime_assets/bin/payload" not in after_text
    assert '"residentControl"' in after_text
    assert "role=harness" in after_text
    assert f"KnowledgePair: role=knowledge; id={fx.record.worktree_id}-k;" in after_text


def test_batch_refresh_resolves_active_plugin_graph_once_across_multiple_sessions(
    unpaired_with_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = unpaired_with_session
    second_id = "sess-repair-4444-5555-6666"
    record = tracking.load_record(fx.record.yaml_path)
    if record.sessions is None:
        record.sessions = []
    record.sessions.append(
        tracking.SessionEntry(
            session_id=second_id,
            started_at="2026-12-23T00:01:00+00:00",
            state="active",
        )
    )
    tracking.save_record(record)
    _seed_stale_guidance(fx.copilot_home, second_id, record.worktree_id, fx.initial_ts)

    monkeypatch.delenv(related.INSTALLED_PLUGINS_ENV, raising=False)
    scan_calls = 0
    real_resolve = related.resolve_active_plugins

    def _counting_resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal scan_calls
        scan_calls += 1
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(related, "resolve_active_plugins", _counting_resolve)

    config = cfg.load_config(include_control_plane_related_pr=False)
    refreshed = session_guidance_refresh.refresh_worktree_session_guidance(
        config, record, source="repair-pair",
    )
    assert refreshed == [fx.session_id, second_id]
    assert scan_calls == 1


def test_source_bound_resume_corroborates_native_pid_and_refuses_uncorroborated(
    unpaired_with_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fx = unpaired_with_session
    with output.capture_json_output():
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair",
            "--worktree-id", fx.record.worktree_id,
            "--apply",
            "--creation-nonce", fx.record.creation_nonce,
            "--json",
        ])
    assert code == 0

    # Add an existing source-bound activation so tracking_session_registration_write enforces source checks.
    record = tracking.load_record(fx.record.yaml_path)
    entry = record.session_entry(fx.session_id)
    assert entry is not None
    entry.activations.append(
        tracking.SessionActivation(
            ordinal=1,
            started_at="2026-12-23T00:00:00+00:00",
            start_recorded_at="2026-12-23T00:00:00+00:00",
            start_source="hook:startup",
            ended_at="2026-12-23T00:10:00+00:00",
            source_identity="src-prior-activation",
        )
    )
    tracking.save_record(record)

    stale_ts = int(time.time() * 1000) + 20_000
    _seed_stale_guidance(fx.copilot_home, fx.session_id, fx.record.worktree_id, stale_ts)

    monkeypatch.setattr(session_binding_cli, "_spawn_status_updater", lambda *_a, **_k: None)
    monkeypatch.setattr(
        session_binding_cli, "_register_manager_owned_monitor_session", lambda *_a, **_k: True,
    )
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a, **_k: None)
    monkeypatch.setattr(
        config_authority, "require_registration_record_mutation", lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        tracking_write, "read_lock_data", lambda *_a, **_k: None, raising=False,
    )
    monkeypatch.setattr(native_lifecycle_source, "start_identity", lambda *_a, **_k: None)

    def _make_args(pid: int | None) -> argparse.Namespace:
        return argparse.Namespace(
            worktree_id=fx.record.worktree_id,
            session_id=fx.session_id,
            cwd=fx.record.worktree_path,
            stdin=False,
            pid=pid,
            pane=None,
            launch_id=None,
            assignment_token=None,
            emit_context=False,
            handoff_token=None,
            handoff_candidate_token=None,
            hook_payload=None,
            resident_environment=False,
        )

    # 1. Uncorroborated PID must be refused by real registration handler without weakening source checks.
    capsys.readouterr()
    monkeypatch.setattr(native_lifecycle_source, "retained_start_identity", lambda *_a, **_k: None)
    assert session_binding_cli.cmd_register_session(_make_args(99999)) == 1
    captured_out = capsys.readouterr()
    assert "Registration source is unavailable or superseded" in (captured_out.out + captured_out.err)
    assert "role=unpaired" in fx.guidance_path.read_text(encoding="utf-8")

    # 2. Corroborated native PID succeeds through real registration handler and refreshes guidance.
    monkeypatch.setattr(
        native_lifecycle_source,
        "retained_start_identity",
        lambda sid, pid: "src-corroborated-resume" if sid == fx.session_id and pid == 4242 else None,
    )
    assert session_binding_cli.cmd_register_session(_make_args(4242)) == 0
    after_text = fx.guidance_path.read_text(encoding="utf-8")
    assert "role=harness" in after_text
    assert f"KnowledgePair: role=knowledge; id={fx.record.worktree_id}-k;" in after_text
    assert _marker_timestamp(after_text) > stale_ts
    updated = tracking.load_record(fx.record.yaml_path)
    updated_entry = updated.session_entry(fx.session_id)
    assert updated_entry is not None
    assert any(act.source_identity == "src-corroborated-resume" for act in updated_entry.activations)
