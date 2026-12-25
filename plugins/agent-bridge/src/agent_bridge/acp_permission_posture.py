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
    copilot_option_layout,
    has_copilot_option,
)

ALLOW_ALL_ARG = BRIDGE_PREAPPROVAL_ARG
PREAPPROVAL_ARGS = frozenset({ALLOW_ALL_ARG, "--yolo", "--allow-all-tools"})


def _insert_preapproval(target: SpawnTarget) -> SpawnTarget:
    _, index = copilot_option_layout(target.copilot_args)
    prefix = target.static_plugin_args
    if prefix is None or index >= len(prefix["base"]) + len(prefix["automatic"]):
        args = [*target.copilot_args[:index], ALLOW_ALL_ARG, *target.copilot_args[index:]]
        return replace(target, copilot_args=args, bridge_preapproved=True)
    # A terminator inside the recorded plugin prefix: keep the provenance
    # contract (copilot_args starts with base + automatic) by inserting into
    # base, ahead of the resolver-replaced automatic span.
    index = min(index, len(prefix["base"]))
    base = [*prefix["base"][:index], ALLOW_ALL_ARG, *prefix["base"][index:]]
    args = [*target.copilot_args[:index], ALLOW_ALL_ARG, *target.copilot_args[index:]]
    return replace(
        target, copilot_args=args, bridge_preapproved=True,
        static_plugin_args={"base": base, "automatic": list(prefix["automatic"])},
    )


def _remove_preapproval(target: SpawnTarget) -> SpawnTarget:
    indexes, _ = copilot_option_layout(target.copilot_args)
    matches = [index for index in indexes if target.copilot_args[index] == ALLOW_ALL_ARG]
    if not matches:
        return replace(target, bridge_preapproved=False)
    index = matches[-1]
    args = [*target.copilot_args[:index], *target.copilot_args[index + 1:]]
    prefix = target.static_plugin_args
    if prefix is not None and index < len(prefix["base"]) and prefix["base"][index] == ALLOW_ALL_ARG:
        base = [*prefix["base"][:index], *prefix["base"][index + 1:]]
        return replace(
            target, copilot_args=args, bridge_preapproved=False,
            static_plugin_args={"base": base, "automatic": list(prefix["automatic"])},
        )
    return replace(target, copilot_args=args, bridge_preapproved=False)


def preapproved_target(target: SpawnTarget, *, manual_permissions: bool) -> SpawnTarget:
    """Return a target whose Copilot args match this launch's permission posture.

    The inserted flag is launch-only (``SpawnTarget.to_json`` omits it), so a
    later manual or held respawn of the same session drops it again.
    """
    if manual_permissions:
        return _remove_preapproval(target) if target.bridge_preapproved else target
    if has_copilot_option(target.copilot_args, PREAPPROVAL_ARGS):
        return target
    return _insert_preapproval(target)