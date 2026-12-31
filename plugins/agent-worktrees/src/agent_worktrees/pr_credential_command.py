"""Explicit machine-only credential command; no issuer, cache or ambient fallback."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from agent_procutil.owned_budget import OwnedExecutionBudget

from .providers.observation_credentials import (
    HTTP_PROFILES, MAX_SNAPSHOT_REQUESTS, CredentialSource, ObservationAdmissionDeferred,
    ObservationCredentialError,
    with_http_profile,
)

_MAX_BYTES = 65536
READ_ADMISSION_PROTOCOL = "agent-worktrees.pr-read-admission/v1"
_LOCAL_REFUSALS = frozenset({
    "accounting_quarantine", "accounting_unavailable", "allowance_burst",
    "allowance_partition", "allowance_unclassified", "rolling_request_cap_exceeded",
})


def add_snapshot_arguments(parser: argparse.ArgumentParser) -> None:
    """Register only the explicit typed snapshot credential options."""
    parser.add_argument(
        "--credential-command", default=None,
        help="Trusted non-secret JSON argv acquiring typed credentials per native request",
    )
    parser.add_argument(
        "--max-credential-requests", type=int, default=None,
        help="Lower typed credential acquisition limit (1..64; not a physical HTTP-send limit)",
    )
    parser.add_argument("--http-profile", choices=HTTP_PROFILES, default="legacy")
    parser.add_argument("--expected-account", default=None)
    parser.add_argument("--read-admission", action="store_true")


def snapshot_source(args: argparse.Namespace) -> CredentialSource | None:
    """Refuse invalid typed selection before configuration or material access."""
    expected_account = getattr(args, "expected_account", None)
    if expected_account is not None and args.credential_command is None:
        raise ValueError("--expected-account requires --credential-command")
    if args.max_credential_requests is not None and args.credential_command is None:
        raise ValueError("--max-credential-requests requires --credential-command")
    if args.credential_command is None:
        if getattr(args, "http_profile", "legacy") != "legacy" or getattr(args, "read_admission", False):
            raise ValueError("the selected snapshot profile requires --credential-command")
        return None
    if args.token is not None:
        raise ValueError("--credential-command cannot be combined with --token")
    return command_source(
        args.credential_command, max_acquisitions=args.max_credential_requests,
        http_profile=getattr(args, "http_profile", "legacy"),
        expected_account=expected_account,
        read_admission=getattr(args, "read_admission", False),
    )


@dataclass(frozen=True)
class _Forge:
    provider: str
    api_base: str
    repository: str
    permission: str
    authentication: str


@dataclass(frozen=True)
class _Material:
    token: str = field(repr=False)
    expires_at: int | float
    forge: _Forge


class _CommandBudget(TypedDict, total=False):
    budget: OwnedExecutionBudget
    borrow_parent_scope: bool


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate credential field")
        value[key] = item
    return value


def _local_deferral(result: subprocess.CompletedProcess[str]) -> ObservationAdmissionDeferred | None:
    if result.returncode != 2 or result.stdout or len(result.stderr) > 2048:
        return None
    try:
        raw = json.loads(result.stderr, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(raw, dict) or set(raw) != {"protocol", "allowed", "reason", "retry_at"}
        or raw["protocol"] != "agent-pull-requests.read-allowance/v1" or raw["allowed"] is not False
        or not isinstance(raw["reason"], str) or raw["reason"] not in _LOCAL_REFUSALS
    ):
        return None
    retry = raw["retry_at"]
    if retry is not None and (type(retry) not in (int, float) or not 0 <= retry <= 1e12):
        return None
    return ObservationAdmissionDeferred(raw["reason"], None if retry is None else float(retry))


def command_source(
    serialized: str, *, remaining: Callable[[], float] | None = None,
    enclosing_budget: OwnedExecutionBudget | None = None,
    max_acquisitions: int | None = None,
    http_profile: str = "legacy",
    expected_account: str | None = None,
    read_admission: bool = False,
) -> CredentialSource:
    """Validate trusted non-secret argv once; acquire new typed material on every call."""
    if max_acquisitions is not None and (
        type(max_acquisitions) is not int or not 1 <= max_acquisitions <= MAX_SNAPSHOT_REQUESTS
    ):
        raise ValueError("credential acquisition limit must be 1..64")
    try:
        if not isinstance(serialized, str) or len(serialized.encode("utf-8")) > 16384:
            raise ValueError
        argv = json.loads(serialized)
        if (
            not isinstance(argv, list) or not 1 <= len(argv) <= 64
            or any(not isinstance(part, str) or not part or "\0" in part for part in argv)
            or not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file()
            or Path(argv[0]).suffix.lower() in (".cmd", ".bat")
        ):
            raise ValueError
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise ValueError("an explicit absolute credential command JSON argv is required") from None

    acquisitions = 0

    def acquire() -> _Material:
        nonlocal acquisitions
        if max_acquisitions is not None and acquisitions >= max_acquisitions:
            raise ObservationCredentialError("credential acquisition limit exhausted", transient=True)
        acquisitions += 1
        try:
            timeout = 15.0
            if remaining is not None:
                budget = remaining()
                if type(budget) not in (int, float) or not math.isfinite(budget) or budget <= 0:
                    raise ValueError("credential command operation budget exhausted")
                timeout = min(timeout, budget)
            if enclosing_budget is not None:
                timeout = min(timeout, enclosing_budget.execution_deadline - time.monotonic())
                if timeout <= 0:
                    raise ValueError("enclosing credential command budget exhausted")
            limits: _CommandBudget = {}
            if enclosing_budget is not None:
                limits = {"budget": enclosing_budget, "borrow_parent_scope": True}
            result = run_caller_owned(
                list(argv), timeout=timeout, max_stdout_bytes=_MAX_BYTES, max_stderr_bytes=8192,
                **limits,
            )
            if read_admission and (denial := _local_deferral(result)) is not None:
                raise denial
            if result.returncode or len(result.stdout.encode("utf-8")) > _MAX_BYTES:
                raise ValueError
            value = json.loads(result.stdout, object_pairs_hook=_unique)
            if (
                not isinstance(value, dict)
                or set(value) != {"schema", "version", "token", "expires_at", "forge"}
                or value["schema"] != "fleet-manager.forge-credential"
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["forge"], dict)
                or set(value["forge"]) != set(_Forge.__dataclass_fields__)
                or any(not isinstance(part, str) for part in value["forge"].values())
            ):
                raise ValueError
            return _Material(value["token"], value["expires_at"], _Forge(**value["forge"]))
        except (OwnedCleanupError, ObservationAdmissionDeferred):
            raise
        except (OSError, RuntimeError, ValueError, UnicodeError, subprocess.SubprocessError):
            raise ObservationCredentialError(
                "PR observation credential command unavailable", transient=True,
            ) from None

    return with_http_profile(acquire, http_profile, expected_account=expected_account)
