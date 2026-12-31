"""Actual Unix client/OS admission without Core, Gateway or provider credentials."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
import uuid
from typing import Any

import pytest

from agent_pull_requests.watch_service import WatchService
from agent_pull_requests_service.__main__ import main
from agent_pull_requests_service.local_client import LocalClient, _Connection
from agent_pull_requests_service.local_config import LocalHostConfig, load_service_config

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux OS peer credential ingress")

NATIVE = '''import json,os,sys
from pathlib import Path
identity=json.loads(sys.argv[1]);state=Path(sys.argv[2]);log=Path(sys.argv[3]);args=sys.argv[4:]
kind="contract" if "--contract" in args else args[1] if len(args)>1 else "unknown"
allowed=args[:2] in (["pr-watch","inventory"],["pr-watch","snapshot"])
record={"kind":kind,"forge_writes":int(not allowed),"task_emissions":int("dispatch" in args)}
fd=os.open(log,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
os.write(fd,(json.dumps(record)+"\\n").encode());os.close(fd)
if not allowed: raise SystemExit(2)
if kind=="contract":
 print(json.dumps({"protocol":"agent-worktrees.pr-inventory/v1","providers":["github","gitea"],"credential":"observe/per-request","effects":"none","snapshot_request_budget":64,"snapshot_capture_bytes":1048584}))
else:
 data=json.loads(state.read_text())
 if kind=="inventory":
  print(json.dumps({"schema":"agent-worktrees.pr-inventory","version":1,"provider":identity["provider"],"api_base":identity["endpoint"],"repo":identity["repo"],"outcome":data.get("outcome","complete"),"numbers":data.get("members",[7]),"pages":2,"error":"","max_pages":4,"max_pulls":200}))
 else:
  print(json.dumps({"schema":"agent-worktrees.pr-snapshot","version":1,"provider":identity["provider"],"api_base":identity["endpoint"],"repo":identity["repo"],"pr":int(args[3]),"pr_state":data.get("state","open"),"merged":data.get("merged",False),"head_sha":data["head"],"base_ref":"dev","mergeable":None,"checks_state":"","title":"Synthetic","draft":False,"reviews":[]}))
'''


def configuration(tmp_path: Path) -> tuple[Path, dict[str, Any], Path, Path]:
    root = tmp_path.parent / ("m1-" + uuid.uuid4().hex[:6])
    script, state, log = tmp_path / "native.py", tmp_path / "provider.json", tmp_path / "calls.jsonl"
    script.write_text(NATIVE)
    state.write_text(json.dumps({"head": "a"}))
    identities = [{
        "namespace": "test", "provider": provider, "endpoint": endpoint,
        "account": "reader", "repo": "owner/repo",
    } for provider, endpoint in (("github", "https://github.com"), ("gitea", "https://forge.example"))]
    uid = int(getattr(os, "getuid", lambda: -1)())
    value: dict[str, Any] = {
        "schema": "agent-pull-requests.service", "version": 2, "profile": "repository-local/v1",
        "root": str(root), "namespace": "test", "interval": 1,
        "operation_seconds": 10, "drain_timeout": 10,
        "repository_cache": {
            "protocol": "agent-pull-requests.repository-cache/v1", "socket": str(root / "local.sock"),
            "peers": [{"uid": uid, "principal": "reader-a"},
                      {"uid": uid + 1, "principal": "reader-b"}],
            "repositories": [{
                "target": "repo-" + identity["provider"], "identity": identity,
                "prefix": [sys.executable, str(script), json.dumps(identity), str(state), str(log)],
                "credential_command": [sys.executable], "source_config": str(tmp_path / "native.yaml"),
            } for identity in identities],
            "bindings": [
                {"principal": "reader-a", "target": "repo-github", "consumer": "consumer-a"},
                {"principal": "reader-b", "target": "repo-gitea", "consumer": "consumer-b"},
            ],
        },
    }
    path = tmp_path / "host.json"
    path.write_text(json.dumps(value))
    return path, value, state, log


def test_local_config_is_passive_strict_fresh_and_has_no_gateway_credentials(tmp_path: Path) -> None:
    path, value, _state, log = configuration(tmp_path)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    assert not config.root.exists() and not log.exists()
    assert main(["provision", "--config", str(path)]) == 0
    before = config.store().path.read_bytes()
    assert main(["provision", "--config", str(path)]) == 1
    assert config.store().path.read_bytes() == before and not log.exists()
    value["proof_key_file"] = "forbidden"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        load_service_config(path)


def test_passive_status_selection_refuses_prior_core_before_provision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import watch_service
    import inspect

    path, value, _state, log = configuration(tmp_path)
    original = inspect.signature

    def prior_signature(factory: Any) -> inspect.Signature:
        signature = original(factory)
        if factory is watch_service.WatchService:
            return signature.replace(parameters=[
                parameter for parameter in signature.parameters.values()
                if parameter.name != "passive_status"
            ])
        return signature

    monkeypatch.setattr(inspect, "signature", prior_signature)
    assert isinstance(load_service_config(path), LocalHostConfig)
    value["passive_status"] = True
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="core/SDK unsupported"):
        load_service_config(path)
    assert not Path(value["root"]).exists() and not log.exists()


def test_optional_batch_owner_fresh_adoption_and_scalar_rollback_retain_state(tmp_path: Path) -> None:
    path, value, _state, log = configuration(tmp_path)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    config.provision()
    before = json.loads(config.store().path.read_bytes())
    value["github_snapshot_batches"] = True
    path.write_text(json.dumps(value))
    selected = load_service_config(path)
    assert isinstance(selected, LocalHostConfig) and selected.github_snapshot_batches
    assert not log.exists()
    assert main(["adopt-snapshot-batches", "--config", str(path)]) == 0
    after = json.loads(selected.store().path.read_bytes())
    assert after.pop("github_snapshot_batches_version") == 1
    assert after.pop("github_snapshot_batches") == {"scopes": []}
    assert after == before
    # Keeping the metadata owner while omitting per-repository batch selection
    # supports scalar rollback without clearing account-level holds.
    assert all(binding.snapshot_batch is None for binding in selected.observations)
    assert not log.exists()


@pytest.mark.parametrize("field,protocol", [
    ("snapshot_batch", "agent-worktrees.pr-snapshot-batch/v1"),
    ("inventory_query", "agent-worktrees.pr-inventory-query/v1"),
])
def test_query_binding_requires_selected_persistence_and_executing_core_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, protocol: str,
) -> None:
    import inspect
    path, value, _state, log = configuration(tmp_path)
    entry = value["repository_cache"]["repositories"][0]
    entry["identity"]["endpoint"] = "https://api.github.com"
    entry[field] = protocol
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="durable owner"):
        load_service_config(path)
    value["github_snapshot_batches"] = True
    path.write_text(json.dumps(value))
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig) and getattr(config.observations[0], field) == protocol
    original = inspect.signature
    def old_signature(factory: Any) -> inspect.Signature:
        signature = original(factory)
        return signature.replace(parameters=[
            parameter for parameter in signature.parameters.values()
            if parameter.name != "github_snapshot_batches"
        ])
    monkeypatch.setattr(inspect, "signature", old_signature)
    with pytest.raises(ValueError, match="core/SDK unsupported"):
        load_service_config(path)
    assert not log.exists()


def test_omitted_batch_selection_accepts_the_prior_core_binding_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_pull_requests_service import repository_config
    from agent_pull_requests.watch_observer import NativeObservationBinding
    path, _value, _state, log = configuration(tmp_path)
    def legacy_binding(*args: Any, **kwargs: Any) -> Any:
        assert not {"snapshot_batch", "inventory_query"}.intersection(kwargs)
        current = NativeObservationBinding(*args, **kwargs)
        return SimpleNamespace(**{
            name: value for name, value in vars(current).items()
            if name not in ("snapshot_batch", "inventory_query")
        })
    monkeypatch.setattr(repository_config, "NativeObservationBinding", legacy_binding)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig) and not config.github_snapshot_batches
    assert all(not hasattr(binding, name) for binding in config.observations
               for name in ("snapshot_batch", "inventory_query"))
    assert not log.exists() and not config.root.exists()


def test_local_config_stale_pending_cooldown_validation_and_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect
    path, value, _state, log = configuration(tmp_path)
    for bad in (True, 59, 86_401, "300"):
        path.write_text(json.dumps(value | {
            "github_snapshot_batches": True, "stale_pending_cooldown_seconds": bad,
        }))
        with pytest.raises(ValueError, match="stale_pending_cooldown_seconds"):
            load_service_config(path)
    path.write_text(json.dumps(value | {"stale_pending_cooldown_seconds": 300}))
    with pytest.raises(ValueError, match="stale_pending_cooldown_seconds"):
        load_service_config(path)
    path.write_text(json.dumps(value | {
        "github_snapshot_batches": True, "stale_pending_cooldown_seconds": 300,
    }))
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig) and config.stale_pending_cooldown_seconds == 300
    assert config.store().stale_pending_cooldown_seconds == 300
    original = inspect.signature
    def old_signature(factory: Any) -> inspect.Signature:
        signature = original(factory)
        return signature.replace(parameters=[
            parameter for parameter in signature.parameters.values()
            if parameter.name != "stale_pending_cooldown_seconds"
        ])
    monkeypatch.setattr(inspect, "signature", old_signature)
    with pytest.raises(ValueError, match="core/SDK unsupported"):
        load_service_config(path)
    assert not log.exists()


def test_local_config_burst_limit_and_pacing_validation(tmp_path: Path) -> None:
    path, value, _state, log = configuration(tmp_path)
    for bad_burst in (True, 0, 33, "8", 1.5):
        path.write_text(json.dumps(value | {"native_read_burst_limit": bad_burst}))
        with pytest.raises(ValueError, match="native_read_burst_limit"):
            load_service_config(path)
    for bad_pacing in (True, -0.1, 10.5, "0.5"):
        path.write_text(json.dumps(value | {"native_read_pacing_seconds": bad_pacing}))
        with pytest.raises(ValueError, match="native_read_pacing_seconds"):
            load_service_config(path)
    path.write_text(json.dumps(value | {
        "native_read_burst_limit": 10,
        "native_read_pacing_seconds": 0.35,
    }))
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    assert config.native_read_burst_limit == 10
    assert config.native_read_pacing_seconds == 0.35
    assert not log.exists()


def test_recovery_requires_executing_core_support_before_owner_or_state_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import snapshot_batch_recovery
    from agent_pull_requests_service import snapshot_batch_transition

    path, value, _state, log = configuration(tmp_path)
    path.write_text(json.dumps(value | {"github_snapshot_batches": True}))
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    assert snapshot_batch_transition.recovery_contract() == "agent-pull-requests.snapshot-query-recovery/v1"
    monkeypatch.delattr(snapshot_batch_recovery, "RECOVERY_PROTOCOL")
    selection = snapshot_batch_recovery.RecoverySelection("a" * 64, "b" * 32, "c" * 32, "retain-unknown")

    def unwanted_access() -> None:
        pytest.fail("unselected recovery runtime checked owner")

    with pytest.raises(ValueError, match="executing .* unsupported"):
        snapshot_batch_transition.recover(config, selection, owner_checkpoint=unwanted_access, expires_at=2000)
    assert not config.root.exists() and not log.exists()


def test_transition_adapter_archives_and_reads_multiple_recovery_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import snapshot_batch_recovery as core_recovery
    from agent_pull_requests.snapshot_batch_state import BatchAdmission, scope
    from agent_pull_requests_service import snapshot_batch_transition as transition

    path, value, _state, _log = configuration(tmp_path)
    path.write_text(json.dumps(value | {"github_snapshot_batches": True}))
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    config.provision()
    assert transition.archive_generations_contract() == core_recovery.ARCHIVE_GENERATIONS_PROTOCOL

    monkeypatch.setattr(core_recovery, "MAX_RECOVERIES", 1)
    identity = config.observations[0].repository_identity
    assert identity is not None and identity.provider == "github"
    key = scope(identity)
    store = config.store()
    expires_at = int(time.time()) + 120

    def next_selection(rid_char: str) -> core_recovery.RecoverySelection:
        pending = BatchAdmission(store).begin(key, expires_at=expires_at)
        assert pending is not None
        return core_recovery.RecoverySelection(key, pending, rid_char * 32, "retain-unknown")

    s1 = next_selection("1")
    r1 = transition.recover(config, s1, owner_checkpoint=lambda: None, expires_at=expires_at)
    s2 = next_selection("2")
    r2 = transition.recover(
        config, s2, owner_checkpoint=lambda: None, expires_at=expires_at, archive_full_history=True,
    )
    s3 = next_selection("3")
    r3 = transition.recover(
        config, s3, owner_checkpoint=lambda: None, expires_at=expires_at, archive_full_history=True,
    )

    assert (config.root / core_recovery.RECOVERY_ARCHIVE_FILE).is_file()
    assert core_recovery.archive_path_for_generation(config.root, 2).is_file()
    assert transition.read_recovery(config, s1, expires_at=expires_at) == r1
    assert transition.read_recovery(config, s2, expires_at=expires_at) == r2
    assert transition.read_recovery(config, s3, expires_at=expires_at) == r3


def test_local_config_parses_without_multigen_core_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import snapshot_batch_recovery as core_recovery

    monkeypatch.delattr(core_recovery, "is_recovery_archive_filename", raising=False)
    path, value, _state, _log = configuration(tmp_path)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig) and not config.github_snapshot_batches
    value["repository_cache"]["socket"] = str(Path(value["root"]) / "snapshot-query-recoveries.2.json")
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="collides"):
        load_service_config(path)


def test_local_adoption_rechecks_private_serving_user_root_without_repair(tmp_path: Path) -> None:
    path, _value, _state, log = configuration(tmp_path)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    config.provision()
    store_path = config.store().path
    before = store_path.read_bytes()
    config.root.chmod(0o755)
    try:
        with pytest.raises(ValueError, match="private"):
            load_service_config(path)
        assert main(["serve", "--config", str(path)]) == 1
        assert store_path.read_bytes() == before and not log.exists()
        assert config.root.stat().st_mode & 0o077 == 0o055
    finally:
        config.root.chmod(0o700)


@pytest.mark.parametrize("name", [
    "service-status.json", "watch-replay.json", "watch-replay.lock", "watch-subscriptions.json",
    "agent-pull-requests-watch.lock", "snapshot-query-recoveries.json",
    "snapshot-query-recoveries.2.json", "snapshot-query-recoveries.02.json",
])
def test_local_socket_cannot_collide_with_existing_readiness_or_store_owner(
    tmp_path: Path, name: str,
) -> None:
    path, value, _state, log = configuration(tmp_path)
    root = Path(value["root"])
    value["repository_cache"]["socket"] = str(root / name)
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="collides"):
        load_service_config(path)
    assert main(["provision", "--config", str(path)]) == 1
    assert not root.exists() and not log.exists()


def test_real_local_client_continues_after_ack_with_scope_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path, _value, state, log = configuration(tmp_path)
    config = load_service_config(path)
    assert isinstance(config, LocalHostConfig)
    config.provision()
    from agent_pull_requests import watch_service
    monkeypatch.setattr(watch_service, "ServiceConnector",
                        lambda **_kwargs: pytest.fail("local profile constructed Gateway connector"))

    async def scenario() -> None:
        service = WatchService(
            config.store(), fleet=None, gateway=None, slot=None,
            bindings=config.bindings, observations=config.observations,
            gateway_origin=None, access_token_callback=None, proof_key=None,
            authority=lambda: int(time.time()) + 10, checkpoint=lambda: None,
            interval=.1, local_socket=config.repositories.socket_path,
            local_peers=config.repositories.peers, operation_seconds=10,
        )
        await service.start()
        try:
            await asyncio.wait_for(service.connector.connected.wait(), 5)
            client = LocalClient(config.repositories.socket_path, "test", "repo-github")
            async def request(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
                for _ in range(50):
                    try:
                        return await asyncio.to_thread(client.request, operation, payload)
                    except ValueError:
                        await asyncio.sleep(.02)
                raise AssertionError("bounded local request did not settle")
            for _ in range(100):
                result = await request("query", {})
                if result["pulls"] and result["pulls"][0]["facts"] is not None:
                    break
                await asyncio.sleep(.02)
            assert result["pulls"][0]["facts"]["head_sha"] == "a"
            for _ in range(50):
                capsys.readouterr()
                code = await asyncio.to_thread(main, [
                    "query", "--socket", str(config.repositories.socket_path),
                    "--namespace", "test", "--target", "repo-github",
                ])
                output = capsys.readouterr()
                if code == 0:
                    break
                await asyncio.sleep(.02)
            assert code == 0 and json.loads(output.out)["pulls"][0]["facts"]["head_sha"] == "a"
            with config.store()._lock():
                waiting = asyncio.create_task(asyncio.to_thread(client.request, "query", {}))
                await asyncio.sleep(.1)
                assert not waiting.done()
            assert (await asyncio.wait_for(waiting, 5))["pulls"][0]["facts"]["head_sha"] == "a"
            first = (await request("subscribe", {"request_id": "first", "ttl": 3600}))["subscription"]
            second = (await request("subscribe", {"request_id": "second", "ttl": 3600}))["subscription"]
            assert first["registration_id"] != second["registration_id"]
            state.write_text(json.dumps({"head": "b"}))
            for _ in range(100):
                pending = await request("events", {"registration_id": first["registration_id"]})
                if pending["events"]:
                    break
                await asyncio.sleep(.02)
            assert pending["events"][-1]["kind"] == "change"
            event = pending["events"][-1]
            await request("acknowledge", {
                "registration_id": first["registration_id"], "event_id": event["event_id"],
            })
            assert not (await request("events", {"registration_id": first["registration_id"]}))["events"]
            other = await request("events", {"registration_id": second["registration_id"]})
            assert other["events"][-1]["event_id"] == event["event_id"]
            def spoof() -> int:
                connection = _Connection(config.repositories.socket_path)
                try:
                    connection.request("GET", "/v1/repositories/repo-gitea/capabilities",
                                       headers={"x-principal": "reader-b"})
                    return connection.getresponse().status
                finally:
                    connection.close()
            assert await asyncio.to_thread(spoof) == 403
            records = [json.loads(line) for line in log.read_text().splitlines()]
            assert sum(record["forge_writes"] for record in records) == 0
            assert sum(record["task_emissions"] for record in records) == 0
        finally:
            await service.close(timeout=10)
        assert not service.status()["writer_held"] and not config.repositories.socket_path.exists()
        restarted = WatchService(
            config.store(), fleet=None, gateway=None, slot=None,
            bindings=config.bindings, observations=config.observations,
            gateway_origin=None, access_token_callback=None, proof_key=None,
            authority=lambda: int(time.time()) + 10, checkpoint=lambda: None,
            interval=.1, local_socket=config.repositories.socket_path,
            local_peers=config.repositories.peers, operation_seconds=10,
        )
        await restarted.start()
        try:
            await asyncio.wait_for(restarted.connector.connected.wait(), 5)
            client = LocalClient(config.repositories.socket_path, "test", "repo-github")
            recovered = await request("events", {"registration_id": second["registration_id"]})
            assert recovered["events"][-1]["event_id"] == event["event_id"]
            assert not (await request("events", {"registration_id": first["registration_id"]}))["events"]
            await request("cancel", {"registration_id": second["registration_id"]})
            assert (await request("inspect", {
                "registration_id": second["registration_id"],
            }))["status"] == "cancelled"
        finally:
            await restarted.close(timeout=10)
    asyncio.run(scenario())
