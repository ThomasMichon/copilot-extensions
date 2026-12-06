#!/usr/bin/env python3
"""PR-supersede guard -- a Copilot CLI ``preToolUse`` command hook.

Requests permission before an agent closes another author's open pull request
through the ``gh`` CLI. The default no-supersession rule prevents unattended
replacement of a contributor's active proposal. A Maintainer acting on the
operator's direct instruction may request permission for the named closure.
The host's existing permission settings apply, including automatic approval.
A permission response is not proof of operator direction. The agent must
retain that independent requirement; this hook cannot verify prior conversation
text or trust an agent-supplied authorization claim.

It is the fourth member of the write-routing guard family, complementing:
  * ``statelessness_guard`` -- blocks personal-state writes INTO a stateless
    harness.
  * ``cross_repo_guard`` -- blocks writes INTO an agent-guarded related repo.
  * ``anchor_write_guard`` -- blocks writes INTO a worktree-class repo's anchor.
  * ``pr_supersede_guard`` (this one) -- requests permission before
    CLOSING another author's open pull request.

Wiring: agent-worktrees' ``hooks.json`` declares a ``preToolUse`` command hook
that runs ``hook_client.py``, which loads and runs this module's ``decide()``
alongside its siblings. The hook payload arrives as JSON on **stdin**; the
decision is written as JSON to **stdout**:

    {"permissionDecision": "ask", "permissionDecisionReason": "<nudge>"}

Anything else (empty / an allow) lets the tool proceed.

**Scope, deliberately narrow.** Only ``gh pr close <n>`` (and the equivalent
``gh api .../pulls/<n>`` PATCH-to-closed) is guarded. Merging another
contributor's already-approved PR is ordinary, legitimate maintainer behavior
and is NOT guarded. Only a PR that is currently OPEN and authored by someone
other than the currently gh-authenticated identity triggers the default
permission request; closing your own PR, or a PR already closed/merged, always
passes. The guard does not authorize creating a replacement PR or bypassing
the target repository's review, check, or merge requirements.

**Fail-open by construction.** ``preToolUse`` command hooks are fail-closed on
a non-zero exit (a crash would DENY every tool). So this script wraps
everything and, on ANY error or ambiguity -- ``gh`` unavailable, not
authenticated, network/API failure, unparseable command -- emits nothing and
exits 0. It only asks (or denies in explicit ``deny`` mode) on a clear,
confirmed close of a confirmed other-author, confirmed-open PR.

Escape hatches / modes:
  * ``PR_SUPERSEDE_GUARD=off`` (or 0/false/no) disables it entirely.
  * ``PR_SUPERSEDE_GUARD_MODE=ask|deny|warn|off`` (default ``ask``) picks the
    action on a hit. ``ask`` uses the host's normal permission handler for
    cross-author closes; ``deny`` refuses even when that handler automatically
    approves tools. Neither mode grants authority to replace another author's PR.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict, cast

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from anchor_shell_parser import (
    git_tokens, normalize_post_command, shell_command_substitutions, shell_segments,
)


class CloseAttempt(TypedDict):
    number: int
    repo: str | None

# --- Tool classification (mirrors the sibling guards) -------------------------
SHELL_TOOLS = frozenset({
    "bash", "sh", "shell", "powershell", "pwsh", "cmd", "run", "run_command",
    "execute", "exec", "terminal",
})
CMD_ARG_KEYS = ("command", "cmd", "script", "commandLine", "commandline", "input")

_IS_WIN = os.name == "nt"
_GH_TIMEOUT_S = 15.0

# ``gh pr close <number> [--repo <owner>/<repo>] [...]``. The number must be a
# standalone token immediately after ``close`` (not a URL) -- ``gh`` also
# accepts a PR URL or branch name in that position, which is out of scope for
# this narrow, deliberately conservative first cut (fail open on that shape).
_GH_PR_CLOSE = re.compile(
    r"\bgh\s+pr\s+close\s+(?P<number>\d+)\b",
    re.IGNORECASE,
)

# The REST-API equivalent: ``gh api repos/<owner>/<repo>/pulls/<number> ...
# -f state=closed`` (or ``-X PATCH`` with a JSON body containing
# ``"state": "closed"`` / ``"state":"closed"``).
_GH_API_PULL = re.compile(
    r"\bgh\s+api\s+(?:[\w.-]+\.com)?/?repos/(?P<repo>[\w.-]+/[\w.-]+)/pulls/"
    r"(?P<number>\d+)\b",
    re.IGNORECASE,
)


def _truthy_off(v: str | None) -> bool:
    return (v or "").strip().lower() in {"off", "0", "false", "no"}


def _mode(env: Mapping[str, str]) -> str:
    configured = (env.get("PR_SUPERSEDE_GUARD_MODE") or "").strip().lower()
    if not configured:
        return "ask"
    return configured if configured in {"deny", "ask", "warn", "off"} else "deny"


def _as_args(tool_args: Any) -> dict[str, Any]:
    if isinstance(tool_args, str):
        try:
            parsed = json.loads(tool_args)
            return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {"command": tool_args}
        except (ValueError, TypeError):
            return {"command": tool_args}
    return cast(dict[str, Any], tool_args) if isinstance(tool_args, dict) else {}


def _pick(args: dict[str, Any], keys: Sequence[str]) -> str | None:
    for k in keys:
        v = args.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _command_repo(tokens: list[str]) -> str | None:
    repo = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token in {"--comment", "-c"}:
            index += 2
            continue
        if token == "--repo" and index + 1 < len(tokens):
            index += 1
            repo = tokens[index]
        elif token.startswith("--repo="):
            repo = token.partition("=")[2]
        index += 1
    return repo if repo and re.fullmatch(r"[\w.-]+/[\w.-]+", repo) else None


def _api_closes(tokens: list[str]) -> bool:
    state = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        field = None
        if token in {"--jq", "-q", "--template", "-t"}:
            index += 2
            continue
        if token.startswith(("--jq=", "--template=")):
            index += 1
            continue
        if token in {"-f", "-F", "--field", "--raw-field"} and index + 1 < len(tokens):
            index += 1
            field = tokens[index]
        elif token.startswith(("--field=", "--raw-field=")):
            field = token.partition("=")[2]
        if field is not None:
            if field.startswith("state="):
                state = field.partition("=")[2]
        elif token.lstrip("<").startswith("{"):
            try:
                body = json.loads(token.lstrip("<"))
            except ValueError:
                pass
            else:
                if isinstance(body, dict) and isinstance(body.get("state"), str):
                    state = body["state"]
        index += 1
    return isinstance(state, str) and state.lower() == "closed"


_COMMAND_NAMES = {
    "gh", "bash", "sh", "powershell", "pwsh", "cmd",
    "command", "env", "exec", "builtin", "nohup", "sudo", "doas", "time", "timeout",
}


def _literals(tool: str) -> str:
    if tool.lower() in {"powershell", "pwsh"}:
        return r"""'(?:''|[^'])*'|"(?:`.|[^"`])*"|`."""
    if tool.lower() == "cmd":
        return r'"[^"]*"|\^.'
    return r"""'[^']*'|"(?:\\.|[^"\\])*"|\\."""


