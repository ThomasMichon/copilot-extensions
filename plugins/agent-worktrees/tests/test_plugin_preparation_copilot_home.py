"""Verify plugin_preparation honors COPILOT_HOME when home is not explicitly pinned."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    _installation_context,
    plugin_preparation as preparation,
    reconcile,
    update_acquisition,
)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_observe_and_prepare_without_explicit_home_use_copilot_home_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user"
    default_copilot = user_home / ".copilot"
    dev_drive_copilot = tmp_path / "dev-drive" / "copilot"
    repo = tmp_path / "repo"
    repo.mkdir()

    # Seed distinct declarations in the default home vs the COPILOT_HOME override
    # so reading the wrong home would surface default-only@m or miss dev-only@m.
    _write_json(
        default_copilot / "settings.json",
        {
            "extraKnownMarketplaces": {
                "m": {"source": {"source": "github", "repo": "example-org/default-market"}},
            },
            "enabledPlugins": {"default-only@m": True},
        },
    )
    _write_json(
        dev_drive_copilot / "settings.json",
        {
            "extraKnownMarketplaces": {
                "m": {"source": {"source": "github", "repo": "example-org/dev-market"}},
            },
            "enabledPlugins": {"dev-only@m": True},
        },
    )
    default_before = sorted(p.relative_to(default_copilot).as_posix() for p in default_copilot.rglob("*"))

    monkeypatch.setattr(Path, "home", lambda: user_home)
    monkeypatch.setenv("COPILOT_HOME", str(dev_drive_copilot))

    observed = preparation.observe(repo)
    assert [row["source"] for row in observed["entries"]] == ["dev-only@m"]
    assert observed["entries"][0]["state"] == "needed"
    assert observed["payloadsReady"] is False

    acquired_homes: list[Path] = []
    monkeypatch.setattr(reconcile, "resolve_copilot", lambda: "copilot")

    def _fake_acquire_missing(
        name: str,
        marketplace: str,
        copilot: str,
        *,
        cwd: Path,
        revalidate: Callable[[], None],
        copilot_home: Path,
    ) -> str:
        revalidate()
        acquired_homes.append(copilot_home)
        installed = copilot_home / "installed-plugins" / marketplace / name
        _write_json(installed / "plugin.json", {"name": name, "version": "0.1.0"})
        return "OK"

    monkeypatch.setattr(
        update_acquisition, "acquire_missing", _fake_acquire_missing,
    )
    monkeypatch.setattr(
        _installation_context,
        "resolve_payload_source",
        lambda **_kwargs: {
            "sourceFingerprint": observed["entries"][0]["sourceFingerprint"],
        },
    )

    prepared = preparation.prepare(repo, observed["planDigest"])
    assert acquired_homes == [dev_drive_copilot.resolve()]
    assert prepared["payloadsReady"] is True
    assert prepared["entries"][0]["state"] == "ready"
    assert Path(prepared["entries"][0]["payloadRoot"]).is_relative_to(dev_drive_copilot.resolve())
    default_after = sorted(p.relative_to(default_copilot).as_posix() for p in default_copilot.rglob("*"))
    assert default_after == default_before


def test_observe_with_explicit_home_still_rejects_mismatched_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_home = tmp_path / "user"
    (user_home / ".copilot").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "other"))

    with pytest.raises(preparation.PreparationError, match="inventory owner"):
        preparation.observe(repo, home=user_home)
