"""Optional owner-key source through the vault's unlock-free cache CLI."""

from __future__ import annotations

import binascii
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import stat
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
_DIRECT_READ_TIMEOUT = 10
# Owning payload gates validate installation provenance before entering Python;
# their cold native-shell startup is part of this bounded subprocess contract.
_PAYLOAD_READ_TIMEOUT = 45
_STDERR_CLASSIFY_LIMIT = 512
_SLOT_RE = re.compile(r"^[0-9A-Za-z][A-Za-z0-9._+-]*$")
_WRAPPER_NAMES = frozenset({
    "agent-vault",
    "agent-vault.cmd",
    "agent-vault.bat",
    "agent-vault.ps1",
    "agent-vault.sh",
})

_CACHE_FAILURE_MESSAGES: dict[str, str] = {
    "cache_empty": (
        "Configured vault identity cache is empty (shared owner key is not cached). "
        "Unlock the vault and run `agent-worktrees identity-vault setup` to populate its protected cache."
    ),
    "cache_locked": (
        "Configured vault identity cache is locked or unreadable. "
        "Unlock the vault and refresh its protected cache with `agent-worktrees identity-vault setup`."
    ),
    "cache_unavailable": (
        "Configured vault protected cache is unavailable. "
        "Enable the protected cache and run `agent-worktrees identity-vault setup`."
    ),
    "cache_timeout": (
        "Reading the configured vault identity cache timed out. "
        "Check vault cache availability and run `agent-worktrees identity-vault setup`."
    ),
    "context_invalid": (
        "Configured vault identity context is invalid. "
        "Re-run `agent-worktrees identity-vault setup` to repair the pinned vault selection."
    ),
    "config_invalid": (
        "Configured vault identity settings are invalid or unreadable. "
        "Re-run `agent-worktrees identity-vault setup`."
    ),
    "vault_unavailable": (
        "Configured vault executable is unavailable. "
        "Verify the selected agent-vault installation and run `agent-worktrees identity-vault setup`."
    ),
    "cache_invalid": (
        "Configured vault identity cache entry is malformed. "
        "Inspect the shared owner key in the vault without replacing it."
    ),
}


@dataclass(frozen=True)
class VaultCacheResult:
    """Result of a cache-only vault key lookup with sanitized failure classification."""

    keys: tuple[bytes, ...]
    reason: str | None = None
    message: str | None = None


def format_cache_failure(reason: str | None) -> str:
    """Map an allowlisted failure reason to a static, secret-free diagnostic."""
    if reason and reason in _CACHE_FAILURE_MESSAGES:
        return _CACHE_FAILURE_MESSAGES[reason]
    return _CACHE_FAILURE_MESSAGES["cache_unavailable"]


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _is_reparse(info)


def _is_ordinary_file(path: Path, *, max_size: int | None = None) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or _is_reparse(info):
        return False
    return max_size is None or info.st_size <= max_size


def _valid_venv_python(venv_dir: Path) -> Path | None:
    if not _is_ordinary_dir(venv_dir):
        return None
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    if not _is_ordinary_dir(bin_dir):
        return None
    interpreter = bin_dir / ("python.exe" if os.name == "nt" else "python")
    if os.name == "nt":
        return interpreter if _is_ordinary_file(interpreter) else None
    try:
        return interpreter if interpreter.is_file() and os.access(interpreter, os.X_OK) else None
    except OSError:
        return None


