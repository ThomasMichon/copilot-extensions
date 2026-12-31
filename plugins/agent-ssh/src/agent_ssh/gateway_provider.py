"""Fleet directional-policy/public-directory adapter for the existing SSH emitter."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from dropin_registry import atomic_write_text

from . import gateway_native, gateway_profile, ssh_profile
from .file_lock import exclusive_file_lock

NATIVE_PROFILES_CAPABILITY = "gateway-native-outbound-profiles-v1"
_NATIVE_PROFILE_PREFIX = "gateway-native-provider-"


def _sdk() -> tuple[Any, Any, Any]:
    try:
        from fleet_manager.gateway_ssh_policy import GatewaySSHPolicy
        from fleet_manager.gateway_ssh_provider import project_gateway_profiles
        from fleet_manager.planning import decode
    except ImportError as exc:
        raise RuntimeError("Gateway provider setup requires a current agent-ssh[fleet] installation") from exc
    return GatewaySSHPolicy, project_gateway_profiles, decode


def _read(path: Path) -> bytes:
    with path.open("rb") as stream:
        value = stream.read(gateway_profile.MAX_INPUT_BYTES + 1)
    if len(value) > gateway_profile.MAX_INPUT_BYTES:
        raise ValueError("Gateway provider source exceeds 1 MiB")
    return value


def projection(
    policy_path: Path, directory_path: Path, *, machine: str, environment: str,
    gateway: str, identity_file: Path, public_key_file: Path,
) -> dict[str, Any]:
    policy_type, compile_profiles, decode = _sdk()
    policy = policy_type.from_dict(decode(_read(policy_path)))
    directory = decode(_read(directory_path))
    with public_key_file.expanduser().open("rb") as stream:
        public = stream.read(257)
    if len(public) > 256:
        raise ValueError("Gateway local public-key file exceeds its bound")
    value: dict[str, Any] = compile_profiles(
        policy, directory, machine=machine, environment=environment, gateway=gateway,
        identity_file=str(identity_file.expanduser()), local_public_key=public.decode("ascii").strip(),
    )
    value["config"] = gateway_profile.validate_config(value["config"])
    return value


def projection_from_native(
    update: object, *, descriptor: object, machine: str, environment: str,
    gateway: str, identity_file: Path, public_key_file: Path,
) -> dict[str, Any]:
    """Project an authenticated native Gateway observation without requiring Fleet."""
    if not isinstance(update, gateway_native.Observation):
        raise ValueError("An authenticated native Gateway observation is required")
    selected = update.validated(descriptor)
    native, directory = selected.descriptor, selected.directory
    if native["machine"] != machine or environment not in ("windows", "linux", "wsl"):
        raise PermissionError("Native membership differs from the selected local target")
    with public_key_file.expanduser().open("rb") as stream:
        public = stream.read(257)
    if len(public) > 256:
        raise ValueError("Gateway local public-key file exceeds its bound")
    public_key = gateway_profile._public_key(public.decode("ascii").strip())
    target = next((row for row in directory["peers"] if row["machine"] == machine), None)
    if target is None or target["public_key"] != public_key:
        raise PermissionError("Native Gateway has not admitted this local identity")
    scope = {name: native[name] for name in ("gateway_user", "host_key", "server_port")}
    controller = "native:" + hashlib.sha256(gateway_native._encode(scope)).hexdigest()
    ports = {row["machine"]: row["relay_port"] for row in native["peers"]}
    config = gateway_profile.validate_config({
        "schema": "agent-ssh.gateway-profile", "version": 1, "gateway": gateway,
        "identity_file": str(identity_file.expanduser()),
        "machines": [{
            "name": row["machine"], "user": row["user"],
            "reverse_port": ports[row["machine"]], "host_key": row["host_key"],
        } for row in directory["peers"]],
    })
    return {
        "state": "configured", "target": {"machine": machine, "environment": environment},
        "controller": controller, "config": config,
        "native_membership": {
            "descriptor": native, "directory": directory, "gateway": config["gateway"],
        },
    }


def _versioned_provider_files(sources: Path) -> list[Path]:
    if not sources.exists():
        return []
    return [
        path for path in sources.glob("gateway-provider-*.json")
        if not path.name.startswith("gateway-provider-input-")
    ]


def _native_profile_state(
    target: dict[str, Any], controller: str, sources: Path,
) -> tuple[Path, dict[str, Any] | None]:
    scope = json.dumps({"target": target, "controller": controller}, sort_keys=True).encode("utf-8")
    path = sources / (_NATIVE_PROFILE_PREFIX + hashlib.sha256(scope).hexdigest() + ".json")
    if not (path.exists() or path.is_symlink()):
        return path, None
    prior = json.loads(gateway_profile._read_owned_file(path), object_pairs_hook=gateway_profile._object)
    if (
        not isinstance(prior, dict)
        or set(prior) != {"version", "target", "controller", "gateway", "descriptor", "directory"}
        or type(prior["version"]) is not int or prior["version"] != 1
        or prior["target"] != target or prior["controller"] != controller
        or not isinstance(prior["gateway"], str)
        or gateway_profile._alias(prior["gateway"]) != prior["gateway"]
    ):
        raise ValueError("Gateway native profile receipt is invalid; inspect it without resetting it")
    selected = gateway_native.Observation(
        gateway_native._encode(prior["descriptor"]), gateway_native._encode(prior["directory"]),
    ).validated(prior["descriptor"])
    return path, {**prior, "descriptor": selected.descriptor, "directory": selected.directory}


def _check_native_profiles(value: dict[str, Any], sources: Path, managed: Path) -> tuple[Path, str]:
    if _versioned_provider_files(sources):
        raise ValueError("Versioned Fleet profiles cannot become unversioned native membership")
    path, prior = _native_profile_state(value["target"], value["controller"], sources)
    if sources.exists() and any(
        entry != path for entry in sources.glob(_NATIVE_PROFILE_PREFIX + "*.json")
    ):
        raise ValueError("Native profile state belongs to another target/controller")
    membership = value["native_membership"]
    if prior is None:
        if (
            (sources.exists() and any(sources.glob("gateway-provider-input-*.json")))
            or os.path.lexists(managed / ssh_profile.fragment_name("gateway"))
        ):
            raise ValueError("Existing native profiles have no membership receipt; preserve them")
        observed = gateway_native.Observation(
            gateway_native._encode(membership["descriptor"]),
            gateway_native._encode(membership["directory"]),
        ).validated(membership["descriptor"])
    else:
        if membership["gateway"] != prior["gateway"]:
            raise ValueError("Native profile gateway alias differs from accepted state")
        observed = gateway_native.Observation(
            gateway_native._encode(membership["descriptor"]),
            gateway_native._encode(membership["directory"]),
        ).validated(prior["descriptor"])
        current = {row["machine"]: row for row in observed.directory["peers"]}
        if any(current.get(row["machine"]) != row for row in prior["directory"]["peers"]):
            raise ValueError("Unversioned native membership cannot remove or replace accepted identities")
    accepted = {
        "version": 1, "target": value["target"], "controller": value["controller"],
        "gateway": membership["gateway"],
        "descriptor": observed.descriptor, "directory": observed.directory,
    }
    return path, gateway_profile._json(accepted)


def validate_native_projection(value: dict[str, Any], *, config_d: Path | None = None) -> None:
    """Check incoming native profile membership against retained state without writing."""
    managed = (config_d or ssh_profile._ssh_dir() / "config.d").expanduser().absolute()
    sources = managed.parent / gateway_profile._SOURCE_DIR
    _check_native_profiles(value, sources, managed)


def _directory_state(target: dict[str, Any], controller: str, sources: Path) -> tuple[Path, dict[str, Any] | None]:
    scope = json.dumps({
        "target": target, "controller": controller,
    }, sort_keys=True).encode("utf-8")
    floor = sources / ("gateway-provider-" + hashlib.sha256(scope).hexdigest() + ".json")
    prior = None
    if floor.exists() or floor.is_symlink():
        prior = json.loads(gateway_profile._read_owned_file(floor))
        if (
            not isinstance(prior, dict) or set(prior) != {
                "version", "target", "controller", "directory_revision", "directory_digest",
            }
            or type(prior["version"]) is not int or prior["version"] != 1
            or prior["target"] != target or prior["controller"] != controller
            or type(prior["directory_revision"]) is not int or prior["directory_revision"] < 1
            or not isinstance(prior["directory_digest"], str)
            or re.fullmatch(r"[0-9a-f]{64}", prior["directory_digest"]) is None
        ):
            raise ValueError("Gateway provider revision state is invalid; inspect it without resetting it")
    return floor, prior


def _directory_floor(value: dict[str, Any], sources: Path) -> tuple[Path, str]:
    accepted = {
        "version": 1, "target": value["target"], "controller": value["controller"],
        "directory_revision": value["directory_revision"],
        "directory_digest": value["directory_digest"],
    }
    floor, prior = _directory_state(value["target"], value["controller"], sources)
    if prior is not None:
        if accepted["directory_revision"] < prior["directory_revision"]:
            raise ValueError("Gateway public directory is older than the accepted revision")
        if (
            accepted["directory_revision"] == prior["directory_revision"]
            and accepted["directory_digest"] != prior["directory_digest"]
        ):
            raise ValueError("Gateway public directory changed without a new revision")
    return floor, gateway_profile._json(accepted)


def accept_directory(value: dict[str, Any], sources: Path) -> None:
    """Retain the accepted input floor under the caller's directory lock."""
    floor, data = _directory_floor(value, sources)
    if not floor.exists() or gateway_profile._read_owned_file(floor) != data:
        atomic_write_text(floor, data)


