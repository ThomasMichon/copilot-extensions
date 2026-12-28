"""Published review instructions preserve assignment scope, not model evidence."""

from pathlib import Path
from types import SimpleNamespace

import pytest


PLUGIN = Path(__file__).resolve().parents[1]


def test_review_findings_do_not_authorize_edits_or_upstream_publication() -> None:
    text = " ".join(
        (PLUGIN / "skills/reviewing-customizations/SKILL.md").read_text().split()
    )
    for clause in (
        "A finding does not assign source work or authorize a report",
        "A review-only request stays read-only",
        "Treat external-plugin findings as findings, not new assignments",
        "do not wait for an upstream fix",
        "External source fixes require a separate assignment",
        "do not auto-enable it to act on a finding",
        "Repository docs and native adapters remain usable without enabling",
        "copilot-extensions-maintainer:contributing-to-copilot-extensions",
    ):
        assert clause in text
    assert "Treat external-plugin findings as upstream work" not in text


def test_external_collision_warning_does_not_assign_source_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts = PLUGIN / "skills/reviewing-customizations/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import scan_skills  # type: ignore[import-not-found]
    from scan_plugin_sources import PluginSource  # type: ignore[import-not-found]

    root = tmp_path / "consumer"
    owned = root / ".github/skills/owned/SKILL.md"
    external = tmp_path / "external/skills/foreign/SKILL.md"
    for path in (owned, external):
        path.parent.mkdir(parents=True)
        path.write_text(
            f"---\nname: {path.parent.name}\ndescription: >\n"
            "  Trigger phrases include:\n  - 'same request'\n---\n",
        )
    findings: list[tuple[str, str]] = []
    report = SimpleNamespace(add=lambda severity, check, path, message: findings.append((check, message)))
    source = PluginSource(
        origin="example/external", controlled=False,
        skills_root=external.parent.parent, source="https://example.com/tool",
    )
    scan_skills.scan_skills(root, report, [source])
    warnings = [message for check, message in findings if check == "trigger-collision"]
    assert len(warnings) == 1
    for clause in (
        "A finding grants no edit or publication authority",
        "workaround only within assigned scope",
        "offer a bug report at the established destination",
        "do not automatically file an issue/PR",
        "or wait for an upstream fix",
        "A separately assigned source fix",
        "`<repo>-maintainer` procedures",
        "do not auto-enable a plugin",
    ):
        assert clause in warnings[0]
    assert "OR file an issue/PR upstream" not in warnings[0]


def test_authoring_standard_separates_product_delivery_from_tool_maintenance() -> None:
    text = " ".join(
        (PLUGIN / "runbooks/authoring-harness-plugins/RUNBOOK.md").read_text().split()
    )
    for clause in (
        "supporting tooling/harness source stays frozen",
        "The product may span repositories, including implementation libraries",
        "fork/PR delivery do not need another generic prompt",
        "defaultEnabled: false",
        "enabling this optional package",
        "Never patch installed package logic",
        "belongs in the optional maintainer package",
        "an error does not authorize an update or reset",
    ):
        assert clause in text
    base_structure = text.split("plugins/<repo>-harness/", 1)[1].split("plugins/<repo>-maintainer/", 1)[0]
    assert "contributing-to-<repo>/SKILL.md" not in base_structure
    assert "exactly two sanctioned responses" not in text
