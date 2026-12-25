"""Verify the checker against a trusted Gitea workflow and branch policy."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

from .attribution_recovery_proof import RecoveryRefusal, mapping
from .protocol_base import ProtocolError, ResolvedToken
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig, _INREPO_CANDIDATES

_FILE_LIMIT = 65_536
_PYTHON_STEP = re.compile(
    r'^\s*(?:if\s+!\s+)?(?:python3?|"\$PYTHON")\s+-I\s+([A-Za-z0-9_./-]+)\s*(?:;\s*then)?\s*$'
)


def _validate_path(path: Path) -> None:
    if path.is_absolute() or ".." in path.parts:
        raise RecoveryRefusal("Select repository-relative paths for the required attribution workflow")


def _forge_file(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: Path, ref: str,
) -> bytes:
    file = driver.get_file(
        config.repo, None, path.as_posix(), ref=ref, max_bytes=_FILE_LIMIT + 1,
        config=config, token=token,
    )
    text = file.get("content")
    if not isinstance(text, str) or not text:
        raise RecoveryRefusal("Expected a complete text file from the pinned repository revision")
    content = text.encode("utf-8")
    if len(content) > _FILE_LIMIT:
        raise RecoveryRefusal("Pinned workflow, checker or policy file exceeds recovery limit")
    return content


def _paired_file(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: Path,
    *, head: str, base: str,
) -> bytes:
    try:
        base_bytes = _forge_file(driver, config, token, path, base)
        if head == base or _forge_file(driver, config, token, path, head) == base_bytes:
            return base_bytes
    except (OSError, RuntimeError, ValueError):
        pass
    raise RecoveryRefusal("The PR head and trusted base must contain identical workflow and checker files")


def checker_code(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken,
    *, head: str, base: str, workflow: Path, checker: Path, context: str,
) -> tuple[bytes, str]:
    _validate_path(workflow)
    _validate_path(checker)
    if (
        workflow.parts[:2] != (".gitea", "workflows") or len(workflow.parts) != 3
        or workflow.suffix not in (".yaml", ".yml") or checker.suffix != ".py"
        or re.fullmatch(r"[A-Za-z0-9_./() -]{1,128}", context) is None
    ):
        raise RecoveryRefusal("Expected a Gitea workflow, a Python checker and its exact required status context")
    workflow_bytes = _paired_file(driver, config, token, workflow, head=head, base=base)
    try:
        document = mapping(yaml.load(workflow_bytes, Loader=yaml.BaseLoader))
    except yaml.YAMLError:
        raise RecoveryRefusal("Cannot parse the trusted attribution workflow") from None
    triggers = mapping(document.get("on"))
    types = mapping(triggers.get("pull_request")).get("types")
    if not isinstance(types, list) or "edited" not in types:
        raise RecoveryRefusal("Trusted workflow must explicitly validate pull request description edits")
    status = re.compile(r'"context"\s*:\s*"' + re.escape(context) + r'"')
    matches: list[str] = []
    steps_for_context = 0
    for job in mapping(document.get("jobs")).values():
        steps = mapping(job).get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            run = mapping(step).get("run")
            if not isinstance(run, str) or not status.search(run):
                continue
            steps_for_context += 1
            matches.extend(
                match[1] for line in run.splitlines() if (match := _PYTHON_STEP.fullmatch(line))
            )
    if steps_for_context != 1 or matches != [checker.as_posix()]:
        raise RecoveryRefusal("Checker is not the unique isolated Python entry point for the required CI status")
    return (
        _paired_file(driver, config, token, checker, head=head, base=base),
        hashlib.sha256(workflow_bytes).hexdigest(),
    )


def opening_policy_was_plaintext(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, base: str,
) -> bool:
    for path in _INREPO_CANDIDATES:
        try:
            raw = _forge_file(driver, config, token, path, base)
        except ProtocolError as exc:
            if exc.http_status == 404:
                continue
            return False
        try:
            policy: dict[str, Any] = mapping(yaml.safe_load(raw))
        except yaml.YAMLError:
            return False
        return mapping(policy.get("pr")).get("source_attribution") is True
    return False
