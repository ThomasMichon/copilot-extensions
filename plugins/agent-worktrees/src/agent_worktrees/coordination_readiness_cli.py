"""Read-only coordination readiness, including configuration acquisition errors."""

import argparse
import inspect
import json

from configuration_layers import ConfigurationError

from . import config as cfg, output, state_root


def _load_readiness_config() -> cfg.Config:
    loader = cfg.load_config
    params = inspect.signature(loader).parameters
    if (
        "include_control_plane_related_pr" in params
        and "include_knowledge_preferences" in params
    ):
        return loader(
            include_control_plane_related_pr=False,
            include_knowledge_preferences=False,
        )
    return loader()


def dispatch(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-worktrees coordination-readiness",
        description="Report whether resource-claim coordination has a usable durable state root.",
    )
    try:
        parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        readiness = state_root.coordination_readiness(_load_readiness_config())
    except ConfigurationError as exc:
        return output._json_error(str(exc), exit_code=3)
    payload = readiness.as_dict()
    payload["capabilities"] = ["lease-acquire-released-only-v1", "lease-return-proof-v1"]
    print(json.dumps(payload, indent=2))
    return 0 if readiness.ready else 3
