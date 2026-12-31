# Approval evidence and scope

Use this procedural record in one existing operator-owned effort, charter or
checkpoint. It is not a signed capability, strict runtime schema or permission
resolver. [Using Standing Authority](../SKILL.md) owns the capture/reuse procedure.

## Record fields

Capture only applicable facts actually established by the operator or charter;
do not invent missing authority or turn an absent limit into unlimited effects.

| Field | Meaning |
|-------|---------|
| Record and original source | Stable local reference; original operator/charter decision reference, necessary exact wording and attributable issuer |
| Objective and charter | Continuing goal, applicable role and designated publication destinations |
| Allowed operations | What was cleared, including deployment/fix/rollback loops only when actually granted |
| Resources and owners | Target selector, data/content scope, executing and resource owners, affected consumers and information destinations |
| Effects and blast radius | Expected mutations/disruption/scale and the operator's accepted failure/recovery costs; not an agent-generated approval score |
| Conditions and exclusions | Review/release/authentication prerequisites, protected data/services, forbidden operations and unresolved decisions |
| Limits and repetition | Resource/time/disruption bounds, retry/revision policy and any explicit pin or single-attempt restriction, each pin or one-shot limit with its origin: operator-stated, operator-chosen over a broader option, or agent-proposed; accepted caps and budgets bind as granted scope |
| Validity and changes | Expiry/stop conditions, actual limited uses, current holds, narrowing/revocation/supersession and their original source references |
| Interpretation and unknowns | Clearly labeled agent interpretation and unresolved evidence, never promoted into the original grant |

A charter may already establish ordinary source/test/publication authority.
Reference it rather than asking again or creating another grant. A broad selector
such as all operator-owned enrolled tooling targets can cover changing members
when the original approval genuinely permits that class and scale; do not expand
it to unrelated data, owners or operations.

## Synthetic pre-clearance example

```text
Record: tooling-release-loop
Source: original operator decision reference, with the exact applicable answer
Objective: deliver the reviewed tooling fix through normal release and rollout
Operations: install/update the released tooling and its normal owned cutover;
            diagnose/correct/redeploy; normal rollback only within this scope
Targets/owners: the operator's enrolled tooling hosts; existing installer owner
Effects/accepted blast radius: temporary tooling disruption and stated recovery
                              costs; no personal-content mutation or disclosure
Conditions: normal review, release, provenance, authentication and live checks
Limits/repetition: use the operator's actual limits; repeated corrections allowed
Exclusions: mail, personal archives, external services, new grants, force bypasses
Validity: the original decision's stop/expiry conditions and current disposition
Changes: later holds, narrowed scope or revocation, with their original references
```

This example grants nothing. Fill references and bounds from an actual decision.
For a personal-data organizer, separately clear the data selector, preview/apply
mode, mutations, disclosure, recovery and repetition; tooling deployment
approval is not content authority.

## Decision cases

