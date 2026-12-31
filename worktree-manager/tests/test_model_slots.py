"""Tests for consumer-harness semantic model slots, role models, and CLI/remote forwarding."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from textual.app import App  # type: ignore[import-not-found]
from textual.widgets import RadioSet  # type: ignore[import-not-found]
from worktree_manager import (
    engine_client,
    launch_confirmation,
    machine_roster,
    manager_config,
    model_slots,
    remote_terminal_launch,
)
from worktree_manager.production_picker import context, project_config
from worktree_manager.production_picker.picker_tui.engine_dialogs import ScopeDlgScreen
from worktree_manager.production_picker.picker_tui.engine_focus import FocusGroup

_SAMPLE_CATALOG = (
    '[[model_slots]]\n'
    'id = "gpt-sol-high"\n'
    'label = "GPT 6.2 Sol (High)"\n'
    'model = "gpt-6.2-sol"\n'
    'reasoning_effort = "high"\n'
    'context_tier = "long_context"\n'
    '\n'
    '[[model_slots]]\n'
    'id = "claude-sonnet-high"\n'
    'label = "Claude Sonnet 5.5 (High)"\n'
    'model = "claude-sonnet-5.5"\n'
    'reasoning_effort = "high"\n'
    'context_tier = "long_context"\n'
    '\n'
    '[[model_slots]]\n'
    'id = "gpt-astra-high"\n'
    'label = "GPT 6.3 Astra (High)"\n'
    'model = "gpt-6.3-astra"\n'
    'reasoning_effort = "high"\n'
    'context_tier = "long_context"\n'
    '\n'
    '[[model_slots]]\n'
    'id = "copilot-fusion-max"\n'
    'label = "Copilot Fusion Max"\n'
    'model = "auto"\n'
    'fusion_tier = "max"\n'
    'context_tier = "long_context"\n'
    '\n'
    '[role_models]\n'
    'fleet-monitor = "claude-sonnet-high"\n'
)


def _write_harness_catalog(repo_root: Path, body: str = _SAMPLE_CATALOG) -> Path:
    path = model_slots.harness_model_slots_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _isolated_manager_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    manager_root = tmp_path / "manager"
    manager_root.mkdir()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(manager_root))
    monkeypatch.setattr(project_config, "_repo_dir", lambda _project: str(repo_root))
    context.set_project("demo")
    yield repo_root
    context.reset()


def test_default_model_slots_are_empty_until_consumer_harness_declares_them(
    _isolated_manager_root: Path, tmp_path: Path,
) -> None:
    assert model_slots.DEFAULT_MODEL_SLOTS == ()
    assert model_slots.configured_model_slots(project="demo") == ()
    assert model_slots.resolve_slot("default", project="demo") is None
    # User-local ~/.worktree-manager/config.toml never populates model slots.
    (tmp_path / "manager" / "config.toml").write_text(_SAMPLE_CATALOG, encoding="utf-8")
    manager_config.load_config(tmp_path / "manager")
    assert model_slots.configured_model_slots(project="demo") == ()
    with pytest.raises(ValueError, match="unknown model slot"):
        model_slots.resolve_slot("gpt-sol-high", project="demo")


def test_consumer_harness_catalog_loads_slots_and_role_models(
    _isolated_manager_root: Path,
) -> None:
    _write_harness_catalog(_isolated_manager_root)
    slots = model_slots.configured_model_slots(project="demo")
    ids = [slot.id for slot in slots]
    assert ids == [
        "gpt-sol-high",
        "claude-sonnet-high",
        "gpt-astra-high",
        "copilot-fusion-max",
    ]
    by_id = {slot.id: slot for slot in slots}
    assert by_id["claude-sonnet-high"].copilot_args() == (
        "--model", "claude-sonnet-5.5", "--reasoning-effort", "high", "--context", "long_context",
    )
    assert by_id["copilot-fusion-max"].copilot_args() == (
        "--model", "auto", "--fusion-tier", "max", "--context", "long_context",
    )
    assert model_slots.configured_role_models(project="demo") == {
        "fleet-monitor": "claude-sonnet-high",
    }
    role_slot = model_slots.resolve_role_slot("fleet-monitor", project="demo")
    assert role_slot is not None and role_slot.model == "claude-sonnet-5.5"
    assert model_slots.resolve_role_slot("unlisted-role", project="demo") is None


@pytest.mark.parametrize(
    "toml_body",
    [
        '[[model_slots]]\nid = "default"\nlabel = "Bad"\nmodel = "x"\n',
        (
            '[[model_slots]]\nid = "dup"\nlabel = "A"\nmodel = "x"\n'
            '[[model_slots]]\nid = "dup"\nlabel = "B"\nmodel = "y"\n'
        ),
        '[[model_slots]]\nid = "flag"\nlabel = "Bad"\nmodel = "--acp"\n',
        '[[model_slots]]\nid = "extra"\nlabel = "Bad"\nmodel = "x"\nunknown = "y"\n',
        '[role_models]\nfleet-monitor = "missing-slot"\n',
        '[unknown_section]\nfoo = "bar"\n',
    ],
)
def test_invalid_harness_model_slots_catalog_rejected(
    _isolated_manager_root: Path, toml_body: str,
) -> None:
    _write_harness_catalog(_isolated_manager_root, toml_body)
    with pytest.raises((TypeError, ValueError)):
        model_slots.load_harness_model_catalog(_isolated_manager_root)


def test_new_worktree_dialog_selects_slot_and_records_decision(
    _isolated_manager_root: Path,
) -> None:
    _write_harness_catalog(_isolated_manager_root)

    async def run() -> None:
        dlg: dict[str, Any] = {
            "target": ("target", "Win"),
            "section": 1,
            "opts": [{"label": "No Mux", "on": False}],
        }
        dialog = ScopeDlgScreen(
            dlg, show_prompt=True, launch_local=True, journal_enabled=False,
        )
        outcomes: list[bool] = []
        app: App[None] = App()
        async with app.run_test() as pilot:
            app.push_screen(dialog, outcomes.append)
            await pilot.pause()
            radio = dialog.query_one("#scope-model", RadioSet)
            # Index 0 = Default; index 3 = GPT 6.3 Astra (High) (3rd harness slot).
            radio._nodes[3].value = True
            await pilot.pause()
            dialog.on_focus_group_activated(
                FocusGroup.Activated(dialog.query_one(FocusGroup), 0, "confirm"),
            )
            await pilot.pause()
        assert outcomes == [True]
        assert dialog.launch_decision is not None
        opts = dialog.launch_decision["options"]
        assert opts["model_slot"] == "gpt-astra-high"
        assert opts["copilot_args"] == [
            "--model", "gpt-6.3-astra",
            "--reasoning-effort", "high",
            "--context", "long_context",
        ]

    asyncio.run(run())


def test_new_decision_omits_model_fields_on_default_slot() -> None:
    dlg = {"target": ("m", "Win"), "opts": [{"label": "No Mux", "on": False}]}
    dec = launch_confirmation.new_decision(dlg, "", is_local=True)
    assert "model_slot" not in dec["options"]
    assert "copilot_args" not in dec["options"]


def test_manager_new_worktree_dispatch_retains_selected_model_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as manager, picker_app

    calls: list[picker_app.LaunchRequest] = []

    def launch(request: picker_app.LaunchRequest) -> int:
        calls.append(request)
        return 0

    monkeypatch.setattr(manager, "_run_launch", launch)
    assert manager._run_production_picker("demo", initial_decision={
        "action": "new", "project": "demo", "is_local": True,
        "options": {
            "model_slot": "fixture-slot", "copilot_args": ["--model", "example-model"],
        },
    }) == 0
    assert len(calls) == 1
    assert calls[0].model_slot == "fixture-slot"
    assert calls[0].copilot_args == ("--model", "example-model")


def test_resolve_launch_plan_forwards_model_slot_to_engine(
    _isolated_manager_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_harness_catalog(_isolated_manager_root)
    captured: list[list[str]] = []

    def fake_run_json(project: str, args: list[str], **_kwargs: Any) -> dict[str, Any]:
        if args[:2] == ["policy", "require"]:
            return {"ok": True}
        captured.append(list(args))
        return {"action": "exec", "cmd": ["copilot"], "work_dir": "/tmp/wt", "env": {}}

    monkeypatch.setattr(engine_client, "run_json", fake_run_json)
    monkeypatch.setattr(
        "worktree_manager.hosting_admission.require_owner_hosting",
        lambda *_a, **_kw: None,
    )

    plan = engine_client.resolve_launch_plan("demo", new=True, model_slot="claude-sonnet-high")
    assert plan.is_exec
    assert captured == [[
        "resolve", "--json", "--new", "--",
        "--model", "claude-sonnet-5.5", "--reasoning-effort", "high", "--context", "long_context",
    ]]


def test_remote_terminal_launch_forwards_copilot_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        machine_roster,
        "selected_entries",
        lambda _project: [{"name": "box", "ssh": "box-ssh", "shell": "bash"}],
    )
    monkeypatch.setattr(
        remote_terminal_launch,
        "resolve_machine_selection",
        lambda _entries, *_a, **_kw: type("_Sel", (), {"entry": {"ssh": "box-ssh"}})(),
    )
    monkeypatch.setattr(
        remote_terminal_launch,
        "resolve_ssh_target",
        lambda _entry: ("box-ssh", "bash"),
    )

    plan = remote_terminal_launch.plan(
        "demo", "box", "Linux",
        worktree_id=None, new=True, base=False, bare_resume=False, no_mux=False, seed=None,
        copilot_args=("--model", "gpt-6.3-astra", "--reasoning-effort", "high"),
    )
    assert "-- --model gpt-6.3-astra --reasoning-effort high" in plan["remote_command"]


@pytest.mark.parametrize("mode", ["new", "base"])
def test_relocated_mux_launch_preserves_model_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    import os
    from types import SimpleNamespace

    from worktree_manager import picker_app, relocated_launch

    captured: list[list[str]] = []

    def fake_execvp(_prog: str, argv: list[str]) -> None:
        captured.append(list(argv))

    monkeypatch.setattr(relocated_launch._core(), "_is_windows", lambda: False)
    monkeypatch.setattr(os, "execvp", fake_execvp)
    req = picker_app.LaunchRequest(
        project="demo",
        worktree_id=None,
        mode=mode,
        model_slot="gpt-astra-high",
        copilot_args=("--model", "gpt-6.3-astra", "--reasoning-effort", "high", "--context", "long_context"),
    )
    plan = SimpleNamespace(worktree_id="wt-1234", raw={})
    relocated_launch._run_relocated_mux_launch(req, plan, tmp_path / "launch-session.sh")
    assert len(captured) == 1
    assert captured[0][-7:] == [
        "--", "--model", "gpt-6.3-astra", "--reasoning-effort", "high", "--context", "long_context",
    ]


def test_resolve_launch_plan_base_retry_preserves_model_slot(
    _isolated_manager_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_harness_catalog(_isolated_manager_root)
    calls: list[list[str]] = []

    def fake_run_json(_project: str, args: list[str], **_kwargs: Any) -> dict[str, Any]:
        calls.append(list(args))
        if "--json" in args:
            raise engine_client.EngineError("--json requires --worktree-id or --new")
        return {"action": "exec", "cmd": ["copilot"], "work_dir": "/tmp/anchor", "env": {}}

    monkeypatch.setattr(engine_client, "run_json", fake_run_json)
    monkeypatch.setattr(
        "worktree_manager.hosting_admission.require_owner_hosting",
        lambda *_a, **_kw: None,
    )

    plan = engine_client.resolve_launch_plan("demo", base=True, model_slot="gpt-sol-high")
    assert plan.is_exec
    assert calls[-1] == [
        "resolve", "--base", "--no-mux", "--",
        "--model", "gpt-6.2-sol", "--reasoning-effort", "high", "--context", "long_context",
    ]


