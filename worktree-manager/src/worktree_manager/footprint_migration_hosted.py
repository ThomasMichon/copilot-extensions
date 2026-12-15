"""Hosted Copilot session and stateless stdio MCP server classification.

Hosted Copilot session chains (multiplexer, pane/launch shells, session-host,
``agent_worktrees.normalized_backend``, Copilot CLI, and stateless
``agent-mcp bridge``/``forward`` stdio servers) follow the footprint migration.
``agent-mcp bridge``/``forward`` is exempted only when its resolved config,
overrides, and default/explicit cache dirs are verified stateless and unchanged
since process startup. ``agent-mcp serve`` and ``agent-index mcp`` are excluded.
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

from .footprint_migration_cmd_unwrap import unwrap_cmd_launcher as _unwrap_cmd_launcher
from .footprint_migration_mcp_config import (
    CONFIG_EXTS as _CONFIG_EXTS,
    contains as _contains,
    default_cache_dirs_are_stateless as _default_cache_dirs_are_stateless,
    expand_path as _expand_path,
    mapping_is_stateless as _mapping_is_stateless,
    norm_path as _norm_path,
    overlay_id as _overlay_id,
    resolve_real_path as _resolve_real_path,
    select_repository_bridge as _select_repository_bridge,
)
from .footprint_migration_process_env import (
    ProcessContext as ProcessContext,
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
from .footprint_migration_state import (
    build_map,
    read_journals as read_journals,
    suite_root,
)

ContextValue = tuple[Mapping[str, str], int] | ProcessContext
ContextReader = Callable[[ProcessInfo], ContextValue | None]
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
_PWSH_INLINE = frozenset({"-command", "-c", "-encodedcommand", "-ec", "-e", "-commandwithargs", "-cwa"})
_PWSH_VALUED = frozenset({
    "-executionpolicy", "-ep", "-ex", "-workingdirectory", "-wd", "-windowstyle", "-w",
    "-configurationname", "-inputformat", "-outputformat", "-settingsfile", "-custompipename",
    "-psconsolefile", "-version",
})
_SCRIPT_INLINE = {"sh": {"-c"}, "bash": {"-c"}, "dash": {"-c"}, "zsh": {"-c"}, "node": {"-e", "--eval", "-p", "--print"}}
_SCRIPT_VALUED = {"bash": {"-o", "-O", "--rcfile", "--init-file"}, "sh": {"-o"}, "zsh": {"-o"}, "node": {"-r", "--require", "--import", "--loader"}}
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
) -> tuple[str, tuple[str, ...], bool, str | None] | None:
    """If ``launch`` invokes ``agent-mcp bridge``/``forward``, return ``(verb, args, is_wrapper, wrapper_path)``."""
    candidate_args: Sequence[str] | None = None
    is_wrapper = False
    wrapper_path: str | None = None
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
            wrapper_path = launch.argv0 if is_wrapper else None
        else:
            script, trailing = _unwrap_shell_script(launch)
            if script is not None:
                script_name = script.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                if any(script_name == _MCP_LAUNCHER + ext for ext in _SHELL_LAUNCHER_SUFFIXES):
                    candidate_args = trailing
                    is_wrapper = True
                    wrapper_path = script
            else:
                cmd_target, cmd_trailing = _unwrap_cmd_launcher(process, launch)
                if cmd_target is not None:
                    target_name = cmd_target.replace("\\", "/").rsplit("/", 1)[-1].casefold()
                    if any(target_name == _MCP_LAUNCHER + ext for ext in _CMD_LAUNCHER_SUFFIXES):
                        candidate_args = cmd_trailing
                        is_wrapper = True
                        wrapper_path = cmd_target
    if candidate_args is None:
        return None
    parsed = _leading_verb_and_rest(candidate_args, _MCP_GLOBAL_VALUED)
    if parsed is None or parsed[0] not in _MCP_HOSTED_VERBS:
        return None
    return parsed[0], parsed[1], is_wrapper, wrapper_path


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


def _read_mapping(path: Path) -> dict[str, Any] | None:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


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
    """Resolve the running process's own profile home matching ``Path.home()``, or ``None``."""
    raw: str | None = None
    if os.name == "nt":
        # Match Python's Path.home() on Windows: USERPROFILE, then HOMEDRIVE+HOMEPATH (never HOME).
        raw = _env_get(env, "USERPROFILE")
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


