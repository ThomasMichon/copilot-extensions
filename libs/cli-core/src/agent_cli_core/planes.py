"""CLI execution planes, consequentiality tiers, and dry-run/confirmation guards."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum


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


def _guid_is_tripped(guid: str | None, environ: Mapping[str, str]) -> bool:
    if not guid:
        return False
    try:
        import importlib

        ks = importlib.import_module("agent_killswitch")
        return bool(ks.tripped(guid, environ=environ))
    except Exception:
        raw = environ.get("CE_KILLSWITCH", "").strip().lower()
        if not raw:
            return False
        tokens = {tok.strip() for tok in re.split(r"[,;\s]+", raw) if tok.strip()}
        return bool(tokens & {"*", "all", guid.lower()})


def check_tty_plane(
    prog: str,
    *,
    force_tty: bool = False,
    environ: Mapping[str, str] | None = None,
    killswitch_guid: str | None = None,
    alternatives: Sequence[str] = (),
) -> dict[str, object] | None:
    """Return a refusal envelope if a ``TTY`` command is invoked inside an agent session."""
    env = os.environ if environ is None else environ
    if force_tty or _guid_is_tripped(killswitch_guid, env):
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
