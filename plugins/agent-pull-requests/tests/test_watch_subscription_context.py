"""CLI --notify-context caller|legacy negotiation, validation, and end-to-end tests."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import (
    __main__ as cli,
)
from agent_pull_requests import (
    watch_private,
    watch_transition_active,
    watch_transition_import,
    watch_windows_sealing,
)
from agent_pull_requests.watch_contract import MERGED, PRSnapshot
from agent_pull_requests.watch_notification import (
    ACKNOWLEDGED_NOTIFICATIONS,
    LEGACY_CALLBACK_CWD,
    SUBSCRIBER_CWD,
)
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_storage import watch_state_paths
from agent_pull_requests.watch_subscription import subscribe
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.callback_context_cli")
Document = dict[str, Any]


def _patch_windows_primitives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch_transition_import, "_require_windows_import", lambda: None)
    monkeypatch.setattr(watch_transition_active, "_require_windows_active", lambda: None)
    monkeypatch.setattr(watch_transition_import, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_transition_active, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_windows_sealing, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)


def _commit_active_root(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = watch_state_paths(root)
    paths.legacy_subscriptions.write_bytes(b"[]\n")
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    binding: Document = {"kind": "legacy", "stateRoot": str(root)}
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": binding,
        "lease": {"device": orig_stat.st_dev, "inode": orig_stat.st_ino},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": bar_stat.st_dev, "inode": bar_stat.st_ino},
            "boot": None,
        },
    }
    write_private(
        paths.journal,
        {**v1_sealed, "version": 2, "origin": v1_sealed, "controller": binding},
        create_parent=False,
    )
    _patch_windows_primitives(monkeypatch)
    importer = WatchWriter(
        root=root, authorize=lambda _: None,
        fetch=lambda *_: PRSnapshot(pr_state="open"),
    )
    try:
        importer.import_sealed_state_transition(timeout=3)
    finally:
        importer.close(timeout=3)


def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for expected watch condition")


def test_parser_notify_context_choices_and_caller_default() -> None:
    parser = cli.build_parser()
    default_args = parser.parse_args([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "7",
        "--subscriber-id", "sub-1", "--notify-argv", "cb",
    ])
    assert default_args.notify_context == "caller"

    caller_args = parser.parse_args([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "7",
        "--subscriber-id", "sub-1", "--notify-context", "caller", "--notify-argv", "cb",
    ])
    assert caller_args.notify_context == "caller"

    legacy_args = parser.parse_args([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "7",
        "--subscriber-id", "sub-1", "--notify-context", "legacy", "--notify-argv", "cb",
    ])
    assert legacy_args.notify_context == "legacy"

    with pytest.raises(SystemExit):
        parser.parse_args([
            "watch", "subscribe", "--repo", "owner/repo", "--number", "7",
            "--subscriber-id", "sub-1", "--notify-context", "auto", "--notify-argv", "cb",
        ])


def test_default_notify_context_captures_caller_cwd_and_requires_subscriber_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    caller_dir = tmp_path / "caller-default"
    caller_dir.mkdir()
    monkeypatch.chdir(caller_dir)
    calls: list[tuple[str, Document]] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append((kind, payload))
        if kind == "health":
            return {"capabilities": [SUBSCRIBER_CWD]}
        return {
            "registered": True,
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": str(caller_dir),
        }

    monkeypatch.setattr(cli, "_watch_request", request)
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "7",
        "--subscriber-id", "default-caller", "--notify-argv", "cb", "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["registered"] is True
    assert out["callback_context_protocol"] == SUBSCRIBER_CWD
    assert out["callback_cwd"] == str(caller_dir)
    assert calls[0][0] == "health"
    assert calls[1][0] == "register"
    assert calls[1][1]["notification_protocol"] == LEGACY_CALLBACK_CWD
    assert calls[1][1]["notify"]["cwd"] == str(caller_dir)


def test_programmatic_invalid_notify_context_fails_before_rpc(
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    def request(kind: str, _payload: Document) -> Document:
        calls.append(kind)
        return {}

    args = Namespace(
        repo="owner/repo", number=1, subscriber_id="sub-1", until=None,
        notify_argv=["cb"], timeout=None, json=True, notify_context="bogus",
    )
    assert subscribe(args, request) == 1
    assert calls == []
    assert "notify context" in json.loads(capsys.readouterr().out)["error"]


def test_legacy_context_preserves_baseline_and_rejects_stdin_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, Document]] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append((kind, payload))
        return {"registered": True}

    monkeypatch.setattr(cli, "_watch_request", request)
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "5",
        "--subscriber-id", "leg-1", "--notify-context", "legacy", "--json",
        "--notify-argv", "callback",
    ]) == 0
    assert calls == [(
        "register",
        {
            "repo": "owner/repo", "number": 5, "subscriber_id": "leg-1",
            "until": ["merged", "closed"], "notify": {"argv": ["callback"]}, "timeout": None,
        },
    )]
    assert json.loads(capsys.readouterr().out) == {"registered": True}

    # Explicit legacy mode rejects structured cwd without contacting the daemon.
    calls.clear()
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"argv": ["callback"], "cwd": str(tmp_path)})),
    )
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "5",
        "--subscriber-id", "leg-2", "--notify-context", "legacy", "--notify-stdin", "--json",
    ]) == 1
    assert calls == []
    assert "error" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("use_stdin", [False, True])
def test_empty_callback_registration_acquires_no_cwd_even_with_caller_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], use_stdin: bool,
) -> None:
    calls: list[tuple[str, Document]] = []
    getcwd_calls = 0

    def fail_getcwd() -> str:
        nonlocal getcwd_calls
        getcwd_calls += 1
        raise AssertionError("empty callback registration must not capture cwd")

    def request(kind: str, payload: Document) -> Document:
        calls.append((kind, payload))
        return {"registered": True}

    monkeypatch.setattr(os, "getcwd", fail_getcwd)
    monkeypatch.setattr(cli, "_watch_request", request)
    argv = [
        "watch", "subscribe", "--repo", "owner/repo", "--number", "9",
        "--subscriber-id", "empty-1", "--notify-context", "caller", "--json",
    ]
    if use_stdin:
        monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
        argv.append("--notify-stdin")
    assert cli.main(argv) == 0
    assert getcwd_calls == 0
    assert calls == [(
        "register",
        {
            "repo": "owner/repo", "number": 9, "subscriber_id": "empty-1",
            "until": ["merged", "closed"], "notify": {}, "timeout": None,
        },
    )]
    assert json.loads(capsys.readouterr().out) == {"registered": True}


@pytest.mark.parametrize("acknowledged", [False, True])
def test_caller_context_captures_cwd_once_and_negotiates_wire_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    acknowledged: bool,
) -> None:
    caller_dir = tmp_path / "caller-worktree"
    caller_dir.mkdir()
    other_dir = tmp_path / "later-dir"
    other_dir.mkdir()
    monkeypatch.chdir(caller_dir)

    getcwd_calls = 0
    real_getcwd = os.getcwd

    def counted_getcwd() -> str:
        nonlocal getcwd_calls
        getcwd_calls += 1
        return real_getcwd()

    monkeypatch.setattr(os, "getcwd", counted_getcwd)
    expected_cwd = real_getcwd()
    expected_proto = ACKNOWLEDGED_NOTIFICATIONS if acknowledged else LEGACY_CALLBACK_CWD
    calls: list[tuple[str, Document]] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append((kind, payload))
        if kind == "health":
            os.chdir(other_dir)
            return {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS, SUBSCRIBER_CWD]}
        reply: Document = {
            "registered": True,
            "notification_protocol": expected_proto,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": expected_cwd,
        }
        if acknowledged:
            reply["registration_id"] = "reg-123"
        return reply

    monkeypatch.setattr(cli, "_watch_request", request)
    argv = [
        "watch", "subscribe", "--repo", "owner/repo", "--number", "11",
        "--subscriber-id", "caller-1", "--notify-context", "caller", "--json",
        *(["--acknowledged-notifications", "--notify-timeout", "12"] if acknowledged else []),
        "--notify-argv", sys.executable, "hook.py",
    ]
    assert cli.main(argv) == 0
    assert getcwd_calls == 1
    assert [kind for kind, _ in calls] == ["health", "register"]
    sent = calls[1][1]
    assert sent["notification_protocol"] == expected_proto
    expected_notify: Document = {"argv": [sys.executable, "hook.py"], "cwd": expected_cwd}
    if acknowledged:
        expected_notify["timeout"] = 12.0
    assert sent["notify"] == expected_notify
    out = json.loads(capsys.readouterr().out)
    assert out["registered"] is True
    assert out["callback_context_protocol"] == SUBSCRIBER_CWD
    assert out["callback_cwd"] == expected_cwd


def test_caller_context_stdin_cwd_conflict_matching_and_invalid_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    caller_dir = tmp_path / "caller"
    other_dir = tmp_path / "other"
    caller_dir.mkdir()
    other_dir.mkdir()
    monkeypatch.chdir(caller_dir)
    expected_cwd = os.getcwd()
    calls: list[tuple[str, Document]] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append((kind, payload))
        if kind == "health":
            return {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS, SUBSCRIBER_CWD]}
        return {
            "registered": True,
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": expected_cwd,
        }

    monkeypatch.setattr(cli, "_watch_request", request)

    # Conflicting structured cwd is rejected with zero RPCs.
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"argv": ["cb"], "cwd": str(other_dir)})),
    )
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "1",
        "--subscriber-id", "conflict", "--notify-context", "caller", "--notify-stdin", "--json",
    ]) == 1
    assert calls == []
    assert "conflicts" in json.loads(capsys.readouterr().out)["error"]

    # Relative structured cwd, cwd without argv, and non-object stdin all reject with zero RPCs.
    for raw in (
        json.dumps({"argv": ["cb"], "cwd": "relative/dir"}),
        json.dumps({"cwd": expected_cwd}),
        json.dumps(["not", "an", "object"]),
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert cli.main([
            "watch", "subscribe", "--repo", "owner/repo", "--number", "1",
            "--subscriber-id", "bad", "--notify-context", "caller", "--notify-stdin", "--json",
        ]) == 1
        assert calls == []
        assert "error" in json.loads(capsys.readouterr().out)

    # Identical structured cwd matching captured caller cwd succeeds.
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"argv": ["cb", "--flag"], "cwd": expected_cwd})),
    )
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "1",
        "--subscriber-id", "exact", "--notify-context", "caller", "--notify-stdin", "--json",
    ]) == 0
    assert [kind for kind, _ in calls] == ["health", "register"]
    assert calls[1][1]["notify"] == {"argv": ["cb", "--flag"], "cwd": expected_cwd}
    assert json.loads(capsys.readouterr().out)["registered"] is True


def test_caller_context_unavailable_cwd_fails_cleanly_before_rpc(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    def missing_cwd() -> str:
        raise FileNotFoundError("deleted cwd")

    def request(kind: str, _payload: Document) -> Document:
        calls.append(kind)
        return {}

    monkeypatch.setattr(os, "getcwd", missing_cwd)
    monkeypatch.setattr(cli, "_watch_request", request)
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "1",
        "--subscriber-id", "gone", "--notify-context", "caller", "--json",
        "--notify-argv", "cb",
    ]) == 1
    assert calls == []
    assert "working directory" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("health_reply", [
    {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS]},
    {"capabilities": []},
    {"capabilities": SUBSCRIBER_CWD},
    {},
])
@pytest.mark.parametrize("acknowledged", [False, True])
def test_missing_subscriber_cwd_capability_refuses_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    health_reply: Document, acknowledged: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    calls: list[str] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append(kind)
        return health_reply

    monkeypatch.setattr(cli, "_watch_request", request)
    argv = [
        "watch", "subscribe", "--repo", "owner/repo", "--number", "3",
        "--subscriber-id", "no-cap", "--notify-context", "caller", "--json",
        *(["--acknowledged-notifications"] if acknowledged else []),
        "--notify-argv", "cb",
    ]
    assert cli.main(argv) == 1
    assert calls == ["health"]
    err = json.loads(capsys.readouterr().out)["error"]
    raw_caps = health_reply.get("capabilities")
    caps_list: list[Any] = raw_caps if isinstance(raw_caps, list) else []
    if acknowledged and ACKNOWLEDGED_NOTIFICATIONS not in caps_list:
        assert ACKNOWLEDGED_NOTIFICATIONS in err
    else:
        assert SUBSCRIBER_CWD in err
        assert "--notify-context legacy" in err


@pytest.mark.parametrize(("acknowledged", "response"), [
    # Legacy mode missing/mismatched echoes, missing/null registered, or invented ACK identity.
    (False, {}),
    (False, {
        "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
    }),
    (False, {
        "registered": None, "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
    }),
    (False, {
        "registered": False, "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
    }),
    (False, {
        "registered": True, "error": "contradictory",
        "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
    }),
    (False, {"registered": True}),
    (False, {"registered": True, "notification_protocol": LEGACY_CALLBACK_CWD}),
    (False, {
        "registered": True, "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": "wrong/v1", "callback_cwd": "__CWD__",
    }),
    (False, {
        "registered": True, "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "/wrong/path",
    }),
    (False, {
        "registered": True, "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
    }),
    (False, {
        "registered": True, "notification_protocol": LEGACY_CALLBACK_CWD,
        "callback_context_protocol": SUBSCRIBER_CWD, "callback_cwd": "__CWD__",
        "registration_id": "invented-ack-id",
    }),
    # Acknowledged mode missing/null registered or missing/mismatched cwd echo or registration_id.
    (True, {
        "registered": None, "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
        "registration_id": "reg-1", "callback_context_protocol": SUBSCRIBER_CWD,
        "callback_cwd": "__CWD__",
    }),
    (True, {
        "registered": True, "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
        "registration_id": "reg-1",
    }),
    (True, {
        "registered": True, "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
        "registration_id": "reg-1", "callback_context_protocol": SUBSCRIBER_CWD,
        "callback_cwd": "/wrong/path",
    }),
    (True, {
        "registered": True, "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
        "registration_id": "", "callback_context_protocol": SUBSCRIBER_CWD,
        "callback_cwd": "__CWD__",
    }),
])
def test_owner_replacement_missing_or_mismatched_echo_is_ambiguous_with_no_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    acknowledged: bool, response: Document,
) -> None:
    monkeypatch.chdir(tmp_path)
    expected_cwd = os.getcwd()
    reply = {
        k: (expected_cwd if v == "__CWD__" else v) for k, v in response.items()
    }
    calls: list[str] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append(kind)
        if kind == "health":
            return {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS, SUBSCRIBER_CWD]}
        return reply

    monkeypatch.setattr(cli, "_watch_request", request)
    argv = [
        "watch", "subscribe", "--repo", "owner/repo", "--number", "4",
        "--subscriber-id", "ambig-1", "--notify-context", "caller", "--json",
        *(["--acknowledged-notifications"] if acknowledged else []),
        "--notify-argv", "cb",
    ]
    assert cli.main(argv) == 1
    assert calls == ["health", "register"]
    out = json.loads(capsys.readouterr().out)
    assert out["ambiguous_registration"] is True
    assert "registered" not in out
    assert out["subscriber_id"] == "ambig-1"


def test_definite_prior_owner_rejection_after_health_does_not_retry_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    calls: list[str] = []

    def request(kind: str, payload: Document) -> Document:
        calls.append(kind)
        if kind == "health":
            return {"capabilities": [ACKNOWLEDGED_NOTIFICATIONS, SUBSCRIBER_CWD]}
        return {"error": "invalid watch registration or notification specification"}

    monkeypatch.setattr(cli, "_watch_request", request)
    assert cli.main([
        "watch", "subscribe", "--repo", "owner/repo", "--number", "4",
        "--subscriber-id", "prior-reject", "--notify-context", "caller", "--json",
        "--notify-argv", "cb",
    ]) == 1
    assert calls == ["health", "register"]
    out = json.loads(capsys.readouterr().out)
    assert "error" in out
    assert "ambiguous_registration" not in out
    assert "registered" not in out


def test_end_to_end_two_caller_directories_relative_scripts_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Two CLI subscribers in distinct dirs with relative scripts; daemon runs in a third dir."""
    state_root = tmp_path / "state"
    state_root.mkdir()
    _commit_active_root(state_root, monkeypatch)

    daemon_dir = tmp_path / "daemon-cwd"
    dir_a = tmp_path / "subscriber-a"
    dir_b = tmp_path / "subscriber-b"
    for directory in (daemon_dir, dir_a, dir_b):
        directory.mkdir()

    hook_script = (
        "import json, os, pathlib, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "pathlib.Path('result.json').write_text(\n"
        "    json.dumps({'cwd': os.getcwd(), 'payload': payload}), encoding='utf-8',\n"
        ")\n"
    )
    (dir_a / "hook.py").write_text(hook_script, encoding="utf-8")
    (dir_b / "hook.py").write_text(hook_script, encoding="utf-8")

    pr_merged = {"1": False, "2": False}

    def fetch(repo: str, number: int) -> PRSnapshot:
        if pr_merged[str(number)]:
            return PRSnapshot(pr_state="closed", merged=True)
        return PRSnapshot(pr_state="open", merged=False)

    monkeypatch.chdir(daemon_dir)
    writer1 = WatchWriter(
        root=state_root, authorize=lambda _: None, fetch=fetch, poll_interval=0.05,
    )
    try:
        writer1.adopt_active_state_transition(timeout=3)
        writer1.activate(timeout=3)
        monkeypatch.setattr(cli, "_watch_request", writer1.compute)

        # Register legacy caller-context subscriber from dir_a using relative script "hook.py".
        monkeypatch.chdir(dir_a)
        cwd_a = os.getcwd()
        assert cli.main([
            "watch", "subscribe", "--repo", "owner/repo", "--number", "1",
            "--subscriber-id", "sub-a", "--until", MERGED,
            "--notify-context", "caller", "--json",
            "--notify-argv", sys.executable, "hook.py",
        ]) == 0
        out_a = json.loads(capsys.readouterr().out)
        assert out_a == {
            "registered": True,
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": cwd_a,
        }

        # Register acknowledged caller-context subscriber from dir_b using relative "hook.py".
        monkeypatch.chdir(dir_b)
        cwd_b = os.getcwd()
        assert cli.main([
            "watch", "subscribe", "--repo", "owner/repo", "--number", "2",
            "--subscriber-id", "sub-b", "--until", MERGED,
            "--acknowledged-notifications", "--notify-context", "caller", "--json",
            "--notify-argv", sys.executable, "hook.py",
        ]) == 0
        out_b = json.loads(capsys.readouterr().out)
        assert out_b["registered"] is True
        assert out_b["notification_protocol"] == ACKNOWLEDGED_NOTIFICATIONS
        assert out_b["callback_context_protocol"] == SUBSCRIBER_CWD
        assert out_b["callback_cwd"] == cwd_b
        assert isinstance(out_b["registration_id"], str) and out_b["registration_id"]
    finally:
        monkeypatch.chdir(daemon_dir)
        writer1.close(timeout=3)

    # Restart daemon from daemon_dir, flip PRs to merged, verify both relative scripts run.
    pr_merged["1"] = True
    pr_merged["2"] = True
    monkeypatch.chdir(daemon_dir)
    writer2 = WatchWriter(
        root=state_root, authorize=lambda _: None, fetch=fetch, poll_interval=0.05,
    )
    try:
        writer2.adopt_active_state_transition(timeout=3)
        writer2.activate(timeout=3)
        _wait_until(
            lambda: (dir_a / "result.json").is_file() and (dir_b / "result.json").is_file()
        )
        _wait_until(lambda: writer2.compute("status", {})["subscribers"] == {})
        res_a = json.loads((dir_a / "result.json").read_text(encoding="utf-8"))
        res_b = json.loads((dir_b / "result.json").read_text(encoding="utf-8"))
        assert res_a["cwd"] == cwd_a
        assert res_a["payload"]["subscriber_id"] == "sub-a"
        assert "notification_protocol" not in res_a["payload"]
        assert "cwd" not in res_a["payload"]
        assert res_b["cwd"] == cwd_b
        assert res_b["payload"]["subscriber_id"] == "sub-b"
        assert res_b["payload"]["notification_protocol"] == ACKNOWLEDGED_NOTIFICATIONS
        assert res_b["payload"]["registration_id"] == out_b["registration_id"]
        assert "cwd" not in res_b["payload"]
        assert not (daemon_dir / "result.json").exists()
    finally:
        writer2.close(timeout=3)