def _without_redirections(segment: str, tool: str) -> str:
    """Remove unquoted redirections, keeping only here-string operands."""
    literals = _literals(tool)
    pattern = re.compile(
        rf"(?P<literal>{literals})"
        r"|(?P<op>(?:(?<!\S)\d+|&|\*)?(?:<<<|<<-?|>>|>|<))(?P<dup>&(?:\d+|-))?"
        rf"(?P<gap>\s*)(?P<arg>{literals}|[^\s'\"<>|&;(){{}}]+)?"
    )

    def replace(match: re.Match[str]) -> str:
        if match["literal"] is not None:
            return match[0]
        if match["dup"] or match["op"].endswith("<<<"):
            return " " + match["gap"] + (match["arg"] or "")
        return " "

    return pattern.sub(replace, segment)


def _command_name(token: str) -> str:
    name = re.split(r"[\\/]", token)[-1].lower().removesuffix(".exe")
    return name if name in _COMMAND_NAMES else token


def _executable_tokens(segment: str, tool: str) -> list[str]:
    tokens = git_tokens(_without_redirections(segment, tool), tool)
    while tokens:
        tokens[0] = _command_name(tokens[0].lstrip("({"))
        if not tokens[0] or tokens[0] in {"then", "else", "do", "if", "elif", "while", "until", "!"}:
            tokens.pop(0)
            continue
        if re.match(r"^[A-Za-z_]\w*=", tokens[0]):
            tokens.pop(0)
            continue
        wrapper = tokens[0].lower()
        if wrapper not in {"command", "env", "exec", "builtin", "nohup", "sudo", "doas", "time", "timeout"}:
            break
        tokens.pop(0)
        while tokens and tokens[0].startswith("-"):
            option = tokens.pop(0)
            if wrapper == "command" and option in {"-v", "-V"}:
                return []
            if option == "--":
                break
            if wrapper == "env" and option in {"-S", "--split-string"} and tokens:
                tokens = git_tokens(tokens.pop(0), tool) + tokens
                break
            if wrapper == "timeout" and option in {"-s", "--signal", "-k", "--kill-after"} and tokens:
                tokens.pop(0)
            elif option in {"-u", "--unset", "-C", "--chdir", "-a", "--argv0", "--user", "-g", "--group"} and tokens:
                tokens.pop(0)
        if wrapper == "timeout" and tokens:
            tokens.pop(0)
    return tokens


