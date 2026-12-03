"""Pre-approve Copilot permission prompts for Bridge-approved ACP launches.

Bridge auto-approves every ACP ``session/request_permission`` it receives,
but some Copilot CLI builds (observed on 1.0.119.x) raise repository extension
launch approvals through their own permission service *before*
``session/new`` answers and never forward them to the ACP client, so an
unattended child waits until the launch times out.  Later builds forward the
prompt after ``session/new``, which Bridge then auto-approves.  Bridge already
grants everything for these sessions, so it passes ``--allow-all`` to make the
CLI's own posture match regardless of version.  Manual-permission sessions keep
the prompt path so their approving client retains authority.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import Database
    from .transport import SpawnTarget

ALLOW_ALL_ARG = "--allow-all"
PREAPPROVAL_ARGS = frozenset({ALLOW_ALL_ARG, "--yolo", "--allow-all-tools"})


def preapproval_args(args: list[str], *, manual_permissions: bool) -> list[str]:
    """Return ``args`` with ``--allow-all`` appended for auto-approve launches."""
    if manual_permissions or any(arg in PREAPPROVAL_ARGS for arg in args):
        return list(args)
    return [*args, ALLOW_ALL_ARG]


def preapproved_target(target: SpawnTarget, *, manual_permissions: bool) -> SpawnTarget:
    """Return a target whose Copilot args match the Bridge permission posture."""
    args = preapproval_args(list(target.copilot_args), manual_permissions=manual_permissions)
    if args == list(target.copilot_args):
        return target
    return replace(target, copilot_args=args)


def persist_preapproved_target(
    db: Database, session_id: str, target: SpawnTarget, *, manual_permissions: bool,
) -> SpawnTarget:
    """Durably upgrade a session created before launch pre-approval.

    Persisting the upgraded target keeps the recorded and in-memory target
    identity equal, which cold-outage claims compare.
    """
    upgraded = preapproved_target(target, manual_permissions=manual_permissions)
    if upgraded is not target:
        row = db.get_session(session_id)
        target_dir = row["target_dir"] if row is not None else upgraded.cwd
        db.update_session_target(session_id, upgraded.to_json(), target_dir)
    return upgraded
