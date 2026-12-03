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

from .spawn_target import (
    BRIDGE_PREAPPROVAL_ARG,
    SpawnTarget,
    has_copilot_option,
    with_bridge_preapproval,
    without_bridge_preapproval,
)

ALLOW_ALL_ARG = BRIDGE_PREAPPROVAL_ARG
PREAPPROVAL_ARGS = frozenset({ALLOW_ALL_ARG, "--yolo", "--allow-all-tools"})


def preapproved_target(target: SpawnTarget, *, manual_permissions: bool) -> SpawnTarget:
    """Return a target whose Copilot args match this launch's permission posture.

    The appended flag is launch-only (``SpawnTarget.to_json`` omits it), so a
    later manual or held respawn of the same session drops it again.
    """
    if manual_permissions:
        if not target.bridge_preapproved:
            return target
        return replace(
            target, copilot_args=without_bridge_preapproval(target.copilot_args),
            bridge_preapproved=False,
        )
    if has_copilot_option(target.copilot_args, PREAPPROVAL_ARGS):
        return target
    return replace(
        target, copilot_args=with_bridge_preapproval(target.copilot_args), bridge_preapproved=True,
    )