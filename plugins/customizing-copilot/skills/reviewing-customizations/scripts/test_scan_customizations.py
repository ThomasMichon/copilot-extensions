"""Tests for scan-customizations.py -- the loaded-set purview + external-plugin
collision remediation (the reviewing-customizations enhancement).

Stdlib + pytest only. The script has a hyphenated filename, so it is imported
from its path via importlib.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).with_name("scan-customizations.py")
_spec = importlib.util.spec_from_file_location("scan_customizations", _SCRIPT)
assert _spec is not None and _spec.loader is not None
scan = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = scan          # dataclasses introspection needs this
_spec.loader.exec_module(scan)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _skill(dir_: Path, name: str, *, triggers: list[str] | None = None,
           folder: str | None = None, desc: str = "A test skill.") -> None:
    folder = folder or name
    d = dir_ / folder
    d.mkdir(parents=True, exist_ok=True)
    trig = ""
    if triggers:
        trig = "\n  Trigger phrases include:\n" + "\n".join(
            f"  - '{t}'" for t in triggers)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: >\n  {desc}{trig}\n---\n\n# {name}\n",
        encoding="utf-8",
    )


def _settings(
    repo: Path,
    enabled: dict[str, Any],
    marketplaces: dict[str, Any],
) -> None:
    p = repo / ".github" / "copilot" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "enabledPlugins": enabled, "extraKnownMarketplaces": marketplaces,
    }
    p.write_text(json.dumps(payload), encoding="utf-8")


def _marketplace(
    root: Path,
    name: str,
    *,
    plugin_root: str | None = None,
    entries: list[dict[str, Any]],
) -> None:
    path = root / ".github" / "plugin" / "marketplace.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"name": name, "plugins": entries}
    if plugin_root is not None:
        manifest["metadata"] = {"pluginRoot": plugin_root}
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _installed_plugin(root: Path, mkt: str, name: str, *,
                      triggers: list[str] | None = None,
                      repository: str | None = None,
                      version: str = "1.2.3") -> None:
    pdir = root / mkt / name
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    _skill(pdir / "skills", name, triggers=triggers)
    manifest = {"name": name, "version": version}
    if repository:
        manifest["repository"] = repository
    (pdir / "plugin.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )


def _write_output_free_bootstrap(plugin: Path) -> None:
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "bootstrap-check.sh").write_text(
        "#!/usr/bin/env bash\n"
        "set -u\n"
        "session_start_json_emitted=0\n"
        "emit_session_start_json() {\n"
        "  if [ \"${session_start_json_emitted:-0}\" -eq 0 ]; then\n"
        "    printf '{}'\n"
        "    session_start_json_emitted=1\n"
        "  fi\n"
        "}\n"
        "trap 'emit_session_start_json' EXIT\n"
        "echo '[diagnostic]' >&2\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (scripts / "bootstrap-check.ps1").write_text(
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        "$script:SessionStartJsonEmitted = $false\n"
        "function Write-SessionStartJson {\n"
        "    if (-not $script:SessionStartJsonEmitted) {\n"
        "        [Console]::Out.Write('{}')\n"
        "        $script:SessionStartJsonEmitted = $true\n"
        "    }\n"
        "}\n"
        "try {\n"
        "    [Console]::Error.WriteLine('[diagnostic]')\n"
        "} finally { Write-SessionStartJson }\n"
        "exit 0\n",
        encoding="utf-8",
    )


def _write_standard_writer(plugin: Path) -> None:
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "write-session-guidance.sh").write_text(
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        "root=\"${COPILOT_PLUGIN_ROOT:-$(cd -- \"$(dirname -- \"${BASH_SOURCE[0]}\")/..\" && pwd -P)}\"\n"
        "script=\"$root/scripts/write_session_guidance.py\"\n"
        "python=\"$(command -v python3 || command -v python || true)\"\n"
        "if [[ -z \"$python\" || ! -f \"$script\" ]]; then\n"
        "    printf '{}'\n"
        "    exit 0\n"
        "fi\n"
        "PYTHONPATH=\"\" \"$python\" \"$script\" || printf '{}'\n",
        encoding="utf-8",
    )
    (scripts / "write-session-guidance.ps1").write_text(
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        "$root = if ($env:COPILOT_PLUGIN_ROOT) { $env:COPILOT_PLUGIN_ROOT } else { Split-Path -Parent $PSScriptRoot }\n"
        "$script = Join-Path (Join-Path $root 'scripts') 'write_session_guidance.py'\n"
        "$python = Get-Command python -CommandType Application -All -ErrorAction SilentlyContinue | Select-Object -First 1\n"
        "if (-not $python -or -not (Test-Path -LiteralPath $script -PathType Leaf)) {\n"
        "    [Console]::Out.Write('{}')\n"
        "    exit 0\n"
        "}\n"
        "$env:PYTHONPATH = ''\n"
        "try {\n"
        "    & $python.Source $script\n"
        "    if ($LASTEXITCODE -ne 0) { [Console]::Out.Write('{}') }\n"
        "} catch {\n"
        "    [Console]::Out.Write('{}')\n"
        "}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (scripts / "write_session_guidance.py").write_text(
        "import sys\n"
        "sys.stdout.write(\"{}\")\n",
        encoding="utf-8",
    )


def _session_plugin(
    root: Path,
    marketplace: str,
    name: str,
    *,
    contributors: list[dict[str, Any]] | None = None,
    declaration: str = "complete",
    session_start: bool = True,
    create_commands: bool = True,
    side_effects: str | None = None,
    context_behavior: str | None = None,
) -> Path:
    plugin = root / marketplace / name
    plugin.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "version": "1.0.0",
        "hooks": "hooks.json",
    }
    if marketplace == "copilot-extensions":
        manifest["repository"] = scan.COPILOT_EXTENSIONS_SOURCE
    if declaration != "missing":
        manifest["sessionContext"] = "session-context.json"
    (plugin / "plugin.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (plugin / "hooks.json").write_text(
        json.dumps({
            "version": 1,
            "hooks": {
                "sessionStart": (
                    [{
                        "type": "command",
                        "bash": (
                            's="$COPILOT_PLUGIN_ROOT/scripts/bootstrap-check.sh"; '
                            'bash "$s"'
                        ),
                        "powershell": (
                            "$s = Join-Path $env:COPILOT_PLUGIN_ROOT "
                            "'scripts\\bootstrap-check.ps1'; & $s"
                        ),
                    }]
                    if session_start
                    else []
                ),
            },
        }),
        encoding="utf-8",
    )
    if session_start:
        _write_output_free_bootstrap(plugin)
    if declaration != "missing":
        if side_effects is None:
            side_effects = (
                "none" if contributors else "restart-safe-idempotent"
            )
        if context_behavior is None:
            context_behavior = "direct" if contributors else "none"
        payload = {
            "schema": scan.SESSION_CONTEXT_SCHEMA,
            "version": scan.SESSION_CONTEXT_VERSION,
            "complete": declaration == "complete",
            "sessionStart": {
                "sideEffects": side_effects,
                "context": context_behavior,
            },
            "contributors": contributors or [],
        }
        (plugin / "session-context.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        if create_commands:
            for contributor in contributors or []:
                for platform in ("bash", "powershell"):
                    argv = contributor.get(platform)
                    if not isinstance(argv, list) or not argv:
                        continue
                    relative = Path(str(argv[0]))
                    if relative.is_absolute() or ".." in relative.parts:
                        continue
                    command = plugin / relative
                    command.parent.mkdir(parents=True, exist_ok=True)
                    command.write_text("", encoding="utf-8")
    return plugin


def _pure_contributor(name: str = "ambient") -> dict[str, Any]:
    return {
        "id": name,
        "pure": True,
        "bash": ["scripts/emit-context.sh"],
        "powershell": ["scripts/emit-context.ps1"],
    }


def _isolate_user_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan.Path, "home", lambda: tmp_path / "empty-home")


# ---------------------------------------------------------------------------
# assemble_enabled_plugins
# ---------------------------------------------------------------------------

def test_assemble_directory_marketplace_is_controlled(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ai" / "cap" / "skills").mkdir(parents=True)
    _skill(repo / ".ai" / "cap" / "skills", "cap")
    (repo / ".ai" / "cap" / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}),
        encoding="utf-8",
    )
    _marketplace(
        repo / ".ai",
        "repo-plugins",
        entries=[{"name": "cap", "source": "cap"}],
    )
    _settings(repo, {"cap@repo-plugins": True},
              {"repo-plugins": {"source": {"source": "directory", "path": "./.ai"}}})
    srcs = scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
    )
    assert len(srcs) == 1
    assert srcs[0].controlled is True
    assert srcs[0].source == ""             # in-repo -> fixable here
    assert srcs[0].origin == "repo-plugins/cap"


def test_directory_marketplace_honors_plugin_root_and_entry_source(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    marketplace = repo / "local-marketplace"
    plugin = marketplace / "payloads" / "nested" / "capability"
    (plugin / "skills").mkdir(parents=True)
    _skill(plugin / "skills", "cap")
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "2.0.0"}),
        encoding="utf-8",
    )
    _marketplace(
        marketplace,
        "repo-plugins",
        plugin_root="payloads",
        entries=[{"name": "cap", "source": "nested/capability"}],
    )
    _settings(
        repo,
        {"cap@repo-plugins": True},
        {
            "repo-plugins": {
                "source": {
                    "source": "directory",
                    "path": "./local-marketplace",
                },
            },
        },
    )

    sources = scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
    )

    assert len(sources) == 1
    assert sources[0].payload_root == plugin.resolve()
    assert sources[0].controlled is True
    assert sources[0].version == "2.0.0"


def test_directory_marketplace_resolves_under_a_distinct_local_settings_key(
    tmp_path: Path,
) -> None:
    # The CLI keys a directory marketplace by its settings entry, so a repo can
    # register a catalog published as "repo-plugins" under a local-only id.
    repo = tmp_path / "repo"
    plugin = repo / ".ai" / "cap"
    (plugin / "skills").mkdir(parents=True)
    _skill(plugin / "skills", "cap")
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "3.0.0"}),
        encoding="utf-8",
    )
    _marketplace(
        repo / ".ai",
        "repo-plugins",
        entries=[{"name": "cap", "source": "cap"}],
    )
    _settings(
        repo,
        {"cap@repo-plugins-local": True},
        {
            "repo-plugins-local": {
                "source": {"source": "directory", "path": "./.ai"},
            },
        },
    )
    installed = tmp_path / "installed"

    sources = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )

    assert len(sources) == 1
    assert sources[0].origin == "repo-plugins-local/cap"
    assert sources[0].payload_root == plugin.resolve()
    assert sources[0].controlled is True
    assert sources[0].version == "3.0.0"


@pytest.mark.parametrize(
    ("entry_source", "manifest_name"),
    [
        ("../outside", "cap"),
        ("inside", "different-plugin"),
    ],
)
def test_directory_marketplace_rejects_escape_or_wrong_plugin_identity(
    tmp_path: Path,
    entry_source: str,
    manifest_name: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    marketplace = repo / "local-marketplace"
    plugin = (
        repo / "outside"
        if entry_source == "../outside"
        else marketplace / "inside"
    )
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        json.dumps({"name": manifest_name, "version": "1.0.0"}),
        encoding="utf-8",
    )
    _marketplace(
        marketplace,
        "repo-plugins",
        entries=[{"name": "cap", "source": entry_source}],
    )
    _settings(
        repo,
        {"cap@repo-plugins": True},
        {
            "repo-plugins": {
                "source": {
                    "source": "directory",
                    "path": "./local-marketplace",
                },
            },
        },
    )
    installed = tmp_path / "installed"
    _installed_plugin(installed, "repo-plugins", "cap")

    sources = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )

    assert sources[0].payload_root == installed / "repo-plugins" / "cap"
    assert sources[0].controlled is False


def test_local_settings_can_disable_base_plugin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    plugin = repo / ".ai" / "cap"
    (plugin / "skills").mkdir(parents=True)
    _skill(plugin / "skills", "cap")
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    marketplace = {
        "repo-plugins": {
            "source": {"source": "directory", "path": "./.ai"}
        }
    }
    (settings / "settings.json").write_text(json.dumps({
        "enabledPlugins": {"cap@repo-plugins": True},
        "extraKnownMarketplaces": marketplace,
    }), encoding="utf-8")
    (settings / "settings.local.json").write_text(json.dumps({
        "enabledPlugins": {"cap@repo-plugins": False},
    }), encoding="utf-8")

    assert scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
    ) == []


def test_agent_worktrees_repo_marketplace_resolves_via_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A marketplace declared via {"source": "agent-worktrees-repo", "repo":
    # "<name>"} resolves that repo's local checkout through the trusted
    # agent-worktrees registry (mocked here), then treats it exactly like a
    # directory marketplace rooted there -- portable across machines since
    # the declaration carries only a stable repo name, never an absolute path.
    other_repo = tmp_path / "other-repo-checkout"
    (other_repo / ".ai" / "cap" / "skills").mkdir(parents=True)
    _skill(other_repo / ".ai" / "cap" / "skills", "cap")
    (other_repo / ".ai" / "cap" / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8",
    )
    _marketplace(
        other_repo / ".ai",
        "other-marketplace",
        entries=[{"name": "cap", "source": "cap"}],
    )

    def fake_which(name: str) -> str | None:
        return "/usr/bin/agent-worktrees" if name == "agent-worktrees" else None

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[1:3] == ["repos", "find"]
        assert argv[3] == "other-repo-alias"
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"{other_repo}\n", stderr="",
        )

    monkeypatch.setattr(scan.shutil, "which", fake_which)
    monkeypatch.setattr(scan.subprocess, "run", fake_run)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "other-repo-alias",
                },
            },
        },
    )

    sources = scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
    )
    assert len(sources) == 1
    assert sources[0].payload_root == (other_repo / ".ai" / "cap").resolve()


def test_agent_worktrees_repo_marketplace_prefers_explicit_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller-supplied resolved command must win over `PATH` -- the whole
    point is not selecting a different marketplace/cell's ambient install."""
    other_repo = tmp_path / "other-repo-checkout"
    (other_repo / ".ai" / "cap" / "skills").mkdir(parents=True)
    _skill(other_repo / ".ai" / "cap" / "skills", "cap")
    (other_repo / ".ai" / "cap" / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8",
    )
    _marketplace(
        other_repo / ".ai",
        "other-marketplace",
        entries=[{"name": "cap", "source": "cap"}],
    )

    commands: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        if name == "agent-worktrees":
            return str(tmp_path / "wrong-cell" / "agent-worktrees")
        return None

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        assert argv[1:3] == ["repos", "find"]
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"{other_repo}\n", stderr="",
        )

    monkeypatch.setattr(scan.shutil, "which", fake_which)
    monkeypatch.setattr(scan.subprocess, "run", fake_run)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "other-repo-alias",
                },
            },
        },
    )

    resolved = str(tmp_path / "right-cell" / "agent-worktrees")
    sources = scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
        agent_worktrees_command=resolved,
    )
    assert len(sources) == 1
    assert commands and all(c[0] == resolved for c in commands)
    assert sources[0].origin == "other-marketplace/cap"
    # Cross-repo (repo dir isn't a parent of the resolved payload) -> external,
    # unlike an in-repo ./.ai directory marketplace which is "controlled".
    assert sources[0].controlled is False


