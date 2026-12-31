"""Fail-closed GitHub peer selection and strict account-enforcement helpers.

Verifies the ``agent-worktrees.repos-gh`` version-1 capability descriptor
(``agent_worktrees/repos-gh-v1.json``) in the exact immutable runtime slot
that will be executed before issuing ``repos gh --require-account``.
Legacy runtimes without that descriptor and ambient-auth diagnostics are
refused rather than falling back to ambient authentication.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .github_contract import (
    PR_URL_NUMBER_RE,
    STATUS_QUERY,
    WATCH_QUERY,
    parse_repo_slug,
)
from .watch_contract import PRSnapshot

if TYPE_CHECKING:
    from .watch_invocation import WatchInvocation

_MERGE_METHOD_FLAGS = {"merge": "--merge", "squash": "--squash", "rebase": "--rebase"}

REPOS_GH_CONTRACT = "agent-worktrees.repos-gh"
REPOS_GH_VERSION = 1
REPOS_GH_CAPABILITY = "require-account"
_MAX_DESCRIPTOR_BYTES = 65_536
_AMBIENT_AUTH_MARKER = "using ambient auth"
_UNSUPPORTED_MESSAGE = (
    "selected agent-worktrees runtime does not advertise strict GitHub account "
    "enforcement (repos-gh-v1 require-account); refusing ambient authentication"
)
_AMBIENT_REFUSAL_MESSAGE = (
    "agent-worktrees fell back to ambient GitHub authentication; refusing to continue"
)
_GIT_SELECTOR_ENV_VARS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
})


def has_require_account_descriptor(slot: Path) -> bool:
    """Return True iff *slot* packages a valid repos-gh-v1 ``require-account`` descriptor."""
    try:
        if not slot.is_dir() or slot.is_symlink():
            return False
        slot_root = slot.resolve(strict=True)
        if os.name == "nt":
            paths = [slot / "Lib" / "site-packages" / "agent_worktrees" / "repos-gh-v1.json"]
            paths = [path for path in paths if path.exists() or path.is_symlink()]
        else:
            paths = list(slot.glob("lib/python*/site-packages/agent_worktrees/repos-gh-v1.json"))
        if len(paths) != 1:
            return False
        descriptor = paths[0]
        if descriptor.is_symlink() or not descriptor.is_file():
            return False
        resolved = descriptor.resolve(strict=True)
        if not resolved.is_relative_to(slot_root):
            return False
        if resolved.stat().st_size > _MAX_DESCRIPTOR_BYTES:
            return False
        value = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(value, dict)
        and value.get("contract") == REPOS_GH_CONTRACT
        and type(value.get("version")) is int
        and value["version"] == REPOS_GH_VERSION
        and isinstance(value.get("capabilities"), list)
        and REPOS_GH_CAPABILITY in value["capabilities"]
    )


def _venv_slot_for_command(command: Path) -> tuple[Path, Path] | None:
    """Return ``(slot, python)`` if *command* (following symlinks) lives in a venv."""
    try:
        resolved = command.resolve(strict=True)
        if resolved.parent.name not in ("bin", "Scripts"):
            return None
        slot = resolved.parent.parent
        if slot.is_symlink() or not (slot / "pyvenv.cfg").is_file():
            return None
        scripts_dir = slot / ("Scripts" if os.name == "nt" else "bin")
        python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
        if not python.is_file():
            return None
        if python.parent.resolve(strict=True) != scripts_dir.resolve(strict=True):
            return None
    except OSError:
        return None
    return slot, python


def _state_home() -> Path:
    override = os.environ.get("AGENT_HOME")
    if override:
        return Path(override)
    variable = "USERPROFILE" if os.name == "nt" else "HOME"
    raw = os.environ.get(variable)
    return Path(raw) if raw else Path.home()


def _install_footprint(home: Path) -> str | None:
    """Return ``'new'``, ``'legacy'``, or ``None`` if the selector is invalid/unreadable."""
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        info = selector.lstat()
    except FileNotFoundError:
        return "legacy"
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_size > 64
    ):
        return None
    try:
        raw = selector.read_bytes()
    except OSError:
        return None
    if raw in (b"new", b"new\n", b"new\r\n"):
        return "new"
    if raw in (b"legacy", b"legacy\n", b"legacy\r\n"):
        return "legacy"
    return None


def _standalone_legacy_slot() -> tuple[Path, Path] | None:
    """Locate the active standalone ``agent-worktrees`` slot for the selected footprint."""
    home = _state_home()
    footprint = _install_footprint(home)
    if footprint is None:
        return None
    root = (
        home / ".copilot-extensions" / "apps" / "agent-worktrees"
        if footprint == "new"
        else home / ".agent-worktrees"
    )
    marker = root / "current-version"
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        version = marker.read_text(encoding="utf-8").strip()
        if (
            not version
            or version in (".", "..")
            or "/" in version
            or "\\" in version
            or any(ord(ch) < 32 for ch in version)
        ):
            return None
        versions = root / "versions"
        slot = versions / version
        if slot.is_symlink() or not slot.is_dir():
            return None
        if not slot.resolve(strict=True).is_relative_to(versions.resolve(strict=True)):
            return None
        venv_root = slot / ".venv" if (slot / ".venv" / "pyvenv.cfg").is_file() else slot
        if venv_root.is_symlink() or not (venv_root / "pyvenv.cfg").is_file():
            return None
        scripts_dir = venv_root / ("Scripts" if os.name == "nt" else "bin")
        python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
        if not python.is_file():
            return None
        if python.parent.resolve(strict=True) != scripts_dir.resolve(strict=True):
            return None
    except OSError:
        return None
    return venv_root, python


def _load_snapshot_peer_launcher(invocation: WatchInvocation) -> Any:
    from .watch_invocation import _snapshot_peer_launcher

    path = (
        Path(invocation.installation.evidence()["snapshotsRoot"])
        / invocation.runtime.snapshot_id / "src" / "agent_pull_requests" / "_peer_launch.py"
    )
    return _snapshot_peer_launcher(path)


def _resolve_governed_prefix(invocation: WatchInvocation) -> list[str]:
    from .watch_installation import PLUGIN_ID

    invocation.require_current()
    peer_launch = _load_snapshot_peer_launcher(invocation)
    owner_root = invocation.installation.plugin_root
    raw_context = str(invocation.installation.receipt)
    try:
        pinned = peer_launch.pinned_launch_prefix(
            PLUGIN_ID, owner_root, raw_context, "agent-worktrees",
        )
        prefix, peer_python = cast(tuple[list[str], Path], pinned)
    except Exception as exc:
        raise RuntimeError(f"{_UNSUPPORTED_MESSAGE}: {exc}") from exc
    if not has_require_account_descriptor(peer_python.parent.parent):
        raise RuntimeError(_UNSUPPORTED_MESSAGE)
    return prefix if "-B" in prefix[1:3] else [prefix[0], "-B", *prefix[1:]]


def resolve_strict_github_prefix(
    *,
    invocation: WatchInvocation | None,
    command_resolver: Callable[[], str],
) -> list[str]:
    """Return an isolated ``agent-worktrees`` prefix proven to support ``--require-account``."""
    if invocation is not None:
        return _resolve_governed_prefix(invocation)
    command = command_resolver()
    venv_info = _venv_slot_for_command(Path(command))
    if venv_info is not None:
        slot, slot_python = venv_info
        if not has_require_account_descriptor(slot):
            raise RuntimeError(_UNSUPPORTED_MESSAGE)
        return [str(slot_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees"]
    legacy = _standalone_legacy_slot()
    if legacy is not None:
        legacy_slot, slot_python = legacy
        if not has_require_account_descriptor(legacy_slot):
            raise RuntimeError(_UNSUPPORTED_MESSAGE)
        return [str(slot_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees"]
    raise RuntimeError(_UNSUPPORTED_MESSAGE)


def claimant_subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Strip inherited Git repository selectors so ``--claimant-dir`` stays authoritative."""
    source = os.environ if base is None else base
    return {
        key: value
        for key, value in source.items()
        if key.upper() not in _GIT_SELECTOR_ENV_VARS
    }


