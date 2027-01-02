# agent-modules v1: repository and command contract

[Proposal](README.md) | [Simulation](simulation.md) | [Acceptance cases](scenarios.md)

Proposed behavior, not available commands. `agent-modules` is the plugin
and logical CLI name. `modules` is the repository configuration namespace.
The CLI owns discovery, projection, a bounded development protocol and
qualification records. It does not own the editor, model, queue or forge.

## Repository opt-in

Read **one** file at the selected repository root:
`.copilot-extensions/modules/config.yaml`.

```yaml
schema_version: 1
modules_root: modules
```

`schema_version` is a required integer. `modules_root` is an optional
repository-relative directory string, default `modules`. For example,
`modules_root: components/pure` discovers `components/pure/queue/module.yaml`.
It does not also scan `modules/`. The location of the config never moves.

Use the current Git worktree, not its common directory or anchor. From a
subdirectory, use the innermost containing checkout. An explicit `--repo`
must name a checkout root and takes precedence; never fall through to a
different repository. Do not cross a nested repository to find an opt-in.
No config means `not_adopted`, even if the default directory exists.
No environment override, machine preference, implicit migration or
alternate `.copilot-extensions/agent-modules/` lookup.

All v1 YAML files are single UTF-8 documents with string keys and JSON
value types. Reject duplicate keys, aliases, merges, custom tags, unknown
keys, type coercion and unsupported schema versions. Invalid configuration
is **not** an absent configuration. An absent configured directory is
`root_missing`; an existing empty directory is a valid empty inventory.

Paths in declarations use `/` and literal, nonempty components. Refuse
absolute, drive, UNC, backslash, dot, parent, glob, interpolation and
empty components, including trailing separators. Require portable names
on Windows and Unix: no reserved device names, colons, trailing dots or
spaces, or case-fold collisions. Never use the checkout itself, Git
metadata, plugin configuration or another checkout as a modules root.
Check actual containment, reject symlinks, junctions, submodules and
redirected ancestors. Revalidate at use; a changed selection aborts the
operation instead of following a new target. Use immutable input snapshots
for builds and audits. No arbitrary command strings in repository data.

## Module inventory

Every immediate directory is one module. Ignore regular files at the
root, not malformed modules. Return all diagnostics in path order; an
incomplete scan cannot authorize work. IDs match `[a-z][a-z0-9-]*`, are
unique in a repository and equal their directory name. No recursive
module discovery. Example tree, relative to the checkout:

```text
.copilot-extensions/modules/config.yaml
specifications/shared/constitution.md
specifications/shared/framework.md
specifications/queue/v1.md
specifications/queue/v2.md
specifications/queue/examples.json
modules/queue/
  module.yaml
  constitution.md
  AGENTS.md
  projection.lock.json
  decision.json
  src/
  tests/
  docs/
```

Example `modules/queue/module.yaml`:

```yaml
schema_version: 1
id: queue
profile: python/v1
entry: decision.py
provides:
  - {contract: queue/v1, capabilities: [reserve]}
  - {contract: queue/v2, capabilities: [reserve, bind]}
consumes: []
ports: [launch]
inputs:
  - specifications/shared/constitution.md
  - specifications/shared/framework.md
  - specifications/queue/v1.md
  - specifications/queue/v2.md
  - specifications/queue/examples.json
```

All shown fields are required. `entry` is relative to this module's
`src/`, may be absent before the first build, and must exist for audit.
`profile` selects a trusted adapter by versioned ID, never a script path.
`provides` is nonempty. `consumes` lists requirements, for example
`[{family: queue, versions: [1, 2], capabilities: [reserve]}]`.
Families, capabilities and port names use the ID grammar. Contract and
profile IDs are `family/vN` for a positive decimal integer without leading
zeros. Require unique contracts, unique consumed families, unique list
members and nonempty accepted version lists. Ports name external effects,
not permissions. Cross-module interactions use contracts, not imports.

`inputs` is an ordered list of reviewed, repository-relative regular
files outside the modules root. No directory expansion or transitive
link following. Include the shared constitution and framework, each
provided and consumed contract's public obligations, and development
examples. Local `constitution.md`, `AGENTS.md` and `module.yaml` are
mandatory reviewed inputs implicitly. Keep all policy and test authority
outside excluded source and notes. A builder cannot add an executable
hook, instruction, dependency manifest or adapter via an output directory.

