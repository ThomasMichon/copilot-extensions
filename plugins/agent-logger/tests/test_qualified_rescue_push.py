"""Host-qualified rescue sources use the ordinary destination ownership gate."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_logger.config import Config
from agent_logger.source_roots import SourceIdentity, iter_archive_sources
from agent_logger.sync import engine, rescue
from agent_logger.sync.rescue_validation import RescueSourceError
from .test_rescue_sync import SESSION_ID, _cfg, _write_capture


def _events(label: str) -> bytes:
    return ('{"type":"user.message","data":{"content":"%s"}}\n' % label).encode()


def _published(target: Path, namespace: str) -> Path:
    return target / namespace / "session-state" / SESSION_ID / "events.jsonl"


def test_two_hosts_publish_separate_namespaces_and_preserve_flat_reads(tmp_path: Path) -> None:
    a, b, legacy = (tmp_path / name for name in ("source-a", "source-b", "legacy"))
    for root, label in ((a, "host-a"), (b, "host-b"), (legacy, "legacy")):
        # Deliberately reuse the same container name, session and capture ID.
        _write_capture(root, "100-a", events=_events(label))
    cfg = _cfg(tmp_path)
    target = tmp_path / "target"
    assert rescue.push_rescues(cfg, rescue_roots=[legacy]).accepted == 1
    old = _published(target, "container-sandbox-1")
    before = old.read_bytes()

    args = [
        "rescue-push",
        "--qualified-rescue-root", f"host-a-wsl={a}",
        "--qualified-rescue-root", f"host-b={b}",
    ]
    parsed = engine.build_parser().parse_args(args)
    assert rescue.run_rescue_push(
        cfg, rescue_roots=parsed.rescue_root or [],
        qualified_roots=parsed.qualified_rescue_root,
        provider=parsed.provider, target_prefix=parsed.target_prefix,
        dry_run=parsed.dry_run, verbose=parsed.verbose,
    ) == 0

    sources = {source.key: source for source in iter_archive_sources(target)}
    for host, label in (("host-a-wsl", "host-a"), ("host-b", "host-b")):
        identity = SourceIdentity("container", "agent-containers", host=host, venue_name="sandbox-1")
        assert sources[identity.namespace].identity == identity
        assert _published(target, identity.namespace).read_bytes() == _events(label)
    assert sources["container-sandbox-1"].identity is None
    assert old.read_bytes() == before


def test_qualified_binding_refuses_missing_or_ambiguous_authority(tmp_path: Path) -> None:
    root = tmp_path / "rescues"
    capture = _write_capture(root, "100-a")
    cfg = _cfg(tmp_path)

    with pytest.raises(RescueSourceError, match="ARCHIVE_HOST=PATH"):
        rescue.QualifiedRescueRoot.parse(str(root))
    with pytest.raises(RescueSourceError, match="invalid qualified rescue identity"):
        rescue.push_rescues(cfg, rescue_roots=[], qualified_roots=[rescue.QualifiedRescueRoot(root, "")])
    with pytest.raises(RescueSourceError, match="ambiguous"):
        rescue.push_rescues(cfg, rescue_roots=[], qualified_roots=[
            rescue.QualifiedRescueRoot(root, "host-a"),
            rescue.QualifiedRescueRoot(capture.parent, "host-b"),
        ])
    with pytest.raises(RescueSourceError, match="cannot be mixed"):
        rescue.push_rescues(cfg, rescue_roots=[root], qualified_roots=[
            rescue.QualifiedRescueRoot(root, "host-a"),
        ])
    assert not (tmp_path / "target").exists()
    assert not (cfg.home / "rescue-sync" / "checkpoint.json").exists()


def test_qualified_binding_refuses_overlap_with_parent_segments(tmp_path: Path) -> None:
    root = tmp_path / "rescues"
    (root / "nested").mkdir(parents=True)
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    cfg = _cfg(tmp_path)

    with pytest.raises(RescueSourceError, match="ambiguous"):
        rescue.push_rescues(cfg, rescue_roots=[], qualified_roots=[
            rescue.QualifiedRescueRoot(root, "host-a"),
            rescue.QualifiedRescueRoot(sibling / ".." / "rescues" / "nested", "host-b"),
        ])

    assert not (cfg.home / "rescue-sync" / "checkpoint.json").exists()


def test_qualified_rescue_refuses_to_adopt_an_unowned_destination(tmp_path: Path) -> None:
    root = tmp_path / "rescues"
    _write_capture(root, "100-a")
    target = tmp_path / "target" / "host-a.containers" / "sandbox-1"
    target.mkdir(parents=True)
    incumbent = target / "original.txt"
    incumbent.write_bytes(b"keep")

    result = rescue.push_rescues(_cfg(tmp_path), rescue_roots=[], qualified_roots=[
        rescue.QualifiedRescueRoot(root, "host-a"),
    ])

    assert result.target_failures == 1
    assert set(target.iterdir()) == {incumbent}
    assert incumbent.read_bytes() == b"keep"


def test_concurrent_qualified_publishers_keep_latest_capture_under_one_owner(tmp_path: Path) -> None:
    a, b = tmp_path / "source-a", tmp_path / "source-b"
    _write_capture(a, "100-a", events=_events("first"))
    _write_capture(b, "101-b", events=_events("latest"))
    default = _cfg(tmp_path)
    configs = (default, Config(default.as_dict(), tmp_path / "other-home"))
    configs[1].home.mkdir()
    entered = threading.Barrier(2)

    def publish(cfg: Config, root: Path) -> rescue.RescuePushSummary:
        entered.wait(timeout=10)
        return rescue.push_rescues(cfg, rescue_roots=[], qualified_roots=[
            rescue.QualifiedRescueRoot(root, "host-a"),
        ])

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(publish, configs[0], a)
        latest = workers.submit(publish, configs[1], b)
        older_result = first.result(timeout=45)
        assert latest.result(timeout=45).target_failures == 0
    if older_result.target_failures:
        assert older_result.target_failures == 1
        assert any("refusing rescue rewind" in detail for detail in older_result.details)
    else:
        assert older_result.accepted == 1
    target = tmp_path / "target"
    source, = iter_archive_sources(target)
    assert source.identity == SourceIdentity(
        "container", "agent-containers", host="host-a", venue_name="sandbox-1",
    )
    assert _published(target, source.key).read_bytes() == _events("latest")
