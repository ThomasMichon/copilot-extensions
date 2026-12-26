#!/usr/bin/env python3
"""End-to-end CI & container regression suite for sessionStart hook consolidation.

Runs directly via ``python tools/test_session_start_consolidation_e2e.py``
(stdlib-only, suitable for GitHub Actions CI and clean containers) as well as
under ``pytest``.

Covers:
  - Phase 1 (CE#15383):
      * Zero ``bootstrap-check`` hooks remain in any marketplace plugin's
        ``hooks.json`` ``sessionStart`` entries (including fallback branches).
      * Every runtime plugin preserves its canonical ``scripts/install.*`` or
        ``scripts/init.*`` installer sources, and ``check-install-contract.py``
        rejects any plugin attempting to re-wire ``bootstrap-check``.
      * ``agent-vault`` discovers opted-in repository anchors directly from
        machine-level ``~/.agent-worktrees/repos.yaml`` (and ``projects.yaml``)
        in both cold ``runtime-activation.py`` and CLI ``which --json``, with
        zero ``sessionStart`` hooks or drop-ins, while refusing ambiguous
        multi-repo opt-in and honoring caller-repo precedence.
      * Generated payload shims fail fast with a clear, actionable setup/update
        diagnostic when invoked before a runtime is provisioned and
        self-provisioning is disabled.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]
PLUGINS_DIR = REPO / "plugins"
MARKETPLACE_JSON = REPO / ".github" / "plugin" / "marketplace.json"


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load module {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _platform_key() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        if any(Path(marker).is_file() for marker in ("/.dockerenv", "/run/.containerenv")):
            return "linux"
        uname = getattr(os, "uname", None)
        if callable(uname) and "microsoft" in str(uname().release).casefold():
            return "wsl"
    return "linux"


def _base_subprocess_env(home: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("SystemRoot", "WINDIR", "COMSPEC", "OS", "PATHEXT", "PATH"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _write_repos_registry(
    home: Path,
    repos: dict[str, dict[str, str]],
    *,
    projects: list[str] | None = None,
) -> None:
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    lines = ["repos:"]
    for name, entry in repos.items():
        lines.append(f"  {name}:")
        for key, value in entry.items():
            lines.append(f"    {key}: {json.dumps(value)}")
    (reg_dir / "repos.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if projects is not None:
        proj_lines = ["projects:"]
        for name in projects:
            proj_lines.append(f"  {name}: {{}}")
        (reg_dir / "projects.yaml").write_text("\n".join(proj_lines) + "\n", encoding="utf-8")


class TestPhase1BootstrapCheckSunsetE2E(unittest.TestCase):
    """End-to-end regression guards for Phase 1 bootstrap-check sunset."""

    def test_zero_bootstrap_check_hooks_across_entire_marketplace(self) -> None:
        marketplace = json.loads(MARKETPLACE_JSON.read_text(encoding="utf-8"))
        plugins = marketplace.get("plugins", [])
        self.assertTrue(plugins, "marketplace.json must list plugins")
        offenders: list[str] = []
        runtime_plugins_seen = 0
        for entry in plugins:
            name = str(entry["name"])
            plugin_dir = REPO / str(entry["source"])
            manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            if manifest.get("runtimeScope") in ("universal", "machine-gated"):
                runtime_plugins_seen += 1
                scripts = plugin_dir / "scripts"
                has_installer = any(
                    (scripts / f"{base}.{ext}").is_file()
                    for base in ("install", "init")
                    for ext in ("sh", "ps1")
                )
                self.assertTrue(
                    has_installer,
                    f"{name}: runtime plugin must preserve scripts/install.* or scripts/init.*",
                )
            hooks_rel = manifest.get("hooks")
            if not hooks_rel:
                continue
            hooks_doc = json.loads((plugin_dir / hooks_rel).read_text(encoding="utf-8"))
            session_start = (hooks_doc.get("hooks") or {}).get("sessionStart") or []
            if "bootstrap-check" in json.dumps(session_start):
                offenders.append(name)
        self.assertGreaterEqual(runtime_plugins_seen, 12)
        self.assertEqual(
            offenders,
            [],
            f"Plugins still wiring bootstrap-check in sessionStart: {offenders}",
        )

    def test_install_contract_rejects_rewired_bootstrap_check_hook(self) -> None:
        checker = _load_module(
            "check_install_contract_e2e", REPO / "tools" / "check-install-contract.py"
        )
        with tempfile.TemporaryDirectory(prefix="ce-p1-contract-") as raw_tmp:
            tmp = Path(raw_tmp)
            bad_plugin = tmp / "bad-plugin"
            bad_plugin.mkdir()
            (bad_plugin / "plugin.json").write_text(
                json.dumps({"name": "bad-plugin", "hooks": "hooks.json"}), encoding="utf-8"
            )
            (bad_plugin / "hooks.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "hooks": {
                            "sessionStart": [
                                {
                                    "type": "command",
                                    "bash": "bash scripts/bootstrap-check.sh",
                                    "powershell": "& scripts\\bootstrap-check.ps1",
                                    "timeoutSec": 15,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            problem = checker._session_hook_problem(bad_plugin)
            self.assertIsNotNone(problem)
            self.assertIn("bootstrap-check", str(problem))

            good_plugin = tmp / "good-plugin"
            good_plugin.mkdir()
            (good_plugin / "plugin.json").write_text(
                json.dumps({"name": "good-plugin", "hooks": "hooks.json"}), encoding="utf-8"
            )
            (good_plugin / "hooks.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "hooks": {
                            "sessionStart": [
                                {
                                    "type": "command",
                                    "bash": "bash scripts/write-session-guidance.sh",
                                    "powershell": "& scripts\\write-session-guidance.ps1",
                                    "timeoutSec": 45,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(checker._session_hook_problem(good_plugin))

    def test_agent_vault_discovers_repo_anchor_e2e_without_session_start_hook(self) -> None:
        vault_plugin = PLUGINS_DIR / "agent-vault"
        activation_script = vault_plugin / "scripts" / "runtime-activation.py"
        plat = _platform_key()
        pythonpath = os.pathsep.join(
            [
                str(vault_plugin / "src"),
                str(REPO / "libs" / "configuration-layers" / "src"),
                str(REPO / "libs" / "agent-procutil" / "src"),
                str(REPO / "libs" / "zdd" / "src"),
                str(REPO / "libs" / "single-instance-lease" / "src"),
                str(REPO / "libs" / "update-driver" / "src"),
            ]
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        with tempfile.TemporaryDirectory(prefix="ce-p1-vault-e2e-") as raw_tmp:
            tmp = Path(raw_tmp)
            home = tmp / "home"
            neutral = tmp / "neutral"
            anchor = tmp / "repos" / "knowledge"
            caller = tmp / "repos" / "caller"
            for directory in (home, neutral, anchor, caller):
                directory.mkdir(parents=True)

            native_cfg = home / "vault-config.json"
            native_cfg.write_text(
                json.dumps(
                    {
                        "vaults": {
                            "ci-vault": {"kpdb": str(tmp / "ci-vault.kdbx")},
                            "caller-vault": {"kpdb": str(tmp / "caller-vault.kdbx")},
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = _base_subprocess_env(home)
            env["AGENT_VAULT_CONFIG"] = str(native_cfg)
            env["AGENT_VAULT_NO_SELFPROVISION"] = "1"

            # 1. Empty registry -> configuration-empty (inactive).
            cold_empty = subprocess.run(
                [sys.executable, "-I", "-B", str(activation_script), "--cwd", str(neutral)],
                cwd=neutral,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(cold_empty.returncode, 2, cold_empty.stderr)
            self.assertEqual(json.loads(cold_empty.stdout)["state"], "configuration-empty")

            # 2. Register repo anchor in repos.yaml + projects.yaml (NO sessionStart hook!).
            (anchor / ".agent-vault.json").write_text(
                json.dumps({"enabled": True, "vault": "ci-vault", "group": "CI/Group"}),
                encoding="utf-8",
            )
            _write_repos_registry(
                home,
                {"knowledge": {"class": "knowledge", plat: str(anchor)}},
                projects=["knowledge"],
            )

            # Cold payload activation discovers it automatically.
            cold_found = subprocess.run(
                [sys.executable, "-I", "-B", str(activation_script), "--cwd", str(neutral)],
                cwd=neutral,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(cold_found.returncode, 0, cold_found.stderr)
            self.assertEqual(json.loads(cold_found.stdout)["state"], "configured")

            # Live CLI (`agent_vault which --json`) resolves vault + group from anchor.
            cli_env = {**env, "PYTHONPATH": pythonpath}
            cli_res = subprocess.run(
                [sys.executable, "-B", "-m", "agent_vault", "which", "--json"],
                cwd=neutral,
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            resolved = json.loads(cli_res.stdout)
            self.assertEqual(resolved["vault_name"], "ci-vault")
            self.assertEqual(resolved["group"], "CI/Group")

            # 3. Caller-local .agent-vault.json still takes precedence.
            (caller / ".agent-vault.json").write_text(
                json.dumps({"enabled": True, "vault": "caller-vault", "group": "Caller"}),
                encoding="utf-8",
            )
            caller_res = subprocess.run(
                [sys.executable, "-B", "-m", "agent_vault", "which", "--json"],
                cwd=caller,
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(caller_res.returncode, 0, caller_res.stderr)
            caller_resolved = json.loads(caller_res.stdout)
            self.assertEqual(caller_resolved["vault_name"], "caller-vault")
            self.assertEqual(caller_resolved["group"], "Caller")

            # 4. Ambiguous multi-repo opt-in fails closed (never guesses).
            second = tmp / "repos" / "second"
            second.mkdir(parents=True)
            (second / ".agent-vault.json").write_text(
                json.dumps({"enabled": True, "vault": "caller-vault"}),
                encoding="utf-8",
            )
            _write_repos_registry(
                home,
                {
                    "knowledge": {"class": "worktree", plat: str(anchor)},
                    "second": {"class": "worktree", plat: str(second)},
                },
                projects=["knowledge", "second"],
            )
            cold_ambiguous = subprocess.run(
                [sys.executable, "-I", "-B", str(activation_script), "--cwd", str(neutral)],
                cwd=neutral,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(cold_ambiguous.returncode, 2, cold_ambiguous.stderr)
            self.assertEqual(json.loads(cold_ambiguous.stdout)["state"], "configuration-empty")

    def test_missing_runtime_cli_surfaces_actionable_diagnostic_e2e(self) -> None:
        generator = _load_module(
            "payload_invocation_generate_e2e", REPO / "libs" / "payload-invocation" / "generate.py"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="ce-p1-missing-rt-") as raw_tmp:
            tmp = Path(raw_tmp)
            home = tmp / "home"
            plugin = tmp / "plugin"
            home.mkdir()
            (plugin / "scripts").mkdir(parents=True)
            (plugin / "scripts" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (plugin / "scripts" / "install.ps1").write_text("exit 0\n", encoding="utf-8")
            (plugin / "scripts" / "resolve-runtime.sh").write_text("AGENT_RT_PY=''\n", encoding="utf-8")
            (plugin / "scripts" / "resolve-runtime.ps1").write_text("$AgentRtPy = $null\n", encoding="utf-8")
            (plugin / "plugin.json").write_text(
                json.dumps({"name": "agent-sample", "version": "0.1.0"}), encoding="utf-8"
            )
            manifest = plugin / "payload-invocation.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema": "copilot-extensions.payload-invocation",
                        "version": 1,
                        "command": "agent-sample",
                        "module": "agent_sample",
                        "runtimeRoot": ".agent-sample",
                        "noSelfProvisionEnv": "AGENT_SAMPLE_NO_SELFPROVISION",
                        "purpose": "Sample runtime for missing-runtime diagnostic check",
                    }
                ),
                encoding="utf-8",
            )
            outputs = generator.expected_files(manifest)
            for dest, content in outputs.items():
                dest.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    dest.write_bytes(content)
                else:
                    dest.write_text(content, encoding="utf-8")
                    if dest.suffix == "":
                        dest.chmod(0o755)

            env = _base_subprocess_env(home)
            env["AGENT_SAMPLE_NO_SELFPROVISION"] = "1"
            if os.name == "nt":
                shell = shutil.which("powershell.exe") or shutil.which("pwsh")
                self.assertIsNotNone(shell, "PowerShell host required on Windows")
                cmd = [
                    str(shell),
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(plugin / "bin" / "agent-sample.ps1"),
                    "--help",
                ]
            else:
                cmd = ["sh", str(plugin / "bin" / "agent-sample"), "--help"]

            res = subprocess.run(
                cmd,
                cwd=home,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                creationflags=creationflags,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("runtime not provisioned", res.stderr)
            self.assertIn("Worktree Manager", res.stderr)


class TestPhase2OnDemandDropInDiscoveryE2E(unittest.TestCase):
    """End-to-end regression guards for Phase 2 cached on-demand discovery (#15384)."""

    def test_zero_register_dropin_hooks_and_templates_preserved(self) -> None:
        marketplace = json.loads(MARKETPLACE_JSON.read_text(encoding="utf-8"))
        retired = (
            "register-bridge-provider",
            "register-cold-store-provider",
            "register-dispatch-companion",
        )
        offenders: list[str] = []
        for entry in marketplace.get("plugins", []):
            name = str(entry["name"])
            plugin_dir = REPO / str(entry["source"])
            manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            hooks_rel = manifest.get("hooks")
            if not hooks_rel:
                continue
            hooks_doc = json.loads((plugin_dir / hooks_rel).read_text(encoding="utf-8"))
            session_start = (hooks_doc.get("hooks") or {}).get("sessionStart") or []
            serialized = json.dumps(session_start)
            if any(token in serialized for token in retired):
                offenders.append(name)
        self.assertEqual(
            offenders,
            [],
            f"Plugins still wiring retired register-* hooks in sessionStart: {offenders}",
        )
        for plugin in ("agent-codespaces", "agent-containers", "agent-dispatch"):
            self.assertTrue(
                (PLUGINS_DIR / plugin / "references" / "bridge-provider.json").is_file(),
                f"{plugin} must keep references/bridge-provider.json",
            )
        self.assertTrue(
            (PLUGINS_DIR / "agent-logger" / "references" / "cold-store-provider.json").is_file()
        )
        self.assertTrue(
            (PLUGINS_DIR / "agent-ssh" / "references" / "agent-dispatch" / "registrar").is_dir()
        )

        checker = _load_module(
            "check_install_contract_p2_e2e", REPO / "tools" / "check-install-contract.py"
        )
        with tempfile.TemporaryDirectory(prefix="ce-p2-contract-") as raw_tmp:
            bad = Path(raw_tmp) / "bad-plugin"
            bad.mkdir()
            (bad / "plugin.json").write_text(
                json.dumps({"name": "bad-plugin", "hooks": "hooks.json"}), encoding="utf-8"
            )
            (bad / "hooks.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "hooks": {
                            "sessionStart": [
                                {
                                    "type": "command",
                                    "bash": "bash scripts/register-bridge-provider.sh",
                                    "powershell": "& scripts\\register-bridge-provider.ps1",
                                    "timeoutSec": 10,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            problem = checker._session_hook_problem(bad)
            self.assertIsNotNone(problem)
            self.assertIn("register-bridge-provider", str(problem))

    def test_bridge_and_dispatch_discover_active_plugins_without_dropins_e2e(self) -> None:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        lib_srcs = sorted(
            str(lib / "src") for lib in (REPO / "libs").iterdir() if (lib / "src").is_dir()
        )
        pythonpath = os.pathsep.join(
            [
                str(PLUGINS_DIR / "agent-bridge" / "src"),
                str(PLUGINS_DIR / "agent-dispatch" / "src"),
                *lib_srcs,
            ]
        )
        probe = r"""
import json, os, sys
from pathlib import Path
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

home = Path(os.environ["HOME"])
repo = Path(os.environ["CE_REPO_ROOT"])
plugins_dir = repo / "plugins"
bridge_cfg = home / ".agent-bridge"
bridge_cfg.mkdir(parents=True, exist_ok=True)
dispatch_dir = home / ".agent-dispatch"
dispatch_dir.mkdir(parents=True, exist_ok=True)
os.environ["AGENT_BRIDGE_CONFIG_DIR"] = str(bridge_cfg)
os.environ["AGENT_DISPATCH_INSTALL_DIR"] = str(dispatch_dir)

def mk_activation(names):
    decisions = {}
    for name in names:
        root = (plugins_dir / name).resolve()
        source = f"{name}@copilot-extensions"
        decisions[source] = EntryDecision.active(
            ActivePlugin(source=source, name=name, marketplace="copilot-extensions", root=root, scopes=("global",))
        )
    return ActivationReport(authority=ScanAuthority.COMPLETE, decisions=decisions)

# 1. agent-bridge namespace providers (zero providers.d files!)
from agent_bridge import provider_sources
provider_sources.clear_provider_discovery_cache()
ns_calls = 0
def fake_ns_resolve():
    global ns_calls
    ns_calls += 1
    return mk_activation(["agent-codespaces", "agent-containers", "agent-dispatch"])
provider_sources.resolve_active_plugins = fake_ns_resolve
r1 = provider_sources.scan_provider_registry()
r2 = provider_sources.scan_provider_registry()
assert ns_calls == 1, f"expected cached hit, got {ns_calls}"
assert r2 is r1
assert sorted(r1.manifests) == ["codespace", "container", "dispatch"], sorted(r1.manifests)
assert r1.findings == (), r1.findings

# 2. agent-bridge cold-store providers (zero cold-store-providers.d files!)
from agent_bridge import cold_store_sources
cold_store_sources.clear_cold_store_discovery_cache()
cs_calls = 0
def fake_cs_resolve():
    global cs_calls
    cs_calls += 1
    return mk_activation(["agent-logger"])
cold_store_sources.resolve_active_plugins = fake_cs_resolve
c1 = cold_store_sources.scan_cold_store_registry()
c2 = cold_store_sources.scan_cold_store_registry()
assert cs_calls == 1, f"expected cached hit, got {cs_calls}"
assert c2 is c1
assert list(c1.manifests) == ["session-fetch"], list(c1.manifests)
assert c1.findings == (), c1.findings

# 3. agent-dispatch registrar companions (zero registrar.d files!)
from agent_dispatch import registrar_registry
registrar_registry.clear_registrar_discovery_cache()
reg_calls = 0
def fake_reg_resolve():
    global reg_calls
    reg_calls += 1
    return mk_activation(["agent-ssh"])
registrar_registry.resolve_active_plugins = fake_reg_resolve
d1 = registrar_registry.scan_registrar_registry()
d2 = registrar_registry.scan_registrar_registry()
assert reg_calls == 1, f"expected cached hit, got {reg_calls}"
assert d2 is d1
decl_names = [d.declaration.name for d in d1.declarations]
assert "agent-ssh-dtssh-host" in decl_names, decl_names
assert d1.findings == (), d1.findings
print(json.dumps({"ok": True, "namespaces": sorted(r1.manifests), "cold_store": list(c1.manifests), "registrars": decl_names}))
"""
        with tempfile.TemporaryDirectory(prefix="ce-p2-e2e-") as raw_tmp:
            home = Path(raw_tmp) / "home"
            home.mkdir()
            env = _base_subprocess_env(home)
            env["PYTHONPATH"] = pythonpath
            env["CE_REPO_ROOT"] = str(REPO)
            res = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=home,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])


class TestPhase3StaticCatalogSingleHookE2E(unittest.TestCase):
    """End-to-end regression guards for Phase 3 static catalog & single-hook launcher (#15385)."""

    STATIC_CATALOG_PLUGINS = (
        "agent-bridge",
        "agent-containers",
        "agent-logger",
        "agent-machines",
        "agent-mcp",
        "agent-pull-requests",
        "agent-vault",
    )

    def test_static_catalog_plugins_retire_write_session_guidance_hooks(self) -> None:
        for plugin in self.STATIC_CATALOG_PLUGINS:
            pdir = PLUGINS_DIR / plugin
            hooks_doc = json.loads((pdir / "hooks.json").read_text(encoding="utf-8"))
            session_start = (hooks_doc.get("hooks") or {}).get("sessionStart") or []
            self.assertNotIn(
                "write-session-guidance",
                json.dumps(session_start),
                f"{plugin} must not wire per-plugin write-session-guidance in sessionStart",
            )
            self.assertFalse(
                (pdir / "instructions" / "session-guidance.instructions.md").exists(),
                f"{plugin} session-guidance pointer must ship as a plugin rule, not a projection",
            )
            pointer = (pdir / "rules" / "session-guidance.mdc").read_text(encoding="utf-8")
            self.assertIn("alwaysApply: true", pointer)
            self.assertIn("PATH", pointer)
            self.assertIn(plugin, pointer)
            self.assertNotIn("session-guidance.instructions.md", pointer)

    def test_single_hook_consolidator_materializes_launchers_and_catalogs_e2e(self) -> None:
        consolidator_script = (
            PLUGINS_DIR / "agent-worktrees" / "scripts" / "session_catalog_consolidator.py"
        )
        self.assertTrue(consolidator_script.is_file())
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        probe = r"""
import importlib.util, json, os, sys
from pathlib import Path

script = Path(os.environ["CE_CONSOLIDATOR"])
spec = importlib.util.spec_from_file_location("consolidator_e2e", script)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

home = Path(os.environ["HOME"])
plugins_root = Path(os.environ["CE_PLUGINS_ROOT"])
copilot_dir = home / ".copilot"
copilot_dir.mkdir(parents=True, exist_ok=True)
enabled = {}
for pdir in plugins_root.iterdir():
    if (pdir / "plugin.json").is_file():
        enabled[f"{pdir.name}@copilot-extensions"] = True
(copilot_dir / "settings.json").write_text(json.dumps({"enabledPlugins": enabled}), encoding="utf-8")
os.environ["COPILOT_HOME"] = str(copilot_dir)
res = mod.materialize_session_launchers_and_catalogs(
    "e2e-session-01",
    home=home,
    plugins_root=plugins_root,
    windows=(os.name == "nt"),
)
assert res is not None
cmd_ids = sorted(c.command_id for c in res.commands)
assert res.written_guidance == ()
index = home / ".copilot" / "session-state" / "e2e-session-01" / "instructions" / "copilot-extensions" / "command-catalog.instructions.md"
assert index.is_file()
assert '"invocation": "path-first"' in index.read_text(encoding="utf-8")

os.environ["CE_KILLSWITCH"] = "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47"
res_legacy = mod.materialize_session_launchers_and_catalogs(
    "e2e-session-01",
    home=home,
    plugins_root=plugins_root,
    windows=(os.name == "nt"),
)
assert res_legacy is not None
written = sorted(res_legacy.written_guidance)
print(json.dumps({"ok": True, "commands": cmd_ids, "written": written, "bin_dir": str(res.bin_dir)}))
"""
        with tempfile.TemporaryDirectory(prefix="ce-p3-e2e-") as raw_tmp:
            home = Path(raw_tmp) / "home"
            home.mkdir()
            env = _base_subprocess_env(home)
            env["CE_CONSOLIDATOR"] = str(consolidator_script)
            env["CE_PLUGINS_ROOT"] = str(PLUGINS_DIR)
            res = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=home,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            for plugin in self.STATIC_CATALOG_PLUGINS:
                self.assertIn(plugin, payload["commands"])
                self.assertIn(plugin, payload["written"])


class TestPhase4DynamicGuidanceConsolidationE2E(unittest.TestCase):
    """End-to-end regression guards for Phase 4 single-hook dynamic guidance & 16 KiB budget (#15386)."""

    DYNAMIC_GUIDANCE_PLUGINS = (
        "agent-dispatch",
        "agent-index",
        "ai-attribution",
    )

    def test_single_session_start_hook_across_entire_marketplace(self) -> None:
        marketplace = json.loads(MARKETPLACE_JSON.read_text(encoding="utf-8"))
        hooks_by_plugin: dict[str, int] = {}
        for entry in marketplace.get("plugins", []):
            name = str(entry["name"])
            plugin_dir = REPO / str(entry["source"])
            manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            hooks_rel = manifest.get("hooks")
            if not hooks_rel:
                continue
            hooks_doc = json.loads((plugin_dir / hooks_rel).read_text(encoding="utf-8"))
            session_start = (hooks_doc.get("hooks") or {}).get("sessionStart") or []
            if session_start:
                hooks_by_plugin[name] = len(session_start)
        self.assertEqual(
            hooks_by_plugin,
            {"agent-worktrees": 1},
            f"Expected only agent-worktrees to register 1 sessionStart hook, got: {hooks_by_plugin}",
        )
        handoff = PLUGINS_DIR / "context-handoff"
        self.assertFalse((handoff / "scripts" / "write_session_guidance.py").exists())
        for rule in (handoff / "rules").glob("*.mdc"):
            self.assertNotIn("session-guidance.instructions.md", rule.read_text(encoding="utf-8"))
        self.assertFalse((PLUGINS_DIR / "budget-guidance/scripts/write_session_guidance.py").exists())
        for plugin in self.DYNAMIC_GUIDANCE_PLUGINS:
            self.assertTrue(
                (PLUGINS_DIR / plugin / "scripts" / "write_session_guidance.py").is_file(),
                f"{plugin} must retain scripts/write_session_guidance.py for consolidated execution",
            )

    def test_dynamic_guidance_runner_caches_and_preserves_16k_budget_e2e(self) -> None:
        dyn_script = PLUGINS_DIR / "agent-worktrees" / "scripts" / "session_dynamic_guidance.py"
        hc_script = PLUGINS_DIR / "agent-worktrees" / "scripts" / "hook_client.py"
        self.assertTrue(dyn_script.is_file())
        self.assertTrue(hc_script.is_file())
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        probe = r"""
import importlib.util, json, os, sys
from pathlib import Path

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod

hc = load("hc_p4_e2e", Path(os.environ["CE_HOOK_CLIENT"]))
assert hc._SESSION_GUIDANCE_MAX_BYTES == 16 * 1024
dyn = hc._load_sibling("session_dynamic_guidance.py")
assert dyn is not None

home = Path(os.environ["HOME"])
copilot = home / ".copilot"
copilot.mkdir(parents=True, exist_ok=True)
(copilot / "settings.json").write_text(
    json.dumps({"enabledPlugins": {
        "ai-attribution@copilot-extensions": True, "budget-guidance@copilot-extensions": True,
        "agent-ssh@copilot-extensions": True, "agent-codespaces@copilot-extensions": True,
    }}),
    encoding="utf-8",
)
os.environ["COPILOT_HOME"] = str(copilot)
wt_home = home / ".agent-worktrees"
wt_home.mkdir(parents=True, exist_ok=True)
os.environ["AGENT_WORKTREES_HOME"] = str(wt_home)

plugins_root = Path(os.environ["CE_PLUGINS_ROOT"])
r1 = dyn.materialize_dynamic_session_guidance({"sessionId": "p4-s1", "cwd": str(home)}, home=home, plugins_root=plugins_root)
r2 = dyn.materialize_dynamic_session_guidance({"sessionId": "p4-s2", "cwd": str(home)}, home=home, plugins_root=plugins_root)
assert r1 is not None and r2 is not None
assert "ai-attribution" in r1.executed and "ai-attribution" in r2.executed
for venue in ("agent-codespaces", "agent-ssh", "budget-guidance"):
    for result in (r1, r2):
        assert venue not in result.executed + result.failed + result.cache_hits
        assert not (copilot / "session-state" / result.session_id / "instructions" / venue).exists()
print(json.dumps({"ok": True, "r1_exec": list(r1.executed), "r2_hits": list(r2.cache_hits), "r2_exec": list(r2.executed)}))
"""
        with tempfile.TemporaryDirectory(prefix="ce-p4-e2e-") as raw_tmp:
            home = Path(raw_tmp) / "home"
            home.mkdir()
            env = _base_subprocess_env(home)
            env["CE_HOOK_CLIENT"] = str(hc_script)
            env["CE_PLUGINS_ROOT"] = str(PLUGINS_DIR)
            res = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=home,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                creationflags=creationflags,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
