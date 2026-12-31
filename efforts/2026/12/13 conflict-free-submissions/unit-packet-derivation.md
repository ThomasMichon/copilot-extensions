# Phase 1 — Derived Unit Packet

Back to the [effort](README.md).

## Why the manifest exists

#7269 made required PR and promotion testing a positive, in-process unit
packet. `tools/promotion_unit_tests/` holds only eligible tests, and
`tools/run-promotion-unit-tests.py` runs that whole directory once with
coverage. `tools/promotion-unit-manifest.json` adds four checked-in
declarations:

| Field | Size | Enforced by |
|---|---|---|
| `node_groups` | 11,607 test nodes in 408 files | `verify_observations`: collected nodes must equal the list; every node passes setup, call and teardown; no skips |
| `sources` | 1,657 path → SHA-256 (410 packet, 1,247 production and data) | `verify_sources` before and after the run ("unit source changed without admission"); imported or opened local files outside the list fail ("unadmitted local import closure") |
| `coverage_targets` | 617 production files | Coverage `include` list; targets must be admitted sources |
| `max_seconds` | 300 | Whole-packet budget (Windows-native 600) |

Consumers: PR evidence reuse (`ci_pr_unit_reuse.py`, keyed on the manifest
digest), promotion candidate composition (`promotion_candidate_units.py`
binds Dev bytes and vendored-copy origins), candidate qualification
(`qualify_promotion_candidate.py`, `candidate_qualification_receipt.py`), the
release-scope check (unit sources must ship), controller compatibility,
native lane selection and AST-guard impact selection.

Agents edit the file because any byte change to any pinned file fails CI
until its hash is recomputed and committed. No checked-in generator exists,
and the file is a single minified line, so two concurrent edits always
conflict.

## Objectives and their replacements

