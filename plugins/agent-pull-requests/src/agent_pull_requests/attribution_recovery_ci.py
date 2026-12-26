"""Verify the checker against a trusted Gitea workflow and branch policy."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import yaml

from .attribution_checker_checkout import valid_checker_path
from .attribution_recovery_proof import RecoveryRefusal, mapping
from .protocol_base import ResolvedToken, http_request
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig

_FILE_LIMIT = 65_536
_STATUS_DESCRIPTION = r'"[A-Za-z0-9 .,:_/-]+"'
_GATE = re.compile(
    r'^if[ \t]+![ \t]+(python3?|"\$PYTHON")[ \t]+-I[ \t]+((?!-)[A-Za-z0-9_./-]+)[ \t]*;[ \t]*then\n'
    r'[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]+"failure"[ \t]+'
    + _STATUS_DESCRIPTION + r'\n[ \t]+exit 1\nfi$',
    re.MULTILINE,
)
_STATUS_ENDPOINT = '"https://${GIT_HOST}/api/v1/repos/${REPO}/statuses/${HEAD_SHA}"'
_CORRELATION_EXTRACT = (
    """  local edit\n"""
    """  edit="$(python3 -I -c 'import hashlib, json, os, re; event = json.load(open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8")); body = event["pull_request"]["body"]; previous = (event.get("changes") or {}).get("body", {}).get("from"); ids = re.findall(r"(?m)^<!-- agent-pull-requests:attribution-recovery edit=([0-9a-f]{64}) -->$", body); print(ids[0] + ":" + hashlib.sha256(previous.encode()).hexdigest() if event.get("action") == "edited" and isinstance(previous, str) and previous != body and len(ids) == 1 else "")')"\n"""
)
_STATUS_ENV = {
    "REPO": "${{ github.repository }}",
    "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
}
_JOB_FIELDS = {"name", "runs-on", "steps", "env", "permissions", "defaults"}
_STEP_FIELDS = {"name", "id", "run", "env", "shell"}
_RUNNER_LABEL = re.compile(r"[A-Za-z0-9_.-]+")
_CHECKOUT = (
    'cd "$WORK"\n'
    'git fetch --filter=tree:0 --no-tags origin "$BASE_SHA" "$HEAD_SHA"\n'
    'git checkout --detach "$HEAD_SHA"\n'
    'test "$(git rev-parse HEAD)" = "$HEAD_SHA"\n'
)
_SETUP = re.compile(
    r"^set -euo pipefail\n"
    r'''WORK="\$\(mktemp -d\)"(?:; trap 'rm -rf "\$WORK"' EXIT)?\n'''
    r"(?:git config --global --add safe.directory '\*'\n)?"
    r"git clone --filter=tree:0 --no-checkout --single-branch --no-tags --branch [a-zA-Z0-9._/-]+ [ \t]*\\\n"
    r'''[ \t]+"https://x-access-token:\$\{GH_TOKEN\}@\$\{GIT_HOST\}/\$\{REPO\}\.git" "\$WORK"\n'''
    + re.escape(_CHECKOUT)
    + r'''(?:test "\$\(git rev-parse --is-shallow-repository\)" = false\n)?'''
    r'''(?:git merge-base "\$BASE_SHA" "\$HEAD_SHA" >/dev/null\n)?'''
    r"(?:PYTHON=python3\n)?"
    r'''(?:command -v "\$PYTHON" >/dev/null 2>&1 \|\| PYTHON=python\n)?$'''
)


