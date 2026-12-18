"""The relocated ``launch-session.{ps1,sh}`` delegation leg of ``_run_launch``
-- split out of ``__main__.py`` purely to keep that module under this repo's
module-size cap (no functional reason to split otherwise). This package's own
canonical muxed-launch implementation, plus the ``new_window`` modifier.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any


def _core() -> Any:
    """Lazy reference to ``__main__`` so a test's
    ``monkeypatch.setattr(entrypoint, "_is_windows", ...)`` (``entrypoint``
    being the ``__main__`` module) is observed here too -- a plain
    ``from .__main__ import _is_windows`` would instead freeze a copy of the
    pre-patch function at import time."""
    from . import __main__ as core

    return core


def _relocated_launch_script() -> Path | None:
    """Locate the Manager-owned launch-session script, this package's own
    canonical muxed-launch implementation (Phase 3b Sub-slice 2a).

    Resolve the installation's retained payload, not site-packages ancestry.
    Source and legacy src-layout invocations keep their existing payload root.
    Missing optional assets retain the graceful non-muxed fallback.
    """
    import worktree_manager

    from .self_install import running_payload_dir

    name = "launch-session.ps1" if _core()._is_windows() else "launch-session.sh"
    asset = Path(worktree_manager.__file__).resolve().parent / "_runtime_assets" / "bin" / name
    if asset.is_file():
        return asset
    root = running_payload_dir()
    script = root / "bin" / name
    return script if script.exists() else None


def _run_relocated_mux_launch(req: Any, plan: Any, script: Path | str) -> int:
    """Delegate an ordinary local launch to the relocated launch-session
    script -- the ONE canonical muxed-launch implementation. The script
    performs its own resolve/launch/attach/post-exit; this passes the
    already-resolved ``plan.worktree_id`` (never re-issuing ``--new``/
    ``--base``), so a ``mode == "new"`` request cannot create a second
    worktree by re-triggering creation inside the script's own resolve call.

    ``req.new_window`` opens the SAME script invocation in a brand-new,
    visible terminal window instead of running it in this process, so the
    mux-daemon registration the script performs always runs the identical
    way regardless of which window modifier was chosen.
    """
    args = ["--project", req.project]
    if req.mode == "base":
        args.append("--base")
    else:
        worktree_id = str(getattr(plan, "worktree_id", None) or req.worktree_id or "")
        if not worktree_id:
            print("error: could not resolve a worktree id for this launch.")
            return 1
        args += ["--worktree-id", worktree_id]
        if req.mode == "new":
            args.append("--first-launch")
        staged = getattr(plan, "raw", None) or {}
        seed_id = staged.get("seed_id")
        preserved = staged.get("seed_preserved_id")
        if preserved is not None:
            if (
                not isinstance(preserved, str) or not preserved or req.mode != "resume"
                or staged.get("seed_pending") or getattr(req, "seed_prompt", None)
                or type(staged.get("seed_preservation_version")) is not int
                or staged["seed_preservation_version"] != 1
            ):
                print("error: the engine returned conflicting retained prompt ownership; refresh and retry.")
                return 1
            args += ["--preserve-seed-id", preserved]
        if getattr(req, "seed_prompt", None) and not staged.get("seed_pending"):
            print("error: the engine did not stage the requested prompt; update and retry.")
            return 1
        if staged.get("seed_pending"):
            if not isinstance(seed_id, str) or not seed_id:
                print("error: the engine omitted the staged launch-prompt identity; update and retry.")
                return 1
            args += ["--stage-launch-seed", "--seed-id", seed_id]

    attempt_id = getattr(req, "attempt_id", None)
    if attempt_id is not None:
        from .seed_launch import require_attempt_plan

        require_attempt_plan(getattr(plan, "raw", None) or {}, attempt_id)
        args += ["--require-launch-attempt", "--launch-attempt-id", attempt_id]

    from . import model_slots

    try:
        resolved_copilot_args = model_slots.validate_passthrough_args(
            getattr(req, "copilot_args", None),
        )
        slot_id = getattr(req, "model_slot", None)
        if not resolved_copilot_args and slot_id:
            slot = model_slots.resolve_slot(slot_id, project=getattr(req, "project", None))
            if slot is not None:
                resolved_copilot_args = slot.copilot_args()
    except ValueError as error:
        print(f"error: invalid launch model options: {error}")
        return 1
    if resolved_copilot_args:
        args += ["--", *resolved_copilot_args]

    is_windows = _core()._is_windows()
    no_mux = bool(getattr(req, "no_mux", False))

    if getattr(req, "new_window", False):
        from . import new_window_spawn

        argv = (
            ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(script), *args]
            if is_windows
            else ["bash", str(script), *args]
        )
        # A new window is a genuinely separate process (never replacing or
        # blocking this one), so a one-off env override is passed EXPLICITLY
        # to the spawned child rather than mutated onto `os.environ` -- that
        # global mutation would never be undone and would leak into every
        # later or concurrent spawn in this (long-lived Picker) process.
        env = {**os.environ, "WORKTREE_NO_MUX": "1"} if no_mux else None
        title = str(getattr(plan, "worktree_id", None) or req.worktree_id or req.project)
        try:
            new_window_spawn.spawn_detached_new_window(argv, title=title, env=env)
        except new_window_spawn.NewWindowSpawnError as error:
            print(f"error: could not open a new window: {error}")
            return 1
        return 0

    # Every other path below either exec-replaces this process (POSIX) or
    # blocks on it (Windows `Popen().wait()`) -- there is no "later spawn"
    # to leak into, so the pre-existing `os.environ` mutation is harmless
    # here (unlike the new_window branch above).
    if no_mux:
        os.environ["WORKTREE_NO_MUX"] = "1"
    if is_windows:
        if not no_mux and os.environ.get("WORKTREE_NO_MUX") != "1":
            from .terminal_launch import prepare

            if prepare(Path(script), args, attempt_id):
                return 0
        argv = ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(script), *args]
        proc = subprocess.Popen(argv)
        try:
            return proc.wait()
        except KeyboardInterrupt:
            try:
                return proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                return 130  # 128 + SIGINT(2)
    os.execvp("bash", ["bash", str(script), *args])
    return 1  # unreachable -- os.execvp replaces the process


def _run_relocated_remote_launch(
    plan: Any,
    script: Path | str,
    *,
    attempt_id: str | None = None,
) -> int | None:
    """Delegate a remote SSH launch to the native ``launch-session.{ps1,sh}`` wrapper.

    Python exits before ``ssh`` starts (via ``CE_TERMINAL_LAUNCH`` on Windows or
    ``os.execvp`` on POSIX), keeping ``worktree-manager`` out of the long-lived
    SSH process tree while the native shell wrapper registers and releases the
    terminal attachment lease. Returns ``None`` on Windows if ``prepare`` declines
    the offer so the caller can fall back cleanly.
    """
    from . import launcher

    raw = getattr(plan, "raw", None) or {}
    ssh_alias = str(raw.get("ssh_alias") or "")
    remote_command = str(raw.get("remote_command") or "")
    if not ssh_alias or not remote_command:
        return 1
    ssh_argv = ["ssh", "-t", "-o", "ConnectTimeout=10", ssh_alias, remote_command]
    is_windows = _core()._is_windows()
    if is_windows and launcher._windows_command_too_long(ssh_argv):
        print(
            "error: SSH arguments exceed the Windows command-line limit; "
            "shorten the startup prompt. The target was not contacted."
        )
        return 1

    args = ["--remote-attach"]
    wt_id = str(getattr(plan, "worktree_id", None) or raw.get("worktree_id") or "").strip()
    origin_env_id = str(raw.get("origin_env_id") or "").strip()
    target_machine = str(raw.get("target_machine") or "").strip()
    target_env = str(raw.get("target_env") or "").strip()
    tab_title = str(raw.get("tab_title") or "").strip()
    if wt_id:
        args += ["--worktree-id", wt_id]
    if origin_env_id:
        args += ["--origin-env-id", origin_env_id]
    if target_machine:
        args += ["--machine", target_machine]
    if target_env:
        args += ["--env", target_env]
    if tab_title:
        args += ["--tab-title", tab_title]
    args += ["--", *ssh_argv]

    if is_windows:
        from .terminal_launch import prepare

        return 0 if prepare(Path(script), args, attempt_id) else None
    os.execvp("bash", ["bash", str(script), *args])
    return 1  # unreachable -- os.execvp replaces the process


def dispatch_remote_launch(
    plan: Any,
    *,
    attempt_id: str | None,
    want_mux: bool,
) -> int:
    """Route a remote SSH plan through the native shell wrapper when available, else fallback."""
    from . import launch_observations, launcher, terminal_launch as _tl

    script = _core()._relocated_launch_script()
    is_win = _core()._is_windows()
    if script is not None and (not is_win or _tl.available()):
        if is_win:
            prepared_rc = _run_relocated_remote_launch(plan, script, attempt_id=attempt_id)
            if prepared_rc is not None:
                return prepared_rc
        else:
            return launch_observations.launch(
                attempt_id, lambda: _run_relocated_remote_launch(plan, script, attempt_id=attempt_id) or 0,
            )
    return launch_observations.launch(attempt_id, lambda: launcher.launch(plan, want_mux=want_mux))


def _run_relocated_venue_launch(
    provider: str,
    venue: str,
    binstub: str,
    script: Path | str,
    *,
    attempt_id: str | None = None,
) -> int | None:
    """Route an ``agent-containers`` / ``agent-codespaces`` CLI session through the native shell wrapper."""
    target_argv = [binstub, "copilot", venue]
    origin_env_id = f"{provider.lower()}:{venue.lower()}"
    tab_title = f"[{provider}] {venue}"
    args = [
        "--remote-attach",
        "--worktree-id", venue,
        "--origin-env-id", origin_env_id,
        "--machine", provider,
        "--env", "venue",
        "--tab-title", tab_title,
        "--",
        *target_argv,
    ]
    is_windows = _core()._is_windows()
    if is_windows:
        from .terminal_launch import prepare

        return 0 if prepare(Path(script), args, attempt_id) else None
    os.execvp("bash", ["bash", str(script), *args])
    return 1  # unreachable -- os.execvp replaces the process


def dispatch_venue_launch(
    provider: str,
    venue: str,
    *,
    attempt_id: str | None,
) -> int:
    """Dispatch a Picker ``open-venue`` decision without premature ``launcher-returned`` on Windows handoff."""
    import shutil

    from . import launch_observations, launcher, terminal_launch as _tl

    binstub = shutil.which(provider) if provider and venue else None
    if not binstub:
        return launch_observations.launch(
            attempt_id, lambda: launcher.open_venue(provider, venue),
        )
    script = _core()._relocated_launch_script()
    is_win = _core()._is_windows()
    if script is not None and is_win and _tl.available():
        prepared_rc = _run_relocated_venue_launch(
            provider, venue, binstub, script, attempt_id=attempt_id,
        )
        if prepared_rc is not None:
            return prepared_rc
        return launch_observations.launch(
            attempt_id, lambda: subprocess.run([binstub, "copilot", venue]).returncode,
        )
    return launch_observations.launch(
        attempt_id, lambda: launcher.open_venue(provider, venue),
    )
