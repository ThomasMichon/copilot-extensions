"""Opt-in account credentials with exact, locally approved recipient bindings.

Account credentials are NOT downscoped credentials. Each operation rereads both
the policy and the selected provider. Capability expiry never attests token expiry.
"""

from __future__ import annotations

import json
import asyncio
import math
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Protocol, TypedDict, cast

from .sources.az_login import AzLoginSource
from .sources.gh_auth import GhAuthSource

ACTION = "get-account-token"
SOURCE_LEASE_ACTION = "get-account-source-lease"
DESCRIBE_ACTION = "describe-account-relay"
SOURCE_LEASE_CONTRACT = "credential-relay.account-source-lease/v1"
SOURCE_LEASE_EXCHANGE = "connection-bound/v1"
REQUEST_FIELDS = frozenset({"source", "account", "recipient", "host", "action"})
MAX_AZ_SOURCES = 64
MAX_GH_SOURCES = 64


class _WindowsLocking(Protocol):
    LK_NBLCK: int
    LK_UNLCK: int

    def locking(self, descriptor: int, mode: int, count: int, /) -> None: ...


class _PosixLocking(Protocol):
    LOCK_EX: int
    LOCK_NB: int
    LOCK_UN: int

    def flock(self, descriptor: int, operation: int, /) -> None: ...


class _Publication(TypedDict):
    port: int
    pid: int
    generation: str


@contextmanager
def publication_guard(policy_path: str | os.PathLike[str]) -> Iterator[None]:
    """One OS-owned cross-process guard; never unlink the lock's identity."""
    filename = Path(policy_path).with_name("account-relay-publication.lock")
    descriptor = os.open(filename, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    locked = False
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt as _msvcrt
                # Describe the OS-selected stdlib ABI on both analysis targets.
                msvcrt = cast(_WindowsLocking, _msvcrt)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl as _fcntl
                fcntl = cast(_PosixLocking, _fcntl)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("account-relay-publication-busy") from None
        locked = True
        yield
    finally:
        try:
            if locked:
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt as _msvcrt
                    msvcrt = cast(_WindowsLocking, _msvcrt)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl as _fcntl
                    fcntl = cast(_PosixLocking, _fcntl)
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate policy field")
        result[key] = value
    return result


def read_reference(path: str, limit: int = 65536) -> bytes:
    reference = Path(path)
    if not reference.is_absolute() or reference.is_symlink():
        raise ValueError("absolute owned reference required")
    with reference.open("rb") as stream:
        value = stream.read(limit + 1)
    if not value or len(value) > limit:
        raise ValueError("invalid reference size")
    return value


def _text(value: object, *, limit: int = 2048) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > limit
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
    ):
        raise ValueError("invalid account relay field")
    return value


def _token_text(value: object) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > 16384
        or any(not 33 <= ord(char) < 127 for char in value)
    ):
        raise ValueError("invalid account relay token")
    return value


def _parse_azure_expiry(raw: str, *, now: float) -> int:
    try:
        numeric = float(raw)
    except ValueError:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("invalid azure token expiry") from exc
        if dt.tzinfo is None:
            raise ValueError("azure token expiry requires explicit timezone")
        numeric = dt.timestamp()
    if not math.isfinite(numeric) or not 0 < numeric < 1e12:
        raise ValueError("nonfinite or out-of-range azure token expiry")
    floored = math.floor(numeric)
    if floored <= now:
        raise ValueError("azure token already expired")
    return floored


AzureAccountVerifier = Callable[[str, dict[str, Any]], Awaitable[bool] | bool]


