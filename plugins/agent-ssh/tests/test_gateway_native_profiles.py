import base64
import json
import os
import shutil
import struct
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent_procutil import no_window_kwargs
from dropin_registry import atomic_write_text
from test_gateway_native import Provider, key, peer

from agent_ssh import (
    fragment_registry,
    gateway_authorization,
    gateway_directory,
    gateway_identity,
    gateway_profile,
    gateway_provider,
    gateway_sshd,
    ssh_profile,
)
from agent_ssh.gateway_native import MAX_BYTES, NativeGateway


def admitted_consumer(root: Path) -> tuple[Provider, NativeGateway, dict[str, Any]]:
    provider = Provider()
    gateway = NativeGateway(provider, provider.descriptor)
    gateway.enroll(peer())
    identity = root / "approved-client-key"
    identity.write_bytes(b"opaque existing private key; never read by projection")
    public = root / "approved-client-key.pub"
    public.write_text(key(1) + "\n", encoding="ascii")
    return provider, gateway, {
        "descriptor": deepcopy(provider.descriptor),
        "machine": "receiver",
        "environment": "windows",
        "gateway": "selected-gateway",
        "identity_file": identity,
        "public_key_file": public,
    }


def test_native_outbound_profiles_converge_without_fleet_and_preserve_unrelated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        gateway_authorization._windows_create_directory(tmp_path / "ssh")
    provider, gateway, scope = admitted_consumer(tmp_path)
    monkeypatch.setattr(
        gateway_provider, "_sdk", Mock(side_effect=AssertionError("Fleet invoked")),
    )

    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    config_d.mkdir(parents=True, exist_ok=True)
    unrelated = config_d / "50-manual.conf"
    unrelated.write_text("Host unrelated-box\n  HostName 192.0.2.10\n", encoding="utf-8")

    first = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    assert gateway_provider.NATIVE_PROFILES_CAPABILITY == "gateway-native-outbound-profiles-v1"
    assert "directory_revision" not in first and "directory_digest" not in first
    fragment = gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    original = fragment.read_bytes()
    sources = config_d.parent / gateway_profile._SOURCE_DIR
    receipt = next(sources.glob(gateway_provider._NATIVE_PROFILE_PREFIX + "*.json"))
    assert "revision" not in json.loads(receipt.read_text(encoding="utf-8"))
    assert not gateway_provider._versioned_provider_files(sources)
    retained = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sources.rglob("*")
        if path.is_file() and (path.suffix == ".json" or path.name == "known_hosts")
    }

    before_mtime = fragment.stat().st_mtime_ns
    real_emit = gateway_profile.emit_profile
    monkeypatch.setattr(
        gateway_profile, "emit_profile",
        Mock(side_effect=AssertionError("emit_profile invoked on unchanged native refresh")),
    )
    repeated = gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    assert repeated == fragment
    assert fragment.read_bytes() == original and fragment.stat().st_mtime_ns == before_mtime
    assert all(
        (path.read_bytes(), path.stat().st_mtime_ns) == before
        for path, before in retained.items()
    )
    monkeypatch.setattr(gateway_profile, "emit_profile", real_emit)

    # New peer joins the Gateway: existing consumer adds its SSH profile automatically.
    provider.descriptor["peers"].append({"machine": "fresh-devbox", "relay_port": 24003})
    provider.peers.append(peer("fresh-devbox", 3))
    second = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    updated = gateway_provider.apply_projection(second, config_d=config_d, ssh_config=ssh_config)
    assert updated == fragment
    assert fragment.read_bytes() != original
    assert unrelated.read_text(encoding="utf-8") == "Host unrelated-box\n  HostName 192.0.2.10\n"

    report = fragment_registry.FragmentRegistry(config_d).refresh()
    assert report.permits_probe("controller") and report.permits_probe("fresh-devbox")
    gateway_directory.validate_writer_destinations(
        config_d=config_d, ssh_config=ssh_config, authorization_dir=None,
        authorization_target=second["target"], authorization_controller=second["controller"],
        gateway=scope["gateway"], identity_file=scope["identity_file"],
    )

    executable = shutil.which("ssh")
    if not executable:
        pytest.skip("Native OpenSSH configuration consumer unavailable")
    result = subprocess.run(  # noqa: S603
        [executable, "-G", "-F", str(ssh_config), "fresh-devbox"],
        capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert "proxyjump selected-gateway" in result.stdout.lower()
    assert "port 24003" in result.stdout and "stricthostkeychecking true" in result.stdout


def test_later_full_setup_adds_outbound_profiles_reusing_same_inbound_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ssh_keygen = shutil.which("ssh-keygen")
    if not ssh_keygen:
        pytest.skip("Native ssh-keygen unavailable")
    monkeypatch.setattr(
        gateway_provider, "_sdk", Mock(side_effect=AssertionError("Fleet invoked")),
    )

    account = gateway_sshd._account()
    # Step 1: First-touch inbound-only bootstrap prepares local identity and authorization only.
    prepared = gateway_identity.prepare(
        tmp_path / "identity", Path(ssh_keygen), machine="receiver", user=account,
    )
    provider = Provider()
    gateway = NativeGateway(provider, provider.descriptor)
    enrolled = gateway.enroll(prepared.descriptor)
    assert enrolled.admission_submitted
    auth_dir = tmp_path / "authorization"
    inbound = gateway_authorization.projection_from_native(
        enrolled, descriptor=deepcopy(provider.descriptor),
        machine="receiver", environment="windows", public_key_file=prepared.client_public_key,
    )
    auth_file, changed = gateway_authorization.apply_projection(inbound, auth_dir)
    assert changed and not (tmp_path / "ssh").exists()
    enroll_calls_before = sum(cmd == ("import-peers",) for cmd, _ in provider.calls)
    key_bytes_before = prepared.client_key.read_bytes()

    # Later controller joins the Gateway while receiver is still inbound-only.
    provider.descriptor["peers"].append({"machine": "later-controller", "relay_port": 24003})
    provider.peers.append(peer("later-controller", 3))

    # Step 2: Later full setup reuses the exact same local identity without a second onboarding.
    reused = gateway_identity.prepare(
        tmp_path / "identity", Path(ssh_keygen), machine="receiver", user=account,
    )
    assert reused == prepared
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    outcome = gateway_directory.apply_native_update(
        gateway.inspect(), descriptor=deepcopy(provider.descriptor),
        machine="receiver", environment="windows", gateway="selected-gateway",
        identity_file=reused.client_key, public_key_file=reused.client_public_key,
        authorization_dir=auth_dir, config_d=config_d, ssh_config=ssh_config,
    )
    assert outcome["profiles"] == ["controller", "later-controller", "receiver"]
    assert outcome["authorization_file"] == str(auth_file)
    assert outcome["authorization_changed"] is True
    assert key(3) in auth_file.read_text(encoding="utf-8")
    assert prepared.client_key.read_bytes() == key_bytes_before
    assert sum(cmd == ("import-peers",) for cmd, _ in provider.calls) == enroll_calls_before


@pytest.mark.parametrize(
    "change",
    ["target", "environment", "public", "unadmitted", "pin", "raw", "gateway-collision"],
)
def test_native_profile_projection_refuses_invalid_inputs_without_writes(
    tmp_path: Path, change: str,
) -> None:
    provider, gateway, scope = admitted_consumer(tmp_path)
    if change == "target":
        scope["machine"] = "elsewhere"
    elif change == "environment":
        scope["environment"] = "other"
    elif change == "public":
        scope["public_key_file"].write_text(key(9), encoding="ascii")
    elif change == "unadmitted":
        provider.peers.pop()
    elif change == "pin":
        scope["descriptor"]["host_key"] = key(98)
    elif change == "gateway-collision":
        scope["gateway"] = "controller"
    observed = gateway.inspect()
    update: object = observed.directory if change == "raw" else observed
    with pytest.raises((ValueError, PermissionError)):
        gateway_provider.projection_from_native(update, **scope)
    assert not (tmp_path / "ssh").exists()


@pytest.mark.parametrize(
    "change",
    ["missing", "key", "host", "user", "port", "gateway-alias", "missing-receipt"],
)
def test_unversioned_native_profiles_never_rewind_or_rotate_accepted_peers(
    tmp_path: Path, change: str,
) -> None:
    provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    first = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    fragment = gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    sources = config_d.parent / gateway_profile._SOURCE_DIR
    receipt = next(sources.glob(gateway_provider._NATIVE_PROFILE_PREFIX + "*.json"))

    if change == "missing":
        provider.peers.pop(0)
    elif change in ("key", "host", "user"):
        provider.peers[0][{"key": "public_key", "host": "host_key", "user": "user"}[change]] = (
            "different" if change == "user" else key(7)
        )
    elif change == "port":
        provider.descriptor["peers"][1]["relay_port"] = 24004
        scope["descriptor"] = deepcopy(provider.descriptor)
        gateway = NativeGateway(provider, provider.descriptor)
    elif change == "gateway-alias":
        scope["gateway"] = "other-gateway"
    else:
        receipt.unlink()

    next_projection = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    before_fragment = fragment.read_bytes()
    before_receipt = receipt.read_bytes() if receipt.exists() else None
    with pytest.raises((ValueError, PermissionError)):
        gateway_provider.apply_projection(
            next_projection, config_d=config_d, ssh_config=ssh_config,
        )
    assert fragment.read_bytes() == before_fragment
    if before_receipt is not None:
        assert receipt.read_bytes() == before_receipt


def test_interrupted_native_profile_emission_keeps_receipt_and_allows_only_same_or_additive_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    old = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    fragment = gateway_provider.apply_projection(old, config_d=config_d, ssh_config=ssh_config)
    before = fragment.read_bytes()

    provider.descriptor["peers"].append({"machine": "fresh-devbox", "relay_port": 24003})
    provider.peers.append(peer("fresh-devbox", 3))
    new = gateway_provider.projection_from_native(gateway.inspect(), **scope)

    real_emit = gateway_profile.emit_profile
    monkeypatch.setattr(gateway_profile, "emit_profile", Mock(side_effect=OSError("interrupted")))
    with pytest.raises(OSError, match="interrupted"):
        gateway_provider.apply_projection(new, config_d=config_d, ssh_config=ssh_config)
    assert fragment.read_bytes() == before

    monkeypatch.setattr(gateway_profile, "emit_profile", real_emit)
    with pytest.raises(PermissionError):
        gateway_provider.apply_projection(old, config_d=config_d, ssh_config=ssh_config)
    assert fragment.read_bytes() == before
    retried = gateway_provider.apply_projection(new, config_d=config_d, ssh_config=ssh_config)
    assert retried == fragment
    assert b"Host fresh-devbox" in fragment.read_bytes()


def test_native_and_fleet_profile_modes_cannot_share_a_namespace(tmp_path: Path) -> None:
    _, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    native = gateway_provider.projection_from_native(gateway.inspect(), **scope)
    fragment = gateway_provider.apply_projection(native, config_d=config_d, ssh_config=ssh_config)
    before = fragment.read_bytes()

    fleet = {name: item for name, item in native.items() if name != "native_membership"}
    fleet.update(controller="gateway-a", directory_revision=1, directory_digest="a" * 64)
    with pytest.raises(ValueError, match="cannot become"):
        gateway_provider.apply_projection(fleet, config_d=config_d, ssh_config=ssh_config)
    assert fragment.read_bytes() == before

    with pytest.raises(ValueError, match="cannot become"):
        gateway_directory.validate_writer_destinations(
            config_d=config_d, ssh_config=ssh_config, authorization_dir=None,
            authorization_target=native["target"], authorization_controller="gateway-a",
            gateway=scope["gateway"], identity_file=scope["identity_file"],
        )


def test_combined_native_profile_receipt_larger_than_one_response_remains_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ssh_profile, "openssh_syntax_error", lambda *_args, **_kwargs: None)
    provider, _, scope = admitted_consumer(tmp_path)
    provider.descriptor["peers"] = [{"machine": "receiver", "relay_port": 24001}]
    provider.peers = [peer()]

    def public(number: int) -> str:
        wire = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32)
        return "ssh-ed25519 " + base64.b64encode(wire + number.to_bytes(32, "big")).decode()

    for index in range(1, 256):
        name = f"m{index:03}-" + "x" * 2000
        provider.descriptor["peers"].append({"machine": name, "relay_port": 24001 + index})
        provider.peers.append({
            "machine": name, "user": "owner",
            "public_key": public(index * 2), "host_key": public(index * 2 + 1),
        })
    scope["descriptor"] = deepcopy(provider.descriptor)
    observed = NativeGateway(provider, provider.descriptor).inspect()
    assert len(observed.descriptor_json) <= MAX_BYTES and len(observed.directory_json) <= MAX_BYTES
    value = gateway_provider.projection_from_native(observed, **scope)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    fragment = gateway_provider.apply_projection(value, config_d=config_d, ssh_config=ssh_config)
    sources = config_d.parent / gateway_profile._SOURCE_DIR
    receipt = next(sources.glob(gateway_provider._NATIVE_PROFILE_PREFIX + "*.json"))
    assert MAX_BYTES < receipt.stat().st_size <= 4 * MAX_BYTES
    gateway_provider.validate_native_projection(value, config_d=config_d)
    repeated = gateway_provider.apply_projection(value, config_d=config_d, ssh_config=ssh_config)
    assert repeated == fragment


