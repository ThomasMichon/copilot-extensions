"""Light tests for the agent-dispatch CLI argument layer."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import (
    coordinator_cli,
    create_cli,
    shared_cli,
    supervisor_status_io,
    task_lifecycle_cli,
    task_query_cli,
)
from agent_dispatch.__main__ import (
    _parse_affinity,
    _resolve_client_target,
    build_parser,
    main,
)
from agent_dispatch.coordinator_cli import _resolve_bind_host_resilient

# `printf` is not available as a standalone executable on Windows; skip the
# one test below that shells out to it (no-shell subprocess, shlex-split) on
# platforms where it's absent.
_needs_printf = pytest.mark.skipif(
    shutil.which("printf") is None,
    reason="`printf` is not available as a standalone command on this platform",
)


@pytest.fixture(autouse=True)
def _isolate_cli_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point endpoint + routing discovery at empty tmp dirs so target resolution is
    deterministic and never reads a live coordinator's rendezvous / routing table."""
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path / "routing"))
    monkeypatch.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_FAILOVER_MACHINE", raising=False)


# -- SSH-transport failover routing (_should_ssh_failover + _client) ---------


def test_should_ssh_failover_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.delenv("AGENT_DISPATCH_FAILOVER_MACHINE", raising=False)
    assert m._should_ssh_failover(_args(["list"])) is None


def test_should_ssh_failover_none_on_explicit_url_or_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "peer-host")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.is_peer_machine", lambda _m: True)
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: False)
    assert m._should_ssh_failover(_args(["--url", "http://x:9847", "list"])) is None
    assert m._should_ssh_failover(_args(["--shared", "list"])) is None


def test_should_ssh_failover_none_when_local_live(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "peer-host")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.is_peer_machine", lambda _m: True)
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: True)
    assert m._should_ssh_failover(_args(["list"])) is None


def test_should_ssh_failover_none_when_not_a_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "myself")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.is_peer_machine", lambda _m: False)
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: False)
    assert m._should_ssh_failover(_args(["list"])) is None


def test_should_ssh_failover_returns_peer_when_local_down(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "peer-host")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.is_peer_machine", lambda _m: True)
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: False)
    assert m._should_ssh_failover(_args(["list"])) == "peer-host"


def test_client_opens_and_owns_ssh_tunnel_on_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setattr(m, "_should_ssh_failover", lambda _args: "peer-host")
    monkeypatch.setattr(m, "_ensure_local_coordinator", lambda _args: None)

    class _FakeTunnel:
        base_url = "http://127.0.0.1:59123"
        closed = False

        def close(self) -> None:
            type(self).closed = True

    fake = _FakeTunnel()
    monkeypatch.setattr("agent_dispatch.ssh_tunnel.open_coordinator_tunnel", lambda _p: fake)
    client = m._client(_args(["list"]))
    # The client rides the tunnel URL, carries no token, and owns the tunnel.
    assert client._tunnel is fake
    client.close()
    assert _FakeTunnel.closed is True


def test_client_failover_tunnel_unavailable_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m
    from agent_dispatch import ssh_tunnel

    monkeypatch.setattr(m, "_should_ssh_failover", lambda _args: "peer-host")
    monkeypatch.setattr(m, "_ensure_local_coordinator", lambda _args: None)

    def _boom(_peer: Any) -> None:
        raise ssh_tunnel.TunnelUnavailable("ssh down")

    monkeypatch.setattr("agent_dispatch.ssh_tunnel.open_coordinator_tunnel", _boom)
    with pytest.raises(SystemExit):
        m._client(_args(["list"]))


def test_parse_affinity() -> None:
    assert _parse_affinity(["agent=w1", "worktree=wt-2"]) == {"agent": "w1", "worktree": "wt-2"}
    assert _parse_affinity(None) == {}


# -- steer wake ownership ----------------------------------------------------


