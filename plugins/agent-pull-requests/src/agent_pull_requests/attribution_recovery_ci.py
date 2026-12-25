"""Verify the checker against a trusted Gitea workflow and branch policy."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .attribution_recovery_proof import RecoveryRefusal, mapping
from .protocol_base import ResolvedToken
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig

_FILE_LIMIT = 65_536
_GATE = re.compile(
    r'^if\s+!\s+(python3?|"\$PYTHON")\s+-I\s+([A-Za-z0-9_./-]+)\s*;\s*then\n'
    r'[ \t]+([A-Za-z_][A-Za-z0-9_]*)\s+"failure"\s+"[^"\n]+"\n[ \t]+exit 1\nfi$',
    re.MULTILINE,
)
_STATUS_ENDPOINT = '"https://${GIT_HOST}/api/v1/repos/${REPO}/statuses/${HEAD_SHA}"'
_STATUS_ENV = {
    "REPO": "${{ github.repository }}",
    "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
}
_CHECKOUT = (
    'cd "$WORK"\n'
    'git fetch --filter=tree:0 --no-tags origin "$BASE_SHA" "$HEAD_SHA"\n'
    'git checkout --detach "$HEAD_SHA"\n'
    'test "$(git rev-parse HEAD)" = "$HEAD_SHA"\n'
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


def _working_directory_override(data: dict[str, object]) -> bool:
    return "working-directory" in data or "working-directory" in mapping(mapping(data.get("defaults")).get("run"))


def _checker_for_status(run: str, context: str) -> str | None:
    gates = list(_GATE.finditer(run))
    if len(gates) != 1:
        return None
    gate = gates[0]
    before = run[:gate.start()]
    functions = list(re.finditer(
        r"^" + re.escape(gate[3]) + r"\(\) \{\n(?P<body>(?:[ \t].*\n)+)\}", before, re.MULTILINE,
    ))
    if len(functions) != 1:
        return None
    status_body = functions[0]["body"]
    # This supported step explicitly posts failure on the checker's nonzero exit.
    # The status flag comes from the same function's first argument.
    if not re.search(
        r'''local state="\$1"[^\n]*\n[ \t]+curl -fsS -X POST[ \t]*\\\n'''
        r"[ \t]+" + re.escape(_STATUS_ENDPOINT) + r'''[ \t]*\\\n[\s\S]*?'''
        r'''-d "\$\(printf '\{"state":"%s","context":"'''
        + re.escape(context) + r'''".*?}'(?:[ \t]*\\\n)?\s+"\$state"''',
        status_body,
    ):
        return None
    if re.search(r"\b(?:GIT_HOST|REPO|BASE_SHA|HEAD_SHA)=", run):
        return None
    if gate[1] == '"$PYTHON"' and 'PYTHON=python3' not in before.splitlines():
        return None
    cd_commands = re.findall(r"^[ \t]*cd[ \t]+(.*)$", before, re.MULTILINE)
    if (
        cd_commands != ['"$WORK"'] or before.count(_CHECKOUT) != 1
        or re.search(r"^\s*git\s+(?:checkout|switch|reset|restore|read-tree|worktree)\b",
                     before.split(_CHECKOUT, 1)[1], re.MULTILINE)
    ):
        return None
    return gate[2]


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
    trigger = mapping(triggers.get("pull_request"))
    types, branches = trigger.get("types"), trigger.get("branches")
    if (
        not isinstance(types, list) or "edited" not in types
        or (branches is not None and (not isinstance(branches, list) or config.default_branch not in branches))
        or "branches-ignore" in trigger
    ):
        raise RecoveryRefusal("Trusted workflow must explicitly validate pull request description edits")
    if "paths" in trigger or "paths-ignore" in trigger:
        raise RecoveryRefusal("Required attribution workflow cannot filter description edits by changed paths")
    status = re.compile(r'"context"\s*:\s*"' + re.escape(context) + r'"')
    matches: list[str | None] = []
    for data in mapping(document.get("jobs")).values():
        job = mapping(data)
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for value in steps:
            step = mapping(value)
            run = step.get("run")
            if not isinstance(run, str) or not status.search(run):
                continue
            if any(_working_directory_override(layer) for layer in (document, job, step)):
                raise RecoveryRefusal("Required attribution workflow has a working-directory override")
            if any(key in layer for layer in (job, step) for key in ("if", "continue-on-error")):
                raise RecoveryRefusal("Required attribution workflow has a conditional or non-blocking checker")
            endpoint = urlsplit(config.api_base)
            trusted_env = {**_STATUS_ENV, "GIT_HOST": endpoint.netloc + endpoint.path.rstrip("/")}
            bindings = {**mapping(document.get("env")), **mapping(job.get("env")), **mapping(step.get("env"))}
            if any(bindings.get(key) != value for key, value in trusted_env.items()):
                raise RecoveryRefusal("Required status is not bound to the configured repository and edited PR head")
            matches.append(_checker_for_status(run, context))
    if matches != [checker.as_posix()]:
        raise RecoveryRefusal("Checker is not the unique isolated Python failure gate for the required CI status")
    return (
        _paired_file(driver, config, token, checker, head=head, base=base),
        hashlib.sha256(workflow_bytes).hexdigest(),
    )
