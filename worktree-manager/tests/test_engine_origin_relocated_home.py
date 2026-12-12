"""A relocated Copilot home (junction or symlink at the home) still selects its origin."""
from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import _installation_context as primitive
from worktree_manager import engine_origin as origin_api

PLUGIN = "agent-worktrees"
DEFINITION = {
    "source": {"source": "github", "repo": "Example/Extensions", "ref": "release/canary"},
}


def _link(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True, capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_junctioned_home_selects_origin_and_accepts_its_ledger(tmp_path: Path) -> None:
    real = tmp_path / "relocated" / "copilot-home"
    real.mkdir(parents=True)
    (real / "settings.json").write_text(json.dumps({
        "extraKnownMarketplaces": {"fixture": copy.deepcopy(DEFINITION)},
    }), encoding="utf-8")
    link = tmp_path / "account" / ".copilot"
    link.parent.mkdir()
    try:
        _link(link, real)
    except (OSError, subprocess.CalledProcessError) as error:
        pytest.skip(f"directory link unavailable: {error}")
    payload_via_link = link / "installed-plugins" / "fixture" / PLUGIN
    # The native CLI recorded the payload through the linked home.
    (real / "config.json").write_text(json.dumps({"installedPlugins": [{
        "name": PLUGIN, "marketplace": "fixture", "version": "1.0.0",
        "cache_path": str(payload_via_link), "enabled": False,
    }]}), encoding="utf-8")
    context: Any = primitive
    identity = context.source_identity(
        context.normalize_source(DEFINITION["source"], real), "fixture",
    )

    selected = origin_api.select_registered_origin(
        primitive, copilot_home=link, plugin_id=PLUGIN,
        source_fingerprint=identity["fingerprint"], payload_hint=payload_via_link,
    )

    assert selected.copilot_home == real.resolve()
    assert selected.payload == real.resolve() / "installed-plugins" / "fixture" / PLUGIN
    assert selected.source == f"{PLUGIN}@fixture"


def test_link_beneath_the_home_is_still_refused(tmp_path: Path) -> None:
    home = tmp_path / "copilot-home"
    home.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "settings.json").write_text(json.dumps({
        "extraKnownMarketplaces": {"fixture": copy.deepcopy(DEFINITION)},
    }), encoding="utf-8")
    try:
        (home / "settings.json").symlink_to(elsewhere / "settings.json")
    except OSError as error:
        pytest.skip(f"file symlink unavailable: {error}")
    with pytest.raises(RuntimeError, match="absolute and ordinary"):
        origin_api.select_registered_origin(
            primitive, copilot_home=home, plugin_id=PLUGIN,
            source_fingerprint="unused", payload_hint=home / "installed-plugins" / "fixture" / PLUGIN,
        )
