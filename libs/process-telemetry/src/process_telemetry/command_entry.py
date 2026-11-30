"""Same-interpreter module entry; no stream replacement or child process."""
from __future__ import annotations

import atexit
import contextvars
import json
import os
import re
import runpy
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from importlib.util import find_spec
from pathlib import Path
from typing import Any, NoReturn, cast

from .buffer import BufferedSink

_REPORTING: contextvars.ContextVar[int | None] = contextvars.ContextVar("command_report_pid", default=None)
_REPORT_OWNER: _ReportOwner | None = None
_REPORT_LOSS_PID: int | None = None
_REPORT_WARNED_PID: int | None = None
_LOGGING_PRELOADED = "logging" in sys.modules
_AUTOMATIC_REPORTS_SUPPORTED = sys.platform == "win32"
_ENTRY_TRACE_CODES = {
    "application-start": ("start", "entry", "Same-interpreter application dispatch started", "metadata-only"),
    "application-returned": ("finish", "completion", "Application entry returned; native exit and shutdown are separate", "metadata-only"),
    "application-system-exit": ("finish", "completion", "Application entry raised SystemExit; native exit and shutdown are separate", "metadata-only"),
    "application-interrupted": ("unknown", "completion", "Application entry was interrupted; final native result is unknown", "incomplete"),
    "application-exception": ("unknown", "completion", "Application entry raised an uncaught exception; final native result is unknown", "incomplete"),
}


@dataclass(frozen=True)
class _EntryTraceContext:
    command: str
    source: str
    directory: Path
    correlation_id: str
    parent_id: str | None
    links: tuple[tuple[str, str], ...]


def _warn_incomplete_reports() -> None:
    global _REPORT_WARNED_PID
    pid = os.getpid()
    if _REPORT_WARNED_PID == pid:
        return
    _REPORT_WARNED_PID = pid
    try:
        sys.stderr.write(
            "Automatic command evidence incomplete; accepted reports are not "
            "proof of persistence; inspect command-error discovery\n",
        )
    except Exception:
        pass


def _warn_report_losses() -> None:
    if _REPORT_LOSS_PID == os.getpid():
        _warn_incomplete_reports()


def _close_reports() -> None:
    if _REPORT_OWNER is not None:
        _REPORT_OWNER.close()
    _warn_report_losses()


# The SDK imports logging, whose shutdown hook must run before our final drain.
# Registration is inert until main explicitly starts an invocation owner.
atexit.register(_close_reports)
from .command_errors import (  # noqa: E402
    CommandErrorRecorder, current_recorder, recent_errors, recent_traces,
)


class _ReportOwner:
    def __init__(self, recorder: CommandErrorRecorder) -> None:
        self.recorder = recorder
        self.trace_recorder: CommandErrorRecorder | None = None
        self.trace_context: _EntryTraceContext | None = None
        self.pid = os.getpid()
        self.writer = BufferedSink(self._write).start()

    def _write(self, event: dict[str, Any]) -> None:
        token = _REPORTING.set(os.getpid())
        try:
            if "entry_trace" in event:
                context = self.trace_context
                if context is None:
                    raise ValueError("Application entry trace context is unavailable")
                if self.trace_recorder is None:
                    self.trace_recorder = CommandErrorRecorder(
                        context.command, context.source, directory=context.directory,
                        correlation_id=context.correlation_id,
                    )
                    self.trace_recorder.parent_id = context.parent_id
                kind, phase, message, completeness = _ENTRY_TRACE_CODES[event["entry_trace"]]
                if not self.trace_recorder._record_trace(
                    kind, event["entry_trace"], message,
                    phase=phase, exit_code=event["exit_code"],
                    elapsed_ms=event["elapsed_ms"], links=dict(context.links),
                    observed_at=event["observed_at"], completeness=completeness,
                    sequence=event["sequence"],
                ):
                    raise OSError("Application entry trace was not persisted")
                return
            recorder = CommandErrorRecorder(
                event["command"], event["source"], directory=Path(event["directory"]),
                correlation_id=event["correlation_id"],
            )
            recorder.parent_id = event["parent_id"]
            if not recorder.record(
                event["code"], event["message"], phase=event["phase"],
                completeness="metadata-only", observed_at=event["observed_at"],
            ):
                raise OSError("Automatic command report was not persisted")
        finally:
            _REPORTING.reset(token)

    def close(self) -> None:
        if self.pid != os.getpid() or self.writer.closed:
            return
        self.writer.drain(.25)
        self.writer.close()
        joined = self.writer.join(.25)
        counts = self.writer.stats()
        if (
            not joined or counts["accepted"] != counts["delivered"]
            or any(counts[key] for key in ("invalid", "full", "contended", "inactive"))
        ):
            _warn_incomplete_reports()
        _warn_report_losses()


def _warn_report_owner() -> None:
    try:
        sys.stderr.write("Automatic command evidence unavailable; original command continues\n")
    except Exception:
        pass


def _start_reports(recorder: CommandErrorRecorder) -> None:
    global _REPORT_OWNER
    if _REPORT_OWNER is None:
        _REPORT_OWNER = _ReportOwner(recorder)


