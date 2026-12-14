"""Qualification tests for Wave 4E ``agent-ssh`` CLI convergence and Drill 3 ``--dry-run``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from agent_ssh import __main__ as cli
from agent_ssh import cli_convergence


def test_ssh_cli_convergence_drill3_emit_dry_run_mesh_ndjson_relearn_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    ssh_cfg = ssh_dir / "config"
    static_content = "Host box-static\n    HostName 10.0.0.5\n    User ops\n"
    ssh_cfg.write_text(static_content, encoding="utf-8")
    cfg_d = ssh_dir / "config.d"

    reg = tmp_path / "registry.yaml"
    mod = tmp_path / "module.yaml"
    reg.write_text(
        yaml.safe_dump(
            {
                "transport": "direct",
                "topology": "per-machine",
                "machines": [
                    {"name": "node-1", "hostname": "node-1.internal", "user": "ops"},
                    {"name": "node-2", "hostname": "node-2.internal", "user": "ops"},
                ],
            }
        ),
        encoding="utf-8",
    )
    mod.write_text(yaml.safe_dump({"module": "direct"}), encoding="utf-8")

    # 1. Drill 3: `profile emit ... --dry-run` validates & emits DryRunPlan:
    assert (
        cli.main(
            [
                "profile",
                "emit",
                str(reg),
                "--module",
                str(mod),
                "--config-d",
                str(cfg_d),
                "--ssh-config",
                str(ssh_cfg),
                "--dry-run",
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True and plan["tier"] == "MUTATE"
    assert plan["steps"][0]["hosts"] == 2 and plan["steps"][0]["transport"] == "direct"
    assert not cfg_d.exists()
    assert ssh_cfg.read_text(encoding="utf-8") == static_content

    # 2. `copilot-config set --dry-run` previews without writing; rejects relative workspace:
    assert (
        cli.main(["copilot-config", "set", "node-1", "--workspace", "/srv/repo", "--dry-run"]) == 0
    )
    cc_plan = json.loads(capsys.readouterr().out)
    assert cc_plan["dry_run"] is True and cc_plan["steps"][0]["workspace"] == "/srv/repo"
    assert (
        cli.main(["copilot-config", "set", "node-1", "--workspace", "relative/path", "--dry-run"])
        == 2
    )
    capsys.readouterr()

    # 3. `mesh status --format jsonl` and `MIGRATION_MAP` `list-hosts` (`[CLI-RELEARN]`):
    machines_yaml = tmp_path / "machines.yaml"
    machines_yaml.write_text(
        yaml.safe_dump(
            {
                "machines": {
                    "node-1": {
                        "os": "linux",
                        "ssh": {"environments": [{"name": "linux", "alias": "node-1"}]},
                    },
                    "node-2": {
                        "os": "linux",
                        "ssh": {"environments": [{"name": "linux", "alias": "node-2"}]},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "list-hosts",
                "--path",
                str(machines_yaml),
                "--config-d",
                str(cfg_d),
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    mesh_rows = [json.loads(ln) for ln in cap.out.strip().splitlines()]
    assert [r["key"] for r in mesh_rows] == ["node-1", "node-2"]

    # 4. `audit` -> `doctor --format json` via `MIGRATION_MAP`:
    assert (
        cli.main(
            [
                "audit",
                "--config-d",
                str(cfg_d),
                "--ssh-config",
                str(ssh_cfg),
                "--format",
                "json",
            ]
        )
        == 0
    )
    doc_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in doc_cap.err
    doc_json = json.loads(doc_cap.out)
    assert "findings" in doc_json

    # 5. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without mutating or probing:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_SSH_CONVERGENCE_GUID)
    assert cli.main(["emit-profile", str(reg), "--module", str(mod), "--dry-run"]) == 2
    assert cli.main(["explore", "node-1", "--format", "jsonl"]) == 2
    assert not cfg_d.exists()
