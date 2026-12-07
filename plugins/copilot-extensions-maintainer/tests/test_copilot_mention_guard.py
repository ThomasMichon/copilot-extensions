from __future__ import annotations

import builtins
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, cast

import pytest

if TYPE_CHECKING:
    import copilot_mention_guard as guard_source

    class GuardModule(Protocol):
        DECISION_BUDGET_SECONDS: float
        sys: ModuleType
        time: ModuleType

        def main(self) -> int: ...
        def run_guard(self, *, wrapped: bool = False) -> int: ...
        def target_repo_from_manifest(self, plugin_root: Path, deadline: float | None = None) -> str | None: ...
        def current_repo_candidates(self, cwd: str | None = None, *, deadline: float | None = None) -> list[str]: ...
        def current_repo_matches(
            self, target: str, cwd: str | None = None, *, deadline: float | None = None,
        ) -> bool: ...
        def adopting_harness(self, cwd: str | None, deadline: float) -> bool: ...
        def command_publishes_copilot_mention(
            self, command: str, *, statements: list[list[str]] | None = None,
            deadline: float | None = None, cwd: str | None = None,
        ) -> str | None: ...
        def _read_bounded(
            self, path: str, limit: int = 200_000, *, deadline: float | None = None,
            errors: str = "replace", cwd: str | None = None,
        ) -> str | None: ...

    _guard_contract: GuardModule = guard_source

PLUGIN = Path(__file__).resolve().parents[1]
EXTENSION_DIR = PLUGIN / "extensions" / "copilot-extensions-maintainer"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SKIPPED = "[copilot-extensions-maintainer] mention guard unavailable; skipped\n"


def _node_executable() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    return node


def _bash_path(path: Path) -> str:
    if os.name != "nt":
        return str(path)
    text = str(path).replace("\\", "/")
    return "/" + text[0].lower() + text[2:] if text[1:2] == ":" else text


def _python_shims(directory: Path) -> Path:
    """Put interpreter shims first on PATH; any launch leaves a marker file."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "python-started"
    for name in ("python", "python3", "py"):
        script = directory / name
        script.write_text(f"#!/bin/sh\necho {name} >> '{_bash_path(marker)}'\nexit 3\n", encoding="utf-8")
        script.chmod(0o755)
        (directory / f"{name}.cmd").write_text(
            f"@echo {name}>>\"{marker}\"\r\n@exit /b 3\r\n", encoding="utf-8")
    return marker


def _load_guard() -> GuardModule:
    path = PLUGIN / "scripts" / "copilot-mention-guard.py"
    spec = importlib.util.spec_from_file_location("copilot_mention_guard", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast("GuardModule", module)


def _enable_harness(root: Path) -> None:
    settings = root / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"enabledPlugins": {
        "copilot-extensions-maintainer@copilot-extensions": True,
    }}), encoding="utf-8")


@pytest.fixture
def adopted_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _enable_harness(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COPILOT_PROJECT_DIR", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# command_publishes_copilot_mention -- same logic as the facility-wide guard
# this plugin's version was derived from; kept in lockstep intentionally.
# ---------------------------------------------------------------------------

def test_pr_comment_with_mention_is_denied() -> None:
    guard = _load_guard()
    cmd = 'gh pr comment 3554 -R ThomasMichon/copilot-extensions --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_pr_comment_without_mention_is_allowed() -> None:
    guard = _load_guard()
    cmd = (
        'gh pr comment 3554 -R ThomasMichon/copilot-extensions '
        '--body "Fixed the typo, please take another look."'
    )
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_api_comment_reply_with_mention_is_denied() -> None:
    guard = _load_guard()
    cmd = (
        "gh api repos/ThomasMichon/copilot-extensions/pulls/3554/comments/123/replies "
        '-f body="@copilot please re-review"'
    )
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_api_read_only_comment_listing_is_allowed() -> None:
    guard = _load_guard()
    cmd = "gh api repos/ThomasMichon/copilot-extensions/pulls/3554/comments"
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_legitimate_copilot_extensions_handle_is_allowed() -> None:
    guard = _load_guard()
    cmd = (
        'gh pr comment 42 -R ThomasMichon/copilot-extensions '
        '--body "Reviewed against agent-worktrees@copilot-extensions v1.5.5."'
    )
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_body_file_with_mention_is_denied(tmp_path: Path) -> None:
    guard = _load_guard()
    body_file = tmp_path / "body.md"
    body_file.write_text("Please have @copilot take a look.\n", encoding="utf-8")
    cmd = f'gh pr comment 3554 -R owner/repo --body-file "{body_file}"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_body_file_equals_form_with_mention_is_denied(tmp_path: Path) -> None:
    """PR #3663 review: ``--body-file=PATH`` (the equals form gh also
    accepts) was only ever scanned as a literal path string, not read as a
    file -- a mention-bearing body file silently bypassed the guard."""
    guard = _load_guard()
    body_file = tmp_path / "body.md"
    body_file.write_text("Please have @copilot take a look.\n", encoding="utf-8")
    cmd = f'gh pr comment 3554 -R owner/repo --body-file="{body_file}"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_semicolon_inside_quoted_body_does_not_truncate_the_scan() -> None:
    guard = _load_guard()
    cmd = 'gh pr comment 1 -R owner/repo --body "Fixed the bug; @copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_pipe_inside_quoted_body_does_not_truncate_the_scan() -> None:
    guard = _load_guard()
    cmd = 'gh pr comment 1 -R owner/repo --body "note: use pipe | then @copilot"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_multiline_command_is_still_inspected() -> None:
    """PR #3663 review (round 4): shlex.shlex treats '\\n' as ordinary
    whitespace, never a statement separator, regardless of
    punctuation_chars -- a genuine multi-line tool command (a very common
    shape: 'echo ok\\ngh pr comment ...') was read as a single token stream
    starting with 'echo', so _is_gh() skipped it and the gh invocation on
    the second line was never reached at all."""
    guard = _load_guard()
    cmd = 'echo ok\ngh pr comment 1 -R owner/repo --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_multiline_command_with_a_real_newline_inside_a_quoted_body() -> None:
    """The companion case: a literal newline INSIDE a quoted --body value is
    real body content, not a statement boundary -- it must stay part of the
    same token, not fool the new newline-splitter into treating what
    follows as a separate (and therefore skipped) statement."""
    guard = _load_guard()
    cmd = 'gh pr comment 1 -R owner/repo --body "line one\nline two @copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) is not None


def test_non_gh_command_mentioning_copilot_is_allowed() -> None:
    guard = _load_guard()
    cmd = 'echo "never use @copilot in a PR comment" >> docs/notes.md'
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_stdin_body_file_is_denied_fail_closed() -> None:
    """PR #3663 review (round 3): `gh` accepts `--body-file -` to read the
    body from stdin, which a preToolUse hook cannot inspect (it runs before
    the command executes, with no visibility into what will be piped in) --
    must fail CLOSED (deny) rather than silently allow an unscannable
    publish through."""
    guard = _load_guard()
    cmd = "printf '@copilot review' | gh pr comment 1 -R owner/repo --body-file -"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_stdin_body_file_equals_form_is_denied_fail_closed() -> None:
    guard = _load_guard()
    cmd = "printf '@copilot review' | gh pr comment 1 -R owner/repo --body-file=-"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_api_stdin_field_is_denied_fail_closed() -> None:
    guard = _load_guard()
    cmd = "printf '@copilot review' | gh api repos/o/r/pulls/1/comments -F body=@-"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_api_input_file_with_mention_is_denied(tmp_path: Path) -> None:
    """PR #3663 review (round 6): gh api also accepts --input <file>/--input -
    to send a raw JSON request body -- the -f/-F body= detector alone missed
    this entirely, so a mention inside the JSON body field published
    unchecked."""
    guard = _load_guard()
    payload = tmp_path / "body.json"
    payload.write_text('{"body": "@copilot review"}', encoding="utf-8")
    cmd = f"gh api repos/owner/repo/issues/1/comments --method POST --input {shlex.quote(str(payload))}"
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_api_input_file_without_mention_is_allowed(tmp_path: Path) -> None:
    guard = _load_guard()
    payload = tmp_path / "body.json"
    payload.write_text('{"body": "Looks good, thanks!"}', encoding="utf-8")
    cmd = f"gh api repos/owner/repo/issues/1/comments --method POST --input {shlex.quote(str(payload))}"
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_api_input_equals_form_with_mention_is_denied(tmp_path: Path) -> None:
    guard = _load_guard()
    payload = tmp_path / "body.json"
    payload.write_text('{"body": "@copilot review"}', encoding="utf-8")
    cmd = f"gh api repos/owner/repo/issues/1/comments --method POST --input={shlex.quote(str(payload))}"
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_api_input_stdin_is_denied_fail_closed() -> None:
    guard = _load_guard()
    cmd = "printf '{}' | gh api repos/owner/repo/issues/1/comments --method POST --input -"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_api_input_unparseable_json_is_denied_fail_closed(tmp_path: Path) -> None:
    guard = _load_guard()
    payload = tmp_path / "body.json"
    payload.write_text("not valid json", encoding="utf-8")
    cmd = f"gh api repos/owner/repo/issues/1/comments --method POST --input {shlex.quote(str(payload))}"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_mention_and_unscannable_are_distinct_reasons() -> None:
    guard = _load_guard()
    mention_cmd = 'gh pr comment 1 -R owner/repo --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(mention_cmd) == "mention"


def test_env_assignment_prefix_is_recognized() -> None:
    """PR #3663 review (round 7): `gh` need not be the literal first token
    of a shell statement -- an ordinary env-var-assignment prefix like
    `GH_TOKEN="$TOKEN" gh pr comment ...` is valid shell and must not skip
    detection just because `gh` isn't tokens[0]."""
    guard = _load_guard()
    cmd = 'GH_TOKEN="x" gh pr comment 1 -R owner/repo --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_env_wrapper_prefix_is_recognized() -> None:
    guard = _load_guard()
    cmd = 'env GH_TOKEN=x gh pr comment 1 -R owner/repo --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_pr_create_without_explicit_body_is_denied_fail_closed() -> None:
    """PR #3663 review (round 7): `gh pr create`/`gh issue create` can
    derive their body from an interactive prompt or `--fill` (commit
    messages) when no explicit --body/--body-file/--input is given --
    content that never appears in argv at all and so can never be scanned;
    must fail CLOSED rather than silently allow it."""
    guard = _load_guard()
    cmd = "gh pr create --title x -R owner/repo --fill"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_pr_create_with_explicit_body_is_still_scanned() -> None:
    guard = _load_guard()
    denied = 'gh pr create --title x -R owner/repo --body "@copilot review"'
    assert guard.command_publishes_copilot_mention(denied) == "mention"
    allowed = 'gh pr create --title x -R owner/repo --body "Looks good"'
    assert guard.command_publishes_copilot_mention(allowed) is None