def _native_profiles_published(
    selected: dict[str, Any], sources: Path, managed: Path, ssh_config: Path | None,
) -> Path | None:
    """Return the existing fragment only when snapshot, fragment and root Include match."""
    if not managed.is_dir():
        return None
    canonical_managed = ssh_profile._regular_config_directory(managed)
    fragment = managed / ssh_profile.fragment_name("gateway")
    target_fragment = canonical_managed / fragment.name
    if not os.path.lexists(target_fragment):
        return None
    snapshot, registry, files = gateway_profile.profile_sources(selected, sources)
    if not snapshot.exists() or snapshot.is_symlink():
        return None
    ssh_profile._regular_config_directory(snapshot)
    if {path.name for path in snapshot.iterdir()} != set(files):
        return None
    for name, content in files.items():
        if gateway_profile._read_owned_file(snapshot / name) != content:
            return None
    expected_fragment = ssh_profile.render_fragment(
        registry, gateway_profile._MODULE,
        registry_path=snapshot / "registry.json", module_path=snapshot / "module.json",
    )
    if gateway_profile._read_owned_file(target_fragment) != expected_fragment:
        return None
    root = ssh_config or (ssh_profile._ssh_dir() / "config")
    if not os.path.lexists(root):
        return None
    target_root = ssh_profile._root_config_target(root)
    include_line = ssh_profile._include_line(managed)
    existing_root = target_root.read_text(encoding="utf-8")
    if not any(line.strip() == include_line for line in existing_root.splitlines()):
        return None
    return fragment


