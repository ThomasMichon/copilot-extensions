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
_META_FIELDS = frozenset({"tripped", "enabled", "reason", "set_by", "set_at"})
_CONTRACT_ID = "copilot-extensions.killswitch-table"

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


def _strip_comment(raw_line: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(raw_line):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == "#" and (idx == 0 or raw_line[idx - 1].isspace()):
            return raw_line[:idx].rstrip()
    return raw_line.rstrip()


def _split_flow(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in inner:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
        elif ch in {"{", "["}:
            depth += 1
            buf.append(ch)
        elif ch in {"}", "]"}:
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced YAML flow bracket")
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if quote is not None or depth != 0:
        raise ValueError("unterminated YAML flow collection")
    if buf:
        items.append("".join(buf))
    return items


def _parse_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    low = val.lower()
    if low in {"true", "yes", "on"}:
        return True
    if low in {"false", "no", "off"}:
        return False
    if low in {"null", "~"}:
        return None
    if val.isdigit():
        return int(val)
    return val


def _parse_val(raw_val: str) -> object:
    val = raw_val.strip()
    if val.startswith("{"):
        if not val.endswith("}"):
            raise ValueError("unterminated YAML flow mapping")
        inner = val[1:-1].strip()
        out: dict[str, object] = {}
        if not inner:
            return out
        for pair in _split_flow(inner):
            if ":" not in pair:
                raise ValueError("invalid YAML flow entry")
            ik, iv = pair.split(":", 1)
            out[ik.strip().strip("\"'")] = _parse_val(iv)
        return out
    if val.startswith("["):
        if not val.endswith("]"):
            raise ValueError("unterminated YAML flow sequence")
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_val(i) for i in _split_flow(inner) if i.strip()]
    return _parse_scalar(val)


def _parse_yaml_doc(text: str) -> dict[str, object]:
    root: dict[str, object] = {}
    stack: list[
        tuple[int, dict[str, object] | list[object], tuple[dict[str, object], str] | None]
    ] = [(-1, root, None)]
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        is_seq = stripped.startswith("- ") or stripped == "-"
        if is_seq:
            while len(stack) > 1 and (
                stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][2] is None)
            ):
                stack.pop()
        else:
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
        _, container, parent_ref = stack[-1]
        if is_seq:
            item_raw = stripped[2:].strip() if stripped.startswith("- ") else ""
            if isinstance(container, dict):
                if container or parent_ref is None:
                    raise ValueError("unexpected sequence item")
                p_dict, p_key = parent_ref
                seq: list[object] = []
                p_dict[p_key] = seq
                stack[-1] = (stack[-1][0], seq, parent_ref)
                container = seq
            container.append(_parse_val(item_raw) if item_raw else None)
            continue
        if ":" not in stripped or not isinstance(container, dict):
            raise ValueError("invalid YAML line")
        rk, rv = stripped.split(":", 1)
        ck = rk.strip().strip("\"'")
        vs = rv.strip()
        if not vs:
            child: dict[str, object] = {}
            container[ck] = child
            stack.append((indent, child, (container, ck)))
        else:
            container[ck] = _parse_val(vs)
    return root


def _entry_tripped(raw: object, *, is_subsystem: bool = False) -> bool:
    if isinstance(raw, bool):
        return (not raw) if is_subsystem else raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in {"off", "tripped", "disabled", "paused"}:
            return True
        if low in {"on", "enabled", "active", "normal"}:
            return False
        return True
    if isinstance(raw, dict):
        if raw.get("tripped") is False or raw.get("enabled") is True:
            return False
        return True
    return False


def _flatten_subs(mapping: Mapping[object, object], prefix: str = "") -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for rk, rv in mapping.items():
        if not isinstance(rk, str) or not rk.strip():
            continue
        fk = f"{prefix}.{rk.strip()}" if prefix else rk.strip()
        if isinstance(rv, dict) and rv and not (set(rv.keys()) & _META_FIELDS):
            out.extend(_flatten_subs(rv, fk))
        else:
            out.append((fk, rv))
    return out


def _doc_trips_guidance(data: object) -> bool:
    if not isinstance(data, dict):
        raise ValueError("table must be a mapping")
    if "contract" in data:
        c = data["contract"]
        if not isinstance(c, dict) or c.get("id") != _CONTRACT_ID or c.get("version") != 1:
            raise ValueError("unsupported contract")
    raw_guids = data.get("tripped_guids", {})
    if isinstance(raw_guids, list):
        if any(
            isinstance(g, str) and g.strip().lower() == PATH_FIRST_GUIDANCE_GUID for g in raw_guids
        ):
            return True
    elif isinstance(raw_guids, dict):
        for gk, gv in raw_guids.items():
            if (
                isinstance(gk, str)
                and gk.strip().lower() == PATH_FIRST_GUIDANCE_GUID
                and _entry_tripped(gv)
            ):
                return True
    raw_subs = data.get("subsystems", {})
    if isinstance(raw_subs, list):
        if any(isinstance(s, str) and s.strip().lower() in _SUBSYSTEM_KEYS for s in raw_subs):
            return True
    elif isinstance(raw_subs, dict):
        for sk, sv in _flatten_subs(raw_subs):
            if sk.lower() in _SUBSYSTEM_KEYS and _entry_tripped(sv, is_subsystem=True):
                return True
    return False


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
        selected = Path(override).expanduser()
    else:
        durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
        base = (
            Path(durable).expanduser()
            if durable
            else ((home or Path.home()) / ".copilot-extensions")
        )
        yaml_file = base / "killswitches.yaml"
        json_file = base / "killSwitches" / "killswitch-table.json"
        selected = json_file if (json_file.exists() and not yaml_file.exists()) else yaml_file

    try:
        if not selected.is_file():
            return False
        raw = selected.read_bytes()
        if len(raw) > 64 * 1024:
            return False
        text = raw.decode("utf-8-sig")
        stripped = text.lstrip()
        parsed = json.loads(text) if stripped.startswith(("{", "[")) else _parse_yaml_doc(text)
        return _doc_trips_guidance(parsed)
    except (OSError, UnicodeError, ValueError):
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


def normalize_catalog_prose(
    content: str,
    *,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Normalize catalog instructions in ``content`` to match ``path_first_enabled``."""
    if path_first_enabled(home=home, environ=environ):
        return rewrite_anti_path_prose(content)
    updated = content.replace(_PATH_FIRST_MULTI_PROSE, _LEGACY_MULTI_CMD_PROSE)
    return updated.replace(_PATH_FIRST_SINGLE_PROSE, _LEGACY_SINGLE_CMD_PROSE)


def worktrees_catalog_prose(*, home: Path | None = None) -> str:
    """Return the PATH-first or legacy instruction line for agent-worktrees session guidance."""
    if path_first_enabled(home=home):
        return (
            "Invoke `agent-worktrees` (or the project's `<repo>` binstub) directly on `PATH`; "
            "use `.local/bin/agent-worktrees` or the payload `argv` below only when a minimal "
            "subprocess stripped user `PATH`.\n\n"
        )
    return _LEGACY_SINGLE_CMD_PROSE + "\n\n"
