"""Native, provider-neutral original-request retention and recovery."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import json
import uuid

from rich.text import Text

from worktree_manager.form_requests import (
    observe_request, prepared_record, recovery_records, recovery_text,
    request_contract, resolve_request, retain_request,
)
from worktree_manager.form_draft_storage import write_record
from .engine_dialogs import TaskMenuScreen
from .pivot_manifest import PivotAction, RegisteredPivot
from .registered_scopes import action_scopes, read_scope


def _toast_excerpt(output: str, *, limit: int = 140) -> str:
    stripped = (output or "").strip()
    if stripped:
        candidate = stripped
        first_line, _, rest = candidate.partition("\n")
        if first_line.strip().lower() in {"stdout:", "stderr:"}:
            candidate = rest.strip()
        if candidate.startswith(("{", "[")):
            try:
                parsed = json.loads(candidate)
            except ValueError:
                pass
            else:
                if isinstance(parsed, (dict, list)):
                    return ""
    for raw_line in (output or "").splitlines():
        line = " ".join(raw_line.split())
        if (
            not line
            or line.lower() in {"stdout:", "stderr:"}
            or line in {"{", "[", "}", "]", "},", "],"}
            or line.endswith(("{", "["))
        ):
            continue
        return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


_OBSERVATION_WARNING_PREFIX = "Command completed; local observation could not be retained:"


def _observation_warning_line(output: str) -> str:
    for raw_line in (output or "").splitlines():
        line = " ".join(raw_line.split())
        if line.startswith(_OBSERVATION_WARNING_PREFIX):
            return line
    return ""


def _format_receipt_toast(
    title: str,
    *,
    ok: bool,
    output: str,
    retained_path: Path | None,
) -> str:
    if not ok:
        warning = _observation_warning_line(output)
        if warning:
            trimmed = warning if len(warning) <= 140 else warning[:139] + "…"
            if retained_path is not None:
                return (
                    f"{title} — {trimmed}\n"
                    f"Check the owner's receipt via Ctrl+Shift+R ({retained_path.name})"
                )
            return f"{title} — {trimmed}\nCheck the owner's receipt via Ctrl+Shift+R"
    outcome = "command completed" if ok else "command failed"
    excerpt = _toast_excerpt(output)
    headline = f"{title} — {outcome}: {excerpt}" if excerpt else f"{title} — {outcome}"
    if retained_path is not None:
        if ok:
            return f"{headline}\nReceipt retained ({retained_path.name}; Ctrl+Shift+R)"
        return f"{headline}\nRetained at {retained_path} (Ctrl+Shift+R)"
    return headline


def _retire_submitted_drafts(
    draft_cleanup: Any,
    draft_path: Any,
    task_id: Any,
    draft_binding: Any,
) -> list[tuple[Path | None, OSError]]:
    """Retire local editable drafts without pushing a blocking modal on OSError."""
    from .steering import _steer_draft_path

    failures: list[tuple[Path | None, OSError]] = []
    owner = getattr(draft_cleanup, "__self__", None) if draft_cleanup is not None else None
    if owner is not None and hasattr(owner, "_draft_files"):
        paths = list(getattr(owner, "_draft_files", ()))
        if isinstance(draft_path, Path) and draft_path not in paths:
            paths.append(draft_path)
        removed: set[Path] = set()
        for path in set(paths):
            try:
                path.unlink(missing_ok=True)
                removed.add(path)
            except OSError as error:
                failures.append((path, error))
        owner._draft_files = [path for path in owner._draft_files if path not in removed]
        automatic = getattr(owner, "_automatic_draft_files", None)
        if isinstance(automatic, set):
            automatic.difference_update(removed)
        return failures
    if draft_cleanup is not None:
        try:
            draft_cleanup()
        except OSError as error:
            failures.append((draft_path if isinstance(draft_path, Path) else None, error))
        return failures
    if task_id:
        path = _steer_draft_path(str(task_id), draft_binding)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                failures.append((path, error))
    return failures


class RetainedResponsesMenu(TaskMenuScreen):
    CSS = """
    RetainedResponsesMenu #task-frame { max-height: 90%; }
    RetainedResponsesMenu OptionList { max-height: 12; overflow-y: auto; }
    RetainedResponsesMenu #task-desc { max-height: 4; overflow-y: auto; }
    """


def current_request_registrations() -> list[RegisteredPivot]:
    from . import pivots
    from .task_category_filter import combine_task_categories

    report = pivots.scan_pivot_registry(materialize=False, previous={})
    attributed = [
        contribution.pivot for contribution in report.contributions
        if contribution.owner and contribution.pivot is not None
    ]
    combined: list[dict[str, Any]] = combine_task_categories([  # type: ignore[no-untyped-call]
        {"label": reg.label, "kind": "registered", "pivot": reg}
        for reg in attributed
    ])
    return [
        pivot for item in combined
        if isinstance((pivot := item.get("pivot")), RegisteredPivot)
    ]


def current_request_action(
    contract: Mapping[str, Any],
) -> tuple[RegisteredPivot, PivotAction]:
    matches = [
        (reg, action) for reg in current_request_registrations()
        for action in (*reg.actions, *reg.view_actions)
        if action.form and action.form.get("request")
        and request_contract(reg, action) == contract
    ]
    if len(matches) != 1:
        raise ValueError("Original attributed provider/action unavailable or changed; recovery is read-only")
    return matches[0]


def run_retained_request(
    path: Path,
    record: dict[str, Any],
    *,
    receipt: bool = False,
    runtime: Any = None,
    scopes: Any = None,
) -> tuple[bool, str]:
    from . import pivots, tasks

    reg, action = resolve_request(record, current_request_registrations())
    if not receipt:
        write_record(path, record)
    ctx = {**record["context"], "prepared_request": record["prepared_request"]}
    form_spec = action.form or {}
    request_spec = form_spec.get("request")
    if not isinstance(request_spec, Mapping):
        raise ValueError("Original attributed provider/action unavailable or changed; recovery is read-only")
    template: Sequence[str] = request_spec["receipt"] if receipt else action.run
    argv = pivots.format_form_template(template, ctx, record["values"])
    runtime = runtime if runtime is not None else tasks.RegisteredPivotRuntime(reg)
    ok, output = runtime.run_resolved(argv, preserve_output=True, scopes=scopes)
    try:
        observe_request(
            path, operation="receipt" if receipt else "submit", ok=bool(ok), output=str(output),
        )
    except OSError as exc:
        return False, (
            f"{output}\n\nCommand completed; local observation could not be retained: {exc}."
            "\nThe original request remains retained. Check the owner's receipt."
        )
    return bool(ok), str(output)


class PivotFormRequestActionsMixin:
    if TYPE_CHECKING:
        app: Any
        screen: Any
        debug: str
        sel: Any

        def _pivot_runtime(self, reg: RegisteredPivot) -> Any: ...

        def stops(self) -> Any: ...

        def default_sel(self) -> Any: ...

        def _run_bg(
            self, label: str, work: Any, done: Any, *, quiet: bool = False
        ) -> None: ...

        def call_after_refresh(self, callback: Any) -> Any: ...

        def refresh(self, *args: Any, **kwargs: Any) -> Any: ...

    def _notify_toast(
        self,
        message: str,
        *,
        title: str,
        severity: str = "information",
        timeout: float | None = None,
    ) -> None:
        notify = getattr(self.app, "notify", None)
        if callable(notify):
            notify(
                message,
                title=title,
                severity=severity,
                timeout=timeout,
                markup=False,
            )

    def _prepare_pivot_form_submit(
        self,
        reg: RegisteredPivot,
        action: PivotAction,
        ctx: dict[str, Any],
        title: str,
        values: dict[str, Any],
        *,
        draft_binding: Any = None,
        draft_path: Any = None,
        draft_cleanup: Any = None,
    ) -> None:
        from . import pivots
        from .steering import SubmitErrorScreen, _steer_drafts_dir

        contract = request_contract(reg, action)
        ctx, values = deepcopy(ctx), deepcopy(values)
        ctx["request_id"] = uuid.uuid4().hex
        runtime = self._pivot_runtime(reg)
        self.debug = f"{action.label} · submitting {title}…"
        self._notify_toast(
            f"Submitting {title}…",
            title=action.label,
            severity="information",
            timeout=5,
        )

        def work() -> tuple[bool, str, tuple[Path, dict[str, Any]] | None]:
            try:
                current_reg, current_action = current_request_action(contract)
                form_spec = current_action.form or {}
                spec = form_spec["request"]
                if not isinstance(spec, Mapping):
                    raise ValueError("Missing request contract")
                argv = pivots.format_form_template(spec["prepare"], ctx, values)
                ok, output = runtime.run_json_resolved(
                    argv, scopes=action_scopes(ctx)  # type: ignore[no-untyped-call]
                )
                if not ok:
                    return False, str(output), None
                record = prepared_record(
                    current_reg, current_action, ctx, values, draft_binding, json.loads(output),
                )
                path = retain_request(_steer_drafts_dir(), record)
                return True, "", (path, record)
            except Exception as exc:
                return False, f"{type(exc).__name__}: {exc}", None

        def done(result: tuple[bool, str, tuple[Path, dict[str, Any]] | None]) -> None:
            ok, output, retained = result
            if not ok or retained is None:
                self.debug = "Preparation failed; no submit invoked"
                detail = output + "\nNo submit invoked; local response retained."
                app_screen = getattr(self.app, "screen", None)
                own_screen = getattr(self, "screen", None)
                if app_screen is None or app_screen is own_screen:
                    self.app.push_screen(SubmitErrorScreen(action.label, detail, draft_path))
                else:
                    excerpt = _toast_excerpt(output) or "preparation failed"
                    self._notify_toast(
                        f"{title}: {excerpt}\nNo submit invoked; local response retained.",
                        title=f"{action.label} failed",
                        severity="error",
                        timeout=12,
                    )
                return
            self._submit_prepared_pivot_form(
                reg, action, ctx, title, retained,
                draft_binding=draft_binding,
                draft_path=draft_path,
                draft_cleanup=draft_cleanup,
            )

        self._run_bg("Preparing original request", work, done, quiet=True)

    def _submit_prepared_pivot_form(
        self,
        reg: RegisteredPivot,
        action: PivotAction,
        ctx: dict[str, Any],
        title: str,
        retained_request: tuple[Path, dict[str, Any]],
        *,
        draft_binding: Any = None,
        draft_path: Any = None,
        draft_cleanup: Any = None,
    ) -> None:
        runtime = self._pivot_runtime(reg)
        task_id = ctx.get("task_id")
        scope = read_scope(reg, str(ctx.get("machine") or ""))  # type: ignore[no-untyped-call]
        retained_path, _record = retained_request

        def _work() -> tuple[bool, str]:
            try:
                ok, msg = run_retained_request(
                    *retained_request, runtime=runtime,
                    scopes=action_scopes(ctx),  # type: ignore[no-untyped-call]
                )
            except Exception as exc:
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            else:
                try:
                    runtime.invalidate(scope)
                except Exception:
                    pass
            return ok, msg

        def _done(result: tuple[bool, str]) -> None:
            ok, msg = result
            if hasattr(self, "stops") and self.sel not in self.stops():
                self.sel = self.default_sel()
            short = _toast_excerpt(msg, limit=80)
            if ok:
                cleanup_failures = _retire_submitted_drafts(
                    draft_cleanup, draft_path, task_id, draft_binding,
                )
                try:
                    runtime.ensure(scope)
                except Exception:
                    pass
                self.refresh()
                self.debug = f"{action.label} · {title}" + (f" — {short}" if short else "")
                self._notify_toast(
                    _format_receipt_toast(title, ok=True, output=msg, retained_path=retained_path),
                    title=action.label,
                    severity="information",
                    timeout=8,
                )
                if cleanup_failures:
                    detail = "; ".join(
                        f"{path}: {error}" if path is not None else str(error)
                        for path, error in cleanup_failures
                    )
                    self._notify_toast(
                        f"Local draft cleanup failed (undeleted draft kept): {detail}",
                        title="Local recovery cleanup",
                        severity="warning",
                        timeout=10,
                    )
            else:
                self.debug = f"{action.label} failed · {short or 'see retained response'}"
                self._notify_toast(
                    _format_receipt_toast(title, ok=False, output=msg, retained_path=retained_path),
                    title=f"{action.label} failed",
                    severity="error",
                    timeout=12,
                )

        self._run_bg(action.label, _work, _done, quiet=True)

    def action_recover_forms(self) -> None:
        from .steering import _steer_drafts_dir

        def done(records: list[tuple[Path, dict[str, Any], str]]) -> None:
            if not records:
                self.debug = "No retained form responses or original requests"
                return
            menu = SimpleNamespace(
                label="Retained form responses", title_field="title", id_field="id",
                worktree_field=None, subtitle_field=None,
            )
            choices = [
                SimpleNamespace(
                    label=Text(f"{record.get('task_id') or path.stem} - {diagnostic or 'Original request'}"),
                    description=Text(f"{diagnostic or 'Inspect, check receipt or retry the identical request'}\n{path}"),
                )
                for path, record, diagnostic in records
            ]

            def selected(index: int | None) -> None:
                if index is not None:
                    self._open_form_recovery(*records[index])

            self.app.push_screen(RetainedResponsesMenu(
                menu, {"title": "Original requests and previous values"}, choices,
            ), selected)

        self._run_bg(
            "Reading retained responses", lambda: recovery_records(_steer_drafts_dir()),
            done, quiet=True,
        )

    def _open_form_recovery(
        self, path: Path, record: dict[str, Any], diagnostic: str
    ) -> None:
        def work() -> str:
            if diagnostic:
                return diagnostic
            try:
                resolve_request(record, current_request_registrations())
                return ""
            except Exception as exc:
                return f"{type(exc).__name__}: {exc}"

        self._run_bg(
            "Resolving original provider", work,
            lambda detail: self._show_form_recovery(path, record, detail), quiet=True,
        )

    def _show_form_recovery(
        self, path: Path, record: dict[str, Any], diagnostic: str
    ) -> None:
        menu = SimpleNamespace(
            label="Original request recovery", title_field="title", id_field="id",
            worktree_field=None, subtitle_field="diagnostic",
        )
        choices = [SimpleNamespace(
            label="Inspect retained values and command observations",
            description=Text(diagnostic or "Read-only local data; not proof of owner acceptance."),
        )]
        if not diagnostic:
            choices.extend([
                SimpleNamespace(
                    label="Check original receipt",
                    description="Explicit read-only owner query. A missing/failed read retains uncertainty.",
                ),
                SimpleNamespace(
                    label="Retry identical original request",
                    description="Requires confirmation; retains original identity, values, scope and consent.",
                ),
            ])

        def selected(index: int | None) -> None:
            if index == 0:
                from .configuration_form import CommandResultScreen
                screen: Any = CommandResultScreen(  # type: ignore[no-untyped-call]
                    "Retained form response", context=str(path), return_label="Return to Manager",
                )
                self.app.push_screen(screen)

                def work() -> tuple[bool, str]:
                    try:
                        return True, recovery_text(path, record, diagnostic)
                    except Exception as exc:
                        return False, f"{type(exc).__name__}: {exc}\nOriginal request retained at: {path}"

                self.call_after_refresh(lambda: self._run_bg(
                    "Reading original request", work,
                    lambda result: screen.complete(*result), quiet=True,
                ))
            elif index == 1:
                self._run_form_recovery(path, record, receipt=True)
            elif index == 2:
                from .engine_action_confirm import ActionConfirmScreen
                self.app.push_screen(
                    ActionConfirmScreen(
                        f"identical original request for {record.get('task_id')!r}; "
                        "do not send a new answer or bind to the current card"
                    ),
                    lambda confirmed: self._run_form_recovery(path, record) if confirmed else None,
                )

        self.app.push_screen(RetainedResponsesMenu(
            menu, {"title": str(record.get("task_id") or path.stem), "diagnostic": diagnostic}, choices,
        ), selected)

    def _run_form_recovery(
        self, path: Path, record: dict[str, Any], *, receipt: bool = False
    ) -> None:
        from .configuration_form import CommandResultScreen

        label = "Check original receipt" if receipt else "Retry identical original request"
        screen: Any = CommandResultScreen(  # type: ignore[no-untyped-call]
            label, context=str(path), return_label="Return to Manager"
        )
        self.app.push_screen(screen)

        def work() -> tuple[bool, str, RegisteredPivot | None]:
            try:
                reg: RegisteredPivot | None = (
                    None if receipt else resolve_request(record, current_request_registrations())[0]
                )
                ok, output = run_retained_request(path, record, receipt=receipt)
                return ok, output, reg
            except Exception as exc:
                return False, f"{type(exc).__name__}: {exc}", None

        def done(result: tuple[bool, str, RegisteredPivot | None]) -> None:
            ok, output, reg = result
            if reg is not None:
                try:
                    runtime = self._pivot_runtime(reg)
                    scope = read_scope(  # type: ignore[no-untyped-call]
                        reg, str(record["context"].get("machine") or "")
                    )
                    runtime.invalidate(scope)
                    runtime.ensure(scope)
                    self.refresh()
                except Exception as exc:
                    output += f"\nTask display refresh failed: {type(exc).__name__}: {exc}"
            screen.complete(ok, (
                f"{output}\n\nOriginal request retained at: {path}\n"
                "Command completion is not proof of acceptance, original-wake delivery or consumption."
            ))
            self.debug = label + (" complete" if ok else " failed; original uncertainty retained")

        self.call_after_refresh(lambda: self._run_bg(label, work, done, quiet=True))