def test_unresolved_body_file_variable_is_denied_fail_closed() -> None:
    """PR #3663 review (round 8): _read_bounded() previously returned "" for
    any OSError, making an uninspectable body file look identical to an
    empty, harmless one. `BODY_FILE=x.md; gh pr comment ... --body-file
    "$BODY_FILE"` is valid shell -- this tokenizer sees the literal
    (unexpanded) '$BODY_FILE' string, the open() fails, and the guard must
    NOT read that failure as "nothing to worry about"."""
    guard = _load_guard()
    cmd = 'gh pr comment 1 -R owner/repo --body-file "$BODY_FILE_DOES_NOT_EXIST"'
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_missing_body_file_equals_form_is_denied_fail_closed() -> None:
    guard = _load_guard()
    cmd = "gh pr comment 1 -R owner/repo --body-file=/nonexistent/path.md"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_missing_api_f_body_file_is_denied_fail_closed() -> None:
    guard = _load_guard()
    cmd = "gh api repos/o/r/pulls/1/comments -F body=@/nonexistent/path.md"
    assert guard.command_publishes_copilot_mention(cmd) == "unscannable"


def test_readable_body_file_is_still_scanned_normally(tmp_path: Path) -> None:
    """Companion true-negative: a body file that DOES exist and contains no
    mention must still be allowed -- the fail-closed fix must not turn
    every --body-file into an automatic deny."""
    guard = _load_guard()
    body_file = tmp_path / "body.md"
    body_file.write_text("Looks good, thanks!\n", encoding="utf-8")
    cmd = f'gh pr comment 1 -R owner/repo --body-file "{body_file}"'
    assert guard.command_publishes_copilot_mention(cmd) is None


def test_oversized_body_file_is_denied_fail_closed(tmp_path: Path) -> None:
    """PR #3663 review (round 9): _read_bounded() silently dropped
    everything past its 200,000-character limit, so a mention appearing
    only after that boundary published undetected. Must fail closed on
    truncation instead of treating a cut-off prefix as complete. Exercises
    the truncation branch directly via a small *limit* override (writing an
    actual 200KB+ fixture file would be wasteful for a unit test)."""
    guard = _load_guard()
    big_file = tmp_path / "big.md"
    big_file.write_text("y" * 10, encoding="utf-8")
    assert guard._read_bounded(str(big_file), limit=5) is None
    assert guard._read_bounded(str(big_file), limit=20) == "y" * 10


def test_api_issue_body_write_with_mention_is_denied() -> None:
    """PR #3663 review (round 9): the endpoint filter only recognized
    /comments and /reviews, so a PR/issue's own body update (PATCH
    /issues/1 or /pulls/1) -- also part of this guard's documented scope
    -- was treated as a non-write and allowed."""
    guard = _load_guard()
    cmd = "gh api repos/o/r/issues/1 --method PATCH -f 'body=cc @copilot review'"
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_api_long_field_form_file_ref_is_scanned(tmp_path: Path) -> None:
    """PR #3663 review (round 9): the classifier recognized --field as an
    alias of -F, but extraction only handled -f/-F literally -- a
    --field body=@path file reference fell through to scanning the literal
    filename instead of reading it."""
    guard = _load_guard()
    body_file = tmp_path / "body.md"
    body_file.write_text("@copilot review", encoding="utf-8")
    cmd = f"gh api repos/o/r/issues/1/comments --field body=@{shlex.quote(str(body_file))}"
    assert guard.command_publishes_copilot_mention(cmd) == "mention"