| Objective | Today | Derived replacement |
|---|---|---|
| Exact required test set | Enumerated nodes | The directory is the selection. Every node collected under `tools/promotion_unit_tests/` is required; collection errors, skips, xfails, a `test_*.py` that collects nothing and any non-passing phase fail. Ineligible tests live outside the directory. The run's artifact lists the nodes; the PR summary reports the count change against the base. |
| Import closure is eligible (no native loads, no unadmitted modules) | Enrollment review of the `sources` list | Runtime policy on the observed closure (imports and guarded opens): regular files inside the repository, shipped by release scope, and no extension-module loads from repository paths: the run wraps `ExtensionFileLoader.create_module` and refuses a repository origin before it loads, since Python raises no audit event naming the file first. The existing effects audit (`tools/promotion_unit_effects.py`) keeps refusing every active-run `ctypes` load regardless of location; validation includes an outside-repository library path. |
| Evidence binds exact bytes | Checked-in SHA-256 pins | Commit identity. The checkout must be clean (`git status`) at start and end, and the artifact records the commit (or candidate tree) and the files the run read. No per-file digests are stored or emitted. Promotion legitimately rewrites candidate files (version stamps, composed paths), so Dev and candidate bytes are not compared; each is bound by its own commit or tree. Where two files must hold the same bytes (a vendored copy and its canonical origin in the same checkout), compare the checked-out bytes directly, which also covers checkout transforms such as `.gitattributes` CRLF for `*.ps1`; validation includes a CRLF-transformed input. |
| Reuse of PR evidence | Commit identity plus manifest digest | Commit identity plus the derivation profile; earlier evidence is reused only when `git diff` from its commit to the new head touches none of the files it read and nothing under `tools/promotion_unit_tests/` (any added, removed or changed test changes the selection). Validation shows that adding a test forces fresh execution. |
| Candidate composition binds Dev bytes | Template from the checked-in file | Selection checked against the reviewed Dev test directory and in-file exclusions; closure from the run's list of files read; each candidate file read maps to a Dev origin through the composition routes (uv path sources, installer-engine references), and coverage of rewritten files maps to Dev lines through the existing development map and its in-run fingerprints. |
| Production coverage | Enumerated targets | Every `.py` file outside the packet directory that the run read and executed and that has statements, including test-named fixture modules that packet tests exercise; the existing per-test production-call check stays. Measuring the whole closure enlarges `coverage.json` (205 MB for a candidate, against 179 MB for today's listed packet), so derived packets carry their own 384 MiB file bound instead of the listed packet's 192 MiB, locally and in hosted artifact admission. |
| Budget | Field | Runner constant (300; Windows-native 600). |
| Unit sources ship to Main | Release-scope check over manifest names | Same check over the observed closure, against per-directory `.promotionignore` files. |

## Release scope as `.promotionignore`

Everything tracked ships unless a `.promotionignore` in its directory or an
ancestor excludes it, using gitignore syntax and negation. Each block of
patterns starts with a `#` reason line, which the reader requires. The root
file keeps today's allowlist: `/*` keeps every top-level entry on Dev, each
released root is re-included by name (`!/tools`), and `.changefiles` and
`efforts` are excluded by name; the checker reports a top-level entry that only
`/*` decides. Repeated shapes are globs where they apply: the root file holds
the vendored-copy test shapes (`/*/libs/*/tests`, `/*/*/libs/*/tests`), which
also cover generated `apps/` paths; `plugins/.promotionignore` holds `/*/tests`,
so a new plugin's suite stays on Dev without an edit; Agent Bridge's contract
directory names its own evidence folders. A deeper file can re-include what a
shallower one excludes.

The reader supports `*`, `?` and whole-segment `**`, and refuses escapes,
character classes and trailing `/`: release-scope queries name paths that may
not exist, so a pattern must match files and directories alike. Under the
Main-owned `.github` only the top-level decision applies.

Release scope is queried for paths Git does not track: generated
`apps/<name>/...` paths before they exist, and extracted source trees without
an index. The reader is therefore a path-query interface that evaluates the
per-directory files for any relative path. In a checkout, CI cross-checks it
against Git's own evaluation:

```
git ls-files --cached --ignored --exclude-per-directory=.promotionignore
```

Independently installed Manager readers load `tools/promotion-release-scope.json`
through `promotion_release_scope.load_scope()`, which returns `None` when the
file is missing; an older reader would then skip materialization filtering and
source-binding scope checks. The JSON files therefore stay as a mirror until
every supported Manager reader selects `.promotionignore`: new readers evaluate
both on every query and refuse a disagreement, and the CI checker compares them
on every tracked path. The patterns mirror collapses the 22 per-plugin entries
into `plugins/*/tests`, which installed readers already accept, so adding a
plugin needs no mirror edit either. Removing the JSON files is a later step
with mixed-version and rollback validation. Release scope is not itself a
conflict source (one change in the measured window), so this window costs
little.

## Delivery order

Main's promotion workflow passes `--unit-manifest tools/promotion-unit-manifest.json`
to the qualifier and publisher, which run from the Dev commit being promoted
(`reviewed-helpers`). The qualifier reads that file from the Dev checkout and
requires the candidate to keep its bytes. Keeping the workflow argument
unchanged avoids a separate Main controller transaction, so the qualifier must
accept an absent file before Dev stops writing it. No step may require a
contributor to commit a hash (`CONTRIBUTING.md`, "No same-PR hash pins").

1. **1a — Qualifier accepts commit-bound evidence.** When the Dev checkout
   has no `tools/promotion-unit-manifest.json`, `candidate-units-v3`
   qualification takes the run's collected nodes and files read from its
   packet and checks them without per-file digests: the candidate stores no
   manifest either; Dev and candidate keep the same test files; every
   `test_*.py` directly in the packet directory contributes a passing node;
   the packet is anchored to the Dev SHA and candidate tree; every candidate
   file read maps to a Dev origin and vendored copies equal their origin;
   coverage maps to Dev through the development map; the release helper
   contract is bound; files read are tracked, regular and released; and the
   budget fits. With the file present, behavior is unchanged. The runner
   gains the matching derived mode (whole directory, files read recorded,
   no digests) for local probes; PR CI keeps the manifest until 1b. New
   logic lives in `tools/promotion_commit_units.py`, fully typed. No
   workflow change. Promotion keeps the manifest path until 1b, so before
   1b a local probe composes a candidate from a manifest-less Dev commit and
   qualifies it, and the next real promotion confirms the unchanged path.
2. **1b — Runner derives; file retired.** The runner collects the whole
   directory minus in-file exclusions, records the commit and the files it
   read, and emits no per-file digests. The same PR deletes
   `tools/promotion-unit-manifest.json`, moves files that must not run out of
   the directory, and moves its other readers (PR reuse by `git diff` over
   the files read and the whole test directory, so an added test forces a
   fresh run; release-scope and controller checks, native-lane and
   AST-guard selection) to the packet directory or the run artifact, and
   updates `TESTING.md`, `docs/pipelines.md` and contributor guidance.
3. **1c — `.promotionignore`.** Per-directory files and a path-query reader
   become the source of release scope; the JSON files remain, checked for
   agreement, until supported Manager readers select the new form.

Rejected: storing the manifest one entry per line. Replaying the 146 manifest
conflicts that way leaves 74 still conflicting (adjacent sorted entries and
shared insertion points), and the file grows to 1,063,396 bytes, over the
repository's 1 MiB file cap.

## Open questions

- `test_candidate_workflow.py` and `test_unittest_lifecycle.py` sit in the
  packet directory but are never collected (14 cases), and 68 more cases in
  admitted files are deselected: 82 collected cases are not admitted. 1b must
  run them, exclude them in their own source, or move them out.
- Resolved in 1a: the vendored-copy origin rule (candidate path → canonical
  Dev path) is computed from the composed uv path sources, followed through
  nested library declarations, and the installer-engine references, not the
  template.
- The listed packet's `coverage.json` is already 179 MB of its 192 MiB bound
  (line contexts are 99.5% of it). 1b retires that path; until then its
  headroom shrinks as tests are added.