def _iso_to_epoch_ns(text: str) -> int | None:
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000_000)


def _wrapper_home_at_start(
    profile_home: Path, started_epoch_ns: int, wrapper_path: str | None,
) -> tuple[Path, ...]:
    """Resolve which footprint an unset-``AGENT_MCP_HOME`` launcher targeted at startup."""
    legacy = profile_home / ".agent-mcp"
    app_root = suite_root(profile_home) / "apps" / "agent-mcp"
    if wrapper_path:
        expanded = Path(wrapper_path)
        if expanded.is_absolute():
            if _contains(expanded, legacy):
                return (legacy,)
            if _contains(expanded, app_root):
                return (app_root,)
    selector_path = suite_root(profile_home) / "install-footprint"
    try:
        sel_mtime = selector_path.stat().st_mtime_ns
        selector = selector_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return (legacy,)
    except OSError:
        return (legacy, app_root)
    if sel_mtime < started_epoch_ns:
        if selector == "legacy":
            return (legacy,)
        if selector == "new":
            return (app_root,)
        return (legacy, app_root)
    # Selector changed at/after startup (e.g. a forward apply ran while this launcher lived):
    # infer the pre-migration footprint from the earliest journal created after startup.
    try:
        journals = read_journals(profile_home)
    except (OSError, ValueError):
        return (legacy, app_root)
    for journal in journals:
        created = journal.get("createdAt")
        created_ns = _iso_to_epoch_ns(created) if isinstance(created, str) else None
        if created_ns is not None and created_ns >= started_epoch_ns - 1_000_000_000:
            direction = journal.get("direction")
            if direction == "legacy-to-new":
                return (legacy,)
            if direction == "new-to-legacy":
                return (app_root,)
            break
    return (legacy, app_root)


def _effective_mcp_homes(
    env: Mapping[str, str],
    profile_home: Path,
    *,
    started_epoch_ns: int,
    is_wrapper: bool,
    wrapper_path: str | None,
) -> tuple[Path, ...] | None:
    """Return the effective ``AGENT_MCP_HOME`` root(s) for a process, or ``None`` if ambiguous."""
    raw = _env_get(env, "AGENT_MCP_HOME")
    if raw:
        # Match agent_mcp.home.default_home_dir(): literal path text (no '~' expansion),
        # lexically normalized via os.path.abspath so '/x/link/../state' collapses identically.
        if not Path(raw).is_absolute():
            return None
        return (Path(os.path.abspath(raw)),)
    if is_wrapper:
        return _wrapper_home_at_start(profile_home, started_epoch_ns, wrapper_path)
    return (profile_home / ".agent-mcp",)


