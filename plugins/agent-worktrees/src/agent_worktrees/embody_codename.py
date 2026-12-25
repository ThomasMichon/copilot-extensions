"""Resolve embodiment's local selector without launching on another machine."""

from __future__ import annotations


def _resolve_codename_anywhere(codename_arg: str) -> tuple[str | None, str | None]:
    """Return a local worktree id, or a diagnostic for an unusable selector."""
    from . import codename_reverse_lookup
    from .codename_attribution import split_codename_selector
    from .handoff_cli import resolve_worktree_id_by_codename

    resolved_id = resolve_worktree_id_by_codename(codename_arg)
    compound = split_codename_selector(codename_arg)
    if resolved_id is not None and not compound:
        return resolved_id, None
    try:
        remote = codename_reverse_lookup.resolve_codename_cross_machine_unique(codename_arg)
    except (
        codename_reverse_lookup.AmbiguousCodenameError,
        codename_reverse_lookup.IncompleteCodenameLookupError,
    ) as exc:
        return None, str(exc)
    if resolved_id is not None:
        if remote is not None:
            return None, (
                f"Ambiguous codename '{codename_arg}' matches local worktree '{resolved_id}' "
                f"and worktree '{remote.worktree_id}' on '{remote.machine}'; resolve explicitly."
            )
        return resolved_id, None
    if remote is not None:
        return None, (
            f"Codename '{codename_arg}' resolves to worktree "
            f"'{remote.worktree_id}' on machine '{remote.machine}', not this "
            f"machine. Resolve/embody it there directly (e.g. SSH to "
            f"'{remote.machine}') -- remote launch is not supported."
        )
    return None, f"No worktree found with codename '{codename_arg}'"