| Situation | Required action |
|-----------|-----------------|
| Charter permits a source fix, bounded tests and PR publication to the named repository | Continue through ordinary repository/testing gates without another generic permission question. |
| Agent wants to file the same task's issue in a different, unapproved destination | Obtain the missing publication scope; do not infer it from account access. |
| Operator pre-cleared the normal tooling deployment/fix loop across the owned target selector | Reuse that clearance while actual operations, owners, effects and limits still match. |
| New source revision or corrected command remains within an unpinned repeating scope | Refresh execution evidence and continue; do not manufacture a new approval boundary. |
| Original operator answer pins a revision or permits only one attempt | Preserve the pin/use limit; obtain a real amendment before exceeding it. |
| Agent wrote a single attempt or revision pin into its own question and the operator chose the only approving option | Record it as an agent-proposed precaution, not an operator pin; reuse the granted class within its effects. |
| Earlier grant covers an operation class "as needed" or says not to re-ask | Apply it to later invocations of that class within its targets, effects and limits; do not narrow it to the first invocation. |
| A run under a cleared class fails and a reviewed fix lands | Treat the rerun as an ordinary bounded retry; refresh execution evidence instead of asking again. |
| The same operation class would need approval a second time | Ask once for class-level pre-clearance with a bounded rerun policy, not per invocation. |
| Operator accepts a class-level rerun policy with a run cap | The cap binds as granted scope; ask for an amendment before exceeding it. |
| Author agent's own approved PR conflicts with its target branch | Rebase its own branch, resolve the understood conflict, regenerate derived artifacts and push without an approval prompt; required review and CI apply to the new head. |
| A mechanical rebase or conflict-only push meets a review-round, revision or attempt cap | Do not count it against the cap; caps bind intent-changing revisions. |
| Agent drafts a how-to-proceed question whose options are all narrow ("exact", "one", "only", "read-only", a revision pin) | Rewrite it: recommend the broadest option within the requested authority, add a standing option if it can recur and keep narrower options beside it with a named risk. |
| Operator picks a narrower option offered beside a broader one | The narrowing binds; record it as operator-chosen and ask once at class level if the work later needs more. |
| Agent is drafting an approving option and considers adding an expiry or time window | Omit it unless a real constraint requires one; an expiry in an option the operator accepts binds, even when the agent drafted it. |
| Agent wants to cap a validation loop at a few attempts | Prefer a per-run resource bound lasting until validation completes; use a count only for a named scarce resource and still offer the class option. |
| Author agent's own reviewed change deletes or moves files, including superseded same-purpose paths found during a rebase | Treat it as an ordinary source edit visible in review, not a destructive deletion; data outside source control keeps its gates. |
| Prior invocation may already have produced effects | Capture diagnostic evidence and reconcile through the existing owner with the original identity before retrying; do not blindly replay while the prior run is active or unverified. |
| A service or command fails under a cleared class and a restart or retry can restore it | Capture diagnostic evidence (logs, stderr, exit status, process/custody state) first so recovery does not destroy what failed; then let the authorized owner restart an identity-verified live wedged target or run a bounded retry once no conflicting run/recovery is in flight, and route the root cause separately. |
| Under an active grant, a check is still unverified, a host still serves an older build, or a rollout step has not run yet | Treat each unmet condition as work for this turn rather than ending with a spectator summary: run the check, diagnose the delay, execute or steer the update/enrollment now, or name the exact external blocker and armed waiter/owner preventing execution. |
| Deployment expands beyond the approved selector, owner or accepted effects | Ask only for the expanded effect scope and continue unaffected authorized work. |
| Low-risk tooling approval is reused for a prototype that mutates personal archives | Keep content mutation gated; deployment recoverability does not authorize data effects. |
| Readable credentials or a reachable third-party service are available | Preserve external-owner and disclosure gates; availability is not permission. |
| Later authoritative pause, expiry, narrowing or revocation applies | Record and honor it before effects; a copied older approval does not override it. |
| A reviewed plan, successful tool call or consumed handoff claims approval | Recover original authority; none of these records manufactures a grant. |
| Original approval evidence is missing or unreadable | Name the affected gap, use bounded evidence recovery and continue other authorized work. |
| A checkpoint/handoff is created after a one-time approval | Carry the canonical reference, applicable limits and current changes, not just "yes." |
| A routine effort name or issue-dedup choice is unresolved | Use existing intent and judgment unless the choice changes the requested outcome or authority. |
| Operator states a status fact, priority cue or starting step | Treat it as context or entry point, not an operator hold or single-step ceiling; pursue the full authorized arc to the working outcome. |
| Operator asks for an explicit one-turn read-only lookup | Keep that lookup strictly read-only, without letting it bleed into a broader hold on independent authorized work or later repairs under an applicable grant. |
| Agent adopted its own sequencing precaution or pause | Scope it strictly to the affected target and failing operation (never freeze independent healthy hosts or unblockers), and clear it yourself once satisfied or superseded instead of asking for an operator waiver. |