def apply_projection(
    value: dict[str, Any], *, config_d: Path | None, ssh_config: Path | None,
) -> Path:
    """Accept a monotonic or additive native directory, then use the sole profile writer."""
    selected = gateway_profile.validate_config(value["config"])
    identity = Path(selected["identity_file"]).resolve(strict=True)
    if not identity.is_file():
        raise ValueError("Gateway identity file is unavailable")
    managed = (config_d or ssh_profile._ssh_dir() / "config.d").expanduser().absolute()
    root_config = (ssh_config or ssh_profile._ssh_dir() / "config").expanduser().resolve()
    sources = managed.parent / gateway_profile._SOURCE_DIR
    if (
        identity == root_config or identity.is_relative_to(managed.resolve())
        or identity.is_relative_to(sources.resolve())
    ):
        raise ValueError("Gateway identity cannot be a managed configuration/source file")
    sources.mkdir(mode=0o700, parents=True, exist_ok=True)
    sources = ssh_profile._regular_config_directory(sources)
    with exclusive_file_lock(sources / "gateway-provider.lock"):
        native_receipt: tuple[Path, str] | None = None
        if "native_membership" in value:
            native_receipt = _check_native_profiles(value, sources, managed)
        else:
            if any(sources.glob(_NATIVE_PROFILE_PREFIX + "*.json")):
                raise ValueError("Native profiles cannot become a versioned Fleet directory")
            _directory_floor(value, sources)
        data = gateway_profile._json(selected)
        config = sources / (
            "gateway-provider-input-" + hashlib.sha256(data.encode()).hexdigest() + ".json"
        )
        if config.exists() or config.is_symlink():
            if gateway_profile._read_owned_file(config) != data:
                raise ValueError("Gateway retained provider input differs from its content address")
        # Accepted input is not applied-state proof. For native profiles, write
        # the receipt before creating the input file so an interrupted first
        # receipt write leaves no unreceipted input blocking an identical retry.
        if native_receipt is not None:
            receipt, receipt_data = native_receipt
            receipt_unchanged = (
                receipt.exists() and gateway_profile._read_owned_file(receipt) == receipt_data
            )
            if not receipt_unchanged:
                atomic_write_text(receipt, receipt_data)
            if not config.exists():
                atomic_write_text(config, data)
            if receipt_unchanged:
                published = _native_profiles_published(selected, sources, managed, ssh_config)
                if published is not None:
                    return published
        else:
            if not config.exists():
                atomic_write_text(config, data)
            accept_directory(value, sources)
        return gateway_profile.emit_profile(config, config_d=managed, ssh_config=ssh_config)


