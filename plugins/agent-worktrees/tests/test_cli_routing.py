"""Tests for CLI-mode routing: --project flag and unrouted help."""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import sys
import tempfile
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NoReturn, Protocol, TypeVar, TypedDict

import pytest

from agent_procutil import owned_process
from agent_worktrees import __main__ as m
from agent_worktrees import claimant, installer
from agent_worktrees import config as cfg
from agent_worktrees import front_door_cli as _fdc
from agent_worktrees import manager_launch_cli as _mlc
from agent_worktrees import related_cli
from agent_worktrees import repos


class _Run(Protocol):
    def __call__(self, cmd: list[str], **options: object) -> subprocess.CompletedProcess[str]: ...


_Value = TypeVar("_Value")


def _record(record: dict[str, _Value], *, result: int = 0, **fields: _Value) -> int:
    record.update(fields)
    return result


def _append(record: list[_Value], value: _Value) -> int:
    record.append(value)
    return 0


class _ProcessCapture(TypedDict, total=False):
    cmd: list[str]
    argv: list[str]
    env: dict[str, str]
    cwd: object


def _environment(options: Mapping[str, object]) -> dict[str, str]:
    raw = options["env"]
    assert isinstance(raw, dict)
    result: dict[str, str] = {}
    for key, value in raw.items():
        assert isinstance(key, str) and isinstance(value, str)
        result[key] = value
    return result

# Captured at collection time, before any per-test fixture (including this
# file's autouse "assume interactive" guard) can monkeypatch the module
# attribute -- the two predicate tests below exercise this real
# implementation directly rather than whatever the fixture has substituted.
_REAL_IS_NONINTERACTIVE_INVOCATION = m._is_noninteractive_invocation


def _provider_registry_dir(tmp_path: Path) -> Path:
    return tmp_path / ".agent-worktrees" / "control-plane-providers.d"


def _register_provider(
    tmp_path: Path,
    *,
    provider: str = "worktree-manager",
    command: list[str] | None = None,
    minimum_version: str = "0.1.0-dev21",
) -> tuple[str, ...]:
    registry = _provider_registry_dir(tmp_path)
    registry.mkdir(parents=True, exist_ok=True)
    command = command or [f"/usr/bin/{provider}"]
    (registry / f"{provider}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "provider": provider,
                "description": provider,
                "command": command,
                "minimum_version": minimum_version,
                "provider_root": str(tmp_path / provider),
            }
        ),
        encoding="utf-8",
    )
    return tuple(command)


def test_extract_project_flag_space() -> None:
    rest, proj = m._extract_project_flag(["--project", "foo", "list"])
    assert proj == "foo"
    assert rest == ["list"]


def test_resolve_new_accepts_owner_ref() -> None:
    # resource-obligation-settlement 3c: `resolve --new --owner-ref` stamps the
    # bridge/child worktree's owner_ref so its finalize settles the owner's claim
    # (parity with `create --owner-ref`).
    args = m.build_parser().parse_args(
        ["resolve", "--json", "--new", "--owner-ref", "mach/proj/wt-caller"])
    assert args.owner_ref == "mach/proj/wt-caller"


def test_resolve_owner_ref_defaults_none() -> None:
    args = m.build_parser().parse_args(["resolve", "--json", "--new"])
    assert getattr(args, "owner_ref", "MISSING") is None


@pytest.mark.parametrize(
    ("argv", "positional_id", "flagged_id"),
    [
        (["finalize", "wt-positional"], "wt-positional", None),
        (["finalize", "--worktree-id", "wt-flagged"], None, "wt-flagged"),
    ],
)
def test_finalize_accepts_positional_and_explicit_worktree_id(
    argv: list[str], positional_id: str | None, flagged_id: str | None,
) -> None:
    args = m.build_parser().parse_args(argv)

    assert args.worktree_id == positional_id
    assert args.worktree_id_flag == flagged_id


def test_finalize_rejects_conflicting_worktree_ids(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda _path=None: object())
    args = argparse.Namespace(
        config=None,
        json=False,
        worktree_id="wt-positional",
        worktree_id_flag="wt-flagged",
    )

    assert m.cmd_finalize(args) == 2
    assert "Conflicting worktree IDs" in capsys.readouterr().out


def test_get_pr_keys_registered() -> None:
    assert "pr-enabled" in getattr(m, "_GET_KEYS")
    assert "pr-provider" in getattr(m, "_GET_KEYS")


def test_get_lease_origin_key_registered() -> None:
    assert "lease-origin" in getattr(m, "_GET_KEYS")


def test_resolve_lease_origin_returns_store_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import lease_config

    monkeypatch.setattr(
        lease_config, "load_lease_settings",
        lambda *a, **k: lease_config.LeaseSettings(origin="https://store/x.git"),
    )
    assert m._resolve_lease_origin() == "https://store/x.git"


def test_resolve_lease_origin_guards_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import lease_config

    def _boom(*a: object, **k: object) -> NoReturn:
        raise lease_config.ConfigError("no origin")

    monkeypatch.setattr(lease_config, "load_lease_settings", _boom)
    assert m._resolve_lease_origin() == ""


def test_get_lease_origin_value(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from agent_worktrees import config as cfg

    cfg.set_active_project("ext")
    conf = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(anchor="/a", worktree_root="/w")},
    )
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: conf)
    monkeypatch.setattr(m, "_resolve_lease_origin", lambda: "https://store/x.git")

    rc = m.cmd_get(argparse.Namespace(key="lease-origin"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "https://store/x.git"


def test_get_pr_keys_values(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from agent_worktrees import config as cfg

    # cmd_get resolves cfg.project_dir(), which requires an active project;
    # pin it in-process so the test does not depend on the ambient environment.
    cfg.set_active_project("ext")

    conf = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w",
            pr=cfg.PRConfig(enabled=True, provider="gitea"),
        )},
    )
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: conf)

    rc = m.cmd_get(argparse.Namespace(key="pr-enabled"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "true"

    rc = m.cmd_get(argparse.Namespace(key="pr-provider"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "gitea"


def test_extract_project_flag_equals() -> None:
    rest, proj = m._extract_project_flag(["--project=bar", "worktree", "create"])
    assert proj == "bar"
    assert rest == ["worktree", "create"]


def test_extract_project_flag_short() -> None:
    rest, proj = m._extract_project_flag(["-p", "baz", "status", "wt-1"])
    assert proj == "baz"
    assert rest == ["status", "wt-1"]


def test_extract_project_flag_absent() -> None:
    rest, proj = m._extract_project_flag(["list", "--json"])
    assert proj is None
    assert rest == ["list", "--json"]


def test_extract_project_flag_only_first_consumed() -> None:
    rest, proj = m._extract_project_flag(["--project", "a", "--project", "b"])
    assert proj == "a"
    assert rest == ["--project", "b"]


def test_extract_project_flag_trailing_value_missing() -> None:
    rest, proj = m._extract_project_flag(["--project"])
    assert proj is None
    assert rest == []


def test_bare_no_project_uses_install_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(installer, "read_projects_registry", lambda: {"projects": {}})
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    seen: dict[str, str | None] = {}
    monkeypatch.setattr(
        m,
        "cmd_manager_install_trigger",
        lambda project: _record(seen, project=project),
    )
    rc = m.main([])
    assert rc == 0
    assert seen == {"project": None}


def test_project_requiring_command_no_project_routes_to_help(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(installer, "read_projects_registry", lambda: {"projects": {}})
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    rc = m.main(["list"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Could not resolve a project for 'list'" in err


def test_related_dispatch_activates_project_context_from_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg.set_active_project(None)
    seen: dict[str, str | None] = {}

    def fake_resolve(project: str | None) -> tuple[str, None]:
        seen["project_override"] = project
        return "demo", None

    def fake_sources(anchor: str) -> list[str]:
        seen["active_project"] = cfg.active_project()
        seen["anchor"] = anchor
        return [anchor]

    monkeypatch.setattr(m, "_resolve_active_project", fake_resolve)
    monkeypatch.setattr(related_cli, "_related_anchor", lambda _rest: "/repo")
    monkeypatch.setattr(related_cli, "_related_config_source_anchors", fake_sources)

    try:
        assert m.cmd_related_dispatch(["list", "--json"]) == 0
        assert seen == {
            "project_override": None,
            "active_project": "demo",
            "anchor": "/repo",
        }
    finally:
        cfg.set_active_project(None)


def test_related_dispatch_can_require_managed_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg.set_active_project(None)
    monkeypatch.setattr(m, "_resolve_active_project", lambda _project: (None, None))
    monkeypatch.setattr(
        m,
        "_related_anchor",
        lambda _rest: pytest.fail("unmanaged lookup must stop before reading"),
    )

    assert m.cmd_related_dispatch(["list", "--json", "--require-managed"]) == 1
    assert "not an adopted agent-worktrees project" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["reconcile-binstubs"], "reconcile-binstubs"),
        (["register-project-entry", "demo"], "register-project-entry"),
    ],
)
def test_installer_registry_commands_run_without_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], command: str,
) -> None:
    cfg.set_active_project(None)
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        m,
        "_git_toplevel",
        lambda _path: pytest.fail("installer command tried to resolve project context"),
    )
    called: list[argparse.Namespace] = []
    monkeypatch.setitem(m.COMMAND_MAP, command, lambda args: _append(called, args))

    assert m.main(argv) == 0
    assert len(called) == 1


def test_project_routing_facade_exports_the_actual_decision() -> None:
    from agent_worktrees import project_routing

    assert getattr(_fdc, "_NO_PROJECT_COMMANDS") is project_routing._NO_PROJECT_COMMANDS
    assert getattr(_fdc, "_is_no_project_invocation") is project_routing._is_no_project_invocation
    assert m._is_no_project_invocation is project_routing._is_no_project_invocation


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("operation", ["--peek", "--apply"])
def test_reconcile_explicit_repo_reaches_real_front_door_from_neutral_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inline: bool, operation: str,
) -> None:
    cfg.set_active_project(None)
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        m, "_resolve_active_project",
        lambda _project: pytest.fail("explicit repo tried to resolve a CWD project"),
    )
    calls: list[argparse.Namespace] = []
    monkeypatch.setitem(
        m.COMMAND_MAP, "reconcile-plugins", lambda args: _append(calls, args),
    )
    repo = str(tmp_path / "selected-repo")
    selector = [f"--repo={repo}"] if inline else ["--repo", repo]
    assert m.main(["reconcile-plugins", *selector, operation]) == 0
    assert len(calls) == 1
    assert calls[0].repo == repo
    assert getattr(calls[0], operation.removeprefix("--")) is True


def test_reconcile_without_repo_keeps_normal_project_routing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg.set_active_project(None)
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda _project: (None, None))
    monkeypatch.setitem(
        m.COMMAND_MAP, "reconcile-plugins",
        lambda _args: pytest.fail("unscoped reconcile reached handler without a project"),
    )
    assert m.main(["reconcile-plugins", "--peek"]) == 1
    assert "Could not resolve a project" in capsys.readouterr().err


def test_project_flag_bare_invocation_uses_install_trigger_without_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    called: dict[str, str | None] = {}
    monkeypatch.setattr(
        m,
        "cmd_manager_install_trigger",
        lambda project: _record(called, project=project),
    )
    rc = m.main(["--project", "demo"])
    assert rc == 0
    assert called == {"project": "demo"}
    assert cfg.active_project() == "demo"
    import os
    # identity is threaded in-process, never round-tripped through the env
    assert "WORKTREE_PROJECT" not in os.environ


def test_project_flag_preserves_invocation_context_before_chdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import update_driver_cli

    invocation = tmp_path / "invocation"
    anchor = tmp_path / "anchor"
    settings = invocation / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    anchor.mkdir()
    monkeypatch.chdir(invocation)
    monkeypatch.setattr(m, "_guard_project_scope", lambda *_args: None)
    monkeypatch.setattr(
        m, "_resolve_active_project", lambda _project: ("demo", str(anchor))
    )
    monkeypatch.setattr(m, "_cwd_is_inside_project", lambda _anchor: False)
    contexts: list[Path | None] = []
    monkeypatch.setattr(
        update_driver_cli,
        "cmd_update_request",
        lambda _args: _append(contexts, m._invocation_update_context()),
    )

    assert m.main(["--project", "demo", "update", "--no-manager"]) == 0
    assert Path.cwd() == anchor
    assert contexts == [invocation]


# ── `<repo> <slug>` command-surface router ───────────────────────────────────


def test_core_slugs_no_subcommand_collision() -> None:
    """A leading core slug must be a plugin namespace, never a worktrees verb --
    otherwise the router would shadow (or be shadowed by) a real subcommand."""
    import argparse

    parser = m.build_parser()
    subs = [a for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)]
    names = set(subs[0].choices) if subs else set()
    assert names, "expected registered subcommands"
    collisions = m._CORE_SLUGS & names
    assert not collisions, f"core slug(s) collide with subcommands: {collisions}"


def test_router_dispatches_bridge_project_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "bridge", "send", "cloud1", "hi"])
    assert rc == 0
    assert captured == {"slug": "bridge", "project": "demo",
                        "rest": ["send", "cloud1", "hi"]}


def test_router_bridge_cwd_addressed_forwards_no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    # Bare `agent-worktrees bridge …` (cwd-addressed): no --project injected.
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["bridge", "sessions"])
    assert rc == 0
    assert captured == {"slug": "bridge", "project": None, "rest": ["sessions"]}


