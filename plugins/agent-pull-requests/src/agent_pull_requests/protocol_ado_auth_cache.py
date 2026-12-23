"""Short-lived, user-private disk cache for Azure CLI AAD access tokens.

Eliminates the ~6–7s Windows ``az account get-access-token`` cold-start penalty
across consecutive ``agent-pull-requests`` invocations while bounding token
lifetime, keying on Azure CLI profile state (so ``az login`` / ``az account set``
auto-invalidates immediately), refusing symlinked paths, and enforcing ``0o600``
permissions on POSIX.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

AAD_CACHE_DISABLE_ENV = "AGENT_PULL_REQUESTS_DISABLE_AAD_CACHE"
AAD_CACHE_DIR_ENV = "AGENT_PULL_REQUESTS_AAD_CACHE_DIR"
DEFAULT_AAD_CACHE_MAX_TTL_S = 900.0  # 15 minutes hard ceiling
DEFAULT_AAD_EXPIRY_MARGIN_S = 300.0  # refresh 5 minutes before token expiry


def is_aad_cache_disabled() -> bool:
    """Return True when the AAD token cache is explicitly disabled via environment."""
    raw = os.environ.get(AAD_CACHE_DISABLE_ENV, "").strip().lower()
    return raw not in {"", "0", "false", "no", "off"}


def _azure_config_dir() -> Path:
    raw = os.environ.get("AZURE_CONFIG_DIR", "").strip()
    return Path(raw) if raw else Path.home() / ".azure"


def _azure_profile_fingerprint(az_dir: Path) -> str:
    """Return a cheap mtime/size fingerprint of Azure CLI profile & MSAL cache files."""
    parts: list[str] = [str(az_dir)]
    for name in ("azureProfile.json", "msal_token_cache.json", "msal_token_cache.bin"):
        p = az_dir / name
        try:
            st = p.stat()
            parts.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{name}:absent")
    return "|".join(parts)


def resolve_aad_cache_dir() -> Path:
    """Resolve the user-private directory for short-lived AAD token cache files."""
    explicit = os.environ.get(AAD_CACHE_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit)
    state_root = os.environ.get("AGENT_PULL_REQUESTS_STATE_ROOT", "").strip()
    if state_root:
        return Path(state_root) / "aad-cache"
    home = Path.home()
    footprint_file = home / ".copilot-extensions" / "install-footprint"
    try:
        if footprint_file.is_file() and not footprint_file.is_symlink():
            if footprint_file.read_text(encoding="utf-8").strip() == "new":
                return home / ".copilot-extensions" / "apps" / "agent-pull-requests" / "cache"
    except OSError:
        pass
    return home / ".agent-pull-requests" / "cache"


def _cache_file_path(resource: str, *, cache_dir: Path | None = None) -> Path:
    base = cache_dir if cache_dir is not None else resolve_aad_cache_dir()
    fp = _azure_profile_fingerprint(_azure_config_dir())
    digest = hashlib.sha256(f"{resource}|{fp}".encode("utf-8")).hexdigest()[:24]
    return base / f"ado-aad-{digest}.json"


def _is_unsafe_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if path.parent.is_symlink():
            return True
    except OSError:
        return True
    return False


def _jwt_expiry_epoch(token: str) -> float | None:
    """Best-effort decode of the ``exp`` claim from a JWT access token (no crypto verification)."""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1]
    pad = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = obj.get("exp") if isinstance(obj, dict) else None
    if isinstance(exp, (int, float)) and exp > 0:
        return float(exp)
    return None


def _parse_az_token_json(stdout: str, *, now: float) -> tuple[str | None, float]:
    """Parse ``az account get-access-token --output json`` -> ``(token, expires_at_epoch)``."""
    try:
        data: Any = json.loads(stdout)
    except ValueError:
        return None, 0.0
    if not isinstance(data, dict):
        return None, 0.0
    token = str(data.get("accessToken") or "").strip()
    if not token:
        return None, 0.0
    raw_exp = data.get("expires_on")
    exp_epoch: float | None = None
    if isinstance(raw_exp, (int, float)) and raw_exp > 0:
        exp_epoch = float(raw_exp)
    elif isinstance(raw_exp, str) and raw_exp.strip().isdigit():
        exp_epoch = float(int(raw_exp.strip()))
    if exp_epoch is None:
        exp_epoch = _jwt_expiry_epoch(token)
    if exp_epoch is None:
        exp_epoch = now + DEFAULT_AAD_CACHE_MAX_TTL_S
    capped = min(exp_epoch - DEFAULT_AAD_EXPIRY_MARGIN_S, now + DEFAULT_AAD_CACHE_MAX_TTL_S)
    return token, capped


def read_cached_ado_aad_token(
    resource: str,
    *,
    cache_dir: Path | None = None,
    now: float | None = None,
) -> str | None:
    """Return a still-fresh cached AAD token for ``resource``, or ``None``."""
    if is_aad_cache_disabled():
        return None
    path = _cache_file_path(resource, cache_dir=cache_dir)
    if _is_unsafe_path(path) or not path.is_file():
        return None
    if os.name != "nt":
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                return None
        except OSError:
            return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("resource") != resource:
        return None
    token = data.get("access_token")
    valid_until = data.get("valid_until")
    if not isinstance(token, str) or not token.strip() or not isinstance(valid_until, (int, float)):
        return None
    cur = time.time() if now is None else now
    if cur >= float(valid_until):
        return None
    return token.strip()


def write_cached_ado_aad_token(
    resource: str,
    token: str,
    valid_until: float,
    *,
    cache_dir: Path | None = None,
    now: float | None = None,
) -> None:
    """Atomically persist a short-lived AAD token in a private user cache file."""
    if is_aad_cache_disabled() or not token.strip():
        return
    cur = time.time() if now is None else now
    if valid_until <= cur:
        return
    path = _cache_file_path(resource, cache_dir=cache_dir)
    if _is_unsafe_path(path):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                pass
        if _is_unsafe_path(path):
            return
        payload = json.dumps({
            "version": 1,
            "resource": resource,
            "access_token": token.strip(),
            "valid_until": float(valid_until),
        }, separators=(",", ":"))
        fd, tmp_name = tempfile.mkstemp(prefix=".ado-aad-", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            if sys.platform != "win32":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError:
        return


def invalidate_cached_ado_aad_token(
    resource: str, *, cache_dir: Path | None = None,
) -> None:
    """Delete the cached AAD token for ``resource`` (e.g., after HTTP 401/203)."""
    path = _cache_file_path(resource, cache_dir=cache_dir)
    if _is_unsafe_path(path):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def get_or_mint_ado_aad_token(
    resource: str,
    *,
    cache_dir: Path | None = None,
    force_refresh: bool = False,
) -> str | None:
    """Return a cached Azure CLI AAD access token or mint a fresh one via ``az``."""
    if not force_refresh:
        cached = read_cached_ado_aad_token(resource, cache_dir=cache_dir)
        if cached:
            return cached
    az_bin = shutil.which("az")
    if not az_bin:
        return None
    argv = [
        az_bin,
        "account",
        "get-access-token",
        "--resource",
        resource,
        "--output",
        "json",
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed az account get-access-token invocation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    now = time.time()
    token, valid_until = _parse_az_token_json(proc.stdout, now=now)
    if not token:
        return None
    write_cached_ado_aad_token(resource, token, valid_until, cache_dir=cache_dir, now=now)
    return token


__all__ = [
    "AAD_CACHE_DIR_ENV",
    "AAD_CACHE_DISABLE_ENV",
    "DEFAULT_AAD_CACHE_MAX_TTL_S",
    "DEFAULT_AAD_EXPIRY_MARGIN_S",
    "get_or_mint_ado_aad_token",
    "invalidate_cached_ado_aad_token",
    "is_aad_cache_disabled",
    "read_cached_ado_aad_token",
    "resolve_aad_cache_dir",
    "write_cached_ado_aad_token",
]
