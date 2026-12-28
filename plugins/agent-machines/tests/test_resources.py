"""Declarative-resource tests: schema, collision resolution, and apply.

Covers the ``resources:`` subsystem end to end -- manifest parsing/validation,
cross-package collision detection (packages and files), path anchoring, and the
package/file apply handlers driven through an injectable runner so no real
package manager or network is touched.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, cast

import pytest

from agent_machines import resources as R
from agent_machines import self_update as SU
from agent_machines import self_update_tasks
from agent_machines.manifest import ManifestError, RequirementPackage, load_package
from agent_machines.resources import (
    ResourceContext,
    RunOutcome,
    apply_resources,
    detect_conflicts,
    resolve_file_path,
    resolve_resources,
)

from agent_machines.self_update_tasks import ScheduledTaskReconcileResult
from agent_machines.self_update_types import CommandResult

from ._helpers import base_package, write_package


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #
class FakeRunner:
    """A scripted package-manager runner: maps argv[:2] tuple -> RunOutcome."""

    def __init__(self, script: dict[tuple[str, ...], RunOutcome] | None=None, default: RunOutcome | None=None) -> None:
        self.script = script or {}
        self.default = default or RunOutcome(0, "", "")
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> RunOutcome:
        self.calls.append(argv)
        for prefix, outcome in self.script.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return outcome
        return self.default


def _pkg(tmp_path: Path, name: str, resources: list[Any], gate: list[str] | None=None, **over: Any) -> RequirementPackage:
    data = base_package(name=name, gate=gate or ["box-1"], resources=resources, **over)
    path = write_package(tmp_path / name.replace("/", "_"), "pkg.yaml", data)
    return load_package(path, source_repo=name.split("/")[0])


# --------------------------------------------------------------------------- #
# Schema: manifest parse + validation
# --------------------------------------------------------------------------- #
def test_load_package_parses_resources(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            },
            {
                "type": "file",
                "path": "$HOME/.psmux.conf",
                "strategy": "ensure-present",
                "content": "set -g mouse on\n",
            },
        ],
    )
    assert len(pkg.resources) == 2
    assert pkg.resources[0]["id"] == "marlocarlo.psmux"


def test_no_resources_key_defaults_empty(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [])
    assert pkg.resources == []
    # A package that never declares resources still loads (backward compat).
    data = base_package(name="acme/b")
    path = write_package(tmp_path / "b", "pkg.yaml", data)
    assert load_package(path).resources == []


def test_unknown_resource_type_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "widget", "id": "x"}])


def test_missing_required_field_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "package", "id": "x"}])  # no manager
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/b", [{"type": "file", "strategy": "enforce"}])  # no path


def test_bad_state_and_strategy_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/a",
            [{"type": "package", "id": "x", "manager": "winget", "state": "maybe"}],
        )
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/b", [{"type": "file", "path": "/x", "strategy": "obliterate"}])


def test_resource_maintenance_safe_must_be_boolean(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="maintenance_safe must be a boolean"):
        _pkg(
            tmp_path,
            "acme/a",
            [{"type": "file", "path": "/x", "maintenance_safe": "yes"}],
        )


def test_package_process_guard_schema(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "example.tool",
                "manager": "winget",
                "process_guard": {"names": ["example.exe"]},
            }
        ],
    )
    assert pkg.resources[0]["process_guard"]["names"] == ["example.exe"]

    invalid = [
        {"type": "package", "id": "x", "manager": "winget", "process_guard": ["x.exe"]},
        {"type": "package", "id": "x", "manager": "winget", "process_guard": {"names": []}},
        {
            "type": "package",
            "id": "x",
            "manager": "winget",
            "process_guard": {"names": ["x.exe"], "mode": "kill"},
        },
        {"type": "file", "path": "/x", "process_guard": {"names": ["x.exe"]}},
    ]
    for index, resource in enumerate(invalid):
        with pytest.raises(ManifestError):
            _pkg(tmp_path, f"acme/invalid-{index}", [resource])


def test_resources_must_be_list(tmp_path: Path) -> None:
    data = base_package(name="acme/a")
    data["resources"] = {"not": "a list"}
    path = write_package(tmp_path / "a", "pkg.yaml", data)
    with pytest.raises(ManifestError):
        load_package(path)


# --------------------------------------------------------------------------- #
# Path anchoring
# --------------------------------------------------------------------------- #
def test_resolve_file_path_anchors(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repos = {"acme": repo}
    assert resolve_file_path("$HOME/.psmux.conf", home, repos) == home / ".psmux.conf"
    assert resolve_file_path("$REPO(acme)/tools/x", home, repos) == repo / "tools" / "x"
    assert resolve_file_path("/etc/thing", home, repos) == Path("/etc/thing")
    # Unknown repo anchor -> unresolvable (None), so apply skips rather than guessing.
    assert resolve_file_path("$REPO(ghost)/x", home, repos) is None


# --------------------------------------------------------------------------- #
# Collision resolution -- packages
# --------------------------------------------------------------------------- #
def test_package_present_absent_conflict(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "acme/a", [{"type": "package", "id": "z", "manager": "winget"}])
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "package", "id": "z", "manager": "winget", "state": "absent"}],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and f.code == "resource-conflict" for f in findings)


def test_package_version_conflict(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path, "acme/a", [{"type": "package", "id": "z", "manager": "winget", "version": "1.0"}]
    )
    b = _pkg(
        tmp_path, "acme/b", [{"type": "package", "id": "z", "manager": "winget", "version": "2.0"}]
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any("conflicting" in f.message and f.level == "error" for f in findings)


def test_package_pin_ored_and_compatible_merge(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "z", "manager": "winget", "version": "3.3.5"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "package", "id": "z", "manager": "winget", "version": "3.3.5", "pin": True}],
    )
    resolved, findings = resolve_resources([a, b], "box-1", "windows")
    assert not findings
    pkg_res = next(r for r in resolved if r.type == "package")
    assert pkg_res.desired["pin"] is True  # OR of pins
    assert pkg_res.desired["version"] == "3.3.5"


def test_package_process_guards_merge_by_casefolded_union(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "z",
                "manager": "winget",
                "version": "3.3.5",
                "process_guard": {"names": ["PSMUX.EXE"]},
            }
        ],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [
            {
                "type": "package",
                "id": "z",
                "manager": "winget",
                "version": "3.3.5",
                "process_guard": {"names": ["psmux.exe", "helper.exe"]},
            }
        ],
    )
    r1, f1 = resolve_resources([a, b], "box-1", "windows")
    r2, f2 = resolve_resources([b, a], "box-1", "windows")
    assert not f1 and not f2
    g1 = next(r for r in r1 if r.type == "package").desired["process_guard"]
    g2 = next(r for r in r2 if r.type == "package").desired["process_guard"]
    assert g1 == g2 == {"names": ["helper.exe", "psmux.exe"]}


def test_different_managers_are_distinct_identities(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "acme/a", [{"type": "package", "id": "z", "manager": "winget"}])
    b = _pkg(tmp_path, "acme/b", [{"type": "package", "id": "z", "manager": "pipx"}])
    resolved, findings = resolve_resources([a, b], "box-1", "windows")
    assert not findings
    assert len([r for r in resolved if r.type == "package"]) == 2


# --------------------------------------------------------------------------- #
# Collision resolution -- files
# --------------------------------------------------------------------------- #
def test_file_enforce_content_conflict(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.f", "strategy": "enforce", "content": "A"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "file", "path": "$HOME/.f", "strategy": "enforce", "content": "B"}],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "enforced to conflicting" in f.message for f in findings)


def test_file_format_conflict(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.f", "format": "text", "content": "A"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "file", "path": "$HOME/.f", "format": "json", "content": "{}"}],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.code == "resource-conflict" and "formats" in f.message for f in findings)


def test_file_enforce_beats_ensure_present_advisory(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.f", "strategy": "enforce", "content": "A"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "file", "path": "$HOME/.f", "strategy": "ensure-present", "content": "B"}],
    )
    resolved, findings = resolve_resources([a, b], "box-1", "windows")
    fr = next(r for r in resolved if r.type == "file")
    assert fr.desired["strategy"] == "enforce"
    assert fr.desired["content"] == "A"
    assert any(f.level == "advisory" for f in findings)


def test_file_ensure_present_differing_is_advisory_and_deterministic(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.f", "strategy": "ensure-present", "content": "zzz"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "file", "path": "$HOME/.f", "strategy": "ensure-present", "content": "aaa"}],
    )
    r1, f1 = resolve_resources([a, b], "box-1", "windows")
    r2, f2 = resolve_resources([b, a], "box-1", "windows")  # order flipped
    c1 = next(r for r in r1 if r.type == "file").desired["content"]
    c2 = next(r for r in r2 if r.type == "file").desired["content"]
    assert c1 == c2  # deterministic regardless of package order
    assert all(f.level == "advisory" for f in f1)
    assert [f.message for f in f1] == [f.message for f in f2]


# --------------------------------------------------------------------------- #
# default_runner -- argv[0] resolution
# --------------------------------------------------------------------------- #
def test_default_runner_resolves_argv0_through_which(monkeypatch: pytest.MonkeyPatch) -> None:
    """A manager binary that only exists as a .cmd/.bat shim on Windows fails
    to launch via bare-name CreateProcess (it only auto-appends .exe, unlike
    shutil.which's PATHEXT-aware search) -- default_runner must pass the
    which()-resolved, extension-qualified path, not the bare command name.
    """
    seen: dict[str, list[str]] = {}

    def fake_which(name: str) -> str:
        assert name == "winget"
        return "C:/bootstrap/winget/winget.cmd"

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        seen["argv"] = argv

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    R.default_runner(["winget", "pin", "list", "--id", "acme.tool", "--exact"])

    assert seen["argv"] == [
        "C:/bootstrap/winget/winget.cmd",
        "pin",
        "list",
        "--id",
        "acme.tool",
        "--exact",
    ]


def test_default_runner_falls_back_to_bare_name_when_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely missing binary still reaches subprocess.run (and its
    resulting error) unchanged -- resolution failure is not swallowed."""
    seen: dict[str, list[str]] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        seen["argv"] = argv

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(subprocess, "run", fake_run)

    R.default_runner(["does-not-exist"])

    assert seen["argv"] == ["does-not-exist"]


# --------------------------------------------------------------------------- #
# Apply -- package handler (through an injected runner)
# --------------------------------------------------------------------------- #
def _ctx(tmp_path: Path, runner: R.Runner, plat: str='windows') -> ResourceContext:
    return ResourceContext(
        home=tmp_path, repo_paths={"acme": tmp_path}, platform=plat, runner=runner
    )


def test_package_apply_dry_run_plans_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(default=RunOutcome(0, "no results", ""))  # not present
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    res = next(r for r in results if r.type == "package")
    assert res.changed and res.dry_run and res.action == "install"
    # Dry-run gathers argv but never mutates.
    assert any("install" in c for c in res.commands)
    # Only the detect call ran; install/pin were planned, not executed.
    assert all("install" not in c for c in runner.calls)


def test_package_apply_installs_and_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class InstallingRunner:
        def __init__(self) -> None:
            self.installed = False
            self.pinned = False
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                text = "psmux marlocarlo.psmux 3.3.5 winget" if self.installed else ""
                return RunOutcome(0, text, "")
            if argv[:3] == ["winget", "pin", "list"]:
                text = "psmux marlocarlo.psmux 3.3.5 winget Gating 3.3.5" if self.pinned else ""
                return RunOutcome(0, text, "")
            if argv[:2] == ["winget", "install"]:
                self.installed = True
            if argv[:3] == ["winget", "pin", "add"]:
                self.pinned = True
            return RunOutcome(0, "", "")

    runner = InstallingRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "package")
    assert res.changed and not res.dry_run and res.ok
    ran = [c[:2] for c in runner.calls]
    assert ["winget", "install"] in ran
    assert ["winget", "pin"] in ran


