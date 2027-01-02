---
name: driving-modules
description: Drive isolated module agents for updates or blind rebuilds.
---

# Drive a bounded module build

You are the coordinator, not the implementation agent. Obtain the
module ID, reviewed definition, authorized work scope, fresh or
incremental mode and available providers. Use `validating-modules`
before requesting a decision. A dry run describes inputs, writable
paths, provider operations and stops without writing or launching.

## Prepare

- Use the repository's workspace and session owners. For example,
  `agent-worktrees` can supply a cone and `agent-bridge` can address
  a session in a subdirectory. Neither presence nor a sparse directory
  proves isolation. Use supported provider interfaces, not internal
  records. Host policy chooses a capable economical model.
- Verify the actual working directory, dedicated charter, tool access,
  allowed writes and projected input bytes. Exclude history, parent
  instructions unrelated to the task, sibling implementations, private
  controls, credentials and unrestricted host access. Preserve applicable
  safety constraints. If the host cannot enforce this, report
  `isolation_unavailable` **before launch**. Never silently substitute a
  general agent with the caller's conversation.
- For incremental work include that module's previous source, tests and
  optional inert notes. For a fresh build use a new workspace and session
  with none of those, no earlier decision and no prior conversation.
  Preserve the existing candidate. Never delete an implementation to
  simulate a fresh build.

## Two turns

Record the module, input lock and stable request key with the provider
before each handoff. Bind the target through the provider, not a briefing.
Send only the literal text below, without a prefix, hints or suffix.

1. `Project in latest specs from upstream.`

   Wait for the matching terminal result. Verify the
   [decision and lock](../validating-modules/references/lock.md).
   Stop for a challenge, stale inputs, missing decision, permission
   request or unresolved outcome. Surface objections without changing
   the adopted behavior. Confirm no implementation occurred in this turn.

2. `Update implementation and tests to match specs.`

   Continue in the adopted workspace. Verify the terminal result and
   inventory: source, developer tests, optional notes and decision only.
   Hand the unchanged output to `auditing-modules`. Do not execute the
   candidate on the host, patch it, format it or bury fixes in an adapter.

## Recovery

An accepted request is not a completed turn. After disconnect rediscover
the original target, inspect status by key and continue observation.
Never issue a new launch to resolve uncertainty. Retry a proven non-send
within budget; an uncertain retry needs identical identity and content
and a provider guarantee of one effect across duplicates and restart
for the entire window. Otherwise report unknown with owner, deadline
and fallback. Do not release live resources on an unverified outcome.

Let approved development tools provide visible diagnostics. Reuse the
fixed build prompt for corrections, never send a private diagnosis,
hidden answer or algorithm. If success requires more information, amend
the reviewed specification, guidance or public examples and reproject.
Return the disposition, lock, candidate inventory, unresolved concerns
and resource handback. Release owned workspaces through their provider
after delivery or explicit disposition. No author-provenance checks.
