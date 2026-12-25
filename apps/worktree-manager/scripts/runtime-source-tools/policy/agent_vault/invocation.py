"""Operation-scoped repository discovery without changing the caller directory."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import sys
from pathlib import Path
from typing import Any, TypedDict

_ROOT: ContextVar[str | None] = ContextVar("vault_configuration_root", default=None)
_NATIVE_DEFAULT: ContextVar[bool] = ContextVar("vault_native_default_owner", default=False)
_VAULT_OVERRIDE: ContextVar[str | None] = ContextVar("vault_explicit_override", default=None)
_PROJECTS_OVERRIDE: ContextVar[tuple[str, ...]] = ContextVar("vault_projects_override", default=())
_ALL_PROJECTS: ContextVar[bool] = ContextVar("vault_all_projects", default=False)
_REPO_INDEPENDENT: ContextVar[bool] = ContextVar("vault_repo_independent", default=False)
CACHE_TARGET_CAPABILITY = "repository-cache-targets-v1"
CACHE_TARGET_FIELDS = frozenset({"cache_entries", "cache_manifests"})
CACHE_MAINTENANCE_FIELD = "cache_maintenance"
REPO_INDEPENDENT_ENV = "AGENT_VAULT_REPO_INDEPENDENT"
AGGREGATE_COMMANDS = frozenset({
    "cache-populate", "cache-status", "cache-inspect", "cache-verify",
    "which", "diagnostics",
})


def cache_maintenance_owner(data: dict[str, Any], label: str = "vault configuration") -> str:
    value = data.get(CACHE_MAINTENANCE_FIELD, "local")
    if not isinstance(value, str) or value not in ("local", "selected-service"):
        raise RuntimeError(f"{label}: cache_maintenance must be local or selected-service")
    return value


FIRST_USE_ROOT_ENV = "_AGENT_VAULT_FIRST_USE_ROOT"


def configuration_root(cwd: str | None = None) -> str | None:
    selected = cwd if cwd is not None else _ROOT.get()
    if selected is not None:
        return selected
    if os.environ.get("COPILOT_PLUGIN_INSTALL_STAGED") != "1":
        return None
    retained = os.environ.get(FIRST_USE_ROOT_ENV)
    if retained is None:
        return None
    project = os.environ.get("COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT")
    path = Path(retained)
    if (
        not retained or any(ord(char) < 32 for char in retained)
        or not path.is_absolute() or not path.is_dir()
        or not project or not Path(project).is_absolute()
        or path.resolve() != Path(project).resolve()
    ):
        raise ValueError("first-use configuration root does not match its staged project")
    return str(path)


@contextmanager
def use_configuration_root(root: str | None, *, native_default: bool = False) -> Iterator[None]:
    if root is None:
        yield
        return
    token = _ROOT.set(root)
    provenance = _NATIVE_DEFAULT.set(native_default)
    try:
        yield
    finally:
        _NATIVE_DEFAULT.reset(provenance)
        _ROOT.reset(token)


def uses_native_default() -> bool:
    return _NATIVE_DEFAULT.get()


def vault_override() -> str | None:
    return _VAULT_OVERRIDE.get()


def projects_override() -> tuple[str, ...]:
    return _PROJECTS_OVERRIDE.get()


def all_projects_override() -> bool:
    return _ALL_PROJECTS.get()


def is_repository_independent() -> bool:
    if _REPO_INDEPENDENT.get():
        return True
    raw = os.environ.get(REPO_INDEPENDENT_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


@contextmanager
def use_invocation_scope(
    *,
    vault: str | None = None,
    projects: tuple[str, ...] = (),
    all_projects: bool = False,
    repository_independent: bool = False,
) -> Iterator[None]:
    tok_vault = _VAULT_OVERRIDE.set(vault)
    tok_projects = _PROJECTS_OVERRIDE.set(projects)
    tok_all = _ALL_PROJECTS.set(all_projects)
    tok_indep = _REPO_INDEPENDENT.set(repository_independent)
    try:
        yield
    finally:
        _REPO_INDEPENDENT.reset(tok_indep)
        _ALL_PROJECTS.reset(tok_all)
        _PROJECTS_OVERRIDE.reset(tok_projects)
        _VAULT_OVERRIDE.reset(tok_vault)


def _directory(value: str) -> str:
    path = Path(value)
    try:
        valid = path.is_absolute() and path.is_dir()
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError(
            "--configuration-root must name an existing absolute directory"
        )
    return str(path)


def _nonempty_selector(name: str) -> Callable[[str], str]:
    def _parse(value: str) -> str:
        clean = value.strip()
        if not clean or any(ord(ch) < 32 for ch in clean):
            raise argparse.ArgumentTypeError(f"{name} must be a non-empty string")
        return clean

    return _parse


def parse_invocation(argv: list[str]) -> tuple[str | None, list[str]]:
    parser = argparse.ArgumentParser(prog="agent-vault", add_help=False, allow_abbrev=False)
    parser.add_argument("--configuration-root", type=_directory)
    selectors = argv[:argv.index("--")] if "--" in argv else argv
    if sum(
        value == "--configuration-root" or value.startswith("--configuration-root=")
        for value in selectors
    ) > 1:
        parser.error("--configuration-root may be supplied only once")
    args, remaining = parser.parse_known_args(argv)
    return args.configuration_root, remaining


def parse_scoped_invocation(
    argv: list[str],
) -> tuple[str | None, str | None, tuple[str, ...], bool, bool, list[str]]:
    """Extract global scoping flags before subcommand dispatch.

    Flags before ``--`` are parsed so ``curl -- ...`` or positional payloads
    after ``--`` are never touched.
    """
    delimiter = argv.index("--") if "--" in argv else len(argv)
    head, tail = argv[:delimiter], argv[delimiter:]
    parser = argparse.ArgumentParser(prog="agent-vault", add_help=False, allow_abbrev=False)
    parser.add_argument("--configuration-root", type=_directory)
    parser.add_argument("--vault", type=_nonempty_selector("--vault"))
    parser.add_argument("--project", action="append", default=[], type=_nonempty_selector("--project"))
    parser.add_argument("--all-projects", action="store_true", dest="all_projects")
    parser.add_argument(
        "--repository-independent",
        action="store_true",
        dest="repository_independent",
    )
    if sum(
        value == "--configuration-root" or value.startswith("--configuration-root=")
        for value in head
    ) > 1:
        parser.error("--configuration-root may be supplied only once")
    if sum(value == "--vault" or value.startswith("--vault=") for value in head) > 1:
        parser.error("--vault may be supplied only once")
    args, remaining_head = parser.parse_known_args(head)
    projects = tuple(dict.fromkeys(args.project))
    return (
        args.configuration_root,
        args.vault,
        projects,
        bool(args.all_projects),
        bool(args.repository_independent),
        [*remaining_head, *tail],
    )


def _leading_command(remaining: list[str]) -> str | None:
    positionals: list[str] = []
    for token in remaining:
        if token == "--":
            break
        if token.startswith("-"):
            continue
        positionals.append(token)
        if len(positionals) == 2:
            break
    if not positionals:
        return None
    if len(positionals) >= 2 and (positionals[0], positionals[1]) == ("cache", "status"):
        return "cache-status"
    return positionals[0]


class InvocationContract(TypedDict):
    schema: str
    version: int
    capabilities: list[str]


def invocation_contract() -> InvocationContract:
    contract: InvocationContract = {
        "schema": "agent-vault.invocation",
        "version": 1,
        "capabilities": [
            "configuration-root-v1", "batch-get-v1", "ssh-key-install-pin-v1",
            "authenticated-curl-v1", "daemon-bind-default-v1", "preserved-cache-recovery-v1",
            "authenticated-curl-custom-headers-v1",
            "authenticated-curl-exact-path-v1",
            "authenticated-curl-allowed-methods-v1",
            "credential-read-require-running-v1",
            "registry-credential-helper-v1",
            *(["registry-copy-skopeo-v1"] if sys.platform == "linux" else []),
            "prepared-application-no-service-v1",
            "windows-machine-cache-v1",
            CACHE_TARGET_CAPABILITY,
            *(["key-attachment-create-only-v1"] if os.name != "nt" else []),
            *(["key-attachment-exclusive-export-v1"] if os.name == "posix" else []),
            "service-cache-maintenance-v1",
            "native-password-lifetime-policy-v1",
            "native-password-lifetime-ensure-default-v1",
            "native-unlock-broker-v1",
            "dynamic-loopback-only-v1",
        ],
    }
    contract["capabilities"].append("native-default-owner-v1")
    contract["capabilities"].append("repository-scope-selectors-v1")
    return contract


def invoke_cli(command: Callable[[list[str]], int | None], argv: list[str]) -> int | None:
    import sys

    root, vault, projects, all_projects, repo_indep, remaining = parse_scoped_invocation(list(argv))
    if root is not None and os.environ.pop("_AGENT_WORKTREES_VAULT_RUNTIME_GUARD", None) == "1":
        os.environ.pop("AGENT_VAULT_NO_SELFPROVISION", None)
    verb = _leading_command(remaining)
    is_aggregate = verb in AGGREGATE_COMMANDS
    if not is_aggregate and (all_projects or len(projects) > 1):
        print(
            "Error: --all-projects and multiple --project selectors are only supported for "
            "aggregate commands (cache-populate, cache-status, cache-inspect, cache-verify, "
            "which, diagnostics).",
            file=sys.stderr,
        )
        return 2
    if not is_aggregate and len(projects) == 1 and root is None:
        from configuration_layers import ConfigurationError

        from .repo_discovery import resolve_project_repo

        try:
            root = str(resolve_project_repo(projects[0]).path)
        except ConfigurationError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    with (
        use_configuration_root(root),
        use_invocation_scope(
            vault=vault,
            projects=projects,
            all_projects=all_projects,
            repository_independent=repo_indep,
        ),
    ):
        if remaining == ["invocation-contract", "--json"]:
            print(json.dumps(invocation_contract()))
            return 0
        from .cli_convergence import run_converged_vault_invocation

        return run_converged_vault_invocation(command, remaining)
