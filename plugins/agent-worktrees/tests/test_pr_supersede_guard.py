"""Tests for the pr_supersede_guard preToolUse hook decision logic.

By default, the guard requests host permission before closing an open pull
request authored by someone other than the currently gh-authenticated identity.
Host approval does not establish operator direction. Explicit deny mode retains
the hard refusal.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# The guard ships as a standalone script under scripts/ (deployed to
# ~/.agent-worktrees/bin/), not as a package module -- load it by path.
_GUARD_PATH = Path(__file__).resolve().parents[1] / "scripts" / "pr_supersede_guard.py"
_spec = importlib.util.spec_from_file_location("pr_supersede_guard", _GUARD_PATH)
assert _spec and _spec.loader, f"cannot load guard script at {_GUARD_PATH}"
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _shell(cmd: str, tool: str = "bash") -> dict[str, Any]:
    return {"toolName": tool, "cwd": "C:/repo", "toolArgs": {"command": cmd}}


def _lookup(
    login: str, state: str,
) -> Callable[[str | None, int, str, float | None], dict[str, str]]:
    return lambda repo, number, cwd, dl: {"login": login, "state": state}


def _whoami(login: str) -> Callable[[str, float | None], str]:
    return lambda cwd, dl: login


def test_observation_owner_uses_guard_tool_and_argument_aliases() -> None:
    assert guard.needs_observations(_shell("gh pr close 203 --repo example/project"))
    assert guard.needs_observations({
        "tool_name": "bash", "tool_input": '{"script":"gh pr close 203 --repo example/project"}',
    })
    assert not guard.needs_observations({
        "toolName": "view", "toolArgs": {"command": "gh pr close 203"},
    })


def test_cleanup_classifier_does_not_mask_ordinary_sdk_initialization_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins
    original = builtins.__import__
    def fail_initialization(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "agent_procutil.owned_process":
            raise RuntimeError("fixture unavailable SDK initialization")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fail_initialization)
    assert not guard.owned_cleanup_failure(ValueError("original failure"))


# --- operator confirmation ----------------------------------------------

def test_close_other_authors_open_pr_asks_by_default() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "ask"
    assert "#203" in d["permissionDecisionReason"]
    assert "alice" in d["permissionDecisionReason"]
    assert "current operator" in d["permissionDecisionReason"]
    assert "leave it open" in d["permissionDecisionReason"]


def test_explicit_deny_mode_blocks_other_authors_open_pr() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "deny"


def test_command_text_cannot_assert_operator_direction() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo --operator-approved"),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "ask"


def test_close_own_pr_allows() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("bot", "OPEN"), current_login=_whoami("bot"),
    )
    assert d is None


def test_close_own_pr_case_insensitive_allows() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("Bot", "OPEN"), current_login=_whoami("bot"),
    )
    assert d is None


def test_close_already_closed_pr_allows() -> None:
    # Nothing left to protect -- the PR is already settled.
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("alice", "CLOSED"), current_login=_whoami("bot"),
    )
    assert d is None


def test_close_merged_pr_allows() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("alice", "MERGED"), current_login=_whoami("bot"),
    )
    assert d is None


def test_api_patch_state_closed_asks_by_default() -> None:
    d = guard.decide(
        _shell(
            "gh api repos/example-org/example-repo/pulls/203 -X PATCH "
            "-f state=closed"
        ),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "ask"


def test_api_patch_without_state_closed_allows() -> None:
    # A PATCH that doesn't touch state (e.g. editing the title) is unrelated.
    d = guard.decide(
        _shell(
            "gh api repos/example-org/example-repo/pulls/203 -X PATCH "
            "-f title='new title'"
        ),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d is None


# --- merges are NOT in scope (the guard handles close attempts) -----------

def test_merge_other_authors_pr_allows() -> None:
    d = guard.decide(
        _shell("gh pr merge 203 --repo example-org/example-repo --squash"),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d is None


# --- fail-open on ambiguity ------------------------------------------------

def test_unresolvable_pr_lookup_allows() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=lambda *a: None, current_login=_whoami("bot"),
    )
    assert d is None


def test_unresolvable_whoami_allows() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=lambda *a: None,
    )
    assert d is None


def test_unrelated_command_allows() -> None:
    d = guard.decide(_shell("gh pr list --repo example-org/example-repo"), env={})
    assert d is None


def test_non_shell_tool_allows() -> None:
    d = guard.decide({"toolName": "edit", "cwd": "C:/repo",
                       "toolArgs": {"path": "x.py"}}, env={})
    assert d is None


# --- escape hatches / modes -------------------------------------------------

def test_env_off_disables_guard() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={"PR_SUPERSEDE_GUARD": "off"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d is None


def test_mode_warn_returns_additional_context_not_deny() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={"PR_SUPERSEDE_GUARD_MODE": "warn"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and "permissionDecision" not in d
    assert "additionalContext" in d


def test_mode_ask_returns_ask_decision() -> None:
    d = guard.decide(
        _shell("gh pr close 203 --repo example-org/example-repo"),
        env={"PR_SUPERSEDE_GUARD_MODE": "ask"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "ask"


# --- ambient repo resolution (no --repo flag) -------------------------------

def test_close_without_repo_flag_uses_ambient_lookup() -> None:
    seen: dict[str, str | int | None] = {}

    def lookup(
        repo: str | None, number: int, cwd: str, dl: float | None,
    ) -> dict[str, str]:
        seen["repo"] = repo
        seen["number"] = number
        return {"login": "alice", "state": "OPEN"}

    d = guard.decide(
        _shell("gh pr close 203"),
        env={}, pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "ask"
    assert seen["repo"] is None  # caller's default lookup resolves ambient repo
    assert seen["number"] == 203


# --- main() fail-open on any crash ------------------------------------------

def test_main_never_raises_on_bad_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("mode", ["ask", "warn"])
def test_compound_closures_name_every_protected_target(mode: str) -> None:
    d = guard.decide(
        _shell(
            "gh pr close 203 --repo example/project; "
            "gh api repos/example/other/pulls/204 -X PATCH -f state=closed"
        ),
        env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d
    reason = d["additionalContext" if mode == "warn" else "permissionDecisionReason"]
    assert "#203 in example/project" in reason
    assert "#204 in example/other" in reason


def test_compound_confirmation_refuses_incomplete_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 2.0])
    monkeypatch.setattr(guard.time, "monotonic", lambda: next(clock))
    d = guard.decide(
        _shell("gh pr close 203 --repo example/project; gh pr close 204 --repo example/project"),
        env={}, deadline=1.0,
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "deny"
    assert "Other closure targets could not be checked" in d["permissionDecisionReason"]


@pytest.mark.parametrize("unknown", [203, 204])
def test_compound_confirmation_refuses_unresolved_lookup(unknown: int) -> None:
    def lookup(repo: str | None, number: int, cwd: str, deadline: float | None) -> dict[str, str] | None:
        return None if number == unknown else {"login": "alice", "state": "OPEN"}

    d = guard.decide(
        _shell("gh pr close 203 --repo example/project; gh pr close 204 --repo example/project"),
        env={}, pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "deny"
    assert "Other closure targets could not be checked" in d["permissionDecisionReason"]


def test_compound_confirmation_resolves_current_login_once() -> None:
    calls: list[str] = []

    def whoami(cwd: str, deadline: float | None) -> str:
        calls.append(cwd)
        return "bot"

    d = guard.decide(
        _shell("gh pr close 203 --repo example/project; gh pr close 204 --repo example/project"),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=whoami,
    )
    assert d and d["permissionDecision"] == "ask"
    assert "#203" in d["permissionDecisionReason"] and "#204" in d["permissionDecisionReason"]
    assert len(calls) == 1


@pytest.mark.parametrize("command", [
    'gh pr close 203 --repo example/project --comment "$(gh pr close 204 --repo example/other)"',
    'gh pr close 203 --repo example/project --comment "`gh pr close 204 --repo example/other`"',
    'gh pr close 203 --repo example/project --comment "$(gh api repos/example/other/pulls/204 -X PATCH -f state=closed)"',
    'gh pr close 203 --comment "$(gh pr close 204 --repo example/other)" --repo example/project',
    'gh pr close 203 --comment $(gh pr close 204 --repo example/other) --repo example/project',
])
@pytest.mark.parametrize("protected", [203, 204])
def test_command_substitution_cannot_hide_a_protected_closure(command: str, protected: int) -> None:
    result = guard.decide(
        _shell(command), env={},
        pr_lookup=lambda repo, number, cwd, deadline: {
            "login": "alice" if number == protected else "bot", "state": "OPEN",
        }, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "deny"
    assert "Other closure targets could not be checked" in result["permissionDecisionReason"]


@pytest.mark.parametrize("command", [
    "gh pr close 203 --comment 'Replaced (approved)' --repo example/other",
    'gh pr close 203 --comment "Replaced (approved); --repo example/ambient" --repo example/other',
    "gh api repos/example/other/pulls/203 -X PATCH -f body='Replaced (approved)' -f state=closed",
    'gh api repos/example/other/pulls/203 -X PATCH -f body="Replaced (approved); ready" -f state=closed',
    'gh pr close 203 --comment "$(gh pr close 204 --repo example/ambient)" --repo example/other',
    'gh pr close 203 --comment $(gh pr close 204 --repo example/ambient) --repo example/other',
    'gh pr close 203 --comment "--repo=example/ambient" --repo example/other',
    'gh pr close 203 -c "--repo=example/ambient" --repo example/other',
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_quoted_arguments_preserve_closure_target(command: str, mode: str) -> None:
    observed: list[tuple[str | None, int]] = []

    def lookup(repo: str | None, number: int, cwd: str, deadline: float | None) -> dict[str, str]:
        observed.append((repo, number))
        return {"login": "alice" if repo == "example/other" else "bot", "state": "OPEN"}

    result = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=lookup, current_login=_whoami("bot"),
    )
    expected = "deny" if "$(" in command else mode
    assert result and result["permissionDecision"] == expected
    assert ("example/other", 203) in observed
    assert "#203 in example/other" in result["permissionDecisionReason"]


@pytest.mark.parametrize("tool", ["powershell", "pwsh"])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_powershell_comment_escapes_do_not_hide_repository(tool: str, mode: str) -> None:
    result = guard.decide(
        _shell('gh pr close 203 --comment "Superseded`nby replacement" --repo example/other', tool),
        env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=lambda repo, number, cwd, deadline: {
            "login": "alice" if repo == "example/other" else "bot", "state": "OPEN",
        }, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == mode
    assert "#203 in example/other" in result["permissionDecisionReason"]


@pytest.mark.parametrize("tool", ["bash", "powershell"])
@pytest.mark.parametrize("command", [
    "gh pr close 203 --repo example/other --comment 'Equivalent to gh pr close 204'",
    "gh api repos/example/other/pulls/203 -X PATCH -f body='Equivalent to gh api repos/example/ambient/pulls/204 -f state=closed' -f state=closed",
    "gh pr close 203 --comment 'Replaced by `#204`' --repo example/other",
    "gh pr close 203 --comment 'Replaced by $(gh pr close 204)' --repo example/other",
])
def test_quoted_data_is_not_an_executable_closure(command: str, tool: str) -> None:
    observed: list[int] = []

    def lookup(repo: str | None, number: int, cwd: str, deadline: float | None) -> dict[str, str] | None:
        observed.append(number)
        return {"login": "alice", "state": "OPEN"} if number == 203 else None

    result = guard.decide(
        _shell(command, tool), env={}, pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "ask"
    assert observed == [203]


@pytest.mark.parametrize(("tool", "comment"), [
    ("bash", r'"\$(literal) and \`literal\`"'),
    ("powershell", '"`$(literal) and ``literal``"'),
])
def test_escaped_substitution_markers_remain_literal(tool: str, comment: str) -> None:
    result = guard.decide(
        _shell(f"gh pr close 203 --comment {comment} --repo example/other", tool),
        env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "ask"


@pytest.mark.parametrize("command", [
    "echo gh pr close 203 --repo example/other",
    "echo 'gh pr close 203 --repo example/other'",
    'echo "gh api repos/example/other/pulls/203 -f state=closed"',
])
def test_displayed_closure_text_needs_no_observations(command: str) -> None:
    event = _shell(command)
    assert not guard.needs_observations(event)
    assert guard.decide(
        event, env={}, pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    ) is None


@pytest.mark.parametrize(("tool", "command"), [
    ("bash", "command gh pr close 204 --repo example/other"),
    ("bash", "command -p gh pr close 204 --repo example/other"),
    ("bash", "env -u EXAMPLE_LABEL EXAMPLE_MODE=test gh pr close 204 --repo example/other"),
    ("bash", "EXAMPLE_MODE=test gh pr close 204 --repo example/other"),
    ("bash", "if true; then gh pr close 204 --repo example/other; fi"),
    ("bash", "(gh pr close 204 --repo example/other)"),
    ("bash", "{ gh pr close 204 --repo example/other; }"),
    ("bash", "env gh api repos/example/other/pulls/204 -f state=closed"),
    ("bash", "if true; then gh api repos/example/other/pulls/204 -f state=closed; fi"),
    ("bash", "(gh api repos/example/other/pulls/204 -f state=closed)"),
    ("bash", "bash -c 'gh pr close 204 --repo example/other'"),
    ("bash", "bash -lc 'gh pr close 204 --repo example/other'"),
    ("bash", "sh -ec 'gh pr close 204 --repo example/other'"),
    ("bash", "gh pr close 204 --repo example/other>/dev/null"),
    ("bash", "gh pr close 204 --repo example/other 2>/dev/null"),
    ("bash", "gh api repos/example/other/pulls/204 -f state=closed>/dev/null"),
    ("bash", "gh api repos/example/other/pulls/204 -X PATCH --input - <<< '{\"state\":\"closed\"}'"),
    ("bash", "gh api repos/example/other/pulls/204 -X PATCH --input - <<<'{\"state\":\"closed\"}'"),
    ("bash", "eval 'gh pr close 204 --repo example/other'"),
    ("bash", "2>/dev/null gh pr close 204 --repo example/other"),
    ("bash", "gh pr close 204 --comment '>' --repo example/other"),
    ("bash", "gh pr close 204 --repo example/other</dev/null"),
    ("bash", "gh pr close 204 --repo example/other 2>&1 >/dev/null"),
    ("bash", "/usr/bin/gh pr close 204 --repo example/other"),
    ("bash", "/usr/bin/env /usr/bin/gh pr close 204 --repo example/other"),
    ("bash", "/usr/bin/gh api repos/example/other/pulls/204 -f state=closed"),
    ("bash", "2>/dev/null gh api repos/example/other/pulls/204 -f state=closed"),
    ("bash", "gh api repos/example/other/pulls/204 -f state=closed </dev/null"),
    ("powershell", "C:\\tools\\gh.exe pr close 204 --repo example/other"),
    ("powershell", "gh pr close 204 --repo example/other 2>$null"),
    ("bash", "timeout 15s gh pr close 204 --repo example/other"),
    ("bash", "timeout -k 5 15s gh api repos/example/other/pulls/204 -f state=closed"),
    ("bash", "2>&1 gh pr close 204 --repo example/other"),
    ("bash", "2>&1 gh api repos/example/other/pulls/204 -f state=closed"),
    ("powershell", "gh pr close 204 --repo example/other 2>&1"),
    ("bash", "cmd.exe /d /c gh pr close 204 --repo example/other"),
    ("bash", "cmd /c gh api repos/example/other/pulls/204 -f state=closed"),
    ("powershell", "powershell.exe -NoProfile -Command gh pr close 204 --repo example/other"),
    ("powershell", "pwsh -c gh api repos/example/other/pulls/204 -f state=closed"),
    ("bash", "gh api repos/example/other/pulls/204 -X PATCH -f state=closed --jq '{\"state\":\"open\"}'"),
    ("bash", "gh api repos/example/other/pulls/204 -f state=closed -t '{{.state}}' -q .state"),
    ("powershell", "$result = gh pr close 204 --repo example/other"),
    ("powershell", "if($true){gh pr close 204 --repo example/other}"),
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_wrapped_closures_retain_their_target(tool: str, command: str, mode: str) -> None:
    observed: list[tuple[str | None, int]] = []

    def lookup(repo: str | None, number: int, cwd: str, deadline: float | None) -> dict[str, str]:
        observed.append((repo, number))
        return {"login": "alice", "state": "OPEN"}

    event = _shell(command, tool)
    assert guard.needs_observations(event)
    result = guard.decide(
        event, env={"PR_SUPERSEDE_GUARD_MODE": mode}, pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] in {"ask", "deny"}
    if mode == "deny":
        assert result["permissionDecision"] == "deny"
    assert ("example/other", 204) in observed
    assert "#204 in example/other" in result["permissionDecisionReason"]


@pytest.mark.parametrize("command", [
    "command gh pr close 204 --repo example/other",
    "env gh api repos/example/other/pulls/204 -f state=closed",
    "EXAMPLE_MODE=test gh pr close 204 --repo example/other",
    "if true; then gh pr close 204 --repo example/other; fi",
    "(gh api repos/example/other/pulls/204 -f state=closed)",
    "bash -lc 'gh pr close 204 --repo example/other'",
    "gh pr close 204 --repo example/other>/dev/null",
    "2>/dev/null gh pr close 204 --repo example/other",
    "/usr/bin/gh pr close 204 --repo example/other",
    "/usr/bin/gh api repos/example/other/pulls/204 -f state=closed",
    "timeout 15s gh pr close 204 --repo example/other",
    "timeout 15s gh api repos/example/other/pulls/204 -f state=closed",
    "2>&1 gh pr close 204 --repo example/other",
    "2>&1 gh api repos/example/other/pulls/204 -f state=closed",
    "cmd.exe /d /c gh pr close 204 --repo example/other",
    "powershell.exe -NoProfile -Command gh api repos/example/other/pulls/204 -f state=closed",
])
def test_compound_confirmation_includes_wrapped_closures(command: str) -> None:
    result = guard.decide(
        _shell("gh pr close 203 --repo example/project; " + command), env={},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "ask"
    assert "#203 in example/project" in result["permissionDecisionReason"]
    assert "#204 in example/other" in result["permissionDecisionReason"]


def test_output_filters_do_not_override_a_closing_request() -> None:
    attempts, _ = guard._find_close_attempts(
        "gh api repos/example/other/pulls/204 -f state=closed --jq '{\"state\":\"open\"}'",
    )
    assert attempts == [{"number": 204, "repo": "example/other"}]
    assert not guard._find_close_attempts(
        "gh api repos/example/other/pulls/204 --jq '.state' -t 'state=closed'",
    )[0]


@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_exhausted_parser_keeps_targets_already_found(
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    literal_invocation = guard._literal_invocation

    def bounded(segment: str, shell: str, scan_budget: list[int]) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget)
        return tokens

    monkeypatch.setattr(guard, "_literal_invocation", bounded)
    command = "gh pr close 203 --repo example/project; eval 'gh pr close 204 --repo example/other'"
    attempts, incomplete = guard._find_close_attempts(command)
    assert incomplete and {"number": 203, "repo": "example/project"} in attempts
    result = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "deny"
    assert "#203 in example/project" in result["permissionDecisionReason"]


@pytest.mark.parametrize("mode", ["ask", "deny"])
@pytest.mark.parametrize("reverse", [False, True])
def test_unparseable_batch_event_keeps_other_events_targets(
    mode: str, reverse: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    literal_invocation = guard._literal_invocation

    def bounded(segment: str, shell: str, scan_budget: list[int]) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget)
        return tokens

    monkeypatch.setattr(guard, "_literal_invocation", bounded)
    events = [
        _shell("gh pr close 203 --repo example/project"),
        _shell("gh pr close 204 --repo example/other"),
    ]
    if reverse:
        events.reverse()
    result = guard.decide(
        events[0], events=events, env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "deny"
    assert "#203 in example/project" in result["permissionDecisionReason"]
    with pytest.raises(ValueError):
        guard.decide(
            events[0], events=[_shell("gh pr close 204 --repo example/other")],
            env={"PR_SUPERSEDE_GUARD_MODE": mode},
            pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
        )


@pytest.mark.parametrize("command", [
    "command -v gh pr close 204 --repo example/other",
    "env echo 'gh pr close 204 --repo example/other'",
    "if true; then echo 'gh api repos/example/other/pulls/204 -f state=closed'; fi",
])
def test_wrappers_do_not_turn_displayed_data_into_a_close(command: str) -> None:
    assert not guard.needs_observations(_shell(command))


@pytest.mark.parametrize("command", [
    "if($true){gh pr close 203 --repo example/first} else{gh pr close 204 --repo example/second}",
    "if($true){gh api repos/example/first/pulls/203 -f state=closed} else{gh api repos/example/second/pulls/204 -f state=closed}",
])
@pytest.mark.parametrize("protected", [203, 204])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_conditional_groups_keep_each_repository(
    command: str, protected: int, mode: str,
) -> None:
    observed: list[tuple[str | None, int]] = []
    expected_repo = "example/first" if protected == 203 else "example/second"

    def lookup(repo: str | None, number: int, cwd: str, deadline: float | None) -> dict[str, str]:
        observed.append((repo, number))
        return {
            "login": "alice" if (repo, number) == (expected_repo, protected) else "bot",
            "state": "OPEN",
        }

    result = guard.decide(
        _shell(command, "powershell"), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "deny"
    assert (expected_repo, protected) in observed
    assert f"#{protected} in {expected_repo}" in result["permissionDecisionReason"]


@pytest.mark.parametrize("runtime", [True, False])
def test_native_batch_preserves_each_confirmation_reason(
    monkeypatch: pytest.MonkeyPatch, runtime: bool,
) -> None:
    spec = importlib.util.spec_from_file_location("confirmation_hook_client", _GUARD_PATH.with_name("hook_client.py"))
    assert spec and spec.loader
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    if not runtime:
        monkeypatch.setattr(client, "_RUNTIME", None)
    first = {"permissionDecision": "ask", "permissionDecisionReason": "Confirm PR #203"}
    second = {"permissionDecision": "ask", "permissionDecisionReason": "Confirm PR #204"}
    result = client._merge_pre_decisions(first, second)
    assert result["permissionDecision"] == "ask"
    assert result["permissionDecisionReason"] == "Confirm PR #203\n\nConfirm PR #204"
    assert client._merge_pre_decisions(first, first) == first
    denial = {"permissionDecision": "deny", "permissionDecisionReason": "Protected closure"}
    assert client._merge_pre_decisions(result, denial) == denial
    oversized = {"permissionDecision": "ask", "permissionDecisionReason": "Confirm " * 600}
    assert client._merge_pre_decisions(first, oversized)["permissionDecision"] == "deny"
    assert client._merge_pre_decisions(first, result) == result
    assert client._merge_pre_decisions(result, first) == result
    long_first = {"permissionDecision": "ask", "permissionDecisionReason": "A" * 2000}
    long_second = {"permissionDecision": "ask", "permissionDecisionReason": "B" * 2000}
    long_result = client._merge_pre_decisions(long_first, long_second)
    assert long_result["permissionDecision"] == "ask"
    assert client._merge_pre_decisions(long_first, long_result) == long_result


def test_missing_runtime_preserves_diagnostics_and_intact_decisions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    spec = importlib.util.spec_from_file_location("missing_merger_hook_client", _GUARD_PATH.with_name("hook_client.py"))
    assert spec and spec.loader
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    monkeypatch.setattr(client, "_RUNTIME", None)
    warning = {"additionalContext": "unavailable component"}
    assert client._merge_pre_decisions({}, warning) == warning
    for decision in ("ask", "deny"):
        intact = {"permissionDecision": decision, "permissionDecisionReason": "intact guard"}
        assert client._merge_pre_decisions(intact, warning) == {**intact, **warning}
        assert client._merge_pre_decisions(warning, intact) == {**intact, **warning}
    original_loader = client._load_sibling
    monkeypatch.setattr(client, "_load_sibling", lambda name: (
        original_loader(name) if name == "tool_call_forms.py" else None
    ))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    result = client._fallback_pre({
        "toolCalls": [{"name": "view", "args": {"path": "example.txt"}}],
    }, tmp_path)
    assert "permissionDecision" not in result
    assert "unavailable" in result["additionalContext"]


def _policy_fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any]:
    def load(filename: str) -> Any:
        spec = importlib.util.spec_from_file_location("fixture_" + filename[:-3], _GUARD_PATH.with_name(filename))
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    client, policy, forms = (load(name) for name in (
        "hook_client.py", "hook_pre_policy.py", "tool_call_forms.py",
    ))
    monkeypatch.setitem(sys.modules, "agent_procutil.owned_budget", SimpleNamespace(
        OwnedExecutionBudget=lambda *args: object(),
    ))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PRE_SETTLEMENT_DEADLINE", raising=False)
    monkeypatch.delenv("PR_SUPERSEDE_GUARD", raising=False)
    monkeypatch.delenv("PR_SUPERSEDE_GUARD_MODE", raising=False)
    modules = {"pr_supersede_guard.py": guard, "tool_call_forms.py": forms}
    return client, policy, lambda name: modules.get(name, SimpleNamespace(decide=lambda *a, **k: None))


@pytest.mark.parametrize("unknown", [203, 204, 0])
def test_native_batch_refuses_partial_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unknown: int,
) -> None:
    client, policy, load = _policy_fixture(monkeypatch)
    monkeypatch.setattr(guard, "_default_pr_lookup", lambda repo, number, *a, **k: (
        None if unknown in (0, number) else {"login": "alice", "state": "OPEN"}
    ))
    monkeypatch.setattr(guard, "_default_current_login", lambda *a, **k: "bot")
    result = policy.decide({
        "cwd": str(tmp_path), "toolCalls": [
            {"name": "view", "args": {"path": "example.txt"}},
            {"name": "bash", "args": {"command": "gh pr close 203 --repo example/project"}},
            {"name": "bash", "args": {"command": "gh pr close 204 --repo example/project"}},
        ],
    }, home=tmp_path, load_sibling=load, merge_decisions=client._merge_pre_decisions, budget_seconds=25)
    if unknown == 0:
        assert "permissionDecision" not in result
    else:
        assert result["permissionDecision"] == "deny"
        assert "Other closure targets could not be checked" in result["permissionDecisionReason"]


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("owned", [False, True])
def test_observation_error_preserves_pending_closure_denial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, batched: bool, owned: bool,
) -> None:
    client, policy, load = _policy_fixture(monkeypatch)

    class CleanupError(RuntimeError):
        pretool_decision: dict[str, Any]

    error = CleanupError("fixture requires enclosing settlement")

    def lookup(repo: str | None, number: int, *args: Any, **kwargs: Any) -> dict[str, str]:
        if number == 204:
            raise error
        return {"login": "alice", "state": "OPEN"}

    monkeypatch.setattr(guard, "_default_pr_lookup", lookup)
    monkeypatch.setattr(guard, "_default_current_login", lambda *a, **k: "bot")
    monkeypatch.setattr(guard, "owned_cleanup_failure", lambda value: owned and value is error)
    commands = ["gh pr close 203 --repo example/project", "gh pr close 204 --repo example/project"]
    payload = {
        "cwd": str(tmp_path),
        **({"toolCalls": [{"name": "bash", "args": {"command": command}} for command in commands]}
           if batched else _shell("; ".join(commands))),
    }
    if owned:
        with pytest.raises(CleanupError) as caught:
            policy.decide(
                payload, home=tmp_path, load_sibling=load,
                merge_decisions=client._merge_pre_decisions, budget_seconds=25,
            )
        pending = caught.value.pretool_decision
    else:
        pending = policy.decide(
            payload, home=tmp_path, load_sibling=load,
            merge_decisions=client._merge_pre_decisions, budget_seconds=25,
        )
    assert pending["permissionDecision"] == "deny"
    assert "#203" in pending["permissionDecisionReason"]
    assert "Other closure targets could not be checked" in pending["permissionDecisionReason"]
    assert ("cleanup requires enclosing settlement" if owned else "evaluation failed") in pending["additionalContext"]


@pytest.mark.parametrize("mode", ["ask", "deny"])
@pytest.mark.parametrize("reverse", [False, True])
def test_policy_entrypoint_recovers_unparseable_batch_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, reverse: bool,
) -> None:
    client, policy, load = _policy_fixture(monkeypatch)
    monkeypatch.setenv("PR_SUPERSEDE_GUARD_MODE", mode)
    literal_invocation = guard._literal_invocation

    def bounded(segment: str, shell: str, scan_budget: list[int]) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget)
        return tokens

    monkeypatch.setattr(guard, "_literal_invocation", bounded)
    monkeypatch.setattr(guard, "_default_pr_lookup", lambda *a, **k: {"login": "alice", "state": "OPEN"})
    monkeypatch.setattr(guard, "_default_current_login", lambda *a, **k: "bot")
    commands = ["gh pr close 203 --repo example/project", "gh pr close 204 --repo example/other"]
    if reverse:
        commands.reverse()
    assert guard.needs_observations(_shell("gh pr close 204 --repo example/other"))
    result = policy.decide({
        "cwd": str(tmp_path),
        "toolCalls": [{"name": "bash", "args": {"command": command}} for command in commands],
    }, home=tmp_path, load_sibling=load, merge_decisions=client._merge_pre_decisions, budget_seconds=25)
    assert result["permissionDecision"] == "deny"
    assert "#203 in example/project" in result["permissionDecisionReason"]


def test_oversized_closure_confirmation_refuses_instead_of_truncating() -> None:
    command = "; ".join(f"gh pr close {number} --repo example/project" for number in range(100, 140))
    d = guard.decide(
        _shell(command), env={},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert d and d["permissionDecision"] == "deny"
    assert "complete confirmation" in d["permissionDecisionReason"]
