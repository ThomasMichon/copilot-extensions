"""CLI execution planes, consequentiality tiers, and dry-run/confirmation guards."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class Plane(str, Enum):
    """Execution plane of a CLI command."""

    DATA = "DATA"
    PROC = "PROC"
    TTY = "TTY"


class Tier(str, Enum):
    """Side-effect consequentiality tier of a CLI command."""

    READ = "READ"
    SAFE = "SAFE"
    MUTATE = "MUTATE"
    DESTRUCTIVE = "DESTRUCTIVE"


@dataclass(frozen=True)
class DryRunPlan:
    """Structured mutation preview emitted when ``--dry-run`` is passed."""

    action: str
    tier: Tier
    target: str
    steps: tuple[dict[str, object], ...] = ()
    reversible: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": True,
            "dry_run": True,
            "action": self.action,
            "tier": self.tier.value,
            "target": self.target,
            "reversible": self.reversible,
            "steps": [dict(step) for step in self.steps],
        }


_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _strip_yaml_comment(raw_line: str) -> str:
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


def _split_flow_items(inner: str) -> list[str]:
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
                raise ValueError("unbalanced closing bracket in YAML flow collection")
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if quote is not None or depth != 0:
        raise ValueError("unterminated quote or nested YAML flow collection")
    if buf:
        items.append("".join(buf))
    return items


def _parse_yaml_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    lowered = val.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "~"}:
        return None
    if val.isdigit():
        return int(val)
    return val


def _parse_yaml_value(raw_val: str) -> object:
    val = raw_val.strip()
    if val.startswith("{"):
        if not val.endswith("}"):
            raise ValueError(f"unterminated YAML flow mapping: {val}")
        inner = val[1:-1].strip()
        out: dict[str, object] = {}
        if not inner:
            return out
        for pair in _split_flow_items(inner):
            if ":" not in pair:
                raise ValueError(f"invalid YAML flow mapping entry: {pair}")
            ik, iv = pair.split(":", 1)
            out[ik.strip().strip("\"'")] = _parse_yaml_value(iv)
        return out
    if val.startswith("["):
        if not val.endswith("]"):
            raise ValueError(f"unterminated YAML flow sequence: {val}")
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_value(item) for item in _split_flow_items(inner) if item.strip()]
    return _parse_yaml_scalar(raw_val)


def _parse_minimal_yaml(text: str) -> dict[str, object]:
    root: dict[str, object] = {}
    stack: list[
        tuple[int, dict[str, object] | list[object], tuple[dict[str, object], str] | None]
    ] = [(-1, root, None)]
    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        is_seq_item = stripped.startswith("- ") or stripped == "-"
        if is_seq_item:
            while len(stack) > 1 and (
                stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][2] is None)
            ):
                stack.pop()
        else:
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
        _, container, parent_ref = stack[-1]
        if is_seq_item:
            item_raw = stripped[2:].strip() if stripped.startswith("- ") else ""
            if isinstance(container, dict):
                if container or parent_ref is None:
                    raise ValueError("unexpected YAML sequence item inside non-empty mapping")
                p_dict, p_key = parent_ref
                seq: list[object] = []
                p_dict[p_key] = seq
                stack[-1] = (stack[-1][0], seq, parent_ref)
                container = seq
            container.append(_parse_yaml_value(item_raw) if item_raw else None)
            continue
        if ":" not in stripped or not isinstance(container, dict):
            raise ValueError(f"unsupported YAML line: {stripped}")
        raw_k, raw_v = stripped.split(":", 1)
        clean_k = raw_k.strip().strip("\"'")
        val_str = raw_v.strip()
        if not val_str:
            child: dict[str, object] = {}
            container[clean_k] = child
            stack.append((indent, child, (container, clean_k)))
        else:
            container[clean_k] = _parse_yaml_value(val_str)
    return root


def _entry_is_tripped(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"on", "enabled", "active", "normal"}:
            return False
        return True
    if isinstance(raw, dict):
        if "tripped" in raw and raw["tripped"] is False:
            return False
        if "enabled" in raw and raw["enabled"] is True:
            return False
        return True
    return False


def _stdlib_table_guid_tripped(guid: str, environ: Mapping[str, str]) -> bool:
    target = guid.strip().lower()
    if not _GUID_RE.match(target):
        return False
    raw_env = environ.get("CE_KILLSWITCH", "").strip().lower()
    if raw_env:
        tokens = {tok.strip() for tok in re.split(r"[,;\s]+", raw_env) if tok.strip()}
        if tokens & {"*", "all", target}:
            return True

    override = environ.get("CE_KILLSWITCH_TABLE_FILE", "").strip()
    if override:
        resolved = Path(override).expanduser()
        if not resolved.is_absolute():
            return False
        candidates = [resolved]
    else:
        durable = environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
        if durable:
            base = Path(durable).expanduser()
            if not base.is_absolute():
                return False
        else:
            home_env = (
                environ.get("HOME", "").strip()
                or environ.get("USERPROFILE", "").strip()
                or environ.get("AGENT_HOME", "").strip()
            )
            home = Path(home_env).expanduser() if home_env else Path.home()
            base = home / ".copilot-extensions"
        yaml_p = base / "killswitches.yaml"
        json_p = base / "killSwitches" / "killswitch-table.json"
        candidates = [json_p] if (json_p.exists() and not yaml_p.exists()) else [yaml_p]

    for path in candidates:
        try:
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                raw = stream.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                continue
            text = raw.decode("utf-8-sig")
            stripped = text.lstrip()
            if stripped.startswith(("{", "[")):
                data: object = json.loads(text)
            else:
                try:
                    import importlib

                    yaml_mod = importlib.import_module("yaml")
                    loaded: object = yaml_mod.safe_load(text)
                    data = {} if loaded is None else loaded
                except ModuleNotFoundError:
                    if ":" not in text and text.strip():
                        continue
                    data = _parse_minimal_yaml(text)
                except Exception:
                    continue
            if not isinstance(data, dict):
                continue
            if "contract" in data:
                contract = data["contract"]
                if (
                    not isinstance(contract, dict)
                    or contract.get("id") != "copilot-extensions.killswitch-table"
                    or contract.get("version") != 1
                ):
                    continue
            raw_guids = data.get("tripped_guids", {})
            if isinstance(raw_guids, list):
                if any(
                    isinstance(g, str)
                    and _GUID_RE.match(g.strip()) is not None
                    and g.strip().lower() == target
                    for g in raw_guids
                ):
                    return True
            elif isinstance(raw_guids, dict):
                for k, v in raw_guids.items():
                    if (
                        isinstance(k, str)
                        and _GUID_RE.match(k.strip()) is not None
                        and k.strip().lower() == target
                        and _entry_is_tripped(v)
                    ):
                        return True
        except (OSError, UnicodeError, ValueError):
            continue
    return False


def _guid_is_tripped(
    guid: str | None,
    environ: Mapping[str, str],
    tripped_fn: Callable[[str], bool] | None = None,
) -> bool:
    if not guid:
        return False
    if tripped_fn is not None:
        return bool(tripped_fn(guid))
    try:
        import importlib

        ks = importlib.import_module("agent_killswitch")
        return bool(ks.tripped(guid, environ=environ))
    except Exception:
        return _stdlib_table_guid_tripped(guid, environ)


def _stream_is_tty(stream: object) -> bool:
    isatty_fn = getattr(stream, "isatty", None)
    if not callable(isatty_fn):
        return False
    try:
        return bool(isatty_fn())
    except Exception:
        return False


def check_tty_plane(
    prog: str,
    *,
    force_tty: bool = False,
    environ: Mapping[str, str] | None = None,
    killswitch_guid: str | None = None,
    tripped_fn: Callable[[str], bool] | None = None,
    alternatives: Sequence[str] = (),
    stdin: object | None = None,
    stdout: object | None = None,
) -> dict[str, object] | None:
    """Return a refusal envelope if a ``TTY`` command lacks an interactive non-agent TTY."""
    import sys

    env = os.environ if environ is None else environ
    breakglass = env.get("CE_BREAKGLASS", "").strip().lower() in {"1", "true", "yes", "on"}
    if force_tty or breakglass or _guid_is_tripped(killswitch_guid, env, tripped_fn=tripped_fn):
        return None
    session_id = env.get("COPILOT_AGENT_SESSION_ID", "").strip()
    if session_id:
        return {
            "ok": False,
            "plane": Plane.TTY.value,
            "error": "tty-plane-refused-in-agent-session",
            "prog": prog,
            "alternatives": list(alternatives),
            "hint": (
                f"'{prog}' opens an interactive [TTY] UI and cannot run unattended inside "
                "an active Copilot agent session; use [DATA]/[PROC] subcommands or pass "
                "--force-tty only when a human explicitly requested a TUI."
            ),
        }
    eff_in = sys.stdin if stdin is None else stdin
    eff_out = sys.stdout if stdout is None else stdout
    if not (_stream_is_tty(eff_in) and _stream_is_tty(eff_out)):
        return {
            "ok": False,
            "plane": Plane.TTY.value,
            "error": "tty-plane-requires-interactive-terminal",
            "prog": prog,
            "alternatives": list(alternatives),
            "hint": (
                f"'{prog}' opens an interactive [TTY] UI and requires an interactive "
                "terminal on stdin/stdout; use [DATA]/[PROC] subcommands or pass --force-tty."
            ),
        }
    return None


def check_destructive_tier(
    action: str,
    *,
    target: str,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, object] | None:
    """Require explicit ``--confirm`` before executing a ``DESTRUCTIVE`` mutation."""
    if dry_run or confirm:
        return None
    return {
        "ok": False,
        "tier": Tier.DESTRUCTIVE.value,
        "error": "destructive-confirmation-required",
        "action": action,
        "target": target,
        "hint": (
            f"'{action}' on '{target}' is [DESTRUCTIVE]; inspect with --dry-run first, "
            "then pass --confirm after explicit authorization."
        ),
    }
