"""Resolve embodiment's local selector without launching on another machine."""

from __future__ import annotations


def _resolve_codename_anywhere(codename_arg: str) -> tuple[str | None, str | None]:
    """Return a local worktree id, or a diagnostic for an unusable selector."""
    from . import codename_reverse_lookup
    from .handoff_cli import resolve_worktree_id_by_codename

    resolved_id = resolve_worktree_id_by_codename(codename_arg)
    if resolved_id is not None:
        return resolved_id, None
    try:
        remote = codename_reverse_lookup.resolve_codename_cross_machine_unique(codename_arg)
    except codename_reverse_lookup.AmbiguousCodenameError as exc:
        return None, str(exc)
    if remote is not None:
        return None, (
            f"Codename '{codename_arg}' resolves to worktree "
            f"'{remote.worktree_id}' on machine '{remote.machine}', not this "
            f"machine. Resolve/embody it there directly (e.g. SSH to "
            f"'{remote.machine}') -- remote launch is not supported."
        )
    return None, f"No worktree found with codename '{codename_arg}'"