def command(args: Any) -> int:
    try:
        value = projection(
            args.policy, args.directory, machine=args.machine, environment=args.environment,
            gateway=args.gateway, identity_file=args.identity_file, public_key_file=args.public_key_file,
        )
        fragment = apply_projection(value, config_d=args.config_d, ssh_config=args.ssh_config) if args.apply else None
        print(json.dumps({
            "version": 1, "state": value["state"], "controller": value["controller"],
            "directory_revision": value["directory_revision"], "directory_digest": value["directory_digest"],
            "profiles": [row["name"] for row in value["config"]["machines"]],
            "excluded": value["excluded"], "applied": fragment is not None,
            "fragment": str(fragment) if fragment else None,
            "enrollment_performed": False, "connection_attempted": False,
            "live_readiness_verified": False,
        }, sort_keys=True))
        return 0
    except (OSError, RuntimeError, UnicodeError, ValueError, RecursionError) as exc:
        import sys

        print(
            f"[FAIL] Gateway provider: {exc}. Preserve existing keys and revision state.",
            file=sys.stderr,
        )
        return 2


def add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("gateway-provider", help="Project Fleet policy and admitted public bindings")
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--environment", required=True, choices=("windows", "wsl", "linux"))
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--identity-file", required=True, type=Path)
    parser.add_argument("--public-key-file", required=True, type=Path)
    parser.add_argument("--config-d", type=Path)
    parser.add_argument("--ssh-config", type=Path)
    parser.add_argument("--apply", action="store_true", help="Explicitly publish the managed local profiles")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=command)
