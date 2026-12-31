# Supplementary installables — design

[Effort](README.md) | [Vision](../../../visions/installer/supplementary-installables/README.md) |
[Application contract](../../../docs/patterns/fast-application-install-and-cutover.md)

Agent-proposed design for review. It extends existing owners; every new module
is a thin Worktree Manager coordinator over them.

## Registration contract

### Plugin-owned registration

A plugin opts an installable in through its existing conventional
`service.yaml` (`<plugin>/scripts/service.yaml`, or `<plugin>/service.yaml`),
using the existing `extensions:` namespace so current readers
(`agent_worktrees.services`, catalog/discovery signals) keep working:

```yaml
name: example-tool            # existing field; becomes the application name
type: tool                    # existing field: tool | service | application | ...
extensions:
  installable:
    version: 1
    project: example-tool     # key in the owning repository's
                              # [tool.copilot-extensions.python-projects]
    commands: [example-tool]  # must equal the project's declared entry points
    dependencies: []          # qualified installable or first-party:<app> ids
    platforms: [windows, linux, darwin]   # optional; omitted = all
```

- `project` must resolve through the owning repository's committed root
  `pyproject.toml` `python-projects` table, and the resolved project directory
  must be inside the registering plugin (plugin-owned) or the repository
  (repository-owned). Packaging metadata alone never selects anything.
- Strict v1 parsing: unknown keys, bad names or versions produce a
  `malformed` outcome for that registration, never an exception that hides
  peers and never an implicit removal. Every YAML, JSON and TOML parse goes
  through one guarded loader (`supplementary_documents`) that turns any
  parser or constructor exception into that source's malformed outcome. Each registration field (name,
  project, commands, dependencies, platforms) validates independently: one
  invalid field makes the row malformed, but every valid field is kept so
  `plan` and `which` attribute it and its name and commands still claim the
  namespace. Dependencies are kept only when the whole list is valid; invalid
  platforms are dropped, so the row claims on every host. A repository
  manifest's `registrations` entries validate one by one: an unsafe entry is
  its own malformed row, and a repeated path is evaluated once and malformed.
- Adopter-supplied paths unsafe as Git argv or batch input (empty, absolute,
  `.`/`..` segments, leading `-`, NUL, line break or other control character,
  or text that is not valid UTF-8 such as a lone surrogate) are rejected per source
  before reaching Git: an unsafe plugin directory makes that selection
  `source-unavailable` (or `disabled`), and an unsafe registration path makes
  the registration `malformed`.
- Git read failures (failed `ls-tree`, missing object, wrong object type,
  batch-reader death or garbled/truncated output) are retried once per path on
  a fresh process, then scoped to their owner: the selection is
  `source-unavailable` (or `disabled`), and an unreadable repository manifest
  or registration makes the whole repository `source-unavailable` (a partly
  read repository would look like absent registrations to retire). Entries
  are still evaluated independently: an unreadable entry is its own blocked
  row keeping whatever it parsed, and readable siblings keep their verdicts
  and namespace claims. Failure
  markers are scoped to one plan; cached bytes are kept, failures are retried
  by the next plan. Listing chunks are budgeted in Windows UTF-16 code units.

### Repository contribution manifest

Repository-owned installables that are not plugins are listed explicitly at
`.copilot-extensions/worktree-manager/installables.yaml` (following the
`.copilot-extensions/<owner>/` repository namespace precedent):

```yaml
schema: copilot-extensions.repository-installables
version: 1
registrations:
  - tools/example-service/service.yaml
```

Each entry is the same `service.yaml` shape. No directory globbing.

### Qualified identity

- Plugin-owned: `plugin:<plugin>@<repository>/<name>`, where `<repository>` is
  the canonical identity of the Git repository the marketplace resolves to.
  The marketplace alias is recorded as source metadata, never as identity, so
  rebinding an alias to another repository yields a different owner; the
  commit is revision metadata and never changes the owner.
- Repository-owned: `repository:<repository>/<name>`, using the same
  canonical repository identity for the adopting checkout.
- First-party provider: `first-party:<application>`, valid only as a
  dependency.
- The installed application name is `<name>`; it must not collide with a
  first-party application, another selected installable or a command owner.
  Collisions are a `conflict` outcome for every participant, not a winner.
  Every row applicable to this platform that parsed a name or commands is a
  claimant whatever its state (malformed, conflict, disabled); rows whose
  platforms exclude this host claim nothing, so platform-exclusive variants may
  share a command. Rows of one qualified identity are one claimant.
