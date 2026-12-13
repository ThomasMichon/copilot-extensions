"""Sacred process and daemon-instance PID identification for teardown guards."""

from __future__ import annotations

import os
from pathlib import Path

SACRED_PROCESS_STEMS = frozenset({"copilot", "session-host", "sshd"})
SACRED_DAEMON_SERVICES = frozenset({"agent-bridge-session-host"})


def _norm_path(raw: str) -> str:
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(raw)))
    except (OSError, ValueError):
        return os.path.normcase(raw.rstrip("\\/"))


def is_sacred_process_name(raw_name: object) -> bool:
    """Return True when ``raw_name`` names a sacred executable (``copilot``, ``sshd``, etc.)."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        return False
    stem = Path(raw_name.strip()).name.lower().removesuffix(".exe")
    return stem in SACRED_PROCESS_STEMS


def registered_sacred_daemon_pids() -> set[int]:
    """Return live PIDs registered as interpreter-backed sacred daemons (e.g. Session Host)."""
    sacred: set[int] = set()
    try:
        from agent_procutil import _daemon_instance_store as store
        from agent_procutil._daemon_instance_identity import identity_state
        from agent_procutil.daemon_instances import REGISTRY_ENV, default_registry_root
    except Exception:
        return sacred
    roots: list[Path] = []
    env_root = os.environ.get(REGISTRY_ENV, "").strip()
    if env_root:
        roots.append(Path(env_root))
    try:
        roots.append(default_registry_root())
    except Exception:
        pass
    seen_roots: set[str] = set()
    for root in roots:
        norm_r = _norm_path(str(root))
        if norm_r in seen_roots or not root.is_dir():
            continue
        seen_roots.add(norm_r)
        try:
            entries = list(root.glob("*.instance"))
        except OSError:
            continue
        for entry in entries:
            try:
                rec = store._read(entry)
                if rec.get("service") not in SACRED_DAEMON_SERVICES:
                    continue
                if rec.get("state") not in {"bound", "running"}:
                    continue
                pid = int(rec.get("pid") or 0)
                birth = rec.get("birth") or ""
                if pid > 0 and birth and identity_state(pid, birth) == "matching":
                    sacred.add(pid)
            except Exception:
                continue
    return sacred
