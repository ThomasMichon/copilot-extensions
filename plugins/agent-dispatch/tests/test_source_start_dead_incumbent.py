from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("state", ["dead", "reused"])
@pytest.mark.parametrize("held", [None, "previous", "breadcrumb", "changed-identity"])
def test_stale_incumbent_of_another_version_uses_only_guarded_route_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, held: str | None,
) -> None:
    from agent_dispatch import client, source_start
    from agent_dispatch.config import Config
    from zdd import breadcrumb, cutover, diagnostics, routing

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    if held == "previous":
        routing.publish_active(
            tmp_path, bind="127.0.0.1", port=43120, pid=os.getpid(), version="0.0.1-previous",
        )
    endpoint = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=43121, pid=os.getpid(), version="0.0.2-other",
        process_start_time=diagnostics.process_start_time(os.getpid()),
        demote_existing=held == "previous",
    )
    if held == "breadcrumb":
        breadcrumb.breadcrumb_path(tmp_path).write_text("unreadable", encoding="utf-8")
    observations = iter((state, "matching") if held == "changed-identity" else (state, state, state))
    monkeypatch.setattr(source_start, "_route_owner_state", lambda _: next(observations))

    class Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pytest.fail("a stale incumbent must not be probed")

    monkeypatch.setattr(client, "DispatchClient", Client)

    class Orchestrator:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            assert held is None and kwargs["expected_old"] is None

        def run(self, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(to_dict=lambda: {"ok": True})

    monkeypatch.setattr(cutover, "CutoverOrchestrator", Orchestrator)
    before = routing.read_table(tmp_path)

    def run() -> dict[str, object]:
        return source_start.run_coordinator(
            Config(db_path=str(tmp_path / "tasks.db")), tmp_path,
            token=None, spawn_passive=lambda _: pytest.fail("unexpected direct launch"),
            pick_free_port=lambda: 43122,
        )

    if held:
        reason = "ownership changed" if held == "changed-identity" else "owner-led recovery"
        with pytest.raises(RuntimeError, match=reason):
            run()
        assert routing.read_table(tmp_path) == before
        return

    assert run()["ok"]
    table = routing.read_table(tmp_path)
    assert table is not None and table.get("active") is None
    assert table["previous"] == endpoint.to_dict()


@pytest.mark.parametrize("retry", [False, True])
def test_real_startup_does_not_readopt_a_withdrawn_reused_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    from agent_dispatch import client, source_start
    from agent_dispatch.config import Config
    from zdd import routing

    endpoint = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=43121, pid=os.getpid(), version="0.0.2-other",
    )
    if retry:
        import time

        routing.withdraw_active_guarded(
            tmp_path, expected_active=endpoint, refuse_current=lambda _: None,
            lock_deadline=time.monotonic() + 1.0,
        )
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(source_start, "_route_owner_state", lambda _: "reused")
    monkeypatch.setattr(routing, "_pid_alive", lambda _: True)
    monkeypatch.setattr(routing, "_listening", lambda _host, port: port == endpoint.port)
    monkeypatch.setattr(client, "DispatchClient", lambda *a, **k: pytest.fail("unexpected probe"))

    def candidate_port() -> int:
        raise RuntimeError("reached candidate selection without opening a socket")

    with pytest.raises(RuntimeError, match="reached candidate selection"):
        source_start.run_coordinator(
            Config(db_path=str(tmp_path / "tasks.db")), tmp_path, token=None,
            spawn_passive=lambda _: pytest.fail("unexpected launch"), pick_free_port=candidate_port,
        )
    table = routing.read_table(tmp_path)
    assert table is not None and table.get("active") is None
    assert table["previous"] == endpoint.to_dict()