def test_steer_uses_coordinator_wake_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def steer(self, task_id: Any, **kwargs: Any) -> Any:
            assert task_id == "task-1"
            assert kwargs["wake"] is True
            return {
                "id": task_id,
                "owner": "host/worktree-1",
                "steer_woken": None,
                "steer_wake_status": "pending",
            }

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["steer", "submit", "task-1", "--field", "decision=continue"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["woken"] is None
    assert output["wake_status"] == "pending"
    assert "steer_woken" not in output["task"]
    assert "steer_wake_status" not in output["task"]


def test_steer_never_performs_local_wake_for_old_coordinator(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def steer(self, task_id: Any, **_kwargs: Any) -> Any:
            return {"id": task_id, "owner": "host/worktree-1"}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["steer", "submit", "task-1", "--field", "decision=continue"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["woken"] is None
    assert output["wake_status"] == "unsupported"


def test_card_set_routes_through_root_owner_and_client(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__ as m

    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def set_card(self, task_id: Any, worker_id: Any, *, card: Any) -> Any:
            seen.update(task_id=task_id, worker_id=worker_id, card=card)
            return {"id": task_id, "card": card}

    monkeypatch.setattr(m, "_resolve_owner", lambda args, *, verb: "m/wt-1")
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(
        [
            "card",
            "set",
            "task-9",
            "--title",
            "Need review",
            "--status",
            "blocked",
            "--request-input",
            "decision:choice[Proceed,Revise]",
        ]
    )

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert seen["task_id"] == "task-9"
    assert seen["worker_id"] == "m/wt-1"
    assert seen["card"]["title"] == "Need review"
    assert output["id"] == "task-9"


def test_card_draft_save_routes_through_root_client(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    saved: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def save_card_draft(self, task_id: Any, *, fields: Any) -> Any:
            saved.update(task_id=task_id, fields=fields)
            return {"id": task_id, "fields": fields}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["card", "draft", "save", "task-8", "--field", "decision=revise"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert saved == {"task_id": "task-8", "fields": {"decision": "revise"}}
    assert output["id"] == "task-8"


def test_card_show_routes_through_root_client(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, list[Any]] = {"get": [], "steer_log": []}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def get(self, task_id: Any) -> Any:
            seen["get"].append(task_id)
            return {"card": {"title": "Need answer"}, "awaiting_steer": True, "card_draft": None}

        def steer_log(self, task_id: Any) -> Any:
            seen["steer_log"].append(task_id)
            return [{"fields": {"decision": "revise"}}]

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["card", "show", "task-6"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert seen == {"get": ["task-6"], "steer_log": ["task-6"]}
    assert output["task_id"] == "task-6"
    assert output["card"]["title"] == "Need answer"
    assert output["awaiting_steer"] is True


def test_card_draft_clear_routes_through_root_client(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cleared = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def clear_card_draft(self, task_id: Any) -> Any:
            cleared["task_id"] = task_id
            return {"id": task_id, "cleared": True}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["card", "draft", "clear", "task-5"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert cleared == {"task_id": "task-5"}
    assert output == {"id": "task-5", "cleared": True}


def test_steer_take_routes_through_root_owner_and_client(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__ as m

    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def steer_take(self, task_id: Any, worker_id: Any, *, all_pending: Any = False) -> Any:
            seen.update(task_id=task_id, worker_id=worker_id, all_pending=all_pending)
            return [{"task_id": task_id, "worker_id": worker_id}]

    monkeypatch.setattr(m, "_resolve_owner", lambda args, *, verb: "m/wt-2")
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    args = _args(["steer", "take", "task-7", "--all"])

    assert args.func(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert seen == {"task_id": "task-7", "worker_id": "m/wt-2", "all_pending": True}
    assert output == [{"task_id": "task-7", "worker_id": "m/wt-2"}]


# -- coordinator target resolution: local vs shared/elected -----------------


def _args(argv: list[str]) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def test_spawn_route_default_is_local_discovery() -> None:

    assert create_cli._spawn_route(_args(["create", "x", "--spawn"])) == ""


def test_spawn_route_shared_is_moniker() -> None:

    assert create_cli._spawn_route(_args(["--shared", "create", "x", "--spawn"])) == " --shared"


def test_spawn_route_raw_url_fails_loud() -> None:

    with pytest.raises(SystemExit, match="cannot be pinned to a raw --url"):
        create_cli._spawn_route(_args(["--url", "http://x:9847", "create", "y", "--spawn"]))


def test_resolve_target_explicit_url_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    args = _args(["--url", "http://direct:9847", "--shared", "list"])
    url, _ = _resolve_client_target(args)
    assert url == "http://direct:9847"  # --url trumps --shared


def test_resolve_target_shared_routes_to_shared_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN", "shared-secret")
    args = _args(["--shared", "list"])
    url, token = _resolve_client_target(args)
    assert url == "https://coordinator.example/dispatch"
    assert token == "shared-secret"


def test_resolve_target_shared_unconfigured_errors_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    import pytest

    monkeypatch.delenv("AGENT_DISPATCH_SHARED_URL", raising=False)
    args = _args(["--shared", "list"])
    with pytest.raises(SystemExit):
        _resolve_client_target(args)


def test_resolve_target_local_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    args = _args(["list"])
    url, _ = _resolve_client_target(args)
    assert url == "http://127.0.0.1:9847"


def test_resolve_target_falls_back_to_shared_when_local_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Failover: local coordinator not live + a shared coordinator configured ->
    # dispatch transparently onto the shared/hosted (standby) coordinator.
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN", "shared-secret")
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: False)
    args = _args(["list"])
    url, token = _resolve_client_target(args)
    assert url == "https://coordinator.example/dispatch"
    assert token == "shared-secret"


def test_resolve_target_prefers_local_when_live(monkeypatch: pytest.MonkeyPatch) -> None:
    # A shared coordinator is configured, but the local one is live -> local wins
    # (no unnecessary cross-machine hop).
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    monkeypatch.setattr("agent_dispatch.__main__.has_live_local_coordinator", lambda **_: True)
    args = _args(["list"])
    url, _ = _resolve_client_target(args)
    assert url == "http://127.0.0.1:9847"


# -- serve loop re-exec argv: preserving routing/auth flags across a forked
# per-tick subprocess -------------------------------------------------------
#
# ``emitter serve``/``schedule serve`` shell out to their own CLI ``tick``
# command every cycle (see ``producers/emitter.py``/``producers/schedule.py``
# docstrings). ``_reexec_argv`` builds that forked invocation's argv prefix --
# it must reproduce an operator's explicit, deliberately pinned routing/auth
# flags so a pinned target keeps applying to every tick, but nothing else.


def test_reexec_argv_default_has_no_extra_flags() -> None:
    from agent_dispatch.producers_cli import _reexec_argv

    args = _args(["emitter", "serve", "spec.json", "--holder", "h"])
    argv = _reexec_argv(args)
    assert argv[1:] == ["-m", "agent_dispatch"]


def test_reexec_argv_preserves_pinned_url_and_token() -> None:
    from agent_dispatch.producers_cli import _reexec_argv

    args = _args(
        [
            "--url", "http://pinned-host:9847",
            "--token", "secret-token",
            "--control-token", "secret-control",
            "emitter", "serve", "spec.json", "--holder", "h",
        ]
    )
    argv = _reexec_argv(args)
    assert argv[1:] == [
        "-m", "agent_dispatch",
        "--url", "http://pinned-host:9847",
        "--token", "secret-token",
        "--control-token", "secret-control",
    ]


def test_reexec_argv_preserves_shared_flag() -> None:
    from agent_dispatch.producers_cli import _reexec_argv

    args = _args(["--shared", "schedule", "serve", "spec.json"])
    argv = _reexec_argv(args)
    assert argv[1:] == ["-m", "agent_dispatch", "--shared"]


def test_cmd_emitter_serve_wires_reexec_argv_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration coverage: ``agent-dispatch emitter serve`` must actually
    pass ``_reexec_argv(args)`` (not a stale/hand-built prefix) to
    ``emitter.serve`` -- proving the pinned-target/local-discovery routing
    tested above for ``_reexec_argv`` in isolation really reaches the
    forked-per-tick subprocess path."""
    from agent_dispatch import producers_cli
    from agent_dispatch.producers import emitter as emitter_mod

    spec_path = tmp_path / "spec.json"
    spec_path.write_text('{"id": "x", "command": ["true"], "interval_seconds": 60}')

    captured = {}

    def fake_serve(spec: Any, **kwargs: Any) -> None:
        captured["spec"] = spec
        captured["kwargs"] = kwargs

    monkeypatch.setattr(emitter_mod, "serve", fake_serve)

    args = _args(
        [
            "--url", "http://pinned-host:9847",
            "emitter", "serve", str(spec_path), "--holder", "h1",
        ]
    )
    assert producers_cli._cmd_emitter(args) == 0

    assert captured["spec"] == str(spec_path)
    assert captured["kwargs"]["holder"] == "h1"
    assert captured["kwargs"]["cli_argv"][1:] == [
        "-m", "agent_dispatch", "--url", "http://pinned-host:9847",
    ]


def test_cmd_schedule_serve_wires_reexec_argv_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same integration coverage as above, for the plain (non-registry)
    ``schedule serve`` branch."""
    from agent_dispatch import producers_cli
    from agent_dispatch.producers import schedule as schedule_mod

    spec_path = tmp_path / "spec.json"
    spec_path.write_text('{"schedules": []}')

    captured = {}

    def fake_serve(spec: Any, **kwargs: Any) -> None:
        captured["spec"] = spec
        captured["kwargs"] = kwargs

    monkeypatch.setattr(schedule_mod, "serve", fake_serve)

    args = _args(["--shared", "schedule", "serve", str(spec_path)])
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    assert producers_cli._cmd_schedule(args) == 0

    assert captured["spec"] == str(spec_path)
    assert captured["kwargs"]["cli_argv"][1:] == ["-m", "agent_dispatch", "--shared"]


# -- supervise override (operator kill-switch) -------------------------------


def _write_reviewer_loop(path: Path) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "name": "example-review",
                "kind": "reviewer-loop",
                "repo": "github.com/example/project",
                "task_label": "external-review",
                "emitter": {
                    "command": ["reviews", "discover"],
                    "interval_seconds": 60,
                    "task_output": "json",
                    "side_load": {
                        "command": ["reviews", "side-load", "{change_ref}"]
                    },
                },
                "evaluator": {"evaluator_spec": {"rules": []}},
                "pool": {
                    "max_active_processes": 2,
                    "body": {"type": "headless", "agent": "reviewer"},
                },
            }
        ),
        encoding="utf-8",
    )


class _LoopClient:
    def __init__(
        self,
        registrations: Any = None,
        tasks: Any = None,
        reservations: Any = None,
    ) -> None:
        self.registrations = registrations or []
        self.tasks = tasks or []
        self.reservations = reservations or []
        self.list_calls: list[dict[str, Any]] = []

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def list_registrations(self, **_scope: Any) -> Any:
        return self.registrations

    def list(self, **_scope: Any) -> Any:
        self.list_calls.append(_scope)
        return self.tasks

    def list_reservations(self, **_scope: Any) -> Any:
        task_id = _scope.get("task_id")
        matches = [
            reservation
            for reservation in self.reservations
            if task_id is None or reservation.get("task_id") == task_id
        ]
        return matches[: _scope.get("limit", 200)]


def test_reviewer_loop_setup_registers_repo_pointer_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    registrar_dir = tmp_path / "state"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(registrar_dir))

    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["changed"] is True
    assert first["pointer"] == {
        "name": "repo",
        "location": str(tmp_path / "repo"),
        "kind": "repo",
        "owner": "repo:repo",
    }

    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["changed"] is False


def test_reviewer_loop_setup_rejects_non_repo_declaration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    declaration = tmp_path / "plain" / "review.json"
    _write_reviewer_loop(declaration)

    assert main(["reviewer-loop", "setup", str(declaration)]) == 2

    assert "requires a declaration under" in capsys.readouterr().err


def test_reviewer_loop_setup_refuses_pointer_name_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch.registrar_discovery import add_pointer

    declaration = tmp_path / "one" / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    add_pointer("repo", tmp_path / "two" / "repo", kind="repo")

    assert main(["reviewer-loop", "setup", str(declaration)]) == 2

    assert "already targets" in capsys.readouterr().err


def test_reviewer_loop_setup_overlay_preserves_existing_pointer_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch.registrar_discovery import add_pointer

    repo = tmp_path / "repo"
    declaration = (
        repo
        / ".copilot-extensions"
        / "agent-dispatch"
        / "marketplaces"
        / "mp-test"
        / "registrar"
        / "review.json"
    )
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", '{"marketplaceId":"mp-test"}')
    add_pointer("repo", repo, kind="repo", owner="custom-owner")

    assert main(["reviewer-loop", "setup", str(declaration)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["changed"] is False
    assert payload["pointer"]["owner"] == "custom-owner"


def test_reviewer_loop_inspect_expands_declared_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())

    assert main(
        ["reviewer-loop", "inspect", str(declaration), "--owner", "repo:repo"]
    ) == 0

    output = json.loads(capsys.readouterr().out)
    assert [unit["logical_id"] for unit in output["units"]] == [
        "example-review-source",
        "example-review-evaluator",
        "example-review-workers",
    ]
    assert {unit["owner"] for unit in output["units"]} == {"repo:repo"}
    assert not any(unit["overridden_off"] for unit in output["units"])


def test_reviewer_loop_inspect_resolves_a_repo_root_relative_extends_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression guard: `_reviewer_loop_declarations` must derive
    `repo_root` and pass it to `read_declaration_file_set`, since a
    repo-local `extends:` ref is defined relative to the repo root -- not
    the registrar directory a missing/implicit `repo_root` would fall back
    to, where the referenced recipe file would not be found."""
    from agent_dispatch import __main__ as m

    repo_root = tmp_path / "repo"
    (repo_root / "recipes").mkdir(parents=True)
    (repo_root / "recipes" / "review.json").write_text(
        json.dumps(
            {
                "kind": "reviewer-loop",
                "task_label": "external-review",
                "emitter": {
                    "command": ["reviews", "discover"],
                    "interval_seconds": 60,
                    "task_output": "json",
                    "side_load": {
                        "command": ["reviews", "side-load", "{change_ref}"]
                    },
                },
                "evaluator": {"evaluator_spec": {"rules": []}},
                "pool": {
                    "max_active_processes": 2,
                    "body": {"type": "headless", "agent": "reviewer"},
                },
            }
        ),
        encoding="utf-8",
    )
    declaration = repo_root / ".agent-dispatch" / "registrar" / "review.json"
    declaration.parent.mkdir(parents=True)
    declaration.write_text(
        json.dumps(
            {
                "extends": "./recipes/review.json",
                "name": "example-review",
                "repo": "github.com/example/project",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())

    assert main(
        ["reviewer-loop", "inspect", str(declaration), "--owner", "repo:repo"]
    ) == 0

    output = json.loads(capsys.readouterr().out)
    assert [unit["logical_id"] for unit in output["units"]] == [
        "example-review-source",
        "example-review-evaluator",
        "example-review-workers",
    ]


def test_reviewer_loop_status_reports_joined_healthy_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()

    monkeypatch.setattr(m, "_client", lambda _args, **_kwargs: _LoopClient())
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: True)
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )
    from agent_dispatch.supervisor_registration import supervisor_lease_scope

    status_path = supervisor_status_io.runtime_status_path(
        supervisor_lease_scope("host-a", "default")
    )
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "updated_at": time.time(),
                "running": [
                    "declared:repo:repo:example-review-source",
                    "declared:repo:repo:example-review-evaluator",
                    "declared:repo:repo:example-review-workers",
                ],
                "backing_off": [],
                "dead": [],
            }
        ),
        encoding="utf-8",
    )

    assert main(["reviewer-loop", "status", str(declaration)]) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["healthy"] is True
    assert output["diagnoses"] == ["healthy"]
    assert output["pointer"]["registered"] is True
    assert all(unit["served"] for unit in output["units"])


def test_reviewer_loop_status_requires_pointer_owner_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(m, "_client", lambda _args, **_kwargs: _LoopClient())
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: True)

    assert main(
        ["reviewer-loop", "status", str(declaration), "--owner", "repo:other"]
    ) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["pointer"]["registered"] is False
    assert output["pointer"]["owner_mismatches"]
    assert "missing-pointer" in output["diagnoses"]
    assert "declared-but-unserved" in output["diagnoses"]


def test_reviewer_loop_status_rejects_fresh_snapshot_after_daemon_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m
    from agent_dispatch.supervisor_registration import supervisor_lease_scope

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(m, "_client", lambda _args, **_kwargs: _LoopClient())
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: False)
    status_path = supervisor_status_io.runtime_status_path(
        supervisor_lease_scope("host-a", "default")
    )
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "updated_at": time.time(),
                "running": [
                    "declared:repo:repo:example-review-source",
                    "declared:repo:repo:example-review-evaluator",
                    "declared:repo:repo:example-review-workers",
                ],
                "backing_off": [],
                "dead": [],
            }
        ),
        encoding="utf-8",
    )

    assert main(["reviewer-loop", "doctor", str(declaration)]) == 1

    output = json.loads(capsys.readouterr().out)
    assert output["service"]["running"] is False
    assert all(unit["served"] is False for unit in output["units"])
    assert "declared-but-unserved" in output["diagnoses"]





def test_reviewer_loop_doctor_reports_supervisor_stalled_not_merely_unserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The daemon is alive (running=True, is_locked=True) and its last-known
    ``running`` list is fresh, but a reconcile cycle started long ago and
    never finished -- the exact live-incident signature (a wedged single-
    threaded reconcile call), distinct from a genuinely dead daemon."""
    from agent_dispatch import __main__ as m
    from agent_dispatch.supervisor_registration import supervisor_lease_scope

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(m, "_client", lambda _args, **_kwargs: _LoopClient())
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: True)
    status_path = supervisor_status_io.runtime_status_path(
        supervisor_lease_scope("host-a", "default")
    )
    status_path.parent.mkdir(parents=True, exist_ok=True)
    stuck_cycle_started = time.time() - 400  # well past the stall threshold
    status_path.write_text(
        json.dumps(
            {
                # A prior, completed cycle -- older than the stuck one below,
                # exactly what a wedge leaves behind: the daemon's own last
                # *successful* finish, frozen while a new cycle hangs.
                "updated_at": stuck_cycle_started - 30,
                "cycle_started_at": stuck_cycle_started,
                "cycle_id": 42,
                "running": [
                    "declared:repo:repo:example-review-source",
                    "declared:repo:repo:example-review-evaluator",
                    "declared:repo:repo:example-review-workers",
                ],
                "backing_off": [],
                "dead": [],
            }
        ),
        encoding="utf-8",
    )

    assert main(["reviewer-loop", "doctor", str(declaration)]) == 1

    output = json.loads(capsys.readouterr().out)
    assert "supervisor-stalled" in output["diagnoses"]
    assert "declared-but-unserved" not in output["diagnoses"]
    assert output["service"]["runtime_stall_seconds"] >= 400


def test_reviewer_loop_status_canonicalizes_repository_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    payload = json.loads(declaration.read_text(encoding="utf-8"))
    payload["repo"] = "https://github.com/example/project.git"
    declaration.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: True)
    client = _LoopClient(
        tasks=[
            {
                "id": "task-1",
                "status": "suspended",
                "repo": "github.com/example/project",
                "labels": ["external-review"],
                "evaluator_ref": "example-review-lifecycle",
            }
        ]
    )
    monkeypatch.setattr(
        m,
        "_client",
        lambda _args, **_kwargs: client,
    )

    assert main(["reviewer-loop", "status", str(declaration)]) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["tasks"]["items"][0]["inactive_by_filter"] is False
    assert client.list_calls[0]["repo"] == "github.com/example/project"


def test_reviewer_loop_status_reports_transport_failure_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    assert main(["reviewer-loop", "setup", str(declaration)]) == 0
    capsys.readouterr()

    class UnavailableClient(_LoopClient):
        def list_registrations(self, **_scope: Any) -> None:
            raise httpx.ConnectError("coordinator unavailable")

    import httpx

    monkeypatch.setattr(
        m,
        "_client",
        lambda _args, **_kwargs: UnavailableClient(),
    )

    assert main(["reviewer-loop", "status", str(declaration)]) == 0

    output = json.loads(capsys.readouterr().out)
    assert "coordinator unavailable" in output["service"]["coordinator_error"]
    assert "coordinator-unavailable" in output["diagnoses"]
    assert "declared-but-unserved" in output["diagnoses"]


def test_reviewer_loop_doctor_reports_missing_unserved_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    payload = json.loads(declaration.read_text(encoding="utf-8"))
    payload["pool"]["filters"] = {"permit": {"machine": ["other-host"]}}
    declaration.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: False)
    from agent_dispatch.overrides import save_overrides

    save_overrides(overrides, {"logical:repo:repo:example-review-source": {"disabled": True}})
    task = {
        "id": "task-1",
        "status": "queued",
        "owner": None,
        "labels": ["wrong-label"],
        "repo": "github.com/example/project",
        "awaiting_steer": True,
        "evaluator_ref": "example-review-lifecycle",
    }
    reservations = [
        {
            "task_id": f"unrelated-{index}",
            "state": "failed",
            "key": f"unrelated-failed-{index}",
        }
        for index in range(250)
    ] + [
        {"task_id": "task-1", "state": "failed", "key": f"failed-{index}"}
        for index in range(3)
    ]
    monkeypatch.setattr(
        m,
        "_client",
        lambda _args, **_kwargs: _LoopClient(
            tasks=[task],
            reservations=reservations,
        ),
    )

    assert main(["reviewer-loop", "doctor", str(declaration)]) == 1

    output = json.loads(capsys.readouterr().out)
    assert output["healthy"] is False
    assert set(output["diagnoses"]) == {
        "missing-pointer",
        "declared-but-unserved",
        "overridden-off",
        "inactive-by-filter",
        "blocked",
        "dead-lettered",
    }
    workers = next(unit for unit in output["units"] if unit["kind"] == "supervised-lane")
    assert workers["active_by_filter"] is False
    assert output["tasks"]["items"][0]["dead_lettered"] is True
    assert "reservations rearm task-1 --permit" in output["actions"][-1]


def test_reviewer_loop_doctor_does_not_suggest_impossible_rearm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    payload = json.loads(declaration.read_text(encoding="utf-8"))
    payload["pool"]["max_attempts"] = 1
    declaration.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("AGENT_DISPATCH_REGISTRAR_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("agent_dispatch.single_instance.is_locked", lambda _path: False)
    monkeypatch.setattr(
        m,
        "_client",
        lambda _args, **_kwargs: _LoopClient(
            tasks=[
                {
                    "id": "task-1",
                    "status": "queued",
                    "owner": None,
                    "repo": "github.com/example/project",
                    "labels": ["external-review"],
                    "evaluator_ref": "example-review-lifecycle",
                }
            ],
            reservations=[
                {"task_id": "task-1", "state": "failed", "key": "failed-1"}
            ],
        ),
    )

    assert main(["reviewer-loop", "doctor", str(declaration)]) == 1

    output = json.loads(capsys.readouterr().out)
    item = output["tasks"]["items"][0]
    assert item["dead_lettered"] is True
    assert "rearm" not in item
    assert "requires at least 3 failed spawns" in item["recovery"]


def test_reviewer_loop_requires_unambiguous_owner(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    declaration = tmp_path / "unregistered" / "review.json"
    _write_reviewer_loop(declaration)

    assert main(["reviewer-loop", "inspect", str(declaration)]) == 2

    assert "owner is ambiguous" in capsys.readouterr().err


def test_reviewer_loop_disable_and_enable_are_loop_wide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())
    common = [str(declaration), "--owner", "repo:repo"]

    assert main(
        ["reviewer-loop", "disable", *common, "--reason", "maintenance"]
    ) == 0
    disabled = json.loads(capsys.readouterr().out)
    persisted = json.loads(overrides.read_text(encoding="utf-8"))
    assert set(disabled["changed"]) == set(persisted)
    assert set(disabled["units"]) < set(persisted)
    assert all(record["reason"] == "maintenance" for record in persisted.values())

    assert main(["reviewer-loop", "enable", *common]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert set(enabled["changed"]) == set(disabled["changed"])
    assert json.loads(overrides.read_text(encoding="utf-8")) == {}


def test_reviewer_loop_disable_does_not_require_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr(
        m,
        "_client",
        lambda _args: pytest.fail("disable must not connect to the coordinator"),
    )

    assert main(
        [
            "reviewer-loop",
            "disable",
            str(declaration),
            "--owner",
            "repo:repo",
        ]
    ) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["enabled"] is False
    assert any(item.startswith("logical:") for item in output["changed"])


def test_reviewer_loop_side_load_uses_declared_emitter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    observed: dict[str, Any] = {}

    def fake_side_load(client: Any, registration: Any, change_ref: Any, **scope: Any) -> Any:
        observed.update(
            client=client,
            registration=registration,
            change_ref=change_ref,
            scope=scope,
        )
        return {"created": [{"id": "task-1"}]}

    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )
    monkeypatch.setattr(
        "agent_dispatch.producers.emitter.run_side_load", fake_side_load
    )

    assert main(
        [
            "reviewer-loop",
            "side-load",
            str(declaration),
            "pr/42",
            "--owner",
            "repo:repo",
        ]
    ) == 0

    assert json.loads(capsys.readouterr().out) == {"created": [{"id": "task-1"}]}
    assert observed["registration"]["logical_id"] == "example-review-source"
    assert observed["registration"]["kind"] == "emitter"
    assert observed["change_ref"] == "pr/42"
    assert observed["scope"] == {
        "current_machine": "host-a",
        "current_env": "default",
    }


def test_reviewer_loop_side_load_refuses_inactive_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    _write_reviewer_loop(declaration)
    payload = json.loads(declaration.read_text(encoding="utf-8"))
    payload["filters"] = {"permit": {"machine": ["host-b"]}}
    declaration.write_text(json.dumps(payload), encoding="utf-8")
    observed = []

    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )
    monkeypatch.setattr(
        "agent_dispatch.producers.emitter.run_side_load",
        lambda *_args, **_kwargs: observed.append(True),
    )

    assert main(
        [
            "reviewer-loop",
            "side-load",
            str(declaration),
            "pr/42",
            "--owner",
            "repo:repo",
        ]
    ) == 2

    assert "inactive on machine 'host-a'" in capsys.readouterr().err
    assert observed == []


def test_reviewer_loop_side_load_refuses_disabled_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient())
    assert main(
        [
            "reviewer-loop",
            "disable",
            str(declaration),
            "--owner",
            "repo:repo",
        ]
    ) == 0
    capsys.readouterr()

    assert main(
        [
            "reviewer-loop",
            "side-load",
            str(declaration),
            "pr/42",
            "--owner",
            "repo:repo",
        ]
    ) == 2

    assert "disabled by override" in capsys.readouterr().err


def test_reviewer_loop_honors_equivalent_legacy_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m
    from agent_dispatch.overrides import save_overrides
    from agent_dispatch.registrar_discovery import read_declaration_file_set
    from agent_dispatch.registrar_reconcile import declaration_to_registration

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    source = next(
        item
        for item in read_declaration_file_set(declaration)
        if item.kind == "emitter"
    ).with_owner("repo:repo")
    legacy = declaration_to_registration(source, machine="host-a")
    legacy["id"] = "legacy-review-source"
    legacy["source"] = "direct"
    save_overrides(overrides, {legacy["id"]: {"disabled": True}})
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient([legacy]))
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )

    assert main(
        ["reviewer-loop", "inspect", str(declaration), "--owner", "repo:repo"]
    ) == 0
    inspected = json.loads(capsys.readouterr().out)
    source_unit = next(
        unit for unit in inspected["units"] if unit["kind"] == "emitter"
    )
    assert source_unit["overridden_off"] is True
    assert legacy["id"] in source_unit["override_ids"]

    assert main(
        [
            "reviewer-loop",
            "side-load",
            str(declaration),
            "pr/42",
            "--owner",
            "repo:repo",
        ]
    ) == 2
    assert "disabled by override" in capsys.readouterr().err

    assert main(
        ["reviewer-loop", "enable", str(declaration), "--owner", "repo:repo"]
    ) == 0
    capsys.readouterr()
    assert json.loads(overrides.read_text(encoding="utf-8")) == {}


def test_reviewer_loop_does_not_adopt_conflicting_direct_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__ as m
    from agent_dispatch.overrides import save_overrides
    from agent_dispatch.registrar_discovery import read_declaration_file_set
    from agent_dispatch.registrar_reconcile import declaration_to_registration

    declaration = tmp_path / "repo" / ".agent-dispatch" / "registrar" / "review.json"
    overrides = tmp_path / "overrides.json"
    _write_reviewer_loop(declaration)
    source = next(
        item
        for item in read_declaration_file_set(declaration)
        if item.kind == "emitter"
    ).with_owner("repo:repo")
    conflicting = declaration_to_registration(source, machine="host-a")
    conflicting["id"] = "conflicting-review-source"
    conflicting["source"] = "direct"
    conflicting["spec"]["timeout_seconds"] = 999
    save_overrides(overrides, {conflicting["id"]: {"disabled": True}})
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(overrides))
    monkeypatch.setattr(m, "_client", lambda _args: _LoopClient([conflicting]))
    monkeypatch.setattr(
        "agent_dispatch.remote_dispatch.local_machine", lambda: "host-a"
    )

    assert main(
        ["reviewer-loop", "inspect", str(declaration), "--owner", "repo:repo"]
    ) == 0
    inspected = json.loads(capsys.readouterr().out)
    source_unit = next(
        unit for unit in inspected["units"] if unit["kind"] == "emitter"
    )
    assert source_unit["overridden_off"] is False
    assert conflicting["id"] not in source_unit["override_ids"]

    assert main(
        ["reviewer-loop", "enable", str(declaration), "--owner", "repo:repo"]
    ) == 0
    capsys.readouterr()
    assert json.loads(overrides.read_text(encoding="utf-8")) == {
        conflicting["id"]: {"disabled": True}
    }