def test_apply_native_update_preflights_authorization_before_mutating_profiles(
    tmp_path: Path,
) -> None:
    _provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    auth_dir = tmp_path / "authorization"
    gateway_authorization._root(auth_dir)
    (auth_dir / "retained").write_bytes(b"foreign owner content")

    with pytest.raises(ValueError, match=r"dedicated authorization directory|owner binding"):
        gateway_directory.apply_native_update(
            gateway.inspect(), authorization_dir=auth_dir,
            config_d=config_d, ssh_config=ssh_config, **scope,
        )
    assert not config_d.exists()
    assert not (config_d.parent / ssh_profile._LOCK_DIR_NAME).exists()
    assert (auth_dir / "retained").read_bytes() == b"foreign owner content"


def test_interrupted_first_native_receipt_write_allows_identical_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    first = gateway_provider.projection_from_native(gateway.inspect(), **scope)

    def fail_first_receipt(path: Path, content: str, *args: Any, **kwargs: Any) -> Any:
        if path.name.startswith(gateway_provider._NATIVE_PROFILE_PREFIX):
            raise OSError("interrupted receipt write")
        return atomic_write_text(path, content, *args, **kwargs)

    monkeypatch.setattr(gateway_provider, "atomic_write_text", fail_first_receipt)
    with pytest.raises(OSError, match="interrupted receipt write"):
        gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)

    sources = config_d.parent / gateway_profile._SOURCE_DIR
    assert not list(sources.glob("gateway-provider-input-*.json"))
    assert not list(sources.glob(gateway_provider._NATIVE_PROFILE_PREFIX + "*.json"))
    assert not config_d.exists()

    monkeypatch.setattr(gateway_provider, "atomic_write_text", atomic_write_text)
    fragment = gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    assert b"Host controller" in fragment.read_bytes()