def _resolve_direct_vault_python(vault_home: Path) -> Path | None:
    """Resolve the active validated Python executable inside ``vault_home``."""
    if not vault_home.is_absolute() or not _is_ordinary_dir(vault_home):
        return None
    selector = vault_home / "current-version"
    if selector.exists() or selector.is_symlink():
        if not _is_ordinary_file(selector, max_size=4096):
            return None
        try:
            slot = selector.read_bytes().decode("utf-8-sig").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not slot or slot.endswith(".") or not _SLOT_RE.fullmatch(slot):
            return None
        versions_dir = vault_home / "versions"
        if not _is_ordinary_dir(versions_dir):
            return None
        slot_dir = versions_dir / slot
        if not _is_ordinary_dir(slot_dir):
            return None
        marker_path = slot_dir / ".install-complete.json"
        if not _is_ordinary_file(marker_path, max_size=65536):
            return None
        try:
            marker = json.loads(marker_path.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(marker, dict) or marker.get("version") != slot:
            return None
        # Application-footprint layout keeps the venv in ``versions/<slot>/.venv``;
        # legacy versioned-venv slots place ``Scripts`` / ``bin`` directly in ``versions/<slot>``.
        for candidate in (slot_dir / ".venv", slot_dir):
            python_exe = _valid_venv_python(candidate)
            if python_exe is not None:
                return python_exe
        return None
    return _valid_venv_python(vault_home / ".venv")


def _expected_identity_cache_dir(
    kpdb: str, vault_home: Path, installation_id: str,
) -> Path:
    """Compute the canonical vault-owned identity cache directory for a pinned database."""
    identity = json.dumps(
        {
            "version": 1,
            "database": os.path.normcase(str(Path(kpdb).resolve())),
            "home": os.path.normcase(str(vault_home.resolve())),
            "installation_id": installation_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()
    return (vault_home.resolve() / "cache" / "identity" / digest).resolve()


def _cache_scope_matches_pinned_home(env: dict[str, Any], vault_home: Path) -> bool:
    """Verify ``AGENT_VAULT_CACHE_DIR`` matches the pinned database/home/installation scope."""
    raw_pin = env.get("AGENT_VAULT_PINNED_CONTEXT", "")
    cache_dir = env.get("AGENT_VAULT_CACHE_DIR", "")
    cache_enabled = env.get("AGENT_VAULT_CACHE", "")
    installation_id = env.get("AGENT_VAULT_INSTALLATION_ID", "")
    if (
        cache_enabled != "1"
        or not isinstance(raw_pin, str)
        or not isinstance(cache_dir, str)
        or not isinstance(installation_id, str)
        or not cache_dir
        or not os.path.isabs(cache_dir)
    ):
        return False
    try:
        pin = json.loads(raw_pin)
    except (ValueError, TypeError):
        return False
    if not isinstance(pin, dict) or not isinstance(pin.get("kpdb"), str) or not pin["kpdb"]:
        return False
    expected = _expected_identity_cache_dir(pin["kpdb"], vault_home, installation_id)
    selected = Path(cache_dir).resolve()
    return os.path.normcase(str(selected)) == os.path.normcase(str(expected))


def resolve_cache_lookup_argv(
    argv: list[str], settings: dict[str, Any] | None,
) -> tuple[list[str], bool]:
    """Resolve a direct Python executable for cache-only lookups when ``argv`` is a wrapper.

    Avoids spawning nested ``cmd.exe`` / PowerShell / shell payload launchers on
    every write while staying bound to the pinned ``AGENT_VAULT_HOME`` runtime
    and preserving vault-owned database/home/installation cache-scope validation
    (never searching PATH, bypassing managed receipts, or selecting another installation).
    """
    if settings is None or len(argv) != 1:
        return list(argv), False
    if Path(argv[0]).name.lower() not in _WRAPPER_NAMES:
        return list(argv), False
    env = settings.get("env")
    if not isinstance(env, dict):
        return list(argv), False
    # Managed namespaced receipts are validated by the owning payload gate.
    if env.get("COPILOT_EXTENSIONS_CONTEXT"):
        return list(argv), False
    vault_home = env.get("AGENT_VAULT_HOME", "")
    if not isinstance(vault_home, str) or not vault_home or not os.path.isabs(vault_home):
        return list(argv), False
    vault_home_path = Path(vault_home)
    if not _cache_scope_matches_pinned_home(env, vault_home_path):
        raise ValueError("context_invalid")
    python_exe = _resolve_direct_vault_python(vault_home_path)
    if python_exe is None:
        return list(argv), False
    return [str(python_exe), "-I", "-X", "utf8", "-B", "-m", "agent_vault"], True


def _classify_cache_error(stderr: bytes) -> str:
    """Classify sanitized vault stderr into an allowlisted reason without echoing output."""
    text = stderr.decode("utf-8", errors="ignore").lower()
    if (
        "cache_decryption_unavailable" in text
        or "cache_read_failed" in text
        or "protected cache is busy" in text
    ):
        return "cache_locked"
    if "cache_missing" in text or "not in cache" in text:
        return "cache_empty"
    if "context_invalid" in text:
        return "context_invalid"
    if "cache_unavailable" in text:
        return "cache_unavailable"
    return "cache_unavailable"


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


def _read_command_result(
    argv: list[str], *, env: dict[str, str] | None = None,
    timeout: float | None = None, limit: int = 128, input_data: bytes | None = None,
    stderr_limit: int = 0,
) -> tuple[int, bytes, bytes]:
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
        stderr=subprocess.PIPE if stderr_limit > 0 else subprocess.DEVNULL, env=env,
        **no_window_kwargs(),
        **extra_spawn,
    )
    done = threading.Event()
    output: list[bytes] = []
    err_done = threading.Event()
    err_output: list[bytes] = []
    input_failed = threading.Event()
    input_done = threading.Event()

    def read() -> None:
        try:
            if process.stdout is not None:
                output.append(process.stdout.read(limit + 1))
        finally:
            done.set()

    def read_err() -> None:
        try:
            if process.stderr is not None:
                # Drain stderr concurrently so the child never blocks on a full pipe,
                # keeping only the first ``stderr_limit`` bytes for allowlist classification.
                kept = bytearray()
                while True:
                    chunk = process.stderr.read(256)
                    if not chunk:
                        break
                    if len(kept) < stderr_limit:
                        kept.extend(chunk[: stderr_limit - len(kept)])
                err_output.append(bytes(kept))
        finally:
            err_done.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    err_reader: threading.Thread | None = None
    if stderr_limit > 0:
        err_reader = threading.Thread(target=read_err, daemon=True)
        err_reader.start()
    else:
        err_done.set()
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
    eff_timeout = _READ_TIMEOUT if timeout is None else timeout
    try:
        if not done.wait(eff_timeout):
            raise subprocess.TimeoutExpired("vault key reader", eff_timeout)
        if not output or len(output[0]) > limit:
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
        if err_reader is not None:
            err_done.wait(1)
        return status, output[0], (err_output[0] if err_output else b"")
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
        if err_reader is not None:
            err_reader.join(timeout=2)
        if writer is not None:
            writer.join(timeout=2)
            if writer.is_alive():
                log.warning("Vault adapter input writer did not exit within cleanup deadline.")
        if not reader.is_alive() and process.stdout is not None:
            process.stdout.close()
        if (err_reader is None or not err_reader.is_alive()) and process.stderr is not None:
            process.stderr.close()


def _read_command_output(
    argv: list[str], *, env: dict[str, str] | None = None,
    timeout: float | None = None, limit: int = 128, input_data: bytes | None = None,
) -> tuple[int, bytes]:
    try:
        status, output, _ = _read_command_result(
            argv, env=env, timeout=timeout, limit=limit, input_data=input_data,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("vault key output invalid or timed out") from exc
    return status, output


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


def load_cached_vault_keys_result(source: dict[str, Any] | None = None) -> VaultCacheResult:
    """Fetch all usable owner keys from the vault cache with a sanitized diagnostic."""
    from . import identity_github
    from .identity_vault_settings import load_settings, source_environment, validate_argv, validate_settings

    try:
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
                return VaultCacheResult(())
            argv = validate_argv(settings["argv"])
            entry = str(settings["entry"])
        if not entry or entry.startswith("-") or any(char in entry for char in "\r\n\x00"):
            raise ValueError("invalid vault entry")
    except (OSError, ValueError, RuntimeError):
        return VaultCacheResult((), "config_invalid", format_cache_failure("config_invalid"))

    try:
        exec_argv, is_direct = resolve_cache_lookup_argv(argv, settings)
    except ValueError:
        return VaultCacheResult((), "context_invalid", format_cache_failure("context_invalid"))
    command = [*exec_argv, "get", entry, "password", "--cache-only"]
    read_env = source_environment(settings) if settings is not None else None
    if is_direct and read_env is not None:
        read_env["AGENT_VAULT_ENFORCE_PAYLOAD_CACHE_SCOPE"] = "1"
    if settings is not None:
        read_timeout: float | None = (
            _DIRECT_READ_TIMEOUT if is_direct else _PAYLOAD_READ_TIMEOUT
        )
    else:
        read_timeout = None

    try:
        if _read_key_output is not _DEFAULT_READ_KEY_OUTPUT:
            output = (
                _read_key_output(command, env=read_env, timeout=read_timeout)
                if settings is not None
                else _read_key_output(command)
            )
        else:
            status, output, stderr = _read_command_result(
                command,
                env=read_env,
                timeout=read_timeout,
                limit=identity_github.MAX_REMOTE_BYTES,
                stderr_limit=_STDERR_CLASSIFY_LIMIT,
            )
            if status:
                reason = _classify_cache_error(stderr)
                return VaultCacheResult((), reason, format_cache_failure(reason))
    except subprocess.TimeoutExpired:
        return VaultCacheResult((), "cache_timeout", format_cache_failure("cache_timeout"))
    except FileNotFoundError:
        return VaultCacheResult((), "vault_unavailable", format_cache_failure("vault_unavailable"))
    except OSError:
        return VaultCacheResult((), "vault_unavailable", format_cache_failure("vault_unavailable"))
    except (ValueError, RuntimeError):
        return VaultCacheResult((), "cache_unavailable", format_cache_failure("cache_unavailable"))

    if not output or not output.strip():
        return VaultCacheResult((), "cache_empty", format_cache_failure("cache_empty"))
    try:
        active_kid, keys = identity_github.parse_keyring_bytes(output)
        return VaultCacheResult(identity_github.ordered_keys(active_kid, keys))
    except (ValueError, binascii.Error, UnicodeError):
        return VaultCacheResult((), "cache_invalid", format_cache_failure("cache_invalid"))


def load_cached_vault_keys(source: dict[str, Any] | None = None) -> tuple[bytes, ...]:
    """Fetch all usable owner keys from the vault cache in one bounded read.

    Accepts either a single base64-encoded 32-byte key or a multi-key
    version-1 keyring JSON payload (``{version: 1, active_kid, keys}``). Never
    unlocks or creates a key implicitly. No output or subprocess error detail
    containing credentials is ever included in diagnostics.
    """
    result = load_cached_vault_keys_result(source)
    if result.reason is not None:
        log.warning(
            "Encrypted PR attribution omitted: shared vault key unavailable (%s); %s",
            result.reason,
            result.message or "explicitly populate its protected cache after unlocking.",
        )
    return result.keys


def load_cached_vault_key(source: dict[str, Any] | None = None) -> bytes | None:
    """Fetch the active owner key from the vault cache, never unlock or create implicitly."""
    keys = load_cached_vault_keys(source)
    return keys[0] if keys else None