def _resolve_mcp_config_candidates(
    target: str, home: Path, mcp_homes: Sequence[Path], *, cwd: Path | None = None,
) -> tuple[list[Path], list[Path], list[Path]]:
    """Return ``(candidates, watched_dirs, startup_checked_dirs)``; empty candidates fail closed."""
    if bool(Path(target).suffix) or os.sep in target or "/" in target:
        extra_watched: list[Path] = []
        candidates_raw: list[Path] = []
        if target == "~" or target.startswith(("~/", "~\\")):
            candidates_raw.append(_expand_path(target, home))
        elif target.startswith("~"):
            return [], [], []
        else:
            raw_path = Path(target)
            if raw_path.is_absolute():
                candidates_raw.append(raw_path)
            elif raw_path.drive or raw_path.root or cwd is None or not cwd.is_absolute() or not cwd.is_dir():
                return [], [], []
            else:
                # Validate both the direct declaration path (lexical DOS join on Windows,
                # uncollapsed joined path on POSIX) and the resolved realpath forwarding
                # variant produced by agent_mcp.forward._abs_bridge_ref().
                joined = cwd / raw_path
                real_joined = _resolve_real_path(joined)
                if real_joined is None:
                    return [], [], []
                cur = cwd
                for part in raw_path.parts[:-1]:
                    cur = cur / part
                    if part != ".." and cur.is_symlink():
                        extra_watched.append(cur)
                extra_watched.append(cwd)
                direct_path = Path(os.path.abspath(str(joined))) if os.name == "nt" else joined
                candidates_raw.append(direct_path)
                if str(real_joined) != str(direct_path):
                    candidates_raw.append(real_joined)
        original_path = Path(target)
        explicit_legacy_repo = (
            original_path.suffix.casefold() in _CONFIG_EXTS
            and original_path.parent.name == "agents"
            and original_path.parent.parent.name == ".github"
        )
        candidates: list[Path] = []
        seen_candidates: set[str] = set()
        watched = list(extra_watched)
        startup_dirs: list[Path] = []
        for expanded in candidates_raw:
            selected = _select_repository_bridge(expanded)
            # When the original spelling already names .github/agents/<name>, both direct and
            # forwarded execution select canonical exclusively; when target is a basename/short
            # relative path from inside .github/agents, direct execution reads expanded itself.
            variants = (
                [selected]
                if str(selected) == str(expanded) or explicit_legacy_repo
                else [expanded, selected]
            )
            for candidate in variants:
                if not candidate.is_absolute() or not candidate.is_file():
                    if candidate.is_absolute():
                        watched.append(candidate.parent)
                    return [], watched, []
                key = str(candidate)
                if key not in seen_candidates:
                    seen_candidates.add(key)
                    candidates.append(candidate)
                watched.append(candidate.parent)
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
        return candidates, watched, startup_dirs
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
    resolved_paths: tuple[tuple[Path, str], ...]
    max_mtime_ns: int


@dataclass
class _BackoffEntry:
    next_retry_at: float
    delay: float


@dataclass
class _ContextEntry:
    context: ProcessContext | None
    expires_at: float