def test_interrupted_first_native_emission_stays_retryable_with_same_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    first = gateway_provider.projection_from_native(gateway.inspect(), **scope)

    real_emit = gateway_profile.emit_profile
    monkeypatch.setattr(
        gateway_profile, "emit_profile", Mock(side_effect=OSError("interrupted emission")),
    )
    with pytest.raises(OSError, match="interrupted emission"):
        gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    assert not (config_d / ssh_profile.fragment_name("gateway")).exists()

    monkeypatch.setattr(gateway_profile, "emit_profile", real_emit)
    fragment = gateway_provider.apply_projection(first, config_d=config_d, ssh_config=ssh_config)
    assert b"Host controller" in fragment.read_bytes()


@pytest.mark.parametrize(
    "case", ["relative-auth", "overlap-config-d", "overlap-parent", "dangling-symlink"],
)
def test_apply_native_update_rejects_fresh_invalid_or_overlapping_destinations(
    tmp_path: Path, case: str,
) -> None:
    _provider, gateway, scope = admitted_consumer(tmp_path)
    config_d = tmp_path / "ssh" / "config.d"
    ssh_config = tmp_path / "ssh" / "config"
    if case == "relative-auth":
        auth_dir = Path("relative-authorization")
    elif case == "overlap-config-d":
        auth_dir = config_d
    elif case == "overlap-parent":
        auth_dir = config_d.parent
    else:
        auth_dir = tmp_path / "dangling-auth"
        try:
            auth_dir.symlink_to(tmp_path / "missing-target", target_is_directory=True)
        except OSError:
            pytest.skip("Symlink creation unavailable")

    with pytest.raises((ValueError, PermissionError, OSError)):
        gateway_directory.apply_native_update(
            gateway.inspect(), authorization_dir=auth_dir,
            config_d=config_d, ssh_config=ssh_config, **scope,
        )
    assert not config_d.exists()
    assert not ssh_config.exists()
    assert not (config_d.parent / gateway_profile._SOURCE_DIR).exists()
