"""Admission of native installation inputs before Manager dispatch."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_procutil.owned_process import OwnedCleanupError


_unsettled_probes: dict[Path, tuple[ExitStack, "OwnedCleanupError"]] = {}


def validate_update_request(args: argparse.Namespace) -> None:
    """Recheck the admitted source and native invocation directory before install."""
    expected = getattr(args, "admitted_source", None)
    if expected is not None:
        from worktree_manager.update_driver_cli import _source_key, _update_context_directory

        if _source_key() != expected:
            raise RuntimeError("Manager source changed after submission; submit a new request")
        _update_context_directory(os.environ)


def settle_repair_publication(args: argparse.Namespace, *, application: Path | None = None) -> None:
    from runtime_install_selection import require_legacy_repair_target
    from update_entry import validate_manager_provider
    from update_driver import core, participant, participant_environment
    from update_driver.participant import ENVIRONMENT_KEY
    from worktree_manager.self_install_recovery import settle_pending_manager_publication

    def check_target() -> None:
        validate_manager_provider(args.root)
        if application is None:
            require_legacy_repair_target(args.root)

    check_target()
    witness = participant_environment().get(ENVIRONMENT_KEY) if getattr(args, "update_participant", False) else None
    if not witness:
        settle_pending_manager_publication(args.root)
        return
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    root = args.root.resolve()
    with participant(root=core.default_root(), witness=witness) as custody:
        request = core.status(custody.request_id, root=custody.root)
        spec = request.spec
        explicit = (
            command[:1] == ["update"] and request.state == "running" and spec.backend == "manager"
            and spec.repair and spec.project == str(root)
            and dict(spec.context).get("WORKTREE_MANAGER_ROOT") == str(root)
            and spec.argv == tuple(command[1:])
            and not any(arg.split("=", 1)[0] in {
                "--auto", "--automatic-trigger", "--unattended",
            } for arg in spec.argv)
        )

        def reassert() -> None:
            custody.assert_owned()
            validate_update_request(args)
            check_target()

        settle_pending_manager_publication(root, authorize_cold_takeover=reassert if explicit else None)


def reuse_application_for_update(args: argparse.Namespace) -> Path | None:
    """Hand a healthy app to its own prepared-input updater, never to raw repair."""
    from update_entry import _manager_installation, validate_manager_ownership
    import versioned_runtime as runtime

    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.install_only or getattr(args, "install_source", None) is not None or command[:1] != ["update"]:
        return None
    root = args.root
    slot, named, application, package_bound = _manager_installation(root, require_package=False)
    if not application:
        from runtime_install_selection import require_legacy_repair_target

        require_legacy_repair_target(root)
        return None
    if not package_bound or slot is None or slot != named or not runtime.is_complete(root, slot.name):
        raise RuntimeError("Manager application recovery requires prepared application inputs")
    settle_repair_publication(args, application=slot)
    if _manager_installation(root) != (slot, named, True, True) or not runtime.is_complete(root, slot.name):
        raise RuntimeError("Manager application changed before bootstrap handoff")
    validate_update_request(args)
    validate_manager_ownership(root, args.payload, prepared_application=slot)
    if not application_updater_ready(root, slot):
        raise RuntimeError("Manager application updater is unavailable; repair requires prepared application inputs")
    args.selected_application_update = True
    return slot


def application_updater_ready(root: Path, slot: Path) -> bool:
    from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
    from update_entry import _ordinary_within
    import versioned_runtime as runtime

    if pending := _unsettled_probes.get(slot):
        held, error = pending
        error.retry_cleanup(deadline=time.monotonic() + 5)
        held.close()
        del _unsettled_probes[slot]
    launcher = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    python = runtime.slot_python(root, slot.name)
    if python is None:
        return False
    try:
        _ordinary_within(launcher, slot)
        if not launcher.is_file():
            return False
        with ExitStack() as held:
            held.enter_context(runtime.retention_lease(root, slot.name))
            try:
                probe = run_caller_owned(
                    [str(python), "-I", "-S", "-B", "-X", "utf8", str(launcher), "-m", "worktree_manager", "--version"],
                    cwd=Path(root.anchor) if os.name == "nt" else root, env=dict(os.environ),
                    timeout=20, max_stdout_bytes=8192, max_stderr_bytes=8192,
                )
            except OwnedCleanupError as error:
                try:
                    error.retry_cleanup(deadline=time.monotonic() + 5)
                except BaseException as cleanup:
                    # Preserve in-process retention; propagate through driver custody without settling the request.
                    _unsettled_probes[slot] = (held.pop_all(), error)
                    raise error from cleanup
                return False
    except (OSError, subprocess.TimeoutExpired):
        return False
    return (
        probe.returncode == 0 and isinstance(probe.stdout, str)
        and probe.stdout.strip() == f"worktree-manager {runtime.package_version(slot.name)}"
    )


def describe_source_inputs(args: argparse.Namespace, parser: argparse.ArgumentParser) -> bool:
    if not args.describe_source_inputs:
        return False
    if any((
        args.root, args.install_source, args.command, args.uninstall, args.apply,
        args.recover_adopted, args.describe_recovery, args.repair_update,
        args.recover_for_repair, args.json, args.install_only, args.update_participant,
        args.source_digest, args.skip_instance_reconcile, args.describe_install, args.stage_only,
    )):
        parser.error("Source-input discovery cannot be combined with an operation")
    print(json.dumps({
        "schema": "copilot-extensions.manager-source-inputs", "version": 1,
        "capabilities": ["install-source"],
    }))
    return True


def installation_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[str]:
    if args.root is None:
        parser.error("--root is required for installation")
    command: list[str] = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.install_only and (command or args.source_digest is None):
        parser.error("Installation participant requires a source digest and no application command")
    if args.update_participant and (
        args.install_only or command[:1] != ["update"] or args.source_digest is None
        or args.recover_adopted is not None
    ):
        parser.error("Update participant requires a source digest and one update command")
    if args.skip_instance_reconcile and not args.install_only:
        parser.error("Instance reconciliation policy requires an installation participant")
    if args.source_digest is not None and (
        not (args.install_only or args.update_participant)
        or re.fullmatch("[0-9a-f]{64}", args.source_digest) is None
    ):
        parser.error("Source digest requires an installation participant and a SHA-256")
    if args.recover_adopted is not None and command[:1] == ["update"]:
        parser.error("--recover-adopted cannot be combined with update")
    if getattr(args, "wheel_profile", None) is not None and command[:1] == ["update"]:
        parser.error("--wheel-profile cannot be combined with update")
    if args.repair_update and not args.install_only and command[:1] != ["update"]:
        parser.error("Bootstrap repair is only valid for update")
    return command


def admit_bootstrap_uv(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.bootstrap_uv is None:
        return
    if (
        not args.bootstrap_uv.is_absolute() or not args.bootstrap_uv.is_file()
        or any((args.uninstall, args.recover_for_repair, args.recover_adopted,
                args.describe_recovery, args.describe_source_inputs, args.describe_install))
        or args.wheel_uv is not None
    ):
        parser.error("--bootstrap-uv requires an absolute existing installation tool, without recovery or wheel inputs")


def admit_native_wheels(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    values = (args.wheel_profile, args.wheel_directory, args.wheel_python, args.wheel_uv)
    if not any(value is not None for value in values) and args.wheel_profile_sha256 is None:
        return
    if (
        not all(values) or args.install_source is not None
        or any(not value.is_absolute() for value in values)
        or any((args.uninstall, args.recover_for_repair, args.recover_adopted,
                args.describe_recovery, args.describe_source_inputs))
        or args.wheel_python.resolve(strict=True) != Path(sys.executable).resolve(strict=True)
    ):
        parser.error("closed wheels require complete independent native installation inputs")
    from install_source import _read

    digest = hashlib.sha256(json.dumps(
        _read(args.wheel_profile), sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()
    if args.wheel_profile_sha256 is not None and args.wheel_profile_sha256 != digest:
        raise RuntimeError("Manager wheel selection changed after driver admission")
    args.wheel_profile_sha256 = digest