def test_package_apply_already_present_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(script={("winget", "list"): RunOutcome(0, "marlocarlo.psmux 3.3.5", "")})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "version": "3.3.5"}],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "package")
    assert not res.changed and res.action == "none"


def test_winget_parser_requires_exact_id_and_reads_version_column() -> None:
    out = RunOutcome(
        0,
        "Name        Id                       Version Available Source\n"
        "-----------------------------------------------------------\n"
        "Other       prefix.marlocarlo.psmux  9.9.9             winget\n"
        "psmux beta  marlocarlo.psmux         3.3.5   3.3.7     winget\n",
        "",
    )
    assert R._parse_winget(out, "marlocarlo.psmux") == {
        "present": True,
        "version": "3.3.5",
    }
    assert R._parse_winget(out, "missing.psmux") == {
        "present": False,
        "version": None,
    }


def test_package_apply_exact_package_and_pin_are_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(0, "psmux marlocarlo.psmux 3.3.5 3.3.7 winget", ""),
            ("winget", "pin", "list"): RunOutcome(
                0, "psmux marlocarlo.psmux 3.3.5 winget Gating 3.3.5", ""
            ),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            },
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.status == "ok"
    assert res.action == "none"
    assert [call[:3] for call in runner.calls] == [
        ["winget", "list", "--id"],
        ["winget", "pin", "list"],
    ]


def test_winget_present_wrong_version_uses_verified_exact_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")

    class UpgradeRunner:
        def __init__(self) -> None:
            self.version = "3.3.3"
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                return RunOutcome(
                    0,
                    "Name  Id               Version Available Source\n"
                    "------------------------------------------------\n"
                    f"psmux marlocarlo.psmux {self.version}   3.3.7     winget\n",
                    "",
                )
            if argv[:3] == ["winget", "pin", "list"]:
                return RunOutcome(
                    0,
                    "Name  Id               Version Source Pin type Pinned version\n"
                    "-------------------------------------------------------------\n"
                    f"psmux marlocarlo.psmux {self.version}   winget Gating   3.3.5\n",
                    "",
                )
            if argv[:2] == ["winget", "upgrade"]:
                self.version = "3.3.5"
                return RunOutcome(0, "Successfully installed", "")
            return RunOutcome(0, "", "")

    runner = UpgradeRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            }
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.ok and res.action == "update"
    upgrade = next(call for call in runner.calls if call[:2] == ["winget", "upgrade"])
    assert "--exact" in upgrade
    assert "--include-pinned" in upgrade
    assert upgrade[upgrade.index("--version") + 1] == "3.3.5"
    assert not any(call[:2] == ["winget", "install"] for call in runner.calls)
    assert sum(call[:2] == ["winget", "list"] for call in runner.calls) == 2
    assert not any(call[:3] == ["winget", "pin", "add"] for call in runner.calls)


def test_maintenance_safe_package_realigns_pinned_installed_version_without_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")

    class UpgradeRunner:
        def __init__(self) -> None:
            self.version = "3.3.3"
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                return RunOutcome(
                    0,
                    "Name  Id               Version Available Source\n"
                    "------------------------------------------------\n"
                    f"psmux marlocarlo.psmux {self.version}   3.3.7     winget\n",
                    "",
                )
            if argv[:2] == ["winget", "upgrade"]:
                self.version = "3.3.5"
                return RunOutcome(0, "Successfully installed", "")
            if argv[:3] == ["winget", "pin", "list"]:
                return RunOutcome(
                    0,
                    "Name  Id               Version Source Pin type Pinned version\n"
                    "-------------------------------------------------------------\n"
                    "psmux marlocarlo.psmux 3.3.5   winget Gating   3.3.5\n",
                    "",
                )
            return RunOutcome(0, "", "")

    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "version": "3.3.5",
          "pin": True}],
    )
    runner = UpgradeRunner()
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "changed"
    assert result.action == "update"
    assert result.skipped_reason is None
    assert any(call[:2] == ["winget", "upgrade"] for call in runner.calls)


def test_maintenance_safe_package_skips_first_install_without_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(default=RunOutcome(0, "no results", ""))
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "marlocarlo.psmux", "manager": "winget"}],
    )
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "skipped"
    assert result.skipped_reason == (
        "not maintenance-safe (would install; declare maintenance_safe: true "
        "to include it in unattended runs)"
    )
    assert runner.calls == [[
        "winget", "list", "--id", "marlocarlo.psmux", "--exact", "--accept-source-agreements",
    ]]


def test_maintenance_safe_package_honors_explicit_flag_for_first_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class InstallingRunner:
        def __init__(self) -> None:
            self.installed = False
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                return RunOutcome(
                    0,
                    "marlocarlo.psmux 3.3.5" if self.installed else "no results",
                    "",
                )
            if argv[:2] == ["winget", "install"]:
                self.installed = True
            return RunOutcome(0, "", "")

    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "marlocarlo.psmux", "manager": "winget",
          "maintenance_safe": True}],
    )
    runner = InstallingRunner()
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "changed"
    assert result.action == "install"
    assert any(call[:2] == ["winget", "install"] for call in runner.calls)


