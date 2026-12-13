"""GUID-gated PATH-first session-guidance switch and prose normalizer.

Stdlib-only so ``sessionStart`` hook scripts can evaluate ``PATH_FIRST_GUIDANCE_GUID``
without requiring external packages on ``sys.path``, while delegating to
``agent_killswitch`` automatically whenever it is installed.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

PATH_FIRST_GUIDANCE_GUID = "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47"

_ALL_TOKENS = frozenset({"*", "all"})
_SUBSYSTEM_KEYS = frozenset({"hooks", "hooks.session_start"})

_LEGACY_SINGLE_CMD_PROSE = (
    "Invoke the exact `argv` below. Do not search `PATH` or substitute a "
    "same-named command from another payload."
)
_LEGACY_MULTI_CMD_PROSE = (
    "Select the command by `id` and invoke its exact `argv`. Do not search "
    "`PATH` or substitute a same-named command from another payload."
)
_PATH_FIRST_SINGLE_PROSE = (
    "Invoke this command directly on `PATH`; use the session launcher or "
    "payload `argv` below only when a minimal subprocess stripped user `PATH`."
)
_PATH_FIRST_MULTI_PROSE = (
    "Invoke commands by `id` directly on `PATH`; use the session launcher or "
    "payload `argv` below only when a minimal subprocess stripped user `PATH`."
)


def _stdlib_guid_or_hook_tripped(
    *, home: Path | None = None, environ: Mapping[str, str] | None = None
) -> bool:
    env = os.environ if environ is None else environ
    raw_env = env.get("CE_KILLSWITCH", "").strip()
    if raw_env:
        tokens = {tok.strip().lower() for tok in re.split(r"[,;\s]+", raw_env) if tok.strip()}
        if (
            (tokens & _ALL_TOKENS)
            or (tokens & _SUBSYSTEM_KEYS)
            or PATH_FIRST_GUIDANCE_GUID in tokens
        ):
            return True

    override = env.get("CE_KILLSWITCH_TABLE_FILE", "").strip()
    if override:
        candidates = [Path(override).expanduser()]
    else:
        durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
        base = (
            Path(durable).expanduser()
            if durable
            else ((home or Path.home()) / ".copilot-extensions")
        )
        yaml_file = base / "killswitches.yaml"
        json_file = base / "killSwitches" / "killswitch-table.json"
        candidates = [yaml_file] if yaml_file.is_file() else [yaml_file, json_file]

    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            raw = candidate.read_bytes()
            if len(raw) > 64 * 1024:
                continue
            text = raw.decode("utf-8-sig")
            stripped = text.lstrip()
            if stripped.startswith("{"):
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    continue
                guids = obj.get("tripped_guids", {})
                if isinstance(guids, list) and any(
                    isinstance(g, str) and g.strip().lower() == PATH_FIRST_GUIDANCE_GUID
                    for g in guids
                ):
                    return True
                if isinstance(guids, dict):
                    entry = guids.get(PATH_FIRST_GUIDANCE_GUID)
                    if entry is True or (
                        isinstance(entry, dict) and entry.get("tripped") is not False
                    ):
                        return True
            else:
                for raw_line in text.splitlines():
                    line = raw_line.split("#", 1)[0].strip().lower()
                    if PATH_FIRST_GUIDANCE_GUID in line and "false" not in line:
                        return True
        except (OSError, UnicodeError, ValueError):
            continue
    return False


def path_first_enabled(
    *, home: Path | None = None, environ: Mapping[str, str] | None = None
) -> bool:
    """Return True unless ``PATH_FIRST_GUIDANCE_GUID`` (or ``hooks.session_start``) is tripped."""
    env = dict(os.environ if environ is None else environ)
    if (
        home is not None
        and "CE_KILLSWITCH_TABLE_FILE" not in env
        and "COPILOT_EXTENSIONS_DURABLE_HOME" not in env
    ):
        env["COPILOT_EXTENSIONS_DURABLE_HOME"] = str(home / ".copilot-extensions")
    try:
        import agent_killswitch as ks

        if ks.tripped(PATH_FIRST_GUIDANCE_GUID, environ=env):
            return False
        if ks.tripped("hooks.session_start", environ=env):
            return False
        return True
    except Exception:
        return not _stdlib_guid_or_hook_tripped(home=home, environ=env)


def rewrite_anti_path_prose(content: str) -> str:
    """Replace legacy 'Do not search PATH' catalog instructions with PATH-first guidance."""
    updated = content.replace(_LEGACY_MULTI_CMD_PROSE, _PATH_FIRST_MULTI_PROSE)
    return updated.replace(_LEGACY_SINGLE_CMD_PROSE, _PATH_FIRST_SINGLE_PROSE)


def worktrees_catalog_prose(*, home: Path | None = None) -> str:
    """Return the PATH-first or legacy instruction line for agent-worktrees session guidance."""
    if path_first_enabled(home=home):
        return (
            "Invoke `agent-worktrees` (or the project's `<repo>` binstub) directly on `PATH`; "
            "use `.local/bin/agent-worktrees` or the payload `argv` below only when a minimal "
            "subprocess stripped user `PATH`.\n\n"
        )
    return _LEGACY_SINGLE_CMD_PROSE + "\n\n"
