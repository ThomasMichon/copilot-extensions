# Reach-first guidance audit

[Effort](../README.md) · Source snapshot `90e92617da` · 2026-12-17

## What to borrow

[Freehand](https://github.com/microsoft/FreeHand) exposes a small description
of the runtime, control over context and feedback on time and cost. The
[paper](https://arxiv.org/abs/2612.02442v2) reports a reversal on weaker
models. A shell alone did not explain the results. Borrow the freedom to
choose strategy, not a universal tool count, a token target or the
[execution permissions](https://github.com/microsoft/FreeHand/blob/main/docs/security.md).
Keep independent safety, trust, deadlines, user choices and review gates.

## What must still be reachable

| Dimension | Representative route | Before claiming native replacement |
|---|---|---|
| Multi-repo | `agent-worktrees related list` and `related resolve` | Resolve a delegated repo and its editing class, not just open a directory. |
| Multi-machine | `agent-worktrees get execution-identity`; `agent-bridge list --fleet --json` | Distinguish local configuration from partial live coverage and verify the target result. |
| Multi-agent | `agent-bridge send` versus `agent-dispatch card show` | Interrupt and resume; distinguish a delivered message from an accepted task and verified outcome. |
| Multi-harness | `agent-worktrees state-root --pair --json` and `binding-knowledge` | Switch harnesses without reusing the previous writable state home, policy or actor. |
| Multi-surface | `agent-remote-driver --support-json` and the hosting provider | Reattach from another supported surface without duplicating execution or losing custody. |

Test the combined path too: resolve a related repo from another harness,
delegate to the right venue, reconnect through another surface and verify
one result. A protocol handshake cannot establish this. These are acceptance
scenarios, not assertions of AHP support or live trial results.

## Session copies: count producers, not files on disk

Of 25 marketplace plugins, 15 rules point to session guidance. Only
`agent-worktrees` declares a nonempty `sessionStart` command in the shipped
hook files. Its `scripts/hook_client.py` publishes its own record and calls
`session_catalog_consolidator.py` and `session_dynamic_guidance.py`. Count
nonempty arrays, not files named `hooks.json` or dormant wrapper scripts.
Eligibility depends on selection, trust, context and launch ownership.

| Group | Default path and decision |
|---|---|
| Seven static catalogs: Bridge, Containers, Logger, Machines, MCP, Pull Requests, Vault | PATH-first already skips the individual Markdown files. Keep the command and purpose in the rule. Rollback mode can still write the files. Forwarders, ownership receipts and the consolidated command index are separate outputs, not seven savings to claim again. |
| Worktrees | Query project, worktree, execution identity, related repos, state home and configured PR profile when needed. Keep launch identity, ownership fences and selected binding until machine readers migrate. `extensions/agent-worktrees/worktree-changed.mjs` parses the catalog and validates the selected binding. A same-named executable is not that proof. |
| Seven dynamic sibling candidates | See below. The first three are cache-eligible; four bypass that outer cache. A cache hit can still write a session file. No sibling pass in explicit installation context. |
| Other ten plugins | No pointer in this census. Do not add one merely for symmetry. `agent-roles` includes a selected-session evidence reader, not a producer. |

### Dynamic siblings

| Owner | Actual contribution beyond command discovery | Smaller path and remaining condition |
|---|---|---|
| `agent-codespaces` | Delegated repository map | Derive from `agent-worktrees related list --json --require-managed` and resolve the selected repo before editing. Preserve delegate and venue details and the unmanaged case. |
| `agent-ssh` | Configured mesh snapshot | `agent-ssh mesh-status` for topology; compare `session-snapshot --guidance` for exact selection. Require a no-provision, no-network path and retain unavailable versus empty. |
| `agent-index` | Opt-in, sources and trust domains | The payload's `scripts/emit_scope_binding.py --cwd` is a query seam. Preserve the disabled case without installing or starting anything. Migrate the catalog-dependent search skill before dropping the binding. |
| `agent-dispatch` | Opt-in focus reminder, not current tasks | Put wording in the skill; keep the repository opt-in and applicability check. `worktree-status` and `focus --list` give live evidence, not proof the reminder was enabled. |
| `ai-attribution` | Effective publication policy and signature profile | Resolve at draft time through the policy owner. Preserve conservative defaults, actor and audience rules, invalidation and approval of the actual draft. Do not substitute a generic signature. |
| `budget-guidance` | Inert launch-time budget cue | Use `budget-guidance status --json` for current posture under equivalent reader restrictions. It cannot reconstruct historical launch evidence. Preserve unavailable states and avoid implicit provider calls. |
| `context-handoff` | `--own-only` continuity instructions and version | First static duplicate to retire. Keep the rule and skill, not generated prose. Do not remove actual transfer records, recovery fallback, consent or the distinction between native rollover and new ownership. |

**Conclusion:** no need for new static instruction projection. Of the seven
dynamic sibling paths, one repeats policy, three summarize configuration,
and three need conditional or point-in-time semantics. None of those classes
justifies mandatory reading of every file. This is not proof that seven
writers can be deleted together. Preserve launch-only evidence for audit
readers, including `agent-roles`' selected-session inspection. Do not replace
fan-out at startup with a rule that always runs every CLI.

For a cutover compare owner output with the old record on the same fixture:
enabled, disabled, missing, stale, untrusted, resumed and stripped-PATH.
Change a source after launch; current queries should change, historical
evidence should not. Require no unexpected writes, provisioning, network or
prompts. Preserve launcher fallback, registration, locks and cleanup;
measure actual reads, latency and successful decisions separately. Revert
the affected owner change on a regression, never broaden permissions.

## Customization inventory

| Skill | Decision |
|---|---|
| `authoring-skills` | Make task selection and verification primary; isolate hook details. |
| `installing-plugins` | Separate operator activation from author packaging. Prefer the current CLI reference, not a compatibility layout. |
| `defining-subagents` | Distinguish client-specific paths. Preserve MCP readiness and recursion guards; split detailed examples. |
| `registering-mcp-servers` | Separate portable root MCP configuration from legacy plugin fields and agent-local servers. |
| `authoring-harness-plugins` | Keep consumer and maintainer audiences distinct; scope the template to its actual manifest format. |
| `building-harnesses` | Replace blanket startup advice and topic-only skills with owned decision paths. |
| `reviewing-customizations` | Check reach, format and actual delivery separately from schema or trigger counts. |
| `evaluating-guidance-changes` | Keep controlled evaluation; require outcome evidence, not byte savings alone. |
| `capturing-client-requests` | Keep as private measurement, not proof of a model decision. |
| `diagnosing-copilot-cli-startup` | Keep event-based diagnosis, not a launch prerequisite. |
| `hoisting-plugin-agents` | Keep conditional compatibility repair; verify native discovery before using it. |
| `componentizing-modules` | Keep scoped decomposition separate from campaign orchestration. |
| `orchestrating-componentization-campaigns` | Keep opt-in orchestration; do not generalize its delegation strategy. |
| `setting-up-release-pipeline` | Keep release engineering separate from plugin activation. |

The source check and local CLI observations distinguish proof levels:
`get execution-identity`, `get worktree-id`, `get project`, `get pr-profile`
and managed related-list queries returned through existing owners. A local
`--plugin-dir` listing distinguished an external candidate from an installed
copy. No live fleet or model experiment was needed to identify these routes.
