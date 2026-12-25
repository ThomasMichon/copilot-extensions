"""Lease listing reads the whole namespace with one fetch and one batch read."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees.lease_config import DEFAULT_REF_PREFIX, LeaseSettings
from agent_worktrees.lease_protocol import (
    LeaseRecord, ProtocolError, format_timestamp, ref_for, resource, serialize_record,
)
from agent_worktrees.lease_store import (
    GitLeaseStore,
    LeaseSnapshot,
    ProviderEffectConflict,
    ProviderEffectSnapshot,
    ResourceSnapshot,
    ServiceCustodyConflict,
    ServiceCustodySnapshot,
)
from agent_worktrees.service_custody_protocol import ServiceCustodyRecord, serialize_custody

BASE = datetime(2026, 8, 6, 20, tzinfo=timezone.utc)
OID = "a" * 40


def git(*args: str, input_text: str | None = None) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "lease-test",
        "GIT_AUTHOR_EMAIL": "lease-test@example.invalid",
        "GIT_COMMITTER_NAME": "lease-test",
        "GIT_COMMITTER_EMAIL": "lease-test@example.invalid",
    })
    return subprocess.run(
        ["git", *args], input=input_text, capture_output=True, text=True, env=env, check=True,
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    path = tmp_path / "coordination.git"
    git("init", "--quiet", "--bare", str(path))
    return path


def store(remote: Path) -> GitLeaseStore:
    return GitLeaseStore(LeaseSettings(origin=str(remote), clock_skew_seconds=10), now=lambda: BASE)


def leased(client: GitLeaseStore, kind: str, key: str, renewals: int) -> LeaseSnapshot:
    snapshot = client.acquire(kind, key, "holder", ttl_seconds=60)
    for _ in range(renewals):
        snapshot = client.renew(kind, key, snapshot.oid, ttl_seconds=60)
    return snapshot


def append_raw(remote: Path, ref: str, parent: str, message: str, *, tree: str = "") -> str:
    tree = tree or git("--git-dir", str(remote), "mktree", input_text="")
    oid = git("--git-dir", str(remote), "commit-tree", tree, "-p", parent, input_text=message + "\n")
    git("--git-dir", str(remote), "update-ref", ref, oid, parent)
    return oid


def seed_chain(remote: Path, kind: str, key: str, length: int) -> tuple[str, str, LeaseRecord]:
    """Write a canonical acquire + renew chain straight into the bare remote."""
    item = resource(kind, key)
    tree = git("--git-dir", str(remote), "mktree", input_text="")
    oid = ""
    for index in range(length):
        stamp = BASE + timedelta(seconds=index)
        record = LeaseRecord(
            schema_version=1,
            resource={"identity": item.identity, "kind": item.kind, "key": item.key},
            state="leased",
            event="renew" if index else "acquire",
            lease_id="d" * 32,
            holder="holder",
            issued_at=format_timestamp(BASE),
            renewed_at=format_timestamp(stamp),
            expires_at=format_timestamp(stamp + timedelta(seconds=60)),
            ttl_seconds=60,
            context={},
        )
        parent = ["-p", oid] if oid else []
        oid = git("--git-dir", str(remote), "commit-tree", tree, *parent,
                  input_text=serialize_record(record) + "\n")
    ref = ref_for(DEFAULT_REF_PREFIX, item)
    git("--git-dir", str(remote), "update-ref", ref, oid)
    return ref, oid, record


def identity(snapshot: ResourceSnapshot) -> str:
    return snapshot.record.resource["identity"]


def test_empty_remote_lists_nothing(remote: Path) -> None:
    client = store(remote)
    assert client.list_resources() == []
    assert client.list_resources(kind="codespace") == []
    assert client.list() == []


def test_multi_kind_listing_uses_constant_git_processes(
    remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = store(remote)
    layout = {"codespace": 5, "codespace-clean": 3, "worktree": 4}
    seeded = [
        seed_chain(remote, kind, f"{kind}-{index}", 6 if index == 0 else 3)
        for kind, count in layout.items()
        for index in range(count)
    ]
    assert git("--git-dir", str(remote), "rev-list", "--count", seeded[0][0]) == "6"

    calls: list[list[str]] = []
    original = client._git

    def counting(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return original(args, **kwargs)

    monkeypatch.setattr(client, "_git", counting)
    listed = client.list_resources()

    assert len(seeded) == 12
    assert len(calls) <= 6
    assert sum("fetch" in args for args in calls) == 1
    assert not any("ls-remote" in args for args in calls)
    assert all(isinstance(value, LeaseSnapshot) for value in listed)
    assert [identity(value) for value in listed] == sorted(identity(value) for value in listed)
    expected = sorted(seeded, key=lambda row: row[2].resource["identity"])
    assert [(value.ref, value.oid, value.record) for value in listed] == expected

    only_codespace = client.list(kind="codespace")
    assert [(value.ref, value.oid, value.record) for value in only_codespace] == sorted(
        seeded[:5], key=lambda row: row[2].resource["identity"])
    assert all(value.record.resource["kind"] == "codespace" for value in only_codespace)


def test_noncanonical_ref_in_namespace_is_rejected(remote: Path) -> None:
    client = store(remote)
    snapshot = leased(client, "codespace", "valid", 0)
    git("--git-dir", str(remote), "update-ref", f"{DEFAULT_REF_PREFIX}/bogus", snapshot.oid)
    with pytest.raises(ProtocolError, match="canonical"):
        client.list_resources()


def test_non_ascii_commit_message_is_a_protocol_error(remote: Path) -> None:
    client = store(remote)
    snapshot = leased(client, "codespace", "corrupt", 1)
    append_raw(remote, snapshot.ref, snapshot.oid, '{"note":"caf\u00e9"}')
    with pytest.raises(ProtocolError, match="valid commit"):
        client.list_resources()


def test_non_empty_tree_commit_is_a_protocol_error(remote: Path) -> None:
    client = store(remote)
    snapshot = leased(client, "codespace", "tree", 1)
    blob = git("--git-dir", str(remote), "hash-object", "-w", "--stdin", input_text="payload\n")
    tree = git("--git-dir", str(remote), "mktree", input_text=f"100644 blob {blob}\tfile\n")
    append_raw(remote, snapshot.ref, snapshot.oid, "renew", tree=tree)
    with pytest.raises(ProtocolError, match="empty tree"):
        client.list_resources()


@pytest.mark.parametrize("raw", [
    f"{OID} missing\n",
    f"{OID} blob 3\nabc\n",
    f"{OID} commit x\nabc\n",
    f"{OID} commit -1\nabc\n",
    f"{OID} commit 9\nabc\n",
    f"{OID} commit 1\nabc\n",
    f"{OID} commit 3\nabc",
    f"{OID} commit 4\nab\u00e9\n",
    "",
])
def test_batch_parser_rejects_malformed_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str,
) -> None:
    client = store(tmp_path / "unused.git")

    def fake(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, f"{OID}\n" if "rev-list" in args else raw, "")

    monkeypatch.setattr(client, "_git", fake)
    with pytest.raises(ProtocolError, match="valid commit"):
        client._batch_commits(tmp_path)


@pytest.mark.parametrize("size", [4, 5])
def test_batch_parser_accepts_translated_crlf_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int,
) -> None:
    client = store(tmp_path / "unused.git")
    other = "b" * 40
    raw = f"{OID} commit {size}\nab\nc\n{other} commit 0\n\n"

    def fake(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, f"{OID}\n{other}\n" if "rev-list" in args else raw, "")

    monkeypatch.setattr(client, "_git", fake)
    assert client._batch_commits(tmp_path) == {OID: "ab\nc", other: ""}


def test_protected_records_are_listed_but_rejected_by_task_list(remote: Path) -> None:
    client = store(remote)
    custody_task = leased(client, "machine", "service-host", 1)
    custody = ServiceCustodyRecord(
        schema_version=1,
        resource=custody_task.record.resource,
        state="service-owned",
        event="adopt",
        custody_id="b" * 32,
        fleet_id="example-fleet",
        controller_id="example-controller",
        provider_id="example-provider",
        provider_resource_id="immutable-instance",
        allocation_id="example-allocation",
        adoption_id="example-adoption",
        predecessor=custody_task.oid,
        approved_digest="1" * 64,
        provider_receipt="2" * 64,
        controller_receipt="3" * 64,
        accepted_at=format_timestamp(BASE + timedelta(seconds=50)),
        acceptance_margin_seconds=10,
    )
    append_raw(remote, custody_task.ref, custody_task.oid, serialize_custody(custody))
    with pytest.raises(ServiceCustodyConflict):
        client.list()

    effect_task = leased(client, "codespace", "effect-host", 0)
    effect = client.begin_effect(
        "codespace", "effect-host", effect_task.oid, effect_id="c" * 32,
        owner_id="native-owner", provider_id="example-provider",
        provider_resource_id="immutable-instance", action="stop", request_digest="1" * 64,
    )
    listed = client.list_resources()
    assert [type(value) for value in listed] == [ProviderEffectSnapshot, ServiceCustodySnapshot]
    assert listed[0] == effect
    assert isinstance(listed[1], ServiceCustodySnapshot) and listed[1].record == custody
    with pytest.raises(ProviderEffectConflict):
        client.list()