def test_router_worktrees_folds_back_to_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """`worktrees` strips + continues (== the bare `<repo> <verb>` alias); it
    must never dispatch to a sibling plugin."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("worktrees must not route to a sibling")),
    )
    called: dict[str, str | None] = {}
    monkeypatch.setattr(
        m,
        "cmd_manager_install_trigger",
        lambda project: _record(called, project=project),
    )
    # `--project demo worktrees` strips to a bare launch, exactly like
    # `--project demo` with no subcommand.
    rc = m.main(["--project", "demo", "worktrees"])
    assert rc == 0
    assert called == {"project": "demo"}


def test_router_dispatches_codespaces_project_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "codespaces", "list"])
    assert rc == 0
    assert captured == {"slug": "codespaces", "project": "demo",
                        "rest": ["list"]}


def test_route_to_sibling_marks_routed_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # When --project is injected, the child env carries the routed marker so the
    # sibling can distinguish a router-injected --project from an explicit one
    # (#1080). Forwarded argv still carries --project for the plugin to consume.
    import subprocess as _sp

    stub = tmp_path / "agent-bridge.cmd"
    stub.write_text("", encoding="utf-8")
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    seen: _ProcessCapture = {}

    class _R:
        returncode = 0

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> _R:
        seen["cmd"] = cmd
        seen["env"] = _environment(kw)
        return _R()

    monkeypatch.setattr(_sp, "run", _fake_run)
    rc = m._route_to_sibling_plugin("bridge", "demo", ["agents"])
    assert rc == 0
    assert seen["env"].get("AGENT_WORKTREES_PROJECT_ROUTED") == "1"
    assert "--project" in seen["cmd"] and "demo" in seen["cmd"]


def test_route_to_sibling_no_project_clears_stale_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A cwd-addressed route (no --project) must NOT set the routed marker, AND
    # must clear a stale/exported one from the parent env so the child never
    # treats a user's explicit --project (in rest) as routed (#1080 review).
    import subprocess as _sp

    stub = tmp_path / "agent-bridge.cmd"
    stub.write_text("", encoding="utf-8")
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    monkeypatch.setenv("AGENT_WORKTREES_PROJECT_ROUTED", "1")  # stale/exported
    seen: _ProcessCapture = {}

    class _R:
        returncode = 0

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> _R:
        seen["env"] = _environment(kw)
        return _R()

    monkeypatch.setattr(_sp, "run", _fake_run)
    rc = m._route_to_sibling_plugin("bridge", None, ["--project", "x", "sessions"])
    assert rc == 0
    assert "AGENT_WORKTREES_PROJECT_ROUTED" not in (seen["env"] or {})


def test_canonical_slug_tolerates_pluralization() -> None:
    assert m._canonical_slug("bridge") == "bridge"
    assert m._canonical_slug("codespaces") == "codespaces"
    assert m._canonical_slug("codespace") == "codespaces"   # singular -> plural
    assert m._canonical_slug("worktree") == "worktrees"     # singular -> plural
    assert m._canonical_slug("worktrees") == "worktrees"
    assert m._canonical_slug("bogusplugin") is None


def test_router_singular_slug_alias_routes_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    """`<repo> codespace …` (singular) routes to the canonical `codespaces`
    plugin, with --project preserved."""
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "codespace", "list"])
    assert rc == 0
    assert captured == {"slug": "codespaces", "project": "demo",
                        "rest": ["list"]}


def test_router_worktree_singular_folds_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """`<repo> worktree …` (singular) folds back into this binstub, same as
    `worktrees`."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("worktree(s) must not route to a sibling")),
    )
    called: dict[str, str | None] = {}
    monkeypatch.setattr(
        m,
        "cmd_manager_install_trigger",
        lambda project: _record(called, project=project),
    )
    rc = m.main(["--project", "demo", "worktree"])
    assert rc == 0
    assert called == {"project": "demo"}


def test_router_non_project_slug_omits_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """A routable slug that does NOT consume --project (e.g. mcp) routes as a
    cwd-preserving alias -- the router never forwards --project to it, even when
    the caller passed one."""
    assert "mcp" in m._CORE_SLUGS
    assert "mcp" not in m._PROJECT_ARG_SLUGS
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "mcp", "list"])
    assert rc == 0
    assert captured == {"slug": "mcp", "project": None, "rest": ["list"]}


@pytest.mark.parametrize(
    "slug,verb", [("ssh", "mesh-status"), ("ssh", "setup"), ("ssh", "status")],
)
def test_router_project_chdir_verb_selects_checkout(monkeypatch: pytest.MonkeyPatch, slug: str, verb: str) -> None:
    """`<repo> ssh mesh-status` pins the child's cwd to the resolved project
    (#2426 candidate 2): agent-ssh's mesh-status/refresh-mesh otherwise
    silently resolve machines.yaml from the caller's raw cwd, ignoring the
    explicitly-named <repo> binstub. agent-ssh sits below agent-worktrees in
    the plugin-stack tier, so the router resolves+chdirs itself rather than
    forwarding --project for agent-ssh to resolve (which would be a forbidden
    upward call)."""
    assert m._PROJECT_CHDIR_VERBS["ssh"] == frozenset(
        {"mesh-status", "refresh-mesh", "setup", "status"}
    )
    assert "ssh" not in m._PROJECT_ARG_SLUGS
    import subprocess as _sp

    stub = Path(__file__)  # any existing file; _sibling_binstub is stubbed out
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: Path("/resolved/demo"))
    monkeypatch.setattr(m, "_caller_project_worktree", lambda anchor: None)
    seen: _ProcessCapture = {}

    class _R:
        returncode = 0

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> _R:
        seen["cmd"] = cmd
        seen["cwd"] = kw.get("cwd")
        seen["env"] = _environment(kw)
        return _R()

    monkeypatch.setattr(_sp, "run", _fake_run)
    rc = m._route_to_sibling_plugin(slug, "demo", [verb])
    assert rc == 0
    assert seen["cwd"] == str(Path("/resolved/demo"))
    assert "--project" not in seen["cmd"]  # chdir'd, not forwarded as a flag
    assert "AGENT_WORKTREES_PROJECT_ROUTED" not in (seen["env"] or {})


def test_router_ssh_setup_prefers_caller_worktree_and_propagates_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`<repo> ssh setup …` runs agent-ssh from the caller's own worktree when
    the caller is inside that project, forwards every argument untouched, and
    returns agent-ssh's exit code (2 = operator action required)."""
    import subprocess as _sp

    worktree = tmp_path / "worktree"
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: Path(__file__))
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: tmp_path / "anchor")
    monkeypatch.setattr(
        m, "_caller_project_worktree",
        lambda anchor: worktree if anchor == tmp_path / "anchor" else None,
    )
    seen: _ProcessCapture = {}

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> SimpleNamespace:
        seen["cmd"] = cmd
        seen["cwd"] = kw.get("cwd")
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(_sp, "run", _fake_run)
    args = ["setup", "--apply", "--interactive", "--machine", "workstation", "--json"]
    rc = m._route_to_sibling_plugin("ssh", "demo", args)
    assert rc == 2
    assert seen["cwd"] == str(worktree)
    assert seen["cmd"][-len(args):] == args
    assert "--project" not in seen["cmd"]


def test_router_missing_ssh_binstub_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: None)
    assert m._route_to_sibling_plugin("ssh", "demo", ["setup"]) == 1
    assert "agent-ssh" in capsys.readouterr().err


def test_caller_project_worktree_outside_project_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import invocation_project

    monkeypatch.setattr(invocation_project, "_cwd_is_inside_project", lambda anchor: False)
    assert _fdc._caller_project_worktree(Path("/anchor")) is None


def test_caller_project_worktree_inside_project_returns_toplevel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import invocation_project
    import subprocess as _sp

    monkeypatch.setattr(invocation_project, "_cwd_is_inside_project", lambda anchor: True)
    monkeypatch.setattr(
        _sp, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=f"{tmp_path}\n"),
    )
    assert _fdc._caller_project_worktree(Path("/anchor")) == tmp_path


@pytest.mark.parametrize(
    "slug,arguments",
    [("ssh", ["doctor", "--json"])],
)
def test_router_non_chdir_verb_stays_cwd_preserving(monkeypatch: pytest.MonkeyPatch, slug: str, arguments: list[str]) -> None:
    """A non-project `ssh` verb (e.g. `doctor`, `emit-profile`) must stay a
    plain cwd-preserving alias even when --project was supplied: it must not
    chdir (that would silently break a verb's own relative-path arguments,
    e.g. `emit-profile CONFIG --module MODULE`), must not fail closed on an
    unresolvable project (those verbs have no project concept at all), and
    must not forward --project (agent-ssh's own CLI never declared it)."""
    import subprocess as _sp

    stub = Path(__file__)
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)

    def _fail_resolve(project: str | None) -> NoReturn:
        raise AssertionError("must not resolve a project for a non-chdir verb")

    monkeypatch.setattr(m, "_resolve_project_checkout", _fail_resolve)
    seen: _ProcessCapture = {}

    class _R:
        returncode = 0

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> _R:
        seen["cmd"] = cmd
        seen["cwd"] = kw.get("cwd")
        seen["env"] = _environment(kw)
        return _R()

    monkeypatch.setattr(_sp, "run", _fake_run)
    rc = m._route_to_sibling_plugin(slug, "demo", arguments)
    assert rc == 0
    assert seen["cwd"] is None
    assert "--project" not in seen["cmd"]
    assert "AGENT_WORKTREES_PROJECT_ROUTED" not in (seen["env"] or {})


@pytest.mark.parametrize("slug,verb", [("ssh", "mesh-status"), ("vault", "unlock")])
def test_router_unresolvable_project_fails_closed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], slug: str, verb: str) -> None:
    """An unresolvable --project fails a matched chdir-verb's routed call
    closed instead of silently running agent-ssh against the caller's
    original cwd (the wrong-project behavior #2426 exists to prevent)."""
    stub = Path(__file__)
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: None)
    import subprocess as _sp

    def _fail_run(*a: object, **kw: object) -> NoReturn:
        raise AssertionError("subprocess.run must not be called when the "
                              "project can't be resolved")

    monkeypatch.setattr(_sp, "run", _fail_run)
    rc = m._route_to_sibling_plugin(slug, "nope", [verb])
    assert rc == 1
    assert "no checkout found" in capsys.readouterr().err


@pytest.mark.parametrize("slug,verb", [("ssh", "mesh-status"), ("vault", "unlock")])
def test_main_router_actually_threads_project_for_chdir_slug(monkeypatch: pytest.MonkeyPatch, slug: str, verb: str) -> None:
    """End-to-end through `m.main(...)`, not a direct `_route_to_sibling_plugin`
    call: a bare unit test on the helper alone previously missed a real bug
    where the router's `<repo> <slug>` dispatch only ever threaded `project`
    for `_PROJECT_ARG_SLUGS` members, so every real `<repo> ssh …` invocation
    reached `_route_to_sibling_plugin` with `project=None` and the chdir/
    fail-closed path never ran."""
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", slug, verb])
    assert rc == 0
    assert captured == {"slug": slug, "project": "demo", "rest": [verb]}


def test_app_footprint_sibling_binstub_discovers_shared_local_bin_and_sibling_app_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """On the application footprint, ``inst.local_bin()`` points at
    ``<suite>/apps/agent-worktrees/bin``; sibling commands like ``agent-vault``
    still resolve from ``<suite>/apps/agent-<slug>/bin`` or ``~/.local/bin``."""
    from agent_worktrees import app_footprint, config as aw_cfg

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    wt_root = suite / "apps" / "agent-worktrees"
    wt_bin = wt_root / "bin"
    shared_bin = home / ".local" / "bin"
    vault_app_bin = suite / "apps" / "agent-vault" / "bin"
    for directory in (wt_bin, shared_bin, vault_app_bin):
        directory.mkdir(parents=True)

    ext = ".ps1" if sys.platform == "win32" else ""
    shared_vault = shared_bin / f"agent-vault{ext}"
    shared_vault.write_text("# shared door\n", encoding="utf-8")
    shared_mcp = shared_bin / f"agent-mcp{ext}"
    shared_mcp.write_text("# shared mcp\n", encoding="utf-8")

    monkeypatch.setattr(aw_cfg, "_home", lambda: home)
    monkeypatch.setattr(app_footprint, "current", lambda: app_footprint.Layout(wt_root))

    # Shared ~/.local/bin door resolves when <suite>/apps/agent-vault/bin has no door yet.
    assert _fdc._sibling_binstub("vault") == shared_vault
    assert {"vault", "mcp"} <= _fdc._installed_sibling_slugs()

    # Sibling app's own bin/ takes precedence over ~/.local/bin when present.
    app_vault = vault_app_bin / f"agent-vault{ext}"
    app_vault.write_text("# app bin\n", encoding="utf-8")
    assert _fdc._sibling_binstub("vault") == app_vault


@pytest.mark.parametrize(
    "arguments",
    [["unlock"], ["which", "--json"], ["unseal", "example", "--in", "relative.sealed"]],
)
def test_vault_router_passes_native_context_without_rewriting_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]) -> None:
    import os
    import subprocess

    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setenv("AGENT_VAULT_CONFIG", "local.json")
    monkeypatch.setenv("AGENT_VAULT_WINDOWS_RUN_DIR", "winrun")
    monkeypatch.setenv("AGENT_VAULT_WINDOWS_MOUNT", "windows-mount")
    monkeypatch.setenv("AGENT_VAULT_CORE_RUN_DIR", "core-run")
    monkeypatch.setenv("AGENT_VAULT_KEK_DIR", "keks")
    monkeypatch.setenv("APPDATA", "appdata")
    monkeypatch.setenv("XDG_CONFIG_HOME", "xdg")
    monkeypatch.setenv("KPDB", "${VAULT_TEST_DATABASE}")
    monkeypatch.setenv("AGENT_VAULT_ENDPOINT", "unix:short.sock")
    monkeypatch.setenv("AGENT_VAULT_CORE_ENDPOINT", "unix:core.sock")
    monkeypatch.delenv("AGENT_VAULT_NO_SELFPROVISION", raising=False)
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: Path(__file__))
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: tmp_path / "repo")
    seen: _ProcessCapture = {}

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        seen["env"] = _environment(kwargs)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    before = os.environ.copy()
    assert m._route_to_sibling_plugin("vault", "demo", arguments) == 0
    forwarded = ["--configuration-root", str(tmp_path / "repo"), *arguments]
    assert seen["argv"][-len(forwarded):] == forwarded
    assert seen["cwd"] is None
    for name in (
        "AGENT_VAULT_CONFIG", "AGENT_VAULT_WINDOWS_RUN_DIR", "AGENT_VAULT_WINDOWS_MOUNT",
        "AGENT_VAULT_CORE_RUN_DIR", "AGENT_VAULT_KEK_DIR", "APPDATA", "XDG_CONFIG_HOME",
        "KPDB", "AGENT_VAULT_ENDPOINT", "AGENT_VAULT_CORE_ENDPOINT",
    ):
        assert seen["env"][name] == before[name]
    assert seen["env"]["AGENT_VAULT_NO_SELFPROVISION"] == "1"
    assert seen["env"]["_AGENT_WORKTREES_VAULT_RUNTIME_GUARD"] == "1"
    assert os.environ["AGENT_VAULT_CONFIG"] == "local.json"
    assert os.environ == before