def _normalize_context(raw: ContextValue | None) -> ProcessContext | None:
    if raw is None:
        return None
    if len(raw) == 2:
        return raw[0], raw[1], None
    return raw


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
        self._wrapper_homes: dict[tuple[Any, ...], tuple[tuple[Path, ...], float, tuple[_StatKey, ...]]] = {}
        self._default_roots: dict[str, tuple[Path, ...]] = {}
        self._observed_dirs: set[str] = set()

    def _evict_if_full(self, mapping: dict[Any, Any]) -> None:
        if len(mapping) >= self._max_entries:
            mapping.clear()

    def _roots_for(self, home: Path, migrated_roots: Sequence[Path] | None) -> tuple[Path, ...]:
        if migrated_roots is not None:
            return tuple(migrated_roots)
        key = _norm_path(home)
        if key not in self._default_roots:
            state = build_map(home)
            self._evict_if_full(self._default_roots)
            self._default_roots[key] = (*state.legacy_roots(), *state.new_roots(), suite_root(home))
        return self._default_roots[key]

    def read_context(
        self,
        process: ProcessInfo,
        *,
        context_reader: ContextReader | None = None,
        env_reader: EnvReader | None = None,
    ) -> ProcessContext | None:
        now = self._monotonic()
        key = (process.pid, process.started)
        cached = self._contexts.get(key)
        if cached is not None and now < cached.expires_at:
            return cached.context
        if context_reader is not None:
            ctx = _normalize_context(context_reader(process))
        elif env_reader is not None:
            env = env_reader(process)
            ctx = (env, time.time_ns(), None) if env is not None else None
        elif self._context_reader is not None:
            ctx = _normalize_context(self._context_reader(process))
        else:
            ctx = _normalize_context(read_process_context(process))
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
        wrapper_path: str | None = None,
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
        env, started_epoch_ns, proc_cwd = ctx
        profile_home = _process_profile_home(env)
        if profile_home is None:
            self._record_backoff(backoff_key, now)
            return False
        mcp_homes = self._resolve_mcp_homes(
            process, env, profile_home,
            started_epoch_ns=started_epoch_ns, is_wrapper=is_wrapper, wrapper_path=wrapper_path,
            now=now,
        )
        if mcp_homes is None:
            self._record_backoff(backoff_key, now)
            return False
        roots = self._roots_for(home, migrated_roots)
        cwd_key = _norm_path(proc_cwd) if proc_cwd is not None else ""
        verdict_key = (
            _norm_path(profile_home), cwd_key, target, tuple(_norm_path(h) for h in mcp_homes),
            tuple(_norm_path(r) for r in roots),
        )
        entry = self._verdicts.get(verdict_key)
        if entry is not None and now < entry.expires_at:
            if (
                _stat_fingerprint(entry.watched_paths) == entry.fingerprint
                and _resolved_paths_unchanged(entry.resolved_paths)
            ):
                return entry.verdict and entry.max_mtime_ns < started_epoch_ns
        verdict, watched, resolved, max_mtime_ns, link_deps = _evaluate_mcp_bridge(
            target, profile_home, mcp_homes, roots,
            cwd=proc_cwd, observed_dirs=self._observed_dirs,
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
            resolved_paths=tuple(link_deps),
            max_mtime_ns=max_mtime_ns,
        )
        # Retain holders when relevant config/override declarations changed at or after startup.
        return verdict and max_mtime_ns < started_epoch_ns

    def _resolve_mcp_homes(
        self, process: ProcessInfo, env: Mapping[str, str], profile_home: Path, *,
        started_epoch_ns: int, is_wrapper: bool, wrapper_path: str | None, now: float,
    ) -> tuple[Path, ...] | None:
        if not is_wrapper or _env_get(env, "AGENT_MCP_HOME"):
            return _effective_mcp_homes(
                env, profile_home,
                started_epoch_ns=started_epoch_ns, is_wrapper=is_wrapper, wrapper_path=wrapper_path,
            )
        watched = (suite_root(profile_home) / "install-footprint", suite_root(profile_home) / "footprint-migration")
        key = (process.pid, process.started, _norm_path(profile_home), wrapper_path)
        cached = self._wrapper_homes.get(key)
        if cached is not None and now < cached[1] and _stat_fingerprint(watched) == cached[2]:
            return cached[0]
        resolved = _wrapper_home_at_start(profile_home, started_epoch_ns, wrapper_path)
        self._evict_if_full(self._wrapper_homes)
        self._wrapper_homes[key] = (resolved, now + self._ttl, _stat_fingerprint(watched))
        return resolved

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

        def _match(process: ProcessInfo) -> bool:
            return hosted_session(
                process, home=home, migrated_roots=frozen_roots, cache=self,
            )

        setattr(
            _match,
            "trampoline_parent",
            lambda parent, child: is_mcp_trampoline_parent(parent, child, cache=self),
        )
        return _match


_WIN_VENV_TRAMPOLINE = re.compile(r"/scripts/pythonw?(?:\d+(?:\.\d+)*)?\.exe$", re.IGNORECASE)


def _same_trampoline_env(
    parent: ProcessInfo, child: ProcessInfo, *, cache: HostedSessionCache | None,
) -> bool:
    active = cache if cache is not None else HostedSessionCache()
    p_ctx = active.read_context(parent)
    c_ctx = active.read_context(child)
    if p_ctx is None or c_ctx is None:
        return False
    p_env, c_env = p_ctx[0], c_ctx[0]
    for key in ("AGENT_MCP_HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME"):
        if _env_get(p_env, key) != _env_get(c_env, key):
            return False
    return True


