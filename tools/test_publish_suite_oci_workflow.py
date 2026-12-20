"""Contract and offline end-to-end tests for publish-suite-oci workflow and orchestrator."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "publish-suite-oci.yml"
BASE_CONFIG_PATH = REPO_ROOT / "fleet-manager" / "suite-oci-base.json"
COMMIT_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

sys.path.insert(0, str(REPO_ROOT / "fleet-manager" / "src"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from fleet_manager.suite_release import (
    discover_service_contracts,
    generate_ed25519_keypair,
    resolve_locked_release,
)
from publish_suite_oci import publish_suite_oci


def test_publish_suite_oci_workflow_enforces_main_environment_and_immutability() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert isinstance(doc, dict)

    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"]["cancel-in-progress"] is False

    events = doc.get("on") or doc.get(True)
    assert isinstance(events, dict)
    assert "pull_request" not in events
    assert "pull_request_target" not in events
    assert "workflow_dispatch" in events
    assert "skip_if_unchanged" in events["workflow_dispatch"]["inputs"]
    assert events["workflow_run"] == {
        "workflows": ["Validate and promote dev to main"],
        "types": ["completed"],
    }

    vp_doc = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "validate-and-promote.yml").read_text(encoding="utf-8")
    )
    refresh_job = vp_doc["jobs"]["refresh-promotion-attribution"]
    assert refresh_job["continue-on-error"] is True
    assert refresh_job["permissions"] == {"contents": "read", "actions": "write"}
    oci_steps = [
        s for s in refresh_job["steps"]
        if "publish-suite-oci.yml/dispatches" in str(s.get("run", ""))
    ]
    assert len(oci_steps) == 1
    assert oci_steps[0].get("if") == "always()"
    assert oci_steps[0].get("continue-on-error") is True
    assert events["push"]["branches"] == ["main"]
    push_paths = set(events["push"]["paths"])
    assert "worktree-manager/pyproject.toml" in push_paths
    assert ".dockerignore" in push_paths
    assert "tools/publish_suite_oci.py" in push_paths

    publish_job = doc["jobs"]["publish"]
    assert "workflow_run.conclusion == 'success'" in str(publish_job["if"])
    assert publish_job["environment"] == "suite-oci-release"
    assert publish_job["permissions"] == {"contents": "write", "packages": "write"}
    assert int(publish_job["timeout-minutes"]) <= 60

    assert 'if [ "$GITHUB_REF" != "refs/heads/main" ]' in text
    assert "skip_publish" in text
    assert "persist-credentials: false" in text
    assert "tools/seasoned_uv.py" in text
    assert "fleet-manager/suite-oci-base.json" in text
    assert "validate_signing_key_b64" in text
    assert "--clobber" not in text
    assert "already exists" in text

    base_doc = json.loads(BASE_CONFIG_PATH.read_text(encoding="utf-8"))
    assert "@sha256:" in base_doc["python_base"]
    assert "0" * 64 not in base_doc["python_base"]


def test_publish_suite_oci_offline_end_to_end_signing_and_summary(tmp_path: Path) -> None:
    priv, _pub, pub_b64 = generate_ed25519_keypair()
    priv_b64 = base64.b64encode(priv).decode("ascii")
    contracts = discover_service_contracts(REPO_ROOT)
    uid_by_sid = {
        str(e["contract"]["service_id"]): int(e["contract"]["non_root_uid"])
        for e in contracts.values()
    }
    expected_digests = {
        sid: f"sha256:{idx:064x}"
        for idx, sid in enumerate(sorted(uid_by_sid), start=1)
    }
    commands_seen: list[list[str]] = []

    def stub_run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        commands_seen.append(argv)
        if argv[:2] == ["podman", "push"] and "--digestfile" in argv:
            df = Path(argv[argv.index("--digestfile") + 1])
            sid = df.name.removesuffix(".digest")
            df.write_text(expected_digests[sid] + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def stub_capture(cmd: Sequence[str]) -> str:
        argv = list(cmd)
        commands_seen.append(argv)
        image = argv[-2]
        sid = image.rsplit("/", 1)[-1].split(":", 1)[0]
        return f"{uid_by_sid[sid]}\n"

    result = publish_suite_oci(
        repo_root=REPO_ROOT,
        release_id="v2026.12.18-test",
        git_commit=COMMIT_SHA,
        registry="ghcr.io/example",
        base_config=BASE_CONFIG_PATH,
        key_id="test-signer",
        signing_key_b64=priv_b64,
        work_dir=tmp_path,
        runner=stub_run,
        capture_runner=stub_capture,
        published_at=1797600000,
    )

    out_dir = tmp_path / "out"
    release_doc = json.loads((out_dir / "suite-release.json").read_text(encoding="utf-8"))
    lock_doc = json.loads((out_dir / "suite-release.lock.json").read_text(encoding="utf-8"))
    summary_md = (out_dir / "summary.md").read_text(encoding="utf-8")

    # Verified signed release + lock carry all 6 pushed digests and pass verification
    verified = resolve_locked_release(
        release_doc,
        lock_doc,
        trusted_public_keys={"test-signer": pub_b64},
        expected_release_lock=lock_doc["suite_release_sha256"],
    )
    assert len(verified.services) == 6
    for sid, digest_val in expected_digests.items():
        assert any(s.image.endswith(f"/{sid}@{digest_val}") for s in verified.services.values())

    # Summary renders commit from suite-release.json and lock sha256 from suite-release.lock.json
    assert COMMIT_SHA in summary_md
    assert lock_doc["suite_release_sha256"] in summary_md
    assert result["summary_md"] == summary_md

    # Every service ran both UID check and real entrypoint --help under --read-only
    help_runs = [c for c in commands_seen if c[:4] == ["podman", "run", "--rm", "--read-only"] and c[-1] == "--help"]
    assert len(help_runs) == 6


def test_publish_suite_oci_rejects_bad_key_before_push_and_missing_digest_before_signing(
    tmp_path: Path,
) -> None:
    ran: list[list[str]] = []

    def fail_if_called(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, stdout="", stderr="")

    with pytest.raises(ValueError, match="SUITE_RELEASE_SIGNING_KEY"):
        publish_suite_oci(
            repo_root=REPO_ROOT,
            release_id="v2026.12.18-badkey",
            git_commit=COMMIT_SHA,
            registry="ghcr.io/example",
            base_config=BASE_CONFIG_PATH,
            key_id="test-signer",
            signing_key_b64="not-valid-base64!!!",
            work_dir=tmp_path / "badkey",
            runner=fail_if_called,
        )
    assert ran == []

    # Missing digestfile aborts before signing or writing suite-release.json
    priv, _pub, _pub_b64 = generate_ed25519_keypair()
    contracts = discover_service_contracts(REPO_ROOT)
    uid_by_sid = {
        str(e["contract"]["service_id"]): int(e["contract"]["non_root_uid"])
        for e in contracts.values()
    }
    work = tmp_path / "missing-digest"
    with pytest.raises(ValueError, match="missing pushed digestfile"):
        publish_suite_oci(
            repo_root=REPO_ROOT,
            release_id="v2026.12.18-missing",
            git_commit=COMMIT_SHA,
            registry="ghcr.io/example",
            base_config=BASE_CONFIG_PATH,
            key_id="test-signer",
            signing_key_b64=base64.b64encode(priv).decode("ascii"),
            work_dir=work,
            runner=fail_if_called,
            capture_runner=lambda cmd: f"{uid_by_sid[cmd[-2].rsplit('/', 1)[-1].split(':', 1)[0]]}\n",
        )
    assert not (work / "out" / "suite-release.json").exists()
    assert not (work / "out" / "suite-release.lock.json").exists()


def test_publish_suite_oci_rejects_root_uid_stale_digest_and_bad_release_id(
    tmp_path: Path,
) -> None:
    priv, _pub, _pub_b64 = generate_ed25519_keypair()
    priv_b64 = base64.b64encode(priv).decode("ascii")

    # Invalid release_id rejected before any command runs
    ran: list[list[str]] = []

    def _record(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0)

    with pytest.raises(ValueError, match="invalid release_id"):
        publish_suite_oci(
            repo_root=REPO_ROOT,
            release_id="../bad-tag",
            git_commit=COMMIT_SHA,
            registry="ghcr.io/example",
            base_config=BASE_CONFIG_PATH,
            key_id="test-signer",
            signing_key_b64=priv_b64,
            work_dir=tmp_path / "bad-id",
            runner=_record,
        )
    assert ran == []

    # Root UID (0) rejected before push
    with pytest.raises(RuntimeError, match="expected non-root uid"):
        publish_suite_oci(
            repo_root=REPO_ROOT,
            release_id="v2026.12.18-root",
            git_commit=COMMIT_SHA,
            registry="ghcr.io/example",
            base_config=BASE_CONFIG_PATH,
            key_id="test-signer",
            signing_key_b64=priv_b64,
            work_dir=tmp_path / "root-uid",
            runner=lambda cmd: subprocess.CompletedProcess(list(cmd), 0),
            capture_runner=lambda _cmd: "0\n",
        )

    # Pre-existing stale digestfile is removed before push so a no-op push cannot sign stale data
    stale_work = tmp_path / "stale-digest"
    (stale_work / "digests").mkdir(parents=True)
    stale_file = stale_work / "digests" / "agent-chat-service.digest"
    stale_file.write_text("sha256:" + "a" * 64 + "\n", encoding="utf-8")
    contracts = discover_service_contracts(REPO_ROOT)
    uid_by_sid = {
        str(e["contract"]["service_id"]): int(e["contract"]["non_root_uid"])
        for e in contracts.values()
    }
    with pytest.raises(ValueError, match="missing pushed digestfile"):
        publish_suite_oci(
            repo_root=REPO_ROOT,
            release_id="v2026.12.18-stale",
            git_commit=COMMIT_SHA,
            registry="ghcr.io/example",
            base_config=BASE_CONFIG_PATH,
            key_id="test-signer",
            signing_key_b64=priv_b64,
            work_dir=stale_work,
            runner=lambda cmd: subprocess.CompletedProcess(list(cmd), 0),
            capture_runner=lambda cmd: f"{uid_by_sid[cmd[-2].rsplit('/', 1)[-1].split(':', 1)[0]]}\n",
        )
    assert not stale_file.exists()
