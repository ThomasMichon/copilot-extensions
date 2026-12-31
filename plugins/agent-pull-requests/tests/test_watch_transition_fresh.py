"""Cross-platform fresh-root isolated watch bootstrap and historical-engine fencing."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
from single_instance_lease import SingleInstance
from work_coalescing_singleton.client import request as tcp_request

from agent_pull_requests import _installation_context as guest_env
from agent_pull_requests.watch_contract import MERGED, PRSnapshot
from agent_pull_requests.watch_daemon import endpoint_from_rendezvous, read_lock_data
from agent_pull_requests.watch_installation import WatchInstallation
from agent_pull_requests.watch_notification import (
    ACKNOWLEDGED_NOTIFICATIONS,
    LEGACY_CALLBACK_CWD,
    SUBSCRIBER_CWD,
)
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_storage import (
    WATCH_MAP_ENGINE_GENERATION,
    read_transition_phase,
    watch_state_paths,
)
from agent_pull_requests.watch_transition_active import (
    preflight_watch_state,
    serve_active_isolated,
)
from agent_pull_requests.watch_transition_fresh import (
    FRESH_BARRIER_BACKEND,
    bootstrap_fresh_isolated_root,
)
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.active_startup")
Document = dict[str, Any]


def _wait_until(predicate: Callable[[], object], *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for fresh isolated watch condition")


def test_fresh_root_bootstraps_and_serves_subscriber_cwd_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "fresh-state"
    dir_a = tmp_path / "caller-a"
    dir_b = tmp_path / "caller-b"
    dir_a.mkdir()
    dir_b.mkdir()
    marker_a = dir_a / "cwd.txt"
    marker_b = dir_b / "cwd.txt"
    script = (
        "import os, pathlib\n"
        "pathlib.Path('cwd.txt').write_text(os.getcwd(), encoding='utf-8')\n"
    )
    (dir_a / "record.py").write_text(script, encoding="utf-8")
    (dir_b / "record.py").write_text(script, encoding="utf-8")

    # Fresh bootstrap succeeds on both POSIX and Windows with no Windows mocks.
    assert bootstrap_fresh_isolated_root(state_root) is True
    assert read_transition_phase(state_root) == "active"
    assert preflight_watch_state(state_root) == "active"
    paths = watch_state_paths(state_root)
    assert paths.historical_lock.is_dir()
    assert paths.isolated_subscriptions.is_file()
    assert not paths.legacy_subscriptions.exists()
    journal = json.loads(paths.journal.read_text(encoding="utf-8"))
    assert journal["seal"]["backend"] == FRESH_BARRIER_BACKEND
    assert journal["import"]["sourceBytes"] == 0

    # Un-updated historical engines attempting to acquire the legacy lock path fail closed.
    with pytest.raises((IsADirectoryError, PermissionError, OSError)):
        SingleInstance(state_root, service="agent-pull-requests-watch").acquire()

    # Run a real standalone active server, register two distinct caller cwds, restart, and fire.
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))
    pr_merged = False

    def fetch(repo: str, number: int) -> PRSnapshot:
        return PRSnapshot(
            pr_state="closed" if pr_merged else "open",
            merged=pr_merged,
            head_sha="a" * 40,
            checks_state="success",
        )

    last_endpoint: list[tuple[str, int, str] | None] = [None]

    def run_instance(
        action: Callable[[tuple[str, int, str]], None],
    ) -> None:
        errors: list[BaseException] = []
        prior = last_endpoint[0]
        thread = threading.Thread(
            target=lambda: _capture(
                errors,
                lambda: serve_active_isolated(
                    state_root,
                    fetch=fetch,
                    native_fetch=None,
                    poll_interval=0.05,
                    drain_timeout=3.0,
                ),
            ),
            daemon=True,
        )
        thread.start()
        endpoint: tuple[str, int, str] | None = None
        try:
            _wait_until(
                lambda: (
                    (ep := endpoint_from_rendezvous(read_lock_data())) is not None
                    and ep != prior
                ),
            )
            endpoint = endpoint_from_rendezvous(read_lock_data())
            assert endpoint is not None
            last_endpoint[0] = endpoint
            action(endpoint)
        finally:
            if endpoint is not None:
                with suppress(Exception):
                    tcp_request(
                        *endpoint, kind="shutdown", key="stop", payload={},
                        request_deadline_s=5.0,
                    )
            thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not errors

    def _capture(errors: list[BaseException], fn: Callable[[], int]) -> None:
        try:
            assert fn() == 0
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append(exc)

    def register_two(endpoint: tuple[str, int, str]) -> None:
        health = tcp_request(
            *endpoint, kind="health", key="h1", payload={}, request_deadline_s=5.0,
        )
        assert SUBSCRIBER_CWD in health["capabilities"]
        reg_a = tcp_request(
            *endpoint, kind="register", key="ra", request_deadline_s=5.0,
            payload={
                "repo": "owner/repo",
                "number": 11,
                "subscriber_id": "sub-a",
                "until": [MERGED],
                "notification_protocol": LEGACY_CALLBACK_CWD,
                "notify": {"argv": [sys.executable, "record.py"], "cwd": str(dir_a)},
            },
        )
        assert reg_a["registered"] is True
        assert reg_a["callback_context_protocol"] == SUBSCRIBER_CWD
        assert reg_a["callback_cwd"] == str(dir_a)

        reg_b = tcp_request(
            *endpoint, kind="register", key="rb", request_deadline_s=5.0,
            payload={
                "repo": "owner/repo",
                "number": 11,
                "subscriber_id": "sub-b",
                "until": [MERGED],
                "notification_protocol": ACKNOWLEDGED_NOTIFICATIONS,
                "notify": {
                    "argv": [sys.executable, "record.py"],
                    "cwd": str(dir_b),
                    "timeout": 10,
                },
            },
        )
        assert reg_b["registered"] is True
        assert reg_b["callback_context_protocol"] == SUBSCRIBER_CWD
        assert reg_b["callback_cwd"] == str(dir_b)

    run_instance(register_two)

    # Verify v2 map persistence with updated engine generation and zero legacy file writes.
    persisted = json.loads(paths.isolated_subscriptions.read_text(encoding="utf-8"))
    assert persisted["activeStateVersion"] == 2
    assert persisted["engineGeneration"] == WATCH_MAP_ENGINE_GENERATION
    assert len(persisted["stateByVersion"]["2"]["subscriptions"]) == 2
    assert not paths.legacy_subscriptions.exists()

    # Restart on the same root, transition the PR to merged, and prove both relative scripts
    # execute in their own subscriber cwd without altering the daemon's cwd.
    pr_merged = True

    def verify_delivery(_endpoint: tuple[str, int, str]) -> None:
        _wait_until(lambda: marker_a.is_file() and marker_b.is_file(), timeout=5.0)
        assert Path(marker_a.read_text(encoding="utf-8")).resolve() == dir_a.resolve()
        assert Path(marker_b.read_text(encoding="utf-8")).resolve() == dir_b.resolve()

    run_instance(verify_delivery)


@pytest.mark.parametrize("artifact", ["legacy_lock", "legacy_subscriptions"])
def test_fresh_bootstrap_never_touches_preexisting_legacy_root(
    tmp_path: Path, artifact: str,
) -> None:
    paths = watch_state_paths(tmp_path)
    if artifact == "legacy_lock":
        paths.historical_lock.write_bytes(b"historical-lock")
    else:
        paths.legacy_subscriptions.write_bytes(b"[]\n")

    assert bootstrap_fresh_isolated_root(tmp_path) is False
    assert read_transition_phase(tmp_path) == "absent"
    assert preflight_watch_state(tmp_path) == "legacy"
    assert not paths.journal.exists()
    assert not paths.isolated_subscriptions.parent.exists()


@pytest.mark.parametrize(
    "tamper",
    ["legacy_file", "retained_lock", "source_bytes", "unexpected_entry", "wrong_barrier"],
)
def test_tampered_fresh_barrier_refuses_before_acquiring_writer_lock(
    tmp_path: Path, tamper: str,
) -> None:
    assert bootstrap_fresh_isolated_root(tmp_path) is True
    paths = watch_state_paths(tmp_path)
    journal = json.loads(paths.journal.read_text(encoding="utf-8"))

    if tamper == "legacy_file":
        paths.legacy_subscriptions.write_bytes(b"[]\n")
    elif tamper == "retained_lock":
        paths.retained_lock.write_bytes(b"stray")
    elif tamper == "source_bytes":
        journal["import"]["sourceBytes"] = 2
        write_private(paths.journal, journal, create_parent=False)
    elif tamper == "unexpected_entry":
        (paths.historical_lock / "stray.txt").write_bytes(b"x")
    elif tamper == "wrong_barrier":
        journal["seal"]["barrier"]["inode"] += 1
        write_private(paths.journal, journal, create_parent=False)

    with pytest.raises(ValueError, match="guarded recovery"):
        preflight_watch_state(tmp_path)

    owner = WatchWriter(
        root=tmp_path, authorize=lambda _: None, fetch=lambda *_: PRSnapshot(pr_state="open"),
    )
    try:
        with pytest.raises(PermissionError):
            owner.adopt_active_state_transition(timeout=2)
        assert not owner.writer_held
        assert not owner.read_ready
        assert not owner.daemon.effects_enabled
    finally:
        owner.close(timeout=2)


def test_governed_fresh_root_bootstraps_and_survives_generation_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_watch_installation import _installation
    from test_watch_runtime import _advance_installation

    monkeypatch.setattr(guest_env, "_is_wsl_guest", lambda: False)
    gen1 = _installation(tmp_path)
    with gen1.transaction(timeout=3, environment={}) as guard:
        assert bootstrap_fresh_isolated_root(
            gen1.state_root, installation=gen1, guard=guard,
        ) is True
        assert preflight_watch_state(
            gen1.state_root, installation=gen1, guard=guard,
        ) == "active"

    advance = cast(Callable[[WatchInstallation, Path], WatchInstallation], _advance_installation)
    gen2 = advance(gen1, tmp_path)
    assert preflight_watch_state(gen2.state_root, installation=gen2) == "active"
    with gen2.transaction(timeout=3, environment={}) as guard:
        assert preflight_watch_state(
            gen2.state_root, installation=gen2, guard=guard,
        ) == "active"


def test_interrupted_bootstrap_before_journal_publication_recovers_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_write_private = fresh.write_private

    def fail_on_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == paths.journal:
            raise OSError("simulated crash before journal publication")
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", fail_on_journal)
    with pytest.raises(OSError, match="simulated crash"):
        bootstrap_fresh_isolated_root(tmp_path)

    # Barrier directory, writer.lock, empty isolated state, and fresh-bootstrap marker remain;
    # historical engines are still excluded throughout the interrupted window.
    assert paths.historical_lock.is_dir()
    assert paths.writer_lock.is_file()
    assert paths.isolated_subscriptions.is_file()
    assert (paths.historical_lock / "fresh-bootstrap.json").is_file()
    assert not paths.journal.exists()
    assert fresh.has_pending_fresh_bootstrap(tmp_path) is True
    with pytest.raises((IsADirectoryError, PermissionError, OSError)):
        SingleInstance(tmp_path, service="agent-pull-requests-watch").acquire()

    # Retry under the real writer recovers cleanly and commits active isolated state.
    monkeypatch.setattr(fresh, "write_private", real_write_private)
    assert bootstrap_fresh_isolated_root(tmp_path) is True
    assert not (paths.historical_lock / "fresh-bootstrap.json").exists()
    assert read_transition_phase(tmp_path) == "active"
    assert preflight_watch_state(tmp_path) == "active"


def test_leftover_bootstrap_marker_after_journal_publication_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_unlink = fresh._unlink_marker

    monkeypatch.setattr(fresh, "_unlink_marker", lambda _paths: None)
    with pytest.raises(PermissionError, match="unexpected entries"):
        bootstrap_fresh_isolated_root(tmp_path)
    assert paths.journal.is_file()
    assert (paths.historical_lock / "fresh-bootstrap.json").is_file()
    assert fresh.has_pending_fresh_bootstrap(tmp_path) is True

    monkeypatch.setattr(fresh, "_unlink_marker", real_unlink)
    assert bootstrap_fresh_isolated_root(tmp_path) is False
    assert not (paths.historical_lock / "fresh-bootstrap.json").exists()
    assert preflight_watch_state(tmp_path) == "active"


def test_concurrent_starts_paused_before_journal_wait_and_converge_to_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_write_private = fresh.write_private
    paused = threading.Event()
    release = threading.Event()

    def pause_before_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == paths.journal:
            paused.set()
            assert release.wait(timeout=5.0)
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", pause_before_journal)
    peer_results: list[bool] = []
    peer_errors: list[BaseException] = []

    def run_peer() -> None:
        try:
            peer_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            peer_errors.append(exc)

    first = threading.Thread(target=run_peer, daemon=True)
    first.start()
    assert paused.wait(timeout=5.0)

    # Second concurrent start arrives while first holds writer.lock before journal publication.
    second_results: list[bool] = []
    second_errors: list[BaseException] = []

    def run_second() -> None:
        try:
            assert fresh.has_pending_fresh_bootstrap(tmp_path) is True
            second_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            second_errors.append(exc)

    second = threading.Thread(target=run_second, daemon=True)
    second.start()
    time.sleep(0.1)
    assert second.is_alive()

    release.set()
    first.join(timeout=5.0)
    second.join(timeout=5.0)
    assert not peer_errors and not second_errors
    assert peer_results == [True]
    assert second_results == [True]
    assert preflight_watch_state(tmp_path) == "active"


def test_unattributed_stray_barrier_directory_still_refuses(tmp_path: Path) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    paths.historical_lock.mkdir(mode=0o700)
    assert fresh.has_pending_fresh_bootstrap(tmp_path) is False
    with pytest.raises(ValueError, match="has no journal"):
        bootstrap_fresh_isolated_root(tmp_path)
    with pytest.raises(ValueError, match="has no journal"):
        preflight_watch_state(tmp_path)


def test_watch_boot_and_serve_restart_handle_pending_bootstrap_and_refuse_stray_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from agent_pull_requests import __main__ as cli
    from agent_pull_requests import watch_transition_fresh as fresh

    # 1) Interrupted marker-only root is accepted by _watch_boot and recovered by serve restart.
    pending_root = tmp_path / "pending"
    pending_root.mkdir()
    paths = watch_state_paths(pending_root)
    real_write_private = fresh.write_private

    def fail_on_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == paths.journal:
            raise OSError("simulated interruption before journal")
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", fail_on_journal)
    with pytest.raises(OSError, match="simulated interruption"):
        bootstrap_fresh_isolated_root(pending_root)
    monkeypatch.setattr(fresh, "write_private", real_write_private)

    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(pending_root))
    spawned: list[Any] = []
    monkeypatch.setattr(
        "agent_procutil.spawn_daemon",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )
    cli._watch_boot()
    assert len(spawned) == 1

    # serve restart recovers the marker-only root before probing active writer.lock.
    real_watch_boot = cli._watch_boot
    monkeypatch.setattr(cli, "_watch_boot", lambda: spawned.append("booted"))
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_k: {"pid": 12345})
    assert cli._cmd_serve_restart(argparse.Namespace(json=True)) == 0
    assert read_transition_phase(pending_root) == "active"
    assert preflight_watch_state(pending_root) == "active"

    # 2) Unattributed stray directory is still refused by both _watch_boot and _cmd_serve_restart.
    monkeypatch.setattr(cli, "_watch_boot", real_watch_boot)
    stray_root = tmp_path / "stray"
    stray_root.mkdir()
    watch_state_paths(stray_root).historical_lock.mkdir(mode=0o700)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(stray_root))
    with pytest.raises(ValueError, match="has no journal"):
        cli._watch_boot()
    with pytest.raises(ValueError, match="has no journal"):
        cli._cmd_serve_restart(argparse.Namespace(json=True))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX umask/mode check")
def test_writer_lock_born_0600_under_umask_022_allows_interrupted_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import stat

    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_write_isolated = fresh._write_isolated_candidate

    def fail_after_lease_and_marker(*_args: Any, **_kwargs: Any) -> bytes:
        raise OSError("simulated interruption immediately after lease + marker")

    old_umask = os.umask(0o022)
    try:
        monkeypatch.setattr(fresh, "_write_isolated_candidate", fail_after_lease_and_marker)
        with pytest.raises(OSError, match="simulated interruption"):
            bootstrap_fresh_isolated_root(tmp_path)
        assert stat.S_IMODE(paths.writer_lock.lstat().st_mode) == 0o600
        monkeypatch.setattr(fresh, "_write_isolated_candidate", real_write_isolated)
        assert bootstrap_fresh_isolated_root(tmp_path) is True
        assert preflight_watch_state(tmp_path) == "active"
    finally:
        os.umask(old_umask)


def test_hard_linked_marker_staging_tmp_cleaned_up_in_recovery_and_post_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from agent_pull_requests import watch_transition_fresh as fresh

    # Case A: pre-journal interruption with hard-linked .fresh-bootstrap.json.*.tmp present.
    pre_root = tmp_path / "pre-journal"
    pre_root.mkdir()
    pre_paths = watch_state_paths(pre_root)
    real_write_private = fresh.write_private

    def fail_on_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == pre_paths.journal:
            raise OSError("simulated interruption before journal")
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", fail_on_journal)
    with pytest.raises(OSError, match="simulated interruption"):
        bootstrap_fresh_isolated_root(pre_root)
    monkeypatch.setattr(fresh, "write_private", real_write_private)

    marker = pre_paths.historical_lock / "fresh-bootstrap.json"
    hardlink = pre_paths.historical_lock / ".fresh-bootstrap.json.99999.tmp"
    os.link(marker, hardlink)
    assert bootstrap_fresh_isolated_root(pre_root) is True
    assert not marker.exists()
    assert not hardlink.exists()
    assert preflight_watch_state(pre_root) == "active"

    # Case B: post-journal state with leftover staging tmp cleaned up on startup.
    post_root = tmp_path / "post-journal"
    post_root.mkdir()
    post_paths = watch_state_paths(post_root)
    assert bootstrap_fresh_isolated_root(post_root) is True
    leftover = post_paths.historical_lock / ".fresh-bootstrap.json.88888.tmp"
    leftover.write_bytes(b"{}")
    if sys.platform != "win32":
        os.chmod(leftover, 0o600)
    assert fresh.has_pending_fresh_bootstrap(post_root) is True
    assert bootstrap_fresh_isolated_root(post_root) is False
    assert not leftover.exists()
    assert preflight_watch_state(post_root) == "active"


def test_peer_arriving_immediately_after_marker_publication_waits_for_creator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    real_finish = fresh._finish_bootstrap_under_lease
    lease_held = threading.Event()
    release_creator = threading.Event()

    def pause_under_writer_lease(
        canonical: Path, paths: Any, binding: Document, barrier: tuple[int, int],
    ) -> bool:
        lease_held.set()
        assert release_creator.wait(timeout=5.0)
        return bool(real_finish(canonical, paths, binding, barrier))

    monkeypatch.setattr(fresh, "_finish_bootstrap_under_lease", pause_under_writer_lease)
    creator_results: list[bool] = []
    creator_errors: list[BaseException] = []

    def run_creator() -> None:
        try:
            creator_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            creator_errors.append(exc)

    creator = threading.Thread(target=run_creator, daemon=True)
    creator.start()
    assert lease_held.wait(timeout=5.0)

    # Peer arrives after atomic barrier+marker install while creator holds writer.lock.
    peer_results: list[bool] = []
    peer_errors: list[BaseException] = []

    def run_peer() -> None:
        try:
            peer_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            peer_errors.append(exc)

    peer = threading.Thread(target=run_peer, daemon=True)
    peer.start()
    time.sleep(0.1)
    assert peer.is_alive()

    release_creator.set()
    creator.join(timeout=5.0)
    peer.join(timeout=5.0)
    assert not creator_errors and not peer_errors
    assert creator_results == [True]
    assert peer_results == [True]
    assert preflight_watch_state(tmp_path) == "active"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink topology check")
def test_symlinked_watch_state_refused_before_cleaning_staging_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from agent_pull_requests import watch_transition_fresh as fresh

    root = tmp_path / "root"
    root.mkdir()
    paths = watch_state_paths(root)
    real_write_isolated = fresh._write_isolated_candidate

    def fail_before_isolated(*_args: Any, **_kwargs: Any) -> bytes:
        raise OSError("interrupted after marker before watch-state")

    monkeypatch.setattr(fresh, "_write_isolated_candidate", fail_before_isolated)
    with pytest.raises(OSError, match="interrupted after marker"):
        bootstrap_fresh_isolated_root(root)
    monkeypatch.setattr(fresh, "_write_isolated_candidate", real_write_isolated)

    foreign_dir = tmp_path / "foreign-target"
    foreign_dir.mkdir(mode=0o700)
    foreign_tmp = foreign_dir / ".subscriptions.json.victim.tmp"
    foreign_tmp.write_bytes(b"untouched")
    os.symlink(foreign_dir, paths.isolated_subscriptions.parent)

    with pytest.raises(PermissionError, match="plain directory"):
        bootstrap_fresh_isolated_root(root)
    assert foreign_tmp.read_bytes() == b"untouched"


def test_marker_publication_failure_rolls_back_creator_barrier_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_write_private = fresh.write_private

    def fail_on_marker(path: Path, data: Any, **kwargs: Any) -> None:
        if path.name == "fresh-bootstrap.json":
            raise OSError("simulated marker publication failure")
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", fail_on_marker)
    with pytest.raises(OSError, match="simulated marker publication failure"):
        bootstrap_fresh_isolated_root(tmp_path)
    assert not paths.historical_lock.exists()
    assert not list(tmp_path.glob(".fresh-bootstrap-stage.*"))

    monkeypatch.setattr(fresh, "write_private", real_write_private)
    assert bootstrap_fresh_isolated_root(tmp_path) is True
    assert preflight_watch_state(tmp_path) == "active"


def test_hard_kill_before_barrier_install_leaves_root_unblocked_for_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_move = fresh._move_dir_no_replace

    def simulate_kill_before_install(source: Path, _destination: Path) -> None:
        # Leave staged directory intact as a hard SIGKILL before atomic install would.
        raise RuntimeError(f"simulated kill with staged={source}")

    monkeypatch.setattr(fresh, "_remove_staged_dir", lambda _staged: None)
    monkeypatch.setattr(fresh, "_move_dir_no_replace", simulate_kill_before_install)
    with pytest.raises(RuntimeError, match="simulated kill"):
        bootstrap_fresh_isolated_root(tmp_path)
    assert not paths.historical_lock.exists()
    assert list(tmp_path.glob(".fresh-bootstrap-stage.*"))

    # Next start is completely unblocked because historical_lock was never created unattributed.
    monkeypatch.setattr(fresh, "_move_dir_no_replace", real_move)
    assert bootstrap_fresh_isolated_root(tmp_path) is True
    assert preflight_watch_state(tmp_path) == "active"


def test_atomic_no_replace_never_clobbers_racing_historical_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_move = fresh._move_dir_no_replace

    def race_historical_file_before_install(source: Path, destination: Path) -> None:
        paths.historical_lock.write_bytes(b"historical-lock-winner")
        real_move(source, destination)

    monkeypatch.setattr(fresh, "_move_dir_no_replace", race_historical_file_before_install)
    assert bootstrap_fresh_isolated_root(tmp_path) is False
    assert paths.historical_lock.is_file()
    assert paths.historical_lock.read_bytes() == b"historical-lock-winner"
    assert not list(tmp_path.glob(".fresh-bootstrap-stage.*"))
    assert preflight_watch_state(tmp_path) == "legacy"


def test_peer_racing_between_absence_checks_and_phase_read_converges_to_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_read_phase = fresh.read_transition_phase
    real_write_private = fresh.write_private
    caller_paused = threading.Event()
    peer_created_barrier = threading.Event()
    release_peer = threading.Event()
    injected = False

    def race_at_phase_read(root: Path | None = None, **kwargs: Any) -> Any:
        nonlocal injected
        if not injected and root == tmp_path.resolve():
            injected = True
            caller_paused.set()
            assert peer_created_barrier.wait(timeout=5.0)
        return real_read_phase(root, **kwargs)

    def pause_peer_before_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == paths.journal:
            peer_created_barrier.set()
            assert release_peer.wait(timeout=5.0)
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "read_transition_phase", race_at_phase_read)
    caller_results: list[bool] = []
    caller_errors: list[BaseException] = []

    def run_caller() -> None:
        try:
            caller_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            caller_errors.append(exc)

    caller = threading.Thread(target=run_caller, daemon=True)
    caller.start()
    assert caller_paused.wait(timeout=5.0)

    # Peer creates barrier + marker and pauses BEFORE journal, forcing caller's
    # read_transition_phase to observe the transient missing-journal state.
    monkeypatch.setattr(fresh, "read_transition_phase", real_read_phase)
    monkeypatch.setattr(fresh, "write_private", pause_peer_before_journal)
    peer_results: list[bool] = []
    peer_errors: list[BaseException] = []

    def run_peer() -> None:
        try:
            peer_results.append(bootstrap_fresh_isolated_root(tmp_path))
        except BaseException as exc:  # pragma: no cover
            peer_errors.append(exc)

    peer = threading.Thread(target=run_peer, daemon=True)
    peer.start()
    assert peer_created_barrier.wait(timeout=5.0)
    time.sleep(0.1)
    assert caller.is_alive()

    release_peer.set()
    peer.join(timeout=5.0)
    caller.join(timeout=5.0)
    assert not peer_errors and not caller_errors
    assert peer_results == [True]
    assert caller_results == [True]
    assert preflight_watch_state(tmp_path) == "active"


def test_reused_candidate_after_interrupted_sync_confirms_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_write_private = fresh.write_private
    real_confirm = fresh.confirm_private

    # Interrupt after watch-state/subscriptions.json exists, before journal publication.
    def fail_on_journal(path: Path, data: Any, **kwargs: Any) -> None:
        if path == paths.journal:
            raise OSError("simulated interruption after candidate write")
        real_write_private(path, data, **kwargs)

    monkeypatch.setattr(fresh, "write_private", fail_on_journal)
    with pytest.raises(OSError, match="simulated interruption"):
        bootstrap_fresh_isolated_root(tmp_path)
    monkeypatch.setattr(fresh, "write_private", real_write_private)

    confirmed: list[Path] = []

    def track_confirm(path: Path) -> None:
        confirmed.append(path)
        real_confirm(path)

    monkeypatch.setattr(fresh, "confirm_private", track_confirm)
    assert bootstrap_fresh_isolated_root(tmp_path) is True
    assert paths.isolated_subscriptions in confirmed
    assert preflight_watch_state(tmp_path) == "active"


def test_serve_restart_on_empty_root_bootstraps_active_isolated_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from agent_pull_requests import __main__ as cli

    empty_root = tmp_path / "brand-new"
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(empty_root))
    booted: list[str] = []
    monkeypatch.setattr(cli, "_watch_boot", lambda: booted.append("booted"))
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_k: {"pid": 4242})

    assert cli._cmd_serve_restart(argparse.Namespace(json=True)) == 0
    paths = watch_state_paths(empty_root)
    assert booted == ["booted"]
    assert paths.historical_lock.is_dir()
    assert read_transition_phase(empty_root) == "active"
    assert preflight_watch_state(empty_root) == "active"


def test_leftover_marker_cleanup_confirms_journal_durability_and_retains_marker_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_transition_fresh as fresh

    paths = watch_state_paths(tmp_path)
    real_unlink = fresh._unlink_marker
    real_confirm = fresh.confirm_private

    # Leave journal + fresh-bootstrap.json present as if interrupted before marker removal.
    monkeypatch.setattr(fresh, "_unlink_marker", lambda _paths: None)
    with pytest.raises(PermissionError, match="unexpected entries"):
        bootstrap_fresh_isolated_root(tmp_path)
    monkeypatch.setattr(fresh, "_unlink_marker", real_unlink)

    # If confirm_private(journal) fails, marker must remain intact for a later retry.
    def fail_confirm(path: Path) -> None:
        if path == paths.journal:
            raise OSError("simulated fsync failure on journal")
        real_confirm(path)

    monkeypatch.setattr(fresh, "confirm_private", fail_confirm)
    with pytest.raises(OSError, match="simulated fsync failure"):
        bootstrap_fresh_isolated_root(tmp_path)
    assert (paths.historical_lock / "fresh-bootstrap.json").is_file()

    # Once confirm_private succeeds, marker is removed cleanly after journal durability proof.
    confirmed: list[Path] = []

    def track_confirm(path: Path) -> None:
        confirmed.append(path)
        real_confirm(path)

    monkeypatch.setattr(fresh, "confirm_private", track_confirm)
    assert bootstrap_fresh_isolated_root(tmp_path) is False
    assert paths.journal in confirmed
    assert not (paths.historical_lock / "fresh-bootstrap.json").exists()
    assert preflight_watch_state(tmp_path) == "active"