def test_vault_router_retains_explicit_no_provisioning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess

    monkeypatch.setenv("AGENT_VAULT_NO_SELFPROVISION", "1")
    monkeypatch.setenv("_AGENT_WORKTREES_VAULT_RUNTIME_GUARD", "stale")
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: Path(__file__))
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: tmp_path / "repo")
    seen: dict[str, str] = {}

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        seen.update(environment)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert m._route_to_sibling_plugin("vault", "demo", ["ping"]) == 0
    assert seen["AGENT_VAULT_NO_SELFPROVISION"] == "1"
    assert "_AGENT_WORKTREES_VAULT_RUNTIME_GUARD" not in seen


def test_vault_router_does_not_replay_rejected_native_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess

    calls: list[tuple[list[str], _ProcessCapture]] = []
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: Path(__file__))
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: tmp_path)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, {"cwd": kwargs.get("cwd"), "env": _environment(kwargs)}))
        return subprocess.CompletedProcess(argv, 2)

    monkeypatch.setattr(subprocess, "run", run)
    assert m._route_to_sibling_plugin("vault", "demo", ["unlock"]) == 2
    assert len(calls) == 1
    assert calls[0][1]["cwd"] is None
    assert calls[0][1]["env"]["AGENT_VAULT_NO_SELFPROVISION"] == "1"
    assert "update agent-vault" in capsys.readouterr().err


def test_vault_unlock_native_child_receives_context_without_chdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checkout = tmp_path / "selected repository"
    caller = tmp_path / "home"
    checkout.mkdir()
    caller.mkdir()
    result = tmp_path / "child.json"
    if sys.platform == "win32":
        if not (shutil.which("pwsh") or shutil.which("powershell")):
            pytest.skip("native PowerShell is unavailable")
        stub = tmp_path / "agent-vault.ps1"
        destination = str(result).replace("'", "''")
        stub.write_text(
            "@{cwd=(Get-Location).ProviderPath; argv=@($args); "
            "config=$env:AGENT_VAULT_CONFIG; database=$env:KPDB; "
            "windows_run_dir=$env:AGENT_VAULT_WINDOWS_RUN_DIR; "
            "endpoint=$env:AGENT_VAULT_ENDPOINT; core_endpoint=$env:AGENT_VAULT_CORE_ENDPOINT} | "
            f"ConvertTo-Json -Compress | Set-Content -Encoding UTF8 -LiteralPath '{destination}'\n"
            "exit 7\n",
            encoding="utf-8",
        )
    else:
        stub = tmp_path / "agent-vault"
        stub.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -c "
            + shlex.quote(
                "import json, os, sys\n"
                f"with open({str(result)!r}, 'w') as stream:\n"
                " json.dump({'cwd': os.getcwd(), 'argv': sys.argv[1:], "
                "'config': os.environ['AGENT_VAULT_CONFIG'], "
                "'database': os.environ['KPDB'], "
                "'windows_run_dir': os.environ['AGENT_VAULT_WINDOWS_RUN_DIR'], "
                "'endpoint': os.environ['AGENT_VAULT_ENDPOINT'], "
                "'core_endpoint': os.environ['AGENT_VAULT_CORE_ENDPOINT']}, stream)\n"
                "sys.exit(7)\n"
            )
            + ' "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o700)
    monkeypatch.chdir(caller)
    monkeypatch.setenv("AGENT_VAULT_CONFIG", "local.json")
    monkeypatch.setenv("KPDB", "chosen.kdbx")
    monkeypatch.setenv("AGENT_VAULT_WINDOWS_RUN_DIR", "winrun")
    monkeypatch.setenv("AGENT_VAULT_ENDPOINT", "unix:vault.sock")
    monkeypatch.setenv("AGENT_VAULT_CORE_ENDPOINT", "unix:core.sock")
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    monkeypatch.setattr(m, "_resolve_project_checkout", lambda project: checkout)

    assert m.main(["--project", "demo", "vault", "unlock"]) == 7
    receipt = json.loads(result.read_text(encoding="utf-8-sig"))
    assert Path(receipt["cwd"]) == caller
    assert receipt["argv"] == ["--configuration-root", str(checkout), "unlock"]
    assert receipt["config"] == "local.json"
    assert receipt["database"] == "chosen.kdbx"
    assert receipt["windows_run_dir"] == "winrun"
    assert receipt["endpoint"] == "unix:vault.sock"
    assert receipt["core_endpoint"] == "unix:core.sock"
    assert Path.cwd() == caller


def test_router_derives_from_installed_binstubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-core slug is routable when its agent-<slug> binstub is installed
    (the routable set is derived, not hardcoded)."""
    monkeypatch.setattr(m, "_installed_sibling_slugs", lambda: {"newplugin"})
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["newplugin", "do-thing", "--flag"])
    assert rc == 0
    assert captured == {"slug": "newplugin", "project": None,
                        "rest": ["do-thing", "--flag"]}


def test_router_worktrees_verb_not_routed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A real worktrees verb must never be routed to a sibling (collision
    guard), even if some sibling shares the name."""
    assert "list" in m._worktrees_verbs()
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("a worktrees verb must not route to a sibling")),
    )
    # Even if a bogus sibling 'list' binstub were present, the verb wins.
    monkeypatch.setattr(m, "_installed_sibling_slugs", lambda: {"list"})
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(installer, "read_projects_registry", lambda: {"projects": {}})
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    rc = m.main(["list"])  # falls through to normal handling (balks: no project)
    assert rc == 1


def test_installed_sibling_slugs_parses_binstub_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for n in ["agent-bridge.ps1", "agent-codespaces.cmd", "agent-logger",
              "agent-worktrees.ps1", "dotfiles.ps1", "not-agent.ps1"]:
        (tmp_path / n).write_text("x")
    monkeypatch.setattr(installer, "local_bin", lambda: tmp_path)
    slugs = m._installed_sibling_slugs()
    assert "bridge" in slugs and "codespaces" in slugs and "logger" in slugs
    assert "worktrees" not in slugs   # folds back, excluded
    assert "dotfiles" not in slugs    # not an agent-* binstub



def test_route_to_sibling_missing_binstub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(installer, "local_bin", lambda: tmp_path)
    rc = m._route_to_sibling_plugin("bridge", "demo", ["sessions"])
    assert rc == 1
    assert "not installed" in capsys.readouterr().err


def _write_stub(tmp_path: Path) -> str:
    import platform
    name = ("agent-bridge.ps1" if platform.system() == "Windows"
            else "agent-bridge")
    (tmp_path / name).write_text("stub")
    return name


def test_route_to_sibling_forwards_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    name = _write_stub(tmp_path)
    monkeypatch.setattr(installer, "local_bin", lambda: tmp_path)
    captured: dict[str, list[str]] = {}

    class _R:
        returncode = 0

    monkeypatch.setattr(m.subprocess, "run",
                        lambda cmd, *a, **k: _record(captured, cmd=cmd) or _R())
    rc = m._route_to_sibling_plugin("bridge", "demo", ["send", "cloud1", "hi"])
    assert rc == 0
    cmd = [str(c) for c in captured["cmd"]]
    assert "--project" in cmd and "demo" in cmd
    assert cmd[-3:] == ["send", "cloud1", "hi"]
    assert any(name in c for c in cmd)


def test_route_to_sibling_no_project_omits_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_stub(tmp_path)
    monkeypatch.setattr(installer, "local_bin", lambda: tmp_path)
    captured: dict[str, list[str]] = {}

    class _R:
        returncode = 0

    monkeypatch.setattr(m.subprocess, "run",
                        lambda cmd, *a, **k: _record(captured, cmd=cmd) or _R())
    rc = m._route_to_sibling_plugin("bridge", None, ["sessions"])
    assert rc == 0
    assert "--project" not in [str(c) for c in captured["cmd"]]


def test_router_dispatches_pull_requests_project_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "pull-requests", "status", "--json"])
    assert rc == 0
    assert captured == {
        "slug": "pull-requests",
        "project": "demo",
        "rest": ["status", "--json"],
    }


def test_router_pull_request_singular_routes_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["--project", "demo", "pull-request", "create", "--title", "x"])
    assert rc == 0
    assert captured == {
        "slug": "pull-requests",
        "project": "demo",
        "rest": ["create", "--title", "x"],
    }


def test_router_pull_requests_cwd_addressed_omits_project(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        m, "_route_to_sibling_plugin",
        lambda slug, project, rest: captured.update(
            slug=slug, project=project, rest=rest) or 0,
    )
    rc = m.main(["pull-requests", "status", "--json"])
    assert rc == 0
    assert captured == {
        "slug": "pull-requests",
        "project": None,
        "rest": ["status", "--json"],
    }


def test_route_to_sibling_pull_requests_forwards_project_and_preserves_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import subprocess as _sp

    stub = tmp_path / "agent-pull-requests.ps1"
    stub.write_text("", encoding="utf-8")
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)
    monkeypatch.setattr(_fdc, "_pull_requests_supports_project", lambda _stub, _env: True)
    seen: _ProcessCapture = {}

    class _R:
        returncode = 0

    def _fake_run(cmd: list[str], *a: object, **kw: object) -> _R:
        seen["cmd"] = cmd
        seen["cwd"] = kw.get("cwd")
        seen["env"] = _environment(kw)
        return _R()

    monkeypatch.setattr(_sp, "run", _fake_run)
    rc = m._route_to_sibling_plugin("pull-requests", "demo", ["create", "--body-file", "body.md"])
    assert rc == 0
    assert seen["cwd"] is None
    assert seen["env"].get("AGENT_WORKTREES_PROJECT_ROUTED") == "1"
    cmd = [str(c) for c in seen["cmd"]]
    assert "--project" in cmd and "demo" in cmd
    assert cmd[-3:] == ["create", "--body-file", "body.md"]


