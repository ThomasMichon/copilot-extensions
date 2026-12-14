"""Qualification tests for Wave 4E ``agent-machines`` CLI convergence and Drill 3 preview."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agent_machines import __main__ as cli
from agent_machines import cli_convergence


def test_machines_cli_convergence_drill3_plan_restore_dry_run_ndjson_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_HOME", str(fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(fake_home / ".copilot-extensions"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DELIVERED_CONTEXT", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    repo = tmp_path / "sample-repo"
    repo.mkdir()
    git_bin = shutil.which("git") or "git"
    subprocess.run(  # noqa: S603
        [git_bin, "init", "-b", "main", str(repo)], check=True, capture_output=True
    )
    pkg_dir = repo / ".copilot-extensions" / "agent-machines" / "all"
    pkg_dir.mkdir(parents=True)
    managed_file = fake_home / "managed-demo.txt"
    (pkg_dir / "demo.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 4,
                "package": "acme/demo",
                "gate": ["*"],
                "manage": {},
                "resources": [
                    {
                        "type": "file",
                        "path": str(managed_file),
                        "disposition": "enforce",
                        "content": "hello\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Noun-verb `package plan --format jsonl` streams structured plan steps:
    assert (
        cli.main(
            ["package", "plan", "--repo", str(repo), "--machine", "node-1", "--format", "jsonl"]
        )
        == 0
    )
    plan_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert any(r["kind"] == "resource" and "managed-demo.txt" in str(r["id"]) for r in plan_rows)

    # 2. Drill 3: `machine restore --dry-run --format json` emits DryRunPlan-annotated preview
    #    with zero host mutations, and rejects `--dry-run --apply`:
    assert (
        cli.main(
            [
                "machine",
                "restore",
                "--repo",
                str(repo),
                "--machine",
                "node-1",
                "--dry-run",
                "--format",
                "json",
            ]
        )
        == 0
    )
    res_plan = json.loads(capsys.readouterr().out)
    assert res_plan["dry_run"] is True and res_plan["tier"] == "MUTATE"
    assert res_plan["action"] == "agent-machines restore"
    assert not managed_file.exists()

    assert cli.main(["restore", "--repo", str(repo), "--dry-run", "--apply"]) == 2
    capsys.readouterr()

    # 3. `MIGRATION_MAP` `check` -> `validate` emits `[CLI-RELEARN]` and streams JSON:
    assert cli.main(["check", "--repo", str(repo), "--machine", "node-1", "--format", "json"]) == 0
    val_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in val_cap.err
    assert json.loads(val_cap.out) == []

    # 4. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without mutating:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_MACHINES_CONVERGENCE_GUID)
    assert cli.main(["restore", "--repo", str(repo), "--machine", "node-1", "--dry-run"]) == 2
    assert cli.main(["plan", "--repo", str(repo), "--machine", "node-1", "--format", "jsonl"]) == 2
    assert not managed_file.exists()


def test_machines_restore_format_streams_real_resource_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_machines import reconcile
    from agent_machines.resources import ResourceResult

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_HOME", str(fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(fake_home / ".copilot-extensions"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DELIVERED_CONTEXT", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    repo = tmp_path / "sample-repo"
    repo.mkdir()
    git_bin = shutil.which("git") or "git"
    subprocess.run(  # noqa: S603
        [git_bin, "init", "-b", "main", str(repo)], check=True, capture_output=True
    )
    pkg_dir = repo / ".copilot-extensions" / "agent-machines" / "all"
    pkg_dir.mkdir(parents=True)
    managed_file = fake_home / "restore-row.txt"
    (pkg_dir / "demo.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 4,
                "package": "acme/demo",
                "gate": ["*"],
                "manage": {},
                "resources": [
                    {
                        "type": "file",
                        "path": str(managed_file),
                        "disposition": "enforce",
                        "content": "hello\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Real CLI `restore --dry-run --format jsonl` streams typed rows + summary, not outer wrapper:
    assert (
        cli.main(
            [
                "restore",
                "--repo",
                str(repo),
                "--machine",
                "node-1",
                "--dry-run",
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    jsonl_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["record_type"] for r in jsonl_rows] == ["resource", "summary"]
    assert jsonl_rows[0]["type"] == "file"
    assert "restore-row.txt" in str(jsonl_rows[0]["id"])
    assert jsonl_rows[0]["status"] == "changed"
    assert jsonl_rows[0]["changed"] is True
    assert "plan" not in jsonl_rows[0]
    assert jsonl_rows[1]["ok"] is True and jsonl_rows[1]["resources"] == 1

    # Real CLI `restore --dry-run --format table` renders non-empty resource + summary rows:
    assert (
        cli.main(
            [
                "restore",
                "--repo",
                str(repo),
                "--machine",
                "node-1",
                "--dry-run",
                "--format",
                "table",
            ]
        )
        == 0
    )
    table_lines = capsys.readouterr().out.strip().splitlines()
    assert len(table_lines) == 3
    assert (
        "RECORD_TYPE" in table_lines[0]
        and "TYPE" in table_lines[0]
        and "STATUS" in table_lines[0]
        and "ACTION" in table_lines[0]
    )
    assert "resource" in table_lines[1] and "file" in table_lines[1]
    assert "summary" in table_lines[2] and "ok=True" in table_lines[2]

    # Direct check against real `restore_result_to_dict()` with surfaces, modules, & summary:
    from agent_machines.modules import ModuleResult
    from agent_machines.surfaces._common import SurfaceResult

    mixed_payload = reconcile.restore_result_to_dict(
        reconcile.RestoreResult(
            plan=reconcile.Plan(
                machine="node-1",
                surfaces=[],
                drift_key="dk-1",
                package_names=["acme/demo"],
            ),
            surface_results=[
                SurfaceResult(
                    surface="copilot.settings",
                    file=str(fake_home / ".copilot" / "settings.json"),
                    changed=True,
                    dry_run=False,
                    applied_keys=["theme"],
                )
            ],
            module_results=[
                ModuleResult(
                    name="runtime-mod",
                    source_repo="sample-repo",
                    ran=True,
                    dry_run=False,
                    returncode=1,
                    stderr_tail="install boom",
                )
            ],
            resource_results=[
                ResourceResult(
                    type="file",
                    id=str(managed_file),
                    changed=False,
                    dry_run=False,
                    action="skip",
                    detail="awaiting reboot",
                    deferred_reason="needs reboot",
                )
            ],
        )
    )
    assert "resources" in mixed_payload and "resource_results" not in mixed_payload
    mixed_rows = cli_convergence.build_restore_result_rows(mixed_payload)
    assert [r["record_type"] for r in mixed_rows] == ["surface", "resource", "module", "summary"]
    assert mixed_rows[0]["id"] == "copilot.settings" and mixed_rows[0]["status"] == "changed"
    assert mixed_rows[1]["status"] == "deferred"
    assert mixed_rows[2]["id"] == "runtime-mod" and mixed_rows[2]["status"] == "error"
    assert "install boom" in str(mixed_rows[2]["detail"])
    assert mixed_rows[3]["ok"] is False and mixed_rows[3]["status"] == "error"
    assert mixed_rows[3]["failed"] == 1 and mixed_rows[3]["deferred_count"] == 1
    assert mixed_rows[3]["surfaces"] == 1 and mixed_rows[3]["modules"] == 1

    cli_convergence.emit_machines_formatted(
        mixed_rows,
        raw_fmt="table",
        columns=("record_type", "type", "id", "action", "status", "changed", "detail"),
    )
    direct_out = capsys.readouterr().out
    assert "copilot.settings" in direct_out and "install boom" in direct_out
    assert "ok=False" in direct_out and "failed=1" in direct_out

    # Real deferred restore (`runtime-spot-check` deferred, no hard failure) reports `deferred`:
    deferred_payload = reconcile.restore_result_to_dict(
        reconcile.RestoreResult(
            plan=reconcile.Plan(
                machine="node-1", surfaces=[], drift_key="dk-def", package_names=["acme/demo"]
            ),
            surface_results=[],
            module_results=[],
            resource_results=[
                ResourceResult(
                    type="runtime-spot-check",
                    id="agent-ssh",
                    changed=False,
                    dry_run=False,
                    action="skip",
                    deferred_reason="self-update active",
                )
            ],
        )
    )
    deferred_rows = cli_convergence.build_restore_result_rows(deferred_payload)
    assert [r["record_type"] for r in deferred_rows] == ["resource", "summary"]
    assert deferred_rows[1]["deferred"] is True and deferred_rows[1]["status"] == "deferred"

    # Module-only failure restore never produces blank output:
    mod_only_payload = reconcile.restore_result_to_dict(
        reconcile.RestoreResult(
            plan=reconcile.Plan(
                machine="node-1", surfaces=[], drift_key="dk-2", package_names=["acme/demo"]
            ),
            surface_results=[],
            module_results=[
                ModuleResult(
                    name="failing-only-mod",
                    source_repo="sample-repo",
                    ran=True,
                    dry_run=False,
                    returncode=2,
                    stderr_tail="module failed",
                )
            ],
            resource_results=[],
        )
    )
    mod_only_rows = cli_convergence.build_restore_result_rows(mod_only_payload)
    assert [r["record_type"] for r in mod_only_rows] == ["module", "summary"]
    assert mod_only_rows[0]["status"] == "error" and mod_only_rows[1]["ok"] is False


def test_machines_installation_repair_dry_run_validates_and_plans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_killswitch import load_registry

    from agent_machines import installation_repair as repair_api

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    # 0. Verify schemas/killswitch-registry.json registers all 3 Wave 4E GUIDs under "guids":
    repo_root = Path(__file__).resolve().parents[3]
    reg_entries = load_registry(repo_root / "schemas" / "killswitch-registry.json")
    reg_guids = {str(e["guid"]).lower() for e in reg_entries}
    assert {
        "4a8b2e71-9c35-4f10-b6d4-1e7a9c2f5b80",
        "5d9e3c14-7a28-4b61-9f03-2c8e6a4d1b95",
        "7f2a6d83-4b19-4e52-8c71-9a3f5e2b0d64",
    } <= reg_guids

    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))

    market = project / ".ai"
    payload = market / "agent-example"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)

    def write_json(path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    write_json(
        market / ".claude-plugin" / "marketplace.json",
        {
            "name": "fixture",
            "plugins": [{"name": "agent-example", "source": "./agent-example"}],
        },
    )
    write_json(
        project / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "fixture": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"agent-example@fixture": True},
        },
    )
    write_json(
        payload / "plugin.json",
        {
            "name": "agent-example",
            "version": "1.0.0",
            "installerReadiness": "installer-readiness.json",
        },
    )
    write_json(
        payload / "payload-invocation.json",
        {
            "schema": "copilot-extensions.payload-invocation",
            "version": 2,
            "command": "agent-example",
            "module": "agent_example",
            "legacyRuntimeRoot": ".agent-example",
            "installationContext": "required",
            "noSelfProvisionEnv": "AGENT_EXAMPLE_NO_SELFPROVISION",
            "payloadRootEnv": "AGENT_EXAMPLE_PAYLOAD_ROOT",
            "purpose": "Fixture runtime",
        },
    )
    write_json(
        payload / "readiness-isolation.json",
        {
            "schema": "copilot-extensions.readiness-isolation",
            "version": 1,
            "plugin": "agent-example",
            "module": "agent_example",
        },
    )
    (scripts / "action.ps1").write_text("exit 0\n", encoding="utf-8")
    (scripts / "action.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    modules_spec = []
    for name, classification, deps in (
        ("base", "optional", []),
        ("child", "required", ["agent-example/base"]),
    ):
        local_id = f"agent-example/{name}"
        invocations = {}
        installers = {}
        for plat in ("windows", "linux", "wsl", "macos"):
            target = "scripts/action." + ("ps1" if plat == "windows" else "sh")
            invocations[plat] = {
                "kind": "payload-script",
                "path": target,
                "arguments": ["probe", local_id],
            }
            installers[plat] = {
                "kind": "payload-script",
                "path": target,
                "arguments": ["install", local_id],
            }
        modules_spec.append(
            {
                "id": local_id,
                "platforms": list(invocations),
                "classification": classification,
                "installer": installers,
                "readiness": {
                    "schema": "copilot-extensions.module-readiness",
                    "version": 1,
                    "configurationEmpty": "satisfied",
                    "invocations": invocations,
                },
                "dependsOn": deps,
                "restart": "none",
            }
        )
    write_json(
        payload / "installer-readiness.json",
        {
            "schema": "copilot-extensions.installer-readiness",
            "version": 1,
            "owner": {"plugin": "agent-example"},
            "state": "supported",
            "modules": modules_spec,
        },
    )

    # 1. Nonexistent project root must fail closed (non-zero exit, no bogus plan):
    missing_root = tmp_path / "does-not-exist"
    assert (
        cli.main(["installation-repair", "--project-root", str(missing_root), "--dry-run"]) == 1
    )
    assert "agent-machines installation-repair:" in capsys.readouterr().err

    # 2. Unknown module selection must fail closed (non-zero exit):
    assert (
        cli.main(
            [
                "installation-repair",
                "--project-root",
                str(project),
                "--module",
                "unknown-market::agent-example/nope",
                "--dry-run",
            ]
        )
        == 1
    )
    assert "missing or ambiguous" in capsys.readouterr().err

    # 3. `--required --dry-run` resolves required closure (child + base dep) & real `planDigest`:
    assert (
        cli.main(
            ["installation-repair", "--project-root", str(project), "--required", "--dry-run"]
        )
        == 0
    )
    dry_plan = json.loads(capsys.readouterr().out)
    expected = repair_api.plan_repair(project, required=True, home=home)
    assert dry_plan["dry_run"] is True and dry_plan["tier"] == "MUTATE"
    assert dry_plan["requiredSelection"] is True
    assert dry_plan["planDigest"] == expected.plan_digest
    assert len(dry_plan["planDigest"]) == 64
    assert dry_plan["selected"] == [m.qualified_id for m in expected.selected]
    assert [s.split("::", 1)[1] for s in dry_plan["selected"]] == [
        "agent-example/base",
        "agent-example/child",
    ]
    assert dry_plan["steps"][0]["planDigest"] == expected.plan_digest


def test_machines_doctor_format_preserves_findings_and_storage_advisories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_machines import layout as layout_mod
    from agent_machines import storage_advice

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))

    # 1. Malformed repo with findings (code, message, remediation) + storage advisory:
    bad_repo = tmp_path / "broken-repo"
    bad_repo.mkdir()
    (bad_repo / ".copilot-extensions").mkdir()
    # Non-directory canonical root triggers real `invalid-layout` malformed finding:
    (bad_repo / ".copilot-extensions" / "agent-machines").write_text("not-a-dir", encoding="utf-8")
    advisory = {
        "code": "copilot-home-not-dev-drive",
        "env_var": "COPILOT_HOME",
        "path": str(fake_home / ".copilot"),
        "filesystem": "NTFS",
        "message": "COPILOT_HOME is on NTFS, not a Windows Dev Drive (ReFS).",
    }
    monkeypatch.setattr(storage_advice, "inspect_windows_storage", lambda: [advisory])

    assert (
        cli.main(["doctor", "--repo", str(bad_repo), "--machine", "node-1", "--format", "jsonl"])
        == 1
    )
    jsonl_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["record_type"] for r in jsonl_rows] == ["repo", "finding", "storage_advisory"]
    assert jsonl_rows[0]["status"] == "malformed" and jsonl_rows[0]["ok"] is False
    assert jsonl_rows[1]["code"] == "invalid-layout"
    assert "canonical package path is not a directory" in str(jsonl_rows[1]["message"])
    assert jsonl_rows[2]["code"] == "copilot-home-not-dev-drive"
    assert "Dev Drive" in str(jsonl_rows[2]["message"])

    assert (
        cli.main(["doctor", "--repo", str(bad_repo), "--machine", "node-1", "--format", "table"])
        == 1
    )
    tbl_out = capsys.readouterr().out
    assert "RECORD_TYPE" in tbl_out and "CODE" in tbl_out and "REMEDIATION" in tbl_out
    assert "invalid-layout" in tbl_out
    assert "canonical package path is not a directory" in tbl_out
    assert "copilot-home-not-dev-drive" in tbl_out

    # Direct check preserving an explicit `remediation` field on a finding:
    rem_rows = cli_convergence.build_doctor_rows(
        {
            "ok": False,
            "repos": [
                {
                    "repo": "demo",
                    "path": "/srv/demo",
                    "status": "malformed",
                    "ok": False,
                    "package_count": 0,
                    "findings": [
                        {
                            "level": "error",
                            "code": "bad-manifest",
                            "message": "broken yaml",
                            "remediation": "fix demo.yaml syntax",
                        }
                    ],
                }
            ],
            "storage_advisories": [],
        }
    )
    assert rem_rows[1]["remediation"] == "fix demo.yaml syntax"

    # 2. Zero repos with top-level `storage_advisories` still emits advisory in jsonl and table:
    monkeypatch.setattr(layout_mod, "inspect_layouts", lambda *_a, **_kw: [])
    assert cli.main(["doctor", "--machine", "node-1", "--format", "jsonl"]) == 0
    adv_only_jsonl = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(adv_only_jsonl) == 1
    assert adv_only_jsonl[0]["record_type"] == "storage_advisory"
    assert adv_only_jsonl[0]["code"] == "copilot-home-not-dev-drive"

    assert cli.main(["doctor", "--machine", "node-1", "--format", "table"]) == 0
    adv_only_tbl = capsys.readouterr().out
    assert "storage_advisory" in adv_only_tbl and "copilot-home-not-dev-drive" in adv_only_tbl



