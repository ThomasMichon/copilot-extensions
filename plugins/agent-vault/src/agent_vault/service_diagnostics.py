"""Secret-free memory and request diagnostics for the long-lived Vault service.

The service keeps no request history: these counters are cumulative totals with
a bounded label set, and allocation reports name source lines, never values.
"""

from __future__ import annotations

import ctypes
import gc
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any

DIAGNOSTICS_VERSION = 1
MAX_LABELS = 64
OVERFLOW_LABEL = "(other)"
UNRECOGNIZED_LABEL = "(unrecognized)"
MAX_TRACE_FRAMES = 25
DEFAULT_TOP = 20
MAX_TOP = 100
OPERATIONS = ("status", "trace-start", "trace-snapshot", "trace-stop", "trim")
BUILTIN_ACTIONS = frozenset({
    "ping", "stop", "handoff-export", "git-credential", "seal", "unseal", "kek-list",
    "set-password", "identity-key-setup", "ssh-key-prepare", "ssh-key-read",
    "cache-observation", "diagnostics", "export-key-nonactivating", "import-key-create-only",
    "cache-maintenance", "get", "has", "lock", "unlock", "search", "add", "import-key",
    "export-key", "list", "ls", "show", "set-username", "remove", "rm", "move", "mv", "copy", "cp",
})


def _label(action: object) -> str:
    """Name a known action; never retain caller-supplied text that names nothing."""
    if not isinstance(action, str) or not action:
        return UNRECOGNIZED_LABEL
    if action in BUILTIN_ACTIONS:
        return action
    try:
        from .extensions import get_registry

        if get_registry().action(action) is not None:
            return action
    except Exception:  # noqa: BLE001 -- a broken registry must not break request accounting
        pass
    return UNRECOGNIZED_LABEL


