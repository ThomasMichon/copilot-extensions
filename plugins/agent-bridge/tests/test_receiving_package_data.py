"""Every declared receiving asset must ship in the built wheel."""

from __future__ import annotations

import json
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
PREFIX = "src/agent_bridge/"


def _matches(pattern: str, path: str) -> bool:
    # Setuptools package-data "*" never crosses a directory separator.
    parts, names = pattern.split("/"), path.split("/")
    return len(parts) == len(names) and all(fnmatchcase(n, p) for p, n in zip(parts, names))


def _declared() -> list[str]:
    members = []
    for name in ("packaged-assets.json", "launch-wrapper-assets.json"):
        declaration = json.loads((PLUGIN / name).read_text(encoding="utf-8"))
        groups = declaration.get("groups") or [declaration]
        for group in groups:
            payload = group["payloadDir"]
            if payload.startswith(PREFIX + "receiving_assets"):
                members += [payload[len(PREFIX):] + "/" + member for member in group["files"]]
    return members


def test_package_data_covers_every_declared_receiving_asset() -> None:
    patterns = tomllib.loads((PLUGIN / "pyproject.toml").read_text(encoding="utf-8"))[
        "tool"]["setuptools"]["package-data"]["agent_bridge"]
    declared = _declared()
    assert any(path.endswith("/native-connector.json") for path in declared)
    missing = [path for path in declared if not any(_matches(p, path) for p in patterns)]
    assert missing == []