@pytest.mark.parametrize("dry_run", [True, False])
def test_package_process_guard_defers_live_wrong_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(0, "psmux marlocarlo.psmux 3.3.3 3.3.7 winget", ""),
            ("winget", "pin", "list"): RunOutcome(
                0, "psmux marlocarlo.psmux 3.3.3 winget Gating 3.3.5", ""
            ),
            ("tasklist",): RunOutcome(
                0,
                '"psmux.exe","123","Console","1","10,000 K"\n'
                '"other.exe","456","Console","1","2,000 K"\n',
                "",
            ),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
                "process_guard": {"names": ["psmux.exe"]},
            }
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=dry_run)[0]
    assert res.ok and res.status == "deferred" and res.action == "defer"
    assert res.changed is False
    assert res.deferred_reason == "process guard matched running: psmux.exe"
    assert "deferred update from 3.3.3 to 3.3.5" == res.detail
    assert res.commands[0][:2] == ["winget", "upgrade"]
    assert not any(call[:2] == ["winget", "upgrade"] for call in runner.calls)


def test_package_process_guard_defers_when_probe_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(0, "psmux marlocarlo.psmux 3.3.3 3.3.7 winget", ""),
            ("tasklist",): RunOutcome(1, "", "access denied"),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "process_guard": {"names": ["psmux.exe"]},
            }
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.status == "deferred"
    assert "state is unknown" in (res.deferred_reason or "")
    assert "access denied" in (res.deferred_reason or "")


def test_package_process_guard_defers_when_package_probe_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(1, "", "source unavailable"),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "process_guard": {"names": ["psmux.exe"]},
            }
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.status == "deferred"
    assert "installed state is unknown" in res.detail
    assert not any(call[0] in {"tasklist"} for call in runner.calls)
    assert not any(
        len(call) > 1 and call[:2] in (["winget", "install"], ["winget", "upgrade"])
        for call in runner.calls
    )


def test_package_process_guard_does_not_block_first_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/tool.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(
                -1978335212,
                "No installed package found matching input criteria.",
                "",
            ),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "example.tool",
                "manager": "winget",
                "version": "1.0.0",
                "process_guard": {"names": ["example.exe"]},
            }
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)[0]
    assert res.action == "install"
    assert not any(call[0] == "tasklist" for call in runner.calls)


def test_package_apply_force_replaces_wrong_winget_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class ReplacingPinRunner:
        def __init__(self) -> None:
            self.pin = "3.3.7"
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                return RunOutcome(0, "psmux marlocarlo.psmux 3.3.5 3.3.7 winget", "")
            if argv[:3] == ["winget", "pin", "list"]:
                return RunOutcome(
                    0,
                    f"psmux marlocarlo.psmux 3.3.5 winget Gating {self.pin}",
                    "",
                )
            if argv[:3] == ["winget", "pin", "add"]:
                self.pin = "3.3.5"
            return RunOutcome(0, "", "")

    runner = ReplacingPinRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "pin": True,
            },
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.ok
    pin_add = next(call for call in runner.calls if call[:3] == ["winget", "pin", "add"])
    assert "--exact" in pin_add
    assert "--force" in pin_add
    assert pin_add[pin_add.index("--version") + 1] == "3.3.5"
    assert sum(call[:3] == ["winget", "pin", "list"] for call in runner.calls) == 2


def test_winget_nonzero_install_is_ok_only_after_exact_postcondition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class PostconditionRunner:
        def __init__(self) -> None:
            self.list_calls = 0
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                self.list_calls += 1
                if self.list_calls == 1:
                    return RunOutcome(0, "No installed package found.", "")
                return RunOutcome(0, "psmux marlocarlo.psmux 3.3.5 winget", "")
            if argv[:2] == ["winget", "install"]:
                return RunOutcome(2316632146, "", "An existing package is already installed.")
            return RunOutcome(0, "", "")

    runner = PostconditionRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "version": "3.3.5"},
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert res.ok
    assert res.status == "changed"
    assert "verified package postcondition" in res.detail


def test_winget_nonzero_upgrade_fails_when_postcondition_is_wrong(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(0, "psmux marlocarlo.psmux 3.3.3 winget", ""),
            ("winget", "upgrade"): RunOutcome(
                2316632146, "", "An existing package is already installed."
            ),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "version": "3.3.5"},
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert not res.ok
    assert res.status == "error"
    assert "2316632146" in res.detail


def test_winget_uninstall_requires_verified_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")
    runner = FakeRunner(
        script={
            ("winget", "list"): RunOutcome(0, "psmux marlocarlo.psmux 3.3.5 winget", ""),
            ("winget", "uninstall"): RunOutcome(0, "Successfully uninstalled", ""),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "state": "absent"},
        ],
    )
    res = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)[0]
    assert not res.ok
    assert res.status == "error"
    assert "without satisfying the exact postcondition" in res.detail
    assert sum(call[:2] == ["winget", "list"] for call in runner.calls) == 2


def test_package_apply_absent_uninstalls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class UninstallRunner:
        def __init__(self) -> None:
            self.present = True

        def __call__(self, argv: list[str]) -> RunOutcome:
            if argv[:2] == ["winget", "list"]:
                if self.present:
                    return RunOutcome(0, "marlocarlo.psmux 3.3.5", "")
                return RunOutcome(
                    2316632084,
                    "No installed package found matching input criteria.",
                    "",
                )
            if argv[:2] == ["winget", "uninstall"]:
                self.present = False
            return RunOutcome(0, "", "")

    runner = UninstallRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "package", "id": "marlocarlo.psmux", "manager": "winget", "state": "absent"}],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "package")
    assert res.action == "uninstall" and res.changed


def test_package_apply_missing_binary_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: None)
    runner = FakeRunner()
    pkg = _pkg(tmp_path, "acme/a", [{"type": "package", "id": "z", "manager": "winget"}])
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "package")
    assert res.skipped_reason and "PATH" in res.skipped_reason
    assert runner.calls == []  # never invoked


def test_package_apply_wrong_platform_filtered(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [{"type": "package", "id": "z", "manager": "winget"}])
    results = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, FakeRunner(), plat="linux"), dry_run=True
    )
    assert not [r for r in results if r.type == "package"]


# --------------------------------------------------------------------------- #
# Apply -- file handler
# --------------------------------------------------------------------------- #
def test_file_apply_text_enforce_writes_and_backs_up(tmp_path: Path) -> None:
    target = tmp_path / ".psmux.conf"
    target.write_text("old\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.psmux.conf", "strategy": "enforce", "content": "new\n"}],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed and target.read_text(encoding="utf-8") == "new\n"
    assert res.backup_path  # existing file was backed up before overwrite


def test_maintenance_safe_file_requires_opt_in(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.psmux.conf", "strategy": "enforce", "content": "new\n"}],
    )
    result = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
        maintenance_safe=True,
    )[0]
    assert result.status == "skipped"
    assert "maintenance_safe: true" in (result.skipped_reason or "")
    assert not (tmp_path / ".psmux.conf").exists()


def test_maintenance_safe_file_applies_with_opt_in(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.psmux.conf", "strategy": "enforce",
          "content": "new\n", "maintenance_safe": True}],
    )
    result = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
        maintenance_safe=True,
    )[0]
    assert result.status == "changed"
    assert (tmp_path / ".psmux.conf").read_text(encoding="utf-8") == "new\n"


