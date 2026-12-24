"""Explicit slot and front-door recovery for Manager self-installation."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .self_install_frontdoor_files import staged_output

log = logging.getLogger(__name__)


def recover_frontdoors(
    publication: Any,
    root: Path,
    baseline: Mapping[Path, Any],
    contents: Mapping[Path, bytes | None],
    published: Mapping[Path, Any],
    replace: Callable[[Path, Path], None],
) -> None:
    """Restore only the exact front doors created by this uncommitted attempt."""
    with publication.target_leases(root, list(published)):
        for path, created in published.items():
            if publication.state_path(path) != created:
                raise RuntimeError(f"Manager publication changed during recovery: {path}")
        for path in published:
            if baseline[path] is None:
                path.unlink()
            else:
                before = contents[path]
                if before is None:
                    raise RuntimeError(f"Manager recovery preimage is missing: {path}")
                with staged_output(
                    path, before, mode=baseline[path].mode & 0o7777, suffix=".recover",
                ) as temporary:
                    replace(temporary, path)


def reap_stranded_cutover_passive(
    root: Path, slot: Path, mux_daemon_cutover: Any,
) -> str | None:
    """Run under the caller's install lease; leave the recovery record intact."""
    try:
        try:
            slot.lstat()
        except FileNotFoundError:
            return None
        from zdd import breadcrumb

        record = breadcrumb.read_breadcrumb(mux_daemon_cutover.routing_dir(root))
        result = mux_daemon_cutover._reap_abandoned_passive(root, record)
        if not isinstance(result, dict) or result.get("refused"):
            reason = "native passive custody refused; version slot retained"
        else:
            candidate = (record or {}).get("new_pid")
            if type(candidate) is not int or candidate <= 0:
                return None
            if candidate not in mux_daemon_cutover._iter_mux_daemon_pids():
                return None
            reason = "passive daemon exit unconfirmed; version slot retained"
    except Exception as exc:
        reason = f"native passive recovery unavailable ({type(exc).__name__}); version slot retained"
    log.error(reason)
    return reason
