"""Lightweight stdlib YAML mapping reader for client config/auth startup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_SIMPLE_YAML_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)$")
_SIMPLE_YAML_INT = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_SIMPLE_YAML_IPV4 = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){3}$")
_SIMPLE_YAML_TOKEN_STR = re.compile(r"^(?!-$)[A-Za-z0-9_-]+$")
_SIMPLE_YAML_PATH_STR = re.compile(r"^[A-Za-z][A-Za-z0-9_/:+-]*(?<!:)$")
_YAML_NUMERIC_LIKE = re.compile(
    r"^[+-]?(?:[0-9][0-9_]*|0[xXoObB][0-9a-fA-F_]+|[0-9][0-9_]*[eE][+-]?[0-9]+|[0-9][0-9_]*(?::[0-9_]+)+)$"
)
_YAML_DATE_LIKE = re.compile(r"^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}")
_YAML_AMBIGUOUS_KEYWORDS = frozenset({
    "y", "n", "yes", "no", "on", "off", "true", "false", "null",
    "nan", ".nan", "inf", "+inf", "-inf", ".inf", "+.inf", "-.inf",
})


def _is_unambiguous_plain_str(val: str) -> bool:
    """Return True when ``val`` is unconditionally a YAML 1.1 plain string."""
    if not (_SIMPLE_YAML_TOKEN_STR.fullmatch(val) or _SIMPLE_YAML_PATH_STR.fullmatch(val)):
        return False
    if val.lower() in _YAML_AMBIGUOUS_KEYWORDS:
        return False
    return not (_YAML_NUMERIC_LIKE.fullmatch(val) or _YAML_DATE_LIKE.match(val))


def read_yaml_mapping_fast(path: Path) -> dict[str, Any]:
    """Read a flat YAML mapping without importing PyYAML when possible.

    Only parses unambiguous scalars (exact ``true``/``false``/``null``, plain
    base-10 integers without leading zeros, IPv4 addresses, quoted strings, and
    non-keyword identifier/token strings). Any YAML 1.1 keyword, hex/octal/float
    literal, nested structure, anchor, inline collection, or trailing comment
    falls back to ``yaml.safe_load`` for full client/server parity.
    """
    text = path.read_text(encoding="utf-8")
    result: dict[str, Any] = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line[0] in (" ", "\t", "-") or stripped in ("---", "..."):
            import yaml

            parsed = yaml.safe_load(text)
            return parsed if isinstance(parsed, dict) else {}
        match = _SIMPLE_YAML_LINE.match(raw_line)
        if match is None:
            import yaml

            parsed = yaml.safe_load(text)
            return parsed if isinstance(parsed, dict) else {}
        key, raw_val = match.group(1), match.group(2).strip()
        if not raw_val or raw_val in ("null", "~", "Null", "NULL"):
            result[key] = None
        elif raw_val in ("true", "True", "TRUE"):
            result[key] = True
        elif raw_val in ("false", "False", "FALSE"):
            result[key] = False
        elif (
            len(raw_val) >= 2
            and raw_val[0] == "'"
            and raw_val[-1] == "'"
            and "'" not in raw_val[1:-1]
        ):
            result[key] = raw_val[1:-1]
        elif (
            len(raw_val) >= 2
            and raw_val[0] == '"'
            and raw_val[-1] == '"'
            and "\\" not in raw_val[1:-1]
            and '"' not in raw_val[1:-1]
        ):
            result[key] = raw_val[1:-1]
        elif _SIMPLE_YAML_INT.fullmatch(raw_val):
            result[key] = int(raw_val)
        elif _SIMPLE_YAML_IPV4.fullmatch(raw_val):
            result[key] = raw_val
        elif _is_unambiguous_plain_str(raw_val):
            result[key] = raw_val
        else:
            import yaml

            parsed = yaml.safe_load(text)
            return parsed if isinstance(parsed, dict) else {}
    return result
