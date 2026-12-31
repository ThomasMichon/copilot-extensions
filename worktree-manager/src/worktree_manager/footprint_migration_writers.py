"""Shared-interpreter state-writer attribution helpers for ``footprint migrate``."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from .footprint_migration_hosted import (
    ContextReader,
    EnvReader,
    read_process_context as _read_process_context,
)
from .footprint_migration_processes import ProcessInfo, _root_pattern, _under

_APP_SLOT_ROOT = re.compile(r"^(.*?[/\\]apps[/\\]agent-dispatch)[/\\]versions[/\\]", re.IGNORECASE)
_DISPATCH_INSTALL_MARKER = re.compile(
    r'(?:^|\s)-X\s+(?:"agent_dispatch_install_dir=([^"]+)"|agent_dispatch_install_dir=([^\s"]+))',
    re.IGNORECASE,
)


def recorded_pid(value: object) -> int | None:
    if isinstance(value, dict):
        value = value.get("pid")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _routing_start(value: str) -> str | None:
    if sys.platform != "darwin":
        return value
    if ":" not in value:
        return value if value.isascii() and value.isdecimal() else None
    fields = value.split(":")
    if len(fields) != 2 or not all(field.isascii() and field.isdecimal() for field in fields):
        return None
    seconds, microseconds = fields
    if len(seconds) > 20 or len(microseconds) > 6:
        return None
    return str(int(seconds) * 1_000_000 + int(microseconds))


def matches_routing_record(
    roots: Iterable[Path],
    app: str,
    relpaths: tuple[str, ...],
    process: ProcessInfo,
    *,
    require_start_time: bool = False,
) -> bool:
    """Whether ``process`` matches a live routing/endpoint record under ``roots``.

    When a routing record carries ``process_start_time`` and the census recorded
    ``process.started``, a stale reused PID whose start time no longer matches is
    rejected. When ``process.started`` is ``None``,
    the writer is retained as an unknown-identity drain blocker (never terminated).
    """
    for root in roots:
        if root.name.lstrip(".") != app:
            continue
        for relpath in relpaths:
            try:
                data = json.loads((root / relpath).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            for entry in (data, data.get("active"), data.get("previous")):
                if not isinstance(entry, dict) or recorded_pid(entry) != process.pid:
                    continue
                recorded_start = entry.get("process_start_time")
                if isinstance(recorded_start, str) and recorded_start.strip():
                    expected = _routing_start(recorded_start.strip())
                    if process.started is None or expected is None or str(process.started) == expected:
                        return True
                    continue
                if not require_start_time or process.started is None or sys.platform == "darwin":
                    return True
    return False


def _env_value(env: Mapping[str, str], name: str) -> str:
    if name in env:
        return env[name].strip()
    if os.name == "nt":
        target = name.casefold()
        for key, value in env.items():
            if key.casefold() == target:
                return value.strip()
    return ""


def _expand_process_home(raw: str, home: str) -> str:
    if raw == "~":
        return home
    if raw.startswith(("~/", "~\\")):
        return os.path.join(home, raw[2:])
    return raw


def _canonical_candidates(raw: str, home: str, cwd: Path | None) -> tuple[str, ...]:
    expanded = _expand_process_home(raw, home)
    if not os.path.isabs(expanded):
        if cwd is None:
            return ()
        expanded = os.path.join(str(cwd), expanded)
    candidates: list[str] = []
    try:
        resolved = str(Path(expanded).resolve())
    except OSError:
        resolved = ""
    if resolved:
        candidates.append(resolved)
    normalized = os.path.normpath(expanded)
    if normalized not in candidates:
        candidates.append(normalized)
    return tuple(candidates)


def _dispatch_app_slot_root(process: ProcessInfo, env: Mapping[str, str]) -> str | None:
    if process.cmdline:
        marker = _DISPATCH_INSTALL_MARKER.search(process.cmdline)
        if marker:
            return marker.group(1) or marker.group(2)
    for candidate in (
        _env_value(env, "__PYVENV_LAUNCHER__"),
        process.exe or "",
        *(process.argv[:1] if process.argv else ()),
    ):
        if not candidate:
            continue
        match = _APP_SLOT_ROOT.match(candidate.strip("\"'"))
        if match:
            return match.group(1)
    return None


def _read_env_and_cwd(
    process: ProcessInfo,
    *,
    env_reader: EnvReader | None,
    context_reader: ContextReader | None,
) -> tuple[Mapping[str, str], Path | None] | None:
    if context_reader is not None:
        ctx = context_reader(process)
        if ctx is None:
            return None
        return ctx[0], (ctx[2] if len(ctx) >= 3 else None)
    if env_reader is not None:
        env = env_reader(process)
        return (env, None) if env is not None else None
    ctx = _read_process_context(process)
    if ctx is None:
        return None
    return ctx[0], ctx[2]


def dispatch_env_matches(
    process: ProcessInfo,
    dispatch_roots: Sequence[Path],
    *,
    env_reader: EnvReader | None = None,
    context_reader: ContextReader | None = None,
    is_supervisor: bool = False,
    platform: str | None = None,
) -> bool:
    root_paths: list[Path] = []
    for root in dispatch_roots:
        root_paths.append(root)
        try:
            resolved_root = root.resolve()
        except OSError:
            resolved_root = root
        if resolved_root != root:
            root_paths.append(resolved_root)
    patterns = [_root_pattern(root) for root in root_paths]
    observed = _read_env_and_cwd(
        process, env_reader=env_reader, context_reader=context_reader,
    )
    if observed is None:
        slot_root = _dispatch_app_slot_root(process, {})
        if slot_root is not None:
            return any(
                _under(path, patterns)
                for path in _canonical_candidates(slot_root, str(Path.home()), None)
            )
        # macOS has no native read_process_context(); fail closed on unmarked
        # Dispatch supervisors so live writers block the drain (supervisors are
        # operator-stopped and never terminated by migration).
        active_platform = sys.platform if platform is None else platform
        return is_supervisor and active_platform == "darwin"
    env, cwd = observed
    home = _env_value(env, "USERPROFILE" if os.name == "nt" else "HOME") or str(Path.home())
    run_dir = _env_value(env, "AGENT_DISPATCH_RUN_DIR")
    if run_dir and any(_under(path, patterns) for path in _canonical_candidates(run_dir, home, cwd)):
        return True
    install = _env_value(env, "AGENT_DISPATCH_INSTALL_DIR")
    if install:
        return any(_under(path, patterns) for path in _canonical_candidates(install, home, cwd))
    if _env_value(env, "COPILOT_EXTENSIONS_CONTEXT"):
        return False
    slot_root = _dispatch_app_slot_root(process, env)
    if slot_root is not None:
        return any(_under(path, patterns) for path in _canonical_candidates(slot_root, home, cwd))
    legacy = str(Path(home) / ".agent-dispatch")  # marketplace-isolation: allow legacy-compatibility
    return any(_under(path, patterns) for path in _canonical_candidates(legacy, home, cwd))
