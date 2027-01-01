"""Tests for D5 CLI embodiment: detached mux+Copilot spawn primitives + cmd.

Cover the pure argv construction for a detached ``new-session`` and the
``embody`` command's control flow (target selection, resume-vs-create, seed,
dry-run) with the mux subprocess boundary and worktree side-effects mocked --
no real tmux/psmux is invoked and no worktree is created.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NoReturn, Protocol, TypedDict, cast

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import agent_policy, embody_resume, sessions, worktree_identity
from agent_worktrees import config
from agent_worktrees import profile_assignment, tracking
from agent_worktrees.launch_preflight import LaunchPreflight, LaunchPreflightError
from agent_worktrees.launch_seed_state import LaunchSeed


class _PendingSeedRecord(Protocol):
    pending_seed: str | None


class _MutableRepoFixture(Protocol):
    worktree_root: str


class _MutableProfileConfigFixture(Protocol):
    copilot_profiles: list[config.CopilotProfile]
    profile_assignment: config.ProfileAssignmentPolicy | None

    @property
    def default_repo(self) -> _MutableRepoFixture: ...


class _SpawnCapture(TypedDict, total=False):
    wt: str
    wd: str
    cmd: list[str]
    env: dict[str, str]


class _CreationClaim(TypedDict):
    seed: dict[str, str] | None
    legacy_seed: str | None


# -- build_mux_new_session_argv (pure) --------------------------------------
class TestBuildMuxNewSessionArgv:
    def test_tmux_detached_strips_identity_and_propagates_env(self) -> None:
        argv = sessions.build_mux_new_session_argv(
            "wt1-abc",
            "/w/wt1",
            ["bash", "setup.sh", "--allow-all", "--experimental"],
            {"COPILOT_FEATURE_FLAGS": "x"},
            mux="tmux",
            pane_wrapper="/does/not/exist",
        )
        assert argv[:2] == ["tmux", "new-session"]
        assert "-d" in argv  # detached
        i = argv.index("-s")
        assert argv[i + 1] == "wt-wt1-abc"  # session name (no '=' for new-session)
        assert "-P" in argv and "#{pane_id}" in argv
        j = argv.index("-c")
        assert argv[j + 1] == "/w/wt1"
        k = argv.index("-e")
        assert argv[k + 1] == "COPILOT_FEATURE_FLAGS=x"
        # identity strip prefix precedes the command
        e = argv.index("env")
        assert argv[e:e + 5] == [
            "env", "-u", "WORKTREE_PROJECT", "-u", "WORKTREE_ID",
        ]
        assert argv[-4:] == ["bash", "setup.sh", "--allow-all", "--experimental"]
        assert "--" not in argv

    def test_tmux_with_wrapper_wraps_command(self, tmp_path: Path) -> None:
        wrapper = tmp_path / "pane-wrapper.sh"
        wrapper.write_text("#!/usr/bin/env bash\nexec \"$@\"\n")
        argv = sessions.build_mux_new_session_argv(
            "id1", "/w", ["copilot"], None,
            mux="tmux", pane_wrapper=str(wrapper),
        )
        b = argv.index("bash")
        assert argv[b + 1] == str(wrapper)
        assert argv[b + 2:] == ["--aw-wt", "id1", "copilot"]

    def test_psmux_runs_command_directly_no_identity_prefix(self, tmp_path: Path) -> None:
        argv = sessions.build_mux_new_session_argv(
            "id2", "C:/w", ["pwsh.exe", "-File", "s.ps1"], None, mux="psmux",
            pane_wrapper=str(tmp_path / "missing-pane-wrapper.ps1"),
        )
        assert argv[:2] == ["psmux", "new-session"]
        assert "-d" in argv
        i = argv.index("-s")
        assert argv[i + 1] == "wt-id2"
        assert "env" not in argv
        # Without a wrapper, psmux runs the command verbatim so `--allow-all`
        # reaches Copilot; see _mux_pane_cmd / #102.
        assert argv[-3:] == ["pwsh.exe", "-File", "s.ps1"]

    def test_empty_work_dir_omits_c_flag(self) -> None:
        argv = sessions.build_mux_new_session_argv(
            "id3", "", ["copilot"], None, mux="tmux", pane_wrapper="/nope",
        )
        assert "-c" not in argv


# -- mux_new_session (subprocess mocked) ------------------------------------
class TestMuxNewSession:
    def test_success_returns_session_and_pane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class R:
            returncode = 0
            stdout = "%2\n"
            stderr = ""

        import subprocess
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
        out = sessions.mux_new_session("id", "/w", ["copilot"], None, mux="tmux")
        assert out["ok"] is True
        assert out["session"] == "wt-id"
        assert out["new_pane"] == "%2"

    def test_success_emits_stage_2_mux_session_assigned(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Stage 2 (mux_session_assigned): the programmatic cutover path's own
        emitter for the embody flow, alongside the ordinary-launch path's
        mux_attached."""
        from agent_worktrees import activity

        monkeypatch.setattr(
            "agent_worktrees.config.install_dir", lambda: tmp_path / ".agent-worktrees"
        )

        class R:
            returncode = 0
            stdout = "%2\n"
            stderr = ""

        import subprocess
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
        sessions.mux_new_session("id", "/w", ["copilot"], None, mux="tmux")
        events = activity.read_events(worktree_id="id", event="mux_session_assigned")
        assert len(events) == 1
        assert events[0]["stage"] == 2
        assert events[0]["stage_name"] == "mux_session_assigned"

    def test_failure_returns_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class R:
            returncode = 1
            stdout = ""
            stderr = "duplicate session"

        import subprocess
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
        out = sessions.mux_new_session("id", "/w", ["copilot"], None, mux="tmux")
        assert out["ok"] is False
        assert out["new_pane"] is None and "uncertain" in out["error"]


