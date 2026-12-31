"""``agent-codespaces owner`` -- the Connection Owner reconcile daemon entry.

Split out of ``__main__.py`` (module-size guard, ``tools/check-module-size.py``)
exactly like ``copilot_venue``: a self-contained command body.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .codespace_config import CodespaceSource
    from .transcript_mirror import TranscriptMirror


_WINDOWS_SOURCE_START_OWNER_TIMEOUT = 60.0


def _account_source(codespace: str, gh_env: dict[str, str] | None = None) -> CodespaceSource:
    """SSH config source pinned to the gh account that owns ``codespace``.

    The Owner's forwards must reach CodeSpaces of any mapped account, not only
    the ambient one (``gh_env`` is accepted for the factory seam and ignored).
    """
    from .codespace_config import CodespaceSource
    from .lifecycle import account_for_codespace

    try:
        account = account_for_codespace(codespace)
    except Exception:  # an unresolvable account degrades to ambient auth
        account = None
    return CodespaceSource(codespace, account=account)


def _transcript_mirror() -> TranscriptMirror | None:
    """The Owner's transcript mirror, unless ``AGENT_CODESPACES_TRANSCRIPT_MIRROR=0``."""
    import os

    flag = os.environ.get("AGENT_CODESPACES_TRANSCRIPT_MIRROR", "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return None
    from .transcript_mirror import TranscriptMirror

    return TranscriptMirror()


#: The resident daemon's own log: it usually runs headless (a scheduled task
#: or an on-demand detached start), where stderr goes nowhere, so a relay or
#: forward re-establish would otherwise leave no trace to correlate a drop with.
#: Rotated only when an Owner starts, never while one runs: two Owners overlap
#: during a takeover (the old one writes until it sees the new beacon), and a
#: mid-run rollover from either would lose records or fail its renames.
OWNER_LOG_MAX_BYTES = 5 * 1024 * 1024
OWNER_LOG_BACKUPS = 3


def owner_log_path() -> Path:
    from .config import _runtime_dir

    return _runtime_dir() / "logs" / "owner.log"


def _rotate_at_start(path: Path) -> None:
    """Shift ``owner.log`` to ``.1`` (and on) when it's past the size cap. Best
    effort: a predecessor still writing it (Windows refuses the rename) just
    means this Owner appends and the next start rotates.

    The active file is staged aside first, and the backups shift only once that
    succeeded: a refused rename then leaves every backup where it was. The
    shift moves only the backups below the first free slot (the oldest is
    dropped when none is free), so a rotation interrupted part-way is finished
    by the next start without overwriting a backup it already moved."""
    import os

    staged = path.with_name(f"{path.name}.rotating")
    backups = [path.with_name(f"{path.name}.{n}") for n in range(1, OWNER_LOG_BACKUPS + 1)]
    try:
        if not staged.exists():
            if path.stat().st_size < OWNER_LOG_MAX_BYTES:
                return
            os.replace(path, staged)
        gap = next((i for i, b in enumerate(backups) if not b.exists()), len(backups) - 1)
        for i in range(gap, 0, -1):
            os.replace(backups[i - 1], backups[i])
        os.replace(staged, backups[0])
    except OSError:
        pass


def _attach_owner_log() -> str | None:
    """Also log to ``logs/owner.log`` (append-only while running, rotated at
    start); its path, or ``None`` when it can't be opened (the daemon still
    runs, logging to stderr)."""
    import logging

    path = owner_log_path()
    root = logging.getLogger()
    try:
        path = path.resolve()
        if any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == str(path)
               for h in root.handlers):
            return str(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_at_start(path)
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop on Python < 3.13
        print(f"connection-owner: can't open {path} ({exc}); logging to stderr only", file=sys.stderr)
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    return str(path)


def cmd_source_setup(_args: argparse.Namespace) -> int:
    """Qualify incoming state before publishing the plain application provider."""
    from .application_provider import register_installed_application
    from .config import _runtime_dir
    from .owner_identity import qualify_install_runtime

    qualify_install_runtime(_runtime_dir())
    register_installed_application()
    return 0


def cmd_source_start(_args: argparse.Namespace) -> int:
    """Ensure only the config-wanted, selected installed Connection Owner."""
    from importlib.metadata import version

    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    from .config import load_merged_config
    from .source_build import capture_owner_runtime, effective_runtime_version

    config = load_merged_config(include_cwd=False)
    if not config.connection_owner.enabled:
        return 0
    prefix = Path(sys.prefix)
    layout = runtime_slot_paths(prefix)
    if layout is None or not Path(__file__).resolve().is_relative_to(prefix.resolve()):
        raise RuntimeError("CodeSpaces callback must execute from its installed slot")
    package = version("agent-codespaces")
    reported = effective_runtime_version(package, prefix=prefix, module_path=Path(__file__))
    normalized_package = package.lower().replace("-", ".").replace("_", ".")
    normalized_slot = layout[0].lower().replace("-", ".").replace("_", ".")
    if reported != layout[0] and normalized_package != normalized_slot:
        raise RuntimeError("CodeSpaces callback package and slot generation differ")
    root = Path(layout[2])
    if (root / "current-version").read_text(encoding="utf-8-sig").strip() != layout[0]:
        raise RuntimeError("CodeSpaces callback generation is not selected")
    selection = capture_owner_runtime(root)
    if selection is None or selection.selected_identity() != selection.identity:
        raise RuntimeError("CodeSpaces callback requires selected completion attribution")
    from .connection_owner import _PROCESS_SELECTION, ensure_owner_running

    if _PROCESS_SELECTION is None or _PROCESS_SELECTION.identity != selection.identity:
        raise RuntimeError("CodeSpaces callback Owner attribution differs from selected completion")

    if sys.platform == "win32":
        return 0 if ensure_owner_running(config, spawn_timeout=_WINDOWS_SOURCE_START_OWNER_TIMEOUT) else 1
    return 0 if ensure_owner_running(config) else 1


def cmd_owner(args: argparse.Namespace) -> int:
    """Run the Connection Owner relay reconcile daemon (config-gated; default on).

    The Owner is the single, persistent per-machine owner of each CodeSpace's
    credential relay, independent of any one agent-bridge dispatch -- so a caller
    disconnect / bridge restart no longer drops the relay mid-task
    (dotfiles#1320/#1333). Config-gated: it refuses to run unless
    ``connection_owner.enabled`` is set (or ``--force`` for validation) --
    default is now on, so this refuses only when a repo/operator has explicitly
    opted out. It is deliberately on-demand rather than a required
    always-resident service: ``ssh``/dispatch spin it up themselves
    (``ensure_owner_running``) when it is not already live, and this loop exits
    cleanly on its own once idle (see ``--idle-shutdown-after`` below) -- a
    login-triggered service registration is a convenience, not a requirement.

    ``--once`` reconciles a single cycle and exits (validation): with no holds it
    is a safe no-op that exercises the wiring without touching a real CodeSpace.

    ``--idle-shutdown-after`` overrides ``connection_owner.idle_shutdown_after``
    (default 300s): once the hold registry has been completely empty (no
    pinned CodeSpace, no live tenant) for that long, the loop exits by itself
    rather than being forced to remain resident indefinitely. A non-positive
    value disables idle shutdown.

    ``--status`` prints the resolved ``connection_owner`` config as JSON
    (``enabled`` / ``reconcile_interval`` / ``idle_shutdown_after``) and exits
    without starting anything -- the install/update scripts call it to decide
    whether to provision the per-machine Owner service (config-gated cutover;
    disabled -> inert).
    """
    if getattr(args, "stop", False):
        import json

        from .owner_control import request_owner_stop

        if (getattr(args, "status", False) or getattr(args, "once", False)
                or getattr(args, "force", False) or getattr(args, "interval", None) is not None
                or getattr(args, "idle_shutdown_after", None) is not None):
            raise RuntimeError("owner --stop cannot be combined with owner startup/config options")
        try:
            print(json.dumps(request_owner_stop()))
        except (OSError, ValueError) as error:
            raise RuntimeError(str(error)) from error
        return 0

    import asyncio

    from .config import load_merged_config
    from .connection_owner import (
        ConnectionOwner,
        list_holds,
        make_supervised_relay_factory,
        run_owner_daemon,
    )
    from .owner_availability import AvailabilityGate
    from .session_forwards import (
        SessionForwards,
        make_local_forward_factory,
        make_remote_bridge_probe,
        make_remote_mux_probe,
        make_supervised_daemon_forward_factory,
    )

    cfg = load_merged_config(include_cwd=False)
    co = getattr(cfg, "connection_owner", None)
    enabled = bool(co and co.enabled)
    default_idle = co.idle_shutdown_after if co else 300.0

    if getattr(args, "status", False):
        import json

        interval = float(co.reconcile_interval) if co else 15.0
        print(json.dumps({
            "enabled": enabled,
            "reconcile_interval": interval,
            "idle_shutdown_after": default_idle,
        }))
        return 0

    if not enabled and not args.force:
        print(
            "connection-owner is disabled (set connection_owner.enabled: true, or "
            "pass --force to validate); not starting.",
            file=sys.stderr,
        )
        return 0

    interval = (
        args.interval
        if args.interval is not None
        else (float(co.reconcile_interval) if co else 15.0)
    )
    if interval <= 0:
        raise RuntimeError(
            f"connection-owner reconcile interval must be > 0 (got {interval}); "
            "check --interval / connection_owner.reconcile_interval."
        )
    idle_shutdown_after = (
        args.idle_shutdown_after
        if getattr(args, "idle_shutdown_after", None) is not None
        else default_idle
    )
    if idle_shutdown_after is not None and idle_shutdown_after <= 0:
        idle_shutdown_after = None
    # These factories call the injected constructor; they do not require a class.
    config_source = cast("type[CodespaceSource]", _account_source)
    factory = make_supervised_relay_factory(cfg, config_source_cls=config_source)
    owner = ConnectionOwner(
        factory,
        sessions=SessionForwards(
            make_supervised_daemon_forward_factory(config_source_cls=config_source),
            make_remote_mux_probe(),
            local_factory=make_local_forward_factory(config_source_cls=config_source),
            bridge_probe=make_remote_bridge_probe(),
            transcript_mirror=_transcript_mirror(),
            availability=AvailabilityGate(),
        ),
    )

    if args.once:
        asyncio.run(owner.reconcile())
        held = sorted(h.codespace for h in list_holds())
        active = sorted(owner.active_codespaces())
        print(f"connection-owner: reconciled once; held={held}; active={active}")
        return 0

    # The rotating log isn't safe across processes: only the Owner that wins
    # the machine opens it (a losing concurrent start must never rotate it).
    from .owner_beacon import on_owner_start

    on_owner_start(_attach_owner_log)
    print(
        f"connection-owner: starting reconcile daemon (interval={interval}s; "
        f"idle_shutdown_after={idle_shutdown_after}; log={owner_log_path()} once it owns the machine; "
        "Ctrl-C to stop)...",
        file=sys.stderr,
    )
    try:
        asyncio.run(
            run_owner_daemon(
                owner, interval=interval, idle_shutdown_after=idle_shutdown_after,
            )
        )
    except KeyboardInterrupt:
        pass
    return 0
