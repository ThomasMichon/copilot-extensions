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


def test_ordinary_commands_do_not_import_shell_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    original = builtins.__import__

    def reject_parser(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "anchor_shell_parser":
            pytest.fail("ordinary command imported the closure parser")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_parser)
    spec = importlib.util.spec_from_file_location("lazy_pr_guard", _GUARD_PATH)
    assert spec and spec.loader
    lazy_guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lazy_guard)
    for command in ("echo ready", "git status --short", "Get-Date"):
        assert not lazy_guard.needs_observations(_shell(command))
        assert lazy_guard.decide(_shell(command), env={}) is None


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
    ("bash", "cmd.exe /d /c gh pr close 204 --comment \"Replaced (approved)\" --repo example/other"),
    ("bash", "cmd.exe /d /c gh api repos/example/other/pulls/204 -f body=\"Replaced (approved)\" -f state=closed"),
    ("powershell", "pwsh -c gh pr close 204 --comment 'Replaced (approved)' --repo example/other"),
    ("powershell", "pwsh -c gh api repos/example/other/pulls/204 -f body='Replaced (it''s approved)' -f state=closed"),
    ("bash", "powershell.exe -NoProfile -Command \"gh pr close 204 --repo example/other\""),
    ("powershell", "pwsh -Command 'gh pr close 204 --comment \"Replaced (approved)\" --repo example/other'"),
    ("bash", "cmd.exe /d /c \"gh api repos/example/other/pulls/204 -f state=closed\""),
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

    def bounded(
        segment: str, shell: str, scan_budget: list[int],
        assignments: dict[str, str] | None = None,
    ) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget, assignments)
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

    def bounded(
        segment: str, shell: str, scan_budget: list[int],
        assignments: dict[str, str] | None = None,
    ) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget, assignments)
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

    def bounded(
        segment: str, shell: str, scan_budget: list[int],
        assignments: dict[str, str] | None = None,
    ) -> list[str]:
        if "204" in segment:
            raise ValueError("shell substitution scan budget exhausted")
        tokens: list[str] = literal_invocation(segment, shell, scan_budget, assignments)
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


@pytest.mark.parametrize(("command", "expected"), [
    ("gh pr close -R example/other 204", "example/other"),
    ("gh pr close -Rexample/other 204", "example/other"),
    ("gh pr close --repo example/other 204", "example/other"),
    ("gh pr close --repo=example/other -c done 204", "example/other"),
    ("gh pr close 204 -R ghe.example/example/other", "ghe.example/example/other"),
    ("gh pr close https://github.com/example/other/pull/204", "github.com/example/other"),
    ("GH_REPO=example/other gh pr close 204", "example/other"),
    ("gh api -X PATCH repos/example/other/pulls/204 -f state=closed", "example/other"),
    ("gh api --method PATCH -f state=closed /repos/example/other/pulls/204", "example/other"),
    (
        "gh api --hostname ghe.example -f state=closed repos/example/other/pulls/204",
        "ghe.example/example/other",
    ),
    ("gh api -f state=closed repos/{owner}/{repo}/pulls/204", None),
])
def test_repository_selectors_and_option_order_resolve_the_target(
    command: str, expected: str | None,
) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 204, "repo": expected}]


