"""Pure display and derivation helpers for reversible checkout dehydration (Phase 5)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rich.text import Text

from .. import prune
from .styles import C_CAUTION, C_DIM, C_WARN

_VALID_HYDRATION_STATES = frozenset({"hydrated", "dehydrated", "removing", "rehydrating", "hold"})
_DEHYDRATED_STATES = frozenset({"dehydrated", "removing", "rehydrating", "hold"})
_INTERRUPTED_STATES = frozenset({"removing", "rehydrating"})
_VALID_BASE_STATES = frozenset({"completed", "wip", "unused"})


def normalize_hydration(w: Mapping[str, Any]) -> dict[str, Any]:
    """Extract normalized, read-only hydration facts from a raw list row."""
    raw = w.get("hydration")
    section = raw if isinstance(raw, Mapping) else {}
    raw_state = (w.get("state") or "").lower()
    raw_hstate = section.get("state")
    hstate = (
        raw_hstate
        if isinstance(raw_hstate, str) and raw_hstate in _VALID_HYDRATION_STATES
        else ("dehydrated" if raw_state == "dehydrated" else "hydrated")
    )
    stage_val = section.get("stage")
    stage = stage_val if isinstance(stage_val, str) and stage_val in {"dehydrated", "removing", "rehydrating"} else None
    base_val = section.get("base_state")
    base_state = base_val if isinstance(base_val, str) and base_val in _VALID_BASE_STATES else None
    dehydrated_at = section.get("dehydrated_at")
    if not isinstance(dehydrated_at, str) or not dehydrated_at:
        dehydrated_at = None

    hold_val = section.get("hold")
    hold: dict[str, Any] | None = None
    if isinstance(hold_val, Mapping):
        reason = hold_val.get("reason")
        if isinstance(reason, str) and reason.strip():
            hold = {"reason": reason.strip()}
            set_at = hold_val.get("set_at")
            if isinstance(set_at, str) and set_at:
                hold["set_at"] = set_at

    hold_error = section.get("hold_error")
    if not isinstance(hold_error, str) or not hold_error.strip():
        hold_error = None
    catalog_error = section.get("catalog_error")
    if not isinstance(catalog_error, str) or not catalog_error.strip():
        catalog_error = None
    recovery_val = section.get("recovery_hold")
    recovery_hold = dict(recovery_val) if isinstance(recovery_val, Mapping) and recovery_val else None

    is_dehydrated = hstate in _DEHYDRATED_STATES or raw_state == "dehydrated"
    interrupted = hstate in _INTERRUPTED_STATES or catalog_error is not None
    needs_attention = interrupted or hstate == "hold" or recovery_hold is not None
    return {
        "state": hstate,
        "stage": stage,
        "base_state": base_state,
        "dehydrated_at": dehydrated_at,
        "hold": hold,
        "hold_error": hold_error,
        "recovery_hold": recovery_hold,
        "catalog_error": catalog_error,
        "is_dehydrated": is_dehydrated,
        "interrupted": interrupted,
        "needs_attention": needs_attention,
    }


def resolve_dehydrated_state(
    w: Mapping[str, Any],
    interpreted: Mapping[str, Any],
    publication: str | None,
) -> str:
    """Derive the base lifecycle label for a dehydrated checkout.

    Never classifies an intentionally absent checkout as ``GONE``, and never
    classifies it as ``FINAL`` or ``MERGED`` merely because files are absent.
    """
    info = normalize_hydration(w)
    base = info["base_state"]
    if base == "wip":
        return "WIP"
    if base == "unused":
        return "CONVO" if int(w.get("turn_count") or 0) > 0 else "UNUSED"
    if base == "completed":
        if interpreted.get("supported") and interpreted.get("label") in prune.LANDED_CHECKOUT_DISPLAY_LABELS:
            return str(interpreted["label"])
        return "MERGED"
    # Older provider (no hydration.base_state): only use explicit merged/finalized evidence.
    pr_raw = w.get("pr")
    pr = pr_raw if isinstance(pr_raw, Mapping) else {}
    if publication == "MERGED" or pr.get("state") == "merged" or w.get("status") == "finalized":
        if interpreted.get("supported") and interpreted.get("label") in prune.LANDED_CHECKOUT_DISPLAY_LABELS:
            return str(interpreted["label"])
        return "MERGED"
    return "DEHYDRATED"


def state_display(state: str, info: Mapping[str, Any]) -> str:
    """Format the visible STATE cell with ``(D)``, ``(D…)`` or ``(D!)``."""
    if not info.get("is_dehydrated"):
        return state
    if info.get("state") == "hold" or info.get("catalog_error") or info.get("recovery_hold"):
        suffix = "(D!)"
    elif info.get("state") in _INTERRUPTED_STATES:
        suffix = "(D…)"
    else:
        suffix = "(D)"
    if state == "DEHYDRATED":
        return "DEHYDRATED" if suffix == "(D)" else f"DEHYD {suffix}"
    return f"{state} {suffix}"


def record_fields(w: Mapping[str, Any], state: str) -> dict[str, Any]:
    """Normalized hydration fields merged onto one ``derive.norm()`` record."""
    info = normalize_hydration(w)
    return {
        "hydration": info,
        "dehydrated": bool(info["is_dehydrated"]),
        "hydration_state": info["state"],
        "hydration_interrupted": bool(info["interrupted"]),
        "hydration_needs_attention": bool(info["needs_attention"]),
        "hydration_hold": info["hold"],
        "hydration_hold_error": info["hold_error"],
        "hydration_catalog_error": info["catalog_error"],
        "hydration_recovery_hold": info["recovery_hold"],
        "state_display": state_display(state, info),
    }


def hydration_summary_lines(rec: Mapping[str, Any]) -> list[tuple[str, bool]]:
    """Return ``(text, is_warning)`` summary lines for Details and Actions headers."""
    info = rec.get("hydration")
    if not isinstance(info, Mapping):
        return []
    lines: list[tuple[str, bool]] = []
    if info.get("is_dehydrated"):
        hstate = str(info.get("state") or "dehydrated")
        if hstate == "removing":
            lines.append(("storage  dehydrating (interrupted — run Reconcile hydration)", True))
        elif hstate == "rehydrating":
            lines.append(("storage  rehydrating (interrupted — run Reconcile hydration)", True))
        elif info.get("catalog_error"):
            lines.append((f"storage  dehydration catalog error: {info['catalog_error']}", True))
        elif info.get("recovery_hold"):
            reason = info["recovery_hold"].get("reason") if isinstance(info["recovery_hold"], Mapping) else None
            detail = f" ({reason})" if reason else ""
            lines.append((f"storage  dehydration recovery hold{detail} — reconcile relationships first", True))
        else:
            when = f" · {info['dehydrated_at']}" if info.get("dehydrated_at") else ""
            lines.append((f"storage  dehydrated (checkout stored; Resume hydrates automatically){when}", False))
    hold = info.get("hold")
    if isinstance(hold, Mapping) and hold.get("reason"):
        lines.append((f"hold     dehydration held: {hold['reason']}", False))
    if info.get("hold_error"):
        lines.append((f"hold     unreadable dehydration hold: {info['hold_error']}", True))
    return lines


def append_header_lines(text: Text, rec: Mapping[str, Any]) -> None:
    """Append concise hydration/hold lines to ``SubMenuScreen._header``."""
    for line, is_warn in hydration_summary_lines(rec):
        text.append(f"\n {line}", style=C_WARN if is_warn else C_CAUTION if line.startswith("hold") else C_DIM)


def hydration_diagnostics(result: object) -> list[str]:
    """Extract concise, operator-facing diagnostics from a hydration JSON result."""
    if not isinstance(result, Mapping):
        return []
    code = str(result.get("code") or "").strip()
    error = str(result.get("error") or result.get("reason") or "").strip()
    hold = result.get("hold")
    if isinstance(hold, Mapping) and hold.get("reason") and str(hold["reason"]) not in error:
        error = f"{error} ({hold['reason']})" if error else str(hold["reason"])
    if result.get("state") == "hold" and not error:
        report = result.get("report")
        if isinstance(report, Mapping) and report.get("reason"):
            error = str(report["reason"])
        else:
            error = "hydration catalog needs inspection"
    if not error and not code:
        return []
    message = f"{code}: {error}" if code and error and not error.startswith(code) else (error or code)
    compact = " ".join(message.split())
    return [compact if len(compact) <= 160 else compact[:157] + "..."]
