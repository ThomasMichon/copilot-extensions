"""Hosted Copilot session and stateless stdio MCP server classification.

A hosted Copilot session's launch chain (multiplexer server, pane/launch
shells, session-host archive, ``agent_worktrees.normalized_backend`` wrapper,
Copilot CLI, and stateless ``agent-mcp bridge``/``forward`` stdio servers)
follows the footprint migration rather than draining.

``agent-mcp bridge``/``forward`` is exempted only when its resolved bridge
configuration and machine-local overrides are verified stateless with respect
to migrated roots (no file-backed ``storage`` decorator writing under a
migrated root, and no custom ``catalog_cache.path`` outside excluded
``catalog-cache/``). Unresolvable, relative, unreadable, or stateful configs
fail closed so the drain waits for them.

``agent-mcp serve`` is a shared resident daemon with no stop/start CLI verbs
(only same-root ``cutover``), and ``agent-index mcp`` keeps endpoint discovery
bound to its inherited home rather than following the selector, so neither is
classified as a hosted session.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .footprint_migration_processes import (
    ProcessInfo,
    _Launch,
    _launch,
    _stem,
    _unwrap_shell_script,
    _unwrap_uv_run,
)
from .footprint_migration_state import suite_root

LAUNCHER_SUFFIXES = ("", ".ps1", ".cmd", ".bat", ".sh", ".exe")
_SHELL_LAUNCHER_SUFFIXES = ("", ".ps1", ".sh")
_CMD_LAUNCHER_SUFFIXES = ("", ".cmd", ".bat", ".exe")

# Programs that end only with their hosted Copilot session, by file name. A
# self-updated Copilot CLI keeps running from its renamed image.
_HOSTED_PROGRAM = re.compile(
    r"psmux(?:\.exe)?|session-host-[0-9a-f]+\.pyz|(?:pane-launch|launch-command)\.(?:ps1|sh)"
    r"|copilot(?:\.exe)?(?:\.old-\d+-\d+)?",
    re.IGNORECASE,
)
_PWSH_INLINE = frozenset({
    "-command", "-c", "-encodedcommand", "-ec", "-e", "-commandwithargs", "-cwa",
})
_PWSH_VALUED = frozenset({
    "-executionpolicy", "-ep", "-ex", "-workingdirectory", "-wd", "-windowstyle", "-w",
    "-configurationname", "-inputformat", "-outputformat", "-settingsfile", "-custompipename",
    "-psconsolefile", "-version",
})
_SCRIPT_INLINE = {
    "sh": {"-c"}, "bash": {"-c"}, "dash": {"-c"}, "zsh": {"-c"},
    "node": {"-e", "--eval", "-p", "--print"},
}
_SCRIPT_VALUED = {
    "bash": {"-o", "-O", "--rcfile", "--init-file"}, "sh": {"-o"},
    "zsh": {"-o"}, "node": {"-r", "--require", "--import", "--loader"},
}
HOSTED_ADVICE = (
    "a hosted Copilot session and its launch chain follow the move: the selected "
    "footprint's entry points serve its next hook or command, so it keeps running"
)

_HOSTED_MODULES = frozenset({"agent_worktrees.normalized_backend"})
_MCP_MODULES = frozenset({"agent_mcp", "agent_mcp.__main__"})
_MCP_MAIN_SUFFIX = "/agent_mcp/__main__.py"
_MCP_LAUNCHER = "agent-mcp"
_MCP_HOSTED_VERBS = frozenset({"bridge", "forward"})
_MCP_GLOBAL_VALUED = frozenset({"--log-level"})
_MCP_BRIDGE_VALUED = frozenset({"--config", "--session-owner-pid", "--session-owner-birth"})
_MCP_FORWARD_VALUED = _MCP_BRIDGE_VALUED | frozenset({"--socket"})
_CONFIG_EXTS = (".yaml", ".yml", ".json")

_CMD_FLAGS = frozenset({
    "/d", "/s", "/q", "/a", "/u",
    "/e:on", "/e:off", "/f:on", "/f:off", "/v:on", "/v:off",
})
_CMD_UNSAFE = re.compile(r"[&|<>()%!^;\r\n]")
_CMD_HEAD = re.compile(r'\s*(?:"[^"]*"|\S+)')
_CMD_FLAG_TOKEN = re.compile(r"\s*(\S+)")


def _shell_script(launch: _Launch) -> str | None:
    """The script file a PowerShell, POSIX shell or Node launch runs; none for inline code."""
    host = _stem(launch.argv0)
    args = iter(launch.args)
    if host in ("pwsh", "powershell"):
        for token in args:
            option = token.casefold()
            if option in ("-file", "-f"):
                return next(args, None)
            if option in _PWSH_INLINE:
                return None
            if option in _PWSH_VALUED:
                next(args, None)
            elif not option.startswith("-"):
                return token
        return None
    if host not in _SCRIPT_INLINE:
        return None
    for token in args:
        if token in _SCRIPT_INLINE[host]:
            return None
        if token == "--":
            return next(args, None)
        if token in _SCRIPT_VALUED.get(host, ()):
            next(args, None)
        elif not token.startswith("-"):
            return token
    return None


def _hosted_program(path: str) -> bool:
    text = path.replace("\\", "/")
    name = text.rsplit("/", 1)[-1]
    return _HOSTED_PROGRAM.fullmatch(name) is not None or "/@github/copilot/" in text.casefold()


def _hosted_module(launch: _Launch) -> bool:
    """Whether ``launch`` directly executes a stateless hosted-session wrapper module."""
    if launch.module is not None:
        return launch.module in _HOSTED_MODULES
    if launch.script is not None:
        normalized = launch.script.replace("\\", "/").casefold()
        return normalized.endswith("/agent_worktrees/normalized_backend.py")
    return False


def _leading_verb_and_rest(
    args: Sequence[str], valued_options: frozenset[str],
) -> tuple[str, tuple[str, ...]] | None:
    """Return ``(verb, trailing_args)`` after known pre-verb options, or ``None``."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return None
        name, has_eq, _ = token.partition("=")
        if has_eq:
            if name not in valued_options:
                return None
            index += 1
            continue
        if token in valued_options:
            if index + 1 >= len(args):
                return None
            index += 2
            continue
        if token.startswith("-"):
            return None
        return token, tuple(args[index + 1 :])
    return None


