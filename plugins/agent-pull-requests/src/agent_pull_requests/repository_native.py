"""Configured inventory through the selected Worktrees native process boundary."""

from __future__ import annotations

import json
import subprocess
import time
from typing import TYPE_CHECKING, Literal, cast

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError

from .filtered_state import Checkpoint, Document
from .native_command import NativeCommandUnavailable
from .native_command import run_observation_command as run_command
from .read_allowance import decode_decision
from .repository_contract import RepositoryIdentity, endpoint_matches
from .watch_replay_store import ReplayCallerExpired, json_object

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding

_Failure = Literal[
    "native-unavailable", "native-wall-timeout", "native-cleanup-delayed", "native-process-error",
]


class RepositoryNativeUnsupported(ValueError):
    """Selected executable does not implement the required observation contract."""


class RepositoryNativeUnavailable(ValueError):
    """Settled read loss retains whether executing bounds were qualified."""

    def __init__(self, *, qualified: bool, failure: _Failure = "native-unavailable") -> None:
        self.qualified = qualified
        self.failure = failure
        super().__init__("native repository read unavailable")


def _invoke(
    argv: list[str], *, timeout: float, checkpoint: Checkpoint, qualified: bool = False,
    budget: OwnedExecutionBudget | None = None, on_admitted: Checkpoint | None = None,
) -> subprocess.CompletedProcess[str]:
    checkpoint()
    if budget is not None:
        timeout = min(timeout, budget.execution_deadline - time.monotonic())
        if timeout <= 0:
            raise RepositoryNativeUnavailable(qualified=qualified)
    if on_admitted is not None:
        on_admitted()
    try:
        result = run_command(argv, timeout=timeout, budget=budget)
    except (OwnedCleanupError, ReplayCallerExpired):
        raise
    except (OSError, subprocess.SubprocessError, NativeCommandUnavailable) as error:
        checkpoint()
        failure: _Failure
        if isinstance(error, subprocess.TimeoutExpired):
            failure = "native-wall-timeout"
        elif isinstance(error, NativeCommandUnavailable):
            failure = "native-cleanup-delayed"
        else:
            failure = "native-process-error"
        raise RepositoryNativeUnavailable(qualified=qualified, failure=failure) from None
    checkpoint()
    return result


def qualify(binding: NativeObservationBinding, *, checkpoint: Checkpoint) -> None:
    """Confirm executing read bounds without provider or credential acquisition."""
    checkpoint()
    identity = binding.repository_identity
    if identity is None or binding.inventory_config is None:
        raise ValueError("repository observation not selected")
    prefix = list(binding.prefix or (binding.command,))
    declaration = _invoke(
        [*prefix, "pr-watch", "inventory", "--contract", "--json"],
        timeout=15, checkpoint=checkpoint,
    )
    try:
        support = json_object(declaration.stdout.encode())
    except (ValueError, UnicodeError, RecursionError):
        raise RepositoryNativeUnsupported("selected native repository observation unsupported") from None
    if (
        declaration.returncode or support.get("protocol") != "agent-worktrees.pr-inventory/v1"
        or not isinstance(support.get("providers"), list)
        or identity.provider not in support.get("providers", [])
        or support.get("credential") != "observe/per-request" or support.get("effects") != "none"
        or type(support.get("snapshot_request_budget")) is not int
        or not 1 <= support["snapshot_request_budget"] <= 64
        or type(support.get("snapshot_capture_bytes")) is not int
        or not 1 <= support["snapshot_capture_bytes"] <= 1_048_584
    ):
        raise RepositoryNativeUnsupported("selected native repository observation unsupported")
    if binding.snapshot_batch is not None:
        from .snapshot_batch_native import qualify as qualify_batch
        qualify_batch(support.get("snapshot_batch"))
    if binding.inventory_query is not None:
        from .inventory_query_native import qualify as qualify_inventory
        qualify_inventory(support.get("inventory_query"))
    if binding.read_allowance is not None and (
        support.get("read_admission") != "agent-worktrees.pr-read-admission/v1"
    ):
        raise RepositoryNativeUnsupported("selected native read admission evidence unsupported")
    checkpoint()


def inventory(
    binding: NativeObservationBinding, *, checkpoint: Checkpoint, _qualified: bool = False,
) -> Document:
    """Perform selected bounded inventory after its current-cycle qualification."""
    if not _qualified:
        qualify(binding, checkpoint=checkpoint)
    identity = cast(RepositoryIdentity, binding.repository_identity)
    prefix = list(binding.prefix or (binding.command,))
    result = _invoke([
        *prefix, "pr-watch", "inventory", identity.repo,
        "--config", cast(str, binding.inventory_config),
        "--credential-command", json.dumps(binding.credential_command),
        *(["--read-admission"] if binding.read_allowance is not None else []),
        "--max-pages", "4", "--max-pulls", "200", "--seconds", "60", "--json",
    ], timeout=60, checkpoint=checkpoint, qualified=True)
    if result.returncode:
        raise RepositoryNativeUnavailable(qualified=True)
    try:
        value = json_object(result.stdout.encode())
    except (ValueError, UnicodeError, RecursionError):
        raise RepositoryNativeUnavailable(qualified=True) from None
    if (
        set(value) - ({"next_eligible_at", "read_deferral"} if binding.read_allowance is not None
                      else {"next_eligible_at"}) != {
            "schema", "version", "provider", "api_base", "repo", "outcome",
            "numbers", "pages", "error", "max_pages", "max_pulls",
        }
        or value["schema"] != "agent-worktrees.pr-inventory"
        or type(value["version"]) is not int or value["version"] != 1
        or (value["provider"], value["repo"]) != (
            identity.provider, identity.repo,
        )
        or not endpoint_matches(identity.provider, value["api_base"], identity.endpoint)
        or value["outcome"] not in ("complete", "partial", "unavailable")
        or type(value["pages"]) is not int or not 0 <= value["pages"] <= 4
        or value["max_pages"] != 4 or value["max_pulls"] != 200
        or not isinstance(value["error"], str) or len(value["error"]) > 128
        or not isinstance(value["numbers"], list) or len(value["numbers"]) > 200
        or any(type(number) is not int or number < 1 for number in value["numbers"])
        or len(set(value["numbers"])) != len(value["numbers"])
        or value["outcome"] == "unavailable" and value["numbers"]
        or value["outcome"] == "complete" and (value["pages"] < 1 or value["error"])
        or value["outcome"] != "complete" and not value["error"]
        or "next_eligible_at" in value and (
            value["outcome"] != "unavailable" or value["pages"] != 0
            or value["error"] != "local-admission-deferred"
            or type(value["next_eligible_at"]) is not int
            or not 0 < value["next_eligible_at"] <= 253402300799
        )
    ):
        raise RepositoryNativeUnavailable(qualified=True)
    if "read_deferral" in value:
        if value["error"] != "local-admission-deferred" or decode_decision(value.get("read_deferral")) is None:
            raise RepositoryNativeUnavailable(qualified=True)
    checkpoint()
    return value
