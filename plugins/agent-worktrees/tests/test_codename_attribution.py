"""Compound public handles retain literal-name, privacy and lookup semantics."""

import argparse
import json
import subprocess
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_worktrees import codename_reverse_lookup as remote
from agent_worktrees import config as cfg
from agent_worktrees import claimant, codename_tracking, embody_codename, machine_identity
from agent_worktrees import tracking, worktree_identity
from agent_worktrees.codename_attribution import public_codename


@pytest.mark.parametrize("identifier,expected", [
    ("quiet-widget-a1b2", "quiet-widget-a1b2"),
    ("private-host-win-20261201-123456-c3d4", "quiet-widget-c3d4"),
    ("private-host-win-20261201-123456-c3d4-k", "quiet-widget-c3d4"),
    ("quiet-widget-a1b2-k", "quiet-widget-a1b2"),
    ("private-host-win-20261201-123456-" + "a" * 32, "quiet-widget"),
    ("private-host-win-20261201-123456-xyz1", "quiet-widget"),
    ("@anchor", "quiet-widget"),
    ("../unsafe-a1b2", "quiet-widget"),
    ("", "quiet-widget"),
])
def test_public_handle_uses_only_validated_allocation_suffix(identifier: str, expected: str) -> None:
    assert public_codename("quiet-widget", identifier) == expected


def test_long_handles_are_not_truncated_and_suffix_like_names_remain_literal() -> None:
    name = "a" * 24 + "-" + "b" * 24
    assert public_codename(name, "record-a1b2") == name + "-a1b2"
    assert public_codename("a" * 64, "record-a1b2") == "a" * 64
    assert public_codename("quiet-dead", "record-beef") == "quiet-dead-beef"


def _write_record(tracking_path: Path, name: str, identifier: str) -> None:
    (tracking_path / f"{identifier}.yaml").write_text(json.dumps({
        "repo": "demo", "codename": name, "worktree_id": identifier,
        "branch": f"worktree/{identifier}",
    }), encoding="utf-8")


def test_local_selectors_disambiguate_without_prioritizing_literal_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _write_record(tmp_path, "quiet-widget", "first-a1b2")
    _write_record(tmp_path, "quiet-widget", "second-c3d4")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    assert worktree_identity.resolve_worktree_id_by_codename("quiet-widget-a1b2") == "first-a1b2"
    found = codename_tracking.find_record_by_codename(tmp_path, "quiet-widget-c3d4")
    assert found is not None and found.worktree_id == "second-c3d4"
    with pytest.raises(SystemExit):
        worktree_identity.resolve_worktree_id_by_codename("quiet-widget")
    _write_record(tmp_path, "quiet-widget-a1b2", "literal-ffff")
    with pytest.raises(SystemExit):
        worktree_identity.resolve_worktree_id_by_codename("quiet-widget-a1b2")
    with pytest.raises(ValueError, match="Ambiguous"):
        codename_tracking.find_record_by_codename(tmp_path, "quiet-widget-a1b2")
    assert worktree_identity.resolve_worktree_id_by_codename("quiet-widget-a1b2-ffff") == "literal-ffff"


