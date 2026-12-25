---
name: backporting-visions
description: >
  Derive or reset a north-star vision from an existing component in two modes:
  (A) Onboarding Superset for a healthy un-envisioned component, or (B)
  Architecture Reset (Backport -> Prune against adopter invariants -> Blind
  Re-Derive with transitional shims) to simplify accreted spaghetti and command
  bloat. Also audits design/service invariant conformance. Composes envisioning
  and planning-efforts.
  Trigger phrases include:
  - 'backport a vision'
  - 'backport visions from reality'
  - 'reverse-engineer a vision'
  - 'derive a vision from what exists'
  - 'prune and redesign from vision'
  - 'audit design/service invariants'
---

# Backporting Visions

A **backport** authors (or repairs) a vision for a subject that **already
exists** — a plugin, service, or tool with real docs and code but no north star,
or one whose vision has fallen behind what was built. It runs the vision engine
*in reverse*: instead of stating intent first and letting reality chase it, you
read reality, **reverse-engineer the intent it embodies**, and write that as a
vision — then *extend* it to lead reality again.

This skill governs one specialization on top of the canonical
[`envisioning`](../envisioning/SKILL.md) flow: the **superset discipline** and the
**design/service-invariant audit**. Everything generic — the schema, the detail
ceiling, deriving the delta, the generativity check, the positive/negative-intent
asymmetry — lives in `envisioning` and its
[`references/visions.md`](../envisioning/references/visions.md). Read the repo's
`visions/README.md` addendum first (organization + linkage), exactly as
`envisioning` requires.

## Two backport modes: Onboarding Superset vs. Architecture Reset (Prune & Redesign)

Choose the mode that matches the subject's health before writing:

### Mode A — Onboarding Backport (healthy component lacking a vision: SUPERSET)

> For a healthy, un-envisioned component, the derived vision **covers everything
> the subject really is** (its embodied, intended capabilities) **and states the
> north-star intent beyond it** — so the vision→reality delta is **additive**.

This follows directly from the positive/negative-intent asymmetry (`envisioning`
§ *Adding, changing, and removing*):

- A **subtractive** (removal) delta exists **only** where the vision **states a
  negative** — a Non-Goal or an explicit "no X" — that reality **violates**.
- **Merely not mentioning** a real capability is **not** a removal order; absence
  is latitude, so an omitted capability is never torn out.

Therefore an onboarding vision is a superset **by construction** when you
(a) **fold back every genuine embodied intent** as a positive Feature/Behavior,
and (b) **state a negative ONLY when you deliberately want that thing removed**.

### Mode B — Simplification / Architecture Reset (*Backport -> Prune -> Blind Re-Derive*)

When an existing component has accumulated patch-on-patch spaghetti, defensive
guards, or bloated command surfaces, forcing a strict superset preserves the
disease. Instead, run the three-step reset loop with the operator:

1. **Backport candidly** what the current code and CLI surface actually embody
   (exposing accidental modes, redundant guards, and scope creep).
2. **Prune & rewrite the vision (`<= 200 lines`)** to state only the clean target
   intent, explicitly placing retired cruft into **Non-Goals** (creating
   deliberate subtractive deltas), checking the result against the adopting
   repo's standing **Invariants** (resolved via its addendum, e.g.
   `docs/INVARIANTS.md` when present), and recording any temporary 1–2-release
   migration shims in its **Compatibility Ledger** (e.g. `docs/COMPATIBILITY.md`
   when present) rather than inside the vision.
3. **Blind re-derive** the simplified module or CLI hierarchy from the pruned
   vision + the adopter's standing invariants + any active transitional
   obligations from its compatibility ledger + public contract tests (gated by a
   KillSwitch GUID where live continuity requires an instant revert path),
   replacing accreted spaghetti cleanly without dropping required migration
   aliases.

## The backport procedure

1. **Gather reality at the intent altitude.** Read the subject's reality docs
   (`docs/`, the plugin README, per-skill `SKILL.md`, config schema) and skim the
   code for behavior the docs miss. You are mining *what it is meant to do and
   guarantee*, not cataloguing lines.

2. **Reverse-engineer embodied intent → sort into three bins.** For each real
   capability/guarantee, decide which bin it lands in (same bins as the
   generativity check, read in reverse):
   - **Embodied intent → FOLD BACK.** A real capability that reflects a
     *deliberate* purpose, shape, guarantee, or user promise. Write it as a
     positive Feature/Behavior at the **detail ceiling** (the shape/guarantee/
     promise, never the wiring). *This is the bulk of a backport.*
   - **North-star-ahead → ADD.** Intent the subject does **not** yet realize but
     should. State it as pure should-be — this is the healthy vision→reality
     delta that will feed build-out efforts.
   - **Spec-level detail → OMIT.** Ports, schemas, exact APIs, file layouts, model
     names, command grammar. These belong to reality docs or a `specifications`
     layer, never the vision (`envisioning` § *Vision vs. specification*).
   - **Incidental cruft → OMIT (do not negate).** Legacy or accidental behavior
     you don't want to bless. **Leave it unmentioned** — absence is latitude and
     will not force its removal. Write a Non-Goal **only** if you *intend* an
     effort to tear it out (a deliberate subtractive choice, made with eyes open).

3. **Reconcile against the design/service invariants.** Run the **invariant
   audit** (next section) *before* finalizing — the repo's cross-cutting invariant
   vision is a design contract the leaf must inherit, and the subject's
   conformance gaps become additive deltas the vision should already imply.