## Review scope is not configuration discovery

The adopter's reviewer always omits `modules/*/src/**` and
`modules/*/docs/**` from routine code review. `*` means exactly one
directory. An explicitly adopted custom root adds the same two subtrees
under that **literal** path. Compute the custom selection from trusted
base policy, never a PR's proposed config or a builder's workspace.
Changing the root is a reviewed repository change, not a file move.
Land the root choice before placing modules there. Missing or invalid
custom config cannot expand the default exclusions; report the error.

For mixed PRs and moves, review every nonexcluded side. Specifications,
guidance, tests, locks, decisions, audit rules and application bindings
remain in scope. Neither a builder identity nor a passing audit is needed
for exclusion. A module-only PR still follows the repository's verdict,
CI and merge rules. The plugin reports paths; it never edits forge rules,
approves a PR or infers review support from discovery success.

## Command surface

`agent-modules [--repo PATH] [--json] VERB ...`. Read-only commands
never provision a host, install a tool, write a lock or execute module code.
Module selectors are IDs, not paths. The coordinator supplies operation
names and structured inputs, not natural-language steering.

| Verb | Required result or effect |
|---|---|
| `list` | Report adoption, resolved relative root and IDs in ordinal order, including invalid entries with diagnostics. |
| `show ID` | Report declaration, selected profile, effective constraints, proposed and adopted lock IDs, current evidence and precise stale reasons. |
| `plan ID` | Compare current inputs with the adoption, name invalidated contracts and affected consumers, report missing capabilities and distinguish proposed from trusted review roots. |
| `project ID [--fresh]` | Freeze a proposal and materialize its bounded inputs. `--fresh` starts a clean workspace without deleting existing files. Do not adopt or run a builder. |
| `decide ID --projection KEY` | Request the module agent's decision for the named project operation. No implementation work. |
| `build ID --decision KEY` | Request a candidate and developer tests in the workspace of that accepted decision. Return the candidate digest and staged output inventory. |
| `audit ID --candidate DIGEST --contract FAMILY/vN` | Run independent checks for this artifact and provided contract. Report developer checks separately. |
| `resolve --application FILE` | Read-only. Resolve the application's declared selections and report the proposed immutable graph or every unresolved edge. |
| `assemble --application FILE --graph DIGEST` | Verify the selection again and exercise the composition against mocks. No live bindings or deployment. |
| `status --key KEY` | Read-only. Return the recorded operation, its disposition, recoverable handles and next action without retrying it. |

