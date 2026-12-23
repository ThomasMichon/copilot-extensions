from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from typing import Any

import pytest

from worktree_manager import footprint_convergence as convergence
from worktree_manager import promoted_footprint
from worktree_manager.footprint_migration_processes import ProcessInfo


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _marketplace(market: Path) -> None:
    _write(market / ".github/plugin/marketplace.json", json.dumps({
        "name": "copilot-extensions", "plugins": [{"name": "example", "source": "plugins/example"}],
    }))
    _write(market / "plugins/example/plugin.json", '{"name":"example"}')


def _file_inventory(root: Path) -> dict[Path, bytes | None]:
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}


def test_plan_distinguishes_launcher_marketplace_and_runtime_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    copilot = tmp_path / ".copilot"
    checkout = tmp_path / "checkout"
    footprint = suite / "local-promoted-footprint"
    market = footprint / "marketplace"
    _marketplace(market)
    (footprint / "apps/worktree-manager").mkdir(parents=True)
    (footprint / "wheels").mkdir()
    _write(footprint / "promoted-footprint.json", json.dumps({
        "schema": "copilot-extensions.promoted-footprint", "version": 1, "kind": "local-promotion",
        "source_commit": "a" * 40, "source_tree": "b" * 40,
        "apps": ["worktree-manager"], "wheels_dir": "wheels", "marketplace_dir": "marketplace",
    }))
    _write(suite / "promoted-footprint-override.json", json.dumps({
        "schema": "copilot-extensions.promoted-footprint-override",
        "version": 1, "path": str(footprint),
    }))
    _write(copilot / "settings.json", json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "git", "url": "https://example.com/private"}},
        },
    }))
    _write(checkout / ".github/copilot/settings.local.json", json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "directory", "path": str(market)}},
        },
    }))
    _write(suite / "install-footprint", "new\n")
    cache = copilot / "installed-plugins/copilot-extensions"
    door = _write(tmp_path / ".local/bin/agent-bridge", f'exec "{cache}/agent-bridge/bin/run" "$@"')
    win_door = _write(tmp_path / ".local/bin/agent-bridge.cmd", (
        r'@"%USERPROFILE%\.copilot\installed-plugins\copilot-extensions\agent-bridge\bin\run.cmd"'
    ))
    app = suite / "apps/agent-dispatch"
    global_bin = tmp_path / ".local/bin"
    canonical = Path(__file__).resolve().parents[2] / "libs/installer-engine/runtime_application_binstubs.py"
    renderer = runpy.run_path(str(canonical))["global_binstubs"]
    for name, script in renderer("agent-dispatch", "AGENT_DISPATCH_HOME", ".agent-dispatch", root=app).items():
        _write(global_bin / name, script)
    clean_door = global_bin / "agent-dispatch"
    _write(app / "current-version", "2.0\n")
    _write(app / "last-known-good", "1.0\n")
    for version in ("1.0", "2.0"):
        (app / "versions" / version).mkdir(parents=True)
    _write(app / "versions/2.0/application.json", json.dumps({
        "name": "agent-dispatch", "commands": ["agent-dispatch"],
        "root_environment": "AGENT_DISPATCH_HOME", "default_directory": ".agent-dispatch",
    }))
    _write(app / "versions/2.0/runtime_application_binstubs.py", "raise AssertionError('not trusted')")
    legacy = suite / "agent-mcp"
    legacy.mkdir()
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: str(door) if name == "agent-bridge" else None)

    before = _file_inventory(tmp_path)
    document = convergence.plan(
        tmp_path, copilot, checkout, enumerate_processes=lambda: [
            ProcessInfo(-1, None, None, f'"{cache}/agent-bridge/run" private-argument', 500),
            ProcessInfo(-2, None, None, None),
            ProcessInfo(-3, None, str(app / "versions/1.0/bin/agent-dispatch"), "private-argument", 501),
        ],
    )
    assert before == _file_inventory(tmp_path)
    assert document["selector"]["value"] == "new"
    assert document["promoted_source"]["commit"] == "a" * 40
    assert document["user_marketplace"]["state"] == "remote-registration"
    assert document["checkout_marketplace"]["state"] == "matches-promoted"
    bridges, dispatch = document["applications"]
    references = {
        row["path"] for row in bridges["global_frontdoors"] if row["state"] == "legacy-cache-reference"
    }
    assert references == {str(door), str(win_door)}
    assert bridges["path_lookup"] == str(door)
    assert any(row["state"] == "matches-application-frontdoor" and row["path"] == str(clean_door)
               for row in dispatch["global_frontdoors"])
    assert dispatch["current"]["value"] == "2.0"
    assert dispatch["rollback"]["value"] == "1.0"
    assert dispatch["slots"] == [str(app / "versions/1.0"), str(app / "versions/2.0")]
    assert document["legacy_suite_directories"] == [str(legacy)]
    live = document["process_observations"]
    assert live["legacy_references"] == [{"pid": -1, "started": 500, "root": str(cache)}]
    assert live["application_slot_references"] == [
        {"pid": -3, "started": 501, "slot": str(app / "versions/1.0")},
    ]
    assert live["processes_missing_identity"] == 2
    assert not live["proves_unused"]
    assert "private-argument" not in json.dumps(document)
    assert "example.com" not in json.dumps(document)


