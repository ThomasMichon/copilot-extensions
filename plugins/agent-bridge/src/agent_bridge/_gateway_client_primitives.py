"""Self-contained Shared Fleet Gateway client primitives for default agent-bridge installs.

Keeps workstation spoke and caller support (``machine-key-v1`` ES256 request
proofs, ``fleet-manager.gateway-conduit`` v2 loopback TCP routing, and Windows
owner-private DACL verification) working inside default ``agent-bridge``
installations without requiring the standalone ``fleet-manager`` application in
``[project].dependencies``.
"""

from __future__ import annotations

import ctypes
import hashlib
import secrets
import socket
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp.abc import ResolveResult
from aiohttp.tracing import Trace
from joserfc import jwt as jose_jwt
from yarl import URL

PROOF_TYPE = "fleet-machine-proof+jwt"
_AUTH_SCHEME_PREFIX = "Fleet-" + "Machine "


def make_machine_proof(
    key: Any,
    *,
    principal: str,
    audience: str,
    kind: str,
    resource: str,
    method: str,
    target_uri: str,
    nonce: str,
    body: bytes,
    now: int | None = None,
) -> str:
    """Sign one exact machine-key-v1 HTTP/WS request proof (ES256 JWS)."""
    encoded = jose_jwt.encode(
        {"alg": "ES256", "typ": PROOF_TYPE, "kid": key.thumbprint()},
        {
            "sub": principal,
            "aud": audience,
            "kind": kind,
            "resource": resource,
            "htm": method,
            "htu": target_uri,
            "nonce": nonce,
            "iat": int(time.time()) if now is None else now,
            "jti": secrets.token_urlsafe(24),
            "sha256": hashlib.sha256(body).hexdigest(),
        },
        key,
    )
    return str(encoded)


def machine_headers(principal: str, proof: str) -> dict[str, str]:
    """Return signed ``Authorization`` and ``Fleet-Machine-Proof`` headers."""
    return {"Authorization": _AUTH_SCHEME_PREFIX + principal, "Fleet-Machine-Proof": proof}


@dataclass(frozen=True)
class LoopbackRoute:
    """Validated host-local loopback target for an authenticated Gateway origin."""

    host: str
    port: int

    def __post_init__(self) -> None:
        if (
            self.host not in ("127.0.0.1", "::1")
            or type(self.port) is not int
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("invalid-gateway-connect-route")


class GatewayTCPConnector(aiohttp.TCPConnector):
    """Route only the exact Gateway (host, port) to a loopback tunnel while preserving TLS SNI."""

    def __init__(self, gateway: str, route: LoopbackRoute, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        uri = URL(gateway)
        self._gateway_address = (uri.raw_host, uri.port)
        self._gateway_route = route

    async def _resolve_host(
        self,
        host: str,
        port: int,
        traces: Sequence[Trace] | None = None,
    ) -> list[ResolveResult]:
        if (host, port) != self._gateway_address:
            raise OSError("gateway-connect-route-target-denied")
        route = self._gateway_route
        return [
            {
                "hostname": host,
                "host": route.host,
                "port": route.port,
                "family": socket.AF_INET6 if route.host == "::1" else socket.AF_INET,
                "proto": socket.IPPROTO_TCP,
                "flags": socket.AI_NUMERICHOST,
            }
        ]


def windows_private(
    path: Path,
    *,
    privileged_owner: bool = False,
    descriptor: int | None = None,
) -> None:
    """Fail-closed Windows owner and DACL verification matching fleet_manager.private_state."""
    if sys.platform != "win32":
        return
    import msvcrt
    from ctypes import wintypes as w

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = [w.LPVOID], w.LPVOID
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = [
        w.HANDLE,
        ctypes.c_int,
        w.LPVOID,
        w.DWORD,
        ctypes.POINTER(w.DWORD),
    ]
    security.GetTokenInformation.restype = w.BOOL
    security.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    security.ConvertSidToStringSidW.restype = w.BOOL

    def sid_text(sid: Any) -> str:
        text = w.LPWSTR()
        if not security.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(text.value or "")
        finally:
            kernel.LocalFree(ctypes.cast(text, w.LPVOID))

    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = w.DWORD()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        data = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, data, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        user = sid_text(ctypes.cast(data, ctypes.POINTER(w.LPVOID))[0])
    finally:
        kernel.CloseHandle(token)

    security.GetNamedSecurityInfoW.argtypes = [
        w.LPWSTR,
        ctypes.c_int,
        w.DWORD,
        ctypes.POINTER(w.LPVOID),
        w.LPVOID,
        ctypes.POINTER(w.LPVOID),
        w.LPVOID,
        ctypes.POINTER(w.LPVOID),
    ]
    security.GetNamedSecurityInfoW.restype = w.DWORD
    security.GetAce.argtypes = [w.LPVOID, w.DWORD, ctypes.POINTER(w.LPVOID)]
    security.GetAce.restype = w.BOOL
    owner, acl = w.LPVOID(), w.LPVOID()
    security_descriptor = w.LPVOID()
    if descriptor is None:
        error = security.GetNamedSecurityInfoW(
            str(path),
            1,
            5,
            ctypes.byref(owner),
            None,
            ctypes.byref(acl),
            None,
            ctypes.byref(security_descriptor),
        )
    else:
        security.GetSecurityInfo.argtypes = [
            w.HANDLE,
            ctypes.c_int,
            w.DWORD,
            ctypes.POINTER(w.LPVOID),
            w.LPVOID,
            ctypes.POINTER(w.LPVOID),
            w.LPVOID,
            ctypes.POINTER(w.LPVOID),
        ]
        security.GetSecurityInfo.restype = w.DWORD
        error = security.GetSecurityInfo(
            msvcrt.get_osfhandle(descriptor),
            1,
            5,
            ctypes.byref(owner),
            None,
            ctypes.byref(acl),
            None,
            ctypes.byref(security_descriptor),
        )
    if error:
        raise ctypes.WinError(error)
    try:
        owners = {user, "S-1-5-18", "S-1-5-32-544"} if privileged_owner else {user}
        if not owner.value or sid_text(owner) not in owners or not acl.value:
            raise ValueError("state path is not private to its owner")
        allowed = {user, "S-1-3-4", "S-1-5-18", "S-1-5-32-544"}
        count = ctypes.c_ushort.from_address(acl.value + 4).value
        for index in range(count):
            ace = w.LPVOID()
            if not security.GetAce(acl, index, ctypes.byref(ace)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not ace.value:
                raise ValueError("state root has an invalid ACL entry")
            kind = ctypes.c_ubyte.from_address(ace.value).value
            if kind == 1:
                continue
            if kind != 0 or sid_text(ace.value + 8) not in allowed:
                raise ValueError("state root has an unsupported or shared access grant")
    finally:
        kernel.LocalFree(security_descriptor)