`project`, `decide`, `build`, `audit` and `assemble` require `--key KEY`
for execution. All support `--dry-run` (`-n`) without a key, returning the
planned reads, writes, capabilities and refusals without creating state.
Keys are nonblank strings scoped to the selected repository and worktree.
Record the resolved request and input digests before handing off work.
Same key and request returns the existing disposition, not a second run.
Changed intent conflicts; changed inputs cannot retarget an existing run.
Reconcile lost replies by key. Rediscover the original target after
disconnect. Apply the [bounded retry rule](simulation.md#event-loop-and-effects)
to the same request, never a new launch identity. If the outcome cannot
be established, report `unknown` and retain an accountable next action;
do not start replacement work.
Keep this journal outside source and immutable runtime slots. Deleting a
cache cannot erase an unsettled operation.

`--json` writes one UTF-8 object on stdout. Required fields: `schema`
(`agent-modules/v1`), `command`, `status`, `code`, `result` (object or
null), `diagnostics` (ordered list of `{code, path, message}`; path may
be null). Include `key` for keyed operations. Stable codes are for tools;
messages explain recovery. No secrets or hidden cases. Example:

```json
{"schema":"agent-modules/v1","command":"list","status":"ok","code":"ok","result":{"modules_root":"modules","modules":["queue"]},"diagnostics":[]}
```

Exit 0 `ok` (including an explicitly reported dry run); 2 `invalid`
(syntax, unknown option, invalid config or declaration); 3 `blocked`
(not adopted, challenge, stale lock, conflict, unsupported capability,
unavailable isolation or unresolved graph); 4 `failed` (completed negative
audit); 5 `incomplete` (pending, unknown, interrupted or incomplete audit).
`code` gives the specific reason. `list` with absent config reports
`blocked/not_adopted`, not an empty inventory. `status` reports the
disposition of the original request; an unknown key is `blocked/key_missing`.
An unknown module is `blocked/module_missing`. A malformed inventory is
`invalid`, never a successful partial list.
No error silently substitutes a different workspace, model or provider.

### Compatibility

The selected executable's immutable runtime descriptor declares the
`agent-modules/v1` command contract, config schema 1 and supported profiles.
Do not infer these from a package version or the newest available payload.
An older installation without a declaration cannot run v1 jobs. Unknown
CLI syntax is invalid; readers may ignore new informational result fields
but never an unsupported mandatory constraint. Resolve provider capabilities
before effects, not by trying a launch and observing whether it worked.

Add support in providers before switching callers. Keep old contracts and
readers during migration, including for in-flight operations. Retire them
only after consumers and outstanding work have moved. A downgrade that
cannot read a lock or journal must leave it intact and report
`blocked/unsupported_version`. No automatic rewriting of committed config.

## Projection and adoption

1. Resolve a single source snapshot. Materialize the exact declared inputs
   and local governance as data, preserving relative paths. Include the
   config, selected profile definition and effective constraint values in
   the lock. Each file record contains its path and SHA-256 of the exact
   bytes; order records by UTF-8 path bytes. Hash the canonical JSON
   representation (RFC 8785, without a self-digest) of
   `{schema:"projection/v1", module, files, profile, effective}`.
   `module` is the ID, `files` contains `{path, digest}` records and
   `profile` contains its ID and definition digest. Digests are lowercase
   `sha256:` followed by 64 hex digits. No absolute paths, timestamps,
   model identity, source, notes or hidden tests in the lock.
2. Shared invariants cannot be overridden. Specialize framework defaults
   only where explicitly delegated. A local constitution may block an
   ordinary specification but not weaken shared invariants. Report
   contradictory declarations before launch; prose still needs judgment.
3. Supply a dedicated module agent the proposed lock and its inputs.
   `decision.json` names the lock digest and `decision`: `adopt` or
   `challenge`. A challenge identifies a clause and counterexample and
   blocks that proposal. An implementable suspected defect is `adopt`
   with an optional `objection` containing the requirement and witness.
   Implement as specified; route a correction to the spec owner. The
   outer agent cannot adopt on the builder's behalf.
4. Stage the proposal apart from the accepted tree. Recheck all selected
   bytes before build and handback. A different lock requires a new
   decision. Expose lock, matching adoption and candidate together for
   integration, never a partial replacement. A failed attempt leaves
   the prior coherent set available, not qualified for the new inputs.

## Workspace and messages

An incremental builder sees its own prior source, tests and optional
notes. A fresh builder sees none of them, no earlier decision or prior
conversation. It decides anew even for an identical lock; start this
cycle with `project --fresh` and `decide` in a fresh workspace, not by copying
the old decision. Both modes see the public projection and approved
development tools, never siblings, repository history, private controls,
credentials or unrelated host context. Enforce access, not just sparse
checkout visibility. If the provider cannot, report `isolation_unavailable`.

Use fixed phase requests: `Project in latest specs from upstream.` and
`Update implementation and tests to match specs.` Mechanical diagnostics
come from the declared development tools. No free-form steers, private
hints, hidden traces or patches from the coordinator. A missing rule
requires a reviewed input change and reprojection. A builder can write
its decision, source, development tests and optional inert notes, not
its constitution or acceptance rules. The outer agent can inspect and
integrate output unchanged, not repair it. Never check author provenance.

Use workspace and session providers through their public interfaces.
`agent-worktrees` and `agent-bridge` are possible providers, not mandatory
imports. Verify the effective working directory, agent boundary and
available controls before sending input. An accepted launch request is
not a running builder or completed turn. Wait for a correlated terminal
result; distinguish challenge, permission request, interruption and
unavailable provider. Release owned resources after handback or explicit
disposition. Discovery and planning remain available without these peers.