def _command_groups(segment: str, tool: str) -> list[str]:
    """Split group boundaries after executable substitutions have been masked."""
    tokens = _executable_tokens(segment, tool)
    if tokens and tokens[0].lower() in {"echo", "printf", "write-output", "write-host"}:
        return [segment]
    pattern = _literals(tool) + r"|[$@]\{[^{}]*\}|[{}()]"
    groups: list[str] = []
    start = 0
    for match in re.finditer(pattern, segment):
        if match[0] in {"{", "}", "(", ")"}:
            groups.append(segment[start:match.start()])
            start = match.end()
    groups.append(segment[start:])
    return groups


def _literal_invocation(segment: str, shell: str, scan_budget: list[int]) -> list[str]:
    effective, _ = normalize_post_command(
        segment, shell, normalize=lambda value: value, scan_budget=scan_budget,
    )
    return _executable_tokens(effective, shell) if effective is not None else []


def _find_close_attempts(cmd: str, tool: str = "bash") -> tuple[list[CloseAttempt], bool]:
    """Every ``gh pr close``/API-equivalent invocation found in ``cmd``.

    Each result carries ``number`` and an optional ``repo`` (``None`` when the
    command relies on ambient ``gh`` repo resolution, e.g. run from within a
    checkout -- the caller resolves that case via ``gh repo view``).
    """
    attempts: list[CloseAttempt] = []
    pending = [(cmd, tool)]
    has_substitutions = False
    scan_budget = [max(1024, len(cmd) * 8)]
    try:
        _scan_close_attempts(pending, attempts, scan_budget, substitutions := [False])
        has_substitutions = substitutions[0]
    except ValueError:
        # A bounded-parser failure keeps targets already found as incomplete.
        if not attempts:
            raise
        return attempts, True
    return attempts, has_substitutions


def _scan_close_attempts(
    pending: list[tuple[str, str]], attempts: list[CloseAttempt],
    scan_budget: list[int], substitutions: list[bool],
) -> None:
    while pending:
        command, shell = pending.pop()
        # Descriptor duplications contain "&"; mask them before command splitting.
        command = re.sub(
            rf"({_literals(shell)})|(?:(?<!\S)\d+)?[<>]&(?:\d+|-)",
            lambda match: match[1] if match[1] is not None else " ", command,
        )
        for segment in shell_segments(command, shell):
            spans: list[tuple[int, int]] = []
            children = shell_command_substitutions(segment, shell, scan_budget=scan_budget, spans=spans)
            substitutions[0] |= bool(children)
            pending.extend((child, shell) for child in children)
            for start, end in reversed(spans):
                segment = segment[:start] + "__substitution__" + segment[end:]
            for group in _command_groups(segment, shell):
                tokens = _literal_invocation(group, shell, scan_budget)
                if tokens and tokens[0].lower() in {"bash", "sh", "powershell", "pwsh", "cmd", "eval", "invoke-expression", "iex"}:
                    executable = tokens[0].lower()
                    if executable in {"eval", "invoke-expression", "iex"}:
                        pending.append((" ".join(tokens[1:]), shell))
                    else:
                        for index, token in enumerate(tokens[1:], 1):
                            option = token.lower()
                            if index + 1 >= len(tokens):
                                break
                            if executable in {"bash", "sh"}:
                                if option == "--command" or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", token):
                                    pending.append((tokens[index + 1], executable))
                                    break
                            elif executable == "cmd" and option in {"/c", "/k"}:
                                pending.append((" ".join(tokens[index + 1:]), executable))
                                break
                            elif executable in {"powershell", "pwsh"} and option in {"-c", "-command", "--command"}:
                                pending.append((" ".join(tokens[index + 1:]), executable))
                                break
                pr = _GH_PR_CLOSE.fullmatch(" ".join(tokens[:4]))
                if pr:
                    attempts.append({
                        "number": int(pr["number"]), "repo": _command_repo(tokens[4:]),
                    })
                api = _GH_API_PULL.fullmatch(" ".join(tokens[:3]))
                if api and _api_closes(tokens[3:]):
                    attempts.append({"number": int(api["number"]), "repo": api["repo"]})


