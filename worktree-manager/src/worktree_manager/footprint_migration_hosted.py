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
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .footprint_migration_process_env import (
    read_process_context as read_process_context,
    read_process_env as read_process_env,
)
from .footprint_migration_processes import (
    ProcessInfo,
    _Launch,
    _launch,
    _stem,
    _unwrap_shell_script,
    _unwrap_uv_run,
)
from .footprint_migration_state import build_map, suite_root

ContextReader = Callable[[ProcessInfo], tuple[Mapping[str, str], int] | None]
EnvReader = Callable[[ProcessInfo], Mapping[str, str] | None]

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


def _command_errors_mcp_args(launch: _Launch) -> Sequence[str] | None:
    """Extract forwarded ``agent-mcp`` args from a ``command-errors.pyz`` runtime-gate launch."""
    if launch.script is None or launch.module is not None:
        return None
    normalized = launch.script.replace("\\", "/").casefold()
    name = normalized.rsplit("/", 1)[-1]
    rest: Sequence[str]
    if name == "command-errors.pyz":
        rest = launch.args
    elif normalized.endswith("/.runtime-bootstrap/runtime_launcher.py") and launch.args:
        archive = launch.args[0].replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if archive != "command-errors.pyz":
            return None
        rest = launch.args[1:]
    else:
        return None
    if (
        len(rest) >= 5
        and rest[0] == "run"
        and rest[1] == _MCP_LAUNCHER
        and rest[2] == "agent-mcp-runtime"
        and rest[3] in _MCP_MODULES
        and rest[4] == "--"
    ):
        return rest[5:]
    return None


def _mcp_bridge_verb_and_args(
    process: ProcessInfo, launch: _Launch,
) -> tuple[str, tuple[str, ...], bool] | None:
    """If ``launch`` invokes ``agent-mcp bridge``/``forward``, return ``(verb, args, is_wrapper)``."""
    candidate_args: Sequence[str] | None = None
    is_wrapper = False
    if launch.module is not None:
        if launch.module in _MCP_MODULES:
            candidate_args = launch.args
    elif launch.script is not None:
        gate_args = _command_errors_mcp_args(launch)
        if gate_args is not None:
            candidate_args = gate_args
        else:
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
            is_wrapper = argv0_name.endswith((".ps1", ".cmd", ".bat", ".sh"))
        else:
            script, trailing = _unwrap_shell_script(launch)
            if script is not None:
                script_name = script.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                if any(script_name == _MCP_LAUNCHER + ext for ext in _SHELL_LAUNCHER_SUFFIXES):
                    candidate_args = trailing
                    is_wrapper = True
            else:
                cmd_target, cmd_trailing = _unwrap_cmd_launcher(process, launch)
                if cmd_target is not None:
                    target_name = cmd_target.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                    if any(target_name == _MCP_LAUNCHER + ext for ext in _CMD_LAUNCHER_SUFFIXES):
                        candidate_args = cmd_trailing
                        is_wrapper = True
    if candidate_args is None:
        return None
    parsed = _leading_verb_and_rest(candidate_args, _MCP_GLOBAL_VALUED)
    if parsed is None or parsed[0] not in _MCP_HOSTED_VERBS:
        return None
    return parsed[0], parsed[1], is_wrapper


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


def _resolve_real_path(path: Path) -> Path | None:
    """Resolve symlinks and Windows junctions safely; ``None`` on loop or OS error."""
    try:
        resolved = path.resolve(strict=False)
        real = Path(os.path.realpath(str(resolved)))
    except (OSError, RuntimeError, ValueError):
        return None
    return real


def _contains(target: Path, root: Path) -> bool:
    norm_target = _norm_path(target)
    norm_root = _norm_path(root).rstrip("\\/")
    return norm_target == norm_root or norm_target.startswith(norm_root + os.sep)


def _path_outside_migrated_roots(path: Path, roots: Sequence[Path]) -> bool:
    """True only when neither ``path`` nor its symlink/junction target is under any root."""
    real_target = _resolve_real_path(path)
    if real_target is None:
        return False
    for root in roots:
        if _contains(path, root) or _contains(real_target, root):
            return False
        real_root = _resolve_real_path(root)
        if real_root is None:
            return False
        if _contains(path, real_root) or _contains(real_target, real_root):
            return False
    return True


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


