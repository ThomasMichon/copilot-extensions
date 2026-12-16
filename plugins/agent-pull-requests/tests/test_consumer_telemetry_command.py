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
    (["complete", "--dry-run"], None),
    (["create", "--help"], None),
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


def test_legacy_install_runs_unchanged_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: tmp_path)
    assert _run(monkeypatch, ["status", "--json"], lambda: 0) == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("argv", [
    ["--help"], ["--version"], ["serve"], ["create", "--dry-run"], ["merge", "--dry-run"],
])
def test_unobserved_verbs_never_read_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    lookups: list[str] = []

    def _track() -> Path:
        lookups.append("install_dir")
        return tmp_path

    monkeypatch.setattr(consumer_telemetry, "install_dir", _track)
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


def test_invalid_policy_fails_open_and_preserves_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = tmp_path / "install"
    install.mkdir()
    (install / "consumer-telemetry.json").write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(consumer_telemetry, "install_dir", lambda: install)
    assert _run(monkeypatch, ["merge", "--now"], lambda: 0) == 0


def test_contract_metadata_matches_process_telemetry_capability() -> None:
    path = Path(consumer_telemetry.__file__).parent / "metadata" / "consumer-telemetry-contract.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == capability(["pull_requests.lifecycle.v1"])