def _report(code: str, message: str, *, phase: str) -> None:
    global _REPORT_LOSS_PID
    if _REPORTING.get() == os.getpid():
        return
    token = _REPORTING.set(os.getpid())
    try:
        recorder = current_recorder()
        owner = _REPORT_OWNER
        if recorder is not None and owner is not None and owner.pid == os.getpid():
            admission = owner.writer.offer({
                "command": recorder.command, "source": recorder.source,
                "correlation_id": recorder.correlation_id, "parent_id": recorder.parent_id,
                "directory": str(recorder.directory),
                "code": code, "message": message, "phase": phase, "observed_at": time.time(),
            })
            if admission != "accepted":
                _REPORT_LOSS_PID = os.getpid()
        elif recorder is not None:
            _REPORT_LOSS_PID = os.getpid()
    except Exception:
        _REPORT_LOSS_PID = os.getpid()
    finally:
        _REPORTING.reset(token)


def _install_error_reports() -> None:
    """Observe stdlib error owners without retaining their arbitrary values."""
    if getattr(sys, "_command_error_reports_installed", False):
        return
    parser_spec = find_spec("argparse")
    if (
        parser_spec is None or parser_spec.origin is None
        or parser_spec.origin != "frozen"
        and Path(parser_spec.origin).absolute() != Path(os.__file__).with_name("argparse.py").absolute()
    ):
        raise ImportError("The stdlib argument-parser owner is overridden")
    import argparse
    import logging
    previous_error = argparse.ArgumentParser.error
    previous_handlers = logging.Logger.callHandlers
    previous_thread = threading.excepthook
    previous_unraisable = sys.unraisablehook

    def parser_error(parser: argparse.ArgumentParser, message: str) -> NoReturn:
        categories = (
            ("unrecognized arguments:", "parser-unrecognized-arguments", "Unrecognized command arguments"),
            ("the following arguments are required:", "parser-required-arguments", "Required command arguments are missing"),
            ("argument ", "parser-invalid-argument", "Command argument validation failed"),
        )
        code, text = "parser-error", "Command argument parsing failed"
        for prefix, category, description in categories:
            if isinstance(message, str) and str.startswith(message, prefix):
                code, text = category, description
                break
        _report(code, text, phase="parser")
        previous_error(parser, message)

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        level = record.levelno
        if isinstance(level, int) and int.__int__(level) >= logging.ERROR:
            _report("error-log-record", "Application emitted an error-level logging report", phase="application")
        previous_handlers(logger, record)

    def thread_exception(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:
            _report("thread-exception", "A worker thread reported an uncaught exception", phase="application")
        previous_thread(args)

    def unraisable(args: Any) -> None:
        _report("unraisable-exception", "Python reported an unraisable exception", phase="completion")
        previous_unraisable(args)

    setattr(argparse.ArgumentParser, "error", parser_error)
    setattr(logging.Logger, "callHandlers", call_handlers)
    threading.excepthook = thread_exception
    sys.unraisablehook = unraisable
    setattr(sys, "_command_error_reports_installed", True)


def run_module(module: str, recorder: CommandErrorRecorder | None) -> None:
    """Preserve runpy/-m results; exclude unshaped exception values and locals."""
    # CPython's -m owner retains the real __main__ through atexit and threads.
    # Public run_module/run_path restore a temporary module on return instead.
    entry = cast(Callable[[str, bool], dict[str, Any]], getattr(runpy, "_run_module_as_main"))
    _run(lambda: entry(module, True), recorder)


def run_script(script: str, recorder: CommandErrorRecorder | None) -> None:
    """Execute a script without persisting its pathname or changing cwd."""
    def execute() -> None:
        filename = str(Path(script).absolute())
        namespace = sys.modules["__main__"].__dict__
        namespace.pop("main", None)  # Only the archive's imported entry alias.
        namespace.update(
            __file__=filename, __name__="__main__", __package__=None,
            __spec__=None, __cached__=None,
            __loader__=SourceFileLoader("__main__", filename),
        )
        try:
            with open(script, "rb") as source:
                data = source.read()
        except OSError as error:
            if recorder is not None:
                recorder.record(
                    "script-open-failed", f"Script open failed (errno {error.errno})",
                    phase="entry", exit_code=2,
                )
            sys.stderr.write(
                f"{sys.executable}: can't open file {filename!r}: "
                f"[Errno {error.errno}] {error.strerror}\n",
            )
            raise SystemExit(2) from None
        code = compile(data, filename, "exec", dont_inherit=True)
        exec(code, namespace)

    _run(execute, recorder)


def _run(action: Callable[[], object], recorder: CommandErrorRecorder | None) -> None:
    with recorder.activate() if recorder is not None else nullcontext():
        try:
            action()
        except SystemExit as error:
            code = _system_exit_code(error.code)
            if code and recorder is not None:
                recorder.record(
                    "nonzero-exit", "Application reported a nonzero result",
                    phase="completion", exit_code=code, completeness="metadata-only",
                )
            raise
        except KeyboardInterrupt:
            if recorder is not None:
                recorder.record(
                    "interrupted", "Invocation interrupted", phase="completion",
                    completeness="incomplete",
                )
            raise
        except BaseException as error:
            if recorder is not None:
                recorder.record(
                    "uncaught-exception", f"Uncaught {type(error).__name__}",
                    completeness="metadata-only",
                )
            raise


def _system_exit_code(code: object) -> int:
    return int.__int__(code) if isinstance(code, int) else 0 if code is None else 1


def _trace_entry(action: Callable[[], object], recorder: CommandErrorRecorder | None) -> None:
    """Offer entry observations to the already-qualified report writer."""
    owner = _REPORT_OWNER
    if (
        recorder is None or owner is None or owner.pid != os.getpid()
        or owner.recorder is not recorder or owner.trace_context is not None
    ):
        action()
        return
    started = time.monotonic()
    links: dict[str, str] = {}
    launch_id = os.environ.get("WORKTREE_LAUNCH_ID", "")
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", launch_id):
        links["launch_id"] = launch_id
    owner.trace_context = _EntryTraceContext(
        recorder.command, recorder.source, recorder.directory, recorder.correlation_id,
        recorder.parent_id, tuple(links.items()),
    )

    def observe(code: str, result: int | None = None) -> None:
        global _REPORT_LOSS_PID
        try:
            admission = owner.writer.offer({
                "entry_trace": code, "sequence": recorder._reserve_trace_sequence(),
                "exit_code": result, "elapsed_ms": (time.monotonic() - started) * 1000,
                "observed_at": time.time(),
            })
            if admission != "accepted":
                _REPORT_LOSS_PID = os.getpid()
        except Exception:
            _REPORT_LOSS_PID = os.getpid()

    observe("application-start")
    try:
        action()
    except SystemExit as error:
        observe("application-system-exit", _system_exit_code(error.code))
        raise
    except KeyboardInterrupt:
        observe("application-interrupted")
        raise
    except BaseException:
        observe("application-exception")
        raise
    else:
        observe("application-returned", 0)


def main() -> None:
    """Dispatch only the packaged entry protocol; application argv stays intact."""
    if sys.argv[1:2] in (["recent"], ["traces"]):
        # This reader's parser never receives application arguments.
        import argparse

        tracing = sys.argv[1] == "traces"
        parser = argparse.ArgumentParser(description="Read bounded local command evidence")
        parser.add_argument("--limit", type=int, default=20)
        if tracing:
            for name in ("command", "correlation-id", "attempt-id", "launch-id"):
                parser.add_argument("--" + name)
        args = parser.parse_args(sys.argv[2:])
        discovery = recent_traces(**vars(args)) if tracing else recent_errors(limit=args.limit)
        discovery["automatic_reports"] = {
            "supported": _AUTOMATIC_REPORTS_SUPPORTED, "scope": "reader-platform",
        }
        discovery["automatic_traces"] = {
            "supported": _AUTOMATIC_REPORTS_SUPPORTED, "scope": "reader-platform",
            "coverage": "same-interpreter-application-entry",
        }
        print(json.dumps(discovery, ensure_ascii=True))
        return
    if len(sys.argv) < 6 or sys.argv[1] not in {"run", "run-script"} or sys.argv[5] != "--":
        raise SystemExit("Expected: run|run-script <fixed-command> <fixed-source> <target> -- <arguments>")
    _, mode, command, source, target, _, *arguments = sys.argv
    recorder: CommandErrorRecorder | None
    try:
        recorder = CommandErrorRecorder(command, source)
    except Exception as error:
        recorder = None
        try:
            print(
                f"Command evidence initialization unavailable ({type(error).__name__}); "
                "original command continues",
                file=sys.stderr,
            )
        except Exception:
            pass
    # The process entry remains available to non-daemon threads and exit hooks;
    # nested activate() scopes still restore this containing invocation.
    setattr(sys, "_command_error_recorder", recorder)
    if recorder is not None:
        recorder.maintain()
    sys.argv = [target, *arguments]
    sys.modules["__main__"].__dict__.pop("main", None)
    # Match -m's search path, without leaving our archive ahead of app packages.
    if sys.path and sys.path[0].endswith(".pyz"):
        sys.path.pop(0)
    if not sys.flags.isolated and not getattr(sys.flags, "safe_path", False):
        sys.path.insert(0, os.getcwd() if mode == "run" else os.path.dirname(os.path.realpath(target)))
    if recorder is not None and _AUTOMATIC_REPORTS_SUPPORTED:
        try:
            _start_reports(recorder)
            _install_error_reports()
            if _LOGGING_PRELOADED:
                _report(
                    "report-shutdown-unavailable",
                    "Preloaded logging has unqualified shutdown report ordering",
                    phase="entry",
                )
        except Exception:
            if _REPORT_OWNER is not None:
                _report("report-adapter-unavailable", "Automatic stdlib error reports are unavailable", phase="entry")
            else:
                _warn_report_owner()
    _trace_entry(
        lambda: run_module(target, recorder) if mode == "run" else run_script(target, recorder),
        recorder,
    )