def test_override_parser_shapes_namespace() -> None:
    args = _args(["supervise", "override", "disable", "declared:general:general",
                  "--reason", "runaway"])
    assert args.supervise_command == "override"
    assert args.override_command == "disable"
    assert args.id == "declared:general:general"
    assert args.reason == "runaway"


def test_override_disable_enable_roundtrip_via_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from agent_dispatch import overrides as ov

    ovpath = tmp_path / "overrides.json"
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(ovpath))

    # disable
    args = _args(["supervise", "override", "disable", "u1", "--reason", "boom"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == "u1" and out["overridden_off"] is True and out["reason"] == "boom"
    assert ov.overridden_off_ids(ov.load_overrides(ovpath)) == {"u1"}

    # list shows it
    args = _args(["supervise", "override", "list"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["overridden_off"] == ["u1"]

    # enable clears it
    args = _args(["supervise", "override", "enable", "u1"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["overridden_off"] is False and out["cleared"] is True
    assert ov.load_overrides(ovpath) == {}


def test_override_parser_shapes_the_machine_flag() -> None:
    args = _args(["supervise", "override", "disable", "u1", "--machine", "peer-box"])
    assert args.machine == "peer-box"
    args = _args(["supervise", "override", "enable", "u1", "--machine", "peer-box"])
    assert args.machine == "peer-box"
    # list carries no --machine flag at all (Phase 2 scope)
    with pytest.raises(SystemExit):
        _args(["supervise", "override", "list", "--machine", "peer-box"])


def test_override_disable_with_machine_local_is_unaffected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--machine` naming *this* machine (or left unset) must behave exactly
    like no `--machine` at all -- `is_peer_machine` already returns False for
    the local machine, so the existing local code path runs unchanged."""
    import json

    from agent_dispatch import overrides as ov

    ovpath = tmp_path / "overrides.json"
    monkeypatch.setenv("AGENT_DISPATCH_OVERRIDES", str(ovpath))
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "this-box")

    args = _args(["supervise", "override", "disable", "u1", "--machine", "this-box"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == "u1" and out["overridden_off"] is True
    assert ov.overridden_off_ids(ov.load_overrides(ovpath)) == {"u1"}


def test_override_disable_with_machine_dispatches_remotely(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--machine <peer>` must run the mutation *on the peer* over SSH,
    streaming its JSON straight through -- never touch this machine's own
    override store."""
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "this-box")
    captured = {}

    def fake_browse_remote(machine: Any, argv: list[str], **kwargs: Any) -> Any:
        captured["machine"] = machine
        captured["argv"] = argv
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"id": "u1", "overridden_off": True, "reason": "boom"}) + "\n",
            stderr="",
        )

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse_remote)

    args = _args(
        ["supervise", "override", "disable", "u1", "--machine", "peer-box", "--reason", "boom"]
    )
    rc = args.func(args)
    assert rc == 0
    assert captured["machine"] == "peer-box"
    assert captured["argv"] == [
        "agent-dispatch", "supervise", "override", "disable", "u1",
        "--reason", "boom",
    ]
    out = json.loads(capsys.readouterr().out)
    assert out == {"id": "u1", "overridden_off": True, "reason": "boom"}


def test_override_enable_with_machine_dispatches_remotely(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "this-box")
    captured = {}

    def fake_browse_remote(machine: Any, argv: list[str], **kwargs: Any) -> Any:
        captured["machine"] = machine
        captured["argv"] = argv
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"id": "u1", "overridden_off": False, "cleared": True}) + "\n",
            stderr="",
        )

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse_remote)

    args = _args(["supervise", "override", "enable", "u1", "--machine", "peer-box"])
    rc = args.func(args)
    assert rc == 0
    assert captured["argv"] == ["agent-dispatch", "supervise", "override", "enable", "u1"]
    out = json.loads(capsys.readouterr().out)
    assert out == {"id": "u1", "overridden_off": False, "cleared": True}


def test_override_with_machine_propagates_remote_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed remote mutation (non-zero exit) surfaces the same diagnosed
    error `_browse_peer` already produces for a peer-queue browse, and the
    command's own exit code reflects the remote failure."""
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "this-box")

    def fake_browse_remote(machine: Any, argv: list[str], **kwargs: Any) -> Any:
        return types.SimpleNamespace(returncode=127, stdout="", stderr="")

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse_remote)

    args = _args(["supervise", "override", "disable", "u1", "--machine", "peer-box"])
    rc = args.func(args)
    assert rc == 127
    err = capsys.readouterr().err
    assert "peer-box" in err
    assert "not installed" in err


def test_override_with_machine_reports_unavailable_ssh(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "this-box")

    def fake_browse_remote(machine: Any, argv: list[str], **kwargs: Any) -> None:
        raise remote_dispatch.RemoteDispatchUnavailable("ssh not found on PATH")

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse_remote)

    args = _args(["supervise", "override", "disable", "u1", "--machine", "peer-box"])
    rc = args.func(args)
    assert rc == 2
    assert "unavailable" in capsys.readouterr().err


def test_parser_create_flags() -> None:
    args = build_parser().parse_args(
        [
            "create",
            "do it",
            "--require",
            "logger",
            "--affinity",
            "agent=w1",
            "--proposed",
            "--require-verification",
        ]
    )
    assert args.command == "create"
    assert args.title == "do it"
    assert args.require == ["logger"]
    assert args.affinity == ["agent=w1"]
    assert args.proposed is True
    assert args.require_verification is True


def test_parser_create_goal_flags() -> None:
    args = build_parser().parse_args(
        ["create", "pursue", "--goal", "reach X", "--done-criteria", "X is met"]
    )
    assert args.goal == "reach X"
    assert args.done_criteria == "X is met"


def test_parser_create_goal_flags_default_none() -> None:
    args = build_parser().parse_args(["create", "plain"])
    assert args.goal is None
    assert args.done_criteria is None


def test_parser_create_producer_fence_flags() -> None:
    args = build_parser().parse_args(
        [
            "create",
            "bounded",
            "--source",
            "scheduled",
            "--label",
            "nightly",
            "--producer-id",
            "scheduler-a",
            "--producer-generation",
            "4",
            "--producer-capability",
            "opaque-capability",
            "--producer-request-id",
            "request-4",
        ]
    )
    assert args.producer_id == "scheduler-a"
    assert args.producer_generation == 4
    assert args.producer_capability == "opaque-capability"
    assert args.producer_request_id == "request-4"


def test_producer_fence_status_and_handoff_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    calls: list[tuple[Any, ...]] = []

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def producer_scope_status(self, repo: Any, source: Any) -> Any:
            calls.append(("status", repo, source))
            return {"managed": False, "scope": {"repo": repo, "source": source}}

        def handoff_producer_scope(self, repo: Any, source: Any, **kwargs: Any) -> Any:
            calls.append(("handoff", repo, source, kwargs))
            return {
                "managed": True,
                "scope": {"repo": repo, "source": source},
                "current_generation": kwargs["expected_generation"] + 1,
                "active_producer": kwargs["producer_id"],
            }

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo",
        lambda _args: "example.com/acme/widget",
    )

    status = _args(["producer-fence", "status", "--source", "scheduled"])
    assert status.func(status) == 0
    assert json.loads(capsys.readouterr().out)["managed"] is False

    handoff = _args(
        [
            "producer-fence",
            "handoff",
            "--source",
            "scheduled",
            "--required-label",
            "nightly",
            "--producer-id",
            "scheduler-b",
            "--expected-generation",
            "1",
        ]
    )
    assert handoff.func(handoff) == 0
    assert json.loads(capsys.readouterr().out)["current_generation"] == 2
    assert calls[-1][-1] == {
        "producer_id": "scheduler-b",
        "expected_generation": 1,
        "required_label": "nightly",
    }


def test_create_cli_sends_producer_fence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo", lambda _args: "example.com/acme/widget"
    )
    args = _args(
        [
            "create",
            "bounded",
            "--source",
            "scheduled",
            "--label",
            "nightly",
            "--producer-id",
            "scheduler-a",
            "--producer-generation",
            "1",
            "--producer-capability",
            "opaque-capability",
            "--producer-request-id",
            "request-1",
        ]
    )

    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "task-1"
    assert seen["producer_scope"] == {
        "repo": "example.com/acme/widget",
        "source": "scheduled",
    }
    assert seen["producer_id"] == "scheduler-a"
    assert seen["producer_generation"] == 1
    assert seen["producer_capability"] == "opaque-capability"
    assert seen["producer_request_id"] == "request-1"


def test_create_cli_criteria_json_merges_into_labels(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo", lambda _args: "example.com/acme/widget"
    )
    args = _args(
        [
            "create",
            "picker-authored",
            "--label",
            "manual",
            "--criteria-json",
            json.dumps(["review", "docs"]),
        ]
    )

    assert args.func(args) == 0
    assert seen["labels"] == ["manual", "review", "docs"]


def test_create_cli_criteria_json_invalid_json_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_dispatch.__main__._scope_repo", lambda _args: "repo")
    args = _args(["create", "x", "--criteria-json", "not json"])
    assert args.func(args) == 2
    assert "must be valid JSON" in capsys.readouterr().err


def test_create_cli_criteria_json_rejects_non_array(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    monkeypatch.setattr("agent_dispatch.__main__._scope_repo", lambda _args: "repo")
    for bad in (json.dumps({"a": 1}), json.dumps(["ok", 1]), json.dumps(["ok", ""])):
        args = _args(["create", "x", "--criteria-json", bad])
        assert args.func(args) == 2
        assert "must be a JSON array" in capsys.readouterr().err


def test_create_cli_ignores_capability_env_for_unmanaged_create(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setenv(
        "AGENT_DISPATCH_PRODUCER_CAPABILITY", "ambient-capability"
    )
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo",
        lambda _args: "example.com/acme/widget",
    )

    args = _args(["create", "ordinary"])
    assert args.func(args) == 0
    assert seen["producer_scope"] is None
    assert seen["producer_capability"] is None
    capsys.readouterr()


def test_create_cli_uses_capability_env_for_complete_fence_tuple(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setenv(
        "AGENT_DISPATCH_PRODUCER_CAPABILITY", "ambient-capability"
    )
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo",
        lambda _args: "example.com/acme/widget",
    )

    args = _args(
        [
            "create",
            "bounded",
            "--source",
            "scheduled",
            "--producer-id",
            "scheduler-a",
            "--producer-generation",
            "1",
            "--producer-request-id",
            "request-1",
        ]
    )
    assert args.func(args) == 0
    assert seen["producer_scope"] == {
        "repo": "example.com/acme/widget",
        "source": "scheduled",
    }
    assert seen["producer_capability"] == "ambient-capability"
    capsys.readouterr()


def test_create_cli_prefers_capability_command_resolver(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setattr(
        "agent_dispatch.__main__.producer_capability_value",
        lambda: "fetched-capability",
    )
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo",
        lambda _args: "example.com/acme/widget",
    )

    args = _args(
        [
            "create",
            "bounded",
            "--source",
            "scheduled",
            "--producer-id",
            "scheduler-a",
            "--producer-generation",
            "1",
            "--producer-request-id",
            "request-1",
        ]
    )
    assert args.func(args) == 0
    assert seen["producer_capability"] == "fetched-capability"
    capsys.readouterr()


def test_cli_emits_structured_producer_rejection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from agent_dispatch import __main__ as m
    from agent_dispatch.client import DispatchError

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def producer_scope_status(self, _repo: Any, _source: Any) -> None:
            raise DispatchError(
                409,
                {
                    "code": "producer_fence_rejected",
                    "operation": "status",
                    "reason": "generation_mismatch",
                    "message": "stale",
                    "retryable": False,
                },
            )

    monkeypatch.setattr(m, "_client", lambda _args: FakeClient())
    monkeypatch.setattr(m, "_scope_repo", lambda _args: "example.com/acme/widget")

    assert m.main(["producer-fence", "status", "--source", "scheduled"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["error"]["reason"] == "generation_mismatch"


def test_create_cli_reads_remote_capability_envelope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}

    class FakeClient:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def create(self, title: Any, **kwargs: Any) -> Any:
            seen.update(title=title, **kwargs)
            return {"id": "task-1", "status": "queued", "owner": None}

    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: FakeClient())
    monkeypatch.setattr(
        "agent_dispatch.__main__._scope_repo",
        lambda _args: "example.com/acme/widget",
    )
    monkeypatch.setattr(
        "agent_dispatch.__main__._read_payload_file",
        lambda _path: (
            '{"payload":"the brief",'
            '"producer_capability":"opaque-capability"}'
        ),
    )
    args = _args(
        [
            "create",
            "bounded",
            "--source",
            "scheduled",
            "--producer-id",
            "scheduler-a",
            "--producer-generation",
            "1",
            "--producer-request-id",
            "request-1",
            "--remote-create-envelope",
            "-",
        ]
    )

    assert args.func(args) == 0
    assert seen["payload_inline"] == "the brief"
    assert seen["producer_capability"] == "opaque-capability"
    capsys.readouterr()


def test_parser_claim_flags() -> None:
    # The bare positional is now the TASK id (consistent with start/complete/yield);
    # the owner/worker id moved to the explicit --worker/--as flag.
    args = build_parser().parse_args(
        ["claim", "t1", "--capability", "review", "--lease-seconds", "60"]
    )
    assert args.task_id == "t1"
    assert args.worker_id is None
    assert args.capability == ["review"]
    assert args.lease_seconds == 60
    assert args.all_repos is False


def test_parser_claim_worker_flag() -> None:
    # Explicit owner override via --worker (and its --as alias).
    a = build_parser().parse_args(["claim", "--worker", "m/wt"])
    assert a.worker_id == "m/wt" and a.task_id is None
    b = build_parser().parse_args(["claim", "t1", "--as", "m/wt"])
    assert b.worker_id == "m/wt" and b.task_id == "t1"


def test_parser_requires_subcommand() -> None:
    import pytest

    with pytest.raises(SystemExit):
        build_parser().parse_args([])


def test_cmd_serve_reroots_cwd_to_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import argparse
    from pathlib import Path

    from agent_dispatch import runtime_version, server

    start = tmp_path / "payload"
    runtime = tmp_path / "runtime"
    start.mkdir()
    monkeypatch.chdir(start)
    monkeypatch.setattr(runtime_version, "install_dir", lambda: runtime)

    seen = {}

    def fake_serve(cfg: Any, *, passive: Any = False, force: Any = False) -> None:
        seen["cwd"] = Path.cwd()
        seen["cfg"] = cfg
        seen["passive"] = passive

    monkeypatch.setattr(server, "serve", fake_serve)
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False
    )

    assert coordinator_cli._cmd_serve(args) == 0
    assert seen["cwd"] == runtime
    assert seen["cwd"] != start
    assert runtime.is_dir()


@_needs_printf
def test_cmd_serve_resolves_control_token_via_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The coordinator's actual serve path must receive an on-demand
    control authority backed by the token command, not just the client-side
    ``client_control_token()`` helper -- ``_cmd_serve`` constructs ``Config``
    directly rather than calling it. Startup must not fetch the token."""
    import argparse

    from agent_dispatch import runtime_version, server

    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path / "runtime")
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "printf fetched-ctl")

    seen = {}

    def fake_serve(cfg: Any, *, passive: Any = False, force: Any = False) -> None:
        seen["cfg"] = cfg

    monkeypatch.setattr(server, "serve", fake_serve)
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False
    )

    assert coordinator_cli._cmd_serve(args) == 0
    authority = seen["cfg"].control_token
    assert authority.configured and authority.peek() is None
    assert authority.current() is None  # never fetches on the caller
    assert authority.wait_for_fetch(10.0)
    assert authority.current() == "fetched-ctl"


def test_cmd_serve_runtime_dir_resolution_failure_is_nonfatal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    from pathlib import Path

    from agent_dispatch import __main__, runtime_version, server

    start = tmp_path / "payload"
    fallback = tmp_path / "home"
    start.mkdir()
    monkeypatch.chdir(start)
    monkeypatch.setattr(
        runtime_version,
        "install_dir",
        lambda: (_ for _ in ()).throw(OSError("boom")),
    )
    monkeypatch.setattr(__main__.Path, "home", staticmethod(lambda: fallback))

    seen = {}

    def fake_serve(cfg: Any, *, passive: Any = False, force: Any = False) -> None:
        seen["cwd"] = Path.cwd()

    monkeypatch.setattr(server, "serve", fake_serve)
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False
    )

    assert coordinator_cli._cmd_serve(args) == 0
    assert seen["cwd"] == fallback
    assert "could not resolve runtime cwd" in capsys.readouterr().err


# -- non-passive serve() refuses to seize an already-live route (#3066) -----


def test_cmd_serve_refuses_when_coordinator_already_live(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from agent_dispatch import __main__, server

    monkeypatch.setattr(__main__, "has_live_local_coordinator", lambda **_: True)
    calls = []
    monkeypatch.setattr(server, "serve", lambda *a, **k: calls.append((a, k)))
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False, force=False,
    )

    rc = coordinator_cli._cmd_serve(args)

    assert rc == 2
    assert not calls, "serve() must never be invoked when a live coordinator exists"
    err = capsys.readouterr().err
    assert "already live" in err
    assert "#3066" in err


def test_cmd_serve_force_bypasses_live_coordinator_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import argparse

    from agent_dispatch import __main__, runtime_version, server

    monkeypatch.setattr(__main__, "has_live_local_coordinator", lambda **_: True)
    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path / "runtime")
    calls = []
    monkeypatch.setattr(server, "serve", lambda *a, **k: calls.append((a, k)))
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False, force=True,
    )

    rc = coordinator_cli._cmd_serve(args)

    assert rc == 0
    assert len(calls) == 1
    _, kwargs = calls[0]
    assert kwargs.get("passive") is False


def test_cmd_serve_force_refusal_message_does_not_suggest_force_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When serve() itself raises CoordinatorAlreadyLiveError for a forced
    start (the shared start-lock is held by a concurrent starter/transition,
    not the liveness check --force already bypasses), the CLI must not tell
    the operator to pass --force again -- it was already passed and never
    bypasses this lock (review follow-up on
    ThomasMichon/copilot-extensions#3066)."""
    import argparse

    from agent_dispatch import __main__, runtime_version, server

    monkeypatch.setattr(__main__, "has_live_local_coordinator", lambda **_: False)
    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path / "runtime")

    def _fake_serve(*_a: Any, **_k: Any) -> None:
        raise server.CoordinatorAlreadyLiveError(
            "another process is concurrently starting a coordinator on this host"
        )

    monkeypatch.setattr(server, "serve", _fake_serve)
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False, force=True,
    )

    rc = coordinator_cli._cmd_serve(args)

    assert rc == 2
    err = capsys.readouterr().err
    assert "#3066" in err
    assert "pass --force" not in err