@pytest.mark.parametrize(
    "break_it",
    ["no_cli", "cli_fails", "empty_output", "bad_repo_name", "not_a_directory"],
)
def test_agent_worktrees_repo_marketplace_unresolvable_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, break_it: str,
) -> None:
    repo_name = "not a valid name!" if break_it == "bad_repo_name" else "some-repo"

    def fake_which(name: str) -> str | None:
        if break_it == "no_cli":
            return None
        return "/usr/bin/agent-worktrees" if name == "agent-worktrees" else None

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if break_it == "cli_fails":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not found")
        if break_it == "empty_output":
            return subprocess.CompletedProcess(argv, 0, stdout="   \n", stderr="")
        if break_it == "not_a_directory":
            missing = tmp_path / "does-not-exist"
            return subprocess.CompletedProcess(argv, 0, stdout=f"{missing}\n", stderr="")
        raise AssertionError("fake_run should not be reached for this case")

    monkeypatch.setattr(scan.shutil, "which", fake_which)
    monkeypatch.setattr(scan.subprocess, "run", fake_run)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": repo_name,
                },
            },
        },
    )

    sources = scan.assemble_enabled_plugins(
        repo,
        installed_root=tmp_path / "none",
        home=tmp_path / "home",
    )
    # Unresolvable -> falls through to the generic installed-plugins
    # footprint (matching an ordinary unresolvable external marketplace),
    # never raises.
    assert len(sources) == 1
    assert sources[0].payload_root == tmp_path / "none" / "other-marketplace" / "cap"


def test_agent_worktrees_repo_explicit_unhostable_ps1_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicitly resolved .ps1 command with no PowerShell host must
    raise -- unlike the ambient-resolution failures above, it must NOT
    silently fall through to inspecting the unrelated installed-root
    footprint (that would be a marketplace/cell provenance mismatch, not a
    graceful degrade)."""
    if os.name != "nt":
        return
    monkeypatch.setattr(scan.shutil, "which", lambda _name: None)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "some-repo",
                },
            },
        },
    )

    with pytest.raises(ValueError, match="PowerShell"):
        scan.assemble_enabled_plugins(
            repo,
            installed_root=tmp_path / "none",
            home=tmp_path / "home",
            agent_worktrees_command=r"C:\right-cell\agent-worktrees.ps1",
        )


@pytest.mark.parametrize(
    "break_it",
    ["launch_error", "cli_fails", "empty_output", "not_a_directory"],
)
def test_agent_worktrees_repo_explicit_command_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, break_it: str,
) -> None:
    """Any failure of an *explicitly* supplied command must raise, not
    silently fall through to inspecting the unrelated installed-root
    footprint -- the same provenance-mismatch risk as the Windows .ps1
    case above, just for every other failure mode (a stale/wrong path,
    a CLI that errors, a timeout, ...)."""
    explicit = str(tmp_path / "right-cell" / "agent-worktrees")

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if break_it == "launch_error":
            raise OSError("no such file or directory")
        if break_it == "cli_fails":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")
        if break_it == "empty_output":
            return subprocess.CompletedProcess(argv, 0, stdout="   \n", stderr="")
        if break_it == "not_a_directory":
            missing = tmp_path / "does-not-exist"
            return subprocess.CompletedProcess(argv, 0, stdout=f"{missing}\n", stderr="")
        raise AssertionError("unreachable")

    monkeypatch.setattr(scan.subprocess, "run", fake_run)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "some-repo",
                },
            },
        },
    )

    with pytest.raises(ValueError, match="some-repo"):
        scan.assemble_enabled_plugins(
            repo,
            installed_root=tmp_path / "none",
            home=tmp_path / "home",
            agent_worktrees_command=explicit,
        )


def test_agent_worktrees_repo_blank_explicit_command_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicitly supplied but blank command (e.g. `--agent-worktrees-path
    ""`) must raise, not silently fall back to `shutil.which` -- `bool("")`
    is `False`, so a naive truthiness check would wrongly treat this as
    'no explicit command was given' and use ambient PATH."""
    monkeypatch.setattr(
        scan.shutil, "which", lambda _name: str(tmp_path / "wrong-cell" / "agent-worktrees")
    )

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "some-repo",
                },
            },
        },
    )

    with pytest.raises(ValueError, match="blank"):
        scan.assemble_enabled_plugins(
            repo,
            installed_root=tmp_path / "none",
            home=tmp_path / "home",
            agent_worktrees_command="",
        )


