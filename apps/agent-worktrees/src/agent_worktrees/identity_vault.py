"""Optional owner-key source through the vault's unlock-free cache CLI."""

from __future__ import annotations

import binascii
import json
import logging
import os
import signal
import subprocess
import threading
import time
from typing import Any

from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job

log = logging.getLogger("agent-worktrees")
ARGV_ENV = "AGENT_WORKTREES_IDENTITY_VAULT_ARGV"
ENTRY_ENV = "AGENT_WORKTREES_IDENTITY_VAULT_ENTRY"
DEFAULT_ENTRY = "Identity/PR-attribution"
_READ_TIMEOUT = 15
# Owning payload gates validate installation provenance before entering Python;
# their cold native-shell startup is part of this bounded subprocess contract.
_PAYLOAD_READ_TIMEOUT = 45


def _wait_without_reaping(pid: int) -> int:
    waitid_fn = getattr(os, "waitid", None)
    if waitid_fn is None:
        raise RuntimeError("vault key reader requires a non-reaping POSIX exit observer")
    p_pid = getattr(os, "P_PID")
    flags = getattr(os, "WEXITED") | getattr(os, "WNOHANG") | getattr(os, "WNOWAIT")
    deadline = time.monotonic() + 2
    while True:
        # Retain the leader's PID/PGID until group cleanup; wait() would release it.
        status = waitid_fn(p_pid, pid, flags)
        if status is not None:
            return int(status.si_status)
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired("vault key reader", 2)
        time.sleep(0.01)


def _read_command_output(
    argv: list[str], *, env: dict[str, str] | None = None,
    timeout: float | None = None, limit: int = 128, input_data: bytes | None = None,
) -> tuple[int, bytes]:
    if input_data is not None and (not isinstance(input_data, bytes) or len(input_data) > 32768):
        raise ValueError("vault adapter input is invalid or oversized")
    if os.name != "nt" and not all(
        hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")
    ):
        raise RuntimeError("vault key reader requires a non-reaping POSIX exit observer")
    extra_spawn: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
    process, job = spawn_sync_in_kill_on_close_job(
        argv, require_job=True, allow_breakaway=False,
        stdin=subprocess.DEVNULL if input_data is None else subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=env, **no_window_kwargs(),
        **extra_spawn,
    )
    done = threading.Event()
    output: list[bytes] = []
    input_failed = threading.Event()
    input_done = threading.Event()

    def read() -> None:
        try:
            if process.stdout is not None:
                output.append(process.stdout.read(limit + 1))
        finally:
            done.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    writer = None
    if input_data is not None:
        def write() -> None:
            try:
                if process.stdin is None:
                    raise OSError("missing stdin pipe")
                with process.stdin:
                    process.stdin.write(input_data)
            except (OSError, ValueError):
                input_failed.set()
            finally:
                input_done.set()

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
    owns_group_identity = True
    try:
        if not done.wait(_READ_TIMEOUT if timeout is None else timeout) or not output or len(output[0]) > limit:
            raise ValueError("vault key output invalid or timed out")
        if writer is not None and (not input_done.wait(2) or input_failed.is_set()):
            raise ValueError("vault adapter input was not accepted")
        if os.name == "nt":
            status = process.wait(timeout=2)
        else:
            try:
                status = _wait_without_reaping(process.pid)
            except ChildProcessError:
                owns_group_identity = False
                raise ValueError("vault key reader identity no longer owned") from None
        return status, output[0]
    finally:
        if job is not None:
            job.close()
        elif os.name != "nt" and owns_group_identity:
            killpg_fn = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if killpg_fn is not None and sigkill is not None:
                try:
                    killpg_fn(process.pid, sigkill)
                except ProcessLookupError:
                    pass
                except OSError:
                    log.warning("Vault key reader process-group cleanup failed.")
                    process.kill()
            else:
                process.kill()
        elif os.name == "nt" and process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.warning("Vault key reader did not exit within cleanup deadline.")
        reader.join(timeout=2)
        if writer is not None:
            writer.join(timeout=2)
            if writer.is_alive():
                log.warning("Vault adapter input writer did not exit within cleanup deadline.")
        if not reader.is_alive() and process.stdout is not None:
            process.stdout.close()


def _read_key_output(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> bytes:
    status, output = _read_command_output(argv, env=env, timeout=timeout)
    if status:
        raise ValueError("vault cache read failed")
    return output


_DEFAULT_READ_KEY_OUTPUT = _read_key_output


def legacy_argv_override() -> str | None:
    encoded = os.environ.get(ARGV_ENV)
    return encoded if encoded and encoded.strip() else None


def load_cached_vault_keys(source: dict[str, Any] | None = None) -> tuple[bytes, ...]:
    """Fetch all usable owner keys from the vault cache in one bounded read.

    Accepts either a single base64-encoded 32-byte key or a multi-key
    version-1 keyring JSON payload (``{version: 1, active_kid, keys}``). Never
    unlocks or creates a key implicitly. No output or subprocess error detail
    containing credentials is ever included in diagnostics.
    """
    try:
        from . import identity_github
        from .identity_vault_settings import load_settings, source_environment, validate_argv, validate_settings

        encoded = legacy_argv_override() if source is None else None
        settings: dict[str, Any] | None
        if source is not None:
            settings = validate_settings(source)
        else:
            settings = load_settings() if encoded is None else None
        if encoded is not None:
            argv = validate_argv(json.loads(encoded))
            entry = os.environ.get(ENTRY_ENV, DEFAULT_ENTRY)
        else:
            if settings is None:
                return ()
            argv = validate_argv(settings["argv"])
            entry = str(settings["entry"])
        if not entry or entry.startswith("-") or any(char in entry for char in "\r\n\x00"):
            raise ValueError("invalid vault entry")
        command = [*argv, "get", entry, "password", "--cache-only"]
        read_env = source_environment(settings) if settings is not None else None
        read_timeout = _PAYLOAD_READ_TIMEOUT if settings is not None else None
        if _read_key_output is not _DEFAULT_READ_KEY_OUTPUT:
            output = (
                _read_key_output(command, env=read_env, timeout=read_timeout)
                if settings is not None
                else _read_key_output(command)
            )
        else:
            status, output = _read_command_output(
                command,
                env=read_env,
                timeout=read_timeout,
                limit=identity_github.MAX_REMOTE_BYTES,
            )
            if status:
                raise ValueError("vault cache read failed")
        active_kid, keys = identity_github.parse_keyring_bytes(output)
        return identity_github.ordered_keys(active_kid, keys)
    except (OSError, ValueError, RuntimeError, binascii.Error, UnicodeError, subprocess.TimeoutExpired):
        log.warning(
            "Encrypted PR attribution omitted: shared vault key unavailable; "
            "explicitly populate its protected cache after unlocking."
        )
        return ()


def load_cached_vault_key(source: dict[str, Any] | None = None) -> bytes | None:
    """Fetch the active owner key from the vault cache, never unlock or create implicitly."""
    keys = load_cached_vault_keys(source)
    return keys[0] if keys else None
