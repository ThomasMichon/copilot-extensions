"""Cold replacement rebuilds observations without adopting historical receipts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import json
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Any, TypedDict, cast

import pytest

from agent_pull_requests.observation_binding import NativeObservationBinding
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_observer import ReplayObserver
from agent_pull_requests.watch_replay_store import ReplayStore, ReplayStoreInvalid
from agent_pull_requests_service.__main__ import main
from agent_pull_requests_service.readiness import (
    PASSIVE_STATUS_NAME, SCHEMA, ReplacementAssessment, assess_replacement,
)

if TYPE_CHECKING:
    from services.pr.tests.test_local_foreground import NATIVE, command, eventually, foreground, save
    from services.pr.tests.test_local_repository import configuration
else:
    from test_local_foreground import NATIVE, command, eventually, foreground, save
    from test_local_repository import configuration

_IDENTITIES = (
    RepositoryIdentity("test", "github", "https://github.com", "reader", "owner/repo"),
    RepositoryIdentity("test", "gitea", "https://forge.example", "reader", "owner/repo"),
)
_HEADS = {"github": "a", "gitea": "b"}
_REPOSITORY_KEYS = tuple(identity.key for identity in _IDENTITIES)
_RECOVERY_ARCHIVE = "snapshot-query-recoveries.json"


class _LegacyProbeContext(TypedDict):
    status_path: Path
    now: int


def _status(path: Path, version: int, instant: int, **fields: Any) -> None:
    save(path, {
        "schema": SCHEMA, "version": version, "observed_at": instant,
        "expires_at": instant + 3, **fields,
    })


def _coverage(instant: int) -> list[dict[str, Any]]:
    return [{
        "provider": identity.provider, "repo": identity.repo, "repository_key": identity.key,
        "complete": True, "outcome": "complete", "watermark": instant, "last_success": instant,
    } for identity in _IDENTITIES]


def _passive(path: Path, instant: int, **overrides: Any) -> None:
    fields = {
        "generation": "a" * 32, "live": True, "serve_ready": True, "adoption_ready": True,
        "draining": False, "coverage_observed_at": instant, "coverage": _coverage(instant),
        **overrides,
    }
    _status(path, 2, instant, **fields)


def test_assess_replacement_tolerates_bounded_warmup_and_distinguishes_terminal_failure(tmp_path: Path) -> None:
    legacy, passive = tmp_path / "service-status.json", tmp_path / PASSIVE_STATUS_NAME
    instant = 100

    def assess(*, running: bool = True, elapsed: float = 5) -> ReplacementAssessment:
        return assess_replacement(
            running=running, elapsed_seconds=elapsed, warmup_timeout_seconds=60,
            status_path=legacy, passive_status_path=passive,
            expected_repository_keys=iter(_REPOSITORY_KEYS), now=instant,
        )

    assert assess() == {
        "state": "warming_up", "reason": "awaiting_status", "running": True,
        "ready": False, "coverage_verified": False, "elapsed_seconds": 5, "warmup_timeout_seconds": 60,
    }
    _status(legacy, 1, instant, ready=False)
    _passive(passive, instant, live=False, serve_ready=False, adoption_ready=False)
    assert assess()["reason"] == "awaiting_live"

    both = _coverage(instant)
    incomplete = {**both[1], "complete": False, "outcome": "partial", "watermark": None}
    _passive(passive, instant, adoption_ready=False, coverage=[both[0], incomplete])
    assert assess()["reason"] == "awaiting_fresh_coverage"
    _status(legacy, 1, instant, ready=True)
    for coverage in ([both[0], incomplete], [both[0], both[0]]):
        _passive(passive, instant, coverage=coverage)
        result = assess()
        assert result["state"] == "warming_up" and result["reason"] == "awaiting_fresh_coverage"
        assert result["ready"] and not result["coverage_verified"]
    timed_out = assess(elapsed=60)
    assert timed_out["state"] == "terminal_failure" and timed_out["reason"] == "warmup_timeout_exceeded"
    assert timed_out["running"] and timed_out["ready"] and not timed_out["coverage_verified"]

    _passive(passive, instant, coverage=both)
    _status(legacy, 1, instant, ready=False)
    assert assess()["reason"] == "awaiting_readiness"
    _status(legacy, 1, instant, ready=True)
    adopted = assess()
    assert adopted["state"] == "ready_for_adoption" and adopted["reason"] == "fresh_observation_coverage_verified"
    assert adopted["running"] and adopted["ready"] and adopted["coverage_verified"]
    stopped = assess(running=False)
    assert stopped["state"] == "terminal_failure" and stopped["reason"] == "process_not_running"
    assert not stopped["running"] and not stopped["ready"] and not stopped["coverage_verified"]

    passive_only = assess_replacement(
        running=True, elapsed_seconds=5, warmup_timeout_seconds=60, passive_status_path=passive, now=instant,
    )
    assert passive_only["state"] == "ready_for_adoption" and passive_only["coverage_verified"]
    legacy_only = assess_replacement(
        running=True, elapsed_seconds=5, warmup_timeout_seconds=60, status_path=legacy, now=instant,
    )
    assert legacy_only["reason"] == "legacy_readiness_verified" and not legacy_only["coverage_verified"]

    _passive(passive, instant, draining=True, serve_ready=False)
    draining = assess()
    assert draining["state"] == "terminal_failure" and draining["reason"] == "service_draining"
    _passive(passive, instant, coverage=both)
    for flag in ("closed", "draining"):
        _status(legacy, 1, instant, ready=True, **{flag: True})
        draining = assess()
        assert draining["state"] == "terminal_failure" and draining["reason"] == "service_draining"
        assert not draining["ready"] and not draining["coverage_verified"]

    common: _LegacyProbeContext = {"status_path": legacy, "now": instant}
    with pytest.raises(ValueError, match="running"):
        assess_replacement(running=cast(bool, 1), elapsed_seconds=0, warmup_timeout_seconds=60, **common)
    for value in (True, -1, float("nan"), float("inf"), "5"):
        with pytest.raises(ValueError, match="elapsed_seconds"):
            assess_replacement(running=False, elapsed_seconds=cast(float, value), warmup_timeout_seconds=60, **common)
    for value in (False, 0, -1, float("-inf"), float("nan"), "60"):
        with pytest.raises(ValueError, match="warmup_timeout_seconds"):
            assess_replacement(running=False, elapsed_seconds=0, warmup_timeout_seconds=cast(float, value), **common)
    with pytest.raises(ValueError, match="status path"):
        assess_replacement(running=False, elapsed_seconds=0, warmup_timeout_seconds=60)
    with pytest.raises(ValueError, match="passive status path"):
        assess_replacement(
            running=False, elapsed_seconds=0, warmup_timeout_seconds=60,
            status_path=legacy, expected_repository_keys=_REPOSITORY_KEYS,
        )
    for keys in ((), ("",), (cast(str, 3),), cast(Iterable[str], 3)):
        with pytest.raises(ValueError, match="repository keys"):
            assess_replacement(
                running=False, elapsed_seconds=0, warmup_timeout_seconds=60,
                passive_status_path=passive, expected_repository_keys=keys,
            )


def test_passive_status_cli_adoption_ready_probe_requires_fresh_coverage(tmp_path: Path) -> None:
    path = tmp_path / PASSIVE_STATUS_NAME
    args = ["passive-status", "--status", str(path), "--probe"]
    for overrides in (
        {"coverage": None, "serve_ready": False},
        {"coverage": [], "serve_ready": False},
        {"draining": True, "serve_ready": False},
        {"adoption_ready": False},
    ):
        _passive(path, int(time.time()), **overrides)
        assert main([*args, "adoption-ready"]) == 1
        assert main([*args, "live"]) == 0
    for field, invalid in (
        ("complete", False), ("outcome", "partial"), ("watermark", True), ("watermark", -1),
        ("last_success", None), ("provider", ""), ("repo", 0), ("repository_key", None),
    ):
        instant = int(time.time())
        both = _coverage(instant)
        _passive(path, instant, coverage=[both[0], {**both[1], field: invalid}])
        assert main([*args, "adoption-ready"]) == 1
        assert main([*args, "serve-ready"]) == 0
    _passive(path, int(time.time()))
    assert main([*args, "adoption-ready"]) == 0


def _seed_predecessor(root: Path, kind: str) -> tuple[dict[Path, bytes], list[str]]:
    if kind == "unavailable":
        return {}, []
    root.mkdir(mode=0o700)
    store = ReplayStore(root, "test", repository_cache=True)
    if kind == "corrupt":
        store.path.write_bytes(b'{"truncated":')
        return {store.path: store.path.read_bytes()}, []

    store.provision()
    identity = _IDENTITIES[0]
    RepositoryProjection(store, (identity,)).apply_facts(
        {identity.key: {"outcome": "complete", "numbers": [], "pages": 1, "error": ""}},
        {}, expires_at=int(time.time()) + 30,
    )
    document = json.loads(store.path.read_bytes())
    receipts: list[str] = [row["event_id"] for row in document["repository_cache"]["events"]]
    assert receipts
    archive = root / _RECOVERY_ARCHIVE
    if kind in ("rollback_from_future_schema_with_recovery_receipts",
                "incompatible_newer_schema_rollback_with_legacy_receipts"):
        document["repository_cache_version"] = 999
        save(store.path, document)
        recovery_id = "f" * 32
        observed_at = int(time.time())
        save(archive, {
            "schema": "agent-pull-requests.snapshot-query-recovery-archive", "namespace": "test",
            "recoveries": [{
                "recovery_id": recovery_id, "key": identity.key, "pending": "e" * 32,
                "observed_at": observed_at, "primary_until": 0, "secondary_until": 0,
                "recorded_at": observed_at, "disposition": "outcome-unknown",
            }],
        })
        receipts.append(recovery_id)
    return {path: path.read_bytes() for path in (store.path, archive) if path.exists()}, receipts


def _assert_rebuilt_state(root: Path, predecessor: dict[Path, bytes], receipt_ids: list[str]) -> None:
    assert {path: path.read_bytes() for path in predecessor} == predecessor
    assert not (root / _RECOVERY_ARCHIVE).exists()
    document = (root / "watch-replay.json").read_text(encoding="utf-8")
    assert all(receipt not in document for receipt in receipt_ids)


def _assert_read_only_calls(*logs: Path) -> None:
    rows = [json.loads(line) for log in logs for line in log.read_text(encoding="utf-8").splitlines()]
    assert all(row["forge_writes"] == row["task_emissions"] == 0 for row in rows)
    assert {(row["provider"], row["kind"]) for row in rows} >= {
        (identity.provider, kind) for identity in _IDENTITIES for kind in ("inventory", "snapshot")
    }


@pytest.mark.parametrize("predecessor_kind", [
    "unavailable", "corrupt", "upgrade_from_v1_with_legacy_receipts",
    "rollback_from_future_schema_with_recovery_receipts",
])
def test_replay_store_and_observer_cold_rebuild_across_incompatible_predecessor_caches(
    tmp_path: Path, predecessor_kind: str,
) -> None:
    old_root, new_root = tmp_path / "predecessor", tmp_path / "replacement"
    predecessor, receipt_ids = _seed_predecessor(old_root, predecessor_kind)
    expires_at = int(time.time()) + 30
    if predecessor:
        incompatible = ReplayStore(old_root, "test", repository_cache=True, repository_continuing=True)
        with pytest.raises(ReplayStoreInvalid):
            incompatible.observation_targets(expires_at=expires_at)
        assert {path: path.read_bytes() for path in predecessor} == predecessor

    store = ReplayStore(new_root, "test", repository_cache=True, repository_continuing=True)
    store.provision()
    assert not store.observation_targets(expires_at=expires_at)
    _assert_rebuilt_state(new_root, predecessor, receipt_ids)

    script = tmp_path / "native.py"
    script.write_text(NATIVE, encoding="utf-8")
    bindings, logs = [], []
    for identity in _IDENTITIES:
        state, log = tmp_path / (identity.provider + ".json"), tmp_path / (identity.provider + ".jsonl")
        save(state, {"head": _HEADS[identity.provider], "members": [7]})
        bindings.append(NativeObservationBinding(
            identity.key, identity.repo, sys.executable,
            (sys.executable, "-I", str(script), json.dumps(identity.document()), str(state), str(log)),
            (sys.executable,), identity, str(tmp_path / "source.yaml"),
        ))
        logs.append(log)
    observer = ReplayObserver(store, bindings=tuple(bindings))
    result = observer.cycle(expires_at=expires_at)
    assert result["status"] == "observed" and result["unavailable"] == result["unbound"] == 0
    assert isinstance(observer.repositories, RepositoryProjection)
    for identity in _IDENTITIES:
        page = observer.repositories.query(identity.key, expires_at=expires_at)
        assert page["inventory"]["outcome"] == "complete"
        assert [(pull["number"], pull["facts"]["head_sha"]) for pull in page["pulls"]] == [
            (7, _HEADS[identity.provider]),
        ]
    _assert_read_only_calls(*logs)
    _assert_rebuilt_state(new_root, predecessor, receipt_ids)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credential transport")
@pytest.mark.parametrize("predecessor_kind", [
    "unavailable", "corrupt", "incompatible_older_schema",
    "incompatible_newer_schema_rollback_with_legacy_receipts",
])
def test_packaged_service_cold_replacement_with_unavailable_or_incompatible_predecessor_cache(
    tmp_path: Path, predecessor_kind: str,
) -> None:
    path, config, github, log = configuration(tmp_path)
    cache = config["repository_cache"]
    root = Path(config["root"])
    old_root = root.with_name(root.name + "-old")
    legacy, passive = root / "service-status.json", root / PASSIVE_STATUS_NAME
    predecessor, receipt_ids = _seed_predecessor(old_root, predecessor_kind)
    script, gitea, hold = Path(cache["repositories"][0]["prefix"][1]), tmp_path / "gitea.json", tmp_path / "hold"
    script.write_text(NATIVE, encoding="utf-8")
    cache["repositories"][1]["prefix"][3] = str(gitea)
    cache["bindings"][1]["principal"] = "reader-a"
    config.update(passive_status=True, operation_seconds=30)
    save(github, {"head": _HEADS["github"], "hold": str(hold)})
    save(gitea, {"head": _HEADS["gitea"]})
    save(path, config)

    async def probe(flag: str) -> int | None:
        return (await command("passive-status", "--status", str(passive), "--probe", flag))[0]

    async def first_sweep_held() -> bool:
        return hold.exists()

    async def scenario() -> None:
        if predecessor:
            old_config = tmp_path / "old.json"
            save(old_config, {
                **config, "root": str(old_root),
                "repository_cache": {**cache, "socket": str(old_root / "local.sock")},
            })
            for operation in ("provision", "serve"):
                code, output, error = await command(operation, "--config", str(old_config))
                assert code == 1, (output, error)
            assert {file: file.read_bytes() for file in predecessor} == predecessor
        assert not root.exists()
        assert (await command("provision", "--config", str(path)))[0] == 0
        assert not log.exists()
        _assert_rebuilt_state(root, predecessor, receipt_ids)
        async with foreground(path, require_ready=False) as process:
            try:
                await eventually(first_sweep_held, bool)
                await eventually(lambda: probe("live"), lambda code: code == 0)
                assert (await command("ready", "--status", str(legacy)))[0] == 1
                assert await probe("adoption-ready") == 1
                warming = assess_replacement(
                    running=process.returncode is None, elapsed_seconds=5, warmup_timeout_seconds=60,
                    status_path=legacy, passive_status_path=passive, expected_repository_keys=_REPOSITORY_KEYS,
                )
                assert warming["state"] == "warming_up" and not warming["coverage_verified"]
            finally:
                save(github, {"head": _HEADS["github"]})
                hold.unlink(missing_ok=True)

            await eventually(lambda: probe("adoption-ready"), lambda code: code == 0)
            assert (await command("ready", "--status", str(legacy)))[0] == 0
            adopted = assess_replacement(
                running=process.returncode is None, elapsed_seconds=10, warmup_timeout_seconds=60,
                status_path=legacy, passive_status_path=passive, expected_repository_keys=_REPOSITORY_KEYS,
            )
            assert adopted["state"] == "ready_for_adoption" and adopted["coverage_verified"]
            for identity in _IDENTITIES:
                common = ("--socket", cache["socket"], "--namespace", "test", "--target", f"repo-{identity.provider}")
                code, output, error = await command("query", *common)
                assert code == 0, (output, error)
                page = json.loads(output)
                assert page["identity"] == identity.document() and page["inventory"]["outcome"] == "complete"
                assert page["pulls"][0]["facts"]["head_sha"] == _HEADS[identity.provider]
                code, output, error = await command("display-query", *common, "--number", "7")
                assert code == 0, (output, error)
                display = json.loads(output)
                assert display["complete"] and display["freshness"] == "fresh"
                assert display["facts"][0]["facts"]["head_sha"] == _HEADS[identity.provider]
        _assert_rebuilt_state(root, predecessor, receipt_ids)
        _assert_read_only_calls(log)

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credential transport")
def test_packaged_service_replacement_distinguishes_exit_and_warmup_timeout(tmp_path: Path) -> None:
    path, config, state, log = configuration(tmp_path)
    Path(config["repository_cache"]["repositories"][0]["prefix"][1]).write_text(NATIVE, encoding="utf-8")
    save(state, {"unavailable": True})
    save(path, {**config, "passive_status": True})
    root = Path(config["root"])
    legacy, passive = root / "service-status.json", root / PASSIVE_STATUS_NAME

    async def scenario() -> None:
        assert (await command("provision", "--config", str(path)))[0] == 0
        timeout = 1.0
        started = time.monotonic()

        async def observing_outage_past_timeout() -> bool:
            return (
                time.monotonic() - started >= timeout
                and log.is_file() and '"kind": "inventory"' in log.read_text(encoding="utf-8")
            )

        async with foreground(path, require_ready=False) as process:
            await eventually(observing_outage_past_timeout, bool)
            assert (await command("ready", "--status", str(legacy)))[0] == 1
            result = assess_replacement(
                running=process.returncode is None,
                elapsed_seconds=time.monotonic() - started, warmup_timeout_seconds=timeout,
                status_path=legacy, passive_status_path=passive, expected_repository_keys=_REPOSITORY_KEYS,
            )
            assert result["state"] == "terminal_failure" and result["reason"] == "warmup_timeout_exceeded"
            assert result["running"] and not result["ready"] and not result["coverage_verified"]
        assert process.returncode == 0
        result = assess_replacement(
            running=process.returncode is None,
            elapsed_seconds=time.monotonic() - started, warmup_timeout_seconds=timeout,
            status_path=legacy, passive_status_path=passive, expected_repository_keys=_REPOSITORY_KEYS,
        )
        assert result["state"] == "terminal_failure" and result["reason"] == "process_not_running"

    asyncio.run(scenario())