def test_cmd_serve_passive_bypasses_live_coordinator_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A passive cutover instance is intentionally spawned while the old
    # coordinator is still live -- the orchestrator, not this guard, owns
    # the drain/retire sequence for that case.
    import argparse

    from agent_dispatch import __main__, runtime_version, server

    monkeypatch.setattr(__main__, "has_live_local_coordinator", lambda **_: True)
    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path / "runtime")
    calls = []
    monkeypatch.setattr(server, "serve", lambda *a, **k: calls.append((a, k)))
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=True, force=False,
    )

    rc = coordinator_cli._cmd_serve(args)

    assert rc == 0
    assert len(calls) == 1
    _, kwargs = calls[0]
    assert kwargs.get("passive") is True


def test_cmd_serve_proceeds_when_no_coordinator_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import argparse

    from agent_dispatch import __main__, runtime_version, server

    monkeypatch.setattr(__main__, "has_live_local_coordinator", lambda **_: False)
    monkeypatch.setattr(runtime_version, "install_dir", lambda: tmp_path / "runtime")
    calls = []
    monkeypatch.setattr(server, "serve", lambda *a, **k: calls.append((a, k)))
    args = argparse.Namespace(
        host="127.0.0.1", port=None, db=None, token=None, passive=False, force=False,
    )

    rc = coordinator_cli._cmd_serve(args)

    assert rc == 0
    assert len(calls) == 1


def test_parser_dashdash_tail_captured_for_drive_and_run() -> None:
    """`recipes drive` (leading positional) and `run` capture a verbatim
    `-- <command>` tail via `_dashdash_tail`, robustly across CPython versions
    (argparse's raw `--` + nargs='*' handling raised on 3.11 but not 3.12, #383).
    """
    d = build_parser().parse_args([
        "recipes", "drive", "reviewer", "--signal", "work-done",
        "--resume", "m/wt-1", "--execute", "--", "agent-worktrees", "pr-watch", "42",
    ])
    # Options before the `--` still parse as options, not swallowed into the tail.
    assert d.name == "reviewer" and d.signal == "work-done"
    assert d.resume == "m/wt-1" and d.execute is True
    assert d._dashdash_tail == ["agent-worktrees", "pr-watch", "42"]

    r = build_parser().parse_args(["run", "--resume", "m/wt", "--", "sleep", "5"])
    assert r.resume == "m/wt"
    assert r._dashdash_tail == ["sleep", "5"]


def test_parser_dashdash_left_intact_for_other_subcommands() -> None:
    """The `--` interception is scoped to run / recipes-drive (resolved by the
    parsed subcommand, not token membership); other subcommands keep argparse's
    native `--` "end of options" escape hatch."""
    a = build_parser().parse_args(["create", "--", "-weird-title"])
    assert not hasattr(a, "_dashdash_tail")
    assert a.title == "-weird-title"


def test_parser_dashdash_scoping_ignores_positional_named_run() -> None:
    """A positional VALUE equal to 'run' (here create's title) must NOT be
    mistaken for the `run` subcommand and trigger `--` interception (#383 review).
    """
    import pytest

    # Without '--': parses fine, title == "run", no tail captured.
    a = build_parser().parse_args(["create", "run"])
    assert a.title == "run" and not hasattr(a, "_dashdash_tail")

    # With '--': the tail is NOT swallowed into _dashdash_tail; argparse handles
    # it natively (rejects the stray positional) instead of silently dropping it.
    with pytest.raises(SystemExit):
        build_parser().parse_args(["create", "run", "--", "-weird"])


def test_parser_create_spawn_flags() -> None:
    args = build_parser().parse_args(
        ["create", "x", "--spawn", "--spawn-agent", "w", "--async"]
    )
    assert args.spawn is True
    assert args.spawn_agent == "w"
    assert args.run_async is True


def test_parser_claim_task_flag() -> None:
    # `--task` remains a back-compat alias for the positional task id.
    args = build_parser().parse_args(["claim", "--task", "t9"])
    assert args.task == "t9" and args.task_id is None


def test_parser_consume_flags() -> None:
    args = build_parser().parse_args(
        ["consume", "t9", "--worktree", "wt-1", "--result-ref", "consumed:wt-1"]
    )
    assert args.command == "consume"
    assert args.task_id == "t9"
    assert args.worktree == "wt-1"
    assert args.result_ref == "consumed:wt-1"


def test_spawn_helper_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from agent_dispatch import bridge, session_acquisition

    def boom(*_a: Any, **_k: Any) -> None:
        raise bridge.BridgeUnavailable("no bridge")

    monkeypatch.setattr(session_acquisition, "acquire", boom)
    args = argparse.Namespace(spawn_agent="task-worker", run_async=False, url=None)
    create_cli._do_spawn(args, {"id": "t1"})
    err = capsys.readouterr().err
    assert "--spawn skipped" in err
    assert "t1" in err


def test_do_spawn_forwards_retained_facts_to_ordinary_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-shot startup shares the ordinary reservation-bound startup helper."""
    import argparse

    from agent_dispatch import ordinary_bridge

    captured = {}

    def fake_spawn_or_resume_worker(task: Any, **kwargs: Any) -> Any:
        captured.update(task)
        return {"mode": "acp", "session": "local-body:sid", "native_session_id": "native", "worktree": "wt-1"}

    monkeypatch.setattr(ordinary_bridge, "start", fake_spawn_or_resume_worker)
    args = argparse.Namespace(
        spawn_agent="task-worker", run_async=False, url=None, spawn_backend="bridge",
    )
    task = {
        "id": "t1",
        "spawn_reservation_key": "reservation",
        "_spawn_client": types.SimpleNamespace(get_reservation=lambda key: {"key": key}),
        "spawn_worktree": "wt-1",
        "spawn_worktree_ownership": "reused",
        "spawn_conversation_retired": False,
        "spawn_session_handle": None,
    }
    create_cli._do_spawn(args, task)
    assert captured["spawn_worktree_ownership"] == "reused"
    assert captured["spawn_conversation_retired"] is False


def test_do_spawn_conveys_retirement_to_ordinary_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retirement facts remain available to the reservation-bound helper."""
    import argparse

    from agent_dispatch import ordinary_bridge

    captured = {}

    def fake_spawn_or_resume_worker(task: Any, **kwargs: Any) -> Any:
        captured.update(task)
        return {"mode": "acp", "session": "local-body:sid", "native_session_id": "native", "worktree": "wt-1"}

    monkeypatch.setattr(ordinary_bridge, "start", fake_spawn_or_resume_worker)
    args = argparse.Namespace(
        spawn_agent="task-worker", run_async=False, url=None, spawn_backend="bridge",
    )
    task = {
        "id": "t1",
        "spawn_reservation_key": "reservation",
        "_spawn_client": types.SimpleNamespace(get_reservation=lambda key: {"key": key}),
        "spawn_worktree": "wt-1",
        "spawn_worktree_ownership": "reused",
        "spawn_conversation_retired": True,
        "spawn_session_handle": None,
    }
    create_cli._do_spawn(args, task)
    assert captured["spawn_conversation_retired"] is True


def test_parser_worktree_status() -> None:
    args = build_parser().parse_args(["worktree-status"])
    assert args.command == "worktree-status"


def test_parser_suspended_lifecycle_verbs() -> None:
    suspend = build_parser().parse_args(
        ["suspend", "task-1", "worker-1", "--reason", "waiting"]
    )
    assert suspend.command == "suspend"
    assert suspend.reason == "waiting"
    assert suspend.cooldown_seconds is None
    assert suspend.no_cooldown is False
    suspend_cooldown = build_parser().parse_args(
        [
            "suspend", "task-1", "worker-1", "--reason", "waiting",
            "--cooldown-seconds", "30",
        ]
    )
    assert suspend_cooldown.cooldown_seconds == 30.0
    suspend_no_cooldown = build_parser().parse_args(
        ["suspend", "task-1", "worker-1", "--reason", "waiting", "--no-cooldown"]
    )
    assert suspend_no_cooldown.no_cooldown is True
    resume = build_parser().parse_args(
        ["resume", "task-1", "worker-1", "--no-wake"]
    )
    assert resume.command == "resume"
    assert resume.wake is False
    release = build_parser().parse_args(
        ["release", "task-1", "worker-1", "--reason", "replace it"]
    )
    assert release.command == "release"
    assert release.reason == "replace it"


