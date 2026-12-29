"""Acquire one registered target's PR policy without reading sibling policies."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from dropin_registry import ScanAuthority

from . import config as cfg
from . import config_acquisition, inrepo_config_source
from .pr_related_binding import control_plane_pr_map

if TYPE_CHECKING:
    from .repos import RepoEntry

_POLICY_STAGES = frozenset({
    "config-yaml", "config-dropins", "config-dropin-entry", "inrepo-file", "inrepo-disk",
    "inrepo-yaml", "marketplace-config", "related-file", "related-candidate",
    "control-plane-discovery", "control-plane-related-pr", "config-source-anchors",
    "installation-context", "plugin-activation", "activation-entry", "plugin-contribution",
    "plugin-directory", "plugin-manifest", "repository-registry",
})


def _pr_block(layer: dict[str, Any]) -> dict[str, Any]:
    policy = layer.get("pr", {})
    if not isinstance(policy, dict):
        raise ValueError("PR policy must be a mapping")
    if any(field in policy and type(policy[field]) is not bool for field in ("enabled", "required")):
        raise ValueError("PR enablement flags must be boolean")
    if "provider" in policy and policy["provider"] not in ("azure-devops", "github", "gitea"):
        raise ValueError("Unsupported PR policy provider")
    return policy


def _selected_block(layer: dict[str, Any], name: str) -> dict[str, Any]:
    records = layer.get("repos", {})
    if not isinstance(records, dict):
        raise ValueError("Project repository policy must be a mapping")
    selected = records.get(name, {})
    if not isinstance(selected, dict):
        raise ValueError("Selected repository policy must be a mapping")
    return selected


def acquire(entry: RepoEntry) -> cfg.PRConfig | None:
    """Return the effective policy, or no advertisement authority if unproven."""
    name = entry.name

    def validate_machine_layer(layer: dict[str, Any]) -> None:
        selected = _selected_block(layer, name)
        if "anchor" in selected and not isinstance(selected["anchor"], str):
            raise ValueError("Selected repository anchor must be text")
        _pr_block(selected)

    try:
        with config_acquisition.capture_config_observations() as observations, \
                inrepo_config_source.resolution_budget(reuse_snapshots=True):
            global_raw, machine = config_acquisition.machine_layers(
                cfg.project_dir(name) / "config.yaml", project=name, strict=True,
                validate_layer=validate_machine_layer,
            )
            platform = machine.get("platform") or global_raw.get("platform") or cfg.detect_platform()
            if platform not in ("windows", "wsl", "linux"):
                return None
            selected = _selected_block(machine, name)
            anchor = selected.get("anchor") or entry.local_path(platform)
            base = {}
            if anchor:
                if not Path(anchor).is_dir():
                    return None
                base = _pr_block(cfg._load_inrepo_config(anchor, strict=True))
            overlays = control_plane_pr_map(strict=True)
            related = _pr_block({"pr": overlays.get(name, {})})
            effective = cfg._deep_merge(cfg._deep_merge(base, related), _pr_block(selected))
            policy = cfg._parse_pr(effective)
            if not anchor and (
                "provider" not in effective or not policy.repository
                or (policy.provider != "github" and not policy.api_base)
            ):
                return None
    except (OSError, ValueError, RuntimeError):
        return None
    if any(
        observation.authority is ScanAuthority.INDETERMINATE and observation.stage in _POLICY_STAGES
        for observation in observations
    ):
        return None
    return policy
