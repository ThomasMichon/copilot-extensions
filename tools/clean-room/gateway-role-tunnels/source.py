"""Closed-world Git materialization and owner-provided private results custody."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

PROOF = "tools/clean-room/gateway-role-tunnels/"
IMAGE = "fleet-manager/containers/gateway/"
PACKAGE_MODULES = frozenset("""
__init__ __main__ _service_caller_native admission_policy allocation arc_owner artifact_staging artifacts bearer_identity bootstrap_quadlets client_activation client_admission client_command_removal client_construction client_deactivation client_diagnostics client_frontdoor client_generation_frontdoor client_generations client_installation client_recovery client_runtime_removal continuity_bootstrap continuity_location credential_references enrolled_identity enrollment_journal
gateway_account_source gateway_auth gateway_broker gateway_client gateway_cloudflare gateway_contract gateway_controller gateway_enrollment
gateway_connect_route gateway_controller_services gateway_legacy_interop gateway_vault_available gateway_vault_fetch
gateway_host gateway_host_runtime gateway_host_start gateway_identity_provider gateway_index gateway_local_handler gateway_manifest gateway_reconcile gateway_server
gateway_service_caller gateway_service_channel gateway_service_connector gateway_service_context gateway_service_handler
gateway_service_listener gateway_service_policy gateway_service_server gateway_user_context
gateway_ssh_policy gateway_ssh_provider gateway_ssh_runtime gateway_transport gateway_worker host_profile komodo_roles ledger
komodo_control komodo_declaration komodo_evidence komodo_health komodo_identity komodo_incumbent komodo_inspection komodo_native komodo_network
komodo_owner komodo_profile komodo_repair komodo_repair_authorization komodo_repair_evidence komodo_repair_selection komodo_retirement komodo_selection komodo_state komodo_storage komodo_workload komodo_workload_specs
loadout_gateway loadout_preparation loadout_sources loadout_templates loadouts local_service_handler
machine_identity manifest_compiler manifest_parser node_journal node_journal_legacy observation_reader observation_store observations operations planning podman_verifier private_state reconciler reconciler_adapters reconciler_approvals reconciler_deletion reconciler_journal reconciler_models reconciler_ops reconciler_staging release release_assembly release_auth
release_selection reverse_listener_reservations role_bindings role_deployment role_plan runtime_admission runtime_identity ssh_approval ssh_directory ssh_machine ssh_machine_config ssh_setup staging_cleanup suite_release target_policy trusted_systemd_profile wsl_podman_keeper
""".split())
RESOURCES = frozenset("""
standalone_build.py versioned_runtime.py versioned_runtime_leases.py
versioned_runtime_construction.py versioned_runtime_publication.py versioned_runtime_source.py
versioned_runtime_identity.py versioned_runtime_fingerprint.py versioned_runtime_cache.py
""".split())
RUNNER_FILES = frozenset({
    "run.py", "source.py", "architecture.py", "engine.py", "witness.py",
    "fixture_auth.py", "fixture_service.py", "probe.py",
})
PROCUTIL_MODULES = frozenset("""
__init__ _async _caller_owned command_pipe _daemon_instance_child _daemon_instance_cli _daemon_instance_clock
_daemon_instance_identity _daemon_instance_linux _daemon_instance_native _daemon_instance_owner
_daemon_instance_io _suspended_handoff async_foreground cleanup_diagnostics scratch
_daemon_instance_reconcile _daemon_instance_records _daemon_instance_shell _daemon_instance_shell_windows
_daemon_instance_store _darwin_caller_owned _interactive_groups _job_scopes
_interactive_session _interactive_terminal _interpreter _linux_pidfd _native_owned _native_query _output_relay
_retirement_channel _retirement_custodian _shell_caller_owned _terminal_offer _windows_parent_job
_windows_caller_owned _windows_job_types _windows_owned_output daemon daemon_broker daemon_instances daemon_observation diagnostics
interactive job_activity linux_daemon_scope log_rotation metrics metrics_accounting native_child owned_budget owned_process process_retirement python_cache retirement_custody
python_cache_catalog python_cache_collect python_cache_files python_cache_inventory python_cache_legacy python_cache_permissions python_cache_prefixes python_cache_processes python_cache_pyc python_cache_status python_cache_store python_cache_windows
startup streaming windows_broker_cell windows_broker_entry windows_broker_installation
windows_broker_native windows_broker_protocol windows_broker_retention windows_task_broker wsl
""".split())
PROCUTIL_RESOURCES = frozenset("""
daemon_instances.ps1 daemon_instances.sh
daemon_instance_runtime.pyz
native_daemon.ps1 native_daemon.sh native_owned.ps1 native_owned.sh
private_paths.ps1 private_paths.sh
windows_broker_task.ps1
""".split())
REQUIRED = frozenset({
    "fleet-manager/pyproject.toml", "fleet-manager/setup.py", "fleet-manager/README.md",
    "fleet-manager/src/fleet_manager/ssh-client-contract.json",
    "fleet-manager/src/fleet_manager/client-lifecycle-contract.json",
    *(f"fleet-manager/src/fleet_manager/{name}.py" for name in PACKAGE_MODULES),
    *(f"libs/versioned-runtime/{name}" for name in RESOURCES),
    "libs/installer-engine/installer_engine_process.py",
    "libs/installer-engine/runtime_launcher.py",
    "libs/agent-procutil/pyproject.toml", "libs/agent-procutil/setup.py",
    "libs/agent-procutil/README.md",
    *(f"libs/agent-procutil/src/agent_procutil/{name}.py" for name in PROCUTIL_MODULES),
    *(f"libs/agent-procutil/src/agent_procutil/{name}" for name in PROCUTIL_RESOURCES),
    *(PROOF + name for name in RUNNER_FILES),
    IMAGE + "Dockerfile", IMAGE + "Dockerfile.dockerignore",
})


class ProofError(RuntimeError):
    """Value-free, classified proof failure."""

    def __init__(self, code: str, category: str = "runtime-install") -> None:
        super().__init__(code)
        self.category = category


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save(path: Path, value: object) -> None:
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    pending.replace(path)


def private_root(supplied: Path, repository: Path) -> Path:
    """Refuse links, shared roots, repository trees and managed session state."""
    if sys.platform == "win32":
        raise ProofError("native-posix-host-required", "repo-config")
    if not supplied.is_absolute() or ".." in supplied.parts:
        raise ProofError("results-root-not-absolute", "repo-config")
    for path in (supplied, *supplied.parents):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ProofError("results-root-indirection", "repo-config")
        if (path / ".git").exists() or (path / ".git").is_file():
            raise ProofError("results-root-in-repository", "repo-config")
    root = supplied.resolve(strict=True)
    info = root.stat()
    if (info.st_uid != os.getuid() or info.st_mode & 0o077
            or root in (Path("/"), Path.home()) or repository == root
            or repository in root.parents or "session-state" in root.parts):
        raise ProofError("results-root-not-private", "repo-config")
    if os.getuid() == 0:
        raise ProofError("nonroot-host-required", "repo-config")
    return root


def fresh_run(root: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.mkdtemp(prefix=f"gateway-role-{stamp}-", dir=root))


def git(repository: Path, *args: str) -> bytes:
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(repository),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *args], capture_output=True, env=env,
            timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ProofError("git-source-unavailable", "repo-config") from None
    if result.returncode:
        raise ProofError("git-source-unavailable", "repo-config")
    return result.stdout


def materialize(repository: Path, ref: str, run: Path) -> dict[str, str]:
    """Only known regular blobs, never the index, live source, HOME or Git archive."""
    if not ref or ref.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]+", ref):
        raise ProofError("invalid-source-ref", "repo-config")
    sha = git(repository, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ProofError("invalid-source-sha", "repo-config")
    listing = git(repository, "ls-tree", "-rz", "--full-tree", sha)
    entries = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        name = raw_path.decode("utf-8")
        mode, kind, oid = metadata.decode().split()
        if (name.startswith("fleet-manager/src/") and name not in REQUIRED):
            raise ProofError("unknown-package-source", "repo-config")
        if name.startswith("libs/agent-procutil/src/") and name not in REQUIRED:
            raise ProofError("unknown-procutil-source", "repo-config")
        if name in REQUIRED:
            if mode not in ("100644", "100755") or kind != "blob":
                raise ProofError("source-not-regular-blob", "repo-config")
            entries[name] = oid
    if set(entries) != REQUIRED:
        raise ProofError("source-closure-unavailable", "repo-config")
    context, fixtures = run / "context", run / "proof"
    context.mkdir(mode=0o700)
    fixtures.mkdir(mode=0o700)
    hashes = {}
    for name in sorted(REQUIRED):
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ProofError("unsafe-source-path", "repo-config")
        data = git(repository, "cat-file", "blob", entries[name])
        if len(data) > 2 * 1024 * 1024:
            raise ProofError("source-blob-limit", "repo-config")
        hashes[name] = digest(data)
        if name.startswith(PROOF):
            # The executing harness must also be the pinned harness, not a live overlay.
            if digest((Path(__file__).parent / path.name).read_bytes()) != digest(data):
                raise ProofError("runner-source-mismatch", "repo-config")
            destination = fixtures / path.name
        else:
            destination = context / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    manifest = {"source_commit": sha, "blobs": hashes}
    save(run / "source-manifest.json", manifest)
    return {"source_commit": sha,
            "source_manifest_sha256": digest((run / "source-manifest.json").read_bytes())}
