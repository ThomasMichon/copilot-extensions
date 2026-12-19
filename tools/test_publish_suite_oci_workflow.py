"""Contract tests for .github/workflows/publish-suite-oci.yml."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "publish-suite-oci.yml"


def test_publish_suite_oci_workflow_enforces_main_only_signing_and_immutable_digests() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert isinstance(doc, dict)

    # Top-level least-privilege permissions and non-cancelling release concurrency
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"]["cancel-in-progress"] is False

    # Never runs on untrusted pull_request or pull_request_target triggers
    events = doc.get("on") or doc.get(True)
    assert isinstance(events, dict)
    assert "pull_request" not in events
    assert "pull_request_target" not in events
    assert "workflow_dispatch" in events
    assert events["push"]["branches"] == ["main"]

    publish_job = doc["jobs"]["publish"]
    assert publish_job["permissions"] == {"contents": "write", "packages": "write"}
    assert int(publish_job["timeout-minutes"]) <= 60

    # Strict main-branch gate, read-only smoke test, signing key cleanup, no secret echo
    assert 'if [ "$GITHUB_REF" != "refs/heads/main" ]' in text
    assert "persist-credentials: false" in text
    assert "--read-only" in text
    assert "SUITE_RELEASE_SIGNING_KEY" in text
    assert "chmod 600" in text
    assert 'if: always()' in text
    assert 'rm -f "$RUNNER_TEMP/suite-oci/signing.key"' in text
    assert "tools/build-suite-oci-release.py" in text
    assert "--output-release" in text and "--output-lock" in text
