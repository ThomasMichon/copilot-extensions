import json
import subprocess
from pathlib import Path
from typing import NoReturn, TypedDict, cast

import pytest
import yaml
from configuration_layers import ConfigurationError

from agent_mcp import config, configuration


class OwnerReport(TypedDict):
    schema: str
    version: int
    context: dict[str, str]
    repository_machine_root: str


def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding: str = "bound",
) -> tuple[Path, Path, Path, Path, Path, OwnerReport]:
    base, knowledge, local, machine = (tmp_path / part for part in ("base", "knowledge", "local", "machine"))
    for root in (base, knowledge, local, machine):
        root.mkdir()
    selected = tmp_path / "selected.mcp.yaml"
    selected.write_text("server:\n  type: http\n  url: https://example.invalid/mcp\ntimeout: 10\n", encoding="utf-8")
    context = {
        "repository_id": "repo-qualified", "execution_machine": "logical",
        "installation_cell": "cell", "binding": binding, "base_root": str(base),
    }
    if binding == "bound":
        context["knowledge_root"] = str(knowledge)
    report: OwnerReport = {
        "schema": "agent-worktrees.configuration", "version": 1, "context": context,
        "repository_machine_root": str(local),
    }
    monkeypatch.setattr(configuration, "owner_report", lambda root: report)
    monkeypatch.setattr(config, "OVERRIDES_DIR", machine)
    return selected, base, knowledge, local, machine, report


def write(root: Path, values: dict[str, object]) -> None:
    path = root / ".copilot-extensions" / "agent-mcp" / "bridges" / "selected.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(values), encoding="utf-8")


def test_native_mcp_loader_all_tiers_and_protected_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    write(base, {"timeout": 20, "retries": 2})
    write(knowledge, {"timeout": 30, "retries": 3})
    (machine / "selected.yaml").write_text("timeout: 40\nheaders:\n  X-Native: retained\n", encoding="utf-8")
    write(local, {"timeout": 50})
    result = config.load_config(str(selected))
    assert (result.timeout, result.retries) == (50, 3)
    assert result.server.url == "https://example.invalid/mcp"
    assert result.headers == {"X-Native": "retained"}
    assert result.source_path == selected
    metadata = cast(configuration.ConfigurationMetadata, result)
    assert metadata.configuration_provenance["/timeout"]["installation_cell"] == "cell"
    assert metadata.configuration_provenance["/timeout"]["source"]["root"] == str(local)


def test_native_kn_then_machine_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    write(knowledge, {"timeout": 30})
    assert config.load_config(str(selected)).timeout == 30
    (machine / "selected.json").write_text(json.dumps({"timeout": 40}), encoding="utf-8")
    assert config.load_config(str(selected)).timeout == 40


def test_native_unbound_default_and_explicit_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch, "unbound")
    write(knowledge, {"timeout": 999})
    assert config.load_config(str(selected)).timeout == 10
    report["context"]["binding"] = "unresolved"
    with pytest.raises(ConfigurationError, match="unresolved"):
        config.load_config(str(selected))


@pytest.mark.parametrize("protected", ["auth", "server", "headers", "routing", "decorators", "tools"])
def test_portable_timing_cannot_change_native_protected_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protected: str) -> None:
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    write(knowledge, {protected: {}})
    with pytest.raises(ValueError, match="cannot change"):
        config.load_config(str(selected))


def test_native_environment_idle_selector_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_MCP_BRIDGE_IDLE_TIMEOUT", "17")
    result = config.load_config(str(selected))
    assert result.idle_timeout == 17
    metadata = cast(configuration.ConfigurationMetadata, result)
    assert "/idle_timeout" not in metadata.configuration_provenance
    assert metadata.configuration_selectors == {"idle_timeout": "AGENT_MCP_BRIDGE_IDLE_TIMEOUT"}
    write(knowledge, {"idle_timeout": 18})
    assert config.load_config(str(selected)).idle_timeout == 18


