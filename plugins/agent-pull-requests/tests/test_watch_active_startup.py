"""Ordinary standalone and governed startup integration for committed active isolated roots."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest
from single_instance_lease import AlreadyRunningError, SingleInstance
from work_coalescing_singleton.client import request as tcp_request

from agent_pull_requests import (
    __main__ as cli,
)
from agent_pull_requests import (
    _installation_context as guest_env,
)
from agent_pull_requests import (
    watch_custody,
    watch_entry,
    watch_private,
    watch_transition_active,
    watch_transition_import,
    watch_windows_sealing,
)
from agent_pull_requests.watch_contract import MERGED, PRSnapshot
from agent_pull_requests.watch_control import WatchControlOwner
from agent_pull_requests.watch_daemon import endpoint_from_rendezvous, read_lock_data
from agent_pull_requests.watch_installation import WatchInstallation
from agent_pull_requests.watch_invocation import WatchInvocation
from agent_pull_requests.watch_notification import (
    LEGACY_CALLBACK_CWD,
    SUBSCRIBER_CWD,
)
from agent_pull_requests.watch_private import write_private
from agent_pull_requests.watch_storage import (
    WATCH_MAP_ENGINE_GENERATION,
    watch_state_paths,
)
from agent_pull_requests.watch_transition_active import (
    active_lease_probe,
    preflight_watch_state,
    serve_active_isolated,
)
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = pytest.mark.contract("agent_pull_requests.watch.active_startup")
Document = dict[str, Any]


def _patch_windows_primitives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch_transition_import, "_require_windows_import", lambda: None)
    monkeypatch.setattr(watch_transition_active, "_require_windows_active", lambda: None)
    monkeypatch.setattr(watch_transition_import, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_transition_active, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_windows_sealing, "_windows_private", lambda *_a, **_k: None)
    monkeypatch.setattr(watch_private, "_windows_private", lambda *_a, **_k: None)


def _commit_active_legacy_root(root: Path, monkeypatch: pytest.MonkeyPatch) -> Document:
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
        root=root, authorize=lambda _: None, fetch=lambda *_: PRSnapshot(pr_state="open"),
    )
    try:
        return importer.import_sealed_state_transition(timeout=3)
    finally:
        importer.close(timeout=3)


def _commit_active_governed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> WatchInstallation:
    from test_watch_installation import _installation
    from test_watch_runtime import _advance_installation

    monkeypatch.setattr(guest_env, "_is_wsl_guest", lambda: False)
    original = _installation(tmp_path)
    original.state_root.mkdir(parents=True)
    paths = watch_state_paths(original.state_root)
    paths.legacy_subscriptions.write_bytes(b"[]\n")
    paths.historical_lock.mkdir(mode=0o700)
    paths.retained_lock.write_bytes(b"original-lease")
    os.link(paths.retained_lock, paths.preparation_pin)
    orig_stat = paths.retained_lock.lstat()
    bar_stat = paths.historical_lock.lstat()
    orig_binding: Document = {
        "kind": "installation",
        "stateRoot": str(original.state_root),
        "installation": original.evidence(),
    }
    v1_sealed: Document = {
        "schema": "agent-pull-requests.watch-state-transition",
        "version": 1,
        "phase": "sealed-legacy",
        "binding": orig_binding,
        "lease": {"device": orig_stat.st_dev, "inode": orig_stat.st_ino},
        "seal": {
            "backend": "windows-move-no-replace",
            "barrier": {"device": bar_stat.st_dev, "inode": bar_stat.st_ino},
            "boot": None,
        },
    }
    write_private(paths.journal, v1_sealed, create_parent=False)
    _patch_windows_primitives(monkeypatch)

    advance = cast(Callable[[WatchInstallation, Path], WatchInstallation], _advance_installation)
    gen2 = advance(original, tmp_path)
    importer = WatchWriter(
        root=gen2.state_root, authorize=lambda _: None,
        fetch=lambda *_: PRSnapshot(pr_state="open"),
    )
    try:
        with gen2.transaction(timeout=3, environment={}) as guard:
            committed = importer.import_sealed_state_transition(
                timeout=10, installation=gen2, guard=guard,
            )
        assert committed["phase"] == "active"
    finally:
        importer.close(timeout=3)
    return gen2


def _wait_until(predicate: Callable[[], object], *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for active startup condition")


def test_preflight_watch_state_distinguishes_legacy_active_and_refused_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = tmp_path / "legacy"
    empty.mkdir()
    assert preflight_watch_state(empty) == "legacy"

    for phase in ("prepared", "sealed-legacy", "import-ready"):
        bad_dir = tmp_path / f"phase-{phase}"
        bad_dir.mkdir()
        (bad_dir / "watch-state-transition.json").write_text(
            json.dumps({
                "schema": "agent-pull-requests.watch-state-transition",
                "version": 1, "phase": phase,
            }),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=f"guarded recovery \\({phase}\\)"):
            preflight_watch_state(bad_dir)

    # Unqualified v1 active marker still refuses with zero writes.
    unqualified = tmp_path / "v1-active"
    unqualified.mkdir()
    marker = unqualified / "watch-state-transition.json"
    marker.write_text(
        json.dumps({
            "schema": "agent-pull-requests.watch-state-transition",
            "version": 1, "phase": "active",
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="watch state transition requires guarded recovery"):
        preflight_watch_state(unqualified)
    assert list(unqualified.iterdir()) == [marker]

    # Committed v2 active root passes preflight when platform is qualified.
    active_dir = tmp_path / "v2-active"
    active_dir.mkdir()
    _commit_active_legacy_root(active_dir, monkeypatch)
    assert preflight_watch_state(active_dir) == "active"


def test_standalone_serve_active_isolated_serves_subscriber_cwd_and_respects_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = tmp_path / "state"
    caller_dir = tmp_path / "caller-cwd"
    state_root.mkdir()
    caller_dir.mkdir()
    _commit_active_legacy_root(state_root, monkeypatch)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))

    errors: list[BaseException] = []
    exit_codes: list[int] = []

    def run_server() -> None:
        try:
            exit_codes.append(serve_active_isolated(
                state_root,
                fetch=lambda *_: PRSnapshot(pr_state="open"),
                native_fetch=None,
                poll_interval=0.05,
                drain_timeout=3.0,
            ))
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    endpoint: tuple[str, int, str] | None = None
    try:
        _wait_until(lambda: endpoint_from_rendezvous(read_lock_data()) is not None)
        endpoint = endpoint_from_rendezvous(read_lock_data())
        assert endpoint is not None
        host, port, token = endpoint

        health = tcp_request(
            host, port, token, kind="health", key="h1", payload={}, request_deadline_s=5.0,
        )
        assert SUBSCRIBER_CWD in health["capabilities"]

        # Contending serve_active_isolated sees writer.lock held and exits 0 cleanly.
        assert serve_active_isolated(
            state_root,
            fetch=lambda *_: PRSnapshot(pr_state="open"),
            native_fetch=None,
            poll_interval=0.05,
            drain_timeout=3.0,
        ) == 0
        assert "already running" in capsys.readouterr().out

        # Register caller-context subscription via live TCP control plane.
        reg = tcp_request(host, port, token, kind="register", key="r1", payload={
            "repo": "owner/repo",
            "number": 7,
            "subscriber_id": "cli-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(caller_dir)},
        }, request_deadline_s=5.0)
        assert reg == {
            "registered": True,
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "callback_context_protocol": SUBSCRIBER_CWD,
            "callback_cwd": str(caller_dir),
        }

        # Older gen-1 restart is refused; gen-2 restart shuts down cleanly.
        refused = tcp_request(
            host, port, token, kind="shutdown", key="s1",
            payload={"restart_engine_generation": 1}, request_deadline_s=5.0,
        )
        assert "error" in refused
        stopped = tcp_request(
            host, port, token, kind="shutdown", key="s2",
            payload={"restart_engine_generation": WATCH_MAP_ENGINE_GENERATION},
            request_deadline_s=5.0,
        )
        assert stopped == {"shutting_down": True}
        endpoint = None
    finally:
        if thread.is_alive() and endpoint is not None:
            tcp_request(
                *endpoint, kind="shutdown", key="s-cleanup", payload={}, request_deadline_s=5.0,
            )
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert exit_codes == [0]
    isolated = json.loads(watch_state_paths(state_root).isolated_subscriptions.read_bytes())
    assert isolated["activeStateVersion"] == 2
    assert isolated["engineGeneration"] == WATCH_MAP_ENGINE_GENERATION


def test_standalone_restart_on_active_root_probes_writer_lock_and_sends_gen2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    _commit_active_legacy_root(state_root, monkeypatch)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))

    # Cold restart (unheld writer.lock from import, and absent writer.lock) skips shutdown.
    booted: list[bool] = []
    monkeypatch.setattr(cli, "_watch_boot", lambda: booted.append(True))
    monkeypatch.setattr(
        cli, "_watch_request",
        lambda kind, payload, **_kw: (
            {"pid": os.getpid(), "capabilities": [SUBSCRIBER_CWD]}
            if kind == "health"
            else pytest.fail(f"cold active restart must not send {kind}")
        ),
    )
    assert active_lease_probe(state_root) is not None
    assert cli._cmd_serve_restart(argparse.Namespace(json=True)) == 0
    assert booted == [True]
    assert json.loads(capsys.readouterr().out) == {"restarted": True, "was_running": False}

    watch_state_paths(state_root).writer_lock.unlink()
    booted.clear()
    assert active_lease_probe(state_root) is None
    assert cli._cmd_serve_restart(argparse.Namespace(json=True)) == 0
    assert booted == [True]
    assert json.loads(capsys.readouterr().out) == {"restarted": True, "was_running": False}

    # Warm restart: writer.lock is held, shutdown gets WATCH_MAP_ENGINE_GENERATION and releases it.
    paths = watch_state_paths(state_root)
    holder = SingleInstance(paths.historical_lock, service="writer")
    holder.acquire()
    seen_shutdowns: list[Document] = []
    booted.clear()

    def request(kind: str, payload: Document, **_kw: Any) -> Document:
        if kind == "shutdown":
            seen_shutdowns.append(payload)
            holder.release()
            return {"shutting_down": True}
        assert kind == "health"
        return {"pid": os.getpid(), "capabilities": [SUBSCRIBER_CWD]}

    monkeypatch.setattr(cli, "_watch_request", request)
    try:
        assert cli._cmd_serve_restart(argparse.Namespace(json=True)) == 0
    finally:
        holder.release()
    assert seen_shutdowns == [
        {"repo": "", "number": 0, "restart_engine_generation": WATCH_MAP_ENGINE_GENERATION},
    ]
    assert booted == [True]
    assert json.loads(capsys.readouterr().out) == {"restarted": True, "was_running": True}


def test_governed_active_root_preflight_adopt_under_control_and_rollback_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen2 = _commit_active_governed_root(tmp_path, monkeypatch)
    caller_dir = tmp_path / "gov-caller"
    caller_dir.mkdir()

    # Read-only preflight before transaction lock and full preflight under guard both pass.
    assert preflight_watch_state(gen2.state_root, installation=gen2) == "active"
    with gen2.transaction(timeout=3, environment={}) as guard:
        assert preflight_watch_state(gen2.state_root, installation=gen2, guard=guard) == "active"

    # Unqualified governed active root (mismatched installation scope) refuses before transaction.
    bad_installation = SimpleNamespace(
        state_root=gen2.state_root,
        validate_transition_origin_preflight=lambda *_a, **_kw: (_ for _ in ()).throw(
            PermissionError("foreign installation"),
        ),
        transaction=lambda *_a, **_kw: pytest.fail("must refuse before acquiring transaction"),
    )
    bad_invocation: Any = SimpleNamespace(
        require_current=lambda: None, fresh_installation=lambda: bad_installation,
    )
    with pytest.raises(ValueError, match="watch state transition requires guarded recovery"):
        watch_entry.ensure(bad_invocation)

    # Child writer adopts under verified controller authority, activates, drains, and resumes.
    auth_calls: list[str] = []

    def authorize_op(op: str) -> None:
        auth_calls.append(op)

    writer = WatchWriter(
        root=gen2.state_root,
        authorize=authorize_op,
        fetch=lambda *_: PRSnapshot(pr_state="open"),
        poll_interval=0.05,
    )
    try:
        def deny_verify() -> NoReturn:
            raise PermissionError("controller lock not held")

        with pytest.raises(PermissionError, match="controller lock not held"):
            writer.adopt_active_under_control(
                timeout=3, installation=gen2, verify_authority=deny_verify,
            )
        assert not writer.writer_held

        verified: list[str] = []

        def record_adopt() -> None:
            verified.append("adopt")

        journal = writer.adopt_active_under_control(
            timeout=3, installation=gen2, verify_authority=record_adopt,
        )
        assert journal["phase"] == "active"
        assert verified
        assert writer.writer_held and writer.read_ready and not writer.daemon.effects_enabled
        assert SUBSCRIBER_CWD in writer.compute("health", {})["capabilities"]

        writer.activate(timeout=3)
        reg = writer.compute("register", {
            "repo": "owner/repo",
            "number": 12,
            "subscriber_id": "gov-cwd",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(caller_dir)},
        })
        assert reg["registered"] is True
        assert reg["callback_cwd"] == str(caller_dir)

        # Governed drain + resume with verified rollback authority re-adopts active authority.
        writer.drain_and_release(timeout=3)
        assert not writer.writer_held
        resume_verified: list[str] = []

        def record_resume() -> None:
            resume_verified.append("resume")

        writer.resume(
            timeout=3, installation=gen2, verify_authority=record_resume,
        )
        assert resume_verified
        assert writer.writer_held and writer.read_ready and writer.daemon.effects_enabled
        assert SUBSCRIBER_CWD in writer.compute("health", {})["capabilities"]
    finally:
        writer.close(timeout=3)


def test_cold_governed_ensure_and_require_absent_on_active_isolated_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_watch_journal import _manifest
    from test_watch_runtime import _complete
    from zdd.cutover import CutoverResult

    gen2 = _commit_active_governed_root(tmp_path, monkeypatch)
    paths = watch_state_paths(gen2.state_root)

    # require_absent passes on unheld writer.lock and absent writer.lock, refuses held writer.lock.
    watch_custody.require_absent(gen2)
    holder = SingleInstance(paths.historical_lock, service="writer")
    holder.acquire()
    try:
        with pytest.raises(AlreadyRunningError):
            watch_custody.require_absent(gen2)
    finally:
        holder.release()
    paths.writer_lock.unlink()
    watch_custody.require_absent(gen2)

    # Cold ensure() traverses preflight -> incumbent() -> require_absent() -> WatchJournal.begin().
    from agent_pull_requests import watch_invocation

    runtime = cast(Any, _complete)(gen2, version="2.0.0")
    (gen2.plugin_root / "deploy-manifest.json").write_bytes(cast(Any, _manifest)(runtime))
    monkeypatch.setattr(watch_invocation, "capture_running", lambda *_a, **_kw: runtime)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(gen2.receipt))
    monkeypatch.setenv("AGENT_RT_ROOT", str(gen2.plugin_root))
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", str(gen2.payload_root))
    invocation = WatchInvocation(gen2, runtime, str(gen2.receipt))

    seen_journals: list[str] = []

    def fake_run_target(
        journal: Any, actual: WatchInvocation, *, poll_interval: float, timeout: float,
    ) -> CutoverResult:
        assert actual is invocation
        seen_journals.append(journal._document["phase"])
        journal._document["phase"] = "complete"
        return CutoverResult(ok=True)

    monkeypatch.setattr(watch_entry, "run_target", fake_run_target)
    assert watch_entry.ensure(invocation) is False
    assert seen_journals == ["prepared"]


def test_watch_control_owner_catches_facade_installation_context_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_watch_runtime import _complete

    from agent_pull_requests import watch_invocation

    gen2 = _commit_active_governed_root(tmp_path, monkeypatch)
    runtime = cast(Any, _complete)(gen2, version="2.0.0")
    monkeypatch.setattr(watch_invocation, "capture_running", lambda *_a, **_kw: runtime)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(gen2.receipt))
    monkeypatch.setenv("AGENT_RT_ROOT", str(gen2.plugin_root))
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", str(gen2.payload_root))
    invocation = WatchInvocation(gen2, runtime, str(gen2.receipt))
    from uuid import uuid4

    owner = WatchControlOwner(
        invocation, fetch=lambda *_: PRSnapshot(pr_state="open"), instance_id=str(uuid4()),
    )
    facade_error: type[BaseException] = cast(
        type[BaseException], cast(Any, guest_env).InstallationContextError,
    )

    def raise_facade_error(_self: WatchInvocation) -> NoReturn:
        raise facade_error("invalid receipt")

    monkeypatch.setattr(WatchInvocation, "fresh_installation", raise_facade_error)
    try:
        reply = owner.compute("health", {})
        assert reply == {"error": "watch-owner-control-refused", "retryable": False}
    finally:
        owner.writer.close(timeout=3)


def test_preflight_retries_concurrent_isolated_publication_while_adoption_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    _commit_active_legacy_root(state_root, monkeypatch)
    paths = watch_state_paths(state_root)

    from agent_pull_requests.watch_storage import _regular_bytes as real_regular_bytes

    real_preflight_read = watch_transition_active._read_preflight_isolated_bytes
    preflight_calls = 0

    def racing_preflight_read(path: Path) -> bytes | None:
        nonlocal preflight_calls
        preflight_calls += 1
        if preflight_calls <= 2:
            raise PermissionError("watch journal metadata changed during its bounded read")
        return real_preflight_read(path)

    monkeypatch.setattr(
        watch_transition_active, "_read_preflight_isolated_bytes", racing_preflight_read,
    )
    assert preflight_watch_state(state_root) == "active"
    assert preflight_calls == 3

    # Contending startup uses the retrying delete-sharing reader before hitting writer.lock.
    preflight_calls = 0
    holder = SingleInstance(paths.historical_lock, service="writer")
    holder.acquire()
    contender = WatchWriter(
        root=state_root, authorize=lambda _: None, fetch=lambda *_: PRSnapshot(pr_state="open"),
    )
    try:
        with pytest.raises(AlreadyRunningError):
            contender.adopt_active_state_transition(timeout=3)
        assert preflight_calls == 3
        assert not contender.writer_held
    finally:
        contender.close(timeout=3)
        holder.release()

    # Post-acquisition validation under held writer.lock refuses strictly without retry.
    monkeypatch.setattr(
        watch_transition_active,
        "_read_preflight_isolated_bytes",
        lambda target: real_regular_bytes(target, max_bytes=None),
    )
    strict_calls = 0
    observed_writer_held: list[bool] = []
    writer = WatchWriter(
        root=state_root, authorize=lambda _: None, fetch=lambda *_: PRSnapshot(pr_state="open"),
    )

    def strict_read(path: Path, *, max_bytes: int | None = 1_048_576) -> bytes | None:
        nonlocal strict_calls
        if path == paths.isolated_subscriptions:
            strict_calls += 1
            observed_writer_held.append(writer.writer_held)
            raise PermissionError("watch journal metadata changed during its bounded read")
        return real_regular_bytes(path, max_bytes=max_bytes)

    monkeypatch.setattr(watch_transition_active, "_regular_bytes", strict_read)
    try:
        with pytest.raises(PermissionError, match="changed during its bounded read"):
            writer.adopt_active_state_transition(timeout=3)
        assert strict_calls == 1
        assert observed_writer_held == [True]
        assert not writer.read_ready
    finally:
        writer.close(timeout=3)


def test_windows_delete_sharing_preflight_reader_does_not_block_overlapping_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight uses delete-sharing open_reader so overlapping publication succeeds."""
    state_root = tmp_path / "state"
    state_root.mkdir()
    _commit_active_legacy_root(state_root, monkeypatch)
    paths = watch_state_paths(state_root)
    from zdd.routing_persistence import open_reader as real_open_reader

    publish_succeeded = threading.Event()
    reader_opened = 0

    def overlapping_open_reader(target: Path) -> Any:
        nonlocal reader_opened
        reader_opened += 1
        handle = real_open_reader(target)
        if reader_opened == 1:
            # While the delete-sharing reader handle is open, atomically replace the file.
            doc = json.loads(paths.isolated_subscriptions.read_bytes())
            write_private(paths.isolated_subscriptions, doc, create_parent=False)
            publish_succeeded.set()
        return handle

    monkeypatch.setattr(watch_transition_active, "open_reader", overlapping_open_reader)
    monkeypatch.setattr(
        watch_transition_active,
        "_read_preflight_isolated_bytes",
        watch_transition_active._windows_delete_sharing_bytes,
    )
    assert preflight_watch_state(state_root) == "active"
    assert publish_succeeded.is_set()
    assert reader_opened == 2


