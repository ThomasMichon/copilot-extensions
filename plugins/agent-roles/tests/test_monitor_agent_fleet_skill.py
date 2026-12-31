"""Static role contracts; these checks do not qualify live steering."""

from __future__ import annotations

import json
import re
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
SKILL = PLUGIN / "skills" / "monitor-agent-fleet"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_monitor_is_discoverable_without_activating_supervision() -> None:
    text = _read(SKILL / "SKILL.md")
    frontmatter = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert frontmatter is not None
    assert f"name: {SKILL.name}\n" in frontmatter.group(1)
    desc_match = re.search(r"^description:\s*(.+)$", frontmatter.group(1), re.M)
    assert desc_match is not None
    description = desc_match.group(1).strip().strip("'\"")
    assert 0 < len(description) <= 1024
    assert len(text[frontmatter.end():].splitlines()) < 500
    assert "fleet-monitor" in description
    assert "Default to one **read-only** sweep" in text
    assert "**messages sent: none**" in text
    assert "does not authorize messages now" in text
    assert "not because Dispatch, Bridge or any one transport is" in text
    assert "Writing or enabling this skill is not installing a" in text
    assert "Static documentation tests do not qualify runtime" in _read(
        SKILL / "assets" / "CHARTER.md"
    )


def test_steering_preserves_current_owner_and_unknown_effects() -> None:
    text = " ".join(_read(SKILL / "references" / "steering.md").split())
    for requirement in (
        "explicit steering scope",
        "later hold, narrowing or revocation",
        "current head session",
        "changed head requires reconciliation",
        "one outstanding steer per key",
        "If persistence fails, do not send",
        "never by blind resend",
        "send another only for materially new evidence",
    ):
        assert requirement in text, requirement
    assert text.index("## Before sending") < text.index("## Sending")
    assert text.index("**Persist first.**") < text.index("## Sending")
    assert "Steer a reviewer's verdict" in text


def test_offline_scenarios_have_distinct_evidence_and_explicit_modes() -> None:
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert "never execute" in scenarios["purpose"]
    cases = scenarios["cases"]
    ids = [case["id"] for case in cases]
    assert cases and len(ids) == len(set(ids))
    for case in cases:
        assert case["mode"] in {
            "read-only", "steering-authorized", "dormant-correction",
            "repair-authorized", "goal-establishment",
        }
        assert case["facts"].strip() and case["expected"].strip()
    assert {case["mode"] for case in cases} == {
        "read-only", "steering-authorized", "dormant-correction",
        "repair-authorized", "goal-establishment",
    }


def test_fabric_reader_preserves_cross_project_roster_scope() -> None:
    text = _read(SKILL / "references" / "fabric-readers.md")
    assert "list-sessions --all-projects --worktree <id> --json" in text
    assert "select its owning project with `-p <project>`" in text


def test_fabric_reader_suppresses_worktrees_provisioning() -> None:
    text = " ".join(_read(SKILL / "references" / "fabric-readers.md").split())
    assert "AGENT_WORKTREES_NO_SELFPROVISION=1" in text
    assert "for every Worktrees invocation, including on the remote host" in text
    assert "refusal or missing runtime as unavailable evidence" in text


def test_fabric_reader_inventories_per_project_without_false_zeroes() -> None:
    text = " ".join(_read(SKILL / "references" / "fabric-readers.md").split())
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    for requirement in (
        "<worktrees-argv> --project <project> fleet --json",
        "covers **only the selected project**",
        "enumerate projects on each target host, never only on the observer",
        "agent-worktrees --project <name> list --json --passive",
        "never starts, recovers, waits for or wakes it, nor renews its scan demand",
        "Do not fall back to a plain or `--cache-only` `list --json`",
        "repos list --strict --json",
        "require `inventory_authority == \"complete\"`",
        "a host-level coverage gap",
        "derived `state == \"active\"`",
        "Do not use lifecycle `status == \"active\"`",
        "`live_rest`, `fact_provenance` and `observed_at`",
        "unobserved, not empty or offline",
        "never as zero active work",
        "Do not sweep with `list-sessions`",
        "Bound the command on the remote side",
    ):
        assert requirement in text, requirement
    assert "list-sessions --all-projects --json" not in text
    assert "execution procedure" not in text
    assert "never a session-history sweep" in skill


