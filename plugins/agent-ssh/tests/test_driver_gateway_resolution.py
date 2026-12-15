"""Qualification tests for ``agent-ssh setup`` Gateway SSH discovery (#15515).

Verifies that ``agent-ssh setup`` without ``--machines`` resolves ``machines.yaml``
and discovers the packaged ``fleet-manager:gateway-ssh`` driver from BOTH:
1. A harness repository checkout whose bound external state root holds ``machines.yaml``.
2. The bound configuration repository itself.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_ssh import _worktrees, driver

_MACHINES_YAML = """\
machines:
  member-a:
    hostname: member-a
    ssh:
      driver:
        plugin: fleet-manager
        module: gateway-ssh
"""


def _write_fake_packaged_module(root: Path) -> Path:
    module_dir = root / "transports" / "gateway-ssh"
    module_dir.mkdir(parents=True)
    script = module_dir / "setup.py"
    script.write_text("# stub\n", encoding="utf-8")
    module_yaml = module_dir / "module.yaml"
    module_yaml.write_text(
        "\n".join(
            [
                "module: gateway-ssh",
                "capabilities:",
                "  setup: true",
                "  status: true",
                "entrypoints:",
                "  setup:",
                "    windows: setup.py",
                "    posix: setup.py",
                "  status:",
                "    windows: setup.py",
                "    posix: setup.py",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return module_yaml


def _ok_planned_runner(captured: list[list[str]]) -> Any:
    def _run(argv: list[str], *, timeout: float, cwd: str) -> SimpleNamespace:
        _ = timeout, cwd
        captured.append(list(argv))
        payload = json.dumps(
            {
                "schema": driver.RESULT_SCHEMA,
                "version": driver.RESULT_VERSION,
                "state": "planned",
                "detail": "planned Gateway SSH convergence",
                "auth_requests": [],
            }
        ).encode("utf-8")
        return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")

    return _run


def test_setup_plans_gateway_ssh_from_harness_checkout_via_bound_state_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness_repo = tmp_path / "harness-checkout"
    state_repo = tmp_path / "config-state-root"
    harness_repo.mkdir()
    (harness_repo / ".git").mkdir()
    state_repo.mkdir()
    machines_path = state_repo / "machines.yaml"
    machines_path.write_text(_MACHINES_YAML, encoding="utf-8")

    module_yaml = _write_fake_packaged_module(tmp_path / "fleet-manager-pkg")
    monkeypatch.setattr(driver, "_fleet_manager_module_path", lambda _drv: module_yaml)
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)
    def _bound_state_root(cwd: Path, _own: Any) -> tuple[Path | None, str]:
        if cwd == harness_repo.resolve():
            return (state_repo, "bound")
        return (None, "unbound")

    monkeypatch.setattr(_worktrees, "state_root", _bound_state_root)

    calls: list[list[str]] = []
    result = driver.run(
        driver.Request(verb="setup", apply=False, cwd=harness_repo),
        hostname="member-a",
        runner=_ok_planned_runner(calls),
        home=tmp_path / "home",
    )
    assert result["state"] == "planned"
    assert len(calls) == 1
    assert "--machines" in calls[0]
    assert str(machines_path.resolve()) in calls[0]


def test_setup_plans_gateway_ssh_directly_from_bound_configuration_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_repo = tmp_path / "config-state-root"
    state_repo.mkdir()
    (state_repo / ".git").mkdir()
    machines_path = state_repo / "machines.yaml"
    machines_path.write_text(_MACHINES_YAML, encoding="utf-8")

    module_yaml = _write_fake_packaged_module(tmp_path / "fleet-manager-pkg")
    monkeypatch.setattr(driver, "_fleet_manager_module_path", lambda _drv: module_yaml)
    monkeypatch.setattr(_worktrees, "validate_context", lambda: None)

    calls: list[list[str]] = []
    result = driver.run(
        driver.Request(verb="setup", apply=False, cwd=state_repo),
        hostname="member-a",
        runner=_ok_planned_runner(calls),
        home=tmp_path / "home",
    )
    assert result["state"] == "planned"
    assert len(calls) == 1
    assert str(machines_path.resolve()) in calls[0]


@pytest.mark.parametrize("layout", ["harness-bound-state-root", "config-repo-direct"])
def test_setup_qualifies_real_packaged_gateway_ssh_driver_from_both_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    """Exercise real packaged ``fleet-manager:gateway-ssh`` discovery and planning."""
    fleet_src = Path(__file__).resolve().parents[3] / "fleet-manager" / "src"
    if not (fleet_src / "fleet_manager" / "gateway_ssh").is_dir():
        pytest.skip("fleet-manager package source not present in this test root")

    monkeypatch.syspath_prepend(str(fleet_src))
    existing_pp = os.environ.get("PYTHONPATH", "")
    pp = str(fleet_src) if not existing_pp else f"{fleet_src}{os.pathsep}{existing_pp}"
    monkeypatch.setenv("PYTHONPATH", pp)

    state_repo = tmp_path / "config-state-root"
    state_repo.mkdir()
    (state_repo / ".git").mkdir()
    domain_script = state_repo / "plan_gateway.py"
    domain_script.write_text(
        "import json\n"
        "print(json.dumps({'planned': True, 'domain': 'gateway-ssh'}))\n",
        encoding="utf-8",
    )
    (state_repo / "machines.yaml").write_text(
        "machines:\n"
        "  member-a:\n"
        "    hostname: member-a\n"
        "    ssh:\n"
        "      driver:\n"
        "        plugin: fleet-manager\n"
        "        module: gateway-ssh\n"
        "ssh_domains:\n"
        "  gateway-ssh:\n"
        "    members: [member-a]\n"
        "    setup:\n"
        "      apply: ['{python}', 'plan_gateway.py']\n"
        "      plan: ['{python}', 'plan_gateway.py']\n",
        encoding="utf-8",
    )

    if layout == "harness-bound-state-root":
        caller_cwd = tmp_path / "harness-checkout"
        caller_cwd.mkdir()
        (caller_cwd / ".git").mkdir()
        monkeypatch.setattr(_worktrees, "validate_context", lambda: None)

        def _state_root(cwd: Path, _own: Any) -> tuple[Path | None, str]:
            return (state_repo, "bound") if cwd == caller_cwd.resolve() else (None, "unbound")

        monkeypatch.setattr(_worktrees, "state_root", _state_root)
    else:
        caller_cwd = state_repo
        monkeypatch.setattr(_worktrees, "validate_context", lambda: None)

    result = driver.run(
        driver.Request(verb="setup", apply=False, cwd=caller_cwd),
        hostname="member-a",
        home=tmp_path / "home",
    )
    assert result["state"] == "planned"
    assert "gateway-ssh" in result["detail"]
