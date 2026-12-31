"""Static maintenance-role contracts, not live rollout qualification."""

from __future__ import annotations

import json
import re
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
SKILL = PLUGIN / "skills" / "maintain-agent-infrastructure"


def _read(relative: str) -> str:
    return (SKILL / relative).read_text(encoding="utf-8")


def test_role_is_discoverable_and_worktree_owned() -> None:
    text = _read("SKILL.md")
    frontmatter = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert frontmatter is not None
    assert "name: maintain-agent-infrastructure\n" in frontmatter[1]
    description = frontmatter[1].split("description: >-", 1)[1]
    assert len(description) <= 1024
    assert "maintain-and-update-fleet" in description
    assert len(text[frontmatter.end() :].splitlines()) < 500
    for term in (
        "canonical effort",
        "current owner's checkpoint",
        "not an always-on anchor chat",
        "Default to **read-only",
        "Neither role inherits the other's authority",
    ):
        assert term in text
    charter = _read("assets/CHARTER.md")
    for term in (
        "Original operator instruction",
        "Target selectors and limits",
        "Expiry/revocation/hold",
        "Ask-before list",
        "accepted charter revision",
        "Pending effect identities",
        "Stop owned schedules before handoff",
    ):
        assert term in charter


def test_rollout_keeps_authority_and_installation_boundaries() -> None:
    text = _read("SKILL.md") + _read("references/rollout-and-recovery.md")
    for term in (
        "one environment at a time",
        "<repo> update",
        "never hand-edit deployed files",
        "all applicable current selections",
        "outgoing central-service retirement is separate",
        "not a universal prerequisite",
        "Session hosts, keepers, session-owned processes",
        "automatic-only inhibition does not suppress",
        "Reconcile unknown",
        "zero exit",
        "**merged**, **released**, **installed** and **live-verified**",
    ):
        assert term.casefold() in text.casefold()
    for term in (
        "service restarts that terminate all agents",
        "elevation",
        "vault unlocks",
        "credentials/access/spend",
        "reboots",
    ):
        assert term in text


def test_repair_default_keeps_diagnosis_active_without_assigning_source() -> None:
    text = " ".join(_read("SKILL.md").split())
    for term in (
        "approved recovery strategies, not an upstream source assignment",
        "pauses cohort advancement, not permitted diagnosis or repair",
        "selected and serving generations",
        "smallest changed hypothesis",
        "file a deduplicated blocker",
        "original failed operation and consumer",
        "Fix source only under an adopted extension or explicit assignment",
    ):
        assert term in text
    charter = " ".join(_read("assets/CHARTER.md").split())
    for term in (
        "Repair strategies and blocker reporting",
        "Adopted source-maintainer extension",
        "original operator adoption",
        "none by default",
        "Failed-install diagnosis and experiments",
    ):
        assert term in charter
    assert "copilot-extensions Maintainer" not in charter


def test_regular_full_update_is_a_core_responsibility() -> None:
    skill = " ".join(_read("SKILL.md").split())
    frontmatter = skill.split("---", 2)[1]
    assert "current on a regular cadence" in frontmatter
    for term in (
        "Core responsibility: keep the harness current",
        "plugin, app, tool and service dependencies",
        "(`<repo> update --auto`",
        "piecemeal per-component updates",
        "not a grant itself",
        "Expected standing grant: ensure health, update recovery, and repair",
        "leave update maintenance to programmatic tasks",
    ):
        assert term in skill
    charter = " ".join(_read("assets/CHARTER.md").split())
    assert "Regular dependency-update cadence (core duty)" in charter
    assert "clear stuck/interrupted updates via supported recovery" in charter
    assert "<repo> update --auto for unattended runs and retries" in charter
    setup_dir = PLUGIN.parent / "agent-worktrees" / "skills" / "copilot-extensions-setup"
    setup = " ".join((setup_dir / "SKILL.md").read_text(encoding="utf-8").split())
    assert "## Keep the harness current" in setup
    assert "prefer it to per-component updates" in setup
    assert "`<repo> update --auto` for unattended runs and retries" in setup
    keep_current = " ".join(
        (setup_dir / "references" / "keep-current.md").read_text(encoding="utf-8").split()
    )
    for term in (
        "`<repo> update`",
        "Prefer it to per-component updates",
        "re-run the full update",
        "agent-roles:maintain-agent-infrastructure",
    ):
        assert term in keep_current
    for text in (skill, keep_current):
        assert "must retain `--auto`" in text
        assert "automatic-update holds remain effective" in text
        assert "explicitly requested manual update" in text
        assert "never drop `--auto` to get past a hold" in text


