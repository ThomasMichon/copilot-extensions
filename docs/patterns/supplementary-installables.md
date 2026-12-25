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

2. **Registration.** Opt the project in with an `extensions.installable`
   block in a conventional `service.yaml`. A plugin uses
   `<plugin>/scripts/service.yaml` or `<plugin>/service.yaml`, and the project
   directory must be inside that plugin:

   ```yaml
   name: example-tool            # installed application name
   type: tool
   extensions:
     installable:
       version: 1
       project: example-tool     # key in [tool.copilot-extensions.python-projects]
       commands: [example-tool]  # must equal the project's [project.scripts]
       dependencies: []          # qualified installable or first-party:<app> ids
       platforms: [windows, linux, darwin]  # optional; omitted means all
   ```

   Parsing is strict. Unknown keys, bad names or versions make that one
   registration `malformed`; they never hide its peers or read as a removal.
   Packaging metadata alone never selects anything.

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
   a collision is a `conflict` for every party.

5. **Selection and source.** Only plugins enabled in the harness's composed
   settings (committed, local and knowledge overlays) contribute. Registrations,
   project declarations and manifests are read from the commit of the
   adopter's fetched default branch, never from dirty checkout files.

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
   `worktree-manager supplementary plan`, then `install` with the qualified
   id. Update convergence and retirement of recorded installations are
   separate Manager verbs that use the same receipts and the app-owned removal
   entry point; discovery or session start never installs anything.

## Packaging-neutral adapter for non-Python applications

A non-Python application is carried by a thin Python project, not rewritten in
Python and not rebuilt at install time:

| Requirement | How the adapter meets it |
|-------------|--------------------------|
| Prebuilt, content-addressed artifacts | The application's built outputs ship as package data in the adapter wheel, with a manifest that records each artifact's `sha256` per platform. |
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
otherwise executes the artifact with the caller's arguments. Mark artifact
files `-text` in `.gitattributes` so line-ending normalization cannot change
their recorded hashes.

The runnable reference is the test fixture
[`worktree-manager/tests/fixtures/supplementary-adapter`](../../worktree-manager/tests/fixtures/supplementary-adapter/pyproject.toml),
exercised by `worktree-manager/tests/test_supplementary_adapter.py`. Those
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

| Outcome | Exit | stdout | stderr |
|---------|------|--------|--------|
| Installed: a receipt owns the command and its launcher exists | `0` | the launcher path, one line | empty |
| Owned by a receipt but the launcher is missing | `1` | empty | names the owner and the complete install action in backticks: `worktree-manager supplementary install <id> --harness <path> [--repository <path>]...`, echoing the `--harness`/`--repository` values given to `which` (the literal placeholder `<harness-checkout>` when `--harness` was omitted) |
| Not installed but registered (only with `--harness`) | `1` | empty | the same complete install action for the qualified id, with the supplied `--harness` and `--repository` paths |
| Unknown | `1` | empty | `<command> is not provided by any installed supplementary installable` |
| Unreadable state or roster failure | `1` | empty | `supplementary: <error>` |
| Usage error | `2` | empty | argparse usage |

`which` is plain text; it has no `--json` form. Consumers rely on the exit code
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
