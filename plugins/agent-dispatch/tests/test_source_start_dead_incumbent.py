from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.mark.parametrize("state", ["dead", "reused"])
def test_dead_incumbent_of_another_version_is_refused_without_probing_or_withdrawing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    from agent_dispatch import client, source_start
    from agent_dispatch.config import Config
    from zdd import diagnostics, routing

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    endpoint = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=43121, pid=os.getpid(), version="0.0.2-other",
        process_start_time=diagnostics.process_start_time(os.getpid()),
    )
    monkeypatch.setattr(source_start, "_route_owner_state", lambda _: state, raising=False)

    class Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("a dead incumbent must not be probed")

    monkeypatch.setattr(client, "DispatchClient", Client)

    def no_launch(_port: int) -> object:
        raise AssertionError("unexpected direct launch")

    with pytest.raises(RuntimeError, match="dead coordinator"):
        source_start.run_coordinator(
            Config(db_path=str(tmp_path / "tasks.db")), tmp_path,
            token=None, spawn_passive=no_launch, pick_free_port=lambda: 43122,
        )
    table = routing.read_table(tmp_path)
    assert table is not None
    assert table["active"] == endpoint.to_dict()