- Several selections of one qualified identity (aliases of one repository)
  merge by one rule (`supplementary_identity.merged_state`), applied by the
  roster, install, `which` and retire alike. Selections not applicable to
  this host are excluded before merging (none left is `not-applicable`); of
  the rest, all disabled is `disabled`; any
  malformed or unavailable member is `malformed` (deferred, dependents
  attributed to it); any other mix is `conflict`. Disabled rows never satisfy
  a dependent's dependency. `supplementary_identity` performs this as one
  step yielding one effective row per id (platform exclusion, merge,
  deterministic representative, unioned claims and holder edges); roster,
  install, `which`, converge and retire consume only those rows. A
  property test enumerates alias x state x platform x order combinations and
  checks order independence, irrelevance of excluded rows, peer blocking,
  install-input provenance and provider retention.

## Roster planner

`worktree_manager.supplementary_roster.plan(...)` is a pure function over
explicit, already-synchronized inputs. It never consults installed inventory.

1. **One composed plugin selection.** Consume the harness checkout's composed
   settings exactly as `repository_suite_roster` does
   (`plugin_activation._read_settings(SETTINGS_RELS)`): committed settings,
   local overrides and the knowledge overlay that
   `agent_worktrees.knowledge_overlay` already grafts. The knowledge checkout
   is **not** scanned as an independent plugin selection, so a local disable
   in the harness cannot be undone by the overlay's source. An indeterminate
   composition is an `indeterminate` outcome for the whole plan.
2. **Canonical source binding.** For each enabled `<plugin>@<marketplace>`
   outside the suite's own marketplace, resolve the marketplace definition to
   a canonical source: a local directory marketplace resolves to the owning
   Git repository (registered identity, fetched default-branch ref and exact
   commit) plus the plugin's repository-relative path. Remote non-suite
   marketplaces without such a resolution are `source-unavailable`.
3. **Committed bytes only.** Registrations, the root `python-projects`
   declaration and repository manifests are read from the captured commit,
   never from live checkout files, so local edits cannot change what is
   installed and the revision cannot move midway. Reads are batched per
   planning phase (one `git ls-tree -r -z <commit> -- <paths>` and one
   `git cat-file --batch` per repository) and cached per (repository, commit)
   for the process, so the number of Git processes does not grow with the
   number of plugins, registrations or files; only regular blobs are read.
4. **Repository manifests** are enumerated separately for each synchronized
   adopting repository (harness, then bound knowledge).
5. Explicit `false` enables produce `disabled`; platform mismatch produces
   `not-applicable`; dependency edges must resolve to selected supplementary
   installables or to first-party applications selected by the suite roster
   (else `missing-dependency`) and be acyclic. First-party providers stay
   suite-owned: the planner only checks their selection, their names stay
   reserved, and install orders them ready before the consumer's setup; identity, application name,
   command or root-environment collisions produce `conflict` for every party.
6. **Producer requirements.** The canonical producer's project rules (a
   valid `python-projects` table, a static `[project].version`, `plugin.json`
   name/version agreement or a matching distribution name, a non-suite key,
   the setuptools backend and bare locked build requirements without a direct
   URL or extras) are mirrored in
   `supplementary_project_rules` and checked while planning, so a violating
   registration is `malformed` with the precise reason. Tests read the
   producer's constants to keep the mirror from drifting.
7. **Per-installable blocking.** An unavailable or malformed source makes the
   plan incomplete. Retirement is owner-scoped: it retains every receipt that
   source might own (any selection of the receipt's plugin name, or its owner
   repository), while unrelated receipts still retire. A receipt is retired as
   absent only when its owner selection or repository produced no malformed or
   unavailable row of any id, never by matching ids or id prefixes (a rename
   can keep a malformed row under another id). Installation is blocked
   only for rows whose dependency closure touches it; such rows carry
   `unresolved_sources`. Complete rows stay installable. Blocking is decided
   before warm reuse, so a reused row never readmits a blocked provider. The residual risk is
   that an unavailable source later declares a name or command an installed
   application owns; that is detected once it is readable, as a `conflict`,
   and never re-owns the installed receipt or launchers.
8. Output (`worktree-manager.supplementary-roster` v1): per-installable
   `{id, name, state, source:{repository, ref, commit, marketplace, plugin,
   registration}, project, commands, dependencies}` plus per-source outcomes.
   `plan`/`install --json` rows carry every one of these plus `action`,
   `steps`, `reasons` and `unresolved_sources` (always present), `generation`
   (reused/recover) and the roster `error` when present.

Identity includes the canonical source, so a rebound marketplace alias is a
different owner, not a silent takeover.

## Install handler

`worktree_manager.supplementary_install` with `worktree-manager supplementary
plan|install|status|which`.

