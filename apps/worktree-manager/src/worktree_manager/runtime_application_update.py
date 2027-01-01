"""Keep application-root Manager updates on the complete application path."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING
import uuid

from . import application_footprints, promoted_footprint, runtime_identity
from .runtime_source import SourceAcquisitionError, _ordinary, acquire
from .runtime_source_config import RuntimeSource
from .runtime_source_prepare import (
    prepare_footprint, prepare_local_footprint, preparer,
    resolve_leased_promoted_override,
)

if TYPE_CHECKING:
    from .self_install import SelfUpdateResult


@contextmanager
def _acquisition_root(root: Path, *, disposable: bool = False) -> Iterator[Path]:
    if os.name != "nt" and not disposable:
        yield root
        return
    import stat as _stat
    from agent_procutil import _daemon_instance_owner, scratch

    # Git's worktree metadata still needs ordinary-path headroom on Windows.
    parent = Path(tempfile.gettempdir()).resolve(strict=True)
    for candidate in (parent, *parent.parents):
        info = candidate.lstat()
        if (
            not _stat.S_ISDIR(info.st_mode)
            or _stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise PermissionError(f"Temporary acquisition directory is not ordinary: {candidate}")
    temporary = parent / (".s-" + uuid.uuid4().hex[:8])
    _daemon_instance_owner.mkdir_private(temporary)
    identity = temporary.stat()
    try:
        yield temporary
    finally:
        if not scratch.remove_scratch(
            temporary, expected_directory_identity=(identity.st_dev, identity.st_ino),
        ):
            raise OSError(f"Temporary Manager source cleanup is incomplete: {temporary}")


def is_application(root: Path) -> bool:
    """Recognize physical or selected app installations without guessing root names."""
    from .self_install import current_version

    running = runtime_identity.running_application_slot()
    if running is not None and running.parent.parent.resolve() == root:
        return True
    selected = current_version(root)
    return bool(
        selected and re.fullmatch(r"[0-9][A-Za-z0-9._+-]*", selected)
        and runtime_identity.is_application_slot(root / "versions" / selected)
    )


def _selection(repo: str, ref: str) -> RuntimeSource:
    ref = promoted_footprint.validate_declared_reference(ref)
    if ref == "main":
        return RuntimeSource("main", repo=repo)
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ref):
        return RuntimeSource("exact", repo=repo, ref=ref)
    return RuntimeSource("stable", repo=repo, ref=ref)


def _cached_source_root(root: Path, selection: RuntimeSource) -> Path | None:
    """Return *root* when a validated runtime-sources checkout for *selection* already exists."""
    import hashlib
    from . import source_config

    repo = source_config.absolute_local_source(selection.repo)
    digest = hashlib.sha256(repo.encode("utf-8")).hexdigest()
    checkout = root / "runtime-sources" / digest / "checkout"
    marker = checkout / ".git" / "runtime-source-owner.json"
    try:
        _ordinary(checkout)
        if not checkout.is_dir():
            return None
        _ordinary(marker)
        if not marker.is_file():
            return None
        actual = json.loads(marker.read_text(encoding="utf-8"))
    except (SourceAcquisitionError, OSError, ValueError):
        return None
    if actual != {"schema": "worktree-manager.runtime-source", "repo": repo}:
        return None
    return root


MANAGER_SELF_UPDATE_BUDGET_S = 1800.0


def _install_footprint(
    root: Path,
    footprint: Path,
    *,
    expected_commit: str,
    expected_tree: str,
    previous: str | None,
    dry_run: bool,
    deadline: float,
) -> tuple[SelfUpdateResult, str | None]:
    from . import self_install

    applications = application_footprints.plan(
        footprint, root.parent, selected=("worktree-manager",),
    )
    if len(applications) != 1 or applications[0].name != "worktree-manager":
        raise ValueError("Manager footprint requires an unsupported IPC dependency")
    application = replace(applications[0], root=root)
    declaration = json.loads(application.declaration)
    construction_identity = declaration["construction"].get("identity")
    identity = (
        construction_identity.get("runtime_source")
        if isinstance(construction_identity, dict) else None
    )
    if (
        not isinstance(identity, dict)
        or identity.get("source_commit") != expected_commit
        or identity.get("source_tree") != expected_tree
    ):
        raise ValueError("Manager footprint differs from its independent source selection")
    application = application_footprints.select_generation(
        application, previous, qualify=self_install._expected_frontdoor_contents,
        deadline=deadline,
    )
    version = application.version
    if dry_run:
        return self_install.SelfUpdateResult(
            action="updated", previous=previous, version=version,
            reason="planned complete application setup; no selection changed",
        ), version
    application_footprints.install((application,), stage=False, deadline=deadline)
    if self_install.current_version(root) != version:
        raise ValueError("Manager application setup did not select the incoming generation")
    return self_install.SelfUpdateResult(
        action="already-current" if previous == version else "updated",
        previous=previous, version=version,
    ), version


def install_prepared_footprint(
    root: Path,
    footprint: Path,
    *,
    expected_commit: str,
    expected_tree: str,
    dry_run: bool = False,
    deadline: float | None = None,
) -> SelfUpdateResult:
    """Install a Manager footprint already prepared on the suite's verified commit."""
    from . import self_install

    previous = self_install.current_version(root)
    version: str | None = None
    effective_deadline = time.monotonic() + MANAGER_SELF_UPDATE_BUDGET_S if deadline is None else deadline
    try:
        result, version = _install_footprint(
            root, footprint,
            expected_commit=expected_commit, expected_tree=expected_tree,
            previous=previous, dry_run=dry_run, deadline=effective_deadline,
        )
        return result
    except (SourceAcquisitionError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        detail = (
            "\n" + error.stderr[-65536:].strip()
            if isinstance(error, subprocess.CalledProcessError) and isinstance(error.stderr, str)
            else ""
        )
        return self_install.SelfUpdateResult(
            action="error", previous=previous, version=version,
            reason=f"Manager application update failed: {error}{detail}",
        )


def update(root: Path, *, repo: str, ref: str, dry_run: bool) -> SelfUpdateResult:
    """Use canonical acquisition, promotion, copy and setup, never legacy installation."""
    from . import self_install, source_config, update_auth

    previous = self_install.current_version(root)
    version = None
    deadline = time.monotonic() + MANAGER_SELF_UPDATE_BUDGET_S
    base = root / "state"
    override_root = root.parent.parent if root.parent.name == "apps" else None
    try:
        tool_path: Path | None
        try:
            tool_path = preparer()
        except ValueError:
            tool_path = None
        with resolve_leased_promoted_override(
            tool_path, root=override_root, deadline=deadline,
        ) as leased_override:
            if leased_override is None or leased_override[1]["kind"] != "local-promotion":
                if shutil.which("git") is None:
                    return self_install.SelfUpdateResult(
                        action="skipped", previous=previous,
                        reason="Manager application-footprint acquisition requires git; no legacy fallback",
                    )
            base.mkdir(parents=True, exist_ok=True)
            with _acquisition_root(base, disposable=True) as acquisition_root:
                output = acquisition_root / "footprints" / uuid.uuid4().hex
                output.parent.mkdir()
                if leased_override is not None and leased_override[1]["kind"] == "local-promotion":
                    _local_folder, metadata, leased_target = leased_override
                    expected_commit = metadata["manifest"]["source_commit"]
                    expected_tree = metadata["manifest"]["source_tree"]
                    tool = tool_path if tool_path is not None else preparer()
                    footprint = prepare_local_footprint(
                        tool, leased_target, output,
                        commit=expected_commit, deadline=deadline,
                    )
                else:
                    if leased_override is not None:
                        folder, metadata, _target = leased_override
                        selection = RuntimeSource("exact", repo=str(folder), ref=metadata["commit"])
                    else:
                        selection = _selection(source_config.absolute_local_source(repo), ref)
                    environment = update_auth.environment(selection.repo, cwd=base)
                    cached_root = _cached_source_root(root, selection)

                    def _prepare_from_acquire(acq_root: Path, *, compact: bool) -> tuple[str, str, Path | None]:
                        from ._unchanged_app_reuse import installed_slot_if_reusable

                        attempt_output = acquisition_root / "footprints" / uuid.uuid4().hex
                        apps_reuse = root / "runtime-sources" / "applications"
                        reuse_root = apps_reuse if apps_reuse.is_dir() else None
                        with acquire(
                            selection, root=acq_root, environment=environment,
                            deadline=deadline, compact=compact,
                        ) as resolved:
                            promoted_footprint.validate_promoted_commit(
                                resolved.checkout, resolved.commit, deadline=deadline,
                            )
                            if (
                                leased_override is None
                                and not dry_run
                                and previous is not None
                            ):
                                reusable = installed_slot_if_reusable(
                                    root, "worktree-manager",
                                    resolved=resolved,
                                    deadline=deadline,
                                    environment=environment,
                                )
                                if (
                                    reusable is not None
                                    and reusable == previous
                                    and not self_install._binstubs_are_stale(
                                        application_slot=root / "versions" / reusable,
                                        root=root,
                                    )
                                ):
                                    return resolved.commit, resolved.tree, None
                            footprint_path = (
                                prepare_footprint(
                                    preparer(), resolved, attempt_output, deadline=deadline,
                                    environment=environment, reuse_root=reuse_root,
                                )
                                if reuse_root is not None
                                else prepare_footprint(
                                    preparer(), resolved, attempt_output, deadline=deadline,
                                    environment=environment,
                                )
                            )
                            return (
                                resolved.commit,
                                resolved.tree,
                                footprint_path,
                            )

                    if cached_root is not None:
                        try:
                            expected_commit, expected_tree, acquired_footprint = _prepare_from_acquire(
                                cached_root, compact=False,
                            )
                        except SourceAcquisitionError:
                            # Preserve the cached checkout untouched and retry via a clean disposable clone.
                            expected_commit, expected_tree, acquired_footprint = _prepare_from_acquire(
                                acquisition_root, compact=True,
                            )
                    else:
                        expected_commit, expected_tree, acquired_footprint = _prepare_from_acquire(
                            acquisition_root, compact=True,
                        )
                    if acquired_footprint is None:
                        return self_install.SelfUpdateResult(
                            action="already-current",
                            previous=previous,
                            version=previous,
                        )
                    footprint = acquired_footprint
                result, version = _install_footprint(
                    root, footprint,
                    expected_commit=expected_commit, expected_tree=expected_tree,
                    previous=previous, dry_run=dry_run, deadline=deadline,
                )
                return result
    except update_auth.AuthRequired as error:
        return self_install.SelfUpdateResult(
            action="auth_required", previous=previous, reason=str(error),
        )
    except (SourceAcquisitionError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        detail = (
            "\n" + error.stderr[-65536:].strip()
            if isinstance(error, subprocess.CalledProcessError) and isinstance(error.stderr, str)
            else ""
        )
        return self_install.SelfUpdateResult(
            action="error", previous=previous, version=version,
            reason=f"Manager application update failed: {error}{detail}",
        )
