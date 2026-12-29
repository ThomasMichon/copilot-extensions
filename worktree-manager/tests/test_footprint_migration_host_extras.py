"""Regression tests for preserving agent-index host extras across footprint migration."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import (
    footprint_migration as migration,
    footprint_migration_lifecycle as lifecycle,
    footprint_migration_receivers as receivers,
    footprint_migration_state as states,
    runtime_source_prepare as prepare,
)
from worktree_manager.runtime_source import ResolvedSource
from worktree_manager.runtime_source_config import RuntimeSource

from _footprint_migration_fixtures import write
from test_footprint_migration_receivers import (
    FakeFootprints,
    World,
    install_launcher,
    reasons,
)

INDEX_APPS = {
    "worktree-manager": ("0.16.0", ("worktree-manager",)),
    "agent-index": ("0.12.18", ("agent-index",)),
}


def test_plan_refuses_legacy_chat_without_a_supported_host_migration(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed_legacy_index(home)
    write(home / ".agent-chat-service" / "current-version", "0.12.0\n")
    install_launcher(home, "agent-chat-service", "legacy chat\n")
    footprint = tmp_path / "footprint"
    footprint.mkdir()
    world = World(home)
    apps = {**INDEX_APPS, "agent-chat-service": ("0.12.0", ("agent-chat-service",))}

    report = migration.plan(
        home, world.steps(FakeFootprints(home, apps), footprint), enumerator=world.enumerate,
    )

    assert not report["ready"]
    refusal = next(item for item in report["refusals"] if item["reason"] == "stage-chat-host-unqualified")
    assert refusal["apps"] == ["agent-chat-service"]
    assert world.verbs == []


def test_stage_rechecks_chat_before_preparing_applications(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed_legacy_index(home)
    world = World(home)
    steps = world.steps(FakeFootprints(home, INDEX_APPS))
    context = migration.Context(
        migration_id="fixture", direction=migration.FORWARD, home=home, state=states.build_map(home),
    )
    write(home / ".agent-chat-service" / "current-version", "0.12.0\n")

    with pytest.raises(receivers.StepFailed, match="separately qualified"):
        steps.stage(context)

    assert steps.footprint is None
    assert world.verbs == []


def test_plan_reports_required_index_extras_without_staging(tmp_path: Path) -> None:
    home = tmp_path / "home"
    slot = _seed_legacy_index(home)
    world = World(home)
    footprint = tmp_path / "footprint"
    footprint.mkdir()
    steps = world.steps(FakeFootprints(home, INDEX_APPS), footprint)
    assert migration.plan(home, steps, enumerator=world.enumerate)["requiredApplicationExtras"] == {}

    write(slot / "server" / "bin" / "python", "")
    report = migration.plan(home, steps, enumerator=world.enumerate)

    assert report["requiredApplicationExtras"] == {"agent-index": ["server", "store"]}
    assert world.verbs == []


def _seed_legacy_index(home: Path, version: str = "0.12.18") -> Path:
    write(home / ".worktree-manager" / "current-version", "0.16.0\n")
    write(home / ".agent-index" / "current-version", f"{version}\n")
    install_launcher(home, "worktree-manager", "legacy worktree-manager\n")
    install_launcher(home, "agent-index", "legacy agent-index\n")
    slot = home / ".agent-index" / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    return slot


def _write_staged_declaration(footprint: Path, app: str, extras: list[str]) -> None:
    write(
        footprint / "apps" / app / "application.json",
        json.dumps({
            "schema": "copilot-extensions.application",
            "version": 1,
            "name": app,
            "construction": {"runtime_version": "0.12.18", "extras": extras},
        }),
    )


@pytest.mark.parametrize(
    "relative",
    [
        ("server", "Scripts", "python.exe"),
        ("server", "bin", "python"),
        ("server", "bin", "python3"),
    ],
)
def test_index_host_detected_from_legacy_sibling_server_venv(
    tmp_path: Path, relative: tuple[str, ...],
) -> None:
    slot = _seed_legacy_index(tmp_path)
    write(slot / Path(*relative), "")

    assert lifecycle.index_host_installed(tmp_path) is True
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {
        "agent-index": ("server", "store"),
    }


@pytest.mark.parametrize(
    "site_rel",
    [
        ("Lib", "site-packages"),
        ("lib", "python3.11", "site-packages"),
    ],
)
def test_index_host_detected_from_complete_slot_site_packages(
    tmp_path: Path, site_rel: tuple[str, ...],
) -> None:
    slot = _seed_legacy_index(tmp_path)
    site = slot / Path(*site_rel)
    for pkg in ("fastapi", "uvicorn", "numpy", "pyarrow", "lancedb"):
        (site / pkg).mkdir(parents=True, exist_ok=True)

    assert lifecycle.index_host_installed(tmp_path) is True
    assert lifecycle.footprint_extras(tmp_path, ("agent-index",)) == {
        "agent-index": ("server", "store"),
    }


def test_index_host_detected_from_config_yaml_role_or_running_service(tmp_path: Path) -> None:
    _seed_legacy_index(tmp_path)
    assert lifecycle.index_host_installed(tmp_path) is False
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {}

    # A running daemon demands host extras even without a legacy role file.
    assert lifecycle.footprint_extras(
        tmp_path, ("worktree-manager", "agent-index"), running_apps=("agent-index",),
    ) == {"agent-index": ("server", "store")}

    write(tmp_path / ".agent-index" / "config.yaml", "role: host\n")
    assert lifecycle.index_host_installed(tmp_path) is True
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {
        "agent-index": ("server", "store"),
    }


def test_config_role_takes_precedence_over_engine_regardless_of_file_order(
    tmp_path: Path,
) -> None:
    _seed_legacy_index(tmp_path)
    config = tmp_path / ".agent-index" / "config.yaml"

    write(config, "engine: host\nrole: client\n")
    assert lifecycle.index_host_installed(tmp_path) is False
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {}

    write(config, "engine: client\nrole: host\n")
    assert lifecycle.index_host_installed(tmp_path) is True
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {
        "agent-index": ("server", "store"),
    }

    # Malformed YAML still prefers role over engine via line fallback.
    write(config, "bad: [unterminated\nengine: host\nrole: client\n")
    assert lifecycle.index_host_installed(tmp_path) is False
    write(config, "bad: [unterminated\nengine: client\nrole: host\n")
    assert lifecycle.index_host_installed(tmp_path) is True


def test_client_only_index_does_not_request_host_extras(tmp_path: Path) -> None:
    slot = _seed_legacy_index(tmp_path)
    write(tmp_path / ".agent-index" / "config.yaml", "role: client\n")
    # Partial packages (missing lancedb) do not make a slot a host.
    (slot / "Lib" / "site-packages" / "fastapi").mkdir(parents=True)

    assert lifecycle.index_host_installed(tmp_path) is False
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager", "agent-index")) == {}
    # Absent agent-index never requests extras even if host files exist.
    write(slot / "server" / "Scripts" / "python.exe", "")
    assert lifecycle.footprint_extras(tmp_path, ("worktree-manager",)) == {}


def test_traversal_current_version_is_ignored(tmp_path: Path) -> None:
    write(tmp_path / ".agent-index" / "current-version", "../escape\n")
    write(tmp_path / ".agent-index" / "escape" / "server" / "bin" / "python", "")

    assert lifecycle.index_host_installed(tmp_path) is False


def test_plan_refuses_staged_client_only_agent_index_on_a_host(tmp_path: Path) -> None:
    home = tmp_path / "home"
    slot = _seed_legacy_index(home)
    write(slot / "server" / "Scripts" / "python.exe", "")
    footprint = tmp_path / "footprint"
    _write_staged_declaration(footprint, "agent-index", [])

    world = World(home)
    steps = world.steps(FakeFootprints(home, INDEX_APPS), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)
    refusal = next(r for r in report["refusals"] if r["reason"] == "staged-extras-missing")
    assert refusal["apps"] == {"agent-index": ["server", "store"]}

    _write_staged_declaration(footprint, "agent-index", ["server", "store"])
    report = migration.plan(home, steps, enumerator=world.enumerate)
    assert "staged-extras-missing" not in reasons(report)


def test_plan_allows_staged_client_only_agent_index_on_client_machine(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed_legacy_index(home)
    write(home / ".agent-index" / "config.yaml", "role: client\n")
    footprint = tmp_path / "footprint"
    _write_staged_declaration(footprint, "agent-index", [])

    world = World(home)
    steps = world.steps(FakeFootprints(home, INDEX_APPS), footprint)

    report = migration.plan(home, steps, enumerator=world.enumerate)
    assert "staged-extras-missing" not in reasons(report)


def test_prepare_footprint_forwards_application_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_dir = tmp_path / "tools"
    tool = write(tool_dir / "local_install_source.py", "")
    write(tool_dir / "application_footprint.py", "")
    output = tmp_path / "out"
    exported = output / "footprint"

    commands: list[list[str]] = []

    class _FakeEngine:
        @staticmethod
        def _native_retained_path(path: Path) -> str:
            return str(path)

        @staticmethod
        def run_owned(command: list[str], **_kwargs: Any) -> SimpleNamespace:
            commands.append(command)
            exported.mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"footprint": str(exported)}), stderr="")

    monkeypatch.setattr(prepare, "_runtime_installer", lambda: SimpleNamespace(engine=_FakeEngine()))
    monkeypatch.setattr(prepare, "_ensure_private_parent", lambda *_a, **_kw: None)
    resolved = ResolvedSource(
        selection=RuntimeSource(
            "dev", repo="https://example.invalid/repo.git", allow_dev=True,
        ),
        checkout=tmp_path / "checkout",
        commit="a" * 40,
        tree="c" * 40,
        branch_tip="d" * 40,
        main_head="b" * 40,
    )

    result = prepare.prepare_footprint(
        tool, resolved, output,
        deadline=time.monotonic() + 60,
        applications=("worktree-manager", "agent-index"),
        extras={"agent-index": ("server", "store")},
    )
    assert result == exported
    assert len(commands) == 1
    cmd = commands[0]
    idx = cmd.index("--application-extras")
    assert json.loads(cmd[idx + 1]) == {"agent-index": ["server", "store"]}

    with pytest.raises(ValueError, match="selected components"):
        prepare.prepare_footprint(
            tool, resolved, output,
            deadline=time.monotonic() + 60,
            applications=("worktree-manager",),
            extras={"agent-index": ("server", "store")},
        )


def test_prepare_local_footprint_forwards_index_host_flag_and_rejects_unknown_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_dir = tmp_path / "tools"
    tool = write(tool_dir / "local_install_source.py", "")
    write(tool_dir / "bootstrap_manager_release.py", "")
    output = tmp_path / "out"
    exported = output / "footprint"

    commands: list[list[str]] = []

    class _FakeEngine:
        @staticmethod
        def _native_retained_path(path: Path) -> str:
            return str(path)

        @staticmethod
        def run_owned(command: list[str], **_kwargs: Any) -> SimpleNamespace:
            commands.append(command)
            exported.mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout=f"{exported}\n", stderr="")

    monkeypatch.setattr(prepare, "_runtime_installer", lambda: SimpleNamespace(engine=_FakeEngine()))
    monkeypatch.setattr(prepare, "_ensure_private_parent", lambda *_a, **_kw: None)

    result = prepare.prepare_local_footprint(
        tool, tmp_path / "promoted", output,
        commit="a" * 40, deadline=time.monotonic() + 60,
        applications=("worktree-manager", "agent-index"),
        extras={"agent-index": ("server", "store")},
    )
    assert result == exported
    assert "--index-host" in commands[0]

    with pytest.raises(ValueError, match="does not support extras"):
        prepare.prepare_local_footprint(
            tool, tmp_path / "promoted", output,
            commit="a" * 40, deadline=time.monotonic() + 60,
            applications=("worktree-manager", "agent-index"),
            extras={"agent-index": ("server",)},
        )


def test_real_footprints_produce_passes_index_host_extras_when_legacy_host_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    slot = _seed_legacy_index(home)
    write(slot / "server" / "Scripts" / "python.exe", "")
    output = tmp_path / "output"
    captured: list[dict[str, Any]] = []

    from contextlib import contextmanager
    from worktree_manager import (
        promoted_footprint,
        runtime_application_update,
        runtime_source,
        source_config,
        update_auth,
    )

    @contextmanager
    def _fake_acquire(*_args: Any, **_kwargs: Any) -> Any:
        yield ResolvedSource(
            selection=RuntimeSource(
                "dev", repo="https://example.invalid/repo.git", allow_dev=True,
            ),
            checkout=tmp_path / "checkout",
            commit="a" * 40,
            tree="c" * 40,
            branch_tip="d" * 40,
            main_head="b" * 40,
        )

    @contextmanager
    def _fake_root(*_args: Any, **_kwargs: Any) -> Any:
        yield tmp_path / "acq"

    @contextmanager
    def _no_override(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(prepare, "resolve_leased_promoted_override", _no_override)
    monkeypatch.setenv(promoted_footprint.OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.setattr(promoted_footprint, "validate_promoted_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(source_config, "resolved_repo", lambda _m: "https://example.invalid/repo.git")
    monkeypatch.setattr(source_config, "resolved_ref", lambda _m: "main")
    monkeypatch.setattr(update_auth, "environment", lambda *_a, **_kw: {})
    monkeypatch.setattr(prepare, "preparer", lambda: tmp_path / "local_install_source.py")
    monkeypatch.setattr(runtime_source, "acquire", _fake_acquire)
    monkeypatch.setattr(runtime_application_update, "_acquisition_root", _fake_root)

    def _fake_prepare(_tool: Path, _resolved: ResolvedSource, out: Path, **kw: Any) -> Path:
        captured.append(kw)
        return out

    monkeypatch.setattr(prepare, "prepare_footprint", _fake_prepare)

    receivers.RealFootprints(repo="https://example.invalid/repo.git", ref="main").produce(
        home, output, time.monotonic() + 60,
    )
    assert captured == [{
        "deadline": captured[0]["deadline"],
        "environment": {},
        "applications": ("worktree-manager", "agent-index"),
        "extras": {"agent-index": ("server", "store")},
    }]


def test_running_host_only_evidence_flows_from_stage_into_produce_and_local_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running agent-index without legacy host packages or role file still produces host extras."""
    from collections.abc import Sequence
    from contextlib import contextmanager
    from worktree_manager import (
        footprint_migration_processes as processes,
        footprint_migration_state as states,
    )

    home = tmp_path / "home"
    _seed_legacy_index(home)
    assert lifecycle.index_host_installed(home) is False

    # 1. Stage passes running_apps from context.holders into Footprints.produce(),
    #    so a producer honoring running_apps passes staged-extras validation cleanly.
    seen_running: list[tuple[str, ...]] = []

    class _RunningAwareFootprints(FakeFootprints):
        def produce(
            self, target_home: Path, output: Path, deadline: float, *,
            running_apps: Sequence[str] = (),
        ) -> Path:
            seen_running.append(tuple(running_apps))
            extras = lifecycle.footprint_extras(
                target_home, ("worktree-manager", "agent-index"), running_apps=running_apps,
            )
            _write_staged_declaration(output, "agent-index", list(extras.get("agent-index", ())))
            return super().produce(target_home, output, deadline, running_apps=running_apps)

    world = World(home)
    steps = world.steps(_RunningAwareFootprints(home, INDEX_APPS))
    external_daemon = processes.ProcessInfo(
        pid=90001, parent=1,
        exe=str(tmp_path / "external-python" / "python.exe"),
        cmdline=(
            f'"{tmp_path / "external-python" / "python.exe"}" -I -B -X utf8 '
            f"-m agent_index start --host 127.0.0.1 --port 8765 --passive"
        ),
    )
    context = migration.Context(
        migration_id="mig-running-host",
        direction=migration.FORWARD,
        home=home,
        state=states.build_map(home),
        holders=(external_daemon,),
    )
    staged = steps.stage(context)
    assert staged["status"] == "staged"
    assert seen_running == [("agent-index",)]

    # 2. RealFootprints.produce(..., running_apps=("agent-index",)) also forwards host extras
    #    on the local-promotion preparation path.
    local_captured: list[dict[str, Any]] = []

    @contextmanager
    def _fake_override(*_args: Any, **_kwargs: Any) -> Any:
        yield (
            tmp_path / "promoted",
            {"kind": "local-promotion", "manifest": {"source_commit": "a" * 40}},
            tmp_path / "leased",
        )

    def _fake_local_prepare(_tool: Path, _folder: Path, out: Path, **kw: Any) -> Path:
        local_captured.append(kw)
        return out

    monkeypatch.setattr(prepare, "resolve_leased_promoted_override", _fake_override)
    monkeypatch.setattr(prepare, "preparer", lambda: tmp_path / "local_install_source.py")
    monkeypatch.setattr(prepare, "prepare_local_footprint", _fake_local_prepare)

    receivers.RealFootprints().produce(
        home, tmp_path / "local-output", time.monotonic() + 60,
        running_apps=("agent-index",),
    )
    assert local_captured == [{
        "commit": "a" * 40,
        "deadline": local_captured[0]["deadline"],
        "applications": ("worktree-manager", "agent-index"),
        "extras": {"agent-index": ("server", "store")},
    }]
