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
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict, cast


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
_STATE_CLOSED = re.compile(
    r"""(?:-f\s+["']?state=closed["']?|["']state["']\s*:\s*["']closed["'])""",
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


def _command_rest(command: str, start: int) -> str:
    """Keep quoted arguments, masking substitutions classified independently."""
    result: list[str] = []
    quote = ""
    substitutions: list[tuple[str, str]] = []
    index = start
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            result.append(" " if substitutions else command[index:index + 2])
            index += 2
            continue
        if substitutions and not quote and char == substitutions[-1][1]:
            quote, _ = substitutions.pop()
            result.append(" ")
            index += 1
            continue
        if char == "`" and quote != "'":
            substitutions.append((quote, "`"))
            quote = ""
        elif command.startswith("$(", index) and quote != "'":
            substitutions.append((quote, ")"))
            quote = ""
            index += 1
        elif quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(" and substitutions:
            substitutions.append(("", ")"))
        elif not substitutions and char in ";|&\n\r()":
            break
        result.append(" " if substitutions else char)
        index += 1
    return "".join(result)


def _command_repo(rest: str) -> str | None:
    try:
        tokens = shlex.split(rest)
    except ValueError:
        return None
    for index, token in enumerate(tokens):
        if token.lower() == "--repo" and index + 1 < len(tokens):
            repo = tokens[index + 1]
        elif token.lower().startswith("--repo="):
            repo = token.partition("=")[2]
        else:
            continue
        if re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            return repo
    return None


def _find_close_attempts(cmd: str) -> list[CloseAttempt]:
    """Every ``gh pr close``/API-equivalent invocation found in ``cmd``.

    Each result carries ``number`` and an optional ``repo`` (``None`` when the
    command relies on ambient ``gh`` repo resolution, e.g. run from within a
    checkout -- the caller resolves that case via ``gh repo view``).
    """
    attempts: list[CloseAttempt] = []
    for m in _GH_PR_CLOSE.finditer(cmd):
        attempts.append({
            "number": int(m.group("number")),
            "repo": _command_repo(_command_rest(cmd, m.end())),
        })
    for m in _GH_API_PULL.finditer(cmd):
        if not _STATE_CLOSED.search(_command_rest(cmd, m.end())):
            continue
        attempts.append({
            "number": int(m.group("number")),
            "repo": m.group("repo"),
        })
    return attempts


def needs_observations(payload: dict[str, Any]) -> bool:
    """Classify the same shell/argument aliases used by the live guard."""
    if _truthy_off(os.environ.get("PR_SUPERSEDE_GUARD")) or _mode(os.environ) == "off":
        return False
    tool = str(payload.get("toolName") or payload.get("tool_name") or "")
    if tool not in SHELL_TOOLS:
        return False
    args = _as_args(payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input"))
    command = _pick(args, CMD_ARG_KEYS)
    return bool(command and "close" in command.lower() and _find_close_attempts(command))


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
        (command, str(event.get("cwd") or ""))
        for event in (events if events is not None else [payload])
        if (command := _event_command(event)) and "close" in command.lower()
    ]
    attempts = [
        (attempt, cwd) for command, cwd in commands
        for attempt in _find_close_attempts(command)
    ]
    if not attempts:
        return None

    lookup = pr_lookup if pr_lookup is not None else (
        lambda repo, number, cwd_, dl: _default_pr_lookup(repo, number, cwd_, dl, budget=budget)
    )
    whoami = current_login if current_login is not None else (
        lambda cwd_, dl: _default_current_login(cwd_, dl, budget=budget)
    )

    reasons: list[str] = []
    incomplete = any("$(" in command or "`" in command for command, _ in commands)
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