def test_watchdog_checks_never_block_and_classify_waits() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    checks = " ".join(_read(SKILL / "references" / "watchdog-checks.md").split())
    patterns = " ".join(_read(
        SKILL / "references" / "misdirection-patterns.md"
    ).split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    for requirement in (
        "**The watchdog never asks a blocking question**",
        "**Classify every wait as required, productive or waste**",
        "A merge is not done when the root needs live behavior",
        "or when a delivered steer stalls past its revisit time",
        "defer loop rules to `review-pull-requests`",
    ):
        assert requirement in skill, requirement
    for requirement in (
        "**The watchdog never asks a blocking question.**",
        "never raises another agent's budget",
        "not its live context window",
        "names no failed parent boundary",
        "Unreadable state is `unknown`, never healthy",
        "ask whether the work is excessive before asking anyone for a larger limit",
        "Never steer an agent to deploy without separate deployment authority",
        "Do not count all waiting as waste",
        "Escalate once, with the evidence, a recommended decision and its default",
        "Never repeat the report unchanged",
        "neither counts toward escalation nor justifies a resend",
        "../../review-pull-requests/references/throughput-and-loops.md",
        "**Actively unblock instead of inventing or preserving agent-authored gates.**",
        "Do not manufacture or enforce pre-publication peer sign-offs",
        "do not promote sub-agent caveats or private session-SQLite notes",
        "Limit automatic withdrawal to verified invented or stale agent-authored waits",
        "preserve explicit operator-set holds (lifted only by operator direction), unresolved prerequisites, and active-edit custody",
    ):
        assert requirement in checks, requirement
    for pattern in (
        "Unbounded question",
        "Self-added prerequisite",
        "Merged treated as done",
        "Handoff rewrites intent",
        "Disproportionate validation",
        "Superseded agent untold",
        "whether the work itself is excessive",
        "Invented peer or interface-acceptance gate",
    ):
        assert pattern in patterns, pattern
    for requirement in (
        "Active and parked cadences",
        "Question revisit time and required default",
        "The monitor asked no blocking question",
    ):
        assert requirement in charter, requirement


def test_dormant_correction_edits_records_only_under_its_own_grant() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    text = " ".join(_read(
        SKILL / "references" / "dormant-correction.md"
    ).split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    steering = " ".join(_read(SKILL / "references" / "steering.md").split())
    patterns = " ".join(_read(
        SKILL / "references" / "misdirection-patterns.md"
    ).split())
    assert "(references/dormant-correction.md)" in skill
    assert "steering never edits a worker's records" in skill
    for requirement in (
        "**records changed: none**",
        "A read-only or steering grant does not authorize record edits; "
        "a correction grant does not authorize messages",
        "they never establish a verdict",
        "Unknown liveness blocks mutation for that target only",
        "A finalized workspace is not a Done objective",
        "it is that owner's subordinate: exclude it",
        "an operator-set marker stays",
        "Report filing and other bookkeeping separately",
        "Do not ask per target",
        "A newly active target is excluded and reported, never interrupted "
        "or messaged",
        "A write without readback is unknown, not done",
        "Never infer a correction from metadata",
        "**recommend retirement**",
        "Only the handoff owner's verified record-only supersede",
        "makes every existing locator resolve to the replacement",
        "An ordinary handoff save is not that operation",
    ):
        assert requirement in text, requirement
    assert text.index("## Clear versus ambiguous") < text.index(
        "## Write safely"
    )
    assert text.index("Recheck liveness through the native owner") < (
        text.index("Write through the owner, then read back")
    )
    for requirement in (
        "| dormant correction",
        "Dormant correction scope (only if explicitly granted; else \"none\")",
        "live-idle, newly active and unknown targets were left unchanged",
    ):
        assert requirement in charter, requirement
    assert "[dormant correction](dormant-correction.md)" in steering
    assert "Over-narrow self-proposed grant" in patterns
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    dormant = {
        case["id"] for case in scenarios["cases"]
        if case["mode"] == "dormant-correction"
    }
    assert {
        "dormant-stale-blocker",
        "dormant-ambiguous-root",
        "dormant-newly-active",
        "dormant-finalized-open-effort",
        "dormant-unavailable-evidence",
        "dormant-stale-baton",
    } <= dormant


def test_parked_questions_are_answered_only_under_answer_scope() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    text = " ".join(_read(SKILL / "references" / "pending-input.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    steering = " ".join(_read(SKILL / "references" / "steering.md").split())
    readers = " ".join(_read(
        SKILL / "references" / "fabric-readers.md"
    ).split())
    assert "(references/pending-input.md)" in skill
    assert "only with recorded source-change and publication authority" in skill
    for requirement in (
        "**turn state alone does not rule out pending input**",
        "a read-only or steering grant does not authorize answers",
        "If persistence fails, do not answer",
        "exact request identifier",
        "never by blind re-answer",
        "**Never inject keystrokes, drive a terminal or impersonate the "
        "operator**",
        "Treat as operator-only",
        "relay it at the scope of the decision class",
        "rewrite options the worker narrowed on its own",
        "is a standing grant for that class until the task completes",
        "An explicitly chosen narrower option, target or limit stays",
        "Ask the worker to record the relayed grant in its own charter",
    ):
        assert requirement in text, requirement
    assert text.index("1. **Recheck.**") < text.index("2. **Persist first.**")
    assert "Answer scope (only if explicitly granted; else \"none\")" in charter
    assert "[parked questions](pending-input.md)" in steering
    assert "Answer the target's permission prompts" in steering
    assert "documented no-ensure switch" in readers
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {"parked-routine-question", "parked-operator-only-question"} <= {
        case["id"] for case in scenarios["cases"]
    }


def test_recurring_watch_re_resolves_roster_each_cycle() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    readers = " ".join(_read(
        SKILL / "references" / "fabric-readers.md"
    ).split())
    for requirement in (
        "**re-resolves its roster at the start of every cycle**",
        "Retire one removed from the manifest, keeping its history",
        "Keep a declared but unready machine as a coverage gap",
        "Readiness failures never authorize provisioning, connecting or "
        "repairing a venue",
        "Each cycle begins with the roster refresh above.",
        "check both committed source revisions",
        "re-read the skill or adapter in full on initial assignment, when "
        "missing from context, or when its committed revision changed",
        "The supervisory note holds only tactical, per-target state",
    ):
        assert requirement in skill, requirement
    assert skill.index("re-resolves its roster") < skill.index(
        "## 3. Analyze history"
    )
    assert "Roster source: <fixed list | re-resolved each cycle" in charter
    assert "machines added, retired or kept as gaps" in charter
    assert "do not reuse an earlier cycle's readiness" in readers
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert "recurring-roster-refresh" in {
        case["id"] for case in scenarios["cases"]
    }


def test_enforced_goals_require_evidence_and_scope_g5_to_recurring() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    for requirement in (
        "## Enforced goals",
        "**A sweep report that lacks evidence for an applicable goal is "
        "incomplete**",
        "reported against G1-G4 and G6 only",
        "**G5 applies only to a recorded recurring assignment**",
        "**a fleet that stays on-charter without a monitor**",
        "**never self-declare an open-ended assignment done**",
        "never widen the charter's mode, steering, answer, repair or "
        "source-change authority",
    ):
        assert requirement in skill, requirement
    for goal in ("| G1 |", "| G2 |", "| G3 |", "| G4 |", "| G5 |", "| G6 |"):
        assert goal in skill, goal
    assert skill.index("## Enforced goals") < skill.index(
        "## 1. Establish the charter"
    )
    for requirement in (
        "Confidence cadence:",
        "Healthy sweeps to relax:",
        "Any waste finding returns to the confidence cadence",
        "A coverage gap or unknown target earns no healthy-sweep credit",
        "a missing goal marks the sweep incomplete",
    ):
        assert requirement in charter, requirement
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "finite-request-goal-evidence", "recurring-confidence-cadence",
    } <= {case["id"] for case in scenarios["cases"]}


def test_self_improvement_loop_routes_learnings_by_owner() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    loop = " ".join(_read(SKILL / "references" / "self-improvement.md").split())
    template = _read(SKILL / "assets" / "WEAK-POINTS.md")
    assert "(references/self-improvement.md)" in skill
    assert "(assets/WEAK-POINTS.md)" in skill
    for requirement in (
        "## Improve the fleet, not just the agent (G3)",
        "## Improve this monitor (G4)",
        "**Capture in the ledger first.**",
        "Never stop a sweep to edit guidance or open a change",
        "**Fold at sweep end.**",
        "**Ride one rolling change.**",
        "as a batched, anonymized change",
        "needs recorded source-change and publication authority",
        "A reader that starts, resumes or repairs a service is never the fix",
    ):
        assert requirement in loop, requirement
    assert "**The consuming repository owns its filled-in catalogue**" in (
        template
    )
    for section in (
        "## Agent guidance weak points",
        "## Monitor blind spots",
        "## Reader discovery log",
    ):
        assert section in template, section


def test_thread_register_organizes_operator_messages() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    register = " ".join(_read(SKILL / "references" / "thread-register.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    assert "(references/thread-register.md)" in skill
    assert "Thread register:" in charter
    for column in (
        "| ID |",
        "| Kind |",
        "| Origin |",
        "| Owner |",
        "| Status |",
        "| Next check |",
        "| Exit criterion |",
    ):
        assert column in register, column
    for requirement in (
        "| One-shot |",
        "| Charter |",
        "| Steer-followup |",
        "| Side-quest |",
        "the monitor does not do the side-quest itself",
        "**Walk due threads first.**",
        "**Name the threads that moved.**",
        "A thread closes only when its recorded exit criterion is observed",
        "**Weak points go to the self-improvement thread.**",
        "It grants no authority",
    ):
        assert requirement in register, requirement


def test_failure_does_not_finish_the_turn_and_probes_name_credentials() -> None:
    patterns = " ".join(
        _read(SKILL / "references" / "misdirection-patterns.md").split()
    )
    checks = " ".join(_read(SKILL / "references" / "watchdog-checks.md").split())
    loop = " ".join(_read(SKILL / "references" / "self-improvement.md").split())
    assert "| Reported failure ends the turn |" in patterns
    assert "a reported failure does not finish the turn" in checks
    assert "| Turn end after failure |" in checks
    assert "names the exact credential reference" in loop


def test_fleet_run_learnings_keep_reads_passive_and_receipts_exact() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    readers = " ".join(_read(SKILL / "references" / "fabric-readers.md").split())
    steering = " ".join(_read(SKILL / "references" / "steering.md").split())
    checks = " ".join(_read(SKILL / "references" / "watchdog-checks.md").split())
    assert "`AGENT_BRIDGE_NO_ENSURE=1`" in readers
    assert "A reader run without the switch is not read-only" in readers
    assert "read the bound topology manifest by its explicit path" in readers
    assert "not stopped or complete" in readers
    assert "never selects an alternate steering recipient" in readers
    for requirement in (
        "the original body file",
        "including any trailing newline",
        "not that delivery failed; correct the binding, never resend",
        "not that the requested action ran",
        "record the stage and observation time, reobserve, never replay",
    ):
        assert requirement in steering, requirement
    for requirement in (
        "Hold work to the original acceptance gate, not a stricter one",
        "does not prove a wedged process",
        "Do not rerun an unavailable question reader",
        "can name a constituent model while the selected model is unchanged",
    ):
        assert requirement in checks, requirement
    assert "Model requirement:" in charter
    assert "Adaptive cadence:" in charter
    assert "replacing the one owned schedule" in skill
    assert "never run two" in skill
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    cases_by_id = {case["id"]: case for case in scenarios["cases"]}
    assert {
        "receipt-binding-conflict-not-failure",
        "constituent-model-notice",
        "adaptive-cadence-single-schedule",
    } <= set(cases_by_id)
    cadence_expected = cases_by_id["adaptive-cadence-single-schedule"]["expected"]
    assert "Create one active-cadence schedule first, then immediately stop the parked schedule" in cadence_expected


def test_repair_is_graduated_delegated_and_separately_granted() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    text = " ".join(_read(SKILL / "references" / "repair-escalation.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    steering = " ".join(_read(SKILL / "references" / "steering.md").split())
    assert "(references/repair-escalation.md)" in skill
    assert "only a repair scope authorizes repair" in skill
    for requirement in (
        "**repairs applied: none**",
        "A read-only, steering, answer or dormant-correction grant does not "
        "authorize repair",
        "Climb one rung at a time",
        "Capture evidence before any mutation",
        "Wait at least one reobservation interval between rungs",
        "A command that self-heals, resumes or restarts is not a diagnostic",
        "Resume it; never reseed it",
        "requires the grant to name that service",
        "Never skip to a higher rung",
        "Those records are the evidence",
        "A delegate never messages, steers or answers the target",
        "so that two delegates never repair the same shared service",
        "A delegate inherits no more authority than the current rung",
        "A repair grant authorizes no message",
        "Missing recipient history does not prove non-delivery",
        "the original key and the identical request",
        "follows [pending input](pending-input.md)",
        "Never resend under a new key",
    ):
        assert requirement in text, requirement
    for rung in ("R0 Observe", "R1 Diagnose directly", "R2 Doctor records",
                 "R3 Recover transport or session", "R4 Disruptive"):
        assert rung in text, rung
    assert text.index("## Classify the blocker first") < text.index(
        "## The ladder"
    )
    for requirement in (
        "Repair scope (only if explicitly granted; else \"none\"",
        "Rung ceiling:",
        "Host-shared services:",
        "| repair",
    ):
        assert requirement in charter, requirement
    assert "[graduated repair](repair-escalation.md)" in steering
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "repair-undelivered-transport",
        "repair-identity-fault-ceiling",
        "repair-without-grant",
    } <= {case["id"] for case in scenarios["cases"]}


def test_agent_charters_drive_resolution_with_light_touch() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    text = " ".join(_read(SKILL / "references" / "agent-charters.md").split())
    template = _read(SKILL / "assets" / "AGENT-CHARTER.md")
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    assert "(references/agent-charters.md)" in skill
    assert "**Handle exploratory agents with a light touch**" in skill
    assert "Once an agent is set to work with a goal, actively drive it and stay on its case" in skill
    assert "set its goal with the operator first" in skill
    for requirement in (
        "**The agent's own charter is authoritative; the monitor's copy is a "
        "summary.**",
        "Never overwrite a live agent's record",
        "**charter backfill**",
        "not the reverse",
        "Waiting on the operator is a required wait, not waste",
        "treat the agent as exploratory",
        "**set to work with a goal**",
        "The monitor never finalizes, abandons or retires a worker itself",
        "with one narrow lifecycle exception: verified merged worktrees with zero open follow-ups",
        "Changing the root objective still requires its operator",
        "Never steer it toward completion",
        "Never push a premature finalization",
        "## Report churn",
    ):
        assert requirement in text, requirement
    for kind in ("**Completion**", "**Standing**", "**Exploratory**"):
        assert kind in text, kind
    for field in ("Kind: completion | standing | exploratory",
                  "Finalization criterion:", "Agent's own charter:",
                  "Divergence:"):
        assert field in template, field
    assert "Agent charter maintenance" in charter
    assert "exploratory targets received no completion pressure" in charter
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "exploratory-light-touch",
        "completion-finish-line",
        "standing-charter-no-completion-push",
        "charter-backfill-and-rework",
    } <= {case["id"] for case in scenarios["cases"]}

def test_goal_establishment_is_standing_but_bounded() -> None:
    skill = " ".join(_read(SKILL / "SKILL.md").split())
    text = " ".join(_read(SKILL / "references" / "agent-charters.md").split())
    steering = " ".join(_read(SKILL / "references" / "steering.md").split())
    charter = " ".join(_read(SKILL / "assets" / "CHARTER.md").split())
    template = _read(SKILL / "assets" / "AGENT-CHARTER.md")
    patterns = _read(SKILL / "references" / "misdirection-patterns.md")
    assert "**Goal establishment is role-inherent.**" in skill
    assert "**Drive by outcome goals, not activity.**" in skill
    assert "never the current activity" in skill
    for requirement in (
        "## Drive by outcome goals, not activity",
        "## Standing goal-establishment authority",
        "**equivalent supervisory agent**",
        "It needs no separate steering grant for them",
        "wins over every other source",
        "it is never operator authority and never widens what the agent may do",
        "keeps **messages sent: none**",
        "An all-work hold or a recorded exclusion still means no message",
        "never changes an operator-defined root",
        "never edits a live agent's charter",
        "Do not send a second goal steer on the same evidence",
        "still need the charter's steering scope",
    ):
        assert requirement in text, requirement
    assert "standing goal-establishment authority" in steering
    assert "If persistence fails, do not send" in steering
    assert "Operator-goal register:" in charter
    assert "Goal establishment: <standing (role-inherent default)" in charter
    assert "no operator-defined goal was paraphrased" in charter
    for field in ("Root source:", "Alignment:", "Projected progress:"):
        assert field in template, field
    assert "| Activity mistaken for goal |" in patterns
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    cases = {case["id"]: case for case in scenarios["cases"]}
    assert "messages sent: none" in cases["goal-steer-read-only-sweep"]["expected"]
    assert {
        "activity-shaped-root-goal-steer",
        "goal-steer-disputed-draft",
    } <= set(cases)

def test_relentless_drive_posture_is_opt_in_and_bounded() -> None:
    def norm(*parts: str) -> str:
        return " ".join(_read(SKILL.joinpath(*parts)).split())

    skill = norm("SKILL.md")
    charter = norm("assets", "CHARTER.md")
    watchdog = norm("references", "watchdog-checks.md")
    pending = norm("references", "pending-input.md")
    repair = norm("references", "repair-escalation.md")
    dormant = norm("references", "dormant-correction.md")
    assert "**Drive posture is opt-in.**" in skill
    assert "Drive posture: <conservative (default) | relentless" in charter
    assert "Head reactivation: <none (default)" in charter
    for requirement in (
        "A hold is kept only with a recorded reason: clear resource contention, "
        "or lifting it would worsen a known issue or outage.",
        "Record who lifted which hold, when and the source.",
        "It never widens authority.",
        "the monitor never lifts an operator-set hold itself",
    ):
        assert requirement in watchdog, requirement
    for requirement in (
        "The grant widens which offered option the monitor picks, not whose authority",
        "re-capture the same form and the same request identifier or cursor",
        "Never pick an option that deploys, bypasses review or CI, deletes, "
        "elevates, changes credentials, reboots, changes network or system "
        "configuration, restarts all agents, or replays an operation with an "
        "unknown outcome.",
        "Permission and approval prompts stay operator-only, even under this scope.",
        "A question whose authority boundary or intent cannot be established stays "
        "unclear and operator-only",
    ):
        assert requirement in pending, requirement
    assert "## Every blocker has an owner" in repair
    assert "consuming harness's own issue tracker" in repair
    for requirement in (
        "Dormant correction itself never reactivates a target.",
        "Never start a new session, reseed it or replace the head.",
        "Launch from an interactive logon on Windows.",
        "**Verify the pane stays live.**",
        "**Relay the goal once.**",
        "report the proposed relay without sending it",
    ):
        assert requirement in dormant, requirement
    assert "Never finalize, abandon, reset, resume, start or message the target" in dormant
    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "conservative-default-posture",
        "relentless-unjustified-hold",
        "relentless-goal-advancing-answer",
        "relentless-excluded-option",
        "relentless-unowned-blocker",
        "reactivation-interactive-logon",
    } <= {case["id"] for case in scenarios["cases"]}


def test_each_fleet_effect_has_one_owner() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill = flat(SKILL / "SKILL.md")
    assert "(references/fleet-register.md)" in _read(SKILL / "SKILL.md")
    register = flat(SKILL / "references" / "fleet-register.md")
    for term in ("stopped for maintenance", "assignment map", "dispatcher"):
        assert term in register
    for term in ("Assign", "Run", "Transfer", "Close"):
        assert term in skill
    dormant = flat(SKILL / "references" / "dormant-correction.md")
    assert "This is R3" in dormant and "R4" in dormant
    topology = flat(PLUGIN / "skills" / "managing-agent-topology" / "SKILL.md")
    assert "never stops, restarts or recovers worktrees or agents" in topology
    readme = flat(PLUGIN / "README.md")
    assert "Each effect has exactly one owner" in readme
    assert "recovery of sessions after a disruption" not in readme


def test_r4_successor_and_standing_recovery_respect_monitor_gates() -> None:
    def flat(path: Path) -> str:
        return " ".join(path.read_text(encoding="utf-8").split())

    rules = flat(SKILL / "references" / "repair-escalation.md").split(
        "## Recovery rules", 1
    )[1].split("## ", 1)[0]
    r3, r4 = rules.split("**R3 same-session resume**", 1)[1].split(
        "**R4 seeded successor**", 1
    )
    assert "--resume <original-id>" in r3
    general = rules.split("**R3 same-session resume**", 1)[0]
    assert "Confirm absence" not in general
    for term in ("Repair of a live target", "verified process",
                 "Resume or successor admission", "conflicting execution"):
        assert term in general
    for term in ("predecessor lineage", "authoritative native head",
                 "never moves an existing active head"):
        assert term in r4
    assert "authoritative native head" in flat(SKILL / "SKILL.md")
    standing = flat(PLUGIN.parent / "agent-dispatch" / "docs" / "standing-charters.md")
    section = standing.split("### Recovery under agent-roles", 1)[1].split("## ", 1)[0]
    for term in ("host-ready", "recovery-revoke", "already admitted",
                 "original Bridge operation"):
        assert term in section

def test_fleet_targets_worktrees_with_path_to_finalization() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill_raw = _read(SKILL / "SKILL.md")
    assert "(references/path-to-finalization.md)" in skill_raw
    text = flat(SKILL / "references" / "path-to-finalization.md")
    for term in (
        "Machines are a discovery aid, never a filter",
        "`unobserved`",
        "in service of another worktree",
        "other harness repositories",
        "**Complete.**",
        "**Park.**",
        "releases its claim on the effort",
        "open issue",
        "every target reads FINAL or ACTIVE",
        "Keep every agent active",
        "never finalizes, abandons or edits another owner's records",
        "Only an indefinite charter is exempt",
        "The monitor does not interfere with exploration",
        "establish a goal with the operator",
    ):
        assert term in text, term
    assert "with an established goal" not in " ".join(skill_raw.split())
    register = flat(SKILL / "references" / "fleet-register.md")
    assert "Path to finalization" in register and "`unobserved`" in register
    charter = flat(SKILL / "assets" / "CHARTER.md")
    assert "Done state:" in charter and "Dormant resume order:" in charter


def test_hub_and_spoke_g5_split_and_structured_ledger() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill = flat(SKILL / "SKILL.md")
    ref = flat(SKILL / "references" / "hub-and-spoke-ledger.md")
    charter = flat(SKILL / "assets" / "CHARTER.md")
    readme = flat(PLUGIN / "README.md")

    assert "(references/hub-and-spoke-ledger.md)" in _read(SKILL / "SKILL.md")
    assert "hub-and-spoke" in skill
    assert "never absorbing direct coding or finite multi-PR campaign execution" in skill
    assert "lazy-load specialized references" in skill
    assert "delta-only" in skill
    assert "G5a (Observed Health)" in skill
    assert "G5b (Coverage Debt)" in skill
    assert "under 2 KB" in skill

    for term in (
        "Delta Sweep Collector",
        "Target Analyst / Ramp-Up",
        "Topology / Dispatch Planner",
        "Hygiene / Self-Improvement Worker",
        "never absorbs direct coding or finite multi-PR campaign execution",
        "Evaluate watchdog triggers before taking the delta-only fast path",
        "G5a — Observed Health",
        "G5b — Coverage Debt",
        "`worktrees`",
        "`grants_holds`",
        "`threads`",
        "`steers`",
        "`sweeps`",
        "`charter`",
        "< 2 KB",
        "< 15 KB",
    ):
        assert term in ref, term

    for field in ("G5a/G5b split:", "Paused venues:", "Coordinator topology:", "Structured ledger:"):
        assert field in charter, field
    assert "G5a health is evaluated over all reachable, in-scope targets" in charter
    assert "hub-and-spoke front-door" in readme

    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "hub-and-spoke-campaign-delegation",
        "g5a-g5b-observed-health-cadence",
        "delta-only-steady-state-sweep",
        "unchanged-snapshot-watchdog-trigger",
    } <= {case["id"] for case in scenarios["cases"]}


def test_round_robin_throughput_vision_triage_and_model_enforcement() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill_raw = _read(SKILL / "SKILL.md")
    skill = flat(SKILL / "SKILL.md")
    ref = flat(SKILL / "references" / "round-robin-throughput.md")
    charter = flat(SKILL / "assets" / "CHARTER.md")
    path_ref = flat(SKILL / "references" / "path-to-finalization.md")
    dormant = flat(SKILL / "references" / "dormant-correction.md")
    readme = flat(PLUGIN / "README.md")

    assert "(references/round-robin-throughput.md)" in skill_raw
    assert "round-robin-throughput.md" in skill
    assert "triage older dormant worktrees against current committed visions" in skill
    assert "launch-time CLI overrides on resumed sessions" in skill

    for term in (
        "Bounded round-robin slot rotation",
        "standing specialists",
        "rotating worktree slots",
        "milestone-bounded slices",
        "ahead == 0",
        "dirty == 0",
        "Never force-kill an active turn or discard uncommitted work",
        "Fast-park blocked rotations",
        "Never reactivate an older or long-dormant worktree blindly",
        "`triage_status`",
        "`unreviewed`",
        "`aligned`",
        "`parked-resteer`",
        "`parked-superseded`",
        "`parked-closeout`",
        "Five-step closeout for counter-course worktrees",
        "Never abandon a shared active effort still owned by live peers",
        "Close solely-owned tracking issues",
        "Cleanly reset the working branch",
        "Finalize and cycle out",
        "Enforce at launch time",
        "Upgrade live legacy sessions non-disruptively",
        "selected model and reasoning effort of every running session",
        "already on the required model but running at a lower effort level",
        "grants no automatic effect authority",
    ):
        assert term in ref, term

    for field in (
        "Round-robin throughput:",
        "Vision-alignment triage gate:",
        "worktrees.triage_status",
        "enforce at launch time with explicit CLI override flags on resumed sessions",
    ):
        assert field in charter, field

    assert "round-robin-throughput.md" in path_ref
    assert "round-robin-throughput.md" in dormant
    assert dormant.index("Pre-reactivation vision triage") < dormant.index(
        "Resume the same session."
    )
    assert "triage legacy dormant worktrees against current visions" in readme

    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "round-robin-cycle-out-and-rotate",
        "legacy-worktree-counter-course-triage",
        "reactivation-legacy-model-override",
    } <= {case["id"] for case in scenarios["cases"]}


def test_standing_charter_round_robin_cycle_exit_stash_digest_and_steering() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill = flat(SKILL / "SKILL.md")
    charter = flat(SKILL / "assets" / "CHARTER.md")
    rr = flat(SKILL / "references" / "round-robin-throughput.md")
    hub = flat(SKILL / "references" / "hub-and-spoke-ledger.md")
    path_ref = flat(SKILL / "references" / "path-to-finalization.md")
    steering = flat(SKILL / "references" / "steering.md")

    # 1. Continuous automatic round-robin woven into recurring cycle.
    assert "continuous automatic round-robin as a standing recurring-cycle step" in skill
    assert "recurring-cycle round-robin slot pass each tick" in skill
    assert "Continuous recurring-cycle round-robin pass" in rr
    assert "Execute the continuous round-robin rotation pass (when granted)." in hub
    assert "continuous automatic recurring-cycle step on every tick" in charter

    # 2. Controlled /exit cycle-out of idle merged/waiting heads & retirement of burst ACP sessions.
    for doc in (skill, charter, rr, hub, path_ref):
        assert "/exit" in doc, doc
        assert "ACP" in doc, doc
        assert "required_wait" in doc, doc
    assert "Headed CLI milestone or waiting cycle-out:" in rr
    assert "whether or not an external gate remains" in rr
    assert "Finished headless burst/triage ACP sessions:" in rr
    assert "independently of headed milestone PRs or external gates" in rr

    # 3. Hidden git stash list (clone-wide, scoped to attributable WIP) & claimed child-worktree WIP preservation check.
    for doc in (rr, path_ref, charter):
        assert "git stash list" in doc, doc
        assert "claimed child worktrees" in doc, doc
    for doc in (rr, path_ref):
        assert "clone-wide" in doc, doc
        assert "unrelated owners' entries untouched" in doc or "unrelated owners' stash entries untouched" in doc, doc
    assert "Pre-closeout WIP preservation check:" in path_ref
    assert "silently discarded on finalize" in path_ref
    assert "silently discarded on reset or finalize" in rr

    # 4. Tick digest, cheap-tick discipline, and configurable context rollover ceiling.
    for doc in (skill, charter):
        assert "fleet_steward_ledger.py tick digest" in doc, doc
        assert "cross-timezone/same-second deltas" in doc, doc
        assert "--full" in doc, doc
        assert "~60%" in doc, doc
        assert "bounded cheaper sub-agents" in doc, doc
    assert "Tick digest:" in charter
    assert "Context rollover ceiling:" in charter
    assert "context rollover ceiling" in hub

    # 5. Done state reconciled with bounded round-robin concurrency.
    for doc in (skill, charter, path_ref):
        assert "bounded round-robin grant" in doc, doc
        assert "configured concurrency band" in doc, doc
        assert "host capacity or RAM" in doc, doc

    # 6. Ledger-persisted deduplicated steering alignment & read-only fallback.
    assert "fleet_steward_ledger.py steer record" in skill
    assert "steer update" in skill
    assert "at most one open steer per target and `issue_key`" in skill
    assert "neither an explicit steering scope nor standing goal-establishment authority" in skill
    assert "fleet_steward_ledger.py steer record" in steering
    assert "fleet_steward_ledger.py steer update" in steering
    assert "**messages sent: none**" in steering

    scenarios = json.loads(_read(SKILL / "assets" / "scenarios.json"))
    assert {
        "round-robin-exit-idle-waiting-and-retire-acp",
        "pre-closeout-hidden-stash-and-child-wip",
        "cheap-tick-digest-and-context-rollover",
    } <= {case["id"] for case in scenarios["cases"]}


def test_verified_merged_worktree_native_finalization_and_removal_guidance() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill = flat(SKILL / "SKILL.md")
    rr = flat(SKILL / "references" / "round-robin-throughput.md")
    hub = flat(SKILL / "references" / "hub-and-spoke-ledger.md")
    charter = flat(SKILL / "assets" / "CHARTER.md")
    path_ref = flat(SKILL / "references" / "path-to-finalization.md")
    agent_charters = flat(SKILL / "references" / "agent-charters.md")
    worktree_skill = flat(
        PLUGIN.parent / "agent-worktrees" / "skills" / "worktree" / "SKILL.md"
    )

    for name, doc in (
        ("SKILL.md", skill),
        ("round-robin-throughput.md", rr),
        ("hub-and-spoke-ledger.md", hub),
        ("CHARTER.md", charter),
        ("path-to-finalization.md", path_ref),
        ("agent-charters.md", agent_charters),
        ("worktree/SKILL.md", worktree_skill),
    ):
        lower = doc.lower()
        assert "verified merged worktrees with zero open follow-ups" in lower, name
        assert "native, non-forced" in lower, name
        assert "without a separate operator approval" in lower, name
        assert "claims" in lower, name
        assert "pairs" in lower, name
        assert "history/artifacts" in lower, name
        assert "liveness" in lower, name
        assert "retention" in lower, name
        assert "exact cleanup scope" in lower, name
        assert "explicit" in lower and "hold" in lower, name

    for name, doc in (
        ("SKILL.md", skill),
        ("round-robin-throughput.md", rr),
        ("hub-and-spoke-ledger.md", hub),
        ("CHARTER.md", charter),
        ("path-to-finalization.md", path_ref),
        ("agent-charters.md", agent_charters),
    ):
        lower = doc.lower()
        assert "unmerged" in lower and "uncertain" in lower, name
        assert "unused" in lower and "conversation-only" in lower, name
    assert "git stash list" in worktree_skill
    assert "claimed child worktrees" in worktree_skill
    assert "unrelated owners' stashes untouched" in worktree_skill
    assert "agent-worktrees finalize --worktree-id <full-id>" in worktree_skill
    assert "agent-worktrees cleanup --worktree-id <full-id> --json" in worktree_skill
    assert (
        "agent-worktrees cleanup --worktree-id <harness-id> --paired --json"
        in worktree_skill
    )
    assert "--include-unused" in worktree_skill
    assert "--include-conversations" in worktree_skill
    assert "--force" in worktree_skill


def test_alive_vs_busy_core_ownership_and_direct_prompt_read_protocol() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    skill = flat(SKILL / "SKILL.md")
    readers = flat(SKILL / "references" / "fabric-readers.md")
    steering = flat(SKILL / "references" / "steering.md")
    ledger_ref = flat(SKILL / "references" / "hub-and-spoke-ledger.md")

    for term in (
        "Alive is not busy; read fresh state from core services.",
        "Require current core-service liveness evidence separately from busy/idle turn state",
        "Prompt directly and read responses directly — no ping-backs.",
    ):
        assert term in skill, term

    for term in (
        "fleet caches retain dormant/finalized rows and Worktrees retains failed mux panes",
        "Require current core-service liveness evidence separately from busy/idle turn state",
        "inspect the mux pane read-only for final status",
        "Core-service ownership of runtime state:",
        "Do not build parallel runtime state machines in `fleet-steward-ledger` or consumer adapters",
    ):
        assert term in readers, term

    for term in (
        "Direct prompt-and-read protocol (no worker ping-backs required).",
        "read its user-oriented responses directly through the selected messaging owner (Bridge `result` / `read` for Bridge-backed targets, or native response/history access otherwise)",
        "Inspect live turn state / mux status when `last_activity_at` does not advance",
    ):
        assert term in steering, term

    for term in (
        "The ledger tracks steward prose; core services own fresh runtime state.",
        "All idle, turn, live, status, and mux readings come fresh from `agent-worktrees` and `agent-bridge`",
        "requiring current core-service liveness evidence separately from busy state",
        "Consumer adapters should carry only assertiveness overrides",
    ):
        assert term in ledger_ref, term


def test_per_session_mux_targeting_requires_explicit_session_name() -> None:
    def flat(path: Path) -> str:
        return " ".join(_read(path).split())

    rr = flat(SKILL / "references" / "round-robin-throughput.md")
    readers = flat(SKILL / "references" / "fabric-readers.md")

    for term in (
        "Safe mux targeting (never pass bare `-t %N` to per-session mux servers such as Windows `psmux`)",
        "one independent server per session where every session's first pane is `%1`",
        "Always pass the explicit session target (`-t <mux_session>`, e.g. `-t wt-<worktree-id>`)",
        "assert `<target_session> != <caller_session>` before any `send-keys` `/exit`",
        "never pass a bare session-unqualified `-t %N` to `psmux`",
    ):
        assert term in rr, term

    for term in (
        "When targeting a per-session mux such as Windows `psmux`",
        "always pass the explicit session name (`-t <mux_session>`) rather than a bare pane ID (`-t %N`",
    ):
        assert term in readers, term




