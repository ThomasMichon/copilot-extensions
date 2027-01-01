"""Durable per-key restore receipts and explicit Stop markers for PSMux recovery."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from . import config as cfg, sessions, tracking

_VALID_RECEIPT_STATES = frozenset({"uncertain", "restored"})


class ReceiptStoreError(RuntimeError):
    """Unreadable or corrupt receipt history; never treat as empty or overwrite."""


def receipt_dir() -> Path:
    return cfg.install_dir() / "psmux-restore"


class RestoreReceiptStore:
    """Independently atomic per-key receipt files preventing duplicate restores.

    Each ``(worktree_id, head_session_id, resume_epoch)`` owns its own receipt
    file so concurrent restores across repositories cannot overwrite each other.
    Missing files mean no prior attempt; any unreadable, malformed, or schema-
    mismatched file raises :class:`ReceiptStoreError` so restoration fails
    closed without overwriting history or dispatching a duplicate.
    """

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory

    @property
    def directory(self) -> Path:
        return self._directory if self._directory is not None else receipt_dir() / "receipts"

    @staticmethod
    def key(worktree_id: str, head_session_id: str, resume_epoch: int) -> str:
        return f"{worktree_id}:{head_session_id}:{resume_epoch}"

    def entry_path(self, worktree_id: str, head_session_id: str, resume_epoch: int) -> Path:
        digest = hashlib.sha256(
            self.key(worktree_id, head_session_id, resume_epoch).encode("utf-8"),
        ).hexdigest()
        return self.directory / f"{digest}.json"

    def _validate_entry(
        self,
        data: object,
        *,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
    ) -> dict[str, Any]:
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or data.get("worktree_id") != worktree_id
            or data.get("head_session_id") != head_session_id
            or data.get("resume_epoch") != resume_epoch
            or data.get("state") not in _VALID_RECEIPT_STATES
        ):
            raise ReceiptStoreError("Invalid or mismatched restore receipt schema")
        return dict(data)

    def get(self, worktree_id: str, head_session_id: str, resume_epoch: int) -> dict[str, Any] | None:
        target = self.entry_path(worktree_id, head_session_id, resume_epoch)
        try:
            raw = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ReceiptStoreError(f"Unreadable restore receipt: {exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ReceiptStoreError(f"Malformed restore receipt JSON: {exc}") from exc
        return self._validate_entry(
            data, worktree_id=worktree_id, head_session_id=head_session_id,
            resume_epoch=resume_epoch,
        )

    def _write_temp(self, entry: dict[str, Any]) -> Path:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".receipt-", suffix=".tmp", dir=str(self.directory),
            )
        except OSError as exc:
            raise ReceiptStoreError(f"Could not create restore receipt temp file: {exc}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(entry, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise ReceiptStoreError(f"Could not write restore receipt temp file: {exc}") from exc
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return Path(tmp_name)

    def reserve_uncertain(
        self,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
        *,
        detail: str = "launch-dispatched",
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically claim one attempt; returns ``(reserved, entry)``."""
        target = self.entry_path(worktree_id, head_session_id, resume_epoch)
        entry: dict[str, Any] = {
            "version": 1,
            "worktree_id": worktree_id,
            "head_session_id": head_session_id,
            "resume_epoch": resume_epoch,
            "state": "uncertain",
            "detail": detail,
            "updated_at": time.time(),
        }
        tmp = self._write_temp(entry)
        try:
            try:
                os.link(tmp, target)
            except FileExistsError:
                existing = self.get(worktree_id, head_session_id, resume_epoch)
                if existing is None:
                    raise ReceiptStoreError("Restore receipt vanished during conflict check")
                return False, existing
            except OSError as exc:
                raise ReceiptStoreError(f"Could not reserve restore receipt: {exc}") from exc
            return True, entry
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def release_if_detail(
        self,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
        *,
        expected_detail: str,
    ) -> bool:
        """Release an un-dispatched pre-retirement reservation without touching uncertain launches."""
        try:
            existing = self.get(worktree_id, head_session_id, resume_epoch)
        except ReceiptStoreError:
            return False
        if (
            existing is None
            or existing.get("state") != "uncertain"
            or existing.get("detail") != expected_detail
        ):
            return False
        try:
            self.entry_path(worktree_id, head_session_id, resume_epoch).unlink()
            return True
        except OSError:
            return False

    def mark_detail(
        self,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
        *,
        detail: str,
    ) -> dict[str, Any]:
        """Atomically update an existing ``uncertain`` receipt's phase detail."""
        target = self.entry_path(worktree_id, head_session_id, resume_epoch)
        entry: dict[str, Any] = {
            "version": 1,
            "worktree_id": worktree_id,
            "head_session_id": head_session_id,
            "resume_epoch": resume_epoch,
            "state": "uncertain",
            "detail": detail,
            "updated_at": time.time(),
        }
        tmp = self._write_temp(entry)
        try:
            os.replace(tmp, target)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ReceiptStoreError(f"Could not update restore receipt: {exc}") from exc
        return entry

    def mark_restored(
        self,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
        *,
        detail: str = "",
    ) -> dict[str, Any]:
        """Atomically upgrade one reserved receipt file to ``restored``."""
        target = self.entry_path(worktree_id, head_session_id, resume_epoch)
        entry: dict[str, Any] = {
            "version": 1,
            "worktree_id": worktree_id,
            "head_session_id": head_session_id,
            "resume_epoch": resume_epoch,
            "state": "restored",
            "detail": detail,
            "updated_at": time.time(),
        }
        tmp = self._write_temp(entry)
        try:
            os.replace(tmp, target)
        except OSError as exc:
            raise ReceiptStoreError(f"Could not update restore receipt: {exc}") from exc
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        return entry


