"""Regression tests verifying plugin_resolve.reflection.subset() follows runbook references."""
from __future__ import annotations

import gzip
import io
import tarfile
from pathlib import Path

from plugin_resolve.reflection import subset


def _archive_members(blob: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(blob)), mode="r:") as archive:
        return set(archive.getnames())


def test_subset_follows_outbound_references_from_runbooks(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    payload = root / "plugins" / "demo"
    runbook = payload / "runbooks" / "demo-setup" / "RUNBOOK.md"
    shared_doc = root / "docs" / "patterns" / "shared-contract.md"
    runbook.parent.mkdir(parents=True)
    shared_doc.parent.mkdir(parents=True)
    (payload / "plugin.json").write_text('{"name": "demo", "version": "0.1.0"}\n', encoding="utf-8")
    shared_doc.write_text("# Shared Contract\n", encoding="utf-8")
    runbook.write_text(
        "---\nname: demo-setup\ndescription: 'Set up demo.'\n---\n"
        "See [shared contract](../../../../docs/patterns/shared-contract.md).\n",
        encoding="utf-8",
    )

    members = _archive_members(subset(root, payload))
    assert "plugins/demo/runbooks/demo-setup/RUNBOOK.md" in members
    assert "docs/patterns/shared-contract.md" in members


def test_real_repo_runbook_dependencies_are_included_in_subset() -> None:
    repo = Path(__file__).resolve().parents[3]
    cc_members = _archive_members(subset(repo, repo / "plugins" / "customizing-copilot" / "runbooks"))
    assert "docs/patterns/dev-main-promotion-pipeline.md" in cc_members

    aw_members = _archive_members(subset(repo, repo / "plugins" / "agent-worktrees" / "runbooks"))
    assert "libs/plugin-resolve/README.md" in aw_members