@pytest.mark.parametrize("mirror", [False, True])
def test_source_provenance_preview_never_calls_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mirror: bool,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    copilot = tmp_path / ".copilot"
    market = suite / "main-marketplace" if mirror else tmp_path / "promoted-checkout"
    _marketplace(market)
    _write(market / ".github/release-pipeline-state.json", json.dumps({
        "last_promotion": {"dev_head": "a" * 40},
    }))
    _write(suite / "install-footprint", "new\n")
    _write(copilot / "settings.json", json.dumps({
        "extraKnownMarketplaces": {
            "copilot-extensions": {"source": {"source": "directory", "path": str(market)}},
        },
    }))
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(promoted_footprint.OVERRIDE_DISABLE_ENV, raising=False)
    if mirror:
        _write(suite / "main-marketplace-state.json", json.dumps({
            "schema": "copilot-extensions.main-marketplace", "version": 1,
            "commit": "b" * 40, "tree": "c" * 40, "dev_head": "a" * 40, "path": str(market),
        }))
    else:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        subprocess.run(
            ["git", "-C", str(market), "init", "--quiet", "--template="],
            env=env, check=True, timeout=30, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _write(suite / "promoted-footprint-override.json", json.dumps({
            "schema": "copilot-extensions.promoted-footprint-override", "version": 1,
            "path": str(market),
        }))

    def forbid_process(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("marketplace preview must not invoke a subprocess")

    monkeypatch.setattr(subprocess, "run", forbid_process)
    before = _file_inventory(tmp_path)
    result = convergence.plan(tmp_path, copilot, None, enumerate_processes=list)
    assert before == _file_inventory(tmp_path)
    assert result["user_marketplace"]["state"] == "matches-promoted"
    assert result["promoted_source"]["commit"] == ("b" if mirror else "a") * 40
    assert result["promoted_source"]["revision_role"] == ("mirror-commit" if mirror else "pipeline-dev-head")
    if mirror:
        monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(tmp_path / "missing"))
        overridden = convergence.plan(tmp_path, copilot, None, enumerate_processes=list)
        assert overridden["promoted_source"]["state"] == "unknown"


def test_unreadable_evidence_is_not_absence_or_retirement_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> list[ProcessInfo]:
        raise PermissionError("private diagnostic detail")

    copilot = tmp_path / ".copilot"
    settings = _write(copilot / "settings.json", '{"extraKnownMarketplaces":')
    monkeypatch.delenv(promoted_footprint.OVERRIDE_ENV, raising=False)
    result = convergence.plan(tmp_path, copilot, None, enumerate_processes=unavailable)
    assert result["user_marketplace"]["unreadable_files"] == [str(settings)]
    assert result["process_observations"]["state"] == "unknown"
    assert result["retirement"]["state"] == "report-only"
    assert "private diagnostic detail" not in json.dumps(result)


def test_doctor_routes_preview_without_admitting_apply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import doctor_cli

    def report(*_args: object) -> dict[str, object]:
        return {"schema": convergence.SCHEMA, "version": 1}

    monkeypatch.setattr(convergence, "plan", report)
    assert doctor_cli.cmd_doctor(["--footprint-convergence", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"schema": convergence.SCHEMA, "version": 1}
    with pytest.raises(SystemExit) as exc:
        doctor_cli.cmd_doctor(["--footprint-convergence", "--apply-daemon-health"])
    assert exc.value.code == 2
