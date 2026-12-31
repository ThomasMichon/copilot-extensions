"""Native owner policy for credentials used by OCI registry clients."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import config

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_AUTHORITY = re.compile(rf"({_LABEL}(?:\.{_LABEL})+)(?::([1-9][0-9]{{0,4}}))?")
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_REPOSITORY = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT})*")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_POLICY_LIMIT = 65536


class RegistryError(ValueError):
    """A fixed diagnostic safe for a credential helper client."""


@dataclass(frozen=True)
class Repository:
    authority: str
    path: str

    @property
    def name(self) -> str:
        return f"{self.authority}/{self.path}"


@dataclass(frozen=True)
class Binding:
    repository: Repository
    entry: str
    copy_tag: str | None


def repository(value: str) -> Repository:
    authority, _, path = value.removeprefix("https://").partition("/")
    match = _AUTHORITY.fullmatch(authority)
    if (
        len(value) > 1024
        or match is None
        or len(match[1]) > 253
        or (match[2] is not None and int(match[2]) > 65535)
        or not 1 <= len(path) <= 255
        or _REPOSITORY.fullmatch(path) is None
    ):
        raise RegistryError("Expected a fully qualified OCI repository without a tag or digest")
    return Repository(authority, path)


def tagged_reference(value: str) -> tuple[Repository, str]:
    name, separator, tag = value.rpartition(":")
    if not separator or _TAG.fullmatch(tag) is None or value.startswith("https://"):
        raise RegistryError("Expected an explicitly tagged OCI destination")
    return repository(name), tag


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise RegistryError("Registry binding policy contains duplicate keys")
    return fields


def _policy_file() -> Path:
    config.load_global_config(strict=True)
    return config._global_config_dir() / "registry-bindings.json"


def load_bindings() -> dict[Repository, Binding]:
    try:
        with _policy_file().open("rb") as stream:
            data = stream.read(_POLICY_LIMIT + 1)
        if len(data) > _POLICY_LIMIT:
            raise RegistryError("Registry binding policy exceeds its size limit")
        raw: object = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RuntimeError, RecursionError):
        raise RegistryError("Native registry binding policy is unavailable or invalid") from None
    if (
        not isinstance(raw, dict)
        or set(raw) != {"version", "bindings"}
        or type(raw.get("version")) is not int
        or raw["version"] != 1
        or not isinstance(raw["bindings"], list)
    ):
        raise RegistryError("Registry binding policy must use version 1 and a bindings list")

    bindings: dict[Repository, Binding] = {}
    seen: set[Repository] = set()
    for item in raw["bindings"]:
        if (
            not isinstance(item, dict)
            or set(item) - {"copy_tag"} != {"url", "entry", "allow_injection"}
            or type(item["allow_injection"]) is not bool
        ):
            raise RegistryError("Invalid registry binding fields")
        url, entry, tag = item["url"], item["entry"], item.get("copy_tag")
        if (
            not isinstance(url, str)
            or not url.startswith("https://")
            or not isinstance(entry, str)
            or len(entry.split("/")) < 2
            or any(not part or part != part.strip() for part in entry.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in entry)
            or ("copy_tag" in item and (not isinstance(tag, str) or _TAG.fullmatch(tag) is None))
        ):
            raise RegistryError("Invalid HTTPS repository, Vault entry path or copy tag")
        target = repository(url)
        if target in seen:
            raise RegistryError("Duplicate registry repository binding")
        seen.add(target)
        if item["allow_injection"]:
            bindings[target] = Binding(target, entry, tag)
    return bindings


def select_binding(target: Repository) -> Binding:
    binding = load_bindings().get(target)
    if binding is None:
        raise RegistryError("No active binding for the requested registry repository")
    return binding