class _WorkflowLoader(yaml.BaseLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        data = super().construct_mapping(node, deep=deep)
        if len(data) != len(node.value):
            raise yaml.YAMLError("Duplicate workflow key")
        return data


def _validate_path(path: Path) -> None:
    if path.is_absolute() or ".." in path.parts:
        raise RecoveryRefusal("Select repository-relative paths for the required attribution workflow")


def _forge_file(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: Path, ref: str,
) -> bytes:
    endpoint = driver._api(config, f"{driver._repo_path(config.repo)}/raw/{quote(path.as_posix(), safe='/')}"
                           f"?ref={quote(ref, safe='')}")
    status, content, headers = http_request(
        "GET", endpoint, headers=driver._headers(token, accept="application/octet-stream"),
        max_bytes=_FILE_LIMIT + 1,
    )
    if status != 200 or headers.get("x-gitea-object-type") != "file" or not 0 < len(content) <= _FILE_LIMIT:
        raise RecoveryRefusal("Expected a bounded regular file at both pinned repository revisions")
    return content


def _paired_file(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken, path: Path,
    *, head: str, base: str,
) -> bytes:
    try:
        base_bytes = _forge_file(driver, config, token, path, base)
        if head == base or _forge_file(driver, config, token, path, head) == base_bytes:
            return base_bytes
    except RecoveryRefusal:
        raise
    except (OSError, RuntimeError, ValueError):
        pass
    raise RecoveryRefusal("The PR head and trusted base must contain identical workflow and checker files")


def _working_directory_override(data: dict[str, object]) -> bool:
    return "working-directory" in data or "working-directory" in mapping(mapping(data.get("defaults")).get("run"))


def _effective_shell(document: dict[str, object], job: dict[str, object], step: dict[str, object]) -> object:
    defaults = {
        **mapping(mapping(document.get("defaults")).get("run")),
        **mapping(mapping(job.get("defaults")).get("run")),
    }
    return step.get("shell", defaults.get("shell"))


def _modeled_runner(value: object) -> bool:
    labels = value if isinstance(value, list) else [value]
    return bool(labels) and all(isinstance(label, str) and _RUNNER_LABEL.fullmatch(label) for label in labels)


def _modeled_defaults(layer: dict[str, object]) -> bool:
    if "defaults" not in layer:
        return True
    defaults = layer["defaults"]
    if not isinstance(defaults, dict) or defaults.keys() != {"run"}:
        return False
    run = defaults["run"]
    return isinstance(run, dict) and run.keys() == {"shell"} and run["shell"] == "bash"


def _declared_status_writable(document: dict[str, object], job: dict[str, object]) -> bool:
    # An explicit denial is authoritative; a positive or missing declaration
    # is not evidence of effective instance/organization/repository policy.
    if "permissions" not in document and "permissions" not in job:
        return True
    declared = job.get("permissions", document.get("permissions"))
    scopes = mapping(declared)
    return declared == "write-all" or scopes.get("code", scopes.get("contents")) == "write"


def _drop_comments(text: str) -> str:
    lines: list[str] = []
    continued = False
    for line in text.splitlines():
        if continued or (line.strip() and not line.lstrip().startswith("#")):
            lines.append(line + "\n")
        continued = line.endswith("\\")
    return "".join(lines)


def _posts_success_after_gate(tail: str, function: str) -> bool:
    return bool(re.fullmatch(
        re.escape(function) + r' "success" ' + _STATUS_DESCRIPTION + "\n",
        _drop_comments(tail),
    ))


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
    setup = _drop_comments(before[:functions[0].start()])
    if not _SETUP.fullmatch(setup) or _drop_comments(before[functions[0].end():]):
        return None
    status_body = functions[0]["body"]
    for description in ("desc", "description"):
        setup_line = f'  local state="$1" {description}="$2"\n'
        correlated = (
            setup_line + _CORRELATION_EXTRACT
            + f'  if [ -n "$edit" ]; then {description}="attribution-recovery:$edit"; fi\n'
        )
        status_body = status_body.replace(correlated, setup_line, 1)
    if '-H "Authorization: token ${GH_TOKEN}"' not in status_body or (
        '-H "Content-Type: application/json"' not in status_body
    ):
        return None
    # This supported step explicitly posts failure on the checker's nonzero exit.
    # The status flag comes from the same function's first argument.
    if not re.fullmatch(
        r'''[ \t]+local state="\$1" (?P<desc>desc|description)="\$2"\n'''
        r'''[ \t]+curl -fsS -X POST[ \t]*\\\n[ \t]+''' + re.escape(_STATUS_ENDPOINT)
        + r'''[ \t]*\\\n(?:[ \t]+-H "[A-Za-z0-9 ${}:_/-]+"[ \t]*\\\n)*'''
        r'''[ \t]+-d "\$\(printf '\{"state":"%s","context":"''' + re.escape(context)
        + r'''","description":"%s"(?P<target>,"target_url":"%s")?}'(?:[ \t]+|[ \t]*\\\n[ \t]*)'''
        r'''"\$state" "\$(?P=desc)"(?(target) "\$RUN_URL")\)"(?:[ \t]*\\\n[ \t]+>/dev/null)?\n''',
        status_body,
    ):
        return None
    if re.search(r"\b(?:GIT_HOST|REPO|BASE_SHA|HEAD_SHA)=", run):
        return None
    if gate[1] == '"$PYTHON"' and 'PYTHON=python3' not in setup.splitlines():
        return None
    if not _posts_success_after_gate(run[gate.end():], gate[3]):
        return None
    return gate[2]


def checker_code(
    driver: GiteaProtocolDriver, config: ResolvedRepoConfig, token: ResolvedToken,
    *, head: str, base: str, workflow: Path, checker: Path, context: str,
) -> tuple[bytes, str]:
    _validate_path(workflow)
    if not valid_checker_path(checker):
        raise RecoveryRefusal("Invalid repository-relative checker path; it must not begin with '-'")
    if (
        workflow.parts[:2] != (".gitea", "workflows") or len(workflow.parts) != 3
        or workflow.suffix not in (".yaml", ".yml") or checker.suffix != ".py"
        or re.fullmatch(r"[A-Za-z0-9_./() -]{1,128}", context) is None
    ):
        raise RecoveryRefusal("Expected a Gitea workflow, a Python checker and its exact required status context")
    workflow_bytes = _paired_file(driver, config, token, workflow, head=head, base=base)
    try:
        document = mapping(yaml.load(workflow_bytes, Loader=_WorkflowLoader))
    except yaml.YAMLError:
        raise RecoveryRefusal("Cannot parse the trusted attribution workflow") from None
    triggers = mapping(document.get("on"))
    trigger = mapping(triggers.get("pull_request"))
    types, branches = trigger.get("types"), trigger.get("branches")
    if (
        not isinstance(types, list) or "edited" not in types
        or (branches is not None and branches != [config.default_branch])
        or "branches-ignore" in trigger
    ):
        raise RecoveryRefusal("Trusted workflow must explicitly validate pull request description edits")
    if "paths" in trigger or "paths-ignore" in trigger:
        raise RecoveryRefusal("Required attribution workflow cannot filter description edits by changed paths")
    jobs = mapping(document.get("jobs"))
    if len(jobs) != 1:
        raise RecoveryRefusal("Required attribution workflow must use exactly one job")
    job = mapping(next(iter(jobs.values())))
    steps = job.get("steps")
    if not isinstance(steps, list) or len(steps) != 1:
        raise RecoveryRefusal("Required attribution workflow must use exactly one checker/publisher step")
    step = mapping(steps[0])
    layers = (document, job, step)
    if any(_working_directory_override(layer) for layer in layers):
        raise RecoveryRefusal("Required attribution workflow has a working-directory override")
    if "strategy" in job:
        raise RecoveryRefusal("Required attribution workflow must use a single job without a strategy")
    if "needs" in job or any(key in layer for layer in (job, step) for key in ("if", "continue-on-error")):
        raise RecoveryRefusal("Required attribution workflow has a conditional or non-blocking checker")
    if (
        job.keys() - _JOB_FIELDS or step.keys() - _STEP_FIELDS
        or not _modeled_runner(job.get("runs-on"))
        or not all(_modeled_defaults(layer) for layer in (document, job))
    ):
        raise RecoveryRefusal("Required attribution workflow uses an unsupported job or step shape")
    if _effective_shell(document, job, step) != "bash":
        raise RecoveryRefusal("Required attribution workflow must use the supported Bash checkout step")
    if not _declared_status_writable(document, job):
        raise RecoveryRefusal("Required attribution workflow explicitly lacks code write permission")
    endpoint = urlsplit(config.api_base)
    trusted_env = {**_STATUS_ENV, "GIT_HOST": endpoint.netloc + endpoint.path.rstrip("/")}
    bindings: dict[str, str] = {}
    for layer in layers:
        env = layer.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                            for key, value in env.items()):
            raise RecoveryRefusal("Required attribution workflow declares unsupported checker inputs")
        bindings.update(env)
    if any(bindings.get(key) != value for key, value in trusted_env.items()):
        raise RecoveryRefusal("Required status is not bound to the configured repository and edited PR head")
    opaque = {
        "GH_TOKEN": "${{ github.token }}",
        "RUN_URL": "${{ github.server_url }}${{ github.repository }}/actions/runs/${{ github.run_id }}",
    }
    legacy_url = "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    if bindings.get("RUN_URL") == legacy_url:
        # Its noncanonical URL cannot be used to correlate an edit.
        opaque["RUN_URL"] = legacy_url
    run = step.get("run")
    if isinstance(run, str) and "$RUN_URL" in run and bindings.get("RUN_URL") != opaque["RUN_URL"]:
        raise RecoveryRefusal("Required attribution status publisher lacks the supported RUN_URL binding")
    if bindings.get("GH_TOKEN") != opaque["GH_TOKEN"] or any(
        key not in trusted_env and opaque.get(key) != value for key, value in bindings.items()
    ):
        raise RecoveryRefusal("Required attribution workflow declares unsupported checker inputs")
    if not isinstance(run, str) or _checker_for_status(run, context) != checker.as_posix():
        raise RecoveryRefusal("Checker is not the unique isolated Python failure gate for the required CI status")
    return (
        _paired_file(driver, config, token, checker, head=head, base=base),
        hashlib.sha256(workflow_bytes).hexdigest(),
    )