def test_file_apply_ensure_present_leaves_existing(tmp_path: Path) -> None:
    target = tmp_path / ".psmux.conf"
    target.write_text("mine\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/.psmux.conf",
                "strategy": "ensure-present",
                "content": "default\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert not res.changed and target.read_text(encoding="utf-8") == "mine\n"


def test_file_apply_ensure_present_creates_when_missing(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/.psmux.conf",
                "strategy": "ensure-present",
                "content": "default\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed and (tmp_path / ".psmux.conf").read_text(encoding="utf-8") == "default\n"


def test_file_apply_dry_run_does_not_write(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.psmux.conf", "strategy": "enforce", "content": "x\n"}],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=True
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed and res.dry_run
    assert not (tmp_path / ".psmux.conf").exists()


def test_file_apply_enforce_marker_blocks_unmanaged_existing_file(tmp_path: Path) -> None:
    """A whole-file `enforce` with `marker` must never clobber a pre-existing
    file that lacks the marker -- it reports `blocked` (not ok) instead
    (dotfiles#2071)."""
    target = tmp_path / "uv.toml"
    target.write_text("# hand-authored, not ours\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/uv.toml",
                "strategy": "enforce",
                "marker": "# Managed by acme.",
                "content": "# Managed by acme.\n[[index]]\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.status == "blocked"
    assert not res.ok
    assert not res.changed
    assert target.read_text(encoding="utf-8") == "# hand-authored, not ours\n"


def test_file_apply_enforce_marker_dry_run_also_blocks(tmp_path: Path) -> None:
    target = tmp_path / "uv.toml"
    target.write_text("# hand-authored, not ours\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/uv.toml",
                "strategy": "enforce",
                "marker": "# Managed by acme.",
                "content": "# Managed by acme.\n[[index]]\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=True
    )
    res = next(r for r in results if r.type == "file")
    assert res.status == "blocked"
    assert not res.ok


def test_file_apply_enforce_marker_converges_when_owned(tmp_path: Path) -> None:
    """An existing file that already carries the marker is our own prior
    write, so `enforce` still converges/updates it normally."""
    target = tmp_path / "uv.toml"
    target.write_text("# Managed by acme.\nstale\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/uv.toml",
                "strategy": "enforce",
                "marker": "# Managed by acme.",
                "content": "# Managed by acme.\nfresh\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.ok and res.changed
    assert target.read_text(encoding="utf-8") == "# Managed by acme.\nfresh\n"
    assert res.backup_path


def test_file_apply_enforce_marker_writes_when_absent(tmp_path: Path) -> None:
    """No existing file at all: `marker` is irrelevant, just write it."""
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/uv.toml",
                "strategy": "enforce",
                "marker": "# Managed by acme.",
                "content": "# Managed by acme.\n[[index]]\n",
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.ok and res.changed
    assert (tmp_path / "uv.toml").read_text(encoding="utf-8") == "# Managed by acme.\n[[index]]\n"


def test_file_apply_json_enforce_deep_merges(tmp_path: Path) -> None:
    target = tmp_path / "cfg.json"
    target.write_text('{"a": 1, "keep": true}', encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "file",
                "path": "$HOME/cfg.json",
                "format": "json",
                "strategy": "enforce",
                "content": '{"a": 2}',
            }
        ],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed
    import json

    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["a"] == 2 and data["keep"] is True  # enforce merges, keeps siblings


def test_file_apply_unknown_repo_anchor_skips(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$REPO(ghost)/x", "strategy": "enforce", "content": "y"}],
    )
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.skipped_reason and "anchor" in res.skipped_reason


# --------------------------------------------------------------------------- #
# managed-block file strategy
# --------------------------------------------------------------------------- #
_PSMUX_BLOCK = "agent-worktrees mux keybinds (opt-in)"
_PSMUX_BODY = (
    "set -g prefix C-b\n"
    "unbind-key -a -T root\n"
    "bind-key -T root WheelUpPane   send-keys -M\n"
    "bind-key -T root WheelDownPane send-keys -M\n"
    "set -g paste-detection off"
)


def _managed_block_decl(**over: Any) -> dict[str, Any]:
    decl = {
        "type": "file",
        "path": "$HOME/.psmux.conf",
        "strategy": "managed-block",
        "block": _PSMUX_BLOCK,
        "content": _PSMUX_BODY,
    }
    decl.update(over)
    return decl


def test_managed_block_requires_block(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/a",
            [{"type": "file", "path": "$HOME/.f", "strategy": "managed-block", "content": "x"}],
        )


def test_managed_block_rejects_json_format(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [_managed_block_decl(format="json")])


def test_managed_block_creates_file_with_markers(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed
    text = (tmp_path / ".psmux.conf").read_text(encoding="utf-8")
    assert "# >>> agent-worktrees mux keybinds (opt-in) >>>" in text
    assert "# <<< agent-worktrees mux keybinds (opt-in) <<<" in text
    assert "set -g prefix C-b" in text
    assert text.endswith("\n")


def test_managed_block_preserves_unrelated_content_and_backs_up(tmp_path: Path) -> None:
    target = tmp_path / ".psmux.conf"
    target.write_text("set -g mouse on\n# my own tweak\n", encoding="utf-8")
    pkg = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=False
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed and res.backup_path
    text = target.read_text(encoding="utf-8")
    assert text.startswith("set -g mouse on\n# my own tweak\n")
    assert "# >>> agent-worktrees mux keybinds (opt-in) >>>" in text


def test_managed_block_idempotent_refresh(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    ctx = _ctx(tmp_path, FakeRunner())
    apply_resources([pkg], "box-1", "windows", ctx, dry_run=False)
    first = (tmp_path / ".psmux.conf").read_text(encoding="utf-8")
    results = apply_resources([pkg], "box-1", "windows", ctx, dry_run=False)
    res = next(r for r in results if r.type == "file")
    assert not res.changed and res.action == "none"
    assert (tmp_path / ".psmux.conf").read_text(encoding="utf-8") == first


def test_managed_block_refresh_does_not_accumulate_blank_lines(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    ctx = _ctx(tmp_path, FakeRunner())
    for _ in range(3):
        apply_resources([pkg], "box-1", "windows", ctx, dry_run=False)
    text = (tmp_path / ".psmux.conf").read_text(encoding="utf-8")
    assert text.count("# >>> agent-worktrees mux keybinds (opt-in) >>>") == 1


def test_managed_block_absent_removes_only_the_block(tmp_path: Path) -> None:
    target = tmp_path / ".psmux.conf"
    pkg_present = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    ctx = _ctx(tmp_path, FakeRunner())
    # Seed the file with the block plus a user line.
    target.write_text("keep me\n", encoding="utf-8")
    apply_resources([pkg_present], "box-1", "windows", ctx, dry_run=False)
    assert "# >>> agent-worktrees" in target.read_text(encoding="utf-8")

    pkg_absent = _pkg(tmp_path, "acme/b", [_managed_block_decl(state="absent")])
    results = apply_resources([pkg_absent], "box-1", "windows", ctx, dry_run=False)
    res = next(r for r in results if r.type == "file")
    assert res.changed and res.action == "remove-block"
    text = target.read_text(encoding="utf-8")
    assert "# >>> agent-worktrees" not in text
    assert "keep me" in text


def test_managed_block_dry_run_does_not_write(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [_managed_block_decl()])
    results = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, FakeRunner()), dry_run=True
    )
    res = next(r for r in results if r.type == "file")
    assert res.changed and res.dry_run
    assert not (tmp_path / ".psmux.conf").exists()


def test_managed_block_distinct_blocks_same_file_compatible(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "acme/a", [_managed_block_decl(block="block-one", content="a")])
    b = _pkg(tmp_path, "acme/b", [_managed_block_decl(block="block-two", content="b")])
    resolved, findings = resolve_resources([a, b], "box-1", "windows")
    assert not findings  # two distinct blocks in one file coexist
    assert len([r for r in resolved if r.type == "file"]) == 2


def test_managed_block_same_block_conflicting_content_errors(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "acme/a", [_managed_block_decl(content="a")])
    b = _pkg(tmp_path, "acme/b", [_managed_block_decl(content="b")])
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "conflicting content" in f.message for f in findings)


def test_managed_block_vs_whole_file_same_path_errors(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "path": "$HOME/.psmux.conf", "strategy": "enforce", "content": "whole"}],
    )
    b = _pkg(tmp_path, "acme/b", [_managed_block_decl()])
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(
        f.level == "error" and "whole-file and managed-block" in f.message for f in findings
    )


# --------------------------------------------------------------------------- #
# registry handler (Windows, driven through the injected runner)
# --------------------------------------------------------------------------- #
def test_registry_bad_value_type_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/a",
            [
                {
                    "type": "registry",
                    "path": "HKCU:/Software/X",
                    "name": "n",
                    "value_type": "Nonsense",
                }
            ],
        )


def test_registry_identity_canonicalizes_hive_and_case(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "registry",
                "path": "HKCU:/Software/App",
                "name": "Flag",
                "value": "1",
                "value_type": "DWord",
            }
        ],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [
            {
                "type": "registry",
                "path": "HKEY_CURRENT_USER\\software\\app",
                "name": "flag",
                "value": "0",
                "value_type": "DWord",
            }
        ],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "conflicting values" in f.message for f in findings)