def test_unexpanded_shell_variable_body_is_denied_fail_closed() -> None:
    """PR #3663 review (round 9, previously-missed finding): shlex's quote
    removal leaves an unexpanded $VAR/${VAR}/$(...)/backtick reference as
    plain text -- shell expansion happens only when gh actually runs, after
    this hook has already decided. The real published text is never the
    literal '$BODY' string this hook can see."""
    guard = _load_guard()
    assert guard.command_publishes_copilot_mention(
        'gh pr comment 1 -R owner/repo --body "$BODY"'
    ) == "unscannable"
    assert guard.command_publishes_copilot_mention(
        'gh pr comment 1 -R owner/repo --body "${BODY}"'
    ) == "unscannable"
    assert guard.command_publishes_copilot_mention(
        "gh pr comment 1 -R owner/repo --body \"$(cat notes.txt)\""
    ) == "unscannable"
    assert guard.command_publishes_copilot_mention(
        'gh api repos/o/r/issues/1 --method PATCH -f body="$BODY"'
    ) == "unscannable"


def test_literal_dollar_sign_without_variable_syntax_is_still_scanned() -> None:
    """Companion true-negative: a literal '$' that isn't actually a
    variable/command-substitution reference (no following identifier char,
    '{', '(', or backtick) must not be treated as unscannable."""
    guard = _load_guard()
    cmd = 'gh pr comment 1 -R owner/repo --body "Cost is $5, all good"'
    assert guard.command_publishes_copilot_mention(cmd) is None


# ---------------------------------------------------------------------------
# Repo scoping -- this guard applies ONLY to this plugin's own repo.
# ---------------------------------------------------------------------------

def test_target_repo_is_read_from_manifest() -> None:
    guard = _load_guard()
    assert guard.target_repo_from_manifest(PLUGIN) == "thomasmichon/copilot-extensions"


def test_target_repo_survives_a_git_suffix(tmp_path: Path) -> None:
    guard = _load_guard()
    (tmp_path / "plugin.json").write_text(
        json.dumps({"repository": "https://github.com/someorg/some-repo.git"}),
        encoding="utf-8",
    )
    assert guard.target_repo_from_manifest(tmp_path) == "someorg/some-repo"


def test_target_repo_allows_a_dot_in_the_repo_name(tmp_path: Path) -> None:
    """PR #3663 review: the repo-name capture excluded ``.``, so a real repo
    with a dot in its name (GitHub permits this) silently disabled the
    guard entirely (both sides returned None -> scope check always no-op)."""
    guard = _load_guard()
    (tmp_path / "plugin.json").write_text(
        json.dumps({"repository": "https://github.com/someorg/repo.name"}),
        encoding="utf-8",
    )
    assert guard.target_repo_from_manifest(tmp_path) == "someorg/repo.name"


def test_current_repo_reads_the_git_remote(tmp_path: Path) -> None:
    guard = _load_guard()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, creationflags=NO_WINDOW)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:someorg/some-repo.git"],
        cwd=tmp_path, check=True, creationflags=NO_WINDOW,
    )
    assert guard.current_repo_candidates(str(tmp_path)) == ["someorg/some-repo"]
    assert guard.current_repo_matches("someorg/some-repo", str(tmp_path)) is True
    assert guard.current_repo_matches("someorg/other-repo", str(tmp_path)) is False


def test_current_repo_empty_outside_any_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert guard.current_repo_candidates(str(tmp_path)) == []
    assert guard.current_repo_matches("someorg/some-repo", str(tmp_path)) is False


def test_current_repo_matches_a_non_origin_remote(tmp_path: Path) -> None:
    """PR #3663 review (round 5): this codebase's own convention allows a
    configurable remote name (RepoConfig.remote), and a fork checkout
    commonly also carries an 'upstream' remote -- checking only 'origin'
    silently no-ops the guard for either shape."""
    guard = _load_guard()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, creationflags=NO_WINDOW)
    subprocess.run(
        ["git", "remote", "add", "upstream", "git@github.com:someorg/some-repo.git"],
        cwd=tmp_path, check=True, creationflags=NO_WINDOW,
    )
    assert guard.current_repo_matches("someorg/some-repo", str(tmp_path)) is True