def needs_observations(payload: dict[str, Any]) -> bool:
    """Classify the same shell/argument aliases used by the live guard."""
    if _truthy_off(os.environ.get("PR_SUPERSEDE_GUARD")) or _mode(os.environ) == "off":
        return False
    tool = str(payload.get("toolName") or payload.get("tool_name") or "")
    if tool not in SHELL_TOOLS:
        return False
    args = _as_args(payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input"))
    command = _pick(args, CMD_ARG_KEYS)
    if not command or "close" not in command.lower():
        return False
    try:
        return bool(_find_close_attempts(command, tool)[0])
    except ValueError:
        # Parser exhaustion must not abort batch recovery; let decide() resolve it.
        return True


def owned_cleanup_failure(error: BaseException) -> bool:
    """Recognize the canonical error without acquiring the SDK for cheap guards."""
    try:
        from agent_procutil.owned_process import OwnedCleanupError
    except Exception:
        return False
    return isinstance(error, OwnedCleanupError)


def _run_gh(
    args: list[str], cwd: str, deadline: float | None, *, budget: Any = None,
) -> str | None:
    timeout = _GH_TIMEOUT_S
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return None
    try:
        if budget is not None:
            from agent_procutil.owned_process import run_caller_owned

            proc = run_caller_owned(
                ["gh", *args], cwd=cwd or None, env=dict(os.environ),
                timeout=timeout, max_stdout_bytes=65536, max_stderr_bytes=4096,
                budget=budget,
                borrow_parent_scope=bool(os.environ.get("AGENT_WORKTREES_PRE_SETTLEMENT_DEADLINE")),
            )
        else:
            proc = subprocess.run(
                ["gh", *args], cwd=cwd or None,
                capture_output=True, text=True, timeout=timeout,
                creationflags=(0x08000000 if _IS_WIN else 0),
            )
    except (OSError, subprocess.SubprocessError) as error:
        if budget is not None and owned_cleanup_failure(error):
            raise
        return None
    if proc.returncode != 0:
        return None
    return cast(str, proc.stdout)


def _default_current_login(
    cwd: str, deadline: float | None, *, budget: Any = None,
) -> str | None:
    out = _run_gh(["api", "user", "--jq", ".login"], cwd, deadline, budget=budget)
    return out.strip() if out else None


def _default_pr_lookup(
    repo: str | None, number: int, cwd: str, deadline: float | None, *, budget: Any = None,
) -> dict[str, str] | None:
    args = ["pr", "view", str(number), "--json", "author,state"]
    if repo:
        args += ["--repo", repo]
    out = _run_gh(args, cwd, deadline, budget=budget)
    if not out:
        return None
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return None
    author = data.get("author") or {}
    login = author.get("login") if isinstance(author, dict) else None
    state = data.get("state")
    if not isinstance(login, str) or not isinstance(state, str):
        return None
    return {"login": login, "state": state}


def _operator_confirmation_reason(number: int, repo: str | None, author: str) -> str:
    where = f" in {repo}" if repo else ""
    return (
        f"Confirm that the current operator directly authorized closing PR "
        f"#{number}{where}, an open pull request authored by {author}. If not, "
        "leave it open and coordinate with its author. Preserve the original "
        "contributor's attribution and follow the repository's normal review, "
        "check, and merge requirements."
    )


def _hit_to_output(reason: str, mode: str) -> dict[str, str] | None:
    if not reason or mode == "off":
        return None
    if mode == "warn":
        return {"additionalContext": reason}
    if mode == "ask":
        if len(reason) > 4096:
            return {
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    "Too many protected closure targets for a complete confirmation. "
                    "Use separate tool calls."
                ),
            }
        return {"permissionDecision": "ask", "permissionDecisionReason": reason}
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def _confirmation(reasons: list[str], mode: str, incomplete: bool) -> dict[str, str] | None:
    reason = "\n\n".join(dict.fromkeys(reasons))
    if incomplete and reasons and mode == "ask":
        return _hit_to_output(
            reason + "\n\nOther closure targets could not be checked. "
            "Use separate tool calls so each protected closure can be confirmed.",
            "deny",
        )
    return _hit_to_output(reason, mode)


