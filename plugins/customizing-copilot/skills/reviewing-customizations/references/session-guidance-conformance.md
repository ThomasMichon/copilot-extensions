# Session Guidance Conformance Runbook

Return to [`reviewing-customizations`](../SKILL.md#session-guidance-conformance).

Use this runbook to migrate an adopting repository or a plugin-suite repository
to the current ambient-guidance contract:

1. **Current facts:** a static rule naming the owning CLI and purpose.
   Prefer a narrow, non-mutating query at decision time. For a launch-only
   fact or existing machine reader, preserve the pointer and bounded
   exact-session record until equivalent delivery is verified.
2. **Static-only policy:** always-applied plugin rule (`rules/<topic>.mdc`)
   with no dynamic hook.
3. **Output-free operational hook:** bootstrap, registration, or another
   side effect explicitly classified as `context: none`.
4. **Future path:** direct plugin-owned `additionalContext` only after native
   host composition is proven at the supported version floor.

A custom cross-plugin aggregation authority, producer wrapper, resolver,
rendezvous, shared cache, spill engine, or repository adoption config is not a
valid conformance option.

## Mode A: Conform an Adopting Repository

### 1. Update the plugin payloads first

Use the repository's normal plugin update/install workflow. Plugin rules load
from the installed payload; the repository keeps no checked-in copy of them.

### 2. Disable the retired authority at repository precedence

In `.github/copilot/settings.json`, remove any active
`context-injection@copilot-extensions: true` entry and add an explicit false
override when a user-global setting could otherwise reactivate it:

```json
{
  "enabledPlugins": {
    "context-injection@copilot-extensions": false
  }
}
```

Remove `.context-injection/config.yaml` and any repository-owned custom
aggregator, adapter, wrapper, resolver, cache, or spill configuration. Keep
historical effort/log evidence unchanged.

### 3. Remove retired checked-in projections

Static instruction projection is retired. Remove checked-in copies of plugin
guidance (for example `.github/instructions/<plugin>/` selectors) and any
projection lock or fallback files through an ordinary repository change.
Under `.github/copilot/`, keep only files the Copilot host reads, such as
`settings.json`. Keep hand-authored repository instructions.

### 4. Scan the settings-derived plugin roster

```bash
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> \
  --from-settings --context-budget --strict
```

Accept only:

- an output-free stack;
- at most one possible non-empty `sessionStart` output; or
- a future multi-output stack covered by a separately proven native merge
  contract at the repository's supported runtime floor.

Do not accept an unknown external hook beside another possible non-empty
output. Do not treat hook execution as proof that model context arrived.

### 5. Run blind launch-path probes

Use hidden, high-entropy canaries that the task prompt never reveals. Cover the
launch paths the repository supports:

- fresh and resumed interactive sessions;
- prompt/autopilot;
- ACP;
- custom agents;
- explicit `--no-custom-instructions`;
- CodeSpace or other remote venues when supported; and
- hookless/App paths for the reviewed static baseline.

For dynamic guidance, prove the written file belongs to the exact session and
canonical CWD, stale prior-session files are not read, and a missing file fails
open without a fabricated value.

## Mode B: Conform a Plugin Suite

### 1. Inventory the complete marketplace roster

Derive the plugin list from the marketplace catalog. Do not maintain an
adopter-specific allowlist. Trace registration, including delegated writers:
an empty hook array does not prove that a plugin has no writer. Separate
current facts available by CLI from launch records. Classify each contribution:

- exact-session guidance writer;
- static-only policy;
- output-free bootstrap/registration/side effect; or
- future native output-capable hook.

Unclassified and legacy-direct hooks fail the migration.

### 2. Conform dynamic guidance plugins

Require a named consumer and explain why a scoped CLI read cannot serve it.
Compare fresh, resumed, untrusted, disabled and stripped-PATH fixtures;
check missing and stale data and preserve launcher, binding, activation
and recovery behavior. Do not retire machine input on evidence that prose
is redundant. Remove a writer whose
output is entirely static: keep standing policy and critical safeguards in a
plugin rule (§3), and move task-specific reference material
(definitions, trigger phrases, procedures, plugin-internal paths) into the
owning skill.

A dynamic guidance plugin ships:

- a minimal always-applied `rules/session-guidance.mdc` pointer rule;
- a route through the owning output-free `sessionStart` path (not a
  redundant hook when an existing launcher invokes the writer);
- a bounded, atomic, path-contained writer using the hook payload's
  `sessionId` and `cwd`;
- plugin-owned facts with explicit source, scope and freshness; and
- tests for malformed input, containment, stale replacement, byte budget,
  cross-platform wrappers, hook registration, and the pointer rule.

The writer emits exactly `{}`. A classification manifest may retain a
historical schema name for compatibility, but it contains
`contributors: []` and `sessionStart.context: none`.

### 3. Conform static-only and operational plugins

A static-only policy plugin ships and tests its always-applied plugin rule and
registers no dynamic guidance hook.

A bootstrap, registration, readiness, or lifecycle hook either carries a
complete output-free declaration or matches a suite-owned, mechanically
recognized output-free command shape. It must not invoke a context emitter
directly.

### 4. Remove retired machinery everywhere

Search every marketplace plugin and shared tool for:

```text
context-injection
invoke-context-contributor
resolve_context_authority
aggregate-authority
pair-key rendezvous
spill
```

Negative tests and explicit non-goal documentation may retain these strings.
Active hooks, payload files, setup guidance, patterns, and review instructions
may not.

### 5. Enforce the roster mechanically

The suite guard should derive expectations from manifests and plugin rules.
It must prove:

- every output-free declaration is complete and has no contributors;
- every dynamic pointer rule has an exact-session writer;
- no retired adapter file exists in any marketplace plugin;
- no output-free hook invokes an aggregate producer; and
- the marketplace, plugin manifests, package versions, and docs agree.

Run the plugin suites, settings-aware strict customization
scan, marketplace/version/docs consistency checks, and install-contract guards.

## Future Native Composition

When native host composition becomes eligible:

1. Pin the supported runtime floor containing the fix.
2. Prove every independent `additionalContext` value survives fresh, resume,
   non-interactive, ACP, and supported remote launch paths.
3. Activate direct plugin-owned output in a reviewed migration.
4. Keep static plugin-rule fail-safes for hookless paths.
5. Remove an exact-session compatibility pointer only after equivalent
   delivery is proven.

Never reintroduce a custom composition authority as an intermediate step.