def test_main_forwards_agent_worktrees_path_with_from_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--agent-worktrees-path` must reach the real scanner CLI boundary
    (main()), not just the assembler function called directly -- a future
    change could parse the flag yet drop it before the actual call."""
    other_repo = tmp_path / "other-repo-checkout"
    (other_repo / ".ai" / "cap" / "skills").mkdir(parents=True)
    _skill(other_repo / ".ai" / "cap" / "skills", "cap")
    (other_repo / ".ai" / "cap" / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8",
    )
    _marketplace(
        other_repo / ".ai",
        "other-marketplace",
        entries=[{"name": "cap", "source": "cap"}],
    )

    commands: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        if name == "agent-worktrees":
            return str(tmp_path / "wrong-cell" / "agent-worktrees")
        return None

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"{other_repo}\n", stderr="",
        )

    monkeypatch.setattr(scan.shutil, "which", fake_which)
    monkeypatch.setattr(scan.subprocess, "run", fake_run)

    repo = tmp_path / "consuming-repo"
    repo.mkdir()
    _settings(
        repo,
        {"cap@other-marketplace": True},
        {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "other-repo-alias",
                },
            },
        },
    )
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True, exist_ok=True)
    (copilot / "config.json").write_text(
        json.dumps({"trustedFolders": [str(repo)]}), encoding="utf-8",
    )
    monkeypatch.setattr(scan.Path, "home", lambda: home)

    resolved = str(tmp_path / "right-cell" / "agent-worktrees")
    assert scan.main([
        str(repo), "--from-settings", "--agent-worktrees-path", resolved,
    ]) == 0

    assert commands, "agent-worktrees-repo resolution was never attempted"
    assert all(c[0] == resolved for c in commands), commands


def test_assemble_github_marketplace_is_external_with_source(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _installed_plugin(installed, "mymarket", "ext", triggers=["do a thing"])
    _settings(repo, {"ext@mymarket": True},
              {"mymarket": {"source": {"source": "github", "repo": "owner/mrepo"}}})
    srcs = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )
    assert len(srcs) == 1
    assert srcs[0].controlled is False
    assert srcs[0].source == "https://github.com/owner/mrepo"
    assert srcs[0].version == "1.2.3"


def test_assemble_source_falls_back_to_plugin_manifest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    # No marketplace source entry -> read repository from the plugin manifest.
    _installed_plugin(installed, "mkt", "ext", repository="https://github.com/o/r")
    _settings(repo, {"ext@mkt": True}, {})
    srcs = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )
    assert len(srcs) == 1 and srcs[0].source == "https://github.com/o/r"


def test_assemble_skips_disabled_and_missing_footprint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _installed_plugin(installed, "mkt", "present")
    _settings(repo, {"present@mkt": True, "absent@mkt": True, "off@mkt": False},
              {"mkt": {"source": {"source": "github", "repo": "o/r"}}})
    srcs = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )
    assert [s.origin for s in srcs] == ["mkt/absent", "mkt/present"]
    assert [s.payload_root.is_dir() for s in srcs] == [False, True]


def test_assemble_includes_hook_only_plugin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    plugin = installed / "mkt" / "hooks-only"
    plugin.mkdir(parents=True)
    (plugin / "hooks.json").write_text(
        json.dumps({"hooks": {"sessionStart": []}}), encoding="utf-8"
    )
    _settings(repo, {"hooks-only@mkt": True}, {})

    srcs = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )

    assert [source.origin for source in srcs] == ["mkt/hooks-only"]


def test_raw_plugin_discovery_includes_agent_and_hook_only_plugins(
    tmp_path: Path,
) -> None:
    installed = tmp_path / "installed"
    agent_only = installed / "mkt" / "agent-only"
    _agent(agent_only / "agents", "worker", desc="Worker.")
    hook_only = installed / "mkt" / "hook-only"
    hook_only.mkdir(parents=True)
    (hook_only / "hooks.json").write_text(
        json.dumps({"hooks": {"sessionStart": []}}), encoding="utf-8"
    )
    empty = installed / "mkt" / "empty"
    empty.mkdir(parents=True)

    sources = scan._sources_from_raw_dir(installed)

    assert [source.origin for source in sources] == [
        "mkt/agent-only",
        "mkt/hook-only",
    ]


# ---------------------------------------------------------------------------
# collision annotation for external plugins
# ---------------------------------------------------------------------------

def _run_with_sources(repo: Path, sources: list[Any]) -> Any:
    return scan.run(repo, sources)


def test_local_vs_external_collision_is_annotated(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".github" / "skills").mkdir(parents=True)
    _skill(repo / ".github" / "skills", "mine", triggers=["shared phrase"])
    installed = tmp_path / "installed"
    _installed_plugin(installed, "mkt", "ext", triggers=["shared phrase"],
                      repository="https://github.com/o/r")
    ext = scan.PluginSource(
        skills_root=installed / "mkt" / "ext" / "skills",
        origin="mkt/ext", controlled=False, source="https://github.com/o/r")
    report = _run_with_sources(repo, [ext])
    coll = [f for f in report.findings if f.check == "trigger-collision"]
    assert len(coll) == 1
    m = coll[0].message
    assert "shared phrase" in m
    assert "OUTSIDE this repo's control" in m
    assert "https://github.com/o/r" in m
    assert "contributing-to-copilot-extensions" in m  # the bridge pointer


def test_suite_source_skill_supersedes_installed_copy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    suite_skills = repo / "plugins" / "suite-skill" / "skills"
    _skill(suite_skills, "worker", triggers=["shared phrase"])
    installed = tmp_path / "installed" / "suite-skill"
    _skill(
        installed / "skills", "worker", triggers=["shared phrase"]
    )
    source = scan.PluginSource(
        skills_root=installed / "skills",
        origin="copilot-extensions/suite-skill",
        controlled=False,
        version="1.2.3",
    )

    report = _run_with_sources(repo, [source])

    assert not any(
        f.check == "trigger-collision" for f in report.findings
    )


def test_controlled_plugin_gets_full_checks(tmp_path: Path) -> None:
    """An in-repo (controlled) plugin is checked like an owned skill -- a
    name/folder mismatch is a BLOCKING finding, not reference-only silence."""
    repo = tmp_path / "repo"
    repo.mkdir()
    ai = tmp_path / "ai"
    (ai / "cap" / "skills").mkdir(parents=True)
    _skill(ai / "cap" / "skills", "wrongname", folder="cap")  # name != folder
    ctrl = scan.PluginSource(skills_root=ai / "cap" / "skills",
                             origin="repo-plugins/cap", controlled=True)
    report = _run_with_sources(repo, [ctrl])
    assert any(f.check == "name-folder-match" and f.severity == scan.BLOCKING
               for f in report.findings)


def test_external_plugin_is_reference_only(tmp_path: Path) -> None:
    """An external plugin's own frontmatter problems are NOT flagged (we don't
    own it) -- only its triggers participate in collision detection."""
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    # name != folder in the external plugin -> must NOT raise a finding.
    pdir = installed / "mkt" / "ext"
    (pdir / "skills" / "cap").mkdir(parents=True)
    (pdir / "skills" / "cap" / "SKILL.md").write_text(
        "---\nname: mismatch\ndescription: x\n---\n", encoding="utf-8")
    ext = scan.PluginSource(skills_root=pdir / "skills", origin="mkt/ext",
                            controlled=False, source="")
    report = _run_with_sources(repo, [ext])
    assert not any(f.check == "name-folder-match" for f in report.findings)


def test_controlled_plugin_agents_get_frontmatter_and_recursion_checks(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "cap"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "missing.agent.md").write_text(
        "# Missing frontmatter\n", encoding="utf-8"
    )
    (agents / "recursive.agent.md").write_text(
        "---\ndescription: Recursive.\nmcp-servers:\n  tool: {}\n---\n\n"
        "# Recursive\n",
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/cap",
        controlled=True,
    )

    report = scan.run(repo, [source])

    assert any(f.check == "agent-frontmatter" for f in report.findings)
    assert any(f.check == "mcp-readiness" for f in report.findings)
    assert any(f.check == "anti-recursion" for f in report.findings)


def test_controlled_plugin_without_agents_manifest_declaration_is_blocking(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "cap"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )
    # No plugin.json / .claude-plugin/plugin.json at all -- the manifest is
    # simply absent, which must still surface the finding (not merely a
    # falsy `agents` value).
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/cap",
        controlled=True,
    )

    report = scan.run(repo, [source])

    finding = next(
        f for f in report.findings if f.check == "agent-manifest-declaration"
    )
    assert finding.severity == scan.BLOCKING
    assert finding.path == str((agents / "worker.agent.md").resolve())
    assert "agents/*.agent.md" in finding.message
    assert '"agents": "agents/"' in finding.message


def test_external_plugin_without_agents_manifest_declaration_is_warning(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "installed" / "mkt" / "external"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="mkt/external",
        controlled=False,
        source="https://github.com/example/external",
        version="4.5.6",
    )

    report = scan.run(repo, [source])

    finding = next(
        f for f in report.findings if f.check == "agent-manifest-declaration"
    )
    assert finding.severity == scan.WARNING
    assert finding.path == "<plugin:mkt/external@4.5.6>/agents/worker.agent.md"
    assert "cannot edit its installed payload" in finding.message


def test_plugin_with_truthy_agents_manifest_declaration_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "cap"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "cap", "agents": "agents/"}),
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/cap",
        controlled=True,
    )

    report = scan.run(repo, [source])

    assert not any(
        f.check == "agent-manifest-declaration" for f in report.findings
    )


def test_agent_manifest_declaration_check_covers_frontmatter_less_agents(
    tmp_path: Path,
) -> None:
    """Regression: the manifest-declaration check must fire even for a plugin
    whose only agent file has no YAML frontmatter -- that file's per-file
    loop `continue`s immediately after the (separate) frontmatter check, so
    the manifest check must run before that early exit, not after it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "cap"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "missing.agent.md").write_text(
        "# Missing frontmatter\n", encoding="utf-8"
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/cap",
        controlled=True,
    )

    report = scan.run(repo, [source])

    assert any(f.check == "agent-frontmatter" for f in report.findings)
    assert any(
        f.check == "agent-manifest-declaration" for f in report.findings
    )


def test_task_capable_project_agent_requires_self_guard(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    finding = next(f for f in report.findings if f.check == "anti-recursion")
    assert finding.severity == scan.BLOCKING
    assert "`worker` agent" in finding.message


def test_explicit_owned_agent_root_adds_blocking_agent_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "services" / "document-intake-bureau" / "agents"
    agents.mkdir(parents=True)
    agent = agents / "document-intake-processor.agent.md"
    agent.write_text("# Missing frontmatter\n", encoding="utf-8")

    assert not any(
        finding.check == "agent-frontmatter"
        for finding in scan.run(repo).findings
    )

    roots = scan.resolve_owned_agent_roots(
        repo, ["services/document-intake-bureau/agents"],
    )
    report = scan.run(repo, owned_agent_roots=roots)

    finding = next(
        finding
        for finding in report.findings
        if finding.check == "agent-frontmatter"
    )
    assert finding.severity == scan.BLOCKING
    assert finding.path == str(agent.resolve())


def test_owned_agent_root_is_shallow_and_agent_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "services" / "example" / "agents"
    nested = agents / "nested"
    nested.mkdir(parents=True)
    (agents / "reader.agent.md").write_text(
        "---\ndescription: Reader.\ntools: ['read']\n---\n\n# Reader\n",
        encoding="utf-8",
    )
    (nested / "ignored.agent.md").write_text(
        "# Missing frontmatter\n", encoding="utf-8",
    )
    (agents / "README.md").write_text(
        "# Not an agent\n", encoding="utf-8",
    )

    roots = scan.resolve_owned_agent_roots(
        repo, ["services/example/agents"],
    )
    report = scan.run(repo, owned_agent_roots=roots)

    assert not any(
        finding.check == "agent-frontmatter"
        for finding in report.findings
    )


def test_owned_agent_root_rejects_traversal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    assert scan.main([
        str(repo),
        "--owned-agent-root",
        "../outside",
    ]) == 2
    assert "--owned-agent-root" in capsys.readouterr().err


def test_owned_agent_root_reports_missing_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    assert scan.main([
        str(repo),
        "--owned-agent-root",
        "missing",
    ]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_owned_agent_root_rejects_absolute_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()

    assert scan.main([
        str(repo),
        "--owned-agent-root",
        str(outside.resolve()),
    ]) == 2
    assert "repository-relative" in capsys.readouterr().err


def test_owned_agent_root_rejects_symlink_escape(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    link = repo / "service-agents"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    assert scan.main([
        str(repo),
        "--owned-agent-root",
        "service-agents",
    ]) == 2
    assert "must not be a symlink" in capsys.readouterr().err


def test_task_disabled_agent_is_exempt_from_self_guard(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "reader.agent.md").write_text(
        "---\n"
        "description: Reader.\n"
        "tools:\n"
        "  - read\n"
        "  - search\n"
        "---\n\n"
        "# Reader\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(f.check == "anti-recursion" for f in report.findings)


def test_scoped_wildcard_does_not_grant_task(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "reader.agent.md").write_text(
        "---\n"
        "description: Reader.\n"
        "tools: ['read', 'service/*']\n"
        "---\n\n"
        "# Reader\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(f.check == "anti-recursion" for f in report.findings)


def test_nested_mcp_tools_do_not_imply_task_is_disabled(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    tools: ['*']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "anti-recursion" for f in report.findings)


def test_coordinator_can_delegate_other_types_with_self_guard(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "coordinator.agent.md").write_text(
        "---\ndescription: Coordinator.\ntools: ['*']\n---\n\n"
        "Delegate bounded evidence work to research agents when authorized.\n"
        "Do NOT use the task tool to spawn another `coordinator` agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(f.check == "anti-recursion" for f in report.findings)


def test_claude_project_agents_receive_equivalent_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\n---\n\n# Worker\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(
        f.check == "anti-recursion"
        and f.severity == scan.BLOCKING
        and f.path.endswith("worker.agent.md")
        for f in report.findings
    )


def test_suite_plugin_agent_is_blocking_from_editable_source(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "plugins" / "suite-agent" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    finding = next(f for f in report.findings if f.check == "anti-recursion")
    assert finding.severity == scan.BLOCKING


def test_suite_source_agent_supersedes_installed_copy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "plugins" / "suite-agent" / "agents"
    agents.mkdir(parents=True)
    content = (
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n"
    )
    (agents / "worker.agent.md").write_text(content, encoding="utf-8")
    installed = tmp_path / "installed" / "suite-agent"
    installed_agents = installed / "agents"
    installed_agents.mkdir(parents=True)
    (installed_agents / "worker.agent.md").write_text(
        content, encoding="utf-8"
    )
    source = scan.PluginSource(
        skills_root=installed / "skills",
        origin="copilot-extensions/suite-agent",
        controlled=False,
        version="1.2.3",
    )

    report = scan.run(repo, [source])

    findings = [
        f for f in report.findings if f.check == "anti-recursion"
    ]
    assert len(findings) == 1
    assert findings[0].severity == scan.BLOCKING
    assert findings[0].path.endswith("worker.agent.md")
    assert not findings[0].path.startswith("<plugin:")


def test_agent_mcp_agent_requires_materialized_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp # cross-platform\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "mcp-fallback" for f in report.findings)


def test_agent_mcp_agent_with_fallback_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check in {"anti-recursion", "mcp-fallback"} for f in report.findings
    )


def test_agent_mcp_agent_rejects_negated_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. Do not use a materialized fallback.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "mcp-fallback" for f in report.findings)


def test_agent_mcp_agent_rejects_conditional_auth_opt_out(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health.\n"
        "Materialized CLI fallback: disabled because authorization uses a "
        "conditional gate.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "mcp-fallback-disabled" for f in report.findings)
    assert not any(f.check == "mcp-fallback" for f in report.findings)


def test_agent_mcp_agent_accepts_scoped_auth_warning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "On catalog failure use the materialized fleet. Never use a "
        "materialized fallback after authentication fails.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(f.check == "mcp-fallback" for f in report.findings)


def test_fallback_parser_rejects_common_negations() -> None:
    for phrase in (
        "You must not use the materialized fleet.",
        "You should not use the materialized fleet.",
        "You cannot use the materialized fleet.",
        "You may not fall back to the materialized fleet.",
        "Use no materialized fallback.",
        "Use neither the materialized fleet nor any CLI fallback.",
    ):
        assert not scan.has_mcp_fallback(phrase)


def test_has_disabled_mcp_fallback_marker_detects_the_obsolete_phrasing() -> None:
    assert scan.has_disabled_mcp_fallback_marker(
        "Materialized CLI fallback: disabled by the authorization gate."
    )
    assert scan.has_disabled_mcp_fallback_marker(
        "Materialized CLI fallback: disabled because authorization uses a "
        "conditional gate."
    )
    assert not scan.has_disabled_mcp_fallback_marker(
        "On catalog failure use the materialized fleet."
    )


def test_agent_mcp_agent_with_fallback_but_no_shell_tool_is_flagged(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['read', 'search', 'service/*']\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "mcp-fallback-needs-shell-tool" for f in report.findings)


def test_agent_mcp_agent_with_fallback_and_execute_tool_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['read', 'search', 'execute', 'service/*']\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-fallback-needs-shell-tool" for f in report.findings
    )


def test_agent_mcp_agent_with_unrestricted_tools_never_needs_shell_flag(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-fallback-needs-shell-tool" for f in report.findings
    )


@pytest.mark.guard
def test_mcp_server_narrow_tool_list_is_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools: ['*']\n"
        "  svc-b:\n"
        "    command: agent-mcp\n"
        "    tools: ['example_search', 'example_status']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "svc-b" in findings[0].message
    assert "example_search" in findings[0].message


@pytest.mark.guard
def test_mcp_server_wildcard_tool_list_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools: ['*']\n"
        "  svc-b:\n"
        "    command: agent-mcp\n"
        "    tools: ['*']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-server-tools-allowlist" for f in report.findings
    )


@pytest.mark.guard
def test_mcp_server_block_sequence_tool_list_is_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools:\n"
        "      - example_read\n"
        "      - example_write\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "example_read" in findings[0].message
    assert "example_write" in findings[0].message


@pytest.mark.guard
def test_mcp_server_block_sequence_with_leading_comment_is_flagged(tmp_path: Path) -> None:
    # A comment line before (or between) the sequence items must not cause
    # the parser to flush the pending list early and lose the items that
    # follow it.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools:\n"
        "      # a comment before the first item\n"
        "      - example_read\n"
        "      - example_write\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "example_read" in findings[0].message
    assert "example_write" in findings[0].message


@pytest.mark.guard
def test_mcp_server_empty_tool_list_is_flagged(tmp_path: Path) -> None:
    # An explicit empty allow-list grants zero tools -- strictly narrower
    # than ["*"], so it must be flagged too, not treated as "nothing to see."
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools: []\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1


@pytest.mark.guard
def test_mcp_server_block_sequence_with_comment_on_opener_line_is_consumed(
    tmp_path: Path,
) -> None:
    # A comment on the `tools:` opener line itself (not a leading comment
    # inside the sequence) must not be mistaken for an inline comment-only
    # value -- the real items that follow must still be consumed, and a
    # wildcard item there must not produce a false positive.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools:  # explanation\n"
        '      - "*"\n'
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-server-tools-allowlist" for f in report.findings
    )


@pytest.mark.guard
def test_mcp_server_narrow_tool_list_with_reasoned_marker_is_suppressed(tmp_path: Path) -> None:
    # The documented escape hatch: a narrowed list with a trailing reasoned
    # `# mcp-tools-allowlist: allow <reason>` comment is not flagged.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools: ['example_search']  # mcp-tools-allowlist: allow admin-tool gating\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-server-tools-allowlist" for f in report.findings
    )


@pytest.mark.guard
def test_mcp_server_narrow_tool_list_with_bare_marker_still_flags(tmp_path: Path) -> None:
    # A marker with no stated reason does not count -- same contract as
    # check-headless-launch.py's own escape-hatch comment.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    tools: ['example_search']  # mcp-tools-allowlist: allow\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert any(f.check == "mcp-server-tools-allowlist" for f in report.findings)


@pytest.mark.guard
def test_mcp_server_tools_entries_parsed_despite_trailing_comments(tmp_path: Path) -> None:
    # A trailing YAML comment on either the `mcp-servers:` opener or a
    # server-name line must not prevent the parser from entering that block
    # at all -- every narrowed list beneath it would otherwise silently
    # bypass the check entirely, not just the commented line itself.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:  # agent-mcp bridges\n"
        "  svc-a:  # the example service\n"
        "    command: agent-mcp\n"
        "    tools: ['example_search', 'example_status']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "example_search" in findings[0].message


@pytest.mark.guard
def test_mcp_server_quoted_name_is_recognized(tmp_path: Path) -> None:
    # A quoted YAML mapping key (`"svc-a":` or `'svc-a':`) is a valid server
    # name, but the server-entry regex previously accepted only bare names --
    # a quoted key meant `mcp_server_tool_entries()` returned no entry at
    # all, so a narrowed tools list beneath it silently bypassed the check.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        '  "svc-a":\n'
        "    command: agent-mcp\n"
        "    tools: ['example_search', 'example_status']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "example_search" in findings[0].message


