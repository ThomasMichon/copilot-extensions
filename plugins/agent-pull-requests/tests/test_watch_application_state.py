from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_pull_requests import watch_application, watch_storage


@pytest.fixture
def application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "apps" / "agent-pull-requests"
    prefix = root / "versions" / "1.0" / ".venv"
    module = prefix / "site-packages" / "agent_pull_requests" / "watch_application.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(watch_application, "sys", SimpleNamespace(prefix=str(prefix)))
    monkeypatch.setattr(watch_application, "__file__", str(module))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_HOME", raising=False)
    return root


def test_ordinary_cli_and_callback_share_state(application: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert watch_storage.state_dir() == application / "state"
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(application))
    assert watch_storage.state_dir() == application / "state"
    assert not (application / "state").exists()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(application.parent))
    with pytest.raises(PermissionError, match="root differs"):
        watch_storage.state_dir()


def test_prior_acknowledgements_are_not_migrated_or_ignored(application: Path) -> None:
    prior = watch_storage.watch_state_paths(application).legacy_subscriptions
    prior.write_bytes(b'["acknowledged"]')
    with pytest.raises(PermissionError, match="unresolved ownership"):
        watch_storage.state_dir()
    assert prior.read_bytes() == b'["acknowledged"]'
    assert not (application / "state").exists()


def test_invalid_state_does_not_fall_back(application: Path) -> None:
    (application / "state").write_bytes(b"not a directory")
    with pytest.raises(PermissionError, match="ordinary app-owned directory"):
        watch_storage.state_dir()


def test_source_start_probes_cold_lease_without_launch(
    application: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from single_instance_lease import AlreadyRunningError, SingleInstance
    from agent_pull_requests import __main__ as cli, watch_entry
    from agent_pull_requests.watch_invocation import StandaloneInvocation

    slot = application / "versions" / "1.0"
    target = watch_application.StandaloneWatchTarget(application, slot, slot / "python", "a" * 40, "fixture")
    invocation = StandaloneInvocation(watch_application.StandaloneInstallation(application), target)
    monkeypatch.setattr(StandaloneInvocation, "capture", lambda: invocation)
    monkeypatch.setattr(type(target), "capture", classmethod(lambda cls, *, deadline: target))
    monkeypatch.setattr(type(target), "retained", classmethod(lambda cls, value, *, deadline: target))
    monkeypatch.setattr(watch_entry, "spawn_daemon", lambda *a, **k: pytest.fail("cold callback spawned"))
    assert cli.main(["__source-start"]) == 0
    state = application / "state"
    assert not (state / "watch-owner-transaction.json").exists()
    lease = SingleInstance(state, service="agent-pull-requests-watch")
    lease.acquire()
    try:
        with pytest.raises(AlreadyRunningError):
            cli.main(["__source-start"])
    finally:
        lease.release()


@pytest.mark.parametrize("change", [
    {"kind": "marketplace-cell"}, {"applicationRoot": "relative"},
    {"component": "other-app"}, {"generation": None}, {"unexpected": True},
])
def test_foreign_journal_evidence_is_refused_before_slot_read(
    application: Path, change: dict[str, object],
) -> None:
    record = {
        "kind": "standalone-application", "component": "agent-pull-requests",
        "applicationRoot": str(application), "generation": "1.0",
        "sourceCommit": "a" * 40, "profileLockId": "sha256:" + "b" * 64,
        **change,
    }
    with pytest.raises(PermissionError, match="does not name this standalone installation"):
        watch_application.StandaloneWatchTarget.retained(record, deadline=0)
