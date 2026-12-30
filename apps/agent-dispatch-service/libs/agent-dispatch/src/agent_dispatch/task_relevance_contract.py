"""Relevance support declared by the actual serving coordinator generation."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .control_authority import ControlTokenLike, as_control_authority

RELEVANCE_PROTOCOL = "task_relevance/v1"
RELEVANCE_PATH = "/task-relevance"
RELEVANCE_SCOPE = "local-direct-command-emitter"
RELEVANCE_EFFECTIVE_SCOPE = "local-effective-emitter-evaluator"
CLOSEOUT_PROTOCOL = "task_relevance_closeout/v1"
RESERVATION_OWNER = "original-reservation/v1"
FINALIZE_FIRST_PROTOCOL = "task_relevance_finalize_first/v1"
FINALIZE_FIRST_PATH = f"{RELEVANCE_PATH}/finalize-first/candidates"
FINALIZE_FIRST_UNKNOWN_PATH = f"{RELEVANCE_PATH}/finalize-first/unknown"


def emitter_spec_revision(spec: dict[str, Any]) -> str:
    """Correlate a running emitter's spec with the receiver's current definition."""
    encoded = json.dumps(spec, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def relevance_contract(
    control_token: ControlTokenLike, *, local_os_control: bool = False,
) -> dict[str, Any]:
    return {
        "protocol": RELEVANCE_PROTOCOL, "supported_versions": [1],
        "registration_scopes": [RELEVANCE_SCOPE, RELEVANCE_EFFECTIVE_SCOPE],
        "bounded_batches": True,
        "source_candidate_pages": True,
        "periodic_evaluation": True,
        "control_authority_configured": (
            as_control_authority(control_token).configured or local_os_control
        ),
        "local_os_control": local_os_control,
        "owner_closeout": {
            "protocol": CLOSEOUT_PROTOCOL, "supported_versions": [1],
            "path": "/tasks/{task_id}/relevance-closeout",
        },
        "finalize_first": {
            "protocol": FINALIZE_FIRST_PROTOCOL, "supported_versions": [1],
            "path": FINALIZE_FIRST_PATH,
        },
    }