def _write_fake_pull_requests_stub(
    tmp_path: Path,
    *,
    supports_project: bool,
    receipt_path: Path,
    probe_log: Path | None = None,
) -> Path:
    script = tmp_path / "fake_apr.py"
    project_line = (
        'parser.add_argument("-p", "--project", default=None)\n' if supports_project else ""
    )
    probe_line = (
        f"if '--help' in sys.argv[1:] or '-h' in sys.argv[1:]:\n"
        f"    with open({str(probe_log)!r}, 'a', encoding='utf-8') as pf: pf.write('probe\\n')\n"
        if probe_log is not None
        else ""
    )
    script.write_text(
        "import argparse, json, os, sys\n"
        f"{probe_line}"
        "parser = argparse.ArgumentParser(prog='agent-pull-requests')\n"
        "parser.add_argument('--version', action='version', version='agent-pull-requests 0.1.0')\n"
        f"{project_line}"
        "sub = parser.add_subparsers(dest='command', required=True)\n"
        "st = sub.add_parser('status')\n"
        "st.add_argument('--repo', required=True)\n"
        "st.add_argument('--number', type=int, required=True)\n"
        "st.add_argument('--json', action='store_true')\n"
        "args = parser.parse_args()\n"
        f"with open({str(receipt_path)!r}, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'cwd': os.getcwd(), 'project': getattr(args, 'project', None), "
        "'repo': args.repo, 'number': args.number, "
        "'routed': os.environ.get('AGENT_WORKTREES_PROJECT_ROUTED')}, f)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        if not (shutil.which("pwsh") or shutil.which("powershell")):
            pytest.skip("native PowerShell is unavailable")
        stub = tmp_path / "agent-pull-requests.ps1"
        py_esc = str(sys.executable).replace("'", "''")
        sc_esc = str(script).replace("'", "''")
        stub.write_text(
            f"& '{py_esc}' '{sc_esc}' @args\nexit $LASTEXITCODE\n",
            encoding="utf-8",
        )
    else:
        stub = tmp_path / "agent-pull-requests"
        stub.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
    return stub


def test_pull_requests_router_refuses_legacy_runtime_without_dropping_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A pre-#16500 agent-pull-requests runtime lacks top-level --project.
    Project-pinned routing refuses with an upgrade message instead of dropping
    project scope, while bare cwd-addressed invocations still work."""
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    receipt = tmp_path / "receipt.json"
    stub = _write_fake_pull_requests_stub(tmp_path, supports_project=False, receipt_path=receipt)
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)

    rc = m.main([
        "--project", "demo", "pull-requests", "status",
        "--repo", "owner/repo", "--number", "7", "--json",
    ])
    assert rc == 2
    assert not receipt.exists()
    err = capsys.readouterr().err
    assert "Update agent-pull-requests" in err
    assert "project scope was not dropped" in err

    # Unpinned invocation requires no --project support and succeeds against the same legacy stub.
    rc_unpinned = m.main([
        "pull-requests", "status", "--repo", "owner/repo", "--number", "7", "--json",
    ])
    assert rc_unpinned == 0
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["project"] is None
    assert payload["repo"] == "owner/repo"
    assert payload["number"] == 7
    assert payload["routed"] is None


def test_pull_requests_router_forwards_project_to_capable_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    caller = tmp_path / "caller-worktree"
    caller.mkdir()
    receipt = tmp_path / "receipt.json"
    stub = _write_fake_pull_requests_stub(tmp_path, supports_project=True, receipt_path=receipt)
    monkeypatch.chdir(caller)
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)

    rc = m.main([
        "--project", "demo", "pull-requests", "status",
        "--repo", "owner/repo", "--number", "7", "--json",
    ])
    assert rc == 0
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert Path(payload["cwd"]) == caller
    assert payload["project"] == "demo"
    assert payload["repo"] == "owner/repo"
    assert payload["number"] == 7
    assert payload["routed"] == "1"


def _write_versioned_pull_requests_launcher(
    tmp_path: Path,
    *,
    runtime_root: Path,
    receipt_path: Path,
    probe_log: Path,
) -> Path:
    """Create a binstub matching installer-engine's embedded ``_root``/``$_root``
    contract that dispatches to ``<runtime_root>/versions/<current-version>/apr.py``."""
    for version, supports_project in (("0.1.0-dev5", False), ("0.1.0-dev6", True)):
        slot = runtime_root / "versions" / version
        slot.mkdir(parents=True, exist_ok=True)
        project_line = (
            'parser.add_argument("-p", "--project", default=None)\n' if supports_project else ""
        )
        (slot / "apr.py").write_text(
            "import argparse, json, os, sys\n"
            f"if '--help' in sys.argv[1:] or '-h' in sys.argv[1:]:\n"
            f"    with open({str(probe_log)!r}, 'a', encoding='utf-8') as pf: pf.write('probe\\n')\n"
            "parser = argparse.ArgumentParser(prog='agent-pull-requests')\n"
            f"parser.add_argument('--version', action='version', version='agent-pull-requests {version}')\n"
            f"{project_line}"
            "sub = parser.add_subparsers(dest='command', required=True)\n"
            "st = sub.add_parser('status')\n"
            "st.add_argument('--repo', required=True)\n"
            "st.add_argument('--number', type=int, required=True)\n"
            "st.add_argument('--json', action='store_true')\n"
            "args = parser.parse_args()\n"
            f"with open({str(receipt_path)!r}, 'w', encoding='utf-8') as f:\n"
            f"    json.dump({{'version': {version!r}, 'project': getattr(args, 'project', None), "
            "'repo': args.repo, 'number': args.number}, f)\n",
            encoding="utf-8",
        )
    if sys.platform == "win32":
        if not (shutil.which("pwsh") or shutil.which("powershell")):
            pytest.skip("native PowerShell is unavailable")
        stub = tmp_path / "agent-pull-requests.ps1"
        root_esc = str(runtime_root).replace("'", "''")
        py_esc = str(sys.executable).replace("'", "''")
        stub.write_text(
            f"$_root = '{root_esc}'\n"
            "$_ver = ([IO.File]::ReadAllText((Join-Path $_root 'current-version'))).Trim()\n"
            "$_script = Join-Path (Join-Path (Join-Path $_root 'versions') $_ver) 'apr.py'\n"
            f"& '{py_esc}' $_script @args\n"
            "exit $LASTEXITCODE\n",
            encoding="utf-8",
        )
    else:
        stub = tmp_path / "agent-pull-requests"
        stub.write_text(
            "#!/bin/sh\n"
            f"_root={shlex.quote(str(runtime_root))}\n"
            '_ver=$(tr -d " \\t\\r\\n" < "$_root/current-version")\n'
            f'exec {shlex.quote(sys.executable)} "$_root/versions/$_ver/apr.py" "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o700)
    return stub


def test_pull_requests_capability_cache_reuses_probe_and_invalidates_on_generation_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeated project-routed calls against the same runtime generation probe
    at most once; rolling back or upgrading the launcher's embedded runtime
    root invalidates the cache immediately even when the binstub file and
    AGENT_PULL_REQUESTS_HOME (state storage) are completely untouched."""
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path / "user-home")
    runtime_root = tmp_path / "custom-runtime-root"
    state_root = tmp_path / "separate-state-home"
    runtime_root.mkdir()
    state_root.mkdir()
    (runtime_root / "current-version").write_text("0.1.0-dev6\n", encoding="utf-8")
    (state_root / "current-version").write_text("unchanged-state-marker\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))

    receipt = tmp_path / "receipt.json"
    probe_log = tmp_path / "probes.log"
    stub = _write_versioned_pull_requests_launcher(
        tmp_path, runtime_root=runtime_root, receipt_path=receipt, probe_log=probe_log,
    )
    monkeypatch.setattr(m, "_sibling_binstub", lambda slug: stub)

    argv = [
        "--project", "demo", "pull-requests", "status",
        "--repo", "owner/repo", "--number", "7", "--json",
    ]
    assert m.main(argv) == 0
    assert m.main(argv) == 0
    assert m.main(argv) == 0
    assert probe_log.read_text(encoding="utf-8").splitlines() == ["probe"]
    assert json.loads(receipt.read_text(encoding="utf-8"))["version"] == "0.1.0-dev6"

    # Rollback: ONLY runtime_root/current-version changes (stub and state_root untouched).
    receipt.unlink()
    (runtime_root / "current-version").write_text("0.1.0-dev5\n", encoding="utf-8")
    assert m.main(argv) == 2
    assert not receipt.exists()
    assert "Update agent-pull-requests" in capsys.readouterr().err
    assert len(probe_log.read_text(encoding="utf-8").splitlines()) == 2

    # Subsequent calls against the rolled-back generation reuse the cached refusal.
    assert m.main(argv) == 2
    assert len(probe_log.read_text(encoding="utf-8").splitlines()) == 2

    # Upgrade back: ONLY runtime_root/current-version changes (stub and state_root untouched).
    (runtime_root / "current-version").write_text("0.1.0-dev6\n", encoding="utf-8")
    assert m.main(argv) == 0
    assert json.loads(receipt.read_text(encoding="utf-8"))["version"] == "0.1.0-dev6"
    assert len(probe_log.read_text(encoding="utf-8").splitlines()) == 3
    assert m.main(argv) == 0
    assert len(probe_log.read_text(encoding="utf-8").splitlines()) == 3


def test_extract_launcher_runtime_root_parses_crlf_ps1_and_posix_binstubs() -> None:
    ps1 = "$env:PYTHONUTF8 = '1'\r\n$_root = 'C:\\Users\\O''Brien\\.agent-pull-requests'\r\n"
    assert _fdc._extract_launcher_runtime_root(ps1) == Path("C:\\Users\\O'Brien\\.agent-pull-requests")
    sh = "#!/usr/bin/env bash\n_root='/home/user/.agent-pull-requests'\n"
    assert _fdc._extract_launcher_runtime_root(sh) == Path("/home/user/.agent-pull-requests")


def test_picker_status_reports_manager_availability(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`picker status` reports whether the standalone Worktree Manager owns the
    picker seam now that the bundled copy is gone."""
    import argparse

    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: ("/usr/bin/worktree-manager",))
    rc = m.cmd_picker(argparse.Namespace(picker_action="status", json=True))
    assert rc == 0

    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: None)
    rc = m.cmd_picker(argparse.Namespace(picker_action="status", json=True))
    assert rc == 0
    rc = m.cmd_picker(argparse.Namespace(picker_action="status", json=False))
    assert rc == 0
    assert "install trigger" in capsys.readouterr().out


def test_housekeeping_forwards_without_caller_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: ("worktree-manager",))
    monkeypatch.setattr(cfg, "project_name", lambda: "demo")
    seen = []

    def run(manager, project, *, subcommand):
        seen.append((manager, project, subcommand))
        return 1

    monkeypatch.setattr(m, "_exec_worktree_manager", run)
    assert m._dispatch_lazy("housekeeping", ["housekeeping"]) == 1
    assert seen == [(("worktree-manager",), None, ["picker", "--housekeeping", "demo"])]


def test_picker_mock_delegates_to_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """`picker mock` is now a Worktree Manager passthrough."""
    import argparse

    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: ("/usr/bin/worktree-manager",))
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        m,
        "_exec_worktree_manager",
        lambda mgr, project, *, subcommand=None: _record(seen,
            mgr=mgr, project=project, subcommand=subcommand
        ),
    )

    rc = m.cmd_picker(argparse.Namespace(picker_action="mock", json=True))
    assert rc == 0
    assert seen == {
        "mgr": ("/usr/bin/worktree-manager",),
        "project": None,
        "subcommand": ["picker", "mock", "demo"],
    }


def test_project_flag_sets_active_project_and_ignores_worktree_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """--project selects the project (assume CWD = its anchor). The inherited
    WORKTREE_ID is now simply IGNORED -- identity comes from CWD -- and is no
    longer scrubbed from the environment."""
    import os
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setenv("WORKTREE_ID", "caller-session-wt")
    monkeypatch.setitem(m.COMMAND_MAP, "status", lambda args: 0)

    rc = m.main(["--project", "demo", "status"])
    assert rc == 0
    assert cfg.active_project() == "demo"
    # $WORKTREE_PROJECT is no longer exported -- the Python resolver reads
    # cfg.active_project(), and identity never round-trips through the env
    # (cwd-resolution Phase 3).
    assert "WORKTREE_PROJECT" not in os.environ
    # WORKTREE_ID is no longer scrubbed -- present but irrelevant to CWD-based
    # resolution.
    assert os.environ.get("WORKTREE_ID") == "caller-session-wt"


def test_bare_invocation_ignores_inherited_worktree_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without --project, a bare launch resolves context from CWD; the inherited
    WORKTREE_ID is neither consulted nor deleted (it is simply irrelevant)."""
    import os
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setenv("WORKTREE_ID", "keep-me")
    # Context comes from CWD resolution (not the retired $WORKTREE_PROJECT).
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: True)
    launched: list[list[str]] = []
    monkeypatch.setattr(m, "cmd_launch", lambda argv: _append(launched, argv))

    rc = m.main([])
    assert rc == 0
    assert launched == [[]]
    assert os.environ.get("WORKTREE_ID") == "keep-me"


def test_version_works_without_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    rc = m.main(["--version"])
    assert rc == 0
    assert "agent-worktrees" in capsys.readouterr().out


def test_reap_sessions_is_project_scoped_not_no_project() -> None:
    """reap-sessions correlates machine-wide mux sessions against a project's
    tracking records, so it must resolve a project (like cleanup/gc) rather than
    run context-free -- otherwise the bare binstub crashes in project_name()
    (copilot-extensions #102)."""
    assert "reap-sessions" not in m._NO_PROJECT_COMMANDS


def test_cancel_handoff_is_no_project_command() -> None:
    """cancel-handoff must run from a neutral cwd, like its note-handoff
    counterpart -- an external caller (context-handoff's abort) may invoke it
    before any project is adopted/activated in this process."""
    assert "cancel-handoff" in m._NO_PROJECT_COMMANDS


@pytest.mark.guard
def test_forks_is_no_project_command() -> None:
    """'forks' manages a machine-global registry (forks.yaml), like its
    'accounts' sibling -- it must run from a neutral cwd without resolving
    a project, and must be excluded from project-scoped CLI help."""
    assert "forks" in m._NO_PROJECT_COMMANDS
    assert "forks" in getattr(_fdc, "_PROJECT_IRRELEVANT_COMMANDS")
    assert m._is_no_project_invocation(["forks", "list"])
    assert m._is_no_project_invocation(["forks", "set", "owner/repo", "--owner", "me"])


@pytest.mark.guard
def test_identifiers_sweep_with_explicit_repo_is_no_project_invocation() -> None:
    """'identifiers sweep --repo NAME' names its own sweep target explicitly
    and never consults CWD, so it must run from a neutral cwd (e.g. invoked
    for a different repo entirely) without resolving a project first.

    The bare form (no --repo) still auto-resolves its target from CWD via
    cfg.active_project(), so 'identifiers' itself is deliberately NOT an
    unconditional _NO_PROJECT_COMMANDS entry -- only this explicit-target
    invocation shape is exempted."""
    assert "identifiers" not in m._NO_PROJECT_COMMANDS
    assert m._is_no_project_invocation(["identifiers", "sweep", "--repo", "copilot-extensions"])
    assert not m._is_no_project_invocation(["identifiers", "sweep"])


def test_forks_dispatch_runs_from_neutral_cwd_without_resolving_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Functional (not just membership) proof: 'forks' must actually reach
    forks_cli.cmd_forks_dispatch via main()'s own routing from a cwd with no
    adopted project, never touching project resolution on the way there."""
    cfg.set_active_project(None)
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        m,
        "_git_toplevel",
        lambda _path: pytest.fail("forks dispatch tried to resolve project context"),
    )
    monkeypatch.setattr(
        m,
        "_resolve_active_project",
        lambda _project: pytest.fail("forks dispatch tried to resolve an active project"),
    )

    assert m.main(["forks", "list"]) == 0
    assert "No forks confirmed yet." in capsys.readouterr().out


@pytest.mark.guard
def test_activity_prune_worker_is_no_project_command() -> None:
    """'activity-prune-worker' is dispatched detached by
    activity._dispatch_background_prune / the launcher boot-trace writers in
    response to ANY command at all -- including one run from a cwd with no
    adopted project. Unlike 'activity-log' (normally invoked from inside an
    already-resolvable project context), every single invocation risks
    firing this worker from a neutral cwd, so it must be able to dispatch
    from one without main() routing it to cmd_help_unrouted first."""
    assert "activity-prune-worker" in m._NO_PROJECT_COMMANDS
    assert m._is_no_project_invocation(
        ["activity-prune-worker", "/tmp/activity.jsonl", "7"]
    )


def test_activity_prune_worker_dispatch_runs_from_neutral_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Functional (not just membership) proof: main() must actually reach
    activity.cmd_activity_prune_worker from a cwd with no adopted project,
    never touching project resolution on the way there."""
    log = tmp_path / "activity.jsonl"
    old_ts = "2020-01-01T00:00:00+00:00"
    new_ts = "2099-01-01T00:00:00+00:00"
    log.write_text(
        f'{{"ts": "{old_ts}", "event": "x"}}\n'
        f'{{"ts": "{new_ts}", "event": "x"}}\n'
    )
    cfg.set_active_project(None)
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        m,
        "_git_toplevel",
        lambda _path: pytest.fail(
            "activity-prune-worker dispatch tried to resolve project context"
        ),
    )
    monkeypatch.setattr(
        m,
        "_resolve_active_project",
        lambda _project: pytest.fail(
            "activity-prune-worker dispatch tried to resolve an active project"
        ),
    )

    assert m.main(["activity-prune-worker", str(log), "7"]) == 0

    kept = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(kept) == 1 and '"ts": "2099' in kept[0]


