# Test portfolio invariants

Owned-PR rebase publication keeps representative real-Git success, reviewer-race
and pre-push rejection contracts in the default/guard lane. The existing
agent-worktrees changed-plugin gate scopes those checks to affected PRs. The full
head-scheme/publication-flow and refusal matrix is opt-in and owned by the
manually dispatched `PR rebase full` workflow on Linux and Windows:

```powershell
$env:AGENT_WORKTREES_PR_REBASE_EXHAUSTIVE = '1'
python tools\run-plugin-tests.py agent-worktrees -k "owned_pr_rebase or pr_recovery or pr_break_glass or pr_rewrite or pr_publication_state or pr_publish_stale_tip or pr_partial_publish_guard" --allow-explicit-tiers --subsuite-timeout 1800 --plugin-timeout 1800
```

Use the exhaustive mode when changing replay authorization or its publication
adapters; unrelated PRs and ordinary promotion runs do not pay the matrix cost.
The same manual lane covers exact operator-recovery previews, advanced live
heads, backed-sync bookkeeping settlement, immutable source/lease races and
ordinary stale-tip reconciliation against disposable Git repositories. It
requires no live PR, credentials or effectful operator recovery.

Required pull-request CI is a fast regression gate, not the complete test
inventory. Its design target is a wall time below five minutes under normal
runner variance. This is not the runner's timeout: containment budgets such as
the 15-minute per-plugin ceiling remain safety limits for unusually slow or
explicit runs. A suite that cannot fit the required pull-request CI target must
provide a contract-focused smoke lane and move its exhaustive cross-products to
a scheduled or manually dispatched workflow.

- Gate specialized suites by changed paths so unrelated pull requests do not
  pay their cost.
- The existing artifact/toolchain, Python 3.10 compatibility, Windows composed
  artifact and Windows candidate-readiness lanes also cover their source inputs:
  root/nested `.gitattributes`, plugin and shared-library trees (including
  metadata and copied files), declared standalone consumers, changefiles,
  marketplace versions, materializers and their helpers, and canonical copied
  documentation. Both inline artifact selectors in `ci.yml` must agree;
  `tools/test_public_toolchain_source.py` checks positive and unrelated-path
  cases. `tools/test_promotion_python_artifacts.py` exercises the real producer
  hash/materializer/verifier roundtrip with offline wheel-encoding fixtures,
  including LF/CRLF policy and altered source, dependency, bundle and wheel
  bytes. These contracts do not normalize downloaded bytes or replace raw
  archive/wheel digest checks, and do not require an exhaustive portfolio for
  unrelated documentation changes.
- `tools/test_promotion_source_alias.py` uses real Git candidates, squash
  landings and real source-bound archives to prove that an unchanged version
  alias survives both a prior squash merge and a failed Main merge. Signed
  prior-index proof never waives current plugin-source or raw-byte checks.
- Before a workflow-only control activation, run the prepared file explicitly:
  `tools/run-python tools/test_release_publication_boundary.py --workflow <prepared-workflow> --base-branch-workflow <prepared-admission-workflow>`.
  It executes the literal merge, pause and control-generation admission code
  with bounded provider/Git fixtures. A legacy default controller is explicitly
  skipped, not credited as implementing the new boundary; fixture proof does
  not replace exact-candidate live CI and artifact qualification.
- Rehearse the existing merge-wait portfolio against that same controller with
  `tools/run-python tools/test_promotion_merge_wait.py --workflow <prepared-workflow>`,
  inside the normal bounded test supervisor. The fixture supplies the original
  qualification owner for successful cases; missing ownership still refuses
  before a provider call. Default legacy-profile results alone do not validate
  a newly preserved Main controller.
- Release-tool compatibility tests retain complete legacy-controller branches
  and execute the prepared source-owned graph when present. Before activation,
  the full tool portfolio must also pass with the actual controlled workflow
  overlays, not only the default Dev YAML. Include workflow-contract test modules
  invoked by native CI cells, such as Fleet Manager's admission/partition guard,
  as well as the release-tool portfolio. Source-policy assertions read the
  recorded Dev recipe; separate actual-controller assertions retain preserved
  admission, required coverage and deadlines. Native source-owned tests use the
  existing second Windows job without increasing either five-minute budget;
  unfiltered file partition assertions guard against lost cases.
