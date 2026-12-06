"""Public disambiguators without changing assigned tracking-store codenames."""

from __future__ import annotations

from .codename import is_valid_handle
from .worktree_naming import parse_codename_session_worktree_id, parse_session_worktree_id


def worktree_short_id(worktree_id: str) -> str | None:
    """Return a validated four-hex allocation suffix, including paired records."""
    identifier = worktree_id.removesuffix("-k")
    allocation = parse_session_worktree_id(identifier) or parse_codename_session_worktree_id(identifier)
    suffix = allocation[-1] if allocation else ""
    return suffix if len(suffix) == 4 else None


def public_codename(codename: str, worktree_id: str) -> str:
    """Pair a safe codename with its suffix when the existing grammar permits."""
    suffix = worktree_short_id(worktree_id)
    candidate = f"{codename}-{suffix}" if suffix else codename
    return candidate if is_valid_handle(candidate) else codename


def split_codename_selector(selector: str) -> tuple[str, str] | None:
    """Recognize a possible compound handle, not proof it is not a literal name."""
    if not is_valid_handle(selector):
        return None
    name, separator, suffix = selector.rpartition("-")
    if separator and len(suffix) == 4 and all(c in "0123456789abcdef" for c in suffix):
        return name, suffix
    return None


def matches_codename(selector: str, codename: str | None, worktree_id: str) -> bool:
    """Match both literal assigned names and their public compound handles."""
    if not codename:
        return False
    return (
        selector == codename or selector == public_codename(codename, worktree_id)
    )