def _select_repository_bridge(path: Path) -> Path:
    """Match ``agent_mcp.repository_bridges.select_repository_bridge`` canonical precedence."""
    if path.suffix.casefold() not in _CONFIG_EXTS or path.parent.name != "agents":
        return path
    if path.parent.parent.name == ".github":
        canonical = (
            path.parent.parent.parent / ".copilot-extensions" / "agent-mcp" / "agents" / path.name
        )
        if os.path.lexists(canonical):
            return canonical
    return path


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
        if not expanded.is_absolute() or not _path_outside_migrated_roots(expanded, migrated_roots):
            return False
    return True


def _catalog_cache_is_stateless(
    server: Any,
    source_path: Path,
    profile_home: Path,
    mcp_homes: Sequence[Path],
    migrated_roots: Sequence[Path],
) -> bool:
    if not isinstance(server, dict):
        return True
    cache = server.get("catalog_cache")
    if cache is None or cache is False:
        return True
    if cache is True:
        enabled, raw_path = True, None
    elif isinstance(cache, dict):
        enabled = bool(cache.get("enabled", False))
        raw_path = cache.get("path")
    else:
        return False
    if raw_path is None or raw_path == "":
        if not enabled:
            return True
        # Validate default <AGENT_MCP_HOME>/catalog-cache against symlink/junction redirection.
        for mcp_home in mcp_homes:
            default_dir = mcp_home / "catalog-cache"
            real = _resolve_real_path(default_dir)
            if real is None:
                return False
            if _path_outside_migrated_roots(default_dir, migrated_roots):
                continue
            if "catalog-cache" not in {part.casefold() for part in real.parts}:
                return False
        return True
    if not isinstance(raw_path, str):
        return False
    expanded = _expand_path(raw_path.strip(), profile_home)
    if not expanded.is_absolute():
        expanded = source_path.parent / expanded
    real = _resolve_real_path(expanded)
    if real is None:
        return False
    if _path_outside_migrated_roots(expanded, migrated_roots):
        return True
    return (
        "catalog-cache" in {part.casefold() for part in Path(os.path.abspath(str(expanded))).parts}
        and "catalog-cache" in {part.casefold() for part in real.parts}
    )


def _mapping_is_stateless(
    data: Mapping[str, Any],
    source_path: Path,
    profile_home: Path,
    mcp_homes: Sequence[Path],
    migrated_roots: Sequence[Path],
) -> bool:
    if not _decorators_are_stateless(data.get("decorators"), profile_home, migrated_roots):
        return False
    if not _catalog_cache_is_stateless(
        data.get("server"), source_path, profile_home, mcp_homes, migrated_roots,
    ):
        return False
    routing = data.get("routing")
    if isinstance(routing, dict) and isinstance(routing.get("targets"), dict):
        for target_cfg in routing["targets"].values():
            if not isinstance(target_cfg, dict):
                return False
            if not _decorators_are_stateless(
                target_cfg.get("decorators"), profile_home, migrated_roots,
            ):
                return False
            if not _catalog_cache_is_stateless(
                target_cfg.get("server"), source_path, profile_home, mcp_homes, migrated_roots,
            ):
                return False
    return True


def _env_get(env: Mapping[str, str], name: str) -> str | None:
    if name in env:
        return env[name]
    if os.name == "nt":
        folded = name.casefold()
        for key, value in env.items():
            if key.casefold() == folded:
                return value
    return None


def _process_profile_home(env: Mapping[str, str]) -> Path | None:
    """Resolve the running process's own profile home from its environment, or ``None``."""
    raw: str | None = None
    if os.name == "nt":
        raw = _env_get(env, "USERPROFILE") or _env_get(env, "HOME")
        if not raw:
            drive = _env_get(env, "HOMEDRIVE")
            hpath = _env_get(env, "HOMEPATH")
            if drive and hpath:
                raw = drive + hpath
    else:
        raw = _env_get(env, "HOME")
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        return None
    return Path(os.path.abspath(raw))