def reject_ambient_auth_diagnostic(text: str) -> None:
    """Refuse any diagnostic text indicating ambient GitHub authentication was used."""
    if _AMBIENT_AUTH_MARKER in text.casefold():
        raise RuntimeError(_AMBIENT_REFUSAL_MESSAGE)


def clean_gh_text(stdout: str, *, stderr: str = "") -> str:
    """Return trimmed plain-text gh output after refusing ambient-auth diagnostics."""
    reject_ambient_auth_diagnostic(stdout)
    reject_ambient_auth_diagnostic(stderr)
    return stdout.strip()


def parse_gh_json(stdout: str, *, stderr: str = "") -> dict[str, Any]:
    """Parse JSON from strict ``repos gh --require-account`` output, refusing ambient auth.

    Inspects only stderr and out-of-band stdout text outside the JSON payload so
    legitimate PR titles/bodies containing ``using ambient auth`` are accepted.
    """
    reject_ambient_auth_diagnostic(stderr)
    stripped = stdout.strip()
    try:
        return cast(dict[str, Any], json.loads(stripped))
    except json.JSONDecodeError:
        pass
    for marker in ("{", "["):
        idx = stripped.rfind(marker)
        while idx != -1:
            candidate = stripped[idx:]
            try:
                parsed = cast(dict[str, Any], json.loads(candidate))
            except json.JSONDecodeError:
                idx = stripped.rfind(marker, 0, idx)
                continue
            reject_ambient_auth_diagnostic(stripped[:idx])
            return parsed
    reject_ambient_auth_diagnostic(stdout)
    raise RuntimeError(
        "agent-worktrees repos gh returned non-JSON output: " + stripped[:200]
    )