def test_cmd_suspend_forwards_cooldown_kwargs_when_given(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__ as m

    class FakeClient:
        def __init__(self) -> None:
            self.suspend_kwargs: dict[str, Any] = {}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def suspend(self, task_id: Any, worker_id: Any, *, reason: Any, **kwargs: Any) -> Any:
            self.suspend_kwargs = kwargs
            return {"id": task_id, "owner": worker_id, "status": "suspended", "reason": reason}

    fake = FakeClient()
    monkeypatch.setattr(m, "_resolve_owner", lambda args, *, verb: "m/wt-1")
    monkeypatch.setattr(m, "_client", lambda _args: fake)

    args = build_parser().parse_args(["suspend", "task-1", "--reason", "waiting"])
    assert args.func(args) == 0
    assert fake.suspend_kwargs == {}
    capsys.readouterr()

    args = build_parser().parse_args(
        ["suspend", "task-1", "--reason", "waiting", "--cooldown-seconds", "45"]
    )
    assert args.func(args) == 0
    assert fake.suspend_kwargs == {"cooldown_seconds": 45.0}
    capsys.readouterr()

    args = build_parser().parse_args(
        ["suspend", "task-1", "--reason", "waiting", "--no-cooldown"]
    )
    assert args.func(args) == 0
    assert fake.suspend_kwargs == {"cooldown_seconds": None}


def test_cmd_suspend_rejects_conflicting_cooldown_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as m

    monkeypatch.setattr(m, "_resolve_owner", lambda args, *, verb: "m/wt-1")
    args = build_parser().parse_args(
        [
            "suspend", "task-1", "--reason", "waiting",
            "--cooldown-seconds", "10", "--no-cooldown",
        ]
    )
    assert args.func(args) == 2
    wakes = build_parser().parse_args(["wakes", "task-1"])
    assert wakes.command == "wakes"
    assert wakes.task_id == "task-1"


def test_parser_steer_take_all() -> None:
    args = build_parser().parse_args(["steer", "take", "task-1", "--all"])
    assert args.all_pending is True


def test_parser_claimant() -> None:
    args = build_parser().parse_args(["claimant", "task-123"])
    assert args.command == "claimant"
    assert args.task_id == "task-123"


def test_parser_find_by_session() -> None:
    args = build_parser().parse_args(["find-by-session", "sess-abc"])
    assert args.command == "find-by-session"
    assert args.session_id == "sess-abc"


def test_find_by_session_forwards_to_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """find-by-session is a _simple() handler: it forwards the session id to
    client.tasks_for_session and emits the result verbatim."""
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def tasks_for_session(self, session_id: Any) -> Any:
            assert session_id == "sess-shared"
            return [
                {"task_id": "t2", "worktree_id": "wt-2", "machine": "m2",
                 "attached_at": 2000.0, "detached_at": None, "detach_reason": None},
                {"task_id": "t1", "worktree_id": "wt-1", "machine": "m1",
                 "attached_at": 1000.0, "detached_at": 1500.0, "detach_reason": "reset"},
            ]

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    handler = shared_cli._simple("tasks_for_session", "session_id")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = handler(argparse.Namespace(session_id="sess-shared"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert [entry["task_id"] for entry in out] == ["t2", "t1"]
    assert out[0]["worktree_id"] == "wt-2"


def test_split_owner() -> None:
    from agent_dispatch.shared_cli import _split_owner

    assert _split_owner("anomalous-potato/wt-abc") == ("anomalous-potato", "wt-abc")
    assert _split_owner(None) == (None, None)
    assert _split_owner("") == (None, None)
    # No slash -> treat the whole value as the machine, worktree unknown.
    assert _split_owner("bare") == ("bare", None)
    # A worktree id may itself contain slashes; only the first split is the
    # machine boundary.
    assert _split_owner("m/a/b") == ("m", "a/b")


def test_claimant_reports_owner_when_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> Any:
            return {
                "id": task_id, "status": "started",
                "owner": "anomalous-potato/wt-abc",
                "owner_session_id": "sess-9", "repo": "r",
                "target_worktree": "wt-pin", "target_machine": "m2",
            }

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claimant(argparse.Namespace(task_id="t1"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out["claimed"] is True
    assert out["machine"] == "anomalous-potato" and out["worktree"] == "wt-abc"
    assert out["worker_id"] == "anomalous-potato/wt-abc"
    assert out["resolved_from"] == "owner"
    assert out["owner_session_id"] == "sess-9"


def test_claimant_falls_back_to_target_when_unclaimed(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> Any:
            return {
                "id": task_id, "status": "queued", "owner": None,
                "target_worktree": "wt-pin", "target_machine": "m2", "repo": "r",
            }

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claimant(argparse.Namespace(task_id="t2"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out["claimed"] is False
    assert out["machine"] == "m2" and out["worktree"] == "wt-pin"
    assert out["resolved_from"] == "target"
    assert out["worker_id"] is None


# ── claim-status (claim-provider-pattern effort: dispatch-task: callback) ────

def test_claim_status_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> Any:
            return {"id": task_id, "status": "started", "owner": "m/wt-abc"}

    captured = {}

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        captured.update(kw)
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t1"))
    assert rc == 0
    assert captured.get("ensure") is False  # never pay coordinator lazy-startup within the callback budget
    out = json.loads(buf.getvalue())
    assert out == {"exists": True, "state": "started", "detail": "m/wt-abc"}


def test_claim_status_prefers_run_waiter_command_over_bare_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-10-05: a suspended task has no `owner` (no live session), which
    previously left `detail` blank -- giving a claims-ledger reader (e.g.
    `agent-worktrees claims show`) no insight into *why* the worktree still
    carries this claim. When an active `run --detach` waiter is attached to
    the task (as the coordinator's `/tasks/{id}` now does), `detail` must
    show the exact blocking-wait command instead."""
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> Any:
            return {
                "id": task_id,
                "status": "suspended",
                "owner": None,
                "run_waiter": {
                    "command": ["agent-worktrees", "pr-watch", "wait", "o/r", "570"],
                },
            }

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t1"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out == {
        "exists": True,
        "state": "suspended",
        "detail": "waiting: agent-worktrees pr-watch wait o/r 570",
    }


def test_claim_status_falls_back_to_owner_without_a_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> Any:
            return {"id": task_id, "status": "started", "owner": "m/wt-abc",
                     "run_waiter": None}

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t1"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out == {"exists": True, "state": "started", "detail": "m/wt-abc"}


def test_claim_status_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import contextlib
    import io
    import json

    from agent_dispatch import __main__
    from agent_dispatch.client import DispatchError

    class _FakeClient:
        def get(self, task_id: Any) -> None:
            raise DispatchError(404, "no such task")

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t404"))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out == {"exists": False, "detail": "no such task"}


def test_claim_status_coordinator_error_is_not_false_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-404 DispatchError (auth/5xx) must exit non-zero -- never a
    false ``exists: false`` that could make a live claim look reclaimable."""
    import argparse
    import contextlib
    import io

    from agent_dispatch import __main__
    from agent_dispatch.client import DispatchError

    class _FakeClient:
        def get(self, task_id: Any) -> None:
            raise DispatchError(500, "coordinator exploded")

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t500"))
    assert rc != 0
    assert buf.getvalue() == ""


def test_claim_status_transport_error_is_not_false_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import contextlib
    import io

    from agent_dispatch import __main__

    class _FakeClient:
        def get(self, task_id: Any) -> None:
            raise ConnectionError("coordinator unreachable")

    @contextlib.contextmanager
    def _fake_client(args: Any, **kw: Any) -> Any:
        yield _FakeClient()

    monkeypatch.setattr(__main__, "_client", _fake_client)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = task_lifecycle_cli._cmd_claim_status(argparse.Namespace(task_id="t-unreachable"))
    assert rc != 0
    assert buf.getvalue() == ""


def test_identity_flags_take_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    from agent_dispatch import __main__, identity

    # If both flags are present, no resolution subprocess is attempted.
    def boom() -> None:
        raise AssertionError("resolve_identity should not be called when both flags given")

    monkeypatch.setattr(identity, "resolve_identity", boom)
    args = argparse.Namespace(machine="m1", worktree="w1")
    assert __main__._identity(args) == ("m1", "w1")


def test_identity_falls_back_to_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    from agent_dispatch import __main__, identity

    monkeypatch.setattr(identity, "resolve_identity", lambda: ("host-a", "wt-7"))
    args = argparse.Namespace(machine=None, worktree=None)
    assert __main__._identity(args) == ("host-a", "wt-7")


def test_parser_inbox_defaults() -> None:
    args = build_parser().parse_args(["inbox"])
    assert args.command == "inbox"
    assert args.status == "proposed"
    assert args.machine is None
    assert args.limit == 200


def test_parser_inbox_flags() -> None:
    args = build_parser().parse_args(
        ["inbox", "--machine", "host-a", "--status", "proposed,queued", "--limit", "5"]
    )
    assert args.machine == "host-a"
    assert args.status == "proposed,queued"
    assert args.limit == 5


def test_parser_inbox_awaiting_steer_flag() -> None:
    args = build_parser().parse_args(["inbox", "--awaiting-steer"])
    assert args.awaiting_steer is True
    # Default off.
    assert build_parser().parse_args(["inbox"]).awaiting_steer is False


class _FakeClient:
    """A stand-in DispatchClient capturing the params passed to ``list``."""

    def __init__(self, tasks: Any) -> None:
        self._tasks = tasks
        self.calls: list[dict[str, Any]] = []

    def list(self, **params: Any) -> Any:
        self.calls.append(params)
        return list(self._tasks)

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def test_inbox_scopes_cross_lane_to_this_machine(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from agent_dispatch import __main__, identity

    tasks = [
        {"id": "t1", "target_machine": "host-a", "status": "proposed"},
        {"id": "t2", "target_machine": None, "status": "proposed"},
        {"id": "t3", "target_machine": "host-b", "status": "proposed"},
    ]
    fake = _FakeClient(tasks)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_machine", lambda: "host-a")

    args = build_parser().parse_args(["inbox"])
    rc = args.func(args)
    assert rc == 0

    # Cross-lane query: repo is None (all lanes), status defaulted to proposed.
    assert fake.calls == [{"repo": None, "status": "proposed", "label": None, "limit": 200,
                           "category": "work"}]

    emitted = json.loads(capsys.readouterr().out)
    ids = {t["id"] for t in emitted}
    # host-a match + machine-agnostic kept; host-b dropped.
    assert ids == {"t1", "t2"}


def test_inbox_requires_a_machine(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity

    monkeypatch.setattr(__main__, "_client", lambda args: _FakeClient([]))
    monkeypatch.setattr(identity, "resolve_machine", lambda: None)

    args = build_parser().parse_args(["inbox"])
    assert args.func(args) == 2
    assert "could not resolve this machine" in capsys.readouterr().err


def test_inbox_awaiting_steer_surfaces_proposed_plus_awaiting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from agent_dispatch import __main__, identity

    tasks = [
        {"id": "p1", "target_machine": "host-a", "status": "proposed",
         "awaiting_steer": False},
        {"id": "c1", "target_machine": "host-a", "status": "claimed",
         "awaiting_steer": True},   # blocked on steering -> kept
        {"id": "s1", "target_machine": None, "status": "started",
         "awaiting_steer": False},  # owned, not awaiting -> dropped
        {"id": "z1", "target_machine": "host-a", "status": "suspended",
         "awaiting_steer": True},   # dormant but awaiting -> kept
        {"id": "c2", "target_machine": "host-b", "status": "claimed",
         "awaiting_steer": True},   # awaiting but other machine -> dropped
    ]
    fake = _FakeClient(tasks)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_machine", lambda: "host-a")

    args = build_parser().parse_args(["inbox", "--awaiting-steer"])
    assert args.func(args) == 0

    # The fetch widens to the owned states (a card-blocked task is claimed/
    # started/suspended, not a filterable "held").
    assert fake.calls == [
        {
            "repo": None,
            "status": "proposed,claimed,started,suspended",
            "label": None,
            "limit": 200,
            "category": "work",
        }
    ]
    emitted = json.loads(capsys.readouterr().out)
    ids = {t["id"] for t in emitted}
    # Pickable proposed (p1) + awaiting-steer on this machine (c1); the owned-but-
    # not-awaiting started task (s1) and the other machine's awaiting task (c2)
    # are dropped.
    assert ids == {"p1", "c1", "z1"}


# -- Deferred-completion pickup (takeover) + complete owner auto-resolution ---


def test_parser_complete_owner_optional() -> None:
    # Both `complete <id>` and `complete <id> <owner>` parse.
    a = build_parser().parse_args(["complete", "t1"])
    assert a.task_id == "t1" and a.worker_id is None
    b = build_parser().parse_args(["complete", "t1", "m/wt", "--result-ref", "pr/9"])
    assert b.worker_id == "m/wt" and b.result_ref == "pr/9"
    c = build_parser().parse_args(
        ["complete", "t1", "m/wt", "--result-json", '{"ok":true}']
    )
    assert c.result_json == '{"ok":true}' and c.result_file is None


def test_parser_complete_result_inputs_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "complete",
                "t1",
                "--result-json",
                "{}",
                "--result-file",
                "result.json",
            ]
        )


def test_parser_start_owner_optional() -> None:
    # Both `start <id>` and `start <id> <owner>` parse (worktree-identity symmetry).
    a = build_parser().parse_args(["start", "t1"])
    assert a.task_id == "t1" and a.worker_id is None
    b = build_parser().parse_args(["start", "t1", "m/wt"])
    assert b.worker_id == "m/wt"


def test_parser_yield_owner_optional() -> None:
    a = build_parser().parse_args(["yield", "t1", "--note", "blocked"])
    assert a.task_id == "t1" and a.worker_id is None and a.note == "blocked"
    b = build_parser().parse_args(["yield", "t1", "m/wt"])
    assert b.worker_id == "m/wt"


def test_parser_yield_exclude_self_and_deprecated_alias() -> None:
    """`--exclude-self` is the clear name; `--not-me` stays a back-compat alias."""
    a = build_parser().parse_args(["yield", "t1", "--exclude-self", "worktree"])
    assert a.exclude_self == "worktree"
    b = build_parser().parse_args(["yield", "t1", "--not-me", "machine"])
    assert b.exclude_self == "machine"


def test_yield_exclude_self_appends_scoped_exclusion(monkeypatch: pytest.MonkeyPatch) -> None:
    """`yield --exclude-self worktree` translates to a worktree-scoped exclusion."""
    from agent_dispatch import __main__, identity

    seen: dict[str, Any] = {}

    class _C:
        def yield_task(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            note: Any = None,
            exclude: Any = None,
        ) -> Any:
            seen.update(task_id=task_id, worker_id=worker_id, note=note, exclude=exclude)
            return {"id": task_id, "status": "queued"}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))

    args = build_parser().parse_args(["yield", "t1", "--exclude-self", "worktree"])
    args.func(args)
    assert seen["exclude"] == "worktree:wt-7"


def test_abandon_duplicate_of_implies_permit_and_records_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`abandon --duplicate-of REF` self-permits and folds the dedup ref into the reason."""
    from agent_dispatch import __main__

    seen: dict[str, Any] = {}

    class _C:
        def get(self, task_id: Any) -> Any:
            return {"id": task_id, "spawn_reservation": None}

        def abandon(
            self,
            task_id: Any,
            *,
            worker_id: Any = None,
            permitted: Any = False,
            reason: Any = None,
            expected_status: Any = None,
        ) -> Any:
            seen.update(task_id=task_id, worker_id=worker_id, permitted=permitted, reason=reason)
            return {"id": task_id, "status": "abandoned"}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["abandon", "t1", "--duplicate-of", "pr/42"])
    args.func(args)
    assert seen["permitted"] is True
    assert "duplicate of pr/42" in seen["reason"]


def test_pause_and_unpause_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen = {}

    class _C:
        def set_hold(
            self,
            task_id: Any,
            *,
            reason: Any,
            actor: Any,
            expected_status: Any = None,
        ) -> Any:
            seen["set_hold"] = dict(
                task_id=task_id, reason=reason, actor=actor, expected_status=expected_status
            )
            return {"id": task_id, "hold_reason": reason}

        def clear_hold(
            self,
            task_id: Any,
            *,
            actor: Any = None,
            expected_status: Any = None,
        ) -> Any:
            seen["clear_hold"] = dict(
                task_id=task_id, actor=actor, expected_status=expected_status
            )
            return {"id": task_id, "hold_reason": None}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(__main__, "_owner_from_identity", lambda args: None)

    pause_args = build_parser().parse_args(
        ["pause", "t1", "--reason", "waiting on review", "--actor", "alice"]
    )
    assert pause_args.func(pause_args) == 0
    assert seen["set_hold"] == {
        "task_id": "t1", "reason": "waiting on review", "actor": "alice",
        "expected_status": None,
    }

    unpause_args = build_parser().parse_args(
        ["unpause", "t1", "--actor", "bob", "--expected-status", "started"]
    )
    assert unpause_args.func(unpause_args) == 0
    assert seen["clear_hold"] == {
        "task_id": "t1", "actor": "bob", "expected_status": "started",
    }


def test_unexclude_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen = {}

    class _C:
        def clear_exclude(
            self,
            task_id: Any,
            *,
            exclude: Any = None,
            actor: Any = None,
            expected_status: Any = None,
        ) -> Any:
            seen["clear_exclude"] = dict(
                task_id=task_id, exclude=exclude, actor=actor, expected_status=expected_status
            )
            return {"id": task_id, "excludes": []}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(__main__, "_owner_from_identity", lambda args: None)

    args = build_parser().parse_args(
        ["unexclude", "t1", "--exclude", "machine:example-host", "--actor", "alice"]
    )
    assert args.func(args) == 0
    assert seen["clear_exclude"] == {
        "task_id": "t1",
        "exclude": "machine:example-host",
        "actor": "alice",
        "expected_status": None,
    }

    # Omitting --exclude clears every exclusion on the task.
    args = build_parser().parse_args(["unexclude", "t1", "--actor", "alice"])
    assert args.func(args) == 0
    assert seen["clear_exclude"]["exclude"] is None


def test_pause_defaults_actor_to_resolved_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen = {}

    class _C:
        def set_hold(
            self,
            task_id: Any,
            *,
            reason: Any,
            actor: Any,
            expected_status: Any = None,
        ) -> Any:
            seen["actor"] = actor
            return {"id": task_id, "hold_reason": reason}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(__main__, "_owner_from_identity", lambda args: "m/wt")

    args = build_parser().parse_args(["pause", "t1", "--reason", "waiting"])
    args.func(args)
    assert seen["actor"] == "m/wt"


def test_embody_interactive_cli_runs_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen: dict[str, Any] = {}

    def fake_launch(
        client: Any,
        task_id: Any,
        *,
        machine: Any,
        project: Any = None,
        **kwargs: Any,
    ) -> Any:
        seen.update(task_id=task_id, machine=machine, project=project)
        return {"task_id": task_id, "worktree": "wt-1", "session": "s1"}

    monkeypatch.setattr(
        "agent_dispatch.interactive_embody.launch_interactive_embodiment", fake_launch
    )
    monkeypatch.setattr("agent_dispatch.identity.resolve_machine", lambda: "m1")

    class _C:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["embody", "t1", "--interactive"])
    assert args.func(args) == 0
    assert seen == {"task_id": "t1", "machine": "m1", "project": None}


def test_embody_interactive_cli_reports_transaction_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__
    from agent_dispatch.interactive_embody import InteractiveEmbodimentError

    def fake_launch(*_a: Any, **_k: Any) -> None:
        raise InteractiveEmbodimentError("task t1 is started; not eligible")

    monkeypatch.setattr(
        "agent_dispatch.interactive_embody.launch_interactive_embodiment", fake_launch
    )
    monkeypatch.setattr("agent_dispatch.identity.resolve_machine", lambda: "m1")

    class _C:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["embody", "t1", "--interactive"])
    assert args.func(args) == 1
    assert "not eligible" in capsys.readouterr().err


def test_embody_interactive_cli_requires_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_dispatch.identity.resolve_machine", lambda: None)

    args = build_parser().parse_args(["embody", "t1", "--interactive"])
    assert args.func(args) == 2


def test_force_stop_cli_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen: dict[str, Any] = {}

    def fake_force_stop(client: Any, task_id: Any, *, local_machine: Any, actor: Any) -> Any:
        seen.update(task_id=task_id, local_machine=local_machine, actor=actor)
        return {"task_id": task_id, "session_stopped": True}

    monkeypatch.setattr("agent_dispatch.force_stop.force_stop", fake_force_stop)
    monkeypatch.setattr("agent_dispatch.identity.resolve_machine", lambda: "m1")

    class _C:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["force-stop", "t1", "--actor", "alice"])
    assert args.func(args) == 0
    assert seen == {"task_id": "t1", "local_machine": "m1", "actor": "alice"}


def test_force_stop_cli_reports_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__
    from agent_dispatch.force_stop import ForceStopError

    def fake_force_stop(*_a: Any, **_k: Any) -> None:
        raise ForceStopError("task t1 is queued; force-stop requires started")

    monkeypatch.setattr("agent_dispatch.force_stop.force_stop", fake_force_stop)
    monkeypatch.setattr("agent_dispatch.identity.resolve_machine", lambda: "m1")

    class _C:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["force-stop", "t1"])
    assert args.func(args) == 1
    assert "requires started" in capsys.readouterr().err


def test_reset_cli_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__

    seen: dict[str, Any] = {}

    class _C:
        def reset(self, task_id: Any, *, reason: Any = None, expected_status: Any = None) -> Any:
            seen.update(task_id=task_id, reason=reason, expected_status=expected_status)
            return {"id": task_id, "status": "proposed"}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())

    args = build_parser().parse_args(["reset", "t1", "--reason", "not like this"])
    assert args.func(args) == 0
    assert seen == {"task_id": "t1", "reason": "not like this", "expected_status": None}


def test_reset_cli_rejects_unsupported_target() -> None:
    args = build_parser().parse_args(["reset", "t1", "--to", "started"])
    assert args.func(args) == 2


def test_parser_progress_owner_optional_and_fields() -> None:
    a = build_parser().parse_args(
        ["progress", "t1", "--phase", "impl", "--summary", "did the thing"]
    )
    assert a.task_id == "t1" and a.worker_id is None
    assert a.phase == "impl" and a.summary == "did the thing"
    b = build_parser().parse_args(
        ["progress", "t1", "m/wt", "--summary", "s", "--pr", "pr/9", "--blocker", "b"]
    )
    assert b.worker_id == "m/wt" and b.pr == "pr/9" and b.blocker == "b"


def test_progress_resolves_owner_from_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """`progress <id>` (no owner) resolves owner = machine/worktree from CWD."""
    from agent_dispatch import __main__, identity

    seen: dict[str, Any] = {}

    class _C:
        def progress(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            phase: Any = "",
            summary: Any,
            blocker: Any = None,
            pr: Any = None,
        ) -> Any:
            seen.update(
                task_id=task_id, worker_id=worker_id, phase=phase,
                summary=summary, blocker=blocker, pr=pr,
            )
            return {"id": task_id, "status": "started", "owner": worker_id}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))

    args = build_parser().parse_args(
        ["progress", "T5", "--phase", "impl", "--summary", "wired it", "--pr", "pr/1"]
    )
    assert args.func(args) == 0
    assert seen == {
        "task_id": "T5", "worker_id": "anomalous-potato/wt-7", "phase": "impl",
        "summary": "wired it", "blocker": None, "pr": "pr/1",
    }


def test_start_resolves_owner_from_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """`start <id>` (no owner) resolves owner = machine/worktree from CWD."""
    from agent_dispatch import __main__, identity

    seen = {}

    class _C:
        def start(self, task_id: Any, owner: Any) -> Any:
            seen["task_id"] = task_id
            seen["owner"] = owner
            return {"id": task_id, "status": "started", "owner": owner}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))

    args = build_parser().parse_args(["start", "T5"])
    assert args.func(args) == 0
    assert seen == {"task_id": "T5", "owner": "anomalous-potato/wt-7"}


def test_yield_resolves_owner_from_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """`yield <id>` (no owner) resolves owner = machine/worktree from CWD."""
    from agent_dispatch import __main__, identity

    seen = {}

    class _C:
        def yield_task(
            self,
            task_id: Any,
            owner: Any,
            *,
            note: Any = None,
            exclude: Any = None,
        ) -> Any:
            seen["task_id"] = task_id
            seen["owner"] = owner
            seen["note"] = note
            seen["exclude"] = exclude
            return {"id": task_id, "status": "queued", "owner": owner}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))

    args = build_parser().parse_args(["yield", "T5", "--note", "blocked"])
    assert args.func(args) == 0
    assert seen == {
        "task_id": "T5", "owner": "anomalous-potato/wt-7", "note": "blocked", "exclude": None,
    }


def test_start_without_identity_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`start <id>` with no owner and no resolvable identity fails cleanly."""
    from agent_dispatch import identity

    monkeypatch.setattr(identity, "resolve_identity", lambda: (None, None))
    args = build_parser().parse_args(["start", "T5"])
    assert args.func(args) == 2
    assert "could not resolve the owner for start" in capsys.readouterr().err


def test_parser_consume_defer_complete_flag() -> None:
    a = build_parser().parse_args(["consume", "t9"])
    assert a.defer_complete is False
    b = build_parser().parse_args(["consume", "t9", "--defer-complete"])
    assert b.defer_complete is True


# -- serve bind-host resolution (coordinator inversion) ---------------------


def _serve_args(**kw: Any) -> argparse.Namespace:
    import argparse

    base = dict(host=None, port=None, db=None, token=None)
    base.update(kw)
    return argparse.Namespace(**base)


def test_resolve_serve_host_explicit_flag_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch.config import load_config

    monkeypatch.setattr(sys, "platform", "win32")
    host = coordinator_cli._resolve_serve_host(_serve_args(host="0.0.0.0"), load_config())  # noqa: S104
    assert host == "0.0.0.0"  # noqa: S104 -- operator explicitly asked for it


def test_resolve_serve_host_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import config

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("AGENT_DISPATCH_HOST", "172.19.240.1")
    base = config.load_config()  # picks up the env host
    assert coordinator_cli._resolve_serve_host(_serve_args(), base) == "172.19.240.1"


def test_resolve_serve_host_windows_resolves_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import config

    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("agent_dispatch.netinfo.resolve_bind_host", lambda: "172.19.240.9")
    host = coordinator_cli._resolve_serve_host(_serve_args(), config.load_config())
    assert host == "172.19.240.9"


def test_resolve_serve_host_linux_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import config

    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    base = config.load_config()
    assert coordinator_cli._resolve_serve_host(_serve_args(), base) == base.host


def test_complete_resolves_owner_from_identity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`complete <id>` (no owner) resolves owner = machine/worktree from CWD."""
    from agent_dispatch import __main__, identity

    completed = {}

    class _C:
        def complete(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            result_ref: Any = None,
            result: Any = None,
        ) -> Any:
            completed["task_id"] = task_id
            completed["worker_id"] = worker_id
            completed["result_ref"] = result_ref
            completed["result"] = result
            return {"id": task_id, "status": "submitted", "owner": worker_id}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))

    args = build_parser().parse_args(["complete", "T5"])
    assert args.func(args) == 0
    assert completed == {
        "task_id": "T5",
        "worker_id": "anomalous-potato/wt-7",
        "result_ref": None,
        "result": None,
    }


def test_complete_reads_structured_result_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__

    result_path = tmp_path / "result.json"
    result_path.write_text('{"checks":[{"name":"unit","passed":true}]}', encoding="utf-8")
    completed: dict[str, Any] = {}

    class _C:
        def complete(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            result_ref: Any = None,
            result: Any = None,
        ) -> Any:
            completed.update(
                task_id=task_id,
                worker_id=worker_id,
                result_ref=result_ref,
                result=result,
            )
            return {"id": task_id, "status": "submitted", "result": result}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    args = build_parser().parse_args(
        [
            "complete",
            "T6",
            "worker-1",
            "--result-ref",
            "artifact/6",
            "--result-file",
            str(result_path),
        ]
    )

    assert args.func(args) == 0
    assert completed == {
        "task_id": "T6",
        "worker_id": "worker-1",
        "result_ref": "artifact/6",
        "result": {"checks": [{"name": "unit", "passed": True}]},
    }


def test_complete_reads_utf8_bom_result_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agent_dispatch import __main__

    result_path = tmp_path / "result.json"
    result_path.write_bytes(
        b"\xef\xbb\xbf" + b'{"checks":[{"name":"unit","passed":true}]}'
    )
    completed = {}

    class _C:
        def complete(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            result_ref: Any = None,
            result: Any = None,
        ) -> Any:
            completed["result"] = result
            return {"id": task_id, "status": "submitted", "result": result}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    args = build_parser().parse_args(
        ["complete", "T6", "worker-1", "--result-file", str(result_path)]
    )

    assert args.func(args) == 0
    assert completed["result"] == {
        "checks": [{"name": "unit", "passed": True}]
    }


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        (
            ["complete", "T6", "worker-1", "--result-json", '\ufeff{"ok":true}'],
            None,
        ),
        (
            ["complete", "T6", "worker-1", "--result-file", "-"],
            io.TextIOWrapper(
                io.BytesIO(b"\xef\xbb\xbf" + b'{"ok":true}'),
                encoding="utf-8",
            ),
        ),
    ],
)
def test_complete_accepts_utf8_bom_from_inline_and_windows_style_stdin(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], stdin: Any
) -> None:
    from agent_dispatch import __main__

    completed = {}

    class _C:
        def complete(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            result_ref: Any = None,
            result: Any = None,
        ) -> Any:
            completed["result"] = result
            return {"id": task_id, "status": "submitted", "result": result}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", stdin)
    args = build_parser().parse_args(argv)

    assert args.func(args) == 0
    assert completed["result"] == {"ok": True}


def test_complete_rejects_oversized_result_file_before_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__
    from agent_dispatch.queue_common import DEFAULT_RESULT_MAX_BYTES

    result_path = tmp_path / "result.json"
    result_path.write_text(
        '{"data":"' + ("x" * DEFAULT_RESULT_MAX_BYTES) + '"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        __main__,
        "_client",
        lambda args: (_ for _ in ()).throw(AssertionError("client must not open")),
    )
    args = build_parser().parse_args(
        ["complete", "T6", "worker-1", "--result-file", str(result_path)]
    )

    assert args.func(args) == 2
    assert "result exceeds the 65536-byte encoded limit" in capsys.readouterr().err


def test_complete_prechecks_canonical_not_raw_result_file_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agent_dispatch import __main__
    from agent_dispatch.queue_common import DEFAULT_RESULT_MAX_BYTES

    result_path = tmp_path / "result.json"
    result_path.write_text(
        (" " * (DEFAULT_RESULT_MAX_BYTES + 1)) + '{"ok":true}',
        encoding="utf-8",
    )
    completed = {}

    class _C:
        def complete(
            self,
            task_id: Any,
            worker_id: Any,
            *,
            result_ref: Any = None,
            result: Any = None,
        ) -> Any:
            completed["result"] = result
            return {"id": task_id, "status": "submitted", "result": result}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    args = build_parser().parse_args(
        ["complete", "T6", "worker-1", "--result-file", str(result_path)]
    )

    assert args.func(args) == 0
    assert completed["result"] == {"ok": True}


@pytest.mark.parametrize("raw", ["null", '"{\\"ok\\":true}"', "7"])
def test_complete_rejects_non_structured_json_before_http(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: Any
) -> None:
    from agent_dispatch import __main__

    monkeypatch.setattr(
        __main__,
        "_client",
        lambda args: (_ for _ in ()).throw(AssertionError("client must not open")),
    )
    args = build_parser().parse_args(
        ["complete", "T7", "worker-1", "--result-json", raw]
    )

    assert args.func(args) == 2
    assert "result must be a JSON object or array" in capsys.readouterr().err


def test_complete_rejects_invalid_result_json_before_http(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__

    monkeypatch.setattr(
        __main__,
        "_client",
        lambda args: (_ for _ in ()).throw(AssertionError("client must not open")),
    )
    args = build_parser().parse_args(
        ["complete", "T7", "worker-1", "--result-json", "{bad"]
    )

    assert args.func(args) == 2
    assert "invalid result: not valid JSON" in capsys.readouterr().err


def test_result_command_retrieves_envelope_and_raw(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__

    class _C:
        def result(self, task_id: Any) -> Any:
            return {
                "task_id": task_id,
                "ref": "artifact/7",
                "result": {"ok": True},
            }

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    args = build_parser().parse_args(["result", "T7", "--raw"])

    assert args.func(args) == 0
    assert capsys.readouterr().out == '{"ok": true}\n'


def test_claim_positional_is_the_task(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`claim <id>` targets THAT task (positional == task id), not the worker."""
    from agent_dispatch import __main__, identity

    seen = {}

    class _C:
        def claim(self, **kw: Any) -> Any:
            seen.update(kw)
            return {"id": kw.get("task_id"), "owner": "m/wt", "status": "claimed"}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))

    args = build_parser().parse_args(["claim", "abc123"])
    assert args.func(args) == 0
    assert seen["task_id"] == "abc123"
    assert seen["worker_id"] is None  # owner resolves from CWD, not the positional
    assert seen["repo"] == "repo"
    assert seen["all_repos"] is False


def test_claim_all_repos_uses_explicit_administrative_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity

    seen = {}

    class _C:
        def claim(self, **kwargs: Any) -> Any:
            seen.update(kwargs)
            return {"id": "abc123", "status": "claimed"}

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(__main__, "_client", lambda args: _C())
    monkeypatch.setattr(
        __main__,
        "_scope_repo",
        lambda args: (_ for _ in ()).throw(AssertionError("must not resolve repo")),
    )
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))

    args = build_parser().parse_args(["claim", "abc123", "--all-repos"])
    assert args.func(args) == 0
    assert seen["repo"] is None
    assert seen["all_repos"] is True
    capsys.readouterr()


def test_claim_conflicting_task_ids_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A positional task id that disagrees with --task is refused (exit 2)."""
    from agent_dispatch import __main__

    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")
    args = build_parser().parse_args(["claim", "aaa", "--task", "bbb"])
    assert args.func(args) == 2
    assert "conflicting task ids" in capsys.readouterr().err


class _PickupClient:
    """A fake client tracking the consume lifecycle transitions.

    ``claim_error``/``start_error``/``complete_error``/``resume_error`` make
    the corresponding method raise that :class:`DispatchError` instead of
    transitioning, to exercise the post-failure handling (the exact bug
    class this covers: a swallowed DispatchError must never read back as a
    successful consume). ``owner_after_claim_failure`` controls what the
    *second* ``get()`` call (the post-failure re-check) reports -- set it to
    simulate a legitimate concurrent claimant having already won the race.
    """

    def __init__(
        self,
        status: Any = "queued",
        *,
        owner: Any = None,
        owner_session_id: Any = None,
        generation: Any = 0,
        labels: Any = None,
        source: Any = None,
        claim_error: Exception | None = None,
        start_error: Exception | None = None,
        complete_error: Exception | None = None,
        resume_error: Exception | None = None,
        owner_after_claim_failure: str | None = None,
        empty_claim: bool = False,
        status_after_claim_failure: str | None = None,
        bind_owner_session_error: Exception | None = None,
    ) -> None:
        self.status = status
        self.owner = owner
        self.owner_session_id = owner_session_id
        self.generation = generation
        self.labels = labels
        self.source = source
        self.transitions: list[str] = []
        self.resume_kwargs: dict[str, Any] = {}
        self.bind_owner_session_kwargs: dict[str, Any] = {}
        self.bind_owner_session_error = bind_owner_session_error
        self.claim_error = claim_error
        self.start_error = start_error
        self.complete_error = complete_error
        self.resume_error = resume_error
        self.owner_after_claim_failure = owner_after_claim_failure
        self.empty_claim = empty_claim
        self.status_after_claim_failure = status_after_claim_failure
        self._get_calls = 0
        self.complete_kwargs: dict[str, Any] = {}

    def get(self, task_id: Any) -> Any:
        self._get_calls += 1
        owner = self.owner
        status = self.status
        if self._get_calls > 1:
            if self.owner_after_claim_failure is not None:
                owner = self.owner_after_claim_failure
            if self.status_after_claim_failure is not None:
                status = self.status_after_claim_failure
                owner = None  # baton-mode completion clears the owner
        return {
            "id": task_id,
            "status": status,
            "owner": owner,
            "owner_session_id": self.owner_session_id,
            "generation": self.generation,
            "labels": self.labels,
            "source": self.source,
        }

    def approve(self, task_id: Any) -> Any:
        self.transitions.append("approve")
        return {"id": task_id, "status": "queued"}

    def claim(self, **kw: Any) -> Any:
        self.transitions.append("claim")
        if self.claim_error is not None:
            raise self.claim_error
        if self.empty_claim:
            # DispatchClient.claim() can legitimately return None/ownerless
            # with a 200 (coordinator draining, task no longer claimable) --
            # no exception at all.
            return None
        return {
            "id": kw.get("task_id"),
            "owner": "m/wt",
            "status": "claimed",
            "generation": self.generation,
        }

    def bind_owner_session(
        self,
        task_id: Any,
        owner: Any,
        owner_session_id: Any,
        **kwargs: Any,
    ) -> Any:
        self.transitions.append("bind_owner_session")
        self.bind_owner_session_kwargs = {"owner_session_id": owner_session_id, **kwargs}
        if self.bind_owner_session_error is not None:
            raise self.bind_owner_session_error
        self.owner_session_id = owner_session_id
        return {"id": task_id, "owner": owner, "owner_session_id": owner_session_id}

    def start(self, task_id: Any, owner: Any) -> Any:
        self.transitions.append("start")
        if self.start_error is not None:
            raise self.start_error
        return {"id": task_id, "status": "started", "owner": owner}

    def resume(self, task_id: Any, owner: Any, **kwargs: Any) -> Any:
        self.transitions.append("resume")
        self.resume_kwargs = kwargs
        if self.resume_error is not None:
            raise self.resume_error
        return {"id": task_id, "status": "started", "owner": owner}

    def complete(self, task_id: Any, owner: Any, **kwargs: Any) -> Any:
        self.transitions.append("complete")
        self.complete_kwargs = kwargs
        if self.complete_error is not None:
            raise self.complete_error
        return {"id": task_id, "status": "submitted", "owner": owner}

    def payload(self, task_id: Any) -> Any:
        self.transitions.append("payload")
        return {"payload": "THE-ACTUAL-BRIEF-CONTENT"}

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: Any) -> None:
        return None


def test_consume_baton_completes_on_pickup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity

    # Isolated from any ambient real session identity: this test exercises
    # plain baton-mode completion, not the separate session-fencing feature
    # (covered by its own tests below) -- without this, running inside a
    # real Copilot session (COPILOT_AGENT_SESSION_ID set) inserts an extra
    # bind_owner_session transition this test never expects.
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    fake = _PickupClient("proposed")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    # Baton mode drives all the way to completed.
    assert fake.transitions == ["approve", "claim", "start", "complete", "payload"]
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out


def test_consume_defer_complete_stops_at_started(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity

    # See test_consume_baton_completes_on_pickup's comment -- isolates this
    # from ambient session-fencing, which this test doesn't exercise.
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    fake = _PickupClient("proposed")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1", "--defer-complete"])
    assert args.func(args) == 0
    # Deferred: take ownership + start, but NEVER complete -- the successor does.
    assert fake.transitions == ["approve", "claim", "start", "payload"]
    assert "complete" not in fake.transitions
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out


def test_consume_deferred_suspended_task_resumes_preserved_owner(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__, identity

    fake = _PickupClient(
        "suspended",
        owner="m/wt",
        owner_session_id="session-old",
        generation=4,
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1", "--defer-complete"])
    assert args.func(args) == 0
    assert fake.transitions == ["resume", "payload"]
    assert fake.resume_kwargs == {
        "wake": False,
        "adopt_session": True,
        "expected_owner_session_id": "session-old",
        "expected_generation": 4,
    }
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out


def test_consume_baton_completes_suspended_task_directly(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity

    fake = _PickupClient(
        "suspended",
        owner="m/wt",
        owner_session_id="session-old",
        generation=4,
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert fake.transitions == ["complete", "payload"]
    assert fake.complete_kwargs == {
        "result_ref": "consumed:wt",
        "expected_status": "suspended",
        "expected_owner_session_id": "session-old",
        "expected_generation": 4,
    }
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out


class _SpentHandoffClient:
    """A fake client whose task is an already-spent handoff baton."""

    def __init__(
        self,
        *,
        labels: Any = None,
        source: Any = None,
        status: Any = "submitted",
    ) -> None:
        self._task = {
            "id": "T1",
            "status": status,
            "owner": None,
            "labels": labels if labels is not None else ["handoff"],
            "source": source,
            "result_ref": "resumed:wt-9",
        }
        self.transitions: list[str] = []

    def get(self, task_id: Any) -> Any:
        return dict(self._task, id=task_id)

    def approve(self, task_id: Any) -> Any:
        self.transitions.append("approve")
        return self._task

    def claim(self, **kw: Any) -> Any:
        self.transitions.append("claim")
        return {"owner": "m/wt"}

    def start(self, task_id: Any, owner: Any) -> None:
        self.transitions.append("start")

    def complete(self, task_id: Any, owner: Any, *, result_ref: Any = None) -> None:
        self.transitions.append("complete")

    def payload(self, task_id: Any) -> Any:
        self.transitions.append("payload")
        return {"payload": "PAYLOAD-XYZZY"}

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: Any) -> None:
        return None


def test_consume_completed_handoff_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A spent (completed) handoff baton is refused with exit 3, never replayed --
    so a re-seeded live-cutover successor does not redo finished work."""
    from agent_dispatch import __main__, identity

    fake = _SpentHandoffClient(labels=["handoff"])
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    out = capsys.readouterr().out
    # STOP notice replaces the brief; no lifecycle transitions or payload read.
    assert "already spent" in out
    assert "PAYLOAD-XYZZY" not in out
    assert fake.transitions == []


def test_consume_completed_handoff_by_source_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The handoff is recognized by source=context-handoff too (no label)."""
    from agent_dispatch import __main__, identity

    fake = _SpentHandoffClient(labels=[], source="context-handoff")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1", "--defer-complete"])
    assert args.func(args) == 3
    assert "already spent" in capsys.readouterr().out
    assert fake.transitions == []


def test_consume_completed_non_handoff_still_prints_payload(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The debounce is scoped to handoffs: a completed *non-handoff* task
    consumed again still just prints its payload (unchanged behavior)."""
    from agent_dispatch import __main__, identity

    fake = _SpentHandoffClient(labels=[], source=None)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "PAYLOAD-XYZZY" in out
    # Terminal task: no re-claim transitions, just the payload read.
    assert fake.transitions == ["payload"]


def test_consume_abandoned_handoff_is_not_delivered(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A handoff abandoned because a newer one superseded it (or because it
    was aborted) is refused with exit 3 -- its stale brief is never handed to
    the successor that was seeded with it."""
    from agent_dispatch import __main__, identity

    fake = _SpentHandoffClient(labels=["handoff"], status="abandoned")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    for argv in (["consume", "T1"], ["consume", "T1", "--defer-complete"]):
        args = build_parser().parse_args(argv)
        assert args.func(args) == 3
        out = capsys.readouterr().out
        assert "was abandoned" in out
        assert "PAYLOAD-XYZZY" not in out
    assert fake.transitions == []


def test_consume_abandoned_non_handoff_still_prints_payload(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The refusal is scoped to handoffs: an abandoned non-handoff task still
    just prints its payload."""
    from agent_dispatch import __main__, identity

    fake = _SpentHandoffClient(labels=[], source=None, status="abandoned")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert "PAYLOAD-XYZZY" in capsys.readouterr().out
    assert fake.transitions == ["payload"]
    a = build_parser().parse_args(["focus", "working on X"])
    assert a.focus_text == "working on X" and a.list is False
    b = build_parser().parse_args(["focus", "--list", "--machine", "emancipation-cube"])
    assert b.list is True and b.machine == "emancipation-cube" and b.focus_text is None


def test_consume_claim_failure_with_no_other_owner_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The core bug this covers: a failed claim must never silently fall
    through to printing the payload and exiting 0 while the task sits
    completely untouched (status still queued, no owner at all)."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient("proposed", claim_error=DispatchError(409, "conflict"))
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "could not claim" in err
    assert "T1" in err


def test_consume_claim_failure_with_legitimate_concurrent_owner_refuses_replay(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed claim that lost a legitimate race must NOT replay the
    payload to the losing caller -- exactly-once handoff delivery means
    only the actual winner gets the brief; the loser is refused like an
    already-spent handoff (exit 3), never silently handed the payload."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "proposed",
        claim_error=DispatchError(409, "conflict"),
        owner_after_claim_failure="someone-else/wt2",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    captured = capsys.readouterr()
    assert "THE-ACTUAL-BRIEF-CONTENT" not in captured.out
    assert "not replayed" in captured.err
    # Never reached start/complete -- we never actually took ownership.
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions


def test_consume_empty_claim_with_no_exception_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """DispatchClient.claim() can legitimately return None/ownerless with a
    200 (coordinator draining, task no longer claimable) -- no DispatchError
    raised at all. This must be treated identically to a raised claim
    failure, not fall through the exception handler entirely."""
    from agent_dispatch import __main__, identity

    fake = _PickupClient("proposed", empty_claim=True)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "could not claim" in err
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions


def test_consume_empty_claim_with_legitimate_concurrent_owner_refuses_replay(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty claim result that lost a legitimate race must also refuse to
    replay the payload to the losing caller (same exactly-once contract)."""
    from agent_dispatch import __main__, identity

    fake = _PickupClient(
        "proposed",
        empty_claim=True,
        owner_after_claim_failure="someone-else/wt2",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    assert "THE-ACTUAL-BRIEF-CONTENT" not in capsys.readouterr().out
    assert "start" not in fake.transitions


def test_consume_claim_lost_to_winner_who_already_completed_is_spent_not_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the winning consumer reaches complete() before this invocation's
    re-fetch, the refreshed task is a spent handoff with its owner already
    cleared (baton-mode completion clears ownership) -- checking ownership
    alone would misread this as a genuine claim failure (exit 1) instead of
    the documented spent-handoff refusal (exit 3)."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "proposed",
        labels=["handoff"],
        claim_error=DispatchError(409, "conflict"),
        status_after_claim_failure="submitted",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    err = capsys.readouterr().err
    assert "could not claim" not in err
    assert "already consumed" in err or "already spent" in err


def test_consume_claim_lost_to_winner_who_completed_a_non_handoff_prints_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The handoff-only spent-baton refusal must not apply to a non-handoff
    task: if a concurrent claimant completed a queued non-handoff task
    before this invocation's re-fetch, the documented contract is
    idempotent payload delivery (exit 0), not the handoff's exit-3 replay
    refusal -- the refreshed snapshot must be reclassified the same way the
    initial snapshot is, not treated as a spent handoff just because it's
    terminal."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "proposed",
        labels=None,
        source=None,
        claim_error=DispatchError(409, "conflict"),
        status_after_claim_failure="completed",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "THE-ACTUAL-BRIEF-CONTENT" in out


def test_consume_claim_failure_with_concurrent_abandon_refuses_handoff(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``abandoned`` must be classified the same way the initial-snapshot
    check classifies it: if another caller abandons (supersedes or aborts)
    the handoff between the initial ``get()`` and this failed claim, the
    refreshed task has no owner, same as a completed task -- this must be
    the retired-handoff refusal (exit 3, brief not delivered), neither the
    "could not claim" real-error path (exit 1) nor a delivered brief."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "proposed",
        labels=["handoff"],
        claim_error=DispatchError(409, "conflict"),
        status_after_claim_failure="abandoned",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    captured = capsys.readouterr()
    assert "was abandoned" in captured.out
    assert "THE-ACTUAL-BRIEF-CONTENT" not in captured.out
    assert "could not claim" not in captured.err
    assert "payload" not in fake.transitions


def test_consume_claim_failure_with_concurrent_abandon_prints_non_handoff_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The retired-handoff refusal is scoped to handoffs: a non-handoff task
    abandoned before the re-fetch still gets idempotent payload delivery."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "proposed",
        labels=None,
        source=None,
        claim_error=DispatchError(409, "conflict"),
        status_after_claim_failure="abandoned",
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "THE-ACTUAL-BRIEF-CONTENT" in out


def test_consume_rejects_an_initially_claimed_task_owned_by_someone_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the winning consumer already claimed the task before this
    invocation's very first get() (the initial snapshot is already
    claimed/started/suspended, never 'queued'/'proposed'), blindly copying
    that stale snapshot's owner and proceeding to start/complete *as* that
    owner would let an unrelated invocation finish the task and replay the
    payload under someone else's identity. Must be refused unless the owner
    actually matches this invocation's own resolved identity."""
    from agent_dispatch import __main__, identity

    fake = _PickupClient("claimed", owner="someone-else/othertree")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    err = capsys.readouterr().err
    assert "not replayed" in err
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions


def test_consume_accepts_an_initially_started_task_owned_by_this_invocation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The matching-owner case must still work: an invocation that genuinely
    already owns a started task (its own resolved machine/worktree matches
    the task's owner) proceeds normally."""
    from agent_dispatch import __main__, identity

    # Isolated from ambient session-fencing -- see
    # test_consume_baton_completes_on_pickup's comment; this test's own
    # matching-owner contract is exercised with the env var unset, deliberately
    # distinct from test_consume_without_session_identity_skips_bind_as_before's
    # own, narrower "no identity at all" case below.
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    fake = _PickupClient("started", owner="m/wt")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out
    assert fake.transitions == ["start", "complete", "payload"]


def test_consume_without_session_identity_skips_bind_as_before(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No `COPILOT_AGENT_SESSION_ID` available (e.g. a bare CLI invocation
    outside a tracked session) leaves this unfenced: `bind_owner_session` is
    never called, and the matching-worker_id case proceeds directly to
    start/complete."""
    from agent_dispatch import __main__, identity

    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    fake = _PickupClient("claimed", owner="m/wt")
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert "bind_owner_session" not in fake.transitions
    assert fake.transitions == ["start", "complete", "payload"]


def test_consume_binds_session_identity_for_initially_claimed_task(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With a durable per-session identity available, the matching-worker-ID
    case additionally binds it exclusively before start/complete, closing
    the race worker_id equality alone cannot: worker_id is shared by every
    session in the same worktree, so it cannot by itself prove this
    invocation won the original claim."""
    from agent_dispatch import __main__, identity

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-a")
    fake = _PickupClient("claimed", owner="m/wt", generation=5)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out
    assert fake.transitions == ["bind_owner_session", "start", "complete", "payload"]
    assert fake.bind_owner_session_kwargs["owner_session_id"] == "session-a"
    assert fake.bind_owner_session_kwargs["expected_generation"] == 5


def test_consume_rejects_a_concurrent_session_that_lost_the_bind_race(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two successor sessions in the same worktree resolve to the identical
    worker_id and both pass the owner==worker_id check -- the second one's
    `bind_owner_session` call must be refused (the first already bound its
    own identity), and it must never reach start/complete or print the
    payload a second time."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-b")
    fake = _PickupClient(
        "claimed",
        owner="m/wt",
        bind_owner_session_error=DispatchError(
            409, "already bound to another owner session"
        ),
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    err = capsys.readouterr().err
    assert "not replayed" in err
    assert fake.transitions == ["bind_owner_session"]
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions
    assert "THE-ACTUAL-BRIEF-CONTENT" not in capsys.readouterr().out


def test_consume_binds_session_identity_after_a_successful_claim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Claiming clears owner_session_id, and worker_id is shared by every
    session in the same worktree -- a second session can therefore race in
    and claim the SAME worker_id right after this invocation's own claim
    succeeds. The freshly claimed snapshot must be fenced the same way an
    already-claimed task is, using the claim's own (fresh) generation."""
    from agent_dispatch import __main__, identity

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-a")
    fake = _PickupClient("proposed", generation=7)
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 0
    assert "THE-ACTUAL-BRIEF-CONTENT" in capsys.readouterr().out
    assert fake.transitions == [
        "approve",
        "claim",
        "bind_owner_session",
        "start",
        "complete",
        "payload",
    ]
    assert fake.bind_owner_session_kwargs["owner_session_id"] == "session-a"
    assert fake.bind_owner_session_kwargs["expected_generation"] == 7


def test_consume_rejects_a_concurrent_session_that_lost_the_bind_race_after_claim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same lost-race refusal applies right after a successful claim,
    not only on an already-claimed snapshot: a second session's claim can
    also succeed (the coordinator can't distinguish them by worker_id
    either), and its `bind_owner_session` call must then be refused."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-b")
    fake = _PickupClient(
        "proposed",
        bind_owner_session_error=DispatchError(
            409, "already bound to another owner session"
        ),
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 3
    err = capsys.readouterr().err
    assert "not replayed" in err
    assert fake.transitions == ["approve", "claim", "bind_owner_session"]
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions
    assert "THE-ACTUAL-BRIEF-CONTENT" not in capsys.readouterr().out


def test_consume_bind_failure_that_is_not_a_cas_conflict_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a 409 CAS conflict supports "a concurrent session won the
    race" -- a missing task (404), a coordinator failure (5xx), or any
    other non-409 `DispatchError` from `bind_owner_session` must surface as
    a real error (exit 1), never be misread as a lost race (exit 3)."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-a")
    fake = _PickupClient(
        "claimed",
        owner="m/wt",
        bind_owner_session_error=DispatchError(500, "coordinator unavailable"),
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "could not bind" in err
    assert "not replayed" not in err
    assert "start" not in fake.transitions
    assert "complete" not in fake.transitions


def test_consume_start_failure_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """We already hold ownership by the time start() runs -- a failure here
    is never a benign race and must surface as a real error."""
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient("proposed", start_error=DispatchError(500, "boom"))
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "could not start" in err
    assert "complete" not in fake.transitions


def test_consume_complete_failure_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient("proposed", complete_error=DispatchError(500, "boom"))
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "could not complete" in err


def test_consume_resume_failure_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "suspended",
        owner="m/wt",
        owner_session_id="sid-1",
        resume_error=DispatchError(500, "boom"),
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1", "--defer-complete"])
    assert args.func(args) == 1
    assert "boom" in capsys.readouterr().err


def test_consume_suspended_baton_complete_failure_is_a_real_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_dispatch import __main__, identity
    from agent_dispatch.client import DispatchError

    fake = _PickupClient(
        "suspended",
        owner="m/wt",
        owner_session_id="sid-1",
        complete_error=DispatchError(500, "boom"),
    )
    monkeypatch.setattr(__main__, "_client", lambda args: fake)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("m", "wt"))
    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "repo")

    args = build_parser().parse_args(["consume", "T1"])
    assert args.func(args) == 1
    assert "boom" in capsys.readouterr().err


def test_focus_writes_through_status_core(monkeypatch: pytest.MonkeyPatch) -> None:
    # Convergence: `focus <text>` forwards to the worktree record via
    # aw_set_summary (the `agent-worktrees status` verb), not a parallel store.
    from agent_dispatch import identity

    seen = {}

    def _set_summary(summary: Any) -> Any:
        seen["summary"] = summary
        return True

    monkeypatch.setattr(identity, "aw_set_summary", _set_summary)
    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))
    args = build_parser().parse_args(["focus", "driving Phase 8"])
    assert args.func(args) == 0
    assert seen["summary"] == "driving Phase 8"


def test_focus_list_derives_from_records(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `focus --list` derives from `agent-worktrees list --json`; a record with
    # no summary contributes no focus line.
    from agent_dispatch import identity

    monkeypatch.setattr(identity, "aw_list_records", lambda machine=None: [
        {"machine": "anomalous-potato", "id": "wt-7", "summary": "Phase 8",
         "status_note_at": "2026-07-15T10:00:00"},
        {"machine": "anomalous-potato", "id": "wt-8", "summary": ""},
    ])
    args = build_parser().parse_args(["focus", "--list"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "wt-7" in out and "Phase 8" in out
    assert "wt-8" not in out


def test_focus_write_through_failure_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import identity

    monkeypatch.setattr(identity, "resolve_identity", lambda: ("anomalous-potato", "wt-7"))
    monkeypatch.setattr(identity, "aw_set_summary", lambda _s: False)
    args = build_parser().parse_args(["focus", "x"])
    assert args.func(args) == 2
    assert "write-through failed" in capsys.readouterr().err


def test_focus_without_identity_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import identity

    monkeypatch.setattr(identity, "resolve_identity", lambda: (None, None))
    args = build_parser().parse_args(["focus", "x"])
    assert args.func(args) == 2
    assert "could not resolve this worktree's identity" in capsys.readouterr().err


# -- Peer-queue browse (Phase 8 Slice 8c) ------------------------------------


def test_parser_list_machine_flag() -> None:
    args = build_parser().parse_args(["list", "--machine", "emancipation-cube"])
    assert args.command == "list"
    assert args.machine == "emancipation-cube"


def test_list_peer_browse_delegates_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    from agent_dispatch import __main__, remote_dispatch

    monkeypatch.setattr(__main__, "_scope_repo", lambda args: "gitea/lane")
    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "anomalous-potato")

    captured = {}

    def fake_browse(machine: Any, argv: list[str], **kw: Any) -> Any:
        captured["machine"] = machine
        captured["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout='[{"id": "t-remote"}]\n', stderr="")

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse)
    # The local coordinator client must NOT be used for a peer browse.
    monkeypatch.setattr(
        __main__, "_client",
        lambda args: (_ for _ in ()).throw(AssertionError("local client used for peer browse")),
    )

    args = build_parser().parse_args(["list", "--machine", "emancipation-cube", "--status", "started"])
    rc = args.func(args)
    assert rc == 0
    assert captured["machine"] == "emancipation-cube"
    assert captured["argv"][:2] == ["agent-dispatch", "list"]
    assert "--repo" in captured["argv"]  # locally-resolved lane forwarded
    assert "--machine" not in captured["argv"]  # list drops it (old-peer compatible)
    assert "t-remote" in capsys.readouterr().out


def test_inbox_peer_browse_delegates_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    from agent_dispatch import __main__, remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "anomalous-potato")

    captured = {}

    def fake_browse(machine: Any, argv: list[str], **kw: Any) -> Any:
        captured["machine"] = machine
        captured["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout="[]\n", stderr="")

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse)
    monkeypatch.setattr(
        __main__, "_client",
        lambda args: (_ for _ in ()).throw(AssertionError("local client used for peer browse")),
    )

    args = build_parser().parse_args(["inbox", "--machine", "emancipation-cube"])
    rc = args.func(args)
    assert rc == 0
    assert captured["machine"] == "emancipation-cube"
    assert captured["argv"][:2] == ["agent-dispatch", "inbox"]
    assert captured["argv"][captured["argv"].index("--machine") + 1] == "emancipation-cube"


def test_peer_browse_degrades_when_ssh_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "anomalous-potato")

    def fake_browse(machine: Any, argv: list[str], **kw: Any) -> None:
        raise remote_dispatch.RemoteDispatchUnavailable("ssh not found on PATH")

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse)

    args = build_parser().parse_args(["inbox", "--machine", "emancipation-cube"])
    assert args.func(args) == 2
    assert "unavailable" in capsys.readouterr().err


def test_peer_browse_surfaces_actionable_diagnosis_on_127(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    from agent_dispatch import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "anomalous-potato")

    def fake_browse(machine: Any, argv: list[str], **kw: Any) -> Any:
        return types.SimpleNamespace(
            returncode=127, stdout="", stderr="bash: agent-dispatch: command not found\n"
        )

    monkeypatch.setattr(remote_dispatch, "browse_remote", fake_browse)

    args = build_parser().parse_args(["inbox", "--machine", "mantis-counter"])
    rc = args.func(args)
    assert rc == 127
    err = capsys.readouterr().err
    assert "mantis-counter" in err
    assert "not installed" in err
    # The raw remote line is not dumped verbatim.
    assert "command not found" not in err


# -- bind-host resolution retry (NAT logon-before-WSL race, #2889) -----------


def test_bind_host_resilient_returns_first_success() -> None:
    calls = []

    def resolver() -> str:
        calls.append(1)
        return "127.0.0.1"

    slept: list[float] = []
    got = _resolve_bind_host_resilient(
        resolver, retries=5, delay=0.01, sleep=slept.append, log=lambda m: None
    )
    assert got == "127.0.0.1"
    assert len(calls) == 1          # mirrored resolves immediately
    assert slept == []              # no retry, no sleep


def test_bind_host_resilient_retries_until_adapter_ready() -> None:
    # Simulate NAT: the vEthernet(WSL) adapter is not up for the first 2 tries
    # (resolve_bind_host raises), then it comes up and resolves.
    attempts = {"n": 0}

    def resolver() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("vEthernet (WSL) has no IPv4 yet")
        return "172.19.240.1"

    slept: list[float] = []
    logs: list[str] = []
    got = _resolve_bind_host_resilient(
        resolver, retries=10, delay=0.01, sleep=slept.append, log=logs.append
    )
    assert got == "172.19.240.1"
    assert attempts["n"] == 3
    assert len(slept) == 2          # slept between the 2 failed attempts
    assert len(logs) == 2           # each failed attempt logged


def test_bind_host_resilient_reraises_after_exhaustion() -> None:
    import pytest

    def resolver() -> str:
        raise RuntimeError("vEthernet (WSL) never came up")

    slept: list[float] = []
    with pytest.raises(RuntimeError, match="never came up"):
        _resolve_bind_host_resilient(
            resolver, retries=3, delay=0.01, sleep=slept.append, log=lambda m: None
        )
    assert len(slept) == 2          # sleeps between the 3 attempts, not after the last


def test_bind_host_resilient_reads_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_BIND_RETRIES", "2")
    monkeypatch.setenv("AGENT_DISPATCH_BIND_RETRY_DELAY", "0")
    attempts = {"n": 0}

    def resolver() -> str:
        attempts["n"] += 1
        raise RuntimeError("still down")

    import pytest

    with pytest.raises(RuntimeError):
        _resolve_bind_host_resilient(resolver, sleep=lambda s: None, log=lambda m: None)
    assert attempts["n"] == 2       # honored AGENT_DISPATCH_BIND_RETRIES=2


# -- confirm / reopen CLI verbs (the Completion Review card's backend) ------


class TestConfirmReopenCLI:
    def test_confirm_parses(self) -> None:
        a = _args(["confirm", "t-1", "--actor", "operator"])
        assert a.func is task_lifecycle_cli._cmd_confirm
        assert a.task_id == "t-1"
        assert a.actor == "operator"

    def test_reopen_parses_with_repeated_fields(self) -> None:
        a = _args([
            "reopen", "t-1", "--reason", "not done",
            "--field", "k1=v1", "--field", "k2=v2", "--sender", "operator",
        ])
        assert a.func is task_lifecycle_cli._cmd_reopen
        assert a.task_id == "t-1"
        assert a.reason == "not done"
        assert a.field == ["k1=v1", "k2=v2"]
        assert a.sender == "operator"

    def test_reopen_parses_with_no_fields(self) -> None:
        a = _args(["reopen", "t-1"])
        assert a.func is task_lifecycle_cli._cmd_reopen
        assert not a.field


# -- inbox --board: status-grouped picker board ------------------------------


class TestInboxBoard:
    def _grp(self, **kw: Any) -> str:
        return task_query_cli._board_group(kw)

    def test_group_mapping(self) -> None:
        assert self._grp(status="proposed") == "Proposed"
        assert self._grp(status="queued") == "Queued"
        assert self._grp(status="claimed") == "Started"
        assert self._grp(status="started") == "Started"
        assert self._grp(status="suspended") == "Suspended"
        assert self._grp(status="submitted") == "Submitted"
        assert self._grp(status="completed") == "Completed"
        assert self._grp(status="abandoned") == "Abandoned"
        assert self._grp(status="dead_letter") == "Abandoned"

    def test_awaiting_steer_is_blocked(self) -> None:
        # A live task blocked on the operator's steer reads as Blocked, whatever
        # its underlying lifecycle state.
        assert self._grp(status="started", awaiting_steer=True) == "Blocked"
        assert self._grp(status="claimed", awaiting_steer=True) == "Blocked"
        assert self._grp(status="suspended", awaiting_steer=True) == "Blocked"

    def test_terminal_wins_over_stale_awaiting_steer(self) -> None:
        # A task abandoned/completed WHILE awaiting-steer keeps a stale flag; it
        # must group as concluded, never Blocked.
        assert self._grp(status="abandoned", awaiting_steer=True) == "Abandoned"
        assert self._grp(status="submitted", awaiting_steer=True) == "Submitted"
        assert self._grp(status="completed", awaiting_steer=True) == "Completed"

    def test_hold_reason_is_paused_and_wins_over_blocked(self) -> None:
        # Phase 7 follow-up (2026-09-29): a durable operator-set hold is its
        # own group, distinct from system-Suspended and from Blocked, and
        # takes priority over awaiting_steer -- but never over a terminal
        # status (a hold can't be set on a concluded task in the first place).
        assert self._grp(status="started", hold_reason="paused") == "Paused"
        assert self._grp(status="queued", hold_reason="paused") == "Paused"
        assert (
            self._grp(status="suspended", awaiting_steer=True, hold_reason="p")
            == "Paused"
        )
        assert self._grp(status="abandoned", hold_reason="p") == "Abandoned"
        assert self._grp(status="completed", hold_reason="p") == "Completed"

    def test_activity_is_independent_from_lifecycle_phase(self) -> None:

        active = {
            "status": "started",
            "awaiting_steer": False,
            "activity": "ACTIVE",
            "activity_updated_at": 1000.0,
        }
        blocked_but_active = {**active, "awaiting_steer": True}
        idle = {"status": "started", "activity": None, "activity_updated_at": 1000.0}
        stale_owner = {
            "status": "started",
            "activity": "ACTIVE",
            "activity_updated_at": 900.0,
        }

        assert task_query_cli._board_group(active) == "Started"
        assert task_query_cli._board_activity(active, now=1001.0) == "ACTIVE"
        assert task_query_cli._board_group(blocked_but_active) == "Blocked"
        assert task_query_cli._board_activity(blocked_but_active, now=1001.0) == "ACTIVE"
        assert task_query_cli._board_activity(idle, now=1001.0) is None
        assert task_query_cli._board_activity(stale_owner, now=1001.0) is None

    def test_stalled_turn_is_not_reported_active(self) -> None:

        task = {
            "status": "started",
            "activity": "STALLED",
            "activity_updated_at": 1000.0,
        }
        assert task_query_cli._board_activity(task, now=1001.0) == "STALLED"

    def test_picker_manifest_badges_activity_separately_from_group(self) -> None:
        import json
        from pathlib import Path

        manifest = json.loads(
            (Path(__file__).parents[1] / "pivots" / "agent-dispatch.json")
            .read_text(encoding="utf-8")
        )
        assert manifest["list"] == [
            "agent-dispatch-board", "--machine", "{machine}", "--category", "work"
        ]
        assert manifest["entry"]["group"] == "group"
        assert manifest["entry"]["badges"] == ["activity", "labels"]

    def test_picker_manifest_wt_column_is_styled_for_at_a_glance_visibility(self) -> None:
        """Operator feedback 2026-09-20 (item 2): a worktree-bearing Started
        task must be unmistakable at a glance. This manifest declares
        `columns` (table mode), so `entry.badges` never renders for it
        (`engine.py`'s `build_data` only calls `_row`/`badge_fields` when
        `reg.columns` is empty) -- the WT column itself must carry its own
        `style` instead."""
        import json
        from pathlib import Path

        manifest = json.loads(
            (Path(__file__).parents[1] / "pivots" / "agent-dispatch.json")
            .read_text(encoding="utf-8")
        )
        wt_column = next(
            c for c in manifest["columns"] if c["key"] == "target_worktree"
        )
        assert wt_column.get("style")

    def test_sort_orders_by_group_priority(self) -> None:
        tasks = [
            {"status": "submitted", "updated_at": 100},
            {"status": "started", "awaiting_steer": True, "updated_at": 100},
            {"status": "queued", "updated_at": 100},
            {"status": "proposed", "updated_at": 100},
            {"status": "abandoned", "updated_at": 100},
            {"status": "started", "updated_at": 100},
            {"status": "suspended", "updated_at": 100},
        ]
        tasks.sort(key=task_query_cli._board_sort_key)
        assert [task_query_cli._board_group(t) for t in tasks] == [
            "Blocked", "Proposed", "Started", "Queued", "Suspended",
            "Submitted", "Abandoned",
        ]

    def test_sort_within_group_is_recent_first(self) -> None:
        older = {"status": "started", "updated_at": 100}
        newer = {"status": "started", "updated_at": 200}
        got = sorted([older, newer], key=task_query_cli._board_sort_key)
        assert got == [newer, older]

    def test_recency_keep_active_always_terminal_windowed(self) -> None:
        cutoff = 1000.0
        # Active tasks are always kept regardless of age.
        assert task_query_cli._board_keep({"status": "started", "updated_at": 0}, cutoff) is True
        assert task_query_cli._board_keep({"status": "proposed"}, cutoff) is True
        # Terminal tasks: kept only when their terminal time is at/after cutoff.
        assert task_query_cli._board_keep(
            {"status": "submitted", "completed_at": 1500}, cutoff) is True
        assert task_query_cli._board_keep(
            {"status": "abandoned", "completed_at": 500}, cutoff) is False
        # Missing terminal timestamp -> dropped (can't prove it's recent).
        assert task_query_cli._board_keep({"status": "submitted"}, cutoff) is False

    def test_parser_accepts_board_flags(self) -> None:
        args = _args(["inbox", "--machine", "m1", "--board", "--recent-mins", "30"])
        assert args.board is True
        assert args.recent_mins == 30

    def test_board_render_reads_relay_without_shelling_out(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from agent_dispatch import __main__ as m

        seen = {}
        class _Client:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *_exc: Any) -> None:
                return None

            def list(self, **_params: Any) -> Any:
                return [{
                    "id": "t1",
                    "status": "started",
                    "repo": "github.com/example/repo",
                    "owner": "m1/wt1",
                    "target_worktree": "wt1",
                    "updated_at": 10.0,
                }]

            def worktree_status_relays(self, refs: Any) -> Any:
                seen["refs"] = list(refs)
                return {
                    ("github.com/example/repo", "wt1"): {
                        "repo": "github.com/example/repo",
                        "worktree_id": "wt1",
                        "fetched_at": 995.0,
                        "poll_interval_seconds": 10.0,
                        "bundle": {
                            "facts": {
                                "claims": {
                                    "confirmed": True,
                                    "observed_at": 995.0,
                                    "value": {"resources": [], "owner_ref": None},
                                }
                            }
                        },
                    }
                }

        monkeypatch.setattr(m, "_client", lambda _args: _Client())
        monkeypatch.setattr("agent_dispatch.remote_dispatch.is_peer_machine", lambda _m: False)
        monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("render path must not shell out")
        ))
        monkeypatch.setattr(time, "time", lambda: 1000.0)

        args = _args(["inbox", "--machine", "m1", "--board"])
        assert args.func(args) == 0
        rows = json.loads(capsys.readouterr().out)
        assert seen["refs"] == [("github.com/example/repo", "wt1")]
        assert rows[0]["artifacts_summary"] == "none"

    def test_board_defaults(self) -> None:
        args = _args(["inbox", "--board"])
        assert args.board is True
        assert args.recent_mins == 120     # documented default