@pytest.mark.guard
def test_mcp_server_deeply_indented_comment_does_not_corrupt_field_indent(
    tmp_path: Path,
) -> None:
    # A standalone full-line comment indented deeper than the server's real
    # fields must not be mistaken for establishing `field_indent` -- that
    # would make the real `tools:` line (at the server's actual field
    # indent) look "more deeply nested than the server's own fields" and
    # get silently skipped.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "        # a deeply indented standalone comment\n"
        "    command: agent-mcp\n"
        "    tools: ['example_search']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    findings = [f for f in report.findings if f.check == "mcp-server-tools-allowlist"]
    assert len(findings) == 1
    assert "example_search" in findings[0].message


@pytest.mark.guard
def test_mcp_server_nested_env_key_is_not_mistaken_for_tools(tmp_path: Path) -> None:
    # A same-named key nested one level deeper than the server's own direct
    # fields (e.g. inside an `env:` mapping) must never be mistaken for the
    # server's own `tools:` field.
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['*']\n"
        "mcp-servers:\n"
        "  svc-a:\n"
        "    command: agent-mcp\n"
        "    env:\n"
        "      TOOLS: enabled\n"
        "    tools: ['*']\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health. On catalog failure use the materialized fleet.\n"
        "Do NOT use the task tool to spawn another service agent.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        f.check == "mcp-server-tools-allowlist" for f in report.findings
    )


def test_external_plugin_agent_guard_is_origin_version_advisory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "installed" / "mkt" / "external"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.agent.md").write_text(
        "---\ndescription: Worker.\ntools: ['*']\n---\n\n# Worker\n",
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="mkt/external",
        controlled=False,
        source="https://github.com/example/external",
        version="4.5.6",
    )

    report = scan.run(repo, [source])

    finding = next(f for f in report.findings if f.check == "anti-recursion")
    assert finding.severity == scan.WARNING
    assert finding.path == (
        "<plugin:mkt/external@4.5.6>/agents/worker.agent.md"
    )
    assert "`mkt/external@4.5.6`" in finding.message
    assert "https://github.com/example/external" in finding.message
    assert "cannot edit its installed payload" in finding.message


def test_external_plugin_agent_mcp_checks_are_advisory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "installed" / "mkt" / "external"
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "description: Service.\n"
        "tools: ['read']\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: agent-mcp\n"
        "---\n\n"
        "# Service\n",
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="mkt/external",
        controlled=False,
        source="https://github.com/example/external",
        version="4.5.6",
    )

    report = scan.run(repo, [source])

    findings = {
        f.check: f for f in report.findings
        if f.check in {"mcp-readiness", "mcp-fallback"}
    }
    assert set(findings) == {"mcp-readiness", "mcp-fallback"}
    assert all(f.severity == scan.WARNING for f in findings.values())


def _mcp_plugin(
    plugin: Path,
    *,
    troubleshooting_skill: bool,
    dependency_section: bool,
) -> None:
    agents = plugin / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "name: service\n"
        "description: Service agent.\n"
        "tools: ['read']\n"
        "mcp-servers:\n"
        "  service:\n"
        "    command: service-mcp\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health and preserve the exact error.\n",
        encoding="utf-8",
    )
    readme = "# Service plugin\n"
    if dependency_section:
        readme += "\n## Dependencies & prerequisites\n\n- `service-mcp`\n"
    (plugin / "README.md").write_text(readme, encoding="utf-8")
    if troubleshooting_skill:
        _skill(
            plugin / "skills",
            "troubleshooting-service-mcp",
            triggers=["service mcp failed"],
            desc=(
                "Diagnose and repair Service MCP bridge startup, "
                "authentication, and catalog failures."
            ),
        )


def test_controlled_mcp_plugin_requires_recovery_skill_and_dependencies(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=False,
        dependency_section=False,
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/service",
        controlled=True,
    )

    report = scan.run(repo, [source])

    findings = {
        finding.check: finding
        for finding in report.findings
        if finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
    }
    assert set(findings) == {
        "mcp-troubleshooting-skill",
        "plugin-readme-dependencies",
    }
    assert all(finding.severity == scan.BLOCKING for finding in findings.values())


def test_controlled_mcp_plugin_with_recovery_contract_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / ".ai" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=True,
        dependency_section=True,
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/service",
        controlled=True,
    )

    report = scan.run(repo, [source])

    assert not any(
        finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
        for finding in report.findings
    )


def test_external_mcp_plugin_recovery_findings_are_advisory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "installed" / "mkt" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=False,
        dependency_section=False,
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="mkt/service",
        controlled=False,
        source="https://github.com/example/service",
        version="1.2.3",
    )

    report = scan.run(repo, [source])

    findings = {
        finding.check: finding
        for finding in report.findings
        if finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
    }
    assert set(findings) == {
        "mcp-troubleshooting-skill",
        "plugin-readme-dependencies",
    }
    assert all(finding.severity == scan.WARNING for finding in findings.values())
    assert all(
        "cannot edit its installed payload" in finding.message
        for finding in findings.values()
    )


def test_loose_project_mcp_agent_has_no_plugin_recovery_requirement(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    agents = repo / ".github" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\n"
        "name: service\n"
        "description: Service agent.\n"
        "tools: ['read']\n"
        "mcp-servers:\n"
        "  service: {}\n"
        "---\n\n"
        "## MCP Readiness\n"
        "Probe service_health and preserve the exact error.\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
        for finding in report.findings
    )


def test_suite_mcp_plugin_layout_gets_recovery_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    plugin = repo / "plugins" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=False,
        dependency_section=False,
    )

    report = scan.run(Path(str(repo)))

    checks = [
        finding.check
        for finding in report.findings
        if finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
    ]
    assert sorted(checks) == [
        "mcp-troubleshooting-skill",
        "plugin-readme-dependencies",
    ]


