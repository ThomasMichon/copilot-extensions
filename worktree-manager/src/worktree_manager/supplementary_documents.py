"""The one guarded loader for every YAML, JSON and TOML document supplementary planning reads.

Parsers and their constructors raise far more than their documented errors on hostile input:
PyYAML raises a plain ``ValueError`` for an impossible timestamp (``2026-99-99``), and deep
nesting exhausts the recursion limit. Every parse site goes through these helpers, which turn
any exception the parser raises into ``Unparsable`` (a ``ValueError``), so one source's bad
document is that source's malformed outcome and never aborts planning for its peers.
"""
from __future__ import annotations

from collections.abc import Callable
import json
import sys

import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class Unparsable(ValueError):
    """A document could not be decoded or parsed; the message names the parser's error type."""


def _guarded(kind: str, parse: Callable[[], object]) -> object:
    try:
        return parse()
    except Exception as error:  # noqa: BLE001 -- any parser or constructor failure is this document's
        raise Unparsable(f"not valid {kind} ({type(error).__name__})") from None


def _text(raw: bytes | str) -> str:
    return raw.decode("utf-8") if isinstance(raw, bytes) else raw


def load_json(raw: bytes | str, *, unique_keys: bool = False) -> object:
    """Parse JSON; with ``unique_keys`` a repeated object key is also unparsable."""
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"duplicate key {key}")
            result[key] = value
        return result

    hook = pairs if unique_keys else None
    return _guarded("JSON", lambda: json.loads(_text(raw), object_pairs_hook=hook))


def load_yaml(raw: bytes | str) -> object:
    return _guarded("YAML", lambda: yaml.safe_load(raw))


def load_toml(raw: bytes | str) -> object:
    return _guarded("TOML", lambda: tomllib.loads(_text(raw)))