def _remote_fixture(
    monkeypatch: pytest.MonkeyPatch, responses: Mapping[str, Mapping[str, str | Exception]],
) -> list[tuple[str, str, float]]:
    monkeypatch.delenv(remote.NO_REMOTE_ENV, raising=False)
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(machine="local"))
    monkeypatch.setattr(machine_identity, "is_local_machine", lambda *a: False)
    monkeypatch.setattr(remote, "_known_machine_keys", lambda **k: list(responses))
    monkeypatch.setattr(claimant, "resolve_machine_ssh", lambda key: (key, "bash"))
    calls: list[tuple[str, str, float]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        machine = argv[-2]
        query = argv[-1].split("codename-lookup ", 1)[1].split(" ", 1)[0]
        calls.append((machine, query, cast(float, kwargs["timeout"])))
        identity = responses[machine].get(query)
        if isinstance(identity, Exception):
            raise identity
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0, stderr="",
            stdout=json.dumps({"found": identity is not None, "worktree_id": identity}),
        )

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_old_remote_endpoint_disambiguates_suffixes_and_keeps_literal_collisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = {
        "first": {"quiet-widget": "first-a1b2"},
        "second": {"quiet-widget": "second-c3d4"},
    }
    calls = _remote_fixture(monkeypatch, responses)
    assert remote.resolve_codename_cross_machine_unique(
        "quiet-widget-a1b2", project="demo",
    ) == remote.RemoteCodenameMatch("first", "first-a1b2")
    assert [(host, query) for host, query, _ in calls] == [
        ("first", "quiet-widget-a1b2"), ("first", "quiet-widget"),
        ("second", "quiet-widget-a1b2"), ("second", "quiet-widget"),
    ]
    responses["second"]["quiet-widget-a1b2"] = "literal-ffff"
    with pytest.raises(remote.AmbiguousCodenameError):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")
    responses["second"] = {"quiet-widget": "second-a1b2"}
    with pytest.raises(remote.AmbiguousCodenameError):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")


def test_legacy_remote_endpoint_matches_are_deduplicated_with_one_machine_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = {"first": {
        "quiet-widget-a1b2": "first-a1b2",
        "quiet-widget": "first-a1b2",
    }}
    calls = _remote_fixture(monkeypatch, responses)
    clock = iter([100, 100, 103])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    assert remote.resolve_codename_cross_machine_unique(
        "quiet-widget-a1b2", project="demo", timeout=8,
    ) == remote.RemoteCodenameMatch("first", "first-a1b2")
    assert [timeout for _, _, timeout in calls] == [12, 9]


def _current_remote_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entries: list[tuple[str, str]],
) -> list[str]:
    from agent_worktrees import output, session_metadata_cli

    _remote_fixture(monkeypatch, {"first": {}})
    for name, identifier in entries:
        _write_record(tmp_path, name, identifier)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    emitted: list[dict[str, object]] = []
    monkeypatch.setattr(output, "_json_output", emitted.append)
    calls: list[str] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        query = argv[-1].split("codename-lookup ", 1)[1].split(" ", 1)[0]
        calls.append(query)
        try:
            code = session_metadata_cli.cmd_codename_lookup(
                argparse.Namespace(codename=query, json=True),
            )
        except SystemExit:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="ambiguous selector")
        return subprocess.CompletedProcess(argv, code, stdout=json.dumps(emitted[-1]), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize("entries,selector,expected", [
    ([("quiet-widget", "record-dead")], "quiet-widget-dead-dead", None),
    ([("quiet-widget", "first-a1b2"), ("quiet-widget", "second-c3d4")],
     "quiet-widget-a1b2", remote.RemoteCodenameMatch("first", "first-a1b2")),
    ([("quiet-widget-dead", "record-beef")],
     "quiet-widget-dead", remote.RemoteCodenameMatch("first", "record-beef")),
])
def test_current_remote_endpoint_interprets_selector_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    entries: list[tuple[str, str]], selector: str, expected: remote.RemoteCodenameMatch | None,
) -> None:
    calls = _current_remote_fixture(monkeypatch, tmp_path, entries)
    assert remote.resolve_codename_cross_machine_unique(selector, project="demo") == expected
    assert calls == [selector]


def test_current_remote_endpoint_rejects_literal_compound_collision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls = _current_remote_fixture(monkeypatch, tmp_path, [
        ("quiet-widget", "first-a1b2"), ("quiet-widget-a1b2", "literal-ffff"),
    ])
    with pytest.raises(remote.IncompleteCodenameLookupError, match="ambiguous"):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")
    assert calls == ["quiet-widget-a1b2"]