def test_watch_control_owner_active_root_adopt_rollback_resume_and_unheld_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise WatchControlOwner._control + real authorize_control on an active root."""
    from uuid import uuid4

    from test_watch_journal import _manifest, _route, _select
    from test_watch_runtime import _complete

    from agent_pull_requests import watch_invocation
    from agent_pull_requests.watch_journal import WatchJournal
    from agent_pull_requests.watch_runtime import WatchInstance

    gen2 = _commit_active_governed_root(tmp_path, monkeypatch)
    caller_dir = tmp_path / "ctrl-caller"
    caller_dir.mkdir()
    runtime = cast(Any, _complete)(gen2, version="2.0.0")
    manifest = cast(Any, _manifest)(runtime)
    (gen2.plugin_root / "deploy-manifest.json").write_bytes(manifest)
    monkeypatch.setattr(watch_invocation, "capture_running", lambda *_a, **_kw: runtime)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(gen2.receipt))
    monkeypatch.setenv("AGENT_RT_ROOT", str(gen2.plugin_root))
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", str(gen2.payload_root))
    invocation = WatchInvocation(gen2, runtime, str(gen2.receipt))

    owner = WatchControlOwner(
        invocation, fetch=lambda *_: PRSnapshot(pr_state="open"),
        poll_interval=0.05, instance_id=str(uuid4()),
    )

    def send_control(
        target: WatchControlOwner, journal: WatchJournal, operation: str,
    ) -> Document:
        return target.compute("owner-control", {
            "operation": operation,
            "instance": target.instance.evidence(),
            "transactionId": journal.transaction_id,
            "authorization": journal.authorization,
            "nonce": str(uuid4()),
            "timeout": 5.0,
        })

    try:
        # 1. Refusal without live CutoverLock authority, then authorized adopt + activate.
        owner_route = cast(Any, _route)(owner.instance)
        with gen2.transaction(timeout=5, environment={}) as guard:
            journal = WatchJournal.begin(
                gen2, guard, target=runtime, target_manifest=manifest,
                predecessor=None, environment={},
            )
            journal.bind_successor(owner.instance, route=owner_route)
            journal.advance("draining")
            journal.advance("released")

        # Transaction lock is released; authorize_control must refuse adopt before writer.lock.
        refused = send_control(owner, journal, "adopt")
        assert refused == {"error": "watch-owner-control-refused", "retryable": False}
        assert not owner.writer.writer_held
        assert not owner.writer.read_ready

        with gen2.transaction(timeout=5, environment={}) as guard:
            recovered = WatchJournal.recover(gen2, guard, environment={})
            adopted = send_control(owner, recovered, "adopt")
            assert adopted["accepted"] is True
            assert adopted["writerHeld"] is True
            assert adopted["readReady"] is True
            assert adopted["effectsEnabled"] is False
            assert SUBSCRIBER_CWD in adopted["capabilities"]

            recovered.advance("read-ready")
            recovered.advance("publishing")
            cast(Any, _select)(gen2, runtime, route=owner_route)
            recovered.commit(read_health=owner.health)
            activated = send_control(owner, recovered, "activate")
            assert activated["accepted"] is True
            assert activated["effectsEnabled"] is True
            recovered.finish(read_health=owner.health)
            recovered.archive()

        # Verify live isolated v2 registration through WatchControlOwner.compute.
        reg = owner.compute("register", {
            "repo": "owner/repo",
            "number": 55,
            "subscriber_id": "ctrl-sub",
            "until": [MERGED],
            "notification_protocol": LEGACY_CALLBACK_CWD,
            "notify": {"argv": [sys.executable, "hook.py"], "cwd": str(caller_dir)},
        })
        assert reg["registered"] is True
        assert reg["callback_cwd"] == str(caller_dir)

        # 2. Authorized drain + rollback resume through WatchControlOwner._control.
        import subprocess

        from zdd import diagnostics, process_exit

        short_child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.05)"],
        )
        try:
            child_start = diagnostics.process_start_time(short_child.pid)
            assert child_start is not None
            child_ref = process_exit.open_process(short_child.pid, child_start)
            successor = WatchInstance(runtime, short_child.pid, child_start, str(uuid4()))
            with gen2.transaction(timeout=5, environment={}) as guard:
                journal2 = WatchJournal.begin(
                    gen2, guard, target=runtime, target_manifest=manifest,
                    predecessor=owner.instance, environment={},
                )
                journal2.bind_successor(successor, route=cast(Any, _route)(successor))
                journal2.advance("draining")
                drained = send_control(owner, journal2, "drain")
                assert drained["accepted"] is True
                assert drained["writerHeld"] is False
                assert drained["effectsEnabled"] is False
                journal2.advance("released")
                journal2.rollback()
                short_child.wait(timeout=5)
                journal2.record_exit("successor", child_ref, timeout=5.0)

                resumed = send_control(owner, journal2, "resume")
                assert resumed["accepted"] is True
                assert resumed["writerHeld"] is True
                assert resumed["readReady"] is True
                assert resumed["effectsEnabled"] is True
                assert SUBSCRIBER_CWD in resumed["capabilities"]
                journal2.finish(read_health=owner.health)
                journal2.archive()
        finally:
            short_child.wait(timeout=5)
    finally:
        owner.writer.close(timeout=3)
