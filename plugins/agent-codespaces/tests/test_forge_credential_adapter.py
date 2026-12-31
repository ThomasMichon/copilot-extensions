"""Typed observation adapter exercised against synthetic relay responses."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from agent_codespaces.codespace_assets import asset_text
from .test_relay_shim import _OneShotRelay


def _forge_credential_python() -> str:
    client = asset_text("ado-auth-helper-relay")
    return client.split("<<'FORGE_PY'\n", 1)[1].split("\nFORGE_PY\n", 1)[0]


def _run_forge_credential(port: int, *options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _forge_credential_python(), str(port),
         "--api-base", "https://dev.azure.com/example", "--repository", "Project/repository", *options],
        text=True, capture_output=True, timeout=15, check=False,
        env={**os.environ, "LC_FORGE_RELAY_AUTH": "synthetic-relay-auth"},
    )


@pytest.mark.parametrize("endpoint", ["https://dev.azure.com/example", "https://dev.azure.com/example/"])
def test_forge_credential_preserves_real_relay_expiry_and_gated_azure_action(endpoint: str) -> None:
    expiry = int(time.time()) + 600
    with _OneShotRelay(f"token=synthetic-bearer\nexpires_on={expiry}\n\n") as relay:
        result = _run_forge_credential(relay.port, "--api-base", endpoint)
    assert result.returncode == 0, result.stderr
    credential = json.loads(result.stdout)
    assert credential == {
        "schema": "fleet-manager.forge-credential", "version": 1,
        "token": "synthetic-bearer", "expires_at": expiry,
        "forge": {
            "provider": "azure-devops", "api_base": "https://dev.azure.com/example",
            "repository": "Project/repository", "permission": "observe", "authentication": "bearer",
        },
    }
    assert relay.request == (
        b"get-azure-token\nscope=499b84ac-1321-427f-aa17-267ca6975798\n"
        b"auth=synthetic-relay-auth\n\n"
    )
    assert not result.stderr


@pytest.mark.parametrize("response", [
    "token=synthetic-secret\n\n",
    "token=synthetic-secret\nexpires_on=1\n\n",
    "token=synthetic-secret\nexpires_on=nan\n\n",
    "token=synthetic-secret\nexpires_on=inf\n\n",
    "token=synthetic-secret\nexpires_on=invalid\n\n",
    "token=synthetic-secret\ntoken=other\nexpires_on=9999999999\n\n",
    "token=synthetic-secret\nexpires_on=9999999999\nerror=access_denied\n\n",
])
def test_forge_credential_never_invents_lifetime_or_falls_back_after_denial(response: str) -> None:
    with _OneShotRelay(response) as relay:
        result = _run_forge_credential(relay.port)
    assert result.returncode != 0 and not result.stdout
    assert "unavailable or denied" in result.stderr
    assert "synthetic-secret" not in result.stderr


@pytest.mark.parametrize("options", [
    ("--api-base", "http://dev.azure.com/example"),
    ("--api-base", "https://user:secret@dev.azure.com/example"),
    ("--api-base", "https://example.invalid"),
    ("--repository", "Project/repository\ninjected"),
])
def test_forge_credential_rejects_invalid_targets_before_connect(options: tuple[str, str]) -> None:
    result = _run_forge_credential(0, *options)
    assert result.returncode != 0 and not result.stdout
    assert "secret" not in result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")
def test_typed_wrapper_refuses_instead_of_using_raw_vscode_fallback() -> None:
    wrapper = asset_text("ado-auth-helper-wrapper")
    start = wrapper.index('if (process.argv[2] === "get-forge-credential") {')
    end = wrapper.index("\n// Relay-first, then", start)
    program = """
process.argv = ["node", "helper", "get-forge-credential", "--api-base", "https://dev.azure.com/example"];
const RELAY_CLIENT = "fixture";
function isExecutable() { return true; }
function resolveRelay() { return null; }
function failQuietly(message) { console.error(message); process.exit(1); }
function useRelay() { throw new Error("unexpected relay"); }
""" + wrapper[start:end] + '\nconsole.log("raw helper fallback");'
    result = subprocess.run(
        ["node", "-e", program], text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 1 and not result.stdout
    assert "require the authorized relay" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="requires native POSIX shell")
def test_shipped_adapter_launch_passes_relay_auth_outside_argv() -> None:
    client = asset_text("ado-auth-helper-relay")
    command = client.split('LC_FORGE_RELAY_AUTH=', 1)[1].splitlines()[0]
    script = """
python3() { printf 'arg=%s\\n' "$@"; printf 'auth=%s\\n' "$LC_FORGE_RELAY_AUTH"; }
RELAY_PORT=123
RELAY_TOKEN=synthetic-relay-auth
""" + "LC_FORGE_RELAY_AUTH=" + command + "\nignored\nFORGE_PY\n"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", script],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "auth=synthetic-relay-auth" in result.stdout
    assert "arg=synthetic-relay-auth" not in result.stdout