@pytest.mark.parametrize("failure", ["malformed", "permission"])
def test_compound_lookup_refuses_unreadable_colliding_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    _current_remote_fixture(monkeypatch, tmp_path, [
        ("quiet-widget", "first-a1b2"), ("quiet-widget-a1b2", "literal-ffff"),
    ])
    unreadable = tmp_path / "literal-ffff.yaml"
    if failure == "malformed":
        unreadable.write_text("codename: [", encoding="utf-8")
    else:
        load_record = tracking.load_record

        def guarded_load(path: Path, **kwargs: Any) -> tracking.WorktreeRecord:
            if path == unreadable:
                raise PermissionError("record cannot be read")
            return load_record(path, **kwargs)

        monkeypatch.setattr(tracking, "load_record", guarded_load)

    with pytest.raises(ValueError, match="Incomplete codename lookup"):
        codename_tracking.find_record_by_codename(tmp_path, "quiet-widget-a1b2")
    with pytest.raises(SystemExit):
        worktree_identity.resolve_worktree_id_by_codename("quiet-widget-a1b2")
    with pytest.raises(remote.IncompleteCodenameLookupError):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")
    assert worktree_identity.resolve_worktree_id_by_codename("quiet-widget") == "first-a1b2"
    found = codename_tracking.find_record_by_codename(tmp_path, "quiet-widget")
    assert found is not None and found.worktree_id == "first-a1b2"


def test_compound_lookup_refuses_unreadable_tracking_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _current_remote_fixture(monkeypatch, tmp_path, [("quiet-widget", "first-a1b2")])
    iterdir = Path.iterdir

    def guarded_iterdir(path: Path) -> Iterator[Path]:
        if path == tmp_path:
            raise PermissionError("directory cannot be read")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)
    with pytest.raises(ValueError, match="Incomplete codename lookup"):
        codename_tracking.find_record_by_codename(tmp_path, "quiet-widget-a1b2")
    with pytest.raises(SystemExit):
        worktree_identity.resolve_worktree_id_by_codename("quiet-widget-a1b2")
    with pytest.raises(remote.IncompleteCodenameLookupError):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")


def test_remote_upgrade_during_legacy_fallback_is_not_reinterpreted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _remote_fixture(monkeypatch, {"first": {}})
    responses = iter([
        '{"found":false,"worktree_id":null}',
        '{"found":true,"worktree_id":"record-dead","compound_handles":true}',
    ])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=next(responses), stderr="",
    ))
    with pytest.raises(remote.IncompleteCodenameLookupError, match="capability changed"):
        remote.resolve_codename_cross_machine_unique("quiet-widget-dead-dead", project="demo")


def test_unavailable_remote_is_not_absence_or_unique_local_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _remote_fixture(monkeypatch, {"first": {"quiet-widget-a1b2": OSError("offline")}})
    with pytest.raises(remote.IncompleteCodenameLookupError, match="first"):
        remote.resolve_codename_cross_machine_unique("quiet-widget-a1b2", project="demo")
    from agent_worktrees import handoff_cli

    monkeypatch.setattr(handoff_cli, "resolve_worktree_id_by_codename", lambda name: "local-a1b2")
    monkeypatch.setattr(cfg, "project_name", lambda: "demo")
    identity, error = embody_codename._resolve_codename_anywhere("quiet-widget-a1b2")
    assert identity is None and error is not None and "first" in error


def test_compound_local_and_remote_collision_refuses_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import handoff_cli

    monkeypatch.setattr(handoff_cli, "resolve_worktree_id_by_codename", lambda name: "local-a1b2")
    monkeypatch.setattr(
        remote, "resolve_codename_cross_machine_unique",
        lambda name: remote.RemoteCodenameMatch("remote", "other-a1b2"),
    )
    identity, error = embody_codename._resolve_codename_anywhere("quiet-widget-a1b2")
    assert identity is None and error is not None
    assert "Ambiguous" in error and "local-a1b2" in error


@pytest.mark.parametrize("response", [
    "garbage", "[]", '{"found":true}', '{"found":"false"}',
    '{"found":false,"compound_handles":"true"}',
])
def test_compound_lookup_rejects_malformed_remote_evidence(response: str) -> None:
    with pytest.raises(remote.IncompleteCodenameLookupError):
        remote._parse_lookup(response, strict=True)