def _live_snapshot_path(project: str | None, worktree_id: str) -> Path:
    scope = f"{project or ''}:{worktree_id}"
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()
    return receipt_dir() / "live" / f"{digest}.json"


def save_last_live(snapshot: dict[str, Any]) -> None:
    """Persist durable last-live mux snapshot for post-reconcile/manual recovery."""
    try:
        worktree_id = str(snapshot.get("worktree_id") or "")
        project = str(snapshot.get("project") or "") or cfg.project_name()
        if not worktree_id:
            return
        target = _live_snapshot_path(project, worktree_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(target, require_sidecar=True):
            payload = {"version": 1, **snapshot, "project": project}
            fd, tmp = tempfile.mkstemp(prefix=".live-", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    except Exception:
        pass


def restore_last_live_if_absent(snapshot: dict[str, Any]) -> bool:
    """Conditionally restore a prior last-live snapshot ONLY if no newer snapshot exists."""
    try:
        worktree_id = str(snapshot.get("worktree_id") or "")
        project = str(snapshot.get("project") or "") or cfg.project_name()
        if not worktree_id:
            return False
        target = _live_snapshot_path(project, worktree_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(target, require_sidecar=True):
            if target.exists():
                return False
            payload = {"version": 1, **snapshot, "project": project}
            fd, tmp = tempfile.mkstemp(prefix=".live-restore-", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return True
    except Exception:
        return False


def load_last_live(worktree_id: str, *, project: str | None = None) -> dict[str, Any] | None:
    """Load durable last-live mux snapshot if present and valid."""
    try:
        effective_project = project or cfg.project_name()
        target = _live_snapshot_path(effective_project, worktree_id)
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("worktree_id") != worktree_id:
            return None
        return dict(data)
    except (OSError, ValueError):
        return None


def clear_last_live(worktree_id: str, *, project: str | None = None) -> None:
    """Clear durable last-live snapshot on pre-resume disappearance or explicit Stop."""
    try:
        effective_project = project or cfg.project_name()
        _live_snapshot_path(effective_project, worktree_id).unlink(missing_ok=True)
    except Exception:
        pass


def _stop_marker_path(project: str | None, worktree_id: str) -> Path:
    scope = f"{project or ''}:{worktree_id}"
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()
    return receipt_dir() / "stops" / f"{digest}.json"


def record_explicit_stop(
    worktree_id: str,
    *,
    project: str | None = None,
    head_session_id: str | None = None,
    strict: bool = False,
    attempt_token: str | None = None,
    prior_out: dict[str, Any] | None = None,
) -> None:
    """Record durable operator Stop intent separate from observed mux absence."""
    try:
        effective_project = project or cfg.project_name()
        target = _stop_marker_path(effective_project, worktree_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        live_target = _live_snapshot_path(effective_project, worktree_id)
        live_target.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(target, require_sidecar=True):
            # Acquire live-snapshot lock inside the Stop lock (matching rollback's Stop->live
            # lock order) so save_last_live cannot interleave between capture and deletion.
            with tracking._RecordLock(live_target, require_sidecar=True):
                try:
                    prior_stop_bytes: bytes | None = target.read_bytes()
                except OSError:
                    prior_stop_bytes = None
                if prior_out is not None:
                    prior_out["prior_stop"] = prior_stop_bytes
                    prior_out["prior_live"] = load_last_live(worktree_id, project=effective_project)
                payload: dict[str, Any] = {
                    "version": 1, "worktree_id": worktree_id, "project": effective_project,
                    "head_session_id": head_session_id, "stopped_at": time.time(),
                }
                if attempt_token is not None:
                    payload["attempt_token"] = attempt_token
                fd, tmp = tempfile.mkstemp(prefix=".stop-", suffix=".tmp", dir=str(target.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                        json.dump(payload, handle, sort_keys=True)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, target)
                finally:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                try:
                    live_target.unlink(missing_ok=True)
                except Exception:
                    # Roll back the Stop marker we just wrote (while still holding the Stop lock)
                    # so a live-snapshot deletion failure never leaves stale Stop intent behind.
                    should_revert = True
                    if attempt_token is not None:
                        try:
                            cur_stop = json.loads(target.read_text(encoding="utf-8"))
                            should_revert = (
                                isinstance(cur_stop, dict)
                                and cur_stop.get("attempt_token") == attempt_token
                            )
                        except (OSError, ValueError):
                            should_revert = False
                    if should_revert:
                        if prior_stop_bytes is None:
                            try:
                                target.unlink(missing_ok=True)
                            except OSError:
                                pass
                        else:
                            rfd, rtmp = tempfile.mkstemp(
                                prefix=".stop-revert-", suffix=".tmp", dir=str(target.parent),
                            )
                            try:
                                with os.fdopen(rfd, "wb") as rhandle:
                                    rhandle.write(prior_stop_bytes)
                                    rhandle.flush()
                                    os.fsync(rhandle.fileno())
                                os.replace(rtmp, target)
                            except OSError:
                                try:
                                    os.unlink(rtmp)
                                except OSError:
                                    pass
                    raise
    except Exception:
        if strict:
            raise


def persist_explicit_stop_for_worktree(worktree_id: str) -> None:
    """Persist durable Stop intent under ``worktree_id``'s owning project before kill."""
    owning_dir = tracking._owning_tracking_dir(worktree_id)
    yaml_path = owning_dir / f"{worktree_id}.yaml"
    owning_project: str | None = None
    if yaml_path.is_file():
        owning_project = tracking.load_record(yaml_path).repo or owning_dir.parent.name
    elif owning_dir.name == "worktrees":
        owning_project = owning_dir.parent.name
    record_explicit_stop(worktree_id, project=owning_project, strict=True)


def persist_stop_and_check_mux(worktree_id: str) -> bool:
    """Serialize Stop-marker persistence and mux occupancy with restoration's FinalizeLock."""
    from contextlib import nullcontext
    from . import finalize

    owning_dir = tracking._owning_tracking_dir(worktree_id)
    yaml_path = owning_dir / f"{worktree_id}.yaml"
    lock_cm: Any = nullcontext()
    if yaml_path.is_file():
        try:
            record = tracking.load_record(yaml_path)
            config = cfg.load_config(project=record.repo) if record.repo else cfg.load_config()
            repo = tracking._repo_for_record(config, record)
            if repo is not None and getattr(repo, "worktree_root", None):
                lock_cm = finalize.FinalizeLock(
                    Path(repo.worktree_root) / ".finalize.lock", timeout=300, stale_after=3600,
                )
        except Exception:
            lock_cm = nullcontext()
    with lock_cm:
        persist_explicit_stop_for_worktree(worktree_id)
        return bool(sessions.has_mux_session(worktree_id))


def strict_bound_copilots_for_worktree(
    worktree_id: str,
    worktree_path: str,
    session_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fail-closed owner discovery covering both registered and unregistered sessions."""
    import re
    from . import reclaim, session_liveness
    from .push_timeout import ObservationUnavailable

    table = reclaim.build_process_table()
    if not table:
        raise ObservationUnavailable("Process table unavailable")
    found: list[dict[str, Any]] = []
    if session_ids:
        found.extend(reclaim.resolve_bound_copilots(
            worktree_id=worktree_id, worktree_path=worktree_path,
            table=table, session_ids=session_ids, strict=True,
        ))
    state_dir = sessions._session_state_dir()
    if state_dir.exists():
        try:
            entries = list(os.scandir(state_dir))
        except OSError as exc:
            raise ObservationUnavailable(f"Session-state directory unreadable: {exc}") from exc
        known = set(session_ids or ())
        for dir_entry in entries:
            if not dir_entry.is_dir() or dir_entry.name in known:
                continue
            entry_path = Path(dir_entry.path)
            try:
                names = [item.name for item in os.scandir(entry_path) if item.name.lower().startswith("inuse.") and item.name.lower().endswith(".lock")]
            except OSError as exc:
                raise ObservationUnavailable(f"Session lock directory unreadable: {exc}") from exc
            if not names:
                continue
            cwd = reclaim._session_cwd(entry_path)
            if cwd and not reclaim._cwd_under(cwd, worktree_path):
                continue
            for name in names:
                match = re.fullmatch(r"inuse\.(\d+)\.lock", name, re.IGNORECASE)
                if match is None or int(match[1]) <= 0:
                    raise ObservationUnavailable("Unrecognized session lock file")
                pid = int(match[1])
                state = session_liveness.lock_pid_state(pid, lock_path=entry_path / name)
                if state is None:
                    raise ObservationUnavailable("Unregistered session process probe unavailable")
                if state is True:
                    if not cwd:
                        raise ObservationUnavailable("Live session working directory unavailable")
                    found.append({"pid": pid, "session_id": dir_entry.name, "worktree_id": worktree_id})
    return list({item["pid"]: item for item in found if "pid" in item}.values())


def clear_explicit_stop(worktree_id: str, *, project: str | None = None) -> None:
    """Clear explicit Stop marker once a worktree is live again."""
    try:
        effective_project = project or cfg.project_name()
        target = _stop_marker_path(effective_project, worktree_id)
        if not target.parent.exists():
            return
        with tracking._RecordLock(target, require_sidecar=True):
            target.unlink(missing_ok=True)
    except Exception:
        pass


def clear_explicit_stop_if_before(
    worktree_id: str, *, before_ts: float, project: str | None = None,
) -> bool:
    """Clear a Stop marker only if its valid ``stopped_at`` predates ``before_ts``.

    Serialized with :func:`record_explicit_stop` via a per-key cross-process
    lock so a newer concurrent Stop cannot be replaced between read and unlink.
    Preserves newer concurrent Stops and corrupt/unparseable markers fail-closed.
    """
    try:
        effective_project = project or cfg.project_name()
        target = _stop_marker_path(effective_project, worktree_id)
        if not target.parent.exists():
            return False
        with tracking._RecordLock(target, require_sidecar=True):
            try:
                raw = target.read_text(encoding="utf-8")
            except FileNotFoundError:
                return False
            data = json.loads(raw)
            if not isinstance(data, dict):
                return False
            stopped_at = data.get("stopped_at")
            if not isinstance(stopped_at, (int, float)) or isinstance(stopped_at, bool):
                return False
            if float(stopped_at) > float(before_ts):
                return False
            target.unlink(missing_ok=True)
            return True
    except Exception:
        return False


def has_explicit_stop(worktree_id: str, *, project: str | None = None) -> bool:
    """True whenever an explicit Stop marker file exists for this worktree.

    The marker filename already selects ``(project, worktree_id)``. Any existing
    marker -- including corrupt, empty, or mismatched JSON -- fails closed and
    preserves the Stop hold rather than treating invalid evidence as absence.
    """
    effective_project = project or cfg.project_name()
    target = _stop_marker_path(effective_project, worktree_id)
    try:
        target.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _current_mux_session_name() -> str | None:
    """Resolve the session name of the mux server hosting THIS process."""
    for key in ("PSMUX_SESSION", "PSMUX_TARGET_SESSION"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    mux_bin = sessions._mux_bin()
    if not mux_bin:
        return None
    try:
        proc = subprocess.run(
            [mux_bin, "display-message", "-p", "#{session_name}"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    name = (proc.stdout or "").strip()
    return name if proc.returncode == 0 and name else None


def other_mux_live(worktree_id: str) -> bool:
    """True unless this process is running inside ``worktree_id``'s own setup pane."""
    if not sessions.has_mux_session(worktree_id):
        return False
    own_pane = os.environ.get("TMUX_PANE") or os.environ.get("PSMUX_PANE")
    if not own_pane:
        return True
    if _current_mux_session_name() != sessions.mux_session_name(worktree_id):
        return True
    return sessions.mux_active_pane(worktree_id) != own_pane


def automatic_restore_refused(
    record: tracking.WorktreeRecord, native_resume_session: str,
) -> bool:
    """Final-admission refusal check scoped exclusively to automatic restoration."""
    if (
        record.paused
        or has_explicit_stop(record.worktree_id, project=record.repo)
        or tracking.derive_execution_leg(record) is not None
    ):
        return True
    entry = record.session_entry(native_resume_session)
    if entry is None or entry.state != "active" or entry.ended_at is not None:
        return True
    latest = max(entry.activations, key=lambda item: item.ordinal, default=None)
    return latest is not None and (latest.ended_at is not None or latest.end_reason is not None)