def test_removed_terminal_profile_commands_not_registered() -> None:
    parser = m.build_parser()

    assert "profiles" not in m._LAZY_DISPATCH_TABLE
    assert "terminal-fragment" not in m._LAZY_DISPATCH_TABLE
    assert "profiles" not in m.COMMAND_MAP
    assert "terminal-fragment" not in m.COMMAND_MAP
    assert parser._subparsers is not None
    subcommands = parser._subparsers._group_actions[0].choices
    assert subcommands is not None
    assert "profiles" not in subcommands
    assert "terminal-fragment" not in subcommands


def test_bare_reap_sessions_without_project_balks_not_crashes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`agent-worktrees reap-sessions` from a non-repo dir balks helpfully
    instead of raising RuntimeError deep in project_name() (#102)."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)

    def _boom(args: argparse.Namespace) -> NoReturn:
        raise AssertionError("cmd_reap_sessions must not run without a project")

    monkeypatch.setitem(m.COMMAND_MAP, "reap-sessions", _boom)
    rc = m.main(["reap-sessions"])
    assert rc == 1
    assert "Could not resolve a project" in capsys.readouterr().err


def test_all_project_session_listing_runs_without_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    seen = {}

    def _ran(args: argparse.Namespace) -> int:
        seen["all_projects"] = args.all_projects
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "list-sessions", _ran)

    rc = m.main(["list-sessions", "--all-projects", "--json"])

    assert rc == 0
    assert seen["all_projects"] is True
    assert "Could not resolve a project" not in capsys.readouterr().err