class RequestCounters:
    """Cumulative per-action request counts, failures and handler seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._actions: dict[str, list[float]] = {}

    def record(self, action: object, ok: bool, seconds: float) -> None:
        label = _label(action)
        with self._lock:
            totals = self._actions.get(label)
            if totals is None:
                if len(self._actions) >= MAX_LABELS:
                    label = OVERFLOW_LABEL
                totals = self._actions.setdefault(label, [0, 0, 0.0])
            totals[0] += 1
            totals[1] += 0 if ok else 1
            totals[2] += max(seconds, 0.0)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            actions = {
                label: {"count": int(count), "failed": int(failed), "seconds": round(seconds, 3)}
                for label, (count, failed, seconds) in sorted(self._actions.items())
            }
        return {
            "uptime_seconds": round(time.monotonic() - self._started, 1),
            "requests": sum(item["count"] for item in actions.values()),
            "actions": actions,
        }


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    return getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)


def _windows_memory(kernel32: Any) -> dict[str, int]:
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
    if not kernel32.K32GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb,
    ):
        return {}
    return {
        "rss_bytes": int(counters.WorkingSetSize),
        "peak_rss_bytes": int(counters.PeakWorkingSetSize),
        "private_bytes": int(counters.PrivateUsage),
    }


_PROC_STATUS_FIELDS = {
    "VmRSS": "rss_bytes", "VmHWM": "peak_rss_bytes", "RssAnon": "anon_bytes",
}


def process_memory(
    status_path: Path = Path("/proc/self/status"), platform: str | None = None,
) -> dict[str, int]:
    """Best-effort resident, peak and anonymous/private memory, in bytes."""
    if (platform or sys.platform) == "win32":
        try:
            return _windows_memory(_kernel32())
        except (AttributeError, OSError, ValueError):
            return {}
    memory: dict[str, int] = {}
    try:
        for line in status_path.read_text(encoding="ascii", errors="replace").splitlines():
            name, _, value = line.partition(":")
            fields = value.split()
            if name in _PROC_STATUS_FIELDS and len(fields) == 2 and fields[1] == "kB" and fields[0].isdigit():
                memory[_PROC_STATUS_FIELDS[name]] = int(fields[0]) * 1024
            elif name == "Threads" and len(fields) == 1 and fields[0].isdigit():
                memory["native_threads"] = int(fields[0])
    except OSError:
        pass
    if sys.platform != "win32" and "peak_rss_bytes" not in memory:
        try:
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            memory["peak_rss_bytes"] = peak if sys.platform == "darwin" else peak * 1024
        except (ImportError, OSError, ValueError):
            pass
    return memory


def _runtime_status() -> dict[str, Any]:
    tracing = tracemalloc.is_tracing()
    traced, traced_peak = tracemalloc.get_traced_memory() if tracing else (0, 0)
    return {
        "python_threads": threading.active_count(),
        "allocated_blocks": sys.getallocatedblocks(),
        "gc_counts": list(gc.get_count()),
        "gc_collections": [stats.get("collections", 0) for stats in gc.get_stats()],
        "gc_tracked_objects": len(gc.get_objects()),
        "tracemalloc": {
            "tracing": tracing,
            "frames": tracemalloc.get_traceback_limit() if tracing else 0,
            "traced_bytes": traced,
            "traced_peak_bytes": traced_peak,
        },
    }


def _bounded_int(value: object, default: int, upper: int) -> int:
    return min(max(value, 1), upper) if type(value) is int else default


def _where(frame: tracemalloc.Frame) -> str:
    return f"{'/'.join(Path(frame.filename).parts[-3:])}:{frame.lineno}"


class ServiceDiagnostics:
    """Owns the counters and an optional allocation-trace baseline."""

    def __init__(self) -> None:
        self.requests = RequestCounters()
        self._trace_lock = threading.Lock()
        self._baseline: tracemalloc.Snapshot | None = None

    def ping_summary(self) -> dict[str, Any]:
        return {**process_memory(), "requests": self.requests.snapshot()["requests"]}

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        operation = request.get("op", "status")
        if operation not in OPERATIONS:
            return {"ok": False, "error": "Unknown diagnostics op", "operations": list(OPERATIONS)}
        with self._trace_lock:
            result: dict[str, Any] = {"ok": True, "op": operation}
            if operation == "trace-start":
                result["started"] = not tracemalloc.is_tracing()
                if result["started"]:
                    tracemalloc.start(_bounded_int(request.get("frames"), 1, MAX_TRACE_FRAMES))
                    self._baseline = None
            elif operation == "trace-stop":
                result["stopped"] = tracemalloc.is_tracing()
                tracemalloc.stop()
                self._baseline = None
            elif operation == "trace-snapshot":
                if not tracemalloc.is_tracing():
                    return {"ok": False, "error": "tracemalloc is not tracing; run op trace-start first"}
                result["allocations"] = self._top(_bounded_int(request.get("top"), DEFAULT_TOP, MAX_TOP))
            elif operation == "trim":
                result["trim"] = self._trim(collect=request.get("collect") is True)
            result["memory"] = process_memory()
            result["runtime"] = _runtime_status()
            result["requests"] = self.requests.snapshot()
            return result

    def _top(self, limit: int) -> dict[str, Any]:
        snapshot = tracemalloc.take_snapshot().filter_traces(
            (tracemalloc.Filter(False, tracemalloc.__file__),),
        )
        baseline, self._baseline = self._baseline, snapshot
        if baseline is None:
            stats = snapshot.statistics("lineno")
            return {
                "compared_to_previous": False,
                "top": [
                    {"where": _where(stat.traceback[0]), "size_bytes": stat.size, "count": stat.count}
                    for stat in stats[:limit]
                ],
            }
        diffs = snapshot.compare_to(baseline, "lineno")
        return {
            "compared_to_previous": True,
            "top": [
                {
                    "where": _where(diff.traceback[0]), "size_bytes": diff.size, "count": diff.count,
                    "size_diff_bytes": diff.size_diff, "count_diff": diff.count_diff,
                }
                for diff in diffs[:limit]
            ],
        }

    @staticmethod
    def _trim(*, collect: bool) -> dict[str, Any]:
        before = process_memory().get("rss_bytes")
        collected = gc.collect() if collect else None
        if not sys.platform.startswith("linux"):
            return {"supported": False, "collected": collected, "rss_before_bytes": before}
        try:
            released = bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
        except (AttributeError, OSError):
            return {"supported": False, "collected": collected, "rss_before_bytes": before}
        return {
            "supported": True, "collected": collected, "released": released,
            "rss_before_bytes": before, "rss_after_bytes": process_memory().get("rss_bytes"),
        }
