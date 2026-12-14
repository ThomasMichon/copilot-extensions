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


def test_ssh_driver_status_doctor_table_refresh_mesh_and_validated_dry_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_ssh import driver, driver_dependencies

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    # 1. Thread 3: `status --format table` and `jsonl` render real `driver.make_result()` schemas:
    samples = [
        (driver.make_result("ready", "tunnel active"), 0, "ready", "tunnel active", "none"),
        (
            driver.make_result("failed", "missing machines.yaml"),
            1,
            "failed",
            "missing machines.yaml",
            "none",
        ),
        (
            driver.make_result(
                "operator-action-required",
                "sign in required",
                [
                    {
                        "key": "auth-1",
                        "driver": "acme:direct",
                        "machine": "node-1",
                        "reason": "device login",
                        "command": ["echo", "login"],
                    }
                ],
            ),
            2,
            "operator-action-required",
            "sign in required",
            "[auth-1] device login",
        ),
    ]
    for sample, expected_rc, state_str, detail_str, auth_str in samples:
        monkeypatch.setattr(driver, "run", lambda _req, s=sample: s)
        assert cli.main(["status", "--format", "table"]) == expected_rc
        tbl = capsys.readouterr().out.strip().splitlines()
        assert len(tbl) == 2
        assert "STATE" in tbl[0] and "DETAIL" in tbl[0] and "AUTH_REQUESTS" in tbl[0]
        assert state_str in tbl[1] and detail_str in tbl[1] and auth_str in tbl[1]

        assert cli.main(["status", "--format", "jsonl"]) == expected_rc
        row = json.loads(capsys.readouterr().out.strip())
        assert row["state"] == state_str and row["detail"] == detail_str
        assert row["schema"] == driver.RESULT_SCHEMA

    # 2. Thread 4: `doctor --format table` renders real `Finding.to_dict()` columns & remedies:
    ssh_dir = tmp_path / "ssh"
    cfg_d = ssh_dir / "config.d"
    cfg_d.mkdir(parents=True)
    ssh_cfg = ssh_dir / "config"
    ssh_cfg.write_text("Include config.d/*.conf\n", encoding="utf-8")
    legacy_frag = cfg_d / "50-agent-ssh-direct.conf"
    legacy_frag.write_text(
        "# agent-ssh :: transport=direct\nHost box-a\n  HostName 10.0.0.1\n",
        encoding="utf-8",
    )

    assert (
        cli.main(
            [
                "doctor",
                "--config-d",
                str(cfg_d),
                "--ssh-config",
                str(ssh_cfg),
                "--format",
                "table",
            ]
        )
        == 1
    )
    doc_tbl = capsys.readouterr().out.strip().splitlines()
    assert len(doc_tbl) >= 2
    assert all(col in doc_tbl[0] for col in ("STATUS", "REASON", "ENTRY", "REMEDY"))
    assert "legacy-unattributed" in doc_tbl[1] and "50-agent-ssh-direct.conf" in doc_tbl[1]

    # 3. Thread 5: `refresh-mesh --dry-run` populates `machines` from `MeshMachine.key`:
    machines_yaml = tmp_path / "machines.yaml"
    machines_yaml.write_text(
        yaml.safe_dump(
            {
                "machines": {
                    "node-1": {
                        "hostname": "node-1",
                        "ssh": {
                            "driver": {"plugin": "acme-provider", "module": "direct"},
                            "environments": [{"name": "linux", "alias": "node-1"}],
                        },
                    },
                    "node-2": {
                        "hostname": "node-2",
                        "ssh": {"environments": [{"name": "linux", "alias": "node-2"}]},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["refresh-mesh", "--path", str(machines_yaml), "--dry-run"]) == 0
    rm_plan = json.loads(capsys.readouterr().out)
    assert rm_plan["steps"][0]["machines"] == ["node-1", "node-2"]

    # 4. Thread 6: `setup --dry-run` and `driver-dependencies --dry-run` validate real inputs:
    missing = tmp_path / "nonexistent-machines.yaml"
    assert cli.main(["setup", "--machines", str(missing), "--dry-run"]) == 2
    assert "[FAIL]" in capsys.readouterr().err

    mod_dir = tmp_path / "provider" / "transports" / "direct"
    mod_dir.mkdir(parents=True)
    setup_script = mod_dir / "setup.py"
    setup_script.write_text("raise SystemExit(0)\n", encoding="utf-8")
    mod_yaml = mod_dir / "module.yaml"
    mod_yaml.write_text(
        yaml.safe_dump(
            {
                "module": "direct",
                "capabilities": {"setup": True},
                "entrypoints": {"setup": {"posix": "setup.py", "windows": "setup.py"}},
                "runtimeDependencies": ["dep-alpha", "dep-beta"],
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "setup",
                "--machines",
                str(machines_yaml),
                "--machine",
                "node-1",
                "--module",
                str(mod_yaml),
                "--dry-run",
            ]
        )
        == 0
    )
    setup_plan = json.loads(capsys.readouterr().out)
    assert setup_plan["dry_run"] is True and setup_plan["target"] == "node-1"
    assert setup_plan["steps"][0]["driver"] == "acme-provider:direct"
    assert setup_plan["steps"][0]["capability"] is True

    assert cli.main(["driver-dependencies", "--machines", str(missing), "--dry-run"]) == 2
    assert "[FAIL]" in capsys.readouterr().err

    monkeypatch.setattr(driver, "find_module", lambda _drv, _cwd, **_kw: mod_yaml)
    assert (
        cli.main(
            [
                "driver-dependencies",
                "--project-root",
                str(tmp_path),
                "--machines",
                str(machines_yaml),
                "--dry-run",
            ]
        )
        == 0
    )
    dep_plan = json.loads(capsys.readouterr().out)
    assert dep_plan["dry_run"] is True
    assert dep_plan["steps"][0]["dependencies"] == ["dep-alpha", "dep-beta"]
    assert driver_dependencies.selected_dependencies(tmp_path, machines_yaml) == (
        "dep-alpha",
        "dep-beta",
    )


def test_ssh_emit_profile_dry_run_validates_target_and_topology(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    mod = tmp_path / "module.yaml"
    mod.write_text(yaml.safe_dump({"module": "direct"}), encoding="utf-8")

    per_machine_reg = tmp_path / "per-machine.yaml"
    per_machine_reg.write_text(
        yaml.safe_dump(
            {
                "transport": "direct",
                "topology": "per-machine",
                "machines": [
                    {"name": "node-1", "hostname": "node-1.internal", "user": "ops"},
                ],
            }
        ),
        encoding="utf-8",
    )

    # Absent `--target` must fail closed before emitting a dry-run plan:
    assert (
        cli.main(
            [
                "emit-profile",
                str(per_machine_reg),
                "--module",
                str(mod),
                "--target",
                "missing-host",
                "--dry-run",
            ]
        )
        == 2
    )
    assert "Target must occur exactly once" in capsys.readouterr().err

    # Targeted publication on a non-`per-machine` (`jumpbox`) topology must fail closed:
    jumpbox_reg = tmp_path / "jumpbox.yaml"
    jumpbox_reg.write_text(
        yaml.safe_dump(
            {
                "transport": "direct",
                "topology": "jumpbox",
                "jumpbox": {"name": "gw", "hostname": "gw.internal", "user": "ops"},
                "machines": [
                    {"name": "node-1", "hostname": "node-1.internal", "user": "ops"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "emit-profile",
                str(jumpbox_reg),
                "--module",
                str(mod),
                "--target",
                "node-1",
                "--dry-run",
            ]
        )
        == 2
    )
    assert "per-machine" in capsys.readouterr().err

    # Valid `--target` on a single-host `per-machine` registry with empty `--config-d` succeeds:
    empty_cfg_d = tmp_path / "empty-config-d"
    empty_cfg_d.mkdir()
    assert (
        cli.main(
            [
                "emit-profile",
                str(per_machine_reg),
                "--module",
                str(mod),
                "--config-d",
                str(empty_cfg_d),
                "--target",
                "node-1",
                "--dry-run",
            ]
        )
        == 0
    )
    ok_plan = json.loads(capsys.readouterr().out)
    assert ok_plan["dry_run"] is True and ok_plan["steps"][0]["target"] == "node-1"

    # Initial targeted dry-run on a two-host registry with empty `--config-d` fails closed:
    two_host_reg = tmp_path / "two-host.yaml"
    two_host_reg.write_text(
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
    assert (
        cli.main(
            [
                "emit-profile",
                str(two_host_reg),
                "--module",
                str(mod),
                "--config-d",
                str(empty_cfg_d),
                "--target",
                "node-1",
                "--dry-run",
            ]
        )
        == 2
    )
    assert "predecessor" in capsys.readouterr().err

    # After writing initial `per_machine_reg`, wrong `--previous-registry` fails,
    # while matching `--previous-registry` adding `node-2` (targeting `node-2`) succeeds:
    ssh_cfg = tmp_path / "ssh_config"
    assert (
        cli.main(
            [
                "emit-profile",
                str(per_machine_reg),
                "--module",
                str(mod),
                "--config-d",
                str(empty_cfg_d),
                "--ssh-config",
                str(ssh_cfg),
            ]
        )
        == 0
    )
    capsys.readouterr()

    wrong_prev = tmp_path / "wrong-prev.yaml"
    wrong_prev.write_text(per_machine_reg.read_text(encoding="utf-8"), encoding="utf-8")
    assert (
        cli.main(
            [
                "emit-profile",
                str(two_host_reg),
                "--module",
                str(mod),
                "--config-d",
                str(empty_cfg_d),
                "--target",
                "node-2",
                "--previous-registry",
                str(wrong_prev),
                "--dry-run",
            ]
        )
        == 2
    )
    assert "predecessor" in capsys.readouterr().err

    assert (
        cli.main(
            [
                "emit-profile",
                str(two_host_reg),
                "--module",
                str(mod),
                "--config-d",
                str(empty_cfg_d),
                "--target",
                "node-2",
                "--previous-registry",
                str(per_machine_reg),
                "--dry-run",
            ]
        )
        == 0
    )
    upd_plan = json.loads(capsys.readouterr().out)
    assert upd_plan["dry_run"] is True and upd_plan["steps"][0]["target"] == "node-2"


def test_ssh_status_table_escapes_terminal_controls_preserving_jsonl(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_ssh import driver

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    evil_detail = "status \x1b]52;c;ZXZpbA==\x07\x1b[31mred\x1b[0m\nnext"
    evil_key = "k\x1b[2J"
    evil_reason = "auth \x1b]0;spoof\x07needed"
    sample = driver.make_result(
        "operator-action-required",
        evil_detail,
        [
            {
                "key": evil_key,
                "driver": "acme:direct",
                "machine": "node-1",
                "reason": evil_reason,
                "command": ["echo", "ok"],
            }
        ],
    )
    monkeypatch.setattr(driver, "run", lambda _req: sample)

    # `--format table` escapes ESC/OSC/BEL/LF so terminal controls are never emitted raw:
    assert cli.main(["status", "--format", "table"]) == 2
    tbl_out = capsys.readouterr().out
    assert "\x1b" not in tbl_out and "\x07" not in tbl_out
    assert "\\x1b" in tbl_out and "\\x07" in tbl_out and "\\x0a" in tbl_out
    assert len(tbl_out.strip().splitlines()) == 2

    # `--format jsonl` preserves the exact original values:
    assert cli.main(["status", "--format", "jsonl"]) == 2
    row = json.loads(capsys.readouterr().out.strip())
    assert row["detail"] == evil_detail
    assert row["auth_requests"][0]["key"] == evil_key
    assert row["auth_requests"][0]["reason"] == evil_reason


def test_ssh_explore_table_includes_probe_error_for_permitted_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_ssh import explore as explore_mod
    from agent_ssh import fragment_registry

    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    class _PermittingReport:
        def permits_probe(self, _target: str) -> bool:
            return True

    monkeypatch.setattr(
        fragment_registry.FragmentRegistry,
        "refresh",
        lambda _self: _PermittingReport(),
    )
    monkeypatch.setattr(
        explore_mod,
        "explore",
        lambda target, **_k: explore_mod.ExploreResult(
            target=target,
            reachable=False,
            error="ssh: connect to host node-1 port 22: Connection refused\x1b]0;bad\x07",
        ),
    )

    cfg_d = tmp_path / "config.d"
    cfg_d.mkdir()
    assert cli.main(["explore", "node-1", "--config-d", str(cfg_d), "--format", "table"]) == 1
    out = capsys.readouterr().out
    assert "ERROR" in out
    assert "Connection refused" in out
    assert "\x1b" not in out and "\\x1b" in out