def test_session_scoped_get_runs_without_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Real regression this guards (PR #4570 review round 9): `get <key>
    --session-id <sid>` resolves its own project via the session binding
    inside cmd_get() itself -- a bare-resume caller sitting in a neutral/HOME
    cwd (precisely the situation a session id exists to recover from) must
    reach that resolution instead of being rejected here first."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    seen = {}

    def _ran(args: argparse.Namespace) -> int:
        seen["key"] = args.key
        seen["session_id"] = args.session_id
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "get", _ran)

    rc = m.main(["get", "worktree-id", "--session-id", "sess-1"])

    assert rc == 0
    assert seen["key"] == "worktree-id"
    assert seen["session_id"] == "sess-1"
    assert "Could not resolve a project" not in capsys.readouterr().err


def test_session_tail_runs_without_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)
    seen = {}

    def _ran(args: argparse.Namespace) -> int:
        seen["session_id"] = args.session_id
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "session-tail", _ran)

    rc = m.main(["session-tail", "sess-1", "--json"])

    assert rc == 0
    assert seen["session_id"] == "sess-1"
    assert "Could not resolve a project" not in capsys.readouterr().err


def test_project_scoped_session_listing_still_requires_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_git_toplevel", lambda p: None)

    def _boom(args: argparse.Namespace) -> NoReturn:
        raise AssertionError("project-scoped list-sessions must not dispatch")

    monkeypatch.setitem(m.COMMAND_MAP, "list-sessions", _boom)

    rc = m.main(["list-sessions", "--json"])

    assert rc == 1
    assert "Could not resolve a project" in capsys.readouterr().err


def test_reap_sessions_resolves_project_from_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A project binstub injects ``--project <name>``; reap-sessions then
    resolves it and runs (the test-chamber reap-sessions path)."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_anchor_for_project", lambda name: None)
    seen = {}

    def _ran(args: argparse.Namespace) -> int:
        seen["project"] = cfg.active_project()
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "reap-sessions", _ran)
    rc = m.main(["--project", "demo", "reap-sessions"])
    assert rc == 0
    assert seen["project"] == "demo"


def test_help_unrouted_inside_adopted_project(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    anchor = tmp_path / "myproj"
    anchor.mkdir()
    monkeypatch.setattr(
        installer, "read_projects_registry",
        lambda: {"projects": {"myproj": {"anchor": str(anchor)}}},
    )
    monkeypatch.setattr(m, "_git_toplevel", lambda p: anchor)
    rc = m.cmd_help_unrouted()
    assert rc == 1
    err = capsys.readouterr().err
    assert "inside the 'myproj' project" in err


def test_help_unrouted_unadopted_git_repo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    repo = tmp_path / "orphan"
    repo.mkdir()
    monkeypatch.setattr(installer, "read_projects_registry", lambda: {"projects": {}})
    monkeypatch.setattr(m, "_git_toplevel", lambda p: repo)
    rc = m.cmd_help_unrouted()
    assert rc == 1
    err = capsys.readouterr().err
    assert "not adopted yet" in err
    assert "register orphan" in err


# ── repos namespace ───────────────────────────────────────────────────


def test_repos_subcommand_help_does_not_consume_value(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`repos clone --help` must show usage, not clone a repo named '--help'."""
    from agent_worktrees import repos

    def _boom(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("clone_repo must not run for `repos clone --help`")

    monkeypatch.setattr(repos, "clone_repo", _boom)
    rc = m.cmd_repos_dispatch(["clone", "--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "clone <remote>" in out


def test_repos_short_help_flag_shows_usage(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_worktrees import repos

    monkeypatch.setattr(
        repos, "add_repo",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("add_repo must not run")),
    )
    rc = m.cmd_repos_dispatch(["add", "-h"])
    assert rc == 0
    assert "Repo classes:" in capsys.readouterr().out


def test_clarify_registration_account_expands_home_relative_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's interactive account choice must still get pinned when
    the registration path is home-relative (e.g. '~/src/repo' from
    'repos add') -- Path('~/src/repo').is_dir() is always False, so the raw
    string must be expanduser()'d before reaching pin_git_credential."""
    from agent_worktrees import git_ops, repos

    monkeypatch.setattr(
        repos, "resolve_registration_account",
        lambda remote, explicit: repos.AccountResolution(
            owner="github", login=None, source="none",
            authenticated=False, needs_clarify=True,
        ),
    )
    monkeypatch.setattr(git_ops, "list_gh_accounts", lambda: ["acct-a"])
    monkeypatch.setattr(m.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "acct-a")
    registry = repos.ReposRegistry(repos={"proj": repos.RepoEntry("proj")})
    monkeypatch.setattr(repos, "read_registry", lambda **kwargs: registry)
    monkeypatch.setattr(repos, "write_registry", lambda value: None)
    captured: dict[str, str] = {}
    monkeypatch.setattr(
        git_ops, "pin_git_credential",
        lambda path, login, host="github.com": captured.update(path=path, login=login),
    )

    m._clarify_registration_account(
        "https://github.com/github/proj.git", "proj", "", "~/src/proj",
    )

    assert captured["login"] == "acct-a"
    assert registry.repos["proj"].account == "acct-a"
    assert registry.account_map == {}
    assert captured["path"] != "~/src/proj"
    assert not captured["path"].startswith("~")


def test_repos_pin_credentials_json_output(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    from agent_worktrees import repos

    captured = {}

    def fake_backfill(name: str | None = None, *, plat: str | None = None) -> list[repos.CredentialPinResult]:
        captured["name"] = name
        return [
            repos.CredentialPinResult("proj-a", "pinned", "acct", "pinned to acct"),
        ]

    monkeypatch.setattr(repos, "backfill_credential_pins", fake_backfill)
    rc = m.cmd_repos_dispatch(["pin-credentials", "--json"])
    assert rc == 0
    assert captured["name"] is None  # no name given -> sweep every repo
    payload = json.loads(capfd.readouterr().out)
    assert payload["results"] == [
        {"name": "proj-a", "status": "pinned", "login": "acct", "detail": "pinned to acct"},
    ]


def test_repos_pin_credentials_restricts_to_named_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import repos

    captured = {}

    def fake_backfill(name: str | None = None, *, plat: str | None = None) -> list[repos.CredentialPinResult]:
        captured["name"] = name
        return [repos.CredentialPinResult("proj-a", "pinned", "acct", "pinned to acct")]

    monkeypatch.setattr(repos, "backfill_credential_pins", fake_backfill)
    rc = m.cmd_repos_dispatch(["pin-credentials", "proj-a"])
    assert rc == 0
    assert captured["name"] == "proj-a"


def test_repos_pin_credentials_exit_status_reflects_needs_clarify(monkeypatch: pytest.MonkeyPatch) -> None:
    """A needs_clarify result is a real actionable outcome, not a hard
    error -- but the command must still surface it via a nonzero exit so
    callers/CI can gate on it."""
    from agent_worktrees import repos

    monkeypatch.setattr(
        repos, "backfill_credential_pins",
        lambda name=None, *, plat=None: [
            repos.CredentialPinResult(
                "org-owned", "needs_clarify", None,
                "owner 'github' has no resolvable account -- "
                "run: repos account set github <login>",
            ),
        ],
    )
    rc = m.cmd_repos_dispatch(["pin-credentials"])
    assert rc == 1


def test_repos_pin_credentials_exit_status_ok_for_skip_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    """no_path / not_github / ssh_remote are informational skips, not
    failures -- they must not force a nonzero exit."""
    from agent_worktrees import repos

    monkeypatch.setattr(
        repos, "backfill_credential_pins",
        lambda name=None, *, plat=None: [
            repos.CredentialPinResult("a", "no_path", None, "no local checkout"),
            repos.CredentialPinResult("b", "not_github", None, "non-GitHub remote"),
            repos.CredentialPinResult("c", "ssh_remote", None, "SSH remote"),
        ],
    )
    rc = m.cmd_repos_dispatch(["pin-credentials"])
    assert rc == 0


# ── worktree namespace ────────────────────────────────────────────────


def test_worktree_verb_maps_to_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_handler(args: argparse.Namespace) -> int:
        captured["command"] = args.command
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "push-changes", fake_handler)
    rc = m.cmd_worktree_dispatch(["push", "wt-1"])
    assert rc == 0
    assert captured["command"] == "push-changes"


def test_worktree_create_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_create(args: argparse.Namespace) -> int:
        captured["command"] = args.command
        captured["json"] = args.json
        return 0

    monkeypatch.setitem(m.COMMAND_MAP, "create", fake_create)
    rc = m.cmd_worktree_dispatch(["create", "--json"])
    assert rc == 0
    assert captured["command"] == "create"
    assert captured["json"] is True


def test_worktree_unknown_verb(capsys: pytest.CaptureFixture[str]) -> None:
    rc = m.cmd_worktree_dispatch(["bogus"])
    assert rc == 1
    captured = capsys.readouterr()
    # output.err writes to stdout; usage to stderr.
    assert "Unknown worktree subcommand" in captured.out
    assert "worktree <command>" in captured.err


def test_worktree_no_args_shows_usage(capsys: pytest.CaptureFixture[str]) -> None:
    rc = m.cmd_worktree_dispatch([])
    assert rc == 1
    assert "worktree <command>" in capsys.readouterr().err


def test_worktree_help_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    rc = m.cmd_worktree_dispatch(["--help"])
    assert rc == 0
    assert "worktree <command>" in capsys.readouterr().err


# ── headless projects ─────────────────────────────────────────────────


def test_bare_headless_project_lists_not_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("ext", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: True)
    launched = {"v": False}

    def fake_launch(argv: list[str]) -> int:
        launched["v"] = True
        return 0

    dispatched: dict[str, list[str] | None] = {"v": None}

    def fake_dispatch(argv: list[str]) -> int:
        dispatched["v"] = argv
        return 0

    monkeypatch.setattr(m, "cmd_launch", fake_launch)
    monkeypatch.setattr(m, "cmd_worktree_dispatch", fake_dispatch)
    monkeypatch.setattr(cfg, "project_name", lambda: "ext")
    rc = m.main([])
    assert rc == 0
    assert launched["v"] is False
    assert dispatched["v"] == ["list"]


def test_bare_non_headless_project_uses_install_trigger_without_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    launched: dict[str, str | None] = {}
    monkeypatch.setattr(
        m,
        "cmd_manager_install_trigger",
        lambda project: _record(launched, project=project),
    )
    rc = m.main([])
    assert rc == 0
    assert launched == {"project": "demo"}


# ── non-interactive bare invocation must never open the Manager/Picker
# (copilot-extensions#2670: a bare invocation with no attached terminal left
# a resident agent_worktrees/worktree_manager process pair running for hours,
# discoverable only via a process census) ─────────────────────────────────


def test_bare_noninteractive_project_lists_not_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare invocation with no attached terminal must never exec the
    Manager or the bundled Picker, headless config or not."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: True)
    monkeypatch.setattr(cfg, "project_name", lambda: "demo")
    monkeypatch.setattr(
        m, "_exec_worktree_manager",
        lambda mgr, project: pytest.fail("non-interactive must not exec Manager"),
    )
    monkeypatch.setattr(
        m, "cmd_launch",
        lambda argv: pytest.fail("non-interactive must not launch bundled Picker"),
    )
    monkeypatch.setattr(
        m, "_worktree_manager_health",
        lambda: pytest.fail("noninteractive must not probe Manager"),
    )

    dispatched: dict[str, list[str] | None] = {"v": None}

    def fake_dispatch(argv: list[str]) -> int:
        dispatched["v"] = argv
        return 0

    monkeypatch.setattr(m, "cmd_worktree_dispatch", fake_dispatch)
    rc = m.main([])
    assert rc == 0
    assert dispatched["v"] == ["list"]

    # Active agent session (`COPILOT_AGENT_SESSION_ID` set) still permits safe
    # noninteractive listing without returning 2.
    dispatched["v"] = None
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-safe-listing")
    assert m.main([]) == 0
    assert dispatched["v"] == ["list"]


def test_bare_noninteractive_no_project_shows_help(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare invocation with no attached terminal and no resolvable project
    falls back to the safe help path, never the Manager."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: (None, None))
    monkeypatch.setattr(cfg, "active_project", lambda: None)
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: True)
    monkeypatch.setattr(
        m, "_worktree_manager_health",
        lambda: pytest.fail("noninteractive must not probe Manager"),
    )
    monkeypatch.setattr(
        m, "_exec_worktree_manager",
        lambda mgr, project: pytest.fail("non-interactive must not exec Manager"),
    )

    helped = {"v": False}
    monkeypatch.setattr(
        m, "cmd_help_unrouted", lambda: _record(helped, v=True),
    )
    rc = m.main([])
    assert rc == 0
    assert helped["v"] is True


def test_is_noninteractive_invocation_reflects_stdin_isatty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Direct unit coverage of the guard's own predicate, independent of the
    dispatch tests above (which stub it out) and of this file's autouse
    fixture (which also stubs it out for every other test).

    Replaces the ``sys.stdin`` module attribute wholesale rather than
    mutating the real stdin object's own ``isatty`` method in place: the
    latter was found to leak a broken/stuck stdin across unrelated later
    tests that spawn real subprocesses inheriting the process's actual
    stdin handle (a hang in ``test_installer_binstub.py``, confirmed absent
    on the pre-change baseline via ``git stash``).
    """
    import sys as _sys
    from types import SimpleNamespace

    monkeypatch.setattr(_sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert _REAL_IS_NONINTERACTIVE_INVOCATION() is False
    monkeypatch.setattr(_sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert _REAL_IS_NONINTERACTIVE_INVOCATION() is True


def test_is_noninteractive_invocation_degrades_to_interactive_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any error resolving isatty() is treated as interactive (fail toward
    prior behavior), matching this module's other degrade-safe checks."""
    import sys as _sys
    from types import SimpleNamespace

    def _boom() -> NoReturn:
        raise OSError("no stdin")

    monkeypatch.setattr(_sys, "stdin", SimpleNamespace(isatty=_boom))
    assert _REAL_IS_NONINTERACTIVE_INVOCATION() is False


# ── the binstub seam (Phase 6 / DQ7 / DQ8) ────────────────────────────


def test_bare_prefers_manager_after_production_ux_transplant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bare project invocation uses the Manager-owned production Picker."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(
        m, "_worktree_manager_health",
        lambda: _mlc._ManagerHealth("ready", ("/usr/bin/worktree-manager",)),
    )
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)

    monkeypatch.setattr(
        m,
        "cmd_launch",
        lambda argv: pytest.fail("healthy manager must own the front door"),
    )

    seam: dict[str, object] = {"mgr": None, "project": "unset"}

    def fake_exec(mgr: tuple[str, ...], project: str | None) -> int:
        seam["mgr"] = mgr
        seam["project"] = project
        return 0

    monkeypatch.setattr(m, "_exec_worktree_manager", fake_exec)
    rc = m.main([])
    assert rc == 0
    assert seam == {"mgr": ("/usr/bin/worktree-manager",), "project": "demo"}


def test_manager_handoff_binds_exact_engine_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Manager receives this provider runtime, never a PATH command name."""
    seen: _ProcessCapture = {}

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    def fake_spawn(argv: list[str], **kwargs: object) -> tuple[_Proc, None]:
        seen["argv"] = argv
        seen["env"] = _environment(kwargs)
        return _Proc(), None

    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        "agent_procutil.spawn_sync_in_kill_on_close_job", fake_spawn
    )
    monkeypatch.setattr(m.sys, "executable", r"C:\runtime\python.exe")

    with pytest.raises(SystemExit) as exc:
        m._exec_worktree_manager(
            (r"C:\manager\worktree-manager.cmd",), "demo"
        )
    assert exc.value.code == 0
    assert seen["argv"] == [
        r"C:\manager\worktree-manager.cmd", "--project", "demo"
    ]
    from agent_worktrees import manager_launch_cli

    engine = json.loads(seen["env"][m._WORKTREE_MANAGER_ENGINE_ARGV_ENV])
    fresh = manager_launch_cli._agent_worktrees_launch_command(None)
    assert engine == fresh == [
        m.sys.executable, "-B", "-m", "agent_worktrees"
    ]


def test_exec_worktree_manager_closes_job_on_windows_clean_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """picker-performance-and-responsiveness follow-up: a plain
    ``subprocess.Popen`` on Windows left the whole Worktree Manager launch
    chain (a ``.cmd`` shim -> ``uv run`` -> venv interpreter -> the real
    module, sometimes re-exec'd through yet another interpreter) parentless
    and running forever if THIS process was torn down abruptly -- nothing
    ever watched that descendant tree or signaled it to exit. Containing the
    launch in a Windows kill-on-close Job Object (the same primitive
    ``agent_machines.fleet_update`` already uses for this exact failure
    class) fixes it: the OS kills everything still in the job the moment
    this process's own handle to it closes, for ANY reason, clean or not.

    This test proves the containment call happens and its handle is closed
    once the child exits cleanly -- not just that some process got spawned."""
    calls = {"closed": False}

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    class _FakeJobHandle:
        def close(self) -> None:
            calls["closed"] = True

    def fake_spawn(argv: list[str], **kwargs: object) -> tuple[_Proc, _FakeJobHandle]:
        return _Proc(), _FakeJobHandle()

    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        "agent_procutil.spawn_sync_in_kill_on_close_job", fake_spawn
    )

    with pytest.raises(SystemExit) as exc:
        m._exec_worktree_manager(("worktree-manager",), None)
    assert exc.value.code == 0
    assert calls["closed"] is True, (
        "the job handle must be closed once the direct child exits, so any "
        "descendant that never broke away from the job (one that failed to "
        "clean itself up) is reaped immediately rather than left orphaned"
    )


def test_exec_worktree_manager_falls_back_to_kill_without_a_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """If Job creation/assignment itself failed, ``spawn_sync_in_kill_on_close_job``
    already documents returning ``job_handle=None`` so the caller's own
    cleanup path stays in charge -- this is that fallback path: a direct
    ``proc.kill()``, not a silent no-op."""
    calls = {"killed": False}

    class _Proc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            calls["killed"] = True

    def fake_spawn(argv: list[str], **kwargs: object) -> tuple[_Proc, None]:
        return _Proc(), None

    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        "agent_procutil.spawn_sync_in_kill_on_close_job", fake_spawn
    )

    with pytest.raises(SystemExit) as exc:
        m._exec_worktree_manager(("worktree-manager",), None)
    assert exc.value.code == 0
    assert calls["killed"] is True


def test_bare_shows_install_trigger_when_picker_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Manager AND the bundled Picker retired (6c) → the install trigger,
    threaded with the active project, and NOT the Picker."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)
    monkeypatch.setattr(m, "cmd_launch",
                        lambda argv: pytest.fail("picker retired: must not launch"))

    trig = {"project": "unset"}
    monkeypatch.setattr(m, "cmd_manager_install_trigger",
                        lambda project: _record(trig, project=project))
    rc = m.main([])
    assert rc == 0
    assert trig["project"] == "demo"


@pytest.mark.parametrize("child_rc", [0, 7])
def test_bare_no_project_prefers_manager_without_project_flag(monkeypatch: pytest.MonkeyPatch, child_rc: int) -> None:
    """With no resolvable project, a bare invocation still prefers the Manager
    (its multi-project front door) and passes no --project."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: (None, None))
    monkeypatch.setattr(cfg, "active_project", lambda: None)
    monkeypatch.setattr(
        m, "_worktree_manager_health",
        lambda: _mlc._ManagerHealth("ready", ("/usr/bin/worktree-manager",)),
    )

    seam: dict[str, object] = {"mgr": None, "project": "unset"}
    monkeypatch.setattr(
        m, "_exec_worktree_manager",
        lambda mgr, project: _record(seam, mgr=mgr, project=project, result=child_rc))
    monkeypatch.setattr(m, "cmd_help_unrouted",
                        lambda **k: pytest.fail("should not balk when manager present"))
    rc = m.main([])
    assert rc == child_rc
    assert seam == {"mgr": ("/usr/bin/worktree-manager",), "project": None}


def test_bare_no_project_install_trigger_when_picker_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    """No project, no Manager, Picker retired → the install trigger (not the
    project-resolution balk)."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: (None, None))
    monkeypatch.setattr(cfg, "active_project", lambda: None)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth("absent"))
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)
    monkeypatch.setattr(m, "cmd_help_unrouted",
                        lambda **k: pytest.fail("picker retired: show install trigger"))
    trig = {"project": "unset"}
    monkeypatch.setattr(m, "cmd_manager_install_trigger",
                        lambda project: _record(trig, project=project))
    rc = m.main([])
    assert rc == 0
    assert trig["project"] is None


def test_install_trigger_reads_as_first_run_onboarding(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The absent-Manager install trigger is a calm first-run onboarding
    message: trustworthy source, explicit bootstrap command, and all output on
    stderr."""
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    rc = m.cmd_manager_install_trigger("demo")
    captured = capsys.readouterr()
    err = captured.err
    assert rc == 0
    assert captured.out == ""
    assert "interactive mode needs Worktree Manager" in err
    assert "On a first run that's expected" in err
    assert "update or repair" in err
    assert m._WORKTREE_MANAGER_REPO_URL in err
    assert "Bootstrap / update Worktree Manager:" in err
    assert "bootstrap.sh" in err and "curl -fsSL" in err
    assert "bootstrap.ps1" not in err  # posix must not show the Windows one-liner

    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    rc = m.cmd_manager_install_trigger("demo")
    captured = capsys.readouterr()
    err = captured.err
    assert rc == 0
    assert captured.out == ""
    assert "bootstrap.ps1" in err and "irm " in err
    assert "bootstrap.sh" not in err


def test_bundled_picker_available_detects_package() -> None:
    """Phase 6: the bundled picker package is gone."""
    assert m._bundled_picker_available() is False


# ── _usable_worktree_manager health gate (DQ8: never dead-end bare launch) ────

def _fake_run(returncode: int, version: str = "0.1.0-dev21") -> _Run:
    import subprocess as _sp

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return _sp.CompletedProcess(
            cmd,
            returncode,
            stdout=f"worktree-manager {version}\n",
            stderr="",
        )
    return run


@pytest.mark.parametrize("has_project", [False, True])
@pytest.mark.parametrize(("providers", "selected", "diagnostic"), [
    ([], "missing", "is not registered"),
    (["worktree-manager"], "missing", "is not registered"),
    (["worktree-manager"], "invalid selection!", "is not registered"),
    (["worktree-manager", "other-manager"], "", "Multiple control-plane providers"),
])
def test_provider_selection_failure_is_not_first_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    has_project: bool, providers: list[str], selected: str, diagnostic: str,
) -> None:
    for provider in providers:
        _register_provider(tmp_path, provider=provider)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDER_ENV, selected)
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: False)
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda *a, **kw: pytest.fail("selection failure must not probe a provider"),
    )
    monkeypatch.setattr(
        owned_process, "run_caller_owned",
        lambda *a, **kw: pytest.fail("selection failure must not probe a provider"),
    )
    assert _fdc._select_control_plane_provider_manifest() is None
    health = m._worktree_manager_health()
    assert health.state == "failed"
    assert diagnostic in health.diagnostic
    assert len(health.diagnostic) < 300
    assert m._usable_worktree_manager() is None
    assert m.dispatch_bare_invocation(has_project) == 1
    assert diagnostic in capsys.readouterr().err


def test_explicit_provider_selection_probes_only_selected_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _register_provider(tmp_path)
    command = _register_provider(tmp_path, provider="other-manager")
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDER_ENV, "other-manager")
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return _fake_run(0)(argv, **kwargs)

    monkeypatch.setattr(m.subprocess, "run", run)
    manifest = _fdc._select_control_plane_provider_manifest()
    assert manifest is not None
    assert manifest.command == command
    assert m._worktree_manager_health() == _mlc._ManagerHealth("ready", command)
    assert calls == [[*command, "--version"]]


@pytest.mark.parametrize("state", ["absent", "failed"])
@pytest.mark.parametrize("help_rc", [0, 8])
def test_no_project_help_is_not_a_successful_provider_fallback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: Literal["absent", "failed"], help_rc: int,
) -> None:
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: False)
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: True)
    monkeypatch.setattr(m, "_worktree_manager_health", lambda: _mlc._ManagerHealth(state))
    monkeypatch.setattr(m, "cmd_help_unrouted", lambda: help_rc)
    monkeypatch.setattr(
        m, "cmd_manager_install_trigger",
        lambda *a: pytest.fail("bundled no-project path shows help"),
    )
    monkeypatch.setattr(m, "cmd_launch", lambda *a: pytest.fail("help is not a launch"))
    expected = (help_rc or 1) if state == "failed" else help_rc
    assert m.dispatch_bare_invocation(False) == expected
    assert "Launching the bundled picker" not in capsys.readouterr().out


@pytest.mark.parametrize("has_project", [False, True])
@pytest.mark.parametrize("failure", ["exit", "version", "old", "spawn", "timeout"])
def test_failed_registered_provider_without_fallback_is_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    has_project: bool, failure: str,
) -> None:
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: False)
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        m, "_exec_worktree_manager",
        lambda *a: pytest.fail("failed provider must not launch"),
    )
    calls = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if failure == "spawn":
            raise OSError("cannot spawn")
        if failure == "timeout":
            raise m.subprocess.TimeoutExpired(command, 1)
        return m.subprocess.CompletedProcess(
            command, 7 if failure == "exit" else 0,
            stdout="unknown" if failure == "version" else "0.1.0-dev20",
            stderr="dependency refused under configured policy",
        )

    monkeypatch.setattr(owned_process, "run_caller_owned", run)
    assert m.dispatch_bare_invocation(has_project) == 1
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Cannot use 'worktree-manager' via" in captured.err
    assert "stale binstub" not in captured.err
    assert "Falling back" not in captured.err
    assert "Launching the bundled picker" not in captured.err
    if failure == "exit":
        assert "exit 7" in captured.err
        assert "stderr: dependency refused under configured policy" in captured.err


@pytest.mark.parametrize("returncode", [0, 7])
def test_provider_stderr_is_redacted_before_bounding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, returncode: int) -> None:
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    stderr = "https://" + "fixture-secret" * 100 + "@example.invalid/ " + "x" * 2000
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda command, **kw: m.subprocess.CompletedProcess(
            command, returncode, stdout="unsupported", stderr=stderr,
        ),
    )
    health = m._worktree_manager_health()
    assert health.state == "failed"
    assert "fixture-secret" not in health.diagnostic
    assert "example.invalid" in health.diagnostic
    assert len(health.diagnostic.split("stderr: ", 1)[1]) <= 2048
    assert len(health.diagnostic) < 2600


def test_healthy_provider_stderr_is_not_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    command = _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda argv, **kw: m.subprocess.CompletedProcess(
            argv, 0, stdout="0.1.0", stderr="unrelated startup note",
        ),
    )
    assert m._worktree_manager_health() == _mlc._ManagerHealth("ready", command)
    assert m._usable_worktree_manager() == command
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("has_project", [False, True])
def test_real_failed_provider_reaches_bare_consumer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    has_project: bool,
) -> None:
    command = [
        m.sys.executable, "-c",
        "import sys; print('startup dependency refused', file=sys.stderr); sys.exit(7)",
    ]
    _register_provider(tmp_path, command=command)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m, "_is_noninteractive_invocation", lambda: False)
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: False)
    assert m.dispatch_bare_invocation(has_project) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "exit 7" in captured.err
    assert "stderr: startup dependency refused" in captured.err
    assert "Falling back" not in captured.err


def test_usable_manager_returns_registered_command_when_healthy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A Manager that answers `--version` with exit 0 is preferred."""
    command = _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m.subprocess, "run", _fake_run(0))
    assert m._usable_worktree_manager() == command


def test_usable_manager_none_when_unregistered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No registered provider → None, without probing."""
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m.subprocess, "run",
                        lambda *a, **k: pytest.fail("must not probe an absent manager"))
    assert m._worktree_manager_health() == _mlc._ManagerHealth("absent")
    assert m._usable_worktree_manager() is None


def test_usable_manager_rejects_broken_binstub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A stale/broken binstub (non-zero `--version`) is treated as absent so the
    seam can fall back -- the exact book2 failure (a pre-versioned stub that
    demands WORKTREE_PROJECT and errors on every call)."""
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m.subprocess, "run", _fake_run(1))
    assert m._usable_worktree_manager() is None


def test_usable_manager_rejects_pre_transplant_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m.subprocess, "run", _fake_run(0, "0.1.0-dev20"))
    assert m._usable_worktree_manager() is None


def test_usable_manager_accepts_release_after_transplant(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    command = _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(m.subprocess, "run", _fake_run(0, "0.1.0"))
    assert m._usable_worktree_manager() == command


def test_usable_manager_rejects_unparseable_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(
        m.subprocess,
        "run",
        lambda cmd, **kw: __import__("subprocess").CompletedProcess(
            cmd,
            0,
            stdout="worktree-manager unknown\n",
            stderr="",
        ),
    )
    assert m._usable_worktree_manager() is None


def test_usable_manager_rejects_unrunnable_binstub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A binstub that cannot even be spawned is treated as absent, not a crash."""
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))

    def boom(cmd: list[str], **kw: object) -> NoReturn:
        raise OSError("cannot exec")

    monkeypatch.setattr(m.subprocess, "run", boom)
    assert m._usable_worktree_manager() is None


def test_usable_manager_survives_one_transient_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    command = _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    calls = []

    def slow(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if len(calls) == 1:
            timeout = kw["timeout"]
            assert isinstance(timeout, (int, float))
            raise m.subprocess.TimeoutExpired(cmd, timeout)
        return _fake_run(0)(cmd, **kw)

    monkeypatch.setattr(m.subprocess, "run", slow)
    assert m._usable_worktree_manager() == command
    assert len(calls) == 2


def test_usable_manager_rejects_a_persistently_timing_out_binstub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    calls = []

    def always_times_out(cmd: list[str], **kw: object) -> NoReturn:
        calls.append(cmd)
        timeout = kw["timeout"]
        assert isinstance(timeout, (int, float))
        raise m.subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(m.subprocess, "run", always_times_out)
    assert m._usable_worktree_manager() is None
    assert len(calls) == 2


def test_usable_manager_does_not_retry_a_genuine_spawn_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An `OSError` (missing/non-executable binstub) is never retried -- another
    attempt cannot fix a file that isn't there, unlike a slow cold start."""
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    calls = []

    def boom(cmd: list[str], **kw: object) -> NoReturn:
        calls.append(cmd)
        raise OSError("cannot exec")

    monkeypatch.setattr(m.subprocess, "run", boom)
    assert m._usable_worktree_manager() is None
    assert len(calls) == 1


def test_usable_manager_discovers_synthetic_registered_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    command = _register_provider(
        tmp_path, provider="alt-manager", command=["/opt/alt-manager/bin/alt-manager"]
    )
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDER_ENV, "alt-manager")
    monkeypatch.setattr(m.subprocess, "run", _fake_run(0))
    assert m._usable_worktree_manager() == command


def test_usable_manager_ignores_unregistered_path_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda *a, **k: pytest.fail("must not probe an unregistered PATH command"),
    )
    assert m._usable_worktree_manager() is None


@pytest.mark.guard
def test_manifest_with_leaked_pytest_tmp_path_command_is_rejected() -> None:
    """copilot-extensions#5122: a test that fails to isolate
    ``control_plane_providers_dir()`` can overwrite the real registry with its
    own ``tmp_path``, wedging every project's interactive launch on the
    machine until someone notices and hand-repairs the JSON file. A manifest
    whose own file lives in the real, production registry (no pytest-sandbox
    marker in its path) but whose ``command`` carries one anyway is an
    unmistakable signature of exactly that -- parsing must reject it (and say
    why) rather than select a dead path.

    Uses a literal, non-``tmp_path`` ``source_path`` (this suite's own tests
    otherwise run under a real pytest sandbox, which would make *any*
    ``source_path`` carry a marker and silently defeat the check it's meant
    to exercise)."""
    payload = {
        "schema_version": 1,
        "provider": "worktree-manager",
        "description": "worktree-manager",
        "command": [
            r"C:\Users\someone\AppData\Local\Temp\pytest-of-someone\pytest-42"
            r"\test_foo0\localbin\worktree-manager.cmd"
        ],
        "minimum_version": "0.1.0-dev21",
        "provider_root": "",
    }
    with pytest.raises(_fdc._LeakedTestTmpPathManifestError, match="pytest-of-"):
        _fdc._parse_control_plane_provider_manifest(
            payload,
            source_path=r"C:\Users\someone\.agent-worktrees\control-plane-providers.d\worktree-manager.json",
        )


@pytest.mark.guard
def test_manifest_with_leaked_pytest_tmp_path_provider_root_is_rejected() -> None:
    """Same signature, but only ``provider_root`` (not ``command``) carries
    the leaked path -- both fields must be checked, not just the one the
    original incident happened to hit."""
    payload = {
        "schema_version": 1,
        "provider": "worktree-manager",
        "description": "worktree-manager",
        "command": ["/usr/bin/worktree-manager"],
        "minimum_version": "0.1.0-dev21",
        "provider_root": "/home/someone/.cache/pytest-of-someone/pytest-42/test_foo0/root",
    }
    with pytest.raises(_fdc._LeakedTestTmpPathManifestError, match="pytest-of-"):
        _fdc._parse_control_plane_provider_manifest(
            payload,
            source_path="/home/someone/.agent-worktrees/control-plane-providers.d/worktree-manager.json",
        )


@pytest.mark.guard
def test_manifest_without_leaked_path_is_unaffected() -> None:
    """A normal, legitimate install path must never trip the new guard."""
    payload = {
        "schema_version": 1,
        "provider": "worktree-manager",
        "description": "worktree-manager",
        "command": ["/usr/bin/worktree-manager"],
        "minimum_version": "0.1.0-dev21",
        "provider_root": "/home/someone/.worktree-manager",
    }
    manifest = _fdc._parse_control_plane_provider_manifest(
        payload,
        source_path="/home/someone/.agent-worktrees/control-plane-providers.d/worktree-manager.json",
    )
    assert manifest.command == ("/usr/bin/worktree-manager",)


@pytest.mark.guard
def test_manifest_inside_a_pytest_sandbox_pointing_at_itself_is_not_leaked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The general discovery path, exercised end-to-end: a manifest whose own
    file AND whose ``command``/``provider_root`` all live under the SAME real
    pytest ``tmp_path`` (exactly what every other test in this suite does via
    ``_register_provider``) is a normal, correctly-isolated test fixture --
    the new guard must never flag it, since ``source_path`` itself carries a
    pytest-sandbox marker too."""
    command = _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    manifests = _fdc._discover_control_plane_provider_manifests()
    assert manifests["worktree-manager"].command == command


@pytest.mark.guard
def test_discover_rejects_a_leaked_manifest_end_to_end(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Discovery-level repro of the real incident, not just the unit-level
    parser check above: a manifest FILE living somewhere that does NOT itself
    carry a pytest-sandbox marker (standing in for the real, production
    registry -- ``tmp_path`` always carries one, since it is itself rooted
    under ``pytest-of-<user>/pytest-<n>``, so it can't play that role) but
    whose ``command`` does is rejected by ``_discover_control_plane_provider_manifests``
    with a visible warning, and never silently swallowed as a generic parse
    error that a passing test could mask."""
    registry = Path(tempfile.mkdtemp(prefix="agent-worktrees-pr-registry-"))
    try:
        (registry / "worktree-manager.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": "worktree-manager",
                    "description": "worktree-manager",
                    "command": [
                        str(registry / "pytest-of-someone" / "pytest-42"
                            / "test_foo0" / "localbin" / "worktree-manager.cmd")
                    ],
                    "minimum_version": "0.1.0-dev21",
                    "provider_root": "",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(registry))
        manifests = _fdc._discover_control_plane_provider_manifests()
    finally:
        shutil.rmtree(registry, ignore_errors=True)
    assert manifests == {}
    assert "pytest-of-" in capsys.readouterr().out


@pytest.mark.parametrize("fallback_rc", [0, 9])
def test_bare_falls_back_to_picker_when_manager_broken(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    fallback_rc: int,
) -> None:
    """End-to-end: a broken Manager on PATH must NOT dead-end bare launch --
    the seam falls back to the bundled Picker (DQ8 invariant)."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("demo", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: False)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    _register_provider(tmp_path)
    monkeypatch.setenv(m._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(_provider_registry_dir(tmp_path)))
    monkeypatch.setattr(owned_process, "run_caller_owned", _fake_run(1))  # broken stub
    monkeypatch.setattr(m, "_bundled_picker_available", lambda: True)
    monkeypatch.setattr(m, "_exec_worktree_manager",
                        lambda mgr, project: pytest.fail("broken manager must not be exec'd"))
    launched = {"v": False}
    monkeypatch.setattr(
        m, "cmd_launch", lambda argv: _record(launched, v=True, result=fallback_rc),
    )
    rc = m.main([])
    assert rc == fallback_rc
    assert launched["v"] is True
    assert "Launching the bundled picker." in capsys.readouterr().out


# ── `update` → Worktree Manager seam (hand the updater/aligner over, DQ8) ──────

def _update_args(**over: object) -> argparse.Namespace:
    base: dict[str, object] = dict(no_manager=False, recreate_venv=False, skip_modules=None,
                no_anchor_sync=False, force=False)
    base.update(over)
    return argparse.Namespace(**base)


def test_update_hands_off_to_usable_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`update` with a usable Manager execs `worktree-manager update` and does
    NOT run the in-plugin mechanics."""
    invocation = tmp_path / "invocation"
    settings = invocation / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    monkeypatch.setattr(m, "_INVOCATION_CWD", invocation)
    monkeypatch.delenv(m._UPDATE_CONTEXT_ENV, raising=False)
    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: ("/usr/bin/worktree-manager",))
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    # The active project configures no update controller, so the ordinary
    # Manager seam owns the update.
    monkeypatch.setattr(
        cfg, "load_config", lambda **_kwargs: SimpleNamespace(default_repo=cfg.RepoConfig(
            anchor=str(tmp_path / "anchor"), worktree_root=str(tmp_path / "worktrees"),
        )),
    )
    seam: dict[str, object] = {}

    def fake_exec(
        mgr: tuple[str, ...], project: str | None, *, subcommand: list[str] | None = None,
    ) -> int:
        seam.update(
            mgr=mgr,
            project=project,
            subcommand=subcommand,
            update_context=m.os.environ.get(m._UPDATE_CONTEXT_ENV),
        )
        return 0

    monkeypatch.setattr(
        m, "_exec_worktree_manager", fake_exec
    )
    monkeypatch.setattr(m, "_cmd_update_in_plugin",
                        lambda args: pytest.fail("manager present: must not run in-plugin update"))
    rc = m.cmd_update(_update_args())
    assert rc == 0
    assert seam == {
        "mgr": ("/usr/bin/worktree-manager",),
        "project": "demo",
        "subcommand": ["update"],
        "update_context": str(invocation),
    }
    assert m._UPDATE_CONTEXT_ENV not in m.os.environ


def test_update_threads_flags_through_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forwardable flags (--force, --skip-modules ...) survive the hand-off."""
    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: ("/usr/bin/worktree-manager",))
    monkeypatch.setattr(cfg, "active_project", lambda: None)
    seam: dict[str, list[str] | None] = {}
    monkeypatch.setattr(
        m, "_exec_worktree_manager",
        lambda mgr, project, *, subcommand=None: _record(seam, subcommand=subcommand))
    monkeypatch.setattr(m, "_cmd_update_in_plugin",
                        lambda args: pytest.fail("must hand off"))
    rc = m.cmd_update(_update_args(force=True, skip_modules=["agent-bridge"]))
    assert rc == 0
    assert seam["subcommand"] == ["update", "--force", "--skip-modules", "agent-bridge"]


def test_update_no_manager_flag_bypasses_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """`update --no-manager` runs the in-plugin mechanics even with a Manager on
    PATH -- the escape hatch the Manager itself re-enters through."""
    monkeypatch.setattr(m, "_usable_worktree_manager",
                        lambda: pytest.fail("--no-manager must not probe the manager"))
    monkeypatch.setattr(m, "_exec_worktree_manager",
                        lambda *a, **k: pytest.fail("--no-manager must not hand off"))
    ran = {"v": False}
    monkeypatch.setattr(m, "_cmd_update_in_plugin",
                        lambda args: _record(ran, v=True))
    rc = m.cmd_update(_update_args(no_manager=True))
    assert rc == 0
    assert ran["v"] is True


def test_update_falls_back_in_plugin_without_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """No usable Manager → the in-plugin update runs (DQ8 fallback)."""
    monkeypatch.setattr(m, "_usable_worktree_manager", lambda: None)
    monkeypatch.setattr(m, "_exec_worktree_manager",
                        lambda *a, **k: pytest.fail("no manager: must not hand off"))
    ran = {"v": False}
    monkeypatch.setattr(m, "_cmd_update_in_plugin",
                        lambda args: _record(ran, v=True))
    rc = m.cmd_update(_update_args())
    assert rc == 0
    assert ran["v"] is True


def test_bare_headless_ignores_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headless projects are never interactive: the seam does not apply even
    when the Manager is on PATH."""
    monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda proj: ("ext", None))
    monkeypatch.setattr(m, "_is_headless_project", lambda: True)
    monkeypatch.setattr(
        m, "_worktree_manager_health",
        lambda: pytest.fail("headless must not probe Manager"),
    )
    monkeypatch.setattr(m, "_exec_worktree_manager",
                        lambda mgr, project: pytest.fail("headless must not exec manager"))
    monkeypatch.setattr(m, "cmd_worktree_dispatch", lambda argv: 0)
    monkeypatch.setattr(cfg, "project_name", lambda: "ext")
    rc = m.main([])
    assert rc == 0


# ---------------------------------------------------------------------------
# pr-* family aliases / namespace (Phase 4)
# ---------------------------------------------------------------------------

def test_pr_create_alias_in_command_map() -> None:
    # pr-create resolves to the same handler as create-pr.
    assert m.COMMAND_MAP["pr-create"] is m.COMMAND_MAP["create-pr"]


def test_pr_create_parser_alias() -> None:
    # The parser accepts `pr-create` (argparse alias of create-pr).
    args = m.build_parser().parse_args(["pr-create", "--title", "x"])
    assert args.command in ("pr-create", "create-pr")


def test_pr_status_no_live_flag() -> None:
    args = m.build_parser().parse_args(["pr-status", "--no-live"])
    assert args.no_live is True

    args2 = m.build_parser().parse_args(["pr-status"])
    assert args2.no_live is False


def test_pr_namespace_routes_create_to_create_pr() -> None:
    assert m._PR_NAMESPACE["create"] == "create-pr"


def test_run_verb_does_not_shadow_subcommand_dest() -> None:
    # Regression: the `run` verb's REMAINDER positional must NOT reuse the
    # dest `command` -- that is the subparsers dest holding the subcommand name.
    # A collision made `args.command` a list and crashed dispatch.
    args = m.build_parser().parse_args(["run", "copilot-extensions", "create", "--json"])
    assert args.command == "run"
    assert args.inner_command == ["copilot-extensions", "create", "--json"]


def test_run_verb_single_string_form() -> None:
    args = m.build_parser().parse_args(["run", "copilot-extensions create --json"])
    assert args.command == "run"
    assert args.inner_command == ["copilot-extensions create --json"]


def test_run_registered_in_command_map() -> None:
    assert m.COMMAND_MAP["run"] is m.cmd_run
    assert m._WORKTREE_VERBS.get("run") == "run"


def test_claimant_liveness_parser_and_registration() -> None:
    args = m.build_parser().parse_args(
        ["claimant-liveness", "anomalous-potato/test-chamber/wt-A#s1", "--json"])
    assert args.command == "claimant-liveness"
    assert args.owner_ref == "anomalous-potato/test-chamber/wt-A#s1"
    assert args.json is True
    assert m.COMMAND_MAP["claimant-liveness"] is m.cmd_claimant_liveness
    assert m._WORKTREE_VERBS.get("claimant-liveness") == "claimant-liveness"


def test_session_tail_parser_and_registration() -> None:
    args = m.build_parser().parse_args(["session-tail", "sess-1", "--limit", "4", "--json"])
    assert args.command == "session-tail"
    assert args.session_id == "sess-1"
    assert args.limit == 4
    assert args.json is True
    assert m.COMMAND_MAP["session-tail"] is m.cmd_session_tail
    assert "session-tail" in m._NO_PROJECT_COMMANDS


def test_claimant_liveness_json_output(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import argparse

    monkeypatch.setattr(claimant, "local_claimant_alive",
                        lambda ref: False)
    rc = m.cmd_claimant_liveness(argparse.Namespace(
        owner_ref="emancipation-cube/test-chamber/wt-A", json=True))
    assert rc == 0
    import json as _json
    out = _json.loads(capfd.readouterr().out)
    assert out["alive"] is False
    assert out["owner_ref"] == "emancipation-cube/test-chamber/wt-A"


def test_codename_lookup_parser_and_registration() -> None:
    args = m.build_parser().parse_args(
        ["codename-lookup", "sturdy-crate", "--json"])
    assert args.command == "codename-lookup"
    assert args.codename == "sturdy-crate"
    assert args.json is True
    assert m.COMMAND_MAP["codename-lookup"] is m.cmd_codename_lookup
    assert m._WORKTREE_VERBS.get("codename-lookup") == "codename-lookup"


def test_codename_lookup_json_found(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import argparse
    import json as _json

    monkeypatch.setattr(m, "resolve_worktree_id_by_codename",
                        lambda name: "wt-A" if name == "sturdy-crate" else None)
    rc = m.cmd_codename_lookup(argparse.Namespace(
        codename="sturdy-crate", json=True))
    assert rc == 0
    out = _json.loads(capfd.readouterr().out)
    assert out["found"] is True
    assert out["worktree_id"] == "wt-A"
    assert out["codename"] == "sturdy-crate"


def test_codename_lookup_json_not_found(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import argparse
    import json as _json

    monkeypatch.setattr(m, "resolve_worktree_id_by_codename", lambda name: None)
    rc = m.cmd_codename_lookup(argparse.Namespace(
        codename="unknown-name", json=True))
    assert rc == 0
    out = _json.loads(capfd.readouterr().out)
    assert out["found"] is False
    assert out["worktree_id"] is None


def test_codename_lookup_plain_mode(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    monkeypatch.setattr(m, "resolve_worktree_id_by_codename", lambda name: "wt-A")
    rc = m.cmd_codename_lookup(argparse.Namespace(
        codename="sturdy-crate", json=False))
    assert rc == 0
    assert "found -> wt-A" in capsys.readouterr().out


class TestResolveCodenameAnywhere:
    """pr-attribution-codenames Phase 3: local-then-cross-machine resolution
    shared by ``resolve --codename`` and ``embody --codename``."""

    def test_local_match_returns_id_no_remote_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(m, "resolve_worktree_id_by_codename",
                            lambda name: "wt-local")
        called = []
        import agent_worktrees.codename_reverse_lookup as crl
        monkeypatch.setattr(
            crl, "resolve_codename_cross_machine_unique",
            lambda *a, **k: called.append(1),
        )
        wt_id, error = m._resolve_codename_anywhere("sturdy-crate")
        assert wt_id == "wt-local"
        assert error is None
        assert called == []

    def test_remote_match_fails_closed_with_machine_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(m, "resolve_worktree_id_by_codename", lambda name: None)
        import agent_worktrees.codename_reverse_lookup as crl
        monkeypatch.setattr(
            crl, "resolve_codename_cross_machine_unique",
            lambda name, **k: crl.RemoteCodenameMatch(
                machine="borealis", worktree_id="wt-remote"),
        )
        wt_id, error = m._resolve_codename_anywhere("sturdy-crate")
        assert wt_id is None
        assert error is not None
        assert "borealis" in error
        assert "wt-remote" in error
        assert "not supported" in error

    def test_no_match_anywhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(m, "resolve_worktree_id_by_codename", lambda name: None)
        import agent_worktrees.codename_reverse_lookup as crl
        monkeypatch.setattr(
            crl, "resolve_codename_cross_machine_unique", lambda name, **k: None,
        )
        wt_id, error = m._resolve_codename_anywhere("nope")
        assert wt_id is None
        assert error is not None
        assert "No worktree found" in error

    def test_ambiguous_collision_surfaced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(m, "resolve_worktree_id_by_codename", lambda name: None)
        import agent_worktrees.codename_reverse_lookup as crl

        def _raise(name: str, **k: object) -> NoReturn:
            raise crl.AmbiguousCodenameError(name, [
                crl.RemoteCodenameMatch(machine="borealis", worktree_id="wt-1"),
                crl.RemoteCodenameMatch(machine="ember", worktree_id="wt-2"),
            ])
        monkeypatch.setattr(crl, "resolve_codename_cross_machine_unique", _raise)
        wt_id, error = m._resolve_codename_anywhere("sturdy-crate")
        assert wt_id is None
        assert error is not None
        assert "borealis" in error and "ember" in error


def test_embody_codename_remote_fails_closed(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import argparse
    import json as _json

    monkeypatch.setattr(m, "_resolve_codename_anywhere", lambda name: (
        None,
        "Codename 'sturdy-crate' resolves to worktree 'wt-remote' on "
        "machine 'borealis', not this machine. Resolve/embody it there "
        "directly (e.g. SSH to 'borealis') -- remote launch is not supported.",
    ))
    rc = m.cmd_embody(argparse.Namespace(
        codename="sturdy-crate", worktree_id=None, new=False,
    ))
    assert rc == 1
    out = _json.loads(capfd.readouterr().out)
    assert "borealis" in out["error"]
    assert "wt-remote" in out["error"]


def test_embody_codename_local_match_proceeds_past_selector_gate(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    import argparse
    import json as _json

    # A local match should NOT hit the "requires --worktree-id/--codename/
    # --new" gate -- verify raw_id is populated by checking the function
    # proceeds past it to config.load_config() (mocked to fail with a
    # distinct marker message) rather than returning the selector-gate error.
    monkeypatch.setattr(m, "_resolve_codename_anywhere",
                        lambda name: ("wt-local", None))

    def _raise(*a: object, **k: object) -> NoReturn:
        raise RuntimeError("stop-here-marker")
    monkeypatch.setattr(cfg, "load_config", _raise)
    rc = m.cmd_embody(argparse.Namespace(
        codename="sturdy-crate", worktree_id=None, new=False,
    ))
    assert rc == 1
    out = _json.loads(capfd.readouterr().out)
    assert out["error"] == "stop-here-marker"


def test_pr_research_dispatch_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # #225: pr-research reads live provider settings and prints the derived
    # policy matrix (read-only), via the config + provider seams.
    import json as _json

    from agent_worktrees import config as cfg
    from agent_worktrees import pr_contract as pc
    from agent_worktrees import providers as prov

    conf = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="github"),
        )},
    )
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: conf)

    class _P:
        def get_repo_policy(
            self, repo: str, *, default_branch: str = "", api_base: str = "",
            token: str | None = None,
        ) -> pc.RepoPolicy:
            return pc.RepoPolicy(supported=True, allow_squash=True,
                                 allow_auto_merge=True,
                                 required_approving_reviews=1)

    monkeypatch.setattr(prov, "get_provider", lambda name: _P())
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "tok")

    rc = m.cmd_pr_research_dispatch(["ThomasMichon/copilot-extensions", "--json"])
    assert rc == 0
    out = _json.loads(capsys.readouterr().out.strip())
    assert out["supported"] is True
    assert out["suggested_matrix"]["merge_strategy"] == "squash"
    assert out["suggested_matrix"]["prefer_auto_merge"] is True
    assert out["suggested_matrix"]["review_blocking"] is True


def test_pr_research_dispatch_unsupported_provider(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import json as _json

    from agent_worktrees import config as cfg
    from agent_worktrees import pr_contract as pc
    from agent_worktrees import providers as prov

    conf = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="gitea"),
        )},
    )
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: conf)

    class _P:
        def get_repo_policy(
            self, repo: str, *, default_branch: str = "", api_base: str = "",
            token: str | None = None,
        ) -> pc.RepoPolicy:
            return pc.RepoPolicy(supported=False, error="unsupported here")

    monkeypatch.setattr(prov, "get_provider", lambda name: _P())
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: None)

    rc = m.cmd_pr_research_dispatch(["o/r", "--json"])
    assert rc == 1
    out = _json.loads(capsys.readouterr().out.strip())
    assert out["supported"] is False
    assert out["suggested_matrix"] == {}
