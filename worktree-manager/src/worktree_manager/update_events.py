"""Fail-open update-run telemetry for ``worktree-manager update``.

The Manager normally owns the run: it creates it, exports the run identity to
the engine it drives (``agent-worktrees update --no-manager`` joins as a
participant), maps the engine's exit code through the shared table, and writes
the final status. Without the library every method is a no-op that keeps the
legacy return code.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator

try:
    from update_telemetry.human import HumanOperation, current_operation
except ImportError:  # older runtimes retain their original output
    _human_operation = None
else:
    _human_operation = HumanOperation

try:
    import update_telemetry as telemetry
except ImportError:  # pragma: no cover - a slot built before the library existed
    _ut = None
else:
    _ut = telemetry


class UpdateRun:
    """The Manager's view of one update run."""

    def __init__(
        self, *, trigger: str = "manual", automatic_trigger: str | None = None,
    ) -> None:
        self._human = _human_operation("update/manager") if _human_operation is not None else None
        self._self_update_human: HumanOperation | None = None
        self._suite_failure: tuple[str, str, bool] | None = None
        if self._human is not None:
            self._human.__enter__()
        try:
            self._run: telemetry.Run | None = (
                _ut.Run.from_env_or_new("manager", trigger=trigger) if _ut is not None else None
            )
            if self._run is not None and self._run.is_owner and automatic_trigger is not None:
                self._run.emit(
                    "run", "manager", "info", action="automatic_trigger",
                    details={"automatic_trigger": automatic_trigger},
                )
        except BaseException as exc:
            if self._human is not None:
                self._human.__exit__(type(exc), exc, exc.__traceback__)
            raise

    def child_environment(self, environment: dict[str, str] | None) -> dict[str, str] | None:
        """Retain this invocation when bootstrap supplied an earlier environment snapshot."""
        if environment is None or self._run is None or not self._run.enabled:
            return environment
        return {
            **environment,
            telemetry.ENV_RUN_ID: self._run.run_id,
            telemetry.ENV_EVENTS: str(self._run.events_path),
            telemetry.ENV_OWNER: self._run.owner,
        }

    @contextlib.contextmanager
    def self_update_phase(self) -> Iterator[None]:
        phase = (
            self._run.phase("manager_self_update", action="self_update")
            if self._run is not None else contextlib.nullcontext()
        )
        scope = (
            _human_operation("manager_self_update")
            if _human_operation is not None else contextlib.nullcontext()
        )
        with scope as human, phase as result:
            self._self_update_human = human
            try:
                yield
                if result is not None and self._suite_failure is not None:
                    code, detail, _ = self._suite_failure
                    result.outcome = telemetry.COMMAND_FAILED
                    result.error = {"code": code, "message": detail}
            finally:
                self._self_update_human = None

    def say(self, message: str, *, state: str | None = None) -> None:
        if self._human is not None:
            operation = current_operation() or self._human
            operation.progress(message, state=state)
        else:
            print(message)

    def record_self_update(self, action: str, cutover_failed: bool, detail: str | None,
                           *, engine_pending: bool = False) -> None:
        """Report the phase now; a suite failure determines the exit only if the engine succeeds."""
        state = (
            "failed" if cutover_failed or action == "error" else "done" if action == "updated"
            else "current" if action == "already-current"
            else "skipped"
        )
        if self._self_update_human is not None:
            self._self_update_human.complete(state, detail or "")
        if engine_pending and (cutover_failed or action == "error"):
            code = "cutover_failed" if cutover_failed else "self_update_failed"
            self._suite_failure = (code, detail or "", action == "updated")
            return
        if self._run is None:
            return
        required, error = True, None
        if cutover_failed:
            outcome, error = telemetry.COMMAND_FAILED, {"code": "cutover_failed", "message": detail or ""}
        elif action == "error":
            outcome, error = telemetry.COMMAND_FAILED, {"code": "self_update_failed", "message": detail or ""}
        elif action == "auth_required":
            outcome, error = telemetry.AUTH_REQUIRED, {"code": "auth_required", "message": detail or ""}
        elif action in ("updated", "already-current"):
            outcome = telemetry.VERIFIED_CURRENT
        else:
            required = False
            outcome = telemetry.SKIPPED
        self._run.target("manager_self_update", "manager", outcome, required=required,
                         changed=action == "updated", detail=detail, error=error)

    def _settle_suite_failure(self, rc: int) -> int:
        if self._suite_failure is None:
            return rc
        code, detail, changed = self._suite_failure
        self._suite_failure = None
        if self._run is not None:
            self._run.target("manager_self_update", "manager", telemetry.COMMAND_FAILED,
                             required=rc == 0, changed=changed, detail=detail,
                             error={"code": code, "message": detail})
        return rc or 1

    def record_engine_error(self, message: str, *, missing: bool,
                            cause: BaseException | None = None) -> None:
        """The engine could not be run at all (absent, or failed to start).

        A launch failure is classified by its underlying ``OSError`` cause, so
        a sharing violation stays ``blocked_by_lock`` and permission or I/O
        errors keep their own codes.
        """
        if self._run is None:
            return
        if missing:
            outcome, error = telemetry.CONFIGURATION_LIMITATION, {"code": "engine_missing"}
        elif isinstance(cause, OSError):
            outcome, error = telemetry.classify_exception(cause, op="engine_launch")
        else:
            outcome, error = telemetry.COMMAND_FAILED, {"code": "engine_error"}
        error["message"] = message
        self._run.target("runtime_reconcile", "engine", outcome, detail=message, error=error)

    def record_admission_error(self, message: str, *, locked: bool) -> None:
        if self._run is None:
            return
        outcome = telemetry.BLOCKED_BY_LOCK if locked else telemetry.CONFIGURATION_LIMITATION
        code = "update_transaction_held" if locked else "automatic_policy_refused"
        self._run.target(
            "lock", "manager", outcome, action="update_admission", detail=message,
            error={"code": code, "message": message},
        )

    def finish(self, rc: int) -> int:
        """Close the run; ``rc`` is mapped through the shared exit-code table.

        A generic failure (1) defers to its more specific recorded outcome,
        but not to an independent Manager authentication failure.
        """
        try:
            rc = self._settle_suite_failure(rc)
            if self._run is not None:
                outcome: str | None
                outcome, code = telemetry.outcome_for_exit_code(rc)
                if (
                    rc == 1 and telemetry.is_failure(self._run.outcome)
                    and self._run.outcome != telemetry.AUTH_REQUIRED
                ):
                    outcome = None
                rc = self._run.finish(outcome, error={"code": code} if code else None)
            if self._human is not None:
                self._human.complete("done" if rc == 0 else "failed", f"exit {rc}")
            return rc
        except BaseException as exc:
            if self._human is not None:
                self._human.complete("failed", f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if self._human is not None:
                self._human.__exit__(*sys.exc_info())

    def abort(self, exc: BaseException) -> None:
        try:
            self._settle_suite_failure(1)
            if self._run is not None:
                outcome, error = telemetry.classify_exception(exc)
                self._run.finish(outcome, error=error)
        finally:
            if self._human is not None:
                self._human.__exit__(type(exc), exc, exc.__traceback__)
