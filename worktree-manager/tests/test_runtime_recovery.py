"""Adopted activation belongs to the constructed Manager runtime."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import runtime_recovery as recovery


@pytest.fixture
def adoption(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path / "root"
    root.mkdir()
    registry = tmp_path / "providers"
    registry.mkdir()
    marker = root / "current-version"
    marker.write_bytes(b"0.6.35-dev1\r\n")
    path = tmp_path / "adoption.json"
    path.write_text(json.dumps({
        "schema": "copilot-extensions.manager-adoption", "version": 1,
        "root": str(root), "registry": str(registry), "registrations": [],
        "evidence": [[str(marker), hashlib.sha256(marker.read_bytes()).hexdigest()]],
    }))
    return SimpleNamespace(root=root, registry=registry, marker=marker, path=path)


def test_adoption_snapshot_detects_selector_change(adoption: SimpleNamespace) -> None:
    recovery.verify_adoption(adoption.path, adoption.root)
    adoption.marker.write_bytes(b"other\n")
    with pytest.raises(RuntimeError, match="adoption changed"):
        recovery.verify_adoption(adoption.path, adoption.root)


def test_adoption_snapshot_detects_registry_change(adoption: SimpleNamespace) -> None:
    (adoption.registry / "new.json").write_text("{}")
    with pytest.raises(RuntimeError, match="registrations changed"):
        recovery.verify_adoption(adoption.path, adoption.root)


@pytest.mark.parametrize("declaration", ["present", "missing", "nonregular", "metadata", "fallback"])
@pytest.mark.parametrize("repair_update", [False, True])
def test_raw_recovery_entry_refuses_a_selected_application_before_construction(
    adoption: SimpleNamespace, declaration: str, repair_update: bool,
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    entry = runpy.run_path(str(scripts / "runtime_install.py"))
    slot = adoption.root / "versions" / "0.6.35-dev1"
    slot.mkdir(parents=True)
    if declaration in ("present", "fallback"):
        (slot / "application.json").write_text("{}", encoding="utf-8")
        if declaration == "fallback":
            adoption.marker.unlink()
            (adoption.root / "last-known-good").write_text(slot.name, encoding="utf-8")
            python = slot / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            python.parent.mkdir()
            python.touch()
            entry["runtime"].mark_complete(adoption.root, slot.name, payload_hash="a" * 64)
            assert entry["runtime"].resolve_python(adoption.root) == python
    elif declaration == "metadata":
        (slot / "pyproject.toml").write_text(
            '[project]\nname="uv-application-copilot-extensions-worktree-manager"\n', encoding="utf-8",
        )
    elif declaration == "nonregular":
        (slot / "application.json").mkdir()
    else:
        (slot / "uv.lock").touch()
        (slot / "bin").mkdir()
        for launcher in ("setup.sh", "setup.ps1"):
            (slot / "bin" / launcher).touch()
    args = SimpleNamespace(root=adoption.root, repair_update=repair_update,
                           recover_adopted=None if repair_update else adoption.path)
    with pytest.raises(RuntimeError, match="requires prepared application inputs"):
        entry["_install_selected_payload"](
            args, adoption.root, before_publish=lambda: pytest.fail("raw recovery began publication"),
            reconcile=True, wheel_inputs=None, local_packages=None, application=None,
            native_wheel_inputs=None,
        )
    if declaration == "fallback":
        assert not adoption.marker.exists()
        assert (adoption.root / "last-known-good").read_text(encoding="utf-8") == slot.name
    else:
        assert adoption.marker.read_bytes() == b"0.6.35-dev1\r\n"


@pytest.mark.parametrize("filename", ["worktree-manager.json", pytest.param(
    "worktree-Manager.json", marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows card path spelling"),
)])
def test_application_registry_snapshot_ignores_only_manager_advertisements(
    adoption: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, filename: str,
) -> None:
    record = json.loads(adoption.path.read_text(encoding="utf-8"))
    record.update(version=2, advisory_cards="application", effective_registrations=[])
    adoption.path.write_text(json.dumps(record), encoding="utf-8")
    (adoption.registry / "old-advertisement.json").write_text('{"provider":"worktree-manager"}', encoding="utf-8")
    canonical = adoption.registry / filename
    canonical.mkdir()
    read = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path == canonical and path.is_dir():
            pytest.fail("non-regular discovery card must not be read")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    recovery.verify_adoption(adoption.path, adoption.root)
    canonical.rmdir()
    for unnamed in ("", 42, "worktree-manager "):
        canonical.write_text(json.dumps({"provider": unnamed}), encoding="utf-8")
        recovery.verify_adoption(adoption.path, adoption.root)
    canonical.write_text('{"provider":"worktree-manager"}', encoding="utf-8")
    recovery.verify_adoption(adoption.path, adoption.root)
    canonical.write_text('{"provider":"alternate"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="registrations changed"):
        recovery.verify_adoption(adoption.path, adoption.root)


def test_activation_refuses_another_interpreter(
    adoption: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "prefix", str(adoption.root / "foreign-interpreter"))
    with pytest.raises(RuntimeError, match="constructed Manager slot"):
        recovery.main(["--root", str(adoption.root), "--evidence", str(adoption.path)])


def test_legacy_alias_publication_ignores_only_its_matching_generated_card(adoption: SimpleNamespace) -> None:
    alias = adoption.registry / "registered-manager.json"
    alias.write_bytes(b'{"provider":"worktree-manager"}')
    record = json.loads(adoption.path.read_text(encoding="utf-8"))
    command = [str(adoption.root / "manager")]
    record["evidence"].append([str(alias), hashlib.sha256(alias.read_bytes()).hexdigest()])
    record.update(version=2, advisory_cards="legacy-alias", manager_command=command,
                  effective_registrations=[alias.name])
    adoption.path.write_text(json.dumps(record), encoding="utf-8")
    canonical = adoption.registry / "worktree-manager.json"
    generated: dict[str, Any] = {
        "provider": "worktree-manager", "schema_version": 1, "provider_root": str(adoption.root),
        "command": command, "minimum_version": "0.1.0-dev21", "resident_picker": {
            "version": 1, "command": [*command, "--resident-picker"],
            "session": {"version": 1, "root": str(adoption.root)},
        },
    }
    canonical.write_text(json.dumps(generated), encoding="utf-8")
    recovery.verify_adoption(adoption.path, adoption.root)
    canonical.write_text("{", encoding="utf-8")
    recovery.verify_adoption(adoption.path, adoption.root)
    generated["provider_root"] = str(adoption.root.parent / "stale")
    generated["resident_picker"]["session"]["root"] = generated["provider_root"]
    canonical.write_text(json.dumps(generated), encoding="utf-8")
    recovery.verify_adoption(adoption.path, adoption.root)
    malformed = dict(generated)
    del malformed["minimum_version"]
    canonical.write_text(json.dumps(malformed), encoding="utf-8")
    with pytest.raises(RuntimeError, match="registrations changed"):
        recovery.verify_adoption(adoption.path, adoption.root)
    canonical.write_text(json.dumps({**generated, "provider": "alternate"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="registrations changed"):
        recovery.verify_adoption(adoption.path, adoption.root)


@pytest.mark.parametrize("nested", [False, True])
def test_activation_reuses_ready_slot_and_runs_transactional_cutover(
    adoption: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], nested: bool,
) -> None:
    from worktree_manager import mux_daemon_cutover, self_install

    slot = adoption.root / "versions" / "1.2.3+repair.fixture"
    (slot / ".runtime-bootstrap").mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv" if nested else slot))
    monkeypatch.setattr(self_install, "payload_version", lambda payload: "1.2.3")
    monkeypatch.setattr(self_install, "needs_install", lambda version, root: True)
    calls: list[dict[str, object]] = []
    def activate(**kwargs: object) -> dict[str, str]:
        calls.append(kwargs)
        return {"action": "no-live-daemon"}

    monkeypatch.setattr(mux_daemon_cutover, "activate_after_update", activate)

    def complete(ready: SimpleNamespace, payload: Path, root: Path, **kwargs: object) -> SimpleNamespace:
        assert ready.slot == slot and ready.reused
        assert payload == slot / "payload" and root == adoption.root
        assert kwargs["transactional_activation"] is True
        assert kwargs["previous"] == "0.6.35-dev1"
        before, after = kwargs["before_publish"], kwargs["after_activate"]
        assert callable(before) and callable(after)
        before()
        after(ready.slot)
        return SimpleNamespace(action="installed", slot=str(slot), version="1.2.3")

    monkeypatch.setattr(self_install, "_complete_candidate", complete)
    assert recovery.main([
        "--root", str(adoption.root), "--evidence", str(adoption.path), "--reused",
    ]) == 0
    assert calls == [{"root": adoption.root, "slot": slot, "version": slot.name}]
    assert json.loads(capsys.readouterr().out)["status"] == "installed"
