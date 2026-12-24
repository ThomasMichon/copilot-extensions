"""Short-lived, user-private disk cache for Azure CLI AAD access tokens.

Eliminates the ~6-7s Windows ``az account get-access-token`` cold-start penalty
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
import subprocess
import time
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .watch_private import require_private, write_private
from .watch_storage import StateCommitUncertain

AAD_CACHE_DISABLE_ENV = "AGENT_PULL_REQUESTS_DISABLE_AAD_CACHE"
AAD_CACHE_DIR_ENV = "AGENT_PULL_REQUESTS_AAD_CACHE_DIR"
AAD_VAULT_CACHE_DISABLE_ENV = "AGENT_PULL_REQUESTS_DISABLE_VAULT_TOKEN_CACHE"
DEFAULT_AAD_CACHE_MAX_TTL_S = 900.0  # 15 minutes hard ceiling
DEFAULT_AAD_EXPIRY_MARGIN_S = 300.0  # refresh 5 minutes before token expiry


def is_vault_token_cache_disabled() -> bool:
    raw = os.environ.get(AAD_VAULT_CACHE_DISABLE_ENV, "").strip().lower()
    return raw not in {"", "0", "false", "no", "off"}


def _try_vault_acquire_ado_token(
    resource: str, *, force_refresh: bool = False,
) -> tuple[str | None, bool]:
    """Acquire an Azure CLI AAD token through ``agent-vault``'s cross-process token cache.

    Returns ``(token, vault_reachable)``. When ``vault_reachable`` is True, callers
    must not fall back to reading or writing the local disk cache so Vault's
    invalidation revision remains authoritative across processes.
    """
    if is_aad_cache_disabled() or is_vault_token_cache_disabled():
        return None, False
    vault_bin = shutil.which("agent-vault")
    if not vault_bin:
        return None, False
    argv = [
        vault_bin,
        "token-cache",
        "get",
        "--provider",
        "az",
        "--resource",
        resource,
        "--json",
    ]
    if force_refresh:
        argv.append("--refresh")
    try:
        proc = subprocess.run(  # noqa: S603 - fixed agent-vault token-cache invocation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=35.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None, False
    try:
        parsed: Any = json.loads(proc.stdout)
    except ValueError:
        return None, False
    if not isinstance(parsed, dict) or not isinstance(parsed.get("ok"), bool):
        return None, False
    if proc.returncode != 0 or parsed.get("ok") is not True:
        return None, True
    token = str(parsed.get("access_token") or "").strip()
    raw_valid = parsed.get("valid_until")
    valid_until = float(raw_valid) if isinstance(raw_valid, (int, float)) else 0.0
    if not token or valid_until <= time.time():
        return None, True
    return token, True


def _try_vault_invalidate_ado_token(resource: str) -> None:
    if is_vault_token_cache_disabled():
        return
    vault_bin = shutil.which("agent-vault")
    if not vault_bin:
        return
    argv = [
        vault_bin,
        "token-cache",
        "invalidate",
        "--provider",
        "az",
        "--resource",
        resource,
        "--json",
    ]
    try:
        subprocess.run(  # noqa: S603 - fixed agent-vault token-cache invalidation
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return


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


def _cache_file_path(
    resource: str, *, cache_dir: Path | None = None, profile_fp: str | None = None,
) -> Path:
    base = cache_dir if cache_dir is not None else resolve_aad_cache_dir()
    fp = profile_fp if profile_fp is not None else _azure_profile_fingerprint(_azure_config_dir())
    digest = hashlib.sha256(f"{resource}|{fp}".encode()).hexdigest()[:24]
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
    """Return a still-fresh cached AAD token after verifying owner-private ACLs."""
    if is_aad_cache_disabled():
        return None
    path = _cache_file_path(resource, cache_dir=cache_dir)
    if _is_unsafe_path(path) or not path.is_file():
        return None
    try:
        require_private(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (PermissionError, OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("resource") != resource:
        return None
    token = data.get("access_token")
    valid_until = data.get("valid_until")
    if (
        not isinstance(token, str)
        or not token.strip()
        or not isinstance(valid_until, (int, float))
    ):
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
    profile_fp: str | None = None,
    now: float | None = None,
) -> None:
    """Atomically persist a short-lived AAD token with owner-private Windows DACL / POSIX 0600."""
    if is_aad_cache_disabled() or not token.strip():
        return
    cur = time.time() if now is None else now
    if valid_until <= cur:
        return
    path = _cache_file_path(resource, cache_dir=cache_dir, profile_fp=profile_fp)
    if _is_unsafe_path(path):
        return
    payload: dict[str, Any] = {
        "version": 1,
        "resource": resource,
        "access_token": token.strip(),
        "valid_until": float(valid_until),
    }
    try:
        write_private(path, payload, replace=True, create_parent=True)
    except (PermissionError, OSError, StateCommitUncertain):
        return


def invalidate_cached_ado_aad_token(
    resource: str, *, cache_dir: Path | None = None,
) -> None:
    """Delete the cached AAD token for ``resource`` (local cache and ``agent-vault``)."""
    path = _cache_file_path(resource, cache_dir=cache_dir)
    if not _is_unsafe_path(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if cache_dir is None:
        _try_vault_invalidate_ado_token(resource)


def invalidate_ado_aad_on_auth_rejection(
    status: int, content_type: str, token: Any,
) -> bool:
    """Invalidate cached AAD bearer tokens on HTTP 401 or sign-in HTML (203/text/html).

    Returns True when the response is an ADO sign-in HTML redirect.
    """
    is_sign_in_html = status == 203 or (200 <= status < 300 and content_type == "text/html")
    if (status == 401 or is_sign_in_html) and getattr(token, "auth_kind", "") == "bearer":
        from .protocol_base import ADO_AAD_RESOURCE

        invalidate_cached_ado_aad_token(ADO_AAD_RESOURCE)
    return is_sign_in_html


def get_or_mint_ado_aad_token(
    resource: str,
    *,
    cache_dir: Path | None = None,
    force_refresh: bool = False,
) -> str | None:
    """Return a cached Azure CLI AAD access token or mint one via ``agent-vault`` / ``az``."""
    az_dir = _azure_config_dir()
    fp_before = _azure_profile_fingerprint(az_dir)
    vault_reachable = False
    if cache_dir is None:
        vault_tok, vault_reachable = _try_vault_acquire_ado_token(
            resource, force_refresh=force_refresh,
        )
        if vault_tok:
            return vault_tok
    if not vault_reachable and not force_refresh:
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
    # Skip caching if Vault is active or the Azure CLI profile changed while minting.
    if not vault_reachable and _azure_profile_fingerprint(az_dir) == fp_before:
        write_cached_ado_aad_token(
            resource, token, valid_until, cache_dir=cache_dir, profile_fp=fp_before, now=now,
        )
    return token


__all__ = [
    "AAD_CACHE_DIR_ENV",
    "AAD_CACHE_DISABLE_ENV",
    "DEFAULT_AAD_CACHE_MAX_TTL_S",
    "DEFAULT_AAD_EXPIRY_MARGIN_S",
    "get_or_mint_ado_aad_token",
    "invalidate_ado_aad_on_auth_rejection",
    "invalidate_cached_ado_aad_token",
    "is_aad_cache_disabled",
    "read_cached_ado_aad_token",
    "resolve_aad_cache_dir",
    "write_cached_ado_aad_token",
]
