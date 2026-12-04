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


if __name__ == "__main__":
    unittest.main(verbosity=2)
