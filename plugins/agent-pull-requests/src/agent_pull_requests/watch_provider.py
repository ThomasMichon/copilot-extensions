"""Bounded native snapshot bridge; provider policy remains owned by Worktrees."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError

from .native_command import run_observation_command as run_command
from .watch_contract import PRSnapshot

NATIVE_SNAPSHOTS = "native_snapshots/v1"
CONTINUOUS_NOTIFICATIONS = "continuous_notifications/v1"
NATIVE_TARGET_MATCH = "native_target_match/v1"
NATIVE_CAPABILITIES = (NATIVE_SNAPSHOTS, CONTINUOUS_NOTIFICATIONS, NATIVE_TARGET_MATCH)
_TARGET_MISMATCH = "native target does not match expected provider scope"
NATIVE_SNAPSHOT_TIMEOUT = 60.0
_MAX_SNAPSHOT_BYTES = 1_048_576
_FINGERPRINTS = ("votes", "approvals", "discussions", "policies", "gates")


def target_id(snapshot: PRSnapshot) -> str:
    """Bind observation to its provider endpoint, repository and PR, not a short slug."""
    value = snapshot.native_snapshot or {}
    observation = snapshot.observation or {}
    identity = [
        snapshot.provider, value.get("api_base", observation.get("api_base", "")).rstrip("/"),
        value.get("repo"), value.get("pr"),
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def validate_expected_target_id(value: object) -> str:
    """Require the lowercase SHA-256 form produced by :func:`target_id`."""
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid expected target identity")
    return value


def check_expected_target(payload: dict[str, Any], native_target: str) -> str | None:
    """Return why a registration must be refused for its expected target, if it must."""
    if "expected_target_id" not in payload:
        return None
    if not native_target:
        return "expected target identity requires a native worktrees command"
    try:
        expected = validate_expected_target_id(payload["expected_target_id"])
    except ValueError as exc:
        return str(exc)
    return None if expected == native_target else _TARGET_MISMATCH


def qualify_native_target(
    payload: dict[str, Any],
    native_fetch: Callable[[str, int, str], PRSnapshot] | None,
    target_matches: Callable[[str, int, str, str], bool] | None = None,
) -> dict[str, Any]:
    """Compare a caller's target with this owner's own read; never registers or persists."""
    try:
        repo, number = payload.get("repo"), payload.get("number")
        if not isinstance(repo, str) or not repo.strip() or type(number) is not int or number <= 0:
            raise ValueError("repo and positive number are required")
        command = command_path(payload.get("worktrees_command"))
        expected = validate_expected_target_id(payload.get("expected_target_id"))
        if native_fetch is None:
            return {"matched": False, "error": "native snapshot capability is unavailable"}
        snap = native_fetch(repo, number, command)
        value = snap.native_snapshot or {}
        observation = snap.observation or {}
        # Exactly the endpoint target_id() binds: a present top-level api_base wins, even if empty.
        raw_base = value["api_base"] if "api_base" in value else observation.get("api_base")
        if (
            snap.provider != "azure-devops"
            or snap.observation is None and not (snap.merged or snap.closed_unmerged)
            or not isinstance(raw_base, str) or not raw_base.strip()
        ):
            return {"matched": False, "error": "native ADO observation capability is unavailable"}
        actual = target_id(snap)
        matched = actual == expected
        # An existing binding for this key would refuse the later registration.
        conflicting = (
            matched and target_matches is not None
            and not target_matches(repo, number, command, actual)
        )
    except Exception:
        return {"matched": False, "error": "native target qualification is unavailable"}
    error = (
        "native target changed; cancel the prior binding explicitly" if conflicting
        else None if matched else _TARGET_MISMATCH
    )
    return {
        "matched": error is None, "target_id": actual, "protocol": NATIVE_TARGET_MATCH,
        **({} if error is None else {"error": error}),
    }


def _run_native(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return run_command(argv, timeout=NATIVE_SNAPSHOT_TIMEOUT)


def command_path(value: object) -> str:
    """Require the caller's attributable executable, never a PATH substitute."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("an absolute worktrees command is required")
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("the worktrees command is unavailable")
    return str(path)


