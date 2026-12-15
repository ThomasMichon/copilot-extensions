"""ID-first terminal tab-title formatting, disposition glyphs, and machine/env badge parsing."""

from __future__ import annotations

import hashlib
import re

_MAX_TAB_TITLE_LEN = 96

_BADGE_PREFIX_RE = re.compile(r"^\s*\[([^\]]{1,48})\]")
_INLINE_BADGE_RE = re.compile(r"(?:^|\s)\[([A-Za-z0-9._~-]+/[A-Za-z0-9._-]{1,16})\](?=\s|$)")
_TIMESTAMPED_WT_ID_RE = re.compile(r"^.+-\d{8}-\d{6}-([0-9a-f]{4}|[0-9a-f]{32})(?:-k)?$", re.IGNORECASE)

_TERMINAL_STATES = frozenset({"completed", "finalized", "archived", "removed", "merged", "closed", "abandoned"})
_ATTENTION_STATES = frozenset({"attention", "needs_attention", "blocked", "conflict", "error", "failed"})
_ACTIVE_STATES = frozenset({"active", "working", "in_progress", "running", "dirty"})

# Unicode status glyphs matching the terminal UX spec.
GLYPH_DIRTY = "\u271a"    # ✚ active / uncommitted changes
GLYPH_CLEAN = "\u2713"    # ✓ clean / idle
GLYPH_ATTN = "\u26a0"     # ⚠ needs attention / conflict / error
GLYPH_PARKED = "\u23f8"   # ⏸ parked recovery candidate
GLYPH_PULSE = "\u27f3"    # ⟳ live pulse (agent actively running)


def format_machine_tag(machine: str, env: str = "") -> str:
    """Render a compact, collision-resistant, non-ID-shaped machine/environment badge."""
    clean_machine = re.sub(r"[^A-Za-z0-9._-]+", "", (machine or "").strip()) or "unknown"
    if len(clean_machine) > 12:
        suffix = hashlib.sha256(clean_machine.lower().encode("utf-8")).hexdigest()[:4]
        clean_machine = f"{clean_machine[:7]}~{suffix}"
    clean_env = (env or "").strip().lower()
    if clean_env in {"win", "windows", "win32"}:
        env_short = "win"
    elif clean_env == "wsl":
        env_short = "WSL"
    elif clean_env == "linux":
        env_short = "lin"
    elif clean_env:
        env_short = re.sub(r"[^A-Za-z0-9]+", "", clean_env)[:4] or "env"
    else:
        env_short = "env"
    # Always include '/<env>' so machine names resembling worktree IDs (e.g. node-a-1234)
    # are never misparsed as a canonical worktree ID by terminal-control-v1 or Lua.
    return f"[{clean_machine}/{env_short}]"


def derive_codename_and_id4(worktree_id: str, codename: str = "") -> tuple[str, str]:
    """Split a canonical ``<slug>-<hex4>[-k]`` worktree ID into ``(codename, id4)``."""
    wt = (worktree_id or "").strip()
    base = wt[:-2] if wt.endswith("-k") else wt
    parts = base.rsplit("-", 1)
    if len(parts) == 2 and len(parts[1]) == 4 and all(c in "0123456789abcdefABCDEF" for c in parts[1]):
        derived_codename = codename.strip() or parts[0]
        return derived_codename, parts[1].lower()
    return (codename.strip() or wt), wt[-4:] if len(wt) >= 4 else wt


def disposition_glyph(
    *,
    state: str,
    dirty: bool,
    recovery_candidate: bool,
    mux_live: bool,
) -> str:
    """Choose the single-character disposition indicator for a tab title."""
    norm_state = (state or "").strip().lower()
    if recovery_candidate and not mux_live:
        return GLYPH_PARKED
    if norm_state in _ATTENTION_STATES:
        return GLYPH_ATTN
    if dirty or norm_state in _ACTIVE_STATES:
        return GLYPH_DIRTY
    return GLYPH_CLEAN


def extract_machine_badge(tab_title: str) -> str | None:
    """Extract the inner ``machine/env`` (or legacy leading ``[TAG]``) badge from *tab_title*."""
    text = tab_title or ""
    inline = _INLINE_BADGE_RE.search(text)
    if inline:
        return inline.group(1).strip()
    leading = _BADGE_PREFIX_RE.match(text)
    if leading:
        return leading.group(1).strip()
    return None


def format_stable_tab_title(
    worktree_id: str,
    *,
    badge: str = "",
    machine: str = "",
    env: str = "",
) -> str:
    """Format a glyph/pulse-free ID-first creation title that preserves canonical ``worktree_id``."""
    wt = re.sub(r"[\r\n\t\x00]+", " ", (worktree_id or "").strip()).strip()
    clean_badge = badge.strip().strip("[]")
    if not clean_badge and machine:
        clean_badge = format_machine_tag(machine, env).strip("[]")
    tag = f"[{clean_badge}]" if clean_badge else ""
    if not tag:
        return wt
    if _TIMESTAMPED_WT_ID_RE.fullmatch(wt):
        _, id4 = derive_codename_and_id4(wt)
        if id4:
            return f"{id4} {tag} {wt}".strip()
    return f"{wt} {tag}".strip()


def format_tab_title(
    *,
    machine: str,
    env: str,
    worktree_id: str,
    codename: str = "",
    state: str = "",
    dirty: bool = False,
    live_pulse: bool = False,
    recovery_candidate: bool = False,
    mux_live: bool = False,
    is_final: bool = False,
) -> str:
    """Format a monitor-facing ID-first dynamic tab title preserving canonical ``worktree_id``."""
    tag = format_machine_tag(machine, env)
    wt = re.sub(r"[\r\n\t\x00]+", " ", (worktree_id or "").strip()).strip()
    extra_codename = re.sub(r"[\r\n\t\x00]+", " ", (codename or "").strip()).strip()
    if is_final:
        tail = f" {GLYPH_CLEAN} FINAL"
    else:
        glyph = disposition_glyph(
            state=state, dirty=dirty, recovery_candidate=recovery_candidate, mux_live=mux_live,
        )
        tail = f" {glyph} {GLYPH_PULSE}" if live_pulse else f" {glyph}"
    # Always preserve the complete canonical worktree_id token (including -k and timestamped IDs)
    # so terminal-control-v1's infer_worktree_id() never rejects or mis-resolves the pane.
    if _TIMESTAMPED_WT_ID_RE.fullmatch(wt):
        _, id4 = derive_codename_and_id4(wt, extra_codename)
        if id4:
            if extra_codename and extra_codename not in wt:
                with_codename = f"{id4} {extra_codename} {tag}{tail} {wt}".strip()
                if len(with_codename) <= _MAX_TAB_TITLE_LEN:
                    return with_codename
            compact_ts = f"{id4} {tag}{tail} {wt}".strip()
            if len(compact_ts) <= _MAX_TAB_TITLE_LEN:
                return compact_ts
    base_title = f"{wt} {tag}{tail}".strip()
    if extra_codename and extra_codename not in wt:
        candidate = f"{wt} {extra_codename} {tag}{tail}".strip()
        if len(candidate) <= _MAX_TAB_TITLE_LEN:
            return candidate
    return base_title
