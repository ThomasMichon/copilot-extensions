# Supplementary installables: adopter registration and tool resolution

**Contributor contract for adopting repositories.** It realizes the
[supplementary installables vision](../../visions/installer/supplementary-installables/README.md)
on top of the shared [application installation contract](fast-application-install-and-cutover.md).
The command reference lives in the
[Worktree Manager README](../../worktree-manager/README.md#supplementary-installables);
this page explains what an adopting repository supplies and how skills resolve
the installed tools.

An adopting repository contributes declarations and application behavior. It
does not supply a builder, resolver, launcher generator or supervisor: Worktree
Manager plans, produces, exports and constructs every supplementary installable
through the same owners as first-party applications.

## Registration, end to end

1. **Project location.** Declare each installable Python project in the owning
   repository's committed root `pyproject.toml`
   ([repository-declared project locations](fast-application-install-and-cutover.md#repository-declared-project-locations)):

   ```toml
   [tool.copilot-extensions.python-projects]
   example-tool = "plugins/example/app"
   ```

   The canonical producer builds the project, so planning applies its rules
   and reports a violating registration `malformed` with the precise reason,
   instead of failing late during installation:

   - The whole `python-projects` table must map ordinary lowercase names to
     distinct, contained relative directories outside any `libs` component,
     and a key cannot name a suite component.
   - `[project].version` must be a static, non-empty string.
   - With a `plugin.json` in the project directory, its `name` must equal the
     project key and its `version` must equal `[project].version` exactly;
     without one, the normalized `[project].name` must equal the key.
   - Wheels are built without build isolation by the locked setuptools
     toolchain: `[build-system].build-backend` must be absent or
     `setuptools.build_meta`, and every applicable `requires` entry must be a
     bare locked toolchain package (`setuptools`, `wheel`, `packaging`; no
     direct URL reference or extras). Other
     PEP 517 backends (for example `uv_build`) are reported as
     `unsupported build backend`.

2. **Registration.** Opt the project in with an `extensions.installable`
   block in a conventional `service.yaml`. A plugin uses
   `<plugin>/scripts/service.yaml` or `<plugin>/service.yaml`, and the project
   directory must be inside that plugin:

   ```yaml
   name: example-tool            # the project's primary command (see below)
   type: tool
   extensions:
     installable:
       version: 1
       project: example-tool     # key in [tool.copilot-extensions.python-projects]
       commands: [example-tool]  # must equal the project's [project.scripts] keys
       dependencies: []          # qualified installable or first-party:<app> ids
       platforms: [windows, linux, darwin]  # optional; omitted means all
   ```

   `name` must be the project's **primary command**: the `[project] name`
   (distribution name) when it is one of the declared scripts, otherwise the
   first script declared in `[project.scripts]`. The installed application is
   named by that command, so naming a registration after a secondary command is
   `malformed` even when `commands` lists every script. A multi-command project
   either names its distribution after its main command or declares that
   command first.

   Parsing is strict. Unknown keys, bad names or versions make that one
   registration `malformed`; they never hide its peers or read as a removal.
   A wrong-typed value is a reason, never an exception, and so is any document
   its parser rejects, whatever the parser raises (for example an impossible
   YAML timestamp such as `2026-99-99`). A `malformed` row keeps
   the name, commands and dependencies that did parse, so `plan` and `which`
   attribute the command to that registration's real reason.
   Packaging metadata alone never selects anything.

   Every path taken from adopter data (catalog `source` and
   `metadata.pluginRoot`, registration paths, project locations) must be
   relative and normalized. An empty, absolute, `.`/`..`, `-`-leading,
   NUL-, line-break- or other control-character-containing path, or one that
   is not valid UTF-8 text (such as a lone surrogate), is rejected for that source before
   it reaches Git. An enabled selection whose plugin directory is unsafe is
   `source-unavailable`, a disabled one stays `disabled`, and a path inside a
   registration makes that registration `malformed`. Unrelated sources still
   plan normally.

   A Git read failure (a failed tree listing, a blob missing from the object
   store, a batch reader that dies or returns garbled, truncated or non-blob
   output) is likewise scoped to the source that owns the path. The reader
   retries the affected path once on a fresh process; if it still fails, an
   enabled selection is `source-unavailable` (a disabled one stays
   `disabled`), and an unreadable repository manifest or registration makes
   the whole repository `source-unavailable` (so retirement never reads it as
   a partial roster). Entries are still evaluated one by one: an unreadable
   registration becomes its own blocked row, a registration that parsed but
   whose project could not be read keeps its parsed name and commands, and
   every readable sibling is still read with its own verdict, so all of them
   stay namespace claimants. Failures
   are remembered only for that plan; the next plan retries them, so a repaired
   object store or a passing transient failure is picked up without a restart.

3. **Repository-owned installables** that are not plugins are listed in
   `.copilot-extensions/worktree-manager/installables.yaml`, one explicit
   `service.yaml` path per entry with no directory globbing:

   ```yaml
   schema: copilot-extensions.repository-installables
   version: 1
   registrations:
     - tools/example-service/service.yaml
   ```

4. **Qualified identity.** Plugin registrations are
   `plugin:<plugin>@<repository>/<name>`; repository registrations are
   `repository:<repository>/<name>`. `<repository>` is the canonical Git
   repository identity, never the marketplace alias, so rebinding an alias to
   another repository yields a different owner. `first-party:<application>` is
   valid only as a dependency. Application names, commands and root environment
   variables must not collide with first-party or other selected owners;
   a collision is a `conflict` for every party. Every registration applicable
   to this platform that parsed a name or commands claims them whatever its
   state (malformed, conflicting or disabled), so a shared claim blocks every
   other claimant instead of leaving one of them installable. A registration
   whose platforms exclude this host claims nothing: platform-exclusive
   variants of one tool may share a command. Registration fields validate
   independently, so a registration that is malformed only because of, say,
   its dependencies still claims its valid name and commands.

   One qualified identity can be selected more than once, for example through
   two marketplaces of the same repository. One rule merges those selections
   in `plan`, `install`, `which` and `retire` alike. Platform applicability is
   decided per selection first: a selection not applicable to this host takes
   no part in the merge, and an identity with no applicable selection is
   `not-applicable` (never a conflict). Of the remaining selections:
   - If every selection is disabled, the identity is `disabled`.
   - If any selection is malformed or its source is unavailable, the identity
     is `malformed` and its dependents are blocked and name that selection.
   - Any other combination, including one enabled and one disabled selection,
     is ambiguous: the identity is a `conflict`, and its dependents are
     `missing-dependency`.

   A disabled duplicate never makes an identity known to its dependents.

   This resolution is one step that yields one **effective identity** per
   qualified id, and every consumer reads only that identity, never the raw
   selection rows: its state, a deterministic representative selection
   (independent of selection order; for an installable identity, its one
   applicable selection) that alone supplies the source, project, commands and
   dependencies installation uses, the union of the applicable selections'
   names and commands for namespace claims, and the union of their dependency
   entries for retirement holder checks. A selection whose dependency list
   failed validation still contributes every entry that could name a provider,
   and one whose dependencies did not parse at all may hold any provider. A
   selection excluded on this host contributes nothing anywhere; removing it
   never changes the outcome. An unreadable selection makes its identity
   `malformed` but, like any unavailable source, holds no provider by itself.

5. **Selection and source.** Only plugins enabled in the harness's composed
   settings (committed, local and knowledge overlays) contribute. Registrations,
   project declarations and manifests are read from the commit of the
   adopter's fetched default branch, never from dirty checkout files.
   A supplementary plugin's marketplace must currently be a **local directory
   marketplace inside a Git checkout** whose default branch has been fetched.
   An enabled plugin from a remote marketplace (for example a GitHub
   marketplace registration) is reported `source-unavailable`, so its own
   registrations cannot be installed through this path yet.

   An unavailable or malformed source makes the plan incomplete but blocks
   only the installables whose dependency closure touches it: such a row
   names the unresolved source (`unresolved_sources`) and stays blocked, while
   installables whose source and whole dependency closure were read are
   still installed. Blocking, including a dependency blocked by another
   owner's retained receipt, is decided before an installed generation is
   reused, so a reused dependent never brings a blocked provider back into the
   install. Retirement is owner-scoped: a receipt is retained while any
   selection of its plugin name, or its owner repository, is unavailable,
   malformed or not supplied, and a receipt is retired as absent only when its
   owner (that plugin from that repository, or the repository itself)
   produced no malformed or unavailable row of any id. A renamed registration
   that is malformed (for example listed twice) therefore keeps the old
   receipt. An unrelated unresolved source does not block it. Namespace
   checks run against every readable registration and every installed owner;
   an unavailable source cannot be checked until it is readable, so it may
   later declare a name or command that an installed application already
   owns. That claim is then reported as a `conflict` for both registrations,
   and the installed owner's receipt and launchers are never re-owned.

6. **Application callbacks.** An application that needs setup or startup work
   declares literal argument lists for its primary entry point:

   ```toml
   [tool.copilot-extensions.application]
   setup = ["--setup"]
   start = []                    # empty means no action
   # Optional: callback_timeout_seconds = { setup = 180, start = 600 }
   # Optional: remove = "example_tool.lifecycle:remove"  (app-owned removal entry point)
   ```

   Both `setup` and `start` are required when the table is present, and unknown
   keys are refused. Setup must be repeatable and preserve existing
   configuration, credentials and data. `setup --stage` never runs callbacks.
   See the [application contract](fast-application-install-and-cutover.md#support-every-application-must-provide)
   for staging, readiness and the activation commit point.

7. **Installation.** An authorized operator or agent runs
   `worktree-manager supplementary plan --harness <worktree> [--repository <checkout>]...`,
   then `install <id> --harness <worktree> [--repository <checkout>]...` with
   the qualified id. Update convergence is opt-in: `enroll --harness <checkout>
   [--repository <checkout>]...` records the source selection so a full
   `worktree-manager update` (or `converge [--dry-run]` on demand) installs
   required installables and retires gone receipts; `unenroll` stops that
   without touching installations. `retire [ID...] --harness <worktree>
   [--repository <checkout>]... [--dry-run]` removes an installation only when
   its registration is authoritatively absent or disabled, through the
   app-owned `remove` callback; an application without one is retained.
   Discovery or session start never installs anything. See the
   [Worktree Manager README](../../worktree-manager/README.md#supplementary-installables)
   for the full verb semantics.

## Packaging-neutral adapter for non-Python applications

A non-Python application is carried by a thin Python project, not rewritten in
Python and not rebuilt at install time:

| Requirement | How the adapter meets it |
|-------------|--------------------------|
| Prebuilt, content-addressed artifacts | The application's built outputs ship as package data in the adapter wheel, with a manifest that records each artifact's `sha256` per platform. The manifest is a build output: the step that builds the artifacts or the wheel computes the digests from the bytes it packages. Never commit digests of files in the same tree beside them (see *No same-PR hash pins* in `CONTRIBUTING.md`); commit only the declaration (file and runner per platform). |
| No rebuild from mutable source | Producing the wheel copies the already-built artifacts. Setup verifies them; it never compiles, downloads or reads a checkout. |
| Lifecycle stays with the application | `[tool.copilot-extensions.application]` setup/start callbacks invoke the adapter entry point, which verifies the artifact and delegates to the application's own setup, start or run behavior. |
| Declared native prerequisites | The artifact manifest names the native runtime each platform needs (for example an interpreter or shared runtime). Setup reports a missing prerequisite as a distinct failure instead of partially installing. |
| Data outside the slot | Configuration and data live under the application root's `state/`, are created only when absent and survive slot replacement. Nothing writes inside `versions/<slot>`. The adapter reads the root from the environment variable the canonical producer binds in `application.json` `root_environment`: `<NAME>_HOME`, the application name upper-cased with `-` replaced by `_` (for example `EXAMPLE_NATIVE_HOME`), unless the producer's root-binding table assigns a first-party override. |
| Commands run from the slot | The neutral launcher runs the adapter entry point from the selected slot, which executes the verified artifact in place. |

A minimal adapter project:

```toml
[project]
name = "example-native"
version = "1.0"

[project.scripts]
example-native = "example_native_adapter:main"

[tool.setuptools.package-data]
example_native_adapter = ["artifacts/*"]

[tool.copilot-extensions.application]
setup = ["--adapter-setup"]
start = []
```

Its entry point resolves the platform artifact from the manifest, refuses a
hash mismatch or missing prerequisite with a nonzero exit, creates default
configuration under `$EXAMPLE_NATIVE_HOME/state/` only when absent, and
otherwise executes the artifact with the caller's arguments.

The runnable reference is the test fixture
[`worktree-manager/tests/fixtures/supplementary-adapter`](../../worktree-manager/tests/fixtures/supplementary-adapter/pyproject.toml),
exercised by `worktree-manager/tests/test_supplementary_adapter.py`. The
fixture commits only `artifacts/declaration.json`; the tests derive
`manifest.json` digests from the pristine artifact bytes when preparing the
adapter, as a wheel build would, before any tampering. Those
tests register the adapter as an adopter plugin and install it through
`supplementary install` and real application-footprint construction into an
isolated root; the producer/exporter and the generated `bin/setup` front doors
are test stand-ins that invoke the declared setup callback. They prove that a
verified artifact installs, runs from its slot (not the source checkout),
keeps configuration outside the slot, and that a tampered artifact fails setup
without recording a receipt.

Native package-manager adapters may later emit the same application footprint
shape; they must keep the same provenance, readiness and reversible-removal
guarantees and must not become a second installation authority.

## Installation-aware tool resolution for skills

A skill, agent or hook that needs a supplementary command resolves it through
the installed state only:

```text
worktree-manager supplementary which <command> [--harness <worktree> [--repository <checkout>]...]
```

Source context for the install action: the `--harness`/`--repository` values
given to `which`; when `--harness` is omitted, the **enrolled** source
selection (from `enroll`) if one is recorded; otherwise none. An invalid
enrollment record is an unreadable-state failure.

| Outcome | Exit | stdout | stderr |
|---------|------|--------|--------|
| Installed: a receipt owns the command and its launcher exists | `0` | the launcher path, one line | empty |
| Owned by a receipt but the launcher is missing | `1` | empty | names the owner and the complete install action in backticks: `worktree-manager supplementary install <id> --harness <path> [--repository <path>]...`, using the source context (the literal placeholder `<harness-checkout>` only when there is none: no `--harness` and no enrollment) |
| Not installed but registered in the source context (explicit `--harness`, or the enrollment when it is omitted) | `1` | empty | the same complete install action for the qualified id, with the source context's harness and repository paths |
| Registered in the source context but not installable (`conflict`, `missing-dependency`, `malformed`, ...) | `1` | empty | `<command> is registered by <id> but cannot be installed (<state>; <details>)`, including any unresolved source its closure touches; no install action |
| Unknown while the source context has unresolved sources | `1` | empty | names the unresolved sources that may provide it |
| Unknown | `1` | empty | `<command> is not provided by any installed supplementary installable` |
| Unreadable state or roster failure | `1` | empty | `supplementary: <error>` |
| Usage error | `2` | empty | argparse usage |

`which` is plain text; it has no `--json` form. Paths in the install action are
quoted for the platform shell: PowerShell single-quoted literals on Windows,
POSIX `sh` quoting elsewhere. Consumers rely on the exit code
and stdout path, and relay the stderr message verbatim. Do not parse the exact
wording of the install action.

Rules for consumers:

- **Installed command only.** Invoke the returned launcher path (or the same
  command name from the installed launcher directory). Never fall back to a
  source checkout, plugin payload or `uv run` from source when `which` fails.
- **Never install implicitly.** A nonzero exit is a readiness gap, not a cue to
  install. Report the stderr action to the operator; installation is a
  distinct, authorized action that precedes an unstarted operation.
- **No replay after failure.** If the tool itself ran and failed, do not
  install and re-run the business action; installation must come before the
  operation, not after an arbitrary command failure.
- **No side effects.** `which` never installs, repairs, stamps or records
  anything, so it is safe in readiness checks and hooks.

The contract is enforced by `test_which_cli_contract_for_skills` in
`worktree-manager/tests/test_supplementary_adapter.py`.
