"""Registered supplementary installables never reach the legacy service installer."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import services as svc
from agent_worktrees import services_cli

_REGISTRATION = (
    "name: example\ntype: tool\ndeployments:\n  testenv:\n    type: full\n"
    "extensions:\n  installable:\n    version: 1\n    project: example\n    commands: [example]\n"
)


@pytest.fixture
def registered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    service = tmp_path / "services" / "example"
    service.mkdir(parents=True)
    (service / "service.yaml").write_text(_REGISTRATION, encoding="utf-8")
    (service / "install.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
    config = SimpleNamespace(
        machine="testenv", platform="linux", default_repo=SimpleNamespace(service_paths=["services/*/service.yaml"]),
    )

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("legacy installer invoked")

    module = "agent_worktrees.services_cli"
    monkeypatch.setattr(f"{module}.worktree_identity._find_repo_dir", lambda: tmp_path)
    monkeypatch.setattr(f"{module}.cfg.load_config", lambda: config)
    monkeypatch.setattr(f"{module}._resolve_service_source", lambda repo, config, deploy: repo)
    monkeypatch.setattr(f"{module}._resolve_environment", lambda config: "testenv")
    monkeypatch.setattr(f"{module}._service_is_installed", lambda service: False)
    monkeypatch.setattr(f"{module}.subprocess.run", refuse)
    return tmp_path


def test_registration_is_parsed_as_installable(registered: Path) -> None:
    info = svc._parse_service_yaml(Path("services/example/service.yaml"), registered, "testenv")
    assert info is not None and info.installable is True


@pytest.mark.parametrize("argv", [["example", "install"], ["example", "update"], ["--all", "install", "--force"]])
def test_deploy_actions_refuse(registered: Path, argv: list[str]) -> None:
    expected = 0 if argv[0] == "--all" else 1
    assert services_cli.cmd_services_dispatch(argv) == expected
