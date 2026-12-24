"""Fence project Manager staging and publication until native settlement."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from agent_procutil import no_window_kwargs
from agent_procutil.owned_process import OwnedCleanupError

from . import output


class StagingCleanupUnconfirmed(RuntimeError):
    def __init__(self, error: OwnedCleanupError) -> None:
        super().__init__("Manager staging cleanup cannot be retried safely; recovery evidence is retained")
        self.error = error


class RecoveryRefused(RuntimeError):
    pass


class RecoveryPublicationUnconfirmed(RecoveryRefused):
    """A publisher settled without proving the outcome of its durable effects."""


_retained: dict[Path, tuple[ExitStack, BaseException]] = {}
_SETTLED_PHASES = frozenset({"prepared", "stage-settled", "settled"})
_SCHEMA = "worktree-manager.project-release-custody"
_WORKSPACE = "manager-project-release-stage"


@dataclass(frozen=True)
class PublicationAttempt:
    generation: str
    completion: str
    token: str


class StageWorkspace:
    def __init__(self, path: Path, pid: int, birth: str, publication: ModuleType) -> None:
        self.path, self.pid, self.birth, self.publication = path, pid, birth, publication
        self.phase = "prepared"
        self.attempt: PublicationAttempt | None = None
        self.stage_token: str | None = None

    def start_staging(self, environment: dict[str, str]) -> dict[str, str]:
        self.stage_token = uuid.uuid4().hex
        self.mark("staging")
        return {**environment, "WORKTREE_MANAGER_STAGE_ATTEMPT": self.stage_token}

    def begin_publication(self, generation: str, completion: str) -> PublicationAttempt:
        self.attempt = PublicationAttempt(generation, completion, uuid.uuid4().hex)
        self.mark("publishing")
        return self.attempt

    def mark(self, phase: str) -> None:
        fd, name = self.publication._temporary_file(self.path, ".phase-")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                data = {"schema": _SCHEMA, "phase": phase, "pid": self.pid, "birth": self.birth}
                if phase == "staging" and self.stage_token is not None:
                    data["stage_token"] = self.stage_token
                if self.attempt is not None:
                    data.update(
                        generation=self.attempt.generation, completion=self.attempt.completion, attempt=self.attempt.token,
                    )
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
            self.publication.replace_selector(temporary, self.path / "custody.json")
            if os.name != "nt":
                fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            self.phase = phase
        finally:
            temporary.unlink(missing_ok=True)


def _archive_settled(
    workspace: Path, publication: ModuleType, reconcile: Callable[[PublicationAttempt], None] | None = None,
    authorize: Callable[[], None] | None = None,
) -> None:
    from zdd.process_exit import observe_original_exit

    def refuse() -> RuntimeError:
        return RuntimeError(f"Manager staging is fenced by retained evidence: {workspace}")

    try:
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise refuse()
        marker = workspace / "custody.json"
        state = publication.state_path(marker, private=True, max_bytes=4096)
        if state is None:
            raise refuse()
        data = json.loads(publication.CopyPublication._bytes(marker, state), object_pairs_hook=publication._pairs)
        if (
            not isinstance(data, dict) or set(data) not in (
                {"schema", "phase", "pid", "birth"},
                {"schema", "phase", "pid", "birth", "stage_token"},
                {"schema", "phase", "pid", "birth", "generation", "completion", "attempt"},
            )
            or data["schema"] != _SCHEMA or not isinstance(data["phase"], str)
            or type(data["pid"]) is not int or data["pid"] <= 0
            or not isinstance(data["birth"], str) or not data["birth"]
            or not observe_original_exit(data["pid"], data["birth"])
            or publication.state_path(marker, private=True, max_bytes=4096) != state
        ):
            raise refuse()
        def archive() -> None:
            if publication.state_path(marker, private=True, max_bytes=4096) != state:
                raise refuse()
            publication._publish_receipt(workspace, workspace.with_name(f"{workspace.name}-retired-{uuid.uuid4().hex}"))

        if data["phase"] == "staging":
            stage_token = data.get("stage_token")
            if authorize is None or not isinstance(stage_token, str) or re.fullmatch(r"[0-9a-f]{32}", stage_token) is None:
                raise refuse()
            authorize()
            inputs = workspace.parent
            with publication.target_leases(inputs, [inputs / "manager-project-release-stager"]):
                if any(os.path.lexists(workspace / name) for name in ("publisher.json", "settlement.json", "effects.json")):
                    raise refuse()
                if not _staging_settled(workspace, stage_token, publication, observe_original_exit):
                    raise refuse()
                archive()
            return

        if data["phase"] not in _SETTLED_PHASES:
            generation, completion, token = data.get("generation"), data.get("completion"), data.get("attempt")
            if (
                data["phase"] != "publishing" or reconcile is None or authorize is None
                or not isinstance(generation, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}", generation) is None
                or generation.endswith(".") or not isinstance(completion, str)
                or re.fullmatch(r"[0-9a-f]{64}", completion) is None
                or not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None
            ):
                raise refuse()
            authorize()
            inputs = workspace.parent
            with publication.target_leases(inputs, [inputs / "manager-project-release-publisher"]):
                claim = workspace / "publisher.json"
                registered = publication.state_path(claim, private=True, max_bytes=4096)
                if registered is None:
                    if any(os.path.lexists(workspace / name) for name in ("settlement.json", "effects.json")):
                        raise refuse()
                    # A child which has not registered can't act after the workspace moves.
                    archive()
                    return
                process = json.loads(publication.CopyPublication._bytes(claim, registered), object_pairs_hook=publication._pairs)
                if (
                    not isinstance(process, dict) or process.get("schema") != "worktree-manager.project-release-publisher"
                    or process.get("root") != str(inputs.parent)
                    or (process.get("generation"), process.get("completion"), process.get("attempt"))
                    != (generation, completion, token)
                    or type(process.get("pid")) is not int or process["pid"] <= 0
                    or not isinstance(process.get("birth"), str) or not process["birth"]
                    or not observe_original_exit(process["pid"], process["birth"])
                ):
                    raise refuse()
            reconcile(PublicationAttempt(generation, completion, token))
        archive()
    except (OSError, ValueError, RecursionError) as error:
        raise refuse() from error


def _staging_settled(
    workspace: Path, token: str, publication: ModuleType, exited: Callable[[int, str], bool],
) -> bool:
    def read(name: str) -> object:
        path = workspace / name
        state = publication.state_path(path, private=True, max_bytes=4096)
        return None if state is None else json.loads(
            publication.CopyPublication._bytes(path, state), object_pairs_hook=publication._pairs,
        )

    claim = read("stager.json")
    started = read("staging-started.json")
    settled = read("staging-settled.json")
    if claim is None:
        return started is None and settled is None
    binding = {"root": str(workspace.parent.parent), "stage_token": token}
    if (
        not isinstance(claim, dict) or claim.get("schema") != "worktree-manager.project-release-stager"
        or any(claim.get(key) != value for key, value in binding.items())
        or type(pid := claim.get("pid")) is not int or pid <= 0
        or not isinstance(birth := claim.get("birth"), str) or not birth or not exited(pid, birth)
    ):
        return False
    if started is None:
        return claim.get("revision") == 2 and settled is None
    return (
        started == {**binding, "schema": "worktree-manager.project-release-staging-started"}
        and settled == {**binding, "schema": "worktree-manager.project-release-staging-settled"}
    )


def reconcile_project_manager_release(project: str | None) -> None:
    """Settle an explicitly bound interrupted project update before probing its launcher."""
    from update_driver import participant_environment
    from . import control_plane_providers as providers, manager_recovery

    configured = os.environ.get("WORKTREE_MANAGER_ROOT")
    witness = participant_environment()
    if not project or not configured or not witness:
        return
    root = Path(configured)
    inputs = root / ".installer-inputs"
    environment = {**os.environ, **witness}
    if not root.is_absolute() or not has_retained_publication(inputs) or not explicit_publication_retry(root, project, environment):
        return
    selected, _ = manager_recovery._registration(
        providers._machine_control_plane_providers_dir(), root=root, advisory_cards="canonical",
    )
    if selected is None or selected.provider != "worktree-manager" or Path(selected.provider_root) != root:
        raise RecoveryRefused("Manager recovery does not match the selected installation")
    manager_recovery._reconcile_prior_release(root, project, inputs, environment)


def reconcile_previous_publication(
    inputs: Path, publication: ModuleType, reconcile: Callable[[PublicationAttempt], None],
    authorize: Callable[[], None],
) -> None:
    workspace = inputs / _WORKSPACE
    if os.path.lexists(workspace):
        with publication.target_leases(inputs, [workspace]):
            if os.path.lexists(workspace):
                _archive_settled(workspace, publication, reconcile, authorize)


def has_retained_publication(inputs: Path) -> bool:
    return os.path.lexists(inputs / _WORKSPACE)


def publication_receipt(
    result: subprocess.CompletedProcess[str], root: Path, generation: str, outcome: str, *, exit_code: int,
    token: str,
) -> bool:
    lines = result.stdout.splitlines()
    try:
        return result.returncode == exit_code and bool(lines) and json.loads(lines[-1]) == {
            "schema": f"worktree-manager.project-release-{outcome}", "root": str(root), "generation": generation,
            "attempt": token,
        }
    except (ValueError, RecursionError):
        return False


def explicit_publication_retry(root: Path, project: str, env: dict[str, str]) -> bool:
    from update_driver import borrowed_custody, core

    custody = borrowed_custody(root=core.default_root(), environ=dict(env))
    if custody is None:
        return False
    with custody:
        request = core.status(custody.request_id, root=custody.root)
        spec = request.spec
        return (
            request.state == "running" and spec.backend in {"engine", "manager"} and spec.repair
            and spec.project == project and dict(spec.context).get("WORKTREE_MANAGER_ROOT") == str(root)
            and not any(arg.split("=", 1)[0] in {"--auto", "--automatic-trigger", "--unattended"} for arg in spec.argv)
        )


def settle_failed_staging(error: OwnedCleanupError) -> None:
    try:
        output.warn("Manager staging cleanup is unconfirmed; retaining custody until settlement")
    except (OSError, KeyboardInterrupt, SystemExit):
        pass
    while True:
        try:
            error.retry_cleanup(deadline=time.monotonic() + 5)
            return
        except RuntimeError:
            raise StagingCleanupUnconfirmed(error) from error
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt, SystemExit):
            try:
                time.sleep(1)
            except (KeyboardInterrupt, SystemExit):
                pass


def await_durable_publication(
    arguments: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
    on_settled: Callable[[], None] | None = None,
    on_unconfirmed_exit: Callable[[], None] | None = None,
    no_effect: Callable[[subprocess.CompletedProcess[str]], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    # A descendant holding an output handle does not own publication.
    with ExitStack() as spool:
        try:
            stdout = spool.enter_context(tempfile.TemporaryFile())
            stderr = spool.enter_context(tempfile.TemporaryFile())
            process = subprocess.Popen(
                arguments, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr, **no_window_kwargs(),
            )
        except OSError:
            if on_settled is not None:
                on_settled()
            raise
        spool.enter_context(process)
        interruption: BaseException | None = None
        try:
            process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError, KeyboardInterrupt, SystemExit) as error:
            interruption = error
            try:
                output.warn("Manager publication is still settling; the update worker retains custody")
            except (OSError, KeyboardInterrupt, SystemExit):
                pass
            while True:
                try:
                    process.wait()
                    break
                except (KeyboardInterrupt, SystemExit):
                    continue
                except OSError:
                    try:
                        time.sleep(1)
                    except (KeyboardInterrupt, SystemExit):
                        pass
        assert process.returncode is not None
        output_text = []
        for stream in (stdout, stderr):
            try:
                end = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, end - 65536))
                output_text.append(stream.read(65536).decode("utf-8", errors="replace"))
            except OSError:
                output_text.append("")
        result = subprocess.CompletedProcess(arguments, process.returncode, *output_text)
        confirmed = result.returncode == 0 or (no_effect is not None and no_effect(result))
        if confirmed and on_settled is not None:
            on_settled()
        if not confirmed and on_unconfirmed_exit is not None:
            on_unconfirmed_exit()
        if not confirmed and interruption is not None:
            raise RecoveryPublicationUnconfirmed(
                f"Manager publication outcome is unknown after interrupted wait (exit {result.returncode}); "
                "inspect the installed state before retrying",
            ) from interruption
        if isinstance(interruption, (KeyboardInterrupt, SystemExit)):
            raise interruption
        return result


@contextmanager
def release_staging_workspace(
    inputs: Path, retention: AbstractContextManager[Any], publication: ModuleType,
) -> Iterator[StageWorkspace]:
    from zdd.diagnostics import process_start_time

    workspace = inputs / _WORKSPACE
    with publication.target_leases(inputs, [workspace]), ExitStack() as owner:
        owner.enter_context(retention)
        if workspace.exists() or workspace.is_symlink():
            _archive_settled(workspace, publication)
        pid = os.getpid()
        birth = process_start_time(pid)
        if not birth:
            raise RuntimeError("Manager staging cannot establish its native owner")
        workspace.mkdir(mode=0o700)
        owner.callback(shutil.rmtree, workspace)
        stage = StageWorkspace(workspace, pid, birth, publication)
        stage.mark("prepared")
        try:
            yield stage
        except BaseException as error:
            if isinstance(error, StagingCleanupUnconfirmed) or stage.phase not in _SETTLED_PHASES:
                retained = error.error if isinstance(error, StagingCleanupUnconfirmed) else error
                _retained[workspace] = owner.pop_all(), retained
            raise
