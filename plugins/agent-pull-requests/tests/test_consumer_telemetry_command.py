"""Optional ``pull_requests.lifecycle.v1`` records for finite CLI runs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import consumer_telemetry
from process_telemetry.finite_owner import capability

_RECEIVER = """\
import json, os, sys
from pathlib import Path
with Path("readback.jsonl").open("a", encoding="utf-8") as output:
    for line in sys.stdin:
        output.write(json.dumps({"record": json.loads(line), "cwd": os.getcwd()}) + "\\n")
"""


def _admit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "harness root"
    root.mkdir()
    (root / "receiver.py").write_text(_RECEIVER, encoding="utf-8")
    (root / ".agent-telemetry").mkdir()
    (root / ".agent-telemetry" / "config.json").write_text(json.dumps({
        "schema_version": 1, "mode": "command",
        "command": {"argv": [sys.executable, "-I", "receiver.py"]},
    }), encoding="utf-8")
    install = tmp_path / "install"
    install.mkdir()
    (install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(root),
    }), encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: install)
    return root


def _readback(root: Path) -> list[dict[str, Any]]:
    path = root / "readback.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["record"] for line in path.read_text(encoding="utf-8").splitlines()]


def _run(monkeypatch: pytest.MonkeyPatch, argv: list[str], main: Any) -> int:
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", *argv])
    return consumer_telemetry.instrument(main)()


@pytest.mark.parametrize(("argv", "expected"), [
    (["create", "--title", "t", "--json"], "create"),
    (["-p", "demo", "create", "--json"], "create"),
    (["-pdemo", "status", "--json"], "status"),
    (["-p=demo", "status", "--json"], "status"),
    (["--proj", "demo", "status", "--json"], "status"),
    (["--proj=demo", "status", "--json"], "status"),
    (["--project", "demo", "status", "--json"], "status"),
    (["--project=demo", "wait", "--until", "any"], "wait"),
    (["push", "--json"], "push"),
    (["update", "--push", "--title", "t"], "update"),
    (["merge", "--now", "--json"], "merge"),
    (["checks", "--repo", "o/r", "--number", "1"], "checks"),
    (["list", "--repo", "o/r"], "list"),
    (["ready", "--json"], "ready"),
    (["nudge", "--json"], "nudge"),
    (["complete", "--json"], "complete"),
    (["cursor", "--repo", "o/r", "--number", "1"], "cursor"),
    (["diff", "--json"], "diff"),
    (["threads", "--json"], "threads"),
    (["comment", "--body", "hi"], "comment"),
    (["review", "--approve"], "review"),
    (["abandon", "--reason", "r"], "abandon"),
    (["set", "--number", "7"], "set"),
    (["research"], "research"),
    (["bar"], "bar"),
    (["rounds"], "rounds"),
    (["pr-status", "--json"], "status"),
    (["create-pr", "--json"], "create"),
    (["pr-watch", "cursor", "o/r", "1"], "cursor"),
    (["pr-watch", "wait", "o/r", "1"], "wait"),
    (["pr-merge", "1", "--now"], "merge"),
    (["create", "--dry-run"], None),
    (["create", "--dry"], None),
    (["push", "--dry-run"], None),
    (["update", "--push", "--dry-run"], None),
    (["merge", "--now", "--dry-run"], None),
    (["merge", "--repo", "o/r", "--number", "1", "--dr"], None),
    (["complete", "--dry-run"], None),
    (["ready", "--dry-run"], None),
    (["nudge", "--dry-run"], None),
    (["comment", "--body", "hi", "--dry-run"], None),
    (["review", "--approve", "--dry-run"], None),
    (["create", "--help"], None),
    (["status", "-hh"], None),
    (["status", "-hhh"], None),
    (["bar", "--", "--help"], None),
    (["rounds", "--", "--help"], None),
    (["bar", "--json", "--", "-h"], None),
    (["rounds", "--json", "--", "-hh"], None),
    (["--project", "demo", "--help"], None),
    (["--version"], None),
    (["serve"], None),
    (["stop"], None),
    (["restart"], None),
    (["watch", "status"], None),
    (["version"], None),
    (["__source-start"], None),
    ([], None),
])
def test_classify_maps_observed_author_verbs_and_skips_previews_and_daemons(
    argv: list[str], expected: str | None,
) -> None:
    assert consumer_telemetry.classify(argv) == expected


@pytest.mark.parametrize("argv", [
    ["-p", "demo", "status", "--repo", "owner/repo", "--number", "7"],
    ["-pdemo", "status", "--repo", "owner/repo", "--number", "7"],
    ["-p=demo", "status", "--repo", "owner/repo", "--number", "7"],
    ["--proj", "demo", "status", "--repo", "owner/repo", "--number", "7"],
    ["--proj=demo", "status", "--repo", "owner/repo", "--number", "7"],
    ["--project=demo", "status", "--repo", "owner/repo", "--number", "7"],
])
def test_project_option_forms_match_root_parser_and_classifier(argv: list[str]) -> None:
    from agent_pull_requests.__main__ import build_parser

    parsed = build_parser().parse_args(argv)
    assert parsed.command == "status"
    assert parsed.project in ("demo", "=demo")
    assert consumer_telemetry.classify(argv) == "status"


def test_merge_dr_prefix_matches_parser_and_skips_telemetry() -> None:
    from agent_pull_requests.__main__ import build_parser

    argv = ["merge", "--repo", "owner/repo", "--number", "1", "--dr"]
    parsed = build_parser().parse_args(argv)
    assert parsed.dry_run is True
    assert consumer_telemetry.classify(argv) is None


def test_legacy_install_runs_unchanged_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: tmp_path)
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("argv", [
    ["--help"], ["--version"], ["serve"],
    ["status", "-hh"], ["bar", "--", "--help"], ["rounds", "--json", "--", "-h"],
    ["create", "--dry-run"], ["merge", "--dry-run"], ["merge", "--dr"],
    ["ready", "--dry-run"], ["nudge", "--dry-run"],
    ["comment", "--body", "hi", "--dry-run"], ["review", "--approve", "--dry-run"],
])
def test_unobserved_verbs_never_read_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    lookups: list[str] = []

    def _track() -> Path:
        lookups.append("install_dir")
        return tmp_path

    monkeypatch.setattr(consumer_telemetry, "_resolve_policy_dir", _track)
    assert _run(monkeypatch, argv, lambda: 0) == 0
    assert lookups == []


def test_admitted_command_emits_closed_content_free_record_to_real_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _admit(tmp_path, monkeypatch)
    rc = _run(
        monkeypatch,
        ["--project", "demo", "create", "--repo", "owner/secret-repo", "--title", "secret"],
        lambda: 0,
    )
    assert rc == 0
    rc_fail = _run(monkeypatch, ["wait", "--repo", "owner/secret-repo", "--number", "9"], lambda: 2)
    assert rc_fail == 2

    records = _readback(root)
    if sys.platform.startswith("linux") or sys.platform == "win32":
        assert len(records) == 2
        first, second = records
        assert first["source"] == "agent-pull-requests"
        assert first["source_schema"] == "pull_requests.lifecycle.v1"
        assert first["event"]["kind"] == "pr"
        assert first["event"]["action"] == "create"
        assert first["event"]["outcome"] == "success"
        assert first["event"]["reason"] == "none"
        assert isinstance(first["event"]["duration_ms"], int)
        serialized = json.dumps(records)
        assert "secret-repo" not in serialized
        assert "secret" not in serialized

        assert second["event"]["action"] == "wait"
        assert second["event"]["outcome"] == "failure"
        assert second["event"]["reason"] == "other"
    else:
        assert records == []


def test_policy_dir_prefers_validated_installation_state_root_and_refuses_invalid_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_pull_requests import watch_invocation

    legacy_dir = tmp_path / "legacy"
    managed_state = tmp_path / "managed-state"
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: legacy_dir)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # _resolve_policy_dir must NEVER re-run WatchInvocation.capture() or fresh_installation().
    monkeypatch.setattr(
        watch_invocation.WatchInvocation, "capture",
        classmethod(lambda cls, **_k: (_ for _ in ()).throw(AssertionError("unexpected recapture"))),
    )
    inv_with_state = SimpleNamespace(
        installation=SimpleNamespace(state_root=managed_state),
        fresh_installation=lambda: (_ for _ in ()).throw(AssertionError("unexpected fresh_installation")),
    )
    # Uninstrumented commands (e.g. `version`) must skip note_validated_invocation entirely.
    state_tok = consumer_telemetry._validated_state_root.set(consumer_telemetry._UNSET)
    inst_tok = consumer_telemetry._instrumented_run.set(False)
    try:
        consumer_telemetry.note_validated_invocation(inv_with_state)
        assert consumer_telemetry._validated_state_root.get() is consumer_telemetry._UNSET

        # Instrumented commands record invocation.installation.state_root directly.
        consumer_telemetry._instrumented_run.set(True)
        consumer_telemetry.note_validated_invocation(inv_with_state)
        assert consumer_telemetry._resolve_policy_dir() == managed_state

        # When COPILOT_EXTENSIONS_CONTEXT is set and validation never recorded a
        # state root (e.g. failed validation), skip telemetry instead of using legacy.
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "invalid-context.json"))
        consumer_telemetry._validated_state_root.set(consumer_telemetry._UNSET)
        assert consumer_telemetry._resolve_policy_dir() is None

        consumer_telemetry.note_validated_invocation(SimpleNamespace(installation=None))
        assert consumer_telemetry._resolve_policy_dir() is None
    finally:
        consumer_telemetry._validated_state_root.reset(state_tok)
        consumer_telemetry._instrumented_run.reset(inst_tok)


def test_peer_telemetry_env_and_snapshot_admission_survive_mid_command_config_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unadmitted install: cached as absent; even if policy appears mid-command,
    # admission stays consistent for the whole invocation and peer env stays empty.
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    empty_install = tmp_path / "empty"
    empty_install.mkdir()
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: empty_install)
    seen_unadmitted: list[dict[str, str]] = []

    def _capture_unadmitted() -> int:
        seen_unadmitted.append(consumer_telemetry.peer_telemetry_env())
        # Adding a policy file mid-command must not flip the cached absent result.
        (empty_install / "consumer-telemetry.json").write_text(
            json.dumps({"schema_version": 1, "root": str(tmp_path)}), encoding="utf-8",
        )
        return 0

    assert _run(monkeypatch, ["create", "--json"], _capture_unadmitted) == 0
    assert seen_unadmitted == [{}]

    # Admitted install: snapshotted before Worktrees runs; deleting policy and
    # config mid-command still delivers to the originally snapshotted receiver.
    root = _admit(tmp_path, monkeypatch)
    seen_admitted: list[dict[str, str]] = []

    def _capture_admitted() -> int:
        seen_admitted.append(consumer_telemetry.peer_telemetry_env())
        policy_dir = consumer_telemetry.install_dir()
        assert policy_dir is not None
        (policy_dir / "consumer-telemetry.json").unlink()
        (root / ".agent-telemetry" / "config.json").unlink()
        return 0

    assert _run(monkeypatch, ["create", "--json"], _capture_admitted) == 0
    assert seen_admitted == [{consumer_telemetry.PEER_TELEMETRY_OWNED_ENV: "1"}]
    records = _readback(root)
    if sys.platform.startswith("linux") or sys.platform == "win32":
        assert len(records) == 1
        assert records[0]["event"]["action"] == "create"
    else:
        assert records == []


def test_native_command_clears_inherited_handoff_marker_and_peer_launch_forwards_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from agent_pull_requests import _peer_launch, native_command

    seen_envs: list[dict[str, str]] = []

    def _fake_owned(
        argv: list[str], *, env: dict[str, str], **_: Any,
    ) -> subprocess.CompletedProcess[str]:
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(native_command, "run_caller_owned", _fake_owned)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # 1. Unadmitted Pull Requests clears an inherited `1` marker.
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: tmp_path / "missing")
    monkeypatch.setenv(consumer_telemetry.PEER_TELEMETRY_OWNED_ENV, "1")
    assert _run(
        monkeypatch, ["create", "--json"],
        lambda: (native_command.run_command(["wt", "create-pr"], timeout=5.0), 0)[1],
    ) == 0
    assert consumer_telemetry.PEER_TELEMETRY_OWNED_ENV not in seen_envs[-1]

    # 2. Admitted Pull Requests replaces an inherited `0` marker with `1`,
    # including when Windows wraps a `.ps1` Worktrees shim into a PowerShell host argv.
    _admit(tmp_path, monkeypatch)
    monkeypatch.setenv(consumer_telemetry.PEER_TELEMETRY_OWNED_ENV, "0")
    assert _run(
        monkeypatch, ["create", "--json"],
        lambda: (native_command.run_command(["wt", "create-pr"], timeout=5.0), 0)[1],
    ) == 0
    assert seen_envs[-1].get(consumer_telemetry.PEER_TELEMETRY_OWNED_ENV) == "1"

    monkeypatch.setattr(native_command, "_windows_powershell", lambda: str(tmp_path / "pwsh.exe"))
    assert _run(
        monkeypatch, ["create", "--json"],
        lambda: (native_command.run_command(["agent-worktrees.ps1", "create-pr"], timeout=5.0), 0)[1],
    ) == 0
    assert seen_envs[-1].get(consumer_telemetry.PEER_TELEMETRY_OWNED_ENV) == "1"

    # 2b. Non-PR-emitting delegated calls (e.g. `pr-watch wait`) must NOT start a
    # telemetry writer before the wait finishes, while still emitting at exit.
    wait_dir = tmp_path / "wait-case"
    wait_dir.mkdir()
    root_wait = _admit(wait_dir, monkeypatch)
    owner_during_wait: list[object] = []

    def _run_wait_delegation() -> int:
        native_command.run_command(["wt", "pr-watch", "wait", "owner/repo", "7"], timeout=5.0)
        owner_during_wait.append(consumer_telemetry._admitted_owner_cache.get())
        return 0

    assert _run(monkeypatch, ["wait", "--repo", "owner/repo", "--number", "7"], _run_wait_delegation) == 0
    assert owner_during_wait == [consumer_telemetry._UNSET]
    assert consumer_telemetry.PEER_TELEMETRY_OWNED_ENV not in seen_envs[-1]
    if sys.platform.startswith("linux") or sys.platform == "win32":
        wait_records = _readback(root_wait)
        assert len(wait_records) == 1
        assert wait_records[0]["event"]["action"] == "wait"

    # 3. Managed peer_launch forwards the marker ONLY for agent-pull-requests -> agent-worktrees.
    wt_ctx = {
        "pluginId": "agent-worktrees",
        "installReceipt": str(tmp_path / "install.json"),
        "payloadRoot": str(tmp_path / "payload"),
        "pluginRoot": str(tmp_path / "plugin"),
        "marketplaceId": "mkt",
    }
    inherited = {
        "AGENT_WORKTREES_INTERNAL_PR_PEER": "1",
        "AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED": "1",
        "AGENT_WORKTREES_UNRELATED": "strip-me",
    }
    fwd = _peer_launch.peer_environment(wt_ctx, inherited, owner="agent-pull-requests")
    assert fwd.get("AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED") == "1"
    assert fwd.get("AGENT_WORKTREES_INTERNAL_PR_PEER") == "1"
    assert "AGENT_WORKTREES_UNRELATED" not in fwd

    other_owner = _peer_launch.peer_environment(wt_ctx, inherited, owner="agent-bridge")
    assert "AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED" not in other_owner
    assert "AGENT_WORKTREES_INTERNAL_PR_PEER" not in other_owner


def test_shipped_console_and_module_entrypoints_wire_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    import subprocess
    import venv

    from agent_pull_requests import __main__ as apr_main
    from agent_pull_requests import _process_entry

    root = _admit(tmp_path, monkeypatch)

    # 1. Shipped console script entrypoint (`_process_entry.main`).
    monkeypatch.setattr(
        apr_main, "_cmd_worktree_simple",
        lambda args: (print(json.dumps({"ok": True, "action": args.command})), 0)[1],
    )
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", "research", "--json"])
    assert _process_entry.main() == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "action": "research"}

    # 2. Shipped `python -m agent_pull_requests` inside a verified legacy slot via real subprocess.
    slot_install = tmp_path / "slot-install"
    slot_dir = slot_install / "versions" / "0.1.0"
    slot_dir.parent.mkdir(parents=True)
    venv.create(slot_dir, with_pip=False)
    (slot_dir / ".install-complete.json").write_text(
        json.dumps({"version": "0.1.0"}), encoding="utf-8",
    )
    (slot_install / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-pull-requests",
        "source": {"plugin": "agent-pull-requests"},
        "venv": str(slot_dir.resolve()),
    }), encoding="utf-8")
    slot_python = slot_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    (slot_install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(root),
    }), encoding="utf-8")
    env = {
        k: v for k, v in os.environ.items()
        if k != "COPILOT_EXTENSIONS_CONTEXT"
    }
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    # `cursor --repo owner/repo --number 1` with an invalid worktrees command exits nonzero
    # cleanly without touching any network, proving `python -m` emits a failure record.
    proc = subprocess.run(
        [
            str(slot_python), "-m", "agent_pull_requests",
            "cursor", "--repo", "owner/repo", "--number", "1",
            "--worktrees-command", str(tmp_path / "missing-worktrees"),
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode != 0
    # `--help` through `python -m` must remain unobserved.
    proc_help = subprocess.run(
        [str(slot_python), "-m", "agent_pull_requests", "--help"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc_help.returncode == 0
    assert "agent-pull-requests" in proc_help.stdout

    records = _readback(root)
    if sys.platform.startswith("linux") or sys.platform == "win32":
        actions = [(r["event"]["action"], r["event"]["outcome"]) for r in records]
        assert actions == [("research", "success"), ("cursor", "failure")]
    else:
        assert records == []


def test_invalid_policy_fails_open_and_preserves_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = tmp_path / "install"
    install.mkdir()
    (install / "consumer-telemetry.json").write_text("{not valid json", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: install)
    assert _run(monkeypatch, ["merge", "--now"], lambda: 0) == 0


def test_custom_legacy_install_dir_uses_own_policy_and_does_not_inherit_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _make_harness(name: str) -> Path:
        root = tmp_path / name
        root.mkdir()
        (root / "receiver.py").write_text(_RECEIVER, encoding="utf-8")
        (root / ".agent-telemetry").mkdir()
        (root / ".agent-telemetry" / "config.json").write_text(json.dumps({
            "schema_version": 1, "mode": "command",
            "command": {"argv": [sys.executable, "-I", "receiver.py"]},
        }), encoding="utf-8")
        return root

    default_home = tmp_path / "default-home"
    default_install = default_home / ".agent-pull-requests"
    default_install.mkdir(parents=True)
    default_harness = _make_harness("default-harness")
    (default_install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(default_harness),
    }), encoding="utf-8")

    custom_root = tmp_path / "custom-install"
    custom_slot = custom_root / "versions" / "0.1.0"
    custom_slot.mkdir(parents=True)
    (custom_slot / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (custom_slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.1.0"}), encoding="utf-8",
    )
    (custom_root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-pull-requests",
        "source": {"plugin": "agent-pull-requests"},
        "venv": str(custom_slot.resolve()),
    }), encoding="utf-8")
    base_prefix = tmp_path / "base-python"
    base_prefix.mkdir()

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("HOME", str(default_home))
    monkeypatch.setenv("USERPROFILE", str(default_home))
    monkeypatch.setattr(sys, "prefix", str(custom_slot))
    monkeypatch.setattr(sys, "base_prefix", str(base_prefix))

    # 1. Custom installation without a policy does NOT inherit ~/.agent-pull-requests.
    assert consumer_telemetry.install_dir() == custom_root.resolve()
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []

    # 2. Custom installation with its own policy exports only to its own harness.
    custom_harness = _make_harness("custom-harness")
    (custom_root / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(custom_harness),
    }), encoding="utf-8")
    assert _run(monkeypatch, ["list", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []
    if sys.platform.startswith("linux") or sys.platform == "win32":
        records = _readback(custom_harness)
        assert len(records) == 1
        assert records[0]["event"]["action"] == "list"

    # 2b. Source-application install layout (`versions/<ver>/.venv` + `install-success.json`
    # + `application.json`) honors its own policy and never inherits the default one.
    app_root = tmp_path / "app-install"
    app_slot = app_root / "versions" / "0.2.0"
    app_venv = app_slot / ".venv"
    app_venv.mkdir(parents=True)
    (app_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (app_slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.2.0"}), encoding="utf-8",
    )
    (app_slot / "install-success.json").write_text(
        json.dumps({"state": "installed", "version": "0.2.0"}), encoding="utf-8",
    )
    (app_slot / "application.json").write_text(
        json.dumps({"name": "agent-pull-requests"}), encoding="utf-8",
    )
    monkeypatch.setattr(sys, "prefix", str(app_venv))
    assert consumer_telemetry.install_dir() == app_root.resolve()
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []

    app_harness = _make_harness("app-harness")
    (app_root / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(app_harness),
    }), encoding="utf-8")
    assert _run(monkeypatch, ["checks", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []
    if sys.platform.startswith("linux") or sys.platform == "win32":
        app_records = _readback(app_harness)
        assert len(app_records) == 1
        assert app_records[0]["event"]["action"] == "checks"

    # 2c. Unverified versioned slots (missing/unreadable/wrong-service metadata) skip
    # telemetry even while the default ~/.agent-pull-requests policy is enabled.
    unverified_root = tmp_path / "unverified-checkout"
    unverified_slot = unverified_root / "versions" / "3.12"
    unverified_slot.mkdir(parents=True)
    (unverified_slot / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    unverified_harness = _make_harness("unverified-harness")
    (unverified_root / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(unverified_harness),
    }), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(unverified_slot))
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(unverified_harness) == []
    assert _readback(default_harness) == []

    # Unreadable/malformed or wrong-service manifests also skip telemetry.
    (unverified_slot / ".install-complete.json").write_text(
        json.dumps({"version": "3.12"}), encoding="utf-8",
    )
    (unverified_root / "deploy-manifest.json").write_text("{corrupt", encoding="utf-8")
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []

    (unverified_root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-worktrees",
        "source": {"plugin": "agent-worktrees"},
        "venv": str(unverified_slot.resolve()),
    }), encoding="utf-8")
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []

    # 2d. A deploy-manifest naming one environment must NOT authorize a sibling slot or
    # mismatched nested `.venv`, and application receipts authorize ONLY `slot/.venv`.
    nested_mismatch = custom_slot / ".venv"
    nested_mismatch.mkdir()
    monkeypatch.setattr(sys, "prefix", str(nested_mismatch))
    assert consumer_telemetry.install_dir() is None

    sibling_slot = custom_root / "versions" / "0.9.9"
    sibling_venv = sibling_slot / ".venv"
    sibling_venv.mkdir(parents=True)
    (sibling_slot / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (sibling_slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.9.9"}), encoding="utf-8",
    )
    monkeypatch.setattr(sys, "prefix", str(sibling_slot))
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []
    assert len(_readback(custom_harness)) == (
        1 if sys.platform.startswith("linux") or sys.platform == "win32" else 0
    )

    # Application receipts authorize ONLY `slot/.venv`, never `slot` directly.
    (sibling_slot / "install-success.json").write_text(
        json.dumps({"state": "installed", "version": "0.9.9"}), encoding="utf-8",
    )
    (sibling_slot / "application.json").write_text(
        json.dumps({"name": "agent-pull-requests"}), encoding="utf-8",
    )
    assert consumer_telemetry.install_dir() is None
    monkeypatch.setattr(sys, "prefix", str(sibling_venv))
    assert consumer_telemetry.install_dir() == custom_root.resolve()

    # 2e. Windows PowerShell 5.1 writes `deploy-manifest.json` with a UTF-8 BOM.
    bom_root = tmp_path / "bom-install"
    bom_slot = bom_root / "versions" / "0.3.0"
    bom_slot.mkdir(parents=True)
    (bom_slot / ".install-complete.json").write_text(
        json.dumps({"version": "0.3.0"}), encoding="utf-8",
    )
    (bom_root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-pull-requests",
        "source": {"plugin": "agent-pull-requests"},
        "venv": str(bom_slot.resolve()),
    }), encoding="utf-8-sig")
    monkeypatch.setattr(sys, "prefix", str(bom_slot))
    assert consumer_telemetry.install_dir() == bom_root.resolve()

    # Missing `pyvenv.cfg` after startup also skips telemetry without default-profile fallback.
    (unverified_slot / "pyvenv.cfg").unlink()
    monkeypatch.setattr(sys, "prefix", str(unverified_slot))
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []

    # 3. Verified unversioned `<root>/.venv` install uses its own policy; an unverified
    # `.venv` (e.g. a source checkout's `.venv`) or base interpreter returns `None`.
    legacy_root = tmp_path / "unversioned-install"
    legacy_venv = legacy_root / ".venv"
    legacy_venv.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(legacy_venv))
    monkeypatch.setattr(sys, "base_prefix", str(base_prefix))
    assert consumer_telemetry.install_dir() is None

    (legacy_root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-pull-requests",
        "source": {"plugin": "agent-pull-requests"},
        "venv": str(legacy_venv.resolve()),
    }), encoding="utf-8")
    assert consumer_telemetry.install_dir() == legacy_root.resolve()

    # Non-venv base interpreter (sys.prefix == sys.base_prefix) returns `None`.
    monkeypatch.setattr(sys, "prefix", str(custom_slot))
    monkeypatch.setattr(sys, "base_prefix", str(custom_slot))
    assert consumer_telemetry.install_dir() is None
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert _readback(default_harness) == []


def test_unbound_checkout_and_redirected_profile_cannot_admit_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from process_telemetry import finite_owner

    fake_home = tmp_path / "redirected-home"
    fake_install = fake_home / ".agent-pull-requests"
    fake_install.mkdir(parents=True)
    fake_harness = tmp_path / "redirected-harness"
    fake_harness.mkdir()
    (fake_harness / "receiver.py").write_text(_RECEIVER, encoding="utf-8")
    (fake_harness / ".agent-telemetry").mkdir()
    (fake_harness / ".agent-telemetry" / "config.json").write_text(json.dumps({
        "schema_version": 1, "mode": "command",
        "command": {"argv": [sys.executable, "-I", "receiver.py"]},
    }), encoding="utf-8")
    (fake_install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(fake_harness),
    }), encoding="utf-8")

    # Source checkout `.venv` and plain interpreter must never read any ambient policy.
    checkout_venv = tmp_path / "source-checkout" / ".venv"
    checkout_venv.mkdir(parents=True)
    base_prefix = tmp_path / "base-python"
    base_prefix.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(fake_install))

    looked_up: list[Path] = []
    monkeypatch.setattr(finite_owner, "load_policy", lambda d: looked_up.append(Path(d)))

    for prefix, base in ((checkout_venv, base_prefix), (base_prefix, base_prefix)):
        monkeypatch.setattr(sys, "prefix", str(prefix))
        monkeypatch.setattr(sys, "base_prefix", str(base))
        assert consumer_telemetry.install_dir() is None
        assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0

    assert looked_up == []
    assert _readback(fake_harness) == []


def test_contract_metadata_matches_process_telemetry_capability() -> None:
    path = Path(consumer_telemetry.__file__).parent / "metadata" / "consumer-telemetry-contract.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == capability(["pull_requests.lifecycle.v1", "pull_requests.lifecycle.v2"])


@pytest.mark.parametrize(("raw", "expected"), [
    ("master_credential_unavailable: vault missing", "master_credential_unavailable"),
    ("master_inventory_incomplete: unavailable", "master_inventory_incomplete"),
    ("master_pr_facts_unavailable", "master_pr_facts_unavailable"),
    ("master_pr_observation_error: snapshot_unavailable", "snapshot_unavailable"),
    ("snapshot_unavailable", "snapshot_unavailable"),
    ("master_timeout: deadline expired", "master_timeout"),
    ("master_identity_mismatch: provider mismatch", "master_identity_mismatch"),
    ("provider_error: 502 bad gateway", "provider_error"),
    ("unrecognized arguments: owner/repo 42", "usage_error"),
    ("something completely unexpected", "other"),
])
def test_classify_failure_reason_maps_closed_enum_values(raw: str, expected: str) -> None:
    assert consumer_telemetry.classify_failure_reason(raw) == expected


def test_admitted_command_emits_specific_failure_reasons_content_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import master_federation

    root = _admit(tmp_path, monkeypatch)

    def _fail_cred() -> int:
        try:
            raise master_federation.MasterUnavailableError(
                "master_credential_unavailable", "owner/secret-repo token=gho_SecretValue12345",
            )
        except master_federation.MasterUnavailableError:
            return 1

    def _fail_inventory() -> int:
        consumer_telemetry.note_failure_reason("master_inventory_incomplete: unavailable")
        return 1

    # 1. Default (legacy v1 receiver) projects expanded reasons to v1 closed enum (`unavailable`).
    monkeypatch.delenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, raising=False)
    assert _run(monkeypatch, ["status", "--repo", "owner/secret-repo", "--number", "7"], _fail_cred) == 1

    # 2. Explicit v2 opt-in emits fine-grained reasons under `pull_requests.lifecycle.v2`.
    monkeypatch.setenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, consumer_telemetry.SOURCE_SCHEMA_V2)
    assert _run(monkeypatch, ["status", "--repo", "owner/secret-repo", "--number", "7"], _fail_cred) == 1
    assert _run(monkeypatch, ["wait", "--repo", "owner/secret-repo", "--number", "7"], _fail_inventory) == 1

    # 3. Rollback (unsetting v2 opt-in) immediately restores legacy v1 projection.
    monkeypatch.delenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, raising=False)
    assert _run(monkeypatch, ["wait", "--repo", "owner/secret-repo", "--number", "7"], _fail_inventory) == 1

    records = _readback(root)
    if sys.platform.startswith("linux") or sys.platform == "win32":
        assert [(r["source_schema"], r["event"]["action"], r["event"]["reason"]) for r in records] == [
            ("pull_requests.lifecycle.v1", "status", "unavailable"),
            ("pull_requests.lifecycle.v2", "status", "master_credential_unavailable"),
            ("pull_requests.lifecycle.v2", "wait", "master_inventory_incomplete"),
            ("pull_requests.lifecycle.v1", "wait", "unavailable"),
        ]
        serialized = json.dumps(records)
        assert "secret-repo" not in serialized
        assert "gho_SecretValue12345" not in serialized
    else:
        assert records == []


def test_real_argparse_and_handled_protocol_error_classify_telemetry_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import __main__ as apr_main
    from agent_pull_requests import protocol_base, standalone_cli

    root = _admit(tmp_path, monkeypatch)
    monkeypatch.setenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, consumer_telemetry.SOURCE_SCHEMA_V2)

    # 1. Real argparse SystemExit(2) classifies as `usage_error`.
    monkeypatch.setattr(sys, "argv", ["agent-pull-requests", "status", "--unknown-option"])
    with pytest.raises(SystemExit) as exc_info:
        consumer_telemetry.instrument(apr_main.main)()
    assert exc_info.value.code == 2

    # 2. Handled ProtocolError in emit_error classifies as `provider_error`.
    def _handled_protocol_fail() -> int:
        try:
            raise protocol_base.ProtocolError("GitHub GraphQL error (HTTP 502): Bad Gateway")
        except protocol_base.ProtocolError as exc:
            standalone_cli.emit_error(str(exc), json_mode=True)
            return 1

    assert (
        _run(monkeypatch, ["status", "--repo", "o/r", "--number", "1"], _handled_protocol_fail)
        == 1
    )

    # 3. Handled ValueError validation failure classifies as `usage_error`.
    def _handled_value_err() -> int:
        try:
            raise ValueError("--interval must be positive")
        except ValueError as exc:
            standalone_cli.emit_error(str(exc), json_mode=True)
            return 2

    assert _run(monkeypatch, ["wait", "--repo", "o/r", "--number", "1"], _handled_value_err) == 2

    # 4. Same handled ValueError under legacy v1 emits `other` (never rejected by v1 receiver).
    monkeypatch.delenv(consumer_telemetry.SCHEMA_OPT_IN_ENV, raising=False)
    assert _run(monkeypatch, ["wait", "--repo", "o/r", "--number", "1"], _handled_value_err) == 2

    records = _readback(root)
    if sys.platform.startswith("linux") or sys.platform == "win32":
        assert [(r["source_schema"], r["event"]["action"], r["event"]["reason"]) for r in records] == [
            ("pull_requests.lifecycle.v2", "status", "usage_error"),
            ("pull_requests.lifecycle.v2", "status", "provider_error"),
            ("pull_requests.lifecycle.v2", "wait", "usage_error"),
            ("pull_requests.lifecycle.v1", "wait", "other"),
        ]
    else:
        assert records == []