def _effective_mcp_homes(
    env: Mapping[str, str], profile_home: Path, *, is_wrapper: bool,
) -> tuple[Path, ...] | None:
    """Return the effective ``AGENT_MCP_HOME`` root(s) for a process, or ``None`` if ambiguous."""
    raw = _env_get(env, "AGENT_MCP_HOME")
    if raw:
        # Match agent_mcp.home.default_home_dir(): literal path text (no '~' expansion),
        # lexically normalized via os.path.abspath so '/x/link/../state' collapses identically.
        if not Path(raw).is_absolute():
            return None
        return (Path(os.path.abspath(raw)),)
    legacy = profile_home / ".agent-mcp"
    if is_wrapper:
        # A launcher wrapper may run runtime-gate into either footprint.
        return (legacy, suite_root(profile_home) / "apps" / "agent-mcp")
    return (legacy,)


def _resolve_mcp_config_candidates(
    target: str, home: Path, mcp_homes: Sequence[Path],
) -> tuple[list[Path], list[Path], list[Path]]:
    """Return ``(candidates, watched_dirs, startup_checked_dirs)``; empty candidates fail closed."""
    if bool(Path(target).suffix) or os.sep in target or "/" in target:
        expanded = _expand_path(target, home)
        candidate = _select_repository_bridge(expanded)
        if not candidate.is_absolute() or not candidate.is_file():
            return [], ([candidate.parent] if candidate.is_absolute() else []), []
        watched = [candidate.parent]
        startup_dirs: list[Path] = []
        # If legacy .github/agents/<name> was named, also guard the canonical sibling dir
        # in case a stateful canonical config was deleted after process startup.
        if (
            expanded.suffix.casefold() in _CONFIG_EXTS
            and expanded.parent.name == "agents"
            and expanded.parent.parent.name == ".github"
        ):
            canonical_dir = (
                expanded.parent.parent.parent / ".copilot-extensions" / "agent-mcp" / "agents"
            )
            watched.append(canonical_dir)
            startup_dirs.append(canonical_dir)
        return [candidate], watched, startup_dirs
    # Bare bridge name: only user-space ``<mcp_home>/bridges`` is authoritative (priority #1);
    # never fall back to installed-plugin globs that a live workspace marketplace could shadow.
    if Path(target).name != target or target in (".", ".."):
        return [], [], []
    bridge_dirs = [mcp_home / "bridges" for mcp_home in mcp_homes]
    hits = [
        bridge_dir / f"{target}{ext}"
        for bridge_dir in bridge_dirs
        for ext in _CONFIG_EXTS
        if (bridge_dir / f"{target}{ext}").is_file()
    ]
    return hits, bridge_dirs, bridge_dirs


_StatKey = tuple[str, int, int, int]


