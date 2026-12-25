"""Provider-side subscriber_cwd/v1 callback context and stateByVersion[2] map tests."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import (
    watch_private,
    watch_storage,
    watch_transition_active,
    watch_transition_import,
    watch_windows_sealing,
)
from agent_pull_requests.watch_contract import MERGED, PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon
from agent_pull_requests.watch_notification import (
    ACKNOWLEDGED_NOTIFICATIONS,
    LEGACY_CALLBACK_CWD,
    SUBSCRIBER_CWD,
)
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_registry import WatchRegistry
from agent_pull_requests.watch_storage import VersionedSubscriptions, watch_state_paths
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.callback_context")
Document = dict[str, Any]


def _patch_windows_primitives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch_transition_import, "_require_windows_import", lambda: None)
    monkeypatch.setattr(watch_transition_active, "_require_windows_active", lambda: None)
    monkeypatch.setattr(watch_transition_import, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_transition_active, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_windows_sealing, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)


def _commit_active_root(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, legacy_doc: object = None,
) -> None:
    paths = watch_state_paths(root)
    if legacy_doc is not None:
        paths.legacy_subscriptions.write_bytes((json.dumps(legacy_doc) + "\n").encode("utf-8"))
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


def _active_writer(
    root: Path, *, fetch: Any = None, notify: Any = None, poll_interval: float = 0.05,
) -> WatchWriter:
    kwargs: dict[str, Any] = {
        "root": root,
        "authorize": lambda _: None,
        "fetch": fetch or (lambda *_: PRSnapshot(pr_state="open")),
        "poll_interval": poll_interval,
    }
    if notify is not None:
        kwargs["notify"] = notify
    return WatchWriter(**kwargs)


def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for expected watch condition")


def test_legacy_owner_gates_off_subscriber_cwd_capability_and_refuses_cwd_registrations(
    tmp_path: Path,
) -> None:
    sub_dir = tmp_path / "caller-dir"
    sub_dir.mkdir()
    with pytest.raises(ValueError, match="isolated v2 storage"):
        WatchDaemon(
            fetch=lambda *_: PRSnapshot(pr_state="open"),
            state_root=tmp_path,
            persist=True,
            supports_callback_cwd=True,
        )

    owner = _active_writer(tmp_path)
    try:
        owner.adopt(timeout=3)
        owner.activate(timeout=3)
        health = owner.compute("health", {})
        assert SUBSCRIBER_CWD not in health["capabilities"]
        for payload in (
            {
                "repo": "owner/repo",
                "number": 1,
                "subscriber_id": "s1",
                "until": [MERGED],
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable, "-c", "pass"], "cwd": str(sub_dir)},
            },
            {
                "repo": "owner/repo",
                "number": 1,
                "subscriber_id": "s2",
                "until": [MERGED],
                "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
                "notify": {"argv": [sys.executable, "-c", "pass"], "cwd": str(sub_dir)},
            },
            {
                "repo": "owner/repo",
                "number": 1,
                "subscriber_id": "s3",
                "until": [MERGED],
                "notify": {"argv": [sys.executable, "-c", "pass"], "cwd": str(sub_dir)},
            },
        ):
            reply = owner.compute("register", payload)
            assert "error" in reply and not reply.get("registered")
        assert owner.compute("status", {})["subscribers"] == {}
        assert not watch_state_paths(tmp_path).legacy_subscriptions.exists()
    finally:
        owner.close(timeout=3)


def test_active_isolated_owner_advertises_and_validates_both_cwd_wire_protocols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])
    dir_a = tmp_path / "caller-a"
    dir_b = tmp_path / "caller-b"
    dir_a.mkdir()
    dir_b.mkdir()
    not_a_dir = tmp_path / "plain-file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")

    owner = _active_writer(root)
    try:
        assert SUBSCRIBER_CWD not in owner.compute("health", {})["capabilities"]
        owner.adopt_active_state_transition(timeout=3)
        assert SUBSCRIBER_CWD in owner.compute("health", {})["capabilities"]
        owner.activate(timeout=3)

        # Invalid cwd combinations refuse before mutation or persistence.
        for bad in (
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-no-proto",
                "notify": {"argv": [sys.executable], "cwd": str(dir_a)},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-legacy-no-cwd",
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable]},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-legacy-timeout",
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable], "cwd": str(dir_a), "timeout": 5},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-relative",
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable], "cwd": "relative/path"},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-missing-dir",
                "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
                "notify": {"argv": [sys.executable], "cwd": str(tmp_path / "does-not-exist")},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-file-path",
                "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
                "notify": {"argv": [sys.executable], "cwd": str(not_a_dir)},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-nul",
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable], "cwd": f"{dir_a}\0x"},
            },
            {
                "repo": "owner/repo", "number": 1, "subscriber_id": "bad-proto",
                "notification_protocol": "unknown_protocol/v9",
                "notify": {"argv": [sys.executable], "cwd": str(dir_a)},
            },
        ):
            reply = owner.compute("register", bad)
            assert "error" in reply and not reply.get("registered")
        assert owner.compute("status", {})["subscribers"] == {}

        # Legacy one-attempt cwd echoes legacy protocol + subscriber_cwd/v1, no registration_id.
        leg = owner.compute("register", {
            "repo": "owner/repo",
            "number": 10,
            "subscriber_id": "shared-label",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(dir_a)},
        })
        assert leg == {
            "registered": True,
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": str(dir_a),
        }
        assert "registration_id" not in leg

        # Acknowledged cwd echoes registration_id + acknowledged protocol + subscriber_cwd/v1.
        ack = owner.compute("register", {
            "repo": "owner/repo",
            "number": 20,
            "subscriber_id": "shared-label",
            "until": [MERGED],
            "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(dir_b), "timeout": 15},
        })
        assert ack["registered"] is True
        assert ack["notification_protocol"] == ACKNOWLEDGED_NOTIFICATIONS
        assert ack["callback_context_protocol"] == SUBSCRIBER_CWD
        assert ack["callback_cwd"] == str(dir_b)
        assert isinstance(ack["registration_id"], str) and ack["registration_id"]
    finally:
        owner.close(timeout=3)


def test_v2_subscription_map_preserves_storage_ids_partitions_and_never_downgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    paths = watch_state_paths(root)
    initial_v1: Document = {
        "schema": "agent-pull-requests.watch-subscriptions",
        "version": 2,
        "activeStateVersion": 1,
        "engineGeneration": 1,
        "envelopeExtension": {"retained": True},
        "stateByVersion": {
            "1": {
                "subscriptions": [{
                    "repo": "owner/repo",
                    "number": 1,
                    "subscriber_id": "preexisting-v1",
                    "until": [MERGED],
                    "notify": {},
                    "baseline": {
                        "merged": False,
                        "closed": False,
                        "review_decision": None,
                        "mergeable": None,
                        "checks_state": None,
                    },
                    "remaining_timeout": None,
                }],
                "v1Extension": "keep",
            },
            "3": {"futureOpaque": {"keep": 1}},
        },
    }
    _commit_active_root(root, monkeypatch, legacy_doc=initial_v1)
    dir_a = tmp_path / "dir-a"
    dir_b = tmp_path / "dir-b"
    dir_a.mkdir()
    dir_b.mkdir()

    first = _active_writer(root, poll_interval=30.0)
    try:
        first.adopt_active_state_transition(timeout=3)
        first.activate(timeout=3)
        # Same caller-facing subscriber_id on two different PRs must get distinct storage keys.
        assert first.compute("register", {
            "repo": "owner/repo", "number": 11, "subscriber_id": "same-label",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "run.py"], "cwd": str(dir_a)},
        })["registered"] is True
        assert first.compute("register", {
            "repo": "owner/repo", "number": 12, "subscriber_id": "same-label",
            "until": [MERGED],
            "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
            "notify": {"argv": [sys.executable, "run.py"], "cwd": str(dir_b)},
        })["registered"] is True

        disk_v2 = json.loads(paths.isolated_subscriptions.read_bytes())
        assert disk_v2["activeStateVersion"] == 2
        assert disk_v2["engineGeneration"] == watch_storage.WATCH_MAP_ENGINE_GENERATION
        assert disk_v2["envelopeExtension"] == {"retained": True}
        assert disk_v2["stateByVersion"]["1"] == initial_v1["stateByVersion"]["1"]
        assert disk_v2["stateByVersion"]["3"] == {"futureOpaque": {"keep": 1}}
        sub_map = disk_v2["stateByVersion"]["2"]["subscriptions"]
        assert isinstance(sub_map, dict) and len(sub_map) == 3
        keys_before_restart = {
            (entry["number"], entry["subscriber_id"]): sid for sid, entry in sub_map.items()
        }
        assert len(set(keys_before_restart.values())) == 3
        # Legacy-cwd entry must not have ACK registration_id or pending fields.
        legacy_entry = sub_map[keys_before_restart[(11, "same-label")]]
        assert legacy_entry["notification_protocol"] == LEGACY_CALLBACK_CWD
        assert legacy_entry["notify"]["cwd"] == str(dir_a)
        assert "registration_id" not in legacy_entry and "pending" not in legacy_entry

        # Older v1-only storage parser must refuse the advanced engineGeneration.
        with pytest.raises(ValueError, match="newer engine generation"):
            watch_storage._subscription_entries(disk_v2)
    finally:
        first.close(timeout=3)

    # Cold restart preserves exact storage_id keys and all three subscriptions.
    second = _active_writer(root)
    try:
        second.adopt_active_state_transition(timeout=3)
        second.activate(timeout=3)
        assert second.compute("status", {})["subscribers"] == {
            "owner/repo#1": ["preexisting-v1"],
            "owner/repo#11": ["same-label"],
            "owner/repo#12": ["same-label"],
        }
        # Remove one subscription and confirm surviving storage keys are unchanged.
        assert second.compute("unregister", {
            "repo": "owner/repo", "number": 1, "subscriber_id": "preexisting-v1",
        })["unregistered"] is True
        after_unreg = json.loads(paths.isolated_subscriptions.read_bytes())
        surviving = after_unreg["stateByVersion"]["2"]["subscriptions"]
        assert surviving[keys_before_restart[(11, "same-label")]]["notify"]["cwd"] == str(dir_a)
        assert surviving[keys_before_restart[(12, "same-label")]]["notify"]["cwd"] == str(dir_b)

        # Removing the last context-bearing subscriptions must NOT downgrade activeStateVersion.
        assert second.compute("unregister", {
            "repo": "owner/repo", "number": 11, "subscriber_id": "same-label",
        })["unregistered"] is True
        assert second.compute("unregister", {
            "repo": "owner/repo", "number": 12, "subscriber_id": "same-label",
        })["unregistered"] is True
        after_empty = json.loads(paths.isolated_subscriptions.read_bytes())
        assert after_empty["activeStateVersion"] == 2
        assert after_empty["engineGeneration"] == watch_storage.WATCH_MAP_ENGINE_GENERATION
        assert after_empty["stateByVersion"]["2"]["subscriptions"] == {}
        assert after_empty["stateByVersion"]["1"] == initial_v1["stateByVersion"]["1"]
        assert after_empty["stateByVersion"]["3"] == {"futureOpaque": {"keep": 1}}
    finally:
        second.close(timeout=3)


def test_real_relative_callbacks_run_in_each_subscriber_cwd_without_changing_daemon_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    dir_a = tmp_path / "workspace-a"
    dir_b = tmp_path / "workspace-b"
    daemon_dir = tmp_path / "daemon-home"
    for d in (root, dir_a, dir_b, daemon_dir):
        d.mkdir()

    callback_source = (
        "import json, os, pathlib, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "pathlib.Path('result.json').write_text("
        "json.dumps({'cwd': os.getcwd(), 'payload': payload}), encoding='utf-8')\n"
    )
    (dir_a / "rel_hook.py").write_text(callback_source, encoding="utf-8")
    (dir_b / "rel_hook.py").write_text(callback_source, encoding="utf-8")

    _commit_active_root(root, monkeypatch, legacy_doc=[])
    monkeypatch.chdir(daemon_dir)
    initial_daemon_cwd = os.getcwd()

    snapshots: dict[int, PRSnapshot] = {
        1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40),
        2: PRSnapshot(pr_state="open", merged=False, head_sha="b" * 40),
    }

    owner = _active_writer(root, fetch=lambda _repo, number: snapshots[number], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        # Subscriber A uses legacy_callback_cwd/v1 with relative script path.
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 1,
            "subscriber_id": "sub-a",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "rel_hook.py"], "cwd": str(dir_a)},
        })["registered"] is True
        # Subscriber B uses acknowledged_notifications/v1 with relative script path.
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 2,
            "subscriber_id": "sub-b",
            "until": [MERGED],
            "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
            "notify": {"argv": [sys.executable, "rel_hook.py"], "cwd": str(dir_b)},
        })["registered"] is True

        # Trigger both transitions.
        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        snapshots[2] = PRSnapshot(pr_state="closed", merged=True, head_sha="b" * 40)

        out_a = dir_a / "result.json"
        out_b = dir_b / "result.json"
        _wait_until(lambda: out_a.is_file() and out_b.is_file(), timeout=8.0)

        rec_a = json.loads(out_a.read_text(encoding="utf-8"))
        rec_b = json.loads(out_b.read_text(encoding="utf-8"))
        assert Path(rec_a["cwd"]).resolve() == dir_a.resolve()
        assert Path(rec_b["cwd"]).resolve() == dir_b.resolve()
        # Cwd must never leak into the immutable event payload.
        assert "cwd" not in rec_a["payload"] and "callback_cwd" not in rec_a["payload"]
        assert "cwd" not in rec_b["payload"] and "callback_cwd" not in rec_b["payload"]
        assert rec_a["payload"]["subscriber_id"] == "sub-a"
        assert rec_b["payload"]["subscriber_id"] == "sub-b"
        assert os.getcwd() == initial_daemon_cwd
    finally:
        owner.close(timeout=3)


def test_missing_cwd_at_execution_refuses_launch_without_creating_dir_or_falling_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    vanished_legacy = tmp_path / "vanished-legacy"
    vanished_ack = tmp_path / "vanished-ack"
    for d in (root, vanished_legacy, vanished_ack):
        d.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    # Place a trap script in daemon cwd to prove no fallback occurs.
    trap_dir = tmp_path / "daemon-cwd"
    trap_dir.mkdir()
    trap_marker = trap_dir / "fallback-ran.txt"
    (trap_dir / "hook.py").write_text(
        f"import pathlib; pathlib.Path({str(trap_marker)!r}).write_text('bad')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(trap_dir)

    snapshots: dict[int, PRSnapshot] = {
        1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40),
        2: PRSnapshot(pr_state="open", merged=False, head_sha="b" * 40),
    }

    owner = _active_writer(root, fetch=lambda _repo, number: snapshots[number], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        assert owner.compute("register", {
            "repo": "owner/repo", "number": 1, "subscriber_id": "leg-missing",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(vanished_legacy)},
        })["registered"] is True
        assert owner.compute("register", {
            "repo": "owner/repo", "number": 2, "subscriber_id": "ack-missing",
            "until": [MERGED],
            "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(vanished_ack)},
        })["registered"] is True
    finally:
        owner.close(timeout=3)

    # Delete both directories before restart; cold restore must still succeed.
    vanished_legacy.rmdir()
    vanished_ack.rmdir()

    restarted = _active_writer(
        root, fetch=lambda _repo, number: snapshots[number], poll_interval=0.02,
    )
    try:
        restarted.adopt_active_state_transition(timeout=3)
        restarted.activate(timeout=3)
        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        snapshots[2] = PRSnapshot(pr_state="closed", merged=True, head_sha="b" * 40)

        def both_recorded() -> bool:
            st = restarted.compute("status", {})
            leg_outcomes = st["legacy_callback_history"]["outcomes"]
            pending = st["pending_deliveries"]
            return (
                len(leg_outcomes) == 1
                and len(pending) == 1
                and pending[0]["attempts"] >= 1
            )

        _wait_until(both_recorded, timeout=8.0)
        status = restarted.compute("status", {})
        leg_out = status["legacy_callback_history"]["outcomes"][0]
        assert leg_out["outcome"] == "unknown"
        assert leg_out["error"] == "callback_error"
        assert str(vanished_legacy) not in json.dumps(status)
        assert str(vanished_ack) not in json.dumps(status)

        ack_pending = status["pending_deliveries"][0]
        assert ack_pending["last_error"] == "callback_error"
        assert ack_pending["attempts"] >= 1
        assert not vanished_legacy.exists()
        assert not vanished_ack.exists()
        assert not trap_marker.exists()
    finally:
        restarted.close(timeout=3)


@pytest.mark.parametrize("kind", ["legacy-with-reg-id", "relative-cwd", "legacy-with-timeout"])
def test_v2_restore_refuses_malformed_or_contradictory_cwd_entries_strictly(
    tmp_path: Path, kind: str,
) -> None:
    entry: dict[str, Any] = {
        "repo": "owner/repo",
        "number": 1,
        "subscriber_id": "s1",
        "until": [MERGED],
        "notification_protocol": LEGACY_CALLBACK_CWD,
        "notify": {"argv": [sys.executable], "cwd": str(tmp_path)},
    }
    if kind == "legacy-with-reg-id":
        entry["registration_id"] = "should-not-exist"
    elif kind == "relative-cwd":
        entry["notify"]["cwd"] = "relative/path"
    elif kind == "legacy-with-timeout":
        entry["notify"]["timeout"] = 5

    registry = WatchRegistry()
    with pytest.raises(ValueError):
        registry.restore_state(
            VersionedSubscriptions([entry], storage_ids=("sid-1",), allow_callback_cwd=True),
            strict=True,
        )
    assert registry.status() == {}


def test_legacy_cwd_owned_cleanup_error_retains_custody_until_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import watch_notification

    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    retry_attempts = 0
    allow_settle = False

    def retry_fn(_deadline: float) -> None:
        nonlocal retry_attempts
        retry_attempts += 1
        if not allow_settle:
            raise OSError("child job still terminating")

    cleanup_error = OwnedCleanupError(None, cleanup_retry=retry_fn)

    def fail_owned(*_args: Any, **_kwargs: Any) -> Any:
        raise cleanup_error

    monkeypatch.setattr(watch_notification, "run_owned", fail_owned)

    snapshots = {1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40)}
    owner = _active_writer(root, fetch=lambda _r, n: snapshots[n], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 1,
            "subscriber_id": "cleanup-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(sub_dir)},
        })["registered"] is True

        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        _wait_until(
            lambda: len(owner.compute("status", {})["legacy_callback_history"]["outcomes"]) == 1,
            timeout=5.0,
        )
        assert owner.daemon._deliveries.unsettled_cleanups == [cleanup_error]

        # First drain fails cleanup retry and MUST retain writer.lock custody.
        with pytest.raises(TimeoutError, match="unsettled-cleanup"):
            owner.drain_and_release(timeout=0.5)
        assert owner.writer_held
        assert retry_attempts >= 1
        assert owner.daemon._deliveries.unsettled_cleanups == [cleanup_error]

        # Second drain settles the retained cleanup and releases custody cleanly.
        allow_settle = True
        owner.drain_and_release(timeout=3.0)
        assert not owner.writer_held
        assert retry_attempts >= 2
        assert owner.daemon._deliveries.unsettled_cleanups == []
    finally:
        owner.close(timeout=3)


def test_acknowledged_cwd_owned_cleanup_error_settles_before_launching_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import watch_notification
    from agent_pull_requests.watch_registry import WatchKey

    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    launch_count = 0
    retry_attempts = 0
    allow_settle = False

    def retry_fn(_deadline: float) -> None:
        nonlocal retry_attempts
        retry_attempts += 1
        if not allow_settle:
            raise OSError("acknowledged child job still terminating")

    cleanup_error = OwnedCleanupError(None, cleanup_retry=retry_fn)

    def controlled_owned(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal launch_count
        launch_count += 1
        if launch_count == 1:
            raise cleanup_error
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(watch_notification, "run_owned", controlled_owned)

    snapshots = {1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40)}
    owner = _active_writer(root, fetch=lambda _r, n: snapshots[n], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        reg = owner.compute("register", {
            "repo": "owner/repo",
            "number": 1,
            "subscriber_id": "ack-cleanup-sub",
            "until": [MERGED],
            "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(sub_dir)},
        })
        assert reg["registered"] is True
        reg_id = reg["registration_id"]

        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        _wait_until(
            lambda: (
                launch_count == 1
                and reg_id in owner.daemon._deliveries.registration_cleanups
            ),
            timeout=5.0,
        )

        # Force the retry deadline immediately while cleanup settlement still fails.
        key = WatchKey("owner/repo", 1)
        sub = owner.daemon._registry.subscriber(key, "ack-cleanup-sub")
        assert sub is not None and sub.pending is not None
        sub.pending["next_attempt"] = 0.0
        owner.daemon._deliveries.changed.set()

        _wait_until(lambda: retry_attempts >= 1, timeout=5.0)
        # No second callback launch is permitted while the retained cleanup is unsettled.
        assert launch_count == 1
        assert owner.daemon._deliveries.registration_cleanups[reg_id] is cleanup_error
        assert owner.daemon._deliveries.unsettled_cleanups == [cleanup_error]

        # Now allow settlement and trigger the next retry tick: cleanup settles, then attempt 2
        # launches and acknowledges cleanly.
        allow_settle = True
        sub.pending["next_attempt"] = 0.0
        owner.daemon._deliveries.changed.set()

        _wait_until(
            lambda: (
                launch_count == 2
                and owner.compute("status", {})["pending_deliveries"] == []
            ),
            timeout=5.0,
        )
        assert retry_attempts >= 2
        assert owner.daemon._deliveries.registration_cleanups == {}
        assert owner.daemon._deliveries.unsettled_cleanups == []
    finally:
        owner.close(timeout=3)


def test_unsettled_cleanups_count_against_max_workers_and_settle_during_normal_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import watch_notification

    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    retry_attempts = 0
    allow_settle = False
    second_launched = 0

    def retry_fn(_deadline: float) -> None:
        nonlocal retry_attempts
        retry_attempts += 1
        if not allow_settle:
            raise OSError("legacy child scope still unsettled")

    cleanup_error = OwnedCleanupError(None, cleanup_retry=retry_fn)

    def controlled_owned(argv: list[str], **_kwargs: Any) -> Any:
        nonlocal second_launched
        if argv[-1] == "first.py":
            raise cleanup_error
        second_launched += 1
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(watch_notification, "run_owned", controlled_owned)

    snapshots = {
        1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40),
        2: PRSnapshot(pr_state="open", merged=False, head_sha="b" * 40),
    }
    owner = _active_writer(root, fetch=lambda _r, n: snapshots[n], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.daemon._deliveries.max_workers = 1
        owner.activate(timeout=3)
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 1,
            "subscriber_id": "first-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "first.py"], "cwd": str(sub_dir)},
        })["registered"] is True
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 2,
            "subscriber_id": "second-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "second.py"], "cwd": str(sub_dir)},
        })["registered"] is True

        # Trigger first subscriber -> leaves 1 unsettled cleanup occupying max_workers=1.
        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        _wait_until(
            lambda: owner.daemon._deliveries.unsettled_cleanups == [cleanup_error],
            timeout=5.0,
        )
        # Trigger second subscriber while capacity is exhausted by the unsettled cleanup.
        snapshots[2] = PRSnapshot(pr_state="closed", merged=True, head_sha="b" * 40)
        # Scheduler must keep making bounded cleanup progress even at zero spare capacity,
        # without launching the second subscriber yet.
        _wait_until(lambda: retry_attempts >= 2, timeout=5.0)
        assert second_launched == 0
        assert owner.daemon._deliveries.unsettled_cleanups == [cleanup_error]

        # Allowing cleanup settlement frees the capacity slot during normal operation
        # and admits the queued second subscriber without needing close().
        allow_settle = True
        _wait_until(
            lambda: (
                second_launched == 1
                and owner.daemon._deliveries.unsettled_cleanups == []
            ),
            timeout=5.0,
        )
    finally:
        owner.close(timeout=3)


def test_v2_map_advances_engine_generation_and_refuses_prior_restart_populated_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    paths = watch_state_paths(root)
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    owner = _active_writer(root, poll_interval=30.0)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 7,
            "subscriber_id": "map-epoch-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(sub_dir)},
        })["registered"] is True
        disk = json.loads(paths.isolated_subscriptions.read_bytes())
        assert disk["activeStateVersion"] == 2
        assert disk["engineGeneration"] == watch_storage.WATCH_MAP_ENGINE_GENERATION

        # Populated map must refuse prior-generation restart request without stopping owner.
        refused_pop = owner.compute(
            "shutdown", {"restart_engine_generation": watch_storage.WATCH_ENGINE_GENERATION},
        )
        assert "error" in refused_pop and not refused_pop.get("shutting_down")
        assert owner.daemon.effects_enabled

        # Empty map retains the advanced epoch and still refuses prior-generation restart.
        assert owner.compute("unregister", {
            "repo": "owner/repo", "number": 7, "subscriber_id": "map-epoch-sub",
        })["unregistered"] is True
        disk_empty = json.loads(paths.isolated_subscriptions.read_bytes())
        assert disk_empty["activeStateVersion"] == 2
        assert disk_empty["engineGeneration"] == watch_storage.WATCH_MAP_ENGINE_GENERATION
        assert disk_empty["stateByVersion"]["2"]["subscriptions"] == {}

        refused_empty = owner.compute(
            "shutdown", {"restart_engine_generation": watch_storage.WATCH_ENGINE_GENERATION},
        )
        assert "error" in refused_empty and not refused_empty.get("shutting_down")
        assert owner.daemon.effects_enabled

        # Compatible map-generation restart request succeeds cleanly.
        accepted = owner.compute(
            "shutdown",
            {"restart_engine_generation": watch_storage.WATCH_MAP_ENGINE_GENERATION},
        )
        assert accepted == {"shutting_down": True}
    finally:
        owner.close(timeout=3)

    # Downgrading engineGeneration back to 1 on an activeStateVersion == 2 envelope must refuse.
    tampered = json.loads(paths.isolated_subscriptions.read_bytes())
    tampered["engineGeneration"] = watch_storage.WATCH_ENGINE_GENERATION
    write_private(paths.isolated_subscriptions, tampered, create_parent=False)
    cold = _active_writer(root)
    try:
        with pytest.raises(PermissionError, match="updated engine generation"):
            cold.adopt_active_state_transition(timeout=3)
        assert not cold.writer_held
    finally:
        cold.close(timeout=3)


def test_unsettled_cleanup_rotation_prevents_deadline_hog_from_starving_recoverable_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agent_procutil.owned_process import OwnedCleanupError

    from agent_pull_requests import watch_notification

    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    release_hog = False
    hog_attempts = 0
    recoverable_settled = False
    third_launched = 0

    def hog_retry(deadline: float) -> None:
        nonlocal hog_attempts
        hog_attempts += 1
        if release_hog:
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining + 0.01, 0.3))
        raise OSError("slow cleanup consumed its entire deadline")

    def recoverable_retry(_deadline: float) -> None:
        nonlocal recoverable_settled
        recoverable_settled = True

    hog_error = OwnedCleanupError(None, cleanup_retry=hog_retry)
    recoverable_error = OwnedCleanupError(None, cleanup_retry=recoverable_retry)

    def controlled_owned(argv: list[str], **_kwargs: Any) -> Any:
        nonlocal third_launched
        script = argv[-1]
        if script == "hog.py":
            raise hog_error
        if script == "recoverable.py":
            raise recoverable_error
        third_launched += 1
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(watch_notification, "run_owned", controlled_owned)

    snapshots = {
        1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40),
        2: PRSnapshot(pr_state="open", merged=False, head_sha="b" * 40),
        3: PRSnapshot(pr_state="open", merged=False, head_sha="c" * 40),
    }
    owner = _active_writer(root, fetch=lambda _r, n: snapshots[n], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.daemon._deliveries.max_workers = 2
        owner.activate(timeout=3)
        for num, sub_id, script in (
            (1, "hog-sub", "hog.py"),
            (2, "rec-sub", "recoverable.py"),
            (3, "third-sub", "third.py"),
        ):
            assert owner.compute("register", {
                "repo": "owner/repo",
                "number": num,
                "subscriber_id": sub_id,
                "until": [MERGED],
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable, script], "cwd": str(sub_dir)},
            })["registered"] is True

        # Trigger hog first, then recoverable second, then third while capacity=2 is full.
        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        _wait_until(
            lambda: hog_error in owner.daemon._deliveries.unsettled_cleanups,
            timeout=5.0,
        )
        snapshots[2] = PRSnapshot(pr_state="closed", merged=True, head_sha="b" * 40)
        snapshots[3] = PRSnapshot(pr_state="closed", merged=True, head_sha="c" * 40)

        # Even while hog keeps consuming its deadline, rotation + fair slicing settles
        # recoverable_error promptly, freeing 1 capacity slot so third-sub launches.
        _wait_until(
            lambda: recoverable_settled and third_launched == 1,
            timeout=6.0,
        )
        assert hog_attempts >= 1
        assert owner.daemon._deliveries.unsettled_cleanups == [hog_error]
    finally:
        release_hog = True
        owner.close(timeout=5)


def test_poll_loop_persist_refusal_rolls_back_legacy_cwd_with_original_storage_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_registry import WatchKey
    from agent_pull_requests.watch_storage import StateWriteRefused

    root = tmp_path / "state"
    sub_dir = tmp_path / "sub-dir"
    root.mkdir()
    sub_dir.mkdir()
    _commit_active_root(root, monkeypatch, legacy_doc=[])

    snapshots = {1: PRSnapshot(pr_state="open", merged=False, head_sha="a" * 40)}
    owner = _active_writer(root, fetch=lambda _r, n: snapshots[n], poll_interval=0.02)
    try:
        owner.adopt_active_state_transition(timeout=3)
        owner.activate(timeout=3)
        assert owner.compute("register", {
            "repo": "owner/repo",
            "number": 1,
            "subscriber_id": "sub-rollback",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(sub_dir)},
        })["registered"] is True

        key = WatchKey("owner/repo", 1)
        _wait_until(
            lambda: (
                (sub := owner.daemon._registry.subscriber(key, "sub-rollback")) is not None
                and sub.baseline is not None
            ),
            timeout=5.0,
        )
        sub_before = owner.daemon._registry.subscriber(key, "sub-rollback")
        assert sub_before is not None
        original_sid = sub_before.storage_id
        original_baseline = sub_before.baseline

        # Force definite persistence refusal when the merged transition fires.
        refused = False

        def fail_write(*_args: Any, **_kwargs: Any) -> None:
            nonlocal refused
            refused = True
            raise StateWriteRefused("controlled definite write refusal")

        monkeypatch.setattr(watch_transition_active, "write_private", fail_write)
        snapshots[1] = PRSnapshot(pr_state="closed", merged=True, head_sha="a" * 40)
        _wait_until(lambda: refused and not owner.read_ready, timeout=5.0)

        restored = owner.daemon._registry.subscriber(key, "sub-rollback")
        assert restored is not None
        assert restored.storage_id == original_sid
        assert restored.callback_context is True
        assert restored.acknowledged is False
        assert restored.notify["cwd"] == str(sub_dir)
        assert restored.baseline == original_baseline
    finally:
        owner.close(timeout=3)


def test_unversioned_legacy_list_with_notify_cwd_fails_reattach_explicitly(
    tmp_path: Path,
) -> None:
    sub_dir = tmp_path / "caller-dir"
    sub_dir.mkdir()
    legacy_path = watch_state_paths(tmp_path).legacy_subscriptions
    original = (json.dumps([{
        "repo": "owner/repo",
        "number": 1,
        "subscriber_id": "unversioned-cwd",
        "until": [MERGED],
        "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(sub_dir)},
    }]) + "\n").encode("utf-8")
    legacy_path.write_bytes(original)

    with pytest.raises(ValueError, match="invalid persisted acknowledged subscription"):
        WatchDaemon(
            fetch=lambda *_: pytest.fail("must not fetch on refused reattach"),
            state_root=tmp_path,
        )
    assert legacy_path.read_bytes() == original
