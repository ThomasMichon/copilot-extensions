"""The unified list keeps project scope and never ensures the Bridge daemon."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import __main__ as cli


def recording_client(calls: list[dict[str, Any]], result: dict[str, Any]) -> SimpleNamespace:
    def listing(**scope: Any) -> dict[str, Any]:
        calls.append(scope)
        return result

    return SimpleNamespace(list_bridges=listing)


@pytest.mark.parametrize(
    "argv",
    [
        ["--project", "demo", "--json", "list"],
        ["--project", "demo", "list", "--json"],
        ["list", "--project", "demo", "--json"],
        ["list", "-p", "demo", "--json"],
    ],
)
def test_list_json_keeps_explicit_project_without_ensuring(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    calls: list[dict[str, Any]] = []
    result = {"version": 1, "bridges": [], "sources": {}, "complete": False}

    def get_client(**kwargs: Any) -> Any:
        assert kwargs == {"ensure": False}
        return recording_client(calls, result)

    monkeypatch.setattr(cli, "_get_client", get_client)
    cli.main(argv)
    assert calls == [
        {
            "project": "demo",
            "machine": None,
            "namespace": None,
            "status": None,
            "live": False,
            "all_projects": False,
        }
    ]
    assert json.loads(capsys.readouterr().out) == result


def test_json_list_infers_cwd_project_instead_of_defaulting_fleet_wide(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_sender_repo", lambda: "cwd-project")
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kwargs: recording_client(
            calls,
            {"version": 1, "bridges": [], "sources": {}, "complete": True},
        ),
    )
    cli.main(["--json", "list", "--machine", "host-a", "--namespace", "container", "--live"])
    assert calls[0]["project"] == "cwd-project"
    assert calls[0]["machine"] == "host-a"
    assert calls[0]["namespace"] == "container"
    assert calls[0]["live"] is True
    assert json.loads(capsys.readouterr().out)["complete"] is True


def test_unscoped_list_requires_explicit_all_projects_before_contacting_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_sender_repo", lambda: None)
    monkeypatch.setattr(cli, "_get_client", lambda **_kwargs: pytest.fail("unscoped request"))
    with pytest.raises(SystemExit, match="also accept it after the verb") as raised:
        cli.main(["list"])
    assert "list --all-projects --json" in str(raised.value)


def test_verb_local_project_overrides_cwd_for_show_and_potential_targets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def resolve_bridge(target: str, **scope: Any) -> dict[str, Any]:
        calls.append(("show", scope))
        return {"bridge": {}, "complete": True}

    def list_potential_targets(**scope: Any) -> dict[str, Any]:
        calls.append(("targets", scope))
        return {"targets": [], "complete": True}

    monkeypatch.setattr(cli, "_sender_repo", lambda: cli._PROJECT_OVERRIDE or "cwd-project")
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kwargs: SimpleNamespace(
            resolve_bridge=resolve_bridge,
            list_potential_targets=list_potential_targets,
        ),
    )
    cli.main(["show", "native-a", "--project", "other", "--json"])
    cli.main(["potential-targets", "-p", "other", "--json"])
    assert [(verb, scope["project"]) for verb, scope in calls] == [
        ("show", "other"), ("targets", "other"),
    ]
    capsys.readouterr()


def test_human_list_guides_cross_project_discovery(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [{
        "handle": "workspace-b", "project": "other", "machine": "host-b",
        "status": "running", "control": "available",
    }]
    monkeypatch.setattr(cli, "_sender_repo", lambda: "demo")
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kwargs: SimpleNamespace(
            list_bridges=lambda **scope: {
                "version": 1, "complete": True, "sources": {},
                "bridges": [] if scope["project"] else rows,
            },
        ),
    )
    cli.main(["list"])
    empty = capsys.readouterr()
    assert empty.out == ""
    assert "--all-projects" in empty.err
    cli.main(["list", "--all-projects"])
    assert "project=other" in capsys.readouterr().out


def test_list_help_explains_scope_and_name_discovery(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["list", "--help"])
    text = capsys.readouterr().out
    assert "--project REPO" in text
    assert "list --all-projects --json" in text
    assert "namespace" in text


def test_explicit_all_projects_is_not_an_implicit_cwd_filter(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "_sender_repo", lambda: "cwd-project")
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kwargs: recording_client(
            calls,
            {"version": 1, "bridges": [], "sources": {}, "complete": True},
        ),
    )
    cli.main(["--json", "list", "--all-projects", "--status", "dormant"])
    assert calls[0]["project"] is None
    assert calls[0]["all_projects"] is True
    assert calls[0]["status"] == "dormant"
    capsys.readouterr()


def test_human_list_displays_unavailable_control_and_partial_sources(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_sender_repo", lambda: "demo")
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kwargs: SimpleNamespace(
            list_bridges=lambda **_scope: {
                "version": 1,
                "complete": False,
                "sources": {"worktrees": {"completeness": "incomplete"}},
                "bridges": [
                    {
                        "handle": "workspace-a",
                        "project": "demo",
                        "machine": "host-a",
                        "namespace": "local",
                        "status": "running",
                        "live": True,
                        "hosting": "mux",
                        "transport": "local",
                        "directory": "/work/demo",
                        "location_kind": "worktree",
                        "control": "unavailable",
                        "control_reason": "registration_missing",
                        "title": "Finish the assigned goal",
                        "creator_worktree": None,
                        "caller_worktree": None,
                        "controller": None,
                        "disposition": {"activity": "Waiting for review", "summary": None},
                    }
                ],
            },
        ),
    )
    cli.main(["list"])
    output = capsys.readouterr()
    assert "workspace-a" in output.out
    assert "running" in output.out
    assert "unavailable" in output.out
    assert "Waiting for review" in output.out
    assert "incomplete" in output.err.lower()


def test_human_fleet_does_not_report_absence_for_an_unreachable_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_sender_repo", lambda: "demo")
    monkeypatch.setattr(cli, "_get_client", lambda **_: SimpleNamespace(
        list_bridges=lambda **_: {
            "version": 1, "bridges": [], "complete": True, "complete_strict": False,
            "sources": {"hosts": {"reachable": {}}},
            "unreachable_hosts": {"missing": {
                "reason": "carrier_unavailable", "last_seen": None,
            }},
            "fleet_summary": {"version": 1, "discovery_complete": True},
        },
    ))
    cli.main(["list", "--fleet", "--project", "demo"])
    error = capsys.readouterr().err
    assert "missing unreachable: carrier_unavailable (last seen: unknown)" in error
    assert "No bridges matched" not in error


def test_live_sessions_fleet_selection_retains_the_original_host_routes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []

    def get_client(**kwargs: Any) -> SimpleNamespace:
        def listing(**scope: Any) -> dict[str, Any]:
            calls.append((kwargs, scope))
            return {"version": 1, "bridges": [], "sources": {}, "complete": False}

        return SimpleNamespace(list_bridges=listing)

    monkeypatch.setattr(
        cli,
        "_get_client",
        get_client,
    )
    cli.main(["live-sessions", "list", "--host", "host-a", "--host", "host-b", "--json"])
    assert calls[0][0] == {"ensure": False}
    assert calls[0][1]["hosts"] == ["host-a", "host-b"]
    assert calls[0][1]["live"] is True
    assert calls[0][1]["all_projects"] is True
    assert json.loads(capsys.readouterr().out)["complete"] is False


def test_show_forwards_exact_selector_and_explicit_scope_without_ensuring(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []
    result = {"version": 1, "bridge": {"handle": "workspace-a"}, "sources": {}, "complete": False}

    def get_client(**kwargs: Any) -> SimpleNamespace:
        assert kwargs == {"ensure": False}

        def resolve(handle: str, **scope: Any) -> dict[str, Any]:
            calls.append((handle, scope))
            return result

        return SimpleNamespace(resolve_bridge=resolve)

    monkeypatch.setattr(cli, "_get_client", get_client)
    monkeypatch.setattr(cli, "_sender_repo", lambda: "ignored-cwd")
    cli.main(
        [
            "show",
            "native-a",
            "--all-projects",
            "--machine",
            "host-a",
            "--namespace",
            "container",
            "--host",
            "host-b",
            "--json",
        ]
    )
    assert calls == [
        (
            "native-a",
            {
                "observe_activity": True,
                "project": None,
                "machine": "host-a",
                "namespace": "container",
                "all_projects": True,
                "hosts": ["host-b"],
            },
        )
    ]
    assert json.loads(capsys.readouterr().out) == result


def test_show_requires_scope_and_strict_syntax_before_service_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_sender_repo", lambda: None)
    monkeypatch.setattr(cli, "_get_client", lambda **_kwargs: pytest.fail("unscoped inspection"))
    with pytest.raises(SystemExit, match="project"):
        cli.main(["show", "native-a"])
    with pytest.raises(SystemExit) as typo:
        cli.main(["show", "native-a", "--all-projecst"])
    assert typo.value.code == 2
