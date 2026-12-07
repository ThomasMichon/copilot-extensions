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
| Import closure is eligible (no native loads, no unadmitted modules) | Enrollment review of the `sources` list | Runtime policy on the observed closure (imports and guarded opens): regular files inside the repository, shipped by release scope, and no extension-module loads from repository paths. The existing effects audit (`tools/promotion_unit_effects.py`) keeps refusing every active-run `ctypes` load regardless of location; validation includes an outside-repository library path. |
| Evidence binds exact bytes | Checked-in SHA-256 pins | The checkout must be clean at start and end. The artifact records the SHA-256 of the bytes the run actually read, separately from the Git commit that identifies the source revision. Checkout can transform bytes (`.gitattributes` gives `*.ps1` CRLF), so the binding never substitutes blob IDs for consumed bytes; validation includes a CRLF-transformed input. |
| Reuse of PR evidence | Commit identity plus manifest digest | Commit identity plus the derivation profile and packet-tree ID. |
| Candidate composition binds Dev bytes | Template from the checked-in file | Template from the Dev run's artifact, verified against the clean Dev checkout. |
| Production coverage | Enumerated targets | Every production `.py` file in the observed closure; the existing per-test production-call check stays. |
| Budget | Field | Runner constant (300; Windows-native 600). |
| Unit sources ship to Main | Release-scope check over manifest names | Same check over the observed closure, against per-directory `.promotionignore` files. |

## Release scope as `.promotionignore`

Everything tracked ships unless a `.promotionignore` in its directory or an
ancestor excludes it, using gitignore syntax and negation. Each pattern carries
a preceding `#` reason line, which the checker requires. The root file covers
today's `excluded` entries (`efforts/`, `.changefiles/`); plugin and library
directories carry their own `tests/` patterns.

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
source-binding scope checks. The JSON files therefore stay, with a CI check that
they and the `.promotionignore` files agree, until every supported Manager reader
selects `.promotionignore`. Their removal is a later step with mixed-version and
rollback validation. Release scope is not itself a conflict source (one change
in the measured window), so this window costs little.

## Delivery order

Main's reviewed controller reads the checked-in manifest from the Dev
checkout and requires the candidate to keep its bytes. The promotion run that
carries a Dev change uses Main's controller, so Main must accept the derived
form before Dev stops writing pins.

1. **1a — Controller accepts derived evidence.** When the Dev checkout has no
   `tools/promotion-unit-manifest.json`, qualification takes its template from
   the run's own packet manifest and verifies it independently: every source
   matches the clean Dev bytes, every `test_*.py` in the packet directory was
   imported, sources ship under release scope, and the budget fits. With the
   file present, behavior is unchanged. No workflow change. Promote to Main.
2. **1b — Runner derives; file retired.** The runner computes selection,
   closure, coverage and budget and emits the same evidence schema. The same
   PR deletes `tools/promotion-unit-manifest.json` and moves its other readers
   (PR reuse identity, release-scope and controller checks, native-lane and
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
  packet directory but contribute no enumerated nodes. Collection still
  imports them, so 1a's completeness rule holds; confirm before 1b whether
  they should move out of the directory.
- Confirm the vendored-copy origin rule (candidate path → canonical Dev path)
  can be computed from byte equality and the existing sync declarations
  rather than the template.