def is_mcp_trampoline_parent(
    parent: ProcessInfo, child: ProcessInfo, *, cache: HostedSessionCache | None = None,
) -> bool:
    """Whether ``parent`` is a native Windows venv trampoline waiting on its verified MCP ``child``.

    On Windows, ``uv`` venv ``Scripts\\python.exe`` trampolines spawn the base
    interpreter with the exact verbatim command line and environment, then
    chdir themselves to ``%TEMP%``. Restricting promotion to verified Windows
    venv trampolines (``Scripts\\python*.exe`` backed by ``pyvenv.cfg``, base
    interpreter ``child.exe`` outside that venv, identical ``cmdline``, and
    identical ``AGENT_MCP_HOME``/profile env) ensures a real Python bridge
    parent spawning a child bridge with a different ``AGENT_MCP_HOME`` stays
    held in ``drain``.
    """
    from .footprint_migration_processes import _INTERPRETER

    if not parent.exe or not child.exe or not parent.cmdline or parent.cmdline != child.cmdline:
        return False
    parent_exe_norm = parent.exe.replace("\\", "/")
    if _WIN_VENV_TRAMPOLINE.search(parent_exe_norm) is None:
        return False
    venv_dir = Path(parent.exe).parent.parent
    if not (venv_dir / "pyvenv.cfg").is_file():
        return False
    if not _INTERPRETER.fullmatch(_stem(child.exe)):
        return False
    if _norm_path(Path(child.exe)) == _norm_path(Path(parent.exe)) or _contains(
        Path(child.exe), venv_dir,
    ):
        return False
    p_launch = _launch(parent)
    c_launch = _launch(child)
    if p_launch is None or c_launch is None or p_launch.inline or c_launch.inline:
        return False
    p_mcp = _mcp_bridge_verb_and_args(parent, p_launch)
    c_mcp = _mcp_bridge_verb_and_args(child, c_launch)
    if p_mcp is None or c_mcp is None or p_mcp[2] or c_mcp[2] or p_mcp[0] != c_mcp[0]:
        return False
    p_target = _extract_mcp_target(p_mcp[0], p_mcp[1])
    c_target = _extract_mcp_target(c_mcp[0], c_mcp[1])
    if p_target is None or p_target != c_target:
        return False
    return _same_trampoline_env(parent, child, cache=cache)


def _resolved_paths_unchanged(resolved_paths: Sequence[tuple[Path, str]]) -> bool:
    """Whether every symlink/junction-dependent storage/cache target still resolves identically."""
    for path, expected in resolved_paths:
        real = _resolve_real_path(path)
        if real is None or _norm_path(real) != expected:
            return False
    return True


def _file_declaration_mtime(
    path: Path, link_deps: list[tuple[Path, str]],
) -> tuple[int, list[Path]]:
    """Return ``(max_mtime_ns, extra_watched)`` covering target, symlink, and linked ancestors."""
    watched: list[Path] = [path]
    try:
        max_mtime = path.stat().st_mtime_ns
        link_stat = path.lstat()
        max_mtime = max(max_mtime, link_stat.st_mtime_ns)
        if os.path.islink(path):
            # Retargeting a symlink to an older file updates the link and its parent dir.
            parent_stat = path.parent.stat()
            max_mtime = max(max_mtime, parent_stat.st_mtime_ns)
            watched.append(path.parent)
    except OSError:
        return sys.maxsize, watched
    real = _resolve_real_path(path)
    if real is None:
        return sys.maxsize, watched
    link_deps.append((path, _norm_path(real)))
    # Check any indirect (symlink/junction) ancestor along ``path``.
    current = path.parent
    while True:
        try:
            st_link = current.lstat()
            st_real = _resolve_real_path(current)
            if st_real is not None and _norm_path(st_real) != _norm_path(current):
                max_mtime = max(max_mtime, st_link.st_mtime_ns)
                watched.append(current)
                if current.parent != current:
                    max_mtime = max(max_mtime, current.parent.stat().st_mtime_ns)
                    watched.append(current.parent)
        except OSError:
            return sys.maxsize, watched
        if current.parent == current:
            break
        current = current.parent
    return max_mtime, watched


def _declaration_mtime_and_watch(
    path: Path, *, observed_dirs: set[str] | None = None,
) -> tuple[int, list[Path]]:
    """Return ``(mtime_ns, watched_paths)`` preserving deleted-directory evidence."""
    norm = _norm_path(path)
    try:
        mtime = path.stat().st_mtime_ns
        if observed_dirs is not None:
            observed_dirs.add(norm)
        return mtime, [path]
    except FileNotFoundError:
        if observed_dirs is not None and norm in observed_dirs:
            return sys.maxsize, [path]
    except OSError:
        return sys.maxsize, [path]

    current = path.parent
    while True:
        try:
            return current.stat().st_mtime_ns, [path, current]
        except FileNotFoundError:
            parent = current.parent
            if parent == current:
                return sys.maxsize, [path]
            current = parent
        except OSError:
            return sys.maxsize, [path]


