"""Loopback serving-relay probe for CodeSpace GitHub credential preflight.

Validates the actual serving ``agent-bridge`` credential relay over loopback
TCP (``ping`` -> ``capabilities`` -> ``get``) and extracts only presence and
identity-match facts, never retaining or logging credential values.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

log = logging.getLogger("agent-codespaces.auth-preflight")

MAX_RELAY_RESPONSE_BYTES = 65536
USERNAME_CACHE_CAPABILITY = "git-credential-username-cache"


@dataclass(frozen=True)
class ServingRelayProbe:
    """Presence/identity-match result from probing an active serving relay.

    Never stores or logs credential values.
    """

    reachable: bool
    ok: bool = False
    detail: str = ""
    remedy: str = ""
    identity_mismatch: bool = False
    missing_capability: bool = False


def parse_relay_kv(response: str) -> dict[str, str]:
    """Parse git-credential-protocol ``key=value`` lines up to the blank terminator."""
    parsed: dict[str, str] = {}
    for raw_line in response.splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            break
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key.strip()] = value
    return parsed


def username_matches_bound_account(returned_user: str, login: str | None) -> bool:
    """Return True when a credential response's username is compatible with *login*."""
    if not login or not returned_user:
        return True
    if returned_user.casefold() == "x-access-token":
        return True
    return returned_user.casefold() == login.casefold()


def discover_serving_relay_port() -> int | None:
    """Return the published live Bridge credential-relay port for this footprint, if any."""
    try:
        from .relay_ensure import published_live_relay_port

        return published_live_relay_port()
    except Exception:
        log.debug("Failed to discover published live relay port", exc_info=True)
        return None


def serving_relay_remedy(
    base_remedy: str, *, missing_capability: bool = False,
) -> str:
    if missing_capability:
        return (
            "restart agent-bridge so the serving credential relay runs the current "
            "runtime with username-scoped caching, then re-run preflight."
        )
    return (
        f"{base_remedy} If credentials were updated after agent-bridge started, "
        "restart agent-bridge so the serving relay picks up the updated login."
    )


def _has_frame_terminator(buf: bytearray) -> bool:
    return b"\n\n" in buf or b"\r\n\r\n" in buf


async def relay_roundtrip(
    port: int, request_text: str, *, timeout: float,
) -> str:
    """Send one bounded git-credential-protocol request to ``127.0.0.1:<port>``.

    Raises ``OSError`` if the connection closes before the blank-line frame
    terminator or exceeds :data:`MAX_RELAY_RESPONSE_BYTES` without terminating.
    """
    deadline = time.monotonic() + max(0.1, timeout)
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", port),
        timeout=max(0.05, deadline - time.monotonic()),
    )
    try:
        writer.write(request_text.encode("utf-8"))
        await asyncio.wait_for(
            writer.drain(),
            timeout=max(0.05, deadline - time.monotonic()),
        )
        chunks = bytearray()
        while not _has_frame_terminator(chunks) and len(chunks) < MAX_RELAY_RESPONSE_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            chunk = await asyncio.wait_for(
                reader.read(min(4096, MAX_RELAY_RESPONSE_BYTES - len(chunks))),
                timeout=remaining,
            )
            if not chunk:
                break
            chunks.extend(chunk)
        if not _has_frame_terminator(chunks):
            raise OSError(
                "credential relay response reached EOF or size limit without a blank-line terminator",
            )
        return bytes(chunks).decode("utf-8", errors="replace")
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
        except Exception:
            pass