def test_registry_apply_writes_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/Windows/System32/reg.exe")
    runner = FakeRunner(script={("reg", "query"): RunOutcome(1, "", "not found")})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "registry",
                "path": "HKCU:/Software/App",
                "name": "Flag",
                "value": "1",
                "value_type": "DWord",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "registry")
    assert res.changed and res.ok and res.action == "write"
    add = next(c for c in runner.calls if c[:2] == ["reg", "add"])
    assert "HKEY_CURRENT_USER\\Software\\App" in add
    assert "/t" in add and "REG_DWORD" in add


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("value_type", "reg_type", "value", "observed"),
    [
        ("DWord", "REG_DWORD", "1", "1"),
        ("DWord", "REG_DWORD", 1, "0x1"),
        ("DWord", "REG_DWORD", "10", "0xa"),
        ("DWord", "REG_DWORD", "0X0A", "0xa"),
        ("DWord", "REG_DWORD", "00010", "0xa"),
        ("DWord", "REG_DWORD", 0, "0x0"),
        ("DWord", "REG_DWORD", 4294967295, "0xffffffff"),
        ("QWord", "REG_QWORD", 1, "0x1"),
        ("QWord", "REG_QWORD", "4294967296", "0x100000000"),
        ("QWord", "REG_QWORD", "18446744073709551615", "0xffffffffffffffff"),
        ("QWord", "REG_QWORD", "0x000000000000000a", "0xa"),
        ("String", "REG_SZ", "1", "1"),
    ],
)
def test_registry_apply_already_correct_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, value_type: str, reg_type: str, value: str | int, observed: str) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/reg.exe")
    query_out = RunOutcome(
        0, f"HKEY_CURRENT_USER\\Software\\App\n    Flag    {reg_type}    {observed}\n", ""
    )
    runner = FakeRunner(script={("reg", "query"): query_out})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "registry",
                "path": "HKCU:/Software/App",
                "name": "Flag",
                "value": value,
                "value_type": value_type,
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=dry_run)
    res = next(r for r in results if r.type == "registry")
    assert res.ok and not res.changed and res.action == "none"
    assert res.commands == []
    assert all(c[:2] == ["reg", "query"] for c in runner.calls)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("value_type", "reg_type", "value", "observed"),
    [
        ("DWord", "REG_DWORD", 1, "0x2"),
        ("QWord", "REG_QWORD", "4294967296", "0x100000001"),
        ("DWord", "REG_SZ", 1, "1"),
        ("DWord", "REG_QWORD", 1, "0x1"),
        ("QWord", "REG_DWORD", 1, "0x1"),
        ("String", "REG_SZ", "1", "0x1"),
        ("ExpandString", "REG_EXPAND_SZ", "10", "0xa"),
        ("MultiString", "REG_MULTI_SZ", "1", "0x1"),
        ("Binary", "REG_BINARY", "10", "0a"),
        ("DWord", "REG_DWORD", 1, "not-a-number"),
        ("DWord", "REG_DWORD", "not-a-number", "0x1"),
        ("DWord", "REG_DWORD", "4294967296", "0x100000000"),
        ("QWord", "REG_QWORD", "18446744073709551616", "0x10000000000000000"),
        ("DWord", "REG_DWORD", "-1", "-1"),
        ("DWord", "REG_DWORD", "1_0", "0xa"),
    ],
)
def test_registry_apply_real_drift_still_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, value_type: str, reg_type: str, value: str | int, observed: str) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/reg.exe")
    runner = FakeRunner(
        script={("reg", "query"): RunOutcome(0, f"    Flag    {reg_type}    {observed}\n", "")}
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "registry",
                "path": "HKCU:/Software/App",
                "name": "Flag",
                "value": value,
                "value_type": value_type,
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=dry_run)
    res = next(r for r in results if r.type == "registry")
    assert res.ok and res.changed and res.action == "write"
    assert res.commands == [
        [
            "reg", "add", "HKEY_CURRENT_USER\\Software\\App", "/v", "Flag",
            "/t", R.REGISTRY_TYPE_MAP[value_type], "/d", str(value), "/f",
        ]
    ]
    assert any(c[:2] == ["reg", "add"] for c in runner.calls) is not dry_run


def test_registry_apply_absent_deletes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/reg.exe")
    query_out = RunOutcome(0, "    Flag    REG_SZ    x\n", "")
    runner = FakeRunner(script={("reg", "query"): query_out})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "registry", "path": "HKCU:/Software/App", "name": "Flag", "state": "absent"}],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "registry")
    assert res.changed and res.action == "delete"
    assert any(c[:2] == ["reg", "delete"] for c in runner.calls)


def test_registry_present_absent_conflict(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "registry", "path": "HKCU:/Software/App", "name": "Flag", "value": "1"}],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "registry", "path": "HKCU:/Software/App", "name": "Flag", "state": "absent"}],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "present and absent" in f.message for f in findings)


def test_registry_filtered_on_linux(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "registry", "path": "HKCU:/Software/App", "name": "n", "value": "1"}],
    )
    results = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, FakeRunner(), plat="linux"), dry_run=True
    )
    assert not [r for r in results if r.type == "registry"]


# --------------------------------------------------------------------------- #
# feature handler (Windows optional-feature / capability; Linux systemd)
# --------------------------------------------------------------------------- #
def test_feature_requires_manager(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "feature", "id": "Microsoft-Hyper-V"}])


def test_feature_bad_manager_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "feature", "id": "x", "manager": "chocolatey"}])


def test_feature_windows_optional_feature_enables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/Windows/System32/dism.exe")
    runner = FakeRunner(
        script={
            ("dism", "/online", "/get-featureinfo"): RunOutcome(
                0, "Feature Name : Microsoft-Hyper-V\nState : Disabled\n", ""
            )
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "feature", "id": "Microsoft-Hyper-V", "manager": "windows-optional-feature"}],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "feature")
    assert res.changed and res.action == "enable" and res.ok
    assert any(c[:3] == ["dism", "/online", "/enable-feature"] for c in runner.calls)


def test_feature_already_enabled_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/dism.exe")
    runner = FakeRunner(
        script={("dism", "/online", "/get-featureinfo"): RunOutcome(0, "State : Enabled\n", "")}
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "feature", "id": "Microsoft-Hyper-V", "manager": "windows-optional-feature"}],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "feature")
    assert not res.changed and res.action == "none"


def test_feature_capability_absent_removes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/dism.exe")
    runner = FakeRunner(
        script={
            ("dism", "/online", "/get-capabilityinfo"): RunOutcome(0, "State : Installed\n", "")
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "feature",
                "id": "OpenSSH.Client~~~~0.0.1.0",
                "manager": "windows-capability",
                "state": "absent",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "feature")
    assert res.changed and res.action == "disable"
    assert any(c[:3] == ["dism", "/online", "/remove-capability"] for c in runner.calls)


def test_feature_linux_systemd_enables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/systemctl")
    runner = FakeRunner(script={("systemctl", "is-enabled"): RunOutcome(1, "disabled\n", "")})
    pkg = _pkg(
        tmp_path, "acme/a", [{"type": "feature", "id": "docker", "manager": "linux-systemd"}]
    )
    results = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, runner, plat="linux"), dry_run=False
    )
    res = next(r for r in results if r.type == "feature")
    assert res.changed and res.action == "enable"
    assert any(c[:2] == ["systemctl", "enable"] for c in runner.calls)


def test_feature_windows_manager_filtered_on_linux(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "feature", "id": "Microsoft-Hyper-V", "manager": "windows-optional-feature"}],
    )
    results = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, FakeRunner(), plat="linux"), dry_run=True
    )
    assert not [r for r in results if r.type == "feature"]


def test_feature_present_absent_conflict(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path, "acme/a", [{"type": "feature", "id": "X", "manager": "windows-optional-feature"}]
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [{"type": "feature", "id": "X", "manager": "windows-optional-feature", "state": "absent"}],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "present and absent" in f.message for f in findings)


def test_feature_missing_binary_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: None)
    runner = FakeRunner()
    pkg = _pkg(
        tmp_path, "acme/a", [{"type": "feature", "id": "X", "manager": "windows-optional-feature"}]
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "feature")
    assert res.skipped_reason and "PATH" in res.skipped_reason
    assert runner.calls == []


# --------------------------------------------------------------------------- #
# power-setting handler (Windows, driven through the injected runner)
# --------------------------------------------------------------------------- #
def _power_query(ac: int, dc: int) -> RunOutcome:
    return RunOutcome(
        0,
        f"    Current AC Power Setting Index: 0x{ac:08x}\n"
        f"    Current DC Power Setting Index: 0x{dc:08x}\n",
        "",
    )


