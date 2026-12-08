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
permission request; your own PR, or one already closed/merged, passes when the
guard can look it up. The guard does not authorize creating a replacement PR or
bypassing the target repository's review, check, or merge requirements.

**Fail-open on errors.** Command hooks fail closed on a non-zero exit, so this
script wraps everything and, on any error (``gh`` unavailable or signed out,
network/API failure, unparseable command), emits nothing and exits 0.
Exceptions: a close whose repository comes from shell state the guard cannot
read (e.g. an exported ``GH_REPO``), and a partly confirmed compound close, ask
(or deny in ``deny`` mode) without proving the PR is another author's.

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
_CANONICAL_SHELLS = frozenset({"bash", "sh", "powershell", "pwsh", "cmd"})
CMD_ARG_KEYS = ("command", "cmd", "script", "commandLine", "commandline", "input")

_IS_WIN = os.name == "nt"
_GH_TIMEOUT_S = 15.0

# Indicator for ``gh pr close <number>``. Parsing uses ``_pr_close_attempt``,
# which also accepts flags before the target and PR URLs. Branch-name and
# no-argument targets remain out of scope (fail open on that shape).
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


UNRESOLVED_REPO = "<unresolved>"


def _normalize_repo(selector: str) -> str:
    """``[HOST/]OWNER/REPO`` or a repository URL, else ``UNRESOLVED_REPO``."""
    value = re.sub(r"^(?:https?://|git@)", "", selector.strip()).replace(":", "/", 1)
    value = re.sub(r"(?:\.git)?/*$", "", value)
    if re.fullmatch(r"(?:[\w.-]+/)?[\w.-]+/[\w.-]+", value):
        return value
    return UNRESOLVED_REPO


def _command_repo(tokens: list[str], env_repo: str | None = None) -> str | None:
    """The ``gh`` repo selector, ``None`` for ambient, or ``UNRESOLVED_REPO``."""
    repo = env_repo
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token in {"--comment", "-c"}:
            index += 2
            continue
        if token in {"--repo", "-R"}:
            index += 1
            repo = tokens[index] if index < len(tokens) else ""
        elif token.startswith(("--repo=", "-R=")):
            repo = token.partition("=")[2]
        elif token.startswith("-R"):
            repo = token[2:]
        index += 1
    return None if repo is None else _normalize_repo(repo)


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


