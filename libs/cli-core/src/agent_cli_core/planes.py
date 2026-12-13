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


def _stdlib_table_guid_tripped(guid: str, environ: Mapping[str, str]) -> bool:
    raw_env = environ.get("CE_KILLSWITCH", "").strip().lower()
    target = guid.strip().lower()
    if raw_env:
        tokens = {tok.strip() for tok in re.split(r"[,;\s]+", raw_env) if tok.strip()}
        if tokens & {"*", "all", target}:
            return True

    override = environ.get("CE_KILLSWITCH_TABLE_FILE", "").strip()
    if override:
        candidates = [Path(override).expanduser()]
    else:
        durable = environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
        if durable:
            base = Path(durable).expanduser()
        else:
            agent_home = environ.get("AGENT_HOME", "").strip()
            home = Path(agent_home).expanduser() if agent_home else Path.home()
            base = home / ".copilot-extensions"
        yaml_p = base / "killswitches.yaml"
        json_p = base / "killSwitches" / "killswitch-table.json"
        candidates = [json_p] if (json_p.is_file() and not yaml_p.is_file()) else [yaml_p]

    for path in candidates:
        try:
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if len(raw) > 64 * 1024:
                continue
            text = raw.decode("utf-8-sig")
            stripped = text.lstrip()
            if stripped.startswith(("{", "[")):
                doc = json.loads(text)
                if not isinstance(doc, dict):
                    continue
                guids = doc.get("tripped_guids", {})
                if isinstance(guids, list):
                    if any(isinstance(g, str) and g.strip().lower() == target for g in guids):
                        return True
                elif isinstance(guids, dict):
                    for k, v in guids.items():
                        if isinstance(k, str) and k.strip().lower() == target:
                            if v is True or (
                                isinstance(v, dict)
                                and v.get("tripped") is not False
                                and v.get("enabled") is not True
                            ):
                                return True
            else:
                in_guids = False
                guids_indent = -1
                active_match = False
                match_indent = -1
                active_tripped = True
                for raw_line in text.splitlines():
                    line = raw_line.split("#", 1)[0].rstrip()
                    if not line.strip():
                        continue
                    indent = len(line) - len(line.lstrip(" "))
                    s = line.strip()
                    if active_match and indent <= match_indent:
                        if active_tripped:
                            return True
                        active_match = False
                    if in_guids and indent <= guids_indent:
                        in_guids = False
                    if not in_guids and s.startswith("tripped_guids:"):
                        in_guids = True
                        guids_indent = indent
                        continue
                    if not in_guids:
                        continue
                    if s.startswith("- "):
                        item = s[2:].strip().strip("\"'").lower()
                        if item == target:
                            return True
                    elif ":" in s:
                        k, v = s.split(":", 1)
                        key = k.strip().strip("\"'").lower()
                        val = v.strip().strip("\"'").lower()
                        if active_match and key in {"tripped", "enabled"}:
                            if (key == "tripped" and val in {"false", "no", "off"}) or (
                                key == "enabled" and val in {"true", "yes", "on"}
                            ):
                                active_tripped = False
                        elif key == target:
                            if val in {"false", "no", "off", "enabled", "on", "active"}:
                                continue
                            if not val:
                                active_match = True
                                match_indent = indent
                                active_tripped = True
                            else:
                                return True
                if active_match and active_tripped:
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


def check_tty_plane(
    prog: str,
    *,
    force_tty: bool = False,
    environ: Mapping[str, str] | None = None,
    killswitch_guid: str | None = None,
    tripped_fn: Callable[[str], bool] | None = None,
    alternatives: Sequence[str] = (),
) -> dict[str, object] | None:
    """Return a refusal envelope if a ``TTY`` command is invoked inside an agent session."""
    env = os.environ if environ is None else environ
    if force_tty or _guid_is_tripped(killswitch_guid, env, tripped_fn=tripped_fn):
        return None
    session_id = env.get("COPILOT_AGENT_SESSION_ID", "").strip()
    if not session_id:
        return None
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
