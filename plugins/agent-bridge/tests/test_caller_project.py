from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import __main__ as cli
from agent_bridge import caller_project as caller_context
from agent_bridge.caller_project import CallerProjectContextError, owning_project
from agent_bridge.worktree_head import HeadInfo

_REAL_CALLER_HEAD = caller_context._caller_head


@pytest.fixture(autouse=True)
def isolate_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_OWNER_REF", raising=False)
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: None)
    monkeypatch.setattr(caller_context, "_caller_head", lambda wid, **kwargs: HeadInfo(
        tracked=True, active=True, head_session="child",
    ))


def test_detached_child_uses_cwd_head_despite_stale_inherited_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_OWNER_REF", "host/other/worktree#parent")
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: {
        "owner-ref": "host/harness/worktree#child", "project": "knowledge",
    }.get(key))
    calls: list[tuple[str, str]] = []

    def head(wid: str, *, project: str) -> HeadInfo:
        calls.append((wid, project))
        return HeadInfo(tracked=True, active=True, head_session="child")

    monkeypatch.setattr(caller_context, "_caller_head", head)
    assert cli._sender_repo() == "harness"
    assert calls == [("worktree", "harness")]


@pytest.mark.parametrize("qualifier", ["", "#parent"])
def test_only_current_head_not_resolved_reference_session_selects_caller(
    monkeypatch: pytest.MonkeyPatch,
    qualifier: str,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "space/harness/worktree" + qualifier)
    assert owning_project() == "harness"
    assert cli._sender_repo() == "harness"


def test_explicit_project_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_OWNER_REF", "host/harness/worktree#session")
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session")
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", "product")
    assert cli._sender_repo() == "product"


@pytest.mark.parametrize("head", [
    HeadInfo(tracked=True, active=True, head_session="parent"),
    HeadInfo(tracked=True, active=False, head_session="child"),
    HeadInfo(tracked=True, active=True),
    HeadInfo(tracked=False, active=False),
])
def test_stale_or_unknown_head_refuses_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    head: HeadInfo,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/worktree#child")
    monkeypatch.setattr(caller_context, "_caller_head", lambda wid, **kwargs: head)
    with pytest.raises(CallerProjectContextError):
        owning_project()
    with pytest.raises(SystemExit) as error:
        cli._sender_repo()
    assert error.value.code == 2
    assert "rebind the worktree" in capsys.readouterr().err


@pytest.mark.parametrize("reference", [
    "bare", "host/harness/worktree#", "host/ /worktree#child",
    "host/harness/extra/worktree", "host/harness/worktree#child#extra",
])
def test_invalid_resolved_owner_refuses_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: reference)
    with pytest.raises(CallerProjectContextError):
        owning_project()


def test_managed_cwd_with_missing_owner_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: {
        "worktree-dir": "managed", "project": "knowledge",
    }.get(key))
    with pytest.raises(CallerProjectContextError):
        owning_project()


@pytest.mark.parametrize("session", ["unsafe!session", "", "s" * 129])
def test_invalid_native_session_does_not_silently_drop_management(
    monkeypatch: pytest.MonkeyPatch,
    session: str,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", session)
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/worktree")
    with pytest.raises(CallerProjectContextError):
        owning_project()


def test_plain_terminal_can_resolve_a_worktree_without_native_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/worktree")
    assert owning_project() == "harness"


def test_singleton_owner_has_no_worktree_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/@anchor#child")
    monkeypatch.setattr(caller_context, "_caller_head", lambda wid, **kwargs: pytest.fail("not a worktree"))
    assert owning_project() == "harness"


def test_unmanaged_cli_uses_existing_cwd_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "standalone" if key == "project" else None)
    assert cli._sender_repo() == "standalone"


def test_caller_head_scopes_duplicate_worktree_ids_to_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import agent_registry, provider_process

    monkeypatch.setattr(agent_registry, "_agent_worktrees_bin", lambda: "worktrees")
    heads = {"first": "other-session", "harness": "caller-session"}
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(argv)
        project = argv[argv.index("--project") + 1] if "--project" in argv else "first"
        assert kwargs["timeout"] == caller_context._CALLER_CUSTODY_TIMEOUT_S
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "ok": True, "worktree": {
                "id": "shared-id", "repo": project, "last_session_id": heads[project],
            },
        }))

    monkeypatch.setattr(provider_process, "run_captured", run)
    for project, session in heads.items():
        head = _REAL_CALLER_HEAD("shared-id", project=project)
        assert head.tracked and head.active and head.head_session == session
    assert calls == [
        ["worktrees", "--project", project, "record",
         "--worktree-id", "shared-id", "--json"]
        for project in heads
    ]


@pytest.mark.parametrize("response", [
    SimpleNamespace(returncode=1, stdout='{"ok":true,"worktree":{"id":"worktree","repo":"harness","last_session_id":"child"}}'),
    SimpleNamespace(returncode=0, stdout="not-json"),
    SimpleNamespace(returncode=0, stdout='{"ok":true,"worktree":{"id":"worktree","repo":"other","last_session_id":"child"}}'),
    SimpleNamespace(returncode=0, stdout='{"ok":true,"worktree":{"id":"other","repo":"harness","last_session_id":"child"}}'),
    SimpleNamespace(returncode=0, stdout='{"ok":true,"worktree":{"id":"worktree","repo":"harness"}}'),
])
def test_caller_head_query_failure_cannot_authorize_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    response: SimpleNamespace,
) -> None:
    from agent_bridge import agent_registry, provider_process

    monkeypatch.setattr(agent_registry, "_agent_worktrees_bin", lambda: "worktrees")
    monkeypatch.setattr(provider_process, "run_captured", lambda *args, **kwargs: response)
    monkeypatch.setattr(caller_context, "_caller_head", _REAL_CALLER_HEAD)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/worktree")
    with pytest.raises(CallerProjectContextError):
        owning_project()


