"""Explicit local enrollment and the canonical automatic-update admission gate."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import stat
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from agent_procutil.owned_process import OwnedCleanupError
from zdd import diagnostics
from zdd.cutover_lock import (
    CutoverLock,
    CutoverLockedError,
    lock_path as cutover_lock_path,
    read_holder_pid,
)

from .automatic_updates_policy import (
    Owner,
    Policy,
    PolicyError,
    admit_trigger,
    configure,
    load_policy,
    state_dir,
    validate,
)
from .self_install import default_root

CONTINUATION_TOKEN_ENV = "WORKTREE_MANAGER_UPDATE_CONTINUATION"
_CONTINUATION_TOKEN_FILENAME = ".continuation-token"
_active_continuation_token: str | None = None


def active_continuation_token() -> str | None:
    """Return the live continuation token for the currently held update transaction, if any."""
    return _active_continuation_token


def _continuation_is_valid(lock_dir: Path, token: str) -> bool:
    """Verify *token* matches the live CutoverLock owner's exact process identity."""
    if not token or len(token) < 32:
        return False
    token_path = lock_dir / _CONTINUATION_TOKEN_FILENAME
    try:
        info = token_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        raw = json.loads(token_path.read_text(encoding="utf-8", errors="strict"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    stored = raw.get("token")
    owner_pid = raw.get("pid")
    owner_birth = raw.get("start_time")
    if (
        not isinstance(stored, str) or not stored
        or type(owner_pid) is not int or owner_pid <= 0
        or not isinstance(owner_birth, str) or not owner_birth
        or not hmac.compare_digest(stored, token)
    ):
        return False
    # Confirm the current CutoverLock holder PID and live OS birth identity match.
    holder_pid = read_holder_pid(cutover_lock_path(lock_dir))
    if holder_pid != owner_pid:
        return False
    if diagnostics.process_start_time(owner_pid) != owner_birth:
        return False
    # Confirm the exclusive kernel lock is still actively held.
    probe = CutoverLock(lock_dir)
    try:
        probe.acquire(timeout=0.0)
    except CutoverLockedError:
        return True
    else:
        probe.release()
        return False


def guarded_update(
    rest: list[str], execute: Callable[[list[str], str, str | None], int],
) -> int:
    """All Manager updates share custody, including foreground and legacy calls."""
    global _active_continuation_token
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--automatic-trigger",
                        choices=("manager", "external", "legacy-agent-machines"))
    parser.add_argument("--controller")
    trigger = "manual"
    automatic_trigger = None
    try:
        args, forwarded = parser.parse_known_args(rest)
        automatic_trigger = args.automatic_trigger
        if automatic_trigger:
            trigger = "schedule"
            if "--auto" not in forwarded:
                forwarded = ["--auto", *forwarded]
        if bool(args.controller) != (args.automatic_trigger == "external"):
            raise PolicyError("--controller is required only with --automatic-trigger external")
        root = default_root().absolute()
        lock_dir = state_dir(root) / "update-transaction"
        inherited_token = os.environ.get(CONTINUATION_TOKEN_ENV, "").strip()
        if inherited_token and _continuation_is_valid(lock_dir, inherited_token):
            admit_trigger(root, args.automatic_trigger, args.controller)
            return execute(forwarded, trigger, automatic_trigger)
        with CutoverLock(lock_dir):
            token = secrets.token_hex(32)
            owner_pid = os.getpid()
            owner_birth = diagnostics.process_start_time(owner_pid) or ""
            token_path = lock_dir / _CONTINUATION_TOKEN_FILENAME
            if token_path.is_symlink():
                token_path.unlink()
            token_path.write_text(
                json.dumps({"token": token, "pid": owner_pid, "start_time": owner_birth}) + "\n",
                encoding="utf-8",
            )
            try:
                token_path.chmod(0o600)
            except OSError:
                pass
            previous_token = _active_continuation_token
            _active_continuation_token = token
            try:
                admit_trigger(root, args.automatic_trigger, args.controller)
                return execute(forwarded, trigger, automatic_trigger)
            finally:
                _active_continuation_token = previous_token
                try:
                    token_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except SystemExit:
        return 2
    except PolicyError as exc:
        return _report_admission_failure(
            str(exc), locked=False, trigger=trigger, automatic_trigger=automatic_trigger,
        )
    except CutoverLockedError as exc:
        return _report_admission_failure(
            str(exc), locked=True, trigger=trigger, automatic_trigger=automatic_trigger,
        )


def _report_admission_failure(
    message: str, *, locked: bool, trigger: str, automatic_trigger: str | None,
) -> int:
    from .update_events import UpdateRun

    run = UpdateRun(trigger=trigger, automatic_trigger=automatic_trigger)
    run.say(f"Update deferred before installation: {message}", state="failed")
    run.record_admission_error(message, locked=locked)
    return run.finish(5 if locked else 3)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="worktree-manager automatic-updates", allow_abbrev=False)
    parser.add_argument(
        "action", nargs="?", default="status",
        choices=("status", "ownership", "enable", "enroll", "disable", "external", "ensure", "run"),
    )
    parser.add_argument("--root", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--apply", action="store_true", help="authorize local policy/startup mutation")
    parser.add_argument("--harness", help="provenance of this explicitly executed trusted setup")
    parser.add_argument("--project", help="registered installation project for canonical updates")
    parser.add_argument("--controller", help="exclusive external automatic-update controller")
    parser.add_argument("--provenance", help="source of the operator's external owner declaration")
    parser.add_argument("--after-disable", action="store_true")
    parser.add_argument("--interval-seconds", type=int, default=3600)
    parser.add_argument("--standby", help=argparse.SUPPRESS)
    return parser


def require_registered_project(name: str) -> None:
    from .harness_state import projects_registry

    try:
        projects = projects_registry(strict=True).get("projects", {})
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot verify the registered update project: {exc}") from exc
    if not isinstance(projects, dict) or name not in projects:
        raise PolicyError(f"automatic update project {name!r} is not registered")


def _os_account_home() -> Path:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        library = getattr(ctypes, "WinDLL")("shell32", winmode=0x800)
        resolve = library.SHGetFolderPathW
        resolve.argtypes = [
            wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ]
        resolve.restype = wintypes.LONG
        buffer = ctypes.create_unicode_buffer(32768)
        if resolve(None, 40, None, 0, buffer) != 0:
            raise PolicyError("cannot determine the operating-system account profile")
        home = Path(buffer.value)
    else:
        import pwd

        try:
            home = Path(getattr(pwd, "getpwuid")(getattr(os, "getuid")()).pw_dir)
        except (KeyError, OSError) as exc:
            raise PolicyError(f"cannot determine the operating-system account home: {exc}") from exc
    if not home.is_absolute():
        raise PolicyError("operating-system account profile must be absolute")
    return home


def require_legacy_root_binding(root: Path, *, allow_application: bool = False) -> Path:
    home = _os_account_home()
    standard = home / ".worktree-manager"
    selected = standard.resolve()
    if allow_application:
        from update_driver.pending_updates import default_manager_root

        try:
            selected = default_manager_root(home=home)
        except (OSError, ValueError) as exc:
            raise PolicyError(f"cannot verify selected Manager policy root: {exc}") from exc
    if root.resolve() != selected:
        raise PolicyError(
            "automatic enrollment requires the standard user-local Manager root; "
            "alternate roots need a durable binding shared with legacy update controllers"
        )
    for variable in ("HOME", "USERPROFILE"):
        value = os.environ.get(variable)
        if value and (not Path(value).is_absolute() or Path(value).resolve() != home.resolve()):
            raise PolicyError(
                f"{variable} differs from the operating-system account profile; "
                "automatic enrollment requires a durable binding shared with legacy controllers"
            )
    for binding in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_HOME"):
        if os.environ.get(binding):
            raise PolicyError(
                "automatic maintenance currently addresses the user-local legacy installation; "
                f"{binding} requires a durable enrollment binding"
            )
    return standard


def _result(
    args: argparse.Namespace, root: Path, *, progress: dict[str, object] | None = None,
) -> dict[str, object]:
    with ExitStack() as selection_custody:
        return _execute_result(args, root, selection_custody, progress)


def _execute_result(
    args: argparse.Namespace, root: Path, selection_custody: ExitStack,
    progress: dict[str, object] | None,
) -> dict[str, object]:
    from .automatic_updates_autostart import inspect_autostart, register_autostart
    from .automatic_updates_process import ensure_worker, selected_slot, worker_status

    current = load_policy(root)
    if args.action == "ownership":
        return {"policy": asdict(current), "root": str(root)}
    if args.action == "status":
        return {
            "policy": asdict(current), "worker": worker_status(root),
            "startup": inspect_autostart(root), "root": str(root),
        }
    if args.action == "ensure":
        return {"policy": asdict(current), "worker": ensure_worker(root)}
    if args.action == "enroll" and not args.harness:
        raise PolicyError("trusted setup enrollment requires --harness provenance")
    if args.harness and args.action != "enroll":
        raise PolicyError("--harness is valid only for explicit setup enrollment")
    declaring = args.action == "external" and args.external_control
    if args.provenance is not None and not (
        declaring and args.provenance.strip()
    ):
        raise PolicyError("--provenance must name the source of the external owner declaration")
    if args.after_disable and not declaring:
        raise PolicyError("--after-disable is valid only for Linux external ownership")
    if args.action == "external" and not args.controller:
        raise PolicyError("external ownership requires --controller")
    if args.action != "external" and args.controller:
        raise PolicyError("--controller is valid only for external ownership")
    owner: Owner = "disabled" if args.action == "disable" else (
        "external" if args.action == "external" else "manager"
    )
    provenance = f"harness:{args.harness}" if args.harness else "user"
    if args.external_control:
        from .automatic_updates_external import REVOCATION_PROVENANCE, validate_external_transition

        validate_external_transition(
            current, declaring=declaring, after_disable=args.after_disable,
        )
        provenance = f"user:{args.provenance}" if declaring else REVOCATION_PROVENANCE
    planned = {
        "action": args.action, "owner": owner, "root": str(root),
        "interval_seconds": args.interval_seconds, "project": args.project,
        "provenance": provenance,
    }
    if declaring:
        planned["external_controller"] = args.controller
    if args.action == "enroll" and args.apply and current.user_disabled:
        return {
            "state": "user-disabled", "policy": asdict(current),
            "reason": "explicit local disable takes precedence over setup preference",
        }
    validate(asdict(Policy(
        owner=owner, provenance=str(planned["provenance"]),
        interval_seconds=args.interval_seconds, project=args.project,
        external_controller=args.controller,
        user_disabled=owner == "disabled",
    )))
    legacy_root = root
    if args.external_control:
        legacy_root = require_legacy_root_binding(root, allow_application=True)
    elif owner != "disabled":
        require_legacy_root_binding(root)
    if not args.apply:
        return {"state": "planned", "requested": planned, "policy": asdict(current)}
    if owner != "disabled":
        if owner == "manager":
            selected_slot(root)
            require_registered_project(args.project)
        elif worker_status(root)["running"]:
            raise PolicyError("the previous Manager worker must finish draining before handover")
    legacy_blocker = None
    selected_receiver = None
    with CutoverLock(state_dir(root) / "update-transaction") as transaction:
        if args.external_control:
            from .automatic_updates_external import require_external_root_clear

            if legacy_root.resolve() != root.resolve():
                selection_custody.enter_context(
                    CutoverLock(state_dir(legacy_root) / "update-transaction"),
                )
            validate_external_transition(
                load_policy(root), declaring=declaring, after_disable=args.after_disable,
            )
            require_external_root_clear(root, legacy_root)
        if owner != "disabled":
            from .automatic_updates_legacy import require_legacy_retired

            if owner == "manager":
                from .automatic_updates_legacy import require_engine_admission

                if sys.platform == "win32":
                    from .automatic_updates_support import require_windows_worker

                    selected_receiver = require_windows_worker(root)
                require_engine_admission(args.project)
            if declaring:
                require_legacy_retired(external_root=root)
            else:
                require_legacy_retired()
        if selected_receiver is not None:
            from .automatic_updates_support import hold_windows_selection

            selection_custody.enter_context(hold_windows_selection(root, selected_receiver))
        policy = configure(
            root, owner=owner, provenance=str(planned["provenance"]),
            interval_seconds=args.interval_seconds, project=args.project,
            external_controller=args.controller, harness=args.action == "enroll",
            held_update=transaction,
        )
        if progress is not None:
            progress["policy"] = asdict(policy)
        if owner == "disabled":
            from .automatic_updates_legacy import require_legacy_retired

            try:
                if args.external_control:
                    require_legacy_retired(external_root=root)
                else:
                    require_legacy_retired()
            except OwnedCleanupError:
                raise
            except (PolicyError, OSError, subprocess.SubprocessError) as exc:
                legacy_blocker = str(exc)
    if args.action == "enroll" and policy.user_disabled:
        return {
            "state": "user-disabled", "policy": asdict(policy),
            "reason": "explicit local disable takes precedence over setup preference",
        }
    if owner != "manager":
        return {
            "state": "blocked" if legacy_blocker else (
                "disabled" if owner == "disabled" else "external"
            ),
            "policy": asdict(policy), "worker": worker_status(root),
            "reason": (
                "Manager preference is disabled, but legacy controllers require verification "
                f"or explicit retirement: {legacy_blocker}"
                if legacy_blocker else
                "external ownership revoked; no controller was stopped"
                if args.external_control and owner == "disabled" else
                "existing Manager worker drains any active update before exiting"
            ),
        }
    if progress is not None:
        progress["stage"] = "startup"
    startup = register_autostart(root)
    if progress is not None:
        progress["startup"] = startup
    if startup.get("activation") == "blocked":
        return {
            "state": "blocked", "policy": asdict(policy), "startup": startup,
            "worker": worker_status(root),
        }
    if progress is not None:
        progress["stage"] = "worker"
    worker = ensure_worker(root)
    if worker.get("activation") == "blocked":
        return {
            "state": "blocked", "policy": asdict(policy), "startup": startup,
            "worker": worker,
        }
    if worker.get("running") is True:
        startup = {
            **startup, "activation": "running", "worker_readiness": "verified",
            "blockers": [],
        }
    return {"policy": asdict(policy), "startup": startup, "worker": worker}


def main(
    argv: list[str], *, schema: str | None = None, external_control: bool = False,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    args.external_control = external_control
    root = (args.root or default_root()).expanduser().absolute()
    progress: dict[str, object] | None = {} if schema is not None else None
    try:
        if args.apply and external_control:
            require_legacy_root_binding(root, allow_application=True)
        elif args.apply and args.action in ("enable", "enroll", "external") and (
            args.action != "enroll" or not load_policy(root).user_disabled
        ):
            require_legacy_root_binding(root)
        if args.action == "run":
            from .automatic_updates_runtime import run_worker

            return run_worker(root, standby=args.standby)
        preview = args.action in ("enable", "enroll", "disable", "external") and not args.apply
        if args.action in ("status", "ownership") or preview:
            result = _result(args, root, progress=progress)
        else:
            with CutoverLock(state_dir(root) / "enrollment"):
                result = _result(args, root, progress=progress)
    except OwnedCleanupError:
        raise
    except (OSError, PolicyError, CutoverLockedError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {**(progress or {}), "state": "blocked", "reason": str(exc), "root": str(root)}
        if schema is not None:
            result.update(schema=schema, version=1)
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"automatic updates: blocked: {exc}", file=sys.stderr)
        return 1
    if schema is not None:
        result.update(schema=schema, version=1)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(json.dumps(result, sort_keys=True, indent=2))
    worker = result.get("worker")
    if result.get("state") == "blocked":
        return 1
    if isinstance(worker, dict) and worker.get("activation") == "blocked":
        return 1
    if args.action == "ensure" and isinstance(worker, dict) and worker.get("state") in {
        "disabled", "external",
    }:
        return 0
    return 1 if isinstance(worker, dict) and worker.get("running") is False and args.action in (
        "enable", "enroll", "ensure",
    ) else 0