def _strip_cmd_outer_quotes(payload: str) -> str | None:
    """Strip one ``cmd.exe /c`` outer quote pair while preserving inner quoted tokens."""
    if len(payload) < 2 or payload[0] != '"' or payload[-1] != '"':
        return payload
    inner = payload[1:-1]
    if '\\"' in inner:
        if '"' in inner.replace('\\"', ""):
            return None
        return inner.replace('\\"', '"')
    if '"' not in inner:
        return inner
    if inner.startswith('"') and inner.count('"') % 2 == 0:
        return inner
    return payload


def _tokenize_quoted(text: str) -> list[str] | None:
    """Split a single command string on whitespace, honoring ``"..."``; ``None`` if unbalanced."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    started = False
    for char in text:
        if char == '"':
            in_quotes = not in_quotes
            started = True
        elif char.isspace() and not in_quotes:
            if started:
                tokens.append("".join(current))
                current = []
                started = False
        else:
            current.append(char)
            started = True
    if in_quotes:
        return None
    if started:
        tokens.append("".join(current))
    return tokens


def _split_cmd_payload(payload: str) -> list[str] | None:
    stripped = payload.strip()
    if not stripped or _CMD_UNSAFE.search(stripped) is not None:
        return None
    unwrapped = _strip_cmd_outer_quotes(stripped)
    if unwrapped is None:
        return None
    tokens = _tokenize_quoted(unwrapped)
    return tokens if tokens else None


def _unwrap_cmd_launcher(
    process: ProcessInfo, launch: _Launch,
) -> tuple[str | None, tuple[str, ...]]:
    """Unwrap a single-command ``cmd.exe /c <launcher> ...`` invocation, rejecting compounds."""
    if _stem(launch.argv0) != "cmd" or launch.module is not None or launch.script is not None:
        return None, ()
    if process.argv:
        args = process.argv[1:]
        index = 0
        while index < len(args):
            lowered = args[index].casefold()
            if lowered == "/c":
                rest = args[index + 1 :]
                if not rest or any(_CMD_UNSAFE.search(token) is not None for token in rest):
                    return None, ()
                if len(rest) == 1:
                    tokens = _split_cmd_payload(rest[0])
                    if not tokens:
                        return None, ()
                    return tokens[0], tuple(tokens[1:])
                return rest[0], tuple(rest[1:])
            if lowered in _CMD_FLAGS:
                index += 1
                continue
            return None, ()
        return None, ()
    cmdline = process.cmdline or ""
    head = _CMD_HEAD.match(cmdline)
    if head is None:
        return None, ()
    position = head.end()
    while position < len(cmdline):
        match = _CMD_FLAG_TOKEN.match(cmdline, position)
        if match is None:
            return None, ()
        flag = match.group(1).casefold()
        position = match.end()
        if flag == "/c":
            tokens = _split_cmd_payload(cmdline[position:])
            if not tokens:
                return None, ()
            return tokens[0], tuple(tokens[1:])
        if flag in _CMD_FLAGS:
            continue
        return None, ()
    return None, ()


def _mcp_bridge_verb_and_args(
    process: ProcessInfo, launch: _Launch,
) -> tuple[str, tuple[str, ...]] | None:
    """If ``launch`` invokes ``agent-mcp bridge``/``forward``, return ``(verb, verb_args)``."""
    candidate_args: Sequence[str] | None = None
    if launch.module is not None:
        if launch.module in _MCP_MODULES:
            candidate_args = launch.args
    elif launch.script is not None:
        normalized = launch.script.replace("\\", "/").casefold()
        name = normalized.rsplit("/", 1)[-1]
        if (
            name in (_MCP_LAUNCHER, f"{_MCP_LAUNCHER}-script.py")
            or normalized.endswith(_MCP_MAIN_SUFFIX)
        ):
            candidate_args = launch.args
    else:
        argv0_name = launch.argv0.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if any(argv0_name == _MCP_LAUNCHER + ext for ext in LAUNCHER_SUFFIXES):
            candidate_args = launch.args
        else:
            script, trailing = _unwrap_shell_script(launch)
            if script is not None:
                script_name = script.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                if any(script_name == _MCP_LAUNCHER + ext for ext in _SHELL_LAUNCHER_SUFFIXES):
                    candidate_args = trailing
            else:
                cmd_target, cmd_trailing = _unwrap_cmd_launcher(process, launch)
                if cmd_target is not None:
                    target_name = cmd_target.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                    if any(target_name == _MCP_LAUNCHER + ext for ext in _CMD_LAUNCHER_SUFFIXES):
                        candidate_args = cmd_trailing
    if candidate_args is None:
        return None
    parsed = _leading_verb_and_rest(candidate_args, _MCP_GLOBAL_VALUED)
    if parsed is None or parsed[0] not in _MCP_HOSTED_VERBS:
        return None
    return parsed


def _extract_mcp_target(verb: str, args: Sequence[str]) -> str | None:
    """Parse ``bridge``/``forward`` options and return the bridge config target, or ``None``."""
    valued = _MCP_FORWARD_VALUED if verb == "forward" else _MCP_BRIDGE_VALUED
    config_value: str | None = None
    positional: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            rest = args[index + 1 :]
            if len(rest) > 1 or (len(rest) == 1 and positional is not None):
                return None
            if len(rest) == 1:
                positional = rest[0]
            break
        name, has_eq, eq_val = token.partition("=")
        if has_eq:
            if name not in valued:
                return None
            if name == "--config":
                config_value = eq_val
            index += 1
            continue
        if token in valued:
            if index + 1 >= len(args):
                return None
            if token == "--config":
                config_value = args[index + 1]
            index += 2
            continue
        if token.startswith("-"):
            return None
        if positional is not None:
            return None
        positional = token
        index += 1
    target = config_value if config_value else positional
    return target if target else None


def _expand_path(raw: str, home: Path) -> Path:
    if raw == "~":
        return home
    if raw.startswith(("~/", "~\\")):
        return home / raw[2:]
    return Path(raw)


def _norm_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _path_under_any(path: Path, roots: Sequence[Path]) -> bool:
    target = _norm_path(path)
    for root in roots:
        base = _norm_path(root).rstrip("\\/")
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def _read_mapping(path: Path) -> dict[str, Any] | None:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _overlay_id(data: Mapping[str, Any], path: Path) -> str:
    explicit = data.get("id")
    if explicit:
        return str(explicit)
    stem = path.stem
    return stem[: -len(".mcp")] if stem.endswith(".mcp") else stem


def _decorators_are_stateless(
    raw: Any, home: Path, migrated_roots: Sequence[Path],
) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, list):
        return False
    for entry in raw:
        if not isinstance(entry, dict):
            return False
        if str(entry.get("type", "")).strip().lower() != "storage":
            continue
        backend = str(entry.get("backend", "file")).strip().lower()
        if backend == "http":
            continue
        raw_dir = entry.get("dir")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            return False
        expanded = _expand_path(raw_dir.strip(), home)
        if not expanded.is_absolute() or _path_under_any(expanded, migrated_roots):
            return False
    return True


def _catalog_cache_is_stateless(
    server: Any, source_path: Path, home: Path, migrated_roots: Sequence[Path],
) -> bool:
    if not isinstance(server, dict):
        return True
    cache = server.get("catalog_cache")
    if not isinstance(cache, dict):
        return True
    raw_path = cache.get("path")
    if raw_path is None or raw_path == "":
        return True
    if not isinstance(raw_path, str):
        return False
    expanded = _expand_path(raw_path.strip(), home)
    if not expanded.is_absolute():
        expanded = source_path.parent / expanded
    collapsed = Path(os.path.abspath(str(expanded)))
    if not _path_under_any(collapsed, migrated_roots):
        return True
    return "catalog-cache" in {part.casefold() for part in collapsed.parts}


def _mapping_is_stateless(
    data: Mapping[str, Any], source_path: Path, home: Path, migrated_roots: Sequence[Path],
) -> bool:
    if not _decorators_are_stateless(data.get("decorators"), home, migrated_roots):
        return False
    if not _catalog_cache_is_stateless(data.get("server"), source_path, home, migrated_roots):
        return False
    routing = data.get("routing")
    if isinstance(routing, dict) and isinstance(routing.get("targets"), dict):
        for target_cfg in routing["targets"].values():
            if not isinstance(target_cfg, dict):
                return False
            if not _decorators_are_stateless(target_cfg.get("decorators"), home, migrated_roots):
                return False
            if not _catalog_cache_is_stateless(
                target_cfg.get("server"), source_path, home, migrated_roots,
            ):
                return False
    return True


def _resolve_mcp_config_candidates(target: str, home: Path) -> list[Path]:
    """Resolve ``target`` to existing config file(s); empty list fails closed."""
    if bool(Path(target).suffix) or os.sep in target or "/" in target:
        candidate = _expand_path(target, home)
        if not candidate.is_absolute() or not candidate.is_file():
            return []
        return [candidate]
    # Bare bridge name: reject path-traversal tokens and check both footprints' bridges dirs.
    if Path(target).name != target or target in (".", ".."):
        return []
    user_dirs = (
        home / ".agent-mcp" / "bridges",
        suite_root(home) / "apps" / "agent-mcp" / "bridges",
    )
    user_hits = [
        bridge_dir / f"{target}{ext}"
        for bridge_dir in user_dirs
        for ext in _CONFIG_EXTS
        if (bridge_dir / f"{target}{ext}").is_file()
    ]
    if user_hits:
        return user_hits
    installed = home / ".copilot" / "installed-plugins"
    if not installed.is_dir():
        return []
    plugin_hits: list[Path] = []
    for sub in ("agents", "mcp"):
        for ext in _CONFIG_EXTS:
            plugin_hits.extend(sorted(installed.glob(f"*/*/{sub}/{target}{ext}")))
            plugin_hits.extend(sorted(installed.glob(f"*/*/{sub}/{target}.mcp{ext}")))
    return [path for path in plugin_hits if path.is_file()]


def _is_stateless_mcp_bridge(verb: str, verb_args: Sequence[str], home: Path) -> bool:
    """True only when the bridge config (and any machine overlay) is proven stateless."""
    target = _extract_mcp_target(verb, verb_args)
    if target is None:
        return False
    candidates = _resolve_mcp_config_candidates(target, home)
    if not candidates:
        return False
    migrated_roots = (home / ".agent-mcp", suite_root(home))
    override_dirs = (
        home / ".agent-mcp" / "overrides",
        suite_root(home) / "apps" / "agent-mcp" / "overrides",
    )
    for path in candidates:
        data = _read_mapping(path)
        if data is None or not _mapping_is_stateless(data, path, home, migrated_roots):
            return False
        oid = _overlay_id(data, path)
        if not oid:
            continue
        for override_dir in override_dirs:
            for ext in _CONFIG_EXTS:
                opath = override_dir / f"{oid}{ext}"
                if not opath.exists():
                    continue
                overlay = _read_mapping(opath)
                if overlay is None or not _mapping_is_stateless(
                    overlay, opath, home, migrated_roots,
                ):
                    return False
    return True


def hosted_session(process: ProcessInfo, *, home: Path | None = None) -> bool:
    """Whether ``process`` belongs to a hosted Copilot session's launch chain.

    The multiplexer server, the pane and launch-command shells, the session-host
    archive, the ``agent_worktrees.normalized_backend`` session wrapper,
    stateless ``agent-mcp bridge``/``forward`` stdio MCP servers (including
    their ``pwsh``/``sh``/``cmd.exe`` launcher parents), and the Copilot CLI
    end only with the session. Only the program the process runs counts (its
    image, invoked path, script or module; the Copilot CLI by the name its
    command line invokes, since a self-updated CLI runs from a renamed image),
    never its arguments: ``agent-worktrees run -- psmux ...`` or
    ``agent-worktrees run -- ... normalized_backend`` is a state writer. The
    session's hooks and commands resolve the selected footprint per call, so
    the migration follows them rather than waiting for them.
    """
    launch = _launch(process)
    if launch is not None and not launch.inline:
        unwrapped = _unwrap_uv_run(launch)
        if unwrapped is not None:
            launch = unwrapped
        if not launch.inline:
            if _hosted_module(launch):
                return True
            mcp = _mcp_bridge_verb_and_args(process, launch)
            if mcp is not None:
                return _is_stateless_mcp_bridge(mcp[0], mcp[1], home or Path.home())
    programs = [process.exe]
    if launch is not None and not launch.inline:
        if launch.script is not None and launch.module is None:
            programs.append(launch.script)
        elif launch.script is None and launch.module is None:
            programs += [launch.argv0, _shell_script(launch)]
    return any(_hosted_program(program) for program in programs if program)