def test_actual_absent_owner_preserves_unbound_explicit_bridge_without_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    for name in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "OVERRIDES_DIR", tmp_path / "absent-overrides")
    selected = tmp_path / "standalone.yaml"
    selected.write_text("server:\n  url: https://example.invalid/mcp\n", encoding="utf-8")

    def no_process(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("native config loading must not install or launch an optional owner")

    monkeypatch.setattr(subprocess, "run", no_process)
    result = config.load_config(str(selected))
    assert (result.timeout, result.retries) == (30.0, 1)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["standalone.yaml"]


def test_native_unready_legacy_owner_preserves_bridge_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from pathlib import Path

    home = tmp_path / "home"
    scripts = home / ".agent-mcp" / "scripts"
    scripts.mkdir(parents=True)
    for source in (Path(configuration.__file__).parents[2] / "scripts").glob("versioned_runtime*.py"):
        shutil.copy2(source, scripts / source.name)
    peer = home / ".agent-worktrees"
    fake_python = peer / "versions" / "1.0.0" / "Scripts" / "python.exe"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("not a completed runtime", encoding="utf-8")
    (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    for name in ("AGENT_MCP_HOME", "AGENT_RT_ROOT", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "OVERRIDES_DIR", tmp_path / "absent-overrides")
    selected = tmp_path / "bridge.yaml"
    selected.write_text("server:\n  url: https://example.invalid/mcp\n", encoding="utf-8")

    def no_process(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("an unready optional owner must not bootstrap")

    monkeypatch.setattr(subprocess, "run", no_process)
    assert config.load_config(str(selected)).timeout == 30.0
    assert (scripts / "versioned_runtime.py").is_file()
    assert configuration._legacy_report(tmp_path) is None


@pytest.mark.parametrize("implicit", [False, True])
@pytest.mark.parametrize("matching_cell", [False, True])
def test_real_loader_checks_delivered_cell_against_actual_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, implicit: bool, matching_cell: bool) -> None:
    real_report = configuration.owner_report
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(configuration, "owner_report", real_report)
    write(knowledge, {"timeout": 31})
    cell = tmp_path / "marketplaces" / "current-cell"
    own_root = cell / "plugins" / "agent-mcp"
    own_root.mkdir(parents=True)
    report["context"]["installation_cell"] = str(cell if matching_cell else tmp_path / "foreign-cell")
    calls = []

    def validate(owner: str, root: Path, raw: str) -> dict[str, str]:
        calls.append((owner, root, raw))
        assert root == own_root
        assert raw == str(own_root / "install.json")
        return {"cellRoot": str(cell), "pluginRoot": str(own_root)}

    monkeypatch.setattr(configuration._peer_launch, "validate_owner", validate)
    monkeypatch.setenv("AGENT_RT_ROOT", str(own_root))
    if implicit:
        monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    else:
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(own_root / "install.json"))
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(report))
    monkeypatch.chdir(base)
    if matching_cell:
        assert config.load_config(str(selected)).timeout == 31
    else:
        with pytest.raises(ConfigurationError, match="another installation cell"):
            config.load_config(str(selected))
    assert calls


@pytest.mark.parametrize("code,diagnostic", [
    (2, "unrecognized arguments: --configuration"),
    (2, "unknown option: --configuration"),
    (1, "binding refused"), (3, "binding unresolved"), (126, "owner refused"),
    (2, "unrecognized arguments: --unrelated"), (0, "malformed"),
])
def test_optional_older_peer_preserves_native_bridge_or_fails_real_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, diagnostic: str) -> None:
    import subprocess
    real_report = configuration.owner_report
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(configuration, "owner_report", real_report)
    cell = tmp_path / "marketplaces" / "current-cell"
    own = cell / "plugins" / "agent-mcp"
    (cell / "plugins" / "agent-worktrees").mkdir(parents=True)
    monkeypatch.setenv("AGENT_RT_ROOT", str(own))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(own / "install.json"))
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.setattr(configuration._peer_launch, "validate_owner", lambda *args:
                        {"cellRoot": str(cell), "pluginRoot": str(own)})
    monkeypatch.setattr(configuration._peer_launch, "launch_prefix", lambda *args: ["qualified-peer"])
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv == ["qualified-peer", "state-root", "--configuration", "--json"]
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, b"{bad-json", diagnostic.encode())

    monkeypatch.setattr(subprocess, "run", run)
    if code == 2 and diagnostic.endswith("--configuration"):
        assert config.load_config(str(selected)).timeout == 10
    else:
        with pytest.raises(ConfigurationError):
            config.load_config(str(selected))
    assert len(calls) == 1