def test_mcp_recovery_check_is_deduplicated_per_plugin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    plugin = repo / ".ai" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=False,
        dependency_section=True,
    )
    second = plugin / "agents" / "second.agent.md"
    second.write_text(
        (plugin / "agents" / "service.agent.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/service",
        controlled=True,
    )

    report = scan.run(repo, [source])

    findings = [
        finding
        for finding in report.findings
        if finding.check == "mcp-troubleshooting-skill"
    ]
    assert len(findings) == 1


def test_non_troubleshooting_mcp_skill_does_not_satisfy_recovery(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    plugin = repo / ".ai" / "service"
    _mcp_plugin(
        plugin,
        troubleshooting_skill=False,
        dependency_section=True,
    )
    _skill(
        plugin / "skills",
        "using-service",
        triggers=["use service"],
        desc="Use the Service MCP bridge for normal data reads.",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/service",
        controlled=True,
    )

    report = scan.run(repo, [source])

    assert any(
        finding.check == "mcp-troubleshooting-skill"
        for finding in report.findings
    )


def test_readme_dependency_heading_requires_real_content(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "README.md").write_text(
        "# Plugin\n\n"
        "```markdown\n## Dependencies\n- fake\n```\n\n"
        "## Dependencies\n\n"
        "## Usage\n\nNothing here.\n",
        encoding="utf-8",
    )

    assert not scan.readme_documents_dependencies(plugin)


def test_readme_dependency_heading_counts_nested_subsections(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "README.md").write_text(
        "# Plugin\n\n"
        "## Dependencies\n\n"
        "### Required plugins\n\n"
        "- `agent-mcp`\n\n"
        "## Usage\n",
        encoding="utf-8",
    )

    assert scan.readme_documents_dependencies(plugin)


def test_generic_setup_bridge_skill_does_not_satisfy_mcp_recovery(
    tmp_path: Path,
) -> None:
    plugin = tmp_path / "plugin"
    _skill(
        plugin / "skills",
        "setting-up-service",
        triggers=["set up service"],
        desc="Set up the generic service bridge for normal use.",
    )

    assert not scan.has_mcp_troubleshooting_skill(plugin)


def test_non_mcp_plugin_agent_has_no_recovery_requirement(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "plugins" / "service" / "agents"
    agents.mkdir(parents=True)
    (agents / "service.agent.md").write_text(
        "---\nname: service\ndescription: Service agent.\ntools: ['read']\n"
        "---\n\n# Service\n",
        encoding="utf-8",
    )

    report = scan.run(repo)

    assert not any(
        finding.check in {
            "mcp-troubleshooting-skill",
            "plugin-readme-dependencies",
        }
        for finding in report.findings
    )


def test_controlled_plugin_text_files_get_secret_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = repo / "local-plugins" / "cap"
    plugin.mkdir(parents=True)
    secret = "abcdefghijklmnop"
    (plugin / "config.yaml").write_text(
        f"api_key: {secret}\n", encoding="utf-8"
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="repo-plugins/cap",
        controlled=True,
    )

    report = scan.run(repo, [source])

    findings = [f for f in report.findings if f.check == "secret"]
    assert len(findings) == 1
    assert secret not in findings[0].message


def test_manifest_declared_hook_path_is_inventoried(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "plugin"
    custom_hook = plugin / "hooks" / "session-start.json"
    custom_hook.parent.mkdir(parents=True)
    custom_hook.write_text(json.dumps({
        "hooks": {
            "sessionStart": [{"type": "command", "bash": "true"}],
        },
    }), encoding="utf-8")
    (plugin / "plugin.json").write_text(json.dumps({
        "name": "custom-hook",
        "hooks": "hooks/session-start.json",
    }), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="market/custom-hook",
    )

    assert scan._has_reviewable_payload(plugin)
    budget = scan.build_context_budget(repo, [source], home=tmp_path / "home")

    registrations = budget["hook_registrations"][
        "additional_context_capable"
    ]["registrations"]
    assert registrations[0]["path"] == (
        "<plugin:market/custom-hook>/hooks/session-start.json"
    )


def test_native_manifest_hook_path_wins_over_claude_fallback(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    native_hook = plugin / "hooks" / "native.json"
    fallback_hook = plugin / "hooks" / "fallback.json"
    native_hook.parent.mkdir(parents=True)
    native_hook.write_text("{}", encoding="utf-8")
    fallback_hook.write_text("{}", encoding="utf-8")
    (plugin / "plugin.json").write_text(json.dumps({
        "name": "native",
        "hooks": "hooks/native.json",
    }), encoding="utf-8")
    fallback_manifest = plugin / ".claude-plugin" / "plugin.json"
    fallback_manifest.parent.mkdir()
    fallback_manifest.write_text(json.dumps({
        "name": "fallback",
        "hooks": "hooks/fallback.json",
    }), encoding="utf-8")

    assert scan._plugin_hook_files(plugin) == {native_hook}


def test_manifest_hook_path_cannot_escape_plugin(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (plugin / "plugin.json").write_text(json.dumps({
        "name": "escaped",
        "hooks": "../outside.json",
    }), encoding="utf-8")

    assert scan._plugin_hook_files(plugin) == set()


def test_purely_local_collision_has_no_external_annotation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".github" / "skills").mkdir(parents=True)
    _skill(repo / ".github" / "skills", "a", triggers=["dup"])
    _skill(repo / ".github" / "skills", "b", triggers=["dup"])
    report = _run_with_sources(repo, [])
    coll = [f for f in report.findings if f.check == "trigger-collision"]
    assert len(coll) == 1
    assert "OUTSIDE this repo's control" not in coll[0].message


# ---------------------------------------------------------------------------
# session-start context composition
# ---------------------------------------------------------------------------

def test_same_named_external_plugin_does_not_use_editable_suite_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    _session_plugin(
        repo,
        "plugins",
        "shared-name",
        contributors=[_pure_contributor()],
    )
    installed = tmp_path / "installed"
    _session_plugin(
        installed,
        "external-market",
        "shared-name",
        declaration="missing",
    )
    _settings(repo, {"shared-name@external-market": True}, {})
    sources = scan.assemble_enabled_plugins(
        repo, installed_root=installed
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["plugins"] == [{
        "identity": "external-market/shared-name",
        "role": "legacy-direct-or-unknown",
        "session_start": "yes",
        "declaration": "missing",
        "possible_non_empty": "yes",
    }]


def test_suite_identity_uses_editable_plugin_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    editable = _session_plugin(
        repo,
        "plugins",
        "shared-name",
        contributors=[_pure_contributor()],
    )
    installed = tmp_path / "installed"
    _session_plugin(
        installed,
        "copilot-extensions",
        "shared-name",
        declaration="missing",
    )
    _settings(repo, {"shared-name@copilot-extensions": True}, {})
    sources = scan.assemble_enabled_plugins(
        repo, installed_root=installed
    )

    assert scan._editable_plugin_footprint(repo, sources[0]) == editable


def test_session_context_accepts_output_free_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    for name in ("session-file-writer", "provider-registration"):
        _session_plugin(installed, "copilot-extensions", name)
    _settings(
        repo,
        {
            "session-file-writer@copilot-extensions": True,
            "provider-registration@copilot-extensions": True,
        },
        {},
    )
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "output-free-stack"
    assert report.blocking == 0
    assert {
        entry["role"] for entry in inventory["plugins"]
    } == {"proven-output-free"}
    assert {
        entry["possible_non_empty"] for entry in inventory["plugins"]
    } == {"no"}


def test_named_bootstrap_check_with_json_only_stdout_is_output_free(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = _session_plugin(
        repo,
        "plugins",
        "session-file-writer",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="copilot-extensions/session-file-writer",
        controlled=True,
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, [source], report)

    assert scan._session_start_is_structurally_output_free(plugin) is True
    assert inventory["disposition"] == "output-free-stack"
    assert inventory["plugins"][0]["role"] == "proven-output-free"
    assert report.blocking == 0


@pytest.mark.parametrize(("line", "output_free"), [
    ('print(f"diagnostic: {error}", file=sys.stderr)', True),
    ('print("diagnostic", file = sys.stderr)', True),
    ('print("context for the model")', False),
    ('print("x", file=sys.stdout)', False),
    ('print("x", file=sys.stderr, end=""); print("leak")', False),
    ('print("leak"); print("diagnostic", file=sys.stderr)', False),
    ('print(print("leak"), file=sys.stderr)', False),
    ('print(\n    "diagnostic",\n    file=sys.stderr,\n)', True),
    ('emit = print\nemit("leak")', False),
    ('print("x", file=sys.stderr, **opts)', False),
    ('import builtins\nbuiltins.print("leak")', False),
    ('from builtins import print as emit\nemit("leak")', False),
    ('from builtins import *\nprint("leak", file=sys.stderr)', False),
    ('import builtins\nemit = builtins.print\nemit("leak")', False),
    ('import builtins\nemit = getattr(builtins, "print")\nemit("leak")', False),
    ('emit = __builtins__["print"]\nemit("leak")', False),
    ('print("unterminated', False),
    ('x = 1\x00', False),
], ids=["stderr", "stderr-spaced", "stdout", "explicit-stdout", "stderr-then-stdout",
        "stdout-then-stderr", "nested-stdout", "multiline-stderr", "aliased-print",
        "kwargs-destination", "attribute-print", "imported-print-alias",
        "builtins-star-import", "attribute-alias", "getattr-alias", "subscript-alias",
        "unparseable", "null-byte"])
def test_python_hook_stderr_diagnostics_stay_output_free(tmp_path: Path, line: str, output_free: bool) -> None:
    # stderr never reaches model context; a stdout print may.
    script = tmp_path / "hook.py"
    script.write_text(f"import sys\n{line}\n", encoding="utf-8")
    assert scan._script_has_output_free_contract(script) is output_free


def test_session_context_accepts_standard_writer_without_declaration(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = _session_plugin(
        repo,
        "plugins",
        "session-file-writer",
        declaration="missing",
    )
    hooks = json.loads((plugin / "hooks.json").read_text(encoding="utf-8"))
    entry = hooks["hooks"]["sessionStart"][0]
    entry["bash"] = (
        's="$COPILOT_PLUGIN_ROOT/scripts/write-session-guidance.sh"; '
        'bash "$s"'
    )
    entry["powershell"] = (
        "$s = Join-Path $env:COPILOT_PLUGIN_ROOT "
        "'scripts\\write-session-guidance.ps1'; & $s"
    )
    (plugin / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    _write_standard_writer(plugin)
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="copilot-extensions/session-file-writer",
        controlled=True,
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, [source], report)

    assert inventory["disposition"] == "output-free-stack"
    assert inventory["plugins"][0]["role"] == "proven-output-free"
    assert report.blocking == 0


def test_named_bootstrap_check_with_stdout_text_is_rejected(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = _session_plugin(
        repo,
        "plugins",
        "provider-registration",
    )
    scripts = plugin / "scripts"
    (scripts / "bootstrap-check.sh").write_text(
        "#!/usr/bin/env bash\n"
        "echo 'Updating runtime payload...'\n"
        "printf '{}'\n",
        encoding="utf-8",
    )
    (scripts / "bootstrap-check.ps1").write_text(
        "Write-Host 'Updating runtime payload...'\n"
        "[Console]::Out.Write('{}')\n",
        encoding="utf-8",
    )
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="copilot-extensions/provider-registration",
        controlled=True,
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, [source], report)

    assert scan._session_start_is_structurally_output_free(plugin) is False
    assert inventory["plugins"][0]["role"] == "legacy-direct-or-unknown"
    assert inventory["plugins"][0]["possible_non_empty"] == "yes"


def test_suppressed_maintenance_invocation_alongside_standard_writer_is_output_free(
    tmp_path: Path,
) -> None:
    """A second sessionStart entry that fires an arbitrary fire-and-forget
    maintenance script (e.g. an idempotent installer 'ensure' re-run) is
    output-free when every stream from that invocation is redirected to null
    and the command unconditionally ends with the canonical empty-JSON
    literal -- matching agent-index's real hooks.json shape
    (ThomasMichon/copilot-extensions#3429)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = _session_plugin(repo, "plugins", "agent-index-like")
    hooks = json.loads((plugin / "hooks.json").read_text(encoding="utf-8"))
    hooks["hooks"]["sessionStart"][0]["bash"] = (
        's="$COPILOT_PLUGIN_ROOT/scripts/write-session-guidance.sh"; bash "$s"'
    )
    hooks["hooks"]["sessionStart"][0]["powershell"] = (
        "$s = Join-Path $env:COPILOT_PLUGIN_ROOT "
        "'scripts\\write-session-guidance.ps1'; & $s"
    )
    hooks["hooks"]["sessionStart"].append({
        "type": "command",
        "bash": (
            'r="${COPILOT_PLUGIN_ROOT:-$PWD}"; s="$r/scripts/install.sh"; '
            'if [ -f "$s" ]; then bash "$s" ensure >/dev/null 2>&1 || true; fi; '
            "printf '{}'"
        ),
        "powershell": (
            "$r = $env:COPILOT_PLUGIN_ROOT; $s = (Join-Path $r 'scripts\\install.ps1'); "
            "try { if (Test-Path -LiteralPath $s -PathType Leaf) { & $s ensure *> $null } } "
            "catch {}; [Console]::Out.Write('{}')"
        ),
    })
    (plugin / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    _write_standard_writer(plugin)
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="copilot-extensions/agent-index-like",
        controlled=True,
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, [source], report)

    assert scan._session_start_is_structurally_output_free(plugin) is True
    assert inventory["disposition"] == "output-free-stack"
    assert inventory["plugins"][0]["role"] == "proven-output-free"
    assert report.blocking == 0


def test_suppressed_maintenance_invocation_without_guaranteed_tail_is_rejected(
    tmp_path: Path,
) -> None:
    """The suppressed-invocation acceptance path requires the command to
    unconditionally end with the canonical empty-JSON literal -- redirecting
    output alone is not sufficient, since a command that could still emit
    something else afterward is not provably output-free."""
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = _session_plugin(repo, "plugins", "half-suppressed")
    hooks = json.loads((plugin / "hooks.json").read_text(encoding="utf-8"))
    hooks["hooks"]["sessionStart"][0]["bash"] = (
        'r="${COPILOT_PLUGIN_ROOT:-$PWD}"; s="$r/scripts/install.sh"; '
        'if [ -f "$s" ]; then bash "$s" ensure >/dev/null 2>&1 || true; fi; '
        "echo done; printf '{}'"
    )
    hooks["hooks"]["sessionStart"][0]["powershell"] = (
        "$r = $env:COPILOT_PLUGIN_ROOT; $s = (Join-Path $r 'scripts\\install.ps1'); "
        "try { if (Test-Path -LiteralPath $s -PathType Leaf) { & $s ensure *> $null } } "
        "catch {}; Write-Host 'done'; [Console]::Out.Write('{}')"
    )
    (plugin / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="copilot-extensions/half-suppressed",
        controlled=True,
    )
    report = scan.Report()

    inventory = scan.scan_session_context(repo, [source], report)

    assert scan._session_start_is_structurally_output_free(plugin) is False
    assert inventory["plugins"][0]["role"] == "legacy-direct-or-unknown"


def test_session_context_accepts_one_declared_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _session_plugin(
        installed,
        "copilot-extensions",
        "ambient-policy",
        contributors=[_pure_contributor()],
    )
    _session_plugin(
        installed,
        "copilot-extensions",
        "session-file-writer",
    )
    _settings(
        repo,
        {
            "ambient-policy@copilot-extensions": True,
            "session-file-writer@copilot-extensions": True,
        },
        {},
    )
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "single-possible-output"
    assert report.blocking == 0
    output = next(
        entry for entry in inventory["plugins"]
        if entry["identity"] == "copilot-extensions/ambient-policy"
    )
    assert output["role"] == "complete-declared-output-capable"
    assert output["possible_non_empty"] == "yes"


@pytest.mark.parametrize("declaration", ["missing", "incomplete"])
def test_structurally_proven_hook_without_complete_declaration_is_output_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declaration: str,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _session_plugin(
        installed,
        "copilot-extensions",
        "legacy-policy",
        declaration=declaration,
    )
    _settings(repo, {"legacy-policy@copilot-extensions": True}, {})
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "output-free-stack"
    assert report.blocking == 0
    assert inventory["plugins"][0]["role"] == "proven-output-free"
    assert inventory["plugins"][0]["possible_non_empty"] == "no"


def test_invalid_output_declaration_does_not_claim_output_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    contributor = _pure_contributor()
    contributor["pure"] = False
    _session_plugin(
        installed,
        "copilot-extensions",
        "ambient-policy",
        contributors=[contributor],
    )
    _settings(repo, {"ambient-policy@copilot-extensions": True}, {})
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "single-possible-output"
    assert inventory["plugins"][0]["declaration"] == "incomplete"
    assert inventory["plugins"][0]["possible_non_empty"] == "yes"


def test_unknown_external_plugin_output_is_warning_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _settings(repo, {"opaque@external-market": True}, {})
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "indeterminate-stand-down"
    assert inventory["plugins"] == [{
        "identity": "external-market/opaque",
        "role": "legacy-direct-or-unknown",
        "session_start": "unknown",
        "declaration": "missing",
        "possible_non_empty": "unknown",
    }]
    assert report.blocking == 0
    warning = next(
        finding for finding in report.findings
        if finding.check == "session-context-unknown"
    )
    assert warning.severity == scan.WARNING


def test_unknown_external_plus_output_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _session_plugin(
        installed,
        "copilot-extensions",
        "ambient-policy",
        contributors=[_pure_contributor()],
    )
    _settings(
        repo,
        {
            "ambient-policy@copilot-extensions": True,
            "opaque@external-market": True,
        },
        {},
    )
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "unsafe-multiple-output"
    assert report.blocking > 0
    assert any(
        finding.check == "session-context-unknown"
        and finding.severity == scan.WARNING
        for finding in report.findings
    )
    assert any(
        finding.check == "session-context-collision"
        and finding.severity == scan.BLOCKING
        for finding in report.findings
    )


def test_multiple_possible_outputs_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_user_settings(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    for name in ("policy-a", "policy-b"):
        _session_plugin(
            installed,
            "copilot-extensions",
            name,
            contributors=[_pure_contributor(name)],
        )
    _settings(
        repo,
        {
            "policy-a@copilot-extensions": True,
            "policy-b@copilot-extensions": True,
        },
        {},
    )
    sources = scan.assemble_enabled_plugins(repo, installed_root=installed)
    report = scan.Report()

    inventory = scan.scan_session_context(repo, sources, report)

    assert inventory["disposition"] == "unsafe-multiple-output"
    assert any(
        finding.check == "session-context-collision"
        and finding.severity == scan.BLOCKING
        for finding in report.findings
    )


def test_python_output_free_contract_distinguishes_stderr_diagnostics(tmp_path: Path) -> None:
    script = tmp_path / "hook_client.py"
    for statement, expected in (
        ('print("diagnostic", file=sys.stderr)', True),
        ('print(\n    "diagnostic",\n    file=sys.stderr,\n)', True),
        ('diagnostic = "print( is not a call"', True),
        ('print("context")', False),
        ('print("context", file=sys.stdout)', False),
        ('print("context", file=stream)', False),
        ('builtins.print("context", file=sys.stderr)', False),
        ('print("diagnostic", file=sys.stderr', False),
    ):
        indented = "\n".join("    " + line for line in statement.splitlines())
        script.write_text(
            'import sys\nkind = "sessionStart"\nif kind == "sessionStart":\n'
            + indented + '\n    sys.stdout.write("{}")\n',
            encoding="utf-8",
        )
        assert scan._script_has_output_free_contract(script) is expected, statement


@pytest.mark.parametrize("suffix", [".sh", ".ps1"])
@pytest.mark.parametrize(
    "failure", [None, "stdout", "uncaptured-selector", "missing-legacy", "legacy-stdout", "different-delegate"],
)
def test_native_bootstrap_admission_preserves_verified_output_free_contract(
    tmp_path: Path, suffix: str, failure: str | None,
) -> None:
    repo = tmp_path / "repo"
    plugin = _session_plugin(repo, "plugins", "native-admission")
    bodies = {
        ".sh": """#!/usr/bin/env bash
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! mode="$(bash "$here/payload-mode.sh")"; then
    printf '{}'
    exit 126
fi
if [[ "$mode" == legacy ]]; then exec bash "$here/bootstrap-check.sh"; fi
[[ "$mode" == cell ]] || { printf '%s\\n' 'Unknown native installation mode' >&2; exit 126; }
printf '{}'
""",
        ".ps1": """$ErrorActionPreference = 'Stop'
try {
    $mode = & (Join-Path $PSScriptRoot 'payload-mode.ps1')
} catch {
    [Console]::Error.WriteLine("Bootstrap admission refused: $($_.Exception.Message)")
    [Console]::Out.Write('{}')
    exit 126
}
if ($mode -ceq 'legacy') {
    & (Join-Path $PSScriptRoot 'bootstrap-check.ps1')
    exit $LASTEXITCODE
}
if ($mode -cne 'cell') { throw 'Native installation admission returned an unknown mode' }
[Console]::Out.Write('{}')
""",
    }
    for extension, body in bodies.items():
        (plugin / "scripts" / f"bootstrap-check-admission{extension}").write_text(
            body, encoding="utf-8",
        )
    hooks = json.loads((plugin / "hooks.json").read_text())
    for platform in ("bash", "powershell"):
        entry = hooks["hooks"]["sessionStart"][0]
        entry[platform] = entry[platform].replace("bootstrap-check.", "bootstrap-check-admission.")
    (plugin / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    wrapper = plugin / "scripts" / f"bootstrap-check-admission{suffix}"
    legacy = plugin / "scripts" / f"bootstrap-check{suffix}"
    if failure == "stdout":
        with wrapper.open("a", encoding="utf-8") as stream:
            stream.write("\necho context\n" if suffix == ".sh" else "\nWrite-Output 'context'\n")
    elif failure == "uncaptured-selector":
        text = wrapper.read_text()
        text = text.replace('mode="$(bash "$here/payload-mode.sh")"', 'bash "$here/payload-mode.sh"')
        wrapper.write_text(text.replace("$mode = &", "&"), encoding="utf-8")
    elif failure == "missing-legacy":
        legacy.unlink()
    elif failure == "legacy-stdout":
        statement = "echo 'context'" if suffix == ".sh" else "Write-Output 'context'"
        legacy.write_text(
            legacy.read_text().replace("exit 0", statement + "\nexit 0"),
            encoding="utf-8",
        )
    elif failure == "different-delegate":
        wrapper.write_text(
            wrapper.read_text().replace(f"bootstrap-check{suffix}", f"other{suffix}"),
            encoding="utf-8",
        )
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="copilot-extensions/native-admission", controlled=True,
    )
    inventory = scan.scan_session_context(repo, [source], scan.Report())
    expected = failure is None
    assert scan._session_start_is_structurally_output_free(plugin) is expected
    assert inventory["plugins"][0]["possible_non_empty"] == ("no" if expected else "yes")
    assert inventory["plugins"][0]["role"] == (
        "proven-output-free" if expected else "legacy-direct-or-unknown"
    )


def test_suite_session_start_stack_is_output_free_without_authority() -> None:
    root = Path(__file__).resolve().parents[5]
    sources = []
    for plugin in sorted((root / "plugins").iterdir()):
        manifest = scan._load_json(plugin / "plugin.json")
        if not manifest:
            continue
        sources.append(scan.PluginSource(
            skills_root=plugin / "skills",
            origin=f"copilot-extensions/{plugin.name}",
            controlled=True,
        ))
    report = scan.Report()

    inventory = scan.scan_session_context(root, sources, report)

    assert inventory["disposition"] == "output-free-stack", inventory
    assert report.blocking == 0
    assert all(
        entry["possible_non_empty"] == "no"
        for entry in inventory["plugins"]
    )


# ---------------------------------------------------------------------------
# context-budget inventory
# ---------------------------------------------------------------------------

def _agent(dir_: Path, name: str, *, desc: str) -> None:
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / f"{name}.agent.md").write_text(
        f"---\ndescription: {desc}\n---\n\n# {name}\n",
        encoding="utf-8",
    )


def test_context_budget_counts_static_custom_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_bytes(b"repo guidance\r\n")
    nested = repo / "pkg"
    nested.mkdir()
    (nested / "AGENTS.md").write_text(
        "nested rule\n", encoding="utf-8", newline=""
    )
    (nested / "CLAUDE.md").write_text(
        "nested claude\n", encoding="utf-8", newline=""
    )
    (nested / "GEMINI.md").write_text(
        "nested gemini\n", encoding="utf-8", newline=""
    )
    (repo / "CLAUDE.md").write_text(
        "claude guidance\n", encoding="utf-8", newline=""
    )
    (repo / "GEMINI.md").write_text(
        "gemini guidance\n", encoding="utf-8", newline=""
    )
    custom_one = tmp_path / "instructions-one"
    custom_one.mkdir()
    (custom_one / "operator.instructions.md").write_text(
        "operator policy one\n", encoding="utf-8", newline="")
    (custom_one / "unrelated.md").write_text(
        "not an instruction payload\n", encoding="utf-8")
    custom_two = tmp_path / "instructions-two"
    custom_two.mkdir()
    (custom_two / "machine.instructions.md").write_text(
        "operator policy two\n", encoding="utf-8", newline=""
    )
    monkeypatch.setenv(
        "COPILOT_CUSTOM_INSTRUCTIONS_DIRS",
        f"{custom_one}{os.pathsep}{custom_two}",
    )
    home = tmp_path / "home"
    personal = home / ".copilot"
    personal.mkdir(parents=True)
    (personal / "copilot-instructions.md").write_text(
        "personal policy\n", encoding="utf-8", newline=""
    )

    _skill(repo / ".github" / "skills", "local", desc="Local description.")
    _agent(repo / ".github" / "agents", "local-agent",
           desc="Agent description.")

    plugin = tmp_path / "plugin"
    _skill(plugin / "skills", "enabled", desc="Enabled description.")
    _agent(plugin / "agents", "enabled-agent", desc="Enabled agent.")
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="market/enabled",
    )

    budget = scan.build_context_budget(repo, [source], home=home)
    static = budget["static_instruction_payloads"]
    assert len(static["repository_always_loaded_files"]) == 3
    assert len(static["repository_conditional_instruction_files"]) == 3
    assert len(static["personal_copilot_files"]) == 1
    assert len(static["custom_instruction_dir_files"]) == 2
    assert static["totals"]["characters"] == (
        len("repo guidance\r\n")
        + len("claude guidance\n")
        + len("gemini guidance\n")
        + len("nested rule\n")
        + len("nested claude\n")
        + len("nested gemini\n")
        + len("personal policy\n")
        + len("operator policy one\n")
        + len("operator policy two\n")
    )
    repo_agents = next(
        entry for entry in static["repository_always_loaded_files"]
        if entry["path"] == "AGENTS.md"
    )
    assert repo_agents["bytes"] == len(b"repo guidance\r\n")
    assert static["personal_copilot_files"][0]["path"] == (
        "<personal-copilot>/copilot-instructions.md"
    )
    assert {
        entry["path"] for entry in static["custom_instruction_dir_files"]
    } == {
        "<custom-instructions-1>/operator.instructions.md",
        "<custom-instructions-2>/machine.instructions.md",
    }
    metadata = budget["metadata_upper_bounds"]
    assert len(metadata["files"]) == 4
    assert any(
        entry["path"] == "<plugin:market/enabled>/skills/enabled/SKILL.md"
        for entry in metadata["files"]
    )
    assert metadata["totals"]["estimated_tokens"] > 0
    assert budget["token_estimate"] == {
        "heuristic": "ceil(unicode_characters / 4)",
        "characters_per_token": 4,
    }


def test_context_budget_counts_always_applied_plugin_rule_bodies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "plugin"
    rules = plugin / "rules"
    rules.mkdir(parents=True)
    body = "Always follow this policy.\n"
    (rules / "policy.mdc").write_text(
        f"---\ndescription: 'Policy'\nalwaysApply: true\n---\n{body}",
        encoding="utf-8", newline="",
    )
    (rules / "optional.mdc").write_text(
        "---\ndescription: 'Optional'\nalwaysApply: false\n---\nOn request only.\n",
        encoding="utf-8", newline="",
    )
    (rules / "notes.md").write_text(
        "---\nalwaysApply: true\n---\nNot a rule file.\n", encoding="utf-8",
    )
    source = scan.PluginSource(skills_root=plugin / "skills", origin="market/x")

    budget = scan.build_context_budget(repo, [source], home=tmp_path / "home")

    static = budget["static_instruction_payloads"]
    assert static["plugin_always_apply_rule_files"] == [
        {
            "path": "<plugin:market/x>/rules/policy.mdc",
            "characters": len(body),
            "bytes": len(body.encode("utf-8")),
            "words": 4,
            "estimated_tokens": (len(body) + 3) // 4,
        },
    ]
    assert static["totals"]["characters"] == len(body)
    assert budget["known_totals"]["characters"] == len(body)
    scan._print_context_budget(budget)
    row = next(
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("Plugin always-apply rules")
    )
    assert row.split()[3:5] == ["1", str(len(body))]


def test_context_budget_counts_a_plugin_rule_once_when_sources_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "plugin"
    (plugin / "rules").mkdir(parents=True)
    body = "Always follow this policy.\n"
    (plugin / "rules" / "policy.mdc").write_text(
        f"---\ndescription: 'Policy'\nalwaysApply: true\n---\n{body}",
        encoding="utf-8", newline="",
    )
    # --from-settings and --include-installed can both yield the same payload.
    from_settings = scan.PluginSource(skills_root=plugin / "skills", origin="market/x")
    from_installed = scan.PluginSource(skills_root=plugin / "skills", origin="installed/x")

    budget = scan.build_context_budget(
        repo, [from_settings, from_installed], home=tmp_path / "home",
    )

    static = budget["static_instruction_payloads"]
    assert len(static["plugin_always_apply_rule_files"]) == 1
    assert static["totals"]["characters"] == len(body)
    assert budget["known_totals"]["characters"] == len(body)


@pytest.mark.parametrize(
    ("manifest_path", "manifest", "rule_dir"),
    [
        (None, None, "rules"),
        ("plugin.json", {"rules": "policies"}, "policies"),
        (".claude-plugin/plugin.json", {"rules": "policies"}, "policies"),
    ],
    ids=["default-rules-dir", "manifest-rules-dir", "claude-plugin-manifest-rules-dir"],
)
def test_raw_plugin_dir_keeps_a_rule_only_plugin_in_the_context_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    manifest_path: str | None, manifest: dict[str, str] | None, rule_dir: str,
) -> None:
    monkeypatch.delenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed-plugins"
    plugin = installed / "market" / "rules-only"
    rules = plugin / rule_dir
    rules.mkdir(parents=True)
    if manifest_path is not None:
        manifest_file = plugin / manifest_path
        manifest_file.parent.mkdir(parents=True, exist_ok=True)
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    body = "Always follow this policy.\n"
    (rules / "policy.mdc").write_text(
        f"---\ndescription: 'Policy'\nalwaysApply: true\n---\n{body}",
        encoding="utf-8", newline="",
    )

    assert scan.main([
        str(repo), "--include-plugins", str(installed), "--context-budget", "--json",
    ]) == 0

    payload = json.loads(capsys.readouterr().out)
    rule_files = payload["context_budget"]["static_instruction_payloads"][
        "plugin_always_apply_rule_files"
    ]
    assert [entry["path"] for entry in rule_files] == [
        f"<plugin:market/rules-only>/{rule_dir}/policy.mdc",
    ]
    assert rule_files[0]["characters"] == len(body)


def test_metadata_inventory_covers_supported_repo_surfaces(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _skill(repo / ".claude" / "skills", "claude-skill")
    _skill(repo / ".agents" / "skills", "agents-skill")
    _agent(
        repo / ".claude" / "agents",
        "claude-agent",
        desc="Claude agent.",
    )
    plugin = repo / "plugins" / "local-plugin"
    _skill(plugin / "skills", "plugin-skill")
    source = scan.PluginSource(
        skills_root=plugin / "skills",
        origin="local/local-plugin",
        controlled=True,
    )

    budget = scan.build_context_budget(repo, [source], home=tmp_path / "home")
    paths = {
        entry["path"]
        for entry in budget["metadata_upper_bounds"]["files"]
    }

    assert ".claude/skills/claude-skill/SKILL.md" in paths
    assert ".agents/skills/agents-skill/SKILL.md" in paths
    assert ".claude/agents/claude-agent.agent.md" in paths
    assert (
        "<plugin:local/local-plugin>/skills/plugin-skill/SKILL.md"
        in paths
    )


def test_owned_agent_root_joins_context_budget_metadata(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agents = repo / "services" / "document-intake-bureau" / "agents"
    docs = repo / "services" / "document-intake-bureau" / "docs"
    agents.mkdir(parents=True)
    docs.mkdir(parents=True)
    _agent(
        agents,
        "document-intake-processor",
        desc="Document intake processor.",
    )
    (docs / "README.md").write_text(
        "# Service documentation\n", encoding="utf-8",
    )
    roots = scan.resolve_owned_agent_roots(
        repo, ["services/document-intake-bureau/agents"],
    )

    budget = scan.build_context_budget(
        repo,
        home=tmp_path / "home",
        owned_agent_roots=roots,
    )
    paths = {
        entry["path"]
        for entry in budget["metadata_upper_bounds"]["files"]
    }

    assert (
        "services/document-intake-bureau/agents/"
        "document-intake-processor.agent.md"
    ) in paths
    assert "services/document-intake-bureau/docs/README.md" not in paths


def test_default_budget_does_not_add_unenabled_repo_plugin_agents(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _agent(
        repo / "plugins" / "local-plugin" / "agents",
        "local-agent",
        desc="Local plugin agent.",
    )

    budget = scan.build_context_budget(repo, home=tmp_path / "home")
    paths = {
        entry["path"]
        for entry in budget["metadata_upper_bounds"]["files"]
    }

    assert "plugins/local-plugin/agents/local-agent.agent.md" not in paths


def test_custom_instruction_dirs_accept_comma_separator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "first.instructions.md").write_text("first", encoding="utf-8")
    (second / "second.instructions.md").write_text("second", encoding="utf-8")
    monkeypatch.setenv(
        "COPILOT_CUSTOM_INSTRUCTIONS_DIRS", f"{first},{second}"
    )

    budget = scan.build_context_budget(
        repo, home=tmp_path / "empty-home"
    )

    files = budget["static_instruction_payloads"][
        "custom_instruction_dir_files"
    ]
    assert [entry["path"] for entry in files] == [
        "<custom-instructions-1>/first.instructions.md",
        "<custom-instructions-2>/second.instructions.md",
    ]


def test_repo_instruction_walk_prunes_excluded_trees(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    nested = repo / "src"
    nested.mkdir()
    (nested / "AGENTS.md").write_text("included", encoding="utf-8")
    excluded = repo / "node_modules" / "package"
    excluded.mkdir(parents=True)
    (excluded / "AGENTS.md").write_text("excluded", encoding="utf-8")

    _, conditional = scan._repo_instruction_files(repo)

    assert conditional == {nested / "AGENTS.md"}


def test_context_budget_splits_hooks_without_executing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    user_hooks = home / ".copilot" / "hooks"
    user_hooks.mkdir(parents=True)
    plugin = tmp_path / "plugin"
    (plugin / "skills").mkdir(parents=True)
    marker = tmp_path / "hook-ran"
    hook = plugin / "hooks.json"
    hook.write_text(json.dumps({
        "version": 1,
        "hooks": {
            "sessionStart": [{
                "type": "command",
                "bash": f"touch {marker}",
                "powershell": f"New-Item '{marker}'",
            }, {
                "type": "prompt",
                "prompt": "Review the current session.",
            }],
            "preToolUse": [{
                "type": "command",
                "bash": f"touch {marker}",
            }],
        },
    }), encoding="utf-8")
    (user_hooks / "personal.json").write_text(json.dumps({
        "hooks": {
            "notification": [{"type": "command", "bash": f"touch {marker}"}],
        },
    }), encoding="utf-8")
    user_settings = home / ".copilot" / "settings.json"
    user_settings.write_text(json.dumps({
        "hooks": {
            "agentStop": [{"type": "command", "bash": f"touch {marker}"}],
        },
    }), encoding="utf-8")
    repo_settings = repo / ".github" / "copilot" / "settings.json"
    repo_settings.parent.mkdir(parents=True)
    repo_settings.write_text(json.dumps({
        "hooks": {
            "postToolUseFailure": [
                {"type": "command", "bash": f"touch {marker}"}
            ],
        },
    }), encoding="utf-8")
    local_settings = repo / ".github" / "copilot" / "settings.local.json"
    local_settings.write_text(json.dumps({
        "hooks": {
            "sessionStart": [
                {"type": "command", "bash": f"touch {marker}"}
            ],
        },
    }), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="market/plugin",
    )
    budget = scan.build_context_budget(repo, [source], home=home)
    hooks = budget["hook_registrations"]
    context_hooks = hooks["additional_context_capable"]
    prompt_hooks = hooks["prompt_hooks"]
    other_hooks = hooks["not_additional_context_capable"]
    assert context_hooks["count"] == 4
    assert context_hooks["emitted_payload_size"] == "unknown"
    assert {
        (entry["path"], entry["event"]) for entry in context_hooks["registrations"]
    } == {
        ("<plugin:market/plugin>/hooks.json", "sessionStart"),
        ("<personal-copilot>/hooks/personal.json", "notification"),
        (".github/copilot/settings.json", "postToolUseFailure"),
        (".github/copilot/settings.local.json", "sessionStart"),
    }
    assert prompt_hooks == {
        "count": 1,
        "payload_size": "unknown",
        "additional_context": False,
        "registrations": [{
            "path": "<plugin:market/plugin>/hooks.json",
            "source": "plugin:market/plugin",
            "event": "sessionStart",
            "index": 1,
            "type": "prompt",
            "payload_size": "unknown",
        }],
    }
    assert other_hooks["count"] == 2
    assert {
        (entry["path"], entry["event"]) for entry in other_hooks["registrations"]
    } == {
        ("<plugin:market/plugin>/hooks.json", "preToolUse"),
        ("<personal-copilot>/settings.json", "agentStop"),
    }
    assert not marker.exists()

    scan._print_context_budget(budget)
    output = capsys.readouterr().out
    assert "additionalContext hooks" in output
    assert "Prompt hooks" in output
    assert "payload size unknown (not additionalContext)" in output


def _write_session_file_hook(marker_dir_name: str) -> dict[str, Any]:
    """A sessionStart command hook that writes a session-scoped file.

    Mirrors the real facility write_session_guidance.py contract: it derives
    the session-state root from $HOME/$USERPROFILE (never a hardcoded path)
    and writes under instructions/<marker_dir_name>/.
    """
    session_id = "scan-customizations-dynamic-capture"
    bash = (
        f'mkdir -p "$HOME/.copilot/session-state/{session_id}/instructions/'
        f'{marker_dir_name}" && printf \'dynamic content\' > '
        f'"$HOME/.copilot/session-state/{session_id}/instructions/'
        f'{marker_dir_name}/topic.instructions.md"'
    )
    powershell = (
        f"New-Item -ItemType Directory -Force -Path "
        f"\"$env:USERPROFILE\\.copilot\\session-state\\{session_id}\\"
        f"instructions\\{marker_dir_name}\" | Out-Null; Set-Content -Path "
        f"\"$env:USERPROFILE\\.copilot\\session-state\\{session_id}\\"
        f"instructions\\{marker_dir_name}\\topic.instructions.md\" "
        f"-Value 'dynamic content' -NoNewline"
    )
    return {"type": "command", "bash": bash, "powershell": powershell}


def test_capture_dynamic_disabled_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    plugin = tmp_path / "plugin"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionStart": [_write_session_file_hook("plugin-x")]},
    }), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="market/plugin",
    )

    budget = scan.build_context_budget(repo, [source], home=home)
    dynamic = budget["dynamic_session_files"]
    assert dynamic == {
        "captured": False, "totals": {
            "characters": 0, "bytes": 0, "words": 0, "estimated_tokens": 0,
        }, "files": [], "errors": [],
    }
    assert not (home / ".copilot" / "session-state").exists()


def test_capture_dynamic_sandboxes_and_measures_session_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    plugin = tmp_path / "plugin"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionStart": [_write_session_file_hook("plugin-x")]},
    }), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="market/plugin",
    )

    budget = scan.build_context_budget(
        repo, [source], home=home, capture_dynamic=True,
    )
    dynamic = budget["dynamic_session_files"]
    assert dynamic["captured"] is True
    assert dynamic["errors"] == []
    assert len(dynamic["files"]) == 1
    entry = dynamic["files"][0]
    assert entry["path"] == "<session-instructions>/plugin-x/topic.instructions.md"
    assert entry["characters"] == len("dynamic content")
    assert dynamic["totals"]["characters"] == len("dynamic content")

    # The real home fixture is never touched -- only the disposable sandbox.
    assert not (home / ".copilot" / "session-state").exists()


def test_capture_dynamic_reports_hook_failures_without_raising(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    plugin = tmp_path / "plugin"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionStart": [{
            "type": "command",
            "bash": "exit 3",
            "powershell": "exit 3",
        }]},
    }), encoding="utf-8")
    source = scan.PluginSource(
        skills_root=plugin / "skills", origin="market/plugin",
    )

    budget = scan.build_context_budget(
        repo, [source], home=home, capture_dynamic=True,
    )
    dynamic = budget["dynamic_session_files"]
    assert dynamic["files"] == []
    assert len(dynamic["errors"]) == 1
    assert dynamic["errors"][0]["plugin"] == "plugin:market/plugin"
    assert "exit code" in dynamic["errors"][0]["detail"]


def test_capture_dynamic_skips_repo_and_user_hooks(tmp_path: Path) -> None:
    """Only plugin-owned sessionStart hooks run; repo/user ones never do."""
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    user_hooks = home / ".copilot" / "hooks"
    user_hooks.mkdir(parents=True)
    (user_hooks / "personal.json").write_text(json.dumps({
        "hooks": {"sessionStart": [_write_session_file_hook("user-plugin")]},
    }), encoding="utf-8")
    (repo / "hooks.json").write_text(json.dumps({
        "version": 1,
        "hooks": {"sessionStart": [_write_session_file_hook("repo-plugin")]},
    }), encoding="utf-8")

    budget = scan.build_context_budget(
        repo, [], home=home, capture_dynamic=True,
    )
    dynamic = budget["dynamic_session_files"]
    assert dynamic["files"] == []
    assert dynamic["errors"] == []


def test_json_context_budget_shape(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("abcde", encoding="utf-8")
    monkeypatch.delenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", raising=False)
    monkeypatch.setattr(scan.Path, "home", lambda: tmp_path / "empty-home")

    assert scan.main([str(repo), "--json", "--context-budget"]) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert set(payload["context_budget"]) == {
        "token_estimate",
        "static_instruction_payloads",
        "metadata_upper_bounds",
        "dynamic_session_files",
        "hook_registrations",
        "known_totals",
    }
    assert set(payload["context_budget"]["static_instruction_payloads"]) == {
        "totals",
        "repository_always_loaded_files",
        "repository_conditional_instruction_files",
        "personal_copilot_files",
        "custom_instruction_dir_files",
        "plugin_always_apply_rule_files",
    }
    totals = payload["context_budget"]["static_instruction_payloads"]["totals"]
    assert totals == {
        "characters": 5,
        "bytes": 5,
        "words": 1,
        "estimated_tokens": 2,
    }


def test_json_from_settings_includes_identity_role_inventory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    installed = home / ".copilot" / "installed-plugins"
    _session_plugin(
        installed,
        "copilot-extensions",
        "session-file-writer",
    )
    _settings(
        repo,
        {"session-file-writer@copilot-extensions": True},
        {},
    )
    copilot = home / ".copilot"
    copilot.mkdir(parents=True, exist_ok=True)
    (copilot / "config.json").write_text(
        json.dumps({"trustedFolders": [str(repo)]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(scan.Path, "home", lambda: home)

    assert scan.main([str(repo), "--json", "--from-settings"]) == 0

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["session_context"] == {
        "disposition": "output-free-stack",
        "plugins": [{
            "identity": "copilot-extensions/session-file-writer",
            "role": "proven-output-free",
            "session_start": "yes",
            "declaration": "complete",
            "possible_non_empty": "no",
        }],
    }
    assert payload["blocking"] == 0


def test_from_settings_ignores_untrusted_repository_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    installed = home / ".copilot" / "installed-plugins"
    _session_plugin(
        installed,
        "copilot-extensions",
        "session-file-writer",
    )
    _settings(
        repo,
        {"session-file-writer@copilot-extensions": True},
        {},
    )
    monkeypatch.setattr(scan.Path, "home", lambda: home)

    assert scan.main([str(repo), "--json", "--from-settings"]) == 0

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["session_context"]["plugins"] == []
    assert "do-not-report-this-command" not in output


def test_from_settings_reports_disabled_installed_mcp_bridge_collision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    installed = home / ".copilot" / "installed-plugins"
    _installed_plugin(installed, "market-a", "plugin-a")
    _installed_plugin(installed, "market-b", "plugin-b")
    for marketplace, plugin in (("market-a", "plugin-a"), ("market-b", "plugin-b")):
        agents = installed / marketplace / plugin / "agents"
        agents.mkdir(exist_ok=True)
        (agents / "demo.mcp.yaml").write_text(
            "server:\n  url: https://example.com\n",
            encoding="utf-8",
        )
    _settings(
        repo,
        {
            "plugin-a@market-a": True,
            "plugin-b@market-b": False,
        },
        {},
    )
    copilot = home / ".copilot"
    copilot.mkdir(parents=True, exist_ok=True)
    (copilot / "config.json").write_text(
        json.dumps({"trustedFolders": [str(repo)]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(scan.Path, "home", lambda: home)

    assert scan.main([str(repo), "--json", "--from-settings"]) == 0

    payload = json.loads(capsys.readouterr().out)
    findings = [
        finding for finding in payload["findings"]
        if finding["check"] == "mcp-bridge-collision"
    ]
    assert len(findings) == 1
    message = findings[0]["message"]
    assert "plugin-a@market-a (enabled)" in message
    assert "plugin-b@market-b (disabled)" in message
    assert "copilot plugin uninstall plugin-b@market-b" in message
    assert "delete installed-plugin directories manually" in message


def test_custom_instruction_tilde_uses_selected_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "selected-home"
    instructions = home / ".instructions"
    instructions.mkdir(parents=True)
    (instructions / "policy.instructions.md").write_text(
        "selected policy\n", encoding="utf-8"
    )
    monkeypatch.setenv(
        "COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "~/.instructions"
    )

    budget = scan.build_context_budget(repo, home=home)

    entries = budget["static_instruction_payloads"][
        "custom_instruction_dir_files"
    ]
    assert len(entries) == 1
    assert entries[0]["path"] == (
        "<custom-instructions-1>/policy.instructions.md"
    )


def test_json_without_context_budget_preserves_default_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    assert scan.main([str(repo), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert "context_budget" not in payload


# ---------------------------------------------------------------------------
# _plugin_commit (immutable-pin resolver, effort
# ambient-guidance-navigability, issue #3132)
# ---------------------------------------------------------------------------


def _run_git(cwd: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _git_available() -> bool:
    import shutil

    return shutil.which("git") is not None


def _clean_git_checkout(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test")
    (repo / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8"
    )
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "initial")


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_resolves_head_inside_a_git_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _clean_git_checkout(repo)

    sha = scan._plugin_commit(repo)

    assert len(sha) == 40
    assert all(ch in "0123456789abcdef" for ch in sha)


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_empty_with_a_modified_tracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _clean_git_checkout(repo)
    (repo / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.1"}), encoding="utf-8"
    )

    # A modified tracked file means the payload on disk no longer matches
    # HEAD -- pinning it would be a false claim of reproducibility.
    assert scan._plugin_commit(repo) == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_empty_with_an_untracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _clean_git_checkout(repo)
    (repo / "extra.json").write_text("{}", encoding="utf-8")

    # An untracked file within the payload is exactly as unproven as a
    # modification -- HEAD alone does not describe it.
    assert scan._plugin_commit(repo) == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_ignores_ambient_git_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    repo = tmp_path / "repo"
    _clean_git_checkout(repo)
    other_repo = tmp_path / "other"
    _clean_git_checkout(other_repo)

    # An inherited GIT_DIR/GIT_WORK_TREE pointing at a DIFFERENT repository
    # must never redirect this probe away from the `-C <footprint>` target.
    monkeypatch.setenv("GIT_DIR", str(other_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other_repo))

    sha = scan._plugin_commit(repo)
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    expected = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=clean_env,
    ).stdout.strip()

    assert sha == expected


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_empty_with_an_ignored_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _clean_git_checkout(repo)
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "add gitignore")
    (repo / "ignored.txt").write_text("stray content\n", encoding="utf-8")

    # An ignored file inside the payload is exactly as unproven against
    # HEAD as an untracked one -- the scanner does not consult
    # .gitignore, so plain `git status --porcelain` (which omits ignored
    # entries) would wrongly report this payload as clean.
    assert scan._plugin_commit(repo) == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_plugin_commit_detects_untracked_file_despite_local_config(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _clean_git_checkout(repo)
    _run_git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "extra.json").write_text("{}", encoding="utf-8")

    # `status.showUntrackedFiles=no` would otherwise hide a genuinely new,
    # uncommitted payload file from even the default untracked reporting --
    # --untracked-files=all must force full enumeration regardless.
    assert scan._plugin_commit(repo) == ""


def test_plugin_commit_empty_when_head_moves_during_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The clean check and rev-parse are two separate subprocesses with no
    # shared lock -- if HEAD moves between the "before" and "after" reads
    # (a concurrent commit/checkout), the payload's provenance is no longer
    # certain and must not be pinned.
    repo = tmp_path / "repo"
    calls = {"n": 0}

    def fake_head(_git: str, _footprint: Path) -> str:
        calls["n"] += 1
        return "a" * 40 if calls["n"] == 1 else "b" * 40

    monkeypatch.setattr(scan, "_git_head", fake_head)
    monkeypatch.setattr(scan, "_payload_is_clean", lambda _git, _footprint: True)
    monkeypatch.setattr(scan.shutil, "which", lambda _name: "git")

    assert scan._plugin_commit(repo) == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_assemble_never_pins_an_uncontrolled_directory_marketplace_source(
    tmp_path: Path,
) -> None:
    # A plain `directory` marketplace source is an arbitrary local path --
    # it could point at a payload copied into a subdirectory of some
    # entirely unrelated git repository (as it does here). footprint being
    # non-None alone must not be treated as trusted checkout provenance:
    # only `controlled` (this reviewing repo's own tree) or an
    # `agent-worktrees-repo` resolution qualify.
    repo = tmp_path / "repo"
    repo.mkdir()
    unrelated_checkout = tmp_path / "unrelated"
    plugin = unrelated_checkout / "payloads" / "cap"
    (plugin / "skills").mkdir(parents=True)
    _skill(plugin / "skills", "cap")
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8"
    )
    _marketplace(
        unrelated_checkout,
        "outside-plugins",
        plugin_root="payloads",
        entries=[{"name": "cap", "source": "cap"}],
    )
    _run_git(unrelated_checkout, "init", "-q")
    _run_git(unrelated_checkout, "config", "user.email", "test@example.com")
    _run_git(unrelated_checkout, "config", "user.name", "Test")
    _run_git(unrelated_checkout, "add", "-A")
    _run_git(unrelated_checkout, "commit", "-q", "-m", "add payload")
    _settings(
        repo,
        {"cap@outside-plugins": True},
        {
            "outside-plugins": {
                "source": {
                    "source": "directory",
                    "path": str(unrelated_checkout),
                },
            },
        },
    )

    sources = scan.assemble_enabled_plugins(
        repo, installed_root=tmp_path / "none", home=tmp_path / "home"
    )

    assert len(sources) == 1
    assert sources[0].controlled is False
    assert sources[0].is_local_checkout is False
    assert sources[0].commit == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_assemble_never_pins_an_installed_root_footprint(tmp_path: Path) -> None:
    # A plain installed-plugins footprint is a copied external payload with
    # no source-commit provenance of its own -- even when the installed
    # root happens to live inside an unrelated git checkout (as it does
    # here), assemble_enabled_plugins must never call _plugin_commit()
    # against it.
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _clean_git_checkout(installed)
    _installed_plugin(installed, "some-market", "cap")
    _run_git(installed, "add", "-A")
    _run_git(installed, "commit", "-q", "-m", "add plugin payload")
    _settings(repo, {"cap@some-market": True}, {})

    sources = scan.assemble_enabled_plugins(
        repo, installed_root=installed, home=tmp_path / "home"
    )

    assert len(sources) == 1
    assert sources[0].commit == ""


@pytest.mark.skipif(not _git_available(), reason="git is not installed")
def test_sources_from_raw_dir_never_pins_a_copied_payload(tmp_path: Path) -> None:
    installed = tmp_path / "installed"
    _clean_git_checkout(installed)
    _installed_plugin(installed, "some-market", "cap")
    _run_git(installed, "add", "-A")
    _run_git(installed, "commit", "-q", "-m", "add plugin payload")

    sources = scan._sources_from_raw_dir(installed)

    assert len(sources) == 1
    assert sources[0].commit == ""


def test_plugin_commit_empty_outside_a_git_checkout(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "plugin.json").write_text(
        json.dumps({"name": "cap", "version": "1.0.0"}), encoding="utf-8"
    )

    assert scan._plugin_commit(plain) == ""


def test_plugin_commit_empty_when_git_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan.shutil, "which", lambda _name: None)

    assert scan._plugin_commit(tmp_path) == ""


# Hook timeout checks are static declarations, not runtime admission decisions.
def _hook_timeout_document(root: Path, entries: list[dict[str, Any]], relative: str = 'hooks.json') -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'hooks': {'preToolUse': entries}}),
                    encoding='utf-8')
    return path


def _hook_timeout_findings(root: Path, sources: list[Any] | None = None) -> list[Any]:
    return [f for f in scan.run(root, sources).findings
            if f.check.startswith('hook-timeout')]


@pytest.mark.parametrize('timeout', [True, False, None, '5', 0, -1,
                                    float('nan'), float('inf'), [], {}])
def test_hook_timeout_rejects_explicit_invalid_owned_value(tmp_path: Path, timeout: object) -> None:
    path = _hook_timeout_document(tmp_path, [{'type': 'command',
        'bash': 'private-command-must-not-leak', 'timeoutSec': timeout}])
    findings = _hook_timeout_findings(tmp_path)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.severity == scan.BLOCKING
    assert finding.check == 'hook-timeout-invalid'
    assert str(path) in finding.path
    assert 'preToolUse[0]' in finding.message
    assert 'finite positive number' in finding.message
    assert 'private-command-must-not-leak' not in finding.message


@pytest.mark.parametrize('timeout', [0.25, 15, 1000000, 10 ** 400])
def test_hook_timeout_accepts_finite_positive_without_arbitrary_ceiling(tmp_path: Path, timeout: float) -> None:
    _hook_timeout_document(tmp_path, [{'bash': 'never-execute', 'timeoutSec': timeout}])
    assert _hook_timeout_findings(tmp_path) == []


def test_hook_timeout_legacy_missing_is_advisory_and_noncommand_is_untouched(tmp_path: Path) -> None:
    _hook_timeout_document(tmp_path, [
        {'bash': 'legacy-default'},
        {'type': 'prompt', 'prompt': 'example', 'timeoutSec': False},
        {'type': 'http', 'url': 'https://example.invalid', 'timeoutSec': 0},
    ])
    findings = _hook_timeout_findings(tmp_path)
    assert [(f.severity, f.check) for f in findings] == [
        (scan.WARNING, 'hook-timeout-missing')]
    assert 'host default' in findings[0].message


@pytest.mark.parametrize('relative', [
    '.github/hooks/guard.json', '.github/copilot/settings.json',
    '.github/copilot/settings.local.json', '.claude/settings.json',
    '.claude/settings.local.json', 'plugins/example/hooks.json',
])
def test_hook_timeout_scans_owned_registration_locations(tmp_path: Path, relative: str) -> None:
    _hook_timeout_document(tmp_path, [{'timeoutSec': 0}], relative)
    findings = _hook_timeout_findings(tmp_path)
    assert [(f.severity, f.check) for f in findings] == [
        (scan.BLOCKING, 'hook-timeout-invalid')]


@pytest.mark.parametrize('controlled', [False, True])
def test_hook_timeout_selected_plugin_findings_respect_ownership(tmp_path: Path, controlled: bool) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    payload = tmp_path / 'external' / 'cap'
    _hook_timeout_document(payload, [{'timeoutSec': 0}])
    source = scan.PluginSource(skills_root=payload / 'skills',
        origin='outside/cap', controlled=controlled, version='1.2.3',
        source='https://example.invalid/cap')
    findings = _hook_timeout_findings(root, [source])
    assert len(findings) == 1
    assert findings[0].severity == (scan.BLOCKING if controlled else scan.WARNING)
    assert 'outside/cap' in findings[0].message
    assert '1.2.3' in findings[0].message
    assert 'https://example.invalid/cap' in findings[0].message


def test_hook_timeout_controlled_declared_file_is_deduplicated(tmp_path: Path) -> None:
    payload = tmp_path / 'plugins' / 'cap'
    _hook_timeout_document(payload, [{'timeoutSec': 0}], 'hooks/owned.json')
    (payload / 'plugin.json').write_text(
        json.dumps({'name': 'cap', 'hooks': 'hooks/owned.json'}), encoding='utf-8')
    source = scan.PluginSource(skills_root=payload / 'skills',
        origin='local/cap', controlled=True)
    findings = _hook_timeout_findings(tmp_path, [source, source])
    assert len(findings) == 1
    assert findings[0].severity == scan.BLOCKING


def test_hook_timeout_reports_unreadable_json_without_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / 'hooks.json'
    path.write_text('{broken', encoding='utf-8')
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail('static hook review must not execute a subprocess')
    monkeypatch.setattr(scan.subprocess, 'run', forbidden)
    findings = _hook_timeout_findings(tmp_path)
    assert [(f.severity, f.check) for f in findings] == [
        (scan.WARNING, 'hook-timeout-unavailable')]
    _hook_timeout_document(tmp_path, [{'bash': 'must-never-run', 'timeoutSec': 3}])
    assert _hook_timeout_findings(tmp_path) == []


def test_hook_timeout_strict_cli_blocks_only_invalid_owned_declaration(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _hook_timeout_document(tmp_path, [{'timeoutSec': 0}])
    assert scan.main([str(tmp_path), '--strict', '--json']) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['blocking'] == 1
    assert payload['findings'][0]['check'] == 'hook-timeout-invalid'
    _hook_timeout_document(tmp_path, [{'bash': 'legacy-default'}])
    assert scan.main([str(tmp_path), '--strict', '--json']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['blocking'] == 0
    assert payload['findings'][0]['check'] == 'hook-timeout-missing'


def test_hook_timeout_editable_source_supersedes_stale_external(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    editable = root / 'plugins' / 'cap'
    _hook_timeout_document(editable, [{'timeoutSec': 3}])
    (editable / 'plugin.json').write_text(
        json.dumps({'name': 'cap'}), encoding='utf-8')
    external = tmp_path / 'installed' / 'cap'
    _hook_timeout_document(external, [{'timeoutSec': 0}])
    source = scan.PluginSource(skills_root=external / 'skills',
        origin='copilot-extensions/cap')
    assert _hook_timeout_findings(root, [source]) == []


@pytest.mark.parametrize('candidate,marketplace', [
    ('empty', 'copilot-extensions'),
    ('no-manifest', 'copilot-extensions'),
    ('wrong-manifest', 'copilot-extensions'),
    ('matching-manifest', 'other-marketplace'),
])
def test_hook_timeout_same_basename_never_hides_unrelated_plugin(
    tmp_path: Path, candidate: str, marketplace: str,
) -> None:
    root = tmp_path / 'repo'
    editable = root / 'plugins' / 'cap'
    editable.mkdir(parents=True)
    if candidate != 'empty':
        _hook_timeout_document(editable, [{'timeoutSec': 3}])
    if candidate in {'wrong-manifest', 'matching-manifest'}:
        (editable / 'plugin.json').write_text(
            json.dumps({'name': 'other' if candidate == 'wrong-manifest' else 'cap'}),
            encoding='utf-8')
    external = tmp_path / 'installed' / 'cap'
    path = _hook_timeout_document(external, [{'timeoutSec': 0}])
    source = scan.PluginSource(skills_root=external / 'skills',
        origin=f'{marketplace}/cap')
    findings = _hook_timeout_findings(root, [source])
    assert len(findings) == 1
    assert findings[0].severity == scan.WARNING
    assert findings[0].check == 'hook-timeout-invalid'
    assert findings[0].path == str(path)


@pytest.mark.parametrize('hook_type', ['command', 'prompt', 'http'])
def test_hook_timeout_compatibility_matcher_group_is_not_native_command(
    tmp_path: Path, hook_type: str,
) -> None:
    path = tmp_path / '.claude' / 'settings.json'
    path.parent.mkdir()
    entry = {'type': hook_type, 'timeout': 60}
    path.write_text(json.dumps({'hooks': {'PreToolUse': [
        {'matcher': '*', 'hooks': [entry]},
    ]}}), encoding='utf-8')
    assert _hook_timeout_findings(tmp_path) == []


def test_hook_timeout_compatibility_timeout_field_is_not_native_policy(tmp_path: Path) -> None:
    path = tmp_path / '.claude' / 'settings.json'
    path.parent.mkdir()
    path.write_text(json.dumps({'hooks': {'PreToolUse': [
        {'type': 'command', 'command': 'never-execute', 'timeout': 60},
    ]}}), encoding='utf-8')
    assert _hook_timeout_findings(tmp_path) == []


def test_hook_timeout_skips_group_without_hiding_flat_native_command(tmp_path: Path) -> None:
    _hook_timeout_document(tmp_path, [
        {'matcher': '*', 'hooks': [{'type': 'prompt', 'timeout': 60}]},
        {'type': 'command', 'timeoutSec': 0},
    ])
    findings = _hook_timeout_findings(tmp_path)
    assert len(findings) == 1
    assert findings[0].check == 'hook-timeout-invalid'
    assert 'preToolUse[1]' in findings[0].message
