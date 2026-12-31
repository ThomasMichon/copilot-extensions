"""Registry helper custody tests with only synthetic Vault and copier processes."""

from __future__ import annotations

import io
import json
import logging
import os
import socket
import sys
import tempfile
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from agent_vault import (
    cache,
    cli,
    config,
    extensions,
    registry_copy,
    registry_credential,
    rendezvous,
    service_cache,
    service_cache_epochs,
    service_cache_store,
)
from agent_vault.cache_dpapi import CacheProtectionError
from agent_vault.credential_reads import CredentialRead, read_credential
from agent_vault.registry_bindings import RegistryError

if TYPE_CHECKING:
    from agent_vault.service import VaultService

HOST = "registry.example.test"
REPO = f"{HOST}/team/candidate"
ENTRY = "Registries/example"
TAG = "candidate-v1"
FAKE = "synthetic-registry-fixture"
SEND_COMMAND = cli.send_command


@pytest.fixture(autouse=True)
def owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR",
        "AGENT_VAULT_HOME", "AGENT_VAULT_RUN_DIR", "AGENT_VAULT_CACHE_DIR", "TMP",
    ):
        directory = tmp_path / key
        directory.mkdir()
        monkeypatch.setenv(key, str(directory))
        if key == "TMP":
            monkeypatch.setenv("TMPDIR", str(directory))
            monkeypatch.setenv("TEMP", str(directory))
            monkeypatch.setattr(tempfile, "tempdir", str(directory))
    monkeypatch.delenv(registry_credential.BROKER_ENV, raising=False)
    monkeypatch.delenv(config.PINNED_CONTEXT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    settings = tmp_path / "config.json"
    settings.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(config.CONFIG_ENV, str(settings))
    monkeypatch.setattr(config, "resolve_context", lambda **_kwargs: SimpleNamespace(group=""))

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("unexpected real Vault contact, activation or write")

    monkeypatch.setattr(cli, "ensure_service", forbidden)
    monkeypatch.setattr(cli, "send_command", forbidden)
    monkeypatch.setattr(cache, "get_cache", forbidden)
    connect = socket.socket.connect

    def guarded_connect(sock: socket.socket, address: str) -> None:
        assert sock.family not in {socket.AF_INET, socket.AF_INET6}, "unexpected network contact"
        connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    policy = tmp_path / "registry-bindings.json"
    _write(policy)
    return policy


def _write(policy: Path, **fields: object) -> None:
    binding = {"url": f"https://{REPO}", "entry": ENTRY, "allow_injection": True, "copy_tag": TAG}
    policy.write_text(json.dumps({"version": 1, "bindings": [{**binding, **fields}]}), "utf-8")


def _request(key: str = REPO) -> dict[str, str]:
    result: dict[str, str] = json.loads(
        registry_credential.request("get", io.BytesIO((key + "\n").encode())),
    )
    return result


@pytest.mark.parametrize("key", [
    HOST, f"https://{HOST}", f"{REPO}2", f"{REPO}/nested", f"{REPO}:{TAG}", f"{REPO}/",
    f"{HOST}:443/team/candidate", f"http://{REPO}", f"https://alias.{REPO}",
    f"https://other@{REPO}", f"{REPO}%2f", f"{REPO}?query",
    f"{HOST}/team/../team/candidate", f"{REPO}\nextra",
])
def test_refuses_unbound_or_ambiguous_request_before_vault(key: str) -> None:
    with pytest.raises(RegistryError):
        _request(key)


def test_policy_is_native_enabled_and_unambiguous(owner: Path) -> None:
    _write(owner, allow_injection=False)
    with pytest.raises(RegistryError, match="No active binding"):
        _request()
    _write(owner)
    policy = json.loads(owner.read_text("utf-8"))
    policy["bindings"] *= 2
    owner.write_text(json.dumps(policy), "utf-8")
    with pytest.raises(RegistryError, match="Duplicate"):
        _request()
    owner.write_text('{"version":1,"version":1,"bindings":[]}', "utf-8")
    with pytest.raises(RegistryError, match="invalid"):
        _request()
    owner.unlink()
    (owner.parent / ".agent-vault.json").write_text(
        json.dumps({"registry_bindings": policy}), "utf-8",
    )
    with pytest.raises(RegistryError, match="unavailable"):
        _request()


def test_list_store_and_erase_do_not_consume_or_expose_inputs() -> None:
    class Unreadable(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            pytest.fail("mutating or inventory request read stdin")

    assert registry_credential.request("list", Unreadable()) == b"{}\n"
    for operation in ("store", "erase"):
        with pytest.raises(RegistryError, match="read-only"):
            registry_credential.request(operation, Unreadable())


def test_cache_first_uses_readonly_cache_and_protocol_stdout_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []

    def get(entry: str, field: str, **options: object) -> str:
        assert entry == ENTRY and options["readonly"] is True
        calls.append(field)
        print(FAKE)
        print(FAKE, file=sys.stderr)
        logging.critical(FAKE)
        return {"username": "test-user", "password": FAKE}[field]

    monkeypatch.setattr(cache, "get_cache", lambda: SimpleNamespace(enabled=True, get=get))
    assert _request(f"https://{REPO}") == {
        "ServerURL": f"https://{REPO}", "Username": "test-user", "Secret": FAKE,
    }
    assert calls == ["username", "password"]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("legacy", [False, True])
def test_cache_miss_requires_running_non_persisting_owner(
    monkeypatch: pytest.MonkeyPatch, legacy: bool,
) -> None:
    calls = []
    monkeypatch.setattr(
        cache, "get_cache", lambda: SimpleNamespace(enabled=True, get=lambda *_a, **_kw: None),
    )
    monkeypatch.setattr(cli, "_ready_for_work", lambda reply: reply == {"ok": True})

    def send(request: dict[str, str], **options: object) -> dict[str, object]:
        assert options["strict_endpoint"] is True and options["require_endpoint"] is True
        calls.append(request["action"])
        if request["action"] == "ping":
            assert request == {"action": "ping"}
            return {"ok": True}
        assert request == {
            "action": "get-readonly", "entry": ENTRY, "field": request["field"],
        }
        assert options["timeout"] == 10.0
        return {"ok": False, "error": FAKE} if legacy else {
            "ok": True, "value": {"username": "test-user", "password": FAKE}[request["field"]],
        }

    monkeypatch.setattr(cli, "send_command", send)
    if legacy:
        with pytest.raises(RegistryError, match="unavailable") as error:
            _request()
        assert FAKE not in str(error.value)
    else:
        assert _request()["Secret"] == FAKE
    assert calls == ["ping", "get-readonly"] * (1 if legacy else 2)


@pytest.mark.parametrize("peer_responds", [True, False])
def test_readonly_cache_miss_retains_readiness_checked_endpoint(
    monkeypatch: pytest.MonkeyPatch, peer_responds: bool,
) -> None:
    monkeypatch.setattr(cli, "send_command", SEND_COMMAND)
    monkeypatch.setattr(cli, "IS_WINDOWS", False)
    monkeypatch.setattr(cli, "IS_WSL", False)
    monkeypatch.setattr(config, "resolve_context", lambda **_kwargs: SimpleNamespace(
        group="", kpdb=None, vault_name=None, port=0, sources={"port": "default"},
    ))
    monkeypatch.setattr(cache, "get_cache", lambda: SimpleNamespace(enabled=False))
    transports = extensions.ExtensionRegistry()
    transports._loaded = True
    monkeypatch.setattr(extensions, "_REGISTRY", transports)
    endpoints = iter(("tcp:127.0.0.1:12345", "tcp:127.0.0.1:12346"))
    monkeypatch.setattr(
        cli, "_discover_endpoint", lambda *_a, **_kw: rendezvous.Endpoint.parse(next(endpoints)),
    )
    calls = []

    def send(
        request: dict[str, str], _host: str, port: int, _timeout: float | None,
    ) -> dict[str, object] | None:
        calls.append((request["action"], port))
        if request["action"] == "ping":
            return {"ok": True}
        if port != 12345:
            return {"ok": True, "value": "fixture-unqualified-peer"}
        return {"ok": True, "value": FAKE} if peer_responds else None

    monkeypatch.setattr(cli, "_send_tcp", send)
    result = read_credential(
        SimpleNamespace(entry=ENTRY, field="password", strict_cache=True), non_persisting=True,
    )
    assert result.code == (0 if peer_responds else 1)
    assert result.value == (FAKE if peer_responds else None)
    assert calls == [("ping", 12345), ("get-readonly", 12345)]


@pytest.mark.parametrize("locked", [False, True])
def test_non_persisting_service_read_never_unlocks_or_populates(
    monkeypatch: pytest.MonkeyPatch, locked: bool,
) -> None:
    class NoWrite:
        group = ""

        def record(self, *_args: str, **_kwargs: object) -> None:
            assert _kwargs["readonly"] is True
            return None

        def revocation_state(self, *_args: str, **_kwargs: object) -> None:
            return None

    monkeypatch.setattr(service_cache, "cache_enabled_state", lambda: True)
    monkeypatch.setattr(service_cache, "backend_custody", lambda *_args: nullcontext())
    monkeypatch.setattr(service_cache, "ServiceCacheStore", lambda *_args: NoWrite())
    monkeypatch.setattr(service_cache, "binding_for", lambda *_args: "test-binding")
    keeper = SimpleNamespace(
        has_password=lambda _kpdb: not locked,
        get_entry=lambda *_args: pytest.fail("read locked backend") if locked else FAKE,
    )
    service = SimpleNamespace(
        _credential_lock=nullcontext(), cli=keeper, cache={}, _credential_generations={},
        _request_ctx=SimpleNamespace(), _blocked_service_cache=set(),
        _check_password_ttl=lambda: None,
    )
    assert service_cache.read(
        cast("VaultService", service), cast("cache.PersistentCache", object()),
        "synthetic.kdbx", ENTRY, "password", "", False, persist=False,
    ) == (None if locked else FAKE)
    assert not service.cache and not service._credential_generations


def test_readonly_service_record_refuses_pending_rotation_without_revocation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    database = str(tmp_path / "synthetic.kdbx")
    binding = "fixture-binding"
    payload = {
        "entries": {ENTRY: {"password": {
            "rotation": {"candidate": "fixture-pending", "operation": 2, "previous": None},
        }}},
        service_cache_store.COLLECTION: {
            binding: {
                "database": service_cache_store.database_binding(database),
                "entry": ENTRY, "field": "password", "value": FAKE,
            },
        },
    }
    effects = []

    def write(store: dict[str, object]) -> bool:
        assert store[service_cache_store.COLLECTION] == {}
        effects.append("cache rewrite")
        return True

    persistent = SimpleNamespace(
        enabled=True, _root_dir=tmp_path, _read_store=lambda **_kw: deepcopy(payload),
        _write_store_unlocked=write,
    )
    monkeypatch.setattr(service_cache_store, "cache_enabled", lambda: True)
    monkeypatch.setattr(service_cache_store, "binding_for", lambda *_args: binding)
    monkeypatch.setattr(service_cache_epochs, "guard", lambda *_args: nullcontext())
    monkeypatch.setattr(service_cache_epochs, "revoke", lambda *_args: effects.append("epoch"))
    record = service_cache_store.ServiceCacheStore(
        cast("cache.PersistentCache", persistent), database, "",
    )
    with pytest.raises(CacheProtectionError, match="pending rotation"):
        record.record(ENTRY, readonly=True)
    assert not effects
    assert record.record(ENTRY) is None
    assert effects == ["epoch", "cache rewrite"]


@pytest.mark.parametrize("target", [
    f"{REPO}:other", f"{REPO}2:{TAG}", f"{REPO}/nested:{TAG}", REPO,
    f"docker://{REPO}:{TAG}", f"{REPO}@sha256:{'0' * 64}",
])
def test_copy_refuses_unadmitted_destination_before_launch(
    monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    monkeypatch.setattr(registry_copy, "_skopeo", lambda: pytest.fail("looked up copier"))
    with pytest.raises(RegistryError):
        registry_copy.copy("unused", target)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux Unix-socket peer credentials")
@pytest.mark.parametrize("flag", ["--dry-run", "-n"])
def test_dry_run_admits_only_bound_tag_and_never_touches_copier_or_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str,
) -> None:
    archive = tmp_path / "dry-run.oci"
    archive.touch()
    monkeypatch.setattr(registry_copy, "_skopeo", lambda: pytest.fail("looked up copier"))
    assert cli.main(["registry-copy", flag, str(archive), f"{REPO}:{TAG}"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "dry_run": True, "source": f"oci-archive:{archive}", "destination": f"docker://{REPO}:{TAG}",
        "copier": "skopeo", "all": True, "preserve_digests": True, "tls_verify": True,
        "cache_only": False,
    }
    assert not captured.err
    assert cli.main(["registry-copy", flag, str(archive), f"{REPO}:other"]) == 1
    assert "not the binding's admitted" in capsys.readouterr().err
    assert not list(Path(os.environ["TMPDIR"]).iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux Unix-socket peer credentials")
@pytest.mark.parametrize(
    "scenario", ["copy", "escaped-fields", "wrong-host", "wrong-parent", "no-helper"],
)
def test_skopeo_host_only_protocol_through_scoped_authfile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    archive = tmp_path / "test archive.oci"
    archive.write_bytes(b"synthetic archive")
    copier = tmp_path / "skopeo"
    helper = tmp_path / registry_credential.HELPER
    src = Path(registry_credential.__file__).resolve().parents[1]
    helper.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(src)!r})\n"
        "from agent_vault.registry_credential import main\nsys.exit(main())\n", "utf-8",
    )
    helper.chmod(0o700)
    copier.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, subprocess, sys\n"
        f"assert 'REGISTRY_AUTH_FILE' not in os.environ and {FAKE!r} not in repr(os.environ)\n"
        f"assert {FAKE!r} not in repr(sys.argv)\n"
        "assert sys.argv[5:9] == ["
        "'copy', '--all', '--preserve-digests', '--dest-tls-verify=true']\n"
        f"assert sys.argv[-2:] == [{f'oci-archive:{archive}'!r}, {f'docker://{REPO}:{TAG}'!r}]\n"
        "config = json.loads(pathlib.Path(sys.argv[10]).read_text())\n"
        f"assert config == {{'auths': {{}}, 'credHelpers': {{{HOST!r}: 'agent-vault'}}}}\n"
        "assert 'containers-auth.json' in "
        "(pathlib.Path.home() / '.config/containers/registries.conf').read_text()\n"
        f"print({FAKE!r}, file=sys.stderr)\n"
        f"scenario = {scenario!r}\n"
        "if scenario == 'no-helper': sys.exit(0)\n"
        "argv = ['docker-credential-' + next(iter(config['credHelpers'].values())), 'get']\n"
        "if scenario == 'wrong-parent':\n"
        "    argv = [sys.executable, '-c', "
        "'import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))', *argv]\n"
        f"key = 'unbound.example.test' if scenario == 'wrong-host' else {HOST!r}\n"
        "result = subprocess.run(argv, input=key, text=True, capture_output=True)\n"
        "if scenario not in ('copy', 'escaped-fields'):\n"
        "    assert result.returncode != 0 and not result.stdout\n"
        "    sys.exit(2)\n"
        "assert result.returncode == 0, result.stderr\n"
        "cred = json.loads(result.stdout)\n"
        "if scenario == 'escaped-fields':\n"
        "    assert cred['Username'] == chr(92) * 4096 and cred['Secret'] == chr(34) * 4096\n"
        f"else: assert cred['Secret'] == {FAKE!r}\n",
        "utf-8",
    )
    copier.chmod(0o700)
    monkeypatch.setattr(registry_copy, "_skopeo", lambda: copier)
    monkeypatch.setattr(registry_copy, "_helper", lambda: helper)
    monkeypatch.setenv("REGISTRY_AUTH_FILE", str(tmp_path / "untrusted-auth.json"))
    fields = []

    def read(args: SimpleNamespace, *, non_persisting: bool) -> CredentialRead:
        assert non_persisting and args.cache_only
        fields.append(args.field)
        values = (
            {"username": "\\" * 4096, "password": '"' * 4096} if scenario == "escaped-fields" else
            {"username": "test-user", "password": FAKE}
        )
        return CredentialRead(0, values[args.field])

    monkeypatch.setattr(registry_credential, "read_credential", read)
    if scenario in ("copy", "escaped-fields"):
        registry_copy.copy(str(archive), f"{REPO}:{TAG}", cache_only=True)
        assert fields == ["username", "password"]
    else:
        with pytest.raises(RegistryError):
            registry_copy.copy(str(archive), f"{REPO}:{TAG}", cache_only=True)
        assert not fields
    assert capsys.readouterr() == ("", "")
    assert not list(Path(os.environ["TMPDIR"]).iterdir())