def test_unqualified_delivery_cannot_be_admitted_by_optional_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_report = configuration.owner_report
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(configuration, "owner_report", real_report)
    for name in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(report))
    monkeypatch.setattr(configuration, "_legacy_report", lambda root: None)
    monkeypatch.chdir(base)
    with pytest.raises(ConfigurationError, match="matching qualified owner"):
        config.load_config(str(selected))


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.parametrize("selection", ["legacy", "new"])
def test_slot_retained_resolver_qualifies_legacy_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool, delivered: bool, selection: str,
) -> None:
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    real_report = configuration.owner_report
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(configuration, "owner_report", real_report)
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    own = home / ".agent-mcp"
    slot = own / "versions" / "1.0.0"
    prefix = slot / ".venv" if nested else slot
    module = prefix / "lib" / "agent_mcp" / "configuration.py"
    module.parent.mkdir(parents=True)
    module.touch()
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    scripts = Path(configuration.__file__).parents[2] / "scripts"
    for source in scripts.glob("versioned_runtime*.py"):
        shutil.copy2(source, bootstrap / source.name)
    runtime = configuration._peer_launch._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_mcp_retained_runtime",
    )
    peer = home / ".agent-worktrees"
    python = peer / "versions" / "1.0.0" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    runtime.mark_complete(peer, "1.0.0")
    (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(configuration, "__file__", str(module))
    monkeypatch.chdir(base)
    for key in ("AGENT_MCP_HOME", "AGENT_RT_ROOT", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    if delivered:
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(report))
    monkeypatch.setenv("AGENT_WORKTREES_ROOT", "must-not-select-this")
    monkeypatch.setenv("GH_TOKEN", "must-not-reach-peer")
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv == [
            str(python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees",
            "state-root", "--configuration", "--json",
        ]
        assert kwargs["cwd"] == base
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert not set(environment) & {
            "AGENT_CONFIGURATION_CONTEXT", "AGENT_RT_ROOT", "AGENT_WORKTREES_ROOT", "GH_TOKEN",
        }
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(report).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    write(knowledge, {"timeout": 37})
    assert not (own / "scripts").exists()
    assert config.load_config(str(selected)).timeout == 37
    assert len(calls) == 1

    if delivered:
        changed = json.loads(json.dumps(report))
        changed["context"]["repository_id"] = "another-repository"
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(changed))
        with pytest.raises(ConfigurationError, match="matching qualified owner"):
            config.load_config(str(selected))

    monkeypatch.setattr(configuration, "__file__", str(tmp_path / "unrelated" / "configuration.py"))
    assert configuration._legacy_report(base) is None
    monkeypatch.setattr(configuration, "__file__", str(module))
    runtime.marker_path(peer, "1.0.0").unlink()
    assert configuration._legacy_report(base) is None
    runtime.mark_complete(peer, "1.0.0")
    (peer / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    with pytest.raises(configuration._peer_launch.ContextRefused, match="installation-cell ownership"):
        config.load_config(str(selected))


@pytest.mark.parametrize("delivered", [None, "legacy-registry", "foreign"])
def test_application_footprint_resolves_sibling_worktrees_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: str | None,
) -> None:
    import shutil
    import sys

    real_report = configuration.owner_report
    selected, base, knowledge, local, machine, report = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(configuration, "owner_report", real_report)
    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    slot = apps / "agent-mcp" / "versions" / "1.0.0"
    module = slot / ".venv" / "lib" / "agent_mcp" / "configuration.py"
    module.parent.mkdir(parents=True)
    module.touch()
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    for source in (Path(configuration.__file__).parents[2] / "scripts").glob("versioned_runtime*.py"):
        shutil.copy2(source, bootstrap / source.name)
    runtime = configuration._peer_launch._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_mcp_application_runtime",
    )
    pythons: dict[str, Path] = {}
    for name, peer in (("app", apps / "agent-worktrees"), ("legacy", home / ".agent-worktrees")):
        pythons[name] = peer / "versions" / "1.0.0" / "Scripts" / "python.exe"
        pythons[name].parent.mkdir(parents=True)
        pythons[name].touch()
        runtime.mark_complete(peer, "1.0.0")
        (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    report["context"]["installation_cell"] = str(home / ".copilot-extensions" / "registry")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.setattr(configuration, "__file__", str(module))
    monkeypatch.chdir(base)
    for key in ("AGENT_MCP_HOME", "AGENT_RT_ROOT", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    if delivered is not None:
        # A session that started on the legacy footprint carries the legacy registry cell.
        inherited = json.loads(json.dumps(report))
        inherited["context"]["installation_cell"] = str(
            home / ".agent-worktrees" if delivered == "legacy-registry" else tmp_path / "foreign-cell"
        )
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(inherited))
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv[0] == str(pythons["app"])
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(report).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    write(knowledge, {"timeout": 37})
    if delivered == "foreign":
        with pytest.raises(ConfigurationError, match="matching qualified owner"):
            config.load_config(str(selected))
    else:
        assert config.load_config(str(selected)).timeout == 37
    assert len(calls) == 1


def test_readonly_configuration_refuses_mutable_resolver_before_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from pathlib import Path
    from configuration_context.readiness import PROBE_CONTRACT, PROBE_ENV, ProbeContractError
    from agent_mcp import configuration

    home = tmp_path / "home"
    resolver = home / ".agent-mcp" / "scripts" / "versioned_runtime.py"
    resolver.parent.mkdir(parents=True)
    resolver.write_text("raise AssertionError('unqualified resolver imported')\n", encoding="utf-8")
    (home / ".agent-worktrees").mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "non-retained"))
    monkeypatch.setenv("AGENT_RT_ROOT", str(home / ".agent-mcp"))
    monkeypatch.setenv(PROBE_ENV, PROBE_CONTRACT)
    with pytest.raises(ProbeContractError, match="unqualified"):
        configuration._legacy_report(tmp_path)


