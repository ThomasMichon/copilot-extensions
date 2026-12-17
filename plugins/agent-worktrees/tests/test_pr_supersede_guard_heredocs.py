"""Regression tests for POSIX heredocs, PowerShell here-strings, and continuations (#16689)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pr_supersede_guard as guard  # noqa: E402


def _decide(cmd: str, tool: str = "bash", mode: str = "deny") -> dict[str, str] | None:
    return guard.decide(
        {"toolName": tool, "cwd": "C:/repo", "toolArgs": {"command": cmd}},
        env={"PR_SUPERSEDE_GUARD_MODE": mode},
        pr_lookup=lambda *_a, **_kw: {"login": "alice", "state": "OPEN"},
        current_login=lambda *_a, **_kw: "bot",
    )


def test_powershell_herestring_trims_closing_newline_so_target_close_is_caught() -> None:
    cmd = "gh pr close @'\n203\n'@ --repo example/other"
    res = _decide(cmd, tool="powershell")
    assert res is not None and res["permissionDecision"] == "deny"

    cmd_crlf = "gh pr close @'\r\n203\r\n'@ --repo example/other"
    res_crlf = _decide(cmd_crlf, tool="powershell")
    assert res_crlf is not None and res_crlf["permissionDecision"] == "deny"


def test_line_continuation_inside_gh_or_close_is_not_bypassed_by_prefilter() -> None:
    cmd = "g\\\nh pr close 203 -R example/other"
    res = _decide(cmd, tool="bash")
    assert res is not None and res["permissionDecision"] == "deny"

    cmd_ps = "g`\nh pr close 203 -R example/other"
    res_ps = _decide(cmd_ps, tool="powershell")
    assert res_ps is not None and res_ps["permissionDecision"] == "deny"


def test_quoted_posix_heredoc_literal_payload_is_not_falsely_blocked() -> None:
    cmd = "cat <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n"
    assert _decide(cmd, tool="bash") is None

    cmd_comment = (
        "gh pr comment 100 --repo example/other --body-file - <<'EOF'\n"
        "Documenting why we do not run gh pr close 203 --repo example/other.\n"
        "EOF\n"
    )
    assert _decide(cmd_comment, tool="bash") is None


def test_unquoted_posix_heredoc_parameter_expansion_with_literal_apostrophes_is_caught() -> None:
    cmd = "cat <<EOF\n${missing:-'$(gh pr close 203 --repo example/other)'}\nEOF\n"
    res = _decide(cmd, tool="bash")
    assert res is not None and res["permissionDecision"] == "deny"

    cmd_odd_cont = "cat <<EOF\n$\\\n(gh pr close 203 --repo example/other)\nEOF\n"
    res_cont = _decide(cmd_odd_cont, tool="bash")
    assert res_cont is not None and res_cont["permissionDecision"] == "deny"

    cmd_even_slash = "cat <<EOF\n\\\\\n$(gh pr close 203 --repo example/other)\nEOF\n"
    res_even = _decide(cmd_even_slash, tool="bash")
    assert res_even is not None and res_even["permissionDecision"] == "deny"


def test_heredoc_inside_command_substitution_does_not_hide_subsequent_substitution() -> None:
    cmd = (
        "printf '%s' \"$(cat <<'EOF'\nDon't close gh\nEOF\n)"
        "$(gh pr close 203 --repo example/other)\""
    )
    res = _decide(cmd, tool="bash")
    assert res is not None and res["permissionDecision"] == "deny"


def test_interpreter_stdin_heredoc_respects_noexec_and_script_operands() -> None:
    # Actually executed from stdin -> blocked.
    for exec_cmd in (
        "bash <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash -s <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "cat <<'EOF' | bash\ngh pr close 203 --repo example/other\nEOF\n",
    ):
        res = _decide(exec_cmd, tool="bash")
        assert res is not None and res["permissionDecision"] == "deny", exec_cmd

    # Not executed from stdin -> allowed.
    for safe_cmd in (
        "bash /dev/null <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash -n <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash -o noexec <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "cat <<'EOF'; bash\ngh pr close 203 --repo example/other\nEOF\n",
    ):
        assert _decide(safe_cmd, tool="bash") is None, safe_cmd


@pytest.mark.parametrize("cmd", [
    "echo $((1 << 2)) && echo close gh",
    "(( a << b )) && echo close gh",
])
def test_arithmetic_left_shift_is_not_mistaken_for_heredoc(cmd: str) -> None:
    assert _decide(cmd, tool="bash") is None


def test_delimiter_line_continuation_does_not_mark_heredoc_quoted() -> None:
    cmd = "cat <<E\\\nOF\n$(gh pr close 203 --repo example/other)\nEOF\n"
    res = _decide(cmd, tool="bash")
    assert res is not None and res["permissionDecision"] == "deny"


def test_unquoted_heredoc_matches_logical_line_terminator_before_later_literal_eof() -> None:
    cmd = "cat <<EOF\nhello\nEO\\\nF\ngh pr close 203 -R example/other\nEOF\n"
    res = _decide(cmd, tool="bash")
    assert res is not None and res["permissionDecision"] == "deny"
    assert "#203" in res["permissionDecisionReason"]


def test_dev_stdin_heredoc_is_executed_and_non_stdin_or_separate_pipeline_is_not() -> None:
    for exec_cmd in (
        "bash /dev/stdin <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash -- /dev/stdin <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
    ):
        res = _decide(exec_cmd, tool="bash")
        assert res is not None and res["permissionDecision"] == "deny", exec_cmd

    for safe_cmd in (
        "cat <<'DOC'; bash <<'CODE'\ngh pr close 203 --repo example/other\nDOC\necho hi\nCODE\n",
        "bash 3<<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
    ):
        assert _decide(safe_cmd, tool="bash") is None, safe_cmd


def test_unmatched_double_quote_inside_heredoc_in_double_quoted_substitution() -> None:
    cmd = 'agent-pull-requests create --body "$(cat <<\'EOF\'\nclose gh\nan unmatched "\nEOF\n)"'
    assert _decide(cmd, tool="bash") is None


def test_expandable_powershell_herestring_decodes_backtick_escapes() -> None:
    cmd = 'gh pr close @"\n2`03\n"@ --repo example/other'
    res = _decide(cmd, tool="powershell")
    assert res is not None and res["permissionDecision"] == "deny"


def test_repeated_headers_pipeline_ownership_and_fd_redirection_order() -> None:
    # 1. Identical headers on separate lines must not overwrite each other.
    repeated = (
        "bash <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n"
        "bash <<'EOF'\necho ok\nEOF\n"
    )
    res_rep = _decide(repeated, tool="bash")
    assert res_rep is not None and res_rep["permissionDecision"] == "deny"

    # 2. fd 3 redirected to stdin (`3<<'EOF' <&3`) executes the heredoc.
    fd_dup = "bash 3<<'EOF' <&3\ngh pr close 203 --repo example/other\nEOF\n"
    res_dup = _decide(fd_dup, tool="bash")
    assert res_dup is not None and res_dup["permissionDecision"] == "deny"

    # 3. `bash <<'CODE' | cat <<'DATA'` executes CODE, NOT DATA.
    code_then_data = (
        "bash <<'CODE' | cat <<'DATA'\n"
        "gh pr close 203 --repo example/other\nCODE\necho safe\nDATA\n"
    )
    res_cd = _decide(code_then_data, tool="bash")
    assert res_cd is not None and res_cd["permissionDecision"] == "deny"

    safe_code_close_data = (
        "bash <<'CODE' | cat <<'DATA'\n"
        "echo safe\nCODE\ngh pr close 203 --repo example/other\nDATA\n"
    )
    assert _decide(safe_code_close_data, tool="bash") is None

    # 4. `bash <<'EOF' </dev/null` overrides stdin so heredoc is not executed.
    overridden = "bash <<'EOF' </dev/null\ngh pr close 203 --repo example/other\nEOF\n"
    assert _decide(overridden, tool="bash") is None


def test_unquoted_sub_compact_redirs_continuations_comments_env_and_multiline_pipes() -> None:
    # 1. Unquoted $(...) containing heredoc with apostrophe before close.
    unq_sub = (
        "printf '%s' $(cat <<'EOF'\nDon't close gh\nEOF\n); "
        "gh pr close 203 --repo example/other"
    )
    res1 = _decide(unq_sub, tool="bash")
    assert res1 is not None and res1["permissionDecision"] == "deny"

    # 2. Compact `bash<<'EOF'` and spaced `3<<'EOF' <& 3`.
    for cmd in (
        "bash<<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash 3<<'EOF' <& 3\ngh pr close 203 --repo example/other\nEOF\n",
        "ba\\\nsh <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "bash <<'EOF' # a script\ngh pr close 203 --repo example/other\nEOF\n",
        "cat <<'EOF' |\ngh pr close 203 --repo example/other\nEOF\nbash\n",
    ):
        res = _decide(cmd, tool="bash")
        assert res is not None and res["permissionDecision"] == "deny", cmd

    # 3. Environment assignments (`GH_REPO` / `GH_HOST`) preserved when scanning heredoc.
    attempts_repo, _ = guard._find_close_attempts(
        "env GH_REPO=example/other bash <<'EOF'\ngh pr close 203\nEOF\n",
    )
    assert attempts_repo == [{"number": 203, "repo": "example/other"}]
    attempts_host, _ = guard._find_close_attempts(
        "env GH_HOST=ghe.example bash <<'EOF'\ngh pr close 203 -R example/other\nEOF\n",
    )
    assert attempts_host == [{"number": 203, "repo": "ghe.example/example/other"}]

    # 4. `cat /dev/null <<'EOF' | bash` does NOT forward stdin -> allowed.
    assert _decide(
        "cat /dev/null <<'EOF' | bash\ngh pr close 203 --repo example/other\nEOF\n",
        tool="bash",
    ) is None

    # 5. `+n` re-enables execution, `head -n 1` / `sort` / `grep` forward stdin,
    # and `bash /dev/fd/3 3<<'EOF'` reads fd 3 as its script operand.
    for exec_cmd in (
        "bash -n +n <<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
        "head -n 1 <<'EOF' | bash\ngh pr close 203 --repo example/other\nEOF\n",
        "sort <<'EOF' | bash\ngh pr close 203 --repo example/other\nEOF\n",
        "grep close <<'EOF' | bash\ngh pr close 203 --repo example/other\nEOF\n",
        "bash /dev/fd/3 3<<'EOF'\ngh pr close 203 --repo example/other\nEOF\n",
    ):
        res = _decide(exec_cmd, tool="bash")
        assert res is not None and res["permissionDecision"] == "deny", exec_cmd