- Keep one canonical implementation broad; sample external adapters at genuine
  divergence seams such as parsing, interoperability, security boundaries,
  atomicity, concurrency, and wrapper wiring.
- Preserve an explicit exhaustive mode for adapter implementation changes.
- Reuse bounded processes or in-process APIs when process startup is not the
  behavior under test. Concurrency and process-lifecycle tests must bypass
  pooling so they still exercise real process boundaries.
- When adding a large or subprocess-heavy family, state which lane owns it and
  measure required pull-request CI wall time. Do not make the default lane grow
  merely because the tests are individually valid.

The installation-context foundation follows a reference-versus-adapter model
for its most expensive matrices. The default suite exercises the complete
snapshot-provenance and installation-governance case corpora against the
canonical Python implementation, preferring its importable API when a Python
CLI process would duplicate the same contract. A smaller contract-focused set
keeps Python CLI, POSIX shell, and PowerShell parity, interoperability,
security-boundary, and atomicity coverage. Every exemplar's delegation wiring
is checked; repeated security behavior still spans both exemplar plugins and
both shell styles, while low-risk staged-CWD behavior defaults to the installer
with legacy-discovery support. Source-identity fixtures likewise run exhaustively
in-process against the reference implementation and use representative vectors
for external adapter parity instead of respawning every adapter for every
fixture. Set
`INSTALLATION_CONTEXT_EXHAUSTIVE_ADAPTERS=1` to restore the full CLI and
exemplar cross-products when changing an adapter implementation:

`test_posix_path_capture.py` covers lossless output assignment, comparison
failures, fast/fallback resolution and native symlink targets. Its synthetic
provider controls run under Git Bash too; native filename cases explicitly
require POSIX. Directory resolution, receipt-root validation and helper
bootstrap regressions in `test_installation_context_posix.py` compare actual
CLI results with the Python reference for one or multiple trailing linefeeds.
Windows skips those filename cases rather than claiming native qualification;
the on-demand `context` portfolio below supplies the native adapter lane.
The `path-captures` portfolio supplies bounded Linux/Windows path/reference,
bootstrap, digest and exemplar diagnostics. The unchanged selectors are
partitioned into `paths`, `producers` and `slots` jobs per OS, each with two
pytest workers and the same 20-minute bound; no case is omitted or duplicated
between those three families. Its POSIX receipt-validation
control compares the contribution base with the candidate and retains both
timings, so worker parallelism cannot silently substitute for investigating a
candidate-specific slowdown. It does not replace the exhaustive collection.
The complete `context` collection and manual-only `context-windows` collection
each use two isolated pytest workers with the same exhaustive adapter setting
and 90-minute bound. No test selector or failure limit shrinks those collections.
Installed exemplar fixtures use the release materializer for canonical
dependencies; completion controls hold real construction ownership and inject
failure only at the actual marker writer, with a positive downstream control.
Windows long-path controls exercise the shared Python owner's stable file
reads, exclusive directory creation and no-replacement completion publication
through the real PowerShell adapter, rather than resurrecting retired C# types.
They retain the 259/260/280-unit file/publication and 247/248/260/280-unit
directory boundaries, destination identity/content checks and long snapshot
parity.
Windows path comparisons separately cover ordinary and extended DOS/UNC
representations returned during concurrent directory creation. Canonical I/O
paths retain their extended spelling, while different roots stay distinct and
device-prefix spellings are not rewritten.
Concurrent slot controls retain the five-second lock-admission bound: a
confirmed busy reply is checked explicitly and retried once after the competing
publisher finishes, rather than assuming every contender must wait indefinitely.
CAS-negative controls prepare completed versions through the reference CLI
and exercise both actual native cutovers; native completion/cutover sequences
remain covered by rollback and interoperability controls. The slots diagnostic
also exercises the actual PowerShell cell-lock watchdog on POSIX.
That lock-wait control first inspects its prepared slot through the actual native
entry, then invokes the unchanged installer watchdog and kernel lock loop extracted
from that entry. This separates source/receipt setup from the four-second
lock-wait measurement, without mocking the process owner or native lock.
The native watchdog result, waiting/entry witnesses and outer bound remain
unchanged; the separate cell-transaction controls still exercise the whole entry.
Regular-file capture controls retain the two-second blocking-open watchdog,
settle its timer on cancellation and close inherited capture channels. Repeated
native captures preserve trailing bytes without paying every watchdog deadline;
the separate FIFO control still requires a bounded refusal.
Its expiry control also refuses cancellation against a timer already reaped by
the watchdog, retaining child custody only until the original wait settles.
Bootstrap drift fixtures explicitly model the publication decision as well as
context selection, including a denied-publication control. No-write PowerShell
hook checks use the bounded initialized host and retain every fixture file in
their byte comparison; console output is captured separately from its protocol.