def test_hook_is_a_noop_outside_the_target_repo(tmp_path: Path) -> None:
    """The end-to-end entry point: a session working in an unrelated repo
    (even with this plugin enabled purely for its instruction projections)
    must never be denied, no matter what the command says."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, creationflags=NO_WINDOW)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:someorg/unrelated-repo.git"],
        cwd=tmp_path, check=True, creationflags=NO_WINDOW,
    )
    payload = json.dumps({
        "toolName": "bash",
        "cwd": str(tmp_path),
        "toolArgs": {"command": 'gh pr comment 1 -R owner/repo --body "@copilot review"'},
    })
    result = subprocess.run(
        [sys.executable, str(PLUGIN / "scripts" / "copilot-mention-guard.py")],
        input=payload, capture_output=True, text=True,
        env={**os.environ, "COPILOT_PLUGIN_ROOT": str(PLUGIN)}, creationflags=NO_WINDOW,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0
    assert result.stdout.strip() == ""


@pytest.mark.parametrize("adopted", [False, True])
def test_hook_denies_inside_the_target_repo(tmp_path: Path, adopted: bool) -> None:
    """End-to-end: run from a real checkout of this plugin's own target
    repo (this repo itself), the guard must fire."""
    payload = json.dumps({
        "toolName": "bash",
        "toolArgs": {"command": 'gh pr comment 1 -R owner/repo --body "@copilot review"'},
    })
    repo_root = tmp_path
    if adopted:
        _enable_harness(repo_root)
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True, creationflags=NO_WINDOW)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/ThomasMichon/copilot-extensions.git"],
                   cwd=repo_root, check=True, creationflags=NO_WINDOW)
    result = subprocess.run(
        [sys.executable, str(PLUGIN / "scripts" / "copilot-mention-guard.py")],
        input=payload, capture_output=True, text=True,
        env={**os.environ, "COPILOT_PLUGIN_ROOT": str(PLUGIN), "COPILOT_PROJECT_DIR": str(repo_root)}, creationflags=NO_WINDOW,
        cwd=str(repo_root),
    )
    assert result.returncode == 0
    if adopted:
        assert json.loads(result.stdout)["permissionDecision"] == "deny"
    else:
        assert result.stdout == ""


@pytest.mark.parametrize("command", [
    "git status --short",
    "python -m pytest",
    'echo "gh pr comment --body @copilot"',
    "gh api repos/owner/repo/issues/1/comments",
    "gh pr view 1",
    "env GH_TOKEN=x command gh issue list",
])
def test_irrelevant_hook_has_no_discovery_or_body_io(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str,
) -> None:
    guard = _load_guard()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "toolName": "powershell", "toolArgs": {"command": command},
    })))

    def unexpected(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("irrelevant command performed discovery or body IO")

    monkeypatch.setattr(subprocess, "run", unexpected)
    monkeypatch.setattr(guard, "target_repo_from_manifest", unexpected)
    monkeypatch.setattr(guard, "_extract_body_text", unexpected)
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


def test_irrelevant_entry_does_not_import_subprocess(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    real_import = builtins.__import__
    imports = []

    def track_import(name: str, *args: Any, **kwargs: Any) -> ModuleType:
        imports.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", track_import)
    guard = _load_guard()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "toolName": "powershell", "toolArgs": {"command": "git status --short"},
    })))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""
    assert "subprocess" not in imports


def test_deferred_import_is_charged_to_remaining_decision_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    real_import = builtins.__import__
    clock = [10.0]
    timeouts = []

    def slow_import(name: str, *args: Any, **kwargs: Any) -> ModuleType:
        if name == "subprocess":
            clock[0] += 0.25
        return real_import(name, *args, **kwargs)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(builtins, "__import__", slow_import)
    monkeypatch.setattr(guard.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(subprocess, "run", run)
    assert guard.current_repo_candidates(deadline=11.0) == []
    assert timeouts == [0.75]


@pytest.mark.parametrize("command", [
    "gh pr comment 1 --body-file -",
    "env GH_TOKEN=x command gh issue create --fill",
    "echo ready\ngh api repos/o/r/issues/1/comments --input -",
    'gh pr review 1 --body "$BODY"',
    "gh issue comment 1 --body-file missing.md",
])
@pytest.mark.parametrize("scoped", [True, False])
def test_relevance_preserves_unknown_body_and_repository_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    command: str, scoped: bool, adopted_harness: Path,
) -> None:
    guard = _load_guard()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "toolName": "bash", "toolArgs": {"command": command},
    })))
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")
    monkeypatch.setattr(guard, "current_repo_matches", lambda *a, **kw: scoped)
    assert guard.main() == 0
    output = capsys.readouterr().out
    assert bool(output) == scoped
    if scoped:
        assert json.loads(output)["permissionDecision"] == "deny"


def test_remote_discovery_is_one_process_with_remaining_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    calls = []
    monkeypatch.setattr(guard.time, "monotonic", lambda: 10.25)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        lines = [
            f"remote{i}\thttps://github.com/o/r{i}.git (fetch) [blob:none]\n"
            f"remote{i}\thttps://github.com/o/push{i}.git (push)\n"
            for i in range(100)
        ]
        return subprocess.CompletedProcess(argv, 0, "".join(lines))

    monkeypatch.setattr(subprocess, "run", run)
    assert len(guard.current_repo_candidates(deadline=11.0)) == 100
    assert len(calls) == 1
    assert calls[0][0] == ["git", "remote", "--verbose"]
    assert calls[0][1]["timeout"] == pytest.approx(0.75)
    assert guard.current_repo_candidates(deadline=10.0) == []
    assert len(calls) == 1


def test_expired_scope_budget_does_not_read_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], adopted_harness: Path,
) -> None:
    guard = _load_guard()
    clock = [0.0]
    monkeypatch.setattr(guard.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "toolName": "bash",
        "toolArgs": {"command": "gh pr comment 1 --body-file missing.md"},
    })))
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")

    def matches(*args: object, deadline: float | None = None) -> bool:
        assert deadline == guard.DECISION_BUDGET_SECONDS
        clock[0] = deadline
        return True

    monkeypatch.setattr(guard, "current_repo_matches", matches)
    monkeypatch.setattr(
        guard, "_extract_body_text",
        lambda *a: pytest.fail("body read started after the decision deadline"),
    )
    assert guard.main() == 0
    assert json.loads(capsys.readouterr().out)["permissionDecision"] == "deny"


def test_git_timeout_reaps_the_actual_child(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    real_run = subprocess.run
    real_popen = subprocess.Popen
    children = []

    def popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    def slow_git(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return real_run([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", slow_git)
    started = time.monotonic()
    assert guard.current_repo_candidates(deadline=started + 0.15) == []
    assert time.monotonic() - started < 2
    assert len(children) == 1
    assert children[0].poll() is not None


def test_body_read_wait_consumes_only_remaining_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    guard = _load_guard()
    release = threading.Event()
    finished = threading.Event()

    def blocked_open(*args: object, **kwargs: object) -> NoReturn:
        try:
            release.wait(5)
            raise OSError("fixture read unavailable")
        finally:
            finished.set()

    monkeypatch.setattr("builtins.open", blocked_open)
    started = time.monotonic()
    try:
        assert guard._read_bounded("blocked", deadline=started + 0.05) is None
        assert time.monotonic() - started < 1
    finally:
        release.set()
        assert finished.wait(2)


def test_repo_probe_preserves_fetch_url_rewrites_and_ignores_push_urls(tmp_path: Path) -> None:
    guard = _load_guard()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, creationflags=NO_WINDOW)

    git("init", "-q")
    git("config", "url.https://github.com/example/.insteadOf", "fixture:")
    git("remote", "add", "upstream", "fixture:target.git")
    git("config", "remote.upstream.promisor", "true")
    git("config", "remote.upstream.partialclonefilter", "blob:none")
    git("config", "--add", "remote.upstream.url", "https://github.com/example/second.git")
    git("remote", "set-url", "--push", "upstream", "https://github.com/example/push.git")
    assert guard.current_repo_candidates(str(tmp_path)) == ["example/target"]


def test_local_relevance_preserves_file_input_without_literal_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    adopted_harness: Path,
) -> None:
    guard = _load_guard()
    body = tmp_path / "body.txt"
    body.write_text("@copilot review", encoding="utf-8")
    command = f"env command gh pr comment 1 --body-file {shlex.quote(str(body))}"
    assert "@copilot" not in command
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "toolName": "bash", "toolArgs": {"command": command},
    })))
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")
    monkeypatch.setattr(guard, "current_repo_matches", lambda *a, **kw: True)
    assert guard.main() == 0
    assert json.loads(capsys.readouterr().out)["permissionDecision"] == "deny"


def _guarded_workspace(root: Path, *, adopted: bool = True, remote: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, timeout=10, creationflags=NO_WINDOW)
    target = remote or _load_guard().target_repo_from_manifest(PLUGIN)
    assert target
    with (root / ".git" / "config").open("a", encoding="utf-8") as stream:
        stream.write(f'\n[remote "origin"]\nurl = https://github.com/{target}.git\n')
    if adopted:
        _enable_harness(root)
    (root / "pretool.json").write_text('{"active": false}', encoding="utf-8")
    (root / "body.txt").write_text("hello @copilot please", encoding="utf-8")
    (root / "clean.txt").write_text("hello copilot-extensions reviewers", encoding="utf-8")
    (root / "body.json").write_text(json.dumps({"body": "@Copilot fix"}), encoding="utf-8")
    (root / "broken.json").write_text("{nope", encoding="utf-8")
    (root / "nul-split.txt").write_bytes(b"hello @copilot\x00-extensions")
    (root / "nul-join.txt").write_bytes(b"hello @cop\x00ilot")
    (root / "nul.json").write_bytes(b'{"body": "ok\x00"}')
    (root / "emoji-body.txt").write_text("\U0001f600" * 100_001, encoding="utf-8")
    return root


def _run_extension(
    root: Path,
    event: dict[str, Any],
    shims: Path,
    *,
    plugin: Path = PLUGIN,
    include_legacy: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    node = _node_executable()
    payload = {**event, "cwd": str(root)}
    env = {
        **os.environ,
        "COPILOT_PLUGIN_ROOT": str(plugin),
        "PRETOOL_KILLSWITCH_STATE_FILE": str(root / "pretool.json"),
        "PATH": str(shims) + os.pathsep + os.environ.get("PATH", ""),
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("COPILOT_PROJECT_DIR", None)
    if extra_env:
        env.update(extra_env)
    module_url = (plugin / "extensions" / "copilot-extensions-maintainer" / "mention-guard.mjs").as_uri()
    driver = (
        f"import {{ evaluateMentionGuard }} from {json.dumps(module_url)};\n"
        "const chunks = [];\n"
        "for await (const c of process.stdin) chunks.push(c);\n"
        "const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));\n"
        f"const res = await evaluateMentionGuard(input, {{ pluginRoot: {json.dumps(str(plugin))}, "
        f"includeLegacyFields: {'true' if include_legacy else 'false'} }});\n"
        "if (res && Object.keys(res).length) process.stdout.write(JSON.stringify(res));\n"
        "process.exit(0);\n"
    )
    return subprocess.run(
        [node, "--input-type=module", "-e", driver],
        input=json.dumps(payload),
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        creationflags=NO_WINDOW,
    )


def _run_reference(root: Path, event: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "COPILOT_PLUGIN_ROOT": str(PLUGIN),
        "PRETOOL_KILLSWITCH_STATE_FILE": str(root / "pretool.json"),
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("COPILOT_PROJECT_DIR", None)
    return subprocess.run(
        [sys.executable, str(PLUGIN / "scripts" / "copilot-mention-guard.py"), "--wrapped"],
        input=json.dumps({**event, "cwd": str(root)}), cwd=root, env=env, capture_output=True,
        text=True, encoding="utf-8", timeout=15, creationflags=NO_WINDOW,
    )


_REFERENCE_CACHE: dict[int, str] = {}

PARITY_EVENTS: list[tuple[str, str, dict[str, Any]]] = [
    (workspace, tool, {"command": command})
    for workspace, tool, command in [
        ("adopted", "bash", 'gh pr comment 1 -R ThomasMichon/copilot-extensions --body "@copilot review"'),
        ("adopted", "bash", 'gh pr comment 1 --body "Fixed the typo, please take another look."'),
        ("adopted", "powershell", 'gh api repos/o/r/pulls/1/comments/2/replies -f body="@copilot please re-review"'),
        ("adopted", "powershell", "gh api repos/o/r/pulls/1/comments"),
        ("adopted", "bash", 'gh pr comment 42 --body "Reviewed against agent-worktrees@copilot-extensions v1.5."'),
        ("adopted", "bash", "gh pr comment 1 --body-file body.txt"),
        ("adopted", "bash", "gh pr comment 1 --body-file=clean.txt"),
        ("adopted", "bash", "gh pr comment 1 --body-file -"),
        ("adopted", "bash", "gh api repos/o/r/issues/1/comments --input body.json"),
        ("adopted", "bash", "gh api repos/o/r/issues/1/comments --input broken.json"),
        ("adopted", "bash", "gh api repos/o/r/issues/1/comments -F body=@missing.md"),
        ("adopted", "bash", 'env GH_TOKEN=x command gh issue comment 1 --body "@Copilot"'),
        ("adopted", "bash", 'echo "gh pr comment 1 --body @copilot"'),
        ("adopted", "bash", 'git status --short && gh pr review 1 --comment -b "a; @copilot b"'),
        ("adopted", "bash", 'gh pr comment 1 --body "line one\n@copilot line two"'),
        ("adopted", "bash", 'gh pr comment 1 --body "$BODY"'),
        ("adopted", "bash", 'gh pr edit 1 --body "@copilot-extensions and x@copilot"'),
        ("adopted", "bash", 'gh pr edit 1 --body "@cop\u0131lot \u00e9\U0001f680"'),
        ("adopted", "bash", "gh issue create --title x --body $'@copilot'"),
        ("adopted", "bash", "gh pr comment 1 --body-file nul-split.txt"),
        ("adopted", "powershell", "gh pr comment 1 --body-file nul-join.txt"),
        ("adopted", "bash", "gh api repos/o/r/issues/1/comments --input nul.json"),
        ("adopted", "bash", "gh pr comment 1 --body-file emoji-body.txt"),
        ("adopted", "bash", 'true; # note \\\ngh pr comment 1 --body "@copilot review"'),
        ("adopted", "powershell", "git status --short"),
        ("adopted", "view", 'gh pr comment 1 --body "@copilot review"'),
        ("unadopted", "bash", 'gh pr comment 1 --body "@copilot review"'),
        ("foreign", "bash", 'gh pr comment 1 --body "@copilot review"'),
    ]
]


@pytest.fixture(scope="module")
def parity_workspaces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    _REFERENCE_CACHE.clear()
    base = tmp_path_factory.mktemp("native-parity")
    return {
        "adopted": _guarded_workspace(base / "adopted"),
        "unadopted": _guarded_workspace(base / "unadopted", adopted=False),
        "foreign": _guarded_workspace(base / "foreign", remote="example/elsewhere"),
    }


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("case", range(len(PARITY_EVENTS)))
def test_extension_guard_matches_reference_guard_without_python(
    tmp_path: Path, parity_workspaces: dict[str, Path], case: int,
) -> None:
    workspace, tool, args = PARITY_EVENTS[case]
    root = parity_workspaces[workspace]
    marker = _python_shims(tmp_path / "shims")
    event = {"toolName": tool, "toolArgs": json.dumps(args) if case % 2 else args}
    for attempt in range(3):
        if attempt or case not in _REFERENCE_CACHE:
            reference = _run_reference(root, event)
            assert reference.returncode == 0, reference.stderr
            _REFERENCE_CACHE[case] = reference.stdout.strip()
        actual = _run_extension(root, event, marker.parent)
        assert actual.returncode == 0, actual.stderr
        assert actual.stderr == ""
        if actual.stdout.strip() == _REFERENCE_CACHE[case]:
            break
    assert actual.stdout.strip() == _REFERENCE_CACHE[case], args
    assert not marker.exists(), "extension mention-guard started a Python interpreter"


@pytest.mark.parametrize("name", ["irrelevant", "relevant"])
def test_extension_guard_in_process_latency_without_python(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str,
) -> None:
    """Measure warm in-process latency inside one Node extension process."""
    node = _node_executable()
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    command = "gh pr comment 1 --body-file -" if name == "relevant" else "git status --short"
    module_url = (EXTENSION_DIR / "mention-guard.mjs").as_uri()
    driver = (
        f"import {{ performance }} from 'node:perf_hooks';\n"
        f"import {{ createMentionGuardHook }} from {json.dumps(module_url)};\n"
        f"const hook = createMentionGuardHook({{ pluginRoot: {json.dumps(str(PLUGIN))} }});\n"
        f"const input = {json.dumps({'toolName': 'powershell', 'cwd': str(root), 'toolArgs': {'command': command}})};\n"
        "await hook(input);\n"
        "const samples = [];\n"
        "let last = null;\n"
        "for (let i = 0; i < 10; i++) {\n"
        "  const t0 = performance.now();\n"
        "  last = await hook(input);\n"
        "  samples.push(performance.now() - t0);\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ samples, denied: last?.permissionDecision === 'deny' }));\n"
    )
    env = {
        **os.environ,
        "COPILOT_PLUGIN_ROOT": str(PLUGIN),
        "PRETOOL_KILLSWITCH_STATE_FILE": str(root / "pretool.json"),
        "PATH": str(marker.parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("COPILOT_PROJECT_DIR", None)
    result = subprocess.run(
        [node, "--input-type=module", "-e", driver],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=15, creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    data = json.loads(result.stdout)
    assert data["denied"] is (name == "relevant")
    assert not marker.exists(), "extension mention-guard started a Python interpreter"
    median_ms = round(statistics.median(data["samples"]), 3)
    if name == "irrelevant":
        assert median_ms < 5.0, f"irrelevant shell prefilter exceeded 5 ms: {median_ms} ms"
    metrics = {
        "boundary": f"extension_{name}",
        "samples": len(data["samples"]),
        "median_ms": median_ms,
        "max_ms": round(max(data["samples"]), 3),
    }
    with capsys.disabled():
        print("\nmention-guard extension measurement: " + json.dumps(metrics, sort_keys=True))


def test_extension_replaces_hooks_json_without_python() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert "hooks" not in manifest
    assert not (PLUGIN / "hooks.json").exists()
    ext = (EXTENSION_DIR / "extension.mjs").read_text(encoding="utf-8")
    guard = (EXTENSION_DIR / "mention-guard.mjs").read_text(encoding="utf-8")
    assert "onPreToolUse" in ext
    for source in (ext, guard):
        assert not re.search(r"\bpython3?\b", source, re.IGNORECASE)


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_extension_guard_bounds_a_stalled_body_reader(tmp_path: Path) -> None:
    """A body file that never delivers data is denied as unscannable in time."""
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    stdin_event = {"toolName": "bash", "toolArgs": {"command": "gh pr comment 1 --body-file -"}}
    expected = _run_reference(root, stdin_event).stdout.strip()
    assert expected
    if sys.platform == "win32":
        import _winapi

        path = rf"\\.\pipe\mention-guard-ext-{os.getpid()}"
        handle = _winapi.CreateNamedPipe(
            path, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, _winapi.PIPE_UNLIMITED_INSTANCES,
            65536, 65536, 0, _winapi.NULL,
        )
    else:
        path = str(tmp_path / "stalled")
        os.mkfifo(path)
    try:
        started = time.monotonic()
        event = {"toolName": "bash", "toolArgs": {"command": f"gh pr comment 1 --body-file '{path}'"}}
        result = _run_extension(root, event, marker.parent)
        elapsed = time.monotonic() - started
    finally:
        if sys.platform == "win32":
            _winapi.CloseHandle(handle)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected
    assert elapsed < 10
    assert not marker.exists(), "extension mention-guard started a Python interpreter"


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        synchronize = 0x00100000
        wait_timeout = 0x00000102
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            return bool(kernel32.WaitForSingleObject(handle, 0) == wait_timeout)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_extension_guard_kills_stalled_git(tmp_path: Path) -> None:
    node = _node_executable()
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    pidfile = tmp_path / "git.pid"
    module_url = (EXTENSION_DIR / "mention-guard.mjs").as_uri()
    stall_code = (
        f"require('node:fs').writeFileSync({json.dumps(str(pidfile))}, String(process.pid));"
        "setTimeout(() => {}, 30000);"
    )
    driver = (
        f"import {{ performance }} from 'node:perf_hooks';\n"
        f"import {{ currentRepoCandidates }} from {json.dumps(module_url)};\n"
        f"const repos = await currentRepoCandidates({json.dumps(str(root))}, {{\n"
        "  deadlineMs: performance.now() + 250,\n"
        f"  gitCommand: [{json.dumps(node)}, ['-e', {json.dumps(stall_code)}]],\n"
        "});\n"
        "process.stdout.write(JSON.stringify(repos));\n"
    )
    started = time.monotonic()
    result = subprocess.run(
        [node, "--input-type=module", "-e", driver],
        cwd=root,
        env={**os.environ, "PATH": str(marker.parent) + os.pathsep + os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        creationflags=NO_WINDOW,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
    assert elapsed < 5
    if pidfile.is_file():
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 3
        while _pid_is_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_is_alive(pid), "the timed-out git process is still running"
    assert not marker.exists(), "extension mention-guard started a Python interpreter"


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_extension_entrypoint_activates_and_denies_mention(tmp_path: Path) -> None:
    node = _node_executable()
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    plugin_copy = tmp_path / "plugin-copy"
    ext_copy = plugin_copy / "extensions" / "copilot-extensions-maintainer"
    ext_copy.mkdir(parents=True)
    shutil.copy2(PLUGIN / "plugin.json", plugin_copy / "plugin.json")
    shutil.copy2(EXTENSION_DIR / "extension.mjs", ext_copy / "extension.mjs")
    shutil.copy2(EXTENSION_DIR / "mention-guard.mjs", ext_copy / "mention-guard.mjs")
    (ext_copy / "sdk-compat.mjs").write_text(
        "export async function loadExtensionSdk() {\n"
        "  return {\n"
        "    approveAll: () => ({ kind: 'approved' }),\n"
        "    async joinSession(opts) {\n"
        "      if (process.env.TEST_REJECT_JOIN === '1') throw new Error('hooks unsupported');\n"
        "      const hook = opts?.hooks?.onPreToolUse;\n"
        "      const safe = await hook({ toolName: 'powershell', workingDirectory: process.cwd(), toolArgs: { command: 'git status' } });\n"
        "      const denied = await hook({ toolName: 'bash', workingDirectory: process.cwd(), toolArgs: { command: 'gh pr comment 1 --body \"@copilot review\"' } });\n"
        "      process.stdout.write(JSON.stringify({ safe, denied }));\n"
        "      return { sessionId: 'test-session' };\n"
        "    },\n"
        "  };\n"
        "}\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PRETOOL_KILLSWITCH_STATE_FILE": str(root / "pretool.json"),
        "PATH": str(marker.parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    env.pop("COPILOT_PLUGIN_ROOT", None)
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("COPILOT_PROJECT_DIR", None)
    ok = subprocess.run(
        [node, str(ext_copy / "extension.mjs")],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=15, creationflags=NO_WINDOW,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stderr == ""
    data = json.loads(ok.stdout)
    assert data["safe"] == {}
    assert data["denied"]["permissionDecision"] == "deny"

    rejected = subprocess.run(
        [node, str(ext_copy / "extension.mjs")],
        cwd=root, env={**env, "TEST_REJECT_JOIN": "1"}, capture_output=True, text=True,
        encoding="utf-8", timeout=15, creationflags=NO_WINDOW,
    )
    assert rejected.returncode == 0, rejected.stderr
    assert rejected.stderr == SKIPPED
    assert not marker.exists()


@pytest.mark.parametrize("tool", ["bash", "powershell", "view", "rg", "glob", "PowerShell", "vendor.bash", None])
def test_extension_preserves_original_policy_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tool: str | None,
) -> None:
    guard = _load_guard()
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "fixture")
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *args: "owner/repository")
    monkeypatch.setattr(guard, "adopting_harness", lambda *args: True)
    monkeypatch.setattr(guard, "current_repo_matches", lambda *args, **kwargs: True)
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(json.dumps({
        "toolName": tool, "toolArgs": {"command": 'gh pr comment 1 --body "@copilot review"'},
    })))
    assert guard.main() == 0
    result = capsys.readouterr()
    assert result.err == ""
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    ext_result = _run_extension(
        root,
        {"toolName": tool, "toolArgs": {"command": 'gh pr comment 1 --body "@copilot review"'}},
        marker.parent,
    )
    assert ext_result.returncode == 0, ext_result.stderr
    if result.out:
        assert json.loads(result.out)["permissionDecision"] == "deny"
        assert json.loads(ext_result.stdout)["permissionDecision"] == "deny"
    else:
        assert ext_result.stdout == ""


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("case", ["read", "mention", "uninspectable", "stop", "symlink-stop", "malformed-stop"])
def test_extension_preserves_policy_and_killswitch_contract(tmp_path: Path, case: str) -> None:
    root = _guarded_workspace(tmp_path / "workspace")
    marker = _python_shims(tmp_path / "shims")
    state = root / "pretool.json"
    extra_env: dict[str, str] | None = None
    if case == "symlink-stop":
        target_state = tmp_path / "real-pretool.json"
        target_state.write_text('{"active": true}', encoding="utf-8")
        link_state = tmp_path / "link-pretool.json"
        try:
            link_state.symlink_to(target_state)
        except OSError:
            pytest.skip("File symlinks require elevated privilege on this Windows host")
        extra_env = {"PRETOOL_KILLSWITCH_STATE_FILE": str(link_state)}
    else:
        state.write_text(
            '{"active":"invalid"}' if case == "malformed-stop"
            else json.dumps({"active": case == "stop"}),
            encoding="utf-8",
        )
    command = "gh pr comment 1 --body-file -" if case == "uninspectable" else 'gh pr comment 1 --body "@copilot review"'
    payload = {
        "toolName": "view" if case == "read" else "powershell",
        "toolArgs": json.dumps({"command": command, "text": "\u00e9\u4e2d\U0001f680\nsecond line"}),
    }
    result = _run_extension(root, payload, marker.parent, include_legacy=False, extra_env=extra_env)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    if case in {"read", "stop", "symlink-stop"}:
        assert result.stdout == ""
    else:
        parsed = json.loads(result.stdout)
        assert parsed["permissionDecision"] == "deny"
        assert "permissionDecisionReason" in parsed
    assert not marker.exists()


def test_extension_preserves_windows_rooted_and_drive_relative_paths() -> None:
    node = _node_executable()
    module_url = (EXTENSION_DIR / "mention-guard.mjs").as_uri()
    driver = (
        f"import {{ rebaseRelativePath }} from {json.dumps(module_url)};\n"
        "const cases = [\n"
        "  rebaseRelativePath('C:\\\\work\\\\repo', '\\\\temp\\\\review.md', 'win32'),\n"
        "  rebaseRelativePath('C:\\\\work\\\\repo', '/temp/review.md', 'win32'),\n"
        "  rebaseRelativePath('C:\\\\work\\\\repo', 'C:body.txt', 'win32'),\n"
        "  rebaseRelativePath('C:\\\\work\\\\repo', 'D:body.txt', 'win32'),\n"
        "  rebaseRelativePath('C:\\\\work\\\\repo', '\\\\\\\\?\\\\C:\\\\long\\\\body.txt', 'win32'),\n"
        "  rebaseRelativePath('/work/repo', 'link/../secret.txt', 'linux'),\n"
        "];\n"
        "process.stdout.write(JSON.stringify(cases));\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", driver],
        capture_output=True, text=True, encoding="utf-8", timeout=10,
        creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    cases = json.loads(result.stdout)
    assert cases[0] == r"C:\temp\review.md"
    assert cases[1] == "C:/temp/review.md"
    assert cases[2].endswith("body.txt") and cases[2].startswith(r"C:\work\repo")
    assert cases[3] is None
    assert cases[4] == r"\\?\C:\long\body.txt"
    assert "link/../secret.txt" in cases[5]


def test_hook_exits_with_blocked_file_reader(tmp_path: Path) -> None:
    _enable_harness(tmp_path)
    script = PLUGIN / "scripts" / "copilot-mention-guard.py"
    wrapper = """