def test_power_setting_requires_value_and_validates_symbols(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/a",
            [
                {
                    "type": "power-setting",
                    "subgroup": "SUB_BUTTONS",
                    "setting": "PBUTTONACTION",
                }
            ],
        )
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/b",
            [
                {
                    "type": "power-setting",
                    "subgroup": "SUB_BUTTONS",
                    "setting": "PBUTTONACTION",
                    "ac": "reboot",
                }
            ],
        )
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/c",
            [
                {
                    "type": "power-setting",
                    "subgroup": "SUB_BUTTONS",
                    "setting": "LIDACTION",
                    "ac": "turn-off-display",
                }
            ],
        )
    with pytest.raises(ManifestError):
        _pkg(
            tmp_path,
            "acme/d",
            [
                {
                    "type": "power-setting",
                    "subgroup": "SUB_BUTTONS",
                    "setting": "LIDACTION",
                    "ac": 0,
                    "state": "absent",
                }
            ],
        )


def test_power_setting_merges_ac_dc_and_normalizes_symbols(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "PBUTTONACTION",
                "ac": "hibernate",
            }
        ],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [
            {
                "type": "power-setting",
                "subgroup": "sub_buttons",
                "setting": "pbuttonaction",
                "dc": 2,
            }
        ],
    )
    resolved, findings = resolve_resources([a, b], "box-1", "windows")
    assert not findings
    power = next(r for r in resolved if r.type == "power-setting")
    assert power.desired["ac"] == 2
    assert power.desired["dc"] == 2


def test_power_setting_conflicting_source_value_errors(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "LIDACTION",
                "dc": "sleep",
            }
        ],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "LIDACTION",
                "dc": "hibernate",
            }
        ],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(
        finding.level == "error" and "conflicting DC values" in finding.message
        for finding in findings
    )


def test_power_setting_alias_and_guid_share_collision_identity(tmp_path: Path) -> None:
    a = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "PBUTTONACTION",
                "ac": "sleep",
            }
        ],
    )
    b = _pkg(
        tmp_path,
        "acme/b",
        [
            {
                "type": "power-setting",
                "subgroup": "4f971e89-eebd-4455-a8de-9e59040e7347",
                "setting": "7648efa3-dd9c-4e3e-b566-50f929386280",
                "ac": "hibernate",
            }
        ],
    )
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any("conflicting AC values" in finding.message for finding in findings)


def test_power_setting_apply_sets_and_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/Windows/System32/powercfg.exe")

    class PowerRunner:
        def __init__(self) -> None:
            self.ac = 1
            self.dc = 2
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[1] == "/QH":
                return _power_query(self.ac, self.dc)
            if argv[1] == "/SETACVALUEINDEX":
                self.ac = int(argv[-1])
            elif argv[1] == "/SETDCVALUEINDEX":
                self.dc = int(argv[-1])
            return RunOutcome(0, "", "")

    runner = PowerRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "id": "power-button",
                "subgroup": "SUB_BUTTONS",
                "setting": "PBUTTONACTION",
                "ac": "hibernate",
                "dc": "hibernate",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    result = next(r for r in results if r.type == "power-setting")
    assert result.changed and result.ok and result.detail == "applied and verified"
    assert any(call[1] == "/SETACVALUEINDEX" for call in runner.calls)
    assert not any(call[1] == "/SETDCVALUEINDEX" for call in runner.calls)
    assert any(call[1] == "/SETACTIVE" for call in runner.calls)
    assert runner.ac == runner.dc == 2


def test_power_setting_already_correct_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")
    localized = RunOutcome(
        0,
        "    Valor maximo: 0xffffffff\n"
        "    Indice actual de CA: 0x00000000\n"
        "    Indice actual de CC: 0x00000001\n",
        "",
    )
    runner = FakeRunner(script={("powercfg", "/QH"): localized})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "LIDACTION",
                "ac": "do-nothing",
                "dc": "sleep",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    result = next(r for r in results if r.type == "power-setting")
    assert not result.changed and result.action == "none"
    assert len(runner.calls) == 1


def test_power_setting_non_current_scheme_does_not_activate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")
    runner = FakeRunner(
        script={
            ("powercfg", "/QH"): _power_query(1, 1),
            ("powercfg", "/GETACTIVESCHEME"): RunOutcome(
                0,
                "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e\n",
                "",
            ),
        }
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "scheme": "SCHEME_MAX",
                "subgroup": "SUB_BUTTONS",
                "setting": "PBUTTONACTION",
                "ac": "hibernate",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    result = next(r for r in results if r.type == "power-setting")
    assert result.changed and result.dry_run
    assert any(command[1] == "/SETACVALUEINDEX" for command in result.commands)
    assert not any(command[1] == "/SETACTIVE" for command in result.commands)
    assert [call[1] for call in runner.calls] == ["/QH", "/GETACTIVESCHEME"]


def test_power_setting_post_apply_mismatch_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")
    runner = FakeRunner(script={("powercfg", "/QH"): _power_query(1, 1)})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "PBUTTONACTION",
                "ac": "hibernate",
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    result = next(r for r in results if r.type == "power-setting")
    assert result.status == "error"
    assert "did not match for: ac" in result.detail


def test_power_setting_query_failure_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")
    runner = FakeRunner(script={("powercfg", "/QH"): RunOutcome(1, "", "invalid setting")})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "LIDACTION",
                "ac": 0,
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    result = next(r for r in results if r.type == "power-setting")
    assert result.status == "error"
    assert "could not read" in result.detail


def test_power_setting_filtered_on_linux(tmp_path: Path) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "power-setting",
                "subgroup": "SUB_BUTTONS",
                "setting": "LIDACTION",
                "ac": 0,
            }
        ],
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "linux",
        _ctx(tmp_path, FakeRunner(), plat="linux"),
        dry_run=True,
    )
    assert not [r for r in results if r.type == "power-setting"]


def test_maintenance_safe_registry_requires_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/reg.exe")
    runner = FakeRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "registry", "path": r"HKCU:\Software\App", "name": "Setting", "value": "1"}],
    )
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "skipped"
    assert "maintenance_safe: true" in (result.skipped_reason or "")
    assert runner.calls == []


def test_maintenance_safe_registry_applies_with_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/reg.exe")

    class RegistryRunner:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["reg", "query"]:
                return RunOutcome(1, "", "not found")
            return RunOutcome(0, "", "")

    runner = RegistryRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "registry", "path": r"HKCU:\Software\App", "name": "Setting", "value": "1",
          "maintenance_safe": True}],
    )
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "changed"
    assert result.action == "write"
    assert any(call[:2] == ["reg", "add"] for call in runner.calls)


def test_maintenance_safe_feature_requires_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/systemctl")
    runner = FakeRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "feature", "manager": "linux-systemd", "id": "demo.service"}],
    )
    result = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, runner, plat="linux"),
        dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "skipped"
    assert "maintenance_safe: true" in (result.skipped_reason or "")
    assert runner.calls == []


def test_maintenance_safe_feature_applies_with_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/systemctl")

    class FeatureRunner:
        def __init__(self) -> None:
            self.enabled = False
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["systemctl", "is-enabled"]:
                return RunOutcome(1, "disabled\n", "") if not self.enabled else RunOutcome(
                    0, "enabled\n", ""
                )
            if argv[:2] == ["systemctl", "enable"]:
                self.enabled = True
            return RunOutcome(0, "", "")

    runner = FeatureRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "feature", "manager": "linux-systemd", "id": "demo.service",
          "maintenance_safe": True}],
    )
    result = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, runner, plat="linux"),
        dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "changed"
    assert result.action == "enable"
    assert any(call[:2] == ["systemctl", "enable"] for call in runner.calls)


def test_maintenance_safe_power_setting_requires_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")
    runner = FakeRunner(script={("powercfg", "/QH"): _power_query(0, 0)})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "power-setting", "subgroup": "SUB_BUTTONS", "setting": "LIDACTION", "ac": 1}],
    )
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "skipped"
    assert "maintenance_safe: true" in (result.skipped_reason or "")
    assert runner.calls == []