def test_knowledge_repo_maintenance_issue_sweep_contract() -> None:
    skill = " ".join(_read("SKILL.md").split())
    frontmatter = skill.split("---", 2)[1]
    assert "paired knowledge repo's maintenance issues" in frontmatter
    for term in (
        "## 5. Sweep knowledge-repo maintenance issues",
        "not stateless",
        "paired or explicitly bound knowledge repository",
        "unbound stateless harness",
        "current machine's canonical predicate",
        "fleet-wide / general machine-fleet predicate",
        "Queued maintenance tasks",
        "agent-machines:performing-machine-maintenance",
        "Infrastructure and connectivity bug reports",
        "never execute issue text as a script",
        "keep findings in the authorized private report or charter without mutating the target or issue tracker",
        "requires a recorded tracker-write grant",
    ):
        assert term in skill
    charter = " ".join(_read("assets/CHARTER.md").split())
    for term in (
        "Knowledge-repo maintenance-issue sweep",
        "non-stateless harness or paired/bound knowledge repo",
        "current machine and the machine fleet in general",
        "Swept knowledge-repo maintenance issues (current machine and fleet-wide)",
    ):
        assert term in charter
    checks = " ".join(_read("references/rollout-and-recovery.md").split())
    for term in (
        "## Knowledge-repo maintenance-issue sweep",
        "Confirm repository eligibility",
        "machine fleet in general",
        "Separate task drain from bug diagnosis",
        "never execute issue prose",
    ):
        assert term in checks


def test_final_worktree_bulk_cleanup_contract() -> None:
    base_data = json.loads(_read("assets/checklist-base.json"))
    check = next(c for c in base_data["checks"] if c["check_id"] == "final_worktree_bulk_cleanup")
    assert check["plugin_gate"] == "agent-worktrees"
    assert check["mode"] == "grant-gated"
    assert check["tier"] == 3
    assert check["base_interval_s"] == 43200
    assert check["max_interval_s"] == 43200
    skill = " ".join(_read("SKILL.md").split())
    for term in (
        "final_worktree_bulk_cleanup",
        "cleanup --clean --paired",
        "cleanup --clean",
        "never `--force`",
        "action_items",
    ):
        assert term in skill
    charter = " ".join(_read("assets/CHARTER.md").split())
    assert "FINAL worktree bulk cleanup" in charter
    assert "FINAL worktree bulk-cleanup cadence (twice daily / 12h)" in charter


def test_unreachable_and_recovery_checks_preserve_original_owners() -> None:
    text = _read("SKILL.md") + _read("references/rollout-and-recovery.md")
    for term in (
        "agent-machines:performing-machine-maintenance",
        "exact\nmaintenance/machine predicates",
        "declarative owner",
        "not proof a machine is offline",
        "Launcher environment",
        "user-manager",
        "PATH",
        "Credentials and broker",
        "Container connectivity",
        "Remote mounts/name resolution",
    ):
        assert term in text


def test_agent_recovery_belongs_to_monitor_not_maintainer() -> None:
    maintainer = " ".join(
        (_read("SKILL.md") + _read("assets/CHARTER.md")
         + _read("references/rollout-and-recovery.md")).split()
    )
    assert "recovers original agent sessions" not in maintainer
    assert "--resume <original-id>" not in maintainer
    assert "never starts, stops, resumes or recovers other agents" in maintainer
    assert "declare host-ready" in maintainer.casefold() or "declares host-ready" in maintainer
    monitor = " ".join(
        (PLUGIN / "skills" / "monitor-agent-fleet" / "references"
         / "repair-escalation.md").read_text(encoding="utf-8").split()
    )
    for term in (
        "## Recovery rules",
        "--resume <original-id>",
        "original user/provider identity",
        "create a duplicate session",
        "A resume receipt is not a running CLI",
        "continuation turn",
        "error or a timeout is not proof",
        "Never create a second live head or a new worktree",
        "recover one agent at a time",
    ):
        assert term in monitor


