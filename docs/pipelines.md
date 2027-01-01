# CI/CD Pipelines

This is the mechanical reference for how a change actually moves through
this repo: the automated gates a pull request passes before it merges to
`dev`, how `dev` promotes to `main`, how to preview a pending release
without waiting for a real promotion, and the complete list of scheduled
and reactive automation this repo runs. `CONTRIBUTING.md` owns contributor
*process* (how to open a PR, the review-verdict waiting loop, documentation
requirements); this doc owns the *infrastructure* those steps run on top
of — link here rather than restating any of it. Before adding or changing any
workflow under `.github/workflows/`, apply
[GitHub Actions workflow efficiency](patterns/github-actions-workflows.md) and
run `python tools/check-workflow-hygiene.py`.

## Branch-only local publication

The repository pre-push hook and installed Worktrees shim perform branch/ref
policy only. The shim embeds the existing resolved PR/protected-branch policy
at normal hook installation; rerun the existing hook installer after changing
that policy. Installing a payload alone does not refresh a previously installed
shim. Pre-commit is unchanged.

| Validation outside automatic local publication | CI owner |
| --- | --- |
| `check-no-internal-identifiers.py`, including local live sweeps | Trusted `workflow-lockdown-guard` required job: pinned PR base/head, existing repository-secret denylists, `--ci` sanitized output and live sweeps disabled |
| `check-large-files.py` (already removed from local hooks) | Same required job: resulting file blobs in the pinned PR base/head final diff; preserve the existing source-CI and explicit full-audit lanes, without complete object-history scans |
| Generic `validate_hook`, `validate_paths`, legacy `tools/worktree/validate-core.ps1` | Adopting repository's required CI: move its command/contract there before adopting this policy; this source repository configures none of these hooks |
| Contract/install, module-size, lint, version/changefiles, documentation, structure and vendor checks | Existing `ci.yml` `checks` job; these were already outside this repository's pre-push path |

The trusted required workflow checks out only `github.workflow_sha`. Candidate
commits are fetched/read as inert Git objects, never checked out or executed.
The required job fails on either publication-validator failure. As with other
`pull_request_target` changes, this new coverage becomes live only after the
workflow is promoted to `main`; a green check from the older definition does
not prove it ran. Do not activate the revised repository/managed hooks before
that trusted `main` definition is available. Landing source on `dev` is not
hook-activation or installation authority. Do not mistake `PR gate (required check)`'s name for live
ruleset enrollment: inspect the provider rules.

Worktrees no longer executes custom/core/legacy source validation during
`push-changes` or finalize's publication path. Existing explicit validation
commands remain available. Explicit review/scope policies, claims bookkeeping,
clean-source/ref custody, required PR policy and remote merge gates are not
disabled. No claims backend or network call is added to pre-push. Preserved
foreign hooks still run; branch-only managed hooks cannot promise that an
unknown chained hook is fast.

Direct publication also omits the automatic anchor-hygiene inventory
(untracked-inclusive status, stash listing and upstream-history count).
These are machine-local maintenance diagnostics, not CI source validators;
`anchor-check` remains their explicit owner. Source-workspace cleanliness,
expected-branch/ref checks and Git's non-forced checkout/fast-forward refusal
remain in the publication path to preserve local work.

## Standalone PR job admission

The mixed-Python native workflow routes an edit confined to
`libs/agent-procutil/tests/test_darwin_caller_owned.py` to its macOS
qualification and evidence check. The production adapter remains a shared
input, and unknown paths, unavailable diffs and manual runs still select
the full native portfolio. Edits confined to `test_daemon_instances_linux.py`
or `test_daemon_python_selection.py` in `libs/agent-procutil/tests/` select the
existing command-bootstrap jobs, including their native evidence checks.
The selector retains both paths of a rename.

The existing manual `installation-context-full.yml` workflow additionally accepts
`portfolio: foundation` for bounded Windows/Ubuntu foundation construction and
custody qualification. Its scheduled/default `context` portfolio is unchanged;
the two portfolios do not run together. This explicit integration lane has a
25-minute per-host job deadline and is not a required unit-only PR or promotion
job. Separate bounded foundation/adapter and actual cold first-use portfolios
qualify Windows/Linux Python-free genesis and the adopted Vault command/bootstrap
paths. Each keeps the runner's 900-second aggregate and storage caps; one-file
sub-suites release private acquisition/runtime fixtures between modules.
This does not qualify macOS or authorize a host rollout.

Source CI contains three jobs: operational `checks`, combined impact/execution
in `unit-tests`, and `pr-gate`. Only PR events publish the fixed required name
`PR gate (required check)`; other events select `Non-PR CI summary` instead.
For first-attempt same-repository title/body-only PR edits (`run_attempt == 1`,
`action == 'edited'` with `changes.base == null` and `changes.title` or
`changes.body` present), `ci.yml` coalesces concurrency into a dedicated per-PR
`metadata-<ref>` group with `cancel-in-progress: true` (isolated from
executable CI and retries) and skips `checks` and `unit-tests` without
allocating their runners, while checkout-free `pr-gate` verifies through the
read-only GitHub API that an actual executable PR CI run on the exact open PR
head SHA and base ref/SHA passed all three jobs (caching completed metadata-run
classifications, paginating run history, waiting boundedly within its 15-minute
timeout if one is in flight, and failing closed if prior CI failed, is missing,
or head/base moved). Rerunning all jobs on a metadata-only workflow
falls back to full executable CI (including after `dev` advances). A
failed-job-only retry that retains both skipped jobs still verifies the
exact head and base against executable CI; it does not run those jobs.
Use an all-jobs rerun if that evidence is missing. Base-branch
retarget edits, fork PRs, and missing or unrecognized `changes` payloads fail
closed and run full CI.
GitHub can retain the unevaluated name expression for an already skipped job;
that check remains distinct from the protected PR context.
The aggregate's PR admission and required guard/unit-evidence checks are unchanged.
The unit job has a ten-minute outer deadline covering checkout, tooling,
qualification and evidence upload. The admitted packet retains its separate
300-second execution cap; the outer deadline does not extend that cap or any
native test budget. The trusted workflow guard rejects both a shorter
enclosing deadline and an unreviewed expansion.
The unit job
reads the actual PR base/head diff before installing test tooling or executing
tests. Markdown-only changes have no executable coverage overlap and select
no unit tests, including nested plugin documentation, skills and root policy
documents. Unknown, code or
configuration impact runs only the positively admitted unit packet.
PR impact uses the merge base of the exact event base/head commits, matching
the provider's PR change set even when the target branch advances. Comparing
the two tips would incorrectly include unrelated upstream code as a reverted
change. Push impact retains its before/after comparison. Missing common
history is a failure, never an empty-change result.
It never falls back to standalone services, fleet, native or general plugin
suites. Guards and the unit job remain independent and parallel. Combining
impact and execution removes the separate planning runner and duplicate
checkout without placing unit execution behind guards. The aggregate requires
both jobs to succeed, a valid selection, and the actual qualification step's
`success` or explicit `skipped` outcome matching that selection. Selected
qualification additionally identifies fresh execution or verified prior
execution, the producing run/attempt and the canonical packet digest.
Job success alone is not unit-execution evidence.

For repeated PR inputs, `tools/ci_pr_unit_reuse.py` may reuse a successful
packet only for the exact repository/PR, source/merge/base, workflow, manifest,
hosted image, interpreter, installed dependency bytes and sealed child
environment. The PR unit child receives no credentials or event-dependent
environment; no intervening dependency installation occurs between binding
and execution. The unit job alone receives read-only Actions access.
A bounded lookup verifies the original successful run/attempt/job, actual
fresh qualification and upload, immutable provider archive and unchanged
three-file coverage packet. Missing, incompatible, expired, failed or
unavailable proof executes fresh units; it never manufactures skipped success.
The complete bounded current-head inventory contributes a qualification epoch:
retry attempts and non-success outcomes change the key even on lower-ID runs.
Unknown or truncated history retains fresh execution. This does not infer
attempt chronology from run IDs or mutable update timestamps.
Only fresh execution uploads a reusable artifact, preventing reuse chains.
Artifact names include their producing run/attempt. A failed-job-only retry
may retain an already-successful unit job from an earlier attempt of that
same immutable run; future attempts and another run's unverified outputs
remain rejected.
Whenever a rerun actually invokes the qualifier, it executes fresh units
without looking up old success. Mandatory checkout validation precedes every
optional reuse/toolchain fallback.
Current guards/metadata, base-retarget handling and the required aggregate
remain independent. Manual CI and every Main release still execute units;
this PR-only reuse neither changes nor supplies promotion qualification.

Source CI jobs exclude closed pull requests, including post-merge description
edits whose deleted feature head may no longer be fetched. Open-PR edits remain
admitted so base retargets still receive source checks, units and the required
aggregate. Push and manual admission are unchanged. The trusted-CI contract
binds this exact job-level exclusion; missing state does not silently skip CI.
Trusted metadata-only departure checks remain independent.

The nonblocking marketplace-isolation inventory runs on pushes and manual CI,
not again on each PR update. Admitted Dev-push executions retain that diagnostic;
strict source guards and required validation remain in PR CI. A cancelled or
superseded execution is not diagnostic or test evidence.

Before the Agent Bridge contract guard, CI explicitly acquires each HTTP-47
through HTTP-52 packet's exact captured source commit from the
CI-selected, credential-free HTTPS repository URL when it is not already
available. The separate bounded
`tools/prepare_bridge_contract_evidence.py` step accepts only a full commit ID,
does not change checkout, refs or `FETCH_HEAD`, and fails visibly if acquisition
or verification fails. A normal full branch checkout can omit a squash-orphaned
capture checkpoint. The checker itself remains offline: it still validates
complete historical inventory and content-addressed blobs, never regenerates
capture evidence, and does not waive a changed or unprovable closure.

The checks job independently selects its tracking-write, headless-launch and
asyncio-timeout AST scans from the pinned diff. Known narrative PRs and changes
limited to direct Python files in `tools/promotion_unit_tests/` omit the
group: these inputs are outside all three scanners' read roots. Unit selection is unchanged and still executes
the admitted packet for packet-file changes. Other, nested/lookalike, mixed,
production, scanner/policy and workflow changes retain complete scans; empty
evidence, push, manual and unknown events always run them. Invalid or
unavailable diff evidence fails the job, not a success-shaped skip. All other
code-focused guards share the same conservative impact classification:
version/install/runtime contracts, Bridge source closure, generated-file and
vendor checks, source hygiene and Ruff do not run for Markdown-only diffs.
Push guard selection also uses its exact before/after diff; manual, unknown
events and an absent initial-push base retain code checks. Invalid or
unavailable diff evidence fails rather than claiming no overlap. Source-to-doc
renames retain the deleted source path and therefore cannot skip validation.

Markdown changes still run release changefile lint, skill/effort/vision structure, documentation and
runbook lint, file-size limits, workflow policy and gh-aw Markdown pin/version
checks. The checks job and fixed-name required aggregate remain present.
Markdown skills and instructions are shipping payload even without executable
coverage overlap; their required changefile/version bump must not be skipped.
The aggregate accepts only an explicit unselected/skipped unit result without
fabricated coverage or reuse evidence; it does not mistake missing coverage for
proof that executable changes are untested. The ungated trusted-CI guard binds
both selectors and the conditional scan commands.

Push CI performs source-policy admission without repeating promotion's unit
execution. Manual CI runs the same admitted packet, not the old full portfolio.
The retired self-hosted PR workflow is a manual routing pointer; payload-CWD
native execution is explicitly unenrolled pending a container route.

Unit evidence is commit-bound: the run selects every case collected under
`tools/promotion_unit_tests/`, records the commit and the files it read, and
admits those files by policy (tracked, regular, released). No checked-in
inventory or per-file digest exists, so editing a source the packet reads needs
no other file change. PR reuse requires the same commit and toolchain; the
unit job also binds the helpers of Main's active release controller to the
packet, which the checks job did from the retired manifest. Those helpers need
the same positive decision coverage as the checkout controller's; an import
alone does not qualify them. A packet file
that re-exports original cases excludes the ones that cannot run in-process, or
that use unittest `subTest` (evidence admits one call phase per case), in its
own source: a module-level `PROMOTION_UNIT_EXCLUSIONS` maps each node name
relative to the file (`Class::test[param]`) to its reason. The runner deselects
them and fails when an entry names no collected node or gives no reason. The
excluded cases still run in their original suites.

See [the unit packet reference](testing/unit-only-promotion-packet.md).
The [reviewed burndown](../efforts/active/dev-branch-release-pipeline/promotion-burndown.md)
owns the migration and completion gate. Source CI changes do not activate,
resume or bypass Main's separately governed controller. Inspect its actual
state and qualification rather than inferring either pause or activation from
the source-CI layout. Historical full-candidate descriptions below are not
instructions to reactivate those integration gates.

### Composed-candidate promotion receipt

The source promotion declaration owns its independent source-unit transaction.
Its governed Main control must pin reviewed helpers and qualification evidence;
combining source-CI jobs changes neither that transaction nor its authority.

The Source controller proposal freezes the stamped, vendored candidate before
release execution. `compose-candidate` runs the existing composer once and
retains its exact Git commit, content tree, admitted Dev/Main inputs and
preparation time in a bounded `candidate.bundle` / `candidate.json` transport.
Every consumer also requires the candidate SHA emitted by the composition job;
internally consistent replacement transport data cannot select another object.
Units, native Windows Resume qualification and the unsigned artifact build
independently import those objects.
Artifact validation and publication consume the same frozen object; they do
not recompute version allocation or vendoring after tests. A changed Main base
requires a new admission, not a silent restamp.

`source-units` retains its provider job identity but executes the fixed Dev
inventory on candidate bytes using the explicit
`copilot-extensions.promotion-candidate-units/v1` manifest. Declared materialized
uv copies extend the admitted import closure, never the test-node inventory or
five-minute budget. Attestation requires successful units, native Windows Resume
qualification and the unsigned build. `qualify-candidate` uses `candidate-units-v3`, validates the
candidate hashes and development correspondence against both authoritative
source roots, and checks the original successful job/upload/immutable archive.
It never dispatches candidate CI.

`native-resume-windows` is a separate, mandatory fifteen-minute Windows job for
every composed promotion candidate, not an impact-selected PR test or part of
unit coverage. It imports the same frozen candidate and uses the existing
hash-pinned PSMux 3.4.0 dependency. The contained native packet starts four
concurrent admitted cold Resume plans with PSMux prewarming enabled and disabled. It
requires the production launcher, copied pane/startup readers, exact child
arguments, acknowledged consumption, terminal attachment, detach without
termination and owned child retirement. Engine plan resolution and the final
Copilot setup/model process are finite private fixtures. Initial commands,
directories and environment overrides prevent PSMux warm-server reuse, so these
cases do not claim warm adoption. This does not qualify
authentication, inference or an operator's existing sessions.
Failure, cancellation or skipping prevents artifact attestation and promotion;
JUnit evidence is retained separately. The source-unit receipt remains
`candidate-units-v3` and never represents this native execution as unit evidence.
As with other controller changes, this gate becomes live only after its
independently reviewed Main workflow transaction; merging the source proposal
into Dev alone does not activate it.
Before activation, `installation-context-full.yml`'s explicit `resume-pane`
portfolio runs the same native packet at an exact source ref, independently of
the existing `generic-mux` portfolio.

Raw candidate line coverage remains in the three-file packet. Its separate
development projection is bound to Dev bytes, candidate bytes, tree and copy
origins. Exact copies map directly; recognized same-line version assignments
leave the changed statement unattributed. Unsupported rewrites and shifted
regions remain explicitly unmapped. Copy contributions are retained before
unioning Dev coordinates. No projection asserts that raw Dev bytes, branches
or functions executed.
The manifest binds the entire admitted closure, but coordinate maps cover
observed production files only, not every unexecuted vendor copy or test file.

Coverage is generated evidence, not checked-in source. The collector and hosted
archive verifier share a 192 MiB unit-evidence per-file bound, including PR
reuse and release retention. Source files, manifests outside the unit packet
and qualification receipts retain their 128 MiB limits. The three-file packet's
384 MiB expanded total and its 384 MiB + 64 KiB transport bound remain unchanged,
as does the retained release-evidence ZIP's 512 MiB + 64 KiB bound. Exact packet
membership, source hashes, context completeness and the five-minute execution
budget are unchanged. Commit-bound (derived) packets measure every module the
run executes, so their files carry a 384 MiB bound (1,152 MiB per packet)
instead. The qualifier's hosted admission selects it when Dev carries no unit
manifest, PR reuse for every packet it admits (all derived), and the release
publisher from the qualified receipt's derived unit profile; the retained ZIP
keeps its own bound.
Candidate packets retain every raw file/line/context hit and the complete
byte-bound development mapping. The verifier reconstructs the development
projection from those inputs rather than requiring its redundant raw-copy,
per-copy and aggregate views in `coverage.json`. Historical packets carrying
the expanded version-1 projection still require an exact comparison with that
reconstruction. The evidence encoding, byte bounds and raw-file digest binding
are unchanged. Producer and verifier are selected together from the admitted
source revision; an older verifier that requires the expanded field refuses
a new compact packet rather than accepting weaker evidence.

After qualification, the existing publisher attaches the exact three packet
files and canonical `qualification.json` in one deterministic ZIP to the same
Dev-owned `python-artifacts-<Dev SHA>` GitHub Release. Its immutable filename
binds Dev, candidate and archive SHA-256. Upload never clobbers an asset; an
existing or newly uploaded asset must pass consumer-authority raw-byte readback
before the publication receipt can enable Main merge. The receipt also binds
the retained evidence identity. No generated report, packet or archive is
added to the Source or generated Main tree.

The current candidate-unit publisher additionally requires a self-contained ZIP
of **every tracked blob in the final candidate tree**, including metadata,
admitted Main controls and materialized first-party sources. Raw Git object
batches avoid `git archive`'s `export-ignore` and `export-subst` transformations.
The verifier reconstructs the exact Git tree from member bytes and modes,
without extracting files or following source links. Link resolution uses the
complete in-memory graph, including case-equivalent references; chained
escapes, cycles, more than 40 traversals or literal targets over 4096 bytes
fail closed. Unsupported submodules and unsafe/ambiguous paths are refused.
The archive keeps
the 512 MiB asset bound that installed release discovery admits. The expanded
tree may reach 1 GiB, because generated Main content is larger than its
compressed archive. The bounds also remain 128 MiB per file and 100,000 files.

An external canonical source manifest binds that full tree, Dev, candidate,
Main base, current controller, qualification digest and the **whole unchanged
source-index digest**, including any optional profiles. It records the archive
digest without being added to the tree it describes. Both subjects receive
fresh trusted-Main attestations and immutable hash-named assets on the same
Dev-owned release. The existing publisher verifies the exact subject signatures
and independent raw-byte readback before including them in its publication
receipt; missing subjects or failed readback cannot enable the final Main PR.
This does not reinterpret the signed index's existing `content_tree` or
authorize another candidate, controller, runtime profile or package build.
The Dev tag's automatic archive and an incremental candidate Git bundle are
not substitutes for this complete-source proof.

The source helper also supports **early original-build retention**, before a
qualification receipt exists. `promotion_source_archive.py --build-candidate
<commit>` retains that exact Main-child Git tree against the original signed
source index. Its external `copilot-extensions.promotion-build-source` manifest
has no qualification digest and cannot be consumed as qualified final source.
The Main base is read from the pinned candidate's single-parent Git header;
schema-v2 indexes continue to omit any Main-container binding.
After both subjects receive trusted-Main attestations, the existing publisher's
`prepare --build-source-dir <directory>` verifies them and adds immutable
`promotion-build-source-…zip` / `promotion-build-manifest-…json` assets to the
same Dev release, with independent raw readback. The original code/index bytes,
release owner and tag are unchanged. This optional source support does not
activate Main, approve artifact reuse after a control change, issue a landing
publication receipt or replace the final candidate archive/admission.

Readiness and frozen-code reuse recognize only the bounded, hash-named
supplementary evidence namespace for that same Dev release (at most 64
retained packet/build-source/final-source/manifest assets in total). They retain earlier immutable
generations without overwriting them. This data namespace grants no code-execution or
qualification authority. The separately attested code/index inventory remains
exact; foreign, malformed, duplicate or arbitrary extra assets are refused.
An already complete pre-merge artifact release reuses the validated inventory
for raw readback instead of listing it twice. The release ID and tag are checked again
after readback; any upload still requires fresh verification.
Actions artifacts remain the original producing-job evidence, while the
release copy retains the verified packet after Actions retention expires.
Candidate release creation backs off once for an explicit GitHub rate limit
with a usable provider delay or exhausted-quota reset, inside an eight-minute
create budget. It rechecks the exact tag and source before retrying; a
matching release found during the wait is reused and still requires raw
readback. A longer or unclassified denial does not authorize another write.
An ambiguous supplementary upload timeout or explicit provider rate limit
triggers a fresh release/tag and immutable asset inventory check. A timeout
allows a bounded backoff and one retry for assets still absent; a rate limit
allows that retry only when its advertised delay fits the short retry budget.
Supplementary uploads target the verified release ID's GitHub upload URL
directly, without resolving the tag again on the writer path. A 404 on a
recently published release receives the same bounded retry only after
rechecking the exact ID, URL, tag and admitted immutable inventory.
Already uploaded assets are never replayed, and raw-byte readback is still
required before the publication can qualify.

Source support does not itself activate Main. Its independently reviewed
controller selects the active qualification contract.
Historical raw-source and legacy-CI packets retain their original verification;
neither can be relabeled as candidate execution.

### Source-coherent release implementations

The source workflow proposal derives implementation revisions from existing
admission, not a manually maintained helper-version constant. The read-only
bootstrap uses the exact executing `github.workflow_sha`. After Main resolves
and ancestry-checks live Dev once, downstream helper checkouts use that full
immutable `needs.gate.outputs.sha`, matching the release's source input.
Neither mutable branch names, dispatch payloads nor the generated candidate
select implementation code. Helper checkouts do not persist credentials.
The signer retains its existing successful source-unit prerequisite; Main
still owns job privileges, pause, lifecycle, publication and exact-head landing.

`promotion_release_helpers.py` discovers direct and indirect helper commands
from both the development recipe and preserved Main controller, then resolves
their repository-owned static import closure and registered dynamic build inputs
as data. A new controller command cannot remain outside qualification merely
because it was absent from an older entrypoint list. Qualification requires
their byte admission, coverage enrollment for release-tool decision bodies,
and actual test-call hits inside executable function bodies, not module
initialization or definition lines reached by an import inside a test. Registered
native compiler source is hash-bound data, not an executable unit or a coverage
target. Real build/compiler behavior remains separate development validation.
Synchronized executable copies borrow only their canonical origin's coverage;
every run first verifies both admitted hashes and hard-refuses byte divergence.
Self-file-relative `spec_from_file_location` implementations also join source
and decision coverage regardless of directory or earlier static-import traversal;
unresolved loaders, aliases and rebinding are refused. The native build `exec`
exception is restricted to its exact source-bound site and declared input
bindings, not all executable loads in that module.
Dynamic module-import aliases use lexical provenance too; renaming a loader
cannot hide an unadmitted dependency.
The existing Windows retention guardian retains its separate runtime-actor
contract: its exact legacy adapter/resource-call shapes or complete pinned
retained-source actor are recognized as external runtime loads, never as
qualified repository helpers. The retained Windows presentation extension is
qualified as a structural delta against the already admitted short-slot actor.
The loader checks the event, activity observation, settlement and notice
changes at their required AST sites, then verifies that its projection
matches the existing historical fingerprint. The candidate itself remains
bound to its tested Git commit. This path adds no fingerprint for changed source; only bounded literal
notice text can vary within the extension. The projection never runs or
modifies the original AST, and unknown changes still fail admission.
Fingerprints omit empty definition `type_params` fields absent before Python
3.12 and retain empty-list dumping on Python 3.13. Nonempty type parameters and
other string constants remain significant. Release implementations cannot
invoke the private loader interface.

Source PR guards compare helper-required CLI inputs and complete-source
construction/attestation/publication against both the prepared proposal and
the actual immutable Main controller, each against its own discovered helper
inventory. A helper used only by Main cannot escape its interface check.
Unsupported helper-bearing shell command substitutions fail explicitly, even
beside a later valid invocation; they cannot hide a missing required input.
An incompatible prepared proposal fails.
A compatible prepared proposal with the explicit legacy pinned-helper Main
generation reports
`active_compatible: false` and the required separately reviewed Main bootstrap;
it never claims activation. After source-coherent Main selection is active,
an interface mismatch is a failing source gate, not another bootstrap warning.
Required inputs are checked against each invocation's own arguments, including
the promoter's literal base argument array and exact `runpy` trampoline;
comments, adjacent commands and conditional additions cannot supply them.
Unsupported shell or loader forms fail visibly rather than becoming an
unverified compatibility result. This catches new required inputs before release
without requiring a pin update. Controller-policy changes still need Main
review. Mode-dependent publisher inputs are declared once and used by both
the actual CLI validation and the compatibility checker; making an optional
argparse field mandatory for a publication mode cannot bypass that check.
Implementation discovery also includes the promoter's indirect `runpy` call.
Main activation and live release proof are tracked in
[Phase 9e](../efforts/active/dev-branch-release-pipeline/source-coherent-release-implementations.md).

Chat's enrolled package initializer resolves its version from distribution
metadata, with a source-project metadata fallback when uninstalled. Its
registered version contract forbids a checked-in Python version literal:
ordinary Main seeding and changefile allocation must not change imported unit
source bytes. All enrolled Python files and the raw byte-equivalence verifier
remain required; no version normalization or source omission bypasses that
verification.

Job-only retries retain the original producing attempt and archive rather than
rerunning units or demanding that the still-executing controller already be
complete. Publication revalidates that exact packet and source composition.
The checkout-free, nonadministrator merger rechecks the trusted Main generation,
original successful job/upload/archive and required checks before its exact-head
write. Existing publication/readback, active-PR ownership and source tagging
remain separate production operations. Main's proposed CI is metadata-only;
neither that status nor a skipped integration lane is unit qualification.

## Python artifact-builder toolchain policy

Candidate **runtime** dependency inputs are generated separately by
`tools/bundle_lock.py`; see [candidate release-lock inputs](../bundle/README.md).
They are inert constraints, not an approved runtime lock or the builder's
toolchain lock. Generation does not resolve, publish or install dependencies.

`tools/build_python_artifacts.py` can run standalone and is also invoked by
promotion's credential-separated `build-python-artifacts` job. Its default
`--toolchain-source governed` requires a
configured non-public HTTPS default UV feed. A second per-host environment
allowance is not required: the legacy
`BUILD_PYTHON_ARTIFACTS_TRUSTED_INDEX_HOSTS` value is ignored. Named-index
authentication, exact index pinning, TLS verification, source/artifact integrity
and package-age checks remain unchanged. Native source profiles retain duplicate
references to the identical selected index and credential identity but reject any
different supplemental index or credential identity. There is no automatic public
fallback.
Public promotion runners may explicitly choose
`--toolchain-source seasoned-public --toolchain-min-age-days 7` (seven days
is the default). This exception applies only to the build toolchain:
`setuptools`, `wheel`, and `packaging`, never managed-device runtime
dependency resolution or published third-party wheels.

Hosted validator provisioning also hash-pins `packaging`; its binary-only,
hash-checked install accepts `ARTIFACT_VALIDATION_INDEX_URL` as an explicit
feed override, defaulting to the public tooling index on public runners.

First-party artifact builds use a fixed ZIP-compatible `SOURCE_DATE_EPOCH`
instead of the host's source or build timestamps. This removes one source of
wheel-byte differences; it is not a general reproducibility or authorization
guarantee. Manifests and attestations still bind exact wheel digests, and
ordinary source builds retain their caller's environment.

The canonical seasoning CLI's explicit `--registry-only` mode admits such
registry toolchains without discovering product project/library roots. It
denies local source projects and retains the existing cutoff, selected index,
hash and retained-input checks; it is not a public-feed fallback or a second
installer policy. The build, attestation, promotion and publication validator
provisioning steps opt in explicitly. A source-support merge alone does not
activate a main-owned caller; reviewed control activation and exact
materialized bootstrap qualification remain separate requirements.

Public mode selects exact non-yanked stable pins from PyPI metadata, measures
age from the newest file, and installs binary distributions only from one
explicit public index. An incompatible pin set fails resolution; it never
relaxes a pin or the seasoning floor. Every source's build requirements are
also checked against the locked interpreter before building. Seasoning is an
age floor, not proof that any consumer's governed feed has mirrored a version.
The metadata snapshot's eligible SHA-256 file hashes are carried into a
`--require-hashes` install. A wheel uploaded to the same version after that
snapshot cannot silently win live-index selection: its bytes fail verification
before the toolchain is published. Hash mode also refuses any unpinned
transitive build-tool dependency.

Manifest schema 3 records toolchain source policy and resolved interpreter in
`build_toolchain.provenance`; public provenance additionally records the
index, seasoning floor, exact pins, and eligible file hashes. These fields participate in
`lock_id`, hence `artifact_id`. Caller-supplied toolchain locks with missing
or inconsistent provenance are rejected before any wheel is built.
Shared `--toolchain-venv` reuse checks the
same policy/pins/interpreter identity and rechecks installed public pins;
a different identity uses an alternate slot without disturbing an active
build. The existing `.governed-feed-provenance.json` filename is retained
for compatibility, but public markers explicitly say `seasoned-public` and
contain no `validated_index_identity` claim.

Path-scoped CI runs a fresh public toolchain plus real first-party wheel
builds on a public hosted runner. Managed machines should retain governed
mode when exercising the builder locally.

### Registered standalone first-party artifacts

The same locked builder accepts `--standalone` with an explicit identity from
`tools/standalone_python_artifacts.py`'s `COMPONENTS`: `pr-service`,
`fleet-manager`, `chat-service`, `dispatch-service`, `ssh-service` or
`worktree-manager`, never an arbitrary path. These are existing registered
standalone consumers, discovered alongside the existing plugins; the optional
Index service is not added by this core coverage. Standalone manifests use schema 4,
`component` instead of `plugin`, a `standalone` primary wheel and an exact
`build_resources` source closure; plugin schema-3 manifests are unchanged.
Schema-2 promotion indexes carry either explicit identity, with standalone
filenames and version tags prefixed `standalone-`. Existing plugin release
names, signature checks and optional artifact/source selection remain unchanged.

Standalone builds share the existing toolchain, generator, source-content,
wheel-hash and candidate composition checks. Fleet's and Chat's resource-injecting
setups and helper must match trusted producer code. The verifier maps their injected
modules to canonical resource bytes without executing candidate code; changed,
missing, linked or substituted inputs fail closed. This does not admit arbitrary
`setup.py` files or weaken plugin static-build admission.

The manual **Installation context native acceptance** workflow's
`pr_artifacts` input builds real plugin and standalone wheels on Linux and
Windows, verifies their bundles against the source tree, then installs each
standalone component's first-party wheel set in its own fresh environment
offline without resolving dependencies. The retained representative PR/Fleet
nested export fixture derives its projects, dependencies and build resources
from the same owner rather than assuming a fixed library list.
Separate component environments do not silently select between conflicting
shared-wheel identities; they are not the consolidated core environment.
Outside-checkout distribution/resource checks and the retained PR/Fleet import
controls prove first-party packaging, not
service execution, governed-feed runtime closure, native Worktrees selection
or image/fleet acceptance. Public toolchain provisioning remains the narrow
hosted-runner exception above; no third-party runtime bytes enter release bundles.

### Materialized candidate consumer gate

Ordinary guard CI also exercises installer human-output declarations with
explicit canonical and already-materialized source fixtures. Both use the real
producer, materializer and runtime admission checker, including complete local
engine/support assets, byte-stable reapplication and tamper refusal. A
materialized installer correctly needs no second reference rewrite; a canonical
installer must still demonstrate that rewrite and the declaration its source
line implies.

Before the checkout-free merger can advance `main`, the exact pushed candidate
has a separate consumer gate. `materialized-candidate-plan` validates its
immutable candidate/dev/main identities and builds the consumer matrix from
the actual generated tree, rejecting missing or empty suites against a third
credential-free checkout of the pinned, validated development input.
`materialized-candidate-consumers` executes the
existing plugin recipes (collection plus guards for Worktrees), Manager and
standalone Dispatch/Index/Fleet on a statically routed Linux host.
`materialized-candidate-windows` retains Index and Fleet's statically routed
native Windows lanes; both platforms also require validator bootstrap. No
matrix input can select a runner label. The supported
recipes must cover the validated development input's canonical standalone
roster. Fleet's canonical literal partition selectors from the immutable
candidate's CI definition become independent matrix rows on both platforms.
Each portfolio invocation retains its own 120-second deadline and existing
exhaustive-test exclusions; selectors do not filter the prerequisite coverage
guard. Missing, duplicate, nonliteral or platform-divergent partition metadata
refuses qualification instead of collapsing the portfolio under one deadline.
The canonical smoke portfolio similarly derives every plugin partition from
`tools/ci_plugin_partitions.py`'s literal scheduling map without importing
candidate code. Qualification requires each executed partition, and its
workflow digest binds normalized bytes from both the workflow and that helper.
The PR-owner suite uses two partitions so its existing 25-file process groups
run independently within the unchanged eight-minute smoke-job deadline.
Partitioning preserves every test file and the runner's containment limits.

Validator bootstrap starts with a fresh venv and private empty UV cache. It
runs the candidate's actual `seasoned_uv.py --registry-only` with the same
configured index, binary-only/hash restrictions and pinned requirement file as
all four trusted workflow callers, then imports the installed validator in
isolated Python. A broken product graph grants no local-source authority;
unsupported helper modes, failed installation or missing bootstrap inputs fail
the gate before merge.

Plugin recipe deadlines derive from the runner's own literal aggregate timeout
policy, plus three minutes for preparation and verification. Each enclosing job
allows all recipe invocations plus five minutes for checkout/tool setup.
Unknown or invalid timeout metadata refuses qualification rather than silently
substituting a deadline shorter than the established suite budget.

Each consumer gets a fresh public-hosted runner, `contents: read`, no release
environment or API/release authority, and credential-free checkouts of both
the pinned trusted validator and the candidate. Candidate test code executes
only in this unprivileged lane, never the signer, writer or merger. The
validator checks the candidate checkout, single main parent, composition state
and unchanged tracked inputs before and after execution. A failed, missing,
skipped or cancelled consumer cannot authorize merge. The existing expected-head
freshness, artifact readiness and post-merge verification remain in force.

This intentionally validates a different, materialized input from the earlier
development-layout suites. Initially it reuses actual consumer recipes rather
than an unproved reduced selector. The temporary post-merge overlap is not
silently retired: later consolidation needs the existing exact-input,
recipe/platform and authoritative-execution equivalence proof. Package
attestation is not test-suite evidence.

### Promotion artifact transfer, signing and publication

After the full validation gate, `build-python-artifacts` runs from the default
branch's pinned workflow/tools without `main-promotion` or the release PAT.
It calls `promote_release.py --build-python-artifacts-dir <dir>` without
`--push`, using the explicitly opted-in seasoned public toolchain. Promotion
first seeds shipped versions, consumes new changefiles and materializes
vendored sources. Wheel builds run in a second disposable checkout of the
resulting candidate commit, so build residue cannot change the promoted tree.
Export executes the pinned trusted driver and builder against that disposable
candidate's source data, never its copies of promotion or toolchain code.
The signer requires every bundle to share one lock and enforces the hosted
`seasoned-public` source policy with the configured seven-day floor.
Build admission and source mapping both require the exact static
`setuptools.build_meta` contract. Custom backends, `backend-path`, `setup.py`,
`setup.cfg`, dynamic metadata and custom setuptools commands/extensions fail
before any candidate build or trusted attestation.
Candidate-root modules that shadow the standard library, locked tooling or
Python startup customization hooks are rejected as well.
This candidate-executing job has only `contents: read`, no OIDC or attestation
permissions, and no persisted checkout credentials. Every Python plugin
shares one toolchain venv; every bundle contains only its
own wheel, required first-party library wheels and schema-3 manifest.
The trusted validator requires the complete installed payload set to equal
the candidate's Python sources, explicit package-data declarations and supported
static `data-files`, with matching bytes. Static data files may target only
canonical relative `share/` destinations. Each installed `.data/data/share/`
member binds to its explicitly listed regular, unlinked project source file;
missing, altered or additional members fail closed. Build admission rejects
absolute/parent paths, globbed source selectors, linked sources, source-hash
exclusions (including build/cache paths and bytecode), trailing dots/spaces,
ambiguous flattened file/directory destinations, Python startup hooks and non-share install layouts
before toolchain resolution. Undeclared data, `.pth` files, script schemes and
unsupported exclusion layouts still do not receive signatures.
Both preparation and release-authorized promotion compose candidate data
using tools and the projection manager from the pinned workflow-source
checkout, never Python tooling imported from the candidate scratch tree.
The same composer refreshes the declared Installer Engine consumer slots and
generates manifest-declared Invocation shims, helpers and admission toolkits.
Both owners use canonical candidate data and verify the actual written bytes
before the composition is frozen. Invocation's generator and toolkit packager
remain pinned executable tooling; candidate copies are not imported.
Installer refresh also covers already-local writer references and registered
library consumers copied by direct or transitive vendoring. Those copy owners
provide their actual canonical source/destination pair, so refreshing a top-level
standalone alone cannot leave an older packaged helper behind.
Contributors do not synchronize those derived Dev mirrors to publish canonical
changes. Dev's Invocation source check validates the producible inventory,
paths and grammar, while the development install-contract check validates
Installer producers and owned layouts. Neither is materialized-copy evidence:
the separate exact-copy checks and frozen-candidate consumer tests remain
required, including source-bound checker witnesses and positive unit origins.
The release writer checks out that same pinned source; `origin/main` remains
the promotion parent and version/state seed, not the executable tooling root.
The source-only `tools/local_runtime_promotion.py` adapter uses this same
composer with exact source and Main commit IDs, but retains shipped Main
versions instead of allocating bumps. It materializes the complete tree and
optionally reports a selected export closure, without publishing a commit,
ref, artifact or runtime selection. Changefiles are removed only from its
owned scratch checkout; the input checkout and pending bump intent remain
unchanged. Main version metadata is read in bounded raw-blob batches, and
inherited Git repository/index/config selectors do not redirect composition.

An `application-source.json` beside a source project opts that project into an
additional promotion output, `apps/<name>`, beside its unchanged legacy
output. Declarations are discovered only in the standalone component source
directories and `plugins/*` projects; the declared `name` must equal the
prepared application identity (the project name when it is a console command,
else its first command). The materializer iterates every declared project. A
declaration or copy fault is reported as that application's `SKIP`, which stops
promotion like a vendor-pointer failure. An application whose closure cannot be
carried yet (see below) is reported as `OMIT` instead: it emits nothing, leaves no
partial output, is ignored by source binding, and blocks neither the other
applications nor the legacy outputs. Manager is the first declaration.
Applications other than Manager have no embedded first-party group: their
project metadata is emitted unchanged and the contained transitive closure of
their local path libraries, including libraries that reference one another, is
copied under the same relative paths. A plugin application's `apps/<name>`
holds only that Python project, its libraries, its resources and the generated
setup/command frontdoors; skills, agents and hooks stay legacy plugin content.
Files a plugin project lists under `[tool.setuptools.data-files]` (for example
`readiness-isolation.json`, which sits at the plugin root) are copied beside the
emitted `pyproject.toml`; each entry must be a literal relative path to a regular
file inside the source, and a glob, escape or missing file skips that application.
An application's `apps/<name>` is locked as its own root project, so the lock
must resolve without any sibling application. Requirements that name a
first-party project outside the application's source closure (the integration
extras such as `fleet` or `ssh-client`, and the matching development group
entries) are therefore emptied in the emitted metadata; each extra and group
stays defined, so self-references remain valid, and the note appears on the
application's `OK` line. A *base* dependency on such a project (the
application's own, or that of a library copied into it) cannot be trimmed. One
the application itself makes (or reaches through an extra of a copied library
that it requires directly) is satisfied by adopting the sibling when it names
another repository application: that application's project and the contained
closure of its path libraries are copied flat under `libs/<name>` in the emitted
tree, and the dependent's project metadata gains a source mapping for it. A
Git, URL or index source that the application, or a copied sibling,
already declares for a carried project is repointed to that contained copy, so
staging never resolves remote code instead of the copy; a source chosen by
marker, extra or group cannot be repeated for one copy, and that application is
omitted (`OMIT`). A `workspace` mapping is not repointed: it fails the
application's declared tree before any copy (fatal `SKIP`), as it does for any
other local source that would escape the emitted tree. A sibling that embeds its
own first-party libraries, a name
that is not an application, and a base dependency that a copied library itself
makes (its manifest is copied unchanged) are not adopted; that application is omitted
(`OMIT`) with the exact dependency named (tracked by #15456). Extras that a
requirement selects on a copied library are followed through that library's own
extras, so `lib[feature]` counts as a dependency on whatever `feature`
requires, while an integration extra reaching a sibling is emptied of it like
any other. An application needing no adoption, trimming or embedding keeps its
project metadata byte-for-byte. The declared set is
whichever projects carry an `application-source.json`; it is not enumerated
here.

If the emitted application carries the canonical project named in an `application-sources` declaration, the producer verifies that project's identity and the new local path. It then uses the path source in the emitted metadata instead of requiring a second copy of the application during wheel profile preparation. The original project keeps its declaration, and a different origin or path fails the build.

The source emitter also embeds ordinary local libraries for `agent-bridge`, `agent-codespaces`,
`agent-containers`, `agent-dispatch`, `agent-index`, `agent-logger`, `agent-machines`, `agent-mcp`, `agent-pull-requests`,
`agent-remote-driver`, `agent-ssh`, and `agent-vault`:
it puts their packages, typed-package markers, declared data and notices in
`src/`, and rewrites its emitted requirements so selected library extras and
platform markers still resolve to the appropriate external dependencies.
If an app declares explicit uv cache keys, its emitted manifest adds the copied
library inputs, including non-Python package data, without changing legacy keys.
It retains `agent-procutil` as a declared, contained source distribution in
`libs/agent-procutil`, not a duplicate import package under the application's
`src/`, and retains the owner's own local source closure alongside it. The
installer requires that distinct process owner in its frozen source graph
or retained wheel set before it starts owned construction. The emitter
verifies the final source graph for applications using the frozen-input
loader, including subsequent opt-ins. Manager retains its dedicated embedded
composition and installer path.
Bridge, Codespaces, Containers, and Remote Driver also keep `agent-repository-policy`
as a separate source distribution: receiving-policy archives and Session Host bundles
use its installed license metadata. Remote Driver keeps its SDK dependency optional.
Machines retains its noneditable flat `agent-installation-context` distribution
instead of copying its top-level modules into the application package layout.
MCP retains the Driver core and its source closure as separate distributions
so the `headed` extra does not make Driver imports available to base installs.
Vault keeps the installer process owner's `retirement-custody` extra and
its own credential helper and extension entry points.
Containers keeps its SSH provider implementation's optional `provider-exec` extra separate from the base install.
Dispatch keeps its `mcp` dependency optional. Its client-only opt-in does not
change the separate coordinator service's flat carried source.
The Pull Requests client opt-in likewise leaves the subscription service's
carried source and fleet role unchanged. `agent-pr-filters` stays a separate
contained source until it has a project-local license notice for embedding.
The SSH client opt-in keeps the existing fleet sibling trimming and does not
change the separate SSH service's emitted source.
This does not change how the application or its libraries build standalone.
Index's emitted base keeps the client dependencies; the third-party indexing
and server requirements remain in their existing optional roles.
Chat is not part of this conversion: its standalone host role relies on an
explicit service profile installing dependencies absent from the core.
For Manager, after the existing reference and
packaged-asset expansion, `tools/materialize_source_applications.py` uses the
canonical standalone build inventory to embed Python packages, runtime assets,
package data and license notices under the application's own `src/`. Each
embedded import root retains its library's license, including libraries with
multiple packages. Declared operational assets also retain their project-local
build paths so a relocated source build needs no sibling source tree.
Declared sibling-library resources use the existing contained-source resolver
before ordinary-file admission; missing, linked or escaping resources still
refuse emission before output is created.
Manager's generated
project metadata removes the embedded first-party dependency group and its
development source mappings, while retaining external requirements and their
project-local inputs, including the existing vendor archive. The input project
and its version declarations are unchanged. No prebuilt Manager wheel is
committed as a replacement for this source representation.

The local composer retains each generated directory when its corresponding
source root is selected for export. Main and local composition therefore
use the same source emitter, not a second local vendoring implementation.
After emission, promotion associates the selected Git commit/tree and emitted
source bytes through the existing `SourceIdentity` and local-runtime-version
owner. Package versions remain unchanged by local composition. This records
the pre-construction source inputs; it is not completion evidence for a later
lock, environment, service or public release.
The emitter uses the canonical data-only identity and fingerprint components,
not the installed runtime's activation or resource loader. Runtime packaging,
retained constructor/guardian resources and copied client bootstraps carry those
same components; the identity format and fingerprint framing are unchanged.
An app-local Git attributes file preserves emitted bytes through checkout and
archive transport instead of inheriting repository text conversion. The
repository's normal source-file line-ending policy remains unchanged.
Promotion stages the complete emitted app as one unit, including required
source shims that match development-only ignore patterns. It does not change
the repository's ordinary development ignore rules.
This output is independently buildable after relocation and carries generated
slot-local setup/command frontdoors. Command paths that collide with project
inputs or required directories are rejected before creating the output.
Generated names also satisfy the existing portable-path contract, including
Windows device-name refusal, before any destination directory is created.
`bin/setup --stage` uses PATH UV with
managed Python selected from the project's declaration. Initial setup creates
a missing UV lock, then uses locked, non-editable environment synchronization;
subsequent setup requires that lock. Ordinary commands do not synchronize or
acquire an environment: missing staged inputs are refused before UV runs, and
Python downloads are disabled for ordinary invocation. Staging does not publish current selection, neutral
commands or a live service. Initial locking still needs the declared package
metadata and build inputs from the selected feed or cache.

The source-project output does not yet provide the complete retained
Source/profile construction association for full setup or qualify cold
bootstrap, installed adoption or the full application-footprint reference.
Those remaining gates stay in the
[Manager footprint plan](../efforts/active/source-managed-runtime-installs/app-footprint-transition.md).

For an explicitly prepared source app, the opt-in
`tools/test_materialize_source_applications.py::test_actual_promoted_manager_source_app_stages_without_activation`
reads `MANAGER_SOURCE_APPLICATION`, copies the app into an isolated fixture and
qualifies first/repeated staging with unchanged slot, input, legacy selector
and global-command bytes. It starts no Manager service and does not qualify
full setup or an unprovisioned host.

The version writer admits all manifest, fallback, projection-template and catalog
destinations before its first write. Linked changefile directories/files are
rejected before version seeding or consumption, not left for later materialization.
The writer's job-wide token is read-only. Checkout persists no credentials,
and the release PAT is scoped only to the trusted push, coverage publication,
PR landing and tagging shell steps. Git uses the `gh` credential helper, which
reads each step's scoped token rather than storing the PAT on disk; artifact
downloads, action setup, validation and merge-wait reads receive no PAT.
The read-only job token includes pull-request, check and commit-status reads
so merge polling can observe both the exact PR and its required gates.

The transfer index binds the exact validated dev SHA, pinned main parent,
composed content-tree SHA, complete project/version set, and bundle digests.
The content tree excludes only existing release-state and coverage-pointer
bookkeeping. A fresh `python-artifacts` job checks out only the pinned trusted
default-branch tools and downloads the unsigned bundles; it never executes
candidate tools or build backends. Its non-executing validator checks the
expected dev/main identities, manifest schema and plugin/version/artifact ID
binding, exact declared first-party member set, and every wheel's SHA-256.
It also enforces the complete schema-3 provenance: payload hash, wheel and
aggregate tags, first-party source paths, locked generator, toolchain pins and
canonical source/interpreter provenance. It recomputes both the toolchain lock
ID and artifact ID using the trusted builder's identity rules, without
resolving a toolchain or executing a build.
Using only those trusted tools, it recomposes the bound dev/main snapshot
(including version bumps and materialization), discovers the plugin/vendored
source closure, checks distribution names and versions, and recomputes each
payload hash from that candidate data. Before hashing, it checks out the
composed index through Git so declared checkout attributes, including CRLF
scripts, match the fresh candidate checkout used by the exporter. It does not
normalize payload hashes or waive byte equality. The promoter uses the same
canonical composed-index validator before creating a release candidate.
That boundary first verifies the composed index's tree identity, before reading
artifacts or checking out source. It reports index drift separately from an
artifact/source mismatch rather than comparing unrelated snapshots and emitting
an opaque payload-hash refusal. Working-file timestamps, untracked caches and
raw LF/CRLF generator output are not source identity: only the admitted index's
canonical checkout is hashed. Attribute lookup is explicitly pinned to that
same tree, not `HEAD` or unstaged/untracked `.gitattributes` in the scratch
directory. Canonical validation requires Git 2.45 or newer and never falls back
to working-tree attribute policy. A real source-content or checkout-policy mismatch
still refuses publication and names the plugin/version and expected/actual
payload digests. Archive and wheel digests remain exact integrity checks; they
are not relaxed or used as a substitute for this source contract.
Candidate-supplied hashes and
first-party labels alone never establish source provenance. The publisher
repeats this source binding against the actual merged snapshot.
It rejects duplicate, extra, missing, non-regular or unsafe members, with a
1 MiB manifest limit and 512 MiB total uncompressed bundle limit.
Each declared wheel must itself be a safe ZIP with one matching distribution's
`WHEEL`, `METADATA` and `RECORD`. Trusted checks compare the real generator,
distribution/version and tags with the validated manifest, reject unsafe wheel
members, and verify complete RECORD hashes/sizes. An opaque byte string with a
`.whl` filename and a matching outer digest is not a wheel.
`Requires-Dist`, `Requires-Python` and `Provides-Extra` must match the static
project declarations, including optional-dependency markers and normalized
extras. Direct runtime URLs and dynamic runtime declarations are rejected, not
certified as governed-feed admission. The standard PEP parser is hash-pinned
in `tools/artifact_validation_requirements.txt`; hosted jobs provision it in
an isolated validator venv from the explicit approved public tooling source.
Its pinned wheel predates the seasoning floor, installs with no dependencies
or source builds, and is never bundled in first-party assets. Provisioning
receives no release-write token. Local callers supply `packaging` through
their governed tooling environment; no command silently provisions a public
dependency on a managed device.
The signer also binds actual payload files to the candidate: every installed
file must byte-match its static setuptools source path, the Python member set
must be complete, and declared package data must be present. Generated console
and extension entry points must exactly match the project declarations;
top-level and license metadata are source-checked as well. This verification
also requires a source project's existing `LICENSE` notice to survive byte for
byte in the wheel's modern or legacy dist-info license location. Independently
packaged repository MIT projects carry the existing repository notice in their
own project roots; other/upstream notices are not replaced. This is source-data
preservation, not a license classification or redistribution-approval service.
This verification
supports the repository's `src` package layouts and explicitly declared flat
`py-modules`. Generated code, custom discovery/mapping and compiled outputs
without a verified source-to-wheel mapping fail closed; they are not silently
signed as source-equivalent artifacts. These checks execute no backend in the
OIDC-bearing job.
`actions/attest-build-provenance` then signs both this index and each
bundle using GitHub OIDC, with `contents: read`, `id-token: write` and
`attestations: write`. Neither signing authority nor release-write authority
substitutes for the other. Manual promotion must run from the default branch;
an otherwise-valid dev-ref dispatch cannot supply the trusted signing workflow.
The attestation's source digest identifies the trusted default-branch workflow
run, not the generated payload commit. The signed transfer index separately
binds the validated dev SHA and composed payload tree.

The privileged job downloads only the same run's named transfer artifact.
Before consuming metadata, `gh attestation verify` requires this repository,
the exact promotion workflow path and workflow digest, the source digest/ref,
and a GitHub-hosted runner. Verification uses the read-only workflow token,
not the release PAT. `publish_python_artifacts.py`
verifies the index first, then validates its exact bundle set before checking
those bundles' attestations; unrelated or missing files fail closed.
Index authentication, bundle-set validation and any original Main admission
verification remain serial. Only the independent bundle attestations use up
to four concurrent verifications, with the same pinned identities, read-only
token and per-subject deadline. Every verification must pass and all workers
are joined before the caller can publish or emit a success receipt.
The CLI's exact Public Good verifier-initialization-unavailable error or
`error creating Sigstore verifier: no valid Sigstore verifiers could be initialized`
permits a trust-only refresh using `gh attestation trusted-root --verify-only`.
The refresh retries only recognized transport failures, timeouts or HTTP 5xx
from the default trust mirrors, with backoff under the original 120-second
per-subject deadline or a stricter caller deadline. Waiting subjects using
the same runner and cache can reuse a validated concurrent refresh. A
successful validated refresh permits one verification
with identical subject, identity constraints and read-only authority. No
custom trust root is supplied. Signature, identity, policy and trust-metadata
validation failures are not retried, and an exhausted deadline fails closed.
The recovery uses the selected `gh` executable's `trusted-root`, `--hostname`
and `--verify-only` support. An older executable that rejects this syntax
fails recovery explicitly; a healthy verification does not use it. Exhausted
recovery reports the last transport class, without raw URLs or command output.
`promote_release.py --python-artifacts-dir <dir>`
recomputes composition and refuses missing/corrupt/mis-targeted artifacts
before pushing a candidate, including repeating the archive-content checks.
Until the shared composed-index reader reaches trusted `main`, the workflow's
temporary promoter adapter supplies the canonical checkout to the legacy
validator. It runs with an isolated Python import path rooted in the pinned
trusted checkout, preserves the promoter's arguments and error boundary, and
does not wrap a CLI that already has the shared reader. The DEV workflow copy
is preparation only: bootstrapping the trusted MAIN workflow still requires
separate explicit authorization. Remove both temporary workflow adapters once
the repaired CLI is released; neither permits executing candidate tools or
relaxing artifact evidence.
A no-content-change or paused run builds and
publishes nothing.

The source-owned helper interface uses an immutable
`python-artifacts-<dev-commit>` prerelease for schema-version-2 indexes. Its
signed composition and exact toolchain lock are reused across equivalent Git
containers, not rebuilt under a new Main identity. Historical version-1 indexes
retain the original `python-artifacts-<candidate-commit>` lookup and parent
binding. Version-2 publication and raw readback use that complete Dev-keyed set,
not per-plugin version aliases left by older candidates. Main's landed source
selects the release; the existence of assets for an unmerged source does not.
Legacy version-1 publication retains its original version-tag checks.
See [source-owned release qualification](pipelines/source-owned-release-identity.md)
for the helper interfaces and their independently reviewed control activation.

Before creating or merging the candidate PR, readiness publishes
the attested transfer index and every bundle. It validates the candidate's actual
parent/content tree, complete project set and archive contents first. The
prerelease is never marked latest and is not a source-release or dependency-policy
approval. A failed candidate may leave immutable inputs there, but never claims
an installed source release. Clients still have to independently verify their
selected source and the pinned artifact attestation; the prerelease's existence
is not installation authority.

If the read-only token cannot see a newly created release or tag yet, preparation checks again up to four times without creating another release. A tag pointing to a different commit or a read error other than HTTP 404 still fails immediately.

The readiness gate pages through all remote assets, requires uploaded state
and matching SHA-256 metadata, and downloads the index and every bundle using
the **read-only** workflow token to verify their actual bytes. An upload result
or a release-writer-only view is not availability proof. Authentication,
publication, incomplete-set and byte-integrity failures fail the promotion job
before any PR merge is attempted. A retry may fill missing assets but cannot replace
existing bytes.

Missing assets in the same readiness release share one `gh release upload` invocation, without `--clobber`. If that command times out, readiness does not upload again. It checks whether GitHub stored the complete set and verifies every byte with the read-only token before it reports success.

After complete metadata validation, readiness
and final-publication raw readback use at most four concurrent downloads, each
with the same consumer token and 120-second deadline. Every download must
finish and pass its exact digest check before a success receipt is emitted;
worker failures propagate and all owned workers are joined. Release/tag/source
validation remains serial; signer identity checks remain mandatory as described
above.
These source helpers take effect only when the independently governed control
selects a reviewed helper revision; a Dev merge alone does not change its pin.

The generated PR links its ready set, and merge authorization
and the merge waiter retain the SHA appended directly by the trusted promoter
to the step's GitHub output file. A remote branch lookup never selects that
identity: both the lookup and fetched ref must equal the promoter's SHA before
any readiness publication. A separate checkout-free merge job polls
required checks and issues a direct squash merge with an atomic expected-head
condition using its non-admin Actions token, which has contents and pull-request
write permissions. That job never receives the owner release PAT and executes
no checkout, setup actions or repository code. It never arms auto-merge:
GitHub's auto-merge request can survive a moved
head, so checking a head only when enabling it is not durable candidate binding.
An existing matching PR can be resumed; a different head, cross-repository PR,
closed-unmerged PR or ambiguous match fails rather than creating a replacement.
Both pre-merge readiness failures and final-publication failures enter the
shared failure reporter, including when final publication is skipped because
the promotion job failed before merge.
Promotion reads its platform-assigned immutable workflow `created_at` (not a
rerun's start time) with read-only authority. `--promotion-time` fixes both state
timestamps and Git author/committer dates; the workflow commit identity, UTF-8
encoding and unsigned commit construction are fixed too. Re-running the failed
job therefore recomputes the identical complete candidate SHA and tag stem.
An existing branch is accepted only when that exact recomputed SHA matches;
normalized source/state comparison, altered timestamps or pre-seeded refs never
establish provenance. Changed inputs fail rather than force-pushing a replacement.
Post-merge workflow discovery uses that same immutable creation time as its
inclusive lower bound, excluding unrelated retained history while reusing
earlier dispatches within the same run-attempt identity and still refusing
duplicate matching runs. An Actions rerun changes `github.run_attempt` and
dispatches new consumers for that attempt; its original `created_at` remains
the discovery bound, not the later rerun start time.

For a final post-merge binding, the publisher fetches the candidate commit
explicitly (squash does not preserve its ancestry), repeats
read-only availability verification without repairing the ready set, and
requires exact complete-tree equality with that ready candidate (including
release state and coverage pointers), rechecks the actual merge's parent/content
tree and project set and revalidates
archive contents. This final binding is not the first availability check.
Content-tree filtering removes only release state and coverage pointers from a
throwaway index loaded from the supplied candidate tree. Its index-only removal
does not require those entries to match the publisher's older trusted checkout;
the real index, working files and candidate payload remain unchanged.
Legacy version-1 publication uses the deterministic
`<plugin>-v<version>` GitHub Release tag. Each ZIP filename includes the
manifest's content-addressed `artifact_id`, permitting independently attested
rebuilds without replacing a prior asset. Outer ZIP members have fixed
timestamps/permissions and canonical order;
already-compressed wheels are stored without recompression, so identical
inputs cannot drift with filesystem metadata, wall-clock time or zlib versions.
No upload uses `--clobber`; an already-present same-name asset is accepted only
when GitHub's reported SHA-256
digest matches. Draft or malformed releases are rejected, not treated as
consumer-visible publication. The publisher resolves lightweight/annotated
tags and validates their source binding before accepting or uploading assets.
Only an explicit HTTP 404 in a supported GitHub CLI error format means a
missing tag or release; permission errors and ambiguous diagnostics stay fatal.
A new tag must resolve to the exact merged commit after release creation;
asset upload is separate and happens only after that recheck. An existing
version tag may point to an older shipped ancestor only when its exact
plugin/vendored closure, distributions/versions and payload hash still match.
Unrelated promotions must not move unchanged plugins' stable version tags,
and a toolchain-only rebuild may add a new content-addressed asset to that
same version. An unlanded alias requires the authenticated frozen-source
provenance described below; an unauthenticated or different-payload tag is rejected.
Version-2 publication instead verifies the complete Dev-keyed set and never
consults or creates those aliases. Composition keeps the ordinary landed-Main
version baseline and pending changefiles, without a reservation scan. See
[Main-derived plugin versions](pipelines/source-owned-release-identity.md#main-derived-plugin-versions).
The release PAT and verification token are scoped to their readiness/final
publisher shell steps, not exposed to checkout, Python setup or transfer-artifact
actions. Publication/readback remains its own job so a failure can be retried with
**Re-run failed jobs**, reusing the successful signer and exact merge
outputs rather than repeating promotion. Such a failure does not erase the
complete pre-merge candidate set, but the overall pipeline remains failed until
final publication is green. It also enters the failure reporter.
Transfer artifacts expire after two days; durable release-asset
retention remains a separately tracked policy.

These first-party sets are **not yet an installer fast path**. Third-party
closure/admission, verified shared-installer consumption and retention remain
open in `efforts/active/governed-python-artifact-promotion/README.md`. No
published bundle contains third-party runtime dependency bytes or certifies a
consumer's governed feed. Artifact consumption during install/update remains
optional: an authorized independently verified source/local-venv path must not
wait for artifact publication or rollout proof. This does not permit bypassing
source integrity, dependency governance or an invalid artifact's security refusal.

For manual runs, dispatch this workflow on the default branch. The gate
resolves its live dev tip and applies the same ancestor proof as automated
dispatch; it does not mistake the generated main workflow commit for a dev
candidate. Other workflow refs cannot enter the signing job.

## Branch model at a glance

- **`dev`** is this repo's contribution branch and the only one an ordinary PR
  targets. All review, status-check, and merge-approval policy below
  applies to `dev`.
- **`main`** is a **generated, release-only** branch. It is never a PR merge
  target for ordinary contribution — a CI promotion pipeline wholesale-
  regenerates it from `dev`'s current tip on a green build (see
  [Promotion: dev → main](#promotion-dev--main) below). `main` is PR-gated,
  not push-gated: direct pushes are blocked for everyone, and only four
  narrow, verified PR shapes are accepted — the promotion pipeline's own
  PR, a workflow-file-ONLY bootstrap PR, or rollback bookkeeping/revert PRs (see
  [Never admin-merge a PR into `main`](#never-admin-merge-a-pr-into-main)
  below for exactly what each shape requires).

If you (or a stale worktree/bookmark) still have a PR open against `main`,
retarget it — `gh pr edit <#> --base dev` — then rebase onto current `dev`
and resolve conflicts for real; there's no need to open a fresh PR.

Dependabot **version updates** explicitly target `dev` in
`.github/dependabot.yml`, retaining ordinary review, validation and changefile
requirements. GitHub's `target-branch` option does not redirect **security
updates**: those still use its default branch, `main`. A security fix must be
carried through a dev-based contribution and validated promotion; it is not a
direct-main source exception. See the
[Dependabot options reference](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#target-branch).

## PR gating: the four enforcement layers

Every change lands through a pull request against `dev`. This is enforced
on four independent layers that agree:

### 1. Tooling

`.agent-worktrees/config.yaml` sets `pr.required: true`, so `agent-worktrees
push-changes` refuses direct-to-`dev` and the PR-workflow git-hooks block
committing to `dev` / pushing a worktree branch directly.

### 2. Branch policy (GitHub rulesets)

A GitHub repository ruleset ("dev branch policy: PR-required") carries a
`pull_request` rule (+ `non_fast_forward`) that blocks direct pushes to
`dev` server-side, for everyone (no bypass). `main` has its own branch
protection: no one pushes to it directly, including the promotion
pipeline itself — a personal GitHub account's branch rulesets have no way
to grant a bypass to the GitHub Actions app the way an organization's can.
Instead, the pipeline pushes its generated commit to a
`release/promote-<run id>` branch and lands it on `main` through a real
pull request, merged under the pipeline's own identity
(`APERTURE_RELEASE_TOKEN`) — the same PR-based path every other change to
this repo uses, just automated end to end. Repo-admin escalation is
retained for genuine emergencies (see
[Never admin-merge a PR into `main`](#never-admin-merge-a-pr-into-main)
below).

### 3. Review automation

The `request-review-if-collaborator` job in
`.github/workflows/workflow-lockdown-guard.yml` requests a Copilot review
automatically for a PR authored by any invited collaborator: a
**Maintainer** (the CODEOWNERS root roster, owner included) or a
**Contributor**. An uninvited outsider's PR gets no automatic review at all
(a Maintainer can still request one manually via the "Reviewers" sidebar).
The request needs a licensed account because GitHub's `requestReviewers` call for
`copilot-pull-request-reviewer[bot]` silently no-ops — no exception, no
timeline event — when made by the default `GITHUB_TOKEN`
(`github-actions[bot]`) for a PR whose author isn't this repo's owner (a
personal, non-org account has no equivalent of the org-only "members
without a Copilot license" carve-out). `MAINTAINER_REVIEW_PAT`, a
fine-grained PAT for the owner scoped to only this repo (`Pull requests:
write` + `Metadata: read`), makes the request instead, as a licensed
account rather than the bot — used only for collaborators' PRs. This
extends no merge trust: a Contributor's PR still needs a Maintainer's own
approving review regardless of Copilot's verdict. (The ruleset-native
`copilot_code_review` auto-review rule has no such condition — it would
fire for literally anyone — so this repo has removed that rule.)
Both the required guard and the review fallback run via `workflow_run` from
the default branch, so a change to them takes effect only after it reaches
`main` through a promotion.

The automatic request reads one live eligibility snapshot and requests review
immediately when no existing activity qualifies; it does not hold a runner for
an initial event-based grace period or poll the API. Invalid/future event
timestamps still fail before requesting review. Closed/draft/retargeted/
superseded PRs, pending Copilot review and completed current-diff review suppress
the request. An observed native/manual request still inside its own five-minute
grace period also suppresses a nudge, without waiting or scheduling another run.
Completed reviews must be newer
than the latest base-retarget/reopen event. Identity checks accept the observed
`Copilot` and `copilot-pull-request-reviewer[bot]` aliases only for API users
typed `Bot`; the review write retains the canonical app login. A run superseded by a newer push
leaves that push's request to its own queued run. Per-PR serialization keeps
an active run plus the latest pending event; independent PRs remain concurrent.

If no review activity qualifies, the workflow makes **one nudge**. All reads use
`GITHUB_TOKEN`; only that write uses the licensed owner credential. The separate
read client is constructed from github-script's injected Octokit constructor
with automatic retries disabled; bundled action dependencies are not available
through dynamic `require`. A successful
request is reported as accepted, not as proof that Copilot started. There is
**no post-nudge confirmation polling**; review completion remains observable
through the normal PR gate. Write failures report reset/backoff headers when
present without blind retries. Manual requests remain available.

This fallback neither enables native automatic review nor infers the author's
Copilot subscription. The documented seat-management APIs require organization
owner access and do not supply a general personal-seat lookup for arbitrary PR
authors. Native review remains disabled under this repository's trust policy,
so the fallback may still supply the normal request until that policy changes
separately. Reduced amplification is not a guarantee against other clients
exhausting the owner's shared API budget.

Whether a review (Copilot's or anyone else's) must formally *approve* the
PR before merge is governed by a second ruleset ("dev branch policy:
review required (maintainer bypass)") plus `.github/CODEOWNERS`
(root-scoped to the full **Maintainer** group — CODEOWNERS review
satisfaction is OR across listed owners, so any *one* Maintainer's
approval counts, not all of them):

- A PR authored by anyone **other than** a Maintainer requires **some**
  Maintainer's own approving review before it can merge — Copilot's review
  alone is never sufficient for a Contributor's PR, however clean it comes
  back, so a change never lands without a Maintainer being aware of it.
  This holds even though the repo's **"Allow Copilot to approve pull
  requests"** setting (Settings → Copilot → Code review → Auto-approval)
  is enabled, letting Copilot submit a genuine `Approve` review that
  counts toward `required_approving_review_count`: that count and
  `require_code_owner_review` are independent, both-must-pass gates, and
  Copilot is deliberately **not** listed in CODEOWNERS, so its approval
  alone can never satisfy the codeowner-specific half of the requirement
  for a Contributor's PR.
- Each Maintainer is a named `User`-actor `bypass_actors` entry on the
  ruleset (`bypass_mode: pull_request` — still requires a real PR and all
  required status checks; only the *review* requirement is exempted),
  which in practice lets them self-merge their own PRs without a second
  approving review. Deliberately, this bypass is a per-`User` ruleset
  entry, **not** a bump to GitHub's `Maintain`/`Admin` repository role — a
  Maintainer here keeps their ordinary `Write` permission (no
  repo-settings, Actions-secret, or collaborator-management access) and
  gains only the self-merge capability.
  > **Read the bypass mechanism precisely: it is bound to the *merging*
  > actor, never to the PR's author.** GitHub ruleset bypass has no "only
  > my own PRs" concept: `bypass_mode: pull_request` means "when this
  > named actor performs the merge, this rule doesn't apply to them," full
  > stop — regardless of whose PR it is. In practice this means any
  > Maintainer *could* merge a Contributor's still-unapproved PR
  > themselves, bypassing the review-count/codeowner requirement meant for
  > that Contributor. There is no GitHub-side technical control for
  > "bypass only when merging your own PR"; the mitigation is that
  > Maintainers are trusted not to merge past a Contributor's required
  > review, and every bypass is visible in the ruleset insights / audit
  > log after the fact.
- Required CI status checks (`PR gate`, a fixed-name aggregate — see its
  own definition in `.github/workflows/ci.yml` for why a fixed anchor job
  exists rather than naming dynamic matrix jobs directly) apply to
  everyone with no bypass, including every Maintainer.

#### Author-aware `maintainer-approval` check

GitHub cannot express "code-owner review only for non-Maintainer authors":
`require_code_owner_review` demands approval from a code owner *other than*
the author, so a Maintainer's own PR stays `REVIEW_REQUIRED` even after
Copilot approves, and the ruleset bypass above binds to the merging actor
rather than the author. The `maintainer-approval` check
(`.github/workflows/maintainer-approval.yml`, logic in
`.github/actions/maintainer-approval.cjs`) encodes the intended policy
directly, as a commit status on the PR's current head (see
[Required contexts are commit statuses](#required-contexts-are-commit-statuses)):

- **Non-Maintainer author:** passes only when a Maintainer other than the
  author has an `APPROVED` review whose `commit_id` is the exact current
  head. Approving an earlier commit does not count; every push needs a fresh
  Maintainer approval. Copilot's approval never counts here.
- **Maintainer author:** passes when Copilot has completed a review
  (`APPROVED` or `COMMENTED`) on the current head, or another Maintainer
  approved it. Resolving Copilot's Medium/High findings remains the author's
  responsibility per `CONTRIBUTING.md`; the check does not grade them.
- **Either author:** a Maintainer's latest `CHANGES_REQUESTED` review fails
  the check until that Maintainer approves or the review is dismissed.

The Maintainer roster is the root `*` entry of `.github/CODEOWNERS` on
`dev`, never the PR head. PR activity and review events fire the token-less
"Pull request signal" workflow; **Maintainer approval** then runs via
`workflow_run` from the default branch and loads the evaluator from
`github.workflow_sha`, so it never executes PR content. It deliberately avoids
`pull_request_target`, which public repositories restrict unless an Actions
policy allows it. Editing the signal workflow in a PR can only withhold the
signal, leaving the check missing rather than passing. If a first-time
contributor's signal run waits for Actions approval, run **Maintainer
approval** manually with the PR number.

GitHub holds every workflow run that Copilot's own review triggers for Actions
approval: the signal for its `pull_request_review` event, and any
`workflow_run` consumer it would wake. Copilot's review therefore never
re-evaluates the check as an event. Instead, the check catches up each open
Dev PR authored by a collaborator (author association `OWNER` or
`COLLABORATOR`) whose head has no `maintainer-approval` status yet, or has a
submitted review its latest status did not read. Each status records that in
its details-link fragment (`#reviews-through=<time>&read=<ids>`: the newest
review time it read, and which reviews from that second, since review times
have one-second precision), so a review landing between an evaluation's last
read and its final write is still caught up. A status left pending by a killed
job, or failed closed by an error, is marked `#incomplete=<n>` instead and
retried after 10, 20, 40, 80 and 160 minutes; after the sixth attempt it waits
for the next review or signal. One GraphQL query selects those heads on every
completed `CI` run (which runs under the PR author's actor and skips evaluation
when no head is stale), on a broad `repository_dispatch` webhook trigger
(`maintainer-approval-review-submitted` without
`client_payload.pull_request_number`), and on a five-minute `schedule` backstop
for quiet periods. Pull request signal runs and targeted `repository_dispatch`
webhooks (carrying `client_payload.pull_request_number`, coalesced per PR)
evaluate only their own selected PR heads so push or review bursts do not
multiply stale-head evaluate jobs across concurrent runs. GitHub delays scheduled runs under load (here by 30 minutes
to several hours) and sometimes drops them, so the schedule alone is not
prompt; an idle catch-up run is a single short resolve job, and queued ones
coalesce. A head is caught up once per review. If Copilot's review has already
landed on the current head while `maintainer-approval` is still stale during a
quiet period, dispatch **Maintainer approval** once against `--ref main` with
`pull_request_number=<PR>` (never `--ref dev` and never in a polling loop).

A required check belongs to a commit, not a pull request, so the check is
evaluated per head: when several open Dev PRs share a head, it passes only if
every one of them passes, and its summary names each PR. Evaluations of one
head are serialized, and each re-reads the live reviews until two consecutive
snapshots agree before publishing, so a review landing mid-evaluation cannot
be overwritten by a stale result. Each evaluation first publishes a pending
check, so the head fails closed: an evaluation error (an API failure, or
reviews that keep changing) settles it and any earlier success on that head
to failure, a killed job leaves it pending, and a head no open PR uses any
more fails until a reopened PR re-evaluates it. A push re-evaluates PRs left on the departed head as well as the
new one, and a merged change to `dev`'s `.github/CODEOWNERS` (the roster)
re-evaluates every open Dev head, running the reviewed definition on `dev`.

**Rollout (staged):** until the ruleset switch below, the check is advisory
and the CODEOWNERS review gate above still applies. The switch happens only
after the check has reported correctly on a real PR post-promotion (the same
bootstrap order as the workflow/CODEOWNERS lockdown). Dispatch **Maintainer
approval** from `main` with `all_open=true` and no PR number to populate the
status for existing Dev PR heads without individual author action. The review-required
ruleset drops `require_code_owner_review` and sets
`required_approving_review_count` to 0, and `maintainer-approval` joins the
no-bypass required-check ruleset pinned to the GitHub Actions integration.
After the switch, a Maintainer's own PR no longer reads `REVIEW_REQUIRED`;
agents read the `maintainer-approval` check instead of `reviewDecision`.
This supersedes the earlier attempt to split the code-owner exception into a
separate App-bypass ruleset, which was rolled back and stays disabled.

The check shares the lockdown guard's structural limitation: a required
status check matches by context name, so a forged same-named check from an
edited `pull_request` workflow is a residual risk, mitigated by that guard
(only the owner may change workflows) and the integration pin.

#### Review escape hatch is separate from CI enforcement

The `dev` classic protection's `enforce_admins` setting is enabled. An owner
merge using `--admin` therefore cannot waive the existing required CI context.
The separate review-required ruleset still grants Maintainers their existing
pull-request-scoped review bypass: a stuck or imperfect Copilot review does not
remove the worst-case self-merge escape hatch.

Agents must not reach for that review escape hatch prematurely. Follow
`CONTRIBUTING.md`'s review loop, address blocking findings and independently
confirm every configured required context has completed successfully for the
current head. A successful rollup of *reported* checks is not enough when a
required check has not registered. Missing or unreadable required evidence blocks.

Administrative recovery remains available for genuine infrastructure deadlock,
but changing enforcement requires an explicit human decision for the named
incident and PR, bounded scope, recorded before-state and restoration proof.
There is no standing agent permission to disable CI enforcement, add a bypass
actor, or wave away an ordinary test failure. The review escape hatch does not
relax the dev contribution route or the critical-workflow/metadata-only main
repair boundary.

#### Onboarding a Maintainer

The repository owner applies both halves of the existing Maintainer tier:
keep the invited collaborator's **Write** permission, add their GitHub user
ID to the review-required ruleset as a `User` bypass actor with
`bypass_mode: pull_request`, and add their login to `.github/CODEOWNERS`'
root `*` pattern through an owner-authored PR against `dev`. The automatic
Copilot review workflow reads that root roster directly; there is no second
workflow roster to update.

Verify the live ruleset entry, collaborator permission, and merged root
roster before declaring onboarding complete. Do not add bypasses to the
PR-required, required-check, workflow/CODEOWNERS-lockdown, or release-branch
rulesets. Maintainers still follow [the contribution and review
flow](../CONTRIBUTING.md#contribution-flow-pr-required), including required
CI and resolving blocking review findings before merging.

### 4. Workflow/CODEOWNERS lockdown

`.github/workflows/`, `.github/actions/`, and `.github/CODEOWNERS` itself
are locked to **this repo's owner alone** (`ThomasMichon` here, derived
from the immutable `github.repository_owner` context value rather than a
repository secret/variable — a repository *variable* is writable via the
API/CLI by ordinary Write access, the same Maintainer tier this lockdown
restricts, which would let a Maintainer defeat it by simply re-pointing
the value, so a user-owned fork's own owner is protected automatically
with zero configuration instead — this policy is scoped to user-owned
repos only; an organization-owned fork needs its own authorization
mechanism, since no individual PR author can ever equal an org login), not
the wider Maintainer group (workflow changes can exfiltrate secrets/PATs,
a materially different risk than an ordinary code change). A Maintainer's
review-bypass above does *not* cover this: a required status check
(`workflow-lockdown-guard`, from
`.github/workflows/workflow-lockdown-guard.yml`, run via
`pull_request_target` so a PR can't neuter its own trusted definition) in
its own ruleset ("dev branch policy: workflow/CODEOWNERS lockdown") fails
whenever a protected path is touched unless the **PR's registered author**
(`pull_request.user.login`) matches `github.repository_owner`.

This deliberately checks the PR's submitter, not individual commit
metadata: per-commit `author`/`committer` login is just GitHub's
resolution of the commit's plain-text git identity against an account,
not cryptographic proof — any contributor could set a commit's author
string locally and pass it with zero real involvement, so validating
commit metadata would buy nothing but complexity. A PR's `user.login`, by
contrast, is an authenticated fact GitHub sets once at PR-creation time
(you cannot open a PR as another account) — there's no equivalent way to
forge it, and unlike an event's `sender`, it doesn't change on
close/reopen.

**Known, accepted residual risk:** this checks who *opened* the PR, not
who pushed every commit in it — an already-invited Write collaborator
could still push a follow-up commit directly onto the owner's own
already-open PR branch, and this check would still pass. Closing that
fully would need commit-signature verification, which this repo has
decided against setting up (too much operational hassle for the residual
risk). This is a narrower, more unusual threat than an arbitrary outsider
or a Contributor's own PR, both of which this check fully closes.

**Known, accepted structural limitation:** GitHub's `required_status_checks`
rule matches purely by context name (`workflow-lockdown-guard`), not by
which workflow file produced it. A Write Maintainer could modify an
existing, untrusted-`pull_request` workflow (e.g. `ci.yml`) within their
own PR to add a trivially succeeding job of the same name — GitHub does
not distinguish that forged check from this one by app identity. Closing
this fully needs a check reported by a distinct, separately trusted GitHub
App pinned in the ruleset by `integration_id` — real additional
infrastructure this repo hasn't built. Until it does, treat this lockdown
as a strong deterrent against an ordinary Contributor's PR or an
unsophisticated mistake, not a cryptographically hard guarantee against a
Write Maintainer deliberately trying to defeat it.

This ruleset has **no bypass actors at all** — not even the owner —
because the check's own pass condition already grants exactly the
intended exemption. The practical effect: the owner can merge their own
workflow-touching PRs freely; adopting anyone else's such PR requires
re-authoring/re-pushing it under the owner's own account first — a
deliberate friction, not an oversight. (This is a required-status-check
workaround, not GitHub's native `file_path_restriction` ruleset rule: that
rule type returns `Validation Failed` on this personal, non-Enterprise
account — it's an Enterprise-only feature.)

> **Rollout note:** `workflow-lockdown-guard.yml` runs on
> `pull_request_target`, which always executes the workflow definition
> from the repository's ACTUAL default branch — **`main`**, not `dev` —
> so the check structurally cannot report at all until `main` has its own
> copy, which only happens after the next promotion. The enforcing
> ruleset is created but left `disabled` until after that promotion
> completes and a subsequent PR confirms the check actually reports
> successfully — only then is it flipped to `active`.

### Required dev source metadata

`source-attribution` is a distinct check in the same trusted
`workflow-lockdown-guard.yml` workflow. Its script is checked out at
`github.workflow_sha`, never the PR head, and reads the current description
through the GitHub API. Body/base edits and metadata changes reevaluate the
same head; repository automation and manually opened PRs are covered too.
Because the check is shared by every PR on a head, signal-driven evaluations
run one matrix job per head, serialized on that head, and reconcile its PRs in
order, so an older run's superseded result can never land after a newer run's
verdict. Each job is bound to its resolved head: a PR that has since moved
to another head is skipped there, and its new head's own signal reconciles
it. A replaced pending run loses nothing: any run selecting a head
selects every open PR on it. Both native enforcement and refresh fail closed when multiple open dev PRs
share a head commit: GitHub's commit-scoped checks cannot safely express
independent per-PR results. Each PR needs a distinct head. Refresh snapshots
include current same-head PR membership, so a peer joining or leaving during
publication invalidates the result just like a concurrent metadata edit.
Freshness rereads normally query only PRs associated with that head commit,
not the entire repository's open-PR list. If this endpoint omits the current
PR (as it can for a commit already on the default branch), a full current
listing is required rather than assuming a unique head.
The same fully paginated census is authoritative when commit association fails
with HTTP 500, 502, 503 or 504; the script reports that fallback explicitly.
Authorization, rate-limit and unclassified errors still fail closed, as do
failed/incomplete censuses, missing membership, duplicate heads and moving
metadata. Fallback pages consume the existing refresh request budget and keep
the same final stable-snapshot and failure-fencing requirements.
The association response supplies current PR metadata too; normal refreshes
do not add a separate per-PR GET to each freshness read. New checks remain
pending during pacing and are completed only after a fresh matching snapshot.
The 150-distinct-head contract counts every read, write and pagination request
(902 total), below the standard 1,000-request Actions quota for that pass.
Backfill also enforces a 950-request per-run budget, including every pagination
page, metadata read, check write and retry. It reserves failure-fencing requests
before inspecting a head, including deduplication of an existing result, so
exhaustion cannot strand a pending check or leave an inspected but unverifiable
completed success as the latest result. Transport retries are disabled in all
trusted metadata script steps; policy retries consume the same budget. A larger or
unstable batch stops with an explicit incomplete-refresh error instead of
hammering the exhausted quota or reporting that every PR was checked.
Retry after the rate-limit reset, or refresh remaining PRs through their normal
metadata events; native per-PR enforcement remains independent of this batch.
The trusted checkout's integrity-locked CommonMark and HTML parsers identify
actual HTML comments, excluding fenced/indented code and quoted examples even
inside continuation list items. HTML containers cannot conceal additional
source comments; attribute strings and raw-text elements are not comments.
All metadata jobs install these pinned dependencies
with `npm ci --ignore-scripts`; no PR-head package or lifecycle script runs.
CONTRIBUTING.md and failure output publish the accepted codename, workflow and
native gh-aw origin forms and concrete manual repair steps. Encryption remains
optional, and syntax validation is not proof of actual source ownership.

#### Required contexts are commit statuses

`workflow-lockdown-guard`, `source-attribution` and `maintainer-approval` are
published as commit statuses (`statuses: write`), not check runs. A check run
created through the REST API with `GITHUB_TOKEN` is attached to an arbitrary
existing GitHub Actions check suite on the commit; once that suite's workflow
runs again on the same commit, the check run stops counting toward a required
check and the merge box waits for a result that is already green. The signal
workflow reruns on every PR event, so API-created check runs were never
counted. Statuses belong to no check suite, and the latest status per context
wins.

When a check run and a commit status share a required name, both must pass,
so heads evaluated before the switch could still carry a failed or unfinished
check run. Each publisher repairs those earlier API-created `github-actions`
check runs of the same name on the head while the passing status is still
pending, then rechecks live state before publishing success. A failing
evaluation never repairs a run to success; a failed repair is logged and a
remaining failed run can still block merging. That is why these jobs keep `checks: write` beside
`statuses: write`; the promotion refresh also keeps it because it can run an
older promoted snapshot that still publishes check runs. Guard evaluations are
serialized per head, like the source-attribution and maintainer-approval jobs,
so an older evaluation cannot overwrite a newer status.

Every completed signal, including superseded and cancelled ones, wakes both
consumer workflows, so under a runner backlog their queued runs also coalesce.
Each workflow's run-level concurrency group is keyed on the signal run's head,
PR numbers and run-name hint, which is everything the shared selection reads,
with `cancel-in-progress: false`. Duplicate signals leave one pending run that
re-reads every fact, and a running evaluation is never cancelled. Promotion,
manual `workflow_dispatch` and push runs keep unique groups; `maintainer-approval`'s
completed-CI, scheduled and broad `repository_dispatch` catch-ups coalesce
together in one catch-up lane, while targeted `repository_dispatch` deliveries
coalesce per PR number.

Source attribution runs from the same signal as the other trusted checks.
The guard's `resolve` job re-reads the selected pull requests from the API:
the signalled PR while it is an open Dev PR, every open Dev PR on the
signalled head, and every open Dev PR still on the head a push just left
(carried as an unverified hint in the signal's run name). Each selected PR is
re-evaluated with the same validator, freshness checks and request budget, so
a peer left on a departed head is repaired without an unrelated edit and no
separate departure workflow or checks-writing job is needed. Closed and
edited events, including retargeting away from Dev, reach the guard through
the same signal; the signal is not branch-filtered, so retarget-away remains
observable, and a PR no longer open on Dev is simply not selected. The route
never creates a skipped `source-attribution` or `workflow-lockdown-guard`
result that could bless a peer.

These source declarations become active only through qualified delivery to the
trusted default branch. A Dev merge is not evidence of changed live routing.
Measure workflow runs, jobs and check records separately.

Pushes to the default release branch and trusted manual dispatches refresh the
distinct context on current open dev PR heads without editing their descriptions
or labels. Unchanged metadata/validator decisions are deduplicated and writes
are paced. This refresh closes the rollout gap for already-open PRs whose old
green lockdown runs never examined attribution.
An unstable or unreadable PR fails its refresh without starving later heads;
the job reports sanitized failures after processing the batch.
Refresh publication starts pending, rereads metadata before and after completing
its result, and supersedes any changed/unverifiable snapshot with a failure
before a bounded retry. A delayed refresh must not leave a stale successful
result after a concurrent description or metadata edit.
Superseding failures are new statuses for the same context; the latest wins.

An authorized manual dispatch can instead supply `pull_request_number` alone
to reconcile one current open `dev` PR. It uses the existing trusted default
checkout and refresh job's statuses-write permission; the native metadata jobs
stay read-only. The trusted inline script rejects selector/promotion mixing
before loading the checked-out helper, including an older promotion snapshot
whose helper does not understand the selector.
No initial global PR listing occurs, although an incomplete/unavailable commit
association response still requires the authoritative full census described
above. Writes remain scoped to the selected head.
After a stable snapshot the repair publishes pending and then the current
decision as a fresh `source-attribution` status, and reads the latest status
for that context back; it only trusts statuses created by `github-actions[bot]`.
A different latest result from a concurrent writer fails the operation.
This is producer scoping, not cryptographic publisher authentication.
Invalid descriptions and shared heads remain failures.
A cleanup request is reserved before mutation. Racing metadata, lost write
responses and budget exhaustion fail the operation and publish a superseding
failure status. Failed cleanup remains an explicit unknown, never success.
This is a scoped owner repair, not permission to ignore unsuccessful required
checks or mutate checks from another producer. Without the selector, the
existing global refresh behavior is unchanged.

**Activation is separate from implementation merge.** After promotion to
`main`, verify a real source-check failure and a body-only repair from the
actual trusted workflow. Only then extend the existing no-bypass required-check
ruleset with `source-attribution`, preserving its other checks and conditions.
Do not report enforcement live based only on a dev merge or an unrelated
same-named check. The existing context-name/publisher forgery residual risk
described above applies here too.

Source-policy decisions do not waive protected-path authorization, review, or
other required CI. Agents repair missing metadata and do not apply or remove
operator-only policy labels.

### Everyone else

Anyone who hasn't been invited as a collaborator at all **gets no
automatic code CI, no automatic Copilot review, and no agentic-workflow
support**, only the strictest built-in fork-PR-approval gate (Settings →
Actions → General → "Fork pull request workflows" → **"Require approval
for all outside collaborators"**), which already blocks every Actions run
(including CI) from starting until a Maintainer manually approves it, plus
the trusted review job's own collaborator check (above) for review. A
Maintainer can still manually approve a run or request a review for an
outside PR at their discretion — this only removes the automatic path for
someone the repo owner never invited. Trusted metadata checks may still run
without executing any fork/PR-head content.

**PRs targeting `main` do not allocate CI**.
`.github/workflows/base-branch-reminder.yml` supplies the safe
reminder and a trusted, metadata/Git-data-only gate without running fork code:
see
[If you opened a PR against `main` by mistake](#if-you-opened-a-pr-against-main-by-mistake).

## Automated workflows reference

Every workflow under `.github/workflows/`, what triggers it, and what it
does. Grouped by role; see each file's own header comment for full
rationale and any known limitations.

**PR-related gating** (not all run on every PR — `ci.yml` validates every open
PR except those targeting `main`; trusted review, lockdown, and source-attribution PR checks target `dev`,
with source-attribution refreshes on `main` push/manual dispatch; the reminder
targets only `main`; `trusted-ci.yml` is now manual routing metadata only):

CI explicitly includes `edited` alongside the default PR activities so a
main-to-dev retarget immediately creates the required contribution checks.
GitHub cannot filter this activity to base edits alone at workflow admission,
so other edits also create CI runs. Closed-PR runs skip all source jobs;
excluding main still prevents its redundant release-candidate invocation.

Within each PR ref, a new head's `synchronize` event supersedes the older head's
executing CI. Metadata-only edits still trigger CI, but do not cancel and
restart an in-progress run. Cancellation stops the compact unit path and its
aggregate; an uncancelled dependency failure still reaches the aggregate and
reports failure. Dev pushes retain rolling queue semantics, so frequent
contributions do not restart an executing source-admission run.

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `ci.yml` | `pull_request` (all bases except `main`), `push` (`main`/`dev`), `workflow_dispatch` | Operational source guards, impact-conditional admitted units with single-pass coverage, and the fixed-name required PR aggregate. Pushes do not duplicate promotion's unit execution; manual CI remains unit-only. |
| `unit-effect-guard-native.yml` | Path-gated `pull_request` → `dev`, `workflow_dispatch` | Fixed Linux/Windows routes qualify real audit-guard thread interleaving under a 120-second caller-owned boundary, with exact-source and cleanup checks. Ordinary units still refuse thread starts. |
| `copilot-code-review.yml` | `workflow_dispatch`; official Copilot Code Review setup after default-branch publication | The `copilot-setup-steps` job preserves hosted review capacity with literal `ubuntu-latest`, with no checkout or dependency setup; Copilot supplies its own checkout afterward. It does not change the coding-agent fallback. The independently guarded `copilot-extensions-review` ARC role remains available only for an explicit reviewed route change, not additive overflow. A default-branch selector change requires an activation decision and an observed managed-review canary. |
| `workflow-lockdown-guard.yml` | `workflow_run` of "Pull request signal" (Dev PR activity, including body/label edits, closes and retargets, plus `submitted`/`dismissed` reviews for Copilot re-request; `edited` `pull_request_review` signals skip `resolve` before runner allocation and are isolated from the signal concurrency group), `push` → `main`, `workflow_dispatch` | Runs from the default branch; a `resolve` job maps the signal to open Dev PRs and read-only pre-filters which collaborator PRs still need a Copilot review nudge (`edited` review signals skip `resolve` and all downstream jobs; `submitted`/`dismissed` and legacy unlabelled review signals retain `resolve` + `request-review` while skipping the review-independent guard publishers, leaving `maintainer-approval.yml` as the review verdict consumer). One per-head trusted job publishes both `workflow-lockdown-guard` and `source-attribution` commit statuses from a single checkout (including peers on a departed head), while `request-review` remains an isolated PAT job that boots only when a PR genuinely needs a review nudge. Default-branch push/manual runs retain existing source refresh for open `dev` PRs; job-scoped permissions/concurrency preserve their boundaries. Source changes need qualified trusted-default delivery. No PR code executes. |
| `pr-signal.yml` | `pull_request` (including `closed`), `pull_request_review` | Token-less "Pull request signal" with no permissions; wakes `maintainer-approval.yml` and `workflow-lockdown-guard.yml` via `workflow_run`. Editing it can only withhold signals, leaving required checks missing. |
| `maintainer-approval.yml` | `workflow_run` (signal, CI), `push` to `dev` touching `.github/CODEOWNERS`, `schedule` (every 5 minutes), `repository_dispatch` (`maintainer-approval-review-submitted`), `workflow_dispatch` | Publishes the author-aware `maintainer-approval` commit status on the PR head from the default-branch evaluator. Non-approval signals (`label`, title/body-only `metadata`, and `edited` reviews) are isolated from actionable concurrency groups and skip `resolve` before runner allocation; non-`departedSha` single-head signals publish inline inside `resolve` under the shared per-head concurrency lock (1 VM, 1 queue hop). Targeted `repository_dispatch` deliveries coalesce per PR and evaluate only that PR's head; completed CI runs, broad webhook dispatches, and the schedule backstop coalesce in one catch-up lane for collaborators' PRs with a review (typically Copilot's, whose own signal is held for approval) that their latest status did not read. No PR code executes. |
| `base-branch-reminder.yml` | `pull_request_target` → `main` | Hosts the trusted `main source gate`, the existing one-time retarget reminder, and identifier reporting for owner-authored PRs that pass admission. Gate permissions are contents-read only; any checkout is pinned trusted main, and PR commits are fetched only as Git data. No PR code executes. This replaces main-PR CI admission and post-CI scanning. |
| `trusted-ci.yml` | `workflow_dispatch` | Routing metadata only: the old self-hosted PR integration route is retired; hardened periodic Linux integration belongs to `windows-coverage-rotation.yml`. |
| `windows-qualification.yml` | `workflow_dispatch` | Individual-owner-only protected default-branch controller; one disposable hosted Windows worker per typed source-bound request. Focused selectors and one append-only non-branch transport ref; no required-CI, promotion or periodic-routing changes. [Usage and evidence limits](testing/owner-only-hosted-windows-escape-hatch.md). |

`base-branch-reminder.yml` and `promote-trigger.yml` still use `pull_request_target`. Public repositories block that event by default, so a repository Actions event policy (Settings → Actions → Policies) allows it only for those workflow paths and the other events they use. Adding a new `pull_request_target` workflow requires extending that policy.

The dedicated review setup is independently guarded: only its exact filename,
official job identity, minimal permissions and setup step may select literal
`ubuntu-latest` or the named `copilot-extensions-review` ARC scale set. This
exception does not authorize that label in another workflow or relax the
validator lane. GitHub documents one runner selection for a repository's managed
review lane, not automatic hosted/ARC overflow. Label arrays require every
label; they are not alternatives or failover. Selecting ARC replaces this
lane's hosted routing, so it must not be described as additive capacity.
Keep hosted review primary unless a separate supported routing decision is
explicitly approved. See [Copilot runner configuration](https://docs.github.com/en/copilot/how-tos/copilot-on-github/set-up-copilot/configure-runners)
and [cumulative runner labels](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/use-in-a-workflow).
The committed setup remains hosted; accepting the alternative label
in policy is not a capacity-readiness signal or a selector activation. Main
preservation requires its own owner-coordinated named-allowlist update before
the later canonical manifest transaction. The generic preservation helper
already supports a fourth workflow path and needs no change solely for that
addition. Guard source and tests still require qualified default-branch delivery
before a custom ARC selector is enabled.

**Reactive, post-CI (triggered by `ci.yml` completing):**

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `promote-trigger.yml` | `workflow_run: ["CI"]` | One trusted invocation hosts independent dev-ancestry dispatch, fork-safe identifier scanning and committed-dev module baseline maintenance. Baseline PRs target dev only; pinned trusted tooling reads the completed dev input as data, with isolated Python, credential-free checkouts and baseline-only publication. Success/failure completions can widen existing ceilings without admitting new offenders; stale inputs skip. Automation never lowers or removes ceilings; tightening remains deliberate manual work. A stale higher ceiling is tolerated under ordinary review rather than exact-baseline equality or global strict-base CI. The release PAT is confined to PR publication. No extra verification dispatch is needed because that PAT triggers ordinary PR CI/review. |

**Post-merge change triggers (push to `dev`):**

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `emitted-inputs-review.yml` | `push: [dev]` on `plugins/copilot-extensions-maintainer/**` | When a push changes a Harness Python member or executable asset, opens or comments on one `emitted-inputs-review` issue asking a maintainer to re-review `python-emitted-inputs.json`. Replaces the declaration's file digests ([No same-PR hash pins](../CONTRIBUTING.md#no-same-pr-hash-pins-repository-invariant)). Detection only. |

**The promotion pipeline (dev → main):**

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `validate-and-promote.yml` | `repository_dispatch: [dev-advanced]`, `workflow_dispatch` | The pipeline itself: `gate` (confirm the dispatch really reflects `dev`'s current tip) → full validation suite → `promote` (publish/read back candidate inputs and open a generated `release/promote-<run id>` PR against `main` using `APERTURE_RELEASE_TOKEN`) → a separate checkout-free `merge-promotion` job (wait for required checks and squash-merge that exact head using the non-admin Actions token) → final publication and explicit post-merge workflow verification. See [Promotion: dev → main](#promotion-dev--main). |
| `purge-consumed-changefiles.yml` | `schedule` (daily), `repository_dispatch: [purge-changefiles-requested]` | Standalone daily (or on-demand) companion to the promotion pipeline: opens the "clear consumed changefiles on dev" housekeeping PR for whatever changefiles a promotion has already consumed by then -- pure housekeeping, not per-promotion and never load-bearing for promotion correctness. |

**Scheduled sweeps and watchdogs** (`stale-branch-sweep.yml` acts on
already-merged PRs' branches):

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `conflict-hotspots.yml` | `schedule` (weekly), `workflow_dispatch` | Replays the week's PRs merged into dev against the commits that landed while each was open (`tools/conflict_hotspots.py`), and keeps one `conflict-hotspot` issue ranking the files that made them conflict. It creates the issue only when a non-source file conflicted in 3 or more PRs. Detection only. |
| `module-health-watchdog.yml` | `schedule` (daily), `workflow_dispatch` | Proactively finds the single worst module-size-ceiling offender (organic drift no PR-time gate catches) and files/updates one tracking issue for it. |
| `stale-branch-sweep.yml` | Weekly branch sweep, hourly label backstop, `label: [created, edited]`, `workflow_dispatch` | Deletes lingering merged-PR branches and independently removes exact label names configured through private policy. Label events and hourly runs never sweep branches. |
| `installation-context-full.yml` | `schedule` (daily), `workflow_dispatch` | Full-sweep variant of the installation-context contract smoke check `ci.yml` runs per-PR. |
| `installation-context-acceptance.yml` | `workflow_dispatch` | Explicit all-copy native diagnostic acceptance on fixed GitHub-hosted POSIX and Windows PowerShell 5.1 routes, partitioned by mode and pointer evidence. [Portfolio and exact-ref gate](testing/the-turn-key-runner.md#derived-native-installation-diagnostics). |
| `installer-diagnostics-acceptance.yml` | `workflow_dispatch` | Focused Worktrees capture/caller/guardian/real-UV controls through native Windows containment and the hardened Linux wrapper. Separate dispatch stays within GitHub's 25-input limit without changing required CI or the disabled Windows portfolio. [Focused installer scope](testing/focused-installer-diagnostics.md). |
| `context-handoff-exhaustive.yml` | `schedule` (weekly), `workflow_dispatch` | The real-git/child-process/lock-race exhaustive suite for `context-handoff`'s exhaustive test tree — deliberately its own workflow so its `schedule` trigger doesn't apply to the rest of `ci.yml`'s matrix. |
| `crash-diagnostics-stress.yml` | `schedule` (daily), `workflow_dispatch` | Stress-tests `context-handoff` crash-diagnostics paths. |
| `agent-dispatch-pwsh-race-exhaustive.yml` | `schedule` (weekly), `workflow_dispatch` | Runs `agent-dispatch`'s multi-process `pwsh` mutex-race tests (self-skipped by default in `ci.yml`'s smoke lane) on both `ubuntu-latest` and `windows-latest` — deliberately its own workflow for the same reason as `context-handoff-exhaustive.yml`. |
| `payload-cwd-contract.yml` | `schedule` (weekly), `workflow_dispatch` | Routing inventory only until hardened root-tools/native containers are enrolled. Native commands are preserved but explicitly disabled; no PR tests or passing native-evidence claim. |
| `windows-coverage-rotation.yml` | Existing daily `schedule`, `workflow_dispatch` | Immutable-source hardened Linux full-plugin containers, with logs and portfolio-owned failure tracking, including selection/preparation failure before outputs exist. Only scheduled or manual Dev runs update the shared tracker; other manual refs remain inspection-only. Windows execution is explicitly unavailable pending container capacity; Linux success does not qualify other platforms or unenrolled tiers. |
| `ci-failure-fix-attempt.lock.yml` | `issues: [labeled]`, `workflow_dispatch` | Generated agentic-workflow (`gh-aw` compiled) that reacts to a labeled CI-failure tracking issue; also manually dispatchable with inputs. |

The maintenance flow's label job uses the `FORBIDDEN_LABELS` repository secret:
a JSON array of exact, case-insensitive label names. Values belong only in private
configuration, never public source, fixtures or logs. Missing configuration makes
no label requests; malformed configuration fails before any requests. The helper
validates the complete paginated label inventory before deleting only matches.
Deleting a repository label also removes its issue/PR assignments. API failures
fail the run without logging policy values; a later pass observes fresh metadata.

Label cleanup is eventual, not a GitHub per-name creation prohibition. Creation
and rename events use trusted default-branch code; the hourly backstop also covers
events suppressed by `GITHUB_TOKEN`. Schedules may be delayed by GitHub.
Manual `labels_only=true` runs label cleanup without branch deletion. The original
weekly/manual branch sweep keeps its existing safeguards and concurrency group;
the label job has separate least-privilege permissions and concurrency.
Both jobs refuse non-`main` manual refs. Activate this flow only after normal
review and promotion have delivered its source to `main`.

The release reporter checks the optional fixer's workflow state once before
dispatching newly filed signatures. An operator-disabled workflow is a visible,
successful skip: no dispatch requests are sent. Repeated issue IDs in one batch
are dispatched at most once. If disablement races with a
dispatch, the reporter rechecks state once and skips the remaining batch without
retrying. Authentication, metadata, and dispatch errors for an enabled workflow
remain failures; detection, signature deduplication, and comment cooldowns are
unchanged.

## Promotion: dev → main

Merging to `dev` is not the same as shipping. Every consumer still only
ever polls `main`. The promotion pipeline
(`.github/workflows/validate-and-promote.yml`, fired by
`promote-trigger.yml`) is **triggered by a green `dev` build, not a
schedule** — there is a real wait between a merge landing on `dev` and a
promotion actually shipping it to `main`, not an instant release.

The source promotion trigger omits its ancestry-filter runner for successful
`main`-push CI completions. Main-push CI itself remains unchanged. Manual CI
on any ref, successful Dev CI, promotion-completion recovery (including failed
or cancelled runs) and owner-closed Main PR wakes retain their existing paths.
An admitted branch name is never ancestry evidence: the filter still checks
actual Git ancestry and the dispatcher retains source, freshness and ownership
checks. Identifier reporting and Dev baseline maintenance are unchanged.
This omits a no-op job allocation, not the surrounding workflow invocation.
Preserved Main control requires its own qualified adoption before this source
condition changes live admission.

### Main release scope

`main` is the install form, not a full copy of `dev`. Per-directory
`.promotionignore` files say what stays on `dev`, in gitignore syntax: a
deeper file overrides a shallower one, a later line an earlier one, `!`
re-includes, and nothing under an excluded directory can be re-included.
Patterns use `*`, `?` and whole-segment `**`; escapes, character classes and
trailing `/` are refused (a pattern names files and directories alike), and
each block of patterns starts with a `#` review reason.
`tools/promotion_release_scope.py` answers path queries from these files
without an index, so generated `apps/` paths and extracted trees are covered.
`build_promotion_tree` applies the scope to the composed index before control
pinning, so the candidate, its signed `content_tree`, qualification and the
complete-source proof all describe the same projected tree.

Installed Managers package an older reader that loads the JSON policy instead:
`tools/promotion-release-scope.json` (top-level `release_roots` and
`excluded` paths) and `tools/promotion-release-scope-patterns.json`
(`excluded_patterns`, where each `*` is one path segment and a match removes
everything under that prefix). Until every supported reader selects
`.promotionignore`, the JSON files stay as a mirror: every query evaluates
both and refuses a disagreement, so a release-scope change edits both.

The root `.promotionignore` is an allowlist. Its `/*` keeps every top-level
entry on `dev`, and each released or excluded entry is named literally below
it. The required CI step `tools/check-promotion-release-scope.py` fails on Dev
when a tracked top-level entry is decided only by `/*`, when a candidate unit
source falls outside the scope, when a `.promotionignore` sits under the
Main-owned `.github` or excludes a path there, or when the reader disagrees
with Git (`git ls-files --cached --ignored
--exclude-per-directory=.promotionignore`) or the JSON mirror on any tracked
path.

Excluded today: `.changefiles`, `efforts/` and the `tests/` folders inside
vendored library copies (`<consumer>/libs/<lib>/tests` and
`<group>/<consumer>/libs/<lib>/tests`). No install, runtime, promotion or
released test path reads them: installs and the vendored-sync checks read only
a copy's `src` and metadata, and test runners and workflows run only the
canonical `libs/<lib>/tests`, which stay released. The same guard rejects
adopter-page links into unreleased paths; link those through a Dev URL.

Plugin test suites are also excluded (`/*/tests` in
`plugins/.promotionignore`, mirrored as `plugins/*/tests`). Installs, hooks, extensions and runtimes never read them,
and CI runs them from Dev. The original plugin test modules that candidate
units in `tools/promotion_unit_tests/` execute live under
`tools/promotion_unit_originals/`, which stays released; thin Dev-only
shims at their former plugin paths re-export them for the plugin suites. The
checker fails if a unit source becomes unreleased.
Agent-bridge recorded evidence is excluded too
(`plugins/agent-bridge/contract/.promotionignore`): the contract `fixtures/http`,
`inputs`, `provenance` and `source-blobs` folders, which only Dev-side
contract checkers, capture tools and bridge tests read. The contract README,
registry and schemas stay released, and so does the small
`contract/fixtures/session-host` tree that a Driver test reads.
`tools/check-bridge-release-footprint.py` (Dev CI, and PR CI when Bridge,
`libs/`, `worktree-manager/bin/`, an asset source named by a Bridge asset
manifest, or the scope/materializer/checker inputs change) fails if these Bridge trees
become released, a Bridge manifest names an unreleased path, or the Bridge
plugin composed by Main's materialization exceeds 25 MiB. Bridge's
`run-plugin-tests.py --prepare-only` works without the excluded test tree.
`plugins/agent-bridge/spikes` stays
released because `tools/daemon-coverage.json` names launch sites in it and
the Main-push daemon-coverage guard validates them. Because the default
branch is `main`, scheduled workflows that run excluded plugin tests check out
`dev`; dispatch plugin-test and bridge-contract workflows from `dev`, not
`main`. Typecheck skips a project only when every include path is excluded.

Keep the complete-source bounds (512 MiB archive, 1 GiB expanded tree).
Shrink `main` with this policy or by removing duplicated content, never by
raising a bound.

### Inert main-control preservation support

The composer and trusted artifact recomposition share
`tools/promotion_control.py`. With no control manifest on either input, existing
composition is unchanged. No manifest is enabled by this implementation.

A future owner-reviewed `.github/promotion-control.json` on pinned `main` uses
schema `copilot-extensions.promotion-control`, integer `version: 1`, and a
nonempty `files` array of exact lowercase `.github/workflows/<name>.yml` or
`.yaml` paths (at most 64). The manifest itself is preserved automatically.
Only non-executable regular Git blobs are admitted; duplicate keys/paths,
case aliases, traversal, unsafe candidate destinations and missing declared
files fail closed. Source, helper, test and documentation paths are not allowed.
`dev` cannot introduce or redefine the declaration. Preserved bytes come from
the pinned main commit, after ordinary versioning and materialization, and
their blob IDs appear in the promotion summary and pipeline provenance.

Removing a workflow from the trusted declaration while leaving it on Main returns
it to normal Dev composition. Removing the actual Main file as well retires it
only when Main's prior `last_promotion.control_preserved` receipt authenticates
the exact prior declaration and regular blobs against an ancestor Main commit.
Dev state never grants deletion authority. The composer retains at most 64
`retired` path-to-origin tombstones in that receipt, revalidates their ancestor
declarations and removes matching obsolete Dev copies before staging. This
survives later promotions; explicit Main reintroduction clears the tombstone.
Unsafe deletion destinations and malformed or unavailable provenance refuse the
composition before controls are written.
Once Main records control provenance, removing its ownership manifest also
refuses composition rather than silently restoring legacy behavior.

`tools/promotion_control_transition.py` classifies two pinned ancestor-related
Main snapshots against their actual exact declarations. Only declared control
changes and the operator's `paused`/`pause_reason` settings are control-only.
Payload, coverage-baseline, unknown-governance, promoter-lineage and rollback
changes require a new plan; removal of the ownership manifest also refuses.
Non-operator state comparison preserves JSON types, including nested values;
boolean/number substitutions and non-finite values cannot hide a policy change.
Every changed control snapshot requires a fresh trusted execution. This
classification does not qualify artifacts, prove equivalent construction inputs
or authorize the old running controller to execute newer policy. The current
frozen-candidate publication and merge paths still refuse a changed base.

This mechanism
does not establish admission authorization, atomic merge freshness, wrapper/helper
compatibility or control-preserving rollback. Those contracts and their live
rejection/recovery proof are prerequisites to activating a manifest; existing
validation and candidate gates remain required.

### A red `dev` build ships nothing

The pipeline is a hard chain: the `gate` job only proceeds once the
triggering "CI" run genuinely reflects `dev`'s current tip and was green,
and the full validation suite + `promote` job only run once `gate`
confirms that. If a merge leaves `dev`'s CI red, the chain simply never
fires for that commit — **no candidate PR, no promotion, no release** —
and this blocks every other contributor's already-merged work sitting on
`dev` behind it too, since the next successful trigger promotes everything
accumulated on `dev` so far. Treat a red `dev` build as the first
priority: land a forward fix immediately, or revert the breaking merge,
rather than leaving it red at leisure.

### Delivery targets and what to watch

Target **thirty minutes** for validate-and-promote, not an assumed ten-to-twenty
minute guarantee. Ordinary PR event-to-required-gate completion targets under
ten minutes including queueing; a one-hour promotion allowance requires separate
acceptance of the local-Dev workflow. Actual timing and release acceptance
remain campaign gates.

The [source-owned controller contract](pipelines/source-owned-release-identity.md)
owns qualification-before-PR ordering, single active promotion admission and
job-only recovery without duplicate full qualification. Both controller profiles
retain exact-head squash merge in a separate, checkout-free job using the
non-admin `GITHUB_TOKEN`/Actions identity. The owner `APERTURE_RELEASE_TOKEN` creates
the candidate PR and publishes artifacts, but never authorizes this routine
merge. To confirm a change actually shipped rather than
assuming the `dev` merge itself was the release:

The promotion job retains the workflow's exclusive concurrency slot while
waiting for required checks and its exact generated PR to merge. It does not
arm a head-independent auto-merge request. The waiter verifies the PR identity
before the atomic expected-head merge, requires strict server-enforced
base freshness on the existing main source gate, and reports a bounded timeout,
closed-unmerged state or provider error as a failure.

#### Legacy timestamp tags and post-merge verification

The following timestamp-tag/postmerge-dispatch details apply to the legacy Dev
controller and historical receipts, not the source-owned Main generation's
premerge publication boundary. The release tag uses that
PR's actual merge commit, even if `main` advances again before tagging.
`tools/tag_promotion.py` provides the intended naming for that tag:
`<stem>-<merge sha8>`, where the stem (`promote-<UTC timestamp>`) is the
`last_promotion.tag` recorded in the merged commit's own
`.github/release-pipeline-state.json`, so a tag and the state it releases
agree. It refuses to tag when that state names a different promoted `dev`
commit or the tag already points elsewhere, and a re-run on the same commit is
a no-op. Only a successfully verified tag is emitted as a workflow receipt.

An Actions-token merge does not trigger push workflows. The promotion flow
therefore explicitly dispatches CI at that promotion tag, and the privileged
Workflow lockdown guard from trusted main, with the exact expected merged SHA
and owning run-attempt identity. The guard independently verifies that target
SHA is on its immutable main control snapshot before checking out the release
implementation; matching caller-supplied tag/SHA fields are not authority.
Its control snapshot may be newer than the release, and verification records
both identities. CI's promotion dispatch retains all main-push discovery, plugin,
native Windows and standalone-service coverage, without selecting the separate
manual exhaustive tiers or repeating the full validation matrix. Its promotion
aggregate rejects any skipped required job. The verifier waits for both exact
runs, checks all job results and specifically requires the source-attribution
refresh; accepting a dispatch request is not completion.

Native Windows command-binding and lifecycle contracts run in a separate,
required, change-scoped CI job. Real installer admission, teardown, and hidden
child stream tests retain their complete selection and individual deadlines;
they do not share the read-only provenance lane's two-minute step budget.
The lifecycle job preserves the catalog, read-only lifecycle and native
first-touch partitions, each bounded at two minutes, with eight minutes overall
based on a 316-second native run of the former combined selection. Each pytest
step first provisions through the canonical seasoning adapter; duration output
identifies future growth without hiding timeouts or weakening the required
aggregate.
CI-selection contracts and payload-source attribution also have their own
two-minute steps, so native PowerShell checks of workflow failure propagation
and source graphs cannot consume the read-only diagnostic API tests' budget.

The human administrator escape remains available for independently
shape-validated workflow/control repair, never arbitrary source. Such a repair
may advance main beyond its latest published release. Snapshot checks require
that release to remain on main, not that it remain main's current control tip.

```bash
gh pr list --repo ThomasMichon/copilot-extensions --search "is:merged head:release/promote-" --limit 5
```

**Don't substitute a SHA-ancestry check for the command above.** `git
merge-base --is-ancestor <your-merge-sha> origin/main` (or an equivalent
`gh api .../compare/<old>...<new>` lookup) can report **false** even after
your change has genuinely shipped: the `promote` job produces a *new*
commit on `main` by replaying the `gate` job's pinned, validated `dev`
snapshot (`DEV_SHA`, not necessarily `dev`'s current tip at promotion
time), so your original merge commit's SHA never literally appears as an
ancestor, even though its content landed. Confirm a promotion either via
the `release/promote-*` PR query above, or by diffing the actual file
content on `origin/main` against what you expect (`git show
origin/main:<path> | grep <distinctive string>`) -- never by SHA ancestry.

A small, separate **"clear consumed changefiles on dev"** housekeeping PR
(opened by `purge-consumed-changefiles.yml`) follows on its own **daily**
schedule (or on-demand via a `repository_dispatch`), not per-promotion --
it is a standalone companion, deliberately decoupled from the promotion
pipeline itself (the purge is pure housekeeping, never load-bearing for
promotion correctness: `tools/promote_release.py`'s own bump computation
already excludes a consumed changefile regardless of whether it still
physically exists on `dev`). Don't expect one to follow within minutes of
every promotion; it can take up to a day to appear. Cleanup PRs still need
passing required checks and approval. The workflow waits for approval on the
verified PR head within the existing check deadline, including when the gate
reports a temporary failure while a review is pending. A hard failure or a
head change leaves the PR for manual review. Before committing or pushing a
new cleanup, the trusted workflow completely pages open `dev` PRs. An owner-authored,
same-repository `chore/purge-changefiles-<run>` PR with its matching workflow
origin blocks another publication, including when it is draft or held. The
job fails visibly with links for the existing cleanup owner; it does not
merge, close or replace those PRs. Unavailable or invalid PR metadata also
fails closed. Run-level serialization alone cannot prevent duplicate cleanup
PRs after an earlier run times out waiting for checks. One cleanup PR
removes at most 1000 changefiles; later runs remove the rest. Before the
admin merge, the workflow verifies the PR from the complete, paginated
pull-request files listing, not `gh pr diff` (which fails above 300 files).
The listing must match the PR's changed-file count and unchanged head, and
every entry must remove a path under `.changefiles/`; otherwise the job
fails closed. Before it watches the required checks, the workflow waits until
`workflow-lockdown-guard`, `source-attribution` and CI's
`PR gate (required check)` all exist on the PR. The PR gate is created only
after CI's other jobs finish, and `--admin` cannot skip it. The wait is bounded
to 20 minutes inside a 30-minute job. This source behavior
becomes live only when the workflow's existing Main control owner adopts it.

### Previewing without waiting for a real promotion

Promotion's materializer checks the resulting local dependency closure for
every plugin and declared standalone consumer, independently of its conversion
log. Every reachable `[tool.uv.sources]` path must be non-editable, relative to
that consumer's own payload, and lead to an existing package manifest or
distribution archive. Nested sibling-library references are allowed inside the
same payload. Missing packages,
linked paths and references back to the monorepo or another payload refuse
promotion before publication; installer-specific library lists are not the
release dependency inventory.
Existing standalone consumers must retain their root manifest. Retained
workspace/file-URI mappings and path routes that leave and re-enter the owning payload
are refused as well.
Direct local requirements in project/build dependencies, dependency groups, or UV requirement
settings (including overrides, constraints and extra build dependencies) are
refused; declare them through `[tool.uv.sources]` so the vendoring flow owns their
materialization. Linked payload content is refused even when the link
points back into the original payload, since it may break after relocation.

- **`tools/run-python tools/preview_release.py <plugin>`** builds a scratch copy of
  that plugin's payload — with its vendored `libs/<lib>` materialized from
  canonical and declared Invocation outputs regenerated by the pinned producer,
  and the version it would get if its pending changefiles were
  consumed right now — entirely read-only against the real checkout. Good
  for "what would ship" without touching anything. Invocation generation
  refusals fail the preview before it publishes `PREVIEW.json`; source runtime
  preparation applies the same generator and refusal contract.
- **`tools/run-python tools/materialize_main.py --candidate --dest <new-directory>`**
  builds the complete marketplace from committed HEAD using the promotion
  materializers, with a durable `MATERIALIZED.json` whole-tree hash receipt.
  Unlike `PREVIEW.json`'s informational `source_commit`, this receipt binds that
  single source claim to the artifact's paths, bytes and executable/link identity.
  Commit first; the builder intentionally does not claim uncommitted bytes as
  HEAD. The standalone copy needs no Git checkout. Clean-room candidate consumers
  verify the expected source commit and every path with their separately mounted
  trusted library before accepting the product; the candidate's own tools do not
  verify themselves. This is reproducible source provenance, not a signature from
  an untrusted builder, and is not shipped-release or clean-room pass evidence.
- **For actually running uncommitted/unmerged code against the real
  deployed CLI**, use the **mutable-dev-slot** pattern:
  `docs/patterns/mutable-dev-slot.md`. It gives each plugin a claimed,
  first-class `versions/dev/` runtime slot rebuilt in place, GC-protected
  by a `dev-claim.json` sidecar.

If something promoted to `main` turns out to be bad, see
`tools/rollback_release.py` (pause the pipeline, revert the generated
commit, then resume once `dev` has an actual fix) rather than hand-editing
`main`.

## Never admin-merge a PR into `main`

`main` only ever moves via a `release/promote-*` PR, a genuine
workflow-file-ONLY bootstrap PR, or rollback bookkeeping/revert PRs
(see the `main-gate` job in `base-branch-reminder.yml`), and `main-gate`
recognizes and passes **all four** shapes on its own — unassisted, no
override needed. That means `gh pr merge --admin` (or the
equivalent `--admin` flag on any PR-merge tool) has **no legitimate use
against an ordinary contribution or promotion PR** once this gate is in
place: if `main-gate` is failing a PR, that is the gate correctly telling
you the PR doesn't belong on `main`
— retarget it to `dev`, don't override the check. (This prohibition
covers routine work only — `main`'s ruleset also grants a narrower,
separate `RepositoryRole: admin` bypass reserved for a genuine
human-operator emergency, e.g. `tools/rollback_release.py`'s own
documented escape hatch for landing a revert when the normal automated
path can't. That bypass is never automated, and is not a license to
override `main-gate` on a routine PR it's correctly failing.) This is not a
hypothetical risk: a PR landed directly on `main` via admin-bypass once,
stranding content that the next wholesale dev→main promotion would have
silently reverted, because `main`'s tree is regenerated entirely from
`dev`'s current tip on every cycle — anything that only ever touched
`main` is invisible to that diff and vanishes the next time anything else
promotes.

`main-gate`'s own diff of "what does this PR actually change" is
**merge-base-relative** (`git diff --name-only "$(git merge-base base
head)" head`), matching GitHub's own "Files changed" tab and the
`pulls.listFiles` API — not a literal `base_sha..head_sha` diff, which
would disagree with those on a diverged branch (e.g. wrongly rejecting a
workflow-only PR solely because `main` independently gained an unrelated
file after the branch forked).

The admission program lives in
`base-branch-reminder.yml`, using the existing `main source gate` context.
Its job is independent of the reminder and has only contents-read permission.
Promotion and non-owner cases need no checkout; owner workflow/state/rollback
cases check out pinned trusted main and fetch the PR commit as Git objects,
never as an executable working tree. The trusted producer was released and
live-proven on default main before removing the original CI producer, because
`pull_request_target` loads its definition from that branch. Main PRs no longer
allocate CI. Full main-push validation, contributor CI, fork approval and
deep/platform lanes remain unchanged.
The existing post-CI caller and an admitted-owner-only job in this host share
`.github/actions/identifier-leak-guard/`: the same trusted scanner reads changed,
non-removed PR blobs without checking out PR code. Filenames travel as JSON-string
records end-to-end (`--paths-jsonl`), preserving newlines and other Git filename
characters rather than splitting them into nonexistent paths. The same reporter publishes
the `identifier leak guard` context with full match details. It fences stale heads
before scanning and again before reporting. Only a working but unconfigured guard
is neutral; infrastructure failures fail, including checkout/action-loading
failures reported by thin caller-side steps independent of local files.
Non-owner and rejected main PRs do not enter this secret-backed scan; the existing
fork approval boundary is not widened. The post-CI caller still scans CI-tested
PRs targeting other branches. The main-PR host separately scans generated
content; full main-push CI is not a substitute for that scan.

### If you opened a PR against `main` by mistake

Main-targeting PRs do not allocate `ci.yml`, regardless of author.
`.github/workflows/base-branch-reminder.yml` supplies feedback without executing
unapproved fork code: a
narrow, `pull_request_target`-triggered job (not subject to the
fork-approval gate) posts a one-time comment asking the author to retarget
to `dev`, for any PR against `main` not authored by the repo owner. It
never checks out or executes the PR's own code and never runs tests or requests
review. The independent contents-read gate in the same trusted invocation can
report the existing admission decision without approving a fork's code execution.
On `synchronize`, admission and the admitted-owner scan run; the reminder retains
its original event scope and one-time-comment behavior. The Dev source also
omits the reminder job before runner allocation for owner-authored PRs, rather
than allocating it only to return without posting. Its script retains the
owner/signature checks as defense in depth. Adoption by the independently
preserved Main workflow is a separate control change; a Dev merge alone does
not reduce live Main reminder allocations.

It recognizes `main-gate`'s own four legitimate automated-PR shapes (the
release pipeline's own PR, a workflow-only bootstrap PR, and `rollback_release.py`'s
own pause/resume state-commit PR and revert rollback PR) by the same
branch-name and diff-content (or branch-name and commit-count, for the
revert shape) signature `main-gate` itself checks, not merely by
"author is the repo owner" — so if this reminder is ever widened to cover
every PR against `main` rather than only non-owner authors, it still can't
mistake the release pipeline's own automated PRs for ones that need a
nudge.

## If `main`'s history is force-rewritten

`main` may occasionally have its history rewritten (e.g. a deliberate,
operator-approved purge of accumulated large blobs from old promotion
commits). This is a one-shot, `main`-only operation, never routine, and
never something an agent decides to do on its own initiative.

If a local checkout/worktree's `main` ends up non-fast-forward against
`origin/main` after one of these (`git fetch` reporting diverged history,
or a push to `main` rejected for a reason that isn't the ordinary gate
checks above): **don't merge, rebase, or try to reconcile the two
histories.** `main` is a generated artifact (wholesale-replaced every
promotion anyway) — just discard the local `main` and recreate it from the
new one:

```bash
git fetch origin main
git checkout main && git reset --hard origin/main
# or, for a worktree whose own branch merely based off the old main:
git rebase --onto origin/main <old-main-tip> <your-branch>
```

**`dev` is never affected** — it forked long before any such rewrite and
has its own independent, untouched history; only checkouts that track
`main` directly need this. Nothing downstream that actually *consumes*
this repo needs to know or care either: `copilot plugin install`/`update`
(both the direct-repo and marketplace paths) and `worktree-manager`'s own
self-updater fetch **by branch name**, never a pinned commit SHA — so they
transparently pick up whatever is currently on `main`, rewritten or not.

### Ancestry/compare checks across the rewrite boundary fail by design — that's not corruption

Any SHA-based ancestry check spanning the rewrite — `git merge-base
--is-ancestor <pre-rewrite-sha> origin/main`, a GitHub `compare/<old>...
<new>` API call, or a PR-merge-ancestry lookup for a PR merged before the
rewrite — **genuinely has no common ancestor** across that boundary and
correctly fails (locally: a non-zero exit with no useful message; via the
API: `404 No common ancestor between <sha> and <sha>`). This is expected
for every pre-rewrite commit, not a sign the rewrite dropped history or
that your checkout is broken — `git filter-repo` rewrites every commit's
**ID** (each commit's SHA depends on its parent's SHA, so once the root
commit's ID changes, every descendant's ID changes too, all the way to the
tip), so no pre-rewrite commit SHA appears anywhere in the rewritten line.
(A commit's **tree** ID is a different thing and does *not* automatically
change along with it — a tree ID depends only on its own entries, so a
commit whose tree was untouched by the rewrite keeps the same tree ID even
though its own commit ID changed.)

To check whether a specific pre-rewrite change (e.g. a PR merged shortly
before a rewrite) actually survived, don't try to re-derive ancestry across
the boundary — check the rewritten `main`'s **content** directly instead,
by file:

```bash
gh api "repos/<owner>/<repo>/contents/<path>?ref=main" --jq '.content' \
  | base64 -d | grep '<expected string from that change>'
```

(or just read the file at that ref with any `gh`/API content call). A
history rewrite like this is only ever verified content-identical at the
rewritten **tip** (its tree, as a whole, matches the pre-rewrite tip's tree
byte-for-byte) — it is NOT content-identical commit-by-commit throughout
history: the whole point is deliberately stripping specific oversized
blobs from every historical commit that carried one, so a commit that only
ever touched a since-stripped blob no longer resolves that blob's content.
Every file that survives to the rewritten tip, though, is exactly what it
was. The one documented rewrite to date is the 2026-10-04 purge recorded in
the repo README banner and
[`efforts/done/main-history-rewrite`](../efforts/done/main-history-rewrite/README.md);
if you hit this exact "no common ancestor" symptom, check there first for
the exact old→new SHA pair before assuming something new is wrong.

## Release & Versioning

### Marketplace architecture

This repo is a **Copilot CLI plugin marketplace** — a GitHub-hosted
registry of plugins that machines install via `copilot plugin marketplace
add ThomasMichon/copilot-extensions`. The marketplace catalog lives at
`.github/plugin/marketplace.json` and lists every plugin with its current
version. The Copilot CLI reads this file to determine available updates.

> **Deploy with `<repo> update` for any runtime plugin — never hand-run
> `copilot plugin update` there.** `copilot plugin update` on its own
> refreshes only a plugin's *payload* (cached source + skills) — it does
> **not** rebuild a runtime
> (venv/binstubs/service), and if the version wasn't bumped it silently
> no-ops ("already at latest"). A payload-only plugin (skills/hooks/agents
> only, no venv/binstub/service) has no runtime to miss, so
> `copilot plugin update` genuinely does fully deploy that class on its
> own (see
> [docs/install-contract.md § What the marketplace vendors](install-contract.md#what-the-marketplace-vendors-copied-vs-loaded)).
> For a runtime plugin, or for a repo-wide update across every plugin
> regardless of class, use the one unified flow: **`<repo>
> update`** (`agent-worktrees update`, or any repo binstub such as
> `dotfiles update`). It refreshes **every** registered plugin's payload,
> rebuilds **every** runtime, and fast-forwards the anchor checkouts — in a
> single command, per machine. See
> [docs/install-contract.md → Plugin update ≠ runtime install](install-contract.md#plugin-update--runtime-install).

### Version scheme

PEP 440-compatible versioning: `MAJOR.MINOR.PATCH[-devN]`.

- **Patch** bumps (`1.0.1 -> 1.0.2`) — bug fixes, small improvements,
  new skills/docs that don't change runtime behavior.
  > Only a change **inside a plugin folder** (its `src/`, `skills/`, or its
  > own `docs/`) ships in that plugin's payload and needs a bump. A
  > **repo-root** `docs/` change is not vendored into any plugin and needs
  > **no** bump — see
  > [install-contract.md § What the marketplace vendors](install-contract.md#what-the-marketplace-vendors-copied-vs-loaded).
- **Minor** bumps (`1.0.x -> 1.1.0`) — new features, behavioral changes,
  new CLI subcommands. **Only when the maintainer decides.**
- **Major** bumps (`1.x -> 2.0`) — breaking changes. **Only when the
  maintainer decides.**

### Contributing a change: add a changefile, don't hand-pick a version

**A version number is never hand-edited.** Instead, once per touched
plugin, run:

```bash
tools/run-python tools/changefile.py add --plugin <name> --type patch --comment "<summary>"
# one PR touching two plugins with one shared reason:
tools/run-python tools/changefile.py add \
  --plugin agent-worktrees --type patch \
  --plugin agent-bridge --type dev \
  --comment "Shared fix for Y"
tools/run-python tools/changefile.py list   # see what's pending
```

Default to **`patch`** (or `dev` for an iterative fixup within an
already-in-flight patch). Do **not** request `minor`/`major` unless the
maintainer explicitly says so. Multiple changefiles may target the same
plugin (e.g. two different PRs merged close together); whichever carries
the biggest bump type wins when they're all consumed together
(`tools/accumulate_bumps.py`'s `highest_bump`) — no need to coordinate
with another PR author over the exact number.

This closes a changefile's "PR at PR-time" side of the story; consuming it
into a real version number is this pipeline's concern, not the
contributor's — see [Promotion: dev → main](#promotion-dev--main) for what
actually happens between a merge to `dev` and a real version landing on
`main`.

### Where the mechanically-applied bump lands (reference only)

Each plugin has its own version triplet. The promotion pipeline's
`tools/accumulate_bumps.py` is what actually writes these, consuming
whatever changefiles are pending; nothing here is hand-edited directly.

> **Mechanical shortcut — release/recovery tooling only, not for an ordinary
> contributor PR:** `tools/run-python tools/accumulate_bumps.py --from-diff
> origin/dev --apply` bumps exactly what `check-version-bump.py` requires
> for a branch — every touched plugin (all three files plus literal
> `__version__` fallbacks), every plugin that vendors a changed lib, and
> the lib itself in all its copies — each only when it is not already
> ahead of `origin/dev`. Use `origin/dev` here, not `origin/main`: `main`
> is a disjoint, wholesale-regenerated promotion artifact (see
> `tools/promote_release.py`'s own docstring) with no real shared ancestry
> to an ordinary branch except the repo's original fork point — and a
> deliberate `main` history rewrite (this doc's own "If main's history is
> force-rewritten" section) severs even that, making `origin/main` a
> permanently unrelated base this tool now explicitly refuses rather than
> silently computing a wrong/misleading bump set. The one case that
> legitimately wants `origin/main` as the base is a true recovery check
> run directly against a specific already-promoted `main` commit (e.g.
> auditing exactly what a past promotion bumped) — pass that commit's SHA
> explicitly rather than the branch name `origin/main`, since the branch
> itself is just whatever the most recent promotion happens to be. This
> writes version manifests **directly**, the
> same way the promotion pipeline itself does, and does **not** consume or
> even look at pending changefiles — using it on an ordinary `dev` PR
> bypasses the changefile workflow above entirely. It exists for the
> promotion pipeline's own use and for manual release-recovery scenarios,
> not as a contributor-facing alternative to adding a changefile.
> `--dry-run` shows the plan.

> **General rule (applies to every plugin, present and future).** For a
> plugin `<p>`: bump `plugins/<p>/plugin.json` (`version`),
> `plugins/<p>/pyproject.toml` (`[project].version`, runtime plugins
> only), and `<p>`'s entry in `.github/plugin/marketplace.json` (found **by
> name**, not a hardcoded index). **agent-worktrees** additionally bumps
> `metadata.version`; adding a new plugin appends a `plugins[]` entry and
> bumps `metadata.version`.
>
> **Keep any in-package `__version__` in sync.** A runtime plugin that
> exposes a Python `__version__` must bump it to match the
> `pyproject.toml` version in the **same** commit — it is a *fourth* file
> for that plugin, easy to miss because the marketplace doesn't read it.
> Registered metadata-only standalone contracts are the explicit exception:
> `services/chat` resolves the existing distribution/project version instead
> of embedding a Python literal. Its version guard requires the declared
> resolver assignment, keeping admitted unit code unchanged during allocation.
>
> **Enforced by `tools/check-version-consistency.py`** (CI): fails
> if any plugin's `plugin.json` / `pyproject.toml` / `marketplace.json`
> versions disagree.
>
> **Enforced by `tools/check-changefile-presence.py`** (CI,
> PR-diff scoped, against `dev`): fails the push/PR if a plugin's content
> changed **without** a pending changefile naming it. A change to **any
> file under `plugins/<p>/`** requires a changefile for `<p>`; a change to
> a shared, vendored `libs/<lib>/` requires one for **every** plugin that
> vendors it. Repo-root files not vendored into any plugin (`tools/`,
> `.github/`, repo-root `docs/`, `CONTRIBUTING.md`, `README.md`) need no
> changefile. **Also exempt, even under `plugins/<p>/`** (delegated to
> `tools/check-version-bump.py`'s own ignore list): build/venv/cache
> artifacts (`build/`, `dist/`, `.venv*/`, `.test-venvs/`, `__pycache__/`,
> `.pytest_cache/`, `.ruff_cache/`, `*.pyc`/`*.pyo`) and dev-hygiene files
> that never ship (`.gitignore`) — none of these change the runtime
> payload, so none force a bump or need a changefile.
>
> **`worktree-manager` follows the same rule, with a narrower footprint.**
> It is a top-level, out-of-plugin consumer tree with no `plugin.json` and
> no marketplace entry at all — its release version lives directly in its
> own `pyproject.toml` (`[project].version`), with its `src/*/__init__.py`
> `__version__` fallback as the "fourth file" equivalent. Any non-ignored
> change under `worktree-manager/` (or to a shared lib it consumes, as a
> real vendored copy or a `uv`-editable canonical-reference pointer)
> requires a changefile naming it the same way a plugin's own content
> change does (`tools/run-python tools/changefile.py add --plugin worktree-manager
> --type patch --comment "..."` — the `--plugin` flag name is historical;
> it accepts any recognized consumer identifier).
> Registered standalone consumers such as **`fleet-manager`** follow this
> same release-metadata rule: changes to their shipped content require a
> pending changefile naming that consumer. Use its registered name with
> `--plugin`; absence from the marketplace plugin roster is not an exemption.
>
> **Shared-library release versions also use changefiles.** Address the
> canonical project explicitly, for example
> `tools/run-python tools/changefile.py add --plugin libs/agent-procutil --type dev --comment "Release shared process helpers"`.
> Promotion seeds its version from the last shipped Main, applies the
> requested bump to canonical and physical copies, and then materializes
> editable pointers. This is separate from consumer changefiles: source
> changes still require the consumer entries described above. Do not
> hand-edit library manifests or weaken a consumer's minimum dependency.
>
> Source-test composition reuses the release-owned `promotion_versions`
> seed/compute/admitted-apply seam, not the complete promotion command.
> Its scoped metadata-only application writes library versions in existing
> contained test inputs without consuming checkout changefiles, rewriting source
> bodies, publishing artifacts or altering Main. Candidate version identity
> remains distinct from an actually published compatible distribution; see
> `TESTING.md` for retained constraints and fail-closed cache/preparation rules.
>
> **Before editing a shared lib, find every consumer first — two commands,
> not one.** `tools/run-python tools/check-vendored-libs-sync.py --list` enumerates
> every REAL, physical vendored copy (`plugins/*/libs/*` and a standalone
> consumer's own top-level `libs/*`), but a lib consumed *solely* through a
> `uv`-editable canonical-reference pointer (no local copy at all) is
> invisible to it. `tools/run-python tools/check-version-bump.py --list` additionally
> names those pointer-only consumers and expands canonical sibling-library
> dependencies transitively, including shared edges and cycles. A nested
> library change therefore requires changefiles for indirect consumers too;
> malformed or symlinked reachable manifests fail closed rather than hiding
> consumers. Check both before assuming you've found every plugin a shared-lib
> change reaches.
>
> **Library-only bump intents also require consumer coverage.** The presence
> guard expands new or changed library bump entries in top-level changefiles
> through the same map, even without a library source edit. Unchanged baseline
> entries, release-note-only edits and removed intents do not create new
> obligations. Consumer coverage still requires this PR's own newly added
> changefiles, not coincidental pending entries from an earlier PR. Intent and
> coverage reads use the resolved Git revisions, not checkout contents. PR
> dependency discovery uses the prospective target/head integration tree, so
> consumers or edges added on the target after a branch forked are included and
> target-side removals do not create spurious obligations. Git merge plumbing
> computes that tree without changing the checkout or index; conflicting inputs
> require reconciliation. Direct consumer seeds, nested library edges and
> packaged-source declarations still use the shared parsers. The retired
> standalone version diagnostic retains its literal-head comparison. Git symlink
> modes are rejected even when the checkout contains a regular file.
>
> New or changed library release intents and consumer coverage require fresh
> changefile filenames: do not edit an old file to add a library/type intent or
> recycle a filename already used in the target branch's history. Promotion
> excludes previously consumed filenames regardless of edited contents. Use
> `tools/changefile.py add` for a new identity; a rename to a previously unused
> filename also creates a new release identity. Complete Git history is required
> to verify freshness, including identities integrated after a PR forked.

**Packaged version manifests propagate bumps.** A release bump can change a
`plugin.json` or `pyproject.toml` copied into another consumer through
`packaged-assets.json` or `launch-wrapper-assets.json`, even when that
manifest's version was unchanged on Dev. Version allocation adds one patch
bump for each such receiver before materialization, transitively through
declared copies. Explicit receiver bumps are retained rather than applied
twice; self-references and cycles do not repeat a bump. Without a new bump
intent, merely carrying a consumed changefile into another promotion does
not trigger this propagation. This keeps changed bundled release metadata
from silently reusing the receiver's immutable runtime version. Receiver
metadata and asset declarations retain the existing contained,
non-indirect version-path guard before allocation.

**All version files for a plugin must be bumped together in the same
commit.** If any file is out of sync: a stale `plugin.json` makes
`copilot plugin update` report "already at latest" even when new code is
available; a stale `marketplace.json` shows the old version to machines
checking for updates; a stale `pyproject.toml` makes runtime `--version`
output wrong.

### When to add a changefile

After a set of changes is committed and ready to push — one changefile per
PR is fine; don't add one on every commit. Changefiles remove the old
hand-bump coordination problem entirely: each PR just declares its own
intent (`patch`/`minor`/`major`/`dev`), several changefiles for the same
plugin can coexist peacefully, and `tools/accumulate_bumps.py` merges them
(biggest bump wins) into one real version only when the promotion pipeline
actually consumes them.

## See also

- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — contributor process: opening a
  PR, waiting for a review verdict, documentation-impact requirements.
- [`docs/install-contract.md`](install-contract.md) — what the marketplace
  vendors and the plugin-update vs. runtime-install distinction.
- [`docs/patterns/mutable-dev-slot.md`](patterns/mutable-dev-slot.md) —
  immutable source-hashed development generations and legacy migration;
  direct merged Dev deployment remains in #7028/#7029.
