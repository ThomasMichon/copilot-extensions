"""Thin fleet planning, explicit client lifecycle and opt-in NEW Gateway serving."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from . import __version__
from .planning import MAX_BYTES, PlanError, canonical, decode, plan
from .release import ROLES, inspect_release

if TYPE_CHECKING:
    from .artifact_staging import StagedArtifacts


class _ClientIdentity(TypedDict):
    schema: str
    version: int
    authority: str
    installation: str
    role: str
    initialized_by: str
    receipt: str
    selection_owner: str


_Snapshot = dict[str, object]
_ReadSnapshot = Callable[[], object]


# The legacy lifecycle owners validate decoded input themselves. Keep their
# CLI-facing signatures narrow without typing their internal state here.
class _InitializeLineage(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, /, *,
                 legacy_root: Path | None = None) -> _Snapshot: ...


class _InspectGenerations(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, /, *,
                 generation: str | None = None, after: str | None = None) -> _Snapshot: ...


class _CommandTargets(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, reservation: _Snapshot, /, *,
                 command_directory: Path) -> _Snapshot: ...


class _RemovePublication(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, reservation: _Snapshot, /, *,
                 publication: str, command_directory: Path) -> _Snapshot: ...


class _ConstructGeneration(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, selection: object,
                 staged: StagedArtifacts, /, *, generation: str, request: str,
                 current_policy: _ReadSnapshot, current_target: _ReadSnapshot) -> _Snapshot: ...


class _InstallGeneration(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, selection: object,
                 staged: StagedArtifacts, /, *, generation: str, request: str,
                 command_directory: Path, replace_commands: bool, legacy_root: Path | None,
                 current_policy: _ReadSnapshot, current_target: _ReadSnapshot) -> _Snapshot: ...


class _PublishGeneration(Protocol):
    def __call__(self, root: Path, identity: _ClientIdentity, reservation: _Snapshot,
                 staged: StagedArtifacts, /, *, command_directory: Path,
                 replacement_targets: object, current_policy: _ReadSnapshot,
                 current_target: _ReadSnapshot) -> _Snapshot: ...


class _UnregisterFrontdoor(Protocol):
    def __call__(self, root: Path, identity: object, /, *, command_directory: Path) -> _Snapshot: ...


class _RemoveRuntime(Protocol):
    def __call__(self, root: Path, identity: object, /, *, candidate: str) -> _Snapshot: ...


class _SelectRuntime(Protocol):
    def __call__(self, root: Path, identity: object, selection: object,
                 staged: StagedArtifacts, /, *, current_policy: _ReadSnapshot,
                 current_target: _ReadSnapshot) -> _Snapshot: ...


class _RegisterFrontdoor(Protocol):
    def __call__(self, root: Path, identity: object, selection: object,
                 staged: StagedArtifacts, /, *, command_directory: Path,
                 current_policy: _ReadSnapshot, current_target: _ReadSnapshot,
                 current_recovery: _ReadSnapshot | None = None) -> _Snapshot: ...


class _RecoverRelease(Protocol):
    def __call__(self, root: Path, identity: object, selection: object,
                 staged: StagedArtifacts, /, *, command_directory: Path,
                 current_policy: _ReadSnapshot, current_target: _ReadSnapshot,
                 current_recovery: _ReadSnapshot) -> _Snapshot: ...


class _InspectRelease(Protocol):
    def __call__(self, release: object, observation: object, /, *, role: str,
                 authority: str, installation: str, now: float) -> _Snapshot: ...


def read(path: Path, label: str) -> object:
    try:
        with path.open("rb") as stream:
            return decode(stream.read(MAX_BYTES + 1))
    except OSError:
        raise PlanError(f"{label} file could not be read") from None


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in ("__source-setup", "__source-start"):
        if len(arguments) != 1:
            return 1
        try:
            from .gateway_host import callback

            return callback(arguments[0])
        except Exception as error:
            print("fleet-manager: selected Gateway hosting callback failed ("
                  + type(error).__name__ + ")", file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"fleet-manager {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    location = commands.add_parser("continuity-state-path", help="Print the legacy enrollment path; never inspect or create it")
    location.add_argument("--repository", required=True)
    location.add_argument("--harness", required=True)
    planning = commands.add_parser("plan", help="Compare explicit non-secret snapshots; never provision")
    planning.add_argument("--template", type=Path, required=True)
    planning.add_argument("--config", type=Path, help="Existing adopter config; omitted means no config")
    planning.add_argument("--inventory", type=Path, required=True)
    planning.add_argument("--fleet-id", required=True)
    planning.add_argument("--machine-limit", type=int, required=True)
    designer = commands.add_parser("design", help="Actualize loadout slots and named-host resource grid; never deploy")
    designer.add_argument("--config", type=Path, required=True)
    designer.add_argument("--inventory", type=Path, required=True)
    designer.add_argument("--catalog", type=Path, help="Explicit additional non-secret contributed templates")
    compile_cmd = commands.add_parser(
        "compile-manifest",
        help="Validate and compile a multi-document fleet manifest to canonical JSON; never mutate hosts",
    )
    compile_cmd.add_argument("--manifest", type=Path, required=True)
    admit_cmd = commands.add_parser(
        "admit-manifest",
        help="Evaluate standing-policy admission diff for a fleet manifest; never mutate hosts",
    )
    admit_cmd.add_argument("--candidate", type=Path, required=True)
    admit_cmd.add_argument("--previous", type=Path, help="Previous compiled or raw fleet manifest")
    admit_cmd.add_argument("--source-revision", required=True)
    admit_cmd.add_argument("--dirty", action="store_true")
    reconcile_cmd = commands.add_parser(
        "reconcile",
        help="Verify signed suite-release + lock, admit manifest diff, and plan/drive fleet reconciliation",
    )
    reconcile_cmd.add_argument("--manifest", type=Path, help="Compiled or raw fleet manifest file")
    reconcile_cmd.add_argument(
        "--manifest-repo",
        type=Path,
        help="Reviewed knowledge-repo path for git-anchored manifest loading",
    )
    reconcile_cmd.add_argument(
        "--manifest-path",
        help="Repository-relative manifest path inside --manifest-repo",
    )
    reconcile_cmd.add_argument("--release", type=Path, required=True)
    reconcile_cmd.add_argument("--lock", type=Path, required=True)
    reconcile_cmd.add_argument("--pubkey", type=Path, required=True)
    reconcile_cmd.add_argument(
        "--approver-pubkey",
        type=Path,
        help="Optional Ed25519 approver keyset for signed admission/rollback approvals (defaults to --pubkey)",
    )
    reconcile_cmd.add_argument("--previous", type=Path, help="Previous compiled or raw fleet manifest")
    reconcile_cmd.add_argument(
        "--approvals",
        type=Path,
        help="Ed25519-signed explicit approval JSON for elevated deltas",
    )
    reconcile_cmd.add_argument(
        "--rollback-approval",
        type=Path,
        help="Ed25519-signed release rollback approval JSON bound to (from_release_sha256, to_release_sha256)",
    )
    reconcile_cmd.add_argument(
        "--override-compat",
        type=Path,
        help="Digest-bound override state compatibility evidence JSON",
    )
    reconcile_cmd.add_argument("--journal", type=Path, help="NodeJournal state directory")
    reconcile_cmd.add_argument("--state-file", type=Path, help="Controller durable state JSON path")
    reconcile_cmd.add_argument(
        "--manifest-revision",
        help="Reviewed knowledge-repo hex commit SHA (required; never substituted from release git_commit)",
    )
    reconcile_cmd.add_argument(
        "--source-revision",
        help="Alias for --manifest-revision (reviewed knowledge-repo hex commit SHA)",
    )
    reconcile_cmd.add_argument("--dirty", action="store_true")
    reconcile_cmd.add_argument("--dry-run", action="store_true")
    reconcile_cmd.add_argument("--json", action="store_true")
    init_gw = commands.add_parser(
        "init-gateway",
        help="Generate unified Fleet Gateway CA, server TLS cert, P-256 principal keys, listener.json, and policy.json v4",
    )
    init_gw.add_argument("--output-dir", type=Path, required=True)
    init_gw.add_argument("--fleet", required=True)
    init_gw.add_argument("--gateway", required=True)
    init_gw.add_argument("--host", default=None)
    init_gw.add_argument("--port", type=int, default=8443)
    init_gw.add_argument("--origin", default="https://fleet-gateway:8443")
    init_gw.add_argument("--container-tls-dir", default="/run/tls")
    init_gw.add_argument("--local-only", action="store_true", help="Bind loopback-only (remote=false)")
    init_gw.add_argument("--san-dns", action="append", default=[])
    init_gw.add_argument("--san-ip", action="append", default=[])
    init_gw.add_argument(
        "--extra-caller",
        action="append",
        help="Repeatable principal=slot1,slot2[:METHOD1,METHOD2] caller binding",
    )
    init_gw.add_argument("--cert-days", type=int, default=365)
    init_gw.add_argument("--trust-days", type=int, default=365)
    init_gw.add_argument("--revision", type=int, default=None)
    init_gw.add_argument("--force", action="store_true")
    init_gw.add_argument("--dry-run", action="store_true")
    wp_cmd = commands.add_parser(
        "render-worker-periphery",
        help="Render worker komodo-core-tunnel.service, komodo-periphery.container Quadlet, and restricted authorized_keys line",
    )
    wp_cmd.add_argument("--server-name", required=True)
    wp_cmd.add_argument("--controller-host", required=True)
    wp_cmd.add_argument("--controller-ssh-user", required=True)
    wp_cmd.add_argument("--service-user", required=True)
    wp_cmd.add_argument("--service-uid", type=int, required=True)
    wp_cmd.add_argument("--service-gid", type=int, required=True)
    wp_cmd.add_argument("--linger-enabled", action="store_true")
    wp_cmd.add_argument("--state-root", required=True)
    wp_cmd.add_argument("--periphery-image", required=True)
    wp_cmd.add_argument("--periphery-env-file", required=True)
    wp_cmd.add_argument("--ssh-identity-file", required=True)
    wp_cmd.add_argument("--ssh-known-hosts-file", required=True)
    wp_cmd.add_argument("--ssh-public-key")
    wp_cmd.add_argument("--ssh-public-key-file", type=Path)
    wp_cmd.add_argument("--podman-socket")
    wp_cmd.add_argument("--local-core-port", type=int, default=9120)
    wp_cmd.add_argument("--remote-core-port", type=int, default=9120)
    wp_cmd.add_argument("--selinux-label", default="none")
    wp_cmd.add_argument("--ssh-binary", default="/usr/bin/ssh")
    wp_cmd.add_argument("--systemd-user-dir", type=Path)
    wp_cmd.add_argument("--quadlet-dir", type=Path)
    wp_cmd.add_argument("--dry-run", action="store_true")
    enroll_cmd = commands.add_parser(
        "enroll-komodo-server",
        help="Idempotently register a Komodo Core server, bind its Periphery public key, and verify Ok state",
    )
    enroll_cmd.add_argument("--komodo-url", default="http://127.0.0.1:9120")
    enroll_cmd.add_argument("--server-name", required=True)
    enroll_key = enroll_cmd.add_mutually_exclusive_group(required=True)
    enroll_key.add_argument("--periphery-public-key")
    enroll_key.add_argument("--periphery-public-key-file", type=Path)
    enroll_cmd.add_argument("--region")
    enroll_cmd.add_argument("--admin-username-secret", default="fleet-komodo-admin-username")
    enroll_cmd.add_argument("--admin-password-secret", default="fleet-komodo-admin-password")
    enroll_cmd.add_argument("--no-wait", action="store_true")
    enroll_cmd.add_argument("--max-polls", type=int, default=30)
    enroll_cmd.add_argument("--dry-run", action="store_true")
    komodo_rec = commands.add_parser(
        "komodo-reconcile",
        help="Poll signed suite-oci-* releases, verify Ed25519 + lock, and converge live Komodo Core deployments",
    )
    komodo_rec.add_argument("--pubkeys", type=Path, required=True)
    komodo_rec.add_argument("--state-file", type=Path, required=True)
    komodo_rec.add_argument("--history-file", type=Path)
    komodo_rec.add_argument(
        "--releases-url",
        default="https://api.github.com/repos/ThomasMichon/copilot-extensions/releases?per_page=100",
    )
    komodo_rec.add_argument("--tag-prefix", default="suite-oci-")
    komodo_rec.add_argument("--komodo-url", default="http://127.0.0.1:9120")
    komodo_rec.add_argument("--admin-username-secret", default="fleet-komodo-admin-username")
    komodo_rec.add_argument("--admin-password-secret", default="fleet-komodo-admin-password")
    komodo_rec.add_argument("--admin-username-file", type=Path)
    komodo_rec.add_argument("--admin-password-file", type=Path)
    komodo_rec.add_argument(
        "--service-map",
        action="append",
        help="Repeatable service_ref=deployment_name mapping (defaults to standard 4-service topology)",
    )
    komodo_rec.add_argument("--dry-run", action="store_true")
    timer_cmd = commands.add_parser(
        "render-reconcile-timer",
        help="Deterministically render rootless systemd fleet-reconcile.{service,timer} units",
    )
    timer_cmd.add_argument("--fleet-manager-bin", required=True)
    timer_cmd.add_argument("--pubkeys-path", required=True)
    timer_cmd.add_argument("--state-path", required=True)
    timer_cmd.add_argument("--history-path", required=True)
    timer_cmd.add_argument("--komodo-url", default="http://127.0.0.1:9120")
    timer_cmd.add_argument(
        "--releases-url",
        default="https://api.github.com/repos/ThomasMichon/copilot-extensions/releases?per_page=100",
    )
    timer_cmd.add_argument("--tag-prefix", default="suite-oci-")
    timer_cmd.add_argument("--on-boot-sec", default="2m")
    timer_cmd.add_argument("--on-unit-active-sec", default="5m")
    timer_cmd.add_argument("--randomized-delay-sec", default="15s")
    timer_cmd.add_argument("--admin-username-secret", default="fleet-komodo-admin-username")
    timer_cmd.add_argument("--admin-password-secret", default="fleet-komodo-admin-password")
    timer_cmd.add_argument("--service-map", action="append")
    timer_cmd.add_argument("--unit-name", default="fleet-reconcile")
    timer_cmd.add_argument("--output-dir", type=Path)
    vtf_cmd = commands.add_parser(
        "vault-token-fetch",
        help="Acquire one short-lived forge credential via Gateway machine-key-v1 /token-fetch",
    )
    vtf_cmd.add_argument("--origin", default="https://fleet-gateway:8443")
    vtf_cmd.add_argument("--prefix", default="/api/v1/vault")
    vtf_cmd.add_argument("--ca-file", type=Path)
    vtf_cmd.add_argument("--key-file", type=Path, required=True)
    vtf_cmd.add_argument("--principal", required=True)
    vtf_cmd.add_argument("--resource", required=True)
    vtf_cmd.add_argument("--recipient")
    vtf_cmd.add_argument("--source")
    vtf_cmd.add_argument("--account", required=True)
    vtf_cmd.add_argument("--capability-file", type=Path)
    vtf_cmd.add_argument("--binding")
    vtf_cmd.add_argument(
        "--controller-capability",
        action="append",
        help="Repeatable controller=capability_file for GatewayAccountFetch --binding mode",
    )
    vtf_cmd.add_argument("--installation-id", required=True)
    vtf_cmd.add_argument("--repository", required=True)
    vtf_cmd.add_argument("--host", default="github.com")
    vtf_cmd.add_argument("--action", default="get-github-token")
    vtf_cmd.add_argument("--provider", default="github")
    vtf_cmd.add_argument("--api-base")
    vtf_cmd.add_argument("--permission", default="observe")
    vtf_cmd.add_argument("--authentication", default="bearer")
    vtf_cmd.add_argument("--azure-resource")
    vtf_cmd.add_argument("--azure-tenant")
    vtf_cmd.add_argument("--connect-host")
    vtf_cmd.add_argument("--connect-port", type=int)
    vtf_cmd.add_argument("--timeout", type=float, default=15.0)
    vtf_cmd.add_argument("--allow-unattested-ttl-seconds", type=int)
    inspection = commands.add_parser("inspect", help="Inspect explicit release snapshots; never probe or install")
    inspection.add_argument("--release", type=Path, required=True)
    inspection.add_argument("--observation", type=Path, help="Explicit installation observation; absent means unknown")
    inspection.add_argument("--role", choices=ROLES, required=True)
    inspection.add_argument("--authority", required=True)
    inspection.add_argument("--installation", required=True)
    try:
        from .gateway_ssh import role_cli as gateway_role_cli

        gateway_role_cli.register(commands)
    except ImportError:
        pass
    diagnostic = commands.add_parser("doctor", help="Check this installed thin client; never install or probe a controller")
    diagnostic.add_argument("--role", choices=("client",), default="client")
    gateway_host = commands.add_parser("gateway-host", help="Control an explicitly selected installed Gateway")
    gateway_host.add_argument("action", choices=("capabilities", "status", "start", "stop"))
    hosting = commands.add_parser("serve", help="Run an explicitly configured foreground Fleet role")
    hosting.add_argument("--role", choices=("gateway", "ssh-client"), required=True)
    profile = hosting.add_mutually_exclusive_group(required=True)
    profile.add_argument("--config", type=Path)
    profile.add_argument("--service-policy", type=Path)
    hosting.add_argument("--tls-config", type=Path)
    hosting.add_argument("--operation-journal", type=Path)
    hosting.add_argument("--operation-authority")
    hosting.add_argument("--operation-installation")
    commands.add_parser("capabilities", help="Report this executable's available bootstrap contracts")
    bootstrap_parser = commands.add_parser(
        "bootstrap", help="Use a selected private local continuity projection; never install or SSH")
    bootstrap_parser.add_argument("--source", type=Path, required=True)
    bootstrap_parser.add_argument("--harness", required=True)
    bootstrap_parser.add_argument("--state-root", type=Path, required=True)
    bootstrap_parser.add_argument("--apply", action="store_true")
    reconnect = commands.add_parser(
        "continuity-reconnect", help="Authenticate with an existing repository enrollment; never enroll")
    reconnect.add_argument("--source", type=Path, required=True)
    reconnect.add_argument("--repository", required=True)
    reconnect.add_argument("--harness", required=True)
    ssh_setup = commands.add_parser(
        "ssh-setup", help="Prepare explicitly selected SSH host inputs; never construct or install")
    ssh_setup.add_argument("--request", type=Path, required=True)
    ssh_setup.add_argument("--source", type=Path, required=True)
    ssh_setup.add_argument("--harness", required=True)
    ssh_setup.add_argument("--state-root", type=Path, required=True)
    ssh_setup.add_argument("--apply", action="store_true")
    ssh_setup.add_argument("--expected-request-digest")
    ssh_setup.add_argument("--key-references-only", action="store_true")
    ssh_setup.add_argument("--expected-key-fingerprint")
    credential = commands.add_parser(
        "credential", help="Acquire one typed forge credential; secret JSON is for a captured pipe only",
    )
    credential.add_argument("--config", type=Path, required=True)
    credential.add_argument("--source", required=True)
    credential.add_argument("--account", required=True)
    credential.add_argument("--forge", required=True, help="Exact non-secret ForgeScope JSON")
    credential.add_argument("--timeout", type=float, default=15)
    admission = commands.add_parser(
        "client-state", help="Explicit client admission, construction, runtime selectors and commands",
    )
    state_commands = admission.add_subparsers(dest="state_command", required=True)
    for operation in (
        "initialize", "inspect", "admit", "construct", "activate-runtime",
        "register-commands", "unregister-commands", "deactivate-runtime", "remove-runtime",
        "recover-retained",
    ):
        state = state_commands.add_parser(operation)
        state.add_argument("--root", type=Path, required=True)
        state.add_argument("--identity", type=Path, required=True)
        if operation == "remove-runtime":
            state.add_argument("--candidate", required=True)
        if operation in ("admit", "construct", "activate-runtime", "register-commands", "recover-retained"):
            state.add_argument("--selection", type=Path, required=True)
            state.add_argument("--release", type=Path, required=True)
            state.add_argument("--proof", type=Path, required=True)
            state.add_argument("--policy", type=Path, required=True)
            state.add_argument("--sources", type=Path, required=True)
            state.add_argument("--staging-parent", type=Path, required=True)
        if operation in ("construct", "activate-runtime", "register-commands", "recover-retained"):
            state.add_argument("--target", type=Path, required=True)
        if operation in ("register-commands", "unregister-commands", "recover-retained"):
            state.add_argument("--command-directory", type=Path, required=True)
        if operation == "recover-retained":
            state.add_argument("--recovery-decision", type=Path, required=True)
        elif operation == "register-commands":
            state.add_argument("--recovery-decision", type=Path)
    generation = commands.add_parser(
        "client-generation", help="Explicit forward-generation lifecycle; never retire an installation",
    )
    generation_commands = generation.add_subparsers(dest="generation_command", required=True)
    for operation in (
        "initialize", "inspect", "inspect-command-targets", "construct",
        "register-commands", "unregister-commands", "remove-runtime", "install", "uninstall",
    ):
        forward = generation_commands.add_parser(operation)
        forward.add_argument("--root", type=Path, required=True)
        forward.add_argument("--identity", type=Path, required=True)
        if operation in ("initialize", "install"):
            forward.add_argument("--legacy-root", type=Path)
        if operation == "inspect":
            generation_filter = forward.add_mutually_exclusive_group()
            generation_filter.add_argument("--generation")
            generation_filter.add_argument("--after")
        if operation in ("construct", "install"):
            forward.add_argument("--generation", required=True)
            forward.add_argument("--request", required=True)
            forward.add_argument("--selection", type=Path, required=True)
        if operation in (
            "inspect-command-targets", "register-commands", "unregister-commands", "remove-runtime", "uninstall",
        ):
            forward.add_argument("--reservation", type=Path, required=True)
        if operation in ("construct", "register-commands", "install"):
            for name in ("release", "proof", "policy", "sources", "staging-parent", "target"):
                forward.add_argument("--" + name, type=Path, required=True)
        if operation in ("inspect-command-targets", "register-commands", "unregister-commands", "install", "uninstall"):
            forward.add_argument("--command-directory", type=Path, required=True)
        if operation == "install":
            forward.add_argument("--replace-commands", action="store_true", required=True)
        if operation == "register-commands":
            forward.add_argument("--replacement-targets", type=Path)
        if operation in ("unregister-commands", "uninstall"):
            forward.add_argument("--publication", required=True)
    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    if args.command == "continuity-state-path":
        from .continuity_location import continuity_state_path

        try:
            print(continuity_state_path(args.repository, args.harness))
        except ValueError as error:
            print(f"fleet-manager: {error}", file=sys.stderr)
            return 1
        return 0
    if args.command == "gateway-host":
        try:
            from .gateway_host import main as hosting_main

            return hosting_main(args.action)
        except Exception:
            print("fleet-manager: selected Gateway hosting control failed", file=sys.stderr)
            return 1
    if args.command in ("capabilities", "bootstrap", "ssh-setup", "continuity-reconnect"):
        continuity_result: Mapping[str, object]
        try:
            import asyncio
            from .continuity_bootstrap import (
                CAPABILITY, MACHINE_CALLER_CAPABILITY, MACHINE_REFERENCE_CAPABILITY, PROVIDER, bootstrap,
            )
            from .gateway_service_channel import TransportError
            from .ssh_setup import (
                CAPABILITY as SSH_SETUP_CAPABILITY, PIN_CAPABILITY as SSH_SETUP_PIN_CAPABILITY,
                KEY_REFERENCE_CAPABILITY as SSH_KEY_REFERENCE_CAPABILITY,
                KEY_PIN_CAPABILITY as SSH_KEY_PIN_CAPABILITY,
            )
        except ImportError:
            print("fleet-manager: continuity bootstrap requires the service-gateway extra",
                  file=sys.stderr)
            return 1
        try:
            if args.command == "capabilities":
                continuity_result = {"schema": "fleet-manager.capabilities", "version": 1,
                          "capabilities": [
                              CAPABILITY, PROVIDER, MACHINE_CALLER_CAPABILITY, MACHINE_REFERENCE_CAPABILITY,
                              SSH_SETUP_CAPABILITY, SSH_SETUP_PIN_CAPABILITY, SSH_KEY_REFERENCE_CAPABILITY,
                              SSH_KEY_PIN_CAPABILITY, "repository-continuity-reconnect-v1",
                          ]}
            elif args.command == "ssh-setup":
                from .ssh_setup import run as setup_ssh

                continuity_result = setup_ssh(
                    args.request.expanduser().absolute(), source=args.source.expanduser().absolute(),
                    harness=args.harness, state_root=args.state_root.expanduser().absolute(),
                    apply=args.apply, expected_request_digest=args.expected_request_digest,
                    key_references_only=args.key_references_only,
                    expected_key_fingerprint=args.expected_key_fingerprint,
                )
            elif args.command == "continuity-reconnect":
                from .continuity_location import continuity_state_path

                continuity_result = asyncio.run(bootstrap(
                    args.source.expanduser().absolute(), harness=args.harness,
                    state_root=continuity_state_path(args.repository, args.harness), apply=False))
                if continuity_result != {"status": "ready", "stage": "connected"}:
                    print("fleet-manager: existing enrollment did not reconnect", file=sys.stderr)
                    return 1
            else:
                continuity_result = asyncio.run(bootstrap(
                    args.source.expanduser().absolute(), harness=args.harness,
                    state_root=args.state_root.expanduser().absolute(), apply=args.apply))
            print(canonical(continuity_result).decode("utf-8"))
            return 0
        except ImportError:
            print("fleet-manager: selected continuity runtime closure is unavailable", file=sys.stderr)
            return 1
        except (TransportError, PlanError, OSError, ValueError, KeyError, TypeError) as exc:
            code = exc.code if isinstance(exc, TransportError) else (
                "continuity-ssh-setup-refused" if args.command == "ssh-setup" else "continuity-bootstrap-refused"
            )
            print("fleet-manager: " + code, file=sys.stderr)
            return 1
    if args.command == "gateway-ssh-role":
        from .gateway_ssh import role_cli as gateway_role_cli

        return gateway_role_cli.run_cli(args)
    if args.command == "vault-token-fetch":
        from .vault_token_fetch import (
            VaultTokenFetchRequest,
            fetch_vault_forge_credential,
            format_forge_credential_json,
        )

        try:
            if sys.stdout.isatty():
                raise PlanError("captured-output-required")
            ctrl_caps: dict[str, Path] | None = None
            if args.controller_capability:
                ctrl_caps = {}
                for entry in args.controller_capability:
                    ctrl, sep, raw_p = entry.partition("=")
                    if not sep or not ctrl or not raw_p:
                        raise PlanError("--controller-capability must use controller=path")
                    ctrl_caps[ctrl] = Path(raw_p)
            cred = fetch_vault_forge_credential(
                VaultTokenFetchRequest(
                    origin=args.origin,
                    prefix=args.prefix,
                    ca_file=args.ca_file,
                    key_file=args.key_file,
                    principal=args.principal,
                    resource=args.resource,
                    recipient=args.recipient,
                    source=args.source,
                    account=args.account,
                    capability_file=args.capability_file,
                    binding=args.binding,
                    controller_capabilities=ctrl_caps,
                    installation_id=args.installation_id,
                    repository=args.repository,
                    host=args.host,
                    action=args.action,
                    provider=args.provider,
                    api_base=args.api_base,
                    permission=args.permission,
                    authentication=args.authentication,
                    azure_resource=args.azure_resource,
                    azure_tenant=args.azure_tenant,
                    connect_host=args.connect_host,
                    connect_port=args.connect_port,
                    timeout=args.timeout,
                    allow_unattested_ttl_seconds=args.allow_unattested_ttl_seconds,
                )
            )
            print(format_forge_credential_json(cred))
        except PlanError as exc:
            print(f"fleet-manager: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "credential":
        from .gateway_contract import ForgeScope, GatewayError, encode, parse, require

        try:
            from .gateway_worker import credential_provider

            require(not sys.stdout.isatty(), "captured-output-required")
            require(0 < args.timeout <= 60, "invalid-deadline")
            scope = ForgeScope.load(parse(args.forge.encode("utf-8")))
            material = credential_provider(
                args.config, source=args.source, account=args.account, forge=scope,
                timeout=args.timeout,
            )()
            require(material.forge == scope, "credential-scope-mismatch")
            print(encode({
                "schema": "fleet-manager.forge-credential", "version": 1,
                "token": material.token, "expires_at": material.expires_at,
                "forge": scope.to_dict(),
            }).decode("utf-8"))
        except ImportError:
            print("fleet-manager: credential requires the auth extra", file=sys.stderr)
            return 1
        except GatewayError as exc:
            print(f"fleet-manager: {exc}", file=sys.stderr)
            return 1
        except UnicodeError:
            print("fleet-manager: invalid-credential-reference-encoding", file=sys.stderr)
            return 1
        return 0
    if args.command == "serve":
        journal = (args.operation_journal, args.operation_authority, args.operation_installation)
        if any(item is not None for item in journal) and (
            not all(item is not None for item in journal) or args.service_policy is None
        ):
            print("fleet-manager: operation journal requires service policy and exact owner/installation",
                  file=sys.stderr)
            return 1
        if args.role == "ssh-client":
            if args.config is None or args.tls_config is not None:
                print("fleet-manager: ssh-client requires only --config", file=sys.stderr)
                return 1
            from .ssh_machine import serve as serve_ssh

            return serve_ssh(args.config)
        if args.service_policy is not None:
            if args.tls_config is None:
                print("fleet-manager: --service-policy requires --tls-config", file=sys.stderr)
                return 1
            try:
                from .gateway_service_server import serve as serve_service
            except ImportError:
                print("fleet-manager: service serving requires the service-gateway extra", file=sys.stderr)
                return 1
            if args.operation_journal is None:
                return serve_service(args.service_policy, args.tls_config)
            return serve_service(
                args.service_policy, args.tls_config, operation_journal=args.operation_journal,
                operation_authority=args.operation_authority,
                operation_installation=args.operation_installation)
        if args.tls_config is not None:
            print("fleet-manager: --tls-config requires --service-policy", file=sys.stderr)
            return 1
        try:
            from .gateway_server import serve
        except ImportError:
            print("fleet-manager: serve requires the server/auth extras", file=sys.stderr)
            return 1
        return cast(Callable[[Path], int], serve)(args.config)
    try:
        result: _Snapshot
        if args.command == "client-generation":
            from .artifact_staging import _bytes, stage_authenticated_artifacts
            from .client_admission import _identity
            from .client_generations import (
                _initialize_lineage, _reservation, construct_client_generation,
                inspect_client_generations, remove_client_generation,
            )

            def local(path: Path) -> object:
                return decode(_bytes(path.absolute(), MAX_BYTES))

            identity = cast(Callable[[object], _ClientIdentity], _identity)(local(args.identity))
            operation = args.generation_command
            if operation == "initialize":
                result = cast(_InitializeLineage, _initialize_lineage)(
                    args.root, identity, legacy_root=args.legacy_root,
                )
            elif operation == "inspect":
                result = cast(_InspectGenerations, inspect_client_generations)(
                    args.root, identity, generation=args.generation, after=args.after,
                )
            else:
                reservation = (
                    None if operation in ("construct", "install") else
                    cast(Callable[[object, _ClientIdentity], _Snapshot], _reservation)(
                        local(args.reservation), identity,
                    )
                )
                if operation == "inspect-command-targets":
                    assert reservation is not None
                    from .client_generation_frontdoor import inspect_command_targets

                    result = cast(_CommandTargets, inspect_command_targets)(
                        args.root, identity, reservation, command_directory=args.command_directory,
                    )
                elif operation == "remove-runtime":
                    assert reservation is not None
                    result = cast(
                        Callable[[Path, _ClientIdentity, _Snapshot], _Snapshot], remove_client_generation,
                    )(args.root, identity, reservation)
                elif operation in ("unregister-commands", "uninstall"):
                    assert reservation is not None
                    from .client_generation_frontdoor import unregister_client_generation
                    from .client_installation import uninstall_client_generation

                    remove_publication = uninstall_client_generation if operation == "uninstall" else unregister_client_generation
                    result = cast(_RemovePublication, remove_publication)(
                        args.root, identity, reservation, publication=args.publication,
                        command_directory=args.command_directory,
                    )
                else:
                    if (
                        args.staging_parent.absolute().is_relative_to(args.root.absolute())
                        or args.root.absolute().is_relative_to(args.staging_parent.absolute())
                    ):
                        raise PlanError("client generation requires a separate explicit staging parent")
                    with stage_authenticated_artifacts(
                        _bytes(args.release.absolute(), MAX_BYTES), local(args.proof), local(args.policy),
                        local(args.sources), authority=identity["authority"],
                        installation=identity["installation"], role="client",
                        staging_parent=args.staging_parent,
                    ) as staged:
                        def current_policy() -> object:
                            return local(args.policy)

                        def current_target() -> object:
                            return local(args.target)

                        if operation == "construct":
                            result = cast(_ConstructGeneration, construct_client_generation)(
                                args.root, identity, local(args.selection), staged,
                                generation=args.generation, request=args.request,
                                current_policy=current_policy, current_target=current_target,
                            )
                        elif operation == "install":
                            from .client_installation import install_client_generation

                            result = cast(_InstallGeneration, install_client_generation)(
                                args.root, identity, local(args.selection), staged,
                                generation=args.generation, request=args.request,
                                command_directory=args.command_directory,
                                replace_commands=args.replace_commands,
                                legacy_root=args.legacy_root,
                                current_policy=current_policy, current_target=current_target,
                            )
                        else:
                            assert reservation is not None
                            from .client_generation_frontdoor import publish_client_generation

                            result = cast(_PublishGeneration, publish_client_generation)(
                                args.root, identity, reservation, staged,
                                command_directory=args.command_directory,
                                replacement_targets=(
                                    None if args.replacement_targets is None else local(args.replacement_targets)
                                ), current_policy=current_policy, current_target=current_target,
                            )
        elif args.command == "client-state":
            from .artifact_staging import _bytes, stage_authenticated_artifacts
            from .client_admission import (
                admit_client_release, initialize_client_admission, inspect_client_admission,
                recover_client_admission,
            )

            def state_input(path: Path) -> object:
                return decode(_bytes(path.absolute(), MAX_BYTES))

            state_identity = state_input(args.identity)
            if args.state_command == "initialize":
                result = cast(Callable[[Path, object], _Snapshot], initialize_client_admission)(
                    args.root, state_identity,
                )
            elif args.state_command == "inspect":
                result = cast(Callable[[Path, object], _Snapshot], inspect_client_admission)(
                    args.root, state_identity,
                )
            elif args.state_command == "unregister-commands":
                from .client_command_removal import unregister_client_frontdoor

                result = cast(_UnregisterFrontdoor, unregister_client_frontdoor)(
                    args.root, state_identity, command_directory=args.command_directory,
                )
            elif args.state_command == "deactivate-runtime":
                from .client_deactivation import deactivate_client_runtime

                result = cast(Callable[[Path, object], _Snapshot], deactivate_client_runtime)(
                    args.root, state_identity,
                )
            elif args.state_command == "remove-runtime":
                from .client_runtime_removal import remove_client_runtime

                result = cast(_RemoveRuntime, remove_client_runtime)(
                    args.root, state_identity, candidate=args.candidate,
                )
            else:
                cast(Callable[[Path, object], None], recover_client_admission)(args.root, state_identity)
                # Recovery validates the decoded installation record before use.
                validated_identity = cast(_ClientIdentity, state_identity)
                if (
                    args.staging_parent.absolute().is_relative_to(args.root.absolute())
                    or args.root.absolute().is_relative_to(args.staging_parent.absolute())
                ):
                    raise PlanError("client admission requires a separate explicit staging parent")
                policy = state_input(args.policy)
                selection = state_input(args.selection)
                with stage_authenticated_artifacts(
                    _bytes(args.release.absolute(), MAX_BYTES), state_input(args.proof), policy,
                    state_input(args.sources), authority=validated_identity["authority"],
                    installation=validated_identity["installation"], role="client",
                    staging_parent=args.staging_parent,
                ) as staged:
                    if args.state_command in (
                        "construct", "activate-runtime", "register-commands", "recover-retained",
                    ):
                        from .client_activation import activate_client_runtime
                        from .client_construction import construct_client_release
                        from .client_frontdoor import register_client_frontdoor
                        from .client_recovery import recover_client_release

                        def state_policy() -> object:
                            return state_input(args.policy)

                        def state_target() -> object:
                            return state_input(args.target)

                        def current_recovery() -> object:
                            return state_input(args.recovery_decision)

                        if args.state_command == "recover-retained":
                            result = cast(_RecoverRelease, recover_client_release)(
                                args.root, state_identity, selection, staged,
                                command_directory=args.command_directory, current_recovery=current_recovery,
                                current_policy=state_policy, current_target=state_target,
                            )
                        elif args.state_command == "register-commands":
                            result = cast(_RegisterFrontdoor, register_client_frontdoor)(
                                args.root, state_identity, selection, staged,
                                command_directory=args.command_directory,
                                current_recovery=None if args.recovery_decision is None else current_recovery,
                                current_policy=state_policy, current_target=state_target,
                            )
                        else:
                            select_runtime = (construct_client_release if args.state_command == "construct"
                                              else activate_client_runtime)
                            result = cast(_SelectRuntime, select_runtime)(
                                args.root, state_identity, selection, staged,
                                current_policy=state_policy, current_target=state_target,
                            )
                    else:
                        result = cast(
                            Callable[[Path, object, object, "StagedArtifacts", object], _Snapshot],
                            admit_client_release,
                        )(args.root, state_identity, selection, staged, policy)
        elif args.command == "compile-manifest":
            from .manifest_compiler import compile_manifest_file

            result = compile_manifest_file(args.manifest)
        elif args.command == "admit-manifest":
            from .admission_policy import evaluate_admission, load_or_compile_manifest

            def _read_raw(path: Path, label: str) -> bytes:
                try:
                    with path.open("rb") as stream:
                        return stream.read(MAX_BYTES + 1)
                except OSError:
                    raise PlanError(f"{label} file could not be read") from None

            candidate_doc = load_or_compile_manifest(_read_raw(args.candidate, "candidate"))
            previous_doc = (
                load_or_compile_manifest(_read_raw(args.previous, "previous"))
                if args.previous is not None
                else None
            )
            result = evaluate_admission(
                previous_doc,
                candidate_doc,
                source_revision=args.source_revision,
                source_dirty=args.dirty,
            ).as_dict()
        elif args.command == "reconcile":
            from .reconciler_adapters import run_cli_reconcile

            result = run_cli_reconcile(args, read_json=read)
        elif args.command == "init-gateway":
            try:
                from .gateway_bootstrap import (
                    DEFAULT_CALLERS,
                    DEFAULT_DISJOINT_SLOTS,
                    init_gateway_bundle,
                    parse_extra_callers,
                )
            except ImportError as exc:
                raise PlanError("init-gateway requires the auth/service-gateway extra") from exc

            extra = parse_extra_callers(
                args.extra_caller,
                valid_slots=[slot.name for slot in DEFAULT_DISJOINT_SLOTS],
            )
            result = init_gateway_bundle(
                output_dir=args.output_dir,
                fleet=args.fleet,
                gateway=args.gateway,
                host=args.host,
                port=args.port,
                origin=args.origin,
                remote=not args.local_only,
                container_tls_dir=args.container_tls_dir,
                slots=DEFAULT_DISJOINT_SLOTS,
                callers=(*DEFAULT_CALLERS, *extra),
                san_dns=args.san_dns,
                san_ips=args.san_ip,
                cert_days=args.cert_days,
                trust_days=args.trust_days,
                revision=args.revision,
                force=args.force,
                dry_run=args.dry_run,
            )
        elif args.command == "render-worker-periphery":
            from .worker_periphery import (
                WORKER_PERIPHERY_SCHEMA,
                WorkerPeripherySpec,
                render_worker_periphery_units,
                write_worker_periphery_units,
            )

            ssh_pubkey = args.ssh_public_key
            if args.ssh_public_key_file is not None:
                try:
                    ssh_pubkey = args.ssh_public_key_file.read_text(encoding="utf-8").strip()
                except OSError:
                    raise PlanError("ssh_public_key_file could not be read") from None
            wp_spec = WorkerPeripherySpec(
                server_name=args.server_name,
                controller_host=args.controller_host,
                controller_ssh_user=args.controller_ssh_user,
                service_user=args.service_user,
                service_uid=args.service_uid,
                service_gid=args.service_gid,
                linger_enabled=args.linger_enabled,
                state_root=args.state_root,
                periphery_image=args.periphery_image,
                periphery_env_file=args.periphery_env_file,
                ssh_identity_file=args.ssh_identity_file,
                ssh_known_hosts_file=args.ssh_known_hosts_file,
                ssh_public_key=ssh_pubkey,
                podman_socket=args.podman_socket,
                local_core_port=args.local_core_port,
                remote_core_port=args.remote_core_port,
                selinux_label=args.selinux_label,
                ssh_binary=args.ssh_binary,
            )
            if not args.dry_run and (
                args.systemd_user_dir is not None or args.quadlet_dir is not None
            ):
                if args.systemd_user_dir is None or args.quadlet_dir is None:
                    raise PlanError(
                        "writing worker units requires both --systemd-user-dir and --quadlet-dir"
                    )
                result = write_worker_periphery_units(
                    wp_spec,
                    systemd_user_dir=args.systemd_user_dir,
                    quadlet_dir=args.quadlet_dir,
                )
            else:
                result = {
                    "schema": WORKER_PERIPHERY_SCHEMA,
                    "version": 1,
                    "server_name": wp_spec.server_name,
                    "dry_run": bool(args.dry_run),
                    "units": render_worker_periphery_units(wp_spec),
                }
        elif args.command == "enroll-komodo-server":
            from .worker_periphery import enroll_komodo_server

            if args.periphery_public_key_file is not None:
                try:
                    pubkey_val = args.periphery_public_key_file.read_text(encoding="utf-8").strip()
                except OSError:
                    raise PlanError("periphery_public_key_file could not be read") from None
            else:
                pubkey_val = args.periphery_public_key
            result = enroll_komodo_server(
                komodo_url=args.komodo_url,
                server_name=args.server_name,
                periphery_public_key=pubkey_val,
                region=args.region,
                admin_username_secret=args.admin_username_secret,
                admin_password_secret=args.admin_password_secret,
                wait_ok=not args.no_wait,
                max_polls=args.max_polls,
                dry_run=args.dry_run,
            )
        elif args.command == "komodo-reconcile":
            from .komodo_live_reconcile import (
                parse_service_map,
                read_secret_file,
                reconcile_komodo_live,
            )

            admin_user = (
                read_secret_file(args.admin_username_file, "admin_username")
                if args.admin_username_file is not None
                else None
            )
            admin_pass = (
                read_secret_file(args.admin_password_file, "admin_password")
                if args.admin_password_file is not None
                else None
            )
            result = reconcile_komodo_live(
                pubkeys_path=args.pubkeys,
                state_path=args.state_file,
                history_path=args.history_file,
                releases_url=args.releases_url,
                tag_prefix=args.tag_prefix,
                komodo_url=args.komodo_url,
                service_map=parse_service_map(args.service_map),
                admin_username=admin_user,
                admin_password=admin_pass,
                admin_username_secret=args.admin_username_secret,
                admin_password_secret=args.admin_password_secret,
                dry_run=args.dry_run,
            )
        elif args.command == "render-reconcile-timer":
            from .komodo_live_reconcile import (
                ReconcileTimerSpec,
                parse_service_map,
                render_reconcile_timer_units,
                write_reconcile_timer_units,
            )

            timer_spec = ReconcileTimerSpec(
                fleet_manager_bin=args.fleet_manager_bin,
                pubkeys_path=args.pubkeys_path,
                state_path=args.state_path,
                history_path=args.history_path,
                komodo_url=args.komodo_url,
                releases_url=args.releases_url,
                tag_prefix=args.tag_prefix,
                on_boot_sec=args.on_boot_sec,
                on_unit_active_sec=args.on_unit_active_sec,
                randomized_delay_sec=args.randomized_delay_sec,
                admin_username_secret=args.admin_username_secret,
                admin_password_secret=args.admin_password_secret,
                service_map=parse_service_map(args.service_map),
                unit_name=args.unit_name,
            )
            if args.output_dir is not None:
                result = write_reconcile_timer_units(timer_spec, args.output_dir)
            else:
                result = {
                    "schema": "fleet-manager.reconcile-timer-units",
                    "version": 1,
                    "unit_name": timer_spec.unit_name,
                    "units": render_reconcile_timer_units(timer_spec),
                }
        elif args.command == "design":
            from .loadouts import design_loadout

            result = design_loadout(
                read(args.config, "config"), read(args.inventory, "inventory"),
                read(args.catalog, "catalog") if args.catalog else None, now=time.time(),
            )
        elif args.command == "doctor":
            from .client_diagnostics import diagnose_client

            result = diagnose_client()
        elif args.command == "inspect":
            result = cast(_InspectRelease, inspect_release)(
                read(args.release, "release"),
                read(args.observation, "observation") if args.observation else None,
                role=args.role, authority=args.authority, installation=args.installation,
                now=time.time(),
            )
        else:
            result = plan(read(args.template, "template"), read(args.config, "config") if args.config else None,
                          read(args.inventory, "inventory"), fleet_id=args.fleet_id,
                          machine_limit=args.machine_limit, now=time.time())
        serialized = canonical(result, output=True).decode("utf-8")
    except PlanError as exc:
        print(f"fleet-manager: {exc}", file=sys.stderr)
        return 1
    print(serialized)
    if args.command in (
        "doctor",
        "client-state",
        "client-generation",
        "compile-manifest",
        "init-gateway",
        "render-worker-periphery",
        "enroll-komodo-server",
        "komodo-reconcile",
        "render-reconcile-timer",
    ):
        return 0
    if args.command == "admit-manifest":
        return 0 if result["status"] == "admitted_standing" else 2
    if args.command == "reconcile":
        return 0 if result["status"] in ("dry_run_ok", "converged", "converged_with_unknown_hosts") else 2
    if args.command == "inspect":
        return 0 if result["status"] in ("installed", "ready") else 2
    return 2 if result["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