def test_slow_healthy_custody_reads_exceed_legacy_8s_cap_and_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import agent_registry, provider_process

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(caller_context, "_caller_head", _REAL_CALLER_HEAD)
    monkeypatch.setattr(shutil, "which", lambda _: "selected-worktrees")
    monkeypatch.setattr(agent_registry, "_agent_worktrees_bin", lambda: "selected-worktrees")
    observed: list[tuple[list[str], float]] = []

    def slow_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> SimpleNamespace:
        observed.append((argv, timeout))
        # Simulate healthy Windows reads taking 11.9s (owner-ref) and 19.2s (record).
        required = 12.0 if argv[1:] == ["get", "owner-ref"] else 20.0
        if timeout < required:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
        if argv[1:] == ["get", "owner-ref"]:
            return SimpleNamespace(returncode=0, stdout="host/harness/wt-slow#child\n", stderr="")
        assert argv == [
            "selected-worktrees", "--project", "harness", "record",
            "--worktree-id", "wt-slow", "--json",
        ]
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "worktree": {"id": "wt-slow", "repo": "harness", "last_session_id": "child"},
            }),
            stderr="",
        )

    monkeypatch.setattr(provider_process, "run_captured", slow_run)
    assert owning_project() == "harness"
    assert [timeout for _, timeout in observed] == [
        caller_context._CALLER_CUSTODY_TIMEOUT_S,
        caller_context._CALLER_CUSTODY_TIMEOUT_S,
    ]
    assert caller_context._CALLER_CUSTODY_TIMEOUT_S >= 30.0


@pytest.mark.parametrize("failing_lookup", ["owner-ref", "record"])
def test_custody_timeout_distinguished_from_binding_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing_lookup: str,
) -> None:
    from agent_bridge import agent_registry, provider_process

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "child")
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(caller_context, "_caller_head", _REAL_CALLER_HEAD)
    monkeypatch.setattr(shutil, "which", lambda _: "selected-worktrees")
    monkeypatch.setattr(agent_registry, "_agent_worktrees_bin", lambda: "selected-worktrees")

    def timing_out_run(argv: list[str], *, timeout: float, **_kwargs: Any) -> SimpleNamespace:
        if failing_lookup == "owner-ref" and argv[1:] == ["get", "owner-ref"]:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
        if argv[1:] == ["get", "owner-ref"]:
            return SimpleNamespace(returncode=0, stdout="host/harness/wt-1#child\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    monkeypatch.setattr(provider_process, "run_captured", timing_out_run)
    with pytest.raises(CallerProjectContextError) as exc_info:
        owning_project()
    exc = exc_info.value
    message = str(exc).lower()
    assert exc.reason == "custody_lookup_timeout"
    assert exc.retryable is True
    assert "timed out" in message
    assert "not a binding mismatch" in message
    assert "not admitted" in message
    assert "rebind" not in message
    assert f"Worktree lookup failed ({failing_lookup}): TimeoutExpired" in caplog.text


def test_owner_ref_timeout_with_managed_cwd_not_misclassified_as_missing_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import provider_process

    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _: "selected-worktrees")

    def run(argv: list[str], *, timeout: float, **_kwargs: Any) -> SimpleNamespace:
        if argv[1:] == ["get", "owner-ref"]:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
        if argv[1:] == ["get", "worktree-dir"]:
            return SimpleNamespace(returncode=0, stdout="/work/wt-1\n", stderr="")
        raise AssertionError(f"unexpected argv {argv}")

    monkeypatch.setattr(provider_process, "run_captured", run)
    with pytest.raises(CallerProjectContextError) as exc_info:
        owning_project()
    assert exc_info.value.reason == "custody_lookup_timeout"
    assert exc_info.value.retryable is True
    assert "not a binding mismatch" in str(exc_info.value).lower()
    assert "rebind" not in str(exc_info.value).lower()


def test_absent_owner_ref_followed_by_worktree_dir_timeout_refuses_as_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import provider_process

    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _: "selected-worktrees")

    def run(argv: list[str], *, timeout: float, **_kwargs: Any) -> SimpleNamespace:
        if argv[1:] == ["get", "owner-ref"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[1:] == ["get", "worktree-dir"]:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
        raise AssertionError(f"unexpected argv {argv}")

    monkeypatch.setattr(provider_process, "run_captured", run)
    with pytest.raises(CallerProjectContextError) as exc_info:
        owning_project()
    assert exc_info.value.reason == "custody_lookup_timeout"
    assert exc_info.value.retryable is True
    assert "not a binding mismatch" in str(exc_info.value).lower()
    assert "not admitted" in str(exc_info.value).lower()
    assert "rebind" not in str(exc_info.value).lower()

