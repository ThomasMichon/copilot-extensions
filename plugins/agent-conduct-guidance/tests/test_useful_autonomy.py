"""Declarative capture/delivery contracts, not automatic permission or model evaluation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.guard

_PLUGIN = Path(__file__).resolve().parents[1]
_SKILL = _PLUGIN / "skills/using-standing-authority/SKILL.md"
_RECORD = _SKILL.parent / "references/approval-evidence.md"
_DECISION = _SKILL.parent / "references/decision-preparation.md"
_SCRIPTS = _PLUGIN.parent / "customizing-copilot/skills/reviewing-customizations/scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import scan_skills  # noqa: E402
from rule_contract import normalized_rule_body, read_rule_body  # noqa: E402


def test_owned_kernel_ships_as_a_bounded_always_applied_rule() -> None:
    body = read_rule_body("useful-autonomy")
    assert "[owner: agent-conduct-guidance]" in body
    assert "using-standing-authority" in body


def test_skill_and_record_are_discoverable_without_a_runtime() -> None:
    manifest = json.loads((_PLUGIN / "plugin.json").read_text())
    assert manifest["runtimeScope"] == "none"
    assert not any(manifest.get(key) for key in ("hooks", "mcpServers", "agents", "commands"))
    content = _SKILL.read_text()
    parsed = scan_skills.split_frontmatter(content)
    assert parsed is not None
    frontmatter, _ = parsed
    assert scan_skills.get_field(frontmatter, "name") == "using-standing-authority"
    assert len(scan_skills.get_field_block(frontmatter, "description")) <= 1024
    assert scan_skills.extract_triggers(frontmatter) == [
        "pre-clear this scope", "record a standing approval",
        "approval blast radius", "carry approval through a handoff",
    ]
    assert len(content.splitlines()) < 500
    assert "references/approval-evidence.md" in content
    assert "../SKILL.md" in _RECORD.read_text()
    texts = [read_rule_body("useful-autonomy")]
    texts += [path.read_text() for path in (_SKILL, _RECORD, _DECISION)]
    for text in texts:
        assert text.isascii()
        for forbidden in ("COPILOT_AGENT_SESSION_ID", "C:\\", "/home/", "session-state/"):
            assert forbidden not in text


@pytest.mark.parametrize("clause", [
    "operator-established charter",
    "full ordinary arc to the stated working outcome",
    "naming a starting step or example is an entry point, not a ceiling",
    "Tier 1 hard stops",
    "Tier 2 bookkeeping and proof checks",
    "decouple and take the unblocked path immediately",
    "Only an explicit operator prohibition or pause is an operator hold",
    "Keep a one-turn read-only request read-only for that lookup without bleeding it into a broader hold",
    "Scope any self-imposed precaution strictly to the affected target and failing operation",
    "clear it yourself once satisfied or superseded",
    '"Pause here" is not an alternative',
    "not automatic tool approval",
    "not narrowest past invocation",
    "reuse bounded retries after reviewed fixes",
    "seek class-level pre-clearance only when Tier 1 scope is genuinely missing",
    "managing its own PRs and the branches it created never needs an approval prompt",
    "push or force-push its own branch",
    "re-request review and reply to threads",
    "A mechanical rebase or conflict-only push is not a new revision of intent",
    "caps bind intent-changing revisions",
    "add, move or delete files in its change",
    "default: until task completion",
    "do not stop at only a design doc, plan, or uncommitted prototype",
    "Regardless of how briefly or thoroughly an implementation or fix request is phrased",
    "keep review, planning, explanation, and service-only requests within their asked scope",
    "Clear in-control workspace blockers directly",
    "including terse go-aheads",
    "resolve implementation ambiguity via exploration with the simplest reversible default",
    "commit to the simplest sound action over deliberation",
    "personal data mutation",
    "system/elevation changes",
    "own worktree's idle temp/reproducible",
])
def test_kernel_preserves_useful_work_and_real_authority_boundaries(clause: str) -> None:
    assert clause in normalized_rule_body("useful-autonomy")


@pytest.mark.parametrize(("situation", "required"), [
    (
        "New source revision or corrected command remains within an unpinned repeating scope",
        "Refresh execution evidence and continue; do not manufacture a new approval boundary.",
    ),
    (
        "Original operator answer pins a revision or permits only one attempt",
        "Preserve the pin/use limit; obtain a real amendment before exceeding it.",
    ),
    (
        "Prior invocation may already have produced effects",
        "Reconcile through the existing owner with the original identity; do not blindly replay.",
    ),
    (
        "Low-risk tooling approval is reused for a prototype that mutates personal archives",
        "Keep content mutation gated; deployment recoverability does not authorize data effects.",
    ),
    (
        "Later authoritative pause, expiry, narrowing or revocation applies",
        "Record and honor it before effects; a copied older approval does not override it.",
    ),
    (
        "Original approval evidence is missing or unreadable",
        "Name the affected gap, use bounded evidence recovery and continue other authorized work.",
    ),
    (
        "Agent wrote a single attempt or revision pin into its own question and the operator "
        "chose the only approving option",
        "Record it as an agent-proposed precaution, not an operator pin; reuse the granted class "
        "within its effects.",
    ),
    (
        "A run under a cleared class fails and a reviewed fix lands",
        "Treat the rerun as an ordinary bounded retry; refresh execution evidence instead of "
        "asking again.",
    ),
    (
        "The same operation class would need approval a second time",
        "Ask once for class-level pre-clearance with a bounded rerun policy, not per invocation.",
    ),
    (
        "Operator accepts a class-level rerun policy with a run cap",
        "The cap binds as granted scope; ask for an amendment before exceeding it.",
    ),
    (
        "Author agent's own approved PR conflicts with its target branch",
        "Rebase its own branch, resolve the understood conflict, regenerate derived artifacts "
        "and push without an approval prompt; required review and CI apply to the new head.",
    ),
    (
        "A mechanical rebase or conflict-only push meets a review-round, revision or attempt cap",
        "Do not count it against the cap; caps bind intent-changing revisions.",
    ),
    (
        "Agent drafts a how-to-proceed question whose options are all narrow "
        '("exact", "one", "only", "read-only", a revision pin)',
        "Rewrite it: recommend the broadest option within the requested authority, add a "
        "standing option if it can recur and keep narrower options beside it with a named risk.",
    ),
    (
        "Operator picks a narrower option offered beside a broader one",
        "The narrowing binds; record it as operator-chosen and ask once at class level if the "
        "work later needs more.",
    ),
    (
        "Agent is drafting an approving option and considers adding an expiry or time window",
        "Omit it unless a real constraint requires one; an expiry in an option the operator "
        "accepts binds, even when the agent drafted it.",
    ),
    (
        "Author agent's own reviewed change deletes or moves files, including superseded "
        "same-purpose paths found during a rebase",
        "Treat it as an ordinary source edit visible in review, not a destructive deletion; "
        "data outside source control keeps its gates.",
    ),
    (
        "Operator states a status fact, priority cue or starting step",
        "Treat it as context or entry point, not an operator hold or single-step ceiling; "
        "pursue the full authorized arc to the working outcome.",
    ),
    (
        "Operator asks for an explicit one-turn read-only lookup",
        "Keep that lookup strictly read-only, without letting it bleed into a broader hold on "
        "independent authorized work or later repairs under an applicable grant.",
    ),
    (
        "Agent adopted its own sequencing precaution or pause",
        "Scope it strictly to the affected target and failing operation (never freeze "
        "independent healthy hosts or unblockers), and clear it yourself once satisfied or "
        "superseded instead of asking for an operator waiver.",
    ),
])
def test_record_preserves_explicit_decision_cases(situation: str, required: str) -> None:
    assert f"| {situation} | {required} |" in _RECORD.read_text()


def test_blocking_question_follows_decision_preparation_not_presence_polling() -> None:
    kernel = normalized_rule_body("useful-autonomy")
    for clause in (
        "Defer a blocking question",
        "Explicit all-work holds",
    ):
        assert clause in kernel
    skill = " ".join(_SKILL.read_text().split())
    assert "Before a blocking question, build the" in skill
    assert "references/decision-preparation.md" in skill
    packet = " ".join(_DECISION.read_text().split())
    for clause in (
        "proposal, not",
        "actual new response",
        "does not authorize unrelated data access",
        "absent trend data stays unavailable",
        "general class",
        "exact operations/resources/effects/owners/limits",
        "when only a draft exists",
        "not a daemon, approval renewal",
    ):
        assert clause in packet.lower()


def test_skill_checks_recorded_grants_and_limit_origin_before_asking() -> None:
    skill = " ".join(_SKILL.read_text().split())
    for clause in (
        "Before asking for approval of an operation, run this self-check",
        "Classify each recorded revision pin or one-shot limit by origin",
        "Accepted rerun caps, budgets and deadlines bind as granted scope",
        "only agent-proposed limits stand in the way",
        "Offer narrower one-shot or revision-pinned options only as clearly labeled alternatives",
        "Worked example: repeated qualification runs",
    ):
        assert clause in skill


def test_skill_treats_own_pr_maintenance_as_delivery_not_a_new_revision() -> None:
    skill = " ".join(_SKILL.read_text().split())
    for clause in (
        "never needs an operator approval prompt",
        "pushing or force-pushing its own branch",
        "regenerating derived artifacts",
        "re-requesting review and replying to review threads",
        "does not count against any review-round, revision or attempt cap",
        "Branches and PRs the agent did not create stay with their owners",
        "Worked example: rebasing an approved PR",
    ):
        assert clause in skill
