"""Unsupported automatic intent must not become foreground bootstrap authority."""

from __future__ import annotations

import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import NoReturn

import pytest
import update_driver

from _manager_engine_fixtures import runtime_installer
from worktree_manager import update_driver_cli


@pytest.mark.parametrize("arguments", [
    ["--automatic-trigger", "manager"],
    ["--automatic-trigger=manager"],
    ["--automatic-trigger", "external", "--controller", "selected"],
    ["--automatic-trigger", "legacy-agent-machines"],
])
@pytest.mark.parametrize("entry", ["hold", "foreground", "queued", "main"])
def test_bootstrap_refuses_new_trigger_before_hold_bypass_or_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    arguments: list[str], entry: str,
) -> None:
    installer = runtime_installer()
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setitem(sys.modules, "runtime_install", installer)
    bootstrap = importlib.import_module("bootstrap_update")
    inputs = importlib.import_module("bootstrap_inputs")
    recovery = importlib.import_module("update_driver.recovery")
    root = tmp_path / "manager"
    root.mkdir()
    (root / "config.toml").write_text("[maintenance]\nautomatic = false\n", encoding="utf-8")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    monkeypatch.setattr(update_driver_cli, "_source_key", lambda: "fixture-source")
    monkeypatch.setattr(
        update_driver_cli, "_current_authority", lambda *a, **k: SimpleNamespace(configured=False),
    )
    args = SimpleNamespace(
        command=["update", *arguments], root=root, payload=tmp_path,
        install_source=None, repair_update=False,
    )

    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("unsupported automatic bootstrap reached retention, queue or recovery")

    monkeypatch.setattr(installer, "_source_digest", forbidden)
    monkeypatch.setattr(installer, "_execution_driver", forbidden)
    monkeypatch.setattr(inputs, "_preparation_assets", lambda payload: False)
    monkeypatch.setattr(inputs, "retain", forbidden)
    monkeypatch.setattr(update_driver, "enqueue", forbidden)
    monkeypatch.setattr(recovery, "recover_for_repair", forbidden)
    if entry == "main":
        from worktree_manager import toolchain_config

        monkeypatch.setattr(installer, "_execution_driver", lambda payload: update_driver)
        monkeypatch.setattr(toolchain_config, "configure_selected", forbidden)
        monkeypatch.setattr(installer, "_install", forbidden)
    with pytest.raises(SystemExit) as failure:
        if entry == "hold":
            installer._automatic_bootstrap_refusal(args)
        elif entry == "foreground":
            installer._foreground_install(args, update_driver)
        elif entry == "queued":
            bootstrap.execute(args, update_driver, source_digest="a" * 64)
        else:
            installer.main(["--root", str(root), "--", *args.command])
    assert failure.value.code == 2
    assert "installed Manager update receiver" in capsys.readouterr().err