async def probe_serving_relay_github_credential(
    port: int,
    login: str | None,
    *,
    base_remedy: str,
    timeout: float,
) -> ServingRelayProbe:
    """Validate that the active serving relay at ``127.0.0.1:<port>`` can serve
    a non-interactive ``github.com`` credential for *login* without retaining
    any secret value.
    """
    deadline = time.monotonic() + max(0.1, timeout)

    # 1. Confirm the published port is actually an active credential relay.
    try:
        ping_reply = await relay_roundtrip(
            port, "ping\n\n", timeout=min(2.0, max(0.1, deadline - time.monotonic())),
        )
    except (OSError, asyncio.TimeoutError):
        return ServingRelayProbe(reachable=False)
    if ping_reply.strip() != "pong":
        return ServingRelayProbe(reachable=False)

    # 2. Reject invalid account names before constructing wire framing lines.
    if login and (any(ch.isspace() for ch in login) or "\x00" in login):
        return ServingRelayProbe(
            reachable=True,
            ok=False,
            detail=(
                f"bound GitHub account {login!r} contains invalid whitespace "
                "or control characters"
            ),
            remedy=base_remedy,
        )

    # 3. For bound accounts, verify the serving relay advertises username-scoped caching
    # (matching ado-auth-helper-relay's capability check before passing username=).
    if login:
        remaining = deadline - time.monotonic()
        try:
            caps_reply = await relay_roundtrip(
                port, "capabilities\n\n", timeout=min(2.0, max(0.1, remaining)),
            )
        except (OSError, asyncio.TimeoutError):
            caps_reply = ""
        caps_kv = parse_relay_kv(caps_reply)
        caps = {
            item.strip() for item in caps_kv.get("capabilities", "").split(",")
            if item.strip()
        }
        if USERNAME_CACHE_CAPABILITY not in caps:
            return ServingRelayProbe(
                reachable=True,
                ok=False,
                missing_capability=True,
                detail=(
                    f"the active serving credential relay (127.0.0.1:{port}) does not "
                    f"advertise {USERNAME_CACHE_CAPABILITY} required for bound "
                    f"account '{login}'"
                ),
                remedy=serving_relay_remedy(base_remedy, missing_capability=True),
            )

    # 4. Probe the actual serving relay `get` path for github.com.
    request_lines = ["get", "protocol=https", "host=github.com"]
    if login:
        request_lines.append(f"username={login}")
    request_text = "\n".join(request_lines) + "\n\n"
    remaining = deadline - time.monotonic()
    try:
        response = await relay_roundtrip(
            port, request_text, timeout=max(0.1, remaining),
        )
    except asyncio.TimeoutError:
        who = f" for '{login}'" if login else ""
        return ServingRelayProbe(
            reachable=True,
            ok=False,
            detail=(
                f"the active serving credential relay (127.0.0.1:{port}) timed out "
                f"resolving a non-interactive github.com credential{who}"
            ),
            remedy=serving_relay_remedy(base_remedy),
        )
    except OSError:
        who = f" for '{login}'" if login else ""
        return ServingRelayProbe(
            reachable=True,
            ok=False,
            detail=(
                f"the active serving credential relay (127.0.0.1:{port}) closed "
                f"the connection while resolving a github.com credential{who}"
            ),
            remedy=serving_relay_remedy(base_remedy),
        )

    # Extract only presence and identity-match facts; never retain the password.
    kv = parse_relay_kv(response)
    has_quit = kv.get("quit") == "1"
    has_password = bool(kv.get("password"))
    returned_user = kv.get("username", "").strip()
    del kv, response

    if has_password and not has_quit:
        if not username_matches_bound_account(returned_user, login):
            return ServingRelayProbe(
                reachable=True,
                ok=False,
                identity_mismatch=True,
                detail=(
                    f"the active serving credential relay (127.0.0.1:{port}) returned "
                    f"a github.com credential for '{returned_user}' instead of bound "
                    f"account '{login}'"
                ),
                remedy=serving_relay_remedy(base_remedy),
            )
        return ServingRelayProbe(reachable=True, ok=True)

    who = f" for '{login}'" if login else ""
    outcome = "returned quit=1 (no credential)" if has_quit else "returned no usable credential"
    return ServingRelayProbe(
        reachable=True,
        ok=False,
        detail=(
            f"the active serving credential relay (127.0.0.1:{port}) {outcome} "
            f"for non-interactive github.com access{who}"
        ),
        remedy=serving_relay_remedy(base_remedy),
    )
