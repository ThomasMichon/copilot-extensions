"""Data models and path resolution for ``agent_cli_core.jobs``."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CE_PARENT_CLAIM_REF = "CE_PARENT_CLAIM_REF"
CE_JOB_ID = "CE_JOB_ID"

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJobScope:
    """Contain a spawned Windows process and its descendants in a kill-on-close Job."""

    def __init__(self, handle: int = 0) -> None:
        self._handle: int = handle

    @classmethod
    def open(cls) -> _WindowsJobScope:
        if sys.platform != "win32":
            return cls(0)
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            raise OSError("ctypes.windll is unavailable on Windows")
        k32 = windll.kernel32
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        raw_h = k32.CreateJobObjectW(None, None)
        if not raw_h:
            raise OSError("CreateJobObjectW failed while initializing job containment")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            ctypes.c_void_p(raw_h),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            k32.CloseHandle(ctypes.c_void_p(raw_h))
            raise OSError("SetInformationJobObject failed while configuring kill-on-close Job")
        return cls(int(raw_h))

    def assign(self, proc: subprocess.Popen[bytes]) -> None:
        if sys.platform != "win32":
            return
        windll = getattr(ctypes, "windll", None)
        proc_h = int(getattr(proc, "_handle", 0) or 0)
        if not self._handle or not proc_h or windll is None:
            raise OSError("Missing Windows Job or process handle for child assignment")
        ok = bool(
            windll.kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(self._handle), ctypes.c_void_p(proc_h)
            )
        )
        if not ok:
            raise OSError("AssignProcessToJobObject failed; refusing to resume uncontained child")

    def resume(self, proc: subprocess.Popen[bytes]) -> None:
        if sys.platform != "win32":
            return
        windll = getattr(ctypes, "windll", None)
        proc_h = int(getattr(proc, "_handle", 0) or 0)
        if not proc_h or windll is None:
            raise OSError("Missing Windows process handle for child resume")
        ntstatus = int(windll.ntdll.NtResumeProcess(ctypes.c_void_p(proc_h)))
        if ntstatus != 0:
            raise OSError(f"NtResumeProcess failed (ntstatus=0x{ntstatus & 0xFFFFFFFF:08x})")

    def terminate_and_close(self) -> None:
        windll = getattr(ctypes, "windll", None)
        if not self._handle or sys.platform != "win32" or windll is None:
            return
        h = ctypes.c_void_p(self._handle)
        self._handle = 0
        windll.kernel32.TerminateJobObject(h, 1)
        windll.kernel32.CloseHandle(h)

    def close(self) -> None:
        windll = getattr(ctypes, "windll", None)
        if not self._handle or sys.platform != "win32" or windll is None:
            return
        h = ctypes.c_void_p(self._handle)
        self._handle = 0
        windll.kernel32.CloseHandle(h)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_jobs_db_path(*, environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared SQLite-WAL job ledger path under durable home."""
    env = os.environ if environ is None else environ
    override = env.get("CE_JOBS_DB_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
    else:
        agent_home = env.get("AGENT_HOME", "").strip()
        home = Path(agent_home).expanduser() if agent_home else Path.home()
        base = home / ".copilot-extensions"
    return base / "state" / "jobs.sqlite3"


@dataclass(frozen=True)
class JobArtifact:
    """One emergent artifact produced inside an outer ``job run`` execution."""

    artifact_id: int
    job_id: str
    parent_claim_ref: str
    kind: str
    ref: str
    metadata: dict[str, object]
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "job_id": self.job_id,
            "parent_claim_ref": self.parent_claim_ref,
            "kind": self.kind,
            "ref": self.ref,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JobRecord:
    """Durable record of one outer-script job execution."""

    job_id: str
    name: str
    command: tuple[str, ...]
    cwd: str
    parent_claim_ref: str
    status: str
    pid: int | None
    returncode: int | None
    stdout_path: str
    stderr_path: str
    started_at: str
    ended_at: str | None
    idempotency_key: str | None = None
    owner_pid: int | None = None
    settling: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "name": self.name,
            "command": list(self.command),
            "cwd": self.cwd,
            "parent_claim_ref": self.parent_claim_ref,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "pid": self.pid,
            "returncode": self.returncode,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }
