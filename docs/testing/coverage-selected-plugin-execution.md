# Coverage-selected plugin execution

Required Source CI currently runs the positively admitted unit packet through
`ci_pr_unit_reuse.py`; it does not run the historical full-plugin dispatch PR
pilot. Required promotion remains unit-only. The retained, explicitly invoked
`tools/run-coverage-selected-tests.py` supports `agent-dispatch` and reuses
`coverage_guided_selection.decide()` and the trusted main-history pointer /
Release-asset baseline. `agent-worktrees`' separate consumer remains shadow-only.
Changing this helper does not restore full-plugin integration to required CI
or enroll another profile. Independent manual/periodic lane admission remains
unchanged.

Coverage execution always unions exact diff-attributed test nodes,
the existing weighted-set-cover smoke floor (120 seconds of measured baseline
test costs in the historical pilot, T0-T2/untiered candidates), structural
`guard` tests, and every current eligible test without verified auditability
evidence. Changed or
new `tests/test_*.py` files run in full too. The smoke budget bounds only that
floor, never the implicated tests or complete invocation. Current debt limits
are 200 intervening commits and seven days. Curation uses compact line bitsets
and lazy marginal-gain ranking, with the same greedy score/cost/node-ID ties
and hard budget as the original algorithm.

Selected execution requires the baseline's actual measured commit. If a
selected test module changed between that commit and the candidate, the
producer adds the whole current module while retaining the originally requested
node IDs. New or previously unselected unauditable/unclassified tests are
retained from the current collection, even without baseline entries.
The collector emits repository-relative source keys with portable separators,
including when measured on Windows.

Diff attribution uses the merge-base's **old** changed line numbers, remapping
the earned baseline to that fork point rather than invalidating it against the
replacement being tested. Added lines, unrecognized/binary diff shapes, and
changes outside the attributed source scope remain explicit fallback triggers.
That fallback adds the measured smoke set without removing known implicated
tests, including when age or commit-volume debt exceeds its threshold:
remappable implicated tests remain additive to smoke. Legacy shadow consumers
retain their existing debt fallback. No usable baseline (including an unavailable
Release asset) visibly runs the full/default portfolio; it never means “guards
only” or zero tests.
An empty curated smoke floor is an error even when attributed tests remain.
The pilot CLI also refuses an absent plugin test suite, so full fallback cannot
become a successful no-suite skip.

`--selection-file PATH` on `run-plugin-tests.py` accepts a versioned JSON
manifest. Version 1 remains explicit manual exact selection, for example:

```json
{
  "version": 1,
  "plugin": "agent-dispatch",
  "nodes": ["tests/test_example.py::test_contract"],
  "files": ["tests/test_changed.py"],
  "include_guards": true
}
```

Coverage producers emit version 2, with `coverage_profile` and
`coverage_exclusions` in addition to those fields. The runner collects its
whole existing admitted file inventory, then excludes an unrequested node
only when its current auditability declaration and unchanged dependency
digests match earned evidence for the actual interpreter/platform profile.
Missing, legacy, malformed, partial or cross-profile evidence retains tests.
Coverage-selected subprocesses use the collector's fresh-cache, no-write
policy too; legacy version-1 exact selection keeps its existing behavior.
Existing tier/platform skips and manual opt-ins are not overridden.

Declare auditability independently of tier/effect/contract markers:

```python
@pytest.mark.coverage_auditability(
    "auditable", dependencies=["plugins/example/src/example/policy.py", "fixtures/input.json"],
)
def test_policy():
    ...
```

`dependencies` is a reviewed, complete repository-relative input closure,
including relevant Python helpers and configuration/data. The collector also
binds the test file and ancestor conftest/project configuration. Declarations
must be unique and well-formed; a tag alone is not execution proof.
`coverage_auditability("unauditable")` needs no closure; missing declarations
are unclassified and equally conservative.

The ordinary schema-v4 collector qualifies only the bounded T0/T1 in-process
families with no declared effects beyond filesystem. Every declared production
Python dependency needs runtime-context attribution, and an undeclared
runtime-covered source refuses qualification rather than trusting an incomplete
closure. Each collection chunk uses a fresh private bytecode-cache prefix and
disables cache writes, so timestamp/size-valid stale bytecode cannot substitute
for current source. The `python-inprocess/v2` profile rejects earlier evidence
that did not enforce this. Its bytes and all input digests must agree
before/after collection and at selection/execution. This is
not a claim of 100% line/branch coverage. A changed dependency file retains the
test even if line attribution is incomplete. Native/process/network/service
behavior has no qualification in this collector and remains always retained
inside its independently admitted lane; no native instrumentation is added.
The five pure selection-unit cases are the initial declared family. Required
unit-packet execution remains unchanged; that separate profile is not silently
enrolled by adding their tags.

Use one named plugin and no other selection mode. Paths must identify existing,
unlinked plugin-relative test files; node IDs must match collected items
exactly, including parameter IDs. Missing/renamed nodes, empty files, malformed
or empty evidence fail rather than silently deselecting everything. Selection
diagnostics report total counts and bounded samples; the manifest/decision
artifact retains the complete requested selection. The
portable validator rejects POSIX absolute paths, Windows drive/UNC paths and
drive-relative forms on every platform. Interactive `--test-file` still accepts
native relative Windows separators before normalization.
The contained invocation snapshots the validated manifest, neutralizes ambient and
project `addopts`, and retains the existing isolation and process-tree limits.
Ordinary unselected runs are unchanged. The hardened
`run_tests_in_devcontainer.py` wrapper accepts the same flag: it transfers only
validated manifest data into the disposable container, strips the selection
from dependency-only preparation, then executes it with networking removed.

For retained per-case results from the local contained runner, add
`--junit-dir <new-report-root>` to `run-plugin-tests.py`, including exact-selection
runs. Each plugin gets a fresh `<new-report-root>/<plugin>/` directory and one
`group-001.xml` (then `group-002.xml`, etc.) per attempted group. Existing plugin
report directories are refused before dependency preparation, so a retry must
name a distinct destination and cannot overwrite earlier evidence. The explicit
report option survives neutralized `PYTEST_ADDOPTS` and project `addopts` without
changing selected nodes, isolation, item deadlines or group/resource limits.
Reports survive owned sandbox cleanup and distinguish failures and declared
skips; an absent requested report cannot accompany a successful group result.
Partial reports do not establish group success or cleanup. Reporting is not
available for dependency-only preparation or listing and does not add a
devcontainer artifact-export mechanism.

The producer decision artifact records requested nodes, changed test files,
baseline generation, debt, fallback reasons, predicted smoke cost and attributed
line breadth. The coverage collection hook reports the complete current
retained/selected/excluded node sets, so inventory-only additions remain
auditable separately from producer requests and pytest pass/skip outcomes.
The CLI step summary contains bounded metadata. Complete invocation timing includes planning, dependency
preparation, execution and cleanup, not just pytest's test timer. Guard and
additional implicated/changed-file costs are not claimed to fit the predicted
smoke-floor cost.

Focused contracts live in `tools/test_coverage_selected_execution.py`,
`tools/test_coverage_fallback_equivalence.py` and
`tools/test_plugin_test_selection.py`. The first file's opt-in
`test_runtime_covered_regression_is_selected_and_fails` (`CGS_RUN_INTEGRATION_TEST=1`)
earns real runtime coverage, proves smoke alone cannot afford the detecting
test, and checks the selected clean/broken/repaired executions. The manual
proof requires `coverage` and `pytest-json-report` in the test environment.
Its private fixture reuses those declared dependencies while executing the real
collector driver and contained runner, rather than resolving packages inside
each test's deadline.

The existing manual `Installation context full` workflow's `coverage-selection`
portfolio qualifies these controls on Linux and Windows at the exact dispatch
SHA, including a strict audited subset, unknown/unauditable retention, a new
unmeasured test, unchanged T3 admission and a retained-test regression that makes
the real contained selected command fail. It has no PR/scheduled trigger and
does not expand required unit CI or qualify the deferred native prototype
tracked in #10209.
