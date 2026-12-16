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

    # _resolve_policy_dir must NEVER re-run WatchInvocation.capture(); it reuses
    # the validated state root recorded via note_validated_invocation().
    monkeypatch.setattr(
        watch_invocation.WatchInvocation, "capture",
        classmethod(lambda cls, **_k: (_ for _ in ()).throw(AssertionError("unexpected recapture"))),
    )
    tok = consumer_telemetry._validated_state_root.set(consumer_telemetry._UNSET)
    try:
        consumer_telemetry.note_validated_invocation(
            SimpleNamespace(fresh_installation=lambda: SimpleNamespace(state_root=managed_state)),
        )
        assert consumer_telemetry._resolve_policy_dir() == managed_state

        # When COPILOT_EXTENSIONS_CONTEXT is set and validation never recorded a
        # state root (e.g. failed validation), skip telemetry instead of using legacy.
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "invalid-context.json"))
        consumer_telemetry._validated_state_root.set(consumer_telemetry._UNSET)
        assert consumer_telemetry._resolve_policy_dir() is None

        consumer_telemetry.note_validated_invocation(SimpleNamespace(fresh_installation=None))
        assert consumer_telemetry._resolve_policy_dir() is None
    finally:
        consumer_telemetry._validated_state_root.reset(tok)


def test_peer_telemetry_env_only_signals_handoff_when_route_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unadmitted install: peer_telemetry_env stays empty so Worktrees keeps emitting.
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: tmp_path / "empty")
    seen_unadmitted: list[dict[str, str]] = []

    def _capture_unadmitted() -> int:
        seen_unadmitted.append(consumer_telemetry.peer_telemetry_env())
        return 0

    assert _run(monkeypatch, ["create", "--json"], _capture_unadmitted) == 0
    assert seen_unadmitted == [{}]

    # Admitted install: peer_telemetry_env signals AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED=1.
    _admit(tmp_path, monkeypatch)
    seen_admitted: list[dict[str, str]] = []

    def _capture_admitted() -> int:
        seen_admitted.append(consumer_telemetry.peer_telemetry_env())
        return 0

    assert _run(monkeypatch, ["create", "--json"], _capture_admitted) == 0
    assert seen_admitted == [{consumer_telemetry.PEER_TELEMETRY_OWNED_ENV: "1"}]


def test_shipped_console_and_module_entrypoints_wire_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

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

    # 2. Shipped `python -m agent_pull_requests` entrypoint via real subprocess.
    home = tmp_path / "sub-home"
    install = home / ".agent-pull-requests"
    install.mkdir(parents=True)
    (install / "consumer-telemetry.json").write_text(json.dumps({
        "schema_version": 1, "root": str(root),
    }), encoding="utf-8")
    env = {
        k: v for k, v in __import__("os").environ.items()
        if k != "COPILOT_EXTENSIONS_CONTEXT"
    }
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    # `cursor --repo owner/repo --number 1` with an invalid worktrees command exits nonzero
    # cleanly without touching any network, proving `python -m` emits a failure record.
    proc = subprocess.run(
        [
            sys.executable, "-m", "agent_pull_requests",
            "cursor", "--repo", "owner/repo", "--number", "1",
            "--worktrees-command", str(tmp_path / "missing-worktrees"),
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode != 0
    # `--help` through `python -m` must remain unobserved.
    proc_help = subprocess.run(
        [sys.executable, "-m", "agent_pull_requests", "--help"],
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


def test_contract_metadata_matches_process_telemetry_capability() -> None:
    path = Path(consumer_telemetry.__file__).parent / "metadata" / "consumer-telemetry-contract.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == capability(["pull_requests.lifecycle.v1"])