@pytest.mark.parametrize("producer,reference,inherited_selectors", [
    ("fixture", "explicit", False), ("constructor", "explicit", False),
    ("constructor", "named", False), ("constructor", "explicit", True),
])
def test_fresh_slot_loader_reads_qualified_peer_in_real_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    producer: str, reference: str, inherited_selectors: bool,
) -> None:
    import os
    import re
    import shlex
    import shutil
    import subprocess
    import sys
    import venv
    from pathlib import Path

    import configuration_context
    import configuration_layers

    home = tmp_path / "home"
    base = tmp_path / "repository"
    knowledge = tmp_path / "knowledge"
    if producer == "constructor":
        shell = "/bin/bash" if sys.platform == "darwin" else shutil.which("bash")
        if os.name == "nt" or not shell:
            pytest.skip("POSIX native construction integration")
        anchor = tmp_path / "anchor"
        git = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false"]
        outside = tmp_path / "unselected-repository"
        with monkeypatch.context() as selectors:
            if inherited_selectors:
                for key, selector_path in {
                    "GIT_DIR": outside / ".git",
                    "GIT_WORK_TREE": outside,
                    "GIT_INDEX_FILE": outside / "index",
                }.items():
                    selectors.setenv(key, str(selector_path))
            git_environment = {
                key: value for key, value in os.environ.items()
                if not key.upper().startswith("GIT_")
            }
            subprocess.run(
                [*git, "init", "-q", str(anchor)], check=True, env=git_environment,
            )
            subprocess.run([
                *git, "-C", str(anchor), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid",
                "commit", "--allow-empty", "-qm", "Fixture",
            ], check=True, env=git_environment)
            subprocess.run(
                [*git, "-C", str(anchor), "worktree", "add", "--detach", str(base), "HEAD"],
                check=True, capture_output=True, env=git_environment,
            )
        assert not outside.exists()
        assert (base / ".git").is_file()
    else:
        base.mkdir()
    knowledge.mkdir()
    write(knowledge, {"timeout": 43})
    selected = tmp_path / "selected.yaml"
    selected.write_text("server:\n  url: https://example.invalid/mcp\n", encoding="utf-8")
    report = {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "qualified-repository", "execution_machine": "logical",
            "installation_cell": "legacy", "binding": "bound",
            "base_root": str(base), "knowledge_root": str(knowledge),
        },
    }

    def environment(root: Path) -> tuple[Path, Path, Path]:
        prefix = root / "versions" / "1.0.0"
        venv.EnvBuilder(with_pip=False).create(prefix)
        python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        result = subprocess.run(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            check=True, capture_output=True, text=True, timeout=30,
        )
        return prefix, python, Path(result.stdout.strip())

    own = home / ".agent-mcp"
    _, peer_python, peer_packages = environment(home / ".agent-worktrees")
    import agent_mcp

    scripts = Path(configuration.__file__).parents[2] / "scripts"
    sources = []
    for package in (agent_mcp, yaml, configuration_context, configuration_layers):
        location = package.__file__
        assert location is not None
        sources.append(str(Path(location).parent))
    if producer == "constructor":
        slot = own / "versions" / "1.0.0"
        prefix = slot / ".venv"
        python = prefix / "bin" / "python"
        builder = tmp_path / "build-environment.py"
        builder.write_text(
            "import shutil, subprocess, sys, venv\nfrom pathlib import Path\n"
            "prefix = Path(sys.argv[1]) / '.venv'\n"
            "venv.EnvBuilder(with_pip=False).create(prefix)\n"
            "python = prefix / 'bin/python'\n"
            "packages = Path(subprocess.check_output([str(python), '-I', '-B', '-c', "
            "\"import sysconfig; print(sysconfig.get_path('purelib'))\"], text=True).strip())\n"
            f"for value in {sources!r}:\n"
            "    source = Path(value)\n"
            "    shutil.copytree(source, packages / source.name, "
            "ignore=shutil.ignore_patterns('__pycache__'))\n"
            "subprocess.run([str(python), '-I', '-B', '-c', 'import agent_mcp'], check=True)\n",
            encoding="utf-8",
        )
        primitive = configuration._peer_launch._load_primitive(
            scripts / "versioned_runtime.py", "_test_mcp_constructor_runtime",
        )
        text = (scripts / "init.sh").read_text(encoding="utf-8")
        completion = re.search(r"(?ms)^_versioned_mark_complete\(\) \{.*?^\}", text)
        assert completion is not None
        digest = "a" * 64
        script = (
            "set -euo pipefail\n" + primitive.construction_shell_helpers("sh") + "\n"
            "_assert_source_runtime() { :; }\n"
            f"_payload_hash() {{ printf '%s' '{digest}'; }}\n"
            + completion.group() + "\n"
            f"_runtime_construction_begin {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(scripts / 'versioned_runtime.py'))} "
            f"{shlex.quote(str(own))} 1.0.0 {digest} .venv\n"
            f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(builder))} "
            f"{shlex.quote(str(slot))}\n"
            "_versioned_mark_complete\n_runtime_construction_finish\n"
        )
        build_env = configuration._peer_launch.legacy_peer_environment(dict(os.environ))
        build_env.update({"HOME": str(home), "USERPROFILE": str(home), "AGENT_MCP_HOME": str(own)})
        assert shell is not None
        result = subprocess.run(
            [shell, "-c", script], env=build_env, cwd=base,
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        slot, python, packages = environment(own)
        for value in sources:
            source = Path(value)
            shutil.copytree(source, packages / source.name, ignore=shutil.ignore_patterns("__pycache__"))
        bootstrap = slot / ".runtime-bootstrap"
        bootstrap.mkdir()
        for source in scripts.glob("versioned_runtime*.py"):
            shutil.copy2(source, bootstrap / source.name)
    bootstrap = slot / ".runtime-bootstrap"
    runtime = configuration._peer_launch._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_mcp_subprocess_runtime",
    )
    if producer == "constructor":
        assert runtime.is_complete(own, "1.0.0")
        assert (bootstrap / "runtime_launcher.py").is_file()
    peer = home / ".agent-worktrees"
    runtime.mark_complete(peer, "1.0.0")
    (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    peer_module = peer_packages / "agent_worktrees"
    peer_module.mkdir()
    (peer_module / "__init__.py").touch()
    (peer_module / "__main__.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1:] == ['state-root', '--configuration', '--json']\n"
        "assert not set(os.environ) & {'AGENT_CONFIGURATION_CONTEXT', 'AGENT_RT_ROOT', 'GH_TOKEN'}\n"
        "report = json.loads(Path(__file__).with_name('report.json').read_text(encoding='utf-8'))\n"
        "assert Path.cwd().resolve() == Path(report['context']['base_root']).resolve()\n"
        "print(json.dumps(report))\n",
        encoding="utf-8",
    )
    (peer_module / "report.json").write_text(json.dumps(report), encoding="utf-8")
    inherited = configuration._peer_launch.legacy_peer_environment(dict(os.environ))
    inherited.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "AGENT_MCP_HOME": str(own),
        "AGENT_CONFIGURATION_CONTEXT": json.dumps(report),
    })
    if reference == "named":
        (own / "bridges").mkdir()
        shutil.copyfile(selected, own / "bridges" / "selected.yaml")
    assert peer_python.is_file()
    assert not (own / "scripts").exists()
    result = subprocess.run(
        [str(python), "-I", "-B", "-c",
         "import sys; from agent_mcp.config import load_config; print(load_config(sys.argv[1]).timeout)",
         "selected" if reference == "named" else str(selected)],
        env=inherited, cwd=base, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stderr
    assert float(result.stdout.strip()) == 43


@pytest.mark.parametrize("case", [
    "fresh", "reuse", "missing-completed", "changed-completed", "invalid-option",
])
def test_posix_constructor_preserves_completed_helpers(tmp_path: Path, case: str) -> None:
    import os
    import re
    import shlex
    import subprocess
    import sys

    if os.name == "nt":
        pytest.skip("POSIX native construction integration")
    scripts = Path(configuration.__file__).parents[2] / "scripts"
    primitive = configuration._peer_launch._load_primitive(
        scripts / "versioned_runtime.py", "_test_mcp_immutable_constructor",
    )
    match = re.search(
        r"(?ms)^_versioned_mark_complete\(\) \{.*?^\}",
        (scripts / "init.sh").read_text(encoding="utf-8"),
    )
    assert match is not None
    root = tmp_path / "runtime"
    slot = root / "versions" / "1.0.0"
    helper = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    digest = "a" * 64

    def complete(command: str = "_versioned_mark_complete") -> subprocess.CompletedProcess[str]:
        script = (
            "set -euo pipefail\n" + primitive.construction_shell_helpers("sh") + "\n"
            "_assert_source_runtime() { :; }\n"
            f"_payload_hash() {{ printf '%s' '{digest}'; }}\n"
            + match.group() + "\n"
            f"_runtime_construction_begin {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(scripts / 'versioned_runtime.py'))} "
            f"{shlex.quote(str(root))} 1.0.0 {digest} .venv\n"
            + command + "\n_runtime_construction_finish\n"
        )
        return subprocess.run(
            ["/bin/bash", "-c", script], cwd=tmp_path, capture_output=True, text=True,
            timeout=30, env=configuration._peer_launch.legacy_peer_environment(dict(os.environ)),
        )

    before = None
    if case in {"reuse", "missing-completed", "changed-completed"}:
        initial = complete(
            f"_runtime_construction_complete {digest}"
            if case == "missing-completed" else "_versioned_mark_complete",
        )
        assert initial.returncode == 0, initial.stdout + initial.stderr
        if case == "changed-completed":
            helper.write_text("changed fixture input", encoding="utf-8")
        before = {p.relative_to(slot): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    result = complete(
        f"_runtime_construction_complete {digest} --unknown"
        if case == "invalid-option" else "_versioned_mark_complete",
    )
    if case in {"fresh", "reuse"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert helper.read_bytes() == (scripts / "versioned_runtime.py").read_bytes()
        assert (slot / ".runtime-bootstrap" / "runtime_launcher.py").is_file()
        assert (slot / ".install-complete.json").is_file()
    else:
        assert result.returncode != 0
    if before is not None:
        assert {p.relative_to(slot): p.read_bytes() for p in slot.rglob("*") if p.is_file()} == before
    if case == "invalid-option":
        assert not (slot / ".install-complete.json").exists()
    assert not (root / "current-version").exists()