def test_maintenance_safe_power_setting_applies_with_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/powercfg.exe")

    class PowerRunner:
        def __init__(self) -> None:
            self.ac = 0
            self.dc = 0
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["powercfg", "/QH"]:
                return _power_query(self.ac, self.dc)
            if argv[:2] == ["powercfg", "/SETACVALUEINDEX"]:
                self.ac = int(argv[-1])
                return RunOutcome(0, "", "")
            if argv[:2] == ["powercfg", "/SETACTIVE"]:
                return RunOutcome(0, "", "")
            raise AssertionError(argv)

    runner = PowerRunner()
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "power-setting", "subgroup": "SUB_BUTTONS", "setting": "LIDACTION", "ac": 1,
          "maintenance_safe": True}],
    )
    result = apply_resources(
        [pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False, maintenance_safe=True
    )[0]
    assert result.status == "changed"
    assert result.action == "set"
    assert any(call[:2] == ["powercfg", "/SETACVALUEINDEX"] for call in runner.calls)


# --------------------------------------------------------------------------- #
# PSMux acceptance case -- the exact adopter fixture
# --------------------------------------------------------------------------- #
def test_psmux_acceptance_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PSMux installed + pinned at 3.3.5, plus the opt-in keybind managed block.

    This mirrors what a downstream repo declares to replace a custom
    ``~/.psmux.conf`` persistence script: a pinned package resource and a
    ``managed-block`` file resource whose derived markers match the existing
    agent-worktrees opt-in block, so the block is engine-owned while the rest of
    the user's config is preserved.
    """
    monkeypatch.setattr(shutil, "which", lambda _b: "C:/winget.exe")

    class AcceptanceRunner:
        def __init__(self) -> None:
            self.installed = False
            self.pinned = False
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str]) -> RunOutcome:
            self.calls.append(argv)
            if argv[:2] == ["winget", "list"]:
                text = "psmux marlocarlo.psmux 3.3.5 winget" if self.installed else ""
                return RunOutcome(0, text, "")
            if argv[:3] == ["winget", "pin", "list"]:
                text = "psmux marlocarlo.psmux 3.3.5 winget Gating 3.3.5" if self.pinned else ""
                return RunOutcome(0, text, "")
            if argv[:2] == ["winget", "install"]:
                self.installed = True
            if argv[:3] == ["winget", "pin", "add"]:
                self.pinned = True
            return RunOutcome(0, "", "")

    runner = AcceptanceRunner()
    # A pre-existing user config: the block must slot in without clobbering it.
    (tmp_path / ".psmux.conf").write_text("set -g mouse on\n", encoding="utf-8")
    pkg = _pkg(
        tmp_path,
        "acme/psmux",
        [
            {
                "type": "package",
                "id": "marlocarlo.psmux",
                "manager": "winget",
                "version": "3.3.5",
                "state": "present",
                "pin": True,
            },
            {
                "type": "file",
                "id": "psmux-keybinds",
                "path": "$HOME/.psmux.conf",
                "strategy": "managed-block",
                "block": _PSMUX_BLOCK,
                "content": _PSMUX_BODY,
            },
        ],
    )
    # No collisions in the canonical fixture.
    assert detect_conflicts([pkg], "box-1", "windows") == []

    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    pkg_res = next(r for r in results if r.type == "package")
    file_res = next(r for r in results if r.type == "file")
    assert pkg_res.action == "install" and pkg_res.ok
    assert ["winget", "pin"] in [c[:2] for c in runner.calls]
    assert file_res.changed and file_res.action == "write-block"
    text = (tmp_path / ".psmux.conf").read_text(encoding="utf-8")
    assert text.startswith("set -g mouse on\n")  # user content preserved
    assert "# >>> agent-worktrees mux keybinds (opt-in) >>>" in text
    assert "unbind-key -a -T root" in text
    assert "set -g paste-detection off" in text


def test_self_update_resource_registers_opted_in_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])
    monkeypatch.setattr(
        "agent_machines.resource_self_update._self_update.reconcile_scheduled_task",
        lambda tier, **kwargs: ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="present",
            status="changed",
            changed=True,
            detail="registered the Scheduled Task",
        ),
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
    )
    res = results[0]
    assert res.type == "self-update"
    assert res.action == "install"
    assert res.changed is True
    assert res.detail == "registered the Scheduled Task"


def test_self_update_resource_defers_registration_with_install_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])
    monkeypatch.setattr(
        "agent_machines.resource_self_update._self_update.reconcile_scheduled_task",
        lambda tier, **kwargs: ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="present",
            status="deferred",
            changed=False,
            detail=(
                "Scheduled Task registration needs elevation -- run once from an "
                "elevated PowerShell to install the Scheduled Task: "
                "agent-machines self-update install --tier watchdog"
            ),
            commands=[["agent-machines", "self-update", "install", "--tier", tier]],
            attempted_elevation=True,
        ),
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
    )
    res = results[0]
    assert res.status == "deferred"
    assert res.deferred_reason is not None and "elevated PowerShell" in res.deferred_reason
    assert res.commands == [["agent-machines", "self-update", "install", "--tier", "watchdog"]]


def test_self_update_resource_removes_opted_out_task_without_retry_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = _pkg(
        tmp_path,
        "acme/watchdog",
        [{"type": "self-update", "tier": "watchdog", "state": "absent"}],
    )
    monkeypatch.setattr(
        "agent_machines.resource_self_update._self_update.reconcile_scheduled_task",
        lambda tier, **kwargs: ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="absent",
            status="changed",
            changed=True,
            detail="removed the Scheduled Task",
        ),
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
    )
    res = results[0]
    assert res.action == "uninstall"
    assert res.changed is True
    assert res.commands == []


@pytest.mark.parametrize("plat", ["linux", "wsl"])
@pytest.mark.parametrize("context_machine", [None, "override-box"])
def test_self_update_resource_passes_machine_to_linux_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plat: str, context_machine: str | None,
) -> None:
    monkeypatch.setattr(SU, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="linux"))
    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])
    calls: list[tuple[str, str | None]] = []

    def query(tier: str, *, machine: str | None, **kwargs: Any) -> self_update_tasks.ScheduledTaskSnapshot:
        calls.append(("query", machine))
        return self_update_tasks.ScheduledTaskSnapshot(task_name=tier, present=False)

    def register(tier: str, *, machine: str | None, **kwargs: Any) -> CommandResult:
        calls.append(("register", machine))
        return CommandResult([], 0)

    monkeypatch.setattr(self_update_tasks, "query_systemd_timer", query)
    monkeypatch.setattr(self_update_tasks, "register_systemd_timer", register)
    ctx = ResourceContext(tmp_path, {}, plat, runner=FakeRunner(), machine=context_machine)
    machine = context_machine or "box-1"

    preview, = apply_resources([pkg], "box-1", plat, ctx, dry_run=True)
    assert preview.action == "install" and preview.changed
    assert calls == [("query", machine)]

    applied, = apply_resources([pkg], "box-1", plat, ctx, dry_run=False)
    assert applied.action == "install" and applied.changed
    assert calls == [("query", machine), ("query", machine), ("register", machine)]
    assert ctx.machine == context_machine

    resolved, _ = resolve_resources([pkg], "box-1", plat)
    calls.clear()
    R.HANDLERS["self-update"].apply(resolved[0], ctx, dry_run=True)
    assert calls == [("query", context_machine)]


def test_self_update_resource_absent_on_unsupported_platform(tmp_path: Path) -> None:
    """Only Windows and Linux/WSL have a scheduling backend; any other
    platform must not resolve the resource at all rather than silently
    reporting an opt-in that can never register anything."""
    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])
    results = apply_resources(
        [pkg],
        "box-1",
        "darwin",
        _ctx(tmp_path, FakeRunner(), plat="darwin"),
        dry_run=False,
    )
    assert results == []


def test_self_update_resource_dry_run_queries_systemd_timer_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    # Regression: apply()'s dry-run path called query_scheduled_task() (always
    # the Windows PowerShell/Scheduled Task probe) directly, unconditionally,
    # instead of dispatching by platform the way reconcile_scheduled_task()
    # does -- so a Linux/WSL dry-run tried to run pwsh/Get-ScheduledTask (or
    # errored) instead of reporting the systemd --user timer's real state.
    # Mirrors the identical fix/test for fleet-update
    # (test_fleet_update_resource_dry_run_queries_systemd_timer_on_linux).
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(SU, "shutil_which", lambda _b: None)
    connections = private_scheduler_manager(tmp_path, "self", tier="watchdog")

    class LinuxRunner:
        def __call__(self, argv: list[str]) -> RunOutcome:
            raise AssertionError(
                f"the explicit manager-bus query must not launch commands: {argv!r}"
            )

    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])
    results = apply_resources(
        [pkg],
        "box-1",
        "linux",
        _ctx(tmp_path, LinuxRunner(), plat="linux"),
        dry_run=True,
    )
    res = results[0]
    assert res.type == "self-update"
    assert res.action == "install"
    assert res.changed is True
    # Backend-label fix (review finding): the dry-run detail must name the
    # backend actually queried (systemd --user timer on Linux), not the
    # Windows-only "Scheduled Task" wording unconditionally used before.
    assert "systemd --user timer" in res.detail
    assert "Scheduled Task" not in res.detail
    assert connections
    assert all(
        message.member not in {"RefUnit", "GetAll", "Reload", "StopUnit", "StartUnit"}
        for connection in connections for message in connection.calls
    )


def test_self_update_resource_dry_run_reports_unavailable_without_systemd_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    """An unavailable account bus cannot produce a spurious install plan."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(SU, "shutil_which", lambda _b: "/usr/bin/systemctl")
    connections = private_scheduler_manager(
        tmp_path, "self", tier="watchdog", unavailable=True,
    )

    pkg = _pkg(tmp_path, "acme/watchdog", [{"type": "self-update", "tier": "watchdog"}])

    class NoCallRunner:
        def __call__(self, argv: list[str]) -> RunOutcome:
            raise AssertionError(
                f"the explicit manager-bus query must not launch commands: {argv!r}"
            )

    results = apply_resources(
        [pkg],
        "box-1",
        "linux",
        _ctx(tmp_path, NoCallRunner(), plat="linux"),
        dry_run=True,
    )
    res = results[0]
    assert res.type == "self-update"
    assert res.action == "none"
    assert res.changed is False
    assert res.skipped_reason is not None
    assert "systemd" in res.detail
    assert connections
    assert all(not connection.calls for connection in connections)


# --------------------------------------------------------------------------- #
# copilot-cli-update handler (Windows: COPILOT_AUTO_UPDATE + binstub pin)
# --------------------------------------------------------------------------- #
_VERSION_EXPR_PATH_RE = re.compile(r"GetVersionInfo\('(.*)'\)\.FileVersion$")


class RecordingRunner(Protocol):
    calls: list[list[str]]

    def __call__(self, argv: list[str]) -> RunOutcome: ...


def _copilot_runner(reg_out: RunOutcome, versions: dict[str, str] | None=None) -> RecordingRunner:
    """Scripted runner dispatching ``reg`` queries and ``pwsh`` FileVersion reads."""
    versions = versions or {}
    calls: list[list[str]] = []

    def _run(argv: list[str]) -> RunOutcome:
        calls.append(argv)
        if argv[0] == "reg":
            return reg_out
        if argv[0] == "pwsh":
            match = _VERSION_EXPR_PATH_RE.search(argv[-1])
            path_str = match.group(1) if match else None
            if path_str in versions:
                return RunOutcome(0, versions[path_str], "")
            return RunOutcome(1, "", "not found")
        raise AssertionError(f"unexpected command: {argv!r}")

    recorded = cast(RecordingRunner, _run)
    recorded.calls = calls
    return recorded


def test_copilot_cli_update_requires_a_field(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update"}])


def test_copilot_cli_update_bad_field_types_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": "false"}])
    with pytest.raises(ManifestError):
        _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "pinned_version": 108}])


