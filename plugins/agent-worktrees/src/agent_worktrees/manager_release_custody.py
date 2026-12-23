"""Fence project Manager staging until its owner confirms native settlement."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError


class StagingCleanupUnconfirmed(RuntimeError):
    def __init__(self, error: OwnedCleanupError) -> None:
        super().__init__("Manager staging cleanup cannot be retried safely; recovery evidence is retained")
        self.error = error


_retained: dict[Path, tuple[ExitStack, OwnedCleanupError]] = {}


@contextmanager
def release_staging_workspace(inputs: Path, retention: AbstractContextManager[Any]) -> Iterator[Path]:
    workspace = inputs / "manager-project-release-stage"
    with ExitStack() as owner:
        owner.enter_context(retention)
        try:
            workspace.mkdir(mode=0o700)
        except FileExistsError as error:
            raise RuntimeError(f"Manager staging is fenced by retained evidence: {workspace}") from error
        owner.callback(shutil.rmtree, workspace)
        try:
            yield workspace
        except StagingCleanupUnconfirmed as error:
            # Keep native objects with this process and evidence on disk.
            _retained[workspace] = owner.pop_all(), error.error
            raise