def validate_claimant_dir(raw: str) -> Path:
    """Validate an explicit ``--claimant-dir`` path before any PR mutation."""
    if not raw or not raw.strip() or any(ord(ch) < 32 for ch in raw):
        raise ValueError("--claimant-dir must be an absolute path to an existing worktree directory")
    path = Path(raw)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError(
            f"--claimant-dir must be an absolute path to an existing directory: {raw!r}"
        )
    return path


def graphql_pr_args(repo: str, number: int, query: str) -> list[str]:
    owner, name = parse_repo_slug(repo)
    return [
        "api", "graphql", "-F", f"owner={owner}", "-F", f"name={name}",
        "-F", f"number={number}", "-f", f"query={query}",
    ]


def watch_snapshot_from_payload(repo: str, number: int, payload: dict[str, Any]) -> PRSnapshot:
    repository = payload.get("data", {}).get("repository")
    pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
    if not isinstance(pull_request, dict):
        raise RuntimeError(f"GitHub did not return pull request #{number} for {repo}")
    commits = pull_request.get("commits") or {}
    nodes = commits.get("nodes") or []
    checks_state = ""
    if nodes and isinstance(nodes[0], dict):
        commit = nodes[0].get("commit") or {}
        rollup = commit.get("statusCheckRollup") or {}
        checks_state = str(rollup.get("state") or "").lower()
    return PRSnapshot(
        pr_state=str(pull_request.get("state") or "open").lower(),
        merged=bool(pull_request.get("merged", False)),
        head_sha=str(pull_request.get("headRefOid") or ""),
        mergeable=str(pull_request.get("mergeable") or ""),
        review_decision=str(pull_request.get("reviewDecision") or ""),
        checks_state=checks_state,
        updated_at=str(pull_request.get("updatedAt") or ""),
    )


def status_from_payload(repo: str, number: int, payload: dict[str, Any]) -> dict[str, Any]:
    repository = payload.get("data", {}).get("repository")
    pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
    if not isinstance(pull_request, dict):
        raise RuntimeError(f"GitHub did not return pull request #{number} for {repo}")
    return {
        "repo": repo,
        "number": int(pull_request.get("number", number)),
        "title": str(pull_request.get("title") or ""),
        "url": str(pull_request.get("url") or ""),
        "state": str(pull_request.get("state") or ""),
        "isDraft": bool(pull_request.get("isDraft", False)),
        "mergeable": str(pull_request.get("mergeable") or ""),
        "reviewDecision": str(pull_request.get("reviewDecision") or ""),
        "transport": "agent-worktrees repos gh",
    }


def create_pr_args(
    repo: str, head: str, base: str | None, title: str, body: str, draft: bool,
) -> list[str]:
    gh_args = ["pr", "create", "--repo", repo, "--head", head, "--title", title, "--body", body]
    if base:
        gh_args += ["--base", base]
    if draft:
        gh_args.append("--draft")
    return gh_args


def create_result_from_output(
    repo: str, head: str, base: str | None, title: str, draft: bool,
    stdout: str, stderr: str,
) -> dict[str, Any]:
    url = clean_gh_text(stdout, stderr=stderr)
    match = PR_URL_NUMBER_RE.search(url)
    if not match:
        raise RuntimeError(f"could not parse a PR number from gh output: {url!r}")
    return {
        "repo": repo,
        "number": int(match.group(1)),
        "title": title,
        "url": url,
        "head": head,
        "base": base,
        "isDraft": draft,
    }


def merge_pr_args(
    repo: str, number: int, method: str, auto: bool, delete_branch: bool,
) -> list[str]:
    gh_args = ["pr", "merge", str(number), "--repo", repo, _MERGE_METHOD_FLAGS[method]]
    if auto:
        gh_args.append("--auto")
    if delete_branch:
        gh_args.append("--delete-branch")
    return gh_args


def merge_result_from_output(
    repo: str, number: int, method: str, auto: bool, stdout: str, stderr: str,
) -> dict[str, Any]:
    return {
        "repo": repo,
        "number": number,
        "method": method,
        "auto": auto,
        "message": clean_gh_text(stdout, stderr=stderr) or clean_gh_text(stderr),
    }


__all__ = [
    "STATUS_QUERY",
    "WATCH_QUERY",
    "claimant_subprocess_env",
    "clean_gh_text",
    "create_pr_args",
    "create_result_from_output",
    "graphql_pr_args",
    "has_require_account_descriptor",
    "merge_pr_args",
    "merge_result_from_output",
    "parse_gh_json",
    "reject_ambient_auth_diagnostic",
    "resolve_strict_github_prefix",
    "status_from_payload",
    "validate_claimant_dir",
    "watch_snapshot_from_payload",
]
