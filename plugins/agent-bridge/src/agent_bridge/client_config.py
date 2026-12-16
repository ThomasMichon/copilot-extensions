"""Lightweight stdlib YAML mapping reader for client config/auth startup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_SIMPLE_YAML_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)$")
_SIMPLE_YAML_UNQUOTED = re.compile(r"^[A-Za-z0-9_.:/+-]+$")


def read_yaml_mapping_fast(path: Path) -> dict[str, Any]:
    """Read a flat YAML mapping without importing PyYAML when possible.

    Falls back to ``yaml.safe_load`` for nested structures, anchors, inline
    collections, multiline scalars, or comments after values.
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
        elif len(raw_val) >= 2 and raw_val[0] == "'" and raw_val[-1] == "'" and "'" not in raw_val[1:-1]:
            result[key] = raw_val[1:-1]
        elif (
            len(raw_val) >= 2
            and raw_val[0] == '"'
            and raw_val[-1] == '"'
            and "\\" not in raw_val[1:-1]
            and '"' not in raw_val[1:-1]
        ):
            result[key] = raw_val[1:-1]
        elif _SIMPLE_YAML_UNQUOTED.fullmatch(raw_val):
            result[key] = int(raw_val) if re.fullmatch(r"-?[0-9]+", raw_val) else raw_val
        else:
            import yaml

            parsed = yaml.safe_load(text)
            return parsed if isinstance(parsed, dict) else {}
    return result