@pytest.mark.parametrize("command", [
    "export GH_REPO=example/other; gh pr close 204",
    "$env:GH_REPO='example/other'; gh pr close 204",
    "GH_HOST=ghe.example gh pr close 204",
    "gh pr close 204 -R not-a-repository",
    "gh api --hostname ghe.example -f state=closed repos/{owner}/{repo}/pulls/204",
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_unresolved_repository_requests_confirmation_without_lookup(
    command: str, mode: str,
) -> None:
    def lookup(*_: Any) -> dict[str, str]:
        raise AssertionError("an unresolved repository must not be looked up")

    result = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == mode
    assert "#204" in result["permissionDecisionReason"]
    assert "could not resolve" in result["permissionDecisionReason"]

@pytest.mark.parametrize(("command", "expected"), [
    ("GH_HOST=ghe.example gh pr close 204 -R example/other", "ghe.example/example/other"),
    (
        "GH_HOST=ghe.example gh api repos/example/other/pulls/204 -X PATCH -f state=closed",
        "ghe.example/example/other",
    ),
    (
        "gh api repos/example/other/pulls/204 --hostname ghe.example -X PATCH -f state=closed",
        "ghe.example/example/other",
    ),
    ("export GH_HOST=ghe.example; gh pr close 204 -R example/other", guard.UNRESOLVED_REPO),
])
def test_host_selection_qualifies_explicit_targets(command: str, expected: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 204, "repo": expected}]


def test_environment_name_case_follows_the_shell() -> None:
    posix, _ = guard._find_close_attempts("gh_repo=example/owned gh pr close 203", "bash")
    assert posix == [{"number": 203, "repo": None}]
    windows, _ = guard._find_close_attempts(
        "$env:gh_repo='example/other'; gh pr close 204", "powershell",
    )
    assert windows == [{"number": 204, "repo": guard.UNRESOLVED_REPO}]


def test_cmd_wrapper_with_embedded_quote_is_incomplete() -> None:
    command = 'cmd.exe /d /c gh pr close 204 --comment "say \\"hi\\"" --repo example/other'
    _, incomplete = guard._find_close_attempts(command, "bash")
    assert incomplete


def test_quoted_comment_text_is_not_a_repository_override() -> None:
    attempts, _ = guard._find_close_attempts("gh pr close 203 --comment 'GH_REPO was unset'")
    assert attempts == [{"number": 203, "repo": None}]
    assert guard.decide(
        _shell("gh pr close 203 --comment 'GH_REPO was unset'"),
        env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("bot", "OPEN"), current_login=_whoami("bot"),
    ) is None


@pytest.mark.parametrize("command,tool", [
    (
        "gh pr close 203 --repo example/project --comment "
        "\"Docs mention SetEnvironmentVariable('GH_HOST', 'ghe.example')\"",
        "bash",
    ),
    (
        "gh pr close 203 --repo example/project --comment "
        "'Docs mention set \"GH_REPO=example/other\"'",
        "bash",
    ),
    (
        "gh pr close 203 --repo example/project --comment "
        "\"Docs mention SetEnvironmentVariable('GH_HOST', 'ghe.example')\"",
        "powershell",
    ),
])
def test_quoted_setter_text_is_not_an_override(command: str, tool: str) -> None:
    attempts, _ = guard._find_close_attempts(command, tool)
    assert attempts == [{"number": 203, "repo": "example/project"}]


def test_executable_setter_still_overrides() -> None:
    attempts, _ = guard._find_close_attempts(
        "[Environment]::SetEnvironmentVariable('GH_HOST', 'ghe.example'); "
        "gh pr close 204 -R example/other",
        "powershell",
    )
    assert attempts == [{"number": 204, "repo": guard.UNRESOLVED_REPO}]


def test_repeated_targets_are_observed_once() -> None:
    calls: list[int] = []

    def lookup(repo: str | None, number: int, cwd: str, dl: float | None) -> dict[str, str]:
        calls.append(number)
        return {"login": "alice", "state": "OPEN"}

    decision = guard.decide(
        _shell("gh pr close 203 -R example/project; gh pr close 203 -R example/project"),
        env={"PR_SUPERSEDE_GUARD_MODE": "ask"},
        pr_lookup=lookup, current_login=_whoami("bot"),
    )
    assert calls == [203]
    assert decision and decision["permissionDecision"] == "ask"


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_ordinary_failure_first_still_checks_later_targets(batched: bool, mode: str) -> None:
    def lookup(repo: str | None, number: int, cwd: str, dl: float | None) -> dict[str, str]:
        if number == 204:
            raise RuntimeError("fixture lookup failure")
        return {"login": "alice", "state": "OPEN"}

    commands = ["gh pr close 204 -R example/project", "gh pr close 203 -R example/project"]
    kwargs: dict[str, Any] = (
        {"events": [_shell(command) for command in commands]} if batched else {}
    )
    payload = _shell(commands[0]) if batched else _shell("; ".join(commands))

    def run() -> dict[str, str] | None:
        result: dict[str, str] | None = guard.decide(
            payload, env={"PR_SUPERSEDE_GUARD_MODE": mode},
            pr_lookup=lookup, current_login=_whoami("bot"), **kwargs,
        )
        return result

    if mode == "deny":
        decision = run()
    else:
        with pytest.raises(RuntimeError) as caught:
            run()
        decision = getattr(caught.value, "pretool_decision")
    assert decision is not None
    assert decision["permissionDecision"] == "deny"
    assert "#203" in decision["permissionDecisionReason"]


def test_owned_cleanup_failure_first_propagates_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("fixture cleanup failure")
    calls: list[int] = []

    def lookup(repo: str | None, number: int, cwd: str, dl: float | None) -> dict[str, str]:
        calls.append(number)
        if number == 204:
            raise error
        return {"login": "alice", "state": "OPEN"}

    monkeypatch.setattr(guard, "owned_cleanup_failure", lambda value: value is error)
    with pytest.raises(RuntimeError):
        guard.decide(
            _shell("gh pr close 204 -R example/project; gh pr close 203 -R example/project"),
            env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
            pr_lookup=lookup, current_login=_whoami("bot"),
        )
    assert calls == [204]


@pytest.mark.parametrize("prefix", [
    "nice -n 10", "nice -10", "nice --adjustment 5", "/usr/bin/nice -n 10",
    "ionice -c 2 -n 7", "stdbuf -o L", "stdbuf -oL", "setsid -w",
    "chrt -f 10", "taskset -c 0-3", "taskset -a 0x3", "timeout -s INT 30",
    "sudo -u builder nice -n 5 env GH_PAGER=",
    "/usr/bin/time -f %e", "time -o out.txt", "coproc",
])
def test_process_wrappers_do_not_hide_close(prefix: str) -> None:
    attempts, _ = guard._find_close_attempts(f"{prefix} gh pr close 204 -R example/other")
    assert attempts == [{"number": 204, "repo": "example/other"}]
    decision = guard.decide(
        _shell(f"{prefix} gh pr close 204 -R example/other"),
        env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", [
    "@gh pr close 204 -R example/other",
    "call gh pr close 204 -R example/other",
    "@call gh pr close 204 -R example/other",
    'cmd /c "@gh pr close 204 -R example/other"',
    'cmd /c "call gh pr close 204 -R example/other"',
])
def test_cmd_echo_prefix_and_call_do_not_hide_close(command: str) -> None:
    attempts, _ = guard._find_close_attempts(command, "cmd")
    assert attempts == [{"number": 204, "repo": "example/other"}]


