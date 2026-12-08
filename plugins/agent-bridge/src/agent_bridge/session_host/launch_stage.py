"""Typed far-side launch-stage failures for remote Session Host spawners.

Bridge-side only: :class:`~.spawner.CodeSpaceSpawner` raises these when a
bundle preflight, support check or detached launch fails on the far side.
Transports raise :class:`CommandNotSentError` when a command provably never
left the bridge.
"""

from __future__ import annotations

#: The launch stages a :class:`RemoteLaunchStageError` can name.
LAUNCH_STAGES = ("preflight", "support", "launch")
STAGE_TEXT = {
    "preflight": "remote Session Host bundle preflight failed",
    "support": "remote Session Host bundle lacks required native ACP support",
    "launch": "remote Session Host launch failed",
}
#: Exit status of a launch that found an earlier launch's authority file
#: (``build_remote_launch(..., replace_state=False)``); nothing was started.
STATE_EXISTS_EXIT = 75


class CommandNotSentError(ConnectionError):
    """A transport failed before handing a command to ``ssh``: nothing was sent.

    Raised only for a failure that provably precedes submission (the
    transport could not connect); any failure after that point may have
    started the command on the far side and is raised as it is.
    """


class RemoteLaunchStageError(RuntimeError):
    """A launch stage the far side refused (bundle preflight, support or launch).

    Its message is the base spawner's, which can include far-side output
    (see :meth:`~.spawner.CodeSpaceSpawner._remote_failure_detail`). It also carries
    value-free fields: ``stage`` (one of :data:`LAUNCH_STAGES`), the far-side
    ``returncode`` and whether stderr was ``stderr_present``. A boundary that
    must not echo far-side output builds its own error from those fields with
    :meth:`value_free`, never from the message.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str = "",
        returncode: int | None = None,
        stderr_present: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.returncode = returncode
        self.stderr_present = stderr_present

    def value_free(self) -> RemoteLaunchStageError:
        """A fresh error rendered only from validated fields, never the message."""
        stage = self.stage if type(self.stage) is str and self.stage in STAGE_TEXT else ""
        if not stage:
            return RemoteLaunchStageError("remote Session Host launch stage failed")
        rc = self.returncode if type(self.returncode) is int else None
        present = self.stderr_present if type(self.stderr_present) is bool else None
        text = STAGE_TEXT[stage]
        if rc is not None and present is not None:
            text += f" (rc={rc}, stderr {'present' if present else 'empty'})"
        return RemoteLaunchStageError(
            text, stage=stage, returncode=rc, stderr_present=present,
        )