def decode_snapshot(data: object, repo: str, number: int) -> PRSnapshot:
    """Validate the versioned native envelope without evaluating provider rules."""
    if (
        not isinstance(data, dict)
        or data.get("schema") != "agent-worktrees.pr-snapshot"
        or type(data.get("version")) is not int or data["version"] != 1
        or data.get("repo") != repo
        or type(data.get("pr")) is not int or data["pr"] != number
        or data.get("pr_state") not in ("open", "closed")
        or type(data.get("merged")) is not bool
        or data.get("mergeable") is not None and type(data["mergeable"]) is not bool
        or any(not isinstance(data.get(field), str) for field in (
            "provider", "head_sha", "base_ref", "checks_state", "title",
        ))
        or type(data.get("draft")) is not bool
    ):
        raise ValueError("invalid native snapshot envelope")
    observation = data.get("observation")
    if "reviews" in data and (
        not isinstance(data["reviews"], list)
        or any(not isinstance(review, dict) for review in data["reviews"])
    ):
        raise ValueError("invalid native snapshot reviews")
    if (
        any(name in data and not isinstance(data[name], str)
            for name in ("api_base", "endpoint", "author", "cursor"))
        or "checks_complete" in data and data["checks_complete"] is not None
        and type(data["checks_complete"]) is not bool
        or "reviews_complete" in data and data["reviews_complete"] is not None
        and type(data["reviews_complete"]) is not bool
        or "updated_at" in data and not isinstance(data["updated_at"], str)
        or "check_failures" in data and (
            not isinstance(data["check_failures"], list)
            or any(not isinstance(failure, dict) for failure in data["check_failures"])
        )
        or "check_failures_omitted" in data and (
            type(data["check_failures_omitted"]) is not int or data["check_failures_omitted"] < 0
        )
        or "superseded_check_failures" in data and (
            not isinstance(data["superseded_check_failures"], list)
            or any(not isinstance(failure, dict) for failure in data["superseded_check_failures"])
        )
        or "superseded_check_failures_omitted" in data and (
            type(data["superseded_check_failures_omitted"]) is not int
            or data["superseded_check_failures_omitted"] < 0
        )
    ):
        raise ValueError("invalid native snapshot details")
    if "base_sha" in data and (
        not isinstance(data["base_sha"], str)
        or data["base_sha"] and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", data["base_sha"]) is None
    ):
        raise ValueError("invalid native snapshot target identity")
    if "commit_shas" in data and data["commit_shas"] is not None:
        commits = data["commit_shas"]
        if (
            not isinstance(commits, list) or not 1 <= len(commits) <= 250
            or any(
                not isinstance(oid, str)
                or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid) is None
                for oid in commits
            )
            or len(set(commits)) != len(commits)
        ):
            raise ValueError("invalid native snapshot commit history")
    if observation is not None:
        if (
            not isinstance(observation, dict)
            or observation.get("schema") != "agent-worktrees.pr-observation"
            or type(observation.get("version")) is not int or observation["version"] != 1
            or observation.get("repo") != repo
            or type(observation.get("number")) is not int or observation["number"] != number
            or observation.get("provider") != data["provider"]
            or observation.get("head_sha") != data["head_sha"]
            or type(observation.get("complete")) is not bool
            or not isinstance(observation.get("fingerprints"), dict)
            or any(
                not isinstance(observation["fingerprints"].get(field), str)
                or not observation["fingerprints"][field]
                for field in _FINGERPRINTS
            )
            or any(not isinstance(observation.get(field), list) for field in (
                "votes", "approval_events", "discussions", "policies", "gates", "errors",
            ))
        ):
            raise ValueError("invalid native snapshot observation")
    try:
        encoded = json.dumps(data, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("invalid native snapshot JSON") from None
    if len(encoded.encode("utf-8")) > _MAX_SNAPSHOT_BYTES:
        raise ValueError("native snapshot exceeds its size budget")
    mergeable = data["mergeable"]
    return PRSnapshot(
        pr_state=data["pr_state"], merged=data["merged"], head_sha=data["head_sha"],
        mergeable="" if mergeable is None else ("MERGEABLE" if mergeable else "CONFLICTING"),
        checks_state=data["checks_state"], provider=data["provider"],
        observation=copy.deepcopy(observation),
        native_snapshot={
            field: copy.deepcopy(data[field])
            for field in (
                "schema", "version", "repo", "pr", "provider", "pr_state", "merged",
                "head_sha", "base_ref", "base_sha", "mergeable", "checks_state", "title", "draft",
                "observation",
                "reviews",
                "api_base", "endpoint", "author", "cursor", "checks_complete", "check_failures",
                "check_failures_omitted", "superseded_check_failures",
                "superseded_check_failures_omitted",
                "reviews_complete", "updated_at", "commit_shas",
            ) if field in data
        },
    )


def fetch_snapshot(
    repo: str, number: int, command: str, *, prefix: list[str] | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    credential_command: list[str] | None = None,
    config_file: str | None = None,
    read_admission: bool = False,
) -> PRSnapshot:
    """Perform exactly one native configured read; never start another waiter."""
    if prefix is None:
        launch = [command_path(command)]
    else:
        if not prefix or any(not isinstance(argument, str) or not argument for argument in prefix):
            raise ValueError("invalid attributed native peer prefix")
        command_path(prefix[0])
        launch = list(prefix)
    if not repo or any(character in repo for character in "\0\r\n&|<>^%!"):
        raise ValueError("invalid native repository target")
    credential_arguments = []
    if credential_command is not None:
        if Path(launch[0]).suffix.lower() in (".cmd", ".bat"):
            raise ValueError("credential-backed snapshots require a native executable/interpreter prefix")
        if (
            not isinstance(credential_command, list) or not 1 <= len(credential_command) <= 64
            or any(not isinstance(argument, str) or not argument or "\0" in argument
                   for argument in credential_command)
        ):
            raise ValueError("invalid credential command argv")
        command_path(credential_command[0])
        serialized = json.dumps(credential_command)
        if len(serialized.encode("utf-8")) > 16384:
            raise ValueError("credential command argv exceeds its budget")
        credential_arguments = ["--credential-command", serialized]
    try:
        configuration = []
        if config_file is not None:
            if not isinstance(config_file, str) or not Path(config_file).is_absolute():
                raise ValueError("native snapshot requires an absolute selected configuration")
            configuration = ["--config", config_file]
        result = (runner or _run_native)(
            [*launch, "pr-watch", "snapshot", repo, str(number), "--json",
             *(["--read-admission"] if read_admission else []),
             *credential_arguments, *configuration],
        )
        if (
            read_admission and result.returncode == 3 and not result.stderr
            and len(result.stdout) <= 2048
        ):
            from .read_allowance import NativeAdmissionDeferred, decode_decision
            refusal = decode_decision(json.loads(result.stdout))
            if refusal is not None:
                raise NativeAdmissionDeferred(refusal)
        if result.returncode or len(result.stdout.encode("utf-8")) > _MAX_SNAPSHOT_BYTES:
            raise ValueError("native snapshot command failed or exceeded its budget")
        return decode_snapshot(json.loads(result.stdout), repo, number)
    except OwnedCleanupError:
        raise
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError):
        raise ValueError("native snapshot command is unavailable or incompatible") from None