import runpy, sys, time
guard = runpy.run_path(sys.argv[1])
scope = guard["main"].__globals__
scope["target_repo_from_manifest"] = lambda *a: "o/r"
scope["current_repo_matches"] = lambda *a, **kw: True
scope["adopting_harness"] = lambda *a, **kw: True
def blocked_open(*a: object, **kw: object) -> None:
    time.sleep(30)
scope["open"] = blocked_open
raise SystemExit(guard["main"]())
"""
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", wrapper, str(script)],
        input=json.dumps({"toolName": "bash", "toolArgs": {
            "command": "gh pr comment 1 --body-file blocked",
        }}),
        cwd=tmp_path, capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["permissionDecision"] == "deny"
    assert time.monotonic() - started < 6


def test_hot_killswitch_restores_mention_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    adopted_harness: Path,
) -> None:
    guard = _load_guard()
    state = tmp_path / "pretool.json"
    monkeypatch.setenv("PRETOOL_KILLSWITCH_STATE_FILE", str(state))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(guard, "current_repo_matches", lambda *a, **k: True)
    payload = json.dumps({"toolName": "powershell", "toolArgs": {
        "command": 'gh pr comment 42 -R ThomasMichon/copilot-extensions --body "@copilot review"',
    }})
    for active in (False, True, False):
        state.write_text(json.dumps({"active": active}), encoding="utf-8")
        monkeypatch.setattr(guard.sys, "stdin", io.StringIO(payload))
        assert guard.main() == 0
        output = capsys.readouterr().out
        assert output == "" if active else json.loads(output)["permissionDecision"] == "deny"


def test_active_killswitch_returns_before_reading_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    state = tmp_path / "pretool.json"
    state.write_text('{"active": true}', encoding="utf-8")
    monkeypatch.setenv("PRETOOL_KILLSWITCH_STATE_FILE", str(state))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    class Unreadable:
        def read(self, *args: object) -> NoReturn:
            pytest.fail("active switch reached guard input")
    monkeypatch.setattr(guard.sys, "stdin", Unreadable())
    assert guard.main() == 0


@pytest.mark.parametrize("adoption", ["missing", "disabled", "malformed", "enabled", "local-disabled", "consumer-only"])
def test_only_project_adopters_reach_repository_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], adoption: str,
) -> None:
    guard = _load_guard()
    settings = tmp_path / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    if adoption in {"enabled", "local-disabled"}:
        _enable_harness(tmp_path)
    elif adoption == "disabled":
        settings.write_text('{"enabledPlugins":{"copilot-extensions-maintainer@copilot-extensions":false}}')
    elif adoption == "consumer-only":
        settings.write_text('{"enabledPlugins":{"copilot-extensions-harness@copilot-extensions":true}}')
    elif adoption == "malformed":
        settings.write_text("{")
    if adoption == "local-disabled":
        settings.with_name("settings.local.json").write_text(
            '{"enabledPlugins":{"copilot-extensions-maintainer@copilot-extensions":false}}')
    global_home = tmp_path / "global-home"
    global_settings = global_home / ".copilot" / "settings.json"
    global_settings.parent.mkdir(parents=True)
    global_settings.write_text('{"enabledPlugins":{"copilot-extensions-maintainer@copilot-extensions":true}}')
    monkeypatch.setenv("HOME", str(global_home))
    monkeypatch.setenv("USERPROFILE", str(global_home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(guard, "current_repo_matches", lambda *a, **kw: True)
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(json.dumps({
        "toolName": "powershell", "cwd": str(tmp_path),
        "toolArgs": {"command": 'gh pr comment 1 --body "@copilot review"'},
    })))
    assert guard.run_guard() == 0
    output = capsys.readouterr().out
    assert bool(output) == (adoption == "enabled")
    if output:
        assert json.loads(output)["permissionDecision"] == "deny"


def test_adoption_stops_at_nested_repository_boundary(tmp_path: Path) -> None:
    guard = _load_guard()
    _enable_harness(tmp_path)
    nested = tmp_path / "nested"
    (nested / ".git").mkdir(parents=True)
    assert not guard.adopting_harness(str(nested), time.monotonic() + 1)
    assert guard.adopting_harness(str(tmp_path / "child"), time.monotonic() + 1)


def test_unexpected_guard_failure_is_a_successful_noop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    def failure() -> NoReturn:
        raise RuntimeError("private exception details")
    monkeypatch.setattr(guard, "main", failure)
    assert guard.run_guard() == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "skipped" in captured.err
    assert "private exception details" not in captured.err


def test_extension_hook_fails_open_on_unexpected_error(tmp_path: Path) -> None:
    node = _node_executable()
    marker = _python_shims(tmp_path / "shims")
    module_url = (EXTENSION_DIR / "mention-guard.mjs").as_uri()
    driver = (
        f"import {{ createMentionGuardHook }} from {json.dumps(module_url)};\n"
        "const reported = [];\n"
        "const hook = createMentionGuardHook({ pluginRoot: '/nonexistent', report: msg => reported.push(msg) });\n"
        "const throwing = { get toolName() { throw new Error('private exception details'); } };\n"
        "const res = await hook(throwing);\n"
        "process.stdout.write(JSON.stringify({ res, reported }));\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", driver],
        capture_output=True, text=True, encoding="utf-8", timeout=10,
        env={**os.environ, "PATH": str(marker.parent) + os.pathsep + os.environ.get("PATH", "")},
        creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["res"] == {}
    assert data["reported"] == [SKIPPED]
    assert not marker.exists()


def test_plugin_process_directory_is_not_session_adoption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _load_guard()
    _enable_harness(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("COPILOT_PROJECT_DIR", raising=False)
    assert not guard.adopting_harness(None, time.monotonic() + 1)
    monkeypatch.setenv("COPILOT_PROJECT_DIR", str(tmp_path))
    assert guard.adopting_harness(None, time.monotonic() + 1)


@pytest.mark.parametrize("nested_adopted", [False, True])
def test_explicit_tool_directory_precedes_project_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], nested_adopted: bool,
) -> None:
    guard = _load_guard()
    _enable_harness(tmp_path)
    nested = tmp_path / "nested"
    (nested / ".git").mkdir(parents=True)
    if nested_adopted:
        _enable_harness(nested)
    monkeypatch.setenv("COPILOT_PROJECT_DIR", str(tmp_path))
    inspected = []
    def matches(target: str, cwd: str | None, **kwargs: object) -> bool:
        inspected.append(cwd)
        return True
    monkeypatch.setattr(guard, "current_repo_matches", matches)
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(json.dumps({
        "toolName": "powershell", "toolArgs": {
            "cwd": str(nested), "command": 'gh pr comment 1 --body "@copilot review"',
        },
    })))
    assert guard.run_guard() == 0
    output = capsys.readouterr().out
    assert bool(output) == nested_adopted
    assert inspected == ([str(nested)] if nested_adopted else [])


@pytest.mark.parametrize("body_args", [
    "--body-file body.txt", "--body-file=body.txt", "-F body=@body.txt",
    "--input body.json", "--input=body.json",
])
@pytest.mark.parametrize("mention_in_workspace", [False, True])
def test_relative_body_reads_use_resolved_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    body_args: str, mention_in_workspace: bool,
) -> None:
    guard = _load_guard()
    workspace = tmp_path / "workspace"
    process = tmp_path / "process"
    workspace.mkdir()
    process.mkdir()
    _enable_harness(workspace)
    for directory, mention in ((workspace, mention_in_workspace), (process, not mention_in_workspace)):
        text = "@copilot review" if mention else "safe body"
        (directory / "body.txt").write_text(text, encoding="utf-8")
        (directory / "body.json").write_text(json.dumps({"body": text}), encoding="utf-8")
    monkeypatch.chdir(process)
    monkeypatch.setattr(guard, "current_repo_matches", lambda *a, **kw: True)
    monkeypatch.setattr(guard, "target_repo_from_manifest", lambda *a: "o/r")
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(json.dumps({
        "cwd": str(workspace), "toolName": "bash", "toolArgs": {
            "command": ("gh pr comment 1 " if body_args.startswith("--body-file")
                        else "gh api repos/o/r/issues/1/comments --method POST ") + body_args,
        },
    })))
    assert guard.run_guard() == 0
    output = capsys.readouterr().out
    assert bool(output) == mention_in_workspace


@pytest.mark.parametrize("target_adopted", [False, True])
def test_linked_workspace_uses_physical_repository_boundary(tmp_path: Path, target_adopted: bool) -> None:
    guard = _load_guard()
    outer = tmp_path / "outer"
    _enable_harness(outer)
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    target = checkout / "subdirectory"
    target.mkdir()
    if target_adopted:
        _enable_harness(checkout)
    link = outer / "linked-subdirectory"
    if os.name == "nt":
        created = subprocess.run(
            [os.environ["COMSPEC"], "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
        )
        assert created.returncode == 0, (created.stdout, created.stderr)
    else:
        link.symlink_to(target, target_is_directory=True)
    assert guard.adopting_harness(str(link), time.monotonic() + 1) == target_adopted


def _historical_hook(git: str, repository: str, revision: str) -> str:
    for package in ("copilot-extensions-maintainer", "copilot-extensions-harness"):
        baseline = subprocess.run(
            [git, "-C", repository, "show", f"{revision}:plugins/{package}/hooks.json"],
            capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
        )
        if baseline.returncode == 0:
            return cast(str, json.loads(baseline.stdout)["hooks"]["preToolUse"][0]["powershell"])
    raise AssertionError(baseline.stderr)


@pytest.mark.parametrize("available", ["maintainer", "harness", "missing"])
def test_historical_hook_resolves_package_at_the_selected_revision(
    monkeypatch: pytest.MonkeyPatch, available: str,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        present = f"copilot-extensions-{available}/hooks.json" in argv[-1]
        content = json.dumps({"hooks": {"preToolUse": [{"powershell": "historical-wrapper"}]}})
        return subprocess.CompletedProcess(argv, 0 if present else 128, content, "missing baseline")

    monkeypatch.setattr(subprocess, "run", run)
    if available == "missing":
        with pytest.raises(AssertionError, match="missing baseline"):
            _historical_hook("git", "source", "a" * 40)
    else:
        assert _historical_hook("git", "source", "a" * 40) == "historical-wrapper"
    assert len(calls) == (1 if available == "maintainer" else 2)
    assert all(call[:4] == ["git", "-C", "source", "show"] for call in calls)
    assert all(call[-1].startswith("a" * 40 + ":plugins/") for call in calls)
