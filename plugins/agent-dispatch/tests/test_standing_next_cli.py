"""The next-task advisory admits no work and never guesses missing evidence."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from zdd import routing

from agent_dispatch import standing_next_cli as next_cli
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from tests.test_standing_admission import accept
from tests.test_standing_admission import admission as admission
from tests.test_standing_admission import materialization as materialization
from tests.test_standing_charter_exposure import CONTROL, app


def snapshot() -> dict[str, Any]:
    return {
        "version": 1, "parent_id": "original-parent", "repo": "example/tools",
        "standing_revision": 3, "assignment_generation": 2, "head_revision": 5,
        "label": "Review coordinator", "unavailable": None,
        "candidates": [{
            "id": "private-child", "generation": 0, "updated_at": 104.5, "event_id": 18,
            "label": "Review help examples",
        }],
    }


def choose() -> dict[str, Any]:
    return {"answers": [{
        "name": "dispatch_target", "kind": "choice",
        "probabilities": [
            {"value": "option-0", "probability": 0.95},
            {"value": "defer", "probability": 0.05},
        ],
    }]}


@pytest.mark.parametrize(
    "fault", ["missing-version", "bool-revision", "nan-time", "missing-event"],
)
def test_incomplete_revision_evidence_never_reaches_model(fault: str) -> None:
    evidence = snapshot()
    if fault == "missing-version":
        del evidence["version"]
    if fault == "bool-revision":
        evidence["head_revision"] = True
    if fault == "nan-time":
        evidence["candidates"][0]["updated_at"] = float("nan")
    if fault == "missing-event":
        del evidence["candidates"][0]["event_id"]

    def forbidden(_: object) -> object:
        pytest.fail("incomplete evidence must not spend an inference")

    result = next_cli.recommend_next(
        lambda: evidence, forbidden, task_id="original-parent",
        repo="example/tools", model=next_cli.MODELS[0],
    )
    assert result["status"] == "defer" and result["selected"] is None


@pytest.mark.parametrize("drift", [False, True])
def test_preview_only_sends_titles_and_rechecks_exact_queue_events(drift: bool) -> None:
    evidence = snapshot()
    fresh = snapshot()
    if drift:
        fresh["candidates"][0]["event_id"] += 1
    reads = iter([evidence, fresh])
    calls = 0

    def ask(body: dict[str, Any]) -> object:
        nonlocal calls
        calls += 1
        assert "private-child" not in str(body) and "original-parent" not in str(body)
        assert "example/tools" not in str(body)
        assert body["questions"][0]["options"][0]["description"] == "Review help examples"
        return choose()

    result = next_cli.recommend_next(
        lambda: next(reads), ask, task_id="original-parent",
        repo="example/tools", model=next_cli.MODELS[0],
    )
    assert calls == 1
    assert result["selected"] == (None if drift else "private-child")
    assert result["status"] == ("defer" if drift else "suggested")


@pytest.mark.parametrize("configured", [False, True])
def test_cli_uses_explicit_control_and_never_starts_or_tunnels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], configured: bool,
) -> None:
    methods: list[str] = []

    def get(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        assert request.url.host == "coordinator.example"
        assert request.headers["Authorization"] == CONTROL["Authorization"]
        return httpx.Response(200, json=snapshot())

    original = next_cli._read_json

    async def instrument(method: str, url: str, **kwargs: Any) -> object:
        return await original(method, url, transport=httpx.MockTransport(get), **kwargs)

    monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", "central")
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.setattr(next_cli, "shared_url", lambda: "http://coordinator.example")
    monkeypatch.setattr(
        next_cli, "shared_control_token", lambda: "control" if configured else None,
    )
    monkeypatch.setattr(next_cli, "_read_json", instrument)
    monkeypatch.setattr(next_cli, "_ask", lambda _: choose())

    assert next_cli.run_next(argparse.Namespace(
        task_id="original-parent", repo="example/tools", model=next_cli.MODELS[0],
    )) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == ("suggested" if configured else "defer")
    assert methods == (["GET", "GET"] if configured else [])


def test_streaming_fragments_are_cancelled_at_the_absolute_deadline() -> None:
    calls = 0
    closed = False

    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            while True:
                yield b" "
                await asyncio.sleep(0.001)

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    def get(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=Trickle())

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(next_cli._read_json(
            "GET", "https://coordinator.example", token=None,
            timeout_s=0.05, transport=httpx.MockTransport(get),
        ))
    assert calls == 1 and closed


def test_local_transport_reads_routes_without_probing_and_defers_malformed_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes: list[Path] = []

    def read_active(path: Path, *, verify_listener: bool) -> Any:
        assert not verify_listener
        routes.append(path)
        return SimpleNamespace(base_url="http://coordinator.example")

    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.setattr(routing, "read_active_endpoint", read_active)
    monkeypatch.setattr(next_cli, "routing_dir", lambda: tmp_path)
    monkeypatch.setattr(next_cli, "client_control_token", lambda: "control")
    monkeypatch.setattr(next_cli, "resolve_bridge_config_dir", lambda _: tmp_path)
    (tmp_path / "auth.yaml").write_text("[")
    assert next_cli._control_target(argparse.Namespace(local=True))[0].endswith(".example")
    result = next_cli.recommend_next(
        snapshot, next_cli._ask, task_id="original-parent",
        repo="example/tools", model=next_cli.MODELS[0],
    )
    assert result["reason"] == "decision_bridge_unavailable"
    assert routes == [tmp_path, tmp_path]


def test_explicit_tie_defers_despite_high_probability() -> None:
    response = choose()
    response["answers"][0]["tied"] = True
    result = next_cli.recommend_next(
        snapshot, lambda _: response, task_id="original-parent",
        repo="example/tools", model=next_cli.MODELS[0],
    )
    assert result["status"] == "defer" and result["selected"] is None


@pytest.mark.parametrize(("offered", "expected"), [
    (0.05, "defer"),
    (0.699, "defer"),
    (0.70, "suggested"),
])
def test_confidence_boundary_and_defer_do_not_take_an_unneeded_read(
    offered: float, expected: str,
) -> None:
    reads = 0
    response = choose()
    response["answers"][0]["probabilities"] = [
        {"value": "option-0", "probability": offered},
        {"value": "defer", "probability": 1.0 - offered},
    ]
    def read() -> object:
        nonlocal reads
        reads += 1
        return snapshot()

    result = next_cli.recommend_next(
        read, lambda _: response, task_id="original-parent",
        repo="example/tools", model=next_cli.MODELS[0],
    )
    assert result["status"] == expected
    assert (reads, result["selected"]) == (
        (2, "private-child") if expected == "suggested" else (1, None)
    )


def test_advisory_accepts_the_live_contract_of_the_isolated_coordinator(
    admission: SimpleNamespace,
) -> None:
    queue: TaskQueue = admission.queue
    charter: Task = accept(admission)  # type: ignore[no-untyped-call]
    assert charter.repo is not None
    repo = charter.repo
    child = queue.create("Review help examples", repo=repo, standing_parent_id=charter.id)
    assert isinstance(child, Task)
    with app(queue) as api:
        def read() -> object:
            response = api.get(
                f"/standing-charters/{charter.id}/next-candidates",
                headers=CONTROL, params={"repo": repo},
            )
            response.raise_for_status()
            return response.json()

        result = next_cli.recommend_next(
            read, lambda _: choose(), task_id=charter.id, repo=repo, model=next_cli.MODELS[0],
        )
    assert result["status"] == "suggested" and result["selected"] == child.id
    assert queue.get(charter.id) == charter and queue.get(child.id) == child