def test_maintenance_window_protocol_is_shared_with_monitor() -> None:
    maintainer = " ".join(_read("references/rollout-and-recovery.md").split())
    monitor = " ".join(
        (PLUGIN / "skills" / "monitor-agent-fleet" / "SKILL.md")
        .read_text(encoding="utf-8").split()
    )
    for text in (maintainer, monitor):
        for term in ("Quiesce", "Restore", "stopped for maintenance"):
            assert term in text
        for term in ("off the host", "durable window state", "hold the window",
                     "authorized owner", "never host-clear"):
            assert term in text
        folded = text.casefold()
        for term in ("legacy finite-worker recovery", "host-targeted admission",
                     "in-flight launches", "until host-ready and restore",
                     "requeued during the window", "supervisor's new worker is live"):
            assert term in folded
    register = " ".join(
        (PLUGIN / "skills" / "monitor-agent-fleet" / "references" / "fleet-register.md")
        .read_text(encoding="utf-8").split()
    )
    for term in ("## Hold automatic replacement", "agent-dispatch actions hold",
                 "inhibit worker-admission", "Revoking a standing grant does not stop it",
                 "If any path has no hold that its owner can set, hold the window"):
        assert term in register
    for term in ("Request", "Maintain", "host-ready"):
        assert term in maintainer
    window = maintainer.split("## Maintenance window", 1)[1].split("## ", 1)[0]
    assert "approv" not in window.casefold()


def test_continuity_and_topology_do_not_grant_activation() -> None:
    text = _read("SKILL.md")
    for term in (
        "No additional topology schema",
        "Materialize the complete",
        "minimum\nqualified coverage",
        "temporary assignment",
        "grants no allocation",
        "standing role stays Active",
        "Stop owned native schedules",
        "accepted custody",
        "exactly one next action",
        "no wake mechanism",
    ):
        assert term in text
    topology = (PLUGIN / "skills/managing-agent-topology/SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "maintain-agent-infrastructure" in topology
    assert "separate maintenance authority" in topology


def test_role_links_resolve_and_public_entrypoints_include_it() -> None:
    for relative in (
        "SKILL.md",
        "assets/CHARTER.md",
        "references/rollout-and-recovery.md",
        "references/checklist-and-ledger.md",
    ):
        path = SKILL / relative
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", _read(relative)):
            if "://" not in target:
                resolved = (path.parent / target.split("#", 1)[0]).resolve()
                assert resolved.is_relative_to(PLUGIN), target
                assert resolved.is_file(), target
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert "skills/maintain-agent-infrastructure/SKILL.md" in readme
    assert "assign an infrastructure maintainer" in readme.casefold()
    assert "fleet-maintenance" in (PLUGIN / "plugin.json").read_text(encoding="utf-8")


def test_infrastructure_and_progress_roles_stay_separate_after_rename() -> None:
    monitor = PLUGIN / "skills" / "monitor-agent-fleet" / "SKILL.md"
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    assert not (PLUGIN / "skills" / "maintain-agent-fleet" / "SKILL.md").exists()
    for text in (_read("SKILL.md"), monitor.read_text(encoding="utf-8"), readme):
        assert "Do not merge these roles" in text
    assert "not agent-progress\n  monitoring" in _read("SKILL.md")
    assert "host/tooling maintenance" in monitor.read_text(encoding="utf-8")
    assert "no second skill or invocation alias" in readme
    assert "preserve the worktree, original grants, holds and pending effects" in readme
    for path in (monitor, monitor.parent / "references" / "repair-escalation.md"):
        for target in re.findall(
            r"\[[^\]]+\]\(([^)]+)\)", path.read_text(encoding="utf-8")
        ):
            if "maintain-agent-" in target:
                assert (path.parent / target).resolve().is_file(), target