@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_cmd_apostrophe_does_not_absorb_selector(mode: str) -> None:
    command = "gh pr close 203 --comment it's-done --repo example/other"
    attempts, _ = guard._find_close_attempts(command, "cmd")
    assert attempts == [{"number": 203, "repo": "example/other"}]
    decision = guard.decide(
        _shell(command, "cmd"), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == mode


def test_cmd_apostrophe_does_not_merge_segments() -> None:
    command = "gh pr close 203 --comment it's & gh pr close 204 -R example/other"
    attempts, _ = guard._find_close_attempts(command, "cmd")
    assert {"number": 204, "repo": "example/other"} in attempts
    assert len(attempts) == 2


@pytest.mark.parametrize("command", [
    "xargs gh pr close 203 --repo example/other </dev/null",
    "xargs -n 1 -P 2 -I{} gh pr close 203 -R example/other",
    "xargs --max-args=1 -d '\\n' gh pr close 203 -R example/other",
    "trap 'gh pr close 203 --repo example/other' EXIT; exit",
    "trap -- 'gh pr close 203 --repo example/other' EXIT",
    "sudo -p Password: gh pr close 203 -R example/other",
    "sudo --prompt=Password: -u root gh pr close 203 -R example/other",
    "doas -u root gh pr close 203 -R example/other",
    "find . -maxdepth 0 -exec gh pr close 203 --repo example/other \\;",
    "find . -maxdepth 0 -execdir gh pr close 203 --repo example/other {} +",
    "find . -ok sudo -p x gh pr close 203 -R example/other ';'",
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_xargs_and_trap_actions_do_not_hide_close(command: str, mode: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert {"number": 203, "repo": "example/other"} in attempts
    decision = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == mode


def test_displayed_trap_text_is_not_a_close() -> None:
    attempts, _ = guard._find_close_attempts("echo \"trap 'gh pr close 203 -R example/other' EXIT\"")
    assert attempts == []


@pytest.mark.parametrize("command", [
    "GH_REPO=example/owned env -u GH_REPO gh pr close 203",
    "GH_REPO=example/owned env -uGH_REPO gh pr close 203",
    "GH_REPO=example/owned env --unset=GH_REPO gh pr close 203",
    "GH_REPO=example/owned env -i gh pr close 203",
    "GH_HOST=ghe.example env -u GH_HOST gh pr close 203 -R example/owned",
    "env -u GH_REPO gh pr close 203",
    "env -i gh pr close 203",
    "env -u GH_HOST gh pr close 203 -R example/owned",
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_env_unset_does_not_keep_the_inline_selection(command: str, mode: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 203, "repo": guard.UNRESOLVED_REPO}]
    decision = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("bot", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == mode


def test_unspecified_shell_alias_also_reads_cmd_quoting() -> None:
    command = "gh pr close 203 --comment it's-done --repo example/other"
    attempts, _ = guard._find_close_attempts(command, "shell")
    assert {"number": 203, "repo": "example/other"} in attempts
    decision = guard.decide(
        _shell(command, "shell"), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("someone-else", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == "deny"


def test_assignment_text_inside_an_argument_is_not_a_host_override() -> None:
    command = "gh pr close 203 --repo example/project --comment GH_HOST=ghe.example"
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 203, "repo": "example/project"}]
    assert guard._env_overrides(command, "bash") == set()


def test_here_string_operand_is_not_an_argument() -> None:
    command = "gh pr close 203 --repo example/other <<< '--repo=example/owned'"
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 203, "repo": "example/other"}]


@pytest.mark.parametrize("command, repo", [
    ("env GH_REPO=example/other sh -c 'gh pr close 203'", "example/other"),
    ("GH_REPO=example/other bash -c 'gh pr close 203'", "example/other"),
    ("GH_HOST=ghe.example bash -c 'gh pr close 203 -R example/other'",
     "ghe.example/example/other"),
    ("GH_REPO=example/other sh -c 'export GH_REPO=x; gh pr close 203'",
     guard.UNRESOLVED_REPO),
])
def test_nested_shell_keeps_inline_selectors(command: str, repo: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 203, "repo": repo}]


def test_nested_shell_selector_drives_the_decision() -> None:
    command = "env GH_REPO=example/other sh -c 'gh pr close 203'"
    decision = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("someone-else", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == "deny"


def test_commands_without_close_skip_parsing() -> None:
    assert guard._find_close_attempts("git status") == ([], False)


@pytest.mark.parametrize("command", [
    "flock /tmp/pr-close.lock gh pr close 204 -R example/other",
    "flock -w 5 -E 3 /tmp/pr-close.lock gh pr close 204 -R example/other",
    "flock --timeout 5 -x /tmp/pr-close.lock gh pr close 204 -R example/other",
    "flock /tmp/pr-close.lock -c 'gh pr close 204 -R example/other'",
    "flock -n /tmp/pr-close.lock --command 'gh pr close 204 -R example/other'",
    "flock /tmp/pr-close.lock --command='gh pr close 204 -R example/other'",
    "flock --command='gh pr close 204 -R example/other' /tmp/pr-close.lock",
    "flock /tmp/pr-close.lock -c'gh pr close 204 -R example/other'",
    "env --split-string='gh pr close 204 -R example/other'",
    "env -S'gh pr close 204 -R example/other'",
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_flock_does_not_hide_close(command: str, mode: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 204, "repo": "example/other"}]
    decision = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == mode


@pytest.mark.parametrize("condition", [
    "exist marker.txt", "not exist marker.txt", "errorlevel 1", "defined X",
    "/i a==b", "a==b", "/i not a EQU b", "cmdextversion 2",
])
@pytest.mark.parametrize("wrap", [False, True])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_cmd_if_condition_does_not_hide_close(condition: str, wrap: bool, mode: str) -> None:
    command = f"if {condition} gh pr close 204 -R example/other"
    if wrap:
        command = f'cmd /c "{command}"'
    attempts, _ = guard._find_close_attempts(command, "cmd")
    assert attempts == [{"number": 204, "repo": "example/other"}]
    decision = guard.decide(
        _shell(command, "cmd"),
        env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] == mode


def test_substituted_input_body_still_closes() -> None:
    attempts, _ = guard._find_close_attempts(
        "gh api repos/example/other/pulls/204 -X PATCH "
        "--input <(printf '%s' '{\"state\":\"closed\"}')"
    )
    assert attempts == [{"number": 204, "repo": "example/other"}]


@pytest.mark.parametrize("command", [
    "gh pr close 203 --repo example/project --comment GH_HOST",
    "gh pr close 203 --repo example/project # GH_HOST note",
])
def test_unquoted_variable_mentions_are_not_overrides(command: str) -> None:
    attempts, _ = guard._find_close_attempts(command)
    assert attempts == [{"number": 203, "repo": "example/project"}]
    assert guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("bot", "OPEN"), current_login=_whoami("bot"),
    ) is None


@pytest.mark.parametrize("command,tool", [
    ("unset GH_HOST; gh pr close 204 -R example/other", "bash"),
    ("export GH_HOST; gh pr close 204 -R example/other", "bash"),
    ("$env:GH_HOST = 'ghe.example'; gh pr close 204 -R example/other", "powershell"),
    ("Remove-Item Env:GH_HOST; gh pr close 204 -R example/other", "powershell"),
    ("set GH_HOST=ghe.example& gh pr close 204 -R example/other", "cmd"),
])
def test_variable_setters_still_override(command: str, tool: str) -> None:
    attempts, _ = guard._find_close_attempts(command, tool)
    assert attempts == [{"number": 204, "repo": guard.UNRESOLVED_REPO}]


def test_acting_login_is_resolved_per_host() -> None:
    calls: list[str | None] = []

    def whoami(cwd: str, dl: float | None, host: str | None = None) -> str:
        calls.append(host)
        return "enterprise-bot" if host == "ghe.example" else "bot"

    def lookup(repo: str | None, number: int, cwd: str, dl: float | None) -> dict[str, str]:
        return {"login": "enterprise-bot" if number == 204 else "bot", "state": "OPEN"}

    events = [
        _shell("gh pr close 203 -R example/project"),
        _shell("GH_HOST=ghe.example gh pr close 204 -R example/other"),
    ]
    assert guard.decide(
        events[0], env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=lookup, current_login=whoami, events=events,
    ) is None
    assert calls == [None, "ghe.example"]


def test_lookup_url_supplies_host_for_unqualified_targets() -> None:
    hosts: list[str | None] = []

    def whoami(cwd: str, dl: float | None, host: str | None = None) -> str:
        hosts.append(host)
        return "enterprise-bot"

    result = guard.decide(
        _shell("gh pr close 205"), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=lambda *a: {"login": "enterprise-bot", "state": "OPEN", "host": "ghe.example"},
        current_login=whoami,
    )
    assert result is None and hosts == ["ghe.example"]


@pytest.mark.parametrize("command", [
    "gh pr close https://github.com/example/other/pull/206",
    "gh api --hostname github.com -X PATCH -f state=closed repos/example/other/pulls/206",
])
def test_explicit_github_com_target_uses_github_com_identity(command: str) -> None:
    hosts: list[str | None] = []

    def whoami(cwd: str, dl: float | None, host: str | None = None) -> str:
        # Without a host, an inherited GH_HOST would select the enterprise account.
        hosts.append(host)
        return "bot" if host == "github.com" else "enterprise-bot"

    result = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("enterprise-bot", "OPEN"), current_login=whoami,
    )
    assert hosts == ["github.com"]
    assert result and result["permissionDecision"] == "deny"
    assert "#206" in result["permissionDecisionReason"]


def test_api_endpoint_query_string_still_targets_the_pull_request() -> None:
    command = "gh api 'repos/example/project/pulls/203?per_page=100' -X PATCH -f state=closed"
    assert guard._find_close_attempts(command)[0] == [{"number": 203, "repo": "example/project"}]
    result = guard.decide(
        _shell(command), env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert result and result["permissionDecision"] == "deny"


@pytest.mark.parametrize("tool", ["shell", "run_command", "terminal"])
def test_shell_alias_finds_closures_nested_in_substitutions(tool: str) -> None:
    command = (
        'gh pr close 203 --repo example/project --comment "$(gh pr close 204 --repo example/other)"'
    )
    attempts, incomplete = guard._find_close_attempts(command, tool)
    assert {"number": 203, "repo": "example/project"} in attempts
    assert {"number": 204, "repo": "example/other"} in attempts
    assert incomplete


@pytest.mark.parametrize("command,tool", [
    (
        'agent-pull-requests create --title "fix" --body "$(cat <<\'EOF\'\n'
        "Closes #123\nDon't break `close()` or \"quoted\" or (unclosed paren\nEOF\n)\" --json",
        "bash",
    ),
    (
        "cat <<'EOF' | agent-pull-requests create --title fix --body-file -\n"
        "Closes #123\n(gh pr close 203 --repo example/other)\nDon't break (foo\nEOF\n",
        "bash",
    ),
    (
        "agent-pull-requests create --title fix --body \"$(cat <<-'EOF'\n"
        "\tCloses #123\n\tDon't break (foo\n\tEOF\n)\" --json",
        "bash",
    ),
    (
        "$body = @'\nCloses #123\nDon't break (foo\n"
        "$(gh pr close 203 --repo example/other)\n'@\n"
        "agent-pull-requests create --title 'fix' --body $body --json",
        "powershell",
    ),
    (
        '$body = @"\nCloses #123\nDon\'t break (foo\n"@\n'
        "agent-pull-requests create --title 'fix' --body $body --json",
        "powershell",
    ),
    ("agent-pull-requests merge --consent --json", "powershell"),
    ("agent-pull-requests merge --consent --json", "bash"),
])
def test_heredocs_here_strings_and_apr_commands_do_not_error(command: str, tool: str) -> None:
    payload = _shell(command, tool)
    assert not guard.needs_observations(payload)
    assert guard.decide(
        payload, env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    ) is None


@pytest.mark.parametrize("command,tool", [
    ("cat <<EOF\n$(gh pr close 203 --repo example/other)\nEOF\n", "bash"),
    ("cat <<EOF | grep ok\n$(gh pr close 203 --repo example/other)\nEOF\n", "bash"),
    ('$x = @"\n$(gh pr close 203 --repo example/other)\n"@\n', "powershell"),
    (": <<< close\ngh pr close 203 --repo example/other\n", "bash"),
    ("cat <<EOF\nhello\nEO\\\nF\ngh pr close 203 --repo example/other\n", "bash"),
    ("cat <<EOF\n${missing:-$(gh pr close 203 --repo example/other)}\nEOF\n", "bash"),
    ("bash <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n", "bash"),
])
@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_expandable_heredoc_and_here_string_substitutions_still_guard_close(
    command: str, tool: str, mode: str,
) -> None:
    payload = _shell(command, tool)
    assert guard.needs_observations(payload)
    decision = guard.decide(
        payload, env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    )
    assert decision and decision["permissionDecision"] in {"ask", "deny"}
    assert "#203" in decision["permissionDecisionReason"]


def test_heredoc_with_inline_comment_on_delimiter_line_does_not_error() -> None:
    cmd = (
        'agent-pull-requests create --title "fix" --body "$(cat <<\'EOF\' # note\n'
        "Don't break (foo close\nEOF\n)\" --json"
    )
    payload = _shell(cmd, "bash")
    assert not guard.needs_observations(payload)
    assert guard.decide(
        payload, env={"PR_SUPERSEDE_GUARD_MODE": "deny"},
        pr_lookup=_lookup("alice", "OPEN"), current_login=_whoami("bot"),
    ) is None