def test_copilot_cli_update_filtered_on_linux(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": False}])
    results = apply_resources(
        [pkg], "box-1", "linux", _ctx(tmp_path, FakeRunner(), plat="linux"), dry_run=True
    )
    assert not [r for r in results if r.type == "copilot-cli-update"]


def test_copilot_cli_update_auto_update_dry_run_sets_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    runner = _copilot_runner(RunOutcome(1, "", "not found"))
    pkg = _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": False}])
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.changed and res.action == "write"
    assert "would set COPILOT_AUTO_UPDATE=false" in res.detail


def test_copilot_cli_update_auto_update_already_disabled_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    query_out = RunOutcome(0, "    COPILOT_AUTO_UPDATE    REG_SZ    false\n", "")
    runner = _copilot_runner(query_out)
    pkg = _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": False}])
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert not res.changed and res.action == "none"


def test_copilot_cli_update_auto_update_true_removes_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    query_out = RunOutcome(0, "    COPILOT_AUTO_UPDATE    REG_SZ    false\n", "")
    runner = _copilot_runner(query_out)
    pkg = _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": True}])
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.changed and res.action == "write"
    assert any(c[:2] == ["reg", "delete"] for c in runner.calls)


def _make_links_dir(tmp_path: Path) -> Path:
    links = tmp_path / "Links"
    links.mkdir(parents=True, exist_ok=True)
    return links


def test_copilot_cli_update_pin_dry_run_finds_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    links = _make_links_dir(tmp_path)
    current = links / "copilot.exe"
    backup = links / "copilot.exe.old-111-222"
    current.write_bytes(b"new")
    backup.write_bytes(b"old")
    runner = _copilot_runner(
        RunOutcome(1, "", "not found"),
        versions={str(current): "1.0.89-1", str(backup): "1.0.88"},
    )
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "copilot-cli-update",
                "pinned_version": "1.0.88",
                "links_directory": str(links),
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.changed and res.action == "pin"
    assert "would rotate current copilot.exe (1.0.89-1) aside" in res.detail
    assert current.read_bytes() == b"new"  # dry-run never touches the filesystem


def test_copilot_cli_update_pin_apply_swaps_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    links = _make_links_dir(tmp_path)
    current = links / "copilot.exe"
    backup = links / "copilot.exe.old-111-222"
    current.write_bytes(b"new-bytes")
    backup.write_bytes(b"old-bytes")

    # The real self-updater swaps the file in place, so a real FileVersionInfo
    # read would naturally reflect that after the rename+copy. The fixture
    # bytes here aren't a real PE, so model the same "before swap / after
    # swap" transition with a call-count on the current path specifically.
    current_calls = {"n": 0}

    def runner(argv: list[str]) -> RunOutcome:
        if argv[0] == "reg":
            return RunOutcome(1, "", "not found")
        if argv[0] == "pwsh":
            expr = argv[-1]
            if str(backup) in expr:
                return RunOutcome(0, "1.0.88", "")
            if str(current) in expr:
                current_calls["n"] += 1
                return RunOutcome(0, "1.0.89-1" if current_calls["n"] == 1 else "1.0.88", "")
            raise AssertionError(expr)
        raise AssertionError(f"unexpected command: {argv!r}")

    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "copilot-cli-update",
                "pinned_version": "1.0.88",
                "links_directory": str(links),
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=False)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.changed and res.action == "pin" and res.ok
    assert current.read_bytes() == b"old-bytes"
    rotated = [p for p in links.glob("copilot.exe.old-*") if p.name != backup.name]
    assert len(rotated) == 1
    assert rotated[0].read_bytes() == b"new-bytes"


def test_copilot_cli_update_pin_blocked_without_matching_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    links = _make_links_dir(tmp_path)
    current = links / "copilot.exe"
    current.write_bytes(b"new")
    runner = _copilot_runner(RunOutcome(1, "", "not found"), versions={str(current): "1.0.89-1"})
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "copilot-cli-update",
                "pinned_version": "1.0.88",
                "links_directory": str(links),
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.status == "blocked" and not res.ok
    assert res.blocked_reason is not None
    assert "no rotated-aside backup" in res.blocked_reason


def test_copilot_cli_update_pin_skipped_when_binstub_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _b: "/usr/bin/reg")
    links = _make_links_dir(tmp_path)
    runner = _copilot_runner(RunOutcome(1, "", "not found"))
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [
            {
                "type": "copilot-cli-update",
                "pinned_version": "1.0.88",
                "links_directory": str(links),
            }
        ],
    )
    results = apply_resources([pkg], "box-1", "windows", _ctx(tmp_path, runner), dry_run=True)
    res = next(r for r in results if r.type == "copilot-cli-update")
    assert res.status == "skipped"
    assert res.skipped_reason is not None
    assert "binstub not found" in res.skipped_reason


def test_copilot_cli_update_auto_update_conflict(tmp_path: Path) -> None:
    a = _pkg(tmp_path, "acme/a", [{"type": "copilot-cli-update", "auto_update": False}])
    b = _pkg(tmp_path, "acme/b", [{"type": "copilot-cli-update", "auto_update": True}])
    findings = detect_conflicts([a, b], "box-1", "windows")
    assert any(f.level == "error" and "conflicting values" in f.message for f in findings)