def _stat_fingerprint(paths: Sequence[Path]) -> tuple[_StatKey, ...]:
    result: list[_StatKey] = []
    for path in paths:
        norm = _norm_path(path)
        try:
            st = path.stat()
            result.append((norm, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            result.append((norm, -1, -1, -1))
    return tuple(result)


@dataclass
class _VerdictEntry:
    verdict: bool
    expires_at: float
    fingerprint: tuple[_StatKey, ...]
    watched_paths: tuple[Path, ...]
    max_mtime_ns: int


@dataclass
class _BackoffEntry:
    next_retry_at: float
    delay: float


@dataclass
class _ContextEntry:
    context: tuple[Mapping[str, str], int] | None
    expires_at: float


class HostedSessionCache:
    """Bounded per-migration cache for process-env and bridge-config checks.

    Reuses parsed verdicts across 0.5-second drain census polls with bounded
    freshness TTL, exact stat-fingerprint invalidation on config/override/dir
    changes, startup-mtime freshness checks (so bridges whose config or
    overrides changed after startup stay held), and exponential backoff on
    persistently unresolved targets.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 5.0,
        backoff_base: float = 1.0,
        backoff_max: float = 8.0,
        max_entries: int = 256,
        monotonic: Callable[[], float] = time.monotonic,
        context_reader: ContextReader | None = None,
    ) -> None:
        self._ttl = ttl_seconds
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._max_entries = max_entries
        self._monotonic = monotonic
        self._context_reader = context_reader
        self._verdicts: dict[tuple[Any, ...], _VerdictEntry] = {}
        self._backoffs: dict[tuple[Any, ...], _BackoffEntry] = {}
        self._contexts: dict[tuple[int, int | None], _ContextEntry] = {}
        self._default_roots: dict[str, tuple[Path, ...]] = {}

    def _evict_if_full(self, mapping: dict[Any, Any]) -> None:
        if len(mapping) >= self._max_entries:
            mapping.clear()

    def _roots_for(self, home: Path, migrated_roots: Sequence[Path] | None) -> tuple[Path, ...]:
        if migrated_roots is not None:
            return tuple(migrated_roots)
        key = _norm_path(home)
        cached = self._default_roots.get(key)
        if cached is not None:
            return cached
        state = build_map(home)
        roots = (*state.legacy_roots(), *state.new_roots(), suite_root(home))
        self._evict_if_full(self._default_roots)
        self._default_roots[key] = roots
        return roots

    def read_context(
        self,
        process: ProcessInfo,
        *,
        context_reader: ContextReader | None = None,
        env_reader: EnvReader | None = None,
    ) -> tuple[Mapping[str, str], int] | None:
        now = self._monotonic()
        key = (process.pid, process.started)
        cached = self._contexts.get(key)
        if cached is not None and now < cached.expires_at:
            return cached.context
        if context_reader is not None:
            ctx = context_reader(process)
        elif env_reader is not None:
            env = env_reader(process)
            ctx = (env, time.time_ns()) if env is not None else None
        elif self._context_reader is not None:
            ctx = self._context_reader(process)
        else:
            ctx = read_process_context(process)
        self._evict_if_full(self._contexts)
        self._contexts[key] = _ContextEntry(ctx, now + self._ttl)
        return ctx

    def check_mcp_bridge(
        self,
        process: ProcessInfo,
        verb: str,
        verb_args: Sequence[str],
        *,
        is_wrapper: bool,
        home: Path,
        migrated_roots: Sequence[Path] | None = None,
        env_reader: EnvReader | None = None,
        context_reader: ContextReader | None = None,
    ) -> bool:
        target = _extract_mcp_target(verb, verb_args)
        if target is None:
            return False
        now = self._monotonic()
        backoff_key = (process.pid, process.started, target, is_wrapper)
        backoff = self._backoffs.get(backoff_key)
        if backoff is not None and now < backoff.next_retry_at:
            return False
        ctx = self.read_context(process, context_reader=context_reader, env_reader=env_reader)
        if ctx is None:
            self._record_backoff(backoff_key, now)
            return False
        env, started_epoch_ns = ctx
        profile_home = _process_profile_home(env)
        if profile_home is None:
            self._record_backoff(backoff_key, now)
            return False
        mcp_homes = _effective_mcp_homes(env, profile_home, is_wrapper=is_wrapper)
        if mcp_homes is None:
            self._record_backoff(backoff_key, now)
            return False
        roots = self._roots_for(home, migrated_roots)
        verdict_key = (
            _norm_path(profile_home), target, tuple(_norm_path(h) for h in mcp_homes),
            tuple(_norm_path(r) for r in roots),
        )
        entry = self._verdicts.get(verdict_key)
        if entry is not None and now < entry.expires_at:
            if _stat_fingerprint(entry.watched_paths) == entry.fingerprint:
                return entry.verdict and entry.max_mtime_ns < started_epoch_ns
        verdict, watched, resolved, max_mtime_ns = _evaluate_mcp_bridge(
            target, profile_home, mcp_homes, roots,
        )
        if not resolved:
            self._record_backoff(backoff_key, now)
            return False
        self._backoffs.pop(backoff_key, None)
        self._evict_if_full(self._verdicts)
        self._verdicts[verdict_key] = _VerdictEntry(
            verdict=verdict,
            expires_at=now + self._ttl,
            fingerprint=_stat_fingerprint(watched),
            watched_paths=tuple(watched),
            max_mtime_ns=max_mtime_ns,
        )
        # Retain holders when relevant config/override declarations changed at or after startup.
        return verdict and max_mtime_ns < started_epoch_ns

    def _record_backoff(self, key: tuple[Any, ...], now: float) -> None:
        existing = self._backoffs.get(key)
        delay = self._backoff_base if existing is None else min(
            existing.delay * 2.0, self._backoff_max,
        )
        self._evict_if_full(self._backoffs)
        self._backoffs[key] = _BackoffEntry(next_retry_at=now + delay, delay=delay)

    def matcher(
        self, home: Path, migrated_roots: Sequence[Path],
    ) -> Callable[[ProcessInfo], bool]:
        frozen_roots = tuple(migrated_roots)
        return lambda process: hosted_session(
            process, home=home, migrated_roots=frozen_roots, cache=self,
        )


def _declaration_mtime_and_ancestor(path: Path) -> tuple[int, Path]:
    """Return ``(mtime_ns, existing_path)`` using nearest existing ancestor when absent.

    Preserves removal/rename evidence when ``overrides/`` or a canonical bridge
    directory is deleted after process startup.
    """
    current = path
    while True:
        try:
            return current.stat().st_mtime_ns, current
        except FileNotFoundError:
            parent = current.parent
            if parent == current:
                return sys.maxsize, current
            current = parent
        except OSError:
            return sys.maxsize, current


def _evaluate_mcp_bridge(
    target: str,
    profile_home: Path,
    mcp_homes: Sequence[Path],
    migrated_roots: Sequence[Path],
) -> tuple[bool, list[Path], bool, int]:
    """Return ``(is_stateless, watched_paths, target_resolved, max_declaration_mtime_ns)``."""
    candidates, watched_dirs, startup_dirs = _resolve_mcp_config_candidates(
        target, profile_home, mcp_homes,
    )
    if not candidates:
        return False, watched_dirs, False, sys.maxsize
    override_dirs = [mcp_home / "overrides" for mcp_home in mcp_homes]
    watched: list[Path] = [*watched_dirs, *override_dirs]
    max_mtime = -1
    for dir_path in (*startup_dirs, *override_dirs):
        mtime, existing = _declaration_mtime_and_ancestor(dir_path)
        max_mtime = max(max_mtime, mtime)
        if existing != dir_path:
            watched.append(existing)
    for path in candidates:
        watched.append(path)
        mtime, _existing = _declaration_mtime_and_ancestor(path)
        max_mtime = max(max_mtime, mtime)
        data = _read_mapping(path)
        if data is None or not _mapping_is_stateless(
            data, path, profile_home, mcp_homes, migrated_roots,
        ):
            return False, watched, True, max_mtime
        oid = _overlay_id(data, path)
        if not oid:
            continue
        for override_dir in override_dirs:
            for ext in _CONFIG_EXTS:
                opath = override_dir / f"{oid}{ext}"
                watched.append(opath)
                if not opath.exists():
                    continue
                omtime, _oexisting = _declaration_mtime_and_ancestor(opath)
                max_mtime = max(max_mtime, omtime)
                overlay = _read_mapping(opath)
                # CatalogSnapshotStore resolves relative override paths against the original config.
                if overlay is None or not _mapping_is_stateless(
                    overlay, path, profile_home, mcp_homes, migrated_roots,
                ):
                    return False, watched, True, max_mtime
    return True, watched, True, max_mtime


def hosted_session(
    process: ProcessInfo,
    *,
    home: Path | None = None,
    migrated_roots: Sequence[Path] | None = None,
    cache: HostedSessionCache | None = None,
    env_reader: EnvReader | None = None,
    context_reader: ContextReader | None = None,
) -> bool:
    """Whether ``process`` belongs to a hosted Copilot session's launch chain.

    The multiplexer server, the pane and launch-command shells, the session-host
    archive, the ``agent_worktrees.normalized_backend`` session wrapper,
    stateless ``agent-mcp bridge``/``forward`` stdio MCP servers (including
    their ``pwsh``/``sh``/``cmd.exe`` launcher parents and ``command-errors.pyz``
    runtime-gate archive), and the Copilot CLI end only with the session. Only
    the program the process runs counts (its image, invoked path, script or
    module; the Copilot CLI by the name its command line invokes, since a
    self-updated CLI runs from a renamed image), never its arguments:
    ``agent-worktrees run -- psmux ...`` or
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
                verb, verb_args, is_wrapper = mcp
                active_cache = cache if cache is not None else HostedSessionCache()
                return active_cache.check_mcp_bridge(
                    process, verb, verb_args, is_wrapper=is_wrapper,
                    home=home or Path.home(), migrated_roots=migrated_roots,
                    env_reader=env_reader, context_reader=context_reader,
                )
    programs = [process.exe]
    if launch is not None and not launch.inline:
        if launch.script is not None and launch.module is None:
            programs.append(launch.script)
        elif launch.script is None and launch.module is None:
            programs += [launch.argv0, _shell_script(launch)]
    return any(_hosted_program(program) for program in programs if program)
