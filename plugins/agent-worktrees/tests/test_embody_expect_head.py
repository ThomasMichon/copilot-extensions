"""``embody --expect-head``: a cold head resume starts only while the head is that session.

The mux, launch command and worktree side effects are stubbed as in
``test_embody.py``; nothing real is spawned and no worktree is created.
"""

from __future__ import annotations

import argparse
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import (
    agent_policy,
    bridge_acquisition_launch,
    config,
    embody_completion,
    embody_resume,
    handoff_cli,
    launch_admission,
    launch_seed_exec,
    launch_seed_state,
    pending_seed,
    profile_assignment,
    sessions,
    tracking,
    worktree_identity,
)
from agent_worktrees.launch_preflight import LaunchPreflight

WT = "wtR"


def _ns(**overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "worktree_id": None, "new": False, "codename": None, "anchor": False,
        "seed": None, "driver": None, "seed_ready_timeout": 180.0,
        "verify_timeout": 0.0, "recovery": False, "dry_run": False, "ensure_mux": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


class _Repo:
    worktree_root = str(Path.home() / "test-worktrees")
    anchor = Path("/w/anchor")


class _Config:
    repos: dict[str, object] = {}
    default_repo = _Repo()


@pytest.fixture(autouse=True)
def _legacy_seed_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the legacy terminal seed fallback, as the embody control-flow tests do."""
    monkeypatch.setattr(launch_seed_exec, "supports_seed_command", lambda *a, **k: False)

    def claim(path: Path) -> dict[str, object]:
        seed = pending_seed.claim_pending_seed(path)
        return {"seed": {"text": seed} if seed else None, "legacy_seed": seed}

    def settle(path: Path, receipt: dict[str, object], result: dict[str, object]) -> object:
        legacy = receipt.get("legacy_seed")
        return pending_seed.settle_claim(path, legacy if isinstance(legacy, str) else None, result)

    monkeypatch.setattr(
        launch_seed_state, "creation_text",
        lambda path, record: getattr(record, "pending_seed", None),
    )
    monkeypatch.setattr(launch_seed_state, "claim_creation", claim)
    monkeypatch.setattr(launch_seed_state, "settle_creation", settle)


@pytest.fixture
def existing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A tracked worktree with no live mux whose head conversation is ``head-1``."""
    monkeypatch.setattr(agent_policy, "require", lambda *a, **k: None)
    monkeypatch.setattr(config, "load_config", lambda: _Config())
    monkeypatch.setattr(m, "_preflight_launch", lambda c, a, w: LaunchPreflight())
    monkeypatch.setattr(m, "_build_launch_cmd", lambda c, a, w, **k: ["copilot"])
    monkeypatch.setattr(m, "_build_env", lambda p, s=None, work_dir=None: {})
    monkeypatch.setattr(m, "_repo_session_env", lambda c, w="": {})
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: WT)
    monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
    (tmp_path / f"{WT}.yaml").write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        tracking, "load_record", lambda p: SimpleNamespace(worktree_path=f"/w/{WT}"),
    )
    monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
    monkeypatch.setattr(sessions, "resolve_resume_target", lambda rec: "head-1")


@pytest.mark.usefixtures("existing")
@pytest.mark.parametrize(("expected", "admitted"), [("head-1", True), ("head-0", False)])
def test_expected_head_admits_only_that_conversation(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    expected: str, admitted: bool,
) -> None:
    selected: list[object] = []

    def select(*args: object, **kwargs: object) -> profile_assignment.LaunchProfileSelection:
        selected.append(kwargs["resume_session"])
        return profile_assignment.LaunchProfileSelection(profile=None)

    monkeypatch.setattr(m, "_launch_profile_selection", select)
    monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
    rc = m.cmd_embody(_ns(worktree_id=WT, dry_run=True, expect_head=expected))
    out = json.loads(capfd.readouterr().out)
    if admitted:
        assert rc == 0 and out["resume_session"] == "head-1" and selected == ["head-1"]
    else:
        # Refused before a launch profile is selected for the other conversation.
        assert rc == 3 and selected == []
        assert "head session head-1, not the expected head head-0" in out["error"]
        assert out["code"] == embody_resume.HEAD_CHANGED


