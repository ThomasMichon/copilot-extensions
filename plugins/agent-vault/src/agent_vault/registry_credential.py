"""Read-only Docker credential-helper protocol for an owner-bound repository."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import socket
import stat
import sys
from types import SimpleNamespace
from typing import BinaryIO

from . import config
from .credential_reads import read_credential
from .registry_bindings import Binding, RegistryError, repository, select_binding

HELPER = "docker-credential-agent-vault"
BROKER_ENV = "_AGENT_VAULT_REGISTRY_BROKER"
BROKER_PREFIX = "agent-vault-registry-"
KEY_LIMIT = 1024
FIELD_LIMIT = 4096
# Printable ASCII fields can double under JSON escaping.
REPLY_LIMIT = 4 * FIELD_LIMIT + 2 * KEY_LIMIT + 128


def credential_json(binding: Binding, key: str, *, cache_only: bool = False) -> bytes:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            config.resolve_context(strict=True)
            fields: list[str] = []
            for field in ("username", "password"):
                result = read_credential(
                    SimpleNamespace(
                        entry=binding.entry, field=field, strict_cache=True, cache_only=cache_only,
                    ),
                    non_persisting=True,
                )
                value = result.value
                if (
                    result.code != 0
                    or not isinstance(value, str)
                    or not 1 <= len(value) <= FIELD_LIMIT
                    or any(not 32 <= ord(char) <= 126 for char in value)
                ):
                    raise RegistryError("Registry credential unavailable")
                fields.append(value)
            user, secret = fields
            if ":" in user or user == "<token>":
                raise RegistryError("Invalid registry username")
        except Exception:
            raise RegistryError(
                "Registry credential unavailable from the selected cache or running Vault"
            ) from None
        finally:
            logging.disable(previous)

    return (json.dumps({"ServerURL": key, "Username": user, "Secret": secret}) + "\n").encode()


def _broker_get(address: str, key: bytes) -> bytes:
    if sys.platform != "linux" or not address.startswith(BROKER_PREFIX):
        raise RegistryError("Invalid scoped registry copy context")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(35.0)
        connection.connect("\0" + address)
        connection.sendall(key)
        connection.shutdown(socket.SHUT_WR)
        with connection.makefile("rb") as stream:
            reply = stream.read(REPLY_LIMIT + 1)
    if not reply or len(reply) > REPLY_LIMIT:
        raise RegistryError("Scoped registry copy did not authorize this credential request")
    return reply


def request(operation: str, stdin: BinaryIO, *, broker: str | None = None) -> bytes:
    if operation in ("store", "erase"):
        raise RegistryError("Vault registry credential helper is read-only")
    if operation == "list":
        return b"{}\n"
    if operation != "get":
        raise RegistryError("Expected get, store, erase or list")

    raw = stdin.read(KEY_LIMIT + 1)
    if len(raw) > KEY_LIMIT:
        raise RegistryError("Registry credential key is too long")
    raw = raw.removesuffix(b"\n").removesuffix(b"\r")
    if broker is not None:
        return _broker_get(broker, raw)
    key = raw.decode("ascii")
    binding = select_binding(repository(key))
    return credential_json(binding, key)


def main() -> int:
    try:
        if len(sys.argv) != 2:
            raise RegistryError("Expected exactly one credential-helper operation")
        operation = sys.argv[1]
        if operation == "get" and not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode):
            raise RegistryError("Registry credentials may only be returned through a process pipe")
        response = request(operation, sys.stdin.buffer, broker=os.environ.get(BROKER_ENV))
        sys.stdout.buffer.write(response)
        sys.stdout.buffer.flush()
    except RegistryError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("Registry credential helper failed; diagnostic values withheld", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