# -- cmd_embody control flow ------------------------------------------------
def _ns(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = dict(
        worktree_id=None, new=False, codename=None, anchor=False,
        seed=None, driver=None, seed_ready_timeout=180.0,
        verify_timeout=0.0, recovery=False, dry_run=False, ensure_mux=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _stub_config(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Cfg:
        repos: dict[str, config.RepoConfig] = {}
        default_repo = type(
            "Repo",
            (),
            {
                "worktree_root": str(Path.home() / "test-worktrees"),
                "anchor": Path("/w/anchor"),
            },
        )()
    # These orchestration units use synthetic paths; real hosting admission
    # remains covered independently by test_repository_agent_policy.py.
    monkeypatch.setattr(agent_policy, "require", lambda *a, **k: None)
    monkeypatch.setattr(
        "agent_worktrees.worktree_trust.ensure_record_trusted", lambda *a, **k: False,
    )
    monkeypatch.setattr(config, "load_config", lambda: _Cfg())
    monkeypatch.setattr(
        m,
        "_preflight_launch",
        lambda c, a, w: LaunchPreflight(),
    )
    monkeypatch.setattr(m, "_build_launch_cmd", lambda c, a, w, **k: ["copilot"])
    monkeypatch.setattr(m, "_build_env", lambda p, s=None, work_dir=None: {})
    monkeypatch.setattr(m, "_repo_session_env", lambda c, w="": {})
    from agent_remote_driver.mux_observation_types import Observation, Pane
    from agent_worktrees import dead_pane_recovery

    monkeypatch.setattr(
        dead_pane_recovery,
        "observe_psmux_many",
        lambda names, **_k: {
            name: (
                Observation("present", incarnation="$1:1", clients=0, panes=(Pane("%0", False, True, ""),))
                if sessions.has_mux_session(name.removeprefix("wt-"))
                else Observation("absent")
            )
            for name in names
        },
    )


class TestCmdEmbody:
    @pytest.fixture(autouse=True)
    def _creation_seed_authority_boundary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Control-flow tests model the writer separately from the real daemon suite."""
        from agent_worktrees import launch_seed_exec, launch_seed_state, pending_seed

        # This packet retains the supported legacy terminal fallback. Native
        # startup custody is exercised separately against the real seed writer.
        monkeypatch.setattr(launch_seed_exec, "supports_seed_command", lambda *a, **k: False)

        def claim(path: Path) -> _CreationClaim:
            seed = pending_seed.claim_pending_seed(path)
            return {"seed": {"text": seed} if seed else None, "legacy_seed": seed}

        monkeypatch.setattr(
            launch_seed_state, "creation_text",
            lambda path, record: getattr(record, "pending_seed", None),
        )
        monkeypatch.setattr(launch_seed_state, "claim_creation", claim)
        monkeypatch.setattr(
            launch_seed_state, "settle_creation",
            lambda path, receipt, result: pending_seed.settle_claim(
                path, receipt.get("legacy_seed"), result,
            ),
        )

    def test_requires_a_target(self, capfd: pytest.CaptureFixture[str]) -> None:
        rc = m.cmd_embody(_ns())
        assert rc == 2
        assert "requires --worktree-id" in capfd.readouterr().out

    def test_new_and_worktree_id_are_exclusive(self, capfd: pytest.CaptureFixture[str]) -> None:
        rc = m.cmd_embody(_ns(new=True, worktree_id="x"))
        assert rc == 2
        assert "mutually exclusive" in capfd.readouterr().out

    def test_existing_worktree_not_found(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtX")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        rc = m.cmd_embody(_ns(worktree_id="wtX"))
        assert rc == 1
        assert "Worktree not found" in capfd.readouterr().out

    def test_resume_when_mux_session_exists(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtY")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtY.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtY"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: True)
        monkeypatch.setattr(sessions, "mux_active_pane", lambda w: "%1")
        # must NOT spawn a duplicate
        monkeypatch.setattr(sessions, "mux_new_session",
                            lambda *a, **k: pytest.fail("should not spawn"))
        rc = m.cmd_embody(_ns(worktree_id="wtY"))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["created"] is False and out["resumed"] is True
        assert out["session"] == "wt-wtY" and out["new_pane"] == "%1"

    @pytest.mark.parametrize("options", [
        {}, {"seed": "another turn"}, {"fresh": True},
        {"bridge_seed_operation": "operation"},
    ])
    def test_live_embodiment_never_claims_or_delivers_pending_text(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, options: dict[str, object],
    ) -> None:
        from types import SimpleNamespace
        from agent_worktrees import bridge_seed_delivery, launch_seed_state

        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda _: "wtLive")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtLive.yaml").write_text("x")
        record = SimpleNamespace(worktree_path="/w/wtLive", pending_seed="retained startup")
        monkeypatch.setattr(tracking, "load_record", lambda _: record)
        monkeypatch.setattr(sessions, "has_mux_session", lambda _: True)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda _: "%3")
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
        monkeypatch.setattr(sessions, "mux_seed_pane", lambda *a, **k: pytest.fail("no injection"))
        monkeypatch.setattr(launch_seed_state, "claim_creation", lambda *a: pytest.fail("no claim"))
        monkeypatch.setattr(bridge_seed_delivery, "claim", lambda *a: pytest.fail("no Bridge claim"))
        assert m.cmd_embody(_ns(worktree_id="wtLive", **options)) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["created"] is False and result["seeded"] is False
        assert result["session"] == "wt-wtLive" and result["new_pane"] == "%3"
        assert record.pending_seed == "retained startup"

    def test_pending_delivery_opt_in_cannot_create_a_new_worktree(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        monkeypatch.setattr(m, "_create_worktree_core", lambda *a, **k: pytest.fail("no allocation"))
        assert m.cmd_embody(_ns(new=True, deliver_pending_seed=True)) == 2
        assert "only settles staged startup text" in capfd.readouterr().out

    def test_resume_delivers_pending_seed_left_by_an_external_pane_creator(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        """picker-new-session-prompt-and-composer Phase A item 4: the
        Picker's own launch-session.{ps1,sh} creates the `wt-<id>` mux pane
        directly (never calling embody) -- so THIS is the path that actually
        delivers a pending_seed for that flow, via the resume branch, not
        the create branch."""
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtE")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtE.yaml").write_text("x")
        record = type(
            "Rec", (), {"worktree_path": "/w/wtE", "pending_seed": "external pane prompt"},
        )()
        monkeypatch.setattr(tracking, "load_record", lambda p: record)
        saved: dict[str, object] = {}
        monkeypatch.setattr(
            tracking, "save_record",
            lambda rec, path: saved.update(pending_seed=rec.pending_seed, path=path),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: True)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda w: "%3")
        monkeypatch.setattr(sessions, "mux_new_session",
                            lambda *a, **k: pytest.fail("should not spawn"))
        seeded: dict[str, object] = {}
        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            seeded.update(pane=pane, seed=seed)
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}
        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)

        rc = m.cmd_embody(_ns(worktree_id="wtE", deliver_pending_seed=True))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["resumed"] is True and out["seeded"] is True
        assert seeded == {"pane": "%3", "seed": "external pane prompt"}
        assert saved == {"pending_seed": None, "path": tmp_path / "wtE.yaml"}

    def test_resume_leaves_unconfirmed_pending_seed_for_a_later_retry(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtF")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtF.yaml").write_text("x")
        state: dict[str, str | None] = {
            "worktree_path": "/w/wtF", "pending_seed": "not yet delivered",
        }

        def _load(p: Path) -> object:
            return type("Rec", (), dict(state))()

        def _save(rec: _PendingSeedRecord, path: Path) -> None:
            state["pending_seed"] = rec.pending_seed

        monkeypatch.setattr(tracking, "load_record", _load)
        monkeypatch.setattr(tracking, "save_record", _save)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: True)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda w: "%4")
        monkeypatch.setattr(
            sessions, "mux_seed_pane",
            lambda pane, seed, **k: {"ok": False, "pane": pane, "ready": False,
                                     "sent": False, "submitted": False,
                                     "reason": "not-ready-timeout"},
        )

        rc = m.cmd_embody(_ns(worktree_id="wtF", deliver_pending_seed=True))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["resumed"] is True and out["seeded"] is False
        assert state["pending_seed"] == "not yet delivered"
        assert out["seed_deferred"] is True  # kept for later: reported, not silent

    def test_create_detached_session_and_seed(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtZ")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtZ.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtZ"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        spawned: _SpawnCapture = {}
        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **k: object,
        ) -> dict[str, object]:
            spawned["wt"] = wt
            spawned["wd"] = wd
            spawned["cmd"] = cmd
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%5",
                    "error": None}
        monkeypatch.setattr(sessions, "mux_new_session", _spawn)
        seeded: dict[str, object] = {}
        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            seeded.update(pane=pane, seed=seed, ready_timeout=k.get("ready_timeout"))
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}
        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)

        rc = m.cmd_embody(_ns(worktree_id="wtZ", seed="do the thing"))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["created"] is True and out["new_pane"] == "%5"
        assert out["seeded"] is True and out["seed_ready"] is True
        assert out["seed_submitted"] is True and out["seed_reason"] is None
        assert spawned == {"wt": "wtZ", "wd": "/w/wtZ", "cmd": ["copilot"]}
        # The generous, tunable seed-ready timeout is threaded through so a
        # slow-loading MCP-heavy autopilot is not abandoned at 20s (default 180).
        assert seeded == {
            "pane": "%5", "seed": "do the thing", "ready_timeout": 180.0,
        }

    @pytest.mark.parametrize("resume_target", [None, "original-history"])
    def test_native_cold_seed_uses_final_invocation_not_terminal(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, resume_target: str | None,
    ) -> None:
        from agent_worktrees import launch_seed_exec, launch_seed_state

        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtN")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtN.yaml").write_text("x")
        record = type("Rec", (), {"worktree_path": "/w/wtN"})()
        monkeypatch.setattr(tracking, "load_record", lambda p: record)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(embody_resume, "resume_target", lambda *a, **k: resume_target)
        monkeypatch.setattr(embody_resume, "live_head_refusal", lambda *a: None)
        monkeypatch.setattr(launch_seed_exec, "supports_seed_command", lambda *a, **k: True)
        monkeypatch.setattr(launch_seed_state, "pending", lambda *a: None)
        staged: dict[str, object] = {}

        def stage(
            path: Path, *, kind: Literal["new", "resume"], text: str,
            creation_snapshot: dict[str, object],
        ) -> LaunchSeed:
            staged.update(path=path, kind=kind, text=text)
            assert creation_snapshot == {"seed": None}
            return launch_seed_state.LaunchSeed("native-seed", kind, text, 1)

        monkeypatch.setattr(launch_seed_state, "stage", stage)
        monkeypatch.setattr(
            launch_seed_state, "claim_creation", lambda *a: pytest.fail("no post-launch claim"),
        )
        monkeypatch.setattr(
            sessions, "mux_seed_pane", lambda *a, **k: pytest.fail("no native TTY scraping"),
        )
        spawned: list[list[str]] = []

        def spawn(
            wt: str, wd: str, command: list[str], env: dict[str, str] | None,
        ) -> dict[str, object]:
            spawned.append(command)
            return {
                "ok": True, "session": "wt-wtN", "new_pane": "%5",
            }

        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        assert m.cmd_embody(_ns(worktree_id="wtN", seed="native prompt")) == 0
        out = json.loads(capfd.readouterr().out)
        command = spawned[0]
        assert command[command.index("--seed-id") + 1] == "native-seed"
        assert command[command.index("--") + 1:] == [
            "copilot", *([f"--resume={resume_target}"] if resume_target else []),
        ]
        assert staged == {"path": tmp_path / "wtN.yaml", "kind": "new", "text": "native prompt"}
        assert out["seed_delivery"] == "native-startup" and out["seed_deferred"] is True
        assert out["seed_reason"] == "native-startup-pending"
        assert out["seeded"] is False and out["seed_submitted"] is False

    @pytest.mark.parametrize("resume_target,preserved_seed,refused", [
        (None, None, False),
        ("original-history", None, False),
        ("original-history", "a" * 32, False),
        ("original-history", None, True),
    ])
    def test_seedless_cold_launch_uses_admission_owner_without_claiming_resume_intent(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, resume_target: str | None, preserved_seed: str | None, refused: bool,
    ) -> None:
        from agent_worktrees import launch_seed_exec, launch_seed_state

        _stub_config(monkeypatch)
        copilot_home = str((tmp_path / "copilot-home").resolve())
        monkeypatch.setenv("COPILOT_HOME", copilot_home)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtAdmission")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        path = tmp_path / "wtAdmission.yaml"
        path.write_text("x")
        record = type("Rec", (), {"worktree_path": "/w/wtAdmission"})()
        monkeypatch.setattr(tracking, "load_record", lambda p: record)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(embody_resume, "resume_target", lambda *a, **k: resume_target)
        monkeypatch.setattr(embody_resume, "live_head_refusal", lambda *a: None)
        pending = (
            launch_seed_state.LaunchSeed(preserved_seed, "resume", "retained intent", 1)
            if preserved_seed else None
        )

        def peek(selected: Path, *, read_only: bool) -> LaunchSeed | None:
            assert selected == path and read_only
            return pending

        monkeypatch.setattr(launch_seed_state, "peek", peek)
        monkeypatch.setattr(launch_seed_state, "take", lambda *a, **k: pytest.fail("no seed claim"))
        monkeypatch.setattr(
            launch_seed_exec, "copied_setup_command", lambda *a: pytest.fail("no copy-only fallback"),
        )
        observed: list[tuple[object, ...]] = []

        def prepare(command: list[str], selected: Path, **kwargs: object) -> list[str]:
            observed.append(("prepare", command, selected, kwargs))
            if refused:
                raise OSError("admission preparation refused")
            return ["admitted", *command]

        def spawn(
            wt: str, wd: str, command: list[str], env: dict[str, str] | None,
        ) -> dict[str, object]:
            observed.append(("spawn", command))
            return {"ok": True, "session": "wt-wtAdmission", "new_pane": "%5"}

        monkeypatch.setattr(launch_seed_exec, "deferred_command", prepare)
        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        rc = m.cmd_embody(_ns(worktree_id="wtAdmission"))
        result = json.loads(capfd.readouterr().out)
        command = ["copilot", *([f"--resume={resume_target}"] if resume_target else [])]
        assert observed[0] == ("prepare", command, path, {
            "admission_only": True, "preserve_seed_id": preserved_seed,
            "environment": {"COPILOT_HOME": copilot_home}, "mux": True,
        })
        if refused:
            assert rc == 3 and "admission preparation refused" in result["error"]
            assert len(observed) == 1
        else:
            assert rc == 0 and result["resume_session"] == resume_target
            assert observed[1:] == [("spawn", ["admitted", *command])]

    @pytest.mark.parametrize("copy_fails", [False, True])
    def test_cold_launch_copies_setup_before_mux_without_taking_seed_ownership(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, copy_fails: bool,
    ) -> None:
        from agent_worktrees import launch_seed_exec

        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtCopy")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtCopy.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtCopy"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        events: list[tuple[object, ...]] = []

        def copy(command: list[str], record: Path) -> list[str]:
            events.append(("copy", command, record))
            if copy_fails:
                raise OSError("copy refused")
            return ["copied-setup", *command]

        def spawn(
            wt: str, wd: str, command: list[str], env: dict[str, str] | None,
            **kwargs: object,
        ) -> dict[str, object]:
            events.append(("spawn", command))
            return {"ok": True, "session": "wt-wtCopy", "new_pane": "%5", "error": None}

        def seed(pane: str, text: str, **kwargs: object) -> dict[str, object]:
            events.append(("seed", text))
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}

        monkeypatch.setattr(launch_seed_exec, "copied_setup_command", copy)
        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        monkeypatch.setattr(sessions, "mux_seed_pane", seed)
        rc = m.cmd_embody(_ns(worktree_id="wtCopy", seed="separate prompt"))
        out = json.loads(capfd.readouterr().out)
        assert events[0] == ("copy", ["copilot"], tmp_path / "wtCopy.yaml")
        if copy_fails:
            assert rc == 3 and "error" in out
            assert "launch-owned setup" in out["error"]
            assert len(events) == 1
        else:
            assert rc == 0
            assert events[1:] == [("spawn", ["copied-setup", "copilot"]), ("seed", "separate prompt")]
            assert out["seeded"] is True

    def test_pending_seed_is_delivered_and_cleared_on_confirmed_submit(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        """picker-new-session-prompt-and-composer Phase A item 4: a prompt
        persisted at creation time (`create`/`resolve --new --seed`) is
        delivered on the first real attach even with no explicit --seed, and
        the record is updated to clear it once confirmed submitted."""
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtP")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtP.yaml").write_text("x")
        record = type(
            "Rec", (), {"worktree_path": "/w/wtP", "pending_seed": "queued prompt"},
        )()
        monkeypatch.setattr(tracking, "load_record", lambda p: record)
        saved: dict[str, object] = {}
        monkeypatch.setattr(
            tracking, "save_record",
            lambda rec, path: saved.update(pending_seed=rec.pending_seed, path=path),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtP",
                             "new_pane": "%7", "error": None},
        )
        seeded: dict[str, object] = {}
        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            seeded.update(pane=pane, seed=seed)
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}
        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)

        rc = m.cmd_embody(_ns(worktree_id="wtP"))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["seeded"] is True and out["seed_submitted"] is True
        assert seeded == {"pane": "%7", "seed": "queued prompt"}
        assert saved == {"pending_seed": None, "path": tmp_path / "wtP.yaml"}

    def test_pending_seed_left_in_place_when_delivery_unconfirmed(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        """An unconfirmed delivery (pane never ready in time) must not lose
        the pending prompt -- a later attach should still be able to retry
        it. The claim-then-restore race guard clears it optimistically and
        restores it on an unconfirmed delivery, so the net final state is
        unchanged even though save_record is invoked twice."""
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtQ")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtQ.yaml").write_text("x")
        state: dict[str, str | None] = {
            "worktree_path": "/w/wtQ", "pending_seed": "still queued",
        }

        def _load(p: Path) -> object:
            return type("Rec", (), dict(state))()

        def _save(rec: _PendingSeedRecord, path: Path) -> None:
            state["pending_seed"] = rec.pending_seed

        monkeypatch.setattr(tracking, "load_record", _load)
        monkeypatch.setattr(tracking, "save_record", _save)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtQ",
                             "new_pane": "%8", "error": None},
        )
        monkeypatch.setattr(
            sessions, "mux_seed_pane",
            lambda pane, seed, **k: {"ok": False, "pane": pane, "ready": False,
                                     "sent": False, "submitted": False,
                                     "reason": "not-ready-timeout"},
        )

        rc = m.cmd_embody(_ns(worktree_id="wtQ"))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["seeded"] is False
        assert state["pending_seed"] == "still queued"
        assert out["seed_deferred"] is True and out["seed_reason"] == "not-ready-timeout"

    @pytest.mark.parametrize("live_pane", [False, True])
    @pytest.mark.parametrize("outcome", [
        {"sent": True, "reason": "seed-not-echoed"},
        {"sent": True, "reason": "enter-failed"},
        {"sent": False, "reason": "send-failed"},  # may follow a partial send
    ])
    def test_an_ambiguous_pending_seed_delivery_is_reported_not_retried(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, live_pane: bool, outcome: dict[str, str | bool],
    ) -> None:
        """A delivery that may have typed (a draft left in the input) keeps its
        pending seed claimed, on a fresh launch and on a live-pane resume alike:
        the next attach would otherwise type a second copy after the draft."""
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtA")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtA.yaml").write_text("x")
        state: dict[str, str | None] = {
            "worktree_path": "/w/wtA", "pending_seed": "queued",
        }

        def _save(rec: _PendingSeedRecord, path: Path) -> None:
            state["pending_seed"] = rec.pending_seed

        monkeypatch.setattr(tracking, "load_record", lambda p: type("Rec", (), dict(state))())
        monkeypatch.setattr(tracking, "save_record", _save)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: live_pane)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda w: "%4")
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtA", "new_pane": "%8", "error": None},
        )
        monkeypatch.setattr(
            sessions, "mux_seed_pane",
            lambda pane, seed, **k: {"ok": False, "pane": pane, "ready": True,
                                     "submitted": False, **outcome},
        )

        rc = m.cmd_embody(_ns(worktree_id="wtA", deliver_pending_seed=live_pane))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert state["pending_seed"] is None  # not restored for an automatic retry
        assert out["seed_reason"] == outcome["reason"]
        assert out["seed_unconfirmed"] is True  # reported, on either path

    def test_explicit_seed_wins_and_supersedes_any_stale_pending_seed(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        """An explicit --seed always wins for DELIVERY -- but it must also
        CLEAR any separately persisted pending_seed, not leave it behind:
        otherwise a later ordinary resume would re-deliver that stale
        prompt into an already-active conversation as an unwanted
        later-turn injection."""
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtR")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtR.yaml").write_text("x")
        state: dict[str, str | None] = {
            "worktree_path": "/w/wtR", "pending_seed": "persisted",
        }

        def _load(p: Path) -> object:
            return type("Rec", (), dict(state))()

        def _save(rec: _PendingSeedRecord, path: Path) -> None:
            state["pending_seed"] = rec.pending_seed

        monkeypatch.setattr(tracking, "load_record", _load)
        monkeypatch.setattr(tracking, "save_record", _save)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtR",
                             "new_pane": "%6", "error": None},
        )
        seeded: dict[str, object] = {}
        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            seeded.update(pane=pane, seed=seed)
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}
        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)

        rc = m.cmd_embody(_ns(worktree_id="wtR", seed="explicit wins"))

        assert rc == 0
        assert seeded == {"pane": "%6", "seed": "explicit wins"}
        assert state["pending_seed"] is None

    def test_ensure_mux_not_called_without_explicit_opt_in(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # opt-in-not-ambient-default: a bare embody must never install tmux
        # underneath an operator running their own terminal/session manager.
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtY")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtY.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtY"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtY", "new_pane": "%1", "error": None},
        )
        called: list[int] = []

        def ensure_mux(*a: object, **k: object) -> bool:
            called.append(1)
            return True

        monkeypatch.setattr(sessions, "ensure_mux_available", ensure_mux)

        rc = m.cmd_embody(_ns(worktree_id="wtY"))

        assert rc == 0
        assert called == []

    def test_ensure_mux_called_with_explicit_opt_in(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # `cli-mode launch` (agent-bridge) is the deliberate per-request case
        # that IS fine defaulting tmux on -- it passes --ensure-mux.
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtX")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtX.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtX"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtX", "new_pane": "%1", "error": None},
        )
        called: list[int] = []

        def ensure_mux(*a: object, **k: object) -> bool:
            called.append(1)
            return True

        monkeypatch.setattr(sessions, "ensure_mux_available", ensure_mux)

        rc = m.cmd_embody(_ns(worktree_id="wtX", ensure_mux=True))

        assert rc == 0
        assert called == [1]

    def test_terminal_managed_worktree_refuses_embodiment(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wt-terminal")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wt-terminal.yaml").write_text("x")
        record = type(
            "Rec",
            (),
            {
                "worktree_path": "/w/wt-terminal",
                "kind": "bridge",
                "status": "complete",
            },
        )()
        monkeypatch.setattr(tracking, "load_record", lambda _path: record)
        monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: False)
        monkeypatch.setattr(
            sessions,
            "mux_new_session",
            lambda *_args, **_kwargs: pytest.fail("must not spawn"),
        )

        rc = m.cmd_embody(_ns(worktree_id="wt-terminal"))

        assert rc == 3
        assert "terminal and managed" in capfd.readouterr().out

    def test_seed_ready_timeout_is_forwarded(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtT")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtT.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtT"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": True, "session": "wt-wtT",
                             "new_pane": "%9", "error": None},
        )
        captured: dict[str, object] = {}
        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            captured.update(ready_timeout=k.get("ready_timeout"))
            return {"ok": True, "pane": pane, "ready": True, "sent": True,
                    "submitted": True, "reason": None}
        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)
        rc = m.cmd_embody(
            _ns(worktree_id="wtT", seed="go", seed_ready_timeout=42.0)
        )
        assert rc == 0
        assert captured["ready_timeout"] == 42.0

    def test_driver_is_saved_inherited_and_cleared_for_cold_launches(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
        sample_record: tracking.WorktreeRecord,
    ) -> None:
        _stub_config(monkeypatch)
        wt_id = sample_record.worktree_id
        sample_record.worktree_path = str(tmp_path)
        monkeypatch.setattr(m, "_repo_for_record", lambda cfg, _: cfg.default_repo)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: r)
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        path = tmp_path / f"{wt_id}.yaml"
        tracking.save_record(sample_record, path)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        captured_env: dict[str, str] = {}

        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str], **k: object,
        ) -> dict[str, object]:
            captured_env.clear()
            captured_env.update(env)
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%3",
                    "error": None}
        monkeypatch.setattr(sessions, "mux_new_session", _spawn)

        monkeypatch.setattr(
            m, "_build_env", lambda *a, **kw: {"AGENT_BRIDGE_DRIVEN_BY": "repo-default"},
        )
        for raw, expected_driver, expected_env in [
            (None, "repo-default", "repo-default"),
            (" orchestrator ", "orchestrator", "orchestrator"),
            (None, "orchestrator", "orchestrator"),
            ("", None, ""),
            (None, None, ""),
        ]:
            assert m.cmd_embody(_ns(worktree_id=wt_id, driver=raw)) == 0
            assert captured_env.get("AGENT_BRIDGE_DRIVEN_BY") == expected_env
            assert json.loads(capfd.readouterr().out)["driven_by"] == expected_driver
            saved_expected = None if expected_driver == "repo-default" else expected_driver
            assert tracking.load_record(path).driven_by == saved_expected

    def test_driver_persistence_failure_aborts_embody_before_spawn(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
        sample_record: tracking.WorktreeRecord,
    ) -> None:
        from agent_worktrees import session_driver

        _stub_config(monkeypatch)
        wt_id = sample_record.worktree_id
        sample_record.worktree_path = str(tmp_path)
        monkeypatch.setattr(m, "_repo_for_record", lambda cfg, _: cfg.default_repo)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: r)
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        tracking.save_record(sample_record, tmp_path / f"{wt_id}.yaml")
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        spawned: list[str] = []

        def _spawn(wt: str, *a: object, **kw: object) -> dict[str, object]:
            spawned.append(wt)
            return {"ok": True}

        monkeypatch.setattr(sessions, "mux_new_session", _spawn)

        def fail_stamp(*args: object, **kwargs: object) -> bool:
            raise session_driver.DriverPersistenceError("disk full")

        monkeypatch.setattr(session_driver, "stamp_driven_by", fail_stamp)
        assert m.cmd_embody(_ns(worktree_id=wt_id, driver="")) == 3
        assert spawned == []
        out = json.loads(capfd.readouterr().out)
        assert out["ok"] is False and "disk full" in out["error"]

    def test_new_creates_worktree_first(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(
            m, "_create_worktree_core",
            lambda c, **k: {"worktree": {"id": "fresh-1", "path": "/w/fresh-1"}},
        )
        monkeypatch.setattr(
            tracking,
            "load_record",
            lambda _path: type(
                "Rec",
                (),
                {"worktree_path": "/w/fresh-1", "repo": None},
            )(),
        )
        monkeypatch.setattr(
            config,
            "tracking_dir",
            lambda: Path.home() / "tracking",
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda wt, wd, cmd, env, **k: {
                "ok": True, "session": f"wt-{wt}", "new_pane": "%9", "error": None},
        )
        rc = m.cmd_embody(_ns(new=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["worktree_id"] == "fresh-1"
        assert out["session"] == "wt-fresh-1" and out["created"] is True

    def test_new_recovery_forwards_recovery_to_create(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_config(monkeypatch)
        captured: dict[str, object] = {}

        def _create(c: config.Config, **kwargs: object) -> dict[str, dict[str, str]]:
            captured.update(kwargs)
            return {"worktree": {"id": "fresh-r", "path": "/w/fresh-r"}}

        monkeypatch.setattr(m, "_create_worktree_core", _create)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: True)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda w: "%1")

        rc = m.cmd_embody(_ns(new=True, recovery=True))

        assert rc == 0
        assert captured["recovery"] is True
        assert json.loads(capfd.readouterr().out)["worktree_id"] == "fresh-r"

    def test_new_preflight_failure_preserves_message_and_exit_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(
            m,
            "_create_worktree_core",
            lambda c, **k: (_ for _ in ()).throw(
                LaunchPreflightError("machine-local config root is unsafe")
            ),
        )

        rc = m.cmd_embody(_ns(new=True))

        assert rc == 3
        out = json.loads(capfd.readouterr().out)
        assert out["error"] == "machine-local config root is unsafe"
        assert "failed to create worktree" not in out["error"]

    def test_new_unrelated_create_failure_keeps_existing_contract(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(
            m,
            "_create_worktree_core",
            lambda c, **k: (_ for _ in ()).throw(RuntimeError("git failed")),
        )

        rc = m.cmd_embody(_ns(new=True))

        assert rc == 1
        assert json.loads(capfd.readouterr().out)["error"] == (
            "failed to create worktree: git failed"
        )

    def test_spawn_failure_exits_4(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtE")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtE.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtE"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": False, "session": "wt-wtE",
                             "new_pane": None, "error": "boom"},
        )
        rc = m.cmd_embody(_ns(worktree_id="wtE"))
        assert rc == 4
        assert "boom" in capfd.readouterr().out

    def test_dry_run_reports_plan(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: "wtD")
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / "wtD.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": "/w/wtD"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(sessions, "mux_new_session",
                            lambda *a, **k: pytest.fail("dry-run must not spawn"))
        rc = m.cmd_embody(_ns(worktree_id="wtD", dry_run=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["dry_run"] is True and out["would"] == "create"
        assert out["cmd"] == ["copilot"]

    def _stub_existing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wt: str = "wtR") -> None:
        _stub_config(monkeypatch)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: wt)
        monkeypatch.setattr(config, "tracking_dir", lambda: tmp_path)
        (tmp_path / f"{wt}.yaml").write_text("x")
        monkeypatch.setattr(
            tracking, "load_record",
            lambda p: type("Rec", (), {"worktree_path": f"/w/{wt}"})(),
        )
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(sessions, "resolve_resume_target", lambda rec: "head-1")

    @pytest.mark.parametrize("options", [
        {"bridge_seed_operation": "operation", "bridge_scope_id": "scope"},
        {"seed": "next turn"},
    ])
    def test_mux_appearing_during_preflight_does_not_claim_or_stage_startup_text(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, options: dict[str, object],
    ) -> None:
        from agent_worktrees import bridge_seed_delivery, embody_completion

        self._stub_existing(monkeypatch, tmp_path)
        live = {"value": False}
        monkeypatch.setattr(sessions, "has_mux_session", lambda _: live["value"])
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda _: "%3")

        def preflight(*args: object) -> LaunchPreflight:
            live["value"] = True
            return LaunchPreflight()

        monkeypatch.setattr(m, "_preflight_launch", preflight)
        monkeypatch.setattr(bridge_seed_delivery, "claim", lambda *a: pytest.fail("no claim"))
        monkeypatch.setattr(
            embody_completion, "prepare_startup_seed", lambda *a, **k: pytest.fail("no staging"),
        )
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
        assert m.cmd_embody(_ns(worktree_id="wtR", **options)) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["created"] is False and result["seeded"] is False
        assert result["new_pane"] == "%3"

    def test_seed_writer_runs_inside_lifecycle_but_outside_its_own_admission_lock(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from agent_worktrees import bridge_seed_delivery, launch_admission, worktree_lifecycle

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
        path = tmp_path / "wtR.yaml"
        events: list[str] = []

        def claim(*args: object) -> dict[str, object]:
            with pytest.raises(TimeoutError), worktree_lifecycle.guard(path, timeout=0):
                pytest.fail("lifecycle must remain held during seed preparation")
            with launch_admission.guard(path):
                events.append("claim")
            return {"bridge_seed_deferred": True, "deferred_creation_seed": {"seed": None}}

        def spawn(*args: object) -> dict[str, object]:
            with pytest.raises(launch_admission.LaunchAdmissionBusy), launch_admission.guard(path):
                pytest.fail("process creation must hold admission")
            events.append("spawn")
            return {"ok": True, "session": "wt-wtR", "new_pane": "%3"}

        monkeypatch.setattr(bridge_seed_delivery, "claim", claim)
        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        assert m.cmd_embody(_ns(
            worktree_id="wtR", bridge_seed_operation="operation", bridge_scope_id="scope",
        )) == 0
        assert json.loads(capfd.readouterr().out)["created"] is True
        assert events == ["claim", "spawn"]
        with launch_admission.guard(path):
            pass

    def test_native_owner_starting_during_seed_preparation_is_rechecked_under_admission(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from agent_worktrees import embody_completion, launch_admission

        self._stub_existing(monkeypatch, tmp_path)
        started = {"value": False}

        def prepare(*args: object, **kwargs: object) -> tuple[list[str], str]:
            started["value"] = True
            return ["copilot"], "prepared-seed"

        def liveness(session: str) -> Literal["live", "dead"]:
            if started["value"]:
                with pytest.raises(launch_admission.LaunchAdmissionBusy), launch_admission.guard(
                    tmp_path / "wtR.yaml",
                ):
                    pytest.fail("the final liveness check must hold admission")
                return "live"
            return "dead"

        monkeypatch.setattr(embody_completion, "prepare_startup_seed", prepare)
        monkeypatch.setattr(embody_resume, "session_liveness", liveness)
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no duplicate"))
        assert m.cmd_embody(_ns(worktree_id="wtR", seed="next turn")) == 3
        assert "already running" in capfd.readouterr().out

    @pytest.mark.parametrize("kind", ["native", "bridge"])
    def test_mux_appearing_during_seed_preparation_is_reused_without_replaying_text(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, kind: str,
    ) -> None:
        from agent_worktrees import bridge_seed_delivery, embody_completion, launch_seed_state

        self._stub_existing(monkeypatch, tmp_path)
        started = {"value": False}

        def prepare(*args: object, **kwargs: object) -> tuple[list[str], str]:
            started["value"] = True
            return ["copilot"], "prepared-seed"

        def claim(*args: object) -> dict[str, object]:
            started["value"] = True
            return {"bridge_seed_deferred": True, "deferred_creation_seed": {"seed": None}}

        monkeypatch.setattr(sessions, "has_mux_session", lambda _: started["value"])
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda _: "%9")
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
        monkeypatch.setattr(embody_completion, "prepare_startup_seed", prepare)
        monkeypatch.setattr(bridge_seed_delivery, "claim", claim)
        monkeypatch.setattr(launch_seed_state, "claim_creation", lambda *a: pytest.fail("no reclaim"))
        monkeypatch.setattr(sessions, "mux_seed_pane", lambda *a, **k: pytest.fail("no replay"))
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no duplicate"))
        options = {"seed": "next turn"} if kind == "native" else {
            "bridge_seed_operation": "operation", "bridge_scope_id": "scope",
        }
        assert m.cmd_embody(_ns(worktree_id="wtR", **options)) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["created"] is False and result["seeded"] is False
        assert result["new_pane"] == "%9"
        if kind == "native":
            assert result["seed_unconfirmed"] and result["seed_id"] == "prepared-seed"
        else:
            assert result["bridge_seed_deferred"]

    def test_head_advancing_during_seed_preparation_refuses_the_stale_resume(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from types import SimpleNamespace
        from agent_worktrees import embody_completion

        self._stub_existing(monkeypatch, tmp_path)
        head = {"value": "original-head"}
        monkeypatch.setattr(tracking, "load_record", lambda _: SimpleNamespace(
            worktree_path="/w/wtR", head=head["value"],
        ))
        monkeypatch.setattr(sessions, "resolve_resume_target", lambda record: record.head)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")

        def prepare(*args: object, **kwargs: object) -> tuple[list[str], str]:
            head["value"] = "replacement-head"
            return ["copilot"], "prepared-seed"

        monkeypatch.setattr(embody_completion, "prepare_startup_seed", prepare)
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no stale resume"))
        assert m.cmd_embody(_ns(worktree_id="wtR", seed="next turn")) == 3
        assert "Head changed during startup preparation" in capfd.readouterr().out

    @pytest.mark.parametrize(
        "extra, resumed",
        [
            ({}, "head-1"),  # bringing a worktree back resumes its head
            ({"seed": "next turn"}, "head-1"),
            ({"seed": "carry on", "resume_head": True}, "head-1"),
            ({"fresh": True}, None),
            ({"seed": "new task", "fresh": True}, None),
            ({"copilot_args": ["--resume=other"]}, None),  # caller chose
        ],
    )
    def test_dry_run_resumes_the_head_conversation(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, extra: dict[str, object], resumed: str | None,
    ) -> None:
        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(sessions, "mux_new_session",
                            lambda *a, **k: pytest.fail("dry-run must not spawn"))
        rc = m.cmd_embody(_ns(worktree_id="wtR", dry_run=True, **extra))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["resume_session"] == resumed
        assert out["cmd"] == (["copilot", "--resume=head-1"] if resumed else ["copilot"])

    def test_seeded_default_replays_the_head_profile_instead_of_allocating_another(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from agent_worktrees import profile_assignment

        self._stub_existing(monkeypatch, tmp_path)
        selected: dict[str, object] = {}

        def select(
            *args: object, **kwargs: object,
        ) -> profile_assignment.LaunchProfileSelection:
            selected.update(kwargs)
            return profile_assignment.LaunchProfileSelection(profile=None)

        monkeypatch.setattr(m, "_launch_profile_selection", select)
        assert m.cmd_embody(_ns(
            worktree_id="wtR", seed="next turn", dry_run=True,
        )) == 0
        assert selected["resume_session"] == "head-1" and selected["allocate_new"] is False
        assert json.loads(capfd.readouterr().out)["resume_session"] == "head-1"

    def test_changed_profile_bound_head_refuses_before_claiming_startup_text(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from types import SimpleNamespace
        from agent_worktrees import embody_completion

        self._stub_existing(monkeypatch, tmp_path)
        loads = {"count": 0}

        def load(path: Path) -> SimpleNamespace:
            loads["count"] += 1
            return SimpleNamespace(
                worktree_path="/w/wtR", head="head-1" if loads["count"] <= 2 else "head-2",
            )

        monkeypatch.setattr(tracking, "load_record", load)
        monkeypatch.setattr(sessions, "resolve_resume_target", lambda record: record.head)
        monkeypatch.setattr(m, "_launch_profile_selection", lambda *a, **k: SimpleNamespace(
            profile=None, assignment=object(),
        ))
        monkeypatch.setattr(m, "_reflect_assignment", lambda *a: None)
        monkeypatch.setattr(m, "_apply_assignment_env", lambda env, selection: env)
        monkeypatch.setattr(
            embody_completion, "prepare_startup_seed", lambda *a, **k: pytest.fail("no staging"),
        )
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
        assert m.cmd_embody(_ns(worktree_id="wtR", seed="next turn")) == 3
        assert "Head changed after profile selection" in capfd.readouterr().out

    @pytest.mark.parametrize("state", ["live", "unknown"])
    def test_native_dry_run_checks_real_liveness_before_reporting_admission(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, state: str,
    ) -> None:
        from agent_worktrees import bridge_acquisition_launch

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(
            tracking, "load_record",
            lambda _: type("Rec", (), {
                "worktree_path": "/w/wtR", "resolved_head_session": "native-original",
            })(),
        )
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: state)
        rc = m.cmd_embody(_ns(
            worktree_id="wtR", dry_run=True, bridge_acquisition="native-original",
            copilot_args=[],
        ))
        assert rc == 3
        assert "stopped" in capfd.readouterr().out

    def test_native_dry_run_advertises_the_verified_owner_contract(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from agent_worktrees import bridge_acquisition_launch

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(
            tracking, "load_record",
            lambda _: type("Rec", (), {
                "worktree_path": "/w/wtR", "resolved_head_session": "native-original",
            })(),
        )
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: "dead")
        rc = m.cmd_embody(_ns(
            worktree_id="wtR", dry_run=True, bridge_acquisition="native-original",
            require_native_admission=True, copilot_args=[],
        ))
        assert rc == 0
        result = json.loads(capfd.readouterr().out)
        assert type(result["native_admission_version"]) is int
        assert result["native_admission_version"] == 1
        assert result["resume_session"] == "native-original"

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_native_embody_replays_profile_without_new_allocation(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, dry_run: bool,
    ) -> None:
        from agent_worktrees import bridge_acquisition_launch, profile_assignment

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(
            tracking, "load_record",
            lambda _: type("Rec", (), {
                "worktree_path": "/w/wtR", "resolved_head_session": "native-original",
            })(),
        )
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: "dead")
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
        seen: list[dict[str, object]] = []
        order: list[str] = []

        def select(
            *args: object, **kwargs: object,
        ) -> profile_assignment.LaunchProfileSelection:
            seen.append(kwargs)
            return profile_assignment.LaunchProfileSelection(profile=None)

        monkeypatch.setattr(m, "_launch_profile_selection", select)
        monkeypatch.setattr(m, "_build_env", lambda *a, **kw: {"COPILOT_HOME": "selected-profile"})
        def prepare(
            args: argparse.Namespace, wt: str, cwd: str, env: dict[str, str],
        ) -> tuple[dict[str, object], Callable[[], None]]:
            assert env["COPILOT_HOME"].endswith("selected-profile")
            order.append("prepare")
            return {"cwd": cwd, "plugins": [], "logical_payloads": {}}, lambda: None
        monkeypatch.setattr(bridge_acquisition_launch, "prepare_plugins", prepare)
        def spawn(*args: object, **kwargs: object) -> dict[str, object]:
            assert order == ["prepare"]
            order.append("spawn")
            return {"ok": True, "session": "wt-wtR", "new_pane": "%5"}
        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        assert m.cmd_embody(_ns(
            worktree_id="wtR", dry_run=dry_run, bridge_acquisition="native-original",
            require_native_admission=True, copilot_args=[],
            require_plugin_preparation=True, bridge_plugin_request="synthetic-request",
        )) == 0
        assert seen[0]["resume_session"] == "native-original"
        assert seen[0]["allocate_new"] is False
        assert json.loads(capfd.readouterr().out)["resume_session"] == "native-original"
        assert order == ([] if dry_run else ["prepare", "spawn"])

    def test_plugin_preparation_failure_proves_no_native_spawn(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        from types import SimpleNamespace
        from agent_worktrees import bridge_acquisition_launch

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(tracking, "load_record", lambda _: SimpleNamespace(
            worktree_path="/w/wtR", resolved_head_session="native-original", status="active",
        ))
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: "dead")
        def fail(*args: object) -> NoReturn:
            raise ValueError("original marketplace origin missing")
        monkeypatch.setattr(bridge_acquisition_launch, "prepare_plugins", fail)
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **kw: pytest.fail("must not spawn"))
        assert m.cmd_embody(_ns(
            worktree_id="wtR", bridge_acquisition="native-original", copilot_args=[],
            require_plugin_preparation=True, bridge_plugin_request="synthetic-request",
        )) == 3
        outcome = json.loads(capfd.readouterr().out)
        assert outcome["plugin_preparation_version"] == 1
        assert outcome["native_launch_started"] is False
        assert outcome["worktree_id"] == "wtR"

    def test_bridge_owned_seed_never_enters_tty_and_preserves_resume_default(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from types import SimpleNamespace
        from agent_worktrees import bridge_seed_delivery

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(tracking, "load_record", lambda _: SimpleNamespace(
            worktree_path="/w/wtR", resolved_head_session="native-original", status="active",
        ))
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
        report = {"bridge_seed_deferred": True, "bridge_seed_operation": "operation",
                  "deferred_creation_seed": {"seed": {"text": "creation task"}}}
        monkeypatch.setattr(bridge_seed_delivery, "claim", lambda *args: report)
        monkeypatch.setattr(sessions, "mux_new_session", lambda *args, **kwargs: {
            "ok": True, "session": "wt-wtR", "new_pane": "%5",
        })
        monkeypatch.setattr(sessions, "mux_seed_pane", lambda *args, **kwargs: pytest.fail("never TTY"))
        assert m.cmd_embody(_ns(
            worktree_id="wtR", bridge_scope_id="scope", bridge_seed_operation="operation",
            bridge_seed_pending=True, copilot_args=["--no-ask-user"],
        )) == 0
        outcome = json.loads(capfd.readouterr().out)
        assert outcome["bridge_seed_deferred"] is True and outcome["seeded"] is False
        assert outcome["deferred_creation_seed"]["seed"]["text"] == "creation task"
        assert outcome["resume_session"] == "head-1"

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_fresh_bridge_embody_uses_armed_allocation_not_native_replay(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, dry_run: bool,
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock
        from agent_worktrees import bridge_acquisition_launch, config, profile_assignment

        self._stub_existing(monkeypatch, tmp_path)
        cfg = cast(_MutableProfileConfigFixture, config.load_config())
        profile = config.CopilotProfile(name="fixture-selected", label="Fixture")
        cfg.copilot_profiles = [profile]
        cfg.profile_assignment = config.ProfileAssignmentPolicy(
            name="fixture-policy", mode="balanced-random", armed=True,
            profiles=(profile.name,), eligible_lanes=("new",),
        )
        cfg.default_repo.worktree_root = str(tmp_path / "worktrees")
        monkeypatch.setattr(config, "load_config", lambda: cfg)
        monkeypatch.setattr(tracking, "load_record", lambda _: SimpleNamespace(
            worktree_path="/w/wtR", resolved_head_session="native-original", status="active",
        ))
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: "dead")
        replay = Mock(side_effect=AssertionError("fresh must not replay a conversation profile"))
        allocate = Mock(return_value=profile_assignment.LaunchProfileSelection(profile=profile))
        monkeypatch.setattr(profile_assignment, "replay", replay)
        monkeypatch.setattr(profile_assignment, "allocate_best_effort", allocate)
        selected: list[config.CopilotProfile | None] = []

        def build(
            _config: config.Config, _args: argparse.Namespace, _cwd: str, *,
            profile: config.CopilotProfile | None, **kwargs: object,
        ) -> list[str]:
            selected.append(profile)
            return ["copilot"]

        monkeypatch.setattr(m, "_build_launch_cmd", build)
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **kw: {
            "ok": True, "session": "wt-wtR", "new_pane": "%5",
        })
        assert m.cmd_embody(_ns(
            worktree_id="wtR", dry_run=dry_run, bridge_acquisition="fresh", copilot_args=[],
        )) == 0
        replay.assert_not_called()
        assert allocate.call_count == (0 if dry_run else 1)
        assert selected == [None if dry_run else profile]
        assert json.loads(capfd.readouterr().out)["resume_session"] is None

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_native_embody_refuses_finalizing_at_actual_admission(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, dry_run: bool,
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock
        from agent_worktrees import bridge_acquisition_launch

        self._stub_existing(monkeypatch, tmp_path)
        record = SimpleNamespace(
            worktree_path="/w/wtR", resolved_head_session="native-original", status="active",
        )
        reads = 0

        def load(_path: Path) -> SimpleNamespace:
            nonlocal reads
            reads += 1
            if reads >= (2 if dry_run else 3):
                record.status = "finalizing"
            return record

        monkeypatch.setattr(tracking, "load_record", load)
        monkeypatch.setattr(bridge_acquisition_launch, "session_liveness", lambda _: "dead")
        spawn = Mock(side_effect=AssertionError("finalizing worktree must not spawn"))
        monkeypatch.setattr(sessions, "mux_new_session", spawn)
        assert m.cmd_embody(_ns(
            worktree_id="wtR", dry_run=dry_run, bridge_acquisition="native-original",
            require_native_admission=True, copilot_args=[],
        )) == 3
        assert "finalizing" in capfd.readouterr().out
        spawn.assert_not_called()

    def test_actual_mux_launch_respects_an_acp_owner_admission_fence(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        from agent_worktrees import launch_admission

        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda _: "dead")
        monkeypatch.setattr(
            sessions, "mux_new_session", lambda *a, **k: pytest.fail("ACP owner still holds admission"),
        )
        with launch_admission.guard(tmp_path / "wtR.yaml"):
            rc = m.cmd_embody(_ns(worktree_id="wtR"))
        assert rc == 3
        assert "admission is busy" in capfd.readouterr().out

    def test_create_resumes_the_head_conversation(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda sid: "dead")
        spawned: _SpawnCapture = {}

        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **k: object,
        ) -> dict[str, object]:
            spawned["cmd"] = cmd
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%5", "error": None}

        monkeypatch.setattr(sessions, "mux_new_session", _spawn)
        rc = m.cmd_embody(_ns(worktree_id="wtR"))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["created"] is True and out["resume_session"] == "head-1"
        command = spawned["cmd"]
        assert command[1:3] == ["-m", "agent_worktrees.launch_seed_exec"]
        assert "--admission-only" in command[:command.index("--")]
        assert command[command.index("--") + 1:] == ["copilot", "--resume=head-1"]

    @pytest.mark.parametrize("state, why", [
        ("live", "already running"),  # a bare-terminal Copilot on the same conversation
        ("unknown", "can't confirm"),  # no process probe here: fail closed
    ])
    def test_a_head_that_may_still_run_is_never_forked(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path, state: str, why: str,
    ) -> None:
        self._stub_existing(monkeypatch, tmp_path)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda sid: state)
        monkeypatch.setattr(sessions, "mux_new_session",
                            lambda *a, **k: pytest.fail("must not fork a possibly-live head"))
        rc = m.cmd_embody(_ns(worktree_id="wtR"))
        assert rc == 3
        assert why in capfd.readouterr().out

    def test_the_head_is_resolved_under_the_lifecycle_fence(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        """The ledger advanced while embody waited: the session resumed is the
        one the fenced re-read names, not the one seen at preflight."""
        self._stub_existing(monkeypatch, tmp_path)
        loads = {"n": 0}

        def _load(p: Path) -> object:
            loads["n"] += 1
            head = "stale-head" if loads["n"] == 1 else "fresh-head"
            return type("Rec", (), {"worktree_path": "/w/wtR", "head": head})()

        monkeypatch.setattr(tracking, "load_record", _load)
        monkeypatch.setattr(sessions, "resolve_resume_target", lambda rec: rec.head)
        monkeypatch.setattr(embody_resume, "session_liveness", lambda sid: "dead")
        spawned: _SpawnCapture = {}

        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **k: object,
        ) -> dict[str, object]:
            spawned["cmd"] = cmd
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%5", "error": None}

        monkeypatch.setattr(sessions, "mux_new_session", _spawn)
        assert m.cmd_embody(_ns(worktree_id="wtR")) == 0
        assert loads["n"] >= 2
        command = spawned["cmd"]
        assert command[1:3] == ["-m", "agent_worktrees.launch_seed_exec"]
        assert "--admission-only" in command[:command.index("--")]
        assert command[command.index("--") + 1:] == ["copilot", "--resume=fresh-head"]
        assert json.loads(capfd.readouterr().out)["resume_session"] == "fresh-head"


# -- cmd_embody --anchor: deliver directly in the anchor, no worktree ------
def _stub_anchor_config(monkeypatch: pytest.MonkeyPatch, *, repo_name: str | None = "example-web", anchor: str = "/w/anchor") -> None:
    _stub_config(monkeypatch)
    class _Cfg:
        repos: dict[str, config.RepoConfig] = {}
        default_repo = type("Repo", (), {"anchor": anchor})()
        repo_name: str | None
    _Cfg.repo_name = repo_name
    monkeypatch.setattr(config, "load_config", lambda: _Cfg())
    monkeypatch.setattr(m, "_preflight_launch", lambda c, a, w: LaunchPreflight())
    monkeypatch.setattr(m, "_build_launch_cmd", lambda c, a, w, **k: ["copilot"])
    monkeypatch.setattr(m, "_build_env", lambda p, s=None, work_dir=None: {})
    monkeypatch.setattr(m, "_repo_session_env", lambda c, w="": {})


class TestCmdEmbodyAnchor:
    @pytest.mark.parametrize("live, dry_run", [(True, False), (True, True), (False, True)])
    def test_existing_or_preview_anchor_does_not_claim_a_bridge_seed(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], live: bool, dry_run: bool,
    ) -> None:
        from agent_worktrees import bridge_seed_delivery

        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda _: live)
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda _: "%1")
        monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("no spawn"))
        monkeypatch.setattr(bridge_seed_delivery, "claim", lambda *a: pytest.fail("no claim"))
        assert m.cmd_embody(_ns(
            anchor=True, dry_run=dry_run, bridge_seed_operation="operation",
        )) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["session"] == "wt-anchor-example-web"
        if dry_run:
            assert result["dry_run"]
        else:
            assert result["created"] is False

    def test_anchor_mutually_exclusive_with_worktree_id(self, capfd: pytest.CaptureFixture[str]) -> None:
        rc = m.cmd_embody(_ns(anchor=True, worktree_id="x"))
        assert rc == 2
        assert "mutually exclusive" in capfd.readouterr().out

    def test_anchor_mutually_exclusive_with_new(self, capfd: pytest.CaptureFixture[str]) -> None:
        rc = m.cmd_embody(_ns(anchor=True, new=True))
        assert rc == 2
        assert "mutually exclusive" in capfd.readouterr().out

    def test_anchor_requires_active_project(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch, repo_name=None, anchor="")
        rc = m.cmd_embody(_ns(anchor=True))
        assert rc == 2
        assert "requires an active project" in capfd.readouterr().out

    def test_anchor_creates_session_at_the_anchor_path_no_worktree_record(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    ) -> None:
        _stub_anchor_config(monkeypatch, repo_name="example-web", anchor="/w/example-web")
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        spawned: _SpawnCapture = {}

        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **k: object,
        ) -> dict[str, object]:
            spawned["wt"] = wt
            spawned["wd"] = wd
            spawned["cmd"] = cmd
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%7", "error": None}

        monkeypatch.setattr(sessions, "mux_new_session", _spawn)
        monkeypatch.setattr(tracking, "load_record", lambda p: pytest.fail(
            "anchor mode must never look up a worktree tracking record"
        ))

        rc = m.cmd_embody(_ns(anchor=True))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["ok"] is True
        assert out["anchor"] is True
        assert out["worktree_id"] == "anchor-example-web"
        assert out["session"] == "wt-anchor-example-web"
        assert out["work_dir"] == "/w/example-web"
        assert out["created"] is True and out["resumed"] is False
        assert spawned == {
            "wt": "anchor-example-web", "wd": "/w/example-web", "cmd": ["copilot"],
        }

    def test_anchor_resumes_an_already_live_session(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: True)
        monkeypatch.setattr(sessions, "mux_active_pane", lambda w: "%2")
        monkeypatch.setattr(sessions, "mux_copilot_pane", lambda w: None)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: pytest.fail("must not spawn a duplicate"),
        )

        rc = m.cmd_embody(_ns(anchor=True))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["created"] is False and out["resumed"] is True
        assert out["anchor"] is True
        assert out["new_pane"] == "%2"

    def test_anchor_seeds_the_first_turn(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda wt, wd, cmd, env, **k: {
                "ok": True, "session": f"wt-{wt}", "new_pane": "%4", "error": None,
            },
        )
        seeded: dict[str, object] = {}

        def _seed(pane: str, seed: str, **k: object) -> dict[str, object]:
            seeded.update(pane=pane, seed=seed)
            return {"ok": True, "sent": True, "ready": True, "submitted": True, "reason": None}

        monkeypatch.setattr(sessions, "mux_seed_pane", _seed)

        rc = m.cmd_embody(_ns(anchor=True, seed="explore the repo"))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["seeded"] is True
        assert seeded == {"pane": "%4", "seed": "explore the repo"}

    def test_anchor_late_join_never_seeds_or_claims_creation(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {
                "ok": True, "created": False, "session": "wt-anchor-example-web",
                "new_pane": None, "error": None,
            },
        )
        monkeypatch.setattr(
            sessions, "mux_seed_pane", lambda *a, **k: pytest.fail("late-join seed"),
        )
        assert m.cmd_embody(_ns(anchor=True, seed="do not send")) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["created"] is False and result["resumed"] is True

    def test_anchor_dry_run_reports_plan_without_spawning(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: pytest.fail("dry-run must not spawn"),
        )

        rc = m.cmd_embody(_ns(anchor=True, dry_run=True))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["dry_run"] is True
        assert out["anchor"] is True
        assert out["would"] == "create"
        assert out["worktree_id"] == "anchor-example-web"

    def test_anchor_spawn_failure_exits_4(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: {"ok": False, "session": "wt-anchor-example-web",
                             "new_pane": None, "error": "boom"},
        )

        rc = m.cmd_embody(_ns(anchor=True))

        assert rc == 4
        assert "boom" in capfd.readouterr().out



class TestEmbodyLaunchPassthrough:
    """`--copilot-arg` / `--bridge-scope-id` (venue CLI-mode detached launch)."""

    def _spawn_capture(self, monkeypatch: pytest.MonkeyPatch) -> _SpawnCapture:
        spawned: _SpawnCapture = {}

        def _spawn(
            wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **k: object,
        ) -> dict[str, object]:
            spawned["wt"] = wt
            spawned["env"] = dict(env or {})
            return {"ok": True, "session": f"wt-{wt}", "new_pane": "%9", "error": None}

        monkeypatch.setattr(sessions, "has_mux_session", lambda w: False)
        monkeypatch.setattr(sessions, "mux_new_session", _spawn)
        return spawned

    def test_parser_accepts_repeatable_copilot_args_and_scope(self) -> None:
        parser = m.build_parser()
        for verb in ("embody", "copilot"):
            args = parser.parse_args([
                verb, "--anchor",
                "--copilot-arg=--plugin-dir=/stage/example-agent",
                "--copilot-arg=--no-ask-user",
                "--bridge-scope-id", "anchor-example-web@cs-1",
            ])
            assert args.copilot_args == [
                "--plugin-dir=/stage/example-agent", "--no-ask-user",
            ]
            assert args.bridge_scope_id == "anchor-example-web@cs-1"

    def test_parser_defaults_are_inert(self) -> None:
        args = m.build_parser().parse_args(["embody", "--anchor"])
        assert args.copilot_args == []
        assert args.bridge_scope_id is None

    def test_anchor_exports_bridge_scope_but_keeps_mux_name(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        spawned = self._spawn_capture(monkeypatch)

        rc = m.cmd_embody(_ns(anchor=True, bridge_scope_id="anchor-example-web@cs-1"))

        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["session"] == "wt-anchor-example-web"
        assert spawned["wt"] == "anchor-example-web"
        assert spawned["env"]["AGENT_BRIDGE_SCOPE_ID"] == "anchor-example-web@cs-1"

    def test_no_scope_means_no_env_override(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        spawned = self._spawn_capture(monkeypatch)

        assert m.cmd_embody(_ns(anchor=True)) == 0
        assert "AGENT_BRIDGE_SCOPE_ID" not in spawned["env"]

    def test_copilot_args_reach_the_launch_builder(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        _stub_anchor_config(monkeypatch)
        self._spawn_capture(monkeypatch)
        seen: dict[str, list[str]] = {}

        def _build(
            c: config.Config, a: argparse.Namespace, w: str, **k: object,
        ) -> list[str]:
            seen["copilot_args"] = list(getattr(a, "copilot_args", []))
            return ["copilot", *seen["copilot_args"]]

        monkeypatch.setattr(m, "_build_launch_cmd", _build)

        rc = m.cmd_embody(_ns(anchor=True, copilot_args=["--plugin-dir=/p"]))

        assert rc == 0
        assert seen["copilot_args"] == ["--plugin-dir=/p"]

    @pytest.mark.parametrize(
        "bad", ["--acp", "--stdio", "-p", "--prompt=do it", "-i", "--interactive=x"],
    )
    def test_mode_changing_copilot_args_are_refused(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], bad: str) -> None:
        _stub_anchor_config(monkeypatch)
        monkeypatch.setattr(
            sessions, "mux_new_session",
            lambda *a, **k: pytest.fail("a refused passthrough must not spawn"),
        )

        rc = m.cmd_embody(_ns(anchor=True, copilot_args=[bad]))

        assert rc == 2
        assert "not allowed" in capfd.readouterr().out

    def test_worktree_path_also_exports_bridge_scope(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _stub_config(monkeypatch)
        spawned = self._spawn_capture(monkeypatch)
        wt_root = tmp_path / "trk"
        wt_root.mkdir()
        (wt_root / "wt1.yaml").write_text("x")
        monkeypatch.setattr(config, "tracking_dir", lambda: wt_root)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: r)

        class _Rec:
            worktree_id = "wt1"
            worktree_path = str(tmp_path)
            branch = None
            repo = None
            kind = "session"
            status = "active"

        monkeypatch.setattr(tracking, "load_record", lambda p: _Rec())
        monkeypatch.setattr(m, "_unsupported_hosted_launch", lambda r, v: None)
        monkeypatch.setattr(
            m, "_launch_profile_selection",
            lambda *a, **k: profile_assignment.LaunchProfileSelection(profile=None),
        )
        monkeypatch.setattr(m, "_reflect_assignment", lambda r, s: None)
        monkeypatch.setattr(
            m, "_apply_assignment_env", lambda env, s: env,
        )
        monkeypatch.setattr(
            m, "_repo_for_record",
            lambda c, r: type("R", (), {"worktree_root": str(tmp_path)})(),
        )

        rc = m.cmd_embody(_ns(worktree_id="wt1", bridge_scope_id="scope-x"))

        assert rc == 0, capfd.readouterr().out
        assert spawned["env"]["AGENT_BRIDGE_SCOPE_ID"] == "scope-x"