class AccountRelay:
    """Source custodian; a path or source label alone is never authorization."""

    def __init__(
        self, policy_path: str, *, azure_account_verifier: AzureAccountVerifier | None = None,
    ) -> None:
        self.policy_path = str(Path(policy_path))
        if not Path(self.policy_path).is_absolute():
            raise ValueError("absolute policy reference required")
        self._azure_account_verifier = azure_account_verifier
        self._az_sources: OrderedDict[str, AzLoginSource] = OrderedDict()
        self._gh_sources: OrderedDict[tuple[str, str], GhAuthSource] = OrderedDict()
        self._server: asyncio.Server | None = None
        self._closing_server: asyncio.Server | None = None
        self._publication: _Publication | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._active = False
        self._withdraw_pending = False

    def _az_source_for(self, resource: str) -> AzLoginSource:
        source = self._az_sources.get(resource)
        if source is not None:
            self._az_sources.move_to_end(resource)
            return source
        source = AzLoginSource(allowed_resources=[resource])
        self._az_sources[resource] = source
        while len(self._az_sources) > MAX_AZ_SOURCES:
            self._az_sources.popitem(last=False)
        return source

    def _gh_source_for(self, account: str, host: str) -> GhAuthSource:
        key = (account, host.casefold())
        source = self._gh_sources.get(key)
        if source is not None:
            self._gh_sources.move_to_end(key)
            return source
        source = GhAuthSource(account=account, github_hosts=[host])
        self._gh_sources[key] = source
        while len(self._gh_sources) > MAX_GH_SOURCES:
            self._gh_sources.popitem(last=False)
        return source

    async def prepare(self) -> None:
        """Reserve an account-only listener without admitting or publishing it."""
        if self._server is not None or self._closing_server is not None:
            raise RuntimeError("account relay already running")
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self._publication = {"port": port, "pid": os.getpid(), "generation": secrets.token_hex(16)}

    def activate(self) -> None:
        """Open admission only after the embedding's current ownership grant."""
        if self._server is None or self._active:
            raise RuntimeError("account relay not prepared")
        destination = Path(self.policy_path).with_name("account-relay-port.json")
        stage = destination.with_name(
            f".{destination.name}.{os.getpid()}.{secrets.token_hex(8)}.new",
        )
        try:
            with publication_guard(self.policy_path):
                stage.write_text(json.dumps(self._publication), encoding="utf-8")
                os.replace(stage, destination)
                self._active = True
        finally:
            stage.unlink(missing_ok=True)

    async def start(self) -> None:
        await self.prepare()
        try:
            self.activate()
        except BaseException:
            await self.stop()
            raise

    def close(self) -> None:
        """Withdraw admission/discovery and cancel before waiting on transports."""
        self._active = False
        if self._server is not None:
            self._server.close()
            self._closing_server = self._server
            self._server = None
        for task in tuple(self._tasks):
            task.cancel()
        destination = Path(self.policy_path).with_name("account-relay-port.json")
        try:
            with publication_guard(self.policy_path):
                if self._publication is not None and json.loads(
                    destination.read_text(encoding="utf-8"),
                ) == self._publication:
                    destination.unlink()
        except (FileNotFoundError, ValueError):
            pass
        except (OSError, RuntimeError):
            self._withdraw_pending = True
            return
        self._publication = None
        self._withdraw_pending = False

    async def stop(self) -> None:
        self.close()
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=20)
        if self._closing_server is not None:
            await asyncio.wait_for(self._closing_server.wait_closed(), timeout=20)
            self._closing_server = None
        deadline = time.monotonic() + 2
        while self._withdraw_pending and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            self.close()
        if self._withdraw_pending:
            raise RuntimeError("account-relay-withdrawal-unconfirmed")

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = cast(asyncio.Task[None], asyncio.current_task())
        self._tasks.add(task)
        try:
            if not self._active:
                return
            data = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=20)
            if len(data) > 16384:
                return
            lines = data.decode("utf-8").strip().splitlines()
            connection_bound = lines == [DESCRIBE_ACTION, f"exchange={SOURCE_LEASE_EXCHANGE}"]
            if lines == [DESCRIBE_ACTION] or connection_bound:
                writer.write(
                    (
                        f"contract={SOURCE_LEASE_CONTRACT}\noperation={SOURCE_LEASE_ACTION}\n"
                        + (f"exchange={SOURCE_LEASE_EXCHANGE}\n" if connection_bound else "")
                        + "\n"
                    ).encode(),
                )
                await asyncio.wait_for(writer.drain(), timeout=5)
                if not connection_bound:
                    return
                data = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=20)
                if len(data) > 16384 or not self._active:
                    return
                lines = data.decode("utf-8").strip().splitlines()
            if not lines or lines[0] not in {ACTION, SOURCE_LEASE_ACTION}:
                return
            fields = {}
            for line in lines[1:]:
                key, separator, value = line.partition("=")
                if not separator or key in fields:
                    return
                fields[key] = value
            capability = fields.pop("auth", "")
            operation = (
                self.resolve(fields, capability, source_lease=True)
                if lines[0] == SOURCE_LEASE_ACTION else self.resolve(fields, capability)
            )
            raw = await asyncio.wait_for(operation, timeout=20)
            if raw:
                writer.write(raw.encode("utf-8"))
                await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, UnicodeError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except (OSError, asyncio.TimeoutError):
                pass

    async def resolve(
        self, fields: dict[str, str], capability: str, *, source_lease: bool = False,
    ) -> str | None:
        if set(fields) != REQUEST_FIELDS or not capability:
            return None
        try:
            for value in fields.values():
                _text(value)
            policy_bytes = read_reference(self.policy_path)
            document = json.loads(
                policy_bytes, object_pairs_hook=_pairs,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
            )
            if (
                not isinstance(document, dict)
                or set(document) != {"schema", "version", "providers", "grants"}
                or document["schema"] != "credential-relay.account-policy"
                or type(document["version"]) is not int or document["version"] != 1
                or not isinstance(document["providers"], dict)
                or not isinstance(document["grants"], list)
                or len(document["providers"]) > 64 or len(document["grants"]) > 128
            ):
                return None
            providers = document["providers"]
            for name, provider in providers.items():
                _text(name)
                if not isinstance(provider, dict):
                    return None
                kind = provider.get("kind")
                if kind == "gh-auth":
                    if set(provider) != {"kind", "account", "host"}:
                        return None
                    _text(provider["account"])
                    _text(provider["host"])
                elif kind == "az-login":
                    required_az = {"kind", "account", "host", "resource", "tenant"}
                    if set(provider) - {"require_account_verification"} != required_az:
                        return None
                    for field_name in ("account", "host", "resource", "tenant"):
                        _text(provider[field_name])
                    if provider["resource"] == "*" or provider["tenant"] == "*":
                        return None
                    if (
                        "require_account_verification" in provider
                        and type(provider["require_account_verification"]) is not bool
                    ):
                        return None
                else:
                    return None
            selected = []
            identities = set()
            now = time.time()
            started = time.monotonic()
            for grant in document["grants"]:
                if (
                    not isinstance(grant, dict)
                    or set(grant) - {"source_lease_seconds"} != (
                        REQUEST_FIELDS | {"provider", "capability_file", "expires_at"}
                    )
                    or type(grant["expires_at"]) not in (int, float)
                    or not 0 < grant["expires_at"] < 1e12
                ):
                    return None
                if "source_lease_seconds" in grant and (
                    type(grant["source_lease_seconds"]) is not int
                    or not 1 <= grant["source_lease_seconds"] <= 3600
                ):
                    return None
                for key in REQUEST_FIELDS | {"provider"}:
                    _text(grant[key])
                if (
                    not isinstance(grant["capability_file"], str)
                    or not Path(grant["capability_file"]).is_absolute()
                    or any(ord(char) < 32 for char in grant["capability_file"])
                ):
                    return None
                identity = tuple(grant[key] for key in sorted(REQUEST_FIELDS))
                if identity in identities:
                    return None
                identities.add(identity)
                provider = providers.get(grant["provider"])
                if provider is None:
                    return None
                expected_action = (
                    "get-github-token" if provider["kind"] == "gh-auth" else "get-azure-token"
                )
                if (
                    provider["account"] != grant["account"]
                    or provider["host"] != grant["host"]
                    or grant["action"] != expected_action
                ):
                    return None
                if all(grant[key] == fields[key] for key in REQUEST_FIELDS):
                    selected.append(grant)
            if len(selected) != 1 or selected[0]["expires_at"] <= now:
                return None
            grant = selected[0]
            if source_lease and "source_lease_seconds" not in grant:
                return None
            expected = read_reference(grant["capability_file"], 4096).decode("ascii").strip()
            if len(expected) < 32 or not secrets.compare_digest(expected, capability):
                return None
            provider_cfg = providers[grant["provider"]]
            is_azure = provider_cfg["kind"] == "az-login"
            if is_azure:
                az_source = self._az_source_for(provider_cfg["resource"])
                az_raw = await az_source.resolve(
                    "get-azure-token",
                    {"resource": provider_cfg["resource"], "tenant": provider_cfg["tenant"]},
                    timeout=15,
                )
                if not az_raw:
                    return None
                az_parsed: dict[str, str] = {}
                for line in az_raw.strip().splitlines():
                    key, separator, value = line.partition("=")
                    if not separator or key in az_parsed:
                        return None
                    az_parsed[key] = value
                if (
                    set(az_parsed) != {"protocol", "host", "token", "tenant", "expires_on"}
                    or az_parsed["protocol"] != "https"
                    or not _text(az_parsed["host"])
                ):
                    return None
                token_value = _token_text(az_parsed["token"])
                if az_parsed["tenant"].casefold() != provider_cfg["tenant"].casefold():
                    return None
                expires_on = _parse_azure_expiry(az_parsed["expires_on"], now=time.time())
                require_verify = provider_cfg.get("require_account_verification", True)
                if self._azure_account_verifier is not None or require_verify:
                    if self._azure_account_verifier is None:
                        return None
                    verified = self._azure_account_verifier(token_value, dict(provider_cfg))
                    if asyncio.iscoroutine(verified) or isinstance(verified, Awaitable):
                        verified = await verified
                    if verified is not True:
                        return None
                if expires_on <= time.time():
                    return None
                raw: str | None = (
                    f"protocol=https\nhost={fields['host']}\nusername={fields['account']}\n"
                    f"token={token_value}\nexpires_on={expires_on}\n"
                    f"resource={provider_cfg['resource']}\ntenant={provider_cfg['tenant']}\n\n"
                )
            else:
                gh_source = self._gh_source_for(fields["account"], fields["host"])
                raw = await gh_source.resolve(
                    fields["action"], {"host": fields["host"]}, timeout=15,
                )
            # Revocation or expiry while the provider ran must fence delivery.
            if read_reference(self.policy_path) != policy_bytes or time.time() >= grant["expires_at"]:
                return None
            actual = read_reference(grant["capability_file"], 4096).decode("ascii").strip()
            if not secrets.compare_digest(actual, expected):
                return None
            if source_lease:
                if not raw:
                    return None
                # Count acquisition time against the source authorization, not
                # against the unknown validity of the returned account token.
                deadline = min(now + grant["source_lease_seconds"], grant["expires_at"])
                if (
                    not now <= time.time() < deadline
                    or time.monotonic() - started >= deadline - now
                ):
                    return None
                response = {}
                for line in raw.strip().splitlines():
                    key, separator, value = line.partition("=")
                    if not separator or key in response:
                        return None
                    response[key] = value
                expected_keys = (
                    {"protocol", "host", "username", "token", "expires_on", "resource", "tenant"}
                    if is_azure else {"protocol", "host", "username", "token"}
                )
                if (
                    set(response) != expected_keys
                    or response["protocol"] != "https"
                    or response["host"] != fields["host"]
                    or response["username"] != fields["account"]
                ):
                    return None
                _token_text(response["token"])
                if is_azure:
                    _parse_azure_expiry(response["expires_on"], now=time.time())
                return (
                    raw.rstrip("\n") + "\n"
                    f"lease_contract={SOURCE_LEASE_CONTRACT}\n"
                    f"lease_id={secrets.token_hex(16)}\n"
                    f"lease_issued_at={now:.9f}\n"
                    f"lease_expires_at={deadline:.9f}\n\n"
                )
            return raw
        except (OSError, ValueError, TypeError, KeyError, UnicodeError):
            return None