```bash
INSTALLATION_CONTEXT_EXHAUSTIVE_ADAPTERS=1 \
  tools/run-python --with pytest -m pytest -q libs/installation-context/tests
```

Required PR CI executes the positively admitted unit packet, not
`installation_context_smoke`, native command/diagnostic matrices or a full
foundation suite. Generated payload checks and source guards remain separate
from runtime qualification. The complete installation-context adapter portfolio
runs nightly and on demand through `Installation context full`.

`Installation context native acceptance` retains the explicitly dispatched
Linux/Windows derived-diagnostic mode/pointer matrix and separately selected
PR-owner and Dispatch-delegation portfolios. Native Windows diagnostic cases
use `INSTALLATION_CONTEXT_POWERSHELL=powershell`; an explicitly requested
unavailable shell fails rather than silently supplying evidence. The Windows
derived-diagnostic step propagates both dependency-construction and pytest
failures explicitly. None of these jobs gates ordinary PR or promotion snapshots.
The legacy/no-pointer cell also runs Logger's two real-process command-removal
regressions once per OS: a held publication lease blocks a competing publisher,
and removal refuses a same-byte replacement file. They retain each platform's
command-family scope and run in this native lane, never in the subprocess-free
promotion-unit packet. Existing matrix and job budgets are unchanged.

`tools/test_installation_context_ci_scope.py` checks the current unit-only
boundary, explicit manual matrix/selector bounds and real PowerShell failure
propagation. The path detector remains a callable source contract; its presence
does not mean required CI runs the retired native jobs. Source-preserved
diagnostic, command-lifecycle and Vault first-use cases remain available for
isolated integration. The existing periodic inventory records unavailable
Windows container capacity and unenrolled portfolios; source presence, a
disabled job or a passing schema audit is not native qualification. See the
[portfolio boundaries](#test-portfolio-invariants) and
`tools/periodic-integration-inventory.json`.

Source-qualified catalog no-write cases invoke the unchanged PowerShell script
twice in one real, initialized host. Host-only initialization stops CLR startup
profile recording before the full-profile baseline; no product script is warmed.
Each invocation and host shutdown must preserve every file byte, directory, and
modification time. This measures diagnostic behavior, not the separate startup
cache writes made by fresh Windows PowerShell processes.
The owned case then changes the receipt and requires the next emission to
refuse it without writes. Command-binding launcher controls execute the real
isolated bootstrap/helper and separately retain unavailable-interpreter
fallback, helper failure, empty-response refusal, and opt-in stderr-only
tracing. An admitted launcher passes the helper in its first invocation;
helper failures must not rediscover or launch a fallback interpreter.

Run the relevant isolated integration suite when changing a runtime boundary;
required PR CI's unit gate is not that evidence. Fast structural/contract checks
may carry `@pytest.mark.guard` (marketplace + picker integrity, shipped-manifest
contract, binding invariants), but that marker alone does not admit a test into
the unit-only release packet.