@pytest.mark.usefixtures("existing")
def test_head_advancing_after_profile_selection_refuses_the_expected_head(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    _advancing_head(monkeypatch, after_loads=_SELECTED)
    assert m.cmd_embody(_ns(worktree_id=WT, seed="next turn", expect_head="head-1")) == 3
    out = json.loads(capfd.readouterr().out)
    assert "head session head-2, not the expected head head-1" in out["error"]
    assert out["code"] == embody_resume.HEAD_CHANGED


@pytest.mark.parametrize("conflict", [
    {"anchor": True}, {"new": True}, {"worktree_id": WT, "fresh": True},
    {"worktree_id": WT, "copilot_args": ["--resume=other"]},
])
def test_expect_head_refuses_a_launch_that_resumes_no_existing_head(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], conflict: dict[str, object],
) -> None:
    # A cold anchor (or new worktree) would otherwise start a fresh conversation
    # and deliver --seed to it before any expected-head check runs.
    monkeypatch.setattr(agent_policy, "require", lambda *a, **k: None)
    monkeypatch.setattr(config, "load_config", lambda: _Config())
    monkeypatch.setattr(handoff_cli, "_cmd_embody_anchor", lambda *a, **k: pytest.fail("no anchor"))
    monkeypatch.setattr(m, "_create_worktree_core", lambda *a, **k: pytest.fail("no worktree"))
    monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
    assert m.cmd_embody(_ns(seed="next turn", expect_head="head-1", **conflict)) == 2
    assert "--expect-head" in json.loads(capfd.readouterr().out)["error"]


# Record reads in a cold embody: 1 the receipt, 2 the work dir, 3 the record a
# launch profile is selected for, 4 the launch record (under the lifecycle
# fence), 5 the record admitted for process creation.
_SELECTED, _LAUNCHED = 3, 4


def _advancing_head(
    monkeypatch: pytest.MonkeyPatch, *, after_loads: int, assignment: object = None,
) -> None:
    """The head is ``head-1`` for the first ``after_loads`` record reads, then ``head-2``."""
    loads = 0

    def load(path: Path) -> SimpleNamespace:
        nonlocal loads
        loads += 1
        head = "head-1" if loads <= after_loads else "head-2"
        return SimpleNamespace(worktree_path=f"/w/{WT}", head=head)

    monkeypatch.setattr(tracking, "load_record", load)
    monkeypatch.setattr(sessions, "resolve_resume_target", lambda record: record.head)
    monkeypatch.setattr(
        m, "_launch_profile_selection",
        lambda *a, **k: SimpleNamespace(profile=None, assignment=assignment),
    )
    monkeypatch.setattr(m, "_reflect_assignment", lambda *a: None)
    monkeypatch.setattr(m, "_apply_assignment_env", lambda env, selection: env)
    monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
    monkeypatch.setattr(agent_policy, "json_refusal", lambda work_dir: None)
    monkeypatch.setattr(
        bridge_acquisition_launch, "launch_fence", lambda *a, **k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(launch_admission, "guard", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(
        embody_completion, "prepare_startup_seed", lambda *a, **k: pytest.fail("no staging"),
    )
    monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))


@pytest.mark.usefixtures("existing")
@pytest.mark.parametrize(("after_loads", "assignment", "refusal"), [
    (_SELECTED, object(), "Head changed after profile selection"),  # a saved assignment
    (_LAUNCHED, None, "Head changed during startup preparation"),
])
def test_every_head_change_refusal_carries_the_stable_code(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    after_loads: int, assignment: object, refusal: str,
) -> None:
    _advancing_head(monkeypatch, after_loads=after_loads, assignment=assignment)
    assert m.cmd_embody(_ns(worktree_id=WT, expect_head="head-1")) == 3
    out = json.loads(capfd.readouterr().out)
    assert out["code"] == embody_resume.HEAD_CHANGED and refusal in out["error"]
