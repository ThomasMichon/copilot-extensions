"""Fence project Manager staging and publication until native settlement."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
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


class StageWorkspace:
    def __init__(self, path: Path, pid: int, birth: str) -> None:
        self.path, self.pid, self.birth = path, pid, birth
        self.phase = "prepared"

    def mark(self, phase: str) -> None:
        temporary = self.path / f".phase-{uuid.uuid4().hex}.tmp"
        self.phase = phase
        try:
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
                json.dump({"schema": _SCHEMA, "phase": phase, "pid": self.pid, "birth": self.birth}, file)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path / "custody.json")
            if os.name != "nt":
                fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def _archive_settled(workspace: Path, publication: ModuleType) -> None:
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
        data = json.loads(publication.CopyPublication._bytes(marker, state))
        if (
            not isinstance(data, dict) or set(data) != {"schema", "phase", "pid", "birth"}
            or data["schema"] != _SCHEMA or not isinstance(data["phase"], str)
            or data["phase"] not in _SETTLED_PHASES or type(data["pid"]) is not int or data["pid"] <= 0
            or not isinstance(data["birth"], str) or not data["birth"]
            or not observe_original_exit(data["pid"], data["birth"])
            or publication.state_path(marker, private=True, max_bytes=4096) != state
        ):
            raise refuse()
        publication._publish_receipt(workspace, workspace.with_name(f"{workspace.name}-retired-{uuid.uuid4().hex}"))
    except (OSError, ValueError, RecursionError) as error:
        raise refuse() from error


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

    workspace = inputs / "manager-project-release-stage"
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
        stage = StageWorkspace(workspace, pid, birth)
        stage.mark("prepared")
        try:
            yield stage
        except BaseException as error:
            if isinstance(error, StagingCleanupUnconfirmed) or stage.phase not in _SETTLED_PHASES:
                retained = error.error if isinstance(error, StagingCleanupUnconfirmed) else error
                _retained[workspace] = owner.pop_all(), retained
            raise