1. **Warm path first.** The ownership receipt is a lookup, not proof. If it
   names a generation for the same canonical source/commit and registration,
   qualify the *selected installed* generation and its app-owned readiness;
   only a qualified, ready selection reports `reused` without invoking the
   producer or uv resolution.
2. **Adopter admission in the canonical producer.** Add an explicit
   adopter-commit admission mode to `tools/prepare_runtime_source.py` /
   `local_install_source.py`, separate from suite promotion: exact full
   commit merged into the adopter's fetched default-branch ref, extracted by
   `git archive` (bare or worktree anchors), no suite branch/Main-ancestry
   convention, same governed feeds, wheel/profile owners and sibling-output
   reuse. Package it in the Manager input provider and prove it from an
   installed Manager wheel against a fixture adopter.
3. **Canonical export.** Package and call the existing exporter
   (`tools/application_footprint.py`) to turn produced snapshots into
   `footprint.json` + `apps/<name>`, exporting the selected dependency closure
   in topological order (no dropped IPC edges). Validate that the emitted
   application name, primary command and project key match the registration
   before staging. Each attempt uses a fresh owner-private output directory;
   prepared-input reuse stays with the producer.
4. **Construct.** `application_footprints` plan -> stage -> activate through
   the existing explicit-request driver; `select_generation` keeps slot
   selection/repair. A staged slot is reported `staged`, never `installed`.
5. **Namespace reservation.** Under the same publication custody, reserve
   normalized app roots, commands and root-environment bindings against
   first-party reservations and installed owners before activation.
6. **Footprint selector.** Supplementary installation targets the new
   application footprint. A legacy-selected profile gets an explicit refusal
   naming the selector; the selector is never flipped implicitly.
7. **Receipt.** Record `{id, name, source, version, generation}` after
   activation; on restart, recover a missing receipt from the installed
   generation's declaration rather than replaying activation.
8. **Concurrency.** Retry only the driver's *busy, no request admitted*
   outcome within the caller's deadline, then re-plan so a completed
   equivalent install is reused. Interrupted or fenced work is reported for
   recovery, never replayed.
9. **CLI contract** (per the mutating-command invariant). `install` accepts
   `--dry-run`/`-n`: it runs the planner, warm-path qualification and
   namespace reservation checks read-only and reports the exact actions it
   would take (reuse, produce, stage, activate) without invoking the
   producer, writing slots, reservations or receipts. The qualified
   installable id plus its pinned commit is the natural idempotency key, so a
   repeated `install` of an already-active generation reports `reused`.
   Unknown flags or subcommands exit `2`. P2 tests prove a dry run leaves the
   isolated install root byte-identical.
10. **`which <command>`** resolves the installed neutral command or reports
   absence plus the exact `supplementary install <id>` action. It never
   installs and never falls back to source.

## Service ownership

A `service.yaml` with `extensions.installable` is Manager-owned. The legacy
`agent_worktrees.services` path refuses every deploy action for it --
explicit single-service actions refuse with a pointer to Manager, and batch
sweeps skip it even with `--force` -- so there is one installation owner.
Status reads remain available. Starting or
enabling a service role requires the selected configuration or an explicit
action; plugin loading or installation alone never starts it.

## Phases

- **P1** contract + strict parser + roster planner (composed selection,
  canonical source binding, committed bytes), unit-tested including a mixed
  first-party/supplementary dependency case; legacy service refusal proven for
  explicit and `--force` actions; no installation.
- **P2** adopter admission + canonical export + handler, with isolated-root
  end-to-end tests (fixture adopter repo with a tiny Python tool and a
  service fixture), reservations and timing records.
- **P3** update integration after the managed-anchor phase; receipt-scoped
  retirement only after authoritative absence/disablement for the recorded
  owner, using app-owned removal and preserving configuration/data.
- **P4** packaging-neutral adapter pattern and tool-guidance contract.
- **P5** adoption fixes from a downstream consumer check: per-installable
  blocking for unavailable/malformed sources, batched and cached committed
  reads, producer requirements checked while planning. Building projects
  with other PEP 517 backends (for example `uv_build`) is deferred; planning
  reports them as an unsupported build backend.
## Packaging-neutral boundary

A non-Python application is carried by a thin Python project whose wheel
includes the application's prebuilt, content-addressed artifacts as package
data and whose `[tool.copilot-extensions.application]` setup/start callbacks
delegate to the application's own lifecycle. The adapter must not rebuild the
application at install time from mutable source, must declare its native
runtime prerequisites, and must keep application data outside the slot.
Native package-manager adapters can later produce the same footprint shape.

## Non-goals

A new builder, resolver, supervisor or updater; implicit installation from
discovery or session start; source-checkout execution fallback; directory-wide
installation of every package; default-channel or rollout changes.