def _event_command(payload: dict[str, Any]) -> str | None:
    tool = str(payload.get("toolName") or payload.get("tool_name") or "")
    if tool not in SHELL_TOOLS:
        return None
    args = _as_args(payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input"))
    return _pick(args, CMD_ARG_KEYS)


def decide(
    payload: dict[str, Any], *, env: Mapping[str, str] | None = None,
    home: str | Path | None = None,
    current_login: Callable[[str, float | None], str | None] | None = None,
    pr_lookup: Callable[[str | None, int, str, float | None], dict[str, str] | None] | None = None,
    deadline: float | None = None, budget: Any = None,
    events: Sequence[dict[str, Any]] | None = None,
) -> dict[str, str] | None:
    """Return a hook-output decision dict, or None to allow. Pure/injectable.

    ``current_login`` and ``pr_lookup`` are injectable callables (tests supply
    fakes to avoid real ``gh`` subprocess calls):
        current_login(cwd, deadline) -> str | None
        pr_lookup(repo, number, cwd, deadline) -> {"login": str, "state": str} | None
    """
    env = env if env is not None else os.environ
    home = Path(home) if home is not None else Path.home()  # noqa: F841 (parity w/ siblings)

    if _truthy_off(env.get("PR_SUPERSEDE_GUARD")):
        return None
    mode = _mode(env)
    if mode == "off":
        return None

    commands = [
        (
            command, str(event.get("cwd") or ""),
            str(event.get("toolName") or event.get("tool_name") or ""),
        )
        for event in (events if events is not None else [payload])
        if (command := _event_command(event)) and "close" in command.lower()
    ]
    classified: list[tuple[tuple[list[CloseAttempt], bool], str]] = []
    parse_error: ValueError | None = None
    for command, cwd, tool in commands:
        try:
            classified.append((_find_close_attempts(command, tool), cwd))
        except ValueError as error:
            # Keep checking the other events; one unparseable event is incomplete.
            parse_error = parse_error or error
            classified.append((([], True), cwd))
    attempts = [(attempt, cwd) for (found, _), cwd in classified for attempt in found]
    if not attempts:
        if parse_error is not None:
            raise parse_error
        return None

    lookup = pr_lookup if pr_lookup is not None else (
        lambda repo, number, cwd_, dl: _default_pr_lookup(repo, number, cwd_, dl, budget=budget)
    )
    whoami = current_login if current_login is not None else (
        lambda cwd_, dl: _default_current_login(cwd_, dl, budget=budget)
    )

    reasons: list[str] = []
    incomplete = any(substitutions for (_, substitutions), _ in classified)
    logins: dict[str, str | None] = {}
    for attempt, cwd in attempts:
        if deadline is not None and time.monotonic() >= deadline:
            incomplete = True
            break
        try:
            pr = lookup(attempt["repo"], attempt["number"], cwd, deadline)
            if pr is None or pr.get("state") not in {"OPEN", "CLOSED", "MERGED"}:
                incomplete = True
                continue
            if pr["state"] != "OPEN":
                continue
            author = pr.get("login")
            if not author:
                incomplete = True
                continue
            if cwd not in logins:
                logins[cwd] = whoami(cwd, deadline)
            me = logins[cwd]
        except Exception as error:
            pending = _confirmation(reasons, mode, incomplete=True)
            if pending:
                setattr(error, "pretool_decision", pending)
            raise
        if not me:
            incomplete = True
            continue
        if me.lower() == author.lower():
            continue
        reason = _operator_confirmation_reason(attempt["number"], attempt["repo"], author)
        if mode == "deny":
            return _hit_to_output(reason, mode)
        reasons.append(reason)
    return _confirmation(reasons, mode, incomplete)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        decision = decide(payload)
        if decision:
            sys.stdout.write(json.dumps(decision))
    except Exception:
        # Fail OPEN: never deny on a guard error (preToolUse is fail-closed on a
        # non-zero exit, so we must exit 0 and not emit a deny).
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