_PROCESS_WRAPPERS = {
    "command", "env", "exec", "builtin", "nohup", "sudo", "doas", "time", "timeout",
    "nice", "ionice", "stdbuf", "setsid", "chrt", "taskset", "coproc", "call", "flock", "xargs",
}
# Options that take a separate value, per wrapper (shared ones apply to all).
_VALUE_OPTIONS = {
    "time": {"-f", "--format", "-o", "--output"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "flock": {"-w", "--wait", "--timeout", "-E", "--conflict-exit-code", "-c", "--command"},
    "sudo": {"-u", "--user", "-g", "--group", "-p", "--prompt", "-C", "--close-from", "-D", "--chdir", "-h", "--host", "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user", "-R", "--chroot", "-a", "--auth-type"},
    "doas": {"-u", "-C", "-a"},
    "xargs": {"-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args",
              "-P", "--max-procs", "-s", "--max-chars", "--process-slot-var"},
}
# Wrappers followed by one positional value (duration, priority, CPU mask, lock file).
_POSITIONAL_WRAPPERS = {"timeout", "chrt", "taskset", "flock"}
# CMD "if" conditions that take one operand after the keyword.
_CMD_IF_OPERAND = {"exist", "errorlevel", "defined", "cmdextversion"}
_CMD_IF_COMPARE = {"equ", "neq", "lss", "leq", "gtr", "geq", "=="}
_COMMAND_NAMES = {"gh", "bash", "sh", "powershell", "pwsh", "cmd", "find", *_PROCESS_WRAPPERS}


def _skip_cmd_if(tokens: list[str]) -> None:
    """Drop a CMD ``if`` keyword and its condition, leaving the command."""
    tokens.pop(0)
    for flag in ("/i", "not"):
        if tokens and tokens[0].lower() == flag:
            tokens.pop(0)
    if not tokens:
        return
    if tokens[0].lower() in _CMD_IF_OPERAND:
        del tokens[:2]
    elif len(tokens) > 1 and tokens[1].lower() in _CMD_IF_COMPARE:
        del tokens[:3]
    elif len(tokens) > 1 and tokens[1].startswith("=="):
        del tokens[:2]
    elif "==" in tokens[0]:
        tokens.pop(0)


def _literals(tool: str) -> str:
    if tool.lower() in {"powershell", "pwsh"}:
        return r"""'(?:''|[^'])*'|"(?:`.|[^"`])*"|`."""
    if tool.lower() == "cmd":
        return r'"[^"]*"|\^.'
    return r"""'[^']*'|"(?:\\.|[^"\\])*"|\\."""


def _without_redirections(segment: str, tool: str) -> str:
    """Remove unquoted redirections and operands; redirected data is never argv."""
    literals = _literals(tool)
    pattern = re.compile(
        rf"(?P<literal>{literals})"
        r"|(?P<op>(?:(?<!\S)\d+|&|\*)?(?:<<<|<<-?|>>|>|<))(?P<dup>&(?:\d+|-))?"
        rf"(?P<gap>\s*)(?P<arg>{literals}|[^\s'\"<>|&;(){{}}]+)?"
    )

    def replace(match: re.Match[str]) -> str:
        if match["literal"] is not None:
            return match[0]
        if match["dup"]:
            return " " + match["gap"] + (match["arg"] or "")
        return " "

    return pattern.sub(replace, segment)


def _command_name(token: str) -> str:
    name = re.split(r"[\\/]", token)[-1].lower().removesuffix(".exe")
    return name if name in _COMMAND_NAMES else token


def _cmd_tokens(segment: str) -> list[str]:
    """Split CMD arguments: only double quotes group text; ``^`` escapes one character."""
    tokens: list[str] = []
    current: list[str] = []
    started = quoted = False
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == '"':
            quoted = not quoted
            started = True
        elif char == "^" and not quoted and index + 1 < len(segment):
            index += 1
            current.append(segment[index])
            started = True
        elif char.isspace() and not quoted:
            if started:
                tokens.append("".join(current))
                current, started = [], False
        else:
            current.append(char)
            started = True
        index += 1
    if started:
        tokens.append("".join(current))
    return tokens


def _tokens(segment: str, tool: str) -> list[str]:
    # The shared tokenizer reads apostrophes as quotes, which CMD does not.
    return _cmd_tokens(segment) if tool.lower() == "cmd" else git_tokens(segment, tool)


_GENERIC_VALUE_OPTIONS = {"-u", "--unset", "-C", "--chdir", "-a", "--argv0", "--user", "-g", "--group"}


def _takes_value(wrapper: str, option: str) -> bool:
    if option in _VALUE_OPTIONS.get(wrapper, set()):
        return True
    if wrapper == "env" and option in {"-S", "--split-string"}:
        return True
    return (
        wrapper not in _VALUE_OPTIONS and wrapper not in _POSITIONAL_WRAPPERS
        and wrapper != "setsid" and option in _GENERIC_VALUE_OPTIONS
    )


def _split_attached(wrapper: str, option: str, tokens: list[str]) -> str:
    """Return the option name, pushing an attached value back onto ``tokens``."""
    if option.startswith("--") and "=" in option:
        name, _, value = option.partition("=")
        if _takes_value(wrapper, name):
            tokens.insert(0, value)
            return name
    elif (wrapper, option[:2]) in {("env", "-S"), ("env", "-u"), ("flock", "-c")} and len(option) > 2:
        tokens.insert(0, option[2:])
        return option[:2]
    return option


def _executable_tokens(
    segment: str, tool: str, assignments: dict[str, str] | None = None,
) -> list[str]:
    tokens = _tokens(_without_redirections(segment, tool), tool)
    while tokens:
        # CMD's "@" only suppresses echo; it still runs the command.
        head = tokens[0].lstrip("({")
        tokens[0] = _command_name(head.lstrip("@") if tool.lower() == "cmd" else head)
        if tool.lower() == "cmd" and tokens[0].lower() == "if":
            _skip_cmd_if(tokens)
            continue
        if not tokens[0] or tokens[0] in {"then", "else", "do", "if", "elif", "while", "until", "!"}:
            tokens.pop(0)
            continue
        if re.match(r"^[A-Za-z_]\w*=", tokens[0]):
            name, _, value = tokens.pop(0).partition("=")
            if assignments is not None:
                assignments[name] = value
            continue
        wrapper = tokens[0].lower()
        if wrapper not in _PROCESS_WRAPPERS:
            break
        tokens.pop(0)
        script: str | None = None
        while tokens and tokens[0].startswith("-"):
            option = _split_attached(wrapper, tokens.pop(0), tokens)
            if wrapper == "command" and option in {"-v", "-V"}:
                return []
            if wrapper == "flock" and option in {"-c", "--command"} and tokens:
                script = tokens.pop(0)
                continue
            if option == "--":
                break
            if wrapper == "env" and option in {"-S", "--split-string"} and tokens:
                tokens = _tokens(tokens.pop(0), tool) + tokens
                break
            # An unset or cleared selector, inline or inherited, leaves the target unknown.
            if wrapper == "env" and assignments is not None:
                if option in {"-u", "--unset"} and tokens:
                    assignments[tokens[0]] = ""
                elif option in {"-", "-i", "--ignore-environment"}:
                    assignments.clear()
                    assignments.update(GH_REPO="", GH_HOST="")
            if _takes_value(wrapper, option) and tokens:
                tokens.pop(0)
        if wrapper in _POSITIONAL_WRAPPERS and tokens:
            tokens.pop(0)
        if wrapper == "flock":
            # "flock FILE -c COMMAND" runs COMMAND through the shell.
            if tokens and tokens[0].startswith("-"):
                option = _split_attached(wrapper, tokens.pop(0), tokens)
                if option in {"-c", "--command"} and tokens:
                    script = tokens[0]
            if script is not None:
                return ["sh", "-c", script]
    return tokens


def _command_groups(segment: str, tool: str) -> list[str]:
    """Split group boundaries after executable substitutions have been masked."""
    tokens = _executable_tokens(segment, tool)
    if tokens and tokens[0].lower() in {"echo", "printf", "write-output", "write-host"}:
        return [segment]
    pattern = _literals(tool) + r"|[$@]\{[^{}]*\}|\{[\w,.-]+\}|[{}()]"
    groups: list[str] = []
    start = 0
    for match in re.finditer(pattern, segment):
        if match[0] in {"{", "}", "(", ")"}:
            groups.append(segment[start:match.start()])
            start = match.end()
    groups.append(segment[start:])
    return groups


def _literal_invocation(
    segment: str, shell: str, scan_budget: list[int],
    assignments: dict[str, str] | None = None,
) -> list[str]:
    effective, _ = normalize_post_command(
        segment, shell, normalize=lambda value: value, scan_budget=scan_budget,
    )
    return _executable_tokens(effective, shell, assignments) if effective is not None else []


def _find_close_attempts(cmd: str, tool: str = "bash") -> tuple[list[CloseAttempt], bool]:
    """Every ``gh pr close``/API-equivalent invocation found in ``cmd``.

    Each result carries ``number`` and an optional ``repo`` (``None`` means ambient
    ``gh`` repo resolution). The second value is ``incomplete``: other targets may
    be hidden behind substitutions or an unfinished bounded parse.
    """
    # Match needs_observations(): every detected form spells "close".
    if "close" not in cmd.lower():
        return [], False
    if tool.lower() in _CANONICAL_SHELLS:
        return _find_close_attempts_as(cmd, tool)
    # Aliases such as ``shell`` do not name their shell; use the union of the
    # bash, PowerShell and CMD readings so a nested closure is never missed.
    attempts: list[CloseAttempt] = []
    incomplete = False
    parse_error: ValueError | None = None
    for shell in ("bash", "powershell", "cmd"):
        try:
            found, partial = _find_close_attempts_as(cmd, shell)
        except ValueError as error:
            parse_error = parse_error or error
            incomplete = True
            continue
        incomplete |= partial
        attempts.extend(attempt for attempt in found if attempt not in attempts)
    if parse_error is not None and not attempts:
        raise parse_error
    return attempts, incomplete


def _find_close_attempts_as(cmd: str, tool: str) -> tuple[list[CloseAttempt], bool]:
    attempts: list[CloseAttempt] = []
    pending: list[tuple[str, str, dict[str, str]]] = [(cmd, tool, {})]
    scan_budget = [max(1024, len(cmd) * 8)]
    try:
        _scan_close_attempts(pending, attempts, scan_budget, substitutions := [False], set())
    except ValueError:
        if not attempts:
            raise
        return attempts, True
    return attempts, substitutions[0]


def _scan_close_attempts(
    pending: list[tuple[str, str, dict[str, str]]], attempts: list[CloseAttempt],
    scan_budget: list[int], substitutions: list[bool], overrides: set[str],
) -> None:
    while pending:
        command, shell, inherited = pending.pop()
        # A GH_REPO/GH_HOST set elsewhere in the command can redirect later calls.
        overrides |= (local := _env_overrides(command, shell))
        # A selector inherited from an outer wrapper is unknown once the script changes it.
        changed = {f"GH_{key}" for key in local}
        inherited = {name: ("" if name.upper() in changed else value) for name, value in inherited.items()}
        # Descriptor duplications contain "&"; mask them before command splitting.
        command = re.sub(rf"({_literals(shell)})|(?:(?<!\S)\d+)?[<>]&(?:\d+|-)", lambda match: match[1] if match[1] is not None else " ", command)
        for segment in shell_segments(command, shell):
            # A substituted --input body is masked below; keep its closing-state evidence.
            body_hint = bool(_CLOSED_BODY.search(segment))
            spans: list[tuple[int, int]] = []
            children = shell_command_substitutions(segment, shell, scan_budget=scan_budget, spans=spans)
            substitutions[0] |= bool(children)
            pending.extend((child, shell, dict(inherited)) for child in children)
            for start, end in reversed(spans):
                segment = segment[:start] + "__substitution__" + segment[end:]
            for group in _command_groups(segment, shell):
                assignments = dict(inherited)
                tokens = _literal_invocation(group, shell, scan_budget, assignments)
                if tokens and tokens[0].lower() in {"bash", "sh", "powershell", "pwsh", "cmd", "eval", "invoke-expression", "iex", "trap", "find"}:
                    executable = tokens[0].lower()
                    if executable in {"eval", "invoke-expression", "iex"}:
                        pending.append((" ".join(tokens[1:]), shell, dict(assignments)))
                    elif executable == "trap":
                        # A trap action runs later as shell source.
                        action = tokens[2:] if tokens[1:2] == ["--"] else tokens[1:]
                        if action and not action[0].startswith("-"):
                            pending.append((action[0], shell, dict(assignments)))
                    elif executable == "find":
                        # -exec/-ok actions run their argv directly; rescan each as POSIX source.
                        for start, token in enumerate(tokens):
                            if token in {"-exec", "-execdir", "-ok", "-okdir"}:
                                end = next((i for i in range(start + 1, len(tokens)) if tokens[i] in {";", "\\;", "+"}), len(tokens))
                                pending.append((_requote(tokens[start + 1:end], "bash") or "", "bash", dict(assignments)))
                    else:
                        for index, token in enumerate(tokens[1:], 1):
                            option = token.lower()
                            if index + 1 >= len(tokens):
                                break
                            if executable in {"bash", "sh"} and (option == "--command" or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", token)):
                                pending.append((tokens[index + 1], executable, dict(assignments)))
                                break
                            elif (executable == "cmd" and option in {"/c", "/k"}) or (
                                executable in {"powershell", "pwsh"} and option in {"-c", "-command", "--command"}
                            ):
                                # A single decoded argument is the script itself; rescan it as source.
                                rest = tokens[index + 1:]
                                nested = rest[0] if len(rest) == 1 else _requote(rest, executable)
                                if nested is None:
                                    substitutions[0] = True
                                else:
                                    pending.append((nested, executable, dict(assignments)))
                                break
                env_repo, env_host = _env_selection(assignments, overrides, shell)
                close = _pr_close_attempt(tokens, env_repo, env_host)
                if close:
                    attempts.append(close)
                api = _api_close_attempt(tokens, env_repo, env_host, body_hint)
                if api:
                    attempts.append(api)


def _requote(tokens: list[str], shell: str) -> str | None:
    """Rebuild decoded arguments for ``shell``; ``None`` when ``cmd`` cannot quote one."""
    parts = []
    for token in tokens:
        if token and re.fullmatch(r"[\w./:@%+=,-]+", token):
            parts.append(token)
        elif shell == "cmd":
            if '"' in token:
                return None
            parts.append(f'"{token}"')
        elif shell in {"bash", "sh"}:
            import shlex
            parts.append(shlex.quote(token))
        else:
            parts.append("'" + token.replace("'", "''") + "'")
    return " ".join(parts)


def _windows_shell(shell: str) -> bool:
    return shell.lower() in {"cmd", "powershell", "pwsh"}


def _env_overrides(command: str, shell: str) -> set[str]:
    """``GH_REPO``/``GH_HOST`` names set outside quoted data in ``command``."""
    # Only Windows shells fold variable-name case.
    flags = re.IGNORECASE if _windows_shell(shell) else 0
    # Quoted names count only in forms that set a variable.
    # Literals are consumed first, so setter-shaped text inside quoted data is ignored.
    setters = re.compile(
        rf"(?P<literal>{_literals(shell)})"
        r"""|\bset\s+"GH_(?P<cmd>REPO|HOST)\s*="""
        r"""|SetEnvironmentVariable\(\s*['"]GH_(?P<net>REPO|HOST)""",
        re.IGNORECASE,
    )
    raw = {
        (match["cmd"] or match["net"]).upper()
        for match in setters.finditer(command)
        if match["literal"] is None
    }
    masked = re.sub(_literals(shell), " ", command)
    if shell.lower() != "cmd":
        masked = re.sub(r"(?:^|(?<=\s))#[^\n]*", " ", masked)
    # Assignments in command position, setter builtins and PowerShell env: drive paths.
    unquoted = re.findall(
        r"(?:^|[;&|\n({])\s*(?:[A-Za-z_]\w*=\S*\s+)*GH_(REPO|HOST)\s*\+?="
        r"|\b(?:export|unset|declare|typeset|local|readonly|read|set|setx)\b[^;&|\n]*?(?<![\w$])GH_(REPO|HOST)\b"
        r"|\benv:\\?GH_(REPO|HOST)\b",
        masked, flags,
    )
    return raw | {name.upper() for match in unquoted for name in match if name}


def _env_selection(
    assignments: dict[str, str], overrides: set[str], shell: str = "bash",
) -> tuple[str | None, str | None]:
    """The repository and host that inline or earlier variables select."""
    fold = _windows_shell(shell)
    names = {(name.upper() if fold else name): value for name, value in assignments.items()}
    repo = None
    if "GH_REPO" in names:
        repo = _normalize_repo(names["GH_REPO"])
    elif "REPO" in overrides:
        repo = UNRESOLVED_REPO
    host = None
    if "GH_HOST" in names:
        value = names["GH_HOST"].strip().lower()
        host = value if re.fullmatch(r"[\w.-]+(?::\d+)?", value) else UNRESOLVED_REPO
    elif "HOST" in overrides:
        host = UNRESOLVED_REPO
    return repo, host


def _qualify(repo: str | None, host: str | None) -> str | None:
    """Apply a host selection to a hostless ``OWNER/REPO`` target."""
    if repo is None:
        return UNRESOLVED_REPO if host is not None else None
    if repo == UNRESOLVED_REPO or repo.count("/") == 2 or host is None:
        return repo
    return UNRESOLVED_REPO if host == UNRESOLVED_REPO else f"{host}/{repo}"


_PR_URL = re.compile(r"(?:https?://)?(?P<repo>[\w.-]+/[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)/?")


def _pr_close_attempt(
    tokens: list[str], env_repo: str | None, env_host: str | None = None,
) -> CloseAttempt | None:
    """``gh pr close`` with its target number or URL wherever it appears."""
    if [token.lower() for token in tokens[:3]] != ["gh", "pr", "close"]:
        return None
    args = tokens[3:]
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            index += 1
            break
        if token in {"-c", "--comment", "-R", "--repo"}:
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            break
    target = args[index] if index < len(args) else ""
    repo = _qualify(_command_repo(args, env_repo), env_host)
    if target.isdigit():
        return {"number": int(target), "repo": repo}
    url = _PR_URL.fullmatch(target)
    if url:
        return {"number": int(url["number"]), "repo": _normalize_repo(url["repo"])}
    return None


_API_VALUE_OPTIONS = {
    "-X", "--method", "-H", "--header", "--hostname", "-f", "-F", "--field",
    "--raw-field", "--input", "-q", "--jq", "-t", "--template", "--cache", "-p", "--preview",
}


_CLOSED_BODY = re.compile(r'\\?"state\\?"\s*:\s*\\?"closed\\?"', re.IGNORECASE)


def _api_close_attempt(
    tokens: list[str], env_repo: str | None = None, env_host: str | None = None,
    body_hint: bool = False,
) -> CloseAttempt | None:
    """``gh api`` PATCHing a pull request closed, with options in any order."""
    if [token.lower() for token in tokens[:2]] != ["gh", "api"]:
        return None
    args = tokens[2:]
    hostname = None
    endpoint = None
    index = 0
    while index < len(args):
        token = args[index]
        if token in _API_VALUE_OPTIONS:
            if token == "--hostname" and index + 1 < len(args):
                hostname = args[index + 1]
            index += 2
            continue
        if token.startswith("--hostname="):
            hostname = token.partition("=")[2]
        elif not token.startswith("-") and endpoint is None:
            endpoint = index
        index += 1
    if endpoint is None:
        return None
    ambient = "__ambient__/__ambient__"
    path = re.split(r"[?#]", args[endpoint], maxsplit=1)[0]
    api = _GH_API_PULL.fullmatch("gh api " + path.replace("{owner}/{repo}", ambient))
    if not api:
        return None
    options = args[:endpoint] + args[endpoint + 1:]
    piped = body_hint and any(token == "--input" or token.startswith("--input=") for token in options)
    if not piped and not _api_closes(options):
        return None
    repo: str | None = api["repo"]
    if repo == ambient:
        repo = UNRESOLVED_REPO if hostname else _qualify(env_repo, env_host)
    elif hostname:
        repo = _normalize_repo(f"{hostname}/{repo}")
    else:
        repo = _qualify(repo, env_host)
    return {"number": int(api["number"]), "repo": repo}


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
    import subprocess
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
    cwd: str, deadline: float | None, host: str | None = None, *, budget: Any = None,
) -> str | None:
    args = ["api", "user", "--jq", ".login"]
    if host:
        args += ["--hostname", host]
    out = _run_gh(args, cwd, deadline, budget=budget)
    return out.strip() if out else None


def _url_host(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    from urllib.parse import urlparse
    host = urlparse(url).hostname
    return host.lower() if host else None


def _attempt_host(repo: str | None, pr: Mapping[str, str]) -> str | None:
    if repo and repo.count("/") == 2:
        return repo.split("/", 1)[0].lower()
    return pr.get("host") or None


def _default_pr_lookup(
    repo: str | None, number: int, cwd: str, deadline: float | None, *, budget: Any = None,
) -> dict[str, str] | None:
    args = ["pr", "view", str(number), "--json", "author,state,url"]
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
    result = {"login": login, "state": state}
    host = _url_host(data.get("url"))
    if host:
        result["host"] = host
    return result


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
    attempts = list({
        (attempt["repo"], attempt["number"], cwd): (attempt, cwd)
        for (found, _), cwd in classified for attempt in found
    }.values())
    if not attempts:
        if parse_error is not None:
            raise parse_error
        return None

    lookup: Callable[[str | None, int, str, float | None], dict[str, str] | None] = (
        pr_lookup
        if pr_lookup is not None
        else lambda repo, number, cwd_, dl: _default_pr_lookup(repo, number, cwd_, dl, budget=budget)
    )

    def _default_whoami(cwd_: str, dl: float | None, host: str | None = None) -> str | None:
        return _default_current_login(cwd_, dl, host, budget=budget)

    whoami: Callable[..., str | None] = current_login if current_login is not None else _default_whoami

    reasons: list[str] = []
    incomplete = any(substitutions for (_, substitutions), _ in classified)
    logins: dict[tuple[str, str], str | None] = {}
    failure: Exception | None = None
    for attempt, cwd in attempts:
        if deadline is not None and time.monotonic() >= deadline:
            incomplete = True
            break
        if attempt["repo"] == UNRESOLVED_REPO:
            reason = (
                f"Confirm that the current operator directly authorized closing PR "
                f"#{attempt['number']} in a repository this guard could not resolve. "
                "If the pull request belongs to another author and that direction is "
                "absent, leave it open and coordinate with its author."
            )
            if mode == "deny":
                return _hit_to_output(reason, mode)
            reasons.append(reason)
            continue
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
            host = _attempt_host(attempt["repo"], pr)
            key = (host or "", cwd)
            if key not in logins:
                # An unknown host keeps the two-argument form; every resolved
                # host, including github.com, needs that host's own account so
                # an inherited GH_HOST cannot select a different identity.
                logins[key] = (
                    whoami(cwd, deadline, host) if host else whoami(cwd, deadline)
                )
            me = logins[key]
        except Exception as error:
            if owned_cleanup_failure(error):
                pending = _confirmation(reasons, mode, incomplete=True)
                if pending:
                    setattr(error, "pretool_decision", pending)
                raise
            # An ordinary failure leaves this target unknown; keep checking the rest.
            failure = failure or error
            incomplete = True
            continue
        if not me:
            incomplete = True
            continue
        if me.lower() == author.lower():
            continue
        reason = _operator_confirmation_reason(attempt["number"], attempt["repo"], author)
        if mode == "deny":
            return _hit_to_output(reason, mode)
        reasons.append(reason)
    decision = _confirmation(reasons, mode, incomplete)
    if failure is not None:
        if decision:
            setattr(failure, "pretool_decision", decision)
        raise failure
    return decision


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