def _evaluate_mcp_bridge(
    target: str,
    profile_home: Path,
    mcp_homes: Sequence[Path],
    migrated_roots: Sequence[Path],
    *,
    cwd: Path | None = None,
    observed_dirs: set[str] | None = None,
) -> tuple[bool, list[Path], bool, int, list[tuple[Path, str]]]:
    """Return ``(is_stateless, watched_paths, target_resolved, max_mtime_ns, link_deps)``."""
    candidates, watched_dirs, startup_dirs = _resolve_mcp_config_candidates(
        target, profile_home, mcp_homes, cwd=cwd,
    )
    if not candidates:
        return False, watched_dirs, False, sys.maxsize, []
    override_dirs = [mcp_home / "overrides" for mcp_home in mcp_homes]
    watched: list[Path] = [*watched_dirs, *override_dirs]
    link_deps: list[tuple[Path, str]] = []
    if not _default_cache_dirs_are_stateless(mcp_homes, migrated_roots, link_deps):
        return False, watched, True, sys.maxsize, link_deps
    max_mtime = -1
    for watched_dir in watched_dirs:
        if not os.path.lexists(watched_dir):
            continue
        real_dir = _resolve_real_path(watched_dir)
        if real_dir is None:
            return False, watched, True, sys.maxsize, link_deps
        if _norm_path(real_dir) != _norm_path(watched_dir):
            dir_mtime, dir_extra = _file_declaration_mtime(watched_dir, link_deps)
            max_mtime = max(max_mtime, dir_mtime)
            watched.extend(p for p in dir_extra if p not in watched)
    for dir_path in (*startup_dirs, *override_dirs):
        mtime, extra = _declaration_mtime_and_watch(dir_path, observed_dirs=observed_dirs)
        max_mtime = max(max_mtime, mtime)
        watched.extend(p for p in extra if p not in watched)
    for path in candidates:
        mtime, extra = _file_declaration_mtime(path, link_deps)
        watched.extend(p for p in extra if p not in watched)
        max_mtime = max(max_mtime, mtime)
        data = _read_mapping(path)
        if data is None or not _mapping_is_stateless(
            data, path, profile_home, migrated_roots, link_deps,
        ):
            return False, watched, True, max_mtime, link_deps
        oid = _overlay_id(data, path)
        if not oid:
            continue
        for override_dir in override_dirs:
            for ext in _CONFIG_EXTS:
                opath = override_dir / f"{oid}{ext}"
                watched.append(opath)
                if not opath.exists():
                    continue
                omtime, oextra = _file_declaration_mtime(opath, link_deps)
                watched.extend(p for p in oextra if p not in watched)
                max_mtime = max(max_mtime, omtime)
                overlay = _read_mapping(opath)
                # CatalogSnapshotStore resolves relative override paths against the original config.
                if overlay is None or not _mapping_is_stateless(
                    overlay, path, profile_home, migrated_roots, link_deps,
                ):
                    return False, watched, True, max_mtime, link_deps
    return True, watched, True, max_mtime, link_deps


def hosted_session(
    process: ProcessInfo,
    *,
    home: Path | None = None,
    migrated_roots: Sequence[Path] | None = None,
    cache: HostedSessionCache | None = None,
    env_reader: EnvReader | None = None,
    context_reader: ContextReader | None = None,
) -> bool:
    """Whether ``process`` belongs to a hosted Copilot session's launch chain."""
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
                verb, verb_args, is_wrapper, wrapper_path = mcp
                active_cache = cache if cache is not None else HostedSessionCache()
                return active_cache.check_mcp_bridge(
                    process, verb, verb_args, is_wrapper=is_wrapper, wrapper_path=wrapper_path,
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


setattr(hosted_session, "trampoline_parent", is_mcp_trampoline_parent)
