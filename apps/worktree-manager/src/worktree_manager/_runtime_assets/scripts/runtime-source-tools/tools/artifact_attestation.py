"""Authenticate immutable artifact subjects without importing publication tools."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from artifact_source_build import PromotionArtifactError

INDEX_NAME = "python-artifacts.json"
INDEX_SCHEMA = "copilot-extensions.promotion-python-artifacts"
INDEX_LIMIT = 1 << 20
_ATTESTATION_TIMEOUT = 120
_TRUST_FETCH_TIMEOUT = 20
_TRUST_FETCH_BACKOFF = (1.0, 2.0)
_TRUST_REFRESH_LOCK = threading.Lock()
_WINDOWS_ATTESTATION_LOCK = threading.Lock()
_TRUST_CACHE_ENV = ("GH_CONFIG_DIR", "XDG_CACHE_HOME", "HOME", "LOCALAPPDATA", "APPDATA", "USERPROFILE")
_TrustRefresh = tuple[object, tuple[str | None, ...]]
_last_trust_refresh: _TrustRefresh | None = None
_TRUST_MIRROR = r"https://(?:tuf-repo\.github\.com|tuf-repo-cdn\.sigstore\.dev)/[^ \",]+"
_TRANSIENT_TRUST_FETCH = re.compile(
    r"^Failed to verify the TUF repository: "
    r"(?:failed to create TUF client|failed to retrieve trusted root trusted_root\.json via TUF): "
    rf".*(?:failed to download {_TRUST_MIRROR}, http status code: (?P<status>5[0-9]{{2}})|"
    rf'Get "{_TRUST_MIRROR}": .*'
    r"(?P<network>context deadline exceeded(?: \(Client\.Timeout exceeded while awaiting headers\))?|"
    r"i/o timeout|TLS handshake timeout|connection reset by peer|connection refused|"
    r"temporary failure in name resolution|unexpected EOF|EOF))$"
)
_VERIFIER_INIT_ERRORS = {
    "Error: failed to choose verifier based on provided bundle issuer: "
    "public good verifier is not available (initialization may have failed)",
    "error creating Sigstore verifier: no valid Sigstore verifiers could be initialized",
}


def _run_win_serialized(
    lock: threading.Lock, cmd: list[str], *, binary: bool, env: dict[str, str],
    timeout: float, flags: int,
) -> subprocess.CompletedProcess[Any]:
    started = time.monotonic()
    if not lock.acquire(timeout=max(0.0, timeout)):
        raise subprocess.TimeoutExpired(cmd, timeout)
    try:
        rem = timeout - (time.monotonic() - started)
        if rem <= 0:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.run(cmd, capture_output=True, text=not binary, env=env, timeout=rem, creationflags=flags)
    finally:
        lock.release()


def _seed_win_tuf_cache(env: dict[str, str], dst_xdg: Path) -> None:
    xdg = next((v for k, v in env.items() if k.upper() == "XDG_CACHE_HOME" and v), "")
    loc = next((v for k, v in env.items() if k.upper() == "LOCALAPPDATA" and v), "")
    src = Path(xdg, "gh", ".sigstore") if xdg else (Path(loc, "GitHub CLI", ".sigstore") if loc else None)
    if src is None:
        return
    nf, nb, stack = 0, 0, [(src, dst_xdg / "gh" / ".sigstore", 0)]
    while stack and nf < 64 and nb < 2 << 20:
        sd, dd, dp = stack.pop()
        try:
            s0 = sd.lstat()
            if dp > 4 or stat.S_ISLNK(s0.st_mode) or getattr(s0, "st_file_attributes", 0) & 0x400 or not stat.S_ISDIR(s0.st_mode):
                continue
            ents = list(os.scandir(sd))
        except OSError:
            continue
        for e in ents:
            if nf >= 64 or nb >= 2 << 20 or e.name.startswith("tuf_tmp"):
                continue
            sp = Path(e.path)
            try:
                st = sp.lstat()
                if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    stack.append((sp, dd / e.name, dp + 1))
                elif stat.S_ISREG(st.st_mode) and 0 <= st.st_size <= 512 << 10 and nb + st.st_size <= 2 << 20:
                    dd.mkdir(parents=True, exist_ok=True); shutil.copyfile(sp, dd / e.name); nf += 1; nb += st.st_size
            except OSError:
                continue


def _run_win_attestation(
    lock: threading.Lock, cmd: list[str], argv: list[str], *, binary: bool,
    env: dict[str, str], timeout: float, flags: int,
) -> subprocess.CompletedProcess[Any]:
    if argv[:2] != ["attestation", "verify"]:
        return _run_win_serialized(lock, cmd, binary=binary, env=env, timeout=timeout, flags=flags)
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="gh-tuf-", ignore_cleanup_errors=True) as tmp:
        _seed_win_tuf_cache(env, Path(tmp))
        rem = timeout - (time.monotonic() - t0)
        if rem <= 0:
            raise subprocess.TimeoutExpired(cmd, timeout)
        ce = {k: v for k, v in env.items() if k.upper() != "XDG_CACHE_HOME"}
        ce["XDG_CACHE_HOME"] = tmp
        return subprocess.run(cmd, capture_output=True, text=not binary, env=ce, timeout=rem, creationflags=flags)


def _gh(
    argv: list[str], *, verification: bool = False, binary: bool = False,
    timeout: float = _ATTESTATION_TIMEOUT,
) -> subprocess.CompletedProcess[Any]:
    env = os.environ.copy()
    env["GH_HOST"] = "github.com"
    if verification and "ARTIFACT_VERIFY_TOKEN" in env:
        env["GH_TOKEN"] = env["ARTIFACT_VERIFY_TOKEN"]
    env.pop("ARTIFACT_VERIFY_TOKEN", None)
    cmd, flags = ["gh", *argv], getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt" and argv[:1] == ["attestation"]:
        return _run_win_attestation(_WINDOWS_ATTESTATION_LOCK, cmd, argv, binary=binary, env=env, timeout=timeout, flags=flags)
    return subprocess.run(cmd, capture_output=True, text=not binary, env=env, timeout=timeout, creationflags=flags)


def _check(result: subprocess.CompletedProcess[Any]) -> Any:
    if result.returncode:
        raise PromotionArtifactError(
            f"gh failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def _refresh_trust_metadata(
    invoke: Callable[..., subprocess.CompletedProcess[str]], deadline: float, previous: _TrustRefresh | None,
) -> bool:
    global _last_trust_refresh

    argv = ["attestation", "trusted-root", "--hostname", "github.com", "--verify-only"]
    cache = None if os.getenv("CODESPACES") == "true" else tuple(os.getenv(key) for key in _TRUST_CACHE_ENV)
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _TRUST_REFRESH_LOCK.acquire(timeout=remaining):
        return False
    last_failure = None
    try:
        current = _last_trust_refresh
        if (
            cache is not None and current is not None and current is not previous
            and current[0] is invoke and current[1] == cache
        ):
            return time.monotonic() < deadline
        for delay in (0.0, *_TRUST_FETCH_BACKOFF):
            if deadline - time.monotonic() <= delay:
                break
            if delay:
                time.sleep(delay)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                result = invoke(argv, verification=True, timeout=min(_TRUST_FETCH_TIMEOUT, remaining))
            except subprocess.TimeoutExpired:
                last_failure = "trust fetch subprocess timed out"
                continue
            if result.returncode == 0:
                if cache is not None:
                    _last_trust_refresh = (invoke, cache)
                return True
            transient = _TRANSIENT_TRUST_FETCH.fullmatch(result.stderr.strip())
            if result.returncode != 1 or transient is None:
                _check(result)
            else:
                status = transient["status"]
                last_failure = f"HTTP {status}" if status else transient["network"]
        if last_failure is not None:
            raise PromotionArtifactError(
                f"Sigstore trust metadata fetch exhausted its transport retry budget; last failure: {last_failure}"
            )
        return False
    finally:
        _TRUST_REFRESH_LOCK.release()


def verify_attestation_subject(
    path: Path, *, repository: str, signer_digest: str, source_digest: str,
    source_ref: str, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    deadline: float | None = None,
) -> None:
    """Authenticate one immutable subject against the pinned hosted producer."""
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not re.fullmatch(r"[0-9a-f]{40}", signer_digest)
        or not re.fullmatch(r"[0-9a-f]{40}", source_digest)
        or not re.fullmatch(r"refs/heads/[A-Za-z0-9_./-]+", source_ref)
    ):
        raise PromotionArtifactError("invalid expected attestation identity")
    if path.is_symlink() or not path.is_file():
        raise PromotionArtifactError(f"{path.name}: unsafe attestation subject")
    argv = [
        "attestation", "verify", str(path), "--repo", repository,
        "--signer-workflow", f"{repository}/.github/workflows/validate-and-promote.yml",
        "--signer-digest", signer_digest, "--source-digest", source_digest,
        "--source-ref", source_ref, "--deny-self-hosted-runners",
    ]
    invoke = runner or _gh
    previous = _last_trust_refresh
    started = time.monotonic()
    expires = started + _ATTESTATION_TIMEOUT if deadline is None else min(deadline, started + _ATTESTATION_TIMEOUT)
    if expires <= started:
        raise PromotionArtifactError("Attestation verification deadline expired before launch")
    result = (
        invoke(argv, verification=True) if deadline is None
        else invoke(argv, verification=True, timeout=expires - started)
    )
    error_lines = result.stderr.strip().splitlines()
    if (
        result.returncode == 1 and error_lines and error_lines[-1] in _VERIFIER_INIT_ERRORS
        and _refresh_trust_metadata(invoke, expires, previous)
    ):
        remaining = expires - time.monotonic()
        if remaining > 0:
            print(
                "gh attestation: Sigstore trust metadata refreshed and verified; "
                "resuming pinned verification within the original deadline",
                file=sys.stderr,
            )
            result = invoke(argv, verification=True, timeout=remaining)
    _check(result)
