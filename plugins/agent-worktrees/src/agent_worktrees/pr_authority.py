"""Installation-scoped exclusion for destructive PR publication authority."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import inspect
import os
import threading
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from dropin_registry import ScanAuthority
import yaml

from . import config as cfg, config_acquisition, pr_publication_state, pr_publish, publication_deadline, tracking
from . import record_machine_identity
from .acquisition_report import SourceObservation
from .providers.pr_source import canonical_destination

_held = threading.local()
_P = ParamSpec("_P")
_R = TypeVar("_R")
_REAL_LOAD_PROJECT_CONFIG = cfg.load_project_config
_REAL_LOAD_CONFIG = cfg.load_config
_POLICY_FAILED_STAGES = frozenset({
    "config-yaml", "config-dropins", "config-dropin-entry",
    "inrepo-file", "inrepo-yaml", "committed-decoding", "related-file",
})
_POLICY_FAILED_REASONS = frozenset({
    "unreadable-source", "invalid-yaml", "invalid-shape", "invalid-entry",
    "invalid-composition", "invalid-registry-source", "registry-helper-unavailable",
    "migration-failed", "control-plane-related-pr-failed",
    "source-selection-failed", "committed-source-unavailable", "source-disappeared",
})
_PROVENANCE_ONLY = frozenset({
    "owner-coverage-unavailable", "presence-provenance-unavailable",
    "cached-config-unattributed", "membership-unobserved",
    "activation-unobserved", "activation-scope-incomplete", "migration-unavailable",
})


class PublicationAuthorityBusy(TimeoutError):
    """Retryable contention, distinct from provider or record-lock failures."""

    def __init__(self) -> None:
        super().__init__(
            "Timed out waiting for PR rewrite authority (installation-wide publication ownership lock). "
            "Another operation may still hold it; this does not establish a stale lock or failed review. "
            "Agent action: wait briefly, then retry the same canonical command without asking the operator. "
            "For status/claim reconciliation, retry pr-status --json in the same worktree; "
            "do not repeat a push or merge merely to reconcile its result. "
            "If contention persists, retain the pending obligation and defer a retry; "
            "never delete the lock, terminate its owner, or bypass publication checks."
        )

    def status_result(self) -> dict[str, object]:
        return {
            "error": str(self),
            "error_code": "pr_authority_busy",
            "retryable": True,
            "retry_after_seconds": 2,
            "reconciliation_pending": True,
            "next_action": "Wait at least 2 seconds, then retry pr-status --json in the same worktree.",
        }


def publication(function: Callable[_P, _R]) -> Callable[_P, _R]:
    signature = inspect.signature(function)
    @wraps(function)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        arguments = signature.bind(*args, **kwargs).arguments
        config = arguments["config"]
        prcfg = arguments.get("prcfg", config.default_repo.pr)
        with guard(timeout=publication_deadline.lock_wait(publication_deadline.configured(prcfg))):
            return function(*args, **kwargs)
    return guarded


def registry_transaction(function: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(function)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with guard():
            return function(*args, **kwargs)
    return guarded


class PublicationLock:
    """Acquire finalization before authority and release in reverse order."""

    def __init__(
        self, finalization: Any, record: tracking.WorktreeRecord,
        pr: tracking.PRRecord | None, *, timeout: float,
    ) -> None:
        self.finalization = finalization
        self.record = record
        self.pr = pr
        self.timeout = timeout
        self.authority: contextlib.AbstractContextManager[None] | None = None

    def acquire(self) -> None:
        self.finalization.acquire()
        authority = guard(timeout=self.timeout)
        try:
            authority.__enter__()
            self.authority = authority
            pr_publication_state.require_current(self.record, self.pr)
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        try:
            if self.authority is not None:
                authority, self.authority = self.authority, None
                authority.__exit__(None, None, None)
        finally:
            self.finalization.release()


@contextlib.contextmanager
def guard(*, timeout: float | None = None) -> Iterator[None]:
    """Exclude PR association writers across all projects in this installation."""
    path = cfg.install_dir() / "pr-rewrite-authority.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(path.resolve()))
    paths: set[str] | None = getattr(_held, "paths", None)
    if paths is None:
        paths = _held.paths = set()
    if key in paths:
        yield
        return
    with path.open("a+b") as fh:
        try:
            pr_publish._lock_publish_file(
                fh, timeout=pr_publish.PUBLISH_LOCK_ACQUIRE_TIMEOUT_S if timeout is None else timeout,
            )
        except pr_publish.PublishLockTimeout as exc:
            raise PublicationAuthorityBusy() from exc
        paths.add(key)
        try:
            yield
        finally:
            paths.remove(key)
            pr_publish._unlock_publish_file(fh)


def _projection(record: tracking.WorktreeRecord | None) -> tuple[Any, ...]:
    if record is None or not record.prs:
        return ()
    return (record.repo, record.worktree_id, record.worktree_path, record.branch, tuple(
        pr_publication_state.authority(p)
        for p in record.prs
    ))


def write_record(record: tracking.WorktreeRecord, path: Path, content: str) -> None:
    """Guard every association write, including direct locked tracking writers.

    A writer already holding a short record lock must never wait for the outer
    authority lock: a rewrite may need that record. Refuse immediately instead.
    Ordinary stamps with unchanged PR authority do not contend with network I/O.
    """
    current = tracking.load_record(path) if path.exists() else None
    record_machine_identity.require_unchanged_identity(record, current)
    if _projection(current) == _projection(record):
        tracking._atomic_write(path, content)
    else:
        with guard(timeout=0):
            tracking._atomic_write(path, content)
    record_machine_identity.remember_loaded_subject(record, path)


def write_registry(path: Path, content: str) -> None:
    """Keep registration of pre-existing ledgers outside an admitted rewrite."""
    with guard():
        tracking._atomic_write(path, content)


class _StrictLoader(yaml.SafeLoader):
    pass


def _mapping(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    construct: Callable[[yaml.Node], Any] = getattr(loader, "construct_object")
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = construct(key_node)
        if key in result:
            raise ValueError("Duplicate key in PR authority state.")
        result[key] = construct(value_node)
    return result


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _read(path: Path, *, context: str = "PR authority state") -> dict[str, Any]:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Cannot read {context}: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{context} must be a mapping: {path}")
    return data


def _exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"Cannot inspect PR authority state: {path}") from exc
    return True


def _ledgers(project: str) -> dict[Path, str]:
    from . import installer

    path = installer.projects_yaml_path()
    names = {project}
    if _exists(path):
        data = _read(path)
        version = data.get("schema_version", 1)
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unsupported projects registry schema; rewrite refused.")
        projects = data.get("projects")
        if not isinstance(projects, dict):
            raise ValueError("Malformed projects registry; rewrite refused.")
        for name, entry in projects.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                raise ValueError("Malformed project registration; rewrite refused.")
            if not cfg._PROJECT_NAME_RE.fullmatch(name) or name in (".", ".."):
                raise ValueError("Invalid project name; rewrite refused.")
            names.add(name)
    return {cfg.tracking_dir(name).resolve(): name for name in names}


def _live_prs(data: dict[str, Any], path: Path) -> list[dict[str, Any]]:
    if not isinstance(data.get("worktree_id"), str) or not data["worktree_id"]:
        raise ValueError(f"Missing worktree identity in PR authority state: {path}")
    if "pr" in data and data["pr"] is not None and not isinstance(data["pr"], dict):
        raise ValueError(f"Malformed legacy tracked PR: {path}")
    prs = data.get("prs", [data["pr"]] if data.get("pr") else [])
    if not isinstance(prs, list) or any(not isinstance(p, dict) for p in prs):
        raise ValueError(f"Malformed tracked PR list: {path}")
    live: list[dict[str, Any]] = []
    for pr in prs:
        for field in ("state", "branch", "repo", "head_repo", "remote", "head_identity", "rewrite_identity"):
            if field in pr and not isinstance(pr[field], str):
                raise ValueError(f"Malformed tracked PR {field}: {path}")
        state = pr.get("state", "")
        if state not in ("", "creating", "open", "active", "merged", "closed", "completed", "abandoned"):
            raise ValueError(f"Unknown tracked PR state: {path}")
        if state not in ("merged", "closed", "completed", "abandoned"):
            live.append(pr)
    return live


def _repo_config(config: cfg.Config) -> cfg.RepoConfig | None:
    return config.repos.get(config.repo_name) or (
        next(iter(config.repos.values())) if len(config.repos) == 1 else None
    )


def _incomplete_policy_acquisition(observations: list[SourceObservation]) -> bool:
    """Fail closed on dropped/malformed policy sources; tolerate provenance-only gaps."""
    for observation in observations:
        indeterminate = observation.authority is ScanAuthority.INDETERMINATE
        if indeterminate and observation.stage in _POLICY_FAILED_STAGES:
            return True
        if any(finding.reason in _POLICY_FAILED_REASONS for finding in observation.findings):
            return True
        reasons = {
            finding.reason
            for finding in observation.findings
            if indeterminate or finding.status == "indeterminate"
        }
        if (indeterminate and not reasons) or reasons - _PROVENANCE_ONLY:
            return True
    return False


def _load_peer_repo_config(
    project: str, caller_config: cfg.Config, cache: dict[str, cfg.RepoConfig | None],
    *, strict: bool = False,
) -> cfg.RepoConfig | None:
    if project == caller_config.repo_name:
        return _repo_config(caller_config)
    if project in cache:
        cached = cache[project]
        if strict and cached is None:
            raise ValueError(f"Cannot load layered configuration for peer project '{project}'.")
        return cached
    local_config = cfg.project_dir(project) / "config.yaml"
    if _exists(local_config):
        _read(local_config, context="project configuration")
    try:
        with config_acquisition.capture_config_observations() as observations:
            if strict and cfg.load_project_config is _REAL_LOAD_PROJECT_CONFIG:
                previous = cfg.active_project()
                cfg.set_active_project(project)
                try:
                    loaded = cfg.load_config(
                        local_config,
                        project=project,
                        include_control_plane_related_pr=True,
                        strict_inrepo_config=True,
                    )
                finally:
                    cfg.set_active_project(previous)
            else:
                loaded = cfg.load_project_config(project)
        if strict and _incomplete_policy_acquisition(observations):
            raise ValueError(f"Incomplete layered configuration for peer project '{project}'.")
        repo_cfg = _repo_config(loaded)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"Cannot load layered configuration for peer project '{project}'.") from exc
        repo_cfg = None
    if strict and repo_cfg is None:
        raise ValueError(f"Cannot resolve repository configuration for peer project '{project}'.")
    cache[project] = repo_cfg
    return repo_cfg


def assert_exclusive(
    config: cfg.Config, record: tracking.WorktreeRecord, pr: tracking.PRRecord,
    *, identity: str = "", recovery: bool = False, destination_identity: str | None = None,
) -> tuple[str, ...]:
    """Strictly scan every adopted ledger while the outer authority guard is held."""
    selected = (cfg.tracking_dir(config.repo_name) / f"{record.worktree_id}.yaml").resolve()
    waived: list[str] = []
    identity_expected = destination_identity or identity or pr.rewrite_identity or pr.head_identity
    if recovery and not identity_expected:
        raise ValueError("Recovery requires an observed, exact publication destination.")
    caller_repo = _repo_config(config)
    caller_provider = pr.provider or (caller_repo.pr.provider if caller_repo is not None else "")
    caller_api_base = caller_repo.pr.api_base if caller_repo is not None else ""
    caller_policy = caller_repo.pr.publication_checks if caller_repo is not None else None
    caller_canonical = (
        canonical_destination(
            identity_expected, caller_provider, api_base=caller_api_base,
            repo_slug=pr.head_repo or pr.repo,
            gitea_ssh_url=caller_policy.ssh_url if caller_policy is not None else "",
        )
        if identity_expected and caller_provider else identity_expected
    )
    peer_configs: dict[str, cfg.RepoConfig | None] = {}
    try:
        ledgers = _ledgers(config.repo_name)
    except ValueError as exc:
        if not recovery:
            raise
        waived.append(f"Historical project ownership registry unavailable: {exc}")
        ledgers = {}
    ledgers[selected.parent] = config.repo_name
    for ledger in sorted(ledgers):
        try:
            files = sorted(ledger.iterdir()) if _exists(ledger) else []
        except (OSError, ValueError) as exc:
            if not recovery or ledger == selected.parent:
                raise ValueError(f"Cannot enumerate PR authority ledger: {ledger}") from exc
            waived.append(f"Historical ownership ledger unavailable: {ledger}")
            continue
        for path in files:
            if path.suffix != ".yaml":
                continue
            try:
                data = _read(path)
                candidates = _live_prs(data, path)
            except ValueError as exc:
                if not recovery or path.resolve() == selected:
                    raise
                waived.append(f"Historical ownership entry unavailable: {exc}")
                continue
            for candidate in candidates:
                if candidate.get("branch") != pr.branch:
                    continue
                if path.resolve() == selected and candidate.get("pr_id", "") == pr.pr_id:
                    continue
                same_pr = (
                    candidate.get("number") == pr.number
                    and candidate.get("repo", "").lower() == pr.repo.lower()
                    and candidate.get("provider", pr.provider) in ("", pr.provider)
                )
                if recovery and same_pr:
                    waived.append(f"Historical same-PR ownership entry: {path}")
                    continue
                candidate_identity = candidate.get("rewrite_identity") or candidate.get("head_identity")
                if not candidate_identity:
                    cwd = data.get("worktree_path")
                    if not isinstance(cwd, str) or not Path(cwd).is_dir():
                        if not recovery:
                            raise ValueError("Another tracking record has an ambiguous PR destination; rewrite refused.")
                        waived.append(f"Historical PR destination unavailable: {path}")
                        continue
                    remote = candidate.get("remote")
                    if not remote:
                        project = ledgers[ledger]
                        candidate_config = config
                        if project != config.repo_name:
                            try:
                                _read(cfg.project_dir(project) / "config.yaml", context="project configuration")
                                candidate_config = cfg.load_project_config(
                                    project, include_control_plane_related_pr=False,
                                )
                            except (OSError, KeyError, TypeError, ValueError) as exc:
                                if not recovery:
                                    raise ValueError("Cannot resolve another project's PR destination; rewrite refused.") from exc
                                waived.append(f"Historical project destination unavailable: {path}")
                                continue
                        remote = candidate_config.default_repo.remote
                    candidate_identity = pr_publish.push_identity(remote, cwd=cwd)
                if not candidate_identity:
                    if not recovery:
                        raise ValueError("Another tracking record has an unreadable PR destination; rewrite refused.")
                    waived.append(f"Historical PR destination unreadable: {path}")
                    continue
                same_dest = candidate_identity == identity_expected
                if not same_dest and caller_canonical:
                    candidate_provider = str(candidate.get("provider") or "")
                    need_strict_peer = caller_provider == "gitea" or candidate_provider == "gitea"
                    try:
                        peer_repo = _load_peer_repo_config(
                            ledgers[ledger], config, peer_configs, strict=need_strict_peer,
                        )
                    except ValueError as exc:
                        if not recovery:
                            raise ValueError("Cannot resolve another project's PR destination; rewrite refused.") from exc
                        waived.append(f"Historical project destination unavailable: {path}")
                        peer_repo = None
                    peer_provider = (
                        candidate_provider
                        or (peer_repo.pr.provider if peer_repo is not None else "")
                        or caller_provider
                    )
                    peer_api_base = (
                        peer_repo.pr.api_base if peer_repo is not None else (
                            caller_api_base if peer_provider == caller_provider else ""
                        )
                    )
                    peer_policy = peer_repo.pr.publication_checks if peer_repo is not None else None
                    peer_ssh_url = peer_policy.ssh_url if peer_policy is not None else ""
                    peer_repo_slug = str(candidate.get("head_repo") or candidate.get("repo") or "")
                    candidate_canonical = (
                        canonical_destination(
                            candidate_identity, peer_provider, api_base=peer_api_base,
                            repo_slug=peer_repo_slug, gitea_ssh_url=peer_ssh_url,
                        )
                        if peer_provider else candidate_identity
                    )
                    same_dest = (
                        bool(candidate_canonical)
                        and peer_provider == caller_provider
                        and candidate_canonical == caller_canonical
                    )
                if same_dest:
                    raise ValueError("Another worktree tracks this PR head; shared history cannot be rewritten.")
    return tuple(sorted(set(waived)))