4. **Draft the vision** by filling the schema (`envisioning` § *Create a
   vision*), placed per the addendum's organization. A backport is usually a
   **leaf** under an existing branch — link parent↔child, no orphans.

5. **Run the superset check (the guard).** Before committing, explicitly diff the
   draft against reality in **both** directions:
   - **Negatives vs. reality.** Every Non-Goal / "no X" / "must not" in the draft:
     does reality violate it? If yes, that is a **deliberate subtractive delta** —
     confirm the operator wants that teardown; otherwise it is an *accidental
     scale-back* — delete or restate it. **No unintended negatives survive.**
   - **Reality vs. positives.** Every real, intended capability: is it folded back
     (or intentionally left as latitude)? A silently dropped capability is a
     *stop-requiring* — legal, but verify it was intended, not an oversight.

6. **Validate generativity** (optional but recommended) via the isolated
   derive-and-judge check in `envisioning` § *Validate a vision*. A backport
   should score high on the fold-back bin by construction; a low score points at
   embodied intent you missed.

7. **Carve the additive deltas → issues/effort.** The north-star-ahead items and
   the invariant nonconformances are the **build-out backlog**. Dedup against
   existing trackers first (`envisioning` § *Extend before you regenerate*), then
   file issues that **cite the vision item**, and group them into an effort via
   [`efforts:planning-efforts`](../../../efforts/skills/planning-efforts/SKILL.md). The vision
   itself is never edited to record this cycle.

## The design/service-invariant audit

Most repos carry a **cross-cutting invariant vision** — a branch vision stating
the design/service contracts every component must honor (e.g. this repo's
[`plugin-services`](../../../../visions/plugin-services/README.md): à-la-carte
independence, discoverable/collision-free endpoints, minimal network exposure,
install/adopt boundary, immutable-versioned runtime, version-skew tolerance,
zero-downtime cutover…). A backport reconciles the leaf against it in **two
directions** — the operator's ask that the invariants "guide the vision
appropriately, and that existing plugins conform to them":

### Direction 1 — do the invariants GUIDE the (leaf) vision?

The invariant vision is the **design contract** the leaf inherits. As you draft:

- **Inherit, don't restate.** Where an invariant applies to the subject, the leaf
  either **cites** it (See Also → the invariant vision item) or **restates it in
  the subject's own terms** as a Behavior, so the leaf is a superset that *carries*
  the invariant. Don't silently drop an applicable invariant — an unstated
  invariant can't guide a build-out effort.
- **Fold a blind spot UP, not down.** If the subject embodies a design/service
  guarantee the **invariant vision itself fails to state** (a genuine blind spot
  at the invariant altitude), fold it **up into the invariant (branch) vision** as
  pure should-be — not just into the leaf. Invariants are where cross-cutting
  intent belongs; that is how the audit *improves the guidance* for every sibling.

### Direction 2 — does the subject CONFORM to the invariants?

For each invariant that applies, check the subject's reality and record status.
Produce a compact **conformance table** — invariant × status (conforms / partial /
violates / n-a) × evidence (a reality pointer) × the delta:

- A **violation or partial** is an **additive** delta: a build-out effort that
  brings the subject *into* conformance, filed as an issue citing the invariant
  item. It is **never** a reason to weaken the invariant or the leaf to match a
  lagging reality — that would invert the whole point (make the north star chase
  the code).
- Because the leaf vision **states the invariant** (Direction 1), the
  nonconformance is *already* a vision→reality delta the moment you write the
  vision — the audit just makes it explicit and files it.

Keep the audit output **out of the vision files**: visions and the invariant
vision stay **pure should-be** and never carry a conformance/gap list. The audit
is a review artifact + issues/effort, exactly like any other derived delta.

## Anti-patterns

- ❌ **Unintended scale-back during Mode A onboarding.** Every negative in a
  backport is a deliberate teardown order — confirm subtractive Non-Goals with
  the operator before committing.
- ❌ **Patching accreted spaghetti instead of running Mode B.** When a module has
  accumulated contradictory modes or bloated CLI/guard surfaces, do not enshrine
  the cruft as a superset; prune the vision against the adopter's standing
  invariants, record temporary aliases in its compatibility ledger (if used),
  and re-derive cleanly.
- ❌ **Weakening an invariant (or the leaf) to match a nonconforming plugin.** A
  conformance gap is a build-out delta, not a vision defect. Only a change in
  *intent* edits an invariant.
- ❌ **Inflating the vision with spec-level detail** dredged up from the code
  (ports, schemas, APIs) — keep the detail ceiling.
- ❌ **Recording conformance status inside the vision.** Visions carry no gap
  lists; the audit table lives in the review artifact / tracker.
- ❌ **Filing redundant issues/efforts.** Dedup against existing trackers before
  carving (two levels: no redundant issue, no redundant thing built).

## See also

- [`envisioning`](../envisioning/SKILL.md) — the canonical create/revise/
  derive-the-delta/generativity-check flow this skill specializes; its
  [`references/visions.md`](../envisioning/references/visions.md) is authoritative
  for the schema, the detail ceiling, and the positive/negative-intent asymmetry.
- [`visions-setup`](../visions-setup/SKILL.md) and its
  [vision-adherence-runbook](../visions-setup/references/vision-adherence-runbook.md)
  — wiring the "reconcile every change to the vision" habit, incl. binding
  invariants as design contracts down the guidance chain.
- The efforts plugin's
  [`efforts:planning-efforts`](../../../efforts/skills/planning-efforts/SKILL.md) /
  `efforts-setup` — carve the additive deltas into an effort.
